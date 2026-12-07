/* Content script는 claim된 작업 탭에서만 DOM을 변경한다. fetch/클립보드를 쓰지 않는다. */
(() => {
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const visible = node => node && node.getClientRects().length > 0 && getComputedStyle(node).visibility !== "hidden";
  const first = selectors => selectors.flatMap(selector => [...document.querySelectorAll(selector)]).find(visible);
  const enabled = node => visible(node) && !node.disabled && node.getAttribute("aria-disabled") !== "true";
  class WorkerFailure extends Error {
    constructor(status, detail) { super(detail); this.status = status; }
  }

  function response(config) {
    for (const selector of config.response) {
      const nodes = [...document.querySelectorAll(selector)].filter(visible);
      if (nodes.length) {
        const last = nodes.at(-1);
        return config.responseInner ? last.querySelector(config.responseInner) || last : last;
      }
    }
    return null;
  }

  function userCount(config) {
    return config.userMessage.reduce((count, selector) => count + document.querySelectorAll(selector).length, 0);
  }

  let loginSeenAt = 0;
  function diagnose(config) {
    if (/just a moment|checking your browser|잠시만 기다/i.test(document.title) || document.querySelector('iframe[src*="challenges.cloudflare.com"], #challenge-running, #challenge-stage')) {
      throw new WorkerFailure("challenge", "사람 확인 화면이 감지됐습니다");
    }
    if (config.loginPath.test(location.pathname)) {
      throw new WorkerFailure("login_required", `로그인이 필요합니다 (${location.pathname})`);
    }
    // 페이지 로딩 중이나 일부 화면에서 로그인 버튼이 잠깐 보일 수 있다. 로그인 상태 표시가 없고
    // 버튼이 5초 이상 계속 보일 때만 로그아웃으로 판단한다.
    const loginButton = first(config.login);
    if (loginButton && !first(config.loggedIn || [])) {
      loginSeenAt ||= Date.now();
      if (Date.now() - loginSeenAt >= 5000) {
        const label = (loginButton.innerText || loginButton.getAttribute("aria-label") || "").trim().slice(0, 40);
        throw new WorkerFailure("login_required", `로그인이 필요합니다 (로그인 버튼 "${label}" 5초 이상 표시, ${location.pathname})`);
      }
    } else {
      loginSeenAt = 0;
    }
    // 답변/자막에 한도 문구가 있어도 오인하지 않도록 알림과 입력 영역 주변만 검사한다.
    const regions = [...document.querySelectorAll(config.error.join(","))].filter(visible);
    const editor = first(config.editor);
    const container = editor?.closest("form");
    if (container) regions.push(container);
    const body = document.body;
    if (!editor && !response(config) && body) regions.push(body);
    for (const region of regions) {
      const clone = region.cloneNode(true);
      clone.querySelectorAll('textarea, [contenteditable="true"], [data-message-author-role], .font-claude-response').forEach(node => node.remove());
      const text = clone.innerText || clone.textContent || "";
      if (config.limit.test(text)) throw new WorkerFailure("rate_limited", text.trim().slice(0, 1500));
      if (config.inputRejected.test(text)) throw new WorkerFailure("input_rejected", text.trim().slice(0, 1500));
    }
  }

  function insert(editor, prompt) {
    editor.focus();
    if (editor.tagName === "TEXTAREA" || editor.tagName === "INPUT") {
      const proto = editor.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      Object.getOwnPropertyDescriptor(proto, "value").set.call(editor, prompt);
      editor.dispatchEvent(new Event("input", {bubbles: true}));
      return;
    }
    const selection = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(editor);
    selection.removeAllRanges();
    selection.addRange(range);
    const normalized = value => (value || "").replace(/\s+/g, " ").trim();
    const matches = () => normalized(editor.innerText) === normalized(prompt);
    try { document.execCommand("insertText", false, prompt); } catch (_) {}
    if (!matches()) {
      try {
        const data = new DataTransfer();
        data.setData("text/plain", prompt);
        editor.dispatchEvent(new ClipboardEvent("paste", {bubbles: true, cancelable: true, clipboardData: data}));
      } catch (_) {}
    }
    if (!matches()) {
      // textContent를 이용해 자막의 <, &, HTML 문자열을 안전하게 넣는다.
      editor.replaceChildren(...prompt.split("\n").map(line => {
        const paragraph = document.createElement("p");
        if (line) paragraph.textContent = line;
        else paragraph.append(document.createElement("br"));
        return paragraph;
      }));
      editor.dispatchEvent(new InputEvent("input", {bubbles: true, inputType: "insertText", data: prompt}));
    }
    if (!matches()) throw new WorkerFailure("input_rejected", "입력한 프롬프트와 에디터 내용이 일치하지 않습니다");
  }

  async function send(editor, config) {
    let knownButtonPresent = false;
    for (let i = 0; i < 30; i++) {
      diagnose(config);
      const known = config.send.flatMap(selector => [...document.querySelectorAll(selector)]).filter(visible);
      knownButtonPresent = known.length > 0;
      let button = known.find(enabled);
      if (!button && !knownButtonPresent) {
        const form = editor.closest("form");
        const isSendCandidate = candidate => enabled(candidate) && !/voice|microphone|attach|upload|dictat|음성|첨부|업로드|녹음/i.test(candidate.getAttribute("aria-label") || "");
        let container = editor.parentElement;
        for (let depth = 0; !button && container && depth < 5; depth++, container = container.parentElement) {
          button = [...container.querySelectorAll('button[type="submit"]')].find(isSendCandidate);
        }
        const candidates = [...document.querySelectorAll(config.sendFallback)].filter(isSendCandidate);
        if (!button && form) button = candidates.filter(candidate => form.contains(candidate)).at(-1);
        if (!button && config.host === "claude.ai") {
          const parent = editor.closest('[data-testid="chat-input"]')?.parentElement || editor.parentElement?.parentElement;
          button = [...(parent?.querySelectorAll("button") || [])].filter(isSendCandidate).at(-1);
        }
      }
      if (button) {
        globalThis.__ytsumSend = {method: "button", label: button.getAttribute("aria-label"), testId: button.getAttribute("data-testid")};
        button.click(); return;
      }
      await sleep(250);
    }
    if (knownButtonPresent) throw new WorkerFailure("input_rejected", "전송 버튼이 활성화되지 않습니다");
    globalThis.__ytsumSend = {method: "enter"};
    editor.dispatchEvent(new KeyboardEvent("keydown", {key: "Enter", code: "Enter", bubbles: true, cancelable: true}));
    editor.dispatchEvent(new KeyboardEvent("keyup", {key: "Enter", code: "Enter", bubbles: true}));
  }

  globalThis.YTSUM_WORKER = {start(site) {
    if (globalThis.__ytsumStarted) return;
    let running = false;
    async function attempt() {
      if (running) return;
      running = true;
      let claim;
      try { claim = await chrome.runtime.sendMessage({action: "worker:claim"}); }
      catch (_) { running = false; return; }
      if (!claim?.job || claim.job.site !== site) { running = false; return; }
      globalThis.__ytsumStarted = true;
      const job = claim.job;
      const config = globalThis.YTSUM_SITES[site];
      let stage = "inserted", chars = 0, stopped = false, heartbeatBusy = false;
      const message = data => chrome.runtime.sendMessage({...data, jobId: job.job_id, leaseToken: job.lease_token});
      async function heartbeat() {
        if (stopped || heartbeatBusy) return;
        heartbeatBusy = true;
        try {
          const value = await message({action: "worker:heartbeat", stage, chars});
          if (value?.gone || value?.handed_off) stopped = true;
        } catch (_) { /* 연결 복구 시 재전송 */ }
        finally { heartbeatBusy = false; }
      }
      const timer = setInterval(heartbeat, 30000);
      let payload;
      try {
        diagnose(config);
        let initial = response(config)?.innerText || "";
        let initialUsers = userCount(config);
        let initialPath = location.pathname;
        let sentAt = claim.resume ? claim.startedAt : Date.now();
        if (!claim.resume) {
          let editor;
          for (let i = 0; i < 120; i++) {
            if (stopped) return;
            diagnose(config);
            editor = first(config.editor);
            if (editor) break;
            await sleep(500);
          }
          if (!editor) throw new WorkerFailure("error", "editor: 입력창을 찾지 못했습니다 (60초)");
          insert(editor, job.prompt);
          await heartbeat();
          if (stopped) return;
          await sleep(500);
          await send(editor, config);
          sentAt = Date.now();
          stage = "sent";
          await heartbeat();
        } else {
          // 새 문서로 이동했을 때 중복 전송하지 않고 이미 시작된 생성만 관찰한다.
          initial = "";
          initialUsers = 0;
          if (job.start_url) initialPath = new URL(job.start_url).pathname;
          stage = "sent";
        }
        while (!stopped) {
          diagnose(config);
          const now = Date.now();
          if (now - claim.startedAt > job.timeout_seconds * 1000) throw new WorkerFailure("timeout", "요약 요청 전달 시간 초과");
          const generating = Boolean(first(config.stop));
          const answer = response(config);
          const text = answer?.innerText || "";
          const editor = first(config.editor);
          const editorEmpty = editor && !(editor.value || editor.innerText || "").trim();
          const newConversation = config.conversation.test(location.pathname) && editorEmpty
            && (userCount(config) > initialUsers || location.pathname !== initialPath);
          // 버튼 클릭만으로 성공 처리하지 않는다. 사이트가 요청을 수락한 증거만 확인한다.
          if (generating || (text.trim() && text !== initial) || newConversation) {
            // ChatGPT는 저장 전 잠깐 /c/local-… 임시 주소를 쓴다. 진짜 주소가 생길 때까지 최대 15초 기다린다.
            const realUrl = () => config.conversation.test(location.pathname) && !/\/local(-|:|%3a)/i.test(location.pathname);
            for (let i = 0; i < 50 && !realUrl(); i++) await sleep(300);
            payload = {status: "handed_off", conversation_url: realUrl() ? location.href : null};
            break;
          }
          if (now - sentAt > 180000) throw new WorkerFailure("timeout", "3분간 요약 요청 접수를 확인하지 못했습니다");
          await sleep(300);
        }
      } catch (error) {
        payload = {status: error.status || "error", detail: `${stage}: ${error.message || error}`};
      } finally {
        clearInterval(timer);
      }
      if (stopped || !payload) return;
      // 전달 확인 보고는 session에 저장한다. AI 답변 내용은 읽어 보내지 않는다.
      for (let i = 0; i < 6; i++) {
        try {
          const value = await message({action: "worker:result", result: payload});
          if (value?.ok || value?.gone || value?.job === null) return;
        } catch (_) {}
        await sleep(10000);
      }
    }
    chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
      if (message.action === "worker:wake") attempt();
      const probe = message.action === "worker:diagnostics" && message.setup && location.search.includes("ytsum_diagnostics=1");
      if (message.action === "worker:diagnostics" && (globalThis.__ytsumStarted || probe)) {
        const config = globalThis.YTSUM_SITES[site];
        const editor = first(config.editor);
        (async () => {
          if (probe && editor && !(editor.value || editor.innerText || "").trim()) {
            insert(editor, "전송 버튼 확인용 임시 입력");
            await sleep(750);
          }
          const scope = editor?.closest("form") || editor?.parentElement?.parentElement?.parentElement;
          sendResponse({protocol: "handoff-v1", path: location.pathname,
            input_chars: (editor?.value || editor?.innerText || "").length,
            editor_kind: editor?.tagName, editor_id: editor?.id,
            user_messages: userCount(config), response_chars: (response(config)?.innerText || "").length,
            generating: Boolean(first(config.stop)), send: globalThis.__ytsumSend,
            buttons: [...(scope?.querySelectorAll("button") || [])].slice(0, 30).map(button => ({
              label: button.getAttribute("aria-label"), testId: button.getAttribute("data-testid"),
              type: button.getAttribute("type"), disabled: button.disabled
            }))});
        })().catch(error => sendResponse({error: error.message}));
        return true;
      }
    });
    attempt();
  }};
})();
