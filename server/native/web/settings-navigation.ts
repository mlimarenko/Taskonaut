import type { catalogs } from "./i18n"

/**
 * Settings sections: one owner of route ids, label keys, group order and entry
 * visibility. The workspace rail, command palette and Settings overview read
 * this catalog. Markup stays with the surfaces that render it.
 *
 * Visibility is not authorization: a hidden entry only keeps a link out of the
 * navigation. The page itself still decides what a viewer may read or change.
 */

/** Route segment of a section: `#settings/<id>`. */
export type SettingsPageId =
  | "general"
  | "appearance"
  | "authentication"
  | "agent-graphs"
  | "skills"
  | "automations"
  | "connections"
  | "data-sources"
  | "secrets"
  | "users"
  | "performance"
  | "usage"
  | "delivery-check-status"

/** Heading a section is listed under. */
export type SettingsGroupId = "Workspace" | "Access" | "Agent" | "Reports"

/** Catalog key of a label or description, resolved while rendering. */
type TranslationKey = keyof typeof catalogs.en

export interface SettingsSection {
  id: SettingsPageId
  /** Entry label in every navigation surface. */
  labelKey: TranslationKey
  /** Sentence shown on the overview entry and the page heading. */
  descriptionKey: TranslationKey
  group: SettingsGroupId
  layout: "form" | "list"
  /** Listed for administrators only; the page keeps its own access check. */
  adminOnly?: boolean
  /**
   * Reached from a main section instead of the Settings list. The route still
   * resolves and the page still mounts; only the Settings navigation omits it.
   */
  entry?: "processes"
}

/**
 * Sections in stored order. Entry points list them in this order and group
 * them with {@link SETTINGS_GROUPS}; `#settings/<id>` addresses one directly.
 */
export const SETTINGS_SECTIONS = [
  { id: "connections", labelKey: "settings.connections", descriptionKey: "settings.navConnectionsDescription", group: "Workspace", layout: "list" },
  { id: "data-sources", labelKey: "settings.dataSources", descriptionKey: "settings.navDataSourcesDescription", group: "Workspace", layout: "list", adminOnly: true },
  { id: "general", labelKey: "settings.navGeneral", descriptionKey: "settings.navGeneralDescription", group: "Workspace", layout: "form" },
  { id: "appearance", labelKey: "settings.appearance", descriptionKey: "settings.navAppearanceDescription", group: "Workspace", layout: "list" },
  { id: "secrets", labelKey: "settings.navSecrets", descriptionKey: "settings.navSecretsDescription", group: "Workspace", layout: "list" },
  { id: "users", labelKey: "settings.navUsers", descriptionKey: "settings.navUsersDescription", group: "Access", layout: "list", adminOnly: true },
  { id: "authentication", labelKey: "settings.navAuthentication", descriptionKey: "settings.navAuthenticationDescription", group: "Access", layout: "form", adminOnly: true },
  { id: "skills", labelKey: "settings.navSkills", descriptionKey: "settings.navSkillsDescription", group: "Agent", layout: "list" },
  { id: "automations", labelKey: "settings.navAutomations", descriptionKey: "settings.navAutomationsDescription", group: "Agent", layout: "list" },
  { id: "performance", labelKey: "settings.navPerformance", descriptionKey: "settings.navPerformanceDescription", group: "Reports", layout: "list", adminOnly: true },
  { id: "usage", labelKey: "settings.navUsage", descriptionKey: "settings.navUsageDescription", group: "Reports", layout: "list", adminOnly: true },
  { id: "delivery-check-status", labelKey: "settings.navDeliveryCheckStatus", descriptionKey: "settings.navDeliveryCheckStatusDescription", group: "Reports", layout: "list", adminOnly: true },
  { id: "agent-graphs", labelKey: "shell.processes", descriptionKey: "settings.navGraphsDescription", group: "Workspace", layout: "list", entry: "processes" },
] as const satisfies readonly SettingsSection[]

export interface SettingsGroup {
  id: SettingsGroupId
  labelKey: TranslationKey
}

/** Groups in render order; a section is listed under the group it names. */
export const SETTINGS_GROUPS = [
  { id: "Workspace", labelKey: "settings.groupWorkspace" },
  { id: "Agent", labelKey: "settings.groupAgent" },
  { id: "Access", labelKey: "settings.groupAccess" },
  { id: "Reports", labelKey: "settings.groupReports" },
] as const satisfies readonly SettingsGroup[]

/** Stored section names that resolve to another id, so existing bookmarks open their section. */
const SECTION_ALIASES = new Map<string, SettingsPageId>([["spend", "usage"]])

/** Section named by a route segment or stored alias; an unknown name stays unresolved. */
export function settingsSection(id: SettingsPageId): SettingsSection
export function settingsSection(name: string | undefined): SettingsSection | undefined
export function settingsSection(name: string | undefined): SettingsSection | undefined {
  if (!name) return undefined
  const id = SECTION_ALIASES.get(name) ?? name
  return SETTINGS_SECTIONS.find(section => section.id === id)
}

/** Canonical id behind a route segment or alias (`spend` → `usage`). */
export function settingsPageId(name: string | undefined): SettingsPageId | undefined {
  return settingsSection(name)?.id
}

/** Route for a stored hash, `#spend` and bare section ids included; anything else stays unresolved. */
export function settingsSectionRoute(hash: string): string | undefined {
  const id = settingsPageId(hash)
  return id ? `settings/${id}` : undefined
}

export interface SettingsPageTarget {
  /** Canonical section id; an unknown name stays as written so the page can report it. */
  id: string
  /** Catalog entry, absent for the overview landing page and unknown names. */
  section?: SettingsSection
  /** Segments after the section, such as a graph id. */
  path: string[]
}

/** Section and trailing path of a page value, `spend` and other stored aliases included. */
export function settingsPageTarget(page: string | undefined): SettingsPageTarget {
  const [name, ...path] = (page || "overview").split("/")
  const section = settingsSection(name)
  return { id: section?.id ?? name, section, path }
}

export function connectionViews(mode: "standalone" | "existing") {
  return [
    { path: "", labelKey: mode === "existing" ? "connections.workspaceAccounts" : "connections.accounts" },
    { path: "channels", labelKey: "connections.inputChannels" },
  ] as const
}

export function settingsSectionVisible(
  section: SettingsSection,
  role: string,
  productMode: "standalone" | "existing" = "standalone",
  individual = false,
): boolean {
  if (section.id === "usage" && productMode === "existing") return role === "admin" || individual
  return !section.adminOnly || role === "admin"
}

/** Sections the viewer can see, in stored order. */
export function visibleSettingsSections(
  role: string,
  productMode: "standalone" | "existing" = "standalone",
  individual = false,
): SettingsSection[] {
  return SETTINGS_SECTIONS.filter(section => settingsSectionVisible(section, role, productMode, individual))
}

/** Visible sections in render order by group; a group without entries is omitted. */
export function settingsNavigation(
  role: string,
  productMode: "standalone" | "existing" = "standalone",
  individual = false,
): { group: SettingsGroup; sections: SettingsSection[] }[] {
  const visible = visibleSettingsSections(role, productMode, individual)
  return SETTINGS_GROUPS.flatMap(group => {
    const sections = visible.filter(section => section.group === group.id && !section.entry)
    return sections.length ? [{ group, sections }] : []
  })
}
