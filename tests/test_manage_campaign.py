"""Manage Campaign, round 50 (Jefe): rebuilt to the real spec.

Pure functions in a registry, no network. What is covered:
  * Every view compiles a GAQL that carries its identity, the chosen columns,
    the standing WHERE clauses, DURING for dated views, and an ORDER BY.
  * The drill-down scopes validate as numeric ids (or the id~id pair for the
    keyword scope) and refuse anything else; a view refuses a scope it does
    not accept.
  * Cost-shaped metrics convert from micros; value metrics do not; a missing
    value is None (rendered as a dash), never zero.
  * The lead column is always shown first and cannot be dropped from a saved
    column order; unknown column keys are refused so a saved order can never
    smuggle a field into a query.
  * The GA4 group on Keywords adds no fields, and the note tells the operator
    where the read lives.
  * The nav points at /manage (its own page under Google Ads on the rail),
    not at Create campaign.

Run: python3 tests/test_manage_campaign.py
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "portal"))

import manage_campaign as M  # noqa: E402

FAILS = []


def check(name, fn):
    try:
        fn(); print(f"  pass  {name}")
    except AssertionError as e:
        FAILS.append(name); print(f"  FAIL  {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILS.append(name); print(f"  ERROR {name}: {type(e).__name__}: {e}")


def refuses(fn, contains=""):
    try:
        fn()
    except M.ManageError as e:
        assert contains.lower() in str(e).lower(), f"wrong reason: {e}"
        return
    raise AssertionError("expected ManageError, nothing raised")


# --- query builders ---------------------------------------------------------

def t_every_view_has_identity_lead_and_columns():
    for v in M.VIEWS:
        spec = M.VIEWS[v]
        assert spec["identity"], f"{v} has no identity"
        assert spec["lead"], f"{v} has no lead column"
        assert spec["columns"] or v == "neglists", f"{v} has no columns"
        cols = M.available_columns(v)
        assert cols[0].get("lead") is True, f"{v} lead is not first"


def t_campaigns_query_reads_campaign_resource():
    q = M.build_query("campaigns", ["status", "impressions", "cost"])
    assert "FROM campaign" in q
    assert "campaign.id" in q and "campaign.name" in q
    assert "metrics.cost_micros" in q
    assert "DURING LAST_30_DAYS" in q and "ORDER BY campaign.name" in q


def t_adgroups_scoped_by_campaign_id():
    q = M.build_query("adgroups", ["impressions"], scope={"campaignId": "7"})
    assert "FROM ad_group" in q and "campaign.id = 7" in q


def t_adgroups_refuses_a_string_scope():
    refuses(lambda: M.build_query("adgroups", [],
                                  scope={"campaignId": "1 OR 1=1"}), "numeric")


def t_a_view_refuses_a_scope_it_does_not_accept():
    refuses(lambda: M.build_query("campaigns", [],
                                  scope={"adGroupId": "5"}), "does not take")


def t_keywords_scoped_by_ad_group():
    q = M.build_query("keywords", ["quality_score"], scope={"adGroupId": "9"})
    assert "FROM keyword_view" in q and "ad_group.id = 9" in q
    assert "ad_group_criterion.negative = false" in q
    assert "quality_info.quality_score" in q


def t_searchterms_scoped_by_one_keyword_ref():
    q = M.build_query("searchterms", ["impressions"],
                      scope={"keywordRef": "9~11"}, customer_id="1234567890")
    assert "FROM search_term_view" in q
    assert ("segments.keyword.ad_group_criterion = "
            "'customers/1234567890/adGroupCriteria/9~11'") in q


def t_searchterms_refuses_a_malformed_keyword_ref():
    refuses(lambda: M.build_query("searchterms", [],
                                  scope={"keywordRef": "bogus"},
                                  customer_id="1234567890"), "adGroupId~criterionId")


def t_neglists_reads_the_shared_set_and_has_no_dates():
    q = M.build_query("neglists", M.default_columns("neglists"))
    assert "FROM shared_set" in q and "shared_set.type = 'NEGATIVE_KEYWORDS'" in q
    assert "DURING" not in q


def t_assets_chips_filter_by_field_type_or_asset_type():
    """2026-09-14 (Jefe): "it has to be able to filter by what asset I want to
    look for. Right now, I can't do that."

    This test previously asserted that a role chip on the library view
    compiled to asset_field_type_view.field_type while reading FROM asset.
    That is invalid GAQL and Google could only refuse it, so the test was
    pinning a broken filter in place. The role belongs to the resource that
    holds the link, and each level names it differently.

    The library has no role to filter on at all: an asset owns no serving
    role until something uses it, and the same image is a marketing image in
    one campaign and a logo in another. So the library takes kind filters and
    says plainly why it cannot take a role one."""
    q = M.build_query("assets", ["policy"], chips=["IMAGE"])
    assert "asset.type IN (IMAGE)" in q
    assert "asset_field_type_view" not in q, "the incompatible resource is back"
    refuses(lambda: M.build_query("assets", ["policy"], chips=["HEADLINE"]),
            "owns no serving role")

    # Each level compiles the same chip against its own field.
    for view, field in (("accountassets", "customer_asset.field_type"),
                        ("campaignassets", "campaign_asset.field_type"),
                        ("adgroupassets", "ad_group_asset.field_type")):
        q = M.build_query(view, ["role", "link_status"],
                          chips=["HEADLINE", "IMAGE"], customer_id="123")
        assert f"{field} IN (HEADLINE, LONG_HEADLINE)" in q, q
        assert "asset.type IN (IMAGE)" in q


def t_every_filtered_field_is_also_selected(a=None):
    """2026-09-14, live: the ad group level asset view could not be read at
    all. The ACTIVE filter excludes children of a removed campaign, and GAQL
    refuses a WHERE on a field the SELECT does not carry: "The following
    field must be present in SELECT clause: 'campaign.status'." The campaign
    level view happened to select it and this one did not, so the two were
    one line apart and only one of them worked.

    The rule is not uniform, and it would be wrong to pretend otherwise: the
    campaigns, adgroups, ads and keywords views all filter on campaign.status
    without selecting it and were verified working against the live account
    on the same day. Google enforces it on the asset link resources and not on
    those, so this asserts what Google actually demanded rather than a tidier
    rule it does not apply.

    This checks the finished query rather than the view registry, because the
    filter is added after the registry has had its say."""
    import importlib, sys, os
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'portal'))
    reads = importlib.import_module('manage_workspace_reads')
    for view in ('accountassets', 'campaignassets', 'adgroupassets'):
        for status in ('ACTIVE', 'ENABLED', 'PAUSED', 'ALL', 'REMOVED'):
            q, _k, _c, _n, _o = reads.prepare(
                M, view, M.default_columns(view), {}, None,
                'LAST_30_DAYS', '123', status=status)
            select = q[len('SELECT '):q.index(' FROM ')]
            where = q[q.index('WHERE') + 5:q.index('ORDER BY')] if 'WHERE' in q else ''
            for token in ('campaign.status', 'ad_group.status',
                          'ad_group_ad.status', 'ad_group_criterion.status',
                          'customer_asset.status', 'campaign_asset.status',
                          'ad_group_asset.status'):
                if token in where:
                    assert token in select, \
                        f'{view}/{status} filters on {token} without selecting it'


def t_an_asset_link_carries_its_level_its_role_and_whether_it_serves():
    """2026-09-14 (Jefe): "you see approved, but it has to have account level
    asset, a campaign level asset. If it's enabled, if it's paused."

    Approved is Google's policy verdict on the asset. Serving is whether the
    link is switched on. They are different questions with different answers,
    and the old view showed only the first, so an asset that was approved and
    paused read as fine. The link resource is also the only place the level
    exists: the asset resource cannot say where anything serves."""
    for view, resource, status_field in (
            ("accountassets", "customer_asset", "customer_asset.status"),
            ("campaignassets", "campaign_asset", "campaign_asset.status"),
            ("adgroupassets", "ad_group_asset", "ad_group_asset.status")):
        q = M.build_query(view, M.default_columns(view), scope={},
                          customer_id="123")
        assert f"FROM {resource}" in q, q
        assert status_field in q, "the serving switch is missing"
        assert "asset.policy_summary.approval_status" in q, "policy is missing"
        assert f"{resource}.field_type" in q, "the role is missing"
        # The label still comes from the asset's own text, not an id.
        assert "asset.sitelink_asset.link_text" in q

    row = {"campaignAsset": {"fieldType": "SITELINK", "status": "PAUSED"},
           "campaign": {"id": "7", "name": "Brand"},
           "asset": {"id": "9", "type": "SITELINK",
                     "sitelinkAsset": {"linkText": "Apply now"},
                     "policySummary": {"approvalStatus": "APPROVED"}}}
    out = M.normalize("campaignassets", [row], ["role", "link_status", "policy"])[0]
    assert out["text"] == "Apply now"
    assert out["role"] == "SITELINK"
    assert out["link_status"] == "PAUSED"
    assert out["policy"] == "APPROVED", "approved and paused are both true here"
    assert out["campaign"] == "Brand"


def t_chips_only_apply_to_assets():
    refuses(lambda: M.build_query("campaigns", [], chips=["IMAGE"]),
            "does not take asset")


def t_an_unknown_column_key_is_refused():
    refuses(lambda: M.build_query("campaigns", ["bogus"]), "unknown column")


def t_an_unknown_range_is_refused():
    """2026-09-14, from the audit: TODAY used to be the example of an
    unsupported range, and that was the finding. Five ranges were offered and
    none of them was yesterday, which is the most common question in a paid
    media day.

    Round 146: this test used to accept LAST_90_DAYS as one of Google's names,
    and it is not one (Google's DURING stops at LAST_30_DAYS), so the table's
    "Last 90 days" asked Google for a range it refuses. DURING now only ever
    carries Google's own names; anything longer is an explicit window."""
    refuses(lambda: M.build_query("keywords", [], date_range="LAST_FORTNIGHT"),
            "unsupported date range")
    refuses(lambda: M.build_query("keywords", [], date_range="2026-01-01"),
            "unsupported date range")
    refuses(lambda: M.build_query("keywords", [], date_range="LAST_90_DAYS"),
            "unsupported date range")
    refuses(lambda: M.build_query("keywords", [], date_range="2026-09-30..2026-09-01"),
            "unsupported date range")
    for supported in ("TODAY", "YESTERDAY", "LAST_7_DAYS", "LAST_14_DAYS",
                      "LAST_30_DAYS", "THIS_WEEK_SUN_TODAY",
                      "LAST_WEEK_SUN_SAT", "THIS_MONTH", "LAST_MONTH"):
        q = M.build_query("keywords", [], date_range=supported)
        assert f"segments.date DURING {supported}" in q, supported
    q = M.build_query("keywords", [], date_range="2026-07-04..2026-10-01")
    assert "segments.date BETWEEN '2026-07-04' AND '2026-10-01'" in q and "DURING" not in q


def t_the_date_controls_presets_resolve_to_what_google_takes():
    """Round 146: the one date control's presets. Google's own name where it
    has one; Last 28 days, Last 90 days, This month (through yesterday) and a
    range of your own as explicit windows on the account's date, which is read
    only when a window has to be dated."""
    asked = []

    def today():
        asked.append(1)
        return "2026-10-02"
    for preset, google in (("yesterday", "YESTERDAY"), ("7", "LAST_7_DAYS"), ("14", "LAST_14_DAYS"),
                           ("30", "LAST_30_DAYS"), ("last_month", "LAST_MONTH"), ("today", "TODAY"),
                           ("LAST_30_DAYS", "LAST_30_DAYS")):
        assert M.resolve_range(preset, today) == google, preset
    assert not asked, "a range Google names is never dated here"
    assert M.resolve_range("28", today) == "2026-09-04..2026-10-01"
    assert M.resolve_range("90", today) == "2026-07-04..2026-10-01"
    assert M.resolve_range("LAST_90_DAYS", today) == "2026-07-04..2026-10-01", "a range saved before round 146"
    assert M.resolve_range("this_month", today) == "2026-10-01..2026-10-01"
    assert M.resolve_range("custom", today, "2026-09-01", "2026-09-15") == "2026-09-01..2026-09-15"
    assert M.resolve_range("custom", today, "2026-09-20", "2026-10-02") == "2026-09-20..2026-10-02", "through today"
    refuses(lambda: M.resolve_range("custom", today, "2026-09-15", "2026-09-01"), "choose a range")
    refuses(lambda: M.resolve_range("custom", today, "nope", "2026-09-01"), "choose a range")
    refuses(lambda: M.resolve_range("fortnight", today), "unsupported date range")
    cur, prev, equal = M.comparison_windows("2026-09-04..2026-10-01", "2026-10-02")
    assert (cur, prev, equal) == ("2026-09-04..2026-10-01", "2026-08-07..2026-09-03", True)
    refuses(lambda: M.comparison_windows("2026-09-20..2026-10-02", "2026-10-02"), "still filling")
    q = M.build_query("keywords", [], date_range="2026-09-04..2026-10-01")
    prior = M.previous_period_query(q, "2026-09-04..2026-10-01", prev)
    assert "BETWEEN '2026-08-07' AND '2026-09-03'" in prior and "2026-09-04" not in prior


def t_default_columns_are_a_starting_set_not_empty():
    for v in M.VIEWS:
        if v == "neglists":
            continue
        assert M.default_columns(v), f"{v} has no default columns"


# --- normalizers ------------------------------------------------------------

def t_campaign_row_carries_identity_plus_chosen_columns():
    res = [{"campaign": {"id": "7", "name": "Brand", "status": "ENABLED",
                         "advertisingChannelType": "SEARCH"},
            "metrics": {"impressions": "100", "costMicros": "2500000",
                        "conversionsValue": 50.0}}]
    row = M.normalize("campaigns", res,
                      ["status", "impressions", "cost", "conv_value"])[0]
    assert row["id"] == "7" and row["name"] == "Brand"
    assert row["impressions"] == "100"
    assert row["cost"] == 2.5, "cost converts from micros"
    assert row["conv_value"] == 50.0, "value metrics are not micros"


def t_a_missing_metric_is_none_not_zero():
    res = [{"campaign": {"id": "1", "name": "X"}, "metrics": {"impressions": "1"}}]
    row = M.normalize("campaigns", res, ["impressions", "clicks", "cost"])[0]
    assert row["clicks"] is None and row["cost"] is None


def t_keyword_row_carries_ad_group_and_campaign_identity_for_drill_down():
    res = [{"adGroupCriterion": {
                "criterionId": "11",
                "keyword": {"text": "buy shoes", "matchType": "PHRASE"},
                "status": "ENABLED",
                "qualityInfo": {"qualityScore": 7}},
            "adGroup": {"id": "9", "name": "Shoes"},
            "campaign": {"id": "5", "name": "Brand"},
            "metrics": {"searchImpressionShare": 0.42}}]
    row = M.normalize("keywords", res, ["quality_score", "search_is"])[0]
    assert row["id"] == "11" and row["adGroupId"] == "9" and row["campaignId"] == "5"
    assert row["keyword"] == "buy shoes"
    assert row["quality_score"] == 7
    assert row["search_is"] == 0.42


# --- columns + saved order -------------------------------------------------

def t_clean_columns_dedupes_and_drops_the_lead():
    keys = M.clean_columns("campaigns",
                           ["name", "status", "status", "impressions"])
    assert keys == ["status", "impressions"], keys


def t_clean_columns_refuses_unknown_keys():
    refuses(lambda: M.clean_columns("campaigns", ["evil"]), "unknown column")


def t_header_columns_puts_the_lead_first():
    hdr = M.header_columns("adgroups", ["status", "impressions"])
    assert hdr[0]["key"] == "name" and hdr[0]["label"] == "Ad group"
    assert [c["key"] for c in hdr[1:]] == ["status", "impressions"]


def t_ga4_note_still_belongs_to_the_keywords_view():
    assert M.VIEWS["keywords"]["note"] == M.GA4_UNAVAILABLE
    assert "linked GA4 property" in M.GA4_UNAVAILABLE


def t_cell_format_declares_rate_money_or_plain():
    assert M.cell_format("ctr") == "rate"
    assert M.cell_format("cost") == "money"
    assert M.cell_format("status") == "plain"


# --- host + navigation ------------------------------------------------------

def t_render_body_accepts_every_manage_open_mode():
    host = open(os.path.join(ROOT, "portal", "studio_host.py")).read()
    for m in ("manage", "campaigns", "adgroups", "keywords",
              "searchterms", "assets", "audience", "neglists"):
        assert f'"{m}"' in host, f"render_body allowlist missing {m}"


def t_manage_campaign_is_on_the_rail_under_google_ads():
    ws = open(os.path.join(ROOT, "portal", "workspace.py")).read()
    assert "/manage" in ws
    # Round 174: the rail draws Google Ads' entries from platform_registry.py.
    import sys as _sys
    _sys.path.insert(0, os.path.join(ROOT, "portal"))
    import workspace as _W
    # Round 246 (Jefe, Option 1: one menu): on /manage the rail is Google
    # Ads' menu, Manage campaign marked, for someone who is not the agency too.
    import ads_platforms as _AP
    nav = _W.navigation("/c/acme/manage", "acme", "", "", True, "", connected=["gads"], agency=False,
                        platform_menu=_AP.menu("gads", "acme", "manage", agency=False))
    assert "href='/c/acme/manage' data-axnav-item='manage' class='on'" in nav
    app = open(os.path.join(ROOT, "portal", "app.py")).read()
    assert '(studio|manage|optimize)$"), lambda m: ("gads", m.group(1))' in app


def t_the_manage_page_is_its_own_route_not_studio():
    app = open(os.path.join(ROOT, "portal", "app.py")).read()
    assert "@app.get(\"/c/<slug>/manage\")" in app
    assert "render_manage_body" in app
    # The old horizontal-tab route is gone (or repointed to /manage).
    assert "studio?open=assets" not in app


# --- round 51: inline page, Google-style column picker, named saved sets ---

def t_manage_page_is_inline_not_a_modal():
    host = open(os.path.join(ROOT, "portal", "studio_host.py")).read()
    body = host.split("def render_manage_body")[1].split("def render_library_body")[0]
    # The page mounts an inline root, not a studio dialog.
    assert "manage-root" in body, "render_manage_body has no inline mount"
    assert "manage-data" in body and "bootManage" in open(os.path.join(ROOT, "portal", "static", "manage.js")).read(), \
        "inline app has no external bootstrap"
    # No studio dialog wrapper for this page.
    assert "sd-modal" not in body and "studio-dialog" not in body, \
        "render_manage_body still opens the page inside a modal"


def t_manage_static_bundle_is_on_the_deployed_manifest():
    ws = open(os.path.join(ROOT, "portal", "workspace.py")).read()
    assert '"static/manage.js"' in ws, "manage.js is not on DEPLOYED_FILES"
    assert '"static/manage.css"' in ws, "manage.css is not on DEPLOYED_FILES"
    app = open(os.path.join(ROOT, "portal", "app.py")).read()
    # The /manage page loads its own JS and CSS.
    assert "manage.js" in app and "manage.css" in app, \
        "the /manage route does not load the manage bundle"


def t_manage_js_is_inline_and_has_no_modal_or_popup():
    js = open(os.path.join(ROOT, "portal", "static", "manage.js")).read()
    # Public boot API the host boots into.
    assert "SeptemberManage" in js and "mount" in js, \
        "manage.js does not expose SeptemberManage.mount"
    # No popup, no window.open, no alert.
    for word in ("window.open(", "alert(", ".showModal(", "sd-modal"):
        assert word not in js, f"manage.js still uses {word!r}"
    # The nine doors (audit + queue open the studio, seven are data views here).
    for door in ("audit", "queue", "campaigns", "adgroups", "keywords",
                 "searchterms", "assets", "audience", "neglists"):
        assert door in js, f"manage.js has no door for {door}"
    # Google-style column picker: groups accordion, remove column, save set, apply set.
    for hook in ("data-mc-colcheck", "data-mc-remove-col", "data-mc-save-set",
                 "data-mc-apply-set", "data-mc-delete-set", "data-mc-move"):
        assert hook in js, f"the column picker is missing {hook}"


def t_save_manage_columns_saves_a_named_set_and_returns_it():
    import studio_host as sh
    host = sh.StudioHost.__new__(sh.StudioHost)
    host._client_row = lambda slug: {"client_slug": slug}
    store = {}
    host._read_manage_prefs = lambda slug, actor: store.get((slug, actor), {})
    def write(slug, actor, held): store[(slug, actor)] = held
    host._write_manage_prefs = write
    out = host.save_manage_columns(
        "demo", "actor@x", "campaigns",
        ["status", "impressions", "clicks"], save_as="Weekly review", if_version=0)
    assert out.get("saved") is True, out
    assert out["name"] == "Weekly review", out
    # The lead column is not part of a saved set (it is always shown first).
    assert "name" not in out["columns"], "saved set carried the lead column"
    saved = store[("demo", "actor@x")]["sets"]["campaigns"]
    assert saved == [{"name": "Weekly review",
                      "columns": ["status", "impressions", "clicks"]}]


def t_save_manage_columns_refuses_an_unnamed_or_overlong_name():
    import studio_host as sh
    host = sh.StudioHost.__new__(sh.StudioHost)
    host._client_row = lambda slug: {"client_slug": slug}
    host._read_manage_prefs = lambda *a, **k: {}
    host._write_manage_prefs = lambda *a, **k: None
    for bad in ("  ", "x" * 81):
        try:
            host.save_manage_columns("demo", "a", "campaigns", ["status"], save_as=bad, if_version=0)
        except sh.StudioDenied as e:
            assert e.status == 400, f"wrong status {e.status}"
            continue
        raise AssertionError(f"expected refusal for name {bad!r}")


def t_save_manage_columns_deletes_a_named_set():
    import studio_host as sh
    host = sh.StudioHost.__new__(sh.StudioHost)
    host._client_row = lambda slug: {"client_slug": slug}
    store = {("demo", "actor@x"): {"columns": {},
             "sets": {"campaigns": [
                 {"name": "A", "columns": ["status"]},
                 {"name": "B", "columns": ["clicks"]}]}}}
    host._read_manage_prefs = lambda slug, actor: store.get((slug, actor), {})
    def write(slug, actor, held): store[(slug, actor)] = held
    host._write_manage_prefs = write
    out = host.save_manage_columns(
        "demo", "actor@x", "campaigns", None, delete_set="A", if_version=0)
    assert out.get("deleted") is True
    assert out["sets"] == [{"name": "B", "columns": ["clicks"]}]


def t_manage_meta_returns_saved_columns_named_sets_and_groups():
    import studio_host as sh
    host = sh.StudioHost.__new__(sh.StudioHost)
    host._client_row = lambda slug: {"client_slug": slug}
    host._read_manage_prefs = lambda slug, actor: {
        "columns": {"campaigns": ["status", "clicks"]},
        "sets": {"campaigns": [{"name": "Weekly", "columns": ["clicks"]}]},
    }
    meta = host.manage_meta("demo", "actor@x")
    assert meta["saved"]["campaigns"] == ["status", "clicks"]
    assert meta["sets"]["campaigns"][0]["name"] == "Weekly"
    cols = meta["views"]["campaigns"]["available"]
    # Column definitions the picker groups by (Attributes / Performance / etc).
    assert all("group" in c for c in cols)
    assert meta["views"]["campaigns"]["leadKey"] == "name"


# --- round 52: server rendered picker + no popup path anywhere ---

def t_manage_body_renders_the_picker_server_side_no_js_required():
    host = open(os.path.join(ROOT, "portal", "studio_host.py")).read()
    body = host.split("def render_manage_body")[1].split("def render_library_body")[0]
    # The picker tiles are rendered in Python, inside manage-root, so they
    # show before any JS loads. Names of the seven data-view doors.
    for door in ("Campaign view", "Ad group view", "Keywords",
                 "Search Terms", "Assets", "Audience", "Negative keyword lists"):
        assert door in body, f"the server-rendered picker is missing {door!r}"
    # Round 141: the fourteen check audit and its queue are retired; the
    # picker's Account audit door opens the Audit page.
    assert '"ads-audit"' in body and 'ads_audit_href(slug)' in body, \
        "the server-rendered picker is missing the Account audit door"
    assert '("queue"' not in body, "the retired review queue is still a door"
    # Data-view doors link to /manage?open=<view>, so a click works with no JS.
    assert '/manage?open={mode}' in body or "'/manage?open='" in body \
        or "?open=' + mode" in body or '/manage?open=' in body, \
        "the data-view doors do not link to /manage?open=<view>"


def t_google_studio_js_has_no_manage_route_or_popup_path():
    js = open(os.path.join(ROOT, "portal", "static", "google-studio.js")).read()
    # The routes map must not map any manage variant to a studio mode: any
    # such entry re-opens the popup Jefe explicitly rejected.
    routes = js.split("const routes=")[1].split("};")[0]
    for bad in ("manage:", "'manage-assets'", "'manage-keywords'"):
        assert bad not in routes, \
            f"google-studio.js still routes {bad!r} to a modal"
    # open() bounces manage to the inline page, so nothing can open the popup
    # even if a caller passes a manage mode.
    assert "MANAGE_MODES.includes(next)" in js and "window.location.assign" in js, \
        "google-studio.js open() no longer redirects manage modes to /manage"


def t_host_manage_view_reports_unavailable_with_cause_on_a_failed_read():
    import studio_host
    host = studio_host.StudioHost.__new__(studio_host.StudioHost)
    host._client_row = lambda slug: {"client_slug": slug,
                                     "gads_customer_id": "123-456-7890"}
    orig = studio_host._gads_search
    studio_host._gads_search = (lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("account read blew up")))
    try:
        out = host.manage_view("demo", "actor@x", "campaigns", {})
    finally:
        studio_host._gads_search = orig
    assert out["state"] == "unavailable"
    assert out["rows"] == [], "a failed read is never an empty table"
    assert "blew up" in out["error"]



def t_r109_comparison_windows_are_the_finished_days_before_the_range():
    import manage_campaign as mc
    # Friday 2026-09-18. Google's LAST_N_DAYS end yesterday.
    assert mc.comparison_windows("LAST_30_DAYS", "2026-09-18") == ("2026-08-19..2026-09-17", "2026-07-20..2026-08-18", True)
    assert mc.comparison_windows("YESTERDAY", "2026-09-18") == ("2026-09-17..2026-09-17", "2026-09-16..2026-09-16", True)
    # The last complete Sunday to Saturday week, and the one before it; on a
    # Sunday last week ended yesterday.
    assert mc.comparison_windows("LAST_WEEK_SUN_SAT", "2026-09-18") == ("2026-09-06..2026-09-12", "2026-08-30..2026-09-05", True)
    assert mc.comparison_windows("LAST_WEEK_SUN_SAT", "2026-09-20") == ("2026-09-13..2026-09-19", "2026-09-06..2026-09-12", True)
    # Calendar months are unequal, and the reply says so.
    assert mc.comparison_windows("LAST_MONTH", "2026-09-18") == ("2026-08-01..2026-08-31", "2026-07-01..2026-07-31", False)
    assert mc.comparison_windows("LAST_MONTH", "2026-03-10")[1] == "2026-01-01..2026-01-31"
    for partial in ("TODAY", "THIS_WEEK_SUN_TODAY", "THIS_MONTH"):
        try:
            mc.comparison_windows(partial, "2026-09-18")
        except mc.ManageError as exc:
            assert "still filling" in str(exc), exc
        else:
            raise AssertionError(partial + " compared a partial range")
    try:
        mc.comparison_windows("LAST_30_DAYS", "")
    except mc.ManageError as exc:
        assert "did not report its own date" in str(exc)
    else:
        raise AssertionError("no account date, still compared")


def t_r109_the_prior_query_is_the_same_read_over_the_window_before():
    import manage_campaign as mc
    q = mc.build_query("campaigns", ["cost", "ctr"], date_range="LAST_7_DAYS", customer_id="1")
    prior = mc.previous_period_query(q, "LAST_7_DAYS", "2026-09-04..2026-09-10")
    assert "DURING" not in prior and "segments.date BETWEEN '2026-09-04' AND '2026-09-10'" in prior
    assert prior.replace("segments.date BETWEEN '2026-09-04' AND '2026-09-10'", "segments.date DURING LAST_7_DAYS") == q
    undated = mc.build_query("neglists", [], customer_id="1")
    try:
        mc.previous_period_query(undated, "LAST_7_DAYS", "2026-09-04..2026-09-10")
    except mc.ManageError as exc:
        assert "no single date range" in str(exc)
    else:
        raise AssertionError("an undated read was rewritten")
    assert mc.metric_keys("campaigns", ["status", "channel", "cost", "ctr", "roas", "search_is"]) == ["cost", "ctr", "roas", "search_is"]


def t_r109_conv_value_per_cost_is_read_as_its_two_fields_and_computed():
    import manage_campaign as mc
    q = mc.build_query("campaigns", ["roas"], date_range="LAST_30_DAYS", customer_id="1")
    assert "metrics.conversions_value" in q and "metrics.cost_micros" in q
    assert mc.cell_format("roas") == "plain"
    assert {"key": "roas", "label": "Conv. value / cost", "group": "Conversions"} in mc.available_columns("campaigns")
    assert "roas" not in mc.default_columns("campaigns"), "the default set is unchanged"
    rows = mc.normalize("campaigns", [
        {"campaign": {"id": "1", "name": "A"}, "metrics": {"conversionsValue": 250.0, "costMicros": "100000000"}},
        {"campaign": {"id": "2", "name": "B"}, "metrics": {"conversionsValue": 9.0, "costMicros": "0"}},
        {"campaign": {"id": "3", "name": "C"}, "metrics": {"costMicros": "5000000"}},
    ], ["roas"])
    assert [r["roas"] for r in rows] == [2.5, None, None], rows


def _r109_host(searches):
    """A host whose Google read answers from `searches`: a list of
    (substring, results or exception) matched against the query in order."""
    import studio_host
    host = studio_host.StudioHost.__new__(studio_host.StudioHost)
    host._client_row = lambda slug: {"client_slug": slug, "gads_customer_id": "123-456-7890"}
    studio_host.StudioHost._clock_cache = {}
    seen = []
    def search(client, query, timeout=None):
        seen.append(query)
        for needle, answer in searches:
            if needle in query:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise AssertionError("unexpected query " + query)
    return host, studio_host, search, seen


def t_r109_manage_view_attaches_the_window_before_row_for_row():
    host, studio_host, search, seen = _r109_host([
        ("FROM customer", [{"customer": {"timeZone": "America/Los_Angeles"}}]),
        ("DURING LAST_30_DAYS", [
            {"campaign": {"id": "1", "name": "A", "status": "ENABLED"}, "metrics": {"costMicros": "200000000", "ctr": 0.12, "conversions": 20.0}},
            {"campaign": {"id": "2", "name": "B", "status": "PAUSED"}, "metrics": {"costMicros": "50000000", "ctr": 0.05, "conversions": 1.0}},
        ]),
        ("segments.date BETWEEN", [
            {"campaign": {"id": "1", "name": "A", "status": "ENABLED"}, "metrics": {"costMicros": "100000000", "ctr": 0.10, "conversions": 25.0}},
        ]),
    ])
    orig = studio_host._gads_search; studio_host._gads_search = search
    try:
        out = host.manage_view("demo", "actor@x", "campaigns", {"columns": ["status", "cost", "ctr", "conversions"], "dateRange": "LAST_30_DAYS"})
    finally:
        studio_host._gads_search = orig
    assert out["state"] == "complete"
    cmp = out["comparison"]
    # Round 127 (Jefe): Why it moved is a standard column on every ad
    # platform, so the prior read carries its parts too; the sentence is
    # made against them and the parts never reach the row's previous values.
    assert cmp["state"] == "complete" and cmp["metrics"] == ["cost", "ctr", "conversions", "why"], cmp
    assert cmp["equalLength"] is True and cmp["matched"] == 1 and cmp["priorRows"] == 1
    a, b = out["rows"]
    assert a["previous"] == {"cost": 100.0, "ctr": 0.10, "conversions": 25.0}, a
    assert "previous" not in b, "a row with no prior row says nothing, it does not invent zeros"
    # the prior read is the same query on the window before, and the clock read once
    assert sum("FROM customer" in q for q in seen) == 1 and sum("BETWEEN" in q for q in seen) == 1
    # the clock is kept: a second load does not ask the account for its timezone again
    studio_host._gads_search = search
    try:
        host.manage_view("demo", "actor@x", "campaigns", {"columns": ["cost"], "dateRange": "LAST_7_DAYS"})
    finally:
        studio_host._gads_search = orig
    assert sum("FROM customer" in q for q in seen) == 1


def t_r109_no_comparison_is_said_with_its_reason_and_the_rows_stand():
    rows = [{"campaign": {"id": "1", "name": "A", "status": "ENABLED"}, "metrics": {"costMicros": "200000000"}}]
    # a partial range: refused with the reason, no second read attempted
    host, studio_host, search, seen = _r109_host([
        ("FROM customer", [{"customer": {"timeZone": "America/Los_Angeles"}}]),
        ("DURING THIS_MONTH", rows)])
    orig = studio_host._gads_search; studio_host._gads_search = search
    try:
        out = host.manage_view("demo", "actor@x", "campaigns", {"columns": ["cost"], "dateRange": "THIS_MONTH"})
    finally:
        studio_host._gads_search = orig
    assert out["state"] == "complete" and out["rows"][0]["cost"] == 200.0
    assert out["comparison"]["state"] == "unavailable" and "still filling" in out["comparison"]["reason"]
    assert not any("BETWEEN" in q for q in seen)
    # the prior read fails: the table is the single read, and the reason is named
    host, studio_host, search, seen = _r109_host([
        ("FROM customer", [{"customer": {"timeZone": "America/Los_Angeles"}}]),
        ("DURING LAST_30_DAYS", rows),
        ("segments.date BETWEEN", RuntimeError("quota exhausted"))])
    studio_host._gads_search = search
    try:
        out = host.manage_view("demo", "actor@x", "campaigns", {"columns": ["cost"], "dateRange": "LAST_30_DAYS"})
    finally:
        studio_host._gads_search = orig
    assert out["state"] == "complete" and out["rows"][0]["cost"] == 200.0 and "previous" not in out["rows"][0]
    assert out["comparison"]["state"] == "unavailable" and "quota exhausted" in out["comparison"]["reason"]
    # no timezone from the account: refused, never the server's date
    host, studio_host, search, seen = _r109_host([
        ("FROM customer", [{"customer": {}}]),
        ("DURING LAST_30_DAYS", rows)])
    studio_host._gads_search = search
    try:
        out = host.manage_view("demo", "actor@x", "campaigns", {"columns": ["cost"], "dateRange": "LAST_30_DAYS"})
    finally:
        studio_host._gads_search = orig
    assert out["comparison"]["state"] == "unavailable" and "timezone" in out["comparison"]["reason"]
    # an undated view has no comparison and says so
    host, studio_host, search, seen = _r109_host([
        ("FROM shared_set", [])])
    studio_host._gads_search = search
    try:
        out = host.manage_view("demo", "actor@x", "neglists", {})
    finally:
        studio_host._gads_search = orig
    assert out["comparison"]["state"] == "none"


def t_children_of_a_removed_campaign_are_not_active(a=None):
    """2026-09-14 (Jefe): an ad group whose campaign was removed kept showing
    under "Enabled and paused", where it read as live. It can neither serve nor
    be changed, and Google refuses any operation on it. A filter that means
    "still in play" now excludes it; All statuses and Removed still return it,
    so the row is narrowed out of "active", never hidden from someone looking
    for it."""
    try:
        import manage_workspace_reads as mwr
    except ImportError:
        from portal import manage_workspace_reads as mwr
    guard = "campaign.status != 'REMOVED'"
    for view in ("adgroups", "ads", "keywords"):
        for status in ("ACTIVE", "ENABLED", "PAUSED"):
            q = mwr.prepare(M, view, ["cost"], {}, [], "LAST_30_DAYS", "123",
                            status=status)[0]
            assert guard in q, f"{view}/{status} does not exclude a removed parent"
        for status in ("ALL", "REMOVED"):
            q = mwr.prepare(M, view, ["cost"], {}, [], "LAST_30_DAYS", "123",
                            status=status)[0]
            assert guard not in q, f"{view}/{status} must still return them"
    # A campaign is nobody's child; the guard would be a tautology there.
    q = mwr.prepare(M, "campaigns", ["cost"], {}, [], "LAST_30_DAYS", "123",
                    status="ACTIVE")[0]
    assert q.count(guard) == 0 or "ad_group" not in q




def t_assets_view_reads_the_asset_resource_not_the_field_type_view(a=None):
    """2026-09-14 (Jefe): the Assets view returned nothing and always had.
    Google refused the entire query: "Cannot select fields from the following
    resource: 'ASSET', since the resource is incompatible with the resource in
    FROM clause." asset_field_type_view carries metrics segmented by field
    type and does not join to the asset resource's own attributes, so asking
    it for asset.name and asset.type was invalid GAQL. The account's assets
    come from the asset resource, which is exactly what the campaign builder's
    picker has always read successfully."""
    q = M.build_query('assets', ['asset_type', 'policy'],
                      scope={}, chips=[], date_range='LAST_30_DAYS',
                      customer_id='123')
    assert 'FROM asset ' in q or 'FROM asset' in q, q
    assert 'asset_field_type_view' not in q, 'the incompatible resource is back'
    assert 'asset.name' in q and 'asset.type' in q
    # Google refuses both of these on the asset resource, in its own words:
    # "could not support requested resources: 'ASSET'". The catalogue of what
    # an account owns is not a performance report.
    assert 'metrics.' not in q, 'the asset resource carries no metrics'
    assert 'segments.date' not in q, 'the asset resource carries no date'

    # The performance half lives on the resource that actually has it, with
    # none of the asset attribute fields that made the old query invalid.
    perf = M.build_query('assetperformance', ['impressions', 'cost'],
                         scope={}, chips=[], date_range='LAST_30_DAYS',
                         customer_id='123')
    assert 'FROM asset_field_type_view' in perf, perf
    assert 'asset.' not in perf, 'asset attributes are what broke the old view'
    assert 'metrics.impressions' in perf and 'segments.date' in perf



def t_an_asset_row_is_labeled_by_its_own_text_not_an_id(a=None):
    """2026-09-14 (Jefe, from the live account): the Assets view returned 329
    rows and 298 of them had a blank label, because asset.name is the only
    text the catalogue carries centrally and Google leaves it unset on most
    types. The readable text lives in the type specific message. The query now
    asks for each of those, and the row is labeled from whichever is present.
    A row must never fall back to an empty label, because an empty label and
    an empty asset are different things."""
    q = M.build_query('assets', ['asset_type', 'policy'], scope={}, chips=[],
                      date_range='LAST_30_DAYS', customer_id='123')
    for field in ('asset.sitelink_asset.link_text',
                  'asset.callout_asset.callout_text',
                  'asset.structured_snippet_asset.header',
                  'asset.call_asset.phone_number',
                  'asset.text_asset.text',
                  'asset.image_asset.full_size.url',
                  'asset.youtube_video_asset.youtube_video_title'):
        assert field in q, f'{field} missing from the assets query'
    assert 'metrics.' not in q and 'segments.date' not in q

    def label(asset):
        return M.normalize('assets', [{'asset': asset}], ['asset_type'])[0]['text']

    assert label({'id': '1', 'type': 'SITELINK',
                  'sitelinkAsset': {'linkText': 'Apply now'}}) == 'Apply now'
    assert label({'id': '2', 'type': 'CALLOUT',
                  'calloutAsset': {'calloutText': 'No credit check'}}) == 'No credit check'
    assert label({'id': '3', 'type': 'STRUCTURED_SNIPPET',
                  'structuredSnippetAsset': {'header': 'Service catalog',
                                             'values': ['Internet', 'Laptops']}}) \
        == 'Service catalog: Internet, Laptops'
    assert label({'id': '4', 'type': 'CALL',
                  'callAsset': {'phoneNumber': '(888) 555-0100'}}) == '(888) 555-0100'
    assert label({'id': '5', 'type': 'IMAGE',
                  'imageAsset': {'fullSize': {'url': 'https://x/y/hero.png'}}}) == 'hero.png'
    assert label({'id': '6', 'type': 'YOUTUBE_VIDEO',
                  'youtubeVideoAsset': {'youtubeVideoTitle': 'How it works'}}) == 'How it works'
    assert label({'id': '7', 'type': 'TEXT', 'name': 'Saved name',
                  'textAsset': {'text': 'other'}}) == 'Saved name'
    assert label({'id': '8', 'type': 'PRICE'}) == 'PRICE 8'


def t_account_settings_says_which_level_each_value_came_from(a=None):
    """2026-09-14 (Jefe): "all of the images show some is at mcc and some is
    at the account level the tracking url". Google reports an owner for
    exactly one of these settings, and it reports it plainly, so that is the
    one the row speaks about. Where it reports nothing the row says so; a
    missing answer and "this account" are different answers, and guessing
    between them is how a person ends up editing the wrong account."""
    q = M.build_query('accountsettings', ['tracking', 'autotag'], scope={},
                      chips=[], date_range='LAST_30_DAYS', customer_id='123')
    assert 'FROM customer' in q, q
    assert 'customer.tracking_url_template' in q
    assert 'customer.final_url_suffix' in q
    assert 'customer.auto_tagging_enabled' in q
    assert 'conversion_tracking_setting.conversion_tracking_status' in q
    assert 'metrics.' not in q and 'segments.date' not in q
    assert 'LIMIT 1' in q, 'there is one account, so there is one row'

    def level(setting):
        row = {'customer': {'id': '240', 'descriptiveName': 'Client',
                            'conversionTrackingSetting': setting}}
        return M.normalize('accountsettings', [row], ['tracking'])[0]

    # These are Google's own enum values. The first read of the live account
    # returned MANAGED_BY_SELF against invented names, so the row reported
    # "not reported" for a question Google had answered. Verified live.
    own = level({'conversionTrackingStatus': 'CONVERSION_TRACKING_MANAGED_BY_SELF'})
    assert own['conversionLevel'] == 'This account', own['conversionLevel']
    mine = level({'conversionTrackingStatus': 'CONVERSION_TRACKING_MANAGED_BY_THIS_MANAGER',
                  'crossAccountConversionTrackingId': '9988'})
    assert mine['conversionLevel'] == 'The manager account it is linked to (9988)', mine['conversionLevel']
    other = level({'conversionTrackingStatus': 'CONVERSION_TRACKING_MANAGED_BY_ANOTHER_MANAGER'})
    assert other['conversionLevel'] == 'A different manager account', other['conversionLevel']
    none = level({'conversionTrackingStatus': 'NOT_CONVERSION_TRACKED'})
    assert none['conversionLevel'] == 'Not tracked anywhere'
    silent = level({})
    assert silent['conversionLevel'] == 'Not reported by Google', silent['conversionLevel']
    # The settings this view edits are read on the client account itself.
    assert silent['settingsLevel'] == 'This account'

    # Round 67: customer match terms are read and shown, never offered as a
    # switch. A person accepts them in the Google Ads interface and no update
    # can accept them on their behalf, so a control here would be a promise
    # the product cannot keep.
    def terms(value):
        row = {'customer': {'id': '240', 'conversionTrackingSetting':
                            {'acceptedCustomerDataTerms': value}}}
        return M.normalize('accountsettings', [row], ['tracking'])[0]['customerMatch']
    assert terms(True).startswith('Terms accepted')
    assert 'cannot be used' in terms(False)
    assert 'A person accepts them in Google Ads' in terms(False)
    assert terms(None) == 'Not reported by Google'


def t_a_google_ads_request_never_carries_a_formatted_account_id(a=None):
    """2026-09-14, from the audit: the Google Ads tab on the client dashboard
    could not read campaigns and said so on every visit: "HTTP 400: Invalid
    customer ID '240-084-7791'." It built its request from the DISPLAY id
    cleaner, which keeps the dashes a person types, while every other path
    used the digits only one. The device bid modifier write had the same id
    in its resource names, so that mutate would have been refused too.

    Two cleaners that look interchangeable is the whole bug, so this asserts
    they are not: the display one keeps what was typed, the request one never
    does, and no caller that builds a URL or a resource name uses the first."""
    import os, re as _re
    here = os.path.dirname(__file__)
    app = open(os.path.join(here, '..', 'portal', 'app.py')).read()

    # The request cleaner exists and strips everything that is not a digit.
    assert 'def _gads_account_id(' in app, 'the request id cleaner is gone'

    # The two paths that build a Google Ads request use it.
    build_sites = [
        'customer = _gads_account_id(c.get("gads_customer_id"))',
        'gads_id = _gads_account_id(c.get("gads_customer_id"))',
    ]
    for site in build_sites:
        assert site in app, f'a request path stopped using the digits only id: {site}'

    # And the one that feeds resource name interpolation is one of them.
    feeds = app.index('device_operations(gads_id')
    before = app[:feeds]
    assert before.rindex('gads_id = _gads_account_id(') > before.rindex('gads_id = _clean_id('), \
        'the bid modifier write is back on the display id'


def t_a_read_that_hits_the_row_cap_says_so(a=None):
    """2026-09-14, from the audit: the search terms view returned exactly
    1000 rows against its own 1000 row limit and nothing said so. Capped at
    1000 of 1000 and capped at 1000 of 40,000 look identical to the person
    reading it, and on a search terms report that difference decides whether
    the list can be trusted as complete.

    Google does not report how many rows it held back, so neither does the
    note: it says the cap was reached, what the cap is, and how to narrow."""
    import os
    here = os.path.dirname(__file__)
    host = open(os.path.join(here, '..', 'portal', 'studio_host.py')).read()
    assert '"capped": capped' in host, 'the payload no longer reports the cap'
    assert 'len(results or []) >= limit' in host, 'the cap is no longer detected'
    # The claim stops at what is known: never a total, never a remainder.
    start = host.index('capped = bool(limit)')
    note = host[start:start + 900]
    assert 'does not report how many were held back' in note
    for invented in ('of ' + '{total', 'remaining', 'more rows exist'):
        assert invented not in note, f'the note invents {invented!r}'


if __name__ == "__main__":
    print("\nManage Campaign, round 50")
    for n, f in [
        ("every view has identity, lead and columns", t_every_view_has_identity_lead_and_columns),
        ("campaigns query reads the campaign resource", t_campaigns_query_reads_campaign_resource),
        ("adgroups scoped by campaign id", t_adgroups_scoped_by_campaign_id),
        ("adgroups refuses a string scope", t_adgroups_refuses_a_string_scope),
        ("a view refuses a scope it does not accept", t_a_view_refuses_a_scope_it_does_not_accept),
        ("keywords scoped by ad group", t_keywords_scoped_by_ad_group),
        ("searchterms scoped by one keyword ref", t_searchterms_scoped_by_one_keyword_ref),
        ("searchterms refuses a malformed keyword ref", t_searchterms_refuses_a_malformed_keyword_ref),
        ("neglists reads shared_set and has no dates", t_neglists_reads_the_shared_set_and_has_no_dates),
        ("assets chips filter by field or asset type", t_assets_chips_filter_by_field_type_or_asset_type),
        ("chips only apply to assets", t_chips_only_apply_to_assets),
        ("an unknown column key is refused", t_an_unknown_column_key_is_refused),
        ("an unknown range is refused", t_an_unknown_range_is_refused),
        ("default columns are a starting set", t_default_columns_are_a_starting_set_not_empty),
        ("campaign row carries identity plus columns", t_campaign_row_carries_identity_plus_chosen_columns),
        ("a missing metric is None, not zero", t_a_missing_metric_is_none_not_zero),
        ("keyword row carries ad group and campaign ids", t_keyword_row_carries_ad_group_and_campaign_identity_for_drill_down),
        ("clean_columns dedupes and drops the lead", t_clean_columns_dedupes_and_drops_the_lead),
        ("clean_columns refuses unknown keys", t_clean_columns_refuses_unknown_keys),
        ("header_columns puts the lead first", t_header_columns_puts_the_lead_first),
        ("GA4 note belongs to the keywords view", t_ga4_note_still_belongs_to_the_keywords_view),
        ("cell_format declares rate, money or plain", t_cell_format_declares_rate_money_or_plain),
        ("render_body accepts every manage open mode", t_render_body_accepts_every_manage_open_mode),
        ("Manage campaign is on the rail under Google Ads", t_manage_campaign_is_on_the_rail_under_google_ads),
        ("the manage page is its own route, not studio", t_the_manage_page_is_its_own_route_not_studio),
        ("host manage_view reports unavailable with cause", t_host_manage_view_reports_unavailable_with_cause_on_a_failed_read),
        ("R51: manage page is inline, not a modal", t_manage_page_is_inline_not_a_modal),
        ("R51: manage.js and manage.css are on DEPLOYED_FILES", t_manage_static_bundle_is_on_the_deployed_manifest),
        ("R51: manage.js is inline with no modal or popup", t_manage_js_is_inline_and_has_no_modal_or_popup),
        ("R51: save named column set and return it", t_save_manage_columns_saves_a_named_set_and_returns_it),
        ("R51: unnamed or overlong set is refused", t_save_manage_columns_refuses_an_unnamed_or_overlong_name),
        ("R51: delete a named column set", t_save_manage_columns_deletes_a_named_set),
        ("R51: manage_meta returns saved columns, sets and groups", t_manage_meta_returns_saved_columns_named_sets_and_groups),
        ("R52: picker is server rendered, no JS required", t_manage_body_renders_the_picker_server_side_no_js_required),
        ("R52: google-studio.js has no manage route or popup path", t_google_studio_js_has_no_manage_route_or_popup_path),
        ("R63: children of a removed campaign are not 'enabled and paused'", t_children_of_a_removed_campaign_are_not_active),
        ("R63: the Assets view reads the asset resource", t_assets_view_reads_the_asset_resource_not_the_field_type_view),
        ("R64: an asset row is labeled by its own text", t_an_asset_row_is_labeled_by_its_own_text_not_an_id),
        ("R64: account settings say which level each value came from", t_account_settings_says_which_level_each_value_came_from),
        ("R66: an asset link carries level, role and whether it serves", t_an_asset_link_carries_its_level_its_role_and_whether_it_serves),
        ("R67: every filtered field is also selected", t_every_filtered_field_is_also_selected),
        ("R68: a request never carries a formatted account id", t_a_google_ads_request_never_carries_a_formatted_account_id),
        ("R68: a read that hits the row cap says so", t_a_read_that_hits_the_row_cap_says_so),
        ("R109: comparison windows are the finished days before the range", t_r109_comparison_windows_are_the_finished_days_before_the_range),
        ("R109: the prior query is the same read over the window before", t_r109_the_prior_query_is_the_same_read_over_the_window_before),
        ("R109: conv. value / cost is read as its two fields and computed", t_r109_conv_value_per_cost_is_read_as_its_two_fields_and_computed),
        ("R109: manage_view attaches the window before, row for row", t_r109_manage_view_attaches_the_window_before_row_for_row),
        ("R109: no comparison is said with its reason and the rows stand", t_r109_no_comparison_is_said_with_its_reason_and_the_rows_stand),
    ]:
        check(n, f)
    print("all green" if not FAILS else f"\n{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1 if FAILS else 0)
