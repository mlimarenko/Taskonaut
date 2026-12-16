import assert from "node:assert/strict"
import test from "node:test"
import { catalogs } from "./i18n.ts"
import { connectionViews, SETTINGS_GROUPS, SETTINGS_SECTIONS, settingsNavigation, settingsPageTarget, settingsSection, settingsSectionRoute, settingsSectionVisible, visibleSettingsSections } from "./settings-navigation.ts"

test("stored links resolve to their section", () => {
  assert.equal(settingsSectionRoute("spend"), "settings/usage")
  assert.equal(settingsSectionRoute("usage"), "settings/usage")
  assert.equal(settingsSectionRoute("agent-graphs"), "settings/agent-graphs")
  assert.equal(settingsSectionRoute("personal-slack"), undefined)
  assert.equal(settingsSectionRoute("settings/usage"), undefined)
  assert.equal(settingsSectionRoute("run=0123456789abcdef"), undefined)
  assert.equal(settingsSectionRoute("nope"), undefined)
})

test("a page value keeps its section, alias and trailing graph id", () => {
  assert.deepEqual(settingsPageTarget(""), { id: "overview", section: undefined, path: [] })
  assert.deepEqual(settingsPageTarget("overview"), { id: "overview", section: undefined, path: [] })
  assert.equal(settingsPageTarget("spend").id, "usage")
  assert.deepEqual(settingsPageTarget("agent-graphs/graph-1"), { id: "agent-graphs", section: settingsPageTarget("agent-graphs").section, path: ["graph-1"] })
  assert.equal(settingsPageTarget("unknown").id, "unknown")
  assert.equal(settingsPageTarget("unknown").section, undefined)
})

test("visibility follows role without hiding direct links", () => {
  const ids = (role: string) => visibleSettingsSections(role).map(section => section.id)
  assert.deepEqual(ids("admin"), SETTINGS_SECTIONS.map(section => section.id))
  assert.equal(settingsSectionVisible(settingsSection("data-sources")!, "admin", "existing"), true)
  assert.equal(settingsSectionVisible(settingsSection("data-sources")!, "member", "existing"), false)
  assert.equal(settingsSectionVisible(settingsSection("data-sources")!, "admin", "standalone"), true)
  assert.equal(settingsSectionVisible(settingsSection("data-sources")!, "member", "standalone"), false)
  assert.deepEqual(ids("member"), ["connections", "general", "appearance", "secrets", "skills", "automations", "agent-graphs"])
  assert.deepEqual(settingsNavigation("member").map(group => group.group.id), ["Workspace", "Agent"])
  assert.deepEqual(settingsNavigation("admin").map(group => group.group.id), SETTINGS_GROUPS.map(group => group.id))
  assert.deepEqual(settingsNavigation("admin").map(group => [group.group.id, group.sections.map(section => section.id)]), [
    ["Workspace", ["connections", "data-sources", "general", "appearance", "secrets"]],
    ["Agent", ["skills", "automations"]],
    ["Access", ["users", "authentication"]],
    ["Reports", ["performance", "usage", "delivery-check-status"]],
  ])
  // The graph editor is the Processes main section, not a duplicate Settings entry.
  assert.equal(settingsNavigation("admin").flatMap(group => group.sections).some(section => section.id === "agent-graphs"), false)
  assert.equal(settingsPageTarget("agent-graphs").section?.id, "agent-graphs")
  assert.equal(settingsSectionRoute("skills"), "settings/skills")
  assert.equal(settingsSectionRoute("automations"), "settings/automations")
})

test("personal spending is listed in existing-product mode only", () => {
  const ids = (role: string, mode: "standalone" | "existing" = "standalone", individual = true) =>
    visibleSettingsSections(role, mode, individual).map(section => section.id)
  assert.deepEqual(ids("member", "existing"), ["connections", "general", "appearance", "secrets", "skills", "automations", "usage", "agent-graphs"])
  assert.deepEqual(ids("member"), ["connections", "general", "appearance", "secrets", "skills", "automations", "agent-graphs"])
  assert.deepEqual(ids("member", "existing", false), ["connections", "general", "appearance", "secrets", "skills", "automations", "agent-graphs"])
  assert.deepEqual(settingsNavigation("member", "existing", true).map(group => [group.group.id, group.sections.map(section => section.id)]), [
    ["Workspace", ["connections", "general", "appearance", "secrets"]],
    ["Agent", ["skills", "automations"]],
    ["Reports", ["usage"]],
  ])
  assert.deepEqual(settingsNavigation("member", "existing", false).map(group => group.group.id), ["Workspace", "Agent"])
  assert.equal(settingsSectionVisible(settingsSection("usage")!, "member", "existing", true), true)
  assert.equal(settingsSectionVisible(settingsSection("usage")!, "member", "existing"), false)
  assert.equal(settingsSectionVisible(settingsSection("usage")!, "member", "existing", false), false)
  assert.equal(settingsSectionVisible(settingsSection("usage")!, "admin", "existing", false), true)
  assert.equal(settingsSectionVisible(settingsSection("usage")!, "member"), false)
  assert.equal(settingsSectionVisible(settingsSection("performance")!, "member", "existing", true), false)
  assert.equal(settingsSectionVisible(settingsSection("performance")!, "admin", "existing", false), true)
})

test("delivery checks are administrator only in navigation", () => {
  const section = settingsSection("delivery-check-status")
  assert.ok(section)
  assert.equal(section.adminOnly, true)
  assert.equal(settingsSectionVisible(section, "member"), false)
  assert.equal(settingsSectionVisible(section, "admin"), true)
  const adminIds = settingsNavigation("admin").flatMap(group => group.sections.map(s => s.id))
  assert.ok(adminIds.includes("delivery-check-status"))
  const memberIds = settingsNavigation("member").flatMap(group => group.sections.map(s => s.id))
  assert.ok(!memberIds.includes("delivery-check-status"))
  assert.equal(settingsSectionRoute("delivery-check-status"), "settings/delivery-check-status")
})


test("connection views keep only shared accounts and input channels", () => {
  assert.deepEqual(settingsPageTarget("connections/channels").path, ["channels"])
  const paths = (mode: "standalone" | "existing") => connectionViews(mode).map(view => view.path)
  assert.deepEqual(paths("standalone"), ["", "channels"])
  assert.deepEqual(paths("existing"), ["", "channels"])
})

test("every entry has English and Russian labels and descriptions", () => {
  for (const section of SETTINGS_SECTIONS) {
    for (const key of [section.labelKey, section.descriptionKey]) {
      assert.ok(Object.hasOwn(catalogs.en, key), key)
      assert.ok(Object.hasOwn(catalogs.ru, key), key)
    }
  }
  for (const group of SETTINGS_GROUPS) {
    assert.ok(Object.hasOwn(catalogs.en, group.labelKey), group.labelKey)
    assert.ok(Object.hasOwn(catalogs.ru, group.labelKey), group.labelKey)
  }
})
