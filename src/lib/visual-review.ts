export function stripVisualReviewNotice(text: string | undefined, notice: string | undefined): string {
  if (!text || !notice?.trim()) return text || "";
  const leadingLength = text.length - text.trimStart().length;
  const body = text.slice(leadingLength);
  const normalizedNotice = notice.trim();
  if (!body.startsWith(normalizedNotice)) return text;
  const remainder = body.slice(normalizedNotice.length);
  if (remainder && !/^\s/.test(remainder)) return text;
  return remainder.replace(/^(?:\r?\n)+\s*/, "").trimStart();
}
