const SEMVER_LIKE_VERSION = /^\d+(?:\.\d+){1,3}(?:[-+][0-9A-Za-z.-]+)?$/
const GIT_SHA = /^[0-9a-f]{7,40}$/i

const normalizeBuildVersion = (value: string) => value.trim().replace(/^v(?=\d)/, "")

const formatBuildVersion = (value: string) => {
  const normalized = normalizeBuildVersion(value)
  if (!normalized) return "dev"
  if (GIT_SHA.test(normalized)) return normalized
  if (SEMVER_LIKE_VERSION.test(normalized)) return `v${normalized}`
  return normalized
}

export const BUILD_VERSION_LABEL = formatBuildVersion(
  typeof __APP_VERSION__ === "string" ? __APP_VERSION__ : "",
)

export const formatVersionTag = (value: string) => `v${normalizeBuildVersion(value)}`
