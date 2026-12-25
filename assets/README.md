# Assets (hand-editable SVG icons)

Everything the tray app draws itself lives here as plain SVG files so
maintainers can edit icons by hand without touching Python code.

## Files

| File | Used for |
|------|----------|
| `tray-badge.svg` | Master **template** for the generated tray icon (128x128): percentage digits above a battery whose charge bar tracks the level |
| `app-icon.svg` | Launcher / desktop icon (installed into the hicolor icon theme by `install.sh`, appears in the application menu) |
| `icons/battery.svg` | Quick popup: `Battery: 45%` |
| `icons/charging.svg` | Quick popup: `Charging: ...` |
| `icons/game-chat.svg` | Quick popup: `Game/Chat: ...` |
| `icons/microphone.svg` | Quick popup: `Microphone: ...` |
| `icons/anc.svg` | Quick popup: `Cycle ANC` action |
| `icons/lights.svg` | Quick popup: `Lights: turn on/off` action |
| `icons/advanced.svg` | Quick popup: `Advanced` submenu |
| `icons/refresh.svg` | Advanced menu: `Refresh now` (optional) |

## Editing the tray badge (`tray-badge.svg`)

The tray icon is regenerated for every battery percentage and for both
light/dark panels. The script loads this file and substitutes four
placeholders - keep them and the `128x128` viewBox:

| Placeholder | Meaning |
|-------------|---------|
| `{{INK}}` | Outline, nub and digit colour (`#f2f2f2` on dark panels, `#2b2b2b` on light panels) |
| `{{FILL}}` | Charge-level colour (green >= 50 %, amber 20-49 %, red < 20 %) |
| `{{BAR_WIDTH}}` | Width of the charge bar in px (`0.0` .. `86.0`, follows the percentage) |
| `{{DIGITS}}` | Generated 7-segment digit paths (stroked with `currentColor`, so they follow the `color="{{INK}}"` on the parent `<g>`) |

Notes:

- A generated icon is cached under `~/.cache/jbl-quantum-tray/icons/`; the
  cache filename includes a short hash of this template, so after editing
  here the panel picks up the new icon on the next tray start (stale files
  are pruned automatically).
- If this file is missing (e.g. single-file copy without `assets/`), the
  script falls back to a built-in copy of the default design.
- `JBL_TRAY_PNG_ICON=1` switches to the legacy PNG badge, which does not use
  this template.

## Editing the menu icons (`icons/*.svg`)

- Small `16x16` SVGs; shown in the tray menu when the desktop panel supports
  menu-item images (KDE Plasma does; GNOME's AppIndicator extension may not).
- Use a neutral colour (the shipped icons use `#9aa0a6`) so they read on both
  light and dark menus.
- Missing or invalid files are skipped gracefully - the menu item still
  works, just without an icon.

## Install layout

`install.sh` copies this folder to `~/.local/share/jbl-quantum810-tray/assets/`
next to the tray script. `JBL_TRAY_ASSETS_DIR=/path/to/assets` overrides the
lookup location (useful for testing or portable runs).
