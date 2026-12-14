"""Round 549: read back a campaign create whose answer was lost.

A create that timed out or lost its connection after the send may or may
not exist in the account. The only honest check is the account itself:
look the campaign up by its exact name and let the caller judge the
evidence (one match, paused, of the recorded type). The Studio publish
and the standard builder share this lookup so both read the account the
same way. Nothing here ever sends a create.

Round 783 (survey round 6, patch 1): the account search, the write fence
and the write log come from a host object (cm_host.HostServices) instead of
`from src import ...`. A caller that passes no host gets the default host,
built from the same functions, so nothing it does changes.
"""
from __future__ import annotations

import hashlib
import re


# Round 783: what a host passed to this module must offer. It is checked by
# its members, not its class, so a fake host need not import cm_host; every
# cm_host.HostServices (StudioHost too) has them all.
HOST_NEEDS = ("write_log", "read_write_log", "write_refusal")


def _host(host=None):
    """The host object the caller passed, or the default one. A passed host
    that lacks a member in HOST_NEEDS is refused with TypeError before
    anything is read or sent."""
    if host is not None:
        missing = [name for name in HOST_NEEDS if not callable(getattr(host, name, None))]
        if missing:
            raise TypeError("the host object lacks " + ", ".join(missing)
                            + " (cm_host.HostServices has them all)")
        return host
    try:
        import cm_host as _cm_host
    except ImportError:  # pragma: no cover - package layout
        from portal import cm_host as _cm_host
    return _cm_host.default_host()


def campaign_name_query(name: str, exclude_removed: bool = False) -> str:
    """The exact name lookup, with the name quoted for GAQL. With
    exclude_removed, a removed campaign of the same name is not counted."""
    escaped = str(name).replace("\\", "\\\\").replace("'", "\\'")
    removed = " AND campaign.status != 'REMOVED'" if exclude_removed else ""
    return ("SELECT campaign.resource_name, campaign.status, "
            "campaign.advertising_channel_type FROM campaign "
            f"WHERE campaign.name = '{escaped}'{removed} LIMIT 3")


class IncompleteRead(ValueError):
    """Round 551 (Codex C549-2): the account answered, but not with whole
    campaign rows. That is not evidence of absence or of one match, so the
    caller treats it as a failed read and settles nothing."""


CAMPAIGN_RESOURCE = re.compile(r"customers/\d+/campaigns/\d+")


def find_campaign_by_name(search_fn, name: str, exclude_removed: bool = False) -> list:
    """What exists in the account under this campaign name? Returns
    [{resourceName, status, channelType}], possibly empty. search_fn takes
    one GAQL query and returns its result rows; whatever it raises reaches
    the caller, because a failed read is not evidence of absence.
    exclude_removed (default off, as the Studio reads) leaves removed
    campaigns out of the lookup. Round 551: a row that is not a whole
    campaign (no resource name, status or type) raises IncompleteRead
    instead of being dropped, because dropping it can turn a campaign that
    exists into "nothing found"."""
    rows = search_fn(campaign_name_query(name, exclude_removed))
    if rows is None:
        rows = []
    if not isinstance(rows, list):
        raise IncompleteRead("the search answer is not a list of rows")
    out = []
    for row in rows:
        c = row.get("campaign") if isinstance(row, dict) else None
        if not isinstance(c, dict):
            raise IncompleteRead("a search row has no campaign")
        rn, status, kind = c.get("resourceName"), c.get("status"), c.get("advertisingChannelType")
        if not (isinstance(rn, str) and CAMPAIGN_RESOURCE.fullmatch(rn)) \
                or not (isinstance(status, str) and status) \
                or not (isinstance(kind, str) and kind):
            raise IncompleteRead("a search row is missing the campaign's "
                                 "resource name, status or type")
        out.append({"resourceName": rn, "status": status, "channelType": kind})
    return out


def gads_search(client: dict, customer_id: str, query: str, timeout=(4, 12), *, host=None) -> list:
    """One Google Ads search against this account. Raises on any failure.
    Round 783: the call itself is the host's search."""
    body = _host(host).search(client, customer_id, query, timeout=timeout)
    # Round 551 (Codex C549-2): only a whole answer counts. Google leaves
    # "results" out when nothing matches; anything else that is not a list
    # of rows is a failed read.
    if not isinstance(body, dict):
        raise IncompleteRead("the search body is not an object")
    results = body.get("results", [])
    if not isinstance(results, list):
        raise IncompleteRead("the search results are not a list")
    return results


# Round 550: the settlement itself, shared by the standard builder (round
# 549) and the Performance Max publish. Each host keeps its own approval
# collection, client reader and launch hook; the evidence rules are one.
ABSENT_AFTER_SECONDS = 10 * 60
STALE_SENDING_SECONDS = 10 * 60


def is_lost(held) -> bool:
    """An approval whose send lost its answer: UNKNOWN, or a SENDING claim
    older than STALE_SENDING_SECONDS (the request that held it is gone)."""
    import time
    status = (held or {}).get("status")
    if status == "UNKNOWN":
        return True
    return status == "SENDING" and \
        time.time() - float(held.get("claimed_at") or 0) > STALE_SENDING_SECONDS


def unknown_view(held, default_type: str = "", default_action: str = "") -> dict:
    """What the read back judges, filled from plan_json and the held
    fingerprint when the claim did not record it (a stale SENDING)."""
    import json
    import time
    view = dict(held or {})
    fp = view.get("fingerprint") or {}
    if not view.get("campaign_name"):
        try:
            view["campaign_name"] = str((json.loads(view.get("plan_json") or "{}") or {}).get("name") or "")
        except ValueError:
            view["campaign_name"] = ""
    view.setdefault("campaign_type", str(default_type or fp.get("type") or view.get("type") or ""))
    view.setdefault("customer_id", str(fp.get("customerId") or ""))
    view.setdefault("action", default_action or f"create_{str(fp.get('type') or 'STANDARD').lower()}")
    # Round 550: an approval left UNKNOWN before round 549 has no unknown_at.
    # Its claim or creation time is the floor for the wait, never 0; with
    # neither, the wait starts now, so an empty read keeps checking.
    view["unknown_at"] = float(view.get("unknown_at") or view.get("claimed_at")
                               or view.get("created_at") or time.time())
    return view


# Round 550: the builder approval collections whose records name what each
# publish created (pmax_host, standard_host, studio_host).
APPROVAL_COLLECTIONS = ("pmax_v2_approvals", "standard_campaign_approvals",
                        "studio_approvals")


def recorded_elsewhere(db, slug: str, resource_name: str, approval_id: str) -> bool:
    """Round 550: does another approval of this client already record this
    campaign as what it created? Raises when a collection cannot be read,
    because an unread record is not proof the campaign is unclaimed."""
    for name in APPROVAL_COLLECTIONS:
        col = db.collection(name)
        try:
            snaps = col.where("slug", "==", slug).stream()
        except Exception:  # noqa: BLE001 - a store without where: read and filter
            snaps = col.stream()
        for snap in snaps:
            if snap.id == approval_id:
                continue
            d = snap.to_dict() or {}
            if d.get("slug") == slug and resource_name in (d.get("resource_names") or []):
                return True
    return False


# Round 551 (Codex C550-1): which approval a campaign found by a read back
# belongs to. One document per account and campaign, written with create(),
# so of two read backs that both saw the campaign unclaimed exactly one wins.
OWNERS = "create_campaign_owners"
BUILDER_COLLECTIONS = ("pmax_v2_approvals", "standard_campaign_approvals")


def owner_id(account: str, resource_name: str) -> str:
    return hashlib.sha256(f"{account}|{resource_name}".encode()).hexdigest()[:40]


def claim_campaign(db, *, account: str, resource_name: str, slug: str,
                   approval_id: str) -> bool:
    """Round 551: claim this campaign for this approval, atomically. True
    when the claim is this approval's (new, or already its own from an
    earlier try whose settlement did not land); False when another approval
    holds it. Raises when the store cannot say, because an unread claim is
    not proof the campaign is free."""
    import time
    ref = db.collection(OWNERS).document(owner_id(account, resource_name))
    try:
        ref.create({"customer_id": account, "resource_name": resource_name,
                    "slug": slug, "approval_id": approval_id,
                    "claimed_at": time.time(), "basis": "read back"})
        return True
    except Exception:  # noqa: BLE001 - exists, or the store failed: read it
        snap = ref.get()
        if not getattr(snap, "exists", False):
            raise
        d = snap.to_dict() or {}
        return d.get("approval_id") == approval_id and d.get("slug") == slug


def in_flight_elsewhere(db, slug: str, name: str, approval_id: str) -> bool:
    """Round 551: is another builder approval of this client publishing a
    campaign of this name right now (a fresh SENDING claim)? Its create may
    be the campaign the read back found, and it records it only when its
    answer arrives. Raises when a collection cannot be read."""
    for col_name in BUILDER_COLLECTIONS:
        col = db.collection(col_name)
        try:
            snaps = col.where("slug", "==", slug).stream()
        except Exception:  # noqa: BLE001 - a store without where: read and filter
            snaps = col.stream()
        for snap in snaps:
            if snap.id == approval_id:
                continue
            d = snap.to_dict() or {}
            if d.get("slug") != slug or d.get("status") != "SENDING" or is_lost(d):
                continue
            if name and unknown_view(d).get("campaign_name") == name:
                return True
    return False


def settle_lost_create(*, db, ref, snap, held, slug, client, search, denied,
                       open_launch, default_type="", default_action="",
                       applied_note="", applied_extra=None, approval_id="", host=None) -> dict:
    """The evidence rules of the Studio read back. The same account, exactly
    one campaign by the recorded name, paused, of the recorded type:
    created. Nothing after ten minutes: not created. Anything else stays
    blocked for a person to resolve. A settlement holds only on the snapshot
    read (snap), so two read backs cannot both settle. search(account,
    query) reads the account; denied(status, message) builds the refusal;
    open_launch(record) opens the launch follow up and never raises.
    applied_extra joins the APPLIED record and applied_note its reply
    (Round 550: a Performance Max step the read back did not take).
    Never sends a create. Round 783: host (default: the default host)
    gives the write fence and the write log."""
    import time

    host = _host(host)
    try:
        import lost_answers as _lost_answers
    except ImportError:  # pragma: no cover - package layout
        from portal import lost_answers as _lost_answers
    held = unknown_view(held, default_type, default_action)
    account = str(client.get("gads_customer_id") or "").replace("-", "")
    recorded = str(held.get("customer_id") or "")
    if account != recorded:
        raise denied(409, f"The earlier attempt ran on account {recorded}, "
                          f"but this client now points at account "
                          f"{account or 'none'}. Reconnect that account, "
                          f"or resolve the attempt in it, first.")
    why = host.write_refusal(client, "gads")
    if why:
        raise denied(409, "This client may not read its Google Ads account "
                          "live from here, so the earlier attempt cannot "
                          "be checked and nothing changed. " + str(why))
    try:
        found = find_campaign_by_name(
            lambda query: search(recorded, query),
            held.get("campaign_name") or "", exclude_removed=True)
    except Exception as exc:  # noqa: BLE001 - a failed read proves nothing
        raise denied(503, "The account could not be read to check the "
                          "earlier attempt, so nothing changed. Try "
                          "again shortly. " + type(exc).__name__) from exc
    row = {"run_id": str(held.get("run_id") or ""), "client_slug": slug,
           "customer_id": recorded,
           "action": str(held.get("action") or "create_standard"),
           "budget_micros": int(held.get("budget_micros") or 0),
           "payload": {"operationCount": int(held.get("operation_count") or 0),
                       "basis": "read back"},
           "actor": "read back"}

    def settle(fields):
        try:
            ref.update(fields, option=db.write_option(last_update_time=snap.update_time))
        except Exception as exc:  # noqa: BLE001 - another read back settled it
            raise denied(409, "Another check of this attempt settled it at "
                              "the same moment. Reload to see its "
                              "outcome.") from exc

    def close(status, message, names=()):
        # Round 550: an attempt recorded before run ids has no row to close;
        # the approval settles alone and its record says so.
        if not row["run_id"]:
            return
        host.write_log(status=status, message=message, resource_names=list(names),
                       row_id=_lost_answers.row_id(slug, row["run_id"], status), **row)

    unclosed = {} if row["run_id"] else {
        "closing_row": "none: the earlier attempt recorded no run id"}

    if not found:
        waited = time.time() - float(held.get("unknown_at") or 0)
        if waited < ABSENT_AFTER_SECONDS:
            raise denied(409, "Still checking: the account does not show "
                              "the campaign yet, and Google can take a few "
                              "minutes to list a new one. Try again in a "
                              "few minutes; nothing will be sent again.")
        message = ("Reconciled: the earlier attempt did not create the "
                   "campaign, so nothing was created. Approve it again "
                   "to publish.")
        settle({**held, "status": "ABSENT", "reconciled": True,
                "settled_at": time.time(), "error": message, **unclosed})
        close("ABSENT", message)
        return {"status": "ABSENT", "resourceNames": [], "message": message}
    match = (len(found) == 1 and found[0]["status"] == "PAUSED"
             and found[0]["channelType"] == held.get("campaign_type"))
    if not match:
        raise denied(409, "A campaign with this name exists in the account "
                          "but does not match the earlier attempt (more "
                          "than one, or its status or type differ). "
                          "Resolve it in the account; this approval stays "
                          "blocked until then.")
    names = [found[0]["resourceName"]]
    # Round 551 (Codex C550-1, review B551-1): the order matters. The
    # campaign already existed when it was read, so an approval of the same
    # name whose create made it was SENDING by then: either it still is
    # (checked first), or it has since recorded the campaign (checked
    # second, and again after the claim). The claim itself decides between
    # two read backs.
    try:
        busy = in_flight_elsewhere(db, slug, held.get("campaign_name") or "", approval_id)
    except Exception as exc:  # noqa: BLE001 - an unread record proves nothing
        raise denied(503, "The other approvals of this client could not be "
                          "read, so the campaign found could not be matched "
                          "to this attempt and nothing changed. Try again "
                          "shortly.") from exc
    if busy:
        raise denied(409, "Another approval for a campaign of this name is "
                          "publishing right now, so the campaign found may be "
                          "its own. Try again in a few minutes; nothing will "
                          "be sent again.")

    def taken_elsewhere():
        try:
            return recorded_elsewhere(db, slug, names[0], approval_id)
        except Exception as exc:  # noqa: BLE001 - an unread record proves nothing
            raise denied(503, "The other approvals of this client could not be "
                              "read, so the campaign found could not be matched "
                              "to this attempt and nothing changed. Try again "
                              "shortly.") from exc
    recorded_said = ("A campaign with this name exists in the account, but "
                     "another approval already records it as the campaign it "
                     "created. Resolve it in the account; this approval stays "
                     "blocked until then.")
    if taken_elsewhere():
        raise denied(409, recorded_said)
    try:
        mine = claim_campaign(db, account=recorded, resource_name=names[0],
                              slug=slug, approval_id=approval_id)
    except Exception as exc:  # noqa: BLE001 - an unread claim proves nothing
        raise denied(503, "The campaign found could not be claimed for this "
                          "attempt, so nothing changed. Try again "
                          "shortly.") from exc
    if not mine:
        raise denied(409, "A campaign with this name exists in the account, "
                          "but another attempt has already claimed it as the "
                          "campaign it created. Resolve it in the account; "
                          "this approval stays blocked until then.")
    if taken_elsewhere():
        raise denied(409, recorded_said)
    message = "Reconciled: the earlier attempt did create the campaign"
    record = {**held, "status": "APPLIED", "applied_at": time.time(),
              "resource_names": names, "reconciled": True, **unclosed,
              **(applied_extra or {})}
    settle(record)
    close("APPLIED", message, names)
    open_launch(record)
    return {"status": "APPLIED", "resourceNames": names,
            "message": message + ". It is paused in the account; nothing "
                                 "was created twice." + applied_note}


# Round 552: the Performance Max audience creates (a list wrapped as a
# signal, a custom audience and its wrap). Google keeps audience and custom
# audience names unique in an account, so a name read is the evidence: what
# lives under it, and whether it is this create (the same list or custom
# audience in its one segment, or the same members). Nothing here sends.
AUDIENCE_TABLES = {
    "audience": ("audience", "audience", "audiences", "audience.dimensions"),
    "custom": ("custom_audience", "customAudience", "customAudiences", "custom_audience.members"),
}


def audience_query(kind: str, name: str, include_removed: bool = False) -> str:
    """The exact name lookup for an audience ("audience") or a custom
    audience ("custom"), removed ones left out unless include_removed."""
    table, _key, _path, extra = AUDIENCE_TABLES[kind]
    escaped = str(name).replace("\\", "\\\\").replace("'", "\\'")
    removed = "" if include_removed else f" AND {table}.status != 'REMOVED'"
    limit = 20 if include_removed else 3
    return (f"SELECT {table}.resource_name, {table}.status, {extra} FROM {table} "
            f"WHERE {table}.name = '{escaped}'{removed} LIMIT {limit}")


def _segments(dimensions) -> frozenset:
    """The (segment kind, resource) pairs an audience's dimensions name."""
    if dimensions is None:
        return frozenset()
    if not isinstance(dimensions, list):
        raise IncompleteRead("an audience's dimensions are not a list")
    out = set()
    for dim in dimensions:
        if not isinstance(dim, dict):
            raise IncompleteRead("an audience dimension is not an object")
        segs = (dim.get("audienceSegments") or {}).get("segments") if "audienceSegments" in dim else []
        if not isinstance(segs, list):
            raise IncompleteRead("an audience's segments are not a list")
        for seg in segs:
            if not isinstance(seg, dict):
                raise IncompleteRead("an audience segment is not an object")
            for kind, inner in seg.items():
                if isinstance(inner, dict):
                    for value in inner.values():
                        if isinstance(value, str):
                            out.add((kind, value))
        if set(dim) - {"audienceSegments"}:
            out.add(("other", json_key(dim)))
    return frozenset(out)


def json_key(value) -> str:
    import json
    return json.dumps(value, sort_keys=True, default=str)


def members_key(members) -> frozenset:
    """A custom audience's members as (type, value) pairs, case folded, the
    way the builder sends them (memberType and keyword or url)."""
    if members is None:
        return frozenset()
    if not isinstance(members, list):
        raise IncompleteRead("a custom audience's members are not a list")
    out = set()
    for m in members:
        if not isinstance(m, dict):
            raise IncompleteRead("a custom audience member is not an object")
        kind = str(m.get("memberType") or "")
        value = m.get("keyword") if kind == "KEYWORD" else m.get("url") if kind == "URL" else \
            json_key({k: v for k, v in m.items() if k != "memberType"})
        out.add((kind, str(value or "").strip().lower()))
    return frozenset(out)


def find_audiences(search_fn, kind: str, name: str, include_removed: bool = False) -> list:
    """What lives in the account under this audience name? Returns
    [{resourceName, status, content}], where content is the segment pairs
    of an audience or the member pairs of a custom audience. A row that is
    not whole raises IncompleteRead, as find_campaign_by_name does."""
    _table, key, path, _extra = AUDIENCE_TABLES[kind]
    rows = search_fn(audience_query(kind, name, include_removed))
    if rows is None:
        rows = []
    if not isinstance(rows, list):
        raise IncompleteRead("the search answer is not a list of rows")
    shape = re.compile(rf"customers/\d+/{path}/\d+")
    out = []
    for row in rows:
        c = row.get(key) if isinstance(row, dict) else None
        if not isinstance(c, dict):
            raise IncompleteRead("a search row has no audience")
        rn, status = c.get("resourceName"), c.get("status")
        if not (isinstance(rn, str) and shape.fullmatch(rn)) or not (isinstance(status, str) and status):
            raise IncompleteRead("a search row is missing the audience's resource name or status")
        content = _segments(c.get("dimensions")) if kind == "audience" else members_key(c.get("members"))
        out.append({"resourceName": rn, "status": status, "content": content})
    return out
