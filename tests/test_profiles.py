import unittest

from scripts import odim_images, odim_profiles

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFxVmD25qafsI4+fDTedAZxFTQ95dAQ3aFtXN58O19xG odim-cluster"


class ProfileTests(unittest.TestCase):
    def inputs(self, profile, **kw):
        return odim_profiles.dispatch_inputs(profile, KEY, "exp-1", **kw)

    def test_clean_uses_the_base_image_and_provisions_the_guest(self):
        data = self.inputs("clean")
        self.assertEqual(data["provision_guest"], "true")
        self.assertIn('img="image://odim-jammy-20261109-qga.qcow2"', data["terraform_variables"])

    def test_prebuilt_uses_the_packer_image_and_does_not_provision(self):
        data = self.inputs("prebuilt")
        self.assertEqual(data["provision_guest"], "false")
        self.assertIn('img="image://odim-packer-focal-20261130.qcow2"', data["terraform_variables"])

    def test_prebuilt_oai_uses_the_oai_image_and_does_not_provision(self):
        data = self.inputs("prebuilt-oai")
        self.assertEqual(data["provision_guest"], "false")
        self.assertIn('img="image://odim-packer-focal-oai-20261223.qcow2"', data["terraform_variables"])

    def test_prebuilt_oai_differs_from_prebuilt_only_in_the_image(self):
        norm = lambda d: dict(d, terraform_variables=d["terraform_variables"].replace("odim-packer-focal-oai-20261223", "IMG").replace("odim-packer-focal-20261130", "IMG"))
        self.assertEqual(norm(self.inputs("prebuilt-oai")), norm(self.inputs("prebuilt")))

    def test_both_profiles_differ_only_in_image_and_provisioning(self):
        clean, prebuilt = self.inputs("clean"), self.inputs("prebuilt")
        norm = lambda d: dict(d, terraform_variables=d["terraform_variables"].replace("odim-jammy-20261109-qga", "IMG").replace("odim-packer-focal-20261130", "IMG"), provision_guest="")
        self.assertEqual(norm(clean), norm(prebuilt))

    def test_common_fields(self):
        data = self.inputs("clean", node="cp02", group="cp", memory=4096, vcpus=3)
        self.assertEqual((data["cluster_name"], data["destroy_after"], data["experiment_id"], data["minimum_ready_nodes"]), ("cp", "true", "exp-1", "1"))
        tv = data["terraform_variables"]
        self.assertTrue(tv.startswith("config={cp={"))
        for fragment in ('nodes=["cp02"]', 'memory="4096"', "vcpus=3", 'pool="cp"', 'libvirt_disk_path="/var/lib/libvirt/pool/cp"', 'cluster_user="packer"', 'ssh_authorized_keys=["%s"]' % KEY):
            self.assertIn(fragment, tv)
        self.assertTrue(all(isinstance(v, str) for v in data.values()))

    def test_destroy_after_can_be_switched_off(self):
        self.assertEqual(self.inputs("clean", destroy_after=False)["destroy_after"], "false")

    def test_unknown_profile_and_bad_values_are_refused(self):
        bad = [("nope", {}), ("clean", {"node": 'x"y'}), ("clean", {"node": ""}), ("clean", {"group": "a b"}), ("clean", {"memory": "1; rm"}), ("clean", {"vcpus": 0}), ("clean", {"vcpus": True}), ("clean", {"vcpus": 2.0}), ("clean", {"memory": 100})]
        for profile, kw in bad:
            with self.subTest(profile=profile, kw=kw), self.assertRaises(ValueError):
                self.inputs(profile, **kw)

    def test_every_profile_image_is_pinned_in_the_repository(self):
        pinned = odim_images.load_manifest(odim_images.DEFAULT_MANIFEST)
        for profile, chosen in odim_profiles.PROFILES.items():
            with self.subTest(profile=profile):
                self.assertIn(chosen["image"], pinned)

    def test_the_inputs_name_the_image_by_reference_and_never_by_address(self):
        for profile in odim_profiles.PROFILES:
            with self.subTest(profile=profile):
                self.assertNotIn("http", self.inputs(profile)["terraform_variables"])

    def test_the_removed_image_port_is_refused(self):
        with self.assertRaises(TypeError):
            self.inputs("clean", image_port=18099)

    def test_public_key_injection_is_refused(self):
        for key in (KEY + '"],evil=["x', KEY + "\nssh-ed25519 AAAA", "ssh-rsa AAAA user", "", 'ssh-ed25519 AAAA"x', "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFxV comment with spaces"):
            with self.subTest(key=key[:30]), self.assertRaises(ValueError):
                odim_profiles.dispatch_inputs("clean", key, "exp-1")

    def test_experiment_id_must_be_a_plain_identifier(self):
        for ident in ("", "a b", "x" * 80, 'a"b', "-lead"):
            with self.subTest(ident=ident), self.assertRaises(ValueError):
                odim_profiles.dispatch_inputs("clean", KEY, ident)


if __name__ == "__main__":
    unittest.main()
