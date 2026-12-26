import assert from "node:assert/strict"
import test from "node:test"
import {
  boundSettingsListSearch,
  connectionsListSchema,
  dataSourcesListSchema,
  productSkillsListSchema,
  readSettingsListState,
  restoreSettingsListState,
  scrubSettingsListHash,
  scrubSettingsListHistory,
  scopedSettingsListState,
  settingsListHashFor,
  settingsListHistoryScope,
  skillsListSchema,
  syncSettingsListUrl,
  usersListSchema,
  withSettingsListHistoryScope,
} from "./settings-list-url"
import { remoteListSearchLimit } from "./product-list-search"

test("users state round-trips search, filters and sort in the settings hash", () => {
  const raw = "#settings/users?search=alice&role=member&role=admin&role=ghost&access=disabled&sort=name&dir=desc&utm=keep"
  const state = readSettingsListState(usersListSchema, raw)
  assert.deepEqual(state, {
    search: "alice",
    roles: ["admin", "member"],
    access: ["disabled"],
    sort: { column: "name", direction: "descending" },
  })

  const hash = settingsListHashFor(usersListSchema, state, raw)
  assert.equal(
    hash,
    "settings/users?utm=keep&search=alice&role=admin&role=member&access=disabled&sort=name&dir=desc",
  )
  assert.deepEqual(readSettingsListState(usersListSchema, `#${hash}`), state)
})

test("clearing defaults removes stale query parameters but preserves unrelated ones", () => {
  const raw = "#settings/users?search=alice&role=admin&access=enabled&sort=name&dir=asc&utm=keep&from=test"
  const hash = settingsListHashFor(usersListSchema, {
    search: "",
    roles: [],
    access: [],
    sort: undefined,
  }, raw)
  assert.equal(hash, "settings/users?utm=keep&from=test")
})

test("skills schemas share parsing and keep mode-specific scope and archive state", () => {
  const standalone = readSettingsListState(skillsListSchema, "#settings/skills?search=audit&scope=shared")
  assert.deepEqual(standalone, { search: "audit", scope: "shared" })
  assert.equal(readSettingsListState(skillsListSchema, "#settings/skills?scope=organization").scope, "all")
  assert.equal(
    settingsListHashFor(skillsListSchema, standalone, "#settings/skills?search=audit&scope=shared"),
    "settings/skills?search=audit&scope=shared",
  )

  const product = readSettingsListState(
    productSkillsListSchema,
    "#settings/skills?search=deploy&scope=organization&archived=1&x=1",
  )
  assert.deepEqual(product, { search: "deploy", scope: "organization", archived: true })
  assert.equal(
    settingsListHashFor(productSkillsListSchema, product, "#settings/skills?search=deploy&scope=organization&archived=1&x=1"),
    "settings/skills?x=1&search=deploy&scope=organization&archived=1",
  )
  assert.deepEqual(
    readSettingsListState(productSkillsListSchema, "#settings/skills?scope=bad&archived=yes"),
    { search: "", scope: "all", archived: false },
  )
  assert.equal(
    settingsListHashFor(productSkillsListSchema, { search: "", scope: "all", archived: false }, "#settings/skills?archived=1"),
    "settings/skills",
  )
})

test("connections and data-sources validate filters and keep their distinct routes", () => {
  const connection = readSettingsListState(
    connectionsListSchema,
    "#settings/connections?search=git&filter=github&keep=1",
  )
  assert.deepEqual(connection, { search: "git", filter: "github" })
  assert.equal(readSettingsListState(connectionsListSchema, "#settings/connections?filter=constructor").filter, "all")
  assert.equal(readSettingsListState(connectionsListSchema, "#settings/connections?filter=bogus").filter, "all")
  assert.equal(readSettingsListState(connectionsListSchema, "#settings/connections?filter=pylon").filter, "all")
  assert.equal(
    settingsListHashFor(connectionsListSchema, connection, "#settings/connections?search=git&filter=github&keep=1"),
    "settings/connections?keep=1&search=git&filter=github",
  )

  const sources = readSettingsListState(
    dataSourcesListSchema,
    "#settings/data-sources?search=box&filter=github&keep=1",
  )
  assert.deepEqual(sources, { search: "box", filter: "all" })
  assert.equal(
    settingsListHashFor(dataSourcesListSchema, sources, "#settings/data-sources?search=box&filter=github&keep=1"),
    "settings/data-sources?keep=1&search=box",
  )
})

test("search values are trimmed and bounded to the remote search limit and malformed hashes never throw", () => {
  const long = "𝔜".repeat(remoteListSearchLimit + 5)
  const state = readSettingsListState(usersListSchema, `#settings/users?search=${encodeURIComponent(long)}`)
  assert.equal([...state.search].length, remoteListSearchLimit)
  assert.equal(state.search, "𝔜".repeat(remoteListSearchLimit))
  assert.equal([...boundSettingsListSearch(long)].length, remoteListSearchLimit)

  const edge = `  ${"a".repeat(remoteListSearchLimit)}  `
  assert.equal(boundSettingsListSearch(edge), "a".repeat(remoteListSearchLimit))
  assert.equal(boundSettingsListSearch(`  ${"a".repeat(remoteListSearchLimit + 1)}  `), "a".repeat(remoteListSearchLimit))
  const edited = readSettingsListState(usersListSchema, `#settings/users?search=${encodeURIComponent(edge)}`)
  assert.equal(edited.search.length, remoteListSearchLimit)
  assert.equal(
    settingsListHashFor(usersListSchema, { ...edited, search: edge }, `#settings/users?search=${encodeURIComponent(edge)}`),
    `settings/users?search=${"a".repeat(remoteListSearchLimit)}`,
  )
  assert.equal(
    settingsListHashFor(usersListSchema, { ...edited, search: "   " }, "#settings/users?search=old"),
    "settings/users",
  )

  assert.doesNotThrow(() => readSettingsListState(usersListSchema, "#settings/users?%E0%A4%A"))
  assert.deepEqual(
    readSettingsListState(usersListSchema, "#settings/users?search=&role=ghost&access=unknown&sort=name&dir=sideways"),
    { search: "", roles: [], access: [], sort: undefined },
  )
  assert.deepEqual(
    readSettingsListState(skillsListSchema, "#settings/unknown?search=audit&scope=personal"),
    { search: "", scope: "all" },
  )
})

test("Back/Forward restore returns only real state changes for the current route", () => {
  const current = readSettingsListState(usersListSchema, "#settings/users?search=alice&role=admin")
  const restored = restoreSettingsListState(
    usersListSchema,
    "#settings/users?search=bob&role=member&sort=name&dir=asc",
    current,
  )
  assert.deepEqual(restored, {
    search: "bob",
    roles: ["member"],
    access: [],
    sort: { column: "name", direction: "ascending" },
  })
  const restoredHash = `#${settingsListHashFor(usersListSchema, restored!, "#settings/users?search=bob&role=member&sort=name&dir=asc")}`
  assert.equal(restoreSettingsListState(usersListSchema, restoredHash, restored!), undefined)
  assert.equal(restoreSettingsListState(usersListSchema, "#settings/skills?search=bob", current), undefined)
  assert.deepEqual(
    restoreSettingsListState(usersListSchema, "#settings/users?search=alice&role=admin&role=member", current)?.roles,
    ["admin", "member"],
  )
})

test("URL updates replace one history entry and ignore other routes", () => {
  const replaced: string[] = []
  const state = { search: "ali", roles: ["admin"], access: [], sort: { column: "name", direction: "ascending" as const } }
  const next = syncSettingsListUrl(usersListSchema, state, {
    hash: "#settings/users?search=al&utm=1",
    replace: hash => replaced.push(hash),
  })
  assert.equal(next, "#settings/users?utm=1&search=ali&role=admin&sort=name&dir=asc")
  assert.deepEqual(replaced, [next])

  assert.equal(syncSettingsListUrl(usersListSchema, state, {
    hash: next!,
    replace: hash => replaced.push(hash),
  }), undefined)
  assert.equal(syncSettingsListUrl(usersListSchema, state, {
    hash: "#settings/skills?search=other",
    replace: hash => replaced.push(hash),
  }), undefined)
  assert.equal(replaced.length, 1)
})

test("signed-out scrubbing removes owned settings parameters and keeps unrelated ones", () => {
  assert.equal(scrubSettingsListHash("#settings/users?search=alice&role=admin&access=enabled&sort=name&dir=asc&utm=1"), "#settings/users?utm=1")
  assert.equal(scrubSettingsListHash("#settings/users?search=alice"), "#settings/users")
  assert.equal(scrubSettingsListHash("#settings/skills?search=audit&scope=shared&archived=1&x=1"), "#settings/skills?x=1")
  assert.equal(scrubSettingsListHash("#settings/connections?search=git&filter=github"), "#settings/connections")
  assert.equal(scrubSettingsListHash("#settings/data-sources?search=box&filter=github"), "#settings/data-sources")
  assert.equal(scrubSettingsListHash("#settings/usage?search=keep"), undefined)
  assert.equal(scrubSettingsListHash("#settings/users?utm=1"), undefined)
  for (const hash of ["#constructor", "#__proto__", "#toString", "#hasOwnProperty"]) {
    assert.doesNotThrow(() => scrubSettingsListHash(hash))
    assert.equal(scrubSettingsListHash(hash), undefined)
  }

  const calls: Array<{ state: unknown; hash: string }> = []
  const unscopedCalls: Array<{ state: unknown; hash: string }> = []
  assert.doesNotThrow(() => scrubSettingsListHistory({
    hash: "#constructor",
    state: null,
    replace: (state, hash) => unscopedCalls.push({ state, hash }),
  }))
  assert.deepEqual(unscopedCalls, [])
  const scopedState = withSettingsListHistoryScope({ taskonautPaletteReturnId: 4 }, "user-a:admin:true:csrf-a")
  scrubSettingsListHistory({
    hash: "#settings/users?search=alice&role=admin&utm=1",
    state: scopedState,
    replace: (state, hash) => calls.push({ state, hash }),
  })
  assert.deepEqual(calls, [{
    state: { taskonautPaletteReturnId: 4 },
    hash: "#settings/users?utm=1",
  }])
})

test("history scope refuses restoration after an identity change and preserves explicit unmarked URLs", () => {
  const hash = "#settings/users?search=secret&role=admin&utm=1"
  const scoped = withSettingsListHistoryScope({ taskonautPaletteReturnId: 4 }, "user-a:admin:true:csrf-a")
  assert.deepEqual(scoped, {
    taskonautPaletteReturnId: 4,
    taskonautSettingsListScope: "user-a:admin:true:csrf-a",
  })
  assert.equal(settingsListHistoryScope(scoped), "user-a:admin:true:csrf-a")
  assert.deepEqual(withSettingsListHistoryScope(scoped, undefined), { taskonautPaletteReturnId: 4 })

  const current = scopedSettingsListState(usersListSchema, hash, scoped, "user-a:admin:true:csrf-a")
  assert.equal(current.staleScope, false)
  assert.equal(current.state.search, "secret")

  const otherUser = scopedSettingsListState(usersListSchema, hash, scoped, "user-b:member:true:csrf-b")
  assert.equal(otherUser.staleScope, true)
  assert.deepEqual(otherUser.state, { search: "", roles: [], access: [], sort: undefined })

  const legacy = scopedSettingsListState(usersListSchema, hash, null, "user-b:member:true:csrf-b")
  assert.equal(legacy.staleScope, false)
  assert.equal(legacy.state.search, "secret")
})
