# Product and UI Principles

How to choose when two good things conflict. Read before changing what a user
sees or what the battery does for them. This page holds only what no other doc
states; the facts behind it live in the docs it links to.

## Product

1. **The user's explicit choice wins.** A discharge inhibit or force mode holds
   whatever the schedule says. Physical limits still apply.
2. **Show why.** Every action has an intent the user can read, and predicted
   values can be compared with what happened.
3. **An intent means the same on every inverter.** The commands differ
   ([INVERTER_PLATFORMS.md](../INVERTER_PLATFORMS.md)). If a platform cannot
   carry an intent out, say so in the UI.
4. **Not goals:** controlling the home in general, and trading against the grid
   at any cost to the battery.

Visible failures are covered by [rules.md](rules.md) (Python).

## UI

1. **Answer "is it working?" first.** Health, current action and today's result
   come before detail and settings.
2. **Say what the system did, not what it meant to do.** Show the commanded or
   measured state as current, and label plans and predictions as such.
3. **Give every number a unit**, and say whether it is measured or predicted.
4. **Use the user's words.** "Solar storage", not `SOLAR_STORAGE`. Keep register
   names to the inverter and health pages.
5. **An alert names what to check.** When banners appear and clear is described
   in [SOFTWARE_DESIGN.md](../SOFTWARE_DESIGN.md) (Banner policy).
6. **Colour supports text, never replaces it.**
7. **Every view works** in light and dark, in the narrow Home Assistant sidebar
   frame and on a phone.
8. **Reuse `components/ui` and the existing cards** before making a new one.
