import base64
from datetime import datetime, timezone
import unittest
from unittest import mock
try:
    from scripts import odim_dispatch as dispatch
except ImportError:
    dispatch = None


TARGET = {"repository": "seltonlucas/free5gc-osm", "workflow": "deploy.yaml"}


def context_fixture():
    return {"stage": "p1", "experiment_id": "test-experiment", "run_id": "123", "run_attempt": 1, "core": "free5gc", "cluster_ip": "192.0.2.10", "cluster_name": "cluster-a", "cluster_user": "packer", "config_base64": base64.b64encode(b"nsName: test\n").decode(), "core_ref": "main", "minimum_ready_nodes": 1, "readiness_timeout_s": 900}


def report_fixture():
    observation = {"ready": True, "api_ready": True, "ready_node_count": 1, "observed_node_count": 1, "schedulable_ready_count": 1}
    return {"schema_version": 1, "experiment_id": "test-experiment", "producer_run_id": "123", "producer_run_attempt": 1, "status": "ready", "ready": True, "consecutive_ready": 3, "observed_at_utc": datetime.now(timezone.utc).isoformat(), "target": {"address": "192.0.2.10", "name": "cluster-a"}, "observations": [dict(observation) for _ in range(3)]}


class DispatchTests(unittest.TestCase):
    def test_nonready_cluster_cannot_produce_a_dispatch_payload(self):
        self.assertIsNotNone(dispatch, "dispatch guard missing")
        report = report_fixture()
        report["status"], report["ready"] = "timeout", False
        with self.assertRaises(ValueError):
            dispatch.build_payload(context_fixture(), report)


    def test_fresh_evidence_preserves_correlation_and_target(self):
        payload = dispatch.build_payload(context_fixture(), report_fixture())
        self.assertIsInstance(payload, dict)
        self.assertEqual(payload["inputs"]["experiment_id"], "test-experiment")
        self.assertEqual(payload["inputs"]["cluster_ip"], "192.0.2.10")
        self.assertEqual(payload["inputs"]["upstream_run_id"], "123")
        self.assertEqual(payload["inputs"]["upstream_run_attempt"], "1")



    def test_old_or_foreign_evidence_is_rejected(self):
        from datetime import timedelta
        for mutation in ["time", "request", "attempt", "observations"]:
            with self.subTest(mutation=mutation):
                report = report_fixture()
                if mutation == "time":
                    report["observed_at_utc"] = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
                elif mutation == "request":
                    report["experiment_id"] = "other"
                elif mutation == "attempt":
                    report["producer_run_attempt"] = 2
                else:
                    report["observations"] = []
                with self.assertRaises(ValueError):
                    dispatch.build_payload(context_fixture(), report)



    def test_malformed_evidence_is_a_validation_error_not_a_crash(self):
        boolean_count = report_fixture()
        boolean_count["observations"][0]["ready_node_count"] = True
        null_observations = report_fixture()
        null_observations["observations"] = [None, None, None]
        for value in [None, [], {"status": "ready", "ready": True}, boolean_count, null_observations]:
            with self.subTest(value=value):
                try:
                    dispatch.build_payload(context_fixture(), value)
                except ValueError:
                    continue
                except Exception as error:
                    self.fail("unexpected validation exception: " + type(error).__name__)
                self.fail("malformed evidence was accepted")



class HTTPDispatchTests(unittest.TestCase):
    def test_dispatch_run_is_read_back_before_confirmation(self):
        self.assertTrue(hasattr(dispatch, "post_dispatch"), "verified dispatch client missing")
        import json
        class Response:
            def __init__(self, data):
                self.status, self.data = 200, data
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return json.dumps(self.data).encode()
        replies = [Response({"workflow_run_id": 9001}), Response({"id": 9001, "head_branch": "main", "event": "workflow_dispatch", "display_title": "ODIM-test-experiment"})]
        methods = []
        def sender(request, timeout):
            methods.append(request.get_method())
            return replies.pop(0)
        payload = dispatch.build_payload(context_fixture(), report_fixture())
        result = dispatch.post_dispatch(payload, "SYNTHETIC_TEST_TOKEN", TARGET, sender=sender)
        self.assertEqual(result["workflow_run_id"], 9001)
        self.assertTrue(result["read_back_verified"])
        self.assertEqual(methods, ["POST", "GET"])
        self.assertNotIn("SYNTHETIC_TEST_TOKEN", json.dumps(result))



    def test_http_failure_never_retries_the_post_or_exposes_token(self):
        import urllib.error
        calls = []
        def sender(request, timeout):
            calls.append(request.get_method())
            raise urllib.error.HTTPError(request.full_url, 403, "SYNTHETIC_TEST_TOKEN", {}, None)
        with self.assertRaises(dispatch.DispatchRejected) as caught:
            dispatch.post_dispatch(dispatch.build_payload(context_fixture(), report_fixture()), "SYNTHETIC_TEST_TOKEN", TARGET, sender=sender)
        self.assertEqual(calls, ["POST"])
        self.assertNotIn("SYNTHETIC_TEST_TOKEN", str(caught.exception))

    def test_without_a_sender_the_shared_no_redirect_opener_is_used(self):
        from scripts import odim_http
        import urllib.error
        calls = []

        class Opener:
            def open(self, request, timeout):
                calls.append((request.full_url, timeout))
                raise urllib.error.URLError("synthetic")

        with mock.patch.object(odim_http, "build_opener", return_value=Opener()):
            with self.assertRaises(dispatch.DispatchUncertain):
                dispatch.post_dispatch(dispatch.build_payload(context_fixture(), report_fixture()), "TEST", TARGET)
        self.assertEqual(calls, [("https://api.github.com/repos/seltonlucas/free5gc-osm/actions/workflows/deploy.yaml/dispatches", 20)])

    def test_ambiguous_network_failure_is_not_retried(self):
        import urllib.error
        calls = []
        def sender(request, timeout):
            calls.append(request.get_method())
            raise urllib.error.URLError("synthetic response lost")
        with self.assertRaises(dispatch.DispatchUncertain):
            dispatch.post_dispatch(dispatch.build_payload(context_fixture(), report_fixture()), "TEST", TARGET, sender=sender)
        self.assertEqual(calls, ["POST"])



    def test_nonobject_success_response_is_unknown_without_another_post(self):
        class Response:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return b"[]"
        methods = []
        def sender(request, timeout):
            methods.append(request.get_method())
            return Response()
        try:
            dispatch.post_dispatch(dispatch.build_payload(context_fixture(), report_fixture()), "TEST", TARGET, sender=sender)
        except dispatch.DispatchUncertain:
            pass
        except Exception as error:
            self.fail("ambiguous dispatch must be classified: " + type(error).__name__)
        else:
            self.fail("invalid response was accepted")
        self.assertEqual(methods, ["POST"])


class _Reply:
    def __init__(self, body, status=200):
        self.status, self._body = status, body
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self):
        import json
        return json.dumps(self._body).encode()


class CoreTargetTests(unittest.TestCase):
    TARGET = {"repository": "owner/other-core", "workflow": "run.yaml"}

    def test_the_payload_ref_comes_from_the_core_not_from_a_fixed_branch(self):
        context = dict(context_fixture(), core_ref="release/1")
        self.assertEqual(dispatch.build_payload(context, report_fixture())["ref"], "release/1")

    def test_the_payload_sends_exactly_the_inputs_the_core_workflow_declares(self):
        # free5gc-osm pins the same nine names against deploy.yaml in its own tests.
        inputs = dispatch.build_payload(context_fixture(), report_fixture())["inputs"]
        self.assertEqual(sorted(inputs), sorted([
            "cluster_ip", "cluster_name", "config_base64", "experiment_id", "minimum_ready_nodes",
            "readiness_timeout_s", "cluster_user", "upstream_run_id", "upstream_run_attempt",
        ]))

    def test_no_core_means_no_payload(self):
        for value in ("", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                dispatch.build_payload(dict(context_fixture(), core=value), report_fixture())

    def test_the_target_decides_the_url_and_the_report(self):
        seen = []
        def sender(request, timeout):
            seen.append((request.get_method(), request.full_url))
            if request.get_method() == "POST":
                return _Reply({"workflow_run_id": 7})
            return _Reply({"id": 7, "head_branch": "main", "event": "workflow_dispatch", "display_title": "ODIM-test-experiment"})
        payload = dispatch.build_payload(context_fixture(), report_fixture())
        result = dispatch.post_dispatch(payload, "TOKEN", self.TARGET, sender=sender, sleep=lambda s: None)
        self.assertEqual(seen[0], ("POST", "https://api.github.com/repos/owner/other-core/actions/workflows/run.yaml/dispatches"))
        self.assertEqual(seen[1], ("GET", "https://api.github.com/repos/owner/other-core/actions/runs/7"))
        self.assertEqual(result["target_repository"], "owner/other-core")

    def test_an_unverifiable_run_reports_the_target_it_was_sent_to(self):
        def sender(request, timeout):
            if request.get_method() == "POST":
                return _Reply({"workflow_run_id": 7})
            raise OSError("down")
        payload = dispatch.build_payload(context_fixture(), report_fixture())
        with self.assertRaises(dispatch.DispatchUncertain) as caught:
            dispatch.post_dispatch(payload, "TOKEN", self.TARGET, sender=sender, sleep=lambda s: None)
        self.assertEqual((caught.exception.target_repository, caught.exception.workflow_run_id), ("owner/other-core", 7))

    def test_a_target_must_be_well_formed(self):
        payload = dispatch.build_payload(context_fixture(), report_fixture())
        for target in ({}, {"repository": "x", "workflow": "a.yaml"}, {"repository": "o/r", "workflow": "../a.yaml"}, None):
            with self.subTest(target=target), self.assertRaises(ValueError):
                dispatch.post_dispatch(payload, "TOKEN", target, sender=lambda r, timeout: _Reply({}), sleep=lambda s: None)


class ReadBackTimingTests(unittest.TestCase):
    """GitHub reports the workflow's own name for about a second after a dispatch, then the run-name."""
    TARGET = {"repository": "owner/core", "workflow": "run.yaml"}
    GOOD = {"id": 7, "head_branch": "main", "event": "workflow_dispatch", "display_title": "ODIM-test-experiment"}

    def post(self, runs):
        calls, sleeps = [], []
        def sender(request, timeout):
            calls.append(request.get_method())
            if request.get_method() == "POST":
                return _Reply({"workflow_run_id": 7})
            return _Reply(runs[min(calls.count("GET") - 1, len(runs) - 1)])
        payload = dispatch.build_payload(context_fixture(), report_fixture())
        try:
            return dispatch.post_dispatch(payload, "TOKEN", self.TARGET, sender=sender, sleep=sleeps.append), calls, sleeps, None
        except dispatch.DispatchUncertain as error:
            return None, calls, sleeps, error

    def test_a_title_that_is_not_set_yet_is_waited_for(self):
        early = dict(self.GOOD, display_title="Deploy functions")
        result, calls, sleeps, error = self.post([early, early, self.GOOD])
        self.assertIsNone(error)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(calls, ["POST", "GET", "GET", "GET"])
        self.assertEqual(len(sleeps), 2)

    def test_a_title_that_never_matches_is_unknown_and_never_resends(self):
        wrong = dict(self.GOOD, display_title="somebody else's run")
        result, calls, sleeps, error = self.post([wrong])
        self.assertIsNotNone(error)
        self.assertEqual(error.workflow_run_id, 7)
        self.assertEqual(calls.count("POST"), 1)
        self.assertEqual(calls.count("GET"), dispatch.READBACK_ATTEMPTS)

    def test_a_wrong_branch_event_or_id_is_not_waited_for(self):
        for field, value in (("head_branch", "other"), ("event", "push"), ("id", 8)):
            with self.subTest(field=field):
                result, calls, sleeps, error = self.post([dict(self.GOOD, **{field: value})])
                self.assertIsNotNone(error)
                self.assertEqual(calls, ["POST", "GET"])
                self.assertEqual(sleeps, [])


if __name__ == "__main__":
    unittest.main()
