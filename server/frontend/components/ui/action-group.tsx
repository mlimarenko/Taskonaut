import * as React from "react"
import { cn } from "@/lib/utils"

interface ActionGroupProps extends React.ComponentPropsWithoutRef<"div"> {
  align?: "start" | "end"
}

const ActionGroup = React.forwardRef<HTMLDivElement, ActionGroupProps>(
  ({ align = "start", className, ...props }, ref) => (
    <div
      ref={ref}
      data-slot="action-group"
      data-align={align}
      className={cn(
        "ta-action-group flex min-w-0 flex-wrap items-center gap-2",
        align === "end" && "justify-end",
        className
      )}
      {...props}
    />
  )
)
ActionGroup.displayName = "ActionGroup"

export { ActionGroup }
export type { ActionGroupProps }
