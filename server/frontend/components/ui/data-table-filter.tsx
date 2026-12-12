import * as React from "react"
import { Button } from "@/components/ui/button"
import { Checkbox, TextField } from "@/components/ui/field"
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover"

export interface TableFilterOption {
  value: string
  label: string
  count?: number
  searchText?: string
}

export type TableColumnFilterChange =
  | { type: "toggle"; value: string }
  | { type: "clear" }

export interface TableColumnFilter {
  selected: readonly string[]
  options: readonly TableFilterOption[]
  onChange: (values: string[], change: TableColumnFilterChange) => void
  searchable?: boolean
  onSearch?: (query: string) => void
  onOpenChange?: (open: boolean) => void
  selectedLabel?: (value: string) => string
  state?: {
    kind: "loading" | "error"
    message: React.ReactNode
  }
  loadMore?: {
    label: string
    onClick: () => void
    pending?: boolean
  }
}

export interface TableFilterLabels {
  filter: (column: string, count: number) => string
  search: string
  noOptions: string
  clear: (column: string) => string
}

export function ColumnFilter({
  column,
  filter,
  labels,
  triggerRef,
}: {
  column: string
  filter: TableColumnFilter
  labels: TableFilterLabels
  triggerRef: React.Ref<HTMLButtonElement>
}) {
  const [query, setQuery] = React.useState("")
  const content = React.useRef<HTMLDivElement>(null)
  const selected = new Set(filter.selected)
  const showSearch =
    filter.searchable ?? Boolean(filter.onSearch || filter.options.length > 7 || query)
  const available = new Map(filter.options.map((option) => [option.value, option]))
  const search = query.trim().toLocaleLowerCase()
  const shown = filter.onSearch
    ? filter.options
    : filter.options.filter((option) =>
        [option.label, option.searchText].some((text) =>
          text?.toLocaleLowerCase().includes(search)
        )
      )
  const shownValues = new Set(shown.map((option) => option.value))
  const retained: TableFilterOption[] = filter.selected
    .filter((value) => !shownValues.has(value))
    .map((value) => available.get(value) ?? { value, label: filter.selectedLabel?.(value) ?? value })

  function updateSearch(value: string) {
    setQuery(value)
    filter.onSearch?.(value)
  }

  // A controlled filter can render several times before the focused control disappears.
  const keepFocusOnRemoval = React.useCallback((control: HTMLElement | null) => {
    if (!control) return
    return () => {
      if (control.ownerDocument.activeElement === control) {
        content.current?.focus({ preventScroll: true })
      }
    }
  }, [])

  React.useLayoutEffect(() => {
    const root = content.current
    if (root && root.ownerDocument.activeElement === root && filter.state?.kind !== "loading") {
      root.querySelector("input")?.focus()
    }
  })

  function toggle(value: string) {
    filter.onChange(
      selected.has(value)
        ? filter.selected.filter((item) => item !== value)
        : [...filter.selected, value],
      { type: "toggle", value }
    )
  }

  return (
    <Popover
      onOpenChange={(open) => {
        if (!open && query) updateSearch("")
        filter.onOpenChange?.(open)
      }}
    >
      <PopoverTrigger asChild>
        <Button
          ref={triggerRef}
          type="button"
          variant={selected.size ? "secondary" : "ghost"}
          size="icon-sm"
          className="ta-data-table__filter-trigger px-1.5"
          aria-label={labels.filter(column, selected.size)}
        >
          <span
            className="ta-data-table__funnel size-3.5 bg-current [clip-path:polygon(0_14%,100%_14%,64%_54%,64%_83%,36%_96%,36%_54%)]"
            aria-hidden="true"
          />
          {selected.size > 0 && <span aria-hidden="true">{selected.size}</span>}
        </Button>
      </PopoverTrigger>
      <PopoverContent
        ref={content}
        className="ta-table-popover grid w-[min(20rem,calc(100vw-1rem))] gap-3"
        align="start"
        aria-label={column}
      >
        <strong>{column}</strong>
        {showSearch && (
          <TextField
            ref={keepFocusOnRemoval}
            label={labels.search}
            value={query}
            onChange={(event) => updateSearch(event.target.value)}
          />
        )}
        <fieldset
          className="ta-table-popover__options grid max-h-[min(16rem,40dvh)] min-w-0 gap-0.5 overflow-auto"
          aria-label={column}
        >
          {[...retained, ...shown].map((option) => (
            <label
              className="ta-table-popover__option flex min-h-8 cursor-pointer items-center gap-2 rounded-sm px-1 py-0.5 hover:bg-secondary"
              key={option.value}
            >
              <Checkbox
                ref={keepFocusOnRemoval}
                checked={selected.has(option.value)}
                onChange={() => toggle(option.value)}
              />
              <span className="min-w-0 break-words">{option.label}</span>
              {option.count != null && (
                <small className="ms-auto text-muted-foreground tabular-nums">{option.count}</small>
              )}
            </label>
          ))}
          {!filter.state && !retained.length && !shown.length && <p>{labels.noOptions}</p>}
        </fieldset>
        {filter.state && (
          <div role={filter.state.kind === "error" ? "alert" : "status"}>{filter.state.message}</div>
        )}
        {(filter.loadMore || selected.size > 0) && (
          <div className="ta-table-popover__actions flex flex-wrap items-center gap-1.5">
            {filter.loadMore && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={filter.loadMore.pending}
                onClick={filter.loadMore.onClick}
              >
                {filter.loadMore.label}
              </Button>
            )}
            {selected.size > 0 && (
              <Button
                ref={keepFocusOnRemoval}
                type="button"
                size="sm"
                variant="ghost"
                onClick={() => filter.onChange([], { type: "clear" })}
              >
                {labels.clear(column)}
              </Button>
            )}
          </div>
        )}
      </PopoverContent>
    </Popover>
  )
}
