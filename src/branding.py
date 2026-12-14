"""Whose name goes on what the platform makes (round 120, white label).

Jefe, Sep 25 2026: "if it's white label my branding cannot appear, that makes
zero sense." An agency that turns white label on gets its own name on every
page its clients can open and on everything the platform creates in their ad
accounts: asset names, audience descriptions, the YouTube upload, the CRM
source name on a conversion sent to Meta.

The rule this module keeps: a white labelled agency never gets the platform's
name, not even as a fallback. When its name cannot be read, what is written
carries no maker at all (a neutral name) rather than a guess that could be
ours. An agency without white label keeps the platform's name, which is how the
product is found.

Shared by the portal and the writers in src/write, so it has no Flask and one
store read (for_client), which a caller can replace.
"""
from __future__ import annotations

import re

DEFAULT = "Entravision"
PRODUCT = "Entravision growth tools"
NAME_MAX = 40
_FALLBACK = "Reporting"

_BAD = re.compile(r"[<>\x00-\x1f\x7f  ]")
_SPACE = re.compile(r"\s+")


def clean_name(value) -> str:
    """An agency's display name, safe to put anywhere: no angle brackets or
    control characters, one space between words, at most 40 characters."""
    text = _SPACE.sub(" ", _BAD.sub(" ", str(value or ""))).strip()
    return text[:NAME_MAX].strip()


def white_label(org: dict | None) -> bool:
    return bool(((org or {}).get("brand") or {}).get("white_label"))


def display_name(org: dict | None) -> str:
    """The agency's own name when white label is on, else ""."""
    if not white_label(org):
        return ""
    brand = (org or {}).get("brand") or {}
    return clean_name(brand.get("name")) or clean_name((org or {}).get("name")) or _FALLBACK


def maker(org: dict | None) -> str:
    """The name that makes things: the agency's under white label, else ours."""
    return display_name(org) if white_label(org) else DEFAULT


def product(org: dict | None) -> str:
    """What the product is called: the agency's name under white label."""
    return display_name(org) if white_label(org) else PRODUCT


def _read_org(oid: str) -> dict:
    from . import store
    snap = store.db().collection("orgs").document(oid).get()
    return (snap.to_dict() or {}) if snap.exists else {}


def for_client(client: dict | None, reader=None) -> str:
    """The maker for a write on this client. "" (a neutral name) when the
    client's agency cannot be read, never the platform's name by default."""
    oid = str((client or {}).get("org_id") or "").strip()
    if not oid:
        return DEFAULT
    try:
        org = (reader or _read_org)(oid)
    except Exception:  # noqa: BLE001 - unknown is neutral, not a guess
        return ""
    return maker(org)


def named(who: str, rest: str) -> str:
    """"who rest", or just rest when who is neutral."""
    return " ".join(part for part in (str(who or "").strip(), str(rest or "").strip()) if part)
