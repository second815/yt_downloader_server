/* 자체 확장 페이지에서 정상 runtime.reload()로 새 파일을 적용한다. */
(async () => {
  const status = document.getElementById("status");
  const running = await chrome.runtime.sendMessage({action: "worker:version"});
  if (running?.protocol === "handoff-v1" && chrome.runtime.getManifest().version === "0.2.0") {
    status.textContent = "요약 요청 전달 방식이 적용됐습니다. 이 탭은 닫아도 됩니다.";
    return;
  }
  const {current, retainedTabId} = await chrome.storage.session.get(["current", "retainedTabId"]);
  const tabId = current?.tabId || retainedTabId;
  if (tabId) {
    try {
      const tab = await chrome.tabs.get(tabId);
      const url = new URL(tab.url);
      if (["chatgpt.com", "claude.ai"].includes(url.hostname)) {
        await chrome.storage.local.set({handoffMigration: {
          tabId, windowId: tab.windowId, url: tab.url, createdAt: Date.now()
        }});
        // 서버에서 이미 전달 완료로 이관된 요청에는 대화 링크만 보완한다.
        if (current?.job && /\/(?:c|chat)\/[^/]+/.test(url.pathname)) {
          const response = await fetch(chrome.runtime.getURL("config.local.json"));
          const defaults = response.ok ? await response.json() : {};
          const config = await chrome.storage.local.get({daemonUrl: defaults.daemonUrl || "http://127.0.0.1:8765", workerToken: defaults.workerToken || ""});
          const origin = new URL(config.daemonUrl);
          if (origin.protocol === "http:" && origin.hostname === "127.0.0.1" && !origin.username && !origin.password) {
            await fetch(origin.origin + `/api/jobs/${current.job.job_id}/result`, {
              method: "POST", headers: {"Content-Type": "application/json", "X-Worker-Token": config.workerToken,
                "X-Lease-Token": current.job.lease_token, "X-Worker-Protocol": "handoff-v1"},
              body: JSON.stringify({status: "handed_off", conversation_url: tab.url}),
              signal: AbortSignal.timeout(3000), redirect: "error"
            });
          }
        }
      }
    } catch (_) { /* 수동으로 닫힌 탭은 보존할 필요가 없다. */ }
  }
  status.textContent = "확장을 다시 로드하고 있습니다…";
  chrome.runtime.reload();
})().catch(error => { document.getElementById("status").textContent = `확장 목록에서 새로고침해주세요: ${error.message}`; });
