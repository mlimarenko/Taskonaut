import type { ReactNode } from "react"
import { cn } from "@/lib/utils"
import { ActionGroup } from "@/components/ui/action-group"

export interface ErrorStateProps {
  title: ReactNode
  message: ReactNode
  icon?: ReactNode
  actions?: ReactNode
  detail?: ReactNode
  className?: string
}

export function ErrorState({ title, message, icon, actions, detail, className }: ErrorStateProps) {
  return (
    <div
      data-slot="error-state"
      className={cn(
        "ta-error-state grid min-w-0 justify-items-start gap-2.5 rounded-xl border bg-background p-4 text-foreground sm:p-6",
        className
      )}
    >
      <div className="flex min-w-0 items-start gap-3">
        {icon && (
          <span className="ta-error-state__icon mt-0.5 text-destructive" aria-hidden="true">
            {icon}
          </span>
        )}
        <div role="alert" className="min-w-0">
          <h2 className="ta-error-state__title text-base font-semibold">{title}</h2>
          <div className="ta-error-state__message text-sm text-muted-foreground">{message}</div>
        </div>
      </div>
      {actions && (
        <ActionGroup className="ta-error-state__actions">{actions}</ActionGroup>
      )}
      {detail && (
        <div className="ta-error-state__detail text-xs break-words text-muted-foreground">{detail}</div>
      )}
    </div>
  )
}
