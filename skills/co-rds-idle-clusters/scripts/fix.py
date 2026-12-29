#!/usr/bin/env python3
"""Delete the idle RDS databases a saved CloudFix Agent API answer recommended, keeping a final snapshot, only after the person approves the plan and types the identifier.
Standard library only; AWS calls go through the AWS CLI v2. The commands are the ones in ../references/fix-guide.md.
Commands: plan (no change), apply (the approved plan), status (no change), cleanup (deletes nothing), guide.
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

# RDS idle clusters: the skill's definitions the skeleton reads. The change is the hosted fixer's: an instance is deleted with a final
# snapshot (a read replica, which takes no final snapshot, gets a snapshot first); an Aurora cluster's members are deleted, then the
# cluster with a final snapshot; a Multi-AZ DB cluster (engine mysql or postgres) goes to DeleteDBCluster alone; the snapshot is tagged
# with the saved configuration. It is made more safely: a finding no older than 24 hours, deletion protection refused, the database
# checked live before each write, its configuration saved before the first write, the delete only with the identifier typed back, and
# the final snapshot of a standalone instance waited for and tagged, which the hosted fixer skips. The fixer never deletes a snapshot.
SKILL_ID, FIXER_ID = "cloudfix-agent-api/RDSCleanupIdleClusters", "rds-idle-clusters"
RESOURCES_KEY, ID_KEY = "databases", "database_arn"
ALLOWED_READS = frozenset({("sts", "GetCallerIdentity"), ("rds", "DescribeDBInstances"), ("rds", "DescribeDBSnapshots"),
                           ("rds", "DescribeDBClusters"), ("rds", "DescribeDBClusterSnapshots"), ("rds", "DescribeGlobalClusters")})
ALLOWED_WRITES = frozenset({("rds", "CreateDBSnapshot"), ("rds", "DeleteDBInstance"), ("rds", "DeleteDBCluster"), ("rds", "AddTagsToResource")})
STATES = ("planned", "snapshot_requested", "snapshot_completed", "members_deleting", "members_deleted", "delete_submitted", "deleted", "verified",
          "failed", "stopped")
TERMINAL_STATES = ("verified", "failed", "stopped")
ACT_NOW_STATES = ("snapshot_completed", "members_deleting", "members_deleted", "deleted")  # the next step needs no wait on AWS
RETRY_LATER = ("InvalidDBInstanceState", "InvalidDBInstanceStateFault", "InvalidDBClusterStateFault", "Throttling", "ThrottlingException",
               "RequestLimitExceeded")  # busy or throttled: AWS made no change; try again later. A snapshot quota needs the person: failed
MAX_FINDING_AGE = datetime.timedelta(hours=24)  # a deletion rests on a finding made the same day
RECOVERY_RECORD = True  # the database's configuration is saved beside execution.json before the first write
RECONCILE_GRACE = datetime.timedelta(minutes=5)  # how long after a lost answer AWS may take to show the snapshot or the delete
WAIT_LIMIT = datetime.timedelta(hours=6)  # after this long in one waiting state, the person looks: apply stops exiting 3
CLOCK_SKEW = datetime.timedelta(minutes=5)  # a finding dated later than now by more than this is refused: its time is wrong
PLAN_OPTIONS = APPLY_OPTIONS = ()
MULTI_AZ_ENGINES = ("mysql", "postgres")  # a Multi-AZ DB cluster: DeleteDBCluster deletes its instances with it
BUSY_STATUSES = ("backing-up", "backtracking", "configuring-enhanced-monitoring", "configuring-iam-database-auth", "configuring-log-exports",
                 "failing-over", "maintenance", "modifying", "rebooting", "resetting-master-credentials", "starting", "storage-optimization",
                 "upgrading")  # AWS returns the database to available on its own: before the first write, apply waits instead of stopping
BASE_TAGS = [{"Key": "cloudfix-ai:fixer", "Value": FIXER_ID}, {"Key": "cloudfix-ai:originalResourceId", "Value": "<database-arn>"},
             {"Key": "cloudfix-ai:planId", "Value": "<plan-id>"}, {"Key": "cloudfix-ai:executionDate", "Value": "<execution-date>"}]
INSTANCE_FIELDS = ("DBInstanceClass", "Engine", "EngineVersion", "AvailabilityZone", "MultiAZ", "StorageType", "AllocatedStorage", "Iops",
                   "StorageThroughput", "DBParameterGroup", "DBSubnetGroup", "VpcSecurityGroups", "Port", "PubliclyAccessible", "KmsKeyId",
                   "ReadReplicaSourceDBInstanceIdentifier")
CLUSTER_FIELDS = ("Engine", "EngineVersion", "EngineMode", "DBClusterParameterGroup", "DBSubnetGroup", "Port", "VpcSecurityGroups",
                  "AvailabilityZones", "DBClusterInstanceClass", "StorageType", "AllocatedStorage", "Iops", "KmsKeyId",
                  "IAMDatabaseAuthenticationEnabled")
SCALING_FIELDS = ("MinCapacity", "MaxCapacity", "SecondsUntilAutoPause")  # ServerlessV2ScalingConfiguration, saved as ServerlessV2<field>
MEMBER_FIELDS = ("DBInstanceIdentifier", "DBInstanceClass", "AvailabilityZone", "IsClusterWriter", "DBParameterGroup")
MAX_TAGS = 50  # RDS allows 50 tags on a resource
PLACEHOLDERS = (("region", "the finding's region"), ("database-arn", "the finding's instance or cluster ARN"),
                ("instance-id", "the DB instance identifier"), ("cluster-id", "the DB cluster identifier"),
                ("identifier", "the instance or cluster identifier"),
                ("member-id", "each member instance of an Aurora cluster, as step 10 lists them"),
                ("snapshot-id", "`cloudfix-ai-<identifier>-<plan-id>`, the final snapshot's identifier"),
                ("engine", "the saved engine, `configuration.Engine` in the recovery record"),
                ("instance-class", "the saved class: `configuration.DBInstanceClass` for an instance, each member's `DBInstanceClass` in "
                                   "`member_configurations` for a cluster, in the recovery record"),
                ("min-capacity", "the saved Serverless v2 minimum, `configuration.ServerlessV2MinCapacity` in the recovery record"),
                ("max-capacity", "the saved Serverless v2 maximum, `configuration.ServerlessV2MaxCapacity` in the recovery record"),
                ("snapshot-arn", "the snapshot's `DBSnapshotArn` (step 3) or `DBClusterSnapshotArn` (step 11)"),
                ("snapshot-tags", "the four `cloudfix-ai:*` tags (step 4 lists them) and the saved configuration, from the recovery record"),
                ("plan-id", "the plan's ID (`plan_id` in `plan.json`)"), ("execution-date", "the UTC date the change starts, as YYYY-MM-DD"))
STEPS = (
    {"id": "account", "title": "Check the account", "when": "plan, apply, status", "service": "sts", "operation": "GetCallerIdentity", "params": {},
     "check": "`Account` is the account the finding is for; otherwise stop, the credentials point at another account.",
     "permission": "none (`sts:GetCallerIdentity` needs no permission)"},
    {"id": "instance", "kinds": ["instance", "replica"], "title": "Check the instance", "when": "an instance finding: plan, and apply before each write", "service": "rds",
     "operation": "DescribeDBInstances", "params": {"DBInstanceIdentifier": "<instance-id>"},
     "check": "the instance exists with `DBInstanceArn` `<database-arn>`; `DBInstanceStatus` is `available` (before the first write, a status "
              "AWS clears on its own, such as `backing-up`, `modifying` or `configuring-*`, is waited for: apply exits 3); `DeletionProtection` is false; it "
              "belongs to no cluster (`DBClusterIdentifier` absent) and is the source of no read replica; no `cloudfix:dontFixIt` tag in `TagList`, "
              "whatever its value. An answer without the `TagList` or `ReadReplicaDBInstanceIdentifiers` list, or with a "
              "`ReadReplicaDBClusterIdentifiers` that is not a list, is refused: an empty list is \"none\", a missing one is unknown. AWS "
              "leaves `ReadReplicaDBClusterIdentifiers` out when there is no replica cluster, so its absence means none. The finding is no older than 24 hours (`run.observed_at`); before the first write, nothing differs from what "
              "the plan recorded. `ReadReplicaSourceDBInstanceIdentifier` set: it is a read replica, which takes no final snapshot (step 4).",
     "permission": "`rds:DescribeDBInstances`", "recovery": "`DBInstanceNotFound`: the instance is gone; nothing to change."},
    {"id": "snapshot", "kinds": ["instance", "replica"], "title": "Check the instance snapshot", "when": "an instance finding: apply, before and after each write, and every 15 "
     "seconds while waiting", "service": "rds", "operation": "DescribeDBSnapshots", "params": {"DBSnapshotIdentifier": "<snapshot-id>"},
     "check": "before the first write, `DBSnapshotNotFound`: no snapshot of this plan yet. Afterwards, wait until `Status` is `available`; its "
              "`DBInstanceIdentifier` is `<instance-id>`. Its name carries the plan's ID, so a lost answer is reconciled by this read.",
     "permission": "`rds:DescribeDBSnapshots`"},
    {"id": "replica_snapshot", "kinds": ["replica"], "title": "Snapshot a read replica", "when": "apply, only for a read replica, before its delete", "service": "rds",
     "operation": "CreateDBSnapshot", "params": {"DBInstanceIdentifier": "<instance-id>", "DBSnapshotIdentifier": "<snapshot-id>", "Tags": BASE_TAGS},
     "iam": ["rds:CreateDBSnapshot", "rds:AddTagsToResource"],
     "check": "it answers with the `DBSnapshot`; wait with step 3 until it is `available` before the delete.",
     "permission": "`rds:CreateDBSnapshot`, and `rds:AddTagsToResource` for the `Tags` it sends",
     "recovery": "nothing is deleted yet. A lost answer: do not send it again; step 3 shows whether AWS made the snapshot."},
    {"id": "delete_instance", "kinds": ["instance"], "title": "Delete the instance with a final snapshot", "when": "apply, for an instance that is not a read replica, "
     "with the identifier typed back", "service": "rds", "operation": "DeleteDBInstance",
     "params": {"DBInstanceIdentifier": "<instance-id>", "FinalDBSnapshotIdentifier": "<snapshot-id>", "DeleteAutomatedBackups": False},
     "iam": ["rds:DeleteDBInstance", "rds:CreateDBSnapshot"],
     "check": "it answers with the `DBInstance` in `deleting`. AWS cannot undo it: a database restored from the snapshot is a new instance. "
              "`--no-delete-automated-backups` keeps the instance's automated backups until their retention period ends: without it AWS "
              "deletes them with the instance, and a final snapshot that then fails leaves nothing to restore from.",
     "permission": "`rds:DeleteDBInstance`, and `rds:CreateDBSnapshot` for the final snapshot",
     "recovery": "`InvalidDBInstanceState`: nothing changed; run it again once the instance is `available`. "
                 "`DBInstanceAutomatedBackupQuotaExceeded`: nothing changed; delete a retained automated backup that is not needed, then run "
                 "it again. A lost answer: do not send it again; step {step:instance} shows whether the instance is `deleting` or gone."},
    {"id": "delete_replica", "kinds": ["replica"], "title": "Delete the read replica", "when": "apply, for a read replica, once its snapshot is available, with the "
     "identifier typed back", "service": "rds", "operation": "DeleteDBInstance",
     "params": {"DBInstanceIdentifier": "<instance-id>", "SkipFinalSnapshot": True},
     "check": "just before it, step 3 shows the snapshot of step 4 `available` and of `<instance-id>`; otherwise nothing is deleted. It answers "
              "with the `DBInstance` in `deleting`; that snapshot is its recovery point.", "permission": "`rds:DeleteDBInstance`",
     "recovery": "a lost answer: do not send it again; step 2 shows whether the replica is `deleting` or gone."},
    {"id": "wait_deleted", "kinds": ["instance", "replica"], "title": "Wait for the instance's delete", "when": "an instance finding: apply, every 15 seconds", "service": "rds",
     "operation": "DescribeDBInstances", "params": {"DBInstanceIdentifier": "<instance-id>"},
     "check": "`DBInstanceNotFound`: the instance is gone; an instance with another `DbiResourceId` than the plan recorded is a new one "
              "under the same identifier, and the planned one is gone too. Then the snapshot (step 3) is `available`.",
     "permission": "`rds:DescribeDBInstances`"},
    {"id": "cluster", "kinds": ["aurora", "multi_az"], "title": "Check the cluster", "when": "a cluster finding: plan, and apply before each write", "service": "rds",
     "operation": "DescribeDBClusters", "params": {"DBClusterIdentifier": "<cluster-id>"},
     "check": "the cluster exists with `DBClusterArn` `<database-arn>`; `Status` is `available` (a status AWS clears on its own, such as "
              "`backing-up` or `modifying`, is waited for: apply exits 3); `DeletionProtection` is false; `Engine` is "
              "`aurora-mysql` or `aurora-postgresql` (an Aurora cluster) or `mysql` or `postgres` (a Multi-AZ DB cluster); it is no replica "
              "(`ReplicationSourceIdentifier` absent) and has none (`ReadReplicaIdentifiers` empty); no `cloudfix:dontFixIt` tag in `TagList`, "
              "whatever its value. An answer without the `TagList` or `ReadReplicaIdentifiers` list is refused. The finding is no older than 24 hours; before the first write, nothing differs from what the plan recorded.",
     "permission": "`rds:DescribeDBClusters`", "recovery": "`DBClusterNotFoundFault`: the cluster is gone; nothing to change."},
    {"id": "global_clusters", "kinds": ["aurora", "multi_az"], "title": "Check that the cluster is in no global database",
     "when": "a cluster finding: plan, and apply before the first delete", "service": "rds", "operation": "DescribeGlobalClusters", "params": {},
     "check": "no `GlobalClusterMembers[].DBClusterArn` is `<database-arn>`. A member of a global database is refused: AWS refuses its delete "
              "only after its instances are gone. (An older AWS CLI drops `GlobalClusterIdentifier` from step 8's answer, so this read decides.)",
     "permission": "`rds:DescribeGlobalClusters`"},
    {"id": "members", "kinds": ["aurora", "multi_az"], "title": "Read the cluster's members", "when": "a cluster finding: plan, and apply while deleting an Aurora cluster's members",
     "service": "rds", "operation": "DescribeDBInstances", "params": {"Filters": [{"Name": "db-cluster-id", "Values": ["<cluster-id>"]}]},
     "check": "each member's configuration is saved before the first write. While deleting an Aurora cluster's members, a member that is "
              "`deleting` or no longer listed is not sent again; a member missing from the answer that this run did not delete is taken as "
              "deleted only once the cluster's own member list (step 8) leaves it out too, and the run goes on; while the cluster still lists "
              "it, the answer is a failed read and the run sends nothing more.",
     "permission": "`rds:DescribeDBInstances`"},
    {"id": "cluster_snapshot", "kinds": ["aurora", "multi_az"], "title": "Check the cluster snapshot", "when": "a cluster finding: apply, before the cluster's delete and every 15 "
     "seconds after it", "service": "rds", "operation": "DescribeDBClusterSnapshots", "params": {"DBClusterSnapshotIdentifier": "<snapshot-id>"},
     "check": "before the delete, `DBClusterSnapshotNotFoundFault`. After it, wait until `Status` is `available`; its `DBClusterIdentifier` is "
              "`<cluster-id>`.", "permission": "`rds:DescribeDBClusterSnapshots`"},
    {"id": "delete_member", "kinds": ["aurora"], "title": "Delete each member of an Aurora cluster", "when": "apply, for an Aurora cluster, with the identifier typed "
     "back, once per member", "service": "rds", "operation": "DeleteDBInstance", "params": {"DBInstanceIdentifier": "<member-id>"},
     "check": "it answers with the `DBInstance` in `deleting`. An Aurora member takes no final snapshot: the cluster's final snapshot (step 13) "
              "holds the data. Wait with step 10 until no member is listed.",
     "permission": "`rds:DeleteDBInstance`",
     "recovery": "the cluster and its data stay until the cluster's delete. A lost answer: step 10 shows whether the member is `deleting` or gone; "
                 "a member still `available` a few minutes later did not get it, and its delete is sent again."},
    {"id": "delete_cluster", "kinds": ["aurora"], "title": "Delete the Aurora cluster with a final snapshot", "when": "apply, once an Aurora cluster has no "
     "member, with the identifier typed back", "service": "rds", "operation": "DeleteDBCluster",
     "params": {"DBClusterIdentifier": "<cluster-id>", "FinalDBSnapshotIdentifier": "<snapshot-id>", "DeleteAutomatedBackups": False},
     "iam": ["rds:DeleteDBCluster", "rds:CreateDBClusterSnapshot"],
     "check": "it answers with the `DBCluster` in `deleting`. AWS cannot undo it: a "
              "cluster restored from the snapshot is a new cluster. `--no-delete-automated-backups` keeps the cluster's automated backups "
              "until their retention period ends: without it AWS deletes them with the cluster, and a final snapshot that then fails "
              "leaves nothing to restore from.",
     "permission": "`rds:DeleteDBCluster`, and `rds:CreateDBClusterSnapshot` for the final snapshot",
     "recovery": "`InvalidDBClusterStateFault`: nothing changed; run it again once the cluster is `available`. "
                 "`DBClusterAutomatedBackupQuotaExceededFault`: nothing changed; delete a retained automated backup that is not needed, then "
                 "run it again. A lost answer: do not send it again; step {step:wait_cluster_deleted} shows whether the cluster is `deleting` or "
                 "gone."},
    {"id": "delete_multi_az_cluster", "kinds": ["multi_az"], "title": "Delete the Multi-AZ DB cluster with a final snapshot", "when": "apply, for a Multi-AZ DB "
     "cluster, with the identifier typed back", "service": "rds", "operation": "DeleteDBCluster",
     "params": {"DBClusterIdentifier": "<cluster-id>", "FinalDBSnapshotIdentifier": "<snapshot-id>"},
     "iam": ["rds:DeleteDBCluster", "rds:CreateDBClusterSnapshot"],
     "check": "it answers with the `DBCluster` in `deleting`. The cluster's instances are deleted with it. AWS cannot undo it: a cluster "
              "restored from the snapshot is a new cluster. AWS does not retain the automated backups of a Multi-AZ DB cluster: they go with "
              "it, and a final snapshot that then fails leaves nothing to restore from.",
     "permission": "`rds:DeleteDBCluster`, and `rds:CreateDBClusterSnapshot` for the final snapshot",
     "recovery": "`InvalidDBClusterStateFault`: nothing changed; run it again once the cluster is `available`. A lost answer: do not send it "
                 "again; step {step:wait_cluster_deleted} shows whether the cluster is `deleting` or gone."},
    {"id": "wait_cluster_deleted", "kinds": ["aurora", "multi_az"], "title": "Wait for the cluster's delete", "when": "a cluster finding: apply, every 15 seconds", "service": "rds",
     "operation": "DescribeDBClusters", "params": {"DBClusterIdentifier": "<cluster-id>"},
     "check": "`DBClusterNotFoundFault`: the cluster is gone; a cluster with another `DbClusterResourceId` than the plan recorded is a new "
              "one under the same identifier, and the planned one is gone too. Then the cluster snapshot (step 11) is `available`.",
     "permission": "`rds:DescribeDBClusters`"},
    {"id": "tag_snapshot", "title": "Tag the final snapshot with the saved configuration", "when": "apply, once the database is gone and its "
     "snapshot is available", "service": "rds", "operation": "AddTagsToResource", "params": {"ResourceName": "<snapshot-arn>", "Tags": "<snapshot-tags>"},
     "check": "the snapshot carries the `cloudfix-ai:*` tags with the saved configuration: an instance's class, engine, zone, parameter group, "
              "subnet group and security groups; a cluster's engine, parameter group, subnet group, security groups and each member's class "
              "and zone.", "permission": "`rds:AddTagsToResource`",
     "recovery": "the delete is done; only the tags are missing. Sending it again is safe."},
)
CREATE_MEMBER = ("aws rds create-db-instance --db-instance-identifier <member-id> --db-cluster-identifier <cluster-id> --engine <engine> "
                 "--db-instance-class <instance-class> --region <region>")  # adds one saved member to a cluster; a person runs it
SCALING_FLAG = "--serverless-v2-scaling-configuration MinCapacity=<min-capacity>,MaxCapacity=<max-capacity>"
RECOVERY = {
    "planned": ("Approved, nothing sent yet; or the database was busy (`backing-up`, `modifying`), or AWS refused the first write, so nothing "
                "changed.", "Run `apply` again."),
    "snapshot_requested": ("The read replica's snapshot was requested; the replica is unchanged.", "Run `apply` again: it waits for the snapshot."),
    "snapshot_completed": ("The read replica's snapshot is available; the replica is unchanged.", "Run `apply` again: it checks the replica and deletes it."),
    "members_deleting": ("The Aurora cluster's members are being deleted; the cluster and its data are kept. A halt names the members "
                         "already deleted.", "Run `apply` again, after acting on any halt's reason: it deletes only the members not yet "
                         "deleting, then waits until none is left."),
    "members_deleted": ("The Aurora cluster has no member left; the cluster and its data are unchanged.",
                        "Run `apply` again: it checks the cluster and deletes it with a final snapshot. To keep it instead, add an instance to it, "
                        "with a member's saved values from the recovery record: `" + CREATE_MEMBER + "`."),
    "delete_submitted": ("The delete was sent; AWS takes the final snapshot and deletes the database.", "Run `apply` again: it waits for both."),
    "deleted": ("The database is gone and its final snapshot is available, not yet tagged.", "Run `apply` again: it tags the snapshot."),
    "verified": ("The database is deleted. Its final snapshot, tagged with the saved configuration, and the recovery record are the recovery point.",
                 "Nothing runs on its own and the fixer never deletes the snapshot. To bring the database back, restore it from the snapshot "
                 "with the saved values from the recovery record. An instance: `aws rds restore-db-instance-from-db-snapshot "
                 "--db-instance-identifier <instance-id> --db-snapshot-identifier <snapshot-id> --db-instance-class <instance-class> --region "
                 "<region>`. A cluster: `aws rds restore-db-cluster-from-snapshot --db-cluster-identifier <cluster-id> --snapshot-identifier "
                 "<snapshot-id> --engine <engine> --region <region>` (with a `db.serverless` member, add `" + SCALING_FLAG + "`: without it "
                 "AWS refuses that member), then for each Aurora member `" + CREATE_MEMBER + "`. Add the saved subnet group, security groups "
                 "and parameter group with their flags "
                 "(a Multi-AZ DB cluster also needs `--db-cluster-instance-class` and its storage). It is a new database with a new endpoint. "
                 "Delete the snapshot yourself only once it is not needed."),
    "failed": ("A write's answer was lost and AWS shows no sign of it, or AWS failed a step. Read `reason`.",
               "If the database is gone and its final snapshot is missing or failed, `reason` has the restore command from its kept automated "
               "backups, if any: run it before their retention period ends, with the saved subnet group, security groups and parameter group, "
               "and for an instance the option group (`--option-group-name`, from the recovery record's `instance.OptionGroupMemberships`). "
               "A restored Aurora cluster has no instance: then create each saved member with the `create-db-instance` command `reason` "
               "gives, or nothing can connect to it. Otherwise run `status`, then assess and plan again. Nothing is sent "
               "again from this record."),
    "stopped": ("Before the first delete, the database or the finding's age changed since the plan, a snapshot with the plan's name already "
                "existed, or the plan expired before anything was sent for it, so nothing was deleted. A read replica's snapshot taken before the stop is kept, and billed: `reason` names it.",
                "Run `status`, then assess and plan again. Delete a kept replica snapshot yourself once it is not needed: `aws rds "
                "delete-db-snapshot --db-snapshot-identifier <snapshot-id> --region <region>`."),
}
CLEANUP_BY_DATE = False  # `cleanup` removes nothing, so a retention date has no use
CLEANUP_NOTE = ("The final snapshot is the lasting copy of the deleted database (the automated backups AWS keeps, none for a Multi-AZ DB "
                "cluster, expire with their retention period): the fixer keeps it, and `cleanup` deletes nothing. It is billed "
                "until you delete it yourself, once the database is surely not needed: `aws rds delete-db-snapshot --db-snapshot-identifier "
                "<snapshot-id> --region <region>` for an instance, `aws rds delete-db-cluster-snapshot --db-cluster-snapshot-identifier "
                "<snapshot-id> --region <region>` for a cluster.")


def tags_of(item):
    return {tag.get("Key"): tag.get("Value") for tag in item.get("TagList") or [] if isinstance(tag, dict)}


def unlisted(live, keys):
    """The first of `keys` the answer does not give as a list: an absent list is never read as "no tag" or "no replica"."""
    return next(("the answer has no %s list, so the fixer cannot check it; nothing is deleted" % key for key in keys
                 if not isinstance(live.get(key), list)), None)


def listed(live, key):
    """The answer's list under `key`, or [] when it is absent or not a list (the refusal checks say which is allowed)."""
    return [str(name) for name in live[key]] if isinstance(live.get(key), list) else []


def kind_and_name(arn):
    """('instance' | 'cluster', identifier) from an RDS ARN, or (None, None)."""
    match = re.fullmatch(r"arn:aws[\w-]*:rds:[\w-]+:\d{12}:(db|cluster):([A-Za-z][\w-]*)", str(arn or ""))
    return ({"db": "instance", "cluster": "cluster"}[match.group(1)], match.group(2)) if match else (None, None)


def snapshot_id(entry, plan_id):
    return "cloudfix-ai-%s-%s" % (entry["name"], plan_id)


def tag_value(value):
    """A value RDS takes as a tag value (at most 256 characters of letters, digits, spaces and _.:/=+-@), or None."""
    if value is None:
        return None
    text = " ".join(map(str, value)) if isinstance(value, list) else str(value).lower() if isinstance(value, bool) else str(value)
    return text if len(text) <= 256 and re.fullmatch(r"[\w\s.:/=+\-@]*", text) else None


def instance_config(live):
    config = {key: live.get(key) for key in INSTANCE_FIELDS}
    config["DBParameterGroup"] = [g.get("DBParameterGroupName") for g in live.get("DBParameterGroups") or []]
    config["DBSubnetGroup"] = (live.get("DBSubnetGroup") or {}).get("DBSubnetGroupName")
    config["VpcSecurityGroups"] = [g.get("VpcSecurityGroupId") for g in live.get("VpcSecurityGroups") or []]
    config["Port"] = (live.get("Endpoint") or {}).get("Port")
    return config


def cluster_config(live):
    config = {key: live.get(key) for key in CLUSTER_FIELDS}
    config["VpcSecurityGroups"] = [g.get("VpcSecurityGroupId") for g in live.get("VpcSecurityGroups") or []]
    # a restored cluster has no Serverless v2 scaling configuration, and AWS refuses a db.serverless member without one
    scaling = live.get("ServerlessV2ScalingConfiguration")
    scaling = scaling if isinstance(scaling, dict) else {}
    for key in SCALING_FIELDS:
        config["ServerlessV2" + key] = scaling.get(key)
    return config


def member_configs(live, members):
    """Each member's configuration, in the cluster's member order; the writer flag comes from the cluster."""
    writers = {m.get("DBInstanceIdentifier"): m.get("IsClusterWriter") for m in live.get("DBClusterMembers") or []}
    by_name = {m.get("DBInstanceIdentifier"): m for m in members}
    return [{"DBInstanceIdentifier": name, "DBInstanceClass": (by_name.get(name) or {}).get("DBInstanceClass"),
             "AvailabilityZone": (by_name.get(name) or {}).get("AvailabilityZone"), "IsClusterWriter": writers[name],
             "DBParameterGroup": [g.get("DBParameterGroupName") for g in (by_name.get(name) or {}).get("DBParameterGroups") or []]}
            for name in sorted(writers)]


def config_tags(prefix, config):
    return [{"Key": "%s:%s" % (prefix, key), "Value": tag_value(value)} for key, value in config.items() if tag_value(value) not in (None, "")]


def instance_current(live):
    return {"arn": live.get("DBInstanceArn"), "status": live.get("DBInstanceStatus"), "deletion_protection": live.get("DeletionProtection"),
            "cluster": live.get("DBClusterIdentifier"), "replica_of": live.get("ReadReplicaSourceDBInstanceIdentifier"),
            "replicas": sorted(listed(live, "ReadReplicaDBInstanceIdentifiers") + listed(live, "ReadReplicaDBClusterIdentifiers")),
            "config": instance_config(live), "tags": tags_of(live), "resource_id": live.get("DbiResourceId"),
            "backup_retention": live.get("BackupRetentionPeriod")}


def cluster_current(live, members=None):
    current = {"arn": live.get("DBClusterArn"), "status": live.get("Status"), "deletion_protection": live.get("DeletionProtection"),
               "engine": live.get("Engine"), "replica_of": live.get("ReplicationSourceIdentifier"), "global": live.get("GlobalClusterIdentifier"),
               "replicas": sorted(listed(live, "ReadReplicaIdentifiers")), "config": cluster_config(live), "tags": tags_of(live),
               "members": sorted(m.get("DBInstanceIdentifier") for m in live.get("DBClusterMembers") or []),
               "resource_id": live.get("DbClusterResourceId")}
    if members is not None:
        current["member_configs"] = member_configs(live, members)
    return current


def aurora(entry):
    return str((entry.get("current") or {}).get("engine", "")).startswith("aurora-")


def cli_refusal():
    """Why no member may be deleted with the AWS CLI here, as (the problem, its remedy), or None when its DeleteDBCluster takes
    DeleteAutomatedBackups, read locally from its input skeleton. An older CLI refuses the cluster's delete before sending it, which for an
    Aurora cluster comes only after its members are gone; a skeleton that could not be read says nothing about the CLI's version. A module
    function, so a replay test can set it."""
    try:
        done = subprocess.run(["aws", "rds", "delete-db-cluster", "--generate-cli-skeleton", "input"], capture_output=True, text=True, timeout=60,
                              env=dict(os.environ, AWS_PAGER=""))
        if done.returncode == 0:
            parameters = json.loads(done.stdout)
            if not isinstance(parameters, dict):
                raise ValueError("not a JSON object")
            return None if "DeleteAutomatedBackups" in parameters else (
                "the AWS CLI here does not know DeleteDBCluster's DeleteAutomatedBackups, so it would refuse the cluster's delete once its "
                "members are gone", "update the AWS CLI")
        why = "the AWS CLI exited %d: %s" % (done.returncode, done.stderr.strip()[:300] or "no message")
    except OSError as fault:
        why = "the AWS CLI did not start: %s" % fault
    except (subprocess.TimeoutExpired, ValueError) as fault:
        why = "the AWS CLI gave no usable answer: %s" % fault
    return "whether the AWS CLI here knows DeleteDBCluster's DeleteAutomatedBackups could not be checked (%s)" % why, "fix that"


def read_one(ctx, rid, step_id, missing, key, **extra):
    """(item, None), (None, None) when AWS answers `missing`, or (None, error) when the read failed."""
    record = ctx.call(step_id, rid, **extra)
    if "error" in record:
        return (None, None) if record["error"]["code"] == missing else (None, "%s: %s" % (record["error"]["code"], record["error"]["message"]))
    items = record["output"].get(key)
    if not isinstance(items, list) or not items:  # never read as "gone": only the `missing` error code says that
        return None, "EmptyAnswer: the answer lists no %s and is not %s" % (key, missing)
    return items[0], None


def read_instance(ctx, rid, step_id="instance"):
    return read_one(ctx, rid, step_id, "DBInstanceNotFound", "DBInstances")


def read_cluster(ctx, rid, step_id="cluster"):
    return read_one(ctx, rid, step_id, "DBClusterNotFoundFault", "DBClusters")


def read_snapshot(ctx, rid, entry):
    if entry["kind"] == "cluster":
        return read_one(ctx, rid, "cluster_snapshot", "DBClusterSnapshotNotFoundFault", "DBClusterSnapshots")
    return read_one(ctx, rid, "snapshot", "DBSnapshotNotFound", "DBSnapshots")


def global_of(ctx, rid):
    """(the global database the cluster belongs to, or None; None, or the read's error)."""
    record = ctx.call("global_clusters", rid)
    if "error" in record:
        return None, "%s: %s" % (record["error"]["code"], record["error"]["message"])
    if not isinstance(record["output"].get("GlobalClusters"), list):  # never read as "in no global database"
        return None, "EmptyAnswer: DescribeGlobalClusters answered without a GlobalClusters list"
    for item in record["output"]["GlobalClusters"]:
        if any(member.get("DBClusterArn") == rid for member in item.get("GlobalClusterMembers") or []):
            return item.get("GlobalClusterIdentifier") or "unnamed", None
    return None, None


def read_members(ctx, rid):
    record = ctx.call("members", rid)
    if "error" in record:
        return None, "%s: %s" % (record["error"]["code"], record["error"]["message"])
    members = record["output"].get("DBInstances")
    if not isinstance(members, list) or not all(isinstance(m, dict) for m in members):  # an empty list is "no member"; no list is not
        return None, "EmptyAnswer: DescribeDBInstances answered without a DBInstances list"
    return members, None


def instance_refusal(live, entry):
    """Why the live instance is not one this fixer may delete, or None. The account was checked once, before."""
    if live is None:
        return "the instance no longer exists"
    if live.get("DBInstanceArn") != entry[ID_KEY]:
        return "the instance's ARN is %s, not %s" % (live.get("DBInstanceArn"), entry[ID_KEY])
    # AWS leaves ReadReplicaDBClusterIdentifiers out when the instance has no Aurora replica cluster: a live read on 2026-12-08 found it
    # absent on 18 of 18 instances of one account (mysql, postgres, Aurora members, Multi-AZ), which all carried the other two lists
    missing = unlisted(live, ("TagList", "ReadReplicaDBInstanceIdentifiers") + (
        ("ReadReplicaDBClusterIdentifiers",) if "ReadReplicaDBClusterIdentifiers" in live else ()))
    if missing:
        return missing
    if "cloudfix:dontFixIt" in tags_of(live):
        return "the instance carries the cloudfix:dontFixIt tag"
    if live.get("DeletionProtection") is not False:
        return "deletion protection is on; the fixer does not turn it off"
    if live.get("DBClusterIdentifier"):
        return "the instance belongs to cluster %s; plan the cluster's finding instead" % live["DBClusterIdentifier"]
    if live.get("ReadReplicaDBInstanceIdentifiers"):
        return "the instance is the source of read replica %s, which deleting it would leave without a source" % ", ".join(live["ReadReplicaDBInstanceIdentifiers"])
    if live.get("ReadReplicaDBClusterIdentifiers"):
        return "the instance is the source of replica cluster %s, which deleting it would leave without a source" % ", ".join(live["ReadReplicaDBClusterIdentifiers"])
    if live.get("ReadReplicaSourceDBClusterIdentifier"):
        return "the instance is a replica of cluster %s; the fixer does not delete it" % live["ReadReplicaSourceDBClusterIdentifier"]
    if live.get("DBInstanceStatus") != "available":
        return "the instance is %s, not available" % live.get("DBInstanceStatus")
    return None


def cluster_refusal(live, entry):
    """Why the live cluster is not one this fixer may delete, or None."""
    if live is None:
        return "the cluster no longer exists"
    if live.get("DBClusterArn") != entry[ID_KEY]:
        return "the cluster's ARN is %s, not %s" % (live.get("DBClusterArn"), entry[ID_KEY])
    missing = unlisted(live, ("TagList", "ReadReplicaIdentifiers"))
    if missing:
        return missing
    if "cloudfix:dontFixIt" in tags_of(live):
        return "the cluster carries the cloudfix:dontFixIt tag"
    if live.get("DeletionProtection") is not False:
        return "deletion protection is on; the fixer does not turn it off"
    if live.get("GlobalClusterIdentifier"):
        return "the cluster belongs to global database %s; remove it from the global database first" % live["GlobalClusterIdentifier"]
    engine = str(live.get("Engine", ""))
    if not engine.startswith("aurora-") and engine not in MULTI_AZ_ENGINES:
        return "the cluster's engine is %s, neither Aurora nor a Multi-AZ DB cluster" % engine
    if live.get("ReplicationSourceIdentifier"):
        return "the cluster is a replica of %s" % live["ReplicationSourceIdentifier"]
    if live.get("ReadReplicaIdentifiers"):
        return "the cluster is the source of replica %s, which deleting it would leave without a source" % ", ".join(live["ReadReplicaIdentifiers"])
    if live.get("Status") != "available":
        return "the cluster is %s, not available" % live.get("Status")
    return None


def finding_age_refusal(ctx):
    age = now() - parse_time(ctx.plan["assessment"]["observed_at"])
    if age < -CLOCK_SKEW:
        return "the finding is dated %s, later than now: its time is wrong; run the assessment again" % ctx.plan["assessment"]["observed_at"]
    return "the finding is %s old, more than 24 hours; run the assessment again" % human_age(age) if age > MAX_FINDING_AGE else None


def snapshot_tags(ctx, rid, entry, rec):
    """The snapshot's tags: the four cloudfix-ai tags, then the saved configuration, as many as fit under RDS's limit of 50."""
    tags = fill(BASE_TAGS, ctx.values(rid))
    room = MAX_TAGS - len([key for key in (rec.get("snapshot_tags") or {}) if not key.startswith("cloudfix-ai:")])
    if entry["kind"] == "cluster":
        extra = config_tags("cloudfix-ai:dbCluster", entry["current"]["config"])
        for number, member in enumerate(entry["current"].get("member_configs") or [], 1):
            extra += config_tags("cloudfix-ai:dbInstance:%d" % number, member)
    else:
        extra = config_tags("cloudfix-ai:dbInstance", entry["current"]["config"])
    budget = room - len(tags)
    if len(extra) > budget:  # the rest stays in the recovery record; the marker says so
        extra = extra[:budget - 1] + [{"Key": "cloudfix-ai:configTruncated", "Value": "true - the recovery record holds the rest"}] if budget > 0 else []
        tags = tags[:max(room, 0)]
    return tags + extra


def resource_values(entry, rec):
    cluster = entry.get("kind") == "cluster"
    return {"database-arn": entry[ID_KEY], "instance-id": None if cluster else entry.get("name"), "cluster-id": entry.get("name") if cluster else None,
            "snapshot-id": entry.get("snapshot_id"), "snapshot-arn": rec.get("snapshot_arn"), "member-id": rec.get("member_pending")}


def plan_resource(ctx, finding, rid):
    """The live check at plan time: reads only."""
    kind, name = kind_and_name(rid)
    parameters = (finding.get("recommendation") or {}).get("parameters") or {}
    entry = {ID_KEY: rid, "kind": kind, "name": name, "estimate": finding.get("costs"), "current": None}
    if kind is None:
        return dict(entry, refusal="%s is not an RDS instance or cluster ARN" % rid)
    field = "DBClusterIdentifier" if kind == "cluster" else "DBInstanceIdentifier"
    if parameters.get(field) != name:
        return dict(entry, refusal="the finding's %s %s is not the %s of %s" % (field, parameters.get(field), kind, rid))
    if finding_age_refusal(ctx):  # the skeleton refuses an old finding; a finding dated in the future is refused here
        return dict(entry, refusal=finding_age_refusal(ctx))
    # RDS keeps instance and cluster identifiers apart: when an instance and a cluster of this plan share one, each name typed back says which
    twins = [other for other in ctx.plan[RESOURCES_KEY] if other.get("name") == name and other.get("kind") not in (None, kind)]
    for other in twins:
        other["confirm_name"] = "%s:%s" % (other["kind"], name)
    entry.update(confirm_name="%s:%s" % (kind, name) if twins else name, snapshot_id=snapshot_id(entry, ctx.plan["plan_id"]))
    ctx.entries[rid].update(entry)  # what the live check's reads need: the identifier
    if kind == "instance":
        live, error = read_instance(ctx, rid)
        if error:
            return dict(entry, **unread("the instance", error))
        if live is not None:
            entry.update(current=instance_current(live), variant="replica" if live.get("ReadReplicaSourceDBInstanceIdentifier") else "instance")
        return dict(entry, refusal=instance_refusal(live, entry))
    live, error = read_cluster(ctx, rid)
    if error:
        return dict(entry, **unread("the cluster", error))
    refusal = cluster_refusal(live, entry)
    if refusal:
        return dict(entry, current=live and cluster_current(live), refusal=refusal)
    member_of, error = global_of(ctx, rid)
    if error or member_of:
        return dict(entry, current=cluster_current(live), **(unread("the global databases", error) if error else {
            "refusal": "the cluster belongs to global database %s; remove it from the global database first" % member_of}))
    members, error = read_members(ctx, rid)
    if error:
        return dict(entry, current=cluster_current(live), **unread("the cluster's members", error))
    entry.update(current=cluster_current(live, members), variant="aurora" if str(live.get("Engine", "")).startswith("aurora-") else "multi_az")
    listed = sorted(m.get("DBInstanceIdentifier") for m in members)
    if listed != entry["current"]["members"]:
        return dict(entry, refusal="the cluster lists members %s but %s were found" % (", ".join(entry["current"]["members"]) or "none", ", ".join(listed) or "none"))
    busy = sorted("%s (%s)" % (m.get("DBInstanceIdentifier"), m.get("DBInstanceStatus")) for m in members if m.get("DBInstanceStatus") != "available")
    if busy:
        return dict(entry, refusal="member %s is not available" % ", ".join(busy))
    return dict(entry, refusal=None)


def saving_text(entry):
    costs = entry.get("estimate") or {}
    return ("an estimated saving of $%.2f a year (%s)" % (costs["annual_savings"], str(costs.get("basis", "")).replace("_", " "))
            if isinstance(costs.get("annual_savings"), (int, float)) else "no saving estimate in the finding")


def backups_command(operation, params, current, region):
    """The AWS CLI command `operation` on a database's automated backups; `params` names its resource ID `<resource-id>`, and an unknown one is
    left for the person to fill in."""
    return render({"service": "rds", "operation": operation, "params": params},
                  {"resource-id": current.get("resource_id"), "region": region}).replace("<resource-id>", "<the database's resource ID>")


def backups_text(entry, plan):
    """What plan.md says of the database's automated backups. A read replica's go with it: its own snapshot is checked before the delete."""
    current, variant = entry["current"], entry["variant"]
    if variant == "replica":
        return "Automated backups of the replica, if it has any, are deleted with it, as AWS does by default."
    if current.get("backup_retention") == 0:  # a standalone instance may keep none; a cluster keeps at least 1 day
        return "It has no automated backups (a backup retention of 0 days), so no point-in-time restore is possible: the final snapshot is its only copy."
    if variant == "multi_az":
        return ("Its automated backups are deleted with it: AWS does not retain them for a Multi-AZ DB cluster. The final snapshot is then its only "
                "copy: if that snapshot fails, no point-in-time restore is possible.")
    operation, parameter = (("DeleteDBClusterAutomatedBackup", "DbClusterResourceId") if variant == "aurora" else
                            ("DeleteDBInstanceAutomatedBackup", "DbiResourceId"))
    return ("Its automated backups are not deleted with it: AWS keeps them until their retention period ends, so a point-in-time restore "
            "stays possible if the final snapshot fails. AWS can bill their storage until then; to delete them earlier: `%s`." % (
                backups_command(operation, {parameter: "<resource-id>"}, current, plan["region"])))


def backups_kept(rec):
    return bool(rec.get("keep_backups_sent")) and rec.get("backup_retention") != 0


def kept_backups_text(ctx, entry, rec):
    """How to restore a deleted database whose final snapshot failed from the automated backups its delete kept, or None when none were:
    its delete is not recorded as asking to keep them (delete_database; an earlier release never asked, so AWS deleted them), or a
    retention of 0 days made none."""
    if not backups_kept(rec):
        return None
    current = entry["current"]
    if entry["kind"] == "cluster":
        group_flag, option_group = "--db-cluster-parameter-group-name", ""
        restore = backups_command("RestoreDBClusterToPointInTime", {
            "SourceDbClusterResourceId": "<resource-id>", "DBClusterIdentifier": "<new-identifier>", "UseLatestRestorableTime": True}, current, ctx.region)
        members = ("; with a `db.serverless` member, add `%s` too, from its `ServerlessV2MinCapacity` and `ServerlessV2MaxCapacity`: without it "
                   "AWS refuses that member; the restored cluster has no instance, so nothing can connect to it until each member is created, once "
                   "the cluster is `available`, with its saved values from the record's `member_configurations`: `%s`" % (
                       SCALING_FLAG, fill(CREATE_MEMBER, {"cluster-id": "<new-identifier>", "engine": current["engine"], "region": ctx.region})))
    else:
        group_flag, option_group = "--db-parameter-group-name", ", and the option group (`--option-group-name`) from its `instance.OptionGroupMemberships`"
        restore = backups_command("RestoreDBInstanceToPointInTime", {
            "SourceDbiResourceId": "<resource-id>", "TargetDBInstanceIdentifier": "<new-identifier>", "UseLatestRestorableTime": True}, current, ctx.region)
        members = ""
    return ("the deleted database's automated backups are kept only until their retention period ends: before then, restore it under a new "
            "identifier, adding the saved subnet group (`--db-subnet-group-name`), security groups (`--vpc-security-group-ids`) and parameter "
            "group (`%s`) from the recovery record's `configuration`%s: `%s`%s" % (group_flag, option_group, restore, members))


def describe_resource(entry, plan):
    rid, current = entry[ID_KEY], entry.get("current") or {}
    if entry.get("refusal"):
        return "%s is not changed: %s. The finding's recommendation stays a proposal for it." % (rid, entry["refusal"])
    tags = ", ".join("`%s=%s`" % (tag["Key"], tag["Value"]) for tag in (
        config_tags("cloudfix-ai:dbCluster", current["config"]) if entry["kind"] == "cluster" else config_tags("cloudfix-ai:dbInstance", current["config"])))
    common = (" The snapshot is then tagged with the saved configuration (%s), which the recovery record also keeps. The fixer never deletes "
              "the snapshot. AWS cannot undo the delete: a database restored from the snapshot is a new database with a new endpoint. To "
              "approve, the person types the identifier `%s`. Nothing changes until then." % (tags, entry["confirm_name"]))
    if entry["kind"] == "cluster":
        config = current["config"]
        members = ", ".join("%s (%s, %s)" % (m["DBInstanceIdentifier"], m["DBInstanceClass"], "writer" if m["IsClusterWriter"] else "reader")
                            for m in current.get("member_configs") or []) or "no member"
        how = ("Its members are deleted first, then the cluster with final snapshot `%s`, which the run waits for; an Aurora member takes no "
               "snapshot of its own. AWS cannot dry-run the cluster's delete: make sure the credentials allow `rds:DeleteDBCluster` and "
               "`rds:CreateDBClusterSnapshot`, and that the Region's quota of retained automated backups has room for this cluster's, before "
               "approving. Otherwise AWS refuses that delete once the members are gone (for the quota, with "
               "`DBClusterAutomatedBackupQuotaExceededFault`), and the cluster is left with no instance until that is "
               "fixed and `apply` is run again." % entry["snapshot_id"] if aurora(entry) else
               "As a Multi-AZ DB cluster it is deleted with its instances by one DeleteDBCluster, with final snapshot `%s`, which the run "
               "waits for." % entry["snapshot_id"])
        return "%s (%s %s cluster, members: %s) is deleted, for %s. %s %s%s" % (
            entry["name"], config.get("Engine"), config.get("EngineVersion"), members, saving_text(entry), how, backups_text(entry, plan), common)
    config = current.get("config") or {}
    how = ("It is a read replica of %s, which takes no final snapshot, so snapshot `%s` is taken first and the replica is deleted only once "
           "it is available." % (current.get("replica_of"), entry["snapshot_id"]) if current.get("replica_of") else
           "It is deleted with final snapshot `%s`, which the run waits for." % entry["snapshot_id"])
    return ("%s (%s %s, %s, %s GiB %s, %s) is deleted, for %s. %s %s%s" % (
        entry["name"], config.get("Engine"), config.get("EngineVersion"), config.get("DBInstanceClass"), config.get("AllocatedStorage"),
        config.get("StorageType"), "Multi-AZ" if config.get("MultiAZ") else "Single-AZ", saving_text(entry), how, backups_text(entry, plan), common))


def status_resource(ctx, rid, entry, rec):
    """The live database and its snapshot, from AWS now. Reads only."""
    if entry["kind"] == "cluster":
        live, error = read_cluster(ctx, rid)
        report = {"live": {"error": error} if error else None if live is None else
                  {"status": live.get("Status"), "members": sorted(m.get("DBInstanceIdentifier") for m in live.get("DBClusterMembers") or []),
                   "resource_id": live.get("DbClusterResourceId")}}
    else:
        live, error = read_instance(ctx, rid)
        report = {"live": {"error": error} if error else None if live is None else {"status": live.get("DBInstanceStatus"), "resource_id": live.get("DbiResourceId")}}
    planned_id = (entry.get("current") or {}).get("resource_id")
    if rec.get("state") == "verified":  # done only while AWS agrees the database is gone; its snapshot is the person's to delete
        if report["live"] and report["live"].get("error"):
            unread = report["live"]["error"]
            report["unconfirmed"] = ["in_progress" if retry_later(unread.split(":", 1)[0]) else "failed", "the database could not be read: %s" % unread]
        elif report["live"] is not None and not (planned_id and report["live"].get("resource_id") not in (None, planned_id)):  # a restore is new
            report["unconfirmed"] = ["failed", "AWS still shows the deleted %s %s, as %s" % (entry["kind"], entry["name"], report["live"].get("status"))]
    snapshot, error = read_snapshot(ctx, rid, entry)
    report["snapshot"] = {"error": error} if error else None if snapshot is None else {
        "snapshot_id": entry["snapshot_id"], "status": snapshot.get("Status"), "tags": len(tags_of(snapshot))}
    return report


def cleanup_resource(ctx, rid, entry, rec, approved):
    """The final snapshot is the lasting copy of the deleted database: the fixer never deletes it."""
    if rec.get("state") == "verified":  # nothing to delete, on every run: done, as next_action says
        return False, None
    if any(h["state"] == "snapshot_requested" for h in rec.get("history") or []):
        if rec.get("state") not in ("stopped", "failed"):  # mid-delete: that snapshot is the replica's intended recovery point
            return False, None
        return False, ("the read replica's snapshot %s, taken before the run ended %s, is kept and billed: the fixer never deletes it; delete it "
                       "yourself once it is not needed" % (entry.get("snapshot_id"), rec.get("state")))
    return False, None


def next_action(state, rec, execution, halted=None):
    if state == "refused":
        return "nothing: the fixer will not change it; the finding stays a proposal"
    if state == "done":
        return "nothing: already done"
    if state in ("planned", "not_started") and not execution and not halted:
        return "show plan.md and ask; on a yes with the identifier typed, run apply with the plan's SHA-256, the person's words and --confirm-name"
    if state == "failed" and rec.get("kept_backups"):
        return "check the snapshot; if it is not usable, %s; nothing more is sent from this plan" % rec["kept_backups"]
    if state in ("failed", "stopped"):
        return "run status, then assess and plan again; nothing more is sent from this plan"
    if state == "verified":
        return cleanup_action(rec, execution)
    if halted == "refused":
        return "grant the permission AWS named, then run apply again"
    if halted == "failed":
        return "read the reason, act on it, then run apply again; it checks the database before sending anything"
    return "run apply again later" if halted else "run apply again"


def cleanup_action(rec, execution):
    # said on success too: a plan from an earlier release says the automated backups are deleted with the database
    kept = ("; the automated backups are kept too, until their retention period ends, and AWS can bill their storage until then"
            if backups_kept(rec) else "")
    return "nothing: the final snapshot is kept, and billed, until you delete it yourself; the fixer never deletes it" + kept


def differences(planned, live, keys):
    """The fields the plan recorded (one from an earlier release records fewer) that differ; the resource ID too, when it recorded one: a
    database deleted and restored under the same identifier has the same ARN, and may have the same configuration, but it is another
    database, which nobody approved to delete."""
    keys = tuple(key for key in keys if key in planned) + (("resource_id",) if planned.get("resource_id") else ())
    return ["%s %s, planned %s" % (key, json.dumps(live.get(key)), json.dumps(planned.get(key))) for key in keys if planned.get(key) != live.get(key)]


def since(rec, moment=None):
    return now() - parse_time(moment or rec["history"][-1]["at"])


def check_before_write(ctx, rid, entry, rec):
    """The finding's age and the database again, just before a write: the live database, or None when it was stopped, halted (a
    database busy with a status AWS clears on its own), or (a replica finishing this run's snapshot) waits for the next poll."""
    refusal = finding_age_refusal(ctx)
    cluster = entry["kind"] == "cluster"
    live, error = (None, None) if refusal else read_cluster(ctx, rid) if cluster else read_instance(ctx, rid)
    if error:
        ctx.read_failed(rid, "the cluster" if cluster else "the instance", error)
        return None
    if not refusal and live is not None and live.get("DBInstanceStatus") == "backing-up" and rec["state"] == "snapshot_completed":
        return None  # the replica is still finishing the snapshot this run took: wait for the next poll
    status_key = "Status" if cluster else "DBInstanceStatus"
    busy = not refusal and live is not None and live.get(status_key) in BUSY_STATUSES and live.get(status_key)
    seen = dict(live, **{status_key: "available"}) if busy else live  # a busy database is checked in full; only its status is waited for
    refusal = refusal or (cluster_refusal if cluster else instance_refusal)(seen, entry)
    if not refusal and cluster:
        member_of, error = global_of(ctx, rid)
        if error:
            ctx.read_failed(rid, "the global databases", error)
            return None
        refusal = member_of and "the cluster belongs to global database %s; remove it from the global database first" % member_of
    if not refusal:
        if cluster:
            keys = ("arn", "status", "deletion_protection", "engine", "global", "replica_of", "replicas", "config", "tags", "members")
            changed = differences(entry["current"], cluster_current(seen), keys)
        else:
            keys = ("arn", "status", "deletion_protection", "cluster", "replica_of", "replicas", "config", "tags", "backup_retention")
            changed = differences(entry["current"], instance_current(seen), keys)
        refusal = "; ".join(changed) if changed else None
    if refusal:
        kept = ("; snapshot %s, taken before the stop, is kept and billed until you delete it" % entry["snapshot_id"]
                if rec["state"] in ("snapshot_requested", "snapshot_completed") else "")
        ctx.move(rid, "stopped", "%s; nothing more was sent, nothing was deleted%s" % (refusal, kept))
        return None
    if busy:  # retry later; after WAIT_LIMIT in one state, bounded() makes it failed
        ctx.halt(rid, "the %s is %s, not available; nothing was sent for it; run apply again once it is available" % (entry["kind"], busy), True)
        return None
    return live


def check_cluster_midway(ctx, rid, entry, rec):
    """The cluster again once this run has started deleting its members: the live cluster, or None when it waits or halts. The finding's
    age is not checked again, and nothing moves to `stopped`: the person approved the whole deletion, and stopping now would leave a
    cluster with fewer instances, or none. A change that needs the person halts the run with what is already gone."""
    live, error = read_cluster(ctx, rid)
    if error:
        ctx.read_failed(rid, "the cluster", error)
        return None
    if live is None:
        ctx.move(rid, "failed", "the cluster no longer exists, though this run did not delete it; check the account's snapshots")
        return None
    kept = "; members already deleted: %s; the cluster and its data are kept" % (", ".join(rec.get("members_sent") or []) or "none")
    if live.get("Status") != "available":
        ctx.halt(rid, "the cluster is %s, not available%s; run apply again once it is available" % (live.get("Status"), kept), True)
        return None
    added = sorted(set(m.get("DBInstanceIdentifier") for m in live.get("DBClusterMembers") or []) - set(entry["current"]["members"]))
    problem = cluster_refusal(live, entry) or ("member %s was added since the plan, so the fixer deletes no more and keeps the cluster" % ", ".join(added)
                                               if added else None)
    if not problem:
        # once a member is deleted, the engine version is left out: AWS can apply a minor version upgrade between two member deletes, and
        # no rerun could then finish a cluster that already lost members; the snapshot's tags and the recovery record keep the version the
        # plan saw. With no member deleted, nothing is lost by stopping, so the version is compared like any other setting.
        planned, found = dict(entry["current"], config=dict(entry["current"]["config"])), cluster_current(live)
        if rec.get("members_sent"):
            for current in (planned, found):
                current["config"].pop("EngineVersion", None)
        changed = differences(planned, found, ("arn", "deletion_protection", "engine", "global", "replica_of", "replicas", "config", "tags"))
        problem = "; ".join(changed) if changed else None
    if problem:
        ctx.halt(rid, "%s%s; apply sends nothing more until this is resolved" % (problem, kept), False)
        return None
    return live


def save_recovery(ctx, rid, entry, rec):
    """Every check of a first write, then the database read and saved as the recovery record: True, or False when it stopped or halted.
    The state is left as it is, so a wait keeps counting from when it began."""
    live = check_before_write(ctx, rid, entry, rec)
    if live is None:
        return False
    snapshot, error = read_snapshot(ctx, rid, entry)  # a snapshot with the plan's name before the first write: not this run's
    if error:
        ctx.read_failed(rid, "the snapshot", error)
        return False
    if entry["kind"] == "cluster":
        members, error = read_members(ctx, rid)
        if error:
            ctx.read_failed(rid, "the cluster's members", error)
            return False
        listed = sorted(m.get("DBInstanceIdentifier") for m in members)
        expected = sorted(m.get("DBInstanceIdentifier") for m in live.get("DBClusterMembers") or [])
        if listed != expected or not all(m.get("DBInstanceClass") for m in members):
            ctx.halt(rid, "the members read (%s) do not match the cluster's members (%s), or a class is missing, so the recovery record "
                          "would be incomplete; nothing was sent, run apply again" % (", ".join(listed) or "none", ", ".join(expected) or "none"), False)
            return False
        saved = {"cluster": live, "members": members, "configuration": cluster_config(live), "member_configurations": member_configs(live, members),
                 "snapshot_id": entry["snapshot_id"]}
    else:
        rec["backup_retention"] = live.get("BackupRetentionPeriod")  # a plan from an earlier release does not record it
        saved = {"instance": live, "configuration": instance_config(live), "snapshot_id": entry["snapshot_id"]}
    if not ctx.keep_recovery(rid, saved):
        return False
    if snapshot is not None:  # not this run's: a write of this run is recorded as `sending` before it goes out
        ctx.move(rid, "stopped", "snapshot %s already exists before %s was sent; nothing was deleted, plan again" % (
            entry["snapshot_id"], "the replica's snapshot" if entry["current"].get("replica_of") else "the delete"))
        return False
    return True


def handle_planned(ctx, rid, entry, rec):
    if not save_recovery(ctx, rid, entry, rec):
        return
    if entry["kind"] == "instance" and entry["current"]["replica_of"]:
        if ctx.write(rid, "replica_snapshot", "snapshot_requested") is None:
            return
        return ctx.move(rid, "snapshot_requested")
    if entry["kind"] == "cluster" and aurora(entry):
        return ctx.move(rid, "members_deleting", members_sent=[])
    delete_database(ctx, rid, entry)


def delete_database(ctx, rid, entry):
    step_id = {"instance": "delete_instance", "aurora": "delete_cluster", "multi_az": "delete_multi_az_cluster"}[entry["variant"]]
    # set before the write, which saves it, so a lost answer or a killed run still knows what the delete asked for
    ctx.record(rid)["keep_backups_sent"] = step(step_id)["params"].get("DeleteAutomatedBackups") is False
    if ctx.write(rid, step_id, "delete_submitted") is None:
        return
    ctx.move(rid, "delete_submitted")


def waited_too_long(ctx, rid, rec, what):
    """After WAIT_LIMIT in one waiting state, halt as failed: the person looks, instead of an exit 3 asking for one more run forever."""
    if since(rec) < WAIT_LIMIT:
        return False
    ctx.halt(rid, "after %d hours %s; check it in AWS, then run apply again" % (WAIT_LIMIT.total_seconds() // 3600, what), False)
    return True


def handle_snapshot_requested(ctx, rid, entry, rec):
    snapshot, error = read_snapshot(ctx, rid, entry)
    if error:
        return ctx.read_failed(rid, "the snapshot", error)
    if snapshot is None:
        lost = rec.get("answer_lost")
        if since(rec, lost["at"] if lost else None) < RECONCILE_GRACE:
            return
        return ctx.move(rid, "failed", "the answer to CreateDBSnapshot was lost and AWS shows no snapshot %s, so nothing was made; the replica is "
                                       "unchanged, plan again" % entry["snapshot_id"] if lost else "snapshot %s does not exist; the replica is unchanged, plan again" % entry["snapshot_id"])
    rec.pop("answer_lost", None)
    if snapshot.get("DBInstanceIdentifier") != entry["name"]:
        return ctx.move(rid, "failed", "snapshot %s is of %s, not %s; nothing is deleted" % (entry["snapshot_id"], snapshot.get("DBInstanceIdentifier"), entry["name"]))
    if snapshot.get("Status") == "available":
        ctx.move(rid, "snapshot_completed", snapshot_arn=snapshot.get("DBSnapshotArn"), snapshot_tags=tags_of(snapshot))
    elif snapshot.get("Status") in ("failed", "incompatible-restore", "incompatible-parameters"):
        ctx.move(rid, "failed", "snapshot %s is %s; the replica is unchanged, plan again" % (entry["snapshot_id"], snapshot.get("Status")))
    else:
        waited_too_long(ctx, rid, rec, "snapshot %s is %s, not available; the replica is unchanged" % (entry["snapshot_id"], snapshot.get("Status")))


def handle_snapshot_completed(ctx, rid, entry, rec):
    live = check_before_write(ctx, rid, entry, rec)
    if live is None:
        if rid not in ctx.halted and rec["state"] == "snapshot_completed":  # the replica still backing up the snapshot: wait, but not forever
            waited_too_long(ctx, rid, rec, "the replica is still backing-up; nothing was deleted")
        return
    snapshot, error = read_snapshot(ctx, rid, entry)  # read again just before the delete: a resumed run may come much later
    if error:
        return ctx.read_failed(rid, "the snapshot", error)
    if snapshot is None or snapshot.get("Status") != "available" or snapshot.get("DBInstanceIdentifier") != entry["name"]:
        return ctx.move(rid, "failed", "just before the delete, snapshot %s is %s; the replica was not deleted, plan again" % (
            entry["snapshot_id"], "gone" if snapshot is None else "%s, of %s" % (snapshot.get("Status"), snapshot.get("DBInstanceIdentifier"))))
    if ctx.write(rid, "delete_replica", "delete_submitted") is None:
        return
    ctx.move(rid, "delete_submitted")


def handle_members_deleting(ctx, rid, entry, rec):
    """Delete each member of the Aurora cluster once: a member AWS shows `deleting`, or no longer lists, is never sent again."""
    # an earlier run saved the recovery record and deleted nothing: check, read and save the cluster again, in this state, so the
    # WAIT_LIMIT of a member that never becomes available still counts from the first run that waited for it
    if ctx.recovery_stale(rid) and not save_recovery(ctx, rid, entry, rec):
        return
    members, error = read_members(ctx, rid)
    if error:
        return ctx.read_failed(rid, "the cluster's members", error)
    status = {m.get("DBInstanceIdentifier"): m.get("DBInstanceStatus") for m in members}
    pending = rec.get("member_pending")
    if pending:  # a member delete whose answer was lost, or a run that ended while it was out
        if pending not in status or status[pending] == "deleting":
            rec["members_sent"].append(pending)
        elif since(rec, (rec.get("answer_lost") or {}).get("at")) < RECONCILE_GRACE:
            return
        # else AWS shows the member untouched after the grace: the delete did not reach it, and it is sent again below. Failing here
        # instead would leave the cluster with some members deleted and no way forward from this plan.
        rec.pop("member_pending")
        rec.pop("answer_lost", None)
        ctx.save()
    gone = rec.get("members_gone") or []  # members deleted outside this run, once the cluster too no longer listed them
    missing = [name for name in entry["current"]["members"] if name not in status and name not in rec["members_sent"] and name not in gone]
    if missing and rec["members_sent"]:  # midway: a member the cluster no longer lists either was deleted by someone else
        live, error = read_cluster(ctx, rid)
        if error:
            return ctx.read_failed(rid, "the cluster", error)
        if live is None:
            return ctx.move(rid, "failed", "the cluster no longer exists, though this run did not delete it; check the account's snapshots")
        if isinstance(live.get("DBClusterMembers"), list) and not set(missing) & {m.get("DBInstanceIdentifier") for m in live["DBClusterMembers"]}:
            rec["members_gone"] = gone + missing
            ctx.save()
            missing = []
    if missing:  # a member this run did not delete is not listed, and the cluster still lists it: an incomplete answer, never "no member left"
        if not rec["members_sent"] and check_before_write(ctx, rid, entry, rec) is None:  # the cluster changed since the plan: stopped
            return
        return ctx.read_failed(rid, "the cluster's members", "EmptyAnswer: the answer does not list %s, which this run did not delete; members "
                               "already deleted: %s; the cluster and its data are kept" % (", ".join(missing), ", ".join(rec["members_sent"]) or "none"))
    left = [name for name in entry["current"]["members"] if name in status]
    if not left:
        return ctx.move(rid, "members_deleted")
    unsent = [name for name in left if name not in rec["members_sent"] and status[name] != "deleting"]
    if not unsent:  # every member left is deleting: wait for the next poll, but not forever
        return waited_too_long(ctx, rid, rec, "member %s is still deleting; members already deleted: %s; the cluster and its data are kept" % (
            ", ".join(left), ", ".join(rec["members_sent"]) or "none"))
    started = rec["members_sent"] or rec.get("member_pending")
    live = (check_cluster_midway if started else check_before_write)(ctx, rid, entry, rec)  # nothing deleted yet: every check of a first write
    if live is None:
        return
    refusal = cli_refusal()
    if refusal:
        problem, remedy = refusal
        return ctx.halt(rid, "%s; nothing was sent; members already deleted: %s; the cluster and its data are kept; %s, then run apply again" % (
            problem, ", ".join(rec["members_sent"]) or "none", remedy), False)
    # the writer as the cluster lists it now, not as planned: after a failover since the plan, the planned writer is a reader
    writers = {m.get("DBInstanceIdentifier") for m in live.get("DBClusterMembers") or [] if m.get("IsClusterWriter")}
    for name in sorted(unsent, key=lambda member: member in writers):  # readers first: a writer deleted before them makes Aurora fail over
        if status[name] != "available":
            return ctx.halt(rid, "member %s is %s, not available; members already deleted: %s; run apply again once it is available" % (
                name, status[name], ", ".join(rec["members_sent"]) or "none"), True)
        rec["member_pending"] = name
        ctx.save()
        if ctx.write(rid, "delete_member", "members_deleting") is None:  # refused, nothing changed: say what is already gone
            rec.pop("member_pending", None)
            rec["reason"] = "%s; members already deleted: %s; the cluster and its data are kept" % (rec.get("reason"), ", ".join(rec["members_sent"]) or "none")
            return ctx.save()
        rec["members_sent"].append(rec.pop("member_pending"))
        rec.pop("sending", None)  # this answer is recorded in members_sent; the state stays members_deleting
        ctx.save()


def handle_members_deleted(ctx, rid, entry, rec):
    # no member deleted, and an earlier run saved the recovery record but sent nothing that reached AWS (the cluster's delete was
    # refused, or the run halted before it): the cluster's delete is still the first write, so check, read and save the cluster again
    if ctx.recovery_stale(rid) and not save_recovery(ctx, rid, entry, rec):
        return
    live = check_cluster_midway(ctx, rid, entry, rec)
    if live is None:
        return
    if live.get("DBClusterMembers"):
        return ctx.halt(rid, "the cluster still lists member %s; run apply again once it lists none" % ", ".join(
            sorted(m.get("DBInstanceIdentifier") for m in live["DBClusterMembers"])), True)
    snapshot, error = read_snapshot(ctx, rid, entry)
    if error:
        return ctx.read_failed(rid, "the cluster snapshot", error)
    if snapshot is not None:
        return ctx.halt(rid, "snapshot %s already exists before the cluster's delete was sent; the cluster has no member left and is kept with "
                             "its data; check that snapshot and delete or rename it, then run apply again: the cluster's final snapshot needs its name" % entry["snapshot_id"], False)
    delete_database(ctx, rid, entry)


def handle_delete_submitted(ctx, rid, entry, rec):
    cluster = entry["kind"] == "cluster"
    live, error = read_cluster(ctx, rid, "wait_cluster_deleted") if cluster else read_instance(ctx, rid, "wait_deleted")
    if error:
        return ctx.read_failed(rid, "the cluster" if cluster else "the instance", error)
    planned_id, found_id = (entry.get("current") or {}).get("resource_id"), live and live.get("DbClusterResourceId" if cluster else "DbiResourceId")
    if live is not None and planned_id and found_id not in (None, planned_id):  # the deleted database is gone; a new one has its identifier
        if rec.get("replaced_by") != found_id:
            rec["replaced_by"] = found_id
            ctx.save()
        live = None
    lost = rec.get("answer_lost")
    if live is not None:
        status = live.get("Status") if cluster else live.get("DBInstanceStatus")
        if lost and status == "available" and since(rec, lost["at"]) >= RECONCILE_GRACE:
            return ctx.move(rid, "failed", "the answer to %s was lost and the %s is still available, so it was not deleted; plan again" % (
                "DeleteDBCluster" if cluster else "DeleteDBInstance", entry["kind"]))
        waited_too_long(ctx, rid, rec, "the %s is still %s" % (entry["kind"], status))
        return
    if not rec.get("gone_at"):  # the snapshot's grace counts from the first read that shows the database gone
        rec["gone_at"] = iso(now())
        ctx.save()
    snapshot, error = read_snapshot(ctx, rid, entry)
    if error:
        return ctx.read_failed(rid, "the snapshot", error)
    if snapshot is None:
        if since(rec, rec["gone_at"]) < RECONCILE_GRACE:
            return
        return snapshot_lost(ctx, rid, entry, "the %s is gone but its snapshot %s is not there; check the account's snapshots now" % (entry["kind"], entry["snapshot_id"]))
    if snapshot.get("Status") == "available":
        rec.pop("answer_lost", None)
        ctx.move(rid, "deleted", replaced_text(entry, rec), snapshot_arn=snapshot.get("DBClusterSnapshotArn" if cluster else "DBSnapshotArn"),
                 snapshot_tags=tags_of(snapshot))
    elif snapshot.get("Status") in ("failed", "incompatible-restore", "incompatible-parameters"):
        snapshot_lost(ctx, rid, entry, "the %s is gone and its snapshot %s is %s; check it now" % (entry["kind"], entry["snapshot_id"], snapshot.get("Status")))
    else:
        waited_too_long(ctx, rid, rec, "the %s is gone and its snapshot %s is %s, not available" % (entry["kind"], entry["snapshot_id"], snapshot.get("Status")))


def snapshot_lost(ctx, rid, entry, reason):
    """The database is gone and its final snapshot is not usable: failed, naming the automated backups when the delete kept them."""
    kept = kept_backups_text(ctx, entry, ctx.record(rid))
    ctx.move(rid, "failed", "%s; %s" % (reason, kept) if kept else reason, **({"kept_backups": kept} if kept else {}))


def replaced_text(entry, rec):
    """What a person reading the record needs when another database took the deleted one's identifier, or None."""
    return ("the %s %s was deleted and another one, resource ID %s, now has its identifier; the fixer does not touch it" % (
        entry["kind"], entry["name"], rec["replaced_by"]) if rec.get("replaced_by") else None)


def handle_deleted(ctx, rid, entry, rec):
    wanted = snapshot_tags(ctx, rid, entry, rec)
    have = rec.get("snapshot_tags") or {}
    if any(have.get(tag["Key"]) != tag["Value"] for tag in wanted if tag["Key"] != "cloudfix-ai:executionDate"):
        if ctx.write(rid, "tag_snapshot", "deleted", **{"snapshot-tags": wanted}) is None:
            return
    rec.pop("answer_lost", None)
    ctx.move(rid, "verified", replaced_text(entry, rec), snapshot_tags=dict(have, **{tag["Key"]: tag["Value"] for tag in wanted}))


def bounded(handler):
    """A halt that says "try again later" becomes failed after WAIT_LIMIT in one state: a busy or unreadable database that never clears
    needs the person, not one more run forever."""
    def run(ctx, rid, entry, rec):
        handler(ctx, rid, entry, rec)
        if ctx.halted.get(rid) == "in_progress" and rec.get("state") not in TERMINAL_STATES and since(rec) >= WAIT_LIMIT:
            ctx.halt(rid, "%s; after %d hours in %s, check it in AWS, then run apply again" % (
                rec.get("reason"), WAIT_LIMIT.total_seconds() // 3600, rec["state"]), False)
    return run


HANDLERS = {state: bounded(handler) for state, handler in {"planned": handle_planned, "snapshot_requested": handle_snapshot_requested, "snapshot_completed": handle_snapshot_completed,
            "members_deleting": handle_members_deleting, "members_deleted": handle_members_deleted, "delete_submitted": handle_delete_submitted,
            "deleted": handle_deleted}.items()}

if __name__ == "__main__":
    sys.exit(main())
