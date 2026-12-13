---
version: alpha
name: "HN Compilation"
description: "Curated Hacker News compilation web app. Clean, readable editorial design system."
colors:
  primary: "#C2410C"
  primary-hover: "#9A3412"
  on-primary: "#FFFFFF"
  primary-text: "#9A3412"
  primary-text-hover: "#7C2D12"
  primary-tint: "#FFEDD5"
  on-primary-tint: "#1F1F1F"
  accent: "#0F766E"
  accent-tint: "#CCFBF1"
  on-accent-tint: "#1F1F1F"
  warning-tint: "#FEF3C7"
  on-warning-tint: "#1F1F1F"
  error: "#B91C1C"
  error-tint: "#FEE2E2"
  ink: "#18181B"
  body: "#3F3F46"
  muted: "#52525B"
  border: "#E4E4E7"
  border-strong: "#71717A"
  surface: "#FFFFFF"
  surface-subtle: "#F4F4F5"
  canvas: "#FAFAFA"
  focus: "#9A3412"
  dark-canvas: "#09090B"
  dark-surface: "#18181B"
  dark-text: "#FAFAFA"
  dark-primary-text: "#FB923C"
  terminal-bg: "#18181B"
  terminal-surface: "#27272A"
  terminal-border: "#3F3F46"
  terminal-text: "#F4F4F5"
typography:
  display:
    fontFamily: Geist
    fontSize: 2.25rem
    fontWeight: 600
    lineHeight: 1.1
    letterSpacing: -0.03em
  headline:
    fontFamily: Geist
    fontSize: 1.5rem
    fontWeight: 600
    lineHeight: 1.2
    letterSpacing: -0.02em
  title:
    fontFamily: Geist
    fontSize: 1.125rem
    fontWeight: 600
    lineHeight: 1.3
  body:
    fontFamily: Geist
    fontSize: 1rem
    fontWeight: 400
    lineHeight: 1.5
  body-sm:
    fontFamily: Geist
    fontSize: 0.875rem
    fontWeight: 400
    lineHeight: 1.45
  button:
    fontFamily: Geist
    fontSize: 0.875rem
    fontWeight: 500
    lineHeight: 1
  label:
    fontFamily: Geist Mono
    fontSize: 0.75rem
    fontWeight: 500
    lineHeight: 1.3
rounded:
  sm: 4px
  md: 8px
  lg: 12px
  full: 9999px
spacing:
  xs: 4px
  sm: 8px
  md: 16px
  lg: 24px
  xl: 32px
  xxl: 64px
components:
  button-primary:
    backgroundColor: "{colors.primary}"
    textColor: "{colors.on-primary}"
    typography: "{typography.button}"
    rounded: "{rounded.md}"
    padding: 12px
    height: 44px
  button-primary-hover:
    backgroundColor: "{colors.primary-hover}"
  button-secondary:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    typography: "{typography.button}"
    rounded: "{rounded.md}"
    padding: 12px
    height: 44px
  input:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    typography: "{typography.body}"
    rounded: "{rounded.md}"
    padding: 12px
    height: 44px
  card:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.body}"
    rounded: "{rounded.lg}"
    padding: 24px
  terminal-box:
    backgroundColor: "{colors.terminal-bg}"
    textColor: "{colors.terminal-text}"
    typography: "{typography.label}"
    rounded: "{rounded.md}"
    padding: 16px
  chip-success:
    backgroundColor: "{colors.accent-tint}"
    textColor: "{colors.on-accent-tint}"
    typography: "{typography.label}"
    rounded: "{rounded.full}"
    padding: 4px
  chip-accent:
    backgroundColor: "{colors.primary-tint}"
    textColor: "{colors.on-primary-tint}"
    typography: "{typography.label}"
    rounded: "{rounded.full}"
    padding: 4px
  chip-warning:
    backgroundColor: "{colors.warning-tint}"
    textColor: "{colors.on-warning-tint}"
    typography: "{typography.label}"
    rounded: "{rounded.full}"
    padding: 4px
  chip-error:
    backgroundColor: "{colors.error-tint}"
    textColor: "{colors.error}"
    typography: "{typography.label}"
    rounded: "{rounded.full}"
    padding: 4px
---

# HN Compilation Design System

The tokens above are the source of truth. Map them into whatever the stack uses (CSS custom properties, a Tailwind theme, or a component library theme) and reference tokens in code instead of raw values. Update this file whenever the product's visual language evolves (or run `/impeccable init` to refine `PRODUCT.md` and `DESIGN.md` together).

## Overview

Web app for browsing, searching, and reading curated Hacker News compilations. Built to feel fast, legible, and editorial: generous whitespace, crisp typography, restrained accents, and high information density without clutter.

- Calm and scannable: off-white canvas (`#FAFAFA`), white cards separated by 1px borders (`#E4E4E7`), subtle zinc surfaces (`#F4F4F5`) for inset panels, and one warm orange primary accent (`#C2410C`).
- No emoji in UI chrome unless part of user-authored content.

### Copy and terminology

Use sentence case for headings, buttons, and labels. Keep copy concise and direct. (Add project-specific terms here and in `GLOSSARY.md` as they settle.)

## Colors

- **Primary (`#C2410C`):** Reserved for primary actions, active filters, and key highlights. Pair with white (`#FFFFFF`) text (`>= 5.1:1` contrast).
- **Primary text (`#9A3412` / hover `#7C2D12`):** Used for links and interactive text on white and subtle surfaces (`>= 6.9:1` contrast).
- **Tints (`primary-tint`, `accent-tint`, `warning-tint`):** Used for tags, status chips, and active pills with dark ink text (`#1F1F1F`). `error-tint` pairs with `error` (`#B91C1C`).
- **Neutrals:** `ink` (`#18181B`) for headings, `body` (`#3F3F46`) for paragraphs, `muted` (`#52525B`) for metadata and timestamps. `border` (`#E4E4E7`) for dividers, `border-strong` (`#71717A`) for input and secondary button outlines (`>= 3:1` UI boundary contrast).
- **Dark mode (if supported):** `dark-canvas` (`#09090B`), `dark-surface` (`#18181B`), `dark-text` (`#FAFAFA`), and `dark-primary-text` (`#FB923C`).

## Typography

- Primary family: `Geist`, falling back to system sans-serif.
- Monospace family: `Geist Mono` (`label`) for scores, counts, domains, timestamps, and code snippets. Never for body paragraphs.
- Maintain readable line lengths (~65–75 characters) for long-form reading views.

## Layout

- Left-align text by default.
- Use the spacing tokens for every margin, padding, and gap. No one-off values.
- One primary button per view. Everything else is secondary or a text link.
- Design for 360px wide first, then verify at 768px and 1280px.

## Elevation & Depth

Flat. Separate regions with 1px `border` dividers and `surface-subtle` inset backgrounds. Reserve soft shadows only for floating layers (menus, dialogs).

## Shapes

Inputs and buttons use `rounded.md` (8px). Cards and dialogs use `rounded.lg` (12px). Tags and filter chips use `rounded.full`.

## Components

- Every interactive control has hover, focus, active, and disabled states. Focus is a visible 2px outline in `focus`, offset 2px.
- Every data view has loading, empty, and error states. Empty states explain what to do next.
- Touch targets are at least 44px tall.
- Form fields have visible labels above the field, helper text below, and error text in `error` with a text cue, not color alone.

### Accessibility

- Meet WCAG 2.2 AA: 4.5:1 for body text, 3:1 for large text and UI boundaries.
- Respect `prefers-reduced-motion`. Transitions stay within 150–250ms ease-out.
- Every icon-only button has an accessible name.

## Do's and Don'ts

- Do use tokens for every color, font, size, radius, and spacing value.
- Do check rendered screens in a browser at 360px and 1280px before calling UI work done.
- Don't use purple/blue gradients, glassmorphism, glows, or neon shadows.
- Don't nest cards inside cards or put every icon in a colored tile.
- Don't add a new color, font, or shadow without updating this file first.
