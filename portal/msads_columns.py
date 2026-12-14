"""Saved column sets for Microsoft Manage campaign (round 229, M2b).

A person's column choices live in the same document Google's Manage keeps
(Firestore manage_view_prefs, f"{slug}:{actor}"): columns {view: [keys]} and
sets {view: [{name, columns}]}. Microsoft's views are kept under their own
keys, "msads:<view>", so Google's pages never read them and nothing here
ever changes one of Google's keys: every key that does not start with
"msads:" is copied through exactly as it was read.

Every key saved or read back passes msads_manage.clean_columns, so a saved
set can never put a column into a read that the view does not offer.

Pure: no Flask, no store. The route (ads_routes.py) reads and writes.
"""
from __future__ import annotations

try:
    import msads_manage as MM
except ImportError:  # pragma: no cover - package layout
    from portal import msads_manage as MM

PREFIX = "msads:"
MAX_SETS = 20
NAME_MAX = 80
ACTIONS = ("default", "save", "delete", "reset")


def key(view: str) -> str:
    """The prefs key of one Microsoft view: "msads:campaigns"."""
    if view not in MM.VIEWS:
        raise ValueError(f"unknown view: {view!r}")
    return PREFIX + view


def _offered(view: str) -> set:
    return {c["key"] for c in MM.available_columns(view)}


def _held_cols(view: str, raw):
    """The offered keys of a stored list, cleaned; None when it holds none."""
    if not isinstance(raw, (list, tuple)):
        return None
    if not any(str(k or "").strip() in _offered(view) for k in raw):
        return None
    return MM.clean_columns(view, raw)


def _part(held, name: str) -> dict:
    v = (held or {}).get(name) if isinstance(held, dict) else None
    return dict(v) if isinstance(v, dict) else {}


def saved_default(held, view: str):
    """The person's saved default for this view, cleaned, or None."""
    return _held_cols(view, _part(held, "columns").get(key(view)))


def sets_for(held, view: str) -> list:
    """[{name, columns}] saved for this view, columns cleaned; an entry with
    no name or no column this view offers is left out."""
    out = []
    raw = _part(held, "sets").get(key(view))
    for s in raw if isinstance(raw, list) else []:
        if not isinstance(s, dict):
            continue
        name = str(s.get("name") or "").strip()
        cols = _held_cols(view, s.get("columns"))
        if name and cols:
            out.append({"name": name[:NAME_MAX], "columns": cols})
    return out


def apply(held, view: str, action: str, keys, name: str = "") -> tuple:
    """(columns, sets): the new dicts to write. Google's keys and any other
    view's keys are copied through unchanged. A request that cannot be done
    is a ValueError whose words can be shown to the person."""
    k = key(view)
    if action not in ACTIONS:
        raise ValueError("That is not something this page can save.")
    columns, sets = _part(held, "columns"), _part(held, "sets")
    if action == "default":
        columns[k] = MM.clean_columns(view, keys)
    elif action == "reset":
        columns.pop(k, None)
    elif action == "save":
        nm = str(name or "").strip()
        if not nm or len(nm) > NAME_MAX:
            raise ValueError(f"Name the set with 1 to {NAME_MAX} characters.")
        mine = [s for s in sets_for(held, view) if s["name"] != nm]
        if len(mine) >= MAX_SETS:
            raise ValueError(f"You can keep {MAX_SETS} sets for this view. Delete one before saving another.")
        mine.append({"name": nm, "columns": MM.clean_columns(view, keys)})
        mine.sort(key=lambda s: s["name"].lower())
        sets[k] = mine
    else:   # delete
        nm = str(name or "").strip()
        mine = sets_for(held, view)
        left = [s for s in mine if s["name"] != nm]
        if len(left) == len(mine):
            raise ValueError("That set is no longer saved.")
        if left:
            sets[k] = left
        else:
            sets.pop(k, None)
    return columns, sets


def _put_back(new: list, old: list, hidden) -> list:
    out = list(new)
    for h in hidden:
        if h not in old or h in out:
            continue
        at = 0
        for prev in reversed(old[:old.index(h)]):
            if prev in out:
                at = out.index(prev) + 1
                break
        out.insert(at, h)
    return out


def keep_hidden(held, columns: dict, sets: dict, view: str, action: str, name: str, hidden) -> tuple:
    """Round 429 (review T426-6): a Leads client is never shown the hidden
    columns (roas), so the order it saves, or a set it saves again under the
    same name, keeps each hidden column the stored one had, right after the
    column it followed (cleaned to this page's own order). Switching the
    client back to Revenue brings it back."""
    k = key(view)
    if action == "default" and columns.get(k):  # review T429-1: an empty save stays empty
        columns[k] = MM.clean_columns(view, _put_back(columns[k], saved_default(held, view) or [], hidden))
    elif action == "save":
        nm = str(name or "").strip()
        before = next((s["columns"] for s in sets_for(held, view) if s["name"] == nm), [])
        sets[k] = [dict(s, columns=MM.clean_columns(view, _put_back(s["columns"], before, hidden)))
                   if s["name"] == nm else s
                   for s in sets.get(k) or []]
    return columns, sets
