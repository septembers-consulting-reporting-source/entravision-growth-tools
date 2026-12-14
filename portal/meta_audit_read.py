"""Meta 4d, round 357: the Meta audit's warehouse reader and the document
the audit keeps.

Dormant until the Meta audit page is wired (the next Meta 4d round). Reads
only the warehouse, never Meta, and never on a page load: one run builds the
snapshot meta_audit.evaluate_pixels judges, from the SQL rounds 349 to 355
already wrote:

  pixels              dashboard._PIXEL_SQL (the Pixel and events page's read)
  custom_conversions  meta_custom_conversions, the latest pull only
  adset_config        meta_adset_config (a snapshot replaced whole each pull),
                      read as JSON rows so a table that has not yet gained
                      round 355's two columns still answers
  adset_spend         {adset_id: spend} from meta_adsets over the window
  ads_7d              loop_creative.fatigue_sql (the freshest 7 day row per ad)
  ad_rankings         meta_audit.RANKINGS_SQL over the window
  slices              meta_audit.SLICES_SQL over the window
  pixels_in_use       meta_audit.pixels_in_use(adset_config), None when the
                      settings read did not answer
  goal_action         the client's Meta result action (meta_primary_action)

Every read is its own: one that fails is named in snapshot["errors"] (the
exception's type only, never its text, which can carry the query) and its
key is None, so each rule that needs it says the data was not read while the
rest still judge. When a core read (the pixels or the ad set settings)
does not answer and a good audit is kept, that audit stays and last_attempt
says which read failed (review R357-2). The reads run side by side (speed
first), each in a copy of the caller's context (review R357-6).

The window is the last WINDOW_DAYS complete days before today: start is
today minus WINDOW_DAYS, end is yesterday. Spend, rankings and slices use
it; the pixel counts and the 7 day frequency keep their pages' own spans
(the last seven stored days, and Meta's freshest 7 day row), so the audit
and those pages never disagree.
"""
from __future__ import annotations

import datetime as dt
import contextvars
import json
from concurrent.futures import ThreadPoolExecutor

try:
    import ads_audit as AA
    import meta_audit as M
except ImportError:  # repo layout
    from portal import ads_audit as AA
    from portal import meta_audit as M

VERSION = "meta-read-1"
WORKERS = 7

# Review R357-4: rule_event counts only when the strict parser wrote it
# (rule_scope event_only_v1), as business_dna reads it; read through JSON so
# a table without those columns still answers.
CUSTOM_SQL = """
SELECT custom_id, name,
  JSON_VALUE(TO_JSON_STRING(t), '$.event_type') AS event_type,
  IF(JSON_VALUE(TO_JSON_STRING(t), '$.rule_scope') = 'event_only_v1',
     JSON_VALUE(TO_JSON_STRING(t), '$.rule_event'), NULL) AS rule_event
FROM `{p}.meta_custom_conversions` t
WHERE client_slug = @slug
  AND date = (SELECT MAX(date) FROM `{p}.meta_custom_conversions` WHERE client_slug = @slug)
"""

ADSET_CONFIG_SQL = """
SELECT TO_JSON_STRING(t) AS j FROM `{p}.meta_adset_config` t WHERE client_slug = @slug
"""

ADSET_SPEND_SQL = """
SELECT adset_id, SUM(IFNULL(spend, 0)) AS spend
FROM `{p}.meta_adsets`
WHERE client_slug = @slug AND date BETWEEN @start AND @end AND adset_id IS NOT NULL AND adset_id != ''
GROUP BY adset_id
"""

READS = ("pixels", "custom_conversions", "adset_config", "adset_spend", "ads_7d", "ad_rankings", "slices")
# Review R357-2: without these two most rules cannot judge, so a run that
# loses either keeps the last good audit instead of a score from what is left.
CORE = ("pixels", "adset_config")


def window(today: dt.date) -> dict:
    """The audit's window: the last WINDOW_DAYS complete days."""
    return {"start": (today - dt.timedelta(days=M.WINDOW_DAYS)).isoformat(),
            "end": (today - dt.timedelta(days=1)).isoformat(), "days": M.WINDOW_DAYS}


def _prefix(dash) -> str:
    return f"{getattr(dash, 'GCP_PROJECT', '')}.{getattr(dash, 'BQ_DATASET', '')}"


def _param(dash, name, value, kind="STRING"):
    """Review R357-7: dashboard._p's BigQuery parameter; no stand in."""
    return dash._p(name, value, kind)  # noqa: SLF001 - the one parameter builder


def _fatigue_sql(dash) -> str:
    try:
        import loop_creative as LC
    except ImportError:  # repo layout
        from portal import loop_creative as LC
    return LC.fatigue_sql(dash)


def statements(dash, slug: str, today: dt.date) -> dict:
    """{read: (sql, params)} for every read of one run."""
    p = _prefix(dash)
    win = window(today)
    who = [_param(dash, "slug", slug)]
    span = who + [_param(dash, "start", win["start"], "DATE"), _param(dash, "end", win["end"], "DATE")]
    days = int(getattr(dash, "PIXEL_DAYS_SHOWN", M.WINDOW_DAYS)) - 1
    return {
        "pixels": (str(getattr(dash, "_PIXEL_SQL", "")).format(p=p, d=days), who),
        "custom_conversions": (CUSTOM_SQL.replace("{p}", p), who),
        "adset_config": (ADSET_CONFIG_SQL.replace("{p}", p), who),
        "adset_spend": (ADSET_SPEND_SQL.replace("{p}", p), span),
        "ads_7d": (_fatigue_sql(dash), who),
        "ad_rankings": (M.RANKINGS_SQL.replace("{p}", p), span),
        "slices": (M.SLICES_SQL.replace("{p}", p), span),
    }


def _json_rows(rows) -> list:
    """meta_adset_config's JSON rows as dicts; a row that is not JSON or not
    an object is skipped."""
    out = []
    for r in rows or []:
        try:
            v = json.loads(str((r or {}).get("j") or ""))
        except (ValueError, TypeError, AttributeError):
            continue
        if isinstance(v, dict):
            out.append(v)
    return out


def _spend(rows) -> dict:
    out = {}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        k = str(r.get("adset_id") or "").strip()
        if not k:
            continue
        try:
            v = float(r.get("spend") or 0)
        except (TypeError, ValueError):
            continue
        if v == v and v not in (float("inf"), float("-inf")):
            out[k] = out.get(k, 0.0) + v
    return out


def read(rows, dash, slug: str, today: dt.date, *, goal_action: str = "") -> dict:
    """The snapshot for one run. rows(sql, params) is the one warehouse
    reader (dashboard._rows with the service token bound)."""
    stm = statements(dash, slug, today)
    errors, got = {}, {}

    def one(name):
        sql, params = stm[name]
        return name, rows(sql, params)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {name: pool.submit(contextvars.copy_context().run, one, name) for name in READS}
        for name, fut in futures.items():
            try:
                got[name] = list(fut.result()[1] or [])
            except Exception as exc:  # noqa: BLE001 - one read failing is its own, and named
                errors[name] = type(exc).__name__
                got[name] = None
    adset_config = _json_rows(got["adset_config"]) if got["adset_config"] is not None else None
    return {
        "pixels": got["pixels"],
        "custom_conversions": got["custom_conversions"],
        "adset_config": adset_config,
        "pixels_in_use": M.pixels_in_use(adset_config) if adset_config is not None else None,
        "adset_spend": _spend(got["adset_spend"]) if got["adset_spend"] is not None else None,
        "ads_7d": got["ads_7d"],
        "ad_rankings": got["ad_rankings"],
        "slices": got["slices"],
        "goal_action": str(goal_action or "").strip(),
        "window": window(today),
        "errors": errors,
    }


def _spend_total(snapshot) -> float:
    return round(sum((snapshot.get("adset_spend") or {}).values()), 2)


def build(snapshot: dict, *, now: dt.datetime, actor: str = "system", settings: dict | None = None,
          previous: dict | None = None, currency: str = "", settings_read: bool = True) -> dict:
    """The kept document for one run, in the shape the audit page reads:
    results, counts, scores (the check score only: Meta's rules carry no
    dollar exposure yet, so money and measurement are None and the page
    shows no money score), window, errors, changes since the run before,
    and a short history. now is aware or naive UTC."""
    when = now if now.tzinfo else now.replace(tzinfo=dt.timezone.utc)
    results = M.evaluate_pixels(snapshot, now=when.astimezone(dt.timezone.utc).replace(tzinfo=None),
                                settings=settings)
    counted = [r for r in results if r["status"] in ("pass", "alert") and not r.get("muted")]
    passed = sum(1 for r in counted if r["status"] == "pass")
    at = when.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
    cnt = AA.counts(results)
    # Review R357-1: no money or measurement key at all (the page reads
    # them with .get(key, {})); Meta's rules carry no dollar exposure yet.
    doc = {"platform": "meta", "checked_at": at, "by": actor, "version": M.VERSION, "reader": VERSION,
           "state": "partial" if snapshot.get("errors") else "ok", "window": snapshot.get("window"),
           "results": results, "counts": cnt,
           "scores": {"check": {"passed": passed, "run": len(counted),
                                "pct": round(100 * passed / len(counted)) if counted else None}},
           "spend": _spend_total(snapshot), "currency": str(currency or ""),
           "errors": dict(snapshot.get("errors") or {}), "capped": [], "settings_read": bool(settings_read),
           "goal_action": snapshot.get("goal_action") or "", "last_attempt": None}
    doc["changes"] = AA.changes(previous, doc)
    try:
        import ads_store as ST
    except ImportError:  # repo layout
        from portal import ads_store as ST
    # Review R357-9: the same history line and length as Google and Microsoft.
    doc["history"] = (list((previous or {}).get("history") or []) + [ST._summary(doc)])[-ST.HISTORY_KEPT:]  # noqa: SLF001
    return doc


def all_failed(snapshot: dict) -> bool:
    """True when no read answered."""
    return all(name in (snapshot.get("errors") or {}) for name in READS)


def core_failed(snapshot: dict) -> list:
    """The core reads (CORE) that did not answer, in order."""
    return [name for name in CORE if name in (snapshot.get("errors") or {})]


def run(db, slug: str, *, rows, dash, today: dt.date, now: dt.datetime, actor: str = "system",
        goal_action: str = "", currency: str = "") -> dict:
    """Read, judge and keep one Meta audit under the account's audit lock,
    beside the Google and Microsoft ones (clients/<slug>/ads_audit/meta).
    When no read answered, the last good audit stays and last_attempt says
    why; settings that cannot be read leave the checks unmuted, and the
    kept document says so. Returns the kept document."""
    try:
        import ads_store as ST
    except ImportError:  # repo layout
        from portal import ads_store as ST
    # Review R357-3: one aware UTC time for the lock and the document.
    now = (now if now.tzinfo else now.replace(tzinfo=dt.timezone.utc)).astimezone(dt.timezone.utc)
    lock = ST._lock(db, slug, "meta", now, actor)  # noqa: SLF001 - the one audit lock
    try:
        prev = ST.load(db, slug, "meta")
        try:
            settings, settings_read = ST.load_settings(db, slug, "meta"), True
        except Exception:  # noqa: BLE001 - checks run unmuted, and the page says so
            settings, settings_read = {}, False
        snapshot = read(rows, dash, slug, today, goal_action=goal_action)
        at = now.isoformat(timespec="seconds")
        lost = core_failed(snapshot)
        if all_failed(snapshot) or (lost and prev and prev.get("results")):
            words = {"pixels": "the pixels", "adset_config": "the ad set settings"}
            attempt = {"at": at, "state": "unavailable", "by": actor,
                       "reason": "the warehouse did not answer any of the Meta reads" if all_failed(snapshot)
                       else "the warehouse did not answer the read of " + " and ".join(words[n] for n in lost),
                       "errors": dict(snapshot.get("errors") or {})}
            doc = dict(prev) if prev and prev.get("results") else {"platform": "meta", "results": [],
                                                                  "history": (prev or {}).get("history") or [],
                                                                  "state": "unavailable", "checked_at": None,
                                                                  "reason": attempt["reason"]}
            doc["last_attempt"] = attempt
            ST._col(db, slug).document("meta").set(doc)  # noqa: SLF001
            return doc
        doc = build(snapshot, now=now, actor=actor, settings=settings, previous=prev, currency=currency,
                    settings_read=settings_read)
        ST._col(db, slug).document("meta").set(doc)  # noqa: SLF001
        return doc
    finally:
        try:
            ST._release(lock)  # noqa: SLF001
        except Exception:  # noqa: BLE001 - a lock left behind expires on its own
            pass
