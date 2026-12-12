import assert from "node:assert/strict"
import { createHash } from "node:crypto"
import test from "node:test"
import type { ProductSkillDetail } from "./generated/api"
import { MAX_SKILL_FILES, MAX_SKILL_FILE_BYTES, skillFileDraft, skillRebase, type SkillFileEdits } from "./skill-draft.ts"

const value = (content: string) => ({
  content, size: Buffer.byteLength(content), sha256: createHash("sha256").update(content).digest("hex"),
})
const file = (path: string, content: string) => {
  const { size, sha256 } = value(content)
  return { path, size, sha256, characters: [...content].length }
}
const base: ProductSkillDetail = {
  archived: false, can_manage: true, capabilities: { create: true, delete: true, load: true, read: true, update: true },
  created_at: "2026-01-01", updated_at: "2026-01-01", icon: "auto", id: "a".repeat(32), name: "release-check",
  note: "", reference: "personal:release-check", revision: 3, scope: "personal", source: "canonical",
  description: "Original", instructions: "Line\n", files: [file("a.txt", "A"), file("b.txt", "B")],
}

test("the next patch contains only the draft's changes relative to the latest revision", () => {
  const edits: SkillFileEdits = new Map([
    ["a.txt", value("A2")], ["b.txt", null], ["new.txt", value("🔍\r\n")], ["both", value("same")],
  ])
  const saved = { ...base, revision: 4, instructions: "Other", files: [...base.files, file("foreign", "F"), file("both", "same")] }
  const result = skillRebase(base, { ...base, edits, description: "  Mine  " }, saved)
  assert.deepEqual(result.unresolved, [])
  assert.equal(result.description, "Mine")
  assert.equal(result.instructions, "Other")
  assert.deepEqual(result.differences.map(item => item.field),
    ["description", "instructions", "file:a.txt", "file:b.txt", "file:foreign", "file:new.txt"])
  assert.deepEqual(skillFileDraft(saved, result.edits).changes, {
    added: { "a.txt": "A2", "new.txt": "🔍\r\n" }, removed: ["b.txt"],
  })
  assert.equal(edits.size, 4)
})

test("an identical removal agrees; deleting versus replacing requires an explicit choice on either side", () => {
  const edits: SkillFileEdits = new Map([["a.txt", null], ["b.txt", value("B2")]])
  const local = { ...base, edits }
  const saved = { ...base, revision: 4, files: [file("a.txt", "A2")] }
  assert.equal(skillRebase(base, local, { ...saved, files: [] }).unresolved.length, 1)
  assert.deepEqual(skillRebase(base, local, saved).unresolved.map(item => item.path), ["file:a.txt", "file:b.txt"])
  const mine = skillRebase(base, local, saved, { "file:a.txt": "local", "file:b.txt": "local" })
  assert.deepEqual(mine.edits, edits)
  assert.deepEqual(mine.unresolved, [])
  const theirs = skillRebase(base, local, saved, { "file:a.txt": "saved", "file:b.txt": "saved" })
  assert.equal(theirs.edits.size, 0)
  assert.deepEqual(theirs.unresolved, [])
})

test("taking a saved description preserves its original spacing across later edits", () => {
  const local = { ...base, description: " My changes ", instructions: "Changed", edits: new Map() }
  const saved = { ...base, revision: 4, description: "  Changed remotely  " }
  const taken = skillRebase(base, local, saved, { description: "saved" })
  assert.equal(taken.differences[0].saved, saved.description)
  assert.equal(taken.description, saved.description)
  assert.equal(taken.instructions, "Changed")
  assert.equal(skillRebase(base, local, saved, { description: "local" }).description, "My changes")
  const later = { ...saved, description: "Changed remotely ", revision: 5 }
  assert.equal(skillRebase(saved, taken, later).description, later.description)
  const spaces = { ...base, revision: 4, description: `  ${base.description}  ` }
  assert.deepEqual(skillRebase(base, local, spaces).unresolved.map(item => item.path), ["description"])
  assert.equal(skillRebase(base, local, spaces, { description: "saved" }).description, spaces.description)
  assert.equal(skillRebase(base, local, spaces, { description: "local" }).description, "My changes")
})

test("a field choice never settles a file with the same name or a conflict with a later revision", () => {
  const edits: SkillFileEdits = new Map([["description", value("Mine")], ["constructor", value("Mine")]])
  const local = { ...base, description: "Mine", instructions: "Line", edits }
  const saved = { ...base, revision: 4, description: "Other", instructions: "Line\r\n",
    files: [file("description", "Theirs"), file("constructor", "Theirs")] }
  const partial = skillRebase(base, local, saved, { description: "local", "file:constructor": "saved" })
  assert.deepEqual(partial.unresolved.map(item => item.path), ["instructions", "file:description"])
  assert.equal(partial.description, "Mine")
  assert.equal(partial.edits.size, 0)
  const resolved = skillRebase(base, local, saved, {
    description: "saved", instructions: "local", "file:constructor": "saved", "file:description": "local",
  })
  assert.equal(resolved.instructions, "Line")
  assert.equal(resolved.edits.get("description")?.content, "Mine")
  const later = skillRebase(saved, resolved, { ...saved, revision: 5, instructions: "Updated" })
  assert.deepEqual(later.unresolved.map(item => item.path), ["instructions"])
  assert.equal(later.edits.get("description")?.content, "Mine")
})

test("independent additions can overflow the combined count or byte limit", () => {
  const local = { ...base, edits: new Map([["extra", value("ё")]]) }
  const full = Array.from({ length: MAX_SKILL_FILES }, (_, i) => file(String(i), "x"))
  assert.equal(skillRebase(base, local, { ...base, files: full }).overLimit, true)
  for (const free of [1, 2]) {
    const saved = { ...base, files: [file("large", "a".repeat(MAX_SKILL_FILE_BYTES - free))] }
    assert.equal(skillRebase(base, local, saved).overLimit, free < 2)
  }
})
