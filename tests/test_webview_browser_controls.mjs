import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const config = JSON.parse(readFileSync(new URL("../src-tauri/tauri.conf.json", import.meta.url)));
const chrome = readFileSync(new URL("../src-tauri/src/webview_chrome.rs", import.meta.url), "utf8");
const styles = readFileSync(new URL("../src/styles.css", import.meta.url), "utf8");

assert.equal(config.app.windows[0].zoomHotkeysEnabled, false);
assert.match(chrome, /settings\.SetIsZoomControlEnabled\(false\)\?/);
assert.match(chrome, /if let Ok\(settings5\) = settings\.cast::<ICoreWebView2Settings5>\(\) \{\s+settings5\.SetIsPinchZoomEnabled\(false\)\?/);
assert.match(chrome, /if let Ok\(settings4\) = settings\.cast::<ICoreWebView2Settings4>\(\) \{\s+settings4\.SetIsPasswordAutosaveEnabled\(false\)\?;\s+settings4\.SetIsGeneralAutofillEnabled\(false\)\?/);
assert.match(styles, /input::-ms-reveal,\s*input::-ms-clear\s*\{\s*display:\s*none;/);

console.log("PASS WebView2 browser controls");
