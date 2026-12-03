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
    this.props = { hidden: Boolean(attrs.hidden), inert: false, disabled: Boolean(attrs.disabled) };
    this.children = [];
    this.parent = null;
    this.classes = new Set((attrs.class || '').split(/\s+/).filter(Boolean));
    this._value = '';
    this._text = '';
    this.listeners = {};
    this.delegated = [];
  }
  focus() {}
  getText() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map(c => c.getText()).join('');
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
    const tokens = selector.match(/(?:#[^.#\s]+|\.[^.#\s]+|[^.#\s]+)/g) || [];
    if (tokens.length === 0) return false;
    return tokens.every(tok => {
      if (tok.startsWith('#')) return this.attrs.id === tok.slice(1);
      if (tok.startsWith('.')) return this.classes.has(tok.slice(1));
      return this.tagName === tok.toUpperCase();
    });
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

let docRoot;
let idEls;
let readyCallbacks = [];
const alerts = [];
const requestLog = [];
let inflightFetches = 0;
let idleResolvers = [];
let lastFlatpickrOpts = null;
let delayNextGetRecordsOnce = false;
let failFinishOnce = false;
let failStartOnce = false;
let docEventListeners = {};

const storageBacking = new Map();
const localStorageMock = {
  getItem: (k) => (storageBacking.has(String(k)) ? storageBacking.get(String(k)) : null),
  setItem: (k, v) => { storageBacking.set(String(k), String(v)); },
  removeItem: (k) => { storageBacking.delete(String(k)); },
};

function initDom() {
  docRoot = new NodeEl('body');
  idEls = {};
  readyCallbacks = [];
  docEventListeners = {};
  for (const id of [
    'logScreen', 'currentDate', 'btnPrevDate', 'btnNextDate', 'btnNewTime',
    'addCategoryBtn', 'saveCategoriesBtn', 'settingsButton',
    'summaryButton', 'updateCharts', 'settingsModal', 'summaryModal',
    'categoryList', 'startDate', 'endDate', 'pieChart', 'barChart',
    'gemSetupModal', 'gemSetupForm', 'gemSetupIcon', 'gemSetupDuration',
    'gemCategorySelect', 'gemSubcategorySelect', 'gemDetailsInput',
    'gemSetupCancel', 'gemSetupStart',
    'timerScreen', 'timerFace', 'timerClock', 'timerHint',
    'stopConfirmOverlay', 'btnKeepGoing', 'btnConfirmStop',
    'conflictResolveOverlay', 'conflictOverlapList',
    'btnKeepExistingConflict', 'btnUseFocusedConflict'
  ]) {
    const tag = id.includes('Date') && id !== 'currentDate'
      ? 'input'
      : (id === 'gemSetupForm' ? 'form' : (id.includes('Select') ? 'select' : ((id === 'gemSetupStart' || id === 'gemSetupCancel' || id.startsWith('btn')) ? 'button' : 'div')));
    const attrs = { id };
    if (id === 'btnNewTime') attrs.class = 'btn btn-success log-action-btn';
    if (id === 'timerScreen' || id === 'stopConfirmOverlay' || id === 'conflictResolveOverlay') attrs.hidden = true;
    const el = new NodeEl(tag, attrs);
    docRoot.append(el);
    idEls[id] = el;
  }
  for (const [mins, cls] of [[10, 'green'], [25, 'blue'], [40, 'plum']]) {
    const btn = new NodeEl('button', {
      type: 'button',
      class: `gem-pick-btn log-action-btn ${cls}`,
      'data-minutes': String(mins),
    });
    docRoot.append(btn);
  }
  const recordTable = new NodeEl('table', { id: 'recordTable' });
  const tbody = new NodeEl('tbody');
  recordTable.append(tbody);
  docRoot.append(recordTable);
  idEls.recordTable = recordTable;
}
initDom();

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
      if (val === undefined) return arr[0] ? arr[0].getText() : '';
      arr.forEach(el => { el.children = []; el._text = String(val); });
      return w;
    },
    html(val) {
      if (val === undefined) return '';
      arr.forEach(el => { el._html = String(val); });
      return w;
    },
    addClass(cls) {
      arr.forEach(el => {
        for (const c of String(cls).split(/\s+/).filter(Boolean)) el.classes.add(c);
        el.attrs.class = Array.from(el.classes).join(' ');
      });
      return w;
    },
    val(v) {
      if (v === undefined) return arr[0] ? String(arr[0]._value) : '';
      arr.forEach(el => { el._value = String(v); });
      return w;
    },
    attr(k, v) {
      if (v === undefined) return arr[0] ? arr[0].attrs[k] : undefined;
      arr.forEach(el => {
        el.attrs[k] = String(v);
        if (k === 'class') {
          el.classes = new Set(String(v).split(/\s+/).filter(Boolean));
        }
      });
      return w;
    },
    focus() {
      if (arr[0]) arr[0].focus();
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
        if (evt === 'click' && el.props.disabled) {
          continue;
        }
        const eventObj = { target: el, preventDefault() {} };
        for (const fn of (el.listeners[evt] || [])) fn.call(el, eventObj);
        let cur = el;
        while (cur) {
          for (const d of cur.delegated) {
            if (d.evt === evt && el.matches(d.sel)) {
              d.fn.call(el, eventObj);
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
  addEventListener: (evt, fn) => {
    docEventListeners[evt] = docEventListeners[evt] || [];
    docEventListeners[evt].push(fn);
  },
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
      if (action === 'startFocusedSession' && (scenario === 'double_start_while_pending' || scenario === 'fail_then_retry_start')) {
        await new Promise(r => setTimeout(r, 200));
        if (failStartOnce) {
          failStartOnce = false;
          requestLog.push('startFocusedSession:FAIL');
          if (opts.error) opts.error({ statusText: 'Injected start failure' });
          return;
        }
      }
      if (action === 'finishFocusedSession' && failFinishOnce) {
        failFinishOnce = false;
        requestLog.push('finishFocusedSession:FAIL');
        if (opts.error) opts.error({ statusText: 'Injected finish failure' });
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

let fakeNowMs = process.env.FAKE_NOW_ISO
  ? Date.parse(process.env.FAKE_NOW_ISO)
  : 1_700_000_000_000;
const useFakeDateInstance = Boolean(process.env.FAKE_NOW_ISO);
class FakeDate extends Date {
  constructor(...args) {
    if (args.length === 0 && useFakeDateInstance) {
      super(fakeNowMs);
    } else {
      super(...args);
    }
  }
  static now() { return fakeNowMs; }
}

const activeIntervals = new Set();
function trackedSetInterval(fn, ms) {
  const handle = setInterval(fn, ms);
  activeIntervals.add(handle);
  return handle;
}
function trackedClearInterval(handle) {
  activeIntervals.delete(handle);
  clearInterval(handle);
}

function createSandbox() {
  return {
    $,
    jQuery: $,
    document: documentObj,
    localStorage: localStorageMock,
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
    setInterval: trackedSetInterval,
    clearInterval: trackedClearInterval,
    Promise,
    Map,
    Set,
    Array,
    Date: FakeDate,
    Intl,
    String,
    Number,
    Math,
    JSON,
    parseInt,
  };
}

let sandbox = createSandbox();
vm.runInNewContext(appScript, sandbox);

async function reloadFreshPage() {
  for (const h of Array.from(activeIntervals)) trackedClearInterval(h);
  initDom();
  sandbox = createSandbox();
  vm.runInNewContext(appScript, sandbox);
  for (const fn of readyCallbacks) fn();
  await new Promise(r => setTimeout(r, 40));
  await waitForNetworkIdle();
}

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
  } else if (scenario === 'gem_early_stop_flow') {
    $('.gem-pick-btn.blue').trigger('click');
    const setupTitle = $('#gemSetupDuration').text();
    const setupHasBlue = idEls.gemSetupIcon.classes.has('blue');
    $('#gemCategorySelect').val('Work').trigger('change');
    const subDisabled = $('#gemSubcategorySelect').prop('disabled');
    $('#gemSubcategorySelect').val('Coding');
    $('#gemDetailsInput').val('Early stop task');
    $('#gemSetupForm').trigger('submit');
    await new Promise(r => setTimeout(r, 40));
    await waitForNetworkIdle();

    const clockStart = $('#timerClock').text();
    const hintStart = $('#timerHint').text();
    fakeNowMs += 5 * 60_000;
    vm.runInContext('drawTimer()', sandbox);
    const clock5m = $('#timerClock').text();

    $('#timerFace').trigger('click');
    const stopPromptOpened = !$('#stopConfirmOverlay').prop('hidden');
    $('#btnKeepGoing').trigger('click');
    const stopPromptClosed = $('#stopConfirmOverlay').prop('hidden');

    fakeNowMs += 5 * 60_000;
    vm.runInContext('drawTimer()', sandbox);
    const clock10m = $('#timerClock').text();

    $('#timerFace').trigger('click');
    $('#btnConfirmStop').trigger('click');
    await new Promise(r => setTimeout(r, 40));
    await waitForNetworkIdle();

    process.stdout.write(JSON.stringify({
      type: 'done',
      result: {
        requestLog, alerts,
        extra: { setupTitle, setupHasBlue, subDisabled, clockStart, hintStart, clock5m, stopPromptOpened, stopPromptClosed, clock10m, timerHidden: $('#timerScreen').prop('hidden') },
        rowsDom: (() => {
          const out = [];
          $('#recordTable tbody tr').each(function() {
            const $tr = $(this);
            out.push({
              id: parseInt($tr.attr('data-record-id'), 10),
              gem: parseInt($tr.attr('data-gem'), 10),
              hasGemIcon: $tr.find('.startTimeCell .gem').length > 0,
              starttime: $tr.find('.startTimeCell').text(),
              category: $tr.find('.categorySelect').val(),
              subcategory: $tr.find('.subcategorySelect').val(),
              detail: $tr.find('.detailInput').val(),
            });
          });
          return out;
        })()
      }
    }) + '\n');
    rl.close();
    return;
  } else if (scenario === 'gem_goal_reached_overtime_flow') {
    $('.gem-pick-btn.green').trigger('click');
    $('#gemCategorySelect').val('Life').trigger('change');
    $('#gemSubcategorySelect').val('Meals');
    $('#gemDetailsInput').val('Overtime session');
    $('#gemSetupForm').trigger('submit');
    await new Promise(r => setTimeout(r, 40));
    await waitForNetworkIdle();

    fakeNowMs += (9 * 60 + 50) * 1000;
    vm.runInContext('drawTimer()', sandbox);
    $('#timerFace').trigger('click');
    const promptOpenBeforeGoal = !$('#stopConfirmOverlay').prop('hidden');

    fakeNowMs += (2 * 60 + 25) * 1000;
    vm.runInContext('drawTimer()', sandbox);
    const promptDismissedAtGoal = $('#stopConfirmOverlay').prop('hidden');
    const overtimeClock = $('#timerClock').text();
    const overtimeHint = $('#timerHint').text();

    $('#timerFace').trigger('click');
    await new Promise(r => setTimeout(r, 40));
    await waitForNetworkIdle();

    process.stdout.write(JSON.stringify({
      type: 'done',
      result: {
        requestLog, alerts,
        extra: { promptOpenBeforeGoal, promptDismissedAtGoal, overtimeClock, overtimeHint, timerHidden: $('#timerScreen').prop('hidden') },
        rowsDom: (() => {
          const out = [];
          $('#recordTable tbody tr').each(function() {
            const $tr = $(this);
            out.push({
              id: parseInt($tr.attr('data-record-id'), 10),
              gem: parseInt($tr.attr('data-gem'), 10),
              hasGemIcon: $tr.find('.startTimeCell .gem').length > 0,
              gemGreen: $tr.find('.startTimeCell .gem.green').length > 0,
              starttime: $tr.find('.startTimeCell').text(),
              category: $tr.find('.categorySelect').val(),
              subcategory: $tr.find('.subcategorySelect').val(),
              detail: $tr.find('.detailInput').val(),
            });
          });
          return out;
        })()
      }
    }) + '\n');
    rl.close();
    process.exit(0);
    return;
  } else if (scenario === 'restore_after_refresh_countdown_and_overtime') {
    $('.gem-pick-btn.green').trigger('click');
    $('#gemCategorySelect').val('Work').trigger('change');
    $('#gemSubcategorySelect').val('Coding');
    $('#gemDetailsInput').val('Reload survival');
    $('#gemSetupForm').trigger('submit');
    await new Promise(r => setTimeout(r, 40));
    await waitForNetworkIdle();

    const savedAfterStart = localStorageMock.getItem('timelylog.activeFocusedSession');

    // Simulate reload 4 minutes into the 10-minute session -> 06:00 countdown
    fakeNowMs += 4 * 60_000;
    await reloadFreshPage();
    const timerVisibleAfterReload1 = !$('#timerScreen').prop('hidden');
    const clockAfterReload1 = $('#timerClock').text();
    const hintAfterReload1 = $('#timerHint').text();

    // Simulate another reload at 12 minutes elapsed -> +02:00 overtime
    fakeNowMs += 8 * 60_000;
    await reloadFreshPage();
    const timerVisibleAfterReload2 = !$('#timerScreen').prop('hidden');
    const clockAfterReload2 = $('#timerClock').text();
    const hintAfterReload2 = $('#timerHint').text();

    // Failed finish must NOT clear saved timer state
    failFinishOnce = true;
    $('#timerFace').trigger('click');
    await new Promise(r => setTimeout(r, 40));
    await waitForNetworkIdle();
    const savedAfterFailedFinish = localStorageMock.getItem('timelylog.activeFocusedSession');

    // Successful finish clears saved timer state and returns to log
    $('#timerFace').trigger('click');
    await new Promise(r => setTimeout(r, 40));
    await waitForNetworkIdle();
    const savedAfterSuccessFinish = localStorageMock.getItem('timelylog.activeFocusedSession');

    process.stdout.write(JSON.stringify({
      type: 'done',
      result: {
        requestLog,
        alerts,
        extra: {
          hasSavedAfterStart: Boolean(savedAfterStart),
          timerVisibleAfterReload1,
          clockAfterReload1,
          hintAfterReload1,
          timerVisibleAfterReload2,
          clockAfterReload2,
          hintAfterReload2,
          hasSavedAfterFailedFinish: Boolean(savedAfterFailedFinish),
          savedAfterSuccessFinish,
          timerHiddenAfterFinish: $('#timerScreen').prop('hidden'),
        },
        rowsDom: (() => {
          const out = [];
          $('#recordTable tbody tr').each(function() {
            const $tr = $(this);
            out.push({
              id: parseInt($tr.attr('data-record-id'), 10),
              gem: parseInt($tr.attr('data-gem'), 10),
              category: $tr.find('.categorySelect').val(),
              detail: $tr.find('.detailInput').val(),
            });
          });
          return out;
        })(),
      }
    }) + '\n');
    rl.close();
    process.exit(0);
    return;
  } else if (scenario === 'double_start_while_pending') {
    // Also queue a pending row edit so Start has to await it before sending startFocusedSession
    $('#recordTable .categorySelect').eq(0).val('Life').trigger('change');
    $('.gem-pick-btn.green').trigger('click');
    $('#gemCategorySelect').val('Work').trigger('change');
    $('#gemDetailsInput').val('Single row only');

    // Rapidly submit Start twice
    $('#gemSetupForm').trigger('submit');
    const disabledImmediately = $('#gemSetupStart').prop('disabled');
    $('#gemSetupForm').trigger('submit');
    await new Promise(r => setTimeout(r, 450));
    await waitForNetworkIdle();

    process.stdout.write(JSON.stringify({
      type: 'done',
      result: {
        requestLog,
        alerts,
        extra: { disabledImmediately, timerVisible: !$('#timerScreen').prop('hidden') },
        rowsDom: [],
      }
    }) + '\n');
    rl.close();
    process.exit(0);
    return;
  } else if (scenario === 'fail_then_retry_start') {
    failStartOnce = true;
    $('.gem-pick-btn.green').trigger('click');
    $('#gemCategorySelect').val('Work').trigger('change');
    $('#gemSetupForm').trigger('submit');
    const disabledWhilePending = $('#gemSetupStart').prop('disabled');
    await new Promise(r => setTimeout(r, 250));
    await waitForNetworkIdle();
    const reenabledAfterFail = !$('#gemSetupStart').prop('disabled');

    // Retry submit now succeeds
    $('#gemSetupForm').trigger('submit');
    await new Promise(r => setTimeout(r, 250));
    await waitForNetworkIdle();

    process.stdout.write(JSON.stringify({
      type: 'done',
      result: {
        requestLog,
        alerts,
        extra: {
          disabledWhilePending,
          reenabledAfterFail,
          timerVisibleAfterRetry: !$('#timerScreen').prop('hidden'),
        },
        rowsDom: [],
      }
    }) + '\n');
    rl.close();
    process.exit(0);
    return;
  } else if (scenario === 'date_gating_for_gems') {
    const todayGemDisabled = $('.gem-pick-btn').eq(0).prop('disabled');
    const todayNewTimeDisabled = $('#btnNewTime').prop('disabled');

    $('#btnPrevDate').trigger('click');
    await new Promise(r => setTimeout(r, 40));
    await waitForNetworkIdle();
    const pastDateText = $('#currentDate').text();
    const pastGemDisabled = $('.gem-pick-btn').eq(0).prop('disabled');
    const pastNewTimeDisabled = $('#btnNewTime').prop('disabled');
    // Attempting to click a disabled gem button on a past date must not trigger setup/start
    $('.gem-pick-btn.green').trigger('click');

    $('#btnNextDate').trigger('click');
    await new Promise(r => setTimeout(r, 40));
    await waitForNetworkIdle();
    const backTodayGemDisabled = $('.gem-pick-btn').eq(0).prop('disabled');

    process.stdout.write(JSON.stringify({
      type: 'done',
      result: {
        requestLog,
        alerts,
        extra: {
          todayGemDisabled,
          todayNewTimeDisabled,
          pastDateText,
          pastGemDisabled,
          pastNewTimeDisabled,
          backTodayGemDisabled,
        },
        rowsDom: [],
      }
    }) + '\n');
    rl.close();
    process.exit(0);
    return;
  } else if (scenario === 'overnight_conflict_ui_flow') {
    $('.gem-pick-btn.green').trigger('click');
    $('#gemCategorySelect').val('Work').trigger('change');
    $('#gemSubcategorySelect').val('Coding');
    $('#gemDetailsInput').val('Late work');
    $('#gemSetupForm').trigger('submit');
    await new Promise(r => setTimeout(r, 40));
    await waitForNetworkIdle();

    // Advance 15 minutes past 23:55 -> 00:10 next day (overtime +05:00)
    fakeNowMs += 15 * 60_000;
    vm.runInContext('drawTimer()', sandbox);
    $('#timerFace').trigger('click');
    await new Promise(r => setTimeout(r, 40));
    await waitForNetworkIdle();

    const conflictVisible = !$('#conflictResolveOverlay').prop('hidden');
    const overlapItems = [];
    $('#conflictOverlapList li').each(function() {
      overlapItems.push($(this).text());
    });

    // Reload three minutes later and confirm directly from the restored prompt.
    fakeNowMs += 3 * 60_000;
    await reloadFreshPage();
    const restoredOverlapItems = [];
    $('#conflictOverlapList li').each(function() {
      restoredOverlapItems.push($(this).text());
    });
    const conflictVisibleAfterReload = !$('#conflictResolveOverlay').prop('hidden');
    $('#btnKeepExistingConflict').trigger('click');
    await new Promise(r => setTimeout(r, 40));
    await waitForNetworkIdle();

    process.stdout.write(JSON.stringify({
      type: 'done',
      result: {
        requestLog,
        alerts,
        extra: {
          conflictVisible,
          overlapItems,
          conflictVisibleAfterReload,
          restoredOverlapItems,
          conflictHiddenAfterResolve: $('#conflictResolveOverlay').prop('hidden'),
          timerHiddenAfterResolve: $('#timerScreen').prop('hidden'),
          savedSessionAfterResolve: localStorageMock.getItem('timelylog.activeFocusedSession'),
        },
        rowsDom: [],
      }
    }) + '\n');
    rl.close();
    process.exit(0);
    return;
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
  process.exit(0);
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""


def _run_node_scenario(
    flask_app,
    app_script: str,
    scenario: str,
    extra_env: dict[str, str] | None = None,
    on_rpc=None,
) -> dict:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.fail(
            "Node.js is required on PATH to run tests/test_frontend_race.py"
        )

    env = {
        **os.environ,
        "APP_SCRIPT": app_script,
        "SCENARIO": scenario,
    }
    if extra_env:
        env.update(extra_env)

    proc = subprocess.Popen(
        [node_bin, "-e", NODE_HARNESS],
        env=env,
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
            if on_rpc is not None:
                on_rpc(msg["data"])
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


def test_gem_buttons_disabled_on_past_date_and_reenabled_on_today(seeded_app):
    today_str, yesterday_str, flask_app = seeded_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(flask_app, app_script, "date_gating_for_gems")
    extra = result["extra"]

    assert result["alerts"] == []
    assert extra["todayGemDisabled"] is False
    assert extra["todayNewTimeDisabled"] is False
    assert extra["pastDateText"] == yesterday_str
    assert extra["pastGemDisabled"] is True
    assert extra["pastNewTimeDisabled"] is False
    assert extra["backTodayGemDisabled"] is False
    assert not any(r.startswith("startFocusedSession") for r in result["requestLog"])


def test_overnight_finish_against_existing_next_day_entry_resolves_conflict(tmp_path: Path):
    tz = ZoneInfo("Europe/Helsinki")
    clock = {"dt": datetime(2026, 12, 3, 23, 55, tzinfo=tz)}
    flask_app = create_app(db_path=str(tmp_path / "overnight_ui.db"), now_dt_fn=lambda: clock["dt"])
    client = flask_app.test_client()

    categories = [
        {"Category": "Work", "Color": "#ff0000", "Subcategories": "Coding|Meetings"},
        {"Category": "Life", "Color": "#00ff00", "Subcategories": "Sleep|Meals"},
    ]
    client.post("/api/save", data={"action": "saveCategories", "categories": json.dumps(categories)})
    client.post("/api/save", data={"action": "getRecords", "date": "2026-12-03"})

    # Seed overlapping entry on 2026-12-04: 00:05-01:00 Life/Sleep
    d4_row = client.post("/api/save", data={"action": "getRecords", "date": "2026-12-04"}).get_json()["data"][0]
    client.post("/api/save", data={"action": "updateField", "date": "2026-12-04", "recordId": d4_row["id"], "field": "endtime", "value": "01:00"})
    client.post("/api/save", data={"action": "updateField", "date": "2026-12-04", "recordId": d4_row["id"], "field": "starttime", "value": "00:05"})
    client.post("/api/save", data={"action": "updateCategory", "date": "2026-12-04", "recordId": d4_row["id"], "category": "Life", "subcategory": "Sleep"})

    def advance_clock_for_rpc(data):
        if data.get("action") == "finishFocusedSession":
            if data.get("conflictOwner"):
                clock["dt"] = datetime(2026, 12, 4, 0, 13, tzinfo=tz)
            else:
                clock["dt"] = datetime(2026, 12, 4, 0, 10, tzinfo=tz)

    app_script = _extract_inline_app_script()
    result = _run_node_scenario(
        flask_app,
        app_script,
        "overnight_conflict_ui_flow",
        extra_env={"FAKE_NOW_ISO": "2026-12-03T23:55:00+02:00"},
        on_rpc=advance_clock_for_rpc,
    )
    extra = result["extra"]

    assert result["alerts"] == []
    assert extra["conflictVisible"] is True
    assert len(extra["overlapItems"]) == 1
    assert "00:05–00:10" in extra["overlapItems"][0]
    assert "Life · Sleep" in extra["overlapItems"][0]
    assert extra["conflictHiddenAfterResolve"] is True
    assert extra["timerHiddenAfterResolve"] is True
    assert extra["savedSessionAfterResolve"] is None

    d3 = client.post("/api/save", data={"action": "getRecords", "date": "2026-12-03"}).get_json()["data"]
    d4 = client.post("/api/save", data={"action": "getRecords", "date": "2026-12-04"}).get_json()["data"]
    assert d3[-1]["starttime"] == "23:55" and d3[-1]["endtime"] == "24:00" and d3[-1]["gem"] == 1
    assert [(r["starttime"], r["endtime"], r["category"], r["gem"]) for r in d4] == [
        ("00:00", "00:05", "Work", 0),
        ("00:05", "01:00", "Life", 0),
    ]
    assert records[0]["category"] == ""
    assert records[1]["category"] == "Life"


def test_gem_buttons_colors_labels_and_320px_layout_contract():
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert "--gem-green: #45DD52" in html
    assert "--gem-blue: #1747B0" in html
    assert "--gem-plum: #A4266A" in html
    assert "#0B0B0B" in html
    assert "#F5F5F5" in html
    assert "grid-template-columns: repeat(4, minmax(0, 1fr));" in html
    assert ".log-action-btn" in html
    assert "min-height: 44px;" in html
    assert "white-space: nowrap;" in html
    assert 'class="btn btn-success log-action-btn"' in html
    assert 'class="gem-pick-btn log-action-btn green"' in html
    assert 'class="gem-pick-btn log-action-btn blue"' in html
    assert 'class="gem-pick-btn log-action-btn plum"' in html
    assert 'aria-label="Start a 10-minute focused session"' in html
    assert 'aria-label="Start a 25-minute focused session"' in html
    assert 'aria-label="Start a 40-minute focused session"' in html
    assert ">10m</button>" in html
    assert ">25m</button>" in html
    assert ">40m</button>" in html
    assert "@media (max-width: 400px)" in html
    assert "Preview goal reached" not in html


def test_gem_setup_timer_early_stop_keep_going_and_confirm(seeded_app):
    today_str, _, flask_app = seeded_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(flask_app, app_script, "gem_early_stop_flow")
    extra = result["extra"]

    assert result["alerts"] == []
    assert extra["setupTitle"] == "25-minute focused session"
    assert extra["setupHasBlue"] is True
    assert extra["subDisabled"] is False
    assert extra["clockStart"] == "25:00"
    assert extra["hintStart"] == "Tap anywhere to stop"
    assert extra["clock5m"] == "20:00"
    assert extra["stopPromptOpened"] is True
    assert extra["stopPromptClosed"] is True
    assert extra["clock10m"] == "15:00"
    assert extra["timerHidden"] is True

    assert len(result["rowsDom"]) == 2
    assert result["rowsDom"][1]["gem"] == 0
    assert result["rowsDom"][1]["hasGemIcon"] is False
    assert result["rowsDom"][1]["category"] == "Work"
    assert result["rowsDom"][1]["subcategory"] == "Coding"
    assert result["rowsDom"][1]["detail"] == "Early stop task"


def test_gem_timer_goal_reached_dismisses_stop_prompt_and_saves_overtime(seeded_app):
    today_str, _, flask_app = seeded_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(
        flask_app, app_script, "gem_goal_reached_overtime_flow"
    )
    extra = result["extra"]

    assert result["alerts"] == []
    assert extra["promptOpenBeforeGoal"] is True
    assert extra["promptDismissedAtGoal"] is True
    assert extra["overtimeClock"] == "+02:15"
    assert extra["overtimeHint"] == "Goal reached · Tap anywhere to finish"
    assert extra["timerHidden"] is True

    assert len(result["rowsDom"]) == 2
    assert result["rowsDom"][1]["gem"] == 1
    assert result["rowsDom"][1]["hasGemIcon"] is True
    assert result["rowsDom"][1]["gemGreen"] is True
    assert result["rowsDom"][1]["category"] == "Life"
    assert result["rowsDom"][1]["subcategory"] == "Meals"
    assert result["rowsDom"][1]["detail"] == "Overtime session"

    records = (
        flask_app.test_client()
        .post("/api/save", data={"action": "getRecords", "date": today_str})
        .get_json()["data"]
    )
    assert records[1]["gem"] == 1
    assert records[1]["category"] == "Life"
    assert records[1]["subcategory"] == "Meals"


def test_restore_timer_after_refresh_during_countdown_and_overtime(seeded_app):
    today_str, _, flask_app = seeded_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(
        flask_app, app_script, "restore_after_refresh_countdown_and_overtime"
    )
    extra = result["extra"]

    assert extra["hasSavedAfterStart"] is True
    assert extra["timerVisibleAfterReload1"] is True
    assert extra["clockAfterReload1"] == "06:00"
    assert extra["hintAfterReload1"] == "Tap anywhere to stop"
    assert extra["timerVisibleAfterReload2"] is True
    assert extra["clockAfterReload2"] == "+02:00"
    assert extra["hintAfterReload2"] == "Goal reached · Tap anywhere to finish"
    assert extra["hasSavedAfterFailedFinish"] is True
    assert extra["savedAfterSuccessFinish"] is None
    assert extra["timerHiddenAfterFinish"] is True
    assert len(result["alerts"]) == 1  # From the injected finish failure

    records = (
        flask_app.test_client()
        .post("/api/save", data={"action": "getRecords", "date": today_str})
        .get_json()["data"]
    )
    assert len(records) == 2


def test_gem_buttons_disabled_on_past_date_and_reenabled_on_today(seeded_app):
    today_str, yesterday_str, flask_app = seeded_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(flask_app, app_script, "date_gating_for_gems")
    extra = result["extra"]

    assert result["alerts"] == []
    assert extra["todayGemDisabled"] is False
    assert extra["todayNewTimeDisabled"] is False
    assert extra["pastDateText"] == yesterday_str
    assert extra["pastGemDisabled"] is True
    assert extra["pastNewTimeDisabled"] is False
    assert extra["backTodayGemDisabled"] is False
    assert not any(r.startswith("startFocusedSession") for r in result["requestLog"])


def test_overnight_finish_against_existing_next_day_entry_resolves_conflict(tmp_path: Path):
    tz = ZoneInfo("Europe/Helsinki")
    clock = {"dt": datetime(2026, 12, 3, 23, 55, tzinfo=tz)}
    flask_app = create_app(db_path=str(tmp_path / "overnight_ui.db"), now_dt_fn=lambda: clock["dt"])
    client = flask_app.test_client()

    categories = [
        {"Category": "Work", "Color": "#ff0000", "Subcategories": "Coding|Meetings"},
        {"Category": "Life", "Color": "#00ff00", "Subcategories": "Sleep|Meals"},
    ]
    client.post("/api/save", data={"action": "saveCategories", "categories": json.dumps(categories)})
    client.post("/api/save", data={"action": "getRecords", "date": "2026-12-03"})

    # Seed overlapping entry on 2026-12-04: 00:05-01:00 Life/Sleep
    d4_row = client.post("/api/save", data={"action": "getRecords", "date": "2026-12-04"}).get_json()["data"][0]
    client.post("/api/save", data={"action": "updateField", "date": "2026-12-04", "recordId": d4_row["id"], "field": "endtime", "value": "01:00"})
    client.post("/api/save", data={"action": "updateField", "date": "2026-12-04", "recordId": d4_row["id"], "field": "starttime", "value": "00:05"})
    client.post("/api/save", data={"action": "updateCategory", "date": "2026-12-04", "recordId": d4_row["id"], "category": "Life", "subcategory": "Sleep"})

    def advance_clock_for_rpc(data):
        if data.get("action") == "finishFocusedSession":
            if data.get("conflictOwner"):
                clock["dt"] = datetime(2026, 12, 4, 0, 13, tzinfo=tz)
            else:
                clock["dt"] = datetime(2026, 12, 4, 0, 10, tzinfo=tz)

    app_script = _extract_inline_app_script()
    result = _run_node_scenario(
        flask_app,
        app_script,
        "overnight_conflict_ui_flow",
        extra_env={"FAKE_NOW_ISO": "2026-12-03T23:55:00+02:00"},
        on_rpc=advance_clock_for_rpc,
    )
    extra = result["extra"]

    assert result["alerts"] == []
    assert extra["conflictVisible"] is True
    assert len(extra["overlapItems"]) == 1
    assert "00:05–00:10" in extra["overlapItems"][0]
    assert "Life · Sleep" in extra["overlapItems"][0]
    assert extra["conflictHiddenAfterResolve"] is True
    assert extra["timerHiddenAfterResolve"] is True
    assert extra["savedSessionAfterResolve"] is None

    d3 = client.post("/api/save", data={"action": "getRecords", "date": "2026-12-03"}).get_json()["data"]
    d4 = client.post("/api/save", data={"action": "getRecords", "date": "2026-12-04"}).get_json()["data"]
    assert d3[-1]["starttime"] == "23:55" and d3[-1]["endtime"] == "24:00" and d3[-1]["gem"] == 1
    assert [(r["starttime"], r["endtime"], r["category"], r["gem"]) for r in d4] == [
        ("00:00", "00:05", "Work", 0),
        ("00:05", "01:00", "Life", 0),
    ]
    assert records[1]["gem"] == 1
    assert records[1]["detail"] == "Reload survival"


def test_double_start_submit_while_pending_creates_only_one_row(seeded_app):
    today_str, _, flask_app = seeded_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(
        flask_app, app_script, "double_start_while_pending"
    )
    extra = result["extra"]

    assert result["alerts"] == []
    assert extra["disabledImmediately"] is True
    assert extra["timerVisible"] is True

    start_calls = [
        r for r in result["requestLog"] if r.startswith("startFocusedSession")
    ]
    assert len(start_calls) == 1

    records = (
        flask_app.test_client()
        .post("/api/save", data={"action": "getRecords", "date": today_str})
        .get_json()["data"]
    )
    assert len(records) == 2


def test_gem_buttons_disabled_on_past_date_and_reenabled_on_today(seeded_app):
    today_str, yesterday_str, flask_app = seeded_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(flask_app, app_script, "date_gating_for_gems")
    extra = result["extra"]

    assert result["alerts"] == []
    assert extra["todayGemDisabled"] is False
    assert extra["todayNewTimeDisabled"] is False
    assert extra["pastDateText"] == yesterday_str
    assert extra["pastGemDisabled"] is True
    assert extra["pastNewTimeDisabled"] is False
    assert extra["backTodayGemDisabled"] is False
    assert not any(r.startswith("startFocusedSession") for r in result["requestLog"])


def test_overnight_finish_against_existing_next_day_entry_resolves_conflict(tmp_path: Path):
    tz = ZoneInfo("Europe/Helsinki")
    clock = {"dt": datetime(2026, 12, 3, 23, 55, tzinfo=tz)}
    flask_app = create_app(db_path=str(tmp_path / "overnight_ui.db"), now_dt_fn=lambda: clock["dt"])
    client = flask_app.test_client()

    categories = [
        {"Category": "Work", "Color": "#ff0000", "Subcategories": "Coding|Meetings"},
        {"Category": "Life", "Color": "#00ff00", "Subcategories": "Sleep|Meals"},
    ]
    client.post("/api/save", data={"action": "saveCategories", "categories": json.dumps(categories)})
    client.post("/api/save", data={"action": "getRecords", "date": "2026-12-03"})

    # Seed overlapping entry on 2026-12-04: 00:05-01:00 Life/Sleep
    d4_row = client.post("/api/save", data={"action": "getRecords", "date": "2026-12-04"}).get_json()["data"][0]
    client.post("/api/save", data={"action": "updateField", "date": "2026-12-04", "recordId": d4_row["id"], "field": "endtime", "value": "01:00"})
    client.post("/api/save", data={"action": "updateField", "date": "2026-12-04", "recordId": d4_row["id"], "field": "starttime", "value": "00:05"})
    client.post("/api/save", data={"action": "updateCategory", "date": "2026-12-04", "recordId": d4_row["id"], "category": "Life", "subcategory": "Sleep"})

    def advance_clock_for_rpc(data):
        if data.get("action") == "finishFocusedSession":
            if data.get("conflictOwner"):
                clock["dt"] = datetime(2026, 12, 4, 0, 13, tzinfo=tz)
            else:
                clock["dt"] = datetime(2026, 12, 4, 0, 10, tzinfo=tz)

    app_script = _extract_inline_app_script()
    result = _run_node_scenario(
        flask_app,
        app_script,
        "overnight_conflict_ui_flow",
        extra_env={"FAKE_NOW_ISO": "2026-12-03T23:55:00+02:00"},
        on_rpc=advance_clock_for_rpc,
    )
    extra = result["extra"]

    assert result["alerts"] == []
    assert extra["conflictVisible"] is True
    assert len(extra["overlapItems"]) == 1
    assert "00:05–00:10" in extra["overlapItems"][0]
    assert "Life · Sleep" in extra["overlapItems"][0]
    assert extra["conflictHiddenAfterResolve"] is True
    assert extra["timerHiddenAfterResolve"] is True
    assert extra["savedSessionAfterResolve"] is None

    d3 = client.post("/api/save", data={"action": "getRecords", "date": "2026-12-03"}).get_json()["data"]
    d4 = client.post("/api/save", data={"action": "getRecords", "date": "2026-12-04"}).get_json()["data"]
    assert d3[-1]["starttime"] == "23:55" and d3[-1]["endtime"] == "24:00" and d3[-1]["gem"] == 1
    assert [(r["starttime"], r["endtime"], r["category"], r["gem"]) for r in d4] == [
        ("00:00", "00:05", "Work", 0),
        ("00:05", "01:00", "Life", 0),
    ]  # Original row + exactly one focused session row


def test_start_button_reenables_after_failure_and_allows_retry(seeded_app):
    today_str, _, flask_app = seeded_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(flask_app, app_script, "fail_then_retry_start")
    extra = result["extra"]

    assert extra["disabledWhilePending"] is True
    assert extra["reenabledAfterFail"] is True
    assert extra["timerVisibleAfterRetry"] is True
    assert len(result["alerts"]) == 1

    records = (
        flask_app.test_client()
        .post("/api/save", data={"action": "getRecords", "date": today_str})
        .get_json()["data"]
    )
    assert len(records) == 2


def test_gem_buttons_disabled_on_past_date_and_reenabled_on_today(seeded_app):
    today_str, yesterday_str, flask_app = seeded_app
    app_script = _extract_inline_app_script()

    result = _run_node_scenario(flask_app, app_script, "date_gating_for_gems")
    extra = result["extra"]

    assert result["alerts"] == []
    assert extra["todayGemDisabled"] is False
    assert extra["todayNewTimeDisabled"] is False
    assert extra["pastDateText"] == yesterday_str
    assert extra["pastGemDisabled"] is True
    assert extra["pastNewTimeDisabled"] is False
    assert extra["backTodayGemDisabled"] is False
    assert not any(r.startswith("startFocusedSession") for r in result["requestLog"])


def test_overnight_finish_against_existing_next_day_entry_resolves_conflict(tmp_path: Path):
    tz = ZoneInfo("Europe/Helsinki")
    clock = {"dt": datetime(2026, 12, 3, 23, 55, tzinfo=tz)}
    flask_app = create_app(db_path=str(tmp_path / "overnight_ui.db"), now_dt_fn=lambda: clock["dt"])
    client = flask_app.test_client()

    categories = [
        {"Category": "Work", "Color": "#ff0000", "Subcategories": "Coding|Meetings"},
        {"Category": "Life", "Color": "#00ff00", "Subcategories": "Sleep|Meals"},
    ]
    client.post("/api/save", data={"action": "saveCategories", "categories": json.dumps(categories)})
    client.post("/api/save", data={"action": "getRecords", "date": "2026-12-03"})

    # Seed overlapping entry on 2026-12-04: 00:05-01:00 Life/Sleep
    d4_row = client.post("/api/save", data={"action": "getRecords", "date": "2026-12-04"}).get_json()["data"][0]
    client.post("/api/save", data={"action": "updateField", "date": "2026-12-04", "recordId": d4_row["id"], "field": "endtime", "value": "01:00"})
    client.post("/api/save", data={"action": "updateField", "date": "2026-12-04", "recordId": d4_row["id"], "field": "starttime", "value": "00:05"})
    client.post("/api/save", data={"action": "updateCategory", "date": "2026-12-04", "recordId": d4_row["id"], "category": "Life", "subcategory": "Sleep"})

    def advance_clock_for_rpc(data):
        if data.get("action") == "finishFocusedSession":
            if data.get("conflictOwner"):
                clock["dt"] = datetime(2026, 12, 4, 0, 13, tzinfo=tz)
            else:
                clock["dt"] = datetime(2026, 12, 4, 0, 10, tzinfo=tz)

    app_script = _extract_inline_app_script()
    result = _run_node_scenario(
        flask_app,
        app_script,
        "overnight_conflict_ui_flow",
        extra_env={"FAKE_NOW_ISO": "2026-12-03T23:55:00+02:00"},
        on_rpc=advance_clock_for_rpc,
    )
    extra = result["extra"]

    assert result["alerts"] == []
    assert extra["conflictVisible"] is True
    assert len(extra["overlapItems"]) == 1
    assert "00:05–00:10" in extra["overlapItems"][0]
    assert "Life · Sleep" in extra["overlapItems"][0]
    assert extra["conflictHiddenAfterResolve"] is True
    assert extra["timerHiddenAfterResolve"] is True
    assert extra["savedSessionAfterResolve"] is None

    d3 = client.post("/api/save", data={"action": "getRecords", "date": "2026-12-03"}).get_json()["data"]
    d4 = client.post("/api/save", data={"action": "getRecords", "date": "2026-12-04"}).get_json()["data"]
    assert d3[-1]["starttime"] == "23:55" and d3[-1]["endtime"] == "24:00" and d3[-1]["gem"] == 1
    assert [(r["starttime"], r["endtime"], r["category"], r["gem"]) for r in d4] == [
        ("00:00", "00:05", "Work", 0),
        ("00:05", "01:00", "Life", 0),
    ]
    assert extra["conflictVisibleAfterReload"] is True
    assert extra["restoredOverlapItems"] == extra["overlapItems"]
