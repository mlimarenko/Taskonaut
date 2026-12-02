# Taskonaut UI components

The React application lives in `native/web`. The pinned `@piping-space/ui`
release owns buttons, dialogs, popovers, inputs, textareas, tables and the
responsive action group; chat, sessions, the composer, the session title,
Settings, analytics and the graph editor import that one release.
`frontend/components/ui` keeps the Radix primitives the package does not ship,
plus the ones their owning surface has not moved yet: DropdownMenu, Select,
Checkbox, Label, Alert, Badge, Card, Collapsible, Separator, Switch and Tooltip.
Remove a local primitive only when its last consumer has moved.
`frontend/theme.css` maps the package's `--pui-*` variables
to Taskonaut's semantic palette and owns typography and fonts; surface CSS keeps
only layout-specific sizing instead of restyling a primitive's behaviour.

Taskonaut uses IronRAG's compact blue and neutral semantic
palette, solid surfaces, and 10px control radius. The interface bundles the
Medeo family through the pinned `medeo-font` package under OFL-1.1: Medeo Sans
for text, Medeo Mono for code, with local Geist and system fallbacks. Fonts are
served with the application, without external font requests. A compact appearance
control in the account footer and Settings switches light/dark mode without replacing
drafts or navigating. The choice persists locally and applies before the first paint;
dark is the default. The workspace and Settings share a 224px rail, a 48px
toolbar and shared control and table geometry. Session panels use the same
surface, tab and empty-state conventions as Settings and files. Typography and
measure come from `frontend/theme.css`: 16px body and answer text, 14px controls,
12px minimum metadata, and a 920px chat column shared by the transcript, Home and
the composer. Desktop text is 16px inside an edge-to-edge workspace, without an
outer gutter or rounded frame. Mobile inputs retain 16px text.
The retired escaped-template renderer is no longer used.

Taskonaut makes the Medeo faces available locally instead of depending
on an installed system font. The emitted license inventory retains the font's
copyright and OFL text. Do not add external font requests or substitute a
proprietary font without its source and redistribution permission.

## Composition

Use direct React components for buttons, dialogs, forms, selects and menus.
Preserve labels, focus behavior, portal geometry and permission-driven actions.
`native/web/settings.tsx` and `settings.css` own the Settings shell; product
adapters supply capability-specific forms. `style.css` and the focused panel,
sidebar and workspace styles own application layout.
`frontend/theme.css` registers `frontend/` as the Tailwind utility source.
A utility used only in `native/web` is not emitted. Put native-page geometry in
its owning CSS file or an existing registered component; verify the computed
rule rather than assuming a class name has a stylesheet implementation.
Desktop sidebars collapse to a 52px rail with an open button at the top;
workspace and Settings share the collapsed state. Mobile navigation stays an overlay.

The folder workspace key uses the shared Button and Radix Dialog behavior, including
Escape, outside dismissal and the Command/Control-period shortcut. Its resource
menu reserves a 280px column with a 16px gap from the transcript and composer.
Below 640px of available chat width, it uses a bounded scrolling row above chat
instead of covering content. Closing the menu restores the full chat area.
The independent Computer/resource side panel retains its existing split.

Images/fonts belong to `native/web/assets`; public files belong to
`native/web/public`. Analytics rendering and automation normalization
are ordinary modules with type declarations. There are no build-time source
extractors or imports from a legacy static tree.

The browser document supplies the product name and `#app-icon` before the app
loads. The favicon, sign-in, navigation and assistant marks use that same icon.
The shared title hook adds the active page or conversation name without letting
side panels take the browser tab title. The optional installation brand is
described in the [Docker guide](../deploy/docker/README.md#white-label-identity);
its accent changes focus and action colors, not the meaning of status colors.

Home and conversation use one composer surface: the field has the full text
width, with attachments, connections, next-request settings and send in its
toolbar. The connections picker opens directly and keeps its selected count on
narrow panes. The send action uses a visible label where there is room and a
named icon on narrow panes.
Home adds draft starters that fill and focus the composer without sending, plus
recent sessions. Chat uses the same canvas and solid code and message surfaces.
Once a user starts drafting, the starters cannot replace their text. Home no
longer loads the Three.js sculpture or runs the headline decode animation. The
full-width shell keeps navigation and independent panels compact across viewport
sizes.

The sidebar lists Recent and Participated sessions alongside pins and folders,
newest first, with each session’s status or PR state on a second line under the
title. A short conversation starts directly below its title; a long transcript
scrolls without pushing the composer out of view. Activity keeps one row per
recorded tool call with a human label and its recorded state, while technical
identity, request, output, run details and diagnostics stay behind disclosure. A
completed turn's work log sits below its saved answer. Ongoing work keeps its
recorded status and guarded actions near the composer. Details retains all six
durable lanes and the distinction between completion and acceptance.
The model-and-usage card shows only
recorded counters and keeps the full counter list and its data note behind one
disclosure. Fenced Markdown code has a language
header, local syntax coloring and plain-text copy; unknown languages remain
readable plain text, and long lines scroll within a focusable region. PR diffs appear above
provider-limit guidance, with repository, author and commit metadata available
through a keyboard-accessible Review details disclosure.

The shared package is served by the public Design System registry configured in
`.npmrc`; installing frontend dependencies needs no access token.

```sh
npm ci
npm run typecheck
npm run build
```

Generated `native/src/taskonaut/static` assets are ignored by Git. Docker and package
builds create them from source; wheels and source distributions carry the build
without requiring Node.js at runtime. `npm run dev` rebuilds on changes; use `uv run taskonaut dev` to serve the
application with its configured backend.

The repository has no browser test fixtures. Inspect affected screens in both
light and dark modes at 1440, 768 and 320 pixels, including dialogs, focus,
overflow and reduced motion: keyboard navigation, access revocation, historical
routes, attachments and responsive panels are checked by that inspection.
Screenshots demonstrate presentation, not live provider execution. See the
[repository UI skill](../.agents/skills/taskonaut-ui/SKILL.md) before changes.
