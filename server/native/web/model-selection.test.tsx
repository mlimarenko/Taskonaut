import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { ModelDescriptor } from "./generated/api"
import { agentModelOptions, defaultAgentModel, fallbackModelOptions, FallbackModelControl, FixedModelLabel, ModelSelectionControl, selectableModels, supportsStep } from "./model-selection"
import { setLocale } from "./i18n"

function descriptor(alias: string, overrides: Partial<ModelDescriptor> = {}): ModelDescriptor {
  return {
    alias, label: `${alias} label`, provider: "test", model_id: alias,
    transport: "litellm", protocol: "responses", selectable: true,
    supported_efforts: ["low"], default_effort: null, capability_source: null,
    decision_bound_configured: false,
    ...overrides,
  }
}

const flash = descriptor("deepseek-flash", { label: "DeepSeek Flash" })
const pro = descriptor("deepseek-pro", { label: "DeepSeek Pro", selectable: false, supported_efforts: ["low", "high"] })
const decisions = descriptor("decisions", { protocol: "decisions", decision_bound_configured: true, supported_efforts: [] })

test("decision selection requires a bounded LiteLLM route and never shows reasoning controls", () => {
  setLocale("en")
  const hidden = { ...decisions, alias: "saved", label: "Saved decision", selectable: false }
  const models = [flash, hidden, decisions, { ...decisions, alias: "unbounded", decision_bound_configured: false }]
  assert.deepEqual(selectableModels(models.filter(model => supportsStep(model, "decision"))), [decisions])
  const render = (alias: string, catalog = models) => renderToStaticMarkup(
    <ModelSelectionControl kind="decision" models={catalog} value={{ model: alias, effort: null }} onChange={() => {}} />,
  )
  assert.match(render("saved"), /Saved decision/)
  assert.equal(render("saved").match(/role="combobox"/g)?.length, 1)
  assert.match(render("unbounded"), /aria-invalid="true"/)
  assert.match(render("removed", [flash]), /removed/)
  assert.match(render("removed", [flash]), /No decision models/)
})

test("new model options keep catalog order and omit routes hidden from selection", () => {
  assert.deepEqual(agentModelOptions([pro, decisions, flash]).map(model => model.alias), ["deepseek-flash"])
  assert.deepEqual(selectableModels([pro, flash, decisions]).map(model => model.alias), ["deepseek-flash", "decisions"])
})

test("a new graph and a new agent step start from the first selectable agent route", () => {
  assert.equal(defaultAgentModel([pro, decisions, flash]), "deepseek-flash")
  assert.equal(defaultAgentModel([pro, decisions]), "")
})

test("a saved hidden choice keeps its label and model switch while its effort stays read-only", () => {
  setLocale("en")
  const fixed = renderToStaticMarkup(
    <FixedModelLabel models={[pro, flash]} value={{ model: "deepseek-pro", effort: null }} />,
  )
  assert.match(fixed, /DeepSeek Pro/)
  assert.doesNotMatch(fixed, /Model unavailable/)

  const control = renderToStaticMarkup(
    <ModelSelectionControl models={[pro, flash]} value={{ model: "deepseek-pro", effort: "high" }} onChange={() => {}} />,
  )
  assert.match(control, /DeepSeek Pro/)
  assert.match(control, /High/)
  assert.doesNotMatch(control, /no longer available/)
  assert.doesNotMatch(trigger(control, "Model"), /disabled=""/)
  assert.match(trigger(control, "Reasoning effort"), /disabled=""/)

  const selectable = renderToStaticMarkup(
    <ModelSelectionControl models={[pro, flash]} value={{ model: "deepseek-flash", effort: "low" }} onChange={() => {}} />,
  )
  assert.doesNotMatch(trigger(selectable, "Reasoning effort"), /disabled=""/)
})

test("reserve routes reuse callable agent routes and exclude the current primary", () => {
  assert.deepEqual(fallbackModelOptions([pro, decisions, flash, descriptor("deepseek-max")], "deepseek-flash").map(model => model.alias), ["deepseek-max"])
  assert.deepEqual(fallbackModelOptions([pro, decisions, flash], "deepseek-pro").map(model => model.alias), ["deepseek-flash"])
})

test("a reserve choice stays compact and keeps a missing or duplicate saved alias visible", () => {
  setLocale("en")
  const empty = renderToStaticMarkup(
    <FallbackModelControl models={[pro, decisions, flash]} primary="deepseek-flash" value={null} onChange={() => {}} />,
  )
  assert.match(empty, /No reserve model/)
  assert.doesNotMatch(empty, /Timeouts and incomplete answers/)
  assert.doesNotMatch(empty, /role="alert"/)

  const retained = renderToStaticMarkup(
    <FallbackModelControl models={[pro, decisions, flash]} primary="deepseek-flash" value="deepseek-pro" effort="high" onChange={() => {}} />,
  )
  assert.match(retained, /DeepSeek Pro/)
  assert.match(retained, /High/)
  assert.match(trigger(retained, "Reserve model reasoning"), /disabled=""/)
  const unsupported = renderToStaticMarkup(
    <FallbackModelControl models={[pro, flash]} primary="deepseek-pro" value="deepseek-flash" effort="high" onChange={() => {}} />,
  )
  assert.match(trigger(unsupported, "Reserve model reasoning"), /aria-invalid="true"/)
  assert.doesNotMatch(trigger(unsupported, "Reserve model reasoning"), /disabled=""/)
  assert.doesNotMatch(retained, /Not available as a reserve route/)
  assert.doesNotMatch(retained, /The saved reserve route is no longer available/)

  const missing = renderToStaticMarkup(
    <FallbackModelControl models={[pro, decisions, flash]} primary="deepseek-flash" value="retired-route" onChange={() => {}} />,
  )
  assert.match(missing, /Not available as a reserve route · retired-route/)
  assert.match(missing, /The saved reserve route is no longer available/)

  const duplicate = renderToStaticMarkup(
    <FallbackModelControl models={[pro, decisions, flash]} primary="deepseek-flash" value="deepseek-flash" onChange={() => {}} />,
  )
  assert.match(duplicate, /Same as primary · deepseek-flash/)
  assert.match(duplicate, /The reserve model matches the primary model/)
  assert.match(duplicate, /Timeouts and incomplete answers do not switch models/)
})

function trigger(markup: string, label: string): string {
  const tag = markup.match(new RegExp(`<button[^>]*aria-label="${label}"[^>]*>`))?.[0]
  assert.ok(tag, `expected a ${label} select trigger`)
  return tag
}
