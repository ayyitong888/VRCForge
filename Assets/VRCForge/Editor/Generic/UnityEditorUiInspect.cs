using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using UnityEngine.UIElements;
using VRCForge.Core.MCP;

namespace VRCForge.Editor.Generic
{
    /// <summary>
    /// Read-only UI Toolkit and IMGUI-host geometry inspector for live Unity Editor surfaces.
    /// Reports panel worldBound, per-view pixelsPerPoint, screen points, and container-relative
    /// pixel coordinates without mutating Editor state or invoking UI callbacks.
    /// </summary>
    [VRCForgeCommand(toolId: "vrc_inspect_editor_ui",
        Summary = "when-to-use: inspect visible UI Toolkit elements, main Toolbar controls, DockArea panel tabs, SceneView overlays, UI Toolkit popups/dropdowns, and IMGUIContainer host bounds in the live Unity Editor before pixel clicking. when-NOT-to-use: do not mutate Editor state, invoke callbacks, or inspect native OS dialogs (use the native dialog inspector). Negative example: do not call this to edit Inspector fields or click buttons directly.",
        Access = VRCForgeCommandAccess.ReadOnly, Category = "editor")]
    public static class UnityEditorUiInspect
    {
        public sealed class Parameters
        {
            [VRCForgeInput("Optional case-insensitive substring filter on surface/window title.", IsRequired = false)]
            public string windowTitle { get; set; }

            [VRCForgeInput("Optional case-insensitive substring filter on surface/window type name (e.g. SceneView, Toolbar, DockArea).", IsRequired = false)]
            public string windowType { get; set; }

            [VRCForgeInput("Optional case-insensitive substring filter on element name, text, tooltip, type, role, or USS classes.", IsRequired = false)]
            public string search { get; set; }

            [VRCForgeInput("Include Toolbar, AppStatusBar, and DockArea tab headers in addition to EditorWindows; defaults to true.", IsRequired = false)]
            public bool? includeToolbar { get; set; }

            [VRCForgeInput("Include hidden or zero-sized elements; defaults to false.", IsRequired = false)]
            public bool? includeHidden { get; set; }

            [VRCForgeInput("Include non-interactive layout/label elements; defaults to false.", IsRequired = false)]
            public bool? includeNonInteractive { get; set; }

            [VRCForgeInput("Maximum VisualElement tree depth to walk (1..64); defaults to 24.", IsRequired = false)]
            public int? maxDepth { get; set; }

            [VRCForgeInput("Zero-based item page offset; defaults to 0.", IsRequired = false)]
            public int? offset { get; set; }

            [VRCForgeInput("Maximum items per page (1..500); defaults to 150.", IsRequired = false)]
            public int? limit { get; set; }
        }

        private const int DefaultLimit = 150;
        private const int MaximumLimit = 500;
        private const int DefaultMaxDepth = 24;
        private const int MaximumMaxDepth = 64;
        private const float DefaultTabStripHeightPt = 19.33f;
        private const BindingFlags InstanceFlags = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance;

        private static readonly Type GuiViewType = typeof(EditorWindow).Assembly.GetType("UnityEditor.GUIView");
        private static readonly Type HostViewType = typeof(EditorWindow).Assembly.GetType("UnityEditor.HostView");
        private static readonly Type DockAreaType = typeof(EditorWindow).Assembly.GetType("UnityEditor.DockArea");
        private static readonly Type ToolbarType = typeof(EditorWindow).Assembly.GetType("UnityEditor.Toolbar");
        private static readonly Type ContainerWindowType = typeof(EditorWindow).Assembly.GetType("UnityEditor.ContainerWindow");

        private static readonly PropertyInfo GuiViewWindowProp = GuiViewType?.GetProperty("window", InstanceFlags);
        private static readonly PropertyInfo GuiViewScreenPositionProp = GuiViewType?.GetProperty("screenPosition", InstanceFlags);
        private static readonly PropertyInfo GuiViewVisualTreeProp = GuiViewType?.GetProperty("visualTree", InstanceFlags);
        private static readonly PropertyInfo GuiViewWindowBackendProp = GuiViewType?.GetProperty("windowBackend", InstanceFlags);
        private static readonly PropertyInfo HostViewActualViewProp = HostViewType?.GetProperty("actualView", InstanceFlags);
        private static readonly FieldInfo DockAreaPanesField = DockAreaType?.GetField("m_Panes", InstanceFlags);
        private static readonly PropertyInfo DockAreaSelectedProp = DockAreaType?.GetProperty("selected", InstanceFlags);
        private static readonly FieldInfo DockAreaSelectedField = DockAreaType?.GetField("m_Selected", InstanceFlags);
        private static readonly FieldInfo EditorWindowParentField = typeof(EditorWindow).GetField("m_Parent", InstanceFlags);
        private static readonly PropertyInfo ContainerWindowPositionProp = ContainerWindowType?.GetProperty("position", InstanceFlags);
        private static readonly PropertyInfo ContainerWindowShowModeProp = ContainerWindowType?.GetProperty("showMode", InstanceFlags);

        public static object HandleCommand(JObject @params)
        {
            @params = @params ?? new JObject();
            var windowTitleFilter = (@params.Value<string>("windowTitle") ?? string.Empty).Trim();
            var windowTypeFilter = (@params.Value<string>("windowType") ?? string.Empty).Trim();
            var searchFilter = (@params.Value<string>("search") ?? string.Empty).Trim();
            var includeToolbar = @params.Value<bool?>("includeToolbar") ?? true;
            var includeHidden = @params.Value<bool?>("includeHidden") ?? false;
            var includeNonInteractive = @params.Value<bool?>("includeNonInteractive") ?? false;
            var maxDepth = Math.Max(1, Math.Min(MaximumMaxDepth, @params.Value<int?>("maxDepth") ?? DefaultMaxDepth));
            var offset = Math.Max(0, @params.Value<int?>("offset") ?? 0);
            var limit = Math.Max(1, Math.Min(MaximumLimit, @params.Value<int?>("limit") ?? DefaultLimit));

            var surfaces = new JArray();
            var items = new List<JObject>();
            var visitedTrees = new HashSet<VisualElement>();

            if (includeToolbar && GuiViewType != null)
            {
                var guiViews = Resources.FindObjectsOfTypeAll(GuiViewType)
                    .Where(item => item != null)
                    .OrderBy(item => item.GetType().FullName ?? item.GetType().Name, StringComparer.Ordinal)
                    .ThenBy(item => item.GetInstanceID())
                    .ToArray();

                foreach (var guiView in guiViews)
                {
                    var viewType = guiView.GetType();
                    var isHostView = HostViewType != null && HostViewType.IsInstanceOfType(guiView);
                    if (isHostView)
                    {
                        if (DockAreaType != null && DockAreaType.IsInstanceOfType(guiView))
                        {
                            CollectDockTabs(
                                guiView,
                                windowTitleFilter,
                                windowTypeFilter,
                                searchFilter,
                                includeHidden,
                                surfaces,
                                items);
                        }
                        continue;
                    }

                    var visualTree = ResolveGuiViewVisualTree(guiView);
                    if (visualTree == null || !visitedTrees.Add(visualTree))
                    {
                        continue;
                    }

                    var container = GetPropertyValue(guiView, GuiViewWindowProp);
                    var containerRectPt = ResolveContainerWindowRect(container);
                    var viewScreenRectPt = ResolveRectProperty(guiView, GuiViewScreenPositionProp, containerRectPt);
                    if (!IsFinitePositive(viewScreenRectPt) && !includeHidden)
                    {
                        continue;
                    }

                    var isToolbar = ToolbarType != null && ToolbarType.IsInstanceOfType(guiView);
                    var surfaceKind = isToolbar ? "toolbar" : "gui_view";
                    var surfaceTitle = isToolbar ? "Main Toolbar" : viewType.Name;
                    var surfaceType = viewType.FullName ?? viewType.Name;
                    if (!MatchesSurfaceFilter(surfaceTitle, surfaceType, windowTitleFilter, windowTypeFilter))
                    {
                        continue;
                    }

                    var surfaceIndex = surfaces.Count;
                    var pixelsPerPoint = ResolvePixelsPerPoint(visualTree);
                    surfaces.Add(BuildSurfaceSummary(
                        surfaceIndex,
                        surfaceKind,
                        surfaceTitle,
                        surfaceType,
                        guiView.GetInstanceID(),
                        viewScreenRectPt,
                        containerRectPt,
                        pixelsPerPoint,
                        ResolveShowMode(container),
                        true));

                    WalkElement(
                        visualTree,
                        surfaceIndex,
                        surfaceKind,
                        surfaceTitle,
                        surfaceType,
                        viewScreenRectPt,
                        containerRectPt,
                        searchFilter,
                        includeHidden,
                        includeNonInteractive,
                        maxDepth,
                        0,
                        viewType.Name,
                        items);
                }
            }

            var windows = Resources.FindObjectsOfTypeAll<EditorWindow>()
                .Where(window => window != null)
                .OrderBy(window => window.titleContent == null ? string.Empty : (window.titleContent.text ?? string.Empty), StringComparer.Ordinal)
                .ThenBy(window => window.GetType().FullName ?? window.GetType().Name, StringComparer.Ordinal)
                .ThenBy(window => window.GetInstanceID())
                .ToArray();
            var allWindowRoots = new HashSet<VisualElement>(
                windows.Select(w => w.rootVisualElement).Where(r => r != null));

            foreach (var window in windows)
            {
                var root = window.rootVisualElement;
                if (root == null || !visitedTrees.Add(root))
                {
                    continue;
                }

                var parentView = EditorWindowParentField?.GetValue(window);
                if (!includeHidden && parentView != null && HostViewType != null && HostViewType.IsInstanceOfType(parentView))
                {
                    var actualView = GetPropertyValue(parentView, HostViewActualViewProp) as EditorWindow;
                    if (actualView != null && actualView != window)
                    {
                        continue;
                    }
                }

                var surfaceTitle = window.titleContent == null ? string.Empty : (window.titleContent.text ?? string.Empty);
                var surfaceType = window.GetType().FullName ?? window.GetType().Name;
                if (!MatchesSurfaceFilter(surfaceTitle, surfaceType, windowTitleFilter, windowTypeFilter))
                {
                    continue;
                }

                var windowPosPt = window.position;
                var container = parentView != null ? GetPropertyValue(parentView, GuiViewWindowProp) : null;
                var containerRectPt = ResolveContainerWindowRect(container);
                if (!IsFinitePositive(containerRectPt))
                {
                    containerRectPt = windowPosPt;
                }
                if (!IsFinitePositive(windowPosPt) && !includeHidden)
                {
                    continue;
                }

                var showMode = ResolveShowMode(container);
                var isPopup = !window.docked && (showMode != 0 && showMode != 4 ||
                    surfaceType.IndexOf("Popup", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    surfaceType.IndexOf("Dropdown", StringComparison.OrdinalIgnoreCase) >= 0);
                var surfaceKind = isPopup ? "popup" : "editor_window";
                var surfaceIndex = surfaces.Count;
                var pixelsPerPoint = ResolvePixelsPerPoint(root);

                surfaces.Add(BuildSurfaceSummary(
                    surfaceIndex,
                    surfaceKind,
                    surfaceTitle,
                    surfaceType,
                    window.GetInstanceID(),
                    windowPosPt,
                    containerRectPt,
                    pixelsPerPoint,
                    showMode,
                    window.hasFocus));

                var beforeCount = items.Count;
                WalkElement(
                    root,
                    surfaceIndex,
                    surfaceKind,
                    surfaceTitle,
                    surfaceType,
                    windowPosPt,
                    containerRectPt,
                    searchFilter,
                    includeHidden,
                    includeNonInteractive,
                    maxDepth,
                    0,
                    window.GetType().Name,
                    items);

                var hasImguiHost = false;
                for (var idx = beforeCount; idx < items.Count; idx++)
                {
                    if ((bool?)items[idx]["isImguiHost"] == true)
                    {
                        hasImguiHost = true;
                        break;
                    }
                }
                if (!hasImguiHost && parentView != null)
                {
                    var hostTree = ResolveGuiViewVisualTree(parentView);
                    if (hostTree != null && hostTree != root)
                    {
                        var hostRectPt = ResolveRectProperty(parentView, GuiViewScreenPositionProp, windowPosPt);
                        WalkHostImguiContainers(
                            hostTree,
                            allWindowRoots,
                            surfaceIndex,
                            surfaceKind,
                            surfaceTitle,
                            surfaceType,
                            hostRectPt,
                            containerRectPt,
                            searchFilter,
                            includeHidden,
                            maxDepth,
                            0,
                            window.GetType().Name + "/Host",
                            items);
                    }
                }
            }

            var page = items.Skip(offset).Take(limit).ToList();
            var hasMore = offset + page.Count < items.Count;
            var payload = new JObject
            {
                ["schema"] = "vrcforge.unity_editor_ui.v1",
                ["unityPid"] = Process.GetCurrentProcess().Id,
                ["fallbackPixelsPerPoint"] = EditorGUIUtility.pixelsPerPoint,
                ["surfaces"] = surfaces,
                ["surfaceCount"] = surfaces.Count,
                ["total"] = items.Count,
                ["offset"] = offset,
                ["limit"] = limit,
                ["hasMore"] = hasMore,
                ["truncated"] = hasMore,
                ["items"] = new JArray(page),
            };
            if (hasMore)
            {
                payload["nextOffset"] = offset + page.Count;
            }
            return VRCForgeToolResult.Completed("Unity Editor UI Toolkit elements inspected (read-only).", payload);
        }

        private static void CollectDockTabs(
            UnityEngine.Object dockArea,
            string windowTitleFilter,
            string windowTypeFilter,
            string searchFilter,
            bool includeHidden,
            JArray surfaces,
            List<JObject> items)
        {
            var panes = DockAreaPanesField?.GetValue(dockArea) as IList;
            if (panes == null || panes.Count == 0)
            {
                return;
            }

            var dockRectPt = ResolveRectProperty(dockArea, GuiViewScreenPositionProp, Rect.zero);
            if (!IsFinitePositive(dockRectPt) && !includeHidden)
            {
                return;
            }

            var container = GetPropertyValue(dockArea, GuiViewWindowProp);
            var containerRectPt = ResolveContainerWindowRect(container);
            if (!IsFinitePositive(containerRectPt))
            {
                containerRectPt = dockRectPt;
            }

            var selectedIndex = 0;
            if (DockAreaSelectedProp != null)
            {
                var raw = GetPropertyValue(dockArea, DockAreaSelectedProp);
                if (raw is int idx) selectedIndex = idx;
            }
            else if (DockAreaSelectedField != null)
            {
                var raw = DockAreaSelectedField.GetValue(dockArea);
                if (raw is int idx) selectedIndex = idx;
            }

            var dockSurfaceTitle = "DockArea";
            var dockSurfaceType = dockArea.GetType().FullName ?? dockArea.GetType().Name;
            var pixelsPerPoint = EditorGUIUtility.pixelsPerPoint > 0f ? EditorGUIUtility.pixelsPerPoint : 1f;
            var surfaceIndex = -1;

            var paneCount = panes.Count;
            var tabWidth = Math.Min(130f, Math.Max(40f, (dockRectPt.width - 36f) / Math.Max(1, paneCount)));
            for (var i = 0; i < paneCount; i++)
            {
                var pane = panes[i] as EditorWindow;
                if (pane == null)
                {
                    continue;
                }
                var tabTitle = pane.titleContent == null ? pane.GetType().Name : (pane.titleContent.text ?? pane.GetType().Name);
                var paneType = pane.GetType().FullName ?? pane.GetType().Name;
                if (!MatchesSurfaceFilter(tabTitle, dockSurfaceType, windowTitleFilter, windowTypeFilter) &&
                    !MatchesSurfaceFilter(dockSurfaceTitle, paneType, windowTitleFilter, windowTypeFilter))
                {
                    continue;
                }

                var tabRectPt = new Rect(
                    dockRectPt.x + i * tabWidth,
                    dockRectPt.y,
                    tabWidth,
                    DefaultTabStripHeightPt);

                if (surfaceIndex < 0)
                {
                    surfaceIndex = surfaces.Count;
                    surfaces.Add(BuildSurfaceSummary(
                        surfaceIndex,
                        "dock_tabs",
                        dockSurfaceTitle,
                        dockSurfaceType,
                        dockArea.GetInstanceID(),
                        dockRectPt,
                        containerRectPt,
                        pixelsPerPoint,
                        ResolveShowMode(container),
                        true));
                }

                var item = new JObject
                {
                    ["surfaceIndex"] = surfaceIndex,
                    ["surfaceKind"] = "dock_tabs",
                    ["surfaceTitle"] = dockSurfaceTitle,
                    ["surfaceType"] = dockSurfaceType,
                    ["type"] = "DockTab",
                    ["typeFullName"] = paneType,
                    ["role"] = "tab",
                    ["isImguiHost"] = false,
                    ["name"] = pane.GetType().Name,
                    ["text"] = tabTitle,
                    ["tooltip"] = pane.titleContent == null ? string.Empty : (pane.titleContent.tooltip ?? string.Empty),
                    ["classes"] = new JArray(),
                    ["enabled"] = true,
                    ["visible"] = true,
                    ["selected"] = i == selectedIndex,
                    ["focusable"] = true,
                    ["depth"] = 0,
                    ["path"] = "DockArea/Tab[" + i + "]",
                    ["pixelsPerPoint"] = pixelsPerPoint,
                    ["worldBound"] = RectToJson(new Rect(i * tabWidth, 0f, tabWidth, DefaultTabStripHeightPt)),
                    ["screenRectPt"] = RectToJson(tabRectPt),
                    ["containerWindowRectPt"] = RectToJson(containerRectPt),
                    ["windowPixelRect"] = ComputeWindowPixelRect(tabRectPt, containerRectPt, pixelsPerPoint),
                };

                if (MatchesSearch(item, searchFilter))
                {
                    items.Add(item);
                }
            }
        }

        private static void WalkHostImguiContainers(
            VisualElement element,
            HashSet<VisualElement> stopRoots,
            int surfaceIndex,
            string surfaceKind,
            string surfaceTitle,
            string surfaceType,
            Rect hostOriginRectPt,
            Rect containerRectPt,
            string searchFilter,
            bool includeHidden,
            int maxDepth,
            int depth,
            string path,
            List<JObject> items)
        {
            if (element == null || depth > maxDepth || stopRoots.Contains(element))
            {
                return;
            }
            if (element is IMGUIContainer)
            {
                var worldBound = element.worldBound;
                var isDisplayed = true;
                try { isDisplayed = element.resolvedStyle.display != DisplayStyle.None; } catch { }
                if (IsFinitePositive(worldBound) && (includeHidden || (element.visible && isDisplayed)))
                {
                    var pixelsPerPoint = ResolvePixelsPerPoint(element);
                    var screenRectPt = new Rect(
                        hostOriginRectPt.x + worldBound.x,
                        hostOriginRectPt.y + worldBound.y,
                        worldBound.width,
                        worldBound.height);
                    var item = new JObject
                    {
                        ["surfaceIndex"] = surfaceIndex,
                        ["surfaceKind"] = surfaceKind,
                        ["surfaceTitle"] = surfaceTitle,
                        ["surfaceType"] = surfaceType,
                        ["type"] = element.GetType().Name,
                        ["typeFullName"] = element.GetType().FullName ?? element.GetType().Name,
                        ["role"] = "imgui-host",
                        ["isImguiHost"] = true,
                        ["name"] = element.name ?? string.Empty,
                        ["text"] = string.Empty,
                        ["tooltip"] = element.tooltip ?? string.Empty,
                        ["classes"] = ExtractClasses(element),
                        ["enabled"] = element.enabledInHierarchy,
                        ["visible"] = element.visible && isDisplayed,
                        ["focusable"] = element.focusable,
                        ["depth"] = depth,
                        ["path"] = path,
                        ["pixelsPerPoint"] = pixelsPerPoint,
                        ["worldBound"] = RectToJson(worldBound),
                        ["screenRectPt"] = RectToJson(screenRectPt),
                        ["containerWindowRectPt"] = RectToJson(containerRectPt),
                        ["windowPixelRect"] = ComputeWindowPixelRect(screenRectPt, containerRectPt, pixelsPerPoint),
                    };
                    if (MatchesSearch(item, searchFilter))
                    {
                        items.Add(item);
                    }
                }
            }
            if (depth >= maxDepth)
            {
                return;
            }
            var childCount = element.hierarchy.childCount;
            for (var i = 0; i < childCount; i++)
            {
                var child = element.hierarchy[i];
                if (child == null) continue;
                WalkHostImguiContainers(
                    child, stopRoots, surfaceIndex, surfaceKind, surfaceTitle, surfaceType,
                    hostOriginRectPt, containerRectPt, searchFilter, includeHidden, maxDepth,
                    depth + 1, path + "/" + child.GetType().Name, items);
            }
        }

        private static void WalkElement(
            VisualElement element,
            int surfaceIndex,
            string surfaceKind,
            string surfaceTitle,
            string surfaceType,
            Rect surfaceOriginRectPt,
            Rect containerRectPt,
            string searchFilter,
            bool includeHidden,
            bool includeNonInteractive,
            int maxDepth,
            int depth,
            string path,
            List<JObject> items)
        {
            if (element == null || depth > maxDepth)
            {
                return;
            }

            var isDisplayed = true;
            try
            {
                isDisplayed = element.resolvedStyle.display != DisplayStyle.None;
            }
            catch
            {
                isDisplayed = true;
            }

            if (!includeHidden && (!element.visible || !isDisplayed))
            {
                return;
            }

            var worldBound = element.worldBound;
            var hasBounds = IsFinitePositive(worldBound);
            if (!includeHidden && !hasBounds && depth > 0)
            {
                // Keep walking children only if container itself might still clip? Usually DisplayStyle.None was already pruned.
            }

            var type = element.GetType();
            var isImguiHost = element is IMGUIContainer;
            var role = ClassifyRole(element, type, isImguiHost);
            var text = ExtractText(element, type);
            var tooltip = element.tooltip ?? string.Empty;
            var elementName = element.name ?? string.Empty;
            var classes = ExtractClasses(element);
            var enabled = element.enabledInHierarchy;
            var focusable = element.focusable;
            var isInteractive = isImguiHost || IsInteractiveElement(element, role, text, tooltip, elementName, focusable);

            if (hasBounds && (includeHidden || element.visible) && (includeNonInteractive || isInteractive))
            {
                var pixelsPerPoint = ResolvePixelsPerPoint(element);
                var screenRectPt = new Rect(
                    surfaceOriginRectPt.x + worldBound.x,
                    surfaceOriginRectPt.y + worldBound.y,
                    worldBound.width,
                    worldBound.height);

                var item = new JObject
                {
                    ["surfaceIndex"] = surfaceIndex,
                    ["surfaceKind"] = surfaceKind,
                    ["surfaceTitle"] = surfaceTitle,
                    ["surfaceType"] = surfaceType,
                    ["type"] = type.Name,
                    ["typeFullName"] = type.FullName ?? type.Name,
                    ["role"] = role,
                    ["isImguiHost"] = isImguiHost,
                    ["name"] = elementName,
                    ["text"] = text,
                    ["tooltip"] = tooltip,
                    ["classes"] = classes,
                    ["enabled"] = enabled,
                    ["visible"] = element.visible && isDisplayed,
                    ["focusable"] = focusable,
                    ["depth"] = depth,
                    ["path"] = path,
                    ["pixelsPerPoint"] = pixelsPerPoint,
                    ["worldBound"] = RectToJson(worldBound),
                    ["screenRectPt"] = RectToJson(screenRectPt),
                    ["containerWindowRectPt"] = RectToJson(containerRectPt),
                    ["windowPixelRect"] = ComputeWindowPixelRect(screenRectPt, containerRectPt, pixelsPerPoint),
                };

                if (MatchesSearch(item, searchFilter))
                {
                    items.Add(item);
                }
            }

            if (depth >= maxDepth)
            {
                return;
            }

            var childCount = element.hierarchy.childCount;
            for (var i = 0; i < childCount; i++)
            {
                var child = element.hierarchy[i];
                if (child == null)
                {
                    continue;
                }
                var segment = child.GetType().Name;
                if (!string.IsNullOrEmpty(child.name))
                {
                    segment += "#" + child.name;
                }
                else
                {
                    segment += "[" + i + "]";
                }
                WalkElement(
                    child,
                    surfaceIndex,
                    surfaceKind,
                    surfaceTitle,
                    surfaceType,
                    surfaceOriginRectPt,
                    containerRectPt,
                    searchFilter,
                    includeHidden,
                    includeNonInteractive,
                    maxDepth,
                    depth + 1,
                    path + "/" + segment,
                    items);
            }
        }

        private static string ClassifyRole(VisualElement element, Type type, bool isImguiHost)
        {
            if (isImguiHost)
            {
                return "imgui-host";
            }
            var typeName = type.Name;
            if (typeName.IndexOf("Dropdown", StringComparison.OrdinalIgnoreCase) >= 0 ||
                typeName.IndexOf("Popup", StringComparison.OrdinalIgnoreCase) >= 0 ||
                typeName.IndexOf("ToolbarMenu", StringComparison.OrdinalIgnoreCase) >= 0)
            {
                return "dropdown";
            }
            if (typeName.IndexOf("Toggle", StringComparison.OrdinalIgnoreCase) >= 0)
            {
                return "toggle";
            }
            if (typeName.IndexOf("Foldout", StringComparison.OrdinalIgnoreCase) >= 0)
            {
                return "foldout";
            }
            if (typeName.IndexOf("Button", StringComparison.OrdinalIgnoreCase) >= 0)
            {
                return "button";
            }
            if (typeName.IndexOf("Slider", StringComparison.OrdinalIgnoreCase) >= 0)
            {
                return "slider";
            }
            if (typeName.IndexOf("Field", StringComparison.OrdinalIgnoreCase) >= 0)
            {
                return "field";
            }
            if (typeName.IndexOf("Overlay", StringComparison.OrdinalIgnoreCase) >= 0)
            {
                return "overlay";
            }
            if (typeName.IndexOf("Tab", StringComparison.OrdinalIgnoreCase) >= 0)
            {
                return "tab";
            }
            if (element is TextElement)
            {
                return "text";
            }
            return "element";
        }

        private static bool IsInteractiveElement(
            VisualElement element,
            string role,
            string text,
            string tooltip,
            string name,
            bool focusable)
        {
            if (role == "button" || role == "toggle" || role == "dropdown" ||
                role == "field" || role == "foldout" || role == "slider" ||
                role == "overlay" || role == "tab")
            {
                return true;
            }
            if (focusable)
            {
                return true;
            }
            if (element.pickingMode == PickingMode.Position &&
                (!string.IsNullOrWhiteSpace(text) || !string.IsNullOrWhiteSpace(tooltip) || !string.IsNullOrWhiteSpace(name)))
            {
                var typeName = element.GetType().Name;
                if (typeName != "VisualElement" && typeName != "TemplateContainer" && typeName != "ScrollView")
                {
                    return true;
                }
            }
            return false;
        }

        private static string ExtractText(VisualElement element, Type type)
        {
            if (element is TextElement textElement && !string.IsNullOrEmpty(textElement.text))
            {
                return textElement.text;
            }
            var textProp = type.GetProperty("text", InstanceFlags);
            if (textProp != null && textProp.PropertyType == typeof(string))
            {
                var value = GetPropertyValue(element, textProp) as string;
                if (!string.IsNullOrEmpty(value))
                {
                    return value;
                }
            }
            var labelProp = type.GetProperty("label", InstanceFlags);
            if (labelProp != null && labelProp.PropertyType == typeof(string))
            {
                var value = GetPropertyValue(element, labelProp) as string;
                if (!string.IsNullOrEmpty(value))
                {
                    return value;
                }
            }
            return string.Empty;
        }

        private static JArray ExtractClasses(VisualElement element)
        {
            var array = new JArray();
            try
            {
                foreach (var className in element.GetClasses().Take(6))
                {
                    if (!string.IsNullOrEmpty(className))
                    {
                        array.Add(className);
                    }
                }
            }
            catch
            {
            }
            return array;
        }

        private static VisualElement ResolveGuiViewVisualTree(object guiView)
        {
            var direct = GetPropertyValue(guiView, GuiViewVisualTreeProp) as VisualElement;
            if (direct != null)
            {
                return direct;
            }
            var backend = GetPropertyValue(guiView, GuiViewWindowBackendProp);
            if (backend != null)
            {
                var prop = backend.GetType().GetProperty("visualTree", InstanceFlags);
                return GetPropertyValue(backend, prop) as VisualElement;
            }
            return null;
        }

        private static float ResolvePixelsPerPoint(VisualElement element)
        {
            if (element != null && element.panel != null)
            {
                var panel = element.panel;
                var prop = panel.GetType().GetProperty("scaledPixelsPerPoint", InstanceFlags);
                var raw = GetPropertyValue(panel, prop);
                if (raw is float scaled && !float.IsNaN(scaled) && !float.IsInfinity(scaled) && scaled > 0f)
                {
                    return scaled;
                }
            }
            var fallback = EditorGUIUtility.pixelsPerPoint;
            return !float.IsNaN(fallback) && !float.IsInfinity(fallback) && fallback > 0f ? fallback : 1f;
        }

        private static Rect ResolveContainerWindowRect(object containerWindow)
        {
            return ResolveRectProperty(containerWindow, ContainerWindowPositionProp, Rect.zero);
        }

        private static int ResolveShowMode(object containerWindow)
        {
            var raw = GetPropertyValue(containerWindow, ContainerWindowShowModeProp);
            if (raw is int mode)
            {
                return mode;
            }
            return raw != null ? Convert.ToInt32(raw) : 0;
        }

        private static Rect ResolveRectProperty(object target, PropertyInfo property, Rect fallback)
        {
            var raw = GetPropertyValue(target, property);
            return raw is Rect rect ? rect : fallback;
        }

        private static object GetPropertyValue(object target, PropertyInfo property)
        {
            if (target == null || property == null)
            {
                return null;
            }
            try
            {
                return property.GetValue(target, null);
            }
            catch
            {
                return null;
            }
        }

        private static bool IsFinitePositive(Rect rect)
        {
            return !float.IsNaN(rect.x) && !float.IsNaN(rect.y) &&
                   !float.IsNaN(rect.width) && !float.IsNaN(rect.height) &&
                   !float.IsInfinity(rect.x) && !float.IsInfinity(rect.y) &&
                   !float.IsInfinity(rect.width) && !float.IsInfinity(rect.height) &&
                   rect.width > 0.5f && rect.height > 0.5f;
        }

        private static bool MatchesSurfaceFilter(string title, string typeName, string titleFilter, string typeFilter)
        {
            if (!string.IsNullOrEmpty(titleFilter) &&
                (title ?? string.Empty).IndexOf(titleFilter, StringComparison.OrdinalIgnoreCase) < 0)
            {
                return false;
            }
            if (!string.IsNullOrEmpty(typeFilter) &&
                (typeName ?? string.Empty).IndexOf(typeFilter, StringComparison.OrdinalIgnoreCase) < 0)
            {
                return false;
            }
            return true;
        }

        private static bool MatchesSearch(JObject item, string search)
        {
            if (string.IsNullOrEmpty(search))
            {
                return true;
            }
            foreach (var key in new[] { "name", "text", "tooltip", "type", "role", "surfaceTitle", "surfaceType" })
            {
                var value = (string)item[key] ?? string.Empty;
                if (value.IndexOf(search, StringComparison.OrdinalIgnoreCase) >= 0)
                {
                    return true;
                }
            }
            var classes = item["classes"] as JArray;
            if (classes != null)
            {
                foreach (var token in classes)
                {
                    if (((string)token ?? string.Empty).IndexOf(search, StringComparison.OrdinalIgnoreCase) >= 0)
                    {
                        return true;
                    }
                }
            }
            return false;
        }

        private static JObject BuildSurfaceSummary(
            int surfaceIndex,
            string surfaceKind,
            string surfaceTitle,
            string surfaceType,
            int instanceId,
            Rect surfaceRectPt,
            Rect containerRectPt,
            float pixelsPerPoint,
            int showMode,
            bool active)
        {
            return new JObject
            {
                ["surfaceIndex"] = surfaceIndex,
                ["surfaceKind"] = surfaceKind,
                ["title"] = surfaceTitle,
                ["type"] = surfaceType,
                ["instanceId"] = instanceId,
                ["active"] = active,
                ["showMode"] = showMode,
                ["pixelsPerPoint"] = pixelsPerPoint,
                ["surfaceRectPt"] = RectToJson(surfaceRectPt),
                ["containerWindowRectPt"] = RectToJson(containerRectPt),
            };
        }

        private static JObject RectToJson(Rect rect)
        {
            return new JObject
            {
                ["x"] = Math.Round(rect.x, 2),
                ["y"] = Math.Round(rect.y, 2),
                ["width"] = Math.Round(rect.width, 2),
                ["height"] = Math.Round(rect.height, 2),
            };
        }

        private static JObject ComputeWindowPixelRect(Rect screenRectPt, Rect containerRectPt, float pixelsPerPoint)
        {
            var left = (int)Math.Round((screenRectPt.x - containerRectPt.x) * pixelsPerPoint);
            var top = (int)Math.Round((screenRectPt.y - containerRectPt.y) * pixelsPerPoint);
            var width = Math.Max(1, (int)Math.Round(screenRectPt.width * pixelsPerPoint));
            var height = Math.Max(1, (int)Math.Round(screenRectPt.height * pixelsPerPoint));
            return new JObject
            {
                ["left"] = left,
                ["top"] = top,
                ["width"] = width,
                ["height"] = height,
                ["centerX"] = left + width / 2,
                ["centerY"] = top + height / 2,
            };
        }
    }
}
