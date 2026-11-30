import subprocess
import unittest
try:
    from scripts import odim_provision as provision
except ImportError:
    provision = None


class FakeRunner:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return subprocess.CompletedProcess(argv, result[0], result[1], "")


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def make(runner, password="x"):
    return provision.Provisioner("10.0.0.5", user="packer", identity=None, password=password, runner=runner)


class SshAvailabilityTests(unittest.TestCase):
    def test_waits_until_ssh_answers(self):
        self.assertIsNotNone(provision, "provisioner not implemented")
        clock = FakeClock()
        runner = FakeRunner([(255, ""), subprocess.TimeoutExpired("ssh", 5), (0, "")])
        self.assertTrue(make(runner).wait_for_ssh(60, interval=5, clock=clock, sleep=clock.sleep))
        self.assertEqual(len(runner.calls), 3)

    def test_gives_up_at_the_deadline(self):
        clock = FakeClock()
        runner = FakeRunner([(255, "")] * 20)
        self.assertFalse(make(runner).wait_for_ssh(12, interval=5, clock=clock, sleep=clock.sleep))
        self.assertLessEqual(clock.now, 12)


class RunTests(unittest.TestCase):
    def test_script_is_uploaded_then_run_without_stdin(self):
        runner = FakeRunner([(0, ""), (0, "==> step\nPROVISION_OK\n")])
        result = make(runner).run("echo hi\n", timeout=60)
        self.assertEqual(result["status"], "provisioned")
        self.assertEqual(result["returncode"], 0)
        upload, run = runner.calls
        self.assertEqual(upload[1]["input"], "echo hi\n")
        self.assertNotIn("input", run[1])
        self.assertIn("</dev/null", run[0][-1])
        self.assertTrue(run[0][-2].endswith("@10.0.0.5"))

    def test_nonzero_exit_is_failed_and_keeps_only_a_tail(self):
        lines = "\n".join("line %d" % number for number in range(200))
        runner = FakeRunner([(0, ""), (3, lines)])
        result = make(runner).run("x", timeout=60)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["returncode"], 3)
        self.assertEqual(len(result["output_tail"]), provision.TAIL_LINES)
        self.assertEqual(result["output_tail"][-1], "line 199")

    def test_timeout_is_reported_without_claiming_success(self):
        runner = FakeRunner([(0, ""), subprocess.TimeoutExpired("ssh", 60)])
        result = make(runner).run("x", timeout=60)
        self.assertEqual(result["status"], "timeout")
        self.assertIsNone(result["returncode"])

    def test_failed_upload_stops_before_running(self):
        runner = FakeRunner([(1, "")])
        result = make(runner).run("x", timeout=60)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(runner.calls), 1)

    def test_connection_keepalive_is_set(self):
        runner = FakeRunner([(0, ""), (0, "")])
        make(runner).run("x", timeout=60)
        argv = runner.calls[1][0]
        self.assertIn("ServerAliveInterval=30", argv)


class ScriptSafetyTests(unittest.TestCase):
    def test_no_quiet_grep_after_a_pipe_under_pipefail(self):
        from pathlib import Path
        import re
        script = (Path(__file__).resolve().parents[1] / "provision/guest_provision.sh").read_text()
        self.assertIn("pipefail", script)
        # grep -q closes the pipe at the first match; the writer then dies with SIGPIPE and pipefail reports 141.
        offenders = [line for line in script.splitlines() if re.search(r"\|\s*grep\s+(-\w*q|--quiet)", line)]
        self.assertEqual(offenders, [])

    def test_apt_waits_for_the_dpkg_lock_and_cloud_init(self):
        from pathlib import Path
        script = (Path(__file__).resolve().parents[1] / "provision/guest_provision.sh").read_text()
        # A freshly booted VM runs unattended-upgrades; apt must wait for its lock instead of failing with 100.
        self.assertIn("cloud-init status --wait", script)
        calls = [line for line in script.splitlines() if "apt-get" in line and not line.lstrip().startswith("#")]
        self.assertTrue(calls)
        for line in calls:
            self.assertIn("DPkg::Lock::Timeout", line, line)


if __name__ == "__main__":
    unittest.main()
