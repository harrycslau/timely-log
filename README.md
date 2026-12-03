# Timely-Log (v2 Python + SQLite)

Lightweight personal time-tracking web app backed by Python (Flask + SQLite) and Gunicorn, with row insert/delete, focused-session timers (`10m`/`25m`/`40m` gems), and summary charts.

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

On startup, `app.py` automatically migrates existing v1 SQLite databases (adding `sort_order`, `gem`, `is_finalized`, and `is_active` columns without disturbing existing records or ordering) and enables SQLite WAL mode.

## Requirements

* Python 3.10+ (with standard-library `sqlite3` and `zoneinfo`)
* Pinned runtime packages in `requirements.txt` (`Flask==3.1.3`, `gunicorn==27.0.1`)
* Pinned test packages in `requirements-dev.txt` (`pytest==9.2.0`)
* Node.js 18+ on `PATH` (required to run the frontend race tests in `tests/test_frontend_race.py`)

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

## VPS Deployment & Rollback Runbook (`/tools/timelylog/`)

### 1. Pre-Flight & Initial Server Setup on VPS
* Verify Python 3.10+ and `sqlite3` CLI (`python3 --version`, `sqlite3 --version`).
* Create the dedicated service user and app directory (kept separate from `public_html` so v1 PHP files and the SQLite DB are never exposed directly):
  ```bash
  sudo useradd --system --no-create-home --shell /usr/sbin/nologin timelylog
  sudo git clone -b v2-python https://github.com/harrycslau/timely-log /opt/timelylog
  cd /opt/timelylog
  sudo python3 -m venv .venv
  sudo .venv/bin/pip install -r requirements.txt
  sudo chown -R timelylog:timelylog /opt/timelylog
  ```
* Inspect production DB integrity:
  ```bash
  sqlite3 /var/www/met.org.hk/public_html/tools/timelylog/data/app.db "PRAGMA quick_check;"
  ```
* Store production SQLite DB outside `public_html` at `/var/lib/timelylog/app.db` owned by `timelylog:timelylog`, with write permission on `/var/lib/timelylog` so SQLite can manage `-wal` and `-shm` sidecar files.
* Before switching traffic, test `timelylog.service` against a **copy** of production `app.db` and compare `getSummary` output against `v1-php` `load.php`.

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

Inspect logs with `sudo journalctl -u timelylog -f`.

### 3. Nginx Subpath & Access Control (`met.org.hk`)
Preserve existing server/location authentication (`auth_basic` / IP allowlist) and TLS directives, then proxy `/tools/timelylog/`:

```nginx
location = /tools/timelylog {
    return 301 /tools/timelylog/;
}

location /tools/timelylog/ {
    proxy_pass http://127.0.0.1:8010/;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-Prefix /tools/timelylog;
}
```

### 4. Cutover Procedure
1. **Block new traffic to PHP:** Temporarily return `503` on `/tools/timelylog/` in Nginx and reload (`sudo nginx -t && sudo systemctl reload nginx`).
2. **Drain / stop active PHP writers:** Ensure any already-running PHP-FPM requests finish or stop/reload the PHP-FPM pool (or confirm no process holds `app.db` open for writing via `sudo lsof /var/www/met.org.hk/public_html/tools/timelylog/data/app.db`).
3. **Retain an immutable pre-cutover backup:**
   ```bash
   sudo mkdir -p /var/backups/timelylog
   sudo sqlite3 /var/www/met.org.hk/public_html/tools/timelylog/data/app.db ".backup '/var/backups/timelylog/app-pre-v2.db'"
   sudo chmod 444 /var/backups/timelylog/app-pre-v2.db
   ```
4. **Create and verify the live v2 database copy before switching traffic:**
   * **Option A (keep the VPS's live PHP database):**
     ```bash
     sudo mkdir -p /var/lib/timelylog
     sudo sqlite3 /var/www/met.org.hk/public_html/tools/timelylog/data/app.db ".backup '/var/lib/timelylog/app.db'"
     ```
   * **Option B (upload your local Mac `data/app.db` instead):**
     On your Mac (after stopping any local Gunicorn instance):
     ```bash
     scp data/app.db admin_user@met.org.hk:/tmp/app.db
     ```
     Then on the VPS:
     ```bash
     sudo mkdir -p /var/lib/timelylog
     sudo mv /tmp/app.db /var/lib/timelylog/app.db
     ```
   * Verify integrity, row counts, and permissions:
     ```bash
     sudo sqlite3 /var/lib/timelylog/app.db "PRAGMA quick_check;"
     sudo sqlite3 /var/lib/timelylog/app.db "SELECT (SELECT COUNT(*) FROM records), (SELECT COUNT(*) FROM categories);"
     sudo chown -R timelylog:timelylog /var/lib/timelylog
     sudo chmod 750 /var/lib/timelylog
     sudo chmod 640 /var/lib/timelylog/app.db
     ```
     Compare the row counts against the source database before proceeding.
5. **Start and verify Python backend locally before routing live traffic:**
   ```bash
   sudo systemctl enable --now timelylog
   curl -fsS -X POST http://127.0.0.1:8010/api/save -d "action=getCategories"
   ```
6. **Switch Nginx and smoke-test:** Replace the temporary `503` block with the `/tools/timelylog/` `proxy_pass` block, run `sudo nginx -t && sudo systemctl reload nginx`, and verify `/tools/timelylog`, `/tools/timelylog/`, `/tools/timelylog/summary.htm`, `/tools/timelylog/manifest.json`, both icon PNGs, `api/save`, `api/load`, and existing Nginx auth/access rules.

### 5. Rollback Procedure (Preserving Post-Cutover Writes)
1. Briefly block writes in Nginx (`503` on `/tools/timelylog/`) and stop `timelylog`:
   ```bash
   sudo systemctl stop timelylog
   ```
2. Copy the **current** Python DB back to PHP's DB path using `.backup` (do **not** overwrite with `/var/backups/timelylog/app-pre-v2.db` if writes occurred after cutover):
   ```bash
   sqlite3 /var/lib/timelylog/app.db ".backup '/var/www/met.org.hk/public_html/tools/timelylog/data/app.db'"
   sqlite3 /var/www/met.org.hk/public_html/tools/timelylog/data/app.db "PRAGMA quick_check;"
   ```
3. Verify PHP file/dir ownership on `data/`, restore the PHP Nginx config, reload Nginx, and verify `v1-php`.

### 6. Updating After `git push`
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

### 7. Summary Behavior & Historical Data Notes
* **Negative/inverted ranges:** v2 validates new boundaries (`newRecord`, `updateTimeBoundary`, `updateField`) so `starttime <= endtime`. In `getSummary`, historical rows with `starttime >= endtime` clamp to `0.0h` instead of PHP's negative-hour calculation (e.g., on the local 2,491-row DB, 14 historical rows caused PHP totals to be lower by `21.00h` on `事業發展`, `35.02h` on `個人提升`, `11.67h` on orphaned `其他` which showed `-11.43h` in PHP, `3.47h` on `博士研究`, and `32.32h` on `家庭活動`). Review/fix any such rows in production `app.db` on a staging copy if needed before cutover.
