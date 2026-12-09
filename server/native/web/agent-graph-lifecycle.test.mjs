import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { GraphVisibilityFields } from "./agent-graph-lifecycle.tsx"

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
