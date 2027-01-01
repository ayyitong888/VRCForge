import assert from "node:assert/strict";
import fs from "node:fs";
import { assertLocaleKeysAndPlaceholders, flattenLocale } from "./fixtures/locale-contract.mjs";

// Exercise the actual Storage page and both transports in test_data_root_settings_browser.
const newKeys = [
  "settings.dataRootTitle",
  "settings.dataRootDesc",
  "settings.dataRootWritable",
  "settings.dataRootNotWritable",
  "settings.dataRootProgramFilesWarning",
  "settings.dataRootPlaceholder",
  "settings.dataRootReload",
  "settings.dataRootLoadFailed",
  "settings.dataRootSaveSuccess",
  "settings.dataRootSaveFailed",
  "settings.dataRootMigratedCount",
  "settings.dataRootRestartRequired",
  "settings.dataRootSplitGuide",
  "settings.dataRootSplitConflicts",
  "settings.dataRootPendingPath",
  "settings.dataRootStartupFailed",
  "chat.deletePermanentlyFailed",
];
function dataRootMessages(name) {
  const entries = flattenLocale(JSON.parse(fs.readFileSync("src/locales/" + name + ".json", "utf8")));
  return new Map(newKeys.map(key => {
    const value = entries.get(key);
    assert.ok(value?.trim(), name + ": missing " + key);
    return [key, value];
  }));
}
const english = dataRootMessages("en-US");
for (const name of ["en-US", "ja-JP", "zh-CN", "zh-TW"]) {
  const messages = name === "en-US" ? english : dataRootMessages(name);
  assertLocaleKeysAndPlaceholders(name, messages, english);
  assert.ok(messages.get("settings.dataRootMigratedCount").includes("{{count}}"), name);
}
