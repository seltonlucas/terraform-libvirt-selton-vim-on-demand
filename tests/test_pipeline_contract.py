import unittest
from pathlib import Path

import yaml

from scripts import odim_experiment, odim_profiles

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
KEY = "ssh-ed25519 " + "A" * 68
INPUT_NAMES = [
    "terraform_variables", "target_cluster_ip", "cluster_name", "config_base64", "core", "core_ref",
    "provision_guest", "experiment_id", "minimum_ready_nodes", "readiness_timeout_s", "cluster_user", "destroy_after",
]
RESULT_COLUMNS = [
    "profile", "run_id", "conclusion", "image", "image_bytes", "fetch_s", "fetch_mb_per_s",
    "apply_s", "provision_s", "gate_s", "ready_s", "destroy_s", "total_s",
]


class PipelineContractTests(unittest.TestCase):
    """What scripts/odim_experiment.py and the dispatch form rely on in ondemand.yaml."""

    @classmethod
    def setUpClass(cls):
        cls.document = yaml.safe_load((WORKFLOWS / odim_experiment.WORKFLOW).read_text(encoding="utf-8"))
        triggers = cls.document.get(True) or cls.document.get("on")  # YAML 1.1 reads the key "on" as a boolean
        cls.inputs = triggers["workflow_dispatch"]["inputs"]
        cls.job = next(iter(cls.document["jobs"].values()))
        cls.step_names = [step.get("name") for step in cls.job["steps"]]

    def test_the_workflow_files_other_tools_name_exist(self):
        self.assertEqual(odim_experiment.WORKFLOW, "ondemand.yaml")
        for name in ("ondemand.yaml", "cleanup.yaml"):
            self.assertTrue((WORKFLOWS / name).is_file(), name)

    def test_the_workflow_has_one_job_because_the_runner_reads_the_first(self):
        self.assertEqual(len(self.document["jobs"]), 1)

    def test_every_timed_step_exists_in_the_workflow_by_exact_name(self):
        missing = sorted(set(odim_experiment.STEPS) - set(self.step_names))
        self.assertEqual(missing, [], "a renamed step turns its timing into 0 in the result rows")

    def test_the_run_name_is_what_find_run_looks_for(self):
        self.assertTrue(self.document["run-name"].startswith("ODIM-VIM-${{ inputs.experiment_id"), self.document["run-name"])

    def test_the_dispatch_form_keeps_the_contract_input_names(self):
        self.assertEqual(sorted(self.inputs), sorted(INPUT_NAMES))

    def test_every_input_the_harness_sends_is_declared_by_the_workflow(self):
        for profile in odim_profiles.PROFILES:
            with self.subTest(profile=profile):
                sent = set(odim_profiles.dispatch_inputs(profile, KEY, "exp-1"))
                self.assertEqual(sorted(sent - set(self.inputs)), [])

    def test_the_evidence_artifact_and_the_fetch_report_the_harness_reads_are_produced(self):
        uploads = [step.get("with", {}) for step in self.job["steps"] if str(step.get("uses", "")).startswith("actions/upload-artifact@")]
        readiness = [upload for upload in uploads if str(upload.get("name", "")).startswith("readiness-")]
        self.assertEqual(len(readiness), 1)
        self.assertEqual(readiness[0]["name"], "readiness-${{ github.run_id }}-${{ github.run_attempt }}")
        self.assertEqual(readiness[0]["path"], "metrics/*.json")
        commands = "\n".join(str(step.get("run", "")) for step in self.job["steps"])
        self.assertIn("--report metrics/image-fetch.json", commands)

    def test_the_result_row_keeps_the_thesis_columns(self):
        timings = {"fetch": 1, "apply": 2, "provision": 3, "gate": 4, "destroy": 5, "job": 6}
        fetch = {"images": [{"name": "a", "bytes": 1, "mb_per_s": 2.0}]}
        row = odim_experiment.make_row("clean", 7, "success", timings, fetch)
        self.assertEqual(list(row), RESULT_COLUMNS)


if __name__ == "__main__":
    unittest.main()
