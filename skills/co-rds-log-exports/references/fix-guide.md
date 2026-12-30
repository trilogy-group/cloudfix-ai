# Fix guide: stop RDS log exports to CloudWatch Logs

`scripts/fix.py` applies the change a saved CloudFix Agent API answer recommends for an RDS DB instance, an Aurora cluster or a Multi-AZ DB cluster: it turns off the export to CloudWatch Logs of the log types the finding names, and changes nothing else. The log groups and the logs already in them stay; only new logs stop. It is the change CloudFix's own fixer for this finding makes, made more safely for a person who runs it alone. This guide lists every AWS CLI command it runs, in order, so you can read what it will do before anything runs, or follow it by hand without Python.

## When to use the fixer

Use it after the Agent API answered `recommended` for an instance or cluster and the person responsible for the account wants the exports turned off now. The finding is the saved response (`response-RdsDisableCloudWatchLogExport-<n>.json`, an assessment v1 document with `run.mode` `api`). The agent runs `fix.py plan` (reads only), shows the person `plan.md`, and runs `fix.py apply` only after the person approves that plan in the chat. Run one fixer at a time per database.

The fixer needs Python 3.9 or later and AWS CLI v2; AWS CloudShell has both. `apply` and `cleanup` also need the file lock of macOS and Linux (`fcntl`); on Windows they refuse to run. It uses the person's own AWS credentials and sends nothing to CloudFix.

## What the fixer does

1. `plan --assessment <response.json> --database-arn <ARN> --out <new dir>` checks the account, the Region and each database live, and writes `plan.json` and `plan.md`: which log types stop, that the log groups stay, the estimate and when the finding was made, the writes AWS cannot dry-run, and the commands below filled in. It prints the plan's SHA-256. Repeat `--database-arn` for each finding.
2. `apply --plan <dir>/plan.json --approve <SHA-256> --approval-text-file - <<'CLOUDFIX_APPROVAL_END'`, followed by the person's words and a line `CLOUDFIX_APPROVAL_END`, checks that the plan is the one approved and not older than 24 hours, checks the database again, saves the exported log types as the recovery record (`recovery-<ARN>-<hash>.json` beside `execution.json`, with any character other than letters, digits, `.`, `_` and `-` written as `_`), tags the database, sends the change, and waits until the database is `available` and no longer exports those types. It records each step in `execution.json` before going on, so running `apply` again continues where it stopped without repeating a write. Exit 3 means "still in progress, run it again". The quoted heredoc passes the person's words to the fixer unchanged; inside `"..."` the shell would expand `$` and backticks in them. If a line of their words is exactly the end word, the words would end there: choose another end word, on both lines.
3. `status` reports, from AWS and `execution.json` only, where the run is and what to do next.
4. `cleanup` changes nothing: the recovery point is the recorded list of log types, and there is nothing in AWS to delete.

## What a run by hand loses

Following the commands below by hand makes the same change, but it keeps no progress record and no approval is matched to a plan. Before each write, run the checks yourself: the account (step 1) and the instance or cluster (step 2 or 3). After a timeout or an answer you did not see, look before you send anything again: step 7 or 8 shows whether the change was accepted.

## Refusals

The fixer changes nothing, and the finding stays a proposal, when:

- the credentials are for another account than the finding's, or the finding's Region is outside the answer's scope;
- the answer did not recommend the database, or names no log types to disable;
- the database no longer exists, is not `available`, or has a pending modification (at plan time; once approved, `apply` sends nothing and checks again every 15 seconds within `--wait`, and it hands the database to the person after 6 hours of it staying busy, if `apply` is run at least once an hour: a gap of more than an hour between two checks starts the 6 hours again);
- AWS's answer leaves out `TagList` or the database's resource ID (an AWS CLI too old to know the field drops it), so a refusal tag, or a database deleted and created again under the same name, could not be seen;
- it exports other log types than the finding names (more, fewer or different ones): run the assessment again;
- the instance belongs to a cluster (its exports are the cluster's), or the cluster is not Aurora MySQL, Aurora PostgreSQL or a Multi-AZ DB cluster;
- it carries the `cloudfix:dontFixIt` tag, whatever its value, or a tag that shows infrastructure code manages it (a key starting `aws:cloudformation:` or `pulumi:`, a `terraform` key, or a `managedby`, `managed-by` or `managed_by` key naming Terraform, OpenTofu, Pulumi, CloudFormation, CDK, Crossplane, Kubernetes or Ansible; keys in any case): change the exports in that code instead, or the next deployment turns them back on. The Agent API assesses such a database like any other; the fixer refuses it.

After approval, `apply` stops (`stopped`) if the database differs in any way from what the plan recorded (apart from the fixer's own `cloudfix-ai:*` tags), and plans nothing on its own: plan again. A database that is `available`, has nothing pending and exports no log type is reported done, with no write. While AWS configures exports it leaves the field out and shows `configuring-log-exports`; that is not done.

## Recovery

- AWS applies an export change at once, with no reboot and no downtime.
- Until the change is sent, the exports are unchanged; at most the tags were added.
- The log groups (`/aws/rds/instance/<identifier>/<log type>` or `/aws/rds/cluster/<identifier>/<log type>`) and their logs are never deleted. They keep their retention setting; delete them yourself only once you no longer need the logs.
- To turn the same exports back on, run the `restore` command in the recovery record: `aws rds modify-db-instance --db-instance-identifier <instance-id> --cloudwatch-logs-export-configuration '{"EnableLogTypes":[...]}' --region <region>` (or `modify-db-cluster --db-cluster-identifier <cluster-id> ... --apply-immediately` for a cluster, as the hosted rollback document sends it), with the recorded types. The recorded command also ends in `--profile <profile>` when `plan` or `apply` used a named AWS CLI profile. New logs go to the same log groups again.
- A lost answer is reconciled from AWS: a change shows as any status other than `available` (AWS shows `configuring-log-exports` for about a minute), a pending `LogTypesToDisable`, or the types no longer exported. If AWS shows none of these after 5 minutes (30 for a cluster, which can show nothing while AWS applies the change), the database is `failed`: run `status` before planning again. A change AWS answered is given 30 minutes. If AWS then shows the database `available`, still exporting all of those types and with nothing pending, the change did not take: the database is `failed` and this plan sends nothing more; run `status`, then plan again. If the database is instead busy, has a change pending or exports only some of the types, `apply` hands it to the person and the record stays open: check it in AWS, then run `apply` again.
- AWS refusing a write (a permission, a busy database) changes nothing: `apply` sends it again on the next run, after the checks.
- The tag is not the change: a database that is `tagged` when the plan's 24 hours end gets no export change. It moves to `stopped`, with at most the `cloudfix-ai:*` tags added; plan again. A change that may already have reached AWS (`modification_submitted`, or a run that ended while it was being sent) is still followed to its end after the 24 hours.

## Differences from CloudFix's hosted fixer

- The finding is a saved Agent API answer; the kind (instance or cluster) comes from the finding's ARN and identifier.
- The same refusals, checked before each write rather than once, and the same change: tag first, then `ModifyDBInstance` with `DisableLogTypes` (no `ApplyImmediately`: AWS applies an instance's export change at once) or `ModifyDBCluster` with `DisableLogTypes` and `ApplyImmediately`, then wait until the types are no longer exported. The hosted fixer gives up after 30 minutes without converging; so does `apply`: the database is `failed` if AWS shows it `available`, still exporting all of those types and with nothing pending; if it is instead busy, has a change pending or exports only some of the types, it is handed to the person with the record still open.
- Its tags are `cloudfix-ai:*` (with `cloudfix-ai:disabledLogTypes` where the hosted fixer writes `cloudfix:disabledLogTypes`), so hosted CloudFix does not count the change as its own. The disabled types are also saved locally, in the recovery record, before the first write. The tag and the record name only the types this change turns off; the hosted fixer's tag also keeps the types an earlier fix turned off that are still off. Keep the recovery record of each run.
- When its change fails, the hosted fixer sets its tags back to what they were. This fixer leaves the `cloudfix-ai:*` tags on the database: `apply` continues from them after a refused write, and a new plan writes them again. If you do not plan again after `failed` or `stopped`, remove them yourself.
- Each write is sent once and reconciled from AWS after a lost answer, and the approval is matched to the plan's SHA-256.
- It refuses more than the hosted fixer: a cluster whose engine is not Aurora MySQL, Aurora PostgreSQL or a Multi-AZ DB cluster, a `cloudfix:dontFixIt` tag that is empty or written in another case (the hosted fixer reads that exact key, with a value), and an AWS answer without `TagList` or the database's resource ID; and it stops a database deleted and created again under the same name.
- Turning the exports back on is the recovery record's command, run by the person; the hosted fixer has a rollback document for the same change. That document first checks that the database is `available` with nothing pending, and removes its `cloudfix:disabledLogTypes` tag once the exports are back. The command does neither: run it on a database in that state, and remove the `cloudfix-ai:*` tags yourself if you no longer need them.

## Permissions

`rds:DescribeDBInstances` and `rds:DescribeDBClusters` to read; `rds:AddTagsToResource`, and `rds:ModifyDBInstance` or `rds:ModifyDBCluster`, to apply. On `ModifyDBInstance`, RDS also calls `ec2:DescribeVpcs` with the same credentials, so the hosted fixer declares it too. `sts:GetCallerIdentity` needs none. No CloudWatch Logs permission is used. AWS has no dry run for RDS writes, so a missing permission shows only when its write is sent; `plan.md` lists these writes. A refused tag write stops only that database, before its change; `apply` goes on with the plan's other databases. If tags are missing once the exports are off, `apply` writes them again: a refusal there leaves the exports off, and the next `apply` sends the tags again.

<!-- begin: generated by scripts/fix.py guide -->
## Commands

Placeholders: `<region>` the finding's region; `<database-arn>` the finding's instance or cluster ARN; `<instance-id>` the DB instance identifier; `<cluster-id>` the DB cluster identifier; `<log-types>` the log types the finding names, as a JSON list such as `["error","slowquery"]` (replace the quoted placeholder whole); `<log-types-tag>` the same log types, sorted and separated by spaces, such as `error slowquery`; `<plan-id>` the plan's ID (`plan_id` in `plan.json`); `<execution-date>` the UTC date the change starts, as YYYY-MM-DD.
Add `--profile <profile>` to each command when you use a named AWS CLI profile.

### 1. Check the account

Runs: plan, apply, status.

```sh
aws sts get-caller-identity --region <region>
```

- Check: `Account` is the account the finding is for; otherwise stop, the credentials point at another account.
- Permission: none (`sts:GetCallerIdentity` needs no permission)

### 2. Check the instance

Runs: an instance finding: plan, and apply before each write.

```sh
aws rds describe-db-instances --db-instance-identifier <instance-id> --region <region>
```

- Check: the instance exists with `DBInstanceArn` `<database-arn>` and the `DbiResourceId` the plan recorded; it belongs to no cluster (`DBClusterIdentifier` absent: a cluster member's exports are the cluster's); `TagList` is present and holds no `cloudfix:dontFixIt` tag, whatever its value, and no tag of infrastructure code (a key starting `aws:cloudformation:` or `pulumi:`, a `terraform` key, or a `managedby`, `managed-by` or `managed_by` key naming a tool, keys in any case); `DBInstanceStatus` is `available` and `PendingModifiedValues` is empty (otherwise nothing is sent and apply checks again); `EnabledCloudwatchLogsExports` holds exactly the log types the finding names. Before each write, nothing differs from what the plan recorded. An instance that is `available`, has nothing pending and exports no log type is done: change nothing.
- Permission: `rds:DescribeDBInstances`
- If it fails: `DBInstanceNotFound`: the instance is gone; nothing to change.

### 3. Check the cluster

Runs: a cluster finding: plan, and apply before each write.

```sh
aws rds describe-db-clusters --db-cluster-identifier <cluster-id> --region <region>
```

- Check: the cluster exists with `DBClusterArn` `<database-arn>` and the `DbClusterResourceId` the plan recorded; `Engine` is `aurora-mysql` or `aurora-postgresql` (Aurora) or `mysql` or `postgres` (a Multi-AZ DB cluster); `TagList` is present and holds no `cloudfix:dontFixIt` tag and no tag of infrastructure code; `Status` is `available` and `PendingModifiedValues` is empty (otherwise nothing is sent and apply checks again); `EnabledCloudwatchLogsExports` holds exactly the log types the finding names. Before each write, nothing differs from what the plan recorded. A cluster that is `available`, has nothing pending and exports no log type is done: change nothing.
- Permission: `rds:DescribeDBClusters`
- If it fails: `DBClusterNotFoundFault`: the cluster is gone; nothing to change.

### 4. Tag the database

Runs: apply, first; and again once the exports are off, if tags are missing.

```sh
aws rds add-tags-to-resource --resource-name <database-arn> --tags '[{"Key":"cloudfix-ai:fixer","Value":"rds-log-exports"},{"Key":"cloudfix-ai:originalResourceId","Value":"<database-arn>"},{"Key":"cloudfix-ai:planId","Value":"<plan-id>"},{"Key":"cloudfix-ai:executionDate","Value":"<execution-date>"},{"Key":"cloudfix-ai:disabledLogTypes","Value":"<log-types-tag>"}]' --region <region>
```

- Check: it answers without an error; the database carries the five `cloudfix-ai:*` tags, `cloudfix-ai:disabledLogTypes` naming the types this change turns off.
- Permission: `rds:AddTagsToResource`
- If it fails: when it is sent first, nothing on the database's exports has changed; when it is sent again at the end, the exports are already off and only the tags are missing. Sending it again is safe either way.

### 5. Stop the instance's log exports

Runs: apply, after step 2 passes again.

```sh
aws rds modify-db-instance --db-instance-identifier <instance-id> --cloudwatch-logs-export-configuration '{"DisableLogTypes":"<log-types>"}' --region <region>
```

- Check: it answers with the `DBInstance`. AWS applies an export change at once, with no reboot. The log groups and the logs already in them stay.
- Permission: `rds:ModifyDBInstance`, and `ec2:DescribeVpcs`, which RDS calls with the same credentials
- If it fails: `InvalidDBInstanceState`: the instance is busy and nothing changed; run it again once it is `available`. A lost answer: do not send it again; step 7 shows whether AWS accepted it.

### 6. Stop the cluster's log exports

Runs: apply, after step 3 passes again.

```sh
aws rds modify-db-cluster --db-cluster-identifier <cluster-id> --cloudwatch-logs-export-configuration '{"DisableLogTypes":"<log-types>"}' --apply-immediately --region <region>
```

- Check: it answers with the `DBCluster`, the change pending until AWS applies it, with no reboot. `--apply-immediately`, as the hosted fixer sends it: a cluster change without it can wait for the maintenance window; step 3 refused any other pending change, so it pulls nothing else forward. The log groups and the logs already in them stay.
- Permission: `rds:ModifyDBCluster`
- If it fails: `InvalidDBClusterStateFault`: the cluster is busy and nothing changed; run it again once it is `available`. A lost answer: do not send it again; step 8 shows whether AWS accepted it.

### 7. Wait for the instance's exports to stop

Runs: an instance finding: apply, every 15 seconds.

```sh
aws rds describe-db-instances --db-instance-identifier <instance-id> --region <region>
```

- Check: wait until `DBInstanceStatus` is `available`, `EnabledCloudwatchLogsExports` holds none of the disabled types and `PendingModifiedValues` shows no `PendingCloudwatchLogsExports`. After a lost answer, no change and nothing pending after 5 minutes means AWS did not accept it: run status, then plan again.
- Permission: `rds:DescribeDBInstances`

### 8. Wait for the cluster's exports to stop

Runs: a cluster finding: apply, every 15 seconds.

```sh
aws rds describe-db-clusters --db-cluster-identifier <cluster-id> --region <region>
```

- Check: wait until `Status` is `available`, `EnabledCloudwatchLogsExports` holds none of the disabled types and `PendingModifiedValues` shows no `PendingCloudwatchLogsExports`. After a lost answer, no change and nothing pending after 30 minutes (a cluster can show nothing while AWS applies it) means AWS did not accept it: run status, then plan again.
- Permission: `rds:DescribeDBClusters`

## States and recovery

| State | What it means | What to do |
| --- | --- | --- |
| `planned` | Approved, nothing sent yet; or AWS refused the first write, so nothing changed; unless a run ended while the tags were being sent: then the database may carry the `cloudfix-ai:*` tags, its exports unchanged. | Run `apply` again. |
| `tagged` | The database carries the `cloudfix-ai:*` tags, `cloudfix-ai:disabledLogTypes` included (if the answer to the tag write was lost, it may carry none of them); its exports are unchanged, unless a run ended while the change was being sent: then it may have reached AWS. | Run `apply` again: it checks the database and stops the exports. A change that may have reached AWS is reconciled from AWS, not sent again. |
| `modification_submitted` | The change that stops the exports was sent. | Run `apply` again: it waits until the database is available with the exports off. If after 30 minutes AWS shows them still on with nothing changing, the record is `failed`: plan again. |
| `verified` | The database no longer exports the disabled log types. The log groups and their logs stay. The recovery point is the list of disabled types, in the recovery record and in the database's `cloudfix-ai:disabledLogTypes` tag. A database whose exports were already off when apply ran (`already_at_target`) has nothing to turn back on. | Nothing to clean up. To turn the same exports back on, run the recovery record's `restore` command: `aws rds modify-db-instance --db-instance-identifier <instance-id>` (or `modify-db-cluster --db-cluster-identifier <cluster-id>`) `--cloudwatch-logs-export-configuration '{"EnableLogTypes":[...]}' --region <region>` (a cluster also with `--apply-immediately`), with the recorded types. |
| `failed` | A lost answer with no sign of the change after 5 minutes (30 for a cluster); a change AWS answered that did not take (after 30 minutes the database is available, still exporting all of the types, with nothing pending); the database is gone or was created again while the change was out; or the exports came back on after being off. Read `reason`. | Run `status`, then plan again. Nothing is sent again from this record. |
| `stopped` | The database changed since the plan (another export set, a refusal tag, or it is gone or was created again under the same name), or the plan expired before the export change was sent for it (only the tags may have been), so nothing more was sent. | Run `status`, then assess and plan again. |
<!-- end: generated -->
