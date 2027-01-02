# Trinity Frontend Builder Contract

Load this before writing any code under `src/frontend/`. It is the condensed, binding form of `docs/memory/design-system.md` — read that for recipes and rationale; on conflict, the full doc wins. Tokens live in `src/frontend/tailwind.config.js`.

## Color — token-only

- Use semantic tokens for every color: `status-*` (result of an event), `state-*` (operating mode), `brand-*` (third-party identity), `accent-*` (decoration), `action-*` (interaction). Everything else is gray.
- Never write a raw Tailwind palette class (`bg-green-500`, `text-red-600`) or a hex. `tests/unit/rawColorRatchet.spec.js` ratchets per-file counts down and holds a file with no baseline entry to **zero** non-gray palette classes — new code must be at zero, and that half is now machine-checked rather than prose (#2605).
- Workhorse shades: 500/600 solids; 100 tinted grounds (light); 700 text-on-tint (light); 500/16% grounds + 300 text (dark); 400–500 solid accents (dark).
- `gray-750` (#2a303c) is the custom dark chrome/border shade — use it, don't approximate it.
- **Never put two utilities of the same CSS property in one class string and rely on which Tailwind emits last (#2662).** The class attribute's order is not the stylesheet's order, and the stylesheet's order is a per-plugin implementation detail — `.border-transparent` is emitted after `.border-gray-300` but `.bg-transparent` before `.bg-white`, so one visual pair can resolve in opposite directions. Put state-dependent colour on **mutually exclusive arms** (`:class="cond ? 'a' : 'b'"`) and leave the property out of the static class. A variant chain also buys specificity: `dark:hover:bg-*` compiles to `:hover:is(.dark *)` and ties an unvariated `disabled:hover:*`, so a reset that must hold in both themes is spelled in both arms. Three occurrences in #2662; every one was green under `test:unit`, `check:tokens` and the ratchet, because all three read the class string, not the cascade. Only `getComputedStyle` off a live render — in **both** themes — can see it.

## Themes — both first-class

- `darkMode: 'class'`. Build and verify light AND dark for everything. No per-theme hardcoded color inside a component — theming lives in the token layer.
- Surfaces: ground gray-50/gray-900 · surface white/gray-800 · chrome gray-100/gray-750 · field white/gray-900 · border gray-200/gray-750 · border-strong gray-300/gray-700.
- Dark ink ladder: primary gray-100 · secondary gray-300 · tertiary gray-400. **gray-500 is the floor** — disabled/decoration only, never meta text (gray-500 measures 3.04:1 on gray-800 and 2.13:1 on gray-700; gray-400 is 5.78:1 on gray-800, 6.99 on gray-900, 5.21 on gray-750).
- Light ink: primary gray-900 · secondary gray-600 · tertiary gray-500. **gray-400 is not text** — 2.54:1 on white.
- **Tertiary ink is for surface and ground, not for chrome (#2201).** Measured: light tertiary gray-500 is 4.83:1 on white and 4.63 on gray-50, but **4.39 on gray-100** — below AA; dark tertiary gray-400 is 5.78/6.99/5.21 on gray-800/900/750 but **4.06 on gray-700**. On a chrome fill, step up one tier (gray-600 light / gray-300 dark). Numbers are checked, not remembered: `tests/unit/contrast.spec.js` drives `tests/unit/helpers/contrast.js` over the real palette and fails if a prescribed pairing drops below AA.
- **Status/state text is the 700 tier in light and the 400 tier in dark (#2201).** The 600 tier fails AA on a light surface for every warm family — success 3.30, warning 2.94, autonomous 3.19, urgent 3.56 — while the cool ones pass, so the rule is stated per tier rather than per family. The 500 tier is a solid/decoration shade and is never text on a light surface (success 2.28).
- **White ink needs a 600–700 ground, never a 500 solid (#2201).** White on urgent-500 is 2.80:1 and on danger-500 3.76:1; the Operations count badge uses urgent-700 (5.18) and danger-600 (4.83).
- A page's rendered contrast is ratcheted: `e2e/contrast-ratchet.spec.js` counts distinct failing text treatments per page and theme against `e2e/contrast-baseline.json` and fails when a count grows; a page with no entry is held to zero. The remaining debt is a long tail of `text-gray-400` written with no `dark:` half — fixing those needs a semantic ink token, because adding the missing half at ~1,500 sites would grow the raw-colour ratchet by ~1,500 raw classes. The two guards pull against each other; the migration is the way out, not a baseline bump.
- Interactive accent: action-primary-600 light / 500 dark; hover 700 / 400; focus ring 500@40% / 400@42%.

## Primitives first

- Compose `BaseButton`, `BaseInput`, `BaseSelect`, `BaseToggle`, `BaseTextarea`, `BaseBadge`, `BaseCard`, the modal shell (`BaseModal` — Esc, focus trap, focus return and a shared ref-counted scroll lock; `ConfirmDialog` is the confirm recipe on top of it), `OverflowTabs`, `BoundedRegion` (the bounded viewport — a list that fills the window from a 0px basis, never `flex-1`), the bounded data table, `NotificationToast` (the floating message of `useNotification`), and the failed-state pair `LoadFailed` (failed fetch) / `InlineError` (failed verb). Never hand-roll a lookalike — identical pixels from a class string is still a defect.
- BaseButton: 4 variants (primary/secondary/danger/ghost) × 2 sizes (md 13.5 pad 7×14 · sm 12.5 pad 4×10), radius 6px. Disabled = opacity .45. In-flight = 16px spinner + progressive label. Focus ring on all variants.
- BaseInput/BaseSelect: field bg, border-strong, radius 6px, pad 8×11; focus = accent border + 3px ring; errors name the problem, the fix, and an example — never a bare red border.
- BaseSelect: 2 variants — `field` (default, the recipe above) and `ghost` (#2662: borderless, transparent, content-width, 44px tall, hover tints the ground only). `field` takes `size="sm"` (trinity-enterprise#754): BaseButton sm's box (12.5 ink, padding 4×10, 12px chevron) for a select inside a card row; `ghost` takes no size. Use `ghost` where a select is a lightweight preference beside content rather than a field in a form; a form keeps `field`. Reach for the variant, never a hand-rolled select in chat chrome. `ghost` flips the chevron up while the picker is open via `:open` (#2662) — the app's chevron idiom, which selects were excluded from only because a native picker cannot report its state; `field` deliberately does not, that being a change to Settings surfaces #2662 does not own. The selector is `[&:open~svg]` — a GENERAL sibling, so the chevron must FOLLOW the select as a sibling; an element between the two is harmless. What kills it silently is wrapping the svg, or moving it above the select.
- BaseSegmented (trinity-enterprise#957): the one-of-a-few view switch (List | Board) — a radiogroup with a roving tabindex, 12.5 ink, action tint on the chosen segment. For how the same content is shown; a form field stays a BaseSelect, sections stay OverflowTabs.
- BaseTextarea: min-height 84px, `resize: vertical` only, mono variant for prompts/config, same focus/error as inputs.
- BaseBadge: pill, 11.5/550 (`size="sm"`, trinity-enterprise#754: 11/550, padding 1.5×7, for a card's small fact chip); light token-100 bg + token-700 text; dark token-500/16% + token-300; one fact per badge.
- BaseCard: surface bg, 1px border, radius 8px, padding 16, shadow-sm — the only surface recipe.
- Agent-authored `v-html` on a canvas cannot mount a primitive: it uses the **canvas design kit** (`components/canvas/CanvasKit.vue`, classes in `utils/canvasKit.js`) — the v-html twin held to the same token values, unscoped under `.canvas-kit`, `theme()` colours only, `@container` collapse, never a viewport query (ent#537).
- Modal: overlay gray-950/55%, 400px card radius 10 shadow-lg; Esc + click-outside close; focus trapped, **initial focus on the safe action**; destructive confirms restate the consequence.
- Tabs: `OverflowTabs` everywhere — counted "+N more" overflow, re-measured on resize; never wrap or truncate. **Amendment (#2579):** that rule governs the *strip* — it overflows into a counted menu, it never drops or wraps tabs. A strip whose labels are unbounded user or model text (today only the Workspace chat tabs) may opt into `fixedWidth`, where every tab is one width and the *label* clamps with an ellipsis, carrying the full text on hover and in the menu. Opt-in only: a strip of short fixed labels stays intrinsic.
- Tables: sticky mono-caps header on chrome, bounded viewport (max-height + internal scroll), tabular-nums right-aligned numbers, stated total ("412 · latest 50 shown"); virtualize/paginate past ~200 rows.

## Type, spacing, radius

- Six type sizes only: 24/700 page title · 18/650 section · 14/550 label · 14/400 body · 12.5 meta · 11 mono caps overline. System-ui stack; `tabular-nums` on all data numbers; mono for machine text.
- 4px grid, five steps: 4 tight · 8 related · 12 grouped · 16 card padding · 24 section.
- Radii: 6px controls · 8–10px surfaces · pills only for badges/toggles/avatars.

## Data loading & motion

- Two loading treatments, decided by the surface (#2540). **Charts** — the scanline beam (gradient halo + ~1.5px glowing core) sweeping a dimmed track at 1.5s ease-in-out alternate; on arrival, one 550ms linear pass wipes the content in behind it via `clip-path`; values flip from `—`. CSS-only. **Use `ScanlineReveal.vue`** (ent#245) — one persistent instance, content swapped in its slot, `:reveal="false"` for error/empty terminals. One named exception (trinity-enterprise#968): the Workspace agent band's activity wave (`portal/ActivityWave.vue`) owns its loading face under the same phase rules; no other chart does. **Everything else** — pages, panels, lists, message threads — a skeleton placeholder: pulse blocks in the chrome fills, `animate-pulse motion-reduce:animate-none`, `aria-busy` + one `sr-only` line, the loaded surface's own footprint (`SkeletonLoader.vue`, or content-shaped like `portal/PortalSkeleton.vue`), the first arm of the branch chain.
- Key the animation off store state (`loading → loaded`), never a timer. Cache hits skip it entirely.
- Loading means "no data yet", never "fetch in flight".
- First load animates; **scheduled background refresh is invisible**: stale-while-revalidate, in-place value swap, no skeleton re-flash, no spinner, no layout shift, no scroll reset.
- A **failed** refresh keeps the data on screen and raises the stale banner (ent#253). Never overwrite the data with a synthetic empty payload in a `catch` — that turns "the request failed" into "this agent has none", which is a different and much worse claim.
- `prefers-reduced-motion: reduce` → static placeholder, instant reveal.
- No bespoke spinners, and no scanline over a non-chart surface; a skeleton follows the recipe above. The only sanctioned spinner is the 16px in-flight indicator inside BaseButton.

## Principles — one line each

Defaults:
1. Every field ships a working default; the zero-input path runs; defaults are security-safe.
2. Runtime-changeable settings live on a Settings surface; `.env` is bootstrap only.
3. Forms open pre-filled — the user edits a working proposal, never a blank.

Layout stability:
4. Loading/loaded/empty/failed share one footprint; nothing shifts on arrival.
5. Updates preserve scroll, selection, focus, and expansion.
6. Dimensions never oscillate as async data trickles in — size to the stable state.
7. Panels flex to width; no overlap when narrow; wide content scrolls in its own container, never the page.
8. Scrolling is axis-locked — one axis at a time.
29. Recommendation, not a hard rule: enabling something should not shove the rest of the panel. Prefer a reserved footprint (small dependents: disabled in place) or a height/flex transition (section/column: 150–300ms, `motion-reduce:transition-none`) over a bare `v-if` snap; aim for the trigger staying under the pointer, new content opening below or beside it, and what the user was reading staying in view. No scanner sees this — a human toggles it in the browser and watches (#954, #1563, #1939, #2640).
30. Nothing of variable cardinality stacks above the primary surface — a wrapping chip row or banner pile moves the main content to a different y per instance (trinity-enterprise#724). Collapse it into a fixed-height control (a select for pick-one, a single row with a counted overflow menu for act-on-any) or open it below/beside the content; the content's top edge is the same for 1 item and 40.

Density:
9. Overflowing tabs collapse into a counted "More ▾" menu (OverflowTabs) — everywhere.
10. Any overflowable strip (toolbars, chips, actions) gets a counted overflow menu, not truncation — the SET is never truncated. An individual label may still clamp inside a fixed-width tab when the labels are unbounded text (#2579), provided the full text is recoverable on hover and in the menu.
11. One primary action per view; the rest demote to secondary/ghost/overflow.

Data loading:
12. Scanline on chart surfaces only; a skeleton placeholder keyed on "no data yet" everywhere else; no bespoke spinners (#2540). The Workspace band's activity wave is the one named exception (trinity-enterprise#968).
13. First load animates; background refresh is invisible.
14. Loading = "no data yet"; cache hits skip animation; reduced motion honored.

Honest state:
15. Loading ≠ empty ≠ failed ≠ partial — visually distinct, never optimistic success. An empty state requires a fetch that **succeeded and returned zero** (`store.hasLoaded`), never `list.length === 0`; a failed fetch renders `LoadFailed`, never the empty copy (#1926).
16. No dead ends: empty states name the purpose and the next action.
17. Validation errors are named, actionable, with an example; pre-validate client-side where known.
18. Verbs acknowledge in ~100ms and confirm completion; toasts for completed verbs, never errors. A failed verb surfaces an `InlineError` next to its control and persists until dismissed — never `console.error` alone, never `alert()` (#1926).
19. Destructive actions: named verb, restated consequence, safe action focused first.
22. Times are honest: relative for recency, absolute + timezone on hover/detail.
23. Keyboard baseline: visible focus, Esc closes overlays, modal focus trap, tab order = visual order — and handlers are armed at mount, above every `await`, never behind fetched data. A surface that renders as interactive must already be interactive: the input-side twin of #15 (#2200).
24. Encode identity in shape/icon as well as color — never hue alone.
25. Errors say what happened, what it means, what to do — user vocabulary; codes/traces behind a disclosure.
26. Set expectations: non-instant actions say what happens, how long, and where the result appears.
27. After a completed action, offer the natural next step.
28. Unbounded data is contained: bounded viewport, sticky header, stated total — the page never grows without limit.

Consistency:
20. Tokens only; primitives only; both themes always.
21. Domain-scoped stores; single API client; loading flags live in stores, not components.

## Testing a component — the harness mounts (#2918)

- `src/frontend/vitest.config.js` runs `environment: 'node'` by **default**, but it carries `plugins: [vue()]`, `jsdom` and `@vue/test-utils` precisely so a spec can opt in **per file**: put `// @vitest-environment jsdom` on line 1, `import { mount } from '@vue/test-utils'`, mount the SFC, and assert on the rendered DOM, emitted events and store calls. Copy `tests/unit/portalThemeSwitch.spec.js` (theme switch → store → `<html class>`) or `portalComposerDraft.spec.js`. The belief that "this repo's vitest cannot mount" is false and is what routed a fleet-delete confirmation (#2756) and a modal's Esc/focus-trap contract (#2778) into regex-only coverage.
- **A regex over the component's source is not a test of the component.** `readFileSync(...Panel.vue)` + `toContain('canRemove')` proves the predicate was *written*; `||` for `&&` and an inverted `toggle()` pass it byte-identically. It is acceptable for a spelling pin or an AST-shaped call-site guard, and **not** acceptable as the only coverage for a predicate that gates a destructive action, a keyboard contract, or a store write. `tests/unit/sourceTextRatchet.spec.js` enforces the direction: per-spec counts of source-text reads of `components/`/`views/` SFCs are frozen in `src/frontend/source-text-baseline.json` and may only shrink; a **new** spec is held to zero unless its docblock says why a mount cannot prove what it pins (`// @source-text-pin: <reason>`). Regenerate after paying one down: `node src/frontend/scripts/scan-source-text-specs.mjs src/frontend --baseline src/frontend/source-text-baseline.json`.

## PR self-check

Before requesting review, verify:

- [ ] Zero raw palette classes or hexes — semantic tokens only (`npm run check:tokens` passes; baseline not grown — enforced by `tests/unit/rawColorRatchet.spec.js` under `npm run test:unit`, #2605). A deliberate increase is re-frozen in its OWN commit with the growth named, never absorbed into a feature diff: `node src/frontend/scripts/scan-raw-colors.mjs src/frontend --baseline src/frontend/raw-color-baseline.json`
- [ ] Every button/input/select/toggle/textarea/badge/card/modal/tab/table is a Base* primitive, not hand-rolled
- [ ] Verified in light AND dark; dark meta text is gray-300/400, never gray-500
- [ ] Spacing on the 4px grid; radii 6px controls / 8–10px surfaces; type within the six-size scale
- [ ] Loading/empty/failed states all exist, visually distinct, sharing one footprint — no layout shift on arrival; the empty branch gates on a succeeded fetch (`hasLoaded`), not on list length
- [ ] Nothing above the primary surface changes height with item count — a variable-cardinality set is a fixed-height control (select / single row + counted overflow), and the content's top edge is the same with 1 item and 40 (principle 30)
- [ ] Every toggle, checkbox, or mode switch that reveals or hides content was exercised by a human in the browser, in both themes, watching what moves — a reserved footprint or a transition is the recommendation (principle 29), a snap is acceptable when judged so, and the PR says it was looked at
- [ ] Every action failure has a user-visible home (`InlineError` near the control); no `console.error`-only catch, no `alert()`, and `Promise.allSettled` bulk helpers report their rejected count
- [ ] Data loading uses the scanline primitive on chart surfaces and a skeleton placeholder on every other first load, keyed off store state; background refresh is invisible (no re-flash, no scroll reset) — no bare `v-if="loading"` gate on a data surface: gate on "no data yet" (`utils/loadingState.js::viewState`), stale refresh = sibling `InlineError` banner; `tests/unit/loadingGateRatchet.spec.js` fails if a file's bare-gate count grows (#1927)
- [ ] `prefers-reduced-motion` handled on any animation touched
- [ ] Empty states name purpose + one next action; errors name problem + fix + example
- [ ] Keyboard pass: visible focus, Esc, focus trap, logical tab order
- [ ] Unbounded sets bounded (internal scroll/pagination/virtualization) with the total stated
- [ ] One primary action on the view; destructive flows restate consequence with safe-action focus
- [ ] Numbers use `tabular-nums`; times show relative + absolute-on-hover
- [ ] Every predicate that gates a destructive verb, a keyboard contract, or a store write is proven by a test that **mounts** the component (`// @vitest-environment jsdom` + `@vue/test-utils`), not by a regex over its source; `tests/unit/sourceTextRatchet.spec.js` holds a new spec to zero source-text reads unless it carries `@source-text-pin: <reason>` (#2918)
