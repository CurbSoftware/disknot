# Disknot

Chaff generator and drive wipe.

Website: https://disknot.curbsoftware.com

Each folder keeps the history of the repository it came from, including that folder's own README and license. This repository does not apply one license to every tool.

| Folder | What it is | Former repository | License in that folder |
| --- | --- | --- | --- |
| `generator/` | Chaff generator & desktop app (AppImage + Flatpak) | [chaff-tafarian](https://github.com/CurbSoftware/chaff-tafarian) | MIT (`LICENSE`) |
| `wipe/` | Drive wipe script | [NVMe-Wipe-and-Sanitize](https://github.com/CurbSoftware/NVMe-Wipe-and-Sanitize) | MIT (`LICENSE`) |

## Packaging

- AppImage: `cd generator && ./package.sh` (produces `generator/packaging/disknot-<version>-x86_64.AppImage`)
- Flatpak: `cd generator && ./package-flatpak.sh` (produces `generator/packaging/disknot-<version>-x86_64.flatpak`, app ID `com.curbsoftware.Disknot`)
- Both + GitHub release: `./scripts/publish.sh`
