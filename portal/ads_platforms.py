"""The ad platform workspace's shape, once for every platform (round 139).

Jefe, Sep 28 2026, from Adalysis: "build this for Google Ads when I connect
Microsoft Ads it will be the same layout". The layout is one account menu down
the left of the platform's pages (Overview, Audit, Performance, Budgets,
Quality score, then the work areas) and the page to its right. Nothing here
reads an account: a platform is a label, a mark, how a client names its
account, and which menu entries it has today. Microsoft Ads has the same four
account pages as Google Ads and says it is not connected until a connector
exists; its entries appear the day one does.

Pure functions. The routes (ads_routes.py) and the existing Google Ads pages
(app.py) call menu() and frame(); nothing here decides who may open what.
"""
from __future__ import annotations

import html
import re
import urllib.parse

e = html.escape

PLATFORMS = {
    "gads": {"label": "Google Ads", "mark": "G", "account": "account", "short": "Google"},
    "msads": {"label": "Microsoft Ads", "mark": "M", "account": "account", "short": "Microsoft"},
    # Round 330 (Meta 1b, slice 1): Meta joins the account menu as the social
    # family. Its mark is S, for social (platform_registry.SISTERS): a plain
    # letter like G and M, never Meta's own logo, and not M, which is
    # Microsoft's.
    "meta": {"label": "Meta Ads", "mark": "S", "account": "ad account", "short": "Meta"},
    # Round 537 (TikTok round D1): a plain letter, like G, M and S.
    "tiktok": {"label": "TikTok Ads", "mark": "T", "account": "advertiser", "short": "TikTok"},
}
ORDER = ("gads", "msads", "meta")
# The platforms with this workspace's own account pages (Audit, Search terms,
# Budgets, Quality score) and their routes. Meta's Overview is the Meta tab's
# own content in this menu's frame (app.ads_meta_overview), for now.
# Round 358 (Meta 4d): Meta's Audit is live for the agency; its other account
# pages (Search terms, Budgets, Quality score) stay Google and Microsoft's.
AUDITED = ("gads", "msads", "meta")

# (key, label, group, platforms). The group is the small heading above an
# entry; "" is the first block, which has none.
MENU = (
    ("overview", "Overview", "", ("gads", "msads", "meta", "tiktok")),   # tiktok: round 537, the agency's
    ("audit", "Audit", "", ("gads", "msads", "meta")),   # meta: round 358, the agency's
    ("terms", "Search terms", "", ("gads", "msads")),
    ("performance", "Performance", "Results", ("gads", "msads", "meta", "tiktok")),   # meta: round 332; tiktok: 538
    # Round 338 (Meta 3, slice 1): Meta's creative pages, the agency's.
    ("creative", "Creative review", "Creative", ("meta", "tiktok")),   # tiktok: round 540, the agency's
    ("placements", "Audiences and placements", "Creative", ("meta",)),
    # Round 342 (Meta 3): the pixels and their events, the agency's.
    ("pixel", "Pixel and events", "Creative", ("meta",)),
    ("budgets", "Budgets", "Results", ("gads", "msads")),
    ("quality", "Quality score", "Results", ("gads", "msads")),
    ("optimize", "Optimization", "Work", ("gads", "meta")),   # meta: round 365
    ("manage", "Manage campaign", "Work", ("gads", "msads", "meta")),   # msads: round 226, read only
    ("studio", "Create campaign", "Work", ("gads", "meta")),   # meta: round 401, owners and admins create
)
PAGES = ("overview", "audit", "terms", "budgets", "quality")

# Small line icons, drawn with the text color so both themes carry them.
_ICON = {
    "overview": "<rect x='2' y='2' width='5' height='5' rx='1'/><rect x='9' y='2' width='5' height='5' rx='1'/>"
                "<rect x='2' y='9' width='5' height='5' rx='1'/><rect x='9' y='9' width='5' height='5' rx='1'/>",
    "audit": "<rect x='3' y='2.5' width='10' height='12' rx='1.5'/><path d='M6 2.5h4v2H6z'/>"
             "<path d='M5.5 9.5l2 2 3.5-4'/>",
    "terms": "<circle cx='7' cy='7' r='4'/><path d='M10 10l3.5 3.5'/>",
    "performance": "<path d='M2 12l4-4 3 3 5-6'/><path d='M10 5h4v4'/>",
    "budgets": "<rect x='2' y='4' width='12' height='9' rx='1.5'/><path d='M2 7h12'/><circle cx='11' cy='10' r='1'/>",
    "quality": "<path d='M2.5 12a5.5 5.5 0 1 1 11 0'/><path d='M8 12l2.5-3.5'/>",
    "optimize": "<path d='M8 2v3M8 11v3M2 8h3M11 8h3'/><path d='M4 4l1.5 1.5M10.5 10.5L12 12M12 4l-1.5 1.5M5.5 10.5L4 12'/>",
    "manage": "<path d='M3 4h10M3 8h10M3 12h10'/><circle cx='6' cy='4' r='1.3'/><circle cx='10' cy='8' r='1.3'/>"
              "<circle cx='5' cy='12' r='1.3'/>",
    "studio": "<path d='M8 3v10M3 8h10'/>",
    # Round 338: a picture frame, and a target.
    "creative": "<rect x='2' y='3' width='12' height='10' rx='1.5'/><path d='M2.5 11l3.5-3.5 3 3 2-2 2.5 2.5'/>"
                "<circle cx='10.5' cy='6' r='1'/>",
    "placements": "<circle cx='8' cy='8' r='5.5'/><circle cx='8' cy='8' r='2.5'/><path d='M8 1v2M8 13v2M1 8h2M13 8h2'/>",
    # Round 342: a pulse.
    "pixel": "<path d='M1.5 8h3l1.5-4 3 8 1.5-4h4'/>",
}
_ICON["create"] = _ICON["studio"]
# Round 248: GA4's areas.
_ICON.update({
    "acquisition": "<path d='M2 4h12l-4.5 5v4l-3 1.5V9z'/>",
    "audience": "<circle cx='6' cy='6' r='2.5'/><path d='M1.5 13.5a4.5 4.5 0 0 1 9 0'/><path d='M11 4a2 2 0 1 1 0 4M12.5 13.5a3.5 3.5 0 0 0-1.5-3'/>",
    "timing": "<circle cx='8' cy='8' r='6'/><path d='M8 4.5V8l2.5 1.5'/>",
    "funnel": "<path d='M2 3h12M4 7h8M6 11h4'/>",
    "pages": "<path d='M4 2h6l3 3v9H4z'/><path d='M10 2v3h3'/>",
    "products": "<path d='M2.5 5L8 2l5.5 3v6L8 14l-5.5-3z'/><path d='M2.5 5L8 8l5.5-3M8 8v6'/>",
    # Round 252: Key events, a flag on its pole.
    "keyevents": "<path d='M4 14V2.5'/><path d='M4 3h8l-2 3 2 3H4'/>",
})


def icon(key: str) -> str:
    body = _ICON.get(key, "")
    return (f"<svg class='axnav-ico' viewBox='0 0 16 16' width='16' height='16' aria-hidden='true' focusable='false' "
            f"fill='none' stroke='currentColor' stroke-width='1.4' stroke-linecap='round' stroke-linejoin='round'>"
            f"{body}</svg>")


def label(platform: str) -> str:
    return PLATFORMS.get(platform, {}).get("label", platform)


def account_id(platform: str, client: dict | None) -> str:
    """The account a client reads on this platform, as the platform shows
    it (Google's 123-456-7890), or "" when none is recorded."""
    c = client or {}
    if platform == "gads":
        raw = c.get("gads_customer_id") or ((c.get("gads") or {}).get("customer_id") if isinstance(c.get("gads"), dict)
                                            else "")
        digits = re.sub(r"\D", "", str(raw or ""))
        return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}" if len(digits) == 10 else digits
    if platform == "msads":
        # Round 149: the msads block the connect flow writes (raw document or
        # its flat keys), and still the older `microsoft` block. The id read
        # is the numeric AccountId; the Number Microsoft shows is
        # account_number() below.
        block = c.get("msads") if isinstance(c.get("msads"), dict) else {}
        old = c.get("microsoft") if isinstance(c.get("microsoft"), dict) else {}
        return re.sub(r"[^0-9A-Za-z]", "", str(c.get("msads_account_id") or block.get("account_id")
                                               or old.get("account_id") or ""))
    if platform == "meta":
        return str(c.get("meta_ad_account_id") or "").strip()
    if platform == "tiktok":
        # Round 537: the advertiser picked from the agency's sign in list.
        return re.sub(r"[^0-9]", "", str(c.get("tiktok_advertiser_id") or ""))
    return ""


def account_number(client: dict | None) -> str:
    """The account Number Microsoft shows people (display only; every call
    uses the numeric AccountId), or "" when none is recorded."""
    c = client or {}
    block = c.get("msads") if isinstance(c.get("msads"), dict) else {}
    return str(c.get("msads_account_number") or block.get("account_number") or "").strip()


def connected(platform: str, client: dict | None) -> bool:
    """A recorded account, live: on Microsoft Ads (round 149) an account on
    file whose connection is enabled and not marked never connected or
    revoked. The older `microsoft` block, written before a connector existed,
    counts by its account alone."""
    c = client or {}
    if platform == "msads":
        if not account_id(platform, c):
            return False
        block = c.get("msads") if isinstance(c.get("msads"), dict) else None
        if block is None and "msads_account_id" not in c:
            return True   # the older block: an account recorded is all it ever said
        enabled = c.get("msads_enabled") if block is None else block.get("enabled")
        status = c.get("msads_status") if block is None else block.get("status")
        if str(status or "").strip() in ("never_connected", "revoked"):
            return False
        return str(enabled or "").strip().lower() not in ("", "false", "0", "no", "none")
    if platform == "tiktok":
        # Round 537: the nightly read's own rule (registry.for_platform):
        # turned on, an advertiser, and read through the client's own agency.
        return (str(c.get("tiktok_enabled") or "").strip().lower() in ("true", "1", "yes")
                and bool(account_id(platform, c)) and bool(str(c.get("tiktok_agency_org") or "").strip()))
    return bool(account_id(platform, c))


def href(platform: str, page: str, slug: str, key: str = "") -> str:
    """Where a menu entry goes. Performance and the work areas are the pages
    that already exist; the account pages are this workspace's."""
    s = urllib.parse.quote(str(slug or ""), safe="")
    k = f"k={urllib.parse.quote(key)}" if key else ""
    if page == "performance" and platform == "tiktok":
        # Round 538 (TikTok round D2): TikTok's Performance, the agency's.
        return f"/c/{s}/ads/tiktok/performance" + (f"?{k}" if k else "")
    if page == "creative" and platform == "tiktok":
        # Round 540 (TikTok round E2): fatigue, hook and hold, the agency's.
        return f"/c/{s}/ads/tiktok/creative" + (f"?{k}" if k else "")
    if page == "performance" and platform == "meta":
        # Round 332 (Meta 1c): Meta's Performance is its own page in the menu.
        return f"/c/{s}/ads/meta/performance" + (f"?{k}" if k else "")
    if page == "performance":
        # Round 178: each platform's own performance tab (Microsoft's is tab=msads).
        tab = platform if platform in PLATFORMS else "gads"
        return f"/c/{s}?" + (k + "&" if k else "") + f"tab={tab}"
    if page in ("creative", "placements", "pixel", "optimize") and platform == "meta":
        # Round 338 (Meta 3, slice 1): Meta's creative pages; round 365 its Optimization.
        return f"/c/{s}/ads/meta/{page}" + (f"?{k}" if k else "")
    if page == "manage" and platform == "msads":
        # Round 226: Microsoft's Manage campaign is the workspace's own read only page.
        return f"/c/{s}/ads/msads/manage" + (f"?{k}" if k else "")
    if page == "manage" and platform == "meta":
        # Round 330: Meta's Manage campaign is its own page (round 174).
        return f"/c/{s}/meta/manage" + (f"?{k}" if k else "")
    if page == "studio" and platform == "meta":
        # Round 401 (Meta round E): Meta's Create campaign page.
        return f"/c/{s}/meta/create" + (f"?{k}" if k else "")
    if page in ("optimize", "manage", "studio"):
        return f"/c/{s}/{page}"
    tail = "" if page == "overview" else "/" + page
    return f"/c/{s}/ads/{platform}{tail}" + (f"?{k}" if k else "")


# Round 246 (Jefe, Option 1: one menu for the client view, menu_spec.md). The
# platform's pages sit in the rail itself, grouped by the step of the loop they
# serve, on one vertical line with the step's number, in this order:
#   Read: Overview, Performance, Search terms, Quality score
#   Decide: Audit, Optimization
#   Act: Budgets, Manage campaign, Create campaign
#   Measure: Changes and results, only once that page exists. It does not
#   exist yet, so no page maps to Measure and the group is not drawn. A group
#   with no page is never drawn; step numbers follow the groups shown.
STEPS = (("read", "Read"), ("decide", "Decide"), ("act", "Act"), ("measure", "Measure"))
STEP_OF = {"overview": "read", "performance": "read", "terms": "read", "quality": "read",
           "creative": "read", "placements": "read", "pixel": "read",   # rounds 338, 342
           "audit": "decide", "optimize": "decide",
           "budgets": "act", "manage": "act", "studio": "act", "create": "act",
           # Round 248: GA4. Read: Overview, Key events (once that page
           # exists), Acquisition, Audience & location, Timing. Decide:
           # Funnel & actions, Landing pages, Products.
           "keyevents": "read", "acquisition": "read", "audience": "read", "timing": "read",
           "funnel": "decide", "pages": "decide", "products": "decide"}
PLACE = ("overview", "performance", "creative", "placements", "pixel", "terms", "quality", "keyevents", "acquisition", "audience", "timing",
         "audit", "optimize", "funnel", "pages", "products", "budgets", "manage", "studio", "create")
# Platforms the registry knows that have no account pages here (GA4; Meta
# until round 330, which moved it to PLATFORMS).
OTHER_HEADS = {"ga4": {"label": "GA4", "mark": "GA"}}
# The registry's section names in this menu's words (create is Create campaign, "studio").
_PR_KEY = {"create": "studio"}
START, END = "<!--axnav-->", "<!--/axnav-->"


def _registry():
    try:
        import platform_registry as PR
    except ImportError:  # pragma: no cover
        from portal import platform_registry as PR
    return PR


def entries(platform: str, slug: str, key: str = "", *, agency: bool = True) -> list:
    """[(key, label, href, built)] for a platform's menu, every URL as it was.

    The agency's people get the account pages (MENU) and, from the platform
    registry, each section still coming. Anyone else who works the client gets
    the platform's own tab and the registry's sections open to them, the same
    doors the rail's plus list gave them before round 246."""
    PR = _registry()
    out, seen = [], set()
    if platform in PLATFORMS and agency:
        for k, text, _grp, where in MENU:
            if platform in where:
                out.append((k, text, href(platform, k, slug, key), True))
                seen.add(k)
    elif platform in ("gads", "msads") and any(k == "performance" and platform in where for k, _t, _g, where in MENU):
        # Round 332: Meta's Performance is the agency's page; everyone else
        # keeps Meta's Overview (the tab) as their door, as before.
        out.append(("performance", "Performance", href(platform, "performance", slug, key), True))
        seen.add("performance")
    for sec, text, url, _tab, built in PR.entries(platform, slug, agency=agency):
        k = _PR_KEY.get(sec, sec)
        if k in seen or (k == "overview" and "performance" in seen and platform in PLATFORMS):
            continue
        out.append((k, text, url, built))
        seen.add(k)
    return out


def menu(platform: str, slug: str, current: str, *, key: str = "", client: dict | None = None,
         agency: bool = True, omit=(), counts: dict | None = None, hrefs: dict | None = None) -> str:
    """The platform's menu: its pages by loop step, the current one marked.
    Round 246: drawn inside the client rail (workspace.navigation), never as
    a second panel beside it. Round 247: the platform's name and the other
    platforms are the rail's platform switcher (workspace.switcher), so the
    menu draws neither its head nor a foot of platform links."""
    plat = PLATFORMS.get(platform) or OTHER_HEADS.get(platform) or PLATFORMS["gads"]
    # Round 248: `omit` drops a page the client does not have (GA4's
    # Products for a property that records none); `counts` puts a number the
    # page itself computed beside an entry, only when it is above zero.
    # `hrefs` gives an entry the page's own address for it (GA4's area row,
    # which keeps the date range and filters); the registry's is the fallback.
    hrefs = {k: v for k, v in (hrefs or {}).items() if isinstance(v, str) and v.startswith(("/c/", "?"))}
    items = [(k, t, hrefs.get(k, u), b) for k, t, u, b in entries(platform, slug, key, agency=agency)
             if k not in set(omit or ())]
    counts = counts or {}
    steps = []
    n = 0
    for step, word in STEPS:
        mine = sorted((it for it in items if STEP_OF.get(it[0]) == step),
                      key=lambda it: PLACE.index(it[0]) if it[0] in PLACE else len(PLACE))
        if not mine:
            continue
        n += 1
        links = []
        for k, text, url, built in mine:
            if built:
                on = k == current
                links.append(f"<a href='{e(url, quote=True)}' data-axnav-item='{k}'"
                             + (" class='on' aria-current='page'" if on else "")
                             + f" title='{e(text, quote=True)}'>{icon(k)}<span class='axnav-text'>{e(text)}</span>"
                             + _count(counts.get(k)) + "</a>")
            else:
                links.append(f"<a href='{e(url, quote=True)}' data-axnav-coming='{k}' class='axnav-coming'"
                             f" title='Coming: open to see what it will do'>{icon(k)}"
                             f"<span class='axnav-text'>{e(text)} <small>soon</small></span></a>")
        steps.append(f"<div class='axnav-step' data-step='{step}'><p class='axnav-group'>"
                     f"<span class='axnav-num' aria-hidden='true'>{n}</span>{e(word)}</p>"
                     f"<div class='axnav-line'>{''.join(links)}</div></div>")
    return (START + f"<div class='axnav' role='group' aria-label='{e(plat['label'], quote=True)}' data-axnav "
            f"data-platform='{e(platform)}'>"
            + "".join(steps)
            + "</div>" + END)


def _count(n) -> str:
    """A follow up count beside an entry: a whole number above zero, else
    nothing (never a zero, never a guess)."""
    if isinstance(n, bool) or not isinstance(n, int) or n <= 0:
        return ""
    words = f"{n} follow up{'' if n == 1 else 's'} need{'s' if n == 1 else ''} a decision"
    return (f"<span class='axnav-count' data-axnav-count title='{words}' aria-hidden='true'>{n}</span>"
            f"<span class='sr-only'>, {words}</span>")


def lift(body: str) -> tuple:
    """(body without its platform menu, the menu, its platform). Round 246:
    the page's menu moves into the rail; "" when the page has none."""
    i = (body or "").find(START)
    if i < 0:
        return body, "", ""
    j = body.find(END, i)
    if j < 0:
        return body, "", ""
    j += len(END)
    found = re.search(r"data-axnav data-platform='([a-z0-9]+)'", body[i:j])
    return body[:i] + body[j:], body[i:j], (found.group(1) if found else "")


def frame(menu_html: str, main_html: str, *, gx: bool = True, platform: str = "gads") -> str:
    """The page in the platform's frame. `gx` gives the page column the
    account pages' styles (.gx); Manage and Create campaign carry their own.
    Round 246: the menu is lifted into the rail by the page shell (lift()),
    so the frame is one column."""
    return (f"<div class='axw' data-axw data-platform='{e(platform)}'>{menu_html}"
            f"<div class='axw-main{' gx' if gx else ''}'>{main_html}</div></div>")


def head(platform: str, title: str, client_name: str, account: str, actions: str = "") -> str:
    """The page head: the platform's mark, the page's name, whose account."""
    plat = PLATFORMS.get(platform) or PLATFORMS["gads"]
    sub = f"{e(client_name)} &middot; {e(plat['label'])}" + (f" account <b>{e(account)}</b>" if account else "")
    return (f"<div class='page-head'><div class='page-title'><span class='g axw-g-{e(platform)}' aria-hidden='true'>"
            f"{e(plat['mark'])}</span><div><h1>{e(title)}</h1><p>{sub}</p></div></div>"
            f"<div class='actions'>{actions}</div></div>")
