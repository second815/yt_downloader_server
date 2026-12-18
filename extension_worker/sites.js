/* UI 변경 시 이 파일에서 셀렉터/진단 문구를 갱신한다. 실계정 S2 검증 전 후보값. */
globalThis.YTSUM_SITES = {
  chatgpt: {
    host: "chatgpt.com",
    editor: ['#prompt-textarea', 'div[contenteditable="true"][data-placeholder]', 'div.ProseMirror', 'textarea'],
    send: ['button[type="submit"][aria-label="보내기"]', 'button[data-testid="send-button"]', 'button[data-testid="composer-submit-button"]', 'button[aria-label="Send prompt"]', 'button[aria-label="Send message"]', 'button[aria-label="메시지 보내기"]', 'button[aria-label="프롬프트 보내기"]'],
    sendFallback: 'form button[type="submit"], form button:has(svg)',
    stop: ['button[data-testid="stop-button"]', 'button[aria-label="중지"]', 'button[aria-label="Stop"]', 'button[aria-label="Stop generating"]', 'button[aria-label*="생성 중지"]'],
    // 2026-12 화면 개편 뒤에는 data-conversation-role / data-chatgpt-assistant-response를 쓴다.
    response: ['[data-message-author-role="assistant"]', '[data-chatgpt-assistant-response]'],
    userMessage: ['[data-message-author-role="user"]', '[data-conversation-role="user"]'],
    responseInner: '.markdown',
    login: ['button[data-testid="login-button"]'],
    // 로그인 상태 표시. 이것이 보이면 login 버튼이 잠깐 보여도 로그아웃으로 보지 않는다.
    loggedIn: ['[data-testid="accounts-profile-button"]', '[data-testid="profile-button"]', 'nav a[href^="/c/"]', 'nav a[href^="/g/"]'],
    loginPath: /\/(?:auth|login)(?:\/|$)/,
    conversation: /\/c\/[^/]+/,
    error: ['[role="alert"]', '[data-testid="conversation-turn-error"]', '.text-token-text-error'],
    limit: /(?:you(?:'ve| have)?\s+(?:hit|reached)|you(?:'re| are) out of|usage|message|사용(?:량)?|메시지).{0,90}(?:limit|messages|한도|제한)|limit resets|한도에 도달|다시 시도.{0,30}(?:분|시간) 후/i,
    inputRejected: /(?:message|prompt|input|conversation).{0,50}(?:too long|exceeds|maximum length)|(?:메시지|입력|프롬프트).{0,30}(?:너무 길|길이.{0,10}초과)/i
  },
  claude: {
    host: "claude.ai",
    editor: ['[data-testid="chat-input"][contenteditable="true"]', '[data-testid="chat-input"] [contenteditable="true"]', 'div[contenteditable="true"].tiptap', 'div[contenteditable="true"][role="textbox"]'],
    send: ['button[aria-label="Send message"]', 'button[aria-label="메시지 보내기"]', 'button[data-testid="send-button"]'],
    sendFallback: '[data-testid="chat-input"] button, form button[type="submit"]',
    stop: ['[data-is-streaming="true"]', 'button[aria-label*="Stop"]', 'button[aria-label*="중지"]'],
    response: ['.font-claude-response', '[data-is-streaming="false"]'],
    userMessage: ['[data-testid="user-message"]', '[data-testid="user-message-content"]'],
    responseInner: null,
    login: ['a[href="/login"]', 'button[data-testid="login-button"]'],
    loggedIn: ['[data-testid="user-menu-button"]', 'nav a[href^="/chat/"]', 'nav a[href^="/project/"]'],
    loginPath: /\/(?:login|auth)(?:\/|$)/,
    conversation: /\/chat\/[^/]+/,
    error: ['[role="alert"]', '[data-testid="error-message"]', '[data-testid="usage-limit"]'],
    limit: /(?:usage|message) limit|you(?:'ve| have) (?:hit|reached).{0,50}limit|will reset|사용량 한도|메시지 한도|한도에 도달/i,
    inputRejected: /(?:message|prompt|input|conversation).{0,50}(?:too long|exceeds|maximum length)|(?:메시지|입력|프롬프트).{0,30}(?:너무 길|길이.{0,10}초과)/i
  }
};
