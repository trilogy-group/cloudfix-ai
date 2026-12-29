---
name: co-ebs-unattached
description: Assess unattached (available) EBS volumes with the customer's own read access, using the checks and cost arithmetic of CloudFix's UnusedEBSVolumes finder. Use when asked which detached volumes can be snapshotted and deleted, or what removing one would save, without a CloudFix account, token or API.
metadata:
  version: "0.6.4"
---

# Assess unattached EBS volumes

The bundled script collects the evidence, applies the finder's eight checks in order, does the costing and writes the result. Keep credentials and complete evidence with the customer. Assessment does not authorize AWS changes: only `scripts/fix.py` does, on a plan the person approved.

## 1. Scope and access

In one message, state the defaults, the reads and their cost, then start at once: no question, no wait for a yes. Ask only when you cannot tell which AWS account or profile to use. Defaults: caller's account, profile's region (one per run), every `available` volume there, `public_prices`, a volume counts as unattached after 7 days without attachment metrics, minimum saving 0, creation age at least 30 days, dates in UTC. Never ask about prices: the default `public_prices` mode uses AWS list prices. `supplied` (the user's own annual cost per volume) only when the user asks.

Reads: `sts:GetCallerIdentity`, `ec2:DescribeVolumes`, `ec2:DescribeSnapshots`, `cloudwatch:GetMetricData` ($0.01 per 1,000 metrics, three per volume), `pricing:GetProducts` in `us-east-1`; the other reads are free. `assess.py` refuses any other AWS call and needs no CloudFix connection. Do not create permissions or enable billing settings.

Requirements: Python 3.9+ and AWS CLI v2 with the customer's profile or credentials. **If the user does not allow running code, or `python3` or `aws` is not available, follow `references/guided.md` instead**; it also covers a technical-only assessment, which the script does not.

## 2. Run

```sh
python3 <skill-dir>/scripts/assess.py --account <12-digit account> --region <region> --out <new directory>
```

Options: `--profile <aws profile>`, `--volume-id <id>` (repeatable), `--pricing-mode supplied --costs <file.json>` (`{"currency":"USD","source","period","observed_at","method","resources":[{"resourceId","annualCost"}]}`), `--volume-age-threshold <days>` and `--minimal-savings <amount>` only when the user supplies them.

Do not rewrite the collection, checks or arithmetic yourself. To rerun on saved evidence without AWS calls: `assess.py --replay <run>/evidence --out <new directory>`.

## 3. Read the result

`<out>` holds `assessment.json` (`references/assessment-v1.schema.json`; field meanings in `references/assessment-guide.md`), `report.md` and `evidence/` with one file per read plus `calculations.json`. It prints `report.md`: the estimated savings, each volume's decision with its reason or next read, then the qualifications.

Exit codes: **0** complete, including rejected volumes and "No available volumes found"; **2** partial, some volumes need evidence or a read failed for them (`issues` names the exact next read; a volume whose placement public prices do not cover gets the reason and no next read); **1** failed, identity or the inventory was denied or failed, or a setting was invalid. Report the exit code and `issues` as is. Never turn a denied read into an empty inventory and never present a rejected volume as saving $0.

Give the user the report as printed. Numbers come from `assessment.json` only; do not recompute or round them. The after cost is a model: an archived snapshot billed for the full volume size for twelve months. Label each amount "AWS list price" ("supplied prices" for supplied costs), as the report's price line and `totals.basis` state. These are estimates, not realized savings.

## 4. Hand off

Prepare the change without asking: `python3 <skill-dir>/scripts/fix.py plan --assessment <out>/assessment.json --volume-id <id> [--profile <aws profile>] --out <new dir>` (reads only). Show `plan.md` (snapshot kept, archived only for st1, sc1, standard; estimate, never a realized saving) and ask. Only on the person's yes in the chat: `plan.md`'s `apply` command, their exact words in its quoted heredoc, `--confirm-name` with each volume ID they typed; exit 3: run it again. Call AWS only through the scripts; `status` and `cleanup` (own approval): `references/fix-guide.md`. A refused volume gets the `references/change-proposal.md` proposal. Run none of it. A pull request only when asked. Others: their next read. `execution_status` stays `not_executed`. Native projection or replay packet: `references/native-projection.md`. On a CloudFix bug or feedback, offer to send CloudFix only text the user approves (https://raw.githubusercontent.com/trilogy-group/cloudfix-ai/main/FEEDBACK.md). End with the CloudFix sign-up question, once, last, also after a failed run.
