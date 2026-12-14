"""Round 159 (docket T1, slice 1; Jefe's Oct 7 decision 2): whose number is
the truth for a client's result.

The Configure page has carried a "Which system's number wins" setting since
Section A, and until this round nothing on screen read it. This module is the
one place that answers "which source is the truth here", so every card asks
the same question the same way.

Choices a person can save:

  auto      the default: the client's CRM when it has CRM rows for the
            window, otherwise GA4 (decision 2: CRM is the default truth when
            a client has one)
  crm       the client's CRM: the built in CRM, a CSV or sheet import, or
            Shopify orders, all of which land in crm_conversions
  ga4       GA4's key events
  pixel     the ad platforms' own conversions

Legacy values: "backend" (the client's verified number) is the CRM by another
name and reads as crm. A saved "ga4" without the `chosen` mark is the old
form's default (the dropdown preselected it on every save), not a decision,
so it reads as auto.

Pure: no reads, no Flask.
"""
from __future__ import annotations

CHOICES = [
    ("auto", "Automatic: your CRM when it has rows for the window, otherwise GA4"),
    ("crm", "Your CRM (the built in CRM, a CSV or sheet import, or Shopify orders)"),
    ("ga4", "GA4 key events"),
    ("pixel", "The ad platforms' own conversions"),
]
SAVED = {c for c, _l in CHOICES} | {"backend"}
NAMES = {"crm": "your CRM", "ga4": "GA4", "pixel": "the ad platform"}


def saved_choice(sot: dict | None) -> str:
    """The choice to preselect on the form: one of CHOICES' keys."""
    sot = sot or {}
    v = str(sot.get("authoritative") or "").strip().lower()
    if v == "backend":
        return "crm"
    if v == "ga4" and not sot.get("chosen"):
        return "auto"
    return v if v in SAVED else "auto"


def form_value(raw) -> tuple[str, bool] | None:
    """A posted value as (authoritative, chosen), or None when it is not one
    of the choices (the caller then keeps what was saved and writes nothing
    new for this field; only a tampered post can send one)."""
    v = str(raw or "").strip().lower() or "auto"
    if v not in {c for c, _l in CHOICES}:
        return None
    return v, v != "auto"


def resolve(sot: dict | None, has_crm: bool) -> dict:
    """{"source": "crm" | "ga4" | "pixel", "why": sentence, "missing": bool}.

    `missing` is True when the chosen truth has nothing to show for the
    window (a CRM truth with no CRM rows): the card then says the truth is
    absent, never zero, and never quietly promotes another source.
    """
    choice = saved_choice(sot)
    if choice == "auto":
        if has_crm:
            return {"source": "crm", "missing": False,
                    "why": "Automatic: this client has CRM rows for the window, so the CRM is the truth."}
        return {"source": "ga4", "missing": False,
                "why": "Automatic: no CRM rows for the window, so GA4 is the truth until a CRM is connected."}
    if choice == "crm":
        return {"source": "crm", "missing": not has_crm,
                "why": ("Set in Configure: the CRM is the truth."
                        + ("" if has_crm else " It has no rows for this window, so the truth is absent here, not zero."))}
    if choice == "ga4":
        return {"source": "ga4", "missing": False, "why": "Set in Configure: GA4 is the truth."}
    return {"source": "pixel", "missing": False,
            "why": "Set in Configure: the ad platform's own count is the truth."}
