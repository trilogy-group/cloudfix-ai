# Fix guide: S3 Intelligent-Tiering

`scripts/fix.py` applies the change the assessment recommends for an S3 bucket: the lifecycle rule `CloudFix-Standard-To-Sit`, which moves every object, current and noncurrent versions, to S3 Intelligent-Tiering from day 0, added to the rules the bucket already has. It is the change CloudFix's own S3 Intelligent-Tiering fixer makes, made more safely for a person who runs it alone. This guide lists every AWS CLI command it runs, in order, so you can read what it will do before anything runs, or follow it by hand without Python.

## When to use the fixer

Use it after an assessment of this skill recommends a bucket and the person responsible for the account wants the change made now. The agent runs `fix.py plan` (reads only), shows the person `plan.md`, and runs `fix.py apply` only after the person approves that plan in the chat. Run one fixer at a time per bucket, and change its lifecycle configuration and tags by no other means while it runs: the checks below catch many collisions, but two writers at once can both pass them.

The fixer needs Python 3.9 or later and AWS CLI v2, as the assessment script does; AWS CloudShell has both. It uses the person's own AWS credentials and sends nothing to CloudFix.

## What the fixer does

1. `plan` checks the account and each bucket live (its tags and its lifecycle configuration), and writes `plan.json` and `plan.md`: the rules the bucket keeps, the rule it gains, the estimate and when the finding was made, the write permissions AWS cannot check in advance, and the commands below filled in for each bucket. It prints the plan's SHA-256. If a read gets no answer (a throttle, a server error), `plan` writes nothing and exits 3: run the same command again later; the same `--out` folder is still empty, so it can be used again.
2. `apply --plan <dir>/plan.json --approve <SHA-256> --approval-text-file - <<'CLOUDFIX_APPROVAL_END'`, followed by the person's words and a line `CLOUDFIX_APPROVAL_END`, checks that the plan is the one approved and not older than 24 hours, checks the bucket again, saves the configuration it replaces as a recovery record, writes the configuration with the rule added, waits until AWS shows it, then tags the bucket. It records each step in `execution.json` before going on, so running `apply` again continues where it stopped without repeating a write. Exit 3 means "still in progress, run it again". The quoted heredoc passes the person's words to the fixer unchanged; inside `"..."` the shell would expand `$` and backticks in them. If a line of their words is exactly the end word, the words would end there: choose another end word, on both lines.
3. `status` reports, from AWS and `execution.json` only, where the run is, the bucket's live rules and, once the recovery record is saved, the commands that restore it.
4. `cleanup` deletes nothing: the recovery point is the recovery record, a local file, not something in AWS.

## What a run by hand loses

Following the commands below by hand makes the same change, but it keeps no progress record and no recovery record, and no approval is matched to a plan. Before the write, run the checks yourself: the account (step 1), the tags (step 2) and the configuration (step 3); save step 3's answer, the only way back, and write every rule it returned, then the new one. After a timeout or an answer you did not see, do not send step 4 again: read the configuration (step 5) first.

## Refusals

The fixer changes nothing, and the change proposal stays the route, when:

- the credentials are for another account than the finding's, or another account owns the bucket (every S3 call names the finding's account as `ExpectedBucketOwner`, and S3 refuses it);
- the assessment did not recommend the bucket, or its recommendation is not `transition_to_intelligent_tiering` with the rule `CloudFix-Standard-To-Sit` for that bucket;
- the bucket no longer exists, or reading its tags or lifecycle configuration fails with a final error, such as `AccessDenied`, or returns an answer without the `TagSet` or `Rules` it should hold (a throttle, a server error or a lost answer is not a refusal: `plan` exits 3, so plan again later);
- it carries the `cloudfix:dontFixIt` tag, whatever its value;
- it carries a tag whose key starts with `aws:`: a CloudFormation stack or another AWS service manages it, so change its lifecycle rules there. S3 also refuses a tag set that names such a tag, so the bucket could not be tagged after the change;
- the four `cloudfix-ai:*` tags would take it past 50 tags, S3's limit;
- it already has a rule `CloudFix-Standard-To-Sit` that does not move every object to Intelligent-Tiering at day 0 (review that rule by hand), or 1,000 rules, S3's limit;
- at plan, an enabled rule for the whole bucket (no prefix or tag filter) fails one of the finder's checks, run again on the live configuration (a `Days` or `Date` the fixer cannot read counts as early): it already moves objects to Intelligent-Tiering under another ID, expires current objects before day 31, or moves them to Glacier Flexible Retrieval, Glacier Deep Archive or Glacier Instant Retrieval before day 31. Each would make the finding's estimate wrong: objects would pay the transition charge and then expire or leave Intelligent-Tiering early.

Infrastructure code that leaves no `aws:` tag is not detected: if code manages the bucket's lifecycle configuration, the next deployment may remove the rule. Add the rule in that code instead.

After approval, `apply` stops (`stopped`) if the lifecycle configuration differs in any byte from the one the plan recorded, or the tags now rule the bucket out, and plans nothing on its own: plan again. A bucket that already has the rule is reported done, with no write.

## Recovery

- Until step 4 is sent, the bucket is unchanged.
- Before step 4, `apply` saves the configuration it replaces as `recovery-<bucket>.json` beside `execution.json`: its rules and `TransitionDefaultMinimumObjectSize` as AWS showed them, the bucket's tags, and `put_back_input`, the input that writes the configuration back (`null` when the bucket had none). Keep the file while the change may need undoing; `cleanup` never deletes it.
- To undo the change, `status` prints the commands for each bucket. For a bucket that had a configuration, they write the saved one back (run them in the folder of your choice; `<recovery-record>` is the file's path):

  ```sh
  python3 -c 'import json, sys; json.dump(json.load(open(sys.argv[1]))["saved"]["put_back_input"], open("restore-input.json", "w"))' <recovery-record>
  aws s3api put-bucket-lifecycle-configuration --cli-input-json file://restore-input.json --region <region>
  ```

  For a bucket that had none, step 7 deletes the configuration. The tags the fixer added stay; remove them by hand if you wish (the record holds the tags the bucket had).
- What a restore cannot undo. Removing the rule moves nothing back: objects already moved stay in Intelligent-Tiering, and keep paying its monitoring fee (0.0025 USD per 1,000 objects a month, the rate the estimate uses). Moving an object back to S3 Standard is a copy of it, billed per request; in a versioned bucket the copy is a new version. The transition charge already paid (0.01 USD per 1,000 objects moved) is not returned.
- The change works over time: AWS moves objects in the days after it next runs the bucket's lifecycle rules, not when step 4 answers, and never moves objects smaller than 128 KiB. A restore soon after the change finds few objects moved; a later one finds most of them moved.
- A lost answer is reconciled from AWS: step 5 reads the configuration. The configuration sent means AWS took it; the previous one after 15 minutes means nothing changed (`failed`: plan again); any other means someone else changed it (`failed`: run `status`).
- AWS refusing a write (a permission, `OperationAborted`, `SlowDown`) changes nothing: the bucket keeps its state, and `apply` sends the write again on the next run, after the checks. Until a first write has reached AWS, the plan's 24 hours still apply; after them, plan again.
- An AWS CLI too old to know `TransitionDefaultMinimumObjectSize` stops before it sends step 4, so nothing changes: the bucket stays `planned` and `apply` ends `failed`, not "in progress", because a rerun with the same AWS CLI would stop the same way. Update the AWS CLI, then run `apply` again; it checks the bucket before sending anything. If the old AWS CLI also made the plan, the configuration the updated one reads may name a setting the old one did not show: `apply` then stops (`stopped`), and you plan again.

## Differences from CloudFix's hosted S3 Intelligent-Tiering fixer

- The configuration it replaces is saved before the write, with the commands that restore it; the hosted fixer keeps no copy.
- It keeps the bucket's `TransitionDefaultMinimumObjectSize`; the hosted fixer sends none, so AWS sets a bucket that had `varies_by_storage_class` back to its default, `all_storage_classes_128K`.
- It checks more than a rule's ID: the account, refusal tags, `aws:` tags and S3's tag and rule limits; at plan, the finder's lifecycle checks on the live rules (no Intelligent-Tiering rule under another ID, no early expiration, no early archive transition); before the write, that the configuration is still the plan's, byte for byte. A rule `CloudFix-Standard-To-Sit` counts as done only if it moves every object to Intelligent-Tiering at day 0; the hosted fixer treats any rule of that ID as done.
- A bucket with an `aws:` tag is refused; the hosted fixer writes its lifecycle configuration, then fails to tag it.
- An `And` filter of tags alone is written back unchanged, and an `And` of one condition as that condition (a lone tag as `Tag`); the hosted fixer writes an `And` of tags alone as a `Tags` filter, which is not a valid filter, so its change fails for such a bucket.
- Each write is sent once and reconciled from AWS after a lost answer; the hosted fixer's client makes up to ten attempts at each call.
- Its tags are `cloudfix-ai:fixer`, `cloudfix-ai:originalResourceId`, `cloudfix-ai:planId` and `cloudfix-ai:executionDate`; the hosted fixer's are `cloudfix:fixerId` (`StandardToSIT`), `cloudfix:originalResourceId` and `cloudfix:executionDate`, so hosted CloudFix does not count the change as its own.

## Permissions

`s3:GetBucketTagging` and `s3:GetLifecycleConfiguration` to read; `s3:PutLifecycleConfiguration` and `s3:PutBucketTagging` to apply, the four permissions of the hosted fixer. `sts:GetCallerIdentity` needs none. AWS has no dry run for an S3 write, so a missing write permission shows only when the write is sent: `plan.json` (`unchecked_permissions`) and `plan.md` list both writes; check them before approving. AWS refusing either changes nothing. A restore needs `s3:PutLifecycleConfiguration`, also to delete a configuration.

<!-- begin: generated by scripts/fix.py guide -->
## Commands

Placeholders: `<region>` the finding's region; `<bucket>` the bucket's name; `<account>` the account the finding is for (`account` in `plan.json`), which must own the bucket: S3 refuses the call otherwise; `<lifecycle-configuration>` the configuration to write, `{"Rules": [...]}`: the bucket's rules, then the new one (`new_configuration` in `plan.json`); `<transition-default>` the bucket's `TransitionDefaultMinimumObjectSize` as step 3 read it, or AWS's default, `all_storage_classes_128K`, for a bucket that names none; `<tagging>` the bucket's whole tag set to write, `{"TagSet": [...]}` (see step 6); `<plan-id>` the plan's ID (`plan_id` in `plan.json`); `<execution-date>` the UTC date the change starts, as YYYY-MM-DD.
Add `--profile <profile>` to each command when you use a named AWS CLI profile.

### 1. Check the account

Runs: plan, apply, status, cleanup.

```sh
aws sts get-caller-identity --region <region>
```

- Check: `Account` is the account the finding is for; otherwise stop, the credentials point at another account.
- Permission: none (`sts:GetCallerIdentity` needs no permission)

### 2. Check the bucket's tags

Runs: plan, and apply before each write.

```sh
aws s3api get-bucket-tagging --bucket <bucket> --expected-bucket-owner <account> --region <region>
```

- Check: no `cloudfix:dontFixIt` tag, whatever its value, and no tag whose key starts with `aws:` (see *Refusals*); with the four `cloudfix-ai:*` tags of step 6 the bucket has at most 50 tags, S3's limit. `NoSuchTagSet` means the bucket has no tags; an answer without a `TagSet` is no answer: stop, and read it again later.
- Permission: `s3:GetBucketTagging`
- If it fails: `NoSuchBucket`: the bucket is gone; nothing to change. `AccessDenied`: a permission is missing, or another account owns the bucket.

### 3. Read the lifecycle configuration

Runs: plan, apply before step 4, and status.

```sh
aws s3api get-bucket-lifecycle-configuration --bucket <bucket> --expected-bucket-owner <account> --region <region>
```

- Check: `NoSuchLifecycleConfiguration` means the bucket has none; an answer without `Rules` is no answer: stop, and read it again later. A rule `CloudFix-Standard-To-Sit` that is enabled and moves every object to `INTELLIGENT_TIERING` at day 0 means the bucket is done: change nothing; a rule of that ID that does anything else is refused. At plan, the finder's checks again, on every enabled rule with no prefix or tag filter: none may move objects to `INTELLIGENT_TIERING`, expire current objects (`Expiration` `Days` 1 to 30, or a `Date` before UTC midnight today plus 31 days), or move them to `GLACIER`, `DEEP_ARCHIVE` or `GLACIER_IR` before day 31 (`Days` under 31, or a `Date` before that boundary); otherwise stop. At most 999 rules, so the new one fits S3's limit of 1,000. At apply, the `Rules` and `TransitionDefaultMinimumObjectSize` equal the plan's `previous_configuration` byte for byte; otherwise stop and plan again.
- Permission: `s3:GetLifecycleConfiguration`

### 4. Write the configuration with the rule added

Runs: apply, once, after steps 2 and 3 pass again and the recovery record is saved.

```sh
aws s3api put-bucket-lifecycle-configuration --bucket <bucket> --expected-bucket-owner <account> --lifecycle-configuration <lifecycle-configuration> --transition-default-minimum-object-size <transition-default> --region <region>
```

- Check: it answers without an error. It replaces the whole configuration: every rule the bucket had (a legacy rule's `Prefix` moved into a `Filter`, an `And` filter of one condition written as that condition), then `CloudFix-Standard-To-Sit`: every object, current and noncurrent versions, to `INTELLIGENT_TIERING` at day 0.
- Permission: `s3:PutLifecycleConfiguration`; AWS has no dry run for it
- If it fails: `OperationAborted` or `SlowDown`: nothing changed, run it again later. A lost answer: do not send it again; step 5 shows whether AWS took it.

### 5. Verify the configuration

Runs: apply, after step 4, every 15 seconds until AWS shows it.

```sh
aws s3api get-bucket-lifecycle-configuration --bucket <bucket> --expected-bucket-owner <account> --region <region>
```

- Check: the rule IDs are the ones step 4 sent, `CloudFix-Standard-To-Sit` is enabled and moves objects to `INTELLIGENT_TIERING` at day 0, and `TransitionDefaultMinimumObjectSize` is `<transition-default>`. AWS can take a few minutes to show a new configuration: while it shows the previous one, wait, up to 15 minutes. After a lost answer, the previous configuration after that wait means nothing changed: plan again.
- Permission: `s3:GetLifecycleConfiguration`
- If it fails: neither the configuration sent nor the previous one: someone else changed it; run `status`, then restore or plan again.

### 6. Tag the bucket

Runs: apply, once verified, if a tag is missing.

```sh
aws s3api put-bucket-tagging --bucket <bucket> --expected-bucket-owner <account> --tagging <tagging> --region <region>
```

- Check: `<tagging>` is the tag set step 2 read, with `cloudfix-ai:fixer` `s3-intelligent-tiering`, `cloudfix-ai:originalResourceId` `<bucket>`, `cloudfix-ai:planId` `<plan-id>` and `cloudfix-ai:executionDate` `<execution-date>` added or updated. It replaces the whole tag set, so it carries every tag the bucket had.
- Permission: `s3:PutBucketTagging`; AWS has no dry run for it
- If it fails: the change is made; only the tags are missing. Sending it again is safe.

### 7. Restore a bucket that had no configuration

Runs: by hand, only to undo the change, and only when the recovery record holds `"lifecycle_configuration": null`.

```sh
aws s3api delete-bucket-lifecycle --bucket <bucket> --expected-bucket-owner <account> --region <region>
```

- Check: afterwards step 3 answers `NoSuchLifecycleConfiguration`. Objects already moved stay in Intelligent-Tiering. A bucket that had a configuration is restored by writing it back instead (see *Recovery*).
- Permission: `s3:PutLifecycleConfiguration` (S3 has no separate permission to delete a configuration)

## States and recovery

| State | What it means | What to do |
| --- | --- | --- |
| `planned` | Approved, nothing sent yet; or AWS refused the write, so nothing changed. | Run `apply` again. |
| `configuration_sent` | The new configuration was sent. AWS does not show it yet, or its answer was lost. | Run `apply` again: it reads the configuration and goes on, or after a lost answer finds whether AWS took it. Never send step 4 again by hand. |
| `configured` | AWS shows the new configuration; the bucket is not yet tagged. | Run `apply` again: it tags the bucket. |
| `verified` | The configuration holds the rule and the bucket is tagged. The configuration it replaced is in the recovery record. | Nothing. To undo, restore the saved configuration (`status` shows the command; see *Recovery*); objects already moved stay in Intelligent-Tiering. |
| `failed` | After 15 minutes AWS does not show the configuration sent, or it shows one that is neither the one sent nor the previous one. Read `reason`. | Run `status`: it shows the live configuration and the restore command. Then plan again. Nothing is sent again from this record. |
| `stopped` | The bucket changed since the plan (its configuration or its tags), so nothing was sent. | Run `status`, then plan again. |
<!-- end: generated -->
