/* node --test: Chrome API/fetch 모형. 브라우저나 외부 계정에 접속하지 않는다. */
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const source = fs.readFileSync(path.join(__dirname, "../extension_worker/background.js"), "utf8");

function event() {
  const listeners = [];
  return {addListener: fn => listeners.push(fn), emit: (...args) => listeners.forEach(fn => fn(...args)), listeners};
}

function storage(initial = {}) {
  const data = structuredClone(initial);
  return {data,
    async get(keys) {
      if (typeof keys === "string") return {[keys]: structuredClone(data[keys])};
      if (Array.isArray(keys)) return Object.fromEntries(keys.map(key => [key, structuredClone(data[key])]));
      return structuredClone({...keys, ...Object.fromEntries(Object.keys(keys).filter(key => key in data).map(key => [key, data[key]]))});
    },
    async set(values) { Object.assign(data, structuredClone(values)); },
    async remove(key) { delete data[key]; }
  };
}

function harness(localConfig = null) {
  let nextId = 100;
  const tabs = new Map();
  const calls = [];
  const job = {job_id: "abc12345", site: "chatgpt", start_url: "https://chatgpt.com/", prompt: "<safe> & text",
    lease_token: "lease-1", lease_seconds: 1200, timeout_seconds: 900};
  const chrome = {
    storage: {local: storage(localConfig ? {} : {workerToken: "secret"}), session: storage()},
    runtime: {onMessage: event(), onInstalled: event(), onStartup: event(), openOptionsPage: async () => {}, getURL: name => `chrome-extension://test/${name}`,
      reloads: 0, reload() { this.reloads++; }},
    alarms: {onAlarm: event(), get: async () => ({name: "worker-poll"}), create: async () => {}},
    action: {onClicked: event(), setBadgeText: async () => {}, setBadgeBackgroundColor: async () => {}},
    windows: {
      async create() {
        const tab = {id: nextId++, windowId: 1, url: "about:blank"}; tabs.set(tab.id, tab);
        return {id: 1, tabs: [tab]};
      },
      update: async () => ({id: 1})
    },
    tabs: {
      onRemoved: event(),
      async create(options) { const tab = {id: nextId++, ...options}; tabs.set(tab.id, tab); return tab; },
      async update(id, options) { Object.assign(tabs.get(id), options); return tabs.get(id); },
      async reload(id) { tabs.get(id).reloaded = true; },
      async get(id) { if (!tabs.has(id)) throw new Error("no tab"); return tabs.get(id); },
      async remove(id) { tabs.delete(id); chrome.tabs.onRemoved.emit(id); },
      sendMessage: async () => ({})
    }
  };
  let queued = true, nextJob = job, failResult = false, goneHeartbeat = false, build = null;
  const fetch = async (url, options) => {
    if (new URL(url).protocol === "chrome-extension:") {
      return {ok: Boolean(localConfig), json: async () => structuredClone(localConfig)};
    }
    const pathname = new URL(url).pathname;
    calls.push({pathname, options});
    let status = 200, result = {ok: true, paused: false, queue_len: 0};
    if (pathname.endsWith("/next")) {
      if (!queued || options.headers["X-Worker-Busy"]) status = 204;
      else { queued = false; result = nextJob; }
    }
    if (pathname.endsWith("/result") && failResult) throw new Error("daemon offline");
    if (pathname.endsWith("/heartbeat") && goneHeartbeat) status = 410;
    return {status, ok: status >= 200 && status < 300, json: async () => structuredClone(result), text: async () => "error",
      headers: {get: name => (name === "X-Worker-Build" ? build : null)}};
  };
  function boot() {
    chrome.runtime.onMessage.listeners.length = 0;
    chrome.runtime.onInstalled.listeners.length = 0;
    chrome.runtime.onStartup.listeners.length = 0;
    chrome.action.onClicked.listeners.length = 0;
    chrome.alarms.onAlarm.listeners.length = 0;
    chrome.tabs.onRemoved.listeners.length = 0;
    const context = vm.createContext({chrome, fetch, URL, AbortSignal, console: {warn() {}}, Date, Promise});
    vm.runInContext(source, context);
  }
  const flush = async () => { for (let i = 0; i < 12; i++) await new Promise(resolve => setImmediate(resolve)); };
  const poll = async () => { chrome.alarms.onAlarm.emit({name: "worker-poll"}); await flush(); };
  const message = (value, sender = {}) => new Promise(resolve => chrome.runtime.onMessage.listeners[0](value, sender, resolve));
  const sender = () => ({tab: {id: chrome.storage.session.data.current.tabId}, url: "https://chatgpt.com/"});
  boot();
  return {chrome, tabs, calls, job, boot, flush, poll, message, sender,
    queueNext() { queued = true; nextJob = {...job, job_id: "next-job", lease_token: "next-lease"}; },
    failResult: value => { failResult = value; }, goneHeartbeat: () => { goneHeartbeat = true; },
    setBuild: value => { build = value; }, stopQueue: () => { queued = false; }};
}

test("only the assigned tab can claim, and service-worker restart preserves ownership", async () => {
  const h = harness();
  await h.poll();
  assert.equal(h.tabs.size, 1);
  const refused = await h.message({action: "worker:claim"}, {tab: {id: 999}, url: "https://chatgpt.com/"});
  assert.equal(refused.job, null);
  const claimed = await h.message({action: "worker:claim"}, h.sender());
  assert.equal(claimed.job.job_id, h.job.job_id);
  assert.equal(claimed.resume, false);
  h.boot();
  const resumed = await h.message({action: "worker:claim"}, h.sender());
  assert.equal(resumed.resume, true);
  await h.poll();
  assert.equal(h.tabs.size, 1);
  assert.equal(h.calls.filter(call => call.pathname.endsWith("/next") && !call.options.headers["X-Worker-Busy"]).length, 1);
});

test("changed extension code on disk reloads the extension only when idle", async () => {
  const h = harness();
  h.stopQueue();
  h.setBuild("build-a");
  await h.poll();
  assert.equal(h.chrome.storage.session.data.loadedBuild, "build-a");
  await h.poll();
  assert.equal(h.chrome.runtime.reloads, 0);
  // 작업 중에는 다시 로드하지 않는다
  h.queueNext();
  h.setBuild("build-a");
  await h.poll();
  assert.ok(h.chrome.storage.session.data.current);
  h.setBuild("build-b");
  await h.poll();
  assert.equal(h.chrome.runtime.reloads, 0);
  await h.chrome.storage.session.remove("current");
  await h.poll();
  assert.equal(h.chrome.runtime.reloads, 1);
  // 연속 재로드 방지
  await h.poll();
  assert.equal(h.chrome.runtime.reloads, 1);
});

test("heartbeat includes lease token and canceled assignment closes its tab", async () => {
  const h = harness();
  await h.poll();
  h.goneHeartbeat();
  const response = await h.message({action: "worker:heartbeat", jobId: h.job.job_id, leaseToken: h.job.lease_token,
    stage: "generating", chars: 10}, h.sender());
  assert.equal(response.gone, true);
  assert.equal(h.tabs.size, 0);
  assert.equal(h.chrome.storage.session.data.current, undefined);
  const call = h.calls.find(call => call.pathname.endsWith("/heartbeat"));
  assert.equal(call.options.headers["X-Worker-Token"], "secret");
  assert.equal(call.options.headers["X-Lease-Token"], "lease-1");
  assert.equal(call.options.headers["X-Worker-Protocol"], "handoff-v1");
});

test("pending result survives service-worker restart and retries after daemon recovers", async () => {
  const h = harness();
  await h.poll();
  h.failResult(true);
  const response = await h.message({action: "worker:result", jobId: h.job.job_id, leaseToken: h.job.lease_token,
    result: {status: "handed_off", conversation_url: "https://chatgpt.com/c/test"}}, h.sender());
  assert.match(response.error, /daemon offline/);
  assert.equal(h.chrome.storage.session.data.current.pendingResult.status, "handed_off");
  h.boot();
  h.failResult(false);
  await h.poll();
  assert.equal(h.chrome.storage.session.data.current, undefined);
  assert.equal(h.tabs.size, 1);
  assert.ok(h.chrome.storage.session.data.retainedTabId);
  assert.equal(h.calls.filter(call => call.pathname.endsWith("/result")).length, 2);
});

test("handoff keeps only its own tab until the next job, without waiting for AI completion", async () => {
  const h = harness();
  await h.poll();
  const oldTab = h.sender().tab.id;
  h.tabs.set(999, {id: 999, url: "https://chatgpt.com/c/personal"});
  await h.message({action: "worker:result", jobId: h.job.job_id, leaseToken: h.job.lease_token,
    result: {status: "handed_off", conversation_url: "https://chatgpt.com/c/test"}}, h.sender());
  assert.equal(h.chrome.storage.session.data.current, undefined);
  assert.ok(h.tabs.has(oldTab));
  await h.poll();
  assert.ok(h.tabs.has(oldTab));
  h.boot();
  h.queueNext();
  await h.poll();
  assert.ok(!h.tabs.has(oldTab));
  assert.ok(h.tabs.has(999));
  assert.equal(h.chrome.storage.session.data.current.job.job_id, "next-job");
  assert.equal(h.calls.filter(call => call.pathname.endsWith("/result")).length, 1);
});

test("manually closing a handed-off tab never reports an error or retries the request", async () => {
  const h = harness();
  await h.poll();
  const tabId = h.sender().tab.id;
  await h.message({action: "worker:result", jobId: h.job.job_id, leaseToken: h.job.lease_token,
    result: {status: "handed_off"}}, h.sender());
  await h.chrome.tabs.remove(tabId);
  await h.flush();
  assert.equal(h.chrome.storage.session.data.retainedTabId, undefined);
  assert.equal(h.calls.filter(call => call.pathname.endsWith("/result")).length, 1);
});

test("extension update adopts only the previous worker tab and closes it for the next request", async () => {
  const h = harness();
  await h.poll();
  const tabId = h.sender().tab.id;
  const oldTab = h.tabs.get(tabId);
  h.chrome.storage.local.data.handoffMigration = {tabId, windowId: oldTab.windowId, url: oldTab.url, createdAt: Date.now()};
  delete h.chrome.storage.session.data.current; // reload clears storage.session
  h.boot();
  h.chrome.runtime.onInstalled.emit({reason: "update"});
  await h.flush();
  assert.equal(h.chrome.storage.session.data.retainedTabId, tabId);
  assert.equal(h.chrome.storage.local.data.handoffMigration, undefined);
  h.queueNext();
  await h.poll();
  assert.ok(!h.tabs.has(tabId));
});

test("explicit reload restores the leased job and refreshes its tab without resending a prompt", async () => {
  const h = harness();
  await h.poll();
  await h.message({action: "worker:claim"}, h.sender());
  const state = structuredClone(h.chrome.storage.session.data.current);
  const tab = h.tabs.get(state.tabId);
  h.chrome.storage.local.data.workerReload = {state, tabId: tab.id, windowId: tab.windowId, url: tab.url, createdAt: Date.now()};
  delete h.chrome.storage.session.data.current;
  h.boot();
  h.chrome.runtime.onInstalled.emit({reason: "update"});
  await h.flush();
  assert.equal(h.chrome.storage.session.data.current.job.job_id, h.job.job_id);
  assert.equal(h.tabs.get(tab.id).reloaded, true);
  assert.equal((await h.message({action: "worker:claim"}, h.sender())).resume, true);
  assert.equal(h.calls.filter(call => call.pathname.endsWith("/next") && !call.options.headers["X-Worker-Busy"]).length, 1);
});

test("browser restart discards persisted tab IDs instead of adopting or closing another tab", async () => {
  const h = harness();
  await h.poll();
  const state = structuredClone(h.chrome.storage.session.data.current);
  const tab = h.tabs.get(state.tabId);
  h.chrome.storage.local.data.workerReload = {state, tabId: tab.id, windowId: tab.windowId, url: tab.url, createdAt: Date.now()};
  delete h.chrome.storage.session.data.current;
  h.boot();
  h.chrome.runtime.onStartup.emit();
  await h.flush();
  assert.equal(h.chrome.storage.local.data.workerReload, undefined);
  assert.equal(h.chrome.storage.session.data.current, undefined);
  assert.equal(h.chrome.storage.session.data.retainedTabId, undefined);
  assert.ok(h.tabs.has(tab.id));
});

test("login/challenge tabs remain available for manual recovery", async () => {
  const h = harness();
  await h.poll();
  await h.message({action: "worker:result", jobId: h.job.job_id, leaseToken: h.job.lease_token,
    result: {status: "challenge", detail: "확인 필요"}}, h.sender());
  assert.equal(h.chrome.storage.session.data.current, undefined);
  assert.equal(h.tabs.size, 1);
});

test("closing the work tab reports one error", async () => {
  const h = harness();
  await h.poll();
  await h.chrome.tabs.remove(h.sender().tab.id);
  await h.flush();
  const reports = h.calls.filter(call => call.pathname.endsWith("/result"));
  assert.equal(reports.length, 1);
  assert.equal(JSON.parse(reports[0].options.body).status, "error");
  assert.equal(h.chrome.storage.session.data.current, undefined);
});

test("generated local configuration connects without manually copying the token", async () => {
  const h = harness({daemonUrl: "http://127.0.0.1:9876", workerToken: "local-config-token"});
  await h.poll();
  assert.equal(h.tabs.size, 1);
  assert.equal(h.calls.find(call => call.pathname.endsWith("/next")).options.headers["X-Worker-Token"], "local-config-token");
});

function contentHarness({claim = true, disabledSend = false, stopVisible = true, responseVisible = true, acceptedUser = false, koreanSend = false, koreanStop = false, conversationMoves = false} = {}) {
  let now = 100000, sent = false, fallbackChecks = 0;
  const reports = [], inserted = [];
  const prompt = "안녕 <script>bad()</script> & 내용\n다음 줄";
  const location = {pathname: conversationMoves ? "/" : "/c/test", href: "https://chatgpt.com/c/test"};
  const visible = {getClientRects: () => [{}], getAttribute: () => null};
  const clone = {querySelectorAll: () => [], innerText: "", textContent: ""};
  const form = {cloneNode: () => clone};
  const editor = {
    ...visible, tagName: "DIV", innerText: "", focus() {}, closest: () => form,
    dispatchEvent() {},
    replaceChildren(...children) {
      inserted.push(...children);
      this.innerText = children.map(child => child.textContent || "").join("\n");
    },
    set innerHTML(_) { throw new Error("unsafe innerHTML assignment"); }
  };
  const send = {...visible, disabled: disabledSend, click() {
    sent = true;
    if (acceptedUser || conversationMoves) editor.innerText = "\n";
    if (conversationMoves) { location.pathname = "/c/new"; location.href = "https://chatgpt.com/c/new"; }
  }};
  const answer = {...visible, innerText: "요약 결과", get innerHTML() { throw new Error("must not collect the answer HTML"); }, querySelector() { return this; }};
  const document = {
    title: "ChatGPT", body: clone,
    querySelector: () => null,
    querySelectorAll(selector) {
      if (!claim) throw new Error("a regular tab must not inspect or modify the document");
      if (selector === "#prompt-textarea") return [editor];
      if (selector === 'button[type="submit"][aria-label="보내기"]' && koreanSend) return [send];
      if (selector === 'button[data-testid="send-button"]' && !koreanSend) return [send];
      if (selector === 'button[data-testid="stop-button"]' && sent && stopVisible && !koreanStop) return [visible];
      if (selector === 'button[aria-label="중지"]' && sent && stopVisible && koreanStop) return [visible];
      if (selector === '[data-message-author-role="assistant"]' && sent && responseVisible) return [answer];
      if (selector === '[data-message-author-role="user"]' && sent && acceptedUser) return [visible];
      if (selector.includes('form button')) { fallbackChecks++; return [{...visible, click() { throw new Error("wrong button"); }}]; }
      return [];
    },
    createRange: () => ({selectNodeContents() {}}),
    execCommand() { throw new Error("execCommand unavailable"); },
    createElement: () => ({textContent: "", append() {}})
  };
  const job = {job_id: "job1", site: "chatgpt", prompt, lease_token: "lease", timeout_seconds: 900};
  const messages = [];
  const chrome = {runtime: {onMessage: event(), async sendMessage(message) {
    messages.push(message);
    if (message.action === "worker:claim") return {job: claim ? job : null, resume: false, startedAt: 100000};
    if (message.action === "worker:result") { reports.push(message.result); return {ok: true}; }
    return {lease_seconds: 1200};
  }}};
  class DomEvent { constructor(type, data) { this.type = type; Object.assign(this, data); } }
  const context = vm.createContext({chrome, document,
    window: {getSelection: () => ({removeAllRanges() {}, addRange() {}})},
    location,
    getComputedStyle: () => ({visibility: "visible"}),
    Date: {now: () => now},
    setTimeout(resolve, ms) { now += ms; queueMicrotask(resolve); },
    setInterval: () => 1, clearInterval() {},
    Event: DomEvent, InputEvent: DomEvent, ClipboardEvent: DomEvent, KeyboardEvent: DomEvent,
    DataTransfer: class {setData() {}}
  });
  for (const name of ["sites.js", "content_common.js", "content_chatgpt.js"]) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, "../extension_worker", name), "utf8"), context);
  }
  return {reports, messages, inserted, prompt, elapsed: () => now - 100000, fallbackChecks: () => fallbackChecks,
    flush: async () => { for (let i = 0; i < 10; i++) await new Promise(resolve => setImmediate(resolve)); }};
}

test("ordinary ChatGPT tabs do not inspect or modify the document", async () => {
  const h = contentHarness({claim: false});
  await h.flush();
  assert.equal(h.messages.length, 1);
  assert.equal(h.messages[0].action, "worker:claim");
  assert.equal(h.inserted.length, 0);
});

test("safe prompt insertion hands off immediately while AI is still generating", async () => {
  const h = contentHarness();
  await h.flush();
  assert.equal(h.inserted.map(node => node.textContent).join("\n"), h.prompt);
  assert.equal(h.reports.length, 1);
  assert.equal(h.reports[0].status, "handed_off");
  assert.equal(h.reports[0].conversation_url, "https://chatgpt.com/c/test");
  assert.equal(h.reports[0].text, undefined);
  assert.equal(h.reports[0].html, undefined);
  assert.ok(h.elapsed() < 5000);
});

test("a new user turn and cleared composer confirm handoff without stop-button selectors", async () => {
  const h = contentHarness({stopVisible: false, responseVisible: false, acceptedUser: true});
  await h.flush();
  assert.equal(h.reports[0].status, "handed_off");
  assert.ok(h.elapsed() < 5000);
});

test("the current Korean 보내기 submit button is clicked and acceptance confirmed", async () => {
  const h = contentHarness({koreanSend: true, stopVisible: false, responseVisible: false, acceptedUser: true});
  await h.flush();
  assert.equal(h.reports[0].status, "handed_off");
  assert.equal(h.fallbackChecks(), 0);
});

test("a new conversation and cleared draft confirm handoff without message-role selectors", async () => {
  const h = contentHarness({stopVisible: false, responseVisible: false, conversationMoves: true});
  await h.flush();
  assert.equal(h.reports[0].status, "handed_off");
  assert.equal(h.reports[0].conversation_url, "https://chatgpt.com/c/new");
});

test("the live Korean 중지 control confirms generation without legacy selectors", async () => {
  const h = contentHarness({koreanSend: true, koreanStop: true, responseVisible: false});
  await h.flush();
  assert.equal(h.reports[0].status, "handed_off");
});

test("clicking send without site acknowledgment is not reported as a handoff", async () => {
  const h = contentHarness({stopVisible: false, responseVisible: false});
  await h.flush();
  assert.equal(h.reports[0].status, "timeout");
});

test("a disabled send button never falls through to an unrelated form button", async () => {
  const h = contentHarness({disabledSend: true});
  await h.flush();
  assert.equal(h.reports[0].status, "input_rejected");
  assert.equal(h.fallbackChecks(), 0);
});
