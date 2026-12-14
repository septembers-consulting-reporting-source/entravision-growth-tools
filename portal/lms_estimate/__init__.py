"""LMS search estimate tool (Google Ads search only).

A self contained package: category library, forecast (Conservative and
Regular), the forecast PDF and the push to account dry run. It imports
nothing from the app that hosts it, so it lifts out with its folder.
Read HANDOFF.md first.

Switched on per agency. The host app decides who sees it by calling
enabled_for(org_id); the allowlist is the LMS_ESTIMATE_ORGS setting (comma
separated org ids) or the `allow` argument. Empty means off for everyone.
"""
import os

__version__ = "0.14.0"
ENV_ORGS = "LMS_ESTIMATE_ORGS"


def enabled_for(org_id, allow=None):
    """True only when org_id is on the allowlist. Off by default."""
    if org_id is None or str(org_id).strip() == "":
        return False
    if allow is None:
        allow = os.environ.get(ENV_ORGS, "")
    if isinstance(allow, str):
        allow = [a.strip() for a in allow.split(",")]
    return str(org_id).strip() in {str(a).strip() for a in allow if str(a).strip()}
