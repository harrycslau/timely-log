import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app import create_app

ROOT = Path(__file__).resolve().parent.parent
INDEX_HTML = ROOT / "static" / "index.htm"


def _extract_inline_app_script() -> str:
    html = INDEX_HTML.read_text(encoding="utf-8")
    scripts = re.findall(r"<script>([\s\S]*?)</script>", html)
    for script in scripts:
        if "SAVE_URL" in script:
            return script
    raise AssertionError("Could not find inline application script in static/index.htm")


def _make_seeded_app(tmp_path: Path, two_rows: bool = False):
    db_path = tmp_path / "race.db"
    now_clock = {"hhmm": "10:00"}
    flask_app = create_app(db_path=str(db_path), now_hhmm_fn=lambda: now_clock["hhmm"])
    client = flask_app.test_client()

    categories = [
        {"Category": "Work", "Color": "#ff0000", "Subcategories": "Coding|Meetings"},
        {"Category": "Life", "Color": "#00ff00", "Subcategories": "Meals|Sleep"},
        {"Category": "Misc", "Color": "#cccccc", "Subcategories": ""},
    ]
    assert (
        client.post(
            "/api/save",
            data={"action": "saveCategories", "categories": json.dumps(categories)},
        ).get_json()["status"]
        == "ok"
    )

    today_str = datetime.now(ZoneInfo("Europe/Helsinki")).strftime("%Y-%m-%d")
    yesterday_str = (
        datetime.now(ZoneInfo("Europe/Helsinki")) - timedelta(days=1)
    ).strftime("%Y-%m-%d")

    rec1 = client.post(
        "/api/save", data={"action": "getRecords", "date": today_str}
    ).get_json()["data"][0]
    assert (
        client.post(
            "/api/save",
            data={
                "action": "updateCategory",
                "date": today_str,
                "recordId": rec1["id"],
                "category": "Work",
                "subcategory": "Coding",
            },
        ).get_json()["status"]
        == "ok"
    )

    if two_rows:
        assert (
            client.post(
                "/api/save", data={"action": "newRecord", "date": today_str}
            ).get_json()["status"]
            == "ok"
        )
        rows = client.post(
            "/api/save", data={"action": "getRecords", "date": today_str}
        ).get_json()["data"]
        rec2 = rows[1]
        assert (
            client.post(
                "/api/save",
                data={
                    "action": "updateCategory",
                    "date": today_str,
                    "recordId": rec2["id"],
                    "category": "Life",
                    "subcategory": "Meals",
                },
            ).get_json()["status"]
            == "ok"
        )
        assert (
            client.post(
                "/api/save",
                data={
                    "action": "updateField",
                    "date": today_str,
                    "recordId": rec2["id"],
                    "field": "detail",
                    "value": "Initial detail",
                },
            ).get_json()["status"]
            == "ok"
        )

    # Seed yesterday so date navigation tests don't mutate today's row count
    client.post("/api/save", data={"action": "getRecords", "date": yesterday_str})

    return today_str, yesterday_str, flask_app


@pytest.fixture
def seeded_app(tmp_path: Path):
    return _make_seeded_app(tmp_path, two_rows=False)


@pytest.fixture
def two_row_app(tmp_path: Path):
    return _make_seeded_app(tmp_path, two_rows=True)


NODE_HARNESS = r"""
const readline = require('readline');
const vm = require('vm');

const appScript = process.env.APP_SCRIPT;
const scenario = process.env.SCENARIO;

class NodeEl {
  constructor(tag = 'div', attrs = {}) {
    this.tagName = tag.toUpperCase();
    this.attrs = { ...attrs };
    this.props = {};
    this.children = [];
    this.parent = null;
    this.classes = new Set((attrs.class || '').split(/\s+/).filter(Boolean));
    this._value = '';
    this._text = '';
    this.listeners = {};
    this.delegated = [];
  }
  append(...items) {
    for (const item of items) {
      if (item instanceof NodeEl) {
        item.parent = this;
        this.children.push(item);
      } else if (Array.isArray(item)) {
        this.append(...item);
      } else if (typeof item === 'string') {
        for (const el of parseHtmlList(item)) {
          el.parent = this;
          this.children.push(el);
        }
      }
    }
    return this;
  }
  empty() {
    this.children = [];
    this._text = '';
    return this;
  }
  remove() {
    if (this.parent) {
      this.parent.children = this.parent.children.filter(c => c !== this);
      this.parent = null;
    }
  }
  matches(selector) {
    if (!selector) return false;
    if (selector.startsWith('#')) return this.attrs.id === selector.slice(1);
    if (selector.startsWith('.')) return this.classes.has(selector.slice(1));
    return this.tagName === selector.toUpperCase();
  }
  findAll(selector) {
    const parts = selector.trim().split(/\s+/);
    const step = (roots, part) => {
      const out = [];
      const walk = (node) => {
        for (const ch of node.children) {
          if (ch.matches(part)) out.push(ch);
          walk(ch);
        }
      };
      for (const r of roots) walk(r);
      return out;
    };
    let current = [this];
    for (const part of parts) current = step(current, part);
    return current;
  }
}

function parseHtmlList(html) {
  const trimmed = html.trim();
  if (!trimmed) return [];
  const tagMatch = trimmed.match(/^<([a-zA-Z0-9-]+)([^>]*)>([\s\S]*)<\/\1>$/);
  if (!tagMatch) {
    const openMatch = trimmed.match(/^<([a-zA-Z0-9-]+)([^>]*)\/?>$/);
    if (!openMatch) return [new NodeEl('div')];
    return [buildElFromTag(openMatch[1], openMatch[2], '')];
  }
  return [buildElFromTag(tagMatch[1], tagMatch[2], tagMatch[3])];
}

function buildElFromTag(tag, attrStr, inner) {
  const attrs = {};
  for (const m of attrStr.matchAll(/([a-zA-Z0-9_-]+)=["']([^"']*)["']/g)) {
    attrs[m[1]] = m[2];
  }
  const el = new NodeEl(tag, attrs);
  if (attrs.value !== undefined) el._value = attrs.value;
  if (inner && !inner.trim().startsWith('<')) el._text = inner;
  return el;
}

const docRoot = new NodeEl('body');
const idEls = {};
for (const id of [
  'currentDate', 'btnPrevDate', 'btnNextDate', 'btnNewTime',
  'addCategoryBtn', 'saveCategoriesBtn', 'settingsButton',
  'summaryButton', 'updateCharts', 'settingsModal', 'summaryModal',
  'categoryList', 'startDate', 'endDate', 'pieChart', 'barChart'
]) {
  const el = new NodeEl(id.includes('Date') && id !== 'currentDate' ? 'input' : 'div', { id });
  docRoot.append(el);
  idEls[id] = el;
}
const recordTable = new NodeEl('table', { id: 'recordTable' });
const tbody = new NodeEl('tbody');
recordTable.append(tbody);
docRoot.append(recordTable);
idEls.recordTable = recordTable;

const readyCallbacks = [];
const alerts = [];
const requestLog = [];
let inflightFetches = 0;
let idleResolvers = [];
let lastFlatpickrOpts = null;
let delayNextGetRecordsOnce = false;

function checkIdle() {
  if (inflightFetches === 0) {
    const resolvers = idleResolvers.splice(0);
    resolvers.forEach(r => r());
  }
}
function waitForNetworkIdle() {
  if (inflightFetches === 0) return Promise.resolve();
  return new Promise(r => idleResolvers.push(r));
}

let nextReqId = 1;
const pendingRpc = new Map();
const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on('line', (line) => {
  if (!line.trim()) return;
  const msg = JSON.parse(line);
  const resolver = pendingRpc.get(msg.id);
  if (resolver) {
    pendingRpc.delete(msg.id);
    resolver(msg.body);
  }
});

function callBackend(url, data) {
  return new Promise((resolve) => {
    const id = nextReqId++;
    pendingRpc.set(id, resolve);
    process.stdout.write(JSON.stringify({ type: 'rpc', id, url, data }) + '\n');
  });
}

function makeWrapper(elements) {
  const arr = elements.filter(Boolean);
  const w = {
    length: arr.length,
    get: (i) => arr[i],
    eq: (i) => makeWrapper(arr[i] ? [arr[i]] : []),
    [0]: arr[0],
    each(fn) {
      arr.forEach((el, idx) => fn.call(el, idx, el));
      return w;
    },
    empty() { arr.forEach(el => el.empty()); return w; },
    append(...items) {
      if (arr[0]) {
        for (const it of items) {
          if (it && it._isJquery) arr[0].append(...it._els);
          else arr[0].append(it);
        }
      }
      return w;
    },
    remove() { arr.forEach(el => el.remove()); return w; },
    text(val) {
      if (val === undefined) return arr[0] ? arr[0]._text : '';
      arr.forEach(el => { el._text = String(val); });
      return w;
    },
    html(val) {
      if (val === undefined) return '';
      arr.forEach(el => { el._html = String(val); });
      return w;
    },
    val(v) {
      if (v === undefined) return arr[0] ? String(arr[0]._value) : '';
      arr.forEach(el => { el._value = String(v); });
      return w;
    },
    attr(k, v) {
      if (v === undefined) return arr[0] ? arr[0].attrs[k] : undefined;
      arr.forEach(el => { el.attrs[k] = String(v); });
      return w;
    },
    removeAttr(k) {
      arr.forEach(el => { delete el.attrs[k]; });
      return w;
    },
    prop(k, v) {
      if (v === undefined) return arr[0] ? arr[0].props[k] : undefined;
      arr.forEach(el => { el.props[k] = v; });
      return w;
    },
    find(sel) {
      const found = [];
      arr.forEach(el => found.push(...el.findAll(sel)));
      return makeWrapper(found);
    },
    closest(sel) {
      let cur = arr[0];
      while (cur) {
        if (cur.matches(sel)) return makeWrapper([cur]);
        cur = cur.parent;
      }
      return makeWrapper([]);
    },
    siblings(sel) {
      if (!arr[0] || !arr[0].parent) return makeWrapper([]);
      return makeWrapper(arr[0].parent.children.filter(c => c !== arr[0] && c.matches(sel)));
    },
    on(evt, selOrFn, fnMaybe) {
      if (typeof selOrFn === 'function') {
        arr.forEach(el => {
          el.listeners[evt] = el.listeners[evt] || [];
          el.listeners[evt].push(selOrFn);
        });
      } else {
        arr.forEach(el => {
          el.delegated.push({ evt, sel: selOrFn, fn: fnMaybe });
        });
      }
      return w;
    },
    click(fn) { return w.on('click', fn); },
    ready(fn) { readyCallbacks.push(fn); return w; },
    modal() { return w; },
    trigger(evt) {
      for (const el of arr) {
        for (const fn of (el.listeners[evt] || [])) fn.call(el, { target: el });
        let cur = el;
        while (cur) {
          for (const d of cur.delegated) {
            if (d.evt === evt && el.matches(d.sel)) {
              d.fn.call(el, { target: el });
            }
          }
          cur = cur.parent;
        }
      }
      return w;
    },
    _isJquery: true,
    _els: arr,
  };
  return w;
}

const documentObj = {
  getElementById: (id) => idEls[id] || new NodeEl('div', { id }),
};

function $(arg) {
  if (arg === documentObj) return makeWrapper([docRoot]);
  if (arg instanceof NodeEl) return makeWrapper([arg]);
  if (typeof arg === 'string') {
    if (arg.trim().startsWith('<')) return makeWrapper(parseHtmlList(arg));
    return makeWrapper(docRoot.findAll(arg));
  }
  return makeWrapper([]);
}

$.ajax = function(opts) {
  inflightFetches += 1;
  const data = opts.data || {};
  const action = data.action;
  (async () => {
    try {
      if (action === 'updateCategory') {
        await new Promise(r => setTimeout(r, 200));
        if (scenario === 'fail_category') {
          requestLog.push('updateCategory:FAIL');
          if (opts.error) opts.error({ statusText: 'Injected failure' });
          return;
        }
      }
      if (scenario === 'fail_other_row_detail' && action === 'updateField' && data.field === 'detail') {
        requestLog.push('updateField(detail):FAIL');
        if (opts.error) opts.error({ statusText: 'Injected detail failure' });
        return;
      }
      requestLog.push(`${action}:${data.recordId || ''}:${data.field || data.category || data.value || ''}`);
      const json = await callBackend(opts.url, data);
      if (action === 'getRecords' && delayNextGetRecordsOnce) {
        delayNextGetRecordsOnce = false;
        await new Promise(r => setTimeout(r, 200));
      }
      if (opts.success) opts.success(json);
    } catch (err) {
      if (opts.error) opts.error(err);
    } finally {
      inflightFetches -= 1;
      checkIdle();
    }
  })();
};

const sandbox = {
  $,
  jQuery: $,
  document: documentObj,
  console: { log: (...a) => console.error(...a), error: (...a) => console.error(...a) },
  alert: (msg) => alerts.push(String(msg)),
  confirm: () => true,
  flatpickr: (_el, opts) => {
    lastFlatpickrOpts = opts;
    return { open() {}, isOpen: false };
  },
  Chart: function() { return { destroy() {} }; },
  setTimeout,
  clearTimeout,
  Promise,
  Map,
  Set,
  Array,
  Date,
  String,
  Number,
  JSON,
  parseInt,
};

vm.runInNewContext(appScript, sandbox);

(async () => {
  for (const fn of readyCallbacks) fn();
  await new Promise(r => setTimeout(r, 40));
  await waitForNetworkIdle();

  requestLog.length = 0;

  if (scenario === 'delayed_category_then_subcategory') {
    const catSel = $('#recordTable .categorySelect').eq(0);
    const subSel = $('#recordTable .subcategorySelect').eq(0);
    catSel.val('Life').trigger('change');
    subSel.val('Meals').trigger('change');
  } else if (scenario === 'fail_category') {
    const catSel = $('#recordTable .categorySelect').eq(0);
    const subSel = $('#recordTable .subcategorySelect').eq(0);
    catSel.val('Life').trigger('change');
    subSel.val('Meals').trigger('change');
  } else if (scenario === 'refresh_from_other_row_time_edit') {
    // Row 0 has a slow category -> subcategory edit
    $('#recordTable .categorySelect').eq(0).val('Life').trigger('change');
    $('#recordTable .subcategorySelect').eq(0).val('Sleep').trigger('change');
    // Immediately edit Row 1's start time (triggers updateTimeBoundary -> loadRecords -> renderTable)
    $('#recordTable .startTimeCell').eq(1).trigger('click');
    lastFlatpickrOpts.onClose([], '11:00');
  } else if (scenario === 'fail_other_row_detail') {
    // Row 0 has a slow category -> subcategory edit
    $('#recordTable .categorySelect').eq(0).val('Life').trigger('change');
    $('#recordTable .subcategorySelect').eq(0).val('Sleep').trigger('change');
    // Immediately make a failing detail edit on Row 1 (triggers alert + loadRecords -> renderTable)
    $('#recordTable .detailInput').eq(1).val('Should revert').trigger('change');
  } else if (scenario === 'date_navigation_preserves_pending') {
    // Row 0 has a slow category -> subcategory edit
    $('#recordTable .categorySelect').eq(0).val('Life').trigger('change');
    $('#recordTable .subcategorySelect').eq(0).val('Sleep').trigger('change');
    // Immediately navigate to yesterday and then back to today
    $('#btnPrevDate').trigger('click');
    await new Promise(r => setTimeout(r, 30));
    $('#btnNextDate').trigger('click');
  } else if (scenario === 'rapid_same_row_across_refresh') {
    // Rapid chain on Row 0: Work/Coding -> Life (200ms) -> Sleep -> Work (200ms) -> Meetings
    const cat0 = $('#recordTable .categorySelect').eq(0);
    const sub0 = $('#recordTable .subcategorySelect').eq(0);
    cat0.val('Life').trigger('change');
    sub0.val('Sleep').trigger('change');
    // Trigger an overlapping refresh from Row 1 time edit mid-flight
    $('#recordTable .startTimeCell').eq(1).trigger('click');
    lastFlatpickrOpts.onClose([], '11:30');
    cat0.val('Work').trigger('change');
    sub0.val('Meetings').trigger('change');
  } else if (scenario === 'delayed_get_records_during_edit') {
    // Delay the upcoming refresh getRecords response after it reads stale DB state
    delayNextGetRecordsOnce = true;
    $('#recordTable .startTimeCell').eq(1).trigger('click');
    lastFlatpickrOpts.onClose([], '11:00');
    // Wait until getRecords has started (read stale DB) and is in its 200ms flight delay
    await new Promise(r => setTimeout(r, 30));
    // User edits Row 0 while that stale getRecords response is still in flight
    $('#recordTable .categorySelect').eq(0).val('Life').trigger('change');
    $('#recordTable .subcategorySelect').eq(0).val('Sleep').trigger('change');
    $('#recordTable .detailInput').eq(0).val('Fresh edit').trigger('change');
  } else if (scenario === 'insert_above_after_delayed_edit') {
    // Row 0 has a delayed category edit, then immediately insert a new row above Row 0
    $('#recordTable .categorySelect').eq(0).val('Life').trigger('change');
    $('#recordTable .insertRowBtn').eq(0).trigger('click');
  }

  await new Promise(r => setTimeout(r, 500));
  await waitForNetworkIdle();
  await new Promise(r => setTimeout(r, 50));
  await waitForNetworkIdle();

  const rowsDom = [];
  $('#recordTable tbody tr').each(function() {
    const $tr = $(this);
    rowsDom.push({
      id: parseInt($tr.attr('data-record-id'), 10),
      starttime: $tr.find('.startTimeCell').text(),
      category: $tr.find('.categorySelect').val(),
      subcategory: $tr.find('.subcategorySelect').val(),
      detail: $tr.find('.detailInput').val(),
    });
  });

  process.stdout.write(JSON.stringify({ type: 'done', result: { requestLog, alerts, rowsDom } }) + '\n');
  rl.close();
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""


def _run_node_scenario(flask_app, app_script: str, scenario: str) -> dict:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.fail(
            "Node.js is required on PATH to run tests/test_frontend_race.py"
        )

    proc = subprocess.Popen(
        [node_bin, "-e", NODE_HARNESS],
        env={
            **os.environ,
            "APP_SCRIPT": app_script,
            "SCENARIO": scenario,
        },
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    client = flask_app.test_client()
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    result = None
    for line in proc.stdout:
        msg = json.loads(line)
        if msg["type"] == "rpc":
            resp = client.post("/" + msg["url"], data=msg["data"])
            proc.stdin.write(
                json.dumps({"id": msg["id"], "body": resp.get_json()}) + "\n"
            )
            proc.stdin.flush()
        elif msg["type"] == "done":
            result = msg["result"]
            break

    proc.stdin.close()
    returncode = proc.wait(timeout=15)
    stderr_out = proc.stderr.read()
    if returncode != 0 or result is None:
        raise AssertionError(
            f"Node harness failed (exit {returncode}):\nSTDERR:\n{stderr_out}"
        )
    return result


def test_delayed_category_request_preserves_subsequent_subcategory_selection(seeded_app):
    today_str, _, flask_app = seeded_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(
        flask_app, app_script, "delayed_category_then_subcategory"
    )

    assert result["alerts"] == []
    assert [r.split(":")[0] for r in result["requestLog"]] == [
        "updateCategory",
        "updateField",
    ]
    assert result["rowsDom"][0]["category"] == "Life"
    assert result["rowsDom"][0]["subcategory"] == "Meals"

    records = (
        flask_app.test_client()
        .post("/api/save", data={"action": "getRecords", "date": today_str})
        .get_json()["data"]
    )
    assert records[0]["category"] == "Life"
    assert records[0]["subcategory"] == "Meals"


def test_failed_delayed_category_cancels_queued_subcategory_and_restores_ui(seeded_app):
    today_str, _, flask_app = seeded_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(flask_app, app_script, "fail_category")

    assert [r.split(":")[0] for r in result["requestLog"]] == [
        "updateCategory",
        "getRecords",
    ]
    assert len(result["alerts"]) == 1
    assert result["rowsDom"][0]["category"] == "Work"
    assert result["rowsDom"][0]["subcategory"] == "Coding"

    records = (
        flask_app.test_client()
        .post("/api/save", data={"action": "getRecords", "date": today_str})
        .get_json()["data"]
    )
    assert records[0]["category"] == "Work"
    assert records[0]["subcategory"] == "Coding"


def test_table_refresh_from_other_row_time_edit_preserves_pending_edits(two_row_app):
    today_str, _, flask_app = two_row_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(
        flask_app, app_script, "refresh_from_other_row_time_edit"
    )

    assert result["alerts"] == []
    assert result["rowsDom"][0]["category"] == "Life"
    assert result["rowsDom"][0]["subcategory"] == "Sleep"
    assert result["rowsDom"][1]["starttime"] == "11:00"

    records = (
        flask_app.test_client()
        .post("/api/save", data={"action": "getRecords", "date": today_str})
        .get_json()["data"]
    )
    assert records[0]["category"] == "Life"
    assert records[0]["subcategory"] == "Sleep"
    assert records[0]["endtime"] == "11:00"
    assert records[1]["starttime"] == "11:00"


def test_failed_save_on_other_row_does_not_drop_pending_edits(two_row_app):
    today_str, _, flask_app = two_row_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(flask_app, app_script, "fail_other_row_detail")

    assert len(result["alerts"]) == 1
    assert result["rowsDom"][0]["category"] == "Life"
    assert result["rowsDom"][0]["subcategory"] == "Sleep"
    assert result["rowsDom"][1]["detail"] == "Initial detail"

    records = (
        flask_app.test_client()
        .post("/api/save", data={"action": "getRecords", "date": today_str})
        .get_json()["data"]
    )
    assert records[0]["category"] == "Life"
    assert records[0]["subcategory"] == "Sleep"
    assert records[1]["detail"] == "Initial detail"


def test_date_navigation_does_not_drop_pending_edits_on_previous_date(seeded_app):
    today_str, _, flask_app = seeded_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(
        flask_app, app_script, "date_navigation_preserves_pending"
    )

    assert result["alerts"] == []
    assert result["rowsDom"][0]["category"] == "Life"
    assert result["rowsDom"][0]["subcategory"] == "Sleep"

    records = (
        flask_app.test_client()
        .post("/api/save", data={"action": "getRecords", "date": today_str})
        .get_json()["data"]
    )
    assert records[0]["category"] == "Life"
    assert records[0]["subcategory"] == "Sleep"


def test_rapid_edits_on_same_row_across_refresh_stay_ordered(two_row_app):
    today_str, _, flask_app = two_row_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(
        flask_app, app_script, "rapid_same_row_across_refresh"
    )

    assert result["alerts"] == []
    assert result["rowsDom"][0]["category"] == "Work"
    assert result["rowsDom"][0]["subcategory"] == "Meetings"
    assert result["rowsDom"][1]["starttime"] == "11:30"

    records = (
        flask_app.test_client()
        .post("/api/save", data={"action": "getRecords", "date": today_str})
        .get_json()["data"]
    )
    assert records[0]["category"] == "Work"
    assert records[0]["subcategory"] == "Meetings"
    assert records[0]["endtime"] == "11:30"
    assert records[1]["starttime"] == "11:30"


def test_delayed_get_records_does_not_overwrite_newer_edits(two_row_app):
    today_str, _, flask_app = two_row_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(
        flask_app, app_script, "delayed_get_records_during_edit"
    )

    assert result["alerts"] == []
    assert result["rowsDom"][0]["category"] == "Life"
    assert result["rowsDom"][0]["subcategory"] == "Sleep"
    assert result["rowsDom"][0]["detail"] == "Fresh edit"
    assert result["rowsDom"][1]["starttime"] == "11:00"

    records = (
        flask_app.test_client()
        .post("/api/save", data={"action": "getRecords", "date": today_str})
        .get_json()["data"]
    )
    assert records[0]["category"] == "Life"
    assert records[0]["subcategory"] == "Sleep"
    assert records[0]["detail"] == "Fresh edit"
    assert records[0]["endtime"] == "11:00"
    assert records[1]["starttime"] == "11:00"


def test_insert_above_waits_for_pending_edit_and_renders_above_target_row(seeded_app):
    today_str, _, flask_app = seeded_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(
        flask_app, app_script, "insert_above_after_delayed_edit"
    )

    assert result["alerts"] == []
    assert [r.split(":")[0] for r in result["requestLog"][:2]] == [
        "updateCategory",
        "insertRecordAbove",
    ]
    assert len(result["rowsDom"]) == 2
    assert result["rowsDom"][0]["category"] == ""
    assert result["rowsDom"][1]["category"] == "Life"

    records = (
        flask_app.test_client()
        .post("/api/save", data={"action": "getRecords", "date": today_str})
        .get_json()["data"]
    )
    assert len(records) == 2
    assert records[0]["category"] == ""
    assert records[1]["category"] == "Life"
