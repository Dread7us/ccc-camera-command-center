# Validating the source preview

[Overview](../README.md) · [Themes](themes.md) · [Security boundaries](../SECURITY.md)

Run checks from the extracted repository root. The browser preview itself needs no Python or Node installation. The demo uses static files and requires no camera services. To serve just the demo, copy index.html, demo/, and the ccc_themes.js, ccc_themes.css and ccc_scene_*.css assets from deploy/pi4/web/ to an empty folder, preserving those paths. Run a local static server from that folder.

With Playwright and Chromium available, run `node tests/test_interactive_demo.cjs` to exercise the simulation using intercepted static requests. Add `--public` to test the published GitHub Pages site instead. The test allows only the listed demo resources, rejects unexpected requests and checks the desktop and mobile flows.

## Python components

Use Python 3.13 with Pillow installed in an isolated environment. Add the shared application directory to the module path for this test session. The media tests can use FFmpeg and ffprobe when installed.

**PowerShell**

```powershell
$env:PYTHONPATH = (Resolve-Path deploy/pi4/app).Path
python -B -m unittest discover -s tests -v
```

**Linux or macOS**

```sh
PYTHONPATH=deploy/pi4/app python3 -B -m unittest discover -s tests -v
```

The Windows check ran 215 tests with 214 passes and one Linux-only DVR mount check skipped. A short writable temporary path avoids Windows path-length errors when fixtures create nested archive directories. Set TMP, TEMP and TMPDIR to a short, existing test directory for the current session if needed.

## Browser and JavaScript

Use a current Node.js runtime with the built-in test runner.

```sh
node --test tests/test_media_zoom.mjs tests/test_library_space_guard.mjs
node tests/test_theme_check_art.cjs
node tests/test_theme_contrast.cjs
node tests/test_theme_holiday_test.cjs
```

For the optional wall check, make Playwright and a compatible Chromium installation available to Node. Run `node tests/test_theme_wall.cjs`. See [theme validation](themes.md#validation) for browser and screenshot options.

These checks exercise sample data, local storage and mocked camera responses. The preview does not establish hardware compatibility, reliable throughput, real cloud verification, alert delivery, reboot availability or secure production deployment.
