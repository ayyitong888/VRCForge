import { useEffect, useMemo, useRef } from "react";
import { Image } from "@tauri-apps/api/image";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { isTauriRuntime } from "../../lib/app-runtime";
import { countTaskbarAttention, type TaskbarAttention } from "../../lib/taskbar-attention";

function drawBadge(label: string, primary: string, foreground: string): ImageData {
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 32;
  const context = canvas.getContext("2d")!;
  context.fillStyle = primary;
  context.beginPath();
  context.arc(16, 16, 14.5, 0, Math.PI * 2);
  context.fill();
  context.lineWidth = 2;
  context.strokeStyle = foreground;
  context.stroke();
  context.fillStyle = foreground;
  context.font = `bold ${label.length === 1 ? 24 : label.length === 2 ? 19 : 14}px "Segoe UI", sans-serif`;
  context.textAlign = "center";
  context.textBaseline = "middle";
  context.fillText(label, 16, 17, 26);
  return context.getImageData(0, 0, 32, 32);
}

export function useTaskbarUnreadBadge({ chats, deliveries, approvals, pendingQuestionIds, runs, externalConfirmationCount }: TaskbarAttention) {
  const supported = isTauriRuntime() && navigator.userAgent.includes("Windows");
  const label = useMemo(() => {
    if (!supported) return "";
    const count = countTaskbarAttention({ chats, deliveries, approvals, pendingQuestionIds, runs, externalConfirmationCount });
    return count > 99 ? "99+" : count ? String(count) : "";
  }, [chats, deliveries, approvals, pendingQuestionIds, runs, externalConfirmationCount, supported]);
  const pending = useRef<Promise<void>>(Promise.resolve());

  useEffect(() => {
    if (!supported) return;
    let stale = false;
    const root = document.documentElement;
    let lastColors: string | undefined;
    const update = () => {
      const style = getComputedStyle(root);
      const primary = style.getPropertyValue("--primary").trim();
      const foreground = style.getPropertyValue("--primary-foreground").trim();
      const colors = label ? `${primary}/${foreground}` : "";
      if (colors === lastColors) return;
      lastColors = colors;
      pending.current = pending.current.then(async () => {
        if (stale || colors !== lastColors) return;
        const appWindow = getCurrentWindow();
        if (!label) {
          await appWindow.setOverlayIcon();
          return;
        }
        const { data, width, height } = drawBadge(label, `hsl(${primary})`, `hsl(${foreground})`);
        const icon = await Image.new(new Uint8Array(data.buffer), width, height);
        try {
          if (!stale && colors === lastColors) await appWindow.setOverlayIcon(icon);
        } finally {
          await icon.close();
        }
      }).catch((error: unknown) => console.warn("Could not update the taskbar unread badge.", error));
    };
    update();
    const observer = new MutationObserver(update);
    if (label) observer.observe(root, { attributes: true, attributeFilter: ["class", "data-theme", "data-vrcforge-palette", "style"] });
    return () => {
      stale = true;
      observer.disconnect();
    };
  }, [label, supported]);
}
