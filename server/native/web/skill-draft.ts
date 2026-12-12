import type { ProductSkillDetail, ProductSkillFile, ProductSkillFileChanges } from "./generated/api"
import { mergeFields, type RebaseChoice, type RebaseConflict } from "./draft-rebase.ts"

export type SkillAttachmentValue = Pick<ProductSkillFile, "size" | "sha256"> & { content: string }
export type SkillFileEdits = Map<string, SkillAttachmentValue | null>

export const MAX_SKILL_FILES = 50
export const MAX_SKILL_FILE_BYTES = 262_144
export const SKILL_FILE_ACCEPT = ".txt,.md,.markdown,.json,.yaml,.yml,.csv,.log,text/*"

export function validSkillFilePath(path: string): boolean {
  if (!path || path.length > 200 || /[^A-Za-z0-9_.\-/]/.test(path)) return false
  return path.split("/").every(part => part !== "" && !part.startsWith("."))
}

export function skillFileDraft(source: ProductSkillDetail | undefined, edits: SkillFileEdits) {
  const saved = new Map(source?.files.map(file => [file.path, file]))
  const sizes = new Map(source?.files.map(file => [file.path, file.size]))
  const added = new Map<string, string>()
  const removed: string[] = []
  for (const [path, value] of edits) {
    if (value) {
      sizes.set(path, value.size)
      if (saved.get(path)?.sha256 !== value.sha256) added.set(path, value.content)
    } else if (sizes.delete(path)) {
      removed.push(path)
    }
  }
  const total = [...sizes.values()].reduce((sum, size) => sum + size, 0)
  const fits = (path: string, size: number) =>
    sizes.size + (sizes.has(path) ? 0 : 1) <= MAX_SKILL_FILES && total - (sizes.get(path) ?? 0) + size <= MAX_SKILL_FILE_BYTES
  const changes: ProductSkillFileChanges | undefined = added.size || removed.length
    ? { added: Object.fromEntries(added), removed } : undefined
  return { source, saved, edits, changes, fits, paths: [...sizes.keys(), ...removed].sort(),
    overLimit: sizes.size > MAX_SKILL_FILES || total > MAX_SKILL_FILE_BYTES }
}

type SkillText = Pick<ProductSkillDetail, "description" | "instructions">
type FileInfo = Pick<ProductSkillFile, "size" | "sha256">
type SkillUnits = SkillText & Record<`file:${string}`, string | null>
type Difference = { conflict: boolean } & (
  | { field: keyof SkillText; local: string; saved: string }
  | { field: `file:${string}`; path: string; local?: FileInfo; saved?: FileInfo }
)

/** Normalize edits, never rewrite the saved text when only another field changed. */
export function skillDescription(value: string, saved?: string) {
  return value === saved ? value : value.trim()
}

export function skillRebase(
  base: ProductSkillDetail, local: SkillText & { edits: SkillFileEdits }, saved: ProductSkillDetail,
  choices: Readonly<Record<string, RebaseChoice>> = {},
) {
  const before = new Map(base.files.map(file => [file.path, file]))
  const after = new Map(saved.files.map(file => [file.path, file]))
  const mine = new Map<string, FileInfo>(before)
  for (const [path, value] of local.edits) {
    if (value) mine.set(path, value)
    else mine.delete(path)
  }
  const paths = [...new Set([...before.keys(), ...mine.keys(), ...after.keys()])].sort()
  function units(text: SkillText, files: ReadonlyMap<string, FileInfo>) {
    const result: SkillUnits = { description: text.description, instructions: text.instructions }
    // Missing files are explicit values so two deletions agree, but a concurrent replacement needs a choice.
    for (const path of paths) result[`file:${path}`] = files.get(path)?.sha256 ?? null
    return result
  }
  const draft = units({ description: skillDescription(local.description, base.description), instructions: local.instructions }, mine)
  const remote = units(saved, after)
  const overlaps: RebaseConflict[] = []
  const merged = mergeFields(units(base, before), draft, remote, "", overlaps)
  const conflicts = new Set(overlaps.map(item => item.path))
  const unresolved = overlaps.filter(({ path }) => !Object.hasOwn(choices, path))
  const keepDraft = (field: keyof SkillUnits) =>
    !conflicts.has(field) || (Object.hasOwn(choices, field) && choices[field] === "local")
  const differences: Difference[] = []
  for (const field of ["description", "instructions"] as const) {
    if (draft[field] === remote[field]) continue
    differences.push({ field, conflict: conflicts.has(field), local: draft[field], saved: saved[field] })
    if (!keepDraft(field)) merged[field] = remote[field]
  }
  const edits: SkillFileEdits = new Map()
  for (const path of paths) {
    const field = `file:${path}` as const
    if (draft[field] === remote[field]) continue
    differences.push({ field, path, conflict: conflicts.has(field), local: mine.get(path), saved: after.get(path) })
    if (merged[field] !== remote[field] && keepDraft(field)) edits.set(path, local.edits.get(path) ?? null)
  }
  return { description: merged.description, instructions: merged.instructions, edits, differences, unresolved,
    overLimit: skillFileDraft(saved, edits).overLimit }
}
