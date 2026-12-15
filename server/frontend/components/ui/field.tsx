import * as React from "react"
import { cn } from "@/lib/utils"

export type InputProps = React.ComponentPropsWithoutRef<"input">
export type TextareaProps = React.ComponentPropsWithoutRef<"textarea">

const controlClasses =
  "ta-input w-full min-w-0 rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground shadow-xs outline-none transition-[color,box-shadow] placeholder:text-muted-foreground focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/50 disabled:cursor-not-allowed disabled:opacity-50 aria-invalid:border-(--ui-danger)"

const Input = React.forwardRef<HTMLInputElement, InputProps>(
  ({ className, ...props }, ref) => (
    <input
      ref={ref}
      data-slot="input"
      className={cn(controlClasses, "h-9", className)}
      {...props}
    />
  )
)
Input.displayName = "Input"

export type CheckboxProps = Omit<InputProps, "type">

const Checkbox = React.forwardRef<HTMLInputElement, CheckboxProps>(
  ({ className, ...props }, ref) => (
    <input
      ref={ref}
      type="checkbox"
      data-slot="checkbox"
      className={cn(
        "ta-checkbox size-4 shrink-0 cursor-pointer appearance-none rounded-[4px] border border-input bg-background outline-none transition-colors checked:border-primary checked:bg-primary focus-visible:ring-[3px] focus-visible:ring-ring/50 disabled:cursor-not-allowed disabled:opacity-50",
        className
      )}
      {...props}
    />
  )
)
Checkbox.displayName = "Checkbox"

const Textarea = React.forwardRef<HTMLTextAreaElement, TextareaProps>(
  ({ className, ...props }, ref) => (
    <textarea
      ref={ref}
      data-slot="textarea"
      className={cn(controlClasses, "ta-textarea min-h-24 resize-y", className)}
      {...props}
    />
  )
)
Textarea.displayName = "Textarea"

export interface FieldControlProps
  extends Pick<React.AriaAttributes, "aria-describedby" | "aria-invalid"> {
  id: string
  required?: boolean | undefined
}

export interface FieldProps
  extends Pick<React.AriaAttributes, "aria-describedby" | "aria-invalid"> {
  id?: string | undefined
  label: React.ReactNode
  description?: React.ReactNode
  error?: React.ReactNode
  required?: boolean | undefined
  className?: string | undefined
  children: (control: FieldControlProps) => React.ReactNode
}

function Field({
  id,
  label,
  description,
  error,
  required,
  className,
  children,
  "aria-describedby": existingDescription,
  "aria-invalid": invalid,
}: FieldProps) {
  const generatedId = React.useId()
  const controlId = id ?? generatedId
  const hasDescription = Boolean(description) || description === 0
  const hasError = Boolean(error) || error === 0
  const descriptionId = hasDescription ? `${controlId}-description` : undefined
  const errorId = hasError ? `${controlId}-error` : undefined
  const describedBy =
    [existingDescription, descriptionId, errorId].filter(Boolean).join(" ") || undefined

  return (
    <div data-slot="field" className={cn("ta-field grid min-w-0 gap-1.5", className)}>
      <label
        data-slot="field-label"
        className="ta-field__label text-sm font-medium text-foreground"
        htmlFor={controlId}
      >
        {label}
        {required && (
          <span aria-hidden="true" className="ta-field__required">
            {" "}*
          </span>
        )}
      </label>
      {hasDescription && (
        <div data-slot="field-description" className="ta-field__description text-xs text-muted-foreground" id={descriptionId}>
          {description}
        </div>
      )}
      {children({
        id: controlId,
        required,
        "aria-describedby": describedBy,
        "aria-invalid": hasError || invalid,
      })}
      {hasError && (
        <div role="alert" data-slot="field-error" className="ta-field__error text-xs text-(--ui-danger)" id={errorId}>
          {error}
        </div>
      )}
    </div>
  )
}

export function useFieldErrorFocus(field: React.RefObject<HTMLInputElement | null> | null, error: { message: string } | null) {
  React.useEffect(() => {
    if (!error || !field?.current) return
    field.current.focus()
    field.current.closest('[data-slot="field"]')?.scrollIntoView({ block: "nearest" })
  }, [field, error])
}

export interface TextFieldProps extends InputProps {
  label: React.ReactNode
  description?: React.ReactNode
  error?: React.ReactNode
  fieldClassName?: string
}

const TextField = React.forwardRef<HTMLInputElement, TextFieldProps>(
  (
    {
      id,
      label,
      description,
      error,
      fieldClassName,
      required,
      "aria-describedby": describedBy,
      "aria-invalid": invalid,
      ...props
    },
    ref
  ) => (
    <Field
      id={id}
      label={label}
      description={description}
      error={error}
      className={fieldClassName}
      required={required}
      aria-describedby={describedBy}
      aria-invalid={invalid}
    >
      {(control) => <Input {...props} {...control} ref={ref} />}
    </Field>
  )
)
TextField.displayName = "TextField"

export { Checkbox, Field, Input, Textarea, TextField }
