import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { registerHooks } from "node:module"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"

registerHooks({
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true }
    if (url.endsWith(".svg")) return { format: "module", source: 'export default ""', shortCircuit: true }
    return nextLoad(url, context)
  },
})

const {
  DataTable,
  clampDataTableColumnWidth,
  dataTableColumnMaxWidth,
  dataTableColumnMinWidth,
  orderDataTableColumns,
  reorderDataTableColumn,
} = await import("../../frontend/components/ui/data-table")

type Row = { id: string; name: string; role: string; status: string; detail: string }
const columns = [
  { id: "name", header: "Name", cell: (row: Row) => row.name },
  { id: "role", header: "Role", required: true, cell: (row: Row) => row.role },
  { id: "status", header: "Status", cell: (row: Row) => row.status },
  { id: "detail", header: "Detail", cell: (row: Row) => row.detail },
]
const rows: Row[] = [{ id: "1", name: "Alice", role: "Admin", status: "Enabled", detail: "Note" }]
const labels = {
  sort: (column: string, next: string | undefined) => `Sort ${column} ${next ?? "none"}`,
  filter: (column: string, count: number) => `Filter ${column} ${count}`,
  search: "Search",
  noOptions: "No values",
  clear: (column: string) => `Clear ${column}`,
  clearAll: "Reset table",
  columns: "Columns",
  previous: "Previous",
  next: "Next",
  pagination: "Pages",
  selectPage: "Select page",
  selectRow: (row: string) => `Select ${row}`,
  order: "Column order",
  widths: "Column widths",
  moveColumn: (column: string, direction: string) => `Move ${column} ${direction}`,
  columnWidth: (column: string) => `Width of ${column}`,
  autoWidth: "Auto",
  resetColumnWidth: (column: string) => `Reset width of ${column}`,
}

function columnIds(markup: string) {
  return [...markup.matchAll(/data-column-id="([^"]+)"/g)].map((match) => match[1])
}

test("column order keeps the first column first, ignores unknown ids and appends new columns", () => {
  assert.deepEqual(
    orderDataTableColumns(columns, ["detail", "missing", "name", "status"]).map((column) => column.id),
    ["name", "detail", "status", "role"],
  )
  assert.deepEqual(orderDataTableColumns(columns, undefined).map((column) => column.id), [
    "name",
    "role",
    "status",
    "detail",
  ])
})

test("moving columns protects the first and required columns and swaps adjacent movable columns", () => {
  assert.equal(reorderDataTableColumn(columns, undefined, "name", "later"), undefined)
  assert.equal(reorderDataTableColumn(columns, undefined, "role", "later"), undefined)
  assert.equal(reorderDataTableColumn(columns, undefined, "status", "earlier"), undefined)
  assert.equal(reorderDataTableColumn(columns, undefined, "detail", "later"), undefined)
  assert.deepEqual(reorderDataTableColumn(columns, undefined, "detail", "earlier"), [
    "name",
    "role",
    "detail",
    "status",
  ])
  assert.deepEqual(reorderDataTableColumn(columns, ["name", "role", "detail", "status"], "status", "earlier"), [
    "name",
    "role",
    "status",
    "detail",
  ])
  assert.equal(reorderDataTableColumn(columns, undefined, "missing", "later"), undefined)
})

test("column widths clamp between the configured minimum and maximum", () => {
  assert.equal(clampDataTableColumnWidth(10), dataTableColumnMinWidth)
  assert.equal(clampDataTableColumnWidth(Number.MAX_SAFE_INTEGER), dataTableColumnMaxWidth)
  assert.equal(clampDataTableColumnWidth(123.6), 124)
  assert.equal(clampDataTableColumnWidth(Number.NaN), undefined)
})

test("controlled layout applies order and widths to header and body cells and keeps protected visibility", () => {
  const html = renderToStaticMarkup(
    <DataTable<Row>
      columns={columns}
      rows={rows}
      rowKey={(row) => row.id}
      label="Test table"
      labels={labels}
      empty={null}
      layout={{
        order: ["detail", "missing", "name", "status"],
        widths: { name: 160, detail: 9999, role: -5 },
      }}
      visibility={{ hidden: new Set(["status", "role", "name"]), onChange: () => {} }}
    />,
  )
  assert.ok(html.includes(">Columns</button>"))

  const thead = html.slice(html.indexOf("<thead"), html.indexOf("</thead>"))
  const tbody = html.slice(html.indexOf("<tbody"), html.indexOf("</tbody>"))
  const expected = ["name", "detail", "role"]
  assert.deepEqual(columnIds(thead), expected)
  assert.deepEqual(columnIds(tbody), expected)
  assert.ok(thead.includes("--ta-column-width:160px"))
  assert.ok(tbody.includes("--ta-column-width:160px"))
  assert.ok(thead.includes(`--ta-column-width:${dataTableColumnMaxWidth}px`))
  assert.ok(thead.includes(`--ta-column-width:${dataTableColumnMinWidth}px`))
})

test("sorted columns stay visible while hidden visibility state excludes other columns", () => {
  const html = renderToStaticMarkup(
    <DataTable<Row>
      columns={columns}
      rows={rows}
      rowKey={(row) => row.id}
      label="Test table"
      labels={labels}
      empty={null}
      sort={{ column: "status", direction: "ascending" }}
      visibility={{ hidden: new Set(["status", "detail"]), onChange: () => {} }}
    />,
  )
  assert.deepEqual(columnIds(html.slice(html.indexOf("<thead"), html.indexOf("</thead"))), [
    "name",
    "role",
    "status",
  ])
  assert.match(html, /aria-sort="ascending"/)
})

test("narrow settings tables key responsive rules by column identity and clear custom widths", () => {
  const settingsCss = readFileSync(new URL("./settings.css", import.meta.url), "utf8")
  const responsive = settingsCss.slice(
    settingsCss.indexOf("@container settings-table (max-width: 780px)"),
    settingsCss.indexOf(".native-settings .ns-skills-table pre"),
  )
  assert.ok(responsive.length > 0)
  assert.doesNotMatch(responsive, /:nth-child\(/)
  assert.match(responsive, /ns-secrets-table[^{]*\[data-column-id="scope"\][^}]*display: none/)
  assert.match(responsive, /ns-credentials-table[^{]*\[data-column-id="lifetime"\][^}]*display: none/)
  assert.match(responsive, /ns-skills-table[^{]*\[data-column-id="updated"\][^}]*display: none/)
  assert.match(responsive, /ns-connections-table[^{]*\[data-column-id="provider"\][^}]*display: none/)
  assert.match(responsive, /ns-users-table tr > \[data-column-id="name"\][^}]*grid-area: user/)
  assert.match(responsive, /ns-users-table tr > \[data-column-id="role"\][^}]*grid-area: role/)
  assert.match(responsive, /ns-users-table tr > \[data-column-id="access"\][^}]*grid-area: access/)
  assert.match(responsive, /ns-users-table tr > \[data-column-id="actions"\][^}]*grid-area: actions/)
  assert.match(responsive, /\[data-column-width\][^{]*\{[^}]*width: auto;[^}]*min-width: 0;[^}]*max-width: none;/s)

  const dataTableCss = readFileSync(new URL("../../frontend/components/ui/data-table.css", import.meta.url), "utf8")
  assert.match(dataTableCss, /\.ta-data-table__table \[data-column-width\]\s*\{[^}]*width: var\(--ta-column-width\)/s)
})
