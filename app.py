"""Timely-Log Python backend powered by Flask and SQLite."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from flask import Flask, Response, jsonify, request, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DEFAULT_DB_PATH = BASE_DIR / "data" / "app.db"
HELSINKI_TZ = ZoneInfo("Europe/Helsinki")

TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HEX_COLOR_RE = re.compile(r"^#?(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3})$")

ALLOWED_UPDATE_FIELDS = frozenset(
    {"starttime", "endtime", "category", "subcategory", "detail"}
)
FALLBACK_COLOR = "#cccccc"

logger = logging.getLogger(__name__)


def _default_now_hhmm() -> str:
    return datetime.now(HELSINKI_TZ).strftime("%H:%M")


def _is_valid_date(value: str) -> bool:
    if not DATE_RE.match(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _is_valid_time(value: str) -> bool:
    return bool(TIME_RE.match(value))


def _parse_positive_int(raw: str | None) -> int | None:
    if raw is None or not raw.strip().isdigit():
        return None
    val = int(raw.strip())
    return val if val > 0 else None


def _time_to_minutes(hhmm: str) -> int | None:
    if not _is_valid_time(hhmm):
        return None
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def _calculate_hours(starttime: str, endtime: str) -> float:
    """Compute wall-clock duration in hours; clamp invalid/inverted times to 0.0."""
    start_min = _time_to_minutes(starttime)
    end_min = _time_to_minutes(endtime)
    if start_min is None or end_min is None:
        logger.warning("Unparseable record time range: %r -> %r", starttime, endtime)
        return 0.0
    if end_min <= start_min:
        logger.warning(
            "Non-positive record time range (%s -> %s); clamping to 0.0h",
            starttime,
            endtime,
        )
        return 0.0
    return (end_min - start_min) / 60.0


def _adjust_color(hex_color: str, index: int, total: int) -> str:
    """Convert hex color to rgba with opacity stepped by subcategory index."""
    cleaned = (hex_color or "").strip()
    if not HEX_COLOR_RE.match(cleaned):
        cleaned = FALLBACK_COLOR
    hex_digits = cleaned.lstrip("#")
    if len(hex_digits) == 3:
        hex_digits = "".join(ch * 2 for ch in hex_digits)
    r = int(hex_digits[0:2], 16)
    g = int(hex_digits[2:4], 16)
    b = int(hex_digits[4:6], 16)
    factor = 1.0 - (index / (total + 1)) * 0.5
    return f"rgba({r}, {g}, {b}, {factor:.6f})"


def _ok(data: Any = None) -> Response:
    payload: dict[str, Any] = {"status": "ok"}
    if data is not None:
        payload["data"] = data
    return jsonify(payload)


def _error(message: str) -> Response:
    return jsonify({"status": "error", "message": message})


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def _tx(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Run a database operation inside an explicit BEGIN IMMEDIATE transaction."""
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def _init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # WAL mode must be set outside an explicit transaction.
    conn = _connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    finally:
        conn.close()

    with _tx(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT,
                starttime TEXT,
                endtime TEXT,
                category TEXT,
                subcategory TEXT,
                detail TEXT,
                sort_order INTEGER
            )
            """
        )
        rec_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(records)").fetchall()
        }
        if "sort_order" not in rec_cols:
            conn.execute("ALTER TABLE records ADD COLUMN sort_order INTEGER")
        conn.execute("UPDATE records SET sort_order = id WHERE sort_order IS NULL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                Category TEXT,
                Color TEXT,
                Subcategories TEXT
            )
            """
        )


def _next_sort_order(conn: sqlite3.Connection, date_str: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(COALESCE(sort_order, id)), 0) + 1 AS next_ord "
        "FROM records WHERE date = ?",
        (date_str,),
    ).fetchone()
    return int(row["next_ord"])


def _get_records_for_date(conn: sqlite3.Connection, date_str: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, date, starttime, endtime, category, subcategory, detail "
        "FROM records WHERE date = ? "
        "ORDER BY COALESCE(sort_order, id) ASC, id ASC",
        (date_str,),
    ).fetchall()
    return [dict(row) for row in rows]


def _insert_default_record(conn: sqlite3.Connection, date_str: str) -> None:
    sort_order = _next_sort_order(conn, date_str)
    conn.execute(
        "INSERT INTO records (date, starttime, endtime, category, subcategory, detail, sort_order) "
        "VALUES (?, '00:00', '23:59', '', '', '', ?)",
        (date_str, sort_order),
    )


def _handle_get_records(db_path: Path) -> Response:
    date_str = request.form.get("date", "").strip()
    if not _is_valid_date(date_str):
        return _error("Invalid date.")
    with _tx(db_path) as conn:
        records = _get_records_for_date(conn, date_str)
        if not records:
            _insert_default_record(conn, date_str)
            records = _get_records_for_date(conn, date_str)
    return _ok(records)


def _handle_new_record(db_path: Path, now_hhmm_fn: Callable[[], str]) -> Response:
    date_str = request.form.get("date", "").strip()
    if not _is_valid_date(date_str):
        return _error("Invalid date.")
    now = now_hhmm_fn()
    now_min = _time_to_minutes(now)
    if now_min is None:
        return _error("Invalid current time.")
    with _tx(db_path) as conn:
        records = _get_records_for_date(conn, date_str)
        if not records:
            _insert_default_record(conn, date_str)
        else:
            last_record = records[-1]
            last_start = last_record["starttime"] or ""
            last_start_min = _time_to_minutes(last_start)
            if last_start_min is not None and now_min < last_start_min:
                return _error(
                    f"Current time ({now}) is earlier than the last record's start time ({last_start})."
                )
            sort_order = _next_sort_order(conn, date_str)
            conn.execute(
                "UPDATE records SET endtime = ? WHERE id = ?",
                (now, last_record["id"]),
            )
            conn.execute(
                "INSERT INTO records (date, starttime, endtime, category, subcategory, detail, sort_order) "
                "VALUES (?, ?, '23:59', '', '', '', ?)",
                (date_str, now, sort_order),
            )
    return _ok()


def _handle_insert_record_above(db_path: Path) -> Response:
    date_str = request.form.get("date", "").strip()
    record_id = _parse_positive_int(request.form.get("recordId"))
    if not _is_valid_date(date_str):
        return _error("Invalid date.")
    if record_id is None:
        return _error("Invalid recordId.")

    with _tx(db_path) as conn:
        target = conn.execute(
            "SELECT id, starttime, COALESCE(sort_order, id) AS ord "
            "FROM records WHERE id = ? AND date = ?",
            (record_id, date_str),
        ).fetchone()
        if target is None:
            return _error("Record not found.")

        target_ord = int(target["ord"])
        boundary_time = target["starttime"] or "00:00"
        conn.execute(
            "UPDATE records SET sort_order = COALESCE(sort_order, id) + 1 "
            "WHERE date = ? AND COALESCE(sort_order, id) >= ?",
            (date_str, target_ord),
        )
        conn.execute(
            "INSERT INTO records (date, starttime, endtime, category, subcategory, detail, sort_order) "
            "VALUES (?, ?, ?, '', '', '', ?)",
            (date_str, boundary_time, boundary_time, target_ord),
        )
    return _ok()


def _handle_update_field(db_path: Path) -> Response:
    date_str = request.form.get("date", "").strip()
    record_id = _parse_positive_int(request.form.get("recordId"))
    field = request.form.get("field", "").strip()
    value = request.form.get("value", "")

    if not _is_valid_date(date_str):
        return _error("Invalid date.")
    if record_id is None:
        return _error("Invalid recordId.")
    if field not in ALLOWED_UPDATE_FIELDS:
        return _error("Invalid field.")
    if field in {"starttime", "endtime"}:
        value = value.strip()
        if not _is_valid_time(value):
            return _error("Invalid time format.")

    with _tx(db_path) as conn:
        if field in {"starttime", "endtime"}:
            row = conn.execute(
                "SELECT starttime, endtime FROM records WHERE id = ? AND date = ?",
                (record_id, date_str),
            ).fetchone()
            if row is None:
                return _error("Record not found.")
            new_start = value if field == "starttime" else (row["starttime"] or "")
            new_end = value if field == "endtime" else (row["endtime"] or "")
            s_min = _time_to_minutes(new_start)
            e_min = _time_to_minutes(new_end)
            if s_min is not None and e_min is not None and s_min > e_min:
                return _error(
                    f"Invalid time range: start time ({new_start}) cannot be after end time ({new_end})."
                )

        cur = conn.execute(
            f"UPDATE records SET {field} = ? WHERE id = ? AND date = ?",
            (value, record_id, date_str),
        )
        if cur.rowcount == 0:
            return _error("Record not found.")
    return _ok()


def _handle_update_category(db_path: Path) -> Response:
    date_str = request.form.get("date", "").strip()
    record_id = _parse_positive_int(request.form.get("recordId"))
    category = request.form.get("category", "")
    subcategory = request.form.get("subcategory", "")

    if not _is_valid_date(date_str):
        return _error("Invalid date.")
    if record_id is None:
        return _error("Invalid recordId.")

    with _tx(db_path) as conn:
        cur = conn.execute(
            "UPDATE records SET category = ?, subcategory = ? WHERE id = ? AND date = ?",
            (category, subcategory, record_id, date_str),
        )
        if cur.rowcount == 0:
            return _error("Record not found.")
    return _ok()


def _handle_update_time_boundary(db_path: Path) -> Response:
    date_str = request.form.get("date", "").strip()
    record_id = _parse_positive_int(request.form.get("recordId"))
    value = request.form.get("value", "").strip()

    if not _is_valid_date(date_str):
        return _error("Invalid date.")
    if record_id is None:
        return _error("Invalid recordId.")
    new_min = _time_to_minutes(value)
    if new_min is None:
        return _error("Invalid time format.")

    with _tx(db_path) as conn:
        rows = conn.execute(
            "SELECT id, starttime, endtime FROM records "
            "WHERE date = ? ORDER BY COALESCE(sort_order, id) ASC, id ASC",
            (date_str,),
        ).fetchall()
        ids = [row["id"] for row in rows]
        if record_id not in ids:
            return _error("Record not found.")

        idx = ids.index(record_id)
        curr_end = rows[idx]["endtime"] or ""
        curr_end_min = _time_to_minutes(curr_end)
        if curr_end_min is not None and new_min > curr_end_min:
            return _error(
                f"Start time ({value}) cannot be after end time ({curr_end})."
            )

        if idx > 0:
            prev_start = rows[idx - 1]["starttime"] or ""
            prev_start_min = _time_to_minutes(prev_start)
            if prev_start_min is not None and new_min < prev_start_min:
                return _error(
                    f"Start time ({value}) cannot be earlier than the previous record's start time ({prev_start})."
                )

        conn.execute(
            "UPDATE records SET starttime = ? WHERE id = ? AND date = ?",
            (value, record_id, date_str),
        )
        if idx > 0:
            prev_id = ids[idx - 1]
            conn.execute(
                "UPDATE records SET endtime = ? WHERE id = ? AND date = ?",
                (value, prev_id, date_str),
            )
    return _ok()


def _handle_delete_record(db_path: Path) -> Response:
    date_str = request.form.get("date", "").strip()
    record_id = _parse_positive_int(request.form.get("recordId"))
    if not _is_valid_date(date_str):
        return _error("Invalid date.")
    if record_id is None:
        return _error("Invalid recordId.")

    with _tx(db_path) as conn:
        cur = conn.execute(
            "DELETE FROM records WHERE id = ? AND date = ?",
            (record_id, date_str),
        )
        if cur.rowcount == 0:
            return _error("Record not found.")
        remaining = conn.execute(
            "SELECT COUNT(*) FROM records WHERE date = ?",
            (date_str,),
        ).fetchone()[0]
        if remaining == 0:
            _insert_default_record(conn, date_str)
    return _ok()


def _handle_get_categories(db_path: Path) -> Response:
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT Category, Color, Subcategories FROM categories ORDER BY id ASC"
        ).fetchall()
        return _ok([dict(row) for row in rows])
    finally:
        conn.close()


def _handle_save_categories(db_path: Path) -> Response:
    raw = request.form.get("categories", "")
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return _error("Invalid categories JSON.")

    if not isinstance(parsed, list) or len(parsed) == 0:
        return _error("Categories must be a non-empty list.")

    rows_to_insert: list[tuple[str, str, str]] = []
    for item in parsed:
        if not isinstance(item, dict):
            return _error("Invalid category entry.")
        name = str(item.get("Category", "")).strip()
        if not name:
            return _error("Category name cannot be empty.")
        color = str(item.get("Color", "#000000")).strip() or "#000000"
        subcategories = str(item.get("Subcategories", "")).strip()
        rows_to_insert.append((name, color, subcategories))

    with _tx(db_path) as conn:
        conn.execute("DELETE FROM categories")
        conn.executemany(
            "INSERT INTO categories (Category, Color, Subcategories) VALUES (?, ?, ?)",
            rows_to_insert,
        )
    return _ok()


def _build_summary_data(
    records: list[sqlite3.Row], categories: list[sqlite3.Row]
) -> dict[str, Any]:
    category_hours: dict[str, float] = {}
    category_colors: dict[str, str] = {}
    subcategory_hours: dict[str, dict[str, float]] = defaultdict(dict)
    defined_subcats: dict[str, list[str]] = {}

    for cat in categories:
        cat_name = cat["Category"]
        color = (cat["Color"] or "").strip() or FALLBACK_COLOR
        category_hours[cat_name] = 0.0
        category_colors[cat_name] = color
        raw_subs = cat["Subcategories"] or ""
        subs = [s.strip() for s in raw_subs.split("|") if s.strip()]
        defined_subcats[cat_name] = subs
        for sub in subs:
            subcategory_hours[cat_name][sub] = 0.0

    for record in records:
        category = (record["category"] or "").strip()
        if not category:
            continue
        hours = _calculate_hours(record["starttime"] or "", record["endtime"] or "")
        if category not in category_hours:
            logger.warning("Orphaned category %r encountered in records", category)
            category_hours[category] = 0.0
            category_colors[category] = FALLBACK_COLOR
            defined_subcats.setdefault(category, [])
        category_hours[category] += hours

        subcategory = (record["subcategory"] or "").strip()
        if subcategory:
            subcategory_hours[category][subcategory] = (
                subcategory_hours[category].get(subcategory, 0.0) + hours
            )

    category_labels = list(category_hours.keys())
    subcategory_data: list[dict[str, Any]] = []

    for cat_name in category_labels:
        # Preserve defined subcategory order first, then append any orphaned ones seen in records.
        ordered_subs = list(defined_subcats.get(cat_name, []))
        for seen_sub in subcategory_hours.get(cat_name, {}):
            if seen_sub not in ordered_subs:
                ordered_subs.append(seen_sub)

        total_subs = len(ordered_subs)
        base_color = category_colors[cat_name]
        for idx, sub in enumerate(ordered_subs):
            color = _adjust_color(base_color, idx, total_subs)
            data_points = [
                round(subcategory_hours[label].get(sub, 0.0), 2)
                if label == cat_name
                else 0
                for label in category_labels
            ]
            subcategory_data.append(
                {
                    "label": f"{cat_name}: {sub}",
                    "data": data_points,
                    "backgroundColor": color,
                }
            )

    return {
        "categoryLabels": category_labels,
        "categoryHours": [round(category_hours[label], 2) for label in category_labels],
        "categoryColors": [category_colors[label] for label in category_labels],
        "subcategoryData": subcategory_data,
    }


def _handle_get_summary(db_path: Path) -> Response:
    start_date = request.form.get("startDate", "").strip()
    end_date = request.form.get("endDate", "").strip()
    if not _is_valid_date(start_date) or not _is_valid_date(end_date):
        return _error("Invalid startDate or endDate.")
    if start_date > end_date:
        return _error("startDate must be on or before endDate.")

    conn = _connect(db_path)
    try:
        records = conn.execute(
            "SELECT * FROM records WHERE date >= ? AND date <= ? ORDER BY date, starttime",
            (start_date, end_date),
        ).fetchall()
        categories = conn.execute(
            "SELECT * FROM categories ORDER BY Category"
        ).fetchall()
    finally:
        conn.close()

    return _ok(_build_summary_data(records, categories))


def create_app(
    db_path: str | Path | None = None,
    now_hhmm_fn: Callable[[], str] | None = None,
) -> Flask:
    """Create and configure the Timely-Log Flask application."""
    resolved_db = Path(
        db_path or os.environ.get("TIMELYLOG_DB_PATH") or DEFAULT_DB_PATH
    )
    clock_fn = now_hhmm_fn or _default_now_hhmm

    _init_db(resolved_db)

    flask_app = Flask(__name__, static_folder=None)
    flask_app.wsgi_app = ProxyFix(  # type: ignore[method-assign]
        flask_app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1
    )

    @flask_app.get("/")
    def serve_index() -> Response:
        return send_from_directory(STATIC_DIR, "index.htm")

    @flask_app.get("/summary.htm")
    def serve_summary() -> Response:
        return send_from_directory(STATIC_DIR, "summary.htm")

    @flask_app.get("/manifest.json")
    def serve_manifest() -> Response:
        return send_from_directory(STATIC_DIR, "manifest.json")

    @flask_app.get("/assets/icons/icon-192.png")
    def serve_icon_192() -> Response:
        return send_from_directory(STATIC_DIR / "assets" / "icons", "icon-192.png")

    @flask_app.get("/assets/icons/icon-512.png")
    def serve_icon_512() -> Response:
        return send_from_directory(STATIC_DIR / "assets" / "icons", "icon-512.png")

    @flask_app.post("/api/save")
    def api_save() -> Response:
        action = request.form.get("action", "").strip()
        try:
            if action == "getRecords":
                return _handle_get_records(resolved_db)
            if action == "newRecord":
                return _handle_new_record(resolved_db, clock_fn)
            if action == "insertRecordAbove":
                return _handle_insert_record_above(resolved_db)
            if action == "updateField":
                return _handle_update_field(resolved_db)
            if action == "updateCategory":
                return _handle_update_category(resolved_db)
            if action == "updateTimeBoundary":
                return _handle_update_time_boundary(resolved_db)
            if action == "deleteRecord":
                return _handle_delete_record(resolved_db)
            if action == "getCategories":
                return _handle_get_categories(resolved_db)
            if action == "saveCategories":
                return _handle_save_categories(resolved_db)
            return _error("Unknown action.")
        except sqlite3.Error as exc:
            logger.exception("Database error on /api/save action=%s", action)
            return _error(f"Database error: {exc}")

    @flask_app.post("/api/load")
    def api_load() -> Response:
        action = request.form.get("action", "").strip()
        try:
            if action == "getSummary":
                return _handle_get_summary(resolved_db)
            return _error("Unknown action.")
        except sqlite3.Error as exc:
            logger.exception("Database error on /api/load action=%s", action)
            return _error(f"Database error: {exc}")

    return flask_app


if os.environ.get("TIMELYLOG_SKIP_AUTOINIT") != "1":
    app = create_app()
