"""
postprocess.py - Completion monitor.

Finds completed torrents in the gametimarr category, copies their files to
the destination folder, and marks them as copied.
"""

import os
import shutil
import logging
import time
import threading

from app.database import (
    get_setting,
    get_uncopied,
    record_copy,
    get_grabbed_hashes,
    add_adopted,
    get_pending_dvr_deletes,
    clear_dvr_event_title,
    GRAB_RETENTION_HOURS,
)
from app.qbittorrent import QBittorrentClient, CATEGORY
from app.channels import ChannelsClient

logger = logging.getLogger("gametimarr.postprocess")

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".wmv"}

# Only one monitor cycle may run at a time. Prevents a manual trigger (via
# POST /run/monitor) from overlapping a scheduled cycle that's still copying
# large files, which would cause duplicate destination files.
_monitor_lock = threading.Lock()


async def check_completed() -> dict:
    if not _monitor_lock.acquire(blocking=False):
        logger.info("Monitor skipped: another monitor cycle is already running")
        return {
            "checked": 0, "copied": 0, "skipped": 0, "errors": 0,
            "already_running": True,
        }

    try:
        summary = await _check_completed_locked()
        summary["trashed_dvr"] = await _trash_dvr_copies()
        return summary
    finally:
        _monitor_lock.release()


async def _check_completed_locked() -> dict:
    summary = {"checked": 0, "copied": 0, "skipped": 0, "errors": 0}
    
    destination = get_setting("destination_path", "") or ""
    if not destination:
        logger.warning("Monitor skipped: destination path not configured")
        return summary

    if not os.path.isdir(destination):
        logger.warning(f"Monitor skipped: destination not found ({destination})")
        return summary

    qbit = QBittorrentClient()
    if not qbit.is_configured():
        logger.warning("Monitor skipped: qBittorrent not configured")
        await qbit.close()
        return summary

    torrents = await qbit.get_torrents(filter_category=CATEGORY)
    if not torrents:
        await qbit.close()
        return summary

    torrents_by_hash = {t.get("hash", ""): t for t in torrents}

    logger.info(f"Monitor: {len(torrents)} gametimarr torrents in qBittorrent")
    for t in torrents:
        name = (t.get("name", "") or "").replace("\n", " ").replace("\r", " ")
        logger.info(f"  qbit hash={t.get('hash','')[:12]}... name={name[:150]}")

    # Adoption: pick up torrents added to the gametimarr category manually.
    # Same 48h window as the grab retention, so a torrent whose row has
    # expired is also outside the adoption window and won't be re-adopted.
    cutoff = time.time() - GRAB_RETENTION_HOURS * 3600
    known_hashes = get_grabbed_hashes()
    adopted = 0
    for t in torrents:
        h = t.get("hash", "")
        if not h or h in known_hashes:
            continue
        if t.get("added_on", 0) < cutoff:
            continue
        add_adopted(h, t.get("name", ""))
        adopted += 1
    if adopted:
        logger.info(f"Monitor: adopted {adopted} manually-added torrent(s)")

    pending = get_uncopied()
    logger.info(f"Monitor: {len(pending)} rows pending copy in DB")

    if not pending:
        await qbit.close()
        return summary

    for row in pending:
        summary["checked"] += 1

        torrent_hash = row.get("torrent_hash", "")
        title = row.get("title", "")
        guid = row.get("guid", "")

        if not torrent_hash:
            logger.info(f"Monitor skip: no hash for {title[:50]}")
            summary["skipped"] += 1
            continue

        torrent = torrents_by_hash.get(torrent_hash)
        if not torrent:
            logger.info(f"Monitor skip: hash not in qBittorrent for {title[:50]}")
            summary["skipped"] += 1
            continue

        if torrent.get("progress", 0) < 1.0:
            logger.info(f"Monitor skip: progress {torrent.get('progress')} for {title[:50]}")
            continue

        try:
            copied_files = await _copy_torrent_files(qbit, torrent, destination)
            if copied_files:
                record_copy(guid)
                logger.info(f"Copied: {title[:70]}")
                summary["copied"] += 1
            else:
                logger.warning(f"No video files found for: {title[:50]}")
                summary["skipped"] += 1
        except Exception as e:
            logger.error(f"Copy failed for {title[:40]}: {e}")
            summary["errors"] += 1

    if summary["copied"]:
        logger.info(f"Monitor complete: {summary['copied']} copied")

    await qbit.close()
    return summary


# ---------------------------------------------------------------------------
# Internal: copy logic
# ---------------------------------------------------------------------------

async def _copy_torrent_files(qbit: QBittorrentClient, torrent: dict, destination: str) -> list:
    torrent_hash = torrent.get("hash", "")
    save_path = torrent.get("save_path", "")
    torrent_name = torrent.get("name", "")

    if not save_path:
        return []

    files = await qbit.get_torrent_files(torrent_hash)
    if not files:
        return []

    # qBittorrent reports Windows paths (e.g. "G:\qBit Files - Cloud 2").
    # Translate that root to the container's mount point (/downloads).
    qbit_root = "G:\\qBit Files - Cloud 2"
    if save_path.startswith(qbit_root):
        normalized_save_path = "/downloads" + save_path[len(qbit_root):]
    else:
        normalized_save_path = save_path

    copied = []

    for file_entry in files:
        rel_name = file_entry.get("name", "")
        if not rel_name:
            continue

        ext = os.path.splitext(rel_name)[1].lower()
        if ext not in VIDEO_EXTENSIONS:
            continue

        source = os.path.join(normalized_save_path, rel_name)
        if not os.path.isfile(source):
            logger.warning(f"Source file not found: {source}")
            continue

        filename = os.path.basename(rel_name)

        if not filename.lower().startswith(torrent_name.lower()[:20]):
            filename = f"{_safe_filename(torrent_name)} - {filename}"

        target = os.path.join(destination, filename)

        # Remove a partial leftover from an interrupted copy so the full
        # copy lands at the base filename instead of a "(1)" variant.
        if os.path.exists(target) and os.path.getsize(target) < os.path.getsize(source):
            try:
                os.remove(target)
            except OSError:
                pass

        # Idempotent: if this file is already in the destination at the
        # same size, treat it as copied instead of writing (N).
        if os.path.exists(target) and os.path.getsize(target) == os.path.getsize(source):
            copied.append(target)
            continue

        target = _unique_path(target)
        _hardlink_or_copy(source, target)
        copied.append(target)

    return copied


def _hardlink_or_copy(source: str, target: str) -> None:
    try:
        os.link(source, target)
        return
    except OSError:
        pass

    try:
        shutil.copy2(source, target)
    except OSError:
        # copy2 writes the data, then copystat can fail on CIFS. If the
        # full file is already there, treat the copy as complete.
        if os.path.exists(target) and os.path.getsize(target) == os.path.getsize(source):
            return
        shutil.copyfile(source, target)


def _unique_path(path: str) -> str:
    if not os.path.exists(path):
        return path

    base, ext = os.path.splitext(path)
    counter = 1
    while True:
        candidate = f"{base} ({counter}){ext}"
        if not os.path.exists(candidate):
            return candidate
        counter += 1


def _safe_filename(name: str) -> str:
    invalid = '<>:"/\\|?*'
    for ch in invalid:
        name = name.replace(ch, "_")
    return name.strip().rstrip(".")




# ---------------------------------------------------------------------------
# Internal: move replaced Channels DVR copies to the Trash
# ---------------------------------------------------------------------------

async def _trash_dvr_copies() -> int:
    pending = get_pending_dvr_deletes()
    if not pending:
        return 0

    channels = ChannelsClient()
    if not channels.is_configured():
        logger.warning("DVR trash skipped: Channels URL not configured")
        return 0

    trashed = 0
    for row in pending:
        guid = row.get("guid", "")
        title = row.get("title", "")
        event_key = row.get("dvr_event_title", "")
        if not guid or not event_key:
            continue

        matches = await channels.find_recordings(event_key)
        if matches is None:
            logger.warning(
                f"DVR trash: could not reach Channels for \"{event_key}\", "
                f"will retry next monitor run"
            )
            continue

        if not matches:
            # Already in Trash or gone from Channels. Nothing left to do.
            clear_dvr_event_title(guid)
            logger.info(
                f"DVR trash: no active recording for \"{event_key}\", nothing to delete"
            )
            continue

        rec = next((m for m in matches if m.get("completed") and m.get("id")), None)
        if not rec:
            logger.info(
                f"DVR trash: recording \"{event_key}\" is not finished yet, "
                f"will retry next monitor run"
            )
            continue

        result = await channels.delete_recording(rec["id"])
        if result.get("success"):
            clear_dvr_event_title(guid)
            trashed += 1
            logger.info(
                f"DVR trash: moved \"{event_key}\" to Trash (id {rec['id']}) "
                f"for {title[:60]}"
            )
        else:
            logger.warning(
                f"DVR trash failed for \"{event_key}\": {result.get('message')} "
                f"(will retry next monitor run)"
            )

    return trashed