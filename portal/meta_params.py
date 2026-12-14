"""Meta click parameters (fbc) built with Meta's parameter builder.

Round 348 (Meta 4b, R2). Until this round the conversion import and the
Meta export file built fbc by hand as fb.1.<click ms>.<fbclid>. Meta now ships
a parameter builder (capi_param_builder, vendored unchanged at 1.3.2 beside
this file with its license; see capi_param_builder/VENDORED.md) and asks
servers to send what it produces: the same four parts plus a short appendix
that says which builder made the value and that the click id is new.

Why a wrapper and not the builder alone:
  * The builder stamps the creation time with the moment it runs. For a
    click we stored earlier, Meta's rule is the time the click id was first
    seen, so the stored click time replaces the builder's time. Without this
    an import run a day later would claim the click happened a day later.
  * The builder derives the subdomain index from a web request's host. An
    import has no request; we keep index 1, the value every send so far used.
  * A click id Meta cannot read (empty, a dot inside it, whitespace, or
    absurdly long) gives no fbc rather than a malformed one.
  * If the builder ever fails, the value falls back to the four part form we
    sent before this round, so a click is never lost because of the builder.

event_id stays the import key. fbp is never built here: the builder would
invent a new browser id, which is worse than sending none. Since round 662
the browser's own _fbp (kept by the tag since round 525) is sent as it was
stored, by conversion_imports._meta_cookies. (The builder draws that throwaway fbp from
Python's shared random generator; nothing reads it.)
"""
from __future__ import annotations

import datetime as dt
import re

try:
    from capi_param_builder import ParamBuilder
except ImportError:  # repo layout
    from portal.capi_param_builder import ParamBuilder

SUB_DOMAIN_INDEX = 1
# The characters fbclid values are made of (letters, digits, underscore and
# hyphen). Anything else is not a click id we should vouch for; a dot would
# also break the five part shape Meta reads.
_CLICK_ID = re.compile(r"^[A-Za-z0-9_-]{1,500}$")
# A host with two labels gives the builder subdomain index 1. It is never
# sent anywhere; it only fixes the index the builder would compute.
_INDEX_HOST = "example.com"


def readable_click_id(click_id) -> bool:
    """True when click_id (after trimming) is a click id Meta can read."""
    return isinstance(click_id, str) and bool(_CLICK_ID.match(click_id.strip()))


def _ms(clicked_at) -> int | None:
    if isinstance(clicked_at, dt.datetime):
        if clicked_at.tzinfo is None:
            clicked_at = clicked_at.replace(tzinfo=dt.timezone.utc)
        return int(clicked_at.timestamp() * 1000)
    # Milliseconds only: anything under 1e12 (before Sep 2001) is seconds or a
    # mistake, and would claim a click in 1970.
    if isinstance(clicked_at, (int, float)) and not isinstance(clicked_at, bool) and clicked_at >= 1e12:
        return int(clicked_at)
    return None


def legacy_fbc(click_id: str, ms: int) -> str:
    return f"fb.{SUB_DOMAIN_INDEX}.{ms}.{click_id}"


def fbc_from_click(click_id, clicked_at) -> str | None:
    """fbc for a stored Meta click, or None when the click id is unusable.

    clicked_at is a datetime (naive means UTC) or epoch milliseconds.
    """
    if not isinstance(click_id, str):
        return None
    cid = click_id.strip()
    ms = _ms(clicked_at)
    if not _CLICK_ID.match(cid) or ms is None:
        return None
    try:
        pb = ParamBuilder()
        pb.process_request(_INDEX_HOST, {"fbclid": [cid]}, {}, None)
        built = pb.get_fbc() or ""
        parts = built.split(".")
        if (len(parts) != 5 or parts[0] != "fb" or parts[1] != str(SUB_DOMAIN_INDEX)
                or parts[3] != cid or len(parts[4]) != 8):
            return legacy_fbc(cid, ms)
        return ".".join(("fb", parts[1], str(ms), cid, parts[4]))
    except Exception:  # the builder must never cost us the click
        return legacy_fbc(cid, ms)
