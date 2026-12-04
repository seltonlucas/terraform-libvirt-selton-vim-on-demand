import contextlib
import http.client
import io
import json
from pathlib import Path
import http.server
import re
import shutil
import tempfile
import unittest
from unittest import mock
import zipfile

from scripts import odim_experiment as exp
from tests import support

REPO = "owner/pipeline"
TOKEN = "SYNTHETIC_TOKEN_VALUE"
PUBLIC_KEY = "ssh-ed25519 " + "A" * 68 + " test@host"
# The thesis tables read the result rows by these names, in this order.
COLUMNS = ["profile", "run_id", "conclusion", "image", "image_bytes", "fetch_s", "fetch_mb_per_s", "apply_s", "provision_s", "gate_s", "ready_s", "destroy_s", "total_s"]


def fake_github(testcase, state):
    class Handler(http.server.BaseHTTPRequestHandler):
        def _send(self, code, body=b"", headers=()):
            self.send_response(code)
            for key, value in headers:
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data):
            self._send(200, json.dumps(data).encode(), [("Content-Type", "application/json")])

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            state["posts"].append((self.path, json.loads(self.rfile.read(length) or b"null"), self.headers.get("Authorization")))
            self._send(state.get("dispatch_status", 204))

        def do_GET(self):
            state["gets"].append((self.path, self.headers.get("Authorization")))
            if state.get("drop_gets", 0) > 0:
                state["drop_gets"] -= 1
                self.close_connection = True
                self.connection.shutdown(2)
                return
            if state.get("truncate_gets", 0) > 0:
                state["truncate_gets"] -= 1
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"{")
                self.close_connection = True
                return
            if state.get("fail_gets", 0) > 0:
                state["fail_gets"] -= 1
                return self._send(state.get("fail_status", 502))
            base = "/repos/%s/actions" % REPO
            path = self.path.split("?")[0]
            if path == base + "/runs":
                return self._json({"workflow_runs": state["runs"]})
            if path == base + "/runs/77":
                state["polls"] += 1
                done = state["polls"] >= state.get("polls_to_finish", 2)
                return self._json({"id": 77, "status": "completed" if done else "in_progress", "conclusion": state.get("conclusion", "success") if done else None, "run_attempt": 1, "name": "ODIM-VIM-exp-1"})
            if path == base + "/runs/77/jobs":
                if state.get("jobs_status"):
                    return self._send(state["jobs_status"])
                return self._json({"jobs": [{"conclusion": state.get("job_conclusion", "success"), "started_at": "2026-11-30T10:00:00Z", "completed_at": "2026-11-30T10:30:00Z", "steps": state["steps"]}]})
            if path == base + "/runs/77/artifacts":
                url = "http://127.0.0.1:%d/blob/1" % self.server.server_address[1]
                return self._json({"artifacts": [{"name": "performance-report", "archive_download_url": url + "x"}, {"name": "readiness-77-1", "archive_download_url": base_url(self) + base + "/artifacts/9/zip"}]})
            if path == base + "/artifacts/9/zip":
                if state.get("zip_status"):
                    return self._send(state["zip_status"])
                return self._send(302, b"", [("Location", state.get("zip_location") or "http://127.0.0.1:%d/blob/1" % self.server.server_address[1])])
            if path == "/blob/1":
                state["blob_auth"] = self.headers.get("Authorization")
                buffer = io.BytesIO()
                with zipfile.ZipFile(buffer, "w") as archive:
                    archive.writestr("image-fetch.json", json.dumps(state["fetch"]))
                    archive.writestr("vim-readiness.json", "{}")
                return self._send(200, buffer.getvalue())
            return self._send(404)

        def log_message(self, *args):
            pass

    return support.serve_http(testcase, Handler)


def base_url(handler):
    return "http://127.0.0.1:%d" % handler.server.server_address[1]


def step(name, start, end, conclusion="success"):
    return {"name": name, "status": "completed", "conclusion": conclusion, "started_at": "2026-11-30T10:%s:00Z" % start, "completed_at": "2026-11-30T10:%s:00Z" % end}


def new_state():
    return {"posts": [], "gets": [], "polls": 0,
            "runs": [{"id": 5, "name": "ODIM-VIM-older", "created_at": "2026-11-30T09:00:00Z", "event": "workflow_dispatch"},
                     {"id": 77, "name": "ODIM-VIM-exp-1", "created_at": "2099-01-01T00:00:00Z", "event": "workflow_dispatch"}],
            "steps": [step("Set up job", "00", "01"), step("Fetch images", "01", "04"), step("Apply Terraform", "04", "06"), step("Provision the target node", "06", "16"), step("Wait for Kubernetes readiness", "16", "17"), step("Destroy after the run", "17", "18")],
            "fetch": {"images": [{"name": "odim-packer-focal-20261130.qcow2", "bytes": 3148939264, "seconds": 180.0, "mb_per_s": 17.49, "verified": True}]}}


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        self.state = new_state()
        self.server = fake_github(self, self.state)
        self.api = exp.Api("http://127.0.0.1:%d" % self.server.server_address[1], TOKEN)

    def test_dispatch_posts_the_inputs_to_the_workflow_with_the_token(self):
        exp.dispatch(self.api, REPO, "main", {"cluster_name": "cp"})
        path, body, auth = self.state["posts"][0]
        self.assertEqual(path, "/repos/%s/actions/workflows/ondemand.yaml/dispatches" % REPO)
        self.assertEqual(body, {"ref": "main", "inputs": {"cluster_name": "cp"}})
        self.assertEqual(auth, "Bearer " + TOKEN)

    def test_a_rejected_dispatch_is_an_error_without_the_token_in_it(self):
        self.state["dispatch_status"] = 403
        with self.assertRaises(exp.ExperimentError) as caught:
            exp.dispatch(self.api, REPO, "main", {})
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_the_run_is_found_by_its_name_and_not_by_older_runs(self):
        self.assertEqual(exp.find_run(self.api, REPO, "exp-1", "2026-11-30T09:30:00Z", attempts=2, delay=0), 77)
        with self.assertRaises(exp.ExperimentError):
            exp.find_run(self.api, REPO, "missing", "2026-11-30T09:30:00Z", attempts=2, delay=0)
        with self.assertRaises(exp.ExperimentError):
            exp.find_run(self.api, REPO, "exp-1", "2100-01-01T00:00:00Z", attempts=2, delay=0)

    def test_wait_returns_the_final_state_and_times_out_otherwise(self):
        self.assertEqual(exp.wait(self.api, REPO, 77, timeout=5, interval=0)["conclusion"], "success")
        self.state["polls_to_finish"] = 10 ** 6
        with self.assertRaises(exp.ExperimentError):
            exp.wait(self.api, REPO, 77, timeout=0.05, interval=0.01)

    def test_step_timings_come_from_the_job_steps(self):
        self.assertEqual(exp.step_timings(self.api, REPO, 77), {"fetch": 180, "apply": 120, "provision": 600, "gate": 60, "destroy": 60, "job": 1800})

    def test_the_fetch_report_is_read_from_the_artifact_without_leaking_the_token_to_the_redirect_target(self):
        fetch = exp.artifact_json(self.api, REPO, 77, "image-fetch.json")
        self.assertEqual(fetch["images"][0]["name"], "odim-packer-focal-20261130.qcow2")
        self.assertIsNone(self.state.get("blob_auth"))
        self.assertTrue(any(auth == "Bearer " + TOKEN for path, auth in self.state["gets"] if path.endswith("/zip")))

    def test_the_artifact_download_follows_only_https_locations_and_never_connects_elsewhere(self):
        real_connect = http.client.HTTPConnection.connect

        def connect(connection):
            if connection.host != "127.0.0.1":
                raise AssertionError("connected to " + connection.host)
            return real_connect(connection)

        for location in ("file:///etc/hostname", "ftp://127.0.0.1/blob", "http://203.0.113.9/blob"):
            with self.subTest(location=location):
                self.state["zip_location"] = location
                with mock.patch.object(http.client.HTTPConnection, "connect", connect):
                    with self.assertRaises(exp.ExperimentError) as caught:
                        exp.artifact_json(self.fast_api(), REPO, 77, "image-fetch.json")
                self.assertIn("refusing", str(caught.exception))

    def test_a_missing_artifact_file_is_none_not_an_error(self):
        self.assertIsNone(exp.artifact_json(self.api, REPO, 77, "nothing-here.json"))

    def fast_api(self, retries=3):
        return exp.Api("http://127.0.0.1:%d" % self.server.server_address[1], TOKEN, retries=retries, delay=0)

    def test_transient_server_errors_on_reads_are_retried(self):
        self.state["fail_gets"] = 2
        self.assertEqual(self.fast_api().json("/repos/%s/actions/runs/77" % REPO)["id"], 77)
        self.assertEqual(len(self.state["gets"]), 3)

    def test_rate_limiting_on_reads_is_retried(self):
        self.state.update(fail_gets=1, fail_status=429)
        self.assertEqual(self.fast_api().json("/repos/%s/actions/runs/77" % REPO)["id"], 77)

    def test_reads_give_up_after_the_retries_and_say_so(self):
        self.state["fail_gets"] = 99
        with self.assertRaises(exp.ExperimentError):
            self.fast_api(retries=3).json("/repos/%s/actions/runs/77" % REPO)
        self.assertEqual(len(self.state["gets"]), 4)

    def test_a_missing_resource_is_not_retried(self):
        with self.assertRaises(exp.ExperimentError):
            self.fast_api().json("/repos/%s/actions/nothing" % REPO)
        self.assertEqual(len(self.state["gets"]), 1)

    def test_an_unreachable_api_is_retried_then_reported(self):
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        api = exp.Api("http://127.0.0.1:%d" % port, TOKEN, retries=2, delay=0)
        with self.assertRaises(exp.ExperimentError) as caught:
            api.json("/x")
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_dropped_connections_on_reads_are_retried(self):
        self.state["drop_gets"] = 2
        self.assertEqual(self.fast_api().json("/repos/%s/actions/runs/77" % REPO)["id"], 77)
        self.assertEqual(len(self.state["gets"]), 3)

    def test_answers_cut_short_on_reads_are_retried(self):
        self.state["truncate_gets"] = 2
        self.assertEqual(self.fast_api().json("/repos/%s/actions/runs/77" % REPO)["id"], 77)
        self.assertEqual(len(self.state["gets"]), 3)

    def test_an_answer_cut_short_after_the_retries_is_an_experiment_error_not_a_crash(self):
        self.state["truncate_gets"] = 99
        with self.assertRaises(exp.ExperimentError):
            self.fast_api(retries=1).json("/repos/%s/actions/runs/77" % REPO)

    def test_a_dispatch_is_never_retried(self):
        self.state["dispatch_status"] = 502
        with self.assertRaises(exp.ExperimentError):
            exp.dispatch(self.fast_api(), REPO, "main", {})
        self.assertEqual(len(self.state["posts"]), 1)

    def test_a_dispatch_answer_other_than_204_is_an_error(self):
        self.state["dispatch_status"] = 200
        with self.assertRaises(exp.ExperimentError):
            exp.dispatch(self.api, REPO, "main", {})

    def test_the_token_is_only_sent_to_the_configured_api_origin(self):
        other_state = new_state()
        other = fake_github(self, other_state)
        self.api.request("GET", "http://127.0.0.1:%d/repos/%s/actions/runs" % (other.server_address[1], REPO))
        self.assertEqual(other_state["gets"][0][1], None)
        self.api.request("GET", "/repos/%s/actions/runs" % REPO)
        self.assertEqual(self.state["gets"][-1][1], "Bearer " + TOKEN)

    def test_a_row_adds_up_the_time_to_ready(self):
        row = exp.make_row("prebuilt", 77, "success", exp.step_timings(self.api, REPO, 77), exp.artifact_json(self.api, REPO, 77, "image-fetch.json"))
        self.assertEqual((row["profile"], row["run_id"], row["conclusion"], row["image"], row["image_bytes"], row["fetch_mb_per_s"]), ("prebuilt", 77, "success", "odim-packer-focal-20261130.qcow2", 3148939264, 17.49))
        self.assertEqual(row["ready_s"], 180 + 120 + 600 + 60)
        self.assertEqual(row["total_s"], 1800)

    def test_the_table_has_one_line_per_run_and_no_secrets(self):
        rows = [exp.make_row("clean", 1, "success", {"fetch": 10, "apply": 20, "provision": 30, "gate": 5, "destroy": 3, "job": 90}, None),
                exp.make_row("prebuilt", 2, "failure", {"fetch": 100, "apply": 20, "provision": 0, "gate": 0, "destroy": 3, "job": 130}, {"images": [{"name": "a.qcow2", "bytes": 5, "mb_per_s": 1.5}]})]
        text = exp.format_table(rows)
        self.assertEqual(len(text.strip().splitlines()), 4)
        self.assertIn("prebuilt", text)
        self.assertIn("failure", text)
        self.assertNotIn(TOKEN, text)

    def test_the_token_file_must_hold_exactly_one_entry_and_be_private(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "t.env"
            path.write_text("GITHUB_ACTIONS_TOKEN=abc123\n")
            path.chmod(0o600)
            self.assertEqual(exp.read_token(path), "abc123")
            path.chmod(0o644)
            with self.assertRaises(exp.ExperimentError):
                exp.read_token(path)
            path.chmod(0o600)
            path.write_text("GITHUB_ACTIONS_TOKEN=abc\nOTHER=1\n")
            with self.assertRaises(exp.ExperimentError):
                exp.read_token(path)
            path.write_text("OTHER=abc\n")
            with self.assertRaises(exp.ExperimentError):
                exp.read_token(path)

    def test_a_plain_http_api_is_only_allowed_on_loopback(self):
        exp.Api("https://api.github.com", "t")
        exp.Api("http://127.0.0.1:1234", "t")
        with self.assertRaises(exp.ExperimentError):
            exp.Api("http://api.github.com", "t")
        with self.assertRaises(exp.ExperimentError):
            exp.Api("https://evil.example", "t")


class RunTimeToleranceTests(unittest.TestCase):
    """The local clock is not GitHub's clock: find_run must not depend on them agreeing to the second."""
    def setUp(self):
        self.state = new_state()
        self.server = fake_github(self, self.state)
        self.api = exp.Api("http://127.0.0.1:%d" % self.server.server_address[1], TOKEN, retries=0, delay=0)

    def created(self, stamp):
        self.state["runs"] = [{"id": 77, "name": "ODIM-VIM-exp-1", "created_at": stamp, "event": "workflow_dispatch"}]

    def test_a_run_created_a_little_before_the_dispatch_time_is_still_found(self):
        self.created("2026-11-30T09:58:30Z")
        self.assertEqual(exp.find_run(self.api, REPO, "exp-1", "2026-11-30T10:00:00Z", attempts=1, delay=0), 77)

    def test_a_run_created_long_before_the_dispatch_time_is_not_taken(self):
        self.created("2026-11-30T09:55:00Z")
        with self.assertRaises(exp.ExperimentError):
            exp.find_run(self.api, REPO, "exp-1", "2026-11-30T10:00:00Z", attempts=1, delay=0)


class StepTimingWarningTests(unittest.TestCase):
    def setUp(self):
        self.state = new_state()
        self.server = fake_github(self, self.state)
        self.api = exp.Api("http://127.0.0.1:%d" % self.server.server_address[1], TOKEN, retries=0, delay=0)

    def timings(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = exp.step_timings(self.api, REPO, 77)
        return result, err.getvalue()

    def without(self, *names):
        self.state["steps"] = [item for item in self.state["steps"] if item["name"] not in names]

    def test_a_complete_job_prints_nothing(self):
        self.assertEqual(self.timings()[1], "")

    def test_a_step_missing_from_a_succeeded_job_counts_as_zero_and_is_reported_in_one_line(self):
        self.without("Apply Terraform", "Provision the target node")
        result, err = self.timings()
        self.assertEqual((result["apply"], result["provision"], result["fetch"]), (0, 0, 180))
        self.assertEqual(len(err.strip().splitlines()), 1, err)
        self.assertIn("Apply Terraform", err)
        self.assertIn("Provision the target node", err)
        self.assertIn("77", err)

    def test_missing_steps_of_a_failed_job_are_expected_and_not_reported(self):
        self.without("Apply Terraform", "Provision the target node", "Wait for Kubernetes readiness")
        self.state["job_conclusion"] = "failure"
        result, err = self.timings()
        self.assertEqual(result["apply"], 0)
        self.assertEqual(err, "")


class FinishedRunTests(unittest.TestCase):
    """Once a run has finished its row must be written, even when GitHub no longer serves the details."""
    def setUp(self):
        self.state = new_state()
        self.state["polls_to_finish"] = 1
        self.server = fake_github(self, self.state)
        self.api = exp.Api("http://127.0.0.1:%d" % self.server.server_address[1], TOKEN, retries=1, delay=0)

    def run_once(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(exp, "find_run", return_value=77), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            row = exp.run_once(self.api, REPO, "main", "prebuilt", PUBLIC_KEY)
        return row, out.getvalue(), err.getvalue()

    def test_a_complete_row_has_the_thesis_columns_in_order(self):
        row, out, err = self.run_once()
        self.assertEqual(list(row), COLUMNS)
        self.assertEqual((row["conclusion"], row["fetch_s"], row["ready_s"], row["total_s"]), ("success", 180, 960, 1800))
        self.assertEqual(err, "")

    def test_unreadable_timings_leave_none_but_keep_the_run_id_conclusion_and_image(self):
        self.state["jobs_status"] = 410
        row, out, err = self.run_once()
        self.assertEqual(list(row), COLUMNS)
        self.assertEqual((row["profile"], row["run_id"], row["conclusion"]), ("prebuilt", 77, "success"))
        for key in ("fetch_s", "apply_s", "provision_s", "gate_s", "ready_s", "destroy_s", "total_s"):
            self.assertIsNone(row[key], key)
        self.assertEqual((row["image"], row["image_bytes"], row["fetch_mb_per_s"]), ("odim-packer-focal-20261130.qcow2", 3148939264, 17.49))
        self.assertIn("run 77", err)
        self.assertNotIn(TOKEN, err)

    def test_an_unreadable_artifact_leaves_the_image_columns_none_and_keeps_the_timings(self):
        self.state["zip_status"] = 410
        row, out, err = self.run_once()
        self.assertEqual(list(row), COLUMNS)
        self.assertEqual((row["image"], row["image_bytes"], row["fetch_mb_per_s"]), (None, None, None))
        self.assertEqual((row["fetch_s"], row["apply_s"], row["ready_s"], row["total_s"]), (180, 120, 960, 1800))
        self.assertIn("run 77", err)

    def test_a_server_error_after_the_retries_is_handled_like_any_unreadable_answer(self):
        self.state["jobs_status"] = 503
        row, out, err = self.run_once()
        self.assertEqual((row["run_id"], row["conclusion"], row["total_s"]), (77, "success", None))
        self.assertIn("run 77", err)

    def test_a_garbled_job_document_is_also_just_unreadable(self):
        self.state["steps"] = [{"name": "Fetch images", "started_at": "yesterday", "completed_at": "today"}]
        row, out, err = self.run_once()
        self.assertEqual((row["run_id"], row["conclusion"], row["total_s"]), (77, "success", None))
        self.assertIn("run 77", err)


class BlockOrderTests(unittest.TestCase):
    PROFILES = ["prebuilt", "clean"]

    def test_without_a_seed_every_repeat_keeps_the_order_given(self):
        self.assertEqual(exp.block_orders(self.PROFILES, 3), [self.PROFILES] * 3)

    def test_with_a_seed_every_repeat_holds_each_profile_once_and_the_same_seed_gives_the_same_orders(self):
        blocks = exp.block_orders(self.PROFILES, 12, seed=7)
        self.assertEqual(blocks, exp.block_orders(self.PROFILES, 12, seed=7))
        self.assertEqual([sorted(block) for block in blocks], [sorted(self.PROFILES)] * 12)

    def test_a_seed_changes_the_order_inside_some_repeats_and_another_seed_gives_other_orders(self):
        blocks = exp.block_orders(self.PROFILES, 12, seed=7)
        self.assertIn(["clean", "prebuilt"], blocks)
        self.assertIn(self.PROFILES, blocks)
        self.assertNotEqual(blocks, exp.block_orders(self.PROFILES, 12, seed=8))

    def test_the_orders_are_balanced_so_each_profile_goes_first_equally_often(self):
        for profiles, repeat in ((self.PROFILES, 12), (["a", "b", "c"], 9), (["a", "b", "c"], 12)):
            for seed in (1, 2, 3):
                with self.subTest(profiles=profiles, repeat=repeat, seed=seed):
                    first = [block[0] for block in exp.block_orders(profiles, repeat, seed=seed)]
                    self.assertEqual({name: first.count(name) for name in profiles}, {name: repeat // len(profiles) for name in profiles})

    def test_the_input_list_is_not_changed(self):
        profiles = list(self.PROFILES)
        exp.block_orders(profiles, 12, seed=7)
        self.assertEqual(profiles, self.PROFILES)


class MainTests(unittest.TestCase):
    """Exit codes: 0 all runs succeeded, 1 a run did not succeed, 2 the series could not be run (setup or API trouble)."""
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.token = self.directory / "token.env"
        self.token.write_text("GITHUB_ACTIONS_TOKEN=abc123\n")
        self.token.chmod(0o600)
        self.key = self.directory / "key.pub"
        self.key.write_text(PUBLIC_KEY + "\n")
        self.results = self.directory / "results.jsonl"

    def main(self, api_base="http://127.0.0.1:9", **files):
        argv = ["--profile", "prebuilt", "--repo", REPO, "--api-base", api_base, "--results", str(self.results),
                "--token-file", str(files.get("token", self.token)), "--pubkey-file", str(files.get("key", self.key))]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = exp.main(argv)
            except SystemExit as stop:
                code = stop.code
        return code, out.getvalue(), err.getvalue()

    def assert_one_line_exit_2(self, **kwargs):
        code, out, err = self.main(**kwargs)
        self.assertEqual(code, 2)
        self.assertEqual(len(err.strip().splitlines()), 1, err)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("abc123", err)
        self.assertFalse(self.results.exists())

    def test_a_missing_token_file_is_a_setup_error(self):
        self.assert_one_line_exit_2(token=self.directory / "missing.env")

    def test_a_token_file_that_is_not_private_is_a_setup_error(self):
        self.token.chmod(0o644)
        self.assert_one_line_exit_2()

    def test_a_token_file_that_is_not_text_is_a_setup_error(self):
        self.token.write_bytes(b"\xff\xfe\x00GITHUB_ACTIONS_TOKEN=abc123\n")
        self.assert_one_line_exit_2()

    def test_a_missing_public_key_file_is_a_setup_error(self):
        self.assert_one_line_exit_2(key=self.directory / "missing.pub")

    def test_a_public_key_file_without_an_ed25519_key_is_a_setup_error(self):
        self.key.write_text("this is not a public key\n")
        self.assert_one_line_exit_2()

    def test_an_api_base_that_is_not_github_is_a_setup_error(self):
        self.assert_one_line_exit_2(api_base="https://evil.example")

    def test_a_results_file_that_cannot_be_written_is_found_out_before_anything_is_dispatched(self):
        state, base = self.serve_run()
        self.results = self.directory / "no-such-directory" / "results.jsonl"
        code, out, err = self.main(api_base=base)
        self.assertEqual(code, 2)
        self.assertEqual(len(err.strip().splitlines()), 1, err)
        self.assertEqual(state["posts"], [])

    def dispatched_profiles(self, *extra):
        calls = []

        def run_once(api, repo, ref, profile, public_key, **options):
            calls.append(profile)
            return exp.make_row(profile, 100 + len(calls), "success", {"fetch": 1, "apply": 2, "provision": 3, "gate": 4, "destroy": 5, "job": 6}, {})

        argv = ["--profile", "prebuilt", "--profile", "clean", "--repeat", "6", "--repo", REPO, "--results", str(self.results),
                "--token-file", str(self.token), "--pubkey-file", str(self.key), *extra]
        with mock.patch.object(exp, "run_once", side_effect=run_once), contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            code = exp.main(argv)
        self.assertEqual(code, 0)
        return calls, out.getvalue()

    def test_the_series_keeps_the_order_given_unless_a_shuffle_seed_is_set(self):
        calls, out = self.dispatched_profiles()
        self.assertEqual(calls, ["prebuilt", "clean"] * 6)
        self.assertNotIn("order:", out)

    def test_a_shuffle_seed_orders_the_runs_by_block_and_prints_the_order_before_the_table(self):
        calls, out = self.dispatched_profiles("--shuffle-seed", "7")
        blocks = exp.block_orders(["prebuilt", "clean"], 6, seed=7)
        self.assertEqual(calls, [profile for block in blocks for profile in block])
        self.assertIn("order: " + " | ".join(" ".join(block) for block in blocks), out)
        self.assertEqual(len(self.results.read_text().splitlines()), 12)

    def test_every_row_written_names_its_series_and_block_after_the_thesis_columns(self):
        calls, _ = self.dispatched_profiles("--shuffle-seed", "7")
        rows = [json.loads(line) for line in self.results.read_text().splitlines()]
        stamps = {row["series"] for row in rows}
        self.assertEqual(len(stamps), 1)
        self.assertTrue(re.fullmatch(r"\d{8}T\d{6}Z", stamps.pop()) is not None, "a UTC stamp")
        self.assertEqual([row["block"] for row in rows], [number for number in range(1, 7) for _ in range(2)])
        self.assertEqual([row["profile"] for row in rows], calls)
        self.assertEqual(list(rows[0])[:len(COLUMNS)], COLUMNS)

    def serve_run(self, **state):
        server_state = new_state()
        server_state.update(polls_to_finish=1, **state)
        server = fake_github(self, server_state)
        return server_state, "http://127.0.0.1:%d" % server.server_address[1]

    def test_a_succeeded_run_without_readable_timings_still_writes_its_row_and_exits_0(self):
        state, base = self.serve_run(jobs_status=410)
        with mock.patch.object(exp, "find_run", return_value=77):
            code, out, err = self.main(api_base=base)
        self.assertEqual(code, 0, err)
        row = json.loads(self.results.read_text())
        self.assertEqual(list(row), COLUMNS + ["series", "block"])
        self.assertEqual((row["run_id"], row["conclusion"], row["total_s"]), (77, "success", None))
        self.assertIn("run 77", err)
        self.assertIn("77", out)

    def test_a_failed_run_without_readable_timings_still_writes_its_row_and_exits_1(self):
        state, base = self.serve_run(jobs_status=410, conclusion="failure")
        with mock.patch.object(exp, "find_run", return_value=77):
            code, out, err = self.main(api_base=base)
        self.assertEqual(code, 1, err)
        row = json.loads(self.results.read_text())
        self.assertEqual((row["run_id"], row["conclusion"], row["total_s"]), (77, "failure", None))
        self.assertIn("run 77 did not succeed", err)


if __name__ == "__main__":
    unittest.main()
