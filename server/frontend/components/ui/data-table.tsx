import * as React from "react"
import { ArrowDown, ArrowUp } from "lucide-react"
import { cn } from "@/lib/utils"
import { Button } from "@/components/ui/button"
import { Checkbox, TextField } from "@/components/ui/field"
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover"
import {
  Table,
  TableBody,
  TableCaption,
  TableCell,
  TableHead,
  TableHeader,
  TableRegion,
  TableRow,
} from "@/components/ui/table"
import {
  ColumnFilter,
  type TableColumnFilter,
  type TableFilterLabels,
} from "@/components/ui/data-table-filter"

export type TableSortDirection = "ascending" | "descending"

export interface TableSort {
  column: string
  direction: TableSortDirection
}

export interface DataTableColumn<Row> {
  id: string
  header: string
  cell: (row: Row) => React.ReactNode
  sortable?: boolean
  filter?: TableColumnFilter
  required?: boolean
  align?: "start" | "end"
}

export interface DataTableLabels extends TableFilterLabels {
  sort: (column: string, next: TableSortDirection | undefined) => string
  columns: string
  clearAll: string
  previous: string
  next: string
  pagination: string
  selectPage: string
  selectRow: (key: string) => string
  order: string
  widths: string
  moveColumn: (column: string, direction: "earlier" | "later") => string
  columnWidth: (column: string) => string
  autoWidth: string
  resetColumnWidth: (column: string) => string
}

export interface DataTableSelection<Row> {
  selected: ReadonlySet<string>
  onChange: (keys: Set<string>) => void
  canSelect?: (row: Row) => boolean
  actions?: React.ReactNode
}

export interface DataTableRowActivation<Row> {
  onActivate: (row: Row) => void
  canActivate?: (row: Row) => boolean
}

export interface DataTableProps<Row> {
  columns: readonly DataTableColumn<Row>[]
  rows: readonly Row[]
  rowKey: (row: Row) => string
  label: string
  labels: DataTableLabels
  sort?: TableSort
  onSortChange?: (sort: TableSort | undefined) => void
  onClearAll?: () => void
  visibility?: { hidden: ReadonlySet<string>; onChange: (ids: Set<string>) => void }
  /**
   * Optional controlled column layout. Omit to keep order and widths in memory.
   * `order` lists column ids (unknown ids ignored, missing columns keep source order);
   * `widths` maps column ids to pixels, clamped to the data table min/max width.
   */
  layout?: { order?: readonly string[]; widths?: Readonly<Record<string, number>> }
  onLayoutChange?: (layout: { order: readonly string[]; widths: Readonly<Record<string, number>> }) => void
  selection?: DataTableSelection<Row>
  rowActivation?: DataTableRowActivation<Row>
  pagination?: { page: number; pageCount: number; label: string; onChange: (page: number) => void }
  state?: { kind: "loading" | "error" | "empty"; content: React.ReactNode }
  empty: React.ReactNode
  toolbar?: React.ReactNode
  density?: "comfortable" | "compact"
  className?: string
}

export const dataTableColumnMinWidth = 80
export const dataTableColumnMaxWidth = 640
export const dataTableColumnWidthStep = 8

export function clampDataTableColumnWidth(value: number): number | undefined {
  if (!Number.isFinite(value)) return undefined
  return Math.min(dataTableColumnMaxWidth, Math.max(dataTableColumnMinWidth, Math.round(value)))
}

function normalizedColumnWidth(value: unknown): number | undefined {
  return typeof value === "number" ? clampDataTableColumnWidth(value) : undefined
}

function isProtectedDataTableColumn<Row>(columns: readonly DataTableColumn<Row>[], column: DataTableColumn<Row>) {
  return columns[0]?.id === column.id || column.required === true
}

/** Apply a preferred id order, keeping the first source column first and appending new columns. */
export function orderDataTableColumns<Row>(
  columns: readonly DataTableColumn<Row>[],
  order: readonly string[] | undefined,
): DataTableColumn<Row>[] {
  if (!columns.length) return []
  const byId = new Map<string, DataTableColumn<Row>>()
  for (const column of columns) if (!byId.has(column.id)) byId.set(column.id, column)
  const ordered: DataTableColumn<Row>[] = []
  const seen = new Set<string>()
  const first = columns[0]
  if (first) {
    ordered.push(first)
    seen.add(first.id)
  }
  for (const id of order ?? []) {
    if (seen.has(id)) continue
    const column = byId.get(id)
    if (!column) continue
    ordered.push(column)
    seen.add(id)
  }
  for (const column of columns) {
    if (seen.has(column.id)) continue
    ordered.push(column)
    seen.add(column.id)
  }
  return ordered
}

/** Swap one movable column with an adjacent movable column; protected columns keep their place. */
export function reorderDataTableColumn<Row>(
  columns: readonly DataTableColumn<Row>[],
  order: readonly string[] | undefined,
  id: string,
  direction: "earlier" | "later",
): string[] | undefined {
  const ordered = orderDataTableColumns(columns, order)
  const ids = ordered.map((column) => column.id)
  const position = ids.indexOf(id)
  if (position < 0) return undefined
  const column = ordered[position]
  if (!column || isProtectedDataTableColumn(columns, column)) return undefined
  const targetPosition = position + (direction === "earlier" ? -1 : 1)
  if (targetPosition < 0 || targetPosition >= ordered.length) return undefined
  const target = ordered[targetPosition]
  if (!target || isProtectedDataTableColumn(columns, target)) return undefined
  const next = [...ids]
  ;[next[position], next[targetPosition]] = [next[targetPosition], next[position]]
  return next
}

function columnWidthStyle(width: number | undefined): React.CSSProperties | undefined {
  return width === undefined
    ? undefined
    : { "--ta-column-width": `${width}px` } as React.CSSProperties
}

const interactiveControls = [
  "a",
  "button",
  "input",
  "select",
  "textarea",
  "summary",
  "label",
  "[contenteditable]:not([contenteditable='false'])",
  "[role='button']",
  "[role='link']",
  "[role='checkbox']",
  "[role='radio']",
  "[role='switch']",
  "[role='menuitem']",
  "[role='menuitemcheckbox']",
  "[role='menuitemradio']",
  "[role='option']",
  "[role='tab']",
  "[role='textbox']",
  "[role='combobox']",
  "[role='slider']",
  "[role='spinbutton']",
].join(",")

function SortControl({
  column,
  direction,
  onChange,
  label,
}: {
  column: string
  direction?: TableSortDirection
  onChange: (next: TableSortDirection | undefined) => void
  label: DataTableLabels["sort"]
}) {
  const next =
    direction === "ascending" ? "descending" : direction === "descending" ? undefined : "ascending"
  return (
    <Button
      type="button"
      variant="ghost"
      size="sm"
      className="ta-data-table__sort justify-start px-1.5"
      aria-label={label(column, next)}
      onClick={() => onChange(next)}
    >
      <span>{column}</span>
      <span className="ta-data-table__sort-mark text-muted-foreground" aria-hidden="true">
        {direction === "ascending" ? "↑" : direction === "descending" ? "↓" : "↕"}
      </span>
    </Button>
  )
}

function PageCheckbox({
  checked,
  mixed,
  disabled,
  label,
  onChange,
}: {
  checked: boolean
  mixed: boolean
  disabled: boolean
  label: string
  onChange: (checked: boolean) => void
}) {
  const ref = React.useRef<HTMLInputElement>(null)
  React.useEffect(() => {
    if (ref.current) ref.current.indeterminate = mixed
  }, [mixed])
  return (
    <label className="ta-data-table__check-target inline-grid min-h-6 min-w-6 cursor-pointer place-items-center">
      <Checkbox
        ref={ref}
        aria-label={label}
        checked={checked}
        disabled={disabled}
        onChange={(event) => onChange(event.target.checked)}
      />
    </label>
  )
}

function ColumnWidthControl({
  column,
  width,
  labels,
  onChange,
}: {
  column: string
  width?: number
  labels: { width: (column: string) => string; auto: string }
  onChange: (value: number | undefined) => void
}) {
  const [draft, setDraft] = React.useState(width === undefined ? "" : String(width))
  const lastWidth = React.useRef(width)
  React.useEffect(() => {
    if (lastWidth.current === width) return
    lastWidth.current = width
    setDraft(width === undefined ? "" : String(width))
  }, [width])

  function commit(raw: string) {
    const trimmed = raw.trim()
    if (!trimmed) {
      onChange(undefined)
      setDraft("")
      return
    }
    const next = clampDataTableColumnWidth(Number(trimmed))
    if (next === undefined) {
      setDraft(width === undefined ? "" : String(width))
      return
    }
    onChange(next)
    setDraft(String(next))
  }

  return (
    <TextField
      type="number"
      min={dataTableColumnMinWidth}
      max={dataTableColumnMaxWidth}
      step={dataTableColumnWidthStep}
      label={labels.width(column)}
      placeholder={labels.auto}
      value={draft}
      onChange={(event) => {
        const raw = event.target.value
        setDraft(raw)
        if (!raw.trim()) {
          onChange(undefined)
          return
        }
        const parsed = Number(raw)
        if (Number.isFinite(parsed) && parsed >= dataTableColumnMinWidth && parsed <= dataTableColumnMaxWidth) {
          onChange(Math.round(parsed))
        }
      }}
      onBlur={(event) => commit(event.target.value)}
      onKeyDown={(event) => {
        if (event.key !== "Enter") return
        event.preventDefault()
        commit(event.currentTarget.value)
      }}
    />
  )
}

export function DataTable<Row>({
  columns,
  rows,
  rowKey,
  label,
  labels,
  sort,
  onSortChange,
  onClearAll,
  visibility,
  layout,
  onLayoutChange,
  selection,
  rowActivation,
  pagination,
  state,
  empty,
  toolbar,
  density = "comfortable",
  className,
}: DataTableProps<Row>) {
  const region = React.useRef<HTMLDivElement>(null)
  const grid = React.useRef<HTMLTableElement>(null)
  const header = React.useRef<HTMLTableSectionElement>(null)
  const headerControls = React.useRef(new Map<string, HTMLButtonElement>())
  const [internalOrder, setInternalOrder] = React.useState<readonly string[]>([])
  const [internalWidths, setInternalWidths] = React.useState<Readonly<Record<string, number>>>({})
  const order = layout?.order ?? internalOrder
  const widthValues = layout?.widths ?? internalWidths
  const orderedColumns = orderDataTableColumns(columns, order)
  const sourceIndex = new Map(columns.map((column, index) => [column.id, index]))
  const effectiveWidths = new Map<string, number>()
  for (const [id, value] of Object.entries(widthValues)) {
    const width = normalizedColumnWidth(value)
    if (width !== undefined) effectiveWidths.set(id, width)
  }
  const active = orderedColumns.filter((column) => column.filter?.selected.length)
  const visible = orderedColumns.filter(
    (column) =>
      sourceIndex.get(column.id) === 0 ||
      column.required ||
      sort?.column === column.id ||
      column.filter?.selected.length ||
      !visibility?.hidden.has(column.id)
  )
  const hasColumnControl = columns.length > 0
  const selectableKeys = selection
    ? rows.filter((row) => selection.canSelect?.(row) !== false).map(rowKey)
    : []
  const selectedOnPage = selectableKeys.filter((key) => selection?.selected.has(key)).length
  const stateContent = state?.content ?? empty
  const layoutLabels = {
    order: labels.order,
    widths: labels.widths,
    move: labels.moveColumn,
    width: labels.columnWidth,
    auto: labels.autoWidth,
    resetWidth: labels.resetColumnWidth,
  }

  function commitLayout(nextOrder: readonly string[], nextWidths: Readonly<Record<string, number>>) {
    const normalizedOrder = orderDataTableColumns(columns, nextOrder).map((column) => column.id)
    const normalizedWidths: Record<string, number> = {}
    for (const [id, value] of Object.entries(nextWidths)) {
      const width = normalizedColumnWidth(value)
      if (width !== undefined) normalizedWidths[id] = width
    }
    if (!layout?.order) setInternalOrder(normalizedOrder)
    if (!layout?.widths) setInternalWidths(normalizedWidths)
    onLayoutChange?.({ order: normalizedOrder, widths: normalizedWidths })
  }

  function moveColumn(id: string, direction: "earlier" | "later") {
    const nextOrder = reorderDataTableColumn(columns, order, id, direction)
    if (nextOrder) commitLayout(nextOrder, widthValues)
  }

  function setColumnWidth(id: string, value: number | undefined) {
    const nextWidths = { ...widthValues }
    if (value === undefined) delete nextWidths[id]
    else {
      const width = clampDataTableColumnWidth(value)
      if (width === undefined) delete nextWidths[id]
      else nextWidths[id] = width
    }
    commitLayout(order, nextWidths)
  }

  React.useEffect(() => {
    const viewport = region.current
    const table = grid.current
    const heading = header.current
    if (!viewport || !table || !heading) return
    const updateEdges = () => {
      const position = Math.abs(viewport.scrollLeft)
      const end = viewport.scrollWidth - viewport.clientWidth
      viewport.toggleAttribute("data-overflow-start", position > 1)
      viewport.toggleAttribute("data-overflow-end", position < end - 1)
    }
    const resize = new ResizeObserver(() => {
      viewport.style.setProperty("--ta-table-header-height", `${heading.offsetHeight}px`)
      updateEdges()
    })
    resize.observe(viewport)
    resize.observe(table)
    resize.observe(heading)
    viewport.addEventListener("scroll", updateEdges, { passive: true })
    return () => {
      resize.disconnect()
      viewport.removeEventListener("scroll", updateEdges)
    }
  }, [])

  function headerControl(id: string): React.Ref<HTMLButtonElement> {
    return (node) => {
      if (node) headerControls.current.set(id, node)
      else headerControls.current.delete(id)
    }
  }

  function restoreHeaderFocus(id?: string) {
    const trigger = id && !visibility?.hidden.has(id) ? headerControls.current.get(id) : undefined
    ;(trigger ?? region.current)?.focus()
  }

  function setSelection(keys: readonly string[], selected: boolean) {
    if (!selection) return
    const next = new Set(selection.selected)
    for (const key of keys) {
      if (selected) next.add(key)
      else next.delete(key)
    }
    selection.onChange(next)
  }

  function activateRow(event: React.MouseEvent<HTMLTableRowElement>, row: Row) {
    if (!rowActivation) return
    const target = event.target
    if (!(target instanceof Node) || !event.currentTarget.contains(target)) return
    if (event.defaultPrevented) return
    if (target instanceof Element && target.closest(interactiveControls)) return
    rowActivation.onActivate(row)
  }

  return (
    <section
      className={cn("ta-data-table grid min-w-0 gap-3 text-foreground", className)}
      data-density={density}
      aria-label={label}
    >
      {(toolbar || active.length > 0 || hasColumnControl || selection?.actions) && (
        <div className="ta-data-table__toolbar flex min-w-0 flex-wrap items-center gap-1.5">
          {toolbar}
          {active.map((column) => (
            <Button
              key={column.id}
              type="button"
              size="sm"
              variant="secondary"
              aria-label={labels.clear(column.header)}
              onClick={() => {
                restoreHeaderFocus(column.id)
                column.filter?.onChange([], { type: "clear" })
              }}
            >
              {column.header} <span aria-hidden="true">{column.filter?.selected.length} ×</span>
            </Button>
          ))}
          {active.length > 0 && onClearAll && (
            <Button
              type="button"
              size="sm"
              variant="ghost"
              onClick={() => {
                restoreHeaderFocus(active[0]?.id)
                onClearAll()
              }}
            >
              {labels.clearAll}
            </Button>
          )}
          {hasColumnControl && (
            <Popover>
              <PopoverTrigger asChild>
                <Button type="button" variant="outline" size="sm">
                  {labels.columns}
                </Button>
              </PopoverTrigger>
              <PopoverContent className="ta-table-popover" aria-label={labels.columns} align="end">
                <strong>{labels.columns}</strong>
                {visibility && (
                  <fieldset className="ta-table-popover__options" aria-label={labels.columns}>
                    {orderedColumns.map((column) => (
                      <label className="ta-table-popover__option" key={column.id}>
                        <Checkbox
                          checked={visible.includes(column)}
                          disabled={
                            sourceIndex.get(column.id) === 0 ||
                            column.required ||
                            sort?.column === column.id ||
                            Boolean(column.filter?.selected.length)
                          }
                          onChange={(event) => {
                            const next = new Set(visibility.hidden)
                            if (event.target.checked) next.delete(column.id)
                            else next.add(column.id)
                            visibility.onChange(next)
                          }}
                        />
                        {column.header}
                      </label>
                    ))}
                  </fieldset>
                )}
                <fieldset className="ta-table-popover__group" aria-label={layoutLabels.order}>
                  <legend className="ta-table-popover__legend">{layoutLabels.order}</legend>
                  <div className="ta-table-popover__column-list">
                    {orderedColumns.map((column) => {
                      const earlier = reorderDataTableColumn(columns, order, column.id, "earlier")
                      const later = reorderDataTableColumn(columns, order, column.id, "later")
                      return (
                        <div className="ta-table-popover__column" key={column.id}>
                          <span className="ta-table-popover__column-label">{column.header}</span>
                          <Button
                            type="button"
                            variant="ghost"
                            size="icon-sm"
                            aria-label={layoutLabels.move(column.header, "earlier")}
                            disabled={!earlier}
                            onClick={() => moveColumn(column.id, "earlier")}
                          >
                            <ArrowUp aria-hidden="true" />
                          </Button>
                          <Button
                            type="button"
                            variant="ghost"
                            size="icon-sm"
                            aria-label={layoutLabels.move(column.header, "later")}
                            disabled={!later}
                            onClick={() => moveColumn(column.id, "later")}
                          >
                            <ArrowDown aria-hidden="true" />
                          </Button>
                        </div>
                      )
                    })}
                  </div>
                </fieldset>
                <fieldset className="ta-table-popover__group" aria-label={layoutLabels.widths}>
                  <legend className="ta-table-popover__legend">{layoutLabels.widths}</legend>
                  <div className="ta-table-popover__column-list">
                    {orderedColumns.map((column) => {
                      const width = effectiveWidths.get(column.id)
                      return (
                        <div className="ta-table-popover__column ta-table-popover__column-width" key={column.id}>
                          <ColumnWidthControl
                            column={column.header}
                            width={width}
                            labels={layoutLabels}
                            onChange={(value) => setColumnWidth(column.id, value)}
                          />
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            aria-label={layoutLabels.resetWidth(column.header)}
                            disabled={width === undefined}
                            onClick={() => setColumnWidth(column.id, undefined)}
                          >
                            {layoutLabels.auto}
                          </Button>
                        </div>
                      )
                    })}
                  </div>
                </fieldset>
              </PopoverContent>
            </Popover>
          )}
          {selection?.actions}
        </div>
      )}
      <TableRegion
        ref={region}
        aria-label={label}
        className="ta-data-table__region rounded-xl border"
        aria-busy={state?.kind === "loading"}
      >
        <Table className="ta-data-table__table" ref={grid}>
          <TableCaption className="ta-data-table__caption">{label}</TableCaption>
          <TableHeader ref={header}>
            <TableRow>
              {selection && (
                <TableHead scope="col" className="ta-data-table__selection">
                  <PageCheckbox
                    checked={selectableKeys.length > 0 && selectedOnPage === selectableKeys.length}
                    mixed={selectedOnPage > 0 && selectedOnPage < selectableKeys.length}
                    disabled={!selectableKeys.length}
                    label={labels.selectPage}
                    onChange={(checked) => setSelection(selectableKeys, checked)}
                  />
                </TableHead>
              )}
              {visible.map((column) => {
                const direction = sort?.column === column.id ? sort.direction : undefined
                const width = effectiveWidths.get(column.id)
                return (
                  <TableHead
                    key={column.id}
                    scope="col"
                    data-column-id={column.id}
                    data-column-width={width}
                    style={columnWidthStyle(width)}
                    data-align={column.align}
                    aria-sort={direction}
                  >
                    <div className="ta-data-table__heading flex min-w-0 flex-wrap items-center gap-1">
                      {column.sortable && onSortChange ? (
                        <SortControl
                          column={column.header}
                          direction={direction}
                          label={labels.sort}
                          onChange={(next) =>
                            onSortChange(next ? { column: column.id, direction: next } : undefined)
                          }
                        />
                      ) : (
                        <span>{column.header}</span>
                      )}
                      {column.filter && (
                        <ColumnFilter
                          column={column.header}
                          filter={column.filter}
                          labels={labels}
                          triggerRef={headerControl(column.id)}
                        />
                      )}
                    </div>
                  </TableHead>
                )
              })}
            </TableRow>
          </TableHeader>
          <TableBody>
            {state && (state.kind !== "empty" || !rows.length) ? (
              <TableRow>
                <TableCell
                  colSpan={Math.max(1, visible.length + Number(Boolean(selection)))}
                  className="ta-data-table__status p-4 text-muted-foreground"
                >
                  <div role={state.kind === "error" ? "alert" : "status"}>{stateContent}</div>
                </TableCell>
              </TableRow>
            ) : null}
            {rows.map((row) => {
              const key = rowKey(row)
              const selected = selection?.selected.has(key) ?? false
              const activation = rowActivation?.canActivate?.(row) === false ? undefined : rowActivation
              return (
                <TableRow
                  key={key}
                  data-selected={selected || undefined}
                  data-activatable={activation ? true : undefined}
                  onClick={activation ? (event) => activateRow(event, row) : undefined}
                >
                  {selection && (
                    <TableCell className="ta-data-table__selection w-px">
                      <label className="ta-data-table__check-target inline-grid min-h-6 min-w-6 place-items-center">
                        <Checkbox
                          aria-label={labels.selectRow(key)}
                          disabled={selection.canSelect?.(row) === false}
                          checked={selected}
                          onChange={(event) => setSelection([key], event.target.checked)}
                        />
                      </label>
                    </TableCell>
                  )}
                  {visible.map((column) => {
                    const width = effectiveWidths.get(column.id)
                    return (
                      <TableCell
                        key={column.id}
                        data-column-id={column.id}
                        data-column-width={width}
                        style={columnWidthStyle(width)}
                        data-align={column.align}
                      >
                        {column.cell(row)}
                      </TableCell>
                    )
                  })}
                </TableRow>
              )
            })}
            {!rows.length && !state && (
              <TableRow>
                <TableCell
                  colSpan={Math.max(1, visible.length + Number(Boolean(selection)))}
                  className="ta-data-table__status p-4 text-muted-foreground"
                >
                  {empty}
                </TableCell>
              </TableRow>
            )}
          </TableBody>
        </Table>
      </TableRegion>
      {pagination && (
        <nav className="ta-data-table__pagination flex flex-wrap items-center justify-between gap-1.5" aria-label={labels.pagination}>
          <span role="status" className="text-sm text-muted-foreground">
            {pagination.label}
          </span>
          <div className="flex flex-wrap gap-1.5">
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={pagination.page <= 1}
              onClick={() => pagination.onChange(pagination.page - 1)}
            >
              {labels.previous}
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={pagination.page >= pagination.pageCount}
              onClick={() => pagination.onChange(pagination.page + 1)}
            >
              {labels.next}
            </Button>
          </div>
        </nav>
      )}
    </section>
  )
}
