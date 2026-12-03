# Timely-Log (v2 Python + SQLite)

Lightweight personal time-tracking web app backed by Python (Flask + SQLite) and Gunicorn, with row insert/delete, focused-session timers (`10m`/`25m`/`40m` gems), and summary charts.

*(Migrating from `v1-php`? See [UPGRADE-v2.md](UPGRADE-v2.md).)*

## Project Structure

```text
timely-log/
├── app.py                  # Flask server, SQLite schema migration, JSON API
├── requirements.txt        # Pinned runtime deps (Flask, gunicorn)
├── requirements-dev.txt    # Pinned test deps (pytest)
├── static/
│   ├── index.htm           # Main log UI, focus timer, modals
│   ├── summary.htm         # Standalone summary chart page
│   ├── manifest.json       # PWA manifest
│   └── assets/icons/       # App icons
├── tests/
│   ├── test_app.py         # Backend API, schema, summary & concurrency tests
│   └── test_frontend_race.py # Simulated-DOM JS queue, timer & layout tests
└── data/
    └── app.db              # Local dev SQLite database (gitignored)
```

On startup, `app.py` initializes the SQLite schema (adding `sort_order`, `gem`, `is_finalized`, and `is_active` if missing) and enables SQLite WAL mode.

## Requirements

* Python 3.10+ (with standard-library `sqlite3` and `zoneinfo`)
* Pinned runtime packages in `requirements.txt` (`Flask==3.1.3`, `gunicorn==27.0.1`)
* Pinned test packages in `requirements-dev.txt` (`pytest==9.2.0`)
* Node.js 18+ on `PATH` (test-only: required to run `tests/test_frontend_race.py`)

## Local Development & Testing

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -v
```

Run locally against `data/app.db` (or set `TIMELYLOG_DB_PATH`):

```bash
.venv/bin/gunicorn -w 2 -b 127.0.0.1:8010 app:app
```
or for testing:
```bash
TIMELYLOG_DB_PATH=/tmp/timelylog-review-copy.db \
  .venv/bin/gunicorn -w 2 -b 127.0.0.1:8010 app:app
```

## VPS Initial Setup & Maintenance

### 1. Create Service User, App Directory & Database Directory
```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin timelylog
sudo git clone https://github.com/harrycslau/timely-log /opt/timelylog
cd /opt/timelylog
sudo python3 -m venv .venv
sudo .venv/bin/pip install -r requirements.txt
sudo chown -R timelylog:timelylog /opt/timelylog

sudo mkdir -p /var/lib/timelylog
sudo chown -R timelylog:timelylog /var/lib/timelylog
sudo chmod 750 /var/lib/timelylog
```

### 2. `systemd` Service (`/etc/systemd/system/timelylog.service`)
```ini
[Unit]
Description=Timely-Log Gunicorn Service
After=network.target

[Service]
User=timelylog
Group=timelylog
WorkingDirectory=/opt/timelylog
Environment="TIMELYLOG_DB_PATH=/var/lib/timelylog/app.db"
ExecStart=/opt/timelylog/.venv/bin/gunicorn -w 2 -b 127.0.0.1:8010 app:app
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

Enable, start, and inspect logs:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now timelylog
sudo journalctl -u timelylog -f
```

### 3. Nginx Subpath (`/tools/timelylog/`)
Preserve existing server/location authentication and TLS directives, and add inside the `server` block (above `location /`):

```nginx
location = /tools/timelylog {
    return 301 /tools/timelylog/;
}

location ^~ /tools/timelylog/ {
    proxy_pass http://127.0.0.1:8010/;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-Prefix /tools/timelylog;
}
```

Test and reload Nginx:
```bash
sudo nginx -t && sudo systemctl reload nginx
```

### 4. Routine Updates After `git push`
Create `/usr/local/bin/timelylog-update` once on the VPS:

```bash
sudo tee /usr/local/bin/timelylog-update >/dev/null <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

BACKUP_DIR="/var/backups/timelylog"
STAMP="$(date +%Y%m%d-%H%M%S)"

sudo mkdir -p "$BACKUP_DIR"
sudo /opt/timelylog/.venv/bin/python -c "
import sqlite3
src = sqlite3.connect('/var/lib/timelylog/app.db')
dst = sqlite3.connect('$BACKUP_DIR/app-$STAMP.db')
src.backup(dst)
dst.close()
src.close()
"
sudo chmod 440 "$BACKUP_DIR/app-$STAMP.db"

cd /opt/timelylog
sudo -u timelylog git pull --ff-only
sudo -u timelylog .venv/bin/pip install -r requirements.txt
sudo systemctl restart timelylog
sudo systemctl status timelylog --no-pager
EOF
sudo chmod +x /usr/local/bin/timelylog-update
```

After pushing changes from your Mac (`git push`), SSH into your VPS and run from any directory:

```bash
timelylog-update
```
