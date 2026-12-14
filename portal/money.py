"""Money with its unit (round 113, Codex N04).

Every figure the product shows carries the ISO currency of the source it
came from: Google Ads spend in the Google account's currency, Meta spend in
the Meta account's, GA4 revenue in the property's. Two figures are added
only when both currencies are known and equal; otherwise they are shown
side by side. An unknown currency stays unknown: the number is shown
without a symbol and never added to another.

  fmt(v, code, mode)   "$1,400", "USD 1,400" (mode "code"), "1,400" (unknown)
  addable(codes)       the one currency a sum can carry, or None
  mode_for(codes)      "code" when more than one currency is in play
"""
from __future__ import annotations

SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£", "CAD": "CA$", "AUD": "A$", "MXN": "MX$",
           "NZD": "NZ$"}


def norm(code) -> str:
    c = str(code or "").strip().upper()
    return c if len(c) == 3 and c.isalpha() else ""


def symbol(code) -> str:
    """$ for USD; an unknown code is written out ("CHF 12"); none is blank."""
    c = norm(code)
    return SYMBOLS.get(c, (c + " ") if c else "")


def fmt(v, code="", mode: str = "symbol", decimals: int = 0) -> str:
    if v is None:
        return ""
    n = f"{float(v):,.{decimals}f}"
    c = norm(code)
    if not c:
        return n
    return f"{c} {n}" if mode == "code" else f"{symbol(c)}{n}"


def addable(codes) -> str | None:
    """The currency a sum over these sources carries: the one code when
    every source's code is known and equal. None when any is unknown or
    they differ, so the caller shows the parts instead of a total."""
    seen = [norm(c) for c in codes]
    if not seen or any(not c for c in seen):
        return None
    return seen[0] if len(set(seen)) == 1 else None


def mode_for(codes) -> str:
    known = {norm(c) for c in codes if norm(c)}
    return "code" if len(known) > 1 else "symbol"


def parts_text(parts: dict, currencies: dict, labels: dict, mode: str = "symbol",
               decimals: int = 0) -> str:
    """{platform: amount} as one phrase with every unit kept:
    "$1,400 on Google Ads and EUR 600 on Meta"."""
    bits = [f"{fmt(v, currencies.get(k, ''), mode, decimals)} on {labels.get(k, k)}"
            for k, v in parts.items() if v]
    if not bits:
        return fmt(0, "", mode, decimals)
    return bits[0] if len(bits) == 1 else ", ".join(bits[:-1]) + " and " + bits[-1]
