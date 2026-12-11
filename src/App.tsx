import { projectDiscoveryState } from "./lib/project-discovery-state";
import { useDeepLinkNavigation } from "./hooks/use-deep-link-navigation";
import { chatDeepLink, ChatLinkTitlesContext, OpenChatLinkContext } from "./lib/chat-deep-link";
import { agentRelaySource, displayedUserMessageText, goalRunTrigger, isAgentRelayInput, replayInputIdentity } from "./lib/chat-relay-presentation";
import { conversationQuoteFromSelection, dismissConversationQuoteOnOutsidePointerDown } from "./lib/chat-selection-quote";
import { hasRecentConnectorSelfTest } from "./lib/connector-verification";
import { invoke, isTauri } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import {
  Camera,
  Copy,
  FileText,
  GitBranch,
  ListChecks,
  MoreHorizontal,
  Monitor,
  MousePointer2,
  Paperclip,
  RotateCcw,
  Search,
  Send,
  Square,
} from "lucide-react";
import { useTranslation } from "react-i18next";
import i18n, { setLocale, type LocaleCode } from "./i18n";
import {
  FormEvent,
  PointerEvent as ReactPointerEvent,
  type ReactNode,
  Suspense,
  lazy,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { PendingApprovalsStrip } from "./components/approvals/pending-approvals-strip";
import { ChatWorkspace } from "./components/chat/chat-workspace";
import type { TranscriptViewportHandle } from "./components/chat/chat-transcript-viewport";
import { ChatToolEndpoint } from "./components/chat/chat-tool-detail";
import { readChatDialogueForCopy } from "./hooks/use-chat-history-timeline";
const DoctorWorkspace = lazy(() =>
  import("./components/doctor/doctor-workspace").then((module) => ({ default: module.DoctorWorkspace })),
);
const CheckpointWorkspace = lazy(() =>
  import("./components/checkpoints/checkpoint-workspace").then((module) => ({ default: module.CheckpointWorkspace })),
);
import { RecoveryAttentionBanner } from "./components/checkpoints/recovery-attention-banner";
import type { ModelSettingsPanel } from "./components/settings/settings-workspace";
const SettingsWorkspace = lazy(() =>
  import("./components/settings/settings-workspace").then((module) => ({ default: module.SettingsWorkspace })),
);
const ChatImagePreview = lazy(() =>
  import("./components/chat/chat-image-preview").then((module) => ({ default: module.ChatImagePreview })),
);
import { LayoutSplitter } from "./components/workspace/layout-splitter";
import { SidebarHoverDrawer } from "./components/workspace/sidebar-hover-drawer";
import { WorkspaceHeader } from "./components/workspace/workspace-header";
import { DesktopTitlebar } from "./components/workspace/desktop-titlebar";
import { ComputerUseActivitySurface } from "./components/runtime/computer-use-activity-surface";
import type { SettingsSearchSelection } from "./lib/settings-search";
import { SidebarMenus } from "./components/sidebar/sidebar-menus";
import { TransientFailureToast } from "./components/ui/transient-failure-toast";
import { WorkspacePanelLoadingFallback } from "./components/ui/workspace-panel-loading";
import { AppTooltipLayer } from "./components/ui/app-tooltip";
import { TextEditContextMenu } from "./components/common/text-edit-context-menu";
const OnboardingOverlay = lazy(() =>
  import("./components/onboarding/onboarding-overlay").then((module) => ({ default: module.OnboardingOverlay })),
);
const ExternalSetupTour = lazy(() =>
  import("./components/onboarding/external-setup-tour").then((module) => ({ default: module.ExternalSetupTour })),
);
const ProviderSetupTour = lazy(() =>
  import("./components/onboarding/provider-setup-tour").then((module) => ({ default: module.ProviderSetupTour })),
);
const OnboardingLanguageGate = lazy(() =>
  import("./components/onboarding/onboarding-language-gate").then((module) => ({ default: module.OnboardingLanguageGate })),
);
import {
  persistOnboardingLanguageGateCompletion,
  readOnboardingStoredState,
  resolveOnboardingLaunchState,
} from "./components/onboarding/onboarding-language-gate-state";
const ProjectPickerModal = lazy(() =>
  import("./components/project/project-picker-modal").then((module) => ({ default: module.ProjectPickerModal })),
);
import type { ChatThread, ProjectType } from "./lib/chat-types";
import { normalizeSubAgentRoute, resolveAgentMode } from "./lib/agent-mode";
const SkillsWorkspace = lazy(() =>
  import("./components/skills/skills-workspace").then((module) => ({ default: module.SkillsWorkspace })),
);
import { VskOpenDialog } from "./components/skills/vsk-open-dialog";
const SubAgentPanel = lazy(() =>
  import("./components/subagents/sub-agent-panel").then((module) => ({ default: module.SubAgentPanel })),
);
import { SubAgentSidebar } from "./components/subagents/sub-agent-sidebar";
import type { SubAgentTimelineCache } from "./components/subagents/sub-agent-conversation";
import { type UserAttachmentSource } from "./components/runtime/project-workbench-sections";
import { useApprovalExecution } from "./hooks/use-approval-execution";
import { useAppUpdate } from "./hooks/use-app-update";
const AppUpdatePopup = lazy(() =>
  import("./components/ui/app-update-popup").then((module) => ({ default: module.AppUpdatePopup })),
);
import { hasTauriInternals } from "./lib/api/http";
import type { AppUpdatePromptState, AppUpdateResult } from "./lib/api/app-update";
import { useCheckpointWorkspaceController } from "./hooks/use-checkpoint-workspace-controller";
import { useChatRunController, type QueuedTurn } from "./hooks/use-chat-run-controller";
import { useChatSessions } from "./hooks/use-chat-sessions";
import { useComposerDraft } from "./hooks/use-composer-draft";
import { chatInputPredictionOwner, clearInputPredictionCache, predictionTurnForChat } from "./hooks/use-chat-input-prediction";
import { cancelOwnerPrediction, isCurrentPredictionGeneration, predictionActivityTime, releasePredictionEndpoint, scheduleInputPrediction } from "./lib/input-prediction-scheduler";
import { useConversationScroll } from "./hooks/use-conversation-scroll";
import { useContextCompactionController } from "./hooks/use-context-compaction-controller";
import { useDoctorFixController } from "./hooks/use-doctor-fix-controller";
import { useDoctorStartupPrompt } from "./hooks/use-doctor-startup-prompt";
import { useBackgroundGoalRuns } from "./hooks/use-background-goal-runs";
import { useTaskbarUnreadBadge } from "./hooks/use-taskbar-unread-badge";
import { parseGoalWakeDirective } from "./hooks/use-goal-wake";
import { projectDeleteDialogMode, useProjectManagement } from "./hooks/use-project-management";
import { useProviderSettings } from "./hooks/use-provider-settings";
import { useRuntimeWorkspace } from "./hooks/use-runtime-workspace";
import { useScopedUnityReadiness } from "./hooks/use-scoped-unity-readiness";
import { activeRuntimeTodoIds } from "./lib/runtime-todo-activity";
import { projectAgentQuestionContinuation, questionContinuationCancelTarget, questionContinuationDisplay, questionContinuationStatus, runtimeContinuationKey, type RuntimeTurnEvent, useQuestionContinuationActivity, useRuntimeTurnContinuationDelivery } from "./hooks/use-runtime-turn-continuation";
import { useSettingsWorkspaceController } from "./hooks/use-settings-workspace-controller";
import { useSessionHandoff } from "./hooks/use-session-handoff";
import { useSkillsWorkspaceController } from "./hooks/use-skills-workspace-controller";
import { useTransientFailureNotice } from "./hooks/use-transient-failure-notice";
import { useThemeCustomization } from "./hooks/use-theme-customization";
import { TEMP_CHATS_COLLAPSE_KEY, type ActiveView, type SettingsSection } from "./lib/app-view";
import { presentApproval } from "./lib/approval-presentation";
import type { RuntimePendingItem, RuntimePendingItemTarget } from "./components/runtime/runtime-pending-items";
import { approvalBelongsToRuntimeScope, filterQuestionsForRuntimeScope, pendingApprovalOwner, pendingApprovalReviewTarget, pendingQuestionReviewTargets, questionBelongsToRuntimeScope, questionContinuationOwner, runtimeProgressOwner, runtimeReviewTargets, runtimeTurnItemForChat } from "./lib/runtime-scope";
import { forkSession, replyToSessionHandoff } from "./lib/api/session-handoff";
import { flushChatsBeforeQuit } from "./lib/app-quit";
import {
  DEVELOPER_OPTIONS_ENABLED_KEY,
  LAYOUT_PANE_WIDTHS_KEY,
  LEFT_AUTO_COLLAPSE_WIDTH,
  LEFT_AUTO_RESTORE_WIDTH,
  LEFT_SIDEBAR_COLLAPSED_KEY,
  MAX_LEFT_PANE_WIDTH,
  MAX_RIGHT_PANE_WIDTH,
  MIN_CENTER_PANE_WIDTH,
  MIN_LEFT_PANE_WIDTH,
  MIN_RIGHT_PANE_WIDTH,
  ONBOARDING_FLAG_KEY,
  RESIZE_HANDLE_WIDTH,
  RIGHT_AUTO_COLLAPSE_WIDTH,
  RIGHT_AUTO_RESTORE_WIDTH,
  RIGHT_SIDEBAR_COLLAPSED_KEY,
  THEME_STORAGE_KEY,
  clampNumber,
  loadLayoutPaneWidths,
  loadAutomaticUpdateCheckEnabled,
  loadDeveloperOptionsEnabled,
  loadRunningEnterAction,
  loadSidebarCollapsedPreference,
  loadInputPredictionEnabled,
  loadInputPredictionModels,
  loadInputPredictionReasoning,
  persistInputPredictionEnabled,
  persistInputPredictionModels,
  persistInputPredictionReasoning,
  loadThemePreference,
  persistAutomaticUpdateCheckEnabled,
  persistRunningEnterAction,
  persistSidebarCollapsedPreference,
  type LayoutPaneWidths,
  type ThemeMode,
} from "./lib/app-preferences";
import { FALLBACK_ENDPOINT, isAbsoluteLocalPath, isRuntimeSessionVerificationError, isTauriRuntime } from "./lib/app-runtime";
import {
  connectStartupWorkspace, dismissStartupSplash, isStartupSimulation, reportStartupStatus,
  type BackendStartupStatus,
} from "./lib/startup-splash";
import { useDashboardProjectSelection } from "./hooks/use-dashboard-project-selection";
import { finalizeInterruptedStreamingTurn, type AgentRuntimeDeltaEvent } from "./lib/chat-streaming";
import { isUnstartedChat } from "./lib/chat-thread";
import { chatTurnFields, subAgentLifecycleItems } from "./lib/chat-timeline-presentation";
import { chatStorageValuesEqual } from "./lib/chat-storage-reconcile";
import { runtimeActivityCancelTarget, runtimeActivityOwner, useRuntimeTurnActivity } from "./hooks/use-runtime-turn-activity";
import { isExternalRuntimeStream, markRuntimeStreamStopping } from "./lib/runtime-stream-owner";
import {
  buildChatHistory,
  buildChatContextUsage,
  cloneChatAttachments,
  conversationItemText,
  findProviderModelInfo,
  formatPayload,
  isRetryableConversationItem,
  pendingConversationRetry,
  latestAgentContextUsage,
  latestConversationItemId,
  MAX_FILES_PER_MESSAGE,
  MAX_QUOTES_PER_MESSAGE,
  messageAttachmentCounts,
  normalizeProviderForContext,
  selectedTextAttachment,
} from "./lib/conversation-utils";
import { ingestChatAttachment } from "./lib/attachment-ingest";
import { serializeChatAttachments } from "./lib/conversation-utils";
import { resolveContextLimit } from "./lib/context-compaction";
import { applyContextPressureReceipt } from "./lib/chat-compaction-state";
import { thinkingTraceLabel } from "./lib/provider-ui";
import { questionAnswerItem } from "./lib/question-answer";
import type { ChatAttachment, ComposerAction, ComposerActionId, ContextUsage, ConversationItem } from "./lib/chat-types";
import { executionModeLabel, permissionVisualState } from "./lib/permission-ui";
import { resolveComputerUseAccentHex, resolveComputerUseAppearance } from "./lib/computer-use-visuals";
import { syncThemeAppearance } from "./lib/theme-background";
import { normalizeProjectPathKey, projectKey, shortPath } from "./lib/project-path";
import { asRecord, getHealthDetailNumber } from "./lib/runtime-parsing";
import { isVrcForgeUnityToolsReady } from "./lib/unity-readiness";
import { buildEmptyProjectState, chatSidebarActivity } from "./lib/sidebar-view";
import { localizeRuntimeHealthMessage } from "./lib/runtime-workspace-view";
import { resolveRuntimeAuthorizationStatus } from "./lib/runtime-authorization-status";
import {
  parseApprovalNotificationAction,
  showApprovalNotification,
} from "./lib/approval-notifications";
import { displaySubAgentStatus, subAgentStatusTone } from "./lib/subagent-ui";
import {
  createMarkdownSmokeChatState,
  createSubAgentContextSmokeTask,
  isMarkdownSmokeMode,
} from "./lib/markdown-smoke";
import { delegateMaterials, parseDelegateCommand } from "./lib/subagent-delegate";
import { isMergedAdopted, isParentDeliveryPending, subAgentAdoptedHistoryItem } from "./lib/subagent-merge";
import {
  AGENT_QUESTION_NOTIFICATION_ACTION_EVENT,
  parseAgentQuestionNotificationAction,
} from "./lib/agent-question-notifications";
import { combineSubAgentLists, latestSubAgentTask, pickSubAgentName, reconcileSelectedSubAgent, reconcileSubAgentList, updateSubAgentList } from "./lib/subagent-state";
import {
  AgentApproval,
  AgentProgress,
  AgentQuestion,
  AgentRuntimeResponse,
  AgentReasoningTrace,
  SubAgentTask,
  SubAgentTaskList,
  ApiError,
  AppBootstrap,
  ProjectSnapshot,
  AdvancedSettingsState,
  acknowledgeSubAgentHandoff,
  DoctorReport,
  answerAgentQuestion,
  cancelSubAgent,
  createAgentGoal,
  createAgentMemory,
  createSubAgent,
  fetchBootstrap,
  fetchRuntimeContinuations,
  fetchDoctor,
  ExecutionMode,
  PermissionState,
  fetchAgentDesktopActions,
  fetchAgentGoals,
  fetchAgentMemory,
  fetchAgentApprovals,
  fetchAgentQuestions,
  fetchAgentTurnResponse,
  fetchAppSession,
  fetchAppHealth,
  fetchSubAgent,
  fetchSubAgents,
  mergeSubAgent,
  requestAgentDesktopAction,
  requestAgentRunCancel,
  resumeSubAgent,
  refreshProjects,
  setAppSessionToken,
  updateAgentGoal,
  updatePermission,
  updateAdvancedSettings,
} from "./lib/api";
import { cn, formatCount } from "./lib/utils";

type BackendStartResult = {
  endpoint: string;
  started: boolean;
  already_running: boolean;
  mode: string;
  message: string;
  startupStatus?: BackendStartupStatus;
};

type BackendEventMessage = {
  type?: string;
  originId?: string;
  sessionId?: string;
  turnId?: string;
  clientTurnId?: string;
  textDelta?: string;
  done?: boolean;
  payload?: unknown;
};

type EditingMessageDraft = {
  chatId: string;
  itemId: string;
  withdrawnRelay?: boolean;
  priorInput: string;
  priorAttachments: ChatAttachment[];
  draftText: string;
  draftAttachments: ChatAttachment[];
};

const STARTUP_BACKGROUND_REFRESH_DELAY_MS = 1200;
const PROJECT_SNAPSHOT_CACHE_KEY = "vrcforge_project_snapshot_cache";

function loadCachedProjectSnapshot(): ProjectSnapshot | null {
  try {
    const raw = window.localStorage.getItem(PROJECT_SNAPSHOT_CACHE_KEY);
    if (!raw) {
      return null;
    }
    const parsed = JSON.parse(raw) as ProjectSnapshot;
    return parsed && typeof parsed === "object" && Array.isArray(parsed.projects) ? parsed : null;
  } catch {
    return null;
  }
}

function cacheProjectSnapshot(snapshot: ProjectSnapshot): void {
  try {
    window.localStorage.setItem(PROJECT_SNAPSHOT_CACHE_KEY, JSON.stringify(snapshot));
  } catch {
    // A blocked or full preference store must not delay startup.
  }
}
const AsyncAppSidebar = lazy(() =>
  import("./components/sidebar/app-sidebar").then((module) => ({ default: module.AppSidebar })),
);
const AsyncRightRuntimeSidebar = lazy(() =>
  import("./components/runtime/runtime-sidebar").then((module) => ({ default: module.RightRuntimeSidebar })),
);

function SidebarPlaceholder({ side }: { side: "left" | "right" }) {
  return (
    <aside
      className={side === "left" ? "h-full border-r border-border/70 bg-sidebar" : "h-full border-l border-border/70 bg-sidebar"}
      data-vrcforge-sidebar-placeholder={side}
      aria-hidden="true"
    />
  );
}

function SidebarMountTracker({ side, onMounted, children }: { side: "left" | "right"; onMounted: () => void; children: ReactNode }) {
  useLayoutEffect(() => {
    const metrics = ((window as any).__vrcforgeStartupMetrics ||= {});
    metrics[side === "left" ? "leftSidebarMountedMs" : "rightSidebarMountedMs"] ??= Math.round(performance.now());
    onMounted();
  }, [onMounted, side]);
  return <>{children}</>;
}

export default function App() {
  const { t } = useTranslation();
  const initialChatState = useMemo(() => createMarkdownSmokeChatState(), []);
  const smokeMode = isMarkdownSmokeMode();
  const initialOnboardingState = useMemo(
    () => resolveOnboardingLaunchState(readOnboardingStoredState(), smokeMode),
    [smokeMode],
  );
  const initialSubAgentTask = useMemo(() => createSubAgentContextSmokeTask(), []);
  const [endpoint, setEndpoint] = useState(FALLBACK_ENDPOINT);
  const [bootstrap, setBootstrap] = useState<AppBootstrap | null>(null);
  const [cachedProjectSnapshot, setCachedProjectSnapshot] = useState<ProjectSnapshot | null>(() => loadCachedProjectSnapshot());
  const [agentApprovals, setAgentApprovals] = useState<AgentApproval[] | null>(null);
  const [backendMessage, setBackendMessage] = useState("starting");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [desktopScreenshotUrl, setDesktopScreenshotUrl] = useState("");
  const [chatRunErrors, setChatRunErrors] = useState<Record<string, string>>({});
  function setChatRunError(message: string, chatId?: string) {
    if (!chatId) {
      setError(message);
      return;
    }
    setChatRunErrors((current) => {
      if (message) return { ...current, [chatId]: message };
      if (!(chatId in current)) return current;
      const next = { ...current };
      delete next[chatId];
      return next;
    });
  }
  const {
    notice: transientFailure,
    showTransientNotice,
    showTransientFailure,
    dismissTransientFailure,
  } = useTransientFailureNotice();
  const [theme, setTheme] = useState<ThemeMode>(() => loadThemePreference());
  const { themeCustomization, backgroundError: themeBackgroundError, updateThemeCustomization, resetThemeCustomization } = useThemeCustomization();
  const [activeProjectPath, setActiveProjectPath] = useState("");
  const [activeProjectType, setActiveProjectType] = useState<ProjectType>("general");
  const [activeView, setActiveView] = useState<ActiveView>("chat");
  const [pendingApprovalPanelOpen, setPendingApprovalPanelOpen] = useState(false);
  const revealedExternalApprovalIds = useRef(new Set<string>());
  const [approvalReveal, setApprovalReveal] = useState<{ chatId: string; approvalId: string } | null>(null);
  const [reviewQuestionReveal, setReviewQuestionReveal] = useState<{ chatId: string; questionId: string } | null>(null);
  const [reviewTurnReveal, setReviewTurnReveal] = useState<{ chatId: string; clientTurnId?: string; turnId?: string } | null>(null);
  const [activeSettingsSection, setActiveSettingsSection] = useState<SettingsSection>("general");
  const [settingsSearchSelection, setSettingsSearchSelection] = useState<SettingsSearchSelection | null>(null);
  const [initialModelSettingsPanel, setInitialModelSettingsPanel] = useState<ModelSettingsPanel>();
  const [runningEnterAction, setRunningEnterAction] = useState(loadRunningEnterAction);
  const [inputPredictionEnabled, setInputPredictionEnabled] = useState(loadInputPredictionEnabled);
  const [inputPredictionModels, setInputPredictionModels] = useState(loadInputPredictionModels);
  const [inputPredictionReasoning, setInputPredictionReasoning] = useState(loadInputPredictionReasoning);
  const [developerOptionsEnabled, setDeveloperOptionsEnabled] = useState(() => loadDeveloperOptionsEnabled());
  const actionErrorMessage = useCallback((key: string, cause: unknown, values?: Record<string, string>) => {
    if (developerOptionsEnabled) console.warn(key, cause);
    return t(key, values);
  }, [developerOptionsEnabled, t]);
  const [developerOptionsEverEnabled, setDeveloperOptionsEverEnabled] = useState(false);
  const [computerUseEnabled, setComputerUseEnabled] = useState(false);
  const [computerUseEverEnabled, setComputerUseEverEnabled] = useState(false);
  const [backgroundGoalNotificationsEnabled, setBackgroundGoalNotificationsEnabled] = useState(true);
  const [backgroundGoalRefreshSignal, setBackgroundGoalRefreshSignal] = useState(0);
  const [memoryReviewRefreshSignal, setMemoryReviewRefreshSignal] = useState(0);
  const [runtimeQueueVersion, setRuntimeQueueVersion] = useState(0);
  const initialGlobalQuestionFetchRef = useRef(false);
  const [savingAdvancedSettings, setSavingAdvancedSettings] = useState(false);
  const [handoffSendOpen, setHandoffSendOpen] = useState(false);
  const pendingConversationForks = useRef(new Set<string>());
  const [draftHandoffSource, setDraftHandoffSource] = useState<{ chatId: string; projectPath: string; draftChatId?: string }>();
  const [linkedDraftChatId, setLinkedDraftChatId] = useState("");
  const [navigationOnlyChatId, setNavigationOnlyChatId] = useState("");
  const [appUpdatePrompt, setAppUpdatePrompt] = useState<AppUpdatePromptState | null>(null);
  const [backgroundRuntimeReady, setBackgroundRuntimeReady] = useState(false);
  const [automaticUpdateCheckEnabled, setAutomaticUpdateCheckEnabled] = useState(
    () => loadAutomaticUpdateCheckEnabled(),
  );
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
  const [sidebarsVisible, setSidebarsVisible] = useState(false);
  const [leftSidebarMounted, setLeftSidebarMounted] = useState(false);
  const [rightSidebarMounted, setRightSidebarMounted] = useState(false);
  const [showOnboarding, setShowOnboarding] = useState(initialOnboardingState.showOnboarding);
  const [showOnboardingLanguageGate, setShowOnboardingLanguageGate] = useState(
    initialOnboardingState.showLanguageGate,
  );
  const [onboardingStep, setOnboardingStep] = useState(0);
  const [onboardingMinimized, setOnboardingMinimized] = useState(false);
  const [providerSetupGuide, setProviderSetupGuide] = useState(false);
  const [externalSetupGuide, setExternalSetupGuide] = useState(false);
  const [subAgentList, setSubAgentList] = useState<SubAgentTaskList | null>(() =>
    initialSubAgentTask
      ? {
          ok: true,
          schema: "vrcforge.sub_agent_tasks.v1",
          tasks: [initialSubAgentTask],
          count: 1,
          roles: [
            {
              id: "selected_context_review",
              title: "Selected context review",
              description: "Open a scoped read-only sub-agent thread from selected chat text.",
              toolProfile: "read-only",
              readOnly: true,
            },
          ],
          maxConcurrent: 5,
          runningCount: 0,
        }
      : null,
  );
  const [subAgentError, setSubAgentError] = useState("");
  const [subAgentListRead, setSubAgentListRead] = useState<{ parentChatId: string; error: string } | null>(null);
  const [selectedSubAgent, setSelectedSubAgent] = useState<SubAgentTask | null>(() => initialSubAgentTask);
  const [selectedSubAgentPanelOpen, setSelectedSubAgentPanelOpen] = useState(() => Boolean(initialSubAgentTask));
  const [subAgentSidebarOpen, setSubAgentSidebarOpen] = useState(() => Boolean(initialSubAgentTask));
  const [subAgentPaneWidth, setSubAgentPaneWidth] = useState(() => Math.min(680, Math.max(440, window.innerWidth * 0.43)));
  const [subAgentActionBusyTaskIds, setSubAgentActionBusyTaskIds] = useState<Set<string>>(() => new Set());
  const [pendingQuestionReply, setPendingQuestionReply] = useState<{ chatId: string; questionId: string } | null>(null);
  const [dismissedQuestionIds, setDismissedQuestionIds] = useState<Set<string>>(() => new Set());
  const [attachmentsLoading, setAttachmentsLoading] = useState(false);
  const attachmentLoadsRef = useRef(0);
  const replySubmitInFlightRef = useRef(false);
  const [editingMessage, setEditingMessage] = useState<EditingMessageDraft | null>(null);
  const [savingMessageEdit, setSavingMessageEdit] = useState(false);
  const messageEditSaveInFlightRef = useRef(false);
  const messageEditSnapshotRef = useRef<{ draft: EditingMessageDraft | null; chatId: string; busy: boolean }>({ draft: null, chatId: "", busy: false });
  const [selectionMenu, setSelectionMenu] = useState<{ x: number; y: number; text: string } | null>(null);
  const [doctorSnapshot, setDoctorSnapshot] = useState<{ scope: string; report: DoctorReport } | null>(null);
  const doctorRequestRef = useRef(0);
  const doctorScopeRef = useRef("");
  const [loadingDoctor, setLoadingDoctor] = useState(false);
  const [doctorMessage, setDoctorMessage] = useState("");
  const [doctorMessageTone, setDoctorMessageTone] = useState<"ok" | "warn" | "danger">("ok");
  const [startupIssue, setStartupIssue] = useState("");
  const conversationEndRef = useRef<HTMLDivElement | null>(null);
  const conversationViewportRef = useRef<TranscriptViewportHandle>(null);
  const scrollToConversationMessage = useCallback((itemId: string) => Boolean(conversationViewportRef.current?.scrollToMessage(itemId)), []);
  const persistChatsNowRef = useRef<() => Promise<void>>(async () => undefined);
  const quitRequestedRef = useRef(false);
  const projectInitRef = useRef(false);
  const refreshRuntimeRunsRef = useRef<(includeEvents?: boolean, target?: string) => Promise<void>>(async () => undefined);
  const pendingApprovalsRef = useRef<AgentApproval[]>([]);
  const knownApprovalNotificationIdsRef = useRef<Set<string>>(new Set());
  const exhaustedApprovalNotificationIdsRef = useRef<Set<string>>(new Set());
  const subAgentTasksRef = useRef<SubAgentTask[]>(initialSubAgentTask ? [initialSubAgentTask] : []);
  const runtimeStartingRef = useRef(false);
  const startupLaunchStartedAtRef = useRef<number | null>(null);
  const backendReadyStatusRef = useRef<"idle" | "starting" | "ready" | "error">("idle");
  const backendReadyFailureRef = useRef<Error>();
  const backendStartupReceiptRef = useRef<{ attempt: number; sequence: number }>();
  const backendReadyEndpointRef = useRef(endpoint);
  const backendReadyWaitersRef = useRef<
    Array<{
      resolve: (endpoint: string) => void;
      reject: (error: Error) => void;
    }>
  >([]);
  const healthRefreshInFlightRef = useRef(false);
  const projectRefreshInFlightRef = useRef(false);
  const bootstrapRequestSequenceRef = useRef(0);
  const bootstrapForegroundRequestRef = useRef(0);
  const bootstrapSilentRefreshPromiseRef = useRef<Promise<void> | null>(null);
  const bootstrapSilentPendingTargetRef = useRef<string | null>(null);
  const bootstrapSilentActiveTargetRef = useRef<string | null>(null);
  const previousChatRunSendingRef = useRef<{ endpoint: string; sending: boolean } | null>(null);
  const desktopEventBootstrapTimerRef = useRef<number | null>(null);
  const desktopEventRuntimeTimerRef = useRef<number | null>(null);
  const desktopEventSubAgentTimerRef = useRef<number | null>(null);
  const subAgentListRequestRef = useRef(0);
  const appliedSubAgentListRequestRef = useRef(0);
  const subAgentParentChatRef = useRef("");
  const subAgentHandoffBusyRef = useRef(new Set<string>());
  const subAgentActionBusyRef = useRef(new Set<string>());
  const subAgentInspectRequestRef = useRef(0);
  const subAgentSelectionIntentRef = useRef(initialSubAgentTask?.id || "");
  const selectionMenuRef = useRef<HTMLDivElement | null>(null);
  const chatSessionActionsRef = useRef<{
    selectProject: (projectPath: string, projectType?: ProjectType) => void;
    newConversation: (projectPath?: string, projectType?: ProjectType) => void;
  } | null>(null);

  const permission = bootstrap?.permission;
  const currentPermissionVisual = permissionVisualState(permission);
  const apiConfig = bootstrap?.apiConfig;
  const visionConfig = bootstrap?.visionConfig;
  const healthComponents = bootstrap?.health.components ?? {};
  const runtimeConnected = Boolean(bootstrap?.ok);
  const showStartupUpdate = useCallback((result: AppUpdateResult) => {
    setAppUpdatePrompt({ source: "startup", result });
  }, []);
  const checkForAppUpdateNow = useAppUpdate(
    endpoint,
    backgroundRuntimeReady,
    automaticUpdateCheckEnabled,
    showStartupUpdate,
  );
  const authoritativeSelectedProjectPath = (
    bootstrap?.health.state?.selectedProjectPath
    ?? bootstrap?.health.projects?.selectedProjectPath
    ?? ""
  ).trim();
  const {
    apiProvider,
    apiKey,
    setApiKey,
    apiBaseUrl,
    setApiBaseUrl,
    apiModel,
    setApiModel,
    apiType,
    setApiType,
    selectedModelCapabilities,
    selectedModelCapabilitySource,
    apiThinkingLevel,
    setApiThinkingLevel,
    reasoningVariants,
    apiKeySaved,
    savingApiConfig,
    modelOptions,
    modelOptionsScope,
    loadingModels,
    modelsError,
    testingProvider,
    providerTestMessage,
    providerTestPassed,
    providerTestPassedForPersistedConfig,
    providerConnectedAt,
    providerRuntimeConnectedAt,
    bindRuntimeProviderConnection,
    providerReadyForOnboarding,
    visionProvider,
    visionApiKey,
    setVisionApiKey,
    visionBaseUrl,
    setVisionBaseUrl,
    visionModel,
    setVisionModel,
    visionEnabled,
    setVisionEnabled,
    savingVisionConfig,
    savedBaseUrl,
    providerConfigured,
    providerSnapshot,
    saveApiProvider,
    handleProviderChange,
    handleProtocolAutoNegotiationChange,
    handleVisionProviderChange,
    saveVisionProfile,
    clearVisionProfile,
    loadModels,
    runProviderTest,
  } = useProviderSettings({
    endpoint,
    runtimeConnected,
    apiConfig,
    visionConfig,
    startRuntime,
    refresh,
    setError,
  });
  const {
    diagnosticsStatus,
    loadingDiagnostics,
    exportingSupportBundle,
    diagnosticsMessage,
    agentNotes,
    agentNotesPath,
    agentNotesLoaded,
    savingNotes,
    notesMessage,
    connectorStatus,
    loadingConnectors,
    connectorMessage,
    checkpointArchiveLimitInput,
    openSettings,
    loadDiagnostics,
    setLogLevel,
    createSupportBundle,
    loadConnectors,
    updateGatewaySettings,
    saveCheckpointArchiveLimit,
    openCheckpointArchiveFolder,
    openLogsFolder,
    pickCheckpointArchiveDirectory,
    deleteCheckpointArchives,
    relocateCheckpointArchives,
    runConnectorAction,
    saveNotes,
    setCheckpointArchiveLimitInput,
    updateAgentNotes,
    copyConnectorText,
  } = useSettingsWorkspaceController({
    endpoint,
    runtimeConnected,
    activeProjectPath,
    setActiveView,
    startRuntime,
    refresh,
    setError,
    setDoctorMessage,
  });
  const {
    skills,
    skillCount,
    skillCheck,
    selectedSkillName,
    skillDraft,
    savingSkill,
    skillPackages,
    skillPackageStore,
    skillPackageGovernance,
    skillPackageAudit,
    loadingSkillPackages,
    skillPackageMessage,
    skillPackageError,
    pathToSkillDraftSeed,
    openSkills,
    openSkillsWithCapturedPath,
    loadSkillPackages,
    preflightVskPackage,
    importVskPackage,
    exportVskPackage,
    previewCapturedPath,
    writeCapturedPath,
    setVskPackageEnabled,
    uninstallVskPackage,
    setVskPackageSafeMode,
    trustVskPackageSigner,
    revokeVskPackageSigner,
    blockVskPackage,
    selectSkill,
    newSkill,
    runSkillCheck,
    saveSkill,
    removeSelectedSkill,
    setSkillDraft,
  } = useSkillsWorkspaceController({
    endpoint,
    runtimeConnected,
    bootstrapSkills: bootstrap?.agentManifest?.skills ?? [],
    activeView,
    setActiveView,
    startRuntime,
    refresh,
    setError,
    t,
  });
  const hasStartupIssue = startupIssue.trim().length > 0;
  const unityBoundChat = activeProjectType === "unity";
  const slashCommands = useMemo(() => {
    const list: Array<{ name: string; title: string }> = [
      { name: "compact", title: t("chat.slashCompact") },
      { name: "goal", title: t("chat.slashGoal") },
      { name: "memory", title: t("chat.slashMemory") },
      { name: "delegate", title: t("chat.slashDelegate") },
    ];
    list.push({ name: "handoff", title: t("chat.slashHandoff") });
    if (unityBoundChat || (developerOptionsEnabled && computerUseEnabled)) {
      list.push({ name: "desktop", title: t("composerAction.desktop") });
    }
    return list;
  }, [computerUseEnabled, developerOptionsEnabled, t, unityBoundChat]);
  // Keep the last known project list visible while backend startup/refresh is still pending.
  const projectSnapshot = bootstrap?.health.projects ?? cachedProjectSnapshot ?? undefined;
  const projects = projectSnapshot?.projects ?? cachedProjectSnapshot?.projects ?? [];
  const projectScanState = projectDiscoveryState(projectSnapshot);
  const projectScan = projectSnapshot?.scan;
  const externalAgentGatewayEnabled = Boolean(connectorStatus?.gateway?.enabled);
  const externalAgentVerified = hasRecentConnectorSelfTest(connectorStatus, runtimeConnected, activeProjectPath);
  const chatAvailable = providerConfigured || externalAgentGatewayEnabled;
  const chatDisabledReason = !runtimeConnected
    ? t("agent.modeLabel.notConnected")
    : !chatAvailable
      ? t("chat.providerNotConfigured")
      : "";

  useEffect(() => {
    backendReadyEndpointRef.current = endpoint;
  }, [endpoint]);

  const {
    showProjectModal,
    setShowProjectModal,
    newProjectPath,
    pickingProjectFolder,
    browseProjectFolder,
    creationOptions,
    loadCreationOptions,
    createProjectFromTemplate,
    setNewProjectPath,
    newProjectType,
    setNewProjectType,
    savingProjectPrefs,
    projectModalError,
    setProjectModalError,
    projectPrefs,
    projectPrefsReady,
    loadingProjects,
    setLoadingProjects,
    projectMenu,
    setProjectMenu,
    renamingProjectPath,
    projectRenameDraft,
    setProjectRenameDraft,
    outfitPackagePath,
    setOutfitPackagePath,
    outfitImportPlan,
    outfitImportStatus,
    loadingOutfitImportPlan,
    requestingOutfitImport,
    collapsedProjects,
    customPathSet,
    pinnedProjectSet,
    reorderProjects,
    resetProjectOrder,
    recordProjectOpen,
    projectItems,
    sidebarProjectsForChats,
    hiddenProjects,
    addProjectPath,
    removeCustomProject,
    hideProject,
    unhideProject,
    recycleProject,
    projectDisplayName,
    projectDisplayLabel,
    togglePinProject,
    startRenameProject,
    commitRenameProject,
    openProjectFolder,
    planActiveOutfitImport,
    requestActiveOutfitImport,
    editingProjectPath,
    editProjectPathDraft,
    setEditProjectPathDraft,
    startEditProject,
    cancelEditProject,
    saveEditProject,
    projectListError,
    refreshProjectList: refreshManagedProjectList,
    toggleProjectCollapse,
    expandProjectGroup,
  } = useProjectManagement({
    endpoint,
    runtimeConnected,
    activeProjectPath,
    projects,
    projectCatalogueReady: Boolean(projectSnapshot?.projects && projectScan?.updatedAt),
    projectScanStartedAt: projectSnapshot?.projects && projectScan?.status === "ready" && !projectScan.refreshing
      ? projectScan.startedAt
      : undefined,
    refresh,
    refreshProjects: (target?: string) => refreshProjectList(target, { throwOnError: true, allowDuringStartup: true }),
    startRuntime,
    setError,
    onProjectAdded: (projectPath, projectType) => {
      chatSessionActionsRef.current?.selectProject(projectPath, projectType);
    },
    onActiveProjectHidden: () => {
      chatSessionActionsRef.current?.newConversation("");
    },
  });
  const chatSessionProjectPaths = useMemo(() => projectItems.map((project) => projectKey(project)).filter(Boolean), [projectItems]);
  const chatContentVisible = !selectedSubAgentPanelOpen && !showProjectModal && (!showOnboarding || onboardingMinimized);
  const {
    chats,
    chatStorageReady,
    activeChat,
    displayChat,
    historyTimelinePageFor,
    previewChat,
    activeChatPending,
    activeChatId,
    setActiveChatId,
    chatMenu,
    setChatMenu,
    renamingChatId,
    renameDraft,
    setRenameDraft,
    deleteTargetId,
    setDeleteTargetId,
    chatSidebar,
    sidebarChats,
    loadChat: loadCompleteChat,
    readContextChat,
    isStoredOwner,
    markBranchWrite,
    loadOlderChatMessages,
    chatHistoryPageCommit,
    loadNewerChatMessages, hasNewerChatMessages, loadLatestChatMessages, rememberChatReadingAnchor, visibleActionIds, loadChatNavigationTurn, previewChatNavigationTurn, chatNavigationTurns,
    hasOlderChatMessages,
    chatRecoveries,
    chatPersistenceBlocked,
    chatStorageError,
    resolvingChatStorageConflict,
    resolveChatStorageConflict,
    reloadChatStorageState,
    retryChatStorage,
    retryingChatStorage,
    chatStorageRetryUnavailable,
    notifyChatStorageChanged,
    touchChat,
    updateChat,
    updateChatIfRevision,
    appendToChat,
    ensureActiveChat,
    persistChatsNow,
    reportChatSaveError,
    getChatById,
    readReleasedChatItems,
    newConversation,
    togglePinChat,
    toggleTestChat,
    startRenameChat,
    commitRenameChat,
    deleteChatPermanently,
    bindProject,
    newTemporaryChat,
    archiveProjectChats,
    recycleProjectWithChats,
    openChat,
    openPersistedChat,
    createLinkedDraft,
    selectProject,
  } = useChatSessions({
    activeView,
    chatContentVisible,
    endpoint,
    runtimeConnected,
    projectPrefsReady,
    projectPaths: chatSessionProjectPaths,
    customProjectPaths: projectPrefs.customPaths,
    activeProjectPath,
    activeProjectType,
    setActiveProjectType,
    setActiveProjectPath: (projectPath) => {
      recordProjectOpen(projectPath);
      setActiveProjectPath(projectPath);
    },
    setActiveView,
    setError,
    expandProjectGroup,
    initialChatState,
  });
  const pendingReplyQuestionId = pendingQuestionReply?.chatId === activeChatId ? pendingQuestionReply.questionId : "";
  const composerDraft = useComposerDraft(
    activeChatId,
    activeProjectPath,
    activeChatId === linkedDraftChatId || !activeChat || !isUnstartedChat(activeChat),
    pendingReplyQuestionId,
    displayChat?.id === activeChatId && displayChat.forkDraft && !displayChat.items.some(
      (item) => item.type === "user" && !item.forkInherited && item.queueStatus !== "cancelled"
        && agentRelaySource(item) === undefined,
    ) ? displayChat.forkDraft : undefined,
    false,
  );
  const { read: readComposerDraft, setInput, setAttachments, reserveAttachmentAppend, seedNewConversationDraft,
    seedLinkedConversationDraft, reserveUnityCapture, removeUnityCapture, beginSubmission, beginRetainedSubmission } = composerDraft;
  const readComposerInput = () => readComposerDraft().input;
  const readComposerAttachments = () => readComposerDraft().attachments;
  persistChatsNowRef.current = persistChatsNow;
  const openChatById = (chatId: string) => {
    const chat = sidebarChats.find((entry) => entry.id === chatId);
    if (!chat) return false;
    openChat(chat);
    return true;
  };
  const openCreatedConversation = async (chatId: string, navigationOnly = false) => {
    setNavigationOnlyChatId(navigationOnly ? chatId : "");
    try {
      if (await openPersistedChat(chatId)) return;
    } catch {
      // The creation receipt is already durable. Report only the navigation problem.
    }
    setError(t("chat.createdChatOpenFailed"));
  };
  const forkConversation = async (sourceChatId: string, messageId?: string, navigationOnly = false) => {
    if (!sourceChatId) return;
    const key = JSON.stringify([sourceChatId, messageId]);
    if (pendingConversationForks.current.has(key)) return;
    pendingConversationForks.current.add(key);
    try {
      await persistChatsNow(sourceChatId);
      const result = await forkSession(endpoint, { sourceChatId, messageId });
      if (result.ok && result.chatId) await openCreatedConversation(result.chatId, navigationOnly);
      else setError(t("chat.forkCreateFailed"));
    } catch {
      setError(t("chat.forkCreateFailed"));
    } finally {
      pendingConversationForks.current.delete(key);
    }
  };
  const { openLink: openChatLink, anchor: deepLinkAnchor } = useDeepLinkNavigation({
    ready: chatStorageReady,
    projects: projectItems,
    isKnownChat: (chatId) => sidebarChats.some(chat => chat.id === chatId && !isUnstartedChat(chat)),
    openChat: async (chatId, messageId) => {
      setNavigationOnlyChatId(chatId);
      try {
        return await openPersistedChat(chatId, messageId);
      } catch {
        return openChatById(chatId);
      }
    },
    forkChat: (chatId, messageId) => forkConversation(chatId, messageId, true),
    newDraft: (projectPath, projectType, prompt, sourceChatId) => {
      const draftChatId = createLinkedDraft(projectPath, projectType);
      setLinkedDraftChatId(draftChatId);
      setNavigationOnlyChatId(draftChatId);
      seedLinkedConversationDraft(draftChatId, prompt);
      setDraftHandoffSource(sourceChatId ? { chatId: sourceChatId, projectPath, draftChatId } : undefined);
    },
    notify: message => showTransientNotice("warning", "deepLink", t(message)),
  });
  const notifyDeepLinkAnchorMissing = useCallback(() => {
    showTransientNotice("warning", "deepLink", t("chat.linkAnchorMissing"));
  }, [showTransientNotice, t]);
  const chatLinkTitles = useMemo(
    () => new Map(sidebarChats.flatMap(chat => chat.title?.trim() ? [[chat.id, chat.title]] : [])),
    [sidebarChats],
  );
  const sessionHandoff = useSessionHandoff(endpoint);
  const handoffTargetChats = useMemo(() => {
    const sourceScope = normalizeProjectPathKey(displayChat?.projectPath || "");
    return sidebarChats
      .filter((chat) => chat.id !== activeChatId && normalizeProjectPathKey(chat.projectPath || "") === sourceScope)
      .map((chat) => ({ id: chat.id, title: chat.title || t("header.currentSession") }));
  }, [displayChat?.projectPath, activeChatId, sidebarChats, t]);
  const updateHandoffCardStatus = async (handoffId: string, status: string) => {
    if (!activeChatId) return;
    const owner = await loadCompleteChat(activeChatId).catch((cause) => {
      reportChatSaveError(cause);
      return undefined;
    });
    if (!owner) return;
    updateChat(activeChatId, (chat) => ({
      ...chat,
      items: chat.items.map((item) => item.type === "handoff_card" && item.handoffId === handoffId ? { ...item, status } : item),
    }));
  };
  const acceptSessionHandoff = (handoffId: string) => { void sessionHandoff.accept(handoffId).then(() => updateHandoffCardStatus(handoffId, "materialized")); };
  const dismissSessionHandoff = (handoffId: string) => { void sessionHandoff.dismiss(handoffId).then(() => updateHandoffCardStatus(handoffId, "dismissed")); };
  const pauseSessionHandoff = (handoffId: string) => { void sessionHandoff.pause(handoffId).then(() => updateHandoffCardStatus(handoffId, "paused")); };
  const resumeSessionHandoff = (handoffId: string) => { void sessionHandoff.resume(handoffId).then(() => updateHandoffCardStatus(handoffId, "pending_review")); };
  const replySessionHandoff = (handoffId: string, text: string) => {
    const card = displayChat?.items.find((item) => item.type === "handoff_card" && item.handoffId === handoffId);
    if (!card || card.type !== "handoff_card" || !card.sourceChatId || !card.targetChatId) return;
    void replyToSessionHandoff(endpoint, card.targetChatId, card.sourceChatId, handoffId, text);
  };
  const sidebarProjectItems = useMemo(
    () => sidebarProjectsForChats(sidebarChats),
    [sidebarChats, sidebarProjectsForChats],
  );
  chatSessionActionsRef.current = { selectProject, newConversation };
  const workspaceChat = displayChat ?? activeChat ?? previewChat;
  const workspaceProjectPath = (workspaceChat ? workspaceChat.projectPath || "" : activeProjectPath).trim();
  const workspaceProjectType: ProjectType = workspaceChat
    ? workspaceChat.projectType || (workspaceProjectPath ? "unity" : "general")
    : activeProjectType;
  const workspaceUnityProjectPath = workspaceProjectType === "unity" ? workspaceProjectPath : "";
  const doctorScope = JSON.stringify([endpoint, normalizeProjectPathKey(workspaceUnityProjectPath)]);
  doctorScopeRef.current = doctorScope;
  const doctorReport = doctorSnapshot?.scope === doctorScope ? doctorSnapshot.report : null;
  useDashboardProjectSelection({
    endpoint,
    runtimeConnected,
    projectPath: workspaceProjectPath,
    projectType: workspaceProjectType,
    activeChatId,
    navigationOnly: Boolean(activeChatId && activeChatId === navigationOnlyChatId),
    confirmedProjectPath: authoritativeSelectedProjectPath,
    onConfirmedProjectPath: (projectPath) => chatSessionActionsRef.current?.selectProject(projectPath, "unity"),
    setBootstrap,
    setError,
  });
  const projectTypeForPath = (projectPath: string): ProjectType => {
    const normalized = normalizeProjectPathKey(projectPath);
    const project = projectItems.find((candidate) => normalizeProjectPathKey(projectKey(candidate)) === normalized);
    return project?.projectType === "general" ? "general" : "unity";
  };
  const selectProjectByPath = (projectPath: string) => {
    setNavigationOnlyChatId("");
    selectProject(projectPath, projectTypeForPath(projectPath));
  };
  const onboardingSelectedProjectReady = Boolean(
    activeProjectPath && projectItems.some((project) => normalizeProjectPathKey(projectKey(project)) === normalizeProjectPathKey(activeProjectPath)),
  );
  const newConversationForProject = (projectPath?: string) => {
    setDraftHandoffSource(undefined);
    newConversation(projectPath, projectPath ? projectTypeForPath(projectPath) : "general");
  };
  const settledQuestionContinuationKeysRef = useRef(new Set<string>());
  useEffect(() => () => releasePredictionEndpoint(endpoint), [endpoint]);
  const predictionStartedAt = useMemo(() => Date.now(), [endpoint]);
  const onPredictionResumeRef = useRef<(event: RuntimeTurnEvent, chatId: string, liveReceipt: boolean) => void>();
  const deliverRuntimeTurnContinuation = useRuntimeTurnContinuationDelivery({
    endpoint,
    chatStorageReady,
    chats,
    catalogChats: sidebarChats,
    loadChat: loadCompleteChat,
    appendToChat,
    updateChat,
    onContinuation: (event: RuntimeTurnEvent, ownerChat, liveReceipt) => {
      onPredictionResumeRef.current?.(event, ownerChat.id, liveReceipt);
      if (event.continuationSource !== "question_answered") return;
      const questionId = event.clientTurnId?.match(/:question:([^:]+)(?::feedback:[1-9]\d*)?$/)?.[1];
      if (!questionId) return;
      const clientTurnId = event.clientTurnId?.trim();
      if (clientTurnId) {
        settledQuestionContinuationKeysRef.current.add(runtimeContinuationKey(ownerChat.sessionId, clientTurnId));
        const streamId = `question-continuation:${clientTurnId}`;
        updateChat(ownerChat.id, (current) => current.sessionId === event.sessionId
          && current.items.some((item) => item.type === "streaming" && item.id === streamId)
          ? { ...current, items: current.items.filter((item) => item.id !== streamId) }
          : current);
      }
      const nextStep = String(event.plan?.nextStep || "").toLowerCase();
      const status = questionContinuationStatus(String(event.status || "delivered").toLowerCase(), nextStep);
      updateAgentQuestionContinuation(questionId, {
        status,
        turnId: event.turnId,
        clientTurnId: event.clientTurnId,
        error: status === "failed" ? event.plan?.reply : undefined,
      });
    },
  });
  const [continuationReconnect, setContinuationReconnect] = useState(0);
  const eventBridgeDisconnected = useRef(false);
  useEffect(() => {
    if (!runtimeConnected || !chatStorageReady) return;
    const controller = new AbortController();
    void fetchRuntimeContinuations(endpoint, controller.signal).then((continuations) => {
      if (controller.signal.aborted) return;
      for (const continuation of continuations) deliverRuntimeTurnContinuation(continuation);
    }).catch((cause) => {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : String(cause));
    });
    return () => controller.abort();
  }, [chatStorageReady, continuationReconnect, deliverRuntimeTurnContinuation, endpoint, runtimeConnected]);

  function openTemporaryChat() {
    projectInitRef.current = true;
    newTemporaryChat();
  }

  const conversation = displayChat?.items ?? [];
  const visibleChat = displayChat ?? previewChat;
  const conversationScroll = useConversationScroll({
    chatKey: `${endpoint}\n${activeChatId || ""}`,
    endRef: conversationEndRef,
    pageCommit: chatHistoryPageCommit,
    loadOlder: hasOlderChatMessages ? loadOlderChatMessages : undefined,
    loadNewer: hasNewerChatMessages ? loadNewerChatMessages : undefined,
    loadLatest: loadLatestChatMessages, rememberAnchor: rememberChatReadingAnchor,
    scrollToMessage: scrollToConversationMessage,
  });
  const reviewTargetId = reviewTurnReveal && reviewTurnReveal.chatId === displayChat?.id
    ? runtimeTurnItemForChat(displayChat, reviewTurnReveal)?.id : undefined;
  useLayoutEffect(() => {
    if (!reviewTurnReveal) return;
    if (activeView !== "chat" || reviewTurnReveal.chatId !== activeChatId
      || (reviewTargetId && conversationScroll.revealItem(reviewTargetId))) setReviewTurnReveal(null);
  }, [activeChatId, activeView, conversationScroll.revealItem, reviewTargetId, reviewTurnReveal]);
  const sessionId = displayChat?.sessionId ?? "";
  const activeRuntimeProjectPath = workspaceProjectPath;
  const activityOwners = useMemo(() => !activeChat && displayChat
    ? sidebarChats.map((owner) => owner.id === displayChat.id ? displayChat : owner)
    : sidebarChats, [activeChat, displayChat, sidebarChats]);
  const hasAgentRuntimeScope = Boolean(sessionId || activeRuntimeProjectPath);
  const latestEditableUserItemId = visibleActionIds.editableUser;
  const runtimeScope = { sessionId, projectRoot: activeRuntimeProjectPath };
  const projectPendingApprovalItems = (agentApprovals ?? []).filter(
    (item) => item.status === "pending" && approvalBelongsToRuntimeScope(item, runtimeScope),
  );
  const pendingApprovalItems = projectPendingApprovalItems.filter(
    (item) => displayChat && pendingApprovalOwner(item, activityOwners)?.id === displayChat.id,
  );
  const pendingApprovals = projectPendingApprovalItems.length;
  const externalMcpApprovalItems = runtimeConnected ? bootstrap?.externalMcpConfirmations ?? [] : [];
  const pendingApprovalInbox = [...projectPendingApprovalItems, ...externalMcpApprovalItems];
  const openRuntimeChat = useCallback((owner: ChatThread) => {
    setNavigationOnlyChatId("");
    openChat(owner);
    setSelectedSubAgentPanelOpen(false);
    setSubAgentSidebarOpen(false);
  }, [openChat]);
  const openPendingApprovalOwner = useCallback((approval: AgentApproval) => {
    const owner = pendingApprovalOwner(approval, activityOwners);
    if (!owner) return false;
    openRuntimeChat(owner);
    setRightSidebarCollapsed(false);
    setPendingApprovalPanelOpen(true);
    setApprovalReveal({ chatId: owner.id, approvalId: approval.id });
    return true;
  }, [activityOwners, openRuntimeChat]);
  const hasUnresolvedRuntimeState = (chatId: string, targetSessionId: string, allowPendingApproval = false): boolean => {
    const asRecord = (value: unknown): Record<string, unknown> | undefined => (
      typeof value === "object" && value !== null ? value as Record<string, unknown> : undefined
    );
    const owns = (item: unknown) => {
      const record = asRecord(item);
      const taskContext = asRecord(record?.taskContext ?? record?.task_context);
      const scopedValues = [
        record?.sessionId,
        record?.session_id,
        record?.chatId,
        record?.chat_id,
        taskContext?.sessionId,
        taskContext?.session_id,
        taskContext?.chatId,
        taskContext?.chat_id,
      ].filter((value): value is string => typeof value === "string");
      return scopedValues.includes(chatId) || (Boolean(targetSessionId) && scopedValues.includes(targetSessionId));
    };
    if ((agentApprovals ?? []).some((item) => (
      item.status === "approved" || item.status === "applying" || (!allowPendingApproval && item.status === "pending")
    ) && owns(item))) return true;
    if (agentQuestions.some((item) => item.status === "pending"
      && questionBelongsToRuntimeScope(item, runtimeScope, { requireSession: true })
      && owns(item))) return true;
    if (runtimeRuns.some((item) => ["running", "queued", "cancelling", "waiting_for_model", "waiting_for_tool"].includes(String(item.status || "")) && owns(item))) return true;
    if (activeDesktopActions.some((item) => owns(item))) return true;
    return subAgentTasksRef.current.some((item) => ["queued", "running", "cancelling"].includes(item.status)
      && (item.parentChatId === chatId || item.parentSessionId === targetSessionId));
  };
  const {
    compacting,
    compactChat: runContextCompaction,
    prepareTurnContext,
    cancelCompaction,
  } = useContextCompactionController({
    readContextChat,
    getChatById,
    updateChat,
    updateChatIfRevision,
    persistChatsNow,
    setError,
    hasUnresolvedRuntimeState,
  });
  const {
    sending: chatRunSending,
    queued,
    foreground,
    isRunning: isChatRunActive,
    submitTurn,
    editQueuedTurn,
    removeQueuedTurn,
    steerQueuedTurn,
    runTurnNow,
    runBackgroundTurn,
    stopCurrentRun,
    resumeQueuedTurns,
    cancelQueuedTurns,
    applyRuntimeDelta,
    applyFollowupReceipt,
  } = useChatRunController({
    readContextChat,
    isStoredOwner,
    markBranchWrite,
    endpoint,
    runtimeConnected,
    getChatById,
    ensureActiveChat,
    updateChat,
    touchChat,
    startRuntime,
    refresh,
    refreshRuntimeRuns: (includeEvents, target) => refreshRuntimeRunsRef.current(includeEvents, target),
    refreshBackgroundGoals: () => setBackgroundGoalRefreshSignal((current) => current + 1),
    handleRuntimeSessionFailure,
    setError: setChatRunError,
    prepareTurnContext,
    persistChatsNow,
    reportChatSaveError,
    traceSteerDelivery: developerOptionsEnabled
      ? (event) => console.debug("[vrcforge:steer-delivery]", event)
      : undefined,
    chats,
    sidebarChats,
    loadChat: loadCompleteChat,
    chatStorageReady,
    runtimeQueueVersion,
    hasPendingChildDelivery: (ownerSessionId) => subAgentTasksRef.current.some(
      (task) => task.parentSessionId === ownerSessionId && isParentDeliveryPending(task),
    ),
    bindRuntimeProviderConnection,
  });
  const localActivitySending = chatRunSending || compacting;
  const visibleQueued = useMemo(
    () => queued.filter((turn) => turn.chatId === activeChat?.id),
    [activeChat?.id, queued],
  );
  const {
    workspaceDiff,
    loadingWorkspaceDiff,
    workspaceDiffError,
    workspaceDiffReviewOpen,
    loadingWorkspaceDiffPatch,
    loadingUnityStatus,
    runtimeRuns,
    runtimeAttention,
    desktopActions,
    activeDesktopActions,
    desktopBridge,
    cancellingDesktopActionIds,
    agentGoals,
    agentProgress,
    agentQuestions,
    notifyPendingAgentQuestions,
    agentMemory,
    memoryReviewUnreadCount,
    memoryReviewNeedsAttention,
    unityRefreshError,
    runtimeNotice,
    setRuntimeNotice,
    refreshUnityStatus,
    refreshWorkspaceDiff,
    refreshRuntimeRuns,
    toggleWorkspaceDiffReview,
    prependDesktopAction,
    cancelDesktopAction,
    upsertAgentGoal,
    upsertAgentQuestion,
    updateAgentQuestionContinuation,
    patchRuntimeRun,
    upsertAgentMemory,
  } = useRuntimeWorkspace({
    endpoint,
    runtimeConnected,
    sessionId,
    activeRuntimeProjectPath,
    sending: localActivitySending,
    pendingApprovals,
    setBootstrap,
    setAgentApprovals,
    setError,
    chatForSessionId: (ownerSessionId) => sidebarChats.find((chat) => chat.sessionId === ownerSessionId),
  });
  const applyFollowupReceiptRef = useRef(applyFollowupReceipt);
  applyFollowupReceiptRef.current = applyFollowupReceipt;
  useEffect(() => {
    for (const run of runtimeRuns) applyFollowupReceiptRef.current(run);
  }, [runtimeRuns, queued]);
  const activeRuntimeCancelTarget = runtimeActivityCancelTarget(activityOwners, activeChat || displayChat || undefined, runtimeRuns, subAgentList?.tasks);
  const livePageChatId = !activeChat && activeRuntimeCancelTarget ? displayChat?.id : undefined;
  useEffect(() => {
    // The live reader appends only to fully loaded chats. Opening paged history can reveal an ongoing turn.
    if (livePageChatId) void loadCompleteChat(livePageChatId).catch(reportChatSaveError);
  }, [endpoint, livePageChatId]);
  const scopedAgentQuestions = hasAgentRuntimeScope
    ? filterQuestionsForRuntimeScope(agentQuestions, runtimeScope).filter((question) =>
        questionContinuationOwner(activityOwners, question)?.id === displayChat?.id)
    : [];
  const questionReview = useMemo(
    () => pendingQuestionReviewTargets(activityOwners, runtimeConnected ? agentQuestions : [], activeChatId),
    [activityOwners, runtimeConnected, agentQuestions, activeChatId],
  );
  const runtimeReviews = useMemo(() => runtimeReviewTargets(activityOwners, runtimeAttention, agentQuestions),
    [activityOwners, runtimeAttention, agentQuestions]);
  const runtimeReviewUnreadChatIds = useMemo(() => new Set(runtimeReviews.filter(({ chat, unread }) => unread
    && !(activeView === "chat" && chatContentVisible && chat.id === displayChat?.id)).map(({ chat }) => chat.id)),
  [activeView, chatContentVisible, displayChat?.id, runtimeReviews]);
  const openQuestionReview = (chat: ChatThread, questionId: string) => {
    openRuntimeChat(chat);
    setDismissedQuestionIds((current) => {
      if (!current.has(questionId)) return current;
      const next = new Set(current);
      next.delete(questionId);
      return next;
    });
    setPendingQuestionReply(null);
    setReviewQuestionReveal({ chatId: chat.id, questionId });
  };
  const openQuestionFromChat = (questionId: string) => {
    if (displayChat && scopedAgentQuestions.some((question) => question.questionId === questionId && question.status === "pending")) {
      openQuestionReview(displayChat, questionId);
    }
  };
  const openTodoOwner = (progress: AgentProgress) => {
    const owner = runtimeProgressOwner(progress, activityOwners);
    if (owner) openRuntimeChat(owner);
  };
  const pendingItemsByChat = new Map<string, RuntimePendingItem[]>();
  const addPendingItem = (chat: ChatThread, item: RuntimePendingItemTarget) => {
    const items = pendingItemsByChat.get(chat.id) ?? [];
    items.push({ ...item, chatTitle: chat.title || t("header.currentSession") });
    pendingItemsByChat.set(chat.id, items);
  };
  for (const { chat, question } of questionReview.targets) {
    const kind = question.kind === "visual_checkpoint" ? "acceptance" : question.sourceTool === "call_user" ? "userAction" : "question";
    addPendingItem(chat, {
      id: `question:${question.questionId}`, kind, title: question.question || question.header || t("questionCard.label"),
      onOpen: () => openQuestionReview(chat, question.questionId),
    });
  }
  for (const approval of agentApprovals ?? []) {
    const owner = pendingApprovalOwner(approval, activityOwners);
    if (owner && !owner.archived) addPendingItem(owner, {
      id: `approval:${approval.id}`, kind: "approval", title: presentApproval(approval, t).title,
      onOpen: () => openPendingApprovalOwner(approval),
    });
  }
  for (const { chat, run, kind } of runtimeReviews) {
    addPendingItem(chat, {
      id: `review:${chat.id}:${run.turnId}`, kind: "runtimeReview", reviewKind: kind,
      onOpen: () => {
        openRuntimeChat(chat);
        setReviewTurnReveal({ chatId: chat.id, clientTurnId: run.clientTurnId, turnId: run.turnId });
        if (!runtimeTurnItemForChat(chat, run)) void readContextChat(chat.id).then(owner => {
          const item = runtimeTurnItemForChat(owner, run);
          if (item) return openPersistedChat(chat.id, item.id);
        }).catch(reportChatSaveError);
      },
    });
  }
  const pendingRuntimeItems = [...pendingItemsByChat.values()].flat();
  const selectedForeground = foreground.find(({ turn }) => turn.chatId === activeChatId);
  const selectedForegroundTurn = selectedForeground?.turn;
  const activeTodoIds = useMemo(() => runtimeConnected
    ? activeRuntimeTodoIds(agentProgress, displayChat, runtimeRuns, selectedForegroundTurn?.clientTurnId)
    : undefined, [runtimeConnected, agentProgress, displayChat, runtimeRuns, selectedForegroundTurn?.clientTurnId]);
  const selectedCompaction = compacting && activeChat?.compaction?.status === "compacting";
  const sending = Boolean(selectedForegroundTurn || selectedCompaction || activeRuntimeCancelTarget);
  const predictionProvider = normalizeProviderForContext(providerSnapshot.provider);
  const inputPredictionModel = inputPredictionModels[predictionProvider] || "";
  const effectivePredictionModel = inputPredictionModel || providerSnapshot.model;
  const predictionReasoningKey = JSON.stringify([predictionProvider, effectivePredictionModel]);
  const predictionReasoningEffort = inputPredictionReasoning[predictionReasoningKey] || "";
  const predictionChat = activeChat ?? displayChat;
  const latestPredictionReply = useMemo(() => predictionChat && inputPredictionEnabled
    ? predictionTurnForChat(endpoint, predictionChat, scopedAgentQuestions, pendingApprovalItems) : undefined,
  [predictionChat, endpoint, inputPredictionEnabled, scopedAgentQuestions, pendingApprovalItems]);
  const onForegroundPrediction = useRef<(chatId: string, sessionId: string, turnId: string, since: number) => void>();
  const predictionOptions = {
    endpoint,
    owner: chatInputPredictionOwner(endpoint, activeChatId, predictionChat?.sessionId || ""),
    provider: providerSnapshot.provider,
    model: effectivePredictionModel,
    reasoningEffort: predictionReasoningEffort,
    eligible: inputPredictionEnabled && activeView === "chat" && runtimeConnected && providerConfigured
      && Boolean(predictionChat?.sessionId) && !visibleQueued.length
      && !attachmentsLoading && !pendingReplyQuestionId && !editingMessage,
    busy: Boolean(activeChatPending || sending),
    latestReply: latestPredictionReply,
  };
  onForegroundPrediction.current = (chatId, sessionId, turnId, since) => {
    if (!inputPredictionEnabled || !runtimeConnected || !providerConfigured) return;
    const chat = getChatById(chatId);
    if (!chat || chat.sessionId !== sessionId || chat.compaction?.status === "compacting"
      || queued.some(turn => turn.chatId === chatId) || pendingQuestionReply?.chatId === chatId
      || editingMessage?.chatId === chatId || (activeChatId === chatId && attachmentLoadsRef.current)) return;
    const owner = chatInputPredictionOwner(endpoint, chatId, sessionId);
    if (since < predictionActivityTime(owner)) return;
    const draft = composerDraft.store.read(`chat:${chatId}`);
    if (draft.input || draft.attachments.length) return;
    const turn = predictionTurnForChat(endpoint, chat, agentQuestions, agentApprovals ?? []);
    if (turn?.turnId === turnId) scheduleInputPrediction({ ...predictionOptions, owner }, turn);
  };
  onPredictionResumeRef.current = (event, chatId, liveReceipt) => {
    if (!event.sessionId || !event.turnId || event.dispatchStopped || event.continuationSource === "foreground_interrupted") return;
    if (!liveReceipt && !(Date.parse(event.completedAt || "") >= predictionStartedAt)) return;
    onForegroundPrediction.current?.(chatId, event.sessionId, event.turnId, Date.parse(event.startedAt || ""));
  };
  const runtimeAwareChatSidebar = useMemo(() => {
    const visibleChatId = activeView === "chat" ? activeChatId : "";
    const activityByChat = new Map(chatSidebar.activityByChat);
    for (const chat of chats) {
      if (!chat.items.some((item) => item.type === "streaming" && isExternalRuntimeStream(item))) continue;
      const activity = chatSidebarActivity(chat, visibleChatId, runtimeRuns);
      if (activity) activityByChat.set(chat.id, activity);
      else activityByChat.delete(chat.id);
    }
    return { ...chatSidebar, activityByChat };
  }, [activeChatId, activeView, chatSidebar, chats, runtimeRuns]);
  const applyQuestionRuntimeDelta = useQuestionContinuationActivity({
    getChatById,
    chats,
    questions: agentQuestions,
    runs: runtimeRuns,
    updateChat,
    settledContinuationKeys: settledQuestionContinuationKeysRef.current,
  });
  const applyExternalRuntimeDelta = useRuntimeTurnActivity({
    getChatById,
    endpoint, runtimeConnected, chats, runs: runtimeRuns, updateChat,
    deliver: deliverRuntimeTurnContinuation, recoverySignal: bootstrap, historyOwnsBackfill: true,
  });
  const queuedFollowupSessionIds = useMemo(() => new Set(queued.map((turn) => (
    turn.sessionId || chats.find((chat) => chat.id === turn.chatId)?.sessionId || ""
  )).filter(Boolean)), [chats, queued]);
  const pendingParentWorkSessionIds = useMemo(() => new Set([
    ...(subAgentList?.tasks || []).flatMap((task) => (
      task.parentSessionId && isParentDeliveryPending(task) ? [task.parentSessionId] : []
    )),
    ...agentQuestions.flatMap((question) => {
      const projected = projectAgentQuestionContinuation(question, runtimeRuns);
      const status = questionContinuationDisplay(projected);
      const questionSessionId = projected.runtimeContinuation?.sessionId || projected.sessionId || "";
      return questionSessionId && status !== "settled" ? [questionSessionId] : [];
    }),
  ]), [agentQuestions, runtimeRuns, subAgentList]);
  const previousPendingParentWorkSessionIdsRef = useRef(new Set<string>());
  const resumeQueuedTurnsRef = useRef(resumeQueuedTurns);
  resumeQueuedTurnsRef.current = resumeQueuedTurns;
  const queuedFollowupSessionKey = [...queuedFollowupSessionIds].sort().join("|");
  const pendingParentWorkSessionKey = [...pendingParentWorkSessionIds].sort().join("|");
  useEffect(() => {
    const wasPending = previousPendingParentWorkSessionIdsRef.current;
    const settledParentWork = [...wasPending].some((targetSessionId) => (
      queuedFollowupSessionIds.has(targetSessionId)
      && !pendingParentWorkSessionIds.has(targetSessionId)
    ));
    previousPendingParentWorkSessionIdsRef.current = new Set(pendingParentWorkSessionIds);
    if (settledParentWork) void resumeQueuedTurnsRef.current();
  }, [pendingParentWorkSessionKey, queuedFollowupSessionKey]);
  const activeAgentGoal = useMemo(() => {
    const currentSessionId = activeChat?.sessionId || sessionId;
    return agentGoals.find((goal) => {
      const status = String(goal.status || "").toLowerCase();
      if (status !== "active" && status !== "paused" && status !== "blocked") return false;
      if (goal.chatId) return goal.chatId === activeChatId;
      return Boolean(currentSessionId && goal.sessionId === currentSessionId);
    }) || null;
  }, [activeChat?.sessionId, activeChatId, agentGoals, sessionId]);
  refreshRuntimeRunsRef.current = refreshRuntimeRuns;
  const {
    state: backgroundGoalState,
    onCatchUpRendered: onBackgroundGoalCatchUpRendered,
    onProviderWarningsRendered: onBackgroundGoalProviderWarningsRendered,
    dismissCatchUp: dismissBackgroundGoalCatchUp,
  } = useBackgroundGoalRuns({
    endpoint,
    runtimeConnected,
    chatAvailable,
    ownerChatVisible: activeView === "chat" && Boolean(activeChatId) && chatContentVisible,
    activeChatId,
    refreshSignal: backgroundGoalRefreshSignal,
    notificationsEnabled: backgroundGoalNotificationsEnabled,
    onGoalDelivery: async (goal, delivery) => {
      const targetChat = await loadCompleteChat(delivery.chatId).catch(() => undefined);
      if (!targetChat || compacting) {
        return "retry";
      }
      // 唤醒后的续跑走原聊天的可见运行队列，不能误投到当前打开的聊天。
      if (goal) {
        upsertAgentGoal(goal);
      }
      const resumePrompt = (delivery.resumePrompt || "").trim();
      if (delivery.response) {
        const response = delivery.response;
        const completedAt = delivery.completedAt || response.completedAt;
        updateChat(targetChat.id, (chat) => applyContextPressureReceipt({
          ...touchChat(chat, completedAt),
          sessionId: response.sessionId || response.session_id || chat.sessionId,
          title: chat.title || goal?.title || t("chat.backgroundGoalResumed"),
          items: [
            ...chat.items.filter(
              (item) => item.id !== delivery.userItemId && item.id !== delivery.agentItemId && item.type !== "streaming",
            ),
            goalRunTrigger(delivery, resumePrompt),
            {
              id: delivery.agentItemId,
              type: "agent",
              ...chatTurnFields(response),
              elapsedSeconds: 1,
              providerLabel: delivery.providerLabel || providerSnapshot.providerLabel,
              model: delivery.model || providerSnapshot.model,
              ...(completedAt ? { completedAt } : {}),
            },
          ],
        }, response.contextCompaction, response.turnId || response.turn_id || delivery.clientTurnId));
        try {
          await persistChatsNow(delivery.chatId);
          return "persisted";
        } catch {
          return "retry";
        }
      }
      const turn: QueuedTurn = {
        id: delivery.clientTurnId,
        text: resumePrompt,
        attachments: [],
        providerLabel: providerSnapshot.providerLabel,
        provider: providerSnapshot.provider,
        model: providerSnapshot.model,
        chatId: delivery.chatId,
        sessionId: delivery.sessionId || targetChat.sessionId || undefined,
        projectPath: delivery.projectRoot || targetChat.projectPath || undefined,
        goalDelivery: {
          deliveryId: delivery.deliveryId,
          userItemId: delivery.userItemId,
          agentItemId: delivery.agentItemId,
        },
      };
      const succeeded = await runBackgroundTurn(targetChat.id, turn);
      if (!succeeded) {
        return "retry";
      }
      try {
        await persistChatsNow(delivery.chatId);
      } catch {
        return "retry";
      }
      setRuntimeNotice(t("goal.woken", { title: goal?.title || delivery.goalId || "" }));
      return "persisted";
    },
  });
  useTaskbarUnreadBadge({
    chats,
    runs: runtimeRuns,
    deliveries: backgroundGoalState?.unread,
    approvals: runtimeConnected && bootstrap?.approvalsState?.ok !== false ? bootstrap?.approvals : undefined,
    externalConfirmationCount: externalMcpApprovalItems.length,
    pendingQuestionIds: questionReview.questionIds,
  });
  useEffect(() => {
    if (!editingMessage || editingMessage.chatId === activeChatId) {
      return;
    }
    setEditingMessage(null);
    setRuntimeNotice("");
  }, [activeChatId, editingMessage, setRuntimeNotice]);
  const {
    checkpoints,
    interruptedRecoveries,
    workspaceRecoveries,
    adjustmentCheckpoints,
    checkpointPreview,
    recoveryPreview,
    adjustmentPreview,
    loadingCheckpoints,
    restoringCheckpointId,
    recoveryBusyId,
    adjustmentBusyId,
    checkpointMessage,
    recoveryMessage,
    recoveryRecheckFailure,
    adjustmentMessage,
    openCheckpoints,
    loadCheckpoints,
    loadInterruptedRecoveries,
    previewCheckpoint,
    restoreCheckpoint,
    previewRecovery,
    recheckRecovery,
    closeRecoveryPreview,
    restoreRecovery,
    exportRecoveryBundle,
    resolveRecovery,
    createAdjustment,
    renameAdjustment,
    previewAdjustment,
    selectAdjustment,
    applyAdjustment,
    overwriteAdjustment,
    removeAdjustment,
  } = useCheckpointWorkspaceController({
    endpoint,
    runtimeConnected,
    activeView,
    activeProjectPath: workspaceProjectPath,
    setActiveView,
    startRuntime,
    refresh,
    setError,
  });
  const {
    approvalActions,
    pendingApprovalForResponse,
    modifyApprovalInComposer,
    approveShell,
    rejectShell,
  } = useApprovalExecution({
    endpoint,
    activeRuntimeProjectPath,
    activeChatId,
    activeView,
    pendingApprovalItems: projectPendingApprovalItems,
    externalApprovalItems: externalMcpApprovalItems,
    setRuntimeNotice,
    setError,
    onDesktopAction: presentDesktopScreenshot,
    appendToChat,
    chatIdForSessionId: (ownerSessionId) =>
      chats.find((chat) => chat.sessionId === ownerSessionId)?.id || "",
    refresh,
    refreshRuntimeRuns,
    loadCheckpoints,
    reloadChatStorageState,
  });
  pendingApprovalsRef.current = projectPendingApprovalItems;

  useEffect(() => {
    if (agentApprovals === null) {
      return;
    }
    const pendingIds = new Set(pendingApprovalItems.map((approval) => approval.id));
    for (const approvalId of knownApprovalNotificationIdsRef.current) {
      if (!pendingIds.has(approvalId)) {
        knownApprovalNotificationIdsRef.current.delete(approvalId);
      }
    }
    for (const approvalId of exhaustedApprovalNotificationIdsRef.current) {
      if (!pendingIds.has(approvalId)) {
        exhaustedApprovalNotificationIdsRef.current.delete(approvalId);
      }
    }
    for (const approval of pendingApprovalItems) {
      if (
        knownApprovalNotificationIdsRef.current.has(approval.id) ||
        exhaustedApprovalNotificationIdsRef.current.has(approval.id) ||
        !isTauriRuntime()
      ) {
        continue;
      }
      knownApprovalNotificationIdsRef.current.add(approval.id);
      const presentation = presentApproval(approval, t);
      const notify = () =>
        showApprovalNotification(
          approval,
          t("approval.notificationTitle"),
          t("approval.notificationBody", { summary: presentation.notificationSummary }),
        );
      void notify().catch(() =>
        new Promise<void>((resolve) => window.setTimeout(resolve, 1_500))
          .then(() => {
            if (!pendingApprovalsRef.current.some((item) => item.id === approval.id)) {
              knownApprovalNotificationIdsRef.current.delete(approval.id);
              return;
            }
            return notify();
          })
          .catch((cause) => {
            knownApprovalNotificationIdsRef.current.delete(approval.id);
            exhaustedApprovalNotificationIdsRef.current.add(approval.id);
            setError(actionErrorMessage("appActionError.notifyApproval", cause));
          }),
        );
    }
  }, [agentApprovals, pendingApprovalItems, actionErrorMessage, t]);

  useEffect(() => {
    if (!isTauriRuntime()) {
      return;
    }
    let active = true;
    let unlistenQuestionAction: (() => void) | null = null;
    void listen<unknown>(AGENT_QUESTION_NOTIFICATION_ACTION_EVENT, (event) => {
      const action = parseAgentQuestionNotificationAction(event.payload);
      if (!action || !active) return;
      let chat = sidebarChats.find((item) => item.id === action.chatId);
      void (async () => {
        let question = agentQuestions.find((item) => item.questionId === action.questionId);
        if (!question || !chat) {
          const result = await fetchAgentQuestions(endpoint, {
            sessionId: chat?.sessionId,
            projectRoot: chat?.projectPath || undefined,
            includeAnswered: true,
            limit: 1000,
          });
          question = result.questions.find((item) => item.questionId === action.questionId);
          if (!chat && question?.sessionId) {
            chat = sidebarChats.find((item) => item.sessionId === question?.sessionId);
          }
        }
        if (!active || !question) return;
        upsertAgentQuestion(question, true);
        const questionSessionId = String(question.sessionId || "").trim();
        const chatSessionId = String(chat?.sessionId || "").trim();
        if (!questionSessionId || !chat || !chatSessionId || questionSessionId !== chatSessionId) {
          if (!chat) setActiveView("chat");
          return;
        }
        if (question.status === "pending") {
          const owner = questionContinuationOwner(activityOwners, question) ?? await loadQuestionOwner(question);
          if (active && owner && !owner.archived) openQuestionReview(owner, question.questionId);
        }
      })().catch((cause) => active && setError(actionErrorMessage("appActionError.openQuestion", cause)));
    })
      .then((unlisten) => {
        if (active) {
          unlistenQuestionAction = unlisten;
        } else {
          unlisten();
        }
      })
      .catch((cause) => active && setError(actionErrorMessage("appActionError.questionNotificationLink", cause)));
    return () => {
      active = false;
      unlistenQuestionAction?.();
    };
  }, [agentQuestions, sidebarChats, activityOwners, endpoint, openRuntimeChat, setActiveView, setError, actionErrorMessage]);

  useEffect(() => {
    if (!isTauriRuntime()) {
      return;
    }
    let active = true;
    let unlistenAction: (() => void) | null = null;
    void listen<unknown>("vrcforge-approval-notification-action", (event) => {
      const action = parseApprovalNotificationAction(event.payload);
      if (!action || !active) {
        return;
      }
      void (async () => {
        // A native toast is only a wake/deep-link hint. Re-read the backend
        // authority before exposing the card so a stale local event can never
        // resurrect a decision that completed in another window/process.
        const latest = await fetchAgentApprovals(endpoint);
        if (!active) {
          return;
        }
        setAgentApprovals(latest.approvals);
        const approval = latest.approvals.find(
          (item) => item.id === action.approvalId && String(item.status || "").trim().toLowerCase() === "pending",
        );
        if (!approval) {
          setError(t("approval.notificationExpired"));
          return;
        }
        if (!openPendingApprovalOwner(approval)) {
          setError(t("approval.notificationFailed"));
        }
      })().catch((cause) => {
        if (active) {
          setError(actionErrorMessage("approval.notificationFailed", cause));
        }
      });
    })
      .then((unlisten) => {
        if (active) {
          unlistenAction = unlisten;
        } else {
          unlisten();
        }
      })
      .catch((cause) => active && setError(actionErrorMessage("appActionError.approvalNotificationLink", cause)));
    return () => {
      active = false;
      unlistenAction?.();
    };
  }, [endpoint, openPendingApprovalOwner, actionErrorMessage, t]);
  const currentModelInfo = useMemo(
    () => {
      const modelScopeMatches =
        modelOptionsScope &&
        normalizeProviderForContext(modelOptionsScope.provider) === normalizeProviderForContext(providerSnapshot.provider) &&
        modelOptionsScope.baseUrl.trim() === savedBaseUrl.trim();
      return modelScopeMatches ? findProviderModelInfo(modelOptions, providerSnapshot.model) : undefined;
    },
    [modelOptions, modelOptionsScope, providerSnapshot.model, providerSnapshot.provider, savedBaseUrl],
  );
  const fallbackContextModel = apiConfig?.contextWindowSource ? undefined : currentModelInfo;
  const fallbackContextWindow = apiConfig?.contextWindowSource === "default"
    ? undefined : apiConfig?.effectiveContextWindow ?? apiConfig?.contextWindow;
  const selectedContextWindow = resolveContextLimit(fallbackContextModel, fallbackContextWindow);
  const contextChat = activeChat ?? displayChat;
  const contextItems = contextChat?.items;
  const latestContextUsage = useMemo(() => contextItems && latestAgentContextUsage(contextItems), [contextItems]);
  const contextUsage = useMemo(() => {
    if (!apiConfig && !smokeMode) {
      return undefined;
    }
    let stream: Extract<ConversationItem, { type: "streaming" }> | undefined;
    const items = contextChat?.items || [];
    for (let index = items.length - 1; index >= 0; index -= 1) {
      const item = items[index];
      if (item.type === "streaming" && !item.forkInherited) {
        stream = item;
        break;
      }
    }
    const live = stream?.contextUsage;
    const usage = buildChatContextUsage(
      live ?? latestContextUsage,
      contextChat,
      live?.provider || providerSnapshot.provider,
      live?.model || providerSnapshot.model,
      fallbackContextModel,
      t,
      fallbackContextWindow,
    );
    return stream && !live && usage?.source === "provider_usage" ? { ...usage, previousTurn: true } : usage;
  }, [apiConfig, contextChat, fallbackContextModel, fallbackContextWindow, latestContextUsage, providerSnapshot.model, providerSnapshot.provider, smokeMode, t]);
  const compactDebugEntries = useMemo(
    () =>
      (activeChat?.items || [])
        .filter((item): item is Extract<ConversationItem, { type: "compact" }> => item.type === "compact" && Boolean(item.detail))
        .map((item) => ({
          id: item.id,
          text: item.detail || "",
          entryCount: item.entryCount,
          createdAt: item.createdAt,
        })),
    [activeChat?.items],
  );
  const userAttachmentSources = useMemo<UserAttachmentSource[]>(() => {
    const seen = new Set<string>();
    const sources: UserAttachmentSource[] = [];
    const register = (source: UserAttachmentSource | undefined | null) => {
      if (!source || !source.id || !source.name) {
        return;
      }
      const normalizedSize = Number.isSafeInteger(source.size) && source.size >= 0 ? source.size : 0;
      const dedupeKey = `${source.id}\u0000${source.name}\u0000${source.type}\u0000${normalizedSize}`;
      if (seen.has(dedupeKey)) {
        return;
      }
      seen.add(dedupeKey);
      sources.push({ ...source, size: normalizedSize, type: source.type || "file" });
    };
    for (const item of activeChat?.items || []) {
      if (item.type !== "user" || !item.attachments?.length) {
        continue;
      }
      for (const attachment of item.attachments) {
        register({
          id: attachment.id,
          name: attachment.name,
          type: attachment.type || "file",
          size: attachment.size,
          messageId: item.id,
          attachment,
        });
      }
    }
    for (const attachment of activeChat?.compactedAttachmentRefs || []) {
      register({
        id: attachment.id,
        name: attachment.name,
        type: attachment.type || "file",
        size: attachment.size,
        attachment: {
          id: attachment.id,
          name: attachment.name,
          type: attachment.type || "file",
          size: attachment.size,
          payloadKind: attachment.payloadKind,
          payloadHash: attachment.payloadHash,
          vaultPayloadHash: attachment.vaultPayloadHash,
          vaultKind: attachment.vaultKind,
          truncated: attachment.truncated,
        },
      });
    }
    return sources;
  }, [activeChat?.id, activeChat?.items, activeChat?.compactedAttachmentRefs]);

  function locateUserAttachmentSource(source: UserAttachmentSource) {
    setActiveView("chat");
    setSelectedSubAgentPanelOpen(false);
    if (!source.messageId) {
      return;
    }
    window.setTimeout(() => {
      document.querySelector<HTMLElement>(`[data-conversation-item-id="${source.messageId?.replace(/["\\]/g, "\\$&")}"]`)
        ?.scrollIntoView({ block: "center", behavior: "smooth" });
    }, 0);
  }

  function openUserAttachmentSource(source: UserAttachmentSource) {
    locateUserAttachmentSource(source);
    if (!source.messageId || !source.attachment?.dataUrl || !source.attachment.type.startsWith("image/")) {
      return;
    }
    window.setTimeout(() => {
      window.dispatchEvent(new CustomEvent("vrcforge-open-chat-attachment", {
        detail: { messageId: source.messageId, attachmentId: source.attachment?.id },
      }));
    }, 0);
  }
  const subAgentTasks = subAgentList?.tasks ?? [];
  subAgentTasksRef.current = subAgentTasks;
  const subAgentParentChatId = activeChatId;
  subAgentParentChatRef.current = subAgentParentChatId;
  const activeSubAgentTasks = useMemo(() => {
    return subAgentParentChatId ? subAgentTasks.filter((task) => task.parentChatId === subAgentParentChatId) : [];
  }, [subAgentParentChatId, subAgentTasks]);
  const scopeRead = subAgentListRead?.parentChatId === subAgentParentChatId ? subAgentListRead : null;
  const subAgentListError = scopeRead?.error || "";
  const loadingSubAgents = runtimeConnected && Boolean(subAgentParentChatId) && !scopeRead && !activeSubAgentTasks.length;
  const subAgentTimelineCache = useMemo<SubAgentTimelineCache>(() => new Map(), [endpoint, subAgentParentChatId]);
  const retryCandidateId = visibleActionIds.retry;
  const latestRetryableItemId = displayChat && retryCandidateId
    && !pendingConversationRetry(displayChat, retryCandidateId, activeSubAgentTasks, runtimeRuns) ? retryCandidateId : "";
  const retryState = { chatId: activeChatId, busy: sending || compacting || visibleQueued.length > 0, runs: runtimeRuns };
  const retryStateRef = useRef(retryState);
  retryStateRef.current = retryState;
  const hasRunningSubAgents = subAgentTasks.some((task) =>
    ["queued", "running", "cancelling"].includes(task.status) || isParentDeliveryPending(task));
  const activeProjectName =
    projectDisplayLabel(projectItems.find((project) => normalizeProjectPathKey(projectKey(project)) === normalizeProjectPathKey(activeProjectPath))) ||
    (activeProjectPath ? shortPath(activeProjectPath) : "");
  const rightSidebarVisible = sidebarsVisible && activeView === "chat";
  const effectiveLeftPaneWidth = leftSidebarCollapsed ? 0 : layoutPaneWidths.left;
  const subAgentSidebarActive = subAgentSidebarOpen || selectedSubAgentPanelOpen;
  const centerPaneMinimum = subAgentSidebarActive ? 360 : MIN_CENTER_PANE_WIDTH;
  const rightPaneMaximum = subAgentSidebarActive
    ? Math.max(MIN_RIGHT_PANE_WIDTH, window.innerWidth - effectiveLeftPaneWidth - RESIZE_HANDLE_WIDTH * 2 - centerPaneMinimum)
    : MAX_RIGHT_PANE_WIDTH;
  const effectiveRightPaneWidth = !rightSidebarVisible || rightSidebarCollapsed ? 0 : subAgentSidebarActive
    ? clampNumber(subAgentPaneWidth, MIN_RIGHT_PANE_WIDTH, rightPaneMaximum) : layoutPaneWidths.right;
  useEffect(() => {
    if (subAgentSidebarActive) setRightSidebarCollapsed(false);
  }, [subAgentSidebarOpen, selectedSubAgentPanelOpen, selectedSubAgent?.id]);
  useEffect(() => {
    const syncResponsiveSidebars = () => {
      if (!userToggledLeftSidebarRef.current) {
        if (window.innerWidth > 0 && window.innerWidth < LEFT_AUTO_COLLAPSE_WIDTH) {
          setLeftSidebarCollapsed(true);
        } else if (window.innerWidth >= LEFT_AUTO_RESTORE_WIDTH) {
          setLeftSidebarCollapsed(false);
        }
      }
      if (!userToggledRightSidebarRef.current && !subAgentSidebarActive && !pendingApprovalPanelOpen) {
        if (window.innerWidth > 0 && window.innerWidth < RIGHT_AUTO_COLLAPSE_WIDTH) {
          setRightSidebarCollapsed(true);
        } else if (window.innerWidth >= RIGHT_AUTO_RESTORE_WIDTH) {
          setRightSidebarCollapsed(false);
        }
      }
    };
    window.addEventListener("resize", syncResponsiveSidebars);
    return () => window.removeEventListener("resize", syncResponsiveSidebars);
  }, [subAgentSidebarActive, pendingApprovalPanelOpen]);
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (showProjectModal || (showOnboarding && !onboardingMinimized)) return;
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
  }, [onboardingMinimized, rightSidebarVisible, showOnboarding, showProjectModal, toggleLeftSidebar, toggleRightSidebar]);
  useEffect(() => {
    if (!subAgentSidebarActive) return;
    const fitPane = () => setSubAgentPaneWidth((width) => Math.min(width,
      Math.max(MIN_RIGHT_PANE_WIDTH, window.innerWidth - effectiveLeftPaneWidth - RESIZE_HANDLE_WIDTH * 2 - 360)));
    window.addEventListener("resize", fitPane);
    return () => window.removeEventListener("resize", fitPane);
  }, [subAgentSidebarActive, effectiveLeftPaneWidth]);
  useEffect(() => {
    if (!rightSidebarVisible || showProjectModal || (showOnboarding && !onboardingMinimized)) return;
    const newApprovals = externalMcpApprovalItems.filter(({ id }) => !revealedExternalApprovalIds.current.has(id));
    if (newApprovals.length === 0) return;
    for (const { id } of newApprovals) revealedExternalApprovalIds.current.add(id);
    setSubAgentSidebarOpen(false);
    setSelectedSubAgentPanelOpen(false);
    setRightSidebarCollapsed(false);
    setPendingApprovalPanelOpen(true);
  }, [rightSidebarVisible, showProjectModal, showOnboarding, onboardingMinimized, externalMcpApprovalItems]);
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
  const hasScopedUnityProject = workspaceProjectType === "unity" && Boolean(workspaceProjectPath);
  const probeWorkspaceUnity = hasScopedUnityProject && runtimeConnected
    && (activeView === "chat" || (rightSidebarVisible && !rightSidebarCollapsed && !subAgentSidebarActive));
  const scopedUnityReadiness = useScopedUnityReadiness(endpoint, workspaceUnityProjectPath, probeWorkspaceUnity);
  const workspaceTools = scopedUnityReadiness.components.vrcForgeUnityTools;
  const vrcForgeToolsCount = getHealthDetailNumber(workspaceTools?.detail, "vrcForgeToolsCount");
  const vrcForgeToolsReady = isVrcForgeUnityToolsReady(runtimeConnected, workspaceTools);
  const onboardingUnityToolsReady = onboardingSelectedProjectReady && vrcForgeToolsReady;
  const composerActions = useMemo<ComposerAction[]>(
    () => {
      const actions: ComposerAction[] = [{ id: "attach", label: t("composerAction.attach"), description: t("composerAction.attachDesc") }];
      if (vrcForgeToolsReady) {
        actions.push({
          id: "screenshot",
          label: t("composerAction.screenshot"),
          description: t("composerAction.screenshotDesc"),
        });
      }
      if (unityBoundChat || (developerOptionsEnabled && computerUseEnabled)) {
        actions.push({
          id: "desktop",
          label: t("composerAction.desktop"),
          description: t("composerAction.desktopDesc"),
        });
      }
      return actions;
    },
    [computerUseEnabled, developerOptionsEnabled, t, unityBoundChat, vrcForgeToolsReady],
  );
  const { healthErrors, healthWarnings, showDoctorPrompt, dismissDoctorPrompt } = useDoctorStartupPrompt(
    endpoint, runtimeConnected, bootstrap?.health, workspaceUnityProjectPath, scopedUnityReadiness.components,
  );
  const showDoctorStartupPrompt = activeView !== "doctor" && (hasStartupIssue || showDoctorPrompt);
  const unboundWorkspace = !workspaceProjectPath && (!activeChatPending || Boolean(workspaceChat));
  const sidebarProjectPath = unboundWorkspace ? authoritativeSelectedProjectPath : workspaceProjectPath;
  const sidebarProjectType = unboundWorkspace && sidebarProjectPath ? "unity" : workspaceProjectType;
  const unityHealthComponents = hasScopedUnityProject ? scopedUnityReadiness.components : unboundWorkspace ? healthComponents : {};
  const selectedProjectComponent = sidebarProjectType === "general"
    ? { status: sidebarProjectPath ? "ok" : "unknown" }
    : unityHealthComponents.selectedUnityProject;
  const backendComponent = healthComponents.backend;
  const mcpPackageComponent = unityHealthComponents.mcpPackageConfigured;
  const unityBridgeComponent = unityHealthComponents.unityMcpBridgeReachable;
  const unityInstanceComponent = unityHealthComponents.unityMcpInstance;
  const unityToolsComponent = unityHealthComponents.vrcForgeUnityTools;
  const externalAgentComponent = healthComponents.externalAgentConnection;
  const authorizationStatus = resolveRuntimeAuthorizationStatus({
    runtimeConnected,
    externalAgentComponent,
    apiConfig,
    providerTestPassed: providerTestPassedForPersistedConfig,
    providerConnectedAt,
    providerRuntimeConnectedAt,
  });
  const localizeHealthMessage = useCallback(
    (message?: string) => localizeRuntimeHealthMessage(t, message),
    [t],
  );
  const authoritativeProjectName = projectDisplayLabel(
    projectItems.find(
      (project) => normalizeProjectPathKey(projectKey(project)) === normalizeProjectPathKey(authoritativeSelectedProjectPath),
    ),
  );
  const workspaceProjectLabel = sidebarProjectPath
    ? projectDisplayLabel(projectItems.find(
        (project) => normalizeProjectPathKey(projectKey(project)) === normalizeProjectPathKey(sidebarProjectPath),
      )) || shortPath(sidebarProjectPath)
    : t("workspace.noProjectSelected");
  async function loadQuestionOwner(question: AgentQuestion) {
    const ownerSessionId = question.runtimeContinuation?.sessionId || question.sessionId;
    const candidates = sidebarChats.filter((chat) => chat.sessionId === ownerSessionId);
    const loaded = await Promise.all(candidates.map((chat) =>
      candidates.length > 1 ? readContextChat(chat.id) : loadCompleteChat(chat.id)));
    if (loaded.some((chat) => !chat)) return undefined;
    return questionContinuationOwner(loaded.filter((chat): chat is ChatThread => Boolean(chat)), question);
  }
  const persistQuestionAnswer = (chatId: string, answerItem: Extract<ConversationItem, { type: "question_answer" }>) => {
    updateChat(chatId, (chat) => {
      const index = chat.items.findIndex((item) => item.type === "question_answer" && item.id === answerItem.id);
      if (index < 0) return { ...chat, items: [...chat.items, answerItem] };
      const items = [...chat.items];
      items[index] = answerItem;
      return { ...chat, items };
    });
    void persistChatsNow(chatId).catch(reportChatSaveError);
  };
  const answerRuntimeQuestion = async (questionId: string, optionId: string, value: string) => {
    setActiveView("chat");
    const answeredQuestion = agentQuestions.find((item) => item.questionId === questionId);
    if (!answeredQuestion) return;
    try {
      const answerChat = await loadQuestionOwner(answeredQuestion);
      const payload = await answerAgentQuestion(endpoint, questionId, {
        answer: value,
        selectedOptionId: optionId,
        sessionId: answeredQuestion.sessionId || answerChat?.sessionId,
        projectRoot: answeredQuestion.projectRoot || answerChat?.projectPath || undefined,
      });
      upsertAgentQuestion({
        ...payload.question,
        runtimeContinuation: payload.runtimeContinuation
          ? { ...payload.runtimeContinuation, sessionId: payload.runtimeContinuation.sessionId || answeredQuestion.sessionId }
          : answeredQuestion.runtimeContinuation,
      }, true);
      void refreshRuntimeRuns(false);
      const answerItem = questionAnswerItem(payload.question, payload.question.answer || value);
      if (answerChat) {
        persistQuestionAnswer(answerChat.id, answerItem);
      }
    } catch (cause) {
      const message = actionErrorMessage("appActionError.sendAnswer", cause);
      setError(message);
      throw new Error(message);
    }
  };
  const replyToAgentQuestionInComposer = (questionId: string) => {
    if (!displayChat || !scopedAgentQuestions.some((question) => question.questionId === questionId && question.status === "pending")) return;
    setPendingQuestionReply({ chatId: displayChat.id, questionId });
    setActiveView("chat");
  };
  const stopRuntimeQuestionContinuation = async (question: AgentQuestion) => {
    const continuation = question.runtimeContinuation;
    if (!continuation || !["queued", "running"].includes(String(continuation.status || "").toLowerCase())) return;
    const target = questionContinuationCancelTarget(question);
    if (!target) return;
    const previousStatus = String(question.runtimeContinuationStatus || continuation.status || "").toLowerCase();
    updateAgentQuestionContinuation(question.questionId, {
      status: "cancelling",
      turnId: target.turnId,
      clientTurnId: target.clientTurnId,
    });
    const result = await stopObservedRuntimeTurn(target, "user_stop_question_continuation");
    if (!result.ok) {
      if (previousStatus) {
        updateAgentQuestionContinuation(question.questionId, {
          status: previousStatus,
          turnId: target.turnId,
          clientTurnId: target.clientTurnId,
        });
      }
      return;
    }
    if (result.dispatchStopped || result.alreadyTerminal) {
      const settledStatus = result.alreadyTerminal && result.status
        ? questionContinuationStatus(String(result.status).toLowerCase())
        : "cancelled";
      updateAgentQuestionContinuation(question.questionId, {
        status: settledStatus,
        turnId: result.turnId || target.turnId,
        clientTurnId: target.clientTurnId,
      });
    }
  };
  const projectPromptTitle = activeProjectPath && activeProjectName ? t("chat.promptTitle", { name: activeProjectName }) : t("chat.promptTitleDefault");
  const emptyProjectState = useMemo(
    () =>
      buildEmptyProjectState({
        t,
        projectCount: projectItems.length,
        loading,
        error,
        hasStartupIssue,
        runtimeConnected,
      }),
    [error, hasStartupIssue, loading, projectItems.length, runtimeConnected, t],
  );
  const markLeftSidebarMounted = useCallback(() => setLeftSidebarMounted(true), []);
  const markRightSidebarMounted = useCallback(() => setRightSidebarMounted(true), []);

  useLayoutEffect(() => {
    const metrics = ((window as any).__vrcforgeStartupMetrics ||= {});
    metrics.shellCommittedMs ??= Math.round(performance.now());
    document.documentElement.dataset.vrcforgeShell = "ready";
    let paintedFrame = 0;
    const committedFrame = window.requestAnimationFrame(() => {
      paintedFrame = window.requestAnimationFrame(() => {
        metrics.shellPaintedMs ??= Math.round(performance.now());
        if (document.querySelector("[data-chat-composer-dock], [data-empty-chat-content]")) {
          metrics.centerUsableMs ??= Math.round(performance.now());
          document.documentElement.dataset.vrcforgeCenter = "ready";
        }
        metrics.sidebarsRequestedMs ??= Math.round(performance.now());
        setSidebarsVisible(true);
      });
    });
    return () => {
      window.cancelAnimationFrame(committedFrame);
      if (paintedFrame) {
        window.cancelAnimationFrame(paintedFrame);
      }
    };
  }, []);

  useEffect(() => {
    if (
      !sidebarsVisible
      || (!leftSidebarCollapsed && !leftSidebarMounted)
      || (rightSidebarVisible && !rightSidebarCollapsed && !rightSidebarMounted)
    ) {
      return;
    }
    const metrics = ((window as any).__vrcforgeStartupMetrics ||= {});
    metrics.sidebarsMountedMs ??= Math.round(performance.now());
    document.documentElement.dataset.vrcforgeSidebars = "mounted";
  }, [leftSidebarCollapsed, leftSidebarMounted, rightSidebarCollapsed, rightSidebarMounted, rightSidebarVisible, sidebarsVisible]);

  useEffect(() => {
    if (
      !bootstrap
      || !projectPrefsReady
      || !sidebarsVisible
      || (!leftSidebarCollapsed && !leftSidebarMounted)
      || (rightSidebarVisible && !rightSidebarCollapsed && !rightSidebarMounted)
    ) {
      return;
    }
    const metrics = ((window as any).__vrcforgeStartupMetrics ||= {});
    metrics.sidebarsHydratedMs ??= Math.round(performance.now());
    document.documentElement.dataset.vrcforgeSidebars = "ready";
  }, [bootstrap, leftSidebarCollapsed, leftSidebarMounted, projectPrefsReady, rightSidebarCollapsed, rightSidebarMounted, rightSidebarVisible, sidebarsVisible]);

  useLayoutEffect(() => {
    const isDark = theme === "dark";
    document.documentElement.classList.toggle("dark", isDark);
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.colorScheme = theme;
    document.body.style.colorScheme = theme;
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch {
      // Ignore blocked storage; the in-memory theme still works for this run.
    }
  }, [theme]);

  const { palette, accentColor, surfaceColor } = themeCustomization;
  useLayoutEffect(() => {
    if (!isTauriRuntime()) return;
    void syncThemeAppearance(resolveComputerUseAppearance(theme, palette)).catch((error) => {
      console.warn("Could not sync native theme appearance", error);
    });
  }, [theme, palette, accentColor, surfaceColor]);

  useEffect(() => {
    setSelectionMenu(null);
    window.getSelection()?.removeAllRanges();
  }, [activeView, activeChat?.id, activeProjectPath, selectedSubAgentPanelOpen, showProjectModal]);

  useLayoutEffect(() => {
    const menu = selectionMenuRef.current;
    if (!selectionMenu || !menu) {
      return;
    }

    const positionMenu = () => {
      const margin = 8;
      const gap = 8;
      const rect = menu.getBoundingClientRect();
      const maxLeft = Math.max(margin, window.innerWidth - rect.width - margin);
      const left = Math.min(Math.max(margin, selectionMenu.x - rect.width / 2), maxLeft);
      const preferredTop = selectionMenu.y - rect.height - gap;
      const fallbackTop = selectionMenu.y + gap;
      const maxTop = Math.max(margin, window.innerHeight - rect.height - margin);
      const top = Math.min(Math.max(margin, preferredTop >= margin ? preferredTop : fallbackTop), maxTop);

      menu.style.left = `${left}px`;
      menu.style.top = `${top}px`;
    };

    positionMenu();
    window.addEventListener("resize", positionMenu);
    const removeQuoteDismissal = dismissConversationQuoteOnOutsidePointerDown(menu, clearSelectionMenu);
    return () => {
      window.removeEventListener("resize", positionMenu);
      removeQuoteDismissal();
    };
  }, [selectionMenu]);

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

  useEffect(() => {
    try {
      window.localStorage.setItem(DEVELOPER_OPTIONS_ENABLED_KEY, String(developerOptionsEnabled));
    } catch {
      // The backend is authoritative; this only avoids a startup flash before bootstrap.
    }
  }, [developerOptionsEnabled]);

  useEffect(() => {
    const settings = bootstrap?.advancedSettings;
    if (!settings) {
      return;
    }
    setDeveloperOptionsEnabled(settings.developerOptionsEnabled);
    setDeveloperOptionsEverEnabled(settings.developerOptionsEverEnabled);
    setComputerUseEnabled(settings.computerUseEnabled);
    setComputerUseEverEnabled(settings.computerUseEverEnabled);
    setBackgroundGoalNotificationsEnabled(settings.backgroundGoalNotificationsEnabled !== false);
  }, [bootstrap?.advancedSettings]);

  useEffect(() => {
    setAgentApprovals(
      runtimeConnected && bootstrap && bootstrap.approvalsState?.ok !== false
        ? bootstrap.approvals ?? []
        : null,
    );
  }, [bootstrap?.approvals, bootstrap?.approvalsState?.ok, runtimeConnected]);

  useEffect(() => {
    if (initialOnboardingState.migrateLanguageGateCompletion) {
      persistOnboardingLanguageGateCompletion();
    }
  }, [initialOnboardingState.migrateLanguageGateCompletion]);

  useEffect(() => {
    if (showOnboarding && onboardingMinimized && providerSetupGuide && providerReadyForOnboarding) {
      setActiveView("chat");
      setProviderSetupGuide(false);
      setOnboardingMinimized(false);
    }
  }, [showOnboarding, onboardingMinimized, providerSetupGuide, providerReadyForOnboarding]);

  useEffect(() => {
    if (showOnboarding && onboardingMinimized && externalSetupGuide && externalAgentVerified) {
      setActiveView("chat");
      setExternalSetupGuide(false);
      setOnboardingMinimized(false);
    }
  }, [showOnboarding, onboardingMinimized, externalSetupGuide, externalAgentVerified]);

  useEffect(() => {
    if (!showOnboarding || !onboardingMinimized || providerSetupGuide || activeView === "settings" || showProjectModal) {
      return;
    }
    const stepStates = activeProjectType === "unity"
      ? [providerReadyForOnboarding || externalAgentVerified, onboardingSelectedProjectReady, onboardingUnityToolsReady]
      : [providerReadyForOnboarding || externalAgentVerified, onboardingSelectedProjectReady];
    if (stepStates[Math.min(onboardingStep, stepStates.length - 1)]) {
      setOnboardingMinimized(false);
    }
  }, [showOnboarding, onboardingMinimized, onboardingStep, onboardingSelectedProjectReady, onboardingUnityToolsReady, activeProjectType, providerReadyForOnboarding, externalAgentVerified, providerSetupGuide, activeView, showProjectModal]);

  useLayoutEffect(() => {
    if (!isTauriRuntime() && !isStartupSimulation) {
      dismissStartupSplash();
      return;
    }
    return connectStartupWorkspace({
      developerOptionsEnabled,
      copy: (key, variables) => t(`startupSplash.${key}`, variables),
      retry: () => void startRuntime({ waitForBootstrap: false, retry: true }),
    });
  }, [developerOptionsEnabled, t]);

  useEffect(() => {
    if (isStartupSimulation) return;
    if (!isTauriRuntime()) {
      void startRuntime({ waitForBootstrap: false });
      return;
    }
    let active = true;
    let unlistenStartStatus: (() => void) | null = null;
    void listen<BackendStartupStatus>("vrcforge-backend-start-status", (event) => {
      if (!active) {
        return;
      }
      handleBackendStartStatus(event.payload);
    })
      .then((unlisten) => {
        if (active) {
          unlistenStartStatus = unlisten;
          void startRuntime({ waitForBootstrap: false });
        } else {
          unlisten();
        }
      })
      .catch(() => {
        if (active) {
          void startRuntime({ waitForBootstrap: false });
        }
      });
    return () => {
      active = false;
      unlistenStartStatus?.();
    };
  }, []);

  useEffect(() => {
    if (projectInitRef.current || activeProjectPath || !authoritativeSelectedProjectPath) {
      return;
    }
    projectInitRef.current = true;
    setActiveProjectPath(authoritativeSelectedProjectPath);
    setActiveProjectType("unity");
  }, [activeProjectPath, authoritativeSelectedProjectPath]);

  useEffect(() => {
    const intervalMs = isTauriRuntime() ? 30000 : 5000;
    const timer = window.setInterval(() => {
      void refreshSilently();
    }, intervalMs);
    return () => window.clearInterval(timer);
  }, [endpoint]);

  useEffect(() => {
    // Refresh the authoritative config lease at request/terminal boundaries,
    // including a foreground reply that becomes an approval/question wait.
    const previous = previousChatRunSendingRef.current;
    previousChatRunSendingRef.current = runtimeConnected ? { endpoint, sending: chatRunSending } : null;
    const wasSending = previous?.endpoint === endpoint && previous.sending;
    if (runtimeConnected && chatRunSending !== wasSending) void refreshSilently();
    if (probeWorkspaceUnity && wasSending && !chatRunSending) scopedUnityReadiness.refresh();
  }, [chatRunSending, runtimeConnected, endpoint, probeWorkspaceUnity, scopedUnityReadiness.refresh]);

  useEffect(() => {
    if (!runtimeConnected || !isTauriRuntime() || initialGlobalQuestionFetchRef.current) {
      return;
    }
    initialGlobalQuestionFetchRef.current = true;
    void fetchAgentQuestions(endpoint, { activeOnly: true }).then((result) => {
      notifyPendingAgentQuestions(result.questions);
      result.questions.forEach((question) => upsertAgentQuestion(question, true));
    }).catch(() => {
      // The regular runtime snapshot/event path remains authoritative after startup.
    });
  }, [endpoint, notifyPendingAgentQuestions, runtimeConnected, upsertAgentQuestion]);

  useEffect(() => {
    if (!runtimeConnected || !isTauriRuntime()) {
      return;
    }
    let active = true;
    let unlistenBackendEvent: (() => void) | null = null;
    let unlistenBackendStatus: (() => void) | null = null;
    const runtimeEvents = new Set([
      "agentApprovals",
      "agentDesktopActions",
      "agentGoalBackground",
      "agentGoals",
      "agentMemory",
      "agentMemoryReview",
      "agentProgress",
      "agentQuestions",
      "agentPermission",
      "agentRecoveries",
      "agentRuntimeCancel",
      "agentRuntimeQueue",
      "agentRuntimeRuns",
      "agentRuntimeTurn",
    ]);
    const bootstrapEvents = new Set(["advancedSettings", "agentApprovals", "agentPermission", "agentQuestions", "agentRuntimeCancel", "agentRuntimeTurn", "config", "hello", "projects", "state", "unity_status"]);
    const scheduleBootstrapRefresh = () => {
      if (desktopEventBootstrapTimerRef.current !== null) {
        window.clearTimeout(desktopEventBootstrapTimerRef.current);
      }
      desktopEventBootstrapTimerRef.current = window.setTimeout(() => {
        desktopEventBootstrapTimerRef.current = null;
        if (active) {
          void refreshSilently();
        }
      }, 200);
    };
    const scheduleRuntimeRefresh = () => {
      if (desktopEventRuntimeTimerRef.current !== null) {
        window.clearTimeout(desktopEventRuntimeTimerRef.current);
      }
      desktopEventRuntimeTimerRef.current = window.setTimeout(() => {
        desktopEventRuntimeTimerRef.current = null;
        if (active) {
          void refreshRuntimeRuns(false);
        }
      }, 150);
    };
    const scheduleSubAgentRefresh = () => {
      if (desktopEventSubAgentTimerRef.current !== null) {
        window.clearTimeout(desktopEventSubAgentTimerRef.current);
      }
      desktopEventSubAgentTimerRef.current = window.setTimeout(() => {
        desktopEventSubAgentTimerRef.current = null;
        if (active) {
          void loadSubAgents(false);
        }
      }, 200);
    };
    void listen<BackendEventMessage>("vrcforge-backend-event", (event) => {
      const eventType = typeof event.payload?.type === "string" ? event.payload.type : "";
      if (!eventType) {
        return;
      }
      if (eventType === "agentConnection") {
        const { component } = event.payload.payload as { component: AppBootstrap["health"]["components"][string] };
        setBootstrap((current) => current ? {
          ...current,
          health: {
            ...current.health,
            components: { ...current.health.components, externalAgentConnection: component },
          },
        } : current);
        return;
      }
      if (eventType === "agentRuntimeDelta") {
        const delta = event.payload as AgentRuntimeDeltaEvent;
        if (applyRuntimeDelta(delta) && !delta.consumedSteerInputIds?.length) return;
        applyQuestionRuntimeDelta(delta);
        applyExternalRuntimeDelta(delta);
        return;
      }
      if (eventType === "agentRuntimeTurn") {
        const receipt = event.payload?.payload as RuntimeTurnEvent | undefined;
        if (receipt) {
          applyFollowupReceiptRef.current(receipt);
          if (receipt.sessionId && (receipt.turnId || receipt.clientTurnId)) {
            const nextStep = String(receipt.plan?.nextStep || "").toLowerCase();
            const terminalStatus = receipt.status || (nextStep === "cancelled" ? "cancelled" : undefined);
            patchRuntimeRun({
              sessionId: receipt.sessionId,
              turnId: receipt.turnId,
              clientTurnId: receipt.clientTurnId,
              status: terminalStatus,
              nextStep: receipt.plan?.nextStep,
              dispatchStopped: receipt.dispatchStopped,
              unityWriteMayHaveExecuted: receipt.unityWriteMayHaveExecuted,
              completedAt: receipt.completedAt,
            });
          }
        }
        deliverRuntimeTurnContinuation(receipt, true);
      }
      if (eventType === "agentRuntimeCancel") {
        const outer = (event.payload ?? {}) as Record<string, unknown>;
        const nested = (outer.payload && typeof outer.payload === "object" ? outer.payload : outer) as Record<string, unknown>;
        const cancelEvent = (nested.event && typeof nested.event === "object" ? nested.event : nested) as Record<string, unknown>;
        const cancelSessionId = String(cancelEvent.sessionId || nested.sessionId || "").trim();
        const cancelTurnId = String(cancelEvent.turnId || nested.turnId || "").trim();
        const cancelClientTurnId = String(cancelEvent.clientTurnId || nested.clientTurnId || "").trim();
        if (cancelSessionId && (cancelTurnId || cancelClientTurnId)) {
          patchRuntimeRun({
            sessionId: cancelSessionId,
            turnId: cancelTurnId || undefined,
            clientTurnId: cancelClientTurnId || undefined,
            status: String(nested.alreadyTerminal ? nested.status : nested.status || cancelEvent.status || "cancel_requested"),
            dispatchStopped: nested.dispatchStopped === true || cancelEvent.dispatchStopped === true,
            unityWriteMayHaveExecuted: nested.unityWriteMayHaveExecuted === true || cancelEvent.unityWriteMayHaveExecuted === true,
          });
        }
      }
      if (eventType === "chatStorageChanged") {
        notifyChatStorageChanged(event.payload?.originId);
      }
      if (eventType === "agentQuestions") {
        const payload = event.payload as { question?: AgentQuestion; questions?: AgentQuestion[] } | undefined;
        const questions = Array.isArray(payload?.questions) ? payload.questions : payload?.question ? [payload.question] : [];
        notifyPendingAgentQuestions(questions);
        questions.forEach((question) => upsertAgentQuestion(question, true));
      }
      if (eventType === "agentRecoveries" || eventType === "unity_status") {
        void loadInterruptedRecoveries();
      }
      if (bootstrapEvents.has(eventType)) {
        scheduleBootstrapRefresh();
      }
      if (runtimeEvents.has(eventType)) {
        scheduleRuntimeRefresh();
      }
      if (eventType === "agentGoalBackground") {
        setBackgroundGoalRefreshSignal((current) => current + 1);
      }
      if (eventType === "agentRuntimeQueue") {
        setRuntimeQueueVersion((current) => current + 1);
      }
      if (eventType === "agentMemoryReview") {
        setMemoryReviewRefreshSignal((current) => current + 1);
      }
      if (eventType === "subAgentTasks") {
        scheduleSubAgentRefresh();
      }
    })
      .then((unlisten) => {
        if (active) {
          unlistenBackendEvent = unlisten;
        } else {
          unlisten();
        }
      })
      .catch(() => undefined);
    void listen<{ status?: string }>("vrcforge-backend-event-status", (event) => {
      const status = event.payload?.status;
      if (status === "disconnected" || status === "connect_failed") eventBridgeDisconnected.current = true;
      if (status === "connected") {
        if (eventBridgeDisconnected.current) {
          eventBridgeDisconnected.current = false;
          setContinuationReconnect((value) => value + 1);
        }
        scheduleSubAgentRefresh();
      }
    })
      .then((unlisten) => {
        if (active) {
          unlistenBackendStatus = unlisten;
        } else {
          unlisten();
        }
      })
      .catch(() => undefined);
    return () => {
      active = false;
      unlistenBackendEvent?.();
      unlistenBackendStatus?.();
      if (desktopEventBootstrapTimerRef.current !== null) {
        window.clearTimeout(desktopEventBootstrapTimerRef.current);
        desktopEventBootstrapTimerRef.current = null;
      }
      if (desktopEventRuntimeTimerRef.current !== null) {
        window.clearTimeout(desktopEventRuntimeTimerRef.current);
        desktopEventRuntimeTimerRef.current = null;
      }
      if (desktopEventSubAgentTimerRef.current !== null) {
        window.clearTimeout(desktopEventSubAgentTimerRef.current);
        desktopEventSubAgentTimerRef.current = null;
      }
    };
  }, [runtimeConnected, endpoint, sessionId, activeRuntimeProjectPath, activeProjectPath, workspaceDiffReviewOpen, deliverRuntimeTurnContinuation, applyQuestionRuntimeDelta, applyExternalRuntimeDelta, patchRuntimeRun]);

  useEffect(() => {
    if (!runtimeConnected || bootstrap?.health.deferredDiagnostics !== true) {
      return;
    }
    const timer = window.setTimeout(() => {
      void refreshFullHealth(endpoint);
    }, STARTUP_BACKGROUND_REFRESH_DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [runtimeConnected, endpoint, activeProjectPath, bootstrap?.health.deferredDiagnostics]);

  useEffect(() => {
    if (!isTauriRuntime()) {
      return;
    }
    let active = true;
    let unlistenTrayOpenChat: (() => void) | undefined;
    let unlistenTrayCheckUpdate: (() => void) | undefined;
    let unlistenTrayQuit: (() => void) | undefined;
    void listen("vrcforge-tray-open-chat", () => {
      setActiveView("chat");
      setError("");
      if (!activeChatId) {
        openTemporaryChat();
      }
    })
      .then((unlisten) => {
        if (active) {
          unlistenTrayOpenChat = unlisten;
        } else {
          unlisten();
        }
      })
      .catch(() => undefined);
    void listen("vrcforge-tray-check-update", () => {
      void (async () => {
        try {
          const result = await checkForAppUpdateNow();
          if (result.shouldNotify) {
            setAppUpdatePrompt({ source: "tray", result });
          }
        } catch {
          // Manual checks share the same quiet background policy as startup.
        }
      })();
    })
      .then((unlisten) => {
        if (active) {
          unlistenTrayCheckUpdate = unlisten;
        } else {
          unlisten();
        }
      })
      .catch(() => undefined);
    void listen("vrcforge-app-quit-requested", () => {
      if (quitRequestedRef.current) return;
      quitRequestedRef.current = true;
      void flushChatsBeforeQuit(
        persistChatsNowRef.current,
        () => invoke("confirm_app_quit").then(() => undefined),
      ).then((result) => {
        if (result === "persistence_failed") {
          quitRequestedRef.current = false;
          reportChatSaveError(new Error(t("chat.sessionSaveFailed")));
        }
      }).catch(() => {
        quitRequestedRef.current = false;
        setError(t("chat.sessionSaveFailed"));
      });
    })
      .then((unlisten) => {
        if (active) {
          unlistenTrayQuit = unlisten;
        } else {
          unlisten();
        }
      })
      .catch(() => undefined);
    return () => {
      active = false;
      unlistenTrayOpenChat?.();
      unlistenTrayCheckUpdate?.();
      unlistenTrayQuit?.();
    };
  }, [activeChatId, chats, checkForAppUpdateNow]);

  useEffect(() => {
    setSubAgentError("");
  }, [subAgentParentChatId]);

  useEffect(() => {
    if (!runtimeConnected) {
      setSubAgentList(null);
      setSubAgentListRead(null);
      return;
    }
    void loadSubAgents(false);
    return () => { appliedSubAgentListRequestRef.current = subAgentListRequestRef.current; };
  }, [runtimeConnected, endpoint, subAgentParentChatId]);

  useEffect(() => {
    if (!smokeMode && selectedSubAgent?.parentChatId !== subAgentParentChatId) {
      setSelectedSubAgent(null);
      subAgentSelectionIntentRef.current = "";
      setSelectedSubAgentPanelOpen(false);
    }
  }, [subAgentParentChatId, smokeMode]);

  useEffect(() => {
    if (!runtimeConnected || !hasRunningSubAgents) {
      return;
    }
    const timer = window.setInterval(() => {
      void loadSubAgents(false);
    }, 1500);
    return () => window.clearInterval(timer);
  }, [runtimeConnected, endpoint, hasRunningSubAgents]);

  useEffect(() => {
    if (!runtimeConnected || !subAgentList?.tasks.length || chats.length === 0) {
      return;
    }
    void reconcileSubAgentHandoffs(subAgentList.tasks);
  }, [runtimeConnected, endpoint, subAgentList, chats.length]);

  useEffect(() => {
    if (activeView === "doctor" && runtimeConnected) {
      void loadDoctor();
    }
  }, [activeView, runtimeConnected, endpoint, workspaceUnityProjectPath]);

  function refreshStartupInBackground(target: string, options: { refreshProjects?: boolean } = {}) {
    void refreshStartupWithMetrics(target, options).catch((cause) => {
      const message = cause instanceof Error ? cause.message : String(cause);
      setStartupIssue(message);
    });
  }

  async function refreshStartupWithMetrics(target: string, options: { refreshProjects?: boolean } = {}) {
    const startedAt = performance.now();
    try {
      await refreshWithRetry(target, options);
    } finally {
      const metrics = ((window as any).__vrcforgeStartupMetrics ||= {});
      metrics.bootstrapRefreshMs ??= Math.round(performance.now() - startedAt);
    }
  }

  function resolveBackendReady(target: string, status?: string) {
    backendReadyStatusRef.current = "ready";
    backendReadyEndpointRef.current = target;
    setBackgroundRuntimeReady(true);
    reportStartupStatus({ ok: true, status: "ready" });
    const startedAt = startupLaunchStartedAtRef.current;
    const metrics = ((window as any).__vrcforgeStartupMetrics ||= {});
    metrics.backendReadyEventMs = startedAt === null ? null : Math.round(performance.now() - startedAt);
    metrics.backendReadyMode = status || "ready";
    const waiters = backendReadyWaitersRef.current.splice(0);
    waiters.forEach((waiter) => waiter.resolve(target));
  }

  function rejectBackendReady(message: string) {
    backendReadyStatusRef.current = "error";
    setBackgroundRuntimeReady(false);
    const error = new Error(message);
    backendReadyFailureRef.current = error;
    const waiters = backendReadyWaitersRef.current.splice(0);
    waiters.forEach((waiter) => waiter.reject(error));
  }

  function waitForBackendReady(target = backendReadyEndpointRef.current): Promise<string> {
    if (!isTauriRuntime() || backendReadyStatusRef.current === "ready") {
      return Promise.resolve(target);
    }
    if (backendReadyStatusRef.current === "error" && backendReadyFailureRef.current) {
      return Promise.reject(backendReadyFailureRef.current);
    }
    return new Promise((resolve, reject) => {
      let timeoutId = 0;
      const waiter = {
        resolve: (readyEndpoint: string) => {
          window.clearTimeout(timeoutId);
          resolve(readyEndpoint || target);
        },
        reject: (error: Error) => {
          window.clearTimeout(timeoutId);
          reject(error);
        },
      };
      timeoutId = window.setTimeout(() => {
        backendReadyWaitersRef.current = backendReadyWaitersRef.current.filter((item) => item !== waiter);
        reject(new Error("VRCForge runtime startup timed out."));
      }, 20000);
      backendReadyWaitersRef.current.push(waiter);
    });
  }

  function handleBackendStartStatus(
    payload: BackendStartupStatus | undefined,
    target = backendReadyEndpointRef.current,
    refreshOnReady = true,
  ) {
    if (!payload) return;
    if (payload.attempt !== undefined && payload.sequence !== undefined) {
      const prior = backendStartupReceiptRef.current;
      if (prior && (payload.attempt < prior.attempt
        || (payload.attempt === prior.attempt && payload.sequence <= prior.sequence))) return;
      backendStartupReceiptRef.current = { attempt: payload.attempt, sequence: payload.sequence };
    }
    reportStartupStatus(payload);
    if (payload.ok) {
      resolveBackendReady(target, payload.status);
      if (refreshOnReady) refreshStartupInBackground(target, { refreshProjects: true });
      return true;
    }
    const message = payload.error;
    if (message) {
      if (isRuntimeSessionVerificationError(message)) {
        handleRuntimeSessionFailure(message);
      } else {
        rejectBackendReady(message);
        setStartupIssue(message);
      }
    }
  }

  function handleRuntimeSessionFailure(message: string) {
    reportStartupStatus({ status: "error", error: message });
    rejectBackendReady(message);
    bootstrapRequestSequenceRef.current += 1;
    bootstrapForegroundRequestRef.current = 0;
    bootstrapSilentPendingTargetRef.current = null;
    bootstrapSilentActiveTargetRef.current = null;
    setAppSessionToken("");
    setBootstrap(null);
    setStartupIssue(message);
    setBackendMessage("session_mismatch");
  }

  async function startRuntime(options: { waitForBootstrap?: boolean; retry?: boolean } = {}): Promise<string | null> {
    if (isStartupSimulation) return null;
    if (runtimeStartingRef.current) {
      if (options.waitForBootstrap ?? true) {
        try {
          const readyEndpoint = await waitForBackendReady();
          await refreshStartupWithMetrics(readyEndpoint, { refreshProjects: true });
          return readyEndpoint;
        } catch (cause) {
          const message = cause instanceof Error ? cause.message : String(cause);
          setStartupIssue(message);
          return null;
        }
      }
      return endpoint;
    }
    const waitForBootstrap = options.waitForBootstrap ?? true;
    runtimeStartingRef.current = true;
    setLoading(true);
    setError("");
    setStartupIssue("");
    let targetEndpoint = endpoint;
    try {
      if (isTauriRuntime()) {
        void invoke("ensure_agent_notes_file").catch(() => undefined);
        const startedAt = performance.now();
        startupLaunchStartedAtRef.current = startedAt;
        backendReadyStatusRef.current = "starting";
        const result = await invoke<BackendStartResult>("start_backend", options.retry ? { retry: true } : undefined);
        const metrics = ((window as any).__vrcforgeStartupMetrics ||= {});
        metrics.startBackendInvokeMs = Math.round(performance.now() - startedAt);
        metrics.startBackendMode = result.mode;
        metrics.startBackendStarted = result.started;
        metrics.startBackendAlreadyRunning = result.already_running;
        targetEndpoint = result.endpoint;
        backendReadyEndpointRef.current = targetEndpoint;
        if (targetEndpoint !== endpoint) {
          setSubAgentList(null);
          setSubAgentListRead(null);
          setSubAgentError("");
          setSelectedSubAgent(null);
          setSelectedSubAgentPanelOpen(false);
          subAgentSelectionIntentRef.current = "";
        }
        setAppSessionToken("");
        setEndpoint(targetEndpoint);
        setBackendMessage(result.message);
        const resolvedFromReceipt = handleBackendStartStatus(result.startupStatus, targetEndpoint, result.mode === "starting");
        if (result.mode === "starting") {
          if (waitForBootstrap) {
            await waitForBackendReady(targetEndpoint);
            await refreshStartupWithMetrics(targetEndpoint, { refreshProjects: true });
          }
        } else {
          if (!resolvedFromReceipt) resolveBackendReady(targetEndpoint, result.mode);
          await refreshStartupWithMetrics(targetEndpoint, { refreshProjects: true });
        }
      } else {
        setBackendMessage("dev");
        try {
          const session = await fetchAppSession(targetEndpoint);
          setAppSessionToken(session.appSessionToken || session.app_session_token || "");
        } catch {
          setAppSessionToken("");
        }
        await refreshStartupWithMetrics(targetEndpoint, { refreshProjects: true });
      }
      return targetEndpoint;
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : String(cause);
      if (isRuntimeSessionVerificationError(message)) {
        handleRuntimeSessionFailure(message);
      } else {
        reportStartupStatus({ status: "error", error: message });
        setStartupIssue(message);
      }
      return null;
    } finally {
      runtimeStartingRef.current = false;
      setLoading(false);
    }
  }

  async function refresh(target = endpoint, options: { refreshProjects?: boolean } = {}) {
    setError("");
    const sequence = ++bootstrapRequestSequenceRef.current;
    bootstrapForegroundRequestRef.current = sequence;
    bootstrapSilentPendingTargetRef.current = null;
    try {
      const payload = await fetchBootstrap(target, { ...options, deferAgentCatalog: true, includeContinuations: false });
      if (sequence !== bootstrapRequestSequenceRef.current) {
        return;
      }
      setBootstrap(payload);
      if (payload.health.projects) {
        setCachedProjectSnapshot(payload.health.projects);
        cacheProjectSnapshot(payload.health.projects);
      }
      setStartupIssue("");
    } catch (cause) {
      if (sequence !== bootstrapRequestSequenceRef.current) {
        return;
      }
      throw cause;
    } finally {
      if (bootstrapForegroundRequestRef.current === sequence) {
        bootstrapForegroundRequestRef.current = 0;
        const pendingTarget = bootstrapSilentPendingTargetRef.current;
        bootstrapSilentPendingTargetRef.current = null;
        if (pendingTarget !== null) {
          void refreshSilently(pendingTarget);
        }
      }
    }
  }

  async function refreshSilently(target = endpoint) {
    if (bootstrapForegroundRequestRef.current !== 0) {
      bootstrapSilentPendingTargetRef.current = target;
      return bootstrapSilentRefreshPromiseRef.current ?? undefined;
    }
    const existing = bootstrapSilentRefreshPromiseRef.current;
    if (existing) {
      bootstrapSilentPendingTargetRef.current = target;
      // Repeated same-endpoint polls can arrive faster than bootstrap fetches.
      // Preserve the active response so a steady polling stream still makes
      // visible progress; only an endpoint switch makes it stale.
      if (target !== bootstrapSilentActiveTargetRef.current) {
        bootstrapRequestSequenceRef.current += 1;
      }
      return existing;
    }

    const runRefreshes = async () => {
      let nextTarget: string | null = target;
      while (nextTarget !== null) {
        if (bootstrapForegroundRequestRef.current !== 0) {
          bootstrapSilentPendingTargetRef.current = nextTarget;
          return;
        }
        const activeTarget = nextTarget;
        nextTarget = null;
        bootstrapSilentActiveTargetRef.current = activeTarget;
        const sequence = ++bootstrapRequestSequenceRef.current;
        try {
          const payload = await fetchBootstrap(activeTarget, { deferAgentCatalog: true, includeContinuations: false });
          if (sequence === bootstrapRequestSequenceRef.current) {
            setBootstrap(payload);
            if (payload.health.projects) {
              setCachedProjectSnapshot(payload.health.projects);
              cacheProjectSnapshot(payload.health.projects);
            }
            setStartupIssue("");
            setError((current) => (current.toLowerCase().includes("fetch") ? "" : current));
          }
        } catch (cause) {
          if (sequence === bootstrapRequestSequenceRef.current) {
            const message = cause instanceof Error ? cause.message : String(cause);
            if (isRuntimeSessionVerificationError(message)) {
              handleRuntimeSessionFailure(message);
            }
            // Keep the current UI usable; explicit retry remains available.
          }
        }
        bootstrapSilentActiveTargetRef.current = null;

        const pendingTarget = bootstrapSilentPendingTargetRef.current;
        bootstrapSilentPendingTargetRef.current = null;
        if (bootstrapForegroundRequestRef.current !== 0) {
          if (pendingTarget !== null) {
            bootstrapSilentPendingTargetRef.current = pendingTarget;
          }
          return;
        }
        nextTarget = pendingTarget;
      }
    };

    const promise = runRefreshes();
    bootstrapSilentRefreshPromiseRef.current = promise;
    try {
      await promise;
    } finally {
      if (bootstrapSilentRefreshPromiseRef.current === promise) {
        bootstrapSilentRefreshPromiseRef.current = null;
        if (bootstrapForegroundRequestRef.current === 0) {
          const pendingTarget = bootstrapSilentPendingTargetRef.current;
          bootstrapSilentPendingTargetRef.current = null;
          if (pendingTarget !== null) {
            void refreshSilently(pendingTarget);
          }
        }
      }
    }
  }

  async function refreshFullHealth(target = endpoint) {
    if (healthRefreshInFlightRef.current) {
      return;
    }
    healthRefreshInFlightRef.current = true;
    try {
      const health = await fetchAppHealth(target);
      setBootstrap((current) => (current ? { ...current, health } : current));
    } catch {
      // Full diagnostics are secondary; bootstrap keeps the chat surface usable.
    } finally {
      healthRefreshInFlightRef.current = false;
    }
  }

  async function refreshProjectList(
    target = endpoint,
    options: { allowDuringStartup?: boolean; throwOnError?: boolean } = {},
  ) {
    if ((!runtimeConnected && !options.allowDuringStartup) || projectRefreshInFlightRef.current) {
      return;
    }
    projectRefreshInFlightRef.current = true;
    setLoadingProjects(true);
    try {
      const projectsPayload = await refreshProjects(target);
      setBootstrap((current) =>
        current
          ? {
              ...current,
              health: {
                ...current.health,
                projects: projectsPayload,
              },
            }
          : current,
      );
      setCachedProjectSnapshot(projectsPayload);
      cacheProjectSnapshot(projectsPayload);
      setError((current) => (current === t("appActionError.refreshProjects") ? "" : current));
    } catch (cause) {
      if (options.throwOnError) {
        throw cause;
      }
      setError(actionErrorMessage("appActionError.refreshProjects", cause));
    } finally {
      projectRefreshInFlightRef.current = false;
      setLoadingProjects(false);
    }
  }

  async function refreshWithRetry(target = endpoint, options: { refreshProjects?: boolean } = {}) {
    let lastError: unknown = null;
    for (let attempt = 0; attempt < 16; attempt += 1) {
      try {
        await refresh(target, options);
        return;
      } catch (cause) {
        lastError = cause;
        await new Promise((resolve) => window.setTimeout(resolve, 450));
      }
    }
    throw lastError instanceof Error ? lastError : new Error(String(lastError || "Failed to fetch runtime bootstrap."));
  }

  async function switchMode(mode: PermissionState["executionMode"], acknowledge = false) {
    if (!permission) {
      return;
    }
    setLoading(true);
    setError("");
    try {
      const payload = await updatePermission(endpoint, mode, acknowledge);
      setBootstrap((current) => (current ? { ...current, permission: payload.permission } : current));
      void refreshSilently();
    } catch (cause) {
      setError(actionErrorMessage("appActionError.savePermission", cause));
    } finally {
      setLoading(false);
    }
  }

  async function saveAdvancedSettings(
    next: Partial<
      Pick<
        AdvancedSettingsState,
        "developerOptionsEnabled" | "computerUseEnabled" | "backgroundGoalNotificationsEnabled"
      >
    > & {
      developerChallengeId?: string;
      desktopAppChoice?: { actionId: string; app: string; choice: string };
      removeDesktopApp?: string;
    },
  ) {
    const nextDeveloperOptionsEnabled = next.developerOptionsEnabled ?? developerOptionsEnabled;
    const nextComputerUseEnabled = nextDeveloperOptionsEnabled && (next.computerUseEnabled ?? computerUseEnabled);
    const nextBackgroundGoalNotificationsEnabled =
      next.backgroundGoalNotificationsEnabled ?? backgroundGoalNotificationsEnabled;
    setSavingAdvancedSettings(true);
    setError("");
    try {
      let targetEndpoint = endpoint;
      if (!runtimeConnected) {
        const readyEndpoint = await startRuntime();
        if (!readyEndpoint) {
          return;
        }
        targetEndpoint = readyEndpoint;
      }
      const payload = await updateAdvancedSettings(targetEndpoint, {
        developerOptionsEnabled: nextDeveloperOptionsEnabled,
        computerUseEnabled: nextComputerUseEnabled,
        backgroundGoalNotificationsEnabled: nextBackgroundGoalNotificationsEnabled,
        developerChallengeId: next.developerChallengeId,
        desktopAppChoice: next.desktopAppChoice,
        removeDesktopApp: next.removeDesktopApp,
      });
      const settings = payload.settings;
      setDeveloperOptionsEnabled(settings.developerOptionsEnabled);
      setDeveloperOptionsEverEnabled(settings.developerOptionsEverEnabled);
      setComputerUseEnabled(settings.computerUseEnabled);
      setComputerUseEverEnabled(settings.computerUseEverEnabled);
      setBackgroundGoalNotificationsEnabled(settings.backgroundGoalNotificationsEnabled !== false);
      setBootstrap((current) => (current ? { ...current, advancedSettings: settings } : current));
    } catch (cause) {
      setError(actionErrorMessage("appActionError.saveSettings", cause));
    } finally {
      setSavingAdvancedSettings(false);
    }
  }

  const copyRequest = useRef<AbortController>();
  useEffect(() => () => copyRequest.current?.abort(), [endpoint, activeChatId]);
  async function copyConversationItem(item: ConversationItem): Promise<boolean> {
    copyRequest.current?.abort();
    if (item.type === "agent" && item.response.timelineTruncated) {
      const request = new AbortController();
      copyRequest.current = request;
      try {
        item = await readChatDialogueForCopy(endpoint, item, request.signal);
        if (request.signal.aborted) return false;
      } catch {
        if (!request.signal.aborted) showTransientNotice("error", "copy", t("chat.copyUnknownReason"));
        return false;
      } finally {
        if (copyRequest.current === request) copyRequest.current = undefined;
      }
    }
    const content = conversationItemText(item, t);
    const text = item.type === "user" && agentRelaySource(item) === undefined ? content.trim() : content;
    if (!text.trim()) {
      showTransientNotice("error", "copy", t("chat.copyNoText"));
      return false;
    }
    return copyChatText(text);
  }

  async function copyChatText(text: string): Promise<boolean> {
    if (!navigator.clipboard?.writeText) {
      showTransientNotice("error", "copy", t("chat.copyClipboardUnavailable"));
      return false;
    }
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      showTransientNotice("error", "copy", t("chat.copyUnknownReason"));
      return false;
    }
  }

  messageEditSnapshotRef.current = {
    draft: editingMessage,
    chatId: activeChatId,
    busy: isChatRunActive(activeChatId) || compacting || visibleQueued.length > 0
      || Boolean(editingMessage && hasUnresolvedRuntimeState(editingMessage.chatId, getChatById(editingMessage.chatId)?.sessionId || "")),
  };

  async function editConversationMessage(itemId: string, withdrawnRelay = false) {
    const chat = await readContextChat(activeChatId).catch(() => undefined);
    if (!chat || messageEditSnapshotRef.current.chatId !== chat.id) {
      return;
    }
    if (!withdrawnRelay && latestConversationItemId(chat.items, (item) => item.type === "user") !== itemId) {
      setError(t("chat.latestMessageActionOnly", { defaultValue: "Only the latest message can be changed." }));
      return;
    }
    const index = chat.items.findIndex((item) => item.id === itemId);
    const item = index >= 0 ? chat.items[index] : null;
    if (!item || item.type !== "user") {
      return;
    }
    if (withdrawnRelay && (item.queueStatus !== "cancelled" || agentRelaySource(item) === undefined)) return;
    setEditingMessage({
      chatId: chat.id,
      itemId,
      withdrawnRelay,
      priorInput: readComposerInput(),
      priorAttachments: cloneChatAttachments(readComposerAttachments()),
      draftText: displayedUserMessageText(item),
      draftAttachments: cloneChatAttachments(item.attachments || []),
    });
    setRuntimeNotice(t("chat.editingMessage"));
  }

  async function editPendingConversationTurn(turnId: string) {
    const relayInput = isAgentRelayInput(turnId);
    const owner = getChatById(activeChatId) ?? (relayInput ? await loadCompleteChat(activeChatId).catch(() => undefined) : undefined);
    const item = owner?.items.find((entry) => entry.type === "user" && entry.clientTurnId === turnId);
    if (relayInput || (item?.type === "user" && agentRelaySource(item) !== undefined)) {
      if (item && await editQueuedTurn(turnId, activeChatId)) await editConversationMessage(item.id, true);
      return;
    }
    const appendAttachments = reserveAttachmentAppend();
    const turn = await editQueuedTurn(turnId, activeChatId);
    if (!turn) return;
    setInput(current => current ? `${current}\n\n${turn.text}` : turn.text);
    appendAttachments(current => turn.attachments.filter(item => !current.some(existing => existing.id === item.id)));
  }

  function cancelMessageEdit() {
    if (!editingMessage) {
      return;
    }
    setInput(editingMessage.priorInput);
    setAttachments(cloneChatAttachments(editingMessage.priorAttachments));
    setEditingMessage(null);
    setRuntimeNotice("");
  }

  function discardMessageEdit() {
    if (!editingMessage) {
      return;
    }
    setInput(editingMessage.priorInput);
    setAttachments(cloneChatAttachments(editingMessage.priorAttachments));
    setEditingMessage(null);
    setRuntimeNotice("");
  }

  function updateEditingMessageText(nextText: string) {
    setEditingMessage((current) => {
      if (!current) {
        return current;
      }
      return { ...current, draftText: nextText };
    });
  }

  function removeEditingMessageAttachment(attachmentId: string) {
    setEditingMessage((current) => {
      if (!current) {
        return current;
      }
      return {
        ...current,
        draftAttachments: current.draftAttachments.filter((attachment) => attachment.id !== attachmentId),
      };
    });
  }

  async function saveMessageEdit() {
    const draft = editingMessage;
    if (!draft || messageEditSaveInFlightRef.current) return false;
    if (isChatRunActive(activeChatId) || compacting || visibleQueued.length > 0
      || hasUnresolvedRuntimeState(draft.chatId, getChatById(draft.chatId)?.sessionId || "")) {
      setError(t("chat.cannotActionWhileRunning"));
      return true;
    }
    const nextText = draft.draftText.trim();
    const nextAttachments = cloneChatAttachments(draft.draftAttachments);
    if (!nextText && nextAttachments.length === 0) {
      discardMessageEdit();
      return true;
    }
    if (!validateMessageAttachmentCounts(nextAttachments)) return true;
    messageEditSaveInFlightRef.current = true;
    setSavingMessageEdit(true);
    try {
      const originalChat = await readContextChat(draft.chatId);
      if (!originalChat || messageEditSnapshotRef.current.chatId !== originalChat.id
        || messageEditSnapshotRef.current.draft !== draft) return true;
      // Read the exact turn's live owner, not the ledger's historical tool and
      // approval events. "missing" also means no active/finalizing turn after
      // restart or recovery-cache expiry; it does not mean execution is pending.
      const originalItem = originalChat.items.find((item) => item.id === draft.itemId);
      const clientTurnId = originalItem?.type === "user" ? originalItem.clientTurnId : undefined;
      if (originalChat.sessionId && clientTurnId) {
        const state = await fetchAgentTurnResponse(endpoint, originalChat.sessionId, clientTurnId);
        if (!state.ok || state.sessionId !== originalChat.sessionId || state.clientTurnId !== clientTurnId
          || !["completed", "failed", "missing"].includes(state.status)) {
          setError(t("chat.cannotActionWhileRunning"));
          return true;
        }
      }
      const current = messageEditSnapshotRef.current;
      if (current.draft !== draft || current.chatId !== draft.chatId || current.busy || isChatRunActive(draft.chatId)) return true;
      const chat = await readContextChat(draft.chatId);
      const latest = messageEditSnapshotRef.current;
      if (!chat || chat.sessionId !== originalChat.sessionId || latest.draft !== draft
        || latest.chatId !== chat.id || latest.busy || isChatRunActive(chat.id)) return true;
      const index = chat.items.findIndex((item) => item.id === draft.itemId);
      const item = index >= 0 ? chat.items[index] : null;
      if (!item || item.type !== "user") return true;
      if (!draft.withdrawnRelay && latestConversationItemId(chat.items, (entry) => entry.type === "user") !== draft.itemId) {
        setError(t("chat.latestMessageActionOnly", { defaultValue: "Only the latest message can be changed." }));
        return true;
      }
      const replay = replayInputIdentity(item, "edit");
      const editAgentMode = resolveAgentMode(item.agentMode, item.planMode);
      const turn: QueuedTurn = {
        ...replay,
        text: replay.relayAttribution ? draft.draftText : nextText,
        agentMode: editAgentMode,
        subAgentRoute: normalizeSubAgentRoute(item.subAgentRoute),
        planMode: editAgentMode === "plan",
        unityCaptureRequested: item.unityCaptureRequested,
        attachments: nextAttachments,
        providerLabel: providerSnapshot.providerLabel,
        provider: providerSnapshot.provider,
        model: providerSnapshot.model,
      };
      setEditingMessage(null);
      setInput(draft.priorInput);
      setAttachments(cloneChatAttachments(draft.priorAttachments));
      await runTurnNow(chat.id, turn, draft.withdrawnRelay ? undefined : {
        baseItems: chat.items.slice(0, index),
        attachmentPayloads: chat.attachmentPayloads,
        compactedAttachmentRefs: chat.compactedAttachmentRefs,
        sessionId: "",
        restoreOnFailure: {
          items: chat.items.slice(index),
          sessionId: chat.sessionId,
          title: chat.title,
          updatedAt: chat.updatedAt,
        },
      });
    } catch (cause) {
      setError(actionErrorMessage("appActionError.editMessage", cause));
    } finally {
      messageEditSaveInFlightRef.current = false;
      setSavingMessageEdit(false);
    }
    return true;
  }

  async function retryConversationItem(itemId: string) {
    if (isChatRunActive(activeChatId) || retryStateRef.current.busy) {
      setError(t("chat.cannotActionWhileRunning"));
      return;
    }
    const chat = await readContextChat(activeChatId).catch(cause => {
      setError(actionErrorMessage("appActionError.editMessage", cause));
      return undefined;
    });
    const state = retryStateRef.current;
    if (!chat || state.chatId !== chat.id) return;
    if (state.busy || isChatRunActive(chat.id) || pendingConversationRetry(chat, itemId, subAgentTasksRef.current, state.runs)) {
      setError(t("chat.cannotActionWhileRunning"));
      return;
    }
    const index = chat.items.findIndex((item) => item.id === itemId);
    if (index < 0) {
      return;
    }
    if (latestConversationItemId(chat.items, isRetryableConversationItem) !== itemId) {
      setError(t("chat.latestMessageActionOnly", { defaultValue: "Only the latest message can be changed." }));
      return;
    }
    let userIndex = chat.items[index].type === "user" ? index : -1;
    if (userIndex < 0) {
      for (let cursor = index - 1; cursor >= 0; cursor -= 1) {
        if (chat.items[cursor].type === "system_trigger") break;
        if (chat.items[cursor].type === "user") {
          userIndex = cursor;
          break;
        }
      }
    }
    const userItem = userIndex >= 0 ? chat.items[userIndex] : null;
    if (!userItem || userItem.type !== "user") {
      setError(t("chat.noPreviousUserMessage"));
      return;
    }
    const retryAgentMode = resolveAgentMode(userItem.agentMode, userItem.planMode);
    const turn: QueuedTurn = {
      ...replayInputIdentity(userItem, "retry"),
      text: displayedUserMessageText(userItem),
      agentMode: retryAgentMode,
      subAgentRoute: normalizeSubAgentRoute(userItem.subAgentRoute),
      planMode: retryAgentMode === "plan",
      unityCaptureRequested: userItem.unityCaptureRequested,
      attachments: cloneChatAttachments(userItem.attachments || []),
      providerLabel: providerSnapshot.providerLabel,
      provider: providerSnapshot.provider,
      model: providerSnapshot.model,
    };
    void runTurnNow(chat.id, turn, {
      baseItems: chat.items.slice(0, userIndex),
      attachmentPayloads: chat.attachmentPayloads,
      compactedAttachmentRefs: chat.compactedAttachmentRefs,
      sessionId: "",
      restoreOnFailure: {
        items: chat.items.slice(userIndex),
        sessionId: chat.sessionId,
        title: chat.title,
        updatedAt: chat.updatedAt,
      },
    });
  }

  function presentDesktopScreenshot({ status, result, error: detail }: { status?: string; result?: unknown; error?: string }) {
    if (status === "pending_approval") {
      setPendingApprovalPanelOpen(true);
      showTransientNotice("warning", "vision", t("chat.runtimePhase.waitingForApproval"));
      void refreshSilently();
      return false;
    }
    const imageUrl = asRecord(result)?.imageUrl;
    if (status === "executed" && typeof imageUrl === "string" && imageUrl.startsWith("/artifacts/")) {
      const url = new URL(imageUrl, endpoint);
      if (url.pathname.startsWith("/artifacts/") && url.searchParams.has("artifact_sig") && url.searchParams.has("artifact_expires")) {
        setDesktopScreenshotUrl(url.href);
        return true;
      }
    }
    setError(detail
      ? actionErrorMessage("appActionError.runDesktopAction", detail, { action: t("composerAction.screenshot") })
      : t("approval.decisionResultUnconfirmed"));
    return false;
  }

  async function runExplicitWorkspaceAction(actionId: ComposerActionId) {
    const action = composerActions.find((item) => item.id === actionId);
    setRuntimeNotice("");
    if (!action) {
      return;
    }
    if (action.disabled) {
      const reason = action.disabledReason || t("notice.actionUnavailable", { action: action.label });
      setRuntimeNotice(reason);
      setError(reason);
      return;
    }
    if (actionId === "desktop") {
      if (!unityBoundChat && (!developerOptionsEnabled || !computerUseEnabled)) {
        setError(t("computerUse.disabled"));
        return;
      }
      setError("");
      setInput((current) => {
        if (/^\/desktop(?:\s|$)/i.test(current.trimStart())) {
          return current;
        }
        return current.trim() ? `/desktop ${current.trimStart()}` : "/desktop ";
      });
      return;
    }
    setRightSidebarCollapsed(false);
    const desktopAction =
      actionId === "screenshot" || actionId === "annotation" || actionId === "browser" ? actionId : "";
    if (desktopAction) {
      const finishCapture = desktopAction === "screenshot" ? reserveUnityCapture() : undefined;
      try {
        const payload = await requestAgentDesktopAction(endpoint, {
          action: desktopAction,
          prompt: readComposerInput().trim(),
          sessionId: sessionId || undefined,
          clientTurnId: selectedForegroundTurn?.sessionId === sessionId
            ? selectedForegroundTurn?.clientTurnId : activeRuntimeCancelTarget?.clientTurnId,
          projectPath: activeRuntimeProjectPath || undefined,
          projectRoot: activeRuntimeProjectPath || undefined,
          params: desktopAction === "screenshot" ? { projectPath: activeRuntimeProjectPath || undefined } : {},
        });
        if (desktopAction === "screenshot") {
          finishCapture?.(presentDesktopScreenshot(payload));
        } else {
          const message =
            payload.status === "executed"
              ? t("notice.desktopActionExecuted", { action: action.label })
              : payload.error ? actionErrorMessage("appActionError.runDesktopAction", payload.error, { action: action.label })
                : t("notice.desktopActionRecorded", { action: action.label, status: payload.status || "recorded" });
          setRuntimeNotice(message);
        }
        if (payload.event) {
          prependDesktopAction(payload.event);
        }
        void refreshRuntimeRuns(false);
      } catch (cause) {
        finishCapture?.(false);
        const message = actionErrorMessage("appActionError.runDesktopAction", cause, { action: action.label });
        setRuntimeNotice(message);
        setError(message);
      }
    }
  }

  const handoffSourceId = useRef(activeChatId);
  handoffSourceId.current = activeChatId;
  async function openNewConversationWithHandoff() {
    if (!displayChat) return;
    const projectPath = displayChat.projectPath || "";
    const composerInput = readComposerInput();
    let seed = composerInput;
    if (!seed.trim()) {
      const chat = await readContextChat(displayChat.id).catch(reportChatSaveError);
      if (!chat || handoffSourceId.current !== displayChat.id) return;
      const original = buildChatHistory(chat.items, t, chat.items, true)
        .filter(item => item.role === "user" && item.sourceText?.trim()).at(-1);
      seed = readComposerInput().trim() ? readComposerInput() : original?.sourceText || "";
    }
    seedNewConversationDraft(projectPath, seed, readComposerAttachments());
    setDraftHandoffSource({ chatId: displayChat.id, projectPath });
    newConversation(projectPath, displayChat.projectType || (projectPath ? "unity" : "general"));
  }

  async function compactChat() {
    if (isChatRunActive(activeChatId) || visibleQueued.length > 0 || compacting) {
      setError(t("compact.busy"));
      return;
    }
    const owner = await loadCompleteChat(activeChatId).catch(() => undefined);
    if (!owner || (!owner.items.length && !owner.sessionId)) {
      setError(t("compact.noContent"));
      return;
    }
    let targetEndpoint = endpoint;
    if (!runtimeConnected) {
      const readyEndpoint = await startRuntime();
      if (!readyEndpoint) {
        return;
      }
      targetEndpoint = readyEndpoint;
    }
    await runContextCompaction({
      chatId: owner.id,
      endpoint: targetEndpoint,
      trigger: "manual",
      phase: "standalone",
      provider: providerSnapshot.provider,
      model: providerSnapshot.model,
      contextLimit: selectedContextWindow.known ? selectedContextWindow.limit : undefined,
    });
  }

  function openSettingsSection(section: SettingsSection = "general", modelPanel?: ModelSettingsPanel) {
    setSettingsSearchSelection(null);
    setInitialModelSettingsPanel(modelPanel);
    setActiveSettingsSection(section);
    if (activeView !== "settings") {
      void openSettings();
    }
  }

  async function createGoalFromSlash(raw: string) {
    const body = raw.replace(/^\/goal\s*/i, "").trim();
    if (!body) {
      setError(t("goal.empty"));
      return;
    }
    // 支持尾部唤醒指令："… +30m/+2h" 一次性、"… every 30m/2h" 周期；间隔越界由网关报错。
    const directive = parseGoalWakeDirective(body);
    if (!directive.title) {
      setError(t("goal.empty"));
      return;
    }
    try {
      const ownerChatId = ensureActiveChat();
      updateChat(ownerChatId, (chat) => touchChat({
        ...chat,
        title: chat.title || directive.title,
        sessionId: chat.sessionId || `session-${ownerChatId}`,
      }));
      await persistChatsNow(ownerChatId);
      const ownerChat = getChatById(ownerChatId);
      const payload = await createAgentGoal(endpoint, {
        title: directive.title,
        wakeAt: directive.wakeAt,
        wakeEveryMinutes: directive.wakeEveryMinutes,
        sessionId: ownerChat?.sessionId,
        chatId: ownerChatId,
        projectPath: ownerChat?.projectPath || activeRuntimeProjectPath || undefined,
        projectRoot: ownerChat?.projectPath || activeRuntimeProjectPath || undefined,
      });
      upsertAgentGoal(payload.goal);
      setRuntimeNotice(t("goal.created"));
      setInput("");
    } catch (cause) {
      setError(actionErrorMessage("appActionError.createGoal", cause));
    }
  }

  async function handleGoalSlashCommand(raw: string) {
    const argument = raw.replace(/^\/goal\s*/i, "").trim();
    const command = argument.toLowerCase();
    if (!argument) {
      setRuntimeNotice(
        activeAgentGoal
          ? t("goal.current", {
            title: activeAgentGoal.title || activeAgentGoal.summary || activeAgentGoal.goalId,
            status: t(
              activeAgentGoal.status === "blocked"
                ? "goal.statusBlocked"
                : activeAgentGoal.status === "paused"
                  ? "goal.statusPaused"
                  : "goal.statusActive",
            ),
          })
          : t("goal.noInProgress"),
      );
      setInput("");
      return;
    }
    if (command === "pause" || command === "resume" || command === "clear") {
      if (!activeAgentGoal) {
        setRuntimeNotice(t("goal.noInProgress"));
        setInput("");
        return;
      }
      const status = command === "pause" ? "paused" : command === "resume" ? "active" : "cancelled";
      try {
        const payload = await updateAgentGoal(endpoint, activeAgentGoal.goalId, {
          status,
          sessionId: activeAgentGoal.sessionId,
          chatId: activeAgentGoal.chatId,
          projectRoot: activeAgentGoal.projectRoot,
        });
        upsertAgentGoal(payload.goal);
        setRuntimeNotice(t(command === "pause" ? "goal.paused" : command === "resume" ? "goal.resumed" : "goal.cleared"));
        setInput("");
      } catch (cause) {
        const failureKey = command === "pause" ? "pauseGoal" : command === "resume" ? "resumeGoal" : "clearGoal";
        setError(actionErrorMessage(`appActionError.${failureKey}`, cause));
      }
      return;
    }
    if (activeAgentGoal) {
      setError(t("goal.alreadyActive"));
      return;
    }
    await createGoalFromSlash(raw);
  }

  async function createMemoryFromSlash(raw: string) {
    const text = raw.replace(/^\/memory\s*/i, "").trim();
    if (!text) {
      setError(t("memory.empty"));
      return;
    }
    try {
      const payload = await createAgentMemory(endpoint, {
        text,
        scope: activeRuntimeProjectPath ? "project" : "user",
        kind: "preference",
        source: "slash",
        projectPath: activeRuntimeProjectPath || undefined,
        projectRoot: activeRuntimeProjectPath || undefined,
      });
      upsertAgentMemory(payload.memory);
      setRuntimeNotice(t("memory.created"));
      setInput("");
    } catch (cause) {
      setError(actionErrorMessage("appActionError.saveMemory", cause));
    }
  }

  async function submitMessage(event?: FormEvent, deliveryMode: "steer" | "queue" = "steer") {
    event?.preventDefault();
    if (activeChatPending) {
      setRuntimeNotice(t("common.loading"));
      return;
    }
    if (attachmentLoadsRef.current > 0) return;
    const submittedDraft = readComposerDraft();
    const composerMessage = submittedDraft.input.trim();
    const composerAttachments = submittedDraft.attachments;
    let message = composerMessage;
    let computerUseRequested = false;
    if (!composerMessage && composerAttachments.length === 0) {
      return;
    }
    if (!validateMessageAttachmentCounts(composerAttachments)) return;
    const submittedOwner = predictionOptions.owner;
    const revision = cancelOwnerPrediction(submittedOwner, latestPredictionReply?.turnId);
    const submittedAt = predictionActivityTime(submittedOwner);
    setError("");
    setChatRunError("", activeChatId);
    const owner = activeChatId ? await loadCompleteChat(activeChatId).catch(() => undefined) : undefined;
    if (activeChatId && !owner) {
      setError(t("chat.sessionRestoreFailed"));
      return;
    }
    if (pendingReplyQuestionId) {
      if (replySubmitInFlightRef.current) return;
      const question = agentQuestions.find((item) => item.questionId === pendingReplyQuestionId);
      if (!question) {
        setPendingQuestionReply(null);
        return;
      }
      replySubmitInFlightRef.current = true;
      try {
        const answerChat = await loadQuestionOwner(question);
        const payload = await answerAgentQuestion(endpoint, pendingReplyQuestionId, {
          answer: composerMessage,
          selectedOptionId: "custom",
      attachments: serializeChatAttachments(composerAttachments),
          sessionId: question.sessionId || answerChat?.sessionId,
          projectRoot: question.projectRoot || answerChat?.projectPath || undefined,
        });
        upsertAgentQuestion({
          ...payload.question,
          runtimeContinuation: payload.runtimeContinuation || payload.question.runtimeContinuation,
        });
        if (answerChat) {
      const answerItem = questionAnswerItem(payload.question, payload.question.answer || composerMessage, composerAttachments);
          persistQuestionAnswer(answerChat.id, answerItem);
        }
        setPendingQuestionReply((current) => current?.questionId === pendingReplyQuestionId ? null : current);
        setInput("");
        setAttachments([]);
        void refreshRuntimeRuns(false);
      } catch (cause) {
        setError(actionErrorMessage("appActionError.sendAnswer", cause));
      } finally {
        replySubmitInFlightRef.current = false;
      }
      return;
    }
    if (!chatAvailable) {
      return;
    }
    if (message === "/compact" || message.startsWith("/compact ")) {
      void compactChat();
      setInput("");
      return;
    }
    if (message === "/goal" || message.startsWith("/goal ")) {
      void handleGoalSlashCommand(message);
      return;
    }
    if (message === "/memory" || message.startsWith("/memory ")) {
      void createMemoryFromSlash(message);
      return;
    }
    if (message === "/delegate" || message.startsWith("/delegate ")) {
      const command = parseDelegateCommand(
        message,
        skills.map((skill) => skill.name),
      );
      const { materials, unsupported } = delegateMaterials(composerAttachments, command);
      if (unsupported.length) {
        setError(t("subagent.delegateUnsupportedAttachments", { names: unsupported.join(", ") }));
        return;
      }
      const parentChatId = ensureActiveChat();
      const finish = beginRetainedSubmission(parentChatId, submittedDraft);
      if (!finish) return;
      let accepted = false;
      try {
        accepted = await startSubAgentTask(
          command.toolName ? "skill_delegate" : undefined,
          command.task || undefined,
          command.toolName,
          command.targetKind === "skill" ? command.task : undefined,
          materials,
          parentChatId,
        );
      } finally {
        finish(accepted);
      }
      return;
    }
    if (message === "/handoff" || message.startsWith("/handoff ")) {
      setHandoffSendOpen((current) => !current);
      setInput("");
      return;
    }
    if (message === "/desktop" || message.startsWith("/desktop ")) {
      if (!unityBoundChat && (!developerOptionsEnabled || !computerUseEnabled)) {
        setError(t("computerUse.disabled"));
        return;
      }
      const task = message.replace(/^\/desktop\s*/i, "").trim();
      if (!task) {
        setError(t("computerUse.taskRequired"));
        return;
      }
      if (unityBoundChat && (!developerOptionsEnabled || !computerUseEnabled)) {
        message = `${t("computerUse.unityCue")}\n\n${task}`;
      } else {
        message = task;
        computerUseRequested = true;
      }
    }
    const nextClientTurnId = `turn-${Date.now()}-${Math.random().toString(16).slice(2)}`;
    setNavigationOnlyChatId("");
    const ownerChatId = ensureActiveChat();
    const finishSubmission = beginSubmission(submittedDraft);
    const ownerChat = owner || getChatById(ownerChatId);
    const submitAgentMode = ownerChat?.agentMode === "execute" || ownerChat?.agentMode === "plan" || ownerChat?.agentMode === "orchestrator"
      ? ownerChat.agentMode
      : ownerChat?.planMode ? "plan" : "execute";
    const turn: QueuedTurn = {
      id: nextClientTurnId,
      chatId: ownerChatId,
      agentMode: submitAgentMode,
      subAgentRoute: submitAgentMode === "orchestrator" ? ownerChat?.subAgentRoute : undefined,
      planMode: submitAgentMode === "plan",
      text: message,
      attachments: composerAttachments,
      providerLabel: providerSnapshot.providerLabel,
      provider: providerSnapshot.provider,
      model: providerSnapshot.model,
      computerUseRequested,
      unityCaptureRequested: Boolean(submittedDraft.unityCaptureRequested),
      computerUseVisualTheme: computerUseRequested || activeProjectType === "unity" ? theme : undefined,
      computerUseVisualAccent: computerUseRequested || activeProjectType === "unity" ? resolveComputerUseAccentHex() || undefined : undefined,
      onCompletedReply: (_reply, sessionId, turnId) => {
        if (isCurrentPredictionGeneration(submittedOwner, revision)) {
          onForegroundPrediction.current?.(ownerChatId, sessionId, turnId, submittedAt);
        }
      },
    };
    let accepted = false;
    try {
      const result = await submitTurn(turn, { deliveryMode });
      accepted = result === "started" || result === "steered" || result === "queued";
    } catch (cause) {
      setChatRunError(actionErrorMessage("appActionError.sendMessage", cause), ownerChatId);
    } finally {
      const owner = getChatById(ownerChatId);
      finishSubmission(accepted, owner && !isUnstartedChat(owner) ? ownerChatId : undefined);
    }
  }

  function stopInteractiveActivity(actionId?: string) {
    cancelOwnerPrediction(predictionOptions.owner, latestPredictionReply?.turnId);
    if (actionId) {
      const action = activeDesktopActions.find((candidate) => (candidate.actionId || candidate.id) === actionId);
      const owner = action?.sessionId && action.clientTurnId && foreground.find(({ turn }) =>
        turn.sessionId === action.sessionId && turn.clientTurnId === action.clientTurnId);
      if (owner && stopCurrentRun(owner.turn.chatId)) {
        return;
      }
      void cancelDesktopAction(actionId);
      return;
    }
    if (activeChatId && stopCurrentRun(activeChatId)) return;
    if (activeRuntimeCancelTarget) {
      void stopObservedRuntimeTurn(activeRuntimeCancelTarget, "user_stop");
      return;
    }
    if (selectedCompaction && activeChatId) {
      cancelCompaction(activeChatId);
    }
  }

  async function stopObservedRuntimeTurn(
    target: { sessionId?: string; clientTurnId?: string; turnId?: string },
    reason: string,
  ): Promise<{
    ok: boolean;
    dispatchStopped?: boolean;
    alreadyTerminal?: boolean;
    status?: string;
    turnId?: string;
    unityWriteMayHaveExecuted?: boolean;
  }> {
    const { sessionId, clientTurnId, turnId } = target;
    const owner = sessionId && clientTurnId ? runtimeActivityOwner(chats, { sessionId, clientTurnId, turnId }) : undefined;
    if (owner?.items.some((item) => item.type === "streaming" && item.clientTurnId === clientTurnId && item.stopRequested)) {
      return { ok: false };
    }
    if (owner && clientTurnId) updateChat(owner.id, (chat) => markRuntimeStreamStopping(chat, clientTurnId, true));
    let result: Awaited<ReturnType<typeof requestAgentRunCancel>>;
    try {
      result = await requestAgentRunCancel(endpoint, { sessionId, clientTurnId, turnId, reason });
      if (!result.ok) throw new Error(result.status || "Agent cancellation was not accepted.");
    } catch (cause) {
      if (owner && clientTurnId) updateChat(owner.id, (chat) => markRuntimeStreamStopping(chat, clientTurnId, false));
      setError(actionErrorMessage("appActionError.stopWork", cause));
      return { ok: false };
    }
    const resolvedSessionId = result.sessionId || sessionId;
    const resolvedTurnId = result.turnId || turnId || result.event?.turnId;
    const resolvedClientTurnId = result.clientTurnId || clientTurnId;
    const dispatchStopped = Boolean(result.dispatchStopped || result.alreadyTerminal);
    const writeExecuted = result.unityWriteMayHaveExecuted === true;
    if (dispatchStopped) {
      if (resolvedSessionId && (resolvedTurnId || resolvedClientTurnId)) {
        patchRuntimeRun({
          sessionId: resolvedSessionId,
          turnId: resolvedTurnId,
          clientTurnId: resolvedClientTurnId,
          status: result.status === "interrupted" || result.alreadyTerminal && result.status ? result.status : "cancel_requested",
          dispatchStopped: true,
          unityWriteMayHaveExecuted: writeExecuted,
        });
      }
      if (owner && resolvedClientTurnId) {
        updateChat(owner.id, (chat) => {
          const stream = chat.items.find((item) => isExternalRuntimeStream(item)
            && item.clientTurnId === resolvedClientTurnId
            && (!resolvedTurnId || !item.turnId || item.turnId === resolvedTurnId));
          if (stream && stream.type === "streaming") {
            const startedAtMs = stream.createdAt ? Date.parse(stream.createdAt) : NaN;
            const elapsedSeconds = Number.isFinite(startedAtMs)
              ? Math.max(0, Math.round((Date.now() - startedAtMs) / 1000) || 0)
              : 0;
            const stopped = finalizeInterruptedStreamingTurn(
              { ...stream, turnId: resolvedTurnId || stream.turnId },
              {
                sessionId: resolvedSessionId || owner.sessionId,
                elapsedSeconds,
                cancelledText: "",
                stopAcknowledgement: { unityWriteMayHaveExecuted: writeExecuted },
              },
            );
            return { ...chat, items: chat.items.map((item) => item === stream ? stopped : item) };
          }
          let changed = false;
          const items = chat.items.map((item) => {
            if (item.type !== "agent" || item.response.dispatchStopped) return item;
            const itemTurnId = item.response.turnId || item.response.turn_id;
            if (item.response.clientTurnId !== resolvedClientTurnId
              || (resolvedTurnId && itemTurnId && itemTurnId !== resolvedTurnId)) {
              return item;
            }
            changed = true;
            const response = result.status === "interrupted" ? {
              ...item.response,
              status: "interrupted",
              plan: { ...item.response.plan, nextStep: "interrupted", businessStatus: undefined,
                completionGate: { status: "interrupted", reason: "interrupted" },
                taskCompletion: { ...item.response.plan.taskCompletion, status: "interrupted" } },
              unityWriteMayHaveExecuted: writeExecuted,
              dispatchStopped: true,
            } : { ...item.response, dispatchStopped: true };
            return { ...item, response };
          });
          return changed ? { ...chat, items } : chat;
        });
      }
    }
    void refreshRuntimeRuns(false);
    if (result.cancelledSubAgentTaskIds?.length) void loadSubAgents(false);
    return {
      ok: true,
      dispatchStopped,
      alreadyTerminal: result.alreadyTerminal,
      status: result.status,
      turnId: resolvedTurnId,
      unityWriteMayHaveExecuted: writeExecuted,
    };
  }

  function validateMessageAttachmentCounts(items: readonly ChatAttachment[]) {
    const counts = messageAttachmentCounts(items);
    if (counts.files <= MAX_FILES_PER_MESSAGE && counts.quotes <= MAX_QUOTES_PER_MESSAGE) return true;
    showTransientFailure("upload", t("attachments.messageLimits", {
      files: MAX_FILES_PER_MESSAGE,
      quotes: MAX_QUOTES_PER_MESSAGE,
    }));
    return false;
  }

  async function addComposerFiles(files: FileList | File[] | null) {
    if (!files || files.length === 0) {
      return;
    }
    cancelOwnerPrediction(predictionOptions.owner, latestPredictionReply?.turnId);
    const composerAttachments = readComposerAttachments();
    const remaining = Math.max(0, MAX_FILES_PER_MESSAGE - messageAttachmentCounts(composerAttachments).files - attachmentLoadsRef.current);
    if (remaining === 0) {
      const message = t("attachments.limitReached", { max: MAX_FILES_PER_MESSAGE });
      showTransientFailure("upload", message);
      return;
    }
    const selected = Array.from(files).slice(0, remaining);
    const replyQuestion = pendingReplyQuestionId
      ? agentQuestions.find((question) => question.questionId === pendingReplyQuestionId)
      : undefined;
    const chatId = replyQuestion?.sessionId || activeChatId || ensureActiveChat();
    const nextAttachments: ChatAttachment[] = [];
    const appendAttachments = reserveAttachmentAppend();
    attachmentLoadsRef.current += selected.length;
    setAttachmentsLoading(true);
    try {
      for (const file of selected) {
        try {
          const attachment = await ingestChatAttachment(file, { endpoint, chatId, developerOptionsEnabled }, t);
          nextAttachments.push(attachment);
        } catch (cause) {
          showTransientFailure("upload", actionErrorMessage("attachments.readFileFailed", cause));
        }
      }
      appendAttachments((current) => {
        const available = Math.max(0, MAX_FILES_PER_MESSAGE - messageAttachmentCounts(current).files);
        return nextAttachments.slice(0, available);
      });
    } finally {
      attachmentLoadsRef.current -= selected.length;
      setAttachmentsLoading(attachmentLoadsRef.current > 0);
    }
    if (files.length > remaining) {
      const message = t("attachments.limitOneTurn", { max: MAX_FILES_PER_MESSAGE });
      showTransientFailure("upload", message);
    }
  }

  function removeAttachment(id: string) {
    setAttachments((current) => current.filter((attachment) => attachment.id !== id));
  }

  async function reconcileSubAgentHandoffs(tasks: SubAgentTask[]) {
    for (const task of tasks) {
      if (!task.parentChatId) {
        continue;
      }
      const parentChat = getChatById(task.parentChatId);
      if (!parentChat || subAgentHandoffBusyRef.current.has(task.id)) {
        continue;
      }
      subAgentHandoffBusyRef.current.add(task.id);
      try {
        const eventItems = subAgentLifecycleItems(task, t("agent.subagentTask"));
        const handoffId = `subagent-${task.id}`;
        const adoptedItem = subAgentAdoptedHistoryItem(task);
        const released = await readReleasedChatItems(parentChat.id, [...eventItems.map(item => item.id), handoffId]);
        if (!getChatById(parentChat.id)) continue;
        const changed = updateChat(parentChat.id, (chat) => {
          const current = new Map([...released, ...chat.items].map(item => [item.id, item]));
          const updates: ConversationItem[] = [];
          let structureChanged = false;
          for (const item of eventItems) {
            const previous = current.get(item.id);
            if (!previous) {
              updates.push(item);
              structureChanged = true;
            } else if (previous.type === "timeline_event") {
              const payload = { ...previous.event.payload, ...item.event.payload };
              if (!chatStorageValuesEqual(payload, previous.event.payload)) {
                updates.push({ ...previous, event: { ...previous.event, payload } });
              }
            }
          }
          const handoff = current.get(handoffId);
          const handoffChanged = adoptedItem
            ? handoff?.type !== "subagent" || !isMergedAdopted(handoff.task) : chat.items.some(item => item.id === handoffId);
          if (handoffChanged && adoptedItem) updates.push(adoptedItem);
          if (!updates.length && !handoffChanged) return chat;
          const replacements = new Map(updates.map(item => [item.id, item]));
          const items = chat.items.flatMap(item => {
            const update = replacements.get(item.id);
            if (update) {
              replacements.delete(item.id);
              return [update];
            }
            return handoffChanged && item.id === handoffId ? [] : [item];
          });
          if (replacements.size) {
            items.push(...replacements.values());
            items.sort((left, right) => {
              const leftCreatedAt = "createdAt" in left ? left.createdAt : left.type === "subagent" ? left.task.mergedAt || left.task.updatedAt : "";
              const rightCreatedAt = "createdAt" in right ? right.createdAt : right.type === "subagent" ? right.task.mergedAt || right.task.updatedAt : "";
              const leftTime = Date.parse(leftCreatedAt || "");
              const rightTime = Date.parse(rightCreatedAt || "");
              return Number.isFinite(leftTime) && Number.isFinite(rightTime) ? leftTime - rightTime : 0;
            });
          }
          const next = { ...chat, items };
          return structureChanged || handoffChanged ? touchChat(next, task.updatedAt || chat.updatedAt) : next;
        });
        if (changed || task.handoffStatus === "handoff_pending") await persistChatsNow(parentChat.id);
        if (task.handoffStatus === "handoff_pending") {
          const acknowledged = await acknowledgeSubAgentHandoff(endpoint, task.id, task.revision);
          setSubAgentList((current) => updateSubAgentList(current, acknowledged.task));
          setSelectedSubAgent((current) => (current?.id === acknowledged.task.id
            ? latestSubAgentTask(current, acknowledged.task) : current));
        }
      } catch {
        // The runtime keeps handoff_pending until its parent chat is durable.
      } finally {
        subAgentHandoffBusyRef.current.delete(task.id);
      }
    }
  }

  async function loadSubAgents(includeEvents = false) {
    if (!runtimeConnected && !includeEvents) {
      return;
    }
    const requestId = ++subAgentListRequestRef.current;
    const parentChatId = subAgentParentChatRef.current;
    const sameScope = () => endpoint === backendReadyEndpointRef.current && parentChatId === subAgentParentChatRef.current;
    try {
      const [global, scoped] = await Promise.all([
        fetchSubAgents(endpoint, true),
        parentChatId ? fetchSubAgents(endpoint, true, parentChatId) : null,
      ]);
      if (requestId <= appliedSubAgentListRequestRef.current || !sameScope()) return;
      const payload = scoped ? combineSubAgentLists(global, scoped) : global;
      appliedSubAgentListRequestRef.current = requestId;
      setSubAgentList((current) => reconcileSubAgentList(current, payload));
      setSelectedSubAgent((current) => reconcileSelectedSubAgent(current, payload.tasks));
      setSubAgentListRead({ parentChatId, error: "" });
    } catch (cause) {
      if (requestId <= appliedSubAgentListRequestRef.current || requestId !== subAgentListRequestRef.current || !sameScope()) return;
      setSubAgentListRead({ parentChatId, error: subAgentActionMessage("list", cause) });
    }
  }

  async function startSubAgentTask(
    roleOverride?: string,
    taskOverride?: string,
    toolName?: string,
    skillArguments?: string,
    selectedMaterials: Array<Record<string, unknown>> = [],
    parentChatId = ensureActiveChat(),
  ) {
    const agentName = pickSubAgentName();
    const projectPath = workspaceProjectPath;
    const hasPackage = outfitPackagePath.trim().length > 0;
    const role = roleOverride || "llm_readonly";
    const defaultTask =
      role === "skill_delegate"
        ? `Run the delegated skill ${toolName || ""} and report its output.`.trim()
        : role === "outfit_import_plan_review"
          ? "Inspect the selected outfit package and return a supervised import plan summary."
          : role === "validation_triage"
            ? "Run read-only validation triage and summarize findings."
            : hasPackage
            ? `Inspect the outfit package ${outfitPackagePath.trim()} and return a supervised import plan summary.`
            : "Review the local Unity project index and summarize changed scanner families.";
    const task = taskOverride?.trim() || defaultTask;
    setActiveView("chat");
    setError("");
    setSubAgentError("");
    try {
      updateChat(parentChatId, (chat) => touchChat({ ...chat, title: chat.title || task }));
      let targetEndpoint = endpoint;
      if (!runtimeConnected) {
        const readyEndpoint = await startRuntime();
        if (!readyEndpoint) {
          reportSubAgentActionError("disconnected", undefined, parentChatId, true);
          return false;
        }
        targetEndpoint = readyEndpoint;
      }
      await persistChatsNow(parentChatId);
      const parentChat = getChatById(parentChatId);
      const payload = await createSubAgent(targetEndpoint, {
        role,
        task,
        displayName: agentName,
        parentChatId,
        parentSessionId: parentChat?.sessionId || "",
        projectPath: parentChat?.projectPath || projectPath,
        ...(selectedMaterials.length ? { selectedMaterials } : {}),
        params: {
          projectPath,
          packagePath: outfitPackagePath.trim(),
          ...(toolName ? { toolName } : {}),
          ...(skillArguments?.trim() ? { skillArguments: skillArguments.trim() } : {}),
        },
      });
      if (!payload.ok || !payload.task) throw new Error("Sub-agent creation returned no accepted task.");
      if (subAgentParentChatRef.current === parentChatId) {
        subAgentSelectionIntentRef.current = payload.task.id;
        setSelectedSubAgent((current) => latestSubAgentTask(current, payload.task));
        setSelectedSubAgentPanelOpen(true);
      }
      setSubAgentList((current) => updateSubAgentList(current, payload.task));
      void loadSubAgents(false);
      return true;
    } catch (cause) {
      reportSubAgentActionError("start", cause, parentChatId, true);
      return false;
    }
  }

  function beginSubAgentAction(taskId: string): boolean {
    if (subAgentActionBusyRef.current.has(taskId)) {
      return false;
    }
    setSubAgentError("");
    subAgentActionBusyRef.current.add(taskId);
    setSubAgentActionBusyTaskIds(new Set(subAgentActionBusyRef.current));
    return true;
  }

  function endSubAgentAction(taskId: string) {
    subAgentActionBusyRef.current.delete(taskId);
    setSubAgentActionBusyTaskIds(new Set(subAgentActionBusyRef.current));
  }

  async function cancelSubAgentTask(taskId: string) {
    if (!beginSubAgentAction(taskId)) {
      return;
    }
    try {
      const payload = await cancelSubAgent(endpoint, taskId);
      setSubAgentList((current) => updateSubAgentList(current, payload.task));
      setSelectedSubAgent((current) => (current?.id === payload.task.id ? latestSubAgentTask(current, payload.task) : current));
      await refreshSelectedSubAgentTask(taskId, "if-current");
    } catch (cause) {
      reportSubAgentActionError("cancel", cause, subAgentParentChatId);
    } finally {
      endSubAgentAction(taskId);
    }
  }

  async function resumeSubAgentTask(taskId: string, question: string): Promise<boolean> {
    if (!beginSubAgentAction(taskId)) {
      return false;
    }
    const selectionIntentAtStart = subAgentSelectionIntentRef.current;
    try {
      const payload = await resumeSubAgent(endpoint, taskId, { task: question });
      setSubAgentList((current) => updateSubAgentList(current, payload.task));
      if (
        selectionIntentAtStart !== taskId
        || subAgentSelectionIntentRef.current !== selectionIntentAtStart
      ) {
        return true;
      }
      setSelectedSubAgent((current) => latestSubAgentTask(current, payload.task));
      subAgentSelectionIntentRef.current = payload.task.id;
      await refreshSelectedSubAgentTask(payload.task.id, "if-current");
      return true;
    } catch (cause) {
      reportSubAgentActionError("followUp", cause, subAgentParentChatId);
      return false;
    } finally {
      endSubAgentAction(taskId);
    }
  }

  async function refreshSelectedSubAgentTask(taskId: string, mode: "select" | "if-current" = "select") {
    const requestId = mode === "select" ? ++subAgentInspectRequestRef.current : subAgentInspectRequestRef.current;
    if (mode === "select") {
      subAgentSelectionIntentRef.current = taskId;
    }
    const parentChatId = subAgentParentChatRef.current;
    const isCurrent = () => endpoint === backendReadyEndpointRef.current && parentChatId === subAgentParentChatRef.current
      && requestId === subAgentInspectRequestRef.current
      && subAgentSelectionIntentRef.current === taskId;
    try {
      const payload = await fetchSubAgent(endpoint, taskId);
      if (!isCurrent()) return;
      if (payload.task.parentChatId !== parentChatId) {
        setSubAgentError(t("subagent.actionErrors.taskUnavailable"));
        return;
      }
      setSubAgentList((current) => updateSubAgentList(current, payload.task));
      setSelectedSubAgent((current) => latestSubAgentTask(current, payload.task));
    } catch (cause) {
      if (isCurrent()) reportSubAgentActionError("detail", cause, subAgentParentChatId);
    }
  }

  async function inspectSubAgentTask(taskId: string) {
    const task = activeSubAgentTasks.find((item) => item.id === taskId);
    setSelectedSubAgent((current) => task ? latestSubAgentTask(current, task) : null);
    setSubAgentError("");
    setSelectedSubAgentPanelOpen(true);
    await refreshSelectedSubAgentTask(taskId);
  }

  async function openSubAgentWorkspace() {
    setSubAgentSidebarOpen(true);
    setSelectedSubAgentPanelOpen(false);
    setRightSidebarCollapsed(false);
    if (subAgentListError) void loadSubAgents(true);
  }

  function subAgentActionMessage(
    action: "start" | "list" | "detail" | "cancel" | "followUp" | "adopt" | "dismiss" | "selection" | "disconnected" | "parentUnavailable",
    cause?: unknown,
  ) {
    if (developerOptionsEnabled && cause !== undefined) console.warn(`Sub-agent action failed: ${action}`, cause);
    if (cause instanceof ApiError) {
      if (cause.status === 409) return t("subagent.actionErrors.stateChanged");
      if (cause.status === 404 && (action === "detail" || action === "cancel" || action === "adopt" || action === "dismiss")) {
        return t("subagent.actionErrors.taskUnavailable");
      }
    }
    return t(`subagent.actionErrors.${action}`);
  }

  function reportSubAgentActionError(
    action: Parameters<typeof subAgentActionMessage>[0], cause: unknown, parentChatId: string, showInChat = false,
  ) {
    if (parentChatId === subAgentParentChatRef.current) {
      const message = subAgentActionMessage(action, cause);
      if (showInChat) setError(message);
      setSubAgentError(message);
    }
  }

  async function mergeSubAgentTask(task: SubAgentTask, decision: "adopted" | "dismissed") {
    if (!beginSubAgentAction(task.id)) {
      return;
    }
    try {
      if (!task.parentChatId || !(await loadCompleteChat(task.parentChatId))) {
        reportSubAgentActionError("parentUnavailable", undefined, subAgentParentChatId);
        return;
      }
      const latest = await fetchSubAgent(endpoint, task.id);
      const payload = await mergeSubAgent(endpoint, task.id, {
        decision,
        chatId: latest.task.parentChatId || task.parentChatId,
        expectedRevision: latest.task.revision,
      });
      setSubAgentList((current) => updateSubAgentList(current, payload.task));
      setSelectedSubAgent((current) => (current && current.id === payload.task.id ? latestSubAgentTask(current, payload.task) : current));
      await reconcileSubAgentHandoffs([payload.task]);
      await loadSubAgents(true);
      await refreshSelectedSubAgentTask(payload.task.id, "if-current");
      setActiveView("chat");
    } catch (cause) {
      reportSubAgentActionError(decision === "adopted" ? "adopt" : "dismiss", cause, subAgentParentChatId);
      void loadSubAgents(false);
    } finally {
      endSubAgentAction(task.id);
    }
  }

  function handleConversationMouseUp() {
    window.setTimeout(() => {
      const quote = conversationQuoteFromSelection(window.getSelection());
      if (!quote) {
        setSelectionMenu(null);
        return;
      }
      setSelectionMenu(quote);
    }, 0);
  }

  function clearSelectionMenu() {
    setSelectionMenu(null);
    window.getSelection()?.removeAllRanges();
  }

  function addSelectionToComposer(text: string) {
    if (messageAttachmentCounts(readComposerAttachments()).quotes >= MAX_QUOTES_PER_MESSAGE) {
      showTransientFailure("upload", t("attachments.quoteLimitReached", { max: MAX_QUOTES_PER_MESSAGE }));
    } else {
      const quote = selectedTextAttachment(text);
      reserveAttachmentAppend()((current) => messageAttachmentCounts(current).quotes < MAX_QUOTES_PER_MESSAGE
        ? [quote]
        : []);
    }
    clearSelectionMenu();
    document.querySelector<HTMLTextAreaElement>("[data-chat-composer-dock] textarea:enabled")?.focus();
  }

  async function openSelectionInSubAgent(text: string) {
    const selectedText = text.trim();
    if (!selectedText) {
      clearSelectionMenu();
      return;
    }
    const projectPath = workspaceProjectPath;
    const agentName = pickSubAgentName();
    setActiveView("chat");
    clearSelectionMenu();
    setSelectedSubAgentPanelOpen(true);
    setSubAgentError("");
    let parentChatId = subAgentParentChatRef.current;
    try {
      let targetEndpoint = endpoint;
      if (!runtimeConnected) {
        const readyEndpoint = await startRuntime();
        if (!readyEndpoint) {
          reportSubAgentActionError("disconnected", undefined, parentChatId);
          return;
        }
        targetEndpoint = readyEndpoint;
      }
      parentChatId = ensureActiveChat();
      updateChat(parentChatId, (chat) => touchChat({
        ...chat,
        title: chat.title || selectedText.slice(0, 80),
      }));
      await persistChatsNow(parentChatId);
      const parentChat = getChatById(parentChatId);
      const payload = await createSubAgent(targetEndpoint, {
        role: "llm_readonly",
        task: "Review the selected conversation excerpt in a scoped sub-agent thread.",
        selectedMaterials: [{ content: { text: selectedText } }],
        displayName: agentName,
        parentChatId,
        parentSessionId: parentChat?.sessionId || "",
        projectPath: parentChat?.projectPath || projectPath,
        params: {
          projectPath,
          source: "selection-menu",
        },
      });
      if (!payload.ok || !payload.task) throw new Error("Sub-agent creation returned no accepted task.");
      if (subAgentParentChatRef.current === parentChatId) {
        subAgentSelectionIntentRef.current = payload.task.id;
        setSelectedSubAgent((current) => latestSubAgentTask(current, payload.task));
      }
      setSubAgentList((current) => updateSubAgentList(current, payload.task));
      await reconcileSubAgentHandoffs([payload.task]);
      void loadSubAgents(false);
    } catch (cause) {
      reportSubAgentActionError("selection", cause, parentChatId);
    }
  }

  function askInNewSession(text: string) {
    void openSelectionInSubAgent(text);
  }

  function finishOnboarding() {
    try {
      window.localStorage.setItem(ONBOARDING_FLAG_KEY, "true");
    } catch {
      // Keep onboarding close usable even if local storage is blocked.
    }
    setShowOnboarding(false);
    setShowOnboardingLanguageGate(false);
    setOnboardingMinimized(false);
    setProviderSetupGuide(false);
    setExternalSetupGuide(false);
  }

  function returnFromOnboardingSettings() {
    setActiveView("chat");
    setProviderSetupGuide(false);
    setExternalSetupGuide(false);
    if (showOnboarding) setOnboardingMinimized(false);
  }

  function restartOnboarding() {
    try {
      window.localStorage.removeItem(ONBOARDING_FLAG_KEY);
    } catch {
      // Ignore blocked local storage.
    }
    setActiveView("chat");
    setOnboardingStep(0);
    setOnboardingMinimized(false);
    setProviderSetupGuide(false);
    setExternalSetupGuide(false);
    setShowOnboardingLanguageGate(false);
    setShowOnboarding(true);
  }

  async function completeOnboardingLanguageGate(locale: LocaleCode) {
    try {
      await setLocale(locale);
    } catch {
      return;
    }
    persistOnboardingLanguageGateCompletion();
    setShowOnboardingLanguageGate(false);
  }

  async function openDoctor() {
    setActiveView("doctor");
    setError("");
    if (!runtimeConnected || activeView === "doctor") await loadDoctor();
  }

  async function retryStartupOrHealth() {
    if (hasStartupIssue || !runtimeConnected) {
      await startRuntime({ retry: true });
      return;
    }
    try {
      await refresh();
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : String(cause);
      setStartupIssue(message);
    }
  }

  async function loadDoctor(target = endpoint) {
    const request = ++doctorRequestRef.current;
    const isCurrent = () => doctorScopeRef.current === doctorScope && doctorRequestRef.current === request;
    setLoadingDoctor(true);
    setDoctorMessage("");
    setDoctorMessageTone("ok");
    try {
      let targetEndpoint = target;
      if (!runtimeConnected && target === endpoint) {
        const readyEndpoint = await startRuntime();
        if (!readyEndpoint) {
          return;
        }
        targetEndpoint = readyEndpoint;
      }
      const payload = await fetchDoctor(targetEndpoint, workspaceUnityProjectPath);
      if (!isCurrent()) return;
      setDoctorSnapshot({ scope: doctorScope, report: payload });
      setStartupIssue("");
    } catch (cause) {
      if (isCurrent()) setError(actionErrorMessage("appActionError.loadDoctor", cause));
    } finally {
      if (isCurrent()) setLoadingDoctor(false);
    }
  }

  async function refreshDoctorAndChatRecovery() {
    if (chatPersistenceBlocked || chatRecoveries.length > 0) {
      try {
        await reloadChatStorageState();
      } catch (cause) {
        reportChatSaveError(cause);
        return;
      }
    }
    await loadDoctor();
  }

  const { fixingCheckId, lastFixResult, fixCheck } = useDoctorFixController({
    endpoint,
    projectPath: workspaceUnityProjectPath,
    onRefresh: async (result) => {
      if (result.checkId === "session.storage") {
        await reloadChatStorageState();
      }
      await loadDoctor();
      await refreshWithRetry(endpoint);
    },
    onMessage: (message, tone) => {
      setDoctorMessage(message);
      setDoctorMessageTone(tone);
    },
    onError: (message, checkId) => {
      if (checkId === "session.storage") {
        if (message) reportChatSaveError(new Error(message));
        return;
      }
      setError(message);
    },
  });

  const projectChatWorkspace = activeView === "chat" && Boolean(activeChat?.projectPath);
  const hasSubAgentActivity = activeSubAgentTasks.length > 0 || loadingSubAgents || Boolean(subAgentError || subAgentListError);
  const subAgentActivityPanel = hasSubAgentActivity ? (
    <Suspense fallback={null}>
      <SubAgentPanel
        tasks={activeSubAgentTasks}
        loading={loadingSubAgents}
        error={subAgentError || subAgentListError}
        onOpen={openSubAgentWorkspace}
      />
    </Suspense>
  ) : undefined;
  const subAgentWorkspaceSurface = subAgentSidebarActive ? (
    <div className="h-full min-h-0 overflow-hidden bg-workspace">
        <SubAgentSidebar
          tasks={activeSubAgentTasks}
          openThread={selectedSubAgentPanelOpen}
          loading={loadingSubAgents}
          timelineCache={subAgentTimelineCache}
          error={subAgentError || subAgentListError}
          onBack={() => { setSubAgentSidebarOpen(true); setSelectedSubAgentPanelOpen(false); }}
          endpoint={endpoint}
          developerOptionsEnabled={developerOptionsEnabled}
          roles={subAgentList?.roles || []}
          selected={activeSubAgentTasks.some((task) => task.id === selectedSubAgent?.id) ? selectedSubAgent : null}
          onSelect={(taskId) => void inspectSubAgentTask(taskId)}
          onCancel={(taskId) => void cancelSubAgentTask(taskId)}
          onResume={resumeSubAgentTask}
          onMerge={(task, decision) => void mergeSubAgentTask(task, decision)}
          onCopyItem={copyConversationItem}
          onOpenChatById={openChatById}
          questions={agentQuestions.filter((question) => !dismissedQuestionIds.has(question.questionId))}
          onLoadQuestion={upsertAgentQuestion}
          onAnswerQuestion={answerRuntimeQuestion}
          onDismissQuestion={(questionId) => setDismissedQuestionIds((current) => new Set(current).add(questionId))}
          onStopQuestionContinuation={stopRuntimeQuestionContinuation}
          busyTaskIds={subAgentActionBusyTaskIds}
          onClose={() => { setSubAgentSidebarOpen(false); setSelectedSubAgentPanelOpen(false); }}
        />
    </div>
  ) : null;

  const desktopWindow = isTauri();
  const runtimeStartupPhase = hasStartupIssue || smokeMode || activeView !== "chat"
    ? undefined
    : !runtimeConnected
      ? backgroundRuntimeReady ? "loadingWorkspace" : "starting"
      : !chatStorageReady ? "loadingChats" : undefined;
  const cachedListAvailable = Boolean(
    (!runtimeConnected && cachedProjectSnapshot?.projects?.length)
    || (!chatStorageReady && (chatSidebar.temporaryChats.length || chatSidebar.projectChatsByPath.size || chatSidebar.testChats.length)),
  );


  const modalOverlayActive = showProjectModal || (showOnboarding && !onboardingMinimized);
  const leftSidebarNode = sidebarsVisible ? (
    <Suspense fallback={<SidebarPlaceholder side="left" />}>
      <SidebarMountTracker side="left" onMounted={markLeftSidebarMounted}>
        <AsyncAppSidebar
          collapsed={false}
          activeView={activeView}
          activeSettingsSection={activeSettingsSection}
          developerOptionsEnabled={developerOptionsEnabled}
          temporaryChatActive={activeView === "chat" && !activeProjectPath && !activeChat}
          activeProjectPath={activeProjectPath}
          activeChatId={activeChatId}
          runtimeConnected={runtimeConnected}
          loadingProjects={loadingProjects}
          projectItems={sidebarProjectItems}
          chatSidebar={runtimeAwareChatSidebar}
          backgroundGoalUnreadByChat={backgroundGoalState?.unreadByChat || {}}
          runtimeReviewUnreadChatIds={runtimeReviewUnreadChatIds}
          emptyProjectState={emptyProjectState}
          collapsedProjects={collapsedProjects}
          temporaryChatsCollapsed={Boolean(collapsedProjects[TEMP_CHATS_COLLAPSE_KEY])}
          pinnedProjectSet={pinnedProjectSet}
          renamingProjectPath={renamingProjectPath}
          projectRenameDraft={projectRenameDraft}
          renamingChatId={renamingChatId}
          renameDraft={renameDraft}
          projectDisplayName={projectDisplayName}
          desktopWindow={desktopWindow}
          onNewTemporaryChat={openTemporaryChat}
          onOpenProjectPicker={() => {
            setProjectModalError("");
            setShowProjectModal(true);
          }}
          onOpenDoctor={() => void openDoctor()}
          onOpenSkills={() => void openSkills()}
          onOpenCheckpoints={() => void openCheckpoints()}
          onOpenSettings={() => openSettingsSection("general")}
          onOpenSettingsSection={openSettingsSection}
          onSelectSettingsSearchResult={(entry) => {
            openSettingsSection(entry.section);
            setSettingsSearchSelection((previous) => ({ entry, requestId: (previous?.requestId || 0) + 1 }));
          }}
          onBackFromSettings={returnFromOnboardingSettings}
          onRefreshProjects={() => void refreshProjectList()}
          onSelectProject={newConversationForProject}
          onReorderProjects={reorderProjects}
          onResetProjectOrder={resetProjectOrder}
          onToggleProjectCollapse={toggleProjectCollapse}
          onProjectMenu={(projectPath, event) => {
            event.preventDefault();
            event.stopPropagation();
            setProjectMenu({ projectPath, x: event.clientX, y: event.clientY });
          }}
          onProjectRenameChange={setProjectRenameDraft}
          onProjectRenameCommit={commitRenameProject}
          onOpenChat={(chat) => { setNavigationOnlyChatId(""); openChat(chat); }}
          onTogglePinChat={togglePinChat}
          onDeleteChat={setDeleteTargetId}
          onChatMenu={(chatId, event) => {
            event.preventDefault();
            setChatMenu({ chatId, x: event.clientX, y: event.clientY });
          }}
          onChatRenameChange={setRenameDraft}
          onChatRenameCommit={commitRenameChat}
        />
      </SidebarMountTracker>
    </Suspense>
  ) : (
    <SidebarPlaceholder side="left" />
  );
  const rightSidebarNode = (
    <Suspense fallback={<SidebarPlaceholder side="right" />}>
      <SidebarMountTracker side="right" onMounted={markRightSidebarMounted}>
        {subAgentSidebarActive ? subAgentWorkspaceSurface : <AsyncRightRuntimeSidebar
          runtimeConnected={runtimeConnected}
          loadingUnityStatus={hasScopedUnityProject ? scopedUnityReadiness.loading : loadingUnityStatus}
          unityRefreshError={hasScopedUnityProject ? scopedUnityReadiness.error : unityRefreshError}
          workspaceProjectLabel={workspaceProjectLabel}
          workspaceProjectType={sidebarProjectType}
          selectedProjectComponent={selectedProjectComponent}
          backendComponent={backendComponent}
          mcpPackageComponent={mcpPackageComponent}
          unityBridgeComponent={unityBridgeComponent}
          unityInstanceComponent={unityInstanceComponent}
          unityToolsComponent={unityToolsComponent}
          externalAgentComponent={externalAgentComponent}
          authorizationStatus={authorizationStatus}
          agentProgress={agentProgress}
          activeTodoIds={activeTodoIds}
          onOpenTodo={openTodoOwner}
          projectWorkspace={projectChatWorkspace}
          subAgentPanel={activeView === "chat" ? subAgentActivityPanel : undefined}
          userAttachmentSources={userAttachmentSources}
          onLocateUserAttachmentSource={locateUserAttachmentSource}
          onOpenUserAttachmentSource={openUserAttachmentSource}
          approvalsLoaded={agentApprovals !== null || externalMcpApprovalItems.length > 0}
          pendingApprovals={pendingApprovalInbox.length}
          hasExternalPendingApprovals={externalMcpApprovalItems.length > 0}
          approvalPanel={pendingApprovalPanelOpen ? (
            <PendingApprovalsStrip
              approvals={pendingApprovalInbox}
              actions={approvalActions}
              loading={loading}
              onApprove={approveShell}
              onReject={rejectShell}
              onModifyApproval={modifyApprovalInComposer}
              onOpenConversation={openPendingApprovalOwner}
              reveal={approvalReveal}
              onClose={() => setPendingApprovalPanelOpen(false)}
            />
          ) : undefined}
          pendingItems={pendingRuntimeItems}
          workspaceSummary={workspaceDiff}
          activeDesktopActions={activeDesktopActions}
          refreshUnityStatus={hasScopedUnityProject ? scopedUnityReadiness.refresh : refreshUnityStatus}
          onTestAgentConnection={() => void runProviderTest("text")}
          providerTestAttempted={Boolean(providerTestMessage.trim())}
          developerOptionsEnabled={developerOptionsEnabled}
          onOpenPendingApprovals={() => {
            const target = pendingApprovalReviewTarget(projectPendingApprovalItems, activityOwners, activeChatId);
            if (!target || !openPendingApprovalOwner(target)) setPendingApprovalPanelOpen((current) => !current);
          }}
          localizeHealthMessage={localizeHealthMessage}
        />}
      </SidebarMountTracker>
    </Suspense>
  );

  return (
    <OpenChatLinkContext.Provider value={openChatLink}>
    <ChatToolEndpoint.Provider value={endpoint}>
    <ChatLinkTitlesContext.Provider value={chatLinkTitles}>
    <main className="relative flex h-screen flex-col overflow-hidden bg-background text-foreground" data-desktop-window={desktopWindow || undefined}>
      <DesktopTitlebar
        theme={theme}
        onToggleTheme={() => setTheme(theme === "dark" ? "light" : "dark")}
        leftSidebarCollapsed={leftSidebarCollapsed}
        onToggleLeftSidebar={toggleLeftSidebar}
        rightSidebarCollapsed={rightSidebarCollapsed}
        rightSidebarAvailable={rightSidebarVisible}
        onToggleRightSidebar={toggleRightSidebar}
      />
      <div className="relative grid min-h-0 flex-1 grid-rows-[minmax(0,1fr)]" style={{ gridTemplateColumns: workspaceGridColumns }}>
        {!leftSidebarCollapsed ? (
          <>
            {leftSidebarNode}
            <LayoutSplitter
              side="left"
              value={effectiveLeftPaneWidth}
              min={0}
              max={MAX_LEFT_PANE_WIDTH}
              title={t("workspace.resizeLeftPane")}
              onPointerDown={(event) => startLayoutResize("left", event)}
            />
          </>
        ) : null}

        <section className="relative flex h-full min-w-0 flex-col overflow-hidden bg-workspace">
          <WorkspaceHeader
            hideWindowHeader={desktopWindow}
            activeProjectLabel={activeProjectPath ? activeProjectName : t("sidebar.tempChat")}
            activeView={activeView}
            activeChatTitle={visibleChat ? visibleChat.title || t("header.currentSession") : activeChatPending ? t("header.currentSession") : ""}
            theme={theme}
            leftSidebarCollapsed={leftSidebarCollapsed}
            onToggleLeftSidebar={toggleLeftSidebar}
            rightSidebarCollapsed={rightSidebarCollapsed}
            rightSidebarAvailable={rightSidebarVisible}
            onToggleRightSidebar={toggleRightSidebar}
            showDoctorStartupPrompt={showDoctorStartupPrompt}
            hasStartupIssue={hasStartupIssue}
            healthErrors={healthErrors}
            healthWarnings={healthWarnings}
            startupIssue={startupIssue}
            developerOptionsEnabled={developerOptionsEnabled}
            loadingDoctor={loadingDoctor}
            loading={loading}
            runtimeStarting={runtimeStartingRef.current}
            runtimeStartupPhase={runtimeStartupPhase}
            cachedListAvailable={cachedListAvailable}
            error={error || chatRunErrors[activeChatId] || ""}
            chatStorageError={chatStorageError?.message || ""}
            chatStorageOwnerTitle={chatStorageError?.ownerTitle}
            chatStorageRetrying={retryingChatStorage}
            chatStorageRetryUnavailable={chatStorageRetryUnavailable}
            chatStorageNeedsDoctor={chatStorageError?.kind === "blocked" || chatStorageError?.kind === "conflict"}
            persistentNotice={<RecoveryAttentionBanner
              recoveries={workspaceRecoveries}
              busyId={recoveryBusyId}
              recheckFailure={recoveryRecheckFailure}
              developerOptionsEnabled={developerOptionsEnabled}
              onRecheckRecovery={(recoveryId) => void recheckRecovery(recoveryId)}
              onPreviewRecovery={previewRecovery}
              onResolveRecovery={(recoveryId) => void resolveRecovery(recoveryId)}
              onOpenCheckpoints={() => void openCheckpoints()}
            />}
            onToggleTheme={() => setTheme(theme === "dark" ? "light" : "dark")}
            onOpenDoctor={() => void openDoctor()}
            onRetryStartupOrHealth={() => void retryStartupOrHealth()}
            onDismissDoctorPrompt={dismissDoctorPrompt}
            onDismissError={() => error ? setError("") : setChatRunError("", activeChatId)}
            onRetryChatStorage={() => { void retryChatStorage().catch(() => undefined); }}
          />

          {transientFailure ? (
            <TransientFailureToast
              title={transientFailure.tone === "error" ? t(`notifications.${transientFailure.kind}Failed`) : undefined}
              tone={transientFailure.tone}
              message={transientFailure.message}
              dismissLabel={t("notifications.dismiss")}
              onDismiss={dismissTransientFailure}
            />
          ) : null}

          {bootstrap?.health.dataRootNeedsReview && (activeView !== "settings" || activeSettingsSection !== "storage") ? (
            <div role="status" className="flex flex-wrap items-center gap-2 border-b border-warning px-4 py-2 text-sm text-warning">
              <span>{t("settings.dataRootSplitTitle")}</span>
              <button type="button" className="font-medium underline" onClick={() => openSettingsSection("storage")}>
                {t("settings.dataRootManage")}
              </button>
            </div>
          ) : null}

          {activeView === "doctor" ? (
            <Suspense fallback={<WorkspacePanelLoadingFallback />}>
              <DoctorWorkspace
                key={doctorScope}
                report={doctorReport}
                loading={loadingDoctor}
                message={doctorMessage}
                messageTone={doctorMessageTone}
                fixingCheckId={fixingCheckId}
                lastFixResult={lastFixResult}
                chatRecoveries={chatRecoveries}
                chatPersistenceBlocked={chatPersistenceBlocked}
                resolvingChatStorageConflict={resolvingChatStorageConflict}
                exportingSupportBundle={exportingSupportBundle}
                developerOptionsEnabled={developerOptionsEnabled}
                onRefresh={() => void refreshDoctorAndChatRecovery()}
                onFix={(checkId, mode) => {
                  if (doctorReport) void fixCheck(checkId, mode);
                }}
                onResolveChatConflict={() => {
                  void resolveChatStorageConflict().catch((cause) => {
                    reportChatSaveError(cause);
                  });
                }}
                onOpenSettings={() => openSettingsSection("general")}
                onExportSupportBundle={() => void createSupportBundle()}
                onCopy={() => {
                  if (!doctorReport) {
                    return;
                  }
                  void navigator.clipboard
                    .writeText(JSON.stringify(doctorReport, null, 2))
                    .then(() => {
                      setDoctorMessage(t("doctor.copiedSummary"));
                      setDoctorMessageTone("ok");
                    })
                    .catch((cause) => setError(actionErrorMessage("appActionError.copyDoctor", cause)));
                }}
                formatPayload={formatPayload}
              />
            </Suspense>
          ) : activeView === "skills" ? (
            <Suspense fallback={<WorkspacePanelLoadingFallback />}>
              <SkillsWorkspace
                endpoint={endpoint}
                skills={skills}
                skillCount={skillCount}
                skillCheck={skillCheck}
                selectedSkillName={selectedSkillName}
                draft={skillDraft}
                saving={savingSkill}
                onSelect={selectSkill}
                onNew={newSkill}
                onCheck={runSkillCheck}
                onDraftChange={setSkillDraft}
                onSave={saveSkill}
                onDelete={removeSelectedSkill}
                packages={skillPackages}
                packageStore={skillPackageStore}
                packagesLoading={loadingSkillPackages}
                packageMessage={skillPackageMessage}
                packageError={skillPackageError}
                packageGovernance={skillPackageGovernance}
                packageAudit={skillPackageAudit}
                pathToSkillDraftSeed={pathToSkillDraftSeed}
                onRefreshPackages={() => void loadSkillPackages()}
                onPreflightPackage={preflightVskPackage}
                onImportPackage={importVskPackage}
                onExportPackage={exportVskPackage}
                onSetPackageEnabled={setVskPackageEnabled}
                onUninstallPackage={uninstallVskPackage}
                onSetSafeMode={setVskPackageSafeMode}
                onTrustSigner={trustVskPackageSigner}
                onRevokeSigner={revokeVskPackageSigner}
                onBlockPackage={blockVskPackage}
                onPreviewPathToSkill={previewCapturedPath}
                onWritePathToSkill={writeCapturedPath}
                selectedUnityProjectPath={workspaceUnityProjectPath}
                onRefreshApprovals={() => void refreshSilently()}
              />
            </Suspense>
          ) : activeView === "checkpoints" ? (
            <Suspense fallback={<WorkspacePanelLoadingFallback />}>
              <CheckpointWorkspace
                key={workspaceProjectPath}
                checkpoints={checkpoints}
                interruptedRecoveries={interruptedRecoveries}
                adjustmentCheckpoints={adjustmentCheckpoints}
                selectedProjectPath={workspaceProjectPath}
                canCreateAdjustment={hasScopedUnityProject}
                preview={checkpointPreview}
                recoveryPreview={recoveryPreview}
                adjustmentPreview={adjustmentPreview}
                loading={loadingCheckpoints}
                restoringId={restoringCheckpointId}
                recoveryBusyId={recoveryBusyId}
                adjustmentBusyId={adjustmentBusyId}
                message={checkpointMessage}
                recoveryMessage={recoveryMessage}
                adjustmentMessage={adjustmentMessage}
                developerOptionsEnabled={developerOptionsEnabled}
                onRefresh={() => void loadCheckpoints()}
                onManageStorage={() => openSettingsSection("storage")}
                onPreview={previewCheckpoint}
                onRestore={restoreCheckpoint}
                onPreviewRecovery={previewRecovery}
                onCloseRecoveryPreview={closeRecoveryPreview}
                onRestoreRecovery={restoreRecovery}
                onExportRecoveryBundle={exportRecoveryBundle}
                onResolveRecovery={resolveRecovery}
                onCreateAdjustment={createAdjustment}
                onPreviewAdjustment={previewAdjustment}
                onSelectAdjustment={selectAdjustment}
                onApplyAdjustment={applyAdjustment}
                onOverwriteAdjustment={overwriteAdjustment}
                onRenameAdjustment={renameAdjustment}
                onDeleteAdjustment={removeAdjustment}
              />
            </Suspense>
          ) : activeView === "settings" ? (
            <Suspense fallback={<WorkspacePanelLoadingFallback />}>
              <SettingsWorkspace
              activeSection={activeSettingsSection}
              searchSelection={settingsSearchSelection}
              initialModelSettingsPanel={initialModelSettingsPanel}
              endpoint={endpoint}
              developerOptionsEnabled={developerOptionsEnabled}
              developerOptionsEverEnabled={developerOptionsEverEnabled}
              computerUseEnabled={computerUseEnabled}
              computerUseEverEnabled={computerUseEverEnabled}
              computerUseApps={bootstrap?.advancedSettings?.computerUseApps ?? []}
              onRemoveDesktopApp={(app) => void saveAdvancedSettings({ removeDesktopApp: app })}
              backgroundGoalNotificationsEnabled={backgroundGoalNotificationsEnabled}
              savingAdvancedSettings={savingAdvancedSettings}
              permission={permission ?? null}
              loading={loading}
              runtimeConnected={runtimeConnected}
              currentLanguage={i18n.language}
              inputPredictionEnabled={inputPredictionEnabled}
              inputPredictionProvider={providerSnapshot.provider}
              inputPredictionModel={inputPredictionModel}
              effectiveInputPredictionModel={effectivePredictionModel}
              inputPredictionApiType={apiConfig?.api_type ?? apiConfig?.apiType ?? "auto"}
              inputPredictionReasoningEffort={predictionReasoningEffort}
              onInputPredictionReasoningChange={(effort) => {
                const next = { ...inputPredictionReasoning };
                if (effort) next[predictionReasoningKey] = effort;
                else delete next[predictionReasoningKey];
                setInputPredictionReasoning(next);
                persistInputPredictionReasoning(next);
              }}
              inputPredictionModelOptions={modelOptionsScope
                && normalizeProviderForContext(modelOptionsScope.provider) === predictionProvider
                && modelOptionsScope.baseUrl.trim() === savedBaseUrl.trim() ? modelOptions : []}
              onSaveInputPredictionModel={(model) => {
                const next = { ...inputPredictionModels };
                if (model) next[predictionProvider] = model;
                else delete next[predictionProvider];
                setInputPredictionModels(next);
                persistInputPredictionModels(next);
              }}
              onInputPredictionChange={(enabled) => {
                if (!enabled) releasePredictionEndpoint(endpoint);
                setInputPredictionEnabled(enabled);
                persistInputPredictionEnabled(enabled);
              }}
              runningEnterAction={runningEnterAction}
              onRunningEnterActionChange={(action) => {
                setRunningEnterAction(action);
                persistRunningEnterAction(action);
              }}
              themeCustomization={themeCustomization}
              themeBackgroundError={themeBackgroundError}
              apiProvider={apiProvider}
              apiKey={apiKey}
              apiBaseUrl={apiBaseUrl}
              apiModel={apiModel}
              apiType={apiType}
              savedResolvedApiType={apiConfig?.provider === apiProvider ? apiConfig?.resolvedApiType : undefined}
              contextWindowRefreshKey={JSON.stringify([
                apiConfig?.contextWindowSource, apiConfig?.effectiveContextWindow, apiConfig?.contextWindow,
                contextUsage?.limitKnown ? contextUsage.limit : undefined,
              ])}
              selectedModelCapabilities={selectedModelCapabilities}
              selectedModelCapabilitySource={selectedModelCapabilitySource}
              apiThinkingLevel={apiThinkingLevel}
              reasoningVariants={reasoningVariants}
              apiKeySaved={apiKeySaved}
              apiConnectionSaved={Boolean(apiConfig?.configured && apiConfig.provider === apiProvider || apiConfig?.savedProviderBaseUrls?.[apiProvider] !== undefined)}
              savingApiConfig={savingApiConfig}
              providerConfigurationLocked={chatRunSending || Boolean(apiConfig?.runtimeLocked)}
              modelOptions={modelOptions}
              loadingModels={loadingModels}
              modelsError={modelsError}
              testingProvider={testingProvider}
              providerTestMessage={providerTestMessage}
              providerTestPassed={providerTestPassed}
              visionConfig={visionConfig}
              visionProvider={visionProvider}
              visionApiKey={visionApiKey}
              visionBaseUrl={visionBaseUrl}
              visionModel={visionModel}
              visionEnabled={visionEnabled}
              savingVisionConfig={savingVisionConfig}
              diagnosticsStatus={diagnosticsStatus}
              diagnosticsMessage={diagnosticsMessage}
              loadingDiagnostics={loadingDiagnostics}
              exportingSupportBundle={exportingSupportBundle}
              connectorStatus={connectorStatus}
              loadingConnectors={loadingConnectors}
              connectorMessage={connectorMessage}
              selectedProjectPath={activeProjectPath}
              memoryReviewRefreshSignal={memoryReviewRefreshSignal}
              isDesktop={isTauriRuntime()}
              checkpointArchiveLimitInput={checkpointArchiveLimitInput}
              agentNotes={agentNotes}
              agentNotesLoaded={agentNotesLoaded}
              agentNotesPath={agentNotesPath}
              notesMessage={notesMessage}
              savingNotes={savingNotes}
              compactDebugEntries={compactDebugEntries}
              onSectionChange={setActiveSettingsSection}
              onDeveloperOptionsChange={(enabled, developerChallengeId) =>
                saveAdvancedSettings({
                  developerOptionsEnabled: enabled,
                  computerUseEnabled: enabled ? computerUseEnabled : false,
                  developerChallengeId,
                })
              }
              onComputerUseChange={(enabled) => void saveAdvancedSettings({ computerUseEnabled: enabled })}
              onBackgroundGoalNotificationsChange={(enabled) =>
                void saveAdvancedSettings({ backgroundGoalNotificationsEnabled: enabled })
              }
              onSwitchMode={(mode) => void switchMode(mode)}
              onRestartOnboarding={restartOnboarding}
              onLocaleChange={(code) => void setLocale(code)}
              onThemeCustomizationChange={updateThemeCustomization}
              onResetThemeCustomization={resetThemeCustomization}
              onLoadModels={() => void loadModels()}
              onProviderTest={(capability) => void runProviderTest(capability)}
              onProviderConfigChanged={() => refresh(endpoint)}
              onProviderChange={handleProviderChange}
              onApiKeyChange={setApiKey}
              onApiBaseUrlChange={setApiBaseUrl}
              onApiModelChange={setApiModel}
              onProtocolAutoNegotiationChange={handleProtocolAutoNegotiationChange}
              onApiTypeChange={setApiType}
              onApiThinkingLevelChange={setApiThinkingLevel}
              onSaveApiProvider={saveApiProvider}
              onVisionProviderChange={handleVisionProviderChange}
              onVisionApiKeyChange={setVisionApiKey}
              onVisionBaseUrlChange={setVisionBaseUrl}
              onVisionModelChange={setVisionModel}
              onVisionEnabledChange={setVisionEnabled}
              onSaveVisionProfile={saveVisionProfile}
              onClearVisionProfile={() => void clearVisionProfile()}
              onSetLogLevel={(level) => void setLogLevel(level)}
              onOpenLogsFolder={() => void openLogsFolder()}
              onCreateSupportBundle={() => void createSupportBundle()}
              onCheckpointArchiveLimitInputChange={setCheckpointArchiveLimitInput}
              onSaveCheckpointArchiveLimit={() => void saveCheckpointArchiveLimit()}
              onOpenCheckpointArchiveFolder={(targetPath) => void openCheckpointArchiveFolder(targetPath)}
              onPickCheckpointArchiveDirectory={pickCheckpointArchiveDirectory}
              onDeleteCheckpointArchives={(ids) => void deleteCheckpointArchives(ids)}
              onRelocateCheckpointArchives={(directory) => void relocateCheckpointArchives(directory)}
              onLoadConnectors={() => void loadConnectors()}
              onUpdateGatewaySettings={(settings) => void updateGatewaySettings(settings)}
              onRunConnectorAction={(client, action) => void runConnectorAction(client, action)}
              onCopyConnectorText={copyConnectorText}
              onAgentNotesChange={updateAgentNotes}
              onSaveNotes={saveNotes}
            />
            </Suspense>
          ) : (
            <ChatWorkspace
              projectPromptTitle={projectPromptTitle}
              subAgentTasks={activeSubAgentTasks}
              onOpenSubAgent={(taskId) => void inspectSubAgentTask(taskId)}
              conversationPending={activeChatPending}
              conversationPendingMessage={t("common.loading")}
              historyTimelinePageFor={historyTimelinePageFor}
              chatNavigationTurns={chatNavigationTurns} onLoadNavigationTurn={loadChatNavigationTurn} onPreviewNavigationTurn={previewChatNavigationTurn}
              composerDraftStore={composerDraft.store}
              composerDraftScope={composerDraft.scope}
              setInput={setInput}
              prediction={{ options: predictionOptions }}
              sending={sending}
              stopRequested={Boolean(selectedForeground?.stopRequested) || activeChat?.items.some((item) => item.type === "streaming" && item.stopRequested)}
              queueAllowed={(Boolean(selectedForegroundTurn) || pendingParentWorkSessionIds.has(activeChat?.sessionId || ""))
                && !selectedForeground?.stopRequested}
              runningEnterAction={runningEnterAction}
              permission={permission}
              onSubmit={submitMessage}
              onQueue={() => void submitMessage(undefined, "queue")}
              onSteerNow={() => void submitMessage(undefined, "steer")}
              onStop={() => stopInteractiveActivity()}
              onResumeQueue={() => void resumeQueuedTurns(true, activeChatId)}
              onCancelQueue={() => void cancelQueuedTurns(activeChatId)}
              onEditQueuedTurn={editPendingConversationTurn}
              onRemoveQueuedTurn={(turnId) => removeQueuedTurn(turnId, activeChatId)}
              onSteerQueuedTurn={async (turnId) => {
                const turn = visibleQueued.find((entry) => entry.id === turnId);
                if (turn && validateMessageAttachmentCounts(turn.attachments)) return await steerQueuedTurn(turnId, activeChatId);
              }}
              onSwitchMode={switchMode}
              onOpenChatById={openChatById}
              forkedFromChatId={displayChat?.forkedFromChatId}
              forkSourceTitle={displayChat?.forkSourceTitle}
              forkPointMessageId={displayChat?.forkPointMessageId}
              forkCheckpointId={displayChat?.forkCheckpointId}
              deepLinkAnchor={displayChat?.id === deepLinkAnchor?.chatId ? deepLinkAnchor : undefined}
              onDeepLinkAnchorMissing={notifyDeepLinkAnchorMissing}
              onRevealDeepLinkItem={conversationScroll.revealItem}
              onForkItem={activeChatId && !previewChat ? (itemId) => void forkConversation(activeChatId, itemId) : undefined}
              commands={slashCommands}
              agentMode={resolveAgentMode(displayChat?.agentMode, displayChat?.planMode)}
              subAgentRoute={displayChat?.subAgentRoute}
              subAgentRouteEndpoint={endpoint}
              mainProvider={providerSnapshot.provider}
              savedProviderBaseUrls={apiConfig?.savedProviderBaseUrls}
              planMode={resolveAgentMode(displayChat?.agentMode, displayChat?.planMode) === "plan"}
              onRemoveUnityCapture={removeUnityCapture}
              onAgentModeChange={(agentMode) => {
                const patch = { agentMode, planMode: agentMode === "plan" };
                if (!activeChatId) {
                  updateChat(ensureActiveChat(), (chat) => ({ ...chat, ...patch }));
                  return;
                }
                void loadCompleteChat(activeChatId).then((chat) => {
                  if (chat) updateChat(chat.id, (current) => ({ ...current, ...patch }));
                }).catch(reportChatSaveError);
              }}
              onSubAgentRouteChange={(subAgentRoute) => {
                const normalized = normalizeSubAgentRoute(subAgentRoute);
                if (!activeChatId) {
                  updateChat(ensureActiveChat(), (chat) => ({ ...chat, subAgentRoute: normalized }));
                  return;
                }
                void loadCompleteChat(activeChatId).then((chat) => {
                  if (chat) updateChat(chat.id, (current) => ({ ...current, subAgentRoute: normalized }));
                }).catch(reportChatSaveError);
              }}
              onPlanModeChange={(planMode) => {
                const patch = { agentMode: (planMode ? "plan" : "execute") as ChatThread["agentMode"], planMode };
                if (!activeChatId) {
                  updateChat(ensureActiveChat(), (chat) => ({ ...chat, ...patch }));
                  return;
                }
                void loadCompleteChat(activeChatId).then((chat) => {
                  if (chat) updateChat(chat.id, (current) => ({ ...current, ...patch }));
                }).catch(reportChatSaveError);
              }}
              actions={composerActions}
              onAction={runExplicitWorkspaceAction}
              disabledReason={activeChatPending || attachmentsLoading ? t("common.loading") : pendingReplyQuestionId ? "" : chatDisabledReason}
              onAttachFiles={(files) => void addComposerFiles(files)}
              onRemoveAttachment={removeAttachment}
              developerOptionsEnabled={developerOptionsEnabled}
              contextUsage={contextUsage}
              compaction={activeChat?.compaction}
              onCancelCompaction={activeChatId ? () => cancelCompaction(activeChatId) : undefined}
              onRetryCompaction={activeChatId ? () => void compactChat() : undefined}
              onNewConversationWithHandoff={displayChat ? openNewConversationWithHandoff : undefined}
              handoffSourceChatId={(draftHandoffSource?.draftChatId ?? "") === activeChatId
                && (!activeChat || isUnstartedChat(activeChat)) && draftHandoffSource?.projectPath === activeProjectPath
                ? draftHandoffSource.chatId : undefined}
              selectedContextLimit={selectedContextWindow.known ? selectedContextWindow.limit : undefined}
              providerLabel={providerSnapshot.providerLabel}
              model={providerSnapshot.model}
              providerReasoningEndpoint={providerSnapshot.provider === "chatgpt" ? endpoint : undefined}
              providerReasoningCredentialFingerprint={apiConfig?.credentialFingerprint}
              providerReasoningLevel={apiConfig?.thinking_level || ""}
              onProviderReasoningActivated={() => refresh(endpoint)}
              onOpenModelSettings={() => openSettingsSection("models", providerSnapshot.provider === "chatgpt" ? "subscription" : "api")}
              activeGoal={activeAgentGoal}
              onGoalChanged={upsertAgentGoal}
              goalEndpoint={endpoint}
              resourceImageEndpoint={endpoint}
              resourceChatId={activeChatId || undefined}
              runtimeSessionId={sessionId || undefined}
              resourceProjectPath={workspaceProjectPath || undefined}
              projects={projectItems.map((project) => ({
                key: projectKey(project),
                name: project.name || shortPath(project.path || ""),
              }))}
              onBindProject={bindProject}
              conversation={previewChat?.items ?? conversation}
              readOnlyHistory={Boolean(previewChat)}
              attachmentPayloads={displayChat?.attachmentPayloads}
              queued={visibleQueued}
              agentQuestions={scopedAgentQuestions}
              dismissedQuestionIds={dismissedQuestionIds}
              backgroundGoalDeliveries={
                activeChatId
                  ? (backgroundGoalState?.recent || []).filter((delivery) => delivery.chatId === activeChatId)
                  : []
              }
              backgroundGoalProviderWarnings={backgroundGoalState?.providerWarnings || []}
              onBackgroundGoalCatchUpRendered={onBackgroundGoalCatchUpRendered}
              onBackgroundGoalProviderWarningsRendered={onBackgroundGoalProviderWarningsRendered}
              onBackgroundGoalCatchUpDismiss={dismissBackgroundGoalCatchUp}
              onAnswerQuestion={answerRuntimeQuestion}
              onDismissQuestion={(questionId) => {
                setDismissedQuestionIds((current) => new Set(current).add(questionId));
                setReviewQuestionReveal((current) => current?.questionId === questionId ? null : current);
              }}
              onReopenQuestion={openQuestionFromChat}
              reviewQuestionReveal={reviewQuestionReveal?.chatId === displayChat?.id ? reviewQuestionReveal : null}
              onReplyInChat={replyToAgentQuestionInComposer}
              focusInput={Boolean(pendingReplyQuestionId)}
              pendingReplyQuestionId={pendingReplyQuestionId}
              onCancelReply={() => setPendingQuestionReply(null)}
              onQuestionSpeechDismissed={(questionId) => {
                setPendingQuestionReply((current) => current?.chatId === activeChatId && current.questionId === questionId ? null : current);
              }}
              onStopQuestionContinuation={stopRuntimeQuestionContinuation}
              conversationEndRef={conversationEndRef}
              conversationViewportRef={conversationViewportRef}
              onConversationMouseUp={handleConversationMouseUp}
              onConversationScroll={(scrollElement, edge) => {
                conversationScroll.onScroll(scrollElement, edge);
                if (selectionMenu) {
                  clearSelectionMenu();
                }
              }}
              showScrollToBottom={!conversationScroll.pinned}
              onScrollToBottom={conversationScroll.scrollToBottom}
              pendingApprovalForResponse={pendingApprovalForResponse}
              scopedPendingApprovals={pendingApprovalItems}
              approvalReveal={approvalReveal?.chatId === displayChat?.id ? approvalReveal : null}
              approvalActions={approvalActions}
              editingItemId={editingMessage?.chatId === activeChatId ? editingMessage.itemId : ""}
              editingText={editingMessage?.draftText || ""}
              editSaveDisabledReason={editingMessage && (savingMessageEdit || sending || compacting || visibleQueued.length > 0 || hasUnresolvedRuntimeState(editingMessage.chatId, getChatById(editingMessage.chatId)?.sessionId || "")) ? t("chat.cannotActionWhileRunning") : ""}
              editingAttachments={editingMessage?.draftAttachments || []}
              onEditItemChangeText={updateEditingMessageText}
              onEditItemRemoveAttachment={removeEditingMessageAttachment}
              latestRetryableItemId={latestRetryableItemId}
              latestEditableUserItemId={latestEditableUserItemId}
              onCopyItem={copyConversationItem}
              onRetryItem={retryConversationItem}
              onEditItem={editConversationMessage}
              onEditItemSave={saveMessageEdit}
              onEditItemCancel={cancelMessageEdit}
              onApprove={approveShell}
              onReject={rejectShell}
              onModifyApproval={modifyApprovalInComposer}
              onOpenDoctor={() => void openDoctor()}
              runtimeRuns={runtimeRuns}
              onSaveOperationAsSkill={(summary) => void openSkillsWithCapturedPath(summary)}
              onAcceptHandoff={acceptSessionHandoff}
              onDismissHandoff={dismissSessionHandoff}
              onPauseHandoff={pauseSessionHandoff}
              onResumeHandoff={resumeSessionHandoff}
              onReplyHandoff={replySessionHandoff}
              handoffBusyId={sessionHandoff.busyId}
              sessionHandoffEndpoint={endpoint}
              sessionHandoffSourceChatId={activeChatId}
              sessionHandoffTargetChats={handoffTargetChats}
              sessionHandoffTargetProjects={projectItems.flatMap((project) => project.path
                ? [{ path: project.path, title: project.name || shortPath(project.path) }] : [])}
              handoffSendOpen={handoffSendOpen}
              onHandoffSendOpenChange={setHandoffSendOpen}
              beforeHandoffSend={() => persistChatsNow(activeChatId)}
              onHandoffCreated={(chatId) => {
                setHandoffSendOpen(false);
                void openCreatedConversation(chatId);
              }}
            />
          )}
        </section>
        {rightSidebarVisible && !rightSidebarCollapsed ? (
          <>
            <LayoutSplitter
              side="right"
              value={effectiveRightPaneWidth}
              min={0}
              max={rightPaneMaximum}
              title={t("workspace.resizeRightPane")}
              onPointerDown={(event) => startLayoutResize("right", event)}
            />
            {rightSidebarNode}
          </>
        ) : null}
        <SidebarHoverDrawer
          side="left"
          collapsed={leftSidebarCollapsed}
          enabled={sidebarsVisible && !modalOverlayActive}
          width={layoutPaneWidths.left}
          keepOpen={Boolean(projectMenu || chatMenu)}
          dismissKey={`${activeView}:${activeChatId}:${activeProjectPath}:${activeSettingsSection}`}
        >
          {leftSidebarNode}
        </SidebarHoverDrawer>
        <SidebarHoverDrawer
          side="right"
          collapsed={rightSidebarCollapsed}
          enabled={rightSidebarVisible && !modalOverlayActive}
          width={subAgentSidebarActive ? subAgentPaneWidth : layoutPaneWidths.right}
          dismissKey={`${activeChatId}:${subAgentSidebarActive}`}
        >
          {rightSidebarNode}
        </SidebarHoverDrawer>
      </div>

      <ComputerUseActivitySurface
        actions={activeDesktopActions}
        recentActions={desktopActions}
        cancellingActionIds={cancellingDesktopActionIds}
        theme={theme}
        onCancel={stopInteractiveActivity}
        onChooseApp={(actionId, app, choice) => void saveAdvancedSettings({ desktopAppChoice: { actionId, app, choice } })}
      />

      <Suspense fallback={null}>
        {showOnboarding && showOnboardingLanguageGate ? (
          <OnboardingLanguageGate
            open
            currentLanguage={i18n.language}
            onContinue={(locale) => void completeOnboardingLanguageGate(locale)}
            onSkip={finishOnboarding}
          />
        ) : null}

        {showOnboarding && !showOnboardingLanguageGate && !onboardingMinimized ? (
          <OnboardingOverlay
            open
            stepIndex={onboardingStep}
            runtimeConnected={runtimeConnected}
            selectedProjectReady={onboardingSelectedProjectReady}
            projectType={activeProjectType}
            unityToolsReady={onboardingUnityToolsReady}
            unityToolsCount={vrcForgeToolsCount}
            providerVerified={providerReadyForOnboarding}
            providerConfigured={providerConfigured}
            externalAgentReady={externalAgentVerified}
            externalGatewayEnabled={runtimeConnected && externalAgentGatewayEnabled}
            loadingRuntime={loading}
            currentLanguage={i18n.language}
            onRetryRuntime={() => void startRuntime({ retry: true })}
            onOpenSettings={() => {
              setOnboardingMinimized(true);
              setProviderSetupGuide(true);
              setExternalSetupGuide(false);
              openSettingsSection("models");
            }}
            onOpenExternalSettings={() => {
              setOnboardingMinimized(true);
              setExternalSetupGuide(true);
              setProviderSetupGuide(false);
              openSettingsSection("connectors");
            }}
            onOpenProjectPicker={() => {
              setOnboardingMinimized(true);
              setProjectModalError("");
              setShowProjectModal(true);
            }}
            onFinish={finishOnboarding}
            onPreviousStep={() => setOnboardingStep((value) => Math.max(0, value - 1))}
            onNextStep={() => setOnboardingStep((value) => value + 1)}
            onLocaleChange={(locale) => void setLocale(locale)}
          />
        ) : null}

        {showOnboarding && onboardingMinimized && externalSetupGuide && activeView === "settings" && activeSettingsSection === "connectors" ? (
          <ExternalSetupTour
            open
            gatewayEnabled={Boolean(connectorStatus?.gateway?.enabled)}
            onReturn={returnFromOnboardingSettings}
          />
        ) : null}

        {showOnboarding && onboardingMinimized && providerSetupGuide && activeView === "settings" && activeSettingsSection === "models" ? (
          <ProviderSetupTour
            open
            onReturn={returnFromOnboardingSettings}
          />
        ) : null}

        {showProjectModal ? (
          <ProjectPickerModal
            open
            projects={projectItems}
            hiddenProjects={hiddenProjects}
            customPathSet={customPathSet}
            saving={savingProjectPrefs}
            newProjectPath={newProjectPath}
            projectType={newProjectType}
            creation={isTauriRuntime() ? {
              options: creationOptions,
              loadOptions: () => void loadCreationOptions(),
              create: createProjectFromTemplate,
              select: (path) => selectProjectByPath(path),
            } : undefined}
            error={projectModalError}
            onClose={() => {
              setShowProjectModal(false);
              setProjectModalError("");
              if (showOnboarding) setOnboardingMinimized(false);
            }}
            onSelectProject={(key) => {
              selectProjectByPath(key);
              setShowProjectModal(false);
              setProjectModalError("");
              if (showOnboarding) setOnboardingMinimized(false);
            }}
            onRemoveCustomProject={removeCustomProject}
            onRestoreProject={unhideProject}
            onNewProjectPathChange={setNewProjectPath}
            onBrowseProjectFolder={isTauriRuntime() ? () => void browseProjectFolder() : undefined}
            pickingProjectFolder={pickingProjectFolder}
            onProjectTypeChange={setNewProjectType}
            onClearError={() => setProjectModalError("")}
            onAddProjectPath={() => void addProjectPath()}
            onRefreshProjects={() => void refreshManagedProjectList()}
            loadingProjects={loadingProjects || projectScanState.scanning}
            discoveryPending={projectScanState.notChecked}
            projectListError={projectListError || projectScanState.error || (projectScanState.sourceErrors.length ? t("project.sourceScanFailed", { sources: projectScanState.sourceErrors.join(", ") }) : "")}
            editingProjectPath={editingProjectPath}
            editProjectPathDraft={editProjectPathDraft}
            onEditProjectPathChange={setEditProjectPathDraft}
            onStartEditProject={startEditProject}
            onCancelEditProject={cancelEditProject}
            onSaveEditProject={() => void saveEditProject()}
          />
        ) : null}
      </Suspense>

      <SidebarMenus
        projectMenu={projectMenu}
        chatMenu={chatMenu}
        selectionMenu={activeView === "chat" && !selectedSubAgentPanelOpen && !showProjectModal ? selectionMenu : null}
        deleteTargetId={deleteTargetId}
        chats={sidebarChats}
        customPathSet={customPathSet}
        collapsedProjects={collapsedProjects}
        pinnedProjectSet={pinnedProjectSet}
        selectionMenuRef={selectionMenuRef}
        onCloseProjectMenu={() => setProjectMenu(null)}
        onTogglePinProject={togglePinProject}
        onOpenProjectFolder={(projectPath) => void openProjectFolder(projectPath)}
        onNewConversation={newConversationForProject}
        onStartRenameProject={startRenameProject}
        onToggleProjectCollapse={toggleProjectCollapse}
        onArchiveProjectChats={archiveProjectChats}
        onHideProject={hideProject}
        onRemoveCustomProject={removeCustomProject}
        getProjectDeleteDialogMode={(path) => isTauriRuntime() ? projectDeleteDialogMode(sidebarProjectItems.find(
          (project) => normalizeProjectPathKey(project.path) === normalizeProjectPathKey(path),
        )) : undefined}
        onRecycleProject={async (path, confirmation, unregisterOnly) => {
          const { cleanupWarning } = await recycleProjectWithChats(
            path, () => recycleProject(path, confirmation, unregisterOnly), unregisterOnly,
          );
          if (cleanupWarning) setError(cleanupWarning);
          void refreshManagedProjectList();
        }}
        onAskInNewSession={askInNewSession}
        onAddSelectionToComposer={addSelectionToComposer}
        onCloseChatMenu={() => setChatMenu(null)}
        onTogglePinChat={togglePinChat}
        onToggleTestChat={toggleTestChat}
        onStartRenameChat={startRenameChat}
        onCopyChatLink={async (chatId) => {
          if (await copyChatText(chatDeepLink(chatId))) {
            showTransientNotice("success", "copy", t("chat.copiedChatLink"));
          }
        }}
        onForkLatest={(chatId) => void forkConversation(chatId)}
        onDeleteChat={setDeleteTargetId}
        onCancelDeleteChat={() => setDeleteTargetId("")}
        onConfirmDeleteChat={(chatId) => {
          clearInputPredictionCache(chatId);
          return deleteChatPermanently(chatId);
        }}
      />

      <TextEditContextMenu onQuoteSelection={addSelectionToComposer} />

      <Suspense fallback={null}>
        {appUpdatePrompt ? (
          <AppUpdatePopup
            prompt={appUpdatePrompt}
            automaticCheckEnabled={automaticUpdateCheckEnabled}
            onAutomaticCheckEnabledChange={(enabled) => {
              setAutomaticUpdateCheckEnabled(enabled);
              persistAutomaticUpdateCheckEnabled(enabled);
            }}
            onDismiss={() => setAppUpdatePrompt(null)}
          />
        ) : null}

        <VskOpenDialog ready={runtimeConnected} onPreflight={preflightVskPackage} onImport={importVskPackage} onManage={() => void openSkills()} />

        {desktopScreenshotUrl && <ChatImagePreview
          src={desktopScreenshotUrl}
          alt={t("composerAction.screenshot")}
          onClose={() => setDesktopScreenshotUrl("")}
        />}
      </Suspense>

      <AppTooltipLayer />
    </main>
    </ChatLinkTitlesContext.Provider>
    </ChatToolEndpoint.Provider>
    </OpenChatLinkContext.Provider>
  );
}
