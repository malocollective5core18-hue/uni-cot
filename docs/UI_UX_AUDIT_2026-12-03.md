# UNI-COT design-first UX audit

Date: 2026-12-03  
Branch: `design/unslop-ui-audit`  
Audit type: Independent static UX and accessibility review

## Audit scope

Reviewed the Django template surfaces for the public landing and sign-in experience, student/member dashboard, owner dashboard, founder control dashboard, shared dashboard base, system dashboard, timetable, groups, external tables, and properties. Compared repeated patterns for typography, navigation, responsive behavior, form feedback, loading/error communication, and role-specific visual identity.

## User goals and accessibility target

- Students should find their personal dashboard information without losing context on small screens.
- Owners should reach tenant management actions and understand navigation state.
- Founders should manage tenants and platform configuration with the same interaction clarity as owner and member dashboards.
- Keyboard and assistive technology users should be able to tell when mobile navigation is open and should not tab into a visually closed menu.
- Text and controls should remain readable at common viewport sizes.

## Unslop skill findings

Unslop was not used. No `unslop` command or skill file is installed in the local Codex skill/plugin directories. The available cached remote catalog metadata describes an `unslop` prose-rewriting skill; it contains no UI audit workflow and the skill is not installed. No Unslop-based findings are claimed.

## Strengths

- Student and owner dashboards share a consistent shell and interaction vocabulary while retaining distinct teal and violet accents.
- Founder controls already use labels for high-impact actions and responsive table treatments.
- Owner course search and founder workbook flows expose explicit live status and loading states.
- Several management tables have filter controls and responsive card-like row layouts at narrow widths.

## Prioritized findings

### P1 — Closed mobile navigation remained keyboard reachable

Evidence: Owner, member, and founder menus move their sidebars off-canvas with CSS transforms, but their scripts only toggled a class. The menu buttons exposed a static “Toggle navigation” label and no `aria-expanded` state; off-canvas links stayed in the normal keyboard focus order. Escape closed the visual menu without returning focus.

User impact: Keyboard and screen-reader users could move focus to links they could not see, and could not reliably tell whether the menu was open. Returning to the menu after Escape also required manual tabbing.

Change made: The three menu buttons now expose `aria-controls` and `aria-expanded`; their labels track open/closed state. Closed mobile sidebars become `inert`, reopening restores interaction, Escape returns focus to the toggle, navigation closes the menu, and switching back to desktop clears stale open state. Desktop sidebars remain interactive.

### P1 — Shared dashboard text size changed with viewport width

Evidence: `templates/base.html` assigned `clamp(0.7rem, 1vw, 2rem)` to body text and controls. That makes the base text approximately 11.2 px at a 320 px viewport and permits it to reach 32 px on a 3200 px viewport, independent of content hierarchy.

User impact: Body copy and unstyled controls can become too small on phones or oversized on wide displays; the same content changes scale based on screen width instead of a deliberate type hierarchy.

Change made: Base body text now uses a stable 1 rem size, and unstyled controls inherit it. Component-specific typography remains in place.

### P2 — Founder keyboard focus treatment was too faint

Evidence: Founder form focus removed the browser outline and used a low-opacity blue shadow; keyboard-only focus styling was not distinguished from pointer focus.

User impact: Keyboard users can have difficulty locating the active field or navigation control against the dark surface.

Change made: Founder fields, menu, nav items, and buttons now receive a high-contrast 3 px focus-visible outline with offset.

### P2 — Role surfaces use separate design tokens and font families

Evidence: Owner/member dashboards use Syne, DM Sans, and IBM Plex Mono; Founder Control uses Fraunces, Outfit, and JetBrains Mono; the shared base imports Poppins and Syne/DM Sans. Accent colors and token names also differ between founder and owner surfaces.

User impact: Movement between public, owner, member, and founder areas can feel like changing products, even though the role hierarchy and operational tasks are related.

Decision: Preserved this as a follow-up opportunity rather than forcing a global reskin. The current palette and typography differences may be intentional role cues; confirming a common brand system would require a product decision and visual review.

## Evidence limits and verification gaps

- This was a static source audit, not a screenshot-captured browser audit. No browser-control tool is available in this session, and Django is not installed in the execution environment, preventing the app from being rendered locally. Therefore no visual screenshot findings or production-browser behavior are claimed.
- Contrast ratios, screen-reader announcements, actual touch targets, keyboard order in rendered DOM, and responsive layout at 320/768/1280 px remain unverified in a browser.
- Unslop-based findings are absent because the skill is unavailable and its catalog description concerns prose rewriting rather than UI design.

## Tests performed

- Added source-level assertions for responsive navigation accessibility and stable shared typography.
- Python compilation, JavaScript parsing of the relevant dashboard navigation blocks, repository checks, and the Django test suite were attempted. Results are recorded in the remediation log and must not be read as visual browser QA.

## Recommendation order

1. Browser-check the changed menu behavior on owner, member, and founder views at mobile and desktop widths, including Tab, Shift+Tab, Escape, and resize while open.
2. Agree whether the three role areas should share one font system while preserving their current accent colors.
3. Run a rendered contrast and reflow review before making broader visual changes.
