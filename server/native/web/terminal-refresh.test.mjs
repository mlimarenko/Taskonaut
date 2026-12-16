import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"
import { runInNewContext } from "node:vm"
import ts from "typescript"

// Exercise the actual load callback and EventSource effect without mounting the
// entire application. Only browser transport and API responses are controlled.
const source = ts.createSourceFile("main.tsx", readFileSync(new URL("./main.tsx", import.meta.url), "utf8"), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
let loadCallback, streamEffect
function visit(node) {
  if (ts.isVariableDeclaration(node) && node.name.getText(source) === "load"
      && node.initializer && ts.isCallExpression(node.initializer)
      && node.initializer.expression.getText(source) === "useCallback") {
    loadCallback = node.initializer.arguments[0]
  }
  if (ts.isCallExpression(node) && node.expression.getText(source) === "useEffect"
      && node.arguments[0]?.getText(source).includes("new EventSource(")) {
    assert.equal(streamEffect, undefined, "the conversation has one live stream effect")
    streamEffect = node.arguments[0]
  }
  ts.forEachChild(node, visit)
}
visit(source)
assert.ok(loadCallback)
assert.ok(streamEffect)
function compile(node, context) {
  const code = ts.transpileModule(`(${node.getText(node.getSourceFile()).replace(/^export\s+/, "")})`, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
  }).outputText
  return runInNewContext(code, context)
}

// The extracted callback does not inherit main.tsx imports or hook bindings.
// Compile the real definitions with one shared ApiError identity, rather than
// replacing recovery or access classification with always-successful stubs.
function definition(file, name, context = {}) {
  const unit = ts.createSourceFile(file, readFileSync(new URL(file, import.meta.url), "utf8"), ts.ScriptTarget.Latest, true, file.endsWith("tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS)
  let found
  for (const statement of unit.statements) {
    if (statement.name?.getText(unit) === name) found = statement
    if (ts.isVariableStatement(statement)) {
      const declaration = statement.declarationList.declarations.find(item => item.name.getText(unit) === name)
      if (declaration) found = declaration.initializer
    }
  }
  assert.ok(found, `${file} exports ${name}`)
  return compile(found, context)
}
const ApiError = definition("./api.ts", "ApiError")
const definitiveReadDenial = definition("./conversation-read-state.tsx", "definitiveReadDenial", { ApiError })
const transientReadFailure = definition("./polling.ts", "transientReadFailure", { ApiError })
const backgroundFailureLimit = definition("./polling.ts", "backgroundFailureLimit")
const backgroundRetryDelay = definition("./polling.ts", "backgroundRetryDelay", { backgroundFailureLimit })

function backgroundReads() {
  let failures = new Map(), nextId = 0
  const cleanups = []
  const context = { update: update => { failures = update(failures) } }
  // Only the hook scheduler is controlled. Classification, source ownership,
  // failure counting, retry dispatch and cleanup execute production code.
  const useBackgroundRead = definition("./background-read-state.tsx", "useBackgroundRead", {
    transientReadFailure, backgroundRetryDelay, backgroundFailureLimit, BackgroundReads: {},
    React: {
      useContext: () => context, useId: () => String(++nextId),
      useRef: current => ({ current }), useCallback: callback => callback,
      useMemo: factory => factory(), useEffect: effect => cleanups.push(effect()),
    },
  })
  return {
    reader: (scope, retry = () => {}) => useBackgroundRead(scope, retry),
    get failures() { return failures },
    cleanup: () => cleanups.forEach(cleanup => cleanup()),
  }
}

for (const event of ["refresh", "finished"]) {
  for (const status of ["completed", "blocked", "stopped"]) {
    test(`${event} supersedes an in-flight running snapshot with ${status}`, async () => {
      const requests = [], handlers = new Map(), views = [], observed = [], errors = [], retries = []
      let stream, reconnecting = false, attempts = 0, closed = false
      const context = {
        id: "session", activeId: "turn", me: { user: { id: "user" } }, sideMode: false,
        document: { hidden: false },
        notifications: { observe: (session, turns) => observed.push([session.status, turns[0].status]) },
        csrfToken: () => "csrf", sensitiveVersion: { current: 0 }, visibleNow: { current: true },
        loadVersion: { current: 0 }, loadFlight: { current: null }, resolvedOnce: { current: undefined },
        viewNow: { current: undefined }, liveNow: { current: { turnId: "turn", offset: 7 } },
        sessionUpdates: { checkpoint: () => 0, acceptRead() {} },
        getSession: () => new Promise(resolve => requests.push(resolve)),
        setView: view => views.push(view), setActivity() {}, setSendingNow() {},
        sessionCallback: { current: undefined }, readHistory() {},
        definitiveReadDenial, transientReadFailure, sessionRecovery: backgroundReads().reader("session"),
        setLoadError: error => { if (error) errors.push(error) },
        setLiveText() {}, setReconnecting: value => { reconnecting = value },
        setStreamAttempt: update => { attempts = update(attempts) },
        setTimeout: callback => { retries.push(callback); return retries.length }, clearTimeout() {},
        EventSource: class {
          constructor() { stream = this }
          addEventListener(name, callback) { handlers.set(name, callback) }
          close() { closed = true }
        },
      }
      context.load = compile(loadCallback, context)
      const stale = context.load(undefined, true)
      assert.equal(requests.length, 1)
      const cleanup = compile(streamEffect, context)()
      handlers.get(event)()
      assert.equal(requests.length, 2, "terminal notification must start a fresh API read, not share the older poll")

      const snapshot = state => ({ data: { session: { id: "session", status: state }, turns: [{ id: "turn", status: state }] } })
      requests[0](snapshot("running"))
      await stale
      assert.equal(views.length, 0, "the superseded running snapshot must not overwrite terminal state")
      const fresh = context.loadFlight.current.promise
      requests[1](snapshot(status))
      await fresh
      assert.equal(context.viewNow.current.session.status, status)
      assert.equal(views.at(-1).turns[0].status, status)
      assert.deepEqual(observed, [[status, status]], "only the fresh snapshot may trigger notifications")
      const pending = context.load()
      context.document.hidden = true
      requests[2](snapshot("running"))
      await pending
      assert.equal(context.viewNow.current.session.status, status)
      assert.equal(views.length, 1, "hiding the tab discards an outstanding foreground read")
      assert.equal(observed.length, 1, "the background observer owns hidden-tab notifications")
      assert.deepEqual(errors, [])
      if (event === "finished") {
        assert.equal(closed, true)
        assert.equal(reconnecting, true)
        assert.equal(retries.length, 1, "keep retrying if transport finishes before durable completion")
        retries[0]()
        assert.equal(attempts, 1)
      }
      cleanup()
    })
  }
}

test("loaded reads retain their snapshot during temporary failures and recover independently", async () => {
  const reads = backgroundReads(), errors = [], views = [], observed = []
  const catalog = reads.reader("catalog")
  const temporary = new ApiError("unavailable", 503)
  const next = { session: { id: "session", status: "running" }, turns: [] }
  let reason
  const context = {
    id: "session", document: { hidden: false }, csrfToken: () => "csrf",
    loadFlight: { current: null }, loadVersion: { current: 0 },
    resolvedOnce: { current: undefined }, viewNow: { current: undefined },
    sessionUpdates: { checkpoint: () => 0, acceptRead() {} },
    getSession: async () => { if (reason) throw reason; return { data: next } },
    setView: value => views.push(value), notifications: { observe: value => observed.push(value) },
    sessionCallback: { current: undefined }, readHistory() {},
    sessionRecovery: reads.reader("session"), definitiveReadDenial, transientReadFailure,
    clearSensitiveNow: { current: () => assert.fail("temporary failures must not clear loaded data") },
    setLoadError: value => { if (value) errors.push(value) },
  }
  const load = compile(loadCallback, context)
  await load(undefined, true, true)
  catalog.fail(temporary, true)
  for (const failure of [temporary, new ApiError("network", 0, "network"), new ApiError("rate limited", 429)]) {
    reason = failure
    await load(undefined, true, true)
    assert.equal(context.viewNow.current, next)
    assert.equal(views.length, 1)
    assert.equal(observed.length, 1)
    assert.deepEqual(errors, [])
  }
  assert.equal(reads.failures.size, 2)
  assert.equal([...reads.failures.values()].filter(entry => entry.failures === 3).length, 1)
  reason = undefined
  await load(undefined, true, true)
  assert.equal(reads.failures.size, 1, "successful session read must not hide catalog failure")
  catalog.success()
  assert.equal(reads.failures.size, 0)
  reads.cleanup()
})

test("explicit action refreshes keep temporary failures visible", async () => {
  const reads = backgroundReads(), errors = []
  const temporary = new ApiError("unavailable", 503)
  const next = { session: { id: "session", status: "running" }, turns: [] }
  const context = {
    id: "session", document: { hidden: false }, csrfToken: () => "csrf",
    loadFlight: { current: null }, loadVersion: { current: 0 }, resolvedOnce: { current: undefined },
    viewNow: { current: next },
    sessionUpdates: { checkpoint: () => 0, acceptRead() {} },
    getSession: async () => { throw temporary },
    setView() {}, notifications: { observe() {} }, sessionCallback: { current: undefined }, readHistory() {},
    sessionRecovery: reads.reader("session"), definitiveReadDenial, transientReadFailure,
    clearSensitiveNow: { current: () => assert.fail("temporary failures must not clear loaded data") },
    setLoadError: value => { if (value) errors.push(value) },
  }
  await assert.rejects(compile(loadCallback, context)(), error => error === temporary)
  assert.equal(context.viewNow.current, next)
  assert.equal(reads.failures.size, 0)
  reads.cleanup()
})

for (const loaded of [false, true]) {
  for (const status of [401, 403, 404, 503]) {
    if (loaded && status === 503) continue // Covered by the recovery sequence above.
    test(`${loaded ? "loaded" : "initial"} read keeps ${status} explicit`, async () => {
      const reads = backgroundReads(), denied = []
      const reason = new ApiError("read failed", status)
      const context = {
        id: "session", document: { hidden: false }, csrfToken: () => "csrf",
        loadFlight: { current: null }, loadVersion: { current: 0 }, resolvedOnce: { current: undefined },
        viewNow: { current: loaded ? { session: { id: "session" }, turns: [] } : undefined },
        sessionUpdates: { checkpoint: () => 0 }, getSession: async () => { throw reason },
        sessionRecovery: reads.reader("session"), definitiveReadDenial, transientReadFailure,
        clearSensitiveNow: { current: value => denied.push(value) },
      }
      await assert.rejects(compile(loadCallback, context)(), error => error === reason)
      assert.deepEqual(denied, status === 503 ? [] : [reason])
      assert.equal(reads.failures.size, 0)
      reads.cleanup()
    })
  }
}

test("background recovery retries only its reader and cleans up its own failure", () => {
  const reads = backgroundReads()
  let retries = 0
  const session = reads.reader("session", () => { retries++ })
  const catalog = reads.reader("catalog")
  const reason = new ApiError("unavailable", 503)
  assert.equal(session.delay(1000), 1000)
  assert.equal(session.fail(reason, false), false)
  assert.equal(session.delay(1000), 2000)
  for (let attempt = 0; attempt < 4; attempt++) assert.equal(session.fail(reason, true), true)
  assert.equal(session.delay(1000), 8000, "backoff is bounded by consecutive failures")
  catalog.fail(reason, true)
  assert.equal([...reads.failures.values()][0].failures, 3)
  ;[...reads.failures.values()][0].retry()
  assert.equal(retries, 1)
  session.success()
  assert.equal(session.delay(1000), 1000)
  assert.equal(reads.failures.size, 1)
  reads.cleanup()
  assert.equal(reads.failures.size, 0)
})

test("obsolete streams cannot refresh another authority or a hidden conversation", () => {
  for (const invalidate of [context => { context.sensitiveVersion.current++ }, context => { context.visibleNow.current = false }]) {
    let reads = 0
    const handlers = new Map()
    const context = {
      id: "session", activeId: "turn", load: () => { reads++; return Promise.resolve() },
      csrfToken: () => "csrf", sensitiveVersion: { current: 0 }, visibleNow: { current: true },
      liveNow: { current: { turnId: "turn", offset: 7 } }, clearTimeout() {},
      EventSource: class { addEventListener(name, callback) { handlers.set(name, callback) } close() {} },
    }
    const cleanup = compile(streamEffect, context)()
    invalidate(context)
    handlers.get("refresh")()
    handlers.get("finished")()
    assert.equal(reads, 0)
    cleanup()
  }
})
