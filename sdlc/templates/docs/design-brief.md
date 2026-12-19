# Design brief: <product>

- Status: Draft | Approved
- Owner: dayo (direction), charles (system)
- Human preferences this brief encodes: <palette, references, tone, things to avoid, in the human's words>

Keep this under 15KB: every agent doing UI work reads it. Detail lives in the components, not here.

## 1. Direction

Two or three sentences: who uses the product, how it should feel, and the reference products it should be
closer to. Name what it must not look like (for example: a lone centered card on a gradient, stock icon
soup, uniform rounded-everything).

## 2. Tokens

| Token | Value | Use |
| --- | --- | --- |
| color.bg | | page background |
| color.surface | | cards, panels |
| color.text / text-muted | | body copy, secondary copy |
| color.accent / accent-hover / accent-pressed | | primary actions |
| color.focus | | focus ring (3:1 against neighbours) |
| color.success / warning / danger | | status, never color alone |
| type.family / scale | | headings, body, mono |
| space scale, radius, shadow | | |

Light and dark values where the product supports both. Contrast meets WCAG AA.

## 3. Layout shells and navigation

Each shell (for example a sidebar app shell, a focused session view) with its regions, what navigation it
offers, where "back" goes from every screen, and how it collapses at narrow widths.

## 4. Components and their states

For each shared component (button, link, input, card, list row, tab, dialog, toast): its variants, and every
interaction state: hover, focus-visible, pressed, disabled, loading, selected. Every clickable element
shows hover and pressed feedback; nothing clickable looks static.

## 5. Feedback

Loading, empty, error, and success states for every screen that fetches or saves. Errors say what happened
and what to do next. Destructive actions confirm.

## 6. Accessibility

Keyboard order and visible focus, accessible names for controls, motion that respects reduced-motion,
non-color cues for status.
