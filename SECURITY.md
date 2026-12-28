# Security and privacy

## Scope of this preview

The [interactive demo](index.html) draws four fictional scenes in the browser. It uses local scripts and artwork, with a content policy that blocks network connections, media sources, frames, workers and form submissions. It has no sign-in flow, physical device controls or live camera URLs. GitHub Pages serves the static files. The demo keeps its sample Library, settings for simulated devices and queue in memory until the page reloads.

The standalone theme picker is [preview.html](preview.html). It loads the local theme engine and artwork, and its content policy blocks network connections. Quick previews are temporary. Applying a theme can write appearance preferences to browser storage. Use a sample name for a custom theme.

The other application modules are for code review and testing in isolation. They assume separately configured services on a trusted network. Do not expose them to the internet, run them with elevated privileges, point them at production storage or connect them to real devices for the preview. The sample gallery shows the complete system, including integrations outside this snapshot.

## Boundaries

- The source omits deployment accounts, device enrollment, actual camera identities, private network defaults, updater entry points, privileged administration and installation tooling.
- The preview has no bundled credentials, cloud authorization, notification destination, DVR state or recordings. Camera host aliases and migration targets from earlier installations have been removed. No legacy fallback origins are approved.
- Camera-side capture code that depends on an external camera requires an explicit `TCAMERA_URL`. The optional device-specific shared preview path requires an explicitly enrolled `CCC_PREVIEW_CAMERA_ID`. Neither setting is needed for the offline demo.
- Keep local settings and secrets outside the checkout. Do not add real endpoints to fixtures, screenshots, bug reports or public logs. Use disposable data for tests. Source scanning does not certify a network deployment.

## Reporting a concern

Report the affected file, feature and minimal reproduction to the maintainer through a private channel. If the host offers private vulnerability reporting, use that option. Never include real passwords, keys, tokens, media, device addresses or customer data in a public issue. If a genuine secret was disclosed, revoke it with the provider and replace it before resuming use.
