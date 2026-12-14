"""Customer acquisition goal for Performance Max (new customers only).

Round 104 (Jefe): "another pmax campaign only doing new customer only".
Google's current shape, from the lifecycle goals guide read in full: an
account level Goal of type NEW_CUSTOMER_ACQUISITION carrying the value
adjustments, then a CampaignGoalConfig binding a campaign to that goal
with a target option. TARGET_ALL bids higher for new customers using the
adjustments; TARGET_SPECIFIC targets new customers only and the
adjustments do not apply. Both are their own services, not part of the
atomic googleAds:mutate, and the campaign must already exist, so this is
a second step after the campaign is created PAUSED. A failure here
leaves a paused campaign and says so in words; it never pretends the
goal was applied.

Existing customers are whoever the account's UserListCustomerType rows
name (a Customer Match list tagged PURCHASERS, say) plus Google's own
detection. This module does not define them; the customer list page does.
"""

MODES = {
    "NEW_CUSTOMER_ONLY": "TARGET_SPECIFIC",
    "BID_HIGHER_FOR_NEW": "TARGET_ALL",
}


class LifecycleError(RuntimeError):
    pass


def goal_query():
    return ("SELECT goal.resource_name, goal.goal_type FROM goal "
            "WHERE goal.goal_type = 'NEW_CUSTOMER_ACQUISITION'")


def goal_operation(value, high_value=None):
    settings = {"valueSettings": {"additionalValue": float(value)}}
    if high_value is not None:
        settings["valueSettings"]["additionalHighLifetimeValue"] = float(high_value)
    return {"create": {"goalType": "NEW_CUSTOMER_ACQUISITION",
                       "newCustomerAcquisitionGoalSettings": settings}}


def config_operation(campaign_rn, goal_rn, mode):
    option = MODES.get(mode)
    if not option:
        raise LifecycleError(f"Unknown customer acquisition mode {mode!r}.")
    return {"create": {"campaign": campaign_rn, "goal": goal_rn,
                       "campaignNewCustomerAcquisitionSettings": {
                           "targetOption": option}}}


def describe(mode):
    return {"NEW_CUSTOMER_ONLY": "new customers only (existing customers excluded)",
            "BID_HIGHER_FOR_NEW": "bid higher for new customers",
            "STANDARD": "all customers"}.get(mode, mode)


def apply(*, post, search, customer_id, campaign_rn, mode, value, api_version,
          validate_only=False):
    """Ensure the account goal, then bind the campaign. Returns a dict with
    the goal and config resource names; raises LifecycleError carrying
    Google's words when either step is refused."""
    base = f"https://googleads.googleapis.com/{api_version}/customers/{customer_id}"
    if not validate_only and not campaign_rn:
        raise LifecycleError("The campaign was created but its resource name was "
                             "not in Google's reply, so the acquisition goal could "
                             "not be bound to it. Bind it in Google Ads, or check "
                             "the account and publish again.")
    goal_rn = ""
    try:
        rows = search(goal_query())
        for row in rows or []:
            rn = str(((row or {}).get("goal") or {}).get("resourceName") or "")
            if rn:
                goal_rn = rn
                break
    except Exception as exc:  # noqa: BLE001 - the read failing is a fact to carry
        raise LifecycleError("The account's customer acquisition goals could not "
                             f"be read: {exc}") from None
    made_goal = False
    if not goal_rn:
        body = {"operations": [goal_operation(value)], "partialFailure": False}
        if validate_only:
            body["validateOnly"] = True
        resp = post(f"{base}/goals:mutate", json=body)
        if resp.status_code >= 400:
            raise LifecycleError("Google refused the new customer acquisition "
                                 f"goal: {resp.text[:600]}")
        if validate_only:
            return {"goal": "", "goalValidated": True, "config": "",
                    "message": "Google validated a new customer acquisition goal "
                               "for this account and created nothing."}
        results = (resp.json() or {}).get("results") or []
        goal_rn = str((results[0] or {}).get("resourceName") or "") if results else ""
        if not goal_rn:
            raise LifecycleError("Google accepted the goal and returned no "
                                 "resource name; read the account before retrying.")
        made_goal = True
    elif validate_only:
        return {"goal": goal_rn, "goalValidated": False, "config": "",
                "message": "The account already has a new customer acquisition "
                           "goal; the campaign will bind to it after creation."}
    body = {"operations": [config_operation(campaign_rn, goal_rn, mode)],
            "partialFailure": False}
    resp = post(f"{base}/campaignGoalConfigs:mutate", json=body)
    if resp.status_code >= 400:
        raise LifecycleError(("The account goal was created, but " if made_goal else "")
                             + "Google refused to bind the campaign to it: "
                             + resp.text[:600])
    results = (resp.json() or {}).get("results") or []
    config_rn = str((results[0] or {}).get("resourceName") or "") if results else ""
    return {"goal": goal_rn, "goalCreated": made_goal, "config": config_rn,
            "message": f"Customer acquisition set to {describe(mode)}."}
