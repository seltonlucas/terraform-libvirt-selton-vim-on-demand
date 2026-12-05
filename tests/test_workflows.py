from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]


def load_workflow(name):
    import yaml
    document = yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))
    if True in document:  # YAML 1.1 reads the key "on" as a boolean
        document["on"] = document.pop(True)
    return document


def ondemand_steps():
    return next(iter(load_workflow("ondemand.yaml")["jobs"].values()))["steps"]


def ondemand_step(name):
    return next(step for step in ondemand_steps() if step["name"] == name)


class WorkflowWiringTests(unittest.TestCase):
    def test_p1_dispatch_is_after_the_readiness_gate_and_explicitly_guarded(self):
        path = ROOT / ".github/workflows/ondemand.yaml"
        if not path.exists():
            self.skipTest("P1 workflow not in this repository")
        text = path.read_text()
        self.assertIn("id: cluster-ready", text)
        self.assertIn("scripts.odim_ci", text)
        self.assertLess(text.index("context p1"), text.index("name: Initialize Terraform"))
        self.assertLess(text.index("id: cluster-ready"), text.index("name: Hand over to the core"))
        self.assertIn("steps.cluster-ready.outputs.ready", text)
        self.assertIn("ODIM_CORE", text)
        self.assertNotIn(chr(36) + "{{ inputs.terraform_variables }}", text)

    def test_guest_provisioning_is_optional_and_runs_between_apply_and_the_readiness_gate(self):
        path = ROOT / ".github/workflows/ondemand.yaml"
        text = path.read_text()
        self.assertIn("provision_guest:", text)
        step = text.split("name: Provision the target node", 1)[1].split("      - name:", 1)[0]
        self.assertIn("env.ODIM_PROVISION_GUEST == 'true'", step)
        self.assertIn("scripts.odim_ci", step)
        self.assertIn("provision/guest_provision.sh", step)
        self.assertLess(text.index("name: Read the node addresses"), text.index("name: Provision the target node"))
        self.assertLess(text.index("name: Provision the target node"), text.index("id: cluster-ready"))
        self.assertNotIn(chr(36) + "{{ inputs.provision_guest }}", text)

    def test_libvirt_tunnel_is_optional_and_opened_before_planning(self):
        text = (ROOT / ".github/workflows/ondemand.yaml").read_text()
        step = text.split("name: Open libvirt tunnel", 1)[1].split("      - name:", 1)[0]
        self.assertIn("vars.ODIM_LIBVIRT_TUNNEL == 'true'", step)
        self.assertIn("-L", step)
        self.assertIn("ExitOnForwardFailure=yes", step)
        for exported in ["ODIM_LIBVIRT_URI=", "ODIM_SSH_VIA=qemu"]:
            self.assertIn(exported, step)
        self.assertLess(text.index("Configure SSH"), text.index("name: Open libvirt tunnel"))
        self.assertLess(text.index("name: Open libvirt tunnel"), text.index("id: plan"))

    def test_host_keys_can_be_pinned_and_default_behaviour_is_kept(self):
        text = (ROOT / ".github/workflows/ondemand.yaml").read_text()
        step = text.split("Configure SSH", 1)[1].split("      - name:", 1)[0]
        self.assertIn("vars.ODIM_KNOWN_HOSTS", step)
        self.assertIn("StrictHostKeyChecking $STRICT", step)
        self.assertNotIn("StrictHostKeyChecking no", step)
        self.assertIn("User $QEMU_USER", step)

    def test_the_ssh_files_are_private_from_the_start_and_keys_are_written_with_printf(self):
        run = ondemand_step("Configure SSH")["run"]
        self.assertLess(run.index("umask 077"), run.index("mkdir -p ~/.ssh"))
        for variable in ("SSH_KEY", "QEMU_KEY", "KNOWN_HOSTS", "CLUSTER_SSH_KEY"):
            self.assertIn("printf '%s\\n' \"$" + variable + "\" > ", run, variable)
            self.assertNotIn("echo \"$" + variable + "\"", run, variable)

    def test_known_hosts_come_from_a_variable_or_a_secret_and_the_lenient_default_warns(self):
        step = ondemand_step("Configure SSH")
        self.assertEqual(step["env"]["KNOWN_HOSTS"], "${{ vars.ODIM_KNOWN_HOSTS || secrets.ODIM_KNOWN_HOSTS }}")
        self.assertNotIn("QEMU_PORT", step["env"])
        warnings = [line for line in step["run"].splitlines() if "::warning::" in line]
        self.assertEqual(len(warnings), 1)
        self.assertIn("host keys are not verified", warnings[0])
        self.assertIn("STRICT=no", step["run"], "without pinned host keys the run stays lenient, as before")
        self.assertIn("STRICT=yes", step["run"])

    def test_state_copy_to_the_host_is_optional(self):
        text = (ROOT / ".github/workflows/ondemand.yaml").read_text()
        step = text.split("name: Copy the Terraform state", 1)[1].split("      - name:", 1)[0]
        self.assertIn("vars.ODIM_COPY_STATE == 'true'", step)

    def test_cleanup_after_a_failed_apply_uses_the_same_inputs_as_the_plan(self):
        text = (ROOT / ".github/workflows/ondemand.yaml").read_text()
        step = text.split("name: Destroy after a failed apply", 1)[1].split("      - name:", 1)[0]
        self.assertIn("scripts.odim_ci", step)
        self.assertIn("destroy", step)
        self.assertNotIn("terraform destroy", step)

    def test_images_are_fetched_timed_and_verified_before_terraform_with_or_without_the_tunnel(self):
        text = (ROOT / ".github/workflows/ondemand.yaml").read_text()
        step = text.split("name: Fetch images", 1)[1].split("      - name:", 1)[0]
        self.assertNotIn("ODIM_LIBVIRT_TUNNEL", step, "an image:// reference is downloaded from the bucket, not through the tunnel")
        self.assertRegex(step, r"odim-context\.json\" fetch-images")
        self.assertIn("--report metrics/image-fetch.json", step)
        self.assertLess(text.index("name: Fetch images"), text.index("name: Initialize Terraform"))
        self.assertIn("metrics/*.json", text.split("name: Upload the evidence", 1)[1].split("      - name:", 1)[0])

    def test_destroy_after_is_optional_and_runs_after_the_evidence_is_saved(self):
        text = (ROOT / ".github/workflows/ondemand.yaml").read_text()
        self.assertIn("destroy_after:", text)
        head = text.split("jobs:", 1)[0]
        self.assertIn("destroy_after:\n        required: false\n        type: boolean\n        default: false", head)
        step = text.split("name: Destroy after the run", 1)[1].split("      - name:", 1)[0]
        self.assertIn("always()", step)
        self.assertIn("steps.apply.outcome == 'success'", step)
        self.assertIn("inputs.destroy_after == true", step)
        self.assertIn("github.event.client_payload.destroy_after == true", step)
        self.assertIn("scripts.odim_ci", step)
        self.assertRegex(step, r"odim-context\.json\" destroy")
        self.assertLess(text.index("name: Upload the evidence"), text.index("name: Destroy after the run"))
        self.assertEqual(ondemand_steps()[-1]["name"], "Destroy after the run")

    def test_durations_come_from_the_step_times_github_records_and_not_from_timers_in_the_workflow(self):
        text = (ROOT / ".github/workflows/ondemand.yaml").read_text()
        leftovers = ("Start Timer", "Checkpoint", "Performance", "performance-report", "_duration", "checkout_end", "date +%s", "start-timer", "setup-tf", "id: checkout", "id: init")
        self.assertEqual([leftover for leftover in leftovers if leftover in text], [])

    def test_dead_environment_outputs_and_ids_are_gone_but_the_terraform_output_file_is_still_written(self):
        text = (ROOT / ".github/workflows/ondemand.yaml").read_text()
        dead = ("QEMU_PORT", "ip_list", "tf-output", "jq ", "cat k8s.json")
        self.assertEqual([item for item in dead if item in text], [])
        self.assertIn("terraform output -json k8s > k8s.json", text, "provisioning and the readiness gate read k8s.json")

    def test_apply_needs_no_condition_on_the_plan_because_no_step_continues_on_error(self):
        steps = ondemand_steps()
        self.assertEqual([step["name"] for step in steps if "continue-on-error" in step], [])
        apply = next(step for step in steps if step.get("id") == "apply")
        self.assertNotIn("if", apply, "a failed plan already skips every later step; add the condition back if plan ever continues on error")

    def test_modules_are_not_fetched_with_an_ssh_key(self):
        text = (ROOT / ".github/workflows/ondemand.yaml").read_text()
        self.assertNotIn("GIT_KEY", text)
        self.assertNotIn("GIT_SSH_COMMAND", text)
        main = (ROOT / "main.tf").read_text()
        self.assertNotIn("ssh://git@", main)
        self.assertNotIn("git@github.com", main)

    def test_guard_checks_workflow_only_runs_offline_tests(self):
        path = ROOT / ".github/workflows/guard-tests.yaml"
        self.assertTrue(path.exists(), "offline CI test workflow missing")
        text = path.read_text()
        self.assertIn("unittest discover", text)
        for forbidden in ["terraform apply", "terraform destroy", "workflow run", "odim_ci dispatch"]:
            self.assertNotIn(forbidden, text)

    def test_guard_workflow_runs_for_pull_requests_and_pushes_to_main_and_by_hand(self):
        document = load_workflow("guard-tests.yaml")
        self.assertEqual(document["on"], {"pull_request": {"branches": ["main"]}, "push": {"branches": ["main"]}, "workflow_dispatch": None})
        self.assertEqual(document["permissions"], {"contents": "read"})
        self.assertEqual(document["defaults"], {"run": {"shell": "bash"}})
        steps = document["jobs"]["unit-tests"]["steps"]
        self.assertEqual([step["name"] for step in steps], ["Check out the repository", "Lint the workflows", "Install PyYAML when the runner lacks it", "Run the offline tests"])

    def test_the_workflow_linter_is_pinned_by_version_and_checksum(self):
        step = next(s for s in load_workflow("guard-tests.yaml")["jobs"]["unit-tests"]["steps"] if s["name"] == "Lint the workflows")
        self.assertRegex(step["env"]["ACTIONLINT_VERSION"], r"^\d+\.\d+\.\d+$")
        self.assertRegex(step["env"]["ACTIONLINT_SHA256"], r"^[0-9a-f]{64}$")
        self.assertIn("sha256sum --check", step["run"])
        self.assertLess(step["run"].index("sha256sum --check"), step["run"].index("tar -xzf"), "the archive is checked before it is unpacked")

    def test_workflows_do_not_use_the_unsupported_checkout_v3(self):
        for path in (ROOT / ".github/workflows").glob("*.yaml"):
            self.assertNotIn("actions/checkout@v3", path.read_text(), path.name)

    def test_p1_optout_is_recorded_without_a_dispatch_secret(self):
        path = ROOT / ".github/workflows/ondemand.yaml"
        if not path.exists():
            self.skipTest("P1 workflow not in this repository")
        text = path.read_text()
        name = "name: Record the disabled handoff"
        self.assertIn(name, text, "disabled handoff needs an explicit report")
        step = text.split(name, 1)[1].split("      - name:", 1)[0]
        self.assertIn("ODIM_CORE", step)
        self.assertIn("dispatch --readiness-report", step)
        self.assertNotIn("ODIM_DISPATCH_TOKEN", step)
        self.assertNotIn("secrets.", step)


class WorkflowFormatTests(unittest.TestCase):
    """The workflows read quietly: no banners, no stray whitespace, quoted runner files, no prompts."""

    def workflow_files(self):
        return sorted((ROOT / ".github/workflows").glob("*.yaml"))

    def test_there_are_no_banner_comments_and_no_trailing_whitespace(self):
        found = []
        for path in self.workflow_files():
            for number, line in enumerate(path.read_text().splitlines(), 1):
                if re.match(r"\s*#\s*[=*#_-]{3,}", line) or line != line.rstrip():
                    found.append("%s:%d" % (path.name, number))
        self.assertEqual(found, [])

    def test_the_runner_files_are_written_through_quoted_targets(self):
        unquoted = []
        for path in self.workflow_files():
            for target in re.findall(r">>\s*(\S+)", path.read_text()):
                if "GITHUB_" in target and not target.startswith('"'):
                    unquoted.append("%s %s" % (path.name, target))
        self.assertEqual(unquoted, [])

    def test_the_p1_steps_run_under_bash_with_pipefail(self):
        self.assertEqual(load_workflow("ondemand.yaml")["defaults"], {"run": {"shell": "bash"}})

    def test_the_single_job_is_named_after_what_it_does(self):
        self.assertEqual(list(load_workflow("ondemand.yaml")["jobs"]), ["provision"])

    def test_step_names_are_sentence_case(self):
        proper_nouns = {"Terraform", "SSH", "Kubernetes", "PyYAML"}
        for workflow in ("ondemand.yaml", "cleanup.yaml", "terraform.yaml", "guard-tests.yaml"):
            for job in load_workflow(workflow)["jobs"].values():
                for step in job["steps"]:
                    name = step.get("name", "<unnamed step using %s>" % step.get("uses"))
                    first, *rest = name.split()
                    self.assertTrue(first[0].isupper(), workflow + ": " + name)
                    self.assertEqual([word for word in rest if word[0].isupper() and word not in proper_nouns], [], workflow + ": " + name)

    def test_terraform_init_and_apply_never_prompt_and_never_colour_the_log(self):
        calls = [line.strip() for step in ondemand_steps() for line in str(step.get("run", "")).splitlines() if re.search(r"\bterraform (init|apply)\b", line)]
        self.assertEqual(len(calls), 2, calls)
        for call in calls:
            self.assertIn("-input=false", call)
            self.assertIn("-no-color", call)


class TerraformWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.document = load_workflow("terraform.yaml")
        cls.jobs = cls.document["jobs"]
        cls.steps = [step for job in cls.jobs.values() for step in job["steps"]]

    def test_the_token_only_reads_and_no_job_pushes_to_the_branch(self):
        self.assertEqual(self.document["permissions"], {"contents": "read"})
        self.assertEqual([job_id for job_id, job in self.jobs.items() if "permissions" in job], [])
        text = (ROOT / ".github/workflows/terraform.yaml").read_text()
        for gone in ("git-push", "REPO_ACCESS_TOKEN"):
            self.assertNotIn(gone, text)

    def test_the_docs_job_only_checks_that_the_generated_block_is_current(self):
        docs = next(step for step in self.jobs["terraform-docs"]["steps"] if str(step.get("uses", "")).startswith("terraform-docs/gh-actions@"))
        self.assertEqual(docs["with"].get("fail-on-diff"), "true")
        self.assertEqual(docs["with"].get("output-method"), "inject")

    def test_no_check_pipes_a_script_from_a_branch_into_a_shell(self):
        for step in self.steps:
            with self.subTest(step=step.get("name")):
                self.assertNotRegex(str(step.get("run", "")), r"\|\s*(ba)?sh\b")

    def test_tfsec_is_pinned_by_version_and_checksum_and_checked_before_it_runs(self):
        step = next(s for s in self.steps if s.get("name") == "Set up tfsec")
        self.assertRegex(step["env"]["TFSEC_VERSION"], r"^\d+\.\d+\.\d+$")
        self.assertRegex(step["env"]["TFSEC_SHA256"], r"^[0-9a-f]{64}$")
        self.assertLess(step["run"].index("sha256sum --check"), step["run"].index("chmod +x"))

    def test_tflint_comes_from_its_setup_action_pinned_to_a_tag_and_a_version(self):
        steps = [s for s in self.steps if str(s.get("uses", "")).startswith("terraform-linters/setup-tflint@")]
        self.assertEqual(len(steps), 1)
        self.assertRegex(steps[0]["uses"], r"@v\d+\.\d+\.\d+$")
        self.assertRegex(steps[0]["with"]["tflint_version"], r"^v\d+\.\d+\.\d+$")

    def test_every_job_has_a_timeout(self):
        for job_id, job in self.jobs.items():
            with self.subTest(job=job_id):
                self.assertIn(job.get("timeout-minutes"), range(1, 31))

    def test_terraform_is_set_up_with_the_same_major_version_everywhere(self):
        setups = [step["uses"] for step in self.steps if str(step.get("uses", "")).startswith("hashicorp/setup-terraform@")]
        self.assertEqual(setups, ["hashicorp/setup-terraform@v3"] * 3)

    def test_the_modules_load_over_https_so_the_checks_need_no_ssh_agent(self):
        main = (ROOT / "main.tf").read_text()
        self.assertIn("git::https://", main)
        self.assertNotIn("ssh://", main)
        text = (ROOT / ".github/workflows/terraform.yaml").read_text()
        for gone in ("ssh-agent", "SSH_KEY_GITHUB_ACTIONS"):
            self.assertNotIn(gone, text)

    def test_the_docs_action_is_pinned_to_a_release_tag_and_no_action_follows_a_branch(self):
        uses = [step["uses"] for step in self.steps if "uses" in step]
        docs = [value for value in uses if value.startswith("terraform-docs/gh-actions@")]
        self.assertEqual(len(docs), 1)
        self.assertRegex(docs[0], r"@v[0-9]+\.[0-9]+\.[0-9]+$")
        self.assertEqual([value for value in uses if re.search(r"@(main|master)$", value)], [])

    def test_the_steps_are_named_for_what_they_do_and_still_run_the_same_commands(self):
        names = [step.get("name") for step in self.steps]
        self.assertNotIn(None, names, "every step has a name")
        for new in ("Check out the repository", "Check formatting", "Validate the configuration", "Scan with tfsec", "Check the generated docs"):
            self.assertIn(new, names)
        for old in ("Checkout code", "Run terraform fmt check", "Run terraform validate", "Running tfsec", "Render terraform docs and push changes back to PR", "Update the generated docs", "Install tflint"):
            self.assertNotIn(old, names)
        commands = [step["run"].strip() for step in self.steps if "run" in step]
        for command in ("tflint", "terraform fmt -check", "terraform init", "terraform validate", "tfsec ."):
            self.assertIn(command, commands)


class CoreHandoffWiringTests(unittest.TestCase):
    def setUp(self):
        self.path = ROOT / ".github/workflows/ondemand.yaml"
        if not self.path.exists():
            self.skipTest("P1 workflow not in this repository")
        self.text = self.path.read_text()

    def inputs(self):
        import yaml
        document = yaml.safe_load(self.text)
        return (document.get(True) or document.get("on"))["workflow_dispatch"]["inputs"]

    def test_a_core_input_replaces_the_free5gc_specific_inputs(self):
        inputs = self.inputs()
        self.assertEqual((inputs["core"]["type"], inputs["core"].get("default", "")), ("string", ""))
        self.assertIn("core_ref", inputs)
        for old in ("dispatch_free5gc", "free5gc_ref"):
            self.assertNotIn(old, inputs)
            self.assertNotIn(old, self.text)

    def test_the_handoff_runs_only_when_a_core_is_chosen(self):
        dispatch = self.text.split("name: Hand over to the core", 1)[1].split("      - name:", 1)[0]
        self.assertIn("env.ODIM_CORE != ''", dispatch)
        self.assertIn("secrets[env.ODIM_CORE_TOKEN_SECRET]", dispatch)
        disabled = self.text.split("name: Record the disabled handoff", 1)[1].split("      - name:", 1)[0]
        self.assertIn("env.ODIM_CORE == ''", disabled)

    def test_the_credentials_are_checked_right_after_the_ssh_setup_so_a_missing_secret_fails_in_seconds(self):
        names = [step["name"] for step in ondemand_steps()]
        check = names.index("Check handoff credentials before provisioning")
        self.assertEqual(check, names.index("Configure SSH") + 1)
        for later in ("Open libvirt tunnel", "Fetch images", "Initialize Terraform"):
            self.assertLess(check, names.index(later), later)

    def test_the_token_is_checked_before_anything_is_provisioned(self):
        check = self.text.split("name: Check handoff credentials before provisioning", 1)[1].split("      - name:", 1)[0]
        self.assertIn('-n "$ODIM_CORE"', check)
        self.assertIn("secrets[env.ODIM_CORE_TOKEN_SECRET]", check)
        self.assertIn("$ODIM_CORE_TOKEN_SECRET secret is required", check)
        self.assertNotIn("CORE_DISPATCH_TOKEN", self.text.replace("ODIM_CORE_TOKEN_SECRET", ""))
        self.assertNotIn("FREE5GC_DISPATCH_TOKEN", self.text)


class ImageBucketWiringTests(unittest.TestCase):
    """The images come from a private bucket that the run reads through a role, so no AWS key is stored in GitHub."""

    def setUp(self):
        self.document = load_workflow("ondemand.yaml")
        self.job = self.document["jobs"]["provision"]
        self.steps = {step["name"]: step for step in self.job["steps"]}

    def test_the_job_may_ask_for_an_oidc_token_and_has_no_other_permission_beyond_reading_the_repository(self):
        self.assertEqual(self.document["permissions"], {"contents": "read"})
        self.assertEqual(self.job["permissions"], {"contents": "read", "id-token": "write"})

    def test_the_job_has_no_environment_because_that_would_change_the_subject_of_the_token(self):
        self.assertNotIn("environment", self.job)

    def test_the_three_settings_are_secrets_and_never_variables_because_the_logs_of_a_public_repository_are_public(self):
        text = (ROOT / ".github/workflows/ondemand.yaml").read_text()
        for name in ("ODIM_IMAGE_BUCKET", "ODIM_AWS_REGION", "ODIM_AWS_ROLE_ARN"):
            with self.subTest(name=name):
                self.assertIn("secrets." + name, text)
                self.assertNotIn("vars." + name, text)

    def test_the_role_step_tests_a_job_level_copy_of_the_role_because_if_cannot_read_the_secrets_context(self):
        self.assertEqual(self.job["env"], {"ODIM_AWS_ROLE_ARN": "${{ secrets.ODIM_AWS_ROLE_ARN }}"})
        self.assertEqual(self.steps["Assume the image reader role"]["if"], "env.ODIM_AWS_ROLE_ARN != ''")

    def test_the_role_comes_from_a_commit_pinned_action_that_hands_the_credentials_over_as_outputs_only(self):
        step = self.steps["Assume the image reader role"]
        self.assertRegex(step["uses"], r"^aws-actions/configure-aws-credentials@[0-9a-f]{40}$")
        self.assertEqual((step["id"], step["if"]), ("image-role", "env.ODIM_AWS_ROLE_ARN != ''"))
        self.assertEqual(step["with"], {"role-to-assume": "${{ secrets.ODIM_AWS_ROLE_ARN }}", "aws-region": "${{ secrets.ODIM_AWS_REGION }}", "mask-aws-account-id": True,
                                        "output-credentials": True, "output-env-credentials": False})
        self.assertNotIn("env", step)

    def test_only_the_fetch_step_receives_the_credentials(self):
        holders = [name for name, step in self.steps.items() if "steps.image-role" in str(step.get("env", "")) + str(step.get("run", "")) + str(step.get("with", ""))]
        self.assertEqual(holders, ["Fetch images"])
        self.assertEqual(self.steps["Fetch images"]["env"], {
            "ODIM_IMAGE_BUCKET": "${{ secrets.ODIM_IMAGE_BUCKET }}",
            "AWS_REGION": "${{ secrets.ODIM_AWS_REGION }}",
            "AWS_ACCESS_KEY_ID": "${{ steps.image-role.outputs.aws-access-key-id }}",
            "AWS_SECRET_ACCESS_KEY": "${{ steps.image-role.outputs.aws-secret-access-key }}",
            "AWS_SESSION_TOKEN": "${{ steps.image-role.outputs.aws-session-token }}",
        })

    def test_the_role_is_assumed_right_before_the_fetch_and_after_the_cheap_checks(self):
        names = [step["name"] for step in self.job["steps"]]
        self.assertEqual(names.index("Fetch images"), names.index("Assume the image reader role") + 1)
        self.assertLess(names.index("Check handoff credentials before provisioning"), names.index("Assume the image reader role"))
        self.assertLess(names.index("Fetch images"), names.index("Initialize Terraform"))

    def test_the_tunnel_forwards_only_the_libvirt_socket(self):
        run = self.steps["Open libvirt tunnel"]["run"]
        self.assertIn("/run/libvirt/libvirt-sock", run)
        for gone in ("18099", "8099", "127.0.0.1"):
            self.assertNotIn(gone, run)
        self.assertNotIn("if", self.steps["Fetch images"])


if __name__ == "__main__":
    unittest.main()
