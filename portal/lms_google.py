"""Rounds 608 and 609 (decisions Oct 28 2026, items 7a and 7b): the search
estimate's Google Ads reads, kept apart from the screen (lms_host.py) so the
screen's own source never names Google Ads and nothing in it can send
(tests/test_round329.py).

Read only, through the portal's own Google Ads connection, the same agency sign
in, developer token and manager account as the Google Ads accounts page:
* Keyword Planner historical metrics (generateKeywordHistoricalMetrics), the
  keyword volumes (round 608);
* Keyword Planner forecast metrics (generateKeywordForecastMetrics), one
  budget per request (round 609);
* the account reads right before a send, Google Ads Query Language searches
  (googleAds:search) only (round 612);
* a sent campaign's daily clicks, cost and impressions for the forecast
  against real results, one googleAds:search (round 618).
None of them creates, changes or sends anything to an account, and none returns
or logs a credential. When the Entravision tool leaves, this file leaves with
it; an Entravision host plugs its own fetches into lms_host.VOLUME_FETCH,
lms_host.FORECAST_FETCH, lms_host.SEND_READS, lms_host.RESULTS_READ and
lms_host.TIME_ZONE_READ.
"""
import re
import threading
import time

BASE = "https://googleads.googleapis.com/v25/customers/"


AUTH_TTL = 600        # seconds one sign in is reused (Google's access tokens last an hour)
RETRY_429_WAIT = 1.0  # the first retry's wait in seconds when Google says too many requests
# Round 855 (live test Nov 18: the 20 mile volumes read, 14 location groups, answered 429
# RESOURCE_EXHAUSTED): Keyword Planner requests are paced, KP_GAP seconds apart across every
# request in this process, and a 429 is tried again up to RETRY_429_TRIES times in all, waiting
# RETRY_429_WAIT then twice that (or the retryDelay Google names). When Google names a wait
# longer than RETRY_429_MAX_WAIT, the read fails at once instead (the quota will not come back
# inside the read's deadline, and more tries would only use it up).
KP_GAP = 0.35
RETRY_429_TRIES = 3
RETRY_429_MAX_WAIT = 4.0
_KP_LOCK = threading.Lock()
_KP_NEXT = [0.0]
_KP_LAST = [float("-inf")]   # round 865 (Codex C855-1): when the last Keyword Planner request really started
KP_RECHECKS = 50             # round 865: a bound, so a clock that never moves can never hold a read forever
_AUTH_LOCK = threading.Lock()
_AUTH = {"host": None, "at": 0.0, "val": None}


def _auth(host):
    """(manager id, access token, developer token), signed in once for
    AUTH_TTL seconds so a forecast's many reads cost one sign in (review
    R609-2). Kept in memory only; never returned to a caller outside this file."""
    now = time.monotonic()
    with _AUTH_LOCK:
        if _AUTH["host"] is host and _AUTH["val"] and now - _AUTH["at"] < AUTH_TTL:
            return _AUTH["val"]
        doc = host._agency_gads_doc() or {}  # noqa: SLF001
        mcc = re.sub(r"\D", "", str(doc.get("mcc_id") or ""))
        if not re.fullmatch(r"\d{10}", mcc):
            raise RuntimeError("no manager account")
        access = host._google_access(host._get_secret("gads-agency-refresh-token"))  # noqa: SLF001
        if not access:
            raise RuntimeError("no access token")
        val = (mcc, access, host._get_secret("gads-developer-token"))  # noqa: SLF001
        _AUTH.update(host=host, at=now, val=val)
        return val


def forget_auth():
    with _AUTH_LOCK:
        _AUTH.update(host=None, at=0.0, val=None)


def _read(host, method, body, timeout, customer=None, stop=None, stop_at=None):
    """One read only POST as the agency's Google sign in. Returns the JSON.
    A 401 forgets the sign in; a 429 is tried once more after a second.
    `customer` is the account to read (10 digits), else the manager account;
    the manager account is always the login customer.
    Round 855: `stop` (a threading.Event) set while this read waits its turn or its retry
    raises TimeoutError before the request goes out, so a read that has already failed or run
    late never sends a request afterwards; `stop_at` (a time.monotonic() value) does the same
    once that time has passed."""
    import requests
    mcc, access, dev = _auth(host)
    cid = mcc if customer is None else str(customer)
    if not re.fullmatch(r"\d{10}", cid):
        raise RuntimeError("bad account id")
    url = f"{BASE}{cid}/{method}" if ":" in method else f"{BASE}{cid}:{method}"
    for attempt in range(1, max(1, RETRY_429_TRIES) + 1):
        _pace(method)
        if (stop is not None and stop.is_set()) or (stop_at is not None and time.monotonic() >= stop_at):
            raise TimeoutError()
        r = requests.post(
            url,
            headers={"Authorization": f"Bearer {access}", "developer-token": dev,
                     "login-customer-id": mcc, "Content-Type": "application/json"},
            json=body, timeout=timeout, allow_redirects=False)
        if r.status_code != 429 or attempt >= RETRY_429_TRIES:
            break
        wait = retry_wait(r, attempt)
        if wait is None:
            break   # round 855: Google asked for longer than a read can wait
        time.sleep(wait)
    if r.status_code == 401:
        forget_auth()
    if r.status_code != 200:
        raise RuntimeError(f"status {r.status_code} {google_error_code(r)}".strip())
    return r.json() or {}


def _pace(method) -> None:
    """Round 855: Keyword Planner requests (generateKeyword...) start at least KP_GAP seconds
    apart across every thread. Each caller reserves the next start under the lock and sleeps
    outside it, so a waiting read never holds the lock."""
    if not str(method).startswith("generateKeyword") or KP_GAP <= 0:
        return
    with _KP_LOCK:
        now = time.monotonic()
        start = max(now, _KP_NEXT[0])
        _KP_NEXT[0] = start + KP_GAP
    if start > now:
        time.sleep(start - now)
    # Round 865 (Codex C855-1): a thread can wake later than its turn and run into the next
    # one. So the start is checked again under the lock against the request that really went
    # last, and the thread keeps sleeping outside the lock until it is KP_GAP after that one.
    # Turns not yet taken move back with it, so nothing reserved earlier can start together.
    for _ in range(KP_RECHECKS):
        with _KP_LOCK:
            now = time.monotonic()
            ready = _KP_LAST[0] + KP_GAP
            if now >= ready:
                _KP_LAST[0] = now
                _KP_NEXT[0] = max(_KP_NEXT[0], now + KP_GAP)
                return
        time.sleep(ready - now)
    with _KP_LOCK:   # the bound was reached (a clock that does not move, or a thread that lost 50 rechecks
        # in a row, many seconds late, when the read's own deadline has most likely passed): go, and record it
        _KP_LAST[0] = time.monotonic()


_DELAY = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,9})?s")


def retry_wait(r, attempt):
    """Round 855: seconds to wait before trying a 429 again: the retryDelay in Google's
    quotaErrorDetails when it names one (never less than RETRY_429_WAIT), else RETRY_429_WAIT
    doubled per attempt. None (do not try again) when the wait Google names is longer than
    RETRY_429_MAX_WAIT, or is there but cannot be read (review R855-1: a daily quota names
    hours, and more tries would only use it up)."""
    named = None
    try:
        err = (r.json() or {}).get("error") or {}
    except Exception:  # noqa: BLE001 - an unreadable body names no wait
        err = {}
    for d in (err.get("details") or []) if isinstance(err, dict) else []:
        for e in (d.get("errors") or []) if isinstance(d, dict) else []:
            det = e.get("details") if isinstance(e, dict) and isinstance(e.get("details"), dict) else {}
            q = det.get("quotaErrorDetails") if isinstance(det.get("quotaErrorDetails"), dict) else {}
            if "retryDelay" in q and named is None:
                d = q.get("retryDelay")
                named = float(d[:-1]) if isinstance(d, str) and _DELAY.fullmatch(d) else float("inf")
    if named is not None:
        return max(named, RETRY_429_WAIT) if named <= RETRY_429_MAX_WAIT else None
    return min(RETRY_429_MAX_WAIT, RETRY_429_WAIT * (2 ** (attempt - 1)))


_CODE = re.compile(r"[A-Z][A-Z_]{2,59}")
# Round 818 (decisions Nov 15, Keyword Planner on live): a bare INVALID_ARGUMENT names no
# Google Ads error code, which is what Google's front door answers when the request body
# itself is wrong (a field it does not know, a value of the wrong shape). Its BadRequest
# detail names the field. Only a field path of schema words is kept: letters and
# underscores, dots between parts, [n] indexes. No digit outside an index, so a token,
# an id or any typed value can never pass.
_FIELD = re.compile(r"[a-z][A-Za-z_]{0,40}(?:\[[0-9]{1,4}\])?(?:\.[a-z][A-Za-z_]{0,40}(?:\[[0-9]{1,4}\])?){0,7}", re.ASCII)
FIELD_MAX = 120


def google_error_code(r) -> str:
    """Round 718 (decisions Nov 8 item 2: find out why the reads failed on live): the
    first error code in Google's refusal (an enum name like DEVELOPER_TOKEN_NOT_APPROVED
    or USER_PERMISSION_DENIED), else its status word, else "". Only a bare enum name is
    ever returned, so no message text, id or token reaches a log."""
    try:
        err = (r.json() or {}).get("error") or {}
    except Exception:  # noqa: BLE001 - an unreadable body is no code
        return ""
    if not isinstance(err, dict):
        return ""
    first, places = None, []
    for d in err.get("details") or []:
        for e in (d.get("errors") or []) if isinstance(d, dict) else []:
            code = e.get("errorCode") if isinstance(e, dict) else None
            for v in (code.values() if isinstance(code, dict) else []):
                if isinstance(v, str) and _CODE.fullmatch(v):
                    if first is None:
                        first = v
                    if v == first and len(places) < FIELDS_MAX:   # round 854: every violation of that code
                        place = error_place(e)
                        if place and place not in places:
                            places.append(place)
                    break
    if first is not None:
        return f"{first} field {', '.join(places)}" if places else first
    st = err.get("status")
    if not (isinstance(st, str) and _CODE.fullmatch(st)):
        return ""
    field = bad_request_field(err)
    return f"{st} field {field}" if field else st


FIELDS_MAX = 3
# Round 854 (live test Nov 18: the forecast answered 400 TOO_MANY with no hint of which list):
# a Google Ads error names the request field it is about in location.fieldPathElements
# (fieldName, and index for a list item), and a size error may give its limit, either in
# details.resourceCountDetails.limit or as a number in its message ("maximum is 10"). Only the
# schema path (the same _FIELD shape as round 818) and that one number are kept: never the
# message's words, so a token, an id or a typed value never reaches a log or the page.
LIMIT_MAX = 99999
_LIMIT_IN_MESSAGE = re.compile(r"(?:maximum(?: allowed| number)?(?: of [a-z ]{1,30})?(?: is| of|:)?|max(?: is|:)?"
                               r"|at most|limit(?: is| of|:)?|up to|no more than)\s*([0-9]{1,5})\b", re.I | re.ASCII)


def error_limit(e):
    """Round 854: a Google Ads error's size limit as an int, or None. resourceCountDetails.limit
    first, else the first number after a limit word in the message; only 1 to LIMIT_MAX passes."""
    det = e.get("details") if isinstance(e.get("details"), dict) else {}
    rc = det.get("resourceCountDetails") if isinstance(det.get("resourceCountDetails"), dict) else {}
    val = rc.get("limit")
    if isinstance(val, bool):
        val = None
    if isinstance(val, str) and re.fullmatch(r"[0-9]{1,5}", val):
        val = int(val)
    if not isinstance(val, int):
        msg = e.get("message")
        m = _LIMIT_IN_MESSAGE.search(msg[:500]) if isinstance(msg, str) else None
        val = int(m.group(1)) if m else None
    return val if isinstance(val, int) and 0 < val <= LIMIT_MAX else None


def error_place(e) -> str:
    """Round 854: "<field path>" or "<field path> limit <n>" for one Google Ads error, or ""
    when its location is missing or is not a plain schema path."""
    loc = e.get("location") if isinstance(e.get("location"), dict) else {}
    elements = loc.get("fieldPathElements")
    if not isinstance(elements, list):
        return ""
    parts = []
    for el in elements[:8]:
        name = el.get("fieldName") if isinstance(el, dict) else None
        if not isinstance(name, str):
            return ""
        idx = el.get("index")
        if idx is not None:
            if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx <= 9999:
                return ""
            name = f"{name}[{idx}]"
        parts.append(name)
    path = ".".join(parts)
    if not path or len(path) > FIELD_MAX or not _FIELD.fullmatch(path):
        return ""
    limit = error_limit(e)
    return f"{path} limit {limit}" if limit else path


def bad_request_field(err) -> str:
    """Round 818: the field a google.rpc.BadRequest detail names, when it is a plain
    schema path (`_FIELD`, at most FIELD_MAX characters), else "". Never its description.
    Round 844 (live test Nov 17: "campaign" alone did not name the cause): every violation
    is read, and up to FIELDS_MAX different paths are kept, joined by ", "."""
    out = []
    for d in err.get("details") or []:
        if not isinstance(d, dict) or not str(d.get("@type") or "").endswith("google.rpc.BadRequest"):
            continue
        for v in d.get("fieldViolations") or []:
            f = v.get("field") if isinstance(v, dict) else None
            if isinstance(f, str) and len(f) <= FIELD_MAX and _FIELD.fullmatch(f) and f not in out:
                out.append(f)
                if len(out) >= FIELDS_MAX:
                    return ", ".join(out)
    return ", ".join(out)


# Round 844 (live test Nov 17: the volumes read answered 400 INVALID_VALUE on every area): Google
# takes at most 10 locations in one historical metrics request (GenerateKeywordHistoricalMetrics
# Request.geo_target_constants, "Maximum is 10", v23 to v26). A ZIP area has 100 or more, so the
# read is split into groups of 10 locations, asked at most VOLUME_WORKERS at a time inside one
# VOLUME_DEADLINE, and the groups' monthly searches are added per keyword (the groups never share
# a location, so their searches do not overlap). Competition and the top of page bids come from
# the group where the keyword is searched most. Any group failing fails the whole read, so a
# partial sum is never shown as the area's volume.
VOLUME_GEO_MAX = 10
VOLUME_WORKERS = 4
VOLUME_DEADLINE = 30.0   # seconds for every group together
_VOL_SEM = threading.BoundedSemaphore(VOLUME_WORKERS)   # review R844-S1: shared by every request
# Round 1045 (live test Dec 8 2026: the 20 mile area, 134 ZIP codes, answered 429 RESOURCE_EXHAUSTED on its
# volumes again): Get estimate asks the same locations twice. The forecast split (lms_host.forecast_groups_even)
# reads each 20 location group's volumes first, 14 requests of 10 locations, and then the area's own volumes read
# (lms_host.fill_area_volumes) asked the same 134 locations again in the same 14 groups of 10, after the forecast
# runs had used the quota. Each group of 10 that Google answered is now held for VOLUME_CHUNK_TTL seconds (per
# host connection, in this process) by its keywords, locations and language, and a later read reuses it: the
# groups line up because 20 is a multiple of 10, so the area read sends no new request. A failed group is never
# held, so a retry asks only the groups that did not answer. Held rows are copies, never shared.
VOLUME_CHUNK_TTL = 600.0   # seconds: one Get estimate, its retry and its print; the host keeps whole answers for the day
VOLUME_CHUNK_MAX = 256     # groups held at most; the oldest goes first
_SEARCHES = re.compile(r"[0-9]{1,13}")


def _searches(row):
    """A row's avgMonthlySearches as an int, 0 when Google leaves it out, None when unreadable."""
    m = row.get("keywordMetrics") if isinstance(row.get("keywordMetrics"), dict) else {}
    v = m.get("avgMonthlySearches", 0)
    if v is None:
        return 0
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if v >= 0 else None
    return int(v) if isinstance(v, str) and _SEARCHES.fullmatch(v) else None


CLOSE_VARIANTS_MAX = 50   # round 848: close variants read per row (Google lists a handful)


def _norm(text):
    return " ".join(text.split()).lower() if isinstance(text, str) else ""


def merge_volume_rows(groups) -> list:
    """Round 844: one row per keyword from the answers of several location groups, in
    Google's own row shape (text, keywordMetrics), so lms_host.parse_volumes reads it as
    before. Searches are added; competition and bids come from the group with the most
    searches (the first such group on a tie). A keyword with an unreadable count in any
    group is left out, never guessed.

    Round 848 (Codex C844-1): Google answers close variants as one row, named by one of
    them, with the others in `closeVariants`, and two location groups can name the same
    keyword group differently (`car` with variant `cars` in one, `cars` with variant
    `car` in another). Rows are now joined when their text or close variants share a
    spelling (case and spaces folded), across every group: each row's searches count
    once, the busiest row gives competition, bids and the name (as before), with the
    other spellings in `closeVariants`. A joined group is placed where its first row was. Before, the two rows
    stayed apart and the market rate mixed the quiet group's bid back in."""
    parent = {}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    seen = []   # (names, searches or None, row), in arrival order
    for rows in groups:
        if not isinstance(rows, list):
            raise RuntimeError("odd answer")
        for r in rows:
            if not isinstance(r, dict) or not isinstance(r.get("text"), str):
                continue
            k = _norm(r["text"])
            if not k:
                continue
            names = [k]
            cv = r.get("closeVariants")
            for v in (cv if isinstance(cv, list) else [])[:CLOSE_VARIANTS_MAX]:
                nv = _norm(v)
                if nv and nv not in names:
                    names.append(nv)
            for nm in names:
                parent.setdefault(nm, nm)
                union(k, nm)
            seen.append((names, _searches(r), r))
    order, total, best, bad, spell = [], {}, {}, set(), {}
    for names, n, r in seen:
        g = find(names[0])
        if g not in total:
            order.append(g)
            total[g] = 0
            spell[g] = {}   # review R848-1: an ordered set, so a large joined group stays linear
        for nm in names:
            spell[g].setdefault(nm, None)
        if n is None:
            bad.add(g)
            continue
        total[g] += n
        if g not in best or n > best[g][0]:
            best[g] = (n, r)
    out = []
    for g in order:
        if g in bad or g not in best:
            continue
        row = best[g][1]
        name = row["text"]
        metrics = dict(row.get("keywordMetrics") if isinstance(row.get("keywordMetrics"), dict) else {})
        metrics["avgMonthlySearches"] = str(total[g])
        item = {"text": name, "keywordMetrics": metrics}
        key = _norm(name)
        others = []
        for nm in spell[g]:
            if nm != key:
                others.append(nm)
                if len(others) >= CLOSE_VARIANTS_MAX:
                    break
        if others:
            item["closeVariants"] = others
        out.append(item)
    return out


def volume_fetch(host, timeout=(5, 15)):
    """Keyword volumes: generateKeywordHistoricalMetrics never changes an account.
    Round 844: at most VOLUME_GEO_MAX locations per request; more are asked in groups.
    Round 1045: each group Google answered is held VOLUME_CHUNK_TTL seconds and reused."""
    import copy
    held, held_lock = {}, threading.Lock()   # round 1045: (texts, ids, language) -> (monotonic time, rows)

    def _key(texts, ids, language_id):
        return (tuple(texts), tuple(ids), int(language_id))

    def _held(key):
        with held_lock:
            got = held.get(key)
            if got is None:
                return None
            if time.monotonic() - got[0] >= VOLUME_CHUNK_TTL:
                held.pop(key, None)
                return None
            return copy.deepcopy(got[1])

    def _slim(rows):
        # Review R1045-1: only what merge_volume_rows and lms_host.parse_volumes read (the text, the
        # close variants, the metrics without the month by month list), so a held group stays small.
        out = []
        for r in rows:
            if not isinstance(r, dict):
                out.append(copy.deepcopy(r))
                continue
            item = {k: copy.deepcopy(r[k]) for k in ("text", "closeVariants") if k in r}
            m = r.get("keywordMetrics")
            if isinstance(m, dict):
                item["keywordMetrics"] = {k: copy.deepcopy(v) for k, v in m.items() if k != "monthlySearchVolumes"}
            elif "keywordMetrics" in r:
                item["keywordMetrics"] = copy.deepcopy(m)
            out.append(item)
        return out

    def _hold(key, rows):
        slim = _slim(rows)
        with held_lock:
            now = time.monotonic()
            held.pop(key, None)
            for k in [k for k, (at, _r) in held.items() if now - at >= VOLUME_CHUNK_TTL]:
                held.pop(k, None)   # review R1045-1: expired groups go first
            while len(held) >= max(1, VOLUME_CHUNK_MAX):
                held.pop(next(iter(held)))
            held[key] = (now, slim)

    def one(texts, ids, language_id, stop=None):
        key = _key(texts, ids, language_id)
        got = _held(key)
        if got is not None:
            return got   # round 1045: Google answered these locations a moment ago
        body = {"keywords": list(texts), "geoTargetConstants": [f"geoTargetConstants/{i}" for i in ids],
                "language": f"languageConstants/{int(language_id)}", "keywordPlanNetwork": "GOOGLE_SEARCH"}
        rows = _read(host, "generateKeywordHistoricalMetrics", body, timeout, stop=stop).get("results") or []
        if isinstance(rows, list) and rows:
            # Only an answer with rows: a failure raised above, and an answer with no rows is asked again
            # on a retry, as before (review R1045-2).
            _hold(key, rows)
        return rows

    def fetch(texts, geo_ids, language_id):
        ids = list(dict.fromkeys(str(i) for i in geo_ids))
        if len(ids) <= VOLUME_GEO_MAX:
            return one(texts, ids, language_id)
        chunks = [ids[i:i + VOLUME_GEO_MAX] for i in range(0, len(ids), VOLUME_GEO_MAX)]
        ready = [_held(_key(texts, c, language_id)) for c in chunks]
        if all(r is not None for r in ready):
            return merge_volume_rows(ready)   # round 1045: every group was just answered, no request and no sign in
        # Review R844-S1: one sign in on this thread first, so a failed sign in raises once,
        # before any group; every group then reuses it.
        _auth(host)
        deadline = time.monotonic() + VOLUME_DEADLINE
        stop = threading.Event()   # recheck note 1: set once the read has failed or run late

        def guarded(c):
            got = _held(_key(texts, c, language_id))
            if got is not None:
                return got   # round 1045: answered a moment ago (a retry asks only the groups that failed)
            # R844-S1: one cap across every request (_VOL_SEM), never more groups at once.
            if not _VOL_SEM.acquire(timeout=max(0.0, deadline - time.monotonic())):
                raise TimeoutError()
            try:
                if stop.is_set() or time.monotonic() >= deadline:
                    raise TimeoutError()
                return one(texts, c, language_id, stop=stop)   # round 855: no request once stopped
            finally:
                _VOL_SEM.release()

        from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
        pool, futs = ThreadPoolExecutor(max_workers=VOLUME_WORKERS), []
        try:
            futs = [pool.submit(guarded, c) for c in chunks]
            # R844-S1: the first failed group stops the read; the groups not started are cancelled.
            done, late = wait(futs, timeout=VOLUME_DEADLINE, return_when=FIRST_EXCEPTION)
            for f in futs:
                if f in done and f.exception() is not None:
                    raise f.exception()
            if late:
                raise TimeoutError()
            return merge_volume_rows([f.result() for f in futs])
        finally:
            stop.set()
            for f in futs:
                f.cancel()
            pool.shutdown(wait=False, cancel_futures=True)

    def held_count():
        """Round 1045: how many groups are held now (a count only, for tests and the log)."""
        with held_lock:
            return len(held)
    fetch.held_count = held_count
    return fetch


def forecast_body(spec) -> dict:
    """lms_host.forecast_spec plus one daily budget, as the REST request:
    Maximize clicks at that daily budget, every location id once, the keywords
    with their match types in one ad group.

    Round 844 (live test Nov 17: the forecast answered 400 INVALID_ARGUMENT on field
    `campaign` for every category): since v24 Google's CampaignToForecast has only
    language_constants, geo_target_constants, bidding_strategy and ad_groups, and
    ForecastAdGroup only `keywords`. The v23 fields this request still sent
    (geoModifiers, keywordPlanNetwork, negativeKeywords, biddableKeywords) are unknown
    to v25, so Google refused the whole campaign. The network is Google Search by
    definition of this service now, and negatives are no longer part of a forecast
    (spec["negatives"] stays in the spec and its cache key, and the push still sends
    them). Locations must be unique, so a repeated id is sent once."""
    geo = list(dict.fromkeys(str(i) for i in spec["geo_ids"]))
    return {
        "currencyCode": "USD",
        "forecastPeriod": {"startDate": spec["start"], "endDate": spec["end"]},
        "campaign": {
            "languageConstants": [f"languageConstants/{int(spec['language_id'])}"],
            "geoTargetConstants": [f"geoTargetConstants/{i}" for i in geo],
            "biddingStrategy": {"maximizeClicksBiddingStrategy": {
                "dailyTargetSpendMicros": str(int(spec["daily_budget_micros"]))}},
            "adGroups": [{"keywords": [{"text": k["text"], "matchType": k["match_type"]}
                                       for k in spec["keywords"]]}],
        },
    }


def forecast_fetch(host, timeout=(5, 15)):
    """Forecast for one daily budget: generateKeywordForecastMetrics only
    forecasts; it never creates a plan, a campaign or anything else."""
    def fetch(spec):
        # Round 855: lms_host._run_forecast adds the set's deadline as stop_at (a time.monotonic()
        # value), so a read still waiting its turn or its retry at the deadline is never sent.
        at = spec.get("stop_at")
        at = float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else None
        m = _read(host, "generateKeywordForecastMetrics", forecast_body(spec), timeout,
                  stop_at=at).get("campaignForecastMetrics") or {}
        return {"clicks": m.get("clicks"), "cost_micros": m.get("costMicros")}
    return fetch


# ------------------------------------------------------------------ reads before a send (round 612)
# Decisions Oct 28 2026 item 7c: right before the send, the account is read
# live: the accounts under the manager (never the stored list), the account's
# campaign and budget names, and its negative keyword lists with their
# negatives. Google Ads Query Language searches only; a search reads, it can
# never change anything. Every page is read (MAX_PAGES), and a cut answer is a
# failure, never a short list, because a missing row would let a clash through.

MAX_PAGES = 50
# Review R612-2: only accounts directly under the manager (level 1), the same
# accounts the Google Ads accounts page lists; one under a sub manager is refused.
Q_ACCOUNTS = ("SELECT customer_client.id, customer_client.descriptive_name, customer_client.status, "
              "customer_client.manager FROM customer_client WHERE customer_client.level <= 1")
Q_CAMPAIGNS = "SELECT campaign.name FROM campaign WHERE campaign.status != 'REMOVED'"
Q_BUDGETS = "SELECT campaign_budget.name FROM campaign_budget WHERE campaign_budget.status != 'REMOVED'"
Q_LISTS = ("SELECT shared_set.resource_name, shared_set.name, shared_set.type, shared_set.status FROM shared_set "
           "WHERE shared_set.type = 'NEGATIVE_KEYWORDS'")
Q_LIST_NEGATIVES = ("SELECT shared_set.resource_name, shared_criterion.keyword.text, shared_criterion.keyword.match_type "
                    "FROM shared_criterion WHERE shared_set.type = 'NEGATIVE_KEYWORDS'")


def _search(host, query, timeout, customer=None):
    """Every row of one search, all pages. Raises on a cut or odd answer."""
    rows, token = [], None
    for _page in range(MAX_PAGES):
        body = {"query": query}
        if token:
            body["pageToken"] = token
        got = _read(host, "googleAds:search", body, timeout, customer=customer)
        page = got.get("results") or []
        if not isinstance(page, list):
            raise RuntimeError("odd answer")
        rows += page
        token = got.get("nextPageToken")
        if not token:
            return rows
    raise RuntimeError("too many pages")


def _digits(v):
    d = re.sub(r"[\s-]", "", str(v or ""))   # digits, dashes and spaces only
    if not re.fullmatch(r"\d{10}", d):
        raise RuntimeError("bad account id")
    return d


def account_reads(host, timeout=(5, 20)):
    """The three reads the send runs right before its one write, as plain data
    for lms_estimate.push: accounts() for push.account_findings, names(cid)
    for push.name_clash_findings and lists(cid) for push.reconcile_shared_lists.
    Each raises when the read fails; the host then passes None, which blocks."""
    def accounts():
        out = []
        for r in _search(host, Q_ACCOUNTS, timeout):
            c = r.get("customerClient") or {}
            out.append({"id": str(c.get("id") or ""), "name": str(c.get("descriptiveName") or ""),
                        "status": str(c.get("status") or ""), "manager": c.get("manager")})
        return out

    def names(cid):
        cid = _digits(cid)
        camps = [str((r.get("campaign") or {}).get("name") or "") for r in _search(host, Q_CAMPAIGNS, timeout, cid)]
        # Review R612-1: a budget made for one campaign in Google Ads can have no
        # name; it cannot clash, so it is left out (a campaign with no name still blocks).
        buds = [n for n in (str((r.get("campaignBudget") or {}).get("name") or "")
                            for r in _search(host, Q_BUDGETS, timeout, cid)) if n.strip()]
        return {"campaigns": camps, "budgets": buds}

    def lists(cid):
        cid = _digits(cid)
        sets = {}
        for r in _search(host, Q_LISTS, timeout, cid):
            ss = r.get("sharedSet") or {}
            rn = str(ss.get("resourceName") or "")
            sets[rn] = {"resource_name": rn, "name": str(ss.get("name") or ""), "type": str(ss.get("type") or ""),
                        "status": str(ss.get("status") or ""), "negatives": []}
        for r in _search(host, Q_LIST_NEGATIVES, timeout, cid):
            rn = str((r.get("sharedSet") or {}).get("resourceName") or "")
            kw = (r.get("sharedCriterion") or {}).get("keyword") or {}
            if rn in sets:
                sets[rn]["negatives"].append({"text": str(kw.get("text") or ""), "match_type": str(kw.get("matchType") or "")})
        return list(sets.values())

    return {"accounts": accounts, "names": names, "lists": lists}


RESULTS_MAX_DAYS = 400


def results_query(campaign, start, end) -> str:
    """The one read only search for a sent campaign's days. Every value is
    checked to its exact shape first, so nothing typed can reach the query."""
    import datetime
    if not isinstance(campaign, str) or not re.fullmatch(r"customers/[0-9]{10}/campaigns/[0-9]{1,19}", campaign):
        raise RuntimeError("bad campaign")
    try:
        a, b = datetime.date.fromisoformat(str(start)), datetime.date.fromisoformat(str(end))
    except ValueError:
        raise RuntimeError("bad dates") from None
    if not (re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", str(start)) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", str(end))):
        raise RuntimeError("bad dates")
    if b < a or (b - a).days >= RESULTS_MAX_DAYS:
        raise RuntimeError("bad dates")
    return ("SELECT segments.date, metrics.clicks, metrics.cost_micros, metrics.impressions FROM campaign "
            f"WHERE campaign.resource_name = '{campaign}' AND segments.date BETWEEN '{a.isoformat()}' AND '{b.isoformat()}'")


def results_read(host, timeout=(5, 20)):
    """Round 618: read(customer_id, campaign, start, end) -> [{date, clicks,
    cost, impressions}] for lms_estimate.actuals, cost in dollars. Read only;
    raises when the read fails or the answer is odd."""
    def read(customer_id, campaign, start, end):
        cid = _digits(customer_id)
        if not str(campaign).startswith(f"customers/{cid}/"):
            raise RuntimeError("campaign in another account")
        out = []
        for r in _search(host, results_query(campaign, start, end), timeout, cid):
            seg, met = r.get("segments") or {}, r.get("metrics") or {}
            micros = met.get("costMicros", 0)
            if isinstance(micros, str) and re.fullmatch(r"[0-9]{1,18}", micros):
                micros = int(micros)
            if isinstance(micros, bool) or not isinstance(micros, int) or micros < 0:
                raise RuntimeError("odd answer")
            out.append({"date": str(seg.get("date") or ""), "clicks": met.get("clicks", 0),
                        "cost": micros / 1_000_000, "impressions": met.get("impressions", 0)})
        return out

    return read


Q_TIME_ZONE = "SELECT customer.time_zone FROM customer"
TIME_ZONE_SHAPE = re.compile(r"[A-Za-z]{1,32}(?:/[A-Za-z0-9_+-]{1,32}){0,2}")


def time_zone_read(host, timeout=(5, 20)):
    """Round 619: read(customer_id) -> the account's own time zone (an IANA
    name such as America/New_York), the zone Google Ads reports its days in.
    Read only; raises when the read fails, the answer is not exactly one row,
    or the name is not a zone this machine knows."""
    def read(customer_id):
        cid = _digits(customer_id)
        rows = _search(host, Q_TIME_ZONE, timeout, cid)
        if len(rows) != 1 or not isinstance(rows[0], dict):
            raise RuntimeError("odd answer")
        tz = (rows[0].get("customer") or {}).get("timeZone")
        if not isinstance(tz, str) or not TIME_ZONE_SHAPE.fullmatch(tz):
            raise RuntimeError("odd answer")
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(tz)
        except Exception:  # noqa: BLE001 - unknown zone or no tz database
            raise RuntimeError("unknown time zone") from None
        return tz

    return read
