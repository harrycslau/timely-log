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
from datetime import datetime, timedelta
from hashlib import sha256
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
END_TIME_RE = re.compile(r"^(?:(?:[01]\d|2[0-3]):[0-5]\d|24:00)$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HEX_COLOR_RE = re.compile(r"^#?(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3})$")

ALLOWED_UPDATE_FIELDS = frozenset(
    {"starttime", "endtime", "category", "subcategory", "detail"}
)
GEM_BY_DURATION = {10: 1, 25: 2, 40: 3}
FALLBACK_COLOR = "#cccccc"

logger = logging.getLogger(__name__)


def _default_now_dt() -> datetime:
    return datetime.now(HELSINKI_TZ)


def _minutes_to_hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _is_valid_date(value: str) -> bool:
    if not DATE_RE.match(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _is_valid_time(value: str, allow_end_of_day: bool = False) -> bool:
    pattern = END_TIME_RE if allow_end_of_day else TIME_RE
    return bool(pattern.match(value))


def _parse_positive_int(raw: str | None) -> int | None:
    if raw is None or not raw.strip().isdigit():
        return None
    val = int(raw.strip())
    return val if val > 0 else None


def _time_to_minutes(hhmm: str, allow_end_of_day: bool = False) -> int | None:
    if not _is_valid_time(hhmm, allow_end_of_day=allow_end_of_day):
        return None
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def _calculate_hours(starttime: str, endtime: str) -> float:
    """Compute wall-clock duration in hours; clamp invalid/inverted times to 0.0."""
    start_min = _time_to_minutes(starttime)
    end_min = _time_to_minutes(endtime, allow_end_of_day=True)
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
                sort_order INTEGER,
                gem INTEGER NOT NULL DEFAULT 0,
                is_finalized INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        rec_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(records)").fetchall()
        }
        if "sort_order" not in rec_cols:
            conn.execute("ALTER TABLE records ADD COLUMN sort_order INTEGER")
        if "gem" not in rec_cols:
            conn.execute("ALTER TABLE records ADD COLUMN gem INTEGER NOT NULL DEFAULT 0")
        if "is_finalized" not in rec_cols:
            conn.execute(
                "ALTER TABLE records ADD COLUMN is_finalized INTEGER NOT NULL DEFAULT 0"
            )
        if "is_active" not in rec_cols:
            conn.execute(
                "ALTER TABLE records ADD COLUMN is_active INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute("UPDATE records SET sort_order = id WHERE sort_order IS NULL")
        conn.execute("UPDATE records SET gem = 0 WHERE gem IS NULL")
        conn.execute("UPDATE records SET is_finalized = 0 WHERE is_finalized IS NULL")
        conn.execute("UPDATE records SET is_active = 0 WHERE is_active IS NULL")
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
        "SELECT id, date, starttime, endtime, category, subcategory, detail, "
        "COALESCE(gem, 0) AS gem "
        "FROM records WHERE date = ? "
        "ORDER BY COALESCE(sort_order, id) ASC, id ASC",
        (date_str,),
    ).fetchall()
    return [dict(row) for row in rows]


def _insert_default_record(conn: sqlite3.Connection, date_str: str) -> None:
    sort_order = _next_sort_order(conn, date_str)
    conn.execute(
        "INSERT INTO records (date, starttime, endtime, category, subcategory, detail, sort_order, gem, is_finalized) "
        "VALUES (?, '00:00', '23:59', '', '', '', ?, 0, 0)",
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


def _close_or_validate_tail_record(
    conn: sqlite3.Connection, date_str: str, now: str, now_min: int
) -> str | None:
    """Close an open tail record at `now`, or validate after a finalized session.

    Returns an error message string if `now` precedes the tail boundary, else None.
    """
    rows = conn.execute(
        "SELECT id, starttime, endtime, COALESCE(is_finalized, 0) AS is_finalized "
        "FROM records WHERE date = ? "
        "ORDER BY COALESCE(sort_order, id) ASC, id ASC",
        (date_str,),
    ).fetchall()
    if not rows:
        return None

    last_record = rows[-1]
    if last_record["is_finalized"]:
        last_end = last_record["endtime"] or ""
        last_end_min = _time_to_minutes(last_end, allow_end_of_day=True)
        if last_end_min is not None and now_min < last_end_min:
            return (
                f"Current time ({now}) is earlier than the last record's end time ({last_end})."
            )
        return None

    last_start = last_record["starttime"] or ""
    last_start_min = _time_to_minutes(last_start)
    if last_start_min is not None and now_min < last_start_min:
        return (
            f"Current time ({now}) is earlier than the last record's start time ({last_start})."
        )
    conn.execute(
        "UPDATE records SET endtime = ?, is_active = 0 WHERE id = ?",
        (now, last_record["id"]),
    )
    return None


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
            err = _close_or_validate_tail_record(conn, date_str, now, now_min)
            if err is not None:
                return _error(err)
            sort_order = _next_sort_order(conn, date_str)
            conn.execute(
                "INSERT INTO records (date, starttime, endtime, category, subcategory, detail, sort_order, gem, is_finalized) "
                "VALUES (?, ?, '23:59', '', '', '', ?, 0, 0)",
                (date_str, now, sort_order),
            )
    return _ok()


def _handle_start_focused_session(
    db_path: Path, now_dt_fn: Callable[[], tuple[str, str, bool]]
) -> Response:
    date_str = request.form.get("date", "").strip()
    category = request.form.get("category", "").strip()
    subcategory = request.form.get("subcategory", "").strip()
    detail = request.form.get("detail", "")
    duration_raw = _parse_positive_int(request.form.get("durationMinutes"))

    if not _is_valid_date(date_str):
        return _error("Invalid date.")
    if duration_raw not in GEM_BY_DURATION:
        return _error("Invalid durationMinutes.")
    if not category:
        return _error("Category is required.")

    now_date, now, _ = now_dt_fn()
    if date_str != now_date:
        return _error("Focused sessions can only be started on today's date.")
    now_min = _time_to_minutes(now)
    if now_min is None:
        return _error("Invalid current time.")

    with _tx(db_path) as conn:
        err = _close_or_validate_tail_record(conn, date_str, now, now_min)
        if err is not None:
            return _error(err)
        sort_order = _next_sort_order(conn, date_str)
        cur = conn.execute(
            "INSERT INTO records "
            "(date, starttime, endtime, category, subcategory, detail, sort_order, gem, is_finalized, is_active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, 1)",
            (date_str, now, now, category, subcategory, detail, sort_order),
        )
        new_id = cur.lastrowid
    return _ok({"recordId": new_id, "starttime": now})


def _is_blank_placeholder(row: dict[str, Any]) -> bool:
    return (
        row["starttime"] == "00:00"
        and row["endtime"] == "23:59"
        and not row["category"]
        and not row["subcategory"]
        and not row["detail"]
        and int(row.get("gem") or 0) == 0
        and not int(row.get("is_finalized") or 0)
        and not int(row.get("is_active") or 0)
    )


def _find_overlapping_records(
    conn: sqlite3.Connection, cont_date: str, cont_end_min: int
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, date, starttime, endtime, category, subcategory, detail, "
        "COALESCE(gem, 0) AS gem, COALESCE(is_finalized, 0) AS is_finalized, "
        "COALESCE(is_active, 0) AS is_active, COALESCE(sort_order, id) AS ord "
        "FROM records WHERE date = ? "
        "ORDER BY COALESCE(sort_order, id) ASC, id ASC",
        (cont_date,),
    ).fetchall()
    if len(rows) == 1 and _is_blank_placeholder(dict(rows[0])):
        return []

    overlaps: list[dict[str, Any]] = []
    for r in rows:
        s_min = _time_to_minutes(r["starttime"] or "")
        e_min = _time_to_minutes(r["endtime"] or "", allow_end_of_day=True)
        if s_min is None or e_min is None or e_min <= s_min:
            continue
        if s_min < cont_end_min and e_min > 0:
            ov_start = max(0, s_min)
            ov_end = min(cont_end_min, e_min)
            overlaps.append(
                {
                    "id": int(r["id"]),
                    "date": cont_date,
                    "starttime": r["starttime"],
                    "endtime": r["endtime"],
                    "overlapStart": _minutes_to_hhmm(ov_start),
                    "overlapEnd": _minutes_to_hhmm(ov_end),
                    "startMin": s_min,
                    "endMin": e_min,
                    "ord": int(r["ord"]),
                    "category": r["category"] or "",
                    "subcategory": r["subcategory"] or "",
                    "detail": r["detail"] or "",
                }
            )
    return overlaps


def _subtract_intervals(
    base: tuple[int, int], cutouts: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Return sub-intervals of `base` not covered by any interval in `cutouts`."""
    result: list[tuple[int, int]] = []
    cursor = base[0]
    for c_start, c_end in sorted(cutouts):
        if c_end <= cursor:
            continue
        if c_start >= base[1]:
            break
        if c_start > cursor:
            result.append((cursor, min(c_start, base[1])))
        cursor = max(cursor, c_end)
    if cursor < base[1]:
        result.append((cursor, base[1]))
    return result


def _resequence_date_records(conn: sqlite3.Connection, cont_date: str) -> None:
    rows = conn.execute(
        "SELECT id, starttime, COALESCE(sort_order, id) AS ord "
        "FROM records WHERE date = ? "
        "ORDER BY COALESCE(sort_order, id) ASC, id ASC",
        (cont_date,),
    ).fetchall()
    decorated = []
    for r in rows:
        s_min = _time_to_minutes(r["starttime"] or "")
        decorated.append((s_min if s_min is not None else 0, int(r["ord"]), int(r["id"])))
    decorated.sort()
    for idx, (_, _, rec_id) in enumerate(decorated, start=1):
        conn.execute("UPDATE records SET sort_order = ? WHERE id = ?", (idx, rec_id))


def _insert_overnight_continuation(
    conn: sqlite3.Connection,
    cont_date: str,
    endtime: str,
    category: str,
    subcategory: str,
    detail: str,
    conflict_owner: str | None = None,
) -> list[dict[str, Any]]:
    """Insert finalized gem=0 continuation row(s) on cont_date, resolving overlaps."""
    cont_end_min = _time_to_minutes(endtime, allow_end_of_day=True)
    if cont_end_min is None or cont_end_min <= 0:
        return []

    overlaps = _find_overlapping_records(conn, cont_date, cont_end_min)
    if overlaps and conflict_owner == "existing":
        free_segments = _subtract_intervals(
            (0, cont_end_min),
            [(ov["startMin"], ov["endMin"]) for ov in overlaps],
        )
        created: list[dict[str, Any]] = []
        for seg_start, seg_end in free_segments:
            s_hhmm = _minutes_to_hhmm(seg_start)
            e_hhmm = _minutes_to_hhmm(seg_end)
            cur = conn.execute(
                "INSERT INTO records "
                "(date, starttime, endtime, category, subcategory, detail, sort_order, gem, is_finalized, is_active) "
                "VALUES (?, ?, ?, ?, ?, ?, 0, 0, 1, 0)",
                (cont_date, s_hhmm, e_hhmm, category, subcategory, detail),
            )
            created.append(
                {
                    "recordId": int(cur.lastrowid),
                    "date": cont_date,
                    "starttime": s_hhmm,
                    "endtime": e_hhmm,
                }
            )
        if created:
            _resequence_date_records(conn, cont_date)
        return created

    if overlaps and conflict_owner == "focused":
        cont_end_hhmm = _minutes_to_hhmm(cont_end_min)
        for ov in overlaps:
            if ov["endMin"] <= cont_end_min:
                conn.execute("DELETE FROM records WHERE id = ?", (ov["id"],))
            else:
                conn.execute(
                    "UPDATE records SET starttime = ? WHERE id = ?",
                    (cont_end_hhmm, ov["id"]),
                )

    existing = _get_records_for_date(conn, cont_date)
    if (
        len(existing) == 1
        and existing[0]["starttime"] == "00:00"
        and existing[0]["endtime"] == "23:59"
        and not existing[0]["category"]
        and not existing[0]["subcategory"]
        and not existing[0]["detail"]
    ):
        placeholder_id = existing[0]["id"]
        conn.execute(
            "UPDATE records SET sort_order = COALESCE(sort_order, id) + 1 WHERE id = ?",
            (placeholder_id,),
        )
        if endtime != "24:00":
            conn.execute(
                "UPDATE records SET starttime = ? WHERE id = ?",
                (endtime, placeholder_id),
            )
        sort_order = 1
    else:
        conn.execute(
            "UPDATE records SET sort_order = COALESCE(sort_order, id) + 1 "
            "WHERE date = ?",
            (cont_date,),
        )
        sort_order = 1

    cur = conn.execute(
        "INSERT INTO records "
        "(date, starttime, endtime, category, subcategory, detail, sort_order, gem, is_finalized, is_active) "
        "VALUES (?, '00:00', ?, ?, ?, ?, ?, 0, 1, 0)",
        (cont_date, endtime, category, subcategory, detail, sort_order),
    )
    return [
        {
            "recordId": int(cur.lastrowid),
            "date": cont_date,
            "starttime": "00:00",
            "endtime": endtime,
        }
    ]


def _handle_finish_focused_session(
    db_path: Path, now_dt_fn: Callable[[], tuple[str, str, bool]]
) -> Response:
    date_str = request.form.get("date", "").strip()
    record_id = _parse_positive_int(request.form.get("recordId"))
    duration_raw = _parse_positive_int(request.form.get("durationMinutes"))
    earned_raw = request.form.get("earned", "0").strip().lower()
    conflict_owner = request.form.get("conflictOwner", "").strip() or None
    confirmed_version = request.form.get("conflictVersion", "")
    locked_finish_date = request.form.get("finishDate", "").strip()
    locked_finish_time = request.form.get("finishTime", "").strip()

    if not _is_valid_date(date_str):
        return _error("Invalid date.")
    if record_id is None:
        return _error("Invalid recordId.")
    if duration_raw not in GEM_BY_DURATION:
        return _error("Invalid durationMinutes.")
    if earned_raw not in {"0", "1", "true", "false"}:
        return _error("Invalid earned flag.")
    if conflict_owner is not None and conflict_owner not in {"focused", "existing"}:
        return _error("Invalid conflictOwner.")

    earned = earned_raw in {"1", "true"}
    gem_value = GEM_BY_DURATION[duration_raw] if earned else 0

    if conflict_owner is not None:
        if not _is_valid_date(locked_finish_date) or not _is_valid_time(locked_finish_time):
            return _error("Invalid locked finish timestamp.")
        if locked_finish_date < date_str:
            return _error("finishDate cannot precede session start date.")
        now_date, now_hhmm, has_explicit_date = locked_finish_date, locked_finish_time, True
    else:
        now_date, now_hhmm, has_explicit_date = now_dt_fn()

    now_min = _time_to_minutes(now_hhmm)
    if now_min is None:
        return _error("Invalid current time.")

    with _tx(db_path) as conn:
        row = conn.execute(
            "SELECT id, starttime, endtime, category, subcategory, detail, "
            "COALESCE(gem, 0) AS gem, COALESCE(is_finalized, 0) AS is_finalized "
            "FROM records WHERE id = ? AND date = ?",
            (record_id, date_str),
        ).fetchone()
        if row is None:
            return _error("Record not found.")
        if row["is_finalized"]:
            return _ok(
                {"recordId": record_id, "endtime": row["endtime"], "gem": row["gem"]}
            )

        start_hhmm = row["starttime"] or "00:00"
        start_min = _time_to_minutes(start_hhmm)

        if has_explicit_date:
            crossed_midnight = now_date > date_str
            finish_date = now_date if crossed_midnight else date_str
        else:
            crossed_midnight = start_min is not None and now_min < start_min
            finish_date = (
                (datetime.strptime(date_str, "%Y-%m-%d") + timedelta(days=1)).strftime(
                    "%Y-%m-%d"
                )
                if crossed_midnight
                else date_str
            )

        if not crossed_midnight:
            finish_hhmm = now_hhmm
            if start_min is not None and now_min < start_min:
                finish_hhmm = start_hhmm
            conn.execute(
                "UPDATE records SET endtime = ?, gem = ?, is_finalized = 1, is_active = 0 "
                "WHERE id = ? AND date = ?",
                (finish_hhmm, gem_value, record_id, date_str),
            )
            return _ok({"recordId": record_id, "endtime": finish_hhmm, "gem": gem_value})

        # Build continuation spans across midnight and check for overlaps first.
        spans: list[tuple[str, str, int]] = []
        cursor_dt = datetime.strptime(date_str, "%Y-%m-%d") + timedelta(days=1)
        end_dt = datetime.strptime(finish_date, "%Y-%m-%d")
        while cursor_dt <= end_dt:
            cont_date = cursor_dt.strftime("%Y-%m-%d")
            is_last_day = cursor_dt == end_dt
            cont_end = now_hhmm if is_last_day else "24:00"
            cont_end_min = _time_to_minutes(cont_end, allow_end_of_day=True)
            if cont_end_min is not None and cont_end_min > 0:
                spans.append((cont_date, cont_end, cont_end_min))
            cursor_dt += timedelta(days=1)

        all_overlaps = [
            {
                "id": ov["id"],
                "date": ov["date"],
                "starttime": ov["starttime"],
                "endtime": ov["endtime"],
                "overlapStart": ov["overlapStart"],
                "overlapEnd": ov["overlapEnd"],
                "category": ov["category"],
                "subcategory": ov["subcategory"],
                "detail": ov["detail"],
            }
            for cont_date, _, cont_end_min in spans
            for ov in _find_overlapping_records(conn, cont_date, cont_end_min)
        ]
        if all_overlaps:
            snapshot = [record_id, date_str, finish_date, now_hhmm, duration_raw, earned, all_overlaps]
            conflict_version = sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
            if conflict_owner is None or confirmed_version != conflict_version:
                return jsonify(
                    {
                        "status": "conflict",
                        "message": "Overnight continuation overlaps existing entries.",
                        "data": {
                            "recordId": record_id,
                            "date": date_str,
                            "durationMinutes": duration_raw,
                            "earned": earned,
                            "finishDate": finish_date,
                            "finishTime": now_hhmm,
                            "conflictVersion": conflict_version,
                            "category": row["category"] or "",
                            "subcategory": row["subcategory"] or "",
                            "detail": row["detail"] or "",
                            "overlaps": all_overlaps,
                        },
                    }
                )

        # No unresolved conflicts: commit starting row and all continuations atomically.
        conn.execute(
            "UPDATE records SET endtime = '24:00', gem = ?, is_finalized = 1, is_active = 0 "
            "WHERE id = ? AND date = ?",
            (gem_value, record_id, date_str),
        )

        continuations: list[dict[str, Any]] = []
        for cont_date, cont_end, _ in spans:
            continuations.extend(
                _insert_overnight_continuation(
                    conn,
                    cont_date,
                    cont_end,
                    row["category"] or "",
                    row["subcategory"] or "",
                    row["detail"] or "",
                    conflict_owner=conflict_owner,
                )
            )

    return _ok(
        {
            "recordId": record_id,
            "endtime": "24:00",
            "gem": gem_value,
            "continuations": continuations,
        }
    )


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
        if not _is_valid_time(value, allow_end_of_day=(field == "endtime")):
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
            e_min = _time_to_minutes(new_end, allow_end_of_day=True)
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
        curr_end_min = _time_to_minutes(curr_end, allow_end_of_day=True)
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
            "SELECT * FROM records "
            "WHERE date >= ? AND date <= ? AND COALESCE(is_active, 0) = 0 "
            "ORDER BY date, starttime",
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
    now_dt_fn: Callable[[], datetime] | None = None,
) -> Flask:
    """Create and configure the Timely-Log Flask application."""
    resolved_db = Path(
        db_path or os.environ.get("TIMELYLOG_DB_PATH") or DEFAULT_DB_PATH
    )
    if now_dt_fn is not None:
        clock_fn = lambda: now_dt_fn().strftime("%H:%M")  # noqa: E731
        dt_clock_fn = lambda: (  # noqa: E731
            now_dt_fn().strftime("%Y-%m-%d"),
            now_dt_fn().strftime("%H:%M"),
            True,
        )
    elif now_hhmm_fn is not None:
        clock_fn = now_hhmm_fn
        dt_clock_fn = lambda: (  # noqa: E731
            _default_now_dt().strftime("%Y-%m-%d"),
            now_hhmm_fn(),
            False,
        )
    else:
        clock_fn = lambda: _default_now_dt().strftime("%H:%M")  # noqa: E731
        dt_clock_fn = lambda: (  # noqa: E731
            _default_now_dt().strftime("%Y-%m-%d"),
            _default_now_dt().strftime("%H:%M"),
            True,
        )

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
            if action == "startFocusedSession":
                return _handle_start_focused_session(resolved_db, dt_clock_fn)
            if action == "finishFocusedSession":
                return _handle_finish_focused_session(resolved_db, dt_clock_fn)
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
