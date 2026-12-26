using Newtonsoft.Json.Linq;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(toolId: "vrc_inspect_udonsharp",
        Access = VRCForgeCommandAccess.ReadOnly,
        Summary = "when-to-use: inspect udonsharp in a loaded World. when-NOT-to-use: never execute editor code. Negative example: do not infer runtime success from source import.")]
    public static class InspectUdonsharpTool
    {
        public const string ToolName = "vrc_inspect_udonsharp";
        public sealed class Parameters
        {
            [VRCForgeInput("scriptPath", IsRequired = false)] public string scriptPath { get; set; }
            [VRCForgeInput("behaviourId", IsRequired = false)] public string behaviourId { get; set; }
        }

        public static object HandleCommand(JObject args) => UdonOperations.Run(ToolName, args);
    }

    [VRCForgeCommand(toolId: "vrc_get_udonsharp_diagnostics",
        Access = VRCForgeCommandAccess.ReadOnly,
        Summary = "when-to-use: get udonsharp diagnostics in a loaded World. when-NOT-to-use: never execute editor code. Negative example: do not infer runtime success from source import.")]
    public static class GetUdonsharpDiagnosticsTool
    {
        public const string ToolName = "vrc_get_udonsharp_diagnostics";
        public sealed class Parameters
        {
            [VRCForgeInput("scriptPath", IsRequired = false)] public string scriptPath { get; set; }
            [VRCForgeInput("operationId", IsRequired = false)] public string operationId { get; set; }
        }

        public static object HandleCommand(JObject args) => UdonOperations.Run(ToolName, args);
    }

    [VRCForgeCommand(toolId: "vrc_write_udonsharp_source",
        Access = VRCForgeCommandAccess.RequiresApproval, PreviewMode = VRCForgePreviewMode.Explicit,
        Summary = "when-to-use: write udonsharp source through approval. when-NOT-to-use: never execute editor code. Negative example: do not infer runtime success from source import.")]
    public static class WriteUdonsharpSourceTool
    {
        public const string ToolName = "vrc_write_udonsharp_source";
        public sealed class Parameters
        {
            [VRCForgeInput("scriptPath", IsRequired = false)] public string scriptPath { get; set; }
            [VRCForgeInput("scriptGuid", IsRequired = false)] public string scriptGuid { get; set; }
            [VRCForgeInput("create, update or write_and_compile (use scriptGuid to update).", IsRequired = false)] public string operation { get; set; }
            [VRCForgeInput("source", IsRequired = false)] public string source { get; set; }
            [VRCForgeInput("preview", IsRequired = false, DefaultLiteral = "true")] public bool? preview { get; set; } = true;
            [VRCForgeInput("operationId", IsRequired = false)] public string operationId { get; set; }
            [VRCForgeInput("scope", IsRequired = false)] public object scope { get; set; }
        }

        public static object HandleCommand(JObject args) => UdonOperations.Run(ToolName, args);
    }

    [VRCForgeCommand(toolId: "vrc_compile_udonsharp",
        Access = VRCForgeCommandAccess.RequiresApproval, PreviewMode = VRCForgePreviewMode.Explicit,
        Summary = "when-to-use: compile udonsharp through approval. when-NOT-to-use: never execute editor code. Negative example: do not infer runtime success from source import.")]
    public static class CompileUdonsharpTool
    {
        public const string ToolName = "vrc_compile_udonsharp";
        public sealed class Parameters
        {
            [VRCForgeInput("scriptPath", IsRequired = false)] public string scriptPath { get; set; }
            [VRCForgeInput("scriptGuid", IsRequired = false)] public string scriptGuid { get; set; }
            [VRCForgeInput("preview", IsRequired = false, DefaultLiteral = "true")] public bool? preview { get; set; } = true;
            [VRCForgeInput("operationId", IsRequired = false)] public string operationId { get; set; }
            [VRCForgeInput("scope", IsRequired = false)] public object scope { get; set; }
        }

        public static object HandleCommand(JObject args) => UdonOperations.Run(ToolName, args);
    }

    [VRCForgeCommand(toolId: "vrc_ensure_udonsharp_program",
        Access = VRCForgeCommandAccess.RequiresApproval, PreviewMode = VRCForgePreviewMode.Explicit,
        Summary = "when-to-use: ensure udonsharp program through approval. when-NOT-to-use: never execute editor code. Negative example: do not infer runtime success from source import.")]
    public static class EnsureUdonsharpProgramTool
    {
        public const string ToolName = "vrc_ensure_udonsharp_program";
        public sealed class Parameters
        {
            [VRCForgeInput("scriptPath", IsRequired = false)] public string scriptPath { get; set; }
            [VRCForgeInput("scriptGuid", IsRequired = false)] public string scriptGuid { get; set; }
            [VRCForgeInput("preview", IsRequired = false, DefaultLiteral = "true")] public bool? preview { get; set; } = true;
            [VRCForgeInput("operationId", IsRequired = false)] public string operationId { get; set; }
            [VRCForgeInput("scope", IsRequired = false)] public object scope { get; set; }
        }

        public static object HandleCommand(JObject args) => UdonOperations.Run(ToolName, args);
    }

    [VRCForgeCommand(toolId: "vrc_bind_udonsharp",
        Access = VRCForgeCommandAccess.RequiresApproval, PreviewMode = VRCForgePreviewMode.Explicit,
        Summary = "when-to-use: bind udonsharp through approval. when-NOT-to-use: never execute editor code. Negative example: do not infer runtime success from source import.")]
    public static class BindUdonsharpTool
    {
        public const string ToolName = "vrc_bind_udonsharp";
        public sealed class Parameters
        {
            [VRCForgeInput("scriptPath", IsRequired = false)] public string scriptPath { get; set; }
            [VRCForgeInput("scriptGuid", IsRequired = false)] public string scriptGuid { get; set; }
            [VRCForgeInput("objectId", IsRequired = false)] public string objectId { get; set; }
            [VRCForgeInput("programGuid", IsRequired = false)] public string programGuid { get; set; }
            [VRCForgeInput("behaviourId", IsRequired = false)] public string behaviourId { get; set; }
            [VRCForgeInput("operation", IsRequired = false)] public string operation { get; set; }
            [VRCForgeInput("preview", IsRequired = false, DefaultLiteral = "true")] public bool? preview { get; set; } = true;
            [VRCForgeInput("operationId", IsRequired = false)] public string operationId { get; set; }
            [VRCForgeInput("scope", IsRequired = false)] public object scope { get; set; }
        }

        public static object HandleCommand(JObject args) => UdonOperations.Run(ToolName, args);
    }

    [VRCForgeCommand(toolId: "vrc_set_udonsharp_variable",
        Access = VRCForgeCommandAccess.RequiresApproval, PreviewMode = VRCForgePreviewMode.Explicit,
        Summary = "when-to-use: set udonsharp variable through approval. when-NOT-to-use: never execute editor code. Negative example: do not infer runtime success from source import.")]
    public static class SetUdonsharpVariableTool
    {
        public const string ToolName = "vrc_set_udonsharp_variable";
        public sealed class Parameters
        {
            [VRCForgeInput("behaviourId", IsRequired = false)] public string behaviourId { get; set; }
            [VRCForgeInput("Typed variable edits on this behaviour.", IsRequired = false)] public JArray variables { get; set; }
            [VRCForgeInput("variable", IsRequired = false)] public string variable { get; set; }
            [VRCForgeInput("declaredType", IsRequired = false)] public string declaredType { get; set; }
            [VRCForgeInput("value", IsRequired = false)] public object value { get; set; }
            [VRCForgeInput("index", IsRequired = false)] public int? index { get; set; }
            [VRCForgeInput("preview", IsRequired = false, DefaultLiteral = "true")] public bool? preview { get; set; } = true;
            [VRCForgeInput("operationId", IsRequired = false)] public string operationId { get; set; }
            [VRCForgeInput("scope", IsRequired = false)] public object scope { get; set; }
        }

        public static object HandleCommand(JObject args) => UdonOperations.Run(ToolName, args);
    }

}
