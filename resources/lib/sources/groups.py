# -*- coding: utf-8 -*-
"""Subscription groups (Grayjay-style) with Android-compatible sync fields.

Stored as JSON at <profile>/sub_groups.json.  A group also carries the fields
Grayjay Android's ``SubscriptionGroup`` model exchanges during sync (image,
priority, lastChange, creationTime) and its members are mapped to/from the
Android ``urls`` list.
"""
import json
import os
import re

from ..kodiutils import profile_path, log
from ..sync import models
from ..sync.util import atomic_write_json, now_seconds, parse_epoch


SYNC_OPCODE = 204


def _path():
    return os.path.join(profile_path(), "sub_groups.json")


def _removed_path():
    return os.path.join(profile_path(), "sync", "groups_removed.json")


def list_groups():
    p = _path()
    if not os.path.isfile(p):
        return []
    try:
        with open(p, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, list):
            return []
        for g in data:
            g.setdefault("members", [])
            g.setdefault("image", None)
            g.setdefault("priority", 99)
            g.setdefault("creationTime", 0)
            g.setdefault("lastChange", 0)
        return data
    except Exception as exc:
        log("failed to read groups: %s" % exc, "warning")
        return []


def _save(groups):
    atomic_write_json(_path(), groups, indent=2)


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
        log("failed to save group removals: %s" % exc, "warning")


def get_group_removals():
    return _load_removals()


def get_group(group_id):
    for g in list_groups():
        if g.get("id") == group_id:
            return g
    return None


def _source_for_url(url):
    try:
        from . import subscriptions as subs
        s = subs.get_subscription(url)
        return (s or {}).get("source") or ""
    except Exception:
        return ""


def _name_for_url(url):
    try:
        from . import subscriptions as subs
        s = subs.get_subscription(url)
        return (s or {}).get("name") or ""
    except Exception:
        return ""


def _slugify(name, existing):
    base = re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", (name or "").lower())).strip("-")
    base = base or "group"
    slug, n = base, 2
    while slug in existing:
        slug = "%s-%d" % (base, n)
        n += 1
    return slug


def _broadcast(obj):
    try:
        from ..sync import state as sync_state
        sync_state.broadcast_json_data(SYNC_OPCODE, obj)
    except Exception as exc:
        log("groups: sync broadcast failed: %s" % exc, "debug")


def create_group(name, id=None, creation_time=None, do_broadcast=True):
    """Create a group; returns it. Names need not be unique (ids are)."""
    groups = list_groups()
    gid = id or _slugify(name, {g.get("id") for g in groups})
    now = now_seconds()
    group = {
        "id": gid,
        "name": name or gid,
        "members": [],
        "image": None,
        "priority": 99,
        "lastChange": now,
        "creationTime": int(creation_time) if creation_time is not None else now,
    }
    groups.append(group)
    _save(groups)
    log("created group %s (%s)" % (group["name"], gid), "info")
    if do_broadcast:
        _broadcast({"groups": [models.serialize_group(group)], "groupRemovals": {}})
    return group


def _store_and_broadcast(groups, group, touch=True, do_broadcast=True):
    if touch:
        group["lastChange"] = now_seconds()
    _save(groups)
    if do_broadcast:
        _broadcast({"groups": [models.serialize_group(group)], "groupRemovals": {}})


def rename_group(group_id, name):
    groups = list_groups()
    for g in groups:
        if g.get("id") == group_id:
            g["name"] = name
            _store_and_broadcast(groups, g)
            return True
    return False


def delete_group(group_id, is_user_action=True, removal_time=None,
                 do_broadcast=True):
    groups = list_groups()
    target = None
    new = []
    for g in groups:
        if g.get("id") == group_id:
            target = g
        else:
            new.append(g)
    if target is None:
        return False
    _save(new)
    log("deleted group %s" % group_id, "info")
    if is_user_action:
        ts = int(removal_time) if removal_time is not None else now_seconds()
        removals = _load_removals()
        old = parse_epoch(removals.get(group_id), -1)
        if ts > old:
            removals[group_id] = ts
            _save_removals(removals)
        if do_broadcast:
            _broadcast({"groups": [], "groupRemovals": {group_id: ts}})
    return True


def _key(member):
    return (member.get("source"), member.get("url"))


def is_member(group_id, source_id, url):
    g = get_group(group_id)
    if not g:
        return False
    return any(m.get("url") == url or _key(m) == (source_id, url)
               for m in g.get("members", []))


def set_members(group_id, members, do_broadcast=True):
    """Replace a group's membership wholesale. `members` is a list of
    {"source","url"} dicts (extra keys like "name" are kept)."""
    groups = list_groups()
    for g in groups:
        if g.get("id") == group_id:
            seen, clean = set(), []
            for m in members:
                url = m.get("url")
                source = m.get("source") or _source_for_url(url)
                if url and url not in seen:
                    seen.add(url)
                    clean.append({"source": source, "url": url,
                                  "name": m.get("name") or _name_for_url(url)})
            g["members"] = clean
            _store_and_broadcast(groups, g, do_broadcast=do_broadcast)
            return True
    return False


def add_member(group_id, source_id, url, name=""):
    g = get_group(group_id)
    if not g:
        return False
    members = g.get("members", [])
    if any(m.get("url") == url or _key(m) == (source_id, url)
           for m in members):
        return False
    members.append({"source": source_id, "url": url, "name": name})
    return set_members(group_id, members)


def remove_member(group_id, source_id, url):
    g = get_group(group_id)
    if not g:
        return False
    members = [m for m in g.get("members", [])
               if m.get("url") != url and _key(m) != (source_id, url)]
    if len(members) == len(g.get("members", [])):
        return False
    return set_members(group_id, members)


def apply_sync_groups_package(pkg):
    """Mirror Android StateSync's syncSubscriptionGroups handler."""
    pkg = pkg or {}
    last_change = 0
    changed = False
    for obj in pkg.get("groups") or []:
        obj = obj or {}
        incoming_lc = parse_epoch(obj.get("lastChange"))
        if incoming_lc > last_change:
            last_change = incoming_lc
        gid = obj.get("id") or ""
        if not gid:
            continue
        entry = models.group_from_serialized(obj, _source_for_url, _name_for_url)
        existing = get_group(gid)
        if existing is None:
            groups = list_groups()
            entry["lastChange"] = now_seconds()
            groups.append(entry)
            _save(groups)
            changed = True
        elif parse_epoch(existing.get("lastChange")) < incoming_lc:
            groups = list_groups()
            for g in groups:
                if g.get("id") == gid:
                    g["name"] = entry.get("name")
                    g["members"] = entry.get("members")
                    g["urls"] = [m.get("url") for m in entry.get("members") or []]
                    g["image"] = entry.get("image")
                    g["priority"] = entry.get("priority")
                    g["sync_raw"] = entry.get("sync_raw")
                    g["lastChange"] = now_seconds()
                    break
            _save(groups)
            changed = True

    for gid, value in (pkg.get("groupRemovals") or {}).items():
        g = get_group(gid)
        if g is None:
            continue
        removal_time = parse_epoch(value)
        creation = parse_epoch(g.get("creationTime"))
        if creation < removal_time:
            delete_group(gid, is_user_action=False, do_broadcast=False)
            changed = True
    return changed


def get_sync_subscription_groups_package():
    return {
        "groups": [models.serialize_group(g) for g in list_groups()],
        "groupRemovals": {k: parse_epoch(v)
                          for k, v in _load_removals().items()},
    }


def get_sync_subscription_groups_package_string():
    from ..sync.util import json_dumps
    return json_dumps(get_sync_subscription_groups_package())
