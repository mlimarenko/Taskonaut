# Taskonaut UI components

The React application lives in `native/web`. The pinned `@piping-space/ui`
release owns buttons, dialogs, popovers, inputs, textareas, tables and the
responsive action group and dropdown menus; chat, sessions, the composer, the session title,
Settings, analytics and the graph editor import that one release. Its native
Checkbox is used across the product.
`frontend/components/ui` keeps the remaining local primitives: Select, Label,
Alert, Badge, Card, Collapsible, Switch and Tooltip.
Remove a local primitive only when its last consumer has moved.
`frontend/theme.css` maps the package's `--pui-*` variables
to Taskonaut's semantic palette and owns typography and fonts; surface CSS keeps
only layout-specific sizing instead of restyling a primitive's behaviour.

Taskonaut uses IronRAG's compact blue and neutral palette and Botron's corner
scale. Action buttons and fields share the 8px control radius; list rows use
10px and standalone surfaces 12px. Only circular utility actions and status
chips are pills. A table inside a surface does not draw a second frame.
Attached drawers, canvas edges and underline tabs stay flat.
The interface bundles Medeo through the pinned `medeo-font` package under
OFL-1.1: Medeo Sans
for text, Medeo Mono for code, with local Geist and system fallbacks. Fonts are
served with the application, without external font requests. The appearance
control in the account footer switches light/dark mode without replacing
drafts or navigating. The choice persists locally and applies before the first paint;
dark is the default. Chat, Processes and Settings share a single sidebar.
It resizes from 200px to 440px on desktop, with defaults of 240px on a
wide screen and 230px on a narrower one. Settings keeps its section index
in the overview and its local brand preview in General. Session panels use the same
surface, tab and empty-state conventions as Settings and files. Typography and
measure come from `frontend/theme.css`: 16px body and answer text, 14px controls,
12px minimum metadata, and a 920px chat column shared by the transcript, Home and
the composer. Desktop text is 16px inside an edge-to-edge workspace, without an
outer gutter or rounded frame. Mobile inputs retain 16px text.
Sign-in and the account footer use the same icon actions: a circle with a
centered 16px glyph, growing to a 44px target and an 18px glyph on touch or
narrow screens. Icon-only actions have accessible names and tooltips on focus.
Sign-in actions keep a 44px minimum height and wrap long labels.
The retired escaped-template renderer is no longer used.

Taskonaut makes the Medeo faces available locally instead of depending
on an installed system font. The emitted license inventory retains the font's
copyright and OFL text. Do not add external font requests or substitute a
proprietary font without its source and redistribution permission.

## Composition

Use direct React components for buttons, dialogs, forms, selects and menus.
Preserve labels, focus behavior, portal geometry and permission-driven actions.
`native/web/settings.tsx` and `settings.css` own the Settings content; product
adapters supply capability-specific forms. `style.css` and the focused panel,
sidebar and workspace styles own application layout.
`frontend/theme.css` registers `frontend/` as the Tailwind utility source.
A utility used only in `native/web` is not emitted. Put native-page geometry in
its owning CSS file or an existing registered component; verify the computed
rule rather than assuming a class name has a stylesheet implementation.
The desktop sidebar collapses to a 52px rail with an open button at the top.
Its width and collapsed state carry across workspace routes. The same
navigation opens as a modal drawer on mobile.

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

Home and chat share one composer. The process name, revision and settings button
sit inside its frame, next to the attachment and send controls. Settings shows
the process's parameters, its entry model and the connections available to this
user for this process. Chat does not offer a separate account picker.
The first accepted message fixes the revision and launch values for the
conversation. To start with different values, choose **New chat**.
The send action keeps its name when only the icon fits. Home's draft starters
fill and focus an empty composer without sending; recent conversations stay in
the sidebar.

The sidebar lists Recent and Participated sessions alongside pins and folders,
newest first. Similar titles show their distinguishing text; the full title is
the link name and the session menu heading. The row below shows status, PR
state or time. A short conversation starts below its title; a long transcript
scrolls without pushing the composer out of view. A completed turn has a
numbered run disclosure below its saved answer. The structured result and the
saved answer are separate, and neither implies acceptance. Steps, tool
activity, technical IDs and copy controls stay with the run. Ongoing work keeps
its recorded status and guarded next action near the composer. Work status
retains all six durable lanes and links to the Activity journal.
The model-and-usage card shows only
recorded counters and keeps the full counter list and its data note behind one
disclosure. Fenced Markdown code has a language
header, local syntax coloring and plain-text copy; unknown languages remain
readable plain text, and long lines scroll within a focusable region. PR diffs appear above
provider-limit guidance, with repository, author and commit metadata available
through a keyboard-accessible Review details disclosure.

The shared package is served by the public Design System registry configured in
`server/.npmrc`; installing frontend dependencies needs no access token. Follow
the [installation and build commands](verification.md) from the repository root.

Generated `native/src/taskonaut/static` assets are ignored by Git. Docker and package
builds create them from source; wheels and source distributions carry the build
without requiring Node.js at runtime. To rebuild on changes, run
`npm --prefix server run dev` from the repository root. Start the
[development server](../../README.md#develop) in another terminal.

The repository has no browser test fixtures. Inspect affected screens in both
light and dark modes at 1440, 768 and 320 pixels, including dialogs, focus,
overflow and reduced motion: keyboard navigation, access revocation, historical
routes, attachments and responsive panels are checked by that inspection.
Screenshots demonstrate presentation, not live provider execution. See the
[repository UI skill](../.agents/skills/taskonaut-ui/SKILL.md) before changes.
