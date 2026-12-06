import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { GraphLifecycleActions, GraphVisibilityFields, requestPublication } from "./agent-graph-lifecycle.tsx"

test("visibility checkboxes report their distinct fields", () => {
  const changes = []
  const tree = GraphVisibilityFields({
    internal: false, retired: true, disabled: false, internalLabel: "Internal", retiredLabel: "Retired",
    onChange: (field, value) => changes.push([field, value]),
  })
  const labels = React.Children.toArray(tree.props.children)
  const internal = React.Children.toArray(labels[0].props.children)[0]
  const retired = React.Children.toArray(labels[1].props.children)[0]
  assert.equal(internal.props.checked, false)
  assert.equal(retired.props.checked, true)
  internal.props.onChange({ target: { checked: true } })
  retired.props.onChange({ target: { checked: false } })
  assert.deepEqual(changes, [["internal", true], ["retired", false]])
})

test("lifecycle buttons expose callbacks and default retirement protection", () => {
  const calls = []
  const tree = GraphLifecycleActions({
    disabledPublish: false, disabledRetire: true, publishTitle: "Ready", publishLabel: "Overwrite",
    retireLabel: "Delete process", onPublish: () => calls.push("publish"), onRetire: () => calls.push("retire"),
  })
  const [publish, retire] = React.Children.toArray(tree.props.children)
  assert.equal(publish.props.disabled, false)
  assert.equal(retire.props.disabled, true)
  publish.props.onClick()
  assert.deepEqual(calls, ["publish"])
})

test("first publication starts directly and overwrite requires confirmation", () => {
  const calls = []
  requestPublication(undefined, () => calls.push("publish"), () => calls.push("confirm"))
  requestPublication(2, () => calls.push("publish"), () => calls.push("confirm"))
  assert.deepEqual(calls, ["publish", "confirm"])
})
