# Themes and holiday schedules

[← Camera Command Center](../README.md) · [Screenshot gallery](../README.md#inside-ccc) · [Validation](#validation)

## Set your regular theme

1. On Home, open **Settings → Themes**. Select **System**, **Light** or **Dark**. System follows the browser’s color preference.
2. Browse Everyday, Christmas or Holidays, or search for an occasion. **Custom** lets you set a name, two colors and an emblem.
3. Pick **Illustrated** for panoramas and patterns or **Compact** for a quieter layout. **High Contrast** always hides scenery. Santa’s Delivery can rotate four local scenes every three minutes while the tab is visible outside the full-screen wall.
4. Select **Apply theme**. Cancel or press Esc to discard a preview. Your selected theme and display mode are independent.

The appearance is saved per browser profile and site address. Other tabs at the same address can pick up changes. A different hostname, browser or device can have different preferences. Clearing site data also clears the selection.

## Schedule a holiday

| Setting | Behavior |
|---|---|
| Automatic holiday themes | Off until enabled. The initial suggested list has 10 occasions. |
| Choose holidays | Select from 45 occasions. Choose only the dates you want. |
| Days before / after | Independently set either side from 0 to 30 days. The initial values are 7 and 2. Both endpoints count. |
| Christmas theme | Choose one of nine Christmas designs independently of your regular theme. |
| Regular theme | Remains the selection in the main gallery, even during a holiday. |

The schedule uses the device’s local calendar at page load, midnight and when returning to the tab. When two windows overlap, the nearest occasion wins. Equal distances favor the upcoming holiday, then the most recent start. Tied dates follow calendar order. Deselect an occasion to prefer the other one. The regular theme returns once all active windows have ended. If Christmas changes directly to New Year’s, check both windows.

The calendar uses US conventions, Western Easter, June 1 for Pride and December 21 for the winter solstice. Chinese, Persian, Hebrew and Umm al-Qura dates depend on browser support. Holi and Diwali dates are included through 2036. Regional observances may differ.

## What follows your theme

- **Home and full screen** use the selected art, camera frames, labels and controls. The image area keeps its original colors. The pattern can show in unused space around a fitted image. On narrow tiles, swipe the control row horizontally. Maximize and Back to wall preserve the chosen layout.
- **Library, Coral and workflows** show themed loading steps. The Library becomes usable when results render. Individual thumbnails and full-resolution playback can continue loading afterward.
- **Reboot Devices** runs on a separate HTTPS origin. Open it from Home to pass the latest palette, mode and artwork preference, including a scheduled holiday. Opening the admin URL directly uses its last validated appearance. Custom theme names stay on Home. The sign-in and reboot confirmation requirements remain in place.
- **Separate clients** such as the watch and independent camera portals keep their own interfaces.

## Screenshot notes

The [eight captures](../README.md#inside-ccc) show CCC browser interfaces. The Home and wall examples use four simulated cameras and generated landscape placeholders. Watch status is simulated. The picker and holiday examples use preview preferences and an example date. The Library loading card uses delayed sample responses. The administrator example has an empty password field. Device footage, account details and signed-in sessions are excluded.

## Validation

From the repository root, run the first three checks with Node.js alone.

```sh
node tests/test_theme_check_art.cjs
node tests/test_theme_contrast.cjs
node tests/test_theme_holiday_test.cjs
```

They check the 65 presets, 28 embedded panoramas, color pairs, custom color samples, holiday overlaps and calendar coverage for 2025–2036.

The optional browser check uses Playwright and Chromium. Install those in a development environment, then run `node tests/test_theme_wall.cjs`. Set `CCC_BROWSER` to a compatible Chromium executable if needed. Set `CCC_SCREENSHOTS` to an existing output directory for sample Home and wall captures. The test serves local source through mocked browser requests. It checks tile geometry, contrast, auto-hide, maximize and restore, and access to narrow-screen controls. It does not measure camera frame rates or perform a real watch sync.
