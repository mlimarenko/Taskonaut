import assert from "node:assert/strict"
import test from "node:test"
import { InterfaceError } from "./i18n.ts"
import {
  accountSettingsBody, apiConnectionBody, credentialReplacementSettings, isScopedProvider, kubernetesConnectionBody, kubernetesKinds,
  planfixConnectionBody, planfixProjectNumbers, planfixSettingsBody, productConnectionInitialState, sshConnectionBody,
  isReadOnlyAccountProvider, validateReadOnlyAccountTarget, type KubernetesEnrollment,
} from "./connection-enrollment.ts"

const key = "-----BEGIN FIXTURE KEY-----\nb3BlbnNzaC1rZXk=\n-----END FIXTURE KEY-----\n"
const hostKey = "build-01.example.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBx0exampleKeyMaterialForTests"

test("read-only account targets require a replacement secret on address changes", () => {
  assert.equal(isReadOnlyAccountProvider("confluence"), true)
  assert.equal(isReadOnlyAccountProvider("sonarqube"), false)
  validateReadOnlyAccountTarget("https://example.test/wiki", undefined, "synthetic")
  validateReadOnlyAccountTarget("https://example.test/wiki", "https://example.test/wiki", "")
  validateReadOnlyAccountTarget("https://example.test/other", "https://example.test/wiki", "synthetic")
  for (const target of ["http://example.test", "https://user:pass@example.test", "https://example.test/api/v1", "https://example.test/api_jsonrpc.php", "https://example.test/?q=1", "https://example.test/a/../b"]) {
    assert.throws(() => validateReadOnlyAccountTarget(target, undefined, "synthetic"), InterfaceError)
  }
  assert.throws(() => validateReadOnlyAccountTarget("https://other.test", "https://example.test", ""), InterfaceError)
  assert.deepEqual(accountSettingsBody("https://example.test/wiki", "", undefined), { base_url: "https://example.test/wiki" })
})

test("GitLab and SonarQube settings use accepted account bodies", () => {
  assert.deepEqual(accountSettingsBody("https://git.example.test", "synthetic-new", undefined), {
    base_url: "https://git.example.test", token: "synthetic-new",
  })
  assert.deepEqual(accountSettingsBody("https://sonar.example.test", "synthetic-new", true), {
    base_url: "https://sonar.example.test", token: "synthetic-new", write: true,
  })
  assert.deepEqual(accountSettingsBody("https://sonar.example.test", "", false), {
    base_url: "https://sonar.example.test", write: false,
  })
})

test("three infrastructure providers are enrollable and other providers are not", () => {
  for (const provider of ["ssh", "kubernetes", "api"]) assert.equal(isScopedProvider(provider), true, provider)
  for (const provider of ["gitlab", "youtrack", "ironrag", "github"]) assert.equal(isScopedProvider(provider), false, provider)
})

test("Planfix enrolls read-only by default and scopes comment consent to one project", () => {
  assert.deepEqual(planfixProjectNumbers("7, 5\n7"), [7, 5])
  assert.deepEqual(planfixProjectNumbers(" 42 "), [42])
  assert.deepEqual(planfixConnectionBody("https://acme.planfix.com/rest", " token ", [7, 5]), {
    base_url: "https://acme.planfix.com/rest", token: "token", project_numbers: [7, 5],
  })
  assert.deepEqual(planfixConnectionBody("https://acme.planfix.com/rest", " token ", [7], true), {
    base_url: "https://acme.planfix.com/rest", token: "token", project_numbers: [7], write: true,
  })
  assert.deepEqual(planfixConnectionBody("https://acme.planfix.com/rest", "token", [7], false), {
    base_url: "https://acme.planfix.com/rest", token: "token", project_numbers: [7],
  })
  assert.throws(() => planfixConnectionBody("https://acme.planfix.com/rest", "token", [7, 5], true), InterfaceError)
  assert.deepEqual(planfixSettingsBody("https://acme.planfix.com/rest", [7]), {
    base_url: "https://acme.planfix.com/rest", project_numbers: [7],
  })
  assert.deepEqual(planfixSettingsBody("https://acme.planfix.com/rest", [7], " replacement "), {
    base_url: "https://acme.planfix.com/rest", project_numbers: [7], token: "replacement",
  })
  for (const invalid of ["", "0", "-1", "1.5", "1e3", "abc", "9007199254740992", "1".repeat(101)]) {
    assert.throws(() => planfixProjectNumbers(invalid), InterfaceError, invalid)
  }
  assert.throws(() => planfixConnectionBody("https://acme.planfix.com/rest", " ", [7]), InterfaceError)
  assert.throws(() => planfixConnectionBody("https://acme.planfix.com/rest", "token", []), InterfaceError)
})

test("an SSH enrollment carries one exact host and no writable scope", () => {
  const body = sshConnectionBody({
    host: " build-01.example.com ", port: "2222", username: "deploy", privateKey: key,
    knownHosts: hostKey, readUnits: "nginx.service, app.target\nnginx.service",
  })
  assert.deepEqual(Object.keys(body), ["hosts"])
  assert.equal(body.hosts.length, 1)
  assert.deepEqual(body.hosts[0], {
    host: "build-01.example.com",
    port: 2222,
    username: "deploy",
    private_key: key,
    known_hosts: hostKey,
    read_units: ["nginx.service", "app.target"],
  })
  assert.equal("write_paths" in body.hosts[0], false)
  assert.equal("write_units" in body.hosts[0], false)
})

test("an SSH enrollment keeps the default port and optional empty read units", () => {
  const body = sshConnectionBody({
    host: "10.0.0.5", port: "", username: "reader", privateKey: key, knownHosts: hostKey, readUnits: "",
  })
  assert.equal(body.hosts[0].port, 22)
  assert.deepEqual(body.hosts[0].read_units, [])
})

test("an SSH enrollment rejects a missing key, a non-PEM file and a bad port", () => {
  const base = { host: "build-01.example.com", port: "22", username: "deploy", knownHosts: hostKey, readUnits: "" }
  assert.throws(() => sshConnectionBody({ ...base, privateKey: "" }), InterfaceError)
  assert.throws(() => sshConnectionBody({ ...base, privateKey: "not a key" }), InterfaceError)
  assert.throws(() => sshConnectionBody({ ...base, privateKey: key, port: "70000" }), InterfaceError)
  assert.throws(() => sshConnectionBody({ ...base, privateKey: `${key}${"x".repeat(33_000)}` }), InterfaceError)
})

test("a Kubernetes enrollment names all selected namespaces and only the selected kinds", () => {
  const body = kubernetesConnectionBody({
    apiServer: "https://cluster.example.com:6443", token: " TOKEN ", caPem: "",
    namespaces: "payments, staging\nproduction", kinds: ["pod", "service"],
  })
  assert.equal(body.api_server, "https://cluster.example.com:6443")
  assert.equal(body.token, "TOKEN")
  assert.deepEqual(body.namespaces, ["payments", "staging", "production"])
  assert.deepEqual(body.kinds, ["pod", "service"])
  assert.equal("namespace" in body, false)
})

test("a Kubernetes enrollment never widens to every kind or every namespace", () => {
  const body = kubernetesConnectionBody({
    apiServer: "https://cluster.example.com", token: "token", caPem: "", namespaces: "payments", kinds: ["pod"],
  })
  assert.notDeepEqual(body.kinds, [...kubernetesKinds])
  assert.throws(() => kubernetesConnectionBody({
    apiServer: "https://cluster.example.com", token: "token", caPem: "", namespaces: "payments", kinds: [],
  }), InterfaceError)
  assert.throws(() => kubernetesConnectionBody({
    apiServer: "https://cluster.example.com", token: "token", caPem: "", namespaces: " ", kinds: ["pod"],
  }), InterfaceError)
})

test("a Kubernetes enrollment requires one HTTPS API server without a path", () => {
  const base: KubernetesEnrollment = { apiServer: "https://cluster.example.com", token: "token", caPem: "", namespaces: "payments", kinds: ["pod"] }
  assert.throws(() => kubernetesConnectionBody({ ...base, apiServer: "http://cluster.example.com" }), InterfaceError)
  assert.throws(() => kubernetesConnectionBody({ ...base, apiServer: "https://cluster.example.com/api" }), InterfaceError)
  assert.throws(() => kubernetesConnectionBody({ ...base, apiServer: "https://user:pass@cluster.example.com" }), InterfaceError)
  assert.throws(() => kubernetesConnectionBody({ ...base, token: " " }), InterfaceError)
  assert.throws(() => kubernetesConnectionBody({ ...base, caPem: "not a certificate" }), InterfaceError)
})

test("Kubernetes namespaces validate every entry and the 64 distinct-name limit", () => {
  const base: KubernetesEnrollment = { apiServer: "https://cluster.example.com", token: "token", caPem: "", namespaces: "", kinds: ["pod"] }
  const names = Array.from({ length: 64 }, (_, index) => `ns-${index}`)
  assert.deepEqual(kubernetesConnectionBody({ ...base, namespaces: names.join("\n") }).namespaces, names)
  for (const namespaces of [names.concat("extra").join(","), "valid,Invalid", "valid,-invalid", "a".repeat(64), "qa,qa", "qa\nqa"]) {
    assert.throws(() => kubernetesConnectionBody({ ...base, namespaces }), InterfaceError)
  }
})

test("an API enrollment carries one absolute path prefix under one HTTPS origin", () => {
  const body = apiConnectionBody({ baseUrl: "https://api.example.com/", token: " secret ", pathPrefix: "/v1/orders" })
  assert.deepEqual(body, { base_url: "https://api.example.com", token: "secret", paths: ["/v1/orders"] })
})

test("an API enrollment refuses the site root and a relative prefix", () => {
  const base = { baseUrl: "https://api.example.com", token: "secret" }
  assert.throws(() => apiConnectionBody({ ...base, pathPrefix: "/" }), InterfaceError)
  assert.throws(() => apiConnectionBody({ ...base, pathPrefix: "v1" }), InterfaceError)
  assert.throws(() => apiConnectionBody({ ...base, pathPrefix: "/v1?all=true" }), InterfaceError)
  assert.throws(() => apiConnectionBody({ ...base, pathPrefix: "/v1//orders" }), InterfaceError)
  assert.throws(() => apiConnectionBody({ ...base, pathPrefix: "/" + "é".repeat(512) }), InterfaceError)
  assert.throws(() => apiConnectionBody({ ...base, baseUrl: "https://api.example.com/v1", pathPrefix: "/v1" }), InterfaceError)
})


test("credential replacement pre-populates non-secret settings without carrying secrets or auto-enabling write scope", () => {
  const saved = {
    base_url: "https://youtrack.example.test",
    project_ids: ["TSK", "DEV"],
    account_scope: null,
    write: true,
  }
  const carried = credentialReplacementSettings(true, saved)
  assert.equal(carried, saved)
  assert.equal(credentialReplacementSettings(false, saved), undefined)

  const replacing = productConnectionInitialState(carried, false)
  assert.equal(replacing.baseUrl, "https://youtrack.example.test")
  assert.equal(replacing.projectIds, "TSK\nDEV")
  assert.equal(replacing.projectScope, "projects")
  assert.equal(replacing.token, "")
  assert.equal(replacing.writeConsent, false)
  assert.equal(replacing.accountConsent, false)

  const editing = productConnectionInitialState(carried, true)
  assert.equal(editing.writeConsent, true)
  assert.equal(editing.accountConsent, true)

  const brandNew = productConnectionInitialState(undefined, false)
  assert.equal(brandNew.baseUrl, "")
  assert.equal(brandNew.projectIds, "")
  assert.equal(brandNew.token, "")
  assert.equal(brandNew.writeConsent, false)
})
