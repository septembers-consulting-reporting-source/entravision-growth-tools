"""Client registry: the Google Sheet, with portal connections layered on top.

The sheet is the control plane you edit by hand -- onboarding a client is adding
a row, pausing is flipping `active`. But a client who connects their own account
through the portal never touches the sheet, and their choice has to reach the
pipeline somehow. So load_clients() reads the sheet, then overlays whatever the
portal recorded in Firestore.

The split of authority is deliberate:

  * Firestore owns IDENTITY. Which property, which customer id, which auth mode,
    which secret. The client picked it in the portal, from a list of accounts
    their own login could see, so it is more trustworthy than a number typed
    into a spreadsheet cell.

  * The sheet owns ENABLEMENT. Whether a platform runs at all stays a decision
    you make. A client completing OAuth must never silently start a pull you
    had switched off -- for cost, for a developer token that is still test
    level, or because that platform is not part of their engagement.

Firestore being unreachable degrades to sheet-only rather than failing. A
control plane that stops the pipeline when its newer half is down is worse than
the older half alone.
"""

from __future__ import annotations

import requests

from . import auth, config

_TRUTHY = {"true", "yes", "y", "1"}


def _truthy(v) -> bool:
    return str(v or "").strip().lower() in _TRUTHY


def load_clients() -> list[dict]:
    """Active clients from whichever control plane is live.

    This stays the pipeline's single entry point through the cutover: main.py
    and everything below it keep calling registry.load_clients() and never
    learn which store answered. Post-cutover (SEPT_CONTROL_PLANE=firestore)
    the sheet is not read at all -- no overlay, no fallback. A fallback to the
    sheet on a Firestore error would mean an outage silently switches which
    numbers every client sees, which is worse than the outage.
    """
    if config.CONTROL_PLANE == "firestore":
        from . import store
        return store.load_clients()
    return _load_clients_sheet()


def _load_clients_sheet() -> list[dict]:
    url = (
        "https://sheets.googleapis.com/v4/spreadsheets/"
        f"{config.REGISTRY_SHEET_ID}/values/{requests.utils.quote(config.REGISTRY_RANGE, safe='')}"
    )
    resp = requests.get(url, headers={"Authorization": f"Bearer {auth.sa_access_token()}"}, timeout=30)
    resp.raise_for_status()
    grid = resp.json().get("values", [])
    if len(grid) < 2:
        raise RuntimeError("Registry sheet is empty or unreadable. Check SA sharing.")

    headers = [str(h or "").strip() for h in grid[0]]
    clients = []
    for row in grid[1:]:
        if not row or not str(row[0] or "").strip():
            continue
        c = {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers))}
        if _truthy(c.get("active")):
            clients.append(c)
    _apply_connections(clients)
    return clients


# Platform -> (the flat key holding the account id, the flat key holding the mode)
_IDENTITY_KEYS = {
    "ga4":  ("ga4_property_id",     "ga4_mode"),
    "gads": ("gads_customer_id",    "gads_mode"),
    "meta": ("meta_ad_account_id",  "meta_mode"),
}


def _apply_connections(clients: list[dict]) -> None:
    """Overlay portal-recorded connections onto the sheet rows, in place.

    Only a connection whose status is ok and that carries an account id is
    applied. A revoked or half finished connection leaves the sheet value
    standing, so the failure mode is stale-but-working rather than blank.

    Overrides are printed, because a number that silently differs from the one
    in the spreadsheet is exactly the kind of thing that costs an afternoon.
    """
    try:
        from . import store
        connected = {d.get("slug"): d for d in store.list_all() if d.get("slug")}
    except Exception as e:  # noqa: BLE001 - Firestore is an enhancement, not a dependency
        print(f"registry: Firestore overlay unavailable, using sheet only ({e})")
        return

    for c in clients:
        doc = connected.get(c.get("client_slug"))
        if not doc:
            continue
        # Round 497: the sample flag lives on the client document, so a sheet
        # row for a demo workspace learns it here and real pulls skip it.
        if is_sample(doc):
            c["sample"] = "true"
        for platform, (id_key, mode_key) in _IDENTITY_KEYS.items():
            conn = doc.get(platform) or {}
            if conn.get("status") != store.OK:
                continue
            account = str(conn.get({"ga4": "property_id", "gads": "customer_id",
                                    "meta": "ad_account_id"}[platform]) or "").strip()
            if not account:
                continue
            if c.get(id_key) != account:
                print(f"registry: {c['client_slug']} {id_key} "
                      f"{c.get(id_key) or '(blank)'} -> {account} (portal)")
            c[id_key] = account
            if conn.get("mode"):
                c[mode_key] = conn["mode"]
            # enabled is NOT touched. See the module docstring.


VALID_MODES = {
    "gads_mode": {"mcc", "user", "client"},
    "meta_mode": {"agency", "user", "client"},
    "ga4_mode": {"service_account", "user", "client", ""},
}


def validate(clients: list[dict]) -> list[str]:
    """Catch configuration mistakes a spreadsheet cannot catch itself.

    A sheet has no schema, so a typo, a shifted paste, or a mode nobody
    implemented all reach production looking like a permissions failure rather
    than a data entry failure. That misdirection cost real hours: the actual
    error surfaces three layers away from its cause.

    Returns a list of problems. Never raises: one bad row must not stop the
    others from running.
    """
    problems: list[str] = []
    for c in clients:
        slug = c.get("client_slug", "?")

        for col, allowed in VALID_MODES.items():
            v = str(c.get(col) or "").strip().lower()
            if v and v not in allowed:
                problems.append(
                    f"{slug}: {col}={v!r} is not one of {sorted(allowed - {''})}. "
                    "The pipeline refuses to guess an identity, so this platform "
                    "will not sync until the mode is corrected."
                )

        # 2026-09-10: an enabled ad platform with no mode used to inherit a
        # default identity (mcc for Google Ads, the agency system user for
        # Meta). auth refuses that now, so it is named here first, where it is
        # a data problem, instead of three layers later as a 403.
        if _truthy(c.get("gads_enabled")) and not str(c.get("gads_mode") or "").strip():
            problems.append(
                f"{slug}: gads_enabled with no gads_mode. No identity is guessed; "
                "Google Ads will not sync for this client until a mode is recorded "
                "(reconnecting in the portal records it).")
        if _truthy(c.get("meta_enabled")) and not str(c.get("meta_mode") or "").strip():
            problems.append(
                f"{slug}: meta_enabled with no meta_mode. No identity is guessed; "
                "Meta will not sync for this client until a mode is recorded "
                "(reconnecting in the portal records it).")

        # A platform switched on with nothing to query is always a mistake.
        if _truthy(c.get("ga4_enabled")) and not str(c.get("ga4_property_id") or "").strip():
            problems.append(f"{slug}: ga4_enabled is true but ga4_property_id is empty")
        if _truthy(c.get("gads_enabled")) and not str(c.get("gads_customer_id") or "").strip():
            problems.append(f"{slug}: gads_enabled is true but gads_customer_id is empty")
        if _truthy(c.get("meta_enabled")):
            acct = str(c.get("meta_ad_account_id") or "").strip()
            if not acct or acct.startswith("FILL"):
                problems.append(f"{slug}: meta_enabled is true but meta_ad_account_id is {acct or 'empty'!r}")

        # A per-client identity mode with no slug to build a secret name from.
        if str(c.get("ga4_mode") or "").strip().lower() == "client" and not slug:
            problems.append("a row has ga4_mode=client but no client_slug")

    return problems


def is_sample(c: dict) -> bool:
    """Round 497 (H9.3): a demo workspace (the client document says
    sample: true). Its numbers are generated and its
    accounts do not exist, so no real pull ever reads it."""
    v = (c or {}).get("sample")
    # Review TR497-1 and TR497-2: the same strict rule as the demo refresh and the
    # control plane flatten. Anything else is a real client, pulled as before.
    return v is True or v in ("true", "True")


def real_clients(clients: list[dict]) -> list[dict]:
    """Every client but the sample workspaces: what every real pull (each
    platform, the fan out, the hourly today so far, verify, expected) reads.
    Only /run?platform=demo touches a sample workspace."""
    return [c for c in clients or [] if not is_sample(c)]


def for_platform(clients: list[dict], platform: str) -> list[dict]:
    # Round 497: a sample workspace is never a real pull's client, whatever
    # its enable flags say, so its made up account is never tried and its
    # connection is never marked failed.
    clients = real_clients(clients)
    # Round 23: Shopify has no enable flag -- a stored shop domain IS the
    # connection, made from the portal's Connections tab.
    if platform == "shopify":
        return [c for c in clients
                if str(c.get("shopify_shop") or "").strip()]
    # Round 520: CallRail reads a client only when a person turned it on and
    # picked a company from the agency key's list.
    if platform == "callrail":
        return [c for c in clients if _truthy(c.get("callrail_enabled"))
                and str(c.get("callrail_company_id") or "").strip()]
    # Round 536: TikTok reads a client only when its advertiser was picked from
    # its own agency's sign in list (the tiktok block, flattened by store).
    if platform == "tiktok":
        return [c for c in clients if _truthy(c.get("tiktok_enabled"))
                and str(c.get("tiktok_advertiser_id") or "").strip()
                and str(c.get("tiktok_agency_org") or "").strip()]
    key = {"gads": "gads_enabled", "meta": "meta_enabled", "ga4": "ga4_enabled"}[platform]
    out = [c for c in clients if _truthy(c.get(key))]
    if platform == "ga4":
        out = [c for c in out if str(c.get("ga4_property_id") or "").strip()]
    return out
