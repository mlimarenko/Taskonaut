import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"
import { runInNewContext } from "node:vm"
import ts from "typescript"
import { ApiError as RuntimeApiError } from "./api"
import { readResource } from "./settings-state"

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
const backgroundFailureLimit = definition("./polling.ts", "backgroundFailureLimit")
const backgroundRetryDelay = definition("./polling.ts", "backgroundRetryDelay", { backgroundFailureLimit })
const readRecoveryBase = definition("./settings-state.ts", "readRecoveryBase")

function createHarness() {
  const slots: Array<Record<string, any>> = []
  let index = 0, dirty = false, result: any
  let pending: Array<{ slot: Record<string, any>; fn: () => unknown; deps: readonly unknown[] }> = []
  const timers = new Map<number, { fn: () => void; at: number }>()
  let nextTimer = 1, now = 0
  let failures = new Map<string, { failures: number; retry: () => void }>()
  const update = (updater: (previous: typeof failures) => typeof failures) => {
    const next = updater(failures)
    if (Object.is(next, failures)) return
    failures = next
    schedule()
  }
  const context = { update }

  function slot() {
    return slots[index++] ??= {}
  }
  function sameDeps(left?: readonly unknown[], right?: readonly unknown[]) {
    return Boolean(left && right && left.length === right.length && left.every((value, at) => Object.is(value, right[at])))
  }
  function schedule() { dirty = true }
  const React = {
    useContext: () => { slot(); return context },
    useId: () => (slot().id ??= "resource"),
    useRef: (initial: unknown) => { const current = slot(); if (!("current" in current)) current.current = initial; return current },
    useState: (initial: unknown) => {
      const current = slot()
      if (!("value" in current)) current.value = typeof initial === "function" ? (initial as () => unknown)() : initial
      current.set ??= (next: unknown) => {
        const value = typeof next === "function" ? (next as (value: unknown) => unknown)(current.value) : next
        if (Object.is(value, current.value)) return
        current.value = value
        schedule()
      }
      return [current.value, current.set]
    },
    useCallback: (fn: () => unknown, deps: readonly unknown[]) => {
      const current = slot()
      if (!sameDeps(current.deps, deps)) { current.deps = deps; current.value = fn }
      return current.value
    },
    useEffectEvent: (fn: (...args: unknown[]) => unknown) => {
      const current = slot()
      current.callback = fn
      return (...args: unknown[]) => current.callback(...args)
    },
    useMemo: (fn: () => unknown, deps: readonly unknown[]) => {
      const current = slot()
      if (!sameDeps(current.deps, deps)) { current.deps = deps; current.value = fn() }
      return current.value
    },
    useEffect: (fn: () => unknown, deps: readonly unknown[]) => {
      const current = slot()
      pending.push({ slot: current, fn, deps })
    },
  }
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
  let load: (signal: AbortSignal) => Promise<unknown>
  const useBackgroundRead = definition("./background-read-state.tsx", "useBackgroundRead", {
    React, transientReadFailure, backgroundFailureLimit, backgroundRetryDelay, BackgroundReads: {},
  })
  const useResource = definition("./settings-state.ts", "useResource", {
    useCallback: React.useCallback, useEffect: React.useEffect, useEffectEvent: React.useEffectEvent,
    useRef: React.useRef, useState: React.useState,
    useI18n: () => ({}), useBackgroundRead, errorText: (error: unknown) => error ? "read failed" : "",
    transientReadFailure, readRecoveryBase, AbortController,
    window: {
      setTimeout(fn: () => void, delay: number) {
        const id = nextTimer++
        timers.set(id, { fn, at: now + delay })
        return id
      },
      clearTimeout(id: number) { timers.delete(id) },
    },
  })
  function flush() {
    let guard = 0
    while (dirty && guard++ < 100) {
      dirty = false
      index = 0
      pending = []
      result = useResource("settings", load)
      commit()
    }
    return result
  }
  async function settle() {
    for (let round = 0; round < 4; round++) {
      flush()
      await new Promise(resolve => setImmediate(resolve))
    }
    return flush()
  }
  return {
    get result() { return result },
    get failures() { return failures },
    get timers() { return timers },
    start(handler: (signal: AbortSignal) => unknown | Promise<unknown>) {
      load = async signal => handler(signal)
      dirty = true
      return settle()
    },
    setLoad(handler: (signal: AbortSignal) => unknown | Promise<unknown>) {
      load = async signal => handler(signal)
      dirty = true
      return settle()
    },
    async refresh() {
      result.refresh()
      return settle()
    },
    async advance(ms: number) {
      now += ms
      const due = [...timers.entries()].filter(([, timer]) => timer.at <= now).sort((left, right) => left[1].at - right[1].at || left[0] - right[0])
      for (const [id, timer] of due) {
        if (!timers.has(id)) continue
        timers.delete(id)
        timer.fn()
        flush()
      }
      return settle()
    },
    cleanup() {
      for (const current of slots) current.effect?.cleanup?.()
      timers.clear()
    },
  }
}

test("a transient initial graph read retries through the background reconnect owner until it succeeds", async () => {
  const harness = createHarness()
  let calls = 0
  await harness.start(() => { calls++; if (calls === 1) throw new ApiError("unavailable", 503); if (calls === 2) throw new ApiError("unavailable", 0, "network"); return { drafts: [] } })
  assert.equal(calls, 1)
  assert.equal(harness.result.data, undefined)
  assert.equal(harness.result.loading, false)
  assert.equal(harness.result.error, "read failed")
  assert.equal(harness.failures.size, 0, "an unloaded read keeps its page error instead of announcing stale data")
  assert.deepEqual([...harness.timers.values()].map(timer => timer.at), [2000])

  await harness.advance(1999)
  assert.equal(calls, 1)
  await harness.advance(1)
  assert.equal(calls, 2)
  assert.equal(harness.result.error, "read failed")
  assert.deepEqual([...harness.timers.values()].map(timer => timer.at), [6000])

  await harness.advance(4000)
  assert.equal(calls, 3)
  assert.deepEqual(harness.result.data, { drafts: [] })
  assert.equal(harness.result.error, "")
  assert.equal(harness.result.loading, false)
  assert.equal(harness.timers.size, 0)
  harness.cleanup()
})

test("an inline loader change updates the effect event without rereading the same resource", async () => {
  const harness = createHarness()
  let first = 0, second = 0
  await harness.start(() => { first++; return "first snapshot" })
  assert.equal(first, 1)
  assert.equal(harness.result.data, "first snapshot")

  await harness.setLoad(() => { second++; return "second snapshot" })
  assert.equal(first, 1, "a new loader identity must not restart the resource effect")
  assert.equal(second, 0)
  assert.equal(harness.result.data, "first snapshot")

  await harness.refresh()
  assert.equal(first, 1)
  assert.equal(second, 1, "an explicit refresh calls the latest loader")
  assert.equal(harness.result.data, "second snapshot")
  harness.cleanup()
})

test("a transient refresh keeps the loaded graph snapshot and dirty consumer state until recovery", async () => {
  const harness = createHarness()
  let calls = 0
  await harness.start(() => {
    calls++
    if (calls === 1) return "first snapshot"
    if (calls === 2) throw new ApiError("unavailable", 0, "network")
    return "recovered snapshot"
  })
  assert.equal(harness.result.data, "first snapshot")

  await harness.refresh()
  assert.equal(calls, 2)
  assert.equal(harness.result.data, "first snapshot", "failure must not unmount or clear loaded graph data")
  assert.equal(harness.result.error, "")
  assert.equal(harness.result.loading, false)
  assert.equal(harness.failures.size, 1, "the reconnect notice owns the loaded reader failure")
  assert.equal([...harness.failures.values()][0].failures, 1)
  assert.equal(harness.timers.size, 1)

  await harness.advance(2000)
  assert.equal(calls, 3)
  assert.equal(harness.result.data, "recovered snapshot")
  assert.equal(harness.result.error, "")
  assert.equal(harness.failures.size, 0)
  assert.equal(harness.timers.size, 0)
  harness.cleanup()
})

test("a non-network TypeError is terminal and never auto-retries", async () => {
  const harness = createHarness()
  let calls = 0
  await harness.start(() => { calls++; throw new TypeError("Cannot read properties of undefined") })
  assert.equal(calls, 1)
  assert.equal(harness.result.data, undefined)
  assert.equal(harness.result.error, "read failed")
  assert.equal(harness.timers.size, 0)
  assert.equal(harness.failures.size, 0)
  await harness.advance(120_000)
  assert.equal(calls, 1, "a programmer TypeError must not become a transient outage")
  await harness.refresh()
  assert.equal(calls, 2, "explicit retry remains available")
  harness.cleanup()
})

test("an interrupted forbidden refresh drops prior data and stays manual", async () => {
  const harness = createHarness()
  let calls = 0
  await harness.start(() => {
    calls++
    if (calls === 1) return "prior snapshot"
    throw new ApiError("", 403, "http")
  })
  assert.equal(harness.result.data, "prior snapshot")
  await harness.refresh()
  assert.equal(harness.result.data, undefined, "a forbidden response must not retain prior data")
  assert.equal(harness.result.error, "read failed")
  assert.equal(harness.result.loading, false)
  assert.equal(harness.timers.size, 0)
  assert.equal(harness.failures.size, 0)
  await harness.advance(120_000)
  assert.equal(calls, 2)
  harness.cleanup()
})

test("permanent graph read errors stay explicit and never auto-retry", async () => {
  for (const error of [new ApiError("forbidden", 403), new ApiError("missing", 404), new ApiError("invalid", 422), new ApiError("signed out", 401)]) {
    const harness = createHarness()
    let calls = 0
    await harness.start(() => { calls++; throw error })
    assert.equal(calls, 1)
    assert.equal(harness.result.error, "read failed")
    assert.equal(harness.timers.size, 0)
    assert.equal(harness.failures.size, 0)
    await harness.advance(120_000)
    assert.equal(calls, 1, `permanent status ${error.status} must not auto-retry`)
    await harness.refresh()
    assert.equal(calls, 2, "explicit retry remains available")
    harness.cleanup()
  }
})

test("transient read retries back off to the shared bound and stop after cleanup", async () => {
  const harness = createHarness()
  let calls = 0
  await harness.start(() => { calls++; throw new ApiError("unavailable", 503) })
  for (const [attempt, delay] of [2000, 4000, 8000, 8000].entries()) {
    await harness.advance(delay)
    assert.equal(calls, attempt + 2)
    assert.equal(harness.timers.size, 1)
  }
  harness.cleanup()
  await harness.advance(60_000)
  assert.equal(calls, 5, "a disposed graph route must not keep retrying")
})

test("a dropped catalog request recovers without repeating a successful read", async () => {
  const { signal } = new AbortController()
  let attempts = 0
  const names = await readResource(signal, async () => {
    if (++attempts === 1) throw new RuntimeApiError("", 0, "network")
    return ["orders.get"]
  })
  assert.deepEqual(names, ["orders.get"])
  assert.equal(attempts, 2)
})

test("reads retry transient failures only once and never retry access denials", async () => {
  await Promise.all([403, 429, 502].map(async status => {
    let attempts = 0
    const failure = new RuntimeApiError("", status)
    await assert.rejects(readResource(new AbortController().signal, async () => {
      attempts++
      throw failure
    }), error => error === failure)
    assert.equal(attempts, status === 403 ? 1 : 2)
  }))
})

test("leaving the editor during backoff cancels the next read", async () => {
  const controller = new AbortController()
  let attempts = 0
  const result = readResource(controller.signal, async () => {
    attempts++
    throw new RuntimeApiError("", 0, "network")
  })
  await Promise.resolve()
  controller.abort()
  await assert.rejects(result, { name: "AbortError" })
  assert.equal(attempts, 1)
})

test("targeted tool retries ignore non-network TypeErrors", async () => {
  const { signal } = new AbortController()
  let attempts = 0
  await assert.rejects(readResource(signal, async () => {
    attempts++
    throw new TypeError("Cannot read properties of undefined")
  }), error => error instanceof TypeError)
  assert.equal(attempts, 1)
})
