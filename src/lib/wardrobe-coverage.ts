export const wardrobeCoverageFollowupMessage = (language: string): string => {
  if (language.startsWith("zh")) return "要，请按工具列出的缺项逐档补查，并补齐修改后实拍和核验状态。";
  if (language.startsWith("ja")) return "はい。ツールが示した不足項目を衣装ごとに確認し、変更後の写真と検証結果を補ってください。";
  return "Yes. Please address the tool-listed missing checks for each outfit, with post-change photos and updated verification.";
};

export function stripWardrobeCoverageNotice(text: string | undefined, notice: string | undefined): string {
  if (!text || !notice?.trim()) return text || "";
  const leadingLength = text.length - text.trimStart().length;
  const body = text.slice(leadingLength);
  const normalizedNotice = notice.trim();
  if (!body.startsWith(normalizedNotice)) return text;
  const remainder = body.slice(normalizedNotice.length);
  if (remainder && !/^\s/.test(remainder)) return text;
  return remainder.replace(/^(?:\r?\n)+\s*/, "").trimStart();
}
