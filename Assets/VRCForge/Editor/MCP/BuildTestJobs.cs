using System;
using System.Collections.Concurrent;
using System.Threading.Tasks;
using Newtonsoft.Json.Linq;

namespace VRCForge.Editor
{
    internal static class BuildTestJobs
    {
        private static readonly ConcurrentDictionary<string, (Func<string, bool> Stop, Func<string, Task<JObject>> Completion)> Providers =
            new ConcurrentDictionary<string, (Func<string, bool>, Func<string, Task<JObject>>)>(StringComparer.Ordinal);

        internal static void Register(string toolName, Func<string, bool> requestStop, Func<string, Task<JObject>> completionFor)
            => Providers[toolName] = (requestStop, completionFor);

        internal static bool RequestStop(string tool, string jobId)
            => tool != null && Providers.TryGetValue(tool, out var provider) && provider.Stop(jobId);

        internal static Task<JObject> CompletionFor(string jobId)
        {
            foreach (var provider in Providers.Values)
            {
                var completion = provider.Completion(jobId);
                if (completion != null) return completion;
            }
            return null;
        }
    }
}
