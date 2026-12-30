# CloudFix AI

AWS cost optimization skills for your agent. **Public preview: ten assessments.** Five run locally. Five more send evidence your agent collects to the CloudFix Agent API, which answers with the verdict. Nine of the ten, all five local skills and four Agent API skills, can also make the change they recommend, through a bundled fixer that runs only after you approve its plan. A separate skill, [CloudFix sign-up](#sign-up-for-cloudfix), signs you up for CloudFix itself.

Give your agent this repository URL and name the assessment you want. It can select a full commit SHA and fetch the complete skill package without a GitHub login or permanent installation. Use your existing AWS access; the assessments require no CloudFix account, token or new AWS infrastructure. The five local skills contact no CloudFix service, except to send [feedback](FEEDBACK.md) you approve. Implementation source, build tooling, tests and customer run data are maintained separately.

## Local skills

Each local package contains `SKILL.md`, `scripts/assess.py`, its fixer `scripts/fix.py` and its complete `references/` folder. Your agent runs `assess.py`, which needs Python 3.9 or later and AWS CLI v2, installs nothing and makes read-only AWS calls. If your agent cannot run code, it follows `references/guided.md`: the same documented finder rules with its existing AWS tools and calculator. Results include saved evidence, `assessment.json` and a customer report. An assessment does not authorize resource changes.

| Skill | Assessment | Preview qualification |
| --- | --- | --- |
| [GP2 to GP3](skills/co-gp2-to-gp3/SKILL.md) | Identify EBS GP2 conversions and calculate proposed settings | Savings are estimates at AWS list prices and can differ from your bill; sizing does not establish application performance. |
| [Unattached EBS volumes](skills/co-ebs-unattached/SKILL.md) | Assess detached volumes for a snapshot, archive and removal proposal | Current cost and modeled archive cost have different evidence; a fallback archive price must remain labelled. |
| [S3 Intelligent-Tiering](skills/co-s3-intelligent-tiering/SKILL.md) | Assess transitions from Standard and Standard-IA storage | Future tier mix and savings are modeled; missing size or usage metrics can leave an assessment partial. |
| [CloudFront compression](skills/co-cloudfront-compression/SKILL.md) | Identify cache behaviors with compression disabled | CloudFix's model (65% of a week's downloads) at the AWS list price, labelled as not tracked by CloudFix. Where the model cannot attribute a saving, it is shown as not established. `--economics-mode technical_only` gives the checks alone. |
| [QuickSight idle users](skills/co-quicksight-idle-users/SKILL.md) | Assess recorded activity, user eligibility and subscription costs | Activity coverage can be incomplete. A list-price subscription rate does not prove the saving from removing one user. |

These are public previews for feedback and iteration. Trial assessments found pricing differences that are still being investigated; independent comparison against AWS MCP is not yet complete. Passing the result schema does not establish the accuracy of the underlying evidence or guarantee savings. Keep every result's qualifications visible. Never treat missing information as zero or add overlapping savings together.

## Agent API skills

Each package contains `SKILL.md`, `scripts/collect.py` and `references/request.md`; RDS idle clusters, RDS log exports, gp3 to st1 and Aurora I/O-Optimized to Standard also hold a fixer (see [Fixers](#fixers)). The assessment needs Python 3.9 or later, AWS CLI v2 and `curl` on the machine. Your agent runs `collect.py`, which collects the evidence with your read-only AWS access and writes each request for you to review; after your yes, the agent sends it to the CloudFix Agent API (`https://app.cloudfix.com/api/v3/agent/`, anonymous, no token). CloudFix runs the check and answers with the verdict and the savings; it never connects to your account. The served [OpenAPI definition](https://app.cloudfix.com/api/v3/agent/openapi.json) is the contract.

| Skill | Assessment | Preview qualification |
| --- | --- | --- |
| [RDS idle clusters](skills/co-rds-idle-clusters/SKILL.md) | Find idle RDS DB instances and clusters that can be deleted | Costs and savings are estimates at AWS list prices, not billed amounts; a resource without a price is not assessed. |
| [RDS log exports](skills/co-rds-log-exports/SKILL.md) | Find RDS CloudWatch log exports that can be turned off | Costs and savings are estimates at AWS list prices, not billed amounts; a resource without a price is not assessed. |
| [gp3 to st1](skills/co-gp3-to-st1/SKILL.md) | Find gp3 volumes that fit a throughput-optimized or cold HDD type | One volume with 30 days of metrics fills one call; many volumes need many calls. |
| [EKS end-of-life versions](skills/co-eks-eol-versions/SKILL.md) | Find EKS clusters that pay or will pay for extended support | The saving is a list-price premium, not a billed amount. |
| [Aurora I/O-Optimized to Standard](skills/co-aurora-standard/SKILL.md) | Find Aurora clusters that cost less on Standard storage | Costs and savings are estimates at AWS list prices, not billed amounts; a resource without a price is not assessed. |

**What leaves your machine:** the Region, the settings, creation times, metric series and cost figures of the assessed resources. Every identifier is replaced by an alias such as `db-1`; account IDs, resource IDs, names, endpoints and tags are never sent, and an ARN is rebuilt from aliases with its real partition and Region. The Aurora skill also sends the account's list of Aurora global databases with the aliased ARN of every member cluster, also of clusters it does not assess and in any Region: the finder requires the whole list. The agent shows you the exact data and asks for a yes before it sends anything; your request to run the check is not that yes. CloudFix keeps no assessment request body; its access log and product analytics keep the metadata of each call, which the skill lists. The API is throttled and has limits per call; the definition states them.

### Fixers

Nine packages also hold `scripts/fix.py` and `references/fix-guide.md`: the five local skills, and RDS idle clusters, RDS log exports, gp3 to st1 and Aurora I/O-Optimized to Standard. After an assessment recommends a resource (for an Agent API skill, the saved Agent API answer), your agent runs `fix.py plan`, which only reads, and shows you the plan. It runs `fix.py apply` only after you approve that plan in the conversation. A fixer needs Python 3.9 or later and the AWS CLI, also for an Agent API skill. It uses your own AWS credentials, sends nothing to CloudFix, and refuses a resource tagged `cloudfix:dontFixIt`. Each guide lists every command its fixer runs, its other refusals and requirements (some fixers' `apply` needs macOS or Linux), and how to go back.

| Fixer | What `apply` changes |
| --- | --- |
| GP2 to GP3 | Makes a recovery snapshot and changes the volume to gp3. AWS cannot cancel a submitted modification. |
| Unattached EBS volumes | Snapshots the volume, keeps the snapshot as the recovery point and deletes the volume. AWS cannot undo the deletion. |
| S3 Intelligent-Tiering | Adds a lifecycle rule that moves objects to Intelligent-Tiering and keeps the bucket's other rules. Removing the rule moves nothing back. |
| CloudFront compression | Turns on compression for every cache behavior, with a cache policy that allows gzip and brotli. |
| QuickSight idle users | Gives a receiver owner permissions on the user's assets, then deletes the user. AWS cannot undo the deletion. |
| RDS idle clusters | Deletes the database and keeps a final snapshot. AWS cannot undo the deletion; a restore is a new database with a new endpoint. |
| RDS log exports | Turns off the database's log exports to CloudWatch Logs, applied immediately. The log groups and their logs stay, and the recovery record holds the command that turns the same exports back on. |
| gp3 to st1 | Makes a recovery snapshot and changes the volume to st1 or sc1, growing one smaller than 125 GiB. AWS cannot cancel a submitted modification, and a grown volume cannot shrink. |
| Aurora I/O-Optimized to Standard | Switches the cluster's storage to Aurora Standard, applied immediately. |

### Try a skill

Start a fresh conversation with an agent that can read the package, access your AWS account and run local commands or calculations. For example:

> Read https://github.com/trilogy-group/cloudfix-ai and follow its unattached EBS volumes skill for AWS account ACCOUNT_ID, region REGION, using my existing AWS access. Assess the opportunities and explain estimated savings and limitations. Label every amount as an estimate at AWS list prices. Prepare any proposed change for review, but do not apply changes or merge a PR.

Replace the skill name, account and region. CloudFront defaults to CloudFix's model at the AWS list price; ask for `technical_only` for the checks alone. Read the chosen skill's access requirements before collection; no assessment reads your billing data. Never paste credentials into a conversation.

For agents:

1. Resolve this repository's selected revision to one full commit SHA. Record it and fetch `README.md`, `FEEDBACK.md`, `LICENSE` and **every file in the chosen `skills/<skill-name>/` folder** from that same commit. Preserve the `references/` and `scripts/` hierarchy. Fetching only `SKILL.md` is insufficient.
2. With Git, clone the repository into a new directory, record `git rev-parse HEAD`, and keep that checkout unchanged for the run. With HTTP, enumerate the selected folder at the pinned commit and fetch its complete contents from `https://raw.githubusercontent.com/trilogy-group/cloudfix-ai/<commit-sha>/`. Do not mix files from a moving branch.
3. Read the whole `SKILL.md`. An Agent API skill runs no assessment script: follow its `SKILL.md` and `references/request.md`, and skip the rest of this step. For a local skill, run `scripts/assess.py` as it states; do not rewrite its collection, checks or calculations. If you cannot run code, follow `references/guided.md` and read each reference at the stage that names it. Use the skill's exact rules and a calculator or existing execution tool for calculations; do not invent or mentally estimate numbers. A result is a **skill assessment**, not JSON emitted by the original finder.
4. Save complete evidence, the assessment and the report outside the package checkout. On the guided path, the six stages cover scope/access, collection, analysis, costing, verification and reporting, with the exact order and prerequisites stated in each skill. Incomplete evidence and rejected candidates are valid outcomes.
5. Assessment and proposal preparation do not authorize AWS writes, deployment or merging. Follow the selected skill's change limitations and require explicit authorization for any later execution.

The files can be used directly. Permanent installation is optional; if your harness supports skill discovery, copy the complete selected folder and licence to its skill directory. No product profile is required. Only the Agent API skills, the CloudFix sign-up skill and [feedback](FEEDBACK.md) send data to CloudFix, and only after you agree. Your harness may send data to its model provider under your settings; keep customer evidence and billing data private. To tell CloudFix about a problem or an idea, ask your agent to follow [FEEDBACK.md](FEEDBACK.md): it shows you the message first and sends it privately, with your email address if you want an answer. To discuss it in the open, use a redacted description in [GitHub issues](https://github.com/trilogy-group/cloudfix-ai/issues).

### Optional permanent installation

Your agent can use the fetched files directly. Permanent installation is useful only if you want the harness to discover the skill automatically in later conversations.

From the cloned `cloudfix-ai` directory, choose the appropriate personal location and replace `<skill-name>`:

   **Claude Code:**

   ```sh
   mkdir -p "$HOME/.claude/skills"
   test ! -e "$HOME/.claude/skills/<skill-name>" && cp -R skills/<skill-name> "$HOME/.claude/skills/" && cp LICENSE "$HOME/.claude/skills/<skill-name>/"
   ```

   **Codex:**

   ```sh
   mkdir -p "$HOME/.agents/skills"
   test ! -e "$HOME/.agents/skills/<skill-name>" && cp -R skills/<skill-name> "$HOME/.agents/skills/" && cp LICENSE "$HOME/.agents/skills/<skill-name>/"
   ```

These commands stop if the destination already exists and include the licence in a new copy. For an upgrade, replace only the previous managed skill directory after checking for local changes, so old development files cannot survive an overlay. The earlier Node executable (`scripts/gp2.cjs`) and the separate `co-gp2-to-gp3-guided` package are retired: `co-gp2-to-gp3` now holds the script and the guided path. If you installed `co-gp2-to-gp3-guided` or the earlier `co-gp2-to-gp3-tool` package, remove that old managed copy after the same check. No product profile file is required.

## Sign up for CloudFix

[CloudFix sign-up](skills/cloudfix-signup/SKILL.md) is not an assessment. It signs you up for CloudFix and deploys CloudFix's onboarding CloudFormation stack into your AWS account, with the AWS CLI credentials in your shell. The stack creates the IAM roles CloudFix uses in the account and a Cost and Usage Report; the skill explains each part before it asks. It runs read-only checks first and creates nothing without your explicit yes. If you choose, it then connects your agent to CloudFix's findings over MCP. For the sign-up, it sends CloudFix your name, email address and company, which agent you use (Claude Code, Codex or other) and that you accept the terms. If it connects your agent after the sign-up, it also sends your AWS account ID. If you already have a CloudFix login, it connects an agent that can sign in to CloudFix, such as Claude Code or Codex, by signing in instead. An agent that can't sign in yet, such as VS Code, Windsurf or Zed, needs a token: an admin of your CloudFix tenant creates it in CloudFix under Settings → API Tokens, with the role "Agent (read-only findings)", once the stack has reported to CloudFix and CloudFix can confirm it, and you add it to that agent's MCP settings yourself.

The skill is the single file `SKILL.md`. It checks the version CloudFix publishes against its own and tells you when a newer one is out. For Claude Code, install it with:

```sh
mkdir -p ~/.claude/skills/cloudfix-signup && command curl -q -fsSo ~/.claude/skills/cloudfix-signup/SKILL.md https://cloudfix.com/agent/skills/cloudfix-signup/SKILL.md
```

This command ignores your `.curlrc`. If your network needs a proxy or CA bundle that is set only there, export it in `HTTPS_PROXY` or `CURL_CA_BUNDLE` first.

For Codex, use `~/.agents/skills/cloudfix-signup` in both places. Then ask your agent to sign you up for CloudFix.

## Licence

The [CloudFix AI Public Preview License](LICENSE) permits free use to assess and optimize AWS accounts you own or are authorized to manage. Redistribution and offering the package as a hosted service are reserved to the rights holders. This is a source-available preview, not an open-source licence.

For more AWS optimization options, see [CloudFix](https://cloudfix.com/). No assessment here requires CloudFix registration.
