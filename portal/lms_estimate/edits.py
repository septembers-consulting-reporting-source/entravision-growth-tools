"""Edit a saved estimate's keywords and ad copy (round 391, the owner's decision
of Oct 17 2026). Stdlib only.

`apply(category, ...)` returns a copy of the category with keywords removed and
headlines and descriptions added or removed, plus a summary of what changed.
The caller saves the result as a new version of the estimate (estimates.py
never overwrites), which starts Pending, so the approved version stays as it
was and a team member approves the edited one before it can be pushed.

Added copy passes the same checks the push preview applies to generated copy
(push.py: the 30 and 90 character limits, no exclamation mark in a headline,
no control, hidden, symbol or emoji characters, 3 to 15 headlines and 2 to 4
descriptions), so a line the push would block is refused here with the line
number. Added keywords keep using the host's own "Keywords to add" path.

What the forecast does with an edit: the clicks come from the Keyword Planner
points pasted for the keyword set that was run, so they cannot be worked out
again here; the market bid is, because it is weighted over the keyword
volumes of the keywords that stay (`keyword_volumes`, filtered by `apply_to`).
"""
import copy

try:
    from . import push
except ImportError:  # run from this folder
    import push

MAX_LINES = 50


class EditError(ValueError):
    """An edit that cannot be applied. The message is plain and names the line."""


def _norm(t):
    return " ".join(str(t or "").split())


def _lines(text):
    """Non empty lines of a text box (or a list), whitespace tidied."""
    # Review R391-3: split on line feeds only, so a line or paragraph separator inside
    # a line becomes a plain space and never splits one headline into two.
    items = text.replace("\r\n", "\n").replace("\r", "\n").split("\n") if isinstance(text, str) else list(text or ())
    out = [_norm(x) for x in items if _norm(x)]
    if len(out) > MAX_LINES:
        raise EditError(f"At most {MAX_LINES} lines in each edit box.")
    return out


def _kw_key(spelling):
    t, mt = push.parse_keyword(spelling)
    return (" ".join(t.lower().split()), mt)


def _first(rsa):
    heads, descs = push._first_rsa(rsa)  # noqa: SLF001 - the push's own reading of an ad
    return list(heads), list(descs)


def _check_copy(text, what, n, limit):
    if len(text) > limit:
        raise EditError(f"{what} to add, line {n}, is {len(text)} characters; the limit is {limit}.")
    if what == "Headlines" and "!" in text:
        raise EditError(f"Headlines to add, line {n}: Google does not allow exclamation marks in headlines.")
    problem = push._ad_text_problem(text)  # noqa: SLF001 - the same rule the push preview applies
    if problem:
        raise EditError(f"{what} to add, line {n}: {problem}.")


def _edit_list(have, add, drop, what, limit, lo, hi):
    keep = list(have)
    folded = [h.casefold() for h in keep]
    for n, d in enumerate(drop, 1):
        if d.casefold() not in folded:
            raise EditError(f"{what} to remove, line {n}, is not in the estimate: {d[:60]}")
        i = folded.index(d.casefold())
        del keep[i], folded[i]
    added = []
    for n, a in enumerate(add, 1):
        _check_copy(a, what, n, limit)
        if a.casefold() in folded:
            continue   # already there: not added twice
        keep.append(a)
        folded.append(a.casefold())
        added.append(a)
    if not lo <= len(keep) <= hi:
        raise EditError(f"The ad needs {lo} to {hi} {what.lower()}; this edit leaves {len(keep)}.")
    return keep, added


def apply(category, *, drop_keywords=(), add_headlines=(), drop_headlines=(),
          add_descriptions=(), drop_descriptions=()):
    """(new category, summary). Raises EditError with a plain message."""
    if not isinstance(category, dict):
        raise EditError("The estimate has no category to edit.")
    cat = copy.deepcopy(category)
    drop_k = _lines(drop_keywords)
    add_h, drop_h = _lines(add_headlines), _lines(drop_headlines)
    add_d, drop_d = _lines(add_descriptions), _lines(drop_descriptions)
    summary = {"keywords_removed": [], "headlines_added": [], "headlines_removed": drop_h,
               "descriptions_added": [], "descriptions_removed": drop_d}
    if drop_k:
        positives = list(cat.get("positives") or [])
        keys = []
        for p in positives:
            try:
                keys.append(_kw_key(p))
            except ValueError:
                keys.append(None)
        for n, line in enumerate(drop_k, 1):
            try:
                k = _kw_key(line)
            except ValueError as exc:
                raise EditError(f"Keywords to remove, line {n}: {exc}") from None
            if k not in keys:
                raise EditError(f"Keywords to remove, line {n}, is not in the estimate: {line[:60]}. "
                                "Copy it as listed, with its brackets or quotes.")
            i = keys.index(k)
            summary["keywords_removed"].append(positives[i])
            del positives[i], keys[i]
        if not positives:
            raise EditError("At least one keyword must stay in the estimate.")
        cat["positives"] = positives
    if add_h or drop_h or add_d or drop_d:
        heads, descs = _first(cat.get("rsa"))
        heads, summary["headlines_added"] = _edit_list(heads, add_h, drop_h, "Headlines", push.HEADLINE_MAX,
                                                       push.HEADLINES_MIN, push.HEADLINES_MAX)
        descs, summary["descriptions_added"] = _edit_list(descs, add_d, drop_d, "Descriptions", push.DESCRIPTION_MAX,
                                                          push.DESCRIPTIONS_MIN, push.DESCRIPTIONS_MAX)
        ad = {"headlines": heads, "descriptions": descs}
        rsa = cat.get("rsa")
        cat["rsa"] = [ad] + list(rsa[1:]) if isinstance(rsa, list) and rsa else ad
    return cat, summary


def changed(summary):
    return bool(summary) and any(summary.get(k) for k in ("keywords_removed", "headlines_added", "headlines_removed",
                                                          "descriptions_added", "descriptions_removed"))


def apply_to(pkg, summary):
    """Drop removed keywords from the package's keyword volumes and added list,
    so the market bid is worked out over the keywords that stay."""
    removed = {" ".join(push.parse_keyword(k)[0].lower().split()) for k in summary.get("keywords_removed", [])}
    if not removed:
        return pkg
    kv = pkg.get("keyword_volumes")
    if isinstance(kv, dict):
        left = {_kw_key(k)[0] for k in pkg["category"].get("positives", []) if _safe_key(k)}
        pkg["keyword_volumes"] = {k: v for k, v in kv.items()
                                  if " ".join(str(k).lower().split()) not in removed
                                  or " ".join(str(k).lower().split()) in left}
    if pkg.get("custom_keywords"):
        keep = {_kw_key(k) for k in pkg["category"].get("positives", []) if _safe_key(k)}
        pkg["custom_keywords"] = [k for k in pkg["custom_keywords"] if _safe_key(k) and _kw_key(k) in keep]
        if not pkg["custom_keywords"]:
            pkg.pop("custom_keywords")
    return pkg


def _safe_key(k):
    try:
        _kw_key(k)
        return True
    except ValueError:
        return False
