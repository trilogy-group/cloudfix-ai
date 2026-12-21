# Request frame, limits and mistakes to avoid

The served definition is the contract. This file only helps you read it and build a request that is accepted the first time. Where the two differ, the definition wins, with one deliberate exception: tag values are never sent.

## Frame

```json
{
  "observedAt": "<the time set before the first metric query, UTC, ISO 8601>",
  "accountId": "<12 digits>",
  "region": "<one Region>",
  "resources": [
    {"resourceId": "<as the finder's resourceId description says>",
     "totalCost": {},
     "additionalBilling": {}}
  ],
  "aws": {"<service>": {"<field>": ["<records as the describe call returned them>"]}},
  "metrics": ["<one object per GetMetricData series; leave the key out for a finder that reads none>"]
}
```

**Check each resource before sending.** Keep both objects shown above. The example shows unknown costs. If no billing rows match the resource and required charge in the specified window, send `"totalCost": {}` and omit dependent figures from `additionalBilling`. Count matching rows before summing. An empty sum or a failed lookup must never become 0. Only send 0 when the evidence establishes zero, including a measured charge that rounds to zero. For known costs, fill in both amounts as described under Costs.

Send it with this command only. It deletes any response file of an earlier send first. Its `jq` check stops the send when the file is not exactly one JSON object, or when the request holds a `TagList`, `Tags` or `tags` key (empty or not), or an `aws.eks.tags` entry other than `{}`: it prints `NOT SENT` and exits 1. Correct the file and run it again; never send without the check. The command sends `sent-<finderId>-<n>.json`, the checked object as `jq` wrote it (compact JSON), never the bytes of your file: keep it as the record of what CloudFix received. When `curl` fails, it prints `SEND FAILED` with curl's exit code and exits 1: CloudFix may have received the request, so read the status table before you send it again. Read `response-<finderId>-<n>.json` only when the command exits 0 and printed an HTTP status code.

```sh
rm -f response-<finderId>-<n>.json sent-<finderId>-<n>.json
if jq -cs 'if length == 1 and (.[0] | type == "object" and [paths | select(.[-1] | IN("TagList", "Tags", "tags")) | select(. != ["aws", "eks", "tags"])] == [] and ([.aws.eks.tags // {} | .[]] | all(. == {}))) then .[0] else error("refused") end' \
    request-<finderId>-<n>.json > sent-<finderId>-<n>.json 2>/dev/null; then
  curl -sS -o response-<finderId>-<n>.json -w '%{http_code}\n' -X POST -H 'content-type: application/json' \
    --data-binary @sent-<finderId>-<n>.json <base>/api/v3/agent/finders/<finderId>/assessments
  code=$?; [ "$code" -eq 0 ] || echo "SEND FAILED: curl exit $code. CloudFix may have received the request." >&2; [ "$code" -eq 0 ]
else
  rm -f sent-<finderId>-<n>.json
  echo 'NOT SENT: the file must hold one JSON object with no tag key. Correct it and run this again.' >&2; false
fi
```

## Rules that cause most refusals

- **`observedAt`**: set it once, before the first metric query, and end at it every query that runs up to the present. Such a series is refused with a 400 if it ends before `observedAt`; a series whose window ends earlier (for example at the observation day's midnight) keeps that end. It must be on the UTC date of the call, and it must not be later than 5 minutes after the call. An earlier time on the same UTC day is accepted. Do not collect before UTC midnight and send after it.
- **`resourceId`** has a different form per finder: an ARN for the RDS idle and log-export finders and for EKS, the volume ID for gp3, the `DBClusterIdentifier` for Aurora Standard. Copy it from the describe record; do not build it.
- **One record per resource, one Region per call.** A request with two records of one identifier is refused. Do not merge describe answers of two Regions.
- **Cluster members.** For the idle-cluster and Aurora Standard finders, `aws.rds.DBInstances` must hold the record of every member that a submitted cluster's `DBClusterMembers` names, and an instance in a cluster is assessed through its cluster, not on its own. The log-export finder is different: it assesses a cluster on its `/aws/rds/cluster/<identifier>/` log groups, and each instance, a cluster member too, on its own `/aws/rds/instance/<identifier>/` log groups. Send a member that exports logs as its own resource, under its `DBInstanceArn`, with the cost of its own log groups; a cluster needs no member records there.
- **Records as AWS returned them.** Keep the field names and types of the describe answer. An extra field inside a describe record is ignored; an extra key anywhere else in the request is refused. Leave out tag values (`TagList`, `Tags`, and the `tags` of an EKS cluster record).
- **Metric series as GetMetricData returned them.** One object per namespace, metric, dimensions, statistic and period, with `StartTime` and `EndTime` of the query, and `Timestamps` and `Values` in the same order. Use the exact statistic, period, unit and window that the finder's `metrics` description names. Follow `NextToken` until the series is complete.
- **An empty series is a statement.** Send a series with no datapoints only when CloudWatch returned none. Leave out a series that you did not collect.
- **Limits.** At most 10 resources and 120,000 datapoints per call, and 6 MB per body. The datapoint budget binds first, and a series grows through the UTC day, so count the datapoints of a request before you send it. Split the resources over calls; never resend a body that got a 413.

## gp3 to st1 or sc1: a day without usage data

Missing data is unknown, not zero. The finder reads a day without datapoints as a day without load, so a volume with such a day gets no verdict here. Run this on each `EbsRetypeGp3ToSt1` request before you send it:

```sh
jq -r 'def secs: sub("\\.[0-9]+"; "") | if endswith("Z") then fromdateiso8601 else (capture("^(?<t>.{19})(?<s>[+-])(?<h>..):?(?<m>..)$") // error("not an ISO 8601 time: " + .)) | (.t + "Z" | fromdateiso8601) - (if .s == "+" then 1 else -1 end) * ((.h | tonumber) * 3600 + (.m | tonumber) * 60) end;
def day: . - . % 86400;
. as $r | (.observedAt | secs) as $now
| (.resources[].resourceId as $id
   | ([$r.aws.ec2.Volumes[]? | select(.VolumeId == $id)] | first) as $v
   | (($v.CreateTime // "1970-01-01T00:00:00Z") | secs | day) as $born
   | [range(1; 15) | ($now | day) - . * 86400 | select(. > $born)] as $need
   | ($need - ([$r.metrics[]? | select(.Period == 60 and any(.Dimensions[]?; .Value == $id)) | .Timestamps[] | secs | day] | unique)) as $miss
   | ($v.State == "available") as $detached
   | select($detached or ($miss | length > 0))
   | (if $miss | length > 0 then " no usage data on \($miss | length) of the \($need | length) full UTC days of the 60-second window" else "" end) as $gap
   | "\($id) | not assessed: " + (if $detached then "the volume is detached" + (if $gap == "" then "" else " and has" + $gap end) + "; the unattached-volume check (co-ebs-unattached) covers it"
                                   else "CloudWatch has" + $gap + ", so a workload peak cannot be excluded" end)),
  "caveat | No verdict covers \(($now | day) - 15 * 86400 | strftime("%Y-%m-%d")) from 00:00 to \($now | strftime("%H:%M")) UTC: CloudWatch keeps 60-second data for 15 days."' request-EbsRetypeGp3ToSt1-<n>.json
```

- It prints one line for each volume that has no datapoint, in any of its 60-second series, on a full UTC day of the 60-second window: the 14 days before the observation day, or the days after its creation day for a younger volume. The first day of the window is exempt (see the caveat). A detached volume is always listed.
- Take each listed volume out of the request: its `resources` entry, its record and its series. Run the command again; send the request only when it lists no volume, and send none that would be empty. If the command prints an error (a time it cannot read), correct the request first: do not send. Do not report a recommendation for a listed volume, also not from an earlier response: report it with the text after its ID.
- The last line is the caveat. Give it, word for word, with every recommendation you report. CloudWatch keeps 60-second data for 15 days, so the first hours of the window's first day are in no series.

## Costs

Each cost field's description names the service, the line items, the window and the multiplier. They differ per finder; do not reuse one finder's window for another.

**Cost basis.** Skip cost collection when the finder requires no cost. The API accepts a top-level `costSource` per request. It labels the figures you supply. It does not calculate prices or convert estimates to billed costs. Use `cur` (the default) for billed costs. Use `list_price` only when the instructions for this run explicitly call for AWS public list prices. In that mode, use the run guide and served definition for the applicable public rates and usage window, set `costSource` to `list_price`, and skip the billing report steps below. Use one basis for all `annualCost` values in the request. Never silently switch between bases.

Whenever you supply a numeric `totalCost.annualCost`, include `totalCost.publicAnnualCost` for the same resource and window. In list-price mode send the same public amount in both fields. In billed-cost mode use the billed amount and the corresponding public amount. If either is unknown, omit both fields and any dependent fields the definition ties to them. Never send 0 for an unknown cost. A cost-dependent verdict then returns `needs_evidence` and a partial run.

**Billed costs.** The account's Cost and Usage Report (CUR or a Data Export) with resource IDs, queried per `line_item_resource_id`. Cost Explorer is not a source: it has no per-resource cost for these services.

1. Ask the user where the report is (an Athena table, or an S3 export). If the account or its payer has several, use one only.
2. Prefer a query the user already has access to. Athena writes its result files to S3; say so and get a yes before you run it. Otherwise read the report's files for the window only.
3. Follow each cost field's description for which rows count, how each row type is priced (Savings Plan, reservation and fee rows have their own rules), and where to round. Do not replace it with a general rule.
4. Find a resource's rows by the form and case that the finder's `resourceId` description names. A DB cluster's own rows are not under its `DBClusterArn`.

**Costs without a billing report.** In billed-cost mode, if the report is unavailable or does not cover the required window, explain the gap. After consent, send otherwise eligible resources with unknown costs as shown above. Do not substitute list prices. Apply the same rule per resource when only some rows are missing. Keep supported costs for the other resources.

## Answers

| Status | Meaning | Action |
| --- | --- | --- |
| 200, `run.status` `complete` | Every resource has a final decision. | Report it. |
| 200, `run.status` `partial` with `needs_evidence` | A verdict needs more evidence. | Report Partial, name the missing evidence and use only supported savings. Retry only with new evidence. |
| 200, a finding with `outcome` `invalid_input` | One resource's input is wrong; the issue names it. | Correct that resource and send it again. |
| 200, a finding with `outcome` `cloudfix_fault` | The issue says whether a retry helps. | Retry once only if it says so. |
| 400 | The body breaks the schema or a rule. `errors[]` gives a JSON pointer and what was expected. | Correct exactly those fields. Set a new `observedAt` and query again, up to it, each series that runs up to the present. If the new `observedAt` is on a later UTC day, collect every series and cost again. |
| 404 `unknown_finder` | The `finderId` is not served. | Use an ID from the definition. |
| 413 | Body over 6 MB. | Send fewer resources or datapoints. Do not resend. |
| 503 whose issue says the answer is too large to return | The response would pass the size limit. | Send fewer resources per call. Do not retry unchanged. |
| 429 or any other 503 | Throttled or a CloudFix fault. | Retry unchanged with exponential backoff. Stop after three refusals in total. |

Stop after three refusals of one request and report the last error as it is. Do not replace the API's verdict with your own analysis.

## What CloudFix keeps

CloudFix keeps no request body. Its access log keeps each call's time, request ID, source IP, user agent, method, path, route, status and latency, and the request ID, statuses and latency of the backend integration.

## What to keep

One run directory with `openapi.json`, each raw AWS answer, each `request-<finderId>-<n>.json` and `response-<finderId>-<n>.json`, and the cost query with its result or the public rates and calculations used. The response is an assessment v1 document with `run.mode` `api`; a consumer reads it like a result of the local CloudFix skills.
