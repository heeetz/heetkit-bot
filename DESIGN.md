# HeetKit design guide

This guide is the rule for every visible change in the management panel. Desktop
(pywebview) and Server (browser) render the same React app from `frontend/`, so one
rule covers both hosts. [AGENTS.md](AGENTS.md#4-ui-design-system) keeps the short
version; this file has the detail. Section 12 lists where the current code differs
from this guide and how to fix it.

Read sections 1-2 before any UI work, then the sections for the parts you touch.

## 1. Before you build

1. **Find the home.** Extend an existing page and card before adding a page, tab,
   card or dialog (section 4). One setting lives in one place.
2. **Reuse.** Pick components from section 6. Build a new one only when none fits,
   then use it everywhere and add it here.
3. **Use tokens.** Colors, spacing, radii and type come from section 3. A new hex,
   pixel size or `rem` value is a review failure.
4. **Write the text in three languages** following section 8. Check Russian first:
   it is usually the longest.
5. **Check the widths** in section 5: 390, 900, 1000, 1180 and 1440 px, both hosts
   when the UI is shared.
6. **Check accessibility** (section 9): keyboard, focus, labels, contrast.
7. Run the review checklist (section 11) before asking for a preview.

## 2. Principles

- **Calm and dense.** A streamer glances at the panel during a stream. Dark
  surfaces, one accent color, little decoration. Information first, chrome last.
- **Routine first.** The control used every day sits at the top of its card. Rare,
  risky or technical options go under an Advanced disclosure at the end.
- **Say the effect.** Labels name the real scope ("Save AI setup", "Remove key").
  Cost, privacy and destructive effects stay visible next to the control.
- **One pattern per job.** The same job (confirm, report an error, show an empty
  list) looks the same on every page.
- **Both hosts, every width.** Nothing may overflow horizontally from 390 px up.

## 3. Foundations (tokens)

All tokens live in `:root` in [`frontend/src/styles.css`](frontend/src/styles.css).
Dark theme only (`color-scheme: dark`). Rows marked **add** are not in the code yet
(see audit A9-A12); use the listed value through the token once it exists, and add
the token in the same change that first needs it.

### 3.1 Color

| Token | Value | Role |
| --- | --- | --- |
| `--page` | `#0B0F17` | App background; input and textarea fill; inset areas (log console, dialog section list) |
| `--panel` | `#111827` | Cards, sidebar, dialogs, menus, tooltips |
| `--hover` | `#1F2937` | Hover fill, secondary button fill, table header fill |
| `--separator` | `#374151` | Card and row borders, dividers |
| `--input-border` | `#6B7280` | Borders of inputs, selects, switches, menus, tooltips |
| `--text` | `#F3F4F6` | Primary text; focus ring |
| `--muted` | `#9CA3AF` | Labels, hints, secondary values, table headers |
| `--primary` | `#7C3AED` | Primary buttons, active nav item, checked switch, focused input border |
| `--success` | `#34D399` | Saved, online, allowed |
| `--error` | `#F87171` | Errors, invalid fields, destructive text |
| `--warning` **add** | `#F0C66B` | Unavailable, runtime-only, needs attention (today hard-coded 12 times) |
| `--primary-soft` **add** | `#302656` | Subtle selected or "unsaved" badge fill |
| `--link` **add** | `#C4B5FD` | Text links and link-style buttons |
| `--success-surface` / `--success-border` **add** | `#122C22` / `#286849` | Success notice and toast |
| `--error-surface` / `--error-border` **add** | `#321721` / `#7E3445` | Error notice and toast |
| `--warning-surface` / `--warning-border` **add** | `#292214` / `#765D30` | Warning notice (privacy, unavailable) |

Rules:

- Text on `--panel` uses `--text` or `--muted` only; status colors are for short
  status words, icons and borders, never for paragraphs.
- Status is never color alone: pair it with a word or icon ("Enabled", a dot plus
  "Online").
- White text on `--primary` (5.7:1) is the only text on an accent fill.
- Data colors (log event kinds, command type labels, chart series) form one
  categorical palette defined next to the tokens; do not invent per-component hues.

Measured contrast (WCAG 2.2):

| Pair | Ratio | Use |
| --- | --- | --- |
| `--text` on `--page` / `--panel` | 17.4 / 16.1 | Body text |
| `--muted` on `--panel` / `--hover` | 7.0 / 5.8 | Labels, hints, table headers |
| white on `--primary` | 5.7 | Primary buttons, active nav |
| `--page` on `--error` | 6.9 | `.danger` button |
| `--error` / `--success` / warning on `--panel` | 6.4 / 9.2 / 11.0 | Status text |
| `--input-border` on `--page` | 4.0 | Control boundaries (needs 3:1) |
| `--primary` on `--panel` | 3.1 | Focused input border (just meets 3:1; never thinner than 1 px) |
| `--separator` on `--panel` | 1.7 | Decorative dividers only, never the only boundary of a control |

### 3.2 Spacing

| Token | Value | Typical use |
| --- | --- | --- |
| `--space-1` | 4 px | Icon to text in chips; tight label stacks |
| `--space-2` | 8 px | Label to control; gap between buttons; small grid gaps |
| `--space-3` | 12 px | Gap between fields; row padding in lists and tables |
| `--space-4` | 16 px | Card padding; gap between cards; gap between groups in a card |
| `--space-5` **add** | 20 px | Dialog side padding; heading to content in a card |
| `--space-6` | 24 px | Page padding; page title to first card |

- Use only these steps. 7, 9, 10, 13, 14, 18, 22 and 26 px exist in the code today
  (audit A12); round to the nearest step when you touch them.
- Do not use `rem`: the root font size is 14 px, so `1rem` is 14 px and does not map
  to the scale.
- Vertical rhythm inside a card: title block, `--space-5`, content groups separated
  by `--space-4`, fields inside a group separated by `--space-3`.

### 3.3 Radius

| Token **add** | Value | Use |
| --- | --- | --- |
| `--radius-sm` | 6 px | Inline tags (command type label, log event kind) |
| `--radius-md` | 8 px | Buttons, inputs, selects, menus, tooltips, small tables |
| `--radius-lg` | 10 px | Tiles, rows and notices inside a card |
| `--radius-xl` | 14 px | Cards and dialogs |
| `--radius-pill` | 999 px | Pills, switch track, status dots (`50%`) |

Nested radius goes down one step per level: card `xl` > tile `lg` > control `md`.

### 3.4 Typography

Font: `Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI",
sans-serif`, base 14 px / 1.5. Inter is not bundled, so Windows usually renders
Segoe UI (audit A21). Monospace (`--font-mono` **add**): `"Cascadia Code",
"SFMono-Regular", Consolas, monospace`.

| Role | Size / weight | Element |
| --- | --- | --- |
| Page title | 28 / 700 | `h1` in `.page-header`, one per page |
| Card title | 20 / 700 | `h2` (default), accordion title |
| Group or dialog title | 18 / 700 | `h3`, dialog `h2`, dense dashboard tile titles |
| Compact title | 16 / 700 | Small single-row cards (memory limits, interface settings) |
| Body | 14 / 400 | Text, controls, table cells |
| Field label | 13 / 700, `--muted` | `.form-field` label, `.dashboard-label` |
| Secondary | 13 / 400, `--muted` | Hints, `.section-copy`, `.setting-effect`, captions |
| Micro | 12 / 700 | Table headers in dense tables, chips, language switcher |
| Metric | 24 / 700, tabular numbers | One key number per tile |

- Weights: 400, 600 and 700 only.
- No text below 12 px. No uppercase strings and no `text-transform: uppercase`.
- Numbers that update or line up use `font-variant-numeric: tabular-nums`.
- Monospace only for code-like content: filter rules, raw logs, command syntax,
  prompts and instructions sent to a model. Ordinary messages (announcements,
  Playground questions, notes) use the body font (audit A20).
- Long text wraps with `overflow-wrap: anywhere`; single-line values (select value,
  status grid values, log fields) truncate with an ellipsis and keep the full value
  available (title, details or tooltip).

### 3.5 Elevation, overlays and motion

- Surfaces are flat: cards use a 1 px `--separator` border and no shadow.
- Only overlays float: dialogs and toasts use one shadow, `0 22px 70px rgba(0,0,0,.6)`
  (**add** `--shadow-overlay`); the dialog backdrop is `rgba(5, 8, 14, .74)` (**add**
  `--backdrop`).
- Layers: page content < sidebar on phones (20) < select menu and toast (1000) <
  help tooltip (1100). Native `<dialog>` sits in the top layer.
- Motion: 140-160 ms `ease` for carets, switches and disclosure chevrons only.
  Every transition is removed under `prefers-reduced-motion: reduce`.

## 4. Layout

### 4.1 App shell

```
┌ Server only: session bar (Server management · Sign out on all devices · Sign out) ┐
├──────────────┬───────────────────────────────────────────────────────────────────┤
│ Sidebar 230  │ main (padding 24, scrolls)                                        │
│ brand        │   .page-content: max 1280, centered, container "page-content"     │
│ nav + subnav │     .page-header: h1 + optional page action                       │
│ ...          │     cards stacked, gap 16                                         │
│ About · EN ▾ │                                                                   │
└──────────────┴───────────────────────────────────────────────────────────────────┘
```

- **Sidebar** (`.sidebar`): brand button (logo returns to Dashboard), main sections
  with icons, subsections for the active section, About and the language switcher
  pinned at the bottom. The nav scrolls on its own.
- **Subsections** are anchors to cards on the page (`subsections` in
  [`App.tsx`](frontend/src/App.tsx)). Each subsection id is the id of one card; a new
  card that people need to reach gets a subsection, an id and `scroll-margin-top`.
  Host-specific cards (Desktop settings, profile location) are filtered out on Server.
- **At 760 px and below** the sidebar becomes a top bar: brand plus language switcher
  on the first row, sections as a horizontal scroller (icons hidden), subsections as a
  second row. The page and the bar scroll together.

### 4.2 Page

- One `h1` with the section name, then cards in reading order. A page action that
  concerns the whole page (Dashboard "Update available") sits right of the `h1`.
- Page-level controls that filter everything below (Analytics window) form a
  toolbar card at the top, not loose controls on the page background (audit A16).
- Notes that explain a card belong inside that card, not between cards.
- Order cards by frequency: daily controls, then configuration, then Advanced and
  destructive tools last.

### 4.3 Card anatomy

```
┌ card (padding 16, radius 14, --panel, 1px --separator) ──────────────┐
│ Title  [?]  [badge]                              [primary action]    │  .section-heading
│ One-line description in --muted (max 72ch)                          │  .section-copy
│                                                                      │  20
│ content groups (gap 16) / fields (gap 12)                            │
│ ──────────────────────────────────────────────────────────────────── │  divider when a footer follows
│ status or effect text                       [secondary] [primary]    │  footer, actions right
└──────────────────────────────────────────────────────────────────────┘
```

- **Heading row**: title, then an optional `HelpTip`, then badges; the card's main
  action aligns right. Do not repeat the page title or add an eyebrow above it.
- **Description**: one sentence on what the card controls. Longer help goes in the
  `HelpTip`.
- **Actions**: right-aligned in the heading (create/add) or in the footer
  (save/cancel). Footer order is `[destructive left] ... [secondary] [primary]`.
- **Card kinds**:
  - `card`: a normal section.
  - `card accordion-card` via `Accordion`: a long editor that is closed by default
    (Twitch connection, AI setup, opt-outs).
  - `card table-card` / `logs-card`: zero padding, the table or console runs edge
    to edge, heading padded inside.
  - Tiles inside a card (`.setup-item`, `.twitch-status-grid > div`,
    `.language-policy-status > div`): `--radius-lg`, padding 12-16, `--separator`
    border, same `--panel` fill.
- **Two-column cards** (Dashboard session, Filters intro, AI behavior, memory limits,
  interface settings) split with a 1 px `--separator` line between columns; below
  620 px of page width the columns stack and the divider moves to the top of the
  second column.

### 4.4 Grids inside cards

- Field grids: `repeat(2, minmax(0, 1fr))` by default, `gap: 12px`. Use `subgrid` rows
  when labels of neighbouring fields may wrap differently in uk/ru, so inputs stay
  aligned.
- Auto-fit lists of tiles: `repeat(auto-fit, minmax(min(100%, 190px), 1fr))`.
- Every grid and flex child that holds text gets `min-width: 0`.
- Prefer container queries on `page-content` (or a named card container) over
  viewport media queries, because the Desktop sidebar takes 230 px.

## 5. Responsive behavior

### 5.1 Widths to check

| Window width | Page content width | What it represents |
| --- | --- | --- |
| 390 | ~354 | Phone (Server); top-bar layout |
| 900 | ~622 | Minimum Desktop window; sits right at the 620 breakpoint |
| 1000 | ~722 | Small laptop or snapped window |
| 1150 | ~872 | Just under the default Desktop window |
| 1180 | ~902 | Default Desktop window (1180 × 760) |
| 1440 | ~1162 | Common laptop full screen |
| 1600+ | 1280 (cap) | Wide screens; content centered |

Page content = window − 230 sidebar − 48 padding − scrollbar (above 760 px).
Desktop also needs the Windows DPI checks in
[docs/development.md](docs/development.md#desktop-layout-checks).

### 5.2 Breakpoints

Use only these thresholds:

| Query | Width | Effect |
| --- | --- | --- |
| `@media (max-width: 760px)` | viewport | Sidebar becomes a top bar; main padding 24 → 18; toolbars stack |
| `@media (max-width: 640px)` | viewport | Dialog section list moves above the panel as tabs |
| `@container page-content (width < 1000px)` | content | Four-column tiles become two |
| `@container page-content (width < 760px)` | content | Wide two-part cards (interface settings) stack |
| `@container page-content (width < 620px)` | content | Two-column forms and split cards become one column |
| `@container page-content (width < 480px)` | content | Two-column tiles become one; dense tables tighten |
| `@container command-list` 800 / 640 | card | Commands table stacks row buttons, then turns rows into cards |

- Write range syntax: `(width < 620px)`. A rule lives in one query, not in both a
  media and a container query (audit A22).
- A new threshold needs a reason in a comment and a line in this table.

### 5.3 Patterns that change with width

- **Tables → cards**: below the card's threshold a table row becomes a grid card
  with named areas (see `.unified-command-table`, `.optout-table`); the header is
  visually hidden but kept for screen readers; each cell shows its label from the
  catalog through `data-label` (never from CSS `content` text).
- **Action rows**: buttons wrap and align right; on phones they align left or
  stretch. A lone primary action never stretches above 480 px.
- **Dialogs**: up to 860-920 px wide and 560 px tall; at 640 px and below the
  section list becomes a wrapped tab row above the panel.
- **Toasts**: top right, 420 px wide; on phones full width minus 28 px.
- **Horizontal scroll** is allowed only inside a table wrapper or the phone nav, and
  then must show that more content exists (a fade or a cut item) (audit A8, A25).

## 6. Components

Use these from `frontend/src/components/` and the shared classes in `styles.css`.

### 6.1 Buttons

| Class | Look | Use |
| --- | --- | --- |
| `primary` | `--primary` fill, white 700 text | The one main action of a card or dialog (Save, Create, Test) |
| `secondary` | `--hover` fill, `--separator` border | Other actions; "Open/Edit" shortcuts |
| `ghost` | Transparent, muted text, border on hover | Low-emphasis actions, dismiss, close (`×`) |
| `ghost destructive` | Ghost with `--error` text | Row-level Delete/Remove |
| `danger` | `--error` fill, `--page` text | Only the confirm button of a destructive `Confirmation` |

- Height 40 px minimum (`min-height: 40px`), radius `--radius-md`, padding 9 × 12
  (primary 10 × 16 today; audit A13 aligns them).
- At most one `primary` per card, dialog footer or row of actions.
- Disabled: native `disabled`, opacity .52, `cursor: not-allowed`. Explain why
  nearby when the reason is not obvious ("Save Twitch setup first").
- Busy: keep the width, swap the label to the progress form from the catalog
  ("Saving…"), disable the button; do not add spinners per button.
- Links that navigate inside the app use `.dashboard-link` style (`--link`, underline
  on hover). External links open through the host bridge.
- A select styled as a button (Create ▾, Add provider ▾) uses `Select` with the
  `primary` look, defined once, not per page.

### 6.2 Form fields

Markup: `label.form-field` > label text > control > hint/error.

- Label above the control, 13 px / 700 / `--muted`, gap 8 px.
- Controls: height 40 px, padding 10 × 12, `--page` fill, 1 px `--input-border`,
  radius `--radius-md`; focus = `--primary` border plus the 2 px `--text` focus ring.
  One definition for all inputs and selects (audit A14).
- Hint below (`.custom-field-hint`, 13 px muted). Do not write hints that repeat the
  label.
- Error: invalid control gets `aria-invalid="true"` and an `--error` border; the
  message sits below in `.inline-error` / `.command-editor-validation` (13 px,
  `--error`) and is linked with `aria-describedby`. Reserve one line of height under
  fields that validate while typing, so the form does not jump.
- Units go inside the field on the right (`.number-with-unit`, `.command-number-control`).
- Prefix (`!` for command names) sits inside the field (`.custom-name-input`).
- Textareas: resize vertical; heights by role: short message 76-132 px, prompt or
  rules `clamp(132px, 30dvh, 240px)`.
- Secrets: `TwitchSecretField` (masked, explicit Show/Replace/Remove actions).

### 6.3 Choice controls

| Control | Use |
| --- | --- |
| `Switch` | A setting that applies at once (enable command, collect analytics). Label right of the track; state word for screen readers |
| Checkbox (`accent-color: --primary`) | One of several options inside a form that is saved later (restriction scopes) |
| Radio tiles (`.language-option`) | Pick one of up to ~8 visible options |
| `Select` | Pick one of many; always the themed `Select`, never a native `<select>` |
| Searchable `Select` | Long remote lists (models) |

`Select` is a combobox with a portalled listbox: arrow keys, Home/End, Enter,
Escape and type-ahead must keep working; options show a check mark on the chosen one.

### 6.4 Help, disclosure and sections

- **`HelpTip`** (`?`, 24 px circle): longer help, examples, limits. Opens on hover,
  focus and tap; Escape closes. Its label names the subject ("Help: conversation
  memory"). Do not put required information only in a tooltip.
- **`Accordion`** / `AccordionHeader`: a whole card that collapses. Full-row button,
  `aria-expanded`, chevron right, help beside (never inside) the button. Closed by
  default; navigation to its subsection opens it.
- **Native `<details>`**: small optional blocks inside a card (variable table, event
  details, collection details). Use the `.disclosure` look scoped by class, not a
  global `details > summary` rule (audit A6).
- **Advanced**: one disclosure at the end of the page or card, labelled
  "Advanced: <what>".

### 6.5 Dialogs

- **`EditorDialog`** for editors with more than one group: native `<dialog>` with
  `showModal()`, title `h2`, close `×` (ghost) top right, optional "Unsaved" badge,
  error line under the heading, `EditorSections` list on the left (tabs on phones),
  footer with actions right. Focus moves to `[data-editor-focus]` on open and back to
  the opener on close; Escape and backdrop click close unless busy.
- **`Confirmation`** for every confirm: title states the action ("Remove OpenAI
  key?"), one sentence of consequence, buttons Cancel (secondary, focused first) and
  a confirm button labelled with the action ("Remove key"), `danger` when it destroys
  data. Never `window.confirm` (audit A3, A4).
- No dialog opens another dialog except `Confirmation`.
- Inline editors (`.custom-command-editor`, `.restriction-editor`) are a bordered
  `--primary` frame inside the card; prefer `EditorDialog` for new editors.

### 6.6 Feedback

| Situation | Pattern |
| --- | --- |
| Action succeeded | `FeedbackToast` success, auto-dismiss 10 s, or a short status line next to the button ("Saved") |
| Action failed | `FeedbackToast` error (stays until dismissed) or `.inline-error` next to the control that failed |
| Field invalid | Field error (6.2); disable Save only when the reason is shown |
| Persistent condition (unavailable, privacy, data loss) | Notice box: tone surface + border + text, `--radius-lg`, inside the card it concerns |
| Long operation | Busy label on the button; `aria-busy` on the dialog or region |

- Errors come as codes from the backend and are translated in
  `frontend/src/i18n/backendErrors.ts`; never show raw English from the backend.
- Toasts: `role="status"` (polite) for success, `role="alert"` for errors. One toast
  at a time per page.

### 6.7 Badges, pills and status

One badge component with tones (audit A15):

| Tone | Text / fill | Examples |
| --- | --- | --- |
| neutral | `--muted` on `--hover` | Count "1 / 500", Read-only |
| accent | `--text` on `--primary-soft` | Unsaved, Local |
| success | `--success` | Saved, Enabled |
| warning | `--warning` | Unavailable, Runtime only |
| error | `--error` | Not configured, Invalid |

- Pills: 13 px / 700, padding 2 × 8, `--radius-pill`. Tags (command type, log
  kind): 12 px, 1 px border, `--radius-sm`.
- Status dot: 9 px circle beside a word; `--success` online, `--muted` unknown or
  offline, `--error` failed.

### 6.8 Tables and lists

- Frame: 1 px `--separator`, `--radius-lg`, `overflow: hidden`; header row on
  `--hover`, 12-13 px muted; rows separated by 1 px `--separator`; cell padding
  9-12 × 12; hover and `:focus-within` highlight with `--hover`.
- `table-layout: fixed` with explicit widths for state and action columns; text
  columns flex. Numbers align right with tabular numbers.
- Row actions sit in the last column, right-aligned, Edit before Delete in DOM order.
- Long lists get a toolbar above: search (flex), filters (`Select`), sort, then the
  create action right.
- Lists of editable items that are not tabular use bordered rows
  (`.restriction-row`, `.factory-command-row`) with actions right and wrap under the
  text on phones.

### 6.9 Empty, loading and unavailable states

- **Empty list**: one `.empty-state-inline` block in place of the list (dashed
  `--separator` border, `--radius-lg`, padding 16): a bold line naming what is
  missing and one muted line with the next step, plus the create button if the card
  has none.
- **Loading**: the same block with the loading text from the catalog; keep the card
  height stable.
- **Unavailable data** (no channel, no coverage): say why once in the card and what
  to do; do not fill a table or metric tiles with "Unavailable" in every cell
  (audit A18).
- A zero that was measured is shown as `0`; missing data is shown as "No data", never
  as `0`.

### 6.10 Charts

The Analytics chart is inline SVG: axis `--separator`, series `--success`,
selection dashed `--muted`, labels 13 px `--muted`, tooltip as a small panel. The
chart has a text alternative (values table in a disclosure) and is focusable for
keyboard inspection.

## 7. Icons and images

- **Navigation icons** ([`NavIcon.tsx`](frontend/src/components/NavIcon.tsx)) are the
  owner's SVGs: 24 × 24 viewBox, rendered 20 px, `fill="none"`,
  `stroke="currentColor"`, stroke width 1.8, round caps and joins, `aria-hidden`.
  They follow the button's text color and are hidden in the phone top bar. A new
  section icon is drawn on the same grid and added to `NavIcon`; do not import an
  icon library.
- **Chevron**: one path, `m5 7.5 5 5 5-5` on a 20 px box, stroke 1.8 (accordion and
  `Select`). Disclosure carets drawn with borders in CSS should move to the same SVG.
- **Glyphs**: `×` for close and dismiss, `?` for help, `✓` for the selected option.
  Each glyph button has an `aria-label`. No emoji in the UI.
- **Logo**: `icon.png`, 38 px with radius 11 in the brand button; the login card uses
  the same mark.
- Decorative images get `alt=""`.

## 8. Text and languages

- **Languages**: English (default and fallback), Ukrainian, Russian. Every string goes
  through a catalog in `frontend/src/i18n/` with identical keys in all three
  (TypeScript enforces it). No literal text in components or CSS `content`.
- **Glossary**: uk/ru terms and style follow the private glossary in the agent
  context. Product names, Twitch identifiers (Client ID, OAuth, Redirect URL),
  command syntax (`!ask`) and AI/API stay in English.
- **Case**: sentence case in all languages ("Filter tester", not "Filter Tester").
  No all-caps strings.
- **Buttons** are verbs naming the object ("Save exclusions", "Open AI setup"); uk/ru
  use the infinitive. A button inside a titled card may drop the repeated noun.
- **Hints** state the one fact the user needs; never repeat the label. Errors say
  what happened and what to do, in that order.
- **Length**: plan for Russian and Ukrainian to be 20-40 % longer than English.
  Labels must fit at 1180 and 390 px in ru without truncating meaning; if a label
  would wrap, shorten it (an agreed abbreviation is fine) rather than widen a
  column. Column widths that depend on language use `:lang(uk)`, `:lang(ru)`.
- **Numbers, dates, plurals**: `useI18n()` helpers (`number`, `date`, `time`,
  `plural`, `list`). Show local time; show UTC only where the data is defined in UTC
  and say so ("Daily totals (UTC)").
- **Placeholders** show a format or example ("Name, alias or ID"), never the only
  instruction.
- What the bot writes in Twitch chat, logs and console output stay in English.

## 9. Accessibility

Target: WCAG 2.2 AA on both hosts.

- **Keyboard**: everything works with Tab, Shift+Tab, Enter, Space, arrows in
  menus, Escape in menus, tooltips and dialogs. DOM order equals visual order (use
  `flex-direction: row-reverse` only with a comment, as in the commands table).
- **Focus**: every focusable element shows the 2 px `--text` outline with 2 px
  offset on `:focus-visible` (inset -3 px inside full-row triggers). Never remove it
  without a replacement on the wrapper (`:has(input:focus-visible)`).
- **Targets**: buttons and inputs 40 px high; small icon buttons at least 24 × 24 px
  with spacing; on phones aim for 40 px rows in nav and lists.
- **Names**: every control has a visible label or `aria-label`; icon-only buttons
  name the action and object ("Dismiss message", "Ignore user").
- **Structure**: one `h1` per page, cards use `h2`, groups `h3`; landmarks `nav`
  (labelled) and `main`; tables use `th scope`.
- **State**: `aria-expanded` + `aria-controls` on disclosures, `aria-current="page"`
  on the active nav item and `location` on subsections, `aria-invalid` on invalid
  fields, `aria-busy` on busy regions, `aria-live` for status and errors.
- **Hidden text**: one global `.visually-hidden` utility for screen-reader-only
  text (audit A1).
- **Motion**: honour `prefers-reduced-motion`.
- **Time limits**: error messages do not disappear on their own (audit A5).
- **Language**: `<html lang>` follows the UI language (set by `applyLanguage`).

## 10. Hosts

| Topic | Desktop (pywebview) | Server (browser) |
| --- | --- | --- |
| Frame | Native window, default 1180 × 760, minimum 900 × 620 | Any browser, 390 px and up, safe-area insets on phones |
| Top | Sidebar only | Session bar above the shell (sign out) |
| Host-only UI | Desktop settings, profile location, updates | Sign-in screen, session bar |
| Language | Saved in `config.json`, tray follows | Saved in this browser's local storage |
| Font | Usually Segoe UI on Windows | Inter if installed, else system font |

Shared UI is previewed on both hosts. Host-only differences are hidden by
capability, not by separate components.

## 11. Review checklist

- [ ] The feature extends an existing page or card; no new page, tab or dialog
      without a reason in the PR.
- [ ] Only tokens: no new hex, px outside the spacing scale, `rem`, radius or font
      size; no `!important`.
- [ ] Existing components used (`Select`, `Switch`, `Accordion`, `EditorDialog`,
      `Confirmation`, `HelpTip`, `FeedbackToast`); no `window.confirm`.
- [ ] One primary action per card or dialog; destructive actions confirm with an
      action-named button.
- [ ] Empty, loading, error and unavailable states designed and translated.
- [ ] All text in en, uk, ru; sentence case; checked in ru at 1180 and 390 px.
- [ ] Widths 390, 900, 1000, 1180, 1440 checked; no horizontal page scroll.
- [ ] Keyboard path, focus ring, labels and `aria-expanded` checked.
- [ ] Both hosts previewed for shared UI.

## 12. Audit 2026-11-30

Method: read every stylesheet (`styles.css` and five feature sheets, about 1,600
lines) and the shared components; ran the Server panel with a synthetic profile and
captured each page in English and Russian at 1180 and 390 px. Desktop was not run in
this audit. Nothing was changed in code; each finding lists a proposed fix.

Priority: **P1** affects accessibility, language or correctness; **P2** visible
inconsistency; **P3** maintenance.

| Id | Pri | Finding | Evidence | Proposed fix |
| --- | --- | --- | --- | --- |
| A1 | P1 | `.sr-only` has no global rule. It is defined four times, each scoped (commands table, announcements table, command dialog), plus a separate `.visually-hidden`. The opt-out table uses `sr-only` for its actions header outside those scopes, so the header text renders visibly (by code reading; needs opted-out users to reproduce). | `styles.css:287`, `:1063`; `announcement-editor.css:24`; `commands-refresh.css:1`; `OptOutManagement.tsx:110` | Keep one global `.visually-hidden`, replace every `sr-only`, delete the scoped copies. |
| A2 | P1 | English text in CSS: the phone layout of the opt-out table prefixes a cell with `content: 'Opt-out (local): '`, untranslated and naming a column that shows a date. | `styles.css:1010` | Use `data-label` from the catalog, as the announcements table does (`announcement-editor.css:43`). |
| A3 | P1 | Ten confirmations use native `window.confirm`: unthemed, buttons in the OS/browser language, no action-named confirm button, different look per host. | `AISetupPanel.tsx:165`; `AIPage.tsx:297, 397, 433`; `SettingsPage.tsx:164, 182, 199, 211, 220, 320` | Replace with `Confirmation`. |
| A4 | P1 | `Confirmation` always labels the confirm button "Confirm". | `Confirmation.tsx` | Add a required `confirmLabel` prop with action wording. |
| A5 | P1 | Error toasts dismiss themselves after 10 s like success toasts; a user who looks away loses the error. | `FeedbackToast.tsx:24` | Auto-dismiss success only; errors stay until dismissed. |
| A6 | P1 | A global `details > summary` rule adds 16/48 px padding and a chevron to every `<details>`. Log "Event details" and Analytics "Daily values and coverage" are indented away from their content, and "Advanced: reset all built-ins" renders as a nested box with a stray divider inside its card. | `styles.css:930-934`; Commands, Logs, Analytics screenshots | Scope the look to a `.disclosure` class; render "Advanced" as an `Accordion` card. |
| A7 | P1 | Small targets: memory-limits help button 22 px (below the 24 px minimum); language switcher 32 px; subnav rows about 30 px, also on phones. | `ai-setup.css:150`; `styles.css:57, 1039` | 24 px minimum for icon buttons; 40 px rows for nav on phones. |
| A8 | P2 | Phone nav scrolls sideways with no cue; the subsection row cuts the last item mid-word, and the active item may be off screen. | 390 px Commands screenshot | Wrap subsections; scroll the active section into view; edge fade on the section scroller. |
| A9 | P2 | About 55 distinct hex colors outside the tokens: warning `#F0C66B` (12 uses) plus `#FBBF24` once, tone surfaces and borders, `#302656` (4), link `#C4B5FD`, hover `#8B72DA`, log and type palettes. | `grep -o '#[0-9a-f]\{6\}'` over `frontend/src` | Add the tokens marked **add** in 3.1; put the data palette in one block. |
| A10 | P2 | 13 different radii (4, 5, 6, 7, 8, 9, 10, 11, 12, 14, 15 px, 50 %, 999 px); cards 15, dialogs 14 and 12, buttons 8 and 9. | all stylesheets | Radius tokens (3.3). |
| A11 | P2 | 13 font sizes (10-28 px) and 7 weights (400-800, including 650 and 750). Card titles on one page differ: AI setup 20, AI behavior 18, Conversation memory 16; dialog title 21. | all stylesheets; AI screenshot | Type roles (3.4); no text under 12 px. |
| A12 | P2 | Spacing outside the scale (7, 9, 10, 13, 14, 18, 20, 22, 26, 28 px) and 92 `rem` values in `settings-layout.css` and `ai-setup.css`, where `1rem` is 14 px. | all stylesheets | Round to the scale; add `--space-5`; convert `rem` to tokens. |
| A13 | P2 | Buttons differ in radius and padding (`primary`/`danger` 9 px, 10 × 16; `secondary`/`ghost` 8 px, 9 × 12). Destructive actions have four looks: `danger` fill, `ghost destructive`, the outlined `.analytics-reset`, `.command-remove`. The primary look is rebuilt by hand for two select triggers. | `styles.css:153-158, 309, 376`; `analytics.css:475`; `ai-setup.css:31` | One button set (6.1); a `primary` variant of `Select`. |
| A14 | P2 | Inputs are styled in at least six places with different borders (`--separator` vs `--input-border`), fills (`--page` vs `--panel`), radii (8/9) and heights (38/40). | `styles.css:136, 251, 362, 589, 711, 719, 915-919` | One control rule (6.2). |
| A15 | P2 | About ten badge/pill classes; `.read-only-badge` and `.mini-badge` are restyled as pills and then reset to plain text later in the file. | `styles.css:202-207, 415-417, 923-926` | One badge component with tones (6.7). |
| A16 | P2 | Headings and copy break the patterns: Logs shows an all-caps eyebrow ("OPERATOR ACTIVITY") and "ALL" filter values; Filters uses Title Case "Filter Tester"; AI shows a loose "!ask Enabled" row and Analytics loose controls and notes between cards. | `i18n/logs.ts:6, 15`; `i18n/filters.ts:27`; screenshots | Sentence case, no eyebrow; move page-level controls and notes into cards (4.2). |
| A17 | P2 | One page mixes three section patterns: Commands has plain cards, an `Accordion` card and a native `<details>` card for the same level of section. | Commands screenshot | Follow 6.4: cards for always-open sections, `Accordion` for long collapsible ones. |
| A18 | P2 | Five empty-state looks (`.empty-state-inline`, `.command-list-empty`, `.log-empty`, plain muted text, tables filled with "Unavailable"). Analytics with no channel shows rows of "Unavailable" and metric tiles titled "Unknown attempts". | `styles.css:79, 286, 761`; Analytics screenshot | One empty-state pattern (6.9). |
| A19 | P2 | Toast position depends on the page: `top: 86px` on some layouts, `72px` on phones, `22px` elsewhere. | `styles.css:160-164, 852` | One fixed position under the safe area. |
| A20 | P2 | Every `.form-field textarea` is monospace, including the Playground question and announcement message; the filter editor uses a different mono stack. | `styles.css:592, 659` | Body font by default; `--font-mono` only for code-like fields. |
| A21 | P2 | Inter is first in the font stack but not shipped. Windows renders Segoe UI, Linux renders Inter when installed, so cloud previews do not match Desktop. | `styles.css:27` | Owner choice: bundle Inter (OFL, add notices and packaging) or drop it and use the system stack. |
| A22 | P3 | 30 distinct media/container queries; the same rule is written for both a media and a container query (AI behavior three times, AI user blocks twice); mixed `max-width` and range syntax; thresholds 310-1000 px. | `ai-setup.css:189-201`; `styles.css:873-880` | Use the breakpoint table (5.2). |
| A23 | P3 | Duplicate or overridden rules: memory limits and AI behavior overview styled in both `styles.css` and `ai-setup.css`; `.command-fields input.invalid` and `.log-toolbar label` twice; nav active fill set to `#302656` then overridden by `--primary`; six `!important`. | `styles.css:58, 364, 503-505, 707, 718, 916, 922, 1018-1033`; `ai-setup.css:105-170` | Delete the overridden copies when touching the area. |
| A24 | P3 | Dialog titles differ: `Confirmation` uses `h3`, `EditorDialog` `h2`. | `Confirmation.tsx`, `EditorDialog.tsx` | `h2` in every dialog. |
| A25 | P2 | Analytics breakdown tables sit in half-width cards at 1180 px and cut columns ("Sk…", "Unknown u…") with no scroll cue. | Analytics screenshot | Stack breakdowns below 1000 px of page width or drop secondary columns. |
| A26 | P2 | On a fresh profile the Dashboard shows "Getting started" and "Finish Twitch setup" with two buttons for the same step. | Dashboard screenshot | Show one setup prompt at a time. |
| A27 | P3 | The minimum Desktop window gives about 622 px of page content, right at the 620 px breakpoint; scrollbar width decides whether forms show one or two columns (not verified on Windows). | 5.1 | Check at 900 px on Desktop; move the threshold if layouts flicker between states. |

Suggested order: A1-A6 together (small, user-visible correctness), then the token
pass A9-A15 page by page with screenshots, then the pattern fixes A16-A26 with each
feature that touches the page.

## 13. References

- [WCAG 2.2](https://www.w3.org/TR/WCAG22/): contrast 1.4.3 and 1.4.11, focus
  visible 2.4.7, target size 2.5.8, timing 2.2.1.
- [WAI-ARIA Authoring Practices](https://www.w3.org/WAI/ARIA/apg/): combobox,
  disclosure, dialog (modal) patterns.
- [GitHub Primer](https://primer.style/): dark-theme functional color roles, button
  hierarchy, blankslate empty states.
- [Material Design 3](https://m3.material.io/): state layers, spacing scale, type
  roles.
- [Apple Human Interface Guidelines](https://developer.apple.com/design/human-interface-guidelines/):
  touch targets and alerts that name the action.
