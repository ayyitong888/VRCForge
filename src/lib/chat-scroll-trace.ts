// STOPGAP: Remove after the chat scroll bounce is reproduced and fixed in next.4.
const enabled = import.meta.env.VITE_VRCFORGE_SCROLL_TRACE === "1";
const records: string[] = [];
const limit = 2000;

export function traceChatScroll(node: HTMLElement | null | undefined, reason: string, detail?: object) {
  if (!enabled || !node) return;
  records.push(JSON.stringify({
    time: new Date().toISOString(),
    ms: Math.round(performance.now()),
    reason,
    state: node.dataset.chatScrollState,
    top: node.scrollTop,
    max: Math.max(0, node.scrollHeight - node.clientHeight),
    height: node.scrollHeight,
    viewport: node.clientHeight,
    ...detail,
  }));
  if (records.length > limit) records.shift();
}

export function traceChatWheel(node: HTMLElement, delta: number) {
  if (!enabled) return;
  traceChatScroll(node, "wheel", { delta });
  requestAnimationFrame(() => traceChatScroll(node, "after-wheel", { delta }));
}

if (enabled) {
  window.addEventListener("keydown", event => {
    if (!(event.ctrlKey && event.shiftKey && event.code === "F10") || event.repeat) return;
    event.preventDefault();
    const node = document.querySelector<HTMLElement>("[data-chat-history-scroll]");
    traceChatScroll(node, "copy-trace");
    void navigator.clipboard.writeText(records.join("\n")).then(() => {
      window.alert(`已复制聊天滚动记录（${records.length} 条）`);
    }, () => window.alert("复制聊天滚动记录失败"));
  });
}
