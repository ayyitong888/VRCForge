import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import { build } from "esbuild";
import postcss from "postcss";
import tailwind from "tailwindcss";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const bundle = await build({
  stdin: {
    resolveDir: process.cwd(),
    loader: "tsx",
    contents: `
      import { createRoot } from "react-dom/client";
      import { ConversationCard } from "./src/components/chat/conversation-card";
      import { ChatPositionRail } from "./src/components/chat/chat-position-rail";
      import { initializeI18n, setLocale } from "./src/i18n";
      window.setLocale = setLocale;
      const start = Date.now() - 70000;
      const event = (kind, sequence, payload) => ({
        id: "event-" + sequence, kind, sequence, payload, timestamp: new Date(start + 1000 * sequence).toISOString(),
      });
      const reply = "检查已完成。\\n\\n~~~text\\nstatus = ready\\n~~~";
      const history = {id: "history", type: "agent", response: {
        clientTurnId: "previous", plan: {nextStep: "done", reply},
        memoryUsage: [{id: "layout", text: "使用紧凑的布局。"}],
        timeline: [
          event("reasoning", 0, {regime: "raw", itemId: "steps", durationMs: 3000, summary: "核对项目中的组件和连接状态。"}),
          event("tool_result", 1, {tool: "vrcforge_core_upgrade_status", status: "ok", summary: "Core 2.0.0"}),
          event("assistant", 2, {phase: "final_answer", authorRole: "model", summary: reply}),
        ],
      }};
      const live = {id: "live", type: "streaming", clientTurnId: "checking", text: "", phase: "running_tool",
        createdAt: new Date(start).toISOString(), phaseStartedAt: new Date(start + 5000).toISOString(),
        timeline: [event("tool_call", 5, {tool: "vrcforge_core_upgrade_status", status: "started"})]};
      initializeI18n().then(() => createRoot(document.getElementById("root")).render(
        <main className="text-foreground"><div><div className="bg-workspace relative" style={{minHeight: "100vh", padding: 32}}>
          <ChatPositionRail markers={["previous", "checking"].map(key => ({key, id: key, preview: key}))} scrollContainerRef={{current:null}} />
          <div className="mx-auto max-w-3xl space-y-6">
            <ConversationCard item={{id:"message", type:"user", text:"A sent message."}}/>
            <ConversationCard item={history} />
            <ConversationCard item={live} streamingStatus={{nowMs: start + 70000}} />
          </div>
        </div></div></main>
      ));
    `,
  },
  bundle: true, write: false, format: "iife", platform: "browser", jsx: "automatic",
});
const theme = process.env.VRCFORGE_PALETTE_BASELINE
  ? execFileSync("git", ["show", `${process.env.VRCFORGE_PALETTE_BASELINE}:src/theme.css`], { encoding: "utf8" })
  : readFileSync("src/theme.css", "utf8");
const cssSource = readFileSync("src/styles.css", "utf8").replace('@import "./theme.css";', theme);
const css = (await postcss([tailwind("tailwind.config.ts")]).process(cssSource, { from: "src/styles.css" })).css;
const luminance = (rgb) => rgb.reduce((total, value, index) => {
  const channel = value / 255;
  return total + (channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4) * [0.2126, 0.7152, 0.0722][index];
}, 0);
function contrast(a, b) {
  const [low, high] = [luminance(a), luminance(b)].sort((a, b) => a - b);
  return (high + 0.05) / (low + 0.05);
}
const browser = await chromium.launch({ channel: "msedge", headless: true });
try {
  const page = await browser.newPage({viewport: {width: 1080, height: 850}});
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.setContent('<div id="root"></div>');
  await page.addStyleTag({ content: css });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const bubble = page.locator("[data-user-message-bubble]");
  await bubble.waitFor();
  const fills = new Set();
  for (const scheme of ["light", "dark"]) {
    for (const palette of ["default", "forest", "custom"]) {
      await page.evaluate(([scheme, palette]) => {
        const root = document.documentElement;
        root.dataset.theme = scheme;
        root.dataset.vrcforgePalette = palette;
        root.style.setProperty("--vrcforge-custom-accent-h", "312");
        root.style.setProperty("--vrcforge-custom-accent-s", "74%");
        root.style.setProperty("--vrcforge-custom-accent-light-l", "48%");
        root.style.setProperty("--vrcforge-custom-accent-dark-l", "68%");
      }, [scheme, palette]);
      const colors = await bubble.evaluate((el) => {
        const style = getComputedStyle(el);
        const context = document.createElement("canvas").getContext("2d");
        const rgb = (color) => {
          context.fillStyle = color;
          context.fillRect(0, 0, 1, 1);
          return [...context.getImageData(0, 0, 1, 1).data].slice(0, 3);
        };
        return { background: rgb(style.backgroundColor), text: rgb(style.color) };
      });
      const [red, green, blue] = colors.background;
      const colored = palette === "forest" ? green > red + 12
        : palette === "custom" ? Math.min(red, blue) > green + 12
          : blue > red + 12;
      assert.ok(colored, `${scheme}/${palette} bubble uses its palette hue`);
      assert.ok(contrast(colors.background, colors.text) >= 4.5, `${scheme}/${palette} text remains readable`);
      fills.add(colors.background.join(","));
    }
  }
  assert.equal(fills.size, 6);
  await checkWallpaper(page);
  assert.deepEqual(errors, []);
  console.log("PASS: user bubbles use the default, forest, and custom accent colors in light and dark themes");
} finally {
  await browser.close();
}

async function checkWallpaper(page) {
  const previous = page.locator('[data-vrcforge-turn-card="previous"]');
  await previous.locator("button:has([data-chat-turn-elapsed])").click();
  await previous.locator("[data-reasoning] button").click();
  await previous.locator("[data-agent-tool-call-group] button").first().click();
  await previous.locator("[data-agent-tool-call-group] button[data-activity-toggle]").last().click();
  await previous.locator("[data-chat-message-actions] button[aria-controls]").click();
  await page.mouse.move(0, 0);
  const rail = page.locator("[data-chat-position-marker] span").first();
  assert.equal(await rail.evaluate(el => getComputedStyle(el).opacity), "0.36");
  const results = [];
  for (const [scheme, palette, locale] of [
    ["light", "default", "zh-CN"], ["dark", "default", "en-US"],
    ["light", "custom", "zh-TW"], ["dark", "custom", "ja-JP"],
  ]) {
    await page.evaluate(async ([scheme, palette, locale]) => {
      await window.setLocale(locale);
      const root = document.documentElement;
      const dark = scheme === "dark";
      const custom = palette === "custom";
      root.classList.toggle("dark", dark && custom);
      root.dataset.theme = scheme;
      root.dataset.vrcforgePalette = palette;
      root.dataset.vrcforgeCustomSurfaces = custom ? "active" : "";
      // At the supported saturation limit, blue gives the darkest light surface and yellow the brightest dark one.
      root.style.setProperty("--vrcforge-custom-surface-h", dark ? "60" : "240");
      root.style.setProperty("--vrcforge-custom-surface-s", "50%");
      root.style.setProperty("--vrcforge-custom-surface-muted-s", "27.5%");
      root.style.setProperty("--vrcforge-custom-surface-l", dark ? "99.6%" : "0.4%");
      root.dataset.vrcforgeWallpaper = "active";
      root.dataset.vrcforgeWallpaperScope = custom ? "app" : "workspace";
      root.style.setProperty("--vrcforge-wallpaper-scrim", "0.8");
      const patch = dark ? "white" : "black";
      root.style.setProperty("--vrcforge-background-image",
        "linear-gradient(110deg, #4587a2, " + patch + " 12% 76%, #925495)");
      await Promise.all(document.getAnimations().filter(animation => animation instanceof CSSTransition)
        .map(transition => transition.finished));
    }, [scheme, palette, locale]);
    const active = page.locator('[data-vrcforge-turn-card="checking"]');
    const label = active.locator(".chat-current-activity__label[data-active]");
    await label.waitFor();
    assert.ok(await label.evaluate(el => el.textContent.trim() && el.scrollWidth <= el.clientWidth), locale);
    const shots = process.env.VRCFORGE_UX_SCREENSHOTS;
    if (shots) await page.screenshot({path: shots + "/wallpaper-" + scheme + "-" + palette + ".png"});

    // Sample the real composited paint without glyph antialiasing. Expose the whole gradient
    // at mid-sweep, including both muted ends and the brightest/darkest center.
    await active.evaluate(el => {
      const label = el.querySelector(".chat-current-activity__label");
      label.style.cssText = "animation: none; background-position: 50% 0; background-clip: border-box";
      for (const text of el.querySelectorAll("[data-chat-phase-elapsed], [data-chat-turn-elapsed], [data-agent-operation-summary-status].text-warning")) {
        text.style.backgroundColor = "currentColor";
      }
    });
    const pixels = await active.evaluate(async (el, png) => {
      const image = new Image();
      image.src = "data:image/png;base64," + png;
      await image.decode();
      const canvas = document.createElement("canvas");
      canvas.width = image.width;
      canvas.height = image.height;
      const ctx = canvas.getContext("2d");
      ctx.drawImage(image, 0, 0);
      const pixel = (x, y) => [...ctx.getImageData(x, y, 1, 1).data].slice(0, 3);
      const line = selector => {
        const node = el.querySelector(selector);
        const {left, top, width, height} = node.getBoundingClientRect();
        node.removeAttribute("style");
        return Array.from({length: Math.floor(width) - 2}, (_, i) => pixel(left + 1 + i, top + height / 2));
      };
      const {left, top} = el.getBoundingClientRect();
      return {background: pixel(left - 4, top + 2), muted: line("[data-chat-phase-elapsed]")[1],
        elapsed: line("[data-chat-turn-elapsed]")[1], warning: line("[data-agent-operation-summary-status].text-warning")[1],
        sweep: line(".chat-current-activity__label")};
    }, (await page.screenshot()).toString("base64"));
    const ratio = color => contrast(pixels.background, color);
    const summary = {scheme, palette, locale, background: pixels.background, muted: ratio(pixels.muted),
      elapsed: ratio(pixels.elapsed), warning: ratio(pixels.warning), center: ratio(pixels.sweep[Math.floor(pixels.sweep.length / 2)]),
      minimum: Math.min(...pixels.sweep.map(ratio))};
    console.log("Wallpaper", JSON.stringify(summary));
    results.push(summary);
  }
  for (const result of results) {
    assert.ok(Math.min(result.muted, result.elapsed, result.warning, result.minimum) >= 4.5, JSON.stringify(result));
    assert.ok(result.center > result.muted, "the moving highlight increases contrast");
  }
  assert.equal(await rail.evaluate(el => getComputedStyle(el).opacity), "0.55");
  const panels = previous.locator("[data-agent-invocation-output-card], .markdown-code-block, [data-chat-memory-panel], [data-reasoning] [data-agent-process-content]");
  const surfaces = await panels.evaluateAll(nodes => nodes.map(el => {
    const style = getComputedStyle(el);
    return [style.backgroundColor, style.backdropFilter];
  }));
  assert.equal(surfaces.length, 4);
  assert.ok(surfaces.every(([fill, blur]) => fill.endsWith(", 0.92)") && blur === "blur(6px)"), JSON.stringify(surfaces));
  assert.equal(await previous.locator("[data-agent-invocation-output-card]").evaluate(el => getComputedStyle(el.parentElement).borderLeftWidth), "0px");
}
