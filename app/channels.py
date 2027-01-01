"""
channels.py - Channels DVR client.

Fetches the list of completed sports recordings from a Channels DVR
server so the scanner can skip releases the DVR already has.

Endpoint: GET <url>/api/v1/episodes
Returns a JSON array. Real DVR sports recordings have "Sports event" in
their categories array and an event_title like "Miami at Clemson".
gametimarr's own imports into the Sports folder do NOT have "Sports event"
in categories, so they are filtered out.
"""

import logging
import httpx

from app.database import get_setting

logger = logging.getLogger("gametimarr.channels")

TIMEOUT = 30


class ChannelsClient:
    def __init__(self):
        self.url = (get_setting("channels_url", "") or "").rstrip("/")

    def is_configured(self) -> bool:
        return bool(self.url)

    # -----------------------------------------------------------------------
    # Public: connection test
    # -----------------------------------------------------------------------

    async def test_connection(self, url: str = None) -> dict:
        test_url = (url or self.url or "").rstrip("/")

        if not test_url:
            return {"success": False, "message": "URL is required"}

        try:
            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.get(f"{test_url}/dvr/files?all=true")
                response.raise_for_status()
                data = response.json()

            if not isinstance(data, list):
                return {"success": False, "message": "Unexpected response format"}

            # Count real DVR sports recordings (nested under Airing).
            # Excludes gametimarr's own Sports folder imports, which have
            # only "Series" in Categories and no EventTitle.
            sports_count = 0
            for entry in data:
                airing = entry.get("Airing") or {}
                if "Sports event" in (airing.get("Categories") or []):
                    sports_count += 1

            if sports_count:
                return {
                    "success": True,
                    "message": f"Connected to Channels DVR ({sports_count} sports recordings)",
                }
            return {"success": True, "message": "Connected to Channels DVR"}

        except httpx.HTTPStatusError as e:
            if e.response.status_code in (401, 403):
                return {"success": False, "message": "Authentication failed"}
            return {"success": False, "message": f"Server error: {e.response.status_code}"}
        except httpx.ConnectError:
            return {"success": False, "message": "Could not reach server (check URL)"}
        except Exception as e:
            return {"success": False, "message": str(e)}


    # -----------------------------------------------------------------------
    # Public: fetch recorded games
    # -----------------------------------------------------------------------

    async def get_recorded_games(self) -> list:
        """
        Return a list of team-name lists, one per Channels DVR sports
        recording. Each inner list has two lowercased team names.

        Example:
            [
                {"teams": ["miami", "clemson"], "date": "2026-12-05"},
                {"teams": ["new england patriots", "buffalo bills"], "date": "2026-12-04"},
            ]

        Returns [] on any failure so the scanner can proceed without
        the DVR check.
        """
        if not self.url:
            return []

        try:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                response = await client.get(f"{self.url}/dvr/files?all=true")
                response.raise_for_status()
                data = response.json()
        except Exception as e:
            logger.warning(f"Channels fetch failed: {e}")
            return []

        if not isinstance(data, list):
            logger.warning("Channels response was not a JSON array")
            return []

        games = []

        for entry in data:
            # Recordings in the Trash are included, with a "deleted" flag.
            # The scanner uses them to skip games that are already watched.
            is_deleted = bool(entry.get("Deleted"))

            # /dvr/files returns PascalCase keys nested under "Airing".
            # Sports recordings have "Sports event" in Categories and a
            # populated EventTitle like "Los Angeles Dodgers at Atlanta Braves".
            airing = entry.get("Airing") or {}
            categories = airing.get("Categories") or []
            if "Sports event" not in categories:
                continue

            event_title = airing.get("EventTitle") or ""
            if not event_title:
                continue

            teams = self._split_event_title(event_title)
            if teams:
                games.append({
                    "teams": teams,
                    "date": self._recording_date(entry),
                    "deleted": is_deleted,
                })

        return games

    # -----------------------------------------------------------------------
    # Public: find a recording again by its event key
    # -----------------------------------------------------------------------

    async def find_recordings(self, event_key: str):
        """Return active Channels files whose event title gives event_key.

        event_key is the lowercased "team a at team b" key saved at grab
        time. Returns None if Channels could not be reached, or a list
        (possibly empty) on success. Trashed files are skipped.
        """
        if not self.url or not event_key:
            return []
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                response = await client.get(f"{self.url}/dvr/files?all=true")
                response.raise_for_status()
                data = response.json()
        except Exception as e:
            logger.warning(f"Channels fetch failed: {e}")
            return None

        if not isinstance(data, list):
            logger.warning("Channels response was not a JSON array")
            return None

        matches = []
        for entry in data:
            if entry.get("Deleted"):
                continue
            airing = entry.get("Airing") or {}
            categories = airing.get("Categories") or []
            if "Sports event" not in categories:
                continue
            event_title = airing.get("EventTitle") or ""
            if not event_title:
                continue
            teams = self._split_event_title(event_title)
            if len(teams) < 2:
                continue
            if " at ".join(teams) == event_key:
                matches.append({
                    "id": str(entry.get("ID") or ""),
                    "path": entry.get("Path") or "",
                    "completed": bool(entry.get("Completed")),
                })
        return matches

    # -----------------------------------------------------------------------
    # Public: move a recording to the Channels Trash
    # -----------------------------------------------------------------------

    async def delete_recording(self, file_id: str) -> dict:
        """Move one Channels file to the Trash. Returns {"success", "message"}."""
        if not self.url:
            return {"success": False, "message": "Channels URL not configured"}
        if not file_id:
            return {"success": False, "message": "Recording ID is required"}

        try:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                response = await client.delete(f"{self.url}/dvr/files/{file_id}")
                response.raise_for_status()
            return {"success": True, "message": "Moved to Trash"}
        except httpx.HTTPStatusError as e:
            return {"success": False, "message": f"Server error: {e.response.status_code}"}
        except httpx.ConnectError:
            return {"success": False, "message": "Could not reach server"}
        except Exception as e:
            return {"success": False, "message": str(e)}

    # -----------------------------------------------------------------------
    # Internal: parse event_title into team names
    # -----------------------------------------------------------------------

    def _recording_date(self, entry: dict) -> str:
        """Return the recording's broadcast date as 'YYYY-MM-DD', or '' if unknown.

        Channels embeds the local broadcast date in the file Path, e.g.
        '... College Football SEC Championship Texas vs 2026-12-05-1600.mpg'.
        Fall back to the epoch 'CreatedAt' field.
        """
        import re
        from datetime import datetime, timezone

        path = entry.get("Path") or ""
        match = re.search(r"(\d{4}-\d{2}-\d{2})", path)
        if match:
            return match.group(1)

        created = entry.get("CreatedAt")
        if isinstance(created, (int, float)):
            try:
                return datetime.fromtimestamp(created, tz=timezone.utc).strftime("%Y-%m-%d")
            except (OverflowError, OSError, ValueError):
                pass

        return ""
    
    def _split_event_title(self, event_title: str) -> list:
        """
        Split "New England Patriots at Buffalo Bills" into
        ["new england patriots", "buffalo bills"].

        Strips a leading "<Conference> Championship: " prefix, then tries
        " at ", " vs. ", " vs ". Each token is lowercased and stripped.
        """
        lowered = event_title.lower()

        # Drop a leading "sec championship: " / "big ten championship: " prefix
        if ":" in lowered:
            lowered = lowered.split(":", 1)[1].strip()

        for separator in (" at ", " vs. ", " vs "):
            if separator in lowered:
                parts = [p.strip() for p in lowered.split(separator) if p.strip()]
                if len(parts) == 2:
                    return parts

        # No recognized separator — return the whole title as one token
        stripped = lowered.strip()
        return [stripped] if stripped else []