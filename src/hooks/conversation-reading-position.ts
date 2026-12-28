// Store coordinates and identifiers only. Saved chats must not retain detached transcripts.
type TextPoint = { path: number[]; offset: number };
type Point = { selector: string; index: number; round: boolean; y: number; text?: TextPoint };
export type ReadingContent = { point: Point; adjacent?: Point; streamingTurn?: string };

const reply = ":is([data-chat-live-reply],[data-vrcforge-final-reply]) .chat-markdown";
const title = ":is([data-activity-toggle], [data-agent-capture-images] > button[aria-expanded], summary)";
const keys = ["data-chat-reading-id", "data-subagent-report", "data-subagent-activity"];
const keyed = keys.map(key => "[" + key + "]").join(",");

// A single hit test locates the visible line even in a very long paragraph.
// Keep the DOM path within that block so a replacement render can restore it.
function visibleText(block: Element, viewport: DOMRect) {
  const range = document.caretRangeFromPoint(viewport.left + viewport.width / 2, viewport.top + 12);
  if (!range || !block.contains(range.startContainer) || !(range.startContainer instanceof Text) || !range.startContainer.length) return;
  const path = [];
  for (let node: Node = range.startContainer; node !== block; node = node.parentNode!) {
    path.unshift(Array.prototype.indexOf.call(node.parentNode!.childNodes, node));
  }
  return { path, offset: Math.min(range.startOffset, range.startContainer.length - 1) };
}

function pointTop(scope: Element, block: Element, text?: TextPoint) {
  let target: Element | Range = block;
  let parent = block.parentElement;
  if (text) {
    let node: Node | undefined = block;
    for (const index of text.path) node = node?.childNodes[index];
    if (node instanceof Text && node.length > text.offset) {
      const range = document.createRange();
      range.setStart(node, text.offset);
      range.setEnd(node, text.offset + 1);
      target = range;
      parent = node.parentElement;
    }
  }
  // A nested pane moves its contents without shifting the transcript layout.
  let top = target.getBoundingClientRect().top;
  for (; parent && parent !== scope; parent = parent.parentElement) top += parent.scrollTop;
  return top;
}

export function captureContent(item: HTMLElement, viewport: DOMRect, clicked?: HTMLElement): ReadingContent | undefined {
  const visible = (el: Element) => {
    const rect = el.getBoundingClientRect();
    return rect.height && rect.bottom > viewport.top && rect.top < viewport.bottom;
  };
  const round = item.closest("[data-chat-process-round]");
  const block = clicked ?? Array.from(item.querySelectorAll(".chat-markdown, img, [data-subagent-activity], " + title)).find(visible);
  if (!block) return;
  const point = (el: Element): Point => {
    const owner = el.closest(keyed);
    const key = keys.find(name => owner?.hasAttribute(name));
    const kind = el.matches(title) ? title : el.matches("img") ? "img" : ".chat-markdown";
    let selector = el.matches(reply) ? reply : kind;
    if (owner && key) {
      const id = CSS.escape(owner.getAttribute(key)!);
      selector = `[${key}="${id}"]` + (owner === el ? "" : " " + kind);
    }
    // A shared heading sits outside the message, above all segments.
    const scope = round && !item.contains(el) ? round : item;
    const index = Array.prototype.indexOf.call(scope.querySelectorAll(selector), el);
    const text = kind === ".chat-markdown" && el.getBoundingClientRect().top < viewport.top ? visibleText(el, viewport) : undefined;
    return { selector, index, round: scope === round, text, y: pointTop(scope, el, text) - viewport.top };
  };
  // A disappearing detail can leave its reply visible, or only its heading.
  const adjacent = !clicked && block.closest("[data-agent-process-content]")
    ? Array.from(item.querySelectorAll(reply)).find(visible) ?? (round ?? item).querySelector(title) : undefined;
  return { point: point(block), adjacent: adjacent ? point(adjacent) : undefined,
    streamingTurn: item.querySelector<HTMLElement>("[data-conversation-streaming-turn]")?.dataset.conversationStreamingTurn };
}

export function contentDelta(item: HTMLElement, saved: ReadingContent, top: number) {
  const round = item.closest("[data-chat-process-round]");
  for (const point of [saved.point, saved.adjacent]) {
    if (!point) continue;
    const scope = point.round ? round : item;
    if (!scope) continue;
    const block = scope.querySelectorAll(point.selector)[point.index];
    if (block?.getBoundingClientRect().height) {
      const offset = point === saved.point ? point.y : Math.max(0, point.y);
      return pointTop(scope, block, point.text) - top - offset;
    }
  }
}
