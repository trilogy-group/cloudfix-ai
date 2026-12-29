#!/usr/bin/env python3
"""Change the gp3 volumes a saved CloudFix Agent API answer recommended to st1 or sc1, only after the person approves the plan they were shown.
Standard library only; AWS calls go through the AWS CLI v2. The commands are the ones in ../references/fix-guide.md.
Commands: plan (no change), apply (the approved plan), status (no change), cleanup (the recovery snapshot), guide.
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


# gp3 to st1 or sc1: the skill's definitions the skeleton reads. The change is the hosted gp3-to-st1 fixer's (snapshot, grow the
# volume to the HDD minimum where needed, retype to the finding's st1 or sc1, verify, tag), made more safely: one modification
# for size and type, a wider live check (a root volume is refused), a dry run, each write sent once and reconciled from AWS, and
# the snapshot kept until its cleanup is approved.
SKILL_ID, FIXER_ID = "cloudfix-agent-api/EbsRetypeGp3ToSt1", "gp3-to-st1"
RESOURCES_KEY, ID_KEY = "volumes", "volume_id"
ALLOWED_READS = frozenset({("sts", "GetCallerIdentity"), ("ec2", "DescribeVolumes"), ("ec2", "DescribeInstances"), ("ec2", "DescribeVolumesModifications"),
                           ("ec2", "DescribeSnapshots")})
ALLOWED_WRITES = frozenset({("ec2", "CreateSnapshot"), ("ec2", "CreateTags"), ("ec2", "ModifyVolume"), ("ec2", "DeleteSnapshot")})
STATES = ("planned", "snapshot_requested", "snapshot_completed", "modification_submitted", "optimizing", "completed", "verified", "failed", "stopped")
TERMINAL_STATES = ("verified", "failed", "stopped")
ACT_NOW_STATES = ("snapshot_completed", "completed")  # the next step needs no wait on AWS
RETRY_LATER = ("SnapshotCreationPerVolumeRateExceeded", "VolumeModificationRateExceeded", "EmptyAnswer")  # AWS made no change, or a read listed no such volume (EmptyAnswer): run it again later
MAX_FINDING_AGE = datetime.timedelta(hours=24)  # the live check sees the volume now, not how busy it became since the finding
RECOVERY_RECORD = False  # the recovery point is the snapshot, recorded in execution.json
PLAN_OPTIONS = APPLY_OPTIONS = ()
CLOCK_SKEW = datetime.timedelta(minutes=15)  # how much earlier than the plan an adopted snapshot or modification may have started (this machine's clock against AWS's)
RECONCILE_GRACE = datetime.timedelta(minutes=5)  # how long after a lost answer AWS may take to show the snapshot or modification
TARGET_TYPES = ("st1", "sc1")
HDD_SIZE_GIB = (125, 16384)  # st1 and sc1 volumes are 125 GiB to 16 TiB
HDD_THROUGHPUT = {"st1": (40, 250, 500), "sc1": (12, 80, 250)}  # MiB/s: per TiB at the baseline, per TiB in a burst, a volume's most (AWS, EBS HDD volumes)
IAC_MANAGER_KEYS = ("managedby", "managed-by", "managed_by")
IAC_MANAGERS = ("terraform", "opentofu", "pulumi", "cloudformation", "cdk", "crossplane", "kubernetes", "ansible")
IAC_EXACT_KEYS = ("kubernetes.io/created-for/pvc/name", "ebs.csi.aws.com/cluster")
TAGS = [{"Key": "cloudfix-ai:fixer", "Value": FIXER_ID}, {"Key": "cloudfix-ai:originalResourceId", "Value": "<volume-id>"},
        {"Key": "cloudfix-ai:planId", "Value": "<plan-id>"}, {"Key": "cloudfix-ai:executionDate", "Value": "<execution-date>"}]
PLACEHOLDERS = (("region", "the finding's region"), ("volume-id", "the gp3 volume"), ("volume-type", "the finding's target type, `st1` or `sc1`"),
                ("size", "the finding's target size in GiB, at least the volume's size and at least 125"),
                ("instance-id", "the `InstanceId` of the volume's attachment, from step 2"), ("plan-id", "the plan's ID (`plan_id` in `plan.json`)"),
                ("execution-date", "the UTC date the change starts, as YYYY-MM-DD"), ("snapshot-id", "the `SnapshotId` that step 6 returns"))
STEPS = (
    {"id": "account", "title": "Check the account", "when": "plan, apply, status, cleanup", "service": "sts", "operation": "GetCallerIdentity", "params": {},
     "check": "`Account` is the account the finding is for; otherwise stop, the credentials point at another account.",
     "permission": "none (`sts:GetCallerIdentity` needs no permission)"},
    {"id": "volume", "title": "Check the volume", "when": "plan, apply before the snapshot and before the modification, status, and cleanup before the delete", "service": "ec2", "operation": "DescribeVolumes",
     "params": {"VolumeIds": ["<volume-id>"]},
     "check": "the volume exists in `<region>`; `VolumeType` is `gp3`; `State` is `in-use` or `available`; `MultiAttachEnabled` is false; `Size` "
              "is at most `<size>` (a volume cannot shrink); no `cloudfix:dontFixIt` tag, whatever its value; no sign of infrastructure code "
              "(see *Refusals*). Before the snapshot and again before the modification, nothing differs from what the plan recorded, "
              "the attachment included. A volume already `<volume-type>` at "
              "`<size>` GiB is done: change nothing.",
     "permission": "`ec2:DescribeVolumes`", "recovery": "`InvalidVolume.NotFound`: the volume is gone; nothing to change."},
    {"id": "instance", "title": "Check that the volume is not a root volume", "when": "plan, and apply before the snapshot and before the modification, for an attached volume",
     "service": "ec2", "operation": "DescribeInstances", "params": {"InstanceIds": ["<instance-id>"]},
     "check": "the attachment's `Device` (step 2) is not the instance's `RootDeviceName`: st1 and sc1 cannot be a boot volume. An instance that "
              "cannot be read, or names no root device, stops the change.",
     "permission": "`ec2:DescribeInstances`"},
    {"id": "modifications", "title": "Check that no modification is under way", "when": "plan, apply before the snapshot and before the modification, and status", "service": "ec2",
     "operation": "DescribeVolumesModifications", "params": {"VolumeIds": ["<volume-id>"]},
     "check": "the most recent modification, if any, has `ModificationState` `completed`; `InvalidVolumeModification.NotFound` means there is none.",
     "permission": "`ec2:DescribeVolumesModifications`"},
    {"id": "dry_run", "title": "Dry-run the writes", "when": "apply, for each volume before its first write, until it passes", "dry_run_of": ["create_snapshot", "modify_volume", "tag_volume"],
     "dry_run_at": "apply",
     "check": "each answers `DryRunOperation` (allowed). `UnauthorizedOperation` means a permission is missing: stop, nothing has changed.",
     "permission": "the permission of each write below"},
    {"id": "create_snapshot", "title": "Create the recovery snapshot", "when": "apply", "service": "ec2", "operation": "CreateSnapshot",
     "params": {"VolumeId": "<volume-id>", "Description": "cloudfix-ai gp3-to-st1 recovery point, plan <plan-id>",
                "TagSpecifications": [{"ResourceType": "snapshot", "Tags": TAGS}]},
     "check": "note the `SnapshotId` it returns. The tags are created with the snapshot, so it can be found by them even if this answer is lost.",
     "permission": "`ec2:CreateSnapshot`, and `ec2:CreateTags` for the tags created with it",
     "recovery": "nothing on the volume has changed. `SnapshotCreationPerVolumeRateExceeded` or `RequestLimitExceeded`: no snapshot was made, run it again later. "
                 "A lost answer: do not send it again; find the snapshot with step 7."},
    {"id": "find_snapshot", "title": "Find the snapshot after a lost answer", "when": "apply, before step 6, and when the answer to step 6 was lost",
     "service": "ec2", "operation": "DescribeSnapshots",
     "params": {"OwnerIds": ["self"], "Filters": [{"Name": "tag:cloudfix-ai:planId", "Values": ["<plan-id>"]},
                                                  {"Name": "tag:cloudfix-ai:originalResourceId", "Values": ["<volume-id>"]},
                                                  {"Name": "volume-id", "Values": ["<volume-id>"]}]},
     "check": "use a snapshot only if its `VolumeId` is `<volume-id>` and its `StartTime` is no earlier than 15 minutes before the plan was made "
              "(`created_at` in `plan.json`). None after a few minutes: no snapshot was made, plan again.",
     "permission": "`ec2:DescribeSnapshots`"},
    {"id": "wait_snapshot", "title": "Wait for the snapshot", "when": "apply, every 15 seconds, and again before step 9 in a run that resumes after the snapshot completed", "service": "ec2", "operation": "DescribeSnapshots",
     "params": {"SnapshotIds": ["<snapshot-id>"]},
     "check": "`State` is `completed` before the volume is changed; `error` stops the run. Before step 9 in a resumed run, the snapshot must still exist, "
              "be `completed` and be of this volume; otherwise the volume fails, unchanged.", "permission": "`ec2:DescribeSnapshots`"},
    {"id": "modify_volume", "title": "Change the volume's type and size in one modification", "when": "apply, after step 8 (in a resumed run) and steps 2 to 4 pass again",
     "service": "ec2", "operation": "ModifyVolume", "params": {"VolumeId": "<volume-id>", "VolumeType": "<volume-type>", "Size": "<size>"},
     "check": "it answers with a `VolumeModification`; AWS cannot cancel it once submitted. `<size>` equal to the volume's size changes the type "
              "alone; a larger one grows the volume, which cannot shrink again.",
     "permission": "`ec2:ModifyVolume`",
     "recovery": "`VolumeModificationRateExceeded`: nothing changed; AWS names when the next modification is allowed, run it again then. "
                 "`RequestLimitExceeded`: nothing changed, run it again later. "
                 "A lost answer: do not send it again; step 10 shows whether AWS accepted it."},
    {"id": "wait_modification", "title": "Wait for the modification", "when": "apply, every 15 seconds", "service": "ec2",
     "operation": "DescribeVolumesModifications", "params": {"VolumeIds": ["<volume-id>"]},
     "check": "the modification started after the plan was made (allow 15 minutes for clock differences), with `TargetVolumeType` `<volume-type>` "
              "and `TargetSize` `<size>`. Wait until its `ModificationState` is `completed`: `modifying`, then `optimizing`, can take hours. "
              "After a lost answer, no such modification means nothing changed: plan again.",
     "permission": "`ec2:DescribeVolumesModifications`", "recovery": "`failed`: AWS kept the volume as it was; plan again."},
    {"id": "verify", "title": "Verify the volume", "when": "apply", "service": "ec2", "operation": "DescribeVolumes", "params": {"VolumeIds": ["<volume-id>"]},
     "check": "`VolumeType` is `<volume-type>` and `Size` is `<size>`.", "permission": "`ec2:DescribeVolumes`",
     "recovery": "an answer that does not list the volume (no `InvalidVolume.NotFound` either) is a failed read: run it again."},
    {"id": "tag_volume", "title": "Tag the volume", "when": "apply, once verified", "service": "ec2", "operation": "CreateTags",
     "params": {"Resources": ["<volume-id>"], "Tags": TAGS},
     "check": "the volume carries the four `cloudfix-ai:*` tags.", "permission": "`ec2:CreateTags`",
     "recovery": "the change is made; only the tags are missing. Sending it again is safe."},
    {"id": "tag_snapshot", "title": "Tag the snapshot", "when": "apply, only for a tag the snapshot lacks", "service": "ec2", "operation": "CreateTags",
     "params": {"Resources": ["<snapshot-id>"], "Tags": TAGS},
     "check": "the snapshot carries the four `cloudfix-ai:*` tags.", "permission": "`ec2:CreateTags`"},
    {"id": "check_snapshot", "title": "Check the snapshot before deleting it", "when": "status, and cleanup before the delete", "service": "ec2", "operation": "DescribeSnapshots",
     "params": {"SnapshotIds": ["<snapshot-id>"]},
     "check": "the volume is `verified`; the snapshot is the one recorded and not yet deleted; its tag `cloudfix-ai:planId` is `<plan-id>` and its "
              "`VolumeId` is `<volume-id>`. Otherwise delete nothing.",
     "permission": "`ec2:DescribeSnapshots`"},
    {"id": "cleanup_dry_run", "title": "Dry-run the delete", "when": "cleanup, before the delete", "dry_run_of": ["delete_snapshot"], "dry_run_at": "cleanup",
     "check": "`DryRunOperation`; `UnauthorizedOperation`: stop, nothing is deleted.", "permission": "`ec2:DeleteSnapshot`"},
    {"id": "delete_snapshot", "title": "Delete the recovery snapshot", "when": "cleanup, after its own approval or once the retention date has passed",
     "service": "ec2", "operation": "DeleteSnapshot", "params": {"SnapshotId": "<snapshot-id>"},
     "check": "it answers without an error. After this the volume has no recovery point.", "permission": "`ec2:DeleteSnapshot`"},
)
RECOVERY = {
    "planned": ("Approved, nothing sent yet; or AWS refused the first write, so nothing changed.", "Run `apply` again."),
    "snapshot_requested": ("The snapshot was requested; the volume is unchanged.", "Run `apply` again: it waits for the snapshot, or finds it after a lost answer."),
    "snapshot_completed": ("The recovery snapshot exists; the volume is unchanged.", "Run `apply` again: it checks the volume and changes it."),
    "modification_submitted": ("The change of type and size was submitted. AWS cannot cancel it, and a grown volume cannot shrink.",
                               "Run `apply` again: it waits for the modification."),
    "optimizing": ("The volume already has its new type and size; AWS is still optimizing it.", "Run `apply` again later; this can take hours."),
    "completed": ("AWS finished the modification; it is not yet verified and tagged.", "Run `apply` again."),
    "verified": ("The volume is at the target type and size. The snapshot is kept, and billed, until cleanup.",
                 "Run `cleanup` after approving it, or once the retention date has passed. To go back: a second modification to gp3 at the "
                 "volume's present size with `--iops` and `--throughput` set to the values the plan recorded (`go_back` in `status`; without them "
                 "AWS sets 3,000 IOPS and 125 MiB/s; a volume cannot shrink; it counts toward AWS's limit of four in 24 hours), or a new volume "
                 "from the snapshot, which has a new volume ID."),
    "failed": ("A write's answer was lost and AWS shows no sign of it, or AWS failed the step. Read `reason`.",
               "Run `status`, then plan again. Nothing is sent again from this record."),
    "stopped": ("The volume changed since the plan, or is now one the fixer refuses, so nothing more was sent.", "Run `status`, then plan again."),
}
CLEANUP_BY_DATE = True  # `cleanup` may delete the snapshot on or after the date --keep-snapshot-days set at approval
CLEANUP_NOTE = ("The recovery snapshot is kept, and billed, until `cleanup` deletes it. Nothing runs `cleanup` on its own: run it after the person "
                "approves the cleanup (`--approve` and `--approval-text`), or on or after the date `--keep-snapshot-days` set at approval.")


def tags_of(item):
    return {tag.get("Key"): tag.get("Value") for tag in item.get("Tags") or [] if isinstance(tag, dict)}


def iac_signals(tags):
    """The tags that show a volume is managed by infrastructure code; its code, not this fixer, should change it."""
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
        elif key in IAC_EXACT_KEYS:
            signals.append("tag %s=%s (Kubernetes-provisioned volume)" % (key, text))
    return signals


def whole(value):
    """A whole number of GiB as an int, or None. JSON may give 125 as 125.0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if float(value).is_integer() else None


def target_of(finding, rid):
    """The finding's target, or (None, why) when it is not an st1 or sc1 target within AWS's limits for this volume.
    The Agent API answer's recommendation.parameters are {VolumeId, VolumeType, Size}."""
    recommendation = finding.get("recommendation") or {}
    parameters = recommendation.get("parameters") or {}
    if recommendation.get("action") != "retype_volume":
        return None, "the finding's action is %s, not retype_volume" % recommendation.get("action")
    if parameters.get("VolumeId") != rid:
        return None, "the finding's VolumeId is %s, not %s" % (parameters.get("VolumeId"), rid)
    if parameters.get("VolumeType") not in TARGET_TYPES:
        return None, "the finding's target is %s, not st1 or sc1" % parameters.get("VolumeType")
    size = whole(parameters.get("Size"))
    if size is None:
        return None, "the finding has no whole Size in GiB"
    if not HDD_SIZE_GIB[0] <= size <= HDD_SIZE_GIB[1]:
        return None, "an st1 or sc1 volume is 125 to 16,384 GiB, not %d" % size
    return {"volume_type": parameters["VolumeType"], "size_gib": size}, None


def at_target(live, target):
    return live.get("VolumeType") == target["volume_type"] and live.get("Size") == target["size_gib"]


def current_of(live):
    attachment = (live.get("Attachments") or [None])[0]
    return {"type": live.get("VolumeType"), "size_gib": live.get("Size"), "iops": live.get("Iops"), "throughput": live.get("Throughput"),
            "state": live.get("State"), "availability_zone": live.get("AvailabilityZone"),
            "attachment": None if not attachment else {"instance_id": attachment.get("InstanceId"), "device": attachment.get("Device")},
            "tags": tags_of(live)}


def latest(modifications):
    return max(modifications, key=lambda m: parse_time(m["StartTime"])) if modifications else None


def read_volume(ctx, rid, step_id="volume"):
    """(volume, None), (None, None) when AWS says it does not exist, or (None, error) when the read failed. Only InvalidVolume.NotFound
    means gone: an answer that lists no such volume says nothing, so it is a failed read, tried again on the next run."""
    record = ctx.call(step_id, rid)
    if "error" in record:
        return (None, None) if record["error"]["code"] == "InvalidVolume.NotFound" else (None, "%s: %s" % (record["error"]["code"], record["error"]["message"]))
    volumes = [item for item in record["output"].get("Volumes") or [] if isinstance(item, dict) and item.get("VolumeId") == rid]
    if not volumes:
        return None, "EmptyAnswer: DescribeVolumes answered without volume %s and without InvalidVolume.NotFound" % rid
    return volumes[0], None


def read_modifications(ctx, rid, step_id="modifications"):
    record = ctx.call(step_id, rid)
    if "error" in record:
        if record["error"]["code"] == "InvalidVolumeModification.NotFound":
            return [], None
        return None, "%s: %s" % (record["error"]["code"], record["error"]["message"])
    return [m for m in record["output"].get("VolumesModifications") or [] if isinstance(m, dict) and m.get("StartTime")], None


def live_refusal(ctx, live, target):
    """Why the live volume is not one this fixer may change, or None. The account was checked once, before; the root check is root_refusal."""
    if live is None:
        return "the volume no longer exists"
    if not str(live.get("AvailabilityZone", "")).startswith(ctx.region):
        return "the volume is in %s, not the finding's region %s" % (live.get("AvailabilityZone"), ctx.region)
    tags = tags_of(live)
    if "cloudfix:dontFixIt" in tags:
        return "the volume carries the cloudfix:dontFixIt tag"
    signals = iac_signals(tags)
    if signals:
        return "infrastructure code manages the volume (%s); change it in that code instead" % "; ".join(signals)
    if live.get("VolumeType") != "gp3":
        return "the volume is %s, no longer gp3" % live.get("VolumeType")
    if live.get("State") not in ("in-use", "available"):
        return "the volume is %s, not in-use or available" % live.get("State")
    if live.get("MultiAttachEnabled") is not False:
        return "the volume has Multi-Attach enabled, or AWS did not say it is off; st1 and sc1 do not support Multi-Attach"
    if not isinstance(live.get("Size"), int) or live["Size"] > target["size_gib"]:
        return "the volume is %s GiB, more than the finding's %s GiB; a volume cannot shrink" % (live.get("Size"), target["size_gib"])
    return None


def root_refusal(ctx, rid, live):
    """(why the volume is refused as a root volume, None), (None, None) when no attachment is a root device, or (None, error) when an
    attached instance could not be read. st1 and sc1 cannot be a boot volume, so a volume whose attachment is the instance's root
    device is refused; an instance that does not exist or names no root device is refused too."""
    for attachment in live.get("Attachments") or []:
        instance_id, device = attachment.get("InstanceId"), attachment.get("Device")
        if not instance_id:
            return "an attachment of the volume names no instance, so it cannot be checked as a root volume", None
        record = ctx.call("instance", rid, **{"instance-id": instance_id})
        if "error" in record:
            if record["error"]["code"].startswith("InvalidInstanceID"):
                return "instance %s, which the volume is attached to, cannot be found (%s)" % (instance_id, record["error"]["code"]), None
            return None, "%s: %s" % (record["error"]["code"], record["error"]["message"])
        found = [item for reservation in record["output"].get("Reservations") or [] for item in reservation.get("Instances") or []
                 if isinstance(item, dict) and item.get("InstanceId") == instance_id]
        if not found:
            return "instance %s, which the volume is attached to, cannot be found" % instance_id, None
        root = found[0].get("RootDeviceName")
        if not root:
            return "instance %s names no root device, so the volume may be its boot volume" % instance_id, None
        if device == root:
            return "the volume is the root volume (%s) of instance %s; st1 and sc1 cannot be a boot volume" % (device, instance_id), None
    return None, None


def modification_refusal(modifications):
    last = latest(modifications)
    if last and last.get("ModificationState") != "completed":
        return "the volume's most recent modification is %s, not completed" % last.get("ModificationState")
    return None


def resource_values(entry, rec):
    target, attached = entry.get("target") or {}, (entry.get("current") or {}).get("attachment") or {}
    return {"volume-id": entry[ID_KEY], "volume-type": target.get("volume_type"), "size": target.get("size_gib"),
            "instance-id": attached.get("instance_id"), "snapshot-id": rec.get("snapshot_id")}


def plan_resource(ctx, finding, rid):
    """The live check at plan time: reads only. A read a later run may answer gives `unchecked`, and plan writes no plan."""
    target, why = target_of(finding, rid)
    entry = {"target": target, "estimate": finding.get("costs"), "current": None}
    if why:
        return dict(entry, refusal=why)
    live, error = read_volume(ctx, rid)
    if error:
        return dict(entry, **unread("the volume", error))
    if live is not None:
        entry["current"] = current_of(live)
        if at_target(live, target) and str(live.get("AvailabilityZone", "")).startswith(ctx.region):
            return dict(entry, done=True)
    refusal = live_refusal(ctx, live, target)
    if refusal:
        return dict(entry, refusal=refusal)
    refusal, error = root_refusal(ctx, rid, live)
    if refusal or error:
        return dict(entry, **({"refusal": refusal} if refusal else unread("the attached instance", error)))
    modifications, error = read_modifications(ctx, rid)
    return dict(entry, **(unread("the modifications", error) if error else {"refusal": modification_refusal(modifications)}))


def hdd_throughput(volume_type, size_gib):
    """(baseline, burst) MiB/s of an st1 or sc1 volume of this size, as text: AWS scales both with the size, up to the type's most."""
    base, burst, most = HDD_THROUGHPUT[volume_type]
    return tuple("%g" % round(min(rate * size_gib / 1024.0, most), 1) for rate in (base, burst))


def go_back(region, rid, entry, profile=None):
    """The second modification that takes the volume back to gp3 with the IOPS and throughput the plan recorded. Without them AWS sets
    3,000 IOPS and 125 MiB/s (ModifyVolume: a change to gp3 defaults Iops to 3,000 and, from another type, Throughput to 125).
    With the AWS CLI profile the plan or this command used, when there was one."""
    current = entry.get("current") or {}
    return "aws ec2 modify-volume --volume-id %s --volume-type gp3 --iops %s --throughput %s --region %s%s" % (
        rid, current.get("iops"), current.get("throughput"), region, " --profile %s" % shell_word(profile) if profile else "")


def describe_resource(entry, plan):
    rid, current, target = entry[ID_KEY], entry.get("current") or {}, entry.get("target") or {}
    if entry.get("refusal"):
        return "%s is not changed: %s. The change proposal stays the route for it." % (rid, entry["refusal"])
    if entry.get("done"):
        return "%s is already %s at %s GiB; nothing to change." % (rid, target.get("volume_type"), target.get("size_gib"))
    attached = current.get("attachment")
    where = "attached to %s as %s" % (attached["instance_id"], attached["device"]) if attached else "not attached"
    costs = entry.get("estimate") or {}
    saving = ("an estimated saving of $%.2f a year (%s)" % (costs["annual_savings"], str(costs.get("basis", "")).replace("_", " "))
              if isinstance(costs.get("annual_savings"), (int, float)) else "no saving estimate in the finding")
    grows = target.get("size_gib") != current.get("size_gib")
    size = ("It grows to %s GiB, the finding's size, in the same modification (an st1 or sc1 volume is at least 125 GiB). A volume cannot shrink: "
            "going back to gp3 keeps %s GiB, and the file system does not grow until you extend it." % (target.get("size_gib"), target.get("size_gib"))
            if grows else "It keeps its size.")
    baseline, burst = hdd_throughput(target["volume_type"], target["size_gib"])
    slower = ("At %s GiB its baseline throughput is about %s MiB/s (now %s MiB/s), with bursts to about %s MiB/s only while its burst credits "
              "last. AWS counts each read or write of 1 MiB or less as 1 MiB, so small random reads and writes get about %s a second at "
              "the baseline (now %s IOPS)." % (target["size_gib"], baseline, current.get("throughput"), burst, baseline, current.get("iops")))
    return ("%s (gp3, %s GiB, %s IOPS, %s MiB/s, %s, %s) changes to %s, for %s. %s %s is a hard disk volume type: small random reads and writes "
            "are much slower than on gp3. %s A snapshot of it is taken first and kept as the recovery point until you approve its cleanup; restoring "
            "it gives a new volume with a new ID. To go back to gp3 afterwards, with its present IOPS and throughput: `%s`. Nothing changes "
            "until you say yes." % (
                rid, current.get("size_gib"), current.get("iops"), current.get("throughput"), current.get("state"), where, target.get("volume_type"),
                saving, size, target.get("volume_type"), slower, go_back(plan["region"], rid, entry, plan.get("profile"))))


def status_resource(ctx, rid, entry, rec):
    """The live volume, the recorded snapshot and the most recent modification, from AWS now. Reads only."""
    live, unread = read_volume(ctx, rid)
    report = {"live": {"error": unread} if unread else None if live is None else
              {key: value for key, value in current_of(live).items() if key in ("type", "size_gib", "iops", "throughput", "state")}}
    target = entry.get("target") or {}
    if rec.get("state") == "verified":  # done only while AWS agrees
        if unread:
            report["unconfirmed"] = unreadable("the live volume", unread, "ec2:DescribeVolumes")
        elif live is None:
            report["unconfirmed"] = ["failed", "AWS shows the verified volume no longer exists"]
        elif not at_target(live, target):
            report["unconfirmed"] = ["failed", "AWS now shows the volume as %s, %s GiB, not the verified %s, %s GiB" % (
                live.get("VolumeType"), live.get("Size"), target.get("volume_type"), target.get("size_gib"))]
    modifications, error = read_modifications(ctx, rid)
    last = latest(modifications or [])
    report["modification"] = {"error": error} if error else None if last is None else {
        "state": last.get("ModificationState"), "target_type": last.get("TargetVolumeType"), "target_size": last.get("TargetSize"),
        "original_size": last.get("OriginalSize"), "start": last.get("StartTime"), "progress": last.get("Progress")}
    sent = (any(item.get("state") == "modification_submitted" for item in rec.get("history") or []) or
            (rec.get("sending") or {}).get("operation") == "ModifyVolume")  # a run killed (or still running) while it was out
    if sent:
        report["go_back"] = go_back(ctx.region, rid, entry, ctx.profile)  # only once the type change was sent: before it, the volume is still gp3
    report["snapshot"] = None
    if rec.get("snapshot_deleted"):  # cleanup deleted it: AWS would only answer InvalidSnapshot.NotFound
        report["snapshot"] = {"snapshot_id": rec.get("snapshot_id"), "deleted": True}
    elif rec.get("snapshot_id"):
        record = ctx.call("check_snapshot", rid)
        if "error" in record:
            report["snapshot"] = {"snapshot_id": rec["snapshot_id"], "error": record["error"]["code"]}
        else:
            found = (record["output"].get("Snapshots") or [{}])[0]
            report["snapshot"] = {"snapshot_id": rec["snapshot_id"], "state": found.get("State"), "volume_id": found.get("VolumeId"), "deleted": False}
        if rec.get("state") == "verified" and not report.get("unconfirmed"):  # the recovery point is part of done
            report["unconfirmed"] = recovery_unconfirmed(ctx, rid, record)
    return report


def unreadable(what, error, permission):
    """status_resource's `unconfirmed` for a read that failed. AWS was not asked, so it shows nothing different: the next action is the
    read, never a report of drift."""
    code, why = error.split(":", 1)[0], "%s could not be read: %s" % (what, error)
    if retry_later(code):
        return ["in_progress", why]
    return ["failed", why, "grant %s, then run status again" % permission if code in DENIED_CODES else
            "read the reason AWS gave, then run status again; nothing is known to have changed in AWS"]


def delete_out(rec):
    """Whether a cleanup sent DeleteSnapshot and its answer was lost, or the run ended while it was out: the delete may have reached AWS."""
    return any((rec.get(key) or {}).get("operation") == "DeleteSnapshot" for key in ("answer_lost", "sending"))


def deleting(sid):
    """status's `unconfirmed` while a delete of the recovery snapshot may have reached AWS: cleanup reconciles it, with no approval needed."""
    return ["in_progress", "a delete of recovery snapshot %s was sent and may have reached AWS; its answer was lost" % sid,
            "run cleanup again, with the same command, to reconcile from AWS"]


def recovery_unconfirmed(ctx, rid, record):
    """status of a verified volume: ["in_progress" or "failed", why] when the check_snapshot answer does not show its recovery snapshot
    as this plan's completed snapshot of the volume, or None."""
    sid = ctx.record(rid)["snapshot_id"]
    if "error" in record:
        code = record["error"]["code"]
        if delete_out(ctx.record(rid)):
            return deleting(sid)
        if code == "InvalidSnapshot.NotFound":
            return ["failed", "recovery snapshot %s no longer exists; the volume can no longer be restored from it, though cleanup did not delete it" % sid,
                    "tell the person the volume has no recovery point now; do not run cleanup, it has nothing to delete"]
        return unreadable("recovery snapshot %s" % sid, "%s: %s" % (code, record["error"]["message"]), "ec2:DescribeSnapshots")
    found = listed_snapshot(record, sid)
    if found is None:  # AWS answers InvalidSnapshot.NotFound for an ID it does not know: an answer without it is a failed read
        return unreadable("recovery snapshot %s" % sid, "EmptyAnswer: the answer did not list it", "ec2:DescribeSnapshots")
    if tags_of(found).get("cloudfix-ai:planId") != ctx.plan["plan_id"]:
        return ["failed", "snapshot %s does not carry this plan's cloudfix-ai:planId tag" % sid]
    if found.get("VolumeId") != rid:
        return ["failed", "snapshot %s is of %s, not %s" % (sid, found.get("VolumeId"), rid)]
    if found.get("State") != "completed":
        return ["failed", "recovery snapshot %s is %s, not completed" % (sid, found.get("State"))]
    return None


def cleanup_resource(ctx, rid, entry, rec, approved):
    """Delete the plan's recovery snapshot of a verified volume: (deleted, why not). Nothing to delete (no snapshot was taken, or cleanup
    deleted it already) is (False, None), so a second cleanup after a delete is done."""
    ctx.recover_sending(rid)
    if rec.get("state") != "verified":
        return False, "the volume is not verified (state %s); the snapshot stays" % rec.get("state", "not_started")
    if not rec.get("snapshot_id") or rec.get("snapshot_deleted"):
        return False, None
    keep = ctx.execution["approval"].get("keep_snapshot_until")
    allowed = approved or bool(keep and now() >= parse_time(keep))
    refusal = "the cleanup needs the person's own approval (--approve and --approval-text)%s" % (" or the retention date %s" % keep if keep else "")
    lost_delete = (rec.get("answer_lost") or {}).get("operation") == "DeleteSnapshot"
    if not allowed and not lost_delete:  # reconciling a lost delete only reads, so it needs no approval
        return False, refusal
    record = ctx.call("check_snapshot", rid)  # first, so a delete whose answer was lost is reconciled whatever the volume now is
    if "error" in record:
        code = record["error"]["code"]
        if code == "InvalidSnapshot.NotFound" and lost_delete:
            rec.pop("answer_lost")
            rec.pop("reason", None)
            rec["snapshot_deleted"], rec["snapshot_deleted_at"] = True, iso(now())  # the delete whose answer was lost took effect
            ctx.save()
            return True, None
        ctx.halt(rid, "snapshot %s could not be read: %s; nothing was deleted" % (rec["snapshot_id"], code), retry_later(code))
        return False, ctx.reasons[rid]
    if not allowed:  # the snapshot is still there: deleting it needs the approval or the retention date
        return False, refusal
    live, unread = read_volume(ctx, rid)  # the snapshot is the only way back while AWS does not show the volume at the target
    if unread or live is None or not at_target(live, entry["target"]):
        why = ("the volume could not be read: %s" % unread if unread else "AWS shows the volume no longer exists" if live is None else
               "AWS shows the volume as %s, %s GiB, not the verified %s, %s GiB" % (
                   live.get("VolumeType"), live.get("Size"), entry["target"].get("volume_type"), entry["target"].get("size_gib")))
        ctx.halt(rid, "%s; snapshot %s is its recovery point, nothing was deleted" % (why, rec["snapshot_id"]),
                 bool(unread) and retry_later(unread.split(":", 1)[0]))
        return False, ctx.reasons[rid]
    found = (record["output"].get("Snapshots") or [{}])[0]
    if tags_of(found).get("cloudfix-ai:planId") != ctx.plan["plan_id"]:
        return False, "snapshot %s does not carry this plan's cloudfix-ai:planId tag; nothing was deleted" % rec["snapshot_id"]
    if found.get("VolumeId") != rid:
        return False, "snapshot %s is of %s, not %s; nothing was deleted" % (rec["snapshot_id"], found.get("VolumeId"), rid)
    if ctx.write(rid, "delete_snapshot", "verified") is None:
        return False, ctx.reasons.get(rid)
    for key in ("answer_lost", "reason", "sending", "halted"):
        rec.pop(key, None)
    rec["snapshot_deleted"], rec["snapshot_deleted_at"] = True, iso(now())
    ctx.save()
    return True, None


def next_action(state, rec, execution, halted=None):
    if state == "refused":
        return "nothing: the fixer will not change it; use the change proposal"
    if state == "done":
        return "nothing: already at the target"
    if state in ("planned", "not_started") and not execution and not halted:
        return "show plan.md and ask; on a yes, run apply with the plan's SHA-256 and the person's words"
    if state in ("failed", "stopped"):
        kept = rec.get("snapshot_id") and not rec.get("snapshot_deleted")
        return "run status, then plan again; nothing more is sent from this plan" + (
            "; snapshot %s is kept, and billed: tell the person, who can delete it (aws ec2 delete-snapshot) once it is not needed" % rec["snapshot_id"] if kept else "")
    if state == "verified":  # a cleanup's refusal is in its own output; the volume's next action stays the cleanup
        return cleanup_action(rec, execution)
    if halted == "refused":  # only a dry run that AWS denied halts as refused; any other dry-run error halts as failed
        return "grant the permission the dry run named, then run apply again"
    if halted == "failed":
        return "read the reason AWS gave, then run apply again; it checks the volume before sending anything"
    return "run apply again later" if halted else "run apply again"


def cleanup_action(rec, execution):
    if not rec.get("snapshot_id"):
        return "nothing: no recovery snapshot was taken"
    if rec.get("snapshot_deleted"):
        return "nothing: the recovery snapshot was deleted"
    keep = ((execution or {}).get("approval") or {}).get("keep_snapshot_until")
    when = " or on or after %s" % keep if keep else ""
    return "run cleanup after the person approves it%s, to delete recovery snapshot %s; nothing runs cleanup on its own" % (when, rec["snapshot_id"])


def differences(planned, live):
    """The recorded fields of the volume that differ between the plan and now."""
    return ["%s %s, planned %s" % (key, json.dumps(live.get(key)), json.dumps(planned.get(key))) for key in
            ("type", "size_gib", "iops", "throughput", "state", "availability_zone", "attachment", "tags") if planned.get(key) != live.get(key)]


def listed_snapshot(record, sid):
    """The snapshot `sid` from a DescribeSnapshots answer by ID, or None when the answer does not list it. AWS answers
    InvalidSnapshot.NotFound for an ID it does not know, so an answer without it says nothing: a failed read, tried again."""
    return next((item for item in record["output"].get("Snapshots") or [] if isinstance(item, dict) and item.get("SnapshotId") == sid), None)


def find_snapshot(ctx, rid):
    """This plan's snapshot of the volume, found by its tags: (snapshot, None, None), (None, None, None) when there is none,
    (None, why it cannot be used, None), or (None, None, the read's error) when AWS could not be asked."""
    record = ctx.call("find_snapshot", rid)
    if "error" in record:
        return None, None, "%s: %s" % (record["error"]["code"], record["error"]["message"])
    earliest = parse_time(ctx.plan["created_at"]) - CLOCK_SKEW
    found = [s for s in record["output"].get("Snapshots") or [] if isinstance(s, dict)]
    usable = [s for s in found if s.get("VolumeId") == rid and s.get("StartTime") and parse_time(s["StartTime"]) >= earliest]
    if usable:
        return max(usable, key=lambda s: parse_time(s["StartTime"])), None, None
    if found:  # tags anyone may write; a snapshot of another volume, or older than the plan, is not this plan's recovery point
        return None, "snapshot %s carries this plan's tags but is of %s or started before the plan; it is not the recovery point" % (
            found[0].get("SnapshotId"), found[0].get("VolumeId")), None
    return None, None, None


def our_modification(ctx, modifications, target):
    """The modification this plan asked for: started after the plan (allowing CLOCK_SKEW between this machine and AWS), with exactly
    the target type and size. The plan's live check saw the volume gp3 with its last modification completed, so a match in that
    window is no one else's."""
    earliest = parse_time(ctx.plan["created_at"]) - CLOCK_SKEW
    return latest([m for m in modifications if parse_time(m["StartTime"]) >= earliest and m.get("TargetVolumeType") == target["volume_type"]
                   and m.get("TargetSize") == target["size_gib"]])


def since(rec, moment=None):
    return now() - parse_time(moment or rec["history"][-1]["at"])


def check_before_write(ctx, rid, entry, rec, modifications=None):
    """The live check again, just before a write: (live volume, modifications) or None when the volume was stopped or halted."""
    live, error = read_volume(ctx, rid)
    if error:
        ctx.read_failed(rid, "the volume", error)
        return None
    if live is not None and at_target(live, entry["target"]):
        ctx.move(rid, "verified", "already %s at the target size; this run changed nothing" % entry["target"]["volume_type"],
                 already_at_target=rec["state"] == "planned", final=current_of(live))
        return None
    refusal = live_refusal(ctx, live, entry["target"])
    if not refusal:  # before CreateSnapshot and again before ModifyVolume: neither write changes what the plan recorded of the volume
        changed = differences(entry["current"], current_of(live))
        refusal = "; ".join(changed) if changed else None
    if not refusal:
        refusal, error = root_refusal(ctx, rid, live)
        if error:
            ctx.read_failed(rid, "the attached instance", error)
            return None
    if modifications is None and not refusal:
        modifications, error = read_modifications(ctx, rid)
        if error:
            ctx.read_failed(rid, "the modifications", error)
            return None
    refusal = refusal or modification_refusal(modifications)
    if refusal:
        ctx.move(rid, "stopped", "the volume changed since the plan: %s; plan again" % refusal)
        return None
    return live, modifications


def handle_planned(ctx, rid, entry, rec):
    if check_before_write(ctx, rid, entry, rec) is None:
        return
    snapshot, problem, error = find_snapshot(ctx, rid)  # a run that stopped between sending CreateSnapshot and saving its answer
    if error:
        return ctx.read_failed(rid, "the snapshots", error)
    if problem:
        return ctx.halt(rid, problem, False)
    if snapshot is None:
        output = ctx.write(rid, "create_snapshot", "snapshot_requested")
        if output is None:
            return
        snapshot = output
    ctx.move(rid, "snapshot_requested", snapshot_id=snapshot["SnapshotId"])


def handle_snapshot_requested(ctx, rid, entry, rec):
    if not rec.get("snapshot_id"):  # the answer to CreateSnapshot was lost: adopt what AWS shows, never send it again
        snapshot, problem, error = find_snapshot(ctx, rid)
        if error:  # not an answer about the snapshot: ask again on the next run
            return ctx.read_failed(rid, "the snapshots", error)
        if problem:
            return ctx.move(rid, "failed", problem)
        if snapshot is None:
            if since(rec, rec["answer_lost"]["at"]) < RECONCILE_GRACE:
                return
            return ctx.move(rid, "failed", "the answer to CreateSnapshot was lost and AWS shows no snapshot of this plan for the volume, "
                                           "so nothing was made; plan again")
        rec.pop("answer_lost", None)
        rec["snapshot_id"], rec["snapshot_adopted"] = snapshot["SnapshotId"], True
        ctx.save()
    snapshot = recovery_snapshot(ctx, rid, rec, since(rec) < RECONCILE_GRACE)
    if snapshot is None:
        return
    if snapshot.get("State") == "completed":
        ctx.move(rid, "snapshot_completed", snapshot_tags=tags_of(snapshot), snapshot_seen_in_run=len(ctx.execution["runs"]))
    elif snapshot.get("State") == "error":
        ctx.move(rid, "failed", "snapshot %s failed: %s; the volume is unchanged, plan again" % (rec["snapshot_id"], snapshot.get("StateMessage") or "state error"))


def recovery_snapshot(ctx, rid, rec, new=False):
    """The recorded snapshot as AWS shows it now, or None when this run cannot go on with it (the volume was moved or halted).
    `new`: a snapshot just created can take a moment to show, so its absence is not yet final."""
    record = ctx.call("wait_snapshot", rid)
    if "error" in record:
        if record["error"]["code"] == "InvalidSnapshot.NotFound":
            if not new:
                ctx.move(rid, "failed", "snapshot %s no longer exists, so there is no recovery point; the volume is unchanged, plan again" % rec["snapshot_id"])
            return None
        ctx.read_failed(rid, "snapshot %s" % rec["snapshot_id"], "%s: %s" % (record["error"]["code"], record["error"]["message"]))
        return None
    snapshot = listed_snapshot(record, rec["snapshot_id"])
    if snapshot is None:
        ctx.read_failed(rid, "snapshot %s" % rec["snapshot_id"], "EmptyAnswer: DescribeSnapshots answered without it and without InvalidSnapshot.NotFound")
        return None
    if snapshot.get("VolumeId") != rid:
        ctx.move(rid, "failed", "snapshot %s is of %s, not %s; nothing more is sent" % (rec["snapshot_id"], snapshot.get("VolumeId"), rid))
        return None
    return snapshot


def handle_snapshot_completed(ctx, rid, entry, rec):
    modifications, error = read_modifications(ctx, rid)
    if error:
        return ctx.read_failed(rid, "the modifications", error)
    ours = our_modification(ctx, modifications, entry["target"])
    if ours is None:  # not sent yet: check the recovery point (when an earlier run saw it completed), then the volume, then send the one modification once
        earlier = rec.get("snapshot_seen_in_run") != len(ctx.execution["runs"])  # an earlier apply saw it completed: someone may have deleted it since
        snapshot = recovery_snapshot(ctx, rid, rec) if earlier else {"State": "completed"}
        if snapshot is None:
            return
        if snapshot.get("State") != "completed":
            return ctx.move(rid, "failed", "snapshot %s is %s, not completed, so there is no recovery point; the volume is unchanged, plan again" % (
                rec["snapshot_id"], snapshot.get("State")))
        if check_before_write(ctx, rid, entry, rec, modifications) is None:
            return
        output = ctx.write(rid, "modify_volume", "modification_submitted")
        if output is None:
            return
        ours = output.get("VolumeModification") or {}
    ctx.move(rid, "modification_submitted", modification_start=ours.get("StartTime"))


def handle_modification_submitted(ctx, rid, entry, rec):
    modifications, error = read_modifications(ctx, rid, "wait_modification")
    if error:
        return ctx.read_failed(rid, "the modifications", error)
    ours = our_modification(ctx, modifications, entry["target"])
    if ours is None:
        lost = rec.get("answer_lost")
        if since(rec, lost["at"] if lost else None) < RECONCILE_GRACE:
            return
        return ctx.move(rid, "failed", ("the answer to ModifyVolume was lost and AWS shows no modification of this plan, so nothing changed; plan again" if lost else
                                        "AWS shows no modification of this plan; plan again"))
    if rec.pop("answer_lost", None) or not rec.get("modification_start"):
        rec["modification_start"] = ours["StartTime"]
        ctx.save()
    state = ours.get("ModificationState")
    if state == "optimizing" and rec["state"] != "optimizing":
        ctx.move(rid, "optimizing")
    elif state == "completed":
        ctx.move(rid, "completed")
    elif state == "failed":
        ctx.move(rid, "failed", "AWS failed the modification: %s; the volume kept its type and size, plan again" % (ours.get("StatusMessage") or "no message"))


def handle_completed(ctx, rid, entry, rec):
    live, error = read_volume(ctx, rid, "verify")
    if error:
        return ctx.read_failed(rid, "the volume", error)
    target = entry["target"]
    if live is None or not at_target(live, target):
        found = "no volume" if live is None else "%s, %s GiB" % (live.get("VolumeType"), live.get("Size"))
        return ctx.move(rid, "failed", "verification failed: expected %s, %s GiB; found %s" % (target["volume_type"], target["size_gib"], found))
    rec["final"] = current_of(live)
    wanted = {tag["Key"]: tag["Value"] for tag in fill(TAGS, ctx.values(rid))}
    if any(tags_of(live).get(key) != value for key, value in wanted.items() if key != "cloudfix-ai:executionDate") and ctx.write(rid, "tag_volume", "completed") is None:
        return
    if rec.get("snapshot_id") and any(key not in (rec.get("snapshot_tags") or {}) for key in wanted):
        if ctx.write(rid, "tag_snapshot", "completed") is None:
            return
        rec["snapshot_tags"] = dict(wanted, **(rec.get("snapshot_tags") or {}))
    rec.pop("answer_lost", None)
    ctx.move(rid, "verified")


HANDLERS = {"planned": handle_planned, "snapshot_requested": handle_snapshot_requested, "snapshot_completed": handle_snapshot_completed,
            "modification_submitted": handle_modification_submitted, "optimizing": handle_modification_submitted, "completed": handle_completed}

if __name__ == "__main__":
    sys.exit(main())
