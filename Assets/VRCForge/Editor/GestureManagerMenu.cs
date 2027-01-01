using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    internal static partial class GestureManagerRuntimeBridge
    {
        // Operate GM's own radial controls on a separate view of the connected module.
        // The editor inspector's current page and cursor belong to the user.
        internal static object ActivateControl(ManagerBinding binding, JArray menuPath)
        {
            var receipt = new JObject {
                ["managerPath"] = binding.ManagerPath, ["avatarPath"] = binding.AvatarPath,
                ["avatarInstanceId"] = binding.Avatar.GetInstanceID(), ["menuPath"] = menuPath,
                ["persistent"] = false, ["mutationStarted"] = false, ["committed"] = false,
                ["commitState"] = "not_started", ["interaction"] = "gesture_manager_radial_control"
            };
            try
            {
                if (menuPath == null || menuPath.Count == 0 || menuPath.Count > MaxMenuDepth + 1 ||
                    menuPath.Any(token => token.Type != JTokenType.String || string.IsNullOrEmpty((string)token)))
                    throw new ArgumentException("Use the exact sequence of control names from menuTree.");
                var root = ReadMember(ReadMember(binding.Module, "AvatarDescriptor"), "expressionsMenu");
                var menu = root;
                var route = new List<(int index, string parameterName)>();
                object control = null;
                foreach (var label in menuPath)
                {
                    var controls = EnumerateObjects(ReadMember(menu, "controls")).Take(MaxMenuControlsPerNode).ToList();
                    var choices = controls.Where(item => (string)ReadMember(item, "name") == (string)label).ToArray();
                    if (choices.Length != 1)
                        throw new ArgumentException($"Expected one visible control named '{label}', found {choices.Length}.");
                    control = choices[0];
                    route.Add((controls.IndexOf(control), ReadParameterName(ReadMember(control, "parameter"))));
                    if (route.Count == menuPath.Count) break;
                    menu = ReadMember(control, "subMenu");
                    if (Convert.ToString(ReadMember(control, "type")) != "SubMenu" || menu == null)
                        throw new ArgumentException($"'{label}' is not a linked submenu.");
                }

                var kind = Convert.ToString(ReadMember(control, "type"));
                if (kind != "Button" && kind != "Toggle")
                    throw new ArgumentException("Choose a Button or Toggle at the end of menuPath.");
                var name = route.Last().parameterName;
                if (!TryReadParameter(binding, name, out var parameter, out var initial, out var type))
                    throw new ArgumentException("No runtime parameter for this control: " + name);
                var activeValue = Convert.ToSingle(ReadMember(control, "value"));
                receipt["parameterName"] = name;
                receipt["parameterType"] = type;
                receipt["controlType"] = kind;
                receipt["controlValue"] = activeValue;
                receipt["beforeValue"] = initial;

                float Read(string key, object expectedParameter)
                {
                    if (!binding.Behaviour || ReadMember(binding.Behaviour, "Module") != binding.Module ||
                        !TryReadParameter(binding, key, out var current, out var value, out _) ||
                        !ReferenceEquals(expectedParameter, current))
                        throw new InvalidOperationException("The original Gesture Manager binding changed.");
                    return value;
                }

                var radialType = FindType("BlackStartX.GestureManager.Editor.Modules.Vrc3.RadialMenu")
                    ?? throw new InvalidOperationException("Gesture Manager radial controls are unavailable.");
                var radial = Activator.CreateInstance(radialType, binding.Module, false);
                void Invoke(object target, string method, params object[] args)
                {
                    var action = target.GetType().GetMethod(method, BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic)
                        ?? throw new MissingMethodException(target.GetType().FullName, method);
                    action.Invoke(target, args);
                }
                Invoke(radial, "Set", root);
                Invoke(radial, "ExpressionsMenu");
                var opened = 0;
                var temporary = new Stack<(string key, object parameter, float initial)>();
                var restoration = new JArray();
                receipt["submenuRestoration"] = restoration;
                try
                {
                    foreach (var (index, key) in route)
                    {
                        var slice = EnumerateObjects(ReadMember(radial, "_buttons"))
                            .Where(button => button.GetType().Name == "RadialSliceControl").ElementAtOrDefault(index);
                        if (slice == null || !Equals(ReadMember(slice, "Enabled"), true))
                            throw new InvalidOperationException("The requested Gesture Manager control is unavailable.");
                        var leaf = opened == route.Count - 1;
                        var target = ReadMember(slice, "_parameter");
                        if (leaf)
                        {
                            if (!ReferenceEquals(target, parameter))
                                throw new InvalidOperationException("The displayed control targets a different parameter.");
                            receipt["beforePressValue"] = Read(name, parameter);
                        }
                        else if (!string.IsNullOrEmpty(key))
                            temporary.Push((key, target, Read(key, target)));
                        receipt["mutationStarted"] = true;
                        receipt["commitState"] = "unknown";
                        try
                        {
                            Invoke(slice, "OnClickStart");
                            if (leaf) receipt["pressedValue"] = Read(name, parameter);
                        }
                        finally { Invoke(slice, "OnClickEnd"); }
                        if (leaf) receipt["releasedValue"] = Read(name, parameter);
                        else opened++;
                    }
                }
                finally
                {
                    try
                    {
                        while (opened-- > 0 && binding.Behaviour && ReadMember(binding.Behaviour, "Module") == binding.Module)
                            Invoke(radial, "GoBack");
                    }
                    finally
                    {
                        // GM clears submenu parameters on Back, even when the user had a nonzero value.
                        foreach (var (key, original, value) in temporary)
                        {
                            var row = new JObject { ["parameterName"] = key, ["initialValue"] = value, ["restored"] = false };
                            restoration.Add(row);
                            try
                            {
                                if (Read(key, original) != value) SetParameter(binding, original, value);
                                row["actualValue"] = Read(key, original);
                                row["restored"] = (float)row["actualValue"] == value;
                            }
                            catch (Exception ex) { row["error"] = ex.GetBaseException().Message; }
                        }
                    }
                }
                receipt["afterValue"] = Read(name, parameter);
                var expected = kind == "Button" || (float)receipt["beforePressValue"] == activeValue ? 0f : activeValue;
                var verified = restoration.All(row => (bool)row["restored"]) &&
                    (float)receipt["releasedValue"] == expected &&
                    (kind != "Button" || (float)receipt["pressedValue"] == activeValue);
                receipt["readbackVerified"] = verified;
                receipt["committed"] = true;
                receipt["commitState"] = verified ? "complete" : "partial";
                return verified
                    ? VRCForgeToolResult.Completed("Gesture Manager expression control activated.", receipt)
                    : VRCForgeToolResult.FailedWithCode("gesture_manager_control_mismatch",
                        "Control or submenu restoration readback differs.", receipt);
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithCode("gesture_manager_control_failed", ex.GetBaseException().Message, receipt);
            }
        }
    }
}
