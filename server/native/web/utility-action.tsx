import React, { type ComponentProps } from "react"
import { Button } from "@piping-space/ui"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"

type UtilityActionProps = Omit<ComponentProps<typeof Button>, "size" | "variant" | "aria-label"> & {
  label: string
  tooltip?: string
}

export function UtilityAction({ label, tooltip = label, className, ...props }: UtilityActionProps) {
  return <Tooltip>
    <TooltipTrigger asChild>
      <Button {...props} aria-label={label} variant="ghost" size="icon-sm"
        className={className ? `utility-action ${className}` : "utility-action"} />
    </TooltipTrigger>
    <TooltipContent sideOffset={6} collisionPadding={8}>{tooltip}</TooltipContent>
  </Tooltip>
}
