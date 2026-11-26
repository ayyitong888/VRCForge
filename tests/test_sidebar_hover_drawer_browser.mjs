import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const bundle = await build({
  stdin: {
    resolveDir: process.cwd(), loader: "tsx", contents: `
      import { useState } from "react";
      import { createRoot } from "react-dom/client";
      import { SidebarHoverDrawer } from "./src/components/workspace/sidebar-hover-drawer";
      function Fixture() {
        const [enabled, setEnabled] = useState(true);
        return <main style={{ position: "relative", width: 720, height: 420, overflow: "hidden" }}>
          <button type="button" onClick={() => setEnabled((value) => !value)}>Toggle enabled</button>
          <SidebarHoverDrawer side="left" collapsed enabled={enabled} width={240}>
            <aside data-drawer-content="left">Left drawer</aside>
          </SidebarHoverDrawer>
          <SidebarHoverDrawer side="right" collapsed enabled={enabled} width={240}>
            <aside data-drawer-content="right">Right drawer</aside>
          </SidebarHoverDrawer>
        </main>;
      }
      createRoot(document.getElementById("root")).render(<Fixture />);
    `,
  },
  bundle: true, write: false, format: "iife", jsx: "automatic",
});
const css = await postcss([tailwindcss]).process("@tailwind base;\n@tailwind components;\n@tailwind utilities;", { from: "src/styles.css" });
const theme = await readFile("src/theme.css", "utf8");
const server = createServer((request, response) => {
  response.writeHead(200, { "content-type": request.url === "/fixture.js" ? "text/javascript" : "text/html" });
  response.end(request.url === "/fixture.js"
    ? bundle.outputFiles[0].text
    : `<!doctype html><style>${theme}\n${css.css}</style><div id="root"></div><script src="/fixture.js"></script>`);
});

await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage({ viewport: { width: 800, height: 500 } });
  page.setDefaultTimeout(5000);
  await page.goto(`http://127.0.0.1:${server.address().port}/`);

  const edge = page.locator('[data-vrcforge-sidebar-edge="left"]');
  const drawer = page.locator('[data-vrcforge-sidebar-drawer="left"]');
  const exiting = drawer.and(page.locator('[data-open="false"]'));
  await edge.hover();
  await drawer.waitFor();
  assert.equal(await drawer.getAttribute("data-open"), "true", "hover opens the drawer");
  const openStyle = await drawer.evaluate(async (element) => {
    await Promise.all(element.getAnimations().map(animation => animation.finished));
    const style = getComputedStyle(element);
    return { opacity: style.opacity, transitionProperty: style.transitionProperty, transitionDuration: style.transitionDuration };
  });
  assert.notEqual(openStyle.opacity, "0", "open drawer is visible");
  assert.match(openStyle.transitionProperty, /opacity|transform/);
  assert.ok(["0.16s", "160ms"].includes(openStyle.transitionDuration), `drawer transition is 160ms, got ${openStyle.transitionDuration}`);

  await page.mouse.move(360, 210);
  assert.equal(await drawer.getAttribute("data-open"), "true", "leave retains the hover grace period");
  await exiting.waitFor();
  assert.equal(await exiting.getAttribute("inert"), "", "closing drawer becomes inert immediately");
  await drawer.waitFor({ state: "detached" });

  await edge.hover();
  await drawer.waitFor();
  await page.keyboard.press("Escape");
  await exiting.waitFor();
  assert.equal(await exiting.getAttribute("inert"), "", "Escape makes the drawer inert immediately");
  await page.mouse.move(360, 210);
  await edge.hover();
  assert.equal(await drawer.getAttribute("data-open"), "true", "the edge can reopen after Escape");

  await page.emulateMedia({ reducedMotion: "reduce" });
  const rightEdge = page.locator('[data-vrcforge-sidebar-edge="right"]');
  const rightDrawer = page.locator('[data-vrcforge-sidebar-drawer="right"]');
  await rightEdge.hover();
  await rightDrawer.waitFor();
  const reducedStyle = await rightDrawer.evaluate((element) => getComputedStyle(element).transitionDuration);
  assert.ok(["0s", "0ms"].includes(reducedStyle), `reduced motion removes the exit transition, got ${reducedStyle}`);
  await page.mouse.move(360, 210);
  await rightDrawer.waitFor({ state: "detached" });
  console.log("PASS sidebar hover drawer mount grace, inert close, Escape reopen, and reduced-motion behavior");
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
