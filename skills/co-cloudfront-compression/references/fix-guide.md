# Fix guide: CloudFront compression

`scripts/fix.py` applies the change the assessment recommends for a CloudFront distribution: `Compress` on every cache behaviour, each with a cache policy that lets CloudFront serve gzip and brotli. It is the change CloudFix's own CloudFront compression fixer makes, made more safely for a person who runs it alone. This guide lists every AWS CLI command it runs, in order, so you can read what it will do before anything runs, or follow it by hand without Python.

## When to use the fixer

Use it after an assessment of this skill recommends a distribution and the person responsible for the account wants the change made now. The agent runs `fix.py plan` (reads only), shows the person `plan.md`, and runs `fix.py apply` only after the person approves that plan in the chat. Run one fixer at a time per distribution, and change the distribution and its cache policies by no other means while it runs: the `ETag` checks below catch most collisions, but not every one.

The fixer needs Python 3.9 or later and AWS CLI v2, as the assessment script does; AWS CloudShell has both. It uses the person's own AWS credentials and sends nothing to CloudFix. CloudFront's API is global: every call goes to `us-east-1`.

## What the fixer does

1. `plan` checks the account and each distribution live (its configuration and `ETag`, its tags, and each cache policy a cache behaviour uses), and works out each behaviour's change as the hosted fixer does:
   - `Compress` turns on for every cache behaviour.
   - A behaviour on `Managed-CachingOptimizedForUncompressedObjects` moves to `Managed-CachingOptimized`: the same caching, with gzip and brotli. Both managed policies are found by name.
   - A behaviour on a custom cache policy without gzip and brotli: the policy gets them. Every distribution that uses the policy changes with it, so the plan names them; when another distribution uses it, `apply` needs `--confirm-shared-policy`, which the agent passes only when the person agreed to that.
   - A behaviour with legacy cache settings (no cache policy) that does not compress yet, and every TTL above 0, moves to a cache policy made from those settings, with gzip and brotli: an existing `cloudfix-cache-policy-<SHA-256 of the settings>-<number>` with the same settings, or a new one numbered one above the others. With a TTL of 0, the legacy settings stay and only `Compress` turns on. A legacy behaviour that already compresses is not changed.

   It writes `plan.json` and `plan.md`: each behaviour's change, the cache policies it makes or changes, the write permissions AWS cannot check in advance, and the commands below filled in for each distribution. It prints the plan's SHA-256. If a read gets no answer (a throttle, a server error), `plan` writes nothing and exits 3: run the same command again later; the same `--out` folder is still empty, so it can be used again.
2. `apply --plan <dir>/plan.json --approve <SHA-256> --approval-text-file - <<'CLOUDFIX_APPROVAL_END'`, followed by the person's words and a line `CLOUDFIX_APPROVAL_END`, checks that the plan is the one approved and not older than 24 hours, checks the distribution again (the `ETag` and configuration the plan recorded, and its tags), saves the configurations it will replace, then makes each new cache policy, turns on gzip and brotli in each custom policy (after checking it and the distributions that use it again), updates the distribution with `IfMatch`, verifies each behaviour and tags the distribution. It records each step in `execution.json` before going on, so running `apply` again continues where it stopped without repeating a write. Exit 3 means "still in progress, run it again". The quoted heredoc passes the person's words to the fixer unchanged; inside `"..."` the shell would expand `$` and backticks in them. If a line of their words is exactly the end word, the words would end there: choose another end word, on both lines.
3. `status` reports, from AWS and `execution.json` only, where the run is, each behaviour as AWS shows it, the cache policies the run made or changed, and the commands that put back the saved configurations. A verified distribution is `done` only while AWS shows every cache behaviour compressing with its planned cache policy: otherwise it is `failed`, and cleanup removes nothing; a read that fails is `failed`, or in progress when a later read may succeed (a throttle, a server error).
4. `cleanup` removes the saved configuration files of a verified distribution, after the person approves the cleanup or once the retention date set at approval (`--keep-snapshot-days`) has passed. The date is set with the first approval: a resumed `apply` keeps it and refuses another `--keep-snapshot-days` value. It first reads the distribution and removes nothing unless AWS shows it at the target: otherwise the saved configurations are its only way back. A cleanup after they were removed has nothing to do: it exits 0. Nothing runs it on its own. It deletes nothing in AWS: a cache policy the fixer made stays.

CloudFront then deploys the change to its edge locations, which takes minutes; the fixer verifies the configuration, not the deployment.

## What a run by hand loses

Following the commands below by hand makes the same change, but it keeps no progress record and saves no configuration, and no approval is matched to a plan. Before the first write, save the answers of step 2 and of step 5 for each policy you change: they are the only way back. Before each write, run the checks yourself: the account (step 1), the distribution and its `ETag` (step 2), the tags (step 3), the policy and its `ETag` (step 5) and the distributions that use it (step 6). Send the `ETag` you read as `--if-match`; `PreconditionFailed` means the resource changed since you read it, and nothing was changed. After a timeout or an answer you did not see, do not send the write again: step 7 finds a policy step 8 made by its name, step 5 shows whether step 9 took effect, and step 11 whether step 10 did.

## Refusals

The fixer changes nothing, and the change proposal stays the route, when:

- the credentials are for another account than the finding's;
- the assessment did not recommend the distribution, or its recommendation is not `enable_compression` for that distribution;
- the distribution no longer exists, or its configuration or tags cannot be read;
- it carries the `cloudfix:dontFixIt` tag, whatever its value;
- it has so many tags that the four `cloudfix-ai:*` tags would take it past 50, CloudFront's limit for a distribution;
- it carries a sign of infrastructure code: the tag `aws:cloudformation:stack-name`; a tag key starting `pulumi:`; a `managedby`, `managed-by` or `managed_by` tag (any case) whose value names terraform, opentofu, pulumi, cloudformation, cdk, crossplane or ansible; or a `terraform` tag. Change such a distribution in its code. Infrastructure code that leaves none of these signs is not detected: if code manages the distribution, the next deployment may change it back;
- a behaviour uses `Managed-CachingDisabled` or a cache policy whose three TTLs are 0: it caches nothing, so there is nothing to compress;
- a behaviour uses another managed cache policy without both gzip and brotli: only AWS can change a managed policy;
- a custom cache policy holds `Accept-Encoding` among its headers, or, when a behaviour that does not compress yet has legacy settings with every TTL above 0, those settings forward `Accept-Encoding`, every header (`*`) or cookies in a way a cache policy cannot hold;
- when a behaviour that does not compress yet has legacy settings with every TTL above 0, those settings forward every query string to the origin but cache on a list of them (`QueryStringCacheKeys`): a cache policy's list of query strings sets both the cache key and what reaches the origin, so the origin would stop receiving the others.
  A behaviour with legacy settings that already compresses, or has any TTL at 0, is not refused for these settings: they are kept as they are, and only its `Compress` is turned on when it is off;
- a custom cache policy a behaviour uses no longer exists, or the distributions that use it cannot be listed;
- AWS lists the managed or the custom cache policies on more than one page.

A read that fails with a throttle, a server error or no answer is not a refusal: `plan` writes nothing and exits 3. Run it again later with the same command.

After approval, `apply` stops (`stopped`) if the distribution, a cache policy or a policy the plan reuses differs from what the plan recorded (a new `ETag` on a distribution whose configuration is unchanged is not a change when another distribution of the plan already turned on gzip and brotli in a cache policy they share; the fixer then updates the distribution's other planned policies as usual), another distribution has started to use a policy it changes, or AWS refuses an `IfMatch`. It plans nothing on its own: plan again. A distribution that already compresses on every behaviour is reported done, with no write.

## Recovery

- Until the first write (step 8, 9 or 10), nothing has changed.
- Before it, `apply` saves beside `execution.json` the distribution's configuration as step 2 read it (`recovery-<distribution-id>-distribution-config.json`), the configuration of each cache policy it changes (`recovery-<distribution-id>-cache-policy-<cache-policy-id>.json`), and `recovery-<distribution-id>.json`, which names them with their `ETag`s. They are the way back; they cost nothing and are kept until `cleanup`.
- To go back, `status` prints the commands for each distribution, the distribution first. Each reads the current `ETag`, then writes the saved configuration with it (`<saved-file>` is the saved file's path):

  ```sh
  aws cloudfront get-distribution-config --id <distribution-id> --query ETag --output text --region us-east-1
  aws cloudfront update-distribution --id <distribution-id> --if-match <etag> --distribution-config file://<saved-file> --region us-east-1
  aws cloudfront get-cache-policy-config --id <cache-policy-id> --query ETag --output text --region us-east-1
  aws cloudfront update-cache-policy --id <cache-policy-id> --if-match <cache-policy-etag> --cache-policy-config file://<saved-file> --region us-east-1
  ```

- What a restore cannot undo. Responses already served compressed stay served, and those cached at edge locations stay until they expire or you invalidate them. A cache policy put back without gzip and brotli changes every distribution that uses it, as the update did. A cache policy the fixer made stays after a restore; delete it by hand once no distribution uses it. A restore is itself a change CloudFront deploys over minutes, and it overwrites any change made to the distribution or policy since the fixer's.
- The cache policy writes come before the distribution's update. A run that stops between them leaves the new policy unused and the updated policy compressing for every distribution that uses it; the reason names what was already changed and kept.
- A lost answer is reconciled from AWS: a new policy is found by its name (step 7); a policy update by the policy's `ETag` and settings (step 5); the distribution's update by its configuration (step 11). AWS showing no sign of the write after 5 minutes means it was not made (`failed`: plan again); anything else unexpected means someone else changed it (`failed`: run `status`).
- AWS refusing a write (a permission, a throttle) changes nothing: the distribution keeps its state, and `apply` sends the write again on the next run, after the checks. Until a first write has reached AWS, the plan's 24 hours still apply; after them, plan again.

## Differences from CloudFix's hosted CloudFront compression fixer

- The configurations it replaces are saved before the first write, with the commands that put them back; the hosted fixer keeps no copy.
- A cache policy another distribution uses is changed only with `--confirm-shared-policy`; the hosted fixer changes it without asking.
- A behaviour with legacy cache settings that already compresses keeps them; the hosted fixer moves it to a cache policy too, which changes a behaviour that needs no change and takes one of the account's custom cache policies.
- The distribution's update is sent with the `ETag` the plan recorded, or, when a cache policy update moved it, the new `ETag` of a configuration otherwise unchanged since the plan; the hosted fixer reads the `ETag` when it runs, so a change made after the person's approval would be overwritten.
- The two managed cache policies are found by name; the hosted fixer takes their IDs as fixed defaults.
- It refuses what the hosted fixer tries and AWS or the cache would not take: another managed policy without gzip and brotli (the hosted fixer tries to update it), a policy that caches nothing, `Accept-Encoding` or `*` in a cache key, a policy list on more than one page. It also refuses legacy settings with a query string cache key list on a behaviour that does not compress yet, which the hosted fixer moves to a cache policy that forwards only the listed query strings to the origin. A policy that already has gzip and brotli is not updated. A behaviour with an empty `CachePolicyId` counts as legacy settings.
- A `cloudfix-cache-policy-*` policy is reused only when its TTLs, headers, cookies, query strings, gzip and brotli all match; the hosted fixer compares cookie names from the wrong fields, so it can reuse a policy that caches by other cookies. Within one distribution, two legacy behaviours whose settings give the same hash but cache differently (`QueryString` true with no cache keys, and false) each get their own policy, numbered on from the highest one: the hosted fixer gives both the first one's.
- Each write is sent once and reconciled from AWS after a lost answer; the hosted fixer's client makes up to ten attempts at each call.
- It verifies each behaviour after the update; the hosted fixer does not. Neither waits for the deployment to edge locations.
- It also reads the distribution's tags and the distributions that use each policy it changes.
- Its tags are `cloudfix-ai:fixer`, `cloudfix-ai:originalResourceId`, `cloudfix-ai:planId` and `cloudfix-ai:executionDate`; the hosted fixer's are `cloudfix:fixerId` (`CloudFrontCompression`), `cloudfix:originalResourceId` and `cloudfix:executionDate`, so hosted CloudFix does not count the change as its own. A policy it makes has the comment `Created by cloudfix-ai cloudfront-compression, plan <plan-id>`.

## Permissions

`cloudfront:GetDistributionConfig`, `cloudfront:ListTagsForResource`, `cloudfront:ListCachePolicies`, `cloudfront:GetCachePolicyConfig` and `cloudfront:ListDistributionsByCachePolicyId` to read; `cloudfront:CreateCachePolicy`, `cloudfront:UpdateCachePolicy`, `cloudfront:UpdateDistribution` and `cloudfront:TagResource` to apply. `sts:GetCallerIdentity` needs none. AWS has no dry run for a CloudFront write, so a missing write permission shows only when the write is sent: `plan.json` (`unchecked_permissions`) and `plan.md` list the four writes; check them before approving. AWS refusing a write changes nothing, but an earlier write of the same run stays (a new or updated cache policy). A restore needs `cloudfront:GetDistributionConfig` and `cloudfront:GetCachePolicyConfig` (to read the current `ETag`), and `cloudfront:UpdateDistribution` and `cloudfront:UpdateCachePolicy`.

<!-- begin: generated by scripts/fix.py guide -->
## Commands

Placeholders: `<region>` `us-east-1`, the Region CloudFront's API is called in; `<distribution-id>` the distribution; `<arn>` the distribution's ARN, `arn:aws:cloudfront::` then the account ID, `:distribution/` and the distribution ID; `<etag>` the distribution's `ETag` that step 2 returns; `<cache-policy-id>` a cache policy's `Id`; `<cache-policy-etag>` that cache policy's `ETag` that step 5 returns; `<cache-policy-config>` a cache policy's configuration as JSON, or `file://` and a file holding it (`config` of a `policy_creates` item, or `target` of a `policy_updates` item, in `plan.json`); `<distribution-config>` the distribution's new configuration as JSON, or `file://` and a file holding it (`target` in `plan.json`, with each created policy's `Id` in place of its name); `<plan-id>` the plan's ID (`plan_id` in `plan.json`); `<execution-date>` the UTC date the change starts, as YYYY-MM-DD.
Add `--profile <profile>` to each command when you use a named AWS CLI profile.

### 1. Check the account

Runs: plan, apply, status, cleanup.

```sh
aws sts get-caller-identity --region <region>
```

- Check: `Account` is the account the finding is for; otherwise stop, the credentials point at another account.
- Permission: none (`sts:GetCallerIdentity` needs no permission)

### 2. Check the distribution

Runs: plan, apply before the first write and before step 10, status, cleanup.

```sh
aws cloudfront get-distribution-config --id <distribution-id> --region <region>
```

- Check: note the `ETag` and each cache behaviour (`DefaultCacheBehavior`, then each of `CacheBehaviors.Items`): its `Compress`, and its `CachePolicyId` or, without one, its legacy `ForwardedValues` and TTLs. Before the first write the configuration is the one the plan recorded (`current` in `plan.json`), and so is the `ETag` (`etag`), unless at least one cache policy the plan changes already has gzip and brotli (step 5): another distribution of the plan that shares it changed it, and the fixer takes that update as the reason for a new `ETag` and updates the other policies as planned. Otherwise the distribution changed: stop and plan again. When every behaviour already compresses and steps 8 to 10 have nothing to do, the distribution is done: change nothing.
- Permission: `cloudfront:GetDistributionConfig`
- If it fails: `NoSuchDistribution`: the distribution is gone; nothing to change.

### 3. Check the distribution's tags

Runs: plan, apply before the first write and before step 12.

```sh
aws cloudfront list-tags-for-resource --resource <arn> --region <region>
```

- Check: no `cloudfix:dontFixIt` tag, whatever its value, and no sign of infrastructure code (see *Refusals*); with the four `cloudfix-ai:*` tags of step 12 the distribution has at most 50 tags, CloudFront's limit; otherwise stop. An answer without `Tags.Items` (an untagged distribution answers `{"Tags": {"Items": []}}`) is no answer: stop, and read it again later.
- Permission: `cloudfront:ListTagsForResource`

### 4. Find the managed cache policies

Runs: plan, when a cache behaviour has a `CachePolicyId`.

```sh
aws cloudfront list-cache-policies --type managed --region <region>
```

- Check: find `Managed-CachingOptimized` and `Managed-CachingOptimizedForUncompressedObjects` by `Name` and note their `Id`s. A behaviour on `Managed-CachingOptimizedForUncompressedObjects` moves to `Managed-CachingOptimized`. A behaviour on another managed policy keeps it when that policy has `EnableAcceptEncodingGzip` and `EnableAcceptEncodingBrotli`; otherwise stop, since only AWS can change a managed policy. `Managed-CachingDisabled`, or a `NextMarker` (a second page), stops the plan too.
- Permission: `cloudfront:ListCachePolicies`

### 5. Read a custom cache policy

Runs: plan, for each custom cache policy a behaviour uses; apply, before step 9, and when step 2 finds a moved `ETag`.

```sh
aws cloudfront get-cache-policy-config --id <cache-policy-id> --region <region>
```

- Check: note the `ETag` and the `CachePolicyConfig`. With `EnableAcceptEncodingGzip` and `EnableAcceptEncodingBrotli` both true, leave it. Every TTL 0 (caching disabled), or `Accept-Encoding` among its `HeadersConfig` headers: stop, gzip and brotli cannot be turned on in it. Before step 9 the `ETag` is the one the plan recorded (`etag` of the `policy_updates` item in `plan.json`).
- Permission: `cloudfront:GetCachePolicyConfig`
- If it fails: `NoSuchCachePolicy`: the policy is gone; plan again.

### 6. List the distributions that use the cache policy

Runs: plan, and apply before step 9.

```sh
aws cloudfront list-distributions-by-cache-policy-id --cache-policy-id <cache-policy-id> --region <region>
```

- Check: each distribution in `DistributionIdList.Items` other than `<distribution-id>` changes with the policy: apply needs `--confirm-shared-policy`, passed only when the person agreed to that. At apply, a distribution the plan did not list: stop. An answer without a `Quantity` that matches `Items` is no answer: stop, and read it again later.
- Permission: `cloudfront:ListDistributionsByCachePolicyId`

### 7. Find a cache policy made from the same legacy settings

Runs: plan and apply, when the legacy cache settings of a behaviour that does not compress yet, every TTL above 0, move to a cache policy.

```sh
aws cloudfront list-cache-policies --type custom --region <region>
```

- Check: such a policy is named `cloudfix-cache-policy-`, the SHA-256 of the behaviour's legacy settings, a hyphen and a number. One with the same TTLs, headers, cookies and query strings, and gzip and brotli on, is used as it is; otherwise step 8 makes one, numbered one above the highest such number. At apply, a policy step 8 made before its answer was lost is found here by its name. A `NextMarker` (a second page): stop.
- Permission: `cloudfront:ListCachePolicies`

### 8. Create the cache policy

Runs: apply, for each policy the plan makes (`policy_creates` in `plan.json`).

```sh
aws cloudfront create-cache-policy --cache-policy-config <cache-policy-config> --region <region>
```

- Check: note the `CachePolicy.Id` it returns.
- Permission: `cloudfront:CreateCachePolicy`
- If it fails: `CachePolicyAlreadyExists`: a policy of that name exists, and nothing was made; plan again. A lost answer: do not send it again; step 7 shows whether AWS made it.

### 9. Turn on gzip and brotli in the cache policy

Runs: apply, for each policy the plan changes (`policy_updates` in `plan.json`), after steps 5 and 6 pass again.

```sh
aws cloudfront update-cache-policy --id <cache-policy-id> --if-match <cache-policy-etag> --cache-policy-config <cache-policy-config> --region <region>
```

- Check: the configuration is the one step 5 read, with `EnableAcceptEncodingGzip` and `EnableAcceptEncodingBrotli` true. Every distribution that uses the policy changes with it.
- Permission: `cloudfront:UpdateCachePolicy`
- If it fails: `PreconditionFailed`: the policy changed since step 5, and nothing was changed; plan again. A lost answer: do not send it again; step 5 shows whether AWS applied it.

### 10. Turn on compression in the distribution

Runs: apply, after steps 8 and 9, when a cache behaviour changes.

```sh
aws cloudfront update-distribution --id <distribution-id> --if-match <etag> --distribution-config <distribution-config> --region <region>
```

- Check: the configuration is the one step 2 read, with `Compress` true on every cache behaviour and the cache policies above in place. `<etag>` is the plan's, or, when a cache policy update gave the distribution a new `ETag`, the new one of a configuration otherwise unchanged since the plan. CloudFront then deploys the change to its edge locations.
- Permission: `cloudfront:UpdateDistribution`
- If it fails: `PreconditionFailed`: the distribution changed since step 2, and nothing was changed; plan again. A lost answer: do not send it again; step 11 shows whether AWS applied it.

### 11. Verify the distribution

Runs: apply.

```sh
aws cloudfront get-distribution-config --id <distribution-id> --region <region>
```

- Check: every cache behaviour has `Compress` true and the planned `CachePolicyId` (none where the plan keeps legacy settings).
- Permission: `cloudfront:GetDistributionConfig`

### 12. Tag the distribution

Runs: apply, once verified, when a tag is missing or has another value (an earlier `cloudfix-ai:executionDate` is kept).

```sh
aws cloudfront tag-resource --resource <arn> --tags '{"Items":[{"Key":"cloudfix-ai:fixer","Value":"cloudfront-compression"},{"Key":"cloudfix-ai:originalResourceId","Value":"<distribution-id>"},{"Key":"cloudfix-ai:planId","Value":"<plan-id>"},{"Key":"cloudfix-ai:executionDate","Value":"<execution-date>"}]}' --region <region>
```

- Check: the distribution carries the four `cloudfix-ai:*` tags.
- Permission: `cloudfront:TagResource`
- If it fails: the change is made; only the tags are missing. Sending it again is safe.

## States and recovery

| State | What it means | What to do |
| --- | --- | --- |
| `planned` | Approved; nothing sent yet. | Run `apply` again. |
| `changing` | The configurations are saved. The cache policy writes, then the distribution's update, are under way, or AWS refused one (read `reason`). | Run `apply` again: it reads each policy and the distribution, and sends only what is not yet done. |
| `distribution_sent` | The distribution's update was sent and its answer was lost. | Run `apply` again: it reads the distribution to see whether AWS applied it, and never sends it again. |
| `distribution_updated` | AWS accepted the change; it is not yet verified and tagged. | Run `apply` again. |
| `verified` | Every cache behaviour compresses. The saved configurations are kept until cleanup; they cost nothing. | Run `cleanup` after the person approves it. To go back: the restore commands under *Recovery*, with the saved files. |
| `failed` | A write's answer was lost and AWS shows no sign of it, or verification failed. Read `reason`. | Run `status`, then plan again. Nothing is sent again from this record. |
| `stopped` | The distribution or a cache policy changed since the plan, or AWS refused an `IfMatch`, so nothing more was sent. | Run `status`, then plan again. |
<!-- end: generated -->
