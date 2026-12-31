"""Unlink billing from the guarded projects once gross spend reaches KILL_AT.

Budget notifications arrive every ~20-30 min with the period's running costAmount. With the budget set to
EXCLUDE_ALL_CREDITS that figure is gross spend, i.e. how much of the welcome credit is used.
"""

import base64
import json
import os

import functions_framework
from googleapiclient import discovery

_TRANSIENT_403_REASONS = frozenset(
    {
        "rateLimitExceeded",
        "userRateLimitExceeded",
        "quotaExceeded",
        "dailyLimitExceeded",
        "RATE_LIMIT_EXCEEDED",
        "QUOTA_EXCEEDED",
    }
)


def _error_reasons(exc: Exception) -> set[str]:
    """Extract GCP API error reason strings from HttpError.error_details or JSON content."""
    reasons: set[str] = set()
    details = getattr(exc, "error_details", None)
    if isinstance(details, list):
        for item in details:
            if isinstance(item, dict) and isinstance(item.get("reason"), str):
                reasons.add(item["reason"])
    content = getattr(exc, "content", None)
    if isinstance(content, (bytes, str)) and content:
        try:
            body = json.loads(content)
        except ValueError:
            body = None
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                for key in ("errors", "details"):
                    entries = err.get(key)
                    if isinstance(entries, list):
                        for item in entries:
                            if isinstance(item, dict) and isinstance(item.get("reason"), str):
                                reasons.add(item["reason"])
    return reasons


def _is_permanent_error(exc: Exception) -> bool:
    """404 or non-throttling 403 on a specific project (inaccessible or missing) will not succeed on retry."""
    status = getattr(getattr(exc, "resp", None), "status", None)
    if status == 404:
        return True
    if status == 403:
        return not (_error_reasons(exc) & _TRANSIENT_403_REASONS)
    return False


@functions_framework.cloud_event
def stop_billing(cloud_event):
    message = cloud_event.data["message"]
    msg = json.loads(base64.b64decode(message["data"]))
    # costAmount is the spend of the budget that sent the message, so another budget's says nothing about this credit.
    attributes = message.get("attributes") or {}
    for key, variable in (("budgetId", "BUDGET_ID"), ("billingAccountId", "BILLING_ACCOUNT_ID")):
        want = os.environ.get(variable, "").strip()
        if want and attributes.get(key) != want:
            print(f"ignored: {key} is {attributes.get(key)!r}, this switch guards {want!r}")
            return
    cost = float(msg.get("costAmount", 0))
    kill_at = float(os.environ["KILL_AT"])
    dry_run = os.environ.get("DRY_RUN", "true").lower() == "true"
    print(
        json.dumps(
            {
                "cost": cost,
                "kill_at": kill_at,
                "budget": msg.get("budgetAmount"),
                "currency": msg.get("currencyCode"),
                "dry_run": dry_run,
            }
        )
    )
    if cost < kill_at:
        return

    # A space after a comma ("proj-a, proj-b") must not become part of the project id.
    projects = [p.strip() for p in os.environ["GUARDED_PROJECTS"].split(",") if p.strip()]
    # Unlinking the ops project stops this function, so it goes last whatever order the list arrived in.
    ops = os.environ.get("OPS_PROJECT", "").strip()
    if ops:
        projects = [p for p in projects if p != ops] + ([ops] if ops in projects else [])
    billing = discovery.build("cloudbilling", "v1", cache_discovery=False)
    failed: list[str] = []
    permanent: list[str] = []
    for project in projects:
        if project == ops and (failed or permanent):
            # Without billing here the retry that should fix the others could not run.
            print(f"{project}: billing kept until the other projects are unlinked")
            continue
        name = f"projects/{project}"
        try:
            if not billing.projects().getBillingInfo(name=name).execute().get("billingEnabled"):
                print(f"{project}: billing already off")
                continue
            if dry_run:
                print(f"DRY RUN: would unlink billing from {project}")
                continue
            billing.projects().updateBillingInfo(name=name, body={"billingAccountName": ""}).execute()
            print(f"{project}: billing unlinked")
        except Exception as exc:  # noqa: BLE001 - one project's API error must not skip the rest
            if _is_permanent_error(exc):
                print(f"ERROR: {project}: permanent billing unlink failure (not retrying): {exc}")
                permanent.append(project)
                continue
            # The trigger retries (RETRY_POLICY_RETRY). Projects already unlinked no-op on the next pass.
            print(f"{project}: billing unlink failed: {exc}")
            failed.append(project)
    if failed:
        raise RuntimeError(f"billing unlink failed for: {', '.join(failed)}")
