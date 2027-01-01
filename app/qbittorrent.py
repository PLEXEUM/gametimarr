"""
qbittorrent.py - qBittorrent API v2 client.
"""

import logging
import httpx
import re
from urllib.parse import urljoin

from app.database import get_setting
from app.bencode import get_torrent_info_hash

logger = logging.getLogger("gametimarr.qbittorrent")

CATEGORY = "gametimarr"
TIMEOUT = 30


class QBittorrentClient:
    def __init__(self):
        self.host = get_setting("qbit_host", "localhost") or "localhost"
        self.port = get_setting("qbit_port", "8012") or "8012"
        self.username = get_setting("qbit_username", "admin") or "admin"
        self.password = get_setting("qbit_password", "") or ""

        self.base_url = f"http://{self.host}:{self.port}"
        self.client = httpx.AsyncClient(timeout=TIMEOUT)
        self._logged_in = False

    def is_configured(self) -> bool:
        return bool(self.host and self.port and self.username)

    # -----------------------------------------------------------------------
    # Public: connection test
    # -----------------------------------------------------------------------

    async def test_connection(
        self,
        host: str = None,
        port: str = None,
        username: str = None,
        password: str = None,
    ) -> dict:
        test_host = host or self.host
        test_port = port or self.port
        test_username = username or self.username
        test_password = password or self.password

        if not test_host or not test_port:
            return {"success": False, "message": "Host and port are required"}

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                url = f"http://{test_host}:{test_port}/api/v2/auth/login"
                response = await client.post(
                    url, data={"username": test_username, "password": test_password}
                )

            if response.status_code == 200 and "Ok" in response.text:
                return {"success": True, "message": "Connected to qBittorrent"}
            return {"success": False, "message": "Login failed - check credentials"}

        except httpx.ConnectError:
            return {"success": False, "message": "Could not reach server (check host/port)"}
        except Exception as e:
            return {"success": False, "message": str(e)}

    # -----------------------------------------------------------------------
    # Internal: auth
    # -----------------------------------------------------------------------

    async def _login(self) -> bool:
        if self._logged_in:
            return True

        self.client.cookies.clear()

        try:
            url = urljoin(self.base_url, "/api/v2/auth/login")
            response = await self.client.post(
                url, data={"username": self.username, "password": self.password}
            )

            if response.status_code == 200 and "Ok" in response.text:
                self._logged_in = True
                return True

            logger.warning(f"qBittorrent login failed: {response.status_code}")
            return False
        except Exception as e:
            logger.error(f"qBittorrent login error: {e}")
            return False

    async def _relogin(self) -> bool:
        """Forget the saved session and log in again once."""
        self._logged_in = False
        return await self._login()

    async def close(self) -> None:
        """Close the HTTP client when the scan or monitor ends."""
        await self.client.aclose()

    # -----------------------------------------------------------------------
    # Public: add torrent
    # -----------------------------------------------------------------------

    async def add_torrent(self, torrent_url: str, label: str = CATEGORY, expected_title: str = "") -> dict:
        """
        Add a torrent by URL (magnet or .torrent HTTP URL).

        For .torrent URLs, fetches the file first, computes the info-hash,
        then sends the URL to qBittorrent. The hash is returned directly,
        no lookup needed.
        """
        if not await self._login():
            return {"success": False, "error": "Not logged in"}

        torrent_hash = ""

        # If it's a magnet, parse the hash directly
        if "magnet:" in torrent_url:
            match = re.search(r"btih:([a-fA-F0-9]{40})", torrent_url)
            if match:
                torrent_hash = match.group(1).lower()

        # If it's an HTTP URL, fetch the .torrent and compute the info-hash
        elif torrent_url.startswith("http"):
            try:
                async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                    resp = await client.get(torrent_url)
                    resp.raise_for_status()
                    torrent_bytes = resp.content
                torrent_hash = get_torrent_info_hash(torrent_bytes)
            except Exception as e:
                logger.error(f"Failed to fetch .torrent for hashing: {e}")

        # Send to qBittorrent
        url = urljoin(self.base_url, "/api/v2/torrents/add")
        data = {"urls": torrent_url}
        if label:
            data["category"] = label
            data["tags"] = label

        try:
            response = await self.client.post(url, data=data)
            if response.status_code in (401, 403) and await self._relogin():
                response = await self.client.post(url, data=data)
            if response.status_code != 200 or "Ok" not in response.text:
                return {"success": False, "error": f"Add failed: {response.text}"}
        except Exception as e:
            return {"success": False, "error": str(e)}

        return {"success": True, "hash": torrent_hash}

    # -----------------------------------------------------------------------
    # Public: query torrents
    # -----------------------------------------------------------------------

    async def get_torrents(self, filter_category: str = None) -> list:
        if not await self._login():
            return []

        url = urljoin(self.base_url, "/api/v2/torrents/info")
        params = {}
        if filter_category:
            params["category"] = filter_category

        try:
            response = await self.client.get(url, params=params)
            if response.status_code in (401, 403) and await self._relogin():
                response = await self.client.get(url, params=params)
            if response.status_code == 200:
                return response.json()
        except Exception as e:
            logger.error(f"qBittorrent get_torrents error: {e}")

        return []

    async def get_torrent_status(self, torrent_hash: str) -> dict:
        torrents = await self.get_torrents()
        for torrent in torrents:
            if torrent.get("hash") == torrent_hash:
                return torrent
        return {}

    async def is_torrent_complete(self, torrent_hash: str) -> bool:
        status = await self.get_torrent_status(torrent_hash)
        return status.get("progress", 0) >= 1.0

    async def get_torrent_files(self, torrent_hash: str) -> list:
        if not await self._login():
            return []

        url = urljoin(self.base_url, "/api/v2/torrents/files")
        try:
            response = await self.client.get(url, params={"hash": torrent_hash})
            if response.status_code in (401, 403) and await self._relogin():
                response = await self.client.get(url, params={"hash": torrent_hash})
            if response.status_code == 200:
                return response.json()
        except Exception as e:
            logger.error(f"qBittorrent get_torrent_files error: {e}")

        return []