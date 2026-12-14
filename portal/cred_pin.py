"""Round 1002 (connectors review C3): a reconnect never switches a working
connection by itself.

Until now the client link sign ins (Google for GA4, Google Ads and Tag Manager,
and Meta) added the new token to the client's fixed secret, which every
existing connection reads as "latest". A wrong login, or a chooser left
without a pick, silently moved those connections onto the new identity.

Now the callback keeps the token under its own pin name
(config.client_pin_name) and signs that exact version into the chooser. Only
the connections the person picks are written to read it; the rest keep
reading what they read before. The signed value binds the client, the
platform, the version and (for Meta) when the token ends, and is refused
after PICK_TTL like the account choices beside it.

Pure: no Flask, no network, no store.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time

from src import config as _config

PICK_TTL = 2 * 60 * 60
FIELD = {"google": "cred_google", "meta": "cred_meta"}
_END_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)?")


def base_name(kind: str, slug: str) -> str:
    if kind == "google":
        return _config.gads_client_secret_name(slug)
    if kind == "meta":
        return _config.meta_client_secret_name(slug)
    raise ValueError("unknown sign in kind")


def _sig(secret: str, slug: str, kind: str, raw: str) -> str:
    return hmac.new(secret.encode(), f"cred-{kind}|{slug}|{raw}".encode(), hashlib.sha256).hexdigest()[:32]


def sign(secret: str, slug: str, kind: str, ref: str, end: str = "", now: float | None = None) -> str:
    """The hidden chooser value for this sign in; empty without a signing
    key or for a ref that is not this client's pin at an exact version."""
    if not secret or not _config.is_client_secret(base_name(kind, slug), ref, pinned_only=True):
        return ""
    end = str(end or "")
    if end and not _END_RE.fullmatch(end):
        end = ""
    body = {"ref": ref, "end": end, "t": int(now if now is not None else time.time())}
    raw = base64.urlsafe_b64encode(json.dumps(body, separators=(",", ":"), sort_keys=True).encode()).decode()
    raw = raw.rstrip("=")
    return f"{raw}.{_sig(secret, slug, kind, raw)}"


def read(secret: str, slug: str, kind: str, value, now: float | None = None) -> dict | None:
    """{"ref", "end"} for a value this portal signed for this client and
    platform within PICK_TTL; None for anything else."""
    text = str(value or "").strip()
    if not secret or "." not in text or len(text) > 600:
        return None
    raw, sig = text.rsplit(".", 1)
    if not re.fullmatch(r"[0-9a-f]{32}", sig) or not hmac.compare_digest(
            sig.encode(), _sig(secret, slug, kind, raw).encode()):
        return None
    try:
        body = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        issued = int(body.get("t"))
    except Exception:  # noqa: BLE001 - not a value this portal wrote
        return None
    if not isinstance(body, dict):
        return None
    ref, end = str(body.get("ref") or ""), str(body.get("end") or "")
    clock = now if now is not None else time.time()
    if issued > clock + 60 or clock - issued > PICK_TTL:
        return None
    if not _config.is_client_secret(base_name(kind, slug), ref, pinned_only=True):
        return None
    if end and not _END_RE.fullmatch(end):
        return None
    return {"ref": ref, "end": end}


def hidden(esc, secret: str, slug: str, kind: str, ref: str, end: str = "", now: float | None = None) -> str:
    """The hidden input, or "" when nothing could be signed."""
    v = sign(secret, slug, kind, ref, end, now)
    return f"<input type='hidden' name='{FIELD[kind]}' value='{esc(v, quote=True)}'>" if v else ""


def client_pins(doc: dict, slug: str) -> list[str]:
    """Every pin name (no version) this client record reads through on GA4,
    Google Ads and Meta, its extra accounts included: what a client delete
    removes beside the fixed names."""
    out: set[str] = set()
    bases = (base_name("google", slug), base_name("meta", slug))

    def visit(node):
        if isinstance(node, dict):
            ref = node.get("secret_ref")
            if isinstance(ref, str):
                name = ref.split("/versions/")[0]
                if name not in bases and any(_config.is_client_secret(b, name) for b in bases):
                    out.add(name)
            for v in node.values():
                visit(v)
        elif isinstance(node, list):
            for v in node:
                visit(v)
    for plat in ("ga4", "gads", "meta"):
        visit((doc or {}).get(plat))
    return sorted(out)
