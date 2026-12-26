import assert from "node:assert/strict"
import test from "node:test"
import { conditionNodeLabel } from "./agent-graph-condition"
import { PROCESS_STARTER_TEMPLATES } from "./agent-graph-templates"
import { setLocale, t } from "./i18n"

test("condition source labels fall back locally instead of showing internal node IDs", () => {
  const definition = PROCESS_STARTER_TEMPLATES[0].build("model-a", "en", () => "edge")
  for (const locale of ["en", "ru"] as const) {
    setLocale(locale)
    const fallback = t("graphRun.unknownStep")
    assert.equal(conditionNodeLabel(definition, "internal-node-secret-id", fallback), fallback)
    assert.notEqual(conditionNodeLabel(definition, "internal-node-secret-id", fallback), "internal-node-secret-id")
    assert.equal(conditionNodeLabel(definition, definition.nodes[0].id, fallback), definition.nodes[0].label)
  }
  setLocale("en")
})
