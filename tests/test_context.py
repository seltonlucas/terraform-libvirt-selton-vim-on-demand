import base64
import unittest
try:
    from scripts import odim_context as context
except ImportError:
    context = None


def p2_inputs():
    return {"cluster_ip": "192.0.2.10", "cluster_name": "cluster-a", "config_base64": base64.b64encode(b"nsName: test\n").decode()}


class ContextTests(unittest.TestCase):
    def test_manual_p2_event_is_normalized_without_changing_values(self):
        self.assertIsNotNone(context, "event normalizer missing")
        source = p2_inputs()
        result = context.normalize_event("p2", "workflow_dispatch", {"inputs": source}, run_id="123", run_attempt="1")
        self.assertEqual(result["cluster_ip"], source["cluster_ip"])
        self.assertEqual(result["config_base64"], source["config_base64"])
        self.assertEqual(result["experiment_id"], "odim-123")
        self.assertEqual(result["minimum_ready_nodes"], 1)


    def test_repository_dispatch_uses_the_same_validated_fields(self):
        source = p2_inputs()
        source["experiment_id"] = "experiment-fixed"
        result = context.normalize_event("p2", "repository_dispatch", {"client_payload": source}, run_id="456", run_attempt="1")
        self.assertEqual(result["experiment_id"], "experiment-fixed")
        self.assertEqual(result["cluster_ip"], "192.0.2.10")

    def test_invalid_addresses_and_configuration_are_rejected(self):
        for key,value in [("cluster_ip", "192.0.2.10;untrusted"), ("cluster_name", "bad name"), ("config_base64", "not-base64"), ("minimum_ready_nodes", "0"), ("readiness_timeout_s", "nan")]:
            with self.subTest(key=key):
                source = p2_inputs()
                source[key] = value
                with self.assertRaises(ValueError):
                    context.normalize_event("p2", "workflow_dispatch", {"inputs": source}, run_id="123", run_attempt="1")



    def test_repository_p1_config_is_a_json_var_file_not_shell_text(self):
        self.assertTrue(hasattr(context, "terraform_inputs"), "Terraform event input normalizer missing")
        source = {"config": {"lab": {"nodes": ["lab-1"], "memory": 4096}}}
        parsed = context.terraform_inputs(source)
        self.assertEqual(parsed, {"mode": "json", "value": source})
        result = context.normalize_event("p1", "repository_dispatch", {"client_payload": source}, run_id="123", run_attempt="1")
        self.assertEqual(result["terraform"], parsed)
        self.assertEqual((result["core"], result["core_ref"]), ("", ""))



    def test_guest_provisioning_is_off_unless_explicitly_true(self):
        base = {"terraform_variables": "config={}"}
        off = context.normalize_event("p1", "workflow_dispatch", {"inputs": base}, run_id="123", run_attempt="1")
        self.assertIs(off["provision_guest"], False)
        for value in [True, "true"]:
            on = context.normalize_event("p1", "workflow_dispatch", {"inputs": dict(base, provision_guest=value)}, run_id="123", run_attempt="1")
            self.assertIs(on["provision_guest"], True)
        for value in ["yes", 1, "TRUE", None]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                context.normalize_event("p1", "workflow_dispatch", {"inputs": dict(base, provision_guest=value)}, run_id="123", run_attempt="1")

    def test_dispatch_requires_configuration_and_explicit_cluster_name(self):
        source = {"terraform_variables": "config={}", "core": "free5gc"}
        with self.assertRaises(ValueError):
            context.normalize_event("p1", "workflow_dispatch", {"inputs": source}, run_id="123", run_attempt="1")

    def test_missing_or_ambiguous_terraform_configuration_is_rejected(self):
        for value in [{}, {"terraform_variables": "x=1", "config": {"a": {}}}, {"config": {}}]:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    context.terraform_inputs(value)



    def test_upstream_attempt_is_not_lost_in_p2(self):
        source = p2_inputs()
        source.update({"upstream_run_id": "123", "upstream_run_attempt": "2"})
        result = context.normalize_event("p2", "workflow_dispatch", {"inputs": source}, run_id="456", run_attempt="1")
        self.assertEqual(result.get("upstream_run_attempt"), 2)




class ScopedAddressRejectionTests(unittest.TestCase):
    def test_scopes_are_rejected_at_every_cluster_address_boundary(self):
        import base64
        from scripts import odim_context, odim_guard, odim_dispatch
        from tests.test_dispatch import context_fixture, report_fixture
        scopes = ["fe80::1%eth0", "fe80::1%" + chr(36) + "(printf ODIM_PROBE)"]
        for address in scopes:
            with self.subTest(address=address):
                payload = {"cluster_ip": address, "cluster_name": "lab", "config_base64": base64.b64encode(b"nsName: test").decode()}
                with self.assertRaises(ValueError):
                    odim_context.normalize_event("p2", "workflow_dispatch", {"inputs": payload}, "1", "1")
                with self.assertRaises(ValueError):
                    odim_context.normalize_event("p1", "workflow_dispatch", {"inputs": {"target_cluster_ip": address, "terraform_variables": "config={}"}}, "1", "1")
                with self.assertRaises(ValueError):
                    odim_guard.SSHProbe(address, password="SYNTHETIC")
                with self.assertRaises(ValueError):
                    odim_guard.select_target({"lab": {"domain": [{"address": address}]}})
                with self.assertRaises(ValueError):
                    odim_guard.rewrite_kubeconfig({}, address)
                context, report = context_fixture(), report_fixture()
                context["cluster_ip"], report["target"]["address"] = address, address
                with self.assertRaises(ValueError):
                    odim_dispatch.build_payload(context, report)


class CoreSelectionTests(unittest.TestCase):
    CONFIG = base64.b64encode(b"nsName: x\n").decode()

    def p1(self, event="workflow_dispatch", **inputs):
        base = {"terraform_variables": "config={}"}
        base.update(inputs)
        body = {"inputs": base} if event == "workflow_dispatch" else {"client_payload": base}
        return context.normalize_event("p1", event, body, run_id="123", run_attempt="1")

    def handoff(self, **extra):
        return self.p1(core="free5gc", cluster_name="cp", config_base64=self.CONFIG, **extra)

    def test_no_core_means_no_handoff_also_when_github_sends_empty_strings(self):
        for result in (self.p1(), self.p1(core="", core_ref="")):
            self.assertEqual((result["core"], result["core_ref"]), ("", ""))

    def test_a_core_selects_its_registered_ref(self):
        result = self.handoff()
        self.assertEqual((result["core"], result["core_ref"]), ("free5gc", "main"))
        self.assertEqual(self.handoff(event="repository_dispatch")["core"], "free5gc")

    def test_the_secret_that_authorises_the_handoff_comes_from_the_registry(self):
        self.assertEqual(self.handoff()["core_token_secret"], "FREE5GC_DISPATCH_TOKEN")
        self.assertEqual(self.p1()["core_token_secret"], "")

    def test_the_ref_can_be_overridden_for_testing_a_branch(self):
        self.assertEqual(self.handoff(core_ref="ci/other-branch")["core_ref"], "ci/other-branch")
        self.assertEqual(self.handoff(core_ref="")["core_ref"], "main")

    def test_unknown_or_unsafe_cores_are_refused(self):
        for name in ("open5gs", "false", "true", "Free5GC", "free5gc ", "x;y", "../free5gc", "a" * 40, 1, True):
            with self.subTest(core=name), self.assertRaises(ValueError):
                self.p1(core=name, cluster_name="cp", config_base64=self.CONFIG)

    def test_a_ref_without_a_core_is_refused_instead_of_silently_ignored(self):
        with self.assertRaises(ValueError):
            self.p1(core_ref="main")

    def test_an_unknown_core_is_refused_even_when_a_ref_is_given(self):
        for name in ("open5gs", "false"):
            with self.subTest(core=name), self.assertRaises(ValueError):
                self.p1(core=name, core_ref="main", cluster_name="cp", config_base64=self.CONFIG)

    def test_bad_refs_are_refused(self):
        for ref in ("a..b", "a b", "a//b", "x/", "-x", "a;b"):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                self.handoff(core_ref=ref)

    def test_the_old_inputs_fail_loudly_so_a_caller_never_believes_a_handoff_is_on(self):
        for key, value in (("dispatch_free5gc", True), ("dispatch_free5gc", False), ("dispatch_free5gc", "false"), ("free5gc_ref", "main")):
            for event in ("workflow_dispatch", "repository_dispatch"):
                with self.subTest(key=key, event=event), self.assertRaises(ValueError):
                    self.p1(event=event, **{key: value})

    def test_a_handoff_needs_a_cluster_name_and_a_config(self):
        with self.assertRaises(ValueError):
            self.p1(core="free5gc", config_base64=self.CONFIG)
        with self.assertRaises(ValueError):
            self.p1(core="free5gc", cluster_name="cp")

    def test_destroy_after_is_refused_together_with_a_core(self):
        # The pipeline would destroy the VM right after it starts the core, while the core is still deploying onto it.
        for value in (True, "true"):
            for event in ("workflow_dispatch", "repository_dispatch"):
                with self.subTest(value=value, event=event), self.assertRaises(ValueError) as caught:
                    self.handoff(event=event, destroy_after=value)
                self.assertIn("destroy_after", str(caught.exception))

    def test_destroy_after_and_a_handoff_are_each_fine_on_their_own(self):
        for value in (True, "true", False, "false"):
            with self.subTest(value=value):
                self.p1(destroy_after=value)
        for value in (False, "false"):
            with self.subTest(handoff=value):
                self.assertEqual(self.handoff(destroy_after=value)["core"], "free5gc")

    def test_a_destroy_after_that_is_not_a_boolean_is_refused(self):
        for value in ("yes", 1, "TRUE", None, []):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.p1(destroy_after=value)

    def test_the_second_stage_does_not_carry_a_core(self):
        result = context.normalize_event("p2", "workflow_dispatch", {"inputs": {"cluster_ip": "192.0.2.10", "cluster_name": "cp", "config_base64": self.CONFIG}}, run_id="1", run_attempt="1")
        self.assertNotIn("core", result)


if __name__ == "__main__":
    unittest.main()
