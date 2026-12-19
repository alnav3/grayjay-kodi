# -*- coding: utf-8 -*-
"""Local, cross-platform subscriptions plus Android-compatible sync state.

Stored as JSON at <profile>/subscriptions.json.  A subscription is keyed by
(source, url) locally, while the sync wire format uses Grayjay Android's
``Subscription`` object (channel.id.pluginId carries the source id).
Removal timestamps are kept in <profile>/sync/subscriptions_removed.json.
"""
import json
import os

from ..kodiutils import profile_path, log
from ..sync import models
from ..sync.util import atomic_write_json, now_seconds, parse_epoch


SYNC_OPCODE = 202


def _path():
    return os.path.join(profile_path(), "subscriptions.json")


def _removed_path():
    return os.path.join(profile_path(), "sync", "subscriptions_removed.json")


def list_subscriptions():
    p = _path()
    if not os.path.isfile(p):
        return []
    try:
        with open(p, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except Exception as exc:
        log("failed to read subscriptions: %s" % exc, "warning")
        return []


def _save(subs):
    atomic_write_json(_path(), subs, indent=2)


def _load_removals():
    try:
        with open(_removed_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _save_removals(removals):
    try:
        atomic_write_json(_removed_path(), removals)
    except Exception as exc:
        log("failed to save subscription removals: %s" % exc, "warning")


def get_subscription_removals():
    return _load_removals()


def get_subscription_removal_time(url):
    """Epoch seconds, or -1 when this url was never removed."""
    removals = _load_removals()
    for key, val in removals.items():
        if key.lower() == (url or "").lower():
            return parse_epoch(val)
    return -1


def _broadcast(obj):
    try:
        from ..sync import state as sync_state
        sync_state.broadcast_json_data(SYNC_OPCODE, obj)
    except Exception as exc:
        log("subscriptions: sync broadcast failed: %s" % exc, "debug")


def _find_by_url(subs, url):
    for s in subs:
        if s.get("url") == url:
            return s
        if url in (s.get("urlAlternatives") or []):
            return s
    return None


def get_subscription(url):
    subs = list_subscriptions()
    s = _find_by_url(subs, url)
    if s:
        return s
    low = (url or "").lower()
    for s in subs:
        if (s.get("url") or "").lower() == low:
            return s
    return None


def get_subscription_by_url(url):
    return get_subscription(url)


def _source_for_url(url):
    s = get_subscription(url)
    return (s or {}).get("source") or ""


def _name_for_url(url):
    s = get_subscription(url)
    return (s or {}).get("name") or ""


def is_subscribed(source_id, url):
    return any(s.get("source") == source_id and s.get("url") == url
               for s in list_subscriptions())


def add_subscription(source_id, url, name="", thumbnail="", creation_time=None,
                     do_broadcast=True):
    subs = list_subscriptions()
    if any(s.get("source") == source_id and s.get("url") == url for s in subs):
        return False
    entry = {
        "source": source_id,
        "url": url,
        "name": name or url,
        "thumbnail": thumbnail,
        "creationTime": (int(creation_time) if creation_time is not None
                         else now_seconds()),
        "playbackSeconds": 0,
        "playbackViews": 0,
    }
    subs.append(entry)
    _save(subs)
    _invalidate_feed_cache()
    log("subscribed: %s (%s)" % (name or url, source_id), "info")
    if do_broadcast:
        _broadcast({
            "subscriptions": [models.serialize_subscription(entry)],
            "subscriptionRemovals": {},
        })
    return True


def _remove_entry(entry, removed_url=None):
    """Remove one entry without recording/broadcasting anything."""
    subs = list_subscriptions()
    target_url = entry.get("url")
    new = [s for s in subs if not (s.get("url") == target_url and
                                   s.get("source") == entry.get("source"))]
    if len(new) == len(subs):
        return False
    _save(new)
    _invalidate_feed_cache()
    return True


def remove_subscription(source_id, url, is_user_action=True, removal_time=None,
                        do_broadcast=True):
    subs = list_subscriptions()
    new = [s for s in subs
           if not (s.get("source") == source_id and s.get("url") == url)]
    if len(new) == len(subs):
        return False
    _save(new)
    _invalidate_feed_cache()
    log("unsubscribed: %s (%s)" % (url, source_id), "info")
    if is_user_action:
        ts = int(removal_time) if removal_time is not None else now_seconds()
        removals = _load_removals()
        old = parse_epoch(removals.get(url), -1)
        if ts > old:
            removals[url] = ts
            _save_removals(removals)
        if do_broadcast:
            _broadcast({
                "subscriptions": [],
                "subscriptionRemovals": {url: ts},
            })
    return True


def apply_subscription_removals(removals):
    """Apply Android's applySubscriptionRemovals(). Returns removed entries."""
    if not isinstance(removals, dict) or not removals:
        return []
    subs = list_subscriptions()
    removed = []
    for key, value in removals.items():
        sub = None
        for s in subs:
            if (s.get("url") or "").lower() == (key or "").lower():
                sub = s
                break
        if sub is None:
            continue
        rem_ts = parse_epoch(value)
        created = parse_epoch(sub.get("creationTime", sub.get("creation_time", 0)))
        if rem_ts > created:
            if _remove_entry(sub, key):
                removed.append(sub)
    # Merge removal timestamps, newest wins (matches setAllAndSave predicate).
    stored = _load_removals()
    changed = False
    for key, value in removals.items():
        new_ts = parse_epoch(value)
        old = parse_epoch(stored.get(key), -1)
        if old is None or old < new_ts:
            if stored.get(key) != new_ts:
                stored[key] = new_ts
                changed = True
    if changed:
        _save_removals(stored)
    return removed


def apply_sync_subscriptions_package(pkg):
    """Mirror Android StateSync.handleSyncSubscriptionPackage()."""
    pkg = pkg or {}
    added = []
    for sub in pkg.get("subscriptions") or []:
        entry = models.subscription_from_serialized(sub, _source_for_url)
        url = entry.get("url") or ""
        if not url:
            continue
        existing = _find_by_url(list_subscriptions(), url)
        if existing is None:
            removal_time = get_subscription_removal_time(url)
            created = parse_epoch(sub.get("creationTime"))
            if created > removal_time:
                if add_subscription(entry.get("source") or "",
                                    url,
                                    entry.get("name") or url,
                                    entry.get("thumbnail") or "",
                                    creation_time=created,
                                    do_broadcast=False):
                    # Keep metadata / raw Android shape for future round-trips.
                    subs = list_subscriptions()
                    stored = _find_by_url(subs, url)
                    if stored is not None:
                        for k in ("sync_raw", "banner", "subscribers",
                                  "description", "links", "urlAlternatives",
                                  "playbackSeconds", "playbackViews"):
                            if k in entry:
                                stored[k] = entry[k]
                        _save(subs)
                    added.append(entry)
        else:
            changed = False
            ps = max(int(existing.get("playbackSeconds") or 0),
                     int(sub.get("playbackSeconds") or 0))
            pv = max(int(existing.get("playbackViews") or 0),
                     int(sub.get("playbackViews") or 0))
            if ps != int(existing.get("playbackSeconds") or 0):
                existing["playbackSeconds"] = ps
                changed = True
            if pv != int(existing.get("playbackViews") or 0):
                existing["playbackViews"] = pv
                changed = True
            if changed:
                subs = list_subscriptions()
                for s in subs:
                    if s.get("url") == existing.get("url"):
                        s["playbackSeconds"] = ps
                        s["playbackViews"] = pv
                _save(subs)
    removed = apply_subscription_removals(pkg.get("subscriptionRemovals") or {})
    if added or removed:
        _invalidate_feed_cache()
    if len(added) > 3:
        log("sync: %d subscriptions merged from peer" % len(added), "info")
    elif added:
        log("sync: subscriptions merged: %s"
            % ", ".join(a.get("name") or a.get("url") for a in added), "info")
    if removed:
        log("sync: %d subscriptions removed by peer" % len(removed), "info")
    return added, removed


def get_sync_subscriptions_package():
    return {
        "subscriptions": [models.serialize_subscription(s)
                          for s in list_subscriptions()],
        "subscriptionRemovals": {
            k: parse_epoch(v) for k, v in _load_removals().items()
        },
    }


def get_sync_subscriptions_package_string():
    from ..sync.util import json_dumps
    return json_dumps(get_sync_subscriptions_package())


def _invalidate_feed_cache():
    """Drop the cached aggregated feed so the next open rebuilds it."""
    try:
        from .sub_feed_cache import clear as _clear_cache
        _clear_cache()
    except Exception:
        pass
