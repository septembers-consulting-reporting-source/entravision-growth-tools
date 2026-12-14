"""Microsoft Ads search term status, rebuilt (round 203; docket item 2, M1
search terms, slice 2).

Google reports each search term's status itself (added as a keyword,
excluded by a negative, or neither). Microsoft's search query report does
not, so the status is rebuilt here from what we read: the ad group's
keywords (msads_keywords) and the negatives that apply to the term (its ad
group's own, its campaign's own, and the account lists attached to its
campaign; src/msads_api round 202).

Pure functions. A negative that could not be read makes the status
unknown, never "none": an unread negative may be the one that blocks it.
"""
from __future__ import annotations

from src.msads_api import MsadsError, _words, blocked_by

ADDED, EXCLUDED, ADDED_EXCLUDED, NONE, UNKNOWN = "added", "excluded", "added_excluded", "none", "unknown"
LABEL = {ADDED: "Added as a keyword", EXCLUDED: "Excluded by a negative",
         ADDED_EXCLUDED: "Added as a keyword and blocked by a negative", NONE: "Neither",
         UNKNOWN: "Not known: the keywords or negatives could not be read"}


def applicable(campaign_id: str, ad_group_id: str, *, campaign_neg: dict, group_neg: dict,
               lists_of_campaign: dict, list_items: dict) -> list[dict] | None:
    """Every negative that applies to a term served in this ad group, or
    None when any part of it is unknown.
      campaign_neg       {campaign id: [neg] | None}
      group_neg          {ad group id: [neg] | None}
      lists_of_campaign  {campaign id: [list id] | None}
      list_items         {list id: [neg] | None}
    A campaign or ad group missing from its map was not read: unknown."""
    cid, gid = str(campaign_id or ""), str(ad_group_id or "")
    out = []
    own = campaign_neg.get(cid) if cid in campaign_neg else None
    grp = group_neg.get(gid) if gid in group_neg else None
    lists = lists_of_campaign.get(cid) if cid in lists_of_campaign else None
    if own is None or grp is None or lists is None:
        return None
    out += own + grp
    for lid in lists:
        items = list_items.get(str(lid))
        if items is None:
            return None
        out += items
    return out


def status(term: str, *, keywords: list[str] | None, negatives: list[dict] | None) -> dict:
    """{"status", "by"}, Google's five values rebuilt: added when a keyword in
    the term's ad group has the term's words (any match type, as Google's
    ADDED), excluded when a negative blocks it, added_excluded when both (the
    keyword and negative conflict S07 looks for, as Google's
    ADDED_EXCLUDED), otherwise none. Unknown when the keywords or the
    negatives could not be read, never none."""
    words = _words(term)
    if keywords is None or negatives is None:
        return {"status": UNKNOWN, "by": None}
    added = bool(words) and any(_words(k) == words for k in keywords)
    try:
        hit = blocked_by(term, negatives)
    except MsadsError:
        return {"status": UNKNOWN, "by": None}
    if added and hit is not None:
        return {"status": ADDED_EXCLUDED, "by": hit}
    if added:
        return {"status": ADDED, "by": None}
    if hit is not None:
        return {"status": EXCLUDED, "by": hit}
    return {"status": NONE, "by": None}


def compile_negatives(negatives: list[dict] | None, cache: dict | None = None):
    """Round 209: one applicable negative set, prepared once for many terms:
    None when the set was not read, False when a negative's text or
    matching rule is unreadable (blocked_by raises for it), else
    (exact, phrase, longest, items): exact and phrase map a negative's words
    (a tuple) to its first index in the set, longest bounds the phrase runs
    a term is looked up by, items is the set itself (to name the blocker).
    cache {text: word tuple}, when given, is shared across sets so a text
    common to many (an account list's) is split once."""
    if negatives is None:
        return None
    for n in negatives:
        if (not isinstance(n, dict) or not isinstance(n.get("text"), str) or not n["text"].strip()
                or str(n.get("match") or "").strip().lower() not in ("exact", "phrase")):
            return False
    exact, phrase, longest = {}, {}, 0
    if cache is None:
        cache = {}
    for i, n in enumerate(negatives):
        w = cache.get(n["text"])
        if w is None:
            w = cache[n["text"]] = tuple(_words(n["text"]))
        if not w:
            continue
        if str(n.get("match") or "").strip().lower() == "exact":
            exact.setdefault(w, i)
        else:
            phrase.setdefault(w, i)
            longest = max(longest, len(w))
    return exact, phrase, longest, negatives


def status_fast(term_words: tuple, keyword_set: set | None, prepared) -> dict:
    """Round 209: status() for a term already split into words (a tuple),
    its ad group's keywords as a set of word tuples (None: unread) and its
    negatives from compile_negatives. The same answer as status(), term by
    term, including the first blocking negative in the set's order."""
    if keyword_set is None or prepared is None:
        return {"status": UNKNOWN, "by": None}
    q = term_words
    added = bool(q) and q in keyword_set
    if prepared is False:
        # status() reads an empty term as unblocked before validating the set.
        if q:
            return {"status": UNKNOWN, "by": None}
        hit = None
    else:
        hit = None
        if q:
            exact, phrase, longest, items = prepared
            best = exact.get(q)
            if phrase:
                n = len(q)
                for i in range(n):
                    for j in range(i + 1, min(n, i + longest) + 1):
                        k = phrase.get(q[i:j])
                        if k is not None and (best is None or k < best):
                            best = k
            hit = items[best] if best is not None else None
    if added and hit is not None:
        return {"status": ADDED_EXCLUDED, "by": hit}
    if added:
        return {"status": ADDED, "by": None}
    if hit is not None:
        return {"status": EXCLUDED, "by": hit}
    return {"status": NONE, "by": None}
