import React, { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react"
import {
  $createLineBreakNode, $createParagraphNode, $createTextNode, $getNodeByKey, $getRoot, $getSelection,
  $isNodeSelection, $isRangeSelection, $isTextNode, COMMAND_PRIORITY_HIGH, COPY_COMMAND, CUT_COMMAND,
  HISTORY_PUSH_TAG, KEY_DOWN_COMMAND, PASTE_COMMAND, SKIP_DOM_SELECTION_TAG, type LexicalNode,
} from "lexical"
import { LexicalComposer } from "@lexical/react/LexicalComposer"
import { useLexicalComposerContext } from "@lexical/react/LexicalComposerContext"
import { ContentEditable } from "@lexical/react/LexicalContentEditable"
import { PlainTextPlugin } from "@lexical/react/LexicalPlainTextPlugin"
import { HistoryPlugin } from "@lexical/react/LexicalHistoryPlugin"
import { LexicalErrorBoundary } from "@lexical/react/LexicalErrorBoundary"
import { mergeRegister } from "@lexical/utils"
import { Target } from "lucide-react"
import { Button, Popover, PopoverAnchor, PopoverContent } from "@piping-space/ui"
import { csrfToken } from "./api"
import { listInvocableSkills } from "./generated/api"
import { SkillIcon, skillDisplayName, skillScopeName, type ComposerSkill } from "./skill-content"
import { $createSkillNode, SkillNode } from "./skill-node"
import { skillDisplayText, skillMentions, skillQueryAllowed, transcriptSkills } from "./skill-mentions"
import { InterfaceError, useI18n } from "./i18n"
import "./skill-composer.css"

type Query = { key: string; start: number; end: number; text: string }
type Props = {
  value: string; onChange: (value: string) => void; onSend: (value: string) => void
  onGoalSelect?: () => void
  onPaste?: React.ClipboardEventHandler<HTMLElement>
  placeholder: string; shared?: boolean; disabled?: boolean; sessionId?: string; focusRequest?: number
}
const CLIPBOARD_TYPE = "application/x-taskonaut-message"
const GOAL_COMMAND: ComposerSkill = {
  id: "command:goal", reference: "goal", name: "goal", scope: "Command",
  description: "Set a goal to keep pursuing.",
}

function $textNodes(text: string): LexicalNode[] {
  return text.split("\n").flatMap((line, index) => [
    ...(index ? [$createLineBreakNode()] : []), ...(line ? [$createTextNode(line)] : []),
  ])
}
function $contentNodes(value: string, legacy = false): LexicalNode[] {
  const nodes: LexicalNode[] = []
  let offset = 0
  for (const skill of legacy ? transcriptSkills(value) : skillMentions(value)) {
    nodes.push(...$textNodes(value.slice(offset, skill.start)), $createSkillNode(skill))
    offset = skill.end
  }
  nodes.push(...$textNodes(value.slice(offset)))
  return nodes
}
function $setContent(value: string) { $getRoot().clear().append($createParagraphNode().append(...$contentNodes(value, true))) }
function $query(): Query | null {
  const selection = $getSelection()
  if (!$isRangeSelection(selection) || !selection.isCollapsed() || selection.anchor.type !== "text") return null
  const node = selection.anchor.getNode()
  if (!$isTextNode(node)) return null
  const offset = selection.anchor.offset, text = node.getTextContent()
  const match = /(?:^|[\s([{])\/([A-Za-z0-9_.:-]*)$/.exec(text.slice(0, offset))
  if (!match) return null
  const preceding = selection.clone()
  preceding.anchor.set($getRoot().getKey(), 0, "element")
  if (!skillQueryAllowed(preceding.getTextContent())) return null
  return { key: node.getKey(), start: offset - match[1].length - 1,
    end: offset + (/^[A-Za-z0-9_.:-]*/.exec(text.slice(offset))?.[0].length || 0), text: match[1] }
}

export const SkillComposer = React.forwardRef<HTMLDivElement, Props>(function SkillComposer(props, ref) {
  return <LexicalComposer initialConfig={{
    namespace: "taskonaut-composer", nodes: [SkillNode], editable: !props.disabled,
    onError: error => { throw error }, editorState: () => $setContent(props.value),
  }}><InlineComposer {...props} inputRef={ref} /><HistoryPlugin /></LexicalComposer>
})

function InlineComposer({ value, onChange, onSend, onGoalSelect, onPaste, placeholder, shared = false, disabled = false, sessionId, focusRequest = 0, inputRef }: Props & { inputRef: React.ForwardedRef<HTMLDivElement> }) {
  const { t } = useI18n()
  const [editor] = useLexicalComposerContext()
  const input = useRef<HTMLDivElement | null>(null), latest = useRef({ onChange, onSend })
  const bindInput = useCallback((node: HTMLDivElement | null) => {
    input.current = node
    if (typeof inputRef === "function") inputRef(node)
    else if (inputRef) inputRef.current = node
  }, [inputRef])
  latest.current = { onChange, onSend }
  const id = useId(), auth = csrfToken(), scope = `${auth}:${shared}:${sessionId || ""}`
  const [focused, setFocused] = useState(false), [dismissed, setDismissed] = useState(false)
  const [query, setQuery] = useState<Query | null>(null), [version, setVersion] = useState(0), [active, setActive] = useState(0)
  const [empty, setEmpty] = useState(!value)
  const emitted = useRef(value), appliedFocus = useRef(focusRequest)
  const [state, setState] = useState<{ scope: string; rows: ComposerSkill[]; loading: boolean; error: { reason: unknown } | null }>({ scope: "", rows: [], loading: false, error: null })
  const wantsPicker = focused && query !== null && !disabled

  useEffect(() => editor.registerUpdateListener(({ editorState, tags }) => {
    editorState.read(() => {
      const next = $getRoot().getTextContent()
      setEmpty(!next)
      const nextQuery = $query()
      setQuery(previous => previous?.key === nextQuery?.key && previous?.start === nextQuery?.start
        && previous?.end === nextQuery?.end && previous?.text === nextQuery?.text ? previous : nextQuery)
      if (!tags.has("external-value") && emitted.current !== next) {
        emitted.current = next; latest.current.onChange(next)
      }
    })
  }), [editor])
  useLayoutEffect(() => {
    const focus = focusRequest !== appliedFocus.current
    const changed = value !== emitted.current
    if (!changed && !focus) return
    emitted.current = value
    appliedFocus.current = focusRequest
    // Commit the starter and its caret together before another input event can
    // replace the selection. A later animation frame could interrupt typing.
    editor.update(() => {
      if (changed) $setContent(value)
      if (focus) $getRoot().selectEnd()
    }, { tag: focus ? ["external-value"] : ["external-value", SKIP_DOM_SELECTION_TAG], discrete: true })
  }, [editor, value, focusRequest])
  useEffect(() => { editor.setEditable(!disabled) }, [editor, disabled])
  useEffect(() => {
    // The catalog can change in Settings or another chat while the composer stays mounted.
    if (!wantsPicker) {
      setState({ scope: "", rows: [], loading: false, error: null })
      return
    }
    const controller = new AbortController()
    setState({ scope, rows: [], loading: true, error: null })
    void (async () => {
      const rows = new Map<string, ComposerSkill>()
      let offset = 0
      do {
        const { data: page } = await listInvocableSkills({ query: { shared, offset, limit: 100, ...(sessionId ? { session_id: sessionId } : {}) }, signal: controller.signal })
        if (controller.signal.aborted || csrfToken() !== auth) return
        if (!page || !Array.isArray(page.skills) || typeof page.has_more !== "boolean") throw new InterfaceError('chat.skillListInvalidPagination')
        for (const skill of page.skills) rows.set(skill.reference, skill)
        if (!page.has_more) break
        if (!Number.isSafeInteger(page.next_offset) || page.next_offset === null || page.next_offset <= offset || page.next_offset > 10000) throw new InterfaceError('chat.skillListInvalidPagination')
        offset = page.next_offset
      } while (true)
      setState({ scope, rows: [...rows.values()], loading: false, error: null })
    })().catch(reason => { if (!controller.signal.aborted && csrfToken() === auth) setState({ scope, rows: [], loading: false, error: { reason } }) })
    return () => controller.abort()
  }, [scope, wantsPicker, version])
  useEffect(() => { setActive(0); setDismissed(false) }, [query?.key, query?.start, query?.text])
  useEffect(() => {
    const clear = () => { setState({ scope: "", rows: [], loading: false, error: null }); setVersion(value => value + 1) }
    window.addEventListener("taskonaut:access-changed", clear)
    return () => window.removeEventListener("taskonaut:access-changed", clear)
  }, [])
  const rows = state.scope === scope ? state.rows : []
  const loading = state.scope !== scope || state.loading
  const commands = /^\/[a-z]*$/i.test(value.trim()) && "goal".startsWith((query?.text || "").toLowerCase()) ? [GOAL_COMMAND] : []
  const matches = [...commands, ...rows.filter(skill => `${skill.name} ${skill.reference} ${skill.description}`.toLowerCase().includes((query?.text || "").toLowerCase()))
    .sort((a, b) => Number(b.name === query?.text) - Number(a.name === query?.text) || a.name.localeCompare(b.name)).slice(0, 30)
  ]
  const selectedIndex = Math.min(active, Math.max(matches.length - 1, 0))
  const open = wantsPicker && !dismissed
  function pick(skill: ComposerSkill) {
    if (!query) return
    if (skill.id === "command:goal" && onGoalSelect) {
      editor.update(() => { $setContent(""); $getRoot().selectEnd() }, { tag: HISTORY_PUSH_TAG })
      onGoalSelect(); setDismissed(true); editor.focus(); return
    }
    editor.update(() => {
      const node = $getNodeByKey(query.key)
      if (!$isTextNode(node)) return
      node.select(query.start, query.end)
      const selection = $getSelection()
      if ($isRangeSelection(selection)) selection.insertNodes(skill.id === "command:goal"
        ? [$createTextNode("/goal ")] : [$createSkillNode(skill), $createTextNode(" ")])
    }, { tag: HISTORY_PUSH_TAG })
    setDismissed(true); editor.focus()
  }
  useEffect(() => editor.registerCommand(KEY_DOWN_COMMAND, event => {
    if (event.isComposing || editor.isComposing()) return false
    if (open && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
      event.preventDefault(); setActive(index => matches.length ? (index + (event.key === "ArrowDown" ? 1 : -1) + matches.length) % matches.length : 0); return true
    }
    if (open && event.key === "Escape") { event.preventDefault(); setDismissed(true); return true }
    if (open && !event.shiftKey && (event.key === "Enter" || event.key === "Tab") && matches.length) {
      event.preventDefault(); pick(matches[selectedIndex]); return true
    }
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault()
      if (!open || (!loading && !state.error)) latest.current.onSend($getRoot().getTextContent())
      return true
    }
    return false
  }, COMMAND_PRIORITY_HIGH), [editor, open, matches, selectedIndex, query, loading, state.error])
  useEffect(() => {
    function copy(event: ClipboardEvent | KeyboardEvent | null, cut: boolean) {
      const selection = $getSelection()
      if (!event || !("clipboardData" in event) || !event.clipboardData || !selection) return false
      const text = selection.getTextContent()
      if (!skillMentions(text).length) return false
      event.preventDefault()
      event.clipboardData.setData("text/plain", skillDisplayText(text))
      event.clipboardData.setData(CLIPBOARD_TYPE, text)
      if (cut && $isRangeSelection(selection)) selection.removeText()
      else if (cut && $isNodeSelection(selection)) selection.getNodes().forEach(node => node.remove())
      return true
    }
    return mergeRegister(
      editor.registerCommand(COPY_COMMAND, event => copy(event, false), COMMAND_PRIORITY_HIGH),
      editor.registerCommand(CUT_COMMAND, event => copy(event, true), COMMAND_PRIORITY_HIGH),
      editor.registerCommand(PASTE_COMMAND, event => {
        if (!("clipboardData" in event) || !event.clipboardData) return false
        const text = event.clipboardData.getData(CLIPBOARD_TYPE) || event.clipboardData.getData("text/plain")
        const selection = $getSelection()
        if (!$isRangeSelection(selection) || !skillMentions(text).length) return false
        event.preventDefault(); selection.insertNodes($contentNodes(text)); return true
      }, COMMAND_PRIORITY_HIGH),
    )
  }, [editor])
  useEffect(() => {
    if (open) document.getElementById(`${id}-${selectedIndex}`)?.scrollIntoView({ block: "nearest" })
  }, [open, selectedIndex, id])
  return <div className="skill-composer">
    <Popover open={open} onOpenChange={next => { if (!next) setDismissed(true) }}>
      <PopoverAnchor asChild>
        <div className="skill-editor-wrap">
          <PlainTextPlugin ErrorBoundary={LexicalErrorBoundary} contentEditable={
            <ContentEditable ref={bindInput}
              className="skill-editor" aria-label={t('chat.messageEditor')} aria-multiline="true" aria-disabled={disabled}
              aria-controls={open ? id : undefined} aria-expanded={open} aria-autocomplete="list"
              aria-describedby={open ? `${id}-help` : undefined}
              aria-activedescendant={open && matches.length ? `${id}-${selectedIndex}` : undefined}
              onFocus={() => setFocused(true)} onBlur={() => setFocused(false)}
              onPasteCapture={event => { onPaste?.(event); if (event.defaultPrevented) event.stopPropagation() }} />
          } />
          {empty && <span className="skill-editor-placeholder" aria-hidden="true">{placeholder}</span>}
        </div>
      </PopoverAnchor>
      <PopoverContent className="skill-picker" side="top" align="start" sideOffset={8}
        onOpenAutoFocus={event => event.preventDefault()} onCloseAutoFocus={event => event.preventDefault()}
        onInteractOutside={event => { if (event.target instanceof Node && input.current?.contains(event.target)) event.preventDefault() }}>
        <div className="skill-picker-heading">{commands.length ? t('chat.commandsAndSkills') : t('chat.skills')}</div>
        <span className="visually-hidden" id={`${id}-help`}>{t('chat.skillPickerHelp')}</span>
        {(!loading && !state.error || commands.length > 0) && (matches.length ? <div id={id} role="listbox" aria-label={t('chat.skills')} className="skill-options">{matches.map((skill, index) =>
            <button type="button" role="option" aria-selected={selectedIndex === index} tabIndex={-1}
              id={`${id}-${index}`} key={skill.reference} className="skill-option"
              title={`${skillDisplayName(skill.name)} · ${skillScopeName(skill.scope)}\n${skill.id === "command:goal" ? t('chat.goalCommandDescription') : skill.description}`}
              onMouseDown={event => event.preventDefault()} onClick={() => pick(skill)}>
              <span className="skill-option-icon">{skill.id === "command:goal" ? <Target size={16} /> : <SkillIcon />}</span>
              <span className="skill-option-copy"><span className="skill-option-title">{skillDisplayName(skill.name)}</span><span className="skill-option-description">{skill.id === "command:goal" ? t('chat.goalCommandDescription') : skill.description}</span></span>
              <span className="skill-option-scope">{skillScopeName(skill.scope)}</span>
            </button>)}</div>
          : <p role="status">{shared ? t('chat.noMatchingSharedSkills') : t('chat.noMatchingSkills')} <a href="#settings/skills">{t('chat.viewSkills')}</a></p>)}
        {loading && <p role="status">{t('chat.loadingSkills')}</p>}
        {Boolean(state.error) && <div role="alert"><p>{t('chat.skillsLoadFailed')}</p><Button type="button" variant="outline" size="sm" onMouseDown={event => event.preventDefault()} onClick={() => setVersion(value => value + 1)}>{t('chat.retrySkills')}</Button></div>}
      </PopoverContent>
    </Popover>
  </div>
}
