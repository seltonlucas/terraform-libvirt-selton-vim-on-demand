import base64
import contextlib
import datetime
import http.server
import io
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import unittest
from unittest import mock
import zipfile

from scripts import odim_chain as chain
from tests import support

TOKEN = "SYNTHETIC_TOKEN_VALUE"
KEY = "ssh-ed25519 " + "A" * 68 + " test@host"
PARAMS = b"vld:\n  - name: mgmtnet\n    vim-network-name: internal\n"
P1, P2 = "owner/vim", "owner/core"
P1_SHA, P2_SHA, BLOB = "a" * 40, "b" * 40, "c" * 40
IMAGE = {"name": "odim-packer-focal-20261130.qcow2", "bytes": 3148939264, "mb_per_s": 52.5}
# (name, start, end) in seconds after the chain was requested. P1 is ready after 616 s and hands over at 640; P2 starts at 645.
P1_STEPS = [("Check out the repository", 4, 10), ("Fetch images", 20, 77), ("Apply Terraform", 80, 556), ("Provision the target node", 556, 556),
            ("Wait for Kubernetes readiness", 556, 639), ("Hand over to the core", 640, 645), ("Upload the evidence", 645, 655), ("Destroy after the run", 656, 656)]
P2_STEPS = [("Check out the repository", 650, 655), ("Wait for Kubernetes readiness", 660, 698), ("Get an OSM token", 698, 705), ("Onboard the Helm repository and descriptors", 705, 718),
            ("Register the VIM", 718, 724), ("Get the kubeconfig", 724, 729), ("Register the cluster", 729, 794), ("Write the NS config", 794, 795),
            ("Create the network service", 795, 802), ("Monitor NS readiness", 802, 1090), ("List deployment pods", 1090, 1096), ("Upload readiness evidence", 1096, 1100)]


class Lab:
    """A scripted GitHub: the two repositories, the pipelines and the workflows that clean up. Every run is complete when first read."""

    def __init__(self, testcase, **options):
        self.options = {"p1": "success", "p2": "success", "handoff": True, "teardown": "success", "cleanup": "success", "attempt": 1, "post_status": 204, "tamper": None}
        self.options.update(options)
        self.base = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
        self.cursor = 0
        self.runs = {P1: [], P2: []}
        self.detail = {}
        self.posts = []
        self.contents_refs = []
        self.authorizations = set()
        self.ids = iter(range(9000, 10000))
        self.calls = {}
        self.server = support.serve_http(testcase, self._handler())
        self.url = support.base_url(self.server)

    def outcome(self, key):
        """The conclusion of the next run of a workflow: a string, or a list with one conclusion per run (the last one repeats)."""
        value = self.options[key]
        if isinstance(value, str):
            return value
        self.calls[key] = self.calls.get(key, 0) + 1
        return value[min(self.calls[key], len(value)) - 1]

    def at(self, offset):
        return (self.base + datetime.timedelta(seconds=self.cursor + offset)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def add(self, repo, name, created, began, ended, conclusion, steps, sha):
        run_id = next(self.ids)
        self.runs[repo].insert(0, {"id": run_id, "name": name, "event": "workflow_dispatch", "status": "completed", "conclusion": conclusion, "created_at": self.at(created),
                                   "updated_at": self.at(ended), "head_branch": "main", "head_sha": sha, "run_attempt": self.options["attempt"]})
        job_steps = [{"name": step, "status": "completed", "conclusion": "success", "number": number, "started_at": self.at(start), "completed_at": self.at(end)} for number, (step, start, end) in enumerate(steps, 1)]
        self.detail[(repo, run_id)] = {"job": {"started_at": self.at(began), "completed_at": self.at(ended), "conclusion": conclusion, "steps": job_steps}, "files": None}
        return run_id

    def post(self, repo, workflow, ref, inputs):
        self.posts.append((repo, workflow, ref, inputs))
        if self.options["post_status"] != 204:
            return self.options["post_status"]
        if workflow == "ondemand.yaml":
            self.chain(inputs["experiment_id"])
        elif workflow == "teardown.yaml":
            self.add(repo, "OSM teardown %s %s" % (inputs["mode"], inputs["cluster_name"]), 5, 8, 150, self.outcome("teardown"), [], P2_SHA)
            self.cursor += 170
        else:
            self.add(repo, "ODIM-cleanup-%s-%s" % (inputs["group"], inputs["mode"]), 5, 8, 70, self.outcome("cleanup"), [], P1_SHA)
            self.cursor += 90
        return 204

    def chain(self, experiment_id):
        p1_result, p2_result = self.outcome("p1"), self.outcome("p2")
        first = self.add(P1, "ODIM-VIM-" + experiment_id, 0, 4, 656, p1_result, P1_STEPS, P1_SHA)
        second = None
        if p1_result == "success" and self.options["handoff"]:
            second = self.add(P2, "ODIM-" + experiment_id, 645, 648, 1100, p2_result, P2_STEPS, P2_SHA)
        files1 = {"dispatch.json": {"status": "accepted", "read_back_verified": True, "workflow_run_id": second, "experiment_id": experiment_id}, "image-fetch.json": {"images": [IMAGE]}}
        files2 = {"ns-readiness.json": {"status": "ready", "ready": True, "experiment_id": experiment_id, "upstream_run_id": str(first), "elapsed_s": 288.404},
                  "cluster-readiness.json": {"status": "ready", "ready": True, "experiment_id": experiment_id, "upstream_run_id": str(first)}}
        if self.options["tamper"]:
            self.options["tamper"](files1, files2)
        self.detail[(P1, first)]["files"] = files1
        if second:
            self.detail[(P2, second)]["files"] = files2
        self.cursor += 1110 if second else 670

    def _handler(self):
        lab = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self, status, body=b""):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def json(self, data):
                self.reply(200, json.dumps(data).encode())

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"null")
                lab.authorizations.add(self.headers.get("Authorization"))
                match = re.fullmatch(r"/repos/([^/]+/[^/]+)/actions/workflows/([^/]+)/dispatches", self.path)
                self.reply(lab.post(match.group(1), match.group(2), body["ref"], body["inputs"]))

            def do_GET(self):
                path, _, query = self.path.partition("?")
                lab.authorizations.add(self.headers.get("Authorization"))
                if match := re.fullmatch(r"/repos/([^/]+/[^/]+)/actions/runs", path):
                    return self.json({"workflow_runs": lab.runs[match.group(1)]})
                if match := re.fullmatch(r"/repos/([^/]+/[^/]+)/actions/runs/(\d+)", path):
                    return self.json(next(run for run in lab.runs[match.group(1)] if run["id"] == int(match.group(2))))
                if match := re.fullmatch(r"/repos/([^/]+/[^/]+)/actions/runs/(\d+)/jobs", path):
                    return self.json({"jobs": [lab.detail[(match.group(1), int(match.group(2)))]["job"]]})
                if match := re.fullmatch(r"/repos/([^/]+/[^/]+)/actions/runs/(\d+)/artifacts", path):
                    run_id = int(match.group(2))
                    files = lab.detail[(match.group(1), run_id)]["files"]
                    return self.json({"artifacts": [{"name": "readiness-%d-1" % run_id, "archive_download_url": "%s/zip/%s/%d" % (lab.url, match.group(1), run_id)}] if files else []})
                if match := re.fullmatch(r"/zip/([^/]+/[^/]+)/(\d+)", path):
                    buffer = io.BytesIO()
                    with zipfile.ZipFile(buffer, "w") as archive:
                        for name, document in lab.detail[(match.group(1), int(match.group(2)))]["files"].items():
                            archive.writestr(name, json.dumps(document))
                    return self.reply(200, buffer.getvalue())
                if match := re.fullmatch(r"/repos/([^/]+/[^/]+)/commits/(.+)", path):
                    return self.json({"sha": P1_SHA if match.group(1) == P1 else P2_SHA})
                if match := re.fullmatch(r"/repos/([^/]+/[^/]+)/contents/(.+)", path):
                    lab.contents_refs.append((match.group(2), query))
                    encoded = base64.encodebytes(PARAMS).decode()
                    return self.json({"encoding": "base64", "content": encoded, "sha": BLOB})
                self.reply(404)

            def log_message(self, *args):
                pass

        return Handler


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.token = self.dir / "token.env"
        self.token.write_text("GITHUB_ACTIONS_TOKEN=%s\n" % TOKEN)
        os.chmod(self.token, 0o600)
        self.key = self.dir / "key.pub"
        self.key.write_text(KEY + "\n")
        self.results = self.dir / "results.jsonl"
        sleeper = mock.patch("time.sleep")
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)
        pause = mock.patch.object(chain, "HOUSEKEEPING_PAUSE_S", 123)
        pause.start()
        self.addCleanup(pause.stop)

    def lab(self, **options):
        return Lab(self, **options)

    def run_main(self, lab, *extra):
        argv = ["--api-base", lab.url, "--token-file", str(self.token), "--pubkey-file", str(self.key), "--p1-repo", P1, "--p2-repo", P2, "--results", str(self.results)] + list(extra)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = chain.main(argv)
        return code, out.getvalue(), err.getvalue()

    def read(self, path):
        path = Path(path)
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []

    def housekeeping_path(self):
        return self.results.with_suffix(".housekeeping.jsonl")

    def pauses(self):
        """The pauses between housekeeping tries that the runner asked for (123 s here; every other sleep is a polling delay)."""
        return [call.args[0] for call in self.sleep.call_args_list if call.args == (123,)]


class ChainTests(Case):
    def test_one_chain_gives_every_time_and_is_cleaned_up(self):
        lab = self.lab()
        code, out, err = self.run_main(lab)
        self.assertEqual((code, err), (0, ""))
        (row,) = self.read(self.results)
        expected = {"profile": "prebuilt", "conclusion": "success", "evidence": "ok", "block": 1, "p1_sha": P1_SHA, "p2_sha": P2_SHA, "p1_attempt": 1, "p2_attempt": 1,
                    "image": IMAGE["name"], "image_bytes": IMAGE["bytes"], "fetch_mb_per_s": 52.5,
                    "fetch_s": 57, "apply_s": 476, "provision_s": 0, "gate_s": 83, "p1_ready_s": 616, "handover_s": 5, "p1_job_s": 652,
                    "p2_gate_s": 38, "p2_setup_s": 31, "p2_register_s": 65, "p2_create_s": 8, "p2_monitor_s": 288, "p2_job_s": 452, "ns_elapsed_s": 288.4,
                    "sum_jobs_s": 1104, "wall_s": 1100, "ns_ready_wall_s": 1090}
        for key, value in expected.items():
            self.assertEqual(row[key], value, key)
        self.assertEqual(row["p2_steps"]["Monitor NS readiness"], 288)
        self.assertEqual(row["p1_steps"]["Fetch images"], 57)
        self.assertRegex(row["experiment_id"], r"^chain-prebuilt-\d{8}t\d{6}-1$")
        (record,) = self.read(self.housekeeping_path())
        self.assertEqual((record["teardown_conclusion"], record["cleanup_conclusion"], record.get("failed")), ("success", "success", None))
        self.assertEqual((record["teardown_s"], record["cleanup_s"]), (150 - 5, 70 - 5))
        self.assertIn("1104", out)

    def test_what_is_dispatched_where(self):
        lab = self.lab()
        self.assertEqual(self.run_main(lab)[0], 0)
        self.assertEqual([(repo, workflow, ref) for repo, workflow, ref, _ in lab.posts], [(P1, "ondemand.yaml", "main"), (P2, "teardown.yaml", "main"), (P1, "cleanup.yaml", "main")])
        chain_inputs, teardown, cleanup = (inputs for *_, inputs in lab.posts)
        self.assertEqual(chain_inputs["core"], "free5gc")
        self.assertEqual(base64.b64decode(chain_inputs["config_base64"]), PARAMS)
        self.assertEqual((chain_inputs["destroy_after"], chain_inputs["provision_guest"], chain_inputs["cluster_name"]), ("false", "false", "cp"))
        self.assertIn("vcpus=4", chain_inputs["terraform_variables"])
        self.assertNotIn("core_ref", chain_inputs)
        self.assertEqual(teardown, {"mode": "apply", "cluster_name": "cp", "confirm": "cp", "remove_catalogue": "true", "wait_seconds": "300"})
        self.assertEqual(cleanup, {"group": "cp", "mode": "apply", "confirm": "cp"})
        self.assertEqual(lab.contents_refs, [("free5gc/free5gc/params.yaml", "ref=" + P2_SHA)])

    def test_a_check_reads_what_the_series_needs_and_dispatches_nothing(self):
        lab = self.lab()
        code, out, err = self.run_main(lab, "--repeat", "20", "--check")
        self.assertEqual((code, err, lab.posts), (0, "", []))
        self.assertIn("P1 %s at %s; P2 %s at %s" % (P1, P1_SHA[:12], P2, P2_SHA[:12]), out)
        self.assertIn("check passed; nothing was dispatched", out)
        self.assertEqual(lab.contents_refs, [("free5gc/free5gc/params.yaml", "ref=" + P2_SHA)])
        self.assertEqual(self.read(self.results), [])

    def test_a_branch_of_the_core_is_passed_on_and_its_parameters_are_read_there(self):
        lab = self.lab()
        self.assertEqual(self.run_main(lab, "--core-ref", "feature")[0], 0)
        self.assertEqual(lab.posts[0][3]["core_ref"], "feature")

    def test_the_clean_profile_provisions_the_guest(self):
        lab = self.lab()
        self.assertEqual(self.run_main(lab, "--profile", "clean")[0], 0)
        self.assertEqual(lab.posts[0][3]["provision_guest"], "true")

    def test_two_chains_are_cleaned_up_one_after_the_other(self):
        lab = self.lab()
        code, out, err = self.run_main(lab, "--repeat", "2")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([workflow for _, workflow, _, _ in lab.posts], ["ondemand.yaml", "teardown.yaml", "cleanup.yaml"] * 2)
        rows = self.read(self.results)
        self.assertEqual([row["block"] for row in rows], [1, 2])
        self.assertEqual(len({row["experiment_id"] for row in rows}), 2)
        self.assertEqual(len({row["series"] for row in rows}), 1)
        self.assertEqual(len(self.read(self.housekeeping_path())), 2)

    def test_a_failed_p1_is_kept_its_lab_is_emptied_and_the_series_goes_on(self):
        lab = self.lab(p1=["failure", "success"])
        code, out, err = self.run_main(lab, "--repeat", "2")
        self.assertEqual((code, err), (0, ""))
        first, second = self.read(self.results)
        self.assertEqual((first["conclusion"], first["evidence"], first["p2_run_id"], first["block"]), ("p1_failure", "n/a", None, 1))
        self.assertEqual((second["conclusion"], second["block"]), ("success", 2))
        self.assertEqual([workflow for _, workflow, _, _ in lab.posts], ["ondemand.yaml", "teardown.yaml", "cleanup.yaml"] * 2)
        self.assertEqual([(record["block"], record["chain"]) for record in self.read(self.housekeeping_path())], [(1, "p1_failure"), (2, "success")])
        self.assertTrue("1 failed in a row" in out, "the failure is announced")

    def test_two_failed_chains_in_a_row_stop_the_series_after_emptying_the_lab(self):
        lab = self.lab(p2="failure")
        code, out, err = self.run_main(lab, "--repeat", "5")
        self.assertEqual(code, 1)
        self.assertEqual([row["conclusion"] for row in self.read(self.results)], ["p2_failure", "p2_failure"])
        self.assertEqual(len(self.read(self.housekeeping_path())), 2)
        self.assertEqual([workflow for _, workflow, _, _ in lab.posts], ["ondemand.yaml", "teardown.yaml", "cleanup.yaml"] * 2)
        self.assertTrue("2 chains failed in a row" in err, "the stop is explained")

    def test_a_success_between_two_failures_resets_the_count(self):
        lab = self.lab(p2=["failure", "success", "failure", "success"])
        self.assertEqual(self.run_main(lab, "--repeat", "4")[0], 0)
        self.assertEqual([row["conclusion"] for row in self.read(self.results)], ["p2_failure", "success", "p2_failure", "success"])

    def test_the_limit_of_failed_chains_in_a_row_can_be_set(self):
        self.assertEqual(self.run_main(self.lab(p2="failure"), "--repeat", "5", "--max-failed-in-a-row", "3")[0], 1)
        self.assertEqual(len(self.read(self.results)), 3)
        lab = self.lab(p2=["failure", "success"])
        self.results.write_text("")
        self.housekeeping_path().write_text("")
        self.assertEqual(self.run_main(lab, "--repeat", "5", "--max-failed-in-a-row", "1")[0], 1)
        self.assertEqual([row["conclusion"] for row in self.read(self.results)], ["p2_failure"])
        self.assertEqual(len(self.read(self.housekeeping_path())), 1)

    def test_a_chain_that_is_not_a_plain_failure_stops_without_emptying_the_lab(self):
        for label, options in (("a cancelled P1", {"p1": "cancelled"}), ("a cancelled P2", {"p2": "cancelled"})):
            with self.subTest(label):
                self.results.write_text("")
                self.housekeeping_path().write_text("")
                lab = self.lab(**options)
                self.assertEqual(self.run_main(lab, "--repeat", "3")[0], 1)
                self.assertEqual(len(self.read(self.results)), 1)
                self.assertEqual(self.read(self.housekeeping_path()), [])
                self.assertEqual(len(lab.posts), 1)

    def test_a_handoff_that_never_appears_stops_the_series(self):
        lab = self.lab(handoff=False)
        code, out, err = self.run_main(lab, "--repeat", "2")
        self.assertEqual(code, 1)
        (row,) = self.read(self.results)
        self.assertEqual(row["conclusion"], "no_handoff")
        self.assertEqual(len(lab.posts), 1)

    def test_evidence_of_another_chain_stops_the_series(self):
        def tamper(files1, files2):
            files2["ns-readiness.json"]["experiment_id"] = "chain-prebuilt-other"
        lab = self.lab(tamper=tamper)
        code, out, err = self.run_main(lab, "--repeat", "2")
        self.assertEqual(code, 1)
        (row,) = self.read(self.results)
        self.assertEqual(row["conclusion"], "success")
        self.assertIn("ns-readiness.json is not a ready report of this chain", row["evidence"])
        self.assertEqual(len(lab.posts), 1)

    def test_a_handoff_record_that_names_another_run_is_not_accepted(self):
        def tamper(files1, files2):
            files1["dispatch.json"]["workflow_run_id"] = 1
        lab = self.lab(tamper=tamper)
        self.assertEqual(self.run_main(lab)[0], 1)
        self.assertIn("handoff record", self.read(self.results)[0]["evidence"])

    def test_missing_evidence_is_not_taken_for_ready(self):
        def tamper(files1, files2):
            del files2["cluster-readiness.json"]
        lab = self.lab(tamper=tamper)
        self.assertEqual(self.run_main(lab)[0], 1)
        self.assertEqual(self.read(self.results)[0]["evidence"], "cluster-readiness.json could not be read")

    def test_a_run_that_was_run_again_is_not_accepted(self):
        lab = self.lab(attempt=2)
        self.assertEqual(self.run_main(lab)[0], 1)
        self.assertIn("re-run", self.read(self.results)[0]["evidence"])

    def test_a_teardown_that_fails_every_try_keeps_the_row_and_stops_before_the_cleanup(self):
        lab = self.lab(teardown="failure")
        code, out, err = self.run_main(lab, "--repeat", "2")
        self.assertEqual(code, 1)
        self.assertEqual(len(self.read(self.results)), 1)
        (record,) = self.read(self.housekeeping_path())
        self.assertEqual((record["failed"], record["teardown_conclusion"], "cleanup_run_id" in record), ("teardown", "failure", False))
        self.assertEqual([entry["conclusion"] for entry in record["teardown_tries"]], ["failure", "failure", "failure"])
        self.assertEqual([workflow for _, workflow, _, _ in lab.posts], ["ondemand.yaml", "teardown.yaml", "teardown.yaml", "teardown.yaml"])
        self.assertEqual(self.pauses(), [123, 123], "a pause before each new try, none after the last one")

    def test_a_teardown_that_fails_once_is_run_again_and_the_series_goes_on(self):
        lab = self.lab(teardown=["failure", "success"])
        code, out, err = self.run_main(lab, "--repeat", "2")
        self.assertEqual(code, 0)
        self.assertEqual([workflow for _, workflow, _, _ in lab.posts], ["ondemand.yaml", "teardown.yaml", "teardown.yaml", "cleanup.yaml", "ondemand.yaml", "teardown.yaml", "cleanup.yaml"])
        first, second = self.read(self.housekeeping_path())
        self.assertEqual((first["teardown_conclusion"], first.get("failed")), ("success", None))
        self.assertEqual([entry["conclusion"] for entry in first["teardown_tries"]], ["failure", "success"])
        self.assertEqual(first["teardown_tries"][-1]["run_id"], first["teardown_run_id"])
        self.assertNotEqual(first["teardown_tries"][0]["run_id"], first["teardown_run_id"])
        self.assertNotIn("teardown_tries", second)
        self.assertEqual(lab.posts[1][3], lab.posts[2][3])
        self.assertEqual(self.pauses(), [123])

    def test_a_teardown_that_fails_twice_is_run_a_third_time_after_a_pause_each_time(self):
        lab = self.lab(teardown=["failure", "failure", "success"])
        code, out, err = self.run_main(lab)
        self.assertEqual(code, 0)
        (record,) = self.read(self.housekeeping_path())
        self.assertEqual([entry["conclusion"] for entry in record["teardown_tries"]], ["failure", "failure", "success"])
        self.assertEqual((record["teardown_conclusion"], record.get("failed")), ("success", None))
        self.assertEqual(record["teardown_run_id"], record["teardown_tries"][-1]["run_id"])
        self.assertEqual([workflow for _, workflow, _, _ in lab.posts], ["ondemand.yaml", "teardown.yaml", "teardown.yaml", "teardown.yaml", "cleanup.yaml"])
        self.assertEqual(self.pauses(), [123, 123])
        self.assertTrue("teardown: pausing 123 s before try 3 of 3" in out and "(try 3)" in out and "(try 2)" in out, out)

    def test_a_step_that_succeeds_at_once_is_not_delayed(self):
        self.assertEqual(self.run_main(self.lab(), "--repeat", "2")[0], 0)
        self.assertEqual(self.pauses(), [])

    def test_a_cleanup_that_fails_once_is_run_again(self):
        lab = self.lab(cleanup=["failure", "success"])
        self.assertEqual(self.run_main(lab)[0], 0)
        (record,) = self.read(self.housekeeping_path())
        self.assertEqual((record["cleanup_conclusion"], record.get("failed"), len(record["cleanup_tries"])), ("success", None, 2))
        self.assertEqual(self.pauses(), [123])
        self.assertEqual([workflow for _, workflow, _, _ in lab.posts], ["ondemand.yaml", "teardown.yaml", "cleanup.yaml", "cleanup.yaml"])

    def test_a_cleanup_that_fails_every_try_stops_the_series(self):
        lab = self.lab(cleanup="failure")
        self.assertEqual(self.run_main(lab, "--repeat", "2")[0], 1)
        (record,) = self.read(self.housekeeping_path())
        self.assertEqual((record["failed"], len(record["cleanup_tries"])), ("cleanup", 3))
        self.assertEqual([workflow for _, workflow, _, _ in lab.posts], ["ondemand.yaml", "teardown.yaml", "cleanup.yaml", "cleanup.yaml", "cleanup.yaml"])
        self.assertEqual(self.pauses(), [123, 123])

    def test_a_dispatch_that_fails_is_not_repeated(self):
        lab = self.lab(post_status=500)
        code, out, err = self.run_main(lab)
        self.assertEqual(code, 2)
        self.assertEqual(len(lab.posts), 1)
        self.assertEqual(self.read(self.results), [])

    def test_rows_already_in_the_file_stop_the_series_before_anything_starts(self):
        self.results.write_text('{"old": true}\n')
        lab = self.lab()
        code, out, err = self.run_main(lab)
        self.assertEqual(code, 2)
        self.assertIn("already has rows", err)
        self.assertEqual(lab.posts, [])

    def test_the_token_is_sent_to_the_api_and_written_nowhere(self):
        lab = self.lab()
        code, out, err = self.run_main(lab)
        self.assertEqual(lab.authorizations, {"Bearer " + TOKEN})
        for text in (out, err, self.results.read_text(), self.housekeeping_path().read_text()):
            self.assertNotIn(TOKEN, text)


class ResumeTests(Case):
    def stopped_series(self):
        """Two chains whose second teardown fails twice: the state a series is left in when the lab needs a hand."""
        lab = self.lab(teardown=["success", "failure"])
        self.assertEqual(self.run_main(lab, "--repeat", "2")[0], 1)
        return lab

    def test_a_stopped_series_continues_in_the_same_files_once_the_lab_is_recovered(self):
        self.stopped_series()
        lab = self.lab()
        code, out, err = self.run_main(lab, "--resume", "--recovered", "--repeat", "2")
        self.assertEqual((code, err), (0, ""))
        rows = self.read(self.results)
        self.assertEqual([row["block"] for row in rows], [1, 2, 3, 4])
        self.assertEqual(len({row["series"] for row in rows}), 1)
        self.assertEqual(len({row["experiment_id"] for row in rows}), 4)
        self.assertRegex(rows[2]["experiment_id"], r"-3$")
        records = self.read(self.housekeeping_path())
        self.assertEqual([record["block"] for record in records], [1, 2, 3, 4])
        self.assertEqual([bool(record.get("failed")) for record in records], [False, True, False, False])
        self.assertEqual({record["series"] for record in records}, {rows[0]["series"]})
        self.assertIn("chain 3 of 4", out)
        self.assertIn("resuming the series %s at chain 3" % rows[0]["series"], out)
        self.assertEqual([workflow for _, workflow, _, _ in lab.posts], ["ondemand.yaml", "teardown.yaml", "cleanup.yaml"] * 2)

    def test_resume_needs_the_recovered_flag_when_the_last_cleanup_did_not_finish(self):
        self.stopped_series()
        lab = self.lab()
        code, out, err = self.run_main(lab, "--resume")
        self.assertEqual(code, 2)
        self.assertTrue("did not finish" in err, "the refusal names the unfinished cleanup")
        self.assertEqual(lab.posts, [])

    def test_a_finished_chain_resumes_without_a_flag_and_recovered_is_refused(self):
        self.assertEqual(self.run_main(self.lab(), "--repeat", "2")[0], 0)
        lab = self.lab()
        code, out, err = self.run_main(lab, "--resume", "--recovered", "--check")
        self.assertEqual(code, 2)
        self.assertTrue("only for a series whose last cleanup did not finish" in err, "the flag is refused")
        code, out, err = self.run_main(lab, "--resume", "--check")
        self.assertEqual((code, lab.posts), (0, []))
        self.assertTrue("at chain 3" in out and "nothing was dispatched" in out, "the check names the next chain")

    def failed_series(self):
        """One chain whose P2 failed and whose lab the runner emptied: how a series is left when it ends or stops on a failed chain."""
        lab = self.lab(p2="failure")
        self.assertEqual(self.run_main(lab, "--repeat", "1")[0], 0)
        return lab

    def test_resume_after_a_failed_chain_needs_accept_failed(self):
        self.failed_series()
        lab = self.lab()
        code, out, err = self.run_main(lab, "--resume")
        self.assertEqual((code, lab.posts), (2, []))
        self.assertTrue("--accept-failed" in err, "the refusal names the flag")

    def test_accept_failed_continues_after_a_failed_chain_whose_lab_is_empty(self):
        self.failed_series()
        lab = self.lab()
        code, out, err = self.run_main(lab, "--resume", "--accept-failed")
        self.assertEqual((code, err), (0, ""))
        rows = self.read(self.results)
        self.assertEqual([(row["block"], row["conclusion"]) for row in rows], [(1, "p2_failure"), (2, "success")])
        self.assertEqual(len({row["series"] for row in rows}), 1)
        self.assertEqual([workflow for _, workflow, _, _ in lab.posts], ["ondemand.yaml", "teardown.yaml", "cleanup.yaml"])

    def test_the_runner_empties_the_lab_of_a_failed_chain_first_when_nobody_did(self):
        self.failed_series()
        self.housekeeping_path().write_text("")  # the runner of an older version stopped before it emptied the lab
        lab = self.lab()
        code, out, err = self.run_main(lab, "--resume", "--accept-failed")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([workflow for _, workflow, _, _ in lab.posts], ["teardown.yaml", "cleanup.yaml", "ondemand.yaml", "teardown.yaml", "cleanup.yaml"])
        self.assertEqual([(record["block"], record["chain"]) for record in self.read(self.housekeeping_path())], [(1, "p2_failure"), (2, "success")])
        self.assertTrue("emptying it before the next chain" in out, "the first step is announced")

    def test_a_check_names_the_lab_that_will_be_emptied_first_and_dispatches_nothing(self):
        self.failed_series()
        self.housekeeping_path().write_text("")
        lab = self.lab()
        code, out, err = self.run_main(lab, "--resume", "--accept-failed", "--check")
        self.assertEqual((code, lab.posts), (0, []))
        self.assertTrue("the lab of the failed chain 1 is emptied first" in out, "the check says what will happen")

    def test_recovered_stands_for_the_runners_housekeeping_of_a_failed_chain(self):
        self.failed_series()
        self.housekeeping_path().write_text("")
        lab = self.lab()
        self.assertEqual(self.run_main(lab, "--resume", "--accept-failed", "--recovered")[0], 0)
        self.assertEqual([workflow for _, workflow, _, _ in lab.posts], ["ondemand.yaml", "teardown.yaml", "cleanup.yaml"])
        self.assertEqual([record["block"] for record in self.read(self.housekeeping_path())], [2])

    def test_recovered_is_refused_for_a_failed_chain_whose_lab_the_runner_emptied(self):
        self.failed_series()
        lab = self.lab()
        code, out, err = self.run_main(lab, "--resume", "--accept-failed", "--recovered")
        self.assertEqual((code, lab.posts), (2, []))
        self.assertTrue("only for a series whose last cleanup did not finish" in err, "nothing is left to recover")

    def test_accept_failed_is_refused_when_the_last_chain_succeeded(self):
        self.assertEqual(self.run_main(self.lab())[0], 0)
        lab = self.lab()
        code, out, err = self.run_main(lab, "--resume", "--accept-failed", "--check")
        self.assertEqual((code, lab.posts), (2, []))
        self.assertTrue("only for a series whose last chain failed" in err, "the flag is refused")

    def test_a_chain_that_is_not_a_plain_failure_is_not_resumable(self):
        self.assertEqual(self.run_main(self.lab(handoff=False))[0], 1)
        lab = self.lab()
        code, out, err = self.run_main(lab, "--resume", "--accept-failed")
        self.assertEqual((code, lab.posts), (2, []))
        self.assertTrue("decide what to do" in err, "a chain without a handoff is the author's decision")

    def test_a_failed_chain_whose_lab_could_not_be_emptied_needs_recovered(self):
        self.assertEqual(self.run_main(self.lab(p2="failure", teardown="failure"))[0], 1)
        (record,) = self.read(self.housekeeping_path())
        self.assertEqual((record["failed"], record["chain"]), ("teardown", "p2_failure"))
        lab = self.lab()
        code, out, err = self.run_main(lab, "--resume", "--accept-failed")
        self.assertEqual((code, lab.posts), (2, []))
        self.assertTrue("did not finish" in err, "the lab must be emptied by hand first")

    def test_failed_chains_are_counted_across_a_resume(self):
        self.failed_series()
        lab = self.lab(p2="failure")
        code, out, err = self.run_main(lab, "--resume", "--accept-failed", "--repeat", "3")
        self.assertEqual(code, 1)
        self.assertEqual([row["block"] for row in self.read(self.results)], [1, 2])
        self.assertTrue("2 chains failed in a row" in err, "the failure before the resume counts")

    def test_accept_failed_goes_with_resume(self):
        with self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()):
            self.run_main(self.lab(), "--accept-failed")
        self.assertEqual(caught.exception.code, 2)

    def test_resume_without_rows_or_with_blocks_out_of_order_is_refused(self):
        for text, message in (("", "nothing to resume"), ('{"block": 1}\n{"block": 3}\n', "not 1 to 2 in order")):
            with self.subTest(message=message):
                self.results.write_text(text)
                self.housekeeping_path().write_text("")
                lab = self.lab()
                code, out, err = self.run_main(lab, "--resume")
                self.assertEqual((code, lab.posts), (2, []))
                self.assertTrue(message in err, "the refusal says why")

    def test_resume_without_a_results_file_is_refused(self):
        lab = self.lab()
        code, out, err = self.run_main(lab, "--resume")
        self.assertEqual((code, lab.posts), (2, []))
        self.assertTrue("cannot read" in err, "the missing file is named")

    def test_recovered_goes_with_resume(self):
        with self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()):
            self.run_main(self.lab(), "--recovered")
        self.assertEqual(caught.exception.code, 2)


class PolicyTests(unittest.TestCase):
    def test_a_step_is_tried_three_times_with_a_pause_that_outlasts_a_quiet_spell_of_the_api(self):
        self.assertEqual(chain.HOUSEKEEPING_TRIES, 3)
        self.assertTrue(120 <= chain.HOUSEKEEPING_PAUSE_S <= 600, chain.HOUSEKEEPING_PAUSE_S)


class PartsTests(unittest.TestCase):
    JOB = {"steps": [{"name": "a", "seconds": 3}, {"name": "b", "seconds": None}, {"name": "c", "seconds": 4}]}

    def test_a_phase_adds_its_steps(self):
        self.assertEqual(chain.phase_seconds(self.JOB, ("a", "c")), 7)

    def test_a_phase_with_a_step_that_is_missing_or_unread_is_unknown_not_zero(self):
        self.assertIsNone(chain.phase_seconds(self.JOB, ("a", "b")))
        self.assertIsNone(chain.phase_seconds(self.JOB, ("a", "zzz")))
        self.assertIsNone(chain.phase_seconds(None, ("a",)))

    def test_the_table_has_a_dash_for_what_was_not_read(self):
        text = chain.format_table([{"block": 1, "conclusion": "success", "p1_run_id": 5, "fetch_s": None}])
        self.assertIn("-", text.splitlines()[1])
        self.assertEqual(text.splitlines()[0].split()[0], "block")


if __name__ == "__main__":
    unittest.main()
