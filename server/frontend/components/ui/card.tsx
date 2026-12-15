import * as React from "react"
import { Slot } from "radix-ui"
import { cn } from "@/lib/utils"

export function Card({
  asChild = false,
  inset = false,
  className,
  ...props
}: React.ComponentProps<"div"> & { asChild?: boolean; inset?: boolean }) {
  const Comp = asChild ? Slot.Root : "div"
  return (
    <Comp
      data-slot="card"
      data-inset={inset || undefined}
      className={cn(
        "min-w-0 rounded-xl border text-card-foreground",
        inset ? "bg-secondary" : "bg-card",
        className
      )}
      {...props}
    />
  )
}
