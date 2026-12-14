# Columbia Parking Monitor

Get an email when a new ticket appears in your Columbia, South Carolina parking account. The monitor checks your account, saves the details and photos locally, and includes the ticket location and a map link in the email.

## Run once

Install [uv](https://docs.astral.sh/uv/) and run the following in the project folder.

```sh
cp config.example.env .env
chmod 600 .env
```

Set `T2_USERNAME` and `T2_PASSWORD` in `.env` for your own account. To receive email, fill in the SMTP settings and sender and recipient addresses. Leave `SMTP_HOST` empty to save new tickets locally without sending email.

```sh
uv run parking_monitor.py
```

The first run records existing tickets in `data/state.json`. Subsequent runs save new tickets under `data/citations/`. Keep that folder and your `.env` file private. The photos, email and logs can contain personal information.

- Set `NOTIFY_ON_FIRST_RUN=true` to include existing tickets on the first run.
- By default, the monitor skips tickets more than ten days old. Change `CUTOFF_DAYS` or set `CUTOFF_DATE` to a date in YYYY-MM-DD format.
- Set `DOWNLOAD_IMAGES=false` to skip the photos.

## Schedule checks on Linux

For a user timer, check the paths in `columbia-parking.service` first. The defaults assume that the project is in `~/columbia-parking` and uv is in `~/.local/bin`.

```sh
mkdir -p ~/.config/systemd/user
cp columbia-parking.service columbia-parking.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now columbia-parking.timer
journalctl --user -u columbia-parking.service
```

The user timer checks every 15 minutes. For a system service, review `install.sh` and `uninstall.sh`. The system installer uses a five-minute timer and sets the cutoff date to the day before installation.
