# Fix guide: unattached EBS volumes

Read this only when the user wants a recommended unattached volume snapshotted and deleted, or asks what the fixer would run. `scripts/fix.py` makes the change the assessment recommends for an unattached volume: snapshot it, keep the snapshot as the recovery point, archive it only for an st1, sc1 or standard volume, then delete the volume. It is the change CloudFix's own unattached-volume fixer makes, made more safely for a person who runs it alone. This guide lists every AWS CLI command it runs, in order, so you can read what it will do before anything runs, or follow it by hand without Python.

## When to use the fixer

Use it after an assessment of this skill recommends a volume and the person responsible for the account wants it deleted now, with a snapshot kept as its recovery point. The agent runs `fix.py plan` (reads only), shows the person `plan.md`, and runs `fix.py apply` only after the person approves that plan in the chat. Run one fixer at a time per volume: the checks below catch many collisions, but two runs at once can both pass them.

The fixer needs Python 3.9 or later and AWS CLI v2, as the assessment script does; AWS CloudShell has both. It uses the person's own AWS credentials and sends nothing to CloudFix.

## What the fixer does

1. `plan` checks the account, the region and each volume live: unattached, `available`, and of the finding's type and size. It writes `plan.json` and `plan.md`: the volume as AWS describes it, the snapshot it keeps and its tags, whether that snapshot is archived, the estimate and when the finding was made, and the commands below filled in for each volume. It prints the plan's SHA-256. If a read gets no answer (a throttle, a server error), `plan` writes nothing and exits 3: run the same command again later; the same `--out` folder is still empty, so it can be used again.
2. `apply --plan <dir>/plan.json --approve <SHA-256> --confirm-name <volume-id> --approval-text-file - <<'CLOUDFIX_APPROVAL_END'`, followed by the person's words and a line `CLOUDFIX_APPROVAL_END`, checks that the plan is the one approved and not older than 24 hours, and that the person typed each volume's ID back in the chat (`--confirm-name`, once per volume, exactly as `plan.md` names it; a missing or different name refuses before any AWS call), checks the volume again and runs AWS's dry run of the snapshot and the delete. It then snapshots the volume and waits until AWS shows the snapshot `completed`. For an st1, sc1 or standard volume it then moves the snapshot to the archive tier. Before each write it reads the volume again, and before the archive and the delete the snapshot too. Last, it deletes the volume and reads it until AWS shows it gone. It records each step in `execution.json` before going on, so running `apply` again continues where it stopped without repeating a write. Exit 3 means "still in progress, run it again"; the first snapshot of a large volume can take hours. The quoted heredoc passes the person's words to the fixer unchanged; inside `"..."` the shell would expand `$` and backticks in them. If a line of their words is exactly the end word, the words would end there: choose another end word, on both lines.
3. `status` reports, from AWS and `execution.json` only, where the run is and what to do next. A deleted volume is `done` only while AWS shows its recovery snapshot as this plan's completed snapshot of it: a snapshot AWS no longer has, or one it describes otherwise, is `failed`; a read that fails is `failed`, or in progress when a later read may succeed (a throttle, a server error). A delete of the recovery snapshot whose answer was lost, or that a stopped cleanup left out, may have reached AWS: status exits 3, and the next action is to run `cleanup` again, which reconciles it from AWS.
4. `cleanup` deletes the recovery snapshot of a deleted volume, after the person approves the cleanup or once the retention date set at approval (`--keep-snapshot-days`, 1 or more) has passed; `--keep-snapshot-days 0` does not stand in for the cleanup's own approval, as the snapshot is the only copy of the deleted volume. The date is set with the first approval: a resumed `apply` keeps it and refuses another `--keep-snapshot-days` value. It first reads the snapshot, so a delete whose answer was lost is recorded as done when AWS no longer has it (this read needs no approval), and deletes nothing unless AWS shows it as `status` needs it for `done`: this plan's completed snapshot of the volume. A cleanup after the snapshot was deleted has nothing to do: it exits 0 and sends nothing. Nothing runs it on its own: the snapshot stays, and is billed, until someone runs it. After it, the volume's data cannot be recovered.

## Which snapshots are archived

The finding's estimate models one path: the snapshot moved to the archive tier. The fixer archives only the snapshot of an st1, sc1 or standard volume, as CloudFix's hosted fixer does. The snapshot of a gp2, gp3, io1 or io2 volume stays in the standard tier, where a volume can be made from it at once; for those types the estimate does not match: the volume's cost stops, and the snapshot is billed at the standard snapshot rate for the data it holds until its cleanup. `plan.md` says which path each volume takes. The type is the live volume's, which must be the finding's.

## The snapshot's tags

The snapshot is created with its tags, so it can be found by them after a lost answer:

- `cloudfix-ai:fixer` (`ebs-unattached`), `cloudfix-ai:originalResourceId` (the volume ID), `cloudfix-ai:planId` (the plan's ID) and `cloudfix-ai:executionDate` (the UTC date the run started);
- `cloudfix-ai:volumeType`, `cloudfix-ai:volumeSize` (GiB), `cloudfix-ai:volumeIops`, `cloudfix-ai:volumeThroughput` (MiB/s) and `cloudfix-ai:volumeAvailabilityZone`: the volume's settings, to make it again (step 15). A setting AWS does not give for the volume, such as throughput for any type but gp3, gets no tag.

The volume's own tags are not copied to the snapshot; they are in `execution.json`, under `volume_before`.

## What a run by hand loses

Following the commands below by hand makes the same change, but it keeps no progress record, so it cannot resume without the risk of repeating a step, and no approval is matched to a plan. Before each write, run the checks yourself: the account (step 1), the volume (step 2) and, before the archive and the delete, the snapshot (step 7). Never run step 10 before step 6 shows `completed`. After a timeout or an answer you did not see, look before you send anything again: step 5 finds a snapshot, step 9 an archive, step 11 a deletion.

## Refusals

The fixer changes nothing, and the change proposal stays the route, when:

- the credentials are for another account than the finding's, or the volume is not in the finding's region;
- the finding was made more than 24 hours before the plan: AWS keeps no history of a volume's attachments, so the live check cannot see a volume attached, written to and detached since the finding; run the assessment again;
- the assessment did not recommend the volume, or its finding names no volume type and whole size in GiB;
- the volume no longer exists, is attached to an instance, is not `available`, or its type or size differs from the finding's;
- it carries the `cloudfix:dontFixIt` tag, whatever its value;
- it carries a sign of infrastructure code: the tag `aws:cloudformation:stack-name`; a tag key starting `pulumi:`; a `managedby`, `managed-by` or `managed_by` tag (any case) whose value names terraform, opentofu, pulumi, cloudformation, cdk, crossplane, kubernetes or ansible; a `terraform` tag; `kubernetes.io/created-for/pvc/name`; or `ebs.csi.aws.com/cluster`. Delete such a volume in its code. Infrastructure code that leaves none of these signs is not detected: if code manages the volume, the next deployment may make it again.

After approval, `apply` stops (`stopped`) if the volume differs in any way from what the plan recorded, checked before the first write and again before the archive and the delete, or if the snapshot is no longer this plan's completed snapshot of the volume, or started more than 24 hours ago (a run resumed after a refused archive, days later, would otherwise delete the volume with a snapshot that may miss what was written since). The same applies to a first snapshot that takes more than 24 hours to complete: plan again, and the new plan's snapshot, incremental, is usually much faster. A stop after the archive says so: the archived snapshot is billed for at least 90 days. A stopped volume is kept, and nothing is planned on its own: plan again.

## Recovery and its limits

- Until step 10, the volume is unchanged: a run that stops earlier leaves the volume and, once made, its snapshot.
- After step 10, the snapshot is the only copy of the data. AWS cannot undo the deletion. A volume made from the snapshot (step 15) is a new volume, with a new volume ID: attach it and change whatever named the old one. Its tags are not restored: copy them from `volume_before` in `execution.json`. A volume made from the snapshot of an encrypted volume needs permission to use its KMS key.
- An archived snapshot must be restored first (step 14), which takes up to 72 hours, and AWS bills the data restored. An archived snapshot is billed for at least 90 days: deleting it, or restoring it permanently, sooner is billed for the rest of them.
- A lost answer is reconciled from AWS: the snapshot is found by its `cloudfix-ai:planId` tag, the archive by the snapshot's tier status, the deletion by reading the volume. If AWS shows nothing a few minutes after the lost answer, the volume is `failed` and kept: plan again.
- AWS refusing a write (a permission, a limit, a throttle such as `RequestLimitExceeded`) changes nothing: the volume keeps its state, and `apply` sends the write again on the next run, after the checks. A refused archive stops the run before the delete. Until a first write has reached AWS, the plan's 24 hours still apply; after them, plan again. After it, the archive and the delete still need a snapshot that started within the last 24 hours.
- A snapshot that ends in `error` fails the run, and the volume is kept. A snapshot made for a volume that was then kept is not deleted by the fixer: delete it once it is not needed (`aws ec2 delete-snapshot`).

## Differences from CloudFix's hosted unattached-volume fixer

- Tags: the hosted fixer tags the snapshot after it completes, with `cloudfix:*` keys, writes `None` for a setting AWS does not give and records no size. This fixer tags the snapshot as it creates it, with `cloudfix-ai:*` keys, leaves out absent settings and adds the size. Its `cloudfix-ai:*` tags keep hosted CloudFix from counting the change as its own.
- The archive: both archive the snapshot of an st1, sc1 or standard volume only. The hosted fixer decides from the finding; this fixer decides from the live volume, whose type must be the finding's.
- A failed snapshot: the hosted fixer deletes a snapshot that failed or timed out and notifies CloudFix. This fixer keeps it, says so, and sends nothing to CloudFix.
- Checks: before deleting, the hosted fixer checks only that the volume is `available`. This fixer also checks the account, the region, attachments, type and size, refusal tags and infrastructure-code signs, runs AWS's dry run, reads the volume again before every write and the snapshot again before the archive and the delete.
- Each write is sent once and reconciled from AWS after a lost answer. The hosted fixer tries the archive up to five times and, if it still fails, stops before deleting the volume; this fixer sends it once, a refusal stops before the delete, and after a lost answer it reads the snapshot's tier status (`ec2:DescribeSnapshotTierStatus`, a read the hosted fixer does not make).
- Waiting: the hosted fixer waits for the snapshot up to 172,000 seconds (about two days) in one run. This fixer waits up to `--wait` minutes, exits 3, and the next run resumes.
- The snapshot: the hosted fixer keeps it, with no cleanup. This fixer keeps it until the person approves its cleanup or a retention date of at least a day has passed.
- The finding's age: the hosted fixer's runbook takes no finding date, so it checks none. This fixer refuses a finding made more than 24 hours before the plan.
- The deletion: the hosted fixer does not check it. This fixer reads the volume until AWS shows it gone.

## Permissions

`ec2:DescribeVolumes`, `ec2:DescribeSnapshots` and `ec2:DescribeSnapshotTierStatus` to read; `ec2:CreateSnapshot`, `ec2:CreateTags` (for the tags created with the snapshot), `ec2:ModifySnapshotTier` (st1, sc1 and standard only) and `ec2:DeleteVolume` to apply; `ec2:DeleteSnapshot` to clean up. `sts:GetCallerIdentity` needs none. The dry run checks `ec2:CreateSnapshot` and `ec2:DeleteVolume` before anything changes. It cannot check `ec2:ModifySnapshotTier`, which names a snapshot that does not exist yet, so `plan.json` lists it under `unchecked_permissions`. A missing permission shows when the archive is sent: AWS refuses it, the run stops there with the volume untouched, and the reason names the permission ("which no dry run checked"). Grant it, then run `apply` again; it checks the volume and the snapshot again before sending anything. `ec2:RestoreSnapshotTier` and `ec2:CreateVolume`, to get the data back, are the person's own: the fixer never sends them.

<!-- begin: generated by scripts/fix.py guide -->
## Commands

Placeholders: `<region>` the finding's region; `<volume-id>` the unattached volume; `<plan-id>` the plan's ID (`plan_id` in `plan.json`); `<execution-date>` the UTC date the change starts, as YYYY-MM-DD; `<tag-specifications>` the snapshot's tags as JSON, `[{"ResourceType":"snapshot","Tags":[...]}]`: the plan's four `cloudfix-ai:*` tags and the volume's settings (see *The snapshot's tags*); `plan.md` shows them filled in; `<snapshot-id>` the `SnapshotId` that step 4 returns; `<availability-zone>` the deleted volume's zone (the snapshot's `cloudfix-ai:volumeAvailabilityZone` tag); `<volume-type>` the deleted volume's type (the snapshot's `cloudfix-ai:volumeType` tag).
Add `--profile <profile>` to each command when you use a named AWS CLI profile.

### 1. Check the account

Runs: plan, apply, status, cleanup.

```sh
aws sts get-caller-identity --region <region>
```

- Check: `Account` is the account the finding is for; otherwise stop, the credentials point at another account.
- Permission: none (`sts:GetCallerIdentity` needs no permission)

### 2. Check the volume

Runs: plan, apply before each write, and status.

```sh
aws ec2 describe-volumes --volume-ids <volume-id> --region <region>
```

- Check: the volume exists in `<region>`; `State` is `available` and `Attachments` is empty; `VolumeType` and `Size` are the finding's; no `cloudfix:dontFixIt` tag, whatever its value; no sign of infrastructure code (see *Refusals*). Before each write, nothing differs from what the plan recorded.
- Permission: `ec2:DescribeVolumes`
- If it fails: `InvalidVolume.NotFound`: the volume is gone; nothing to change.

### 3. Dry-run the writes

Runs: apply, for each volume before its first write, until it passes.

```sh
aws ec2 create-snapshot --volume-id <volume-id> --description 'cloudfix-ai ebs-unattached recovery point, plan <plan-id>' --tag-specifications <tag-specifications> --region <region> --dry-run
aws ec2 delete-volume --volume-id <volume-id> --region <region> --dry-run
```

- Check: each answers `DryRunOperation` (allowed). `UnauthorizedOperation` means a permission is missing: stop, nothing has changed. Step 8 names a snapshot that does not exist yet, so its permission shows only when it is sent: `plan.json` lists it under `unchecked_permissions`.
- Permission: the permission of each write below

### 4. Create the recovery snapshot

Runs: apply.

```sh
aws ec2 create-snapshot --volume-id <volume-id> --description 'cloudfix-ai ebs-unattached recovery point, plan <plan-id>' --tag-specifications <tag-specifications> --region <region>
```

- Check: note the `SnapshotId` it returns. The tags are created with the snapshot, so it can be found by them even if this answer is lost.
- Permission: `ec2:CreateSnapshot`, and `ec2:CreateTags` for the tags created with it
- If it fails: nothing on the volume has changed. `SnapshotCreationPerVolumeRateExceeded` or `RequestLimitExceeded`: no snapshot was made, run it again later. A lost answer: do not send it again; find the snapshot with step 5.

### 5. Find the snapshot after a lost answer

Runs: apply, before step 4, and when the answer to step 4 was lost.

```sh
aws ec2 describe-snapshots --owner-ids self --filters '[{"Name":"tag:cloudfix-ai:planId","Values":["<plan-id>"]},{"Name":"tag:cloudfix-ai:originalResourceId","Values":["<volume-id>"]},{"Name":"volume-id","Values":["<volume-id>"]}]' --region <region>
```

- Check: use a snapshot only if its `VolumeId` is `<volume-id>` and its `StartTime` is no earlier than 15 minutes before the plan was made (`created_at` in `plan.json`). None after a few minutes: no snapshot was made, plan again.
- Permission: `ec2:DescribeSnapshots`

### 6. Wait for the snapshot

Runs: apply, every 15 seconds.

```sh
aws ec2 describe-snapshots --snapshot-ids <snapshot-id> --region <region>
```

- Check: `State` is `completed` before anything else is sent: until then the volume is never deleted. `error` stops the run, and the volume is kept.
- Permission: `ec2:DescribeSnapshots`

### 7. Check the snapshot again

Runs: apply, before steps 8 and 10; status; cleanup.

```sh
aws ec2 describe-snapshots --snapshot-ids <snapshot-id> --region <region>
```

- Check: it is the snapshot recorded: `VolumeId` `<volume-id>` and the tag `cloudfix-ai:planId` `<plan-id>`. Before steps 8 and 10 it is also `completed`, with a `StartTime` no earlier than 15 minutes before the plan was made and no more than 24 hours ago (a run resumed later may find the volume written to since, so the snapshot would miss it); otherwise send nothing more: the volume is kept. At status, a deleted volume is done only while its snapshot is also `completed`. Before cleanup, the volume is also `verified` and the snapshot not yet deleted; the snapshot's age does not matter there.
- Permission: `ec2:DescribeSnapshots`

### 8. Move the snapshot to the archive tier (st1, sc1 and standard volumes only)

Runs: apply, only for an st1, sc1 or standard volume, after steps 2 and 7 pass again.

```sh
aws ec2 modify-snapshot-tier --snapshot-id <snapshot-id> --storage-tier archive --region <region>
```

- Check: it answers with a `TieringStartTime`; AWS archives the snapshot in the background. An archived snapshot is billed for at least 90 days, and must be restored (step 14) before a volume can be made from it.
- Permission: `ec2:ModifySnapshotTier`
- If it fails: nothing on the volume has changed: any refusal stops the run before step 10, and the volume is untouched. `UnauthorizedOperation`: `ec2:ModifySnapshotTier` is missing (no dry run checks it; the reason names it): grant it, then run `apply` again. A lost answer: do not send it again; step 9 shows whether AWS took it.

### 9. Check the archive (st1, sc1 and standard volumes only)

Runs: apply, when the answer to step 8 was lost; status.

```sh
aws ec2 describe-snapshot-tier-status --filters '[{"Name":"snapshot-id","Values":["<snapshot-id>"]}]' --region <region>
```

- Check: `StorageTier` `archive`, or `LastTieringOperationStatus` `archival-in-progress` or `archival-completed`: AWS took it, go on to step 10. `archival-failed`: the snapshot stays in the standard tier; stop, the volume is kept. Neither a few minutes after a lost answer: AWS did not take it; stop, the volume is kept.
- Permission: `ec2:DescribeSnapshotTierStatus`

### 10. Delete the volume

Runs: apply, once the snapshot is `completed` (for st1, sc1 and standard, once AWS took step 8), after steps 2 and 7 pass again.

```sh
aws ec2 delete-volume --volume-id <volume-id> --region <region>
```

- Check: it answers without an error. From here the snapshot is the only copy of the volume's data.
- Permission: `ec2:DeleteVolume`
- If it fails: `VolumeInUse`: the volume was attached meanwhile and nothing was deleted; plan again. `RequestLimitExceeded`: nothing was deleted, run it again later. A lost answer: do not send it again; step 11 shows whether AWS deleted it.

### 11. Verify the deletion

Runs: apply, every 15 seconds after step 10.

```sh
aws ec2 describe-volumes --volume-ids <volume-id> --region <region>
```

- Check: `InvalidVolume.NotFound`, or `State` `deleted`: the volume is deleted. `deleting`: wait. Still there a few minutes after step 10: AWS did not delete it; stop, the snapshot is kept.
- Permission: `ec2:DescribeVolumes`

### 12. Dry-run the delete

Runs: cleanup, before the delete.

```sh
aws ec2 delete-snapshot --snapshot-id <snapshot-id> --region <region> --dry-run
```

- Check: `DryRunOperation`; `UnauthorizedOperation`: stop, nothing is deleted.
- Permission: `ec2:DeleteSnapshot`

### 13. Delete the recovery snapshot

Runs: cleanup, after its own approval or once the retention date has passed.

```sh
aws ec2 delete-snapshot --snapshot-id <snapshot-id> --region <region>
```

- Check: it answers without an error. After this the deleted volume cannot be recovered. An archived snapshot deleted less than 90 days after its archiving is billed for the rest of the 90 days.
- Permission: `ec2:DeleteSnapshot`

### 14. Restore an archived snapshot (by hand)

Runs: by hand, only to get back the data of an st1, sc1 or standard volume; the fixer never sends it.

```sh
aws ec2 restore-snapshot-tier --snapshot-id <snapshot-id> --permanent-restore --region <region>
```

- Check: for a restore that ends by itself, give `--temporary-restore-days` and a number of days instead of `--permanent-restore`. It takes up to 72 hours: step 9 shows `permanent-restore-completed` or `temporary-restore-completed` when it is done. AWS bills the data restored, and a permanent restore within 90 days of the archiving is billed for the rest of them.
- Permission: `ec2:RestoreSnapshotTier` (the fixer never sends it)

### 15. Make a new volume from the snapshot (by hand)

Runs: by hand, only to get the data back; the fixer never sends it.

```sh
aws ec2 create-volume --snapshot-id <snapshot-id> --availability-zone <availability-zone> --volume-type <volume-type> --region <region>
```

- Check: the snapshot is in the standard tier (an archived one is restored first, step 14). For gp3, io1 and io2 add `--iops` with the snapshot's `cloudfix-ai:volumeIops` tag, and for gp3 `--throughput` with its `cloudfix-ai:volumeThroughput` tag; the size is the snapshot's. The volume made is a new volume, with a new volume ID: attach it and change whatever named the old one. The old volume's own tags are in `execution.json` (`volume_before`).
- Permission: `ec2:CreateVolume` (the fixer never sends it)

## States and recovery

| State | What it means | What to do |
| --- | --- | --- |
| `planned` | Approved, nothing sent yet; or AWS refused the first write, so nothing changed. | Run `apply` again. |
| `snapshot_requested` | The snapshot was requested; the volume is unchanged. | Run `apply` again: it waits for the snapshot, or finds it after a lost answer. |
| `snapshot_completed` | The recovery snapshot is complete; the volume is unchanged. | Run `apply` again: it checks the volume and the snapshot, archives the snapshot of an st1, sc1 or standard volume, then deletes the volume. |
| `archive_requested` | The snapshot's move to the archive tier was requested; the volume is unchanged. | Run `apply` again: it confirms AWS took the archive, or finds it after a lost answer, then deletes the volume. |
| `delete_requested` | The volume's deletion was requested; the snapshot is complete. | Run `apply` again: it confirms that AWS deleted the volume. |
| `verified` | The volume is deleted. Its snapshot is kept, and billed, as the recovery point until cleanup. | Run `cleanup` after approving it, or once the retention date has passed. To get the data back: a new volume from the snapshot (step 15; an archived snapshot is restored first, step 14, which takes up to 72 hours), with a new volume ID. |
| `failed` | A write's answer was lost and AWS shows no sign of it, or AWS failed a step; the volume was not deleted. Read `reason`. | Run `status`, then plan again. Nothing is sent again from this record. |
| `stopped` | The volume or its snapshot changed since the plan, so nothing more was sent; the volume was not deleted. | Run `status`, then plan again. |
<!-- end: generated -->
