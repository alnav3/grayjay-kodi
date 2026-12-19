# -*- coding: utf-8 -*-
"""Local playlists + Watch Later, with Grayjay Android-compatible sync.

Playlists are stored in their wire shape (id/name/videos/dateCreation/
dateUpdate/datePlayed) at <profile>/playlists.json.  Watch Later uses
<profile>/watch_later.json + watch_later_order.json + sync/watch_later_meta.json
mirroring StatePlaylists on Android.
"""
import copy
import json
import os
import uuid

from .kodiutils import profile_path, get_setting, log
from .sync import models
from .sync.util import atomic_write_json, now_seconds, parse_epoch


SYNC_OPCODE = 205
WATCH_LATER_OPCODE = 206
OFFSET_MIN = -31557014135661600


def _epoch_or_min(value):
    """Mirror Kotlin Long?.sToOffsetDateTimeUTC(): negative/None -> MIN (-1)."""
    if value is None:
        return -1
    try:
        v = int(value)
    except (TypeError, ValueError):
        return -1
    return -1 if v < 0 else v


def _playlists_path():
    return os.path.join(profile_path(), "playlists.json")


def _playlists_removed_path():
    return os.path.join(profile_path(), "sync", "playlists_removed.json")


def _wl_path():
    return os.path.join(profile_path(), "watch_later.json")


def _wl_order_path():
    return os.path.join(profile_path(), "watch_later_order.json")


def _wl_meta_path():
    return os.path.join(profile_path(), "sync", "watch_later_meta.json")


def _read_list(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _read_dict(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _broadcast(subopcode, obj):
    try:
        from .sync import state as sync_state
        sync_state.broadcast_json_data(subopcode, obj)
    except Exception as exc:
        log("playlists: sync broadcast failed: %s" % exc, "debug")


# -- playlists ---------------------------------------------------------------
def list_playlists():
    return [models.serialize_playlist(p) for p in _read_list(_playlists_path())]


def get_playlist(playlist_id):
    for p in list_playlists():
        if p.get("id") == playlist_id:
            return p
    return None


def get_playlist_removals():
    return _read_dict(_playlists_removed_path())


def create_or_update_playlist(playlist, is_user_interaction=True,
                              broadcast=True):
    playlist = copy.deepcopy(playlist or {})
    playlist.setdefault("id", str(uuid.uuid4()))
    if not playlist.get("id"):
        playlist["id"] = str(uuid.uuid4())
    playlist["name"] = playlist.get("name") or ""
    playlist["videos"] = [models.video_from_watch_later(v)
                          for v in (playlist.get("videos") or [])]
    now = now_seconds()
    if playlist.get("dateCreation") is None:
        playlist["dateCreation"] = now
    else:
        playlist["dateCreation"] = parse_epoch(playlist.get("dateCreation"))
    playlist["datePlayed"] = parse_epoch(playlist.get("datePlayed"))
    # Mirror Android createOrUpdatePlaylist: dateUpdate is touched to now.
    playlist["dateUpdate"] = now
    items = list_playlists()
    replaced = False
    for i, p in enumerate(items):
        if p.get("id") == playlist["id"]:
            items[i] = playlist
            replaced = True
            break
    if not replaced:
        items.append(playlist)
    atomic_write_json(_playlists_path(), items, indent=2)
    if is_user_interaction and broadcast:
        _broadcast(SYNC_OPCODE, {
            "playlists": [models.serialize_playlist(playlist)],
            "playlistRemovals": {},
        })
    return playlist


def remove_playlist(playlist_id, is_user_action=True, removal_time=None,
                    broadcast=True):
    if isinstance(playlist_id, dict):
        playlist_id = playlist_id.get("id")
    items = list_playlists()
    new = [p for p in items if p.get("id") != playlist_id]
    if len(new) == len(items):
        return False
    atomic_write_json(_playlists_path(), new, indent=2)
    if is_user_action:
        ts = int(removal_time) if removal_time is not None else now_seconds()
        removals = _read_dict(_playlists_removed_path())
        old = parse_epoch(removals.get(playlist_id), -1)
        if ts > old:
            removals[playlist_id] = ts
            atomic_write_json(_playlists_removed_path(), removals)
        if broadcast:
            _broadcast(SYNC_OPCODE, {
                "playlists": [],
                "playlistRemovals": {playlist_id: ts},
            })
    return True


def apply_sync_playlists_package(pkg):
    pkg = pkg or {}
    changed = False
    for pl in pkg.get("playlists") or []:
        pl = pl or {}
        pid = pl.get("id") or ""
        if not pid:
            continue
        incoming = models.serialize_playlist(pl)
        existing = get_playlist(pid)
        if existing is None:
            create_or_update_playlist(incoming, is_user_interaction=False,
                                      broadcast=False)
            changed = True
        elif parse_epoch(existing.get("dateUpdate")) < parse_epoch(incoming.get("dateUpdate")):
            existing["dateUpdate"] = incoming.get("dateUpdate")
            existing["name"] = incoming.get("name")
            existing["videos"] = incoming.get("videos")
            existing["dateCreation"] = incoming.get("dateCreation")
            existing["datePlayed"] = incoming.get("datePlayed")
            create_or_update_playlist(existing, is_user_interaction=False,
                                      broadcast=False)
            changed = True
    for pid, value in (pkg.get("playlistRemovals") or {}).items():
        creation = get_playlist(pid)
        if creation is None:
            continue
        removal_time = parse_epoch(value)
        if parse_epoch(creation.get("dateCreation")) < removal_time:
            remove_playlist(pid, is_user_action=False, broadcast=False)
            changed = True
    return changed


def get_sync_playlists_package():
    return {
        "playlists": [models.serialize_playlist(p) for p in list_playlists()],
        "playlistRemovals": {k: parse_epoch(v)
                             for k, v in get_playlist_removals().items()},
    }


def get_sync_playlists_package_string():
    from .sync.util import json_dumps
    return json_dumps(get_sync_playlists_package())


# -- smartMerge (for watch-later ordering) ----------------------------------
def smart_merge(target, to_merge):
    missing = [item for item in (to_merge or []) if item not in (target or [])]
    result = list(target or [])
    for item in missing:
        result.insert(find_new_index(to_merge, result, item), item)
    return result


def find_new_index(original, new_arr, item):
    try:
        original_index = original.index(item)
    except ValueError:
        original_index = -1
    new_index = -1
    for i in range(original_index - 1, -1, -1):
        prev = original[i]
        try:
            idx = new_arr.index(prev)
        except ValueError:
            continue
        new_index = idx + 1
        break
    if new_index < 0 and original_index >= 0:
        for i in range(original_index + 1, len(original)):
            nxt = original[i]
            try:
                idx = new_arr.index(nxt)
            except ValueError:
                continue
            new_index = idx - 1
            break
    if new_index < 0:
        return len(new_arr)
    return max(0, new_index)


# -- watch later -------------------------------------------------------------
def _wl_meta():
    meta = _read_dict(_wl_meta_path())
    meta.setdefault("adds", {})
    meta.setdefault("removals", {})
    if "reorderTime" not in meta:
        meta["reorderTime"] = None
    return meta


def _save_meta(meta):
    atomic_write_json(_wl_meta_path(), meta)


def _save_wl(videos):
    atomic_write_json(_wl_path(), videos, indent=2)


def _save_order(order):
    atomic_write_json(_wl_order_path(), list(order), indent=2)


def get_watch_later_order():
    return _read_list(_wl_order_path())


def get_watch_later():
    videos = _read_list(_wl_path())
    order = get_watch_later_order()

    def rank(video):
        url = video.get("url")
        try:
            return order.index(url)
        except ValueError:
            return -1

    return sorted([models.video_from_watch_later(v) for v in videos], key=rank)


def get_watch_later_from_url(url):
    for v in get_watch_later():
        if (v.get("url") or "") == url:
            return v
    return None


def get_watch_later_ordering():
    return get_watch_later_order()


def get_watch_later_add_time(url):
    meta = _wl_meta()
    for k, v in meta["adds"].items():
        if k == url:
            return parse_epoch(v)
    return None


def set_watch_later_add_time(url, epoch):
    meta = _wl_meta()
    meta["adds"][url] = int(epoch)
    _save_meta(meta)


def get_watch_later_removal_time(url):
    meta = _wl_meta()
    for k, v in meta["removals"].items():
        if k == url:
            return parse_epoch(v)
    return -1


def get_watch_later_last_reorder_time():
    meta = _wl_meta()
    value = meta.get("reorderTime")
    if value is None:
        return -1
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return -1
    if parsed < 0:
        return -1
    return parsed


def _set_watch_later_reorder_time(epoch=None):
    meta = _wl_meta()
    meta["reorderTime"] = int(epoch if epoch is not None else now_seconds())
    _save_meta(meta)


def update_watch_later_ordering(order, notify=False):
    merged = smart_merge(list(order or []), get_watch_later_order())
    _save_order(merged)
    return merged


def get_watch_later_sync_packet(order_only=False):
    meta = _wl_meta()
    reorder = get_watch_later_last_reorder_time()
    if order_only:
        videos = []
        adds = {}
        removals = {}
    else:
        videos = get_watch_later()
        adds = {k: parse_epoch(v) for k, v in meta["adds"].items()}
        removals = {k: parse_epoch(v) for k, v in meta["removals"].items()}
    return {
        "videos": videos,
        "videoAdds": adds,
        "videoRemovals": removals,
        "reorderTime": reorder if reorder >= 0 else OFFSET_MIN,
        "ordering": get_watch_later_order(),
    }


def set_watch_later_add_time_with_broadcast(video, time):
    set_watch_later_add_time(video.get("url"), time)


def add_to_watch_later(video, is_user_interaction=True, add_time=None,
                       broadcast=True, add_start=None):
    video = models.video_from_watch_later(video)
    url = video.get("url") or ""
    if not url:
        return False
    videos = _read_list(_wl_path())
    if any((v.get("url") or "") == url for v in videos):
        return False
    videos.append(video)
    _save_wl(videos)
    order = get_watch_later_order()
    if add_start is None:
        add_start = get_setting("watch_later_add_start", "true") != "false"
    if add_start:
        order = [url] + [u for u in order if u != url]
    else:
        order = [u for u in order if u != url] + [url]
    _save_order(order)
    if is_user_interaction:
        ts = int(add_time) if add_time is not None else now_seconds()
        meta = _wl_meta()
        meta["adds"][url] = ts
        _save_meta(meta)
        if broadcast:
            _broadcast(WATCH_LATER_OPCODE, {
                "videos": [video],
                "videoAdds": {url: ts},
                "videoRemovals": {},
                "reorderTime": 0,
                "ordering": None,
            })
    return True


def remove_from_watch_later(video_or_url, is_user_interaction=True,
                            time=None, broadcast=True):
    url = (video_or_url.get("url") if isinstance(video_or_url, dict)
           else video_or_url)
    if not url:
        return False
    videos = _read_list(_wl_path())
    new_videos = [v for v in videos if (v.get("url") or "") != url]
    if len(new_videos) == len(videos):
        return False
    _save_wl(new_videos)
    order = [u for u in get_watch_later_order() if u != url]
    _save_order(order)
    if time is not None:
        meta = _wl_meta()
        meta["removals"][url] = max(0, _epoch_or_min(time))
        _save_meta(meta)
    if is_user_interaction:
        now = int(time) if time is not None else now_seconds()
        if time is None:
            meta = _wl_meta()
            meta["removals"][url] = now
            _save_meta(meta)
        if broadcast:
            _broadcast(WATCH_LATER_OPCODE, {
                "videos": [],
                "videoAdds": {},
                "videoRemovals": {url: now},
                "reorderTime": 0,
                "ordering": None,
            })
    return True


def apply_sync_watch_later_package(pkg):
    """Mirror Android StateSync's syncWatchLater handler."""
    pkg = pkg or {}
    all_existing = get_watch_later()
    changed = False
    adds = pkg.get("videoAdds") or {}
    for video in pkg.get("videos") or []:
        video = models.video_from_watch_later(video)
        url = video.get("url") or ""
        if not url:
            continue
        existing = next((v for v in all_existing
                         if (v.get("url") or "") == url), None)
        time = _epoch_or_min(adds.get(url)) if url in adds else -1
        removal_time = get_watch_later_removal_time(url)
        if existing is None and time > removal_time:
            if add_to_watch_later(video, is_user_interaction=False,
                                  broadcast=False):
                changed = True
            if time > -1:
                set_watch_later_add_time(url, time)
    for url, value in (pkg.get("videoRemovals") or {}).items():
        watch = next((v for v in all_existing
                      if (v.get("url") or "") == url), None)
        if watch is None:
            continue
        creation = get_watch_later_removal_time(url)
        removal_time = _epoch_or_min(value)
        if creation < removal_time:
            if remove_from_watch_later(watch, is_user_interaction=False,
                                       time=removal_time, broadcast=False):
                changed = True
    pack_reorder = _epoch_or_min(pkg.get("reorderTime"))
    if pkg.get("reorderTime") is None:
        pack_reorder = 0
    local_reorder = get_watch_later_last_reorder_time()
    if local_reorder < pack_reorder and pkg.get("ordering") is not None:
        update_watch_later_ordering(
            smart_merge(list(pkg.get("ordering") or []),
                        get_watch_later_order()),
            notify=True)
        changed = True
    return changed
