import { useEffect, useState } from "react"
import { BookText, GitBranch } from "lucide-react"
import { getReleaseUpdate, type ReleaseUpdate } from "./generated/api"
import { BUILD_VERSION_LABEL, formatVersionTag } from "./build-version"
import { useI18n } from "./i18n"

export const PUBLIC_REPOSITORY_URL = "https://github.com/mlimarenko/taskonaut"

type FooterRelease = Pick<ReleaseUpdate, "status" | "latest_version" | "release_url"> | null

export function Footer({ currentVersion = BUILD_VERSION_LABEL, release = null }: {
  currentVersion?: string
  release?: FooterRelease
}) {
  const { t } = useI18n()
  const latest = release?.status === "update_available" ? release.latest_version?.trim() : ""
  const updateUrl = release?.release_url?.trim() || `${PUBLIC_REPOSITORY_URL}/releases`
  return <footer className="app-footer">
    <span className="app-footer-status" aria-live="polite">
      <span className="app-footer-version">{currentVersion}</span>
      {latest && <>
        <span className="app-footer-separator" aria-hidden="true">·</span>
        <a className="app-footer-update" href={updateUrl} target="_blank" rel="noreferrer noopener">
          {t("footer.updateAvailable", { version: formatVersionTag(latest) })}
        </a>
      </>}
    </span>
    <span className="app-footer-separator" aria-hidden="true">·</span>
    <a href={PUBLIC_REPOSITORY_URL} target="_blank" rel="noreferrer noopener">
      <GitBranch size={12} aria-hidden="true" />
      <span>{t("footer.github")}</span>
    </a>
    <span className="app-footer-separator" aria-hidden="true">·</span>
    <a href="/openapi.json" target="_blank" rel="noreferrer noopener">
      <BookText size={12} aria-hidden="true" />
      <span>{t("footer.api")}</span>
    </a>
  </footer>
}

export function AppFooter() {
  const [release, setRelease] = useState<ReleaseUpdate | null>(null)
  useEffect(() => {
    const controller = new AbortController()
    void getReleaseUpdate({ signal: controller.signal }).then(({ data }) => {
      if (!controller.signal.aborted && data) setRelease(data)
    }, () => undefined)
    return () => controller.abort()
  }, [])
  return <Footer release={release} />
}
