import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { build } from "esbuild";

const bundle = await build({
  stdin: { loader: "tsx", resolveDir: process.cwd(), contents: `
    import { renderToStaticMarkup } from "react-dom/server";
    import { EmptyState } from "./src/components/ui/empty-state";
    import { InlineAlert } from "./src/components/ui/inline-alert";
    export const empty = renderToStaticMarkup(
      <EmptyState action={<button>Refresh</button>}>No results</EmptyState>
    );
    export const alerts = ["error", "warning", "info"].map(tone =>
      renderToStaticMarkup(<InlineAlert tone={tone} action={<button>Retry</button>}>Offline</InlineAlert>)
    );
  ` },
  bundle: true, platform: "node", format: "cjs", packages: "external", jsx: "automatic", write: false,
});
const fixture = { exports: {} };
new Function("require", "module", bundle.outputFiles[0].text)(createRequire(import.meta.url), fixture);
const { empty, alerts } = fixture.exports;
assert.match(empty, /aria-hidden="true"/);
assert.match(empty, /No results/);
assert.match(empty, /<button>Refresh<\/button>/);
for (const [index, alert] of alerts.entries()) {
  assert.match(alert, index === 0 ? /role="alert"/ : /role="status"/);
  assert.match(alert, /aria-hidden="true"/);
  assert.match(alert, /Offline/);
  assert.match(alert, /<button>Retry<\/button>/);
}
console.log("PASS empty states and alert tones render accessible text, decorative icons and optional actions");
