import assert from "node:assert/strict"
import test from "node:test"
import { withMountedDom } from "./dom-harness"
import type { AutomationEvent } from "./product-automation-data"

const auth = { mode: "hmac_sha256" as const, signature_header: "X-Signature" }
const filters = { branches: ["main"], target_branches: ["release/*"] }

test("typing a comma keeps the next target branch separate", async () => {
  await withMountedDom(390, async ({ container, render, act }) => {
    const React = await import("react")
    const { EventFields } = await import("./automation-trigger-fields")
    let saved: AutomationEvent = { provider: "gitlab", event: "merge_request" }
    function Trigger() {
      const [event, setEvent] = React.useState(saved)
      return <EventFields event={event} choices={[["merge_request", "MR"]]} disabled={false}
        onChange={next => { saved = next; setEvent(next) }} />
    }
    await render(<Trigger />)
    const input = container.querySelector<HTMLInputElement>('input[id$="-filter-target_branches"]')!
    for (const char of "main, release/*") {
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, input.value + char)
        input.dispatchEvent(new Event("input", { bubbles: true }))
      })
    }
    assert.deepEqual(saved.filters?.target_branches, ["main", "release/*"])
  })
})

function button(container: HTMLElement, text: string): HTMLButtonElement | undefined {
  return [...container.querySelectorAll("button")].find(item => (item.textContent ?? "").trim() === text)
}

function setTextarea(textarea: HTMLTextAreaElement, value: string) {
  Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(textarea, value)
  textarea.dispatchEvent(new Event("input", { bubbles: true }))
}

test("connector editor validates JSON through the SDK, keeps auth and filters and never applies unsaved text", async () => {
  await withMountedDom(1024, async ({ window, document, container, render, act, settle }) => {
    const React = await import("react")
    const { EventFields } = await import("./automation-trigger-fields")
    const { setLocale, t } = await import("./i18n")
    const { formatWebhookConnector, starterWebhookConnector, webhookConnectorOutput } = await import("./product-automation-data")
    const { client } = await import("./generated/api/client.gen")
    setLocale("en")
    const previousFetch = globalThis.fetch
    const previousBase = client.getConfig().baseUrl
    const requests: Request[] = []
    let reject = true
    client.setConfig({ baseUrl: "http://preview.test" })
    globalThis.fetch = async (input, init) => {
      const request = new Request(input, init)
      requests.push(request)
      if (reject) {
        return new Response(JSON.stringify({ detail: [{
          type: "value_error", loc: ["body", "events", 0, "where"], msg: "Each event needs one condition.",
        }] }), { status: 422, headers: { "Content-Type": "application/json" } })
      }
      const body = await request.clone().json()
      return new Response(JSON.stringify(webhookConnectorOutput(body)), {
        headers: { "Content-Type": "application/json" },
      })
    }
    const copied: string[] = []
    Object.defineProperty(window.navigator, "clipboard", {
      configurable: true, value: { writeText: async (text: string) => { copied.push(text) } },
    })
    type Event = Parameters<typeof EventFields>[0]["event"]
    const changes: Event[] = []
    function Harness() {
      const [event, setEvent] = React.useState<Event>({
        provider: "webhook", event: "build.ready", payload_pattern: "", webhook_auth: auth, filters,
      })
      return <EventFields event={event} choices={[]} disabled={false}
        onChange={next => { changes.push(next); setEvent(next) }} />
    }
    try {
      await render(<Harness />)
      const configure = button(container, t("automation.webhookConnectorOpen"))
      assert.ok(configure)
      await act(async () => configure.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })))
      await settle()

      const textarea = container.querySelector("textarea")
      assert.ok(textarea)
      assert.equal(textarea.value, formatWebhookConnector(starterWebhookConnector()))
      assert.equal(document.activeElement, textarea)
      assert.equal(container.querySelector("label[for='" + textarea.id + "']")?.textContent, t("automation.webhookConnectorJsonLabel"))
      const describedBy = (textarea.getAttribute("aria-describedby") ?? "").split(" ").filter(Boolean)
      assert.ok(describedBy.some(id => document.getElementById(id)?.textContent?.includes("without authentication")))

      const edited = {
        ...starterWebhookConnector(),
        name: "Edited alerts",
      }
      await act(async () => setTextarea(textarea, JSON.stringify(edited)))
      await settle()
      assert.equal(changes.length, 0)
      await act(async () => button(container, t("automation.webhookConnectorCopy"))!.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })))
      await settle()
      assert.deepEqual(copied, [textarea.value])

      await act(async () => button(container, t("automation.webhookConnectorApply"))!.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })))
      await settle()
      assert.equal(requests.length, 1)
      assert.equal(new URL(requests[0].url).pathname, "/api/product/automations/validate-connector")
      assert.deepEqual(await requests[0].clone().json(), edited)
      assert.equal(changes.length, 0)
      assert.equal(container.querySelector("textarea")?.value, JSON.stringify(edited))
      assert.match(container.querySelector('[role="alert"]')?.textContent ?? "", /Each event needs one condition/)
      assert.ok(button(container, t("automation.webhookConnectorApply")))

      reject = false
      await act(async () => button(container, t("automation.webhookConnectorApply"))!.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })))
      await settle()
      assert.equal(requests.length, 2)
      assert.equal(changes.length, 1)
      const applied = changes[0]
      assert.equal(applied.provider, "webhook")
      assert.equal(applied.event, "alert.firing")
      assert.equal(applied.webhook_connector?.name, "Edited alerts")
      assert.equal(Object.hasOwn(applied, "webhook_mapping"), false)
      assert.equal(Object.hasOwn(applied, "webhook_envelope"), false)
      assert.equal(applied.payload_pattern, "")
      assert.deepEqual(applied.webhook_auth, auth)
      assert.deepEqual(applied.filters, filters)

      assert.equal(container.querySelector("textarea"), null)
      assert.match(container.textContent ?? "", /Edited alerts/)
      assert.match(container.textContent ?? "", /Critical alert/)
      assert.equal(container.textContent?.includes(t("automation.webhookMapInputs")), false)
      assert.equal(container.textContent?.includes(t("automation.fieldPayloadRegex")), false)
      assert.equal(container.textContent?.includes(t("automation.webhookEnvelopeTitle")), false)
      assert.match(container.textContent ?? "", new RegExp(t("automation.universalFilters")))
      assert.match(container.textContent ?? "", new RegExp(t("automation.webhookAuthTitle")))

      await act(async () => button(container, t("automation.webhookConnectorCopy"))!.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })))
      await settle()
      assert.match(copied.at(-1) ?? "", /"name": "Edited alerts"/)

      await act(async () => button(container, t("automation.webhookConnectorRemove"))!.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })))
      await settle()
      assert.equal(changes.length, 2)
      assert.equal(Object.hasOwn(changes[1], "webhook_connector"), false)
      assert.equal(Object.hasOwn(changes[1], "webhook_mapping"), false)
      assert.deepEqual(changes[1].webhook_auth, auth)
      assert.deepEqual(changes[1].filters, filters)
      assert.ok(button(container, t("automation.webhookConnectorOpen")))
    } finally {
      globalThis.fetch = previousFetch
      client.setConfig({ baseUrl: previousBase })
    }
  })
})

test("graph webhook entries apply a connector from the starter mapping and restore it on removal", async () => {
  await withMountedDom(1024, async ({ container, render, act, settle }) => {
    const React = await import("react")
    const { EventFields } = await import("./automation-trigger-fields")
    const { setLocale, t } = await import("./i18n")
    const { initialWebhookMapping, webhookConnectorOutput } = await import("./product-automation-data")
    const { client } = await import("./generated/api/client.gen")
    setLocale("en")
    const previousFetch = globalThis.fetch
    const previousBase = client.getConfig().baseUrl
    client.setConfig({ baseUrl: "http://preview.test" })
    globalThis.fetch = async (input, init) => {
      const request = new Request(input, init)
      const body = await request.json()
      return new Response(JSON.stringify(webhookConnectorOutput(body)), {
        headers: { "Content-Type": "application/json" },
      })
    }
    type Event = Parameters<typeof EventFields>[0]["event"]
    const changes: Event[] = []
    function Harness() {
      const [event, setEvent] = React.useState<Event>({
        provider: "webhook", event: "build.ready", webhook_mapping: initialWebhookMapping(), webhook_auth: auth, filters,
      })
      return <EventFields event={event} choices={[]} disabled={false} requireWebhookMapping
        onChange={next => { changes.push(next); setEvent(next) }} />
    }
    try {
      await render(<Harness />)
      assert.match(container.textContent ?? "", new RegExp(t("automation.webhookEventPath")))
      assert.match(container.textContent ?? "", new RegExp(t("automation.webhookConnectorReplaceInitial")))
      const configure = button(container, t("automation.webhookConnectorOpen"))
      assert.ok(configure)
      await act(async () => configure.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })))
      await settle()
      await act(async () => button(container, t("automation.webhookConnectorApply"))!.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })))
      await settle()
      assert.equal(changes.length, 1)
      assert.equal(changes[0].webhook_connector?.name, "Grouped alerts")
      assert.equal(changes[0].event, "alert.firing")
      assert.equal(Object.hasOwn(changes[0], "webhook_mapping"), false)
      assert.deepEqual(changes[0].webhook_auth, auth)
      assert.deepEqual(changes[0].filters, filters)
      assert.equal(container.textContent?.includes(t("automation.webhookEventPath")), false)
      assert.equal(container.textContent?.includes(t("automation.webhookEnvelopeTitle")), false)

      await act(async () => button(container, t("automation.webhookConnectorRemove"))!.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })))
      await settle()
      assert.equal(changes.length, 2)
      assert.equal(Object.hasOwn(changes[1], "webhook_connector"), false)
      assert.deepEqual(changes[1].webhook_mapping, initialWebhookMapping())
      assert.deepEqual(changes[1].webhook_auth, auth)
      assert.deepEqual(changes[1].filters, filters)
      assert.match(container.textContent ?? "", new RegExp(t("automation.webhookEventPath")))
    } finally {
      globalThis.fetch = previousFetch
      client.setConfig({ baseUrl: previousBase })
    }
  })
})

test("edited graph mappings and plain payload regex stay protected from connector replacement", async () => {
  await withMountedDom(1024, async ({ container, render, act, settle }) => {
    const React = await import("react")
    const { EventFields } = await import("./automation-trigger-fields")
    const { setLocale, t } = await import("./i18n")
    const { initialWebhookMapping } = await import("./product-automation-data")
    const { client } = await import("./generated/api/client.gen")
    setLocale("en")
    const previousFetch = globalThis.fetch
    const previousBase = client.getConfig().baseUrl
    let requests = 0
    client.setConfig({ baseUrl: "http://preview.test" })
    globalThis.fetch = async () => {
      requests += 1
      return new Response("{}", { headers: { "Content-Type": "application/json" } })
    }
    type Event = Parameters<typeof EventFields>[0]["event"]
    const changes: Event[] = []
    function EditedHarness() {
      const [event] = React.useState<Event>({
        provider: "webhook", event: "build.ready", webhook_mapping: { ...initialWebhookMapping(), success_status: 200 },
        webhook_auth: auth, filters,
      })
      return <EventFields event={event} choices={[]} disabled={false} requireWebhookMapping onChange={next => changes.push(next)} />
    }
    try {
      await render(<EditedHarness />)
      assert.equal(button(container, t("automation.webhookConnectorOpen")), undefined)
      assert.match(container.textContent ?? "", new RegExp(t("automation.webhookConnectorEditedMapping")))
      assert.deepEqual(changes, [])

      function ConflictHarness() {
        const [event, setEvent] = React.useState<Event>({
          provider: "webhook", event: "build.ready", payload_pattern: "high", webhook_auth: auth, filters,
        })
        return <EventFields event={event} choices={[]} disabled={false}
          onChange={next => { changes.push(next); setEvent(next) }} />
      }
      await render(<ConflictHarness />)
      assert.match(container.textContent ?? "", new RegExp(t("automation.webhookConnectorConflicts")))
      const configure = button(container, t("automation.webhookConnectorOpen"))
      assert.ok(configure)
      await act(async () => configure.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })))
      await settle()
      await act(async () => button(container, t("automation.webhookConnectorApply"))!.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })))
      await settle()
      assert.equal(requests, 0)
      assert.deepEqual(changes, [])
      assert.match(container.querySelector('[role="alert"]')?.textContent ?? "", new RegExp(t("automation.webhookConnectorConflicts")))
    } finally {
      globalThis.fetch = previousFetch
      client.setConfig({ baseUrl: previousBase })
    }
  })
})

test("toggling payload mapping hides the editor without applying unsaved JSON or losing receiver fields", async () => {
  await withMountedDom(1024, async ({ container, render, act, settle }) => {
    const React = await import("react")
    const { EventFields } = await import("./automation-trigger-fields")
    const { setLocale, t } = await import("./i18n")
    const { formatWebhookConnector, starterWebhookConnector } = await import("./product-automation-data")
    setLocale("en")
    type Event = Parameters<typeof EventFields>[0]["event"]
    const changes: Event[] = []
    function Harness() {
      const [event, setEvent] = React.useState<Event>({
        provider: "webhook", event: "build.ready", webhook_auth: auth, filters,
      })
      return <EventFields event={event} choices={[]} disabled={false}
        onChange={next => { changes.push(next); setEvent(next) }} />
    }
    await render(<Harness />)
    await act(async () => button(container, t("automation.webhookConnectorOpen"))!.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })))
    await settle()
    const textarea = container.querySelector("textarea")
    assert.ok(textarea)
    const draft = formatWebhookConnector({ ...starterWebhookConnector(), name: "Unsaved draft" })
    await act(async () => setTextarea(textarea, draft))
    await settle()
    const mapToggle = [...container.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')]
      .find(input => input.closest("label")?.textContent?.includes(t("automation.webhookMapInputs")))
    assert.ok(mapToggle)
    await act(async () => mapToggle.click())
    await settle()
    assert.equal(changes.length, 1)
    assert.equal(changes[0].webhook_mapping?.event_path?.[0], "event")
    assert.deepEqual(changes[0].webhook_auth, auth)
    assert.deepEqual(changes[0].filters, filters)
    assert.equal(container.querySelector("textarea"), null)
    await act(async () => mapToggle.click())
    await settle()
    assert.equal(changes.length, 2)
    assert.equal(changes[1].webhook_mapping, null)
    const restored = container.querySelector("textarea")
    assert.ok(restored)
    assert.equal(restored.value, draft)
    assert.equal(changes.some(change => change.webhook_connector), false)
    await act(async () => button(container, t("settings.cancel"))!.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })))
    await settle()
    assert.equal(container.querySelector("textarea"), null)
    assert.equal(changes.some(change => change.webhook_connector), false)
  })
})

test("a saved connector selects its declared event by label and keeps conflicting controls out of the form", async () => {
  await withMountedDom(320, async ({ document, container, render, settle, act }) => {
    const React = await import("react")
    const { EventFields } = await import("./automation-trigger-fields")
    const { setLocale, t } = await import("./i18n")
    setLocale("en")
    const connector = {
      name: "Saved alerts",
      envelope: { title: ["commonAnnotations", "summary"] },
      events: [
        { id: "grouped_alert", label: "Grouped alert", where: [{ path: ["status"], one_of: ["firing", "resolved"] }] },
        { id: "resolved_alert", label: "Resolved alert", where: [{ path: ["status"], one_of: ["resolved"] }] },
      ],
    }
    function SavedHarness() {
      const [event, setEvent] = React.useState<any>({
        provider: "webhook", event: "grouped_alert", webhook_connector: connector, webhook_auth: auth, filters,
      })
      return <EventFields event={event} choices={[]} disabled={false} onChange={setEvent} />
    }
    await render(<SavedHarness />)
    const combobox = container.querySelector<HTMLButtonElement>('[role="combobox"]')
    assert.ok(combobox)
    assert.match(combobox.textContent ?? "", /Grouped alert/)
    assert.equal(container.textContent?.includes(t("automation.webhookMapInputs")), false)
    assert.equal(container.textContent?.includes(t("automation.fieldPayloadRegex")), false)
    assert.equal(container.textContent?.includes(t("automation.webhookEnvelopeTitle")), false)
    assert.match(container.textContent ?? "", new RegExp(t("automation.webhookAuthTitle")))
    assert.match(container.textContent ?? "", new RegExp(t("automation.universalFilters")))
    assert.match(container.textContent ?? "", /Saved alerts/)

    await act(async () => {
      combobox.dispatchEvent(new MouseEvent("pointerdown", { bubbles: true, cancelable: true, button: 0 }))
      combobox.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", code: "ArrowDown", bubbles: true, cancelable: true }))
      combobox.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", bubbles: true, cancelable: true }))
    })
    await settle()
    const option = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find(item => item.textContent?.includes("Resolved alert"))
    assert.ok(option, "declared connector events open as labelled options")
    await act(async () => {
      option.dispatchEvent(new MouseEvent("pointermove", { bubbles: true, cancelable: true, button: 0 }))
      option.dispatchEvent(new MouseEvent("pointerup", { bubbles: true, cancelable: true, button: 0 }))
      option.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }))
    })
    await settle()
    assert.match(combobox.textContent ?? "", /Resolved alert/)
  })
})
