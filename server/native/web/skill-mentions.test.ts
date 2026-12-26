import assert from "node:assert/strict"
import test from "node:test"
import { skillDisplayText, skillMarker, skillMentions, skillQueryAllowed } from "./skill-mentions.ts"

test("canonical skill markers parse to scoped skill references", () => {
  const marker = skillMarker({ reference: "personal:release-check", name: "release-check", icon: "rocket" })
  const text = `Run ${marker} now`
  const mentions = skillMentions(text)
  assert.equal(mentions.length, 1)
  assert.equal(text.slice(mentions[0].start, mentions[0].end), marker)
  assert.deepEqual({
    reference: mentions[0].reference,
    name: mentions[0].name,
    icon: mentions[0].icon,
  }, { reference: "personal:release-check", name: "release-check", icon: "rocket" })
  assert.equal(skillDisplayText(text), "Run /release-check now")
  assert.equal(skillQueryAllowed("Run "), true)
})

test("legacy slash-prefixed scoped text remains ordinary text", () => {
  const legacy = "/personal:release-check do it"
  assert.deepEqual(skillMentions(legacy), [])
  assert.equal(skillDisplayText(legacy), legacy)
})
