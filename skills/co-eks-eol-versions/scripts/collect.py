#!/usr/bin/env python3
"""Collect the evidence for a CloudFix Agent API check on this machine, and prepare exactly what would be sent.

Python 3.9+ standard library and AWS CLI v2. This file is the same in every CloudFix Agent API skill.
It never calls CloudFix and never changes AWS. Its commands:

  collect  read AWS, its price list and the costs file; write private/ (stays here), outbound/ (the exact bodies) and preview.md
  approve  record the user's yes for the preview they saw: its destination and the bodies now in outbound/
  check    exit 0 only when a file is, byte for byte, a body the user approved; write those bytes to --copy and print the
           approved URL to post the copy to; run it before each send (it removes that body's earlier answer)
  restore  put the real identifiers back into CloudFix's answers (answers/ -> response-*.json); exit 0 only when every
           approved body has an answer with HTTP 200
  definition  print what a saved copy of the API definition says about itself and about a finder's answers
  storage-changes  print each cluster whose storage type was set, and when, from a saved CloudTrail list of ModifyDBCluster events

A body in outbound/ holds no account ID, resource ID, ARN, name, endpoint, tag or free text: part 1 builds it from an
allowlist, and each identifier becomes an alias such as `db-1`. The Region, configuration values, creation times,
metric series and cost figures are real. The alias table is private/aliases.json.
"""
import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

API = "https://app.cloudfix.com"
ROUTE = "/api/v3/agent/finders/%s/assessments"
CAP, BUDGET, BODY_LIMIT = 10, 120000, 5500000  # resources and datapoints per call; bytes, under the API's 6 MB
UNMATCHED = "Costs-file keys that matched no resource"  # the preview section that names them
SHOWN = 5  # of those keys, the ones the summary line names; preview.md names them all
UTC, DAY, GIB = dt.timezone.utc, dt.timedelta(days=1), 1 << 30
RUN = subprocess.run  # one seam: every AWS CLI call goes through it
# Every AWS call this file can make. All are reads.
CALLS = {("sts", "get-caller-identity"), ("rds", "describe-db-instances"), ("rds", "describe-db-clusters"),
         ("rds", "describe-global-clusters"), ("ec2", "describe-volumes"), ("eks", "list-clusters"), ("eks", "describe-cluster"),
         ("cloudwatch", "get-metric-data"), ("pricing", "get-products")}
ANSWERS_IN = {"pricing": "us-east-1"}  # the Price List API answers here for every Region


class Stop(Exception):
    """The run cannot go on. The message is one line for the user."""


class Refused(Exception):
    """A value the allowlist cannot classify. The resource is not sent."""


class Unknown(Exception):
    """A cost that cannot be established. str(error) is the reason. Unknown is never sent as 0."""


class Gap(Exception):
    """Usage data that CloudWatch does not have. str(error) is the reason. A day without data is unknown, not a day without load."""


def parse_time(text):
    """An AWS timestamp, with any number of fraction digits, as an aware UTC datetime."""
    match = re.fullmatch(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?", text) if isinstance(text, str) else None
    if not match:
        raise Refused("not a timestamp: %r" % (text,))
    year, month, day, hour, minute, second = (int(part) for part in match.groups()[:6])
    micro = int((match.group(7) or "0")[:6].ljust(6, "0"))
    zone = match.group(8) or "Z"
    offset = dt.timedelta(0) if zone == "Z" else (1 if zone[0] == "+" else -1) * dt.timedelta(hours=int(zone[1:3]), minutes=int(zone[-2:]))
    return dt.datetime(year, month, day, hour, minute, second, micro, UTC) - offset


def iso(moment):
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def dumps(body):
    return json.dumps(body, separators=(",", ":"), sort_keys=True, allow_nan=False)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def preview_id(api, bodies):
    """The name of one preview: its destination and the SHA-256 of each exact body. Another destination or another byte is another preview."""
    return sha(dumps({"api": api, "sha256": bodies}).encode())[:16]


def bodies_in(out):
    return {path.name: sha(path.read_bytes()) for path in sorted((Path(out) / "outbound").glob("request-*.json"))}


# --- part 1: what leaves the machine ---------------------------------------------------------------------------------
# Per finder, the fields that are sent. A field that is not named here is never copied. Kinds:
#   arn, db, cluster, volume, eks   an identifier: replaced by an alias (an ARN is rebuilt from aliases)
#   word, words                      an AWS vocabulary value (engine, class, status, version, type, device): checked, copied
#   bool, int, time                  checked, copied
WORD = re.compile(r"^(?!arn:)(?!.*\d{12})[A-Za-z0-9/][A-Za-z0-9._/:-]{0,63}$")  # AWS vocabulary: no ARN, no account ID
ARN = re.compile(r"^arn:(aws[a-z-]*):(rds|eks):([a-z0-9-]+):(\d{12}):(?:(db|cluster):([^:/]+)|cluster/([^/]+))$")
MEMBERS = [{"DBInstanceIdentifier": "db"}]
AURORA_BILLING = ("instanceCostIoOpt", "serverlessCostIoOpt", "storageCostIoOpt")
COST = ("annualCost",)  # the totalCost field of every finder that takes a cost; the API refuses any other
SPEC = {
    "RDSCleanupIdleClusters": {
        "resource": "arn", "total": COST, "billing": (), "dimension": ("DBInstanceIdentifier", "db"),
        "aws": {"rds": {
            "DBInstances": {"DBInstanceArn": "arn", "DBInstanceIdentifier": "db", "DBInstanceClass": "word", "Engine": "word", "EngineVersion": "word",
                            "DBInstanceStatus": "word", "DeletionProtection": "bool", "DBClusterIdentifier": "cluster", "InstanceCreateTime": "time"},
            "DBClusters": {"DBClusterArn": "arn", "DBClusterIdentifier": "cluster", "DeletionProtection": "bool", "DBClusterMembers": MEMBERS,
                           "ClusterCreateTime": "time"}}}},
    "RdsDisableCloudWatchLogExport": {
        "resource": "arn", "total": COST, "billing": (), "dimension": None,
        "aws": {"rds": {
            "DBInstances": {"DBInstanceArn": "arn", "DBInstanceIdentifier": "db", "DBInstanceClass": "word", "Engine": "word", "EngineVersion": "word",
                            "DBInstanceStatus": "word", "EnabledCloudwatchLogsExports": "words"},
            "DBClusters": {"DBClusterArn": "arn", "DBClusterIdentifier": "cluster", "EnabledCloudwatchLogsExports": "words"}}}},
    "EbsRetypeGp3ToSt1": {
        "resource": "volume", "total": COST, "billing": (), "dimension": ("VolumeId", "volume"),
        "aws": {"ec2": {
            "Volumes": {"VolumeId": "volume", "VolumeType": "word", "State": "word", "Size": "int", "MultiAttachEnabled": "bool", "CreateTime": "time",
                        "Iops": "int", "Throughput": "int", "Attachments": [{"Device": "word"}]}}}},
    "EksOptimizeEOLVersion": {
        "resource": "arn", "total": (), "billing": (), "dimension": None,  # no cost: the savings are measured against the extended-support charge
        "aws": {"eks": {"clusters": {"arn": "arn", "name": "eks", "version": "word", "createdAt": "time"}}}},
    "RdsRetypeAuroraStandard": {
        "resource": "cluster", "total": COST, "billing": AURORA_BILLING, "dimension": ("DBClusterIdentifier", "cluster"),
        "aws": {"rds": {
            "DBClusters": {"DBClusterIdentifier": "cluster", "DBClusterArn": "arn", "Engine": "word", "EngineVersion": "word", "DBClusterMembers": MEMBERS,
                           "StorageType": "word"},
            "DBInstances": {"DBInstanceIdentifier": "db", "DBClusterIdentifier": "cluster", "DBInstanceClass": "word", "DBInstanceArn": "arn",
                            "Engine": "word", "EngineVersion": "word", "DBInstanceStatus": "word"}}}},
}
AS_WORD = r"(?<![A-Za-z0-9-])(%s)(?![A-Za-z0-9-])"  # an alias inside a longer text (an issue, an error), where it stands as a word
GLOBAL_MEMBERS = {"GlobalClusterMembers": [{"DBClusterArn": "arn"}]}  # RdsRetypeAuroraStandard: the whole list, once per body
EBS_METRICS = ("VolumeReadOps", "VolumeWriteOps", "VolumeReadBytes", "VolumeWriteBytes")  # EbsRetypeGp3ToSt1: the finder adds reads and writes
SERIES = ("Namespace", "MetricName", "Stat", "Period", "StartTime", "EndTime")


class Aliases:
    """Real identifier -> alias, numbered per kind in order of first use. One table per run folder, kept in private/."""
    FORMS = {"account": "%012d", "db": "db-%d", "cluster": "cluster-%d", "eks": "eks-%d", "volume": "vol-%017d"}

    def __init__(self, table=None):
        self.table = table or {kind: {} for kind in self.FORMS}

    def of(self, kind, real):
        if not isinstance(real, str) or not real:
            raise Refused("%s identifier is not a string" % kind)
        known = self.table[kind]
        if real not in known:
            known[real] = self.FORMS[kind] % (len(known) + 1)
        return known[real]

    def arn(self, real):
        match = ARN.match(real) if isinstance(real, str) else None
        if not match:
            raise Refused("not an RDS or EKS ARN this script can rebuild")
        partition, service, region, account, rds_kind, rds_name, eks_name = match.groups()
        head = "arn:%s:%s:%s:%s:" % (partition, service, region, self.of("account", account))
        return head + ("cluster/" + self.of("eks", eks_name) if service == "eks" else "%s:%s" % (rds_kind, self.of(rds_kind, rds_name)))

    def pairs(self):
        return sorted(((alias, real) for kind in self.table for real, alias in self.table[kind].items()), key=lambda pair: -len(pair[0]))

    @classmethod
    def shape(cls):
        """Any alias of a form this class hands out, but an account's, where it stands as a word: `%d` is any number, `%017d` 17 digits."""
        forms = (re.sub(r"%0?(\d*)d", lambda match: r"\d{%s}" % match.group(1) if match.group(1) else r"\d+", form) for kind, form in cls.FORMS.items() if kind != "account")
        return re.compile(AS_WORD % "|".join(forms))


def value(kind, given, aliases, where):
    if kind == "arn":
        return aliases.arn(given)
    if kind in Aliases.FORMS:
        return aliases.of(kind, given)
    if kind == "word" and isinstance(given, str) and WORD.match(given):
        return given
    if kind == "words" and isinstance(given, list) and all(isinstance(one, str) and WORD.match(one) for one in given):
        return list(given)
    if kind == "bool" and isinstance(given, bool):
        return given
    if kind == "int" and isinstance(given, int) and not isinstance(given, bool):
        return given
    if kind == "time":
        return parse_time(given).isoformat().replace("+00:00", "Z")
    raise Refused("%s is not a %s" % (where, kind))


def record(allowed, given, aliases, where):
    """The allowlisted part of one AWS record. A field AWS left out stays out: absent is not the same as empty or zero."""
    if not isinstance(given, dict):
        raise Refused("%s is not an object" % where)
    out = {}
    for field, kind in allowed.items():
        if given.get(field) is None:
            continue
        here = "%s.%s" % (where, field)
        out[field] = [record(kind[0], one, aliases, here) for one in given[field]] if isinstance(kind, list) else value(kind, given[field], aliases, here)
    return out


def cost_figure(given, where):
    """A cost as the API takes it: a finite number from 0 to 1e9. Anything else is unknown, and unknown is not sent: one figure
    the API does not take would make it refuse the whole body."""
    if isinstance(given, bool) or not isinstance(given, (int, float)) or not math.isfinite(given) or not 0 <= given <= 1e9:
        raise Unknown("%s is not a cost the API takes" % where)
    return given


def redact_unit(finder, unit, cost, aliases):
    """One resource as it is sent: {"resource", "aws", "metrics", "points"}. `unit` holds the real identifiers and full AWS records."""
    spec = SPEC[finder]
    resource = {"resourceId": value(spec["resource"], unit["id"], aliases, "resourceId"),
                "totalCost": {key: cost_figure((cost.get("totalCost") or {}).get(key), key) for key in spec["total"]},
                "additionalBilling": {key: cost_figure((cost.get("additionalBilling") or {}).get(key), key) for key in spec["billing"]}}
    aws = {service: {field: [record(allowed, one, aliases, "%s.%s" % (service, field)) for one in unit["aws"].get(service, {}).get(field, [])]
                     for field, allowed in fields.items()} for service, fields in spec["aws"].items()}
    metrics = []
    for one in unit["series"]:
        name, kind = spec["dimension"]
        dims = one["Dimensions"]
        if len(dims) != 1 or dims[0]["Name"] != name:
            raise Refused("a series has other dimensions than [%s]" % name)
        if len(one["Timestamps"]) != len(one["Values"]) or not all(isinstance(point, (int, float)) and not isinstance(point, bool) and math.isfinite(point)
                                                                    for point in one["Values"]):
            raise Refused("a series has a value that is not a number")
        series = {key: value("time" if key.endswith("Time") else "int" if key == "Period" else "word", one[key], aliases, key) for key in SERIES}
        series.update(Dimensions=[{"Name": name, "Value": aliases.of(kind, dims[0]["Value"])}],
                      Timestamps=[iso(parse_time(stamp)) for stamp in one["Timestamps"]], Values=list(one["Values"]))
        metrics.append(series)
    return {"resource": resource, "aws": aws, "metrics": metrics, "points": sum(len(one["Values"]) for one in metrics)}


def body_of(finder, observed, account, region, units, global_clusters, aliases):
    """The request body of one call, from redacted units."""
    body = {"observedAt": iso(observed), "accountId": aliases.of("account", account), "region": value("word", region, aliases, "region"),
            "resources": [unit["resource"] for unit in units], "aws": {}}
    for unit in units:
        for service, fields in unit["aws"].items():
            for field, records in fields.items():
                body["aws"].setdefault(service, {}).setdefault(field, []).extend(records)
    if finder == "RdsRetypeAuroraStandard":  # the finder needs to know which clusters are in a global database: every member's ARN, with its real partition and Region
        body["aws"]["rds"]["GlobalClusters"] = [record(GLOBAL_MEMBERS, one, aliases, "rds.GlobalClusters") for one in global_clusters]
    if finder == "EksOptimizeEOLVersion":  # the API needs the keys; tags and upgrade insights stay on this machine
        clusters = body["aws"]["eks"]["clusters"]
        body["aws"]["eks"].update(tags={one["arn"]: {} for one in clusters}, insights={one["name"]: [] for one in clusters},
                                  insightDetails={one["name"]: {} for one in clusters})
    if SPEC[finder]["dimension"]:
        body["metrics"] = [series for unit in units for series in unit["metrics"]]
    return body


def restorer(aliases):
    """A function that gives CloudFix's answer with the real identifiers back. A string that is an alias is replaced whole; inside a
    longer text (an issue, an error) an alias is replaced where it stands as a word."""
    exact = dict(aliases.pairs())
    pattern = re.compile(AS_WORD % "|".join(map(re.escape, exact))) if exact else None

    def text(given):
        return exact[given] if given in exact else pattern.sub(lambda match: exact[match.group(1)], given) if pattern else given

    def walk(node):
        if isinstance(node, dict):
            return {text(key): walk(item) for key, item in node.items()}
        if isinstance(node, list):
            return [walk(item) for item in node]
        return text(node) if isinstance(node, str) else node
    return walk


# --- part 2: AWS reads -----------------------------------------------------------------------------------------------
class AwsError(Exception):
    def __init__(self, code, message):
        super().__init__("%s: %s" % (code, message))
        self.code = code


class Aws:
    """The AWS CLI, one call at a time. Every answer is saved under private/evidence."""

    def __init__(self, region, profile, evidence):
        self.region, self.profile, self.evidence, self.count = region, profile, evidence, 0

    def call(self, service, operation, given=None, paginate=True):
        if (service, operation) not in CALLS:
            raise Stop("not an allowed AWS call: %s %s" % (service, operation))
        region = ANSWERS_IN.get(service, self.region)
        command = ["aws", service, operation, "--output", "json", "--no-cli-pager", "--region", region]
        command += ["--profile", self.profile] if self.profile else []
        command += [] if paginate else ["--no-paginate"]
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:  # a file: a long input passes the argument limit
            json.dump(given or {}, handle)
        try:
            done = RUN(command + ["--cli-input-json", "file://" + handle.name], capture_output=True, text=True, timeout=900)
        except OSError as error:
            raise Stop("the AWS CLI v2 cannot be run (%s): install it, or put it on PATH" % error.strerror)
        except subprocess.TimeoutExpired:
            raise AwsError("CLITimeout", "%s %s did not answer in 900 seconds" % (service, operation))
        finally:
            os.unlink(handle.name)
        self.count += 1
        saved = {"service": service, "operation": operation, "region": region, "input": given or {}}
        path = self.evidence / ("%05d-%s-%s.json" % (self.count, service, operation))
        if done.returncode:
            found = re.search(r"An error occurred \((\w+)\)[^:]*: (.*)", done.stderr or "", re.S)
            error = AwsError(found.group(1) if found else "CLIError", (found.group(2) if found else done.stderr or "").strip()[:300])
            path.write_text(json.dumps(dict(saved, error=str(error))))
            raise error
        try:
            answer = json.loads(done.stdout or "{}")
        except ValueError:
            raise AwsError("CLIError", "the AWS CLI answer is not JSON")
        path.write_text(json.dumps(dict(saved, output=answer)))
        return answer


class Account:
    """What one account and Region hold for the finders: real identifiers and full records, private to this machine."""

    def __init__(self, aws, now):
        self.aws, self.now = aws, now
        self.midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        self.account = aws.call("sts", "get-caller-identity")["Account"]
        self.cache, self.prices = {}, {}

    def read(self, service, operation, field):
        if (service, operation) not in self.cache:
            self.cache[service, operation] = self.aws.call(service, operation)[field]
        return self.cache[service, operation]

    def series(self, namespace, dimension, name, metric, stat, period, start, end, unit=None):
        """One series as GetMetricData returned it, every page. A partial or failed answer raises: a gap is not a zero."""
        query = {"Id": "m", "ReturnData": True, "MetricStat": {"Metric": {"Namespace": namespace, "MetricName": metric, "Dimensions": [{"Name": dimension, "Value": name}]},
                                                                "Period": period, "Stat": stat}}
        if unit:
            query["MetricStat"]["Unit"] = unit
        given, stamps, values, seen = {"MetricDataQueries": [query], "StartTime": iso(start), "EndTime": iso(end), "ScanBy": "TimestampAscending"}, [], [], set()
        while True:
            page = self.aws.call("cloudwatch", "get-metric-data", given, paginate=False)
            results, token = page.get("MetricDataResults") or [], page.get("NextToken")
            if page.get("Messages") or len(results) != 1 or results[0].get("Messages") or results[0].get("StatusCode") not in (("Complete", "PartialData") if token else ("Complete",)):
                raise AwsError("IncompleteMetricData", "CloudWatch did not return the whole %s series" % metric)
            stamps.extend(results[0]["Timestamps"])
            values.extend(results[0]["Values"])
            if not token:
                break
            if token in seen:
                raise AwsError("IncompleteMetricData", "CloudWatch repeated a page token")
            seen.add(token)
            given = dict(given, NextToken=token)
        return {"Namespace": namespace, "MetricName": metric, "Dimensions": [{"Name": dimension, "Value": name}], "Stat": stat, "Period": period,
                "StartTime": iso(start), "EndTime": iso(end), "Timestamps": stamps, "Values": values}

    def members(self, cluster):
        names = {member["DBInstanceIdentifier"] for member in cluster.get("DBClusterMembers", [])}
        return [one for one in self.read("rds", "describe-db-instances", "DBInstances") if one["DBInstanceIdentifier"] in names]

    def candidates(self, finder):
        """The resources the finder's skill sends: {"id", "aws", "plan"}. `plan` lists the series to read later, for a resource with a cost;
        "keys", when present, the names a costs file may use for it (else its id). A resource outside the check comes as {"id", "out": why},
        with "show" when the report must name it."""
        name = lambda one: one.get("DBClusterArn") or one["DBInstanceArn"]
        other = lambda one: (one.get("Engine") in ("docdb", "neptune") and {"id": name(one), "out": "DocumentDB or Neptune (other products)"}
                             or str(one.get("Engine", "")).startswith("custom-") and {"id": name(one), "out": "RDS Custom (its engine version is a name the customer chose)"})
        month, week, quarter = self.midnight - 31 * DAY, self.midnight - 7 * DAY, self.midnight - 90 * DAY
        idle = lambda one, member: [("AWS/RDS", "DBInstanceIdentifier", one["DBInstanceIdentifier"], metric, "Maximum", 300, start, self.now, None) for metric, start in
                                    [("DatabaseConnections", month)] + ([("NetworkThroughput", week)] if member else [("ReadIOPS", week), ("WriteIOPS", week)])
                                    + ([("ServerlessDatabaseCapacity", month)] if member and one.get("DBInstanceClass") == "db.serverless" else [])]
        if finder == "RDSCleanupIdleClusters":  # every cluster, and every instance in no cluster
            for one in self.read("rds", "describe-db-clusters", "DBClusters"):
                if other(one):
                    yield other(one)
                    continue
                members = self.members(one)
                yield {"id": one["DBClusterArn"], "aws": {"rds": {"DBClusters": [one], "DBInstances": members}},
                       "plan": [query for member in members for query in idle(member, True)]}
            for one in self.read("rds", "describe-db-instances", "DBInstances"):
                if not one.get("DBClusterIdentifier"):
                    yield other(one) or {"id": one["DBInstanceArn"], "aws": {"rds": {"DBInstances": [one]}}, "plan": idle(one, False)}
        elif finder == "RdsDisableCloudWatchLogExport":  # each cluster and each instance on its own: a member can export logs when its cluster does not
            for one in self.read("rds", "describe-db-clusters", "DBClusters") + self.read("rds", "describe-db-instances", "DBInstances"):
                arn = name(one)
                if other(one) or not one.get("EnabledCloudwatchLogsExports"):
                    yield other(one) or {"id": arn, "out": "with no log export to CloudWatch Logs"}
                else:
                    yield {"id": arn, "aws": {"rds": {"DBClusters" if "DBClusterArn" in one else "DBInstances": [one]}}, "plan": []}
        elif finder == "EbsRetypeGp3ToSt1":
            for one in self.aws.call("ec2", "describe-volumes", {"Filters": [{"Name": "volume-type", "Values": ["gp3"]}]})["Volumes"]:
                if not one.get("Attachments"):  # the finder reads an attached volume's workload
                    yield {"id": one["VolumeId"], "out": "detached (use the `co-ebs-unattached` skill for them)", "show": True}
                    continue
                born = parse_time(one["CreateTime"]).replace(hour=0, minute=0, second=0, microsecond=0)
                fine, coarse, split = max(self.midnight - 15 * DAY, born), max(self.midnight - 30 * DAY, born), self.midnight - 15 * DAY
                plan = [("AWS/EBS", "VolumeId", one["VolumeId"], name, "Sum", 60, fine, self.midnight, None) for name in EBS_METRICS if fine < self.midnight]
                plan += [("AWS/EBS", "VolumeId", one["VolumeId"], name, "Sum", 300, coarse, split, None) for name in EBS_METRICS if coarse < split]
                yield {"id": one["VolumeId"], "aws": {"ec2": {"Volumes": [one]}}, "plan": plan}
        elif finder == "EksOptimizeEOLVersion":
            for name in self.aws.call("eks", "list-clusters")["clusters"]:
                try:
                    one = self.aws.call("eks", "describe-cluster", {"name": name})["cluster"]
                except AwsError as error:  # one cluster this caller cannot read: the others still go
                    yield {"id": name, "error": str(error)}
                    continue
                yield {"id": one["arn"], "aws": {"eks": {"clusters": [one]}}, "plan": []}
        elif finder == "RdsRetypeAuroraStandard":  # Aurora clusters, named by DBClusterIdentifier; a costs file may also name one by its ARN
            for one in self.read("rds", "describe-db-clusters", "DBClusters"):
                if str(one.get("Engine", "")).startswith("aurora"):
                    yield {"id": one["DBClusterIdentifier"], "keys": [one["DBClusterIdentifier"], one.get("DBClusterArn")],
                           "aws": {"rds": {"DBClusters": [one], "DBInstances": self.members(one)}},
                           "plan": [("AWS/RDS", "DBClusterIdentifier", one["DBClusterIdentifier"], name, "Sum", 86400, quarter, self.now, "Count")
                                    for name in ("VolumeReadIOPs", "VolumeWriteIOPs")]}


def usage_gap(volume, series, midnight):
    """(missing, needed): the full UTC days a gp3 volume's series read (days 1 to 14 before `midnight` at 60 seconds, days 16 to 30
    at 300 seconds, each after the creation day), and how many of them lack a datapoint, in the series of that period, of one or
    more of the four metrics. The finder reads a metric without data as no load, so a day with read data only would pass for a
    day without writes: the volume gets no verdict. Day 15 is exempt: CloudWatch keeps 60-second data for 15 days, so its first
    hours are in no series."""
    born = parse_time(volume["CreateTime"]).replace(hour=0, minute=0, second=0, microsecond=0)
    need = [(period, midnight - back * DAY) for period, backs in ((60, range(1, 15)), (300, range(16, 31))) for back in backs if midnight - back * DAY > born]
    have = {(period, name): {parse_time(stamp).date() for one in series if one["Period"] == period and one["MetricName"] == name for stamp in one["Timestamps"]}
            for period in (60, 300) for name in EBS_METRICS}
    return len([day for period, day in need if not all(day.date() in have[period, name] for name in EBS_METRICS)]), len(need)


# --- part 3: cost figures --------------------------------------------------------------------------------------------
# At AWS list prices: each figure follows its finder's recipe in references/request.md. An entry of the costs file always wins. Without one, the
# script works out the cost itself for the finders of PRICES; for the others it is unknown. A finder whose SPEC has no "total"
# (EksOptimizeEOLVersion) sends no cost and reads none.
def file_costs(path):
    """A costs file: {finderId: {resourceId: {"totalCost": {...}, "additionalBilling": {...}}}}, or {"rows": [{finderId, resourceId, totalCost,
    additionalBilling}]}. The same shape as private/costs.json of a run. A resource it does not hold is priced by the script when its finder is in
    PRICES; else its cost is unknown."""
    try:
        given = json.loads(Path(path).read_text())
        if "rows" in given:
            beside = sorted(key for key, value in given.items() if key != "rows" and isinstance(value, (dict, list)))
            if beside:  # their figures would be dropped unseen: none used, and no key named as unmatched
                raise Stop("the --costs file has keys beside \"rows\" that can hold figures: %s: give every figure as a row, or none" % ticked(beside))
            out = {}
            for row in given["rows"]:
                if not isinstance(row["finderId"], str) or not isinstance(row["resourceId"], str):
                    raise Stop("the --costs file has a row whose finderId or resourceId is not text: %s, %s" % (json.dumps(row["finderId"]), json.dumps(row["resourceId"])))
                if row["resourceId"] in out.get(row["finderId"], {}):  # one figure per resource: a later row must not replace an earlier one unseen
                    raise Stop("the --costs file has more than one row for %s `%s`: give one figure per resource" % (row["finderId"], row["resourceId"]))
                out.setdefault(row["finderId"], {})[row["resourceId"]] = {"totalCost": row["totalCost"], "additionalBilling": row.get("additionalBilling") or {}}
            return out
        return {finder: dict(resources) for finder, resources in given.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise Stop("the --costs file cannot be read: %s" % error)


def cost_of(entry, absent):
    """A costs file's entry as the cost of one resource. Unknown when there is none (`absent`: why), when it is an {"unknown": why} entry,
    when it is not {totalCost, additionalBilling}, or when it holds a field of the billed costs that versions before 0.3.0 wrote beside
    annualCost: its annualCost is then a billed cost, not a list price."""
    if entry is None:
        raise Unknown(absent)
    if isinstance(entry, dict) and "unknown" in entry:
        raise Unknown(entry["unknown"])
    if not isinstance(entry, dict) or not isinstance(entry.get("totalCost"), dict) or not isinstance(entry.get("additionalBilling") or {}, dict):
        raise Unknown("its entry in the costs file is not {totalCost, additionalBilling}")
    billing = entry.get("additionalBilling") or {}
    retired = [key for key, holder in (("costSource", entry), ("publicAnnualCost", entry["totalCost"]), ("discountRatio", billing),
                                       ("ioOptimizedWindowDays", billing)) if key in holder]
    if retired:
        raise Unknown("its entry in the costs file holds %s, a billed-cost field of a version before 0.3.0: price it again at AWS list prices"
                      % ", ".join(retired))
    return entry


def gp3_storage(account, one, usd):
    """(arithmetic, annual cost) of one gp3 volume at `usd` per GB-month."""
    volume, region = one["aws"]["ec2"]["Volumes"][0], account.aws.region
    zone, outpost, standby = volume.get("AvailabilityZone"), volume.get("OutpostArn"), volume.get("MultiAvailabilityZoneConfiguration")
    if outpost or standby or not re.fullmatch(re.escape(region) + "[a-z]", zone or ""):  # AWS prices each of these apart from the Region's single-AZ volumes
        raise Unknown("the gp3 storage price covers single-AZ volumes in the Availability Zones of %s; this volume is in %s%s%s"
                      % (region, zone or "an unreported zone", ", on an Outpost" if outpost else "", ", with a Multi-AZ standby" if standby else ""))
    return {"formula": "size_gib x usd x 12", "size_gib": volume["Size"]}, volume["Size"] * usd * 12


def log_ingestion(account, one, usd):
    """(arithmetic, annual cost) of the log exports of one database at `usd` per GB ingested."""
    (database,), = one["aws"]["rds"].values()  # one record, under DBClusters or DBInstances
    where = "cluster/%s" % database["DBClusterIdentifier"] if "DBClusterArn" in database else "instance/%s" % database["DBInstanceIdentifier"]
    ingested = {}
    for log in database["EnabledCloudwatchLogsExports"]:
        group = "/aws/rds/%s/%s" % (where, log)
        try:  # 30 full UTC days, up to a day before the observation day. No datapoint: nothing was ingested. A failed or partial read raises.
            ingested[group] = sum(account.series("AWS/Logs", "LogGroupName", group, "IncomingBytes", "Sum", 86400, account.midnight - 31 * DAY, account.midnight - DAY)["Values"])
        except (AwsError, KeyError, TypeError) as error:
            raise Unknown("the ingested bytes of `%s` could not be read: %s" % (group, error))
    work = {"formula": "sum of bytes / 1073741824 x usd x 365 / 30", "bytes": ingested}
    return work, sum(ingested.values()) / GIB * usd * 365 / 30


# The one list price each needs: the GetProducts filters beside the Region, and the `usagetype` that picks one of the products they return.
# "work" is the finder's recipe: it works out the cost of one resource from that price.
PRICES = {
    "EbsRetypeGp3ToSt1": {"name": "gp3 storage", "service": "AmazonEC2", "filters": {"productFamily": "Storage", "volumeApiName": "gp3"},
                          "usagetype": r"VolumeUsage\.gp3", "unit": "GB-Mo", "work": gp3_storage},  # not VolumeUsage.MULTI_AZ_1.gp3, at twice the price
    "RdsDisableCloudWatchLogExport": {"name": "log ingestion", "service": "AmazonCloudWatch", "filters": {"operation": "PutLogEvents"},
                                      "usagetype": r"-DataProcessing-Bytes$", "unit": "GB", "work": log_ingestion},  # not us-east-1's older DataProcessing-Bytes, nor another log class
}


def read_price(aws, rule):
    """One rule of PRICES as {"usd", "unit", "sku", "usagetype"}, in the run's Region. Unknown unless exactly one product matches and it has one
    flat On-Demand price above 0: a price that is missing or ambiguous is not a price of 0."""
    what = "the %s price of %s" % (rule["name"], aws.region)
    filters = [{"Type": "TERM_MATCH", "Field": field, "Value": wanted} for field, wanted in dict(rule["filters"], regionCode=aws.region).items()]
    try:
        listed = map(json.loads, aws.call("pricing", "get-products", {"ServiceCode": rule["service"], "Filters": filters})["PriceList"])
        found = [one for one in listed if re.search(rule["usagetype"], one["product"]["attributes"].get("usagetype", ""))]
        if len(found) != 1:
            raise Unknown("%s is not known: %d products of the price list match" % (what, len(found)))
        product, terms = found[0]["product"], found[0]["terms"]
        rates = [rate for term in terms["OnDemand"].values() for rate in term["priceDimensions"].values()]
        usd = [float(rate["pricePerUnit"]["USD"]) for rate in rates if (rate["unit"], rate["beginRange"], rate["endRange"]) == (rule["unit"], "0", "Inf")]
        price = {"unit": rule["unit"], "sku": product["sku"], "usagetype": product["attributes"]["usagetype"]}
    except AwsError as error:
        raise Unknown("%s could not be read: %s" % (what, error))
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise Unknown("%s could not be read: the answer has another form (%s: %s)" % (what, type(error).__name__, error))
    if len(rates) != 1 or not usd or not 0 < usd[0] < math.inf:
        raise Unknown("%s is not one flat price in USD per %s" % (what, rule["unit"]))
    return dict(price, usd=usd[0])


def list_price(account, finder):
    """The finder's price, read once per run: a price that could not be established is not asked for again for the next resource."""
    if finder not in account.prices:
        try:
            account.prices[finder] = read_price(account.aws, PRICES[finder])
        except Unknown as error:
            account.prices[finder] = str(error)
    price = account.prices[finder]
    if isinstance(price, str):  # why it is unknown
        raise Unknown(price)
    return price


def worked_out(account, finder, one):
    """The annual cost of one resource at AWS list prices, with its arithmetic: {"formula", its inputs, the price, "annualCost"}. It stays in private/."""
    price = list_price(account, finder)
    work, annual = PRICES[finder]["work"](account, one, price["usd"])
    return dict(work, **price, annualCost=round(annual, 2))


# --- part 4: commands ------------------------------------------------------------------------------------------------
def short(node):
    """A body for reading: a long list of points is cut to its first 3 and its length. The complete body is the file."""
    if isinstance(node, dict):
        return {key: short(item) for key, item in node.items()}
    if isinstance(node, list):
        cut = len(node) > 3 and not isinstance(node[0], (dict, list))
        return [short(item) for item in (node[:3] if cut else node)] + (["... %d more" % (len(node) - 3)] if cut else [])
    return node


def ticked(names, separator=", "):
    return separator.join("`%s`" % name for name in names)


def cmd_collect(args):
    out = Path(args.out)
    private, outbound = out / "private", out / "outbound"
    own = ("private", "outbound", "answers", "openapi.json", "preview.md", "manifest.json", "approved.json")
    if out.exists() and [path.name for path in out.iterdir() if path.name not in own and not re.fullmatch(r"response-.*\.json", path.name)]:
        raise Stop("--out must be a new or empty folder, or the folder of an earlier collect")
    for folder in (private / "evidence", outbound):
        folder.mkdir(parents=True, exist_ok=True)
    for folder in (out, private):  # owner only (0o700 on a directory): the run folder holds the account's real identifiers
        os.chmod(folder, 0o700)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
    # new bodies need a new yes, and the answers to the old bodies are not answers to the new ones
    for stale in list(outbound.glob("*")) + list((out / "answers").glob("*")) + list(out.glob("response-*.json")) + list(private.glob("*.reached")) + [out / "approved.json", out / "manifest.json", out / "preview.md", private / "cost-arithmetic.json"]:
        if stale.is_file():
            stale.unlink()
    aliases = Aliases(saved(private, "aliases.json"))
    now = dt.datetime.now(UTC).replace(microsecond=0)
    account = Account(Aws(args.region, args.profile, private / "evidence"), now)
    given = file_costs(args.costs) if args.costs else {}
    kept, worked, hashes, sent, skipped, lines, outside = {}, {}, {}, 0, [], [], {}
    # the file's keys that no resource of their own check has: a key in another form or case, or a misspelled check, matches nothing and must be named
    unknown, elsewhere, unmatched = sorted(set(given) - set(SPEC)), sorted(set(given) & set(SPEC) - set(args.finder)), {}
    costless = ["%s takes no cost, so its %d key%s not looked at" % (finder, len(given[finder]), " is" if len(given[finder]) == 1 else "s are")
                for finder in SPEC if finder in args.finder and not SPEC[finder]["total"] and given.get(finder)]
    world = []  # the global databases that the Aurora bodies hold: the account's whole list, the same in each body
    for finder in args.finder:
        found, claimed = [], set()
        for one in account.candidates(finder):
            one["keys"] = [key for key in one.get("keys", [one["id"]]) if key]
            claimed.update(one["keys"])  # a resource not assessed or left out still has its key
            if "error" in one:
                skipped.append((finder, one["id"], "not sent: %s" % one["error"]))
            elif "out" in one:
                outside.setdefault((finder, one["out"], one.get("show")), []).append(one["id"])
            else:
                found.append(one)
        globals_ = account.read("rds", "describe-global-clusters", "GlobalClusters") if finder == "RdsRetypeAuroraStandard" and found else []
        ready, kept[finder], figures = [], {}, given.get(finder, {}) if SPEC[finder]["total"] else {}
        unmatched[finder] = sorted(set(figures) - claimed)
        for one in found:
            listed = any(key in figures for key in one["keys"])  # an entry of null is an entry too: it holds no figure, and the script does not price it instead
            entries = [entry for entry in map(figures.get, one["keys"]) if entry is not None]
            if any(entry != entries[0] for entry in entries):
                raise Stop("the --costs file gives %s `%s` different figures under its identifier and its ARN: give one" % (finder, one["id"]))
            entry = entries[0] if entries else None
            if listed:
                kept[finder][one["id"]] = entry  # as the costs file gave it, not this run's reasons
            if not args.costs:
                absent = "no costs file was given"
            else:  # names only what was looked up: the figure may be in the file under another check or key
                absent = "the costs file has no figure under `%s` and %s" % (finder, ticked(one["keys"], " or "))
                if unmatched[finder] or unknown:  # a stray key may be meant for it
                    absent += ", and it holds keys that matched no resource: see \"%s\"" % UNMATCHED
            try:
                if not SPEC[finder]["total"]:
                    cost = {}
                elif not listed and finder in PRICES:
                    try:
                        figure = worked_out(account, finder, one)
                    except Unknown as error:
                        raise Unknown("%s; %s" % (error, absent) if unmatched[finder] or unknown else error)
                    worked.setdefault(finder, {})[one["id"]] = figure
                    cost = {"totalCost": {"annualCost": figure["annualCost"]}}
                else:
                    cost = cost_of(entry, absent)
                # the API reads the Aurora figures as covering the last 90 days: a younger cluster has not been I/O-Optimized for all of them
                if finder == "RdsRetypeAuroraStandard" and parse_time(one["aws"]["rds"]["DBClusters"][0]["ClusterCreateTime"]) >= account.midnight - 91 * DAY:
                    raise Unknown("not I/O-Optimized for all of the last 90 days: the cluster was created 91 days ago or less")
                one["series"] = [account.series(*query) for query in one["plan"]]
                missing, needed = usage_gap(one["aws"]["ec2"]["Volumes"][0], one["series"], account.midnight) if finder == "EbsRetypeGp3ToSt1" else (0, 0)
                if missing:
                    raise Gap("CloudWatch does not have all four usage metrics on %d of the %d full UTC days it reads, so a workload peak cannot be excluded"
                              % (missing, needed))
                unit = redact_unit(finder, one, cost, aliases)
                unit["bytes"] = len(dumps(unit))
                if unit["points"] > BUDGET or unit["bytes"] > BODY_LIMIT:
                    raise Refused("it alone passes the API's limits (%d datapoints, %d bytes)" % (unit["points"], unit["bytes"]))
                ready.append(unit)
            except Unknown as error:
                skipped.append((finder, one["id"], "not assessed: no cost (%s)" % error))
            except Gap as error:
                skipped.append((finder, one["id"], "not assessed: %s" % error))
            except (Refused, AwsError, KeyError, TypeError) as error:
                skipped.append((finder, one["id"], "not sent: %s" % (error if isinstance(error, (Refused, AwsError)) else "its AWS record lacks %s" % error)))
        calls, current = [], []
        for unit in ready:  # at most 10 resources, 120,000 datapoints and the body limit per call, in order
            if current and (len(current) == CAP or sum(one["points"] for one in current) + unit["points"] > BUDGET or sum(one["bytes"] for one in current) + unit["bytes"] > BODY_LIMIT):
                calls, current = calls + [current], []
            current.append(unit)
        for number, call in enumerate(calls + ([current] if current else []), 1):
            body = body_of(finder, now, account.account, args.region, call, globals_, aliases)
            world = body["aws"].get("rds", {}).get("GlobalClusters", world)
            data, name = dumps(body).encode(), "request-%s-%d.json" % (finder, number)
            (outbound / name).write_bytes(data)
            hashes[name] = sha(data)
            sent += len(call)
            lines += ["## `outbound/%s`" % name, "", "To `POST %s%s`: %d resources, %d datapoints, %d bytes, SHA-256 `%s`"
                      % (args.api, ROUTE % finder, len(call), sum(one["points"] for one in call), len(data), hashes[name]), "", "```json", json.dumps(short(body), indent=1), "```", ""]
    if dt.datetime.now(UTC).date() != now.date():
        raise Stop("the collection crossed UTC midnight: the API takes only data of its own UTC day. Run collect again.")
    (private / "aliases.json").write_text(json.dumps(aliases.table, indent=1))
    (private / "costs.json").write_text(json.dumps(kept, indent=1))  # a costs file for a later run
    sources = ["the costs file `%s`" % args.costs] if args.costs else []
    if worked:
        (private / "cost-arithmetic.json").write_text(json.dumps(worked, indent=1))
        sources.append("AWS list prices that the script looked up for each %s resource%s (`private/cost-arithmetic.json`)"
                       % (ticked(worked, " and "), " without an entry in it" if args.costs else ""))
    (private / "labels.md").write_text("# Alias -> your resource (this file stays on this machine)\n\n" + "\n".join("- `%s` = `%s`" % pair for pair in aliases.pairs()) + "\n")
    priced = ticked([finder for finder in worked if unmatched[finder] or unknown], " and ")
    shown = {"api": args.api, "sha256": dict(sorted(hashes.items()))}  # the bodies now in outbound/: collect removed every earlier one
    shown["preview"] = preview_id(args.api, shown["sha256"])
    regions = sorted({member["DBClusterArn"].split(":")[3] for one in world for member in one.get("GlobalClusterMembers", [])})
    head = ["# What will be sent to CloudFix", "", "Preview `%s`. Destination: `%s`." % (shown["preview"], args.api),
            "A yes is for this preview only: its ID stands for this destination and the exact bytes of each body below.", "",
            "Nothing has been sent. Each body below is a file under `outbound/`, which holds the exact bytes that a send would post.",
            "Below, a list of more than 3 values is cut to its first 3 and a count.",
            "They hold no account ID, resource ID, name, endpoint, tag or free text of yours: each identifier is an alias such as `db-1`, `cluster-1`, `eks-1` or "
            "`vol-00000000000000001`, and an ARN is rebuilt from aliases.",
            "The Region, configuration values, creation times, metric series and cost figures are real."] + (
           ["Each `RdsRetypeAuroraStandard` body also holds the account's whole list of Aurora global databases (%d), not only those of this check: "
            "the ARN of each member cluster, rebuilt from aliases but with its real partition and Region. The Regions they name: %s." % (len(world), ", ".join(regions))]
           if regions else []) + [
            "`private/` holds the AWS answers, the cost figures and the alias table (`private/labels.md`); it never leaves this machine.",
            "", "Cost figures come from: %s." % (" and ".join(sources) or "none"), ""]
    tail = ["## Not sent", ""] + (["- %s `%s`: %s" % one for one in skipped] or ["- nothing"]) + ["", "## Left out of this check", ""] + (
        ["- %s: %d %s%s" % (finder, len(ids), why, ": " + ticked(ids) if show else "") for (finder, why, show), ids in outside.items()] or ["- nothing"])
    misspelled = ["`%s`: no such check" % finder for finder in unknown]
    named = misspelled + ["%s `%s`" % (finder, key) for finder, keys in unmatched.items() for key in keys]
    if args.costs:
        tail += ["", "## " + UNMATCHED, "", "The figures under these keys are not used. \"No such check\" marks a misspelled check ID: correct that ID; the keys under it were not "
                 "compared with any resource. Keys marked \"not looked at\" were not compared either. Every other key was compared, and no resource of its check "
                 "has it: it is for a resource this check does not assess, or it is not in the form and case that the check's `resourceId` description "
                 "names. A key meant for a resource under \"Not sent\" must be renamed to a form that its line names."
                 + (" A resource of %s that no key names was priced by the script instead: rename a key that is meant for it, too." % priced if priced else ""), ""]
        tail += ["- " + line for line in misspelled] + ["- %s: %d key%s: %s" % (finder, len(keys), "s"[len(keys) == 1:], ticked(keys))
                                                        for finder, keys in unmatched.items() if keys] + ["- " + line for line in costless] or ["- none"]
        tail += ["- for checks not in this run, not looked at: %s" % ticked(elsewhere)] if elsewhere else []
    if "EbsRetypeGp3ToSt1" in args.finder:  # true of every gp3 verdict of this run
        tail += ["", "## Caveat for each gp3 recommendation", "", "No verdict covers %s from 00:00 to %s UTC: CloudWatch keeps 60-second data for 15 days."
                 % ((account.midnight - 15 * DAY).strftime("%Y-%m-%d"), now.strftime("%H:%M"))]
    (out / "preview.md").write_text("\n".join(head + lines + tail) + "\n")
    (out / "manifest.json").write_text(json.dumps(shown, indent=1))
    print("%d resources in %d bodies under %s; %d not sent; %d left out of the check; %d costs-file keys matched no resource%s%s; nothing has been sent. "
          "Show %s (preview %s) and ask before any send."
          % (sent, len(shown["sha256"]), outbound, len(skipped), sum(map(len, outside.values())), len(named),
             " (%s%s)" % ("; ".join(named[:SHOWN]), "; +%d more, see preview.md" % (len(named) - SHOWN) if len(named) > SHOWN else "") if named else "",
             "".join("; " + line for line in costless),
             out / "preview.md", shown["preview"]))
    return 2 if skipped else 0


def saved(out, name, default=None):
    """A JSON file of the run folder, or `default` when it is not there. approved.json is what the user said yes to: {"api", "preview",
    "sha256": {body: hash}}."""
    path = Path(out) / name
    return json.loads(path.read_text()) if path.exists() else default


def cmd_approve(args):
    out = Path(args.out)
    shown = saved(out, "manifest.json")
    if shown and not shown["sha256"] and not list((out / "outbound").glob("*")):
        raise Stop("NOT APPROVED: collect prepared no body, so there is nothing to send. preview.md says why.")
    # the yes was for one preview: the same destination and the same bytes, or it is not a yes to what is here now
    bodies = bodies_in(out)
    if not shown or args.preview != preview_id(shown["api"], bodies):
        raise Stop("NOT APPROVED: the preview changed. `%s` is not the preview that is in the run folder now. Show the user the new preview.md and ask again." % args.preview)
    (out / "approved.json").write_text(json.dumps({"approved_at": iso(dt.datetime.now(UTC)), "api": shown["api"], "preview": args.preview, "sha256": bodies}, indent=1))
    print("approved: preview %s, %d bodies to %s" % (args.preview, len(bodies), shown["api"]))
    return 0


def answer_of(out, name):
    return Path(out) / "answers" / name.replace("request-", "response-", 1)


def reached_of(out, name):
    """A marker that an earlier send of this body may have reached CloudFix: collect removes it with the body."""
    return Path(out) / "private" / (name + ".reached")


def cmd_check(args):
    path, yes = Path(args.file), saved(args.out, "approved.json", {})
    in_outbound = path.resolve().parent == (Path(args.out) / "outbound").resolve()
    if in_outbound and re.fullmatch(r"request-[A-Za-z0-9]+-\d+\.json", path.name):  # only a body of this run has an earlier answer: no other file is removed
        answer = answer_of(args.out, path.name)
        status = answer.with_suffix(".status")
        if status.is_file() and not nothing_sent(status.read_text().strip()):  # the send writes its status file before curl starts, so an earlier send of this body may have reached CloudFix
            reached_of(args.out, path.name).touch()  # restore must not say that nothing of this body left the machine
        for earlier in (answer, status, answer.with_suffix(".headers"), Path(args.out) / answer.name):
            if earlier.is_file():
                earlier.unlink()  # the answer of an earlier send of this body, its status, its headers and its restored copy: a send that fails must not leave them in place
    data = path.read_bytes() if path.is_file() else None  # read once: the bytes that are checked are the bytes that are copied
    if not in_outbound or data is None or yes.get("sha256", {}).get(path.name) != sha(data):
        raise Stop("NOT SENT: %s is not a body the user approved. Show preview.md, get a yes, run approve." % path.name)
    Path(args.copy).write_bytes(data)  # the send posts this copy: a body replaced in outbound/ after the check is not what goes
    print(yes["api"] + ROUTE % path.name.split("-")[1])  # the approved destination: the send takes no other
    return 0


# curl exits that end before any byte of the request is written: no proxy, no DNS answer, no connection, no TLS handshake, a rejected certificate
CURL_NOTHING_SENT = {5, 6, 7, 35, 60}


def curl_failure(status):
    """A send status `<http code> curl exit <n>` as (http code, curl exit), or None for any other status."""
    failed = re.fullmatch(r"(\d{3}) curl exit (\d+)", status or "")
    return (failed.group(1), int(failed.group(2))) if failed else None


def nothing_sent(status):
    failed = curl_failure(status)
    return bool(failed) and failed[0] == "000" and failed[1] in CURL_NOTHING_SENT


def curl_hedge(status, reached):
    """What a send status `<http code> curl exit <n>` says about whether CloudFix received the body: the user approved what leaves the machine, so say what did.
    `reached` is the marker that is a file when an earlier send of the same body may have reached CloudFix."""
    if "curl" not in status:
        return ""
    failed = curl_failure(status)
    if failed and failed[0].startswith("2"):  # a success code comes once CloudFix has read the whole request: only its answer was cut off
        return " (CloudFix received the whole request and answered, then the transfer of its answer broke)"
    if failed and failed[0] != "000":  # a status line came back, but it can come before the upload ends (an early 413, a 100 Continue): the body may not all have arrived
        return " (CloudFix sent an HTTP status, then the transfer broke: it may not have received the whole body)"
    if failed and failed[1] in CURL_NOTHING_SENT:
        return " (%s: check the network, DNS, proxy or CA bundle)" % ("this send reached nothing, but an earlier send of this body may have reached CloudFix" if reached.is_file() else "nothing reached CloudFix")
    return " (CloudFix may have received the request)"  # a timeout or a dropped connection: it may have arrived


def cmd_restore(args):
    out = Path(args.out)
    sent = saved(out, "approved.json", {}).get("sha256")
    if not sent:
        raise Stop("NOT RESTORED: no body of this run folder is approved, so none was sent.")
    aliases = Aliases(json.loads((out / "private" / "aliases.json").read_text()))
    back, known, shape = restorer(aliases), {alias for alias, _ in aliases.pairs()}, Aliases.shape()
    failed = []
    for name in sorted(sent):  # every approved body needs an answer: a report from fewer answers would look complete
        path = answer_of(out, name)
        status = path.with_suffix(".status").read_text().strip() if path.with_suffix(".status").is_file() else None
        not_sent = "not sent" + (" (this send did not go, but an earlier send of this body may have reached CloudFix)" if reached_of(out, name).is_file() else "")
        why = None if status == "200" else not_sent if status is None else "no HTTP status (the send stopped during the request)" if not status else "HTTP %s" % status + curl_hedge(status, reached_of(out, name))
        try:
            text = path.read_text()
            answer = json.loads(text)
        except OSError:
            why = why or "no answer file"
        except ValueError:
            why = why or "its answer is not JSON"
            cut = curl_failure(status) if status and not status.startswith("000 ") else None  # an HTTP code came, then the transfer failed: the file is the first part of an answer, still in aliases
            print("NOT RESTORED: %s " % path + ("was cut off mid-transfer (HTTP %s, curl exit %s): it is only the first part of the answer, and it still names this run's aliases. Do not read it; the `curl exit` rows of references/request.md say when to send the body again." % cut if cut else "is not JSON (an error page?). Read it as it is."), file=sys.stderr)
        else:
            left = sorted(set(shape.findall(text)) - known)
            if left:  # an alias this run did not hand out has no real identifier to go back to
                print("WARNING: %s names %s, which this run did not send: left as it is." % (path.name, ", ".join(left)), file=sys.stderr)
            (out / path.name).write_text(json.dumps(back(answer), indent=1))
            print("restored: %s%s" % (out / path.name, " (%s: not an assessment)" % why if why else ""))
        if why:
            failed.append("%s: %s" % (name, why))
    if failed:
        print("ASSESSMENT INCOMPLETE: %d of %d approved bodies have no answer with HTTP 200:\n%s" % (len(failed), len(sent), "\n".join("- " + one for one in failed)), file=sys.stderr)
    return 1 if failed else 0


def cmd_definition(args):
    try:
        api = json.loads(Path(args.file).read_text(encoding="utf-8"))
        answers = api["paths"][ROUTE % args.finder]["post"]["responses"]
        shown = [api["info"]["description"], {code: answer["description"] for code, answer in answers.items()}]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise Stop("%s holds no usable definition of %s (%s: %s)" % (args.file, args.finder, type(error).__name__, error))
    print(json.dumps(shown, indent=2))
    return 0


def cmd_storage_changes(args):
    try:
        for record in json.loads(Path(args.file).read_text(encoding="utf-8"))["Events"]:
            event = json.loads(record["CloudTrailEvent"])
            asked = event.get("requestParameters") or {}
            if event.get("errorCode") is None and asked.get("storageType") is not None:
                print(asked["dBClusterIdentifier"].lower().split(":")[-1], "storageType set at", event["eventTime"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise Stop("%s holds no usable list of ModifyDBCluster events (%s: %s)" % (args.file, type(error).__name__, error))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    run = argparse.ArgumentParser(add_help=False)
    run.add_argument("--out", required=True, help="the run folder")
    one = sub.add_parser("collect", parents=[run])
    one.add_argument("--finder", action="append", choices=sorted(SPEC), required=True, help="repeat for several checks in one run")
    one.add_argument("--region", required=True)
    one.add_argument("--profile")
    one.add_argument("--costs", help="a costs file (see file_costs): its entry for a resource wins over a price that the script looks up")
    one.add_argument("--api", default=API, help="the API base the bodies will go to, when it is not %s: the preview names it" % API)
    sub.add_parser("approve", parents=[run]).add_argument("--preview", required=True, help="the preview ID at the top of the preview.md the user said yes to")
    sub.add_parser("restore", parents=[run])
    check = sub.add_parser("check", parents=[run])
    check.add_argument("file")
    check.add_argument("--copy", required=True, help="where to write the approved bytes for the send; post this file, not the one in outbound/")
    definition = sub.add_parser("definition")
    definition.add_argument("file", help="the saved openapi.json")
    definition.add_argument("--finder", choices=sorted(SPEC), required=True)
    sub.add_parser("storage-changes").add_argument("file", help="the saved answer of cloudtrail lookup-events")
    try:
        args = parser.parse_args(argv)
    except SystemExit as stop:  # a wrong command line is exit 1, like every failure: exit 2 is "some resources are not sent"
        return 1 if stop.code else 0
    try:
        return {"collect": cmd_collect, "approve": cmd_approve, "check": cmd_check, "restore": cmd_restore, "definition": cmd_definition,
                "storage-changes": cmd_storage_changes}[args.command](args)
    except (Stop, AwsError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
