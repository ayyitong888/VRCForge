import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");

const bundle = await build({
  stdin: {
    resolveDir: process.cwd(),
    loader: "tsx",
    contents: `
      import React, { useEffect, useState } from "react";
      import { createRoot } from "react-dom/client";
      import { useDashboardProjectSelection } from "./src/app/navigation/use-dashboard-project-selection";

      import { mockIPC } from "@tauri-apps/api/mocks";

      const params = new URLSearchParams(location.search);
      window.__fixtureSelectionCalls = [];
      window.commands = [];
      if (!params.has("http")) mockIPC(async (command, { request }) => {
        window.commands.push(command);
        if (command === "refresh_unity_readiness") return { health: { connected: true } };
        if (command !== "select_unity_project") throw Error("Unexpected IPC " + command);
        const { projectPath } = request;
        window.__fixtureSelectionCalls.push(projectPath);
        if (projectPath === "/fixture/a") {
          await new Promise(resolve => { window.__resolveFixtureA = resolve; });
        }
        if (params.has("mismatch")) return { selectedProjectPath: "/fixture/different" };
        if (!params.has("verify")) {
          window.dispatchEvent(new CustomEvent("fixture-runtime-selected", { detail: projectPath }));
        }
        return { selectedProjectPath: projectPath };
      });
      const applyConfirmedHealth = (endpoint, health) => { window.health = health; };
      function Fixture() {
        const restored = new URLSearchParams(window.location.search).has("restored");
        const [projectPath, setProjectPath] = useState("/fixture/original");
        const [confirmedProjectPath, setConfirmedProjectPath] = useState(restored ? "" : "/fixture/original");
        const [projectType, setProjectType] = useState("unity");
        const [activeChatId, setActiveChatId] = useState(restored ? "chat-1" : "");
        const [navigationOnly, setNavigationOnly] = useState(false);
        const [runtimeConnected, setRuntimeConnected] = useState(!restored);
        const [error, setError] = useState("");
        const [navigations, setNavigations] = useState([]);
        useEffect(() => {
          const onSelected = (event) => setConfirmedProjectPath(event.detail);
          window.addEventListener("fixture-runtime-selected", onSelected);
          return () => window.removeEventListener("fixture-runtime-selected", onSelected);
        }, []);
        useDashboardProjectSelection({
          endpoint: location.origin,
          runtimeConnected,
          projectPath,
          projectType,
          activeChatId,
          navigationOnly,
          confirmedProjectPath,
          onConfirmedProjectPath: (path) => {
            setNavigations((current) => [...current, path]);
            setProjectPath(path);
          },
          applyConfirmedHealth,
          setError,
        });
        return <>
          <button id="external-c" onClick={() => window.dispatchEvent(new CustomEvent("fixture-runtime-selected", { detail: "/fixture/external" }))}>external</button>
          <button id="pick-a" onClick={() => setProjectPath("/fixture/a")}>A</button>
          <button id="pick-b" onClick={() => setProjectPath("/fixture/b")}>B</button>
          <button id="pick-original" onClick={() => setProjectPath("/fixture/original")}>original</button>
          <button id="disconnect" onClick={() => setRuntimeConnected(false)}>disconnect</button>
          <button id="connect" onClick={() => setRuntimeConnected(true)}>connect</button>
          <button id="existing-chat" onClick={() => setActiveChatId("chat-1")}>existing chat</button>
          <button id="same-project-chat" onClick={() => setActiveChatId("chat-2")}>same project, another chat</button>
          <button id="general" onClick={() => setProjectType("general")}>general</button>
          <button id="clear-project" onClick={() => setProjectPath("")}>clear project</button>
          <button id="open-deep-link" onClick={() => { setNavigationOnly(true); setActiveChatId("linked"); setProjectPath("/fixture/linked"); }}>open link</button>
          <button id="confirm-deep-link-project" onClick={() => setNavigationOnly(false)}>manual action</button>
          <output id="error">{error}</output>
          <pre id="state">{JSON.stringify({ projectPath, confirmedProjectPath, projectType, activeChatId, runtimeConnected, navigations })}</pre>
        </>;
      }
      createRoot(document.getElementById("root")).render(<Fixture />);
    `,
  },
  bundle: true,
  write: false,
  format: "iife",
  platform: "browser",
  define: { "import.meta.url": JSON.stringify("http://fixture.test/selection.js") },
});

const server = createServer((_request, response) => {
  response.setHeader("Content-Type", "text/html; charset=utf-8");
  response.end(`<!doctype html><div id="root"></div><script>${bundle.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`);
});

let browser;
try {
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  browser = await chromium.launch({ channel: "msedge", headless: true });

  const readState = async (page) => JSON.parse(await page.locator("#state").textContent());
  const openFixture = async (query = "") => {
    const page = await browser.newPage();
    page.setDefaultTimeout(5000);
    await page.goto(`http://127.0.0.1:${server.address().port}/${query}`);
    await page.locator("#state").waitFor();
    return page;
  };

  {
    const page = await openFixture();
    await page.locator("#external-c").click();
    await page.waitForFunction(() => JSON.parse(document.querySelector("#state").textContent).navigations.length === 1);
    const state = await readState(page);
    assert.equal(state.projectPath, "/fixture/external");
    assert.deepEqual(state.navigations, ["/fixture/external"]);
    assert.deepEqual(await page.evaluate(() => window.__fixtureSelectionCalls), []);
    await page.close();
  }

  {
    const page = await openFixture("?restored");
    assert.deepEqual(await page.evaluate(() => window.__fixtureSelectionCalls), []);
    await page.locator("#connect").click();
    await page.waitForFunction(() => JSON.parse(document.querySelector("#state").textContent).confirmedProjectPath === "/fixture/original", undefined, { timeout: 3000 });
    assert.deepEqual(await page.evaluate(() => window.__fixtureSelectionCalls), ["/fixture/original"]);
    await page.close();
  }

  {
    const page = await openFixture();
    await page.locator("#open-deep-link").click();
    const linked = await readState(page);
    assert.equal(linked.projectPath, "/fixture/linked");
    assert.equal(linked.activeChatId, "linked");
    assert.equal(linked.confirmedProjectPath, "/fixture/original");
    assert.deepEqual(await page.evaluate(() => window.__fixtureSelectionCalls), [], "deep-link navigation does not select a backend project");
    await page.locator("#confirm-deep-link-project").click();
    await page.waitForFunction(() => window.__fixtureSelectionCalls.includes("/fixture/linked"));
    await page.close();
  }

  {
    const page = await openFixture();
    await page.locator("#existing-chat").click();
    await page.locator("#external-c").click();
    await page.waitForFunction(() => JSON.parse(document.querySelector("#state").textContent).confirmedProjectPath === "/fixture/external");
    assert.deepEqual(await page.evaluate(() => window.__fixtureSelectionCalls), []);
    await page.locator("#same-project-chat").click();
    await page.waitForFunction(() => JSON.parse(document.querySelector("#state").textContent).confirmedProjectPath === "/fixture/original", undefined, { timeout: 3000 });
    const state = await readState(page);
    assert.equal(state.activeChatId, "chat-2");
    assert.equal(state.projectPath, "/fixture/original");
    assert.deepEqual(state.navigations, []);
    assert.deepEqual(await page.evaluate(() => window.__fixtureSelectionCalls), ["/fixture/original"]);
    await page.close();
  }

  {
    const page = await openFixture();
    await page.locator("#disconnect").click();
    await page.locator("#pick-b").click();
    assert.deepEqual(await page.evaluate(() => window.__fixtureSelectionCalls), []);
    await page.locator("#connect").click();
    await page.waitForFunction(() => (window.__fixtureSelectionCalls || []).includes("/fixture/b"));
    assert.deepEqual(await page.evaluate(() => window.__fixtureSelectionCalls), ["/fixture/b"]);
    await page.close();
  }

  {
    const page = await openFixture();
    await page.locator("#existing-chat").click();
    await page.locator("#external-c").click();
    await new Promise((resolve) => setTimeout(resolve, 30));
    let state = await readState(page);
    assert.equal(state.projectPath, "/fixture/original");
    assert.deepEqual(state.navigations, []);
    await page.locator("#general").click();
    await page.locator("#external-c").click();
    await new Promise((resolve) => setTimeout(resolve, 30));
    state = await readState(page);
    assert.equal(state.projectType, "general");
    assert.deepEqual(state.navigations, []);
    await page.close();
  }

  {
    const page = await openFixture();
    await page.locator("#pick-a").click();
    await page.waitForFunction(() => (window.__fixtureSelectionCalls || []).includes("/fixture/a"));
    await page.locator("#pick-b").click();
    await page.evaluate(() => window.__resolveFixtureA());
    await page.waitForFunction(() => (window.__fixtureSelectionCalls || []).includes("/fixture/b"));
    await new Promise((resolve) => setTimeout(resolve, 30));
    const state = await readState(page);
    assert.equal(state.projectPath, "/fixture/b", "an old A acknowledgement must not navigate back from B");
    assert.deepEqual(state.navigations, []);
    assert.deepEqual(await page.evaluate(() => window.__fixtureSelectionCalls), ["/fixture/a", "/fixture/b"]);
    await page.close();
  }

  for (const mode of ["general", "clear-project"]) {
    const page = await openFixture();
    await page.locator(`#${mode}`).click();
    await page.locator("#external-c").click();
    await new Promise((resolve) => setTimeout(resolve, 30));
    const state = await readState(page);
    assert.deepEqual(state.navigations, [], "an unbound or general task must remain unbound");
    assert.deepEqual(await page.evaluate(() => window.__fixtureSelectionCalls), []);
    if (mode === "clear-project") assert.equal(state.projectPath, "");
    await page.close();
  }

  {
    const page = await openFixture();
    await page.locator("#pick-a").click();
    await page.waitForFunction(() => Boolean(window.__resolveFixtureA));
    await page.locator("#pick-original").click();
    await page.evaluate(() => window.__resolveFixtureA());
    await page.waitForFunction(() => window.__fixtureSelectionCalls.length === 2
      && JSON.parse(document.querySelector("#state").textContent).confirmedProjectPath === "/fixture/original", undefined, { timeout: 3000 });
    const state = await readState(page);
    assert.equal(state.projectPath, "/fixture/original");
    assert.equal(state.confirmedProjectPath, "/fixture/original");
    assert.deepEqual(state.navigations, []);
    assert.deepEqual(await page.evaluate(() => window.__fixtureSelectionCalls), ["/fixture/a", "/fixture/original"]);
    await page.close();
  }

  {
    const page = await openFixture();
    await page.locator("#pick-a").click();
    await page.waitForFunction(() => Boolean(window.__resolveFixtureA));
    await page.locator("#external-c").click();
    await page.waitForFunction(() => JSON.parse(document.querySelector("#state").textContent).projectPath === "/fixture/external");
    await page.evaluate(() => window.__resolveFixtureA());
    await page.waitForFunction(() => window.__fixtureSelectionCalls.length === 2
      && JSON.parse(document.querySelector("#state").textContent).confirmedProjectPath === "/fixture/external", undefined, { timeout: 3000 });
    const state = await readState(page);
    assert.equal(state.projectPath, "/fixture/external");
    assert.deepEqual(state.navigations, ["/fixture/external"]);
    assert.deepEqual(await page.evaluate(() => window.__fixtureSelectionCalls), ["/fixture/a", "/fixture/external"]);
    await page.close();
  }

  {
    const page = await openFixture("?verify");
    await page.locator("#pick-a").click();
    await page.waitForFunction(() => Boolean(window.__resolveFixtureA));
    assert.deepEqual(await page.evaluate(() => window.commands), ["select_unity_project"]);
    await page.evaluate(() => window.__resolveFixtureA());
    await page.waitForFunction(() => window.health?.connected);
    assert.deepEqual(await page.evaluate(() => window.commands), ["select_unity_project", "refresh_unity_readiness"]);
    await page.close();
  }
  {
    const page = await openFixture("?mismatch");
    await page.locator("#pick-b").click();
    await page.getByText(/did not confirm the selected Unity project/).waitFor();
    assert.deepEqual(await page.evaluate(() => window.commands), ["select_unity_project"]);
    assert.equal((await readState(page)).confirmedProjectPath, "/fixture/original");
    await page.close();
  }
  {
    const page = await openFixture("?http");
    const calls = [];
    await page.route("**/api/**", route => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      calls.push([request.method(), path, request.postData() && request.postDataJSON()]);
      return route.fulfill({ json: path === "/api/state"
        ? { selectedProjectPath: "/FIXTURE/B" } : { health: { connected: true } } });
    });
    await page.locator("#pick-b").click();
    await page.waitForFunction(() => window.health?.connected);
    assert.deepEqual(calls, [
      ["POST", "/api/state", { projectPath: "/fixture/b" }],
      ["POST", "/api/app/unity/readiness/refresh", null],
    ]);
    await page.close();
  }

  console.log("PASS: restored and switched Unity chats synchronize their exact project; external choices and stale acknowledgements respect the visible conversation.");
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
