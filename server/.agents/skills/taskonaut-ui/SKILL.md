---
name: taskonaut-ui
description: Build and review Taskonaut's React frontend with local shadcn/ui components, semantic tokens, navigation, forms and accessible interaction. Use for native/web and frontend changes, not backend-only work.
---

# Taskonaut UI

Read [the component contract](../../../docs/shadcn-ui.md) before editing. The
application has one design system, not a theme per screen.

## Shared owners

- `frontend/theme.css` owns semantic light/dark colors, typography and sizing.
- `frontend/components/ui` owns the local shadcn/ui and Radix primitives
  (buttons, dialogs, popovers, dropdown menus, inputs, checkboxes, textareas,
  tables, tabs, the action group and the data table), plus selects, alerts and
  similar. There is no shared UI package; see
  [the component contract](../../../docs/shadcn-ui.md).
- `native/web` owns the workspace, Settings, panels and route-specific content.

Use the compact blue/neutral semantic palette with the Medeo family that Piping
and piping.app already ship. Medeo Sans and Medeo Mono come from the pinned
`medeo-font` package (OFL-1.1) and are the only UI font owner; keep local Geist
and system fallbacks. URM and Starmin supply the compact
neutral component conventions; Piping and Botron supply responsive shell,
permission-aware navigation and accessible primitive patterns. A font-family
name is not proof that a custom font binary loads: verify the emitted local font
asset and preserve its license. Do not introduce external font requests.

Chat, Processes and Settings share one resizable desktop sidebar and one
mobile drawer. Keep the 48px toolbar, solid reading surfaces and the Botron
corner scale from the [component contract](../../../docs/shadcn-ui.md). Use semantic tokens:
16px body and answer text, 14px controls, 12px minimum metadata, one 920px chat
column with a responsive gutter, and 16px mobile inputs. Mobile navigation is a
bounded overlay.
Do not restore the retired sculpture, dot-grid decoration, glass surfaces or
separate page-specific themes. Brand marks use the shared vector component.

## Behavior and accessibility

Keep API and state logic in existing hooks and adapters. Preserve capabilities,
personal/shared scopes, revisions, drafts and protected actions. Reject stale
responses after route, actor or scope changes; permission loss clears protected
state. Route changes update the title and useful focus.

Use one page heading and clear action hierarchy. Lists, filters, forms, tabs,
dialogs and empty states share layout and interaction rules across screens.
Interactive elements are native controls with visible focus and accessible
names. Dialogs have a title, bounded scrolling, cancellation, Escape handling
and return focus. Tables scroll within a labelled keyboard-focusable region.
Destructive actions explain their effect and allow cancellation.

Appearance persists without replacing drafts or navigating. A one-time key
cutover preserves known browser preferences; normal operation reads and writes
only Taskonaut keys. Never overwrite an existing destination or remove a source
before a verified write. Historical server-provided identifiers remain opaque.

Wrap long identifiers and action groups on constrained screens. Status uses
text or icons alongside color. Respect reduced motion, keep normal text contrast
at least 4.5:1, and avoid `transition: all`. Do not show raw backend errors.

## Verification

Run `npm run typecheck`, `npm run build`, and the generated API drift check after
backend contract integration. Generated assets under `native/src/taskonaut/static`
are ignored by Git and packaged at build time. Do not commit dependencies.

Inspect home, conversation, Settings, historical and permission states, panels,
dialogs, populated filters and empty results at 1440, 768 and 320px in both
themes. Test keyboard focus, Escape, focus return, overflow and reduced motion.
Use synthetic non-secret data for screenshots and identify it as synthetic.
Rendered screenshots do not prove live provider execution or data migration.
