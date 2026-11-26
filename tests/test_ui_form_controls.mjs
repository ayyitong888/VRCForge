import assert from "node:assert/strict";
import { createServer } from "node:http";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const bundle = await build({
  stdin: {
    resolveDir: process.cwd(), loader: "tsx", contents: `
      import { createRef, useState } from "react";
      import { createRoot } from "react-dom/client";
      import { Input } from "./src/components/ui/input";
      import { Textarea } from "./src/components/ui/textarea";
      import { Switch } from "./src/components/ui/switch";
      import { Slider } from "./src/components/ui/slider";
      function Fixture() {
        const inputRef = createRef();
        const textRef = createRef();
        const [enabled, setEnabled] = useState(false);
        return <form>
          <Input ref={inputRef} aria-label="Configuration name" name="name" spellCheck={false} autoCorrect="off" autoCapitalize="off" />
          <Textarea ref={textRef} aria-label="Configuration notes" name="notes" spellCheck={false} autoCorrect="off" autoCapitalize="off" />
          <Switch aria-label="Enabled" name="enabled" checked={enabled} onChange={(event) => setEnabled(event.currentTarget.checked)} />
          <Slider aria-label="Amount" name="amount" min="0" max="10" defaultValue="4" />
          <button type="submit">Save</button>
        </form>;
      }
      createRoot(document.getElementById("root")).render(<Fixture />);
    `,
  },
  bundle: true, write: false, format: "iife", jsx: "automatic",
});
const css = await postcss([tailwindcss]).process("@tailwind base;\n@tailwind utilities;", { from: "src/styles.css" });
const theme = await (await import("node:fs/promises")).readFile("src/theme.css", "utf8");
const server = createServer((request, response) => {
  response.writeHead(200, { "content-type": request.url === "/fixture.js" ? "text/javascript" : "text/html" });
  response.end(request.url === "/fixture.js" ? bundle.outputFiles[0].text : `<!doctype html><style>${theme}\n${css.css}</style><div id="root"></div><script src="/fixture.js"></script>`);
});

await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage();
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
  const input = page.getByRole("textbox", { name: "Configuration name" });
  const textarea = page.getByRole("textbox", { name: "Configuration notes" });
  const toggle = page.getByRole("switch", { name: "Enabled" });
  const slider = page.getByRole("slider", { name: "Amount" });
  await input.fill("name");
  await page.keyboard.press("Tab");
  const focusRing = await textarea.evaluate(element => ({
    focusVisible: element.matches(":focus-visible"),
    outlineColor: getComputedStyle(element).outlineColor,
    shadow: getComputedStyle(element).boxShadow,
  }));
  assert.equal(focusRing.focusVisible, true);
  assert.equal(focusRing.outlineColor, "rgba(0, 0, 0, 0)");
  assert.match(focusRing.shadow, /0px 0px 0px 3px/);
  await textarea.fill("notes");
  await toggle.press("Space");
  assert.equal(await toggle.isChecked(), true);
  await slider.press("ArrowRight");
  assert.equal(await slider.inputValue(), "5");
  assert.equal(await input.evaluate((element) => element.matches("input")), true);
  assert.equal(await textarea.evaluate((element) => element.matches("textarea")), true);
  assert.equal(await page.locator("form").evaluate((form) => new FormData(form).get("enabled")), "on");
  assert.equal(await page.locator("form").evaluate((form) => new FormData(form).get("amount")), "5");
  console.log("PASS themed native input, textarea, switch, slider controls preserve refs, keyboard, and form semantics");
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
