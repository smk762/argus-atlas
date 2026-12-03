"""Unlink billing from the guarded projects once gross spend reaches KILL_AT.

Budget notifications arrive every ~20-30 min with the period's running costAmount. With the budget set to
EXCLUDE_ALL_CREDITS that figure is gross spend, i.e. how much of the welcome credit is used.
"""

import base64
import json
import os

import functions_framework
from googleapiclient import discovery


@functions_framework.cloud_event
def stop_billing(cloud_event):
    msg = json.loads(base64.b64decode(cloud_event.data["message"]["data"]))
    cost = float(msg.get("costAmount", 0))
    kill_at = float(os.environ["KILL_AT"])
    dry_run = os.environ.get("DRY_RUN", "true").lower() == "true"
    print(json.dumps({"cost": cost, "kill_at": kill_at, "budget": msg.get("budgetAmount"),
                      "currency": msg.get("currencyCode"), "dry_run": dry_run}))
    if cost < kill_at:
        return

    billing = discovery.build("cloudbilling", "v1", cache_discovery=False)
    for project in [p for p in os.environ["GUARDED_PROJECTS"].split(",") if p]:
        name = f"projects/{project}"
        if not billing.projects().getBillingInfo(name=name).execute().get("billingEnabled"):
            print(f"{project}: billing already off")
            continue
        if dry_run:
            print(f"DRY RUN: would unlink billing from {project}")
            continue
        billing.projects().updateBillingInfo(name=name, body={"billingAccountName": ""}).execute()
        print(f"{project}: billing unlinked")
