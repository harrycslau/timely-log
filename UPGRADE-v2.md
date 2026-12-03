# Timely-Log v1 (PHP) → v2 (Python) Migration Guide

This guide covers migrating an existing `v1-php` deployment at `/var/www/met.org.hk/public_html/tools/timelylog` to `v2-python` (`/opt/timelylog` + `/var/lib/timelylog/app.db`), including rollback and historical data notes.

For fresh setup and routine maintenance commands, see [README.md](README.md).

## 1. Pre-Flight Check
* Inspect the live v1 SQLite database integrity:
  ```bash
  sqlite3 /var/www/met.org.hk/public_html/tools/timelylog/data/app.db "PRAGMA quick_check;"
  ```
* Set up `/opt/timelylog`, the `timelylog` service user, `/etc/systemd/system/timelylog.service`, and the Nginx `location ^~ /tools/timelylog/` block as described in [README.md](README.md) (before switching Nginx traffic, test `timelylog` against a **copy** of production `app.db` and compare `getSummary` output against `v1-php` `load.php`).

## 2. Cutover Procedure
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
6. **Switch Nginx and smoke-test:** Replace the temporary `503` block with the `location ^~ /tools/timelylog/` `proxy_pass` block, run `sudo nginx -t && sudo systemctl reload nginx`, and verify `/tools/timelylog`, `/tools/timelylog/`, `/tools/timelylog/summary.htm`, `/tools/timelylog/manifest.json`, both icon PNGs, `api/save`, `api/load`, and existing Nginx auth/access rules.
7. **Archive v1 PHP files** (optional, once v2 is verified):
   ```bash
   sudo mv /var/www/met.org.hk/public_html/tools/timelylog /var/backups/timelylog/v1-php-archive
   ```

## 3. Rollback Procedure (Preserving Post-Cutover Writes)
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

## 4. Summary Behavior & Historical Data Notes
* **Automatic schema migration:** On startup, `app.py` adds `sort_order`, `gem`, `is_finalized`, and `is_active` columns if missing and backfills existing rows without disturbing records or ordering.
* **Negative/inverted ranges:** v2 validates new boundaries (`newRecord`, `updateTimeBoundary`, `updateField`) so `starttime <= endtime`. In `getSummary`, historical rows with `starttime >= endtime` clamp to `0.0h` instead of PHP's negative-hour calculation (e.g., on the local 2,491-row DB, 14 historical rows caused PHP totals to be lower by `21.00h` on `事業發展`, `35.02h` on `個人提升`, `11.67h` on orphaned `其他` which showed `-11.43h` in PHP, `3.47h` on `博士研究`, and `32.32h` on `家庭活動`). Review/fix any such rows in production `app.db` on a staging copy if needed before cutover.
