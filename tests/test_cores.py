import json
import tempfile
import unittest
from pathlib import Path

try:
    from scripts import odim_cores as cores
except ImportError:
    cores = None

ROOT = Path(__file__).resolve().parents[1]
GOOD = {"cores": {"free5gc": {"repository": "owner/free5gc-osm", "workflow": "deploy.yaml", "ref": "main", "token_secret": "FREE5GC_DISPATCH_TOKEN"},
                  "open5gs": {"repository": "owner/open5gs-osm", "workflow": "deploy.yml", "ref": "release/1", "token_secret": "OPEN5GS_DISPATCH_TOKEN"}}}


def write(data):
    directory = tempfile.mkdtemp()
    path = Path(directory) / "cores.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return path


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(cores, "core registry module missing")

    def test_the_shipped_registry_has_free5gc_on_main(self):
        self.assertEqual(cores.resolve("free5gc"), {"repository": "seltonlucas/free5gc-osm", "workflow": "deploy.yaml", "ref": "main", "token_secret": "FREE5GC_DISPATCH_TOKEN"})

    def test_the_shipped_registry_has_oai_on_main(self):
        self.assertEqual(cores.resolve("oai"), {"repository": "seltonlucas/openairinterface-osm", "workflow": "deploy.yaml", "ref": "main", "token_secret": "OAI_DISPATCH_TOKEN"})

    def test_each_core_resolves_to_its_own_repository(self):
        path = write(GOOD)
        self.assertEqual(cores.resolve("open5gs", path)["repository"], "owner/open5gs-osm")
        self.assertEqual(cores.resolve("open5gs", path)["ref"], "release/1")
        self.assertEqual(cores.names(path), ["free5gc", "open5gs"])

    def test_an_unknown_core_is_refused(self):
        for name in ("nothing", "", "FREE5GC", "free5gc ", "../free5gc", None, 5):
            with self.subTest(name=name), self.assertRaises(ValueError):
                cores.resolve(name, write(GOOD))

    def test_malformed_registries_are_refused(self):
        entry = GOOD["cores"]["free5gc"]
        bad = [
            "not json", "[]", {}, {"cores": {}}, {"cores": []}, {"cores": {"free5gc": "owner/x"}},
            {"cores": {"Free5GC": entry}}, {"cores": {"a b": entry}}, {"cores": {"x" * 40: entry}},
            {"cores": {"free5gc": {**entry, "extra": 1}}}, {"cores": {"free5gc": {"repository": "owner/x", "workflow": "d.yaml"}}},
            {"cores": {"free5gc": {**entry, "repository": "no-owner"}}}, {"cores": {"free5gc": {**entry, "repository": "a/b/c"}}},
            {"cores": {"free5gc": {**entry, "repository": "https://github.com/a/b"}}}, {"cores": {"free5gc": {**entry, "repository": "own er/x"}}},
            {"cores": {"free5gc": {**entry, "repository": "owner/.."}}}, {"cores": {"free5gc": {**entry, "repository": "../x"}}},
            {"cores": {"free5gc": {**entry, "workflow": "../deploy.yaml"}}}, {"cores": {"free5gc": {**entry, "workflow": "a/b.yaml"}}},
            {"cores": {"free5gc": {**entry, "workflow": "deploy.sh"}}}, {"cores": {"free5gc": {**entry, "workflow": "deploy.yaml?x=1"}}},
            {"cores": {"free5gc": {**entry, "ref": "a..b"}}}, {"cores": {"free5gc": {**entry, "ref": "a b"}}}, {"cores": {"free5gc": {**entry, "ref": "x/"}}},
            {"cores": {"free5gc": {**entry, "ref": ""}}}, {"cores": {"free5gc": {**entry, "ref": 1}}},
            {"cores": {"free5gc": {k: v for k, v in entry.items() if k != "token_secret"}}},
            {"cores": {"free5gc": {**entry, "token_secret": "CLUSTER_SSH_KEY"}}}, {"cores": {"free5gc": {**entry, "token_secret": "OSM_PASSWORD"}}},
            {"cores": {"free5gc": {**entry, "token_secret": "free5gc_dispatch_token"}}}, {"cores": {"free5gc": {**entry, "token_secret": "X Y_DISPATCH_TOKEN"}}},
            {"cores": {"free5gc": {**entry, "token_secret": "_DISPATCH_TOKEN"}}}, {"cores": {"free5gc": {**entry, "token_secret": "A;B_DISPATCH_TOKEN"}}},
            {"cores": {"free5gc": {**entry, "token_secret": "A_DISPATCH_TOKEN\n"}}}, {"cores": {"free5gc": {**entry, "token_secret": None}}},
        ]
        for data in bad:
            with self.subTest(data=str(data)[:80]), self.assertRaises(ValueError):
                cores.names(write(data))

    def test_a_missing_registry_is_an_error_not_an_empty_one(self):
        with self.assertRaises(ValueError):
            cores.names(Path(tempfile.mkdtemp()) / "absent.json")

    def test_ref_rule_is_shared(self):
        self.assertTrue(cores.valid_ref("ci/readiness-gated-dispatch"))
        for bad in ("", "a..b", "a//b", "a/", "-x", "a b", "a;b", "x" * 200, None):
            self.assertFalse(cores.valid_ref(bad), bad)


if __name__ == "__main__":
    unittest.main()
