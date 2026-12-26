import React, { useEffect, useId, useRef, useState } from "react"
import { Bookmark, ChevronDown, ListChecks, Pencil, Plus, Search, Trash2 } from "lucide-react"
import {
  ActionGroup,
  Button,
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
  Field,
  Textarea,
  TextField,
  useDialogFocusReturn,
} from "@/components/ui"
import { useI18n } from "./i18n"
import type { ProcessStarter } from "./process-launch-state"
import "./quick-actions.css"

export const QUICK_ACTION_LABEL_MAX = 80
export const QUICK_ACTION_PROMPT_MAX = 1000

export type QuickActionErrorKey =
  | "quickActions.labelRequired"
  | "quickActions.labelTooLong"
  | "quickActions.promptRequired"
  | "quickActions.promptTooLong"

export type QuickActionTemplateErrors = {
  label?: QuickActionErrorKey
  prompt?: QuickActionErrorKey
}

export function validateQuickActionTemplate(input: { label: string; prompt: string }): {
  errors: QuickActionTemplateErrors
  template: ProcessStarter | null
} {
  const label = input.label.trim()
  const prompt = input.prompt.trim()
  const errors: QuickActionTemplateErrors = {}
  if (!label) errors.label = "quickActions.labelRequired"
  else if (label.length > QUICK_ACTION_LABEL_MAX) errors.label = "quickActions.labelTooLong"
  if (!prompt) errors.prompt = "quickActions.promptRequired"
  else if (prompt.length > QUICK_ACTION_PROMPT_MAX) errors.prompt = "quickActions.promptTooLong"
  return Object.keys(errors).length > 0
    ? { errors, template: null }
    : { errors, template: { label, prompt } }
}

export function applyQuickActionTemplateChange(
  templates: readonly ProcessStarter[],
  index: number | null,
  input: { label: string; prompt: string },
): { templates: ProcessStarter[]; errors: QuickActionTemplateErrors } {
  const { errors, template } = validateQuickActionTemplate(input)
  if (!template || Object.keys(errors).length > 0) return { templates: [...templates], errors }
  if (index === null) return { templates: [...templates, template], errors }
  if (index < 0 || index >= templates.length) return { templates: [...templates], errors }
  return { templates: templates.map((item, position) => position === index ? template : item), errors }
}

export function removeQuickActionTemplate(templates: readonly ProcessStarter[], index: number): ProcessStarter[] {
  if (index < 0 || index >= templates.length) return [...templates]
  return templates.filter((_, position) => position !== index)
}

export function filterQuickActionTemplates(templates: readonly ProcessStarter[], query: string): ProcessStarter[] {
  const needle = query.trim().toLowerCase()
  return templates.filter(({ label, prompt }) =>
    !needle || label.toLowerCase().includes(needle) || prompt.toLowerCase().includes(needle))
}

export type QuickActionSearchFieldDecision = "applyFirst" | "focusResults" | "ignore"

export function decideQuickActionSearchFieldKey(input: {
  key: string
  composing: boolean
  disabled: boolean
  resultCount: number
}): QuickActionSearchFieldDecision {
  if (input.composing || input.disabled || input.resultCount < 1) return "ignore"
  if (input.key === "ArrowDown") return "focusResults"
  if (input.key === "Enter") return "applyFirst"
  return "ignore"
}

export function quickActionSearchListTarget(key: string, index: number, count: number): "input" | number | null {
  if (key !== "ArrowDown" && key !== "ArrowUp") return null
  if (index < 0 || index >= count) return null
  if (key === "ArrowUp" && index === 0) return "input"
  const target = index + (key === "ArrowDown" ? 1 : -1)
  return target >= 0 && target < count ? target : null
}

export type QuickActionSearchCloseDecision =
  | { type: "apply"; prompt: string }
  | { type: "editor" }
  | { type: "focusSearchButton" }
  | { type: "focusTrigger" }
  | { type: "none" }

export function decideQuickActionSearchClose(input: {
  connected: boolean
  pendingPrompt: string | null
  disabled: boolean
  hasEditorReturn: boolean
  compact: boolean
}): QuickActionSearchCloseDecision {
  if (!input.connected) return { type: "none" }
  if (input.pendingPrompt !== null && !input.disabled) return { type: "apply", prompt: input.pendingPrompt }
  if (input.hasEditorReturn) return { type: "editor" }
  return { type: input.compact ? "focusTrigger" : "focusSearchButton" }
}

export type QuickActionsProps = {
  starters: ProcessStarter[]
  templates: ProcessStarter[]
  saveTemplates: (templates: ProcessStarter[]) => Promise<ProcessStarter[]>
  disabled: boolean
  compact?: boolean
  onApply: (prompt: string) => void
  onReturnToEditor?: () => void
}

export function QuickActions({
  starters,
  templates: savedTemplates,
  saveTemplates,
  disabled: blocked,
  compact = false,
  onApply,
  onReturnToEditor,
}: QuickActionsProps) {
  const { t } = useI18n()
  const labelId = useId()
  const promptId = useId()
  const searchId = useId()
  const [templates, setTemplates] = useState<ProcessStarter[]>(savedTemplates)
  const [saving, setSaving] = useState(false)
  const disabled = blocked || saving
  useEffect(() => { setTemplates(savedTemplates) }, [savedTemplates])
  const [searchOpen, setSearchOpen] = useState(false)
  const [searchQuery, setSearchQuery] = useState("")
  const rootRef = useRef<HTMLDivElement>(null)
  const searchButtonRef = useRef<HTMLButtonElement>(null)
  const searchInputRef = useRef<HTMLInputElement>(null)
  const resultsRef = useRef<HTMLUListElement>(null)
  const searchFromMenu = useRef(false)
  const pendingSearchPrompt = useRef<string | null>(null)
  const results = searchOpen ? filterQuickActionTemplates(templates, searchQuery) : []
  const [manageOpen, setManageOpen] = useState(false)
  const [form, setForm] = useState<{ index: number | null; label: string; prompt: string } | null>(null)
  const [errors, setErrors] = useState<QuickActionTemplateErrors>({})
  const [removingIndex, setRemovingIndex] = useState<number | null>(null)
  const [saveFailed, setSaveFailed] = useState(false)
  const triggerRef = useRef<HTMLButtonElement>(null)
  const manageButtonRef = useRef<HTMLButtonElement>(null)
  const labelInputRef = useRef<HTMLInputElement>(null)
  const addButtonRef = useRef<HTMLButtonElement>(null)
  const promptRef = useRef<HTMLTextAreaElement>(null)
  const cancelRemoveRef = useRef<HTMLButtonElement>(null)
  const editRefs = useRef<(HTMLButtonElement | null)[]>([])
  const deleteRefs = useRef<(HTMLButtonElement | null)[]>([])
  const returnTo = useRef<{ index: number; action: "edit" | "delete" } | null>(null)
  const pendingPrompt = useRef<string | null>(null)
  const focus = useDialogFocusReturn(compact ? triggerRef : manageButtonRef)
  const formOpen = form !== null
  const formIndex = form?.index ?? null

  useEffect(() => {
    if (formOpen) labelInputRef.current?.focus()
  }, [formOpen, formIndex])

  useEffect(() => {
    if (formOpen || !manageOpen) return
    if (removingIndex !== null) {
      cancelRemoveRef.current?.focus()
      return
    }
    const target = returnTo.current
    if (!target) return
    returnTo.current = null
    const buttons = target.action === "edit" ? editRefs : deleteRefs
    const button = buttons.current[target.index] ?? addButtonRef.current
    button?.focus()
  }, [formOpen, manageOpen, removingIndex])

  function apply(prompt: string) {
    if (disabled) return
    if (compact) pendingPrompt.current = prompt
    else onApply(prompt)
  }

  function commitTemplates(next: ProcessStarter[]) {
    if (disabled) return
    const previous = templates
    setTemplates(next)
    setSaveFailed(false)
    setSaving(true)
    void saveTemplates(next).then(saved => {
      setTemplates(saved)
    }).catch(() => {
      setTemplates(previous)
      setSaveFailed(true)
    }).finally(() => {
      setSaving(false)
    })
  }

  function openManage() {
    setSaveFailed(false)
    setForm(null)
    setErrors({})
    setRemovingIndex(null)
    setManageOpen(true)
  }

  function changeManageOpen(open: boolean) {
    setManageOpen(open)
    if (open) return
    setForm(null)
    setErrors({})
    setRemovingIndex(null)
    returnTo.current = null
  }

  function startAdd() {
    setRemovingIndex(null)
    setErrors({})
    setForm({ index: null, label: "", prompt: "" })
  }

  function startEdit(index: number) {
    const template = templates[index]
    if (!template) return
    setRemovingIndex(null)
    setErrors({})
    setForm({ index, label: template.label, prompt: template.prompt })
  }

  function cancelForm() {
    returnTo.current = { index: formIndex ?? -1, action: "edit" }
    setForm(null)
    setErrors({})
  }

  function changeField(field: "label" | "prompt", value: string) {
    setForm(previous => previous ? { ...previous, [field]: value } : previous)
    if (errors[field]) setErrors(previous => ({ ...previous, [field]: undefined }))
  }

  function submitTemplate(event: React.FormEvent) {
    event.preventDefault()
    event.stopPropagation()
    if (!form || disabled) return
    const result = applyQuickActionTemplateChange(templates, form.index, form)
    if (Object.keys(result.errors).length > 0) {
      setErrors(result.errors)
      const field = result.errors.label ? labelInputRef.current : promptRef.current
      field?.focus()
      field?.scrollIntoView({ block: "nearest" })
      return
    }
    commitTemplates(result.templates)
    returnTo.current = { index: formIndex ?? templates.length, action: "edit" }
    setForm(null)
    setErrors({})
    setRemovingIndex(null)
  }

  function confirmRemove(index: number) {
    if (disabled) return
    commitTemplates(removeQuickActionTemplate(templates, index))
    returnTo.current = { index: Math.min(index, templates.length - 2), action: "delete" }
    setRemovingIndex(null)
  }

  function openSearch() {
    if (disabled) return
    pendingSearchPrompt.current = null
    setSearchQuery("")
    setSearchOpen(true)
  }

  function applySearchResult(prompt: string) {
    if (disabled) return
    pendingSearchPrompt.current = prompt
    setSearchOpen(false)
  }

  const actionButtons = (
    <>
      {starters.map((starter, index) => (
        <Button key={`starter:${index}:${starter.label}`} type="button" variant="ghost" size="sm" className="quick-action"
          disabled={disabled} onClick={() => apply(starter.prompt)}>
          <span>{starter.label}</span>
        </Button>
      ))}
      {templates.length > 0 && (
        <Button ref={searchButtonRef} type="button" variant="ghost" size="sm" disabled={disabled} onClick={openSearch}>
          <Search size={14} aria-hidden="true" />
          <span>{t("quickActions.searchTitle")}</span>
        </Button>
      )}
      {templates.map((template, index) => (
        <Button key={`template:${index}:${template.label}`} type="button" variant="ghost" size="sm" className="quick-action"
          disabled={disabled} onClick={() => apply(template.prompt)}>
          <Bookmark size={13} aria-hidden="true" />
          <span>{template.label}</span>
        </Button>
      ))}
    </>
  )

  const menuItems = (
    <>
      {starters.length > 0 && <>
        <DropdownMenuLabel>{t("quickActions.processGroup")}</DropdownMenuLabel>
        {starters.map((starter, index) => (
          <DropdownMenuItem key={`starter:${index}:${starter.label}`} disabled={disabled}
            onSelect={() => apply(starter.prompt)}>
            <span>{starter.label}</span>
          </DropdownMenuItem>
        ))}
      </>}
      {templates.length > 0 && <>
        {starters.length > 0 && <DropdownMenuSeparator />}
        <DropdownMenuLabel>{t("quickActions.manage")}</DropdownMenuLabel>
        <DropdownMenuItem disabled={disabled} className="quick-actions-search-menu-item"
          onSelect={() => { searchFromMenu.current = true }}>
          <Search size={14} aria-hidden="true" />
          <span>{t("quickActions.searchTitle")}</span>
        </DropdownMenuItem>
        {templates.map((template, index) => (
          <DropdownMenuItem key={`template:${index}:${template.label}`} disabled={disabled}
            onSelect={() => apply(template.prompt)}>
            <Bookmark size={14} aria-hidden="true" />
            <span>{template.label}</span>
          </DropdownMenuItem>
        ))}
      </>}
      {(starters.length > 0 || templates.length > 0) && <DropdownMenuSeparator />}
      <DropdownMenuItem disabled={disabled} onSelect={openManage}>
        <Pencil size={14} aria-hidden="true" />
        <span>{t("quickActions.manage")}</span>
      </DropdownMenuItem>
    </>
  )

  return (
    <div ref={rootRef} className="quick-actions" data-compact={compact || undefined}>
      {compact ? (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button ref={triggerRef} type="button" variant="ghost" size="icon-sm" className="quick-actions-menu-trigger"
              aria-label={t("quickActions.openMenu")} title={t("quickActions.openMenu")} disabled={disabled}>
              <ListChecks size={16} aria-hidden="true" />
              <ChevronDown size={11} aria-hidden="true" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="start" className="quick-actions-menu" aria-label={t("quickActions.group")}
            onCloseAutoFocus={event => {
              if (searchFromMenu.current) {
                searchFromMenu.current = false
                if (!disabled && rootRef.current?.isConnected) {
                  event.preventDefault()
                  openSearch()
                }
                return
              }
              const prompt = pendingPrompt.current
              if (prompt === null) return
              pendingPrompt.current = null
              event.preventDefault()
              if (!disabled) onApply(prompt)
            }}>
            {menuItems}
          </DropdownMenuContent>
        </DropdownMenu>
      ) : (
        <div className="quick-actions-row" role="group" aria-label={t("quickActions.group")}>
          {actionButtons}
          <Button ref={manageButtonRef} type="button" variant="ghost" size="sm" className="quick-action quick-actions-manage"
            disabled={disabled} onClick={openManage}>
            <ListChecks size={14} aria-hidden="true" />
            <span>{t("quickActions.manage")}</span>
          </Button>
        </div>
      )}
      <Dialog open={manageOpen} onOpenChange={changeManageOpen}>
        <DialogContent className="quick-actions-dialog" closeLabel={t("common.close")} {...focus}>
          <DialogHeader>
            <DialogTitle>{t("quickActions.dialogTitle")}</DialogTitle>
            <DialogDescription>{t("quickActions.dialogDescription")}</DialogDescription>
          </DialogHeader>
          {saveFailed && <p role="alert" className="quick-actions-error">{t("quickActions.saveFailed")}</p>}
          {form ? (
            <form className="quick-actions-form" noValidate onSubmit={submitTemplate}>
              <h3 className="quick-actions-form-title">
                {t(form.index === null ? "quickActions.add" : "quickActions.editTitle")}
              </h3>
              <TextField ref={labelInputRef} id={labelId} label={t("quickActions.label")} value={form.label}
                maxLength={QUICK_ACTION_LABEL_MAX} required disabled={disabled}
                error={errors.label ? t(errors.label) : undefined}
                onChange={event => changeField("label", event.target.value)} />
              <Field id={promptId} label={t("quickActions.prompt")} required
                error={errors.prompt ? t(errors.prompt) : undefined}>
                {control => (
                  <Textarea {...control} ref={promptRef} value={form.prompt} maxLength={QUICK_ACTION_PROMPT_MAX} disabled={disabled}
                    rows={5} onChange={event => changeField("prompt", event.target.value)} />
                )}
              </Field>
              <DialogFooter>
                <Button type="button" variant="ghost" disabled={disabled} onClick={cancelForm}>
                  {t("quickActions.cancel")}
                </Button>
                <Button type="submit" disabled={disabled}>{t("quickActions.save")}</Button>
              </DialogFooter>
            </form>
          ) : <>
            {templates.length > 0 ? (
              <ul className="quick-actions-list">
                {templates.map((template, index) => (
                  <li key={`${index}:${template.label}`} className="quick-actions-item">
                    {removingIndex === index ? (
                      <div className="quick-actions-confirm">
                        <p role="alert">{t("quickActions.deleteConfirm", { label: template.label })}</p>
                        <ActionGroup align="end">
                          <Button type="button" variant="ghost" size="sm" disabled={disabled}
                            ref={cancelRemoveRef} onClick={() => { returnTo.current = { index, action: "delete" }; setRemovingIndex(null) }}>
                            {t("quickActions.cancel")}
                          </Button>
                          <Button type="button" variant="destructive" size="sm" disabled={disabled}
                            onClick={() => confirmRemove(index)}>
                            {t("quickActions.deleteConfirmAction")}
                          </Button>
                        </ActionGroup>
                      </div>
                    ) : (
                      <>
                        <div className="quick-actions-item-text">
                          <strong>{template.label}</strong>
                          <p>{template.prompt}</p>
                        </div>
                        <ActionGroup align="end" className="quick-actions-item-actions">
                          <Button type="button" variant="ghost" size="sm" disabled={disabled}
                            ref={node => { editRefs.current[index] = node }} onClick={() => startEdit(index)}>
                            <Pencil size={14} aria-hidden="true" />
                            <span>{t("quickActions.edit")}</span>
                          </Button>
                          <Button type="button" variant="ghost" size="sm" className="quick-actions-danger" disabled={disabled}
                            ref={node => { deleteRefs.current[index] = node }} onClick={() => setRemovingIndex(index)}>
                            <Trash2 size={14} aria-hidden="true" />
                            <span>{t("quickActions.delete")}</span>
                          </Button>
                        </ActionGroup>
                      </>
                    )}
                  </li>
                ))}
              </ul>
            ) : <p className="quick-actions-empty">{t("quickActions.empty")}</p>}
            <DialogFooter>
              <Button ref={addButtonRef} type="button" variant="outline" disabled={disabled} onClick={startAdd}>
                <Plus size={14} aria-hidden="true" />
                <span>{t("quickActions.add")}</span>
              </Button>
            </DialogFooter>
          </>}
        </DialogContent>
      </Dialog>
      <Dialog open={searchOpen} onOpenChange={setSearchOpen}>
        <DialogContent className="quick-actions-dialog quick-actions-search-dialog" closeLabel={t("common.close")}
          closeButtonClassName="quick-actions-search-close"
          onOpenAutoFocus={event => {
            if (!searchInputRef.current) return
            event.preventDefault()
            searchInputRef.current.focus()
          }}
          onCloseAutoFocus={event => {
            event.preventDefault()
            const prompt = pendingSearchPrompt.current
            pendingSearchPrompt.current = null
            const decision = decideQuickActionSearchClose({
              connected: Boolean(rootRef.current?.isConnected),
              pendingPrompt: prompt,
              disabled,
              hasEditorReturn: Boolean(onReturnToEditor),
              compact,
            })
            if (decision.type === "apply") onApply(decision.prompt)
            else if (decision.type === "editor") onReturnToEditor?.()
            else if (decision.type === "focusSearchButton") searchButtonRef.current?.focus()
            else if (decision.type === "focusTrigger") triggerRef.current?.focus()
          }}>
          <DialogHeader>
            <DialogTitle>{t("quickActions.searchTitle")}</DialogTitle>
            <DialogDescription>{t("quickActions.searchDescription")}</DialogDescription>
          </DialogHeader>
          <TextField ref={searchInputRef} id={searchId} label={t("quickActions.searchLabel")}
            value={searchQuery} autoComplete="off" onChange={event => setSearchQuery(event.target.value)}
            onKeyDown={event => {
              const decision = decideQuickActionSearchFieldKey({
                key: event.key,
                composing: event.nativeEvent.isComposing,
                disabled,
                resultCount: results.length,
              })
              if (decision === "ignore") return
              if (decision === "focusResults") {
                const first = resultsRef.current?.querySelector("button")
                if (!first) return
                event.preventDefault()
                first.focus()
                return
              }
              const first = results[0]
              if (!first) return
              event.preventDefault()
              applySearchResult(first.prompt)
            }} />
          {results.length > 0 ? (
            <ul ref={resultsRef} className="quick-actions-search-results" onKeyDown={event => {
              if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return
              const buttons = Array.from(event.currentTarget.querySelectorAll("button"))
              const index = buttons.findIndex(button => button === event.target)
              if (index < 0) return
              event.preventDefault()
              const target = quickActionSearchListTarget(event.key, index, buttons.length)
              if (target === "input") searchInputRef.current?.focus()
              else if (target !== null) buttons[target]?.focus()
            }}>
              {results.map(({ label, prompt }, index) => (
                <li key={`${index}:${label}`}>
                  <button type="button" className="quick-actions-search-result" disabled={disabled}
                    onClick={() => applySearchResult(prompt)}>
                    <strong>{label}</strong>
                    <span>{prompt}</span>
                  </button>
                </li>
              ))}
            </ul>
          ) : <p role="status" className="quick-actions-empty">{t("quickActions.searchEmpty")}</p>}
        </DialogContent>
      </Dialog>
    </div>
  )
}
