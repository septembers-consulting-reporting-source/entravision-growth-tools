"""Shared presentation and short lived health-result reuse. No attribution math."""
from collections import OrderedDict
from datetime import datetime, timezone
import hashlib
import html

try:
    import platform_registry as _PR
except ImportError:  # pragma: no cover - package layout
    from portal import platform_registry as _PR
import os
import json
import re
from pathlib import Path
import threading
import time
import urllib.parse

_STATIC = Path(__file__).with_name("static")
ASSET_VERSION = hashlib.sha256(b"".join(
    p.name.encode() + b"\0" + p.read_bytes()
    for p in sorted(_STATIC.iterdir())
    if p.is_file() and p.suffix in (".js", ".css", ".html")
)).hexdigest()[:16]
_health = OrderedDict()
_lock = threading.Lock()

# The deployed runtime, declared once. Every file the portal container runs
# with, by path relative to this directory: the modules, the static assets
# the pages load, and the src modules scripts/deploy.sh stages. The digest
# over this list is what /buildinfo reports as portal_sha16 and what
# `make verify` computes locally, so a match means the whole shipped
# implementation matches, not two files of it. Order is the sorted list, so
# the digest is the same wherever the files sit (repo or container). No
# environment file, secret, cache or generated credential is ever on it.
DEPLOYED_FILES = (
    "layout_preferences.py", "static/layout-controls.js", "static/layout-controls.css",
    # Round 117: event relationships (Codex), in the deploy and its digest.
    "event_relationships.py", "event_relationship_store.py", "event_relationship_api.py",
    "static/event-relationships.js", "static/event-relationships.css",
    "revenue_api.py", "acquisition_catalog.py", "static/revenue-workspace.js", "static/revenue-workspace.css",
    "keyword_analysis.py", "message_match.py", "message_assets.py",
    "delivery_store.py", "delivery_workflow.py", "delivery_queue.py", "delivery_results.py", "delivery_runtime.py", "delivery_api.py", "delivery_worker.py", "static/message-match.js", "static/message-match.css", "static/delivery.js", "static/delivery.css",
    "manage_actions.py", "src/write/manage.py",
    "pacing.py", "pacing_delivery.py", "pacing_settings.py", "pacing_ui.py", "pacing_routes.py", "static/pacing.css", "static/pacing.js",
    "experience.py", "client_reporting.py", "budget_reporting.py", "static/experience.css", "static/experience.js",
    "agency_creds.py", "app.py", "budget_ui.py", "budgets.py", "conversion_ui.py", "platform_catalog.py", "briefs.py", "channelmap.py", "channel_rules.py", "crm_ui.py", "dashboard.py", "fatigue.py", "icons.py", "measurement_v2.py", "workspace.py",
    "studio_host.py", "studio_service.py", "optimize.py", "static/studio-core.js", "static/google-studio.js", "static/google-studio.css",
    "business_overview.py", "read_together.py", "angles.py", "creative_research.py",
    "metering.py", "tenancy.py", "onboarding.py", "trial.py", "pmax_plan.py", "pmax_catalogs.py", "adlibrary.py", "collectjobs.py", "creative_discover.py", "pmax_host.py", "pmax_lifecycle.py", "copy_ai.py", "pmax_reporting.py", "customer_match.py", "customer_file.py", "geo_targeting.py", "bid_modifiers.py", "geo_search.py", "standard_plans.py", "standard_host.py", "change_history.py", "reach_diagnosis.py", "reach_evidence.py", "manage_campaign.py",
    # requirements.txt is what pip installs into the image, so a change to it
    # is a different container. Without it on the manifest the fingerprint
    # can say "unchanged" while the runtime is not.
    "requirements.txt", "static/account.css", "static/account.js", "static/base.css", "static/home.html", "static/pmax-v2.css", "static/pmax-v2.js", "static/standard-campaigns.css", "static/standard-campaigns.js", "static/asset-picker.css", "static/asset-picker.js", "static/geo-picker.css", "static/geo-picker.js", "static/manage.css", "static/manage.js", "static/manage-workspace.css", "static/manage-workspace-core.js", "static/manage-workspace.js", "manage_workspace_reads.py", "optimization_contracts.py", "optimization_context.py", "copy_doctrine.py", "page_capture.py", "page_audit.py", "optimization_engine.py", "optimization_negatives.py", "optimization_provider.py", "optimization_api.py", "optimization_ui.py", "optimization_page.py", "optimization_jobs.py", "negative_review.py", "static/optimization-v7.css", "static/optimization-v7.js", "static/business-context.css", "static/business-context.js", "static/negative-actions.js", "static/onboarding.css", "static/budgets.css", "static/budgets.js", "static/conversion.css", "static/creative.css", "static/creative.js", "static/turbo.js", "static/turbo.min.js", "static/fonts/inter-5.1.0-latin-wght-normal.woff2", "static/fonts/inter-5.1.0-latin-ext-wght-normal.woff2", "static/fonts/jetbrains-mono-5.1.0-latin-400-normal.woff2", "static/fonts/jetbrains-mono-5.1.0-latin-500-normal.woff2", "static/workspace.css", "static/workspace.js", "static/panels.js", "panels.py",
    "src/auth.py", "src/config.py", "src/load_bq.py", "src/measurement.py",
    "src/notify.py", "src/store.py", "src/write/audit.py",
    "creative_provider.py", "creative_brand_overview.py", "creative_media.py", "creative_media_jobs.py", "creative_media_worker.py", "creative_methods.py", "creative_intelligence.py", "creative_discovery.py", "creative_access.py", "creative_intelligence_api.py", "discovery_catalog.py", "discovery_catalog_api.py", "discovery_control.py", "static/discovery-admin.js", "static/discovery-admin.css", "static/creative-intelligence.js", "static/creative-intelligence.css",
    "meta_manage.py", "meta_manage_api.py", "static/meta-manage.js", "static/meta-manage.css",
    # Round 111
    "ga4_overview.py", "findings.py", "rules_bank.py", "setup_audit.py", "diagnose.py", "perf_view.py", "perf_changes.py", "msads_terms.py", "write_land.py", "manage_land.py", "land_pass.py", "meta_land_pass.py", "settlement_marks.py",
    "signal_watch.py", "change_drafts.py", "geo_holdout.py", "test_stats.py", "brain_routes.py", "crm_join.py",
    "business_dna.py", "playbooks.py", "product_graph.py", "product_revenue.py", "autopilot.py", "brain_page.py", "money.py",
    "static/brain.css", "static/brain.js",
    "src/write/guards.py", "src/write/pmax.py", "src/write/pmax_v2.py", "src/write/search.py", "src/write/standard.py", "src/write/conversion_actions.py", "src/write/gads_assets.py", "src/write/meta_assets.py", "src/write/video_channels.py",
    # Round 232 (M2d): the Microsoft Manage compile step, dormant (no route yet).
    "src/write/msads_manage.py",
    # Round 502 (item 2 round C): the account create and billing setup writer.
    "src/write/account_create.py",
    # Round 120: roles and the people pages.
    "access.py", "people_ui.py",
    # Round 126: email and password sign in, and the connections landing.
    "auth_accounts.py", "atomic_store.py", "connections_landing.py",
    # Round 127: the combined connections screen, and the connections page's
    # status script (Codex's round 126 counter added it; it was not on this
    # list, so the digest did not cover it).
    "connection_match.py", "static/connections-status.js",
    # Round 129: the Assignments pages.
    "assignments.py", "static/assignments.js", "static/assignments.css",
    # Round 130: several accounts per client, and accounts by campaign.
    "campaign_split.py", "src/accounts.py",
    "conversion_imports.py", "conversion_page.py", "conversion_routes.py", "paywall.py",
    "brand.py", "src/branding.py", "src/extract.py", "src/msads_api.py",
    # Round 124: follow ups, collection receipts, the tick and readiness.
    "loops.py", "loop_producers.py", "loop_page.py", "loop_routes.py", "coverage.py", "ops_routes.py",
    "conversion_occurrences.py",
    # Round 125: the evidence panel that replaced the paper receipt.
    "evidence_ui.py",
    # Round 130: the agency's Dashboards.
    "client_dashboards.py",
    # Round 130: an agency's own domain, and the brand color's preview.
    "agency_domain.py", "static/brand-color.js",
    # Round 132: who sends a client's notification emails.
    "sender.py",
    # Round 132 (pass 3): the follow up engine's registry, the write routes'
    # hook, and every workstream's module, listed once so no workstream edits
    # this list.
    "loop_registry.py", "loop_hooks.py", "loop_search.py", "loop_setup.py", "loop_budget.py", "loop_launch.py",
    "loop_knowledge.py", "loop_reports.py", "loop_meta.py", "loop_creative.py", "loop_pass4.py", "lost_answers.py", "create_readback.py", "cm_host.py", "cm_validate.py", "creative_lineage.py",
    # Round 139: the audit and budget workspace.
    "ads_platforms.py", "ads_reads.py", "ads_insights.py", "ads_audit.py", "ads_store.py", "ads_pages.py",
    "ads_routes.py", "loop_audit.py", "static/ads-workspace.css", "static/ads-workspace.js",
    # Round 142: one search term policy, the learned delay, GA4 counting.
    "search_policy.py", "delay_learning.py", "ga4_admin.py",
    # Round 142 counter (Codex): the single use GA4 approval.
    "ga4_approval.py",
    # Round 265: compare attribution models (GA4's conversion report).
    "ga4_attribution.py",
    # Round 144: Flightdeck, pacing at the ad account level.
    "adflow.py", "adflow_engine.py", "adflow_ui.py", "static/adflow.js", "static/adflow.css",
    # Round 377: the Google Ads account budget, kept on the client doc.
    "google_account_budget.py",
    # Round 379: create an account budget (item 1b, round A; dry run only).
    "account_budget_proposal.py",
    "account_budget_change.py",
    # Round 145: the agency's own named dashboards (the builder Codex wrote)
    # and the header every dashboard wears.
    "report_catalog.py", "report_engine.py", "report_crm.py", "report_builder.py", "report_custom.py", "static/report-builder.js", "static/report-builder-edit.js", "static/globe-land.js",
    "static/report-builder.css", "static/report-builder-edit.css", "static/dashboards.js", "static/dashboards.css",
    # Round 146: the one date control (server and browser), and the admin area.
    "date_control.py", "static/date-control.js",
    "admin_clients.py", "admin_pages.py", "static/admin.css", "static/admin.js",
    # Round 149: the Microsoft Ads connection, and the helper it calls.
    "msads_connect.py", "src/msads_api.py",
    # Round 520: CallRail round A, the agency key and company picker pages
    # and the read client they check the key with.
    "callrail_connect.py", "src/callrail_api.py",
    # Round 535: TikTok round B, the agency sign in and advertiser chooser
    # pages and the contract they read the answers with.
    "tiktok_connect.py", "src/tiktok_api.py",
    # Round 537: TikTok's Overview page.
    "tiktok_pages.py",
    # Round 404: the per client Google Ads chooser (accounts under a manager, signed choices).
    "gads_chooser.py", "oauth_exchange.py",
    # Round 1002 (connectors review C3): a reconnect moves only what is picked.
    "cred_pin.py",
    # Round 1060: a sign in nobody picked is deleted after two hours.
    "pin_sweep.py",
    # Round 159: the source of truth (docket T1).
    "truth.py",
    # Round 163: what the last read recorded, said plainly.
    "run_status.py",
    # Round 153c: Report Studio.
    "report_studio.py", "static/report-studio.css",
    # Round 157: the Report Studio editor.
    "static/report-studio-editor.js", "static/report-studio-editor.css", "static/report-studio-view.js",
    # Round 161: Present and Export on the read only report.
    "static/report-present.js",
    # Round 165: the picture of each dashboard on the list.
    "dashboard_preview.py",
    # Round 166: a report as a PowerPoint file.
    "report_pptx.py",
    # Round 171: Connect with Shopify.
    "shopify_connect.py",
    # Round 174: one skeleton per platform family.
    "platform_registry.py",
    # Round 176: the dashboard templates gallery.
    "dashboard_templates.py",
    # Round 177: continents placed from the country GA4 recorded.
    "geo_continents.py",
    # Round 226: Microsoft Ads Manage campaign, read only.
    "msads_manage.py",
    # Round 229: its saved column sets.
    "msads_columns.py",
    # Round 231: a campaign's live detail on that page, on demand.
    "msads_detail.py",
    # Round 286: a campaign's device adjustments in that detail, read only.
    "msads_devices.py",
    # Round 287: a campaign's auction insights in that detail, read only.
    "msads_auction.py",
    # Round 284: the account's change history, read on demand.
    "msads_history.py",
    # Round 233 (M2e): every Microsoft write must land, dormant (no route yet).
    "msads_land.py",
    # Round 234 (M2f): Microsoft Manage approval, claim, guarded send and land (dormant).
    "msads_change.py",
    # Round 240: the scheduled pass that settles its watches.
    "msads_land_pass.py",
    # Round 290: the conversion goals page and its counting (ads_routes imports it).
    "msads_goals.py",
    # Round 241: Microsoft Manage's write controls, shown only when controls_on (dormant).
    "static/msads-manage-write.js",
    # Round 302 (TapClicks P1a.2): custom connectors kept per agency, and the
    # loader they publish through (dormant: no route yet).
    "custom_connectors.py", "src/custom_connector.py",
    # Round 304: the connector page suggests a mapping, fetches a pasted link
    # and loads into BigQuery, so these travel with the portal.
    "src/custom_connector_suggest.py", "src/custom_connector_source.py", "src/custom_connector_bq.py",
    # Round 311 (TapClicks P6a.1): client groups, kept per agency.
    "client_groups.py",
    "group_scope.py",  # round 554: a client group as the viewing scope
    # Round 313 (TapClicks P1c.1a): reading custom connector rows (dormant until P1c.1b).
    "custom_reporting.py",
    # Round 842: campaign management's build package, imported by the build review route.
    "campaign_management/__init__.py", "campaign_management/build/__init__.py",
    "campaign_management/build/document.py", "campaign_management/build/compile.py",
    "campaign_management/build/build_sets.py", "campaign_management/build/accept.py",
    "campaign_management/build/page.py",
    # Round 850: the read back for a build (survey round 10 part 1), for the send that imports it.
    "campaign_management/build/readback.py",
    # Round 856: the send state of a drafted build (survey round 10 part 2b).
    "campaign_management/build/build_sends.py",
    # Round 319: the search estimate screen and its package. The library data
    # files are left off on purpose: their names carry the export date.
    "lms_host.py", "lms_google.py", "lms_google_send.py", "lms_send.py", "lms_estimate/__init__.py", "lms_estimate/forecast.py", "lms_estimate/library.py",
    "lms_estimate/negatives.py", "lms_estimate/push.py", "lms_estimate/render.py", "lms_estimate/match.py", "lms_estimate/geo.py", "lms_estimate/estimates.py",
    "lms_estimate/data/ford_dealers_la.json",
    # Round 571: the screen now imports the ZIP radius client (round 569).
    "lms_estimate/zipradius.py",
    # Round 574: Google location ids for ZIP codes, from Google's geo targets list.
    "lms_estimate/postal.py",
    # Round 647: every other module of the package the screen imports or runs, so the
    # digest sees a change to any of them (tests/test_round647.py keeps this complete).
    "lms_estimate/actuals.py", "lms_estimate/area.py", "lms_estimate/edits.py", "lms_estimate/places.py",
    "lms_estimate/ziplocal.py",
    # Round 648: Census figures for an area (the map and demographics, first slice).
    "lms_estimate/demographics.py",
    # Round 651: the ZIP boundary map of an area (the map and demographics, map slice).
    "lms_estimate/zipmap.py",
    # Round 656: outlines of the area's place lines (states, counties, cities) for the map.
    "lms_estimate/placemap.py",
    # Round 762: per client build defaults and tracking patterns (the engine only; no screen
    # reads them yet). Listed so the digest sees a change (tests/test_round647.py).
    "lms_estimate/build_defaults.py", "lms_estimate/tracking.py",
    # Round 807: themed ad groups inside a category (the engine only; no screen reads it yet).
    "lms_estimate/themes.py",
    "lms_estimate/variants.py",   # round 1047: three RSAs per ad group (push imports it)
    # Round 809: the search estimate screen's main sheet, now a versioned static file.
    "static/lms-estimate.css",
    # Round 573: September's own ZIP radius module. Round 607: its staff tool
    # (zip_radius_host.py) is gone; the estimate screen uses the module.
    "zip_radius/__init__.py", "zip_radius/geocode.py",
    # Review R607-5: the county file reader is on the estimate's path now.
    "zip_radius/county.py",
    # Round 348 (Meta 4b): fbc from Meta's parameter builder, vendored unchanged.
    "meta_params.py", "capi_param_builder/__init__.py", "capi_param_builder/param_builder.py",
    "capi_param_builder/release_config.py", "capi_param_builder/model/__init__.py",
    "capi_param_builder/model/cookie_settings.py", "capi_param_builder/model/fbc_param_configs.py",
    "capi_param_builder/model/plain_data_object.py", "capi_param_builder/util/__init__.py",
    "capi_param_builder/util/etld_plus_one_resolver.py", "capi_param_builder/util/request_context_adaptor.py",
    "capi_param_builder/LICENSE",
    # Round 349 (Meta 4c, first slice): the pixel and events rules, dormant until 4d.
    "meta_audit.py",
    # Round 357 (Meta 4d, slice 1): the Meta audit's warehouse reader, dormant until the page.
    "meta_audit_read.py",
    # Round 392 (decision 4 round A1): the business vertical list.
    "verticals.py",
    # Round 410 (section 8 round 1): the measurement mode, Revenue or Leads.
    "measurement_mode.py",
    # Round 448 (item 2 round A): create a Google Ads account and link a new client, rules only.
    "account_create.py",
    # Round 449 (item 2 round B): payments accounts and the agency default, read only.
    "payments_accounts.py",
    # Round 396 (Meta create round B): the Meta create rules, dormant until round C.
    "meta_create.py",
    # Round 397 (Meta create round C1): the reads before a create plan, read only.
    "meta_create_reads.py",
    # Round 398 (Meta create round C2): the context and dry run prepare routes.
    "meta_create_api.py",
    # Round 399 (Meta create round D1): the send order and lost answer rules, dormant until D2.
    "meta_create_flow.py",
    # Round 400 (Meta create round D2): the send and settle routes, off unless meta_create_send is on.
    "meta_create_send.py",
    # Round 401 (Meta create round E): the page.
    "static/meta-create.js", "static/meta-create.css",
    # Round 500 (H11.2): the landing pages campaign journey builders and reads.
    "campaign_journey.py",
    "campaign_journey_view.py",
    "geo_compare.py",
    # Round 597 (report opens, round A): when a client opens a report, off unless SEPT_REPORT_OPENS is on.
    "report_opens.py",
    # Round 700: the referral month as a one invoice coupon, off unless SEPT_REFERRAL_COUPON is on.
    "referral_coupon.py",
    # Round 708: the /pricing draft, public only with SEPT_PRICING_PAGE on.
    "pricing_page.py",
)


class MissingDeployedFile(Exception):
    """A file on the deployed manifest is absent: verification fails, never guesses."""


def deploy_manifest(root=None):
    """(digest16, files) over DEPLOYED_FILES; raises MissingDeployedFile.

    src/ files are read from `<root>/src` (the container, where deploy.sh
    staged them) or else from the repository's `src/` beside the portal
    directory, so the local verifier and the container hash the same bytes.
    """
    base = Path(root) if root else Path(__file__).resolve().parent
    digest = hashlib.sha256()
    files = []
    for rel in sorted(DEPLOYED_FILES):
        path = base / rel
        if rel.startswith("src/"):
            # The REPOSITORY copy wins wherever it exists. `portal/src` is a
            # staging directory scripts/deploy.sh fills from `src/` and
            # removes on exit; a deploy that dies before its trap runs leaves
            # it behind, stale. Preferring the staged copy meant the local
            # verifier hashed those stale bytes while the container ran fresh
            # ones, so `make verify` could report a mismatch on a deploy that
            # worked, or agree with itself about the wrong build. The
            # container has no repository copy, so it still reads the staged
            # one, and deploy.sh copies one from the other, so both sides
            # hash identical bytes.
            repo = base.parent / "src" / rel[4:]
            if repo.is_file():
                path = repo
        if not path.is_file():
            raise MissingDeployedFile(rel)
        data = path.read_bytes()
        digest.update(rel.encode("utf-8") + b"\0" + str(len(data)).encode("ascii") + b"\0" + data)
        files.append(rel)
    return digest.hexdigest()[:16], files


def deploy_digest(root=None):
    return deploy_manifest(root)[0]


# Round 919 (speed): the paper receipt printed this digest by reading and
# hashing every deployed file (about 400) on each request, most of its time.
# The running process's files do not change after it starts, so the receipt
# reads the digest computed once per process. /buildinfo and make verify keep
# deploy_manifest(), read fresh on every call. A failure is never kept: a
# missing file raises again on the next call, so the receipt never prints a
# stale or guessed build.
_digest_once = {}


def deploy_digest_once(root=None):
    key = str(Path(root).resolve()) if root else ""
    hit = _digest_once.get(key)
    if hit is None:
        hit = _digest_once[key] = deploy_manifest(root)[0]
    return hit


def cached_health(slug, actor, client, cfg, start, end, read):
    """Reuse only this actor/client/config/window for 45 seconds; never cache unknowns.

    Authorization remains in each route before this helper. The returned stamp
    is the actual check time, including on a cache hit. Cache is process local
    and bounded; no client or CRM HTML is cached.
    """
    key = hashlib.sha256(json.dumps([slug, actor, client, cfg, str(start), str(end)],
                                    sort_keys=True, default=str).encode()).hexdigest()
    now = time.monotonic()
    with _lock:
        hit = _health.get(key)
        if hit and now - hit[0] < 45:
            _health.move_to_end(key)
            return hit[1], hit[2]
    rows = read()
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    if rows and all(r.get("state") != "unknown" for r in rows):
        with _lock:
            _health[key] = (time.monotonic(), rows, stamp)
            _health.move_to_end(key)
            while len(_health) > 128:
                _health.popitem(last=False)
    return rows, stamp


def invalidate_health():
    with _lock:
        _health.clear()


PLATFORMS = (("Meta", "meta"), ("GA4", "ga4"), ("Google Ads", "gads"), ("Microsoft Ads", "msads"))


def breadcrumb(path, slug, key, query=""):
    """Round 4w (Codex, agreed): the parent link for a child route is
    rendered by the server, so a direct visit and the no JavaScript view
    carry the same way back; the browser never adds a second one.
    Budgets and the change review belong to their platform tab; Conversion
    credit belongs to Measurement."""
    from html import escape as esc
    if not slug:
        return ""
    base = f"/c/{esc(slug, quote=True)}?k={esc(key, quote=True)}"
    child = parent = ""
    if "/ads/" in path:
        # Round 139: the audit and budget pages carry the account menu, which
        # says where the page is; a crumb would say it twice (and "/budgets"
        # below would name Meta).
        return ""
    if path.endswith("/budgets") or path.endswith("/budget-change"):
        q = query or ""
        # Round 279: the Microsoft Ads plan names its own tab.
        plat = "gads" if "platform=gads" in q else "msads" if "platform=msads" in q else "meta"
        parent = (f"<a href='{base}&tab={plat}'>"
                  f"{'Google Ads' if plat == 'gads' else 'Microsoft Ads' if plat == 'msads' else 'Meta'}</a>")
        child = "Budget change review" if path.endswith("/budget-change") else "Budgets"
    elif path.endswith("/attribution"):
        parent = f"<a href='{base}&tab=measurement'>Measurement</a>"
        child = "Conversion credit"
    elif path.endswith("/studio"):
        # Round 6e: campaign creation belongs to its platform tab, the same
        # way Budgets does. The rail keeps Google Ads open underneath it.
        parent = f"<a href='{base}&tab=gads'>Google Ads</a>"
        child = "Create campaign"
    elif path.endswith("/meta/manage"):
        parent = f"<a href='{base}&tab=meta'>Meta</a>"
        child = "Manage campaigns"
    elif path.endswith("/manage"):
        parent = f"<a href='{base}&tab=gads'>Google Ads</a>"
        child = "Manage campaign"
    elif path.endswith("/optimize"):
        parent = f"<a href='{base}&tab=gads'>Google Ads</a>"
        child = "Optimization"
    # Round 8: /creative is its own top level tab; no breadcrumb parent.
    if not child:
        return ""
    return (f"<nav class='ws-breadcrumb' data-ws-breadcrumb aria-label='Breadcrumb'>{parent} / "
            f"<span aria-current='page'>{esc(child)}</span></nav>")


def creative_intelligence_enabled():
    """Round 110 (Jefe, 2026-09-23): Creative Intelligence and Discovery are
    not product grade yet. This is the launch switch: 1 shows them to every
    workspace. Off, they are scoped by creative_intelligence_visible."""
    return os.environ.get("SEPT_CREATIVE_INTELLIGENCE", "0").strip() == "1"


def creative_intelligence_slugs():
    """The workspaces that keep the features while they are being built.
    Comma separated slugs from the deploy; empty means none."""
    raw = os.environ.get("SEPT_CREATIVE_INTELLIGENCE_SLUGS", "")
    return {s.strip().lower() for s in raw.split(",") if s.strip()}


def creative_intelligence_visible(slug, is_admin):
    """Round 110b (Jefe): "I want to be able to work on it, so don't hide it
    for Example Nonprofit or for the admin view, which is me, but don't have it show
    for any other clients or any other future clients."

    Visible when the launch switch is on, or the viewer is the agency's
    system admin (SEPT_ADMIN_EMAILS, or the admin key), or the workspace is on
    the allowlist (deploy default: example_client). Everyone else, in every other
    workspace, now and future, sees nothing and gets a 404."""
    if creative_intelligence_enabled() or is_admin:
        return True
    return bool(slug) and str(slug).lower() in creative_intelligence_slugs()


def _grip(label) -> str:
    """The handle a rail item is dragged by, or moved with the arrow keys."""
    e = html.escape(str(label), quote=True)
    return (f"<button type='button' class='ws-grip' data-rail-grip aria-label='Move {e}' "
            f"title='Drag to move, or use the arrow keys'><span aria-hidden='true'></span></button>")


def settings_tabs(slug, current, *, key="", admin_key="", can_setup=False) -> str:
    """Round 130 (Jefe: "funnel studio just needs to be in settings ... same
    with connections"): the three pages Settings holds, as tabs on each of
    them. Only the ones this person can open are shown."""
    e = html.escape
    q = f"?k={admin_key}" if admin_key else ""
    tabs = []
    if can_setup:
        tabs.append(("general", "General", f"/admin/{slug}{q}"))
    tabs.append(("connections", "Connections", f"/c/{slug}?" + (f"k={key}&" if key else "") + "tab=connections"))
    if can_setup:
        tabs.append(("studio", "Funnel Studio", f"/admin/{slug}/funnel{q}"))
    if len(tabs) < 2:
        return ""
    return ("<nav class='set-tabs' aria-label='Settings'>"
            + "".join(f"<a href='{e(href, quote=True)}'" + (" aria-current='page' class='on'" if k == current else "")
                      + f">{e(label)}</a>" for k, label, href in tabs) + "</nav>")


# Round 130 (Jefe: "i need to be able to drag and change the position of
# them"). The client rail's items, each a block a person can drag, and the
# default order. A person's own order is kept with their pins (prefs
# rail_order: {"top": [...], "platforms": [...]}); a key they never placed
# keeps its default place after the ones they did.
RAIL_KEYS = ("overview", "platforms", "measurement", "pacing", "crm", "creative", "discovery", "intelligence",
             "settings", "brain")


def rail_order(value) -> dict:
    """A stored or posted order, cleaned: known keys only, each once."""
    value = value if isinstance(value, dict) else {}
    plats = {t for _l, t in PLATFORMS}

    def clean(items, known):
        out = []
        for k in items if isinstance(items, list) else []:
            k = str(k)
            if k in known and k not in out:
                out.append(k)
        return out
    return {"top": clean(value.get("top"), set(RAIL_KEYS)), "platforms": clean(value.get("platforms"), plats)}


def _ordered(blocks, order):
    """blocks: [(key, html)] in the default order; the person's placed keys
    first, in their order, then the rest as they were."""
    by = dict(blocks)
    placed = [k for k in order if k in by]
    return [(k, by[k]) for k in placed] + [(k, h) for k, h in blocks if k not in placed]


def fold_state(value) -> dict:
    """A stored fold preference, cleaned: {"folded": bool, "v": int}.
    None (nothing stored, or unread) is open: a first visit shows it all."""
    value = value if isinstance(value, dict) else {}
    try:
        v = max(0, int(value.get("v") or 0))
    except (TypeError, ValueError):
        v = 0
    return {"folded": value.get("folded") is True, "v": v}


def fold_controls(nav_id: str, fold, fold_url: str) -> tuple:
    """(attributes for the rail, the fold button, the edge button).

    Round 142 (Jefe): the rail collapses to an edge so a client's data gets
    the whole screen. The fold button sits at the top of the rail; the edge
    is its own button (aria-expanded, aria-controls).
    Round 162 (Jefe: "I only know it is there if I hover, but I want the
    option to click to hide it or click to make it appear"): a click on the
    edge opens the menu and keeps it open; hovering it still gives a peek
    after a short pause. The Menu button at the top of the page (menu_button)
    does the same from anywhere. Phone widths keep their menu (workspace.css)."""
    esc = html.escape
    st = fold_state(fold)
    attrs = (f" data-fold-url='{esc(fold_url, quote=True)}' data-fold-v='{st['v']}'"
             + (" data-fold-stored='1'" if fold is not None else ""))
    cls = " ws-folded" if st["folded"] else ""
    word = FOLD_WORDS[st["folded"]]
    button = (f"<button type='button' class='ws-fold' data-ws-fold aria-controls='{esc(nav_id, quote=True)}' "
              f"aria-expanded='{'false' if st['folded'] else 'true'}' "
              f"aria-label='{word}' "
              f"title='{word} ([)'>"
              f"<span aria-hidden='true'>{'&#8250;' if st['folded'] else '&#8249;'}</span></button>")
    edge = (f"<button type='button' class='ws-edge' data-ws-edge aria-controls='{esc(nav_id, quote=True)}' "
            f"aria-expanded='false' aria-label='Show the menu' title='Show the menu'><span aria-hidden='true'>"
            f"&#8250;</span></button>")
    return attrs, cls, button, edge


def rail_dot(label: str) -> str:
    """Round 250 (Jefe, Option 1, round D): an item's dot, which the folded
    64px strip draws as the item's initials (a client level item has no icon
    of its own) with its full name on hover. Open, it is the dot it always was."""
    plain = html.unescape(re.sub(r"<[^>]*>", "", str(label or ""))).strip()
    words = [w for w in re.split(r"[\s/&]+", plain) if w and w[0].isalnum() and w.lower() not in ("and", "of", "the")]
    if not words:
        ini = ""
    elif len(words) == 1:
        w = words[0]
        ini = w if len(w) <= 3 and (w.isupper() or any(ch.isdigit() for ch in w)) else w[:1]
    else:
        ini = words[0][:1] + words[1][:1]
    esc = html.escape
    return (f"<span class='ws-nav-dot' aria-hidden='true' data-ini='{esc(ini.upper(), quote=True)}' "
            f"title='{esc(plain, quote=True)}'></span>")


# Round 162: what the fold controls say, folded (True) or open (False).
FOLD_WORDS = {False: "Hide the menu", True: "Show the menu"}
MENU_ICON = ("<svg class='ws-menu-ico' viewBox='0 0 20 20' width='18' height='18' aria-hidden='true' focusable='false'>"
             "<path d='M3 5h14M3 10h14M3 15h14' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' "
             "fill='none'/></svg>")


def menu_button(rail_html: str) -> str:
    """Round 162 (Jefe: "most people are going to be confused because it
    doesn't show"): the Menu button at the top of every page that has a rail
    (the agency and staff admin pages and a client's pages). It names the
    rail's nav (aria-controls) and says whether the menu is open
    (aria-expanded); a click, Enter or Space shows or hides it, and the
    browser keeps the choice (workspace.js). "" when the page has no rail.
    Wide screens only: on a phone the rail's own bar carries Menu."""
    m = re.search(r"<nav id='([^']+)'", rail_html or "")
    if not m:
        return ""
    head = (rail_html or "").split(">", 1)[0]
    folded = bool(re.search(r"class='[^']*\bws-folded\b", head))
    word = FOLD_WORDS[folded]
    return (f"<button type='button' class='ws-railbtn' data-ws-rail-toggle aria-controls='{m.group(1)}' "
            f"aria-expanded='{'false' if folded else 'true'}' title='{word}'>"
            f"{MENU_ICON}<span>Menu</span></button>")


def _phone_menu(scope: str, current: str) -> str:
    """The rail's bar on a phone: Menu, and where the page is. It opens the
    menu over the page as a shared panel (Close, Escape and a tap outside
    close it, panels.js)."""
    esc = html.escape
    return (f"<button type='button' class='ws-mobile-toggle' data-ws-menu data-panel-opener aria-expanded='false' "
            f"aria-controls='ws-nav-{esc(scope)}'>{MENU_ICON}<span class='ws-menu-word'>Menu</span>"
            f"<span class='ws-menu-here' data-ws-current>{esc(current)}</span><span aria-hidden='true'>⌄</span></button>")


# The phone menu's own visible Close (a shared panel's close, panels.js).
MENU_CLOSE = ("<button type='button' class='ws-menu-close' data-panel-close>"
              "<span>Close</span><span aria-hidden='true'>&times;</span></button>")


# The rail's own brand, where no white label applies (brand.rail replaces it).
DEFAULT_CHROME = {
    "mobile": "<span class='ws-mobile-brand' aria-label='September'>S<span>.</span></span>",
    "wordmark": "<div class='ws-wordmark'>SEPTEMBER<span>Reporting workspace</span></div>",
    "foot": "<div class='ws-rail-foot'>Evidence. Decisions. Progress.</div>"}


# Round 247 (Jefe, Option 1, round B): the platform switcher. Its words for a
# connection are the Connections card's (admin_pages.STATE_LABEL), its dot the
# card's tone; the state comes from the portal's one rule (app.conn_state).
SWITCH_WORDS = {"live": ("Connected", "ok"), "incomplete": ("Connection incomplete", "warn"),
                "none": ("Not connected", "off"), "failed": ("Sign in stopped working", "warn")}


def switch_status(state: str, accounts: int = 0) -> tuple:
    """(status line, dot tone) for one platform, from what the portal
    recorded: the connection's state and, when connected, how many accounts
    it reads. No account count is said when none was counted."""
    word, tone = SWITCH_WORDS.get(state, SWITCH_WORDS["none"])
    if state == "live" and accounts > 0:
        word += f" · {accounts} account" + ("" if accounts == 1 else "s")
    return word, tone


def switcher(current, slug, key, *, connected=(), pinned=None, order=None, agency=False, status=None,
             scope="") -> str:
    """One button naming the open platform and its status, and the list it
    opens: a search box, Starred (the pinned platforms, in the order the
    client level's Platforms group has), Other platforms, then the way to
    connect another. Rendered as links, so it works without a script
    (a native disclosure); workspace.js adds search, Escape, a click outside
    and the arrow keys. Only platforms that have a platform view are listed
    (platform_registry); `status` is {platform: (state, accounts)}."""
    try:
        import ads_platforms as AP
    except ImportError:  # pragma: no cover - package layout
        from portal import ads_platforms as AP
    esc = html.escape
    order = rail_order(order)
    connected = set(connected or ())
    pins = set(pinned) if pinned is not None else set(connected)
    status = status or {}
    names = dict((t, label) for label, t in PLATFORMS)
    seq = [t for t, _h in _ordered([(t, "") for _l, t in PLATFORMS], order["platforms"]) if t in _PR.PLATFORMS]

    def line(t):
        state, count = status.get(t) or (("live" if t in connected else "none"), 0)
        return switch_status(state, count)

    def mark(t):
        head = AP.PLATFORMS.get(t) or AP.OTHER_HEADS.get(t) or {"mark": names[t][:1]}
        return f"<span class='axnav-mark axnav-mark-{esc(t)}' aria-hidden='true'>{esc(head['mark'])}</span>"

    def home(t):
        built = [it for it in AP.entries(t, slug, key, agency=agency) if it[3]]
        built.sort(key=lambda it: AP.PLACE.index(it[0]) if it[0] in AP.PLACE else len(AP.PLACE))
        return built[0][2] if built else ""

    def row(t):
        url = home(t)
        if not url:
            return ""
        word, tone = line(t)
        here = " aria-current='true'" if t == current else ""
        return (f"<li><a class='ws-sw-row' href='{esc(url, quote=True)}' data-ws-switch-row='{esc(t)}'"
                f" data-name='{esc(names[t].lower(), quote=True)}'{here}>{mark(t)}"
                f"<span class='ws-sw-text'><span class='ws-sw-name'>{esc(names[t])}</span>"
                f"<small class='ws-sw-status'>{esc(word)}</small></span>"
                f"<span class='ws-sw-dot ws-sw-{tone}' aria-hidden='true'></span></a></li>")

    def group(word, rows, kind):
        body = "".join(row(t) for t in rows)
        return (f"<div class='ws-sw-group' data-ws-switch-group='{kind}'><p class='ws-sw-head'>{word}</p>"
                f"<ul>{body}</ul></div>") if body else ""

    starred = [t for t in seq if t in pins]
    other = [t for t in seq if t not in pins]
    word, _tone = line(current)
    # Round 537: a platform with its own pages but no rail row (TikTok) is
    # named by its label, never by its key.
    name = names.get(current) or AP.label(current)
    list_id = f"ws-sw-{esc(scope or slug)}"
    q = urllib.parse.quote(str(slug), safe="")
    connect = f"/c/{q}?k={urllib.parse.quote(key)}&tab=connections" if key else f"/c/{q}?tab=connections"
    return (f"<details class='ws-sw' data-ws-switch data-panel><summary class='ws-sw-btn' aria-controls='{list_id}' "
            f"title='Switch platform'>{mark(current)}<span class='ws-sw-text'>"
            f"<span class='ws-sw-name'>{esc(name)}</span><small class='ws-sw-status'>{esc(word)}</small></span>"
            f"<span class='ws-sw-caret' aria-hidden='true'>&#8964;</span></summary>"
            f"<div class='ws-sw-list' id='{list_id}' role='group' aria-label='Platforms'>"
            f"<input type='search' class='ws-sw-search' data-ws-switch-search hidden autocomplete='off' "
            f"placeholder='Find a platform' aria-label='Find a platform'>"
            + group("Starred", starred, "starred") + group("Other platforms", other, "other")
            + "<p class='ws-sw-none' data-ws-switch-none hidden>No platform matches</p>"
            f"<a class='ws-sw-connect' href='{esc(connect, quote=True)}' data-ws-switch-connect>"
            f"<span aria-hidden='true'>+</span> Connect another platform</a></div></details>")


def navigation(path, slug, key, admin_key, can_crm, nav_up, connected=None, pinned=None, pin_url="",
               setup=False, people=None, chrome=None, order=None, order_url="", agency=False, fold=None,
               fold_url="", adflow_url="", platform_menu="", client_name="", platform_status=None):
    """Links are affordances, never permissions. Existing route gates still run.

    Round 4s (Jefe, 2026-09-07): the platforms sit under one Platforms group
    and the person pins the ones they want on the rail. `connected` names
    the platforms this client has connected; `pinned` is the person's own
    list (None: every connected platform), kept per person in the store
    when they are signed in and in their browser otherwise; `pin_url` is
    where a pin change posts, empty when nobody is signed in. An unpinned
    platform stays in the rail's markup, hidden, so a pin change never
    needs a page.

    Round 120: `key` is empty for a signed in person whose own role opens
    the client (they never carry the share key); `setup` gives an agency
    owner, admin or manager the setup doors without the admin key, which
    only September's staff carry (`admin_key`); `people` is whether the
    person may read the CRM (None: follow can_crm, as before). `chrome` is
    the white label (brand.rail): the phone header, the wordmark and the
    foot in the agency's name; None keeps ours.

    Round 144: `adflow_url` is Flightdeck on the agency rail (portal/adflow.py
    decides who has it: September's staff, and an agency's people once it
    is turned on for that agency); "" leaves it off.

    Round 246 (Jefe, Option 1): `platform_menu` is the open platform's menu
    (ads_platforms.menu). With it, this rail is that platform's: a way back
    to the client (`client_name`) and the menu, in place of the client's
    items. The rail's id names the platform, so Turbo draws a new rail on the
    way in and out and keeps it between the platform's pages. Pins, order and
    fold are the same stored choices, untouched here.
    """
    if people is None:
        people = can_crm
    if not path.startswith(("/c/", "/admin", "/org/")):
        return ""
    esc = html.escape
    order = rail_order(order)
    links = []
    group = ""
    plat_blocks = []
    if slug:
        base = f"/c/{slug}?k={key}" if key else f"/c/{slug}?"
        connected = set(connected or ())
        pins = set(pinned) if pinned is not None else set(connected)
        items = ""
        # Round 8 (Jefe): Google Ads carries its working sub tabs on the
        # rail -- shown on hover or focus, and held open by the plus toggle
        # or while one of those pages is the page. Writers only; a share
        # link's rail never grows the doors it cannot open.
        # Round 139: the agency's people have the account menu on every
        # Google Ads page, so the rail does not hold the same doors open too.
        # Round 246 (Jefe, Option 1: one menu): a platform's pages are its
        # own menu, drawn in this rail when the platform is open
        # (`platform_menu`). The client level lists the pinned platforms
        # only; the plus lists that held the same doors are gone.
        def _plat_href(tab):
            # Round 331: the agency's Meta opens Meta's account menu directly
            # (?tab=meta would answer with a redirect there).
            if agency and tab == "meta":
                return f"/c/{slug}/ads/meta" + (f"?k={key}" if key else "")
            return base + "&tab=" + tab

        for label, tab in PLATFORMS:
            shown = tab in pins
            pin_btn = (f"<button type='button' class='ws-pin' data-pin='{tab}' data-label='{esc(label)}' aria-pressed='{'true' if shown else 'false'}' "
                       f"aria-label='{'Unpin' if shown else 'Pin'} {esc(label)}' title='{'Unpin from the rail' if shown else 'Pin to the rail'}'></button>")
            unconn = "" if tab in connected else " <span class='ws-unconnected' title='not connected'>&middot;</span>"
            plat_blocks.append((tab, (
                f"<div class='ws-block' data-rail-key='{tab}'>"
                f"<div class='ws-item' data-plat='{tab}'{'' if shown else ' hidden'}>"
                f"{_grip(label)}<a href='{esc(_plat_href(tab), quote=True)}' data-ws-tab='{tab}'>{rail_dot(label)}{esc(label)}"
                f"{unconn}</a>{pin_btn}</div></div>")))
        items = "".join(h for _k, h in _ordered(plat_blocks, order["platforms"]))
        group = (f"<details class='ws-group' open data-pin-url='{esc(pin_url, quote=True)}' data-rail-list='platforms'>"
                 f"<summary>Platforms</summary>{items}</details>")
        links = [("Overview", base + "&tab=overview", "overview")]
        after = [("Measurement", base + "&tab=measurement", "measurement"),
                 ("Pacing", f"/c/{slug}/pacing" + (f"?k={key}" if key else ""), "pacing")]
        if people:
            after.append(("People", f"/c/{slug}/crm", "crm"))
        # Round 130 (Jefe: "funnel studio just needs to be in settings ...
        # same with connections"): one Settings item; General, Connections
        # and Funnel Studio are its tabs (settings_tabs). A person who cannot
        # set the client up still reaches Connections through it.
        if admin_key:
            # Round 109 (Jefe): "I need to be able to get there without
            # having to type that in the url".
            after += [("Settings", f"/admin/{slug}?k={admin_key}", "settings"),
                      # Round 111: the Brain, agency only (the route enforces it).
                      ("Brain", f"/admin/{slug}/brain?k={admin_key}", "brain")]
            # Round 130: "Agency admin" opened /admin, the same page as
            # "All clients" below the rail; one door now.
        elif setup:
            # Round 120: the agency's own owners, admins and managers set
            # their clients up. Same doors, no key: their sign in opens them.
            after += [("Settings", f"/admin/{slug}", "settings"),
                      ("Brain", f"/admin/{slug}/brain", "brain")]
        else:
            after.append(("Settings", base + "&tab=connections", "settings"))
    else:
        # Round 28 (Jefe, from TapClicks): Connections sits on the agency
        # rail -- the Manage Data Sources screen, every platform with what
        # is connected on it, one door away from anywhere at the agency
        # level.
        # Round 130: no "Agency admin" here either; "All clients" under the
        # rail is that page.
        after = ([("Agency pacing", f"/admin/pacing?k={admin_key}", "pacing"),
                  ("Connections", f"/admin/connections?k={admin_key}", "connections")]
                 if admin_key else [])
        # Round 139: the agency's grid of every account's audit and budget,
        # its own agency's inside an agency's pages.
        org_here = re.match(r"^/org/([^/?#]+)", path or "")
        if admin_key or org_here:
            after.insert(0, ("Audit and budget", f"/org/{org_here.group(1)}/ads" if org_here
                             else f"/admin/ads?k={admin_key}", "ads"))
        # Round 130 (Jefe, from the TapClicks eDashboard): Dashboards on the
        # agency rail. Inside an agency's pages it opens that agency's
        # Dashboards (portal/client_dashboards.py); elsewhere, the page that
        # lists every agency.
        if admin_key:
            org_page = re.match(r"^/org/([^/?#]+)", path or "")
            dash_url = (f"/org/{org_page.group(1)}/dashboards" if org_page
                        else f"/admin/dashboards?k={admin_key}")
            after.insert(0, ("Dashboards", dash_url, "dashboards"))
        # Round 144 (Jefe, Oct 3): Flightdeck, the agency's pacing at the ad
        # account level, a product of its own beside the client level.
        if adflow_url:
            at = next((i + 1 for i, item in enumerate(after) if item[2] == "ads"), len(after))
            after.insert(at, ("Flightdeck", adflow_url, "flightdeck"))
    scope = (slug or "clients") + "-" + hashlib.sha256(repr(links + after).encode()).hexdigest()[:8]

    def item(label, url, name):
        return (f"<a href='{esc(url, quote=True)}' data-ws-tab='{name}'>"
                f"{rail_dot(label)}{label}</a>")

    # Round 9 (Jefe): Creative is a PARENT tab holding Creative briefs and
    # Creative library as its two sub tabs, the same hover-and-plus pattern
    # Google Ads carries. Writers only, like everything the sub tabs open.
    creative_group = creative_main = ""
    creative_extra = []
    if slug and can_crm:
        creative_open = path.endswith(("/creative", "/creative-briefs"))
        creative_main = (
            f"<div class='ws-item ws-has-sub{' open' if creative_open else ''}'>"
            f"<a href='/c/{esc(slug, quote=True)}/creative' data-ws-tab='creative-parent'>"
            f"{rail_dot('Creative')}Creative</a>"
            f"<button type='button' class='ws-sub-toggle' data-sub-toggle "
            f"aria-expanded='{'true' if creative_open else 'false'}' "
            f"aria-label='Creative tools' title='Creative tools'>+</button></div>"
            f"<div class='ws-sub'>"
            f"<a href='/c/{esc(slug, quote=True)}/creative-briefs' data-ws-tab='briefs'>Creative briefs</a>"
            f"<a href='/c/{esc(slug, quote=True)}/creative' data-ws-tab='creative'>Creative library</a>"
            f"</div>")
        if creative_intelligence_visible(slug, bool(admin_key)):
            creative_extra = [
                ("discovery", f"<div class='ws-block' data-rail-key='discovery'>{_grip('Discovery brands')}"
                              f"{item('Discovery brands', f'/c/{slug}/discovery-brands', 'discovery')}</div>"),
                ("intelligence", f"<div class='ws-block' data-rail-key='intelligence'>{_grip('Creative Intelligence')}"
                                 f"{item('Creative Intelligence', f'/c/{slug}/creative-intelligence', 'intelligence')}"
                                 "</div>")]
        creative_group = creative_main

    pm_platform = ""
    if slug and platform_menu:
        found = re.search(r"data-axnav data-platform='([a-z0-9]+)'", platform_menu)
        pm_platform = found.group(1) if found else "x"
    if pm_platform:
        back_url = f"/c/{slug}" + (f"?k={key}" if key else "")
        name = client_name or slug
        items = (f"<a class='ws-back' href='{esc(back_url, quote=True)}' data-ws-back-client "
                 f"title='Back to {esc(name, quote=True)}'><span aria-hidden='true'>&#8249;</span>"
                 f"<span class='ws-back-name'>{esc(name)}</span></a>"
                 # Round 247: the platform switcher, under the way back.
                 + switcher(pm_platform, slug, key, connected=connected, pinned=pinned, order=order,
                            agency=agency, status=platform_status, scope=f"{scope}-{pm_platform}")
                 + platform_menu)
    elif slug:
        # Round 130: each rail item is a block the person can drag; their
        # order, else the default one.
        def block(k, inner, label):
            return f"<div class='ws-block' data-rail-key='{k}'>{_grip(label)}{inner}</div>"
        blocks = [(l[2], block(l[2], item(*l), l[0])) for l in links]
        if group:
            blocks.append(("platforms", f"<div class='ws-block ws-block-group' data-rail-key='platforms'>"
                                        f"{_grip('Platforms')}{group}</div>"))
        blocks += [(l[2], block(l[2], item(*l), l[0])) for l in after if l[2] in ("measurement", "pacing", "crm")]
        if creative_group:
            blocks.append(("creative", block("creative", creative_main, "Creative")))
            if creative_extra:
                blocks += creative_extra
        blocks += [(l[2], block(l[2], item(*l), l[0])) for l in after if l[2] not in ("measurement", "pacing", "crm")]
        items = (f"<div class='ws-order' data-rail-list='top' data-order-url='{esc(order_url, quote=True)}'>"
                 + "".join(h for _k, h in _ordered(blocks, order["top"])) + "</div>")
    else:
        items = "".join(item(*l) for l in links) + group + "".join(item(*l) for l in after)
    chrome = chrome or DEFAULT_CHROME
    # Round 120: a white label rail differs from ours in its brand, so its
    # permanent id differs too, and Turbo never carries one into the other.
    if chrome.get("wordmark", "").find("bw-wordmark") >= 0:
        scope += "-w" + hashlib.sha256(chrome["wordmark"].encode()).hexdigest()[:6]
    if pm_platform:
        scope += "-p-" + pm_platform
    f_attrs, f_cls, f_button, f_edge = fold_controls(f"ws-nav-{scope}", fold, fold_url)
    return (f"<aside class='ws-rail{f_cls}' id='ws-rail-{esc(scope)}' data-turbo-permanent{f_attrs}>"
            f"{f_edge}{f_button}"
            f"<div class='ws-mobile-head'>{chrome.get('mobile', '')}"
            f"{_phone_menu(scope, 'Workspace')}</div>"
            f"{chrome.get('wordmark', '')}"
            f"<nav id='ws-nav-{esc(scope)}' aria-label='Workspace' data-panel"
            + (f" data-ws-platform='{esc(pm_platform)}'" if pm_platform else "") + ">"
            f"{MENU_CLOSE}{items}{nav_up}</nav>"
            f"{chrome.get('foot', '')}</aside>")


# ------------------------------------------------------------ the admin area (round 146)
# Jefe, Oct 3 2026: "if this is the admin look then i need a sidebar where i
# can go to other sections like dashboards data sources (where connections
# will show as an option to click) ... i can click out of it to go back to
# admin once i am there ... that sidebar needs to be there for all admin
# settings view so this will not be the same sidebar as what is there in the
# client view and should not appear in the client view", grouped like
# TapClicks' Platform Management ("dont copy word for word but it needs to be
# grouped and make complete sense"), and "access shuld be in system
# gear(admin) where I can invite users, set permissions (roles), etc".
#
# The admin area is every page that is not one client: September's staff
# console (/admin and its pages) and an agency's own pages (/org/<oid>). A
# client's pages keep the client rail (navigation above); the two never mix.

ADMIN_GEAR = "&#9881;"


def admin_groups(*, oid="", caps=frozenset(), staff=False, akq="", flightdeck=False, discovery=False,
                 callrail=False, lms_estimate=False, tiktok=False):
    """[(group, [(key, label, url, paths)])] for the admin sidebar. `paths`
    are the page paths an item stands for: "=/x" is that page only, "/x" is it
    and every page under it. Links are affordances, never permissions: each
    route keeps its own gate, and an item a person cannot use is not drawn.

    oid      an agency's pages (its people, or staff inside it); "" is the
             staff console
    caps     the person's capabilities in that agency (access.py)
    akq      the staff console's key query ("?k=..."), "" elsewhere
    callrail the person may set the agency's CallRail key (round 533: an
             owner or admin of the whole agency, or staff; the caller
             decides with the route's own rule)
    tiktok   the agency's TikTok Ads page (round 1005, connectors review
             C6): the caller passes it only when that page's own rule lets
             the person in and the TikTok app is set up
    lms_estimate  the staff console's Search estimate item (round 605,
             decisions Oct 28 item 5): drawn only when the estimate screen's
             own switch lets staff in, so the sidebar never links to a 404.
             Staff console only, never an agency's pages.
    """
    if oid:
        o = f"/org/{oid}"
        business = [("clients", "Clients", o, [f"={o}", f"{o}/clients"])]
        # Round 311 (TapClicks P6a): client groups, for a person who adds clients.
        if "clients" in caps:
            business.append(("client-groups", "Client groups", f"{o}/client-groups", [f"{o}/client-groups"]))
        # Dashboards are the agency's reporting templates (round 145: one
        # layout applies to every client), as TapClicks keeps Dashboards with
        # its templates, apart from the business's own records.
        reporting = ([("dashboards", "Dashboards", f"{o}/dashboards", [f"{o}/dashboards"]),
                      # Round 153c: Report Studio, the agency's reports.
                      ("reports", "Report Studio", f"{o}/reports", [f"{o}/reports"])]
                     if "view" in caps else [])
        products = ([("flightdeck", "Flightdeck", f"{o}/flightdeck", [f"{o}/flightdeck", f"{o}/adflow"])]
                    if flightdeck else [])
        if "work" in caps:
            products.append(("ads", "Audit and budget", f"{o}/ads", [f"{o}/ads"]))
        data = [("connections", "Connections", f"{o}/connections", [f"{o}/connections", f"{o}/data", f"{o}/connectors"])]
        if callrail:
            data.append(("callrail", "CallRail", f"{o}/callrail", [f"{o}/callrail"]))
        if tiktok:
            data.append(("tiktok", "TikTok Ads", f"{o}/tiktok", [f"{o}/tiktok"]))
        access = [("users", "Users", f"{o}/users", [f"{o}/users"]),
                  ("roles", "Roles and permissions", f"{o}/roles", [f"{o}/roles"]),
                  ("sign-ins", "Client sign ins", f"{o}/sign-ins", [f"{o}/sign-ins"])]
        prefs = ([("brand", "White label", f"{o}/brand", [f"{o}/brand"]),
                  ("alerts", "Alerts", f"{o}/alerts", [f"{o}/alerts"]),
                  # Round 149 (defect 2): /org/<oid>/domain is a POST only
                  # (agency_domain.org_domain), so the item opens the Domain
                  # section of the White label page, where that form lives.
                  ("domain", "Domain", f"{o}/brand#domain", [f"{o}/domain"])] if "brand" in caps else [])
        billing = [("billing", "Plan and billing", f"{o}/billing", [f"{o}/billing"])]
        groups = [("Your business", business), ("Reporting", reporting), ("Products", products), ("Data sources", data),
                  ("Access", access), ("Preferences", prefs), ("Billing", billing)]
    else:
        business = [("clients", "Clients", f"/admin{akq}", ["=/admin", "/admin/clients"]),
                    ("agencies", "Agencies", f"/admin/agencies{akq}", ["/admin/agencies"])]
        reporting = [("dashboards", "Dashboards", f"/admin/dashboards{akq}", ["/admin/dashboards"]),
                     ("reports", "Report Studio", f"/admin/reports{akq}", ["/admin/reports"])]
        products = [("flightdeck", "Flightdeck", f"/admin/flightdeck{akq}", ["/admin/flightdeck", "/admin/adflow"]),
                    ("ads", "Audit and budget", f"/admin/ads{akq}", ["/admin/ads"]),
                    ("pacing", "Agency pacing", f"/admin/pacing{akq}", ["=/admin/pacing"])]
        if lms_estimate:
            products.append(("lms-estimate", "Search estimate", f"/admin/lms-estimate{akq}", ["/admin/lms-estimate"]))
        data = [("connections", "Connections", f"/admin/connections{akq}", ["/admin/connections"]),
                ("gads-assignments", "Google Ads accounts", f"/admin/gads-assignments{akq}",
                 ["/admin/gads-assignments", "/admin/gads-agency"]),
                ("msads-assignments", "Microsoft Ads accounts", f"/admin/msads-assignments{akq}",
                 ["/admin/msads-assignments", "/admin/msads-agency"]),
                ("ledger", "Account ledger", f"/admin/ledger{akq}", ["/admin/ledger"]),
                ("credentials", "Credentials", f"/admin/credentials{akq}", ["/admin/credentials", "/admin/mailbox"])]
        access = [("people", "People", f"/admin/people{akq}", ["/admin/people"]),
                  ("roles", "Roles and permissions", f"/admin/roles{akq}", ["/admin/roles"])]
        billing = [("billing", "Billing", f"/admin/billing{akq}", ["/admin/billing"])]
        system = [("readiness", "Readiness", f"/admin/readiness{akq}", ["/admin/readiness"]),
                  ("feature-access", "Feature access", f"/admin/feature-access{akq}",
                   ["/admin/feature-access", "/admin/creative-access"])]
        if discovery:
            system.append(("discovery", "Discovery catalog", "/admin/discovery", ["/admin/discovery", "/system/discovery"]))
        groups = [("Your business", business), ("Reporting", reporting), ("Products", products), ("Data sources", data),
                  ("Access", access), ("Billing", billing), ("System", system)]
    return [(label, items) for label, items in groups if items]


def admin_current(groups, path) -> str:
    """The item a page belongs to: the longest of its paths that the page is
    (or is under); "" when none."""
    best, size = "", -1
    path = (path or "").rstrip("/") or "/"
    for _label, items in groups:
        for key, _text, _url, paths in items:
            for p in paths:
                exact = p.startswith("=")
                p = p.lstrip("=")
                if (path == p or (not exact and path.startswith(p + "/"))) and len(p) > size:
                    best, size = key, len(p)
    return best


def admin_trail(path, groups, *, roots, title="", referrer=""):
    """Round 150b (Jefe, Oct 7: "/admin and the pages it links to have no back
    link or breadcrumb in the page body"): the trail every page under /admin
    and /org draws in its body, and its back link.

    roots     [(label, url)] from the top down to the area's home ("Admin";
              or "Admin", "Agencies", the agency for staff inside one; or the
              agency for its own people)
    title     the page's own name, the last step when it is not a menu item
    referrer  the page the person came from: when it is one of the steps, the
              step and the back link go back to it exactly as it was (its
              search, filters and page kept)

    Each step is a link but the last; "" when the page is the area's home."""
    import urllib.parse as up
    esc = html.escape
    path = (path or "").rstrip("/") or "/"

    def bare(u):
        return (up.urlsplit(u).path.rstrip("/") or "/")
    ref = up.urlsplit(referrer or "")
    ref_path = (ref.path.rstrip("/") or "/") if ref.path else ""

    def kept(u):
        # The list as the person left it, when they came from it.
        if ref_path and bare(u) == ref_path and ref.query and ref_path != path:
            return f"{ref.path}?{ref.query}"
        return u
    steps = list(roots)
    current = admin_current(groups, path)
    item = next(((t, u) for _g, items in groups for k, t, u, _p in items if k == current), None)
    if item and steps and bare(item[1]) != bare(steps[-1][1]):
        steps.append(item)
    if steps and bare(steps[-1][1]) == path:
        last = title or steps[-1][0]   # the page is this step itself, named as its heading names it
        steps.pop()
    else:
        last = title or (item[0] if item else "")
    if not steps:
        return ""
    links = "".join(f"<li><a href='{esc(kept(u), quote=True)}'>{esc(t)}</a></li>" for t, u in steps)
    back_t, back_u = steps[-1]
    return (f"<nav class='ws-trail' data-ws-trail aria-label='Breadcrumb'>"
            f"<a class='ws-trail-back' href='{esc(kept(back_u), quote=True)}' data-ws-back>"
            f"<span aria-hidden='true'>&larr;</span> Back to {esc(back_t)}</a>"
            f"<ol>{links}<li><span aria-current='page'>{esc(last)}</span></li></ol></nav>")


CLIENT_TABS = {"overview": "Overview", "meta": "Meta", "ga4": "GA4", "gads": "Google Ads", "msads": "Microsoft Ads",
               "measurement": "Measurement", "connections": "Connections"}


def client_trail(path, query_tab, *, roots, client, client_url, referrer=""):
    """Round 150b, the client pages: "Admin / Clients / Harbor Dental /
    Google Ads" for staff, the agency's own for its people (roots), with the
    same Back link rules as admin_trail. A shared link's viewer has no roots
    and gets no trail (nothing above the client is theirs)."""
    import urllib.parse as up
    esc = html.escape
    if not roots:
        return ""
    parts = [p for p in (path or "").strip("/").split("/") if p]
    if len(parts) == 2:
        t = str(query_tab or "overview")
        last = CLIENT_TABS.get(t) or (t.replace("_", " ").replace("-", " ").capitalize()[:40] or "Overview")
    else:
        last = " ".join(parts[2:3]).replace("-", " ").capitalize() if len(parts) > 2 else "Overview"
        last = {"Crm": "CRM", "Pacing": "Pacing"}.get(last, last)
    steps = list(roots) + [(client, client_url)]
    ref = up.urlsplit(referrer or "")
    ref_path = (ref.path.rstrip("/") or "/") if ref.path else ""

    def kept(u):
        if ref_path and up.urlsplit(u).path.rstrip("/") == ref_path and ref.query:
            return f"{ref.path}?{ref.query}"
        return u
    links = "".join(f"<li><a href='{esc(kept(u), quote=True)}'>{esc(t)}</a></li>" for t, u in steps)
    back_t, back_u = steps[-2] if len(steps) > 1 else steps[-1]
    return (f"<nav class='ws-trail' data-ws-trail aria-label='Breadcrumb'>"
            f"<a class='ws-trail-back' href='{esc(kept(back_u), quote=True)}' data-ws-back>"
            f"<span aria-hidden='true'>&larr;</span> Back to {esc(back_t)}</a>"
            f"<ol>{links}<li><span aria-current='page'>{esc(last)}</span></li></ol></nav>")


TRAIL_CSS = (".ws-trail{display:flex;flex-wrap:wrap;align-items:center;gap:6px 14px;margin:0 0 14px;font-size:.85rem}"
             ".ws-trail ol{display:flex;flex-wrap:wrap;gap:4px;list-style:none;margin:0;padding:0;color:var(--muted)}"
             ".ws-trail li+li::before{content:'/';margin-right:4px;color:var(--muted)}"
             ".ws-trail a{color:var(--muted);text-decoration:none}.ws-trail a:hover{text-decoration:underline}"
             # Round 905: each step is a 24 px tap target. Inline padding grows only what a tap hits; the
             # list item's 8 px margins hold it, so no line and no wrapped row moves.
             ".ws-trail ol a{padding:4px 0}"
             ".ws-trail [aria-current]{color:var(--text);font-weight:600}"
             ".ws-trail-back{display:inline-flex;gap:6px;align-items:center;min-height:32px;padding:4px 10px;"
             "border:1px solid var(--border,#ddd);border-radius:999px;color:var(--text)!important}")


def admin_navigation(path, groups, *, context="", back=None, chrome=None, fold=None, fold_url="", foot=()):
    """The admin sidebar: the gear, Admin and whose admin it is, a way out
    when there is one (`back`: (label, url), "All agencies" for staff inside
    an agency), the groups, and the foot links (`foot`: [(label, url)]). The
    same shell as the client rail (folding, the phone menu, the white label
    chrome), never the client rail's items."""
    esc = html.escape
    current = admin_current(groups, path)

    def item(key, text, url, paths):
        here = " aria-current='page'" if key == current else ""
        return (f"<a href='{esc(url, quote=True)}' data-ws-admin='{esc(key, quote=True)}' "
                f"data-ws-paths='{esc(' '.join(paths), quote=True)}'{here}>"
                f"<span class='ws-nav-dot' aria-hidden='true'></span>{esc(text)}</a>")
    body = "".join(
        f"<div class='ws-agroup' role='group' aria-label='{esc(label, quote=True)}'>"
        f"<p class='ws-agroup-label' aria-hidden='true'>{esc(label)}</p>"
        + "".join(item(*it) for it in items) + "</div>"
        for label, items in groups)
    head = (f"<div class='ws-admin-head'><span class='ws-admin-gear' aria-hidden='true'>{ADMIN_GEAR}</span>"
            f"<div><b>Admin</b>" + (f"<span>{esc(context)}</span>" if context else "") + "</div></div>")
    out = (f"<a class='ws-admin-back' href='{esc(back[1], quote=True)}'>&larr; {esc(back[0])}</a>" if back else "")
    tail = ("<div class='ws-admin-foot'>" + "".join(
        f"<a class='ws-more' href='{esc(u, quote=True)}'>{esc(t)}</a>" for t, u in foot) + "</div>") if foot else ""
    scope = "admin-" + hashlib.sha256(repr((groups, context, back, foot)).encode()).hexdigest()[:8]
    chrome = chrome or DEFAULT_CHROME
    if chrome.get("wordmark", "").find("bw-wordmark") >= 0:
        scope += "-w" + hashlib.sha256(chrome["wordmark"].encode()).hexdigest()[:6]
    f_attrs, f_cls, f_button, f_edge = fold_controls(f"ws-nav-{scope}", fold, fold_url)
    return (f"<aside class='ws-rail ws-admin{f_cls}' id='ws-rail-{esc(scope)}' data-turbo-permanent data-ws-admin-rail{f_attrs}>"
            f"{f_edge}{f_button}"
            f"<div class='ws-mobile-head'>{chrome.get('mobile', '')}"
            f"{_phone_menu(scope, 'Admin')}</div>"
            f"{chrome.get('wordmark', '')}"
            f"<nav id='ws-nav-{esc(scope)}' aria-label='Admin' data-panel>{MENU_CLOSE}{head}{out}{body}{tail}</nav>"
            f"{chrome.get('foot', '')}</aside>")


def chart_hover(points, *, top: float, bottom: float, color: str = "", label: str = "",
                prior_label: str = "Prior window") -> str:
    """Round 130 (Jefe: "when i hover over these charts nothing appears").
    The data a chart's hover layer (workspace.js) reads, as one attribute on
    its svg: each day's position in the chart's own coordinates and the words
    to show for it, already formatted the way the chart formats them. The
    tooltips the charts carried were a 3px dot's native title, reachable only
    by landing on the dot and waiting. Every point is a day the chart drew;
    a day that was not recorded says so and is never shown as zero.

    points: dicts with x, y (None when the day was not recorded), day (the
    label), value (text), and optionally py and prior (the prior window's
    y and text), prior_day, notes (change log titles for that day), none
    (round 130 Dashboards: why a recorded day has no value, such as a CTR
    on a day with no impressions; "Not recorded" when absent)."""
    out = []
    plain = lambda v: html.unescape(str(v or ""))  # noqa: E731 - shown as text, never markup
    for p in points:
        row = {"x": round(float(p["x"]), 1), "d": plain(p.get("day")),
               "v": plain(p.get("value")) if p.get("y") is not None else (plain(p.get("none")) or "Not recorded")}
        if p.get("y") is not None:
            row["y"] = round(float(p["y"]), 1)
        if p.get("py") is not None and p.get("prior"):
            row["py"] = round(float(p["py"]), 1)
            row["pv"] = plain(p["prior"])
            if p.get("prior_day"):
                row["pd"] = plain(p["prior_day"])
        notes = [plain(n) for n in (p.get("notes") or []) if str(n).strip()]
        if notes:
            row["n"] = notes[:4]
        out.append(row)
    body = {"t": round(float(top), 1), "b": round(float(bottom), 1), "c": color, "l": plain(label),
            "pl": plain(prior_label), "p": out}
    return f" data-hover='{html.escape(json.dumps(body, separators=(',', ':')), quote=True)}'"


def day_label(value) -> str:
    """'Sat, Aug 29' for a date, a datetime or an ISO date string; the text
    as it came when it is not a date."""
    import datetime as _d
    try:
        d = value if isinstance(value, _d.date) else _d.date.fromisoformat(str(value)[:10])
        return f"{d:%a}, {d:%b} {d.day}"
    except (TypeError, ValueError):
        return str(value)
