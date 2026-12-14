"""Safety layer for every write against a client ad account.

A bad read is a wrong number in a deck. A bad write spends the client's money
and you find out from the client. So every mutation passes through here first,
and the guards fail closed: anything unproven is refused, never allowed.

The guards, in the order they run:

  0. service switch      SEPT_WRITE_ENABLED, off by default, overrides everything
  1. write_enabled       the registry row must explicitly opt in
     1b. whole account   the client reads its one account whole (round 130)
     1c. Microsoft fence a Microsoft write goes to the test account only
                         until OPEN_TO_ALL (round 274)
  2. positive budget     a budget, when present, is a positive amount (the
                         ceiling was removed in round 47)
  3. paused only         nothing this system creates ever serves immediately
  4. shape validation    Google's character and count limits, checked locally
  5. dry run             default ON, returns the payload without sending
  6. audit               every attempt lands in BigQuery, allowed or refused

Guard 5 being default ON is deliberate. A caller must pass dry_run=False on
purpose. Forgetting a flag can never spend money.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .. import config

_TRUTHY = {"true", "yes", "y", "1"}

# Google Ads asset limits, checked locally so a bad brief fails in
# milliseconds with a clear message instead of as an opaque API error halfway
# through a multi resource mutate.
#
# 2026-09-10 (round 6): the headline maximum said 5, against Google's
# documented 3-15 for both Performance Max asset groups and responsive search
# ads. The stale number was harmless while nothing supplied a sixth headline;
# the Studio's builder does, so the cap is corrected here, in the browser
# validator and in the service validator together, never one of them alone.
# Search differs from PMax in exactly one row (descriptions cap at 4), so the
# Search table is derived from the PMax one rather than retyped.
LIMITS = {
    "HEADLINE":                {"min": 3, "max": 15, "chars": 30},
    "LONG_HEADLINE":           {"min": 1, "max": 5,  "chars": 90},
    "DESCRIPTION":             {"min": 2, "max": 5,  "chars": 90},
    "BUSINESS_NAME":           {"min": 1, "max": 1,  "chars": 25},
    "LOGO":                    {"min": 1, "max": 5,  "chars": None},
    "MARKETING_IMAGE":         {"min": 1, "max": 20, "chars": None},
    "SQUARE_MARKETING_IMAGE":  {"min": 1, "max": 20, "chars": None},
}

# Responsive search ads: headlines 3-15 and descriptions 2-4; no long
# headlines, business name or images. Only the keys a Search build supplies
# are checked, so the PMax-only rows simply never fire for it.
SEARCH_LIMITS = {
    "HEADLINE":    dict(LIMITS["HEADLINE"]),
    "DESCRIPTION": {"min": 2, "max": 4, "chars": 90},
}

# Operations whose created resource never serves an ad, so the "created
# paused" rule does not touch them. A conversion action must be ENABLED to
# record anything and spends no budget.
NON_SERVING_OPERATIONS = {"conversionActionOperation"}

# Statuses that mean "serving". This system never creates one.
SERVING = {"ENABLED", "enabled", "ACTIVE", "active"}


class WriteRefused(Exception):
    """A guard refused the write. Never retry blindly: fix the input.

    Round 772 (Jefe, Nov 13 2026: "reword the guard refusals in plain words").
    `str(exc)` stays the exact technical reason, for the logs and for every
    check that reads it. `plain`, when given, is the same refusal said for the
    person at the screen, with no internal switch, column or file name in it;
    the Campaign Studio publish answer and its claim show it.
    """

    def __init__(self, *args, plain=None):
        super().__init__(*args)
        self.plain = plain if isinstance(plain, str) and plain.strip() else None



def _target(req) -> str:
    """Round 772: where a refused change would have gone, for the plain
    sentence (PLAIN_OFF and PLAIN_CLIENT_OFF below, the same words gate() and
    the GA4 change already use)."""
    action = getattr(req, "action", "")
    if action in MSADS_ACTIONS:
        return "Microsoft Ads"
    if action in META_ACTIONS:
        return "Meta"
    if action in CHANNEL_ACTIONS:
        return "YouTube"
    return "Google Ads"


@dataclass
class WriteRequest:
    """One intended change to one account. Everything a guard needs to judge it."""
    client: dict
    action: str                       # e.g. "create_pmax"
    customer_id: str
    budget_micros: int = 0
    operations: list = field(default_factory=list)
    assets: dict = field(default_factory=dict)   # field_type -> list[str|bytes ref]
    dry_run: bool = True
    note: str = ""
    # Round 766: a Search campaign's ad copy, one entry per ad group, as
    # {"name": str, "assets": {field_type: list}}. Google's headline and
    # description limits belong to one responsive search ad, so the shape
    # guard judges each ad group on its own when this is supplied.
    asset_groups: list = field(default_factory=list)


def _truthy(v) -> bool:
    return str(v or "").strip().lower() in _TRUTHY


def assert_service_writes_enabled(req: WriteRequest) -> None:
    """Guard 0. The master switch, off by default.

    Deploying the service must not by itself grant it the ability to change
    accounts. And during an incident there has to be one lever that stops
    every write, rather than editing ten registry rows under pressure.
    """
    if not config.WRITE_ENABLED:
        raise WriteRefused(
            "Writes are disabled service wide. SEPT_WRITE_ENABLED is not set to true. "
            "This is the master switch and no registry row can override it.",
            plain=PLAIN_OFF.format(target=_target(req)),
        )


def assert_write_enabled(req: WriteRequest) -> None:
    """Guard 1. Reading a client's data never implies permission to change it.

    write_enabled is a separate registry column from gads_enabled on purpose,
    so onboarding a client for reporting cannot accidentally hand the system
    mutate rights on their account.
    """
    if req.action in MSADS_ACTIONS:
        # Round 232 (M2d): Microsoft has its own opt in. A client's Google
        # write_enabled says nothing about its Microsoft account, so it never
        # passes a Microsoft write, and msads_write_enabled never passes a
        # Google or Meta one (the branch below is unchanged for them).
        if not _truthy(req.client.get("msads_write_enabled")):
            raise WriteRefused(
                f"msads_write_enabled is not set for {req.client.get('client_slug')}. "
                "The Google write opt in does not grant Microsoft Ads writes. "
                "Flip the Microsoft registry column deliberately.",
                plain=PLAIN_CLIENT_OFF.format(target="Microsoft Ads"),
            )
    elif not _truthy(req.client.get("write_enabled")):
        raise WriteRefused(
            f"write_enabled is not set for {req.client.get('client_slug')}. "
            "Reporting access does not grant write access. Flip the registry column deliberately.",
            plain=PLAIN_CLIENT_OFF.format(target=_target(req)),
        )
    # Every writer runs this guard (check() and the builders that call the
    # guards one by one), so the whole account fence rides here, and so does
    # the Microsoft test account fence (review R274-2).
    assert_whole_account(req)
    assert_msads_fence(req)


# Actions that change a Meta ad account; every other action here is Google Ads,
# except an upload to the client's own YouTube channel, which is no ad account.
META_ACTIONS = ("upload_meta_video", "upload_meta_image")
CHANNEL_ACTIONS = ("upload_youtube_video",)
# Round 232 (M2d): actions that change a Microsoft Ads account. Before this,
# every action not in META_ACTIONS was judged as Google, so a Microsoft write
# would have been fenced against the client's Google account and opted in by
# its Google write_enabled. src/write/msads_manage.ACTION is this name.
MSADS_ACTIONS = ("msads_manage",)


def assert_whole_account(req: WriteRequest) -> None:
    """Guard 1b (round 130). A client that reads only some campaigns of an
    account, or reads an account beside its main one, never changes it from
    here: the account is shared with other clients or is not this client's
    own. src/accounts.write_refusal is the one rule every write door asks;
    a client that reads its one account whole passes as before."""
    from .. import accounts
    if req.action in CHANNEL_ACTIONS:
        return
    if req.action in MSADS_ACTIONS:
        # A Microsoft write always names the account it changes (the
        # CustomerAccountId header); an empty or non numeric one is refused
        # rather than read as "the client's account" (fail closed).
        # Review R232-S1: ASCII digits only; isdigit() takes "²" and other
        # scripts' digits, which accounts.digits() strips to "" (allowed).
        acct = str(req.customer_id or "").strip()
        if not (acct.isascii() and acct.isdigit() and acct.strip("0")):
            raise WriteRefused("A Microsoft Ads write must name its account id (digits only).")
        platform = "msads"
    else:
        platform = "meta" if req.action in META_ACTIONS else "gads"
    why = accounts.write_refusal(req.client, platform, req.customer_id)
    if why:
        raise WriteRefused(why)


def assert_positive_budget(req: WriteRequest) -> None:
    """Guard 2. A budget, if one is present, is a positive amount in micros.

    Round 47 (Jefe): the daily budget ceiling is removed. It gated approval
    behind a per-client cap and a global backstop; Jefe operates his own
    accounts and does not want that cap. What stays is the thing a ceiling was
    a proxy for: a budget must be a real positive number. A campaign write
    carries a budget; a conversion action write carries none (budget_micros 0)
    and this guard passes it through. The real protections remain: writes are
    off unless SEPT_WRITE_ENABLED and the client's write_enabled both say yes,
    every campaign is created paused, and Google's validateOnly plus an
    explicit human approval run before any real send.
    """
    if req.budget_micros and req.budget_micros < 0:
        raise WriteRefused(
            f"Budget {req.budget_micros} is negative for "
            f"{req.client.get('client_slug')}. A budget is a positive amount in micros.")


def assert_created_paused(req: WriteRequest) -> None:
    """Guard 3. Nothing this system creates ever starts serving.

    Enabling is a human action taken in the Google Ads UI after looking at the
    thing. That keeps the review step where a human actually sees the creative,
    rather than trusting that the payload was right.
    """
    for op in req.operations:
        for kind, body in op.items():
            # A conversion action is not a serving resource: it records
            # conversions and must be ENABLED to collect any data at all. It
            # spends no budget and shows no ad, so the "created paused" rule,
            # which exists so a human enables serving after seeing the
            # creative, does not apply to it.
            if kind in NON_SERVING_OPERATIONS:
                continue
            create = body.get("create") if isinstance(body, dict) else None
            if isinstance(create, dict) and str(create.get("status", "")) in SERVING:
                raise WriteRefused(
                    f"Refused: operation would create {create.get('name', 'a resource')} "
                    "with a serving status. This system only ever creates paused."
                )


def assert_asset_shape(req: WriteRequest) -> None:
    """Guard 4. Catch Google's limits locally.

    A multi resource mutate is atomic, so a single over long headline fails the
    entire build. Better to say which headline and by how many characters.
    """
    if req.action == "create_search" and req.asset_groups:
        # Round 766 (campaign management survey, src06-1): the limits are per
        # responsive search ad, and there is one ad per ad group. Counting
        # the whole campaign refused every campaign whose groups together
        # passed 15 headlines or 4 descriptions, and let a short group hide
        # behind a full one.
        problems = _search_group_problems(req.asset_groups)
        if problems:
            raise WriteRefused(_search_refusal(problems))
        return

    if not req.assets:
        return

    # The action names the ruleset. A Search build judged by PMax minimums
    # would demand long headlines and images it must not have.
    table = SEARCH_LIMITS if req.action == "create_search" else LIMITS

    problems: list[str] = []
    for field_type, spec in table.items():
        values = req.assets.get(field_type, []) or []
        n = len(values)
        if n < spec["min"]:
            problems.append(
                f"{field_type}: {n} supplied, Google requires at least {spec['min']}"
            )
        if n > spec["max"]:
            problems.append(
                f"{field_type}: {n} supplied, the maximum is {spec['max']}"
            )
        if spec["chars"]:
            for v in values:
                if isinstance(v, str) and len(v) > spec["chars"]:
                    over = len(v) - spec["chars"]
                    problems.append(
                        f"{field_type} over by {over}: {v[:spec['chars']]}...  ({len(v)} chars)"
                    )
    if problems:
        raise WriteRefused("Asset group will not pass Google's requirements:\n  - "
                           + "\n  - ".join(problems))


SEARCH_WORDS = {"HEADLINE": "headline", "DESCRIPTION": "description"}
# The refusal is kept short on purpose: the screens and logs downstream cut a
# message at 800 and 2,000 characters, and "Nothing was sent." must survive.
SEARCH_NAME_CHARS = 80
SEARCH_REFUSAL_SENTENCES = 10
SEARCH_REFUSAL_CHARS = 640


def _plain(text, limit: int) -> str:
    """Text a person typed, safe to quote in a refusal: control and other
    non printable characters become a space, and it is cut at `limit`."""
    out = "".join(ch if ch.isprintable() else " " for ch in str(text)).strip()
    return out[:limit].rstrip() + "..." if len(out) > limit else out


def _search_group_problems(asset_groups) -> list[tuple]:
    """(ad group position, one plain sentence) per fault, each sentence
    naming its ad group. The same SEARCH_LIMITS table as before, applied to
    one ad group at a time."""
    problems: list[tuple] = []
    if not isinstance(asset_groups, (list, tuple)):
        return [(0, "The ad groups could not be read.")]
    for i, entry in enumerate(asset_groups):
        if not isinstance(entry, dict):
            problems.append((i, f"Ad group {i + 1} could not be read."))
            continue
        label = _plain(entry.get("name") or "", SEARCH_NAME_CHARS)
        label = f'Ad group "{label}"' if label else f"Ad group {i + 1}"
        assets = entry.get("assets")
        if not isinstance(assets, dict) or any(
                not isinstance(assets.get(k) or [], (list, tuple)) for k in SEARCH_LIMITS):
            # A count, a string or any other shape that is not a list of
            # texts is refused, never measured (fail closed).
            problems.append((i, f"{label} could not be read."))
            continue
        for field_type, spec in SEARCH_LIMITS.items():
            word = SEARCH_WORDS[field_type]
            values = assets.get(field_type) or []
            n = len(values)
            if n < spec["min"] or n > spec["max"]:
                problems.append((i,
                    f"{label} has {n} {word}{'' if n == 1 else 's'} and one "
                    f"responsive search ad takes {spec['min']} to {spec['max']}."
                ))
            for v in values:
                if isinstance(v, str) and len(v) > spec["chars"]:
                    over = len(v) - spec["chars"]
                    problems.append((i,
                        f"{label} has a {word} over by {over} characters: "
                        f"{_plain(v, spec['chars'])}"
                    ))
    return problems


def _search_refusal(problems: list[tuple]) -> str:
    """The sentences a person reads, bounded: at most
    SEARCH_REFUSAL_SENTENCES of them and SEARCH_REFUSAL_CHARS characters,
    then a count of the ad groups left out, then the closing sentence."""
    shown: list[str] = []
    named: set = set()
    for i, sentence in problems:
        if shown and (len(shown) >= SEARCH_REFUSAL_SENTENCES
                      or len(" ".join(shown)) + 1 + len(sentence) > SEARCH_REFUSAL_CHARS):
            break
        shown.append(sentence)
        named.add(i)
    if len(shown) < len(problems):
        more = len({i for i, _s in problems} - named)
        shown.append(f"There are faults in {more} more ad group{'' if more == 1 else 's'}."
                     if more else "There are more faults in these ad groups.")
    return " ".join(shown) + " Nothing was sent."


def assert_msads_fence(req: WriteRequest) -> None:
    """Guard 1c (round 274, docket M1). Until Jefe opens Microsoft changes to
    clients (msads_manage.OPEN_TO_ALL), a Microsoft write goes only to the
    test account, Septembers Enterprise (151829094). On that account nothing
    is ever set Active: it is a real account, kept paused."""
    if req.action not in MSADS_ACTIONS:
        return
    from . import msads_manage as MM
    test = MM.is_test_account(req.customer_id)
    if not MM.OPEN_TO_ALL and not test:
        raise WriteRefused("Microsoft Ads changes are open only on the test account for now. Nothing was sent.")
    if test and any(MM.sets_active(op) for op in req.operations or []):
        raise WriteRefused("The test account stays paused: nothing on it is set Active. Nothing was sent.")


def check(req: WriteRequest) -> None:
    """Run every guard. Raises WriteRefused on the first failure.

    Order matters: permission before money, money before shape. A client who
    never opted in should hear that, not a headline length complaint.
    """
    assert_service_writes_enabled(req)
    assert_write_enabled(req)   # carries assert_msads_fence (round 274)
    assert_positive_budget(req)
    assert_created_paused(req)
    assert_asset_shape(req)


# Round 541 (circles audit Oct 24, rank 23): the doors that sent Google
# mutates past every guard (Performance Max audience creates, Customer Match
# uploads and labels) ask this one helper, so each refuses with the same
# plain sentence the GA4 change uses (round 521) and the guard's own words
# stay for the write_log row staff read on readiness.
PLAIN_OFF = "Changes are turned off for every client right now, so nothing was sent to {target}."
PLAIN_CLIENT_OFF = "Changes are not turned on for this client yet, so nothing was sent to {target}."
PLAIN_STOPPED = "The safety checks stopped this change, so nothing was sent to {target}."


def gate(client: dict, action: str, customer_id: str, *, slug: str = "",
         target: str = "Google Ads", note: str = "") -> tuple:
    """("", "") when this change may be sent, else (the sentence a person
    reads, the guard's own words for the log). Runs check() with no
    operations, so it judges permission (the master switch, the client's
    write switch, the account fence and the sample refusal) and never shape.
    Never raises: a guard that cannot judge refuses (fail closed)."""
    from .. import accounts as A
    try:
        check(WriteRequest(client=dict(client or {}, client_slug=(client or {}).get("client_slug") or slug),
                           action=action, customer_id=str(customer_id or ""), dry_run=False, note=note))
        return "", ""
    except WriteRefused as exc:
        why = str(exc)
        if "SEPT_WRITE_ENABLED" in why:
            return PLAIN_OFF.format(target=target), why
        if "write_enabled" in why:
            return PLAIN_CLIENT_OFF.format(target=target), why
        if why in (A.SAMPLE_REFUSAL, A.PART_REFUSAL, A.EXTRA_REFUSAL, A.UNREADABLE_REFUSAL,
                   A.FOREIGN_REFUSAL):
            return f"{why} Nothing was sent to {target}.", why
        return PLAIN_STOPPED.format(target=target), why
    except Exception as exc:  # noqa: BLE001 - fail closed
        return PLAIN_STOPPED.format(target=target), f"guard error {type(exc).__name__}"
