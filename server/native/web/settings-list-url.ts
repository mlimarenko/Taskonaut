import * as React from "react"
import type { TableSort } from "@/components/ui/data-table"
import { remoteListSearchLimit } from "./product-list-search"
import { formatHashWithParams, parseRouteHash } from "./route-hash"

/** One URL-backed settings list state owner: parsing, serialization and history restore. */
export interface SettingsListSchema<State> {
  /** Canonical base route without leading `#` or query string. */
  route: string
  /** Query parameter names owned by this page; other parameters are preserved. */
  keys: readonly string[]
  parse(params: URLSearchParams): State
  write(params: URLSearchParams, state: State): void
  equal(left: State, right: State): boolean
}

const searchParam = "search"
const scopeParam = "scope"
const filterParam = "filter"
const archivedParam = "archived"
const roleParam = "role"
const accessParam = "access"
const sortParam = "sort"
const directionParam = "dir"

/** Bound trimmed search text to the same Unicode code point limit as the remote list search. */
export function boundSettingsListSearch(value: string): string {
  const trimmed = value.trim()
  const characters = [...trimmed]
  return characters.length > remoteListSearchLimit
    ? characters.slice(0, remoteListSearchLimit).join("")
    : trimmed
}

function readSearch(params: URLSearchParams): string {
  return boundSettingsListSearch(params.get(searchParam) ?? "")
}

function writeSearch(params: URLSearchParams, value: string) {
  const bounded = boundSettingsListSearch(value)
  if (bounded) params.set(searchParam, bounded)
}

function readEnum<T extends string>(params: URLSearchParams, key: string, allowed: readonly T[], fallback: T): T {
  const raw = params.get(key)
  return raw && (allowed as readonly string[]).includes(raw) ? raw as T : fallback
}

function readList(params: URLSearchParams, key: string, allowed: readonly string[]): string[] {
  const present = new Set(params.getAll(key))
  return allowed.filter(value => present.has(value))
}

function writeList(params: URLSearchParams, key: string, values: readonly string[], allowed: readonly string[]) {
  for (const value of allowed) if (values.includes(value)) params.append(key, value)
}

function sameStrings(left: readonly string[], right: readonly string[]): boolean {
  return left.length === right.length && left.every((value, index) => value === right[index])
}

function normalizeList(values: readonly string[], allowed: readonly string[]): string[] {
  return allowed.filter(value => values.includes(value))
}

export interface SettingsSkillsListState {
  search: string
  scope: string
}

const skillsScopes = ["all", "personal", "shared", "bundled"] as const

export const skillsListSchema: SettingsListSchema<SettingsSkillsListState> = {
  route: "settings/skills",
  keys: [searchParam, scopeParam],
  parse(params) {
    return {
      search: readSearch(params),
      scope: readEnum(params, scopeParam, skillsScopes, "all"),
    }
  },
  write(params, state) {
    writeSearch(params, state.search)
    if (state.scope !== "all") params.set(scopeParam, state.scope)
  },
  equal: (left, right) => left.search === right.search && left.scope === right.scope,
}

export interface ProductSkillsListState {
  search: string
  scope: "all" | "personal" | "organization"
  archived: boolean
}

const productSkillsScopes = ["all", "personal", "organization"] as const

export const productSkillsListSchema: SettingsListSchema<ProductSkillsListState> = {
  route: "settings/skills",
  keys: [searchParam, scopeParam, archivedParam],
  parse(params) {
    return {
      search: readSearch(params),
      scope: readEnum(params, scopeParam, productSkillsScopes, "all"),
      archived: params.get(archivedParam) === "1",
    }
  },
  write(params, state) {
    writeSearch(params, state.search)
    if (state.scope !== "all") params.set(scopeParam, state.scope)
    if (state.archived) params.set(archivedParam, "1")
  },
  equal: (left, right) =>
    left.search === right.search && left.scope === right.scope && left.archived === right.archived,
}

export interface ConnectionsListState {
  search: string
  filter: string
}

/** Backend connection providers accepted by connection list filters. */
export const connectionFilterProviders = [
  "github", "linear", "notion", "slack", "gitlab", "youtrack", "ironrag",
  "glitchtip", "ssh", "kubernetes", "api", "piping", "toolbox", "sonarqube",
  "planfix", "sentry", "grafana", "victoriametrics", "prometheus", "zabbix", "wazuh",
  "bookstack", "confluence",
] as const

function isConnectionFilter(value: string): boolean {
  return value === "all" || (connectionFilterProviders as readonly string[]).includes(value)
}

function readConnectionFilter(params: URLSearchParams): string {
  const raw = params.get(filterParam)
  return raw && isConnectionFilter(raw) ? raw : "all"
}

function writeConnectionFilter(params: URLSearchParams, filter: string) {
  if (filter !== "all" && isConnectionFilter(filter)) params.set(filterParam, filter)
}

export const connectionsListSchema: SettingsListSchema<ConnectionsListState> = {
  route: "settings/connections",
  keys: [searchParam, filterParam],
  parse(params) {
    return { search: readSearch(params), filter: readConnectionFilter(params) }
  },
  write(params, state) {
    writeSearch(params, state.search)
    writeConnectionFilter(params, state.filter)
  },
  equal: (left, right) => left.search === right.search && left.filter === right.filter,
}

export const dataSourcesListSchema: SettingsListSchema<ConnectionsListState> = {
  route: "settings/data-sources",
  keys: [searchParam, filterParam],
  parse(params) {
    return { search: readSearch(params), filter: "all" }
  },
  write(params, state) {
    writeSearch(params, state.search)
  },
  equal: (left, right) => left.search === right.search,
}

export interface UsersListState {
  search: string
  roles: string[]
  access: string[]
  sort?: TableSort
}

const userRoles = ["admin", "member"] as const
const userAccessStates = ["enabled", "disabled"] as const
const userSortColumns = ["name"] as const

function readSort(params: URLSearchParams): TableSort | undefined {
  const column = params.get(sortParam)
  if (!column || !(userSortColumns as readonly string[]).includes(column)) return undefined
  const direction = params.get(directionParam)
  if (direction !== "asc" && direction !== "desc") return undefined
  return { column, direction: direction === "asc" ? "ascending" : "descending" }
}

function writeSort(params: URLSearchParams, sort: TableSort | undefined) {
  if (!sort || !(userSortColumns as readonly string[]).includes(sort.column)) return
  params.set(sortParam, sort.column)
  params.set(directionParam, sort.direction === "ascending" ? "asc" : "desc")
}

export const usersListSchema: SettingsListSchema<UsersListState> = {
  route: "settings/users",
  keys: [searchParam, roleParam, accessParam, sortParam, directionParam],
  parse(params) {
    return {
      search: readSearch(params),
      roles: readList(params, roleParam, userRoles),
      access: readList(params, accessParam, userAccessStates),
      sort: readSort(params),
    }
  },
  write(params, state) {
    writeSearch(params, state.search)
    writeList(params, roleParam, state.roles, userRoles)
    writeList(params, accessParam, state.access, userAccessStates)
    writeSort(params, state.sort)
  },
  equal(left, right) {
    return left.search === right.search
      && sameStrings(normalizeList(left.roles, userRoles), normalizeList(right.roles, userRoles))
      && sameStrings(normalizeList(left.access, userAccessStates), normalizeList(right.access, userAccessStates))
      && left.sort?.column === right.sort?.column
      && left.sort?.direction === right.sort?.direction
  },
}

const settingsListScopeStateKey = "taskonautSettingsListScope"
const settingsListRouteKeys = new Map<string, readonly string[]>([
  ["settings/skills", [searchParam, scopeParam, archivedParam]],
  ["settings/connections", [searchParam, filterParam]],
  ["settings/data-sources", [searchParam, filterParam]],
  ["settings/users", [searchParam, roleParam, accessParam, sortParam, directionParam]],
])

export function settingsListHistoryScope(state: unknown): string | undefined {
  if (!state || typeof state !== "object" || Array.isArray(state)) return undefined
  if (!Object.hasOwn(state, settingsListScopeStateKey)) return undefined
  const value = (state as Record<string, unknown>)[settingsListScopeStateKey]
  return typeof value === "string" && value ? value : undefined
}

export function withSettingsListHistoryScope(state: unknown, scope: string | undefined): unknown {
  const base = state && typeof state === "object" && !Array.isArray(state)
    ? { ...(state as Record<string, unknown>) }
    : {}
  if (scope) base[settingsListScopeStateKey] = scope
  else delete base[settingsListScopeStateKey]
  return Object.keys(base).length ? base : null
}

/** Hash after removing owned settings-list parameters; undefined when nothing needs clearing. */
export function scrubSettingsListHash(rawHash: string): string | undefined {
  const parsed = parseRouteHash(rawHash)
  const keys = settingsListRouteKeys.get(parsed.route)
  if (!keys) return undefined
  const params = new URLSearchParams(parsed.params)
  let changed = false
  for (const key of keys) {
    if (!params.has(key)) continue
    params.delete(key)
    changed = true
  }
  return changed ? `#${formatHashWithParams(parsed.route, params)}` : undefined
}

export interface SettingsListScrubEnvironment {
  hash: string
  state: unknown
  replace: (state: unknown, hash: string) => void
}

/** Clear owned state and its history identity marker in the current entry. */
export function scrubSettingsListHistory(environment: SettingsListScrubEnvironment): void {
  const nextHash = scrubSettingsListHash(environment.hash)
  const marker = settingsListHistoryScope(environment.state)
  const nextState = marker === undefined ? environment.state : withSettingsListHistoryScope(environment.state, undefined)
  if (nextHash === undefined && nextState === environment.state) return
  environment.replace(nextState, nextHash ?? environment.hash)
}

/** Signed-out cleanup for the active settings-list entry; unrelated parameters stay. */
export function scrubSettingsListSession(): void {
  if (typeof window === "undefined") return
  scrubSettingsListHistory({
    hash: location.hash,
    state: history.state,
    replace: (state, hash) => { history.replaceState(state, "", hash) },
  })
}

export interface ScopedSettingsListState<State> {
  state: State
  /** The history entry belonged to another signed-in scope and its owned params were ignored. */
  staleScope: boolean
}

export function scopedSettingsListState<State>(
  schema: SettingsListSchema<State>,
  rawHash: string,
  historyState: unknown,
  authScope: string,
): ScopedSettingsListState<State> {
  const parsed = parseRouteHash(rawHash)
  if (parsed.route !== schema.route) {
    return { state: schema.parse(new URLSearchParams()), staleScope: false }
  }
  const marker = settingsListHistoryScope(historyState)
  if (marker !== undefined && marker !== authScope) {
    return { state: schema.parse(new URLSearchParams()), staleScope: true }
  }
  return { state: schema.parse(parsed.params), staleScope: false }
}

function knownParamsString<State>(schema: SettingsListSchema<State>, state: State): string {
  const params = new URLSearchParams()
  schema.write(params, state)
  return params.toString()
}

export function readSettingsListState<State>(schema: SettingsListSchema<State>, rawHash: string): State {
  const parsed = parseRouteHash(rawHash)
  return schema.parse(parsed.route === schema.route ? parsed.params : new URLSearchParams())
}

/** Hash serialized from the current state, preserving unknown unrelated query parameters. */
export function settingsListHashFor<State>(
  schema: SettingsListSchema<State>,
  state: State,
  rawHash = "",
): string {
  const parsed = parseRouteHash(rawHash)
  const params = parsed.route === schema.route ? new URLSearchParams(parsed.params) : new URLSearchParams()
  for (const key of schema.keys) params.delete(key)
  schema.write(params, state)
  return formatHashWithParams(schema.route, params)
}

/** Next state when a popstate/hashchange settles on the same route; undefined means no change. */
export function restoreSettingsListState<State>(
  schema: SettingsListSchema<State>,
  rawHash: string,
  current: State,
): State | undefined {
  const parsed = parseRouteHash(rawHash)
  if (parsed.route !== schema.route) return undefined
  const next = schema.parse(parsed.params)
  return schema.equal(next, current) ? undefined : next
}

export interface SettingsListUrlEnvironment {
  hash: string
  replace: (hash: string) => void
}

/** Replace the current history entry when state differs; ignores hashes of another route. */
export function syncSettingsListUrl<State>(
  schema: SettingsListSchema<State>,
  state: State,
  environment: SettingsListUrlEnvironment,
): string | undefined {
  const parsed = parseRouteHash(environment.hash)
  if (parsed.route !== schema.route) return undefined
  const next = `#${settingsListHashFor(schema, state, environment.hash)}`
  if (next === environment.hash) return undefined
  environment.replace(next)
  return next
}

function currentHash(): string {
  return typeof location === "undefined" ? "" : location.hash
}

function currentHistoryState(): unknown {
  return typeof history === "undefined" ? null : history.state
}

/** Read the initial state once before creating the page's search and filter states. */
export function useSettingsListInitial<State>(schema: SettingsListSchema<State>, authScope: string): State {
  const [initial] = React.useState(() =>
    scopedSettingsListState(schema, currentHash(), currentHistoryState(), authScope).state)
  return initial
}

/**
 * Keep list state in the settings hash URL scoped to the signed-in authority.
 * Updates replace the current history entry; Back/Forward restores state for the
 * same route and scope through popstate/hashchange.
 */
export function useSettingsListUrl<State>(
  schema: SettingsListSchema<State>,
  state: State,
  authScope: string,
  restore: (state: State) => void,
): void {
  const stateRef = React.useRef(state)
  stateRef.current = state
  const restoreRef = React.useRef(restore)
  restoreRef.current = restore
  const serialized = knownParamsString(schema, state)

  React.useEffect(() => {
    const hash = currentHash()
    const parsed = parseRouteHash(hash)
    if (parsed.route !== schema.route) return
    const next = `#${settingsListHashFor(schema, stateRef.current, hash)}`
    if (next === hash && settingsListHistoryScope(history.state) === authScope) return
    history.replaceState(withSettingsListHistoryScope(history.state, authScope), "", next)
  }, [authScope, schema, serialized])

  React.useEffect(() => {
    if (typeof window === "undefined") return
    const onUrlChange = () => {
      const hash = currentHash()
      const parsed = parseRouteHash(hash)
      if (parsed.route !== schema.route) return
      const marker = settingsListHistoryScope(history.state)
      const result = scopedSettingsListState(schema, hash, history.state, authScope)
      if (result.staleScope) {
        const nextHash = `#${settingsListHashFor(schema, result.state, hash)}`
        history.replaceState(withSettingsListHistoryScope(history.state, authScope), "", nextHash)
      } else if (marker === undefined) {
        history.replaceState(withSettingsListHistoryScope(history.state, authScope), "", hash)
      }
      if (schema.equal(result.state, stateRef.current)) return
      stateRef.current = result.state
      restoreRef.current(result.state)
    }
    window.addEventListener("popstate", onUrlChange)
    window.addEventListener("hashchange", onUrlChange)
    return () => {
      window.removeEventListener("popstate", onUrlChange)
      window.removeEventListener("hashchange", onUrlChange)
    }
  }, [schema, authScope])
}
