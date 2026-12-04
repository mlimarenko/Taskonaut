import assert from "node:assert/strict"
import test from "node:test"
import { catalogs } from "./i18n.ts"
import { connectionViews, SETTINGS_GROUPS, SETTINGS_SECTIONS, settingsNavigation, settingsPageTarget, settingsSectionRoute, visibleSettingsSections } from "./settings-navigation.ts"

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
  assert.deepEqual(ids("member"), ["general", "connections", "secrets", "skills", "automations"])
  assert.deepEqual(settingsNavigation("member").map(group => group.group.id), ["Workspace", "Knowledge"])
  assert.deepEqual(settingsNavigation("admin").map(group => group.group.id), SETTINGS_GROUPS.map(group => group.id))
  assert.deepEqual(settingsNavigation("admin").map(group => [group.group.id, group.sections.map(section => section.id)]), [
    ["Workspace", ["general", "connections", "secrets"]],
    ["Access", ["users", "authentication"]],
    ["Knowledge", ["skills", "automations"]],
    ["Reports", ["performance", "usage"]],
  ])
  assert.deepEqual(visibleSettingsSections("admin").filter(section => section.primary).map(section => section.id), ["connections"])
  // The graph editor is the Processes main section, not a duplicate Settings entry.
  assert.equal(settingsNavigation("admin").flatMap(group => group.sections).some(section => section.id === "agent-graphs"), false)
  assert.equal(settingsPageTarget("agent-graphs").section?.id, "agent-graphs")
})

test("input channels do not depend on access to product personal accounts", () => {
  assert.deepEqual(settingsPageTarget("connections/channels").path, ["channels"])
  const paths = (mode: "standalone" | "existing", individual: boolean) => connectionViews(mode, individual).map(view => view.path)
  assert.deepEqual(paths("standalone", true), ["", "channels"])
  assert.deepEqual(paths("existing", false), ["", "channels"])
  assert.deepEqual(paths("existing", true), ["", "personal", "channels"])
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
