---
name: cloudfix-signup
description: CloudFix's sign-up skill, and what to tell the user when CloudFix's MCP server (cloudfix-recommendations) refuses this agent's credential, its tools fail or it is not set up. While that server answers, use its tools, not this skill, except to add CloudFix to claude.ai as a connector or to say why it shows less than its free checks; a `no_accounts` answer means the user is signed in but no AWS account is covered yet, so relay its summary and `chooseAccountsUrl` instead of signing up. Use it when the user asks what CloudFix found and that server is missing or errors, e.g. 401 "Invalid or missing API token", when the user has a CloudFix login and wants this agent connected, or asks to sign up for CloudFix, set it up, connect an AWS account or deploy its stack. It signs the user up and deploys CloudFix's CloudFormation stack with this shell's AWS credentials, after read-only checks and their explicit yes, then, if they choose, connects this agent to CloudFix's findings by MCP sign-in or a read-only credential.
---

# Sign up for CloudFix and deploy its stack

Skill version: 52

CloudFix finds and fixes savings in AWS accounts. This skill signs the user up for CloudFix and deploys CloudFix's onboarding stack into their AWS account with the AWS CLI credentials already in this shell. If the user chooses, it then connects this agent to CloudFix's findings over MCP with a read-only CloudFix credential. The user needs no CloudFix password, during the run or after it: they sign in to the web app with a link that CloudFix emails them. The blocks you run are POSIX shell, for macOS, Linux and WSL; *Commands you give the user* below covers the ones the user runs, on Windows too.

## If the user already has a CloudFix login

If `cloudfix-recommendations` is already connected and its tools answer (even with `no_accounts`), the user is signed in: don't add it again or sign up; read its summary, as *Later* says. A claude.ai connector for the same server counts too, whatever its name (`/mcp` lists it as `claude.ai` and a name). Two exceptions:

- A user who asks for CloudFix on claude.ai or in a Claude app: go to *Add CloudFix to the user's claude.ai account* below.
- When a step of this skill sends you here for a new sign-up, a connection made for an earlier sign-up does not count as connected, even if its tools answer. Don't present its findings as this sign-up's. Tell the user it reads the earlier sign-up's account, and follow the steps below: on their yes, signing in for this sign-up replaces it. A claude.ai connector is signed in again at https://claude.ai/customize/connectors instead; end that message as *When the user signs in outside this chat* says. There `Connected` does not show that the sign-in changed, since the earlier connection says it too: before you read its findings, ask which address the user signed in to CloudFix with, and go on only if it is this sign-up's.

A user who comes back to finish a sign-up that this skill made, to deploy its stack or to try again for the read access that step 7 could not get, starts at step 1 as usual: step 2 looks for the saved sign-up.

Any other user who already has a CloudFix login (they have signed in to CloudFix before, or their company uses CloudFix) does not sign up again: the address is registered, and a second sign-up answers 409. To connect this agent to CloudFix's findings, sign in through the MCP server:

Connect by signing in, with no token: CloudFix's MCP server, `https://mcp.app.cloudfix.com/mcp` (another address for another CloudFix site: see *Rules for the whole run*), asks for the user's CloudFix login (an emailed sign-in link, a password or SSO) in the browser and an approval, and works whether or not an AWS account is connected yet. Stop before any command below and ask the user, as for the stack: changing this agent's settings needs their explicit yes to that change, even when they asked you to connect. The question itself says what they get, in words like these: "Connect this agent to CloudFix? It can then read what CloudFix found in your AWS account, such as the savings, and answer your questions about it. It is read-only: it can't change anything in CloudFix or in AWS. I add CloudFix's address to this agent's settings, and you sign in to CloudFix in your browser." If a CloudFix entry is there already, add that this replaces it. Don't ask only whether to add an MCP server or to connect an identity: that does not tell the user what they get. Once they say yes:
  - Claude Code: `claude mcp remove cloudfix-recommendations` (only if it exists; it may hold an old token, and a Settings install adds it at local scope, which overrides user scope; if it answers that the server is in several scopes, rerun it with `--scope` for each scope it lists, project included), then `claude mcp add --transport http --scope user cloudfix-recommendations https://mcp.app.cloudfix.com/mcp`. Then the user runs `claude mcp login cloudfix-recommendations` in a terminal; the browser opens CloudFix's sign-in, then its approval page. End your message as *When the user signs in outside this chat* says.
  - Claude Code, as a claude.ai connector: the other choice for Claude Code, in *Add CloudFix to the user's claude.ai account* below.
  - Codex: sign out first. Codex stores a sign-in outside `~/.codex/config.toml`, so one that is still stored after its section is deleted passes for the new one. `codex mcp logout` finds it only through a `[mcp_servers.cloudfix-recommendations]` section with the same address: if that file has no such section, add one that holds only `url = "https://mcp.app.cloudfix.com/mcp"`, and if its `url` is another address, change it to this one. Then run `codex mcp logout cloudfix-recommendations`. It worked if it answers `Removed OAuth credentials` or `No OAuth credentials stored`. On any other answer, such as `failed to delete OAuth credentials` on a system without a keyring, go on, but an earlier sign-in may still be stored: the check in *When the user signs in outside this chat* then needs one more question. Next, delete the section from `~/.codex/config.toml`, then `codex mcp add cloudfix-recommendations --url https://mcp.app.cloudfix.com/mcp` and `codex mcp login cloudfix-recommendations`, which opens the same sign-in. If the user runs the sign-in, end your message as *When the user signs in outside this chat* says.
  - Another agent that can sign in to CloudFix (Cursor (now named Grok Build), Gemini CLI, Antigravity, or another one that step 8's list names): add the server's address with no `Authorization` header and sign in when it asks. End your message as *When the user signs in outside this chat* says.
  - Any other agent, such as VS Code, Windsurf or Zed, can't sign in to CloudFix yet and needs a token. The question above then says that the user adds a token themselves, instead of the browser sign-in. Only an admin of the CloudFix tenant can create one, in CloudFix under Settings → API Tokens, once CloudFix has confirmed the stack. The admin must choose the role "Agent (read-only findings)" there: the form starts on Reader, which can do more than read. A token with that role expires after 30 days. A deployed stack is not enough for it: CloudFix refuses the role until the stack has reported to CloudFix and CloudFix can confirm that it is still deployed, and the form shows the reason. If it says that the stack has not reported yet, they try again a few minutes after a new deployment; a stack from before CloudFix had agent tokens is updated or redeployed first. If it says that CloudFix could not confirm the stack, the admin checks in CloudFormation that the stack is still there. On a refusal, never suggest another role, such as Reader. The user who signed up for CloudFix is an admin; a user who can't create tokens asks a tenant admin for one. The user puts it in that agent's MCP settings themselves: the server's address, with the header `Authorization: Bearer <token>`. Tell them not to paste the token in this chat. There is no sign-in to confirm, so don't end your message with the signed-in choice.

`<CloudFix site>/mcp/` (Connect AI in the web app's header) shows these steps for every AI client, logged in.

After a new sign-up, the user signs in without a password, as *How the user signs in to CloudFix* below says. A sign-in ends 90 days after the user approves it, or after 30 days without use; then they sign in again. Only an agent that cannot sign in needs a token, which a CloudFix tenant admin, such as the user who signed up, creates in CloudFix under Settings → API Tokens, with the role "Agent (read-only findings)", once CloudFix has confirmed the stack.

Wherever a later part of this skill says that this agent connects, or connects again, by signing in (the plan and its choices in step 5b, step 7, step 8 and *Later*), an agent that can't sign in follows the "Any other agent" step above instead. Tell the user there that they connect it with a token that a CloudFix tenant admin, such as the user who signed up, creates once CloudFix has confirmed the stack, and leave out the sign-in and any words that no new token or credential is needed.

### Add CloudFix to the user's claude.ai account

As a claude.ai connector, CloudFix is available everywhere the user uses that account: Claude on the web, the desktop and mobile apps, and Claude Code. The Claude Code entry above works only on this computer. Offer the two as a choice of one (the connector covers Claude Code too), and say this difference and what the user gets, as in the question above, when `claude auth status` shows `"authMethod": "claude.ai"` and `claude mcp add --help` lists `--web`; if either check fails, don't offer the connector unasked, only the entry above. When the user asks for CloudFix on claude.ai or in a Claude app, the connector is the one they mean, whichever agent you are. If either check fails then, don't run the steps below: the user adds the connector by hand on claude.ai with CloudFix's MCP address, as `<CloudFix site>/mcp/` shows for Claude. Give them that address, and say that on a Team or Enterprise plan an Owner of the organization adds it first, under Organization settings → Connectors, and then each member connects it at https://claude.ai/customize/connectors. End that message as *When the user signs in outside this chat* says. If both checks pass, on their yes:

1. Run `claude mcp add --web cloudfix-recommendations https://mcp.app.cloudfix.com/mcp`. Leave any `cloudfix-recommendations` server in Claude Code's own settings where it is for now: if its tools answer, it is the user's working connection until step 3.
2. If the command says `already connected` or `needs no sign-in from you`, there is no link to finish: go to step 3. If it prints a link to add or connect the connector, nothing is connected yet, and this step applies on every plan, even when the command also says that it couldn't check the connector directory. Give the user the link and what it says to do there. On claude.ai, with the account and organization Claude Code is signed in to, they check that the address is CloudFix's, add the connector and click **Connect**; CloudFix's sign-in and approval page open. End your message as *When the user signs in outside this chat* says.
3. Once the user says it is connected, run step 1's command again to check (no need if it already gave one of step 2's two messages). Go on only if it now says `already connected` or `needs no sign-in from you`. On anything else, including that claude.ai hasn't marked it as connected, leave Claude Code's own settings as they are and give the user the message. Then look for the server in Claude Code's own settings with `claude mcp get cloudfix-recommendations`. An entry there with the same address hides the connector in Claude Code: on the user's yes, remove it as the Claude Code step above does. Then the user runs `/reload-plugins`, or starts a new session, and `/mcp` lists the connector.

If the command prints no such link and says that it didn't find or couldn't check the address, the user's claude.ai plan is Team or Enterprise, where a connector is added for the organization before its members connect it. Have the user look for CloudFix at https://claude.ai/customize/connectors first. If it is listed, they click **Connect** there and sign in with their own CloudFix login (end your message as *When the user signs in outside this chat* says), and you continue at step 3. If it is not, an Owner of the organization, or the user if they can add connectors, adds it: in claude.ai under Organization settings → Connectors, as a custom web connector with CloudFix's MCP address. Give the user that address, to use or to pass on; once it is added, they connect it in the same way. If the command refuses for another reason, give the user its message; they can add the connector by hand, as `<CloudFix site>/mcp/` shows for Claude (end your message as *When the user signs in outside this chat* says). In either case, leave an existing Claude Code entry whose tools answer; a user without one, or whose entry is refused, can have the Claude Code entry above, which replaces the old one and needs no Owner.

The connector is removed, or signed in again, at https://claude.ai/customize/connectors, not with `claude mcp remove`.

### How the user signs in to CloudFix

After a new sign-up the user has no password and needs none: CloudFix's sign-in page emails them a sign-in link, separately from the welcome email. The link works for 15 minutes, in the browser that asked for it; on another device, they take the code from that email and type it on the page where they asked.

- **To open the web app:** the user starts from the welcome email that CloudFix sent to their address (in the spam folder if not in the inbox). Its "Sign in to CloudFix" button opens the sign-in page's form for the link with their address filled in, and they press "Email me a sign-in link" there. A user who can't find that email opens `<CloudFix site>/login/`, which starts on the password form: they choose "Email me a sign-in link" first, which sends nothing yet, then enter their address on the form that opens and press the button of the same name there. The welcome email's button has no time limit, but CloudFix deletes a sign-up after 7 days if no stack was connected and the user has neither asked for a sign-in link nor set a password. After that, no sign-in link arrives, and they sign up again.
- **To connect an agent:** the agent's sign-in opens the sign-in page itself. There the user takes the same steps as at `<CloudFix site>/login/`, with the address they signed up with. They have 10 minutes from when that page opens to sign in and approve the connection, less than the link's own 15. If the page says that the connection request has expired, they start the agent's sign-in again.

A user who wants a password can set one at `<CloudFix site>/forgot-password/`, which also resets a forgotten one.

### When the user signs in outside this chat

Whenever the user has to sign in in the browser or run a login command, for CloudFix or for AWS, don't leave them wondering how to go on. End that message with one choice:

- **I've signed in**
- **It didn't work**

If you have a question tool (`AskUserQuestion` in Claude Code), ask with it, and put the command to run or the link to open in the question too, since the user may see only the question. Otherwise end with: "Reply `signed in` or `it didn't work`."

On either answer, check first, with the read-only check below; the answer alone proves nothing:

| Sign-in | Check | It worked when |
|---|---|---|
| CloudFix, in Claude Code's own settings | `claude mcp get cloudfix-recommendations` | its status is `Connected`, not `Needs authentication` |
| CloudFix, in Codex | `codex mcp list` | the server's `Auth` is `OAuth`, not `Not logged in`. If `codex mcp logout` did not work before this sign-in, an earlier sign-in shows `OAuth` too: ask which address the user signed in to CloudFix with, and go on only if it is this sign-up's, or, without a new sign-up, the one they mean to use |
| CloudFix, as a claude.ai connector | `claude mcp list`; if you can't run it, or it has no `claude.ai` line with CloudFix's MCP address, ask whether https://claude.ai/customize/connectors shows CloudFix as connected, and say that you could not check it yourself | a `claude.ai` line with CloudFix's MCP address says `Connected`, or the user says that page does; where you ran step 1 of *Add CloudFix to the user's claude.ai account*, go on with its step 3 |
| CloudFix, in another agent | its own list of MCP servers, or a call to the server's summary tool | the server is connected, or the tool answers. After a new sign-up, an earlier sign-in that the agent still holds passes this check too: ask which address the user signed in to CloudFix with, and go on only if it is this sign-up's |
| AWS | the first block of step 3b | it answers `Account` |

Then say plainly, first, whether the sign-in worked, and give one next step:

- **AWS, it worked:** go on with step 3b.
- **CloudFix, it worked, and this session uses the new sign-in:** it got the server's tools only after this sign-in, or the tools are a claude.ai connector's and they answer. Read its summary now, as *Later* says. After a new sign-up, a connector that was connected before needs the question about the address first, as *If the user already has a CloudFix login* says.
- **CloudFix, it worked, and this session does not use the new sign-in:** it does not have the tools, it had them before this sign-in from an entry in the agent's own settings, or a connector's tools still refuse. Tools from before still use the earlier connection: don't read through them, even if they answer, and if they refuse, don't have the user sign in again. Say that CloudFix is connected, that the new sign-in works only in a new session of this agent, and that the user starts one and types exactly this there: `What did CloudFix find in my AWS account?` For a claude.ai connector, when this agent is not Claude Code signed in to that claude.ai account, they ask it in a new chat on claude.ai or in a Claude app instead.
- **It did not work:** say what the check answered, ask what the user saw if that does not explain it, and give the one fix that fits. No browser opened: run the login command again with `--no-browser` at its end, which prints the address to open. For `claude` and `codex`, the user approves there and pastes the address the browser ends on back into the terminal, even if that page does not load. For `aws sso login`, `--no-browser` needs a browser on the same machine; with a browser on another one, they use `--use-device-code` instead. CloudFix refused the login: after a new sign-up the user has no password and signs in with an emailed link, and a forgotten password is reset, as *How the user signs in to CloudFix* above says. Then end with the same choice. `claude` is not found: there is nothing more to answer here, so leave the choice out and have the user start a new session, type `/mcp`, pick `cloudfix-recommendations`, choose Authenticate, and once signed in type exactly this there: `What did CloudFix find in my AWS account?` If a second try fails too, stop asking: for CloudFix, the entry stays and the user can sign in later the same way; for AWS, stop the run.

### Commands you give the user

The user runs a login command in the environment this agent runs in, because each keeps its own settings and sign-ins: when the agent runs in WSL, that is a WSL terminal, not PowerShell or cmd, and when it runs on a remote machine, a terminal there. Say so when it applies. Otherwise the user's terminal on Windows is PowerShell or cmd, where the blocks of this skill do not run. `claude mcp login cloudfix-recommendations`, `codex mcp login cloudfix-recommendations`, `aws configure` and `aws sso login --profile <profile>` work unchanged in PowerShell, cmd and every POSIX shell. Give any other command for the user in the same plain form: no quoted path, no `~` or `$HOME`, no `&&`, no line ending in a backslash. A line that starts with a quoted path is text to PowerShell, not a command, so when a program is not on the user's PATH, don't hand over its path: the user signs in with `/mcp` in a new session instead, as above. A command that cannot be plain needs its shell named beside it: the installs in step 1 have a form for each, and step 7c says where its block runs.

## Rules for the whole run

- Work through the steps in order. When a step says stop, tell the user why and what to do next, in plain words, and end the run.
- **Nothing changes in the user's AWS account without their explicit yes to that action:** deleting a failed stack, turning on StackSets trusted access, creating the stack. Ask a yes-or-no question that names the action (for creating the stack, the user's choice from the numbered list in step 5b is that yes); anything but a clear yes is a no. Read-only commands (the `aws` `describe-*`, `get-*`, `list-*`, `simulate-principal-policy` and `wait` commands, and `curl` without `-X POST`) need no question.
- Never delete or change the user's Cost and Usage Report definitions. Never delete a stack that is not in a failed state (step 3d).
- Never delete or change an IAM role, S3 bucket or other resource with a CloudFix name, and never suggest the user does: it may belong to a CloudFix stack or the organization's CloudFix StackSet that still uses it. A failed stack, deleted on the user's yes, is the only thing this skill deletes in AWS.
- Shell state does not carry from one command to the next, so each block below stands alone: fill in each `<PLACEHOLDER>`, keep the quotes around it, and run the block as one command.
- Every `curl` in this skill is `command curl -q`; keep it so. `-q`, as curl's first argument, stops curl reading the user's curl configuration file (`.curlrc`), whose settings could print the agent credential, write it to a trace file or send the sign-up's claim to another site. `command` skips a shell alias or function named `curl`, which could put its own options before `-q`. curl still reads its environment: a proxy or CA bundle that the network needs and that is set only in `.curlrc` goes in `HTTPS_PROXY` or `CURL_CA_BUNDLE`. Add its export, `export HTTPS_PROXY="<PROXY>"` or `export CURL_CA_BUNDLE="<CA_FILE>"`, at the start of every block or command that runs `curl`.
- Blocks that call CloudFix before step 7 start with `BASE="${CLOUDFIX_URL:-https://app.cloudfix.com}"`: CloudFix's site, unless the shell sets `CLOUDFIX_URL` to another CloudFix site. The blocks in step 7 take the site from the saved sign-up's `baseUrl` instead (7a and 7b as `BASE`, 7c only its host), so that its secrets go only to the site that issued them. Blocks that send or receive a secret stop unless the site is an `https://` address: tell the user which address it is, and stop.
- Blocks that call AWS start with `export AWS_PAGER=""`, so no pager holds the output. If the user works with a named AWS profile, add `export AWS_PROFILE="<PROFILE>"` after that line in every such block.
- *The CloudFix site* in the text below is the saved sign-up's `baseUrl` once there is one, and otherwise `CLOUDFIX_URL` or `https://app.cloudfix.com`, as above. CloudFix's MCP server is `https://mcp.` followed by that site's host and `/mcp`. `(B=$(sed -n 's/^{"baseUrl":"\([^"]*\)".*/\1/p' "$HOME/.config/cloudfix/agent-signup.json" 2>/dev/null); B="${B:-${CLOUDFIX_URL:-https://app.cloudfix.com}}"; echo "$B"; case "$B" in https://?*) ;; *) echo "The site is not an https:// address."; exit 1 ;; esac; B="${B#https://}"; echo "https://mcp.${B%%/*}/mcp")` prints the site and then its MCP server's address. If it says the site is not an `https://` address, tell the user which address it is, change no MCP server, and stop. Where this skill gives `https://mcp.app.cloudfix.com/mcp`, use the address this prints.
- On a CloudFix bug or feedback, offer to send CloudFix only text the user approves (https://raw.githubusercontent.com/trilogy-group/cloudfix-ai/main/FEEDBACK.md). Offer it at most once per run, and don't bring it up again if the user leaves it unanswered; offer it for something that looks like CloudFix's mistake or that the user wants to say, never for a stop this skill expects, such as a missing AWS permission. First tell the user where the run stands and give the next step this skill names; the offer comes after it. When that next step asks the user something, wait for the answer and make the offer in a later message that asks nothing else, so that a yes answers one question only. In step 8, make the offer just before the web app item, which stays last. Never put the claim, the agent credential or the tenant ID in the message.
- Keep what each step finds (the CloudFix site, the account, the mode, the region, the stack name, CloudFix's answer to the sign-up): later steps use it.
- The sign-up's `claim` and the agent credential CloudFix issues for it are secrets. The blocks below keep them in files under `~/.config/cloudfix/` that only the user can read: never print them, put them in a command, or show them to the user.

## Step 1: Check for a newer version of this skill

```sh
command curl -q -fsS https://cloudfix.com/agent/skills/cloudfix-signup/version.json
```

It answers `{"version":N}`. This copy's version is on the `Skill version` line at the top of this file. If N is different, tell the user a newer version of the CloudFix skill is published, and show them the command below that installs it for the agent you are running in, in the form for their terminal, and say which terminal it is for: the `sh` one for macOS, Linux, WSL and Git Bash, the PowerShell one for an agent that runs on Windows itself (from cmd, they type `powershell` first). Don't run it yourself; carry on with this copy unless the user wants to update first.

For Claude Code:

```sh
mkdir -p ~/.claude/skills/cloudfix-signup && command curl -q -fsSo ~/.claude/skills/cloudfix-signup/SKILL.md https://cloudfix.com/agent/skills/cloudfix-signup/SKILL.md
```

```powershell
mkdir -Force $HOME\.claude\skills\cloudfix-signup; irm https://cloudfix.com/agent/skills/cloudfix-signup/SKILL.md -OutFile $HOME\.claude\skills\cloudfix-signup\SKILL.md
```

For Codex:

```sh
mkdir -p ~/.agents/skills/cloudfix-signup && command curl -q -fsSo ~/.agents/skills/cloudfix-signup/SKILL.md https://cloudfix.com/agent/skills/cloudfix-signup/SKILL.md
```

```powershell
mkdir -Force $HOME\.agents\skills\cloudfix-signup; irm https://cloudfix.com/agent/skills/cloudfix-signup/SKILL.md -OutFile $HOME\.agents\skills\cloudfix-signup\SKILL.md
```

If the request fails and the network needs a proxy or CA bundle that is set only in `.curlrc`, export it from here on, as *Rules for the whole run* says, and run the check again. If it still fails, or needs neither, say the version check could not reach cloudfix.com and carry on: a later request to CloudFix stops the run if CloudFix stays out of reach.

## Step 2: Look for a saved sign-up

A sign-up made by this skill on this machine is saved in `~/.config/cloudfix/agent-signup.json`, readable only by the user.

```sh
f="$HOME/.config/cloudfix/agent-signup.json"
if [ -f "$f" ]; then sed 's/"claim":"[^"]*"/"claim":"(saved, not shown)"/' "$f"; else echo "No saved sign-up."; fi
```

The file holds `{"baseUrl":...,"request":{...},"response":{...}}`: the CloudFix site, what was sent (`request.email` is the address), and CloudFix's answer (`response.tenantId`, `response.templateReady`, `response.createStack`, and `response.claim`, the one-time secret step 7 redeems for this agent's read access; a sign-up saved by an earlier version of this skill has none).

**No file:** go on to step 3.

**A file:** show the user its address, its tenant ID and its CloudFix site, and ask whether to go on with that sign-up (deploy CloudFix's stack for it, or carry on after a deploy that is already done) rather than sign up again.

- On a yes, it is *the saved sign-up*: step 4's sign-up is skipped, and the stack name, region, template URL and parameters come from its `response.createStack`.
- On a no, set the file aside as below, tell the user where it went, and go on to step 3 as a new sign-up.

**A file that is not JSON of that shape:** tell the user, set it aside as below, and go on to step 3 as a new sign-up.

```sh
f="$HOME/.config/cloudfix/agent-signup.json"
mv "$f" "$f.$(date +%Y%m%d%H%M%S)" && ls -l "$HOME/.config/cloudfix/"
```

## Step 3: Find where the stack goes, and run the read-only checks

None of these checks changes anything. Explain each one that fails. Where this step offers a fix, run it only on the user's yes.

### 3a. Stack name and region

With the saved sign-up, take `stackName` and `region` from its `response.createStack`. Otherwise ask CloudFix:

```sh
BASE="${CLOUDFIX_URL:-https://app.cloudfix.com}"
echo "$BASE"
command curl -q -sS -w '\nHTTP %{http_code}\n' "$BASE/api/v3/auth/agent-register/stack-target"
```

The first line printed is *the CloudFix site*. HTTP 200 answers `{"stackName":"...","region":"...","signupOpen":true}`. `signupOpen` `false` means CloudFix is not taking agent sign-ups right now: tell the user to sign up later, or in the web app at `<CloudFix site>/register/`, and stop before asking for any detail. On `HTTP 000`, do what its row in *CloudFix's answers* (step 4) says and run the block again; if it still gets no answer, stop. On any other answer, explain it with that table and stop.

### 3b. AWS CLI and credentials

```sh
export AWS_PAGER=""
aws --version
aws sts get-caller-identity --region "<REGION>" --output json
```

- `aws: command not found`, or a version that does not start with `aws-cli/2.`: stop. The user installs AWS CLI version 2 (https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) and runs the skill again.
- `get-caller-identity` fails (no credentials, an expired session, an unknown profile): the user signs in to the AWS account CloudFix should connect to (for example `aws sso login --profile <profile>`, or `aws configure`). End your message as *When the user signs in outside this chat* says, and ask for the profile's name if you don't know it. Go on only once this block answers `Account`, with the profile set as *Rules for the whole run* says. The deploy needs an identity that can create IAM roles, such as an administrator.
- Otherwise keep `Account` and `Arn`, and tell the user which account and identity the run uses.

Then check, before anything is created, that this identity may create the stack and its IAM roles. The policy source is `Arn` itself for an IAM user (`arn:aws:iam::...:user/...`), and the role's own ARN, which `get-role` answers, for an assumed role (`arn:aws:sts::...:assumed-role/...`). The block reads the ARN itself: whoever created the user or role chose its path, which can hold shell syntax, so never paste an ARN into a command here. For the account's root user (`...:root`) skip this check.

```sh
export AWS_PAGER=""
(
  arn=$(aws sts get-caller-identity --region "<REGION>" --query Arn --output text) || exit 1
  case "$arn" in
    arn:aws:sts::*:assumed-role/*)
      role="${arn#*:assumed-role/}"
      arn=$(aws iam get-role --role-name "${role%%/*}" --query Role.Arn --output text) || exit 1 ;;
  esac
  aws iam simulate-principal-policy --policy-source-arn "$arn" \
    --action-names cloudformation:CreateStack iam:CreateRole iam:PutRolePolicy iam:AttachRolePolicy \
    --query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output text
)
```

- **Every action `allowed`:** go on.
- **Any `implicitDeny` or `explicitDeny`:** stop before signing up, so nothing is created that this identity cannot deploy. Name the denied actions, and tell the user the deploy needs an identity that can create IAM roles, such as one with AdministratorAccess; they run the skill again with it.
- **`AccessDenied` on `get-role` or on the simulation:** this proves nothing either way. Tell the user the permission could not be checked, and that a role whose name says ReadOnly, ViewOnly or PowerUser usually cannot create IAM roles. Ask whether this identity can create IAM roles; only a clear yes goes on, and anything else stops before signing up.

### 3c. Account and mode

```sh
export AWS_PAGER=""
aws organizations describe-organization --region "<REGION>" --query 'Organization.[FeatureSet,MasterAccountId]' --output text
```

CloudFix deploys in one of two modes. **Organization mode** connects an AWS Organization from its management account; after the deploy the user chooses, in the web app, the OUs whose accounts CloudFix covers. **Single-account mode** connects this account alone.

| Answer | Modes to offer |
|---|---|
| `ALL` and a management account ID equal to `Account` | Both: ask the user which. |
| `ALL` and another management account ID | Single-account. Organization mode needs the management account shown: the user can stop and run the skill again with its credentials. |
| `CONSOLIDATED_BILLING` | Single-account. Organization mode needs an organization with all features enabled. |
| `AWSOrganizationsNotInUseException` | Single-account: the account is not in an organization. |
| `AccessDeniedException` | Single-account. Organization mode needs credentials from the organization's management account that can read the organization. |

Keep the mode: the deploy takes the `organization` parameters in organization mode and the `singleAccount` parameters in single-account mode.

### 3d. An existing CloudFix stack or connection

First the stack:

```sh
export AWS_PAGER=""
aws cloudformation describe-stacks --stack-name "<STACK_NAME>" --region "<REGION>" --query 'Stacks[0].[StackStatus,Parameters[?ParameterKey==`"TenantId"`].ParameterValue|[0],Parameters[?ParameterKey==`"AgentReadAccess"`].ParameterValue|[0]]' --output text
```

It answers the stack's status, the CloudFix tenant ID the stack was deployed for, and its `AgentReadAccess` value (`None` when the stack has no such parameter).

- **`Stack with id <STACK_NAME> does not exist`:** there is no stack; go on to the roles below.
- **This sign-up's own stack:** with the saved sign-up, a stack whose tenant ID equals its `response.tenantId`, in `CREATE_IN_PROGRESS`, `CREATE_COMPLETE`, `UPDATE_IN_PROGRESS`, `UPDATE_COMPLETE_CLEANUP_IN_PROGRESS` or `UPDATE_COMPLETE`. Don't deploy again, and skip the roles below: they are this stack's own. In `CREATE_IN_PROGRESS`, wait for it as step 5d does and carry on from there. Otherwise go to step 7 when its `AgentReadAccess` is `true`, and to step 8 when it is anything else: the stack was deployed without read access for this agent, and the user can connect it later, as *If the user already has a CloudFix login* near the top of this skill says.
- **A failed stack:** `CREATE_FAILED`, `ROLLBACK_COMPLETE`, `ROLLBACK_FAILED` or `DELETE_FAILED`, whichever tenant it names. It has to go before CloudFix can deploy. Show why it failed (step 6's events command) in plain words and ask whether to delete it. On a yes, delete it as step 6 does; then stop if it failed on a conflict (step 6), and otherwise go on to the roles below. On a no, stop.
- **`ROLLBACK_IN_PROGRESS` or `DELETE_IN_PROGRESS`:** the stack is on its way to a failed or deleted state. Run this check again in a minute.
- **Any other state**, such as `CREATE_COMPLETE` for another tenant: this account is already connected to CloudFix, through the tenant the stack names. Stop before signing up. The user logs in to CloudFix with that tenant's address (a forgotten password is reset at `<CloudFix site>/forgot-password/`), or asks whoever connected the account.
- **Another error**, such as `AccessDenied`: stop. The identity cannot read CloudFormation; the user runs the skill again with an administrator's credentials.

Then CloudFix's roles. An account already connected to CloudFix holds IAM roles whose names start with `cloudfix-finder-role`, whether a CloudFix stack under another name created them or the CloudFix StackSet that an organization's management account deploys to its member accounts. The stack creates roles with the same fixed names.

```sh
export AWS_PAGER=""
aws iam list-roles --region "<REGION>" --query 'Roles[?starts_with(RoleName, `"cloudfix-finder-role"`)].RoleName' --output json
```

- **`[]`:** no CloudFix roles; go on.
- **One or more names:** this account is already connected to CloudFix, by another CloudFix stack or by the organization's CloudFix StackSet, and that connection uses these roles. Show the names, explain this, and stop without signing up. Never offer to delete or change the roles, and don't suggest the user does. The name says which CloudFix site the connection belongs to, which can differ from the site this shell uses:
  - `cloudfix-finder-role`, with nothing after it, belongs to https://app.cloudfix.com. The user asks whoever manages CloudFix in their company, or logs in at https://app.cloudfix.com/login/ with the address their company's CloudFix uses (a forgotten password is reset at https://app.cloudfix.com/forgot-password/).
  - A name with an ending, such as `cloudfix-finder-role-<ending>`, belongs to a CloudFix test site. Say so, give no login address for it, and tell the user to ask whoever set it up.
- **An error**, such as `AccessDenied`: stop. The identity cannot read IAM roles, and the stack creates some; the user runs the skill again with an administrator's credentials.

### 3e. Cost and Usage Reports

```sh
export AWS_PAGER=""
aws cur describe-report-definitions --region us-east-1 --query 'length(ReportDefinitions || `[]`)' --output json
```

The stack creates a Cost and Usage Report, and an account can hold up to 5 report definitions.

- **Fewer than 5:** go on.
- **5 or more:** explain that the stack would fail on this limit. This skill never deletes report definitions: the user can delete one they no longer need in the Billing console (https://us-east-1.console.aws.amazon.com/billing/home?region=us-east-1#/reports). When they say they have, run this check again; otherwise stop.
- **An error**, such as `AccessDeniedException`: stop. The identity cannot read billing reports, and the stack creates one; the user runs the skill again with an administrator's credentials.

### 3f. StackSets trusted access (organization mode only)

```sh
export AWS_PAGER=""
aws cloudformation describe-organizations-access --region "<REGION>" --query Status --output text
```

In organization mode the stack creates a service-managed StackSet, which needs CloudFormation StackSets' trusted access to AWS Organizations.

- **`ENABLED`:** go on.
- **`DISABLED`:** explain this, and offer to turn trusted access on for the organization. On a yes, run the command below, then this check again. On a no, offer single-account mode instead, or stop.
- **`DISABLED_PERMANENTLY`:** trusted access is marked as turned off for good in this organization. Whether it comes back is for the organization's administrators to decide, so never offer or run the command below for it. Explain this, and offer single-account mode instead, or stop.
- **An error:** explain it, and offer single-account mode instead, or stop.

```sh
export AWS_PAGER=""
aws cloudformation activate-organizations-access --region "<REGION>"
```

## Step 4: Sign up

Skip this step with the saved sign-up.

First tell the user which CloudFix site this signs them up on: the address step 3a printed. `https://app.cloudfix.com` is CloudFix's live site; any other address comes from `CLOUDFIX_URL` in this shell, so say that too.

In the same plain-text message, not a question form, ask the user for their work email address, first name, last name and company name: an option such as "I'll type it" records no details. CloudFix accepts first and last names made only of the letters A to Z and spaces (no accents, hyphens or apostrophes), up to 32 characters each, an address of up to 128 characters, and company names made only of the letters A to Z, digits, spaces and `_ + = , . @ -`, up to 89 characters (write `AT&T` as `AT and T`), and refuses addresses at free email providers.

Before signing up:

1. Read the address back exactly, with the CloudFix site it will be signed up on, and ask the user to confirm both: the address becomes their CloudFix login, and CloudFix's emails go there. Whenever the user says the site is wrong, don't sign up on it. Ask which site is right, and from then on start every block and command here that reads `CLOUDFIX_URL` with the line `CLOUDFIX_URL="<SITE>"`, where `<SITE>` is the right site: a value set or unset in an earlier command is lost. Then go back to step 3a, because its stack name, region and `signupOpen` came from the wrong site; if the stack name or region changes, run the checks after it again too.
2. Show CloudFix's terms of service, https://cloudfix.com/terms-of-service/, and privacy policy, https://cloudfix.com/privacy/, and ask whether the user agrees to them. Without a clear yes, stop: CloudFix signs no one up without it.

Then sign up, once. `<CLIENT>` is `claude-code` in Claude Code, `codex` in Codex and `other` in any other agent. The details go into a quoted heredoc, which the shell leaves as written: write each one as a JSON string, escaping `"` and `\`.

```sh
BASE="${CLOUDFIX_URL:-https://app.cloudfix.com}"
D="$HOME/.config/cloudfix"
(
  case "$BASE" in https://?*) ;; *) echo "CLOUDFIX_URL is not an https:// address."; exit 1 ;; esac
  umask 077
  mkdir -p "$D" || exit 1
  cat >"$D/request.json" <<'JSON'
{"email":"<EMAIL>","firstName":"<FIRST_NAME>","lastName":"<LAST_NAME>","company":"<COMPANY>","client":"<CLIENT>","acceptedTerms":true}
JSON
  http_status=$(command curl -q -sS -o "$D/response.json" -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
    --data-binary @"$D/request.json" "$BASE/api/v3/auth/agent-register")
  echo "HTTP $http_status"
  sed 's/"claim":"[^"]*"/"claim":"(saved, not shown)"/' "$D/response.json" 2>/dev/null
  echo
  if [ "$http_status" = 200 ]; then
    { printf '{"baseUrl":"%s","request":' "$BASE"; cat "$D/request.json"; printf ',"response":'; cat "$D/response.json"; printf '}\n'; } >"$D/agent-signup.json"
    chmod 600 "$D/agent-signup.json"
  fi
  rm -f "$D/request.json" "$D/response.json"
)
```

On HTTP 200, CloudFix has created the user's tenant and the answer is saved as the saved sign-up. CloudFix sends the user a welcome email with a "Sign in to CloudFix" button at the same time. Say nothing about that email now: step 8 tells the user when they need it. Any other answer saves nothing: explain it with the table below.

### CloudFix's answers

| HTTP | What it means | What to do |
|---|---|---|
| 200 | Done. | Go on. |
| 400 | CloudFix refused a detail, and the text says which. `Email ... is not valid`: CloudFix does not accept the address. It may be misspelled or malformed, or at a free email provider; an address whose top-level domain is longer than 7 letters, such as `.consulting`, is refused however it is spelled. `... should contain only alphabetic characters`: a first or last name holds something other than the letters A to Z and spaces, such as an accent, a hyphen or an apostrophe. `Company name may contain only ...`: the company name holds another character, such as `&`, an apostrophe or an accent, or is longer than 89 characters. `... must be at most ... characters`: the address or a name is too long. `... must be provided`: a detail is missing. `client must be ...` or `acceptedTerms must be true`: the request was built wrongly. `The email domain ... has no mail server ...`: the address's domain cannot receive email, so CloudFix's sign-in link could never arrive; it may be misspelled. | Explain it, ask for the corrected detail (for a refused address, ask the user to check its spelling as well as that it is their work address), or fix the request. Read the address back again if it changed, and sign up again. |
| 409 | The address is already registered with CloudFix. | Tell the user plainly that this address already has a CloudFix login, so there is nothing to sign up. Don't sign up again with it, and don't deploy the stack: this run has no sign-up to deploy with. If this agent can sign in to CloudFix, don't describe making or storing a token either. Give them, in this order: (1) log in at `<CloudFix site>/login/` (without a password, or with a forgotten one, as *How the user signs in to CloudFix* near the top of this skill says) and connect this AWS account in the web app, which deploys the stack; (2) if this agent can sign in to CloudFix, offer to connect it now through CloudFix's sign-in, which needs no new credential and no Settings page, with the steps in *If the user already has a CloudFix login* near the top of this skill. Run them only on the user's yes; CloudFix answers `no_accounts` until an account is connected. If this agent can't sign in, don't offer to connect it now: say that once (1) has deployed the stack, the user can connect it with a token from a CloudFix tenant admin, as the "Any other agent" step there says. Or they sign up with another work address, if that is what they want. If an earlier sign-up in this run got no answer, a 503 whose text is not one of CloudFix's own (see the 503 row) or another 5xx, it went through: CloudFix's welcome email is on its way. |
| 503 | Nothing was created when the text is one of CloudFix's own: `Agent sign-up is closed right now...`: CloudFix is not taking agent sign-ups at the moment. `Signup is temporarily unavailable...`, `Agent sign-up is unavailable right now...` or `The email domain could not be checked right now...`: CloudFix cannot check the sign-up right now. With any other text, the gateway answered instead of CloudFix, for example because the request ran past CloudFix's 30-second limit, and the sign-up may have gone through. | For a closed sign-up, don't try again in this run: the user signs up later, or in the web app at `<CloudFix site>/register/`; stop. For CloudFix's other texts, wait a few minutes and sign up again. For any other text, before signing up again, ask the user whether a CloudFix email has reached their address (the spam folder too). If one has, the sign-up went through, but this run has no answer to deploy with: the user signs in from that email within 7 days, as *How the user signs in to CloudFix* near the top of this skill says, and finishes onboarding in the web app; stop. If none has, wait a few minutes and sign up again. |
| 429 | With the text `Sign-up refused: ... is reached...`: a CloudFix sign-up cap is reached, either for this address in the last hour or for all agent sign-ups in the last 24 hours. The text names the cap and, when it can, the time it frees a slot. Nothing was created. With the JSON message `Too many agent sign-up requests from this address...`: CloudFix is limiting sign-up requests from this network. | For a cap, tell the user which one and when it frees, and try again after that time, or sign up in the web app at `<CloudFix site>/register/`. For the network limit, wait 10 minutes and try again. |
| 403 | CloudFix refused the request before looking at it: it did not come through CloudFix's site, for example because `CLOUDFIX_URL` names the API's own domain, or CloudFix is being updated, or the site does not take agent sign-ups from an IPv6 address. Nothing was created. | If the shell sets `CLOUDFIX_URL`, check that it is the CloudFix site's address. If this machine reaches the site over IPv6, try from a network that uses IPv4. Otherwise wait a few minutes and try again; if it keeps failing, sign up in the web app at `<CloudFix site>/register/`. |
| 000 | No answer: the network, DNS or a proxy stopped the request, or `CLOUDFIX_URL` is wrong. | Check the connection and try again. If the network needs a proxy or CA bundle that is set only in `.curlrc`, put it in `HTTPS_PROXY` or `CURL_CA_BUNDLE` first. |
| Other 5xx | CloudFix failed, or the request ran past CloudFix's 30-second limit, and the sign-up may have gone through. | Before signing up again, ask about the email as for a 503 with other text, and stop the same way if it came. Otherwise try again in a few minutes. If it keeps failing, sign up in the web app at `<CloudFix site>/register/`, and after that next step offer to send CloudFix a bug report, as *Rules for the whole run* says. |
| Any other | An answer this skill does not expect, such as 401 or 404 from a CloudFix site without this sign-up or a wrong `CLOUDFIX_URL`. | Show the status and the text, and stop. If the shell sets `CLOUDFIX_URL`, check it. The user can sign up in the web app at `<CloudFix site>/register/`. |

## Step 5: Deploy

### 5a. The template

If `templateReady` in CloudFix's answer to the sign-up is `false`, CloudFix could not prepare the onboarding template, so don't deploy. Tell the user to sign in from CloudFix's welcome email within 7 days of the sign-up, as *How the user signs in to CloudFix* near the top of this skill says, and finish onboarding in the web app, which prepares the template. Stop.

Otherwise check that the template is published, and read which IAM roles this tenant's stack creates:

```sh
T="<TEMPLATE_URL>"
http_status=$(command curl -q -sSI -o /dev/null -w '%{http_code}' "$T")
case "$http_status" in
  200) echo "Template found." ;;
  403|404) echo "Template missing." ;;
  *) echo "Template not checked: HTTP $http_status." ;;
esac
echo "IAM roles in the roles template:"
command curl -q -fsS "${T%/*}/cloudfix-resource-account-roles.yaml" | grep -A3 'RoleName:' | grep -o 'cloudfix-[a-z-]*[a-z]' | sort -u
```

If it is missing, don't deploy. CloudFix deletes the template with the sign-up, so a sign-up from an earlier run whose template is missing is gone: tell the user so, set its file aside as step 2 says, and go back to step 3 as a new sign-up. For a sign-up made in this run, give the same next step as for `templateReady` `false`. If it was not checked, the template may well be there: check the connection, and the proxy or CA bundle as for HTTP 000 in *CloudFix's answers*, and run the block again. If it still cannot be checked, show the user the status and curl's error, and stop without deploying; they can run this skill again later, which reuses the saved sign-up. Keep the role names for the plan. The roles template, at the address the last line reads, lists every action of every role it printed: read it when the user asks what those roles can do, and answer from it. It does not hold `cloudfix-athena-query-execution-role`, which the stack creates separately, so for that role say only what the plan in step 5b says of it.

### 5b. The plan

Give the user the plan and the choices below as your message, and end your turn there: the user's reply is the choice. Don't use a question form for this step. A form holds only a short question, so the plan would not be in front of the user when they choose, and a plan that you only thought through was never shown. Ask the user to reply with the number of their choice. A number means the choice that carries it in the list you showed last. Only a clear choice of a deploy in that list goes on. **Stop**, or a plain refusal such as "no", "stop" or "cancel", stops as **Stop** says. If the reply does neither, such as a bare "yes" or "go ahead", "deploy" alone when that list has two deploys, or a number that is not in that list, deploy nothing and ask again which number they choose.

- **AWS account:** `Account`, as `Arn`
- **Mode:** organization or single-account
- **Region:** the region
- **Stack name:** the stack name
- **CloudFix tenant:** the tenant ID, for the user's address
- **What the stack creates:**
  - the IAM roles that step 5a printed, with fixed names (so it needs `CAPABILITY_NAMED_IAM`), guarded by the tenant's external ID. Name only the roles step 5a printed, with what each is for: `cloudfix-finder-role`, which CloudFix's AWS account assumes to find savings and to query cost data; and `cloudfix-ssm-update-role`, `cloudfix-ssm-assumed-role` and `cloudfix-backup-job-role`, which run the fixes the user approves in CloudFix;
  - a Cost and Usage Report delivered to a new encrypted S3 bucket, with a Glue database, crawler and table, an Athena workgroup, and small Lambda functions that keep them current;
  - a notice to CloudFix once the stack is created, which connects the account to the tenant;
  - an AWS Support case (high severity), which the stack tries to open when it is created (an account whose AWS Support plan does not include the AWS Support API gets none), asking AWS to backfill three months of cost data into the new report; the user can close it in the AWS Support Center if they don't want it;
  - in organization mode, a service-managed StackSet that deploys CloudFix's roles to the accounts in the OUs the user chooses later in the web app. It targets no account yet.
- **What CloudFix can change with this stack:** whatever step 5a printed, say in plain words that every such stack also creates `cloudfix-athena-query-execution-role`, with which CloudFix runs Athena queries on the cost data, can change or delete the Cost and Usage Report bucket and its contents and the Glue cost database and its tables, can change the account's Glue Data Catalog settings in that region, its resource policy and encryption settings among them, changes which tags the account activates for cost allocation in billing and, in organization mode, deploys its roles to member accounts through the StackSet and removes them. When step 5a printed any role, add that CloudFix can tag resources and, depending on the savings its plan looks for, use the other write actions the finder role holds, which can include running the AWS-owned CloudWatch agent command document on any EC2 instance through SSM, invoking Lambda functions and writing objects to S3 buckets (the roles template from step 5a lists every one). When it printed only the finder role, add that no role in this stack can run a fix, and that the roles that run fixes come only with a later update of the stack. When it printed the three other roles, add that CloudFix can also run the fixes the user approves in CloudFix. When it printed no name, add that the stack creates CloudFix's IAM roles but you could not list them, and so cannot say what else it allows CloudFix to change.
- **Read access for this agent (only in list A, for the choice that includes it):** once the stack is created, CloudFix gives this agent a read-only CloudFix credential, valid for 30 days, and this agent adds CloudFix's MCP server `cloudfix-recommendations` to its own settings (for Claude Code with `claude mcp add-json --scope user`, for Codex in `~/.codex/config.toml`), so that it reads CloudFix's findings and savings for the accounts CloudFix covers. It cannot change anything in CloudFix or in AWS. The user can revoke it in CloudFix under Settings → API Tokens. After the 30 days they connect this agent again by signing in with their CloudFix login, with no new credential. This agent also saves this skill in its own skills folder, so that a later session knows what to tell the user if CloudFix stops accepting the credential.
- **Files this agent keeps on this computer:** they are in `~/.config/cloudfix/` in the user's home folder, where only the user can read them, and they stay there after the run. `agent-signup.json` is there already, from the sign-up: what was sent, and CloudFix's answer, which can hold a one-time secret; a later run of this skill continues from it. Only with read access for this agent, `agent-access.json` holds the read-only credential and, for Claude Code, `mcp-headers.sh` is a small script that passes it to CloudFix's MCP server. For Codex, the credential is also in Codex's own settings file, `~/.codex/config.toml`, which only the user can read, so deleting `~/.config/cloudfix/` does not remove that copy. These files are not in a project folder because they hold secrets, which could be committed or shared from there.

The choices are one of these two lists. Show it with its numbers and names as they are here, and don't show its letter, the other list or a choice that is not offered.

**List A, when the mode's parameter list carries `AgentReadAccess` and CloudFix's answer to the sign-up holds a `claim`:**

1. **Deploy, with read access for this agent:** once the stack is up, this agent can read what CloudFix finds in the account, read-only. Step 7 adds CloudFix's MCP server to this agent's settings, with the read-only credential, and saves this skill.
2. **Deploy only:** this agent gets no CloudFix credential. The user can still connect it later by signing in with their CloudFix login.
3. **Stop:** nothing is deployed, and the run ends.

**List B, in every other case:**

1. **Deploy only:** this agent gets no CloudFix credential. The user can connect it later by signing in with their CloudFix login.
2. **Stop:** nothing is deployed, and the run ends.

With list B, tell the user this agent can be connected later, as *If the user already has a CloudFix login* near the top of this skill says.

In the plan, the words of **Deploy, with read access for this agent** name what it sets up: the read-only credential, adding CloudFix's MCP server to this agent's settings, and saving this skill. Choosing it is the user's yes to all three.

On **Stop**, tell the user they are signed up and nothing was deployed, and the two ways to finish later: run this skill again, which reuses the saved sign-up, or sign in from CloudFix's welcome email, as *How the user signs in to CloudFix* near the top of this skill says, and finish onboarding in the web app.

### 5c. Create the stack

`<PARAMETERS_JSON>` is the mode's list from `createStack.parameters` (`organization` or `singleAccount`), as one line of JSON: every `ParameterKey` and `ParameterValue` exactly as CloudFix answered, none added or dropped, and none changed except `AgentReadAccess`, whose `ParameterValue`, when the list has it, is `"true"` for **Deploy, with read access for this agent** and `"false"` for **Deploy only**. Go by the name of the choice in the list you showed, not by its number.

```sh
export AWS_PAGER=""
aws cloudformation create-stack --stack-name "<STACK_NAME>" --region "<REGION>" \
  --template-url "<TEMPLATE_URL>" --capabilities CAPABILITY_NAMED_IAM \
  --parameters '<PARAMETERS_JSON>' --output json
```

It answers the new stack's `StackId`. If it fails instead, explain the error and stop; `AlreadyExistsException` means a stack appeared since step 3d, so run that check again.

### 5d. Wait for the stack

```sh
export AWS_PAGER=""
aws cloudformation wait stack-create-complete --stack-name "<STACK_NAME>" --region "<REGION>"
```

Creating the stack takes several minutes: tell the user so, and ask nothing of them while it runs. Run the wait with the longest timeout your command tool allows; if the tool stops it first, run it again, since it only polls. It exits 0 once the stack is `CREATE_COMPLETE`: go to step 7. It exits 255 when the stack fails (go to step 6) or after an hour (check the status with step 3d's command).

## Step 6: If the deploy fails

Find out why:

```sh
export AWS_PAGER=""
aws cloudformation describe-stack-events --stack-name "<STACK_NAME>" --region "<REGION>" --query 'StackEvents[?contains(ResourceStatus,`"FAILED"`)].[Timestamp,LogicalResourceId,ResourceStatus,ResourceStatusReason]' --output table
```

Events come newest first: the oldest failure is the cause, and the rest follow from it. A reason that names an embedded stack (`Embedded stack arn:aws:cloudformation:... was not successfully created`) points into a nested stack: run the same command with that ARN as `--stack-name` for its own reasons.

Explain the cause in plain words, with its fix: for example the report-definition limit (step 3e), StackSets trusted access (step 3f), or an identity that may not create IAM roles (an administrator's credentials). Quote the failed action and resource from the event, so the user can pass them on.

A reason that says a role, bucket, report or other resource with a CloudFix name already exists is a conflict, not something to fix. That resource may belong to another CloudFix stack or to the organization's CloudFix StackSet, which may still use it, so this account may already be connected to CloudFix. Explain this, and never suggest deleting or changing the resource. Don't deploy again, and don't offer to, even when the resource looks new or is gone after the failed stack is deleted: once the failed stack is dealt with below, stop. The user asks whoever manages CloudFix in their company, or logs in to CloudFix at `<CloudFix site>/login/` with the address their company's CloudFix uses.

Then check the stack's status with step 3d's command. A stack in a failed state (`CREATE_FAILED`, `ROLLBACK_COMPLETE`, `ROLLBACK_FAILED` or `DELETE_FAILED`) has to be deleted before CloudFix can deploy again. Deleting it removes only what the stack itself created, never the resource it conflicted with. Ask the user whether to delete it, and only on a yes:

```sh
export AWS_PAGER=""
aws cloudformation delete-stack --stack-name "<STACK_NAME>" --region "<REGION>" &&
  aws cloudformation wait stack-delete-complete --stack-name "<STACK_NAME>" --region "<REGION>"
```

Once the stack is gone and the cause is fixed, offer to deploy again from step 5b; the sign-up is saved, so it is not repeated. After a conflict, stop instead, as above. If the deletion fails, the events command above gives its reasons; explain them and stop. On a no, stop: the stack stays, and the user can run this skill again later. Never delete a stack in any other state.

## Step 7: Connect this agent to CloudFix's findings

Do this step when the user chose read access in 5b, which is their yes to it, or on a later run that found this sign-up's own stack in step 3d with `AgentReadAccess` `true`. Otherwise, or when CloudFix's answer to the sign-up holds no `claim`, go to step 8.

First check whether this agent already holds this sign-up's credential. One saved before the sign-up was made belongs to an earlier sign-up.

```sh
D="$HOME/.config/cloudfix"
if [ ! -f "$D/agent-access.json" ]; then
  echo "No agent credential is saved."
elif [ -n "$(find "$D/agent-access.json" -newer "$D/agent-signup.json")" ]; then
  echo "This sign-up's credential is saved."
else
  echo "The saved credential is from an earlier sign-up."
fi
```

- **This sign-up's credential is saved:** go to 7b.
- **No credential:** go to 7a.
- **One from an earlier sign-up:** a Claude Code connection on this machine may still read it, and 7a replaces it once CloudFix issues the new one. Before 7a, tell the user that such a connection then switches to this sign-up's account and no longer reads the earlier one's, and ask whether to go on; their choice in 5b does not cover this. On a yes, go to 7a; if it gets no new credential, the earlier one stays where it is, and you don't use it in 7b or 7c. On a no, leave the file as it is, skip 7a to 7c, tell the user this agent is not connected to this sign-up's account, and go to step 8.

### 7a. Get the agent credential

The stack tells CloudFix about itself shortly after it is created, and CloudFix then checks the stack in the user's account before it issues the credential, so the first attempts may be answered 409. Before the first attempt, tell the user CloudFix may need a minute or two to confirm the stack. Make up to five attempts, each as its own command rather than one loop. After a 409, wait the answer's `retryAfterSeconds` (60 when it has none) with `sleep`, and first tell the user in one line that you are waiting for CloudFix to confirm the stack, with the attempt number out of five. `<ACCOUNT_ID>` is `Account` from step 3b: the account the stack is in.

```sh
D="$HOME/.config/cloudfix"
(
  umask 077
  f="$D/agent-signup.json"
  BASE=$(sed -n 's/^{"baseUrl":"\([^"]*\)".*/\1/p' "$f")
  claim=$(sed -n 's/.*"claim":"\(cfc_[A-Za-z0-9_-]*\)".*/\1/p' "$f")
  if [ -z "$claim" ]; then
    echo "The saved sign-up holds no claim."
    exit 1
  fi
  case "$BASE" in https://?*) ;; *) echo "The saved sign-up names no https:// CloudFix site."; exit 1 ;; esac
  printf '{"claim":"%s","accountId":"%s"}' "$claim" "<ACCOUNT_ID>" >"$D/access-request.json"
  http_status=$(command curl -q -sS -o "$D/access-response.json" -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
    --data-binary @"$D/access-request.json" "$BASE/api/v3/auth/agent-register/access")
  echo "HTTP $http_status"
  if [ "$http_status" = 200 ]; then
    mv "$D/access-response.json" "$D/agent-access.json"
    sed -n 's/.*"expiresAt":"\([^"]*\)".*/Agent credential saved; it expires at \1./p' "$D/agent-access.json"
  else
    cat "$D/access-response.json" 2>/dev/null
    echo
    rm -f "$D/access-response.json"
  fi
  rm -f "$D/access-request.json"
)
```

| HTTP | What it means | What to do |
|---|---|---|
| 200 | CloudFix issued this agent's read-only credential, saved in `~/.config/cloudfix/agent-access.json`. | Go to 7b. |
| 409 | CloudFix cannot confirm the stack yet; `reason` says why. `management_account_missing`: the stack has not reported to CloudFix yet. `account_mismatch`: CloudFix recorded another account for this sign-up; check that `<ACCOUNT_ID>` is `Account`. `access_denied`, `stack_not_found`, `tenant_mismatch` or `installation_mismatch`: CloudFix could not yet read this sign-up's stack in the account. | Count the attempt, wait `retryAfterSeconds` and try again. |
| 500 or 503 | CloudFix failed, or the check ran past CloudFix's 30-second limit. Nothing was issued. | Count the attempt, wait a minute and try again. |
| 000 | No answer: the network, DNS or a proxy stopped the request. | Count the attempt, check the connection, and try again in a minute. If the network needs a proxy or CA bundle that is set only in `.curlrc`, put it in `HTTPS_PROXY` or `CURL_CA_BUNDLE` first. |
| 403, or 429 without `code` `TOO_MANY_ATTEMPTS` | CloudFix is limiting sign-up requests from this network; the claim is still usable. | Count the attempt, wait ten minutes and try again. |
| 401, 410, or 429 with `code` `TOO_MANY_ATTEMPTS` | This sign-up's claim cannot be used: it is unknown (401), already used, revoked or expired (410), or out of attempts (429). A 410 with `reason` `opted_out` means the stack was deployed without read access. | Stop trying. Tell the user they can connect this agent by signing in, as *If the user already has a CloudFix login* near the top of this skill says, and go to step 8. |
| 400 | This skill built the request wrongly. | Tell the user, and go to step 8 without trying again. |
| Any other | An answer this skill does not expect. | Show the status and the text, tell the user they can connect this agent by signing in, as *If the user already has a CloudFix login* near the top of this skill says, and go to step 8. |

After the fifth attempt without a 200, tell the user what is still pending, from the last 409's `reason` when there was one, and that running this skill again later picks up the saved sign-up and tries again; or they connect this agent by signing in, as *If the user already has a CloudFix login* near the top of this skill says. Go to step 8.

### 7b. Read CloudFix's findings now

Read what CloudFix has for this account in this session, so the user hears it now rather than after a restart. The credential stays inside the block: it goes to `curl` on its standard input (`-H @-`), never into a command, an argument or the output.

```sh
(
  D="$HOME/.config/cloudfix"
  BASE=$(sed -n 's/^{"baseUrl":"\([^"]*\)".*/\1/p' "$D/agent-signup.json")
  t=$(sed -n 's/.*"token":"\(cft_[A-Za-z0-9_-]*\)".*/\1/p' "$D/agent-access.json" 2>/dev/null)
  if [ -z "$t" ]; then
    echo "No agent credential is saved."
    exit 1
  fi
  case "$BASE" in https://?*) ;; *) echo "The saved sign-up names no https:// CloudFix site."; exit 1 ;; esac
  echo "The agent credential expires at $(sed -n 's/.*"expiresAt":"\([^"]*\)".*/\1/p' "$D/agent-access.json")."
  for route in agent-access/status recommendations/summary; do
    echo "== $route"
    printf 'Authorization: Bearer %s\n' "$t" | command curl -q -sS -w '\nHTTP %{http_code}\n' -H @- "$BASE/api/v3/$route"
  done
)
```

If it prints HTTP 401, or HTTP 403 with text that says the token is refused (such as "Invalid or missing API token"), CloudFix refuses the credential, and 7a cannot issue another, because this sign-up's claim is already used: do what *Later* says for a refused credential, skip 7c, and go to step 8.

Any other HTTP 403 says nothing about the credential: CloudFix may be being updated, or may be limiting requests from this network. Tell the user CloudFix's findings could not be read just then, and go to 7c.

Otherwise tell the user, in plain words, what the status says: `no_accounts` means CloudFix covers no account yet (give them `chooseAccountsUrl`); `no_findings_yet` means CloudFix has not reported findings for the account yet, which is expected for a stack created minutes ago, so they can ask again later; `savings_found` means the summary lists the savings found: give their amounts as annual savings estimates. When the status answer has a `firstScan`, also tell the user where CloudFix's first scan is, from its `stage`: `preliminaryScan` means the initial scan, from AWS Cost Explorer data, is running, and its first findings usually appear within a few hours; `awaitingCur` means the initial scan is done and the full scan waits for AWS's first Cost and Usage Report for the account, which usually comes within 24 hours; `fullScan` means the full scan is running; `complete` means the first full scan is done. Findings from the initial scan are preliminary: the full scan checks each one again. Then go to 7c.

### 7c. Connect over MCP

Add CloudFix's MCP server with the saved credential, for the agent you are running in. The blocks work its address out from the saved sign-up's `baseUrl`, as *Rules for the whole run* says.

For Claude Code:

```sh
(
  D="$HOME/.config/cloudfix"
  if ! grep -q '"token":"cft_' "$D/agent-access.json" 2>/dev/null; then
    echo "No agent credential is saved."
    exit 1
  fi
  host=$(sed -n 's|^{"baseUrl":"https://\([^"/]*\).*|\1|p' "$D/agent-signup.json")
  [ -n "$host" ] || { echo "The saved sign-up names no https:// CloudFix site."; exit 1; }
  M="https://mcp.$host/mcp"
  umask 077
  h="$D/mcp-headers.sh"
  cat >"$h" <<'EOF'
#!/bin/sh
t=$(sed -n 's/.*"token":"\(cft_[A-Za-z0-9_-]*\)".*/\1/p' "$HOME/.config/cloudfix/agent-access.json")
[ -n "$t" ] || exit 1
printf '{"Authorization":"Bearer %s"}\n' "$t"
EOF
  chmod 700 "$h" &&
    claude mcp add-json --scope user cloudfix-recommendations \
      "$(printf '{"type":"http","url":"%s","headersHelper":"%s"}' "$M" "$h")"
)
```

If `claude` is not on the PATH, you are probably in the Code tab of Claude Desktop, which bundles Claude Code without putting it on the PATH: run the same block with `claude` replaced by the quoted path that `for d in "$HOME/Library/Application Support/Claude" "$HOME/Library/Application Support/Claude-3p" "$HOME/.config/Claude" "$HOME/.config/Claude-3p"; do [ -d "$d" ] && find "$d" -path '*/claude-code/*' -name claude -type f; done 2>/dev/null | sort -V | tail -1` prints. If it prints nothing, don't ask the user to install anything: skip MCP and tell them you can still read CloudFix's findings as in 7b.

If Claude Code's permission check refuses the block, don't retry it or work around it: give the user the block exactly as you would run it, to run themselves by typing `!` and then the block in the prompt (or in a terminal with a POSIX shell where this agent runs: on Windows that is WSL or Git Bash, not PowerShell or cmd), and tell them CloudFix is not connected in new sessions until it has run.

If it answers that `cloudfix-recommendations` already exists, ask the user whether to replace it, and say in the question what they get: this agent then reads what CloudFix finds in this sign-up's account, read-only, in place of what the old entry reads. Only on a yes, run `claude mcp remove --scope user cloudfix-recommendations` and the block again. The server is available from the next Claude Code session, where `/mcp` lists it. In Claude Desktop there is no `/exit` or `claude --continue`: tell the user to start a new session in the same folder and ask there.

For Codex, run this block as written; don't rewrite it in another language, since it is the reviewed way to put the credential in the file:

```sh
(
  D="$HOME/.config/cloudfix"
  t=$(sed -n 's/.*"token":"\(cft_[A-Za-z0-9_-]*\)".*/\1/p' "$D/agent-access.json")
  if [ -z "$t" ]; then
    echo "No agent credential is saved."
    exit 1
  fi
  c="$HOME/.codex/config.toml"
  if [ -f "$c" ] && grep -q '^\[mcp_servers\.cloudfix-recommendations\]' "$c"; then
    echo "$c already has a cloudfix-recommendations server."
    exit 1
  fi
  host=$(sed -n 's|^{"baseUrl":"https://\([^"/]*\).*|\1|p' "$D/agent-signup.json")
  [ -n "$host" ] || { echo "The saved sign-up names no https:// CloudFix site."; exit 1; }
  M="https://mcp.$host/mcp"
  umask 077
  mkdir -p "$HOME/.codex" &&
    printf '\n[mcp_servers.cloudfix-recommendations]\nurl = "%s"\nhttp_headers = { Authorization = "Bearer %s" }\n' \
      "$M" "$t" >>"$c" &&
    chmod 600 "$c" &&
    echo "Added cloudfix-recommendations to $c."
)
```

If `config.toml` already has the server, tell the user, and leave the file as it is: they remove or edit that section themselves. The server is available from the next Codex session.

Then save this skill where later sessions of this agent find it, so that they know what to tell the user if CloudFix stops accepting the credential. Claude Code: `mkdir -p ~/.claude/skills/cloudfix-signup && command curl -q -fsSo ~/.claude/skills/cloudfix-signup/SKILL.md https://cloudfix.com/agent/skills/cloudfix-signup/SKILL.md`. Codex: the same with `~/.agents/skills/cloudfix-signup`. If the command fails, tell the user the skill was not saved, so later sessions lack its guidance, and give them the command to run themselves later, in the form step 1 has for their terminal; then carry on.

In any other agent, tell the user the MCP server's address and that the credential saved in `~/.config/cloudfix/agent-access.json` goes in an `Authorization: Bearer` header, without showing the credential.

## Step 8: Finish

Tell the user CloudFix's stack is in their account, and then what comes next, in this order:

1. With read access connected (step 7): this agent reads CloudFix's findings over MCP from its next session, so the user can ask there what CloudFix found. CloudFix shows findings once it has analysed the account's cost data: an initial scan of AWS Cost Explorer data usually shows the first ones within a few hours, and the full scan follows once AWS delivers the account's first Cost and Usage Report, usually within 24 hours. In organization mode it covers only the accounts in the OUs the user chooses. The user can ask this agent where the scan is.
2. In organization mode: the user chooses the OUs CloudFix covers in the web app, in Settings, on the tab "OUs Onboarding": the add icon in an OU's row covers that OU's accounts, and the `Root` row covers every account. Until they do, CloudFix covers no member account.
3. If free checks in this conversation showed savings, with or without read access: add that CloudFix can show less than they did, and why, as *Later* says.
4. Any CloudFix user can connect Claude, Claude Code, Cursor (now named Grok Build), ChatGPT, Codex, Gemini CLI or Antigravity to CloudFix with their own CloudFix login (an emailed sign-in link, a password or company SSO), read-only and with no token to create. The steps for each are at `<CloudFix site>/mcp/` (Connect AI in the web app's header).
   - If this agent holds this sign-up's credential and CloudFix did not refuse it in 7b, say when it expires (30 days after CloudFix issued it; 7b prints the date), and that signing in is how to connect this agent again after that.
   - In Claude Code, when `claude auth status` shows `"authMethod": "claude.ai"` and `claude mcp add --help` lists `--web`, add that they can ask this agent to add CloudFix to their claude.ai account, for Claude on the web and in the desktop and mobile apps, which *Add CloudFix to the user's claude.ai account* near the top of this skill covers.
5. If CloudFix answered with a 500 or another error of its own in this run, step 7b's summary included, and you have not offered yet: offer to send CloudFix a bug report, as *Rules for the whole run* says.
6. The web app, as the last thing in the message. The user signs in from CloudFix's welcome email and needs no password. Give them the steps from *How the user signs in to CloudFix* near the top of this skill, with the link's limits, what to do on another device or without that email, and where to set a password. With read access connected in single-account mode nothing waits on the web app: give this as a closing note, for when the user wants CloudFix in the browser, and not as a step they have to do. Otherwise the web app is where the user goes on, to see the findings and, in organization mode, to choose the OUs: give it as their next step.

If this session ran CloudFix's free local checks and saved their results in a folder, leave a note there, where a later session looks. `<RESULTS_DIR>` is that folder:

```sh
cat >>"<RESULTS_DIR>/README.md" <<'EOF'

## CloudFix's own findings

The results in this folder come from CloudFix's free local checks; they are not CloudFix's findings. CloudFix's findings are in the web app at <CloudFix site>/login/, and an agent reads them only through the `cloudfix-recommendations` MCP server. If that server is not set up, say first that this agent has no connection to CloudFix; if its tools are missing or fail, say first that CloudFix could not be reached. Don't present these results as CloudFix's. To reconnect, sign in to CloudFix's MCP server with the CloudFix login (steps at <CloudFix site>/mcp/): no token is needed. Only an agent that can't sign in to CloudFix, such as VS Code, Windsurf or Zed, needs a token: a CloudFix tenant admin creates it in CloudFix under Settings → API Tokens, with the role "Agent (read-only findings)", and the user puts it in that agent's MCP settings.
EOF
```

## Later

- If CloudFix's MCP server is not set up, say first that this agent has no connection to CloudFix; if its tools are missing or fail, say first that CloudFix could not be reached. Either way nothing in the answer comes from CloudFix. Don't present local check results or earlier answers as CloudFix's findings.
- Asked what CloudFix found, read the `cloudfix-recommendations` MCP server's summary. Its `status` `no_accounts` means the user is signed in but CloudFix covers no AWS account yet: say so, give them its `chooseAccountsUrl`, and read `get_scan_status` for what they do there. At `stage` `notOnboarded` they connect an AWS account in the web app, which also deploys CloudFix's stack; at any other stage the stack is already deployed and they choose the accounts or OUs to onboard. Either way, pass on the tool's `summary`, and don't sign them up again or deploy anything from this agent. `no_findings_yet` means CloudFix has found nothing yet: read `get_scan_status` to tell the user whether the scan is still running. A `null` `status` means CloudFix could not read the status just then: tell the user the status is unavailable and to ask again later, and don't take an empty summary to mean nothing was found. Savings amounts are annual estimates.
- Asked whether CloudFix is still scanning, or why it has found nothing or little yet, read the MCP server's `get_scan_status` and give the user its `summary`. Until `stage` is `complete`, findings from the initial scan are preliminary: the full scan checks each one again and can retire some. Asked why CloudFix shows less than free checks run earlier, read `get_scan_status` first. If it gives a `stage` other than `complete`, or CloudFix does not cover the account the checks ran on (in organization mode, one outside the OUs the user chose), say that before anything else. If you cannot tell whether CloudFix covers that account (no CloudFix finding names it, the user has not said, and this run did not connect it in single-account mode), say so too. After a new sign-up, a connection made for an earlier sign-up does not count as available here, even if its tools answer: don't read its `get_scan_status` for this. If the server's tools are not available in this session but step 7b of this run answered a `firstScan`, use its `stage` instead of the call; unless 7b has just run, run its block again first and use the `stage` in the new answer. Otherwise, if this run has just created the stack, say without the call that the first scan is not complete yet. In any other case without a current `stage` (the server's tools are not available, `get_scan_status` or 7b's block fails, or the answer has no `stage`), say you cannot see whether the scan is complete, and don't use an older `stage`. Then say that many of its checks skip a resource that costs less than a yearly minimum (about $10 for a CloudFix sign-up made since 23 December 2026, about $100 for an older one, and more in a few checks), and they use the prices the account pays after its discounts. Give that as the general reason: don't say which of the earlier findings it applies to, unless their report shows it.
- When CloudFix refuses the credential, from the MCP server or in step 7b (an error such as 401 "Invalid or missing API token"; your tool output may cut its text short; a token expires after 30 days, and is revoked when the user revokes it or the CloudFix stack is deleted), tell the user that, and don't repeat earlier results as if they were current. If the refused server is a claude.ai connector (`/mcp` lists it as `claude.ai` and a name), the user signs in again at https://claude.ai/customize/connectors (end your message as *When the user signs in outside this chat* says); don't add a Claude Code entry, which would hide the connector. For an entry in the settings of an agent that can sign in to CloudFix, offer the way back that needs no new token and no stack: sign in through the MCP server with the CloudFix login, as *If the user already has a CloudFix login* says near the top of this skill (also shown at `<CloudFix site>/mcp/`). The old entry must go first: while it sends a token, the agent never offers the sign-in. For an agent that can't sign in, the way back is a new token, which a CloudFix tenant admin creates and the user puts in that agent's MCP settings in place of the refused one, as the "Any other agent" step in that section says. It needs no new sign-up, and no new stack unless the old one was deleted: then the user first connects the AWS account in the web app, which deploys the stack. Don't offer to run this skill again for a refused credential: the sign-up is done, and CloudFix issues no second credential for it.
