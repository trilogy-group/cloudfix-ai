"""Exercise the assessment and its saved evidence without AWS credentials."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

script = Path(__file__).resolve().parents[1] / "skills/co-s3-intelligent-tiering/scripts/assess.py"
spec = importlib.util.spec_from_file_location("s3_assess", script)
assess = importlib.util.module_from_spec(spec)
spec.loader.exec_module(assess)


class CoverageTest(unittest.TestCase):
    def check_run(self, samples, missing):
        def read(service, operation, params, region, profile):
            if operation == "GetCallerIdentity":
                output = {"Account": args.account}
            elif operation == "ListBuckets":
                output = {"Buckets": [{"Name": name} for name in samples]}
            elif operation == "GetMetricData":
                output = {"MetricDataResults": []}
                for query in params["MetricDataQueries"]:
                    metric = query["MetricStat"]["Metric"]
                    bucket, storage = [d["Value"] for d in metric["Dimensions"]]
                    count, size = samples[bucket]
                    value = count if storage == "AllStorageTypes" else size if storage == "StandardStorage" else None
                    output["MetricDataResults"].append({
                        "Id": query["Id"], "StatusCode": "Complete",
                        "Timestamps": [] if value is None else [args.as_of],
                        "Values": [] if value is None else [value]})
            else:
                self.assertIn(operation, ("GetBucketTagging", "GetBucketLifecycleConfiguration",
                                          "ListBucketIntelligentTieringConfigurations"))
                output = {}
            return dict(service=service, operation=operation, input=params, region=region, output=output)

        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(account="123456789012", region="us-east-1", profile=None,
                                   as_of="2026-01-01T00:00:00Z", workers=1, billing_profile=None,
                                   allow_public_fallback=False, pricing_mode="technical_only", bucket=None)
            for mode in ("original", "replay"):
                out = Path(tmp) / mode
                args.out = str(out)
                args.replay = str(Path(tmp) / "original/evidence") if mode == "replay" else None
                with patch.object(assess, "aws", side_effect=AssertionError if args.replay else read), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(assess.run(args), 2 if missing else 0)
                result = json.loads((out / "assessment.json").read_text())
                self.assertEqual(result["run"]["status"], "partial" if missing else "complete")
                self.assertEqual(result["coverage"]["unassessed_ids"], sorted(missing))
                self.assertEqual(result["coverage"]["assessed_count"], len(samples) - len(missing))
                self.assertEqual(result["totals"]["decision_counts"]["needs_evidence"], len(missing))
                requests = {issue["resource_id"] for issue in result["issues"]
                            if issue.get("request", {}).get("name") == "GetMetricData"}
                self.assertEqual(requests, missing)
                for row in result["findings"]:
                    gap = row["resource"]["id"] in missing
                    self.assertEqual(row["decision"], "needs_evidence" if gap else "not_recommended")
                    if gap:
                        self.assertEqual(row["checks"][-1]["status"], "not_evaluated")
                report = (out / "report.md").read_text()
                self.assertIn(result["run"]["status"], report)
                self.assertEqual("Checked, nothing to recommend" in report, not missing)

    def test_empty(self):
        self.check_run({"empty": (0, 0)}, set())

    def test_mixed(self):
        self.check_run({"empty": (0, 0), "unknown": (None, 0), "no-size": (2, None),
                        "tiny": (1, 1024), "no-count": (None, 2**30), "conflict": (0, 2**30)},
                       {"unknown", "no-size", "no-count", "conflict"})
