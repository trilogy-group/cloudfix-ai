#!/usr/bin/env python3
"""Turn on compression for the CloudFront distributions an assessment recommended, only after the person approves the plan they were shown.
Standard library only; AWS calls go through the AWS CLI v2. The commands are the ones in ../references/fix-guide.md.
Commands: plan (no change), apply (the approved plan), status (no change), cleanup (the saved configurations), guide.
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


# CloudFront compression: the skill's definitions the skeleton reads. The change is the hosted CloudFront compression fixer's (Compress on
# every cache behaviour; Managed-CachingOptimizedForUncompressedObjects swapped for Managed-CachingOptimized; gzip and brotli turned on in
# a custom cache policy; legacy cache settings with every TTL above 0 moved to a cache policy made from them; tags), made more safely: a
# legacy behaviour that already compresses left as it is, a
# wider live check, the configurations saved before the first write, each write sent once with the ETag read before it (IfMatch), and a
# lost answer reconciled from AWS.
SKILL_ID, FIXER_ID = "co-cloudfront-compression", "cloudfront-compression"
RESOURCES_KEY, ID_KEY = "distributions", "distribution_id"
ALLOWED_READS = frozenset({("sts", "GetCallerIdentity"), ("cloudfront", "GetDistributionConfig"), ("cloudfront", "ListTagsForResource"),
                           ("cloudfront", "ListCachePolicies"), ("cloudfront", "GetCachePolicyConfig"),
                           ("cloudfront", "ListDistributionsByCachePolicyId")})
ALLOWED_WRITES = frozenset({("cloudfront", "CreateCachePolicy"), ("cloudfront", "UpdateCachePolicy"), ("cloudfront", "UpdateDistribution"),
                            ("cloudfront", "TagResource")})
STATES = ("planned", "changing", "distribution_sent", "distribution_updated", "verified", "failed", "stopped")
TERMINAL_STATES = ("verified", "failed", "stopped")
ACT_NOW_STATES = ("changing", "distribution_updated")  # the next step needs no wait on AWS
RETRY_LATER = ("Throttling", "ThrottlingException", "RequestLimitExceeded", "EmptyAnswer")  # AWS made no change, or an answer lacked what was read (EmptyAnswer): try again later
MAX_FINDING_AGE = None  # the live check decides
RECOVERY_RECORD = True  # the configurations each write replaces are saved beside execution.json before the first write
PLAN_OPTIONS = ()
APPLY_OPTIONS = (("--confirm-shared-policy", {"action": "store_true", "help": "the person agreed that a cache policy other distributions "
                                                                               "also use gets gzip and brotli"}),)
RECONCILE_GRACE = datetime.timedelta(minutes=5)  # how long after a lost answer AWS may take to show the write
DEFAULT_PATH = "Default (*)"
OPTIMIZED, UNCOMPRESSED, DISABLED = "Managed-CachingOptimized", "Managed-CachingOptimizedForUncompressedObjects", "Managed-CachingDisabled"
POLICY_PREFIX = "cloudfix-cache-policy-"  # the hosted fixer's name for a policy made from legacy settings: prefix, their hash, -number
IF_MATCH_FAILED = ("PreconditionFailed", "InvalidIfMatchVersion")  # the ETag sent is no longer the resource's: it changed since it was read
TTL_KEYS = ("MinTTL", "MaxTTL", "DefaultTTL")
IAC_MANAGER_KEYS = ("managedby", "managed-by", "managed_by")
IAC_MANAGERS = ("terraform", "opentofu", "pulumi", "cloudformation", "cdk", "crossplane", "ansible")
TAGS = [{"Key": "cloudfix-ai:fixer", "Value": FIXER_ID}, {"Key": "cloudfix-ai:originalResourceId", "Value": "<distribution-id>"},
        {"Key": "cloudfix-ai:planId", "Value": "<plan-id>"}, {"Key": "cloudfix-ai:executionDate", "Value": "<execution-date>"}]
MAX_TAGS = 50  # CloudFront's limit of tags on one distribution
PLACEHOLDERS = (("region", "`us-east-1`, the Region CloudFront's API is called in"), ("distribution-id", "the distribution"),
                ("arn", "the distribution's ARN, `arn:aws:cloudfront::` then the account ID, `:distribution/` and the distribution ID"),
                ("etag", "the distribution's `ETag` that step 2 returns"), ("cache-policy-id", "a cache policy's `Id`"),
                ("cache-policy-etag", "that cache policy's `ETag` that step 5 returns"),
                ("cache-policy-config", "a cache policy's configuration as JSON, or `file://` and a file holding it (`config` of a `policy_creates` "
                                        "item, or `target` of a `policy_updates` item, in `plan.json`)"),
                ("distribution-config", "the distribution's new configuration as JSON, or `file://` and a file holding it (`target` in `plan.json`, "
                                        "with each created policy's `Id` in place of its name)"),
                ("plan-id", "the plan's ID (`plan_id` in `plan.json`)"), ("execution-date", "the UTC date the change starts, as YYYY-MM-DD"))
STEPS = (
    {"id": "account", "title": "Check the account", "when": "plan, apply, status, cleanup", "service": "sts", "operation": "GetCallerIdentity", "params": {},
     "check": "`Account` is the account the finding is for; otherwise stop, the credentials point at another account.",
     "permission": "none (`sts:GetCallerIdentity` needs no permission)"},
    {"id": "distribution", "title": "Check the distribution", "when": "plan, apply before the first write and before step 10, status, cleanup",
     "service": "cloudfront", "operation": "GetDistributionConfig", "params": {"Id": "<distribution-id>"},
     "check": "note the `ETag` and each cache behaviour (`DefaultCacheBehavior`, then each of `CacheBehaviors.Items`): its `Compress`, and its "
              "`CachePolicyId` or, without one, its legacy `ForwardedValues` and TTLs. Before the first write the configuration is the one the "
              "plan recorded (`current` in `plan.json`), and so is the `ETag` (`etag`), unless at least one cache policy the plan changes "
              "already has gzip and brotli (step 5): another distribution of the plan that shares it changed it, and the fixer takes that "
              "update as the reason for a new `ETag` and updates the other policies as planned. Otherwise the distribution changed: stop "
              "and plan again. When every behaviour "
              "already compresses and steps 8 to 10 have nothing to do, the distribution is done: change nothing.",
     "permission": "`cloudfront:GetDistributionConfig`", "recovery": "`NoSuchDistribution`: the distribution is gone; nothing to change."},
    {"id": "tags", "title": "Check the distribution's tags", "when": "plan, apply before the first write and before step 12",
     "service": "cloudfront", "operation": "ListTagsForResource", "params": {"Resource": "<arn>"},
     "check": "no `cloudfix:dontFixIt` tag, whatever its value, and no sign of infrastructure code (see *Refusals*); with the four "
              "`cloudfix-ai:*` tags of step 12 the distribution has at most 50 tags, CloudFront's limit; otherwise stop. An "
              "answer without `Tags.Items` (an untagged distribution answers `{\"Tags\": {\"Items\": []}}`) is no answer: stop, and read it again later.",
     "permission": "`cloudfront:ListTagsForResource`"},
    {"id": "managed_policies", "title": "Find the managed cache policies", "when": "plan, when a cache behaviour has a `CachePolicyId`",
     "service": "cloudfront", "operation": "ListCachePolicies", "params": {"Type": "managed"},
     "check": "find `Managed-CachingOptimized` and `Managed-CachingOptimizedForUncompressedObjects` by `Name` and note their `Id`s. A behaviour on "
              "`Managed-CachingOptimizedForUncompressedObjects` moves to `Managed-CachingOptimized`. A behaviour on another managed policy keeps it "
              "when that policy has `EnableAcceptEncodingGzip` and `EnableAcceptEncodingBrotli`; otherwise stop, since only AWS can change a "
              "managed policy. `Managed-CachingDisabled`, or a `NextMarker` (a second page), stops the plan too.",
     "permission": "`cloudfront:ListCachePolicies`"},
    {"id": "policy", "title": "Read a custom cache policy",
     "when": "plan, for each custom cache policy a behaviour uses; apply, before step 9, and when step 2 finds a moved `ETag`",
     "service": "cloudfront", "operation": "GetCachePolicyConfig", "params": {"Id": "<cache-policy-id>"},
     "check": "note the `ETag` and the `CachePolicyConfig`. With `EnableAcceptEncodingGzip` and `EnableAcceptEncodingBrotli` both true, leave it. "
              "Every TTL 0 (caching disabled), or `Accept-Encoding` among its `HeadersConfig` headers: stop, gzip and brotli cannot be turned on "
              "in it. Before step 9 the `ETag` is the one the plan recorded (`etag` of the `policy_updates` item in `plan.json`).",
     "permission": "`cloudfront:GetCachePolicyConfig`", "recovery": "`NoSuchCachePolicy`: the policy is gone; plan again."},
    {"id": "policy_users", "title": "List the distributions that use the cache policy", "when": "plan, and apply before step 9",
     "service": "cloudfront", "operation": "ListDistributionsByCachePolicyId", "params": {"CachePolicyId": "<cache-policy-id>"},
     "check": "each distribution in `DistributionIdList.Items` other than `<distribution-id>` changes with the policy: apply needs "
              "`--confirm-shared-policy`, passed only when the person agreed to that. At apply, a distribution the plan did not list: stop. An "
              "answer without a `Quantity` that matches `Items` is no answer: stop, and read it again later.",
     "permission": "`cloudfront:ListDistributionsByCachePolicyId`"},
    {"id": "custom_policies", "title": "Find a cache policy made from the same legacy settings",
     "when": "plan and apply, when the legacy cache settings of a behaviour that does not compress yet, every TTL above 0, move to a cache policy",
     "service": "cloudfront", "operation": "ListCachePolicies", "params": {"Type": "custom"},
     "check": "such a policy is named `cloudfix-cache-policy-`, the SHA-256 of the behaviour's legacy settings, a hyphen and a number. One with the "
              "same TTLs, headers, cookies and query strings, and gzip and brotli on, is used as it is; otherwise step 8 makes one, numbered one "
              "above the highest such number. At apply, a policy step 8 made before its answer was lost is found here by its name. A `NextMarker` "
              "(a second page): stop.",
     "permission": "`cloudfront:ListCachePolicies`"},
    {"id": "create_policy", "title": "Create the cache policy", "when": "apply, for each policy the plan makes (`policy_creates` in `plan.json`)",
     "service": "cloudfront", "operation": "CreateCachePolicy", "params": {"CachePolicyConfig": "<cache-policy-config>"}, "iam": ["cloudfront:CreateCachePolicy"],
     "check": "note the `CachePolicy.Id` it returns.", "permission": "`cloudfront:CreateCachePolicy`",
     "recovery": "`CachePolicyAlreadyExists`: a policy of that name exists, and nothing was made; plan again. A lost answer: do not send it "
                 "again; step 7 shows whether AWS made it."},
    {"id": "update_policy", "title": "Turn on gzip and brotli in the cache policy",
     "when": "apply, for each policy the plan changes (`policy_updates` in `plan.json`), after steps 5 and 6 pass again",
     "service": "cloudfront", "operation": "UpdateCachePolicy",
     "params": {"Id": "<cache-policy-id>", "IfMatch": "<cache-policy-etag>", "CachePolicyConfig": "<cache-policy-config>"},
     "iam": ["cloudfront:UpdateCachePolicy"],
     "check": "the configuration is the one step 5 read, with `EnableAcceptEncodingGzip` and `EnableAcceptEncodingBrotli` true. Every "
              "distribution that uses the policy changes with it.",
     "permission": "`cloudfront:UpdateCachePolicy`",
     "recovery": "`PreconditionFailed`: the policy changed since step 5, and nothing was changed; plan again. A lost answer: do not send it "
                 "again; step 5 shows whether AWS applied it."},
    {"id": "update_distribution", "title": "Turn on compression in the distribution",
     "when": "apply, after steps 8 and 9, when a cache behaviour changes", "service": "cloudfront", "operation": "UpdateDistribution",
     "params": {"Id": "<distribution-id>", "IfMatch": "<etag>", "DistributionConfig": "<distribution-config>"}, "iam": ["cloudfront:UpdateDistribution"],
     "check": "the configuration is the one step 2 read, with `Compress` true on every cache behaviour and the cache policies above in place. "
              "`<etag>` is the plan's, or, when a cache policy update gave the distribution a new `ETag`, the new one of a configuration "
              "otherwise unchanged since the plan. CloudFront then deploys the change to its edge locations.",
     "permission": "`cloudfront:UpdateDistribution`",
     "recovery": "`PreconditionFailed`: the distribution changed since step 2, and nothing was changed; plan again. A lost answer: do not send "
                 "it again; step 11 shows whether AWS applied it."},
    {"id": "verify", "title": "Verify the distribution", "when": "apply", "service": "cloudfront", "operation": "GetDistributionConfig",
     "params": {"Id": "<distribution-id>"},
     "check": "every cache behaviour has `Compress` true and the planned `CachePolicyId` (none where the plan keeps legacy settings).",
     "permission": "`cloudfront:GetDistributionConfig`"},
    {"id": "tag", "title": "Tag the distribution", "when": "apply, once verified, when a tag is missing or has another value (an earlier `cloudfix-ai:executionDate` is kept)", "service": "cloudfront",
     "operation": "TagResource", "params": {"Resource": "<arn>", "Tags": {"Items": TAGS}}, "iam": ["cloudfront:TagResource"],
     "check": "the distribution carries the four `cloudfix-ai:*` tags.", "permission": "`cloudfront:TagResource`",
     "recovery": "the change is made; only the tags are missing. Sending it again is safe."},
)
RECOVERY = {
    "planned": ("Approved; nothing sent yet.", "Run `apply` again."),
    "changing": ("The configurations are saved. The cache policy writes, then the distribution's update, are under way, or AWS refused one "
                 "(read `reason`).", "Run `apply` again: it reads each policy and the distribution, and sends only what is not yet done."),
    "distribution_sent": ("The distribution's update was sent and its answer was lost.",
                          "Run `apply` again: it reads the distribution to see whether AWS applied it, and never sends it again."),
    "distribution_updated": ("AWS accepted the change; it is not yet verified and tagged.", "Run `apply` again."),
    "verified": ("Every cache behaviour compresses. The saved configurations are kept until cleanup; they cost nothing.",
                 "Run `cleanup` after the person approves it. To go back: the restore commands under *Recovery*, with the saved files."),
    "failed": ("A write's answer was lost and AWS shows no sign of it, or verification failed. Read `reason`.",
               "Run `status`, then plan again. Nothing is sent again from this record."),
    "stopped": ("The distribution or a cache policy changed since the plan, or AWS refused an `IfMatch`, so nothing more was sent.",
                "Run `status`, then plan again."),
}
CLEANUP_BY_DATE = True  # `cleanup` may remove the saved configurations on or after the date --keep-snapshot-days set at approval
CLEANUP_NOTE = ("The saved configurations (the `recovery-*.json` files beside `execution.json`) are the way back; they cost nothing and are kept "
                "until `cleanup` removes them. Nothing runs `cleanup` on its own: run it after the person approves the cleanup (`--approve` and "
                "`--approval-text`), or on or after the date `--keep-snapshot-days` set at approval. It removes only those files: nothing in AWS "
                "is deleted, and a cache policy the fixer made stays.")


def tags_of(items):
    return {tag.get("Key"): tag.get("Value") for tag in items or [] if isinstance(tag, dict)}


def iac_signals(tags):
    """The tags that show a distribution is managed by infrastructure code; its code, not this fixer, should change it."""
    signals = []
    for key, value in sorted(tags.items()):
        text = str(value or "")
        if key == "aws:cloudformation:stack-name":
            signals.append("tag %s=%s (CloudFormation stack)" % (key, text))
        elif key.startswith("pulumi:"):
            signals.append("tag %s=%s (Pulumi)" % (key, text))
        elif key.lower() in IAC_MANAGER_KEYS and any(name in text.lower() for name in IAC_MANAGERS):
            signals.append("tag %s=%s (managed by code)" % (key, text))
        elif key.lower() == "terraform":
            signals.append("tag %s=%s (Terraform)" % (key, text))
    return signals


def tag_refusal(tags):
    if "cloudfix:dontFixIt" in tags:
        return "the distribution carries the cloudfix:dontFixIt tag"
    signals = iac_signals(tags)
    if signals:
        return "infrastructure code manages the distribution (%s); change it in that code instead" % "; ".join(signals)
    if len(set(tags) | {tag["Key"] for tag in TAGS}) > MAX_TAGS:  # TagResource would fail after the change, so the run never reaches verified
        return "the distribution has %d tags; the four cloudfix-ai tags would take it past CloudFront's limit of %d" % (len(tags), MAX_TAGS)
    return None


def error_text(record):
    return "%s: %s" % (record["error"]["code"], record["error"]["message"])


def partition(plan):
    parts = str((plan.get("caller_identity") or {}).get("Arn") or "").split(":")
    return parts[1] if len(parts) > 2 and parts[0] == "arn" and parts[1] else "aws"


def behaviours(config):
    """(path, behaviour) for each cache behaviour of a DistributionConfig: the default first, then CacheBehaviors in order."""
    items = (config.get("CacheBehaviors") or {}).get("Items") or []
    return [(DEFAULT_PATH, config.get("DefaultCacheBehavior") or {})] + [(str(item.get("PathPattern")), item) for item in items if isinstance(item, dict)]


def summary(config):
    return [{"path": path, "compress": item.get("Compress"), "cache_policy": item.get("CachePolicyId") or None} for path, item in behaviours(config)]


def read_distribution(ctx, rid, step_id="distribution"):
    """(DistributionConfig, ETag, None), (None, None, None) when AWS says it does not exist, or (None, None, error) when the read failed."""
    record = ctx.call(step_id, rid)
    if "error" in record:
        return (None, None, None) if record["error"]["code"] == "NoSuchDistribution" else (None, None, error_text(record))
    config, etag = record["output"].get("DistributionConfig"), record["output"].get("ETag")
    if not isinstance(config, dict) or not isinstance(config.get("DefaultCacheBehavior"), dict) or not etag:
        return None, None, "EmptyAnswer: the answer holds no DistributionConfig with a DefaultCacheBehavior, or no ETag"
    return config, etag, None


def read_tags(ctx, rid, arn):
    record = ctx.call("tags", rid, arn=arn)
    if "error" in record:
        return None, error_text(record)
    items = (record["output"].get("Tags") or {}).get("Items")
    if not isinstance(items, list):  # AWS answers an untagged distribution with <Tags><Items/></Tags>, printed {"Tags": {"Items": []}} (recorded live);
        # the CLI prints {"Tags": {}} only for a body without Items, which is not that answer
        return None, "EmptyAnswer: the answer had no Tags.Items"
    return tags_of(items), None


def list_policies(ctx, rid, step_id):
    """The cache policies of one ListCachePolicies page: (policies, None, False), (None, the read's error, False), or (None, why, True)
    when AWS lists them on more than one page, which the fixer does not read."""
    record = ctx.call(step_id, rid)
    if "error" in record:
        return None, error_text(record), False
    listing = record["output"].get("CachePolicyList") or {}
    if listing.get("NextMarker"):
        return None, "AWS lists the %s cache policies on more than one page" % step(step_id)["params"]["Type"], True
    return [item["CachePolicy"] for item in listing.get("Items") or [] if isinstance(item, dict) and isinstance(item.get("CachePolicy"), dict)], None, False


def read_policy(ctx, rid, pid):
    """(CachePolicyConfig, ETag, None), (None, None, None) when AWS says it does not exist, or (None, None, error) when the read failed."""
    record = ctx.call("policy", rid, **{"cache-policy-id": pid})
    if "error" in record:
        return (None, None, None) if record["error"]["code"] == "NoSuchCachePolicy" else (None, None, error_text(record))
    config, etag = record["output"].get("CachePolicyConfig"), record["output"].get("ETag")
    if not isinstance(config, dict) or not etag:
        return None, None, "EmptyAnswer: the answer holds no CachePolicyConfig, or no ETag"
    return config, etag, None


def read_users(ctx, rid, pid):
    """The other distributions that use the cache policy: (their sorted IDs, whether AWS lists more, None), or (None, None, error)."""
    record = ctx.call("policy_users", rid, **{"cache-policy-id": pid})
    if "error" in record:
        return None, None, error_text(record)
    listing = record["output"].get("DistributionIdList") or {}
    quantity, items = listing.get("Quantity"), listing.get("Items") or []
    if not isinstance(quantity, int) or isinstance(quantity, bool) or not isinstance(items, list) or quantity != len(items):
        return None, None, "EmptyAnswer: the answer had no DistributionIdList with a Quantity that matches its Items"  # Quantity is always sent
    return sorted(set(items) - {rid}), bool(listing.get("IsTruncated") or listing.get("NextMarker")), None


def parameters_of(config):
    return config.get("ParametersInCacheKeyAndForwardedToOrigin") or {}


def compresses(config):
    return parameters_of(config).get("EnableAcceptEncodingGzip") is True and parameters_of(config).get("EnableAcceptEncodingBrotli") is True


def zero(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0


def disables_caching(config):
    """The finder's rule: the policy is Managed-CachingDisabled, or its three TTLs are each exactly 0."""
    return config.get("Name") == DISABLED or all(zero(config.get(key)) for key in TTL_KEYS)


def encoding_in_key(config):
    headers = (parameters_of(config).get("HeadersConfig") or {}).get("Headers") or {}
    return any(str(item).lower() == "accept-encoding" for item in headers.get("Items") or [])


def legacy_refusal(path, behaviour):
    """Why a behaviour's legacy cache settings cannot move to a cache policy, or None."""
    forwarded = behaviour.get("ForwardedValues") or {}
    headers = [str(item) for item in (forwarded.get("Headers") or {}).get("Items") or []]
    if "*" in headers:
        return "cache behaviour %s forwards every header (`*`), which no cache policy can hold" % path
    if any(item.lower() == "accept-encoding" for item in headers):
        return "cache behaviour %s has Accept-Encoding in its cache key, which a cache policy with gzip and brotli cannot hold" % path
    forward = (forwarded.get("Cookies") or {}).get("Forward", "none")
    if forward not in ("none", "all", "whitelist"):
        return "cache behaviour %s forwards cookies as %s, which the fixer cannot carry into a cache policy" % (path, forward)
    keys = forwarded.get("QueryStringCacheKeys") or {}
    if forwarded.get("QueryString") is True and (keys.get("Quantity") or keys.get("Items")):
        # legacy settings send every query string to the origin and cache on the listed ones; a cache policy's whitelist sets both
        return ("cache behaviour %s sends every query string to the origin but caches on the query strings %s only, which a cache policy "
                "cannot hold without an origin request policy" % (path, ", ".join(str(item) for item in keys.get("Items") or [])))
    return None


def descending(items):
    return "".join("%s," % item for item in sorted(items or [], reverse=True))


def behaviour_hash(behaviour):
    """The hosted fixer's SHA-256 of a behaviour's legacy cache settings, which names the cache policy made from them."""
    forwarded = behaviour.get("ForwardedValues") or {}
    text = "minttl=%s;maxttl=%s;defttl=%s;" % tuple(behaviour.get(key, 0) for key in TTL_KEYS)
    headers = forwarded.get("Headers", {"Quantity": 0, "Items": []})
    text += "frd-headers:%s;" % (descending(headers.get("Items")) if headers.get("Quantity", 0) > 0 else "")
    cookies = forwarded.get("Cookies", {"Forward": "none"})
    forward = cookies.get("Forward", "none")
    if forward in ("none", "all"):
        text += "frw-cookies:%s;" % forward
    elif forward == "whitelist":
        names = cookies.get("WhitelistedNames", {"Quantity": 0})
        text += "frw-cookies:%s;" % (descending(names.get("Items")) if names.get("Quantity", 0) > 0 else "")
    else:
        text += "frw-cookies:unsupported:%s;" % forward
    keys = forwarded.get("QueryStringCacheKeys", {}).get("Items") if forwarded.get("QueryString", False) else []
    text += "frw-QS:%s;" % descending(keys)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def new_policy_config(behaviour, name, plan_id):
    """The hosted fixer's cache policy for a behaviour's legacy cache settings: the same TTLs, headers, cookies and query strings, with gzip
    and brotli. legacy_refusal has refused settings with a query string cache key list, so query strings are all or none."""
    forwarded = behaviour.get("ForwardedValues") or {}
    headers, cookies = forwarded.get("Headers", {"Quantity": 0, "Items": []}), forwarded.get("Cookies", {"Forward": "none"})
    header_config = {"HeaderBehavior": "none"} if headers.get("Quantity", 0) == 0 else {
        "HeaderBehavior": "whitelist", "Headers": {"Quantity": headers["Quantity"], "Items": list(headers.get("Items") or [])}}
    if cookies.get("Forward", "none") in ("none", "all"):
        cookie_config = {"CookieBehavior": cookies.get("Forward", "none")}
    else:
        names = cookies.get("WhitelistedNames") or {}
        cookie_config = {"CookieBehavior": "whitelist", "Cookies": {"Quantity": names.get("Quantity", 0), "Items": list(names.get("Items") or [])}}
    query_config = {"QueryStringBehavior": "all" if forwarded.get("QueryString", False) else "none"}
    return {"Comment": "Created by cloudfix-ai %s, plan %s" % (FIXER_ID, plan_id), "Name": name, "MinTTL": behaviour["MinTTL"],
            "MaxTTL": behaviour["MaxTTL"], "DefaultTTL": behaviour["DefaultTTL"],
            "ParametersInCacheKeyAndForwardedToOrigin": {"EnableAcceptEncodingGzip": True, "EnableAcceptEncodingBrotli": True,
                                                         "HeadersConfig": header_config, "CookiesConfig": cookie_config,
                                                         "QueryStringsConfig": query_config}}


def policy_key(config):
    """What a cache policy caches by, and for how long: two policies with the same key cache alike."""
    params = parameters_of(config)

    def part(section, behaviour_key, items_key):
        block = params.get(section) or {}
        return block.get(behaviour_key), sorted(str(item) for item in (block.get(items_key) or {}).get("Items") or [])
    return (config.get("MinTTL"), config.get("MaxTTL"), config.get("DefaultTTL"), params.get("EnableAcceptEncodingGzip") is True,
            params.get("EnableAcceptEncodingBrotli") is True, part("HeadersConfig", "HeaderBehavior", "Headers"),
            part("CookiesConfig", "CookieBehavior", "Cookies"), part("QueryStringsConfig", "QueryStringBehavior", "QueryStrings"))


def policy_named(policies, name):
    return next((policy for policy in policies if (policy.get("CachePolicyConfig") or {}).get("Name") == name), None)


class Changes:
    """The plan's reads of cache policies, each made once, and the cache policy writes they lead to."""

    def __init__(self, ctx, rid):
        self.ctx, self.rid = ctx, rid
        self.lists, self.configs, self.updates, self.creates, self.reuses = {}, {}, {}, {}, {}

    def listed(self, step_id):
        if step_id not in self.lists:
            self.lists[step_id] = list_policies(self.ctx, self.rid, step_id)[:2]
        return self.lists[step_id]

    def behaviour(self, path, behaviour):
        """Change one cache behaviour of the target in place: (its row, None), or (None, {"refusal", "unchecked" or "credentials": why})."""
        pid = behaviour.get("CachePolicyId") or None
        row = {"path": path, "compress_before": behaviour.get("Compress"), "policy_before": pid, "policy_name": None, "change": None,
               "policy_after": pid, "policy_after_name": None, "legacy_kept": False}
        behaviour["Compress"] = True
        if pid is None:
            return self.legacy(path, behaviour, row)
        managed, why = self.listed("managed_policies")
        if why:
            return None, unread("the managed cache policies", why, "listed")
        known = {policy.get("Id"): policy.get("CachePolicyConfig") or {} for policy in managed}
        if pid not in known:
            return self.custom(path, pid, row)
        config = known[pid]
        row["policy_name"] = row["policy_after_name"] = config.get("Name")
        if config.get("Name") == UNCOMPRESSED:
            optimized = policy_named(managed, OPTIMIZED)
            if optimized is None:
                return None, {"refusal": "AWS lists no %s cache policy to use in place of %s" % (OPTIMIZED, UNCOMPRESSED)}
            behaviour["CachePolicyId"] = row["policy_after"] = optimized["Id"]
            row.update(change="swap", policy_after_name=OPTIMIZED)
        elif disables_caching(config):
            return None, {"refusal": "cache behaviour %s uses the managed cache policy %s, which disables caching, so it cannot compress" % (
                path, config.get("Name"))}
        elif not compresses(config):
            return None, {"refusal": "cache behaviour %s uses the managed cache policy %s, which does not turn on both gzip and brotli and which "
                                     "only AWS can change; choose a cache policy that does" % (path, config.get("Name"))}
        return row, None

    def custom(self, path, pid, row):
        if pid not in self.configs:
            self.configs[pid] = read_policy(self.ctx, self.rid, pid)
        config, etag, error = self.configs[pid]
        if error:
            return None, unread("cache policy %s" % pid, error)
        if config is None:
            return None, {"refusal": "cache policy %s, which cache behaviour %s uses, does not exist" % (pid, path)}
        name = config.get("Name")
        row["policy_name"] = row["policy_after_name"] = name
        if disables_caching(config):
            return None, {"refusal": "cache behaviour %s uses cache policy %s, which disables caching (every TTL is 0), so it cannot compress" % (path, name)}
        if compresses(config):
            return row, None
        if encoding_in_key(config):
            return None, {"refusal": "cache policy %s has Accept-Encoding among its headers, which a cache policy with gzip and brotli cannot hold" % name}
        if pid not in self.updates:
            others, more, error = read_users(self.ctx, self.rid, pid)
            if error:
                return None, unread("the distributions that use cache policy %s" % name, error, "listed")
            target = json.loads(json.dumps(config))
            target.setdefault("ParametersInCacheKeyAndForwardedToOrigin", {}).update(EnableAcceptEncodingGzip=True, EnableAcceptEncodingBrotli=True)
            self.updates[pid] = {"id": pid, "name": name, "etag": etag, "config": config, "target": target, "shared_with": others,
                                 "shared_more": more, "behaviors": []}
        self.updates[pid]["behaviors"].append(path)
        row["change"] = "update"
        return row, None

    def legacy(self, path, behaviour, row):
        """Legacy cache settings: with every TTL above 0 they move to a cache policy made from them, as the hosted fixer does; otherwise
        only Compress changes. A behaviour that already compresses keeps its legacy settings: it needs no change, and a cache policy made
        for it would count toward the account's quota of custom cache policies (the hosted fixer moves it too)."""
        if row["compress_before"] is True or not all(
                isinstance(behaviour.get(key), (int, float)) and not isinstance(behaviour.get(key), bool) and behaviour[key] > 0 for key in TTL_KEYS):
            row["legacy_kept"] = True
            return row, None
        why = legacy_refusal(path, behaviour)
        if why:
            return None, {"refusal": why}
        digest = behaviour_hash(behaviour)
        config = new_policy_config(behaviour, "", self.ctx.plan["plan_id"])
        # the hosted fixer's hash is the same for some settings that cache differently (QueryString true with no cache keys, and false):
        # a policy is chosen by its hash and what it caches by, so two such behaviours never share one
        key = (digest, json.dumps(policy_key(config)))
        if key not in self.creates and key not in self.reuses:
            policies, why = self.listed("custom_policies")
            if why:
                return None, unread("the custom cache policies", why, "listed")
            prefix = POLICY_PREFIX + digest + "-"
            named = [policy for policy in policies if str((policy.get("CachePolicyConfig") or {}).get("Name") or "").startswith(prefix)]
            same = next((policy for policy in reversed(named) if policy_key(policy.get("CachePolicyConfig") or {}) == policy_key(config)), None)
            if same is not None:
                self.reuses[key] = {"id": same["Id"], "name": same["CachePolicyConfig"]["Name"], "hash": digest, "config": config, "behaviors": []}
            else:
                taken = [policy["CachePolicyConfig"]["Name"] for policy in named] + [create["name"] for create in self.creates.values()]
                numbers = [int(name[len(prefix):]) for name in taken if name.startswith(prefix) and re.fullmatch(r"\d+", name[len(prefix):])]
                config["Name"] = prefix + str(max(numbers, default=0) + 1)
                self.creates[key] = {"name": config["Name"], "hash": digest, "config": config, "behaviors": []}
        chosen = self.creates.get(key) or self.reuses[key]
        chosen["behaviors"].append(path)
        for field in TTL_KEYS + ("ForwardedValues",):
            behaviour.pop(field, None)
        behaviour["CachePolicyId"] = chosen.get("id") or chosen["name"]  # a policy still to be made: its name, until apply has its ID
        row.update(change="create" if key in self.creates else "reuse", policy_after=behaviour["CachePolicyId"], policy_after_name=chosen["name"])
        return row, None


def resource_values(entry, rec):
    return {"distribution-id": entry[ID_KEY], "arn": entry.get("arn"), "etag": entry.get("etag")}


def plan_resource(ctx, finding, rid):
    """The live check at plan time: reads only. Works out each cache behaviour's change and each cache policy write."""
    recommendation = finding.get("recommendation") or {}
    parameters = recommendation.get("parameters") or {}
    entry = {"estimate": finding.get("costs"), "current": None}
    if recommendation.get("action") != "enable_compression":
        return dict(entry, refusal="the finding's action is %s, not enable_compression" % recommendation.get("action"))
    if parameters.get("distribution_id", rid) != rid:
        return dict(entry, refusal="the finding's parameters name distribution %s, not %s" % (parameters.get("distribution_id"), rid))
    config, etag, error = read_distribution(ctx, rid)
    if error:
        return dict(entry, **unread("the distribution", error))
    if config is None:
        return dict(entry, refusal="the distribution no longer exists")
    entry.update(arn="arn:%s:cloudfront::%s:distribution/%s" % (partition(ctx.plan), ctx.plan["account"], rid), etag=etag, current=config)
    tags, error = read_tags(ctx, rid, entry["arn"])
    if error:
        return dict(entry, **unread("the distribution's tags", error))
    entry["tags"] = tags
    refusal = tag_refusal(tags)
    if refusal:
        return dict(entry, refusal=refusal)
    work, target, rows = Changes(ctx, rid), json.loads(json.dumps(config)), []
    for path, behaviour in behaviours(target):
        row, problem = work.behaviour(path, behaviour)
        if problem:
            return dict(entry, **problem)
        rows.append(row)
    entry.update(target=target, behaviors=rows, policy_updates=list(work.updates.values()), policy_creates=list(work.creates.values()),
                 policy_reuses=list(work.reuses.values()))
    shared = ["cache policy %s (%s) is also used by %s%s" % (update["name"], update["id"], ", ".join(update["shared_with"]) or "other distributions",
                                                             " and more" if update["shared_more"] and update["shared_with"] else "")
              for update in entry["policy_updates"] if update["shared_with"] or update["shared_more"]]
    if shared:
        entry["confirmations"] = {"confirm_shared_policy": "%s; turning on gzip and brotli in it changes caching for them too" % "; ".join(shared)}
    if target == config and not entry["policy_updates"]:
        entry["done"] = True
    return entry


def behaviour_line(row):
    before = "already compresses" if row["compress_before"] is True else "`Compress` turns on"
    if row["change"] == "swap":
        return "%s, and its cache policy changes from %s to %s: the same caching, with gzip and brotli" % (before, UNCOMPRESSED, OPTIMIZED)
    if row["change"] == "update":
        return "%s, and its cache policy %s gets gzip and brotli" % (before, row["policy_name"])
    if row["change"] in ("create", "reuse"):
        return "%s, and its legacy cache settings move to the %s cache policy %s" % (before, "new" if row["change"] == "create" else "existing",
                                                                                   row["policy_after_name"])
    if row["legacy_kept"]:
        return "%s; its legacy cache settings stay (%s)" % (before, "it needs no change" if row["compress_before"] is True else
                                                               "a TTL is 0, so they do not move to a cache policy")
    return "%s; its cache policy %s already has gzip and brotli" % (before, row["policy_name"] or row["policy_before"])


def describe_resource(entry, plan):
    rid = entry[ID_KEY]
    if entry.get("refusal"):
        return "%s is not changed: %s. The change proposal stays the route for it." % (rid, entry["refusal"])
    if entry.get("done"):
        return "%s already compresses on every cache behaviour; nothing to change." % rid
    lines = ["%s compresses on every cache behaviour after this change:" % rid, ""]
    lines += ["- `%s`: %s." % (row["path"], behaviour_line(row)) for row in entry["behaviors"]]
    lines.append("")
    for update in entry["policy_updates"]:
        users = (", ".join(update["shared_with"]) or "other distributions") + (" and more" if update["shared_more"] and update["shared_with"] else "")
        lines.append("Cache policy %s (%s) gets gzip and brotli; %s." % (update["name"], update["id"], "%s also use it and change with it" % users
                                                                        if update["shared_with"] or update["shared_more"] else "no other distribution uses it"))
    for create in entry["policy_creates"]:
        lines.append("A new cache policy %s is made from the legacy settings of %s: the same TTLs, headers, cookies and query strings, with gzip "
                     "and brotli. It stays after the change." % (create["name"], ", ".join(create["behaviors"])))
    for reuse in entry["policy_reuses"]:
        lines.append("The existing cache policy %s (%s), made from the same legacy settings, is used for %s." % (reuse["name"], reuse["id"],
                                                                                                            ", ".join(reuse["behaviors"])))
    lines.append("Before the first change, the distribution's configuration%s saved beside execution.json, ready for the commands that put it "
                 "back (status lists them). The saved files cost nothing and are kept until you approve their cleanup. Going back cannot recall "
                 "responses already served compressed, and a cache policy the fixer made stays. CloudFront deploys the change to its edge "
                 "locations within minutes. No saving is estimated: CloudFix does not track savings for compression. Nothing changes until you "
                 "say yes." % (" and each changed cache policy's are" if entry["policy_updates"] else " is"))
    return "\n".join(lines)


def restore_paths(rec):
    files = rec.get("restore_files") or {}
    return ([files["distribution"]] if files.get("distribution") else []) + [files["cache_policies"][pid] for pid in sorted(files.get("cache_policies") or {})]


def restore_commands(entry, rec, profile=None):
    """The commands that put back the saved configurations, the distribution first, with the AWS CLI profile the plan or this command used.
    A person runs them; the fixer never does."""
    files = rec.get("restore_files") or {}
    if not files or rec.get("recovery_removed"):
        return []
    rid, region = entry[ID_KEY], API_REGIONS["global"]
    lines = ["aws cloudfront get-distribution-config --id %s --query ETag --output text --region %s" % (rid, region),
             "aws cloudfront update-distribution --id %s --if-match <etag> --distribution-config %s --region %s" % (
                 rid, shlex.quote("file://" + files["distribution"]), region)]
    for pid in sorted(rec.get("updated") or {}):
        lines += ["aws cloudfront get-cache-policy-config --id %s --query ETag --output text --region %s" % (pid, region),
                  "aws cloudfront update-cache-policy --id %s --if-match <cache-policy-etag> --cache-policy-config %s --region %s" % (
                      pid, shlex.quote("file://" + files["cache_policies"][pid]), region)]
    return [line + " --profile " + shell_word(profile) for line in lines] if profile else lines


def status_resource(ctx, rid, entry, rec):
    """The live distribution against the target, the cache policies this run made or changed, and the restore commands. Reads only."""
    config, etag, error = read_distribution(ctx, rid)
    live = {"error": error} if error else None if config is None else {
        "etag": etag, "behaviors": summary(config), "at_target": not misses(config, resolved(entry, rec))}
    report = {"live": live, "cache_policies": {"created": dict(rec.get("created") or {}), "updated": sorted(rec.get("updated") or {})},
              "restore": restore_commands(entry, rec, ctx.profile)}
    if rec.get("state") == "verified":  # done only while AWS agrees: cleanup removes the saved configurations only then
        off = off_target(entry, rec, config, error)
        if off:
            report["unconfirmed"] = unreadable(error) if error else ["failed", off]
    return report


def off_target(entry, rec, config, error):
    """Why AWS does not show the verified distribution at the target (a read that failed included), or None."""
    if error:
        return "the distribution could not be read: %s" % error
    if config is None:
        return "AWS shows the verified distribution no longer exists"
    found = misses(config, resolved(entry, rec))
    return "AWS now shows %s, not the verified target" % "; ".join(found) if found else None


def unreadable(error):
    """status_resource's `unconfirmed` for a read that failed. AWS was not asked, so it shows nothing different: the next action is the
    read, never a report of drift."""
    code, why = error.split(":", 1)[0], "the distribution could not be read: %s" % error
    if retry_later(code):
        return ["in_progress", why]
    return ["failed", why, "grant cloudfront:GetDistributionConfig, then run status again" if code in DENIED_CODES else
            "read the reason AWS gave, then run status again; nothing is known to have changed in AWS"]


def cleanup_resource(ctx, rid, entry, rec, approved):
    """Remove the saved configurations of a verified distribution, after the person's own approval and only while AWS shows it at the
    target: (removed, why not). Nothing to remove (none was saved, or cleanup removed them already) is (False, None), so a second cleanup
    is done. Nothing in AWS is deleted."""
    if rec.get("state") != "verified":
        return False, "the distribution is not verified (state %s); its saved configurations stay" % rec.get("state", "not_started")
    if not rec.get("recovery") or rec.get("recovery_removed"):
        return False, None
    keep = ctx.execution["approval"].get("keep_snapshot_until")
    if not approved and not (keep and now() >= parse_time(keep)):
        return False, ("the cleanup needs the person's own approval (--approve and --approval-text)%s" % (" or the retention date %s" % keep if keep else ""))
    config, _, error = read_distribution(ctx, rid)  # the saved configurations are the only way back while AWS does not show the target
    off = off_target(entry, rec, config, error)
    if off:
        ctx.halt(rid, "%s; the saved configurations are its way back, nothing was removed" % off, bool(error) and retry_later(error.split(":", 1)[0]))
        return False, ctx.reasons[rid]
    removed = []
    for path in restore_paths(rec) + [rec["recovery"]["path"]]:  # the recovery record last: it holds every saved configuration
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as fault:
            if path == rec["recovery"]["path"]:
                return False, ("the recovery record %s could not be removed: %s; the saved configuration files beside it were removed, and the "
                               "record still holds every saved configuration" % (path, fault))
            return False, "%s could not be removed: %s; %sthe recovery record %s and the saved files not yet removed stay" % (
                path, fault, "removed before it: %s; " % ", ".join(removed) if removed else "nothing was removed; ", rec["recovery"]["path"])
        removed.append(path)
    rec["recovery_removed"], rec["recovery_removed_at"] = True, iso(now())
    ctx.save()
    return True, None


def next_action(state, rec, execution, halted=None):
    if state == "refused":
        return "nothing: the fixer will not change it; use the change proposal"
    if state == "done":
        return "nothing: every cache behaviour already compresses"
    if state in ("planned", "not_started") and not execution and not halted:
        return "show plan.md and ask; on a yes, run apply with the plan's SHA-256 and the person's words"
    if state in ("failed", "stopped"):
        return "run status, then plan again; nothing more is sent from this plan" + (
            "; a write may have changed the distribution or a cache policy: tell the person, and status lists the commands that put back the "
            "saved configurations" if rec.get("write_sent") and rec.get("restore_files") and not rec.get("recovery_removed") else "")
    if state == "verified":  # a cleanup's refusal is in its own output; the distribution's next action stays the cleanup
        return cleanup_action(rec, execution)
    if halted == "refused":
        action = "grant the permission the reason names, then run apply again"
    elif halted == "failed":
        action = "read the reason AWS gave, then run apply again; it checks the distribution and each cache policy before sending anything"
    else:
        action = "run apply again later" if halted else "run apply again"
    if halted and (rec.get("created") or rec.get("updated")):
        action += ("; this run already made or changed a cache policy, which stays so: tell the person, and run status, which lists it and "
                   "the commands that put back the saved configurations")
    return action


def cleanup_action(rec, execution):
    if not rec.get("recovery"):
        return "nothing: no configuration was saved"
    if rec.get("recovery_removed"):
        return "nothing: the saved configurations were removed"
    keep = ((execution or {}).get("approval") or {}).get("keep_snapshot_until")
    when = " or on or after %s" % keep if keep else ""
    return "run cleanup after the person approves it%s, to remove the saved configurations (%s); nothing runs cleanup on its own" % (
        when, rec["recovery"]["path"])


def since(rec, moment=None):
    return now() - parse_time(moment or rec["history"][-1]["at"])


def resolved(entry, rec):
    """The planned DistributionConfig with each created cache policy's ID in place of its name."""
    target = json.loads(json.dumps(entry["target"]))
    created = rec.get("created") or {}
    for _, item in behaviours(target):
        if item.get("CachePolicyId") in created:
            item["CachePolicyId"] = created[item["CachePolicyId"]]
    return target


def misses(config, target):
    """How the live distribution falls short of the target: each behaviour compresses and uses the planned cache policy."""
    live, wanted = dict(behaviours(config)), dict(behaviours(target))
    if sorted(live) != sorted(wanted):
        return ["the cache behaviours are %s, planned %s" % (", ".join(sorted(live)), ", ".join(sorted(wanted)))]
    found = []
    for path, item in wanted.items():
        have = live[path]
        if have.get("Compress") is not True:
            found.append("cache behaviour %s does not compress" % path)
        if (have.get("CachePolicyId") or None) != (item.get("CachePolicyId") or None):
            found.append("cache behaviour %s uses cache policy %s, planned %s" % (path, have.get("CachePolicyId") or "none (legacy settings)",
                                                                                  item.get("CachePolicyId") or "none (legacy settings)"))
    return found


def kept(rec):
    """What earlier writes of this run already changed, for a reason that stops the run after them."""
    made = (["cache policy %s was made" % ", ".join(sorted(rec["created"]))] if rec.get("created") else []) + (
        ["cache policy %s has gzip and brotli" % ", ".join(sorted(rec["updated"]))] if rec.get("updated") else [])
    return "; already changed, and kept: %s (status lists the commands that put back the saved configurations)" % " and ".join(made) if made else ""


def clear_pending(rec, key):
    if (rec.get("pending") or {}).get("policy") == key:
        rec.pop("pending", None)
        rec.pop("answer_lost", None)


def send(ctx, rid, step_id, sent_state, what, pending, **extra):
    """One write and its answer, or None. `pending` names the write, so that a lost answer is reconciled against the right resource. AWS
    refusing the write's IfMatch means `what` changed since it was read: the distribution stops, and a new plan is needed."""
    rec = ctx.record(rid)
    rec["pending"] = pending  # saved with `sending`, before the write goes out
    first = len(CALLS)
    output = ctx.write(rid, step_id, sent_state, **extra)
    if output is not None:
        rec.pop("sending", None)  # the caller records the answer and saves it
        return output
    rec.pop("pending", None)
    operation = step(step_id)["operation"]
    codes = [call["error"]["code"] for call in CALLS[first:] if call["operation"] == operation and "error" in call]
    if codes and codes[-1] in IF_MATCH_FAILED:
        ctx.halted.pop(rid, None)
        ctx.move(rid, "stopped", "%s changed since it was read: AWS refused %s with %s (IfMatch), so it changed nothing; nothing more was sent, "
                                 "make a new plan%s" % (what, operation, codes[-1], kept(rec)))
    else:  # AWS refused it, or the CLI did not send it: the halt's reason also names what earlier writes of this run changed
        note_kept(ctx, rid)
        ctx.save()
    return None


def save_recovery(ctx, rid, entry, rec):
    """Save, before the first write, the distribution's configuration and each planned policy's as the update commands take them, then the
    recovery record that names them. False when they cannot be saved: the distribution is halted and nothing is sent."""
    if rec.get("recovery"):
        return True
    folder, safe = os.path.dirname(ctx.path), re.sub(r"[^\w.-]", "_", rid)
    files = {"distribution": os.path.join(folder, "recovery-%s-distribution-config.json" % safe), "cache_policies": {}}
    texts = [(files["distribution"], entry["current"])]
    for update in entry["policy_updates"]:
        files["cache_policies"][update["id"]] = os.path.join(folder, "recovery-%s-cache-policy-%s.json" % (safe, re.sub(r"[^\w.-]", "_", update["id"])))
        texts.append((files["cache_policies"][update["id"]], update["config"]))
    for path, config in texts:
        try:
            write_atomic(path, json.dumps(config, indent=1) + "\n")
        except OSError as fault:
            ctx.halt(rid, "the saved configuration %s could not be written (%s), so nothing was sent" % (path, fault), False)
            return False
    rec["restore_files"] = files
    saved = {"distribution": {"etag": entry["etag"], "config": entry["current"], "file": files["distribution"]},
             "cache_policies": {update["id"]: {"name": update["name"], "etag": update["etag"], "config": update["config"],
                                               "file": files["cache_policies"][update["id"]]} for update in entry["policy_updates"]}}
    return ctx.keep_recovery(rid, saved)


def policy_at_target(config, update):
    """Whether a cache policy the plan changes already is as the plan's update leaves it."""
    return config.get("Name") == update["target"].get("Name") and policy_key(config) == policy_key(update["target"])


def unchanged_since_plan(ctx, rid, entry, rec, config, etag):
    """Whether the live distribution is as the plan saw it: (True, None), (False, None), or (None, (what, error)) when a read failed. Its
    configuration must be the plan's. A moved ETag is accepted only when a cache policy update explains it: at least one policy the plan
    changes is already at its target, updated by this run or by another distribution of the plan that shares it. The others are then
    updated as planned, each after its own checks. A plan that updates no cache policy has nothing to explain a moved ETag: it is someone
    else's change."""
    if config != entry["current"]:
        return False, None
    if etag == entry["etag"]:
        return True, None
    for update in entry["policy_updates"]:
        if update["id"] in (rec.get("updated") or {}):
            return True, None
        policy, _, error = read_policy(ctx, rid, update["id"])
        if error:
            return None, ("cache policy %s" % update["id"], error)
        if policy is not None and policy_at_target(policy, update):
            return True, None
    return False, None


def read_failed(ctx, rid, what, error):
    """A failed read halts the distribution; its reason also says what this run's earlier cache policy writes already changed."""
    ctx.read_failed(rid, what, error)
    note_kept(ctx, rid)


def note_kept(ctx, rid):
    """A halt after a cache policy write of this run: the halt's reason says that write was already made, and is kept."""
    rec = ctx.record(rid)
    if rid in ctx.halted and kept(rec) and not (rec.get("reason") or "").endswith(kept(rec)):
        rec["reason"] = (rec.get("reason") or "") + kept(rec)
        ctx.save()


def handle_planned(ctx, rid, entry, rec):
    config, etag, error = read_distribution(ctx, rid)
    if error:
        return read_failed(ctx, rid, "the distribution", error)
    if config is None:
        return ctx.move(rid, "stopped", "the distribution no longer exists; nothing was sent")
    same, failed = unchanged_since_plan(ctx, rid, entry, rec, config, etag)
    if failed:
        return read_failed(ctx, rid, *failed)
    if not same:
        return ctx.move(rid, "stopped", "the distribution changed since the plan (ETag %s, planned %s); nothing was sent, make a new plan" % (etag, entry["etag"]))
    tags, error = read_tags(ctx, rid, entry["arn"])
    if error:
        return read_failed(ctx, rid, "the distribution's tags", error)
    refusal = tag_refusal(tags)
    if refusal:
        return ctx.move(rid, "stopped", "the tags changed since the plan: %s; nothing was sent" % refusal)
    if save_recovery(ctx, rid, entry, rec):
        ctx.move(rid, "changing")


def handle_changing(ctx, rid, entry, rec):
    """The cache policy writes, then the distribution's update: each sent once; after a lost answer, what AWS shows decides."""
    rec.setdefault("created", {})
    rec.setdefault("updated", {})
    creates = [create for create in entry["policy_creates"] if create["name"] not in rec["created"]]
    if (creates or (entry["policy_reuses"] and not rec.get("reuses_checked"))) and not make_policies(ctx, rid, entry, rec, creates):
        return
    for update in entry["policy_updates"]:
        if update["id"] not in rec["updated"] and not update_policy(ctx, rid, rec, update):
            return
    update_distribution(ctx, rid, entry, rec)


def make_policies(ctx, rid, entry, rec, creates):
    """Check the policies the plan reuses, then make each planned policy, or adopt the one an earlier run made: True once all have IDs."""
    policies, error, paged = list_policies(ctx, rid, "custom_policies")
    if paged:
        ctx.move(rid, "stopped", "%s; nothing more was sent, make a new plan%s" % (error, kept(rec)))
        return False
    if error:
        read_failed(ctx, rid, "the custom cache policies", error)
        return False
    by_id = {policy.get("Id"): policy.get("CachePolicyConfig") or {} for policy in policies}
    for reuse in entry["policy_reuses"]:
        if reuse["id"] not in by_id or policy_key(by_id[reuse["id"]]) != policy_key(reuse["config"]):
            ctx.move(rid, "stopped", "cache policy %s, which the plan uses, is gone or changed; nothing more was sent, make a new plan%s" % (
                reuse["name"], kept(rec)))
            return False
    rec["reuses_checked"] = True
    for create in creates:
        found = policy_named(policies, create["name"])
        if found is not None:  # made by an earlier run whose answer was lost, or by another plan for the same settings
            if policy_key(found.get("CachePolicyConfig") or {}) != policy_key(create["config"]):
                ctx.move(rid, "stopped", "a cache policy named %s exists with other settings; nothing more was sent, make a new plan%s" % (
                    create["name"], kept(rec)))
                return False
            rec["created"][create["name"]] = found["Id"]
        elif (rec.get("pending") or {}).get("policy") == create["name"]:  # its answer was lost, and AWS lists no such policy
            if since(rec, (rec.get("answer_lost") or {}).get("at")) < RECONCILE_GRACE:
                return False
            ctx.move(rid, "failed", "the answer to CreateCachePolicy for %s was lost and AWS lists no such policy, so it was not made; make a "
                                    "new plan%s" % (create["name"], kept(rec)))
            return False
        else:
            output = send(ctx, rid, "create_policy", "changing", "cache policy %s" % create["name"],
                          {"operation": "CreateCachePolicy", "policy": create["name"]}, **{"cache-policy-config": create["config"]})
            if output is None:
                return False
            if not (output.get("CachePolicy") or {}).get("Id"):  # reconciled by its name on the next run, as after a lost answer
                ctx.lost(rid, "CreateCachePolicy", "changing", iso(now()), "the answer named no policy ID")
                raise StopRun(rid)
            rec["created"][create["name"]] = output["CachePolicy"]["Id"]
        clear_pending(rec, create["name"])
        ctx.save()
    return True


def update_policy(ctx, rid, rec, update):
    """Turn on gzip and brotli in one planned cache policy, or adopt the update an earlier run sent: True once done."""
    config, etag, error = read_policy(ctx, rid, update["id"])
    if error:
        read_failed(ctx, rid, "cache policy %s" % update["id"], error)
        return False
    if config is None:
        ctx.move(rid, "stopped", "cache policy %s no longer exists; nothing more was sent, make a new plan%s" % (update["name"], kept(rec)))
        return False
    if etag != update["etag"]:
        if policy_at_target(config, update):  # the update took effect: this run's lost answer, or another distribution of the plan
            rec["updated"][update["id"]] = etag
            clear_pending(rec, update["id"])
            ctx.save()
            return True
        ctx.move(rid, "stopped", "cache policy %s changed since the plan (ETag %s, planned %s); nothing more was sent, make a new plan%s" % (
            update["name"], etag, update["etag"], kept(rec)))
        return False
    if (rec.get("pending") or {}).get("policy") == update["id"]:  # its answer was lost, and the policy is as the plan saw it
        if since(rec, (rec.get("answer_lost") or {}).get("at")) < RECONCILE_GRACE:
            return False
        ctx.move(rid, "failed", "the answer to UpdateCachePolicy for %s was lost and the policy is unchanged, so AWS did not apply it; make a "
                                "new plan%s" % (update["name"], kept(rec)))
        return False
    others, more, error = read_users(ctx, rid, update["id"])
    if error:
        read_failed(ctx, rid, "the distributions that use cache policy %s" % update["id"], error)
        return False
    added = sorted(set(others) - set(update["shared_with"]))
    if added or (more and not update["shared_more"]):
        ctx.move(rid, "stopped", "cache policy %s is now also used by %s, which the plan did not name; nothing more was sent, make a new plan%s" % (
            update["name"], ", ".join(added) or "more distributions", kept(rec)))
        return False
    output = send(ctx, rid, "update_policy", "changing", "cache policy %s" % update["name"], {"operation": "UpdateCachePolicy", "policy": update["id"]},
                  **{"cache-policy-id": update["id"], "cache-policy-etag": update["etag"], "cache-policy-config": update["target"]})
    if output is None:
        return False
    rec["updated"][update["id"]] = output.get("ETag")
    clear_pending(rec, update["id"])
    ctx.save()
    return True


def update_distribution(ctx, rid, entry, rec):
    if entry["target"] == entry["current"]:  # only cache policies change
        return ctx.move(rid, "distribution_updated")
    config, etag, error = read_distribution(ctx, rid)
    if error:
        return read_failed(ctx, rid, "the distribution", error)
    if config is None:
        return ctx.move(rid, "stopped", "the distribution no longer exists; nothing more was sent%s" % kept(rec))
    same, failed = unchanged_since_plan(ctx, rid, entry, rec, config, etag)  # a cache policy update may give it a new ETag
    if failed:
        return read_failed(ctx, rid, *failed)
    if not same:
        return ctx.move(rid, "stopped", "the distribution changed since the plan (ETag %s, planned %s); nothing more was sent, make a new plan%s" % (
            etag, entry["etag"], kept(rec)))
    output = send(ctx, rid, "update_distribution", "distribution_sent", "the distribution", {"operation": "UpdateDistribution"}, etag=etag,
                  **{"distribution-config": resolved(entry, rec)})
    if output is not None:
        ctx.move(rid, "distribution_updated", sent_etag=etag, new_etag=output.get("ETag"))


def handle_distribution_sent(ctx, rid, entry, rec):
    """The answer to UpdateDistribution was lost: what the distribution shows decides; it is never sent again."""
    config, etag, error = read_distribution(ctx, rid, "verify")
    if error:
        return read_failed(ctx, rid, "the distribution", error)
    if config is not None and not misses(config, resolved(entry, rec)):
        rec.pop("answer_lost", None)
        rec.pop("pending", None)
        return ctx.move(rid, "distribution_updated", adopted=True, new_etag=etag)
    if config is not None and config == entry["current"]:
        if since(rec, (rec.get("answer_lost") or {}).get("at")) < RECONCILE_GRACE:
            return None
        return ctx.move(rid, "failed", "the answer to UpdateDistribution was lost and the distribution is unchanged, so AWS did not apply it; "
                                       "make a new plan%s" % kept(rec))
    return ctx.move(rid, "failed", "the answer to UpdateDistribution was lost and the distribution is %s; nothing more is sent, make a new "
                                   "plan%s" % ("gone" if config is None else "neither as planned nor as the plan saw it", kept(rec)))


def handle_distribution_updated(ctx, rid, entry, rec):
    config, etag, error = read_distribution(ctx, rid, "verify")
    if error:
        return read_failed(ctx, rid, "the distribution", error)
    found = ["the distribution no longer exists"] if config is None else misses(config, resolved(entry, rec))
    if found:
        return ctx.move(rid, "failed", "verification failed: %s%s" % ("; ".join(found), kept(rec)))
    rec["final"] = {"etag": etag, "behaviors": summary(config)}
    tags, error = read_tags(ctx, rid, entry["arn"])
    if error:
        return read_failed(ctx, rid, "the distribution's tags", error)
    wanted = {tag["Key"]: tag["Value"] for tag in fill(TAGS, ctx.values(rid))}
    # the date a run started may differ on a rerun after midnight, so only a missing executionDate is written again
    stale = any(tags.get(key) != value for key, value in wanted.items() if key != "cloudfix-ai:executionDate") or "cloudfix-ai:executionDate" not in tags
    if stale and ctx.write(rid, "tag", "distribution_updated") is None:
        return note_kept(ctx, rid)
    rec.pop("answer_lost", None)
    rec.pop("pending", None)
    ctx.move(rid, "verified")


HANDLERS = {"planned": handle_planned, "changing": handle_changing, "distribution_sent": handle_distribution_sent,
            "distribution_updated": handle_distribution_updated}

if __name__ == "__main__":
    sys.exit(main())
