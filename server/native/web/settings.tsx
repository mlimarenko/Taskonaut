import React, { Suspense, useEffect, useLayoutEffect, useRef } from "react"
import { ArrowRight, ChevronRight, Shield } from "lucide-react"
import { Button } from "@/components/ui"
import { deferredView } from "./deferred-view"
import { useDocumentTitle } from "./brand"
import { useI18n } from "./i18n"
import { connectionViews, settingsNavigation, settingsPageTarget, settingsSectionVisible } from "./settings-navigation"
import { AppearancePage } from "./brand-picker"
import { settingsListAuthScope, useTableLabels, type SettingsPageProps } from "./settings-primitives"
import { SkillsPage, ProductSkillsPage } from "./settings-skills"
import { SecretsPage, ProductSecretsPage } from "./settings-secrets"
import { ConnectionsPage, ProductConnectionsPage } from "./settings-connections"
import { GeneralPage, InputChannels } from "./settings-general"
import { AuthenticationPage, AutomationsPage, LensStatus, OverviewPage, SettingsLink, UsersPage } from "./settings-admin"
import "./settings.css"

export { ProductSecretRows, productCredentialBody } from "./settings-secrets"
export { productSkillFileUrl, ProductSkillRows } from "./settings-skills"
export { connectionSettingsRows, productRedirect, ProductConnectionRows } from "./settings-connections"

const AnalyticsPage = deferredView(() => import("./analytics"), module => module.AnalyticsPage)
const ProductAutomationsPage = deferredView(() => import("./product-automations"), module => module.ProductAutomationsPage)
const AgentGraphsPage = deferredView(() => import("./agent-graphs"), module => module.AgentGraphsPage)
const DeliveryCheckStatusPage = deferredView(() => import("./delivery-check-status"), module => module.DeliveryCheckStatusPage)

export function SettingsPage({ user, page, accessRevision, productMode = "standalone", onNavigate, onStartChat, onPreferences }: SettingsPageProps) {
  const tableLabels = useTableLabels()
  const { t } = useI18n()
  const target = settingsPageTarget(page)
  const destination = target.section
  const current = target.id
  const credentialAccess = current === "secrets" && productMode === "existing" ? accessRevision : undefined
  const views = current === "connections" ? connectionViews(productMode) : []
  const view = views.find(item => item.path === target.path.join("/"))
  const heading = useRef<HTMLHeadingElement>(null)
  const content = useRef<HTMLDivElement>(null)
  const overviewOrigin = useRef<{ userId: string; section: string } | null>(null)
  const graphId = current === "agent-graphs" ? target.path[0] : undefined
  const graphRevision = current === "agent-graphs" && target.path[1] === "revisions" ? target.path[2] : undefined
  const graphEditor = Boolean(graphId)
  const title = graphEditor ? t("settings.processEditor") : current === "overview" ? t("settings.title") : current === "connections" && target.path.length
    ? t(view?.labelKey ?? "settings.pageNotFound") : destination ? t(destination.labelKey) : t("settings.pageNotFound")
  const destinationVisible = !destination || settingsSectionVisible(destination, user.role, productMode, user.individual)
  const reportPage = destinationVisible && (current === "performance" || current === "usage")
  const usageNeedsIndividual = current === "usage" && productMode === "existing" && !destinationVisible
  useLayoutEffect(() => {
    const origin = overviewOrigin.current
    if (origin?.section !== current || origin.userId !== user.id) overviewOrigin.current = null
    const card = current === "overview" && origin?.userId === user.id
      ? document.getElementById(`settings-link-${origin.section}`)?.closest("a") : null
    if (card) {
      card.focus({ preventScroll: true })
      card.scrollIntoView({ block: "nearest" })
      return
    }
    heading.current?.focus(); content.current?.scrollTo({ top: 0 })
  }, [current, graphId, graphRevision, view?.path, credentialAccess, user.id])
  useDocumentTitle(title)
  const navigate = onNavigate
  const parent = graphEditor
    ? { page: "agent-graphs", label: t("shell.processes") }
    : { page: "overview", label: t("settings.title") }
  return <div className="native-settings">
    <a className="ns-skip" href="#native-settings-content" onClick={event => { event.preventDefault(); heading.current?.focus() }}>{t("settings.skipToContent")}</a>
    <div className="ns-breadcrumb">
      <nav className="ns-breadcrumb-path" aria-label={t("settings.breadcrumb")}>
        {current === "overview" || (current === "agent-graphs" && !graphEditor)
          ? <span aria-current="page">{title}</span>
          : <><SettingsLink page={parent.page} navigate={navigate}>{parent.label}</SettingsLink><ChevronRight size={14} aria-hidden="true" /><span title={title} aria-current="page">{title}</span></>}
      </nav>
    </div>
      <div className="ns-content" id="native-settings-content" ref={content} data-layout={graphEditor ? "workbench" : destination?.layout ?? "list"}>{!reportPage && !graphEditor
        && <header className="ns-page-heading"><h1 ref={heading} tabIndex={-1}>{title}</h1>{destination && current !== "general" && (current !== "connections" || !target.path.length) && <p>{t(destination.descriptionKey)}</p>}</header>}
        {current === "connections" && <nav className="ns-connection-views" aria-label={t("settings.connections")}>{views.map(item =>
          <Button key={item.path} asChild variant={view === item ? "secondary" : "ghost"} size="sm">
            <SettingsLink page={item.path ? `connections/${item.path}` : "connections"} navigate={navigate} aria-current={view === item ? "page" : undefined}>{t(item.labelKey)}</SettingsLink>
          </Button>)}</nav>}
        <div key={`${user.id}:${productMode}:${page}`}>
          <Suspense fallback={<p className="ns-muted" role="status">{t("nav.loading")}</p>}>
          {!destinationVisible ? <div className="ns-empty" role="alert">
              <Shield size={24} />
              <h2>{t(usageNeedsIndividual ? "settings.individualRequired" : "settings.adminRequired")}</h2>
              <p>{t(usageNeedsIndividual ? "settings.individualExplanation" : "settings.adminExplanation")}</p>
              <Button variant="outline" onClick={() => navigate("overview")}>{t("settings.backOverview")}</Button>
            </div>
            : current === "overview" ? <OverviewPage user={user} productMode={productMode} navigate={section => {
              overviewOrigin.current = { userId: user.id, section }
              navigate(section)
            }} />
              : current === "general" ? <GeneralPage user={user} productMode={productMode} onPreferences={onPreferences} onOpenAppearance={() => navigate("appearance")} />
              : current === "appearance" ? <AppearancePage canEdit={user.role === "admin"} />
              : current === "authentication" ? <AuthenticationPage key={user.id} userId={user.id} />
              : current === "agent-graphs" ? <AgentGraphsPage graphId={graphId} revision={graphRevision} navigate={navigate} headingRef={graphEditor ? heading : undefined} productMode={productMode} userId={user.id} role={user.role} />
              : current === "skills" ? productMode === "existing" ? <ProductSkillsPage authScope={settingsListAuthScope(user)} /> : <SkillsPage user={user} />
                : current === "automations" ? productMode === "existing" ? <ProductAutomationsPage userId={user.id} /> : <AutomationsPage user={user} />
                    : current === "data-sources" ? <ProductConnectionsPage user={user} dataSources />
                    : view?.path === "" ? productMode === "existing" ? <ProductConnectionsPage user={user} /> : <ConnectionsPage user={user} />
                   : view?.path === "channels" ? <InputChannels onStartChat={() => onStartChat(false)} />
                      : current === "secrets" ? productMode === "existing" ? <ProductSecretsPage key={credentialAccess} user={user} /> : <SecretsPage user={user} />
                        : current === "users" ? <UsersPage user={user} />
                          : current === "delivery-check-status" && user.role === "admin" ? <DeliveryCheckStatusPage labels={tableLabels} />
                          : current === "performance" || current === "usage" ? <AnalyticsPage key={user.role} kind={current} productMode={productMode} role={user.role} headingRef={heading} />
                             : <div className="ns-empty"><p>{t("settings.pageMissing")}</p><Button variant="outline" onClick={() => navigate("overview")}>{t("settings.backOverview")}<ArrowRight /></Button></div>}
          </Suspense>
        </div>
      </div>
  </div>
}
