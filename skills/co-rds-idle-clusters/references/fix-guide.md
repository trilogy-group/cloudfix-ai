# Fix guide: idle RDS databases

`scripts/fix.py` applies the change a saved CloudFix Agent API answer recommends for an idle RDS database: it deletes the database and keeps a final snapshot as its recovery point. It is the change CloudFix's own RDS idle clusters fixer makes, made more safely for a person who runs it alone. This guide lists every AWS CLI command it runs, in order, so you can read what it will do before anything runs, or follow it by hand without Python.

AWS cannot undo the delete. A database restored from the snapshot is a new database with a new endpoint. The fixer never deletes the snapshot.

## When to use the fixer

Use it after the Agent API answered `recommended` for a database, no more than 24 hours ago, and the person responsible for the account wants it deleted now. The finding is the restored response of the run (`<run>/response-RDSCleanupIdleClusters-<n>.json`, which `collect.py restore` writes: an assessment v1 document with `run.mode` `api` and the real identifiers); `--database-arn` takes the finding's resource ID, the database's ARN. The answer under `<run>/answers/` holds aliases in place of the identifiers, and the fixer refuses it. The agent runs `fix.py plan` (reads only), shows the person `plan.md`, and runs `fix.py apply` only after the person approves that plan in the chat and types the database's identifier, which the agent passes as `--confirm-name`. `apply` and `cleanup` of one plan hold a lock (`execution.json.lock` beside the plan): a second run of the same plan while one is running is refused, and sends nothing. Two different plans are not locked against each other, so run one fixer at a time per database.

The fixer needs Python 3.9 or later and AWS CLI v2; AWS CloudShell has both. For an Aurora cluster, the AWS CLI must also know `DeleteDBCluster`'s `DeleteAutomatedBackups` (`aws rds delete-db-cluster --generate-cli-skeleton input` lists it): the cluster's delete sends it only after the members are gone, so `apply` checks this locally before it deletes a member and, with an older CLI, exits 1 without deleting it: update the AWS CLI, then run `apply` again. A check that itself fails (the CLI did not start, timed out or gave no usable answer) also exits 1, with that reason. `apply` and `cleanup` also need the file lock of macOS and Linux (`fcntl`); on Windows they refuse to run. It uses the person's own AWS credentials and sends nothing to CloudFix.

## What the fixer does

1. `plan --assessment <response.json> --database-arn <arn> --out <new dir>` checks the account, the finding's age and the database live, and writes `plan.json` and `plan.md`: what is deleted, the final snapshot's name, the estimate and when the finding was made, the writes AWS cannot dry-run, the identifier to type, and the commands below filled in. It prints the plan's SHA-256. If a read gets no answer (a throttle, a server error), `plan` writes nothing and exits 3: run the same command again later; the same `--out` folder is still empty, so it can be used again. If the credentials are missing or have expired, also part-way through the checks, `plan` writes nothing and exits 1: fix the credentials (for SSO, log in again), then run the same command again.
2. `apply --plan <dir>/plan.json --approve <SHA-256> --confirm-name "<the identifier the person typed>" --approval-text-file - <<'CLOUDFIX_APPROVAL_END'`, followed by the person's words and a line `CLOUDFIX_APPROVAL_END`, refuses an identifier that differs (when an instance and a cluster of one plan share an identifier, each is typed with its kind, `instance:<identifier>` or `cluster:<identifier>`, since RDS keeps the two apart), checks that the plan is the one approved and not older than 24 hours, checks the finding's age and the database again, saves its configuration as the recovery record (`recovery-<ARN>-<short hash>.json` beside `execution.json`, every character of the ARN other than letters, digits, `.`, `_` and `-` written as `_`), deletes it with a final snapshot, waits until the database is gone and the snapshot is `available`, and tags the snapshot with the saved configuration. A read replica takes no final snapshot, so it is snapshotted first and deleted only once that snapshot is `available`, read again just before the delete. An Aurora cluster's members are deleted first, each once, and the cluster is deleted with its final snapshot only when no member is left; a Multi-AZ DB cluster (engine `mysql` or `postgres`) is deleted with its instances by `DeleteDBCluster` alone, as the hosted fixer does. Each step is recorded in `execution.json` before the next, so running `apply` again continues where it stopped without repeating a write. Exit 3 means "still in progress, run it again"; a delete and its snapshot take minutes. After 6 hours in one waiting state (a database still `deleting` or `backing-up`, a snapshot still `creating`, members still `deleting`), `apply` exits 1 with what it waits for: check it in AWS, then run `apply` again, which continues. The quoted heredoc passes the person's words to the fixer unchanged; inside `"..."` the shell would expand `$` and backticks in them.
3. `status` reports, from AWS and `execution.json` only, where the run is and what to do next. A verified database is `done` only while AWS shows it gone (its snapshot is yours to delete): a live read that fails exits 3 (or 1 when the error will not clear), and the database still there exits 1 with the reason. If the account check itself gets a throttle or a server error, `apply` and `status` change and read nothing, exit 3 and list the databases as `execution.json` records them.
4. `cleanup` deletes nothing; for a deleted database it answers `done` (exit 0), on every run. The final snapshot is the lasting copy of the deleted database: the automated backups AWS keeps (none for a Multi-AZ DB cluster) expire with their retention period. Delete it yourself (`aws rds delete-db-snapshot --db-snapshot-identifier <snapshot-id> --region <region>`, or `aws rds delete-db-cluster-snapshot --db-cluster-snapshot-identifier <snapshot-id> --region <region>` for a cluster) once the database is surely not needed; it is billed until then.

## What a run by hand loses

Following the commands below by hand makes the same change, but it keeps no progress record and no approval is matched to a plan. Before each write, run the checks yourself: the account (step 1) and the database (step 2). For a cluster, the checks are steps 8 to 10. For an Aurora cluster, also check before the first member's delete (step 12) that your AWS CLI knows `DeleteAutomatedBackups`: `aws rds delete-db-cluster --generate-cli-skeleton input`, which runs locally, must list it. If it does not, update the AWS CLI first: an older one refuses the cluster's delete (step 13) once the members are already gone. Save the answers of steps 2, or 8 and 10, before the first delete: they are the configuration a restore needs. Delete an Aurora cluster only once step 10 lists no member. After a timeout or an answer you did not see, look before you send anything again: the snapshot's name carries the plan's ID, so step 3 or 11 shows whether it exists, step 10 whether a member is `deleting`, and step 7 or 15 whether the database is gone.

## Refusals

The fixer changes nothing, and the finding stays a proposal, when:

- the credentials are for another account than the finding's, or the finding's Region is outside the answer's scope;
- the finding is older than 24 hours, at plan time or before the first delete, or it is dated later than now (more than 5 minutes ahead): run the assessment again;
- the answer did not recommend the database, or its identifier is not the one in its ARN;
- the database no longer exists, is not `available`, or its ARN differs (after approval, a status AWS clears on its own, such as `backing-up` or `modifying`, is waited for instead: `apply` exits 3 until it is `available`);
- deletion protection is on, or not reported: the fixer never turns it off;
- it carries the `cloudfix:dontFixIt` tag, whatever its value. The Agent API assesses such a database like any other; the fixer refuses it;
- AWS's answer lacks the database's `TagList` or its read replica list (`ReadReplicaDBInstanceIdentifiers` for an instance, `ReadReplicaIdentifiers` for a cluster), or gives an instance's `ReadReplicaDBClusterIdentifiers` as something other than a list: an empty list means none, a missing one cannot be checked. AWS leaves `ReadReplicaDBClusterIdentifiers` out when the instance has no replica cluster, so its absence means none;
- an instance belongs to a cluster (plan the cluster's finding instead), is the source of a read replica or replica cluster, which deleting it would leave without a source, or is a replica of a cluster;
- a cluster's engine is neither Aurora (`aurora-mysql`, `aurora-postgresql`) nor a Multi-AZ DB cluster (`mysql`, `postgres`), a member is not `available`, the cluster's member list differs from its instances, the cluster is a replica or has one, or it belongs to a global database (remove it from the global database first).

After approval, `apply` stops (`stopped`) before the first delete if the database differs in any way from what the plan recorded, the finding has turned 24 hours old, or a snapshot with the plan's name already exists before the run made one (for a read replica too: the run then takes no snapshot of its own). A read replica stopped after its snapshot was taken keeps that snapshot, and `reason` and `cleanup` name it: it is billed until you delete it. For a cluster, the members read just before the recovery record is saved must match the cluster's members, each with its class; otherwise nothing is sent and `apply` exits 1. It plans nothing on its own: assess and plan again.

Once an Aurora cluster's members are being deleted, the run never stops half-way on the finding's age: the person approved the whole deletion. A change that needs the person (deletion protection turned on, a member added, the refusal tag, a changed configuration; not a new engine version, which AWS can apply by itself between two deletes), or AWS refusing a member's delete, halts the run with the members already deleted named in `reason`; the cluster and its data are kept, and `apply` continues once the change is resolved. A busy cluster or member makes it wait. A member deleted by someone else in the meantime, which neither the members read nor the cluster lists any more, counts as gone (`members_gone` in `execution.json`) and the run goes on to the cluster's delete; its saved configuration stays in the recovery record.

## Recovery

- Until the delete is sent, the database is unchanged; for a read replica, only its snapshot was made.
- The recovery record is saved before the first write. When a run ends before anything was sent (a busy member, a first delete that AWS refused), the next run reads the database again and saves the record again, so the record is of the database as it is when the first delete goes out. Once a write may have reached AWS, the record is kept as it is.
- An Aurora cluster whose members are deleted keeps its storage and data until the cluster's own delete. To keep it after all, add an instance to it with a member's saved values from the recovery record (`<engine>` is `configuration.Engine`, `<instance-class>` the member's `DBInstanceClass` in `member_configurations`):

  ```sh
  aws rds create-db-instance --db-instance-identifier <member-id> --db-cluster-identifier <cluster-id> --engine <engine> --db-instance-class <instance-class> --region <region>
  ```
- The final snapshot is tagged with the database's saved configuration, and the recovery record keeps the whole describe answers. An instance's tags are `cloudfix-ai:dbInstance:*` (class, engine and version, zone, Multi-AZ, storage, parameter group, subnet group, security groups, port); a cluster's are `cloudfix-ai:dbCluster:*` (engine and version, parameter group, subnet group, security groups, zones, port, storage, Serverless v2 capacity) and `cloudfix-ai:dbInstance:<n>:*` for each member (identifier, class, zone, writer, parameter group). At RDS's limit of 50 tags (counting the tags the snapshot copied from the database) the rest is left to the recovery record and `cloudfix-ai:configTruncated` says so.
- To bring a database back, restore it from the snapshot with the saved values from the recovery record, adding the saved subnet group (`--db-subnet-group-name`), security groups (`--vpc-security-group-ids`) and parameter group (`--db-parameter-group-name`, or `--db-cluster-parameter-group-name` for a cluster). An instance:

  ```sh
  aws rds restore-db-instance-from-db-snapshot --db-instance-identifier <instance-id> --db-snapshot-identifier <snapshot-id> --db-instance-class <instance-class> --region <region>
  ```

  A cluster, then, for Aurora, one instance for each saved member (a Multi-AZ DB cluster also needs `--db-cluster-instance-class`, its storage type and IOPS on the restore, and no `create-db-instance`). A restored cluster has no Serverless v2 scaling configuration, and AWS refuses a `db.serverless` member without one (`InvalidDBClusterStateFault`), so when a member's saved class is `db.serverless`, use the second restore command, with `<min-capacity>` and `<max-capacity>` from `configuration.ServerlessV2MinCapacity` and `ServerlessV2MaxCapacity` in the recovery record (also on the snapshot's `cloudfix-ai:dbCluster:ServerlessV2*` tags; add `,SecondsUntilAutoPause=<seconds>` when `ServerlessV2SecondsUntilAutoPause` is saved):

  ```sh
  aws rds restore-db-cluster-from-snapshot --db-cluster-identifier <cluster-id> --snapshot-identifier <snapshot-id> --engine <engine> --region <region>
  aws rds restore-db-cluster-from-snapshot --db-cluster-identifier <cluster-id> --snapshot-identifier <snapshot-id> --engine <engine> --serverless-v2-scaling-configuration MinCapacity=<min-capacity>,MaxCapacity=<max-capacity> --region <region>
  aws rds create-db-instance --db-instance-identifier <member-id> --db-cluster-identifier <cluster-id> --engine <engine> --db-instance-class <instance-class> --region <region>
  ```

  Either is a new database with a new endpoint; applications must be pointed at it.
- The delete of an instance or an Aurora cluster is sent with `--no-delete-automated-backups`, so AWS keeps the database's automated backups until their retention period ends, and a point-in-time restore (`aws rds restore-db-instance-to-point-in-time`, `aws rds restore-db-cluster-to-point-in-time`) stays possible until then. Add the saved subnet group, security groups and parameter group to it, as for a snapshot restore, and for an instance the option group too (`--option-group-name`, from the recovery record's `instance.OptionGroupMemberships`): without it the restored instance gets the default option group. A restored Aurora cluster has no instance, so nothing can connect to it until you create one for each saved member with the `create-db-instance` command above; with a `db.serverless` member, the restore also needs the `--serverless-v2-scaling-configuration` shown above. This matters when the final snapshot fails: by default AWS deletes the automated backups with the database, and nothing would be left to restore from. AWS can bill the kept backups' storage until they expire; `plan.md` gives the command that deletes them earlier. A database with a backup retention of 0 days has none. AWS does not retain the automated backups of a Multi-AZ DB cluster: they are deleted with it, its delete is sent without the flag, and if its final snapshot fails nothing is left to restore from. A read replica's automated backups, if it has any, are deleted with it: its own snapshot is checked `available` before the delete. The final snapshot is the lasting recovery point.
- AWS refuses the delete (`DBInstanceAutomatedBackupQuotaExceeded`, `DBClusterAutomatedBackupQuotaExceededFault`) when the Region already holds as many retained automated backups as its quota allows: nothing changed. Delete a retained automated backup that is not needed, then run `apply` again. An Aurora cluster whose members are already deleted keeps its data until then.
- A lost answer is reconciled from AWS: the snapshot by its name, the delete by the database or member being `deleting` or gone. If AWS shows neither after a few minutes, the database is `failed`: nothing more is sent from this plan. The one exception is an Aurora member still `available` after a lost delete: its delete is sent again, since stopping would leave the cluster with some members deleted.
- AWS refusing a write (a permission, a busy database, a throttle) changes nothing: `apply` sends it again on the next run, after the checks. A busy database or a throttle exits 3, "run it again later", for up to 6 hours in one state; after that it exits 1 with the reason, for the person to look. A denied permission or a snapshot quota (`SnapshotQuotaExceeded`) exits 1 until it is resolved.
- A failed read changes nothing. An answer without its list (`DBInstances`, `DBClusters`, a snapshot list or `GlobalClusters`), or a database or snapshot answer with an empty list, is a failed read (`EmptyAnswer`): never "gone", "no member" or "in no global database". A throttle, a server error or no answer exits 3: run it again. Any other error (a denial, a parameter AWS or the CLI rejects, missing credentials) gives the same answer on every run, so `apply` exits 1 with the reason: read it before running anything again. The same holds for a write the AWS CLI did not send.
- Until a first write has reached AWS, the plan's 24 hours still apply; after them, plan again. A database of a started plan with no write of its own that may have reached AWS when the 24 hours end gets none: it moves to `stopped`, and needs a new plan.
- The final snapshot's grace of 5 minutes counts from the first read that shows the database gone, not from the delete, which can take hours. A database gone with no snapshot after that grace is `failed`: check the account's snapshots; if none is usable, restore from the kept automated backups, if any, before their retention period ends (`reason` has the command).

## Differences from CloudFix's hosted RDS idle clusters fixer

- The finding must be no older than 24 hours, the person types the database's identifier, and deletion protection is refused; the hosted fixer checks none of these at fix time.
- The final snapshot of a standalone instance is waited for and tagged with the saved configuration; the hosted fixer neither waits for it nor tags it.
- The automated backups of an instance or an Aurora cluster are kept until their retention period ends (AWS retains none for a Multi-AZ DB cluster); the hosted fixer lets AWS delete them with the database.
- An Aurora cluster's members are deleted once each, readers before the writer, and reconciled from their state; the hosted fixer runs a child automation per member.
- Before deleting a cluster it refuses a replica or a cluster with replicas, and a member that is not `available`.
- Before the first write the database's configuration is saved as a recovery record. Each write is sent once and reconciled from AWS after a lost answer.
- The snapshot's name is `cloudfix-ai-<identifier>-<plan ID>` and its tags are `cloudfix-ai:*`, so hosted CloudFix does not count the change as its own.
- The fixer never restores a database; the hosted fixer's rollback permissions (`rds:CreateDBInstance`, `rds:RestoreDBClusterFromSnapshot`) are not needed.

## Permissions

`rds:DescribeDBInstances`, `rds:DescribeDBSnapshots`, `rds:DescribeDBClusters`, `rds:DescribeDBClusterSnapshots` and `rds:DescribeGlobalClusters` to read; `rds:DeleteDBInstance`, `rds:CreateDBSnapshot` (an instance's final snapshot and a replica's snapshot, which also needs `rds:AddTagsToResource` for the tags it is created with), `rds:DeleteDBCluster`, `rds:CreateDBClusterSnapshot` (a cluster's final snapshot) and `rds:AddTagsToResource` to apply. `sts:GetCallerIdentity` needs none. AWS has no dry run for RDS writes, so a missing permission shows only when its write is sent; `plan.md` lists these writes. Grant the snapshot permission before the delete: without it AWS refuses the delete with its final snapshot, and nothing is deleted. For an Aurora cluster, a refused `rds:DeleteDBCluster` or `rds:CreateDBClusterSnapshot` comes after its members are gone; the cluster and its data stay, and `apply` sends the delete again on the next run.

<!-- begin: generated by scripts/fix.py guide -->
## Commands

Placeholders: `<region>` the finding's region; `<database-arn>` the finding's instance or cluster ARN; `<instance-id>` the DB instance identifier; `<cluster-id>` the DB cluster identifier; `<identifier>` the instance or cluster identifier; `<member-id>` each member instance of an Aurora cluster, as step 10 lists them; `<snapshot-id>` `cloudfix-ai-<identifier>-<plan-id>`, the final snapshot's identifier; `<engine>` the saved engine, `configuration.Engine` in the recovery record; `<instance-class>` the saved class: `configuration.DBInstanceClass` for an instance, each member's `DBInstanceClass` in `member_configurations` for a cluster, in the recovery record; `<min-capacity>` the saved Serverless v2 minimum, `configuration.ServerlessV2MinCapacity` in the recovery record; `<max-capacity>` the saved Serverless v2 maximum, `configuration.ServerlessV2MaxCapacity` in the recovery record; `<snapshot-arn>` the snapshot's `DBSnapshotArn` (step 3) or `DBClusterSnapshotArn` (step 11); `<snapshot-tags>` the four `cloudfix-ai:*` tags (step 4 lists them) and the saved configuration, from the recovery record; `<plan-id>` the plan's ID (`plan_id` in `plan.json`); `<execution-date>` the UTC date the change starts, as YYYY-MM-DD.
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

- Check: the instance exists with `DBInstanceArn` `<database-arn>`; `DBInstanceStatus` is `available` (before the first write, a status AWS clears on its own, such as `backing-up`, `modifying` or `configuring-*`, is waited for: apply exits 3); `DeletionProtection` is false; it belongs to no cluster (`DBClusterIdentifier` absent) and is the source of no read replica; no `cloudfix:dontFixIt` tag in `TagList`, whatever its value. An answer without the `TagList` or `ReadReplicaDBInstanceIdentifiers` list, or with a `ReadReplicaDBClusterIdentifiers` that is not a list, is refused: an empty list is "none", a missing one is unknown. AWS leaves `ReadReplicaDBClusterIdentifiers` out when there is no replica cluster, so its absence means none. The finding is no older than 24 hours (`run.observed_at`); before the first write, nothing differs from what the plan recorded. `ReadReplicaSourceDBInstanceIdentifier` set: it is a read replica, which takes no final snapshot (step 4).
- Permission: `rds:DescribeDBInstances`
- If it fails: `DBInstanceNotFound`: the instance is gone; nothing to change.

### 3. Check the instance snapshot

Runs: an instance finding: apply, before and after each write, and every 15 seconds while waiting.

```sh
aws rds describe-db-snapshots --db-snapshot-identifier <snapshot-id> --region <region>
```

- Check: before the first write, `DBSnapshotNotFound`: no snapshot of this plan yet. Afterwards, wait until `Status` is `available`; its `DBInstanceIdentifier` is `<instance-id>`. Its name carries the plan's ID, so a lost answer is reconciled by this read.
- Permission: `rds:DescribeDBSnapshots`

### 4. Snapshot a read replica

Runs: apply, only for a read replica, before its delete.

```sh
aws rds create-db-snapshot --db-instance-identifier <instance-id> --db-snapshot-identifier <snapshot-id> --tags '[{"Key":"cloudfix-ai:fixer","Value":"rds-idle-clusters"},{"Key":"cloudfix-ai:originalResourceId","Value":"<database-arn>"},{"Key":"cloudfix-ai:planId","Value":"<plan-id>"},{"Key":"cloudfix-ai:executionDate","Value":"<execution-date>"}]' --region <region>
```

- Check: it answers with the `DBSnapshot`; wait with step 3 until it is `available` before the delete.
- Permission: `rds:CreateDBSnapshot`, and `rds:AddTagsToResource` for the `Tags` it sends
- If it fails: nothing is deleted yet. A lost answer: do not send it again; step 3 shows whether AWS made the snapshot.

### 5. Delete the instance with a final snapshot

Runs: apply, for an instance that is not a read replica, with the identifier typed back.

```sh
aws rds delete-db-instance --db-instance-identifier <instance-id> --final-db-snapshot-identifier <snapshot-id> --no-delete-automated-backups --region <region>
```

- Check: it answers with the `DBInstance` in `deleting`. AWS cannot undo it: a database restored from the snapshot is a new instance. `--no-delete-automated-backups` keeps the instance's automated backups until their retention period ends: without it AWS deletes them with the instance, and a final snapshot that then fails leaves nothing to restore from.
- Permission: `rds:DeleteDBInstance`, and `rds:CreateDBSnapshot` for the final snapshot
- If it fails: `InvalidDBInstanceState`: nothing changed; run it again once the instance is `available`. `DBInstanceAutomatedBackupQuotaExceeded`: nothing changed; delete a retained automated backup that is not needed, then run it again. A lost answer: do not send it again; step 2 shows whether the instance is `deleting` or gone.

### 6. Delete the read replica

Runs: apply, for a read replica, once its snapshot is available, with the identifier typed back.

```sh
aws rds delete-db-instance --db-instance-identifier <instance-id> --skip-final-snapshot --region <region>
```

- Check: just before it, step 3 shows the snapshot of step 4 `available` and of `<instance-id>`; otherwise nothing is deleted. It answers with the `DBInstance` in `deleting`; that snapshot is its recovery point.
- Permission: `rds:DeleteDBInstance`
- If it fails: a lost answer: do not send it again; step 2 shows whether the replica is `deleting` or gone.

### 7. Wait for the instance's delete

Runs: an instance finding: apply, every 15 seconds.

```sh
aws rds describe-db-instances --db-instance-identifier <instance-id> --region <region>
```

- Check: `DBInstanceNotFound`: the instance is gone; an instance with another `DbiResourceId` than the plan recorded is a new one under the same identifier, and the planned one is gone too. Then the snapshot (step 3) is `available`.
- Permission: `rds:DescribeDBInstances`

### 8. Check the cluster

Runs: a cluster finding: plan, and apply before each write.

```sh
aws rds describe-db-clusters --db-cluster-identifier <cluster-id> --region <region>
```

- Check: the cluster exists with `DBClusterArn` `<database-arn>`; `Status` is `available` (a status AWS clears on its own, such as `backing-up` or `modifying`, is waited for: apply exits 3); `DeletionProtection` is false; `Engine` is `aurora-mysql` or `aurora-postgresql` (an Aurora cluster) or `mysql` or `postgres` (a Multi-AZ DB cluster); it is no replica (`ReplicationSourceIdentifier` absent) and has none (`ReadReplicaIdentifiers` empty); no `cloudfix:dontFixIt` tag in `TagList`, whatever its value. An answer without the `TagList` or `ReadReplicaIdentifiers` list is refused. The finding is no older than 24 hours; before the first write, nothing differs from what the plan recorded.
- Permission: `rds:DescribeDBClusters`
- If it fails: `DBClusterNotFoundFault`: the cluster is gone; nothing to change.

### 9. Check that the cluster is in no global database

Runs: a cluster finding: plan, and apply before the first delete.

```sh
aws rds describe-global-clusters --region <region>
```

- Check: no `GlobalClusterMembers[].DBClusterArn` is `<database-arn>`. A member of a global database is refused: AWS refuses its delete only after its instances are gone. (An older AWS CLI drops `GlobalClusterIdentifier` from step 8's answer, so this read decides.)
- Permission: `rds:DescribeGlobalClusters`

### 10. Read the cluster's members

Runs: a cluster finding: plan, and apply while deleting an Aurora cluster's members.

```sh
aws rds describe-db-instances --filters '[{"Name":"db-cluster-id","Values":["<cluster-id>"]}]' --region <region>
```

- Check: each member's configuration is saved before the first write. While deleting an Aurora cluster's members, a member that is `deleting` or no longer listed is not sent again; a member missing from the answer that this run did not delete is taken as deleted only once the cluster's own member list (step 8) leaves it out too, and the run goes on; while the cluster still lists it, the answer is a failed read and the run sends nothing more.
- Permission: `rds:DescribeDBInstances`

### 11. Check the cluster snapshot

Runs: a cluster finding: apply, before the cluster's delete and every 15 seconds after it.

```sh
aws rds describe-db-cluster-snapshots --db-cluster-snapshot-identifier <snapshot-id> --region <region>
```

- Check: before the delete, `DBClusterSnapshotNotFoundFault`. After it, wait until `Status` is `available`; its `DBClusterIdentifier` is `<cluster-id>`.
- Permission: `rds:DescribeDBClusterSnapshots`

### 12. Delete each member of an Aurora cluster

Runs: apply, for an Aurora cluster, with the identifier typed back, once per member.

```sh
aws rds delete-db-instance --db-instance-identifier <member-id> --region <region>
```

- Check: it answers with the `DBInstance` in `deleting`. An Aurora member takes no final snapshot: the cluster's final snapshot (step 13) holds the data. Wait with step 10 until no member is listed.
- Permission: `rds:DeleteDBInstance`
- If it fails: the cluster and its data stay until the cluster's delete. A lost answer: step 10 shows whether the member is `deleting` or gone; a member still `available` a few minutes later did not get it, and its delete is sent again.

### 13. Delete the Aurora cluster with a final snapshot

Runs: apply, once an Aurora cluster has no member, with the identifier typed back.

```sh
aws rds delete-db-cluster --db-cluster-identifier <cluster-id> --final-db-snapshot-identifier <snapshot-id> --no-delete-automated-backups --region <region>
```

- Check: it answers with the `DBCluster` in `deleting`. AWS cannot undo it: a cluster restored from the snapshot is a new cluster. `--no-delete-automated-backups` keeps the cluster's automated backups until their retention period ends: without it AWS deletes them with the cluster, and a final snapshot that then fails leaves nothing to restore from.
- Permission: `rds:DeleteDBCluster`, and `rds:CreateDBClusterSnapshot` for the final snapshot
- If it fails: `InvalidDBClusterStateFault`: nothing changed; run it again once the cluster is `available`. `DBClusterAutomatedBackupQuotaExceededFault`: nothing changed; delete a retained automated backup that is not needed, then run it again. A lost answer: do not send it again; step 15 shows whether the cluster is `deleting` or gone.

### 14. Delete the Multi-AZ DB cluster with a final snapshot

Runs: apply, for a Multi-AZ DB cluster, with the identifier typed back.

```sh
aws rds delete-db-cluster --db-cluster-identifier <cluster-id> --final-db-snapshot-identifier <snapshot-id> --region <region>
```

- Check: it answers with the `DBCluster` in `deleting`. The cluster's instances are deleted with it. AWS cannot undo it: a cluster restored from the snapshot is a new cluster. AWS does not retain the automated backups of a Multi-AZ DB cluster: they go with it, and a final snapshot that then fails leaves nothing to restore from.
- Permission: `rds:DeleteDBCluster`, and `rds:CreateDBClusterSnapshot` for the final snapshot
- If it fails: `InvalidDBClusterStateFault`: nothing changed; run it again once the cluster is `available`. A lost answer: do not send it again; step 15 shows whether the cluster is `deleting` or gone.

### 15. Wait for the cluster's delete

Runs: a cluster finding: apply, every 15 seconds.

```sh
aws rds describe-db-clusters --db-cluster-identifier <cluster-id> --region <region>
```

- Check: `DBClusterNotFoundFault`: the cluster is gone; a cluster with another `DbClusterResourceId` than the plan recorded is a new one under the same identifier, and the planned one is gone too. Then the cluster snapshot (step 11) is `available`.
- Permission: `rds:DescribeDBClusters`

### 16. Tag the final snapshot with the saved configuration

Runs: apply, once the database is gone and its snapshot is available.

```sh
aws rds add-tags-to-resource --resource-name <snapshot-arn> --tags <snapshot-tags> --region <region>
```

- Check: the snapshot carries the `cloudfix-ai:*` tags with the saved configuration: an instance's class, engine, zone, parameter group, subnet group and security groups; a cluster's engine, parameter group, subnet group, security groups and each member's class and zone.
- Permission: `rds:AddTagsToResource`
- If it fails: the delete is done; only the tags are missing. Sending it again is safe.

## States and recovery

| State | What it means | What to do |
| --- | --- | --- |
| `planned` | Approved, nothing sent yet; or the database was busy (`backing-up`, `modifying`), or AWS refused the first write, so nothing changed. | Run `apply` again. |
| `snapshot_requested` | The read replica's snapshot was requested; the replica is unchanged. | Run `apply` again: it waits for the snapshot. |
| `snapshot_completed` | The read replica's snapshot is available; the replica is unchanged. | Run `apply` again: it checks the replica and deletes it. |
| `members_deleting` | The Aurora cluster's members are being deleted; the cluster and its data are kept. A halt names the members already deleted. | Run `apply` again, after acting on any halt's reason: it deletes only the members not yet deleting, then waits until none is left. |
| `members_deleted` | The Aurora cluster has no member left; the cluster and its data are unchanged. | Run `apply` again: it checks the cluster and deletes it with a final snapshot. To keep it instead, add an instance to it, with a member's saved values from the recovery record: `aws rds create-db-instance --db-instance-identifier <member-id> --db-cluster-identifier <cluster-id> --engine <engine> --db-instance-class <instance-class> --region <region>`. |
| `delete_submitted` | The delete was sent; AWS takes the final snapshot and deletes the database. | Run `apply` again: it waits for both. |
| `deleted` | The database is gone and its final snapshot is available, not yet tagged. | Run `apply` again: it tags the snapshot. |
| `verified` | The database is deleted. Its final snapshot, tagged with the saved configuration, and the recovery record are the recovery point. | Nothing runs on its own and the fixer never deletes the snapshot. To bring the database back, restore it from the snapshot with the saved values from the recovery record. An instance: `aws rds restore-db-instance-from-db-snapshot --db-instance-identifier <instance-id> --db-snapshot-identifier <snapshot-id> --db-instance-class <instance-class> --region <region>`. A cluster: `aws rds restore-db-cluster-from-snapshot --db-cluster-identifier <cluster-id> --snapshot-identifier <snapshot-id> --engine <engine> --region <region>` (with a `db.serverless` member, add `--serverless-v2-scaling-configuration MinCapacity=<min-capacity>,MaxCapacity=<max-capacity>`: without it AWS refuses that member), then for each Aurora member `aws rds create-db-instance --db-instance-identifier <member-id> --db-cluster-identifier <cluster-id> --engine <engine> --db-instance-class <instance-class> --region <region>`. Add the saved subnet group, security groups and parameter group with their flags (a Multi-AZ DB cluster also needs `--db-cluster-instance-class` and its storage). It is a new database with a new endpoint. Delete the snapshot yourself only once it is not needed. |
| `failed` | A write's answer was lost and AWS shows no sign of it, or AWS failed a step. Read `reason`. | If the database is gone and its final snapshot is missing or failed, `reason` has the restore command from its kept automated backups, if any: run it before their retention period ends, with the saved subnet group, security groups and parameter group, and for an instance the option group (`--option-group-name`, from the recovery record's `instance.OptionGroupMemberships`). A restored Aurora cluster has no instance: then create each saved member with the `create-db-instance` command `reason` gives, or nothing can connect to it. Otherwise run `status`, then assess and plan again. Nothing is sent again from this record. |
| `stopped` | Before the first delete, the database or the finding's age changed since the plan, a snapshot with the plan's name already existed, or the plan expired before anything was sent for it, so nothing was deleted. A read replica's snapshot taken before the stop is kept, and billed: `reason` names it. | Run `status`, then assess and plan again. Delete a kept replica snapshot yourself once it is not needed: `aws rds delete-db-snapshot --db-snapshot-identifier <snapshot-id> --region <region>`. |
<!-- end: generated -->
