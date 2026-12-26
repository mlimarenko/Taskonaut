import React, { useRef, useState } from "react"
import { Plus, X } from "lucide-react"
import { Button, Input, Popover, PopoverContent, PopoverTrigger } from "@/components/ui"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { useI18n } from "./i18n"
import { nodeKindLabelKeys } from "./agent-graph-fields-model"
import { graphNodeGlyphs } from "./agent-graph-topology"

const blockCatalog = [
  { kind: "agent", useCase: "editor.useCase.agent" },
  { kind: "decision", useCase: "editor.useCase.decision" },
  { kind: "condition", useCase: "editor.useCase.condition" },
  { kind: "wait", useCase: "editor.useCase.wait" },
  { kind: "deterministic", useCase: "editor.useCase.deterministic" },
  { kind: "workspace", useCase: "editor.useCase.workspace" },
] as const

export function GraphBlockPalette({ source, trigger, tabIndex, disabled, atLimit, agentAvailable, decisionAvailable, modelNotice, onPick }: {
  source?: string
  trigger?: React.Ref<HTMLButtonElement>
  tabIndex?: number
  disabled: boolean
  atLimit: boolean
  agentAvailable: boolean
  decisionAvailable: boolean
  modelNotice: string | null
  onPick: (kind: (typeof blockCatalog)[number]["kind"]) => void
}) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState("")
  const search = useRef<HTMLInputElement>(null)
  const results = useRef<HTMLUListElement>(null)
  const picked = useRef(false)
  const label = source === undefined ? t("editor.addBlockLabel") : t("editor.addAfter", { name: source })
  const button = <PopoverTrigger asChild><Button ref={trigger} type="button" tabIndex={tabIndex}
    variant={source === undefined ? "outline" : "ghost"} size={source === undefined ? "default" : "icon-sm"}
    aria-label={label} title={atLimit ? t("editor.blockLimit") : undefined} disabled={disabled || atLimit}>
    <Plus aria-hidden="true" />{source === undefined && t("editor.addBlock")}
  </Button></PopoverTrigger>
  const filter = query.trim().toLocaleLowerCase()
  const matches = open ? blockCatalog
    .map(item => ({ kind: item.kind, Glyph: graphNodeGlyphs[item.kind], label: t(nodeKindLabelKeys[item.kind]), useCase: t(item.useCase) }))
    .filter(item => `${item.label} ${item.useCase} ${item.kind}`.toLocaleLowerCase().includes(filter)) : []

  return <Popover open={open && !disabled && !atLimit} onOpenChange={value => {
    if (value) { setQuery(""); picked.current = false }
    setOpen(value)
  }}>
    {source === undefined ? button : <Tooltip><TooltipTrigger asChild>{button}</TooltipTrigger>
      <TooltipContent>{label}</TooltipContent></Tooltip>}
    <PopoverContent className="agent-graph-palette" role="dialog" aria-label={t("editor.palette")} align="start" collisionPadding={8}
      onOpenAutoFocus={event => { event.preventDefault(); search.current?.focus() }}
      onCloseAutoFocus={event => { if (picked.current) event.preventDefault() }}>
      <div className="agent-graph-palette-head">
        <Input ref={search} type="search" aria-label={t("editor.paletteSearch")} placeholder={t("editor.paletteSearch")} value={query}
          onChange={event => setQuery(event.target.value)} onKeyDown={event => {
            if (event.nativeEvent.isComposing || !["Enter", "ArrowDown"].includes(event.key)) return
            event.preventDefault()
            results.current?.querySelector<HTMLButtonElement>("button:enabled")?.focus()
          }} />
        <Button type="button" variant="ghost" size="icon" aria-label={t("editor.closePalette")} onClick={() => setOpen(false)}><X /></Button>
      </div>
      <p>{source === undefined ? t("editor.addBlockHelp") : label}</p>
      {modelNotice && <p>{modelNotice}</p>}
      {matches.length
        ? <ul ref={results} className="agent-graph-palette-list">{matches.map(item => <li key={item.kind}>
          <Button type="button" variant="ghost" disabled={item.kind === "agent" && !agentAvailable || item.kind === "decision" && !decisionAvailable} onClick={() => {
            picked.current = true
            setOpen(false)
            onPick(item.kind)
          }}>
            <item.Glyph data-block-kind={item.kind} aria-hidden="true" /><span className="agent-graph-palette-name">{item.label}</span><span className="agent-graph-palette-use">{item.kind === "decision" && !decisionAvailable && !modelNotice ? t("graphFields.noDecisionModels") : item.useCase}</span>
          </Button></li>)}</ul>
        : <p role="status">{t("editor.paletteEmpty")}</p>}
    </PopoverContent>
  </Popover>
}
