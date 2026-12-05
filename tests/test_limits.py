import argparse
import contextlib
from datetime import datetime, timedelta
import importlib
import inspect
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from scripts import odim_ci, odim_dispatch, odim_experiment, odim_guard, odim_http, odim_images, odim_reaper
from tests.test_dispatch import TARGET, context_fixture, report_fixture

ROOT = Path(__file__).resolve().parents[1]
READY = {"ready": True, "api_ready": True, "ready_node_count": 1, "observed_node_count": 1, "schedulable_ready_count": 1}


def gate_report(ci):
    """Run the readiness gate of module ``ci`` against a probe that is always ready; return (context, exit code, report)."""
    context = context_fixture()
    with tempfile.TemporaryDirectory() as directory:
        directory = Path(directory)
        (directory / "terraform.json").write_text(json.dumps({"cluster-a": {"domain": [{"address": "192.0.2.10"}]}}))
        args = argparse.Namespace(report=str(directory / "report.json"), terraform_output=str(directory / "terraform.json"), interval=0.001)
        with mock.patch.object(ci, "SSHProbe", return_value=lambda remaining: dict(READY)), mock.patch.dict(os.environ), contextlib.redirect_stdout(io.StringIO()):
            os.environ.pop("GITHUB_ENV", None)
            os.environ.pop("GITHUB_OUTPUT", None)
            code = ci.run_gate(args, context)
        return context, code, json.loads((directory / "report.json").read_text())


class ReadinessCountTests(unittest.TestCase):
    """The gate decides when a cluster is stable and the handoff checks that it was: they must count the same way."""

    def variant(self, value):
        """Import copies of the scripts whose only difference is READY_CONSECUTIVE in odim_guard."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        shutil.copytree(ROOT / "scripts", root / "scripts_variant", ignore=shutil.ignore_patterns("__pycache__"))
        guard = root / "scripts_variant" / "odim_guard.py"
        text = guard.read_text()
        self.assertEqual(text.count("\nREADY_CONSECUTIVE = 3\n"), 1, "odim_guard must define READY_CONSECUTIVE = 3 once")
        guard.write_text(text.replace("\nREADY_CONSECUTIVE = 3\n", "\nREADY_CONSECUTIVE = %d\n" % value))
        sys.path.insert(0, str(root))
        self.addCleanup(sys.path.remove, str(root))
        self.addCleanup(lambda: [sys.modules.pop(name) for name in list(sys.modules) if name == "scripts_variant" or name.startswith("scripts_variant.")])
        return importlib.import_module("scripts_variant.odim_ci"), importlib.import_module("scripts_variant.odim_dispatch")

    def check(self, ci, dispatch, value):
        context, code, report = gate_report(ci)
        self.assertEqual((code, report["consecutive_ready"], report["required_consecutive"], len(report["observations"])), (0, value, value, value))
        self.assertEqual(dispatch.build_payload(context, report)["inputs"]["cluster_ip"], "192.0.2.10")
        refused = {
            "one ready observation fewer counted": dict(report, consecutive_ready=value - 1),
            "one observation fewer listed": dict(report, observations=report["observations"][:-1]),
            "the oldest of the required observations is not ready": dict(report, observations=[dict(READY, ready=False)] + report["observations"][1:]),
        }
        for name, bad in refused.items():
            with self.subTest(name), self.assertRaises(ValueError):
                dispatch.build_payload(context, bad)

    def test_the_gate_report_is_accepted_by_the_dispatch_and_anything_weaker_is_not(self):
        self.assertEqual(odim_guard.READY_CONSECUTIVE, 3)
        self.check(odim_ci, odim_dispatch, 3)

    def test_the_guard_constant_is_the_only_place_that_says_how_many(self):
        self.assertEqual(inspect.signature(odim_guard.wait_for_ready).parameters["consecutive"].default, odim_guard.READY_CONSECUTIVE)
        ci, dispatch = self.variant(4)
        self.check(ci, dispatch, 4)


class EvidenceWindowTests(unittest.TestCase):
    def build(self, age_s):
        report = report_fixture()
        observed = datetime.fromisoformat(report["observed_at_utc"])
        return odim_dispatch.build_payload(context_fixture(), report, now=observed + timedelta(seconds=age_s))

    def test_evidence_may_be_five_seconds_ahead_of_this_clock_and_two_minutes_old(self):
        self.assertEqual((odim_dispatch.EVIDENCE_CLOCK_SKEW_S, odim_dispatch.EVIDENCE_MAX_AGE_S), (5, 120))
        for age in (-5, 0, 120):
            with self.subTest(age=age):
                self.build(age)
        for age in (-6, 121):
            with self.subTest(age=age), self.assertRaises(ValueError):
                self.build(age)


class PayloadLimitTests(unittest.TestCase):
    def test_the_cap_is_the_workflow_dispatch_limit_and_is_enforced(self):
        self.assertEqual(odim_dispatch.PAYLOAD_MAX_BYTES, 65535)
        with mock.patch.object(odim_dispatch, "PAYLOAD_MAX_BYTES", 100), self.assertRaises(ValueError) as caught:
            odim_dispatch.build_payload(context_fixture(), report_fixture())
        self.assertIn("too large", str(caught.exception))


class TimeoutTests(unittest.TestCase):
    def test_the_defaults_keep_their_values(self):
        self.assertEqual((odim_http.DEFAULT_TIMEOUT_S, odim_experiment.API_TIMEOUT_S, odim_dispatch.POST_TIMEOUT_S, odim_dispatch.READBACK_TIMEOUT_S, odim_images.HTTP_TIMEOUT_S),
                         (30, 60, 20, 10, 60))
        self.assertEqual((odim_guard.SSH_CONNECT_TIMEOUT_S, odim_guard.KUBECTL_REQUEST_TIMEOUT_S), (5, 5))

    def test_the_dispatch_uses_its_two_timeouts(self):
        timeouts = []

        class Reply:
            status = 200

            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(self.body).encode()

        def sender(request, timeout):
            timeouts.append(timeout)
            if request.get_method() == "POST":
                return Reply({"workflow_run_id": 7})
            return Reply({"id": 7, "head_branch": "main", "event": "workflow_dispatch", "display_title": "ODIM-test-experiment"})

        odim_dispatch.post_dispatch(odim_dispatch.build_payload(context_fixture(), report_fixture()), "TOKEN", TARGET, sender=sender)
        self.assertEqual(timeouts, [odim_dispatch.POST_TIMEOUT_S, odim_dispatch.READBACK_TIMEOUT_S])

    def test_the_experiment_api_uses_its_timeout(self):
        timeouts = []

        def fake_request(method, url, **kwargs):
            timeouts.append(kwargs["timeout"])
            return 200, b"{}", {}

        with mock.patch.object(odim_http, "request", fake_request):
            odim_experiment.Api("https://api.github.com", "TOKEN").request("GET", "/x")
        self.assertEqual(timeouts, [odim_experiment.API_TIMEOUT_S])

    def test_the_reaper_uses_the_default_http_timeout(self):
        timeouts = []

        def fake_get_json(url, headers=None, timeout=odim_http.DEFAULT_TIMEOUT_S, opener=None):
            timeouts.append(timeout)
            return {}

        with mock.patch.object(odim_http, "get_json", fake_get_json):
            odim_reaper.http_json("https://api.github.com/x", "TOKEN")
        self.assertEqual(timeouts, [odim_http.DEFAULT_TIMEOUT_S])

    def test_the_image_fetch_uses_its_timeout(self):
        timeouts = []

        def fake_urlopen(url, timeout=None):
            timeouts.append(timeout)
            raise OSError("stop")

        environ = {"ODIM_IMAGE_BUCKET": "odim-images-0123456789", "AWS_REGION": "us-east-1", "AWS_ACCESS_KEY_ID": "id", "AWS_SECRET_ACCESS_KEY": "secret", "AWS_SESSION_TOKEN": "token"}
        with mock.patch.object(odim_images.urllib.request, "urlopen", fake_urlopen), self.assertRaises(odim_images.FetchError):
            odim_images.fetch_image("image://a.qcow2", tempfile.gettempdir(), {"a.qcow2": "0" * 64}, environ)
        self.assertEqual(timeouts, [odim_images.HTTP_TIMEOUT_S])

    def test_the_ssh_and_kubectl_commands_use_the_named_timeouts(self):
        seen = []

        def runner(argv, **kwargs):
            seen.append(argv)
            body = "ok" if len(seen) == 1 else json.dumps({"items": []})
            return subprocess.CompletedProcess(argv, 0, body, "")

        probe = odim_guard.SSHProbe("192.0.2.10", identity=__file__, runner=runner)
        self.assertIn("ConnectTimeout=%d" % odim_guard.SSH_CONNECT_TIMEOUT_S, probe.command)
        probe(30)
        self.assertEqual(len(seen), 2)
        for argv in seen:
            self.assertIn("--request-timeout=%ds" % odim_guard.KUBECTL_REQUEST_TIMEOUT_S, argv[-1])


if __name__ == "__main__":
    unittest.main()
