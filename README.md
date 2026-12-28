<div align="center">

# Camera Command Center (CCC)

**Source preview · Illustrated themes, a full-screen camera wall and a searchable Library**

### Your cameras. One control room.

[![Themes](https://img.shields.io/badge/Themes-65_presets-A78BFA?style=flat-square)](#themes)
[![Status](https://img.shields.io/badge/Status-Source_preview-0F766E?style=flat-square)](#project-status)
[![Platform](https://img.shields.io/badge/Platform-Raspberry_Pi_%2F_CM5-C51A4A?style=flat-square&logo=raspberrypi&logoColor=white)](#architecture)
[![Backend](https://img.shields.io/badge/Backend-Python-3776AB?style=flat-square&logo=python&logoColor=white)](#repository-layout)
[![Video](https://img.shields.io/badge/Media-FFmpeg-2496ED?style=flat-square&logo=ffmpeg&logoColor=white)](#view-and-record)
[![Analysis](https://img.shields.io/badge/Analysis-Coral_Edge_TPU-7047B8?style=flat-square)](#find-the-moment)

**A local-first camera dashboard, searchable media library, and verified cloud-storage workflow.**

<img src="docs/assets/ccc-system.svg" alt="System illustration connecting camera nodes to a dedicated CM5 coordinator, Coral analysis, local DVR and verified cloud storage" width="960">

<sub>System architecture · Explore CCC with four simulated cameras below.</sub>

<a href="https://dread7us.github.io/ccc-camera-command-center/"><img src="docs/assets/try-themes.svg" width="960" alt="Open the CCC interactive demo. Try the camera wall, Library, analysis, storage and settings."></a>

[Themes](#themes) · [Screenshots](#inside-ccc) · [Live views](#view-and-record) · [Library](#find-the-moment) · [Storage](#make-room-with-control) · [Architecture](#architecture) · [Validation](#validation-and-limits)

</div>

---

CCC brings different cameras into a consistent browser interface while keeping their settings and capabilities independent. Camera nodes capture the scene. A dedicated coordinator handles the Library, playback preparation, Coral analysis, and storage workflows.

The public repository includes the browser interface and selected camera, analysis and storage modules. The guide describes how they work together on a configured system.

> **Source preview** · For code review and local experiments. Hardware enrollment, administrator services, deployment tools and operating credentials are excluded. See [what is included](#repository-layout) and [security notes](SECURITY.md) before working with hardware.

## Interactive demo

Start on the **Camera wall** and select **Try person alert**. Open the Pine Trail clip, jump to a detected moment and toggle the overlay. Then try these paths at your own pace.

| Start here | Try this |
|---|---|
| **Camera wall** | Rearrange the feeds, maximize one, zoom and drag to pan. Open Controls to adjust the motion zone or test recording modes. |
| **Library** | Find a saved clip by camera, zone or object. Protect an item or send it to the sample analysis queue. |
| **Coral analysis** | Process pending items and follow a result back to the Library. |
| **Storage** | Review individual items, pause a simulated transfer and check the space released after verification. |
| **Devices** | Disconnect a simulated camera and reconnect it from the wall. |
| **Settings** | Try the theme editor, pause animation or restore the sample data. |

The demo draws its own scenes and simulates devices, detections, recordings, alerts and cloud transfers. It uses the CCC theme editor. No sign-in, hardware or camera permissions are required. Refresh to start over. Applied themes stay in this browser.

## Themes

**In the demo**, select **Themes** to compare presets, design a custom palette or schedule holiday changes.

**On a configured CCC system**, open **Home → Settings → Themes**. Pick **System**, **Light** or **Dark**, then select a theme to preview it. **Apply theme** saves it. **Cancel** or **Esc** restores your previous choice.

| Choose | What changes |
|---|---|
| **Everyday** | 12 designs, from Coastal Glass to Blue Hour, Aurora and High Contrast. |
| **Christmas & Holidays** | 9 Christmas designs and 44 other seasonal presets. Search by name or occasion. |
| **Custom** | Name your theme, pick two colors and choose an emblem. |
| **Background artwork** | Use illustrated scenes, rotate Santa’s panoramas every three minutes or select Compact to hide scenery. |
| **Automatic holiday themes** | Choose among 45 occasions, set 0–30 days before and after, and pick a Christmas design. Your regular theme returns when the last active window ends. |

The **65 presets** share **28 locally stored panoramas** and **11 styles of type and controls**. The design follows you from the loading screen to camera labels, the full-screen wall, Library tags, Coral and storage workflows. Themes leave video pixels and saved media unchanged.

**Try it for Christmas.** Keep Blue Hour as your regular theme. Enable automatic holidays, select Christmas alone, choose Snowfall and set seven days before and two after. Snowfall appears December 18–27, then Blue Hour returns December 28.

Preferences stay in this browser at this address. If another device or address looks different, open Settings there. [Scheduling rules, accessibility and Reboot Devices](docs/themes.md)

## Inside CCC

**Themes in use** · Compare Aurora and Blue Hour on Home, then Snowfall and Santa’s Delivery on the same four-camera wall.

These browser screenshots use sample landscapes, simulated loading and an empty sign-in form. The administration screen shows an integration from the full system. Select any image to see the full capture. [Screenshot and test notes](docs/themes.md#screenshot-notes)

<table>
  <tr>
    <td align="center" width="50%" valign="top">
      <a href="docs/assets/screenshots/aurora-home.png"><img src="docs/assets/screenshots/aurora-home.png" width="450" alt="Four camera cards under a northern lights panorama"></a><br>
      <strong>Aurora · Home</strong><br>
      <sub>Choose which feeds join the wall. Each card keeps its own controls.</sub>
    </td>
    <td align="center" width="50%" valign="top">
      <a href="docs/assets/screenshots/blue-hour.png"><img src="docs/assets/screenshots/blue-hour.png" width="450" alt="Same camera layout with a blue skyline and purple tabs"></a><br>
      <strong>Blue Hour · Home</strong><br>
      <sub>Compare the same layout with a different palette, type and button shapes.</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%" valign="top">
      <a href="docs/assets/screenshots/snowfall-wall.png"><img src="docs/assets/screenshots/snowfall-wall.png" width="450" alt="Four sample feeds with a snowy header and blue controls"></a><br>
      <strong>Snowfall · Full screen</strong><br>
      <sub>Maximize one feed, then return to the same arrangement.</sub>
    </td>
    <td align="center" width="50%" valign="top">
      <a href="docs/assets/screenshots/santa-wall.png"><img src="docs/assets/screenshots/santa-wall.png" width="450" alt="Four sample feeds with a sleigh panorama and patterned margins"></a><br>
      <strong>Santa’s Delivery · Full screen</strong><br>
      <sub>Artwork fills the margins. The picture keeps its original colors.</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%" valign="top">
      <a href="docs/assets/screenshots/theme-picker.png"><img src="docs/assets/screenshots/theme-picker.png" width="450" alt="Dark Christmas theme picker with a live preview and color samples"></a><br>
      <strong>Choose a look</strong><br>
      <sub>Preview a design before saving it to this browser.</sub>
    </td>
    <td align="center" width="50%" valign="top">
      <a href="docs/assets/screenshots/holiday-schedule.png"><img src="docs/assets/screenshots/holiday-schedule.png" width="450" alt="Holiday settings with seven days before and two days after Christmas"></a><br>
      <strong>Schedule a holiday</strong><br>
      <sub>Choose the dates and see which theme takes over next.</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%" valign="top">
      <a href="docs/assets/screenshots/library-progress.png"><img src="docs/assets/screenshots/library-progress.png" width="450" alt="Themed Library progress card showing four of five steps ready"></a><br>
      <strong>Library · Preparing results</strong><br>
      <sub>Follow the search, storage and media loading steps.</sub>
    </td>
    <td align="center" width="50%" valign="top">
      <a href="docs/assets/screenshots/reboot-sign-in.png"><img src="docs/assets/screenshots/reboot-sign-in.png" width="450" alt="Themed device administration screen with an empty password field"></a><br>
      <strong>Reboot Devices · Sign-in</strong><br>
      <sub>Open from Home to carry the theme into the separate sign-in page.</sub>
    </td>
  </tr>
</table>

## At a glance

| Area | What you can do |
|---|---|
| **Live viewing** | Watch discovered cameras together, choose a fullscreen layout, reorder views, and recover stalled previews without refreshing the whole page. |
| **Camera controls** | Use the camera's available resolution, target frame-rate, orientation, movement, and audio controls. Unsupported capabilities stay unavailable. |
| **Digital zoom** | Drag to select an area, pan, or use zoom controls in live and Library views. Saved framing survives a browser refresh. |
| **Independent DVR modes** | Configure interval photos, motion photos, continuous video, and motion video separately for each supported camera. |
| **Searchable Library** | Search, filter, sort, change page size, inspect technical details, and select individual or multiple items for confirmed deletion. |
| **Coral annotations** | Inspect detected objects at saved video moments and request a first analysis or reanalysis with visible progress. |
| **Storage workflows** | Review exact files, run a batch now, schedule future batches, or do both. Verified Google Drive offload can release local DVR space. |
| **Device health** | See CPU, memory, temperature, storage, network, and service information alongside the camera it belongs to. |

## View and record

Choose **Show in full screen** on the camera cards you want. Open **Full screen**, arrange the feeds, then select **Maximize** on one tile to inspect it or use its controls. Select **Back to wall** to restore the layout. Compact tools hide while idle. The FPS label reports source capture speed. Browser display performance can differ.

Live transport can use original **MJPEG** or an optional, more bandwidth-efficient **H.264** path. This preference is separate from recording policy. Changing live transport does not by itself change saved recording resolution or quality. Available resolution and target-rate controls depend on the camera and its driver modes.

Supported cameras expose their own movement, saved views, orientation, and capture settings. Listening controls appear only when a microphone/audio capability is available. Fullscreen participation, zoom, page size, and collapsible DVR panels retain their browser preferences.

CCC stores capture-time orientation separately from the unchanged source media. Library playback and default downloads apply that orientation when available. Older items may use a labeled inferred profile. Unknown legacy identities remain unchanged. Detection overlays remain separate metadata.

### Motion zones and person alerts

Draw and save rectangular zones around areas such as a gate or mailbox. Each zone has its own changed-area threshold, consecutive-check requirement, and cooldown. Motion recording and repeated Coral person confirmation work independently. A zone can save motion footage while notifications wait for person confirmation. In the Library, **Zone motion** identifies the affected zones. A person alert links to the associated media when CCC has that event association.

The camera CM5 also supports a bounded source-local pre-recording buffer, configurable up to **five seconds**. Available lookback depends on buffer coverage, timing, and camera movement. There is no guarantee of footage before every event. In-app alerts work while the page is open. Optional desktop alerts require browser support, a secure context, and permission.

Optional integrations can send phone notifications with photos and show watch-sized previews through separate services. Review the destination before enabling attachments. A hosted notification provider receives the attached image, and anyone with its download link may be able to view it until it expires.

## Find the moment

The Library combines **DVR**, **Cloud**, and **DVR + Cloud** views with storage-location indicators. Search and filters operate across the catalog rather than only the visible page. Sorting, pagination, and saved page-size preferences keep larger collections manageable.

Preview a photo or clip to see its capture date and time. Open **Details** to inspect its resolution, file size, duration, frame rate, codec, and other available properties. Playback preparation can provide a lighter preview while a full-resolution copy is being prepared. Fullscreen playback, saved zoom, and optional detection overlays use the same interaction patterns as live views.

Coral annotations are tied to the exact indexed media version. Video analysis samples moments. The moment selector shows timestamps **with accepted detections**, including the objects found at each one. Empty sample results are omitted from that list without making an analyzed clip look unprocessed.

**Analyze with Coral** and **Reanalyze with Coral** prioritize a requested item ahead of queued Library backfill after the current analysis completes. Live/event work retains priority. Progress reports completed samples. It does not imply continuous analysis of every video frame.

## Make room with control

Scheduled file rules are optional and start off. Guided setup connects a destination, defines a workflow, and leads into an exact-file review before activation.

**Automatic space protection** defaults to on and needs a connected destination. In **Storage workflows → Workflows & schedule**, set the recording reserve (50 GiB by default). CCC starts early and moves the oldest finalized, eligible, unprotected footage through verified offload. The start and recovery thresholds scale with drive capacity. For example, on a 1 TiB volume with the default reserve, offload starts below 150 GiB free and aims for 175 GiB. Smaller volumes use smaller margins. During a space shortage, CCC can prioritize older videos that fit the available working space and defer oversized files.

Protection runs independently of scheduled batch allowances, respects upload and worker limits, and stops with **Pause all workflows**. A reserve is a target. Recording can still pause if incoming footage outpaces verified transfers. If Google Drive access expires, use **Reconnect Drive** in the notice, sign in to the same account, then check the destination and **Space actually freed**. A successful sign-in alone does not establish that space has been released.

> **Before deleting footage** · Check the scope and estimated size in the recovery review. Permanent cleanup can destroy the only copy. Local deletion policies and verified cloud offload are separate decisions.

- **Choose the scope:** separate rules by camera, photo/video type, capture stream, and age.
- **Choose the action:** retain a copy, create an archive, or move verified media to cloud storage and free DVR space.
- **Choose the timing:** process the reviewed batch once, enable future scheduled processing, or do both.
- **Inspect the result:** manifests and reports distinguish completed, skipped, and failed items; storage widgets report capacity, usage, workflow state, and space released.

Google Drive offload requires an authorized destination. Other provider choices depend on the available client and account. A provider appearing in the list does not establish that it is connected.

Cloud offload uploads and verifies the archive before releasing its local original. It has **no local Trash hold**. The cloud archive becomes the remaining copy. Other removal actions can use recoverable Trash. Cloud deletion is not synchronized from local deletion. Upload or verification failure preserves the local source.

The unified Library retains cloud catalog entries for later browsing and retrieval. Cloud playback still depends on the destination being reachable and any required retrieval/preparation finishing.

## Architecture

```mermaid
flowchart LR
    Browser[Browser / fullscreen views] --> Coordinator[DA / CM5 coordinator<br/>CCC + Library + storage workflows]
    Nodes[Camera nodes<br/>Pi 4 · Pi 3 · camera CM5] --> Coordinator
    BuiltIn[DA built-in camera] --> Coordinator
    Coordinator --> DVR[(Local DVR archive)]
    Coordinator --> Coral[USB Coral broker<br/>Prioritized analysis]
    Coordinator --> Drive[(Google Drive<br/>Verified cloud archive)]
    Browser -. HTTPS sign-in .-> Admin[DA administration controller]
    Admin -. restricted device commands .-> Nodes
    Coordinator -. approved preparation jobs .-> Workers[Eligible background workers]
```

An example topology pairs a **Distiller Alpha (DA)** coordinator powered by Raspberry Pi CM5 with Raspberry Pi 4, Pi 3 and CM5 capture nodes. Sensors can include **IMX708**, **IMX415**, **Pixy2**, **IMX219** and **OV5647**. Discovery and capability reports determine which cards and controls appear.

The DA owns the central Library, storage policies and Coral queue. Camera nodes capture and export originals. The coordinator can assign archive preparation to eligible workers based on availability and transfer costs. It retains control of verification and local release.

**Device recovery** is a separate authenticated service in a complete deployment. The coordinator can remain available when a camera host is offline. A restart still requires a working path to the target. The public preview contains no administrator service, device enrollment or remote reboot helper.

## Repository layout

| Path | Contents |
|---|---|
| [index.html](index.html) and [demo](demo/) | Interactive simulation with animated scenes and sample data. |
| [preview.html](preview.html) | Standalone theme picker and holiday scheduler. |
| [deploy/pi4/web](deploy/pi4/web) | Shared web application, theme engine, 28 panoramas and thumbnail gallery. |
| [deploy/pi4/app](deploy/pi4/app) | Shared capture, media, Coral, Library and policy modules. |
| [deploy/da](deploy/da) | Coordinator-specific versions of selected shared files. For coordinator code, check this path first, then the shared tree. |
| [deploy/cm5](deploy/cm5) | Camera-side capture, controls, movement, preview and recording components. |
| [tests](tests) | Isolated Python, Node.js and optional Playwright checks. |
| [docs/themes.md](docs/themes.md) | Appearance, holiday rules, screenshots and browser validation. |

## Project status

The source is a reviewable snapshot. The historical `pi4` name includes shared coordinator code. A complete deployment also needs compatible services, device configuration, a verified storage volume, suitable hardware and separate enrollment. The browser pages under `deploy/` expect those APIs.

Installation-specific entry points, privileged tools, private operational history, real media, notification destinations, device identities, artwork source files and third-party native patches are excluded. The sample browser tests simulate cameras and watch state. [Validation instructions](docs/validation.md) describe the tested boundaries.

## Validation and limits

[Appearance checks](docs/themes.md#validation) cover palette contrast, embedded artwork, holiday dates, small screens and full-screen controls with sample feeds. [Component tests](docs/validation.md) cover media, alerts and storage policies using fixtures.

The checks cover selected code paths. Real cameras, audio hardware, mounted drives and provider integrations require separate validation.

- **Capture rate, delivered rate, and displayed FPS differ.** Driver modes, exposure, encoding, CPU, and network conditions all matter. No resolution is promised a universal 30/60+ FPS result.
- **H.264 is lossy.** It can reduce network traffic while increasing processing work. It does not guarantee a faster source or an 8 MP real-time encode.
- **Coral labels can be wrong or absent.** Sampled analysis is not continuous tracking, and motion/person alerts are not a guarantee that every visitor will be recorded or identified.
- **Recovery is bounded.** Preview reconnects cannot restore power or repair a failed network link. Retain bounded diagnostics to investigate intermittent failures.
- **Cloud is a dependency.** Retrieval needs a working account and connection. Verified offload releases local space, so the user must understand which copy remains.

## Maintenance and privacy

Keep recordings, notification topics, database contents, OAuth state, SSH keys, passwords, hostnames and camera identifiers outside the checkout. Preserve a recovery copy before hardware changes. The [security notes](SECURITY.md) explain the preview’s boundaries and how to report a concern.

## Credits and license

CCC integrates Raspberry Pi camera software, FFmpeg, Google Coral tooling, and cloud-client services. Their respective projects retain their own licenses and attribution. Distiller Alpha is hardware from Pamir; CCC is an independent project and does not imply vendor endorsement.

No open-source license is granted for CCC’s original code or artwork in this preview. All rights remain with the respective owners.
