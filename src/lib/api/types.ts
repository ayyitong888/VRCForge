export type ExecutionMode = "approval" | "auto" | "roslyn_full_auto";

/** Complete, redacted source retained by context compaction for later model turns. */
export type CompactionRecoveryEntry = {
  schema?: string;
  authority?: string;
  sourceEntries: Array<{ role: string; text: string }>;
  sourceDigest: string;
  summary?: string;
  summaryDigest?: string;
  summarySource?: string;
};

export type PermissionState = {
  executionMode: ExecutionMode;
  perActionApproval: boolean;
  autoApprove?: boolean;
  autoApproveDangerousRequiresApproval?: boolean;
  roslynFullAuto: boolean;
  fullPermission?: boolean;
  permissionLabel?: string;
  roslynRiskAcknowledged: boolean;
  roslynFullAutoEverEnabled?: boolean;
  allowRoslynAdvanced: boolean;
  roslynEnvEnabled: boolean;
};

export type AdvancedSettingsState = {
  developerOptionsEnabled: boolean;
  developerOptionsEverEnabled: boolean;
  computerUseApps?: string[];
  backgroundGoalNotificationsEnabled: boolean;
  roslynFullAutoEverEnabled: boolean;
};

export type DeveloperOptionsChallenge = {
  ok?: boolean;
  schema: string;
  challengeId: string;
  waitMs: number;
};

export type AgentNotes = {
  ok: boolean;
  path: string;
  exists: boolean;
  content: string;
};

export type AgentTool = {
  name: string;
  description: string;
  category: string;
  write: boolean;
  advanced: boolean;
  available: boolean;
};

export type AgentSkill = {
  schema?: string;
  name: string;
  title: string;
  description?: string;
  category?: string;
  source: "builtin" | "user" | string;
  enabled: boolean;
  available: boolean;
  permissionMode: string;
  riskLevel?: string;
  whenToUse?: string;
  inputs?: string[];
  outputs?: string[];
  sideEffects?: string;
  backupRestore?: string;
  tools?: string[];
  allowedTools?: string[];
  disallowedTools?: string[];
  entrypointTool?: string;
  userInvocable?: boolean;
  disableModelInvocation?: boolean;
  argumentHint?: string;
  requiresEnv?: string[];
  requiresBinaries?: string[];
  supportedOs?: string[];
  supportFiles?: string[];
  testCommand?: string;
  instructions?: string;
  advanced?: boolean;
  write?: boolean;
  tags?: string[];
  storagePath?: string;
  skillType?: string;
  validation?: { status?: "ok" | "warning" | "error" | string; reasons?: string[] };
  availabilityReasons?: string[];
};

export type AgentSkillRegistry = {
  ok: boolean;
  schema: string;
  skills: AgentSkill[];
  count: number;
  availableCount: number;
  builtinCount: number;
  userCount: number;
  warningCount?: number;
  errorCount?: number;
};

export type AgentSkillCheck = {
  ok: boolean;
  schema: string;
  count: number;
  errorCount: number;
  warningCount: number;
  checks: Array<{
    name: string;
    title?: string;
    source?: string;
    skillType?: string;
    status: "ok" | "warning" | "error" | string;
    reasons?: string[];
    available?: boolean;
  }>;
};

export type AgentManifest = {
  ok: boolean;
  name: string;
  version: string;
  enabled: boolean;
  toolCount: number;
  tools: AgentTool[];
  skills: AgentSkill[];
  writeTargets: Array<{ name: string; description: string; riskLevel: string; advanced: boolean }>;
  allowRoslynAdvanced: boolean;
  executionMode: string;
  roslynFullAuto: boolean;
  fullPermission?: boolean;
  permissionLabel?: string;
  roslynRiskAcknowledged: boolean;
};

export type ProviderApiType = "auto" | "chat_completions" | "responses" | "generate_content" | "messages";

export type ProviderCapabilityKey = "text" | "structured_json" | "vision" | "reasoning" | "tools";

export type ApiConfig = {
  reasoningEfforts?: string[];
  gateway?: ProviderGatewayConfig;
  vertexAccount?: import("../vertex-account").VertexAccount;
  runtimeLocked?: boolean;
  savedProviderBaseUrls?: Record<string, string>;
  savedCustomApiType?: ProviderApiType;
  /** Persisted authentication prerequisites; does not imply a successful test. */
  configured: boolean;
  provider: string;
  providerLabel?: string;
  api_key?: string;
  apiKeyPresent: boolean;
  /** Stable non-secret binding for the saved account/key, when provided by the runtime. */
  credentialFingerprint?: string;
  savedKeyProviders?: string[];
  base_url?: string;
  model?: string;
  /** Requested provider transport; absent is a legacy configuration. */
  api_type?: ProviderApiType;
  /** Camel-case alias returned by provider descriptors. */
  apiType?: ProviderApiType;
  resolvedApiType?: Exclude<ProviderApiType, "auto">;
  supportedApiTypes?: ProviderApiType[];
  capabilities?: ProviderCapabilityKey[];
  capabilitySource?: string;
  modelRegistrySchema?: string;
  /** Model-aware reasoning variant; empty means provider default (no override). */
  thinking_level?: string;
  /** User-defined context window in tokens; 0/absent keeps auto detection. */
  contextWindow?: number;
  /** Runtime's effective budget; default is a work budget for an unknown provider limit. */
  effectiveContextWindow?: number;
  contextWindowSource?: "official" | "user" | "default";
  /** Registry/provider model maximum, kept distinct from the user's working cap. */
  modelContextWindow?: number;
  maxOutputTokens?: number;
  modelVersion?: string;
  usesBaseUrl?: boolean;
  authHeader?: string;
  apiKeyRequired: boolean;
};

export type VisionConfig = {
  gateway?: ProviderGatewayConfig;
  api_type?: ProviderApiType;
  provider: string;
  providerLabel?: string;
  api_key?: string;
  apiKeyPresent: boolean;
  savedKeyProviders?: string[];
  base_url?: string;
  model?: string;
  enabled: boolean;
  configured: boolean;
  apiKeyRequired: boolean;
};

export type ProviderGatewayConfig = {
  mode: "default" | "none" | "bearer" | "api_key";
  headers: Array<{ name: string; value: string }>;
};

export type ProviderModelInfo = {
  id: string;
  label: string;
  modelContextWindow?: number;
  contextWindow?: number;
  inputTokenLimit?: number;
  maxInputTokens?: number;
  outputTokenLimit?: number;
  maxOutputTokens?: number;
  modelVersion?: string;
  provider?: string;
  api_type?: ProviderApiType;
  apiType?: ProviderApiType;
  resolvedApiType?: Exclude<ProviderApiType, "auto">;
  supportedApiTypes?: ProviderApiType[];
  capabilities?: ProviderCapabilityKey[];
  capabilitySource?: string;
  modelRegistrySchema?: string;
  /** Effort keys explicitly marked supported by the provider model catalog. */
  reasoningEfforts?: string[];
  /** A separately supported reasoning-off toggle (not an effort grade). */
  reasoningDisabledSupported?: boolean;
  /** Thinking modes explicitly marked supported by the provider model catalog. */
  thinkingTypes?: string[];
};

export type DiagnosticLogLevel = "error" | "warn" | "info" | "debug" | "trace";

export type DiagnosticIdentitySummary = {
  alias: string;
  kind: "user" | "project" | "avatar";
  lastSeenAt?: string;
  userAlias?: string;
  projectAlias?: string;
  windowsUser?: string;
  projectName?: string;
  avatarName?: string;
};

export type DiagnosticsStatus = {
  ok: boolean;
  schema: string;
  logLevel: DiagnosticLogLevel;
  logLevels?: DiagnosticLogLevel[];
  debugLogging: boolean;
  retentionDays: number;
  maxFiles: number;
  maxTotalBytes: number;
  maxFileBytes: number;
  activeLogFile?: string;
  redaction?: {
    enabled?: boolean;
    beforeDisk?: boolean;
    beforeWrite?: boolean;
    stableAliases?: boolean;
    mappingExcludedFromBundles?: boolean;
  };
  identities?: DiagnosticIdentitySummary[];
  // Legacy locations remain optional for older backends, but normal UI must
  // never depend on or display them.
  configPath?: string;
  logsDir?: string;
  dashboardLogPath?: string;
  interactionLogPath?: string;
  supportBundleDir?: string;
  logRetentionHours?: number;
};

export type SupportBundleResult = {
  ok: boolean;
  schema: string;
  bundlePath: string;
  bundleUrl?: string;
  bytes: number;
  debugLogging: boolean;
  redacted: boolean;
};

export type SupportFeedbackPreview = {
  ok: boolean;
  schema: string;
  redacted: boolean;
  reviewRequired: boolean;
  externalSubmissionAuthorized: boolean;
  supportBundleAvailable: boolean;
  text: string;
};

export type SupportBundlePreview = {
  ok: boolean;
  schema: string;
  available: boolean;
  bundleName?: string;
  bundleSha256?: string;
  reviewRequired?: boolean;
  members: Array<{ name: string; bytes: number; truncated?: boolean; preview: string }>;
};

export type AgentApproval = {
  id: string;
  status: string;
  approvalChannel?: string;
  /** Present only for a background Goal delivery; interactive revision stays unavailable. */
  goalDeliveryId?: string;
  projectRoot?: string;
  targetTool?: string;
  riskLevel?: string;
  reason?: string;
  explicitApprovalReason?: string;
  allowFutureEligible?: boolean;
  createdAt?: string;
  revisionRequestedAt?: string;
  revisionReason?: string;
  revisionNote?: string;
  denyReasonCode?: string;
  arguments?: Record<string, unknown>;
  paramsSummary?: Record<string, unknown>;
  taskContext?: {
    taskId?: string;
    sessionId?: string;
    turnId?: string;
    clientTurnId?: string;
    actionId?: string;
    approvalRevisionUsed?: boolean;
    checkpointUserPolicy?: {
      schema?: string;
      status?: string;
      source?: string;
      sourceQuote?: string;
    } & Record<string, unknown>;
  } & Record<string, unknown>;
  taskCompletion?: Record<string, unknown>;
  preview?: {
    writeGroup?: {
      writers?: Array<{ id: string; sourceStepId: string; tool: string }>;
      reads?: Array<{ stepId: string; runtimeTool: string }>;
      checkpoint?: string;
      recovery?: string;
    };
    scope?: {
      project?: string;
      scene?: string;
      sceneHandle?: number;
      memory?: { scene?: { dirty?: boolean } };
      saveCallbacksMayAffectOtherAssets?: boolean;
      objects?: Record<string, string>;
      directories?: string[];
      existing?: string[];
      absent?: string[];
      diff?: Array<{
        id: string;
        op: string;
        before: Record<string, unknown>;
        after: Record<string, unknown>;
      }>;
    };
    command?: string;
    cwd?: string;
    workspaceRoot?: string;
    afterStateSkippedFiles?: string[];
    strategy?: string;
    rollbackScope?: string;
    touchesDiskFiles?: boolean;
    scenePath?: string;
    note?: string;
    checkpoint?: Partial<AgentCheckpoint>;
    checkpointPreview?: AgentCheckpointPreview;
    riskReasons?: string[];
    importSummary?: {
      targetFolders?: string[];
      fileCount?: number;
      overwriteFiles?: string[];
      codePayloadPaths?: string[];
      existingDirectoryCount?: number;
      missing?: string;
    };
    plan?: {
      expectedAssetPaths?: string[];
      source?: { path?: string; selectedUnityPackage?: string };
    };
  } & Record<string, unknown>;
  checkpoint?: AgentCheckpoint;
};

export type AgentCheckpoint = {
  restoreMode?: "operation" | "history";
  manual?: boolean;
  id: string;
  strategy?: string;
  rollbackScope?: string;
  touchesDiskFiles?: boolean;
  scenePath?: string;
  consumedAt?: string;
  journalBound?: boolean;
  checkpointScope?: { kind?: string; pathspecs?: string[] };
  createdAt?: string;
  approvalId?: string;
  targetTool?: string;
  status?: string;
  ok?: boolean;
  error?: string;
  projectRoot?: string;
  gitRoot?: string;
  checkpointRef?: string;
  baseCommit?: string;
  createdCommit?: boolean;
  pathspecs?: string[];
  archiveFiles?: string[];
  archiveAbsentFiles?: string[];
  statusBefore?: string[];
  afterStateSkippedFiles?: string[];
};

export type SceneSkippedUserEdit = {
  target?: string;
  path?: string;
  kind?: string;
  reason?: string;
  detail?: string;
  message?: string;
};

export type AgentCheckpointRestoreResult = {
  ok?: boolean;
  restored?: boolean;
  status?: string;
  strategy?: string;
  rollbackScope?: string;
  touchesDiskFiles?: boolean;
  revertedCount?: number;
  skippedCount?: number;
  skippedUserEdits?: SceneSkippedUserEdit[];
  sceneSaveNotice?: string;
  errorCode?: string;
  reason?: string;
  consumed?: boolean;
  partialRestore?: boolean;
  what?: string;
  why?: string;
  next?: string | { instruction?: string };
  error?: string;
  afterStateSkippedFiles?: string[];
  restoreSafetyCheckpointId?: string;
  safetyBackup?: { id?: string };
};

export type AgentCheckpointPreview = {
  errorCode?: string;
  conflicts?: {path: string; reason: string}[];
  ok: boolean;
  checkpoint?: AgentCheckpoint;
  strategy?: string;
  rollbackScope?: string;
  journalEntryIds?: string[];
  afterStateSkippedFiles?: string[];
  changedFiles?: string[];
  workingTreeStatus?: string[];
  touchesDiskFiles?: boolean;
  scenePath?: string;
  note?: string;
  error?: string;
};

export type WorkspaceDiffFile = {
  status: string;
  path: string;
  raw: string;
  additions?: number;
  deletions?: number;
  binary?: boolean;
};

export type WorkspaceDiffSummary = {
  ok: boolean;
  schema: string;
  requestedRoot?: string;
  gitRoot?: string;
  branch?: string;
  status: "changed" | "clean" | "not_git" | "missing" | "error" | string;
  fileCount: number;
  additions: number;
  deletions: number;
  files: WorkspaceDiffFile[];
  statusLines: string[];
  shortstat?: string;
  patch?: string;
  patchTruncated?: boolean;
  error?: string;
};

export type AgentMessageAttachment = {
  id: string;
  name: string;
  size: number;
  type: string;
  dataUrl?: string;
  text?: string;
  payloadKind?: "data_url" | "text" | "metadata" | "vault_file" | string;
  payloadHash?: string;
  /** Vault reference retained alongside a verified inline image payload. */
  vaultPayloadHash?: string;
  /** Backend vault format kind for payloadKind === "vault_file". */
  vaultKind?: string;
  truncated?: boolean;
  error?: string;
};

/** Public payload accepted by the App sub-agent creation endpoint. */
export type AgentMode = "execute" | "plan" | "orchestrator";
export type SubAgentRoute = { provider?: string; model?: string; thinkingLevel?: string };

export type SubAgentCreateRequest = {
  role: string;
  task?: string;
  displayName?: string;
  parentChatId: string;
  parentSessionId?: string;
  projectPath?: string;
  provider?: string;
  model?: string;
  thinkingLevel?: string;
  systemPrompt?: string;
  maxSteps?: number;
  selectedMaterials?: Array<Record<string, unknown>>;
  params?: Record<string, unknown>;
};

export type InterruptedApplyRecoveryRecheck = {
  checkedAt: string;
  status: "verified" | "unverified" | "unavailable";
  reason?: string;
  evidence?: Record<string, unknown>;
};

export type InterruptedApplyRecovery = {
  id: string;
  schema?: string;
  status?: string;
  operationLabel?: string;
  createdAt?: string;
  updatedAt?: string;
  targetTool?: string;
  projectRoot?: string;
  checkpointId?: string;
  approvalId?: string;
  resolution?: string;
  error?: string;
  resolvedAt?: string;
  note?: string;
  affectedTargets?: string[];
  unverifiedTargets?: string[];
  needsUserAttention?: boolean;
  reminderDismissed?: boolean;
  reminderDismissedAt?: string;
  importJobUnavailable?: boolean;
  autoReconcileStatus?: string;
  autoReconcileReason?: string;
  sceneSaveEvidence?: { path?: string; guid?: string };
  sceneSaved?: boolean;
  sceneVerified?: boolean;
  lastRecheck?: InterruptedApplyRecoveryRecheck;
  what?: string;
  why?: string;
  next?: unknown;
  blockingWrites?: boolean;
};

export type InterruptedApplyRecoveryPreview = {
  ok: boolean;
  recovery?: InterruptedApplyRecovery;
  checkpointPreview?: AgentCheckpointPreview;
  error?: string;
};

export type AdjustmentCheckpoint = {
  id: string;
  schema?: string;
  kind: "face" | "shader";
  label?: string;
  description?: string;
  checkpointId?: string;
  targetTool?: string;
  projectRoot?: string;
  avatarPath?: string;
  tags?: string[];
  compareGroup?: string;
  selected?: boolean;
  selectedAt?: string;
  selectedSlots?: string[];
  selectionSlot?: string;
  deletedAt?: string;
  overwriteCount?: number;
  createdAt?: string;
  updatedAt?: string;
  checkpoint?: Partial<AgentCheckpoint>;
};

export type AgentApprovalExecution = {
  detailRef?: ChatToolDetailRef;
  status?: string;
  result?: AgentShellResult | Record<string, unknown>;
  outcome?: {
    status?: string;
    summary?: string;
    verification?: { state?: string } & Record<string, unknown>;
  } & Record<string, unknown>;
  error?: string;
  checkpoint?: AgentCheckpoint;
  taskCompletion?: Record<string, unknown>;
};

export type AgentShellResult = {
  ok: boolean;
  command: string;
  cwd: string;
  exitCode: number;
  timedOut: boolean;
  durationSeconds: number;
  stdout: string;
  stderr: string;
  stdoutTruncated?: boolean;
  stderrTruncated?: boolean;
};

export type AgentSkillResult = {
  ok?: boolean;
  status: "executed" | "failed" | "blocked" | string;
  tool: string;
  category?: string;
  write?: boolean;
  advanced?: boolean;
  summary?: string;
  paramsSummary?: Record<string, unknown>;
  result?: unknown;
  error?: string;
};

export type AgentReasoningTrace = {
  schema?: string;
  provider?: string;
  providerLabel?: string;
  model?: string;
  source?: string;
  collapsedDefault?: boolean;
  redacted?: boolean;
  itemCount?: number;
  items?: Array<{
    title?: string;
    kind?: string;
    text?: string;
    opaque?: boolean;
  }>;
};

export type AgentProviderUsageCoverage = {
  requestCount?: number;
  reportedRequestCount?: number;
  complete?: boolean;
};

export type AgentProviderUsageCacheCoverage = {
  requestCount?: number;
  read?: AgentProviderUsageCoverage;
  write?: AgentProviderUsageCoverage;
};

export type AgentContextUsageCacheStatsWindow = {
  inputTokens: number;
  cacheReadTokens: number;
  requestCount: number;
  coveredRequestCount: number;
};

export type AgentContextUsageCacheStats = {
  steady: AgentContextUsageCacheStatsWindow;
  recent: AgentContextUsageCacheStatsWindow;
  requests: Array<{ ordinal: number; inputTokens: number | null; cacheReadTokens: number | null }>;
};

export type AgentContextUsage = {
  schema?: string;
  source?: string;
  scope?: string;
  taskTotalAvailable?: boolean;
  exact?: boolean;
  provider?: string;
  providerLabel?: string;
  model?: string;
  inputTokens?: number;
  outputTokens?: number;
  totalTokens?: number;
  cumulativeInputTokens?: number;
  cumulativeOutputTokens?: number;
  cumulativeTotalTokens?: number;
  contextLimit?: number;
  workBudgetTokens?: number;
  windowId?: string;
  snapshotSequence?: number;
  updatedAt?: string;
  lastUsageExact?: boolean;
  lastInputTokens?: number;
  lastOutputTokens?: number;
  lastTotalTokens?: number;
  peakInputTokens?: number;
  peakTotalTokens?: number;
  cacheReadTokens?: number;
  cacheWriteTokens?: number;
  cacheUsageComplete?: boolean;
  cacheUsageRequestCount?: number;
  cacheWriteUsageComplete?: boolean;
  cacheWriteUsageRequestCount?: number;
  requestCount?: number;
  coverage?: Record<string, AgentProviderUsageCoverage>;
  cacheCoverage?: AgentProviderUsageCacheCoverage;
  cacheStats?: AgentContextUsageCacheStats;
  partial?: boolean;
  sentHistoryEntryCount?: number;
  sentHistoryCharacterCount?: number;
  promptCharacterCount?: number;
  lastPromptCharacterCount?: number;
  unavailableReason?: string;
};

export type AgentVisionAnalysis = {
  schema?: string;
  status: "analyzed" | "unconfigured" | "error" | string;
  imageCount?: number;
  imageNames?: string[];
  text?: string;
  provider?: string;
  providerLabel?: string;
  model?: string;
  source?: "main" | "visionProfile" | string;
  usage?: AgentContextUsage;
  reason?: string;
  error?: string;
  errorType?: string;
  retryable?: boolean;
  retainImages?: boolean;
  discardedImageCount?: number;
  notice?: string;
};

export type RuntimeTurnLineage = {
  parentClientTurnId?: string;
  parentTurnId?: string;
  continuationSource?: string;
};

export type RuntimePauseStatus = {
  reason: "model_turn_budget_exhausted";
  limit: number;
  canResume: boolean;
};

export type RuntimeOutputTruncation = {
  reason: "output_limit_exhausted";
  extensions: number;
};

export type RuntimeProviderDetail = {
  responseFormat?: "html";
  statusCode?: number;
  streamStatusCode?: number;
  providerCode?: string;
  providerMessage?: string;
  retryAfter?: string;
};

export type RuntimeHardError = { code: string; message: string; detail?: RuntimeProviderDetail };

type RuntimeReadback = { tool?: string; arguments?: Record<string, unknown> };

export type UserActionSummary = {
  completedWork: string;
  userAction: string;
  afterUserAction: string;
};

export type RuntimeBusinessIssue = {
  tool?: string;
  status?: string;
  code?: string;
  exitCode?: number;
  summary?: string;
  title?: string;
};

export type RuntimeBusinessStatus = {
  completedWork?: string;
  blockerReason?: "unresolved_write" | "missing_acceptance_receipt" | "visual_review_pending" | "tool_failed";
  issues?: RuntimeBusinessIssue[];
  code: string;
  message?: string;
  detail?: RuntimeProviderDetail;
  next?: RuntimeReadback & { action?: string; instruction?: string };
  pollTarget?: RuntimeReadback | string;
  questionId?: string;
  userActionSummary?: UserActionSummary;
};

/** Public provider attribution, without raw server tool blocks. */
export type RuntimeWebSearch = {
  provider: string;
  count?: number;
  sources: Array<{ title: string; url: string }>;
};

/** User-visible page coverage without the model's continuation arguments. */
export type RuntimeToolPagination = {
  hasMore: boolean;
  offset?: number;
  returnedItems?: number;
  totalItems?: number;
  textLength?: number;
  totalChars?: number;
  remainingPages?: number;
  sourceKey?: string;
};

export type ChatTimelineSource = { chatId: string; itemId: string; projectPath?: string };
export type ChatToolDetailRef = Partial<ChatTimelineSource> & {
  approvalId?: string;
  sessionId?: string;
  clientTurnId?: string;
  turnId?: string;
  eventId?: string;
  stepIndex?: number;
};

export type AgentRuntimeResponse = RuntimeTurnLineage & {
  schema?: string;
  /** The chat save restores the omitted fields from the exact owning turn. */
  displayTurn?: boolean;
  agentMode?: AgentMode;
  ok: boolean;
  session_id: string;
  sessionId: string;
  turn_id: string;
  turnId: string;
  clientTurnId?: string;
  consumedSteerInputIds?: string[];
  deferredSteerFollowups?: Array<{
    inputId: string;
    queueId?: string;
    sequence?: number;
    status?: string;
  }>;
  deferredSteerFollowupOutcomes?: Array<{
    inputId: string;
    targetClientTurnId?: string;
    followupLaneId?: string;
    status?: string;
    reason?: string;
  }>;
  dispatchStopped?: boolean;
  unityWriteMayHaveExecuted?: boolean;
  goalDeliveryId?: string;
  backgroundGoalSkipped?: boolean;
  backgroundGoalDeferred?: boolean;
  status?: string;
  turnStatus?: { status?: string };
  timelineTruncated?: boolean;
  timelineFailureCount?: number;
  timelineSource?: ChatTimelineSource;
  /** Provider-reported model actually used for this completed response. */
  model?: string;
  /** Ledger-backed terminal timestamp for the full runtime turn. */
  completedAt?: string;
  /** Ledger-backed invocation start; absent when no start event was retained. */
  startedAt?: string;
  providerWarningKey?: string;
  approval_id?: string;
  approvalId?: string;
  observe: Record<string, unknown>;
  plan: {
    summary: string;
    reply?: string;
    reason?: string;
    pauseStatus?: RuntimePauseStatus;
    outputTruncation?: RuntimeOutputTruncation;
    businessStatus?: RuntimeBusinessStatus;
    hardError?: RuntimeHardError;
    publicMessages?: Array<{
      id: string;
      text: string;
      phase?: "commentary" | "final_answer";
    }>;
    planner: string;
    plannerLabel?: string;
    shellNeeded: boolean;
    shellCommand?: string;
    skillNeeded?: boolean;
    skillTool?: string;
    skillCategory?: string;
    skillParams?: Record<string, unknown>;
    skillReason?: string;
    expectedResult?: string;
    nextStep?: string;
    unresolvedArgumentValidation?: { actionId?: string };
    plannerFailure?: {
      code?: string;
      phase?: string;
      retryable?: boolean;
      transportPhase?: string;
      retryAttempts?: number;
      retryDecision?: "NO_MORE_RETRY" | "CANCELLED";
      providerError?: { type?: string; code?: string; statusCode?: number; streamStarted?: boolean };
    };
    taskCompletion?: Record<string, unknown>;
    completionGate?: { status?: string; reason?: string; questionId?: string };
    choices?: Array<{
      id?: string;
      label: string;
      description?: string;
      value?: string;
    }>;
  };
  choicePrompt?: {
    id?: string;
    question: string;
    choices: Array<{
      id?: string;
      label: string;
      description?: string;
      value?: string;
    }>;
  };
  reasoning?: AgentReasoningTrace;
  contextUsage?: AgentContextUsage;
  memoryUsage?: { id: string; text: string }[];
  contextCompaction?: {
    schema: "vrcforge.runtime_context_compaction.v1" | string;
    applied: boolean;
    trigger?: "auto" | "manual";
    phase?: "pre_turn" | "mid_turn" | "standalone";
    summary?: string;
    beforeTokens?: number;
    afterTokens?: number;
    contextLimit?: number;
    triggerTokens?: number;
    hardLimitTokens?: number;
    targetAfterTokens?: number;
    entryCount?: number;
    retainedEntryCount?: number;
    sourceDigest?: string;
    summaryDigest?: string;
    fidelity?: "full" | "fitted" | "fallback";
    attempts?: number;
    latencyMs?: number;
    retainedSummaryCharacters?: number;
    failureClass?: string;
    providerError?: RuntimeProviderDetail;
    suppressionReason?: string;
    blocked?: boolean;
    pressure?: boolean;
    target?: "native_history" | string;
    recovery?: CompactionRecoveryEntry | CompactionRecoveryEntry[];
    recoveryTurn?: { sessionId: string; clientTurnId: string; turnId: string; recoveryKeys: string[][] };
  };
  attachments?: AgentMessageAttachment[];
  write?: {
    ok?: boolean;
    status?: string;
    tool?: string;
    approval_id?: string;
    approvalId?: string;
    paramsSummary?: Record<string, unknown>;
    result?: unknown;
    error?: string;
  };
  shell?: {
    ok: boolean;
    status: "executed" | "pending_approval" | "rejected" | string;
    classification?: {
      risk: "low" | "high" | "reject" | string;
      reasons: string[];
      command: string;
      cwd: string;
    };
    approval?: AgentApproval;
    approval_id?: string;
    approvalId?: string;
    result?: AgentShellResult | Record<string, unknown>;
    error?: string;
  };
  skill?: AgentSkillResult;
  result?: AgentShellResult | Record<string, unknown>;
  vision?: AgentVisionAnalysis;
  /** Ordered, safe runtime projection; excludes prompts, CoT, credentials and raw tool args. */
  timeline?: Array<{
    id?: string;
    sequence?: number;
    timestamp?: string;
    kind?: string;
    sessionId?: string;
    turnId?: string;
    clientTurnId?: string;
    payload?: {
      detailRef?: ChatToolDetailRef;
      label?: string;
      summary?: string;
      status?: string;
      tool?: string;
      phase?: string;
      messageId?: string;
      authorRole?: "model" | "runtime";
      batchActionId?: string;
      callEventId?: string;
      correctionForActionId?: string;
      targetLabel?: string;
      projectLabel?: string;
    targetCount?: number;
    itemId?: string;
    regime?: "raw" | "summary";
    durationMs?: number;
    providerRequestIndex?: number;
      fileTargetId?: number;
      actionId?: string;
      pagination?: RuntimeToolPagination;
      webSearch?: RuntimeWebSearch;
      webSearchTrusted?: "provider_receipt_v1";
      captures?: Array<{ angle?: string; preview: { schema: string; mimeType: string; captureId: string; resourceUri: string } }>;
      subagentStatus?: "created" | "started" | "completed" | "failed";
      dispatchBatchId?: string;
    };
  }>;
  steps?: Array<{
    detailRef?: ChatToolDetailRef;
    index?: number;
    kind?: string;
    tool?: string;
    actionId?: string;
    summary?: string;
    authorRole?: "model" | "runtime";
    status?: string;
    result?: unknown;
    provider?: string;
    providerLabel?: string;
    model?: string;
    source?: string;
    usage?: AgentContextUsage;
    imageCount?: number;
  }>;
};

export type AgentTurnResponseRecovery = {
  ok: boolean;
  sessionId: string;
  clientTurnId: string;
  status: "running" | "completed" | "failed" | "missing";
  response?: AgentRuntimeResponse;
  error?: string;
};

export type AgentRuntimeRunOverview = RuntimeTurnLineage & {
  dispatchStopped?: boolean;
  unityWriteMayHaveExecuted?: boolean;
  waitingForStep?: boolean;
  id?: string;
  schema?: string;
  event?: string;
  lastEvent?: string;
  status?: string;
  transactionStatus?: string;
  completionStatus?: string;
  sessionId?: string;
  turnId?: string;
  clientTurnId?: string;
  agent?: string;
  messageSummary?: string;
  notificationPreview?: string;
  notificationQuestionId?: string;
  completionReason?: string;
  projectSelectionRequested?: boolean;
  provider?: string;
  providerLabel?: string;
  model?: string;
  projectRoot?: string;
  planSummary?: string;
  planner?: string;
  nextStep?: string;
  reason?: string;
  cancellationReason?: string;
  stepCount?: number;
  eventCount?: number;
  attachmentCount?: number;
  approvalId?: string;
  approvalIds?: string[];
  checkpointId?: string;
  checkpointIds?: string[];
  targetTool?: string;
  shellStatus?: string;
  skillStatus?: string;
  skillTool?: string;
  writeStatus?: string;
  writeTool?: string;
  error?: string;
  startedAt?: string;
  completedAt?: string;
  createdAt?: string;
  updatedAt?: string;
};

export type AgentRuntimeRun = AgentRuntimeRunOverview & {
  resultSummary?: unknown;
  steps?: Array<{
    index?: number;
    kind?: string;
    tool?: string;
    summary?: string;
    status?: string;
    provider?: string;
    providerLabel?: string;
    model?: string;
    source?: string;
    usage?: AgentContextUsage;
    imageCount?: number;
  }>;
};

export type AgentRuntimeRunLedger = {
  ok: boolean;
  schema?: string;
  runs: AgentRuntimeRunOverview[];
  count: number;
};

export type DesktopRuntimeSnapshot = {
  ok: boolean;
  schema?: string;
  refreshing?: boolean;
  error?: string;
  workspaceDiff?: WorkspaceDiffSummary;
  approvals?: { approvals?: AgentApproval[]; count?: number };
  runs?: AgentRuntimeRunLedger;
  desktopActions?: { actions?: AgentDesktopAction[]; count?: number };
  activeDesktopActions?: { actions?: AgentDesktopAction[]; count?: number };
  desktopBridge?: DesktopBridgeStatus;
  goals?: { goals?: AgentGoal[]; count?: number };
  progress?: { items?: AgentProgress[]; count?: number };
  questions?: { questions?: AgentQuestion[]; count?: number };
  memory?: { memories?: AgentMemory[]; count?: number };
  memoryReview?: {
    revision?: number;
    unreadCount?: number;
    runStatus?: string;
    needsAttention?: boolean;
    failureClass?: string;
  };
};

export type AgentDesktopAction = {
  appConsent?: string;
  schema?: string;
  id?: string;
  actionId?: string;
  action?: string;
  status?: string;
  sessionId?: string;
  clientTurnId?: string;
  projectRoot?: string;
  promptSummary?: string;
  params?: Record<string, unknown>;
  paramsSummary?: Record<string, unknown>;
  result?: Record<string, unknown>;
  resultSummary?: Record<string, unknown>;
  error?: string;
  cancelReason?: string;
  bridgeId?: string;
  bridgeName?: string;
  provider?: string;
  bridgeCandidates?: DesktopBridgeInfo[];
  claimRequestId?: string;
  claimedAt?: string;
  createdAt?: string;
  updatedAt?: string;
};

export type DesktopBridgeInfo = {
  id?: string;
  bridgeId?: string;
  name?: string;
  provider?: string;
  capabilities?: string[];
  operations?: string[];
  status?: string;
  registeredAt?: string;
  lastHeartbeatAt?: string;
};

export type DesktopBridgeStatus = {
  ok?: boolean;
  schema?: string;
  connected?: boolean;
  bridges?: DesktopBridgeInfo[];
  count?: number;
  pendingActionCount?: number;
  heartbeatTtlSeconds?: number;
  supportedActions?: string[];
  supportedOperations?: string[];
};

export type AgentGoal = {
  schema?: string;
  id?: string;
  goalId: string;
  title?: string;
  summary?: string;
  status?: "active" | "paused" | "blocked" | "completed" | "cancelled" | string;
  projectRoot?: string;
  sessionId?: string;
  chatId?: string;
  approvalPolicy?: string;
  createdAt?: string;
  updatedAt?: string;
  wakeAt?: string;
  eligibleAt?: string;
  wakeEveryMinutes?: number;
  lastWokenAt?: string;
  wakeCount?: number;
  revision?: number;
  blockedReason?: string;
  agentBlockedReason?: string;
  agentBlockedAttempts?: number;
  lastActiveAt?: string;
  elapsedSeconds?: number;
};

export type AgentGoalUsage = {
  inputTokens?: number;
  outputTokens?: number;
  totalTokens?: number;
  cachedTokens?: number;
  cost?: number;
  currency?: string;
  costUnavailableReason?: string;
  bounded?: boolean;
};

export type AgentGoalBackgroundAcknowledgement = {
  deliveryId: string;
  expectedRevision: number;
};

export type AgentGoalRenderedRecap = AgentGoalBackgroundAcknowledgement & {
  recapRevision: number;
};

export type AgentGoalProviderWarning = {
  warningKey: string;
  provider?: string;
  status?: string;
  count: number;
  revision?: number;
  acknowledgedRevision?: number;
  lastSeenAt?: string;
  acknowledgedAt?: string;
};

export type AgentGoalDelivery = {
  schema?: string;
  id?: string;
  deliveryId: string;
  goalId: string;
  status: "pending" | "claimed" | "running" | "failed" | "interrupted" | "completed" | "materialized" | string;
  revision?: number;
  scheduledFor?: string;
  chatId: string;
  sessionId?: string;
  projectRoot?: string;
  resumePrompt?: string;
  clientTurnId: string;
  userItemId: string;
  agentItemId: string;
  provider?: string;
  providerLabel?: string;
  model?: string;
  resultAvailable?: boolean;
  response?: AgentRuntimeResponse | null;
  error?: string;
  retryAt?: string;
  eligibleAt?: string;
  state?: string;
  terminal?: boolean;
  attempt?: number;
  maxAttempts?: number;
  failureClass?: string;
  failureLabel?: string;
  retryable?: boolean;
  phase?: string;
  phaseStartedAt?: string;
  phaseDeadlineAt?: string;
  blockedKind?: "approval" | "question" | string;
  blockedReason?: string;
  approvalId?: string;
  questionId?: string;
  questionReminderAt?: string;
  questionReminderSentAt?: string;
  noticeUnread?: boolean;
  noticeAcknowledgedAt?: string;
  recapRevision?: number;
  recapSeenRevision?: number;
  recapSeenAt?: string;
  toastRevision?: number;
  toastSentRevision?: number;
  toastSentAt?: string;
  usage?: AgentGoalUsage;
  createdAt?: string;
  updatedAt?: string;
  completedAt?: string;
  materializedAt?: string;
  failedAt?: string;
  deniedAt?: string;
  blockedAt?: string;
  parkedAt?: string;
};

export type AgentGoalBackgroundState = {
  ok: boolean;
  schema: string;
  chatId?: string;
  recent: AgentGoalDelivery[];
  deliveries: AgentGoalDelivery[];
  unread: AgentGoalDelivery[];
  unreadByChat: Record<string, number>;
  totalUnread: number;
  providerWarnings?: AgentGoalProviderWarning[];
};

export type AgentProgress = {
  schema?: string;
  id?: string;
  progressId: string;
  title?: string;
  summary?: string;
  status?: "pending" | "in_progress" | "running" | "completed" | "cancelled" | "blocked" | "deleted" | string;
  projectRoot?: string;
  sessionId?: string;
  owner?: string;
  requirementIds?: string[];
  order?: number;
  createdAt?: string;
  updatedAt?: string;
};

export type AgentQuestionOption = {
  id: string;
  label: string;
  value?: string;
  description?: string;
  resolution?: "pass" | "fail" | "uncertain" | "later";
};

export type ReviewedCapture = {
  observation?: {
    avatarPath: string;
    avatarInstanceId?: number;
    observationRunId?: string;
    taskIndex?: number;
    sampleIndex: number;
    sampleRole?: "baseline" | "switch" | "follow_up";
    viewIndex: number;
    sourceViewIndex?: number;
    actualElapsedSeconds?: number;
  };
  resourceUri: string;
  clientTurnId: string;
  sessionId?: string;
  label: string;
};

export type QuestionAnswerChoice =
  | { answerAction: "option"; selectedOptionId: string }
  | { answerAction: "skip" | "custom"; selectedOptionId?: never };

export type QuestionReviewFacts = {
  status?: "clipping" | "inconclusive";
  changedSinceCapture?: boolean;
  predatesFeedback?: boolean;
  temporaryHidden?: boolean;
  diagnostic?: boolean;
  incomplete?: boolean;
  observations?: Array<{
    observationRunId: string;
    avatarPath: string;
    stateIndex: number;
    coverageComplete: boolean;
    confirmedFindings: Array<{ region: string; confirmedProtrudingCount: number }>;
    transientFindings?: Array<{ region: string; confirmedProtrudingCount: number; sampleIndices: number[] }>;
    unreadTaskIndices: number[];
    uncoveredRegions: string[];
  }>;
};

export type AgentQuestion = {
  schema?: string;
  id?: string;
  questionId: string;
  originClientTurnId?: string;
  originTurnId?: string;
  reviewedCaptures?: ReviewedCapture[];
  reviewFacts?: QuestionReviewFacts;
  requiresCaptureDisplay?: boolean;
  unavailableCaptureIds?: string[];
  reviewedVisualActionIds?: string[];
  reviewedActionIds?: string[];
  blocking?: boolean;
  kind?: string;
  sourceTool?: string;
  tool?: string;
  header?: string;
  question?: string;
  options?: AgentQuestionOption[];
  usesDefaultOptions?: boolean;
  status?: "pending" | "answered" | "cancelled" | string;
  /** Server-owned decision to notify for this pending question. */
  notifyOnCreate?: boolean;
  /** Server-derived authority that this question currently blocks its agent run. */
  needsUserAction?: boolean;
  userActionSummary?: UserActionSummary;
  retiredLoopPause?: boolean;
  answer?: string;
  answerAction?: QuestionAnswerChoice["answerAction"];
  selectedOptionId?: string;
  resolution?: AgentQuestionOption["resolution"] | "";
  attachments?: AgentMessageAttachment[];
  questionFeedbackRevision?: number;
  projectRoot?: string;
  sessionId?: string;
  owner?: string;
  createdAt?: string;
  updatedAt?: string;
  answeredAt?: string;
  runtimeContinuationStatus?: "queued" | "claimed" | "delivered" | "interrupted" | string;
  runtimeContinuationClientTurnId?: string;
  runtimeContinuationTurnId?: string;
  runtimeContinuation?: AgentRuntimeContinuation;
};

export type AgentRuntimeContinuation = {
  questionId?: string;
  status?: string;
  sessionId?: string;
  turnId?: string;
  clientTurnId?: string;
  error?: string;
};

export type AgentMemory = {
  schema?: string;
  id?: string;
  memoryId: string;
  scope?: "user" | "project" | string;
  kind?: string;
  text?: string;
  projectRoot?: string;
  source?: string;
  status?: string;
  createdAt?: string;
  updatedAt?: string;
};

export type HealthComponent = {
  status: "ok" | "warning" | "error" | "unknown";
  message: string;
  detail?: unknown;
};

/** Canonical project-scoped Unity tool readiness projected by UnityStatusService. */
export type UnityReadiness = {
  ready: boolean;
  versionMismatch?: {
    appVersion: string;
    coreVersion: string;
    toolContractVersion?: string;
    requiredToolContractVersion?: string;
    relation: "core_older" | "app_older" | "unknown";
    action: "update_core" | "update_app" | "reinstall_pair";
  };
  blockerCode?: string;
  inspectionMode?: string | null;
  inspectionSkipped?: boolean;
};

export type UnityToolsHealthDetail = {
  readiness?: UnityReadiness;
  coreVersion?: string;
  coreVersionMatched?: boolean;
  inspectionMode?: string;
  totalTools?: number;
  vrcForgeToolsCount?: number;
  missingRequiredVrcForgeTools?: string[];
};

export type DoctorStatus = "ok" | "warning" | "error" | "unknown";

export type DoctorCheck = {
  id: string;
  section?: string;
  sectionId?: string;
  title: string;
  status: DoctorStatus;
  message: string;
  whatFailed?: string;
  whyItMatters: string;
  howToFix: string;
  fixCommand?: string;
  fixable?: boolean;
  fixModes?: Array<"safe" | "force">;
  actions?: string[];
  detail?: unknown;
};

export type DoctorSummary = {
  okCount: number;
  warningCount: number;
  errorCount: number;
  unknownCount: number;
};

export type DoctorUnityReadiness = Pick<ScopedUnityReadiness, "projectPath" | "components"> & { requestId?: string };

export type DoctorReport = {
  ok: boolean;
  schema: "vrcforge.doctor.v1" | string;
  scope?: string;
  projectContentInspected?: boolean;
  generatedAt: string;
  version: string;
  selectedUnityEnvironment?: {
    configured: boolean;
    label?: string;
  };
  unityReadiness?: Pick<ScopedUnityReadiness, "components">;
  summary: DoctorSummary;
  sections?: Array<{
    id?: string;
    name: string;
    summary: DoctorSummary;
    checkIds: string[];
  }>;
  checks: DoctorCheck[];
};

export type DoctorFixMode = "safe" | "force";

export type DoctorFixPhase = {
  id: string;
  status: "ok" | "warning" | "error" | "skipped" | string;
  message: string;
  timestamp?: string;
  detail?: unknown;
};

export type DoctorFixResult = {
  ok: boolean;
  schema: "vrcforge.doctor_fix.v1" | string;
  checkId: string;
  mode: DoctorFixMode;
  status: "healthy" | "repaired" | "queued_for_approval" | "needs_user_action" | "failed" | "busy" | "unsupported" | string;
  changed: boolean;
  generatedAt?: string;
  phases: DoctorFixPhase[];
  before?: unknown;
  after?: unknown;
};

export type DoctorSkillTriageRow = {
  id: string;
  name: string;
  state: "eligible" | "missing_requirements" | "blocked_allowlist" | "broken";
  reason: string;
};

export type UnityMcpRepairResult = {
  ok: boolean;
  schema: "vrcforge.unity_mcp_repair.v1" | string;
  status: "healthy" | "recovered" | "needs_user_action" | "failed" | string;
  generatedAt: string;
  projectPath?: string;
  phases: Array<{
    id: string;
    status: "ok" | "warning" | "error" | "skipped" | string;
    message: string;
    detail?: unknown;
  }>;
  before?: Record<string, unknown>;
  after?: Record<string, unknown>;
};

export type ProjectSnapshot = {
  catalogueScan?: {
    status?: string;
    sources?: Record<string, { status?: string; errorCount?: number }>;
  };
  selectedProjectPath?: string;
  unityEditorPath?: string;
  projects?: Array<{
    name?: string;
    path?: string;
    editorVersion?: string;
    unityVersion?: string;
    sources?: string[];
    activeMcp?: boolean;
    projectType?: "general" | "unity";
    directoryState?: "unsafe" | "unmounted" | "missing" | "incomplete";
  }>;
  scan?: {
    status?: string;
    cached?: boolean;
    refreshing?: boolean;
    updatedAt?: string;
    startedAt?: string;
    durationMs?: number;
    error?: string;
    addedCount?: number;
    removedCount?: number;
    projectCount?: number;
    addedProjects?: Array<{ name?: string; path?: string; source?: string }>;
    removedProjects?: Array<{ name?: string; path?: string; source?: string }>;
  };
};

export type ProjectSelectionState = {
  selectedProjectPath?: string;
};

export type AppBootstrap = {
  ok: boolean;
  app: {
    name: string;
    surface: string;
    browserRequired: boolean;
    legacyDashboardDebugOnly: boolean;
  };
  health: {
    ok: boolean;
    version: string;
    portableMode: boolean;
    components: Record<string, HealthComponent>;
    deferredDiagnostics?: boolean;
    dataRootNeedsReview?: boolean;
    projectRoot?: string;
    projects?: ProjectSnapshot;
    state?: ProjectSelectionState;
  };
  agentManifest?: AgentManifest;
  agentCatalogDeferred?: boolean;
  apiConfig?: ApiConfig;
  visionConfig?: VisionConfig;
  agentHealth?: {
    ok: boolean;
    enabled: boolean;
    pendingApprovalCount: number;
  };
  permission: PermissionState;
  advancedSettings?: AdvancedSettingsState;
  approvals: AgentApproval[];
  externalMcpConfirmations?: AgentApproval[];
  approvalsState?: {
    ok: boolean;
    error?: string;
  };
  runtimeContinuations?: Array<Record<string, unknown>>;
};

export type AppHealth = AppBootstrap["health"];

export type UnityReadinessRefresh = {
  ok: boolean;
  schema: "vrcforge.unity_readiness_refresh.v1" | string;
  unityStatus?: Record<string, unknown>;
  health: AppHealth;
};

export type ScopedUnityReadiness = {
  ok: boolean;
  projectPath: string;
  components: AppHealth["components"];
};

export type AppSessionHandshake = {
  ok: boolean;
  authRequired?: boolean;
  appSessionToken?: string;
  app_session_token?: string;
};
