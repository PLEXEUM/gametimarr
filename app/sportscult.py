"""
sportscult.py - SportsCult title parser.

SportsCult torrent titles come in two dialects:

    A) NCAAF 18/12/2026 Gasparilla Bowl Cincinnati vs (13) Alabama 720p60 ESPN
       - slash date (DD/MM/YYYY), optional (NN) rank prefixes, bare trailing network

    B) NCAAF 2026 Auburn Tigers vs Alabama Crimson Tide 28 11 720pEN60fps ABC
       - season-year prefix, "DD MM" date at the tail, no rank prefixes,
         metadata tail before the trailing network

Both normalize to the same shapes the scanner already consumes:

    parse_date(title)    -> "DD.MM.YYYY" or "" if not confident
    parse_teams(title)   -> (team_a, team_b, ranked) with teams sorted/lowercased
    parse_network(title) -> trailing network token, or ""

Date parsing is fail-closed: if a date cannot be confidently extracted, return
"" so the release is skipped rather than grabbed on a guessed date.
"""

import re

# Resolution / encoding tokens that mark the end of the team-name region.
# Covers "720p60", "720pEN60fps", "720p60fps", "1080p", etc.
_RESOLUTION_RE = re.compile(r"^\d{3,4}p", re.IGNORECASE)

# Tokens that are pure metadata and should never be treated as a team name
# continuation or as the network.
_NOISE_TOKENS = {
    "audio", "en", "en60fps", "60fps", "60", "fps",
}

# Known networks we can recognise as the trailing token. Used only to pick the
# network out of the tail; an unknown network still falls through as the last
# token after metadata is stripped.
_KNOWN_NETWORKS = {
    "abc", "cbs", "nbc", "fox", "espn", "espn2", "espnu", "espnews",
    "accnx", "accn", "acn", "btn", "bigten", "bigtennetwork", "fs1", "fs2",
    "tnt", "tbs", "tru", "usa", "peacock", "prime", "paramount",
    "cbssports", "cbssn", "secn", "secnetwork", "pac12", "mwn",
    "espnplus", "espn+", "nflnetwork", "nfln", "mlbnetwork", "mlbn",
    "nbatv", "nbatv", "nhl", "redzone", "cw", "ion",
}

# Dialect A: slash date anywhere in the title, e.g. "18/12/2026"
_SLASH_DATE_RE = re.compile(r"\b(\d{2})/(\d{2})/(\d{4})\b")

# Dialect B: season year ("2026" or "2027") near the start, then a "DD MM"
# pair at the tail, before a resolution token. e.g.
#   "NCAAF 2026 Auburn Tigers vs Alabama Crimson Tide 28 11 720pEN60fps ABC"
_SEASON_YEAR_RE = re.compile(r"\b(20\d{2})\b")
_TAIL_DAY_MONTH_RE = re.compile(r"\b(\d{2})[ ](\d{2})[ ](?=\d{3,4}p)", re.IGNORECASE)

# Matchup separator. Both dialect A and B use " vs ". Older 720pier-style
# " @ " is not expected here but tolerated if it appears.
_MATCHUP_SEP_RE = re.compile(r"\s+(?:vs\.?|@)\s+", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Date
# ---------------------------------------------------------------------------

def parse_date(title: str) -> str:
    """Extract a 'DD.MM.YYYY' date from a SportsCult title.

    Tries the slash date first (dialect A). Falls back to the season-year +
    tail 'DD MM' form (dialect B). Returns '' if neither is confidently
    present — the caller treats '' as "cannot date this, skip it".
    """
    if not title:
        return ""

    m = _SLASH_DATE_RE.search(title)
    if m:
        day, month, year = m.group(1), m.group(2), m.group(3)
        return f"{day}.{month}.{year}"

    # Dialect B: need a season year AND a tail DD MM pair.
    year_match = _SEASON_YEAR_RE.search(title)
    if not year_match:
        return ""
    year = year_match.group(1)

    tail_match = _TAIL_DAY_MONTH_RE.search(title)
    if not tail_match:
        return ""
    day, month = tail_match.group(1), tail_match.group(2)

    # Sanity: day 01-31, month 01-12. Reject otherwise (fail-closed).
    try:
        d, mo = int(day), int(month)
    except ValueError:
        return ""
    if not (1 <= d <= 31 and 1 <= mo <= 12):
        return ""

    return f"{day}.{month}.{year}"


def matches_date(title: str) -> bool:
    """True if the title's date is today or yesterday (local time)."""
    from datetime import date, timedelta

    parsed = parse_date(title)
    if not parsed:
        return False

    today = date.today()
    yesterday = today - timedelta(days=1)
    targets = {
        today.strftime("%d.%m.%Y"),
        yesterday.strftime("%d.%m.%Y"),
    }
    return parsed in targets


# ---------------------------------------------------------------------------
# Teams
# ---------------------------------------------------------------------------

def _strip_rank(name: str) -> str:
    return re.sub(r"^\(\d+\)\s*", "", name).strip()


def _has_rank(name: str) -> bool:
    return bool(re.match(r"^\(\d+\)\s*", name))


def _cut_metadata_tail(text: str) -> str:
    """Trim trailing metadata tokens from a team-name fragment.

    Walks the whitespace-separated tokens from the left and stops at the
    first token that looks like resolution/encoding metadata or a bare
    number. Used to isolate the right-hand team name in 'Team B 720p60 ...'.
    """
    tokens = text.split()
    kept = []
    for tok in tokens:
        if _RESOLUTION_RE.match(tok):
            break
        low = tok.lower()
        if low in _NOISE_TOKENS:
            break
        # A standalone 1-2 digit number is almost always a date/resolution
        # fragment, not part of a team name.
        if re.fullmatch(r"\d{1,2}", tok):
            break
        kept.append(tok)
    return " ".join(kept)


def parse_teams(title: str) -> tuple:
    """Extract the two team names from a SportsCult title.

    Returns (team_a, team_b, ranked) where team_a/team_b are sorted and
    lowercased, and ranked is the count of teams that carried a (NN) prefix
    (0, 1, or 2). Returns ("", "", 0) if no matchup can be parsed.
    """
    if not title:
        return ("", "", 0)

    # Find the matchup region. Take the substring after the date / season
    # prefix and before the resolution token, then split on vs/@.
    # Strategy: locate the separator and split the whole title, then clean
    # each side. The left side may carry a sport/date/bowl prefix; the right
    # side may carry a metadata tail.
    m = _MATCHUP_SEP_RE.search(title)
    if not m:
        return ("", "", 0)

    left = title[:m.start()]
    right = title[m.end():]

    # Left side: strip everything up to and including the last date-like or
    # bowl/round marker. We keep the trailing token run that looks like a
    # team name. Simplest robust approach: take the last 1-4 tokens of the
    # left side after removing a leading "(NN)" and dropping any trailing
    # punctuation.
    left_tokens = left.split()
    # Drop leading sport/season/date tokens by trimming from the left until
    # we hit something that is not a date, a bare number, or a known
    # non-team marker. We keep the tail of the left side.
    # Heuristic: remove any tokens that are pure dates/numbers from the left
    # edge, then keep the remainder.
    while left_tokens and (
        re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", left_tokens[0])
        or re.fullmatch(r"20\d{2}", left_tokens[0])
        or left_tokens[0].lower() in ("ncaaf", "ncaam", "nfl", "mlb", "nba", "nhl")
    ):
        left_tokens.pop(0)

    # For the left side, also drop a trailing bowl/round descriptor that sits
    # between the prefix and the team, e.g. "Playoffs 1st Round (12) Boise
    # State" — the team is the last tokens. Keep up to 4 tokens.
    left_clean = " ".join(left_tokens).strip()
    left_clean = _strip_rank(left_clean)
    # If a bowl/round phrase remains, the team is the trailing words. We
    # cannot perfectly split "Gasparilla Bowl Cincinnati" without a known
    # bowl list, so take the last 3 tokens as the team name; this handles
    # "Boise State", "Texas", "Cincinnati", "Alabama Crimson Tide".
    left_words = left_clean.split()
    if len(left_words) > 3:
        left_words = left_words[-3:]
    team_a_raw = " ".join(left_words)

    # Right side: cut the metadata tail, then strip rank.
    right_clean = _cut_metadata_tail(right)
    right_clean = _strip_rank(right_clean)
    team_b_raw = right_clean

    if not team_a_raw or not team_b_raw:
        return ("", "", 0)

    ranked = int(_has_rank(left)) + int(_has_rank(right))

    teams = sorted([team_a_raw.lower(), team_b_raw.lower()])
    return (teams[0], teams[1], ranked)


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------

def parse_network(title: str) -> str:
    """Extract the trailing broadcast network token from a SportsCult title.

    Returns '' if no network can be determined. The network is the last
    whitespace token after the metadata tail is removed. Known networks are
    matched case-insensitively; an unknown trailing token is still returned
    as-is (the exclude list is substring-based, so exact recognition is not
    required).
    """
    if not title:
        return ""

    # Strip the matchup + metadata tail: work from the right, skipping
    # resolution/encoding/noise tokens until we hit the first non-noise token.
    tokens = title.split()
    for tok in reversed(tokens):
        low = tok.lower().strip(".,")
        if not low:
            continue
        if _RESOLUTION_RE.match(tok):
            continue
        if low in _NOISE_TOKENS:
            continue
        if re.fullmatch(r"\d{1,4}", tok):
            continue
        # Skip a lone date fragment like "18/12/2026" if it somehow appears
        # at the end.
        if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", tok):
            continue
        return tok

    return ""