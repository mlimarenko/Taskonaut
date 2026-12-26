import assert from "node:assert/strict"
import test from "node:test"
import { withMountedDom } from "./dom-harness"
import type { AutomationPreview } from "./product-automation-data"

test("event tools use receiver capability and show matched authored trigger names", async () => {
  await withMountedDom(1024, async ({ container, render, act, settle }) => {
    const React = await import("react")
    const { EventTools } = await import("./product-automations")
    const { starterWebhookConnector } = await import("./product-automation-data")
    const { client } = await import("./generated/api/client.gen")
    const { setLocale } = await import("./i18n")
    setLocale("en")
    const connector = starterWebhookConnector()
    const preview = {
      id: "one", capabilities: { webhook: true, test_event: true },
      definition: { triggers: [
        { id: "poll", event: { provider: "poll", event: "poll" } },
        { id: "east", event: { provider: "webhook", event: connector.events[0].id, webhook_connector: connector, filters: { states: ["east"] } } },
        { id: "west", event: { provider: "webhook", event: connector.events[0].id, webhook_connector: connector, filters: { states: ["west"] } } },
      ] },
    } as unknown as AutomationPreview
    const previousFetch = globalThis.fetch, previousBase = client.getConfig().baseUrl
    client.setConfig({ baseUrl: "http://preview.test" })
    globalThis.fetch = async (input, init) => {
      const request = new Request(input, init)
      const data = request.method === "POST"
        ? { started: false, matches: true, context: { matched_trigger_ids: ["east"] } }
        : { providers: [
          { provider: "poll", url: "", ready: false, secret_required: true, examples: [] },
          { provider: "webhook", url: "https://example.test/receiver", ready: false, secret_required: true,
            examples: [{ trigger_id: "east", event_header: "custom", payload: { private: "sample-value" } }] },
        ], deliveries: [], ready: false }
      return new Response(JSON.stringify(data), { headers: { "Content-Type": "application/json" } })
    }
    try {
      await render(<EventTools preview={preview} busy={false} version={0} onSetup={async () => {}} />)
      await settle()
      assert.match(container.textContent!, /Grouped alerts/)
      assert.doesNotMatch(container.textContent!, /poll · Setup required/)
      assert.equal(container.querySelector<HTMLInputElement>('input[type="password"]')?.required, true)
      assert.ok([...container.querySelectorAll("label")].some(label => label.textContent === "Event header"))
      const forms = container.querySelectorAll("form")
      await act(async () => forms[1].dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })))
      await settle()
      const status = [...container.querySelectorAll('[role="status"]')].find(item => item.textContent?.includes("No session"))
      assert.match(status?.textContent ?? "", /Grouped alerts · Critical alert · east/)
      assert.doesNotMatch(status?.textContent ?? "", /west|poll|sample-value/)
      await act(async () => setLocale("ru"))
      await render(<EventTools preview={preview} busy={false} version={0} onSetup={async () => {}} />)
      assert.ok([...container.querySelectorAll("label")].some(label => label.textContent === "Заголовок события"))
    } finally {
      globalThis.fetch = previousFetch
      client.setConfig({ baseUrl: previousBase })
    }
  })
})
