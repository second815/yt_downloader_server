(async () => {
  const {current, retainedTabId} = await chrome.storage.session.get(["current", "retainedTabId"]);
  let tabId = current?.tabId || retainedTabId;
  let probe = null;
  const info = {has_current: Boolean(current), job_id: current?.job.job_id, phase: current?.phase,
    extension_version: chrome.runtime.getManifest().version};
  if (!tabId) {
    probe = await chrome.tabs.create({url: "https://chatgpt.com/?ytsum_diagnostics=1", active: true});
    tabId = probe.id;
    for (let i = 0; i < 40; i++) {
      const state = await chrome.tabs.get(tabId);
      if (state.status === "complete") break;
      await new Promise(resolve => setTimeout(resolve, 500));
    }
    await new Promise(resolve => setTimeout(resolve, 1500));
  }
  if (tabId) {
    const tab = await chrome.tabs.get(tabId);
    info.path = new URL(tab.url).pathname;
    info.tab_title = tab.title;
    try { info.content = await chrome.tabs.sendMessage(tabId, {action: "worker:diagnostics", setup: Boolean(probe)}); }
    catch (_) { info.content = {available: false}; }
  }
  const response = await fetch(chrome.runtime.getURL("config.local.json"));
  const defaults = response.ok ? await response.json() : {};
  const config = await chrome.storage.local.get({daemonUrl: defaults.daemonUrl || "http://127.0.0.1:8765", workerToken: defaults.workerToken || ""});
  const origin = new URL(config.daemonUrl);
  if (origin.protocol !== "http:" || origin.hostname !== "127.0.0.1" || origin.username || origin.password) throw new Error("데몬 URL 확인 필요");
  await fetch(origin.origin + "/api/worker/diagnostics", {method: "POST",
    headers: {"Content-Type": "application/json", "X-Worker-Token": config.workerToken},
    body: JSON.stringify(info), signal: AbortSignal.timeout(5000), redirect: "error"});
  if (probe) await chrome.tabs.remove(probe.id);
  document.getElementById("status").textContent = JSON.stringify(info, null, 2);
})().catch(error => { document.getElementById("status").textContent = error.message; });
