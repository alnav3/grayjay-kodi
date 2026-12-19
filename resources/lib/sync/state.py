# -*- coding: utf-8 -*-
"""StateSync equivalent: applies Grayjay Android sync packages locally.

The package/sub-opcode format is identical to
``app/src/main/java/com/futo/platformplayer/states/StateSync.kt`` so a Kodi box
and the Android app can sync subscriptions, subscription groups, playlists,
Watch Later and history in both directions.
"""
import base64
import io
import json
import os
import threading
import time
import zipfile

from ..kodiutils import profile_path, log
from . import models
from .opcodes import GJSyncOpcodes, Opcode
from .util import (atomic_write_json, canon_key, json_dumps, json_loads,
                   now_seconds, parse_epoch, read_json)


_LOCKS = {
    "subscriptions": threading.RLock(),
    "groups": threading.RLock(),
    "playlists": threading.RLock(),
    "watch_later": threading.RLock(),
    "sessions": threading.RLock(),
}

_ACTIVE_SERVICE = None
_OUTBOX_LOCK = threading.RLock()


def set_active_service(service):
    global _ACTIVE_SERVICE
    _ACTIVE_SERVICE = service


def get_active_service():
    return _ACTIVE_SERVICE


# -- per-peer sync session data ---------------------------------------------
def _session_data_path():
    return os.path.join(profile_path(), "sync", "session_data.json")


def _load_session_map():
    data = read_json(_session_data_path(), {})
    return data if isinstance(data, dict) else {}


def get_sync_session_data(public_key):
    key = canon_key(public_key)
    with _LOCKS["sessions"]:
        row = _load_session_map().get(key) or {}
    return {
        "publicKey": public_key,
        "lastHistory": parse_epoch(row.get("lastHistory"), 0),
        "lastSubscription": parse_epoch(row.get("lastSubscription"), 0),
    }


def get_sync_session_data_string(public_key):
    return json_dumps(get_sync_session_data(public_key))


def save_sync_session_data(data):
    if not isinstance(data, dict):
        return
    key = canon_key(data.get("publicKey") or data.get("public_key") or "")
    if not key:
        return
    row = {
        "publicKey": data.get("publicKey") or data.get("public_key") or key,
        "lastHistory": parse_epoch(data.get("lastHistory",
                                           data.get("last_history")), 0),
        "lastSubscription": parse_epoch(
            data.get("lastSubscription", data.get("last_subscription")), 0),
    }
    with _LOCKS["sessions"]:
        mapping = _load_session_map()
        mapping[key] = row
        atomic_write_json(_session_data_path(), mapping)


# -- outbox for plugin-process broadcasts -----------------------------------
def _outbox_dir():
    d = os.path.join(profile_path(), "sync", "outbox")
    if not os.path.isdir(d):
        os.makedirs(d)
    return d


def broadcast_data(subopcode, payload_str):
    payload = payload_str.encode("utf-8") if isinstance(payload_str, str) else bytes(payload_str)
    svc = _ACTIVE_SERVICE
    if svc is not None:
        try:
            if not svc.get_authorized_sessions():
                return
            for session in list(svc.get_authorized_sessions()):
                try:
                    # Android's StateSync.broadcast uses raw DATA (no gzip).
                    session.send(Opcode.DATA, subopcode, payload, None)
                except Exception as exc:
                    log("sync broadcast failed: %s" % exc, "debug")
            return
        except Exception as exc:
            log("sync broadcast failed: %s" % exc, "debug")
            return
    # Plugin process (or no service yet): leave it for the service to send.
    try:
        name = "%f-%d.json" % (time.time(), os.getpid())
        atomic_write_json(os.path.join(_outbox_dir(), name), {
            "subopcode": int(subopcode),
            "data": payload.decode("utf-8", "replace"),
        })
    except Exception as exc:
        log("sync outbox write failed: %s" % exc, "debug")


def broadcast_json_data(subopcode, obj):
    broadcast_data(subopcode, json_dumps(obj))


def flush_outbox(service=None):
    svc = service or _ACTIVE_SERVICE
    if svc is None:
        return
    with _OUTBOX_LOCK:
        d = _outbox_dir()
        try:
            files = sorted(os.listdir(d))
        except OSError:
            return
        for name in files:
            if not name.endswith(".json"):
                continue
            path = os.path.join(d, name)
            try:
                rec = read_json(path)
                if not isinstance(rec, dict):
                    os.remove(path)
                    continue
                subopcode = int(rec.get("subopcode", 0))
                payload = str(rec.get("data") or "").encode("utf-8")
                for session in list(svc.get_authorized_sessions()):
                    try:
                        session.send(Opcode.DATA, subopcode, payload, None)
                    except Exception as exc:
                        log("sync outbox send failed: %s" % exc, "debug")
                try:
                    os.remove(path)
                except OSError:
                    pass
            except Exception as exc:
                log("sync outbox processing failed: %s" % exc, "debug")
                try:
                    os.remove(path)
                except OSError:
                    pass


# -- data handlers -----------------------------------------------------------
def check_for_sync(session):
    try:
        session.send_data(GJSyncOpcodes.sync_state_exchange,
                          get_sync_session_data_string(session.remote_public_key))
    except Exception as exc:
        log("sync check_for_sync failed: %s" % exc, "warning")


def on_session_authorized(service, session, is_newly_authorized, is_new_session):
    if is_new_session:
        t = threading.Thread(target=check_for_sync, args=(session,),
                             name="sync-state-exchange", daemon=True)
        t.start()


def _parse_json_payload(data):
    if isinstance(data, (bytes, bytearray)):
        data = data.decode("utf-8")
    return json.loads(data)


def _handle_sync_export(session, data):
    """Best-effort import of an Android backup stream (syncExport=201)."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(bytes(data)))
    except Exception:
        return
    try:
        names = zf.namelist()
        subs_name = next((n for n in names
                          if n.lower().endswith("subscriptions") or
                          "subscriptions" in n.lower()), None)
        channels_name = next((n for n in names
                              if "cache_channels" in n.lower() or
                              "channels" in n.lower()), None)
        if not subs_name:
            return
        try:
            raw_subs = json.loads(zf.read(subs_name).decode("utf-8"))
        except Exception:
            return
        channels = []
        if channels_name:
            try:
                channels = json.loads(zf.read(channels_name).decode("utf-8"))
            except Exception:
                channels = []
        by_url = {}
        for ch in channels or []:
            if isinstance(ch, dict) and ch.get("url"):
                by_url[ch["url"]] = ch
        subs = []
        for item in raw_subs or []:
            url = item if isinstance(item, str) else (
                item.get("url") if isinstance(item, dict) else None)
            if not url:
                continue
            ch = by_url.get(url)
            if not ch:
                continue
            subs.append({
                "channel": ch,
                "creationTime": now_seconds(),
            })
        if subs:
            import json as _json
            payload = {
                "subscriptions": subs,
                "subscriptionRemovals": {},
            }
            _handle_sync_subscriptions(_json.dumps(payload))
    finally:
        try:
            zf.close()
        except Exception:
            pass


def _handle_sync_subscriptions(raw):
    from ..sources import subscriptions as subs_mod
    pkg = json.loads(raw) if isinstance(raw, str) else raw
    with _LOCKS["subscriptions"]:
        subs_mod.apply_sync_subscriptions_package(pkg)


def _handle_sync_groups(raw):
    from ..sources import groups as grp_mod
    pkg = json.loads(raw) if isinstance(raw, str) else raw
    with _LOCKS["groups"]:
        grp_mod.apply_sync_groups_package(pkg)


def _handle_sync_playlists(raw):
    from .. import playlists
    pkg = json.loads(raw) if isinstance(raw, str) else raw
    with _LOCKS["playlists"]:
        playlists.apply_sync_playlists_package(pkg)


def _handle_sync_watch_later(raw):
    from .. import playlists
    pkg = json.loads(raw) if isinstance(raw, str) else raw
    with _LOCKS["watch_later"]:
        playlists.apply_sync_watch_later_package(pkg)


def _handle_sync_history(session, raw):
    from .. import watch
    history = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(history, list):
        return
    updated, last_date = watch.apply_sync_history(history)
    if history:
        if len(history) == 1:
            try:
                v = (history[0].get("video") or {})
                log("sync history update '%s' position=%s"
                    % (v.get("name"), history[0].get("position")), "info")
            except Exception:
                pass
        peer_key = getattr(session, "remote_public_key", None) or ""
        log("sync history received %d entries (applied %d) from %s"
            % (len(history), updated, peer_key[:8]), "info")
    if session is not None and last_date and len(history) > 1:
        with _LOCKS["sessions"]:
            data = get_sync_session_data(session.remote_public_key)
            if last_date > parse_epoch(data.get("lastHistory"), 0):
                data["lastHistory"] = last_date
                save_sync_session_data(data)


def _handle_sync_state_exchange(session, raw):
    session_data = json.loads(raw) if isinstance(raw, str) else raw
    peer = session.remote_public_key
    log("sync state exchange from %s (lastHistory=%s, lastSub=%s)"
        % (peer[:8],
           session_data.get("lastHistory") if isinstance(session_data, dict) else "?",
           session_data.get("lastSubscription") if isinstance(session_data, dict) else "?"), "info")

    from ..sources import subscriptions as subs_mod, groups as grp_mod
    from .. import playlists, watch

    package_str = json_dumps(subs_mod.get_sync_subscriptions_package())
    session.send_data(GJSyncOpcodes.sync_subscriptions, package_str)

    group_str = json_dumps(grp_mod.get_sync_subscription_groups_package())
    session.send_data(GJSyncOpcodes.sync_subscription_groups, group_str)

    playlist_str = json_dumps(playlists.get_sync_playlists_package())
    session.send_data(GJSyncOpcodes.sync_playlists, playlist_str)

    watch_later_str = json_dumps(playlists.get_watch_later_sync_packet(False))
    session.send_data(GJSyncOpcodes.sync_watch_later, watch_later_str)

    last_history = 0
    if isinstance(session_data, dict):
        last_history = parse_epoch(session_data.get("lastHistory"), 0)
    recent = watch.get_recent_history(last_history)
    if recent:
        session.send_json_data(GJSyncOpcodes.sync_history, recent)


def _handle_send_to_device(session, raw):
    try:
        obj = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return
    url = obj.get("url") or ""
    position = obj.get("position") or 0
    log("sync send-to-device url=%s position=%s" % (url, position), "info")
    try:
        from ..kodiutils import notify
        notify("Sent from %s: %s" % (session.display_name, url))
    except Exception:
        pass


def handle_data(session, opcode, subopcode, data):
    """Entry point wired to SyncSession's data handler."""
    if isinstance(data, bytearray):
        data = bytes(data)
    try:
        if subopcode == GJSyncOpcodes.send_to_devices:
            _handle_send_to_device(session, data)
        elif subopcode == GJSyncOpcodes.sync_state_exchange:
            _handle_sync_state_exchange(session, data)
        elif subopcode == GJSyncOpcodes.sync_export:
            _handle_sync_export(session, data)
        elif subopcode == GJSyncOpcodes.sync_subscriptions:
            if isinstance(data, (bytes, bytearray)):
                data = data.decode("utf-8")
            _handle_sync_subscriptions(data)
            try:
                pkg = json.loads(data)
                subs = pkg.get("subscriptions") or []
                if subs:
                    newest = max(parse_epoch(s.get("creationTime"))
                                 for s in subs if isinstance(s, dict))
                    with _LOCKS["sessions"]:
                        ses_data = get_sync_session_data(session.remote_public_key)
                        if newest > parse_epoch(ses_data.get("lastSubscription"), 0):
                            ses_data["lastSubscription"] = newest
                            save_sync_session_data(ses_data)
            except Exception:
                pass
        elif subopcode == GJSyncOpcodes.sync_subscription_groups:
            if isinstance(data, (bytes, bytearray)):
                data = data.decode("utf-8")
            _handle_sync_groups(data)
        elif subopcode == GJSyncOpcodes.sync_playlists:
            if isinstance(data, (bytes, bytearray)):
                data = data.decode("utf-8")
            _handle_sync_playlists(data)
        elif subopcode == GJSyncOpcodes.sync_watch_later:
            if isinstance(data, (bytes, bytearray)):
                data = data.decode("utf-8")
            _handle_sync_watch_later(data)
        elif subopcode == GJSyncOpcodes.sync_history:
            if isinstance(data, (bytes, bytearray)):
                data = data.decode("utf-8")
            _handle_sync_history(session, data)
        elif subopcode == GJSyncOpcodes.sync_plugin_credentials:
            log("sync: ignoring syncPluginCredentials (not supported on Kodi)", "debug")
        else:
            log("sync: unknown data subopcode %s" % subopcode, "debug")
    except Exception as exc:
        log("sync: failed to handle subopcode %s: %s" % (subopcode, exc), "warning")
