import * as React from "react"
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
  selection?: DataTableSelection<Row>
  rowActivation?: DataTableRowActivation<Row>
  pagination?: { page: number; pageCount: number; label: string; onChange: (page: number) => void }
  state?: { kind: "loading" | "error" | "empty"; content: React.ReactNode }
  empty: React.ReactNode
  toolbar?: React.ReactNode
  density?: "comfortable" | "compact"
  className?: string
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
  const active = columns.filter((column) => column.filter?.selected.length)
  const visible = columns.filter(
    (column, index) =>
      index === 0 ||
      column.required ||
      sort?.column === column.id ||
      column.filter?.selected.length ||
      !visibility?.hidden.has(column.id)
  )
  const hasColumnControl = visibility && columns.some((column, index) => index > 0 && !column.required)
  const selectableKeys = selection
    ? rows.filter((row) => selection.canSelect?.(row) !== false).map(rowKey)
    : []
  const selectedOnPage = selectableKeys.filter((key) => selection?.selected.has(key)).length
  const stateContent = state?.content ?? empty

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
                <fieldset className="ta-table-popover__options" aria-label={labels.columns}>
                  {columns.map((column, index) => (
                    <label className="ta-table-popover__option" key={column.id}>
                      <Checkbox
                        checked={visible.includes(column)}
                        disabled={
                          index === 0 ||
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
                return (
                  <TableHead
                    key={column.id}
                    scope="col"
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
                  {visible.map((column) => (
                    <TableCell key={column.id} data-align={column.align}>
                      {column.cell(row)}
                    </TableCell>
                  ))}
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
