# LifeAI Frontend Design System

This project intentionally preserves the visual system from the supplied LifeAI
frontend while removing all original product features.

## Source of truth

`src/theme/_config.ts` → `scripts/generate-theme.ts` → `src/theme/generated/tokens.css` → Tailwind → shared UI components.

Change tokens in `_config.ts`, then run `pnpm run theme:generate`. Do not edit generated CSS manually.

## Colors

- Light action: `#0076F5`; dark action: `#429DFF`.
- Light background `#FFFFFF`, dark background `#141416`.
- Light surface `#FFFFFF`, dark surface `#1B1A23`.
- Semantic aliases: `app-bg`, `app-surface`, `app-surface-muted`, `app-text`, `app-muted`, `app-border`, `app-action`, `app-action-hover`, `app-accent`, `app-success`, `app-danger`.
- Raw palette tokens remain available for exceptional decorative purposes.

## Typography

- **Families:**
  - `IBM Plex Sans`: UI controls, navigation, and body text (`font-sans`).
  - `Inter 800/900`: display and page headlines (`font-heavy`).
  - `IBM Plex Mono`: identifiers, prices, quantities, and tabular numeric metrics (`font-mono tabular-nums`).
- **Distinctive display tracking:** `-0.055em` / `-0.06em` for editorial/hero pages (`/ui-kit`, 404).
- **Operational type scale (hard floor `11px` — do not use arbitrary `text-[...px]` values or inline `fontSize`):**

| Level | Token | Size / Line-height | Role |
|---|---|---|---|
| **Page Title** | `text-2xl md:text-3xl` | `24px / 32px` → `30px / 36px` | Route-level `<h1>` titles (`font-heavy font-bold tracking-tight`). |
| **KPI / Dialog Title** | `text-xl sm:text-2xl` / `text-2xl` | `20px / 28px` → `24px / 32px` | Hero KPI values (`font-mono font-bold tabular-nums`) and `Dialog` titles (`font-heavy`). |
| **Section Title** | `text-lg` | `18px / 28px` | Top-level section `<h2>` and standalone tab panel headings (`font-heavy font-bold` or `font-bold`). |
| **Card / Sub-section Title** | `text-base` | `16px / 24px` | Card/chart `<h3>` titles (`font-bold`) and base prose body copy. |
| **Body & Controls** | `text-sm` | `15px / 22px` | Standard `Button` (`size="md"`), nav tabs, `Input`/`Select` (`sizeVariant="md"`), compact body copy, sub-group `<h4>` headings. |
| **Secondary & Tables** | `text-xs` | `13px / 18px` | Dense tables (`<table>`, `<th>`, `<td>`), helper/metadata copy, timestamps, compact `Button` (`size="sm"`), compact inputs (`sizeVariant="sm"`), standard `Badge` (`size="md"`), `SectionLabel`. |
| **Micro & Compact Badges** | `text-2xs` | `11px / 16px` | Minimum allowed font size. Compact `Badge` (`size="sm"`), uppercase metadata `<dt>` / KPI tile labels, chart axis & bar data labels, compact chips (`ProfileSignatureChip size="sm"`). |

- Use `Badge size="sm" | "md"` and `Button size="sm" | "md"` instead of overriding font sizes via `className`.

## Radius and elevation

- Button 5px, card 10px, sheet 16px, pill 30px.
- Card shadow: `0 3px 12px rgba(47,86,201,0.20)`.
- Prefer subtle borders over heavy shadows.

## Visual composition

- Light backgrounds, deliberate white space and a strong typographic hierarchy.
- Restrained blue accents; avoid overusing gradients, glow or decorative animation.
- Responsive page gutters: mobile 20px, tablet 40px, desktop 64px.
- Main content maximum around 1440px.
- Header fixed at 76px with translucent background and backdrop blur.
- Optional subtle radial tint and 48px grid ornament in editorial hero regions.

## UI components

`Button`, `Surface`, `SectionLabel`, `Input`, `Badge`, `Dialog`, `EmptyState`,
`AnimatedProgress`, `BrandLogo`, `MotionPage`, `CursorPagination`.

See `/ui-kit` when running the app for a living preview.

## Theme

`ThemeProvider` exposes `theme`, `setTheme`, `toggleTheme` via `useTheme()`.
The choice is stored in localStorage; style variants are provided by CSS variables
and Tailwind `dark` class. Default is light. All components must be valid in both modes.

## Accessibility

- Visible focus states, labels and helper text for controls.
- Motion respects `prefers-reduced-motion`.
- Dialog is dismissible with Escape; for production-grade complex dialogs, add focus trapping and return-focus management or use a vetted accessible dialog primitive.
- Verify keyboard and screen-reader behavior when introducing new components.

## System feedback

See [System feedback](FEEDBACK.md) for the implemented Sonner-based toast foundation (`ToastHost.tsx`),
typed `notify` adapter (`src/core/feedback/notify.ts`), shared `Banner` and `InlineFeedback` primitives,
and UI Kit live interactive samples.
