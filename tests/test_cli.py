import base64
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class CLITests(unittest.TestCase):
    def test_context_command_writes_private_data_without_logging_it(self):
        self.assertTrue((ROOT / "scripts/odim_ci.py").exists(), "CI command adapter missing")
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source = {"inputs": {"cluster_ip": "192.0.2.10", "cluster_name": "lab", "config_base64": base64.b64encode(b"nsName: test\n").decode()}}
            event = folder / "event.json"
            event.write_text(json.dumps(source))
            context = folder / "context.json"
            env = dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_EVENT_PATH=str(event), GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1", GITHUB_ENV=str(folder / "github.env"))
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "context", "p2"], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(context.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(context.read_text())["experiment_id"], "odim-123")
            self.assertNotIn(source["inputs"]["config_base64"], p.stdout + p.stderr)
            self.assertNotIn(source["inputs"]["config_base64"], (folder / "github.env").read_text())


    def test_gate_exercises_real_cli_with_fake_ssh_only(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            binary = folder / "bin"
            binary.mkdir()
            from tests.test_guard import node
            ssh = binary / "ssh"
            source = "#!/usr/bin/env python3\nimport json,sys\nif \"--raw=/readyz\" in sys.argv[-1]: print(\"ok\")\nelse: print(json.dumps(" + repr({"items": [node()]}) + "))\n"
            ssh.write_text(source)
            ssh.chmod(0o700)
            sshpass = binary / "sshpass"
            sshpass.write_text("#!/usr/bin/env python3\nimport os,sys\nos.execvp(sys.argv[2],sys.argv[2:])\n")
            sshpass.chmod(0o700)
            context = folder / "context.json"
            context.write_text(json.dumps({"stage": "p2", "experiment_id": "synthetic-cli-test", "run_id": "123", "run_attempt": 1, "cluster_ip": "192.0.2.10", "cluster_name": "lab", "cluster_user": "packer", "minimum_ready_nodes": 1, "readiness_timeout_s": 3, "upstream_run_id": "", "upstream_run_attempt": None}))
            report = folder / "readiness.json"
            env = dict(os.environ, PATH=str(binary)+os.pathsep+os.environ["PATH"], SSHPASS="SYNTHETIC_TEST_PASSWORD", GITHUB_ENV=str(folder / "github.env"), GITHUB_OUTPUT=str(folder / "output"))
            env.pop("ODIM_SSH_IDENTITY", None)
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "gate", "--report", str(report), "--interval", "0.01"], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            data = json.loads(report.read_text())
            self.assertEqual(data["status"], "ready")
            self.assertEqual(len(data["observations"]), 3)
            self.assertNotIn("SYNTHETIC_TEST_PASSWORD", report.read_text())
            self.assertIn("ready=true", (folder / "output").read_text())



    def _provision_fixture(self, folder, exit_code, output):
        binary = folder / "bin"
        binary.mkdir()
        ssh = binary / "ssh"
        ssh.write_text("#!/usr/bin/env python3\nimport sys\ncmd = sys.argv[-1]\nif cmd == 'true':\n    sys.exit(0)\nif cmd.startswith('umask 077; cat >'):\n    open(" + repr(str(folder / "uploaded.sh")) + ", 'w').write(sys.stdin.read())\n    sys.exit(0)\nprint(" + repr(output) + ")\nsys.exit(" + str(exit_code) + ")\n")
        ssh.chmod(0o700)
        sshpass = binary / "sshpass"
        sshpass.write_text("#!/usr/bin/env python3\nimport os,sys\nos.execvp(sys.argv[2],sys.argv[2:])\n")
        sshpass.chmod(0o700)
        context = folder / "context.json"
        context.write_text(json.dumps({"stage": "p1", "experiment_id": "synthetic-provision", "run_id": "123", "run_attempt": 1, "cluster_ip": "", "cluster_name": "", "cluster_user": "packer", "minimum_ready_nodes": 1, "readiness_timeout_s": 3, "upstream_run_id": "", "upstream_run_attempt": None})
        )
        output_file = folder / "k8s.json"
        output_file.write_text(json.dumps({"edge": {"domain": [{"address": "192.0.2.10", "name": "edge01"}]}}))
        script = folder / "script.sh"
        script.write_text("echo provisioning\n")
        env = dict(os.environ, PATH=str(binary) + os.pathsep + os.environ["PATH"], SSHPASS="SYNTHETIC_TEST_PASSWORD")
        env.pop("ODIM_SSH_IDENTITY", None)
        return context, output_file, script, env

    def test_provision_runs_the_script_on_the_selected_node_with_fake_ssh_only(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            context, output_file, script, env = self._provision_fixture(folder, 0, "==> step\nPROVISION_OK")
            report = folder / "provision.json"
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "provision", "--script", str(script), "--terraform-output", str(output_file), "--report", str(report), "--timeout", "30", "--ssh-timeout", "5"], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            data = json.loads(report.read_text())
            self.assertEqual(data["status"], "provisioned")
            self.assertEqual(data["phase"], "guest_provisioning")
            self.assertEqual(data["output_tail"][-1], "PROVISION_OK")
            self.assertEqual(len(data["script_sha256"]), 64)
            self.assertEqual((folder / "uploaded.sh").read_text(), "echo provisioning\n")
            self.assertNotIn("SYNTHETIC_TEST_PASSWORD", report.read_text() + p.stdout + p.stderr)

    def test_provision_failure_is_a_failed_step_with_a_retained_report(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            context, output_file, script, env = self._provision_fixture(folder, 7, "boom")
            report = folder / "provision.json"
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "provision", "--script", str(script), "--terraform-output", str(output_file), "--report", str(report), "--timeout", "30", "--ssh-timeout", "5"], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 1)
            data = json.loads(report.read_text())
            self.assertEqual(data["status"], "failed")
            self.assertEqual(data["returncode"], 7)

    def test_provision_requires_the_observed_terraform_output(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            context, output_file, script, env = self._provision_fixture(folder, 0, "ok")
            report = folder / "provision.json"
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "provision", "--script", str(script), "--report", str(report)], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 2)
            self.assertEqual(json.loads(report.read_text())["status"], "failed")


    def test_provision_is_refused_outside_the_p1_stage_before_any_ssh(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            context, output_file, script, env = self._provision_fixture(folder, 0, "ok")
            data = json.loads(context.read_text())
            data["stage"] = "p2"
            data["cluster_ip"] = "192.0.2.10"
            data["cluster_name"] = "lab"
            context.write_text(json.dumps(data))
            report = folder / "provision.json"
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "provision", "--script", str(script), "--terraform-output", str(output_file), "--report", str(report)], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 2)
            self.assertFalse((folder / "uploaded.sh").exists())

    def _terraform_fixture(self, folder):
        binary = folder / "bin"
        binary.mkdir()
        terraform = binary / "terraform"
        capture = folder / "argv.json"
        terraform.write_text("#!/usr/bin/env python3\nimport json,os,sys\nfrom pathlib import Path\nPath(os.environ[\"ODIM_TEST_CAPTURE\"]).write_text(json.dumps(sys.argv[1:]))\n")
        terraform.chmod(0o700)
        context = folder / "context.json"
        context.write_text(json.dumps({"stage": "p1", "terraform": {"mode": "hcl", "value": "config={}"}}))
        env = dict(os.environ, PATH=str(binary) + os.pathsep + os.environ["PATH"], ODIM_TEST_CAPTURE=str(capture))
        for name in ["ODIM_SSH_IDENTITY", "ODIM_LIBVIRT_URI", "ODIM_SSH_VIA"]:
            env.pop(name, None)
        return context, capture, env

    def test_plan_and_destroy_pass_the_libvirt_uri_variable_when_one_is_configured(self):
        uri = "qemu+unix:///system?socket=/tmp/odim/libvirt.sock"
        for command, extra in [("plan", ["-out=tfplan"]), ("destroy", ["-auto-approve"])]:
            with self.subTest(command=command), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                context, capture, env = self._terraform_fixture(folder)
                env["ODIM_LIBVIRT_URI"] = uri
                p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), command], cwd=ROOT, env=env, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr)
                argv = json.loads(capture.read_text())
                self.assertEqual(argv[0], command)
                self.assertIn("-var=config={}", argv)
                self.assertIn("-var=libvirt_uri=" + uri, argv)
                for item in extra:
                    self.assertIn(item, argv)

    def test_without_a_configured_uri_the_terraform_default_is_kept(self):
        for command in ["plan", "destroy"]:
            with self.subTest(command=command), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                context, capture, env = self._terraform_fixture(folder)
                p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), command], cwd=ROOT, env=env, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertFalse([a for a in json.loads(capture.read_text()) if "libvirt_uri" in a])

    def test_an_unexpected_libvirt_uri_is_refused_before_terraform_runs(self):
        for uri in ["qemu+ssh://root@host/system", "qemu+unix:///system?socket=/tmp/a b", "qemu+unix:///system?socket=/tmp/x&sshauth=privkey", "x" * 400]:
            with self.subTest(uri=uri), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                context, capture, env = self._terraform_fixture(folder)
                env["ODIM_LIBVIRT_URI"] = uri
                p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "plan"], cwd=ROOT, env=env, capture_output=True, text=True)
                self.assertEqual(p.returncode, 2)
                self.assertFalse(capture.exists())

    def test_destroy_is_refused_outside_the_p1_stage(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            context, capture, env = self._terraform_fixture(folder)
            context.write_text(json.dumps({"stage": "p2", "terraform": {"mode": "hcl", "value": "config={}"}}))
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "destroy"], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 2)
            self.assertFalse(capture.exists())

    def test_the_ssh_hop_alias_is_configurable_and_defaults_to_proxy(self):
        for configured, expected in [(None, "proxy"), ("qemu", "qemu")]:
            with self.subTest(via=configured), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                context, output_file, script, env = self._provision_fixture(folder, 0, "PROVISION_OK")
                record = folder / "ssh-argv.txt"
                ssh = folder / "bin" / "ssh"
                ssh.write_text(ssh.read_text().replace("cmd = sys.argv[-1]\n", "cmd = sys.argv[-1]\nopen(" + repr(str(record)) + ", 'a').write(' '.join(sys.argv[1:]) + '\\n')\n", 1))
                if configured:
                    env["ODIM_SSH_VIA"] = configured
                report = folder / "provision.json"
                p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "provision", "--script", str(script), "--terraform-output", str(output_file), "--report", str(report), "--timeout", "30", "--ssh-timeout", "5"], cwd=ROOT, env=env, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr)
                lines = record.read_text().splitlines()
                self.assertTrue(lines)
                for line in lines:
                    self.assertIn("-J " + expected + " ", line)

    def test_an_invalid_ssh_hop_alias_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            context, output_file, script, env = self._provision_fixture(folder, 0, "ok")
            env["ODIM_SSH_VIA"] = "qemu;touch x"
            report = folder / "provision.json"
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "provision", "--script", str(script), "--terraform-output", str(output_file), "--report", str(report)], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 2)
            self.assertFalse((folder / "uploaded.sh").exists())

    def test_config_decoder_preserves_private_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            context = folder / "context.json"
            content = b"nsName: synthetic-test\n"
            context.write_text(json.dumps({"config_base64": base64.b64encode(content).decode()}))
            output = folder / "config.yaml"
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "config", "--output", str(output)], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(output.read_bytes(), content)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)



    def test_plan_passes_hcl_as_one_argument_without_a_shell(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            binary = folder / "bin"
            binary.mkdir()
            terraform = binary / "terraform"
            capture = folder / "argv.json"
            terraform.write_text("#!/usr/bin/env python3\nimport json,os,sys\nfrom pathlib import Path\nPath(os.environ[\"ODIM_TEST_CAPTURE\"]).write_text(json.dumps(sys.argv[1:]))\n")
            terraform.chmod(0o700)
            marker = folder / "must-not-exist"
            argument = "config=" + chr(36) + "(touch " + str(marker) + ")"
            context = folder / "context.json"
            context.write_text(json.dumps({"stage": "p1", "terraform": {"mode": "hcl", "value": argument}}))
            env = dict(os.environ, PATH=str(binary)+os.pathsep+os.environ["PATH"], ODIM_TEST_CAPTURE=str(capture))
            env.pop("ODIM_SSH_IDENTITY", None)
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "plan"], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("-var="+argument, json.loads(capture.read_text()))
            self.assertFalse(marker.exists())



    def test_dispatch_is_blocked_before_network_when_gate_failed(self):
        from tests.test_dispatch import context_fixture
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            context = folder / "context.json"
            context.write_text(json.dumps(context_fixture()))
            readiness = folder / "ready.json"
            readiness.write_text(json.dumps({"status": "timeout", "ready": False}))
            report = folder / "dispatch.json"
            env = dict(os.environ)
            env.pop("ODIM_DISPATCH_TOKEN", None)
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "dispatch", "--readiness-report", str(readiness), "--report", str(report)], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 2)
            self.assertTrue(report.exists(), "blocked dispatch must emit evidence")
            self.assertEqual(json.loads(report.read_text())["status"], "blocked")



    def test_gate_timeout_is_a_failed_step_with_a_retained_report(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            binary = folder / "bin"
            binary.mkdir()
            for name in ("ssh", "sshpass"):
                fake = binary / name
                fake.write_text("#!/usr/bin/env python3\nraise SystemExit(1)\n")
                fake.chmod(0o700)
            context = folder / "context.json"
            context.write_text(json.dumps({"stage": "p2", "experiment_id": "synthetic-timeout-test", "run_id": "123", "run_attempt": 1, "cluster_ip": "192.0.2.10", "cluster_name": "lab", "cluster_user": "packer", "minimum_ready_nodes": 1, "readiness_timeout_s": 1}))
            report = folder / "readiness.json"
            env = dict(os.environ, PATH=str(binary)+os.pathsep+os.environ["PATH"], SSHPASS="SYNTHETIC_TEST_PASSWORD", GITHUB_OUTPUT=str(folder / "output"))
            env.pop("ODIM_SSH_IDENTITY", None)
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "gate", "--report", str(report), "--interval", "0.02"], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 124, p.stderr)
            self.assertEqual(json.loads(report.read_text())["status"], "timeout")
            self.assertIn("ready=false", (folder / "output").read_text())



    def test_kubeconfig_command_keeps_key_material_out_of_logs(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            binary = folder / "bin"
            binary.mkdir()
            source = {"current-context": "lab", "contexts": [{"name": "lab", "context": {"cluster": "lab"}}], "clusters": [{"name": "lab", "cluster": {"server": "https://127.0.0.1:16443"}}], "users": [{"name": "lab", "user": {"client-key-data": "SYNTHETIC_TEST_KEY"}}]}
            for name in ("ssh", "sshpass"):
                fake = binary / name
                fake.write_text("#!/usr/bin/env python3\nimport json\nprint(json.dumps(" + repr(source) + "))\n")
                fake.chmod(0o700)
            context = folder / "context.json"
            context.write_text(json.dumps({"cluster_ip": "192.0.2.10", "cluster_user": "packer", "minimum_ready_nodes": 1, "readiness_timeout_s": 3}))
            output = folder / "kubeconfig"
            env = dict(os.environ, PATH=str(binary)+os.pathsep+os.environ["PATH"], SSHPASS="SYNTHETIC_TEST_PASSWORD")
            env.pop("ODIM_SSH_IDENTITY", None)
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "kubeconfig", "--output", str(output)], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(output.read_text())["clusters"][0]["cluster"]["server"], "https://192.0.2.10:16443")
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("SYNTHETIC_TEST_KEY", p.stdout + p.stderr)



    def test_cli_ssh_fixtures_are_safe_with_an_inherited_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            identity = folder / "synthetic-key"
            identity.write_text("SYNTHETIC_KEY_NOT_VALID_FOR_AUTH")
            identity.chmod(0o600)
            sentinel = folder / "ssh"
            marker = folder / "unexpected-ssh"
            sentinel.write_text("#!" + sys.executable + "\nimport os\nfrom pathlib import Path\nPath(os.environ[\"ODIM_FORBIDDEN_SSH_MARKER\"]).write_text(\"UNEXPECTED_SSH\")\nraise SystemExit(98)\n")
            sentinel.chmod(0o700)
            env = dict(os.environ, PATH=str(folder) + os.pathsep + os.environ["PATH"], ODIM_SSH_IDENTITY=str(identity), ODIM_FORBIDDEN_SSH_MARKER=str(marker))
            targets = ["test_gate_exercises_real_cli_with_fake_ssh_only", "test_gate_timeout_is_a_failed_step_with_a_retained_report", "test_kubeconfig_command_keeps_key_material_out_of_logs"]
            response = subprocess.run([sys.executable, "-m", "unittest", "-q", *["tests.test_cli.CLITests." + name for name in targets]], cwd=ROOT, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(response.returncode, 0, "offline child suite must ignore inherited identity: " + response.stderr)
            self.assertFalse(marker.exists(), "a fixture escaped to the external SSH sentinel")


    def test_gate_configuration_errors_preserve_run_and_upstream_identity(self):
        for stage in ("p1", "p2"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                context = folder / "context.json"
                data = {"stage": stage, "experiment_id": "synthetic-error", "run_id": "101", "run_attempt": 2, "upstream_run_id": "77", "upstream_run_attempt": 3, "cluster_user": "packer", "cluster_ip": "" if stage == "p1" else "192.0.2.10", "cluster_name": "lab", "minimum_ready_nodes": 1, "readiness_timeout_s": 1}
                context.write_text(json.dumps(data))
                report = folder / "report.json"
                report.write_text(json.dumps({"producer_run_id": "stale-other-run"}))
                command = [sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "gate", "--report", str(report)]
                if stage == "p1":
                    output = folder / "terraform.json"
                    output.write_text(json.dumps({"lab": {"domain": [{"address": "192.0.2.10"}, {"address": "192.0.2.11"}]}}))
                    command += ["--terraform-output", str(output)]
                env = dict(os.environ)
                for key in ("ODIM_SSH_IDENTITY", "SSHPASS"):
                    env.pop(key, None)
                response = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, timeout=5)
                self.assertEqual(response.returncode, 2)
                result = json.loads(report.read_text())
                expected = {"phase": "cluster_readiness", "producer_run_id": "101", "producer_run_attempt": 2, "upstream_run_id": "77", "upstream_run_attempt": 3, "experiment_id": "synthetic-error", "ready": False}
                self.assertEqual({key: result.get(key) for key in expected}, expected, "failure report lost correlation")


    def test_unknown_dispatch_retains_the_known_run_for_reconciliation(self):
        import urllib.error
        from unittest.mock import patch
        from scripts import odim_ci, odim_dispatch
        from tests.test_dispatch import context_fixture, report_fixture
        class Response:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return json.dumps({"workflow_run_id": 9001}).encode()
        methods = []
        def sender(request, timeout):
            methods.append(request.get_method())
            if request.get_method() == "POST":
                return Response()
            raise urllib.error.URLError("synthetic read-back failure")
        def dispatch(payload, token, target):
            return odim_dispatch.post_dispatch(payload, token, target, sender=sender, sleep=lambda seconds: None)
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            context, readiness, report = (folder / name for name in ("context.json", "readiness.json", "dispatch.json"))
            context.write_text(json.dumps(context_fixture()))
            readiness.write_text(json.dumps(report_fixture()))
            with patch.dict(os.environ, {"ODIM_DISPATCH_TOKEN": "SYNTHETIC_TOKEN"}), patch.object(odim_ci, "post_dispatch", side_effect=dispatch), patch("sys.stdout", new_callable=io.StringIO) as captured_output:
                code = odim_ci.main(["--context", str(context), "dispatch", "--readiness-report", str(readiness), "--report", str(report)])
            self.assertNotEqual(code, 0)
            data = json.loads(report.read_text())
            self.assertEqual(data["status"], "unknown")
            self.assertEqual(data.get("workflow_run_id"), 9001, "known dispatch ID was lost")
            self.assertEqual(data["target_repository"], "seltonlucas/free5gc-osm")
            self.assertEqual(data["target_ref"], "main")
            self.assertEqual(data["core"], "free5gc")
            self.assertNotIn("SYNTHETIC_TOKEN", report.read_text())
            self.assertEqual(methods, ["POST"] + ["GET"] * odim_dispatch.READBACK_ATTEMPTS)


    def test_the_context_step_exports_the_core_and_the_name_of_its_token_secret(self):
        import base64
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            event = folder / "event.json"
            config = base64.b64encode(b"nsName: x\n").decode()
            inputs = {"terraform_variables": "config={}", "cluster_name": "cp", "config_base64": config}
            results = {}
            for label, extra in (("with", {"core": "free5gc"}), ("without", {})):
                event.write_text(json.dumps({"inputs": dict(inputs, **extra)}))
                github_env = folder / (label + ".env")
                env = dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_EVENT_PATH=str(event), GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1", GITHUB_ENV=str(github_env))
                process = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(folder / (label + ".json")), "context", "p1"], cwd=ROOT, env=env, capture_output=True, text=True)
                self.assertEqual(process.returncode, 0, process.stderr)
                results[label] = dict(line.split("=", 1) for line in github_env.read_text().splitlines())
            self.assertEqual((results["with"]["ODIM_CORE"], results["with"]["ODIM_CORE_REF"], results["with"]["ODIM_CORE_TOKEN_SECRET"]), ("free5gc", "main", "FREE5GC_DISPATCH_TOKEN"))
            self.assertEqual((results["without"]["ODIM_CORE"], results["without"]["ODIM_CORE_TOKEN_SECRET"]), ("", ""))

    def test_the_dispatch_goes_to_the_repository_of_the_chosen_core(self):
        from unittest.mock import patch
        from scripts import odim_ci, odim_cores
        from tests.test_dispatch import context_fixture, report_fixture
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            registry = folder / "cores.json"
            registry.write_text(json.dumps({"cores": {"free5gc": {"repository": "owner/free5gc-osm", "workflow": "deploy.yaml", "ref": "main", "token_secret": "FREE5GC_DISPATCH_TOKEN"},
                                                     "open5gs": {"repository": "owner/open5gs-osm", "workflow": "run.yml", "ref": "stable", "token_secret": "OPEN5GS_DISPATCH_TOKEN"}}}))
            data = dict(context_fixture(), core="open5gs", core_ref="stable")
            context, readiness, report = (folder / name for name in ("context.json", "readiness.json", "dispatch.json"))
            context.write_text(json.dumps(data)); readiness.write_text(json.dumps(report_fixture()))
            seen = {}
            def post(payload, token, target):
                seen.update(payload=payload, target=target)
                return {"status": "accepted", "workflow_run_id": 5, "read_back_verified": True, "target_repository": target["repository"], "target_ref": payload["ref"]}
            with patch.object(odim_cores, "DEFAULT_PATH", registry), patch.dict(os.environ, {"ODIM_DISPATCH_TOKEN": "SYNTHETIC_TOKEN"}), patch.object(odim_ci, "post_dispatch", side_effect=post), patch("sys.stdout", new_callable=io.StringIO):
                code = odim_ci.main(["--context", str(context), "dispatch", "--readiness-report", str(readiness), "--report", str(report)])
            self.assertEqual(code, 0)
            self.assertEqual(seen["target"], {"repository": "owner/open5gs-osm", "workflow": "run.yml", "ref": "stable", "token_secret": "OPEN5GS_DISPATCH_TOKEN"})
            self.assertEqual(seen["payload"]["ref"], "stable")
            self.assertEqual(json.loads(report.read_text())["core"], "open5gs")

    def test_disabled_dispatch_records_optout_without_network_or_token(self):
        from unittest.mock import patch
        from scripts import odim_ci
        from tests.test_dispatch import context_fixture
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            data = context_fixture()
            data["core"] = ""
            context = folder / "context.json"
            report = folder / "disabled.json"
            context.write_text(json.dumps(data))
            with patch.object(odim_ci, "post_dispatch", side_effect=AssertionError("network forbidden")) as post:
                code = odim_ci.main(["--context", str(context), "dispatch", "--readiness-report", str(folder / "absent.json"), "--report", str(report)])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(report.read_text())["status"], "disabled")
            post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
