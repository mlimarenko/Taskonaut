import * as React from "react"
import { cva, type VariantProps } from "class-variance-authority"
import { Slot } from "radix-ui"
import { cn } from "@/lib/utils"

const buttonVariants = cva(
  "ta-button inline-flex min-w-0 max-w-full shrink-0 items-center justify-center gap-2 rounded-md text-sm font-medium whitespace-normal outline-none transition-colors focus-visible:ring-[3px] focus-visible:ring-ring/50 disabled:pointer-events-none disabled:opacity-50 [&_svg]:pointer-events-none [&_svg]:shrink-0",
  {
    variants: {
      variant: {
        default: "bg-primary text-primary-foreground hover:bg-primary/90",
        destructive:
          "bg-destructive text-white hover:bg-destructive/90 focus-visible:ring-destructive/20",
        outline:
          "border border-input bg-background text-foreground hover:bg-accent hover:text-accent-foreground",
        secondary:
          "bg-secondary text-secondary-foreground hover:bg-secondary/80",
        ghost: "hover:bg-accent hover:text-accent-foreground",
        link: "text-primary underline-offset-4 hover:underline",
      },
      size: {
        default: "min-h-9 px-4 py-1.5",
        xs: "min-h-7 rounded-md px-2 py-1 text-xs",
        sm: "min-h-8 rounded-md px-3 py-1",
        lg: "min-h-11 rounded-md px-6 py-2",
        icon: "size-9",
        "icon-xs": "size-7",
        "icon-sm": "size-8",
        "icon-lg": "size-11",
      },
    },
    defaultVariants: {
      variant: "default",
      size: "default",
    },
  }
)

type ButtonOptions = VariantProps<typeof buttonVariants>

function buttonVariantsFor({ variant, size, className }: ButtonOptions & { className?: string } = {}) {
  return cn(buttonVariants({ variant, size }), className)
}

type ButtonProps = React.ComponentPropsWithoutRef<"button"> &
  ButtonOptions & { asChild?: boolean }

const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  ({ asChild = false, variant = "default", size = "default", className, ...props }, ref) => {
    const Component = asChild ? Slot.Root : "button"
    return (
      <Component
        ref={ref}
        data-slot="button"
        data-variant={variant}
        data-size={size}
        className={buttonVariantsFor({ variant, size, className })}
        {...props}
      />
    )
  }
)
Button.displayName = "Button"

export { Button, buttonVariantsFor as buttonVariants }
export type { ButtonProps }
