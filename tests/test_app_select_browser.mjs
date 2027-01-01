import assert from "node:assert/strict";
import { readFile, readdir } from "node:fs/promises";
import { createServer } from "node:http";
import { build } from "esbuild";
import { chromium } from "playwright";
import ts from "typescript";
import postcss from "postcss";
import tailwindcss from "tailwindcss";
import { appSelectOption, openAppSelect } from "./fixtures/app-select.mjs";

// Keep the repository-wide structural constraint separate from interaction tests.
// Parse JSX and createElement calls so examples in strings/comments are harmless.
for (const file of await readdir("src", { recursive: true })) {
  if (!file.endsWith(".tsx") && !file.endsWith(".ts")) continue;
  const tree = ts.createSourceFile(file, await readFile(`src/${file}`, "utf8"), ts.ScriptTarget.Latest);
  function visit(node) {
    if (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) {
      if (ts.isIdentifier(node.tagName)) assert.notEqual(node.tagName.text, "select", file);
    } else if (ts.isCallExpression(node)) {
      const callee = ts.isPropertyAccessExpression(node.expression) ? node.expression.name : node.expression;
      const [type] = node.arguments;
      if (ts.isIdentifier(callee) && callee.text === "createElement" && type && ts.isStringLiteralLike(type)) {
        assert.notEqual(type.text, "select", file);
      }
    }
    ts.forEachChild(node, visit);
  }
  visit(tree);
}

const bundle = await build({
  stdin: {
    resolveDir: process.cwd(), loader: "tsx", contents: `
      import { useRef, useState } from "react";
      import { createRoot } from "react-dom/client";
      import { AppSelect } from "./src/components/ui/app-select";
      const options = [
        { value: "first", label: "First choice" },
        { value: "disabled", label: "Unavailable choice", disabled: true },
        { value: "third", label: "Third choice" },
        ...Array.from({length: 16}, (_, i) => ({ value: "option-" + i, label: "Choice " + i })),
      ];
      function Fixture() {
        const [value, setValue] = useState("first");
        const [modalValue, setModalValue] = useState("first");
        const dialog = useRef(null);
        return <main style={{padding: 24}}>
          <label>Page choice <AppSelect value={value} onValueChange={setValue} options={options} /></label>
          <AppSelect aria-label="Locked choice" disabled value="first" options={options} onValueChange={() => {}} />
          <button onClick={() => dialog.current.showModal()}>Open modal</button>
          <input type="number" aria-label="Quantity" defaultValue="7" style={{ width: 96, height: 28 }} />
          <dialog ref={dialog} style={{position: "fixed", inset: "auto 1rem 1rem auto", margin: 0, overflow: "visible", padding: 16}}>
            <label>Modal choice <AppSelect value={modalValue} onValueChange={setModalValue} options={options} /></label>
          </dialog>
        </main>;
      }
      createRoot(document.getElementById("root")).render(<Fixture />);
    `,
  },
  bundle: true, write: false, format: "iife", jsx: "automatic",
});
const css = await postcss([tailwindcss]).process(await readFile("src/styles.css", "utf8"), { from: "src/styles.css" });
const theme = await readFile("src/theme.css", "utf8");
const server = createServer((request, response) => {
  if (request.url === "/fixture.js") {
    response.writeHead(200, { "content-type": "text/javascript" });
    response.end(bundle.outputFiles[0].text);
  } else {
    response.writeHead(200, { "content-type": "text/html" });
    response.end(`<!doctype html><style>${theme}\n${css.css}</style><div id="root"></div><script src="/fixture.js"></script>`);
  }
});

await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage({ viewport: { width: 560, height: 420 } });
  page.setDefaultTimeout(5000);
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
  const control = page.getByRole("combobox", { name: "Page choice" });
  await control.waitFor();
  await page.keyboard.press("Tab");
  assert.equal(await control.evaluate((element) => element === document.activeElement), true);
  assert.notEqual(await control.evaluate((element) => getComputedStyle(element).boxShadow), "none");
  assert.equal(await page.getByRole("combobox", { name: "Locked choice" }).isDisabled(), true);

  await control.press("Space");
  const listbox = await openAppSelect(control);
  assert.equal(await listbox.evaluate((element) => element.parentElement === document.body), true);
  assert.equal(await appSelectOption(listbox, "first").getAttribute("aria-selected"), "true");
  const disabled = appSelectOption(listbox, "disabled");
  assert.equal(await disabled.isDisabled(), true);
  await disabled.dispatchEvent("click");
  assert.equal(await control.getAttribute("value"), "first");
  assert.equal(await listbox.isVisible(), true);

  const activeValue = () => control.evaluate((element) => document.getElementById(element.getAttribute("aria-activedescendant"))?.dataset.value);
  await control.press("ArrowDown");
  assert.equal(await activeValue(), "third", "keyboard navigation skips the disabled choice");
  await control.press("ArrowUp");
  assert.equal(await activeValue(), "first");
  await control.press("End");
  assert.equal(await activeValue(), "option-15");
  assert.ok(await listbox.evaluate((element) => element.scrollTop > 0), "an offscreen active choice scrolls into view");
  await control.press("Home");
  assert.equal(await activeValue(), "first");
  await control.press("ArrowDown");
  await control.press("Enter");
  assert.equal(await control.getAttribute("value"), "third");
  assert.equal(await control.getAttribute("aria-expanded"), "false");
  assert.equal(await control.evaluate((element) => element === document.activeElement), true);

  await control.press("ArrowDown");
  await control.press("Home");
  await control.press("Escape");
  assert.equal(await control.getAttribute("value"), "third", "Escape cancels the highlighted choice");
  assert.equal(await control.getAttribute("aria-expanded"), "false");
  await control.click();
  await page.mouse.click(550, 405);
  assert.equal(await control.getAttribute("aria-expanded"), "false");

  const quantity = page.getByRole("spinbutton", { name: "Quantity" });
  const size = await quantity.boundingBox();
  for (const fraction of [0.25, 0.75]) {
    await quantity.click({ position: { x: size.width - 8, y: size.height * fraction } });
    assert.equal(await quantity.inputValue(), "7", "the native spinner must not change a value on edge clicks");
  }
  await quantity.press("ArrowUp");
  assert.equal(await quantity.inputValue(), "8", "keyboard number editing remains available");

  await page.getByRole("button", { name: "Open modal" }).click();
  const modal = page.getByRole("dialog");
  const modalControl = modal.getByRole("combobox", { name: "Modal choice" });
  const modalListbox = await openAppSelect(modalControl);
  assert.equal(await modalListbox.evaluate((element) => element.parentElement?.matches("dialog:modal")), true);
  const triggerBounds = await modalControl.boundingBox();
  const panelBounds = await modalListbox.boundingBox();
  assert.ok(panelBounds.y >= 0 && panelBounds.y + panelBounds.height <= triggerBounds.y, "the modal popup flips above its trigger near the viewport bottom");
  await appSelectOption(modalListbox, "third").click();
  assert.equal(await modalControl.getAttribute("value"), "third");
  await modalControl.press("Space");
  await modalControl.press("Escape");
  assert.equal(await modalControl.getAttribute("aria-expanded"), "false");
  assert.equal(await modal.isVisible(), true, "Escape closes the picker before the native dialog");
  await modalControl.press("Escape");
  assert.equal(await modal.isVisible(), false);
  console.log("PASS AppSelect keyboard, disabled choices, scrolling, viewport placement, and native dialog portal");
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
