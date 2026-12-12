/** Only OpenRouter defines the first path segment as a vendor namespace.
 * Keep arbitrary deployment paths and unqualified historical IDs intact. */
export function chatModelName(model?: string | null, provider?: string): string {
  const id = model?.trim() || "";
  return provider === "openrouter" ? id.replace(/^[^/]+\/(?=\S)/, "") : id;
}
