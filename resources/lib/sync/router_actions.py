# -*- coding: utf-8 -*-
"""Router-side sync actions (pairing UI, device list, sync-now, forget).

Networking lives in SyncService inside the background service. The plugin
process talks to it over the existing loopback manifest-server HTTP endpoint
(``POST /sync/cmd``), with a direct in-process fallback for tests / headless
use.
"""
import json
import threading
import time
import urllib.request
import urllib.error

from ..kodiutils import get_setting, set_setting, log, notify, profile_path
from . import state as sync_state
from .service import SyncService
from .util import canon_key


_SINGLETON = None
_SINGLETON_LOCK = threading.Lock()

try:
    import xbmcgui
    _HAS_KODI = True
except ImportError:
    xbmcgui = None
    _HAS_KODI = False


def get_service():
    """Return the singleton SyncService for this addon process.

    The plugin process prepares identity (keypair + pairing code) from shared
    files but does not bind the listener; only service.py calls start().
    """
    global _SINGLETON
    with _SINGLETON_LOCK:
        if _SINGLETON is None:
            _SINGLETON = SyncService()
        if str(get_setting("sync_enabled", "false")).lower() == "true" and \
                not _SINGLETON.is_running:
            try:
                _SINGLETON._ensure_prepared()
            except Exception as exc:
                log("sync prepare failed: %s" % exc, "warning")
        return _SINGLETON


def reset_service_for_tests():
    global _SINGLETON
    with _SINGLETON_LOCK:
        if _SINGLETON is not None:
            try:
                _SINGLETON.stop()
            except Exception:
                pass
        _SINGLETON = None


# -- command execution -------------------------------------------------------
def run_command(action, payload=None, timeout=None):
    """Execute a sync command on the service. Returns a JSON-safe result."""
    svc = sync_state.get_active_service()
    if svc is None:
        svc = get_service()
        # In the plugin process only prepare; service.py owns networking.
    if action in ("pair", "sync_now_one", "sync_now_all", "start") and \
            not getattr(svc, "_active", False) and \
            str(get_setting("sync_enabled", "false")).lower() == "true":
        # The user may have enabled sync after Kodi started; bring the
        # listener/relay up on demand (inside the service process when run
        # through /sync/cmd).
        try:
            svc.start()
        except Exception as exc:
            log("sync: on-demand start failed: %s" % exc, "warning")
    if action == "status":
        return svc.status()
    if action == "start":
        svc.start()
        return svc.status()
    if action == "stop":
        svc.stop()
        return {"stopped": True}
    if action == "pair":
        info = payload
        timeout_ms = 10000
        if isinstance(info, dict) and info.get("timeout_ms"):
            timeout_ms = int(info.get("timeout_ms"))
        sess = svc.connect_and_pair(info, timeout_ms=timeout_ms)
        return {"public_key": sess.remote_public_key}
    if action == "sync_now_one":
        peer = payload.get("peer") if isinstance(payload, dict) else payload
        svc.sync_now(peer)
        return {"ok": True}
    if action == "sync_now_all":
        sessions = svc.sync_now(None)
        return {"count": len(sessions)}
    if action == "remove":
        peer = payload.get("peer") if isinstance(payload, dict) else payload
        svc.remove_authorized(peer)
        return {"ok": True}
    if action == "rename":
        peer = payload.get("peer")
        name = payload.get("name")
        svc.rename_device(peer, name)
        return {"ok": True}
    if action == "broadcast":
        subopcode = int(payload.get("subopcode"))
        data = payload.get("data")
        if not isinstance(data, str):
            data = json.dumps(data, separators=(",", ":"))
        sync_state.broadcast_data(subopcode, data)
        return {"ok": True}
    raise ValueError("unknown sync command: %s" % action)


def _service_command(action, payload=None, timeout=20.0):
    """Prefer the background service via loopback HTTP; fall back locally."""
    try:
        from ..playback import manifest_server
        port = manifest_server.published_port(profile_path())
    except Exception:
        port = None
    if port:
        body = json.dumps({
            "action": action,
            "payload": payload,
            "timeout": timeout,
        }).encode("utf-8")
        req = urllib.request.Request(
            "http://127.0.0.1:%d/sync/cmd" % port,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=max(2.0, timeout)) as resp:
                out = json.loads(resp.read().decode("utf-8"))
            if out.get("ok"):
                return out.get("result")
            raise RuntimeError(out.get("error") or "sync command failed")
        except urllib.error.HTTPError as he:
            try:
                out = json.loads(he.read().decode("utf-8"))
                raise RuntimeError(out.get("error") or ("HTTP %d" % he.code))
            except RuntimeError:
                raise
            except Exception:
                raise RuntimeError("HTTP %d" % he.code)
        except Exception as exc:
            log("sync: service HTTP command %s failed (%s), trying local"
                % (action, exc), "debug")
    return run_command(action, payload, timeout=timeout)


# -- router actions ----------------------------------------------------------
def action_root(router):
    items = [
        (router.url_for(action="sync_show_pairing_url"),
         "[ Show pairing URL ]", False, ""),
        (router.url_for(action="sync_pair_url"),
         "[ Pair with URL… ]", False, ""),
        (router.url_for(action="sync_devices"),
         "[ Paired devices… ]", True, ""),
        (router.url_for(action="sync_now_all"),
         "[ Sync now with all ]", False, ""),
    ]
    return items


def action_show_pairing_url(_router):
    svc = get_service()
    if str(get_setting("sync_enabled", "false")).lower() != "true":
        if _HAS_KODI:
            xbmcgui.Dialog().ok("Sync", "Sync is disabled. Enable it in Settings first.")
        return
    try:
        svc._ensure_prepared()
    except Exception as exc:
        notify("Sync error: %s" % exc)
        return
    url = svc.get_pairing_url()
    if not url:
        notify("Sync: no pairing URL available")
        return
    log("sync pairing URL: %s (code=%s)" % (url, svc.pairing_code), "info")
    if _HAS_KODI:
        xbmcgui.Dialog().ok(
            "Sync pairing URL",
            "On the other device, paste this URL into the 'Pair with URL' menu.\n\n"
            "Copy it character-for-character — base64 is fragile to manual retyping.\n\n"
            "Pairing code: %s\n\n%s" % (svc.pairing_code, url))
    notify("Pairing code: %s" % svc.pairing_code)


def action_pair_url(_router):
    if not _HAS_KODI:
        return
    url = xbmcgui.Dialog().input("Paste grayjay://sync/ URL")
    if not url:
        return
    svc = get_service()
    if str(get_setting("sync_enabled", "false")).lower() != "true":
        if not xbmcgui.Dialog().yesno("Sync disabled",
                                       "Sync is not enabled. Start it now?"):
            return
        set_setting("sync_enabled", "true")
        svc._ensure_prepared()
    info = svc.parse_pairing_url(url.strip())
    if not info:
        notify("Invalid pairing URL")
        return
    _pair_worker(svc, info)


def _pair_worker(svc, info):
    name = info.get("name") or info.get("publicKey") or "(unknown)"

    def work():
        try:
            notify("Pairing with %s…" % str(name)[:12])
            _service_command("pair", info, timeout=25.0)
            notify("Paired with %s" % str(name)[:12])
        except Exception as exc:
            log("pairing failed: %s" % exc, "error")
            notify("Pairing failed: %s" % exc)

    threading.Thread(target=work, name="sync-pair-ui", daemon=True).start()


def action_devices(router):
    svc = get_service()
    try:
        devs = svc.list_authorized()
    except Exception:
        devs = {}
    if not devs:
        return [(router.url_for(action="sync_root"),
                 "No paired devices yet", False, "")]
    items = []
    for pk, info in sorted(devs.items(),
                           key=lambda kv: (kv[1].get("name") or "").lower()):
        info = info or {}
        label = "%s  ·  %s" % (info.get("name") or (pk[:8] + "..."),
                               info.get("last_address", ""))
        ctx = [
            ("Sync now",
             "RunPlugin(%s)" % router.url_for(action="sync_now_one", peer=pk)),
            ("Rename",
             "RunPlugin(%s)" % router.url_for(action="sync_rename", peer=pk)),
            ("Forget device",
             "RunPlugin(%s)" % router.url_for(action="sync_forget", peer=pk)),
        ]
        items.append((router.url_for(action="sync_devices"), label, True, "",
                      None, ctx))
    return items


def action_now_one(router):
    peer = router.args.get("peer")
    if not peer:
        return

    active = sync_state.get_active_service()
    if active is not None and active.get_session(peer) is not None:
        try:
            notify("Syncing…")
            _service_command("sync_now_one", {"peer": peer}, timeout=20.0)
            notify("Synced")
        except Exception as exc:
            log("sync now failed: %s" % exc, "error")
            notify("Sync failed: %s" % exc)
        return

    def work():
        try:
            notify("Syncing…")
            _service_command("sync_now_one", {"peer": peer}, timeout=20.0)
            notify("Synced")
        except Exception as exc:
            log("sync now failed: %s" % exc, "error")
            notify("Sync failed: %s" % exc)

    threading.Thread(target=work, name="sync-now-one", daemon=True).start()


def action_now_all(_router):
    try:
        res = _service_command("sync_now_all", timeout=10.0)
        if res and res.get("count") == 0:
            notify("No active sync sessions")
        else:
            notify("Sync complete")
    except Exception as exc:
        log("sync now all failed: %s" % exc, "error")
        notify("Sync failed: %s" % exc)


def action_rename(router):
    if not _HAS_KODI:
        return
    peer = router.args.get("peer")
    svc = get_service()
    info = svc.list_authorized().get(canon_key(peer), {})
    new_name = xbmcgui.Dialog().input("Rename device",
                                       defaultt=info.get("name", ""))
    if new_name:
        try:
            _service_command("rename", {"peer": peer, "name": new_name},
                             timeout=5.0)
        except Exception as exc:
            notify("Rename failed: %s" % exc)


def action_forget(router):
    peer = router.args.get("peer")
    if not peer:
        return
    if _HAS_KODI:
        if not xbmcgui.Dialog().yesno("Forget device",
                                       "Forget this paired device?"):
            return
    try:
        _service_command("remove", {"peer": peer}, timeout=5.0)
        notify("Device forgotten")
    except Exception as exc:
        notify("Forget failed: %s" % exc)


def run_full_sync(sess):
    """Compatibility helper: send a state-exchange packet to a session."""
    sync_state.check_for_sync(sess)
