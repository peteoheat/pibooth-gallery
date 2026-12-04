# Changelog

## 1.5.2 - 2026-12-04

- GIF thumbnails now animate in the gallery grid and preserve frame timing and loop settings.

## 1.5.1 - 2026-11-30

- Packaging only: the sdist now includes `CHANGELOG.md`. No code changes.

## 1.5.0 - 2026-11-30

- `gallery_secret` is now hashed: a plain-text value is replaced at startup by a PBKDF2-SHA256 hash (100000 iterations, random salt, `PBKDF2$iterations$salt$hash`), the same format gallery-protect creates and verifies.
- The hash is saved back to `pibooth.cfg`, so the plain-text password is no longer kept on disk. Only the hash is written to `<event folder>/.secrets` (chmod 600).
- To change the password, set a new plain-text `gallery_secret`; it is hashed on the next start. Visitors still enter the plain password.
- If the config cannot be saved, a warning is logged; `.secrets` still only ever receives the hash.
- Added the candy cane lane gallery template, a privacy notice and `robots.txt` to the repository.
