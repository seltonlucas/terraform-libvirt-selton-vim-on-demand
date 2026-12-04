import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / ".github/workflows/cleanup.yaml"
EXPR = chr(36) + "{{"


def steps(text):
    return {m.group(1).strip(): block for m, block in zip(re.finditer(r"^      - name: (.+)$", text, re.M), re.split(r"^      - name: .+$", text, flags=re.M)[1:])}


class CleanupWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = PATH.read_text() if PATH.exists() else None

    def setUp(self):
        self.assertIsNotNone(self.text, "cleanup workflow not implemented")

    def order(self, *names):
        positions = [self.text.index("- name: " + n) for n in names]
        self.assertEqual(positions, sorted(positions), names)

    def test_it_only_starts_when_a_person_dispatches_it(self):
        head = self.text.split("jobs:", 1)[0]
        on = head.split("on:", 1)[1].split("permissions:", 1)[0]
        self.assertIn("workflow_dispatch:", on)
        for trigger in ("schedule", "push", "pull_request", "workflow_run", "repository_dispatch", "workflow_call"):
            self.assertNotIn(trigger, on)

    def test_inputs_are_a_group_a_mode_defaulting_to_dry_run_and_a_confirmation(self):
        on = self.text.split("jobs:", 1)[0]
        for name in ("group:", "mode:", "confirm:"):
            self.assertIn("      " + name, on)
        mode = on.split("      mode:", 1)[1].split("      confirm:", 1)[0]
        self.assertIn("type: choice", mode)
        self.assertIn("default: dry-run", mode)
        for option in ("- list", "- dry-run", "- apply"):
            self.assertIn(option, mode)

    def test_inputs_never_reach_a_shell_through_expression_expansion(self):
        for number, line in enumerate(self.text.splitlines(), 1):
            if EXPR + " inputs." in line:
                self.assertRegex(line, r"^\s*(run-name:|if:|[A-Z_]+:) ", "line %d expands an input outside env/if" % number)

    def test_the_token_can_only_read(self):
        permissions = self.text.split("permissions:", 1)[1].split("concurrency:", 1)[0]
        self.assertIn("contents: read", permissions)
        self.assertIn("actions: read", permissions)
        self.assertNotIn("write", permissions)

    def test_cleanups_never_overlap_each_other(self):
        block = self.text.split("concurrency:", 1)[1].split("jobs:", 1)[0]
        self.assertIn("group:", block)
        self.assertIn("cancel-in-progress: false", block)

    def test_the_group_is_validated_before_any_secret_is_used(self):
        self.order("Validate the inputs", "Configure SSH")
        block = steps(self.text)["Validate the inputs"]
        self.assertIn("^[a-z0-9][a-z0-9-]{0,31}$", block)
        self.assertNotIn("secrets.", block)

    def test_host_keys_must_be_pinned_and_are_never_trusted_on_first_use(self):
        block = steps(self.text)["Configure SSH"]
        self.assertIn("ODIM_KNOWN_HOSTS", self.text)
        self.assertRegex(block, r'if \[ -z "\$KNOWN_HOSTS" \]')
        self.assertIn("exit 1", block)
        self.assertIn("StrictHostKeyChecking yes", block)
        self.assertNotIn("StrictHostKeyChecking no", block)
        self.assertNotIn("STRICT=no", block)
        self.assertIn("chmod 600", block)

    def test_only_the_libvirt_socket_is_forwarded(self):
        block = steps(self.text)["Open libvirt tunnel"]
        self.assertIn("/run/libvirt/libvirt-sock", block)
        self.assertIn("ExitOnForwardFailure=yes", block)
        self.assertNotIn("18099", block)
        self.assertNotIn("-L 127.0.0.1", block)

    def test_the_order_is_state_before_busy_check_before_removal_before_state_after(self):
        self.order("Validate the inputs", "Configure SSH", "Open libvirt tunnel", "Inventory the host before", "Plan the removal", "Refuse while the pipeline is running", "Remove the group", "Inventory the host after", "Close the tunnel")

    def test_removal_happens_only_in_apply_mode_with_the_typed_confirmation(self):
        remove = steps(self.text)["Remove the group"]
        self.assertIn("inputs.mode == 'apply'", remove.split("run:", 1)[0])
        self.assertIn("--confirm", remove)
        self.assertIn("apply --group", remove)
        for name, block in steps(self.text).items():
            if name != "Remove the group":
                self.assertNotIn("odim_reaper --uri \"$ODIM_LIBVIRT_URI\" apply", block, name)

    def test_the_plan_is_shown_for_dry_run_and_apply_but_never_removes(self):
        plan = steps(self.text)["Plan the removal"]
        self.assertIn("inputs.mode != 'list'", plan.split("run:", 1)[0])
        self.assertIn("plan --group", plan)
        self.assertNotIn("apply", plan.replace("applies", ""))

    def test_apply_is_refused_while_a_pipeline_run_is_active(self):
        block = steps(self.text)["Refuse while the pipeline is running"]
        self.assertIn("inputs.mode == 'apply'", block.split("run:", 1)[0])
        self.assertIn("odim_reaper busy", block)
        self.assertIn("--run-id", block)
        self.assertIn("GITHUB_TOKEN", block)

    def test_piped_steps_fail_when_the_tool_fails(self):
        head = self.text.split("jobs:", 1)[0]
        self.assertRegex(head, r"defaults:\n  run:\n    shell: bash\n")
        self.assertNotIn("shell: sh", self.text)

    def test_removal_can_only_be_started_from_the_default_branch(self):
        block = steps(self.text)["Validate the inputs"]
        self.assertIn("refs/heads/main", block)
        self.assertIn("REF: " + EXPR + " github.ref }}", block)

    def test_the_tunnel_is_closed_even_when_a_step_fails(self):
        self.assertIn("if: always()", steps(self.text)["Close the tunnel"].split("run:", 1)[0])

    def test_evidence_is_uploaded_even_on_failure(self):
        block = steps(self.text)["Upload the evidence"]
        self.assertIn("if: always()", block)
        self.assertIn("actions/upload-artifact@v4", block)

    def test_no_secret_is_echoed(self):
        for line in self.text.splitlines():
            if re.match(r"\s*(echo|printf|cat)\b", line):
                self.assertNotRegex(line, r"\$\{?(SSH_KEY|QEMU_KEY|KNOWN_HOSTS)\b.*(>>?\s*\"?\$GITHUB|\|\s*tee)", line)

    def test_checkout_is_a_supported_version(self):
        self.assertIn("actions/checkout@v4", self.text)
        self.assertNotIn("checkout@v3", self.text)


if __name__ == "__main__":
    unittest.main()
