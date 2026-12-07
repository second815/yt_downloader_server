const form = document.getElementById("settings");
const status = document.getElementById("status");
async function load() {
  let defaults = {};
  try {
    const response = await fetch(chrome.runtime.getURL("config.local.json"), {cache: "no-store"});
    if (response.ok) defaults = await response.json();
  } catch (_) {}
  const value = await chrome.storage.local.get({daemonUrl: defaults.daemonUrl || "http://127.0.0.1:8765", workerToken: defaults.workerToken || "", lastError: "", lastErrorAt: 0});
  form.elements.daemonUrl.value = value.daemonUrl;
  form.elements.workerToken.value = value.workerToken;
  if (value.lastError) status.textContent = `마지막 오류 (${new Date(value.lastErrorAt).toLocaleString()}): ${value.lastError}`;
}
async function save() {
  const url = new URL(form.elements.daemonUrl.value.trim());
  if (url.protocol !== "http:" || url.hostname !== "127.0.0.1" || url.username || url.password || url.pathname !== "/" || url.search || url.hash) {
    throw new Error("http://127.0.0.1:<port> 형식으로 입력하세요");
  }
  const workerToken = form.elements.workerToken.value.trim();
  if (!workerToken) throw new Error("WORKER_TOKEN을 입력하세요");
  await chrome.storage.local.set({daemonUrl: url.origin, workerToken});
}
form.addEventListener("submit", async event => {
  event.preventDefault();
  try { await save(); status.textContent = "저장했습니다. 30초 안에 작업 확인을 시작합니다."; }
  catch (error) { status.textContent = error.message; }
});
document.getElementById("test").addEventListener("click", async () => {
  try {
    await save();
    status.textContent = "연결 확인 중…";
    const result = await chrome.runtime.sendMessage({action: "worker:test"});
    if (result.error) throw new Error(result.error);
    status.textContent = `연결됨 · ${result.health.paused ? "일시정지" : "운영 중"} · 대기 ${result.health.queue_len}건`;
  } catch (error) { status.textContent = error.message; }
});
load().catch(error => { status.textContent = error.message; });
