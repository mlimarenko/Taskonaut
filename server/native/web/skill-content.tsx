import React from "react"
import { FileText } from "lucide-react"
import { transcriptSkills, type SkillReference } from "./skill-mentions"
import { t, useI18n } from "./i18n"
import "./skill-composer.css"

export type ComposerSkill = SkillReference & { id: string; description: string; scope: string }
export const skillScopeName = (scope: string) => ({ personal: t('chat.scopePersonal'), organization: t('chat.scopeOrganization'), org: t('chat.scopeOrganization'), shared: t('chat.scopeShared'), bundled: t('chat.scopeBuiltIn'), Command: t('chat.scopeCommand') }[scope] || scope)
const displayWords: Record<string, string> = { litellm: "LiteLLM", api: "API", mcp: "MCP", pr: "PR", ui: "UI", e2e: "E2E", pdf: "PDF" }

export function skillDisplayName(name: string): string {
  return name.split(/[-_\s]+/).filter(Boolean).map(word => displayWords[word.toLowerCase()] || word[0].toUpperCase() + word.slice(1)).join(" ")
}

export function SkillIcon() {
  return <FileText data-skill-icon="document" aria-hidden="true" size={16} strokeWidth={1.7} />
}

export function SkillMention({ skill }: { skill: SkillReference }) {
  const { t } = useI18n()
  return <span className="skill-mention" title={`/${skill.reference} · ${skillScopeName(skill.reference.split(":")[0])}`}
    aria-label={t('chat.skillMention', { name: skill.name })}><SkillIcon /><span>{skillDisplayName(skill.name)}</span></span>
}

export function SkillMessage({ content }: { content: string }) {
  const parts: React.ReactNode[] = []
  let offset = 0
  for (const skill of transcriptSkills(content)) {
    parts.push(content.slice(offset, skill.start), <SkillMention key={skill.start} skill={skill} />)
    offset = skill.end
  }
  parts.push(content.slice(offset))
  return <>{parts}</>
}
