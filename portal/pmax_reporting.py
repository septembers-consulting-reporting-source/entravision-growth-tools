"""Performance Max reporting, read live from Google Ads, for the Google Ads tab.

Round 36 (Jefe: "make sure for the reporting element i am able to show
these things as well in the google ads reporting section and tracking").
Every query here is taken from the Google Ads API Performance Max
reporting guides, read in full:

  reporting, campaign-reporting, asset-group-reporting, asset-reporting,
  retail-reporting, campaign-criterion-reporting

and it is the SHAPE of those pages, not a remembered one:

* Performance Max campaigns have no ad groups and no ads. `ad_group` and
  `ad_group_ad` return nothing for them. Reporting is campaign, asset
  group, asset group asset, placement, listing group, product, criterion.
* Asset level METRICS exist on `asset_group_asset` (impressions, clicks,
  ctr, conversions, conversions value, cost), per asset per group per
  field type. `performance_label` left the resource in v22, so serving
  state is `primary_status` plus its reasons, never a label.
* `segments.ad_network_type`, `ad_using_product_data` and `ad_using_video`
  segment Performance Max from v23 on. This portal runs v25.
* Search terms for Performance Max come from `campaign_search_term_insight`
  (category level, per campaign) and not from `search_term_view`, which
  does not include Performance Max at all.
* Placements come from `performance_max_placement_view`, which carries
  impressions only. No clicks, no conversions; a placement row with a
  click column would be a column of nothing.
* Retail campaigns (a `shopping_setting.merchant_id`) add
  `shopping_performance_view` per product and
  `asset_group_product_group_view` per listing group.

The reads are LIVE, over the same authenticated reader the builder's
catalogs use, and they are not the warehouse. The warehouse holds the
campaign day rows every other number on the tab is computed from; these
resources are not synced into it, so this section says on its face that
it was read now and is not a warehouse figure. Nothing here is written
anywhere.

Honesty rules, the same as everywhere else in this product:

* a section that could not be read is UNAVAILABLE with its cause, never
  an empty table;
* a metric absent from a row stays None and renders as a dash, never 0;
* a rate is computed from its own numerator and denominator, never
  averaged from Google's rate column;
* every count states the window it was counted within.
"""
from html import escape as esc

CAMPAIGN_FIELDS = (
    "campaign.id, campaign.name, campaign.status, campaign.primary_status, "
    "campaign.bidding_strategy_type, campaign.shopping_setting.merchant_id, "
    "campaign.shopping_setting.feed_label, campaign.feed_types, "
    # 2026-09-14 (Jefe). This read failed on the live account with
    # "Request contains an invalid argument" and the Performance Max block
    # said so honestly while showing nothing. The cause was
    # campaign.url_expansion_opt_out, which Google removed after v21 and
    # replaced with asset automation settings. The portal runs
    # GADS_API_VERSION=v25, so the field had not existed for several versions
    # and the whole section died on it. One retired field took the entire
    # query with it, which is how GAQL fails: all or nothing.
    #   https://developers.google.com/google-ads/api/performance-max/optimizations
    #   https://developers.google.com/google-ads/api/docs/assets/asset-automation-settings
    "campaign.brand_guidelines_enabled, campaign.asset_automation_settings, "
    "customer.currency_code"
)
METRICS = ("metrics.impressions, metrics.clicks, metrics.cost_micros, "
           "metrics.conversions, metrics.conversions_value, "
           "metrics.all_conversions, metrics.view_through_conversions")
ASSET_METRICS = ("metrics.impressions, metrics.clicks, metrics.cost_micros, "
                 "metrics.conversions, metrics.conversions_value")

PLACEMENT_LIMIT = 40
PRODUCT_LIMIT = 100
LISTING_LIMIT = 200


def _dates(start, end):
    return f"segments.date BETWEEN '{start}' AND '{end}'"


URL_EXPANSION_AUTOMATION = "FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION"


def _url_expansion_opt_out(campaign: dict):
    """True, False, or None when Google said nothing about it.

    campaign.url_expansion_opt_out was retired after v21. The same setting is
    now one entry in campaign.asset_automation_settings, so this reads that
    entry and reports the absence of an answer as an absence rather than as a
    no."""
    for setting in (campaign.get("assetAutomationSettings") or []):
        if setting.get("assetAutomationType") == URL_EXPANSION_AUTOMATION:
            status = setting.get("assetAutomationStatus")
            if status == "OPTED_OUT":
                return True
            if status == "OPTED_IN":
                return False
            return None
    return None


def _cid(campaign_id):
    digits = "".join(ch for ch in str(campaign_id or "") if ch.isdigit())
    if not digits:
        raise ValueError("A campaign id is digits.")
    return digits


def queries(start, end, campaign_id=None, retail=False):
    """Every GAQL string this module can issue, keyed by section. The
    campaign list needs no campaign id; every detail section does."""
    d = _dates(start, end)
    out = {
        "campaigns": (
            f"SELECT {CAMPAIGN_FIELDS}, {METRICS} FROM campaign "
            f"WHERE campaign.advertising_channel_type = 'PERFORMANCE_MAX' "
            f"AND campaign.status != 'REMOVED' AND {d}"),
    }
    if campaign_id is None:
        return out
    c = _cid(campaign_id)
    out.update({
        "channels": (
            f"SELECT campaign.id, segments.ad_network_type, "
            f"segments.ad_using_product_data, segments.ad_using_video, {METRICS} "
            f"FROM campaign WHERE campaign.id = {c} AND {d}"),
        "assetGroups": (
            f"SELECT asset_group.id, asset_group.name, asset_group.status, "
            f"asset_group.primary_status, asset_group.primary_status_reasons, "
            f"asset_group.ad_strength, {METRICS} "
            f"FROM asset_group WHERE campaign.id = {c} AND {d}"),
        "assets": (
            f"SELECT asset_group.id, asset_group.name, asset_group_asset.asset, "
            f"asset_group_asset.field_type, asset_group_asset.status, "
            f"asset_group_asset.primary_status, asset_group_asset.primary_status_reasons, "
            f"asset_group_asset.source, asset.id, asset.name, asset.type, "
            f"asset.text_asset.text, asset.image_asset.full_size.url, "
            f"asset.youtube_video_asset.youtube_video_id, {ASSET_METRICS} "
            f"FROM asset_group_asset WHERE campaign.id = {c} "
            f"AND asset_group_asset.status != 'REMOVED' AND {d}"),
        "combinations": (
            f"SELECT asset_group.id, asset_group.name, "
            f"asset_group_top_combination_view.asset_group_top_combinations "
            f"FROM asset_group_top_combination_view WHERE campaign.id = {c}"),
        "placements": (
            f"SELECT performance_max_placement_view.display_name, "
            f"performance_max_placement_view.placement, "
            f"performance_max_placement_view.placement_type, "
            f"performance_max_placement_view.target_url, "
            f"segments.ad_network_type, metrics.impressions "
            f"FROM performance_max_placement_view WHERE campaign.id = {c} AND {d} "
            f"ORDER BY metrics.impressions DESC LIMIT {PLACEMENT_LIMIT}"),
        "searchCategories": (
            f"SELECT campaign_search_term_insight.category_label, "
            f"campaign_search_term_insight.id, metrics.clicks, metrics.impressions, "
            f"metrics.conversions, metrics.conversions_value "
            f"FROM campaign_search_term_insight "
            f"WHERE campaign_search_term_insight.campaign_id = {c} AND {d}"),
        "locations": (
            f"SELECT campaign_criterion.location.geo_target_constant, "
            f"campaign_criterion.negative, metrics.impressions, metrics.clicks, "
            f"metrics.conversions, metrics.cost_micros "
            f"FROM location_view WHERE campaign.id = {c} AND {d}"),
    })
    if retail:
        out.update({
            "products": (
                f"SELECT segments.product_item_id, segments.product_title, "
                f"metrics.impressions, metrics.clicks, metrics.cost_micros, "
                f"metrics.conversions, metrics.conversions_value, metrics.all_conversions "
                f"FROM shopping_performance_view WHERE campaign.id = {c} AND {d} "
                f"AND metrics.impressions > 0 ORDER BY metrics.cost_micros DESC "
                f"LIMIT {PRODUCT_LIMIT}"),
            "listingGroups": (
                f"SELECT asset_group.id, asset_group.name, "
                f"asset_group_listing_group_filter.id, "
                f"asset_group_listing_group_filter.type, "
                f"asset_group_listing_group_filter.case_value.product_item_id.value, "
                f"asset_group_listing_group_filter.case_value.product_brand.value, "
                f"metrics.impressions, metrics.clicks, metrics.conversions, "
                f"metrics.cost_micros FROM asset_group_product_group_view "
                f"WHERE campaign.id = {c} AND {d} LIMIT {LISTING_LIMIT}"),
        })
    return out


# ------------------------------------------------------------- reading

def read_sections(read, start, end, campaign_id=None, retail=False, pool=None):
    """Run every query for the requested scope. `read(name, query)` is the
    injected reader (pmax_catalogs.read_query bound to a client) and it
    either returns {'state': 'complete', 'items': [...]} or raises; a
    raise becomes an unavailable section WITH its cause. Sections are
    independent: one failed read never empties another."""
    qs = queries(start, end, campaign_id, retail)

    def one(name):
        try:
            got = read(name, qs[name])
            items = got.get("items") if isinstance(got, dict) else None
            if got.get("state") != "complete" or not isinstance(items, list):
                return {"state": "unavailable", "rows": [],
                        "error": "The read did not return a complete result."}
            return {"state": "complete", "rows": items}
        except Exception as exc:  # noqa: BLE001 - the cause is the point
            return {"state": "unavailable", "rows": [], "error": str(exc)[:300]}

    if pool is None:
        return {name: one(name) for name in qs}
    futures = {name: pool.submit(one, name) for name in qs}
    return {name: f.result() for name, f in futures.items()}


# ------------------------------------------------------------- shaping

def _get(row, path):
    cur = row
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _num(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value):
    n = _num(value)
    return None if n is None else int(n)


def _money(micros, currency):
    n = _num(micros)
    if n is None:
        return None
    return n / 1_000_000


def metrics_of(row, currency):
    """The metrics a row carries, typed, with absence kept as None."""
    m = row.get("metrics") or {}
    imp = _int(m.get("impressions"))
    clk = _int(m.get("clicks"))
    cost = _money(m.get("costMicros"), currency)
    conv = _num(m.get("conversions"))
    val = _num(m.get("conversionsValue"))
    out = {"impressions": imp, "clicks": clk, "cost": cost,
           "conversions": conv, "conversionsValue": val,
           "allConversions": _num(m.get("allConversions")),
           "viewThrough": _num(m.get("viewThroughConversions"))}
    # Rates from their own parts. Google's ctr/cpa columns are not read.
    out["ctr"] = (clk / imp) if (imp and clk is not None) else None
    out["cpa"] = (cost / conv) if (cost is not None and conv) else None
    out["roas"] = (val / cost) if (val is not None and cost) else None
    return out


def _sum(rows, key):
    vals = [r[key] for r in rows if r.get(key) is not None]
    return sum(vals) if vals else None


def campaigns(section, currency):
    """Campaign rows shaped for the list. Retail is a fact of the row
    (a merchant id), not a guess from the name."""
    out = []
    for row in section.get("rows", []):
        c = row.get("campaign") or {}
        shopping = c.get("shoppingSetting") or {}
        out.append({
            "id": str(c.get("id") or ""), "name": c.get("name") or "",
            "status": c.get("status") or "", "primaryStatus": c.get("primaryStatus") or "",
            "bidding": c.get("biddingStrategyType") or "",
            "merchantId": str(shopping.get("merchantId") or "") or None,
            "feedLabel": shopping.get("feedLabel") or "",
            "feedTypes": c.get("feedTypes") or [],
            "brandGuidelines": c.get("brandGuidelinesEnabled"),
            # Same setting, read the way v22 and later expose it. Absent
            # means Google returned no automation settings for this campaign,
            # which is not the same as opted in, so it stays None rather than
            # being flattened to a False that reads as a decision.
            "urlExpansionOptOut": _url_expansion_opt_out(c),
            # The account's own currency rides the read, so the money
            # columns are labelled with what Google billed in and not
            # with a setting somebody typed elsewhere.
            "currency": _get(row, "customer.currencyCode") or currency,
            **metrics_of(row, currency)})
    out.sort(key=lambda r: -(r["cost"] or 0))
    return out


def channels(section, currency):
    """Per network. A row per (network, product data, video) triple as
    Google segments it; the table shows the three columns as Google
    returns them and does not fold them."""
    out = []
    for row in section.get("rows", []):
        seg = row.get("segments") or {}
        out.append({"network": seg.get("adNetworkType") or "UNSPECIFIED",
                    "productData": seg.get("adUsingProductData"),
                    "video": seg.get("adUsingVideo"),
                    **metrics_of(row, currency)})
    out.sort(key=lambda r: -(r["cost"] or 0))
    return out


def asset_groups(section, currency):
    out = []
    for row in section.get("rows", []):
        g = row.get("assetGroup") or {}
        out.append({"id": str(g.get("id") or ""), "name": g.get("name") or "",
                    "status": g.get("status") or "",
                    "primaryStatus": g.get("primaryStatus") or "",
                    "reasons": g.get("primaryStatusReasons") or [],
                    "adStrength": g.get("adStrength") or "",
                    **metrics_of(row, currency)})
    out.sort(key=lambda r: -(r["cost"] or 0))
    return out


def assets(section, currency):
    """Every asset link in the campaign with its own metrics. Text comes
    from the asset, images carry their URL, videos their YouTube id."""
    out = []
    for row in section.get("rows", []):
        link = row.get("assetGroupAsset") or {}
        a = row.get("asset") or {}
        g = row.get("assetGroup") or {}
        kind = a.get("type") or ""
        text = (a.get("textAsset") or {}).get("text")
        image = ((a.get("imageAsset") or {}).get("fullSize") or {}).get("url")
        video = (a.get("youtubeVideoAsset") or {}).get("youtubeVideoId")
        out.append({
            "groupId": str(g.get("id") or ""), "groupName": g.get("name") or "",
            "fieldType": link.get("fieldType") or "",
            "status": link.get("status") or "",
            "primaryStatus": link.get("primaryStatus") or "",
            "reasons": link.get("primaryStatusReasons") or [],
            "source": link.get("source") or "",
            "assetId": str(a.get("id") or ""), "type": kind,
            "text": text, "imageUrl": image, "videoId": video,
            "label": text or a.get("name") or (f"YouTube {video}" if video else "") or str(a.get("id") or ""),
            **metrics_of(row, currency)})
    out.sort(key=lambda r: (r["groupName"], -(r["cost"] or 0), r["fieldType"]))
    return out


def combinations(section):
    out = []
    for row in section.get("rows", []):
        g = row.get("assetGroup") or {}
        view = row.get("assetGroupTopCombinationView") or {}
        combos = view.get("assetGroupTopCombinations") or []
        shaped = []
        for combo in combos:
            usages = combo.get("assetGroupAssetCombinationData") or combo.get("assetUsage") or []
            # Google's shape: each combination lists asset usages with the
            # asset resource name and its served field type.
            items = []
            for u in usages if isinstance(usages, list) else []:
                items.append({"asset": u.get("asset") or "",
                              "fieldType": u.get("servedAssetFieldType") or u.get("fieldType") or ""})
            shaped.append(items)
        out.append({"groupId": str(g.get("id") or ""), "groupName": g.get("name") or "",
                    "combinations": shaped})
    return out


def placements(section):
    out = []
    for row in section.get("rows", []):
        v = row.get("performanceMaxPlacementView") or {}
        seg = row.get("segments") or {}
        out.append({"name": v.get("displayName") or v.get("placement") or "",
                    "placement": v.get("placement") or "",
                    "type": v.get("placementType") or "",
                    "url": v.get("targetUrl") or "",
                    "network": seg.get("adNetworkType") or "",
                    "impressions": _int((row.get("metrics") or {}).get("impressions"))})
    out.sort(key=lambda r: -(r["impressions"] or 0))
    return out


def search_categories(section, currency):
    out = []
    for row in section.get("rows", []):
        v = row.get("campaignSearchTermInsight") or {}
        out.append({"category": v.get("categoryLabel") or "(uncategorised)",
                    "id": str(v.get("id") or ""), **metrics_of(row, currency)})
    out.sort(key=lambda r: -(r["clicks"] or 0))
    return out


def locations(section, currency):
    out = []
    for row in section.get("rows", []):
        crit = row.get("campaignCriterion") or {}
        geo = (crit.get("location") or {}).get("geoTargetConstant") or ""
        out.append({"geo": geo.split("/")[-1] if geo else "",
                    "negative": bool(crit.get("negative")),
                    **metrics_of(row, currency)})
    out.sort(key=lambda r: -(r["cost"] or 0))
    return out


def products(section, currency):
    out = []
    for row in section.get("rows", []):
        seg = row.get("segments") or {}
        out.append({"itemId": seg.get("productItemId") or "",
                    "title": seg.get("productTitle") or "",
                    **metrics_of(row, currency)})
    return out


def listing_groups(section, currency):
    out = []
    for row in section.get("rows", []):
        g = row.get("assetGroup") or {}
        f = row.get("assetGroupListingGroupFilter") or {}
        case = f.get("caseValue") or {}
        dim = ((case.get("productItemId") or {}).get("value")
               or (case.get("productBrand") or {}).get("value") or "")
        out.append({"groupName": g.get("name") or "", "filterId": str(f.get("id") or ""),
                    "type": f.get("type") or "", "dimension": dim,
                    **metrics_of(row, currency)})
    out.sort(key=lambda r: (r["groupName"], -(r["cost"] or 0)))
    return out


# ------------------------------------------------------------- rendering

def _fmt_money(v, currency):
    return "—" if v is None else f"{v:,.2f} {esc(currency or '')}".strip()


def _fmt_int(v):
    return "—" if v is None else f"{int(v):,}"


def _fmt_num(v, places=2):
    return "—" if v is None else f"{v:,.{places}f}"


def _fmt_pct(v):
    return "—" if v is None else f"{v * 100:.2f}%"


def _fmt_x(v):
    return "—" if v is None else f"{v:.2f}×"


def _status_chip(primary, reasons=()):
    cls = {"ELIGIBLE": "ok", "PAUSED": "muted", "LEARNING": "warn",
           "LIMITED": "warn", "NOT_ELIGIBLE": "neg", "PENDING": "warn",
           "REMOVED": "muted"}.get(primary or "", "muted")
    label = (primary or "UNKNOWN").replace("_", " ").title()
    title = ", ".join(str(r).replace("_", " ").lower() for r in reasons) if reasons else ""
    return (f"<span class='chip {cls}'" + (f" title='{esc(title)}'" if title else "")
            + f">{esc(label)}</span>")


def _unavailable(title, section):
    return (f"<div class='pmr-block'><h3>{esc(title)}</h3>"
            f"<p class='muted'><span class='warn'>&#9679;</span> Could not be read just now: "
            f"{esc(section.get('error') or 'no cause was recorded')}. Nothing here is a zero; "
            f"it is a read that did not complete.</p></div>")


def _metric_cells(r, currency):
    return (f"<td class='num'>{_fmt_money(r['cost'], currency)}</td>"
            f"<td class='num'>{_fmt_int(r['impressions'])}</td>"
            f"<td class='num'>{_fmt_int(r['clicks'])}</td>"
            f"<td class='num'>{_fmt_pct(r['ctr'])}</td>"
            f"<td class='num'>{_fmt_num(r['conversions'])}</td>"
            f"<td class='num'>{_fmt_money(r['cpa'], currency)}</td>"
            f"<td class='num'>{_fmt_money(r['conversionsValue'], currency)}</td>"
            f"<td class='num'>{_fmt_x(r['roas'])}</td>")


METRIC_HEAD = ("<th class='num'>Cost</th><th class='num'>Impr.</th><th class='num'>Clicks</th>"
               "<th class='num'>CTR</th><th class='num'>Conv.</th><th class='num'>CPA</th>"
               "<th class='num'>Conv. value</th><th class='num'>ROAS</th>")


def render(sections, *, currency, slug, start, end, base_href, focus=None):
    """The Performance Max block for the Google Ads tab.

    `sections` is read_sections()'s output. Without a focus campaign it
    is the campaign list; with one it is the list plus every detail
    section for that campaign, each present or unavailable on its own."""
    window = f"{start} to {end}"
    head = (f"<style>{CSS}</style><div class='card pmr'><div class='pmr-head'><div>"
            f"<h2>Performance Max</h2>"
            f"<p class='muted'>Read live from Google Ads for {esc(window)}. These resources "
            f"(asset groups, assets, placements, products) are not in the warehouse, so this "
            f"block is a live read and not a recorded figure; the numbers above it are the "
            f"recorded ones.</p></div></div>")
    camp_section = sections.get("campaigns") or {"state": "unavailable", "error": "not read"}
    if camp_section["state"] != "complete":
        return head + _unavailable("Campaigns", camp_section) + "</div>"
    rows = campaigns(camp_section, currency)
    currency = next((r["currency"] for r in rows if r.get("currency")), currency)
    if not rows:
        return (head + "<p class='muted'>No Performance Max campaigns are in this account "
                "(removed campaigns excluded). This was read, not assumed.</p></div>")
    body = ("<div class='tablewrap'><table class='pmr-table'><thead><tr><th>Campaign</th>"
            "<th>Serving</th><th>Bidding</th><th>Feed</th>" + METRIC_HEAD +
            "</tr></thead><tbody>")
    for r in rows:
        on = " class='is-focus'" if focus and r["id"] == str(focus) else ""
        link = f"{base_href}&pmax={esc(r['id'])}"
        feed = ("Merchant " + esc(r["merchantId"]) + (f" · {esc(r['feedLabel'])}" if r["feedLabel"] else "")) if r["merchantId"] else "—"
        body += (f"<tr{on}><td><a href='{link}'>{esc(r['name'])}</a><br>"
                 f"<small class='muted'>{esc(r['status'].title())}</small></td>"
                 f"<td>{_status_chip(r['primaryStatus'])}</td>"
                 f"<td><small>{esc(r['bidding'].replace('_', ' ').lower())}</small></td>"
                 f"<td><small>{feed}</small></td>" + _metric_cells(r, currency) + "</tr>")
    body += "</tbody></table></div>"
    if not focus:
        body += "<p class='muted'>Open a campaign for its channels, asset groups, assets, placements, search categories and locations.</p>"
        return head + body + "</div>"
    chosen = next((r for r in rows if r["id"] == str(focus)), None)
    if not chosen:
        return head + body + f"<p class='muted'>Campaign {esc(str(focus))} is not a Performance Max campaign in this account.</p></div>"
    body += f"<h3 class='pmr-focus'>{esc(chosen['name'])}</h3>"
    body += _render_channels(sections.get("channels"), currency)
    body += _render_groups(sections.get("assetGroups"), currency)
    body += _render_assets(sections.get("assets"), currency)
    body += _render_combinations(sections.get("combinations"))
    body += _render_placements(sections.get("placements"))
    body += _render_search(sections.get("searchCategories"), currency)
    body += _render_locations(sections.get("locations"), currency)
    if chosen["merchantId"]:
        body += _render_products(sections.get("products"), currency)
        body += _render_listing(sections.get("listingGroups"), currency)
    return head + body + "</div>"


def _render_channels(section, currency):
    if not section or section["state"] != "complete":
        return _unavailable("Channels", section or {})
    rows = channels(section, currency)
    if not rows:
        return "<div class='pmr-block'><h3>Channels</h3><p class='muted'>No delivery by network in this window.</p></div>"
    out = ("<div class='pmr-block'><h3>Channels</h3><p class='muted'>Where the campaign served, as Google segments it: "
           "network, whether the ad used product data, whether it used video.</p>"
           "<div class='tablewrap'><table class='pmr-table'><thead><tr><th>Network</th><th>Product data</th><th>Video</th>"
           + METRIC_HEAD + "</tr></thead><tbody>")
    for r in rows:
        out += (f"<tr><td>{esc(str(r['network']).replace('_', ' ').title())}</td>"
                f"<td>{'yes' if r['productData'] else 'no' if r['productData'] is False else '—'}</td>"
                f"<td>{'yes' if r['video'] else 'no' if r['video'] is False else '—'}</td>"
                + _metric_cells(r, currency) + "</tr>")
    return out + "</tbody></table></div></div>"


def _render_groups(section, currency):
    if not section or section["state"] != "complete":
        return _unavailable("Asset groups", section or {})
    rows = asset_groups(section, currency)
    if not rows:
        return "<div class='pmr-block'><h3>Asset groups</h3><p class='muted'>No asset groups were read for this campaign.</p></div>"
    out = ("<div class='pmr-block'><h3>Asset groups</h3>"
           "<div class='tablewrap'><table class='pmr-table'><thead><tr><th>Asset group</th><th>Serving</th><th>Ad strength</th>"
           + METRIC_HEAD + "</tr></thead><tbody>")
    for r in rows:
        strength = (r["adStrength"] or "—").replace("_", " ").title()
        out += (f"<tr><td>{esc(r['name'])}<br><small class='muted'>{esc(r['status'].title())}</small></td>"
                f"<td>{_status_chip(r['primaryStatus'], r['reasons'])}</td><td>{esc(strength)}</td>"
                + _metric_cells(r, currency) + "</tr>")
    return out + "</tbody></table></div></div>"


def _render_assets(section, currency):
    if not section or section["state"] != "complete":
        return _unavailable("Assets", section or {})
    rows = assets(section, currency)
    if not rows:
        return "<div class='pmr-block'><h3>Assets</h3><p class='muted'>No assets were read for this campaign.</p></div>"
    out = ("<div class='pmr-block'><h3>Assets</h3><p class='muted'>Every linked asset with its own metrics, per asset group. "
           "Serving state is Google's primary status and its reasons; Google retired the performance label in API v22, so none is shown.</p>"
           "<div class='tablewrap'><table class='pmr-table'><thead><tr><th>Asset group</th><th>Field</th><th>Asset</th><th>Serving</th><th>Source</th>"
           + METRIC_HEAD + "</tr></thead><tbody>")
    for r in rows:
        if r["imageUrl"]:
            cell = f"<img class='pmr-thumb' src='{esc(r['imageUrl'])}' alt='' loading='lazy'> <small>{esc(r['label'])}</small>"
        elif r["videoId"]:
            cell = f"<a href='https://www.youtube.com/watch?v={esc(r['videoId'])}' rel='noopener' target='_blank'>YouTube {esc(r['videoId'])}</a>"
        else:
            cell = esc(r["label"])
        out += (f"<tr><td><small>{esc(r['groupName'])}</small></td>"
                f"<td><small>{esc(r['fieldType'].replace('_', ' ').lower())}</small></td>"
                f"<td>{cell}</td><td>{_status_chip(r['primaryStatus'], r['reasons'])}</td>"
                f"<td><small>{esc(r['source'].replace('_', ' ').lower() or '—')}</small></td>"
                + _metric_cells(r, currency) + "</tr>")
    return out + "</tbody></table></div></div>"


def _render_combinations(section):
    if not section or section["state"] != "complete":
        return _unavailable("Top combinations", section or {})
    rows = combinations(section)
    if not rows or not any(r["combinations"] for r in rows):
        return "<div class='pmr-block'><h3>Top combinations</h3><p class='muted'>Google has not reported top combinations for this campaign yet.</p></div>"
    out = "<div class='pmr-block'><h3>Top combinations</h3><p class='muted'>The asset combinations Google reports as served most, per asset group. No metrics ride this view.</p>"
    for r in rows:
        if not r["combinations"]:
            continue
        out += f"<h4>{esc(r['groupName'])}</h4><ol class='pmr-combos'>"
        for combo in r["combinations"][:10]:
            parts = [f"{esc(i['fieldType'].replace('_', ' ').lower())}: {esc(i['asset'].split('/')[-1])}" for i in combo]
            out += "<li>" + " · ".join(parts) + "</li>"
        out += "</ol>"
    return out + "</div>"


def _render_placements(section):
    if not section or section["state"] != "complete":
        return _unavailable("Placements", section or {})
    rows = placements(section)
    if not rows:
        return "<div class='pmr-block'><h3>Placements</h3><p class='muted'>No placements were reported in this window.</p></div>"
    out = (f"<div class='pmr-block'><h3>Placements</h3><p class='muted'>The top {PLACEMENT_LIMIT} by impressions. "
           "This view carries impressions only; Google reports no clicks or conversions per placement.</p>"
           "<div class='tablewrap'><table class='pmr-table'><thead><tr><th>Placement</th><th>Type</th><th>Network</th><th class='num'>Impr.</th></tr></thead><tbody>")
    for r in rows:
        name = f"<a href='{esc(r['url'])}' rel='noopener' target='_blank'>{esc(r['name'])}</a>" if r["url"] else esc(r["name"])
        out += (f"<tr><td>{name}</td><td><small>{esc(r['type'].replace('_', ' ').lower())}</small></td>"
                f"<td><small>{esc(r['network'].replace('_', ' ').lower())}</small></td>"
                f"<td class='num'>{_fmt_int(r['impressions'])}</td></tr>")
    return out + "</tbody></table></div></div>"


def _render_search(section, currency):
    if not section or section["state"] != "complete":
        return _unavailable("Search categories", section or {})
    rows = search_categories(section, currency)
    if not rows:
        return "<div class='pmr-block'><h3>Search categories</h3><p class='muted'>Google reported no search term categories for this campaign in this window.</p></div>"
    out = ("<div class='pmr-block'><h3>Search categories</h3><p class='muted'>Performance Max search terms arrive as Google's categories, "
           "not as the raw terms the Search campaigns show. Cost is not reported per category.</p>"
           "<div class='tablewrap'><table class='pmr-table'><thead><tr><th>Category</th><th class='num'>Impr.</th><th class='num'>Clicks</th>"
           "<th class='num'>CTR</th><th class='num'>Conv.</th><th class='num'>Conv. value</th></tr></thead><tbody>")
    for r in rows:
        out += (f"<tr><td>{esc(r['category'])}</td><td class='num'>{_fmt_int(r['impressions'])}</td>"
                f"<td class='num'>{_fmt_int(r['clicks'])}</td><td class='num'>{_fmt_pct(r['ctr'])}</td>"
                f"<td class='num'>{_fmt_num(r['conversions'])}</td><td class='num'>{_fmt_money(r['conversionsValue'], currency)}</td></tr>")
    return out + "</tbody></table></div></div>"


def _render_locations(section, currency):
    if not section or section["state"] != "complete":
        return _unavailable("Locations", section or {})
    rows = locations(section, currency)
    if not rows:
        return "<div class='pmr-block'><h3>Locations</h3><p class='muted'>No location criteria reported delivery in this window.</p></div>"
    out = ("<div class='pmr-block'><h3>Locations</h3><p class='muted'>Targeted locations by geo target id, as Google reports them.</p>"
           "<div class='tablewrap'><table class='pmr-table'><thead><tr><th>Geo target</th>" + METRIC_HEAD + "</tr></thead><tbody>")
    for r in rows:
        out += (f"<tr><td>{esc(r['geo'])}{' (excluded)' if r['negative'] else ''}</td>"
                + _metric_cells(r, currency) + "</tr>")
    return out + "</tbody></table></div></div>"


def _render_products(section, currency):
    if not section or section["state"] != "complete":
        return _unavailable("Products", section or {})
    rows = products(section, currency)
    if not rows:
        return "<div class='pmr-block'><h3>Products</h3><p class='muted'>No products recorded an impression in this window.</p></div>"
    out = (f"<div class='pmr-block'><h3>Products</h3><p class='muted'>The top {PRODUCT_LIMIT} products by cost, from the Shopping performance view. "
           "Since June 15, 2026 this view includes every Performance Max network, so figures may be higher than an older report of the same window.</p>"
           "<div class='tablewrap'><table class='pmr-table'><thead><tr><th>Item</th>" + METRIC_HEAD + "</tr></thead><tbody>")
    for r in rows:
        out += (f"<tr><td>{esc(r['title'] or r['itemId'])}<br><small class='muted'>{esc(r['itemId'])}</small></td>"
                + _metric_cells(r, currency) + "</tr>")
    return out + "</tbody></table></div></div>"


def _render_listing(section, currency):
    if not section or section["state"] != "complete":
        return _unavailable("Listing groups", section or {})
    rows = listing_groups(section, currency)
    if not rows:
        return "<div class='pmr-block'><h3>Listing groups</h3><p class='muted'>No listing groups reported delivery in this window.</p></div>"
    out = ("<div class='pmr-block'><h3>Listing groups</h3><p class='muted'>The product partitions of each asset group and what each one delivered.</p>"
           "<div class='tablewrap'><table class='pmr-table'><thead><tr><th>Asset group</th><th>Partition</th>" + METRIC_HEAD + "</tr></thead><tbody>")
    for r in rows:
        label = r["dimension"] or ("everything else" if r["type"] in ("UNIT_EXCLUDED", "UNIT_INCLUDED") else r["type"].replace("_", " ").lower())
        out += (f"<tr><td><small>{esc(r['groupName'])}</small></td>"
                f"<td>{esc(label)}<br><small class='muted'>{esc(r['type'].replace('_', ' ').lower())}</small></td>"
                + _metric_cells(r, currency) + "</tr>")
    return out + "</tbody></table></div></div>"


CSS = """
.pmr .pmr-head { display:flex; justify-content:space-between; gap:14px; align-items:flex-start; margin-bottom:12px; }
.pmr .pmr-block { margin-top:22px; padding-top:16px; border-top:1px solid var(--line); }
.pmr .pmr-block h3 { margin:0 0 6px; }
.pmr .pmr-block h4 { margin:12px 0 4px; font-size:13px; }
.pmr .pmr-focus { margin:20px 0 0; }
.pmr .tablewrap { overflow-x:auto; }
.pmr .pmr-table { width:100%; border-collapse:collapse; font-size:13px; }
.pmr .pmr-table th { text-align:left; font-size:11px; text-transform:uppercase; letter-spacing:.4px; color:var(--muted); padding:8px 8px; border-bottom:1px solid var(--line); white-space:nowrap; }
.pmr .pmr-table td { padding:9px 8px; border-bottom:1px solid var(--line); vertical-align:top; }
.pmr .pmr-table .num { text-align:right; white-space:nowrap; font-variant-numeric:tabular-nums; }
.pmr .pmr-table tr.is-focus td { background:var(--inset); }
.pmr .pmr-thumb { width:64px; height:40px; object-fit:cover; border-radius:4px; vertical-align:middle; margin-right:6px; background:var(--inset); }
.pmr .pmr-combos { margin:4px 0 0 18px; padding:0; font-size:12px; }
.pmr .pmr-combos li { margin:3px 0; }
.pmr .chip { display:inline-block; font-size:11px; padding:2px 7px; border-radius:5px; background:var(--inset); color:var(--muted); white-space:nowrap; }
.pmr .chip.ok { color:var(--ok, #127060); }
.pmr .chip.warn { color:var(--warn, #956014); }
.pmr .chip.neg { color:var(--neg, #b33b31); }
"""
