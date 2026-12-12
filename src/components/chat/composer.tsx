import { chatModelName } from "../../lib/chat-model-name";
import { Archive, ArrowUp, Camera, Check, ChevronDown, ClipboardList, Globe, MessageSquare, MousePointer2, Network, Paperclip, Pencil, Play, Plus, Shield, ShieldAlert, Square, Target, X } from "lucide-react";
import { getCurrentWebview, type DragDropEvent } from "@tauri-apps/api/webview";
import { convertFileSrc } from "@tauri-apps/api/core";
import { Fragment, type ClipboardEvent, type DragEvent, type FormEvent, type ReactNode, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import i18n from "../../i18n";
import type { RunningEnterAction } from "../../lib/app-preferences";
import { executionModeLabel, EXECUTION_MODES, permissionVisualState } from "../../lib/permission-ui";
import { cn, formatCount } from "../../lib/utils";
import { formatAttachmentSize } from "../../lib/chat-format";
import { MAX_FILES_PER_MESSAGE, MAX_TEXT_ATTACHMENT_BYTES, messageAttachmentCounts } from "../../lib/conversation-utils";
import type { ChatAttachment, ComposerAction, ComposerActionId, ComposerSlashCommand, ContextUsage } from "../../lib/chat-types";
import { isSelectedTextAttachment } from "../../lib/chat-types";
import type { AgentContextUsageCacheStatsWindow, AgentGoal, AgentMode, ExecutionMode, PermissionState, SubAgentRoute } from "../../lib/api";
import { AGENT_MODES, resolveAgentMode } from "../../lib/agent-mode";
import { Button } from "../ui/button";
import { hasTauriInternals } from "../../lib/api/http";
import { ChatGptOAuthComposerReasoningControl } from "../../features/chatgpt-oauth/composer-reasoning-control";
import { ComposerLinkInput } from "./composer-link-input";
import { ComposerToolLabel } from "./composer-tool-label";
import { SubAgentRoutePicker } from "./subagent-route-picker";

function composerActionIcon(action: ComposerActionId): ReactNode {
  switch (action) {
    case "attach":
      return <Paperclip className="h-4 w-4" />;
    case "screenshot":
      return <Camera className="h-4 w-4" />;
    case "annotation":
      return <Pencil className="h-4 w-4" />;
    case "browser":
      return <Globe className="h-4 w-4" />;
    case "desktop":
      return <MousePointer2 className="h-4 w-4" />;
    case "plan":
      return <ClipboardList className="h-4 w-4" />;
    case "orchestrator":
      return <Network className="h-4 w-4" />;
    default:
      return <Plus className="h-4 w-4" />;
  }
}



type ComposerFileInput = FileList | File[] | null;
const LARGE_PASTE_CHAR_THRESHOLD = 1_000;
const DESKTOP_DRAFT_PREFIX = "/desktop ";

function isLargeTextPaste(text: string): boolean {
  if (text.length <= LARGE_PASTE_CHAR_THRESHOLD) return false;
  let count = 0;
  for (const character of text) {
    count += 1;
    if (count > LARGE_PASTE_CHAR_THRESHOLD) return true;
  }
  return false;
}

export function Composer({
  input,
  setInput,
  inputSuggestion,
  onDismissInputSuggestion,
  onInputActivity,
  sending,
  queueAllowed = false,
  runningEnterAction = "queue",
  permission,
  onSubmit,
  onQueue,
  onSteerNow,
  onStop,
  stopDisabled = false,
  onSwitchMode,
  agentMode,
  onAgentModeChange,
  subAgentRoute,
  onSubAgentRouteChange,
  subAgentRouteEndpoint,
  mainProvider = "",
  savedProviderBaseUrls,
  planMode = false,
  onPlanModeChange,
  onRemoveUnityCapture,
  commands = [],
  actions = [],
  onAction,
  compact = false,
  disabledReason = "",
  submissionBlocked = false,
  attachments = [],
  onAttachFiles,
  onRemoveAttachment,
  contextUsage,
  developerOptionsEnabled = false,
  model,
  providerReasoningEndpoint,
  providerReasoningCredentialFingerprint = "",
  providerReasoningLevel,
  onProviderReasoningActivated,
  onOpenModelSettings,
  goalEndpoint,
  activeGoal,
  editing = false,
  onCancelEdit,
  projects: _projects = [],
  onBindProject: _onBindProject,
  focusInput = false,
  onCancelReply,
  questionPromptVisible = false,
}: {
  input: string;
  setInput: (value: string) => void;
  inputSuggestion?: string;
  onDismissInputSuggestion?: () => void;
  onInputActivity?: () => void;
  sending: boolean;
  queueAllowed?: boolean;
  runningEnterAction?: RunningEnterAction;
  permission?: PermissionState;
  onSubmit: (event?: FormEvent) => void;
  onQueue?: (event?: FormEvent) => void;
  onSteerNow?: (event?: FormEvent) => void;
  onStop?: () => void;
  stopDisabled?: boolean;
  onSwitchMode: (mode: PermissionState["executionMode"]) => void;
  agentMode?: AgentMode;
  onAgentModeChange?: (mode: AgentMode) => void;
  subAgentRoute?: SubAgentRoute;
  onSubAgentRouteChange?: (route: SubAgentRoute | undefined) => void;
  subAgentRouteEndpoint?: string;
  mainProvider?: string;
  savedProviderBaseUrls?: Record<string, string>;
  planMode?: boolean;
  onPlanModeChange?: (enabled: boolean) => void;
  onRemoveUnityCapture?: () => void;
  commands?: Array<{ name: string; title: string }>;
  actions?: ComposerAction[];
  onAction?: (action: ComposerActionId) => void | Promise<void>;
  compact?: boolean;
  disabledReason?: string;
  submissionBlocked?: boolean;
  attachments?: ChatAttachment[];
  onAttachFiles?: (files: ComposerFileInput) => void;
  onRemoveAttachment?: (id: string) => void;
  contextUsage?: ContextUsage;
  developerOptionsEnabled?: boolean;
  model?: string;
  providerReasoningEndpoint?: string;
  providerReasoningCredentialFingerprint?: string;
  providerReasoningLevel?: string;
  onProviderReasoningActivated?: () => void | Promise<void>;
  onOpenModelSettings?: () => void;
  goalEndpoint?: string;
  activeGoal?: AgentGoal | null;
  editing?: boolean;
  onCancelEdit?: () => void;
  projects?: Array<{ key: string; name: string }>;
  onBindProject?: (path: string) => void;
  focusInput?: boolean;
  onCancelReply?: () => void;
  /** Render the pending-question composer as a compact single-row prompt. */
  questionPromptVisible?: boolean;
}) {
  const { t } = useTranslation();
  const [modeMenuOpen, setModeMenuOpen] = useState(false);
  const [agentModeMenuOpen, setAgentModeMenuOpen] = useState(false);
  const [actionMenuOpen, setActionMenuOpen] = useState(false);
  const [paletteIndex, setPaletteIndex] = useState(0);
  const [paletteDismissed, setPaletteDismissed] = useState(false);
  const [dragDepth, setDragDepth] = useState(0);
  const [nativeDragActive, setNativeDragActive] = useState(false);
  const [wideToolbar, setWideToolbar] = useState(true);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);
  const composerRef = useRef<HTMLFormElement | null>(null);
  const onAttachFilesRef = useRef(onAttachFiles);
  useLayoutEffect(() => {
    const element = composerRef.current;
    if (!element || typeof ResizeObserver === "undefined") return;
    const update = () => {
      const width = element.getBoundingClientRect().width;
      if (width > 0) setWideToolbar(width >= 480);
    };
    update();
    const observer = new ResizeObserver(update);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  useEffect(() => {
    onAttachFilesRef.current = onAttachFiles;
  }, [onAttachFiles]);
  useEffect(() => {
    if (focusInput) {
      composerRef.current?.querySelector<HTMLTextAreaElement>("textarea")?.focus();
    }
  }, [focusInput]);
  useEffect(() => {
    if (!focusInput || !onCancelReply) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") onCancelReply();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [focusInput, onCancelReply]);
  const currentMode = (permission?.executionMode || "approval") as ExecutionMode;
  const currentModeVisual = permissionVisualState(permission, currentMode);
  const availableActions: ComposerAction[] = actions.length ? actions : [{ id: "attach", label: t("composerAction.attach"), description: t("composerAction.attachDesc") }];
  const desktopDraft = !editing && !questionPromptVisible && input.startsWith(DESKTOP_DRAFT_PREFIX)
    && availableActions.some((action) => action.id === "desktop" && !action.disabled);
  const editorInput = desktopDraft ? input.slice(DESKTOP_DRAFT_PREFIX.length) : input;
  const canSubmit = !disabledReason && !submissionBlocked && (editorInput.trim().length > 0 || (!desktopDraft && attachments.length > 0));
  const primaryAction = sending ? (queueAllowed && canSubmit ? "queue" : "stop") : "send";
  const primaryActionLabel = primaryAction === "queue"
    ? t("chat.queue")
    : primaryAction === "stop"
      ? t("chat.stop")
      : t("chat.send");
  const questionInputRow = attachments.length ? "row-start-2" : "row-start-1";
  const effectiveAgentMode = resolveAgentMode(agentMode, planMode);
  const effectivePlanMode = effectiveAgentMode === "plan";
  const applyAgentMode = (nextMode: AgentMode) => {
    if (onAgentModeChange) {
      onAgentModeChange(nextMode);
      return;
    }
    onPlanModeChange?.(nextMode === "plan");
  };
  const currentAgentModeMeta = AGENT_MODES.find((item) => item.value === effectiveAgentMode) || AGENT_MODES[0];
  const commandActions: ComposerSlashCommand[] = [...availableActions, ...((onAgentModeChange || onPlanModeChange) && !editing ? [{
    id: "plan" as const,
    label: t("composerAction.plan"),
    description: t(effectivePlanMode ? "composerAction.planEnabledDesc" : "composerAction.planDesc"),
  }, ...(onAgentModeChange ? [{
    id: "orchestrator" as const,
    label: t("composerAction.orchestrator"),
    description: t("composerAction.modeOrchestratorDesc"),
  }] : [])] : [])].map((action) => ({
    name: action.id,
    title: action.disabled ? action.disabledReason || action.description : action.description,
    action,
  }));
  const slashQuery = !editing && input.startsWith("/") && !input.includes(" ") && !input.includes("\n") ? input.slice(1).toLowerCase() : null;
  const slashMatches: ComposerSlashCommand[] = [];
  if (slashQuery !== null) {
    const seen = new Set<string>();
    for (const command of [...commands.map((item) => ({ ...item })), ...commandActions]) {
      const name = command.name.toLowerCase();
      if (!name.includes(slashQuery) || seen.has(name)) {
        continue;
      }
      slashMatches.push(command);
      seen.add(name);
      if (slashMatches.length >= 8) {
        break;
      }
    }
  }
  const paletteOpen = actionMenuOpen || (!paletteDismissed && slashMatches.length > 0);
  const suggestion = !desktopDraft && !attachments.length && !disabledReason
    && !sending && !editing && !questionPromptVisible && !paletteOpen ? inputSuggestion : undefined;
  const paletteCommands: ComposerSlashCommand[] = actionMenuOpen ? commandActions : slashMatches;
  const modelName = chatModelName(model, mainProvider);
  useEffect(() => {
    setPaletteIndex((current) => Math.min(current, Math.max(0, paletteCommands.length - 1)));
  }, [actionMenuOpen, paletteCommands.length, slashQuery]);
  const dragActive = nativeDragActive || dragDepth > 0;
  const hasDraggedFiles = (event: DragEvent) =>
    Array.from(event.dataTransfer.types || []).includes("Files") ||
    event.dataTransfer.files.length > 0 ||
    Array.from(event.dataTransfer.items || []).some((item) => item.kind === "file");
  const handleDragEnter = (event: DragEvent<HTMLFormElement>) => {
    if (!hasDraggedFiles(event)) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    setDragDepth((depth) => depth + 1);
  };
  const handleDragOver = (event: DragEvent<HTMLFormElement>) => {
    if (!hasDraggedFiles(event)) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    event.dataTransfer.dropEffect = "copy";
  };
  const handleDragLeave = (event: DragEvent<HTMLFormElement>) => {
    if (!hasDraggedFiles(event)) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    setDragDepth((depth) => Math.max(0, depth - 1));
  };
  const handleDrop = (event: DragEvent<HTMLFormElement>) => {
    if (!hasDraggedFiles(event)) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    setDragDepth(0);
    // Desktop drops also arrive through Tauri with filesystem paths. Let that
    // callback own the drop so the WebView copy cannot append the files twice.
    if (hasTauriInternals()) return;
    onAttachFiles?.(event.dataTransfer.files);
  };
  useEffect(() => {
    if (!hasTauriInternals()) return;
    let disposed = false;
    let unlisten: (() => void) | undefined;
    void getCurrentWebview().onDragDropEvent(async (event: { payload: DragDropEvent }) => {
      const payload = event.payload;
      if (disposed) return;
      if (payload.type === "leave") {
        setNativeDragActive(false);
        return;
      }
      const bounds = composerRef.current?.getBoundingClientRect();
      const attachFiles = onAttachFilesRef.current;
      const ratio = window.devicePixelRatio || 1;
      const x = payload.position.x / ratio;
      const y = payload.position.y / ratio;
      const inside = !!bounds && x >= bounds.left && x <= bounds.right && y >= bounds.top && y <= bounds.bottom;
      setNativeDragActive(payload.type !== "drop" && inside);
      if (payload.type !== "drop" || !inside) return;
      const files: File[] = [];
      for (const path of payload.paths) {
        try {
          const response = await fetch(convertFileSrc(path));
          if (!response.ok) throw new Error(`Dropped file could not be read (${response.status}).`);
          const blob = await response.blob();
          const name = path.split(/[\\/]/).pop() || "dropped-file";
          files.push(new File([blob], name, { type: blob.type }));
        } catch {
          // The existing attachment pipeline reports metadata/read failures after this point.
        }
      }
      if (!disposed && files.length) attachFiles?.(files);
    }).then((cleanup) => {
      if (disposed) cleanup();
      else unlisten = cleanup;
    });
    return () => {
      disposed = true;
      unlisten?.();
    };
  }, []);
  const handlePaste = (event: ClipboardEvent<HTMLFormElement>) => {
    const files = Array.from(event.clipboardData.files || []);
    if (!files.length) {
      files.push(...Array.from(event.clipboardData.items || [])
        .filter((item) => item.kind === "file")
        .map((item) => item.getAsFile())
        .filter((file): file is File => Boolean(file)));
    }
    if (files.length) {
      event.preventDefault();
      onAttachFiles?.(files);
    } else if (onAttachFiles && event.target === inputRef.current && messageAttachmentCounts(attachments).files < MAX_FILES_PER_MESSAGE) {
      const text = event.clipboardData.getData("text/plain");
      if (!isLargeTextPaste(text) || text.includes("\0")) return;
      const file = new File([text], t("attachments.pastedTextFilename"), { type: "text/plain" });
      if (file.size > MAX_TEXT_ATTACHMENT_BYTES) return;
      event.preventDefault();
      onAttachFiles([file]);
    }
  };
  return (
    <form
      ref={composerRef}
      onSubmit={(event) => {
        if (canSubmit && primaryAction === "send") {
          onSubmit(event);
          return;
        }
        event.preventDefault();
        if (primaryAction === "queue") onQueue?.();
      }}
      onDragEnter={handleDragEnter}
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
      onPaste={handlePaste}
      data-vrcforge-composer-dropzone
      className={cn("relative chat-composer-shell shadow-none", questionPromptVisible && "rounded-2xl", dragActive && "ring-2 ring-primary/35")}
    >
      {paletteOpen ? (
        <div className="absolute bottom-full left-0 right-0 z-30 mb-2 max-h-72 overflow-y-auto rounded-xl border border-border bg-card p-1 shadow-panel" data-composer-command-palette>
          {paletteCommands.map((command, index) => (
            <button
              key={command.name}
              type="button"
              data-composer-slash-command={command.name}
              data-composer-action={command.action?.id}
              aria-pressed={command.action?.id === "plan" ? effectivePlanMode : command.action?.id === "orchestrator" ? effectiveAgentMode === "orchestrator" : undefined}
              data-composer-palette-item
              disabled={Boolean(command.action?.disabled)}
              className={cn("flex w-full min-w-0 items-center gap-3 rounded-lg px-3 py-2 text-left transition-colors hover:bg-muted", command.action?.disabled ? "opacity-60" : "", index === paletteIndex ? "bg-muted" : "")}
              onMouseEnter={() => setPaletteIndex(index)}
              onClick={() => {
                setActionMenuOpen(false);
                if (command.action) {
                  if (command.action.id === "plan") {
                    applyAgentMode(effectivePlanMode ? "execute" : "plan");
                    setPaletteDismissed(true);
                    if (!actionMenuOpen && input.startsWith("/plan")) setInput("");
                    return;
                  }
                  if (command.action.id === "orchestrator") {
                    applyAgentMode(effectiveAgentMode === "orchestrator" ? "execute" : "orchestrator");
                    setPaletteDismissed(true);
                    if (!actionMenuOpen && input.startsWith("/orchestrator")) setInput("");
                    return;
                  }
                  if (!actionMenuOpen && slashQuery !== null) setInput("");
                  if (command.action.id === "attach" && !command.action.disabled) {
                    fileInputRef.current?.click();
                  } else {
                    onAction?.(command.action.id);
                    if (command.action.id === "desktop") inputRef.current?.focus();
                  }
                  return;
                }
                setInput(`/${command.name} `);
              }}
            >
              <span className="shrink-0 text-muted-foreground">{command.action ? composerActionIcon(command.action.id) : <MessageSquare className="h-4 w-4" />}</span>
              {(command.action?.id === "plan" && effectivePlanMode) || (command.action?.id === "orchestrator" && effectiveAgentMode === "orchestrator") ? <Check className="h-4 w-4 shrink-0 text-primary" /> : null}
              <span className="grid min-w-0 flex-1 grid-cols-[minmax(0,auto)_minmax(0,1fr)] items-center gap-3"><span className="truncate text-sm font-medium">{slashMatches.length && !actionMenuOpen ? `/${command.name}` : (command.action?.label || command.name)}</span><span className="truncate text-right text-xs text-muted-foreground">{command.title}</span></span>
            </button>
          ))}
        </div>
      ) : null}
      <div className={cn(
        "transition-colors",
        questionPromptVisible ? "grid min-w-0 grid-cols-[auto_minmax(0,1fr)_auto_auto_auto_auto_auto] items-center gap-1 rounded-2xl border-0 bg-transparent p-1" : "chat-composer-frame",
        !questionPromptVisible && (dragActive ? "border-primary/50 bg-primary/5" : "border-border"),
        !questionPromptVisible && (compact ? "px-2.5 py-2" : "px-3 py-2.5"),
      )}>
        {attachments.length ? (
          <div className={questionPromptVisible ? "col-span-full row-start-1 min-w-0" : "mb-3"}>
            <AttachmentStrip attachments={attachments} onRemove={onRemoveAttachment} inComposer />
          </div>
        ) : null}
        {desktopDraft || (onRemoveUnityCapture && !questionPromptVisible) ? (
          <div className="mb-1 flex flex-wrap gap-x-2">
            {desktopDraft ? <ComposerToolLabel tool="desktop" data-composer-computer-use onClick={() => {
              setInput(editorInput);
              inputRef.current?.focus();
            }} /> : null}
            {onRemoveUnityCapture && !questionPromptVisible
              ? <ComposerToolLabel tool="screenshot" data-composer-unity-capture onClick={onRemoveUnityCapture} />
              : null}
          </div>
        ) : null}
        <ComposerLinkInput
          inputRef={inputRef}
          value={editorInput}
          suggestion={suggestion}
          onDismissSuggestion={onDismissInputSuggestion}
          onChange={(value) => { setPaletteDismissed(false); setInput(desktopDraft ? DESKTOP_DRAFT_PREFIX + value : value); }}
          className={cn(
            "w-full min-w-0 text-sm",
            questionPromptVisible && `col-start-2 ${questionInputRow}`,
          )}
          rows={1}
          placeholder={disabledReason || t(effectivePlanMode ? "composerAction.planPlaceholder" : effectiveAgentMode === "orchestrator" ? "composerAction.orchestratorPlaceholder" : "chat.inputPlaceholder")}
          onCompositionStart={onInputActivity}
          onKeyDown={(event) => {
            if (desktopDraft && !editorInput && event.key === "Backspace" && !event.nativeEvent.isComposing) {
              event.preventDefault();
              setInput("");
              return;
            }
            if (event.key === "Escape" && !paletteOpen) onDismissInputSuggestion?.();
            if (paletteOpen && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
              event.preventDefault();
              setPaletteIndex((current) => event.key === "ArrowDown"
                ? (current + 1) % Math.max(1, paletteCommands.length)
                : (current - 1 + paletteCommands.length) % Math.max(1, paletteCommands.length));
              return;
            }
            if (paletteOpen && event.key === "Escape") {
              event.preventDefault();
              setActionMenuOpen(false);
              setPaletteDismissed(true);
              return;
            }
            if (paletteOpen && event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
              const command = paletteCommands[paletteIndex];
              if (command && !command.action?.disabled) {
                event.preventDefault();
                if (command.action) {
                  setActionMenuOpen(false);
                  if (command.action.id === "plan") {
                    applyAgentMode(effectivePlanMode ? "execute" : "plan");
                    setPaletteDismissed(true);
                    if (!actionMenuOpen && input.startsWith("/plan")) setInput("");
                    return;
                  }
                  if (command.action.id === "orchestrator") {
                    applyAgentMode(effectiveAgentMode === "orchestrator" ? "execute" : "orchestrator");
                    setPaletteDismissed(true);
                    if (!actionMenuOpen && input.startsWith("/orchestrator")) setInput("");
                    return;
                  }
                  if (!actionMenuOpen && slashQuery !== null) setInput("");
                  if (command.action.id === "attach") fileInputRef.current?.click();
                  else onAction?.(command.action.id);
                } else setInput(`/${command.name} `);
                return;
              }
            }
            if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault();
              if (!canSubmit) return;
              if (!sending) {
                onSubmit();
              } else if (queueAllowed) {
                const modified = event.ctrlKey || event.metaKey;
                const steer = runningEnterAction === "steer" ? !modified : modified;
                if (steer) (onSteerNow || onSubmit)();
                else onQueue?.();
              }
            }
          }}
        />
        <div className={cn(
          "min-w-0 items-center",
          questionPromptVisible
            ? "contents"
            : wideToolbar
              ? "mt-1.5 grid grid-cols-[auto_minmax(0,1fr)_auto] gap-x-3 gap-y-1.5"
              : "mt-1.5 grid grid-cols-[minmax(0,1fr)_auto] gap-x-3 gap-y-1.5",
        )}>
          <div className={cn(
            "flex min-w-0 items-center gap-2",
            questionPromptVisible ? "contents" : "col-start-1 row-start-1",
          )}>
            <input
              ref={fileInputRef}
              type="file"
              multiple
              className="hidden"
              onChange={(event) => {
                onAttachFiles?.(event.currentTarget.files);
                event.currentTarget.value = "";
              }}
            />
            <button
              type="button"
              className={cn(
                "flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:opacity-50",
                questionPromptVisible ? `col-start-1 ${questionInputRow}` : "-ml-1",
              )}
              onClick={() => setActionMenuOpen((open) => !open)}
              aria-label={t("composerAction.addContext")}
              data-app-tooltip={t("composerAction.addContext")}
              data-composer-action-menu
            >
              <Plus className="h-4 w-4" />
            </button>
            {actionMenuOpen ? <div className="fixed inset-0 z-20" onClick={() => setActionMenuOpen(false)} /> : null}
            {effectivePlanMode ? (
              <ComposerToolLabel
                tool="plan"
                data-composer-plan-mode
                aria-pressed="true"
                aria-label={t("composerAction.planDisable")}
                data-app-tooltip={t("composerAction.planDisable")}
                className={cn("shrink-0 self-center", questionPromptVisible && `col-start-3 ${questionInputRow}`)}
                onClick={() => applyAgentMode("execute")}
              />
            ) : null}
            {!questionPromptVisible && !editing && (onAgentModeChange || onPlanModeChange) ? (
              <div className="relative shrink-0">
                <button
                  type="button"
                  className={cn(
                    "flex h-8 min-w-0 items-center gap-1.5 rounded-md px-2 text-xs font-medium transition-colors hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                    effectiveAgentMode === "orchestrator"
                      ? "bg-primary/10 text-primary hover:bg-primary/15"
                      : effectivePlanMode
                        ? "text-primary"
                        : "text-muted-foreground hover:text-foreground",
                  )}
                  onClick={() => setAgentModeMenuOpen((open) => !open)}
                  aria-haspopup="menu"
                  aria-expanded={agentModeMenuOpen}
                  data-app-tooltip={t("composerAction.modeLabel")}
                  data-composer-agent-mode-trigger
                  data-agent-mode={effectiveAgentMode}
                >
                  {effectiveAgentMode === "orchestrator" ? (
                    <Network className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  ) : effectivePlanMode ? (
                    <ClipboardList className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  ) : (
                    <Play className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  )}
                  <span className="truncate">{t(currentAgentModeMeta.labelKey)}</span>
                  <ChevronDown className="h-3 w-3 shrink-0 opacity-75" aria-hidden="true" />
                </button>
                {agentModeMenuOpen ? <div className="fixed inset-0 z-20" onClick={() => setAgentModeMenuOpen(false)} /> : null}
                {agentModeMenuOpen ? (
                  <div
                    role="menu"
                    aria-label={t("composerAction.modeLabel")}
                    data-composer-agent-mode-menu
                    className="absolute bottom-10 left-0 z-30 w-72 rounded-lg border border-border bg-card p-1.5 shadow-panel"
                  >
                    {AGENT_MODES.map((mode) => (
                      <button
                        key={mode.value}
                        type="button"
                        role="menuitemradio"
                        aria-checked={effectiveAgentMode === mode.value}
                        data-composer-agent-mode-option={mode.value}
                        className={cn(
                          "flex w-full items-start gap-2 rounded-md px-2.5 py-2 text-left text-sm transition-colors hover:bg-muted",
                          effectiveAgentMode === mode.value && "bg-muted",
                        )}
                        onClick={() => {
                          setAgentModeMenuOpen(false);
                          if (mode.value !== effectiveAgentMode) {
                            applyAgentMode(mode.value);
                          }
                        }}
                      >
                        <Check className={cn("mt-0.5 h-4 w-4 shrink-0 text-primary", effectiveAgentMode === mode.value ? "opacity-100" : "opacity-0")} />
                        <span className="min-w-0">
                          <span className="block font-medium text-foreground">{t(mode.labelKey)}</span>
                          <span className="block text-xs text-muted-foreground">{t(mode.descriptionKey)}</span>
                        </span>
                      </button>
                    ))}
                  </div>
                ) : null}
              </div>
            ) : null}
            {effectiveAgentMode === "orchestrator" && !questionPromptVisible && !editing && onSubAgentRouteChange ? (
              <SubAgentRoutePicker
                route={subAgentRoute}
                onChange={onSubAgentRouteChange}
                endpoint={subAgentRouteEndpoint || providerReasoningEndpoint}
                mainProvider={mainProvider}
                mainModel={model || ""}
                credentialFingerprint={providerReasoningCredentialFingerprint}
                savedProviderBaseUrls={savedProviderBaseUrls}
                compact={!wideToolbar}
              />
            ) : null}
            <div className={questionPromptVisible ? `static col-start-5 ${questionInputRow}` : "relative"}>
              <button
                type="button"
                className={cn(
                  "flex h-8 min-w-0 max-w-full items-center gap-2 rounded-md px-2 text-sm transition-colors",
                  currentModeVisual.textClass,
                  currentModeVisual.hoverClass,
                  questionPromptVisible && "h-8 w-8 justify-center px-0",
                )}
                data-app-tooltip={executionModeLabel(currentMode)}
                onClick={() => setModeMenuOpen((open) => !open)}
              >
                {currentModeVisual.tier === "full"
                  ? <ShieldAlert className="h-4 w-4 shrink-0" />
                  : <Shield className="h-4 w-4 shrink-0" />}
                <span className={questionPromptVisible ? "sr-only" : "truncate"}>{executionModeLabel(currentMode)}</span>
                <ChevronDown className={cn("h-3.5 w-3.5 shrink-0", questionPromptVisible && "hidden")} />
              </button>
              {modeMenuOpen ? <div className="fixed inset-0 z-20" onClick={() => setModeMenuOpen(false)} /> : null}
              {modeMenuOpen ? (
                <div className={cn("absolute bottom-10 z-30 w-72 rounded-lg border border-border bg-card p-1.5 shadow-panel", questionPromptVisible ? "right-0" : "left-0")}>
                  {EXECUTION_MODES.map((mode) => {
                    const modeVisual = permissionVisualState(undefined, mode.value);
                    return (
                      <button
                        key={mode.value}
                        type="button"
                        className={cn(
                          "flex w-full items-start gap-2 rounded-md px-2.5 py-2 text-left text-sm transition-colors",
                          modeVisual.hoverClass,
                          currentMode === mode.value ? "bg-muted" : "",
                        )}
                        onClick={() => {
                          setModeMenuOpen(false);
                          if (mode.value !== currentMode) {
                            onSwitchMode(mode.value);
                          }
                        }}
                      >
                        <Check className={cn("mt-0.5 h-4 w-4 shrink-0", currentMode === mode.value ? modeVisual.textClass : "opacity-0")} />
                        <span className="min-w-0">
                          <span className={cn("block font-medium", modeVisual.textClass)}>
                            {t(mode.labelKey)}
                          </span>
                          <span className="block text-xs text-muted-foreground">{t(mode.descriptionKey)}</span>
                        </span>
                      </button>
                    );
                  })}
                </div>
              ) : null}
            </div>
            {!editing && goalEndpoint && activeGoal ? (
              <span
                className={cn(
                  "flex h-8 items-center gap-1.5 rounded-md px-2 text-sm text-muted-foreground",
                  questionPromptVisible ? "hidden" : "",
                )}
                data-composer-goal
              >
                <Target className="h-4 w-4 shrink-0" />
                <span>{t("goal.managementTitle", "Goals")}</span>
              </span>
            ) : null}
          </div>
          <div className={cn(
            "flex shrink-0 items-center gap-2",
            questionPromptVisible ? "contents" : wideToolbar ? "col-start-3 row-start-1" : "col-start-2 row-start-1",
          )}>
            <ContextUsageMeter usage={contextUsage} developerOptionsEnabled={developerOptionsEnabled}
              className={questionPromptVisible ? `col-start-6 ${questionInputRow}` : ""} />
            {editing && !sending ? (
              <>
                <Button type="button" variant="outline" className="rounded-md" onClick={onCancelEdit} data-app-tooltip={t("chat.cancelEdit")}>
                  {t("chat.cancelEdit")}
                </Button>
                <Button className="rounded-md" disabled={!canSubmit} type="submit" data-app-tooltip={t("chat.saveEdit")} aria-label={t("chat.saveEdit")}>
                  {t("chat.saveEdit")}
                </Button>
              </>
            ) : (
              <Button
                size="icon" className={cn("rounded-full", questionPromptVisible && `col-start-7 ${questionInputRow}`)}
                disabled={primaryAction === "stop" ? stopDisabled : !canSubmit}
                type={primaryAction === "stop" ? "button" : "submit"}
                onClick={primaryAction === "stop" ? onStop : undefined}
                data-app-tooltip={primaryActionLabel}
                aria-label={primaryActionLabel}
                data-composer-primary-action={primaryAction}
                data-composer-stop={primaryAction === "stop" ? true : undefined}
                data-composer-queue={primaryAction === "queue" ? true : undefined}
                data-composer-send={primaryAction === "send" ? true : undefined}
              >
                {primaryAction === "stop" ? <Square className="h-3.5 w-3.5 fill-current" /> : <ArrowUp className="h-4 w-4" />}
              </Button>
            )}
          </div>
          {modelName ? (
            <div className={cn(
              "flex min-w-0 items-center gap-x-3 gap-y-1 px-1",
              questionPromptVisible
                ? `col-start-4 ${questionInputRow} max-w-[min(28vw,16rem)] flex-nowrap whitespace-nowrap`
                : wideToolbar
                  ? "col-start-2 row-start-1 flex-nowrap justify-end whitespace-nowrap"
                  : "col-span-2 col-start-1 row-start-2 flex-wrap",
            )}>
              {onOpenModelSettings ? (
                <button type="button" onClick={onOpenModelSettings} data-app-tooltip={modelName} aria-label={t("provider.changeModel", { model: modelName })}
                  className="min-w-0 truncate rounded-md px-1 text-sm text-muted-foreground hover:bg-muted/60 focus-visible:ring-1 focus-visible:ring-ring">
                  {modelName}
                </button>
              ) : <span data-app-tooltip={modelName} className="min-w-0 truncate text-sm text-muted-foreground">{modelName}</span>}
              {providerReasoningEndpoint && onProviderReasoningActivated ? (
                <ChatGptOAuthComposerReasoningControl
                  key={JSON.stringify([providerReasoningEndpoint, providerReasoningCredentialFingerprint, model])}
                  endpoint={providerReasoningEndpoint}
                  model={model || ""}
                  credentialFingerprint={providerReasoningCredentialFingerprint}
                  thinkingLevel={providerReasoningLevel || ""}
                  disabled={editing}
                  onActivated={onProviderReasoningActivated}
                />
              ) : null}
            </div>
          ) : null}
        </div>
      </div>
    </form>
  );
}



export function ContextUsageMeter({ usage, className = "", developerOptionsEnabled = false }: {
  usage?: ContextUsage; className?: string; developerOptionsEnabled?: boolean;
}) {
  const estimated = usage?.source === "compaction_estimate";
  const measured = usage?.source === "provider_usage" && usage.exact;
  const hasUsage = measured || estimated;
  const knownRatio = usage?.limitKnown && hasUsage;
  const progress = knownRatio ? Math.min(1, Math.max(0, usage.ratio)) * 100 : 0;
  const percent = Math.round(progress);
  const usageTone = !knownRatio ? "unknown" : percent >= 90 ? "high" : percent >= 60 ? "medium" : "low";
  const percentLabel = knownRatio
    ? i18n.t(estimated ? "chat.contextMeterEstimatedPercent" : "chat.contextMeterPercentUsed", { percent })
    : i18n.t(hasUsage ? "chat.contextLimitUnknown" : "chat.contextMeterNoUsageYet");
  const tokenDetail = i18n.t("chat.contextMeterTokenDetail", {
    used: hasUsage ? `${estimated ? "≈" : ""}${formatCount(usage.used)}` : "—",
    limit: usage?.limitKnown ? formatCount(usage.limit) : "—",
  });
  const cacheRatio = usage?.cacheHitRatio;
  const cacheKnown = usage?.cacheUsageStatus === "complete" && typeof cacheRatio === "number"
    && Number.isFinite(cacheRatio) && cacheRatio >= 0 && cacheRatio <= 1;
  const cacheDetail = cacheKnown
    ? i18n.t("chat.contextCacheHitRate", { percent: Number((cacheRatio * 100).toFixed(2)) })
    : i18n.t(usage?.cacheUsageStatus === "incomplete" || usage?.cacheUsageStatus === "complete"
      ? "chat.contextCacheHitRateIncomplete" : "chat.contextCacheHitRateUnknown");
  const cacheStats = developerOptionsEnabled ? usage?.cacheStats : undefined;
  const cacheWindowRate = (window?: AgentContextUsageCacheStatsWindow) => {
    if (!window || !Number.isFinite(window.inputTokens) || window.inputTokens <= 0
      || !Number.isFinite(window.cacheReadTokens) || window.cacheReadTokens < 0 || window.cacheReadTokens > window.inputTokens
      || !Number.isInteger(window.requestCount) || window.requestCount < 0
      || !Number.isInteger(window.coveredRequestCount) || window.coveredRequestCount < 0
      || window.coveredRequestCount > window.requestCount || window.coveredRequestCount === 0) return undefined;
    return { ratio: window.cacheReadTokens / window.inputTokens, covered: window.coveredRequestCount, requests: window.requestCount };
  };
  const steadyCache = cacheWindowRate(cacheStats?.steady);
  const recentCache = cacheWindowRate(cacheStats?.recent);
  const formatCachePercent = (ratio: number) => Number((ratio * 100).toFixed(2));
  const cacheRequests = Array.isArray(cacheStats?.requests) ? cacheStats.requests : [];
  const steadyLabel = steadyCache
    ? steadyCache.covered === steadyCache.requests
      ? i18n.t("chat.contextCacheSteadyHitRate", { percent: formatCachePercent(steadyCache.ratio) })
      : i18n.t("chat.contextCacheSteadyHitRatePartial", {
        percent: formatCachePercent(steadyCache.ratio), covered: steadyCache.covered, requests: steadyCache.requests,
      })
    : i18n.t(cacheStats ? "chat.contextCacheSteadyHitRateIncomplete" : "chat.contextCacheSteadyHitRateUnknown");
  const steadyPercent = steadyCache ? `${formatCachePercent(steadyCache.ratio)}%` : "—";
  const requestDetails = cacheStats ? (() => {
    const known = cacheRequests.filter((request) => Number.isFinite(request.inputTokens) && request.inputTokens !== null
      && request.inputTokens > 0 && Number.isFinite(request.cacheReadTokens) && request.cacheReadTokens !== null
      && request.cacheReadTokens >= 0 && request.cacheReadTokens <= request.inputTokens);
    const inputTokens = known.reduce((total, request) => total + request.inputTokens!, 0);
    const cacheReadTokens = known.reduce((total, request) => total + request.cacheReadTokens!, 0);
    const currentRate = inputTokens > 0 ? cacheReadTokens / inputTokens : undefined;
    const currentTurn = currentRate === undefined
      ? i18n.t("chat.contextCacheCurrentTurnUnknown")
      : i18n.t("chat.contextCacheCurrentTurnRate", {
        percent: formatCachePercent(currentRate), covered: known.length, requests: cacheRequests.length,
      });
    const recentLabel = recentCache
      ? recentCache.covered === recentCache.requests
        ? i18n.t("chat.contextCacheRecentHitRate", { percent: formatCachePercent(recentCache.ratio) })
        : i18n.t("chat.contextCacheRecentHitRatePartial", {
          percent: formatCachePercent(recentCache.ratio), covered: recentCache.covered, requests: recentCache.requests,
        })
      : i18n.t("chat.contextCacheRecentHitRateUnknown");
    const rows = cacheRequests.map((request) => {
      const valid = Number.isFinite(request.inputTokens) && request.inputTokens !== null && request.inputTokens > 0
        && Number.isFinite(request.cacheReadTokens) && request.cacheReadTokens !== null
        && request.cacheReadTokens >= 0 && request.cacheReadTokens <= request.inputTokens;
      return i18n.t("chat.contextCacheRequestRate", {
        ordinal: Number.isInteger(request.ordinal) ? request.ordinal : "?",
        percent: valid ? `${formatCachePercent(request.cacheReadTokens! / request.inputTokens!)}%` : i18n.t("chat.contextCacheUnknownValue"),
      });
    });
    return [recentLabel, currentTurn, ...rows];
  })() : [];
  const accessibleLabel = [
    usage?.previousTurn ? `${percentLabel} (${i18n.t("chat.contextMeterPreviousTurn")})` : percentLabel,
    tokenDetail,
    cacheDetail,
    ...(cacheStats ? [steadyLabel] : []),
    ...requestDetails,
  ].join("\n");
  return (
    <div
      className={cn("flex h-8 shrink-0 items-center justify-center gap-1.5 rounded-md px-1 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring", className)}
      tabIndex={0}
      aria-label={accessibleLabel}
      data-app-tooltip={accessibleLabel}
      data-app-tooltip-heading={i18n.t("chat.contextMeterTitle")}
      data-context-meter="true"
      data-context-percent={knownRatio ? String(percent) : "unknown"}
      data-cache-hit-percent={steadyCache ? String(formatCachePercent(steadyCache.ratio)) : "unknown"}
    >
      <svg
        aria-hidden="true"
        className={cn("h-5 w-5 shrink-0", usageTone === "low" && "text-primary", usageTone === "high" && "text-destructive", usageTone === "medium" && "text-warning")}
        viewBox="0 0 20 20"
        fill="none"
        strokeWidth={2.5}
        data-context-segment={usageTone}
      >
        <circle cx="10" cy="10" r="7.5" className="stroke-muted-foreground/35" />
        {progress > 0 ? (
          <circle cx="10" cy="10" r="7.5" pathLength={100} className="stroke-current"
            strokeDasharray={`${progress} 100`} strokeLinecap="round" transform="rotate(-90 10 10)" data-context-value />
        ) : null}
      </svg>
      {cacheStats ? <span className="text-xs tabular-nums text-muted-foreground" data-cache-hit-badge aria-hidden="true">{steadyPercent}</span> : null}
    </div>
  );
}


function SelectedTextQuoteChip({
  attachments,
  onRemove,
}: {
  attachments: ChatAttachment[];
  onRemove?: (id: string) => void;
}) {
  const { t } = useTranslation();
  const selectedPreview = attachments.map((attachment) => attachment.text || "").filter(Boolean).join("\n\n");
  const removeSelectedText = () => {
    attachments.forEach((attachment) => onRemove?.(attachment.id));
  };
  return (
    <div
      className="inline-flex min-w-0 max-w-full items-center gap-2 rounded-full border border-border/70 bg-background/75 px-2 py-1 text-xs text-foreground shadow-sm"
      data-composer-selected-text-chip
    >
      <SelectedTextHoverPreview text={selectedPreview}>
        <span
          className="flex min-w-0 max-w-full cursor-default items-center gap-2 overflow-hidden"
          data-composer-selected-text-trigger
        >
          <MessageSquare className="h-4 w-4 shrink-0 text-muted-foreground" />
          <span className="min-w-0 flex-1 truncate whitespace-nowrap">
            {t("attachments.selectedText", { count: attachments.length })}
          </span>
        </span>
      </SelectedTextHoverPreview>
      {onRemove ? (
        <button
          type="button"
          className="shrink-0 rounded p-0.5 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
          onClick={removeSelectedText}
          data-app-tooltip={t("attachments.remove")}
          aria-label={t("attachments.remove")}
          data-composer-selected-text-remove
        >
          <X className="h-3.5 w-3.5" />
        </button>
      ) : null}
    </div>
  );
}

function SelectedTextHoverPreview({ text, children }: { text: string; children: ReactNode }) {
  const anchorRef = useRef<HTMLSpanElement | null>(null);
  const [position, setPosition] = useState<{ left: number; top: number; below: boolean; maxHeight: number } | null>(null);
  const preview = text.trim();
  if (!preview) return <>{children}</>;
  const updatePosition = () => {
    const rect = anchorRef.current?.getBoundingClientRect();
    if (!rect) return;
    const maxWidth = Math.min(512, Math.max(0, window.innerWidth - 16));
    const left = Math.min(Math.max(8, rect.left), Math.max(8, window.innerWidth - maxWidth - 8));
    const above = Math.max(0, rect.top - 16);
    const belowSpace = Math.max(0, window.innerHeight - rect.bottom - 16);
    const below = above < Math.min(288, window.innerHeight / 2) && belowSpace > above;
    setPosition({ left, top: below ? rect.bottom : rect.top, below,
      maxHeight: Math.min(288, window.innerHeight / 2, below ? belowSpace : above) });
  };
  return (
    <span ref={anchorRef} className="relative inline-flex min-w-0 max-w-full" onMouseEnter={updatePosition} onMouseLeave={() => setPosition(null)} onFocus={updatePosition}>
      {children}
      {position ? (
        <span
          className="fixed z-popover w-[min(32rem,calc(100vw-1rem))] max-w-[calc(100vw-1rem)]"
          style={{ left: position.left, top: position.top, transform: position.below ? undefined : "translateY(-100%)",
            paddingTop: position.below ? 8 : 0, paddingBottom: position.below ? 0 : 8 }}
        >
          {/* Padding bridges the hover gap; the text stays read-only but accepts scrolling. */}
          <span
            className="block overflow-y-auto overscroll-contain whitespace-pre-wrap break-words rounded-lg border border-border bg-card px-3 py-2 text-sm leading-relaxed text-foreground shadow-panel"
            style={{ maxHeight: position.maxHeight }}
            aria-hidden="true"
          >
            {preview}
          </span>
        </span>
      ) : null}
    </span>
  );
}



export function AttachmentStrip({
  attachments,
  onRemove,
  compact = false,
  inComposer = false,
}: {
  attachments: ChatAttachment[];
  onRemove?: (id: string) => void;
  compact?: boolean;
  inComposer?: boolean;
}) {
  const { t } = useTranslation();
  if (!attachments.length) {
    return null;
  }
  return (
    <div className={cn("flex min-w-0 flex-wrap gap-2", compact && "mt-2", inComposer && "items-start")}>
      {attachments.map((attachment, index) => {
        const isSelectedText = isSelectedTextAttachment(attachment);
        if (inComposer && isSelectedText) {
          const previous = attachments[index - 1];
          if (previous && isSelectedTextAttachment(previous)) return null;
          let end = index + 1;
          while (end < attachments.length && isSelectedTextAttachment(attachments[end])) end++;
          return <SelectedTextQuoteChip key={attachment.id} attachments={attachments.slice(index, end)} onRemove={onRemove} />;
        }
        const isImage = Boolean(attachment.dataUrl && attachment.type.startsWith("image/"));
        const useCompactCard = compact || (inComposer && !isImage);
        if (!useCompactCard) {
          const isVaultFile = attachment.payloadKind === "vault_file" || Boolean(attachment.vaultPayloadHash);
          const metadataOnly = attachment.payloadKind === "metadata"
            || (attachment.payloadKind === "data_url" && !isImage);
          const capabilityReason = attachment.error || (metadataOnly ? t("attachments.metadataOnly") : "");
          const extension = attachmentExtension(attachment, t("attachments.fileTypeFallback"));
          const selectedPreview = isSelectedText ? (attachment.text || "").trim().slice(0, 260) : "";
          const attachmentCard = (
            <div
              className={cn(
                "group relative rounded-xl border border-border text-foreground shadow-sm",
                isSelectedText ? "overflow-visible bg-background/75" : "overflow-hidden bg-background",
                isImage ? "h-28 w-28" : "h-[72px] w-[220px]",
                isSelectedText && "h-auto min-h-10 w-auto max-w-full rounded-full px-3 py-2",
              )}
              data-app-tooltip={isSelectedText ? undefined : `${attachment.name} · ${formatAttachmentSize(attachment.size)}${capabilityReason ? ` · ${capabilityReason}` : ""}`}
            >
              {isImage && attachment.dataUrl ? (
                <img src={attachment.dataUrl} alt={attachment.name} className="h-full w-full object-cover" />
              ) : isSelectedText ? (
                <div className="flex min-w-0 items-center gap-2 text-xs">
                  <MessageSquare className="h-4 w-4 shrink-0 text-muted-foreground" />
                  <span className="min-w-0 max-w-[220px] truncate">{t("attachments.selectedText", { count: 1 })}</span>
                </div>
              ) : (
                <div className="flex h-full min-w-0 items-center gap-3 px-3">
                  <div className="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl bg-muted">
                    <Archive className="h-5 w-5 text-muted-foreground" />
                  </div>
                  <div className="min-w-0 flex-1">
                    <div className="truncate text-sm font-medium">{attachment.name}</div>
                    <div className="mt-0.5 flex items-center gap-2 text-xs uppercase text-muted-foreground">
                      <span>{extension}</span>
                      {capabilityReason ? <span data-attachment-capability className="truncate normal-case text-warning" data-app-tooltip={capabilityReason}>{capabilityReason}</span> : null}
                      {isVaultFile ? <span className="normal-case text-info">{t("attachments.vaultStored")}</span> : null}
                    </div>
                  </div>
                </div>
              )}
              {onRemove ? (
                <button
                  type="button"
                  className={cn(
                    "absolute right-2 top-2 flex h-6 w-6 items-center justify-center rounded-full transition-colors",
                    isImage ? "bg-foreground text-background hover:bg-foreground/85" : "bg-foreground text-background hover:bg-foreground/85",
                    isSelectedText && "static ml-2 inline-flex align-middle",
                  )}
                  onClick={() => onRemove(attachment.id)}
                  data-app-tooltip={isSelectedText ? undefined : t("attachments.remove")}
                  aria-label={t("attachments.remove")}
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              ) : null}
            </div>
          );
          return isSelectedText && selectedPreview
            ? <SelectedTextHoverPreview key={attachment.id} text={attachment.text || ""}>{attachmentCard}</SelectedTextHoverPreview>
            : <Fragment key={attachment.id}>{attachmentCard}</Fragment>;
        }
        const isVaultFile = attachment.payloadKind === "vault_file" || Boolean(attachment.vaultPayloadHash);
        const metadataOnly = attachment.payloadKind === "metadata"
          || (attachment.payloadKind === "data_url" && !attachment.type.toLowerCase().startsWith("image/"));
        const capabilityReason = attachment.error || (metadataOnly ? t("attachments.metadataOnly") : "");
        const selectedPreview = isSelectedText ? (attachment.text || "").trim().slice(0, 260) : "";
        const attachmentCard = (
          <div
            className={cn("group relative flex max-w-full min-w-0 items-center gap-2 rounded-md border border-border/70 px-2 py-1 text-xs text-foreground shadow-sm", isSelectedText ? "rounded-full bg-background/75" : "bg-background/75")}
            data-app-tooltip={isSelectedText ? undefined : `${attachment.name} · ${formatAttachmentSize(attachment.size)}${capabilityReason ? ` · ${capabilityReason}` : ""}`}
          >
            {attachment.dataUrl && attachment.type.startsWith("image/") ? (
              <img src={attachment.dataUrl} alt="" className="h-8 w-8 shrink-0 rounded object-cover" />
            ) : isSelectedText ? (
              <MessageSquare className="h-4 w-4 shrink-0 text-muted-foreground" />
            ) : (
              <Archive className="h-4 w-4 shrink-0 text-muted-foreground" />
            )}
            <span className="min-w-0 max-w-[220px] truncate">{isSelectedText ? t("attachments.selectedText", { count: 1 }) : attachment.name}</span>
            {!isSelectedText ? <span className="shrink-0 text-muted-foreground">{formatAttachmentSize(attachment.size)}</span> : null}
            {capabilityReason ? <span data-attachment-capability className="max-w-[260px] truncate text-warning" data-app-tooltip={capabilityReason}>{capabilityReason}</span> : null}
            {isVaultFile ? <span className="shrink-0 text-info">{t("attachments.vaultStored")}</span> : null}
            {onRemove ? (
              <button
                type="button"
                className="shrink-0 rounded p-0.5 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
                onClick={() => onRemove(attachment.id)}
                data-app-tooltip={isSelectedText ? undefined : t("attachments.remove")}
                aria-label={t("attachments.remove")}
              >
                <X className="h-3.5 w-3.5" />
              </button>
            ) : null}
          </div>
        );
        return isSelectedText && selectedPreview
          ? <SelectedTextHoverPreview key={attachment.id} text={attachment.text || ""}>{attachmentCard}</SelectedTextHoverPreview>
          : <Fragment key={attachment.id}>{attachmentCard}</Fragment>;
      })}
    </div>
  );
}

function attachmentExtension(attachment: ChatAttachment, fallback: string): string {
  const namePart = attachment.name.includes(".") ? attachment.name.split(".").pop() || "" : "";
  if (namePart) {
    return namePart.slice(0, 8);
  }
  const typePart = attachment.type.includes("/") ? attachment.type.split("/").pop() || "" : attachment.type;
  return (typePart || fallback).slice(0, 10);
}
