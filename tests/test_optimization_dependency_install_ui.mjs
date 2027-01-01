import assert from "node:assert/strict";
import test from "node:test";
import { build } from "esbuild";
import { clearMocks, mockIPC } from "@tauri-apps/api/mocks";

const bundle = await build({
  entryPoints: ["src/lib/api/optimization.ts"], format: "esm", bundle: true, write: false,
});
const { requestPackageInstall } = await import("data:text/javascript;base64," + Buffer.from(bundle.outputFiles[0].contents).toString("base64"));

test("dependency installation preserves compatibility guidance and approval state across HTTP and desktop IPC", async t => {
  globalThis.window = { setTimeout, clearTimeout };
  t.after(() => { clearMocks(); delete globalThis.window; });
  const request = { projectPath: "fixture", packageId: "fixture.dependency" };
  const guidance = { ok: true, approvalCreated: false, message: "Already compatible", installPlan: { changes: [] } };
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json(guidance));
  assert.deepEqual(await requestPackageInstall("https://fixture.test", request), guidance);
  assert.equal(fetch.mock.callCount(), 1);
  const [url, init] = fetch.mock.calls[0].arguments;
  assert.equal(url, "https://fixture.test/api/app/package-install/request");
  assert.equal(init.method, "POST");
  assert.deepEqual(JSON.parse(init.body), request);

  const queued = { ok: true, approvalCreated: true, message: "Awaiting project approval" };
  const invoke = t.mock.fn(() => queued);
  mockIPC(invoke);
  assert.deepEqual(await requestPackageInstall("", request), queued);
  assert.equal(invoke.mock.callCount(), 1);
  assert.deepEqual(invoke.mock.calls[0].arguments, ["request_package_install", { request: { body: request, timeoutMs: 120000 } }]);
  invoke.mock.mockImplementation(() => ({ ok: true }));
  assert.deepEqual(await requestPackageInstall("", request), { ok: true });
  assert.equal(fetch.mock.callCount(), 1);
});
