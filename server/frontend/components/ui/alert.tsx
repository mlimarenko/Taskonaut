import * as React from "react"
import { cva, type VariantProps } from "class-variance-authority"
import { cn } from "@/lib/utils"

const alertVariants = cva(
  "relative grid w-full grid-cols-[0_minmax(0,1fr)] items-start gap-y-0.5 rounded-lg border px-4 py-3 text-sm wrap-anywhere has-[>svg]:grid-cols-[calc(var(--spacing)*4)_minmax(0,1fr)] has-[>svg]:gap-x-3 [&>svg]:size-4 [&>svg]:translate-y-0.5 [&>svg]:text-current",
  {
    variants: {
      variant: {
        default: "bg-card text-card-foreground",
        destructive: "border-(--ui-danger-border) bg-(--ui-danger-bg) text-(--ui-danger)",
      },
    },
    defaultVariants: {
      variant: "default",
    },
  }
)

function Alert({
  className,
  variant,
  ...props
}: React.ComponentProps<"div"> & VariantProps<typeof alertVariants>) {
  return (
    <div
      data-slot="alert"
      role="alert"
      className={cn(alertVariants({ variant }), className)}
      {...props}
    />
  )
}

function AlertTitle({ className, ...props }: React.ComponentProps<"div">) {
  return (
    <div
      data-slot="alert-title"
      className={cn(
        "col-start-2 min-h-4 font-medium tracking-tight",
        className
      )}
      {...props}
    />
  )
}

function AlertDescription({
  className,
  ...props
}: React.ComponentProps<"div">) {
  return (
    <div
      data-slot="alert-description"
      className={cn(
        "col-start-2 grid justify-items-start gap-1 text-sm [&_p]:leading-relaxed",
        className
      )}
      {...props}
    />
  )
}

function Notice({
  children,
  error = false,
  role = "note",
  returnFocus,
}: {
  children: React.ReactNode
  error?: boolean
  role?: "note" | "status"
  returnFocus?: React.RefObject<HTMLElement | null>
}) {
  const notice = React.useRef<HTMLDivElement>(null)
  React.useLayoutEffect(() => {
    const node = notice.current
    return () => {
      if (node?.contains(document.activeElement)) returnFocus?.current?.focus()
    }
  }, [returnFocus])

  return (
    <Alert
      ref={notice}
      role={error ? "alert" : role}
      variant={error ? "destructive" : "default"}
      className={cn("w-auto min-w-0 px-3", !error && "bg-secondary")}
    >
      <AlertDescription className="flex min-w-0 flex-wrap items-center gap-2">
        {children}
      </AlertDescription>
    </Alert>
  )
}

export { Alert, AlertTitle, AlertDescription, Notice }
