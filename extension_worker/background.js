/* MV3: 메모리 상태에 의존하지 않는다. 작업/미전송 결과는 storage.session에 저장한다. */
let serial = Promise.resolve();
const exclusive = fn => {
  const result = serial.then(fn, fn);
  serial = result.catch(() => {});
  return result;
};

async function settings() {
  let defaults = {};
  try {
    const response = await fetch(chrome.runtime.getURL("config.local.json"), {cache: "no-store"});
    if (response.ok) defaults = await response.json();
  } catch (_) { /* 로컬 사전 설정은 선택 사항이다. */ }
  const value = await chrome.storage.local.get({daemonUrl: defaults.daemonUrl || "http://127.0.0.1:8765", workerToken: defaults.workerToken || ""});
  const url = new URL(value.daemonUrl);
  if (url.protocol !== "http:" || url.hostname !== "127.0.0.1" || url.username || url.password) {
    throw new Error("데몬 URL은 http://127.0.0.1:<port> 형식이어야 합니다");
  }
  if (!value.workerToken) throw new Error("확장 옵션에 WORKER_TOKEN을 입력하세요");
  return {...value, daemonUrl: url.origin};
}

async function api(path, {body, leaseToken, busy = false} = {}) {
  const config = await settings();
  const response = await fetch(config.daemonUrl + path, {
    method: body === undefined ? "GET" : "POST",
    headers: {
      "X-Worker-Token": config.workerToken,
      "X-Worker-Protocol": "handoff-v1",
      ...(leaseToken ? {"X-Lease-Token": leaseToken} : {}),
      ...(busy ? {"X-Worker-Busy": "1"} : {}),
      ...(body === undefined ? {} : {"Content-Type": "application/json"})
    },
    ...(body === undefined ? {} : {body: JSON.stringify(body)}),
    signal: AbortSignal.timeout(body === undefined ? 10000 : 30000),
    redirect: "error",
    cache: "no-store"
  });
  const build = response.headers?.get?.("X-Worker-Build");
  if (build) await checkBuild(build);
  if (response.status === 410) return {gone: true};
  if (!response.ok) throw new Error(`데몬 HTTP ${response.status}: ${(await response.text()).slice(0, 300)}`);
  return response.status === 204 ? null : response.json();
}

// 디스크의 확장 코드가 바뀌면(데몬이 해시로 알려줌) 진행 중인 작업이 없을 때 스스로 다시 로드한다.
// 사람이 chrome://extensions에서 새로고침 버튼을 누를 필요가 없다.
async function checkBuild(build) {
  const {loadedBuild} = await chrome.storage.session.get("loadedBuild");
  if (!loadedBuild) {
    await chrome.storage.session.set({loadedBuild: build});
    return;
  }
  if (loadedBuild === build || await current()) return;
  const {selfReloadAt = 0} = await chrome.storage.local.get("selfReloadAt");
  if (Date.now() - selfReloadAt < 60000) return; // 파일 저장 중 연속 재로드 방지
  await chrome.storage.local.set({selfReloadAt: Date.now()});
  const {retainedTabId} = await chrome.storage.session.get("retainedTabId");
  if (retainedTabId) {
    try {
      const tab = await chrome.tabs.get(retainedTabId);
      await chrome.storage.local.set({workerReload: {state: null, tabId: tab.id, windowId: tab.windowId, url: tab.url, createdAt: Date.now()}});
    } catch (_) {}
  }
  chrome.runtime.reload();
}

async function current() {
  return (await chrome.storage.session.get("current")).current || null;
}

async function rememberError(error) {
  console.warn("ytsum:", error);
  await chrome.storage.local.set({lastError: String(error), lastErrorAt: Date.now()});
  await chrome.action.setBadgeText({text: "!"});
  await chrome.action.setBadgeBackgroundColor({color: "#b42318"});
}

async function cleanup(state, {keepTab = false} = {}) {
  // 먼저 저장 상태를 지워 onRemoved가 의도된 탭 닫기를 오류로 재보고하지 않게 한다.
  await chrome.storage.session.remove("current");
  if (!keepTab && state.tabId) {
    await chrome.tabs.remove(state.tabId).catch(() => {});
  }
  await chrome.action.setBadgeText({text: ""});
}

async function report(state) {
  const result = await api(`/api/jobs/${state.job.job_id}/result`, {
    body: state.pendingResult, leaseToken: state.job.lease_token
  });
  const handedOff = !result?.gone && state.pendingResult.status === "handed_off";
  if (handedOff && state.tabId) {
    await chrome.storage.session.set({retainedTabId: state.tabId});
  }
  const keepTab = handedOff || (!result?.gone && ["login_required", "challenge"].includes(state.pendingResult.status));
  await cleanup(state, {keepTab});
}

async function finish(state, payload) {
  state.pendingResult = payload;
  await chrome.storage.session.set({current: state});
  await report(state); // 실패하면 다음 30초 알람에서 재전송한다.
}

async function poll() {
  await ensureAlarm();
  const state = await current();
  if (state) {
    await api("/api/jobs/next", {busy: true}); // 작업 중에도 생존 시각을 갱신한다.
    if (state.pendingResult) return report(state);
    let tab;
    try {
      tab = state.tabId ? await chrome.tabs.get(state.tabId) : null;
    } catch (_) {
      tab = null;
    }
    if (!tab) return finish(state, {status: "error", detail: "작업 탭이 닫혔습니다"});
    if (Date.now() - state.startedAt > state.job.timeout_seconds * 1000 + 60000) {
      return finish(state, {status: "timeout", detail: "background: 작업 시간 초과"});
    }
    const tabUrl = new URL(tab.url || tab.pendingUrl || "about:blank");
    const expectedHost = state.job.site === "chatgpt" ? "chatgpt.com" : "claude.ai";
    if (tabUrl.hostname !== expectedHost && Date.now() - state.startedAt > 90000) {
      return finish(state, {status: "login_required", detail: "로그인 페이지로 이동했거나 작업 사이트를 열 수 없습니다"});
    }
    await chrome.tabs.sendMessage(state.tabId, {action: "worker:wake"}).catch(() => {});
    return;
  }
  const job = await api("/api/jobs/next");
  await chrome.storage.local.set({lastPollAt: Date.now()});
  if (!job) {
    await chrome.action.setBadgeText({text: ""});
    await collectOnce();
    return;
  }
  // 전달된 탭은 결과를 기다리지 않는다. 다음 작업이 배정되면 그 탭만 닫는다.
  const retained = (await chrome.storage.session.get("retainedTabId")).retainedTabId;
  if (retained) {
    await chrome.storage.session.remove("retainedTabId");
    await chrome.tabs.remove(retained).catch(() => {});
  }
  const url = new URL(job.start_url);
  if (url.protocol !== "https:" || url.hostname !== (job.site === "chatgpt" ? "chatgpt.com" : "claude.ai")) {
    // 데몬 응답으로 임의 주소를 열지 않는다.
    await api(`/api/jobs/${job.job_id}/result`, {leaseToken: job.lease_token,
      body: {status: "error", detail: "허용되지 않은 start_url"}});
    return;
  }
  const created = {job, tabId: null, startedAt: Date.now(), phase: "new"};
  await chrome.storage.session.set({current: created});
  try {
    let windowId = (await chrome.storage.session.get("workerWindowId")).workerWindowId;
    if (windowId) {
      try {
        await chrome.windows.update(windowId, {focused: true});
      } catch (_) { windowId = null; }
    }
    let tab;
    if (windowId) {
      tab = await chrome.tabs.create({windowId, url: "about:blank", active: true});
    } else {
      const win = await chrome.windows.create({url: "about:blank", focused: true, type: "normal"});
      windowId = win.id;
      tab = win.tabs[0];
      await chrome.storage.session.set({workerWindowId: windowId});
    }
    created.tabId = tab.id;
    await chrome.storage.session.set({current: created});
    await chrome.tabs.update(tab.id, {url: job.start_url, active: true});
    await chrome.action.setBadgeText({text: "▶"});
  } catch (error) {
    await finish(created, {status: "error", detail: `탭 열기 실패: ${error}`});
  }
}

// ---- 요약 회수: 전달할 작업이 없을 때만 한 건씩, 사이트 탭 안에서 대화를 읽어 데몬에 보낸다. ----
const SITE_HOSTS = {chatgpt: "chatgpt.com", claude: "claude.ai"};
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

async function waitLoaded(tabId, ms = 45000) {
  for (let waited = 0; waited < ms; waited += 500) {
    const tab = await chrome.tabs.get(tabId);
    if (tab.status === "complete") return tab;
    await sleep(500);
  }
  throw new Error("탭 로딩 시간 초과");
}

async function askTab(tabId, message, ms = 30000) {
  let lastError;
  for (let waited = 0; waited < ms; waited += 1000) {
    try {
      const value = await chrome.tabs.sendMessage(tabId, message);
      if (value) return value;
    } catch (error) { lastError = error; } // 콘텐츠 스크립트가 아직 준비되지 않음
    await sleep(1000);
  }
  throw new Error(`탭 응답 없음: ${lastError || "빈 응답"}`);
}

async function collectIn(task, mode) {
  const host = SITE_HOSTS[task.site];
  const message = {action: "worker:collect", mode, site: task.site, conversationId: task.conversation_id};
  if (mode === "api") {
    // 같은 사이트 탭이 이미 열려 있으면 그 탭에서 읽는다 (화면은 건드리지 않는다).
    // 확장을 다시 로드한 뒤의 옛 탭은 응답하지 않으므로 잠깐만 기다리고 새 탭으로 넘어간다.
    const open = (await chrome.tabs.query({url: `https://${host}/*`})).find(tab => tab.status === "complete");
    if (open) {
      try { return await askTab(open.id, message, 5000); } catch (_) { /* 새 탭에서 다시 */ }
    }
  }
  let tabId = null, created = false;
  try {
    {
      const {workerWindowId} = await chrome.storage.session.get("workerWindowId");
      const url = mode === "api" ? `https://${host}/` : task.conversation_url;
      const options = {url, active: false};
      let tab;
      try { tab = await chrome.tabs.create(workerWindowId ? {...options, windowId: workerWindowId} : options); }
      catch (_) { tab = await chrome.tabs.create(options); }
      tabId = tab.id;
      created = true;
    }
    await waitLoaded(tabId);
    return await askTab(tabId, message);
  } catch (error) {
    return {status: "error", source: mode, detail: String(error.message || error)};
  } finally {
    if (created && tabId) await chrome.tabs.remove(tabId).catch(() => {});
  }
}

// 대화 화면을 열어 위젯을 하나씩 PNG로 찍는다. 화면 크기를 고정해 매번 같은 모양으로 찍힌다.
const CAPTURE_WIDTH = 1600, CAPTURE_HEIGHT = 1400;
async function captureWidgets(task) {
  const {workerWindowId} = await chrome.storage.session.get("workerWindowId");
  const options = {url: task.conversation_url, active: true};
  let tab;
  try { tab = await chrome.tabs.create(workerWindowId ? {...options, windowId: workerWindowId} : options); }
  catch (_) { tab = await chrome.tabs.create(options); }
  const target = {tabId: tab.id};
  const send = (method, params = {}) => chrome.debugger.sendCommand(target, method, params);
  let attached = false;
  try {
    await waitLoaded(tab.id);
    await chrome.debugger.attach(target, "1.3");
    attached = true;
    const metrics = height => send("Emulation.setDeviceMetricsOverride", {width: CAPTURE_WIDTH, height, deviceScaleFactor: 2, mobile: false});
    await metrics(CAPTURE_HEIGHT);
    // AFFiNE과 md 미리보기는 밝은 화면이므로 밝은 테마로 찍는다.
    await send("Emulation.setEmulatedMedia", {features: [{name: "prefers-color-scheme", value: "light"}]}).catch(() => {});
    let list;
    // 긴 대화는 그려지는 데 오래 걸린다. 답변이 보이고 위젯 수가 두 번 연속 같을 때까지 최대 90초 기다린다.
    let previous = -1;
    for (let i = 0; i < 45; i++) {
      list = await askTab(tab.id, {action: "worker:widgets", phase: "list", site: task.site});
      // 위젯이 있는 답변만 캡처하러 오므로 0개는 아직 덜 그려진 상태다.
      if (list?.count && list.count === previous) break;
      previous = list?.count || -1;
      await sleep(2000);
    }
    const images = [];
    let height = CAPTURE_HEIGHT;
    for (let index = 0; index < (list?.count || 0); index++) {
      let shown = await askTab(tab.id, {action: "worker:widgets", phase: "show", index, site: task.site});
      if (shown.status !== "ok") { images.push({index, error: shown.detail}); continue; }
      if (shown.rect.height + 40 > height) { // 긴 위젯은 화면을 늘려 한 장에 담는다
        height = Math.ceil(shown.rect.height + 200);
        await metrics(height);
        shown = await askTab(tab.id, {action: "worker:widgets", phase: "show", index, site: task.site});
      }
      const {x, y, width, height: h} = shown.rect;
      if (width < 2 || h < 2) { images.push({index, error: "화면에 그려지지 않음"}); continue; }
      const shot = await send("Page.captureScreenshot", {format: "png", fromSurface: true,
        clip: {x: Math.max(0, x), y: Math.max(0, y), width, height: h, scale: 1}});
      images.push({index, png: shot.data, width: Math.round(width), height: Math.round(h)});
    }
    return {images, debug: list};
  } finally {
    if (attached) await chrome.debugger.detach(target).catch(() => {});
    await chrome.tabs.remove(tab.id).catch(() => {});
  }
}

async function collectOnce() {
  let task;
  try { task = await api("/api/collect/next"); } catch (_) { return; } // 회수를 모르는 데몬이면 건너뛴다
  if (!task || task.gone) return;
  const host = SITE_HOSTS[task.site];
  let url;
  try { url = new URL(task.conversation_url); } catch (_) { url = null; }
  let payload;
  if (!host || !url || url.protocol !== "https:" || url.hostname !== host || !/^[0-9A-Za-z-]+$/.test(task.conversation_id || "")) {
    payload = {status: "not_found", detail: "허용되지 않은 대화 주소"};
  } else {
    payload = await collectIn(task, "api");
    // 대화 JSON을 못 읽으면(사이트 변경 등) 대화 화면에서 마지막 답변을 읽는다.
    if (payload.status === "error") {
      const dom = await collectIn(task, "dom");
      payload = dom.status === "error" ? {...payload, detail: `api: ${payload.detail} / dom: ${dom.detail}`} : dom;
    }
  }
  // 답변에 위젯(시각 요소)이 있으면 화면에서 찍어 함께 보낸다. 실패해도 본문 회수는 그대로 한다.
  if (task.capture && payload.status === "ok" && payload.complete && /^<[A-Za-z]/m.test(payload.markdown || "")) {
    try {
      const captured = await captureWidgets(task);
      payload = {...payload, widgets: captured.images, widgets_debug: captured.debug};
    } catch (error) {
      payload = {...payload, widgets_error: String(error.message || error)};
    }
  }
  await api(`/api/collect/${task.collect_id}/result`, {body: payload, leaseToken: task.lease_token});
}

async function handle(message, sender) {
  if (message.action === "worker:version") return {protocol: "handoff-v1", version: "0.2.0"};
  if (message.action === "worker:test" && !sender.tab) {
    const health = await api("/api/health");
    return {ok: true, health};
  }
  const state = await current();
  if (!state || !sender.tab || sender.tab.id !== state.tabId) return {job: null};
  const host = state.job.site === "chatgpt" ? "chatgpt.com" : "claude.ai";
  if (new URL(sender.url).hostname !== host) return {job: null};
  if (message.action === "worker:claim") {
    if (state.pendingResult) return {job: null};
    const resume = state.phase !== "new";
    state.phase = "claimed";
    await chrome.storage.session.set({current: state});
    return {job: state.job, resume, startedAt: state.startedAt};
  }
  if (message.jobId !== state.job.job_id || message.leaseToken !== state.job.lease_token) return {gone: true};
  if (message.action === "worker:heartbeat") {
    if (state.pendingResult) return {gone: true};
    const result = await api(`/api/jobs/${state.job.job_id}/heartbeat`, {
      leaseToken: state.job.lease_token, body: {stage: message.stage, chars: message.chars || 0}
    });
    if (result?.gone) await cleanup(state);
    else if (result?.handed_off) {
      await chrome.storage.session.set({retainedTabId: state.tabId});
      await cleanup(state, {keepTab: true});
    }
    return result;
  }
  if (message.action === "worker:result") {
    await finish(state, message.result);
    return {ok: true};
  }
  return {error: "unknown action"};
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  exclusive(() => handle(message, sender)).then(sendResponse, async error => {
    await rememberError(error);
    sendResponse({error: String(error)});
  });
  return true;
});

chrome.tabs.onRemoved.addListener(tabId => {
  exclusive(async () => {
    const retained = (await chrome.storage.session.get("retainedTabId")).retainedTabId;
    if (retained === tabId) await chrome.storage.session.remove("retainedTabId");
    const state = await current();
    if (state?.tabId === tabId && !state.pendingResult) {
      await finish(state, {status: "error", detail: "사용자가 작업 탭을 닫았습니다"});
    }
  }).catch(rememberError);
});

async function ensureAlarm() {
  if (!await chrome.alarms.get("worker-poll")) {
    await chrome.alarms.create("worker-poll", {periodInMinutes: 0.5});
  }
}
chrome.alarms.onAlarm.addListener(alarm => {
  if (alarm.name === "worker-poll") exclusive(poll).catch(rememberError);
});
chrome.runtime.onInstalled.addListener(details => {
  exclusive(async () => {
    const {workerReload: reload} = await chrome.storage.local.get("workerReload");
    await chrome.storage.local.remove("workerReload");
    if (details.reason === "update" && reload && Date.now() - reload.createdAt < 120000) {
      try {
        const tab = await chrome.tabs.get(reload.tabId);
        if (tab.windowId === reload.windowId && tab.url === reload.url) {
          await chrome.storage.session.set({workerWindowId: tab.windowId});
          if (reload.state) {
            const state = reload.state;
            if (state.pendingResult?.status === "ok") {
              state.pendingResult = {status: "handed_off", conversation_url: state.pendingResult.conversation_url};
            }
            await chrome.storage.session.set({current: state});
            if (!state.pendingResult) {
              const lease = await api(`/api/jobs/${state.job.job_id}/heartbeat`, {
                leaseToken: state.job.lease_token, body: {stage: "sent", chars: 0}
              });
              if (lease?.gone || lease?.handed_off) {
                await chrome.storage.session.set({retainedTabId: tab.id});
                await cleanup(state, {keepTab: true});
              } else {
                await chrome.tabs.reload(tab.id);
              }
            }
          } else {
            await chrome.storage.session.set({retainedTabId: tab.id});
          }
        }
      } catch (error) { await rememberError(error); }
    }
    const {handoffMigration: saved} = await chrome.storage.local.get("handoffMigration");
    await chrome.storage.local.remove("handoffMigration");
    if (details.reason === "update" && saved && Date.now() - saved.createdAt < 120000) {
      try {
        const tab = await chrome.tabs.get(saved.tabId);
        if (tab.windowId === saved.windowId && tab.url === saved.url) {
          await chrome.storage.session.set({retainedTabId: tab.id, workerWindowId: tab.windowId});
        }
      } catch (_) {}
    }
    await poll();
  }).catch(rememberError);
});
chrome.runtime.onStartup.addListener(() => {
  exclusive(async () => {
    await chrome.storage.local.remove("handoffMigration");
    await chrome.storage.local.remove("workerReload");
    await poll();
  }).catch(rememberError);
});
chrome.action.onClicked.addListener(() => chrome.runtime.openOptionsPage());
// MV3 worker 재기동 시 알람이 유실된 경우에도 복구한다.
ensureAlarm().catch(rememberError);
