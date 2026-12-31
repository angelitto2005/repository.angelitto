# TorrServer Android libraries

This folder is not a Kodi add-on. It hosts the native TorrServer libraries used
by the `service.torrserver` Kodi add-on on Android. The add-on downloads only
the library matching the device's Python/Kodi process bitness and verifies it
against `manifest.json`.

| File | Purpose |
|---|---|
| `libtorrserver-arm64.so` | Android ARM64 (aarch64) library |
| `libtorrserver-arm7.so` | Android ARMv7 (32-bit) library |
| `manifest.json` | SHA-256, size and version of each library |
| `src/` | Additions and build instructions needed to reproduce the libraries |
| `LICENSE` | GNU GPL v3 licence text |

## Version

TorrServer `MatriX.153`, built from
[YouROK/TorrServer](https://github.com/YouROK/TorrServer) commit
`1cb8cf2f99a52ced6a88ad7de01e7328634fb23c`.

## Licence and corresponding source

These libraries contain TorrServer code, distributed under the GNU General
Public License version 3 (see `LICENSE`). The complete corresponding source is
available from:

- the upstream source at the commit above;
- `src/embedded.go` - the C ABI added for embedded use;
- `src/settings-close-db.patch` - the restart fix applied to
  `server/settings/settings.go`;
- `src/BUILD.md` - toolchain versions and exact build commands.

If the repository is unavailable, the same source is available from the
author, Angelitto, on written request, to any third party, for at least three
years from the date that version was distributed, at no charge for electronic
delivery. Requests can be made by opening an issue at
<https://github.com/angelitto2005/repository.angelitto/issues>.
