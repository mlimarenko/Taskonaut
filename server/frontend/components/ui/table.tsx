import * as React from "react"
import { cn } from "@/lib/utils"

type TableRegionProps = React.ComponentPropsWithoutRef<"div"> &
  ({ "aria-label": string } | { "aria-labelledby": string })

const TableRegion = React.forwardRef<HTMLDivElement, TableRegionProps>(
  ({ className, tabIndex = 0, ...props }, ref) => (
    <div
      {...props}
      ref={ref}
      role="region"
      tabIndex={tabIndex}
      data-slot="table-region"
      className={cn("ta-table-region relative w-full overflow-auto", className)}
    />
  )
)
TableRegion.displayName = "TableRegion"

const Table = React.forwardRef<HTMLTableElement, React.ComponentPropsWithoutRef<"table">>(
  ({ className, ...props }, ref) => (
    <table
      ref={ref}
      data-slot="table"
      className={cn("ta-table w-full caption-bottom border-collapse text-sm", className)}
      {...props}
    />
  )
)
Table.displayName = "Table"

const TableCaption = React.forwardRef<
  HTMLTableCaptionElement,
  React.ComponentPropsWithoutRef<"caption">
>(({ className, ...props }, ref) => (
  <caption
    ref={ref}
    data-slot="table-caption"
    className={cn("ta-table-caption mt-4 text-sm text-muted-foreground", className)}
    {...props}
  />
))
TableCaption.displayName = "TableCaption"

const TableHeader = React.forwardRef<
  HTMLTableSectionElement,
  React.ComponentPropsWithoutRef<"thead">
>(({ className, ...props }, ref) => (
  <thead
    ref={ref}
    data-slot="table-header"
    className={cn("ta-table-header [&_tr]:border-b", className)}
    {...props}
  />
))
TableHeader.displayName = "TableHeader"

const TableBody = React.forwardRef<
  HTMLTableSectionElement,
  React.ComponentPropsWithoutRef<"tbody">
>(({ className, ...props }, ref) => (
  <tbody
    ref={ref}
    data-slot="table-body"
    className={cn("ta-table-body [&_tr:last-child]:border-0", className)}
    {...props}
  />
))
TableBody.displayName = "TableBody"

const TableRow = React.forwardRef<HTMLTableRowElement, React.ComponentPropsWithoutRef<"tr">>(
  ({ className, ...props }, ref) => (
    <tr
      ref={ref}
      data-slot="table-row"
      className={cn(
        "ta-table-row border-b border-border transition-colors hover:bg-secondary/60 data-[selected]:bg-selection",
        className
      )}
      {...props}
    />
  )
)
TableRow.displayName = "TableRow"

const TableHead = React.forwardRef<
  HTMLTableCellElement,
  React.ComponentPropsWithoutRef<"th">
>(({ className, ...props }, ref) => (
  <th
    ref={ref}
    data-slot="table-head"
    className={cn("ta-table-head h-9 px-3 text-start align-middle text-xs font-medium text-muted-foreground", className)}
    {...props}
  />
))
TableHead.displayName = "TableHead"

const TableCell = React.forwardRef<
  HTMLTableCellElement,
  React.ComponentPropsWithoutRef<"td">
>(({ className, ...props }, ref) => (
  <td
    ref={ref}
    data-slot="table-cell"
    className={cn("ta-table-cell px-3 py-2.5 align-top", className)}
    {...props}
  />
))
TableCell.displayName = "TableCell"

export {
  Table,
  TableBody,
  TableCaption,
  TableCell,
  TableHead,
  TableHeader,
  TableRegion,
  TableRow,
}
export type { TableRegionProps }
