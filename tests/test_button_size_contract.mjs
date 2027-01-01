import assert from "node:assert/strict";
import test from "node:test";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

test("Button renders the D-09 size scale and defaults to md", async () => {
  const { outputFiles } = await build({
    stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
      import { createRoot } from "react-dom/client";
      import { Button } from "./src/components/ui/button";
      createRoot(document.getElementById("root")).render(
        <>{["xs", "sm", "md", "icon-sm", "icon", undefined].map(size =>
          <Button key={size || "default"} size={size} aria-label={size || "default"}><span>+</span><span>+</span></Button>
        )}</>
      );
    ` },
    bundle: true, write: false, jsx: "automatic",
  });
  const { css } = await postcss([tailwindcss]).process("@tailwind base;@tailwind utilities;", { from: "src/styles.css" });
  const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  try {
    const page = await browser.newPage();
    await page.setContent('<div id="root"></div>');
    await page.addStyleTag({ content: css });
    await page.addScriptTag({ content: outputFiles[0].text });
    const measure = name => page.getByRole("button", { name, exact: true }).evaluate(button => {
      const { height, width } = button.getBoundingClientRect();
      const { paddingLeft, paddingRight, fontSize } = getComputedStyle(button);
      const [first, second] = Array.from(button.children, child => child.getBoundingClientRect());
      return { height, width, padding: [parseFloat(paddingLeft), parseFloat(paddingRight)],
        font: parseFloat(fontSize), gap: second.left - first.right };
    });
    for (const [name, height, gap, pad, font] of [["xs", 28, 4, 8, 12], ["sm", 32, 6, 12, 12], ["md", 40, 8, 16, 14]]) {
      const { width, ...box } = await measure(name);
      assert.deepEqual(box, { height, gap, padding: [pad, pad], font }, name);
    }
    for (const [name, edge] of [["icon-sm", 32], ["icon", 36]]) {
      const { width, height, padding } = await measure(name);
      assert.deepEqual([width, height, ...padding], [edge, edge, 0, 0], name);
    }
    assert.deepEqual(await measure("default"), await measure("md"));
  } finally {
    await browser.close();
  }
});
