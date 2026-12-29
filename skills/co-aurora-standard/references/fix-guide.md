# Fix guide: Aurora I/O-Optimized to Aurora Standard

`scripts/fix.py` applies the change a saved CloudFix Agent API answer recommends for an Aurora cluster: its storage configuration switches from Aurora I/O-Optimized (`aurora-iopt1`) to Aurora Standard (`aurora`), applied immediately. It is the change CloudFix's own Aurora Standard fixer makes, made more safely for a person who runs it alone. This guide lists every AWS CLI command it runs, in order, so you can read what it will do before anything runs, or follow it by hand without Python.

## When to use the fixer

Use it after the Agent API answered `recommended` for a cluster and the person responsible for the account wants the change made now. The finding is the restored response of the run (`<run>/response-RdsRetypeAuroraStandard-<n>.json`, which `collect.py restore` writes: an assessment v1 document with `run.mode` `api` and the real identifiers). The answer under `<run>/answers/` holds aliases in place of the identifiers, and the fixer refuses it. The agent runs `fix.py plan` (reads only), shows the person `plan.md`, and runs `fix.py apply` only after the person approves that plan in the chat. `apply` and `cleanup` of one plan hold a lock (`execution.json.lock` beside the plan): a second run of the same plan while one is running is refused, and sends nothing. Two different plans are not locked against each other, so run one fixer at a time per cluster.

The fixer needs Python 3.9 or later and AWS CLI v2, 2.11.20 or later (the first release that knows Aurora I/O-Optimized; AWS CLI v1 from 1.27.132 also works); AWS CloudShell has both. `plan` and `apply` read `aws --version` only when an answer has no `StorageType`, and record what it printed as `aws_cli_version` (in `plan.json`, or in `execution.json` for a cluster found already on Aurora Standard). `apply` and `cleanup` also need the file lock of macOS and Linux (`fcntl`); on Windows they refuse to run. It uses the person's own AWS credentials and sends nothing to CloudFix.

## What the fixer does

1. `plan --assessment <response.json> --cluster-id <id> --out <new dir>` checks the account, the Region and each cluster live, reads the member instances' classes, and writes `plan.json` and `plan.md`: what changes, whether the switch restarts the engine, the 30-day limit on switching back, the estimate and when the finding was made, the writes AWS cannot dry-run, and the commands below filled in. It prints the plan's SHA-256. If a read gets no answer (a throttle, a server error), `plan` writes nothing and exits 3: run the same command again later; the same `--out` folder is still empty, so it can be used again.
2. `apply --plan <dir>/plan.json --approve <SHA-256> --approval-text-file - <<'CLOUDFIX_APPROVAL_END'`, followed by the person's words and a line `CLOUDFIX_APPROVAL_END`, checks that the plan is the one approved and not older than 24 hours, checks the cluster again, saves the previous storage type as the recovery record (`recovery-<cluster-id>.json` beside `execution.json`, with any character other than letters, digits, `.`, `_` and `-` written as `_`), tags the cluster, sends the switch, and waits until the cluster is `available` and no longer I/O-Optimized. It records each step in `execution.json` before going on, so running `apply` again continues where it stopped without repeating a write. Exit 3 means "still in progress, run it again". The quoted heredoc passes the person's words to the fixer unchanged; inside `"..."` the shell would expand `$` and backticks in them.
3. `status` reports, from AWS and `execution.json` only, where the run is and what to do next. A verified cluster is `done` only while AWS shows it on Aurora Standard: a live read that fails exits 3 (or 1 when the error will not clear), and a cluster AWS shows gone or back on `aurora-iopt1` exits 1 with the reason. If the account check itself gets a throttle or a server error, `apply` and `status` change and read nothing, exit 3 and list the clusters as `execution.json` records them.
4. `cleanup` changes nothing: the recovery point is the recorded storage type, and there is nothing in AWS to delete.

## What a run by hand loses

Following the commands below by hand makes the same change, but it keeps no progress record and no approval is matched to a plan. Before each write, run the checks yourself: the account (step 1) and the cluster (step 2). After a timeout or an answer you did not see, look before you send anything again: step 6 shows whether the switch was accepted.

## Refusals

The fixer changes nothing, and the finding stays a proposal, when:

- the credentials are for another account than the finding's, or the finding's Region is outside the answer's scope;
- the answer did not recommend the cluster, or its target storage type is not `aurora`;
- the cluster no longer exists, is not Aurora MySQL or PostgreSQL, is not on `aurora-iopt1`, or is not `available`;
- the cluster is an Aurora PostgreSQL Limitless Database (`ClusterScalabilityType` `limitless`), which supports only I/O-Optimized storage;
- the cluster has a deferred change pending other than the storage type (`PendingModifiedValues`, such as an engine version upgrade waiting for the maintenance window): the switch is applied immediately, and AWS then applies every deferred change with it, which can mean downtime. Apply or cancel that change first;
- the cluster is on Aurora Standard with a switch to `aurora-iopt1` pending (`PendingModifiedValues.StorageType`): it is not reported as already done, and the fixer does not cancel the pending switch;
- AWS's answer names no `StorageType` and the AWS CLI is older than 2.11.20 (or 1.27.132 for v1), or its version cannot be read: AWS omits the field for Aurora Standard, but an AWS CLI that predates Aurora I/O-Optimized may drop it for an I/O-Optimized cluster too, so the fixer treats the storage type as unknown and changes nothing. Update the AWS CLI and plan again;
- the member instances read do not match the cluster's members, so whether the switch restarts the engine is unknown;
- it carries the `cloudfix:dontFixIt` tag, whatever its value. The Agent API assesses such a cluster like any other; the fixer refuses it.

After approval, `apply` stops (`stopped`) if the cluster differs in any way from what the plan recorded (apart from the fixer's own `cloudfix-ai:*` tags), and plans nothing on its own: plan again. A cluster whose `StorageType` is `aurora`, or absent on a current AWS CLI, is already on Aurora Standard: it is reported done, with no write, unless a switch to `aurora-iopt1` is pending (refused, see above). A switch to `aurora` already pending in `PendingModifiedValues` (sent without `--apply-immediately`, so it waits for the maintenance window) does not stop the fixer: it sends its own switch, applied immediately.

## Recovery

- Until the switch is sent, the cluster's storage is unchanged; only the tags were added.
- The cluster's data is untouched by the switch either way.
- To go back, switch to I/O-Optimized again: `aws rds modify-db-cluster --db-cluster-identifier <cluster-id> --storage-type aurora-iopt1 --apply-immediately --region <region>`. AWS allows a switch to I/O-Optimized only once every 30 days, so going back may have to wait, and on a class with local NVMe storage it restarts the engine again.
- `plan.md` gives the cluster's `IOOptimizedNextAllowedModificationTime` when AWS names one: the earliest time it may switch back to I/O-Optimized.
- On a member class with local NVMe storage (a `d` in its family, such as `db.r6gd`), the switch itself restarts the engine, a brief outage. The plan names such members; AWS states no downtime for the other classes.
- A lost answer is reconciled from AWS: a switch shows as `modifying`, a pending `StorageType`, or the cluster already on Standard. If AWS shows none of these after a few minutes, the cluster is `failed`: nothing changed, plan again. The same holds when AWS accepted the switch but the cluster shows no change 5 minutes later. A cluster that shows the switch but has not reached Aurora Standard and `available` 1 hour after it was sent (stopped, or stuck in another state) makes `apply` exit 1 with the cluster's status, not 3: the state stays `modification_submitted`; check the cluster in AWS, then run `apply` again: each run reads the cluster once and verifies it when it is on Aurora Standard and `available`.
- AWS refusing a write (a permission, a busy cluster, member instance or global cluster, a throttle) changes nothing: `apply` sends it again on the next run, after the checks. A busy cluster (`InvalidDBClusterStateFault`, `InvalidDBInstanceStateFault`, `InvalidGlobalClusterStateFault`) or a throttle exits 3, "run it again later", for up to 6 hours in one state; after that it exits 1 with the reason, for the person to look. A denied permission exits 1 until it is granted.
- A failed read changes nothing. An answer without the cluster (and without `DBClusterNotFoundFault`) is a failed read (`EmptyAnswer`), never "the cluster is gone"; so is an answer without `TagList`, never "no tags". A throttle, a server error or no answer exits 3: run it again. Any other error (a denial, a parameter AWS or the CLI rejects, missing credentials) gives the same answer on every run, so `apply` exits 1 with the reason: read it before running anything again. The same holds for a write the AWS CLI did not send.
- Until a first write has reached AWS, the plan's 24 hours still apply; after them, plan again. A cluster of a started plan with no write of its own that may have reached AWS when the 24 hours end gets none: it moves to `stopped`, and needs a new plan. The tag is not the change: a cluster that is `tagged` but not yet switched when the 24 hours end gets no switch either. It moves to `stopped` with its storage unchanged (only the `cloudfix-ai:*` tags were added); plan again.

## Differences from CloudFix's hosted Aurora Standard fixer

- The finding is a saved Agent API answer, and the cluster's ARN is read live from its identifier.
- Before the first write it checks the account and Region, the engine, the storage type, the status, the refusal tag and any difference from the plan, and it saves the previous storage type as a recovery record; the hosted fixer sends the switch without a check and keeps no record.
- Each write is sent once and reconciled from AWS after a lost answer.
- Its tags are `cloudfix-ai:*`, so hosted CloudFix does not count the change as its own.

## Permissions

`rds:DescribeDBClusters` and `rds:DescribeDBInstances` to read; `rds:AddTagsToResource` and `rds:ModifyDBCluster` to apply. `sts:GetCallerIdentity` needs none. AWS has no dry run for RDS writes, so a missing permission shows only when its write is sent; `plan.md` lists these writes. A refused tag write stops the run before the switch, and nothing else changes.

<!-- begin: generated by scripts/fix.py guide -->
## Commands

Placeholders: `<region>` the finding's region; `<cluster-id>` the Aurora DB cluster identifier; `<cluster-arn>` the cluster's `DBClusterArn`, as step 2 shows it; `<plan-id>` the plan's ID (`plan_id` in `plan.json`); `<execution-date>` the UTC date the change starts, as YYYY-MM-DD.
Add `--profile <profile>` to each command when you use a named AWS CLI profile.

### 1. Check the account

Runs: plan, apply, status.

```sh
aws sts get-caller-identity --region <region>
```

- Check: `Account` is the account the finding is for; otherwise stop, the credentials point at another account.
- Permission: none (`sts:GetCallerIdentity` needs no permission)

### 2. Check the cluster

Runs: plan, and apply before each write.

```sh
aws rds describe-db-clusters --db-cluster-identifier <cluster-id> --region <region>
```

- Check: the cluster exists; `Engine` is `aurora-mysql` or `aurora-postgresql`; `ClusterScalabilityType` is absent or `standard` (an Aurora PostgreSQL Limitless Database supports only I/O-Optimized); `StorageType` is `aurora-iopt1`; `Status` is `available`; `PendingModifiedValues` holds nothing but `StorageType` (`--apply-immediately` would also apply any other deferred change now); no `cloudfix:dontFixIt` tag in `TagList`, whatever its value (an answer without `TagList` is a failed read). Before the first write, nothing differs from what the plan recorded. A cluster whose `StorageType` is `aurora`, or absent, is already on Aurora Standard (AWS omits the field for it): change nothing. If its `PendingModifiedValues.StorageType` is `aurora-iopt1`, the fixer refuses it instead of reporting it done. An absent `StorageType` counts so only from AWS CLI 2.11.20 or 1.27.132 on; an older AWS CLI may drop it for an I/O-Optimized cluster too, so the fixer refuses it as unknown.
- Permission: `rds:DescribeDBClusters`
- If it fails: `DBClusterNotFoundFault`: the cluster is gone; nothing to change.

### 3. Read the member instances

Runs: plan.

```sh
aws rds describe-db-instances --filters '[{"Name":"db-cluster-id","Values":["<cluster-id>"]}]' --region <region>
```

- Check: note each member's `DBInstanceClass`. A class with local NVMe storage (a `d` in its family, such as `db.r6gd` or `db.x2iedn`) restarts the engine during the switch, a brief outage; AWS states no downtime for the other classes.
- Permission: `rds:DescribeDBInstances`

### 4. Tag the cluster

Runs: apply, first.

```sh
aws rds add-tags-to-resource --resource-name <cluster-arn> --tags '[{"Key":"cloudfix-ai:fixer","Value":"aurora-standard"},{"Key":"cloudfix-ai:originalResourceId","Value":"<cluster-id>"},{"Key":"cloudfix-ai:planId","Value":"<plan-id>"},{"Key":"cloudfix-ai:executionDate","Value":"<execution-date>"}]' --region <region>
```

- Check: it answers without an error; the cluster carries the four `cloudfix-ai:*` tags.
- Permission: `rds:AddTagsToResource`
- If it fails: nothing on the cluster's storage has changed. Sending it again is safe.

### 5. Switch the cluster to Aurora Standard

Runs: apply, after step 2 passes again.

```sh
aws rds modify-db-cluster --db-cluster-identifier <cluster-id> --storage-type aurora --apply-immediately --region <region>
```

- Check: it answers with the `DBCluster`. Switching back to I/O-Optimized is allowed only once every 30 days.
- Permission: `rds:ModifyDBCluster`
- If it fails: `InvalidDBClusterStateFault`: the cluster is busy and nothing changed; run it again once it is `available`. A lost answer: do not send it again; step 6 shows whether AWS accepted it.

### 6. Wait for Aurora Standard

Runs: apply, every 15 seconds.

```sh
aws rds describe-db-clusters --db-cluster-identifier <cluster-id> --region <region>
```

- Check: wait until `Status` is `available` and `StorageType` is no longer `aurora-iopt1` (AWS omits `StorageType` for Aurora Standard). For a few seconds after the switch the cluster can still show `available` with the change pending in `PendingModifiedValues`: keep waiting. After a lost answer, no change and nothing pending after a few minutes means AWS did not accept it: plan again.
- Permission: `rds:DescribeDBClusters`

## States and recovery

| State | What it means | What to do |
| --- | --- | --- |
| `planned` | Approved, nothing sent yet; or AWS refused the first write, so nothing changed. | Run `apply` again. |
| `tagged` | The cluster carries the `cloudfix-ai:*` tags; its storage is unchanged. | Run `apply` again: it checks the cluster and switches it. |
| `modification_submitted` | The switch to Aurora Standard was sent. | Run `apply` again: it waits until the cluster is available on Aurora Standard. |
| `verified` | The cluster is on Aurora Standard. The recovery point is the previous storage type, `aurora-iopt1`, in the recovery record. | Nothing to clean up. To go back: `aws rds modify-db-cluster --db-cluster-identifier <cluster-id> --storage-type aurora-iopt1 --apply-immediately --region <region>`, allowed only once every 30 days; on a class with local NVMe storage it restarts the engine. |
| `failed` | A write's answer was lost and AWS shows no sign of it, AWS shows no switch some minutes after accepting it, or the cluster no longer exists. Read `reason`. | Run `status`, then plan again. Nothing is sent again from this record. |
| `stopped` | The cluster changed since the plan, or the plan expired before the switch was sent for it (only the tags may have been), so nothing more was sent. | Run `status`, then plan again. |
<!-- end: generated -->
