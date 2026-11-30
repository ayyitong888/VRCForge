import type { CheckpointArchiveUsage } from "../../lib/api/connectors";

export type CheckpointQuotaWarning = {
  key: string;
  sizeBytes: number;
  maxSizeMb: number;
  excessBytes: number;
  protectedOverage?: { sizeBytes: number; excessBytes: number };
};

export function checkpointQuotaWarning(usage: CheckpointArchiveUsage): CheckpointQuotaWarning | null {
  const sizeBytes = usage.sizeBytes;
  const maxSizeMb = usage.maxSizeMb;
  if (usage.ok !== true || !Number.isFinite(sizeBytes) || !Number.isFinite(maxSizeMb)
    || typeof sizeBytes !== "number" || typeof maxSizeMb !== "number" || maxSizeMb <= 0) {
    return null;
  }
  const budgetBytes = maxSizeMb * 1024 * 1024;
  const excessBytes = sizeBytes - budgetBytes;
  if (excessBytes <= 0) return null;
  const { protectedSizeBytes } = usage;
  const protectedOverage = typeof protectedSizeBytes === "number" && Number.isFinite(protectedSizeBytes)
    && protectedSizeBytes > budgetBytes && protectedSizeBytes <= sizeBytes
    ? { sizeBytes: protectedSizeBytes, excessBytes: protectedSizeBytes - budgetBytes }
    : undefined;
  return { key: `${usage.directory || ""}|${maxSizeMb}`, sizeBytes, maxSizeMb, excessBytes, protectedOverage };
}

export function shouldShowCheckpointQuotaWarning(next: CheckpointQuotaWarning, acknowledged: CheckpointQuotaWarning | null): boolean {
  return !acknowledged || next.key !== acknowledged.key || next.sizeBytes > acknowledged.sizeBytes
    || Boolean(next.protectedOverage && !acknowledged.protectedOverage);
}
