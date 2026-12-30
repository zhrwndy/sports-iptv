#!/usr/bin/env python3
"""
Merge doms9/iptv live events (M3U8/events.m3u8) and curated channels (M3U8/base.m3u8)
into output/matches.json and output/sports_all.m3u using only the Python stdlib.

Design goals:
- Standalone script so upstream generator.py / matches_generator.py stay clean.
- Primary GitLab raw (default branch), backup GitHub raw (default branch).
- Preserves #EXTVLCOPT headers (User-Agent, Referer, Origin) in matches.json and M3U.
- Deterministic two-team EventMergeKey prevents duplicate match cards.
- Fully idempotent: safe to re-run every 30 minutes without duplicating entries.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import re
import ssl
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

DOMS9_MIRRORS: Tuple[str, ...] = (
    "https://gitlab.com/doms9/iptv/-/raw/default/M3U8",
    "https://raw.githubusercontent.com/doms9/iptv/default/M3U8",
)

M3U_MARKER_START = "# BEGIN DOMS9 FEATURED TV"
M3U_MARKER_END = "# END DOMS9 FEATURED TV"
DOMS9_EVENT_PREFIX = "doms_ev_"
DOMS9_SOURCE_TAG = "doms9"
MERGE_WINDOW_MS = 6 * 60 * 60 * 1000  # +/- 6 hours around kickoff (covers same-day pre-game listings)

ATTR_RE = re.compile(r'([a-zA-Z0-9-]+)="([^"]*)"')
EVENT_TITLE_RE = re.compile(r"^\[([^\]]+)]\s+(.+?)(?:\s+\|\s+(.+?))?(?:\s+\(([^)]+)\))?$")
TRAILING_MIRROR_RE = re.compile(r"\s+\d+$")
NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
WS_RE = re.compile(r"\s+")
VS_SPLIT_RE = re.compile(r"\s+(?:vs\.?|v\.?)\s+", re.IGNORECASE)
QUALITY_RE = re.compile(r"\b(4K|2160p|1080p|720p|576p|480p|FHD|HD|SD)\b", re.IGNORECASE)
CLUB_TOKENS = frozenset({"fc", "cf", "sc", "afc", "ac", "fk", "cd", "ud", "sd", "as", "ss", "sk"})
FOOTBALL_LEAGUE_HINTS = (
    "premier league",
    "championship",
    "league one",
    "league two",
    "la liga",
    "laliga",
    "serie a",
    "bundesliga",
    "ligue 1",
    "champions league",
    "europa league",
    "copa",
    "club friendly",
    "stars league",
    "ligi kuu",
    "mls",
    "soccer",
    "football",
    "futbol",
    "futebol",
    "calcio",
    "eredivisie",
    "primeira",
)
BASKETBALL_LEAGUE_HINTS = (
    "nba",
    "euroliga",
    "euroleague",
    "basquet",
    "basketball",
    "fiba",
    "ncaa basketball",
    "wnba",
)
OTHER_SPORTS_HINTS = (
    "american football",
    "ncaa",
    "nfl",
    "cfb",
    "darts",
    "bowl",
    "baseball",
    "mlb",
    "hockey",
    "nhl",
    "tennis",
    "golf",
    "ufc",
    "mma",
    "boxing",
    "wwe",
    "f1",
    "formula 1",
    "motogp",
    "rugby",
)
VS_OR_AT_RE = re.compile(r"\s+(?:vs\.?|v\.?|at)\s+", re.IGNORECASE)
FEATURED_SPORTS_RE = re.compile(
    r"\b(espn\w*|fox sports|fs1|fs2|bein|cbs sports|golazo|nba tv|nfl network|mlb network|"
    r"nhl network|golf channel|nbc sports|acc network|acc digital|sec network|big ten|"
    r"tnt sports|sky sports|dazn|willow|sports)\b",
    re.IGNORECASE,
)


@dataclass
class M3uEntry:
    name: str
    tvg_id: Optional[str]
    logo_url: Optional[str]
    group_title: str
    url: str
    headers: Dict[str, str] = field(default_factory=dict)
    raw_extinf: str = ""
    raw_vlcopt: List[str] = field(default_factory=list)


@dataclass
class GroupedEvent:
    event_id: str
    category: str
    league: str
    team1: str
    team2: str
    logo_url: Optional[str]
    streams: List[dict] = field(default_factory=list)


PLACEHOLDER_LOGO_HOSTS = ("files.catbox.moe", "static.vecteezy.com", "1000logos.net")
LEAGUE_LOGO_HINTS = ("/leaguelogos/", "/teamlogos/leagues/")


def is_usable_event_logo(url: Optional[str]) -> bool:
    if not url or not is_valid_http_url(url):
        return False
    lower = url.lower()
    host = (urllib.parse.urlparse(lower).netloc or "").split(":", 1)[0]
    if any(host == p or host.endswith("." + p) for p in PLACEHOLDER_LOGO_HOSTS):
        return False
    if any(hint in lower for hint in LEAGUE_LOGO_HINTS):
        return False
    return True


def _ssl_context() -> ssl.SSLContext:
    return ssl.create_default_context()


def is_valid_http_url(raw: str) -> bool:
    s = (raw or "").strip()
    if not s:
        return False
    try:
        parsed = urllib.parse.urlparse(s)
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def is_blocked_dash(url: str) -> bool:
    lower = url.lower()
    path = lower.split("?", 1)[0].split("#", 1)[0]
    return path.endswith(".mpd") or "/api/dash" in path


def normalize_url(url: str) -> str:
    """Normalize scheme/host case while preserving exact path and query tokens."""
    s = (url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(s)
    except ValueError:
        return s
    if not parsed.scheme or not parsed.netloc:
        return s
    return urllib.parse.urlunsplit(
        (parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, parsed.query, "")
    )


def normalize_team(raw: str) -> str:
    text = unicodedata.normalize("NFKD", raw or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = NON_ALNUM_RE.sub(" ", text.lower())
    tokens = [tok for tok in text.split() if tok not in CLUB_TOKENS]
    return WS_RE.sub(" ", " ".join(tokens)).strip()


def event_merge_key(category: str, team1: str, team2: str) -> Optional[Tuple[str, Tuple[str, str]]]:
    cat = (category or "").strip().lower()
    n1 = normalize_team(team1)
    n2 = normalize_team(team2)
    if not cat or not n1 or not n2:
        return None
    pair = (n1, n2) if n1 <= n2 else (n2, n1)
    return (cat, pair)


def find_header_comma(line: str) -> int:
    in_quotes = False
    for idx, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            return idx
    return -1


def parse_m3u(content: str) -> List[M3uEntry]:
    if not content:
        return []
    entries: List[M3uEntry] = []
    seen_urls = set()

    pending_name = ""
    pending_tvg_id: Optional[str] = None
    pending_logo: Optional[str] = None
    pending_group = "Live Events"
    pending_headers: Dict[str, str] = {}
    pending_extinf = ""
    pending_vlcopt: List[str] = []
    has_extinf = False

    def reset() -> None:
        nonlocal pending_name, pending_tvg_id, pending_logo, pending_group
        nonlocal pending_headers, pending_extinf, pending_vlcopt, has_extinf
        pending_name = ""
        pending_tvg_id = None
        pending_logo = None
        pending_group = "Live Events"
        pending_headers = {}
        pending_extinf = ""
        pending_vlcopt = []
        has_extinf = False

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        upper = line.upper()
        if upper.startswith("#EXTINF:"):
            reset()
            comma = find_header_comma(line)
            header_part = line[:comma] if comma >= 0 else line
            pending_name = line[comma + 1 :].strip() if comma >= 0 else ""
            attrs = {m.group(1).lower(): m.group(2).strip() for m in ATTR_RE.finditer(header_part)}
            pending_tvg_id = attrs.get("tvg-id") or None
            logo = attrs.get("tvg-logo") or ""
            pending_logo = logo if is_valid_http_url(logo) else None
            pending_group = attrs.get("group-title") or "Live Events"
            pending_extinf = line
            has_extinf = True
        elif upper.startswith("#EXTVLCOPT:"):
            if not has_extinf:
                continue
            opt = line.split(":", 1)[1].strip()
            if "=" in opt:
                key, value = opt.split("=", 1)
                key = key.strip().lower()
                value = value.strip()
                if value:
                    if key == "http-user-agent":
                        pending_headers["User-Agent"] = value
                    elif key in ("http-referrer", "http-referer"):
                        pending_headers["Referer"] = value
                    elif key == "http-origin":
                        pending_headers["Origin"] = value
                    pending_vlcopt.append(line)
        elif line.startswith("#"):
            # Skip #EXTM3U, #KODIPROP, and comments.
            continue
        else:
            if has_extinf and is_valid_http_url(line) and not is_blocked_dash(line):
                norm = normalize_url(line)
                if norm not in seen_urls:
                    seen_urls.add(norm)
                    name = pending_name or pending_tvg_id or f"Channel {len(entries) + 1}"
                    entries.append(
                        M3uEntry(
                            name=name,
                            tvg_id=pending_tvg_id,
                            logo_url=pending_logo,
                            group_title=pending_group,
                            url=line,
                            headers=dict(pending_headers),
                            raw_extinf=pending_extinf,
                            raw_vlcopt=list(pending_vlcopt),
                        )
                    )
            reset()
    return entries


def classify_event_category(tvg_id: Optional[str], league: str, raw_title: str) -> str:
    tid = (tvg_id or "").lower()
    league_norm = unicodedata.normalize("NFKD", league or "")
    league_lower = "".join(ch for ch in league_norm if not unicodedata.combining(ch)).lower()
    haystack_norm = unicodedata.normalize("NFKD", f"{league} {raw_title}")
    haystack = "".join(ch for ch in haystack_norm if not unicodedata.combining(ch)).lower()
    if "cricket" in league_lower or "cricket" in tid:
        return "Cricket"
    if any(hint in league_lower for hint in BASKETBALL_LEAGUE_HINTS) or "basketball" in tid or "nba" in tid:
        return "Basketball"
    if any(hint in league_lower for hint in OTHER_SPORTS_HINTS) or any(hint in haystack for hint in ("american football", "fiesta bowl", "darts pdc")):
        return "Other Sports"
    if "soccer" in tid or any(hint in haystack for hint in FOOTBALL_LEAGUE_HINTS):
        return "Football"
    if any(hint in haystack for hint in BASKETBALL_LEAGUE_HINTS):
        return "Basketball"
    return "Other Sports"


def stream_type_for_url(url: str) -> str:
    lower = url.lower()
    if ".m3u8" in lower or "%2em3u8" in lower or "format=hls" in lower or "type=m3u8" in lower:
        return "m3u8"
    path = lower.split("?", 1)[0].split("#", 1)[0]
    if path.endswith(".ts") or path.endswith(".mpegts"):
        return "ts"
    return "hls"


def parse_event_title(raw_name: str) -> Tuple[str, str, Optional[str], Optional[str]]:
    """
    Returns (league, event_title, channel_label, source_tag).
    Example: "[Premier League] Aston Villa vs Liverpool | ESPN (STRMXHD)"
      -> ("Premier League", "Aston Villa vs Liverpool", "ESPN", "STRMXHD")
    Example: "[Premier League] Aston Villa vs Liverpool 1 (STRM85X)"
      -> ("Premier League", "Aston Villa vs Liverpool", "Feed 1", "STRM85X")
    """
    match = EVENT_TITLE_RE.match((raw_name or "").strip())
    if not match:
        return ("Live Events", (raw_name or "").strip(), None, None)
    league = match.group(1).strip()
    body = match.group(2).strip()
    channel = match.group(3).strip() if match.group(3) else None
    source_tag = match.group(4).strip() if match.group(4) else None

    if channel is None:
        mirror_match = TRAILING_MIRROR_RE.search(body)
        if mirror_match and VS_OR_AT_RE.search(body):
            num = mirror_match.group(0).strip()
            body = body[: mirror_match.start()].strip()
            channel = f"Feed {num}"
    return (league, body, channel, source_tag)


def split_teams(event_title: str) -> Tuple[str, str]:
    parts = VS_SPLIT_RE.split(event_title, maxsplit=1)
    if len(parts) == 2:
        return (parts[0].strip(), parts[1].strip())
    at_parts = re.split(r"\s+at\s+", event_title, maxsplit=1, flags=re.IGNORECASE)
    if len(at_parts) == 2:
        return (at_parts[0].strip(), at_parts[1].strip())
    return (event_title.strip(), "")


def make_event_id(category: str, league: str, team1: str, team2: str) -> str:
    base = f"{category}|{league}|{normalize_team(team1) or team1.lower()}|{normalize_team(team2) or team2.lower()}"
    digest = hashlib.sha1(base.encode("utf-8")).hexdigest()[:10]
    slug = re.sub(r"[^a-z0-9]+", "_", f"{team1}_{team2}".lower()).strip("_")[:28] or "event"
    return f"{DOMS9_EVENT_PREFIX}{slug}_{digest}"


def build_stream_label(channel: Optional[str], source_tag: Optional[str], fallback_index: int) -> str:
    if channel:
        return channel
    if source_tag:
        return f"Live Stream ({source_tag})"
    return f"Live Stream {fallback_index}"


def group_events(entries: Sequence[M3uEntry]) -> List[GroupedEvent]:
    grouped: Dict[str, GroupedEvent] = {}
    merge_index: Dict[Tuple[str, Tuple[str, str]], str] = {}

    for entry in entries:
        league, event_title, channel, source_tag = parse_event_title(entry.name)
        category = classify_event_category(entry.tvg_id, league, entry.name)
        team1, team2 = split_teams(event_title)
        mkey = event_merge_key(category, team1, team2)
        if mkey is not None and mkey in merge_index:
            group_key = merge_index[mkey]
        else:
            group_key = make_event_id(category, league, team1, team2)
            if mkey is not None:
                merge_index[mkey] = group_key

        ev = grouped.get(group_key)
        if ev is None:
            ev = GroupedEvent(
                event_id=group_key,
                category=category,
                league=league,
                team1=team1,
                team2=team2,
                logo_url=entry.logo_url,
            )
            grouped[group_key] = ev
        elif not ev.logo_url and entry.logo_url:
            ev.logo_url = entry.logo_url

        quality_match = QUALITY_RE.search(entry.name)
        quality = quality_match.group(1).upper() if quality_match else "Live"
        stream_obj = {
            "title": build_stream_label(channel, source_tag, len(ev.streams) + 1),
            "quality": quality,
            "type": stream_type_for_url(entry.url),
            "url": entry.url,
            "_source": DOMS9_SOURCE_TAG,
        }
        if entry.headers:
            stream_obj["headers"] = dict(entry.headers)

        existing_urls = {normalize_url(s["url"]) for s in ev.streams}
        if normalize_url(entry.url) not in existing_urls:
            ev.streams.append(stream_obj)

    return list(grouped.values())


def strip_doms9_from_matches(matches: Sequence[dict]) -> List[dict]:
    cleaned: List[dict] = []
    for match in matches:
        mid = str(match.get("id", ""))
        if mid.startswith(DOMS9_EVENT_PREFIX):
            continue
        item = dict(match)
        streams = item.get("stream_ads")
        if isinstance(streams, list):
            item["stream_ads"] = [s for s in streams if s.get("_source") != DOMS9_SOURCE_TAG]
        cleaned.append(item)
    return cleaned


def _match_in_merge_window(match: dict, now_ms: int) -> bool:
    if str(match.get("meta_keywords", "")).strip().upper() == "LIVE":
        return True
    start_ms = match.get("start_timestamp_ms")
    if isinstance(start_ms, (int, float)) and start_ms > 0:
        return abs(now_ms - int(start_ms)) <= MERGE_WINDOW_MS
    return False


def _strip_internal_fields(streams: Sequence[dict]) -> List[dict]:
    out: List[dict] = []
    for s in streams:
        obj = {
            "title": s["title"],
            "quality": s.get("quality") or "Live",
            "type": s.get("type") or "m3u8",
            "url": s["url"],
        }
        if s.get("headers"):
            obj["headers"] = dict(s["headers"])
        if s.get("_source") == DOMS9_SOURCE_TAG:
            obj["_source"] = DOMS9_SOURCE_TAG
        out.append(obj)
    return out


ESPN_SCOREBOARD_SLUGS: Tuple[Tuple[str, str], ...] = (
    ("Football", "soccer/eng.1"),
    ("Football", "soccer/eng.2"),
    ("Football", "soccer/esp.1"),
    ("Football", "soccer/ita.1"),
    ("Football", "soccer/ger.1"),
    ("Football", "soccer/fra.1"),
    ("Football", "soccer/uefa.champions"),
    ("Football", "soccer/uefa.europa"),
    ("Football", "soccer/usa.1"),
    ("Football", "soccer/ksa.1"),
    ("Basketball", "basketball/nba"),
    ("Basketball", "basketball/wnba"),
    ("Other Sports", "football/nfl"),
    ("Other Sports", "football/college-football"),
    ("Other Sports", "hockey/nhl"),
    ("Other Sports", "baseball/mlb"),
)


@dataclass
class EspnGameInfo:
    state: str  # "pre", "in", or "post"
    start_timestamp_ms: Optional[int]
    team_logos: Dict[str, str] = field(default_factory=dict)
    detail: str = ""


def _parse_iso_to_ms(raw_iso: Optional[str]) -> Optional[int]:
    if not raw_iso:
        return None
    try:
        iso = raw_iso.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return None


def _team_name_variants(team_obj: dict) -> List[str]:
    candidates = [
        team_obj.get("displayName") or "",
        team_obj.get("shortDisplayName") or "",
        team_obj.get("name") or "",
        f"{team_obj.get('location') or ''} {team_obj.get('name') or ''}".strip(),
    ]
    out: List[str] = []
    seen = set()
    for raw in candidates:
        norm = normalize_team(raw)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
        if norm.startswith("la "):
            expanded = "los angeles " + norm[3:]
            if expanded not in seen:
                seen.add(expanded)
                out.append(expanded)
    return out


def index_espn_events(
    category: str,
    payload: dict,
    target_index: Dict[Tuple[str, Tuple[str, str]], EspnGameInfo],
) -> None:
    cat = category.strip().lower()
    for event in payload.get("events") or []:
        comps = event.get("competitions") or []
        if not comps:
            continue
        comp = comps[0]
        competitors = comp.get("competitors") or []
        if len(competitors) < 2:
            continue
        status_type = (event.get("status") or {}).get("type") or {}
        state = str(status_type.get("state") or "").strip().lower()
        if state not in ("pre", "in", "post"):
            if status_type.get("completed") is True:
                state = "post"
            else:
                continue
        detail = str(status_type.get("shortDetail") or status_type.get("detail") or "").strip()
        start_ms = _parse_iso_to_ms(event.get("date"))

        t1 = competitors[0].get("team") or {}
        t2 = competitors[1].get("team") or {}
        v1 = _team_name_variants(t1)
        v2 = _team_name_variants(t2)
        if not v1 or not v2:
            continue

        logos: Dict[str, str] = {}
        logo1 = t1.get("logo")
        logo2 = t2.get("logo")
        if logo1 and is_valid_http_url(logo1):
            for v in v1:
                logos[v] = logo1
        if logo2 and is_valid_http_url(logo2):
            for v in v2:
                logos[v] = logo2

        info = EspnGameInfo(state=state, start_timestamp_ms=start_ms, team_logos=logos, detail=detail)
        for a in v1:
            for b in v2:
                pair = (a, b) if a <= b else (b, a)
                key = (cat, pair)
                existing = target_index.get(key)
                # Prefer an active/scheduled game over an older completed one if both appear in [-1, 0, +1].
                if existing is None or (existing.state == "post" and state in ("in", "pre")) or (existing.state == "pre" and state == "in"):
                    target_index[key] = info


def _fetch_espn_scoreboard(category: str, slug: str, date_str: str, timeout: int = 8) -> Tuple[str, Optional[dict]]:
    url = f"https://site.api.espn.com/apis/site/v2/sports/{slug}/scoreboard?dates={date_str}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; sports-iptv-merger/1.0)"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
            if resp.status == 200:
                return (category, json.loads(resp.read().decode("utf-8", errors="replace")))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return (category, None)
    return (category, None)


def fetch_espn_index(now_ms: int) -> Dict[Tuple[str, Tuple[str, str]], EspnGameInfo]:
    now_dt = datetime.datetime.fromtimestamp(now_ms / 1000.0, tz=datetime.timezone.utc)
    dates = [(now_dt + datetime.timedelta(days=offset)).strftime("%Y%m%d") for offset in (-1, 0, 1)]
    index: Dict[Tuple[str, Tuple[str, str]], EspnGameInfo] = {}
    tasks = [(cat, slug, d) for cat, slug in ESPN_SCOREBOARD_SLUGS for d in dates]
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futures = [pool.submit(_fetch_espn_scoreboard, cat, slug, d) for cat, slug, d in tasks]
        for fut in concurrent.futures.as_completed(futures):
            cat, payload = fut.result()
            if payload:
                index_espn_events(cat, payload, index)
    return index


def lookup_espn_game(
    ev: GroupedEvent,
    espn_index: Optional[Dict[Tuple[str, Tuple[str, str]], EspnGameInfo]],
) -> Optional[EspnGameInfo]:
    if not espn_index:
        return None
    mkey = event_merge_key(ev.category, ev.team1, ev.team2)
    if mkey is None:
        return None
    return espn_index.get(mkey)


def merge_events_into_matches(
    existing_matches: Sequence[dict],
    events: Sequence[GroupedEvent],
    now_ms: int,
    espn_index: Optional[Dict[Tuple[str, Tuple[str, str]], EspnGameInfo]] = None,
) -> Tuple[List[dict], int, int]:
    """
    Returns (merged_matches, merged_into_existing_count, standalone_added_count).
    """
    base_matches = strip_doms9_from_matches(existing_matches)
    key_to_idx: Dict[Tuple[str, Tuple[str, str]], int] = {}
    for idx, match in enumerate(base_matches):
        if not _match_in_merge_window(match, now_ms):
            continue
        mkey = event_merge_key(
            str(match.get("category", "")),
            str(match.get("team1", "")),
            str(match.get("team2", "")),
        )
        if mkey is not None and mkey not in key_to_idx:
            key_to_idx[mkey] = idx

    merged_count = 0
    standalone: List[dict] = []
    for ev in events:
        if not ev.streams:
            continue
        mkey = event_merge_key(ev.category, ev.team1, ev.team2)
        target_idx = key_to_idx.get(mkey) if mkey is not None else None
        if target_idx is not None:
            target = base_matches[target_idx]
            existing_streams = list(target.get("stream_ads") or [])
            seen_urls = set()
            combined: List[dict] = []
            for s in _strip_internal_fields(ev.streams):
                nu = normalize_url(s["url"])
                if nu not in seen_urls:
                    seen_urls.add(nu)
                    combined.append(s)
            for s in existing_streams:
                nu = normalize_url(str(s.get("url", "")))
                if nu and nu not in seen_urls:
                    seen_urls.add(nu)
                    combined.append(s)
            target["stream_ads"] = combined
            merged_count += 1
        else:
            espn_info = lookup_espn_game(ev, espn_index)
            if espn_info is not None and espn_info.state == "post":
                # Drop stale events that ESPN already marks FULL_TIME / FINAL.
                continue

            if espn_info is not None:
                meta_keywords = "LIVE" if espn_info.state == "in" else "UPCOMING"
                start_ts_ms = espn_info.start_timestamp_ms
                n1 = normalize_team(ev.team1)
                n2 = normalize_team(ev.team2)
                logo1 = espn_info.team_logos.get(n1)
                logo2 = espn_info.team_logos.get(n2)
                description = espn_info.detail
            else:
                meta_keywords = "LIVE"
                start_ts_ms = None
                # doms9 attaches league/placeholder images rather than team crests;
                # leave logo1/logo2 null for two-team matchups so clients fetch real crests.
                logo1 = None if ev.team2 else (ev.logo_url if is_usable_event_logo(ev.logo_url) else None)
                logo2 = None
                description = ""

            standalone.append(
                {
                    "id": ev.event_id,
                    "category": ev.category,
                    "event_name": ev.league,
                    "league_priority": 15 if ev.category in ("Football", "Basketball") else 25,
                    "team1": ev.team1,
                    "team2": ev.team2,
                    "logo1": logo1,
                    "logo2": logo2,
                    "date": None,
                    "time": None,
                    "start_timestamp_ms": start_ts_ms,
                    "timezone": "UTC",
                    "description": description,
                    "meta_keywords": meta_keywords,
                    "official_tv": [],
                    "stream_ads": _strip_internal_fields(ev.streams),
                }
            )

    return (base_matches + standalone, merged_count, len(standalone))


def strip_m3u_marker_block(content: str) -> str:
    lines = content.splitlines()
    out: List[str] = []
    inside = False
    for line in lines:
        stripped = line.strip()
        if stripped == M3U_MARKER_START:
            inside = True
            continue
        if stripped == M3U_MARKER_END:
            inside = False
            continue
        if not inside:
            out.append(line)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out)


def _rewrite_group_title(extinf_line: str, new_group: str) -> str:
    if re.search(r'group-title="[^"]*"', extinf_line, re.IGNORECASE):
        return re.sub(r'group-title="[^"]*"', f'group-title="{new_group}"', extinf_line, count=1, flags=re.IGNORECASE)
    comma = find_header_comma(extinf_line)
    if comma >= 0:
        return f'{extinf_line[:comma]} group-title="{new_group}"{extinf_line[comma:]}'
    return f'{extinf_line} group-title="{new_group}"'


def merge_channels_into_m3u(existing_m3u: str, base_entries: Sequence[M3uEntry]) -> Tuple[str, int]:
    cleaned = strip_m3u_marker_block(existing_m3u)
    existing_urls = {
        normalize_url(line.strip())
        for line in cleaned.splitlines()
        if line.strip() and not line.strip().startswith("#")
    }

    # Sports networks first, then alphabetical by name.
    ordered = sorted(
        base_entries,
        key=lambda e: (0 if FEATURED_SPORTS_RE.search(e.name) else 1, e.name.lower()),
    )

    block_lines: List[str] = []
    added = 0
    for entry in ordered:
        nu = normalize_url(entry.url)
        if nu in existing_urls:
            continue
        existing_urls.add(nu)
        extinf = _rewrite_group_title(entry.raw_extinf, "Featured TV")
        block_lines.append(extinf)
        block_lines.extend(entry.raw_vlcopt)
        block_lines.append(entry.url)
        added += 1

    if not block_lines:
        return (cleaned + "\n", 0)

    merged = "\n".join(
        [
            cleaned,
            "",
            M3U_MARKER_START,
            *block_lines,
            M3U_MARKER_END,
            "",
        ]
    )
    return (merged, added)


def fetch_with_fallback(filename: str, mirrors: Sequence[str], timeout: int = 20) -> Optional[str]:
    ctx = _ssl_context()
    for base in mirrors:
        url = f"{base.rstrip('/')}/{filename.lstrip('/')}"
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; sports-iptv-merger/1.0)", "Accept": "*/*"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                if resp.status == 200:
                    body = resp.read().decode("utf-8", errors="replace")
                    if body.strip():
                        print(f"[doms9] Fetched {filename} from {base} ({len(body)} bytes)")
                        return body
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            print(f"[doms9] Mirror failed for {url}: {exc}", file=sys.stderr)
    return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Merge doms9/iptv into sports-iptv output files.")
    parser.add_argument("--output-dir", default="output", help="Directory containing matches.json and sports_all.m3u")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and report stats without modifying files")
    args = parser.parse_args(argv)

    import time

    now_ms = int(time.time() * 1000)
    matches_path = os.path.join(args.output_dir, "matches.json")
    channels_path = os.path.join(args.output_dir, "sports_all.m3u")

    events_raw = fetch_with_fallback("events.m3u8", DOMS9_MIRRORS)
    if events_raw and os.path.isfile(matches_path):
        event_entries = parse_m3u(events_raw)
        grouped = group_events(event_entries)
        espn_index = fetch_espn_index(now_ms)
        with open(matches_path, encoding="utf-8") as fh:
            existing_matches = json.load(fh)
        merged_matches, merged_cnt, standalone_cnt = merge_events_into_matches(
            existing_matches, grouped, now_ms, espn_index=espn_index
        )
        dropped_cnt = len(grouped) - merged_cnt - standalone_cnt
        print(
            f"[doms9] events.m3u8: entries={len(event_entries)} grouped={len(grouped)} "
            f"merged_into_existing={merged_cnt} standalone_added={standalone_cnt} "
            f"dropped_finished={dropped_cnt} espn_keys={len(espn_index)} total={len(merged_matches)}"
        )
        if not args.dry_run:
            with open(matches_path, "w", encoding="utf-8") as fh:
                json.dump(merged_matches, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
    elif not events_raw:
        print("[doms9] Warning: events.m3u8 unavailable from all mirrors; leaving matches.json unchanged.", file=sys.stderr)

    base_raw = fetch_with_fallback("base.m3u8", DOMS9_MIRRORS)
    if base_raw and os.path.isfile(channels_path):
        base_entries = parse_m3u(base_raw)
        with open(channels_path, encoding="utf-8") as fh:
            existing_m3u = fh.read()
        merged_m3u, added_cnt = merge_channels_into_m3u(existing_m3u, base_entries)
        print(f"[doms9] base.m3u8: parsed={len(base_entries)} featured_tv_added={added_cnt}")
        if not args.dry_run:
            with open(channels_path, "w", encoding="utf-8") as fh:
                fh.write(merged_m3u)
    elif not base_raw:
        print("[doms9] Warning: base.m3u8 unavailable from all mirrors; leaving sports_all.m3u unchanged.", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
