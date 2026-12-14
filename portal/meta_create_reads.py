"""Meta Create campaign, the reads before a plan is prepared (round 397,
decisions Oct 17 2026 section 9, Meta round C1). Read only.

Every function here turns one Meta answer into what the create rules need,
or into a refusal in plain words. Nothing here posts. The calls are made by
the caller's Graph reader (`get(path, params)`), so these rules are tested
on fakes and the routes in round C2 decide when to call them.

What is read, and why:
  * the sign in's permission: the token's granted scopes (debug_token) and
    its tasks on the ad account (user_tasks); meta_manage.create_permission
    decides, and anything unread refuses
  * the ad account: active or not, its currency and the minimum daily budget
    Meta enforces (the create rules refuse when it is unread)
  * the Facebook pages the ad account can promote: the page an ad uses must
    be one of them, so an ad can never run from another client's page
    (review R396-S5)
  * the images the ads use must already be in this ad account, and active
  * a lead form must belong to the chosen page and be active
"""
import re

try:
    from . import meta_manage as M
except ImportError:
    import meta_manage as M

ACCOUNT_FIELDS = "account_status,currency,min_daily_budget,user_tasks"
PAGE_LIMIT = 100
ACTIVE_ACCOUNT = 1   # Meta's account_status for an active ad account
# Currencies Meta counts in whole units (no cents); every other is in
# hundredths. Used only to show amounts in the preview. To confirm against
# Meta's currency list when Create campaign first reads a non USD account.
WHOLE_UNIT = frozenset(("CLP", "COP", "CRC", "HUF", "ISK", "IDR", "JPY", "KRW", "PYG", "TWD", "VND"))

ACCOUNT_UNREAD = "Meta did not return this ad account's settings, so Create campaign is not offered. Nothing was sent."
ACCOUNT_INACTIVE = ("This ad account is not active in Meta (for example disabled or waiting on payment), "
                    "so nothing can be created in it. Check it in Meta Ads Manager.")
PAGES_UNREAD = "Meta did not say which Facebook pages this ad account can use, so nothing was prepared."
PAGE_NOT_ALLOWED = ("The chosen Facebook page is not one this ad account can promote. "
                    "Choose one of the account's pages. Nothing was prepared.")
PAGE_NOT_FOUND_PARTIAL = ("The chosen Facebook page was not in the first %d pages this ad account can promote. "
                          "Nothing was prepared." % PAGE_LIMIT)
IMAGES_UNREAD = "Meta did not return the ad account's images, so nothing was prepared."
IMAGE_MISSING = "An image the ads use is not in this ad account, or is not active. Nothing was prepared."
FORMS_UNREAD = "Meta did not return the page's instant forms, so nothing was prepared."
FORM_MISSING = "An instant form the ads use is not an active form of the chosen page. Nothing was prepared."

_ID = re.compile(r"[0-9]{1,20}")
_HASH = re.compile(r"[0-9a-f]{32}")


class ReadRefused(ValueError):
    """A read came back missing, unreadable or saying no; the message is for the person."""


def _list(v):
    return v if isinstance(v, list) else None


def scopes(debug_body):
    """The token's granted scopes from a debug_token answer, or None."""
    d = debug_body.get("data") if isinstance(debug_body, dict) else None
    if not isinstance(d, dict) or d.get("is_valid") is not True:
        return None
    s = _list(d.get("scopes"))
    return s if s is not None and all(isinstance(x, str) for x in s) else None


def account(body):
    """The ad account read: {'tasks', 'min_daily_budget', 'currency',
    'decimals'} or ReadRefused. Tasks may be None (unread); the permission
    rule then refuses."""
    if not isinstance(body, dict):
        raise ReadRefused(ACCOUNT_UNREAD)
    st = body.get("account_status")
    if isinstance(st, bool) or not isinstance(st, int):
        raise ReadRefused(ACCOUNT_UNREAD)
    if st != ACTIVE_ACCOUNT:
        raise ReadRefused(ACCOUNT_INACTIVE)
    cur = body.get("currency")
    if not isinstance(cur, str) or not re.fullmatch(r"[A-Z]{3}", cur):
        raise ReadRefused(ACCOUNT_UNREAD)
    tasks = body.get("user_tasks")
    if isinstance(tasks, dict):   # some versions wrap edges as {'data': [...]}
        tasks = tasks.get("data")
    tasks = tasks if isinstance(tasks, list) and all(isinstance(t, str) for t in tasks) else None
    mdb = body.get("min_daily_budget")
    mdb = mdb if (isinstance(mdb, int) and not isinstance(mdb, bool) and mdb > 0) or \
        (isinstance(mdb, str) and re.fullmatch(r"[1-9][0-9]{0,14}", mdb)) else None
    return {"tasks": tasks, "min_daily_budget": int(mdb) if mdb is not None else None,
            "currency": cur, "decimals": 0 if cur in WHOLE_UNIT else 2}


def permission(debug_body, account_read):
    """'' when the sign in may create here, else the reason (meta_manage's
    words). account_read is the result of account()."""
    return M.create_permission(account_read.get("tasks") if isinstance(account_read, dict) else None, scopes(debug_body))


def pages(body):
    """(set of page ids the account can promote, partial) or ReadRefused.
    partial is True when Meta said there are more than one page of answers."""
    rows = _list(body.get("data")) if isinstance(body, dict) else None
    if rows is None:
        raise ReadRefused(PAGES_UNREAD)
    ids = set()
    for r in rows:
        i = str((r or {}).get("id") or "") if isinstance(r, dict) else ""
        if not _ID.fullmatch(i):
            raise ReadRefused(PAGES_UNREAD)
        ids.add(i)
    paging = body.get("paging") if isinstance(body.get("paging"), dict) else {}
    return ids, bool(paging.get("next"))


def page_refusal(page_id, page_ids, partial):
    if page_id in page_ids:
        return ""
    return PAGE_NOT_FOUND_PARTIAL if partial else PAGE_NOT_ALLOWED


def images(body):
    """The set of active image hashes in a read of act_<id>/adimages, or ReadRefused."""
    rows = _list(body.get("data")) if isinstance(body, dict) else None
    if rows is None:
        raise ReadRefused(IMAGES_UNREAD)
    out = set()
    for r in rows:
        if not isinstance(r, dict):
            raise ReadRefused(IMAGES_UNREAD)
        h = str(r.get("hash") or "").lower()
        if _HASH.fullmatch(h) and r.get("status") == "ACTIVE":
            out.add(h)
    return out


def forms(body):
    """The set of active instant form ids in a read of <page>/leadgen_forms, or ReadRefused."""
    rows = _list(body.get("data")) if isinstance(body, dict) else None
    if rows is None:
        raise ReadRefused(FORMS_UNREAD)
    out = set()
    for r in rows:
        if not isinstance(r, dict):
            raise ReadRefused(FORMS_UNREAD)
        i = str(r.get("id") or "")
        if _ID.fullmatch(i) and r.get("status") == "ACTIVE":
            out.add(i)
    return out


def used(plan):
    """What a checked plan (meta_create.check) uses: (page id, image hashes,
    lead form ids)."""
    hashes, form_ids = set(), set()
    for ad in plan.get("ads") or []:
        cr = ad.get("creative") or {}
        cta = cr.get("call_to_action")
        spec = cr.get("object_story_spec")
        if isinstance(spec, dict):
            ld = spec.get("link_data") or {}
            hashes.add(ld.get("image_hash"))
            cta = ld.get("call_to_action")
        f = ((cta or {}).get("value") or {}).get("lead_gen_form_id") if isinstance(cta, dict) else None
        if f:
            form_ids.add(f)
    return plan.get("page_id"), hashes, form_ids


def ownership(plan, get):
    """Read and check that the plan's page, images and forms belong here.
    get(path, params) is the caller's Graph reader; any error it raises is
    treated as unread. Returns '' or raises ReadRefused."""
    if not isinstance(plan, dict) or not isinstance(plan.get("account_id"), str) or not _ID.fullmatch(plan["account_id"]):
        raise ReadRefused(ACCOUNT_UNREAD)   # review R397-O3
    acct = "act_" + plan["account_id"]
    page, hashes, form_ids = used(plan)
    if not isinstance(page, str) or not _ID.fullmatch(page):
        raise ReadRefused(PAGE_NOT_ALLOWED)

    def read(path, params, unread):
        try:
            return get(path, params)
        except Exception:   # a failed or refused read is unread, never a pass
            raise ReadRefused(unread) from None

    ids, partial = pages(read(acct + "/promote_pages", {"fields": "id", "limit": PAGE_LIMIT}, PAGES_UNREAD))
    why = page_refusal(page, ids, partial)
    if why:
        raise ReadRefused(why)
    if hashes:
        found = images(read(acct + "/adimages", {"hashes": sorted(hashes), "fields": "hash,status"}, IMAGES_UNREAD))
        if not hashes <= found:
            raise ReadRefused(IMAGE_MISSING)
    if form_ids:
        found = forms(read(page + "/leadgen_forms", {"fields": "id,status", "limit": PAGE_LIMIT}, FORMS_UNREAD))
        if not form_ids <= found:
            raise ReadRefused(FORM_MISSING)   # past the first 100 forms also lands here (review R397-O2, noted)
    return ""


def context(get, debug, account_id):
    """What the Create campaign page needs before anything is chosen:
    {'permission': '' or the reason, 'min_daily_budget', 'currency',
    'decimals'} or ReadRefused. debug() returns the debug_token answer for
    the client's own token; any error is unread."""
    if not isinstance(account_id, str) or not _ID.fullmatch(account_id):
        raise ReadRefused(ACCOUNT_UNREAD)
    try:
        a = account(get("act_" + account_id, {"fields": ACCOUNT_FIELDS}))
    except ReadRefused:
        raise
    except Exception:
        raise ReadRefused(ACCOUNT_UNREAD) from None
    try:
        d = debug()
    except Exception:
        d = None
    return {"permission": permission(d, a), "min_daily_budget": a["min_daily_budget"],
            "currency": a["currency"], "decimals": a["decimals"]}
