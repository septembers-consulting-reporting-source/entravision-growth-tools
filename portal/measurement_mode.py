"""Round 410 (section 8 round 1, decisions Oct 18 2026 section 6): what a
result is for a client, "Revenue" or "Leads".

Stored on the client record as `measurement_mode`, an id from IDS, or ""
when the client never chose. The client's own choice always wins. The
vertical's lean and the agency default only pre-select a suggestion in the
field; nothing here ever sets or switches a saved mode. A client whose mode
was never chosen reads as Revenue (`effective`), so every existing client is
unchanged. Standard library only.
"""
import html as _html

REVENUE = "revenue"
LEADS = "leads"
IDS = (REVENUE, LEADS)
LABEL = {REVENUE: "Revenue", LEADS: "Leads"}
NOT_SET = "Mode not set"
CHOICES = [("", "Not set")] + [(i, LABEL[i]) for i in IDS]
FIELD_LABEL = "Measurement mode (optional)"

# Survey section 3 and Jefe's answer 3: verticals that lean one way. Others
# are neutral. A lean only pre-selects the suggestion; it never saves.
VERTICAL_LEAN = {
    "local_services": LEADS, "home_services": LEADS, "legal": LEADS, "healthcare": LEADS,
    "automotive": LEADS, "real_estate": LEADS, "ecommerce": REVENUE,
}

# The agency's own answer at signup (trial.GOAL, stored as org.onboarding.goal).
AGENCY_GOAL_LEAN = {"Lead generation": LEADS, "Ecommerce outcomes": REVENUE}


def clean(value):
    """An id from the list, "" for not set, or None for anything else (keep what was saved)."""
    v = str(value if value is not None else "").strip()
    if v == "":
        return ""
    return v if v in LABEL else None


def stored(value) -> str:
    """The saved value as an id, or "" when it is missing or not on the list."""
    return clean(value) or ""


def effective(value) -> str:
    """The mode the reports use: the saved choice, or Revenue when never chosen."""
    return stored(value) or REVENUE


def revenue_shown(client) -> bool:
    """Round 425 (section 8 round 8, the Brain): whether revenue views show
    for this client. A Revenue client (or one that never chose) always shows
    them. A Leads client shows them only as decided Oct 18 2026 (answer 6):
    when revenue is really tracked (`leads_revenue_source`, a CRM value
    column or Shopify, set by the host) and the client did not hide it
    (`leads_hide_revenue`). Anything missing or not exactly True hides."""
    c = client if isinstance(client, dict) else {}
    if effective(c.get("measurement_mode")) != LEADS:
        return True
    return c.get("leads_hide_revenue") is not True and c.get("leads_revenue_source") is True


def label(value) -> str:
    v = stored(value)
    return LABEL[v] if v else NOT_SET


def on_create(value) -> str:
    """The mode a new client starts with: an id from the list, or "" (not set)."""
    return clean(value) or ""


def agency_default(org) -> str:
    """The agency's default from its signup answer, or "" when it has none."""
    goal = (((org or {}).get("onboarding") or {}).get("goal")) if isinstance(org, dict) else None
    return AGENCY_GOAL_LEAN.get(str(goal or ""), "")


def suggest(vertical="", org=None):
    """(mode, why) to pre-select in the field, or ("", "") when nothing leans.

    The vertical's lean comes first, then the agency default. This is only a
    suggestion; the caller never saves it."""
    v = str(vertical or "").strip()
    if v in VERTICAL_LEAN:
        return VERTICAL_LEAN[v], "from the vertical"
    a = agency_default(org)
    if a:
        return a, "from the agency default"
    return "", ""


def options_html(selected: str = "") -> str:
    sel = stored(selected)
    return "".join(
        f"<option value='{_html.escape(v, quote=True)}'{' selected' if v == sel else ''}>{_html.escape(t)}</option>"
        for v, t in CHOICES)


def field_html(id_: str, suggested: str = "", label_text: str = FIELD_LABEL) -> str:
    """The optional select every new client form carries. `suggested` (an id)
    is pre-selected; the person can change it or pick Not set."""
    i = _html.escape(str(id_), quote=True)
    return (f"<label class='vert-fld mode-fld' for='{i}'><span>{_html.escape(label_text)}</span>"
            f"<select id='{i}' name='measurement_mode'>{options_html(suggested)}</select></label>")


# Round 487 (queue H8, owner): a view switch on the Overview. The query
# parameter `view` picks Leads or Ecommerce for this one render; the saved
# mode stays the default and nothing here ever writes it. Ecommerce is the
# Revenue mode under its Overview name.
VIEW_PARAM = "view"
# Round 490 (Jefe, Oct 22: "Let's do revenue"): the switch says Revenue, the
# same name Settings uses. `view=ecommerce` links made by round 487 still work.
VIEWS = (("leads", LEADS, "Leads"), ("revenue", REVENUE, "Revenue"))
_VIEW_MODE = {**{v: m for v, m, _t in VIEWS}, "ecommerce": REVENUE}


def view_allowed(client, mode) -> bool:
    """Whether the Overview may show `mode` for this client. A Leads client
    who hid revenue (`leads_hide_revenue`) keeps it hidden: the Ecommerce
    view, which reads revenue, is not offered."""
    c = client if isinstance(client, dict) else {}
    # Review T487-4: the same rule as the Overview's own Leads revenue card (leads_hide_revenue only).
    if mode == REVENUE and effective(c.get("measurement_mode")) == LEADS:
        return c.get("leads_hide_revenue") is not True
    return mode in IDS


def view_mode(value, client) -> str:
    """The mode this Overview render uses: the `view` value when it names a
    view the client may see, else the saved effective mode."""
    c = client if isinstance(client, dict) else {}
    saved = effective(c.get("measurement_mode"))
    m = _VIEW_MODE.get(str(value if value is not None else "").strip().lower()[:20])
    return m if m and view_allowed(c, m) else saved


def view_switch_html(path, pairs, active, client) -> str:
    """The Leads | Revenue switch: two GET links that keep every other
    query parameter (`pairs`, a list of (name, value)) and set `view`,
    on `path`. The active one carries aria-current. Empty when only one
    view is allowed."""
    import urllib.parse as _up
    c = client if isinstance(client, dict) else {}
    if not all(view_allowed(c, m) for _v, m, _t in VIEWS):
        return ""
    keep = [(k, v) for k, v in (pairs or []) if k != VIEW_PARAM]
    links = ""
    for v, m, t in VIEWS:
        href = f"{path}?" + _up.urlencode(keep + [(VIEW_PARAM, v)])
        cur = " class='ov-view-opt on' aria-current='true'" if m == active else " class='ov-view-opt'"
        links += f"<a{cur} href='{_html.escape(href, quote=True)}'>{t}</a>"
    return f"<nav class='ov-view' aria-label='Overview view'>{links}</nav>"
