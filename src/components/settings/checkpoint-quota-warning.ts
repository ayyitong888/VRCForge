import type { CheckpointArchiveUsage } from "../../lib/api/connectors";

export function protectedCheckpointOverage(
  usage: CheckpointArchiveUsage,
): { sizeBytes: number; excessBytes: number } | null {
  const { sizeBytes, maxSizeMb, protectedSizeBytes } = usage;
  if (usage.ok !== true || typeof sizeBytes !== "number" || !Number.isFinite(sizeBytes)
    || typeof maxSizeMb !== "number" || !Number.isFinite(maxSizeMb) || maxSizeMb <= 0
    || typeof protectedSizeBytes !== "number" || !Number.isFinite(protectedSizeBytes)) {
    return null;
  }
  const budgetBytes = maxSizeMb * 1024 * 1024;
  const protectedExtra = protectedSizeBytes - (usage.baselineBytes ?? 0);
  return protectedExtra > budgetBytes && protectedSizeBytes <= sizeBytes
    ? { sizeBytes: protectedExtra, excessBytes: protectedExtra - budgetBytes }
    : null;
}
