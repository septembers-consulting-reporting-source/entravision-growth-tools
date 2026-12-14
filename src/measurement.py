"""The measurement map: what an event IS, read from how it was built.

Every mapping decision the product makes about conversions was inferred
from event names and channel overlap. Both are guesses. The ground truth
of what an event means is in its configuration: a GTM tag firing on a
specific trigger, a GA4 key event, a pixel event on the ad platform.
This module reads a container's live published version (never a draft,
never a write) and turns it into rows a person can argue with:

  canonical_act       what the human act is called here ("unassigned" until
                      a person or the funnel config names it)
  source              ga4 | meta | gads
  event_name          the name as that source reports it
  provenance          gtm_trigger:<ids> | gtm_custom_html | ga4_key_event
  confidence          fact (read from configuration) | inferred (a name,
                      a variable, a parse) | manual (a human said so)
  same_act_group      tags sharing a firing expression share this id

A shared firing expression is a configuration association. It does not prove
identical event populations, successful delivery, or deduplication. Static
names and identical firing/blocking sets identify candidates; runtime HTML
conditions, consent and platform attribution can still change their counts.

Honesty rails, binding: configuration is not delivery (GTM says what
should fire, the data says what did; a disagreement is a finding, never
a number to prefer); live version only; read only, forever; confidence
displayed, never hidden; GTM optional (a client without it keeps
inferred confidence and nothing degrades); a human override is recorded
as manual, with who and when.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re

CONFIDENCE = ("fact", "inferred", "manual")
UNASSIGNED = "unassigned"

# GTM tag types this module reads. Everything else (consent, sequencing,
# utility, the GA4 config tag itself) has no event name and never joins
# a group: no event name, no membership, no taxonomy to maintain.
GA4_EVENT_TAG = "gaawe"
GA4_CONFIG_TAG = "googtag"
CUSTOM_HTML_TAG = "html"
# Round 115 (the identity cheat code): Google Ads Conversion Tracking, the
# tag type GTM gives the Google Ads conversion template. Its conversion id
# and label ARE the conversion action's send_to, so a Google Ads tag on the
# GA4 goal's trigger names the Google action that is the goal, by fact.
GADS_CONVERSION_TAG = "awct"

# Meta's official pixel template ships as a community template tag whose
# type starts with cvt_; its event lives in a parameter whose key varies
# by template version. These are the keys seen in the wild.
PIXEL_EVENT_KEYS = ("eventName", "event", "standardEventName", "eventType", "pixelEvent")
# Round 116 (Codex round 115, remaining finding 2). Every community template
# is a cvt_ tag, TikTok's and Pinterest's included, so the tag type alone
# never says Meta. The container's own customTemplate list does: its gallery
# reference names who published the template. Meta's own publishers make a
# Meta row a fact; a template that only mentions Facebook or Meta in its name
# is a Meta candidate (inferred); any other known template is not Meta.
META_TEMPLATE_OWNERS = {"facebookarchive", "facebook", "facebookincubator"}
_META_WORDS = re.compile(r"facebook|meta[ _-]?pixel|fb[ _-]?pixel", re.I)

# fbq patterns a custom HTML tag can carry. Literal string arguments only;
# a variable, a wrapper or an async callback is a refusal, not a guess.
_FBQ = re.compile(
    r"""(?:_fbq\.push\(\s*\[\s*|\bfbq\s*\(\s*)['"](track|trackCustom|trackSingle|trackSingleCustom)['"]\s*,\s*"""
    r"""(?:['"][^'"]+['"]\s*,\s*)?(['"]([^'"]+)['"]|([^'")\]\s,]+))""")
_GTM_VAR = re.compile(r"\{\{.*?\}\}")
# gtag('event', 'conversion', {'send_to': 'AW-123/label'}) in custom HTML,
# and the same call inside a Google Ads event snippet. Literal only.
_SEND_TO = re.compile(r"""gtag\s*\(\s*['"]event['"]\s*,\s*['"]conversion['"]\s*,\s*\{[^}]*?['"]?send_to['"]?\s*:\s*"""
                      r"""(?:['"]([^'"]+)['"]|([^,}\s]+))""")
_SEND_TO_LITERAL = re.compile(r"^AW-\d+/[A-Za-z0-9_\-]+$")


# Round 117 addendum (Jefe, Sep 25: "the html pixel was cause the qualified
# leads not to fire on meta and google ads"). Sep 10 to 16 our own tag,
# sept.js in a GTM Custom HTML tag on All Pages, was on Example Nonprofit's create
# account page when Qualified_Signup stopped firing on Meta and Google Ads.
# The map used to skip it (a Custom HTML tag with no fbq or gtag has no
# event), so the product could not see the one tag it is responsible for.
_SEPT_TAG = re.compile(r"sept\.js|SEPT_CLIENT_KEY|SEPT_ENDPOINT")


def is_september_tag(tag: dict) -> bool:
    """Our collector tag, as a Tag Manager Custom HTML tag."""
    return (str(tag.get("type") or "").lower() == CUSTOM_HTML_TAG
            and bool(_SEPT_TAG.search(_param(tag, "html") or "")))


_SEPT_EVERY_PAGE = ("September is configured on All Pages in a container with ad events. This is a review "
                    "candidate, not evidence of interference: runtime consent, exceptions and quiet-page "
                    "config are not established by this finding. Test the named conversion destinations "
                    "in a controlled flow before changing coverage")
_FORM_SUBMIT = ("the trigger observes a form submission, which may precede server acceptance. Inspect "
                "the validation and success flow; prefer an application-confirmed success event, or a "
                "confirmation page reached only after success, with a stable business-action ID to "
                "prevent reload duplicates. A submit trigger alone does not prove a failed conversion")


def same_act_group_hash(client_slug: str, firing_ids, blocking_ids=()) -> str:
    """Deterministic: sha256(client + sorted firing ids + sorted blocking
    ids), every id a string before sorting, 16 hex chars like every
    other fingerprint here. Stable across syncs; a changed id means the
    tagging changed, which is a finding in itself."""
    f = ",".join(sorted(str(x) for x in (firing_ids or [])))
    b = ",".join(sorted(str(x) for x in (blocking_ids or [])))
    return hashlib.sha256(f"{client_slug}|{f}|{b}".encode("utf-8")).hexdigest()[:16]


def _param(tag: dict, *keys) -> str | None:
    for p in tag.get("parameter") or []:
        if p.get("key") in keys:
            v = p.get("value")
            return None if v is None else str(v)
    return None


def send_to(conversion_id, label) -> str:
    """The one spelling of a Google Ads conversion: AW-<id>/<label>. GTM
    stores the id without the AW- prefix (some containers keep it); the
    label is case sensitive and kept as written."""
    cid = str(conversion_id or "").strip()
    if cid.upper().startswith("AW-"):
        cid = cid[3:]
    lab = str(label or "").strip()
    return f"AW-{cid}/{lab}" if cid and lab else ""


def send_to_in(text: str) -> list[str]:
    """Every literal send_to in a gtag conversion call (a custom HTML tag, or
    a Google Ads event snippet), in order, without repeats."""
    out = []
    for m in _SEND_TO.finditer(str(text or "")):
        v = (m.group(1) or "").strip()
        if v and _SEND_TO_LITERAL.match(v) and v not in out:
            out.append(v)
    return out


def _pixel_event(tag: dict) -> str:
    """The Meta template's event. Some template versions keep a selector
    (standard or custom) in eventName and the real name in its own field;
    the selector word is never read as the event."""
    name = (_param(tag, *PIXEL_EVENT_KEYS) or "").strip()
    if name.lower() in ("standard", "custom"):
        key = "customEventName" if name.lower() == "custom" else "standardEventName"
        name = (_param(tag, key) or "").strip()
    return name


def template_kind(tag_type: str, templates: dict | None) -> str:
    """'meta' (Meta's own published template), 'candidate' (a template that
    only calls itself Facebook or Meta), 'other' (a known template for
    anything else) or 'unknown' (the container body carried no template
    list, or not this one)."""
    if templates is None:
        return "unknown"
    tpl = templates.get(tag_type)
    if tpl is None:
        tid = str(tag_type).rsplit("_", 1)[-1]
        cid = str(tag_type).split("_")[1] if len(str(tag_type).split("_")) == 3 else ""
        tpl = next((v for v in templates.values() if str(v.get("templateId") or "") == tid
                    and str(v.get("containerId") or "") in ("", cid)), None)
    if tpl is None:
        return "unknown"
    ref = tpl.get("galleryReference") or {}
    owner = str(ref.get("owner") or "").lower()
    words = " ".join(str(x or "") for x in (tpl.get("name"), ref.get("repository"), ref.get("owner")))
    if owner in META_TEMPLATE_OWNERS and re.search(r"pixel", str(ref.get("repository") or ""), re.I):
        return "meta"
    return "candidate" if _META_WORDS.search(words) else "other"


def evaluate_tag_members(tag: dict, templates: dict | None = None) -> list[dict]:
    """Every measurement a tag makes, one RECORD per source:
        []                                             not a measurement tag
        [{source, events: [{event_name, dynamic}], via}]  groupable
    A dynamic name (a {{variable}} anywhere in it) is kept and marked,
    never dropped. The name is stripped BEFORE the emptiness test, so a
    whitespace only parameter is a non measurement tag rather than a
    nameless row. A custom HTML tag can carry a pixel call and a gtag
    conversion at once; each is its own record."""
    t = str(tag.get("type") or "")
    if t == GA4_EVENT_TAG:
        name = (_param(tag, "eventName") or "").strip()
        if not name:
            return []
        return [{"source": "ga4", "via": "template",
                 "events": [{"event_name": name, "dynamic": bool(_GTM_VAR.search(name))}]}]
    if t == GADS_CONVERSION_TAG:
        cid, lab = (_param(tag, "conversionId") or "").strip(), (_param(tag, "conversionLabel") or "").strip()
        name = send_to(cid, lab)
        if not name:
            return []
        return [{"source": "gads", "via": "template",
                 "events": [{"event_name": name, "dynamic": bool(_GTM_VAR.search(name))}]}]
    if t.startswith("cvt_"):
        kind = template_kind(t, templates)
        if kind == "other":
            return []
        name = _pixel_event(tag)
        if not name:
            return []
        return [{"source": "meta", "via": "template", "verified": kind == "meta",
                 "events": [{"event_name": name, "dynamic": bool(_GTM_VAR.search(name))}]}]
    if t == CUSTOM_HTML_TAG:
        html = _param(tag, "html") or ""
        out = []
        if "fbq" in html or "_fbq" in html:
            events, refused = [], []
            for m in _FBQ.finditer(html):
                literal, bare = m.group(3), m.group(4)
                if literal is not None:
                    if not any(e["event_name"] == literal.strip() for e in events):
                        events.append({"event_name": literal.strip(), "dynamic": bool(_GTM_VAR.search(literal))})
                else:
                    refused.append(bare)
            if events or refused:
                out.append({"source": "meta", "via": "custom_html", "events": events, "refused": refused})
        if "gtag" in html and "send_to" in html:
            events, refused = [], []
            for m in _SEND_TO.finditer(html):
                v = (m.group(1) or "").strip()
                if v and _SEND_TO_LITERAL.match(v):
                    if not any(e["event_name"] == v for e in events):
                        events.append({"event_name": v, "dynamic": False})
                else:
                    refused.append(m.group(1) or m.group(2) or "")
            if events or refused:
                out.append({"source": "gads", "via": "custom_html", "events": events, "refused": refused})
        return out
    return []


def evaluate_tag_membership(tag: dict) -> dict | None:
    """The first record of evaluate_tag_members, or None: the single record
    contract earlier callers and tests use."""
    members = evaluate_tag_members(tag)
    return members[0] if members else None


def _trigger_kind(tr: dict) -> str:
    return str(tr.get("type") or "").lower()


def _all_pages(tr: dict) -> bool:
    """A page view trigger with no filter fires on every page."""
    return _trigger_kind(tr) in ("pageview", "domready", "windowloaded") and not (tr.get("filter") or tr.get("customEventFilter"))


def _equalities(tr: dict) -> dict:
    """{variable: {(value, ignore_case)}} from ANDed equals filters.
    Negated filters and {{_event}} are excluded. Retain case semantics until
    comparing both operands, so a case-insensitive match cannot look disjoint."""
    out: dict[str, set] = {}
    for cond in list(tr.get("filter") or []) + list(tr.get("customEventFilter") or []):
        if str(cond.get("type") or "").lower() != "equals":
            continue
        ps = {p.get("key"): str(p.get("value") or "") for p in cond.get("parameter") or []}
        if ps.get("negate", "").lower() == "true":
            continue
        var, val = ps.get("arg0", ""), ps.get("arg1", "")
        if not var or var == "{{_event}}" or _GTM_VAR.search(val):
            continue
        out.setdefault(var, set()).add((val, ps.get("ignore_case", "").lower() == "true"))
    return out


def triggers_exclusive(a: dict, b: dict) -> str:
    """Why two triggers can never fire for the same event, or ''. Round 116
    (Codex round 115, remaining finding 1): separate triggers do not by
    themselves make separate acts, but two triggers of the same kind that
    require one variable to equal different values cannot both be true for
    one event. That is the only disjointness the container proves."""
    if a is b or str(a.get("triggerId")) == str(b.get("triggerId")) or _trigger_kind(a) != _trigger_kind(b):
        return ""
    ea, eb = _equalities(a), _equalities(b)
    for var in sorted(set(ea) & set(eb)):
        # Either case-insensitive operand accepts the other's case spelling.
        # Require at least one incompatible pair of ANDed equalities.
        for va, ia in ea[var]:
            for vb, ib in eb[var]:
                compatible = va.lower() == vb.lower() if ia or ib else va == vb
                if not compatible:
                    return f"{var.strip('{} ')} requires incompatible values on the two triggers"
    return ""


def _exclusive_groups(rows: list[dict], triggers: dict) -> None:
    """Mark, on every grouped row, the groups whose triggers can never fire
    for the same event as its own (every trigger pair exclusive)."""
    fires = {}
    for r in rows:
        if r.get("same_act_group") and r.get("firing_trigger_ids"):
            fires[r["same_act_group"]] = [triggers.get(t) for t in r["firing_trigger_ids"].split(",")]
    excl: dict[str, list] = {g: [] for g in fires}
    gids = sorted(fires)
    for i, g1 in enumerate(gids):
        for g2 in gids[i + 1:]:
            t1, t2 = fires[g1], fires[g2]
            if all(a and b and triggers_exclusive(a, b) for a in t1 for b in t2):
                excl[g1].append(g2)
                excl[g2].append(g1)
    for r in rows:
        r["exclusive_groups"] = ",".join(excl.get(r.get("same_act_group") or "", []))


def _member_rows(client_slug, tag, member, firing, blocking, gid, triggers, public_id, version,
                 today, now, rows, findings, seen_on_group) -> None:
    """One measurement record of one tag as map rows, plus the findings that
    belong to the tag itself."""
    tid, tname = str(tag.get("tagId") or ""), str(tag.get("name") or "")
    paused = bool(tag.get("paused"))
    kinds = sorted({_trigger_kind(triggers[f]) for f in firing if f in triggers})
    names = ", ".join(e["event_name"] for e in member["events"]) or None
    if not firing:
        findings.append({"kind": "no_trigger", "severity": "warn", "tag_id": tid, "tag_name": tname,
                         "event_name": names, "detail": "configured but never fires: no firing trigger"})
    if paused:
        findings.append({"kind": "paused", "severity": "warn", "tag_id": tid, "tag_name": tname,
                         "event_name": names,
                         "detail": "paused in GTM; any count that still appears for it is history, not this tag"})
    if any(_all_pages(triggers[f]) for f in firing if f in triggers):
        findings.append({"kind": "every_page", "severity": "fail", "tag_id": tid, "tag_name": tname,
                         "event_name": names,
                         "detail": "fires on every page view: a conversion measured this way converts every visitor"})
    for ref in member.get("refused") or []:
        call = "gtag sends a conversion to a non literal send_to" if member["source"] == "gads" \
            else "custom HTML calls fbq with a non literal event"
        findings.append({"kind": "manual_mapping_required", "severity": "warn", "tag_id": tid, "tag_name": tname,
                         "event_name": None, "detail": f"{call} ({ref}); not guessed, map it by hand"})
    for ev in member["events"]:
        confidence = ("inferred" if (ev["dynamic"] or member["via"] == "custom_html"
                                     or member.get("verified") is False) else "fact")
        provenance = ("gtm_custom_html" if member["via"] == "custom_html"
                      else f"gtm_trigger:{','.join(sorted(firing)) or 'none'}")
        rows.append({
            "client_slug": client_slug, "source": member["source"], "event_name": ev["event_name"],
            "canonical_act": UNASSIGNED, "provenance": provenance, "confidence": confidence,
            "same_act_group": gid if firing and not ev["dynamic"] else None,
            "tag_id": tid, "tag_name": tname, "tag_type": str(tag.get("type") or ""),
            "firing_trigger_ids": ",".join(sorted(firing)), "blocking_trigger_ids": ",".join(sorted(blocking)),
            "trigger_types": ",".join(kinds), "trigger_names": " | ".join(
                str(triggers[f].get("name") or f) for f in sorted(firing) if f in triggers),
            "dynamic_event_name": bool(ev["dynamic"]), "paused": paused,
            "container_public_id": public_id, "version_id": version,
            "first_seen": today, "synced_at": now, "updated_by": "gtm_sync",
        })
        if member["source"] in ("ga4", "gads") and firing and not ev["dynamic"] and not paused:
            seen_on_group.setdefault((gid, member["source"], ev["event_name"]), []).append(tname)


_DOUBLE = {
    "ga4": "the same GA4 event is sent by two tags on one trigger: counted twice at the source, "
           "inflating the client's own GA4",
    "gads": "the same Google Ads conversion is configured in two tags on one trigger: possible duplicate sends; "
            "inspect transaction IDs and the action counting setting (one conversion per click is a separate rule)",
}
_NO_GA4_TWIN = {
    "meta": ("pixel_without_ga4_twin", "Meta sees this act and GA4 does not: the site's own analytics cannot confirm it"),
    "gads": ("gads_without_ga4_twin", "Google Ads counts this act and GA4 does not: the site's own analytics cannot "
                                      "confirm it, and the goal cannot be tied to it by the trigger"),
}


def _group_findings(rows, findings, seen_on_group) -> None:
    """Findings that need the whole container: one event sent twice on one
    trigger, and an ad platform act with no GA4 twin on its trigger (one
    channel looks better than the other for structural reasons)."""
    for (gid, source, name), tags in seen_on_group.items():
        if len(tags) > 1:
            findings.append({"kind": "double_fire", "severity": "fail" if source == "ga4" else "warn",
                             "tag_id": None, "tag_name": " + ".join(tags), "event_name": name,
                             "detail": _DOUBLE[source]})
    by_group: dict[str, list] = {}
    for r in rows:
        if r["same_act_group"] and not r["paused"]:
            by_group.setdefault(r["same_act_group"], []).append(r)
    for gid, grp in by_group.items():
        srcs = {r["source"] for r in grp}
        for source in ("meta", "gads"):
            if source in srcs and "ga4" not in srcs:
                r0 = next(r for r in grp if r["source"] == source)
                kind, detail = _NO_GA4_TWIN[source]
                findings.append({"kind": kind, "severity": "warn", "tag_id": r0["tag_id"],
                                 "tag_name": r0["tag_name"], "event_name": r0["event_name"], "detail": detail})


# Round 119 (Claude, on Codex R118-05). Tag v9.3 keeps these pages quiet for
# every client (collector/tag/sept.js DEFAULT_QUIET), on top of the client's
# own quiet_paths.
TAG_DEFAULT_QUIET = ("/checkout", "order-confirmation")
_PAGE_VARS = ("{{page url}}", "{{page path}}")
_PAGE_OPS = ("contains", "equals", "startswith", "endswith")


def page_conditions(tr: dict) -> list[str]:
    """The page a trigger is limited to, as the literal values of its ANDed
    Page URL / Page Path conditions (contains, equals, starts or ends with).
    Negated, regex and variable values say nothing certain and are left out."""
    out = []
    for cond in list(tr.get("filter") or []) + list(tr.get("autoEventFilter") or []):
        if str(cond.get("type") or "").lower() not in _PAGE_OPS:
            continue
        ps = {p.get("key"): str(p.get("value") or "") for p in cond.get("parameter") or []}
        if ps.get("negate", "").lower() == "true" or _GTM_VAR.search(ps.get("arg1", "")):
            continue
        if ps.get("arg0", "").strip().lower() in _PAGE_VARS and ps.get("arg1", "").strip():
            out.append(ps["arg1"].strip())
    return out


def quiet_covers(tr: dict, quiet: list[str]) -> bool:
    """True when every page this trigger can fire on is quiet for our tag.
    A quiet path q covers a condition value V when q is inside V: any URL
    that contains V then contains q. A trigger with no page condition can
    fire anywhere, so nothing short of a quiet flag on the page covers it."""
    qs = [q.strip().lower() for q in quiet if str(q).strip()]
    return any(q in v.lower() for v in page_conditions(tr) for q in qs)


def _page_risk_findings(rows, findings, ours, triggers=None, quiet_paths=None) -> None:
    """Round 117 addendum, reworked in round 119. Two risks to the
    conversions themselves, not to their counting: our tag able to capture
    where they fire, and an ad platform conversion that depends on catching
    a form submit.

    Round 119: the finding reads our own tag's quiet pages (the collector
    key's quiet_paths plus the tag defaults) against the page conditions of
    every trigger that sends an ad conversion. Our rule since September is
    that conversion pages stay quiet until the smoke test clears them, so a
    conversion page our tag can capture on is a breach of our own rule
    (fail), whatever it does at runtime; every conversion page quiet is a
    note; quiet pages that could not be read stay a review warning."""
    triggers = triggers or {}
    live = [r for r in rows if not r["paused"] and r["source"] in ("meta", "gads")]
    if live and ours:
        groups: dict[str, dict] = {}
        for r in live:
            key = r.get("same_act_group") or r.get("tag_id") or r["event_name"]
            g = groups.setdefault(key, {"names": set(), "triggers": set()})
            g["names"].add(r["event_name"])
            g["triggers"].update(t for t in (r.get("firing_trigger_ids") or "").split(",") if t)
        quiet = None if quiet_paths is None else list(TAG_DEFAULT_QUIET) + list(quiet_paths)
        open_names, suggest, anywhere = set(), [], set()
        for g in groups.values():
            for tid in sorted(g["triggers"]) or [""]:
                tr = triggers.get(tid) or {}
                if quiet is not None and tr and quiet_covers(tr, quiet):
                    continue
                open_names.update(g["names"])
                conds = page_conditions(tr) if tr else []
                if conds:
                    pick = max(conds, key=len)
                    if pick not in suggest:
                        suggest.append(pick)
                else:
                    anywhere.update(g["names"])
        for tag in ours:
            base = {"kind": "collector_on_conversion_pages", "tag_id": str(tag.get("tagId") or ""),
                    "tag_name": str(tag.get("name") or "")}
            if quiet is None:
                findings.append(dict(base, severity="warn", event_name=None, detail=_SEPT_EVERY_PAGE))
            elif not open_names:
                findings.append(dict(base, severity="info", event_name=None,
                                     detail="our September tag is on All Pages and every page these conversions "
                                            "fire on is quiet for it: " + ", ".join(sorted(set(quiet)))))
            else:
                names = ", ".join(sorted(open_names))
                verb = "fire" if len(open_names) > 1 else "fires"
                detail = (f"our September tag can capture on the pages where {names} {verb}. Our rule is that "
                          "conversion pages stay quiet until the smoke test clears them")
                if suggest:
                    detail += "; add " + ", ".join(suggest) + " to its quiet pages"
                if anywhere:
                    detail += ("; " + ", ".join(sorted(anywhere)) + " can fire on any page, so give that trigger "
                               "a page condition or add an exception to our tag")
                findings.append(dict(base, severity="fail", event_name=names, detail=detail,
                                     suggest=suggest))
    by_group: dict[str, list] = {}
    for r in rows:
        if r["same_act_group"] and not r["paused"]:
            by_group.setdefault(r["same_act_group"], []).append(r)
    for gid, grp in sorted(by_group.items()):
        ads = [r for r in grp if r["source"] in ("meta", "gads")]
        kinds = {k for r in grp for k in (r.get("trigger_types") or "").split(",") if k}
        if ads and kinds == {"formsubmission"}:
            findings.append({"kind": "conversion_on_form_submit", "severity": "warn",
                             "tag_id": ads[0]["tag_id"], "tag_name": " + ".join(sorted({r["tag_name"] for r in grp})),
                             "event_name": ", ".join(sorted({r["event_name"] for r in grp})),
                             "detail": _FORM_SUBMIT})


def map_rows(client_slug: str, container: dict, now: str | None = None,
             key_events: list[str] | None = None,
             quiet_paths: list[str] | None = None) -> tuple[list[dict], list[dict]]:
    """The live container as measurement_map rows plus the audit findings.

    `container` is the Tag Manager API v2 live version body: `tag`,
    `trigger`, `container` {publicId}, `containerVersionId`. Also
    accepts the GA4 property's configured key event names (from the
    Admin API, already flowing daily) as `ga4_key_event` rows at
    confidence fact, which establish GA4's own definition and explicitly
    do NOT raise cross source identity confidence."""
    now = now or dt.datetime.now(dt.timezone.utc).isoformat()
    today = now[:10]
    triggers = {str(t.get("triggerId")): t for t in container.get("trigger") or []}
    public_id = str((container.get("container") or {}).get("publicId") or container.get("containerPublicId") or "")
    version = str(container.get("containerVersionId") or "")
    rows: list[dict] = []
    findings: list[dict] = []
    seen_on_group: dict[tuple, list] = {}
    templates = None
    if "customTemplate" in container:
        templates = {f"cvt_{t.get('containerId')}_{t.get('templateId')}": t
                     for t in container.get("customTemplate") or []}
    ours = []
    for tag in container.get("tag") or []:
        firing = [str(x) for x in tag.get("firingTriggerId") or []]
        blocking = [str(x) for x in tag.get("blockingTriggerId") or []]
        if is_september_tag(tag) and not tag.get("paused") and not blocking \
                and any(_all_pages(triggers[f]) for f in firing if f in triggers):
            ours.append(tag)
        members = evaluate_tag_members(tag, templates)
        if not members:
            continue
        gid = same_act_group_hash(client_slug, firing, blocking)
        for member in members:
            _member_rows(client_slug, tag, member, firing, blocking, gid, triggers, public_id, version,
                         today, now, rows, findings, seen_on_group)
    _group_findings(rows, findings, seen_on_group)
    _page_risk_findings(rows, findings, ours, triggers, quiet_paths)
    _exclusive_groups(rows, triggers)
    for name in key_events or []:
        rows.append({
            "client_slug": client_slug, "source": "ga4", "event_name": str(name), "canonical_act": UNASSIGNED,
            "provenance": "ga4_key_event", "confidence": "fact", "same_act_group": None,
            "tag_id": None, "tag_name": None, "tag_type": None, "firing_trigger_ids": "", "blocking_trigger_ids": "",
            "trigger_types": "", "trigger_names": "", "dynamic_event_name": False, "paused": False,
            "container_public_id": public_id, "version_id": version, "first_seen": today, "synced_at": now,
            "updated_by": "ga4_admin", "exclusive_groups": "",
        })
    for f in findings:
        f.update({"client_slug": client_slug, "container_public_id": public_id, "version_id": version, "found_at": now})
    return rows, findings


def groups(rows: list[dict]) -> dict[str, list[dict]]:
    """same_act_group -> the rows in it (static names, firing tags only)."""
    out: dict[str, list[dict]] = {}
    for r in rows:
        if r.get("same_act_group"):
            out.setdefault(r["same_act_group"], []).append(r)
    return out


def act_of(rows: list[dict], event_name: str, source: str = "ga4") -> dict | None:
    """What the map says one event is: its group (the other names of the
    same act on every source), its provenance and confidence. None when
    the map does not know the event."""
    mine = [r for r in rows if r.get("source") == source and r.get("event_name") == event_name]
    if not mine:
        return None
    r = next((x for x in mine if x.get("same_act_group")), mine[0])
    gid = r.get("same_act_group")
    twins = [x for x in rows if gid and x.get("same_act_group") == gid and not (x["source"] == source and x["event_name"] == event_name)]
    return {"row": r, "group": gid, "twins": twins, "confidence": r.get("confidence"),
            "paused": bool(r.get("paused")), "provenance": r.get("provenance")}


def funnel_rule(rows: list[dict], refs: list[str], source: str = "ga4") -> dict | None:
    """How a funnel stage counting several GA4 events should combine them,
    by configuration rather than by overlap. Returns None when the map
    cannot say (an event unknown to it, or a dynamic name). Otherwise:
      combine  max   one shared trigger group: largest-count estimate
               sum   different trigger groups: summed event occurrences
      why      explanation and limitations, naming the triggers
      confidence fact only for pairwise incompatible equality conditions;
                 inferred otherwise. Neither proves unique people."""
    acts = []
    for ref in refs:
        a = act_of(rows, ref, source)
        live = [r for r in rows if r.get("source") == source and r.get("event_name") == ref and not r.get("paused")]
        groups = {r.get("same_act_group") for r in live}
        if (a is None or not a["group"] or a["paused"] or a["confidence"] != "fact"
                or a["row"].get("dynamic_event_name") or groups != {a["group"]}):
            return None
        acts.append(a)
    gids = {a["group"] for a in acts}
    names = sorted({a["row"].get("trigger_names") or a["row"].get("firing_trigger_ids") for a in acts})
    if len(gids) == 1:
        return {"combine": "max", "confidence": "inferred",
                "why": f"shared GTM trigger ({names[0]}): the largest count is an estimate, not a deduplicated total; delivery and event overlap are unverified"}
    # Round 116 (Codex round 115, remaining finding 1). Separate triggers
    # say how the tags are built, not that one act cannot fire both. The
    # sum is a fact only when every pair of groups is provably exclusive
    # (the triggers' own conditions cannot both hold for one event);
    # otherwise it is the map's reading, inferred, and says it can double.
    excl = {a["group"]: set(filter(None, str(a["row"].get("exclusive_groups") or "").split(","))) for a in acts}
    glist = sorted(gids)
    if all(g2 in excl.get(g1, set()) for i, g1 in enumerate(glist) for g2 in glist[i + 1:]):
        return {"combine": "sum", "confidence": "fact",
                "why": f"separate GTM triggers ({'; '.join(names)}) fire these, and their own conditions cannot both "
                       f"hold for one event, so event occurrences add up; this does not prove unique people or business outcomes"}
    return {"combine": "sum", "confidence": "inferred",
            "why": f"separate GTM triggers ({'; '.join(names)}) fire these, so they are added; separate triggers can "
                   f"still fire for the same act, so the sum can count one act twice"}


# ---------------------------------------------------------------- identity
# Configuration joins identify candidates; they do not prove event overlap.
# Shared trigger ids, GA4 import property ids and exact Meta rules each supply
# separate evidence. Delivery and attribution must still be checked.

# Standard pixel events Meta reports under their own action type.
META_STANDARD = {
    "AddPaymentInfo": "add_payment_info", "AddToCart": "add_to_cart", "AddToWishlist": "add_to_wishlist",
    "CompleteRegistration": "complete_registration", "InitiateCheckout": "initiate_checkout",
    "Lead": "lead", "Purchase": "purchase", "Search": "search", "ViewContent": "view_content",
}
# Standard events whose action type is taken only when the account has
# recorded it: the name is Meta's convention, and a convention is checked
# against the data before it is relied on.
META_OTHER_STANDARD = {
    "Contact": "contact", "CustomizeProduct": "customize_product", "Donate": "donate",
    "FindLocation": "find_location", "Schedule": "schedule", "StartTrial": "start_trial",
    "SubmitApplication": "submit_application", "Subscribe": "subscribe",
}


def rule_event(rule) -> str:
    """The pixel event a Meta custom conversion counts, from its rule (a JSON
    string or object), only when the whole rule is equivalent to one event.
    URL, value, NOT and unknown predicates cannot prove the same population."""
    if isinstance(rule, str):
        try:
            rule = json.loads(rule)
        except ValueError:
            return ""
    # Only a whole-event equality is equivalent to the event. An extra URL,
    # value, NOT or OR condition can narrow or broaden its population.
    def exact(x):
        if not isinstance(x, dict) or len(x) != 1:
            return ""
        if set(x) == {"event"}:
            value = x["event"]
            return value["eq"].strip() if isinstance(value, dict) and set(value) == {"eq"} and isinstance(value["eq"], str) else ""
        op = next(iter(x))
        children = x[op]
        if op not in ("and", "or") or not isinstance(children, list) or not children:
            return ""
        events = [exact(child) for child in children]
        return events[0] if events[0] and all(e == events[0] for e in events) else ""
    return exact(rule)


def meta_actions_for(event: str, custom=None, recorded=None) -> tuple[list, str]:
    """Every action type Meta reports a pixel event under: its standard
    action, and each custom conversion whose rule counts the event. Returns
    ([(type, why, kind)], why_none). custom: [{id, name, rule_event}] or None
    when unread; recorded: [{type, count}] or None."""
    rec = {a.get("type"): float(a.get("count") or 0) for a in recorded or []}
    out = []
    if event in META_STANDARD:
        t = f"offsite_conversion.fb_pixel_{META_STANDARD[event]}"
        out.append((t, f"Meta reports the standard event {event} as {t}", "standard"))
    elif event in META_OTHER_STANDARD:
        t = f"offsite_conversion.fb_pixel_{META_OTHER_STANDARD[event]}"
        if t in rec:
            out.append((t, f"Meta reports the standard event {event} as {t} ({rec[t]:,.0f} in the window)",
                        "standard"))
    for c in custom or []:
        if str(c.get("rule_event") or "") == event and c.get("id"):
            t = f"offsite_conversion.custom.{c.get('id')}"
            out.append((t, f"the custom conversion \"{c.get('name') or c.get('id')}\" ({t}) counts the pixel "
                           f"event {event}, by its own rule", "custom"))
    if out:
        return out, ""
    if custom is None:
        return [], (f"the pixel event {event} is counted by Meta only through a custom conversion, and custom "
                    "conversions were not read")
    return [], (f"no custom conversion counts the pixel event {event}, so Meta cannot report it as a result "
                "until one does")


def meta_action_for(event: str, custom=None, recorded=None, prefer: str = "") -> tuple[str, str]:
    """(action type, why) for one pixel event, or ('', why). Every action
    meta_actions_for returns counts the same population (the standard
    action, or a custom conversion whose whole rule is that one event), so
    the choice is by configuration, never by volume: the account's
    configured Meta result when it is one of them, else the standard one."""
    acts, none = meta_actions_for(event, custom, recorded)
    if not acts:
        return "", none
    acts = sorted(acts, key=lambda a: (a[0] != prefer, a[2] != "standard"))
    t, why, _k = acts[0]
    if len(acts) > 1:
        why += (f"; {len(acts) - 1} other action{'s' if len(acts) > 2 else ''} count{'' if len(acts) > 2 else 's'} "
                "the same event by an exact rule")
    return t, why


def ga4_imports(catalog, goal_event: str, property_id: str = "") -> list[str]:
    """The Google Ads conversion actions that ARE a GA4 event because Google
    Ads imports that event from GA4 (the action's own configuration). A
    catalog row from another property is not this goal."""
    out = []
    for c in catalog or []:
        if str(c.get("ga4_event") or "") != goal_event or not goal_event:
            continue
        pid = str(c.get("ga4_property_id") or "")
        if not property_id or pid != str(property_id):
            continue
        if c.get("name") and c["name"] not in out:
            out.append(c["name"])
    return out


def goal_identity(rows, goal_event: str, catalog=None, custom=None, recorded=None,
                  prefer: str = "") -> dict | None:
    """What the container says the goal IS on every source. None when no
    live GTM tag sends the GA4 goal event from a trigger with a static name
    (GA4 created it, code outside GTM sends it, or GTM is not mapped): the
    container cannot say, which is unknown, never no.

    catalog: the Google Ads conversion catalog [{name, send_to: [...],
    primary, status}] or None when unread. custom and recorded as in
    meta_actions_for; prefer is the Meta result the account is configured
    on, taken when it is one of the goal's own actions. Returns
      groups, triggers, tags      where the goal is sent from
      google  {send_to, actions, unresolved: [(send_to, why)], mixed,
               secondary, catalog_read}
      meta    {events, action, why, mixed, others}
    An action whose tag also fires on a trigger that is not the goal's
    counts more than the goal: it is named in `mixed` and never counted."""
    rows = rows or []
    mine = [r for r in rows if r.get("source") == "ga4" and r.get("event_name") == goal_event
            and r.get("same_act_group") and not r.get("dynamic_event_name") and r.get("confidence") == "fact"]
    if not goal_event or not mine:
        return None
    live = [r for r in mine if not r.get("paused")]
    if not live:
        return {"paused": True, "groups": [], "triggers": sorted({r.get("trigger_names") or "" for r in mine}),
                "tags": sorted({r.get("tag_name") or "" for r in mine}),
                "google": {"send_to": [], "actions": [], "unresolved": [], "mixed": [], "secondary": [],
                           "catalog_read": catalog is not None, "html": []},
                "meta": {"events": [], "action": "", "why": "", "event": "", "actions": [], "mixed": [],
                         "others": [], "review": False, "candidates": [], "html": []}}
    gids = {r["same_act_group"] for r in live}
    twins = [r for r in rows if r.get("same_act_group") in gids and r.get("source") in ("gads", "meta")
             and not r.get("paused") and not r.get("dynamic_event_name")
             and r.get("confidence") == "fact"]

    def elsewhere(source, name):
        return sorted({r.get("trigger_names") or r.get("firing_trigger_ids") or "" for r in rows
                       if r.get("source") == source and r.get("event_name") == name and not r.get("paused")
                       and r.get("same_act_group") and r["same_act_group"] not in gids})

    by_send = {}
    for c in catalog or []:
        for st in c.get("send_to") or []:
            by_send.setdefault(st, c)
    g = {"send_to": [], "actions": [], "unresolved": [], "mixed": [], "secondary": [],
         "catalog_read": catalog is not None, "html": []}
    for st in dict.fromkeys(r["event_name"] for r in twins if r["source"] == "gads"):
        other = elsewhere("gads", st)
        if other:
            g["mixed"].append((st, other))
            continue
        g["send_to"].append(st)
        if catalog is None:
            g["unresolved"].append((st, "the Google Ads conversion catalog was not read, so its action name is unknown"))
        elif st not in by_send:
            g["unresolved"].append((st, "no conversion action in this Google Ads account has this send_to "
                                        "(another account, or a removed action)"))
        else:
            c = by_send[st]
            if c["name"] not in g["actions"]:
                g["actions"].append(c["name"])
            if c.get("primary") is False:
                g["secondary"].append(c["name"])
    m = {"events": [], "action": "", "why": "", "event": "", "actions": [], "mixed": [], "others": [],
         "review": False, "candidates": [], "html": []}
    per_event = []
    for r in twins:
        if r["source"] != "meta" or r["event_name"] in m["events"] or r["event_name"] in [x for x, _ in m["mixed"]]:
            continue
        other = elsewhere("meta", r["event_name"])
        if other:
            m["mixed"].append((r["event_name"], other))
            continue
        m["events"].append(r["event_name"])
        per_event.append((r["event_name"], meta_actions_for(r["event_name"], custom, recorded)[0]))
    # Round 116 (Codex round 115, remaining finding 3): no choice by volume.
    # One event's actions count one population, so any of them is the goal.
    # Two different events on the goal's trigger are two candidates: the
    # configured Meta result decides when it is one of them, else a person.
    with_acts = [(e, a) for e, a in per_event if a]
    chosen = next(((e, a) for e, a in with_acts if prefer and any(t == prefer for t, _w, _k in a)), None)
    if chosen is None and len(with_acts) == 1:
        chosen = with_acts[0]
    if chosen:
        t, why = meta_action_for(chosen[0], custom, recorded, prefer)
        m["action"], m["why"], m["event"] = t, why, chosen[0]
        m["actions"] = [x for x, _w, _k in chosen[1]]
        m["others"] = [e for e, _a in with_acts if e != chosen[0]]
    elif len(with_acts) > 1:
        m["review"] = True
        m["candidates"] = [meta_action_for(e, custom, recorded)[0] for e, _a in with_acts]
        m["why"] = (f"the goal's trigger fires more than one Meta event ({', '.join(e for e, _a in with_acts)}) and the "
                    "account's Meta result is none of them, so a person chooses which one Meta is judged on")
    elif m["events"]:
        m["why"] = meta_action_for(m["events"][0], custom, recorded)[1]
    # Custom HTML on the goal's trigger: named as candidates, never proof.
    for r in rows:
        if (r.get("same_act_group") in gids and r.get("confidence") != "fact" and not r.get("paused")
                and r.get("provenance") == "gtm_custom_html"):
            box = g if r.get("source") == "gads" else m if r.get("source") == "meta" else None
            if box is not None and r["event_name"] not in box["html"]:
                box["html"].append(r["event_name"])
    return {"paused": False, "groups": sorted(gids),
            "triggers": sorted({r.get("trigger_names") or r.get("firing_trigger_ids") or "" for r in live}),
            "tags": sorted({r.get("tag_name") or "" for r in live}), "google": g, "meta": m}
