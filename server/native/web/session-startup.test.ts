import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"
import { runInNewContext } from "node:vm"
import ts from "typescript"

function definition(file: string, name: string, context: Record<string, unknown> = {}) {
  const unit = ts.createSourceFile(file, readFileSync(new URL(file, import.meta.url), "utf8"), ts.ScriptTarget.Latest, true,
    file.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS)
  let found: ts.Node | undefined
  for (const statement of unit.statements) {
    if ((ts.isFunctionDeclaration(statement) || ts.isClassDeclaration(statement)) && statement.name?.getText(unit) === name) found = statement
    if (ts.isVariableStatement(statement)) {
      const declaration = statement.declarationList.declarations.find(item => item.name.getText(unit) === name)
      if (declaration?.initializer) found = declaration.initializer
    }
  }
  assert.ok(found, `${file} exports ${name}`)
  const code = ts.transpileModule(`(${found.getText(unit).replace(/^export\s+/, "")})`, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
  }).outputText
  return runInNewContext(code, context)
}

const ApiError = definition("./api.ts", "ApiError")
const transientReadFailure = definition("./polling.ts", "transientReadFailure", { ApiError })

function createHarness() {
  const slots: Array<Record<string, any>> = []
  let index = 0, dirty = false, result: any
  let pending: Array<{ slot: Record<string, any>; fn: () => unknown; deps: readonly unknown[] }> = []
  let resource: { data?: unknown; reason: unknown } = { data: undefined, reason: null }
  let authority: unknown = null
  const slot = () => slots[index++] ??= {}
  const sameDeps = (left?: readonly unknown[], right?: readonly unknown[]) =>
    Boolean(left && right && left.length === right.length && left.every((value, at) => Object.is(value, right[at])))
  const useState = (initial: unknown) => {
    const current = slot()
    if (!("value" in current)) current.value = typeof initial === "function" ? (initial as () => unknown)() : initial
    current.set ??= (next: unknown) => {
      const value = typeof next === "function" ? (next as (value: unknown) => unknown)(current.value) : next
      if (Object.is(value, current.value)) return
      current.value = value
      dirty = true
    }
    return [current.value, current.set]
  }
  const useEffect = (fn: () => unknown, deps: readonly unknown[]) => {
    const current = slot()
    pending.push({ slot: current, fn, deps })
  }
  const useSessionStartup = definition("./session-startup.ts", "useSessionStartup", {
    useResource: () => resource,
    useState,
    useEffect,
    setAuthority: (value: unknown) => { authority = value },
    transientReadFailure,
  })
  function commit() {
    const effects = pending
    pending = []
    for (const effect of effects) {
      if (sameDeps(effect.slot.effect?.deps, effect.deps)) continue
      effect.slot.effect?.cleanup?.()
      const cleanup = effect.fn()
      effect.slot.effect = { deps: effect.deps, cleanup: typeof cleanup === "function" ? cleanup : undefined }
    }
  }
  function flush() {
    let guard = 0
    while (dirty && guard++ < 20) {
      dirty = false
      index = 0
      pending = []
      result = useSessionStartup()
      commit()
    }
    return result
  }
  return {
    get result() { return result },
    get authority() { return authority },
    start() { dirty = true; return flush() },
    update(next: { data?: unknown; reason: unknown }) { resource = next; dirty = true; return flush() },
    rerender() { dirty = true; return flush() },
  }
}

test("a transient startup session read keeps opening until recovery instead of revealing sign-in", () => {
  const harness = createHarness()
  const initial = harness.start()
  assert.equal(initial.ready, false)
  assert.equal(initial.me, null)

  for (const reason of [new ApiError("", 0, "network"), new ApiError("", 503, "http"), new ApiError("", 429, "http")]) {
    const state = harness.update({ data: undefined, reason })
    assert.equal(state.ready, false, `${reason.kind}:${reason.status} must keep the opening state`)
    assert.equal(state.me, null)
    assert.equal(harness.authority, null)
  }

  const session = { csrf: "csrf-current", user: { id: "actor", role: "member", individual: true } }
  const recovered = harness.update({ data: session, reason: null })
  assert.equal(recovered.ready, true)
  assert.equal(recovered.me, session)
  assert.equal(harness.authority, session)
})

test("definitive startup outcomes settle without adopting a session", () => {
  for (const reason of [
    new ApiError("", 401, "http"), new ApiError("", 403, "http"),
    new ApiError("", 422, "http"), new ApiError("", 200, "response"),
  ]) {
    const harness = createHarness()
    harness.start()
    const settled = harness.update({ data: undefined, reason })
    assert.equal(settled.ready, true, `${reason.kind}:${reason.status} must settle the screen`)
    assert.equal(settled.me, null)
    assert.equal(harness.authority, null)
  }
})

test("signing out after startup does not re-adopt the completed session read", () => {
  const harness = createHarness()
  harness.start()
  const session = { csrf: "csrf-current", user: { id: "actor", role: "member", individual: true } }
  const signedIn = harness.update({ data: session, reason: null })
  signedIn.setMe(null)
  const signedOut = harness.rerender()
  assert.equal(signedOut.me, null)
  assert.equal(signedOut.ready, true)
})
