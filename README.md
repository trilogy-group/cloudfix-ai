# CloudFix AI

AWS cost optimization skills for your agent. **Public preview: ten assessments.** Five run locally. Five more send evidence your agent collects to the CloudFix Agent API, which answers with the verdict. Eight of the ten can also make their change after you approve it: see [Fixers](#fixers).

Give your agent this repository URL and name the assessment you want. It can select a full commit SHA and fetch the complete skill package without a GitHub login or permanent installation. Use your existing AWS access; no CloudFix account, token or new AWS infrastructure is required. The five local skills contact no CloudFix service. Implementation source, build tooling, tests and customer run data are maintained separately.

## Local skills

Each local package contains `SKILL.md`, `scripts/assess.py`, `scripts/fix.py` and its complete `references/` folder. Your agent runs the assessment script, which needs Python 3.9 or later and AWS CLI v2, installs nothing and makes read-only AWS calls. If your agent cannot run code, it follows `references/guided.md`: the same documented finder rules with its existing AWS tools and calculator. Results include saved evidence, `assessment.json` and a customer report. An assessment does not authorize resource changes.

| Skill | Assessment | Preview qualification |
| --- | --- | --- |
| [GP2 to GP3](skills/co-gp2-to-gp3/SKILL.md) | Identify EBS GP2 conversions and calculate proposed settings | Effective-rate estimates can differ from historical per-volume bills; sizing does not establish application performance. |
| [Unattached EBS volumes](skills/co-ebs-unattached/SKILL.md) | Assess detached volumes for a snapshot, archive and removal proposal | Current cost and modeled archive cost have different evidence; a fallback archive price must remain labelled. |
| [S3 Intelligent-Tiering](skills/co-s3-intelligent-tiering/SKILL.md) | Assess transitions from Standard and Standard-IA storage | Future tier mix and savings are modeled; missing size or billing history can leave an assessment partial. |
| [CloudFront compression](skills/co-cloudfront-compression/SKILL.md) | Identify cache behaviors with compression disabled | CloudFix's model (65% of a week's downloads) at the AWS list price, labelled as not tracked by CloudFix. Where the model cannot attribute a saving, it is shown as not established. `--economics-mode technical_only` gives the checks alone. |
| [QuickSight idle users](skills/co-quicksight-idle-users/SKILL.md) | Assess recorded activity, user eligibility and subscription costs | Activity coverage can be incomplete. An effective subscription rate does not prove the saving from removing one user. |

These are public previews for feedback and iteration. Trial assessments found pricing differences that are still being investigated; independent comparison against AWS MCP is not yet complete. Passing the result schema does not establish the accuracy of the underlying evidence or guarantee savings. Keep every result's qualifications visible. Never treat missing information as zero or add overlapping savings together.

## Agent API skills

Each package contains `SKILL.md` and `references/request.md`, and no assessment script. Three of them (RDS idle clusters, gp3 to st1, Aurora) also hold a fixer. Your agent needs `curl` and `jq` on the machine. Your agent collects the evidence with your read-only AWS access and sends it to the CloudFix Agent API (`https://app.cloudfix.com/api/v3/agent/`, anonymous, no token). CloudFix runs the check and answers with the verdict and the savings; it never connects to your account. The served [OpenAPI definition](https://app.cloudfix.com/api/v3/agent/openapi.json) is the contract.

| Skill | Assessment | Preview qualification |
| --- | --- | --- |
| [RDS idle clusters](skills/co-rds-idle-clusters/SKILL.md) | Find idle RDS DB instances and clusters that can be deleted | Costs come from your billing report; without a readable report the resource is not assessed. |
| [RDS log exports](skills/co-rds-log-exports/SKILL.md) | Find RDS CloudWatch log exports that can be turned off | Costs come from your billing report; without a readable report the resource is not assessed. |
| [gp3 to st1](skills/co-gp3-to-st1/SKILL.md) | Find gp3 volumes that fit a throughput-optimized or cold HDD type | One volume with 30 days of metrics fills one call; many volumes need many calls. |
| [EKS end-of-life versions](skills/co-eks-eol-versions/SKILL.md) | Find EKS clusters that pay or will pay for extended support | The saving is a list-price premium, not a billed amount. |
| [Aurora I/O-Optimized to Standard](skills/co-aurora-standard/SKILL.md) | Find Aurora clusters that cost less on Standard storage | Costs come from your billing report; without a readable report the resource is not assessed. |

**What leaves your machine:** the AWS records of the assessed resources (IDs, ARNs, settings, metric series, cost figures and the account ID). The Aurora skill also sends the account's list of Aurora global databases and their member cluster ARNs, also of clusters it does not assess: the finder requires the whole list. Tag values are never sent. The agent states this and asks for a yes before the first call, unless your request already agrees. CloudFix keeps no request body; its access log keeps the metadata of each call, which the skill lists. The API is throttled and has limits per call; the definition states them.

## Fixers

Eight packages also hold `scripts/fix.py` and `references/fix-guide.md`. After an assessment recommends a resource, your agent runs `fix.py plan`, which only reads, and shows you the plan. It runs `fix.py apply` only after you approve that plan in the conversation; a deletion also needs the resource's name typed back. `apply` saves a recovery point, makes the change, verifies it and records each step, so a run that stops continues where it stopped; it needs macOS or Linux. A fixer uses your own AWS credentials and sends nothing to CloudFix. Each guide lists every command, what the fixer refuses and how to go back.

| Skill | Change after your approval | The way back and its limits |
| --- | --- | --- |
| [GP2 to GP3](skills/co-gp2-to-gp3/references/fix-guide.md) | Snapshots the volume, then changes it to gp3 | The recovery snapshot. AWS cannot cancel a submitted modification. |
| [gp3 to st1](skills/co-gp3-to-st1/references/fix-guide.md) | Snapshots the volume, then changes it to st1 or sc1; a volume below 125 GiB grows | The recovery snapshot, or a second modification to gp3. A volume that grew cannot shrink. |
| [Unattached EBS volumes](skills/co-ebs-unattached/references/fix-guide.md) | Snapshots the volume, archives the snapshot of an st1, sc1 or standard volume, then deletes the volume | AWS cannot undo the deletion. The snapshot is the only copy; a volume made from it is a new volume. |
| [S3 Intelligent-Tiering](skills/co-s3-intelligent-tiering/references/fix-guide.md) | Adds the lifecycle rule `CloudFix-Standard-To-Sit` to the rules the bucket has | The saved configuration is written back. Objects already moved stay in Intelligent-Tiering. |
| [CloudFront compression](skills/co-cloudfront-compression/references/fix-guide.md) | Turns on `Compress` for every cache behaviour, each with a cache policy that serves gzip and brotli | The saved configurations are written back. A cache policy the fixer made stays. |
| [QuickSight idle users](skills/co-quicksight-idle-users/references/fix-guide.md) | Grants a receiver the user's listed assets, then deletes the user | AWS cannot undo the delete. A user registered again is a new principal. |
| [RDS idle clusters](skills/co-rds-idle-clusters/references/fix-guide.md) | Deletes the database and keeps a final snapshot | AWS cannot undo the delete. A database restored from the snapshot is a new database with a new endpoint. |
| [Aurora I/O-Optimized to Standard](skills/co-aurora-standard/references/fix-guide.md) | Switches the cluster's storage to Aurora Standard | A switch back to I/O-Optimized, which AWS allows only once every 30 days. |

The EKS end-of-life versions and RDS log exports packages hold no fixer and change no resource.

## Try a skill

Start a fresh conversation with an agent that can read the package, access your AWS account and run local commands or calculations. For example:

> Read https://github.com/trilogy-group/cloudfix-ai and follow its unattached EBS volumes skill for AWS account ACCOUNT_ID, region REGION, using my existing AWS access. Assess the opportunities and explain estimated savings and limitations. Use my billed rates where my billing access permits, and label every amount that uses AWS list prices. Prepare any proposed change for review, but do not apply changes or merge a PR.

Replace the skill name, account, region and pricing preference. CloudFront defaults to CloudFix's model at the AWS list price; ask for `technical_only` for the checks alone. Read the chosen skill's access and billing requirements before collection; Cost Explorer requests incur AWS charges. Never paste credentials into a conversation.

For agents:

1. Resolve this repository's selected revision to one full commit SHA. Record it and fetch `README.md`, `LICENSE` and **every file in the chosen `skills/<skill-name>/` folder** from that same commit. Preserve the `references/` and `scripts/` hierarchy. Fetching only `SKILL.md` is insufficient.
2. With Git, clone the repository into a new directory, record `git rev-parse HEAD`, and keep that checkout unchanged for the run. With HTTP, enumerate the selected folder at the pinned commit and fetch its complete contents from `https://raw.githubusercontent.com/trilogy-group/cloudfix-ai/<commit-sha>/`. Do not mix files from a moving branch.
3. Read the whole `SKILL.md`. An Agent API skill has no assessment script: follow its `SKILL.md` and `references/request.md`, and skip the rest of this step. For a local skill, run `scripts/assess.py` as it states; do not rewrite its collection, checks or calculations. If you cannot run code, follow `references/guided.md` and read each reference at the stage that names it. Use the skill's exact rules and a calculator or existing execution tool for calculations; do not invent or mentally estimate numbers. A result is a **skill assessment**, not JSON emitted by the original finder.
4. Save complete evidence, the assessment and the report outside the package checkout. On the guided path, the six stages cover scope/access, collection, analysis, costing, verification and reporting, with the exact order and prerequisites stated in each skill. Incomplete evidence and rejected candidates are valid outcomes.
5. Assessment and proposal preparation do not authorize AWS writes, deployment or merging. Follow the selected skill's change limitations and require explicit authorization for any later execution. A fixer's `apply` runs only on the person's approval of the plan it showed.

The files can be used directly. Permanent installation is optional; if your harness supports skill discovery, copy the complete selected folder and licence to its skill directory. No product profile is required. Only the Agent API skills send data to CloudFix, and only after you agree. Your harness may send data to its model provider under your settings; keep customer evidence and billing data private. Report problems using a redacted description in [GitHub issues](https://github.com/trilogy-group/cloudfix-ai/issues).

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

## Licence

The [CloudFix AI Public Preview License](LICENSE) permits free use to assess and optimize AWS accounts you own or are authorized to manage. Redistribution and offering the package as a hosted service are reserved to the rights holders. This is a source-available preview, not an open-source licence.

For more AWS optimization options, see [CloudFix](https://cloudfix.com/). No skill here requires CloudFix registration.
