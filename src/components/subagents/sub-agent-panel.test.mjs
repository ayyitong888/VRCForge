import assert from "node:assert/strict";
import Module from "node:module";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

test("the overview counts the current status of each logical child thread", async () => {
  const bundle = await build({
    stdin: {
      resolveDir: fileURLToPath(new URL("../../../", import.meta.url)),
      loader: "tsx",
      contents: `
        import React from "react";
        import { renderToStaticMarkup } from "react-dom/server";
        import { initReactI18next } from "react-i18next";
        import i18n from "./src/i18n";
        import english from "./src/locales/en-US.json";
        import { SubAgentPanel } from "./src/components/subagents/sub-agent-panel";

        const task = (id, status, extra = {}) => ({
          id, status, displayName: id, role: "llm_readonly", task: "Inspect fixture", ...extra,
        });
        const panel = (tasks) => renderToStaticMarkup(
          <SubAgentPanel tasks={tasks} loading={false} error="" onOpen={() => {}} />,
        );
        export async function run() {
          await i18n.use(initReactI18next).init({
            lng: "en-US", resources: { "en-US": { translation: english } },
          });
          const older = task("earlier-pause", "paused", { childSessionId: "resumed" });
          const completed = task("latest-complete", "completed", { childSessionId: "resumed", resumeOf: older.id });
          return {
            mixed: panel([
              older, completed, task("failed", "failed"), task("interrupted", "interrupted"),
              task("waiting", "paused"), task("active", "queued"), task("cancelled", "cancelled"),
            ]),
            finished: panel([older, completed]),
            unknown: panel([task("unknown", "future-status")]),
          };
        }
      `,
    },
    jsx: "automatic",
    bundle: true,
    write: false,
    platform: "node",
    format: "cjs",
    external: ["react", "react-dom/server", "react/jsx-runtime", "i18next", "react-i18next"],
  });
  const file = fileURLToPath(new URL("./sub-agent-panel.fixture.cjs", import.meta.url));
  const fixture = new Module(file);
  fixture.paths = Module._nodeModulePaths(fileURLToPath(new URL(".", import.meta.url)));
  fixture._compile(bundle.outputFiles[0].text, file);

  const { mixed, finished, unknown } = await fixture.exports.run();
  assert.match(mixed, /aria-label="[^"]*1 failed, 1 interrupted, 1 awaiting resume, 1 running, 1 completed, 1 cancelled"/);
  assert.doesNotMatch(mixed, /All complete/);
  assert.match(finished, /aria-label="[^"]*All complete"/);
  assert.doesNotMatch(finished, /awaiting resume/);
  assert.match(unknown, /aria-label="[^"]*1 unknown"/);
  assert.doesNotMatch(unknown, /All complete/);
});
