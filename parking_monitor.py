#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10"
# dependencies = ["requests>=2.31", "beautifulsoup4>=4.12"]
# ///
"""
Columbia SC parking-citation monitor for the T2 Hosted portal
(https://columbiasc.t2hosted.com).

The portal is a classic ASP.NET WebForms login (/cmn/auth.aspx) in front of an
ASP.NET MVC app. There is no JSON API for citations, so this scrapes the
server-rendered HTML pages.

What it does on each run:
  1. Log in (cookie session).
  2. GET /Account/Citations and parse the citation table.
  3. Compare against a local state file to find NEW citations.
  4. For each new citation: fetch its detail page, download attachment photos
     into the data folder, and collect the fields.
  5. Email a summary of the new citations (plate, citation #, link, location +
     Google Maps link, image links).
  6. Record the new citations in the state file.

First run seeds the state file silently (no email / no mass download) unless
NOTIFY_ON_FIRST_RUN=true, so you don't get spammed with your entire history.

Run:   uv run parking_monitor.py
Config comes from environment variables (see config.example.env), optionally
loaded from a .env file sitting next to this script.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
import smtplib
import sys
import time
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from urllib.parse import quote_plus, urljoin

import requests
from bs4 import BeautifulSoup

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

SCRIPT_DIR = Path(__file__).resolve().parent


def load_dotenv(path: Path) -> None:
    """Minimal .env loader (KEY=VALUE per line). Real env vars take precedence."""
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if val and val[0] in "\"'" and val[-1:] == val[0]:
            val = val[1:-1]
        os.environ.setdefault(key, val)


load_dotenv(SCRIPT_DIR / ".env")


def env(name: str, default: str | None = None, required: bool = False) -> str:
    val = os.environ.get(name, default)
    if required and not val:
        logging.error("Missing required config: %s", name)
        sys.exit(2)
    return val or ""


def env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


BASE_URL = env("T2_BASE_URL", "https://columbiasc.t2hosted.com").rstrip("/")
USERNAME = env("T2_USERNAME", required=True)
PASSWORD = env("T2_PASSWORD", required=True)

DATA_DIR = Path(env("DATA_DIR", str(SCRIPT_DIR / "data"))).expanduser()
STATE_FILE = DATA_DIR / "state.json"
CITATIONS_DIR = DATA_DIR / "citations"

# Used to build a Google Maps link from a bare street name.
MAPS_CITY = env("MAPS_CITY", "Columbia, SC")

NOTIFY_ON_FIRST_RUN = env_bool("NOTIFY_ON_FIRST_RUN", False)
DOWNLOAD_IMAGES = env_bool("DOWNLOAD_IMAGES", True)

# Citations issued before the cutoff are never downloaded or emailed (they are
# still recorded as seen so they don't keep showing up as "new"). The cutoff is
# `today - CUTOFF_DAYS` by default; CUTOFF_DATE (YYYY-MM-DD) overrides absolutely.
CUTOFF_DAYS = int(env("CUTOFF_DAYS", "10"))
CUTOFF_DATE = env("CUTOFF_DATE", "")

# Email / SMTP
SMTP_HOST = env("SMTP_HOST")
SMTP_PORT = int(env("SMTP_PORT", "587"))
SMTP_USER = env("SMTP_USER")
SMTP_PASS = env("SMTP_PASS")
SMTP_SSL = env_bool("SMTP_SSL", SMTP_PORT == 465)
EMAIL_FROM = env("EMAIL_FROM", SMTP_USER)
EMAIL_TO = [a.strip() for a in env("EMAIL_TO").split(",") if a.strip()]
EMAIL_ENABLED = bool(SMTP_HOST and EMAIL_TO)

USER_AGENT = env(
    "USER_AGENT",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
)

# ASP.NET WebForms field names for the login form (stable in T2 Flex).
F_USER = "ctl00$ctl01$MainContentPlaceHolder$T2Main$txtLogin1"
F_PASS = "ctl00$ctl01$MainContentPlaceHolder$T2Main$txtLogin2"
F_LOGIN = "ctl00$ctl01$MainContentPlaceHolder$T2Main$cmdLogin"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("parking")


# --------------------------------------------------------------------------- #
# Portal client
# --------------------------------------------------------------------------- #


class T2Portal:
    def __init__(self) -> None:
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": USER_AGENT})

    def _get(self, path: str, **kw) -> requests.Response:
        url = path if path.startswith("http") else urljoin(BASE_URL + "/", path.lstrip("/"))
        r = self.s.get(url, timeout=30, **kw)
        r.raise_for_status()
        return r

    def login(self) -> None:
        """ASP.NET WebForms login: GET hidden fields, POST credentials."""
        r = self._get("/cmn/auth.aspx")
        soup = BeautifulSoup(r.text, "html.parser")

        def hidden(name: str) -> str:
            el = soup.find("input", {"name": name})
            return el.get("value", "") if el else ""

        data = {
            "__EVENTTARGET": "",
            "__EVENTARGUMENT": "",
            "__VIEWSTATE": hidden("__VIEWSTATE"),
            "__VIEWSTATEGENERATOR": hidden("__VIEWSTATEGENERATOR"),
            "__EVENTVALIDATION": hidden("__EVENTVALIDATION"),
            F_USER: USERNAME,
            F_PASS: PASSWORD,
            F_LOGIN: "Log In",
        }
        resp = self.s.post(
            urljoin(BASE_URL + "/", "cmn/auth.aspx"),
            data=data,
            allow_redirects=False,
            timeout=30,
        )
        if resp.status_code != 302:
            msg = "(no error message found)"
            es = BeautifulSoup(resp.text, "html.parser").find(
                id="ctl00_ctl01_MainContentPlaceHolder_T2Main_lblErrorMsg"
            )
            if es and es.get_text(strip=True):
                msg = es.get_text(strip=True)
            raise RuntimeError(f"Login failed (status {resp.status_code}): {msg}")
        log.info("Logged in as %s", USERNAME)

    def fetch_citations(self) -> list[dict]:
        """Parse /Account/Citations into a list of citation summaries."""
        r = self._get("/Account/Citations")
        soup = BeautifulSoup(r.text, "html.parser")
        table = soup.find("table", id="citations-list-table")
        out: list[dict] = []
        if not table:
            log.warning("Citations table not found - layout may have changed.")
            return out
        for tr in table.find_all("tr", id=re.compile(r"^citation\d+")):
            tds = tr.find_all("td")
            if len(tds) < 6:
                continue
            link = tds[0].find("a")
            if not link:
                continue
            href = link.get("href", "")
            out.append(
                {
                    "row_id": tr.get("id", ""),
                    "uid": re.sub(r"\D", "", tr.get("id", "")),
                    "number": link.get_text(strip=True),
                    "status": tds[1].get_text(strip=True),
                    "balance": tds[2].get_text(strip=True),
                    "issue_date": tds[3].get_text(strip=True),
                    "plate": tds[4].get_text(strip=True),  # masked by the portal
                    "location": tds[5].get_text(strip=True),
                    "detail_path": href,
                    "detail_url": urljoin(BASE_URL + "/", href.lstrip("/")),
                }
            )
        log.info("Found %d citations on portal.", len(out))
        return out

    def fetch_detail(self, citation: dict) -> dict:
        """Fetch and parse a citation detail page; merge into the summary dict."""
        r = self._get(citation["detail_path"])
        soup = BeautifulSoup(r.text, "html.parser")
        detail = dict(citation)

        dt = soup.find("table", class_="citationDetails")
        fields: dict[str, str] = {}
        if dt:
            for tr in dt.find_all("tr"):
                tds = tr.find_all("td")
                if len(tds) >= 2:
                    label = tds[0].get_text(strip=True)
                    value = tds[1].get_text(strip=True)
                    if label:
                        fields[label] = value
        detail["fields"] = fields
        detail["description"] = fields.get("Description", "")
        detail["responsible_party"] = fields.get("Responsible Party", "")
        if fields.get("Location"):
            detail["location"] = fields["Location"]

        # Attachments: <li>Photo [<a href="/cmn/displaydocument.aspx?...">name</a>]</li>
        attachments = []
        for a in soup.select("a[href*='displaydocument']"):
            attachments.append(
                {
                    "name": a.get_text(strip=True),
                    "path": a["href"],
                    "url": urljoin(BASE_URL + "/", a["href"].lstrip("/")),
                }
            )
        detail["attachments"] = attachments

        # The portal only exposes an issue DATE. The photo filenames, however,
        # embed the capture time (IMG_MMDDYYYY_HHMMSS), which is effectively when
        # the ticket was written. Use the earliest photo as the issue timestamp.
        photo_times = []
        for att in attachments:
            m = re.search(r"IMG_(\d{2})(\d{2})(\d{4})_(\d{2})(\d{2})(\d{2})", att["name"])
            if not m:
                continue
            mo, da, yr, hh, mm, ss = (int(g) for g in m.groups())
            try:
                photo_times.append(datetime(yr, mo, da, hh, mm, ss))
            except ValueError:
                pass
        if photo_times:
            earliest = min(photo_times)
            detail["issue_timestamp"] = earliest.strftime("%m/%d/%Y %I:%M:%S %p")
            detail["issue_time"] = earliest.strftime("%I:%M:%S %p")
            detail["issue_timestamp_source"] = "earliest attachment photo"
        else:
            detail["issue_timestamp"] = detail.get("issue_date", "")
            detail["issue_time"] = ""
            detail["issue_timestamp_source"] = "date only (no photo timestamp)"

        loc = detail.get("location", "")
        if loc:
            query = quote_plus(f"{loc}, {MAPS_CITY}")
            detail["maps_url"] = f"https://www.google.com/maps/search/?api=1&query={query}"
        else:
            detail["maps_url"] = ""
        return detail

    def download_attachment(self, url: str, dest: Path) -> bool:
        try:
            r = self.s.get(url, timeout=60)
            r.raise_for_status()
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(r.content)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("Failed to download %s: %s", url, e)
            return False


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #


STATE_BACKUP = STATE_FILE.with_name(STATE_FILE.name + ".bak")


class StateError(RuntimeError):
    """State exists but can't be read. Never treat this as a first run."""


def _read_state_file(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except Exception as e:  # noqa: BLE001
        log.warning("State file %s unreadable: %s", path, e)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("seen"), dict):
        log.warning("State file %s has unexpected shape; ignoring.", path)
        return None
    return data


def load_state() -> dict:
    """Load state, falling back to the backup copy.

    If state *should* exist (a state file, backup, or downloaded citation
    folders are present) but none of it is readable, raise StateError rather
    than starting over, because starting over would re-email everything.
    """
    for path in (STATE_FILE, STATE_BACKUP):
        data = _read_state_file(path)
        if data is not None:
            if path is STATE_BACKUP:
                log.warning("Recovered state from backup %s.", path)
            return data

    has_history = (
        STATE_FILE.exists()
        or STATE_BACKUP.exists()
        or (CITATIONS_DIR.is_dir() and any(CITATIONS_DIR.iterdir()))
    )
    if has_history:
        raise StateError(
            f"State in {DATA_DIR} is missing or corrupt but prior history exists. "
            "Refusing to run (would re-send old citations). Fix or remove "
            f"{STATE_FILE} / {STATE_BACKUP}, or remove {CITATIONS_DIR} to "
            "start genuinely fresh."
        )
    return {"seen": {}, "first_run_done": False}


def save_state(state: dict) -> None:
    """Atomically write state: temp file + fsync + rename.

    A failure (e.g. disk full) leaves the previous state.json untouched instead
    of a truncated file. The previous good copy is kept as state.json.bak.
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, indent=2, sort_keys=True)
    tmp = STATE_FILE.with_name(f".{STATE_FILE.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        if _read_state_file(STATE_FILE) is not None:
            os.replace(STATE_FILE, STATE_BACKUP)
        os.replace(tmp, STATE_FILE)
        try:
            dfd = os.open(DATA_DIR, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    finally:
        tmp.unlink(missing_ok=True)


def safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", s).strip("_") or "unnamed"


def cutoff_date() -> date:
    """Earliest issue date that still gets processed/emailed."""
    if CUTOFF_DATE:
        return datetime.strptime(CUTOFF_DATE.strip(), "%Y-%m-%d").date()
    return datetime.now().date() - timedelta(days=CUTOFF_DAYS)


def issued_on_or_after(issue_str: str, cutoff: date) -> bool:
    """Citation issue dates look like MM/DD/YYYY. Unparseable -> don't suppress."""
    try:
        return datetime.strptime(issue_str.strip(), "%m/%d/%Y").date() >= cutoff
    except (ValueError, AttributeError):
        log.warning("Could not parse issue date %r; not suppressing.", issue_str)
        return True


# --------------------------------------------------------------------------- #
# Output + email
# --------------------------------------------------------------------------- #


def persist_citation(portal: T2Portal, detail: dict) -> dict:
    """Write details.json + a human-readable summary and download photos."""
    folder = CITATIONS_DIR / safe_name(detail["number"])
    folder.mkdir(parents=True, exist_ok=True)

    saved_images: list[str] = []
    if DOWNLOAD_IMAGES:
        for i, att in enumerate(detail.get("attachments", []), 1):
            fname = safe_name(att["name"]) or f"photo_{i}.jpg"
            if "." not in fname:
                fname += ".jpg"
            dest = folder / fname
            if portal.download_attachment(att["url"], dest):
                saved_images.append(str(dest))
    detail["saved_images"] = saved_images

    (folder / "details.json").write_text(json.dumps(detail, indent=2))

    lines = [
        f"Citation #:        {detail.get('number','')}",
        f"License plate:     {detail.get('plate','')}  (masked by portal)",
        f"Status:            {detail.get('status','')}",
        f"Balance:           {detail.get('balance','')}",
        f"Issue date:        {detail.get('issue_date','')}",
        f"Issue timestamp:   {detail.get('issue_timestamp','')}  ({detail.get('issue_timestamp_source','')})",
        f"Description:        {detail.get('description','')}",
        f"Location:          {detail.get('location','')}",
        f"Google Maps:       {detail.get('maps_url','')}",
        f"Responsible party: {detail.get('responsible_party','')}",
        f"Detail link:       {detail.get('detail_url','')}",
        "",
        "Photos:",
    ]
    for att in detail.get("attachments", []):
        lines.append(f"  - {att['name']}: {att['url']}")
    (folder / "summary.txt").write_text("\n".join(lines) + "\n")

    log.info("Saved citation %s (%d photos) -> %s",
             detail.get("number"), len(saved_images), folder)
    return detail


def build_email(new_details: list[dict]) -> tuple[str, str, list[dict]]:
    """Return (plain_text, html, inline_images).

    inline_images is a list of {cid, path, subtype} for photos embedded in the
    HTML via `cid:` references (so they render inside the email body).
    """
    inline_images: list[dict] = []
    plain = [f"{len(new_details)} new parking citation(s) found.\n"]
    html = [
        "<html><body style='font-family:Arial,sans-serif'>",
        f"<h2>{len(new_details)} new parking citation(s)</h2>",
    ]
    for d in new_details:
        plain += [
            "=" * 50,
            f"Citation #:    {d.get('number','')}",
            f"License plate: {d.get('plate','')} (masked)",
            f"Status:        {d.get('status','')}",
            f"Balance:       {d.get('balance','')}",
            f"Issue date:    {d.get('issue_date','')}",
            f"Issue time:    {d.get('issue_timestamp','')}  ({d.get('issue_timestamp_source','')})",
            f"Description:   {d.get('description','')}",
            f"Location:      {d.get('location','')}",
            f"Google Maps:   {d.get('maps_url','')}",
            f"Detail link:   {d.get('detail_url','')}",
            "Photos:",
        ]
        for att in d.get("attachments", []):
            plain.append(f"  - {att['name']}: {att['url']}")
        plain.append("")

        # Embed downloaded photos inline; fall back to links if none on disk.
        photos_html = ""
        for img_path in d.get("saved_images", []):
            p = Path(img_path)
            if not p.exists():
                continue
            subtype = (mimetypes.guess_type(p.name)[0] or "image/jpeg").split("/")[-1]
            cid = make_msgid(domain="parking.local")[1:-1]  # strip < >
            inline_images.append({"cid": cid, "path": str(p), "subtype": subtype})
            photos_html += (
                "<div style='margin:6px 0'>"
                f"<img src='cid:{cid}' style='max-width:480px;height:auto;"
                "border:1px solid #ddd;border-radius:4px'><br>"
                f"<span style='font-size:11px;color:#666'>{p.name}</span></div>"
            )
        if not photos_html:
            photos_html = "".join(
                f"<div><a href='{att['url']}'>{att['name']}</a></div>"
                for att in d.get("attachments", [])
            ) or "<div>(none)</div>"

        html += [
            "<div style='border:1px solid #ccc;border-radius:6px;padding:12px;margin:10px 0'>",
            f"<h3 style='margin:0 0 8px'>Citation #{d.get('number','')}</h3>",
            "<table style='border-collapse:collapse'>",
            f"<tr><td><b>License plate</b></td><td>{d.get('plate','')} (masked)</td></tr>",
            f"<tr><td><b>Status</b></td><td>{d.get('status','')}</td></tr>",
            f"<tr><td><b>Balance</b></td><td>{d.get('balance','')}</td></tr>",
            f"<tr><td><b>Issue date</b></td><td>{d.get('issue_date','')}</td></tr>",
            f"<tr><td><b>Issue time</b></td><td>{d.get('issue_timestamp','')} "
            f"<span style='font-size:11px;color:#888'>({d.get('issue_timestamp_source','')})</span></td></tr>",
            f"<tr><td><b>Description</b></td><td>{d.get('description','')}</td></tr>",
            f"<tr><td><b>Location</b></td><td>{d.get('location','')} "
            f"(<a href='{d.get('maps_url','')}'>map</a>)</td></tr>",
            f"<tr><td><b>Detail</b></td><td><a href='{d.get('detail_url','')}'>open in portal</a></td></tr>",
            "</table>",
            f"<p><b>Photos:</b></p>{photos_html}",
            "</div>",
        ]
    html.append("</body></html>")
    return "\n".join(plain), "\n".join(html), inline_images


def send_email(subject: str, plain: str, html: str, inline_images: list[dict] | None = None) -> None:
    if not EMAIL_ENABLED:
        log.info("Email not configured (SMTP_HOST/EMAIL_TO); skipping send.")
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = EMAIL_FROM
    msg["To"] = ", ".join(EMAIL_TO)
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(plain)
    msg.add_alternative(html, subtype="html")

    # Attach inline images as related parts of the HTML alternative.
    html_part = msg.get_payload()[-1]
    for img in inline_images or []:
        try:
            data = Path(img["path"]).read_bytes()
            html_part.add_related(
                data, maintype="image", subtype=img["subtype"], cid=f"<{img['cid']}>"
            )
        except Exception as e:  # noqa: BLE001
            log.warning("Could not embed image %s: %s", img.get("path"), e)
    try:
        if SMTP_SSL:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as srv:
                if SMTP_USER:
                    srv.login(SMTP_USER, SMTP_PASS)
                srv.send_message(msg)
        else:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as srv:
                srv.ehlo()
                if srv.has_extn("starttls"):
                    srv.starttls()
                    srv.ehlo()
                if SMTP_USER:
                    srv.login(SMTP_USER, SMTP_PASS)
                srv.send_message(msg)
        log.info("Sent email to %s", ", ".join(EMAIL_TO))
    except Exception as e:  # noqa: BLE001
        log.error("Failed to send email: %s", e)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #


def main() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        state = load_state()
    except StateError as e:
        log.error("%s", e)
        return 1
    seen: dict = state.setdefault("seen", {})

    portal = T2Portal()
    for attempt in range(1, 4):
        try:
            portal.login()
            citations = portal.fetch_citations()
            break
        except Exception as e:  # noqa: BLE001
            log.warning("Attempt %d failed: %s", attempt, e)
            if attempt == 3:
                log.error("Giving up after 3 attempts.")
                return 1
            time.sleep(5)

    now = datetime.now(timezone.utc).isoformat()
    new_citations = [c for c in citations if c["number"] not in seen]
    log.info("%d new citation(s).", len(new_citations))

    # First run: baseline silently unless explicitly told to notify.
    first_run = not state.get("first_run_done")
    if first_run and not NOTIFY_ON_FIRST_RUN:
        for c in citations:
            seen[c["number"]] = {"first_seen": now, "status": c["status"], "baseline": True}
        state["first_run_done"] = True
        save_state(state)
        log.info("First run: baselined %d citations (no email). "
                 "Set NOTIFY_ON_FIRST_RUN=true to process existing ones.", len(citations))
        return 0

    # Apply the issue-date cutoff: older citations are recorded as seen but
    # never downloaded or emailed.
    cutoff = cutoff_date()
    to_process = []
    skipped_old = 0
    for c in new_citations:
        if issued_on_or_after(c["issue_date"], cutoff):
            to_process.append(c)
        else:
            seen[c["number"]] = {
                "first_seen": now,
                "status": c["status"],
                "issue_date": c["issue_date"],
                "skipped_before_cutoff": True,
            }
            skipped_old += 1
    log.info("Cutoff %s: %d to process, %d skipped as issued before cutoff.",
             cutoff.isoformat(), len(to_process), skipped_old)

    processed = []
    for c in to_process:
        try:
            detail = portal.fetch_detail(c)
            detail = persist_citation(portal, detail)
            processed.append(detail)
        except Exception as e:  # noqa: BLE001
            log.error("Failed to process citation %s: %s", c.get("number"), e)
            continue
        seen[c["number"]] = {
            "first_seen": now,
            "status": c["status"],
            "balance": c["balance"],
        }

    # Only touch the disk when something changed; a no-op poll shouldn't write.
    if new_citations or not state.get("first_run_done"):
        state["first_run_done"] = True
        save_state(state)  # raises on failure, so we never email unrecorded citations

    if processed:
        subject = f"[Parking] {len(processed)} new citation(s)"
        plain, html, inline_images = build_email(processed)
        send_email(subject, plain, html, inline_images)
    else:
        log.info("Nothing new to report.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
