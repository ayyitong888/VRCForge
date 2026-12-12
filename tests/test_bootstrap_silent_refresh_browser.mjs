import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const ts = require('typescript');
const source = await readFile('src/App.tsx', 'utf8');
const sourceFile = ts.createSourceFile('App.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
const connection = ts.transpileModule(
  await readFile('src/features/connection/use-runtime-connection.ts', 'utf8'),
  { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS } },
).outputText;

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

function makeHarness() {
  const calls = [];
  const applied = [];
  const noop = () => {};
  const modules = {
    react: {
      useCallback: fn => fn, useEffect: noop, useRef: current => ({ current }),
      useState(initial) {
        let current = typeof initial === 'function' ? initial() : initial;
        return [current, value => {
          current = typeof value === 'function' ? value(current) : value;
          if (current?.health) applied.push(current);
        }];
      },
    },
    'react-i18next': { useTranslation: () => ({ t: key => key }) },
    '@tauri-apps/api/core': { invoke: async command => command === 'start_backend'
      ? { mode: 'starting', endpoint: 'endpoint-B' } : undefined },
    '@tauri-apps/api/event': {},
    '../../lib/app-runtime': { FALLBACK_ENDPOINT: 'endpoint-A', isTauriRuntime: () => true,
      isRuntimeSessionVerificationError: () => false },
    '../../lib/startup-splash': { reportStartupStatus: noop },
    '../../lib/api': {
      setAppSessionToken: noop,
      fetchBootstrap(target, options) {
        const item = deferred();
        calls.push({ target, item, options });
        return item.promise;
      },
    },
  };
  const exports = {};
  new Function('exports', 'require', 'window', connection)(exports, id => modules[id], {});
  const actions = exports.useRuntimeConnection({ setError: noop, onEndpointChanged: noop, actionErrorMessage: noop });
  return { ...actions, calls, applied };
}

const h = makeHarness();
const concurrent = Array.from({ length: 20 }, () => h.refreshSilently('endpoint-A'));
assert.equal(h.calls.length, 1, 'overlapping silent refreshes must use one active request');
h.calls[0].item.resolve({ id: 'first', health: { projects: { projects: [] } } });
await new Promise((resolve) => setImmediate(resolve));
assert.equal(h.calls.length, 2, 'overlapping refreshes must leave one latest follow-up');
h.calls[1].item.resolve({ id: 'latest', health: { projects: { projects: [] } } });
await Promise.all(concurrent);
assert.deepEqual(h.applied.map((item) => item.id), ['first', 'latest'], 'same-target coalescing must preserve progress and the latest follow-up');

const steadyPolling = makeHarness();
const firstPoll = steadyPolling.refreshSilently('endpoint-A');
const firstPollBurst = Array.from({ length: 8 }, () => steadyPolling.refreshSilently('endpoint-A'));
assert.equal(steadyPolling.calls.length, 1, 'polls during one fetch must coalesce');
steadyPolling.calls[0].item.resolve({ id: 'progress-1', health: { projects: { projects: [] } } });
await new Promise((resolve) => setImmediate(resolve));
assert.deepEqual(steadyPolling.applied.map((item) => item.id), ['progress-1'], 'a continuous same-target poll stream must not invalidate every response');
assert.equal(steadyPolling.calls.length, 2, 'one latest poll should follow the active fetch');
const secondPollBurst = Array.from({ length: 8 }, () => steadyPolling.refreshSilently('endpoint-A'));
steadyPolling.calls[1].item.resolve({ id: 'progress-2', health: { projects: { projects: [] } } });
await new Promise((resolve) => setImmediate(resolve));
assert.deepEqual(steadyPolling.applied.map((item) => item.id), ['progress-1', 'progress-2']);
assert.equal(steadyPolling.calls.length, 3);

steadyPolling.calls[2].item.resolve({ id: 'latest', health: { projects: { projects: [] } } });
await Promise.all([firstPoll, ...firstPollBurst, ...secondPollBurst]);
assert.equal(steadyPolling.applied.at(-1).id, 'latest');

const session = makeHarness();
const oldTarget = session.refreshSilently('endpoint-A');
await session.startRuntime({ waitForBootstrap: false, retry: true });
const newTarget = session.refreshSilently('endpoint-B');
assert.equal(session.calls.length, 1);
session.calls[0].item.resolve({ id: 'old-session', health: { projects: { projects: [] } } });
await new Promise((resolve) => setImmediate(resolve));
assert.equal(session.calls.length, 2, 'a target change during an active fetch must queue the new endpoint');
assert.equal(session.calls[1].target, 'endpoint-B');
session.calls[1].item.resolve({ id: 'new-session', health: { projects: { projects: [] } } });
await Promise.all([oldTarget, newTarget]);
assert.deepEqual(session.applied.map((item) => item.id), ['new-session']);

const foregroundRace = makeHarness();
const firstSilent = foregroundRace.refreshSilently('endpoint-A');
const foreground = foregroundRace.refresh('endpoint-A');
const duringForeground = foregroundRace.refreshSilently('endpoint-A');
assert.equal(foregroundRace.calls.length, 2);
foregroundRace.calls[0].item.resolve({ id: 'stale-silent', health: { projects: { projects: [] } } });
await Promise.all([firstSilent, duringForeground]);
assert.deepEqual(foregroundRace.applied, [], 'silent result superseded by foreground refresh must not apply');
foregroundRace.calls[1].item.resolve({ id: 'foreground', health: { projects: { projects: [] } } });
await foreground;
await new Promise((resolve) => setImmediate(resolve));
assert.equal(foregroundRace.calls.length, 3, 'silent trigger during foreground request must run once afterward');

foregroundRace.calls[2].item.resolve({ id: 'latest-after-foreground', health: { projects: { projects: [] } } });
await new Promise((resolve) => setImmediate(resolve));
assert.deepEqual(foregroundRace.applied.map((item) => item.id), ['foreground', 'latest-after-foreground']);

for (const { options } of [...h.calls, ...foregroundRace.calls]) {
  assert.equal(options.deferAgentCatalog, true);
  assert.equal(options.includeContinuations, false);
}

const switching = makeHarness();
const stale = switching.refreshSilently();
await switching.startRuntime({ waitForBootstrap: false, retry: true });
switching.calls[0].item.resolve({ id: 'stale-before-ready', health: {} });
await stale;
assert.deepEqual(switching.applied, [], 'old endpoint cannot commit while the new endpoint is starting');
void switching.refreshSilently('endpoint-A');
void switching.refresh('endpoint-A');
assert.equal(switching.calls.length, 1, 'callbacks retained by the previous screen cannot restart reads for A');
const currentRead = switching.refresh('endpoint-B');
switching.calls[1].item.resolve({ id: 'new', health: {} });
await currentRead;
switching.applyConfirmedHealth('endpoint-A', { stale: true });
assert.deepEqual(switching.applied.map(item => item.id), ['new'], 'old Unity health must not patch the new endpoint');
switching.applyConfirmedHealth('endpoint-B', { ok: true });
assert.equal(switching.applied.at(-1).health.ok, true);

let runBoundaryEffect;
const findRunBoundaryEffect = (node) => {
  if (ts.isCallExpression(node) && node.expression.getText(sourceFile) === 'useEffect') {
    const dependencies = node.arguments[1];
    if (dependencies && ts.isArrayLiteralExpression(dependencies)
      && dependencies.elements.some((item) => item.getText(sourceFile) === 'chatRunSending')) {
      runBoundaryEffect = node.arguments[0].getText(sourceFile);
    }
  }
  if (!runBoundaryEffect) ts.forEachChild(node, findRunBoundaryEffect);
};
findRunBoundaryEffect(sourceFile);
assert.ok(runBoundaryEffect, 'App must refresh the configuration lease at chat run boundaries');
const previousChatRunSendingRef = { current: null };
const boundaryRefreshes = [];
const runBoundary = new Function(
  'chatRunSending', 'runtimeConnected', 'endpoint', 'previousChatRunSendingRef', 'refreshSilently',
  'probeWorkspaceUnity', 'scopedUnityReadiness',
  `(${runBoundaryEffect})();`,
);
const renderBoundary = (sending, connected, endpoint = 'endpoint-A') => runBoundary(
  sending, connected, endpoint, previousChatRunSendingRef, () => boundaryRefreshes.push(endpoint),
  false, { refresh: () => assert.fail('this fixture has no scoped Unity project') },
);
renderBoundary(false, false);
renderBoundary(false, true);
assert.deepEqual(boundaryRefreshes, [], 'accepting the initial bootstrap must not fetch a second one');
renderBoundary(true, true);
renderBoundary(false, true);
assert.deepEqual(boundaryRefreshes, ['endpoint-A', 'endpoint-A'], 'send and terminal boundaries refresh the lease');
renderBoundary(false, false);
renderBoundary(false, true, 'endpoint-B');
assert.equal(boundaryRefreshes.length, 2, 'reconnect bootstrap already carries the current lease');
renderBoundary(true, true, 'endpoint-B');
assert.equal(boundaryRefreshes.at(-1), 'endpoint-B', 'the next run uses the reconnected endpoint');
renderBoundary(true, false, 'endpoint-B');
renderBoundary(true, true, 'endpoint-B');
assert.equal(boundaryRefreshes.length, 4, 'reconnecting with an active run still checks its configuration lease');
renderBoundary(true, true, 'endpoint-C');
assert.equal(boundaryRefreshes.at(-1), 'endpoint-C', 'an endpoint change with an active run refreshes the new lease');

console.log(JSON.stringify({ status: 'passed', coalescedCalls: h.calls.length, staleSessionSuppressed: true }));
