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

# Language codes that can appear in the trailing bracket (EN, DE, FR, ...).
_LANGUAGE_CODES = {"en", "de", "fr", "pt", "es", "it", "nl", "ru", "ja", "ko", "zh"}

# Tournament / round descriptors that can sit between a date and the team
# name. Stripped from the left side of the matchup before the final
# team-name cut.
_DESCRIPTOR_TOKENS = {
    "week", "w", "round", "rd", "playoffs", "playoff", "quarterfinal",
    "semifinal", "final", "championship", "bowl", "cup",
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

# Release-group / container tokens that appear in the trailing metadata but
# must never be read as a broadcast network (e.g. "... h264 BILLIE").
_RELEASE_GROUPS = {
    "billie", "ntb", "cbfm", "smurf", "successfulcrab", "playready",
    "720pier", "pier720", "web", "h264", "h265", "x264", "x265", "hevc",
    "mkv", "mp4", "dl", "web-dl", "webdl",
}

# Broadcast-slot suffix tokens. These are mapped/recognised elsewhere via
# the network alias table in scanner.py, but on their own they are not the
# network name, so skip them when walking the tail. ("redzone" is a real
# network and intentionally NOT in this set.)
_SUFFIX_TOKENS = {
    "snf", "mnf", "tnf", "ot", "final",
}

# Dialect A: slash date anywhere in the title, e.g. "18/12/2026"
_SLASH_DATE_RE = re.compile(r"\b(\d{2})/(\d{2})/(\d{4})\b")

# Dialect B: season year ("2026" or "2027") near the start, then a "DD MM"
# pair at the tail, before a resolution token. e.g.
#   "NCAAF 2026 Auburn Tigers vs Alabama Crimson Tide 28 11 720pEN60fps ABC"
_SEASON_YEAR_RE = re.compile(r"\b(20\d{2})\b")
_TAIL_DAY_MONTH_RE = re.compile(r"\b(\d{2})[ ](\d{2})[ ](?=\d{3,4}p)", re.IGNORECASE)

# Space-date, year first: "NFL 2026 12 19 Seattle Seahawks vs ..."
_SPACE_DATE_YMD_RE = re.compile(r"\b(20\d{2}) (\d{2}) (\d{2})\b")

# Space-date, day first: "NCAAF 12 12 2026 Week 15 Navy vs Army ..."
_SPACE_DATE_DMY_RE = re.compile(r"\b(\d{2}) (\d{2}) (20\d{2})\b")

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
    if year_match:
        year = year_match.group(1)
        tail_match = _TAIL_DAY_MONTH_RE.search(title)
        if tail_match:
            day, month = tail_match.group(1), tail_match.group(2)
            # Sanity: day 01-31, month 01-12. Reject otherwise (fail-closed).
            try:
                d, mo = int(day), int(month)
            except ValueError:
                d, mo = 0, 0
            if 1 <= d <= 31 and 1 <= mo <= 12:
                return f"{day}.{month}.{year}"

    # Dialect C: year-first space date, "2026 12 19".
    m = _SPACE_DATE_YMD_RE.search(title)
    if m:
        year, month, day = m.group(1), m.group(2), m.group(3)
        try:
            d, mo = int(day), int(month)
        except ValueError:
            d, mo = 0, 0
        if 1 <= d <= 31 and 1 <= mo <= 12:
            return f"{day}.{month}.{year}"

    # Dialect D: day-first space date, "12 12 2026".
    m = _SPACE_DATE_DMY_RE.search(title)
    if m:
        day, month, year = m.group(1), m.group(2), m.group(3)
        try:
            d, mo = int(day), int(month)
        except ValueError:
            d, mo = 0, 0
        if 1 <= d <= 31 and 1 <= mo <= 12:
            return f"{day}.{month}.{year}"

    return ""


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
    # Strip any (NN) rank prefix, including one that appears after a
    # descriptor like "Playoffs 1st Round (11) Iowa".
    return re.sub(r"\(\d+\)\s*", "", name).strip()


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
    # Strip leading sport / date tokens from the left edge.
    while left_tokens:
        first = left_tokens[0]

        # Year-first space date: next three tokens are YYYY MM DD.
        # Checked BEFORE the single-year rule so "2026 12 19" strips as a unit.
        if (
            len(left_tokens) >= 3
            and re.fullmatch(r"20\d{2}", left_tokens[0])
            and re.fullmatch(r"\d{1,2}", left_tokens[1])
            and re.fullmatch(r"\d{1,2}", left_tokens[2])
        ):
            del left_tokens[:3]
            continue

        # Day-first space date: next three tokens are DD MM YYYY.
        if (
            len(left_tokens) >= 3
            and re.fullmatch(r"\d{1,2}", left_tokens[0])
            and re.fullmatch(r"\d{1,2}", left_tokens[1])
            and re.fullmatch(r"20\d{2}", left_tokens[2])
        ):
            del left_tokens[:3]
            continue

        if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", first):
            left_tokens.pop(0)
            continue
        if re.fullmatch(r"20\d{2}", first):
            left_tokens.pop(0)
            continue
        if first.lower() in ("ncaaf", "ncaam", "nfl", "mlb", "nba", "nhl"):
            left_tokens.pop(0)
            continue
        if first == "/":
            left_tokens.pop(0)
            continue

        break

    # Drop any leading descriptor tokens (Week 15, Playoffs 1st Round, Bowl
    # names, etc.) that sit between the date and the team name. Also drop
    # a stray "/" path separator left over from a "/ Week 16 / DATE / Team"
    # left side.
    while left_tokens and (
        left_tokens[0].lower().strip(".,") in _DESCRIPTOR_TOKENS
        or left_tokens[0] == "/"
    ):
        left_tokens.pop(0)
    # Also drop a bare number that followed a descriptor (e.g. "Round 1").
    if left_tokens and re.fullmatch(r"\d{1,2}", left_tokens[0]):
        left_tokens.pop(0)

    # Strip any (NN) rank prefix from the full left string first, so a
    # rank sitting after a descriptor ("Playoffs 1st Round (11) Iowa")
    # is removed before tokenizing.
    left_joined = _strip_rank(" ".join(left_tokens).strip())

    # Tokenize, then strip leading descriptors, ordinals ("1st"),
    # bare numbers, week markers ("W16", "Week16"), and stray "/"
    # so the team name is at the front of what remains.
    left_tokens = left_joined.split()
    while left_tokens and (
        left_tokens[0].lower().strip(".,") in _DESCRIPTOR_TOKENS
        or re.fullmatch(r"\d{1,2}(st|nd|rd|th)", left_tokens[0], re.IGNORECASE)
        or re.fullmatch(r"\d{1,2}", left_tokens[0])
        or re.fullmatch(r"20\d{2}", left_tokens[0])
        or re.fullmatch(r"w(?:eek)?\d{1,2}", left_tokens[0], re.IGNORECASE)
        or left_tokens[0] == "/"
    ):
        left_tokens.pop(0)
    # A bowl/round name can sit in front of the team with a leading token
    # that is not a descriptor (e.g. "CFP Quarterfinal Cotton Bowl (11) Iowa").
    # Cut everything up to and including the last descriptor token, then
    # drop any ordinals / bare numbers / stray slashes that followed it.
    last_desc = -1
    for i, tok in enumerate(left_tokens):
        if tok.lower().strip(".,") in _DESCRIPTOR_TOKENS:
            last_desc = i
    if 0 <= last_desc < len(left_tokens) - 1:
        left_tokens = left_tokens[last_desc + 1:]
        while left_tokens and (
            re.fullmatch(r"\d{1,2}(st|nd|rd|th)", left_tokens[0], re.IGNORECASE)
            or re.fullmatch(r"\d{1,2}", left_tokens[0])
            or re.fullmatch(r"20\d{2}", left_tokens[0])
            or left_tokens[0] == "/"
        ):
            left_tokens.pop(0)
    left_clean = " ".join(left_tokens).strip()
    left_words = left_clean.split()
    if len(left_words) > 3:
        cut = 0
        for i, tok in enumerate(left_words):
            if re.fullmatch(r"20\d{2}", tok) or re.fullmatch(r"\d{1,2}", tok):
                cut = i + 1
        if cut and len(left_words) - cut <= 3:
            left_words = left_words[cut:]
        else:
            left_words = left_words[-3:]
    team_a_raw = " ".join(left_words)

    # Right side: cut at the first '[' (720pier-style metadata bracket),
    # then cut the metadata tail, then strip rank.
    bracket_idx = right.find("[")
    if bracket_idx != -1:
        right = right[:bracket_idx]
    right_clean = _cut_metadata_tail(right)
    right_clean = _strip_rank(right_clean)
    team_b_raw = right_clean

    if not team_a_raw or not team_b_raw:
        return ("", "", 0)

    ranked = len(re.findall(r"\(\d+\)", left)) + len(re.findall(r"\(\d+\)", right))

    teams = sorted([team_a_raw.lower(), team_b_raw.lower()])
    return (teams[0], teams[1], ranked)


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------

def parse_network(title: str) -> str:
    """Extract the trailing broadcast network token from a SportsCult title.

    Handles two shapes:
      - bare trailing token: "... 720p60 ESPN"  -> "ESPN"
      - 720pier-style bracket tail: "... [Football, ..., EN/CBS]"  -> "CBS"

    Returns '' if no network can be determined.
    """
    if not title:
        return ""

    # 720pier-style trailing bracket: the network is the last token inside
    # the final [...] (e.g. "EN/CBS]" -> "CBS"). Split the bracket contents
    # on commas/slashes and take the last token that isn't a language code.
    bracket = re.search(r"\[([^\]]*)\]\s*$", title)
    if bracket:
        contents = bracket.group(1)
        tokens = [t.strip() for t in re.split(r"[,/]", contents) if t.strip()]
        for tok in reversed(tokens):
            low = tok.lower()
            if len(low) <= 3 and low in _LANGUAGE_CODES:
                continue
            return tok
        # bracket present but no usable token — fall through to bare tail

    # Strip the matchup + metadata tail: work from the right, skipping
    # resolution/encoding/noise tokens until we hit the first non-noise token.
    team_a, team_b, _ = parse_teams(title)
    team_tokens = set()
    for t in (team_a, team_b):
        for w in t.split():
            team_tokens.add(w)

    tokens = title.split()
    for tok in reversed(tokens):
        low = tok.lower().strip(".,")
        if not low:
            continue
        if _RESOLUTION_RE.match(tok):
            continue
        if low in _NOISE_TOKENS:
            continue
        if low in _RELEASE_GROUPS or low in _SUFFIX_TOKENS:
            continue
        if re.fullmatch(r"\d{1,4}", tok):
            continue
        if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", tok):
            continue
        # If the walk ran past all metadata into the matchup itself, the
        # token is a team-name word, not a network — report no network.
        if low in team_tokens:
            return ""
        return tok

    return ""