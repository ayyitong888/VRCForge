import {
  ArrowLeft,
  BarChart3,
  Bell,
  Bot,
  Boxes,
  Brain,
  Bug,
  Database,
  FolderPlus,
  History,
  Info,
  ListFilter,
  MessageSquare,
  Plug,
  RefreshCw,
  Settings,
  Shield,
  SlidersHorizontal,
  Wrench,
} from "lucide-react";
import { useContext, type MouseEvent as ReactMouseEvent, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { TEMP_CHATS_COLLAPSE_KEY, type ActiveView, type SettingsSection } from "../../lib/app-view";
import type { ChatThread } from "../../lib/chat-types";
import { chatIdFromDeepLink, ChatLinkTitlesContext } from "../../lib/chat-deep-link";
import { sidebarChatTitle } from "../../lib/chat-title";
import type { SidebarChatGroupsWithTimes } from "../../lib/sidebar-view";
import { normalizeProjectPathKey, projectKey } from "../../lib/project-path";
import { groupSidebarProjects } from "../../lib/sidebar-project-order";
import { cn } from "../../lib/utils";
import { SETTINGS_SECTION_LABELS, type SettingsSearchEntry } from "../../lib/settings-search";
import { SettingsSearchNavigation } from "../settings/settings-search-navigation";
import { useSidebarChatOrder } from "../../hooks/use-sidebar-chat-order";
import { SidebarChat, SidebarChatList, SidebarProject, SidebarProjectList, SidebarSection, type DragHandleProps } from "./sidebar";

const SETTINGS_NAV_GROUPS = [
  { label: "settings.navPersonal", items: [
    { section: "general", icon: SlidersHorizontal },
    { section: "chat", icon: MessageSquare },
    { section: "notifications", icon: Bell },
  ] },
  { label: "settings.navAgent", items: [
    { section: "models", icon: Bot },
    { section: "permissions", icon: Shield },
    { section: "instructions", icon: Boxes },
    { section: "memory", icon: Brain },
    { section: "connectors", icon: Plug },
  ] },
  { label: "settings.navApplication", items: [
    { section: "usage", icon: BarChart3 },
    { section: "storage", icon: Database },
    { section: "about", icon: Info },
    { section: "developer", icon: Bug },
  ] },
] satisfies Array<{ label: string; items: Array<{ section: SettingsSection; icon: typeof Bot }> }>;

type SidebarProjectItem = {
  name?: string;
  path?: string;
  editorVersion?: string;
  unityVersion?: string;
  sources?: string[];
  projectType?: "general" | "unity";
};

type AppSidebarProps = {
  collapsed: boolean;
  activeView: ActiveView;
  activeSettingsSection: SettingsSection;
  developerOptionsEnabled: boolean;
  temporaryChatActive: boolean;
  activeProjectPath: string;
  activeChatId: string;
  runtimeConnected: boolean;
  loadingProjects: boolean;
  projectItems: SidebarProjectItem[];
  chatSidebar: SidebarChatGroupsWithTimes;
  backgroundGoalUnreadByChat: Record<string, number>;
  runtimeReviewUnreadChatIds?: ReadonlySet<string>;
  emptyProjectState?: { name?: string; meta?: string } | null;
  collapsedProjects: Record<string, boolean>;
  temporaryChatsCollapsed: boolean;
  pinnedProjectSet: Set<string>;
  renamingProjectPath: string;
  projectRenameDraft: string;
  renamingChatId: string;
  renameDraft: string;
  projectDisplayName: (project?: SidebarProjectItem) => string;
  desktopWindow?: boolean;
  onNewTemporaryChat: () => void;
  onOpenProjectPicker: () => void;
  onOpenDoctor: () => void;
  onOpenSkills: () => void;
  onOpenCheckpoints: () => void;
  onOpenSettings: () => void;
  onOpenSettingsSection: (section: SettingsSection) => void;
  onSelectSettingsSearchResult?: (entry: SettingsSearchEntry) => void;
  onBackFromSettings: () => void;
  onRefreshProjects: () => void;
  onReorderProjects?: (orderedPaths: string[]) => void;
  onResetProjectOrder?: (paths: string[]) => void;
  onSelectProject: (path: string) => void;
  onToggleProjectCollapse: (path: string) => void;
  onProjectMenu: (projectPath: string, event: ReactMouseEvent) => void;
  onProjectRenameChange: (value: string) => void;
  onProjectRenameCommit: (cancel?: boolean) => void;
  onOpenChat: (chat: ChatThread) => void;
  onTogglePinChat: (chatId: string) => void;
  onDeleteChat: (chatId: string) => void;
  onChatMenu: (chatId: string, event: ReactMouseEvent) => void;
  onChatRenameChange: (value: string) => void;
  onChatRenameCommit: (cancel?: boolean) => void;
};

export function AppSidebar({
  collapsed,
  activeView,
  activeSettingsSection,
  developerOptionsEnabled,
  temporaryChatActive,
  activeProjectPath,
  activeChatId,
  runtimeConnected,
  loadingProjects,
  projectItems,
  chatSidebar: unorderedChatSidebar,
  backgroundGoalUnreadByChat,
  runtimeReviewUnreadChatIds,
  emptyProjectState,
  collapsedProjects,
  temporaryChatsCollapsed,
  pinnedProjectSet,
  renamingProjectPath,
  projectRenameDraft,
  renamingChatId,
  renameDraft,
  projectDisplayName,
  desktopWindow = false,
  onNewTemporaryChat,
  onOpenProjectPicker,
  onOpenDoctor,
  onOpenSkills,
  onOpenCheckpoints,
  onOpenSettings,
  onOpenSettingsSection,
  onSelectSettingsSearchResult,
  onBackFromSettings,
  onRefreshProjects,
  onReorderProjects,
  onResetProjectOrder,
  onSelectProject,
  onToggleProjectCollapse,
  onProjectMenu,
  onProjectRenameChange,
  onProjectRenameCommit,
  onOpenChat,
  onTogglePinChat,
  onDeleteChat,
  onChatMenu,
  onChatRenameChange,
  onChatRenameCommit,
}: AppSidebarProps) {
  const { t } = useTranslation();
  const linkedTitles = useContext(ChatLinkTitlesContext);
  const displayTitle = (title: string) => sidebarChatTitle(title,
    link => linkedTitles?.get(chatIdFromDeepLink(link) || ""),
    source => source ? t("sidebar.continueNamedChat", { title: source }) : t("sidebar.continueLinkedChat")) || t("sidebar.newChat");
  const { orderedGroups: chatSidebar, reorderChats, resetChatOrder, manualChatIds } = useSidebarChatOrder(unorderedChatSidebar);
  const projectGroups = groupSidebarProjects(projectItems);
  const hasUnreadChat = (chatId: string) => chatSidebar.activityByChat.get(chatId) === "completed"
    || Boolean(runtimeReviewUnreadChatIds?.has(chatId));
  const hasUnreadProjectChat = (chat: ChatThread) => hasUnreadChat(chat.id) || backgroundGoalUnreadByChat[chat.id] > 0;
  if (activeView === "settings") {
    const settingsNavigation = SETTINGS_NAV_GROUPS.map((group) => (
      <nav key={group.label} aria-label={t(group.label)} className={collapsed ? "mt-3 space-y-0.5" : "mt-4 space-y-0.5"}>
        {collapsed ? null : <div aria-hidden="true" className="px-2.5 pb-1 text-xs font-medium text-muted-foreground">{t(group.label)}</div>}
        {group.items.filter(({ section }) => section !== "developer" || developerOptionsEnabled).map(({ section, icon: Icon }) => (
          <SidebarNavButton
            key={section}
            icon={<Icon aria-hidden="true" className="h-4 w-4 shrink-0" />}
            label={t(SETTINGS_SECTION_LABELS[section])}
            active={activeSettingsSection === section}
            onClick={() => onOpenSettingsSection(section)}
          />
        ))}
      </nav>
    ));
    return (
      <aside
        data-app-tooltip-placement="right"
        className={cn(
          "sidebar-scrollbar flex h-full min-w-0 flex-col overflow-y-auto border-r border-border/80 bg-sidebar px-2 py-3",
          collapsed ? "items-stretch [&_nav_button]:justify-center [&_nav_button]:px-0 [&_nav_span]:hidden" : "md:px-3",
        )}
      >
        <div className={cn("flex h-9 items-center gap-2 px-2", collapsed ? "justify-center" : "justify-between")}>
          <Settings className="h-4 w-4 shrink-0 text-primary" />
          {collapsed ? null : <div className="min-w-0 flex-1 truncate text-sm font-semibold">{t("sidebar.settings")}</div>}
        </div>
        <nav className="mt-4 space-y-0.5">
          <SidebarNavButton
            icon={<ArrowLeft className="h-4 w-4 shrink-0" />}
            label={t("settings.backToApp")}
            collapsed={collapsed}
            onClick={onBackFromSettings}
          />
        </nav>
        {collapsed ? settingsNavigation : (
          <SettingsSearchNavigation
            developerOptionsEnabled={developerOptionsEnabled}
            onSelect={(entry) => onSelectSettingsSearchResult ? onSelectSettingsSearchResult(entry) : onOpenSettingsSection(entry.section)}
          >
            {settingsNavigation}
          </SettingsSearchNavigation>
        )}
      </aside>
    );
  }

  const firstPathByName = new Map<string, string>();
  const duplicateNames = new Set<string>();
  for (const project of projectItems) {
    const pathKey = normalizeProjectPathKey(project.path);
    if (!pathKey) continue;
    const name = projectDisplayName(project).toLowerCase();
    const firstPath = firstPathByName.get(name);
    if (!firstPath) firstPathByName.set(name, pathKey);
    else if (firstPath !== pathKey) duplicateNames.add(name);
  }

  function projectLocation(project: SidebarProjectItem, name: string) {
    if (!project.path || !duplicateNames.has(name.toLowerCase())) return undefined;
    const path = project.path.replace(/[\\/]+$/, "");
    const separator = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\"));
    // Preserve the separator for a filesystem root (for example C:\ or /).
    const rootSeparator = separator === 0 || (separator === 2 && path[1] === ":");
    const parentPath = separator < 0 ? path : path.slice(0, separator + Number(rootSeparator));
    return { path: project.path, parentPath };
  }

  return (
    <aside
      data-app-tooltip-placement="right"
      className={cn(
        "sidebar-scrollbar flex h-full min-w-0 flex-col overflow-y-auto border-r border-border/80 bg-sidebar px-2 py-3 max-md:[&_nav_button]:justify-center max-md:[&_nav_button]:px-0 max-md:[&_nav_span]:hidden",
        collapsed ? "items-stretch [&_nav_button]:justify-center [&_nav_button]:px-0 [&_nav_span]:hidden" : "md:px-3",
      )}
    >
      {!desktopWindow ? (
        <div className={cn("flex h-9 items-center gap-2 px-2", collapsed ? "justify-center" : "justify-between")}>
          <Bot className="h-4 w-4 shrink-0 text-primary" />
          {collapsed ? null : <div className="hidden min-w-0 flex-1 truncate text-sm font-semibold md:block">VRCForge</div>}
        </div>
      ) : null}

      <nav className={cn("space-y-0.5", !desktopWindow && "mt-4")}>
        <SidebarNavButton
          icon={<MessageSquare className="h-4 w-4 shrink-0" />}
          label={t("sidebar.tempChat")}
          collapsed={collapsed}
          active={temporaryChatActive}
          onClick={onNewTemporaryChat}
        />
        <SidebarNavButton icon={<FolderPlus className="h-4 w-4 shrink-0" />} label={t("sidebar.newProject")} collapsed={collapsed} onClick={onOpenProjectPicker} />
        <SidebarNavButton icon={<Shield className="h-4 w-4 shrink-0" />} label={t("sidebar.doctor")} collapsed={collapsed} active={activeView === "doctor"} onClick={onOpenDoctor} />
        <SidebarNavButton
          icon={<Wrench className="h-4 w-4 shrink-0" />}
          label={t("sidebar.skills")}
          collapsed={collapsed}
          semanticId="skills"
          active={activeView === "skills"}
          onClick={onOpenSkills}
        />
        <SidebarNavButton icon={<History className="h-4 w-4 shrink-0" />} label={t("checkpoint.checkpoints")} collapsed={collapsed} active={activeView === "checkpoints"} onClick={onOpenCheckpoints} />
      </nav>

      {collapsed || !projectGroups.general.length ? null : (
        <SidebarSection title={t("project.generalProject")} action={onResetProjectOrder ? (
          <button type="button" onClick={() => onResetProjectOrder(projectGroups.general.map((project) => projectKey(project)).filter(Boolean))} data-app-tooltip={t("sidebar.sortProjectsByLastUsed")} aria-label={t("sidebar.sortProjectsByLastUsed")} className="flex h-6 w-6 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground">
            <ListFilter className="h-3.5 w-3.5" />
          </button>
        ) : undefined}>
          <SidebarProjectList projects={projectGroups.general} activeProjectPath={activeProjectPath} pinnedProjectSet={pinnedProjectSet} onReorderProjects={onReorderProjects} renderProject={(project, index, dragHandle: DragHandleProps) => {
              const key = projectKey(project) || `project-${index}`;
              const name = projectDisplayName(project);
              const projectChats = chatSidebar.projectChatsByPath.get(normalizeProjectPathKey(key)) || [];
              const projectCollapsed = Boolean(collapsedProjects[key]);
              return (
                <div key={key} className="min-w-0">
                  <SidebarProject
                    name={name}
                    location={projectLocation(project, name)}
                    meta={project.editorVersion || project.unityVersion || (project.sources ?? []).join("+")}
                    active={activeView === "chat" && normalizeProjectPathKey(key) === normalizeProjectPathKey(activeProjectPath)}
                    collapsed={projectCollapsed}
                    hasChats={projectChats.length > 0}
                    unread={projectChats.some(hasUnreadProjectChat)}
                    pinned={pinnedProjectSet.has(normalizeProjectPathKey(key))}
                    renaming={renamingProjectPath === key}
                    renameDraft={projectRenameDraft}
                    onRenameChange={onProjectRenameChange}
                    onRenameCommit={onProjectRenameCommit}
                    onToggleCollapse={() => onToggleProjectCollapse(key)}
                    onClick={() => onSelectProject(key)}
                    onOpenMenu={(event) => onProjectMenu(key, event)}
                    onContextMenu={(event) => {
                      event.preventDefault();
                      onProjectMenu(key, event);
                    }}
                    dragHandle={dragHandle}
                  />
                  {projectCollapsed ? null : (
                    <SidebarChatList chats={projectChats} activeChatId={activeChatId} onReorderChats={reorderChats} onResetOrder={projectChats.some((chat) => manualChatIds.has(chat.id)) ? () => resetChatOrder(projectChats.map((chat) => chat.id)) : undefined} indent renderChat={(chat, dragHandle) => (
                      <SidebarChat
                        key={chat.id}
                        chatId={chat.id}
                        dragHandle={dragHandle}
                        title={displayTitle(chat.title)}
                        meta={chatSidebar.times.get(chat.id) || ""}
                        activity={chatSidebar.activityByChat.get(chat.id)}
                        active={activeView === "chat" && chat.id === activeChatId}
                        unread={hasUnreadChat(chat.id)}
                        unreadCount={backgroundGoalUnreadByChat[chat.id] || 0}
                        indent
                        pinned={chat.pinned}
                        renaming={renamingChatId === chat.id}
                        renameDraft={renameDraft}
                        onRenameChange={onChatRenameChange}
                        onRenameCommit={onChatRenameCommit}
                        onClick={() => onOpenChat(chat)}
                        onTogglePin={() => onTogglePinChat(chat.id)}
                        onDelete={() => onDeleteChat(chat.id)}
                        onContextMenu={(event) => {
                          event.preventDefault();
                          onChatMenu(chat.id, event);
                        }}
                      />
                    )} />
                  )}
                </div>
              );
            }} />
        </SidebarSection>
      )}

      {collapsed ? null : (
        <SidebarSection
          title={t("project.unityProject")}
          action={onResetProjectOrder ? (
            <div className="flex items-center gap-0.5">
              <button type="button" onClick={() => onResetProjectOrder(projectGroups.unity.map((project) => projectKey(project)).filter(Boolean))} data-app-tooltip={t("sidebar.sortProjectsByLastUsed")} aria-label={t("sidebar.sortProjectsByLastUsed")} className="flex h-6 w-6 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground">
                <ListFilter className="h-3.5 w-3.5" />
              </button>
              <button type="button" onClick={onRefreshProjects} disabled={!runtimeConnected || loadingProjects} data-app-tooltip={t("workspace.refreshStatus")} aria-label={t("workspace.refreshStatus")} className="flex h-6 w-6 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:pointer-events-none disabled:opacity-50">
                <RefreshCw className={cn("h-3.5 w-3.5", loadingProjects && "animate-spin")} />
              </button>
            </div>
          ) : (
            <button type="button" onClick={onRefreshProjects} disabled={!runtimeConnected || loadingProjects} data-app-tooltip={t("workspace.refreshStatus")} aria-label={t("workspace.refreshStatus")} className="flex h-6 w-6 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:pointer-events-none disabled:opacity-50">
              <RefreshCw className={cn("h-3.5 w-3.5", loadingProjects && "animate-spin")} />
            </button>
          )}
        >
          {projectGroups.unity.length > 0 ? (
            <SidebarProjectList projects={projectGroups.unity} activeProjectPath={activeProjectPath} pinnedProjectSet={pinnedProjectSet} onReorderProjects={onReorderProjects} renderProject={(project, index, dragHandle: DragHandleProps) => {
              const key = projectKey(project) || `project-unity-${index}`;
              const name = projectDisplayName(project);
              const projectChats = chatSidebar.projectChatsByPath.get(normalizeProjectPathKey(key)) || [];
              const projectCollapsed = Boolean(collapsedProjects[key]);
              return (
                <div key={key} className="min-w-0">
                  <SidebarProject
                    name={name}
                    location={projectLocation(project, name)}
                    meta={project.editorVersion || project.unityVersion || (project.sources ?? []).join("+")}
                    active={activeView === "chat" && normalizeProjectPathKey(key) === normalizeProjectPathKey(activeProjectPath)}
                    collapsed={projectCollapsed}
                    hasChats={projectChats.length > 0}
                    unread={projectChats.some(hasUnreadProjectChat)}
                    pinned={pinnedProjectSet.has(normalizeProjectPathKey(key))}
                    renaming={renamingProjectPath === key}
                    renameDraft={projectRenameDraft}
                    onRenameChange={onProjectRenameChange}
                    onRenameCommit={onProjectRenameCommit}
                    onToggleCollapse={() => onToggleProjectCollapse(key)}
                    onClick={() => onSelectProject(key)}
                    onOpenMenu={(event) => onProjectMenu(key, event)}
                    onContextMenu={(event) => {
                      event.preventDefault();
                      onProjectMenu(key, event);
                    }}
                    dragHandle={dragHandle}
                  />
                  {projectCollapsed ? null : (
                    <SidebarChatList chats={projectChats} activeChatId={activeChatId} onReorderChats={reorderChats} onResetOrder={projectChats.some((chat) => manualChatIds.has(chat.id)) ? () => resetChatOrder(projectChats.map((chat) => chat.id)) : undefined} indent renderChat={(chat, dragHandle) => (
                      <SidebarChat
                        key={chat.id}
                        chatId={chat.id}
                        dragHandle={dragHandle}
                        title={displayTitle(chat.title)}
                        meta={chatSidebar.times.get(chat.id) || ""}
                        activity={chatSidebar.activityByChat.get(chat.id)}
                        active={activeView === "chat" && chat.id === activeChatId}
                        unread={hasUnreadChat(chat.id)}
                        unreadCount={backgroundGoalUnreadByChat[chat.id] || 0}
                        indent
                        pinned={chat.pinned}
                        renaming={renamingChatId === chat.id}
                        renameDraft={renameDraft}
                        onRenameChange={onChatRenameChange}
                        onRenameCommit={onChatRenameCommit}
                        onClick={() => onOpenChat(chat)}
                        onTogglePin={() => onTogglePinChat(chat.id)}
                        onDelete={() => onDeleteChat(chat.id)}
                        onContextMenu={(event) => {
                          event.preventDefault();
                          onChatMenu(chat.id, event);
                        }}
                      />
                    )} />
                  )}
                </div>
              );
            }} />
          ) : projectItems.length === 0 ? (
            <SidebarProject name={emptyProjectState?.name || t("agent.emptyProjectState.noUnityProject")} meta={emptyProjectState?.meta} active />
          ) : null}
        </SidebarSection>
      )}

      {collapsed ? null : (
        <SidebarSection title={t("sidebar.chats")} collapsed={temporaryChatsCollapsed} onToggleCollapse={() => onToggleProjectCollapse(TEMP_CHATS_COLLAPSE_KEY)}>
          {chatSidebar.temporaryChats.length > 0 ? (
            <SidebarChatList chats={chatSidebar.temporaryChats} activeChatId={activeChatId} onReorderChats={reorderChats} onResetOrder={chatSidebar.temporaryChats.some((chat) => manualChatIds.has(chat.id)) ? () => resetChatOrder(chatSidebar.temporaryChats.map((chat) => chat.id)) : undefined} renderChat={(chat, dragHandle) => (
              <SidebarChat
                key={chat.id}
                chatId={chat.id}
                dragHandle={dragHandle}
                title={displayTitle(chat.title)}
                meta={chatSidebar.times.get(chat.id) || ""}
                activity={chatSidebar.activityByChat.get(chat.id)}
                active={activeView === "chat" && chat.id === activeChatId}
                unread={hasUnreadChat(chat.id)}
                unreadCount={backgroundGoalUnreadByChat[chat.id] || 0}
                pinned={chat.pinned}
                renaming={renamingChatId === chat.id}
                renameDraft={renameDraft}
                onRenameChange={onChatRenameChange}
                onRenameCommit={onChatRenameCommit}
                onClick={() => onOpenChat(chat)}
                onTogglePin={() => onTogglePinChat(chat.id)}
                onDelete={() => onDeleteChat(chat.id)}
                onContextMenu={(event) => {
                  event.preventDefault();
                  onChatMenu(chat.id, event);
                }}
              />
            )} />
          ) : (
            <div className="px-3 py-1 text-xs text-muted-foreground/70">{t("sidebar.noTempChats")}</div>
          )}
        </SidebarSection>
      )}

      {collapsed ? null : chatSidebar.testChats.length > 0 ? (
        <SidebarSection title={t("sidebar.testChats")}>
          <SidebarChatList chats={chatSidebar.testChats} activeChatId={activeChatId} onReorderChats={reorderChats} onResetOrder={chatSidebar.testChats.some((chat) => manualChatIds.has(chat.id)) ? () => resetChatOrder(chatSidebar.testChats.map((chat) => chat.id)) : undefined} renderChat={(chat, dragHandle) => (
            <SidebarChat
              key={chat.id}
              chatId={chat.id}
              dragHandle={dragHandle}
              title={displayTitle(chat.title)}
              meta={chatSidebar.times.get(chat.id) || ""}
              activity={chatSidebar.activityByChat.get(chat.id)}
              active={activeView === "chat" && chat.id === activeChatId}
              unread={hasUnreadChat(chat.id)}
              unreadCount={backgroundGoalUnreadByChat[chat.id] || 0}
              pinned={chat.pinned}
              renaming={renamingChatId === chat.id}
              renameDraft={renameDraft}
              onRenameChange={onChatRenameChange}
              onRenameCommit={onChatRenameCommit}
              onClick={() => onOpenChat(chat)}
              onTogglePin={() => onTogglePinChat(chat.id)}
              onDelete={() => onDeleteChat(chat.id)}
              onContextMenu={(event) => {
                event.preventDefault();
                onChatMenu(chat.id, event);
              }}
            />
          )} />
        </SidebarSection>
      ) : null}

      <div className="mt-auto">
        <button
          onClick={onOpenSettings}
          aria-label={t("sidebar.settings")}
          data-app-tooltip={collapsed ? t("sidebar.settings") : undefined}
          className={cn(
            "flex h-9 w-full min-w-0 items-center justify-center gap-2.5 rounded-md px-0 text-left text-sm transition-colors md:justify-start md:px-2.5",
            "text-muted-foreground hover:bg-muted hover:text-foreground",
          )}
        >
          <Settings className="h-4 w-4 shrink-0" />
          {collapsed ? null : <span className="hidden truncate md:inline">{t("sidebar.settings")}</span>}
        </button>
      </div>
    </aside>
  );
}

function SidebarNavButton({
  icon,
  label,
  collapsed = false,
  semanticId,
  active = false,
  onClick,
}: {
  icon: ReactNode;
  label: string;
  collapsed?: boolean;
  semanticId?: string;
  active?: boolean;
  onClick: () => void;
}) {
  return (
    <button
      onClick={onClick}
      data-vrcforge-sidebar-nav={semanticId}
      aria-label={label}
      aria-current={active ? "page" : undefined}
      data-app-tooltip={collapsed ? label : undefined}
      className={cn(
        "flex h-9 w-full min-w-0 items-center gap-2.5 rounded-md px-2.5 text-left text-sm transition-colors",
        active ? "bg-muted text-foreground" : "text-muted-foreground hover:bg-muted hover:text-foreground",
      )}
    >
      {icon}
      <span className="truncate">{label}</span>
    </button>
  );
}
