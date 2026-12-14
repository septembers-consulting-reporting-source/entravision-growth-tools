"""Manage Campaign reads: round 50 (Jefe), rebuilt to the real spec.

One picker, nine doors: Account audit, Review queue, Campaign view, Ad group
view, Keywords, Search Terms, Assets, Audience, Negative keyword lists. The
audit and the queue are the studio's existing views; everything else is a
live account read served by this module through one registry, so every view
gets the same honest engine: real rows or a named reason the read failed,
never an empty table standing in for one, and never an invented number.

The drill-down is the spec's spine: a campaign row opens that campaign's ad
groups, an ad group row opens its keywords, a keyword's checkbox opens the
search terms that matched that exact keyword. Each hop is a validated numeric
scope on the next query, never string interpolation of anything typed.

Columns are the operator's: each view offers its available columns, the
chosen set and its order are what the table shows, and a saved order is kept
per view per person (the host stores it; this module only validates it). The
lead identity column is always shown first so a row can never become
anonymous by unchecking its name.

Honesty notes that are not decoration:
  * Cost-shaped metrics (cost, average CPC, cost per conversion) convert
    from micros; the *_value metrics are already plain currency doubles and
    are passed through untouched.
  * A metric Google did not return is None and renders as a dash, never 0.
  * GA4 engagement (sessions, bounce rate, session duration) is NOT carried
    by the Google Ads keyword report. The Keywords column box says so instead
    of offering columns that would have to be invented.
  * Negative keyword lists are shared sets: name, member count and how many
    campaigns reference them. No metrics exist for a list, so none are shown.
"""

# ------------------------------------------------------------- shared pieces

# 2026-09-14, from the audit: five ranges, and none of them was yesterday.
# Yesterday is the single most common question in a paid media day, and a 90
# day window is what a seasonality argument needs. These are Google's own
# enum values, so nothing here computes a date; the account's own time zone
# decides what "today" means and Google applies it.
#
# TODAY is included knowing it is a partial day. The workspace labels it as
# one, because a partial day compared against whole ones is the easiest way
# to read a fall that is not there.
#
# Round 146: LAST_90_DAYS is not one of them. Google's DURING accepts TODAY,
# YESTERDAY, LAST_7_DAYS, LAST_14_DAYS, LAST_30_DAYS, the week and month
# ranges and LAST_BUSINESS_WEEK, and nothing longer (checked against Google's
# date range documentation; optimization_jobs.py says the same), so "Last 90
# days" on this table asked Google for a range it refuses. Every range the one
# date control offers that Google has no word for (Last 28 days, Last 90
# days, This month through yesterday, a range of your own) is now an explicit
# window, "<from>..<to>" on the account's own date, read with BETWEEN.
DATE_RANGES = {
    "TODAY", "YESTERDAY", "LAST_7_DAYS", "LAST_14_DAYS", "LAST_30_DAYS",
    "THIS_WEEK_SUN_TODAY", "LAST_WEEK_SUN_SAT",
    "THIS_MONTH", "LAST_MONTH",
}
_EXPLICIT = __import__("re").compile(r"^(\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2})$")
# The one date control's presets that Google names itself; the others are
# explicit windows (resolve_range).
NATIVE = {"today": "TODAY", "yesterday": "YESTERDAY", "7": "LAST_7_DAYS", "14": "LAST_14_DAYS",
          "30": "LAST_30_DAYS", "last_month": "LAST_MONTH"}
CONTROL_PRESETS = ("today", "yesterday", "7", "14", "28", "30", "90", "this_month", "last_month")


# The longest window this table reads: a range of your own is at most this
# long (resolve_range), and a window sent back for the next page is held to
# the same length, so a crafted one never asks Google for decades.
MAX_WINDOW_DAYS = 1100


def explicit_window(date_range):
    """(start, end) dates for an explicit "<from>..<to>" window, or None."""
    import datetime as _dt
    m = _EXPLICIT.match(str(date_range or ""))
    if not m:
        return None
    try:
        a, b = _dt.date.fromisoformat(m.group(1)), _dt.date.fromisoformat(m.group(2))
    except ValueError:
        return None
    return (a, b) if a <= b and (b - a).days < MAX_WINDOW_DAYS else None


def date_clause(date_range):
    """The WHERE predicate on segments.date for a range this table takes."""
    window = explicit_window(date_range)
    if window:
        return f"segments.date BETWEEN '{window[0].isoformat()}' AND '{window[1].isoformat()}'"
    if date_range not in DATE_RANGES:
        raise ManageError(f"Unsupported date range {date_range!r}.")
    return f"segments.date DURING {date_range}"


def resolve_range(choice, account_today, start="", end=""):
    """What build_query takes, from what the page asked for: one of the date
    control's presets (or a range of your own, "custom" with start and end),
    or one of Google's names from before round 146. Google's own name where
    it has one, else an explicit window on the account's date.
    `account_today()` is called only when a window has to be dated."""
    import datetime as _dt
    try:
        import date_control as _dc
    except ImportError:  # pragma: no cover
        from portal import date_control as _dc
    choice = str(choice or "")
    if choice in NATIVE:
        return NATIVE[choice]
    if choice in DATE_RANGES:
        return choice
    if explicit_window(choice):
        return choice
    if choice == "custom":
        today = _dt.date.fromisoformat(str(account_today()))
        got = _dc.custom_window(start, end, today + _dt.timedelta(days=1), max_days=MAX_WINDOW_DAYS)
        if got is None:
            raise ManageError("Choose a range of real dates, the first no later than the second, "
                              "ending no later than today in the account's timezone.")
        return f"{got[0].isoformat()}..{got[1].isoformat()}"
    if choice == "LAST_90_DAYS":  # saved before round 146
        choice = "90"
    if choice in ("28", "90", "this_month"):
        got = _dc.preset_window(choice, _dt.date.fromisoformat(str(account_today())))
        return f"{got[0].isoformat()}..{got[1].isoformat()}"
    raise ManageError(f"Unsupported date range {choice!r}.")

# Round 109 (Jefe): "↑ 25.6% vs prior under cost/result ... make it so
# Google has that" for every metric column. Google's named ranges end
# yesterday (LAST_N_DAYS never includes today), so the window before one is
# the same number of finished days ending the day before it starts. The
# partial ranges have no finished window to compare and are refused with the
# reason, never compared against whole days.
PARTIAL_RANGES = ("TODAY", "THIS_WEEK_SUN_TODAY", "THIS_MONTH")


def comparison_windows(date_range, account_today):
    """(current 'a..b', previous 'a..b', equal_length) for a named range, on
    the account's own date. Raises ManageError with the reason when there is
    no finished window to compare."""
    import datetime as _dt
    try:
        today = _dt.date.fromisoformat(str(account_today))
    except (TypeError, ValueError):
        raise ManageError("The account did not report its own date, so the "
                          "window before this one cannot be chosen.") from None
    window = explicit_window(date_range)
    if window:
        # Round 146: an explicit window is compared with the same number of
        # days immediately before it.
        start, end = window
        n = (end - start).days + 1
        prev_end = start - _dt.timedelta(days=1)
        prev_start = prev_end - _dt.timedelta(days=n - 1)
        if end >= today:
            raise ManageError("Today is still filling, so it is not compared with finished days. "
                              "Choose a completed range to see the change.")
        return (f"{start.isoformat()}..{end.isoformat()}",
                f"{prev_start.isoformat()}..{prev_end.isoformat()}", True)
    chosen = str(date_range or "").upper()
    if chosen in PARTIAL_RANGES:
        raise ManageError(f"{chosen.replace('_', ' ').capitalize()} is still "
                          "filling, so it is not compared with finished days. "
                          "Choose a completed range to see the change.")
    days = {"YESTERDAY": 1, "LAST_7_DAYS": 7, "LAST_14_DAYS": 14,
            "LAST_30_DAYS": 30, "LAST_90_DAYS": 90}.get(chosen)
    one = _dt.timedelta(days=1)
    if days:
        end = today - one
        start = end - _dt.timedelta(days=days - 1)
        equal = True
    elif chosen == "LAST_WEEK_SUN_SAT":
        this_sunday = today - _dt.timedelta(days=(today.weekday() + 1) % 7)
        end = this_sunday - one
        start = end - _dt.timedelta(days=6)
        equal = True
    elif chosen == "LAST_MONTH":
        end = today.replace(day=1) - one
        start = end.replace(day=1)
        equal = False
    else:
        raise ManageError(f"There is no comparison window for {chosen}.")
    prev_end = start - one
    if chosen == "LAST_MONTH":
        prev_start = prev_end.replace(day=1)
    else:
        prev_start = prev_end - _dt.timedelta(days=(end - start).days)
    return (f"{start.isoformat()}..{end.isoformat()}",
            f"{prev_start.isoformat()}..{prev_end.isoformat()}", equal)


def previous_period_query(query, date_range, previous):
    """The same read over the window before: the DURING predicate the query
    was compiled with, and nothing else, becomes a BETWEEN on the previous
    window's dates."""
    start, _sep, end = str(previous).partition("..")
    clause = date_clause(date_range)
    if query.count(clause) != 1:
        raise ManageError("This read carries no single date range to compare.")
    return query.replace(clause, f"segments.date BETWEEN '{start}' AND '{end}'")


def metric_keys(view, keys):
    """The chosen columns that are numbers Google measured over the period,
    which is what a vs prior line can be computed for."""
    spec = _spec(view)
    fields = {k: f for k, _l, f, _g in spec["columns"]}
    # The CRM columns are the client's records over this window, not a
    # platform metric, and are never compared against the platform's prior.
    return [k for k in clean_columns(view, keys)
            if k not in CRM_KEYS
            and (k in DERIVED or str(fields.get(k) or "").startswith("metrics."))]


GA4_UNAVAILABLE = (
    "GA4 engagement columns (sessions, bounce rate, average session duration, "
    "engagement rate) are not carried by the Google Ads keyword report. They "
    "come from a linked GA4 property, read through Analytics, not the ad "
    "account. Open the Measurement tab for the GA4 read; this view will not "
    "show invented engagement numbers next to real ad metrics.")


class ManageError(Exception):
    pass


# (key, label, gaql field). Shared metric column sets.
_PERFORMANCE = [
    ("impressions", "Impr.", "metrics.impressions"),
    ("clicks", "Clicks", "metrics.clicks"),
    ("ctr", "CTR", "metrics.ctr"),
    ("avg_cpc", "Avg. CPC", "metrics.average_cpc"),
    ("cost", "Cost", "metrics.cost_micros"),
]
_CONVERSIONS = [
    ("conversions", "Conv.", "metrics.conversions"),
    ("cost_per_conv", "Cost / conv.", "metrics.cost_per_conversion"),
    ("conv_rate", "Conv. rate", "metrics.conversions_from_interactions_rate"),
    ("conv_value", "Conv. value", "metrics.conversions_value"),
    ("value_per_conv", "Value / conv.", "metrics.value_per_conversion"),
    # Round 109 (Jefe): "ROAS" in the vs prior list. Google names this column
    # Conv. value / cost and does not serve it as a field; it is the ratio of
    # two fields it does serve, computed here from the same row, absent when
    # cost is zero rather than infinite.
    ("roas", "Conv. value / cost", None),
    # Round 111 (Jefe): "the creative is the problem, or the audience, or the
    # landing page". The change in cost per conversion against the window
    # before, split into CPM, click rate and conversion rate (portal/diagnose.py).
    ("why", "Why it moved", None),
]
# A derived column is read as the fields it is made of.
DERIVED = {"roas": ("metrics.conversions_value", "metrics.cost_micros"),
           "why": ("metrics.cost_micros", "metrics.impressions", "metrics.clicks",
                   "metrics.conversions")}
# Round 111 (Jefe, "connect the CRM to the ad table"): what the client's own
# records say happened to the people each campaign brought in, next to what
# the platform counted. Filled after the read by portal/crm_join.py from the
# collector's outcomes; the Google read only supplies cost and conversions.
_CRM = [
    ("crm_people", "CRM people", None),
    ("crm_won", "CRM won", None),
    ("cost_per_won", "Cost / won", None),
    ("crm_rank", "Rank: platform vs CRM", None),
]
CRM_KEYS = frozenset(k for k, _l, _f in _CRM)
for _k in CRM_KEYS:
    DERIVED[_k] = ("metrics.cost_micros", "metrics.conversions")
_ATTRIBUTION = [
    ("all_conversions", "All conv.", "metrics.all_conversions"),
    ("all_conv_value", "All conv. value", "metrics.all_conversions_value"),
    ("view_through", "View-through conv.", "metrics.view_through_conversions"),
]
# Round 57 (Jefe): the full competitive set Google actually exposes, not the
# five we started with. Verified field by field against the v25 metrics proto,
# so every name here is real. Three families, because they are not
# interchangeable and the account they can be read from differs:
#
#   _SEARCH_SHARE      how much of the available Search auction you took, and
#                      what the two reasons for missing the rest cost you, at
#                      overall, top and absolute top position.
#   _POSITION_SHARE    where YOUR OWN impressions landed. Not a share of the
#                      auction: a share of your own impressions, which is why
#                      it reads high even in a thin account and must never be
#                      narrated as competitive strength.
#   _DISPLAY_SHARE     the Display equivalents, plus relative CTR, which is
#                      your CTR against other advertisers on the same
#                      placements. Meaningless on a Search only account.
_SEARCH_SHARE = [
    ("search_is", "Search IS", "metrics.search_impression_share"),
    ("search_exact_is", "Search exact match IS", "metrics.search_exact_match_impression_share"),
    ("click_share", "Click share", "metrics.search_click_share"),
    ("top_is", "Search top IS", "metrics.search_top_impression_share"),
    ("abs_top_is", "Search abs. top IS", "metrics.search_absolute_top_impression_share"),
    ("lost_is_rank", "Lost IS (rank)", "metrics.search_rank_lost_impression_share"),
    ("lost_top_is_rank", "Lost top IS (rank)", "metrics.search_rank_lost_top_impression_share"),
    ("lost_abs_top_is_rank", "Lost abs. top IS (rank)", "metrics.search_rank_lost_absolute_top_impression_share"),
    ("lost_is_budget", "Lost IS (budget)", "metrics.search_budget_lost_impression_share"),
    ("lost_top_is_budget", "Lost top IS (budget)", "metrics.search_budget_lost_top_impression_share"),
    ("lost_abs_top_is_budget", "Lost abs. top IS (budget)", "metrics.search_budget_lost_absolute_top_impression_share"),
]
# Click share is a campaign level metric on Search. It is offered on campaigns
# only; the fallback below catches it if Google ever says otherwise.
_SEARCH_SHARE_BELOW_CAMPAIGN = [c for c in _SEARCH_SHARE if c[0] != "click_share"]
_POSITION_SHARE = [
    ("abs_top_pct", "Impr. (abs. top) %", "metrics.absolute_top_impression_percentage"),
    ("top_pct", "Impr. (top) %", "metrics.top_impression_percentage"),
]
_DISPLAY_SHARE = [
    ("display_is", "Display IS", "metrics.content_impression_share"),
    ("display_lost_is_rank", "Display lost IS (rank)", "metrics.content_rank_lost_impression_share"),
    ("display_lost_is_budget", "Display lost IS (budget)", "metrics.content_budget_lost_impression_share"),
    ("relative_ctr", "Relative CTR", "metrics.relative_ctr"),
]
_IMPRESSION_SHARE = _SEARCH_SHARE + _POSITION_SHARE + _DISPLAY_SHARE

# Every competitive key, so a read that Google refuses can be retried without
# them rather than leaving the whole view unavailable.
COMPETITIVE_KEYS = frozenset(
    c[0] for c in (_SEARCH_SHARE + _POSITION_SHARE + _DISPLAY_SHARE))

# Only cost-shaped metrics are micros. The *_value metrics are plain doubles
# in the account currency; converting them would divide real money to zero.
_MICROS_KEYS = {"cost", "avg_cpc", "cost_per_conv"}
_RATE_KEYS = {"ctr", "conv_rate"} | COMPETITIVE_KEYS

# Asset-type filter chips (unchanged from round 48): what the operator clicks,
# and how Google names it -- a serving field type or the asset's own kind.
ASSET_CHIPS = [
    ("IMAGE", "Image", "asset_type", ["IMAGE"]),
    ("BUSINESS_NAME", "Business name", "field_type", ["BUSINESS_NAME"]),
    ("BUSINESS_LOGO", "Business logo", "field_type", ["BUSINESS_LOGO", "LOGO", "LANDSCAPE_LOGO"]),
    ("SITELINK", "Sitelink", "field_type", ["SITELINK"]),
    ("HEADLINE", "Headline", "field_type", ["HEADLINE", "LONG_HEADLINE"]),
    ("DESCRIPTION", "Description", "field_type", ["DESCRIPTION"]),
    ("CALLOUT", "Callout", "field_type", ["CALLOUT"]),
    ("STRUCTURED_SNIPPET", "Structured snippet", "field_type", ["STRUCTURED_SNIPPET"]),
    ("CALL", "Call", "field_type", ["CALL"]),
    ("LEAD_FORM", "Lead form", "field_type", ["LEAD_FORM"]),
    ("MESSAGE", "Message", "field_type", ["BUSINESS_MESSAGE"]),
    ("LOCATION", "Location", "asset_type", ["LOCATION"]),
    ("PRICE", "Price", "field_type", ["PRICE"]),
    ("APP", "App", "field_type", ["MOBILE_APP"]),
    ("PROMOTION", "Promotion", "field_type", ["PROMOTION"]),
]
_CHIP_BY_KEY = {c[0]: c for c in ASSET_CHIPS}

# Which field carries the serving role, per view. An asset in the library has
# no role at all -- the same image is a marketing image in one campaign and a
# logo in another -- so the library is absent from this table on purpose, and
# a role filter aimed at it is refused with that reason rather than compiled
# into GAQL the resource cannot answer.
_FIELD_TYPE_FIELD = {
    "assetperformance": "asset_field_type_view.field_type",
    "accountassets": "customer_asset.field_type",
    "campaignassets": "campaign_asset.field_type",
    "adgroupassets": "ad_group_asset.field_type",
}


def _cols(group, cols):
    return [(k, lbl, f, group) for k, lbl, f in cols]


# --------------------------------------------------------------- the registry
#
# Each view: where it reads FROM, the identity fields every query carries so a
# row can be identified and drilled into, the lead column that is always shown
# first, the columns it offers grouped for the column box, which scopes it
# accepts, whether it takes a date range, and its row cap (OUR request budget,
# not a claim about Google's limits).

VIEWS = {
    "campaigns": {
        "from": "campaign",
        # 2026-09-14 (Jefe): "when creating an ad group that has to match the
        # option available based on the campaign type". The bidding strategy
        # rides along on every campaign row so the New ad group panel can offer
        # the override the parent actually accepts, read from the account
        # rather than assumed.
        "identity": ("campaign.id", "campaign.name", "campaign.status",
                     "campaign.advertising_channel_type",
                     "campaign.bidding_strategy_type"),
        "lead": ("name", "Campaign", "campaign.name"),
        "columns": (
            _cols("Attributes", [
                ("status", "Status", "campaign.status"),
                ("channel", "Type", "campaign.advertising_channel_type"),
                # Round 111: Google's own delivery state (Learning, Limited,
                # Eligible). A Performance Max campaign in learning is not
                # judged on its zero conversions; the status gate doctrine
                # suppresses destructive calls inside learning windows.
                ("primary_status", "Delivery status", "campaign.primary_status"),
            ])
            + _cols("Performance", _PERFORMANCE)
            + _cols("Conversions", _CONVERSIONS)
            + _cols("CRM outcomes", _CRM)
            + _cols("Attribution", _ATTRIBUTION)
            + _cols("Competitive metrics", _IMPRESSION_SHARE)
        ),
        "where": ("campaign.status != 'REMOVED'",),
        "order": "campaign.name",
        "scopes": (),
        "dated": True,
        "limit": 500,
    },
    "adgroups": {
        "from": "ad_group",
        "identity": ("ad_group.id", "ad_group.name", "ad_group.status",
                     "campaign.id", "campaign.name"),
        "lead": ("name", "Ad group", "ad_group.name"),
        "columns": (
            _cols("Attributes", [
                ("status", "Status", "ad_group.status"),
                ("campaign", "Campaign", "campaign.name"),
            ])
            + _cols("Performance", _PERFORMANCE)
            + _cols("Conversions", _CONVERSIONS)
            + _cols("Attribution", _ATTRIBUTION)
            + _cols("Competitive metrics",
                    _SEARCH_SHARE_BELOW_CAMPAIGN + _POSITION_SHARE + _DISPLAY_SHARE)
        ),
        "where": ("ad_group.status != 'REMOVED'",),
        "order": "ad_group.name",
        "scopes": ("campaignId",),
        "dated": True,
        "limit": 1000,
    },
    "keywords": {
        "from": "keyword_view",
        "identity": ("ad_group_criterion.criterion_id",
                     "ad_group_criterion.keyword.text",
                     "ad_group_criterion.keyword.match_type",
                     "ad_group_criterion.status",
                     "ad_group.id", "ad_group.name",
                     "campaign.id", "campaign.name"),
        "lead": ("keyword", "Keyword", "ad_group_criterion.keyword.text"),
        "columns": (
            _cols("Attributes", [
                ("match_type", "Match", "ad_group_criterion.keyword.match_type"),
                ("status", "Status", "ad_group_criterion.status"),
                ("ad_group", "Ad group", "ad_group.name"),
                ("campaign", "Campaign", "campaign.name"),
            ])
            + _cols("Performance", _PERFORMANCE)
            + _cols("Conversions", _CONVERSIONS)
            + _cols("Attribution", _ATTRIBUTION)
            + _cols("Competitive metrics",
                    _SEARCH_SHARE_BELOW_CAMPAIGN + _POSITION_SHARE + [
                        ("quality_score", "Quality score",
                         "ad_group_criterion.quality_info.quality_score"),
                        # 2026-09-14. I told an outside reviewer that Google
                        # returns no Quality Score history and that a history
                        # would have to be snapshotted here. That was wrong,
                        # and it was wrong the way I keep being wrong: I
                        # reasoned about the API instead of reading it.
                        #
                        # Google's own API team, on the adwords-api forum,
                        # says to use "the keyword_view report and SELECT the
                        # metrics.search_impression_share and
                        # metrics.historical_quality_score or
                        # metrics.historical_creative_quality_score". They are
                        # metrics, so segments.date gives them a history, and
                        # this view is already dated and already reads FROM
                        # keyword_view.
                        #
                        # The distinction worth keeping: quality_info is the
                        # score as it stands right now, and the historical
                        # metrics are what it was in each segmented period.
                        # Both are shown, never merged, because "your score is
                        # 6" and "your score was 6 in July" are different
                        # sentences.
                        ("hist_quality", "Quality score (historical)",
                         "metrics.historical_quality_score"),
                        ("hist_creative_quality", "Ad relevance (historical)",
                         "metrics.historical_creative_quality_score"),
                        ("hist_landing_quality", "Landing page exp. (historical)",
                         "metrics.historical_landing_page_quality_score"),
                        ("hist_predicted_ctr", "Expected CTR (historical)",
                         "metrics.historical_search_predicted_ctr"),
                    ])
        ),
        "where": ("ad_group_criterion.negative = false",
                  "ad_group_criterion.status != 'REMOVED'"),
        "order": "ad_group_criterion.keyword.text",
        "scopes": ("campaignId", "adGroupId"),
        "dated": True,
        "limit": 1000,
        "note": GA4_UNAVAILABLE,
    },
    "searchterms": {
        "from": "search_term_view",
        "identity": ("search_term_view.search_term", "search_term_view.status",
                     "ad_group.id", "ad_group.name",
                     "campaign.id", "campaign.name"),
        "lead": ("term", "Search term", "search_term_view.search_term"),
        "columns": (
            _cols("Attributes", [
                ("status", "Added / excluded", "search_term_view.status"),
                ("ad_group", "Ad group", "ad_group.name"),
                ("campaign", "Campaign", "campaign.name"),
                # Round 111: brand terms from the business profile, checked
                # against the campaign each term ran in (brand_check below).
                ("brand", "Brand check", None),
            ])
            + _cols("Performance", _PERFORMANCE)
            + _cols("Conversions", _CONVERSIONS)
            + _cols("Attribution", _ATTRIBUTION)
        ),
        "where": (),
        "order": "search_term_view.search_term",
        "scopes": ("campaignId", "adGroupId", "keywordRef"),
        "dated": True,
        "limit": 1000,
    },
    "audience": {
        "from": "ad_group_audience_view",
        "identity": ("ad_group_criterion.criterion_id",
                     "ad_group_criterion.display_name",
                     "ad_group.id", "ad_group.name",
                     "campaign.id", "campaign.name"),
        "lead": ("name", "Audience", "ad_group_criterion.display_name"),
        "columns": (
            _cols("Attributes", [
                ("ad_group", "Ad group", "ad_group.name"),
                ("campaign", "Campaign", "campaign.name"),
            ])
            + _cols("Performance", _PERFORMANCE)
            + _cols("Conversions", _CONVERSIONS)
            + _cols("Attribution", _ATTRIBUTION)
        ),
        "where": (),
        "order": "campaign.name",
        "scopes": ("campaignId", "adGroupId"),
        "dated": True,
        "limit": 1000,
        # 2026-09-14, from the audit: this returned zero on an account holding
        # twenty customer match lists, which is correct and reads as wrong.
        # ad_group_audience_view lists audiences ATTACHED to an ad group, and
        # a list that exists but targets nothing appears nowhere in it. An
        # empty result here means nothing is attached, not that the account
        # owns no audiences, and those are different enough to say out loud.
        "note": "Audiences attached to an ad group. A customer match or "
                "remarketing list the account owns but has not attached to "
                "anything will not appear here, so an empty result means "
                "nothing is targeting an audience yet.",
    },
    # 2026-09-14 (Jefe): this view returned nothing at all and had since it was
    # written. Google refused the whole query with "Cannot select fields from
    # the following resource: 'ASSET', since the resource is incompatible with
    # the resource in FROM clause." asset_field_type_view carries metrics
    # segmented by field type; it does not join to the asset resource's own
    # attributes, so asking it for asset.name and asset.type is invalid. The
    # account's assets come from the asset resource itself, which is what the
    # campaign builder's picker has always read successfully.
    #
    # "Serves as" leaves with the view it belonged to. A field type is a
    # property of a link between an asset and a campaign or ad group, not of
    # the asset, and showing one against an asset that serves in several roles
    # would be a guess. It comes back when it has its own read.
    "assets": {
        "from": "asset",
        # asset.name is the only text the catalogue carries centrally, and
        # Google leaves it unset on most types: 31 of 329 rows on the live
        # account had one. What a person recognizes lives in the type
        # specific message instead, so every one of those is read here and
        # the lead is composed from whichever is present. Same shape as the
        # ads view, which has the same problem with ad ids.
        "identity": ("asset.id", "asset.type", "asset.name",
                     "asset.text_asset.text",
                     "asset.sitelink_asset.link_text",
                     "asset.callout_asset.callout_text",
                     "asset.structured_snippet_asset.header",
                     "asset.structured_snippet_asset.values",
                     "asset.call_asset.phone_number",
                     "asset.price_asset.type",
                     "asset.promotion_asset.promotion_target",
                     "asset.image_asset.full_size.url",
                     "asset.youtube_video_asset.youtube_video_title",
                     "asset.youtube_video_asset.youtube_video_id"),
        "lead": ("text", "Asset", "asset.name"),
        # Attributes only, and Google is the authority on why. Asked for
        # metrics it answers "Cannot select or filter on the following
        # metrics: 'impressions' (could not support requested resources:
        # 'ASSET')", and asked for a date it answers the same about
        # segments.date. The asset resource is a catalogue of what the account
        # owns, not a performance report. Performance by asset role lives in
        # its own view below, on the resource that actually carries it.
        "columns": _cols("Attributes", [
            ("asset_type", "Kind", "asset.type"),
            ("policy", "Status", "asset.policy_summary.approval_status"),
        ]),
        "where": (),
        "order": "asset.id",
        "scopes": (),
        "dated": False,
        "limit": 500,
        "chips": True,
    },
    # Round 64 (Jefe): "should be able to add account level settings ... some
    # is at mcc and some is at the account level the tracking url". One row,
    # because there is one account. The level question is answered from
    # Google's own conversion tracking status rather than guessed: it says
    # outright whether conversions are managed by this customer, by another
    # one, or not tracked at all, and the cross account id names the manager
    # when there is one. Where Google reports no owner, the row says so
    # instead of inventing a level.
    "accountsettings": {
        "from": "customer",
        "identity": ("customer.id", "customer.descriptive_name",
                     "customer.currency_code", "customer.time_zone",
                     "customer.manager", "customer.test_account",
                     "customer.tracking_url_template",
                     "customer.final_url_suffix",
                     "customer.auto_tagging_enabled",
                     "customer.call_reporting_setting.call_reporting_enabled",
                     "customer.call_reporting_setting.call_conversion_reporting_enabled",
                     "customer.conversion_tracking_setting.conversion_tracking_status",
                     "customer.conversion_tracking_setting.conversion_tracking_id",
                     "customer.conversion_tracking_setting.cross_account_conversion_tracking_id",
                     "customer.conversion_tracking_setting.accepted_customer_data_terms",
                     "customer.conversion_tracking_setting.enhanced_conversions_for_leads_enabled"),
        "lead": ("name", "Account", "customer.descriptive_name"),
        "columns": _cols("Settings", [
            ("tracking", "Tracking template", "customer.tracking_url_template"),
            ("suffix", "Final URL suffix", "customer.final_url_suffix"),
            ("autotag", "Auto tagging", "customer.auto_tagging_enabled"),
            ("currency", "Currency", "customer.currency_code"),
            ("timezone", "Time zone", "customer.time_zone"),
        ]),
        "where": (),
        "order": "customer.id",
        "scopes": (),
        "dated": False,
        "limit": 1,
    },
    # Round 66 (Jefe): "you see approved, but it has to have account level
    # asset, a campaign level asset. If it's enabled, if it's paused, and it
    # has to be able to filter by what asset I want to look for."
    #
    # The library view above answers what the account owns. It cannot answer
    # where anything serves, because the asset resource carries no link: the
    # same image is a marketing image in one campaign and a logo in another,
    # and an asset sitting in the account serving nothing looks identical to
    # one running everywhere. The link lives on its own resource per level,
    # and that is where the status a person means by "enabled" or "paused"
    # lives too. Approval status is Google's policy verdict and answers a
    # different question entirely; both are shown, never conflated.
    "accountassets": {
        "from": "customer_asset",
        "identity": ("customer_asset.field_type", "customer_asset.status",
                     "asset.id", "asset.type", "asset.name",
                     "asset.text_asset.text",
                     "asset.sitelink_asset.link_text",
                     "asset.callout_asset.callout_text",
                     "asset.structured_snippet_asset.header",
                     "asset.structured_snippet_asset.values",
                     "asset.call_asset.phone_number",
                     "asset.price_asset.type",
                     "asset.promotion_asset.promotion_target",
                     "asset.image_asset.full_size.url",
                     "asset.youtube_video_asset.youtube_video_title",
                     "asset.youtube_video_asset.youtube_video_id"),
        "lead": ("text", "Asset", "asset.name"),
        "columns": _cols("Attributes", [
            ("asset_type", "Kind", "asset.type"),
            ("role", "Serves as", "customer_asset.field_type"),
            ("link_status", "Serving", "customer_asset.status"),
            ("policy", "Policy", "asset.policy_summary.approval_status"),
        ]),
        "where": ("customer_asset.status != 'REMOVED'",),
        "order": "customer_asset.field_type",
        "scopes": (),
        "dated": False,
        "limit": 500,
        "chips": True,
        "note": "Account level assets serve across every campaign that does "
                "not override them.",
    },
    "campaignassets": {
        "from": "campaign_asset",
        "identity": ("campaign_asset.field_type", "campaign_asset.status",
                     "campaign.id", "campaign.name", "campaign.status",
                     "asset.id", "asset.type", "asset.name",
                     "asset.text_asset.text",
                     "asset.sitelink_asset.link_text",
                     "asset.callout_asset.callout_text",
                     "asset.structured_snippet_asset.header",
                     "asset.structured_snippet_asset.values",
                     "asset.call_asset.phone_number",
                     "asset.price_asset.type",
                     "asset.promotion_asset.promotion_target",
                     "asset.image_asset.full_size.url",
                     "asset.youtube_video_asset.youtube_video_title",
                     "asset.youtube_video_asset.youtube_video_id"),
        "lead": ("text", "Asset", "asset.name"),
        "columns": _cols("Attributes", [
            ("asset_type", "Kind", "asset.type"),
            ("role", "Serves as", "campaign_asset.field_type"),
            ("link_status", "Serving", "campaign_asset.status"),
            ("campaign", "Campaign", "campaign.name"),
            ("policy", "Policy", "asset.policy_summary.approval_status"),
        ]),
        "where": ("campaign_asset.status != 'REMOVED'",),
        "order": "campaign.name",
        "scopes": ("campaignId",),
        "dated": False,
        "limit": 1000,
        "chips": True,
    },
    "adgroupassets": {
        "from": "ad_group_asset",
        # campaign.status is selected because the ACTIVE filter excludes
        # children of a removed campaign, and GAQL refuses a WHERE on a field
        # the SELECT does not carry: "The following field must be present in
        # SELECT clause: 'campaign.status'." The campaign level view carried
        # it and this one did not, so this was the only view of the three
        # that could not be read at all.
        "identity": ("ad_group_asset.field_type", "ad_group_asset.status",
                     "ad_group.id", "ad_group.name", "campaign.id",
                     "campaign.name", "campaign.status", "asset.id", "asset.type", "asset.name",
                     "asset.text_asset.text",
                     "asset.sitelink_asset.link_text",
                     "asset.callout_asset.callout_text",
                     "asset.structured_snippet_asset.header",
                     "asset.structured_snippet_asset.values",
                     "asset.call_asset.phone_number",
                     "asset.price_asset.type",
                     "asset.promotion_asset.promotion_target",
                     "asset.image_asset.full_size.url",
                     "asset.youtube_video_asset.youtube_video_title",
                     "asset.youtube_video_asset.youtube_video_id"),
        "lead": ("text", "Asset", "asset.name"),
        "columns": _cols("Attributes", [
            ("asset_type", "Kind", "asset.type"),
            ("role", "Serves as", "ad_group_asset.field_type"),
            ("link_status", "Serving", "ad_group_asset.status"),
            ("adgroup", "Ad group", "ad_group.name"),
            ("campaign", "Campaign", "campaign.name"),
            ("policy", "Policy", "asset.policy_summary.approval_status"),
        ]),
        "where": ("ad_group_asset.status != 'REMOVED'",),
        "order": "campaign.name",
        "scopes": ("campaignId", "adGroupId"),
        "dated": False,
        "limit": 1000,
        "chips": True,
    },
    # The other half of what the old broken view was reaching for.
    # asset_field_type_view carries metrics segmented by the role an asset
    # serves in, and nothing about the asset itself, which is precisely why
    # selecting asset.name from it was refused. One row per role: what
    # sitelinks cost against what callouts cost.
    "assetperformance": {
        "from": "asset_field_type_view",
        "identity": ("asset_field_type_view.field_type",),
        "lead": ("field_type", "Serves as", "asset_field_type_view.field_type"),
        "columns": (_cols("Performance", _PERFORMANCE)
                    + _cols("Conversions", _CONVERSIONS)),
        "where": (),
        "order": "metrics.cost_micros DESC",
        # 2026-09-14, from the audit: this was the one asset view that could
        # not be filtered, and it is the view where filtering by role reads
        # most naturally. Its role field is already registered, so the chip
        # compiler has always known how to aim at it.
        "chips": True,
        "scopes": (),
        "dated": True,
        "limit": 200,
    },
    "neglists": {
        "from": "shared_set",
        "identity": ("shared_set.id", "shared_set.name", "shared_set.status",
                     "shared_set.member_count", "shared_set.reference_count"),
        "lead": ("name", "Negative keyword list", "shared_set.name"),
        "columns": _cols("Attributes", [
            ("status", "Status", "shared_set.status"),
            ("members", "Keywords in the list", "shared_set.member_count"),
            ("references", "Campaigns using it", "shared_set.reference_count"),
        ]),
        "where": ("shared_set.type = 'NEGATIVE_KEYWORDS'",
                  "shared_set.status != 'REMOVED'"),
        "order": "shared_set.name",
        "scopes": (),
        "dated": False,
        "limit": 200,
    },
}

# What each view opens when a row is chosen, per the spec: campaign -> its ad
# groups, ad group -> its keywords, keyword (checkbox) -> its search terms.
DRILL = {"campaigns": "adgroups", "adgroups": "keywords",
         "keywords": "searchterms"}


def _spec(view):
    spec = VIEWS.get(view)
    if not spec:
        raise ManageError(f"Unknown view {view!r}.")
    return spec


def available_columns(view):
    """The column box for a view: [{key, label, group}], lead column first."""
    spec = _spec(view)
    lead_key, lead_label, _f = spec["lead"]
    out = [{"key": lead_key, "label": lead_label, "group": "Attributes",
            "lead": True}]
    for key, label, _field, group in spec["columns"]:
        out.append({"key": key, "label": label, "group": group})
    return out


# Round 127 (Jefe: "Google needs a Why it moved column as well this will be
# standard for all ad platforms"): a standard column is part of every view that
# offers it, whatever order a person saved before it existed. Round 111 put Why
# it moved in the default set only, so a column order saved earlier (round 109's
# editor) never showed it. It can be moved, never removed.
STANDARD_KEYS = ("why",)


def standard_columns(view):
    """The standard columns this view offers, in STANDARD_KEYS order."""
    known = {k for k, _l, _f, _g in _spec(view)["columns"]}
    return [k for k in STANDARD_KEYS if k in known]


def with_standard(view, keys):
    """`keys` with every standard column of the view added at the end when a
    saved order does not name it."""
    keys = list(keys or [])
    return keys + [k for k in standard_columns(view) if k not in keys]


def default_columns(view):
    """A sensible starting set: the attributes plus performance, in registry
    order. The operator's saved order replaces this once they save one."""
    spec = _spec(view)
    # "Settings" is the account settings view's group. It belongs in the
    # starting set for the same reason Attributes does: it is what the view
    # is for, not an optional extra somebody has to go and add.
    return [k for k, _l, _f, g in spec["columns"]
            if g in ("Attributes", "Performance", "Settings")]


def clean_columns(view, keys):
    """The requested column keys, validated and de-duplicated, lead excluded
    (it is always shown first regardless). Unknown keys are refused so a
    saved order can never smuggle a field into a query."""
    spec = _spec(view)
    known = {k for k, _l, _f, _g in spec["columns"]}
    lead_key = spec["lead"][0]
    out, seen = [], set()
    for k in (keys or []):
        k = str(k)
        if k == lead_key or k in seen:
            continue
        if k not in known:
            raise ManageError(f"Unknown column {k!r} for the {view} view.")
        seen.add(k)
        out.append(k)
    return out


def _scope_where(view, scope, customer_id=""):
    """The WHERE clauses a drill-down scope compiles to. Every value is a
    validated numeric id (or id~id pair), never interpolated text."""
    import re
    spec = _spec(view)
    scope = scope or {}
    out = []
    extra_fields = []
    for name, value in scope.items():
        if value in (None, ""):
            continue
        if name not in spec["scopes"]:
            raise ManageError(f"The {view} view does not take a {name} scope.")
        value = str(value)
        if name == "campaignId":
            if not re.fullmatch(r"\d+", value):
                raise ManageError("Campaign scope must be a numeric id.")
            out.append(f"campaign.id = {value}")
        elif name == "adGroupId":
            if not re.fullmatch(r"\d+", value):
                raise ManageError("Ad group scope must be a numeric id.")
            out.append(f"ad_group.id = {value}")
        elif name == "keywordRef":
            if not re.fullmatch(r"\d+~\d+", value):
                raise ManageError("Keyword scope must be adGroupId~criterionId.")
            if not re.fullmatch(r"\d+", str(customer_id or "")):
                raise ManageError("Keyword scope needs the account id.")
            out.append("segments.keyword.ad_group_criterion = "
                       f"'customers/{customer_id}/adGroupCriteria/{value}'")
            extra_fields.append("segments.keyword.ad_group_criterion")
    return out, extra_fields


def _chip_where(chips, view):
    """The asset filter, compiled against the view actually being read.

    This used to hardcode asset_field_type_view.field_type regardless of the
    FROM clause, so every role filter on the Assets view compiled to GAQL
    Google could only refuse. The role field belongs to the resource holding
    the link, and each one names it differently.
    """
    field_types, asset_types = [], []
    for key in (chips or []):
        chip = _CHIP_BY_KEY.get(key)
        if not chip:
            raise ManageError(f"Unknown asset filter {key!r}.")
        _k, label, kind, values = chip
        (field_types if kind == "field_type" else asset_types).extend(values)
    out = []
    if field_types:
        field = _FIELD_TYPE_FIELD.get(view)
        if not field:
            raise ManageError(
                "This view lists what the account owns, and an asset owns no "
                "serving role until a campaign uses it. Filter by kind here, "
                "or open a level to filter by role.")
        out.append("%s IN (%s)" % (field, ", ".join(sorted(set(field_types)))))
    if asset_types:
        out.append("asset.type IN (%s)" % ", ".join(sorted(set(asset_types))))
    return out


def build_query(view, keys, scope=None, chips=None,
                date_range="LAST_30_DAYS", customer_id=""):
    """The GAQL one view compiles to for one chosen column set."""
    spec = _spec(view)
    if spec["dated"]:
        clause = date_clause(date_range)  # raises for a range this table does not take
    if chips and not spec.get("chips"):
        raise ManageError(f"The {view} view does not take asset filters.")
    keys = clean_columns(view, keys)
    by_key = {k: f for k, _l, f, _g in spec["columns"]}
    fields = list(spec["identity"])
    for k in keys:
        f = by_key[k]
        if f and f not in fields:
            fields.append(f)
        for f in DERIVED.get(k, ()):
            if f not in fields:
                fields.append(f)
    where = list(spec["where"])
    scoped, extra = _scope_where(view, scope, customer_id)
    where += scoped
    fields += [f for f in extra if f not in fields]
    if chips:
        where += _chip_where(chips, view)
    # GAQL wants DURING inside the WHERE clause on segments.date, not as a
    # standalone clause after it. Every dated view was failing with the
    # server's "unexpected input DURING" because of this. Never a top-level
    # clause; always a predicate under WHERE.
    if spec["dated"]:
        where.append(clause)
    query = f"SELECT {', '.join(fields)} FROM {spec['from']}"
    if where:
        query += " WHERE " + " AND ".join(where)
    query += f" ORDER BY {spec['order']} LIMIT {spec['limit']}"
    return query


# --------------------------------------------------------------- normalizers

def _dig(row, dotted):
    node = row
    for part in dotted.split("."):
        if not isinstance(node, dict):
            return None
        camel = part.split("_")[0] + "".join(
            p.title() for p in part.split("_")[1:])
        node = node.get(camel)
        if node is None:
            return None
    return node


def _micros(v):
    try:
        return round(int(v) / 1_000_000, 2)
    except (TypeError, ValueError):
        return None


def _value(key, field, row):
    if key in CRM_KEYS:
        # Cost and platform conversions, carried until crm_join fills the cell.
        return {"spend": _micros(_dig(row, "metrics.costMicros")),
                "results": _dig(row, "metrics.conversions")}
    if key == "why":
        # The parts, carried until the comparison turns them into a sentence
        # (studio_host.manage_view, finish_why below).
        return {"spend": _micros(_dig(row, "metrics.costMicros")),
                "impressions": _dig(row, "metrics.impressions"),
                "clicks": _dig(row, "metrics.clicks"),
                "results": _dig(row, "metrics.conversions")}
    if key == "roas":
        value = _dig(row, "metrics.conversionsValue")
        cost = _micros(_dig(row, "metrics.costMicros"))
        try:
            return round(float(value) / cost, 2) if cost and cost > 0 and value is not None else None
        except (TypeError, ValueError):
            return None
    if field is None:
        return None
    raw = _dig(row, field)
    if key in _MICROS_KEYS:
        return _micros(raw)
    return raw


# Per view: the identity every row carries regardless of chosen columns, so
# the table can label, sort, filter and drill without asking again.
_IDENTITY = {
    "campaigns": (("id", "campaign.id"), ("name", "campaign.name"),
                  ("status", "campaign.status"),
                  ("channel", "campaign.advertising_channel_type"),
                  ("biddingStrategyType", "campaign.bidding_strategy_type")),
    "adgroups": (("id", "ad_group.id"), ("name", "ad_group.name"),
                 ("status", "ad_group.status"),
                 ("campaignId", "campaign.id"), ("campaign", "campaign.name")),
    "keywords": (("id", "ad_group_criterion.criterion_id"),
                 ("keyword", "ad_group_criterion.keyword.text"),
                 ("match_type", "ad_group_criterion.keyword.match_type"),
                 ("status", "ad_group_criterion.status"),
                 ("adGroupId", "ad_group.id"), ("ad_group", "ad_group.name"),
                 ("campaignId", "campaign.id"), ("campaign", "campaign.name")),
    "searchterms": (("term", "search_term_view.search_term"),
                    ("status", "search_term_view.status"),
                    ("adGroupId", "ad_group.id"), ("ad_group", "ad_group.name"),
                    ("campaignId", "campaign.id"), ("campaign", "campaign.name")),
    "audience": (("id", "ad_group_criterion.criterion_id"),
                 ("name", "ad_group_criterion.display_name"),
                 ("adGroupId", "ad_group.id"), ("ad_group", "ad_group.name"),
                 ("campaignId", "campaign.id"), ("campaign", "campaign.name")),
    "assets": (("id", "asset.id"), ("text", "asset.name"),
               ("asset_type", "asset.type"),
               ("textAsset", "asset.text_asset.text"),
               ("linkText", "asset.sitelink_asset.link_text"),
               ("calloutText", "asset.callout_asset.callout_text"),
               ("snippetHeader", "asset.structured_snippet_asset.header"),
               ("snippetValues", "asset.structured_snippet_asset.values"),
               ("phoneNumber", "asset.call_asset.phone_number"),
               ("priceKind", "asset.price_asset.type"),
               ("promotionTarget", "asset.promotion_asset.promotion_target"),
               ("imageUrl", "asset.image_asset.full_size.url"),
               ("videoTitle", "asset.youtube_video_asset.youtube_video_title"),
               ("videoId", "asset.youtube_video_asset.youtube_video_id")),
    "accountsettings": (
        ("id", "customer.id"),
        ("name", "customer.descriptive_name"),
        ("currency", "customer.currency_code"),
        ("timezone", "customer.time_zone"),
        ("manager", "customer.manager"),
        ("testAccount", "customer.test_account"),
        ("tracking", "customer.tracking_url_template"),
        ("suffix", "customer.final_url_suffix"),
        ("autotag", "customer.auto_tagging_enabled"),
        ("callReporting",
         "customer.call_reporting_setting.call_reporting_enabled"),
        ("callConversionReporting",
         "customer.call_reporting_setting.call_conversion_reporting_enabled"),
        ("conversionStatus",
         "customer.conversion_tracking_setting.conversion_tracking_status"),
        ("conversionId",
         "customer.conversion_tracking_setting.conversion_tracking_id"),
        ("crossAccountConversionId",
         "customer.conversion_tracking_setting.cross_account_conversion_tracking_id"),
        # Round 67: customer match was on Jefe's original list. It is not a
        # settable field: the terms are accepted in the Google Ads interface,
        # by a person, and no update can accept them on their behalf. So it
        # is read and shown, and no switch is offered that could not work.
        ("customerDataTerms",
         "customer.conversion_tracking_setting.accepted_customer_data_terms"),
        ("enhancedForLeads",
         "customer.conversion_tracking_setting.enhanced_conversions_for_leads_enabled")),
    "accountassets": (
        ("id", "asset.id"), ("text", "asset.name"),
        ("asset_type", "asset.type"),
        ("textAsset", "asset.text_asset.text"),
        ("linkText", "asset.sitelink_asset.link_text"),
        ("calloutText", "asset.callout_asset.callout_text"),
        ("snippetHeader", "asset.structured_snippet_asset.header"),
        ("snippetValues", "asset.structured_snippet_asset.values"),
        ("phoneNumber", "asset.call_asset.phone_number"),
        ("priceKind", "asset.price_asset.type"),
        ("promotionTarget", "asset.promotion_asset.promotion_target"),
        ("imageUrl", "asset.image_asset.full_size.url"),
        ("videoTitle", "asset.youtube_video_asset.youtube_video_title"),
        ("videoId", "asset.youtube_video_asset.youtube_video_id"),
        ("role", "customer_asset.field_type"),
        ("link_status", "customer_asset.status")),
    "campaignassets": (
        ("id", "asset.id"), ("text", "asset.name"),
        ("asset_type", "asset.type"),
        ("textAsset", "asset.text_asset.text"),
        ("linkText", "asset.sitelink_asset.link_text"),
        ("calloutText", "asset.callout_asset.callout_text"),
        ("snippetHeader", "asset.structured_snippet_asset.header"),
        ("snippetValues", "asset.structured_snippet_asset.values"),
        ("phoneNumber", "asset.call_asset.phone_number"),
        ("priceKind", "asset.price_asset.type"),
        ("promotionTarget", "asset.promotion_asset.promotion_target"),
        ("imageUrl", "asset.image_asset.full_size.url"),
        ("videoTitle", "asset.youtube_video_asset.youtube_video_title"),
        ("videoId", "asset.youtube_video_asset.youtube_video_id"),
        ("role", "campaign_asset.field_type"),
        ("link_status", "campaign_asset.status"),
        ("campaignId", "campaign.id"), ("campaign", "campaign.name"),
        ("campaignStatus", "campaign.status")),
    "adgroupassets": (
        ("id", "asset.id"), ("text", "asset.name"),
        ("asset_type", "asset.type"),
        ("textAsset", "asset.text_asset.text"),
        ("linkText", "asset.sitelink_asset.link_text"),
        ("calloutText", "asset.callout_asset.callout_text"),
        ("snippetHeader", "asset.structured_snippet_asset.header"),
        ("snippetValues", "asset.structured_snippet_asset.values"),
        ("phoneNumber", "asset.call_asset.phone_number"),
        ("priceKind", "asset.price_asset.type"),
        ("promotionTarget", "asset.promotion_asset.promotion_target"),
        ("imageUrl", "asset.image_asset.full_size.url"),
        ("videoTitle", "asset.youtube_video_asset.youtube_video_title"),
        ("videoId", "asset.youtube_video_asset.youtube_video_id"),
        ("role", "ad_group_asset.field_type"),
        ("link_status", "ad_group_asset.status"),
        ("adGroupId", "ad_group.id"), ("adgroup", "ad_group.name"),
        ("campaignId", "campaign.id"), ("campaign", "campaign.name"),
        ("campaignStatus", "campaign.status")),
    "assetperformance": (("id", "asset_field_type_view.field_type"),
                         ("field_type", "asset_field_type_view.field_type")),
    "neglists": (("id", "shared_set.id"), ("name", "shared_set.name"),
                 ("status", "shared_set.status"),
                 ("members", "shared_set.member_count"),
                 ("references", "shared_set.reference_count")),
}


# Per view: a last pass over a finished row, so a read layer can give a row a
# readable identity without changing what was asked of Google. Registered by
# manage_workspace_reads.install; empty by default.
ROW_REFINERS = {}


def _name_the_asset(row):
    """Google returns an asset id and, for most types, no name. The text a
    person recognizes is in the type specific message, so lead with that and
    fall back to the id only when there is genuinely nothing to show. A blank
    label is not an empty asset, and the two must not look alike."""
    values = row.get("snippetValues") or []
    snippet = None
    if row.get("snippetHeader"):
        listed = ", ".join(str(v) for v in values if v)
        snippet = f"{row['snippetHeader']}: {listed}" if listed \
            else str(row["snippetHeader"])
    chosen = next((str(v) for v in (
        row.get("text"),
        row.get("textAsset"),
        row.get("linkText"),
        row.get("calloutText"),
        snippet,
        row.get("phoneNumber"),
        row.get("videoTitle"),
        row.get("promotionTarget"),
        row.get("priceKind"),
    ) if v), None)
    if not chosen and row.get("imageUrl"):
        chosen = str(row["imageUrl"]).rstrip("/").rsplit("/", 1)[-1] or None
    if not chosen and row.get("videoId"):
        chosen = "YouTube video " + str(row["videoId"])
    row["text"] = chosen or (str(row.get("asset_type") or "Asset") + " "
                             + str(row.get("id") or ""))


for _view in ("assets", "accountassets", "campaignassets", "adgroupassets"):
    ROW_REFINERS[_view] = _name_the_asset


def _say_which_level(row):
    """Which level a value comes from, in Google's words rather than ours.

    Every field on this row is read on the client account, so that is what
    the row says about them. Conversion tracking is the one setting Google
    reports an owner for, and it reports it plainly: managed by this
    customer, managed by another one, or not tracked. When it is another
    one, the cross account id names it. When Google reports nothing, the row
    says the level was not reported, because a missing answer and 'this
    account' are different answers."""
    # 2026-09-14, from the live account: Google answered
    # CONVERSION_TRACKING_MANAGED_BY_SELF and this read said "not reported",
    # because the names here were invented rather than taken from Google's
    # enum. The guard did its job, it refused to guess, but a false unknown
    # is still wrong: Google had answered plainly and the row hid it. These
    # are the real values, and the manager cases name the manager rather
    # than blurring into one "somewhere else".
    status = str(row.get("conversionStatus") or "")
    cross = str(row.get("crossAccountConversionId") or "")
    named = f" ({cross})" if cross else ""
    if status == "CONVERSION_TRACKING_MANAGED_BY_SELF":
        level = "This account"
    elif status == "CONVERSION_TRACKING_MANAGED_BY_THIS_MANAGER":
        level = "The manager account it is linked to" + named
    elif status == "CONVERSION_TRACKING_MANAGED_BY_ANOTHER_MANAGER":
        level = "A different manager account" + named
    elif status == "NOT_CONVERSION_TRACKED":
        level = "Not tracked anywhere"
    else:
        level = "Not reported by Google"
    row["conversionLevel"] = level
    row["settingsLevel"] = "This account"
    terms = row.get("customerDataTerms")
    row["customerMatch"] = ("Terms accepted, customer match is available"
                            if terms is True else
                            "Terms not accepted, so customer match lists cannot "
                            "be used. A person accepts them in Google Ads; no "
                            "change here can do it for them."
                            if terms is False else
                            "Not reported by Google")


ROW_REFINERS["accountsettings"] = _say_which_level


def normalize(view, results, keys):
    """Rows for the table: the view's identity plus one value per chosen
    column, dug from Google's own row, absent staying absent (None)."""
    spec = _spec(view)
    keys = clean_columns(view, keys)
    by_key = {k: f for k, _l, f, _g in spec["columns"]}
    rows = []
    for r in results or []:
        row = {}
        for name, field in _IDENTITY[view]:
            v = _dig(r, field)
            row[name] = str(v) if name in ("id", "campaignId", "adGroupId") \
                and v is not None else v
        for k in keys:
            row[k] = _value(k, by_key[k], r)
        rows.append(row)
    refine = ROW_REFINERS.get(view)
    if refine:
        for row in rows:
            refine(row)
    return rows


def header_columns(view, keys):
    """The table header: the lead column first, then the chosen columns in
    the chosen order."""
    spec = _spec(view)
    lead_key, lead_label, _f = spec["lead"]
    labels = {k: lbl for k, lbl, _f, _g in spec["columns"]}
    out = [{"key": lead_key, "label": lead_label}]
    for k in clean_columns(view, keys):
        out.append({"key": k, "label": labels[k]})
    return out


def finish_why(rows: list, comparison: dict | None) -> None:
    """Turn each row's carried parts into the sentence, against the matched
    prior row. No prior row, no split: the cell says why instead."""
    try:
        import diagnose as _dg
    except ImportError:
        from portal import diagnose as _dg
    for r in rows:
        parts = r.get("why")
        if not isinstance(parts, dict):
            continue
        prev = (r.get("previous") or {}).get("why") if r.get("previous") else None
        if not (comparison or {}).get("state") == "complete":
            r["why"] = "Needs the comparison window."
        elif not isinstance(prev, dict):
            r["why"] = "New in this period; nothing to compare."
        else:
            d = _dg.decompose(parts, prev)
            # Round 112 (Codex R13): the whole sentence, offsets and the
            # caveat included; nothing is trimmed off for the table.
            r["why"] = d["sentence"] if d.get("state") == "complete" else d.get("reason", "")
        if isinstance(r.get("previous"), dict):
            r["previous"].pop("why", None)


def _norm_term(t: str) -> str:
    return " ".join("".join(ch if ch.isalnum() else " " for ch in str(t or "").lower()).split())


def brand_check(rows: list, brand_terms: list) -> None:
    """Round 111 (the HIT02 finding): a brand search inside a non brand
    campaign is cheap traffic that flatters the non brand numbers and
    competes with the brand campaign. A term matches a brand term with or
    without spaces ("example nonprofit" and "example_client"). A campaign counts as brand
    when its name says brand."""
    terms = [_norm_term(b) for b in brand_terms if _norm_term(b)]
    squashed = [b.replace(" ", "") for b in terms]
    for r in rows:
        if "brand" not in r and not terms:
            continue
        if not terms:
            r["brand"] = "Add brand terms to the business profile"
            continue
        t = _norm_term(r.get("term"))
        hit = any(b in t for b in terms) or any(b in t.replace(" ", "") for b in squashed)
        brand_campaign = "brand" in str(r.get("campaign") or "").lower()
        if hit and not brand_campaign:
            r["brand"] = "Brand term in a non brand campaign"
        elif hit:
            r["brand"] = "Brand term, brand campaign"
        elif brand_campaign:
            r["brand"] = "Non brand term in the brand campaign"
        else:
            r["brand"] = "Not brand"


def cell_format(key):
    """How the browser should render a column: rate (fraction to percent),
    money (two decimals), or plain."""
    if key in ("why", "brand", "crm_rank"):
        return "text"
    if key == "cost_per_won":
        return "money"
    if key in _RATE_KEYS:
        return "rate"
    if key in _MICROS_KEYS or key in ("conv_value", "all_conv_value",
                                      "value_per_conv"):
        return "money"
    return "plain"

# September workspace v2 read extensions.
import sys as _sys
try:
    import manage_workspace_reads as _mwr
except ImportError:
    from portal import manage_workspace_reads as _mwr
_mwr.install(_sys.modules[__name__])
