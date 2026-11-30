# CLAUDE.md

## Project overview

`pibooth-gallery` is a plugin for [pibooth](https://github.com/pibooth/pibooth) (Raspberry Pi photobooth). After each final picture is saved it:

1. creates a thumbnail (Pillow),
2. creates/updates a `thumbs.json` manifest next to the pictures (newest entry first, optional QR code entry),
3. optionally copies a static gallery HTML template beside the pictures as `gallery.html`.

It is meant to run with [pibooth-rclone-upload](https://github.com/peteoheat/pibooth-rclone-upload) (uploads the picture folder to a web host/S3) and a fork of [pibooth-qrcode](https://github.com/peteoheat/pibooth-qrcode). Optionally the gallery sits behind the Cloudflare worker [gallery-protect](https://github.com/peteoheat/gallery-protect). The published example host is `myselfie.pictures`.

## Layout

Packaged for PyPI via `pyproject.toml` (setuptools, single module, `pibooth` entry point `pibooth_gallery`). No tests or CI — just the plugin module plus static web assets.

| File | Purpose |
|---|---|
| `pibooth_gallery.py` | The whole plugin (renamed from `pibooth-gallery.py` so it is importable) (~380 lines, `__version__ = "1.5.0"`). |
| `plain_gallery_template.html` | Single-image viewer page (not a grid). Reads `?img=<name or URL>` (or last URL path segment), resolves against `IMAGE_HOST_BASE`, shows download/open/share, zoom, and a QR panel when the name ends in `_pibooth.jpg` (looks for `_pibooth_qrcode.png`). |
| `seasonal_snowflake_gallery_auto_update_template.html` | Grid gallery with snow animation, modal viewer with prev/next/swipe. Fetches `thumbs.json` and polls every 10s for new items. |
| `candy_cane_lane_gallery.html` | Another seasonal grid gallery (same manifest contract, autoplay slideshow, `AUTOPLAY_DELAY`). Currently untracked. |
| `index.html` | Copy of the plain viewer; **line 2 has a corrupted `<<!doctype html>`** (stray `<`) and it lacks the QR panel the template has. |
| `privacy.html` | Privacy notice for event photobooth guests. Untracked. |
| `robots.txt` | `Disallow: /` — keeps the hosted galleries out of search engines. Untracked. |
| `pyproject.toml`, `MANIFEST.in` | PyPI packaging; version is read from `__version__`. Templates ship in the sdist only. |
| `CHANGELOG.md` | Release notes, newest first (add an entry with each version bump). |
| `README.md`, `LICENSE` | Docs (also the PyPI long description) and license. |

## Plugin architecture (`pibooth_gallery.py`)

- **Hooks:** `pibooth_configure` (registers `[GALLERY]` options), `pibooth_startup` (reads config once into `app.gallery_cfg`), and `state_processing_exit` registered `tryfirst=True` so the thumbnail/manifest exist before other plugins (rclone) scan the folder. pibooth saves the final picture in `state_processing_do`, so `app.previous_picture_file` is set by then; the QR image is also already on disk (no waiting needed).
- **Outputs to other plugins:** sets `app.previous_thumbnail_file`.
- **Error policy:** never let an exception escape a hook (it would push pibooth into failsafe). All steps go through `_safe(step, func, *args)`, which logs via `pibooth.utils.LOGGER` and returns `None`. Config reads go through `_opt` (falls back to a default with a warning on bad values).
- **Foreign config:** reads `[QRCODE]` `suffix`/`ext`/`save_path`, `[DOWNLOADER]` `base_url` (fallback for `[GALLERY] base_url`), and `[GENERAL]` `directory` — but never adds options to those sections.
- **QR lookup (`_find_qrcode`):** first `app.picture_metadata[abs path]["qrcode_path"]`, then `<stem><qr suffix>.<ext>` searched in `[QRCODE] save_path`, `[GENERAL] directory` entries, then the picture's folder. Deliberately ignores the `[QRCODE] save` flag (file existence is truth).
- **Manifest:** entries are `{"thumb", "full", "filename"[, "qrcode"]}`; existing entry for the same file is replaced and the new one inserted at index 0. Writes use `_atomic_write_text` (temp file + `os.replace`, chmod 644) so rclone never sees partial files. A corrupt manifest is moved to `thumbs.json.bak`, not overwritten.
- Option naming convention: lower-case, `_`-joined, no plugin prefix, no "enable" option (disable via `[GENERAL] plugins_disabled`).

## Manifest contract with HTML templates

Templates `fetch('thumbs.json?t=' + Date.now())` (relative to the page) and expect a JSON list of objects with `thumb`, `full`, `filename`, optional `qrcode`. They dedupe on `full`. If you change the manifest schema, update all grid templates (`seasonal_*`, `candy_cane_lane_*`).

## Working notes

- Target runtime is Raspberry Pi / Linux; dev machine is Windows (git warns about LF→CRLF on `pibooth_gallery.py`; the working-copy diff is mostly line endings plus the docstring rewrite — keep LF).
- Plugin deps: `pibooth`, `Pillow` (code supports Pillow < 9.1 via `Image.LANCZOS` fallback). Can't be imported/run standalone without pibooth installed.
- Templates hardcode example event values (`IMAGE_HOST_BASE = 'https://myselfie.pictures/OneNT/'`, "One NT" titles); change these per event.
- Git: commit/push only when asked; branch is `main`.
