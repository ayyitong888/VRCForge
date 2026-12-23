using System;
using System.Linq;
using System.Text;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;

namespace VRCForge.Editor
{
    internal static class FxBatchInput
    {
        internal static JArray ValidateEnvelope(JObject arguments)
        {
            if (Encoding.UTF8.GetByteCount(arguments.ToString(Formatting.None)) > 512 * 1024)
                throw new InvalidOperationException("FX batch exceeds 512 KiB.");
            if (arguments.Properties().Any(property => !new[] { "controllerPath", "preview", "edits", "animatorRootPath", "assetOnly" }.Contains(property.Name)))
                throw new InvalidOperationException("edits is mutually exclusive with single FX fields.");
            var edits = arguments["edits"] as JArray;
            if (edits == null || edits.Count < 1 || edits.Count > 128)
                throw new InvalidOperationException("edits requires 1 to 128 entries.");
            return (JArray)edits.DeepClone();
        }
    }
}
