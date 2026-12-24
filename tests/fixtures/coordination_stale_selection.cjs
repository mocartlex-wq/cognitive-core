const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '../..');
const script = fs.readFileSync(path.join(root, 'sandbox/coordination.html'), 'utf8').match(/<script>([\s\S]+?)<\/script>/)[1];
const next = () => new Promise(resolve => setImmediate(resolve));

function element(tag) {
  return {
    tag, dataset: {}, classList: { add() {}, remove() {}, toggle() {} }, children: [], options: [],
    elements: { verdict: [] }, handlers: {}, value: '', textContent: '', open: false, hidden: false,
    addEventListener(event, callback) { this.handlers[event] = callback; },
    setAttribute(key, value) { this[key] = value; },
    replaceChildren(...children) { this.children = children; this.options = children; },
    append(...children) { this.children.push(...children); },
    querySelectorAll() { return []; },
    showModal() { this.open = true; }, close() { this.open = false; }, reset() {},
    reportValidity() { return true; }, setCustomValidity() {}
  };
}

async function run() {
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, element(id));
    return elements.get(id);
  };
  const document = {
    getElementById: get, createElement: element, createDocumentFragment: () => element('fragment'),
    hidden: false, body: element('body'), querySelectorAll: () => [], addEventListener() {}
  };
  const taskId = '00000000-0000-4000-8000-000000000001';
  const task = {
    task_id: taskId, title: 'DOT-ONE', status: 'running', version: 1,
    attempt_id: '00000000-0000-4000-8000-000000000002',
    worker: { agent_id: 'user:dot', session_id: 'browser:dot' }, assigned_agent_id: 'user:dot',
    description: 'Original text', acceptance: 'Original criterion', project: 'P1'
  };
  let mode = 'ok';
  let refresh;
  const fetch = async requestPath => {
    const list = requestPath.startsWith('/coord/tasks?');
    const history = requestPath.startsWith(`/coord/tasks/${taskId}/history`);
    const status = !list && !history && mode !== 'ok' ? (mode === 'gone' ? 404 : 500) : 200;
    return {
      ok: status === 200, status,
      json: async () => status !== 200 ? { detail: 'unavailable' } : list
        ? { tasks: mode === 'ok' ? [{ ...task }] : [] }
        : history ? { events: [{ version: 1, action: 'claim', status: 'running', worker: task.worker }], next_cursor: null }
          : { ...task }
    };
  };
  const context = {
    document, window: { addEventListener() {} }, crypto: require('node:crypto'),
    sessionStorage: { getItem: () => 'browser:dot' }, fetch, URL, URLSearchParams, AbortController,
    Option: class { constructor(key, value) { this.value = value; } },
    setTimeout, clearTimeout, setInterval: callback => { refresh = callback; }
  };
  const instrumented = script.replace(/\}\)\(\);\s*$/, 'globalThis.__state = state;})();');
  vm.runInNewContext(instrumented, context);
  await next();
  get('historySection').open = true;
  get('historySection').handlers.toggle();
  await next();
  get('openSubmit').handlers.click();
  context.__state.reviewBase = { task_id: taskId, version: 1, status: 'review' };
  get('reviewDialog').showModal();
  assert.equal(get('detailContent').hidden, false);
  assert.equal(get('historyList').children.length, 1);
  assert.equal(get('submitDialog').open, true);

  mode = 'error';
  refresh();
  await next();
  assert.equal(context.__state.selected.task_id, taskId);
  assert.equal(get('detailContent').hidden, false);

  mode = 'gone';
  refresh();
  await next();
  assert.equal(context.__state.selected, null);
  assert.equal(context.__state.executionBase, null);
  assert.equal(context.__state.reviewBase, null);
  assert.equal(context.__state.historyEvents.length, 0);
  assert.equal(get('detailContent').hidden, true);
  assert.equal(get('historySection').open, false);
  assert.equal(get('historyList').children.length, 0);
  assert.equal(get('submitDialog').open, false);
  assert.equal(get('reviewDialog').open, false);

  await get('refreshButton').handlers.click();
  assert.equal(context.__state.selected, null);
  assert.equal(get('detailContent').hidden, true);
  console.log('Transient errors preserve selection; confirmed 404 clears card, history and action forms on automatic and manual refresh.');
}

run().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
