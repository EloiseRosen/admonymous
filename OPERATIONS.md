# Releasing Admonymous

## Before changing traffic

1. Run `python ad_hoc_scripts/retirement_plan.py` from a clean checkout with read access to App Engine. It prints a plan for known legacy builds in the default service. Compare the complete [version inventory](https://console.cloud.google.com/appengine/versions) with the release record. An unknown or stopped build requires separate review. A zero traffic share alone leaves a serving version addressable.
2. Recheck the 100% live version and rollback immediately before approving any [deletions](https://docs.cloud.google.com/sdk/gcloud/reference/app/versions/delete). The planner compares only the deployed main.py file. Verify the other artifacts, settings and service account separately. It never executes a deletion.
3. From an authorized workstation run `python ad_hoc_scripts/handle_counts.py` once. This reads only the username index and prints counts. Expect a read for each indexed value. Review affected account totals privately. There is no automatic selection of an owner or bulk migration.

## Username rollout

Use a short maintenance window for the initial cutover. Temporarily block external writes to **every version**, including direct version URLs. Wait for in-flight writes to finish. Deploy and move all traffic together. Retire every previous writer before reopening, including a pre-claims rollback. Prepare a compatible rollback with the same claim and deletion logic. Re-run the planner from the deployed checkout, compare traffic by version, and verify only explicitly approved builds are serving. Never roll back to code that ignores claims.

Unique legacy URLs keep working. Multiple exact matches and retired links fail closed. New accounts must save their suggested or chosen username before sharing it. A rename or deletion retires the old link permanently, including when a duplicate user leaves. The claim stores a digest of the public link and drops its owner on retirement. Someone who guesses the old name could still recognize the digest. Reserve service names and review static routes whenever routing changes. The account owner can retry an interrupted deletion.

## Successful activity and mail

Keep the existing 5xx and final notification failure policies and privacy exclusions. The existing ephemeral IP and message filter stays local. Datastore shares fixed UTC hourly limits across workers. Each inbox can accept 60 messages and reserve 5 notifications. The site can accept 500 and reserve 100. When only mail is limited, new feedback stays in the inbox and the last individual notification reminds the recipient to check it. Suppression still returns the usual success page. A reservation includes any provider retries. Delivery acceptance means SendGrid accepted the message.

Each worker emits `admonymous_activity` totals for a five-minute interval on the next counted event. A restart may drop an unfinished interval. See `helpers/activity.py` for fixed labels and warning thresholds. Shared warnings fire on the 15th accepted message to an inbox, the 50th site-wide message and the 80th mail reservation in an hour. They omit the recipient. Only counts and fixed outcomes belong in the dashboard. Restrict access, use short retention, and keep private request logs excluded.

Attach the [log policy](https://docs.cloud.google.com/logging/docs/alerting/log-based-alerts) to a verified operator channel once. Confirm the marker is included in application logs and test notification delivery in a staging project before creating the production policy. Use the channel resource name for that project.

```sh
gcloud monitoring policies create --project="$PROJECT" \
  --policy-from-file=ad_hoc_scripts/activity_policy.json \
  --notification-channels="$CHANNEL"
```

Check successful submissions, mail reservations, provider acceptance, suppressions and failures together. Review threshold warnings and tune them to real volume. Investigate traffic on any other serving version outside a rollout. Notification settings live outside Git.

## Local checks

Use Python 3.12 and the locked requirements. From the repository root, `python -m unittest discover -s tests` mocks secrets and mail. To include transaction and concurrency cases, start a disposable Datastore emulator in testing mode on loopback. Use a dedicated emulator with no real data.

```sh
cloud_datastore_emulator start --testing --firestore_in_datastore_mode --host=127.0.0.1 --port=18743
# Second terminal
DATASTORE_EMULATOR_HOST=127.0.0.1:18743 python -m unittest discover -s tests
```
