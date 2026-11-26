export function installDesktopDropGuard() {
  document.addEventListener("dragstart", (event) => {
    const target = event.target instanceof Element ? event.target : null;
    if (!target || target.closest('[draggable="true"]')) return;

    const selection = window.getSelection();
    const draggingSelectedText = selection && !selection.isCollapsed && selection.containsNode(target, true);
    const draggingFieldSelection = (target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement)
      && (target.selectionEnd ?? 0) > (target.selectionStart ?? 0);
    if (target.closest("img, a") || draggingSelectedText || draggingFieldSelection) event.preventDefault();
  }, true);

  if (!("__TAURI_INTERNALS__" in window)) return;
  const keepDropInApp = (event: DragEvent) => {
    const types = event.dataTransfer?.types || [];
    if (types.includes("Files") || types.includes("text/uri-list")) event.preventDefault();
  };
  // The composer still receives its own file drops. Only the document's
  // default URL/file navigation is cancelled outside of that handler.
  document.addEventListener("dragover", keepDropInApp);
  document.addEventListener("drop", keepDropInApp);
}
