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
  const code = ts.transpileModule(`(${node.getText(source)})`, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
  }).outputText
  return runInNewContext(code, context)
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
