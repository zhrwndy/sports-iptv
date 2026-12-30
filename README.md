# Sports IPTV - Auto-Updating Sports M3U & Matches API

[![Auto Update Sports M3U](https://github.com/zhrwndy/sports-iptv/actions/workflows/update_playlist.yml/badge.svg)](https://github.com/zhrwndy/sports-iptv/actions/workflows/update_playlist.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Automated, zero-dependency M3U playlist aggregator, live stream health checker, and matches JSON API (**Football**, **Cricket**, **Basketball**, **Other Sports**, and **Featured TV**). Refreshes live fixtures and merged `doms9/iptv` event streams **every 30 minutes**, and runs the full M3U stream health scan **every ~6 hours** via GitHub Actions.

---

## Live M3U Streaming Links

Copy and paste any link below into **VLC**, **Televizo**, **TiviMate**, **OTT Navigator**, or **Kodi**:

| Category | Permanent Auto-Updated URL |
| :--- | :--- |
| **Android App Matches API (JSON)** | `https://zhrwndy.github.io/sports-iptv/output/matches.json` |
| **Android App Raw Backup (JSON)** | `https://raw.githubusercontent.com/zhrwndy/sports-iptv/main/output/matches.json` |
| **All Sports (Combined M3U)** | `https://raw.githubusercontent.com/zhrwndy/sports-iptv/main/output/sports_all.m3u` |
| **Football / Soccer (M3U)** | `https://raw.githubusercontent.com/zhrwndy/sports-iptv/main/output/football.m3u` |
| **Cricket Live (M3U)** | `https://raw.githubusercontent.com/zhrwndy/sports-iptv/main/output/cricket.m3u` |
| **Web Dashboard (Pages)** | `https://zhrwndy.github.io/sports-iptv/output/` |

---

## Features

- **Every 30 Minutes Schedule & Event Merge:** GitHub Actions refreshes `output/matches.json` and runs [`merge_doms9.py`](merge_doms9.py) every 30 minutes (`*/30 * * * *`) to keep live fixtures and signed event URLs fresh, while the full M3U stream health scan runs every ~6 hours.
- **Event Merging (`merge_doms9.py`):** Pulls `M3U8/events.m3u8` and `M3U8/base.m3u8` from `doms9/iptv` (`default` branch, GitLab primary + GitHub backup), merges matching live/upcoming (`+/- 6h`) fixtures with `Referer`/`User-Agent` `headers` preserved, adds unmatched Basketball/Other Sports events as `doms_ev_*`, and appends deduplicated `Featured TV` channels idempotently into `output/sports_all.m3u`.
- **Smart Categorization:** Separates dedicated **Cricket**, **Football**, **Multi-Sport**, and **Featured TV** networks (*T Sports, Star Sports, Sony Sports, Sky Sports, TNT Sports, beIN Sports, Eurosport, Setanta, ESPN, Fox Sports*).
- **BDIX Cloud Protection:** Preserves Bangladesh local ISP (BDIX) streams during cloud builds while verifying them live when run locally.
- **GitHub Auto-Discovery:** Automatically scans newly updated public M3U repositories on GitHub.
- **Zero Dependencies:** Built 100% with Python Standard Library, no `pip install` required.

---

## Adding Custom Sources Later

Edit [`config.json`](config.json) and add either a direct `.m3u`/`.m3u8` URL or any GitHub repository link inside `"sources"`:

```json
{
  "name": "New Sports Source",
  "url": "https://github.com/owner/repo-name",
  "is_bdix": false,
  "default_sports_group": false,
  "enabled": true
}
```

As soon as you commit changes to `config.json`, GitHub Actions automatically rebuilds all playlists.

---

## Disclaimer

This repository does **not** host, rebroadcast, or transmit any video/audio streams. It is an automated parser and health-checker script that aggregates publicly available, non-DRM Free-To-Air (FTA) M3U links indexed in public open-source repositories.
