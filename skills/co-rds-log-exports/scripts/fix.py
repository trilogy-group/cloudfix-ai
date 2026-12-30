#!/usr/bin/env python3
"""Turn off the CloudWatch Logs exports of the RDS DB instances and clusters a saved CloudFix Agent API answer recommended, only after the person approves the plan they were shown.
Standard library only; AWS calls go through the AWS CLI v2. The commands are the ones in ../references/fix-guide.md.
Commands: plan (no change), apply (the approved plan), status (no change), cleanup (nothing to delete), guide.
Every command but guide prints one JSON line. Exit 0: done. Exit 3: in progress, run it again. Exit 1: refused or failed. Exit 2: usage."""

# --- shared fix skeleton (identical in every CloudFix fix script) ---
# Reads these skill definitions from below the end marker: SKILL_ID, FIXER_ID, RESOURCES_KEY, ID_KEY, ALLOWED_READS,
# ALLOWED_WRITES, STEPS, PLACEHOLDERS, STATES, TERMINAL_STATES, ACT_NOW_STATES, RECOVERY, RETRY_LATER, MAX_FINDING_AGE, CLEANUP_NOTE,
# CLEANUP_BY_DATE, RECOVERY_RECORD, PLAN_OPTIONS, APPLY_OPTIONS, and the functions plan_resource, describe_resource, resource_values,
# HANDLERS (one per state), status_resource, cleanup_resource and next_action.
# A plan entry may carry `confirm_name` (apply needs it typed back as --confirm-name) and `confirmations` ({option: why}: apply needs
# each option, one of APPLY_OPTIONS). A step may carry `iam` (the IAM actions of a write), `manual` (a step only a person runs) and `kinds`
# (the plan lists it only for an entry whose `variant` is one of them; the guide lists every step). A step's text can name another step as
# `{step:<id>}`: the guide shows its number.
import argparse
import datetime
import errno
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import uuid

try:
    import fcntl
except ImportError:  # no flock on this system: apply and cleanup refuse to run (hold_lock)
    fcntl = None

EXIT_CODES = {"done": 0, "in_progress": 3, "refused": 1, "failed": 1}
USAGE_EXIT = 2
PLAN_LIFETIME = datetime.timedelta(hours=24)
POLL_SECONDS = 15
DEFAULT_WAIT_MINUTES = 15
LOST_CODES = ("CLIError",)  # no answer from AWS (a timeout, a dropped connection): AWS may or may not have acted
SERVER_ERRORS = ("InternalError", "InternalFailure", "InternalFailureException", "ServiceUnavailable", "Unavailable", "RequestTimeout",
                 "RequestTimeoutException")  # AWS may have acted
NOT_SENT = "CLINotSent"  # the AWS CLI stopped before sending (bad parameters, configuration or credentials): nothing reached AWS
CREDENTIAL_CODES = ("ExpiredToken", "ExpiredTokenException", "RequestExpired", "InvalidClientTokenId", "UnrecognizedClientException", "AuthFailure",
                    "InvalidAccessKeyId", "InvalidToken", "SignatureDoesNotMatch")  # AWS refused the credentials themselves, not a permission
CREDENTIAL_TEXT = re.compile(  # the AWS CLI found, loaded or refreshed no usable credentials, so it signed and sent nothing; an expired SSO session exits 255
    r"Unable to locate (?:credentials|authorization token)|Partial credentials found in|Error when retrieving (?:credentials|token) from|"
    r"Error loading SSO Token|The SSO session associated with this profile|when resolving AWS credentials or|Error loading login session token|"
    r"Your session has expired(?:\.| or credentials have changed)|Unable to (?:create or )?refresh login credentials|"
    r"Error loading or redeeming a login authorization code|refreshed credentials are still expired")
DENIED_CODES = ("UnauthorizedOperation", "AccessDenied", "AccessDeniedException")
TRANSIENT_CODES = LOST_CODES + SERVER_ERRORS + ("RequestLimitExceeded", "Throttling", "ThrottlingException")  # NOT_SENT is not: credentials or parameters do not mend on a rerun
API_REGIONS = {"global": "us-east-1"}  # a finding of a global service (CloudFront) is called in the Region its API signs in
END_WORD = "CLOUDFIX_APPROVAL_END"  # the end of the person's words in plan.md's heredoc: a word they are unlikely to write on a line of its own
PLAN_AGAIN = "run plan again later, with the same command; nothing was written"  # a plan with a read a later run may answer
CALLS = []  # every AWS call this process made, in the evidence-record shape of the assessment scripts
REPLAY = None  # set by --replay: answers each call from saved records instead of AWS


def lost_code(code):
    """A write's error that does not say AWS refused it: no answer, or a server error, also a bare 5xx status (the CLI's code when a
    proxy or load balancer answered instead of AWS). AWS may have acted."""
    return code in LOST_CODES or code in SERVER_ERRORS or bool(re.fullmatch(r"5\d\d", code))


def retry_later(code):
    """An error a later run may not get: no answer, a server error, a throttle, or the skill's RETRY_LATER. Any other code (a denial,
    a parameter AWS or the CLI rejects, missing credentials, a resource AWS does not know) gives the same answer on every run, so it is final."""
    return lost_code(code) or code in TRANSIENT_CODES or code in RETRY_LATER


def credential_error(error):
    """Whether a call's error (its record's `error`) says the credentials are missing, expired or not valid: the person fixes them, then the
    same command works. A denied permission is not one."""
    return error["code"] in CREDENTIAL_CODES or (error["code"] == NOT_SENT and bool(CREDENTIAL_TEXT.search(error["message"])))


def unread(what, error, done="read"):
    """A read of plan_resource that failed, as the entry's field: `credentials` when they stopped working, so every later read would fail the
    same way and plan ends its checks; `unchecked` when a later run may answer it (a throttle, a server error, no answer), so plan writes
    nothing and its next action is "plan again"; otherwise `refusal`, which sends the person to the proposal. An answer that lacks what was
    read (EmptyAnswer) is a refusal, also where apply tries it again: nothing is approved yet, and the person looks. `error` is the call's
    "CODE: message"; `done` is the verb of the reason."""
    code, _, message = error.partition(": ")
    if credential_error({"code": code, "message": message}):
        return {"credentials": "the credentials stopped working during its check: %s" % error}
    return {"unchecked" if retry_later(code) and code != "EmptyAnswer" else "refusal": "%s could not be %s: %s" % (what, done, error)}


class UsageError(Exception):
    """An input this command cannot use. Exit 2."""


class Refused(Exception):
    """The whole command is refused before any change (approval, expiry, account). Exit 1."""


class StopRun(Exception):
    """A write's answer was lost: the run stops, saved, and the next run reconciles from AWS. Exit 3."""


class Unchecked(Exception):
    """The account check got no usable answer: no resource was read, nothing was sent or recorded. Reports the resources as the plan and
    the progress record hold them; exit 3 when a later run may get an answer, else 1."""

    def __init__(self, reason, outcome, rows, plan_id, digest):
        super().__init__(reason)
        self.outcome, self.rows, self.plan_id, self.digest = outcome, rows, plan_id, digest


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def now():  # the clock and the sleep are module functions, so a replay test can drive them
    return utcnow()


def sleep(seconds):
    time.sleep(seconds)


def parse_time(text):
    # Python 3.9 reads only three or six fraction digits; AWS also writes others.
    moment = datetime.datetime.fromisoformat(re.sub(r"\.(\d+)", lambda digits: "." + (digits.group(1) + "000000")[:6], str(text).replace("Z", "+00:00"), count=1))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return moment.astimezone(datetime.timezone.utc)


def iso(moment):
    return moment.astimezone(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def kebab(name):
    """An API name as the AWS CLI spells it: ModifyDBCluster is modify-db-cluster, DBClusterIdentifier is --db-cluster-identifier."""
    return re.sub(r"([a-z\d])([A-Z])", r"\1-\2", re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1-\2", name)).lower()


class Replay:
    """Saved evidence records answered in order: the next unused record of the same service and operation."""

    def __init__(self, records):
        if not isinstance(records, list) or not all(isinstance(r, dict) and ("output" in r) != ("error" in r) for r in records):
            raise UsageError("replay evidence must be a list of records, each with an output or an error")
        self.records, self.used = records, [False] * len(records)

    def answer(self, service, operation):
        for index, record in enumerate(self.records):
            if not self.used[index] and (record.get("service"), record.get("operation")) == (service, operation):
                self.used[index] = True
                return {key: record[key] for key in ("output", "error") if key in record}
        raise UsageError("the replay evidence holds no further answer to %s:%s" % (service, operation))


def aws(service, operation, params, region, profile=None):
    """One AWS CLI call, only for an operation in ALLOWED_READS or ALLOWED_WRITES; a write is sent once (AWS_MAX_ATTEMPTS=1).
    Returns an evidence record; a failure keeps the error, never a fake output."""
    write = (service, operation) in ALLOWED_WRITES
    if not write and (service, operation) not in ALLOWED_READS:
        raise RuntimeError("%s:%s is not one of this fixer's allowed operations; nothing was called" % (service, operation))
    record = {"service": service, "operation": operation, "region": region, "profile": profile, "input": params, "observed_at": iso(now())}
    if REPLAY is not None:
        record.update(REPLAY.answer(service, operation))
        CALLS.append(record)
        return record
    with tempfile.NamedTemporaryFile("w", suffix=".json", prefix="cloudfix-input-", delete=False, encoding="utf-8") as handle:
        json.dump(params, handle)
    command = ["aws", service, kebab(operation), "--cli-input-json", "file://" + handle.name, "--output", "json", "--no-cli-pager",
               "--region", region] + (["--profile", profile] if profile else [])
    env = dict(os.environ, AWS_PAGER="", AWS_CLI_ERROR_FORMAT="legacy")  # the error code below is read from the legacy text
    if write:
        env["AWS_MAX_ATTEMPTS"] = "1"  # the CLI's default of three attempts could send a write twice
    else:
        env.pop("AWS_MAX_ATTEMPTS", None)
    try:
        done = subprocess.run(command, capture_output=True, text=True, env=env, timeout=300)
        stderr, returncode = done.stderr.strip(), done.returncode
        output = (json.loads(done.stdout) if done.stdout.strip() else {}) if returncode == 0 else {}
        if not isinstance(output, dict):
            raise ValueError("not a JSON object")
    except OSError as fault:  # the AWS CLI did not start (not installed, not executable): nothing was sent
        stderr, returncode = "The AWS CLI did not start: %s" % fault, 252
    except (subprocess.TimeoutExpired, ValueError) as fault:
        stderr, returncode = "The AWS CLI gave no usable answer: %s" % fault, 1
    finally:
        try:
            os.unlink(handle.name)
        except OSError:
            pass
    if returncode == 0:
        record["output"] = output
    else:
        match = re.search(r"An error occurred \(([\w.]+)\) when calling the \w+ operation(?: \([^)]*\))?: (.*)", stderr, re.S)
        # exit 252 (parameters) and 253 (configuration, credentials): the CLI stopped before it sent anything. Exit 255 with a credential
        # error too, but a read is tried again when the container's credential endpoint (CloudShell, ECS, EKS) gave no usable answer
        unsent = returncode in (252, 253) or (returncode == 255 and CREDENTIAL_TEXT.search(stderr) and (write or "Error retrieving metadata" not in stderr))
        code, message = (match.group(1), match.group(2).strip()) if match else (NOT_SENT if unsent else "CLIError", stderr)
        record["error"] = {"code": code, "message": message}
    CALLS.append(record)
    return record


def fill(template, values):
    """A STEPS template with its <placeholders> replaced; a value that is exactly one placeholder keeps the value's type."""
    if isinstance(template, str):
        whole = re.fullmatch(r"<([a-z-]+)>", template)
        if whole and values.get(whole.group(1)) is not None:
            return values[whole.group(1)]
        return re.sub(r"<([a-z-]+)>", lambda m: str(values[m.group(1)]) if values.get(m.group(1)) is not None else m.group(0), template)
    if isinstance(template, list):
        return [fill(item, values) for item in template]
    if isinstance(template, dict):
        return {key: fill(item, values) for key, item in template.items()}
    return template


def unfilled(template, values):
    """The placeholders of a STEPS template that have no value. Only the template is read: a value may hold any text (a tag `<none>`)."""
    return sorted(name for name in set(re.findall(r"<([a-z-]+)>", json.dumps(template))) if values.get(name) is None)


def step(step_id):
    for entry in STEPS:
        if entry["id"] == step_id:
            return entry
    raise RuntimeError("no step %s" % step_id)


def shell_word(value):
    text = str(value)
    return text if re.fullmatch(r"<[a-z-]+>|[\w.:/@=+,-]+", text) else shlex.quote(text)


def render(entry, values=None, dry_run=False):
    """The AWS CLI command of one step, as the guide shows it and as a person runs it by hand."""
    params = fill(entry["params"], values or {})
    words = ["aws", entry["service"], kebab(entry["operation"])]
    for key, value in params.items():
        flag = "--" + kebab(key)
        if isinstance(value, bool):  # the AWS CLI spells a false flag --no-<flag>
            words.append(flag if value else "--no-" + flag[2:])
        elif isinstance(value, list) and value and all(isinstance(item, (str, int)) for item in value):
            words += [flag] + [shell_word(item) for item in value]
        elif isinstance(value, (dict, list)):
            words += [flag, shlex.quote(json.dumps(value, separators=(",", ":")))]
        else:
            words += [flag, shell_word(value)]
    words += ["--region", shell_word((values or {}).get("region") or "<region>")]
    return " ".join(words + (["--dry-run"] if dry_run else []))


def commands(entry, values=None):
    """The commands one step shows: its own, or for a dry-run step, each named write with --dry-run."""
    if entry.get("dry_run_of"):
        return [render(step(name), values, dry_run=True) for name in entry["dry_run_of"]]
    return [render(entry, values)]


def iam_actions(entry):
    return list(entry.get("iam") or ["%s:%s" % (entry["service"], entry["operation"])])


def dry_run_checked(entry):
    """Whether AWS's dry run checks this write: its service takes --dry-run and a dry-run step names the same operation."""
    named = {(step(name)["service"], step(name)["operation"]) for other in STEPS for name in other.get("dry_run_of", [])}
    return entry["service"] in DRY_RUN_SERVICES and (entry["service"], entry["operation"]) in named


def unchecked_permissions():
    """The IAM actions of the writes this fixer sends that no dry run checks: a missing one shows only when its write is sent."""
    return sorted({action for entry in STEPS if (entry.get("service"), entry.get("operation")) in ALLOWED_WRITES and not entry.get("manual")
                   and not dry_run_checked(entry) for action in iam_actions(entry)})


def guide_block():
    """The generated block of the fix guide: every command of STEPS in order, then what each state means and how to recover."""
    lines = ["## Commands", "", "Placeholders: " + "; ".join("`<%s>` %s" % pair for pair in PLACEHOLDERS) + ".",
             "Add `--profile <profile>` to each command when you use a named AWS CLI profile.", ""]
    for number, entry in enumerate(STEPS, 1):
        lines += ["### %d. %s" % (number, entry["title"]), "", "Runs: %s." % entry["when"], "", "```sh"] + commands(entry) + ["```", ""]
        lines += ["- Check: %s" % entry["check"], "- Permission: %s" % entry["permission"]]
        if entry.get("recovery"):
            lines.append("- If it fails: %s" % entry["recovery"])
        lines.append("")
    lines += ["## States and recovery", "", "| State | What it means | What to do |", "| --- | --- | --- |"]
    lines += ["| `%s` | %s | %s |" % (state, meaning, action) for state, (meaning, action) in RECOVERY.items()]
    numbers = {entry["id"]: str(number) for number, entry in enumerate(STEPS, 1)}
    return re.sub(r"\{step:(\w+)\}", lambda named: numbers[named.group(1)], "\n".join(lines) + "\n")


def read_json(path, what):
    try:
        with open(path, "rb") as handle:
            data = handle.read()
        return json.loads(data.decode("utf-8")), data
    except (OSError, ValueError) as fault:
        raise UsageError("The %s %s cannot be read: %s" % (what, path, fault))


def read_assessment(path):
    """The fields a fixer reads from an assessment v1 result, made by a script (run.mode local_code), by hand or by the Agent API (api)."""
    document, data = read_json(path, "assessment")
    if not isinstance(document, dict) or document.get("schema_version") != "1.0":
        raise UsageError("%s is not an assessment v1 result (schema_version 1.0)" % path)
    skill, scope, run = (document.get(key) if isinstance(document.get(key), dict) else {} for key in ("skill", "scope", "run"))
    if skill.get("id") != SKILL_ID:
        raise UsageError("%s is a %s assessment, not %s" % (path, skill.get("id"), SKILL_ID))
    account, regions = scope.get("account_id"), scope.get("regions")
    if not (isinstance(account, str) and re.fullmatch(r"\d{12}", account)):
        raise UsageError("%s names no 12-digit scope.account_id" % path)
    if not (isinstance(regions, list) and regions and all(isinstance(region, str) for region in regions)):
        raise UsageError("%s names no scope.regions" % path)
    try:
        observed = parse_time(run.get("observed_at"))
    except (TypeError, ValueError):
        raise UsageError("%s has no readable run.observed_at" % path)
    findings = document.get("findings")
    if not isinstance(findings, list):
        raise UsageError("%s has no findings list" % path)
    recommended, assessed = {}, set()
    for finding in findings:
        resource = finding.get("resource") if isinstance(finding, dict) else None
        if isinstance(resource, dict) and isinstance(resource.get("id"), str):
            assessed.add(resource["id"])
            if finding.get("decision") == "recommended":
                recommended[resource["id"]] = finding
    return {"path": os.path.abspath(path), "sha256": hashlib.sha256(data).hexdigest(), "skill_revision": skill.get("revision"),
            "observed_at": iso(observed), "status": run.get("status"), "mode": run.get("mode"), "account": account,
            "regions": regions, "recommended": recommended, "assessed": assessed}


def write_atomic(path, text):
    """Replace the file whole: an interrupted write leaves the previous file intact. The folder is synced after the rename, so the
    new file survives a power loss once this returns."""
    part = "%s.%d.part" % (path, os.getpid())
    with open(part, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(part, path)
    try:  # best effort: a system that cannot open or sync a folder (Windows, some network file systems) keeps the synced file
        folder = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(folder)
    except OSError:
        pass
    finally:
        os.close(folder)


def hold_lock(path):
    """The plan's run lock, `execution.json.lock`, held until the returned file is closed: one apply or cleanup of a plan at a time,
    so two runs never both send a write that only one of them records. Without a lock, nothing runs."""
    if fcntl is None:
        raise Refused("this system has no file lock (fcntl), so a second run could send a write twice; run the fixer on macOS, Linux or CloudShell")
    try:
        handle = open(path + ".lock", "a")
    except OSError as fault:
        raise Refused("the run lock %s.lock cannot be opened: %s; nothing was sent" % (path, fault))
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as fault:
        handle.close()
        if fault.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
            raise Refused("another apply or cleanup of this plan is running; wait for it to end (status shows where it is), then run this again")
        raise Refused("the run lock %s.lock cannot be taken: %s; nothing was sent" % (path, fault))
    return handle


def read_words(source):
    """The person's words from a file or, for -, standard input. The newline a heredoc ends with is not theirs."""
    try:
        if source == "-":
            if sys.stdin is None or sys.stdin.isatty():
                raise UsageError("--approval-text-file - reads the person's words from standard input; pass them in a quoted heredoc")
            text = sys.stdin.read()
        else:
            with open(source, encoding="utf-8") as handle:
                text = handle.read()
    except (OSError, UnicodeDecodeError) as fault:
        raise UsageError("the approval text cannot be read from %s: %s" % (source, fault))
    return text[:-1] if text.endswith("\n") else text  # text mode reads a \r\n ending as \n


def prepare_out(out, assessment_path):
    out = os.path.abspath(out)
    source = os.path.dirname(assessment_path)
    if out == source or out.startswith(source + os.sep):
        raise UsageError("--out %s is inside the assessment output; choose a folder beside it" % out)
    if os.path.exists(out) and (not os.path.isdir(out) or os.listdir(out)):
        raise UsageError("--out %s must be a new or empty folder" % out)
    os.makedirs(out, exist_ok=True)
    return out


def read_plan(path):
    plan, data = read_json(path, "plan")
    if not isinstance(plan, dict) or any(key not in plan for key in ("plan_id", "created_at", "expires_at", "account", "region", RESOURCES_KEY)):
        raise UsageError("%s is not a fix plan" % path)
    return plan, hashlib.sha256(data).hexdigest()


def load_execution(path, plan, digest):
    if not os.path.exists(path):
        return None
    execution, _ = read_json(path, "progress record")
    if not isinstance(execution, dict) or (execution.get("plan_id"), execution.get("plan_sha256")) != (plan["plan_id"], digest):
        raise Refused("%s records another plan, or plan.json changed after the run started" % path)
    unknown = [rid for rid, rec in execution.get(RESOURCES_KEY, {}).items() if rec.get("state") not in STATES]
    if unknown:
        raise Refused("%s holds an unknown state for %s" % (path, ", ".join(unknown)))
    return execution


class Context:
    """One command's view: the plan, the progress record, the region and profile, and the calls made so far."""

    def __init__(self, plan, profile, execution=None, path=None, command=None, options=None):
        self.plan, self.profile, self.execution, self.path, self.command = plan, profile, execution, path, command
        self.options = options or {}  # the command's arguments, PLAN_OPTIONS and APPLY_OPTIONS included
        self.region = API_REGIONS.get(plan["region"], plan["region"])
        self.entries = {entry[ID_KEY]: entry for entry in plan[RESOURCES_KEY]}
        self.halted, self.reasons, self.dry_runs, self.prior = {}, {}, set(), list((execution or {}).get("calls", []))
        self.first_call = len(CALLS)
        self.recovery_saved = set()  # the resources whose recovery record this run saved

    def values(self, rid=None, **extra):
        values = {"region": self.region, "plan-id": self.plan["plan_id"]}
        if self.execution:
            values["execution-date"] = self.execution["approval"]["recorded_at"][:10]
        if rid is not None:
            values.update(resource_values(self.entries[rid], self.record(rid)))
        values.update(extra)
        return values

    def params(self, step_id, rid=None, **extra):
        """One step's parameters, filled; a placeholder with no value is a fault of this script, raised before anything is sent."""
        entry = step(step_id)
        values = self.values(rid, **extra)
        missing = unfilled(entry["params"], values)
        if missing:
            raise RuntimeError("step %s has no value for %s" % (step_id, ", ".join("<%s>" % name for name in missing)))
        return fill(entry["params"], values)

    def call(self, step_id, rid=None, dry_run=False, **extra):
        entry = step(step_id)
        params = self.params(step_id, rid, **extra)
        if dry_run:
            params = dict(params, DryRun=True)
        return aws(entry["service"], entry["operation"], params, self.region, self.profile)

    def record(self, rid):
        return (self.execution or {}).get(RESOURCES_KEY, {}).get(rid) or {}

    def save(self):
        if self.execution is not None:
            self.execution["calls"] = self.prior + CALLS[self.first_call:]
            write_atomic(self.path, json.dumps(self.execution, indent=1) + "\n")

    def move(self, rid, state, reason=None, **fields):
        rec = self.record(rid)
        rec["state"] = state
        rec["history"].append({"state": state, "at": iso(now())})
        rec.pop("reason", None)
        rec.pop("sending", None)  # the write's outcome is in this state change, saved below
        rec.pop("halted", None)
        if reason:
            rec["reason"] = reason
        rec.update(fields)
        self.save()

    def halt(self, rid, reason, retry_later, kind=None):
        """AWS refused a write, or a read failed, and nothing changed: the state stays, the reason is kept (`reasons`), and this run sends
        nothing more for the resource. `kind` is the outcome it gives: in_progress (try again later), failed, or refused (a dry run denied)."""
        rec = self.record(rid)
        rec.pop("sending", None)
        self.reasons[rid], self.halted[rid] = reason, kind or ("in_progress" if retry_later else "failed")
        if rec.get("state") not in TERMINAL_STATES:  # status reads them; a cleanup's halt of a finished resource is in that cleanup's record alone
            rec["reason"], rec["halted"] = reason, self.halted[rid]
        self.save()

    def read_failed(self, rid, what, error):
        """A read that failed: nothing changed. A code a later run may not get (retry_later) is tried again; any other code, a denial
        included, gives the same answer on every run, so it fails and needs the person."""
        self.halt(rid, "%s could not be read: %s" % (what, error), False, "in_progress" if retry_later(error.split(":", 1)[0]) else "failed")

    def lost(self, rid, operation, sent_state, at, why, command=None):
        """A write whose answer never came: the resource moves to `sent_state` marked answer_lost; the next run reconciles from AWS."""
        self.move(rid, sent_state, "the answer to %s was lost (%s); run %s again to reconcile from AWS" % (operation, why[:200], command or self.command),
                  answer_lost={"operation": operation, "at": at})

    def recover_sending(self, rid):
        """A run that ended while a write was out (killed, or the session closed) left `sending`: treat it as a lost answer."""
        sending = self.record(rid).pop("sending", None)
        if sending:
            self.lost(rid, sending["operation"], sending["sent_state"], sending["at"], "the run ended while it was sent", sending.get("command"))

    def keep_recovery(self, rid, saved):
        """Save what the resource's first write replaces, as a JSON file beside execution.json, before that write is sent. True once
        saved; False when it cannot be saved, with the resource halted as failed and nothing sent. Once a write may have reached AWS, a
        resumed run keeps the first record: the resource may no longer be what it was. Until then each run saves it again, so a run
        that follows a refused write does not act with an earlier run's copy of the resource. With RECOVERY_RECORD set, write() sends
        nothing until this succeeded."""
        rec = self.record(rid)
        if rec.get("recovery") and resource_started(rec):
            return True
        safe = re.sub(r"[^\w.-]", "_", rid)  # an ID that needed changing gets a short hash of itself, so two IDs never share a file
        path = os.path.join(os.path.dirname(self.path), "recovery-%s.json" % (
            safe if safe == rid else "%s-%s" % (safe, hashlib.sha256(rid.encode("utf-8")).hexdigest()[:8])))
        moment = iso(now())
        text = json.dumps({"plan_id": self.plan["plan_id"], ID_KEY: rid, "saved_at": moment, "saved": saved}, indent=1) + "\n"
        try:
            write_atomic(path, text)
        except OSError as fault:
            self.halt(rid, "the recovery record %s could not be saved (%s), so nothing was sent" % (path, fault), False)
            return False
        rec["recovery"] = {"path": path, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "saved_at": moment}
        self.recovery_saved.add(rid)
        self.save()
        return True

    def recovery_stale(self, rid):
        """Whether an earlier run saved the resource's recovery record and no write may have reached AWS since: the resource may have
        changed, so a handler of a state reached without a write reads it and saves the record again before it sends one."""
        rec = self.record(rid)
        return bool(rec.get("recovery")) and not resource_started(rec) and rid not in self.recovery_saved

    def expired(self, rid, rec):
        """Whether the plan expired before this resource's first write; the resource is then stopped. Asked at each resource's first
        write, not only when the run starts: a run can pass the expiry between two resources, or during a dry run."""
        if self.command == "apply" and not resource_started(rec) and now() > parse_time(self.plan["expires_at"]):
            self.move(rid, "stopped", "the plan expired at %s before anything was sent for %s; nothing was sent, plan again" % (self.plan["expires_at"], rid))
            return True
        return False

    def write(self, rid, step_id, sent_state, **extra):
        """Send one write. Its answer, or None when AWS refused it (the resource is halted). A lost answer, or a server error, moves the
        resource to `sent_state` marked answer_lost and stops the run, so the next run reconciles from AWS before anything is sent again.
        `sending` is saved before the write goes out, so a run killed mid-write is reconciled the same way."""
        rec = self.record(rid)
        if self.expired(rid, rec):
            return None
        if RECOVERY_RECORD and not rec.get("recovery"):
            self.halt(rid, "no recovery record was saved before the first write, so nothing was sent", False)
            return None
        if rid not in self.dry_runs and not (self.command == "apply" and rec.get("dry_run_passed")):
            stop = dry_run(self, rid)
            if stop:
                self.halt(rid, stop[0], False, stop[1])
                return None
        operation = step(step_id)["operation"]
        self.params(step_id, rid, **extra)  # a script fault surfaces here, before the write is marked as sent
        if self.expired(rid, rec):  # asked again: the dry run above takes time, and a throttled one is tried again
            return None
        rec["sending"] = {"operation": operation, "sent_state": sent_state, "at": iso(now()), "command": self.command}
        before = rec.get("write_sent")
        rec["write_sent"] = True  # cleared only when AWS or the CLI refuses the first write: until then a write may have reached AWS, so the plan no longer expires
        self.save()
        record = self.call(step_id, rid, **extra)
        if "output" in record:  # `sending` stays until the caller saves the state change that records this answer
            rec.pop("reason", None)
            return record["output"]
        code, message = record["error"]["code"], record["error"]["message"]
        if lost_code(code):
            self.lost(rid, operation, sent_state, iso(now()), "%s: %s" % (code, message))
            raise StopRun(rid)
        rec.pop("sending", None)
        if not before:  # AWS (or the CLI) refused it: nothing reached AWS, so the plan is no more started than before
            rec.pop("write_sent", None)
        if code == NOT_SENT:  # credentials or parameters do not mend on a rerun; a parameter this AWS CLI does not know needs a newer CLI
            outdated = "Unknown parameter" in message or "Parameter validation failed" in message
            self.halt(rid, "the AWS CLI did not send %s, so nothing changed: %s%s" % (operation, message[:300], "; update the AWS CLI, then run apply again"
                                                                                        if outdated else ""), False)
            return None
        unchecked = not dry_run_checked(step(step_id)) and code in DENIED_CODES
        self.halt(rid, "AWS refused %s: %s: %s%s" % (operation, code, message, " (permission %s, which no dry run checked)" % ", ".join(
            iam_actions(step(step_id))) if unchecked else ""), retry_later(code))
        return None

    def check_account(self, digest):
        """The credentials are for the plan's account; another account is refused. A check that fails sends and records nothing, and
        reports the recorded resources: in progress when a later run may get an answer (a throttle, a server error), else refused."""
        record = self.call("account")
        if "error" in record:
            code = record["error"]["code"]
            later = retry_later(code)
            approved = self.execution is not None or self.command == "apply"  # before approval, a row's next action stays the approval
            rows = recorded_rows(self, "in_progress" if later and approved else None)
            if approved and not later:  # the same answer on every run (expired or missing credentials): a rerun alone, or a new approval, does not help
                for row in rows:
                    if row["state"] not in ("refused", "done"):
                        row["next_action"] = "fix the credentials, then run %s again" % (self.command or "status")
            raise Unchecked("the account could not be checked: %s: %s" % (code, record["error"]["message"]), "in_progress" if later else "refused",
                            rows, self.plan["plan_id"], digest)
        if record["output"].get("Account") != self.plan["account"]:
            raise Refused("the credentials are for account %s; the plan is for account %s" % (record["output"].get("Account"), self.plan["account"]))
        return record["output"]


def emit(command, outcome, resources, plan_id=None, digest=None, reason=None, extra=None):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # the outcome is decided: no stop now, and never a second JSON line
    line = {"command": command, "plan_id": plan_id, "plan_sha256": digest, "outcome": outcome, RESOURCES_KEY: resources}
    if reason:
        line["reason"] = reason
    line.update(extra or {})
    print(json.dumps(line))
    summary = ["%s: %s" % (command, outcome) + (" (%s)" % reason if reason else "")]
    summary += ["  %s: %s%s; next: %s" % (r[ID_KEY], r["state"], " (%s)" % r["reason"] if r.get("reason") else "", r["next_action"]) for r in resources]
    print("\n".join(summary), file=sys.stderr)
    return EXIT_CODES[outcome]


def recorded_rows(ctx, halted=None):
    """One row a resource of the plan, from the plan and the progress record only; `halted` replaces each resource's recorded halt."""
    rows = []
    for entry in ctx.plan[RESOURCES_KEY]:
        rid = entry[ID_KEY]
        if entry.get("refusal") or entry.get("done"):
            state = "refused" if entry.get("refusal") else "done"
            rows.append({ID_KEY: rid, "state": state, "reason": entry.get("refusal"), "next_action": next_action(state, {}, ctx.execution)})
            continue
        rec = ctx.record(rid)
        state = rec.get("state", "not_started")
        rows.append({ID_KEY: rid, "state": state, "reason": rec.get("reason"),
                     "next_action": next_action(state, rec, ctx.execution, halted or rec.get("halted"))})
    return rows


def aggregate(states, halted=(), open_=None):
    """The command's outcome: in progress while any resource has more to do on a rerun (so `exit 3: run it again` reaches it), then
    failed, refused, done. `open_` overrides which resources count as having more to do."""
    if open_ if open_ is not None else any(state not in TERMINAL_STATES and state not in ("done", "refused") for state in states):
        return "in_progress"
    if "failed" in halted or "failed" in states:
        return "failed"
    if "stopped" in states or "refused" in states or "refused" in halted:
        return "refused"
    return "done"


def cmd_plan(args):
    assessment = read_assessment(args.assessment)
    ids = list(dict.fromkeys(getattr(args, ID_KEY)))
    regions = {assessment["recommended"][rid]["resource"].get("region") for rid in ids if rid in assessment["recommended"]}
    if not all(isinstance(region, str) and region for region in regions):
        raise UsageError("a finding names no resource.region; the fixer acts only in the finding's region")
    if len(regions) > 1:
        raise UsageError("the findings are in %s; plan one region at a time" % ", ".join(sorted(map(str, regions))))
    region = regions.pop() if regions else assessment["regions"][0]
    out = prepare_out(args.out, assessment["path"])
    created = now()
    plan = {"plan_id": uuid.uuid4().hex, "created_at": iso(created), "expires_at": iso(created + PLAN_LIFETIME), "fixer": FIXER_ID,
            "assessment": {key: assessment[key] for key in ("path", "sha256", "skill_revision", "observed_at", "status", "mode")},
            "account": assessment["account"], "region": region, "profile": args.profile, "caller_identity": None,
            "unchecked_permissions": unchecked_permissions(), RESOURCES_KEY: []}
    if REPLAY is not None:
        plan["replay"] = True  # made from saved answers: a real run refuses it, and a replay refuses a real plan
    ctx = Context(plan, args.profile, options=vars(args))
    identity = ctx.call("account")
    plan["caller_identity"] = identity.get("output") or identity.get("error")
    general, unchecked = None, {}  # unchecked: the resources a read could not check; then no plan is written
    later = True  # whether a later run may get the answers that are missing; if not, the person fixes the credentials first
    if "error" in identity:
        unchecked = {rid: "the account could not be checked: %s" % identity["error"]["code"] for rid in ids}
        later = retry_later(identity["error"]["code"])
    elif identity["output"].get("Account") != assessment["account"]:
        general = "the credentials are for account %s; the finding is for account %s" % (identity["output"].get("Account"), assessment["account"])
    elif region not in assessment["regions"]:
        general = "the finding's region %s is not in the assessment's scope (%s)" % (region, ", ".join(assessment["regions"]))
    elif MAX_FINDING_AGE is not None and created - parse_time(assessment["observed_at"]) > MAX_FINDING_AGE:
        general = "the finding is older than %s; run the assessment again" % MAX_FINDING_AGE
    for rid in ids:
        finding = assessment["recommended"].get(rid)
        if unchecked.get(rid):
            continue
        if general or finding is None:
            reason = general or ("the assessment did not recommend %s" % rid if rid in assessment["assessed"] else "%s is not in the assessment" % rid)
            entry = {ID_KEY: rid, "refusal": reason}
        else:
            ctx.entries[rid] = {ID_KEY: rid}  # what the live check's reads need: the resource's ID
            entry = dict(plan_resource(ctx, finding, rid), **{ID_KEY: rid})
            if entry.get("credentials"):  # every later read would fail the same way
                unchecked[rid], later = entry["credentials"], False
                break
            entry.setdefault("refusal", None)
            if entry.get("unchecked"):  # plan_resource's why, for a read a later run may answer (a throttle, a server error)
                unchecked[rid] = entry["unchecked"]
                continue
        entry["steps"] = [] if entry["refusal"] or entry.get("done") else [
            {"id": s["id"], "title": s["title"], "commands": commands(s, dict(ctx.values(), **resource_values(entry, {})))} for s in STEPS
            if not s.get("manual") and (not s.get("kinds") or entry.get("variant") in s["kinds"])]
        plan[RESOURCES_KEY].append(entry)
    if unchecked:  # a plan that checked only some resources is not one to approve: nothing is written, and the same --out stays usable
        rows = [{ID_KEY: rid, "state": "not_checked" if rid in unchecked else "not_planned", "reason": unchecked.get(rid),
                 "next_action": PLAN_AGAIN if later else "fix the credentials, then run plan again with the same command; nothing was written"} for rid in ids]
        reason = (unchecked[ids[0]] if "error" in identity else "; ".join("%s: %s" % (rid, unchecked[rid]) for rid in ids if rid in unchecked)) + "; nothing was written"
        return emit("plan", "in_progress" if later else "failed", rows, None, None, reason, {"plan": None})
    plan["calls"] = CALLS[ctx.first_call:]
    path = os.path.join(out, "plan.json")
    write_atomic(path, json.dumps(plan, indent=1) + "\n")
    with open(path, "rb") as handle:
        digest = hashlib.sha256(handle.read()).hexdigest()
    write_atomic(os.path.join(out, "plan.md"), plan_markdown(plan, digest, created, path))
    rows = [{ID_KEY: e[ID_KEY], "state": "refused" if e["refusal"] else "done" if e.get("done") else "planned", "reason": e["refusal"],
             "next_action": next_action("refused" if e["refusal"] else "done" if e.get("done") else "planned", {}, None)} for e in plan[RESOURCES_KEY]]
    outcome = "refused" if rows and all(r["state"] == "refused" for r in rows) else "done"
    return emit("plan", outcome, rows, plan["plan_id"], digest, general, {"plan": path})


def plan_markdown(plan, digest, created, path):
    age = created - parse_time(plan["assessment"]["observed_at"])
    lines = ["# Proposed change", "", "Plan `%s`, account %s, region %s. Nothing has changed in AWS; nothing changes until you approve this plan." % (
        plan["plan_id"], plan["account"], plan["region"]),
        "The finding was made at %s (%s ago). Run the assessment again before approving if that is too old." % (plan["assessment"]["observed_at"], human_age(age)),
        "The plan expires at %s unless a change may already have reached AWS; after it, nothing is sent for a %s with no change that may have "
        "reached AWS." % (plan["expires_at"], RESOURCES_KEY[:-1]), ""]
    active = [entry for entry in plan[RESOURCES_KEY] if not entry.get("refusal") and not entry.get("done")]
    for entry in plan[RESOURCES_KEY]:
        lines += ["## %s" % entry[ID_KEY], "", describe_resource(entry, plan), ""]
        if entry in active and entry.get("confirm_name"):
            lines += ["To approve this deletion the person types its name, `%s`, in the chat; the agent passes exactly what they typed as "
                      "`--confirm-name`, and apply refuses any other name." % entry["confirm_name"], ""]
        if entry in active:
            lines += ["Apply needs `--%s`: %s" % (option.replace("_", "-"), why) for option, why in sorted((entry.get("confirmations") or {}).items())]
            lines += [""] if entry.get("confirmations") else []
        for item in entry["steps"]:
            lines += ["%s:" % item["title"], "", "```sh"] + item["commands"] + ["```", ""]
    if plan.get("unchecked_permissions"):
        lines += ["No dry run checks these writes, so a missing permission shows only when the write is sent, and the run stops there: %s." %
                  ", ".join("`%s`" % action for action in plan["unchecked_permissions"]), ""]
    flags = "".join(' --confirm-name "<the name the person typed>"' for entry in active if entry.get("confirm_name"))
    flags += "".join(" --%s" % option.replace("_", "-") for option in sorted({o for entry in active for o in entry.get("confirmations") or {}}))
    retention = " [--keep-snapshot-days N]" if CLEANUP_BY_DATE else ""
    lines += ["To approve, the person says so in the chat; the agent then runs:", "", "```sh",
              "python3 %s apply --plan %s --approve %s%s%s [--wait MINUTES] --approval-text-file - <<'%s'" % (
                  shell_word(os.path.abspath(__file__)), shell_word(path), digest, flags, retention, END_WORD), "<the person's words, exactly as they wrote them>",
              END_WORD, "```", "",
              "The person's words go between the two lines unchanged: the quoted `'%s'` stops the shell from expanding `$`, backticks "
              "or anything else in them. A line of their words that is exactly `%s` would end the words there: then choose another end word, "
              "on both lines, that no line of their words is." % (END_WORD, END_WORD), "",
              "`--wait` (default %d) is how long one run waits on AWS before it exits 3; keep it under your shell's time limit and run it again." % DEFAULT_WAIT_MINUTES, "",
              CLEANUP_NOTE, ""]
    return "\n".join(lines)


def human_age(delta):
    hours = int(delta.total_seconds() // 3600)
    return "%d days %d hours" % (hours // 24, hours % 24) if hours >= 24 else "%d hours" % max(hours, 0)


def check_replay(plan):
    if bool(plan.get("replay")) != (REPLAY is not None):
        raise Refused("the plan was made from saved answers and cannot run against AWS" if plan.get("replay") else
                      "saved answers cannot replay a plan made against AWS")


def resource_started(rec):
    """Whether a write for this resource may have reached AWS: one sent (also when a killed run's write was later adopted), lost or cut off."""
    return bool(rec.get("write_sent") or rec.get("sending") or rec.get("answer_lost"))


def write_started(execution):
    """Whether any write of the plan may have reached AWS; a refused write and a dry run changed nothing, and neither does a resource
    that stopped or was already at the target."""
    if any(resource_started(rec) for rec in execution.get(RESOURCES_KEY, {}).values()):
        return True
    return any((c["service"], c["operation"]) in ALLOWED_WRITES and not c["input"].get("DryRun")
               and ("output" in c or lost_code(c["error"]["code"])) for c in execution.get("calls", []))


def cmd_apply(args):
    plan, digest = read_plan(args.plan)
    if args.approve.strip().lower() != digest:
        raise Refused("the plan's SHA-256 is %s, not the approved %s: the plan changed or the approval is for another plan" % (digest, args.approve))
    if not args.approval_text.strip():
        raise Refused("the approval text is empty; pass the person's own words")
    check_replay(plan)
    path = os.path.join(os.path.dirname(os.path.abspath(args.plan)), "execution.json")
    with hold_lock(path):
        return applied(args, plan, digest, path)


def applied(args, plan, digest, path):
    """apply, under the plan's run lock."""
    execution = load_execution(path, plan, digest)
    expired = now() > parse_time(plan["expires_at"])
    if expired and (execution is None or not write_started(execution)):  # once a write may have reached AWS, the run resumes after expiry
        raise Refused("the plan expired at %s; make a new plan" % plan["expires_at"])
    if execution is not None and args.keep_snapshot_days is not None:  # the retention date is set once, with the first approval: another value is refused, never dropped
        approval = execution.get("approval") or {}
        until = approval.get("keep_snapshot_until")
        # rounded: an older record took its two times from two clock readings, so they can be a little off a whole number of days
        if until is None or round((parse_time(until) - parse_time(approval["recorded_at"])) / datetime.timedelta(days=1)) != args.keep_snapshot_days:
            raise Refused("this run was approved %s, and a resumed run keeps that: --keep-snapshot-days %d is not applied. Run apply again %s" % (
                "with the retention date %s" % until if until else "with no retention date, so cleanup needs its own approval",
                args.keep_snapshot_days, "with the first value or without the option" if until else "without the option"))
    active = [e[ID_KEY] for e in plan[RESOURCES_KEY] if not e.get("refusal") and not e.get("done")]
    if not active:
        raise Refused("the plan holds nothing to change")
    typed = args.confirm_name or []
    for entry in plan[RESOURCES_KEY]:  # a deletion needs its name typed back, and each confirmation its option, before anything is sent
        if entry[ID_KEY] not in active:
            continue
        if entry.get("confirm_name") and entry["confirm_name"] not in typed:
            raise Refused("%s is deleted only with its name typed back: pass --confirm-name %s exactly as the person typed it%s" % (
                entry[ID_KEY], entry["confirm_name"], " (given: %s)" % ", ".join(typed) if typed else ""))
        for option, why in sorted((entry.get("confirmations") or {}).items()):
            if not getattr(args, option, None):
                raise Refused("%s needs --%s: %s" % (entry[ID_KEY], option.replace("_", "-"), why))
    ctx = Context(plan, args.profile or plan.get("profile"), execution, path, "apply", vars(args))
    ctx.check_account(digest)
    approved_at = now()  # read once: the retention date counts from the time the record gives for the approval
    moment = iso(approved_at)
    if execution is None:
        keep = None if args.keep_snapshot_days is None else iso(approved_at + datetime.timedelta(days=args.keep_snapshot_days))
        ctx.execution = execution = {"plan_id": plan["plan_id"], "plan_sha256": digest, "fixer": FIXER_ID,
                                     "approval": {"text": args.approval_text, "recorded_at": moment, "keep_snapshot_until": keep},
                                     "runs": [], "dry_run": {}, RESOURCES_KEY: {}, "calls": []}
    execution["runs"].append({"command": "apply", "at": moment, "approval_text": args.approval_text})
    for rid in active:
        execution[RESOURCES_KEY].setdefault(rid, {"state": STATES[0], "history": [{"state": STATES[0], "at": moment}]})
    ctx.save()  # the progress record exists before the first write; expiry stops applying once a write may have reached AWS
    if expired:  # the run resumes for what it started; a resource with no write of its own gets none after the expiry
        for rid in active:
            rec = execution[RESOURCES_KEY][rid]  # any state reached with no write of its own (CloudFront's `changing` is one)
            if rec["state"] not in TERMINAL_STATES and not resource_started(rec):
                ctx.move(rid, "stopped", "the plan expired at %s before anything was sent for %s; nothing was sent, plan again" % (plan["expires_at"], rid))
    pending = [rid for rid in active if execution[RESOURCES_KEY][rid]["state"] not in TERMINAL_STATES]
    reason = None
    try:
        run_loop(ctx, pending, args.wait)
    except StopRun:
        reason = ("the run stopped with a write's answer lost or cut off; run apply again to reconcile from AWS and continue" if write_cut(ctx, pending) else
                  "the run stopped with no write's answer outstanding; run apply again to continue")
    finally:
        ctx.save()
    return finish(ctx, "apply", active, digest, reason)


def write_cut(ctx, rids):
    """Whether a stopped run left a write whose answer is lost or was cut off; a stop during a read leaves none."""
    return any(ctx.record(rid).get("sending") or ctx.record(rid).get("answer_lost") for rid in rids)


DRY_RUN_SERVICES = ("ec2",)  # services whose writes take --dry-run; a write of any other service is reported unchecked


def dry_run(ctx, rid):
    """AWS's own dry run of each of this command's writes, before the resource's first write. Returns (why it stops, the outcome kind),
    or None. A denial is refused, a throttle or server error is tried again later, any other answer fails; nothing changes either way. Apply records a pass, so
    a resumed run does not repeat it; cleanup dry-runs every time."""
    results, stops = ctx.execution.setdefault("dry_run", {}), []
    if not ctx.dry_runs:  # the results of this command's first dry run replace an earlier run's
        for entry in STEPS:
            for name in entry.get("dry_run_of", []) if entry.get("dry_run_at") == ctx.command else []:
                results.pop("%s:%s" % (step(name)["service"], step(name)["operation"]), None)
    ctx.dry_runs.add(rid)
    codes = []
    for entry in STEPS:
        if entry.get("dry_run_at") != ctx.command:
            continue
        for name in entry["dry_run_of"]:
            target = step(name)
            operation = "%s:%s" % (target["service"], target["operation"])
            if target["service"] not in DRY_RUN_SERVICES:
                results.setdefault(operation, "unchecked")
                continue
            record = ctx.call(name, rid, dry_run=True)
            code = record.get("error", {}).get("code")
            result = "allowed" if code == "DryRunOperation" else "denied" if code in DENIED_CODES else "unchecked"
            if result != "allowed":
                stops.append("%s %s (%s)" % (operation, result, code or "no error"))
                codes.append(code)
            rank = ("allowed", "unchecked", "denied")  # across resources, the worst result stands
            if rank.index(result) >= rank.index(results.get(operation, "allowed")):
                results[operation] = result
    if not stops and ctx.command == "apply":
        ctx.record(rid)["dry_run_passed"] = True
    ctx.save()
    if not stops:
        return None
    kind = ("in_progress" if all(code and retry_later(code) for code in codes) else  # a permission is missing only when AWS denied one
            "refused" if any(code in DENIED_CODES for code in codes) else "failed")
    return "the dry run stopped the change, nothing was changed: %s" % "; ".join(stops), kind


def run_loop(ctx, rids, wait_minutes):
    """Advance each resource until it is done, halted or waiting on AWS; poll every POLL_SECONDS until --wait runs out."""
    deadline = now() + datetime.timedelta(minutes=wait_minutes)
    while True:
        for rid in rids:
            advance(ctx, rid)
        open_ = [rid for rid in rids if ctx.record(rid)["state"] not in TERMINAL_STATES and rid not in ctx.halted]
        if not open_ or now() >= deadline:
            return
        sleep(POLL_SECONDS)


def advance(ctx, rid):
    rec = ctx.record(rid)
    ctx.recover_sending(rid)
    if rec["state"] not in TERMINAL_STATES and rid not in ctx.halted:
        rec.pop("reason", None)  # an earlier run's reason and halt; this run gives its own
        rec.pop("halted", None)
    for _ in range(len(STATES) + 1):
        before = rec["state"]
        if before in TERMINAL_STATES or rid in ctx.halted:
            return
        HANDLERS[before](ctx, rid, ctx.entries[rid], rec)
        if rec["state"] == before or rec["state"] not in ACT_NOW_STATES:  # waiting on AWS until the next poll
            return


def finish(ctx, command, rids, digest, reason):
    rows = []
    for rid in rids:
        rec = ctx.record(rid)
        state = rec.get("state", "not_started")
        rows.append({ID_KEY: rid, "state": state, "reason": rec.get("reason"), "next_action": next_action(state, rec, ctx.execution, ctx.halted.get(rid))})
    open_ = bool(reason) or any(r["state"] not in TERMINAL_STATES and ctx.halted.get(r[ID_KEY]) in (None, "in_progress") for r in rows)
    outcome = aggregate([r["state"] for r in rows], list(ctx.halted.values()), open_)
    return emit(command, outcome, rows, ctx.plan["plan_id"], digest, reason)


def cmd_status(args):
    plan, digest = read_plan(args.plan)
    check_replay(plan)
    path = os.path.join(os.path.dirname(os.path.abspath(args.plan)), "execution.json")
    execution = load_execution(path, plan, digest)
    ctx = Context(plan, args.profile or plan.get("profile"), execution, path)
    ctx.check_account(digest)
    rows, live = recorded_rows(ctx), []
    for row in rows:
        if row["state"] in ("refused", "done"):
            continue
        rid = row[ID_KEY]
        rec = ctx.record(rid)
        row.update(status_resource(ctx, rid, ctx.entries[rid], rec))
        row["recovery"] = " ".join(RECOVERY.get(row["state"], ("", "")))
        if rec.get("recovery"):
            row["recovery_record"] = rec["recovery"]["path"]
        # status_resource's ["in_progress" or "failed", why] when AWS now could not confirm, or contradicts, the recorded state; a third item,
        # when given, is the next action (a read that failed final: AWS was not asked, so it shows nothing different)
        unconfirmed = row.pop("unconfirmed", None)
        if unconfirmed:
            live.append(unconfirmed[0])
            row["reason"] = unconfirmed[1]
            row["next_action"] = unconfirmed[2] if len(unconfirmed) > 2 else ("run status again later" if unconfirmed[0] == "in_progress" else
                                  "tell the person what AWS shows; nothing more is sent from this plan, and cleanup deletes nothing while AWS disagrees")
    # apply's outcome, then the live checks: a resource halted as refused or failed has no work a plain rerun finishes
    halts = {entry[ID_KEY]: ctx.record(entry[ID_KEY]).get("halted") for entry in plan[RESOURCES_KEY]
             if ctx.record(entry[ID_KEY]).get("state") not in TERMINAL_STATES}
    states = [r["state"] for r in rows if r["state"] != "refused"] or ["refused"]
    open_ = "in_progress" in live or any(r["state"] not in TERMINAL_STATES + ("done", "refused") and halts.get(r[ID_KEY]) in (None, "in_progress") for r in rows)
    return emit("status", aggregate(states, [kind for kind in halts.values() if kind] + live, open_), rows, plan["plan_id"], digest)


def cmd_cleanup(args):
    plan, digest = read_plan(args.plan)
    check_replay(plan)
    approved = False
    if args.approve is None and args.approval_text is not None:
        raise UsageError("cleanup's approval text needs --approve with the plan's SHA-256")
    if args.approve is not None:
        if args.approve.strip().lower() != digest:
            raise Refused("the plan's SHA-256 is %s, not the approved %s" % (digest, args.approve))
        if not (args.approval_text or "").strip():
            raise Refused("the cleanup approval text is empty; pass the person's own words")
        approved = True
    path = os.path.join(os.path.dirname(os.path.abspath(args.plan)), "execution.json")
    with hold_lock(path):
        return cleaned(args, plan, digest, path, approved)


def cleaned(args, plan, digest, path, approved):
    """cleanup, under the plan's run lock."""
    execution = load_execution(path, plan, digest)
    if execution is None:
        raise Refused("nothing was applied from this plan, so there is nothing to clean up")
    ctx = Context(plan, args.profile or plan.get("profile"), execution, path, "cleanup")
    ctx.check_account(digest)
    moment = iso(now())
    run = {"command": "cleanup", "at": moment, "approval_text": args.approval_text if approved else None, "deleted": [], "refused": {}}
    execution.setdefault("cleanups", []).append(run)
    rids = [rid for rid in execution[RESOURCES_KEY]]
    rows, reason = [], None
    try:
        for rid in rids:
            deleted, why = cleanup_resource(ctx, rid, ctx.entries[rid], ctx.record(rid), approved)
            if deleted:
                run["deleted"].append(rid)
            elif why:
                run["refused"][rid] = why
            ctx.save()
    except StopRun:
        reason = ("a delete's answer was lost or cut off; run cleanup again to reconcile from AWS" if write_cut(ctx, rids) else
                  "the run stopped before any delete was sent; run cleanup again")
    finally:
        ctx.save()
    for rid in rids:
        rec = ctx.record(rid)
        rows.append({ID_KEY: rid, "state": rec["state"], "reason": run["refused"].get(rid) or rec.get("reason"),
                     "next_action": next_action(rec["state"], rec, execution)})
    later = [rid for rid in rids if ctx.halted.get(rid) == "in_progress"]  # a throttle or a server error: nothing was deleted, try again later
    outcome = "in_progress" if reason or later else "refused" if run["refused"] else "done"
    return emit("cleanup", outcome, rows, plan["plan_id"], digest, reason)


def main(argv=None):
    global REPLAY
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands_ = parser.add_subparsers(dest="command", required=True)
    one = commands_.add_parser("plan", help="check each resource live and write plan.json and plan.md; changes nothing")
    one.add_argument("--assessment", required=True, help="the assessment.json the assessment wrote")
    one.add_argument("--%s" % ID_KEY.replace("_", "-"), dest=ID_KEY, action="append", required=True, help="repeat for each resource")
    one.add_argument("--out", required=True, help="a new or empty folder beside the assessment output")
    two = commands_.add_parser("apply", help="apply the approved plan; resumes from execution.json")
    two.add_argument("--plan", required=True)
    two.add_argument("--approve", required=True, help="the plan's SHA-256, as plan printed it")
    words = two.add_mutually_exclusive_group(required=True)
    words.add_argument("--approval-text", help="the person's own words approving the plan")
    words.add_argument("--approval-text-file", help="a file holding the person's words, or - to read them from standard input")
    two.add_argument("--keep-snapshot-days", type=int, help="the person's retention period: cleanup may run without its own approval after it")
    two.add_argument("--wait", type=float, default=DEFAULT_WAIT_MINUTES, help="minutes to wait on AWS before exiting 3 (default %d)" % DEFAULT_WAIT_MINUTES)
    two.add_argument("--confirm-name", action="append", help="for a deletion: the resource's name as the person typed it; repeat for each")
    for parser_, options in ((one, PLAN_OPTIONS), (two, APPLY_OPTIONS)):
        for flag, settings in options:
            parser_.add_argument(flag, **dict(settings))
    three = commands_.add_parser("status", help="the recorded and the live state; changes nothing")
    three.add_argument("--plan", required=True)
    four = commands_.add_parser("cleanup", help="clean up the recovery point of a verified resource, after its own approval or the retention date")
    four.add_argument("--plan", required=True)
    four.add_argument("--approve", help="the plan's SHA-256, for the person's cleanup approval")
    words = four.add_mutually_exclusive_group()
    words.add_argument("--approval-text", help="the person's own words approving the cleanup")
    words.add_argument("--approval-text-file", help="a file holding the person's words, or - to read them from standard input")
    commands_.add_parser("guide", help="print the generated command block of the fix guide")
    for sub in (one, two, three, four):
        sub.add_argument("--profile", help="the AWS CLI profile (default: the one the plan recorded)")
        sub.add_argument("--replay", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.command == "guide":
        sys.stdout.write(guide_block())
        return 0
    def stop(number, frame):  # a shell's time limit or a closed session: save and stop as after a lost answer
        raise StopRun("signal %d" % number)
    previous = signal.signal(signal.SIGTERM, stop)
    try:
        if args.replay:
            REPLAY = Replay(read_json(args.replay, "replay evidence")[0])
        if getattr(args, "keep_snapshot_days", None) is not None:
            if not CLEANUP_BY_DATE:
                raise UsageError("this fixer's cleanup removes nothing, so --keep-snapshot-days has no use here; run apply again without it")
            if args.keep_snapshot_days < 0:
                raise UsageError("--keep-snapshot-days must be 0 or more")
        if getattr(args, "approval_text_file", None) is not None:
            args.approval_text = read_words(args.approval_text_file)
        return {"plan": cmd_plan, "apply": cmd_apply, "status": cmd_status, "cleanup": cmd_cleanup}[args.command](args)
    except UsageError as fault:
        emit(args.command, "failed", [], reason=str(fault))
        return USAGE_EXIT
    except Refused as fault:
        return emit(args.command, "refused", [], reason=str(fault))
    except Unchecked as fault:
        return emit(args.command, fault.outcome, fault.rows, fault.plan_id, fault.digest, str(fault))
    except StopRun:
        return emit(args.command, "in_progress", [], reason="stopped before any AWS change was recorded; run it again")
    except Exception as fault:  # a fault of this script: the progress record was saved; say so in the one JSON line
        traceback.print_exc()
        return emit(args.command, "failed", [], reason="unexpected error: %s: %s; run status before anything else" % (type(fault).__name__, fault))
    finally:
        signal.signal(signal.SIGTERM, previous)
        REPLAY = None
# --- end shared fix skeleton ---


# RDS log exports: the skill's definitions the skeleton reads. The change is the hosted fixer's: a DB instance gets ModifyDBInstance, and
# an Aurora cluster or a Multi-AZ DB cluster gets ModifyDBCluster, with CloudwatchLogsExportConfiguration.DisableLogTypes set to the log
# types the finding names; nothing else changes and the log groups and their data stay. It is made more safely: the finding is a saved
# Agent API answer, the database is checked live before each write (available, nothing pending, no refusal tag, the exported types still
# the finding's), each write is sent once and reconciled from AWS, and the exported types are recorded before the first write so that
# turning them back on re-enables exactly those types.
SKILL_ID, FIXER_ID = "cloudfix-agent-api/RdsDisableCloudWatchLogExport", "rds-log-exports"
RESOURCES_KEY, ID_KEY = "databases", "database_arn"
ALLOWED_READS = frozenset({("sts", "GetCallerIdentity"), ("rds", "DescribeDBInstances"), ("rds", "DescribeDBClusters")})
ALLOWED_WRITES = frozenset({("rds", "AddTagsToResource"), ("rds", "ModifyDBInstance"), ("rds", "ModifyDBCluster")})
STATES = ("planned", "tagged", "modification_submitted", "verified", "failed", "stopped")
TERMINAL_STATES = ("verified", "failed", "stopped")
ACT_NOW_STATES = ("tagged",)  # the next step needs no wait on AWS
RETRY_LATER = ("InvalidDBInstanceState", "InvalidDBInstanceStateFault", "InvalidDBClusterStateFault",
               "InvalidGlobalClusterStateFault")  # the database or its global cluster is busy: AWS made no change; try again later
MAX_FINDING_AGE = None  # turning an export off keeps every log already written; the live check decides
RECOVERY_RECORD = True  # the exported log types are saved beside execution.json before the first write
PLAN_OPTIONS = APPLY_OPTIONS = ()
RECONCILE_GRACE = datetime.timedelta(minutes=5)  # how long after a lost answer AWS may take to show the modification
CHANGE_LIMIT = datetime.timedelta(minutes=30)  # the hosted fixer's wait: after this long without converging, the person looks
KINDS = {  # what AWS calls the same thing on each kind, and how long after a lost answer no sign of the change means AWS did not accept it
    "instance": {"list": "DBInstances", "missing": "DBInstanceNotFound", "identifier": "DBInstanceIdentifier", "arn": "DBInstanceArn",
                 "resource_id": "DbiResourceId", "status": "DBInstanceStatus", "grace": RECONCILE_GRACE},  # it shows a pending disable at once
    "cluster": {"list": "DBClusters", "missing": "DBClusterNotFoundFault", "identifier": "DBClusterIdentifier", "arn": "DBClusterArn",
                "resource_id": "DbClusterResourceId", "status": "Status", "grace": CHANGE_LIMIT}}  # it can show nothing while AWS applies the change
WAIT_LIMIT = datetime.timedelta(hours=6)  # a "try again later" halt in one state for this long needs the person: failed
WAIT_GAP = datetime.timedelta(hours=1)  # two waiting answers further apart than this are two waits, not one watched wait
CLUSTER_ENGINES = ("aurora-mysql", "aurora-postgresql", "mysql", "postgres")  # Aurora and Multi-AZ DB clusters; not Neptune or DocumentDB
IAC_MANAGER_KEYS = ("managedby", "managed-by", "managed_by")  # keys compared case-insensitively, as the hosted preflight does
IAC_MANAGERS = ("terraform", "opentofu", "pulumi", "cloudformation", "cdk", "crossplane", "kubernetes", "ansible")
TAG_KEY_SHOWN, TAGS_SHOWN = 40, 5  # how much of a tag's key, and how many tags, a reason names
TAGS = [{"Key": "cloudfix-ai:fixer", "Value": FIXER_ID}, {"Key": "cloudfix-ai:originalResourceId", "Value": "<database-arn>"},
        {"Key": "cloudfix-ai:planId", "Value": "<plan-id>"}, {"Key": "cloudfix-ai:executionDate", "Value": "<execution-date>"},
        {"Key": "cloudfix-ai:disabledLogTypes", "Value": "<log-types-tag>"}]  # the hosted fixer's record: sorted, space-separated (no commas in RDS tags)
PLACEHOLDERS = (("region", "the finding's region"), ("database-arn", "the finding's instance or cluster ARN"),
                ("instance-id", "the DB instance identifier"), ("cluster-id", "the DB cluster identifier"),
                ("log-types", "the log types the finding names, as a JSON list such as `[\"error\",\"slowquery\"]` (replace the quoted placeholder whole)"),
                ("log-types-tag", "the same log types, sorted and separated by spaces, such as `error slowquery`"),
                ("plan-id", "the plan's ID (`plan_id` in `plan.json`)"), ("execution-date", "the UTC date the change starts, as YYYY-MM-DD"))
STEPS = (
    {"id": "account", "title": "Check the account", "when": "plan, apply, status", "service": "sts", "operation": "GetCallerIdentity", "params": {},
     "check": "`Account` is the account the finding is for; otherwise stop, the credentials point at another account.",
     "permission": "none (`sts:GetCallerIdentity` needs no permission)"},
    {"id": "instance", "kinds": ["instance"], "title": "Check the instance", "when": "an instance finding: plan, and apply before each write", "service": "rds",
     "operation": "DescribeDBInstances", "params": {"DBInstanceIdentifier": "<instance-id>"},
     "check": "the instance exists with `DBInstanceArn` `<database-arn>` and the `DbiResourceId` the plan recorded; it belongs to no cluster "
              "(`DBClusterIdentifier` absent: a cluster member's exports are the cluster's); `TagList` is present and holds no `cloudfix:dontFixIt` "
              "tag, whatever its value, and no tag of infrastructure code (a key starting `aws:cloudformation:` or `pulumi:`, a `terraform` key, or a "
              "`managedby`, `managed-by` or `managed_by` key naming a tool, keys in any case); `DBInstanceStatus` is `available` "
              "and `PendingModifiedValues` is empty (otherwise nothing is sent and apply checks again); `EnabledCloudwatchLogsExports` holds "
              "exactly the log types the finding names. Before each write, nothing differs from what the plan recorded. An instance that is "
              "`available`, has nothing pending and exports no log type is done: change nothing.",
     "permission": "`rds:DescribeDBInstances`", "recovery": "`DBInstanceNotFound`: the instance is gone; nothing to change."},
    {"id": "cluster", "kinds": ["cluster"], "title": "Check the cluster", "when": "a cluster finding: plan, and apply before each write", "service": "rds",
     "operation": "DescribeDBClusters", "params": {"DBClusterIdentifier": "<cluster-id>"},
     "check": "the cluster exists with `DBClusterArn` `<database-arn>` and the `DbClusterResourceId` the plan recorded; `Engine` is "
              "`aurora-mysql` or `aurora-postgresql` (Aurora) or `mysql` or `postgres` (a Multi-AZ DB cluster); `TagList` is present and holds no "
              "`cloudfix:dontFixIt` tag and no tag of infrastructure code; `Status` is `available` and `PendingModifiedValues` is empty (otherwise "
              "nothing is sent and apply checks again); `EnabledCloudwatchLogsExports` holds exactly the log types the finding names. Before "
              "each write, nothing differs from what the plan recorded. A cluster that is `available`, has nothing pending and exports no log type is "
              "done: change nothing.",
     "permission": "`rds:DescribeDBClusters`", "recovery": "`DBClusterNotFoundFault`: the cluster is gone; nothing to change."},
    {"id": "tag_database", "title": "Tag the database",
     "when": "apply, first; and again once the exports are off, if tags are missing", "service": "rds", "operation": "AddTagsToResource",
     "params": {"ResourceName": "<database-arn>", "Tags": TAGS},
     "check": "it answers without an error; the database carries the five `cloudfix-ai:*` tags, `cloudfix-ai:disabledLogTypes` naming the types "
              "this change turns off.", "permission": "`rds:AddTagsToResource`",
     "recovery": "when it is sent first, nothing on the database's exports has changed; when it is sent again at the end, the exports are "
                 "already off and only the tags are missing. Sending it again is safe either way."},
    {"id": "modify_instance", "kinds": ["instance"], "title": "Stop the instance's log exports", "when": "apply, after step {step:instance} passes again",
     "service": "rds", "operation": "ModifyDBInstance", "iam": ["rds:ModifyDBInstance", "ec2:DescribeVpcs"],
     "params": {"DBInstanceIdentifier": "<instance-id>", "CloudwatchLogsExportConfiguration": {"DisableLogTypes": "<log-types>"}},
     "check": "it answers with the `DBInstance`. AWS applies an export change at once, with no reboot. The log groups and the logs already in them stay.",
     "permission": "`rds:ModifyDBInstance`, and `ec2:DescribeVpcs`, which RDS calls with the same credentials",
     "recovery": "`InvalidDBInstanceState`: the instance is busy and nothing changed; run it again once it is `available`. A lost answer: do not "
                 "send it again; step {step:wait_instance} shows whether AWS accepted it."},
    {"id": "modify_cluster", "kinds": ["cluster"], "title": "Stop the cluster's log exports", "when": "apply, after step {step:cluster} passes again",
     "service": "rds", "operation": "ModifyDBCluster",
     "params": {"DBClusterIdentifier": "<cluster-id>", "CloudwatchLogsExportConfiguration": {"DisableLogTypes": "<log-types>"}, "ApplyImmediately": True},
     "check": "it answers with the `DBCluster`, the change pending until AWS applies it, with no reboot. `--apply-immediately`, as the hosted fixer "
              "sends it: a cluster change without it can wait for the maintenance window; step {step:cluster} refused any other pending change, so it pulls "
              "nothing else forward. The log groups and the logs already in them stay.",
     "permission": "`rds:ModifyDBCluster`",
     "recovery": "`InvalidDBClusterStateFault`: the cluster is busy and nothing changed; run it again once it is `available`. A lost answer: do not "
                 "send it again; step {step:wait_cluster} shows whether AWS accepted it."},
    {"id": "wait_instance", "kinds": ["instance"], "title": "Wait for the instance's exports to stop", "when": "an instance finding: apply, every 15 seconds",
     "service": "rds", "operation": "DescribeDBInstances", "params": {"DBInstanceIdentifier": "<instance-id>"},
     "check": "wait until `DBInstanceStatus` is `available`, `EnabledCloudwatchLogsExports` holds none of the disabled types and "
              "`PendingModifiedValues` shows no `PendingCloudwatchLogsExports`. After a lost answer, no change and nothing pending after 5 "
              "minutes means AWS did not accept it: run status, then plan again.",
     "permission": "`rds:DescribeDBInstances`"},
    {"id": "wait_cluster", "kinds": ["cluster"], "title": "Wait for the cluster's exports to stop", "when": "a cluster finding: apply, every 15 seconds",
     "service": "rds", "operation": "DescribeDBClusters", "params": {"DBClusterIdentifier": "<cluster-id>"},
     "check": "wait until `Status` is `available`, `EnabledCloudwatchLogsExports` holds none of the disabled types and `PendingModifiedValues` "
              "shows no `PendingCloudwatchLogsExports`. After a lost answer, no change and nothing pending after 30 minutes (a cluster can show "
              "nothing while AWS applies it) means AWS did not accept it: run status, then plan again.",
     "permission": "`rds:DescribeDBClusters`"},
)
RECOVERY = {
    "planned": ("Approved, nothing sent yet; or AWS refused the first write, so nothing changed; unless a run ended while the tags were being "
                "sent: then the database may carry the `cloudfix-ai:*` tags, its exports unchanged.", "Run `apply` again."),
    "tagged": ("The database carries the `cloudfix-ai:*` tags, `cloudfix-ai:disabledLogTypes` included (if the answer to the tag write was lost, "
               "it may carry none of them); its exports are unchanged, unless a run ended while the change was being sent: then it may have reached AWS.",
               "Run `apply` again: it checks the database and stops the exports. A change that may have reached AWS is reconciled from AWS, not sent again."),
    "modification_submitted": ("The change that stops the exports was sent.", "Run `apply` again: it waits until the database is available with the "
                               "exports off. If after 30 minutes AWS shows them still on with nothing changing, the record is `failed`: plan again."),
    "verified": ("The database no longer exports the disabled log types. The log groups and their logs stay. The recovery point is the list of "
                 "disabled types, in the recovery record and in the database's `cloudfix-ai:disabledLogTypes` tag. A database whose exports "
                 "were already off when apply ran (`already_at_target`) has nothing to turn back on.",
                 "Nothing to clean up. To turn the same exports back on, run the recovery record's `restore` command: `aws rds modify-db-instance "
                 "--db-instance-identifier <instance-id>` (or `modify-db-cluster --db-cluster-identifier <cluster-id>`) "
                 "`--cloudwatch-logs-export-configuration '{\"EnableLogTypes\":[...]}' --region <region>` (a cluster also with `--apply-immediately`), with the recorded types."),
    "failed": ("A lost answer with no sign of the change after 5 minutes (30 for a cluster); a change AWS answered that did not take (after 30 "
               "minutes the database is available, still exporting all of the types, with nothing pending); the database is gone or was created again "
               "while the change was out; or the exports came back on after being off. Read `reason`.", "Run `status`, then plan again. Nothing is sent again from this record."),
    "stopped": ("The database changed since the plan (another export set, a refusal tag, or it is gone or was created again under the same "
                "name), or the plan expired before the export change was sent for it (only the tags may have been), so nothing more was sent.",
                "Run `status`, then assess and plan again."),
}
CLEANUP_BY_DATE = False  # `cleanup` removes nothing, so a retention date has no use
CLEANUP_NOTE = ("The recovery point is the list of exported log types, saved in the recovery record beside `execution.json`; there is nothing to "
                "delete, so `cleanup` changes nothing. The log groups are never deleted.")


def kind_and_name(arn):
    """('instance' | 'cluster', identifier) from an RDS ARN, or (None, None)."""
    match = re.fullmatch(r"arn:aws[\w-]*:rds:[\w-]+:\d{12}:(db|cluster):([A-Za-z][\w-]*)", str(arn or ""))
    return ({"db": "instance", "cluster": "cluster"}[match.group(1)], match.group(2)) if match else (None, None)


def tags_of(item):
    tags = item.get("TagList")
    return {tag.get("Key"): tag.get("Value") for tag in tags if isinstance(tag, dict)} if isinstance(tags, list) else {}


def tag_name(key):
    """A tag's key as a reason names it, quoted and cut. Never its value: anyone who may tag the database writes both, and an agent reads the reason."""
    key = str(key)
    return json.dumps(key[:TAG_KEY_SHOWN]) + ("..." if len(key) > TAG_KEY_SHOWN else "")


def first_tags(names, separator):
    more = len(names) - TAGS_SHOWN
    return separator.join(names[:TAGS_SHOWN]) + (" and %d more" % more if more > 0 else "")


def iac_signals(tags):
    """The tags that show a database is managed by infrastructure code; its code, not this fixer, should change it."""
    signals = []
    for key, value in sorted(tags.items()):
        lower, tools = str(key).lower(), [name for name in IAC_MANAGERS if name in str(value or "").lower()]
        if lower.startswith("aws:cloudformation:"):
            signals.append("tag %s (CloudFormation)" % tag_name(key))
        elif lower.startswith("pulumi:"):
            signals.append("tag %s (Pulumi)" % tag_name(key))
        elif lower in IAC_MANAGER_KEYS and tools:
            signals.append("tag %s naming %s (managed by code)" % (tag_name(key), tools[0]))
        elif lower == "terraform":
            signals.append("tag %s (Terraform)" % tag_name(key))
    return signals


def exports(live):
    """The exported log types. AWS omits the field when none is exported, and while the exports are being configured."""
    value = live.get("EnabledCloudwatchLogsExports")
    return sorted(str(kind) for kind in value) if isinstance(value, list) else []


def pending(live):
    value = live.get("PendingModifiedValues")
    return value if isinstance(value, dict) else {}


def pending_exports(live):
    value = pending(live).get("PendingCloudwatchLogsExports")
    return value if isinstance(value, dict) else {}


def exporting_again(live, types):
    """Which of `types`, sorted, AWS shows exported, or about to be."""
    return sorted(set(types) & (set(exports(live)) | set(pending_exports(live).get("LogTypesToEnable") or [])))


def on_again(rec, types):
    return "the exports were off at %s, but AWS now shows %s exported, or about to be, again" % (rec["converged_at"], ", ".join(types))


def status_of(live, kind):
    return live.get(KINDS[kind]["status"])


def current_of(live, kind):
    return {"arn": live.get(KINDS[kind]["arn"]), "resource_id": live.get(KINDS[kind]["resource_id"]), "engine": live.get("Engine"),
            "engine_version": live.get("EngineVersion"), "status": status_of(live, kind), "cluster": live.get("DBClusterIdentifier") if kind == "instance" else None,
            "exports": exports(live), "pending": pending(live), "tags": tags_of(live)}


def converged(live, kind, types):
    return status_of(live, kind) == "available" and not set(types) & set(exports(live)) and not pending_exports(live)


def read_database(ctx, rid, kind, wait=False):
    """(database, None), (None, None) when AWS says it does not exist, or (None, error) when the read failed."""
    step_id, missing = ("wait_" if wait else "") + kind, KINDS[kind]["missing"]
    record = ctx.call(step_id, rid)
    if "error" in record:
        return (None, None) if record["error"]["code"] == missing else (None, "%s: %s" % (record["error"]["code"], record["error"]["message"]))
    items = record["output"].get(KINDS[kind]["list"])
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):  # never read as "gone": only the not-found error says that
        return None, "EmptyAnswer: %s answered without the %s and without %s" % (step(step_id)["operation"], kind, missing)
    return items[0], None


def other_database(live, entry):
    """Why the live record is not the database of the finding, or of the plan once it recorded one (gone, another ARN, or the same name
    created again), or None."""
    kind, planned = entry["kind"], entry.get("current")
    if live is None:
        return "the %s no longer exists" % kind
    arn, resource_id = live.get(KINDS[kind]["arn"]), live.get(KINDS[kind]["resource_id"])
    if arn != entry[ID_KEY]:
        return "the %s's ARN is %s, not %s" % (kind, arn, entry[ID_KEY])
    if planned and resource_id != planned["resource_id"]:
        return "its resource ID is %s, not the planned %s: it was deleted and created again" % (resource_id, planned["resource_id"])
    return None


def identity_refusal(live, entry):
    """Why the live record is not the database the finding names, or one this fixer may never change; None when it is. A refusal here is
    final: plan again. The account was checked once, before."""
    kind = entry["kind"]
    other = other_database(live, entry)
    if other:
        return other
    if not live.get(KINDS[kind]["resource_id"]):
        return ("AWS's answer names no %s, so a database deleted and created again under the same name could not be told apart; update the "
                "AWS CLI and plan again" % KINDS[kind]["resource_id"])
    if not isinstance(live.get("TagList"), list):
        return ("AWS's answer names no TagList, so whether the %s carries cloudfix:dontFixIt or a tag of infrastructure code is unknown; update "
                "the AWS CLI and plan again" % kind)
    for field, kinds in (("EnabledCloudwatchLogsExports", (list,)), ("PendingModifiedValues", (dict,))):
        if live.get(field) is not None and not isinstance(live.get(field), kinds):
            return "AWS's answer gives %s as %s, which this fixer cannot read" % (field, json.dumps(live.get(field))[:80])
    if kind == "instance" and live.get("DBClusterIdentifier"):
        return "the instance belongs to cluster %s; a cluster member's log exports are the cluster's" % live["DBClusterIdentifier"]
    if kind == "cluster" and live.get("Engine") not in CLUSTER_ENGINES:
        return "the cluster's engine is %s, not Aurora MySQL or PostgreSQL or a Multi-AZ DB cluster" % live.get("Engine")
    tags = tags_of(live)
    if any(str(key).lower() == "cloudfix:dontfixit" for key in tags):  # any case and value; the hosted preflight: this exact key, not empty
        return "the %s carries the cloudfix:dontFixIt tag" % kind
    signals = iac_signals(tags)
    if signals:
        return "the %s is managed by infrastructure code (%s); change it in that code" % (kind, first_tags(signals, "; "))
    return None


def busy_refusal(live, kind):
    """Why the database cannot be changed now (busy, or another change pending); None when it can. Nothing changed, so apply tries again.
    Only a database that is not busy is done when it exports nothing: AWS also omits the exports while it configures them."""
    if status_of(live, kind) != "available":
        return "the %s is %s, not available" % (kind, status_of(live, kind))
    if pending(live):
        return "the %s has a pending modification (%s)" % (kind, ", ".join(sorted(pending(live))))
    return None


def exports_refusal(live, entry):
    if exports(live) != entry["log_types"]:
        return "the %s exports %s, not the finding's %s; run the assessment again" % (
            entry["kind"], ", ".join(exports(live)) or "nothing", ", ".join(entry["log_types"]))
    return None


def target_refusal(finding, kind, name):
    parameters = (finding.get("recommendation") or {}).get("parameters") or {}
    keys = [names["identifier"] for names in KINDS.values() if names["identifier"] in parameters]
    if len(keys) != 1:
        return "the finding names %s; it must name one of DBInstanceIdentifier and DBClusterIdentifier" % (" and ".join(keys) or "neither")
    field = KINDS[kind]["identifier"]
    if keys[0] != field:
        return "the finding names a %s for the %s ARN %s" % (keys[0], kind, finding["resource"]["id"])
    if parameters.get(field) != name:
        return "the finding's %s %s is not the %s of its resource" % (field, parameters.get(field), kind)
    types = (parameters.get("CloudwatchLogsExportConfiguration") or {}).get("DisableLogTypes")
    if not (isinstance(types, list) and types):
        return "the finding names no log types to disable (CloudwatchLogsExportConfiguration.DisableLogTypes is %s)" % json.dumps(types)
    bad = [item for item in types if not (isinstance(item, str) and re.fullmatch(r"[a-z][a-z0-9.-]{0,63}", item))]
    if bad:
        return "the finding names a log type that is not a log type name (%s)" % json.dumps(bad)[:120]
    if len(set(types)) != len(types):
        return "the finding names a log type twice (%s)" % ", ".join(types)
    return None


def resource_values(entry, rec):
    return {"database-arn": entry[ID_KEY], "%s-id" % entry.get("kind"): entry.get("name"),
            "log-types": entry.get("log_types"), "log-types-tag": " ".join(entry.get("log_types") or []) or None}


def plan_resource(ctx, finding, rid):
    """The live check at plan time: reads only."""
    kind, name = kind_and_name(rid)
    entry = {"kind": kind, "variant": kind, "name": name, "estimate": finding.get("costs"), "current": None, "log_types": []}
    if kind is None:
        return dict(entry, refusal="%s is not an RDS instance or cluster ARN" % rid)
    why = target_refusal(finding, kind, name)
    if why:
        return dict(entry, refusal=why)
    entry["log_types"] = sorted(finding["recommendation"]["parameters"]["CloudwatchLogsExportConfiguration"]["DisableLogTypes"])
    ctx.entries[rid].update(entry)  # what the live check's reads need: the identifier
    live, error = read_database(ctx, rid, kind)
    if error:
        return dict(entry, **unread("the %s" % kind, error))
    if live is not None:
        entry["current"] = current_of(live, kind)
    why = identity_refusal(live, ctx.entries[rid])
    if why:
        return dict(entry, refusal=why)
    busy = busy_refusal(live, kind)
    if busy:
        return dict(entry, refusal=busy + "; plan again once it is available with nothing pending")
    if not exports(live):
        return dict(entry, done=True)
    return dict(entry, refusal=exports_refusal(live, entry))


def describe_resource(entry, plan):
    rid, current, kind = entry[ID_KEY], entry.get("current") or {}, entry.get("kind")
    if entry.get("refusal"):
        return "%s is not changed: %s. The finding's recommendation stays a proposal for it." % (rid, entry["refusal"])
    if entry.get("done"):
        return "%s exports no logs to CloudWatch Logs any more; nothing to change." % rid
    costs = entry.get("estimate") or {}
    saving = ("an estimated saving of $%.2f a year (%s)" % (costs["annual_savings"], str(costs.get("basis", "")).replace("_", " "))
              if isinstance(costs.get("annual_savings"), (int, float)) else "no saving estimate in the finding")
    group = "/aws/rds/%s/%s/<log type>" % (kind, entry["name"])
    return ("%s (%s %s, %s DB %s) stops exporting %s to CloudWatch Logs, for %s. AWS applies the change at once, with no reboot and no "
            "downtime. The log groups (`%s`) and the logs already in them stay; only new logs stop. The exported types are recorded as the "
            "recovery point before anything changes, so the same exports can be turned back on. Nothing changes until you say yes." % (
                rid, current.get("engine"), current.get("engine_version"), "Aurora" if str(current.get("engine", "")).startswith("aurora-") else
                "Multi-AZ" if kind == "cluster" else "RDS", kind, ", ".join("`%s`" % item for item in entry["log_types"]), saving, group))


def status_resource(ctx, rid, entry, rec):
    """The live database, from AWS now. Reads only. A verified database stays done only while AWS agrees."""
    kind = entry["kind"]
    live, error = read_database(ctx, rid, kind)
    now_shown = None if live is None else {"status": status_of(live, kind), "resource_id": live.get(KINDS[kind]["resource_id"]),
                                           "exports": exports(live), "pending_exports": pending_exports(live)}
    row = {"live": {"error": error} if error else now_shown}
    if rec.get("state") != "verified":
        other = None if error else other_database(live, entry)
        if not other:
            operation = (rec.get("sending") or {}).get("operation")
            if operation == step("modify_" + kind)["operation"]:  # a run killed (or still running) while the change was out
                row["reason"] = ("a run ended, or is still running, while %s was being sent: the change may have reached AWS; run apply again: it "
                                 "reconciles from AWS and does not send the change again" % operation)
            elif operation:  # the tag write, before the change or after it
                row["reason"] = ("a run ended, or is still running, while %s was being sent: the database may carry the cloudfix-ai tags; run apply "
                                 "again: it checks them once the exports are off" % operation)
            landed = rec.get("state") == "failed" and not error and converged(live, kind, entry["log_types"])  # `failed` is reached only after the change was sent
            if landed:
                row["reason"] = "%s; AWS now: the %s is available and the exports are off" % (rec.get("reason") or rec["state"], kind)
                row["next_action"] = "nothing: AWS now shows the exports off; restore_command turns the same exports back on"
            # converged_at: the exports went off, though the final tag write has not completed
            back_on = exporting_again(live, entry["log_types"]) if rec.get("converged_at") and not error else []
            if back_on and rec["state"] not in TERMINAL_STATES:  # the recorded reason says they are off; the next apply records `failed`
                row["reason"] = "%s; run apply again: it records this and sends nothing more" % on_again(rec, back_on)
                row["next_action"] = "run apply again"
            if landed or rec.get("converged_at") and not back_on:
                row["restore_command"] = restore_command(entry, ctx.region, ctx.profile)
            return row
        if rec.get("state") in TERMINAL_STATES:  # the recorded reason stays; AWS's view is added
            row["reason"] = "%s; AWS now: %s" % (rec.get("reason") or rec["state"], other)
        elif rec.get("state"):  # the next apply records it as stopped or failed and sends nothing; status only says so
            row["reason"] = "%s; run apply again: it records this and sends nothing more" % other
        else:  # nothing approved yet
            row["reason"] = "%s; plan again; do not ask for approval of this plan" % other
            row["next_action"] = "plan again; do not ask for approval of this plan"
        return row
    verified_id = (rec.get("final") or {}).get("resource_id")
    if error:
        row["unconfirmed"] = unreadable("the live %s" % kind, error, "rds:%s" % step(kind)["operation"])
    elif live is None:
        row["unconfirmed"] = ["failed", "AWS shows the verified %s no longer exists" % kind]
        return row
    elif now_shown["resource_id"] != verified_id:
        row["unconfirmed"] = ["failed", "AWS shows another %s under this name (resource ID %s, verified %s)" % (kind, now_shown["resource_id"], verified_id)]
        return row
    elif now_shown["status"] != "available":
        row["unconfirmed"] = ["in_progress", "the %s is %s; whether its exports are still off shows once it is available" % (kind, now_shown["status"])]
    else:
        back_on = exporting_again(live, entry["log_types"])
        if back_on:
            row["unconfirmed"] = ["failed", "AWS now shows the %s exporting, or about to export, %s again" % (kind, ", ".join(back_on))]
    if not rec.get("already_at_target"):  # only exports this fixer turned off are offered back
        row["restore_command"] = restore_command(entry, ctx.region, ctx.profile)
    return row


def unreadable(what, error, permission):
    """status_resource's `unconfirmed` for a read that failed. AWS was not asked, so it shows nothing different: the next action is the
    read, never a report of drift."""
    code, why = error.split(":", 1)[0], "%s could not be read: %s" % (what, error)
    if retry_later(code):
        return ["in_progress", why]
    return ["failed", why, "grant %s, then run status again" % permission if code in DENIED_CODES else
            "read the reason AWS gave, then run status again; nothing is known to have changed in AWS"]


def cleanup_resource(ctx, rid, entry, rec, approved):
    """The recovery point is the recorded list of log types: nothing to delete."""
    return False, None


def next_action(state, rec, execution, halted=None):
    if state == "refused":
        return ("nothing is sent for this database from this plan; if the reason says to plan or run the assessment again, do that; "
                "otherwise the finding stays a proposal")
    if state == "done":
        return "nothing: it no longer exports any log type"
    if state in ("planned", "not_started") and not execution and not halted:
        return "show plan.md and ask; on a yes, run apply with the plan's SHA-256 and the person's words"
    if state in ("failed", "stopped"):
        return "run status, then plan again; nothing more is sent from this plan"
    if state == "verified" and rec.get("already_at_target"):
        return "nothing: the exports were already off when apply ran; this fixer turned nothing off, so there is nothing to turn back on"
    if state == "verified":
        return "nothing: the exports are off and the log groups stay; the recovery record's restore command turns the same exports back on"
    if halted == "refused":
        return "grant the permission AWS named, then run apply again"
    if halted == "failed":
        return "read the reason AWS gave, then run apply again; it checks the database before sending anything"
    return "run apply again later" if halted else "run apply again"


def differences(planned, live):
    """The recorded fields of the database that differ between the plan and now. This run's own tags are no change."""
    planned, live = without_own_tags(planned), without_own_tags(live)
    return [tag_differences(planned[key], live[key]) if key == "tags" else "%s %s, planned %s" % (key, json.dumps(live.get(key)), json.dumps(planned[key]))
            for key in planned if planned[key] != live.get(key)]


def tag_differences(planned, live):
    changes = (("added", live.keys() - planned.keys()), ("removed", planned.keys() - live.keys()),
               ("changed", {key for key in planned.keys() & live.keys() if planned[key] != live[key]}))
    return "; ".join("tags %s: %s" % (change, first_tags([tag_name(key) for key in sorted(keys)], ", ")) for change, keys in changes if keys)


def without_own_tags(current):
    return dict(current, tags={key: value for key, value in (current.get("tags") or {}).items() if not key.startswith("cloudfix-ai:")})


def since(rec, moment=None):
    return now() - parse_time(moment or rec["history"][-1]["at"])


def restore_command(entry, region, profile=None):
    """The change's own command with the same log types enabled, as the hosted rollback document sends it. With the AWS CLI profile the
    plan or this command used, when there was one."""
    modify = step("modify_" + entry["kind"])
    params = dict(modify["params"], CloudwatchLogsExportConfiguration={"EnableLogTypes": "<log-types>"})
    command = render(dict(modify, params=params), dict(resource_values(entry, {}), region=region))
    return command + (" --profile %s" % shell_word(profile) if profile else "")


def check_before_write(ctx, rid, entry, rec):
    """The live check again, just before each write: the live database, or None when it was stopped, is waiting, or found already done."""
    kind = entry["kind"]
    live, error = read_database(ctx, rid, kind)
    if error:
        ctx.read_failed(rid, "the %s" % kind, error)
        return None
    refusal = identity_refusal(live, entry)
    if refusal:
        ctx.move(rid, "stopped", "the %s changed since the plan: %s; plan again" % (kind, refusal))
        return None
    busy = busy_refusal(live, kind)
    if busy:  # the change was not sent (the tags may have been): apply polls again within --wait, bounded by WAIT_LIMIT from the first busy answer
        rec["reason"], rec["busy"] = "%s, so the export change was not sent; apply checks again" % busy, True
        return None
    if not exports(live):
        tagged = rec.get("state") == "tagged" and any(str(key).startswith("cloudfix-ai:") for key in tags_of(live))  # a lost tag answer may have added none
        ctx.move(rid, "verified", "the exports were already off; this run did not change them%s" % (
            " (its cloudfix-ai tags, written before that, stay on the database)" if tagged else ""),
                 already_at_target=True, final=current_of(live, kind))
        return None
    refusal = exports_refusal(live, entry) or "; ".join(differences(entry["current"], current_of(live, kind)))
    if refusal:
        ctx.move(rid, "stopped", "the %s changed since the plan: %s; plan again" % (kind, refusal))
        return None
    return live


def handle_planned(ctx, rid, entry, rec):
    live = check_before_write(ctx, rid, entry, rec)
    if live is None:
        return
    if not ctx.keep_recovery(rid, {"kind": entry["kind"], "identifier": entry["name"], "database_arn": rid, "exported_log_types": exports(live),
                                   "disabled_log_types": entry["log_types"], "restore": restore_command(entry, ctx.region, ctx.profile)}):
        return
    if ctx.write(rid, "tag_database", "tagged") is None:
        return
    ctx.move(rid, "tagged")


def disable_pending(live, types):
    return bool(set(types) & set(pending_exports(live).get("LogTypesToDisable") or []))


def expired_after_tagging(ctx, rid, rec):
    """Whether the plan expired before the export change was sent; the database is then stopped. The tag is not the change: the change goes
    out only within the plan's 24 hours. write() does not ask this once the tag write was sent."""
    if now() <= parse_time(ctx.plan["expires_at"]):
        return False
    tags = ("the cloudfix-ai tags may have been added (their answer was lost)" if rec.get("tag_answer_lost") else
            "only the cloudfix-ai tags were added")
    ctx.move(rid, "stopped", "the plan expired at %s before the export change was sent: %s; this run did not change the exports; plan again" % (
        ctx.plan["expires_at"], tags))
    return True


def handle_tagged(ctx, rid, entry, rec):
    if rec.pop("answer_lost", None):  # a lost tag answer needs no reconciling: the tags are checked again once the exports are off
        rec["tag_answer_lost"] = True  # kept: the run that finds the plan expired can be a later one
    if expired_after_tagging(ctx, rid, rec):
        return
    live = check_before_write(ctx, rid, entry, rec)
    if live is None or expired_after_tagging(ctx, rid, rec):  # asked again: the read takes time
        return
    if ctx.write(rid, "modify_" + entry["kind"], "modification_submitted") is None:
        return
    ctx.move(rid, "modification_submitted")


def handle_modification_submitted(ctx, rid, entry, rec):
    kind, types = entry["kind"], entry["log_types"]
    live, error = read_database(ctx, rid, kind, wait=True)
    if error:
        return ctx.read_failed(rid, "the %s" % kind, error)
    other = other_database(live, entry)
    if other:
        return ctx.move(rid, "failed", other if live is None else "%s while the change was out; nothing more is sent" % other)
    if not converged(live, kind, types):
        back_on = exporting_again(live, types)
        if rec.get("converged_at") and back_on:  # off once (a later tag write did not complete), on again now: someone turned them back on
            return ctx.move(rid, "failed", "%s; run status, then assess and plan again" % on_again(rec, back_on))
        accepted = disable_pending(live, types) or status_of(live, kind) != "available" or not set(types) <= set(exports(live))
        # a lost final tag write is never read as a lost change: it is sent after `converged_at`, so here no type is back on and `accepted` is true
        lost, grace = rec.get("answer_lost"), KINDS[kind]["grace"]
        if lost and not accepted and since(rec, lost["at"]) >= grace:  # an answered change is never "nothing changed": the wait decides
            return ctx.move(rid, "failed", "the answer to the export change was lost and AWS shows no sign of it after %d minutes; run status "
                            "before planning again" % (grace.total_seconds() // 60))
        if since(rec) >= CHANGE_LIMIT:
            if not accepted and not pending(live):
                return ctx.move(rid, "failed", "after 30 minutes AWS shows the %s available, exporting %s, with nothing changing: the change did not "
                                "take; this plan sends nothing more; run status, then plan again" % (kind, ", ".join(exports(live))))
            # stuck in another state: say so instead of asking for one more run forever
            return ctx.halt(rid, "after 30 minutes the %s is %s and exports %s; check it in AWS, then run apply again" % (
                kind, status_of(live, kind), ", ".join(exports(live)) or "nothing"), False)
        if lost and not accepted:
            rec["reason"] = ("the answer to %s was lost at %s and AWS showed no sign of the change when apply last checked, so it is not known "
                             "whether AWS accepted it; run apply again: no sign of it from %s on means AWS did not accept it" % (
                                 lost["operation"], lost["at"], iso(parse_time(lost["at"]) + grace)))
        return
    rec.setdefault("converged_at", iso(now()))
    wanted = {tag["Key"]: tag["Value"] for tag in fill(TAGS, ctx.values(rid))}
    missing = any(tags_of(live).get(key) != value for key, value in wanted.items() if key != "cloudfix-ai:executionDate")
    refused = identity_refusal(live, entry)  # a refusal tag added after the change: the change stands, but nothing more is written
    if missing and not refused:
        if ctx.write(rid, "tag_database", "modification_submitted") is None:
            return ctx.halt(rid, "the exports are off; only the cloudfix-ai tags are missing: %s" % rec["reason"], False, ctx.halted[rid])
    rec.pop("answer_lost", None)
    ctx.move(rid, "verified", "the exports are off; the missing cloudfix-ai tags were not written: %s" % refused if missing and refused else None,
             final=current_of(live, kind))


def bounded(handler):
    """A halt that says "try again later" becomes failed after WAIT_LIMIT in one state: a database that stays busy needs the person, not one
    more run forever."""
    def run(ctx, rid, entry, rec):
        handler(ctx, rid, entry, rec)
        waiting = (ctx.halted.get(rid) == "in_progress" or rec.pop("busy", False)) and rec.get("state") not in TERMINAL_STATES
        if not waiting:
            for field in ("waiting_since", "waiting_last", "waiting_state"):
                rec.pop(field, None)
            return
        # a wait that began in an earlier state (a lost answer moves on without ending it), or that no one watched in between: a new wait; so is
        # one with no `waiting_last`, which a run stopped between these fields leaves
        if rec.get("waiting_state") != rec["state"] or not rec.get("waiting_last") or since(rec, rec["waiting_last"]) > WAIT_GAP:
            rec.pop("waiting_since", None)
        rec["waiting_state"] = rec["state"]
        rec.setdefault("waiting_since", iso(now()))  # the first "try again later" answer in a row, not the time the state began
        rec["waiting_last"] = iso(now())
        if since(rec, rec["waiting_since"]) >= WAIT_LIMIT:
            return ctx.halt(rid, "%s; after %d hours waiting in %s, check it in AWS, then run apply again" % (
                rec.get("reason"), WAIT_LIMIT.total_seconds() // 3600, rec["state"]), False)
        ctx.save()
    return run


HANDLERS = {state: bounded(handler) for state, handler in
            {"planned": handle_planned, "tagged": handle_tagged, "modification_submitted": handle_modification_submitted}.items()}

if __name__ == "__main__":
    sys.exit(main())
