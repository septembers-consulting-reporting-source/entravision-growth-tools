"""Round 850 (campaign management survey, round 10 part 1): the read back, pure.

The survey (section 5.1) names the estimator's read back as its best safety step and the largest real
loss if a build sent through campaign management did not have it: right after a create, every field of
every created resource is read back at once and compared with what was sent. This module is that step
for a compiled build (compile.compile_document), ported from the estimator's lms_google_send
(readback_queries, field_paths) and push (readback_findings), so the package needs neither.

    queries(customer_id, operations, returned) -> [(kind, query)]
    rows(kind, answer_rows) -> {resource name: fields in snake case}
    findings(operations, returned, readback) -> [finding, ...]

`operations` are the mutate operations as sent (compile.compile_document's, keyed in snake case, each
`{"<kind>_operation": {"create": {...}}}`). `returned` is the resource names Google answered, one per
operation in send order. `readback` maps each real resource name to its fields as read back, in the same
snake case names as the operations. Findings are in the estimator's shape (`level`, `code`, `message`,
`where`), every one a block:

- answer_incomplete: Google answered for fewer or more resources than were sent, or a name is empty;
- readback_not_read: nothing could be read back (the caller passes None when a search failed);
- not_found: a resource Google answered could not be read back;
- readback_differs: a field reads back different (at most five per resource). Temporary resource names
  in references are mapped to the real ones first; a field Google leaves out at its default (false, 0,
  empty) counts as the same; numbers compare by value; keyword text compares with spacing and case
  folded, as Google matches it; an empty message (Maximize clicks with no ceiling) is left out on read.

Review R850-1: odd operations (not a create, not a dict, not a list) are a readback_not_read block, so
the caller after a create always gets findings. `queries` selects exactly the resources Google answered, each with every field its create set, at most
NAMES_PER_QUERY names in one search. It raises ValueError on a resource name that is not plain, one in
another account or another kind's collection (review R850-2), an operation kind the compile does not make, or a field path that is not plain, so
nothing odd ever reaches a query. Searching is the host's job (round 10 part 2); this module reads
nothing and sends nothing. Pure, standard library only; it imports nothing from lms_estimate or the
host.
"""
import re
from decimal import Decimal

KINDS = ("campaign_budget", "campaign", "campaign_criterion", "ad_group", "ad_group_criterion",
         "shared_set", "shared_criterion", "campaign_shared_set", "ad_group_ad")
NAMES_PER_QUERY = 100
DIFFS_PER_RESOURCE = 5
RN_RE = re.compile(r"customers/(\d{10})/[A-Za-z]+/[0-9~]+")
FIELD_RE = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*")
CUSTOMER_RE = re.compile(r"[0-9]{10}")
REFS = ("campaign", "campaign_budget", "ad_group", "shared_set")
# Review R850-2: the collection each kind's resource names live in, so a name answered for one kind is
# never searched as another.
COLLECTIONS = {"campaign_budget": "campaignBudgets", "campaign": "campaigns", "campaign_criterion": "campaignCriteria",
               "ad_group": "adGroups", "ad_group_criterion": "adGroupCriteria", "shared_set": "sharedSets",
               "shared_criterion": "sharedCriteria", "campaign_shared_set": "campaignSharedSets",
               "ad_group_ad": "adGroupAds"}


def camel(name):
    head, *rest = name.split("_")
    return head + "".join(w[:1].upper() + w[1:] for w in rest)


def snake(name):
    return re.sub(r"(?<=[a-z0-9])([A-Z])", lambda m: "_" + m.group(1).lower(), name)


def keys_to(obj, fn):
    """Dict keys renamed by fn at every depth; values (resource names, texts, enums) are never touched."""
    if isinstance(obj, dict):
        return {fn(k): keys_to(v, fn) for k, v in obj.items()}
    if isinstance(obj, list):
        return [keys_to(v, fn) for v in obj]
    return obj


def kind_and_body(op):
    """("campaign", create body) for {"campaign_operation": {"create": {...}}}. Raises ValueError otherwise."""
    if not isinstance(op, dict) or len(op) != 1:
        raise ValueError("odd operation")
    (key, body), = op.items()
    if not isinstance(key, str) or not key.endswith("_operation") or not isinstance(body, dict):
        raise ValueError("odd operation")
    create = body.get("create")
    if not isinstance(create, dict):
        raise ValueError("odd operation")
    return key[:-len("_operation")], create


def field_paths(body, prefix=""):
    """Every field a create set, as query field paths: a message is followed down, a list is selected
    whole, an empty message and resource_name are left out."""
    out = []
    for k, v in body.items():
        if k == "resource_name":
            continue
        path = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out += field_paths(v, path)
        else:
            out.append(path)
    return out


def queries(customer_id, operations, returned):
    """[(kind, query)] for exactly the resources Google answered (see the module text)."""
    cid = str(customer_id or "")
    if not CUSTOMER_RE.fullmatch(cid):
        raise ValueError("bad account id")
    ops = list(operations)
    names = list(returned)
    if len(names) != len(ops):
        raise ValueError("answer does not match the operations")
    by_kind, fields = {}, {}
    for op, rn in zip(ops, names):
        kind, body = kind_and_body(op)
        m = RN_RE.fullmatch(rn) if isinstance(rn, str) else None
        if kind not in KINDS or m is None or m.group(1) != cid or rn.split("/")[2] != COLLECTIONS[kind]:
            raise ValueError("odd resource")
        by_kind.setdefault(kind, []).append(rn)
        for p in field_paths(body):
            if not FIELD_RE.fullmatch(p):
                raise ValueError("odd field")
            fields.setdefault(kind, []).append(p)
    out = []
    for kind in KINDS:
        found = by_kind.get(kind)
        if not found:
            continue
        sel = [f"{kind}.resource_name"] + [f"{kind}.{p}" for p in dict.fromkeys(fields.get(kind, []))]
        for i in range(0, len(found), NAMES_PER_QUERY):
            quoted = ", ".join(f"'{n}'" for n in found[i:i + NAMES_PER_QUERY])
            out.append((kind, f"SELECT {', '.join(sel)} FROM {kind} WHERE {kind}.resource_name IN ({quoted})"))
    return out


def rows(kind, answer_rows):
    """{resource name: fields in snake case} from one search's rows (each keyed as Google sends JSON, the
    resource under its camel case kind). A row without a plain resource name is left out."""
    out = {}
    for row in answer_rows or []:
        res = keys_to((row or {}).get(camel(kind)) or {}, snake) if isinstance(row, dict) else {}
        rn = res.get("resource_name") if isinstance(res, dict) else None
        if isinstance(rn, str) and RN_RE.fullmatch(rn):
            out[rn] = res
    return out


def _name_key(text):
    return " ".join(str(text or "").split()).casefold()


def _same(want, got):
    if got is None and want in (False, 0, "") and not isinstance(want, float):
        return True   # Google's JSON leaves out a field at its default
    if isinstance(want, bool) or isinstance(got, bool):
        return want is got
    if isinstance(want, (int, float)) and isinstance(got, (int, float, str)):
        try:
            return Decimal(str(want)) == Decimal(str(got))
        except (ArithmeticError, ValueError):
            return False
    return want == got


def _compare(want, got, path, real, out):
    if isinstance(want, dict):
        if got is None and not want:
            return   # an empty message is left out on read
        if not isinstance(got, dict):
            out.append((path, "missing"))
            return
        for k, v in want.items():
            if k == "resource_name":
                continue
            if k in REFS and isinstance(v, str):
                v = real.get(v, v)
            _compare(v, got.get(k), f"{path}.{k}" if path else k, real, out)
    elif isinstance(want, list):
        if not isinstance(got, list) or len(got) != len(want):
            out.append((path, f"{len(want)} expected, {len(got) if isinstance(got, list) else 0} read"))
            return
        for i, (w, g) in enumerate(zip(want, got)):
            _compare(w, g, f"{path}[{i}]", real, out)
    elif path.endswith("keyword.text") and isinstance(want, str) and isinstance(got, str):
        if _name_key(want) != _name_key(got):
            out.append((path, f"{want!r} expected, {got!r} read"))
    elif not _same(want, got):
        out.append((path, f"{want!r} expected, {got!r} read"))


def _block(code, message, where):
    return {"level": "block", "code": code, "message": message, "where": where}


def findings(operations, returned, readback):
    """Every difference between what was sent and what was read back, as blocks (see the module text)."""
    try:   # review R850-1: odd operations are a block, never an exception after a create
        ops = list(operations)
        parts = [kind_and_body(op) for op in ops]
    except (TypeError, ValueError):
        return [_block("readback_not_read", "what was sent could not be read to compare it; check the account in "
                                            "Google Ads", "send")]
    if not isinstance(returned, (list, tuple)) or len(returned) != len(ops) or \
            not all(isinstance(r, str) and r for r in returned):
        n = len(returned) if isinstance(returned, (list, tuple)) else 0
        return [_block("answer_incomplete", f"Google answered for {n} of {len(ops)} operations; check the account "
                                            "in Google Ads before anything else", "send")]
    if not isinstance(readback, dict):
        return [_block("readback_not_read", "what was created could not be read back; check the account in "
                                            "Google Ads", "send")]
    out = []
    pairs = list(zip(parts, returned))
    real = {}
    for (_kind, body), rn in pairs:
        temp = body.get("resource_name")
        if isinstance(temp, str):
            real[temp] = rn
    for i, ((kind, body), rn) in enumerate(pairs, 1):
        got = readback.get(rn)
        if not isinstance(got, dict):
            out.append(_block("not_found", f"operation {i} ({kind}) answered {rn} but it could not be read back", kind))
            continue
        diffs = []
        _compare(body, got, "", real, diffs)
        for path, what in diffs[:DIFFS_PER_RESOURCE]:
            out.append(_block("readback_differs", f"operation {i} ({kind}) {path}: {what}", kind))
    return out
