"""How we group a client's GA4 traffic, and why (round 164).

Jefe (Oct 8): group the Facebook and Instagram session sources for the
client automatically, show them why each one landed where it did, and let
them change it; the reason has to be concrete enough that they will not
want to.

This module is the rule table for GA4 session rows (a session source /
medium as GA4 reported it). Every decision carries a reason in plain words
that names the evidence it rests on, and how strong that evidence is:

  strong  the tag on the link, or the client's own Meta account, settles it
  good    the most defensible reading, resting on what the reason names
  weak    the evidence points both ways; the reason says what would settle it

What the evidence can and cannot show, held to here:

  * A paid medium (cpc, paid, paid_social and the rest) is written into an
    ad's link through its URL parameters. Facebook and Instagram do not add
    a medium to links in posts, so a paid medium is the strongest tag.
  * A campaign name GA4 recorded that also exists in the client's connected
    Meta account ties a session to that account's ads.
  * An untagged click from facebook.com or instagram.com (GA4 shows it as
    referral) is how posts, profiles, shares and messages arrive. Whether it
    could be an ad depends on whether the ads are tagged, which the same
    window's tagged sessions and the Meta account's spend can show.
  * fbclid proves nothing about paid: Meta adds it to clicks on posts and on
    ads alike. No rule here uses it, and no reason claims it.
  * GA4's own default channel group is shown beside ours on every row, and
    is only followed when the tags say nothing (no medium at all).

Rows that are not from Meta read through channelmap (the shared rules) with
a reason for the rule that decided them.

A client's own changes (overrides) live on the client document under
`channel_overrides`, written by compare and set (atomic_store.change), one
entry per source / medium. They change only which group a row is counted
in on our pages; GA4's own values are never changed or hidden.
"""
from __future__ import annotations

import datetime as dt
import html

try:
    import channelmap as CM  # container layout
except ImportError:  # pragma: no cover - repo layout
    from portal import channelmap as CM

e = html.escape

META_SOURCES = frozenset(CM.PLATFORM_SOURCES["meta_ads"])
ABSENT = ("", "(none)", "(not set)", "unknown", "(unknown)")
UNPAID_SOCIAL_MEDIA = ("social", "organic_social", "organic-social", "social_organic", "organic", "post",
                       "posts", "story", "stories", "bio", "link_in_bio", "linkinbio", "profile", "share",
                       "social_share", "community", "group", "reel", "reels")
FIELD = "channel_overrides"
MAX_ROWS = 400
MAX_PART = 200
NAME_LOOKBACK_DAYS = 400   # Meta campaign names read for matching: the window plus this many days before it
NAME_LIMIT = 20000
PAIR_LOOKBACK_DAYS = 90    # a change names a source / medium GA4 reported in this many days

# The choices a person can make on a row, in the order the control lists them.
CHOICES = (("paid_social", "Paid social"), ("organic_social", "Organic social"), ("referral", "Referral"),
           ("direct", "Direct"), ("other", "Other"))
CHOICE_LABEL = dict(CHOICES)
SOCIAL_PLATFORM = {"meta_ads": META_SOURCES,
                   "tiktok_ads": frozenset(CM.PLATFORM_SOURCES["tiktok_ads"]),
                   "linkedin_ads": frozenset(CM.PLATFORM_SOURCES["linkedin_ads"])}
STRENGTH = {"strong": "Strong evidence", "good": "Most likely", "weak": "Mixed evidence"}

PANEL_TITLE = "How we group your traffic"
FBCLID_NOTE = ("An fbclid on the address does not settle it either way: Meta adds it to clicks on posts and on "
               "ads alike, so we never count it as proof of an ad.")


class OverrideError(ValueError):
    pass


class OverrideConflict(RuntimeError):
    pass


# ------------------------------------------------------------------ pairs

def split_pair(label: str | None) -> tuple[str, str]:
    """GA4's sessionSourceMedium ("source / medium") as its two parts."""
    src, _, med = str(label or "").partition(" / ")
    return src.strip(), med.strip()


def pair_key(source: str | None, medium: str | None) -> str:
    return f"{str(source or '').strip().lower()} / {str(medium or '').strip().lower()}"


def is_meta(source: str | None) -> bool:
    return CM.norm_source(source) in META_SOURCES


def group_label(key: str) -> str:
    if key == "mixed":
        return "Multiple groups"
    if key == "meta_ads":
        return "Paid social (Meta ads)"
    return CM.label(key)


def _n(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


# ------------------------------------------------------------------ context

def context(pairs, evidence: dict | None = None) -> dict:
    """What the rules may lean on for one client and window.

    pairs     [(source, medium, sessions)] from GA4 for the window
    evidence  fetch_evidence's answer, or None when it was not read
    """
    ev = dict(evidence or {})
    tagged = 0.0
    for src, med, ses in pairs or ():
        if is_meta(src) and str(med or "").strip().lower() in CM.PAID_MEDIA:
            tagged += _n(ses)
    if ev.get("tagged_paid") is not None:
        # SR-164-8: read once from every GA4 traffic row of the window
        tagged = _n(ev["tagged_paid"])
    ev.setdefault("campaigns", "not_checked")
    ev.setdefault("meta", "not_checked")
    ev.setdefault("spend_days", 0)
    ev.setdefault("days", 0)
    ev.setdefault("matched", {})
    ev.setdefault("campaign_sessions", {})
    ev["tagged_paid"] = tagged
    return ev


def _days(n) -> str:
    n = int(n)
    return f"{n} day" if n == 1 else f"{n} days"


def _ses(n) -> str:
    n = _n(n)
    return f"{n:,.0f} session" if round(n) == 1 else f"{n:,.0f} sessions"


# ------------------------------------------------------------------ the rules

def decide(source: str | None, medium: str | None, ga4_group: str | None = "", ctx: dict | None = None) -> dict:
    """Our group for one GA4 source / medium, with the reason and how
    strong the evidence is. {key, label, reason, strength, rule}."""
    ctx = ctx if ctx is not None else context(())
    src_raw = str(source or "").strip()
    med = str(medium or "").strip().lower()
    grp = str(ga4_group or "").strip()
    if is_meta(src_raw):
        return _decide_meta(src_raw, med, grp, ctx)
    return _decide_other(src_raw, med, grp)


# Round 175 (Jefe, Oct 9 2026): every reason says whether the group is
# proven or inferred. Proven means what GA4 recorded on the visit itself
# settles it (a tag, or no source at all). Anything resting on other
# evidence (a campaign name match, the ad account's spend, GA4's own
# grouping, a missing tag) is inferred, and says what it was inferred from.
PROVEN_RULES = frozenset({"meta_email", "meta_unpaid_medium", "platform_paid_medium", "other_paid_medium",
                          "organic_medium", "social_medium", "email_medium", "referral_medium", "ai", "direct",
                          "not_recorded"})
GA4_GROUPING = "GA4's own grouping"
INFERRED_FROM = {
    "meta_referral_no_spend": "no spend in your Meta ad account in this window",
    "meta_referral_ads_tagged": "your ads' visits carrying paid tags in the same dates",
    "meta_referral_ads_untagged": "ad spend with no tagged ad visits, so it could go either way",
    "meta_referral_unchecked": "the missing tag alone",
    "meta_no_medium_campaign": "a campaign name match with your Meta ad account",
    "meta_no_medium_ga4_paid": GA4_GROUPING,
    "meta_no_medium": "no campaign name matching your Meta ad account",
    "meta_no_medium_unsure": "the missing medium alone",
    "meta_other_medium": "a medium that is not a paid tag",
    "platform_ga4_paid": GA4_GROUPING, "other_ga4_paid": GA4_GROUPING, "organic_ga4": GA4_GROUPING,
    "social_ga4": GA4_GROUPING, "email_ga4": GA4_GROUPING, "referral_ga4": GA4_GROUPING,
    "other": "no rule matching, so it is kept apart",
    "mixed_ga4": "GA4 reporting more than one group for this pair",
}


def basis_line(ours: dict) -> str:
    """Proven, or Inferred from what, then how strong. Shown under every reason."""
    strength = STRENGTH.get(ours.get("strength"), "")
    if ours.get("basis") == "proven":
        head = "Proven by what GA4 recorded on the visit"
    else:
        head = "Inferred from " + (ours.get("inferred_from") or "what GA4 recorded")
    return f"{head}. {strength}." if strength else f"{head}."


def _out(key, reason, strength, rule, inferred_from=None):
    proven = rule in PROVEN_RULES and inferred_from is None
    return {"key": key, "label": group_label(key), "reason": reason, "strength": strength, "rule": rule,
            "basis": "proven" if proven else "inferred",
            "inferred_from": "" if proven else (inferred_from or INFERRED_FROM.get(rule, "what GA4 recorded"))}


def _decide_meta(src: str, med: str, grp: str, ctx: dict) -> dict:
    pk = pair_key(src, med)
    matched = _n((ctx.get("matched") or {}).get(pk))
    named = _n((ctx.get("campaign_sessions") or {}).get(pk))
    meta = ctx.get("meta")
    spend_days, days = int(ctx.get("spend_days") or 0), int(ctx.get("days") or 0)
    tagged = _n(ctx.get("tagged_paid"))
    shown = src
    if med == "email":
        return _out("email", f"The link was tagged utm_medium=email, so the visit came from an email, even though "
                             f"it names {shown} as the source.", "strong", "meta_email")
    if med in CM.PAID_MEDIA:
        reason = (f"The link was tagged utm_medium={med}, a paid tag. Facebook and Instagram do not add a "
                  f"medium to links in posts, so this tag was most likely written into an ad's link settings.")
        if matched > 0:
            reason += (f" {matched:,.0f} of the {_ses(named)} with a campaign name named a campaign that exists in "
                       f"your connected Meta ad account.")
            strength = "strong"
        elif meta == "recorded" and spend_days > 0:
            reason += f" Your Meta ad account spent money on {spend_days} of the {_days(days)} in this window."
            strength = "strong"
        elif meta == "recorded":
            reason += (" Your Meta ad account shows no spend in this window, so this rests on the tag alone: "
                       "look for an old ad link still in use, or a post tagged by hand.")
            strength = "good"
        else:
            reason += " We could not check this against a Meta ad account for this client."
            strength = "good"
        frm = ("the paid tag and a campaign name match with your Meta ad account" if matched > 0 else
               "the paid tag and your Meta ad account's spend" if meta == "recorded" and spend_days > 0 else
               "the paid tag alone")
        return _out("meta_ads", reason, strength, "meta_paid_medium", frm)
    if med in UNPAID_SOCIAL_MEDIA:
        return _out("organic_social", f"The link was tagged utm_medium={med}, the tag for unpaid posts, so it "
                                      f"is not an ad click.", "strong", "meta_unpaid_medium")
    if med == "referral":
        reason = (f"The visit carried no campaign tags. GA4 only saw that it came from {shown}, which is how "
                  f"Facebook and Instagram pass along clicks on posts, profiles, shares and messages.")
        if meta == "recorded" and spend_days == 0:
            reason += (" Your connected Meta ad account shows no spend in this window, so none of these were clicks "
                       "on its ads.")
            return _out("organic_social", reason, "strong", "meta_referral_no_spend")
        if tagged > 0:
            reason += (f" In the same dates {_ses(tagged)} arrived from Facebook or Instagram with a paid tag, so "
                       f"your ads carry their tags. The one exception is a post boosted from the Page, which keeps the "
                       f"post's own untagged link.")
            return _out("organic_social", reason, "good", "meta_referral_ads_tagged")
        if meta == "recorded" and spend_days > 0:
            reason += (f" Your Meta ad account spent money on {spend_days} of the {_days(days)} in this "
                       f"window, yet no session arrived with a paid Meta tag, so the ads are probably not tagged "
                       f"and some of these visits may be ad clicks. Adding URL parameters to the ads would settle it.")
            return _out("meta_origin", reason, "weak", "meta_referral_ads_untagged")
        reason += " We could not check this against a Meta ad account, so this rests on the missing tag."
        return _out("organic_social", reason, "good", "meta_referral_unchecked")
    if med in ABSENT:
        checked = ctx.get("campaigns") == "read"
        if checked and named > 0 and matched * 2 > named:
            return _out("meta_ads", f"These sessions carried no medium, but {matched:,.0f} of the {_ses(named)} with "
                                    f"a campaign name named a campaign that exists in your connected Meta ad "
                                    f"account, so they came from those ads.", "strong", "meta_no_medium_campaign")
        if checked and matched > 0:
            part = (f" {matched:,.0f} of the {_ses(named)} with a campaign name named a campaign in your Meta ad "
                    f"account, fewer than half.")
        elif checked:
            part = " None of them named a campaign in your Meta ad account."
        else:
            part = " The campaign names could not be checked against your Meta ad account."
        if grp.lower() in CM.GA4_PAID_GROUPS:
            return _out("meta_ads", f"These sessions carried no medium. GA4's own grouping put them in {grp}, "
                                    f"and nothing on the link says otherwise, so we follow GA4.{part}", "good",
                        "meta_no_medium_ga4_paid")
        if checked and matched == 0:
            return _out("organic_social", f"The link named {shown} as its source but carried no medium, and none "
                                          f"of these sessions named a campaign in your Meta ad account, so nothing "
                                          f"marks it as paid.", "good", "meta_no_medium")
        return _out("organic_social", f"The link named {shown} as its source but carried no medium, so the tag "
                                      f"does not mark it as paid.{part}", "weak", "meta_no_medium_unsure")
    return _out("organic_social", f"The medium {med} is not a paid tag, so a link from {shown} with it is "
                                  f"counted as unpaid social.", "good", "meta_other_medium")


_PLATFORM_NAME = {"google_ads": "Google", "microsoft_ads": "Microsoft", "tiktok_ads": "TikTok",
                  "linkedin_ads": "LinkedIn"}


def _decide_other(src: str, med: str, grp: str) -> dict:
    key = CM.channel_of(src, med, group=grp)
    shown, m = src or "(not set)", med
    absent = med in ABSENT
    by_ga4 = absent and grp.lower() in CM.GA4_PAID_GROUPS
    if key in _PLATFORM_NAME:
        if by_ga4:
            why = (f"The link carried no medium. GA4's own grouping put it in {grp}, and {shown} is "
                   f"{_PLATFORM_NAME[key]}'s own source, so we follow GA4.")
            return _out(key, why, "good", "platform_ga4_paid")
        return _out(key, f"The link was tagged utm_medium={m}, a paid tag, and {shown} is {_PLATFORM_NAME[key]}'s "
                         f"own source.", "strong", "platform_paid_medium")
    if key == "other_paid":
        if by_ga4:
            return _out(key, f"The link carried no medium, and GA4's own grouping put it in {grp}, so we "
                             f"count it as paid, apart from your connected platforms.", "good", "other_ga4_paid")
        return _out(key, f"The link was tagged utm_medium={m}, a paid tag, from {shown}, which is not one of "
                         f"your connected ad platforms.", "strong", "other_paid_medium")
    if key == "organic_search":
        if med == "organic":
            return _out(key, "GA4 recorded the medium organic, which it uses for unpaid search results.", "strong",
                        "organic_medium")
        return _out(key, f"No medium was recorded, and GA4's own grouping put it in {grp}.", "good",
                    "organic_ga4")
    if key == "organic_social":
        if absent:
            return _out(key, f"No medium was recorded, and GA4's own grouping put it in {grp}.", "good",
                        "social_ga4")
        return _out(key, f"The link was tagged utm_medium={m}, the tag for unpaid posts.", "strong",
                    "social_medium")
    if key == "email":
        if absent:
            return _out(key, f"No medium was recorded, and GA4's own grouping put it in {grp}.", "good",
                        "email_ga4")
        return _out(key, "The link was tagged utm_medium=email, so the visit came from an email.", "strong",
                    "email_medium")
    if key == "referral":
        if absent:
            return _out(key, f"No medium was recorded, and GA4's own grouping put it in {grp}.", "good",
                        "referral_ga4")
        return _out(key, f"Another site, {shown}, linked here, and the link carried no campaign tags.", "strong",
                    "referral_medium")
    if key == "ai":
        return _out(key, f"The visit came from an AI assistant ({shown}).", "strong", "ai")
    if key == "direct":
        return _out(key, "GA4 recorded no source: the address was typed, saved, or opened from an app that passes "
                         "nothing on.", "strong", "direct")
    if key == "not_recorded":
        return _out(key, "GA4 recorded no source for these sessions.", "strong", "not_recorded")
    return _out(key, "The source and medium match none of the rules for a paid, social, search, email or referral "
                     "visit, so they are kept apart rather than guessed.", "good", "other")


# ------------------------------------------------------------------ overrides

def choice_key(choice: str, source: str | None) -> str:
    """The channel a person's choice puts a row in. Paid social names the
    social platform the source belongs to, or other paid."""
    if choice == "paid_social":
        norm = CM.norm_source(source)
        for key, names in SOCIAL_PLATFORM.items():
            if norm in names:
                return key
        return "other_paid"
    return {"organic_social": "organic_social", "referral": "referral", "direct": "direct",
            "other": "other"}.get(choice, "")


def overrides_of(doc: dict | None) -> dict:
    """{revision, rows: {pair key: entry}} from the client document. A
    malformed block reads as no overrides, never as someone else's."""
    raw = (doc or {}).get(FIELD) if isinstance(doc, dict) else None
    out = {"revision": 0, "rows": {}}
    if not isinstance(raw, dict):
        return out
    rev = raw.get("revision")
    out["revision"] = rev if isinstance(rev, int) and not isinstance(rev, bool) and rev >= 0 else 0
    for r in raw.get("rows") or []:
        if not isinstance(r, dict) or r.get("group") not in CHOICE_LABEL:
            continue
        key = pair_key(r.get("source"), r.get("medium"))
        out["rows"][key] = {"source": str(r.get("source") or ""), "medium": str(r.get("medium") or ""),
                            "group": r["group"], "by": str(r.get("by") or ""), "at": str(r.get("at") or "")}
    return out


def resolve(source, medium, ga4_group="", ctx=None, overrides: dict | None = None) -> tuple[str, dict, dict | None]:
    """(the channel key a row is counted in, our decision, the person's
    override or None)."""
    ours = decide(source, medium, ga4_group, ctx)
    ov = ((overrides or {}).get("rows") or {}).get(pair_key(source, medium))
    if ov:
        key = choice_key(ov["group"], source)
        if key:
            return key, ours, ov
    return ours["key"], ours, None


def clean_part(value) -> str:
    s = str(value if value is not None else "").strip()
    if len(s) > MAX_PART or any(ord(c) < 32 or ord(c) == 127 for c in s):
        raise OverrideError("That source or medium is not one GA4 reported.")
    return s


def change(rows: dict, source, medium, choice: str, actor: str, now: str) -> dict:
    """Pure: the override rows with one row set to a choice, or removed when
    choice is "" (use ours again)."""
    source, medium = clean_part(source), clean_part(medium)
    if not source and not medium:
        raise OverrideError("That source or medium is not one GA4 reported.")
    if choice and choice not in CHOICE_LABEL:
        raise OverrideError("Choose one of the groups listed.")
    out = {k: dict(v) for k, v in (rows or {}).items()}
    key = pair_key(source, medium)
    if not choice:
        out.pop(key, None)
        return out
    if key not in out and len(out) >= MAX_ROWS:
        raise OverrideError(f"A client can keep up to {MAX_ROWS} changed rows. Use ours again on some first.")
    out[key] = {"source": source, "medium": medium, "group": choice, "by": actor, "at": now}
    return out


def save(ref, source, medium, choice: str, *, actor: str, expected_revision: int, now: str | None = None,
         atomic=None) -> dict:
    """Write one row's override on the client document by compare and set.
    The revision a person saw must still be the stored one (else
    OverrideConflict); the client must exist. Returns the new block."""
    if not actor or "@" not in actor:
        raise OverrideError("Sign in to change how traffic is grouped.")
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0:
        raise OverrideError("Reload the page before changing a group.")
    if atomic is None:
        try:
            import atomic_store as atomic  # container layout
        except ImportError:  # pragma: no cover - repo layout
            from portal import atomic_store as atomic
    stamp = now or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    who = actor.strip().lower()

    def put(doc):
        if not doc:
            raise OverrideError("This client no longer exists.")
        held = overrides_of(doc)
        if held["revision"] != expected_revision:
            raise OverrideConflict("Someone changed how this client's traffic is grouped since you opened the page. "
                                   "Reload and choose again.")
        rows = change(held["rows"], source, medium, choice, who, stamp)
        block = {"revision": expected_revision + 1, "rows": [rows[k] for k in sorted(rows)],
                 "updated_by": who, "updated_at": stamp}
        return {**doc, FIELD: block}, block
    return atomic.change(ref, put)


# ------------------------------------------------------------------ the table

def table(rows, ctx: dict | None = None, overrides: dict | None = None) -> list[dict]:
    """The panel's rows: one per source / medium as GA4 reported it, with
    sessions, GA4's own default channel group(s), our group and reason, the
    person's change (if any) and the group it is counted in. Meta rows
    first, then by sessions."""
    agg: dict = {}
    for r in rows or ():
        src, med = r.get("source"), r.get("medium")
        if src is None and med is None:
            src, med = split_pair(r.get("label"))
        k = pair_key(src, med)
        a = agg.setdefault(k, {"pair": k, "source": str(src or ""), "medium": str(med or ""), "sessions": 0.0,
                               "ga4": {}})
        ses = _n(r.get("sessions"))
        a["sessions"] += ses
        g = str(r.get("group") or "(not set)")
        a["ga4"][g] = a["ga4"].get(g, 0.0) + ses
    if ctx is None:
        ctx = context([(a["source"], a["medium"], a["sessions"]) for a in agg.values()])
    out = []
    for a in agg.values():
        main = max(a["ga4"].items(), key=lambda kv: (kv[1], kv[0]))[0] if a["ga4"] else ""
        key, ours, ov = resolve(a["source"], a["medium"], main, ctx, overrides)
        # The dashboard classifies each GA4 group separately. A source pair
        # can therefore contribute to more than one group without an override.
        breakdown = {}
        for group, sessions in a["ga4"].items():
            counted, _why, _override = resolve(a["source"], a["medium"], group, ctx, overrides)
            breakdown[counted] = breakdown.get(counted, 0.0) + sessions
        if len(breakdown) > 1:
            detail = "; ".join(f"{group_label(k)}: {v:,.0f} sessions" for k, v in sorted(breakdown.items()))
            key = "mixed"
            ours = _out(key, "GA4 reported different channel groups for this source and medium. "
                        "Each is classified separately on the dashboard: " + detail + ".", "weak", "mixed_ga4")
        out.append(dict(a, ga4_main=main, ours=ours, override=ov, key=key, meta=is_meta(a["source"])))
    for k, ov in ((overrides or {}).get("rows") or {}).items():
        if k in agg:
            continue
        # SR-164-6: a change for a row with no sessions in this window is
        # still listed, so it can be seen and undone.
        key, ours, _ov = resolve(ov["source"], ov["medium"], "", ctx, overrides)
        out.append({"pair": k, "source": ov["source"], "medium": ov["medium"], "sessions": 0.0, "ga4": {},
                    "ga4_main": "", "ours": ours, "override": ov, "key": key, "meta": is_meta(ov["source"]),
                    "outside": True})
    out.sort(key=lambda r: (bool(r.get("outside")), not r["meta"], -r["sessions"], r["pair"]))
    return out


# ------------------------------------------------------------------ the evidence read

# Round 952: independent reads at once. Round 956: the one helper in read_together.py.
try:
    from read_together import together as together
except ImportError:  # pragma: no cover - repo layout
    from portal.read_together import together as together


def fetch_evidence(dash, slug: str, token: str, start, end) -> dict:
    """The client's Meta account for the window: on how many days it spent
    money, and which GA4 campaign names match its campaigns. Each read
    fails on its own and says so; a read with no rows is not a zero."""
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    params = [dash._p("slug", slug), dash._p("s", start, "DATE"), dash._p("e", end, "DATE")]
    days = (end - start).days + 1 if isinstance(start, dt.date) and isinstance(end, dt.date) else 0
    out = {"meta": "not_checked", "spend_days": 0, "days": days, "matched": {}, "campaign_sessions": {},
           "campaigns": "not_checked", "tagged_paid": None, "errors": {}}
    # Round 952 (speed): the three reads are independent and each fails on its own, so they run at
    # once; the Measurement tab and the By channel table wait for one warehouse round trip, not three.

    def traffic():
        # SR-164-8: paid tagged Meta sessions from every GA4 traffic row of
        # the window, never from a capped list on the page.
        try:
            got = dash._rows(f"SELECT IFNULL(sessionSourceMedium, '') AS sm, SUM(sessions) AS s FROM `{p}.ga4_traffic` "
                             f"WHERE client_slug=@slug AND date BETWEEN @s AND @e GROUP BY sm", params, token)
            tagged = 0.0
            for r in got or []:
                src, med = split_pair(r.get("sm"))
                if is_meta(src) and med.lower() in CM.PAID_MEDIA:
                    tagged += _n(r.get("s"))
            return {"tagged_paid": tagged}, None
        except Exception as exc:  # noqa: BLE001 - then counted from the rows the caller has
            return {}, type(exc).__name__

    def meta():
        try:
            got = dash._rows(f"SELECT COUNT(DISTINCT IF(spend > 0, date, NULL)) AS d, COUNT(1) AS n "
                             f"FROM `{p}.meta_campaigns` WHERE client_slug=@slug AND date BETWEEN @s AND @e",
                             params, token)
            row = (got or [{}])[0] or {}
            if _n(row.get("n")) > 0:
                return {"meta": "recorded", "spend_days": int(_n(row.get("d")))}, None
            return {"meta": "no_rows"}, None
        except Exception as exc:  # noqa: BLE001 - said, never a zero
            return {"meta": "unavailable"}, type(exc).__name__

    def campaigns():
        try:
            got = dash._rows(
                f"WITH names AS (SELECT DISTINCT LOWER(TRIM(x)) AS n FROM `{p}.meta_campaigns`, "
                f"UNNEST([campaign_name, campaign_id]) AS x WHERE client_slug=@slug "
                f"AND date BETWEEN DATE_SUB(@s, INTERVAL {NAME_LOOKBACK_DAYS} DAY) AND @e "
                f"AND x IS NOT NULL AND TRIM(x) != '' LIMIT {NAME_LIMIT}), "
                f"c AS (SELECT LOWER(CONCAT(TRIM(IFNULL(sessionSource, '')), ' / ', TRIM(IFNULL(sessionMedium, '')))) AS pair, "
                f"LOWER(TRIM(IFNULL(sessionCampaignName, ''))) AS cn, SUM(sessions) AS s FROM `{p}.ga4_campaigns` "
                f"WHERE client_slug=@slug AND date BETWEEN @s AND @e GROUP BY pair, cn) "
                f"SELECT pair, SUM(s) AS s, SUM(IF(names.n IS NULL, 0, s)) AS m FROM c LEFT JOIN names ON names.n = c.cn "
                f"GROUP BY pair", params, token)
            sessions, matched = {}, {}
            for r in got or []:
                k = str(r.get("pair") or "")
                sessions[k] = _n(r.get("s"))
                if _n(r.get("m")) > 0:
                    matched[k] = _n(r.get("m"))
            return {"campaign_sessions": sessions, "matched": matched, "campaigns": "read"}, None
        except Exception as exc:  # noqa: BLE001
            return {"campaigns": "unavailable"}, type(exc).__name__

    for key, (part, err) in zip(("traffic", "meta", "campaigns"), together(traffic, meta, campaigns)):
        out.update(part)
        if err:
            out["errors"][key] = err
    return out


def fetch_pairs(dash, slug: str, token: str, start, end) -> list[dict]:
    """GA4's sessions by source / medium and its own channel group."""
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    got = dash._rows(
        f"SELECT IFNULL(sessionSourceMedium, '(not set)') AS sm, IFNULL(sessionDefaultChannelGroup, '(not set)') AS g, "
        f"SUM(sessions) AS s FROM `{p}.ga4_traffic` WHERE client_slug=@slug AND date BETWEEN @s AND @e GROUP BY sm, g",
        [dash._p("slug", slug), dash._p("s", start, "DATE"), dash._p("e", end, "DATE")], token)
    out = []
    for r in got or []:
        src, med = split_pair(r.get("sm"))
        out.append({"source": src, "medium": med, "group": r.get("g") or "(not set)", "sessions": _n(r.get("s"))})
    return out


def context_for(pairs: list[dict], evidence: dict | None) -> dict:
    return context([(r.get("source"), r.get("medium"), r.get("sessions")) for r in pairs or ()], evidence)


# ------------------------------------------------------------------ the panel

def _when(at: str) -> str:
    try:
        d = dt.datetime.fromisoformat(str(at).replace("Z", "+00:00")).date()
        return f"{d:%b} {d.day}, {d.year}"
    except (TypeError, ValueError):
        return str(at)[:10] or "an unrecorded date"


def _evidence_line(ctx: dict) -> str:
    meta = ctx.get("meta")
    if meta == "recorded":
        sd, d = int(ctx.get("spend_days") or 0), int(ctx.get("days") or 0)
        acct = (f"Your connected Meta ad account spent money on {sd} of the {_days(d)} in this window."
                if sd else "Your connected Meta ad account shows no spend in this window.")
    elif meta == "unavailable":
        acct = "Your Meta ad account could not be read just now, so no reason below leans on it."
    else:
        acct = "There is no Meta ad account data for this client in this window, so no reason below leans on it."
    tp = _n(ctx.get("tagged_paid"))
    tags = (f"{_ses(tp)} from Facebook or Instagram arrived tagged with a paid medium."
            if tp else "No session from Facebook or Instagram arrived tagged with a paid medium.")
    return f"{acct} {tags}"


def render_panel(rows: list[dict], ctx: dict, *, editable: bool, action: str = "", revision: int = 0,
                 confirm: dict | None = None, confirm_base: str = "", keep: list | None = None,
                 close_href: str = "", window: str = "",
                 notice: str = "", error: str = "", read_error: str = "") -> str:
    """The "How we group your traffic" panel. A viewer reads every row; a
    person who can edit the client's setup gets a control per row, a
    confirm that restates our reason, and Use ours again on a changed row."""
    close = (f"<a class='btn rg-close' href='{e(close_href, quote=True)}' aria-label='Close how we group your "
             f"traffic'>Close</a>") if close_href else ""
    head = (f"<section class='card rg-panel' id='traffic-grouping' aria-labelledby='rg-title'>"
            f"<div class='rg-head' style='display:flex;align-items:center;gap:12px;flex-wrap:wrap'>"
            f"<h2 id='rg-title' style='margin:0'>{PANEL_TITLE}</h2>"
            f"<span class='muted'>{e(window)}</span><span style='margin-left:auto'>{close}</span></div>")
    intro = ("<p>GA4 reports each visit by its source and medium, the way the link was tagged. We group them so "
             "every Facebook and Instagram variant lands in one place, and each row below says what we put it in "
             "and the evidence it rests on, next to what GA4's own default grouping said. Your change applies to "
             "this client for everyone who views it, on the GA4 tab, in measurement and in revenue by source. "
             "GA4's own values are never changed.</p>"
             f"<p class='muted'>{e(_evidence_line(ctx))} {e(FBCLID_NOTE)}</p>")
    msgs = ""
    if notice:
        msgs += f"<p role='status' class='rg-ok'>{e(notice)}</p>"
    if error:
        msgs += f"<p role='alert' class='err'>{e(error)}</p>"
    if read_error:
        return head + intro + msgs + f"<p class='muted'>{e(read_error)}</p></section>"
    keep_inputs = "".join(f"<input type='hidden' name='{e(k, quote=True)}' value='{e(v, quote=True)}'>"
                          for k, v in (keep or []))
    if confirm:
        msgs += _confirm(confirm, action, revision, confirm_base)
    if not rows:
        return head + intro + msgs + "<p class='muted'>GA4 recorded no sessions in this window.</p></section>"
    body = ""
    for r in rows:
        ours, ov = r["ours"], r["override"]
        ga4 = "; ".join(f"{e(g)} ({v:,.0f})" if len(r["ga4"]) > 1 else e(g)
                        for g, v in sorted(r["ga4"].items(), key=lambda kv: -kv[1]))
        counted = group_label(r["key"])
        if ov:
            # SR-164-9 (policy): the person's email only for people who can
            # change the setup; everyone else sees the account team.
            who = (ov["by"] or "an unrecorded person") if editable else "your account team"
            used = (f"<b>{e(counted)}</b><br><small>Changed by {e(who)} on "
                    f"{e(_when(ov['at']))}. Ours: {e(ours['label'])}</small>")
        else:
            used = f"<b>{e(counted)}</b>"
        ctl = ""
        if editable:
            if ov:
                ctl = (f"<form method='post' action='{e(action, quote=True)}' class='rg-revert'>"
                       f"<input type='hidden' name='revision' value='{revision}'>"
                       f"<input type='hidden' name='source' value='{e(r['source'], quote=True)}'>"
                       f"<input type='hidden' name='medium' value='{e(r['medium'], quote=True)}'>"
                       f"<input type='hidden' name='group' value=''>"
                       f"<button type='submit' class='btn'>Use ours again</button></form>")
            opts = "".join(f"<option value='{k}'>{e(lbl)}</option>" for k, lbl in CHOICES)
            ctl += (f"<form method='get' action='{e(confirm_base.split('?')[0], quote=True)}' class='rg-change'>"
                    f"{keep_inputs}"
                    f"<input type='hidden' name='source' value='{e(r['source'], quote=True)}'>"
                    f"<input type='hidden' name='medium' value='{e(r['medium'], quote=True)}'>"
                    f"<label class='ctl-label'><span class='sr-only'>Change the group for "
                    f"{e(r['source'])} / {e(r['medium'])}</span>"
                    f"<select name='set'><option value=''>Keep {'this' if ov else 'ours'}</option>{opts}</select></label> "
                    f"<button type='submit' class='btn'>Change</button></form>")
        body += (f"<tr data-pair='{e(r['pair'], quote=True)}'{' class=rg-meta' if r['meta'] else ''}>"
                 f"<td><code>{e(r['source'] or '(not set)')} / {e(r['medium'] or '(not set)')}</code></td>"
                 + (f"<td class='p-num'>0 <small class='muted'>no sessions in this window</small></td>"
                    if r.get("outside") else f"<td class='p-num'>{r['sessions']:,.0f}</td>")
                 + f"<td>{used}</td>"
                 f"<td>{e(ours['reason'])}<br><small class='muted rg-basis' data-basis='{e(ours['basis'], quote=True)}'>"
                 f"{e(basis_line(ours))}</small></td>"
                 f"<td>{ga4 or 'not in this window'}</td>"
                 + (f"<td>{ctl}</td>" if editable else "") + "</tr>")
    thead = ("<tr><th>Source / medium, as GA4 reported it</th><th class='p-num'>Sessions</th><th>Counted in</th>"
             "<th>Why</th><th>GA4's own default group</th>" + ("<th>Change</th>" if editable else "") + "</tr>")
    who = ("" if editable else "<p class='muted'>Only people who can edit this client's setup can change a "
                               "group.</p>")
    return (head + intro + msgs + "<div style='overflow-x:auto'><table class='pages rg-table'>"
            f"<thead>{thead}</thead><tbody>{body}</tbody></table></div>{who}</section>")


def _confirm(c: dict, action: str, revision: int, back: str) -> str:
    ours = c["ours"]
    to = c["to"]
    new = group_label(choice_key(to, c["source"])) if to else ours["label"]
    pair = f"{c['source']} / {c['medium']}"
    return (f"<div class='card rg-confirm' role='dialog' aria-labelledby='rg-confirm-title'>"
            f"<h3 id='rg-confirm-title'>Change {e(pair)} to {e(CHOICE_LABEL.get(to, new))}?</h3>"
            f"<p>We put it in <b>{e(ours['label'])}</b> because: {e(ours['reason'])}</p>"
            f"<p class='muted rg-basis'>{e(basis_line(ours))}</p>"
            f"<p>If you change it, these sessions are counted in {e(new)} on our pages for everyone who views this "
            f"client. GA4's own values stay as they are, and you can use ours again at any time.</p>"
            f"<form method='post' action='{e(action, quote=True)}' style='display:inline'>"
            f"<input type='hidden' name='revision' value='{revision}'>"
            f"<input type='hidden' name='source' value='{e(c['source'], quote=True)}'>"
            f"<input type='hidden' name='medium' value='{e(c['medium'], quote=True)}'>"
            f"<input type='hidden' name='group' value='{e(to, quote=True)}'>"
            f"<button type='submit' class='btn primary'>Change it</button></form> "
            f"<a class='btn' href='{e(back, quote=True)}'>Keep ours</a></div>")
