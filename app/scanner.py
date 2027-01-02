"""
scanner.py - The scan loop.

Orchestrates one scan:
    1. Query Jackett for each watchlist team name and alias.
    2. Filter results by date (today or yesterday, local timezone).
    3. Filter results by team (case-insensitive substring against watchlist).
    4. Dedup by GUID.
    5. Hand matching releases to qBittorrent.
"""

import re
import logging
import threading
from datetime import date, timedelta

from app.database import (
    get_watchlist,
    is_grabbed,
    record_grab,
    expire_old_grabs,
    is_game_grabbed,
    record_excluded,
    is_game_excluded,
    get_setting,
)
from app.jackett import JackettClient
from app.qbittorrent import QBittorrentClient
from app.channels import ChannelsClient
from urllib.parse import quote

logger = logging.getLogger("gametimarr.scanner")

DATE_PATTERN = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\b")

# Jackett indexer ids, lowercased (from <jackettindexer id="...">).
# 720pier's id is assumed; fix in one place when the site returns and we
# can confirm it from the Torznab XML.
SOURCE_720PIER = "pier720"
SOURCE_SPORTSCULT = "sportscult"

def _clean(text: str, limit: int = 300) -> str:
    """Sanitize a title/name for logging: collapse newlines, cap length."""
    s = (text or "").replace("\n", " ").replace("\r", " ")
    return s[:limit]

# Only one scan may run at a time. Prevents concurrent scans (e.g. a manual
# trigger overlapping a scheduled run) from both passing the dedup checks
# before either writes its record_grab row, which would cause duplicate
# add_torrent calls.
_scan_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Date logic
# ---------------------------------------------------------------------------

def target_dates() -> set:
    today = date.today()
    yesterday = today - timedelta(days=1)
    return {
        today.strftime("%d.%m.%Y"),
        yesterday.strftime("%d.%m.%Y"),
    }


def parse_date(title: str) -> str:
    match = DATE_PATTERN.search(title)
    return match.group(1) if match else ""


def matches_date(title: str) -> bool:
    parsed = parse_date(title)
    if not parsed:
        return False
    return parsed in target_dates()


# ---------------------------------------------------------------------------
# Network logic
# ---------------------------------------------------------------------------

LANGUAGE_CODES = {"en", "de", "fr", "pt", "es", "it", "nl", "ru", "ja", "ko", "zh"}


def parse_network(title: str) -> str:
    """Extract the network from the trailing [...] bracket of a title.

    Returns '' if no network can be determined.
    """
    match = re.search(r"\[([^\]]*)\]\s*$", title)
    if not match:
        return ""

    contents = match.group(1)
    tokens = re.split(r"[,/]", contents)
    tokens = [t.strip() for t in tokens if t.strip()]

    if not tokens:
        return ""

    candidate = tokens[-1]

    # Reject language codes (EN, DE, FR, ...)
    if len(candidate) <= 3 and candidate.lower() in LANGUAGE_CODES:
        return ""

    return candidate

_NETWORK_ALIASES = {
    "snf": "nbc",
    "mnf": "espn",
    "tnf": "nfln",
    "espn on abc": "abc",
}


def _normalize_network(name: str) -> str:
    n = (name or "").strip().lower()
    return _NETWORK_ALIASES.get(n, n)

# ---------------------------------------------------------------------------
# Source dispatch
# ---------------------------------------------------------------------------

def _parse_date_for(title: str, source: str) -> str:
    """Dispatch date parsing by source."""
    if source == SOURCE_SPORTSCULT:
        from app.sportscult import parse_date as sc_parse_date
        return sc_parse_date(title)
    return parse_date(title)


def _matches_date_for(title: str, source: str) -> bool:
    """Dispatch date-match check by source."""
    if source == SOURCE_SPORTSCULT:
        from app.sportscult import matches_date as sc_matches_date
        return sc_matches_date(title)
    return matches_date(title)


def _parse_teams_for(title: str, source: str) -> tuple:
    """Dispatch team parsing by source."""
    if source == SOURCE_SPORTSCULT:
        from app.sportscult import parse_teams as sc_parse_teams
        return sc_parse_teams(title)
    return parse_teams(title)


def _parse_network_for(title: str, source: str) -> str:
    """Dispatch network parsing by source."""
    if source == SOURCE_SPORTSCULT:
        from app.sportscult import parse_network as sc_parse_network
        return sc_parse_network(title)
    return parse_network(title)


# SportsCult ignores q= and always returns the newest 100 releases.
# Cache one response per SportsCult URL per scan, so the list is fetched
# one time instead of one time for each watchlist term.
_sportscult_cache = {}


def _reset_sportscult_cache() -> None:
    _sportscult_cache.clear()


async def _query_sportscult(sportscult_url: str, query: str) -> list:
    """Query a SportsCult Torznab URL.

    SportsCult ignores the search term, so the URL is fetched once per
    scan and the same releases are returned for every term.
    Returns parsed releases tagged source='sportscult'.
    """
    from app.jackett import JackettClient

    cached = _sportscult_cache.get(sportscult_url)
    if cached is not None:
        return [dict(r) for r in cached]

    separator = "&" if "?" in sportscult_url else "?"
    url = f"{sportscult_url}{separator}t=search&q={quote(query)}&limit=100"

    client = JackettClient()
    content = await client._request(url)
    if not content:
        return []

    releases = client._parse_torznab_response(content)
    for r in releases:
        r["source"] = SOURCE_SPORTSCULT
    _sportscult_cache[sportscult_url] = releases
    return [dict(r) for r in releases]


def parse_teams(title: str) -> tuple:
    """Extract the two team names from the title, normalized.

    Returns (team_a, team_b, ranked) where team_a/team_b are sorted
    alphabetically and ranked is the count of teams that carried a (NN)
    prefix (0, 1, or 2). Returns ("", "", 0) if the matchup can't be
    parsed.
    """
    match = re.search(r" / (\d{2}\.\d{2}\.\d{4}) / (.+?) \[", title)
    if not match:
        return ("", "", 0)

    matchup = match.group(2)

    if " @ " in matchup:
        away, home = matchup.split(" @ ", 1)
    elif " vs " in matchup:
        away, home = matchup.split(" vs ", 1)
    else:
        return ("", "", 0)

    def has_rank(name: str) -> bool:
        return bool(re.match(r"^\(\d+\)\s*", name))

    ranked = int(has_rank(away)) + int(has_rank(home))

    def normalize(name: str) -> str:
        name = re.sub(r"^\(\d+\)\s*", "", name)   # strip (11)
        return name.strip().lower()

    teams = sorted([normalize(away), normalize(home)])
    return (teams[0], teams[1], ranked)

def build_game_key(parsed_date: str, team_a: str, team_b: str) -> str:
    """Build the dedup key: date + both teams.

    Returns '' if any component is missing, which makes the caller
    skip the game-key check for that release.
    """
    if not parsed_date or not team_a or not team_b:
        return ""
    return f"{parsed_date}|{team_a}|{team_b}"


def _same_team_name(x: str, y: str) -> bool:
    """True if two parsed team names are the same team.

    'baylor' and 'baylor bears' are the same team. Same rules as the
    database dedup check: prefix match plus small typo tolerance.
    """
    if not x or not y:
        return False
    if x == y:
        return True
    if x.startswith(y + " ") or y.startswith(x + " "):
        return True
    if len(x) >= 6 and len(y) >= 6:
        import difflib
        if difflib.SequenceMatcher(None, x, y).ratio() >= 0.9:
            return True
    return False


# ---------------------------------------------------------------------------
# Team logic
# ---------------------------------------------------------------------------


def matches_teams(title: str, source: str = "") -> list:
    """Return ALL watchlist entries that match this title.

    A release can match multiple entries (e.g. 'All' plus an individual
    team). Each matching entry is evaluated independently when deciding
    whether to grab; this function does not pick a winner.
    """
    entries = get_watchlist()
    if not entries:
        return []

    title_lower = title.lower()
    matched = []

    for entry in entries:
        sport = entry.get("sport", "").strip().lower()
        if sport and not title_lower.startswith(sport + " "):
            continue

        team = entry.get("team", "").strip()
        team_lower = team.lower()

        # Reserved keyword: Top 25
        if team_lower == "top 25":
            if sport != "ncaaf":
                continue  # invalid, already warned at query build
            _, _, ranked = _parse_teams_for(title, source)
            if ranked == 2:
                matched.append(entry)
            continue

        # Reserved keyword: ALL
        if team_lower == "all":
            if sport not in ("nfl", "ncaaf"):
                continue  # invalid, already warned at query build
            team_a, team_b, _ = _parse_teams_for(title, source)
            if team_a and team_b:
                matched.append(entry)
            continue

        # Reserved keyword: NCAAF (NCAAF-only catch-all, coexists with ALL)
        if team_lower == "ncaaf":
            if sport != "ncaaf":
                continue  # invalid, already warned at query build
            team_a, team_b, _ = _parse_teams_for(title, source)
            if team_a and team_b:
                matched.append(entry)
            continue

        if team_lower and team_lower in title_lower:
            matched.append(entry)
            continue

        aliases = entry.get("aliases", "")
        for alias in aliases.split(","):
            alias = alias.strip().lower()
            if alias and alias in title_lower:
                matched.append(entry)
                break

    return matched


# ---------------------------------------------------------------------------
# Channels DVR matching
# ---------------------------------------------------------------------------

def _normalize(name: str) -> str:
    return " ".join((name or "").strip().lower().split())


def _resolve_team(name: str, channels_team: str) -> bool:
    """Resolve a tracker/team name to a Channels team name.

    Rules (in order):
      * exact equality (case-insensitive)
      * Channels name is a LEADING token-prefix of the tracker name,
        i.e. "georgia bulldogs" resolves to "georgia", and
        "texas longhorn" resolves to "texas".
    A bare "texas" does NOT resolve to "north texas", because "north texas"
    is not a leading prefix of "texas".
    """
    n = _normalize(name)
    c = _normalize(channels_team)
    if not n or not c:
        return False
    if n == c:
        return True
    return n.startswith(c + " ")


def _dates_match(candidate_date: str, recording_date: str) -> bool:
    """Compare a 'DD.MM.YYYY' tracker date to a 'YYYY-MM-DD' Channels date.

    Returns True if within ±1 day (TZ tolerance), or if either date is
    missing (fail-open: never block a grab because a date is unknown).
    """
    from datetime import datetime

    if not candidate_date or not recording_date:
        return True

    try:
        a = datetime.strptime(candidate_date, "%d.%m.%Y").date()
    except ValueError:
        return True
    try:
        b = datetime.strptime(recording_date, "%Y-%m-%d").date()
    except ValueError:
        return True

    return abs((a - b).days) <= 1


def _dvr_has_game(title: str, matched_entries: list, channels_games: list, source: str = "") -> str:
    team_a, team_b, _ = _parse_teams_for(title, source)
    if not (team_a and team_b):
        return ""

    candidate_date = _parse_date_for(title, source)

    # Names for the followed team(s), from watchlist entries. dvr_name is
    # treated as an exact alias; the entry's team name is also allowed.
    watch_names = []
    for entry in matched_entries:
        team_lower = _normalize(entry.get("team", ""))
        if team_lower in ("all", "top 25", "ncaaf"):
            continue
        dvr_name = _normalize(entry.get("dvr_name", ""))
        if dvr_name:
            watch_names.append(dvr_name)
        if team_lower:
            watch_names.append(team_lower)

    def side_matches(channels_team: str, title_team: str) -> bool:
        # 1) The title's own team name (leading-token resolver).
        if _resolve_team(title_team, channels_team):
            return True
        # 2) Any watched team name / dvr_name (exact or leading-token).
        for name in watch_names:
            if _resolve_team(name, channels_team):
                return True
        return False

    for rec in channels_games:
        rec_teams = rec.get("teams") or []
        if len(rec_teams) < 2:
            continue
        rec_date = rec.get("date", "")

        if not _dates_match(candidate_date, rec_date):
            continue

        c0, c1 = rec_teams[0], rec_teams[1]
        if c0 == c1:
            continue

        for ca, cb in ((c0, c1), (c1, c0)):
            if side_matches(ca, team_a) and side_matches(cb, team_b):
                return " at ".join(rec_teams)

    return ""


# ---------------------------------------------------------------------------
# Scan orchestration
# ---------------------------------------------------------------------------


def _log_scan_complete(summary: dict, tail: str) -> None:
    """Log the one-line scan summary. Every scan ending uses this helper."""
    logger.info(
        f"Scan complete: {summary['items']} items, "
        f"{summary['date_passed']} date-passed, "
        f"{summary['condensed']} condensed, "
        f"{summary['no_team_match']} no-team-match, "
        f"{summary['excluded']} excluded, "
        f"{summary['skipped_dvr']} dvr-skipped, "
        f"{summary['already_grabbed']} already-grabbed, "
        f"{summary['already_excluded']} already-excluded, "
        f"{summary['already_queued']} already-queued, {tail}"
    )

async def scan_once() -> dict:
    summary = {"items": 0, "matched": 0, "grabbed": 0, "errors": 0, "skipped_dvr": 0,
               "date_passed": 0, "no_team_match": 0, "excluded": 0,
               "already_grabbed": 0, "already_excluded": 0, "already_queued": 0, "condensed": 0}

    if not _scan_lock.acquire(blocking=False):
        logger.info("Scan skipped: another scan is already running")
        summary["already_running"] = True
        return summary

    qbit = QBittorrentClient()
    try:
        return await _scan_once_locked(summary, qbit)
    finally:
        await qbit.close()
        _scan_lock.release()

async def _scan_once_locked(summary: dict, qbit: QBittorrentClient) -> dict:
    _reset_sportscult_cache()
    jackett = JackettClient()
    if not jackett.is_configured():
        logger.warning("Scan skipped: Jackett not configured")
        return summary

    if not qbit.is_configured():
        logger.warning("Scan skipped: qBittorrent not configured")
        return summary

    channels = ChannelsClient()
    channels_games = []
    channels_trashed = []
    if channels.is_configured():
        all_channels_games = await channels.get_recorded_games()
        channels_games = [g for g in all_channels_games if not g.get("deleted")]
        channels_trashed = [g for g in all_channels_games if g.get("deleted")]
        logger.info(
            f"Channels: {len(channels_games)} recorded sports events "
            f"({len(channels_trashed)} in Trash)"
        )

    prefer_torrent = (get_setting("prefer_torrent", "false") or "false").lower() == "true"

    logger.info("Scan started")

    expire_old_grabs()

    
    # Build query terms from the watchlist: each team name plus each alias.
    watchlist = get_watchlist()
    if not watchlist:
        logger.info("Scan skipped: watchlist is empty")
        return summary

    query_terms = []
    for entry in watchlist:
        team = entry.get("team", "").strip()
        sport = entry.get("sport", "").strip().lower()

        if team.lower() == "top 25":
            if sport != "ncaaf":
                logger.warning(
                    "Ignoring 'Top 25' entry: sport must be NCAAF (found: %r)",
                    entry.get("sport", ""),
                )
                continue
            query_terms.append("NCAAF")
            continue

        if team.lower() == "all":
            if sport == "nfl":
                query_terms.append("NFL")
                query_terms.append("NFL Football")
            elif sport == "ncaaf":
                query_terms.append("NCAAF")
            else:
                logger.warning(
                    "Ignoring 'ALL' entry: sport must be NFL or NCAAF (found: %r)",
                    entry.get("sport", ""),
                )
            continue

        if team.lower() == "ncaaf":
            if sport != "ncaaf":
                logger.warning(
                    "Ignoring 'NCAAF' entry: sport must be NCAAF (found: %r)",
                    entry.get("sport", ""),
                )
                continue
            query_terms.append("NCAAF")
            continue

        if team:
            query_terms.append(team)

        aliases = entry.get("aliases", "")
        for alias in aliases.split(","):
            alias = alias.strip()
            if alias:
                query_terms.append(alias)

    # Deduplicate query terms (in case a team name is also an alias)
    query_terms = list(dict.fromkeys(query_terms))

    logger.info(f"Queries this scan: {query_terms}")

    # Collect all releases across queries, dedup by GUID in memory.
    # Per-term fallback: if 720pier returns no results for a term (but is
    # not down), query SportsCult for that term. If 720pier is down
    # (last_failed), break and let the failsafe query SportsCult for all.
    seen_guids = set()
    candidates = []
    sportscult_url = get_setting("sportscult_torznab_url", "") or ""

    for query in query_terms:
        releases = []
        if not jackett.last_failed:
            releases = await jackett.recent_releases(query)
            if jackett.last_failed:
                logger.warning(f"720pier request failed on query {query!r}, using SportsCult only")
        for release in releases:
            guid = release.get("guid", "")
            if not guid or guid in seen_guids:
                continue
            seen_guids.add(guid)
            candidates.append(release)
        if sportscult_url:
            first_sc = not _sportscult_cache
            sc_releases = await _query_sportscult(sportscult_url, query)
            if first_sc:
                logger.info(f"SportsCult returned {len(sc_releases)} (cached for all terms)")
            for release in sc_releases:
                guid = release.get("guid", "")
                if not guid or guid in seen_guids:
                    continue
                seen_guids.add(guid)
                candidates.append(release)

    summary["items"] = len(candidates)   

    logger.info(f"Watchlist at scan time: {[w['team'] for w in get_watchlist()]}")
    for r in candidates[:5]:
        logger.info(f"DEBUG title: {_clean(r.get('title',''), 300)}")
    
    if not candidates:
        logger.info("Scan complete: no results from Jackett")
        return summary

    # ------------------------------------------------------------------
    # Pass 1: per-release filters and per-game grouping.
    #
    # Each candidate release is filtered on its own (date, condensed, team,
    # guid already grabbed, game already grabbed, game already excluded).
    # Survivors are grouped by game_key so the network rule can be decided
    # once per game with ALL of that game's releases visible — which makes
    # the decision order-independent across trackers ("720p skipped it =>
    # SportsCult skips it" holds regardless of which title is evaluated first).
    # ------------------------------------------------------------------
    games = {}  # game_key -> list of releases (each with its parsed fields attached)

    for release in candidates:
        title = release.get("title", "")
        source = release.get("source", "")
        if not _matches_date_for(title, source):
            continue

        summary["date_passed"] += 1

        if "condensed" in title.lower():
            summary["condensed"] += 1
            logger.info(f"  skipped (condensed): {_clean(title)}")
            continue

        logger.info(f"Date-pass [{source}]: {_clean(title)}")

        matched_entries = matches_teams(title, source)
        if not matched_entries:
            summary["no_team_match"] += 1
            logger.info(f"  no team match: {_clean(title)}")
            continue

        logger.info(f"  matched entries: {[e.get('team') for e in matched_entries]}")

        parsed_date = _parse_date_for(title, source)
        team_a, team_b, ranked = _parse_teams_for(title, source)
        logger.info(f"  parsed: date={parsed_date} teams=({team_a}, {team_b}) ranked={ranked}")

        network = _parse_network_for(title, source)
        logger.info(f"  network: {network or '(none)'}")

        guid = release.get("guid", "")
        if is_grabbed(guid):
            summary["already_grabbed"] += 1
            logger.info(f"  skipped (guid already grabbed): {_clean(title)}")
            continue

        game_key = build_game_key(parsed_date, team_a, team_b)

        if game_key:
            if is_game_grabbed(game_key):
                summary["already_grabbed"] += 1
                logger.info(f"  skipped (game already grabbed): {_clean(title)}")
                continue
            if is_game_excluded(game_key):
                summary["already_excluded"] += 1
                logger.info(f"  skipped (game already excluded): {_clean(title)}")
                continue

        # A DVR copy in the Trash means the user already watched the game
        # (or gametimarr already replaced it with a torrent). Skip it in
        # both modes, with the box on or off.
        if channels_trashed:
            trash_match = _dvr_has_game(title, matched_entries, channels_trashed, source)
            if trash_match:
                summary["skipped_dvr"] += 1
                logger.info(
                    f"  skipped (Channels DVR copy in Trash: \"{trash_match}\"): {_clean(title)}"
                )
                continue

        dvr_match = ""
        if channels_games:
            dvr_match = _dvr_has_game(title, matched_entries, channels_games, source)
            if dvr_match and not prefer_torrent:
                summary["skipped_dvr"] += 1
                logger.info(
                    f"  skipped (already on Channels DVR: \"{dvr_match}\"): {_clean(title)}"
                )
                continue
                continue

        # Attach parsed fields + the watchlist entries to the release so the
        # per-game decision has everything it needs without re-parsing.
        release["_parsed_date"] = parsed_date
        release["_team_a"] = team_a
        release["_team_b"] = team_b
        release["_network"] = network
        release["_matched_entries"] = matched_entries
        release["_game_key"] = game_key
        if dvr_match:
            release["_dvr_match"] = dvr_match
            logger.info(
                f"  prefer-torrent on (Channels DVR has \"{dvr_match}\"): "
                f"will grab and trash the DVR copy: {_clean(title)}"
            )

        # A release with no game_key (unparseable teams/date) can't be
        # grouped or network-decided per game. Treat it as its own group
        # keyed by GUID so it still goes through the per-release rule below.
        group_key = game_key or f"__nogk__{guid}"
        if game_key:
            # Merge with an existing group for the same game when the
            # team names differ in form ('baylor' vs 'baylor bears').
            gk_date, gk_a, gk_b = game_key.split("|")
            for existing_key in games:
                ep = existing_key.split("|")
                if len(ep) != 3 or ep[0] != gk_date:
                    continue
                _, ea, eb = ep
                if (_same_team_name(gk_a, ea) and _same_team_name(gk_b, eb)) or \
                   (_same_team_name(gk_a, eb) and _same_team_name(gk_b, ea)):
                    group_key = existing_key
                    break
        games.setdefault(group_key, []).append(release)

    
    if not games:
        _log_scan_complete(summary, "0 new matches")
        return summary

    # ------------------------------------------------------------------
    # Pass 2: per-game decision, then grab one release per eligible game.
    # ------------------------------------------------------------------
    def _entries_exclude_network(entries: list, network: str) -> bool:
        """True if ALL matching entries exclude this network."""
        norm = _normalize_network(network)
        for entry in entries:
            exclude_raw = entry.get("exclude_networks", "") or ""
            exclude_list = [_normalize_network(n) for n in exclude_raw.split(",") if n.strip()]
            if not (norm and norm in exclude_list):
                return False
        return True

    def _entries_all_have_excludes(entries: list) -> bool:
        """True if EVERY matching entry has a non-empty exclude list."""
        for entry in entries:
            if not (entry.get("exclude_networks", "") or "").strip():
                return False
        return True

    async def _sportscult_fallback(game_key: str, first_release: dict, failed: dict):
        """Find a SportsCult release for the same game after a 720pier grab fails."""
        if not sportscult_url or failed.get("source") == SOURCE_SPORTSCULT:
            return None
        if not game_key:
            return None
        terms = []
        for name in (first_release.get("_team_a", ""), first_release.get("_team_b", "")):
            word = (name or "").split(" ")[0].strip()
            if word and word not in terms:
                terms.append(word)
        entries = first_release.get("_matched_entries", [])
        for term in terms:
            sc_releases = await _query_sportscult(sportscult_url, term)
            for r in sc_releases:
                title = r.get("title", "")
                if "condensed" in title.lower():
                    continue
                if not _matches_date_for(title, SOURCE_SPORTSCULT):
                    continue
                a, b, _ = _parse_teams_for(title, SOURCE_SPORTSCULT)
                gk_parts = game_key.split("|")
                if len(gk_parts) != 3:
                    continue
                gk_date, gk_a, gk_b = gk_parts
                if _parse_date_for(title, SOURCE_SPORTSCULT) != gk_date:
                    continue
                if not ((_same_team_name(a, gk_a) and _same_team_name(b, gk_b)) or
                        (_same_team_name(a, gk_b) and _same_team_name(b, gk_a))):
                    continue
                net = _parse_network_for(title, SOURCE_SPORTSCULT)
                if net and entries and _entries_exclude_network(entries, net):
                    continue
                guid = r.get("guid", "")
                if not guid or is_grabbed(guid) or is_game_grabbed(game_key):
                    continue
                r["_matched_entries"] = entries
                r["_game_key"] = game_key
                r["_network"] = net
                r["_dvr_match"] = first_release.get("_dvr_match", "")
                r["_deciding_entry"] = first_release.get("_deciding_entry", "")
                r["_matched_entry_names"] = first_release.get("_matched_entry_names", [])
                return r
        return None

    for group_key, releases in games.items():
        game_key = releases[0].get("_game_key", "")
        all_entries = []
        seen_entry_ids = set()
        for r in releases:
            for e in r.get("_matched_entries", []):
                eid = (id(e), e.get("team", ""))
                if eid not in seen_entry_ids:
                    seen_entry_ids.add(eid)
                    all_entries.append(e)

        # Collect the parseable networks across every release for this game.
        networks = [r.get("_network", "") for r in releases if r.get("_network")]

        # --- The network rule, per game ---
        # If at least one release has a parseable network, the game is
        # excluded iff EVERY matching entry excludes EVERY parseable network
        # present (equivalently: no release is on a network some entry allows).
        # If NO release has a parseable network, fail closed: exclude the
        # game when every matching entry has a non-empty exclude list.
        if networks:
            excluded_by_all = all(
                _entries_exclude_network(all_entries, n) for n in networks
            )
            reason = "network"
        else:
            excluded_by_all = _entries_all_have_excludes(all_entries)
            reason = "no parseable network"

        if excluded_by_all:
            summary["excluded"] += 1
            for r in releases:
                logger.info(
                    f"  skipped ({reason} excluded by all matching entries "
                    f"[{', '.join(e.get('team', '') for e in all_entries)}]): "
                    f"{_clean(r.get('title', ''))}"
                )
            if game_key:
                # Record the first non-empty network if we have one, else "".
                record_excluded(game_key, networks[0] if networks else "")
            continue

        # --- Eligible: pick one release to grab ---
        # First-seen wins (same as the old behavior). Prefer a release whose
        # own network is NOT excluded if any exists; otherwise first release.
        chosen = None
        for r in releases:
            net = r.get("_network", "")
            if net and not _entries_exclude_network(all_entries, net):
                chosen = r
                break
        if chosen is None:
            chosen = releases[0]

        # Pick the deciding entry: the first matched entry that does NOT
        # exclude the chosen release's network (preserves the old
        # "grabbed by <entry>" log and grab-always-wins semantics).
        chosen_net = chosen.get("_network", "")
        deciding_entry = None
        for entry in chosen.get("_matched_entries", []):
            exclude_raw = entry.get("exclude_networks", "") or ""
            exclude_list = [_normalize_network(n) for n in exclude_raw.split(",") if n.strip()]
            if not (chosen_net and _normalize_network(chosen_net) in exclude_list):
                deciding_entry = entry
                break
        if deciding_entry is None:
            deciding_entry = (chosen.get("_matched_entries") or [{}])[0]

        chosen["_deciding_entry"] = deciding_entry.get("team", "")
        chosen["_matched_entry_names"] = [
            e.get("team", "") for e in chosen.get("_matched_entries", [])
        ]

        summary["matched"] += 1

        attempts = [chosen]
        for r in releases:
            if r is chosen:
                continue
            r["_deciding_entry"] = chosen.get("_deciding_entry", "")
            r["_matched_entry_names"] = chosen.get("_matched_entry_names", [])
            r["_dvr_match"] = chosen.get("_dvr_match", "")
            attempts.append(r)

        grab_ok = False
        for attempt in attempts:
            chosen = attempt
            title = chosen.get("title", "")
            source = chosen.get("source", "")
            guid = chosen.get("guid", "")
            download_url = jackett.get_download_url(chosen)

            torrent_hash = ""
            result = {"success": False, "error": "no download URL"}

            if not download_url:
                logger.warning(f"No download URL for: {_clean(title)}")
            else:
                result = await qbit.add_torrent(download_url, label="gametimarr")
                if result.get("success"):
                    torrent_hash = result.get("hash", "") or ""
                    if not torrent_hash:
                        logger.error(f"qBittorrent accepted but returned no hash: {_clean(title)}")

            if torrent_hash:
                grab_ok = True
                break

            if attempt is not attempts[-1]:
                logger.info(f"  Failsafe: grab failed, trying next release for this game: {_clean(title)}")

        if not grab_ok:
            if result.get("success"):
                logger.error(f"qBittorrent accepted but returned no hash, will retry next scan: {_clean(title)}")
            else:
                logger.error(f"qBittorrent rejected: {_clean(title, 300)} - {result.get('error', 'unknown')}")
            summary["errors"] += 1
            continue

        if grab_ok:
            record_grab(
                guid, title, torrent_hash,
                game_key=game_key,
                dvr_event_title=chosen.get("_dvr_match", ""),
            )
            matched_names = chosen.get("_matched_entry_names", [])
            deciding = chosen.get("_deciding_entry", "")
            if matched_names:
                logger.info(
                    f"Grabbed: {_clean(title, 300)} "
                    f"(matched: {', '.join(matched_names)}; grabbed by {deciding})"
                )
            else:
                logger.info(f"Grabbed: {_clean(title, 300)}")
            summary["grabbed"] += 1

    _log_scan_complete(
        summary,
        f"{summary['matched']} matched, {summary['grabbed']} grabbed",
    )

    return summary