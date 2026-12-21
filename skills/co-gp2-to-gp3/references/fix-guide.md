# Fix guide: gp2 to gp3

`scripts/fix.py` applies the change the assessment recommends for a gp2 volume: gp3 with the finding's IOPS and throughput, size unchanged. It is the change CloudFix's own gp2 fixer makes, made more safely for a person who runs it alone. This guide lists every AWS CLI command it runs, in order, so you can read what it will do before anything runs, or follow it by hand without Python.

## When to use the fixer

Use it after an assessment of this skill recommends a volume and the person responsible for the account wants the change made now. The agent runs `fix.py plan` (reads only), shows the person `plan.md`, and runs `fix.py apply` only after the person approves that plan in the chat. `apply` and `cleanup` of one plan hold a lock (`execution.json.lock` beside the plan): a second run of the same plan while one is running is refused, and sends nothing. Two different plans are not locked against each other, so run one fixer at a time per volume: the checks below catch many collisions, but two runs at once can both pass them.

The fixer needs Python 3.9 or later and AWS CLI v2, as the assessment script does; AWS CloudShell has both. `apply` and `cleanup` also need the file lock of macOS and Linux (`fcntl`); on Windows they refuse to run. It uses the person's own AWS credentials and sends nothing to CloudFix.

## What the fixer does

1. `plan` checks the account, the region and each volume live, and writes `plan.json` and `plan.md`: what changes, the snapshot it keeps, the estimate and when the finding was made, and the commands below filled in for each volume. It prints the plan's SHA-256. If a read gets no answer (a throttle, a server error), `plan` writes nothing and exits 3: run the same command again later; the same `--out` folder is still empty, so it can be used again.
2. `apply --plan <dir>/plan.json --approve <SHA-256> --approval-text-file - <<'CLOUDFIX_APPROVAL_END'`, followed by the person's words and a line `CLOUDFIX_APPROVAL_END`, checks that the plan is the one approved and not older than 24 hours, checks the volume again, runs AWS's dry run of each write, then snapshots the volume, waits for the snapshot, changes the volume to gp3, waits for the modification to complete, verifies the settings and tags the volume. It records each step in `execution.json` before going on, so running `apply` again continues where it stopped without repeating a write. Exit 3 means "still in progress, run it again"; a modification can take hours. The quoted heredoc passes the person's words to the fixer unchanged; inside `"..."` the shell would expand `$` and backticks in them. If a line of their words is exactly the end word, the words would end there: choose another end word, on both lines.
3. `status` reports, from AWS and `execution.json` only, where the run is and what to do next. Before approval it exits 3, with the person's approval as the next action: running it again does not help. A verified volume is `done` only while AWS shows it at the target and still has its recovery snapshot: a read of either that fails exits 3 (or 1 when the error will not clear, with the read to fix as the next action), and a volume AWS shows changed back or deleted, or a recovery snapshot AWS no longer has, exits 1 with the reason. A delete of the recovery snapshot whose answer was lost, or that a stopped cleanup left out, may have reached AWS: status exits 3, and the next action is to run `cleanup` again, which reconciles it from AWS. If the account check itself gets no answer, a throttle or a server error, `apply`, `status` and `cleanup` change and read nothing, exit 3 and list the volumes as `plan.json` and `execution.json` record them; any other error from it (a denial, expired or missing credentials) exits 1 with the same list, and once the plan is approved the next action is to fix the credentials.
4. `cleanup` deletes the recovery snapshot of a verified volume, after the person approves the cleanup (their words through `--approval-text-file -`, as for `apply`) or once the retention date set at approval (`--keep-snapshot-days`) has passed. The date is set with the first approval: a resumed `apply` keeps it and refuses another `--keep-snapshot-days` value. It first reads the recorded snapshot, so a delete whose answer was lost is recorded as done when AWS no longer has it (this read needs no approval), then reads the volume, and deletes nothing unless AWS shows it gp3 at the target: otherwise the snapshot is the only way back. Nothing runs it on its own: the snapshot stays, and is billed, until someone runs it.

## What a run by hand loses

Following the commands below by hand makes the same change, but it keeps no progress record, so it cannot resume without the risk of repeating a step, and no approval is matched to a plan. Before each write, run the checks yourself: the account (step 1), the volume (step 2) and no modification under way (step 3). After a timeout or an answer you did not see, look before you send anything again: step 6 finds a snapshot, step 9 a modification.

## Refusals

The fixer changes nothing, and the change proposal stays the route, when:

- the credentials are for another account than the finding's, or the volume is not in the finding's region;
- the assessment did not recommend the volume, or its target is outside AWS's gp3 limits (3,000 to 80,000 IOPS and at most 500 per GiB; 125 to 2,000 MiB/s and at most 0.25 MiB/s per IOPS);
- the volume no longer exists, is no longer gp2, is not `in-use` or `available`, or its size differs from the finding's;
- the target's IOPS is below the volume's gp2 IOPS, or its throughput is below the finder's gp2 throughput (the gp2 IOPS / 4, at most 250 MiB/s, at least 125 MiB/s; for a volume from 171 to 332 GiB, the 250 MiB/s it can burst to). The assessment's targets always meet this; a finding made by hand or elsewhere may not;
- its most recent modification is not `completed`;
- it carries the `cloudfix:dontFixIt` tag, whatever its value;
- it carries a sign of infrastructure code: the tag `aws:cloudformation:stack-name`; a tag key starting `pulumi:`; a `managedby`, `managed-by` or `managed_by` tag (any case) whose value names terraform, opentofu, pulumi, cloudformation, cdk, crossplane, kubernetes or ansible; a `terraform` tag; `kubernetes.io/created-for/pvc/name`; or `ebs.csi.aws.com/cluster`. Change such a volume in its code. Infrastructure code that leaves none of these signs is not detected: if code manages the volume, the next deployment may change it back.

Before its first write, `apply` stops (`stopped`) if the volume differs in any way from what the plan recorded, and plans nothing on its own: plan again. After the snapshot, only the refusals above and a modification under way stop it before the change to gp3: a volume detached, attached or retagged after the snapshot (without a refusal tag) is still changed. A volume already gp3 at the target when planned is reported done by `plan`, and `apply` leaves it alone; one that `apply` finds already at the target is recorded `verified`, with no write.

## Recovery

- Until the modification is submitted, the volume is unchanged; the snapshot alone was made.
- AWS cannot cancel a submitted modification. Going back from gp3 is a second modification (to gp2, with `aws ec2 modify-volume --volume-type gp2`), not an undo, and AWS allows at most four modifications of a volume in a rolling 24 hours, with each one completed before the next.
- Restoring the snapshot gives a new volume, with a new volume ID, which you attach in place of the old one; it does not change the existing volume.
- A lost answer is reconciled from AWS: the snapshot is found by its `cloudfix-ai:planId` tag, the modification by its target. If AWS shows nothing, the volume is `failed`: nothing was made, plan again.
- AWS refusing a write (a permission, a limit) changes nothing: the volume keeps its state, and `apply` sends the write again on the next run, after the checks. A dry run that AWS denies is refused: grant the permission it names. Any other error from a dry run fails with AWS's reason. A throttle (`RequestLimitExceeded`, `Throttling`) or AWS's own retry-later limit exits 3: run it again later. A bare `5xx` status with no AWS error (a proxy's answer) is a lost answer, reconciled like a timeout.
- A failed read changes nothing. A throttle, a server error or no answer exits 3: run it again. Any other error (a denial, a parameter AWS or the CLI rejects, missing credentials) gives the same answer on every run, so `apply` exits 1 with the reason: read it before running anything again. The same holds for a write the AWS CLI did not send.
- Until a first write has reached AWS, the plan's 24 hours still apply; after them, plan again. A volume of a started plan with no write of its own that may have reached AWS when the 24 hours end gets none: it moves to `stopped`, and needs a new plan.

## Differences from CloudFix's hosted gp2 fixer

- The snapshot is kept until `cleanup` runs, after its own approval or once the retention date set at approval has passed; the hosted fixer deletes it once the change succeeds.
- The fixer sends no message to CloudFix; the hosted fixer notifies CloudFix when the change fails.
- Before the first write it checks more than the volume's type (the account and region, size, state, refusal tags, infrastructure-code signs, a modification under way, any difference from the plan) and runs AWS's dry run of each write.
- Each write is sent once and reconciled from AWS after a lost answer; the hosted fixer tries creating the snapshot up to ten times, 15 seconds apart, and retries the change of type once. `SnapshotCreationPerVolumeRateExceeded` means no snapshot was made: `apply` exits 3, to be run again later.
- Its tags are `cloudfix-ai:*`, so hosted CloudFix does not count the change as its own.

## Permissions

`ec2:DescribeVolumes`, `ec2:DescribeVolumesModifications` and `ec2:DescribeSnapshots` to read; `ec2:CreateSnapshot`, `ec2:CreateTags` and `ec2:ModifyVolume` to apply; `ec2:DeleteSnapshot` to clean up. `sts:GetCallerIdentity` needs none. Every write is an EC2 call with a dry run, so the dry run checks each operation before anything changes. The `CreateTags` dry run is on the volume, and the `CreateSnapshot` dry run checks the tags created with the snapshot. Tagging the existing snapshot (step 12, only for a tag the snapshot lacks) has no dry run of its own: a policy that allows `ec2:CreateTags` on a snapshot only as it is created (the `ec2:CreateAction` condition) passes the dry run and is refused at step 12, after the change is made; only the snapshot's tags are then missing.

<!-- begin: generated by scripts/fix.py guide -->
## Commands

Placeholders: `<region>` the finding's region; `<volume-id>` the gp2 volume; `<iops>` the finding's gp3 IOPS; `<throughput>` the finding's gp3 throughput in MiB/s; `<plan-id>` the plan's ID (`plan_id` in `plan.json`); `<execution-date>` the UTC date the change starts, as YYYY-MM-DD; `<snapshot-id>` the `SnapshotId` that step 5 returns.
Add `--profile <profile>` to each command when you use a named AWS CLI profile.

### 1. Check the account

Runs: plan, apply, status, cleanup.

```sh
aws sts get-caller-identity --region <region>
```

- Check: `Account` is the account the finding is for; otherwise stop, the credentials point at another account.
- Permission: none (`sts:GetCallerIdentity` needs no permission)

### 2. Check the volume

Runs: plan, apply before each write, status, and cleanup before the delete.

```sh
aws ec2 describe-volumes --volume-ids <volume-id> --region <region>
```

- Check: the volume exists in `<region>`; `VolumeType` is `gp2`; `State` is `in-use` or `available`; `Size` is the finding's size; the target's IOPS and throughput are not below the volume's (see *Refusals*); no `cloudfix:dontFixIt` tag, whatever its value; no sign of infrastructure code (see *Refusals*). Before the first write, nothing differs from what the plan recorded. A volume already gp3 at `<iops>` IOPS and `<throughput>` MiB/s is done: change nothing.
- Permission: `ec2:DescribeVolumes`
- If it fails: `InvalidVolume.NotFound`: the volume is gone; nothing to change.

### 3. Check that no modification is under way

Runs: plan, apply before each write, and status.

```sh
aws ec2 describe-volumes-modifications --volume-ids <volume-id> --region <region>
```

- Check: the most recent modification, if any, has `ModificationState` `completed`; `InvalidVolumeModification.NotFound` means there is none.
- Permission: `ec2:DescribeVolumesModifications`

### 4. Dry-run the writes

Runs: apply, for each volume before its first write, until it passes.

```sh
aws ec2 create-snapshot --volume-id <volume-id> --description 'cloudfix-ai gp2-to-gp3 recovery point, plan <plan-id>' --tag-specifications '[{"ResourceType":"snapshot","Tags":[{"Key":"cloudfix-ai:fixer","Value":"gp2-to-gp3"},{"Key":"cloudfix-ai:originalResourceId","Value":"<volume-id>"},{"Key":"cloudfix-ai:planId","Value":"<plan-id>"},{"Key":"cloudfix-ai:executionDate","Value":"<execution-date>"}]}]' --region <region> --dry-run
aws ec2 modify-volume --volume-id <volume-id> --volume-type gp3 --iops <iops> --throughput <throughput> --region <region> --dry-run
aws ec2 create-tags --resources <volume-id> --tags '[{"Key":"cloudfix-ai:fixer","Value":"gp2-to-gp3"},{"Key":"cloudfix-ai:originalResourceId","Value":"<volume-id>"},{"Key":"cloudfix-ai:planId","Value":"<plan-id>"},{"Key":"cloudfix-ai:executionDate","Value":"<execution-date>"}]' --region <region> --dry-run
```

- Check: each answers `DryRunOperation` (allowed). `UnauthorizedOperation` means a permission is missing; any other error is AWS's reason to read. Either way stop: nothing has changed.
- Permission: the permission of each write below

### 5. Create the recovery snapshot

Runs: apply.

```sh
aws ec2 create-snapshot --volume-id <volume-id> --description 'cloudfix-ai gp2-to-gp3 recovery point, plan <plan-id>' --tag-specifications '[{"ResourceType":"snapshot","Tags":[{"Key":"cloudfix-ai:fixer","Value":"gp2-to-gp3"},{"Key":"cloudfix-ai:originalResourceId","Value":"<volume-id>"},{"Key":"cloudfix-ai:planId","Value":"<plan-id>"},{"Key":"cloudfix-ai:executionDate","Value":"<execution-date>"}]}]' --region <region>
```

- Check: note the `SnapshotId` it returns. The tags are created with the snapshot, so it can be found by them even if this answer is lost.
- Permission: `ec2:CreateSnapshot`, and `ec2:CreateTags` for the tags created with it
- If it fails: nothing on the volume has changed. `SnapshotCreationPerVolumeRateExceeded`: no snapshot was made, run it again later. A lost answer: do not send it again; find the snapshot with step 6.

### 6. Find the snapshot after a lost answer

Runs: apply, before step 5, and when the answer to step 5 was lost.

```sh
aws ec2 describe-snapshots --owner-ids self --filters '[{"Name":"tag:cloudfix-ai:planId","Values":["<plan-id>"]},{"Name":"tag:cloudfix-ai:originalResourceId","Values":["<volume-id>"]},{"Name":"volume-id","Values":["<volume-id>"]}]' --region <region>
```

- Check: use a snapshot only if its `VolumeId` is `<volume-id>` and its `StartTime` is no earlier than 15 minutes before the plan was made (`created_at` in `plan.json`). None after a few minutes: no snapshot was made, plan again.
- Permission: `ec2:DescribeSnapshots`

### 7. Wait for the snapshot

Runs: apply, every 15 seconds, and again before step 8 in a run that resumes after the snapshot completed.

```sh
aws ec2 describe-snapshots --snapshot-ids <snapshot-id> --region <region>
```

- Check: `State` is `completed` before the volume is changed; `error` fails the volume, and the run goes on with the other volumes. Before step 8 in a resumed run, the snapshot must still exist, be `completed` and be of this volume; otherwise the volume fails, unchanged.
- Permission: `ec2:DescribeSnapshots`

### 8. Change the volume to gp3

Runs: apply, after steps 7, 2 and 3 pass again.

```sh
aws ec2 modify-volume --volume-id <volume-id> --volume-type gp3 --iops <iops> --throughput <throughput> --region <region>
```

- Check: it answers with a `VolumeModification`; AWS cannot cancel it once submitted.
- Permission: `ec2:ModifyVolume`
- If it fails: `VolumeModificationRateExceeded`: nothing changed; AWS names when the next modification is allowed, run it again then. A lost answer: do not send it again; step 9 shows whether AWS accepted it.

### 9. Wait for the modification

Runs: apply, every 15 seconds.

```sh
aws ec2 describe-volumes-modifications --volume-ids <volume-id> --region <region>
```

- Check: the modification started after the plan was made (allow 15 minutes for clock differences), with `TargetVolumeType` `gp3`, `TargetIops` `<iops>` and `TargetThroughput` `<throughput>`. Wait until its `ModificationState` is `completed`: `modifying`, then `optimizing`, can take hours. After a lost answer, no such modification means nothing changed: plan again.
- Permission: `ec2:DescribeVolumesModifications`
- If it fails: `failed`: AWS kept the volume as it was; plan again.

### 10. Verify the volume

Runs: apply.

```sh
aws ec2 describe-volumes --volume-ids <volume-id> --region <region>
```

- Check: `VolumeType` is `gp3`, `Iops` is `<iops>` and `Throughput` is `<throughput>`.
- Permission: `ec2:DescribeVolumes`

### 11. Tag the volume

Runs: apply, once verified.

```sh
aws ec2 create-tags --resources <volume-id> --tags '[{"Key":"cloudfix-ai:fixer","Value":"gp2-to-gp3"},{"Key":"cloudfix-ai:originalResourceId","Value":"<volume-id>"},{"Key":"cloudfix-ai:planId","Value":"<plan-id>"},{"Key":"cloudfix-ai:executionDate","Value":"<execution-date>"}]' --region <region>
```

- Check: the volume carries the four `cloudfix-ai:*` tags.
- Permission: `ec2:CreateTags`
- If it fails: the change is made; only the tags are missing. Sending it again is safe.

### 12. Tag the snapshot

Runs: apply, only for a tag the snapshot lacks.

```sh
aws ec2 create-tags --resources <snapshot-id> --tags '[{"Key":"cloudfix-ai:fixer","Value":"gp2-to-gp3"},{"Key":"cloudfix-ai:originalResourceId","Value":"<volume-id>"},{"Key":"cloudfix-ai:planId","Value":"<plan-id>"},{"Key":"cloudfix-ai:executionDate","Value":"<execution-date>"}]' --region <region>
```

- Check: the snapshot carries the four `cloudfix-ai:*` tags.
- Permission: `ec2:CreateTags`

### 13. Check the snapshot before deleting it

Runs: status, and cleanup before the delete.

```sh
aws ec2 describe-snapshots --snapshot-ids <snapshot-id> --region <region>
```

- Check: the volume is `verified`, and step 2 shows it gp3 at `<iops>` IOPS and `<throughput>` MiB/s; the snapshot is the one recorded and not yet deleted; its tag `cloudfix-ai:planId` is `<plan-id>` and its `VolumeId` is `<volume-id>`. Otherwise delete nothing.
- Permission: `ec2:DescribeSnapshots`

### 14. Dry-run the delete

Runs: cleanup, before the delete.

```sh
aws ec2 delete-snapshot --snapshot-id <snapshot-id> --region <region> --dry-run
```

- Check: `DryRunOperation`; `UnauthorizedOperation`: stop, nothing is deleted.
- Permission: `ec2:DeleteSnapshot`

### 15. Delete the recovery snapshot

Runs: cleanup, after its own approval or once the retention date has passed.

```sh
aws ec2 delete-snapshot --snapshot-id <snapshot-id> --region <region>
```

- Check: it answers without an error. After this the volume has no recovery point.
- Permission: `ec2:DeleteSnapshot`

## States and recovery

| State | What it means | What to do |
| --- | --- | --- |
| `planned` | Approved, nothing sent yet; or AWS refused the first write, so nothing changed. | Run `apply` again. |
| `snapshot_requested` | The snapshot was requested; the volume is unchanged. | Run `apply` again: it waits for the snapshot, or finds it after a lost answer. |
| `snapshot_completed` | The recovery snapshot exists; the volume is unchanged. | Run `apply` again: it checks the volume and changes it. |
| `modification_submitted` | The change to gp3 was submitted. AWS cannot cancel it. | Run `apply` again: it waits for the modification. |
| `optimizing` | The volume already works as gp3; AWS is still optimizing it. | Run `apply` again later; this can take hours. |
| `completed` | AWS finished the modification; it is not yet verified and tagged. | Run `apply` again. |
| `verified` | The volume is gp3 at the target. The snapshot is kept, and billed, until cleanup. | Run `cleanup` after approving it, or once the retention date has passed. To go back: a second modification to gp2 (it counts toward AWS's limit of four in 24 hours), or a new volume from the snapshot, which has a new volume ID. |
| `failed` | A write's answer was lost and AWS shows no sign of it, or AWS failed the step. Read `reason`. | Run `status`, then plan again. Nothing is sent again from this record. |
| `stopped` | The volume changed since the plan, or the plan expired before anything was sent for it, so nothing more was sent. | Run `status`, then plan again. |
<!-- end: generated -->
