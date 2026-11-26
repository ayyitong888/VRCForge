import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const { css } = await postcss([tailwindcss]).process("@tailwind base; @tailwind utilities;", { from: "src/styles.css" });

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { useRef, useState } from "react";
    import { createRoot } from "react-dom/client";
    import { ModalShell } from "./src/components/ui/modal-shell";

    function Fixture() {
      const [open, setOpen] = useState(false);
      const [busy, setBusy] = useState(false);
      const opener = useRef(null);
      const initial = useRef(null);
      return <main>
        <button ref={opener} onClick={() => setOpen(true)}>Open modal</button>
        <button data-background onClick={() => {}}>Background action</button>
        <ModalShell open={open} onClose={() => setOpen(false)} canDismiss={() => !busy}
          initialFocusRef={initial} labelledBy="fixture-title" testId="fixture">
          <h2 id="fixture-title">Fixture modal</h2>
          <input ref={initial} aria-label="Modal input" />
          <button onClick={() => setBusy(value => !value)}>{busy ? "Release" : "Busy"}</button>
          <button onClick={() => setOpen(false)}>Close</button>
        </ModalShell>
      </main>;
    }
    createRoot(document.getElementById("root")).render(<Fixture />);
  ` },
  bundle: true, write: false, format: "iife", jsx: "automatic",
});

const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  await page.setContent('<div id="root"></div>');
  await page.addStyleTag({ content: css });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const opener = page.getByRole("button", { name: "Open modal" });
  await opener.click();
  const modal = page.getByRole("dialog", { name: "Fixture modal" });
  assert.equal(await page.locator("dialog:modal").count(), 1, "the shell activates a native modal");
  assert.equal(await modal.getAttribute("data-modal-shell"), "fixture");
  assert.equal(await modal.evaluate(element => getComputedStyle(element, "::backdrop").backgroundColor), "rgba(0, 0, 0, 0.45)");
  assert.equal(await modal.getByRole("textbox", { name: "Modal input" }).evaluate(element => element === document.activeElement), true, "initial focus is applied");
  await page.getByRole("button", { name: "Busy" }).click();
  await page.keyboard.press("Escape");
  assert.equal(await modal.isVisible(), true, "busy modal rejects Escape dismissal");
  await page.mouse.click(5, 5);
  assert.equal(await modal.isVisible(), true, "busy modal rejects backdrop dismissal");
  await page.getByRole("button", { name: "Release" }).click();
  assert.equal(await modal.isVisible(), true, "busy dismissal state remains available after release");
  await page.keyboard.press("Escape");
  await modal.waitFor({ state: "hidden" });

  await opener.click();
  await page.getByRole("dialog", { name: "Fixture modal" }).waitFor();
  const close = await modal.getByRole("button", { name: "Close" }).boundingBox();
  await page.mouse.move(close.x + close.width / 2, close.y + close.height / 2);
  await page.mouse.down();
  await page.mouse.move(5, 5);
  await page.mouse.up();
  assert.equal(await modal.isVisible(), true, "a pointer that started inside does not dismiss on release");
  await page.mouse.click(5, 5);
  await modal.waitFor({ state: "hidden" });
  assert.equal(await opener.evaluate(element => element === document.activeElement), true, "focus returns to the opener");
  console.log("PASS ModalShell native activation, backdrop, initial focus, busy dismissal, and focus restoration");
} finally {
  await browser.close();
}
