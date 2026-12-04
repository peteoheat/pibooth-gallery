"""
pibooth-gallery plugin

Creates a thumbnail for each final picture, maintains a ``thumbs.json`` manifest
next to the pictures and (optionally) copies a gallery HTML template beside it.
Designed to run alongside pibooth-qrcode and pibooth-rclone-upload.

Requires Pillow.

Hook ordering
-------------
``state_processing_exit`` is registered ``tryfirst`` so the thumbnail and the
manifest exist before other plugins (e.g. rclone upload) scan the picture
folder. pibooth saves the final picture in ``state_processing_do``, so
``app.previous_picture_file`` is already set when this hook runs.

Configuration
-------------
Options live in the [GALLERY] section. Names follow the pibooth convention: lower case,
words joined by ``_``, no plugin prefix, and no "enable" option (disable the plugin by
listing it in [GENERAL] ``plugins_disabled``).
Values are read once at startup into ``app.gallery_cfg`` (same pattern as
``app.rclone_cfg`` in pibooth-rclone-upload). If a [QRCODE] section exists its
``suffix``, ``ext`` and ``save_path`` keys are read to find the saved QR image;
this plugin never adds QRCODE options itself.

QR codes
--------
pibooth-qrcode generates and saves the QR image in ``state_processing_do``, which
always runs before ``state_processing_exit``, so the file already exists when this
hook runs and no waiting is needed. The file is looked up by name rather than by the
[QRCODE] ``save`` flag (see ``_find_qrcode``).

Error handling
--------------
Same policy as pibooth-rclone-upload: log through ``pibooth.utils.LOGGER`` and
never let an exception escape a hook (a failure here must not push pibooth into
its failsafe state). Every step is best-effort and independent of the others.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Optional

import pibooth
from PIL import Image, ImageSequence
from pibooth.utils import LOGGER

__version__ = "1.5.2"

SECTION = "GALLERY"
PBKDF2_ITERATIONS = 100000  # gallery-protect rejects hashes with more iterations than this

try:
    _LANCZOS = Image.Resampling.LANCZOS
except AttributeError:  # Pillow < 9.1
    _LANCZOS = Image.LANCZOS


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

@pibooth.hookimpl
def pibooth_configure(cfg):
    add = cfg.add_option

    # Thumbnail settings
    add(SECTION, "size", "300x300", "Thumbnail size WxH")
    add(SECTION, "suffix", "_thumb", "Suffix for thumbnail files")
    add(SECTION, "quality", "85", "JPEG quality for thumbnails (1-95)")
    add(SECTION, "output_folder", "", "Optional subfolder near image to write thumbs "
                                              "(leave empty when using pibooth-rclone-upload, "
                                              "which does not upload subfolders)")
    add(SECTION, "keep_aspect", "True", "Keep aspect ratio when resizing")

    # Manifest settings
    add(SECTION, "update_manifest", "True", "Update or create thumbs.json after thumbnail creation")
    add(SECTION, "manifest_name", "thumbs.json", "Manifest filename to write/update in image directory")
    add(SECTION, "manifest_include_base_url", "True",
        "Include base_url (from [GALLERY] base_url or [DOWNLOADER]) when writing manifest entries")

    # Gallery HTML settings
    add(SECTION, "template", "", "Optional path to gallery_template.html")
    add(SECTION, "output", "gallery.html", "Output filename for gallery HTML")

    # Base URL
    add(SECTION, "base_url", "", "Optional base URL to prefix thumb/full entries and gallery links")

    # Gallery password (for the gallery-protect Cloudflare worker)
    add(SECTION, "gallery_secret", "",
        "Optional password for gallery-protect. A plain password is replaced by a PBKDF2 hash "
        "in this config at startup; the hash is written (chmod 600) to <event folder>/.secrets. "
        "Leave empty to write nothing")


def _opt(cfg, key, kind, default):
    """Read a GALLERY option; on a bad value warn and use ``default`` instead of crashing startup."""
    try:
        if kind is bool:
            return cfg.getboolean(SECTION, key)
        if kind is int:
            return cfg.getint(SECTION, key)
        if kind is float:
            return cfg.getfloat(SECTION, key)
        return cfg.get(SECTION, key).strip()
    except Exception as exc:
        LOGGER.warning("gallery: bad value for %s (%s); using %r", key, exc, default)
        return default


def _foreign(cfg, section, key):
    """Read an option owned by another plugin. Returns None if absent or unreadable."""
    try:
        if cfg.has_section(section) and cfg.has_option(section, key):
            value = cfg.get(section, key)
            return value.strip() if isinstance(value, str) else value
    except Exception as exc:
        LOGGER.debug("gallery: could not read [%s] %s: %s", section, key, exc)
    return None


def _parse_size(text: str):
    try:
        width, height = (int(v) for v in text.lower().split("x"))
        if width > 0 and height > 0:
            return width, height
    except Exception:
        pass
    LOGGER.warning("gallery: invalid [GALLERY] size %r (expected WxH); using 300x300", text)
    return 300, 300


@pibooth.hookimpl
def pibooth_startup(cfg, app):
    template = _opt(cfg, "template", str, "")
    if template and not Path(template).expanduser().is_file():
        LOGGER.warning("gallery: [GALLERY] template %s is not a file; gallery page will not be written", template)

    # Explicit gallery base URL first, then fall back to the DOWNLOADER plugin's.
    base_url = _opt(cfg, "base_url", str, "") or _foreign(cfg, "DOWNLOADER", "base_url") or None

    qr_suffix = _foreign(cfg, "QRCODE", "suffix") or "_qrcode"
    qr_ext = (_foreign(cfg, "QRCODE", "ext") or "png").lstrip(".")
    qr_save_path = _foreign(cfg, "QRCODE", "save_path") or None

    # pibooth may save pictures to several directories (GENERAL/directory).
    try:
        save_dirs = [str(d) for d in cfg.gettuple("GENERAL", "directory", "path")]
    except Exception as exc:
        LOGGER.debug("gallery: could not read GENERAL/directory: %s", exc)
        save_dirs = []

    app.gallery_cfg = {
        "size": _parse_size(_opt(cfg, "size", str, "300x300")),
        "suffix": _opt(cfg, "suffix", str, "_thumb"),
        "quality": max(1, min(95, _opt(cfg, "quality", int, 85))),
        "output_folder": _opt(cfg, "output_folder", str, ""),
        "keep_aspect": _opt(cfg, "keep_aspect", bool, True),
        "update_manifest": _opt(cfg, "update_manifest", bool, True),
        "manifest_name": _opt(cfg, "manifest_name", str, "thumbs.json"),
        "include_base_url": _opt(cfg, "manifest_include_base_url", bool, True),
        "template": template,
        "output": _opt(cfg, "output", str, "gallery.html"),
        "base_url": base_url,
        "secret": _protect_secret(app, cfg),  # PBKDF2 hash; never log this value
        "qrcode_suffix": qr_suffix,
        "qrcode_ext": qr_ext,
        "qrcode_save_path": qr_save_path,
        "save_dirs": save_dirs,
    }

    LOGGER.info(
        "gallery: startup configured (size=%s suffix=%s update_manifest=%s template=%s "
        "base_url=%s)",
        app.gallery_cfg["size"], app.gallery_cfg["suffix"],
        app.gallery_cfg["update_manifest"], template or "-", base_url or "-",
    )


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _safe(step: str, func, *args):
    """Run one best-effort step: log failures, never raise, return None on failure."""
    try:
        return func(*args)
    except Exception as exc:
        LOGGER.warning("gallery: %s failed: %s", step, exc)
        LOGGER.debug("gallery: %s traceback", step, exc_info=True)
        return None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _is_password_hash(value: str) -> bool:
    """True for ``PBKDF2$<iterations>$<salt>$<hash>`` (the gallery-protect format)."""
    parts = value.split("$")
    return len(parts) == 4 and parts[0] == "PBKDF2" and parts[1].isdigit() and int(parts[1]) > 0


def _hash_password(password: str) -> str:
    """PBKDF2-SHA256 hash in the exact format gallery-protect creates and verifies."""
    salt = os.urandom(16)
    derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS, 32)
    return "$".join(["PBKDF2", str(PBKDF2_ITERATIONS), _b64url(salt), _b64url(derived)])


def _protect_secret(app, cfg) -> str:
    """Return the gallery secret as a PBKDF2 hash, replacing a plain-text value in the config.

    A plain-text ``gallery_secret`` is hashed and the hash written back to pibooth.cfg so the
    plain text is not kept on disk (same idea as gallery-protect replacing a plain ``.secrets``).
    If the config cannot be saved the hash is still used, so the plain text never reaches ``.secrets``.
    """
    secret = _opt(cfg, "gallery_secret", str, "").strip()
    if not secret or _is_password_hash(secret):
        return secret
    hashed = _hash_password(secret)
    try:
        cfg.set(SECTION, "gallery_secret", hashed)
        cfg.save()
        LOGGER.info("gallery: gallery_secret hashed and saved to the config")
    except Exception as exc:
        LOGGER.warning("gallery: could not save hashed gallery_secret to config (plain text remains): %s", exc)
    return hashed


def _url_join(base: Optional[str], name: str) -> str:
    return base.rstrip("/") + "/" + name if base else name


def _thumb_path(found: Path, suffix: str, output_folder: str) -> Path:
    name = found.stem + suffix + found.suffix
    if output_folder:
        out_dir = found.parent / output_folder
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir / name
    return found.with_name(name)


def _resize_thumbnail(image: Image.Image, size, keep_aspect: bool) -> Image.Image:
    if keep_aspect:
        image.thumbnail(size, _LANCZOS)
        return image
    return image.resize(size, _LANCZOS)


def _make_thumbnail(src: Path, dst: Path, size, quality: int, keep_aspect: bool) -> None:
    with Image.open(src) as im:
        if im.format == "GIF" and getattr(im, "is_animated", False):
            frames = []
            durations = []
            options = {"loop": im.info["loop"]} if "loop" in im.info else {}
            for frame in ImageSequence.Iterator(im):
                # Pillow composites each frame before resizing, including partial updates.
                frames.append(_resize_thumbnail(frame.convert("RGBA"), size, keep_aspect))
                durations.append(frame.info.get("duration", 0))
            frames[0].save(dst, save_all=True, append_images=frames[1:],
                           duration=durations, disposal=2, **options)
            return
        if dst.suffix.lower() in (".jpg", ".jpeg") and im.mode != "RGB":
            im = im.convert("RGB")  # JPEG cannot store alpha / palette modes
        _resize_thumbnail(im, size, keep_aspect).save(dst, quality=quality)


def _atomic_write_text(path: Path, text: str, mode: int = 0o644) -> bool:
    """Write ``path`` via a temp file + rename so readers (e.g. rclone) never see a partial file."""
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(path.parent),
                                         suffix=".tmp", delete=False) as fh:
            tmp = Path(fh.name)
            fh.write(text)
        os.chmod(tmp, mode)  # NamedTemporaryFile creates 0600; default keeps files readable by a web server
        os.replace(tmp, path)
        return True
    except Exception as exc:
        LOGGER.warning("gallery: failed to write %s: %s", path, exc)
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
        return False


def _load_manifest(path: Path) -> list:
    """Load the manifest. A corrupt file is moved aside (.bak) rather than silently overwritten."""
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [entry for entry in data if isinstance(entry, dict)]
        reason = "not a JSON list"
    except Exception as exc:
        reason = str(exc)

    backup = path.with_name(path.name + ".bak")
    try:
        os.replace(path, backup)
        LOGGER.warning("gallery: %s unreadable (%s); moved to %s and starting a new manifest",
                       path, reason, backup)
    except OSError as exc:
        LOGGER.warning("gallery: %s unreadable (%s) and could not be backed up (%s)", path, reason, exc)
    return []


# --------------------------------------------------------------------------- #
# QR code lookup
# --------------------------------------------------------------------------- #

def _find_qrcode(found: Path, gcfg: dict, app) -> Optional[Path]:
    """Locate the QR image pibooth-qrcode saved for ``found``, or None.

    Deliberately does not consult the [QRCODE] ``save`` flag: the file's existence is
    the truth (pibooth-qrcode currently treats the string "False" as enabled and
    saves regardless, so the flag can disagree with what is on disk).
    """
    # Authoritative when present: pibooth-qrcode records the saved path here.
    try:
        metadata = getattr(app, "picture_metadata", None)
        if isinstance(metadata, dict):
            recorded = metadata.get(os.path.abspath(str(found)), {}).get("qrcode_path")
            if recorded and Path(recorded).is_file():
                return Path(recorded)
    except (TypeError, AttributeError, OSError):
        pass

    # Otherwise rebuild the filename pibooth-qrcode uses: <picture stem><suffix>.<ext>
    name = "{}{}.{}".format(found.stem, gcfg["qrcode_suffix"], gcfg["qrcode_ext"])
    dirs = []
    if gcfg["qrcode_save_path"]:
        dirs.append(Path(gcfg["qrcode_save_path"]).expanduser())
    dirs.extend(Path(d) for d in gcfg["save_dirs"])
    dirs.append(found.parent)

    for directory in dirs:
        try:
            candidate = directory / name
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


# --------------------------------------------------------------------------- #
# Manifest and gallery page
# --------------------------------------------------------------------------- #

def _update_manifest(found: Path, thumb: Path, qrcode: Optional[Path], gcfg: dict) -> None:
    manifest_path = found.parent / gcfg["manifest_name"]
    base = gcfg["base_url"] if gcfg["include_base_url"] else None

    def url_for(path: Path) -> str:
        try:
            name = path.relative_to(found.parent).as_posix()
        except ValueError:
            name = path.name
        return _url_join(base, name)

    full_rel = found.name
    full_url = _url_join(base, full_rel)
    entry = {"thumb": url_for(thumb), "full": full_url, "filename": full_rel}
    if qrcode:
        entry["qrcode"] = url_for(qrcode)

    manifest = [e for e in _load_manifest(manifest_path)
                if e.get("filename") != full_rel and e.get("full") != full_url]
    manifest.insert(0, entry)

    if _atomic_write_text(manifest_path, json.dumps(manifest, indent=2)):
        LOGGER.info("gallery: manifest updated %s (entries=%d)", manifest_path, len(manifest))


def _write_secret(found: Path, gcfg: dict) -> None:
    """Write <event folder>/.secrets (PBKDF2 hash, 0600) when gallery_secret is set. Never logs the value."""
    secret = gcfg.get("secret")
    if not secret:
        return
    destination = found.parent / ".secrets"
    try:
        if destination.is_file() and destination.read_text(encoding="utf-8").strip() == secret:
            os.chmod(destination, 0o600)
            return
    except Exception:
        pass  # unreadable/odd file: just rewrite it
    if _atomic_write_text(destination, secret, mode=0o600):
        LOGGER.info("gallery: wrote %s", destination)


def _copy_template(found: Path, gcfg: dict) -> None:
    if not gcfg["template"]:
        return
    template = Path(gcfg["template"]).expanduser()
    if not template.is_file():  # already warned about at startup
        return
    destination = found.parent / gcfg["output"]
    if _atomic_write_text(destination, template.read_text(encoding="utf-8")):
        LOGGER.info("gallery: gallery page written %s -> %s", template, destination)


# --------------------------------------------------------------------------- #
# Hook
# --------------------------------------------------------------------------- #

def _process_picture(app) -> None:
    gcfg = getattr(app, "gallery_cfg", None)
    if not gcfg:
        return

    filename = getattr(app, "previous_picture_file", None)
    if not filename:
        LOGGER.debug("gallery: no previous_picture_file; skipping")
        return

    found = Path(filename)
    if not found.is_file():
        LOGGER.debug("gallery: picture not found %s; skipping", found)
        return

    def make() -> Path:
        thumb_path = _thumb_path(found, gcfg["suffix"], gcfg["output_folder"])
        _make_thumbnail(found, thumb_path, gcfg["size"], gcfg["quality"], gcfg["keep_aspect"])
        return thumb_path

    thumb = _safe("thumbnail creation", make)
    if thumb is None:
        return
    LOGGER.info("gallery: thumbnail created %s", thumb)

    # Let other plugins know where the thumbnail is.
    app.previous_thumbnail_file = str(thumb)

    if gcfg["update_manifest"]:
        qrcode = _safe("qrcode lookup", _find_qrcode, found, gcfg, app)
        _safe("manifest update", _update_manifest, found, thumb, qrcode, gcfg)

    _safe("gallery page copy", _copy_template, found, gcfg)
    _safe("gallery secret", _write_secret, found, gcfg)


@pibooth.hookimpl(tryfirst=True)
def state_processing_exit(app):
    _safe("processing", _process_picture, app)
