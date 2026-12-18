/* Content script는 claim된 작업 탭에서만 DOM을 변경한다. 클립보드를 쓰지 않는다.
   fetch는 확장 background가 요청한 요약 회수(같은 사이트의 대화 읽기, GET만)에만 쓴다. */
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

  // ---- 요약 회수 ----
  // 로그인된 페이지와 같은 출처에서 사이트의 대화 JSON을 읽는다. 마크다운 원문을 그대로 얻고 화면 구조에 기대지 않는다.
  const getJson = async (url, headers = {}) => {
    const response = await fetch(url, {credentials: "include", cache: "no-store", headers});
    if (response.status === 401 || response.status === 403) return {status: "login_required", http: response.status};
    if (response.status === 404) return {status: "not_found", http: 404};
    if (!response.ok) return {status: "error", http: response.status};
    return {status: "ok", data: await response.json()};
  };

  function walk(nodes, leaf, parentKey) {
    const path = [];
    const seen = new Set();
    for (let id = leaf; id && nodes[id] && !seen.has(id); id = nodes[id][parentKey]) {
      seen.add(id);
      path.push(nodes[id]);
    }
    return path.reverse();
  }

  function chatgptExtract(data) {
    const mapping = data?.mapping || {};
    const path = walk(mapping, data?.current_node, "parent").map(node => node.message).filter(Boolean);
    // 요약은 첫 요청의 답이다. 사용자가 나중에 추가 질문을 했어도 그 답으로 바꾸지 않는다.
    const isUser = m => m.author?.role === "user" && !m.metadata?.is_visually_hidden_from_conversation;
    const firstUser = path.findIndex(isUser);
    const nextUser = firstUser < 0 ? -1 : path.findIndex((m, i) => i > firstUser && isUser(m));
    // 화면에 나오지 않는 메시지(숨김 사본, 추론 과정)는 뺀다. 2026-12 ChatGPT는 답변 일부를 숨김 사본으로 한 번 더 저장한다.
    const after = path.slice(firstUser + 1, nextUser < 0 ? undefined : nextUser).filter(m => !m.metadata?.is_visually_hidden_from_conversation);
    const visible = m => m.author?.role === "assistant" && m.content?.content_type === "text" && (m.recipient || "all") === "all";
    const markdown = after.filter(visible)
      .map(m => (m.content.parts || []).filter(part => typeof part === "string").join("\n"))
      .filter(text => text.trim()).join("\n\n")
      .replace(/\ue200[^\ue201]*\ue201/g, ""); // 인용 표시용 내부 문자
    const last = after.at(-1);
    // 다음 질문이 이미 있으면 이 답변은 더 바뀌지 않는다.
    const complete = Boolean(firstUser >= 0 && (nextUser >= 0 || (last && visible(last) && last.status === "finished_successfully" && last.end_turn !== false)));
    return {status: "ok", source: "api", markdown, complete};
  }

  function claudeExtract(data) {
    const messages = data?.chat_messages || [];
    const byId = Object.fromEntries(messages.map(m => [m.uuid, m]));
    const leaf = data?.current_leaf_message_uuid;
    const path = leaf && byId[leaf] ? walk(byId, leaf, "parent_message_uuid") : [...messages].sort((a, b) => (a.index ?? 0) - (b.index ?? 0));
    const firstHuman = path.findIndex(m => m.sender === "human");
    const nextHuman = firstHuman < 0 ? -1 : path.findIndex((m, i) => i > firstHuman && m.sender === "human");
    const after = path.slice(firstHuman + 1, nextHuman < 0 ? undefined : nextHuman).filter(m => m.sender === "assistant");
    const text = m => Array.isArray(m.content) && m.content.length
      ? m.content.filter(c => c.type === "text" && typeof c.text === "string").map(c => c.text).join("\n\n")
      : (m.text || "");
    const markdown = after.map(text).filter(t => t.trim()).join("\n\n");
    const last = path.at(-1);
    // stop_reason이 있으면 완료. 없으면 데몬이 같은 본문을 두 번 확인한 뒤 저장한다.
    const complete = nextHuman >= 0 ? true : firstHuman < 0 || last?.sender !== "assistant" ? false : (last.stop_reason ? true : null);
    return {status: "ok", source: "api", markdown, complete};
  }

  async function collectApi(site, id) {
    if (site === "chatgpt") {
      const session = await getJson("/api/auth/session");
      if (session.status !== "ok") return {status: session.status === "not_found" ? "error" : session.status, detail: `session HTTP ${session.http}`};
      const token = session.data?.accessToken;
      if (!token) return {status: "login_required", detail: "ChatGPT 로그인 토큰이 없습니다"};
      const result = await getJson(`/backend-api/conversation/${encodeURIComponent(id)}`, {Authorization: `Bearer ${token}`});
      if (result.status !== "ok") return {status: result.status, detail: `conversation HTTP ${result.http}`};
      if (!result.data?.mapping) return {status: "error", detail: "대화 JSON 형식이 다릅니다"};
      return chatgptExtract(result.data);
    }
    const orgs = await getJson("/api/organizations");
    if (orgs.status !== "ok") return {status: orgs.status === "not_found" ? "error" : orgs.status, detail: `organizations HTTP ${orgs.http}`};
    const active = (document.cookie.match(/(?:^|;\s*)lastActiveOrg=([^;]+)/) || [])[1];
    const ids = (Array.isArray(orgs.data) ? orgs.data : []).map(org => org.uuid).filter(Boolean)
      .sort((a, b) => (b === active) - (a === active));
    if (!ids.length) return {status: "error", detail: "Claude 조직 목록이 비어 있습니다"};
    let last = {status: "not_found", detail: "어느 조직에서도 대화를 찾지 못했습니다"};
    for (const org of ids) {
      const result = await getJson(`/api/organizations/${encodeURIComponent(org)}/chat_conversations/${encodeURIComponent(id)}?tree=True&rendering_mode=messages&render_all_tools=true`);
      if (result.status === "ok") {
        if (!Array.isArray(result.data?.chat_messages)) return {status: "error", detail: "대화 JSON 형식이 다릅니다"};
        return claudeExtract(result.data);
      }
      if (result.status === "error") last = {status: "error", detail: `conversation HTTP ${result.http}`};
    }
    return last;
  }

  async function collectDom(site, id) {
    const config = globalThis.YTSUM_SITES[site];
    if (!location.pathname.includes(id)) return {status: "error", detail: `대화 화면이 아닙니다 (${location.pathname})`};
    for (let i = 0; i < 40; i++) {
      try { diagnose(config); } catch (error) {
        if (error.status === "login_required" || error.status === "challenge") return {status: "login_required", detail: error.message};
      }
      const answer = response(config);
      if (answer && answer.innerText.trim()) {
        await sleep(1000); // 화면이 다 그려질 시간을 준다
        const generating = Boolean(first(config.stop));
        return {status: "ok", source: "dom", html: response(config).innerHTML, complete: generating ? false : null};
      }
      await sleep(500);
    }
    return {status: "error", detail: "화면에서 답변을 찾지 못했습니다"};
  }

  // ---- 위젯 캡처 보조: 화면에 그려진 시각 요소(ChatGPT 위젯)를 찾아 화면 안으로 보여 준다. ----
  // 2026-12 ChatGPT 화면: 답변은 [data-dil-response] 아래 블록 목록이고, 블록마다 data-d-component가 붙는다.
  // 제목, 글, 목록, 표 같은 일반 블록을 뺀 나머지(row, grid, card, chart …)가 위젯이다.
  const PLAIN_COMPONENTS = new Set(["title", "text", "list", "table", "divider", "code", "code-block", "blockquote", "quote", "math",
    "caption", "badge", "cite", "memorycite", "memory-cite"]); // app/widgets.py의 PLAIN_TAGS와 맞춘다
  const PLAIN_TAGS = new Set(["P", "H1", "H2", "H3", "H4", "H5", "H6", "UL", "OL", "PRE", "BLOCKQUOTE", "HR", "TABLE", "BR"]);
  // ChatGPT는 같은 대화를 두 벌 그려 두고 한 벌을 숨기기도 한다. 숨긴 사본의 답변은 비어 있으므로 보이는 쪽만 쓴다.
  const shown = node => node.getClientRects().length > 0;
  function answerRoots(config) {
    // data-conversation-role="user"에는 "내가 한 말" 안내만 있고, 질문 글은 말풍선 요소에 있다.
    const bubbles = [...document.querySelectorAll("[data-user-message-bubble]")].filter(shown);
    const users = bubbles.length ? bubbles : [...document.querySelectorAll(config.userMessage.join(","))];
    // 요약 요청([요청]으로 시작하는 프롬프트)의 답만 본다. 긴 대화는 위쪽이 화면에서 빠져 있을 수 있다.
    const index = users.findIndex(node => (node.textContent || "").includes("[요청]"));
    if (index < 0) return [];
    const next = users.slice(index + 1).find(node => !users[index].contains(node));
    const after = node => (users[index].compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING)
      && (!next || (next.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_PRECEDING));
    const blocks = [...document.querySelectorAll("[data-dil-response]")].filter(node => shown(node) && after(node));
    if (blocks.length) return blocks;
    return [...document.querySelectorAll(config.response.join(","))].filter(after)
      .map(node => (config.responseInner && node.querySelector(config.responseInner)) || node);
  }
  function isWidget(node) {
    const component = node.getAttribute("data-d-component");
    if (component) return !PLAIN_COMPONENTS.has(component.toLowerCase());
    if (PLAIN_TAGS.has(node.tagName)) return false;
    if (node.querySelector("pre, code") && !node.querySelector("img, iframe, canvas")) return false; // 복사 버튼이 달린 코드 블록
    if (node.tagName === "DIV" && node.children.length === 1 && ["TABLE", "PRE"].includes(node.firstElementChild?.tagName)) return false;
    return Boolean(node.querySelector("img, iframe, canvas, svg, input, button"));
  }
  function widgetNodes(config) {
    // 높이가 0이어도 센다. 빼면 뒤의 그림이 한 칸씩 밀린다 (찍지 못한 것은 background가 오류로 남긴다).
    return answerRoots(config).flatMap(root => [...root.children]).filter(isWidget);
  }
  const answerContainers = answerRoots;
  function describe(node) {
    const rect = node.getBoundingClientRect();
    return {tag: node.tagName, component: node.getAttribute("data-d-component"), cls: String(node.className?.baseVal ?? node.className ?? "").slice(0, 60), h: Math.round(rect.height),
      w: Math.round(rect.width), iframes: node.querySelectorAll("iframe").length, imgs: node.querySelectorAll("img").length,
      text: (node.innerText || "").replace(/\s+/g, " ").slice(0, 50)};
  }
  async function widgets(site, message) {
    const config = globalThis.YTSUM_SITES[site];
    const nodes = widgetNodes(config);
    if (message.phase === "list") {
      // 사이트 설정이 다크 모드여도 캡처는 밝은 테마로 한다 (이 탭에만 적용, 탭은 캡처 뒤 닫는다).
      document.documentElement.classList.remove("dark");
      document.documentElement.classList.add("light");
      document.documentElement.style.colorScheme = "light";
      const roots = answerContainers(config);
      // 위쪽 대화는 화면 밖이면 비워져 있다. 첫 요청과 그 답변을 화면 안으로 올려 그려지게 하고 다음 확인 때 다시 찾는다.
      if (!nodes.length) {
        const prompt = [...document.querySelectorAll("[data-user-message-bubble]")].find(n => shown(n) && (n.textContent || "").includes("[요청]"));
        if (roots[0]) roots[0].scrollIntoView({block: "start", behavior: "instant"});
        else if (prompt) prompt.scrollIntoView({block: "end", behavior: "instant"});
        else for (const area of document.querySelectorAll("[data-app-action-timeline-scroll]")) area.scrollTo({top: -1e7, behavior: "instant"});
      }
      return {status: "ok", count: nodes.length, widgets: nodes.map(describe), containers: roots.length, rootInfo: roots.map(r => [r.children.length, Math.round(r.getBoundingClientRect().height)]),
        screen: {users: [...document.querySelectorAll("[data-user-message-bubble]")].map(n => (n.textContent || "").slice(0, 40)),
          turns: document.querySelectorAll("[data-virtualized-turn], [data-turn-key]").length, answers: document.querySelectorAll("[data-dil-response]").length,
          scroll: [...document.querySelectorAll("[data-app-action-timeline-scroll]")].map(n => [n.scrollTop, n.scrollHeight, n.clientHeight, getComputedStyle(n).flexDirection])},
        blocks: roots.reduce((sum, root) => sum + root.children.length, 0), path: location.pathname};
    }
    const node = nodes[message.index];
    if (!node) return {status: "error", detail: `위젯 ${message.index}번이 없습니다`};
    node.scrollIntoView({block: "start", behavior: "instant"});
    await sleep(800);
    for (let i = 0; i < 20 && [...node.querySelectorAll("img")].some(img => !img.complete); i++) await sleep(250); // 사진 로딩
    await sleep(300);
    const rect = node.getBoundingClientRect();
    return {status: "ok", rect: {x: rect.left, y: rect.top, width: rect.width, height: rect.height},
      viewport: {width: innerWidth, height: innerHeight}};
  }

  globalThis.YTSUM_COLLECT = {chatgptExtract, claudeExtract};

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
      if (message.action === "worker:collect" && message.site === site && !sender.tab) {
        (message.mode === "dom" ? collectDom(site, message.conversationId) : collectApi(site, message.conversationId))
          .then(sendResponse, error => sendResponse({status: "error", source: message.mode, detail: String(error.message || error)}));
        return true;
      }
      if (message.action === "worker:widgets" && message.site === site && !sender.tab) {
        widgets(site, message).then(sendResponse, error => sendResponse({status: "error", detail: String(error.message || error)}));
        return true;
      }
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
