# Fix guide: gp3 to st1 or sc1

`scripts/fix.py` applies the change a saved Agent API answer of this skill recommends for a gp3 volume: the type the finding names, `st1` or `sc1`, at the finding's size. A volume smaller than 125 GiB, the least an st1 or sc1 volume can be, grows to the finding's size in the same modification. It is the change CloudFix's own gp3-to-st1 fixer makes, made more safely for a person who runs it alone. This guide lists every AWS CLI command it runs, in order, so you can read what it will do before anything runs, or follow it by hand without Python.

## When to use the fixer

Use it after the Agent API recommends a volume and the person responsible for the account wants the change made now. The finding is the restored response of the run (`<run>/response-EbsRetypeGp3ToSt1-<n>.json`, which `collect.py restore` writes, with the real identifiers). The answer under `<run>/answers/` holds aliases in place of the identifiers, and the fixer refuses it. The agent runs `fix.py plan` (reads only), shows the person `plan.md`, and runs `fix.py apply` only after the person approves that plan in the chat. Run one fixer at a time per volume: the checks below catch many collisions, but two runs at once can both pass them.

st1 and sc1 are hard disk volumes, made for large sequential reads and writes; small random reads and writes are much slower on them than on gp3. The finding judged the volume's recent use; the person approving should know what runs on it now.

The fixer needs Python 3.9 or later and AWS CLI v2, as AWS CloudShell has. It uses the person's own AWS credentials and sends nothing to CloudFix.

## What the fixer does

1. `plan` checks the account, the region and each volume live, and writes `plan.json` and `plan.md`: what changes, the target's baseline and burst throughput at its size beside the volume's present throughput and IOPS, whether the volume grows, the snapshot it keeps, the estimate and when the finding was made, and the commands below filled in for each volume. It prints the plan's SHA-256. If a read gets no answer (a throttle, a server error), `plan` writes nothing and exits 3: run the same command again later; the same `--out` folder is still empty, so it can be used again.
2. `apply --plan <dir>/plan.json --approve <SHA-256> --approval-text-file - <<'CLOUDFIX_APPROVAL_END'`, followed by the person's words and a line `CLOUDFIX_APPROVAL_END`, checks that the plan is the one approved and not older than 24 hours, checks the volume again, runs AWS's dry run of each write, then snapshots the volume, waits for the snapshot, changes the volume's type and size in one modification, waits for the modification to complete, verifies the type and size and tags the volume. It records each step in `execution.json` before going on, so running `apply` again continues where it stopped without repeating a write. Exit 3 means "still in progress, run it again"; a modification can take hours. The quoted heredoc passes the person's words to the fixer unchanged; inside `"..."` the shell would expand `$` and backticks in them. If a line of their words is exactly the end word, the words would end there: choose another end word, on both lines.
3. `status` reports, from AWS and `execution.json` only, where the run is and what to do next. A verified volume is `done` only while AWS shows it at the planned type and size and shows its recovery snapshot, until cleanup deletes it, as this plan's completed snapshot of it: otherwise it is `failed`; a read that fails is `failed`, or in progress when a later read may succeed (a throttle, a server error). A delete of the recovery snapshot whose answer was lost, or that a stopped cleanup left out, may have reached AWS: status exits 3, and the next action is to run `cleanup` again, which reconciles it from AWS.
4. `cleanup` deletes the recovery snapshot of a verified volume, after the person approves the cleanup or once the retention date set at approval (`--keep-snapshot-days`) has passed. The date is set with the first approval: a resumed `apply` keeps it and refuses another `--keep-snapshot-days` value. It first reads the recorded snapshot, so a delete whose answer was lost is recorded as done when AWS no longer has it (this read needs no approval), then reads the volume, and deletes nothing unless AWS shows it at the planned type and size: otherwise the snapshot is the only way back. A cleanup after the snapshot was deleted has nothing to do: it exits 0 and sends nothing. Nothing runs it on its own: the snapshot stays, and is billed, until someone runs it.

## What a run by hand loses

Following the commands below by hand makes the same change, but it keeps no progress record, so it cannot resume without the risk of repeating a step, and no approval is matched to a plan. Before each write, run the checks yourself: the account (step 1), the volume (step 2), the instance it is attached to (step 3) and no modification under way (step 4). After a timeout or an answer you did not see, look before you send anything again: step 7 finds a snapshot, step 10 a modification. A modification sent twice uses two of the volume's four modifications a day.

## Refusals

The fixer changes nothing, and the change proposal stays the route, when:

- the credentials are for another account than the finding's, or the volume is not in the finding's region;
- the finding was made more than 24 hours before the plan: the live check reads the volume as it is now, not how busy it has become since the finding; run the assessment again;
- the Agent API did not recommend the volume, or its recommendation is not `retype_volume` of this `VolumeId` to `st1` or `sc1` at a whole `Size` of 125 to 16,384 GiB;
- the volume no longer exists, is no longer gp3, is not `in-use` or `available`, or is larger than the finding's size (a volume cannot shrink);
- it has Multi-Attach enabled, or AWS does not say that Multi-Attach is off: st1 and sc1 do not support it;
- it is the root volume of the instance it is attached to (its `Device` is the instance's `RootDeviceName`): st1 and sc1 cannot be a boot volume. An attached instance that cannot be found, or that names no root device, is refused too; one that cannot be read is not checked, so nothing is changed;
- its most recent modification is not `completed`;
- it carries the `cloudfix:dontFixIt` tag, whatever its value;
- it carries a sign of infrastructure code: the tag `aws:cloudformation:stack-name`; a tag key starting `pulumi:`; a `managedby`, `managed-by` or `managed_by` tag (any case) whose value names terraform, opentofu, pulumi, cloudformation, cdk, crossplane, kubernetes or ansible; a `terraform` tag; `kubernetes.io/created-for/pvc/name`; or `ebs.csi.aws.com/cluster`. Change such a volume in its code. Infrastructure code that leaves none of these signs is not detected: if code manages the volume, the next deployment may change it back.

After approval, `apply` stops (`stopped`) if the volume differs in any way from what the plan recorded, its attachment included, when it checks before the snapshot and again before the modification (a volume moved to another instance while the snapshot ran is not modified), and plans nothing on its own: plan again. A volume already at the finding's type and size is reported done, with no write.

## Recovery

- Until the modification is submitted, the volume is unchanged; the snapshot alone was made.
- AWS cannot cancel a submitted modification. A volume that grew cannot shrink: going back is a second modification to gp3 at the volume's present size with the IOPS and throughput the plan recorded (`current.iops` and `current.throughput` in `plan.json`; `plan.md`, and `status` once the modification was sent, print it filled in: `aws ec2 modify-volume --volume-id <volume-id> --volume-type gp3 --iops <iops> --throughput <throughput> --region <region>`), not an undo; without `--iops` and `--throughput` AWS sets 3,000 IOPS and 125 MiB/s. gp3 at that size may cost more than the volume did before. AWS allows at most four modifications of a volume in a rolling 24 hours, with each one completed before the next.
- Growing the volume does not grow its file system: extend the file system to use the new space; until then the volume holds what it held.
- Restoring the snapshot gives a new volume, with a new volume ID and the snapshot's size and data, which you attach in place of the old one; it does not change the existing volume, and it does not undo the growth of the old one.
- A lost answer is reconciled from AWS: the snapshot is found by its `cloudfix-ai:planId` tag, the modification by its target type and size. If AWS shows nothing, the volume is `failed`: nothing was made, plan again.
- AWS refusing a write (a permission, a limit, a throttle such as `RequestLimitExceeded`) changes nothing: the volume keeps its state, and `apply` sends the write again on the next run, after the checks. Until a first write has reached AWS, the plan's 24 hours still apply; after them, plan again.

## Differences from CloudFix's hosted gp3-to-st1 fixer

- The snapshot is kept until its cleanup is approved; the hosted fixer deletes it once the change succeeds, unless its `DisableSnapshotDeletion` option is set. The snapshot is tagged as it is created, so it can be found after a lost answer; the hosted fixer tags it once it completes.
- One modification changes the type and, where the finding's size is larger, the size; the hosted fixer grows the volume in a first modification, waits, then changes the type in a second, so it uses two of the volume's four modifications a day.
- The type is the one the finding names, `st1` or `sc1`. A volume already of that type and at the finding's size is done; one of another type, or at another size, is refused. The hosted fixer counts any st1 or sc1 volume as done.
- Before the first write it checks more than the hosted fixer (the account and region, the volume's type, size and state, Multi-Attach, a root volume, refusal tags, infrastructure-code signs, a modification under way, any difference from the plan) and runs AWS's dry run of each write. The root-volume check reads the instance with `ec2:DescribeInstances`, which the hosted fixer's permissions do not include.
- Each write is sent once and reconciled from AWS after a lost answer; the hosted fixer tries creating the snapshot up to ten times, 15 seconds apart, while AWS answers `SnapshotCreationPerVolumeRateExceeded`, and sends the change of type a second time when the first does not complete. `SnapshotCreationPerVolumeRateExceeded` and `VolumeModificationRateExceeded` mean nothing was made: `apply` exits 3, to be run again later.
- It refuses a finding made more than 24 hours before the plan; the hosted fixer's runbook takes no finding date, so it checks none.
- The fixer sends no message to CloudFix; the hosted fixer notifies CloudFix when the change fails.
- Its tags are `cloudfix-ai:*`, so hosted CloudFix does not count the change as its own.

## Permissions

`ec2:DescribeVolumes`, `ec2:DescribeInstances`, `ec2:DescribeVolumesModifications` and `ec2:DescribeSnapshots` to read; `ec2:CreateSnapshot`, `ec2:CreateTags` and `ec2:ModifyVolume` to apply; `ec2:DeleteSnapshot` to clean up. `sts:GetCallerIdentity` needs none. Every write is an EC2 call with a dry run, so the dry run checks each one before anything changes.

<!-- begin: generated by scripts/fix.py guide -->
## Commands

Placeholders: `<region>` the finding's region; `<volume-id>` the gp3 volume; `<volume-type>` the finding's target type, `st1` or `sc1`; `<size>` the finding's target size in GiB, at least the volume's size and at least 125; `<instance-id>` the `InstanceId` of the volume's attachment, from step 2; `<plan-id>` the plan's ID (`plan_id` in `plan.json`); `<execution-date>` the UTC date the change starts, as YYYY-MM-DD; `<snapshot-id>` the `SnapshotId` that step 6 returns.
Add `--profile <profile>` to each command when you use a named AWS CLI profile.

### 1. Check the account

Runs: plan, apply, status, cleanup.

```sh
aws sts get-caller-identity --region <region>
```

- Check: `Account` is the account the finding is for; otherwise stop, the credentials point at another account.
- Permission: none (`sts:GetCallerIdentity` needs no permission)

### 2. Check the volume

Runs: plan, apply before the snapshot and before the modification, status, and cleanup before the delete.

```sh
aws ec2 describe-volumes --volume-ids <volume-id> --region <region>
```

- Check: the volume exists in `<region>`; `VolumeType` is `gp3`; `State` is `in-use` or `available`; `MultiAttachEnabled` is false; `Size` is at most `<size>` (a volume cannot shrink); no `cloudfix:dontFixIt` tag, whatever its value; no sign of infrastructure code (see *Refusals*). Before the snapshot and again before the modification, nothing differs from what the plan recorded, the attachment included. A volume already `<volume-type>` at `<size>` GiB is done: change nothing.
- Permission: `ec2:DescribeVolumes`
- If it fails: `InvalidVolume.NotFound`: the volume is gone; nothing to change.

### 3. Check that the volume is not a root volume

Runs: plan, and apply before the snapshot and before the modification, for an attached volume.

```sh
aws ec2 describe-instances --instance-ids <instance-id> --region <region>
```

- Check: the attachment's `Device` (step 2) is not the instance's `RootDeviceName`: st1 and sc1 cannot be a boot volume. An instance that cannot be read, or names no root device, stops the change.
- Permission: `ec2:DescribeInstances`

### 4. Check that no modification is under way

Runs: plan, apply before the snapshot and before the modification, and status.

```sh
aws ec2 describe-volumes-modifications --volume-ids <volume-id> --region <region>
```

- Check: the most recent modification, if any, has `ModificationState` `completed`; `InvalidVolumeModification.NotFound` means there is none.
- Permission: `ec2:DescribeVolumesModifications`

### 5. Dry-run the writes

Runs: apply, for each volume before its first write, until it passes.

```sh
aws ec2 create-snapshot --volume-id <volume-id> --description 'cloudfix-ai gp3-to-st1 recovery point, plan <plan-id>' --tag-specifications '[{"ResourceType":"snapshot","Tags":[{"Key":"cloudfix-ai:fixer","Value":"gp3-to-st1"},{"Key":"cloudfix-ai:originalResourceId","Value":"<volume-id>"},{"Key":"cloudfix-ai:planId","Value":"<plan-id>"},{"Key":"cloudfix-ai:executionDate","Value":"<execution-date>"}]}]' --region <region> --dry-run
aws ec2 modify-volume --volume-id <volume-id> --volume-type <volume-type> --size <size> --region <region> --dry-run
aws ec2 create-tags --resources <volume-id> --tags '[{"Key":"cloudfix-ai:fixer","Value":"gp3-to-st1"},{"Key":"cloudfix-ai:originalResourceId","Value":"<volume-id>"},{"Key":"cloudfix-ai:planId","Value":"<plan-id>"},{"Key":"cloudfix-ai:executionDate","Value":"<execution-date>"}]' --region <region> --dry-run
```

- Check: each answers `DryRunOperation` (allowed). `UnauthorizedOperation` means a permission is missing: stop, nothing has changed.
- Permission: the permission of each write below

### 6. Create the recovery snapshot

Runs: apply.

```sh
aws ec2 create-snapshot --volume-id <volume-id> --description 'cloudfix-ai gp3-to-st1 recovery point, plan <plan-id>' --tag-specifications '[{"ResourceType":"snapshot","Tags":[{"Key":"cloudfix-ai:fixer","Value":"gp3-to-st1"},{"Key":"cloudfix-ai:originalResourceId","Value":"<volume-id>"},{"Key":"cloudfix-ai:planId","Value":"<plan-id>"},{"Key":"cloudfix-ai:executionDate","Value":"<execution-date>"}]}]' --region <region>
```

- Check: note the `SnapshotId` it returns. The tags are created with the snapshot, so it can be found by them even if this answer is lost.
- Permission: `ec2:CreateSnapshot`, and `ec2:CreateTags` for the tags created with it
- If it fails: nothing on the volume has changed. `SnapshotCreationPerVolumeRateExceeded` or `RequestLimitExceeded`: no snapshot was made, run it again later. A lost answer: do not send it again; find the snapshot with step 7.

### 7. Find the snapshot after a lost answer

Runs: apply, before step 6, and when the answer to step 6 was lost.

```sh
aws ec2 describe-snapshots --owner-ids self --filters '[{"Name":"tag:cloudfix-ai:planId","Values":["<plan-id>"]},{"Name":"tag:cloudfix-ai:originalResourceId","Values":["<volume-id>"]},{"Name":"volume-id","Values":["<volume-id>"]}]' --region <region>
```

- Check: use a snapshot only if its `VolumeId` is `<volume-id>` and its `StartTime` is no earlier than 15 minutes before the plan was made (`created_at` in `plan.json`). None after a few minutes: no snapshot was made, plan again.
- Permission: `ec2:DescribeSnapshots`

### 8. Wait for the snapshot

Runs: apply, every 15 seconds, and again before step 9 in a run that resumes after the snapshot completed.

```sh
aws ec2 describe-snapshots --snapshot-ids <snapshot-id> --region <region>
```

- Check: `State` is `completed` before the volume is changed; `error` stops the run. Before step 9 in a resumed run, the snapshot must still exist, be `completed` and be of this volume; otherwise the volume fails, unchanged.
- Permission: `ec2:DescribeSnapshots`

### 9. Change the volume's type and size in one modification

Runs: apply, after step 8 (in a resumed run) and steps 2 to 4 pass again.

```sh
aws ec2 modify-volume --volume-id <volume-id> --volume-type <volume-type> --size <size> --region <region>
```

- Check: it answers with a `VolumeModification`; AWS cannot cancel it once submitted. `<size>` equal to the volume's size changes the type alone; a larger one grows the volume, which cannot shrink again.
- Permission: `ec2:ModifyVolume`
- If it fails: `VolumeModificationRateExceeded`: nothing changed; AWS names when the next modification is allowed, run it again then. `RequestLimitExceeded`: nothing changed, run it again later. A lost answer: do not send it again; step 10 shows whether AWS accepted it.

### 10. Wait for the modification

Runs: apply, every 15 seconds.

```sh
aws ec2 describe-volumes-modifications --volume-ids <volume-id> --region <region>
```

- Check: the modification started after the plan was made (allow 15 minutes for clock differences), with `TargetVolumeType` `<volume-type>` and `TargetSize` `<size>`. Wait until its `ModificationState` is `completed`: `modifying`, then `optimizing`, can take hours. After a lost answer, no such modification means nothing changed: plan again.
- Permission: `ec2:DescribeVolumesModifications`
- If it fails: `failed`: AWS kept the volume as it was; plan again.

### 11. Verify the volume

Runs: apply.

```sh
aws ec2 describe-volumes --volume-ids <volume-id> --region <region>
```

- Check: `VolumeType` is `<volume-type>` and `Size` is `<size>`.
- Permission: `ec2:DescribeVolumes`
- If it fails: an answer that does not list the volume (no `InvalidVolume.NotFound` either) is a failed read: run it again.

### 12. Tag the volume

Runs: apply, once verified.

```sh
aws ec2 create-tags --resources <volume-id> --tags '[{"Key":"cloudfix-ai:fixer","Value":"gp3-to-st1"},{"Key":"cloudfix-ai:originalResourceId","Value":"<volume-id>"},{"Key":"cloudfix-ai:planId","Value":"<plan-id>"},{"Key":"cloudfix-ai:executionDate","Value":"<execution-date>"}]' --region <region>
```

- Check: the volume carries the four `cloudfix-ai:*` tags.
- Permission: `ec2:CreateTags`
- If it fails: the change is made; only the tags are missing. Sending it again is safe.

### 13. Tag the snapshot

Runs: apply, only for a tag the snapshot lacks.

```sh
aws ec2 create-tags --resources <snapshot-id> --tags '[{"Key":"cloudfix-ai:fixer","Value":"gp3-to-st1"},{"Key":"cloudfix-ai:originalResourceId","Value":"<volume-id>"},{"Key":"cloudfix-ai:planId","Value":"<plan-id>"},{"Key":"cloudfix-ai:executionDate","Value":"<execution-date>"}]' --region <region>
```

- Check: the snapshot carries the four `cloudfix-ai:*` tags.
- Permission: `ec2:CreateTags`

### 14. Check the snapshot before deleting it

Runs: status, and cleanup before the delete.

```sh
aws ec2 describe-snapshots --snapshot-ids <snapshot-id> --region <region>
```

- Check: the volume is `verified`; the snapshot is the one recorded and not yet deleted; its tag `cloudfix-ai:planId` is `<plan-id>` and its `VolumeId` is `<volume-id>`. Otherwise delete nothing.
- Permission: `ec2:DescribeSnapshots`

### 15. Dry-run the delete

Runs: cleanup, before the delete.

```sh
aws ec2 delete-snapshot --snapshot-id <snapshot-id> --region <region> --dry-run
```

- Check: `DryRunOperation`; `UnauthorizedOperation`: stop, nothing is deleted.
- Permission: `ec2:DeleteSnapshot`

### 16. Delete the recovery snapshot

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
| `modification_submitted` | The change of type and size was submitted. AWS cannot cancel it, and a grown volume cannot shrink. | Run `apply` again: it waits for the modification. |
| `optimizing` | The volume already has its new type and size; AWS is still optimizing it. | Run `apply` again later; this can take hours. |
| `completed` | AWS finished the modification; it is not yet verified and tagged. | Run `apply` again. |
| `verified` | The volume is at the target type and size. The snapshot is kept, and billed, until cleanup. | Run `cleanup` after approving it, or once the retention date has passed. To go back: a second modification to gp3 at the volume's present size with `--iops` and `--throughput` set to the values the plan recorded (`go_back` in `status`; without them AWS sets 3,000 IOPS and 125 MiB/s; a volume cannot shrink; it counts toward AWS's limit of four in 24 hours), or a new volume from the snapshot, which has a new volume ID. |
| `failed` | A write's answer was lost and AWS shows no sign of it, or AWS failed the step. Read `reason`. | Run `status`, then plan again. Nothing is sent again from this record. |
| `stopped` | The volume changed since the plan, or is now one the fixer refuses, so nothing more was sent. | Run `status`, then plan again. |
<!-- end: generated -->
