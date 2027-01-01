"""
database.py - SQLite persistence layer for gametimarr.

Tables:
    settings  - key/value store for user configuration
    watchlist - teams to follow, with optional aliases
    grabbed   - GUIDs already handed to qBittorrent (for dedup)
"""

import sqlite3
import os
import threading
from datetime import datetime, timedelta


_db_path = None
_conn = None
_lock = threading.Lock()

GRAB_RETENTION_HOURS = 48


def init_db(db_path: str) -> None:
    global _db_path, _conn

    _db_path = db_path

    db_dir = os.path.dirname(db_path)
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir, exist_ok=True)

    _conn = sqlite3.connect(db_path, check_same_thread=False)
    _conn.row_factory = sqlite3.Row

    _create_tables()


def _create_tables() -> None:
    with _lock:
        cur = _conn.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS watchlist (
                team            TEXT PRIMARY KEY,
                aliases         TEXT,
                sport           TEXT DEFAULT '',
                exclude_networks TEXT DEFAULT '',
                dvr_name        TEXT DEFAULT ''
            )
        """)

        # If the table already existed from a previous version, add missing columns.
        cur.execute("PRAGMA table_info(watchlist)")
        columns = [row[1] for row in cur.fetchall()]
        if "sport" not in columns:
            cur.execute("ALTER TABLE watchlist ADD COLUMN sport TEXT DEFAULT ''")
        if "exclude_networks" not in columns:
            cur.execute("ALTER TABLE watchlist ADD COLUMN exclude_networks TEXT DEFAULT ''")
        if "dvr_name" not in columns:
            cur.execute("ALTER TABLE watchlist ADD COLUMN dvr_name TEXT DEFAULT ''")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS grabbed (
                guid         TEXT PRIMARY KEY,
                title        TEXT,
                torrent_hash TEXT,
                grabbed_at   TEXT,
                copied_at    TEXT,
                game_key     TEXT,
                dvr_event_title TEXT DEFAULT ''
            )
        """)

        # If the table already existed from a previous version, add missing columns.
        cur.execute("PRAGMA table_info(grabbed)")
        columns = [row[1] for row in cur.fetchall()]
        if "game_key" not in columns:
            cur.execute("ALTER TABLE grabbed ADD COLUMN game_key TEXT DEFAULT ''")
        if "dvr_event_title" not in columns:
            cur.execute("ALTER TABLE grabbed ADD COLUMN dvr_event_title TEXT DEFAULT ''")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS excluded_games (
                game_key    TEXT PRIMARY KEY,
                network     TEXT,
                excluded_at TEXT
            )
        """)

        _conn.commit()


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def get_setting(key: str, default: str = None) -> str:
    with _lock:
        cur = _conn.cursor()
        cur.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = cur.fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with _lock:
        cur = _conn.cursor()
        cur.execute("""
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """, (key, value))
        _conn.commit()


def get_all_settings() -> dict:
    with _lock:
        cur = _conn.cursor()
        cur.execute("SELECT key, value FROM settings")
        return {row["key"]: row["value"] for row in cur.fetchall()}


# ---------------------------------------------------------------------------
# Watchlist
# ---------------------------------------------------------------------------

def get_watchlist() -> list:
    with _lock:
        cur = _conn.cursor()
        cur.execute("SELECT team, aliases, sport, exclude_networks, dvr_name FROM watchlist ORDER BY team")
        return [
            {
                "team": row["team"],
                "aliases": row["aliases"] or "",
                "sport": row["sport"] or "",
                "exclude_networks": row["exclude_networks"] or "",
                "dvr_name": row["dvr_name"] or "",
            }
            for row in cur.fetchall()
        ]

def add_team(team: str, aliases: str = "", sport: str = "", exclude_networks: str = "", dvr_name: str = "") -> None:
    team = team.strip()
    if not team:
        return
    with _lock:
        cur = _conn.cursor()
        cur.execute("""
            INSERT INTO watchlist (team, aliases, sport, exclude_networks, dvr_name) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(team) DO UPDATE SET
                aliases = excluded.aliases,
                sport = excluded.sport,
                exclude_networks = excluded.exclude_networks,
                dvr_name = excluded.dvr_name
        """, (team, aliases.strip(), sport.strip(), exclude_networks.strip(), dvr_name.strip()))
        _conn.commit()


def remove_team(team: str) -> None:
    with _lock:
        cur = _conn.cursor()
        cur.execute("DELETE FROM watchlist WHERE team = ?", (team,))
        _conn.commit()


# ---------------------------------------------------------------------------
# Grabbed (dedup)
# ---------------------------------------------------------------------------

def _team_same(x: str, y: str) -> bool:
    """True if two parsed team names refer to the same team.

    Tolerates the format differences the parsers produce for the same game:
    'washington commanders' vs 'w16 washington commanders' (week marker),
    'atlanta falcons' vs 'atlanta falcons [football,' (bracket tail),
    'virginia' vs 'virginia cavaliers' (mascot), and small spelling typos
    like 'jancksonville jaguars' vs 'jacksonville jaguars'.
    """
    if not x or not y:
        return False
    if x == y:
        return True
    if x.startswith(y + " ") or y.startswith(x + " "):
        return True
    # Typo tolerance for reasonably long names (uploader misspellings).
    if len(x) >= 6 and len(y) >= 6:
        import difflib
        if difflib.SequenceMatcher(None, x, y).ratio() >= 0.9:
            return True
    return False

def is_grabbed(guid: str) -> bool:
    with _lock:
        cur = _conn.cursor()
        cur.execute("SELECT 1 FROM grabbed WHERE guid = ?", (guid,))
        return cur.fetchone() is not None


def is_game_grabbed(game_key: str) -> bool:
    if not game_key:
        return False
    parts = game_key.split("|")
    if len(parts) != 3:
        return False
    date, a, b = parts
    with _lock:
        cur = _conn.cursor()
        cur.execute(
            "SELECT game_key FROM grabbed WHERE game_key LIKE ?",
            (date + "|%",),
        )
        rows = cur.fetchall()
    for row in rows:
        sp = (row["game_key"] or "").split("|")
        if len(sp) != 3:
            continue
        _, sa, sb = sp
        if _team_same(a, sa) and _team_same(b, sb):
            return True
        if _team_same(a, sb) and _team_same(b, sa):
            return True
    return False


def record_excluded(game_key: str, network: str = "") -> None:
    if not game_key:
        return
    with _lock:
        cur = _conn.cursor()
        cur.execute("""
            INSERT OR REPLACE INTO excluded_games (game_key, network, excluded_at)
            VALUES (?, ?, ?)
        """, (game_key, network or "", _now_iso()))
        _conn.commit()


def is_game_excluded(game_key: str) -> bool:
    if not game_key:
        return False
    parts = game_key.split("|")
    if len(parts) != 3:
        return False
    date, a, b = parts
    with _lock:
        cur = _conn.cursor()
        cur.execute(
            "SELECT game_key FROM excluded_games WHERE game_key LIKE ?",
            (date + "|%",),
        )
        rows = cur.fetchall()
    for row in rows:
        sp = (row["game_key"] or "").split("|")
        if len(sp) != 3:
            continue
        _, sa, sb = sp
        if _team_same(a, sa) and _team_same(b, sb):
            return True
        if _team_same(a, sb) and _team_same(b, sa):
            return True
    return False


def get_grabbed_hashes() -> set:
    """All torrent hashes currently tracked (for adoption skip-check)."""
    with _lock:
        cur = _conn.cursor()
        cur.execute("SELECT torrent_hash FROM grabbed WHERE torrent_hash != ''")
        return {row["torrent_hash"] for row in cur.fetchall()}


def record_grab(guid: str, title: str, torrent_hash: str = "", game_key: str = "", dvr_event_title: str = "") -> None:
    with _lock:
        cur = _conn.cursor()
        cur.execute("""
            INSERT OR REPLACE INTO grabbed (guid, title, torrent_hash, grabbed_at, copied_at, game_key, dvr_event_title)
            VALUES (?, ?, ?, ?, NULL, ?, ?)
        """, (guid, title, torrent_hash, _now_iso(), game_key, dvr_event_title))
        _conn.commit()


def record_copy(guid: str) -> None:
    with _lock:
        cur = _conn.cursor()
        cur.execute("UPDATE grabbed SET copied_at = ? WHERE guid = ?", (_now_iso(), guid))
        _conn.commit()


def get_pending_dvr_deletes() -> list:
    """Copied grabs whose Channels DVR copy still needs to move to Trash."""
    with _lock:
        cur = _conn.cursor()
        cur.execute("""
            SELECT * FROM grabbed
            WHERE dvr_event_title != '' AND copied_at IS NOT NULL
        """)
        return [dict(row) for row in cur.fetchall()]


def clear_dvr_event_title(guid: str) -> None:
    """Mark the DVR delete as done so it is not retried."""
    with _lock:
        cur = _conn.cursor()
        cur.execute("UPDATE grabbed SET dvr_event_title = '' WHERE guid = ?", (guid,))
        _conn.commit()


def add_adopted(torrent_hash: str, title: str) -> None:
    """Record a manually-added qBittorrent torrent so the monitor copies it.

    Uses the info-hash as the guid: it's unique per torrent and never
    collides with a Torznab GUID (those are URLs). INSERT OR IGNORE makes
    adoption idempotent if the same torrent is seen again before the row
    is written.
    """
    with _lock:
        cur = _conn.cursor()
        cur.execute("""
            INSERT OR IGNORE INTO grabbed
                (guid, title, torrent_hash, grabbed_at, copied_at, game_key)
            VALUES (?, ?, ?, ?, NULL, '')
        """, (torrent_hash, title, torrent_hash, _now_iso()))
        _conn.commit()


def get_grabbed_by_hash(torrent_hash: str) -> dict:
    with _lock:
        cur = _conn.cursor()
        cur.execute("SELECT * FROM grabbed WHERE torrent_hash = ?", (torrent_hash,))
        row = cur.fetchone()
        return dict(row) if row else {}


def get_uncopied() -> list:
    with _lock:
        cur = _conn.cursor()
        cur.execute("""
            SELECT * FROM grabbed
            WHERE torrent_hash != '' AND copied_at IS NULL
        """)
        return [dict(row) for row in cur.fetchall()]


def expire_old_grabs() -> None:
    cutoff = (datetime.utcnow() - timedelta(hours=GRAB_RETENTION_HOURS)).isoformat()
    with _lock:
        cur = _conn.cursor()
        cur.execute("""
            DELETE FROM grabbed
            WHERE grabbed_at < ? AND copied_at IS NOT NULL
        """, (cutoff,))
        cur.execute("""
            DELETE FROM excluded_games
            WHERE excluded_at < ?
        """, (cutoff,))
        _conn.commit()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.utcnow().isoformat(timespec="seconds")