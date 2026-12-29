# Fix guide: idle QuickSight users

`scripts/fix.py` applies the change the assessment recommends for an idle QuickSight user: the receiver gets owner-level permissions on the user's listed dashboards, analyses, data sets and data sources, then the user is deleted by principal ID. It is the change CloudFix's own QuickSight idle users fixer makes, made more safely for a person who runs it alone. This guide lists every AWS CLI command it runs, in order, so you can read what it will do before anything runs, or follow it by hand without Python.

AWS cannot undo the delete. A user registered again with the same name is a new principal, not the deleted one.

## When to use the fixer

Use it after an assessment of this skill recommends a user, no more than 24 hours ago, and the person responsible for the account wants the user removed now. The agent runs `fix.py plan` (reads only), shows the person `plan.md`, and runs `fix.py apply` only after the person approves that plan in the chat and types the user's name, which the agent passes as `--confirm-name`. When the user is an administrator of the QuickSight account (its `Role` is `ADMIN` or `ADMIN_PRO`), `plan.md` warns that the delete removes an administrator, and `apply` needs `--confirm-admin-delete`, which the agent passes only when the person agreed to delete an administrator. `plan.md`'s `apply` command already carries it, so the agent runs that command as printed only when the person's yes covers deleting an administrator; otherwise it removes the option, and `apply` refuses and sends nothing. `apply` and `cleanup` of one plan hold a lock (`execution.json.lock` beside the plan): a second run of the same plan while one is running is refused, and sends nothing. Two different plans are not locked against each other, so run one fixer at a time per user.

The fixer needs Python 3.9 or later and AWS CLI v2, as the assessment script does; AWS CloudShell has both. `apply` and `cleanup` also need the file lock of macOS and Linux (`fcntl`); on Windows they refuse to run. It uses the person's own AWS credentials and sends nothing to CloudFix. QuickSight user calls go to the finding's Region, which must be the Region in the user's ARN: the account's QuickSight identity Region. Every other call goes there too, so the search before the delete covers only that Region (see "Refusals").

## What the fixer does

1. `plan --assessment <out>/assessment.json --user-arn <arn> --out <new dir>` checks the account, the finding's age, the user, its tags, the receiver and each listed asset live, makes the searches `apply` makes again before the delete (the user's assets, the folders it is the sole owner of, and every data set, data source and folder it owns with others), and writes `plan.json` and `plan.md`: who is deleted, who receives which assets, the estimate and when the finding was made, the writes AWS cannot dry-run, the name to type, and the commands below filled in. A user that `apply` would stop before the delete is refused here, before anyone approves and before any grant. `--receiver <user-arn>` names another receiver than the assessment's. It prints the plan's SHA-256. A read that gets a throttle, a server error or no answer writes no plan: `plan` exits 3, so run it again with the same command.
2. `apply --plan <dir>/plan.json --approve <SHA-256> --confirm-name "<the name the person typed>" --approval-text-file - <<'CLOUDFIX_APPROVAL_END'`, followed by the person's words and a line `CLOUDFIX_APPROVAL_END`, refuses a name that differs from the user's, refuses an administrator without `--confirm-admin-delete`, checks that the plan is the one approved and not older than 24 hours, checks the finding's age, the user and the receiver again, saves the recovery record (`recovery-<user ARN>-<short hash>.json` beside `execution.json`, every character of the ARN other than letters, digits, `.`, `_` and `-` written as `_`: the user's record, every group membership, tags and each asset's permissions; while no write has reached AWS, a later run saves it again), grants the receiver each asset in the hosted fixer's order (dashboards, analyses, data sets, data sources) and reads the asset's permissions after each grant to confirm it, waits at least 10 seconds, checks the user, its tags and the receiver again, reads each granted asset's permissions again, searches the user's assets again (the assessment's four searches, and the folders the user is the sole owner of), searches every data set, data source and folder the user owns, with others too, and reads the permissions of each one the receiver was not granted, deletes the user, and verifies it is gone. It records each step in `execution.json` before going on, so running `apply` again continues where it stopped without repeating a write. The quoted heredoc passes the person's words to the fixer unchanged; inside `"..."` the shell would expand `$` and backticks in them.
3. `status` reports, from AWS and `execution.json` only, where the run is and what to do next. A deleted user is `done` only while AWS agrees: a live read that fails exits 3 (or 1 when the error will not clear), and the user still there with the deleted principal ID exits 1 with the reason. If the account check itself gets a throttle or a server error, `apply` and `status` change and read nothing, exit 3 and list the users as `execution.json` records them.
4. `cleanup` changes nothing: the recovery record is a local file, and there is nothing in AWS to delete.

## What a run by hand loses

Following the commands below by hand makes the same change, but it keeps no progress record, saves no recovery record unless you keep each answer, and no approval is matched to a plan. Before each write, run the checks yourself: the account (step 1), the user (step 2) and the receiver (step 4). Save the answers of steps 2, 3, 5 and 6 to 9 before the first grant. Run steps 14 to 22 before the first grant too, as `plan` does, and stop if they show what the delete would leave without an owner. Send the delete only after every grant shows in the asset's permissions, read again just before it, after steps 14 to 18 find no asset the receiver was not granted and no folder, and after steps 19 to 21 find nothing else the user owns unless its permissions (steps 8, 9 and 22) show an owner you do not delete. After a timeout or an answer you did not see, look before you send anything again: an asset's permissions show whether a grant was made, step 24 whether the user is gone.

## Refusals

The fixer changes nothing, and the change proposal stays the route, when:

- the credentials are for another account than the finding's, the finding's Region is outside the assessment's scope, or the user ARN is in another Region than the finding's;
- the finding is older than 24 hours, at plan time, before the grants or before the delete, or it is dated later than now (more than 5 minutes ahead): run the assessment again;
- the assessment did not recommend the user, or its finding has no principal ID and asset lists;
- the user no longer exists, its ARN or principal ID differs from the finding's, or it carries the `cloudfix:dontFixIt` tag, whatever its value;
- the receiver does not exist, is the idle user, is outside this account, Region or the default namespace, or its role is not `ADMIN`, `AUTHOR`, `ADMIN_PRO` or `AUTHOR_PRO`, the roles that can own the assets (a reader, `RESTRICTED_AUTHOR`, which AWS says is not available yet, an unknown role or none is refused), or AWS shows it as not active (`Active` is `false`; an answer without `Active` is not refused);
- a search finds an asset the finding does not list, or one AWS read as gone; the user is the sole owner of a folder; or it owns a data set, data source or folder whose other owners are all users the plan command names. At plan each named user counts as deleted, also one the plan refuses: give the asset another owner. Plan the user without the other owner only when that owner stays (one the plan refuses, say): when both are to be deleted, each plan counts the other as an owner who stays, and the asset can be left without one;
- an asset's permissions or a search cannot be read, or a search answer is not whole. An asset deleted since the assessment is noted in the plan and not granted.

A read that fails with a throttle, a server error or no answer is not a refusal: `plan` writes nothing and exits 3. Run it again with the same command.

After approval, `apply` stops (`stopped`) if, before the grants or before the delete, the user's record differs from the plan's, the user now carries `cloudfix:dontFixIt`, the receiver stops qualifying or the finding has turned 24 hours old; or if, before the delete, a granted asset no longer shows the receiver's permissions, a search finds an asset the receiver was not granted (one the plan did not list, or one AWS read as gone at its grant or just before the delete), or the user is the sole owner of a folder, or owns a data set, data source or folder whose other owners (principals with its `quicksight:UpdateDataSetPermissions`, `UpdateDataSourcePermissions` or `UpdateFolderPermissions`) are all users this plan deletes; a user of the plan that stopped stays, so it counts as an owner. A stopped user plans nothing on its own: assess and plan again. Grants already made stay.

A search answer, or a folder's permissions, that holds a `NextToken` or lacks its list is never read as "no assets". At plan it refuses the user. At apply it is not a stop: the delete is not sent, the user stays `granted` and `apply` exits 1 with the reason. Read it before running `apply` again, which reads everything again before the delete.

What the searches, at plan and before the delete, do not cover, so check it before approving (`plan.md` says so too):

- other Regions: every call goes to the identity Region, while each Region has its own dashboards, analyses, data sets and data sources. An asset the user owns in another Region is not found, and the delete leaves it without that owner. The hosted fixer has the same limit;
- themes, templates and topics; and other plans: a data set, data source or folder the user owns with a user that another plan deletes counts that user as an owner who stays. A folder the user is the sole owner of stops the run: the finding lists no folders, so the fixer hands none over.

## Recovery

- Until the delete is sent, the user is unchanged. Grants already made stay: they add permissions and revoke none. To take one back, write the actions to revoke to a file, `revoke.json`: `[{"Principal": "<receiver-arn>", "Actions": ["quicksight:...", ...]}]`, listing the actions of the asset's grant (steps 10 to 13) that the recovery record does not list for the receiver. Then run the command for the asset's kind:

  ```sh
  aws quicksight update-dashboard-permissions --aws-account-id <account-id> --dashboard-id <dashboard-id> --revoke-permissions file://revoke.json --region <region>
  aws quicksight update-analysis-permissions --aws-account-id <account-id> --analysis-id <analysis-id> --revoke-permissions file://revoke.json --region <region>
  aws quicksight update-data-set-permissions --aws-account-id <account-id> --data-set-id <data-set-id> --revoke-permissions file://revoke.json --region <region>
  aws quicksight update-data-source-permissions --aws-account-id <account-id> --data-source-id <data-source-id> --revoke-permissions file://revoke.json --region <region>
  ```
- The delete cannot be undone. Registering the user again gives a new principal, with the same ARN when it has the same name. Take `Email`, `Role`, `IdentityType` and `UserName` from the recovery record's `saved.user`, and run the command for its `IdentityType`, with `--tags Key=<key>,Value=<value> ...` for the tags in `saved.tags` (other identity types: see AWS's `register-user` reference):

  ```sh
  # IAM: an IAM role's user is named <role-name>/<session-name>; give the role's ARN and the session name. An IAM user's: its ARN, no --session-name
  aws quicksight register-user --aws-account-id <account-id> --namespace default --identity-type IAM --iam-arn <the IAM role's or user's ARN> --session-name <session-name> --email <Email> --user-role <Role> --region <region>
  # QUICKSIGHT
  aws quicksight register-user --aws-account-id <account-id> --namespace default --identity-type QUICKSIGHT --user-name <UserName> --email <Email> --user-role <Role> --region <region>
  # then once for each group in saved.groups
  aws quicksight create-group-membership --aws-account-id <account-id> --namespace default --group-name <group> --member-name <UserName> --region <region>
  ```

  Then grant it the permissions `saved.permissions` lists for the user's ARN: write `[{"Principal": "<user-arn>", "Actions": [...]}]` to `grant.json` and run the asset's command above with `--grant-permissions file://grant.json` in place of `--revoke-permissions file://revoke.json`. Assets the four lists did not cover, folder memberships and the user's settings are not in the record.
- A lost answer is reconciled from AWS: a grant by the asset's permissions, the delete by the user being gone. A user with the same name and another principal ID is one registered again after the delete (QuickSight registers a new principal when the person signs in again): the deleted principal is gone, and the record notes the new one. If AWS shows no delete after a few minutes, the user is `failed`: nothing more is sent from this plan.
- AWS refusing a write (a permission, a throttle) changes nothing: `apply` sends it again on the next run, after the checks. While no write has reached AWS, that run reads the user, its groups, its tags and the assets' permissions again and saves the recovery record again before it sends anything (a user in `granting` goes back to `planned` for it), so it never grants or deletes with an earlier run's copy. A refused grant never leads to the delete.
- A failed read changes nothing. An answer without its field (`User` with its `PrincipalId`, `Permissions`, a search's summary list, or a summary's ID) is a failed read (`EmptyAnswer`) or halts the run before the delete (the user stays `granted`): never "no such user" or "no assets". `Tags` and `GroupList` must be lists: AWS answers `[]` for none, so an answer without them (`{}`, nothing printed, or only `Status` and `RequestId`) or with another value is a failed read, never "no tags" or "no groups". A throttle, a server error or no answer exits 3: run it again. Any other error (a denial, a parameter AWS or the CLI rejects, missing credentials) gives the same answer on every run, so `apply` exits 1 with the reason: read it before running anything again. The same holds for a write the AWS CLI did not send.
- Until a first write has reached AWS, the plan's 24 hours still apply; after them, plan again. A user of a started plan with no write of its own that may have reached AWS when the 24 hours end gets none: it moves to `stopped`, and needs a new plan.

## Differences from CloudFix's hosted QuickSight idle users fixer

- The finding must be no older than 24 hours, the person types the user's name, and an administrator is deleted only with `--confirm-admin-delete`; the hosted fixer deletes on its recorded finding.
- Before the first write it checks the user, its tags and the receiver again, and saves the user's record, groups, tags and the assets' permissions; the hosted fixer keeps no record.
- A grant AWS answered without the receiver's permissions stops the run before the delete. Each write is sent once and reconciled from AWS after a lost answer; the hosted fixer retries each call up to five times, and its step runs the whole script up to three times.
- The receiver can be another user than the assessment's (`--receiver`), but never a reader.
- Each grant is confirmed by reading the asset's permissions, read again before the delete; the user's assets and sole-owner folders are searched at plan and again before the delete, and what the user owns with others must keep an owner the plan does not delete; the hosted fixer does none of these.
- The receiver must hold an owner role (`ADMIN`, `AUTHOR`, `ADMIN_PRO` or `AUTHOR_PRO`) and not be one AWS shows as not active. Like the hosted fixer, it grants the receiver the full owner-level action set on every listed asset, also where the idle user had only view access.

## Permissions

`quicksight:DescribeUser`, `quicksight:ListTagsForResource`, `quicksight:ListUserGroups`, `quicksight:Describe{Dashboard,Analysis,DataSet,DataSource,Folder}Permissions` and `quicksight:Search{Dashboards,Analyses,DataSets,DataSources,Folders}` to read; `quicksight:Update{Dashboard,Analysis,DataSet,DataSource}Permissions` and `quicksight:DeleteUserByPrincipalId` to apply. `sts:GetCallerIdentity` needs none. `plan` makes every read but `quicksight:ListUserGroups`: a search it is denied refuses the user at plan. AWS has no dry run for QuickSight writes, so a missing permission shows only when its write is sent; `plan.md` lists these writes. A refused grant stops the run before the delete.

<!-- begin: generated by scripts/fix.py guide -->
## Commands

Placeholders: `<region>` the user's QuickSight identity Region, from the user ARN; `<account-id>` the account ID; `<user-arn>` the idle user's ARN; `<user-name>` the idle user's `UserName`; `<principal-id>` the idle user's `PrincipalId`; `<receiver-arn>` the receiver's ARN; `<receiver-name>` the receiver's `UserName`; `<dashboard-id>` each listed dashboard; `<analysis-id>` each listed analysis; `<data-set-id>` each listed data set; `<data-source-id>` each listed data source; `<folder-id>` each folder the user owns, from the search of its folders.
Add `--profile <profile>` to each command when you use a named AWS CLI profile.

### 1. Check the account

Runs: plan, apply, status.

```sh
aws sts get-caller-identity --region <region>
```

- Check: `Account` is the account the finding is for; otherwise stop, the credentials point at another account.
- Permission: none (`sts:GetCallerIdentity` needs no permission)

### 2. Check the idle user

Runs: plan; apply before the grants and before the delete.

```sh
aws quicksight describe-user --aws-account-id <account-id> --namespace default --user-name <user-name> --region <region>
```

- Check: the user exists with `Arn` `<user-arn>` and `PrincipalId` `<principal-id>`; before the first grant and before the delete, its record is what the plan recorded. The finding is no older than 24 hours (`run.observed_at` in the assessment) and not dated later than now: otherwise it is refused, run the assessment again. A `Role` of `ADMIN` or `ADMIN_PRO` is an administrator of the QuickSight account: apply then needs `--confirm-admin-delete`, which `plan.md`'s apply command carries: the agent keeps it only when the person agreed to delete an administrator, and otherwise removes it.
- Permission: `quicksight:DescribeUser`
- If it fails: `ResourceNotFoundException`: the user is gone; nothing to change.

### 3. Check the user's tags

Runs: plan; apply before the first write and before the delete.

```sh
aws quicksight list-tags-for-resource --resource-arn <user-arn> --region <region>
```

- Check: no `cloudfix:dontFixIt` tag, whatever its value.
- Permission: `quicksight:ListTagsForResource`

### 4. Check the receiver

Runs: plan; apply before the grants and before the delete.

```sh
aws quicksight describe-user --aws-account-id <account-id> --namespace default --user-name <receiver-name> --region <region>
```

- Check: the receiver exists with `Arn` `<receiver-arn>`, is not the idle user, and its `Role` is `ADMIN`, `AUTHOR`, `ADMIN_PRO` or `AUTHOR_PRO`, a role that can own the assets; any other role, or none, is refused. So is a receiver whose `Active` is `false`; an answer without `Active` is not refused.
- Permission: `quicksight:DescribeUser`

### 5. Read the user's group memberships

Runs: apply, before the first write.

```sh
aws quicksight list-user-groups --aws-account-id <account-id> --namespace default --user-name <user-name> --region <region>
```

- Check: the whole `GroupList` is saved in the recovery record (the AWS CLI reads every page). An answer that still holds a `NextToken` stops the run before any change.
- Permission: `quicksight:ListUserGroups`

### 6. Read each dashboard's permissions

Runs: plan; apply before the first write, before and after each grant, and before the delete.

```sh
aws quicksight describe-dashboard-permissions --aws-account-id <account-id> --dashboard-id <dashboard-id> --region <region>
```

- Check: the dashboard exists; its `Permissions` are saved in the recovery record before anything changes. `ResourceNotFoundException`: it was deleted since the assessment, so there is nothing to grant. Before the delete, each granted one still shows the receiver with the granted actions; otherwise the run stops.
- Permission: `quicksight:DescribeDashboardPermissions`

### 7. Read each analysis's permissions

Runs: plan; apply before the first write, before and after each grant, and before the delete.

```sh
aws quicksight describe-analysis-permissions --aws-account-id <account-id> --analysis-id <analysis-id> --region <region>
```

- Check: the analysis exists; its `Permissions` are saved in the recovery record before anything changes. `ResourceNotFoundException`: it was deleted since the assessment, so there is nothing to grant. Before the delete, each granted one still shows the receiver with the granted actions; otherwise the run stops.
- Permission: `quicksight:DescribeAnalysisPermissions`

### 8. Read each data set's permissions

Runs: plan; apply before the first write, before and after each grant, and before the delete.

```sh
aws quicksight describe-data-set-permissions --aws-account-id <account-id> --data-set-id <data-set-id> --region <region>
```

- Check: the data set exists; its `Permissions` are saved in the recovery record before anything changes. `ResourceNotFoundException`: it was deleted since the assessment, so there is nothing to grant. Before the delete, each granted one still shows the receiver with the granted actions; otherwise the run stops.
- Permission: `quicksight:DescribeDataSetPermissions`

### 9. Read each data source's permissions

Runs: plan; apply before the first write, before and after each grant, and before the delete.

```sh
aws quicksight describe-data-source-permissions --aws-account-id <account-id> --data-source-id <data-source-id> --region <region>
```

- Check: the data source exists; its `Permissions` are saved in the recovery record before anything changes. `ResourceNotFoundException`: it was deleted since the assessment, so there is nothing to grant. Before the delete, each granted one still shows the receiver with the granted actions; otherwise the run stops.
- Permission: `quicksight:DescribeDataSourcePermissions`

### 10. Grant the receiver each dashboard

Runs: apply, after the recovery record is saved.

```sh
aws quicksight update-dashboard-permissions --aws-account-id <account-id> --dashboard-id <dashboard-id> --grant-permissions '[{"Principal":"<receiver-arn>","Actions":["quicksight:ListDashboardVersions","quicksight:DescribeDashboard","quicksight:DescribeDashboardPermissions","quicksight:DeleteDashboard","quicksight:UpdateDashboard","quicksight:UpdateDashboardPublishedVersion","quicksight:UpdateDashboardPermissions","quicksight:QueryDashboard"]}]' --region <region>
```

- Check: it answers without an error; the dashboard's permissions (step 6) then show the receiver with these actions. It adds to the existing permissions and revokes none.
- Permission: `quicksight:UpdateDashboardPermissions`
- If it fails: nothing is deleted yet. A lost answer: read the dashboard's permissions (step 6) before sending it again.

### 11. Grant the receiver each analysis

Runs: apply, after the recovery record is saved.

```sh
aws quicksight update-analysis-permissions --aws-account-id <account-id> --analysis-id <analysis-id> --grant-permissions '[{"Principal":"<receiver-arn>","Actions":["quicksight:DescribeAnalysis","quicksight:DescribeAnalysisPermissions","quicksight:DeleteAnalysis","quicksight:RestoreAnalysis","quicksight:UpdateAnalysis","quicksight:UpdateAnalysisPermissions","quicksight:QueryAnalysis"]}]' --region <region>
```

- Check: it answers without an error; the analysis's permissions (step 7) then show the receiver with these actions. It adds to the existing permissions and revokes none.
- Permission: `quicksight:UpdateAnalysisPermissions`
- If it fails: nothing is deleted yet. A lost answer: read the analysis's permissions (step 7) before sending it again.

### 12. Grant the receiver each data set

Runs: apply, after the recovery record is saved.

```sh
aws quicksight update-data-set-permissions --aws-account-id <account-id> --data-set-id <data-set-id> --grant-permissions '[{"Principal":"<receiver-arn>","Actions":["quicksight:DescribeDataSet","quicksight:DescribeDataSetPermissions","quicksight:PassDataSet","quicksight:DescribeIngestion","quicksight:ListIngestions","quicksight:UpdateDataSet","quicksight:DeleteDataSet","quicksight:CreateIngestion","quicksight:CancelIngestion","quicksight:UpdateDataSetPermissions","quicksight:PutDataSetRefreshProperties","quicksight:UpdateRefreshSchedule","quicksight:DeleteRefreshSchedule","quicksight:DeleteDataSetRefreshProperties","quicksight:CreateRefreshSchedule","quicksight:DescribeRefreshSchedule","quicksight:ListRefreshSchedules","quicksight:DescribeDataSetRefreshProperties"]}]' --region <region>
```

- Check: it answers without an error; the data set's permissions (step 8) then show the receiver with these actions. It adds to the existing permissions and revokes none.
- Permission: `quicksight:UpdateDataSetPermissions`
- If it fails: nothing is deleted yet. A lost answer: read the data set's permissions (step 8) before sending it again.

### 13. Grant the receiver each data source

Runs: apply, after the recovery record is saved.

```sh
aws quicksight update-data-source-permissions --aws-account-id <account-id> --data-source-id <data-source-id> --grant-permissions '[{"Principal":"<receiver-arn>","Actions":["quicksight:UpdateDataSourcePermissions","quicksight:DescribeDataSourcePermissions","quicksight:PassDataSource","quicksight:DescribeDataSource","quicksight:DeleteDataSource","quicksight:UpdateDataSource"]}]' --region <region>
```

- Check: it answers without an error; the data source's permissions (step 9) then show the receiver with these actions. It adds to the existing permissions and revokes none.
- Permission: `quicksight:UpdateDataSourcePermissions`
- If it fails: nothing is deleted yet. A lost answer: read the data source's permissions (step 9) before sending it again.

### 14. Search the user's dashboards

Runs: plan; apply, before the delete.

```sh
aws quicksight search-dashboards --aws-account-id <account-id> --filters '[{"Name":"QUICKSIGHT_USER","Operator":"StringEquals","Value":"<user-arn>"}]' --region <region>
```

- Check: `DashboardSummaryList` is a list, each item with its `DashboardId`, and the answer holds no `NextToken` (the AWS CLI reads every page); otherwise plan refuses the user, and at apply the delete is not sent: the run halts, the state stays `granted` and `apply` exits 1. Every `DashboardId` in it is one the finding lists and that still exists (at apply: one the receiver was granted); any other one is refused at plan and stops the run before the delete: the finding did not list it, or AWS read it as gone. Only the identity Region is searched: assets in other Regions are not (`plan.md` says so).
- Permission: `quicksight:SearchDashboards`

### 15. Search the user's analyses

Runs: plan; apply, before the delete.

```sh
aws quicksight search-analyses --aws-account-id <account-id> --filters '[{"Name":"QUICKSIGHT_USER","Operator":"StringEquals","Value":"<user-arn>"}]' --region <region>
```

- Check: `AnalysisSummaryList` is a list, each item with its `AnalysisId`, and the answer holds no `NextToken` (the AWS CLI reads every page); otherwise plan refuses the user, and at apply the delete is not sent: the run halts, the state stays `granted` and `apply` exits 1. Every `AnalysisId` in it whose `Status` is not `DELETED` is one the finding lists and that still exists (at apply: one the receiver was granted); any other one is refused at plan and stops the run before the delete: the finding did not list it, or AWS read it as gone. Only the identity Region is searched: assets in other Regions are not (`plan.md` says so).
- Permission: `quicksight:SearchAnalyses`

### 16. Search the user's data sets

Runs: plan; apply, before the delete.

```sh
aws quicksight search-data-sets --aws-account-id <account-id> --filters '[{"Name":"DIRECT_QUICKSIGHT_SOLE_OWNER","Operator":"StringEquals","Value":"<user-arn>"}]' --region <region>
```

- Check: `DataSetSummaries` is a list, each item with its `DataSetId`, and the answer holds no `NextToken` (the AWS CLI reads every page); otherwise plan refuses the user, and at apply the delete is not sent: the run halts, the state stays `granted` and `apply` exits 1. Every `DataSetId` in it is one the finding lists and that still exists (at apply: one the receiver was granted); any other one is refused at plan and stops the run before the delete: the finding did not list it, or AWS read it as gone. Only the identity Region is searched: assets in other Regions are not (`plan.md` says so).
- Permission: `quicksight:SearchDataSets`

### 17. Search the user's data sources

Runs: plan; apply, before the delete.

```sh
aws quicksight search-data-sources --aws-account-id <account-id> --filters '[{"Name":"DIRECT_QUICKSIGHT_SOLE_OWNER","Operator":"StringEquals","Value":"<user-arn>"}]' --region <region>
```

- Check: `DataSourceSummaries` is a list, each item with its `DataSourceId`, and the answer holds no `NextToken` (the AWS CLI reads every page); otherwise plan refuses the user, and at apply the delete is not sent: the run halts, the state stays `granted` and `apply` exits 1. Every `DataSourceId` in it is one the finding lists and that still exists (at apply: one the receiver was granted); any other one is refused at plan and stops the run before the delete: the finding did not list it, or AWS read it as gone. Only the identity Region is searched: assets in other Regions are not (`plan.md` says so).
- Permission: `quicksight:SearchDataSources`

### 18. Search the user's sole-owner folders

Runs: plan; apply, before the delete.

```sh
aws quicksight search-folders --aws-account-id <account-id> --filters '[{"Name":"DIRECT_QUICKSIGHT_SOLE_OWNER","Operator":"StringEquals","Value":"<user-arn>"}]' --region <region>
```

- Check: `FolderSummaryList` is a list, each item with its `FolderId`, and the answer holds no `NextToken` (the AWS CLI reads every page); otherwise plan refuses the user, and at apply the delete is not sent: the run halts, the state stays `granted` and `apply` exits 1. No folder is listed: a folder the user is the sole owner of is refused at plan and stops the run before the delete, since the finding lists no folders and the fixer hands none over. `UnsupportedUserEditionException`: the account's edition has no folders, so there is none. Only the identity Region is searched: assets in other Regions are not (`plan.md` says so).
- Permission: `quicksight:SearchFolders`

### 19. Search every data set the user owns, with others too

Runs: plan; apply, before the delete.

```sh
aws quicksight search-data-sets --aws-account-id <account-id> --filters '[{"Name":"DIRECT_QUICKSIGHT_OWNER","Operator":"StringEquals","Value":"<user-arn>"}]' --region <region>
```

- Check: `DataSetSummaries` is a list, complete and with each `DataSetId`, as for the searches above. Each one the finding does not list (at apply: the receiver was not granted): its permissions (step 8) show `quicksight:UpdateDataSetPermissions` for a principal this plan does not delete (another user or a group), an owner who stays; otherwise the user is refused at plan, and the run stops before the delete. At plan every user the plan command names counts as deleted, also one the plan then refuses; at apply a user of the plan that was refused or stopped stays. One read as gone has no owner to lose.
- Permission: `quicksight:SearchDataSets`

### 20. Search every data source the user owns, with others too

Runs: plan; apply, before the delete.

```sh
aws quicksight search-data-sources --aws-account-id <account-id> --filters '[{"Name":"DIRECT_QUICKSIGHT_OWNER","Operator":"StringEquals","Value":"<user-arn>"}]' --region <region>
```

- Check: `DataSourceSummaries` is a list, complete and with each `DataSourceId`, as for the searches above. Each one the finding does not list (at apply: the receiver was not granted): its permissions (step 9) show `quicksight:UpdateDataSourcePermissions` for a principal this plan does not delete (another user or a group), an owner who stays; otherwise the user is refused at plan, and the run stops before the delete. At plan every user the plan command names counts as deleted, also one the plan then refuses; at apply a user of the plan that was refused or stopped stays. One read as gone has no owner to lose.
- Permission: `quicksight:SearchDataSources`

### 21. Search every folder the user owns, with others too

Runs: plan; apply, before the delete.

```sh
aws quicksight search-folders --aws-account-id <account-id> --filters '[{"Name":"DIRECT_QUICKSIGHT_OWNER","Operator":"StringEquals","Value":"<user-arn>"}]' --region <region>
```

- Check: `FolderSummaryList` is a list, complete and with each `FolderId`, as for the searches above; `UnsupportedUserEditionException` means no folders. Each one the finding does not list (at apply: the receiver was not granted): its permissions (step 22) show `quicksight:UpdateFolderPermissions` for a principal this plan does not delete (another user or a group), an owner who stays; otherwise the user is refused at plan, and the run stops before the delete. At plan every user the plan command names counts as deleted, also one the plan then refuses; at apply a user of the plan that was refused or stopped stays. One read as gone has no owner to lose.
- Permission: `quicksight:SearchFolders`

### 22. Read the permissions of each folder the user owns

Runs: plan; apply, before the delete.

```sh
aws quicksight describe-folder-permissions --aws-account-id <account-id> --folder-id <folder-id> --region <region>
```

- Check: `Permissions` is a list and the answer holds no `NextToken` (the AWS CLI reads every page); otherwise plan refuses the user, and at apply the delete is not sent: the run halts, the state stays `granted` and `apply` exits 1. `ResourceNotFoundException`: the folder is gone.
- Permission: `quicksight:DescribeFolderPermissions`

### 23. Delete the idle user

Runs: apply, only after every grant succeeded, with the user's name typed back.

```sh
aws quicksight delete-user-by-principal-id --aws-account-id <account-id> --namespace default --principal-id <principal-id> --region <region>
```

- Check: it answers without an error. AWS cannot undo it: a user registered again with the same name is a new principal.
- Permission: `quicksight:DeleteUserByPrincipalId`
- If it fails: a lost answer: do not send it again; step 24 shows whether the user is gone.

### 24. Verify the user is gone

Runs: apply.

```sh
aws quicksight describe-user --aws-account-id <account-id> --namespace default --user-name <user-name> --region <region>
```

- Check: `ResourceNotFoundException`, or a user with another `PrincipalId`: one registered again with the same name, a new principal; the deleted one is gone.
- Permission: `quicksight:DescribeUser`

## States and recovery

| State | What it means | What to do |
| --- | --- | --- |
| `planned` | Approved, nothing sent yet; or AWS refused the first write, so nothing changed. | Run `apply` again. |
| `granting` | The recovery record is saved; some grants may have been sent. The user still exists. | Run `apply` again: it checks each asset's permissions and grants only what is missing. When no write has reached AWS yet, it first goes back to `planned`: it reads the user again and saves the recovery record again. |
| `granted` | Every grant succeeded; the user still exists. | Run `apply` again: it checks the user and deletes it. When no write has reached AWS yet, it first reads the user's groups, tags and the assets' permissions again and saves the recovery record again. |
| `delete_submitted` | The delete was sent. | Run `apply` again: it checks that the user is gone. |
| `deleted` | The user is deleted and the receiver holds owner-level permissions on the listed assets that still exist. The recovery record keeps the user's record, groups, tags and the assets' permissions before the change. | Nothing to clean up. AWS cannot undo the delete: registering a user again gives a new principal, which you add back to the saved groups and grant the saved permissions (the fix guide's Recovery has the commands). |
| `failed` | A write's answer was lost and AWS shows no sign of it, or AWS failed a step. Read `reason`. | Run `status`, then plan again. Nothing is sent again from this record; grants already made stay, and the recovery record lists them. |
| `stopped` | The user (its record, tags or assets), the receiver or the finding's age changed since the plan, or the plan expired before anything was sent for it, so nothing more was sent. | Run `status`, then assess and plan again. Grants already made stay; the recovery record lists the permissions before them. |
<!-- end: generated -->
