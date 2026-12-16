import assert from "node:assert/strict"
import { registerHooks } from "node:module"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { TooltipProvider } from "@/components/ui/tooltip"
import { BackgroundReadProvider } from "./background-read-state"
import type { HistoryMessage } from "./generated/api"
import { setLocale } from "./i18n.ts"

registerHooks({
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true }
    if (url.endsWith(".svg")) return { format: "module", source: 'export default ""', shortCircuit: true }
    return nextLoad(url, context)
  },
})

const { MessageContent } = await import("./product-history")

const sessionId = "a".repeat(32)
const message: HistoryMessage = {
  id: 7, role: "assistant", content: "Synthetic truncated prefix", created_at: "2026-12-12T00:00:00+00:00",
  author_id: null, turn_id: "legacy:7", content_truncated: true, content_paging: { revision: "a".repeat(64), parts: 3 },
}

function render(row: HistoryMessage) {
  return renderToStaticMarkup(<TooltipProvider>
    <BackgroundReadProvider>
      <MessageContent message={row} sessionId={sessionId} onDenied={() => {}} />
    </BackgroundReadProvider>
  </TooltipProvider>)
}

test("the first part is readable before any request and only the next part is reachable", () => {
  setLocale("en")
  const english = render(message)
  assert.match(english, /role="region"[^>]+tabindex="0"[^>]*>Synthetic truncated prefix/i)
  assert.match(english, /Part 1 of 3/)
  assert.match(english, /<button[^>]*aria-disabled="true"[^>]*tabindex="-1"[^>]*>Previous<\/button>/i)
  assert.match(english, /<button[^>]*aria-disabled="false"[^>]*>Next<\/button>/)

  setLocale("ru")
  const russian = render(message)
  assert.match(russian, /Часть 1 из 3/)
  assert.match(russian, />Далее<\/button>/)
})

test("only complete messages interpret Markdown and do not have a pager", () => {
  setLocale("en")
  const text = "**Note** [link](https://example.test/)"
  const short = render({ ...message, content: text, content_truncated: false, content_paging: undefined })
  assert.doesNotMatch(short, /<nav/)
  assert.match(short, /<strong>Note<\/strong>/)
  assert.match(short, /<a href=/)
  const long = render({ ...message, content: text })
  assert.doesNotMatch(long, /<a href=/)
  assert.ok(long.includes(text))
})

test("a complete diff keeps file headers distinct from changes and a paged fragment stays literal", () => {
  setLocale("en")
  const patch = "--- a/demo\n+++ b/demo\n@@ -1 +1 @@\n--- old\n+++ <new>\n"
  const content = `\`\`\`diff\n${patch}\`\`\``
  const complete = render({ ...message, content, content_truncated: false, content_paging: undefined })
  assert.match(complete, /aria-label="diff code block"/)
  assert.match(complete, /data-change="context">--- a\/demo/)
  assert.match(complete, /data-change="context">\+\+\+ b\/demo/)
  assert.match(complete, /data-change="removed">--- old/)
  assert.match(complete, /data-change="added">\+\+\+ &lt;new&gt;/)
  const fragment = render({ ...message, content })
  assert.doesNotMatch(fragment, /data-change|diff code block/)
  assert.ok(fragment.includes("```diff"))
})

test("the first part preserves complete Slack links and mentions from the public projection", () => {
  const row: HistoryMessage = {
    ...message, role: "user", source: "slack", slack_mentions: { U12345678: "Alex" },
    content: "<https://example.test/guide|Guide> <@U12345678> <https://example.test/unfinished",
  }
  const view = render(row)
  assert.match(view, /<a href="https:\/\/example.test\/guide"[^>]*>Guide<\/a>/)
  assert.ok(view.includes("@Alex"))
  assert.ok(view.includes("&lt;https://example.test/unfinished"))
})
