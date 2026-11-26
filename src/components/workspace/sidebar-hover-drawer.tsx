import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { cn } from "../../lib/utils";

/** Floating edge-triggered drawer that reveals a collapsed sidebar on hover without reflowing the workspace. */
export function SidebarHoverDrawer({
  side,
  collapsed,
  enabled = true,
  width,
  keepOpen = false,
  dismissKey,
  children,
}: {
  side: "left" | "right";
  collapsed: boolean;
  enabled?: boolean;
  width: number;
  keepOpen?: boolean;
  dismissKey?: string;
  children: ReactNode;
}) {
  const [hovered, setHovered] = useState(false);
  const closeTimerRef = useRef<number | null>(null);

  const clearCloseTimer = useCallback(() => {
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }, []);

  const openDrawer = useCallback(() => {
    clearCloseTimer();
    setHovered(true);
  }, [clearCloseTimer]);

  const scheduleClose = useCallback(() => {
    clearCloseTimer();
    closeTimerRef.current = window.setTimeout(() => {
      closeTimerRef.current = null;
      setHovered(false);
    }, 160);
  }, [clearCloseTimer]);

  useEffect(() => clearCloseTimer, [clearCloseTimer]);

  useEffect(() => {
    clearCloseTimer();
    setHovered(false);
  }, [clearCloseTimer, collapsed, enabled, dismissKey]);

  useEffect(() => {
    if (!hovered) return;
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        clearCloseTimer();
        setHovered(false);
      }
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [clearCloseTimer, hovered]);

  if (!collapsed || !enabled) {
    return null;
  }

  const open = hovered || keepOpen;

  return (
    <>
      <div
        aria-hidden="true"
        data-vrcforge-sidebar-edge={side}
        onPointerEnter={openDrawer}
        onPointerLeave={scheduleClose}
        className={cn("absolute inset-y-0 z-20 w-3", side === "left" ? "left-0" : "right-0")}
      />
      {open ? (
        <div
          data-vrcforge-sidebar-drawer={side}
          onPointerEnter={openDrawer}
          onPointerLeave={scheduleClose}
          style={{ width: `min(${Math.round(width)}px, calc(100vw - 24px))` }}
          className={cn(
            "absolute bottom-2 top-2 z-30 flex flex-col overflow-hidden rounded-xl border border-border/90 bg-sidebar/95 shadow-[0_18px_48px_-12px_rgba(15,23,42,0.28)] backdrop-blur-md [&>aside]:border-x-0 [&>aside]:bg-transparent",
            side === "left" ? "left-2" : "right-2",
          )}
        >
          {children}
        </div>
      ) : null}
    </>
  );
}
