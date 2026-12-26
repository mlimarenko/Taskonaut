import React from "react"
import { Archive, ChevronDown, FolderPlus, Inbox, SlidersHorizontal, Trash2 } from "lucide-react"
import { compactWorkspaceNavigation } from "./navigation-drawer"
import {
  Button, DropdownMenu, DropdownMenuCheckboxItem, DropdownMenuContent, DropdownMenuItem,
  DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuSeparator, DropdownMenuSub,
  DropdownMenuSubContent, DropdownMenuSubTrigger, DropdownMenuTrigger,
} from "@/components/ui"
import { useI18n } from "./i18n"
import type { Preferences } from "./session-order"
import type { SessionListView } from "./sidebar"

const CompactMenu = React.createContext<{ section: string; toggle: (label: string) => void } | null>(null)

function Section({ label, value, children }: { label: string; value?: string; children: React.ReactNode }) {
  const compact = React.useContext(CompactMenu)
  if (compact) {
    const expanded = compact.section === label
    return <>
      <DropdownMenuItem aria-expanded={expanded} onSelect={event => {
        event.preventDefault()
        compact.toggle(expanded ? "" : label)
      }}>{label}<span className="sidebar-view-value">{value}</span><ChevronDown aria-hidden="true" /></DropdownMenuItem>
      {expanded && <div className="sidebar-view-options">{children}</div>}
    </>
  }
  return <DropdownMenuSub>
    <DropdownMenuSubTrigger>{label}{value && <span className="sidebar-view-value">{value}</span>}</DropdownMenuSubTrigger>
    <DropdownMenuSubContent className="sidebar-view-menu" collisionPadding={8}>{children}</DropdownMenuSubContent>
  </DropdownMenuSub>
}

export function SidebarView({ prefs, change, view, onViewChange, busy, createFolder }: {
  prefs: Preferences; change: (patch: Partial<Preferences>) => void; view: SessionListView
  onViewChange: (view: SessionListView) => void; busy: boolean; createFolder: () => void
}) {
  const { t } = useI18n()
  const [compact, setCompact] = React.useState(false)
  const [section, toggle] = React.useState("")
  const sorts = { recent: t('nav.recent'), title: t('nav.byTitle'), manual: t('nav.manual') }
  const groups = { none: t('nav.noGrouping'), folders: t('nav.folders'), date: t('nav.date'), unread: t('nav.unread') }
  const label = `${t('nav.listView')}: ${sorts[prefs.sort]}, ${groups[prefs.mode]}`
  const actions = <>
    <DropdownMenuItem disabled={busy} onSelect={createFolder}><FolderPlus />{t('nav.newFolder')}</DropdownMenuItem>
    <DropdownMenuItem onSelect={() => onViewChange(view === 'archived' ? 'active' : 'archived')}>
      {view === 'archived' ? <Inbox /> : <Archive />}{t(view === 'archived' ? 'nav.sessions' : 'nav.archived')}
    </DropdownMenuItem>
    <DropdownMenuItem onSelect={() => onViewChange(view === 'deleted' ? 'active' : 'deleted')}>
      {view === 'deleted' ? <Inbox /> : <Trash2 />}{t(view === 'deleted' ? 'nav.sessions' : 'nav.deleted')}
    </DropdownMenuItem>
  </>
  return <DropdownMenu onOpenChange={open => {
    if (open) setCompact(matchMedia(compactWorkspaceNavigation).matches)
    toggle("")
  }}>
    <DropdownMenuTrigger asChild>
      <Button type="button" variant="ghost" size="icon-xs" className="sidebar-view-trigger"
        aria-label={view === 'active' ? label : t('nav.actions')} title={view === 'active' ? label : t('nav.actions')}
        data-filtered={view === 'active' && prefs.unreadOnly || undefined}>
        <SlidersHorizontal size={16} aria-hidden="true" />
      </Button>
    </DropdownMenuTrigger>
    <DropdownMenuContent align="end" collisionPadding={8} className="sidebar-view-menu">
      {view !== 'active' ? actions : <CompactMenu.Provider value={compact ? { section, toggle } : null}>
        <Section label={t('nav.sortList')} value={sorts[prefs.sort]}>
          <DropdownMenuRadioGroup value={prefs.sort}>
            {(Object.keys(sorts) as Preferences['sort'][]).map(sort => <DropdownMenuRadioItem key={sort} value={sort}
              onSelect={() => change(sort === 'manual' ? { sort, mode: 'none' } : { sort })}>{sorts[sort]}</DropdownMenuRadioItem>)}
          </DropdownMenuRadioGroup>
        </Section>
        <Section label={t('nav.groupList')} value={groups[prefs.mode]}>
          <DropdownMenuRadioGroup value={prefs.mode}>
            {(Object.keys(groups) as Preferences['mode'][]).map(mode => <DropdownMenuRadioItem key={mode} value={mode}
              onSelect={() => change({ mode, sort: mode !== 'none' && prefs.sort === 'manual' ? 'recent' : prefs.sort })}>{groups[mode]}</DropdownMenuRadioItem>)}
          </DropdownMenuRadioGroup>
        </Section>
        <Section label={t('nav.showDetails')}>
          {([['time', t('nav.showTime')], ['folder', t('nav.folder')], ['counts', t('nav.sessionCount')], ['unreadOnly', t('nav.unreadOnly')]] as const).map(([key, text]) =>
            <DropdownMenuCheckboxItem key={key} checked={prefs[key]} onSelect={event => event.preventDefault()}
              onCheckedChange={value => change({ [key]: value === true })}>{text}</DropdownMenuCheckboxItem>)}
        </Section>
        <DropdownMenuSeparator />
        <Section label={t('nav.actions')}>{actions}</Section>
      </CompactMenu.Provider>}
    </DropdownMenuContent>
  </DropdownMenu>
}
