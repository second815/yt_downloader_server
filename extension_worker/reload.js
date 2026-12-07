(async () => {
  const {current, retainedTabId} = await chrome.storage.session.get(["current", "retainedTabId"]);
  const tabId = current?.tabId || retainedTabId;
  if (tabId) {
    try {
      const tab = await chrome.tabs.get(tabId);
      if (["chatgpt.com", "claude.ai"].includes(new URL(tab.url).hostname)) {
        await chrome.storage.local.set({workerReload: {
          state: current || null, tabId, windowId: tab.windowId, url: tab.url, createdAt: Date.now()
        }});
      }
    } catch (_) {}
  }
  chrome.runtime.reload();
})().catch(error => { document.getElementById("status").textContent = error.message; });
