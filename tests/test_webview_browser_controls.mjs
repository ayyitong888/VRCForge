import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { chromium } from "playwright";

test("Windows WebView2 settings are disabled in the native host contract", () => {
  const config = JSON.parse(readFileSync(new URL("../src-tauri/tauri.conf.json", import.meta.url)));
  const chrome = readFileSync(new URL("../src-tauri/src/webview_chrome.rs", import.meta.url), "utf8");
  assert.equal(config.app.windows[0].zoomHotkeysEnabled, false);
  assert.match(chrome, /settings\.SetIsZoomControlEnabled\(false\)\?/);
  assert.match(chrome, /if let Ok\(settings5\) = settings\.cast::<ICoreWebView2Settings5>\(\) \{\s+settings5\.SetIsPinchZoomEnabled\(false\)\?/);
  assert.match(chrome, /if let Ok\(settings4\) = settings\.cast::<ICoreWebView2Settings4>\(\) \{\s+settings4\.SetIsPasswordAutosaveEnabled\(false\)\?;\s+settings4\.SetIsGeneralAutofillEnabled\(false\)\?/);
});

test("the browser accepts the reveal and clear pseudo-element rules", async () => {
  const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  try {
    const page = await browser.newPage();
    await page.setContent('<input type="password"><input type="text">');
    const style = await page.addStyleTag({ path: "src/styles.css" });
    // Edge does not expose computed styles for its private controls. Check the
    // parsed CSSOM, including later rules, independently of native policy.
    const displays = await style.evaluate(el => ["::-ms-reveal", "::-ms-clear"].map(pseudo => {
      const selector = "input" + pseudo;
      const rules = [...el.sheet.cssRules].filter(rule => rule instanceof CSSStyleRule &&
        rule.selectorText.split(",").some(item => item.trim() === selector) && rule.style.display);
      return rules.at(-1)?.style.display;
    }));
    assert.deepEqual(displays, ["none", "none"]);
  } finally {
    await browser.close();
  }
});
