import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";

const zhCn = JSON.parse(await readFile(resolve(import.meta.dirname, "..", "src", "locales", "zh-CN.json"), "utf8"));
const zhTw = JSON.parse(await readFile(resolve(import.meta.dirname, "..", "src", "locales", "zh-TW.json"), "utf8"));
const enUs = JSON.parse(await readFile(resolve(import.meta.dirname, "..", "src", "locales", "en-US.json"), "utf8"));

// The mounted storage panel exercises the confirmations in test_checkpoint_settings_browser.
assert.equal(zhCn.settings.checkpointArchiveRecentProtected, "最新保留");
assert.equal(zhCn.settings.checkpointArchiveRecoveryProtected, "恢复中保留");
for (const { settings } of [zhCn, zhTw, enUs]) {
  assert.ok(settings.checkpointArchiveDeletePendingWarning?.trim());
  assert.ok(settings.checkpointArchiveDeleteConfirm.includes("{{count}}"));
}
assert.equal(zhCn.settings.checkpointArchiveDeleteConfirm, "确认删除已选 {{count}} 个归档并永久失去其恢复能力");
assert.equal(zhTw.settings.checkpointArchiveDeleteConfirm, "確認刪除已選 {{count}} 個封存並永久失去其復原能力");
assert.ok(zhCn.settings.checkpointArchiveRecentProtectedHint.includes("手动删除"));
assert.ok(zhTw.settings.checkpointArchiveRecentProtectedHint.includes("手動刪除"));
assert.ok(enUs.settings.checkpointArchiveRecentProtectedHint.includes("manual"));

console.log("checkpoint storage panel UI contract: ok");
