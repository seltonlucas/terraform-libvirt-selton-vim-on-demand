import io
import json
import os
from pathlib import Path
import http.server
import tempfile
import threading
import unittest
import zipfile

from scripts import odim_experiment as exp

REPO = "owner/pipeline"
TOKEN = "SYNTHETIC_TOKEN_VALUE"


def fake_github(state):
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
                return self._json({"jobs": [{"started_at": "2026-11-30T10:00:00Z", "completed_at": "2026-11-30T10:30:00Z", "steps": state["steps"]}]})
            if path == base + "/runs/77/artifacts":
                url = "http://127.0.0.1:%d/blob/1" % self.server.server_address[1]
                return self._json({"artifacts": [{"name": "performance-report", "archive_download_url": url + "x"}, {"name": "readiness-77-1", "archive_download_url": base_url(self) + base + "/artifacts/9/zip"}]})
            if path == base + "/artifacts/9/zip":
                return self._send(302, b"", [("Location", "http://127.0.0.1:%d/blob/1" % self.server.server_address[1])])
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

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def base_url(handler):
    return "http://127.0.0.1:%d" % handler.server.server_address[1]


def step(name, start, end, conclusion="success"):
    return {"name": name, "status": "completed", "conclusion": conclusion, "started_at": "2026-11-30T10:%s:00Z" % start, "completed_at": "2026-11-30T10:%s:00Z" % end}


def new_state():
    return {"posts": [], "gets": [], "polls": 0,
            "runs": [{"id": 5, "name": "ODIM-VIM-older", "created_at": "2026-11-30T09:00:00Z", "event": "workflow_dispatch"},
                     {"id": 77, "name": "ODIM-VIM-exp-1", "created_at": "2099-01-01T00:00:00Z", "event": "workflow_dispatch"}],
            "steps": [step("Set up job", "00", "01"), step("Fetch images", "01", "04"), step("Terraform Apply", "04", "06"), step("Provision target node", "06", "16"), step("Wait for target Kubernetes readiness", "16", "17"), step("Destroy after the run", "17", "18")],
            "fetch": {"images": [{"name": "odim-packer-focal-20261130.qcow2", "bytes": 3148939264, "seconds": 180.0, "mb_per_s": 17.49, "verified": True}]}}


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        self.state = new_state()
        self.server = fake_github(self.state)
        self.addCleanup(self.server.shutdown)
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
        other = fake_github(other_state)
        self.addCleanup(other.shutdown)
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


if __name__ == "__main__":
    unittest.main()
