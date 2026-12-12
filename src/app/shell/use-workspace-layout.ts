import { useCallback, useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";
import {
  LAYOUT_PANE_WIDTHS_KEY,
  LEFT_AUTO_COLLAPSE_WIDTH,
  LEFT_AUTO_RESTORE_WIDTH,
  LEFT_SIDEBAR_COLLAPSED_KEY,
  MAX_LEFT_PANE_WIDTH,
  MAX_RIGHT_PANE_WIDTH,
  MIN_CENTER_PANE_WIDTH,
  MIN_LEFT_PANE_WIDTH,
  MIN_RIGHT_PANE_WIDTH,
  RESIZE_HANDLE_WIDTH,
  RIGHT_AUTO_COLLAPSE_WIDTH,
  RIGHT_AUTO_RESTORE_WIDTH,
  RIGHT_SIDEBAR_COLLAPSED_KEY,
  clampNumber,
  loadLayoutPaneWidths,
  loadSidebarCollapsedPreference,
  persistSidebarCollapsedPreference,
  type LayoutPaneWidths,
} from "../../lib/app-preferences";

type WorkspaceLayoutOptions = {
  rightSidebarVisible: boolean;
  subAgentSidebarActive: boolean;
  keepRightSidebarOpen: boolean;
  modalOverlayActive: boolean;
};

export function useWorkspaceLayout({
  rightSidebarVisible,
  subAgentSidebarActive,
  keepRightSidebarOpen,
  modalOverlayActive,
}: WorkspaceLayoutOptions) {
  const userToggledLeftSidebarRef = useRef(false);
  const [leftSidebarCollapsed, setLeftSidebarCollapsed] = useState(
    () => loadSidebarCollapsedPreference(LEFT_SIDEBAR_COLLAPSED_KEY, LEFT_AUTO_COLLAPSE_WIDTH),
  );
  const userToggledRightSidebarRef = useRef(false);
  const [rightSidebarCollapsed, setRightSidebarCollapsed] = useState(
    () => loadSidebarCollapsedPreference(RIGHT_SIDEBAR_COLLAPSED_KEY, RIGHT_AUTO_COLLAPSE_WIDTH),
  );
  const toggleLeftSidebar = useCallback(() => {
    userToggledLeftSidebarRef.current = true;
    setLeftSidebarCollapsed((current) => !current);
  }, []);
  const toggleRightSidebar = useCallback(() => {
    userToggledRightSidebarRef.current = true;
    setRightSidebarCollapsed((current) => !current);
  }, []);
  const [layoutPaneWidths, setLayoutPaneWidths] = useState<LayoutPaneWidths>(() => loadLayoutPaneWidths());
  const [subAgentPaneWidth, setSubAgentPaneWidth] = useState(() => Math.min(680, Math.max(440, window.innerWidth * 0.43)));
  const expandRightSidebar = useCallback(() => setRightSidebarCollapsed(false), []);

  const effectiveLeftPaneWidth = leftSidebarCollapsed ? 0 : layoutPaneWidths.left;
  const centerPaneMinimum = subAgentSidebarActive ? 360 : MIN_CENTER_PANE_WIDTH;
  const rightPaneMaximum = subAgentSidebarActive
    ? Math.max(MIN_RIGHT_PANE_WIDTH, window.innerWidth - effectiveLeftPaneWidth - RESIZE_HANDLE_WIDTH * 2 - centerPaneMinimum)
    : MAX_RIGHT_PANE_WIDTH;
  const effectiveRightPaneWidth = !rightSidebarVisible || rightSidebarCollapsed ? 0 : subAgentSidebarActive
    ? clampNumber(subAgentPaneWidth, MIN_RIGHT_PANE_WIDTH, rightPaneMaximum) : layoutPaneWidths.right;

  useEffect(() => {
    const syncResponsiveSidebars = () => {
      if (!userToggledLeftSidebarRef.current) {
        if (window.innerWidth > 0 && window.innerWidth < LEFT_AUTO_COLLAPSE_WIDTH) {
          setLeftSidebarCollapsed(true);
        } else if (window.innerWidth >= LEFT_AUTO_RESTORE_WIDTH) {
          setLeftSidebarCollapsed(false);
        }
      }
      if (!userToggledRightSidebarRef.current && !subAgentSidebarActive && !keepRightSidebarOpen) {
        if (window.innerWidth > 0 && window.innerWidth < RIGHT_AUTO_COLLAPSE_WIDTH) {
          setRightSidebarCollapsed(true);
        } else if (window.innerWidth >= RIGHT_AUTO_RESTORE_WIDTH) {
          setRightSidebarCollapsed(false);
        }
      }
    };
    window.addEventListener("resize", syncResponsiveSidebars);
    return () => window.removeEventListener("resize", syncResponsiveSidebars);
  }, [subAgentSidebarActive, keepRightSidebarOpen]);
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (modalOverlayActive) return;
      if (!(event.ctrlKey || event.metaKey) || event.shiftKey || event.key.toLowerCase() !== "b") return;
      if (event.altKey) {
        if (!rightSidebarVisible) return;
        event.preventDefault();
        toggleRightSidebar();
        return;
      }
      event.preventDefault();
      toggleLeftSidebar();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [modalOverlayActive, rightSidebarVisible, toggleLeftSidebar, toggleRightSidebar]);
  useEffect(() => {
    if (!subAgentSidebarActive) return;
    const fitPane = () => setSubAgentPaneWidth((width) => Math.min(width,
      Math.max(MIN_RIGHT_PANE_WIDTH, window.innerWidth - effectiveLeftPaneWidth - RESIZE_HANDLE_WIDTH * 2 - 360)));
    window.addEventListener("resize", fitPane);
    return () => window.removeEventListener("resize", fitPane);
  }, [subAgentSidebarActive, effectiveLeftPaneWidth]);

  const leftGridTrack = leftSidebarCollapsed ? "" : `${effectiveLeftPaneWidth}px ${RESIZE_HANDLE_WIDTH}px `;
  const rightGridTrack = rightSidebarVisible && !rightSidebarCollapsed
    ? ` ${RESIZE_HANDLE_WIDTH}px ${effectiveRightPaneWidth}px`
    : "";
  const workspaceGridColumns = `${leftGridTrack}minmax(0,1fr)${rightGridTrack}`;
  const startLayoutResize = (side: "left" | "right", event: ReactPointerEvent<HTMLDivElement>) => {
    event.preventDefault();
    const startX = event.clientX;
    const startLeftWidth = effectiveLeftPaneWidth;
    const startRightWidth = effectiveRightPaneWidth;
    const leftCollapseThreshold = MIN_LEFT_PANE_WIDTH * 0.65;
    const rightCollapseThreshold = MIN_RIGHT_PANE_WIDTH * 0.65;
    const previousCursor = document.body.style.cursor;
    const previousUserSelect = document.body.style.userSelect;
    document.body.style.cursor = "col-resize";
    document.body.style.userSelect = "none";

    const maxLeftWidth = () => {
      const available = window.innerWidth - RESIZE_HANDLE_WIDTH * 2 - centerPaneMinimum - effectiveRightPaneWidth;
      return Math.max(MIN_LEFT_PANE_WIDTH, Math.min(MAX_LEFT_PANE_WIDTH, available));
    };
    const maxRightWidth = () => {
      const available = window.innerWidth - RESIZE_HANDLE_WIDTH * 2 - centerPaneMinimum - effectiveLeftPaneWidth;
      return Math.max(MIN_RIGHT_PANE_WIDTH, Math.min(rightPaneMaximum, available));
    };

    const onPointerMove = (moveEvent: PointerEvent) => {
      const delta = moveEvent.clientX - startX;
      if (side === "left") {
        const proposed = startLeftWidth + delta;
        userToggledLeftSidebarRef.current = true;
        if (proposed <= leftCollapseThreshold) {
          setLeftSidebarCollapsed(true);
          return;
        }
        setLeftSidebarCollapsed(false);
        setLayoutPaneWidths((current) => ({
          ...current,
          left: clampNumber(proposed, MIN_LEFT_PANE_WIDTH, maxLeftWidth()),
        }));
        return;
      }

      const proposed = startRightWidth - delta;
      userToggledRightSidebarRef.current = true;
      if (proposed <= rightCollapseThreshold) {
        setRightSidebarCollapsed(true);
        return;
      }
      setRightSidebarCollapsed(false);
      if (subAgentSidebarActive) {
        setSubAgentPaneWidth(clampNumber(proposed, MIN_RIGHT_PANE_WIDTH, maxRightWidth()));
      } else {
        setLayoutPaneWidths((current) => ({ ...current, right: clampNumber(proposed, MIN_RIGHT_PANE_WIDTH, maxRightWidth()) }));
      }
    };

    const onPointerUp = () => {
      document.body.style.cursor = previousCursor;
      document.body.style.userSelect = previousUserSelect;
      window.removeEventListener("pointermove", onPointerMove);
      window.removeEventListener("pointerup", onPointerUp);
      window.removeEventListener("pointercancel", onPointerUp);
    };

    window.addEventListener("pointermove", onPointerMove);
    window.addEventListener("pointerup", onPointerUp);
    window.addEventListener("pointercancel", onPointerUp);
  };

  useEffect(() => {
    if (!userToggledLeftSidebarRef.current) return;
    persistSidebarCollapsedPreference(LEFT_SIDEBAR_COLLAPSED_KEY, leftSidebarCollapsed);
  }, [leftSidebarCollapsed]);

  useEffect(() => {
    if (!userToggledRightSidebarRef.current) return;
    persistSidebarCollapsedPreference(RIGHT_SIDEBAR_COLLAPSED_KEY, rightSidebarCollapsed);
  }, [rightSidebarCollapsed]);

  useEffect(() => {
    try {
      window.localStorage.setItem(LAYOUT_PANE_WIDTHS_KEY, JSON.stringify(layoutPaneWidths));
    } catch {
      // Pane widths are best-effort local UI state.
    }
  }, [layoutPaneWidths]);

  return {
    leftSidebarCollapsed,
    rightSidebarCollapsed,
    toggleLeftSidebar,
    toggleRightSidebar,
    expandRightSidebar,
    workspaceGridColumns,
    startLayoutResize,
    effectiveLeftPaneWidth,
    effectiveRightPaneWidth,
    leftPaneMaximum: MAX_LEFT_PANE_WIDTH,
    rightPaneMaximum,
    leftDrawerWidth: layoutPaneWidths.left,
    rightDrawerWidth: subAgentSidebarActive ? subAgentPaneWidth : layoutPaneWidths.right,
  };
}
