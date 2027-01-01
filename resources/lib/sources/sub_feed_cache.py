# -*- coding: utf-8 -*-
"""Disk-backed cache for the aggregated subscription feed.

The Subscriptions listing merges 150+ `getChannelContents` calls into one
newest-first list. On a fresh Kodi start that takes many seconds; without
a cache the user stares at a blank directory until it's done. This module
persists the last successful merge per group (keyed by group id, or
"__all__" for the un-grouped view) so the listing can render instantly
from disk while a background thread refreshes from the network.

Stale-on-write, not stale-on-load: we save *after* every successful
refresh and serve the cached version regardless of age. Items older than
the cache window fall off naturally — they'll be replaced or pushed down
once the network refresh returns.
"""
import json
import os
import re
import ssl
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

from ..kodiutils import log, profile_path, resolve_ca_bundle


# How many of the newest items get a description fetched from their channel's
# RSS feed. Hades shows at most 20 titles per Home widget; a little more keeps
# the list hero useful when opening the folder too.
_DESCRIBE_COUNT = 30
_YOUTUBE_ID = re.compile(r"(?:[?&]v=|youtu\.be/|/vi/)([A-Za-z0-9_-]{11})")
_CHANNEL_ID = re.compile(r"/channel/(UC[A-Za-z0-9_-]+)")


def _video_id(v):
    url = v.get("url") or ""
    m = _YOUTUBE_ID.search(url)
    if m:
        return m.group(1)
    for t in ((v.get("thumbnails") or {}).get("sources") or []):
        m = _YOUTUBE_ID.search(t.get("url") or "")
        if m:
            return m.group(1)
    return ""


def _channel_id(v):
    author = v.get("author") or {}
    m = _CHANNEL_ID.search(author.get("url") or "")
    if m:
        return m.group(1)
    ident = author.get("id")
    if isinstance(ident, dict):
        value = ident.get("value") or ""
        if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", value):
            return value
    return ""


def _clean_description(text):
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text) > 2000:
        text = text[:1997].rstrip() + "…"
    return text


def _rss_descriptions(channel_ids):
    """Map video id -> description from each channel's YouTube RSS feed."""
    ns = {
        "a": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
        "media": "http://search.yahoo.com/mrss/",
    }

    bundle = resolve_ca_bundle()
    context = ssl.create_default_context(cafile=bundle) if isinstance(bundle, str) else None

    def fetch(channel_id):
        url = "https://www.youtube.com/feeds/videos.xml?channel_id=" + channel_id
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        kwargs = {"timeout": 10}
        if context is not None:
            kwargs["context"] = context
        with urllib.request.urlopen(req, **kwargs) as resp:
            root = ET.fromstring(resp.read())
        found = {}
        for entry in root.findall("a:entry", ns):
            vid = entry.findtext("yt:videoId", default="", namespaces=ns)
            desc = entry.findtext("media:group/media:description", default="",
                                  namespaces=ns)
            if vid and desc.strip():
                found[vid] = _clean_description(desc)
        return found

    result = {}
    if not channel_ids:
        return result
    with ThreadPoolExecutor(max_workers=min(6, len(channel_ids))) as pool:
        futures = {cid: pool.submit(fetch, cid) for cid in channel_ids}
        for cid, future in futures.items():
            try:
                result.update(future.result())
            except Exception as exc:
                log("subfeed RSS %s failed: %s" % (cid, exc), "debug")
    return result


def _cache_path():
    return os.path.join(profile_path(), "sub_feed_cache.json")


def _read():
    try:
        with open(_cache_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
            if isinstance(data, dict):
                return data
    except (IOError, OSError, ValueError):
        pass
    return {}


def _write(data):
    path = _cache_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    except (IOError, OSError):
        pass
    fd, tmp = tempfile.mkstemp(prefix=".subfeed.", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def load(group_key):
    """Return the cached feed list for this group, or [] if none."""
    if not group_key:
        group_key = "__all__"
    return _read().get(group_key) or []


def save(group_key, collected):
    """Persist the freshly-aggregated feed list for this group."""
    if not group_key:
        group_key = "__all__"
    data = _read()
    data[group_key] = collected
    _write(data)


def clear(group_key=None):
    """Drop one group's cache entry, or everything if group_key is None."""
    if group_key is None:
        _write({})
        return
    data = _read()
    data.pop(group_key, None)
    _write(data)


def refresh_now():
    """Rebuild the aggregated cache from the network.

    Lives here (not in service.py) so the manifest server's HTTP handler
    can trigger it without a circular import — the handler runs in the
    service process but can't import `service` mid-load. Returns the
    number of items written to the top-level cache."""
    import json
    try:
        from . import subscriptions as subs, groups as grp
    except Exception as exc:
        log("subfeed refresh: imports failed: %s" % exc, "warning")
        return 0
    try:
        from ..engine.bridge import create_enabled_bridge
    except Exception as exc:
        log("subfeed refresh: bridge import failed: %s" % exc, "warning")
        return 0

    def _normalize(raw):
        if raw is None:
            return []
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (ValueError, TypeError):
                return []
        if isinstance(raw, dict):
            return raw.get("results") or raw.get("items") or []
        if isinstance(raw, list):
            return raw
        return []

    feed_subs = subs.list_subscriptions()
    if not feed_subs:
        save("__all__", [])
        return 0

    # Keep descriptions we fetched earlier; feed listings don't carry them.
    old_desc = {}
    for pair in load("__all__"):
        if isinstance(pair, (list, tuple)) and len(pair) >= 2 and isinstance(pair[1], dict):
            url = pair[1].get("url")
            desc = pair[1].get("description")
            if url and desc:
                old_desc[url] = desc

    collected = []
    for s in feed_subs:
        try:
            bridge = create_enabled_bridge(s["source"])
            if bridge is None:
                continue
            try:
                raw = bridge.call("getChannelContents",
                                  [s["url"], None, None, [], None])
            finally:
                try:
                    bridge.close()
                except Exception:
                    pass
            for v in _normalize(raw):
                if isinstance(v, dict):
                    collected.append((s["source"], v))
        except Exception as exc:
            log("subfeed channel %s failed: %s" % (s.get("url"), exc),
                "warning")
            continue
    collected.sort(key=lambda sv: (sv[1].get("datetime") or 0), reverse=True)

    for _, v in collected:
        if not v.get("description") and v.get("url") in old_desc:
            v["description"] = old_desc[v["url"]]

    # Fill descriptions for the newest titles from the channels' RSS feeds.
    # One small request per channel covers every video of that channel among
    # the newest items, and Hades shows the description as the plot.
    by_channel = {}
    for _, v in collected[:_DESCRIBE_COUNT]:
        if v.get("description"):
            continue
        cid = _channel_id(v)
        vid = _video_id(v)
        if cid and vid:
            by_channel.setdefault(cid, []).append(v)
    if by_channel:
        described = _rss_descriptions(list(by_channel))
        for vids in by_channel.values():
            for v in vids:
                desc = described.get(_video_id(v))
                if desc:
                    v["description"] = desc

    save("__all__", collected)

    for g in grp.list_groups():
        members = {(m.get("source"), m.get("url"))
                   for m in g.get("members", [])}
        if not members:
            save(g["id"], [])
            continue
        filtered = [(src, v) for src, v in collected
                    if (src, v.get("url")) in members]
        filtered.sort(key=lambda sv: (sv[1].get("datetime") or 0), reverse=True)
        save(g["id"], filtered)

    return len(collected)
