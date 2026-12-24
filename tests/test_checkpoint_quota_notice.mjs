import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import ts from "typescript";

const source = await readFile(new URL("../src/components/settings/checkpoint-quota-warning.ts", import.meta.url), "utf8");
const js = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 } }).outputText;
const { protectedCheckpointOverage: warning } = await import(`data:text/javascript;base64,${Buffer.from(js).toString("base64")}`);
const usage = { ok: true, directory: "/fixture", sizeBytes: 2_097_152, maxSizeMb: 1, protectedSizeBytes: 1_048_576 };
assert.equal(warning(usage), null, "protected bytes exactly at the limit do not warn, even if total usage is over");
assert.equal(warning({ ...usage, maxSizeMb: 0 }), null, "an unlimited quota cannot warn");
assert.equal(warning({ ...usage, maxSizeMb: NaN }), null, "the budget must be measured");

const over = { ...usage, protectedSizeBytes: 1_048_577 };
assert.deepEqual(warning(over), { sizeBytes: 1_048_577, excessBytes: 1 }, "calculate overage on actual bytes");
assert.equal(warning({ ...over, baselineBytes: 1 }), null, "the project baseline is exempt");
assert.deepEqual(warning({ ...over, baselineBytes: 500, protectedSizeBytes: 1_049_077 }),
  { sizeBytes: 1_048_577, excessBytes: 1 }, "only protected bytes beyond the baseline count");
assert.equal(warning({ ...over, ok: false }), null, "failed observations carry no quota evidence");
assert.equal(warning({ ...over, sizeBytes: undefined }), null);
assert.equal(warning({ ...over, sizeBytes: NaN }), null);
assert.equal(warning({ ...over, protectedSizeBytes: undefined }), null);
assert.equal(warning({ ...over, protectedSizeBytes: Infinity }), null);
assert.equal(warning({ ...over, sizeBytes: 1_048_576 }), null, "protected bytes must fit within the observed total");

for (const locale of ["en-US", "zh-CN", "zh-TW", "ja-JP"]) {
  const strings = JSON.parse(await readFile(new URL(`../src/locales/${locale}.json`, import.meta.url), "utf8")).settings;
  const notice = strings.checkpointQuotaProtectedOverage;
  assert.match(notice, /\{\{protected\}\}/, locale);
  assert.match(notice, /\{\{excess\}\}/, locale);
}

console.log("checkpoint quota exact-byte thresholds and Settings notice translations passed");
