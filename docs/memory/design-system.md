# Trinity Design System

> **Purpose**: The system of record for Trinity's frontend visual and behavioral standard. Written for human contributors **and** AI coding agents: every rule is imperative and checkable. Read this before writing or reviewing anything under `src/frontend/`.
>
> **System of record**: this document + the semantic tokens in `src/frontend/tailwind.config.js` (#67) + the component reference page. The reference page is the rendered visual spec (approved in the design session, 2026-07); it is ultimately re-rendered from the real primitives so it cannot drift. **When code and this document disagree, the document wins and the code migrates.** Epic: #1430.

---

## 1. Color tokens

Every color in the product is a **semantic token**. Raw Tailwind palette classes (`bg-green-500`, `text-red-600`) are migration debt — the CI ratchet (§9) drives them to zero. Never add a new one.

**The semantics rule** — pick the family by *meaning*, not by hue:

> `status-*` = result of an event · `state-*` = operating mode · `brand-*` = third-party identity · `accent-*` = decoration · `action-*` = interaction. **If it isn't one of these, it's gray.**

### Token families

| Token family | Tailwind alias | Meaning | Workhorse shades |
|---|---|---|---|
| `status-success` | green | healthy · completed · passing | 500 `#22c55e` · 600 `#16a34a` |
| `status-warning` | yellow | degraded · needs attention soon | 500 `#eab308` · 600 `#ca8a04` |
| `status-danger` | red | failed · destructive actions | 500 `#ef4444` · 600 `#dc2626` |
| `status-info` | blue | running · queued · neutral notice | 500 `#3b82f6` · 600 `#2563eb` |
| `status-urgent` | orange | escalated · act now | 500 `#f97316` · 600 `#ea580c` |
| `state-autonomous` | amber | operating mode: autonomous loop | 500 `#f59e0b` · 600 `#d97706` |
| `state-locked` | rose | operating mode: locked / restricted | 500 `#f43f5e` · 600 `#e11d48` |
| `brand-claude` | orange | third-party identity: Claude | 500 `#f97316` · 600 `#ea580c` |
| `brand-gemini` | blue | third-party identity: Gemini | 500 `#3b82f6` · 600 `#2563eb` |
| `accent-purple` | purple | decorative highlight, non-status | 500 `#a855f7` · 600 `#9333ea` |
| `action-primary` | indigo | interactive: buttons · links · focus | 500 `#6366f1` · 600 `#4f46e5` |
| `gray` | gray (+ custom 750) | everything else — chrome, text, borders | see §2 |

Each family exposes the full 100–900 ramp; the workhorses above cover almost every use. Key non-workhorse shades that recur in recipes: `100` (light tinted grounds), `300` (dark-theme text on tints), `700` (light-theme text on tints), `400` (dark-theme solid accents).

**`gray-750` = `#2a303c`** is Trinity's custom shade — the dark-theme chrome/border step between gray-700 and gray-800. It is part of the system; primitives depend on it.

- **Do:** `bg-status-success-100 text-status-success-700`
- **Don't:** `bg-green-100 text-green-700` — identical pixels, but invisible to the token layer and dead weight for any future palette swap.

## 2. Both themes are first-class

The app ships `darkMode: 'class'`. Every primitive and pattern is specced, built, and verified in **light and dark**. Components consume tokens only — a component never carries a per-theme hardcoded color; the theme mapping lives in the token layer.

### Surfaces

| Role | Light | Dark |
|---|---|---|
| Ground (page) | gray-50 `#f9fafb` | gray-900 `#111827` |
| Surface (cards, modals, panels) | white `#ffffff` | gray-800 `#1f2937` |
| Chrome (table headers, wells, chips) | gray-100 `#f3f4f6` | gray-750 `#2a303c` |
| Field (input backgrounds) | white `#ffffff` | gray-900 `#111827` |
| Border | gray-200 `#e5e7eb` | gray-750 `#2a303c` |
| Border strong (controls, dividers that must read) | gray-300 `#d1d5db` | gray-700 `#374151` |
| Shadow (sm) | `0 1px 2px rgba(17,24,39,.06), 0 1px 3px rgba(17,24,39,.08)` | `0 1px 2px rgba(0,0,0,.35)` |
| Shadow (lg — modals, toasts) | `0 10px 30px rgba(17,24,39,.18)` | `0 14px 40px rgba(0,0,0,.5)` |

### Text ink — and the dark ink ladder

| Role | Light | Dark |
|---|---|---|
| Primary | gray-900 `#111827` | gray-100 `#f3f4f6` |
| Secondary (meta, descriptions) | gray-600 `#4b5563` | gray-300 `#d1d5db` |
| Tertiary (help text, overlines, de-emphasis) | gray-500 `#6b7280` | gray-400 `#9ca3af` |

**The dark ink ladder** (design session, 2026-07): in dark theme, text steps are **one step lighter than naive inversion** — primary gray-100, secondary gray-300, tertiary gray-400. **gray-500 is the floor**: disabled states and pure decoration only, **never meta text**. This keeps all readable text at ≥4.5:1 AA contrast on gray-800 surfaces.

- **Do (dark):** `dark:text-gray-300` for "Last run 12 min ago".
- **Don't:** `dark:text-gray-500` on anything a user is expected to read.
- **Also don't:** ship a light-theme `text-gray-500` with *no* `dark:` override. It is not neutral — the light tertiary is reused verbatim in dark, where it lands exactly on the floor. This is the quieter half of the breach and the harder half to catch in review (#1922).
- **Enforced, per file:** `npm run check:tokens` holds the ladder over the files a sweep has already cleaned (`INK_LADDER_SWEPT` in `scripts/check-design-tokens.mjs`) — nothing below the floor, no missing `dark:` override, and a per-file cap on floor-level ink that may be lowered but never raised. It also reads FleetGrid's `--gv-*` ink, which states its ladder as hex custom properties that no class scanner can see. Fleet-wide enforcement waits on the raw-color ratchet (#1430); each sweep adds its files to the set and they can never regress.

### Interactive accent (`action-primary`) per theme

| Role | Light | Dark |
|---|---|---|
| Accent | 600 `#4f46e5` | 500 `#6366f1` |
| Accent hover | 700 `#4338ca` | 400 `#818cf8` |
| Accent soft (tinted ground) | 100 `#e0e7ff` | 500 at 16% `rgba(99,102,241,.16)` |
| Focus ring | 500 at ~40% `rgba(99,102,241,.38)` | 400 at ~42% `rgba(129,140,248,.42)` |

Solid status accents follow the same shift: **600 in light, 400–500 in dark** (success `#16a34a`→`#4ade80`, warning `#ca8a04`→`#facc15`, danger `#dc2626`→`#ef4444` with hover `#b91c1c`→`#f87171`, info `#2563eb`→`#60a5fa`, urgent `#ea580c`→`#fb923c`).

## 3. Typography

System UI stack — what the product already ships. **Six sizes, no more.**

| Role | Spec |
|---|---|
| Page title | 24px / 700, letter-spacing −.02em |
| Section heading | 18px / 650 |
| Card title / control label | 14px / 550 |
| Body | 14px / 400, line-height 1.55 |
| Meta | 12.5px / 400, secondary ink |
| Overline label | mono, 11px / 500, uppercase, tracking .12em, tertiary ink |

- `--sans: system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", sans-serif`
- `--mono: ui-monospace, "SF Mono", SFMono-Regular, Menlo, Consolas, monospace`
- Numbers in tables, stats, and durations always get `font-variant-numeric: tabular-nums`.
- Overlines are always mono + uppercase + letter-spaced; dense chrome (table headers, stat labels) may drop to 10.5px.
- Mono is also the voice of machine text: cron expressions, slugs, prompts, config (see BaseTextarea).

## 4. Spacing & radius

**4-px base grid, spent in five named steps:**

| Step | Use |
|---|---|
| 4 | tight — icon↔label gaps |
| 8 | related — controls in a row |
| 12 | grouped — items in a list/stack |
| 16 | card padding |
| 24 | section separation |

**Two radii do all the work:** `6px` (rounded-md) on controls — buttons, inputs, selects; `8–10px` (rounded-lg/xl) on surfaces — cards 8px, modals and panels 10px. **Pills (`rounded-full`) are reserved for badges, toggles, and avatars only.** Off-grid spacing and novel radii are review flags.

## 5. Primitives catalog

Shared primitives are the unit of consistency: **compose them, never re-implement them.** A hand-rolled button/input/badge/card is a defect even when it looks identical. All primitives consume tokens only, work in both themes, and are keyboard/focus correct.

**Shipped implementations (#2122)** — the form/surface layer lives in `src/frontend/src/components/base/` (the Input/Select/Textarea field recipe is one shared constant, `base/fieldClasses.js`, so the three cannot drift):

| Primitive | File | Reference adoption |
|---|---|---|
| BaseButton | `components/base/BaseButton.vue` | `ConfirmDialog.vue` actions · TemplateRegistryPanel Save/Reset |
| BaseInput | `components/base/BaseInput.vue` | TemplateRegistryPanel registry URL |
| BaseSelect | `components/base/BaseSelect.vue` | `ResourceModal.vue` memory/CPU (`field`) · `PortalConversation.vue` model picker (`ghost`, #2662) · `SkillCard.vue` approver picker (`field`, `size="sm"`, trinity-enterprise#754) |
| BasePeopleInput | `components/base/BasePeopleInput.vue` | `AccessPanel.vue` add field (`suggest`, trinity-enterprise#1153); assignments Person / New primary (`pick`, #1154); project member, steward, task owner (`pick`) and guest (`suggest`, #1155) |
| BaseSegmented | `components/base/BaseSegmented.vue` | `portal/projects/ProjectTasks.vue` List \| Board (trinity-enterprise#957) |
| BaseToggle | `components/base/BaseToggle.vue` | TemplateRegistryPanel enable switch |
| BaseTextarea | `components/base/BaseTextarea.vue` | `SystemInstallPanel.vue` manifest editor (mono) |
| BaseBadge | `components/base/BaseBadge.vue` | TemplateRegistryPanel status + Default chips · `SkillCard.vue` author-mode chip (`size="sm"`, trinity-enterprise#754) |
| BaseCard | `components/base/BaseCard.vue` | `CredentialSetupChecklist.vue` surface |

The dark tinted-ground recipe `token-500 at 16%` is expressible as `token-500/16` because the config extends the opacity scale with `16` — before #2122 those classes silently compiled to **nothing** (16 is not in Tailwind's default scale), so the dark chips that used them shipped without a background. The behavioral/state primitives were already shipped and keep their homes: `ConfirmDialog.vue`, `OverflowTabs.vue`, `LoadFailed.vue`/`InlineError.vue`, `ScanlineReveal.vue`, and `BoundedRegion.vue` (the bounded viewport, #3451 — recipe under Data table).

### BaseButton

**Anatomy:** inline-flex, 7px icon gap, radius 6px, 1px transparent border, transition 120ms ease (background/border/color).
**Sizes:** md — 13.5/500, padding 7×14 · sm — 12.5/500, padding 4×10 (card footers, table rows).
**Variants:**

| Variant | Recipe (light) | Recipe (dark) |
|---|---|---|
| primary | bg action-primary-600, white text; hover 700 | **the light pair**: bg action-primary-600; hover 700 (ent#610 round 3: white on 500 measured 4.47:1 and on the 400 hover ~2.9:1, under AA; 600 / 700 are 6.29 / 7.90) |
| secondary | surface bg, primary ink, border-strong; hover chrome bg | same roles, dark mappings |
| danger | bg status-danger-600, white text; hover 700 | bg status-danger-500; hover 400 |
| ghost | transparent, action-primary-600 text; hover accent-soft bg | transparent, **action-primary-400** text (ent#610 §3g B7b: 500 measured 3.97:1 on gray-900 and 3.29 on gray-800; 400 is 5.95 / 4.92); hover action-primary-500/16 bg, where the 400 ink measures 4.13 over gray-800 — recorded, not fixed, because the hover is transient |

**States:** disabled — opacity .45, `cursor: not-allowed` · in-flight — inline 16px spinner (2px border, top-colored, 0.7s linear rotation) + progressive label ("Deploying…"); the control acknowledges the press, honest-state rule 18 · focus — `:focus-visible` ring: `0 0 0 2px <surface>, 0 0 0 4px <ring>` on **all** variants, never `outline: none` alone.
**Rules:** one primary per view (principle 11); destructive verbs are named ("Delete agent", never "OK").

- **Do:** `<BaseButton variant="danger">Delete agent</BaseButton>`
- **Do:** give `reserve` every label the button can show when something stands beside it: `:reserve="['Pull', 'Pull (99+)']"`. The button is then as wide as the widest label, `loadingLabel` and its spinner included, and a change of label moves nothing (#5238).
- **Don't:** `<button class="bg-red-600 text-white rounded px-3 py-1">OK</button>` — raw palette, unnamed verb, no focus ring.

### BaseInput

**Anatomy:** label above (13/550) → control → help below (12, tertiary ink).
**Recipe:** field bg (white / gray-900), 1px border-strong (gray-300 / gray-700), radius 6px, padding 8×11, 13.5 primary ink.
**States:** focus — border action-primary + 3px ring (`--ring` per theme), `outline: none` only because the ring replaces it · invalid — border status-danger; focus ring `rgba(239,68,68,.25)` · error message — 12.5, danger text, 14px icon, and it **names the problem and the fix with an example** (principle 17): "Invalid cron expression — expected 5 fields, got 4. Example: `0 9 * * 1`".

- **Do:** label + help + named error with example.
- **Don't:** a bare red border with no message — color is not an error message.

### BasePeopleInput

The people-picker form field (trinity-enterprise#1153): BaseInput's anatomy and recipe with a suggestion list opening **below** the control (`PortalTypeahead` in `plain` mode — the composer popup stays the composer's). It takes a `fetch(q)` function, never a URL, so each surface wires its own scoped read and the server decides who may appear (`services/people_search_service.py`, the one people search). Rows read the name first, the email second, and the role only when the row carries one. Decisions are pure in `base/peopleInput.js`.

**Two modes:**
- **`suggest`** (suggest-and-allow, default) — any text submits; a row is accepted only by ↑↓ + Enter or a click, and a plain Enter is left to the form. For an invite field, where an outside address is legitimate.
- **`pick`** (must-pick) — the field is natively invalid (`setCustomValidity`) until a person is chosen, so the form will not submit; once the field is left, unchosen text shows a named message — the caller's `noMatch(text)` when the server said no one matches, else "Choose a person from the list". A chosen person is confirmed under the field (`Name · email`). Bind `v-model:picked`; editing the text after a pick drops it. `acceptText(text)` is the one escape hatch: text it returns true for is taken without a pick (a task owner's `role:<id>`, or the value the field opened with, trinity-enterprise#1155). Pre-fill an edit by passing both the text and `picked`.

**Keyboard:** ↑↓ move (wrapping), Enter accepts only a highlighted row, Esc and blur dismiss. Asks from 2 characters after a 200ms pause; only the newest answer shows.
**Degradation:** a 403 or a network failure leaves a plain input with no error wall and stops asking for the session (`usePeoplePicker`'s `unavailable`, emitted as `unavailable` so a surface can fall back); a 429 is a pause, not a verdict.

- **Do:** `<BasePeopleInput v-model="email" v-model:picked="person" mode="pick" :fetch="(q) => store.candidates(agent, q)" :no-match="inviteHint" />`
- **Don't:** a native `<select>` of every account, or a free-text email box where the person must exist.

### BaseSegmented

The segmented control (trinity-enterprise#957): pick ONE of two to four short, fixed options that change how the same content is shown (List | Board). A `radiogroup` with a roving tabindex — the current choice is announced and Left/Right move and select. `v-model` plus `options: [{ value, label }]` and a required `aria-label`.

- **Do:** a view switch beside the content it switches; reserve its place (`invisible`, not `v-if`) when the other view is unavailable, so the row does not move.
- **Don't:** a form field (that is a BaseSelect), navigation between sections (OverflowTabs), or a hand-rolled pair of `aria-pressed` buttons.

### BaseSelect

Two variants, both native `<select>` under the hood — keyboard operation, the `:focus-visible` ring and the platform picker on touch come free, and a trigger + popover inherits none of them.

**`variant="field"` (default).** Same field recipe as BaseInput. `appearance: none`, custom 14px chevron absolutely positioned right 10px (tertiary ink, pointer-events none), padding-right 32px so text never collides. Same focus/error treatment.

**`size` (trinity-enterprise#754), on `field` only.** `md` (default) is the form field above. `sm` is BaseButton sm's box: 12.5 ink, padding 4×10, and ghost's 12px chevron at right 8px with a 28px gutter — **28.8px** tall in Chromium against `md`'s 38.3px. It is for a select inside a card row beside sm buttons and a toggle: the Skills card's approver picker sits in a 40px row, where `md` filled the row edge to edge and `ghost` (44px) overflowed it. Disabled, it keeps its border at .45, so it still reads as a control. Both sizes come from one builder in `fieldClasses.js` (`FIELD_CLASS` / `FIELD_SM_CLASS`), so they differ in the box only, and `FIELD_CLASS` — which BaseInput and BaseTextarea wear — is unchanged. `ghost` takes no size: it is the composer's 44px box by definition. Guarded by `tests/unit/baseSelectSize.spec.js`.

**`variant="ghost"` (#2662).** The same control wearing chat chrome instead of form chrome: no border, no fill, **content-width** (no `w-full`), `h-11` so it is the same 44px box as the icon buttons it sits beside, 13.5 ink like every sibling recipe, 12px chevron at right 8px with a 28px gutter. Hover tints the **ground only** (`gray-100` / dark `gray-750`, the chrome shade — a `gray-800` tint is invisible on the `gray-800` composer shell). It carries a 1px `border` with **no colour in the base string** — the width is reserved so the focus border costs no layout shift, and which colour it takes is the valid/invalid arms' business, exactly as on `field`. Resting-transparent lives on the valid arm; the disabled hover reset is spelled in **both** theme arms. Both of those are cascade fixes, not style: with `border-transparent` in the base string a ghost select carrying an `error` rendered with no danger border, and with only the unvariated `disabled:hover:bg-transparent` a disabled one still lit up under the cursor in dark mode — see the ordering rule below. Live at `PortalConversation.vue`'s composer control row.

**Open-state chevron (#2662, `ghost` only).** The chevron points **up while the picker is open** and animates the flip over 150ms, held still under `prefers-reduced-motion`. This is the chevron idiom the rest of the app already follows — `ChatHistoryDropdown`, `OverflowTabs`, `InfoPanel`, and the disclosure rows in `LoopsPanel` / `TasksPanel` / `PortalAgentDetails` / `PortalDeliverables` / `ChannelDisclosure` all flip on open — and selects were the one control excluded from it, because all nine of those own their open state in JS while a **native** `<select>`'s picker is drawn by the platform and reports nothing to the page. `:open` is the only hook that exists for it (Baseline newly-available 2026-05: Chrome 133, Firefox 136, Safari 26.5); on an older engine the chevron simply stays static, so nothing depends on it. The rule is a **sibling** selector on the select (`[&:open~svg]:rotate-180`), not `:has()` on the wrapper, because the chevron is the select's next sibling — so no group class is needed on the parent. `~` is the GENERAL sibling combinator, so the precondition is that the svg FOLLOWS the select as a sibling, not that it is adjacent to it: an element inserted between the two still matches (`select ~ svg` does, `select + svg` does not — measured in Chrome 151). The two edits that do kill it silently are wrapping the svg in an element and moving it above the select. It is resolved in the one `recipe` computed (`flip`), **not** on the shared `<select>`: #2662 is a Workspace composer bug and `field` is what Settings and `ResourceModal` render, so `field` keeps a byte-identical class string and a static chevron. Bringing every select into the idiom is the right end state, but it changes surfaces this issue does not own and belongs in its own issue. Guarded by `tests/unit/baseSelectChevron.spec.js`, which strips comments before matching, pins the sibling adjacency, and fails if the flip is widened onto the shared element.

Both recipes live in `base/fieldClasses.js` (`FIELD_CLASS` / `FIELD_GHOST_CLASS`), and `BaseSelect.vue` resolves every variant-dependent class in one `recipe` computed so a third variant cannot be half-added.

**Ordering rule for every field recipe (#2662).** Never let two utilities of the same CSS property sit in one class string and rely on which Tailwind emits last — the class attribute's order is not the stylesheet's order, and the stylesheet's order is a per-plugin implementation detail. State-dependent colour goes on **mutually exclusive arms** (base string carries the width, arms carry the colour), and a `dark:`-variant utility needs its state resets spelled in the dark arm too, because `dark:hover:bg-*` compiles to `:hover:is(.dark *)` and TIES an unvariated `disabled:hover:*` on specificity while being emitted later. Both mistakes shipped on this variant and both were green under `npm run test:unit`, `check:tokens` and the raw-colour ratchet: a class-string assertion is structurally blind to the cascade. `tests/unit/portalComposerAlignment.spec.js` pins the arrangement (colour on the arms, every dark hover tint paired with a dark disabled reset); the cascade itself is only checkable by reading `getComputedStyle` off a live render, in both themes.

- **Do:** reuse the shared select for every dropdown; pick `ghost` when the select is a preference beside content, `field` when it is a field in a form, and `field` with `size="sm"` when it sits in a card row beside sm buttons.
- **Don't:** ship a per-view custom dropdown when a select does the job — including a "just borderless" one in chat chrome, which is what `ghost` exists to absorb.
- **Note:** `ghost` here is gray-inked chrome; `BaseButton`'s `ghost` is accent-inked. Same word, two recipes — see the open naming question in #2662.

### BaseToggle

**Recipe:** 36×20 pill track; 16px white knob inset 2px, travels left 2→18; track border-strong when off, action-primary accent when on; 150ms ease; label 13.5 alongside.
**Rules:** toggles are for **instant-apply binary settings**. Keyboard: focusable, Space toggles, visible focus ring.
When the same visible label repeats (one switch per card), pass `aria-label` to name the item; it overrides the label for assistive tech and must contain the label's words (WCAG 2.5.3, label in name), e.g. "Requires approval for /daily-report".

- **Do:** "Schedule enabled" — flips immediately, state is the feedback.
- **Don't:** use a toggle for something that requires a Save button — that's a checkbox in a form.

### BaseTextarea

Textareas are a primitive, not a styled `<textarea>` in place (design session, 2026-07).
**Recipe:** BaseInput field recipe + `min-height: 84px`, `resize: vertical` **only** (horizontal resize breaks layout — principles 6/7), line-height 1.5.
**Mono variant:** 12.5 mono for prompts, instructions, and config text — preserves line breaks and indentation.
**States:** identical focus + error treatment to BaseInput.

- **Do:** mono variant for an agent's instructions field.
- **Don't:** `resize: both` or free-height textareas that reflow the page as the user drags.

### BaseBadge

Driven directly by the token families — the badge variant *is* the token family name.
**Recipe:** pill (radius full), 11.5/550, letter-spacing .01em, padding 2.5×9, `white-space: nowrap`; optional 6px status dot in `currentColor`.
**Sizes:** `md` (default) — the recipe above · `sm` (trinity-enterprise#754) — 11/550, padding 1.5×7, 4px icon gap: the 11px step of the type scale, for a card's small fact chip (the Skills card's author-mode chip). One fact per badge at either size. Guarded by `tests/unit/baseBadgeSize.spec.js`.

| Theme | Ground | Text |
|---|---|---|
| Light | token-100 | token-700 |
| Dark | token-500 at 16% | token-300 |
| Neutral (light) | gray-100 | gray-600 |
| Neutral (dark) | gray-750 | gray-400 |

`primary` (ent#610 §3g) is the action family on the same recipe (700 on 100, 6.41:1; 300 on 500/16, 7.53:1 over gray-900) — a per-row "N new" in the hue of the solid "came back" counter it sums into. A *counter* is solid (white on a 700 ground — OverflowTabs' `badgeVariant`, the sidebar pills); a per-row *fact* is a tinted BaseBadge.

**Rule:** a badge answers **one** question — status, mode, or identity — never two at once. Two facts = two badges.

- **Do:** `Healthy` (status-success) next to `Claude` (brand-claude) as separate badges.
- **Don't:** invent an unlisted color combination or merge "healthy + autonomous" into one badge.

### BaseCard

**One surface recipe everywhere:** surface bg (white / gray-800), 1px border (gray-200 / gray-750), radius 8px, padding 16, shadow-sm. Stat cards, agent tiles, list panels are **compositions** of it, not new inventions.
**Stat composition:** overline label (mono 10.5 caps) → value 30/700 tabular-nums, letter-spacing −.02em → delta line 12.5 in status color.
**Tile composition:** 34px avatar (radius 7, accent-soft bg, accent text) + name 14/650 + meta 12/tertiary; footer separated by a border, 12px above and below.

- **Do:** build a new panel from BaseCard and override nothing.
- **Don't:** a one-off surface with its own border color, shadow, or 20px padding.

### Modal shell & ConfirmDialog

**One shell for every dialog** — `components/base/BaseModal.vue` (#1923): overlay, Esc, focus trap, focus return and a **shared, ref-counted** scroll lock (`utils/focusTrap.js::bodyScrollLock` — modals nest, and a per-instance write to `body.style.overflow` unlocks the page when an inner dialog mounts or closes). The overlay carries `tabindex="-1"` so Esc still fires after a click on non-focusable text. The decidable rules live in `utils/focusTrap.js`; the wiring is proven by mounting the shell in `tests/unit/baseModal.spec.js` (per-file jsdom, #2918). Adopted so far by NavBar's and SystemViewEditor's dialogs; `ConfirmDialog` is the confirm recipe.
**Recipe:** overlay gray-950 at 55% (`rgba(10,14,22,.55)`) · card — surface bg, 1px border, radius 10, shadow-lg, `max-width: 400px`, padding 20 · title 15.5/650 · body 13.5 secondary ink · actions right-aligned, 10px gap, **safe choice first** (left), destructive last.
**Behavior:** Esc closes; click-outside closes; focus is trapped; **initial focus lands on the safe action, never the destructive one**. Destructive confirms restate the consequence: "This permanently removes the agent and its workspace. 3 schedules will be cancelled. This cannot be undone." (principle 19).

- **Do:** `Cancel` focused, `Delete agent` as the named danger action.
- **Don't:** "Are you sure? — OK / Cancel" with focus on OK.
- **Consequential, not destructive (ent#610 §3g A9):** `ConfirmDialog`'s `confirmVariant`
  (default `danger`, so every existing dialog is unchanged) takes `primary` for a confirm
  that restates an irreversible but non-destructive consequence — "Mark 28 chats read?" /
  "157 new messages across 28 chats will be marked read. You can't undo this." Cancel keeps
  the initial focus either way: that is `data-destructive`'s job, not the button colour's.
  Pair it with `variant="info"` (an i in a circle, primary ink; ent#610 round 3): a warning
  triangle over a primary confirm reads as a danger the button then contradicts.

### OverflowTabs

The existing `OverflowTabs` component (#1114, `docs/memory/feature-flows/agent-detail-tab-overflow.md`) is the tab primitive — **adopt everywhere**, never a second tab implementation.
**Recipe:** underline style on a 1px bottom border; tab 13.5, padding 9×13; inactive — gray-600 / gray-400, hover to primary ink; active — action-primary text + 2px underline, weight 550. Tabs that don't fit collapse into a **counted** overflow chip ("+3 more" — chrome bg, pill), re-measured on resize.

- **Do:** OverflowTabs with the counted "+N more" menu.
- **Don't:** tabs wrapping to a second row, or silent truncation.

**Fixed-width variant — `fixedWidth` (#2579, amendment to "never truncate").** "Never
truncate" governs the **set**: the strip overflows into a counted menu rather than
dropping or wrapping tabs, and that is unchanged. It does *not* mean every label must be
laid out at its intrinsic width — which for a strip of **unbounded** labels (user and
model text, today only the Workspace chat tabs) means one long title stretches its tab
and pushes every sibling under "N more". Such a strip may opt into `fixedWidth`.

**Recipe:** every tab `FIXED_TAB_WIDTH` (`w-48` / 192px) and `shrink-0`, Main and short
labels included — uniform width is the point, so an ellipsis is a property of the
content, not a jagged strip; the label clamps in a `min-w-0 truncate` span; the full
text rides `title=` on the button **and** on the overflow-menu row, so nothing is
recoverable only by widening the window.

- **Do:** opt in per consumer; keep every width class behind the prop.
- **Don't:** make it the default, couple it to `dense`, or clamp a strip of short fixed
  labels — a tooltip on "Overview" is noise, and a 192px "Files" tab is waste.
- **Watch:** the width class belongs in **both** rows (a mirror that measures narrower
  than the visible row overflows one tab too late), but `shrink-0` and the visible nav's
  `overflow-hidden` belong to the **visible** row only. `inlineCount` starts at
  `+Infinity`, so every tab is inline before the first measurement; a truncating label
  drops the button's min-content to padding, and flex's default shrink would squeeze the
  row for a frame while the `width: max-content` mirror still reports 160.

**Per-tab fields.** A tab is `{ id, label, badge?, signal?, pinned?, hasDraft? }`.
`badge` is the success pill, `signal` the rail's activity dot (`live` ringed /
`updated` plain), `pinned` the bookmark before the label (ent#523's Main), and
`hasDraft` (trinity-enterprise#657) the Draft mark after it. Three rules hold for
every one of them, and each has already been broken once: it renders in the
**mirror row** as well as the visible one (a glyph the visible row draws and the
mirror does not is a tab measured narrower than it draws, i.e. a strip that
overflows one tab too late); it enters the **re-measure key** (`tabsSignature`),
or toggling it repacks nothing; and in the overflow-menu row it gets its **own**
`v-if`, never another arm of the `badge`/`signal` chain (#2794's `v-else` lesson).

**Opt-in counter and tab semantics (ent#610 §3g L1).** Three fields, each off by default
and each rendering the pre-existing DOM byte-for-byte when off:
- `tab.badgeVariant` — `success` (default: the tinted pill) · `urgent` · `primary` ·
  `neutral`. `urgent` and `primary` are **solid white on the 700 tier** (white on
  status-urgent-700 5.18:1, on action-primary-700 7.90:1): a *counter* is solid, a per-row
  *fact* is tinted (the counter-vs-label rule). `neutral` (ent#610 PR A2) is the gray tint
  (gray-700 on gray-100 / gray-300 on gray-750) for a *share* of a count that is no
  event's outcome — the Inbox's per-agent facets, which in success-green read as "done"
  beside the urgent Action count. One class arm per variant, never two colours of a
  property in one string (#2662).
- `tab.badgeLabel` — the tab's `aria-label` when the bare count would be read as
  "Action 21"; the badge is then `aria-hidden`. Neither field changes a tab's width, so
  neither enters `tabsSignature`.
- `tablistLabel` (prop) — the inline tabs render inside a `role="tablist"` of that name,
  each a `role="tab"` with `aria-selected` and a roving tabindex; Arrow Left/Right wrap,
  Home/End jump, and activation is **manual** (arrows move focus; Enter/Space selects).
  The More trigger is not a tab and stays outside the tablist. Off, the wrapper is not
  rendered at all (a functional component returns its slot bare). Flipping the default,
  and retargeting the e2e specs that address tabs as buttons, is #3056.

Guarded by `tests/unit/overflowTabsTablist.mount.spec.js`.

### Data table

**Recipe:** header — chrome bg, mono 10.5 caps tracking .1em, weight 500, tertiary ink, `position: sticky; top: 0` while scrolling · rows ≥40px (padding 10×14), 1px dividers (gray-200 / gray-750), hover row → chrome bg · status cells use BaseBadge · numbers right-aligned, mono 12.5, tabular-nums.
**Bounded viewport (principle 28):** the table scrolls inside a `max-height` + `overflow: auto` container — **the page never grows without limit**; wide tables get a `min-width` and scroll horizontally inside the same container, never the page (principle 7). Below the fold line, state the total: "412 executions · latest 50 shown". Virtualize or paginate past ~200 rows.

- **Do:** bounded container + sticky header + stated total.
- **Don't:** render 5,000 rows into the page and let it scroll for minutes.

### Bounded region — fill the window (#3451)

**Shipped primitive:** `components/BoundedRegion.vue` — the principle-28 viewport for any list, table or feed. A named, focusable `role="region"` (required `label`; `tabindex="0"` so the scroll is reachable from the keyboard) that scrolls on one axis with a reserved gutter. Two sizes: `fill` (default) takes the rest of a flex column from a **0px basis** with a **20rem floor**; `:fill="false"` leaves the cap to the consumer (`max-h-*`). `scrollToTop()` is for a new query. Reference adoption: the four Operations list tabs; the agent's and the Library's Skills tabs (#3448).

**Recipe — the list takes the window's remaining height:** the page root is `min-h-dvh flex flex-col`, and every element between it and the region is a flex column that grows from a 0px basis (`grow basis-0 flex flex-col`); an element that also carries `mx-auto` needs `w-full`, because auto margins in a column flexbox suppress the stretch. The page is then `max(window, chrome + 20rem)` high whatever the item count: below the floor it scrolls by the shortfall, never by the rows.
- **Never `flex-1` in that chain.** Tailwind's `flex-1` is a 0% basis, and a percentage of an auto-height column resolves as the content's height — the list regrows the page (measured: 30,306 px for 300 rows, identically in Chromium, Firefox and WebKit). One block wrapper in the chain does the same, or leaves the list short with a band of empty page below it.
- **Wrap the whole state chain** (loading / failed / empty / rows / Load more) in the region, so a poll that swaps the rows keeps the node and the reader's place (principle 5); a filter change calls `scrollToTop()`, a poll never does.
- **Nothing that toggles on its own stacks above the region** (principle 30). Page scroll anchoring used to absorb a banner appearing above a scrolled reader; it cannot when the scroller's own box moves. Put a selection's bulk actions in the list's fixed-height header row and a live count in an existing fixed row; a failure banner raised by the user's own verb may sit above (principle 18).
- **Positioned on purpose.** The region is `relative`, so it is the containing block of anything absolute inside it. `sr-only` is `position: absolute`: unpositioned, one hidden label per card escaped the box and Chrome counted them in the page's scrollable area (9,976 px in a 900 px window, #3448), while Firefox stayed clean. A popover inside a region now clips: teleport it.
- **A `sticky bottom-0` child stops at the region's padding edge.** A region holding one keeps its bottom padding at zero and insets an element inside, or the list shows through under the dock.
- **Do:** stated total and filters outside the region; Load more as its last child; an inset (`-mx-1 px-1 py-1`) when cards inside carry a ring or shadow.
- **Don't:** a magic `h-[calc(100vh-…px)]` — it breaks the first time a subtitle wraps or a banner appears.

### Empty states

**Recipe:** dashed border-strong (gray-300 / gray-700), radius 8, centered, padding 34×20; 40px icon in a chrome circle (tertiary ink); title 14.5/650; **one line of purpose** (13, tertiary); **exactly one primary action**. The dashed border is the signature that distinguishes "nothing yet" from loading or failed (principle 15).

- **Do:** "No schedules yet — Schedules run this agent automatically on a cron cadence. [New schedule]"
- **Don't:** a blank region, or "No data" with no next action (principle 16).

### Failed states — the third member of the triad (#1926)

**Recipe:** the two shipped primitives are `components/LoadFailed.vue` (a failed
*fetch* — owns the surface where the list would be) and `components/InlineError.vue`
(a failed *verb* — sits next to the control that was pressed). Both name what
happened in user vocabulary, offer the next action, and keep the raw error
(status code, server message) behind a "Technical detail" disclosure
(principle 25). `LoadFailed` shares the centered footprint of the sibling
loading/empty blocks so nothing shifts when the state resolves (principle 4).

**The rule the audit found broken across ten surfaces:** an empty state may only
render once a fetch has **succeeded and returned zero**. `list.length === 0` is
not that condition — before the first response it means *loading*, and after a
rejection it means *failed*. Stores therefore expose a `hasLoaded` flag that
flips only on success (`stores/operatorQueue.js`, `stores/notifications.js`),
and components gate on `hasLoaded` + `error`, never on length alone. Failed must
never borrow the empty state's copy: "No templates found" on a network error
sends the user to create a template when the fix is to retry.

**Verb failures are never console-only.** A `console.error` is invisible — the
row snaps back to its server value and the verb looks like it simply did
nothing. Neither is `alert()` acceptable: it blocks the page and leaves no
record once dismissed. Use `InlineError`, and say what did NOT happen ("Nothing
was changed — try again").

**Watch `Promise.allSettled`:** a bulk helper built on it *resolves* even when
every item failed, so a `try/catch` around it reports success on a total
failure. Inspect the settlement and report the count that did not apply.

### Alerts & toasts

**Alert recipe:** tinted ground per token family (light token-100 bg + token-700 text; dark token-500/16% + token-300), radius 8, padding 12×14, 13.5, 16px stroke icon, bold lead sentence, plain-language body. Errors say what went wrong **and how to fix it** ("Execution failed — exit 137 (out of memory). Raise the agent's memory limit in Settings → Resources."). Warnings carry their action inline.
**Toast recipe:** surface bg + border-strong + shadow-lg, radius 8, padding 10×16. Toasts confirm **completed verbs** and include the fact you'd check next ("Schedule created — next run Mon 09:00 UTC"); auto-dismiss ~5s; **never used for errors** (principle 18) — errors persist until acknowledged. Enforced in `composables/useNotification.js` (#1926): a `type: 'error'` notification does not start the dismiss timer and stays until the user closes it, so every toast host renders a dismiss control for it. A failure that belongs next to a control should not be a toast at all — use `InlineError`/`LoadFailed` above.

**Shipped primitive:** `components/NotificationToast.vue` (#5578) draws the `useNotification` message; mount it, never a copy of its markup. The host passes the notification, listens for `@dismiss`, and sets only the height with a `bottom-*` class. It is drawn in solid status tints, not yet in the recipe's neutral surface; either way the ground is opaque, because the message floats over page text.

### Canvas design kit — the v-html twin (trinity-enterprise#537)

An agent's canvas renders agent-authored `html` / `markdown` through
`v-html`, where no component can mount. The **canvas design kit** is the one
sanctioned exception to primitives-first for that reason, and it is held to the
same values rather than exempted from them: `ck-card` carries BaseCard's
surface / 1px border / radius 8 / padding 16 / shadow-sm; `ck-chip` carries
BaseBadge's pill recipe (11.5/550, token-100 ground + token-700 text light,
token-500/16% + token-300 dark); `ck-kpi` and `ck-table` carry the report
tile's and the bounded data table's tokens (sticky mono-caps header on chrome,
`tabular-nums`, max-height + internal scroll); `ck-callout` is the alert
recipe; `ck-section` the 18/650 section title. Type stays on the six-size
scale and spacing on the 4px grid.

- **Home:** `src/frontend/src/components/canvas/CanvasKit.vue` — an UNSCOPED
  `<style>` whose every selector sits under `.canvas-kit` (Vue scoped CSS
  cannot reach `v-html` children; the prefix is the scope). An SFC, not a
  `.css` file, so the raw-colour ratchet walks it: every colour is a `theme()`
  token with a `.dark .canvas-kit` override and the file ships at zero raw
  colours. The class allowlist is `utils/canvasKit.js::KIT_CLASSES`; the
  sanitiser drops anything else on a canvas (`sanitizeCanvasHtml`).
- **Both themes** through the kit's own custom properties (`--ck-*`), set once
  light and once under `.dark` — never a per-theme hex in a rule.
- **Bounded by construction:** collapse is keyed on the kit's inline size
  (`@container`), never the viewport; inline styles admit only a bounded
  `width` / `max-width`; the `<style>` element is forbidden on every
  sanitised surface (design principle 28 applied to agent markup).
- **Audit:** `/audit-design-system` covers the kit through the scanner (the
  ratchet) and this section (the principles); a `ck-*` rule that introduces a
  literal colour, a viewport media query, or a value off the primitive it
  twins is a regression.

## 6. Motion — the data-loading standard

The app has **two** data-loading treatments, decided by the surface (design session 2026-07; amended by the operator ruling of 2026-09-06, #2540): the **scanline beam + wipe-in reveal is the chart-loading motion** — `StackedBarChart`, `TrendLineChart`, the grid tile charts, metrics panels — and **every other first load is a skeleton placeholder** keyed on "no data yet": pages, panels, lists, message threads. Bespoke per-component spinners do not survive adoption; a skeleton follows the recipe below, never a hand-rolled one.

### Scanline beam — anatomy

- The loading zone renders its chart **track** at low opacity (~.5; dims to ~.15 once loaded).
- The **beam**: an ~18px vertical gradient halo (`transparent → focus-ring color → transparent`) with an ~1.5px glowing core line (status-info color, `box-shadow: 0 0 7px` glow) running full height.

### Phases

1. **Loading** — the beam sweeps the dimmed track left↔right: `1.5s ease-in-out infinite alternate`, travel −8% → 100%. Headline values show the em-dash (`—`).
2. **Arrival** — one final left→right pass: `550ms linear` (−8% → 102%, beam fades out over the last ~8%), while the chart content is **wiped in behind it** via a synchronized `clip-path: inset(0 100% 0 0) → inset(0 0 0 0)` animation of the same 550ms. Headline values flip from `—` to real numbers at reveal.
3. **Loaded** — chart at full opacity, track dimmed to ~.15, beam gone.

CSS-only: one beam element per zone + two keyframe animations. No JS animation loop.

**Shipped primitive (trinity-enterprise#245):** `src/frontend/src/components/ScanlineReveal.vue`
(phase rules in the pure, unit-tested `utils/scanlinePhase.js`). Wrap the zone, pass
`:loading` ("no data yet") and `:reveal` (false for an error/empty terminal — those snap,
never celebrate); swap loading/loaded content inside the SLOT of one persistent instance
(sibling `v-if` branches remount it and the reveal never plays); the consumer sizes the
zone. During the arrival pass the track is wiped OUT behind the beam (complementary
`clip-path`), so revealed pixels sit on their final background from the first frame — no
end-of-pass background snap. Theme via `--scan-core`/`--scan-track` overrides (the Grid
rides `--gv-*`). Reference adoption: the Grid `AgentTile.vue` chart zones and the
Executions info tile's chart zone (ent#449, via the chassis opt-in `owns-loading` — a tile
may own its LOADING face inside `InfoTile`'s slot; the chassis keeps `error`/`empty`). The
Workspace's stage, thread and briefing adopted it under #2163 and were moved back to
skeletons by #2540 — a conversation is not a chart. Adopting a further CHART surface = the
ent#253 pass; adopting it on a page, list or thread is a violation, and
`tests/unit/portalLoadingTreatment.spec.js` pins the importer set as an allowlist so a new
non-chart adoption fails CI (the two pre-ruling holdovers, `LibrarySkillsSection` and
`onboarding/FinishSetupCard` — the latter since deleted, replaced by the ent#581 first-run
overlay `onboarding/FirstRunOverlay.vue` — were swept to skeletons by #1921, so the
holdover list is empty).

**The one chart that owns its loading face (trinity-enterprise#968, operator ruling
2026-10-22).** The Workspace agent band's activity chart is a waveform signature
(`components/portal/ActivityWave.vue`, geometry in `utils/activityWave.js`): four rounded
beats per day mirrored on the centre line, each a clipped pill of that day's sources, the
seams softened by a vertical blur. A beam wiping that in reads as a loading bar over a
signature, so this chart — and only this chart — renders its own loading face: the resting
beats breathe as a slow travelling wave (CSS `scaleY`, staggered per beat) while an indigo
glint sweeps across them (one SMIL gradient translate), and on arrival each beat grows out
of the centre line left to right with slight overshoot (~1.5s end to end). What makes it an
exception rather than a precedent: the PHASES are still `utils/scanlinePhase.js`'s — a
cache-hit mount lands straight in `loaded` and never animates (the band is rebuilt on every
chat-tab switch with its numbers in hand), a background refresh never re-enters `loading`,
an empty week snaps (`reveal=false`) rather than celebrates, and `prefers-reduced-motion`
stills the breathing, drops the SMIL glint and skips the reveal. Only the fallback timer
differs (`WAVE_REVEAL_FALLBACK_MS`, 1.6s, since 700ms would cut the reveal mid-flight).
The allowlist in `tests/unit/portalLoadingTreatment.spec.js` no longer lists the band; a
second chart wanting its own face is a new ruling, not a copy of this one.

`content-class` (#2163) is the consumer's hook on the primitive's OWN content wrapper —
`.scan-content` is child-owned DOM and `:deep()` is forbidden here, so a zone whose
loaded content must FILL the zone (a full-height flex column, rather than be measured by
it) had no way to say so. Default `''`; sizing the ZONE stays the consumer's job either
way. Note `announce` puts `role="status"` on the zone ROOT, which is an implicit
aria-live region — never pass it for a zone wrapping content that keeps changing (a
transcript, a composer), or every update is re-announced in full.

### Skeleton placeholder — pages, panels, lists, threads (#2540)

The non-chart first load. Two sanctioned forms: `components/SkeletonLoader.vue` (generic
stacked rows / node placeholders — the Dashboard's) and a **content-shaped** placeholder
that mirrors the loaded surface's own footprint (the #2159 sidebar rows, `PortalAgentPage`'s
section blocks, the Workspace's `components/portal/PortalSkeleton.vue` — stage / thread /
briefing). Either way the recipe is:

- pulse blocks in the two chrome fills — `bg-gray-100 dark:bg-gray-800/60` for content,
  `bg-gray-200 dark:bg-gray-800` for heavier "heading" bars — with
  `animate-pulse motion-reduce:animate-none` (a static placeholder under reduced motion);
- `aria-busy="true"` on the placeholder root and ONE `sr-only` "Loading…" line;
- keyed on a **verdict** — `hasLoaded`, `state === 'loading'`, `!historyLoaded` — never a
  fetch-in-flight flag, and never a bare `<x>.loading` path (the #1927 ratchet counts that
  spelling as a bare gate, so `stage.loading` as a `v-if` is a regression even when the
  value is a verdict);
- the same footprint as the loaded state, owned by a wrapper BOTH faces sit inside
  (principle 4) — a stage-shaped placeholder draws the frame the common terminal takes
  (header, thread, composer);
- the placeholder is the FIRST arm of the branch chain, so no terminal arm can render under
  it (the ent#253 lesson holds for skeletons as much as for the beam).

### Rules (all mandatory)

- **Keyed off store state** (`loading → loaded`), **never a timer**. Cache hits resolve instantly and **skip the animation entirely** — no forced beam pass on instant data.
- **Loading means "no data yet", never "fetch in flight".** A surface that already has data is not loading.
- **First load animates; scheduled background refresh is invisible** — stale-while-revalidate: values swap in place, no skeleton re-flash, no spinner, no layout shift, no scroll reset. A refresh either looks deliberate (first load) or isn't noticed at all.
- **No layout shift** at any phase: the zone keeps one fixed footprint through loading → reveal → loaded (principle 4).
- **`prefers-reduced-motion: reduce`** → no beam, no wipe: static placeholder, instant reveal.
- **A failing refresh is honest** (principle 15): never present stale data as fresh — "Refresh failed — showing data from 10:42 · Retry".
- **A failed request never becomes a statement about the subject** (ent#253, the #1926 class one layer down). The three surfaces that pass swept — `MetricsPanel`, `DashboardPanel`, `ObservabilityPanel` — each answered a failed poll by *overwriting* their data with a synthetic "this agent has no metrics / no dashboard / the collector is unavailable", so one transient 502 rewrote a working agent as a misconfigured one and the real values were gone until the next success. The rule: on a refresh failure **keep the data, set an error, raise the stale banner**; the empty state stays reserved for a fetch that succeeded and returned nothing. A `catch` that assigns the data ref is the smell.
- **The gate is auditable, so audit before sweeping**: `scan-loading-gates.mjs` finds bare `v-if="loading"` gates, but a compliant-looking gate can still re-flash (the flag is set by the polled fetch) and a *bare-looking* one can be harmless (the flag is only ever set on mount). ent#253's inventory of all 31 interval-refreshed files — with the verdict and the evidence for each — is the audit comment on trinity-enterprise#253; extend it rather than re-deriving it. **Record consumer-reachability in the same pass**: `grep setInterval` finds code that polls, not surfaces a user can reach, and ent#253 found two of its three flagged panels (`MetricsPanel`, `ObservabilityPanel`) mounted by nothing at all — a defect worth fixing in code but not a live symptom, and the difference decides how loudly it is reported.
- The 16px in-flight spinner inside BaseButton is *action feedback*, not data loading — it is the one sanctioned spinner, and it lives only inside a pressed control.

## 7. UI Construction Principles

The behavioral half of the standard (the visual half is §1–6). Confirmed in the design session, 2026-07. Mechanically checkable principles are enforced by the validation tooling (§9); the rest are review criteria.

### A. Defaults & configuration

1. Every setting and field ships a working default; the zero-input path runs; defaults are safe for security.
2. Anything runtime-changeable belongs on a Settings surface; `.env` is bootstrap only.
3. Forms open pre-filled, never blank — the user edits a working proposal.

### B. Layout stability — no jumpy UI

4. Reserve space: loading, loaded, empty, and failed states share one footprint; nothing shifts when content arrives (#1266).
5. State changes preserve user context — scroll position, selection, focus, and expansion survive updates.
6. Dimensions never oscillate as async data trickles in — size to the stable state.
7. Panels flex to available width; no overlap at narrow widths; wide content scrolls in its own container, never the page.
8. Scrolling is axis-locked — one axis at a time.
29. **Recommendation, verified by eye: enabling something should not shove the rest of the panel (#954, #1563, #1939, #2640).** A user-driven state change — a toggle switched on, a checkbox that reveals dependent fields, a mode that swaps a column, a tab switch — deserves the same care as data arrival (principle 4), but this is guidance, not a hard rule: some reveals are genuinely better as an instant snap, and the judgement is the reviewer's. Preferred shapes, chosen by size: a **reserved footprint** for small dependents (the block already occupies its space, disabled or dimmed, and enabling fills it in place — the natural default for settings forms), or a **height/flex transition** for a whole section or column (150–300ms ease-out, `motion-reduce:transition-none`, via `<Transition>` or an animatable property such as `grid-template-rows` / `flex-grow`) rather than a bare `v-if` that lands the new layout in one paint. Aim for: the activated control stays under the pointer, new content opens below or beside its trigger rather than above it, and what the user was reading stays in view. A swap that must remount should let the leaving element finish before the entering one takes its width — a mid-transition third column is a worse jump than the one being fixed (#2647). **No scanner can see this** — it is confirmed only by a human toggling the control in the browser, in both themes, and watching what moves; record that you did in the PR.
30. **The primary surface sits at a fixed vertical position; nothing of variable cardinality stacks above it (trinity-enterprise#724).** A strip whose height depends on how many items it holds — a wrapping chip/pill row, a pile of banners, a toolbar that reflows to a second line — pushes the main content down by a different amount on every instance: another agent, a longer list, a narrower viewport, and the thing the user came to read starts somewhere new and has to be re-found. The Canvas tab's selector was the case: one chip per canvas, wrapping, above the canvas itself, so the canvas body began four rows lower on an agent with four canvases than on one with one. Chrome above the primary surface has a **fixed height**. A variable-cardinality set collapses into a fixed-height control — a `BaseSelect` for "pick one of N", a single row with a counted overflow menu (principle 10) for "act on any of N" — and a conditional row either reserves its footprint or opens **below or beside** the content, never above it. Principle 29 checks what moves across clicks; this checks what moves across instances: open the surface with a small set and a large set, and the primary content's top edge is at the same y in both.

### C. Density & progressive disclosure

9. Overflowing tabs collapse into a "More ▾" menu, re-measured on resize (OverflowTabs, #1114) — adopt everywhere.
10. The same rule holds for any overflowable strip (toolbars, chip rows, action rows): a counted overflow menu, never truncation.
11. One primary action per view; every other action demotes to secondary, ghost, or the overflow menu.

### D. Data loading & refresh

12. Two loading treatments, decided by the surface (design session 2026-07; amended 2026-09-06, #2540): the scanline beam + wipe-in reveal on **chart** surfaces only; a skeleton placeholder keyed on "no data yet" on every other first load — pages, panels, lists, threads. No bespoke spinners; no scanline over a non-chart surface. One named exception (operator ruling 2026-10-22, trinity-enterprise#968): the Workspace agent band's activity wave owns its loading face — resting beats breathing under a glint, then growing in — under the scanline's own phase rules; it is a signature, not a spinner, and it is the only chart so exempted.
13. First load animates; background refresh is invisible — stale-while-revalidate, in-place swap.
14. Loading means "no data yet", never "fetch in flight"; cache hits skip the animation; reduced motion is honored.

### E. Honest state & feedback

15. Loading ≠ empty ≠ failed ≠ partial — visually distinct, never optimistic success (#1266).
16. No dead ends: every empty state names the surface's purpose and the next action.
17. Validation errors are named and actionable, with an example of valid input; pre-validate client-side wherever the rule is known (#925).
18. Every verb acknowledges within ~100ms (pressed/in-flight state) and confirms completion — a toast for completed verbs, never for errors.
19. Destructive actions use a named verb, restate the consequence, and focus the safe action first.
20. Color via semantic tokens only; shared primitives; both themes first-class (#1430).
21. Frontend invariants hold: domain-scoped stores, a single API client; loading flags live in stores, not components.
22. Times carry honest context — relative for recency, absolute with timezone on hover or detail (see `docs/TIMEZONE_HANDLING.md`).
23. Keyboard baseline: visible focus everywhere, Esc closes overlays, modals trap focus, tab order matches visual order. Handlers are armed at mount, above every `await` — never behind fetched data. A surface that renders as interactive must already be interactive; this is the input-side twin of #15's honest-state rule for output. (#2200: the Dashboard `/` hotkey registered after `await Promise.allSettled([...5 fetches])` while the fleet painted on `fetchAgents()` alone, so keystrokes were silently dropped for an unbounded window. Guarded by `src/frontend/tests/unit/mountListenerOrdering.spec.js`.)
24. Identity is encoded in form as well as color — classes and states are distinguishable by shape or icon, never by hue alone.
25. Meaningful errors everywhere: every failure surface says what happened, what it means, and what to do — in user vocabulary; stack traces and HTTP codes go behind a details disclosure, never the headline.
26. Expectation setting: non-instant actions state what will happen and roughly how long; multi-step operations show staged progress; say where the result will appear.
27. Post-action next steps: after a completed action, offer the natural next move via static per-flow sequencing. (An adaptive, system-wide suggestion tier is deliberately deferred.) The per-agent, per-viewer suggestions list (ent#465, `PortalSuggestions.vue`) is not that tier — it is computed from state, not triggered by the action just taken — but it owns the dismissal model that tier should reuse (`workspace_suggestion_feedback.surface`).
28. Unbounded data is contained: any surface that can render a large or unbounded set (tables, logs, activity streams, execution lists) gets a bounded viewport — max-height with internal scroll, pagination, or virtualization — and never grows the page itself without limit. Sticky headers stay visible while scrolling; the surface states the total ("412 executions · latest 50 shown") so what's beyond the fold is known, not hidden. Companion of 7 (horizontal) and 4 (stable footprint).

## 8. Do / don't — the shape of a violation

The recurring failure modes, in one place:

| Don't | Do |
|---|---|
| `bg-emerald-500` | `bg-status-success-500` |
| Hand-rolled `<button class="…">` | `BaseButton` |
| `dark:text-gray-500` on meta text | `dark:text-gray-300` (secondary) or `-400` (tertiary) |
| A new skeleton/spinner for a loading chart | The scanline primitive, keyed off store state |
| A scanline beam over a page, list or thread | A skeleton placeholder keyed on `hasLoaded` (§6, #2540) |
| A second chart with its own bespoke loading motion | The scanline primitive — the Workspace band's wave is a named exception (§6, trinity-enterprise#968), not a pattern |
| A "Loading…" line or an `animate-spin` on a page | The skeleton recipe (§6), keyed on a verdict |
| Skeleton re-flash on a 30s poll | Stale-while-revalidate, in-place swap |
| A toggle whose `v-if` pops a block open and shoves the form below it, unreviewed | Prefer a reserved footprint or a height transition; either way, a human toggles it and watches what moves (principle 29, a recommendation) |
| Tabs wrapping to two rows | OverflowTabs with "+N more" |
| A wrapping chip/pill strip (or banner pile) above the main content, its height set by how many items there are | A fixed-height control — a `BaseSelect` for pick-one, a single row with a counted overflow menu for act-on-any — so the main content's top edge is the same for 1 item and 40 (principle 30) |
| A table that grows the page unbounded | Bounded viewport + sticky header + stated total |
| Red border as the whole error | Named error + fix + example |
| "Are you sure? OK" | Named verb + consequence + safe-action focus |

## 9. Enforcement

Five layers keep the standard true:

1. **The token ratchet.** `src/frontend/scripts/check-design-tokens.mjs` (`npm run check:tokens`, wired into the frontend build workflow) validates token→palette aliasing and resolvable references, extended with a **raw-color ratchet**: a checked-in baseline (`raw-color-baseline.json`, per-file raw-palette counts) that **only shrinks**. CI fails when any file exceeds its baseline; migrating a file lowers its entry. New code starts at a baseline of zero raw colors — there is no legal way to add one.
2. **The component reference page.** The living catalog renders every primitive and pattern from this document in both themes. It is re-rendered from the real primitives once they exist, so page, code, and doc cannot drift apart. When reviewing UI, compare against the page.
3. **The review checklist.** Every frontend PR is checked against the builder contract's self-check (the condensed companion of this document); the validation playbook sweeps the frontend for the mechanically checkable principles — raw palette, hand-rolled primitives, off-scale spacing, unbounded surfaces — always reading rules from this document and the token file, never from a hardcoded copy. Findings are named and actionable: file, violation, suggested token or primitive.
4. **The loading-gate ratchet (#1927).** `src/frontend/scripts/scan-loading-gates.mjs` counts, per `.vue` file, the bare `v-if`/`v-else-if` gates whose whole expression is a loading flag (`loading`, `loading.queue`, `executionsLoading`, …) — the p13/p14 violation class (#1634, #1926, #1927): such a gate swaps rendered data for a spinner on every background poll. `loading-gate-baseline.json` freezes today's per-file counts and `tests/unit/loadingGateRatchet.spec.js` (part of `npm run test:unit`) fails when any file's count grows, when a new file gains one, or when an entry is stale (a fixed file must lower its entry — `node scripts/scan-loading-gates.mjs src --baseline loading-gate-baseline.json`). The sanctioned shape is `utils/loadingState.js::viewState({ loading, hasLoaded, error, count })` → `loading | failed | empty | ready` + `stale`, with the stale-refresh banner (`InlineError retryable`, copy from `staleBannerMessage`) rendered as a **sibling before** the chain. Freeze, then pay down: the baseline is the sweep's worklist, not its permission slip.
5. **The source-text ratchet (#2918).** `src/frontend/scripts/scan-source-text-specs.mjs` counts, per spec under `tests/unit/`, the source-text reads of `components/`/`views/` SFCs (a non-import `.vue` literal in a spec that calls `readFileSync`) — the class where a fleet-delete confirmation's `canRemove` (#2756) and a modal's Esc/focus-trap contract (#2778) shipped with regex-only coverage that an inverted predicate passes byte-identically, each justified by the false belief that this vitest cannot mount. `source-text-baseline.json` freezes today's per-spec counts and `tests/unit/sourceTextRatchet.spec.js` (part of `npm run test:unit`) fails when a spec's count grows, when a **new** spec reads SFC source without a `@source-text-pin: <reason>` marker in its docblock (the reviewable escape for an AST-shaped call-site guard or a parity table), or when an entry is stale. The failure message names the harness at the decision point — `// @vitest-environment jsdom` + `@vue/test-utils`, precedent `portalThemeSwitch.spec.js` — because the capability was never the gap; its discoverability was.
