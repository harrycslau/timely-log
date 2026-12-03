import json
import sqlite3
import threading
from pathlib import Path

import pytest

from app import create_app


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "app.db"


@pytest.fixture
def app(db_path: Path):
    flask_app = create_app(db_path=str(db_path))
    flask_app.config["TESTING"] = True
    return flask_app


@pytest.fixture
def client(app):
    return app.test_client()


def post_save(client, **data):
    resp = client.post("/api/save", data=data)
    assert resp.status_code == 200
    assert resp.content_type.startswith("application/json")
    return resp.get_json()


def post_load(client, **data):
    resp = client.post("/api/load", data=data)
    assert resp.status_code == 200
    assert resp.content_type.startswith("application/json")
    return resp.get_json()


def seed_categories(client):
    categories = [
        {"Category": "Work", "Color": "#ff0000", "Subcategories": "Coding|Meetings"},
        {"Category": "Life", "Color": "#00ff00", "Subcategories": "Meals|Sleep"},
        {"Category": "Misc", "Color": "#cccccc", "Subcategories": ""},
    ]
    res = post_save(client, action="saveCategories", categories=json.dumps(categories))
    assert res == {"status": "ok"}


# ---------------------------------------------------------------------------
# Schema, static routing & security
# ---------------------------------------------------------------------------


def test_db_initialized_with_expected_schema_and_wal(app, db_path: Path):
    conn = sqlite3.connect(db_path)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"records", "categories"}.issubset(tables)

        rec_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(records)").fetchall()
        ]
        assert rec_cols == [
            "id",
            "date",
            "starttime",
            "endtime",
            "category",
            "subcategory",
            "detail",
            "sort_order",
        ]

        cat_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(categories)").fetchall()
        ]
        assert cat_cols == ["id", "Category", "Color", "Subcategories"]

        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_explicit_static_routes_and_no_file_leakage(client):
    for route in [
        "/",
        "/summary.htm",
        "/manifest.json",
        "/assets/icons/icon-192.png",
        "/assets/icons/icon-512.png",
    ]:
        resp = client.get(route)
        assert resp.status_code == 200, f"Expected 200 for {route}, got {resp.status_code}"

    manifest = client.get("/manifest.json").get_json()
    for icon in manifest["icons"]:
        assert not icon["src"].startswith("/"), f"Icon path must be relative: {icon['src']}"

    for sensitive in [
        "/app.py",
        "/requirements.txt",
        "/data/app.db",
        "/tests/test_app.py",
        "/.git/HEAD",
    ]:
        resp = client.get(sensitive)
        assert resp.status_code == 404, f"Sensitive path leaked: {sensitive}"


# ---------------------------------------------------------------------------
# getRecords / newRecord / updateField / updateTimeBoundary / deleteRecord
# ---------------------------------------------------------------------------


def test_get_records_creates_single_default_row_on_empty_date(client):
    res1 = post_save(client, action="getRecords", date="2026-12-01")
    assert res1["status"] == "ok"
    assert len(res1["data"]) == 1
    row = res1["data"][0]
    assert row["date"] == "2026-12-01"
    assert row["starttime"] == "00:00"
    assert row["endtime"] == "23:59"
    assert row["category"] == ""
    assert row["subcategory"] == ""
    assert row["detail"] == ""
    assert isinstance(row["id"], int)

    res2 = post_save(client, action="getRecords", date="2026-12-01")
    assert res2 == res1


def test_new_record_on_empty_date_creates_only_default_row(client):
    res = post_save(client, action="newRecord", date="2026-12-02")
    assert res == {"status": "ok"}

    records = post_save(client, action="getRecords", date="2026-12-02")["data"]
    assert len(records) == 1
    assert records[0]["starttime"] == "00:00"
    assert records[0]["endtime"] == "23:59"


def test_new_record_on_populated_date_splits_last_record(db_path: Path):
    fixed_app = create_app(db_path=str(db_path), now_hhmm_fn=lambda: "14:25")
    fixed_app.config["TESTING"] = True
    c = fixed_app.test_client()

    post_save(c, action="getRecords", date="2026-12-02")
    res = post_save(c, action="newRecord", date="2026-12-02")
    assert res == {"status": "ok"}

    records = post_save(c, action="getRecords", date="2026-12-02")["data"]
    assert len(records) == 2
    assert records[0]["starttime"] == "00:00"
    assert records[0]["endtime"] == "14:25"
    assert records[1]["starttime"] == "14:25"
    assert records[1]["endtime"] == "23:59"


def test_update_field_by_record_id_and_rejects_invalid_requests(client):
    records = post_save(client, action="getRecords", date="2026-12-02")["data"]
    rec_id = records[0]["id"]

    assert post_save(
        client,
        action="updateField",
        date="2026-12-02",
        recordId=rec_id,
        field="category",
        value="Work",
    ) == {"status": "ok"}
    assert post_save(
        client,
        action="updateField",
        date="2026-12-02",
        recordId=rec_id,
        field="subcategory",
        value="Coding",
    ) == {"status": "ok"}
    assert post_save(
        client,
        action="updateField",
        date="2026-12-02",
        recordId=rec_id,
        field="detail",
        value="Port API",
    ) == {"status": "ok"}

    # Disallowed field
    err_field = post_save(
        client,
        action="updateField",
        date="2026-12-02",
        recordId=rec_id,
        field="id",
        value="999",
    )
    assert err_field["status"] == "error"

    # Nonexistent recordId must NOT create phantom rows
    err_missing = post_save(
        client,
        action="updateField",
        date="2026-12-02",
        recordId=999999,
        field="detail",
        value="Phantom",
    )
    assert err_missing["status"] == "error"

    # Mismatched date for existing recordId must fail
    err_date = post_save(
        client,
        action="updateField",
        date="2026-12-03",
        recordId=rec_id,
        field="detail",
        value="Wrong date",
    )
    assert err_date["status"] == "error"

    # Invalid HH:MM time
    err_time = post_save(
        client,
        action="updateField",
        date="2026-12-02",
        recordId=rec_id,
        field="starttime",
        value="25:99",
    )
    assert err_time["status"] == "error"

    after = post_save(client, action="getRecords", date="2026-12-02")["data"]
    assert len(after) == 1
    assert after[0]["category"] == "Work"
    assert after[0]["subcategory"] == "Coding"
    assert after[0]["detail"] == "Port API"
    assert after[0]["starttime"] == "00:00"


def test_update_time_boundary_updates_both_rows_atomically(db_path: Path):
    fixed_app = create_app(db_path=str(db_path), now_hhmm_fn=lambda: "10:00")
    fixed_app.config["TESTING"] = True
    c = fixed_app.test_client()

    post_save(c, action="getRecords", date="2026-12-02")
    post_save(c, action="newRecord", date="2026-12-02")
    records = post_save(c, action="getRecords", date="2026-12-02")["data"]
    assert len(records) == 2

    res = post_save(
        c,
        action="updateTimeBoundary",
        date="2026-12-02",
        recordId=records[1]["id"],
        value="09:30",
    )
    assert res == {"status": "ok"}

    updated = post_save(c, action="getRecords", date="2026-12-02")["data"]
    assert updated[0]["endtime"] == "09:30"
    assert updated[1]["starttime"] == "09:30"

    # First row boundary update only changes row 0 starttime
    res0 = post_save(
        c,
        action="updateTimeBoundary",
        date="2026-12-02",
        recordId=records[0]["id"],
        value="00:15",
    )
    assert res0 == {"status": "ok"}
    updated = post_save(c, action="getRecords", date="2026-12-02")["data"]
    assert updated[0]["starttime"] == "00:15"
    assert updated[0]["endtime"] == "09:30"

    # Invalid time leaves both rows untouched
    bad = post_save(
        c,
        action="updateTimeBoundary",
        date="2026-12-02",
        recordId=records[1]["id"],
        value="not-a-time",
    )
    assert bad["status"] == "error"
    unchanged = post_save(c, action="getRecords", date="2026-12-02")["data"]
    assert unchanged[0]["endtime"] == "09:30"
    assert unchanged[1]["starttime"] == "09:30"


def test_update_category_clears_subcategory_atomically(client):
    seed_categories(client)
    records = post_save(client, action="getRecords", date="2026-12-02")["data"]
    rec_id = records[0]["id"]

    # Set Work / Coding first
    assert post_save(
        client,
        action="updateCategory",
        date="2026-12-02",
        recordId=rec_id,
        category="Work",
        subcategory="Coding",
    ) == {"status": "ok"}

    # Switch to Life (which has subcategories) -> subcategory must be cleared to ""
    assert post_save(
        client,
        action="updateCategory",
        date="2026-12-02",
        recordId=rec_id,
        category="Life",
        subcategory="",
    ) == {"status": "ok"}

    updated = post_save(client, action="getRecords", date="2026-12-02")["data"][0]
    assert updated["category"] == "Life"
    assert updated["subcategory"] == ""

    # Missing recordId returns error
    err = post_save(
        client,
        action="updateCategory",
        date="2026-12-02",
        recordId=999999,
        category="Misc",
        subcategory="",
    )
    assert err["status"] == "error"


def test_new_record_rejects_time_earlier_than_last_record_start(db_path: Path):
    clock = {"now": "22:43"}
    fixed_app = create_app(db_path=str(db_path), now_hhmm_fn=lambda: clock["now"])
    fixed_app.config["TESTING"] = True
    c = fixed_app.test_client()

    post_save(c, action="getRecords", date="2026-12-02")
    assert post_save(c, action="newRecord", date="2026-12-02") == {"status": "ok"}

    # After midnight on same date tab (01:15 < 22:43) must be rejected
    clock["now"] = "01:15"
    err = post_save(c, action="newRecord", date="2026-12-02")
    assert err["status"] == "error"

    records = post_save(c, action="getRecords", date="2026-12-02")["data"]
    assert len(records) == 2
    assert records[1]["starttime"] == "22:43"
    assert records[1]["endtime"] == "23:59"


def test_update_time_boundary_rejects_out_of_bounds_times(db_path: Path):
    clock = {"now": "10:00"}
    fixed_app = create_app(db_path=str(db_path), now_hhmm_fn=lambda: clock["now"])
    fixed_app.config["TESTING"] = True
    c = fixed_app.test_client()

    post_save(c, action="getRecords", date="2026-12-02")
    post_save(c, action="newRecord", date="2026-12-02")
    clock["now"] = "14:00"
    post_save(c, action="newRecord", date="2026-12-02")
    records = post_save(c, action="getRecords", date="2026-12-02")["data"]
    # Rows: [00:00-10:00, 10:00-14:00, 14:00-23:59]

    # Moving row 1 starttime before row 0 starttime (not possible here) or after row 1 endtime (14:00) fails
    too_late = post_save(
        c,
        action="updateTimeBoundary",
        date="2026-12-02",
        recordId=records[1]["id"],
        value="15:00",
    )
    assert too_late["status"] == "error"

    # Moving row 2 starttime before row 1 starttime (10:00) fails
    too_early = post_save(
        c,
        action="updateTimeBoundary",
        date="2026-12-02",
        recordId=records[2]["id"],
        value="09:00",
    )
    assert too_early["status"] == "error"

    unchanged = post_save(c, action="getRecords", date="2026-12-02")["data"]
    assert [(r["starttime"], r["endtime"]) for r in unchanged] == [
        ("00:00", "10:00"),
        ("10:00", "14:00"),
        ("14:00", "23:59"),
    ]


def test_update_field_rejects_inverted_time_range_and_allows_repair(client, db_path: Path):
    records = post_save(client, action="getRecords", date="2026-12-02")["data"]
    rec_id = records[0]["id"]

    # Set endtime to 12:00, then reject starttime > 12:00
    assert post_save(
        client,
        action="updateField",
        date="2026-12-02",
        recordId=rec_id,
        field="endtime",
        value="12:00",
    ) == {"status": "ok"}
    inverted = post_save(
        client,
        action="updateField",
        date="2026-12-02",
        recordId=rec_id,
        field="starttime",
        value="13:00",
    )
    assert inverted["status"] == "error"

    # Seed an existing legacy inverted row and confirm starttime can still be repaired
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO records (date, starttime, endtime, category, subcategory, detail) "
            "VALUES ('2025-02-24', '22:43', '01:34', 'Work', '', 'Legacy')"
        )
        legacy_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()

    repaired = post_save(
        client,
        action="updateField",
        date="2025-02-24",
        recordId=legacy_id,
        field="starttime",
        value="01:00",
    )
    assert repaired == {"status": "ok"}


def test_legacy_db_without_sort_order_is_upgraded_and_backfilled(tmp_path: Path):
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy_db)
    try:
        conn.execute(
            """
            CREATE TABLE records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT,
                starttime TEXT,
                endtime TEXT,
                category TEXT,
                subcategory TEXT,
                detail TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                Category TEXT,
                Color TEXT,
                Subcategories TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO records (date, starttime, endtime, category, subcategory, detail) "
            "VALUES ('2026-12-01', '00:00', '10:00', 'Work', '', 'First')"
        )
        conn.execute(
            "INSERT INTO records (date, starttime, endtime, category, subcategory, detail) "
            "VALUES ('2026-12-01', '10:00', '23:59', 'Life', '', 'Second')"
        )
        conn.commit()
    finally:
        conn.close()

    upgraded_app = create_app(db_path=legacy_db)
    upgraded_app.config["TESTING"] = True
    c = upgraded_app.test_client()

    recs = post_save(c, action="getRecords", date="2026-12-01")["data"]
    assert [r["detail"] for r in recs] == ["First", "Second"]

    conn = sqlite3.connect(legacy_db)
    try:
        rows = conn.execute("SELECT id, sort_order FROM records ORDER BY id ASC").fetchall()
        assert rows == [(1, 1), (2, 2)]
    finally:
        conn.close()


def test_insert_record_above_middle_and_first_rows_and_adjust_boundaries(db_path: Path):
    clock = {"now": "10:00"}
    fixed_app = create_app(db_path=str(db_path), now_hhmm_fn=lambda: clock["now"])
    fixed_app.config["TESTING"] = True
    c = fixed_app.test_client()

    post_save(c, action="getRecords", date="2026-12-02")
    post_save(c, action="newRecord", date="2026-12-02")
    rows = post_save(c, action="getRecords", date="2026-12-02")["data"]
    row0_id, row1_id = rows[0]["id"], rows[1]["id"]
    post_save(c, action="updateField", date="2026-12-02", recordId=row0_id, field="detail", value="Morning")
    post_save(c, action="updateField", date="2026-12-02", recordId=row1_id, field="detail", value="Late")

    # Insert above middle/second row (10:00-23:59) -> new row at 10:00-10:00 above "Late"
    assert post_save(
        c, action="insertRecordAbove", date="2026-12-02", recordId=row1_id
    ) == {"status": "ok"}

    rows = post_save(c, action="getRecords", date="2026-12-02")["data"]
    assert len(rows) == 3
    assert [r["detail"] for r in rows] == ["Morning", "", "Late"]
    inserted_id = rows[1]["id"]
    assert (rows[1]["starttime"], rows[1]["endtime"]) == ("10:00", "10:00")

    # Adjusting inserted row's starttime to 09:00 updates Morning's endtime (09:00)
    assert post_save(
        c,
        action="updateTimeBoundary",
        date="2026-12-02",
        recordId=inserted_id,
        value="09:00",
    ) == {"status": "ok"}

    # Adjusting Late's starttime to 11:00 updates inserted row's endtime (11:00)
    assert post_save(
        c,
        action="updateTimeBoundary",
        date="2026-12-02",
        recordId=row1_id,
        value="11:00",
    ) == {"status": "ok"}

    rows = post_save(c, action="getRecords", date="2026-12-02")["data"]
    assert [(r["starttime"], r["endtime"], r["detail"]) for r in rows] == [
        ("00:00", "09:00", "Morning"),
        ("09:00", "11:00", ""),
        ("11:00", "23:59", "Late"),
    ]

    # Insert above the very first row
    assert post_save(
        c, action="insertRecordAbove", date="2026-12-02", recordId=row0_id
    ) == {"status": "ok"}
    rows = post_save(c, action="getRecords", date="2026-12-02")["data"]
    assert len(rows) == 4
    assert [r["detail"] for r in rows] == ["", "Morning", "", "Late"]
    assert (rows[0]["starttime"], rows[0]["endtime"]) == ("00:00", "00:00")

    # Missing recordId / wrong date returns error
    assert (
        post_save(
            c, action="insertRecordAbove", date="2026-12-02", recordId=999999
        )["status"]
        == "error"
    )
    assert (
        post_save(
            c, action="insertRecordAbove", date="2026-12-03", recordId=row0_id
        )["status"]
        == "error"
    )


def test_delete_record_by_id_and_recreates_default_when_last_deleted(db_path: Path):
    fixed_app = create_app(db_path=str(db_path), now_hhmm_fn=lambda: "11:00")
    fixed_app.config["TESTING"] = True
    c = fixed_app.test_client()

    post_save(c, action="getRecords", date="2026-12-02")
    post_save(c, action="newRecord", date="2026-12-02")
    records = post_save(c, action="getRecords", date="2026-12-02")["data"]
    assert len(records) == 2

    # Delete first row
    assert post_save(
        c, action="deleteRecord", date="2026-12-02", recordId=records[0]["id"]
    ) == {"status": "ok"}

    # Stale delete of already-deleted ID fails cleanly
    stale = post_save(
        c, action="deleteRecord", date="2026-12-02", recordId=records[0]["id"]
    )
    assert stale["status"] == "error"

    remaining = post_save(c, action="getRecords", date="2026-12-02")["data"]
    assert len(remaining) == 1
    assert remaining[0]["id"] == records[1]["id"]

    # Deleting the last row recreates a default 00:00-23:59 row
    assert post_save(
        c, action="deleteRecord", date="2026-12-02", recordId=remaining[0]["id"]
    ) == {"status": "ok"}
    recreated = post_save(c, action="getRecords", date="2026-12-02")["data"]
    assert len(recreated) == 1
    assert recreated[0]["starttime"] == "00:00"
    assert recreated[0]["endtime"] == "23:59"


# ---------------------------------------------------------------------------
# Categories & failure rollback
# ---------------------------------------------------------------------------


def test_categories_roundtrip_and_atomic_rollback_on_invalid_payload(client):
    seed_categories(client)
    res = post_save(client, action="getCategories")
    assert res["status"] == "ok"
    assert [c["Category"] for c in res["data"]] == ["Work", "Life", "Misc"]
    assert res["data"][0]["Subcategories"] == "Coding|Meetings"

    # Malformed JSON must not wipe existing categories
    bad_json = post_save(client, action="saveCategories", categories="{bad json")
    assert bad_json["status"] == "error"

    # Empty list must not wipe existing categories
    empty_list = post_save(client, action="saveCategories", categories="[]")
    assert empty_list["status"] == "error"

    # Invalid item structure must not wipe existing categories
    bad_item = post_save(
        client,
        action="saveCategories",
        categories=json.dumps([{"Category": "", "Color": "#000000", "Subcategories": ""}]),
    )
    assert bad_item["status"] == "error"

    after = post_save(client, action="getCategories")
    assert [c["Category"] for c in after["data"]] == ["Work", "Life", "Misc"]


# ---------------------------------------------------------------------------
# Summary behavior & edge cases
# ---------------------------------------------------------------------------


def test_summary_calculations_pipes_orphans_dst_2359_and_clamped_negatives(
    client, db_path: Path
):
    seed_categories(client)

    conn = sqlite3.connect(db_path)
    try:
        rows = [
            # Standard pipe subcategories: 2.5h Work:Coding + 1.0h Work:Meetings
            ("2026-03-29", "09:00", "11:30", "Work", "Coding", "DST spring forward day"),
            ("2026-03-29", "11:30", "12:30", "Work", "Meetings", ""),
            # 23:59 end-of-day: 00:00 -> 23:59 = 23.98h (Life:Sleep)
            ("2026-03-30", "00:00", "23:59", "Life", "Sleep", "Full day"),
            # Orphaned category ('Other' not in categories): 1.5h
            ("2026-03-30", "13:00", "14:30", "Other", "", "Old category"),
            # Orphaned subcategory under existing category: 0.5h Work:LegacySub
            ("2026-03-30", "14:30", "15:00", "Work", "LegacySub", "Old sub"),
            # Inverted / overnight time (starttime >= endtime): clamped to 0.0h
            ("2026-03-30", "22:43", "01:34", "Work", "Coding", "Overnight"),
            # Empty category ignored
            ("2026-03-30", "15:00", "16:00", "", "", "Uncategorized"),
        ]
        conn.executemany(
            "INSERT INTO records (date, starttime, endtime, category, subcategory, detail) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()

    res = post_load(
        client, action="getSummary", startDate="2026-03-29", endDate="2026-03-30"
    )
    assert res["status"] == "ok"
    data = res["data"]

    # Arrays must stay strictly aligned
    labels = data["categoryLabels"]
    hours = data["categoryHours"]
    colors = data["categoryColors"]
    assert len(labels) == len(hours) == len(colors)

    totals = dict(zip(labels, hours))
    assert totals["Life"] == 23.98
    assert totals["Misc"] == 0.0
    assert totals["Work"] == 4.0  # 2.5 + 1.0 + 0.5 + 0.0 (clamped)
    assert totals["Other"] == 1.5

    # Orphan category gets a valid fallback hex/css color
    color_map = dict(zip(labels, colors))
    assert color_map["Work"] == "#ff0000"
    assert color_map["Life"] == "#00ff00"
    assert color_map["Other"].startswith("#")

    # Stacked subcategory datasets align with categoryLabels
    sub_map = {item["label"]: item["data"] for item in data["subcategoryData"]}
    work_idx = labels.index("Work")
    life_idx = labels.index("Life")
    assert sub_map["Work: Coding"][work_idx] == 2.5
    assert sub_map["Work: Meetings"][work_idx] == 1.0
    assert sub_map["Work: LegacySub"][work_idx] == 0.5
    assert sub_map["Life: Sleep"][life_idx] == 23.98
    assert sub_map["Life: Sleep"][work_idx] == 0


def test_unknown_actions_and_missing_dates_return_error(client):
    assert post_save(client, action="unknownAction")["status"] == "error"
    assert post_load(client, action="unknownAction")["status"] == "error"
    assert post_save(client, action="getRecords", date="invalid-date")["status"] == "error"
    assert (
        post_load(
            client, action="getSummary", startDate="bad", endDate="2026-12-01"
        )["status"]
        == "error"
    )


# ---------------------------------------------------------------------------
# Concurrency tests
# ---------------------------------------------------------------------------


def test_concurrent_get_records_creates_only_one_default_row(app, db_path: Path):
    barrier = threading.Barrier(8)
    results = []
    errors = []
    lock = threading.Lock()

    def worker():
        try:
            c = app.test_client()
            barrier.wait(timeout=5)
            res = post_save(c, action="getRecords", date="2026-12-05")
            with lock:
                results.append(res)
        except Exception as exc:  # pragma: no cover
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors
    assert len(results) == 8
    assert all(r["status"] == "ok" and len(r["data"]) == 1 for r in results)

    conn = sqlite3.connect(db_path)
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM records WHERE date = '2026-12-05'"
        ).fetchone()[0]
        assert count == 1
    finally:
        conn.close()


def test_concurrent_new_record_preserves_all_records(db_path: Path):
    fixed_app = create_app(db_path=str(db_path), now_hhmm_fn=lambda: "12:00")
    fixed_app.config["TESTING"] = True

    c0 = fixed_app.test_client()
    post_save(c0, action="getRecords", date="2026-12-06")

    barrier = threading.Barrier(6)
    results = []
    errors = []
    lock = threading.Lock()

    def worker():
        try:
            c = fixed_app.test_client()
            barrier.wait(timeout=5)
            res = post_save(c, action="newRecord", date="2026-12-06")
            with lock:
                results.append(res)
        except Exception as exc:  # pragma: no cover
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors
    assert all(r == {"status": "ok"} for r in results)

    records = post_save(c0, action="getRecords", date="2026-12-06")["data"]
    assert len(records) == 7  # 1 initial + 6 newRecord calls
    assert records[-1]["endtime"] == "23:59"


def test_concurrent_delete_and_update_never_updates_wrong_record(db_path: Path):
    fixed_app = create_app(db_path=str(db_path), now_hhmm_fn=lambda: "10:00")
    fixed_app.config["TESTING"] = True

    c0 = fixed_app.test_client()
    post_save(c0, action="getRecords", date="2026-12-07")
    post_save(c0, action="newRecord", date="2026-12-07")
    records = post_save(c0, action="getRecords", date="2026-12-07")["data"]
    target_id = records[0]["id"]
    other_id = records[1]["id"]

    barrier = threading.Barrier(2)
    outcomes = {}
    lock = threading.Lock()

    def deleter():
        c = fixed_app.test_client()
        barrier.wait(timeout=5)
        res = post_save(
            c, action="deleteRecord", date="2026-12-07", recordId=target_id
        )
        with lock:
            outcomes["delete"] = res

    def updater():
        c = fixed_app.test_client()
        barrier.wait(timeout=5)
        res = post_save(
            c,
            action="updateField",
            date="2026-12-07",
            recordId=target_id,
            field="detail",
            value="Updated detail",
        )
        with lock:
            outcomes["update"] = res

    t1 = threading.Thread(target=deleter)
    t2 = threading.Thread(target=updater)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert outcomes["delete"] == {"status": "ok"}
    assert outcomes["update"]["status"] in {"ok", "error"}

    after = post_save(c0, action="getRecords", date="2026-12-07")["data"]
    assert len(after) == 1
    assert after[0]["id"] == other_id
    assert after[0]["detail"] == ""

