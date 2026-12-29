#!/usr/bin/env python3
"""Delete the idle QuickSight users an assessment recommended, after granting their assets to a receiver, only after the person approves the plan and types the user's name.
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


# QuickSight idle users: the skill's definitions the skeleton reads. The change is the hosted fixer's (grant the receiver owner-level
# permissions on the user's dashboards, analyses, data sets and data sources, in that order, then delete the user by principal ID), made
# more safely: a finding no older than 24 hours before the grants and before the delete, the user and the receiver checked live before
# the grants and before the delete, the user's record, group
# memberships, tags and the assets' permissions saved before the first write, the delete only after every grant and with the user's
# name typed back, an administrator only with --confirm-admin-delete, what the delete would leave without an owner searched at plan and
# again before the delete, and each write sent once and reconciled from AWS.
SKILL_ID, FIXER_ID = "co-quicksight-idle-users", "quicksight-idle-users"
RESOURCES_KEY, ID_KEY = "users", "user_arn"
ASSETS = (  # (finding key, singular, ID parameter, permissions operation suffix): the hosted fixer's order
    ("dashboards", "dashboard", "DashboardId", "Dashboard"), ("analyses", "analysis", "AnalysisId", "Analysis"),
    ("dataSets", "data set", "DataSetId", "DataSet"), ("dataSources", "data source", "DataSourceId", "DataSource"))
ACTIONS = {  # the owner-level actions the hosted fixer grants, per kind of asset
    "Dashboard": ["quicksight:ListDashboardVersions", "quicksight:DescribeDashboard", "quicksight:DescribeDashboardPermissions",
                  "quicksight:DeleteDashboard", "quicksight:UpdateDashboard", "quicksight:UpdateDashboardPublishedVersion",
                  "quicksight:UpdateDashboardPermissions", "quicksight:QueryDashboard"],
    "Analysis": ["quicksight:DescribeAnalysis", "quicksight:DescribeAnalysisPermissions", "quicksight:DeleteAnalysis", "quicksight:RestoreAnalysis",
                 "quicksight:UpdateAnalysis", "quicksight:UpdateAnalysisPermissions", "quicksight:QueryAnalysis"],
    "DataSet": ["quicksight:DescribeDataSet", "quicksight:DescribeDataSetPermissions", "quicksight:PassDataSet", "quicksight:DescribeIngestion",
                "quicksight:ListIngestions", "quicksight:UpdateDataSet", "quicksight:DeleteDataSet", "quicksight:CreateIngestion",
                "quicksight:CancelIngestion", "quicksight:UpdateDataSetPermissions", "quicksight:PutDataSetRefreshProperties",
                "quicksight:UpdateRefreshSchedule", "quicksight:DeleteRefreshSchedule", "quicksight:DeleteDataSetRefreshProperties",
                "quicksight:CreateRefreshSchedule", "quicksight:DescribeRefreshSchedule", "quicksight:ListRefreshSchedules",
                "quicksight:DescribeDataSetRefreshProperties"],
    "DataSource": ["quicksight:UpdateDataSourcePermissions", "quicksight:DescribeDataSourcePermissions", "quicksight:PassDataSource",
                   "quicksight:DescribeDataSource", "quicksight:DeleteDataSource", "quicksight:UpdateDataSource"],
}
SEARCHES = (  # (finding key, search operation, filter, summary list, ID field): the assessment's own asset searches, then the folders
    ("dashboards", "SearchDashboards", "QUICKSIGHT_USER", "DashboardSummaryList", "DashboardId"),
    ("analyses", "SearchAnalyses", "QUICKSIGHT_USER", "AnalysisSummaryList", "AnalysisId"),
    ("dataSets", "SearchDataSets", "DIRECT_QUICKSIGHT_SOLE_OWNER", "DataSetSummaries", "DataSetId"),
    ("dataSources", "SearchDataSources", "DIRECT_QUICKSIGHT_SOLE_OWNER", "DataSourceSummaries", "DataSourceId"),
    ("folders", "SearchFolders", "DIRECT_QUICKSIGHT_SOLE_OWNER", "FolderSummaryList", "FolderId"))  # stop-only: the finding lists no folders
OWNED = (  # (key, singular, search operation, summary list, ID field, permissions kind): what the user owns, with others too; each one the
           # receiver was not granted needs an owner the plan does not delete
    ("dataSets", "data set", "SearchDataSets", "DataSetSummaries", "DataSetId", "DataSet"),
    ("dataSources", "data source", "SearchDataSources", "DataSourceSummaries", "DataSourceId", "DataSource"),
    ("folders", "folder", "SearchFolders", "FolderSummaryList", "FolderId", "Folder"))
OWNER_ROLES = ("ADMIN", "AUTHOR", "ADMIN_PRO", "AUTHOR_PRO")  # the roles that can own the assets; any other, or none, is refused
ADMIN_ROLES = ("ADMIN", "ADMIN_PRO")  # an administrator of the QuickSight account: its delete needs --confirm-admin-delete
CLOCK_SKEW = datetime.timedelta(minutes=5)  # a finding dated later than now by more than this is refused: its time is wrong
ALLOWED_READS = frozenset({("sts", "GetCallerIdentity"), ("quicksight", "DescribeUser"), ("quicksight", "ListUserGroups"),
                           ("quicksight", "ListTagsForResource")} | {("quicksight", "Describe%sPermissions" % kind) for kind in ACTIONS}
                          | {("quicksight", operation) for _, operation, _, _, _ in SEARCHES} | {("quicksight", "DescribeFolderPermissions")})
ALLOWED_WRITES = frozenset({("quicksight", "DeleteUserByPrincipalId")} | {("quicksight", "Update%sPermissions" % kind) for kind in ACTIONS})
STATES = ("planned", "granting", "granted", "delete_submitted", "deleted", "failed", "stopped")
TERMINAL_STATES = ("deleted", "failed", "stopped")
ACT_NOW_STATES = ("planned", "granting", "granted")  # the next step needs no wait on AWS; `granting` goes back to `planned`
RETRY_LATER = ("ThrottlingException", "ConcurrentUpdatingException", "ConflictException", "LimitExceededException",
               "ResourceUnavailableException")  # AWS made no change; try again later
MAX_FINDING_AGE = datetime.timedelta(hours=24)  # a deletion AWS cannot undo rests on a finding made the same day
RECOVERY_RECORD = True  # the user's record, groups, tags and the assets' permissions are saved before the first write
GRANT_SETTLE = datetime.timedelta(seconds=10)  # the hosted fixer waits 10 seconds between the last grant and the delete
RECONCILE_GRACE = datetime.timedelta(minutes=5)  # how long after a lost answer AWS may take to show the delete
PLAN_OPTIONS = (("--receiver", {"help": "the user ARN that receives the assets, instead of the one the assessment proposed; not a reader"}),)
APPLY_OPTIONS = (("--confirm-admin-delete", {"action": "store_true", "help": "the person agreed to delete a user that is an administrator "
                                                                         "of the QuickSight account"}),)
PLACEHOLDERS = (("region", "the user's QuickSight identity Region, from the user ARN"), ("account-id", "the account ID"),
                ("user-arn", "the idle user's ARN"), ("user-name", "the idle user's `UserName`"), ("principal-id", "the idle user's `PrincipalId`"),
                ("receiver-arn", "the receiver's ARN"), ("receiver-name", "the receiver's `UserName`"),
                ("dashboard-id", "each listed dashboard"), ("analysis-id", "each listed analysis"), ("data-set-id", "each listed data set"),
                ("data-source-id", "each listed data source"), ("folder-id", "each folder the user owns, from the search of its folders"))


def asset_steps():
    steps = []
    for _, singular, parameter, kind in ASSETS:
        placeholder = "<%s-id>" % singular.replace(" ", "-")
        steps.append({"id": "read_%s" % kind.lower(), "title": "Read each %s's permissions" % singular,
                      "when": "plan; apply before the first write, before and after each grant, and before the delete",
                      "service": "quicksight", "operation": "Describe%sPermissions" % kind, "params": {"AwsAccountId": "<account-id>", parameter: placeholder},
                      "check": "the %s exists; its `Permissions` are saved in the recovery record before anything changes. `ResourceNotFoundException`: "
                               "it was deleted since the assessment, so there is nothing to grant. Before the delete, each granted one still shows "
                               "the receiver with the granted actions; otherwise the run stops." % singular,
                      "permission": "`quicksight:Describe%sPermissions`" % kind})
    for _, singular, parameter, kind in ASSETS:
        placeholder = "<%s-id>" % singular.replace(" ", "-")
        steps.append({"id": "grant_%s" % kind.lower(), "title": "Grant the receiver each %s" % singular, "when": "apply, after the recovery record is saved",
                      "service": "quicksight", "operation": "Update%sPermissions" % kind,
                      "params": {"AwsAccountId": "<account-id>", parameter: placeholder,
                                 "GrantPermissions": [{"Principal": "<receiver-arn>", "Actions": ACTIONS[kind]}]},
                      "check": "it answers without an error; the %s's permissions (step {step:read_%s}) then show the receiver with these actions. It "
                               "adds to the existing permissions and revokes none." % (singular, kind.lower()),
                      "permission": "`quicksight:Update%sPermissions`" % kind,
                      "recovery": "nothing is deleted yet. A lost answer: read the %s's permissions (step {step:read_%s}) before sending it again." % (
                          singular, kind.lower())})
    for key, operation, filter_name, collection, id_field in SEARCHES:
        steps.append({"id": "search_%s" % key.lower(), "title": "Search the user's %s" % {"dataSets": "data sets", "dataSources": "data sources",
                                                                                         "folders": "sole-owner folders"}.get(key, key),
                      "when": "plan; apply, before the delete", "service": "quicksight", "operation": operation,
                      "params": {"AwsAccountId": "<account-id>", "Filters": [{"Name": filter_name, "Operator": "StringEquals", "Value": "<user-arn>"}]},
                      "check": ("`%s` is a list, each item with its `%s`, and the answer holds no `NextToken` (the AWS CLI reads every page); "
                                "otherwise plan refuses the user, and at apply the delete is not sent: the run halts, the state stays `granted` "
                                "and `apply` exits 1. " % (collection, id_field)) + (
                          "No folder is listed: a folder the user is the sole owner of is refused at plan and stops the run before the delete, "
                          "since the finding lists no folders and the fixer hands none over. `UnsupportedUserEditionException`: the account's "
                          "edition has no folders, so there is none." if key == "folders" else
                          "Every `%s` in it%s is one the finding lists and that still exists (at apply: one the receiver was granted); any other "
                          "one is refused at plan and stops the run before the delete: the finding did not list it, or AWS read it as gone." % (
                              id_field, " whose `Status` is not `DELETED`" if key == "analyses" else "")) +
                               " Only the identity Region is searched: assets in other Regions are not (`plan.md` says so).",
                      "permission": "`quicksight:%s`" % operation})
    for key, singular, operation, collection, id_field, kind in OWNED:
        steps.append({"id": "owned_%s" % key.lower(), "title": "Search every %s the user owns, with others too" % singular,
                      "when": "plan; apply, before the delete", "service": "quicksight", "operation": operation,
                      "params": {"AwsAccountId": "<account-id>", "Filters": [{"Name": "DIRECT_QUICKSIGHT_OWNER", "Operator": "StringEquals", "Value": "<user-arn>"}]},
                      "check": ("`%s` is a list, complete and with each `%s`, as for the searches above%s. Each one the finding does not list (at "
                                "apply: the receiver was not granted): its permissions (step {step:read_%s}) show `quicksight:Update%sPermissions` for a "
                                "principal this plan does not delete (another user or a group), an owner who stays; otherwise the user is refused "
                                "at plan, and the run stops before the delete. At plan every user the plan command names counts as deleted, "
                                "also one the plan then refuses; at apply a user of the plan that was refused or stopped stays. One read as gone "
                                "has no owner to lose.") % (
                          collection, id_field, "; `UnsupportedUserEditionException` means no folders" if key == "folders" else "", kind.lower(), kind),
                      "permission": "`quicksight:%s`" % operation})
    steps.append({"id": "read_folder", "title": "Read the permissions of each folder the user owns", "when": "plan; apply, before the delete",
                  "service": "quicksight", "operation": "DescribeFolderPermissions", "params": {"AwsAccountId": "<account-id>", "FolderId": "<folder-id>"},
                  "check": "`Permissions` is a list and the answer holds no `NextToken` (the AWS CLI reads every page); otherwise plan refuses "
                           "the user, and at apply the delete is not sent: the run halts, the state stays `granted` and `apply` exits 1. "
                           "`ResourceNotFoundException`: the folder is gone.",
                  "permission": "`quicksight:DescribeFolderPermissions`"})
    return steps


STEPS = tuple([
    {"id": "account", "title": "Check the account", "when": "plan, apply, status", "service": "sts", "operation": "GetCallerIdentity", "params": {},
     "check": "`Account` is the account the finding is for; otherwise stop, the credentials point at another account.",
     "permission": "none (`sts:GetCallerIdentity` needs no permission)"},
    {"id": "user", "title": "Check the idle user", "when": "plan; apply before the grants and before the delete", "service": "quicksight",
     "operation": "DescribeUser", "params": {"AwsAccountId": "<account-id>", "Namespace": "default", "UserName": "<user-name>"},
     "check": "the user exists with `Arn` `<user-arn>` and `PrincipalId` `<principal-id>`; before the first grant and before the delete, its "
              "record is what the plan recorded. The finding is no older than 24 hours (`run.observed_at` in the assessment) and not dated later than "
              "now: otherwise it is refused, run the assessment again. A `Role` of `ADMIN` or `ADMIN_PRO` is an administrator of the QuickSight "
              "account: apply then needs `--confirm-admin-delete`, which `plan.md`'s apply command carries: the agent keeps it only when the "
              "person agreed to delete an administrator, and otherwise removes it.",
     "permission": "`quicksight:DescribeUser`", "recovery": "`ResourceNotFoundException`: the user is gone; nothing to change."},
    {"id": "user_tags", "title": "Check the user's tags", "when": "plan; apply before the first write and before the delete", "service": "quicksight",
     "operation": "ListTagsForResource", "params": {"ResourceArn": "<user-arn>"},
     "check": "no `cloudfix:dontFixIt` tag, whatever its value.", "permission": "`quicksight:ListTagsForResource`"},
    {"id": "receiver", "title": "Check the receiver", "when": "plan; apply before the grants and before the delete", "service": "quicksight",
     "operation": "DescribeUser",
     "params": {"AwsAccountId": "<account-id>", "Namespace": "default", "UserName": "<receiver-name>"},
     "check": "the receiver exists with `Arn` `<receiver-arn>`, is not the idle user, and its `Role` is `ADMIN`, `AUTHOR`, `ADMIN_PRO` or "
              "`AUTHOR_PRO`, a role that can own the assets; any other role, or none, is refused. So is a receiver whose `Active` is `false`; "
              "an answer without `Active` is not refused.",
     "permission": "`quicksight:DescribeUser`"},
    {"id": "groups", "title": "Read the user's group memberships", "when": "apply, before the first write", "service": "quicksight",
     "operation": "ListUserGroups", "params": {"AwsAccountId": "<account-id>", "Namespace": "default", "UserName": "<user-name>"},
     "check": "the whole `GroupList` is saved in the recovery record (the AWS CLI reads every page). An answer that still holds a `NextToken` stops "
              "the run before any change.",
     "permission": "`quicksight:ListUserGroups`"},
] + asset_steps() + [
    {"id": "delete_user", "title": "Delete the idle user", "when": "apply, only after every grant succeeded, with the user's name typed back",
     "service": "quicksight", "operation": "DeleteUserByPrincipalId",
     "params": {"AwsAccountId": "<account-id>", "Namespace": "default", "PrincipalId": "<principal-id>"},
     "check": "it answers without an error. AWS cannot undo it: a user registered again with the same name is a new principal.",
     "permission": "`quicksight:DeleteUserByPrincipalId`",
     "recovery": "a lost answer: do not send it again; step {step:verify_deleted} shows whether the user is gone."},
    {"id": "verify_deleted", "title": "Verify the user is gone", "when": "apply", "service": "quicksight", "operation": "DescribeUser",
     "params": {"AwsAccountId": "<account-id>", "Namespace": "default", "UserName": "<user-name>"},
     "check": "`ResourceNotFoundException`, or a user with another `PrincipalId`: one registered again with the same name, a new principal; "
              "the deleted one is gone.", "permission": "`quicksight:DescribeUser`"},
])
RECOVERY = {
    "planned": ("Approved, nothing sent yet; or AWS refused the first write, so nothing changed.", "Run `apply` again."),
    "granting": ("The recovery record is saved; some grants may have been sent. The user still exists.",
                 "Run `apply` again: it checks each asset's permissions and grants only what is missing. When no write has reached AWS yet, "
                 "it first goes back to `planned`: it reads the user again and saves the recovery record again."),
    "granted": ("Every grant succeeded; the user still exists.", "Run `apply` again: it checks the user and deletes it. When no write has "
                "reached AWS yet, it first reads the user's groups, tags and the assets' permissions again and saves the recovery record again."),
    "delete_submitted": ("The delete was sent.", "Run `apply` again: it checks that the user is gone."),
    "deleted": ("The user is deleted and the receiver holds owner-level permissions on the listed assets that still exist. The recovery record keeps the user's record, groups, tags and "
                "the assets' permissions before the change.",
                "Nothing to clean up. AWS cannot undo the delete: registering a user again gives a new principal, which you add back to the "
                "saved groups and grant the saved permissions (the fix guide's Recovery has the commands)."),
    "failed": ("A write's answer was lost and AWS shows no sign of it, or AWS failed a step. Read `reason`.",
               "Run `status`, then plan again. Nothing is sent again from this record; grants already made stay, and the recovery record lists them."),
    "stopped": ("The user (its record, tags or assets), the receiver or the finding's age changed since the plan, or the plan expired before "
                "anything was sent for it, so nothing more was sent.",
                "Run `status`, then assess and plan again. Grants already made stay; the recovery record lists the permissions before them."),
}
CLEANUP_BY_DATE = False  # `cleanup` removes nothing, so a retention date has no use
CLEANUP_NOTE = ("The recovery record beside `execution.json` keeps the deleted user's record, groups, tags and the assets' permissions "
                "before the change; there is nothing in AWS to delete, so `cleanup` changes nothing.")


def user_name_of(arn):
    """The UserName in a QuickSight user ARN of the default namespace (`...:user/default/<name>`; an IAM user's name holds a `/`)."""
    match = re.fullmatch(r"arn:aws[\w-]*:quicksight:([\w-]+):(\d{12}):user/default/(.+)", str(arn or ""))
    return match and match.group(3)


def region_of(arn):
    return str(arn).split(":")[3] if str(arn).count(":") >= 5 else None


def read_user(ctx, rid, step_id="user", **extra):
    """(user, None), (None, None) when AWS says it does not exist, or (None, error) when the read failed."""
    record = ctx.call(step_id, rid, **extra)
    if "error" in record:
        return (None, None) if record["error"]["code"] == "ResourceNotFoundException" else (None, "%s: %s" % (record["error"]["code"], record["error"]["message"]))
    user = record["output"].get("User")
    if not isinstance(user, dict) or not user.get("PrincipalId"):  # never read as "no such user": only ResourceNotFoundException says that
        return None, "EmptyAnswer: DescribeUser answered without a User and its PrincipalId"
    return user, None


def read_tags(ctx, rid):
    record = ctx.call("user_tags", rid)
    if "error" in record:
        return None, "%s: %s" % (record["error"]["code"], record["error"]["message"])
    tags = record["output"].get("Tags")  # AWS answers Tags: [] for none (live read: 5 of 5 users, one account, 2026-12-08): absent is a failed read
    if not (isinstance(tags, list) and all(isinstance(tag, dict) for tag in tags)):
        return None, "EmptyAnswer: ListTagsForResource answered without a Tags list"
    return {tag.get("Key"): tag.get("Value") for tag in tags}, None


def read_permissions(ctx, rid, kind, asset):
    """(permissions, None), (None, None) when the asset does not exist, or (None, error)."""
    record = ctx.call("read_%s" % kind.lower(), rid, **{"%s-id" % next(s for _, s, _, k in ASSETS if k == kind).replace(" ", "-"): asset})
    if "error" in record:
        return (None, None) if record["error"]["code"] == "ResourceNotFoundException" else (None, "%s: %s" % (record["error"]["code"], record["error"]["message"]))
    if not isinstance(record["output"].get("Permissions"), list):  # never saved or compared as "no permissions"
        return None, "EmptyAnswer: Describe%sPermissions answered without a Permissions list" % kind
    return record["output"]["Permissions"], None


def read_owned(ctx, rid, kind, asset):
    """The permissions of a data set, data source or folder the user owns: (permissions, None), (None, None) when it is gone, or (None, error)."""
    if kind != "Folder":
        return read_permissions(ctx, rid, kind, asset)
    record = ctx.call("read_folder", rid, **{"folder-id": asset})
    if "error" in record:
        return (None, None) if record["error"]["code"] == "ResourceNotFoundException" else (None, "%s: %s" % (record["error"]["code"], record["error"]["message"]))
    if record["output"].get("NextToken"):  # the AWS CLI reads every page: one left is an answer that is not complete
        return None, "IncompleteAnswer: DescribeFolderPermissions answered with a NextToken, so not every permission was read"
    if not isinstance(record["output"].get("Permissions"), list):
        return None, "EmptyAnswer: DescribeFolderPermissions answered without a Permissions list"
    return record["output"]["Permissions"], None


def holds(permissions, principal, kind):
    actions = set()
    for item in permissions or []:
        if isinstance(item, dict) and item.get("Principal") == principal:
            actions |= set(item.get("Actions") or [])
    return set(ACTIONS[kind]) <= actions


def user_view(user):
    return {key: user.get(key) for key in ("Arn", "UserName", "PrincipalId", "Role", "IdentityType", "Email", "Active")} if user else None


def receiver_refusal(receiver, receiver_arn, rid):
    if receiver_arn == rid:  # plan refuses this first; here it guards a plan.json edited after the plan and approved with its new digest
        return "the receiver is the idle user itself"
    if receiver is None:
        return "the receiver %s does not exist" % receiver_arn
    if receiver.get("Arn") != receiver_arn:
        return "the receiver's ARN is %s, not %s" % (receiver.get("Arn"), receiver_arn)
    if receiver.get("Role") not in OWNER_ROLES:
        return "the receiver %s is a %s, not %s; only those roles can own the assets" % (receiver.get("UserName"), receiver.get("Role"), ", ".join(OWNER_ROLES))
    if receiver.get("Active") is False:  # only AWS saying so: an answer without the field is not read as "not active"
        return "the receiver %s is not active (AWS shows Active: false); name an active user as the receiver" % receiver.get("UserName")
    return None


def user_refusal(user, entry):
    if user is None:
        return "the user no longer exists"
    if user.get("Arn") != entry[ID_KEY]:
        return "the user's ARN is %s, not %s" % (user.get("Arn"), entry[ID_KEY])
    if user.get("PrincipalId") != entry["principal_id"]:
        return "the user's PrincipalId is %s; the finding was for %s" % (user.get("PrincipalId"), entry["principal_id"])
    return None


def finding_age_refusal(ctx):
    age = now() - parse_time(ctx.plan["assessment"]["observed_at"])
    if age < -CLOCK_SKEW:
        return "the finding is dated %s, later than now: its time is wrong; run the assessment again" % ctx.plan["assessment"]["observed_at"]
    return "the finding is %s old, more than 24 hours; run the assessment again" % human_age(age) if age > MAX_FINDING_AGE else None


def resource_values(entry, rec):
    return {"account-id": entry.get("account_id"), "user-arn": entry[ID_KEY], "user-name": entry.get("confirm_name") or user_name_of(entry[ID_KEY]),
            "principal-id": entry.get("principal_id"), "receiver-arn": entry.get("receiver_arn"),
            "receiver-name": user_name_of(entry.get("receiver_arn"))}


def plan_resource(ctx, finding, rid):
    """The live check at plan time: reads only."""
    parameters = (finding.get("recommendation") or {}).get("parameters") or {}
    receiver_arn = ctx.options.get("receiver") or parameters.get("toUserArn")
    assets = {key: list(dict.fromkeys(parameters.get(key) or [])) for key, _, _, _ in ASSETS}
    entry = {ID_KEY: rid, "account_id": ctx.plan["account"], "principal_id": parameters.get("fromPrincipalId"), "receiver_arn": receiver_arn,
             "receiver_source": "--receiver" if ctx.options.get("receiver") else "assessment", "assets": assets,
             "estimate": finding.get("costs"), "current": None, "receiver": None, "missing_assets": {}}
    name = user_name_of(rid)
    if not name:
        return dict(entry, refusal="%s is not a QuickSight user ARN of the default namespace" % rid)
    if finding_age_refusal(ctx):  # the skeleton refuses an old finding; a finding dated in the future is refused here
        return dict(entry, refusal=finding_age_refusal(ctx))
    if region_of(rid) != ctx.region:
        return dict(entry, refusal="the user ARN is in %s, not the finding's region %s" % (region_of(rid), ctx.region))
    if not parameters.get("fromPrincipalId") or not all(isinstance(parameters.get(key), list) for key, _, _, _ in ASSETS):
        return dict(entry, refusal="the finding has no fromPrincipalId and asset lists")
    if not user_name_of(receiver_arn) or region_of(receiver_arn) != ctx.region or str(receiver_arn).split(":")[4] != ctx.plan["account"]:
        return dict(entry, refusal="the receiver %s is not a QuickSight user ARN of this account, Region and the default namespace" % receiver_arn)
    if receiver_arn == rid:
        return dict(entry, refusal="the receiver is the idle user itself")
    entry["confirm_name"] = name
    ctx.entries[rid].update(entry)  # what the live check's reads need: the account, the names and the principal
    user, error = read_user(ctx, rid)
    if error:  # a read a later run may answer (a throttle, a server error) writes no plan; any other failed read refuses the user
        return dict(entry, **unread("the user", error))
    entry["current"] = user_view(user)
    refusal = user_refusal(user, entry)
    if refusal:
        return dict(entry, refusal=refusal)
    tags, error = read_tags(ctx, rid)
    if error:
        return dict(entry, **unread("the user's tags", error))
    if "cloudfix:dontFixIt" in tags:
        return dict(entry, refusal="the user carries the cloudfix:dontFixIt tag")
    entry["current"]["tags"] = tags
    receiver, error = read_user(ctx, rid, "receiver")
    if error:
        return dict(entry, **unread("the receiver", error))
    entry["receiver"] = user_view(receiver)
    refusal = receiver_refusal(receiver, receiver_arn, rid)
    if refusal:
        return dict(entry, refusal=refusal)
    held = set()
    for key, singular, _, kind in ASSETS:
        for asset in assets[key]:
            permissions, error = read_permissions(ctx, rid, kind, asset)
            if error:
                return dict(entry, **unread("the permissions of %s %s" % (singular, asset), error))
            if permissions is None:
                entry["missing_assets"].setdefault(key, []).append(asset)
            else:
                held.add("%s/%s" % (key, asset))
    # the searches apply makes before the delete, made here too, so the person is not asked to approve a plan that apply would stop after
    # the grants. The receiver is granted the listed assets that exist. Every user this plan command names counts as one the plan
    # deletes, also one it then refuses: apply, which knows who was refused or stopped, checks again.
    problem = ownership_problem(ctx, rid, held, set(ctx.options[ID_KEY]), True)
    if problem and problem[0] == "unread":
        return dict(entry, **unread(problem[1], problem[2]))
    if problem:  # an answer that is not whole is never "no assets"
        return dict(entry, refusal=problem[1] if problem[0] == "stop" else "%s, so what the user owns is not known" % problem[1])
    if user.get("Role") in ADMIN_ROLES:  # the name typed back is not enough: the person agrees to this apart from it
        entry["confirmations"] = {"confirm_admin_delete": "%s is an administrator of the QuickSight account (role %s), so the delete removes an "
                                                          "administrator; `plan.md`'s apply command carries the option, so the agent runs "
                                                          "that command as printed only when the person's yes covers deleting an "
                                                          "administrator, and otherwise removes the option" % (
                                                              user.get("UserName"), user.get("Role"))}
    return dict(entry, refusal=None)


def describe_resource(entry, plan):
    rid, current, receiver = entry[ID_KEY], entry.get("current") or {}, entry.get("receiver") or {}
    if entry.get("refusal"):
        return "%s is not changed: %s. The change proposal stays the route for it." % (rid, entry["refusal"])
    costs = entry.get("estimate") or {}
    saving = ("an estimated saving of $%.2f a year (%s)" % (costs["annual_savings"], str(costs.get("basis", "")).replace("_", " "))
              if isinstance(costs.get("annual_savings"), (int, float)) else "no saving estimate in the finding")
    listed = "; ".join("%s: %s" % (key, ", ".join(ids)) for key, ids in entry["assets"].items() if ids) or "none listed"
    gone = "; ".join("%s: %s" % (key, ", ".join(ids)) for key, ids in entry.get("missing_assets", {}).items())
    admin = ("" if current.get("Role") not in ADMIN_ROLES else
             " Warning: this user is an administrator of the QuickSight account (role %s), so the delete removes an administrator. Check that "
             "another administrator stays before approving." % current.get("Role"))
    return ("%s (%s, %s) is deleted after %s (%s, from the %s) is granted owner-level permissions on its listed assets (%s), for %s.%s%s "
            "The listed dashboards and analyses are the ones the user can see (the assessment searches them by `QUICKSIGHT_USER`), not only "
            "the ones it owns, so the receiver gets owner-level permissions also on a dashboard or analysis the user could only view. "
            "AWS cannot undo the delete: a user registered again is a new principal, not this one. The user's record, group memberships, "
            "tags and the assets' permissions are saved first as the recovery record; existing permissions are kept, none is revoked. "
            "This plan searched the user's dashboards and analyses, and the data sets, data sources and folders it alone owns, and found none "
            "the finding does not list. It also searched the data sets, data sources and folders the user owns with others: the receiver is not "
            "granted one the finding does not list, and each such one has another owner who stays (a group, or a user this plan does not "
            "delete), so the delete removes only the user's ownership of it and leaves none without an owner. "
            "Before the delete the user's dashboards, analyses, data sets, data sources and sole-owner folders are searched again, and an "
            "asset the plan did not list stops the run; so does a data set, data source or folder the user owns with others when every other "
            "owner is a user this plan deletes. Two limits: only this Region (%s) is searched, so a dashboard or other asset the user owns "
            "in another Region is not found; and themes, templates and topics are not searched, nor are the users of other plans known. Check "
            "those before approving. To approve, the person types the user name `%s`. Nothing changes until then." % (
                current.get("UserName"), current.get("Role"), current.get("IdentityType"), receiver.get("UserName"), receiver.get("Role"),
                entry.get("receiver_source"), listed, saving, (" Gone since the assessment, so not granted: %s." % gone) if gone else "", admin,
                region_of(rid), entry.get("confirm_name")))


def status_resource(ctx, rid, entry, rec):
    """The live user and receiver, from AWS now. Reads only."""
    user, error = read_user(ctx, rid)
    report = {"live": {"error": error} if error else {"exists": user is not None, "role": (user or {}).get("Role")}}
    if rec.get("state") == "deleted":  # done only while AWS agrees: the deleted principal is gone
        if error:
            report["unconfirmed"] = ["in_progress" if retry_later(error.split(":", 1)[0]) else "failed", "the user could not be read: %s" % error]
        elif user is not None and user.get("PrincipalId") == entry.get("principal_id"):
            report["unconfirmed"] = ["failed", "AWS still shows the user with the deleted principal %s" % entry.get("principal_id")]
    receiver, error = read_user(ctx, rid, "receiver")
    report["receiver"] = {"error": error} if error else {"exists": receiver is not None, "role": (receiver or {}).get("Role")}
    report["granted"], report["gone"] = rec.get("granted", []), rec.get("gone", [])
    return report


def cleanup_resource(ctx, rid, entry, rec, approved):
    """The recovery record is a local file: nothing in AWS to delete."""
    return False, None


def next_action(state, rec, execution, halted=None):
    if state == "refused":
        return "nothing: the fixer will not change it; use the change proposal"
    if state == "done":
        return "nothing: already done"
    if state in ("planned", "not_started") and not execution and not halted:
        return "show plan.md and ask; on a yes with the user name typed, run apply with the plan's SHA-256, the person's words and --confirm-name"
    if state in ("failed", "stopped"):
        return "run status, then assess and plan again; nothing more is sent from this plan" + (
            "; the receiver keeps the grants already made, listed in the recovery record" if rec.get("granted") else "")
    if state == "deleted":
        return cleanup_action(rec, execution)
    if halted == "refused":
        return "grant the permission AWS named, then run apply again"
    if halted == "failed":
        return "read the reason AWS gave, then run apply again; it checks the user and the receiver before sending anything"
    return "run apply again later" if halted else "run apply again"


def cleanup_action(rec, execution):
    return "nothing: the user is deleted; keep the recovery record (%s) as the record of what it held" % ((rec.get("recovery") or {}).get("path") or "beside execution.json")


def since(rec, moment=None):
    return now() - parse_time(moment or rec["history"][-1]["at"])


def check_before_write(ctx, rid, entry, rec):
    """The finding's age, the user and the receiver again, just before a write: the user's DescribeUser answer, or None when the user was
    stopped or halted."""
    refusal = finding_age_refusal(ctx)
    user, error = (None, None) if refusal else read_user(ctx, rid)
    if error:
        ctx.read_failed(rid, "the user", error)
        return None
    refusal = refusal or user_refusal(user, entry)
    if not refusal and rec["state"] in ("planned", "granted") and user_view(user) != {k: v for k, v in entry["current"].items() if k != "tags"}:
        refusal = "the user's record differs from the plan's: %s" % json.dumps(user_view(user))
    # a plan an earlier release made has no `confirmations` for an administrator and did not warn of one, so the role is checked here too
    if not refusal and user.get("Role") in ADMIN_ROLES and not ctx.options.get("confirm_admin_delete"):
        refusal = ("%s is an administrator of the QuickSight account (role %s), which is deleted only with --confirm-admin-delete; assess and plan "
                   "again, so the plan warns of it" % (user.get("UserName"), user.get("Role")))
    if not refusal:
        receiver, error = read_user(ctx, rid, "receiver")
        if error:
            ctx.read_failed(rid, "the receiver", error)
            return None
        refusal = receiver_refusal(receiver, entry["receiver_arn"], rid)
    if refusal:
        ctx.move(rid, "stopped", "%s; nothing more was sent" % refusal)
        return None
    return user


def handle_planned(ctx, rid, entry, rec):
    user = check_before_write(ctx, rid, entry, rec)
    if user is None:
        return
    tags, error = read_tags(ctx, rid)
    if error:
        return ctx.read_failed(rid, "the user's tags", error)
    if "cloudfix:dontFixIt" in tags:
        return ctx.move(rid, "stopped", "the user now carries the cloudfix:dontFixIt tag; nothing was sent")
    if not save_recovery(ctx, rid, entry, user, tags):
        return
    ctx.move(rid, "granting", granted=[])


def save_recovery(ctx, rid, entry, user, tags):
    """Read the user's groups and the listed assets' permissions, and save them with the user's record and tags as the recovery record.
    True once saved; otherwise falsy, with the user halted or stopped and nothing sent."""
    record = ctx.call("groups", rid)
    if "error" in record:
        return ctx.read_failed(rid, "the user's groups", "%s: %s" % (record["error"]["code"], record["error"]["message"]))
    if record["output"].get("NextToken"):
        return ctx.move(rid, "stopped", "the group list came back with a NextToken, so the recovery record would miss groups; nothing was sent")
    if not isinstance(record["output"].get("GroupList"), list):  # AWS answers GroupList: [] for none (live read: 5 of 5 users, one account, 2026-12-08)
        return ctx.read_failed(rid, "the user's groups", "EmptyAnswer: ListUserGroups answered without a GroupList list")
    saved = {"user": user, "tags": tags, "groups": [g.get("GroupName") for g in record["output"]["GroupList"]],
             "receiver_arn": entry["receiver_arn"], "permissions": {}}
    for key, singular, _, kind in ASSETS:
        for asset in entry["assets"][key]:
            permissions, error = read_permissions(ctx, rid, kind, asset)
            if error:
                return ctx.read_failed(rid, "the permissions of %s %s" % (singular, asset), error)
            saved["permissions"].setdefault(key, {})[asset] = permissions  # None: the asset no longer exists
    return ctx.keep_recovery(rid, saved)


def handle_granting(ctx, rid, entry, rec):
    if ctx.recovery_stale(rid):
        # an earlier run saved the recovery record and no write has reached AWS since (its first grant was refused, or a read failed):
        # the user's groups, tags and the assets' permissions may have changed, so this run reads and saves them again, as `planned` does.
        # Once this run has saved the record it is no longer stale, so the user comes back here once and goes on. What the earlier run
        # noted as granted or gone is read again too.
        rec.pop("gone", None)
        return ctx.move(rid, "planned", granted=[])
    if check_before_write(ctx, rid, entry, rec) is None:
        return
    for key, singular, _, kind in ASSETS:
        for asset in entry["assets"][key]:
            done = "%s/%s" % (key, asset)
            if done in rec["granted"]:
                continue
            permissions, error = read_permissions(ctx, rid, kind, asset)  # reconciles a lost grant: a grant already made is not sent again
            if error:
                return ctx.read_failed(rid, "the permissions of %s %s" % (singular, asset), error)
            if permissions is None:  # deleted since the assessment: nothing to grant, and not reported as granted
                rec.setdefault("gone", []).append(done)
                ctx.save()
                continue
            if not holds(permissions, entry["receiver_arn"], kind):
                if ctx.write(rid, "grant_%s" % kind.lower(), "granting", **{"%s-id" % singular.replace(" ", "-"): asset}) is None:
                    return
                rec.pop("sending", None)  # the answer came; the read below decides whether the grant took
                ctx.save()
                permissions, error = read_permissions(ctx, rid, kind, asset)  # UpdateDataSetPermissions and UpdateDataSourcePermissions answer no Permissions
                if error:
                    return ctx.read_failed(rid, "the permissions of %s %s" % (singular, asset), error)
                if not holds(permissions, entry["receiver_arn"], kind):
                    return ctx.move(rid, "failed", "after the grant, %s %s does not show the receiver's permissions; nothing is deleted" % (singular, asset))
            rec.pop("answer_lost", None)
            rec.pop("sending", None)
            rec["granted"].append(done)
            ctx.save()
    ctx.move(rid, "granted")


def handle_granted(ctx, rid, entry, rec):
    if since(rec) < GRANT_SETTLE:  # let the grants settle before the delete, as the hosted fixer does
        return
    user = check_before_write(ctx, rid, entry, rec)
    if user is None:
        return
    tags, error = read_tags(ctx, rid)
    if error:
        return ctx.read_failed(rid, "the user's tags", error)
    if "cloudfix:dontFixIt" in tags:
        return ctx.move(rid, "stopped", "the user now carries the cloudfix:dontFixIt tag; it was not deleted, and the grants already made stay")
    # reached without a write (no listed asset, or the receiver held each one) and an earlier run sent nothing (its delete was refused, or
    # a read failed): the record is that run's copy, so it is read and saved again here, in place; going back to `planned` would restart
    # the settle wait on every run
    if ctx.recovery_stale(rid) and not save_recovery(ctx, rid, entry, user, tags):
        return
    held = set()  # the granted assets that still exist and still show the receiver: the only ones a search hit may be
    for key, singular, _, kind in ASSETS:  # a grant revoked since it was made would leave its asset without an owner
        for asset in entry["assets"][key]:
            if "%s/%s" % (key, asset) not in rec["granted"]:
                continue
            permissions, error = read_permissions(ctx, rid, kind, asset)
            if error:
                return ctx.read_failed(rid, "the permissions of %s %s" % (singular, asset), error)
            if permissions is not None:
                held.add("%s/%s" % (key, asset))
            if permissions is not None and not holds(permissions, entry["receiver_arn"], kind):
                return ctx.move(rid, "stopped", "%s %s no longer shows the receiver's permissions, so the receiver would not own it; the user was "
                                                "not deleted, the grants already made stay; assess and plan again" % (singular, asset))
    leaving = {other[ID_KEY] for other in ctx.plan[RESOURCES_KEY]  # the users this plan may still delete, this one too; a stopped one stays
               if not other.get("refusal") and not other.get("done") and ctx.record(other[ID_KEY]).get("state") != "stopped"}
    problem = ownership_problem(ctx, rid, held, leaving, False)  # plan made these checks too; an asset, a folder or an owner may have changed since
    if problem and problem[0] == "unread":
        return ctx.read_failed(rid, problem[1], problem[2])
    if problem and problem[0] == "incomplete":  # not a stop: a later run that gets the whole answer goes on
        return ctx.halt(rid, "%s, so the delete was not sent" % problem[1], False)
    if problem:
        return ctx.move(rid, "stopped", problem[1])
    if ctx.write(rid, "delete_user", "delete_submitted") is None:
        return
    ctx.move(rid, "delete_submitted")


def ownership_problem(ctx, rid, held, leaving, planning):
    """What deleting the user would leave without an owner, or None. It makes the assessment's asset searches and the folder search, then
    searches what the user owns with others and reads the permissions of each one the receiver does not hold. Reads only: plan runs it
    before anyone approves, and apply runs it again before the delete. `held` holds the "<key>/<ID>" the receiver holds (at plan: the
    listed assets that exist, which apply grants it); `leaving` holds the ARNs of the users the plan deletes. The answer is ("stop",
    why), ("unread", what, error) for a read that failed, or ("incomplete", why) for an answer that is not whole; the caller refuses,
    stops or halts with it. `planning` picks the words: at plan nothing was sent."""
    kept = "" if planning else "it was not deleted, the grants already made stay; "
    for key, _, _, collection, id_field in SEARCHES:  # an asset the plan did not list would lose its owner with the user
        found, problem = search(ctx, rid, "search_%s" % key.lower(), "the user's %s" % key, key, collection, id_field)
        if problem:
            return problem
        # compared with the grants made, not with the plan: an asset read as gone (at plan, at its grant or just before the delete) but
        # still found is not one the receiver holds, so the two answers disagree: plan refuses the user; apply stops the run for good
        # (`stopped`, nothing deleted), and a new plan is needed
        unlisted = [asset for asset in found if "%s/%s" % (key, asset) not in held]  # every folder: `held` holds none
        if unlisted and key == "folders":
            return "stop", ("the user is the sole owner of folder %s, which the fixer does not hand over; %sgive the folder another owner, then "
                            "assess and plan again" % (", ".join(unlisted), kept))
        if unlisted and planning:
            return "stop", ("the search of the user's %s found %s, which the receiver would not be granted: the finding does not list it, or "
                            "AWS read it as gone; assess and plan again" % (key, ", ".join(unlisted)))
        if unlisted:
            return "stop", "the user now owns %s %s, which the receiver was not granted; %sassess and plan again" % (key, ", ".join(unlisted), kept)
    shared = []  # what the user owns, with others too, that the receiver does not: every search is read whole before any of it
    for key, singular, _, collection, id_field, kind in OWNED:
        found, problem = search(ctx, rid, "owned_%s" % key.lower(), "every %s the user owns" % singular, key, collection, id_field)
        if problem:
            return problem
        shared += [(singular, kind, asset) for asset in found if "%s/%s" % (key, asset) not in held]
    for singular, kind, asset in shared:  # its other owners may all be users this plan deletes
        permissions, error = read_owned(ctx, rid, kind, asset)
        if error:
            return "unread", "the permissions of %s %s" % (singular, asset), error
        if permissions is not None and not any(
                isinstance(item, dict) and item.get("Principal") not in leaving and isinstance(item.get("Actions"), list)
                and "quicksight:Update%sPermissions" % kind in item["Actions"] for item in permissions):
            who = "users this plan command names (each counts as deleted, also one the plan refuses)" if planning else "users this plan deletes"
            return "stop", ("%s %s has no owner but %s, so it would be left without one; %sgive it another owner, then assess and plan again" % (
                singular, asset, who, "" if planning else "the user was not deleted, the grants already made stay; "))
    return None


def search(ctx, rid, step_id, what, key, collection, id_field):
    """One search of the user's assets: (the IDs it found, None), or (None, why not): ("unread", what, error) for a read that failed,
    ("incomplete", why) for an answer that is not whole, which is never "no assets". It halts and records nothing, so plan can use it."""
    record = ctx.call(step_id, rid)
    if key == "folders" and record.get("error", {}).get("code") == "UnsupportedUserEditionException":
        return [], None  # folders are an Enterprise edition feature: an edition without them has no folder that would lose its owner
    if "error" in record:
        return None, ("unread", what, "%s: %s" % (record["error"]["code"], record["error"]["message"]))
    if record["output"].get("NextToken"):
        return None, ("incomplete", "the search of %s did not return every page" % what)
    if not isinstance(record["output"].get(collection), list):  # never read as "no assets": the assessment refuses such an answer too
        return None, ("incomplete", "the search of %s answered without %s" % (what, collection))
    if not all(isinstance(item, dict) and item.get(id_field) for item in record["output"][collection]):  # an asset it cannot name
        return None, ("incomplete", "the search of %s answered with an item without its %s" % (what, id_field))
    return sorted(item[id_field] for item in record["output"][collection] if key != "analyses" or item.get("Status") != "DELETED"), None


def handle_delete_submitted(ctx, rid, entry, rec):
    user, error = read_user(ctx, rid, "verify_deleted")
    if error:
        return ctx.read_failed(rid, "the user", error)
    if user is None or user.get("PrincipalId") != entry["principal_id"]:  # a user registered again with the name is a new principal
        rec.pop("answer_lost", None)
        return ctx.move(rid, "deleted", **({} if user is None else {"registered_again": user_view(user)}))
    lost = rec.get("answer_lost")
    if since(rec, lost["at"] if lost else None) >= RECONCILE_GRACE:
        return ctx.move(rid, "failed", ("the answer to DeleteUserByPrincipalId was lost and the user still exists, so it was not deleted; plan again" if lost
                                        else "AWS accepted the delete but the user still exists after 5 minutes; run status"))


HANDLERS = {"planned": handle_planned, "granting": handle_granting, "granted": handle_granted, "delete_submitted": handle_delete_submitted}

if __name__ == "__main__":
    sys.exit(main())
