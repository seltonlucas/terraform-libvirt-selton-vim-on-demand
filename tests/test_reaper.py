import contextlib
import http.client
import io
import json
import unittest
from unittest import mock

from tests import support

try:
    from scripts import odim_reaper as reaper
except ImportError:
    reaper = None

ROOT = "/var/lib/libvirt/pool"


def domain_xml(name, files=(), networks=(), block=(), extra=""):
    disks = "".join("<disk type='file' device='disk'><source file='%s'/></disk>" % f for f in files)
    disks += "".join("<disk type='block' device='disk'><source dev='%s'/></disk>" % b for b in block)
    nets = "".join("<interface type='network'><source network='%s'/></interface>" % n for n in networks)
    return "<domain type='kvm'><name>%s</name><devices>%s%s%s</devices></domain>" % (name, disks, nets, extra)


class FakeVirsh:
    """A tiny libvirt: dictionaries for the objects, the virsh verbs the reaper uses, and a log of every call."""

    def __init__(self, refuse=(), lag=False):
        self.domains, self.networks, self.pools, self.log, self.refuse = {}, set(), {}, [], set(refuse)
        self.ro_log, self.inactive, self.bridges, self.forward = [], set(), {}, {}

    def add_group(self, group, node, running=True, with_domain=True, extra_networks=()):
        path = "%s/%s" % (ROOT, group)
        self.pools["pool-" + group] = {"path": path, "volumes": {"ubuntuqcow-" + node: "%s/ubuntuqcow-%s" % (path, node), node + "-commoninit.iso": "%s/%s-commoninit.iso" % (path, node)}}
        self.networks.add(node + "-net")
        if with_domain:
            files = ["%s/ubuntuqcow-%s" % (path, node), "%s/%s-commoninit.iso" % (path, node)]
            self.domains[node] = {"xml": domain_xml(node, files, [node + "-net"] + list(extra_networks)), "state": "running" if running else "shut off"}

    def __call__(self, argv, timeout=120, **kw):
        import subprocess
        argv = list(argv)
        if argv[1:2] == ["-r"]:
            argv = argv[:1] + argv[2:]
            self.ro_log.append(argv)
        self.log.append(argv)
        args = list(argv[1:])
        if args[:1] == ["-c"]:
            self.uri = args[1]; args = args[2:]
        verb, rest = args[0], args[1:]
        out, rc, err = "", 0, ""
        key = verb + " " + (rest[0] if rest else "")
        if key in self.refuse or verb in self.refuse:
            return subprocess.CompletedProcess(argv, 1, "", "error: operation refused (%s)" % key)
        if verb == "list":
            out = "\n".join(sorted(self.domains)) + "\n\n"
        elif verb == "net-list":
            out = "\n".join(sorted(self.networks)) + "\n\n"
        elif verb == "pool-list":
            out = "\n".join(sorted(p for p in self.pools if "--all" in rest or p not in self.inactive)) + "\n\n"
        elif verb == "net-dumpxml":
            fwd = "<forward mode='%s'/>" % self.forward[rest[0]] if rest[0] in self.forward else ""
            out = "<network><name>%s</name>%s<bridge name='%s'/></network>" % (rest[0], fwd, self.bridges.get(rest[0], "vbr-" + rest[0]))
        elif verb == "dumpxml":
            out = self.domains[rest[0]]["xml"]
        elif verb == "domstate":
            out = self.domains[rest[0]]["state"] + "\n"
        elif verb == "pool-dumpxml":
            out = "<pool type='%s'><name>%s</name><target><path>%s</path></target></pool>" % (self.pools[rest[0]].get("type", "dir"), rest[0], self.pools[rest[0]]["path"])
        elif verb == "vol-list":
            if rest[0] in self.inactive:
                return subprocess.CompletedProcess(argv, 1, "", "error: Requested operation is not valid: storage pool '%s' is not active" % rest[0])
            vols = self.pools[rest[0]]["volumes"]
            out = " Name   Path\n" + "-" * 40 + "\n" + "".join(" %s   %s\n" % (n, p) for n, p in sorted(vols.items())) + "\n"
        elif verb == "destroy":
            if self.domains[rest[0]]["state"] != "running":
                return subprocess.CompletedProcess(argv, 1, "", "error: domain is not running")
            self.domains[rest[0]]["state"] = "shut off"
        elif verb == "undefine":
            del self.domains[rest[0]]
        elif verb == "vol-delete":
            pool = rest[rest.index("--pool") + 1]
            del self.pools[pool]["volumes"][rest[0]]
        elif verb == "pool-destroy":
            pass
        elif verb == "pool-delete":
            if self.pools[rest[0]]["volumes"]:
                return subprocess.CompletedProcess(argv, 1, "", "error: pool is not empty")
        elif verb == "pool-undefine":
            del self.pools[rest[0]]
        elif verb == "net-destroy":
            pass
        elif verb == "net-undefine":
            self.networks.discard(rest[0])
        else:
            return subprocess.CompletedProcess(argv, 1, "", "error: unknown verb " + verb)
        return subprocess.CompletedProcess(argv, rc, out, err)

    def mutating(self):
        return [a for a in self.log if a[3] in ("destroy", "undefine", "vol-delete", "pool-destroy", "pool-delete", "pool-undefine", "net-destroy", "net-undefine")]

    def snapshot(self):
        return (sorted(self.domains), sorted(self.networks), sorted(self.pools), {p: sorted(v["volumes"]) for p, v in self.pools.items()})


def cli(fake, *argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = reaper.main(["--uri", "test:///x"] + list(argv), runner=fake)
        except SystemExit as stop:
            code = stop.code
    return code, out.getvalue(), err.getvalue()


@unittest.skipIf(reaper is None, "reaper missing")
class PlanTests(unittest.TestCase):
    def test_the_closure_of_a_pool_is_found_in_dependency_order(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        code, out, err = cli(fake, "plan", "--group", "cp")
        self.assertEqual(code, 0, err)
        for needle in ("cp01", "pool-cp", "cp01-net", "ubuntuqcow-cp01", "cp01-commoninit.iso", "DRY RUN"):
            self.assertIn(needle, out)
        self.assertEqual(fake.mutating(), [])

    def test_other_groups_are_never_part_of_the_plan(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01"); fake.add_group("worker", "w01")
        code, out, err = cli(fake, "plan", "--group", "cp")
        for needle in ("w01", "pool-worker", "worker"):
            self.assertNotIn(needle, out)

    def test_nothing_to_remove_is_success(self):
        fake = FakeVirsh(); fake.add_group("worker", "w01")
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 0, err)
        self.assertIn("nothing to remove", out)
        self.assertEqual(fake.mutating(), [])

    def test_a_network_shared_with_a_foreign_domain_stops_everything(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        fake.domains["other"] = {"xml": domain_xml("other", ["/srv/other.qcow2"], ["cp01-net"]), "state": "running"}
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 1)
        self.assertIn("shared", err)
        self.assertEqual(fake.mutating(), [])

    def test_a_domain_with_a_disk_outside_the_pool_stops_everything(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        fake.domains["cp01"]["xml"] = domain_xml("cp01", ["%s/cp/ubuntuqcow-cp01" % ROOT, "/srv/precious.qcow2"], ["cp01-net"])
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 1)
        self.assertIn("outside", err)
        self.assertEqual(fake.mutating(), [])
        fake.domains["cp01"]["xml"] = domain_xml("cp01", ["%s/cp/ubuntuqcow-cp01" % ROOT], ["cp01-net"], block=["/dev/vg0/data"])
        self.assertEqual(cli(fake, "apply", "--group", "cp", "--confirm", "cp")[0], 1)
        self.assertEqual(fake.mutating(), [])

    def test_a_pool_that_points_elsewhere_stops_everything(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        fake.pools["pool-cp"]["path"] = "/srv/images"
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 1)
        self.assertEqual(fake.mutating(), [])

    def test_a_network_that_is_not_dedicated_is_kept(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01", extra_networks=["default"]); fake.networks.add("default")
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 0, err)
        self.assertIn("default", fake.networks)
        self.assertIn("kept", out)

    def test_leftovers_of_a_failed_apply_are_cleaned_without_a_domain(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01", with_domain=False)
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 0, err)
        self.assertEqual(fake.snapshot(), ([], [], [], {}))

    def test_hostile_object_names_are_refused_before_any_command_uses_them(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        fake.domains["--connect"] = {"xml": domain_xml("--connect"), "state": "running"}
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 1)
        self.assertEqual(fake.mutating(), [])
        self.assertFalse([a for a in fake.log if "--connect" in a[3:]])

    def test_invalid_groups_never_reach_libvirt(self):
        for bad in ("", "a b", "x;y", "../x", "-x", "a" * 40, "cp/../x"):
            fake = FakeVirsh()
            code, out, err = cli(fake, "apply", "--group", bad, "--confirm", bad)
            self.assertEqual(code, 2, bad)
            self.assertEqual(fake.log, [], bad)


@unittest.skipIf(reaper is None, "reaper missing")
class ApplyTests(unittest.TestCase):
    def test_apply_removes_the_closure_in_order_and_nothing_else(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01"); fake.add_group("worker", "w01")
        before = fake.snapshot()
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 0, err)
        after = fake.snapshot()
        self.assertEqual(after[0], ["w01"]); self.assertEqual(after[1], ["w01-net"]); self.assertEqual(after[2], ["pool-worker"])
        self.assertEqual(after[3], {"pool-worker": before[3]["pool-worker"]})
        verbs = [a[3] for a in fake.mutating()]
        self.assertEqual(verbs, ["destroy", "undefine", "net-destroy", "net-undefine", "vol-delete", "vol-delete", "pool-destroy", "pool-delete", "pool-undefine"])
        self.assertIn("complete", out)

    def test_a_stopped_domain_is_not_destroyed_first(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01", running=False)
        cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertNotIn("destroy", [a[3] for a in fake.mutating()])

    def test_apply_needs_the_group_typed_again(self):
        for confirm in ([], ["--confirm", "other"], ["--confirm", ""]):
            fake = FakeVirsh(); fake.add_group("cp", "cp01")
            code, out, err = cli(fake, "apply", "--group", "cp", *confirm)
            self.assertEqual(code, 2, confirm)
            self.assertEqual(fake.log, [], confirm)

    def test_a_failing_step_stops_the_run_and_later_objects_survive(self):
        fake = FakeVirsh(refuse={"vol-delete ubuntuqcow-cp01"}); fake.add_group("cp", "cp01")
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 1)
        self.assertIn("pool-cp", fake.pools)
        verbs = [a[3] for a in fake.mutating()]
        self.assertNotIn("pool-undefine", verbs)

    def test_a_rerun_after_success_is_a_no_op(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        count = len(fake.mutating())
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 0)
        self.assertEqual(len(fake.mutating()), count)

    def test_objects_that_survive_the_removal_are_a_failure(self):
        class Sticky(FakeVirsh):
            def __call__(self, argv, timeout=120, **kw):
                import subprocess
                if list(argv)[3:4] == ["net-undefine"]:
                    self.log.append(list(argv))
                    return subprocess.CompletedProcess(argv, 0, "", "")
                return super().__call__(argv, timeout, **kw)
        fake = Sticky(); fake.add_group("cp", "cp01")
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 1)
        self.assertIn("still present", err)

    def test_the_connection_uri_is_passed_to_every_command(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertTrue(all(a[:3] == ["virsh", "-c", "test:///x"] for a in fake.log))

    def test_list_shows_everything_and_changes_nothing(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01"); fake.add_group("worker", "w01")
        code, out, err = cli(fake, "list")
        self.assertEqual(code, 0, err)
        for needle in ("cp01", "w01", "pool-worker", "w01-net"):
            self.assertIn(needle, out)
        self.assertEqual(fake.mutating(), [])


@unittest.skipIf(reaper is None, "reaper missing")
class BusyTests(unittest.TestCase):
    def fetch(self, runs):
        calls = []
        def fetch(url, token):
            calls.append(url)
            status = url.split("status=")[1].split("&")[0]
            return {"workflow_runs": [{"id": i} for i in runs.get(status, [])]}
        return fetch, calls

    def test_a_running_or_queued_pipeline_run_makes_the_host_busy(self):
        for status in ("queued", "in_progress", "waiting"):
            fetch, calls = self.fetch({status: [11]})
            self.assertEqual(reaper.pipeline_busy("o/r", "T", "99", fetch), [11], status)

    def test_the_cleanup_run_itself_does_not_count(self):
        fetch, calls = self.fetch({"in_progress": [99]})
        self.assertEqual(reaper.pipeline_busy("o/r", "T", "99", fetch), [])

    def test_an_idle_repository_is_not_busy_and_only_the_pipeline_workflow_is_asked(self):
        fetch, calls = self.fetch({})
        self.assertEqual(reaper.pipeline_busy("o/r", "T", "99", fetch), [])
        self.assertTrue(all("/actions/workflows/ondemand.yaml/runs" in c for c in calls))

    def test_an_unreadable_answer_means_busy_not_idle(self):
        def fetch(url, token):
            raise OSError("down")
        with self.assertRaises(RuntimeError):
            reaper.pipeline_busy("o/r", "T", "99", fetch)

    def test_unsafe_repository_names_are_refused(self):
        with self.assertRaises(ValueError):
            reaper.pipeline_busy("o/r/../x", "T", "99", lambda u, t: {})


@unittest.skipIf(reaper is None, "reaper missing")
class HttpJsonTests(unittest.TestCase):
    """The reaper sends a bearer token to the GitHub API; that token must never travel anywhere else."""
    RUNS = b'{"workflow_runs": [{"id": 4}]}'

    def test_a_redirect_is_not_followed_so_the_token_never_reaches_the_other_origin(self):
        target = support.serve_script(self, {"/stolen": (200, {}, self.RUNS)})
        front = support.serve_script(self, {"/runs": (302, {"Location": support.base_url(target) + "/stolen"}, b"")})
        with self.assertRaises(Exception) as caught:
            reaper.http_json(support.base_url(front) + "/runs", "SYNTHETIC_TOKEN")
        self.assertNotIn("SYNTHETIC_TOKEN", str(caught.exception))
        self.assertEqual(len(front.seen), 1)
        self.assertEqual(target.seen, [])

    def test_a_redirect_makes_the_host_count_as_busy_not_idle(self):
        front = support.serve_script(self, {"/runs": (302, {"Location": "https://example.invalid/runs"}, b"")})
        with self.assertRaises(RuntimeError):
            reaper.pipeline_busy("o/r", "SYNTHETIC_TOKEN", "1", lambda url, token: reaper.http_json(support.base_url(front) + "/runs", token))

    def test_the_answer_is_json_and_the_request_carries_the_token_and_a_user_agent(self):
        server = support.serve_script(self, {"/runs": (200, {"Content-Type": "application/json"}, self.RUNS)})
        self.assertEqual(reaper.http_json(support.base_url(server) + "/runs", "SYNTHETIC_TOKEN"), {"workflow_runs": [{"id": 4}]})
        method, path, headers = server.seen[0]
        self.assertEqual(headers["Authorization"], "Bearer SYNTHETIC_TOKEN")
        self.assertEqual(headers["User-Agent"], "odim-reaper")

    def test_an_error_status_is_an_error_that_does_not_repeat_the_token(self):
        server = support.serve_script(self, {"/runs": (403, {"X-Echo": "SYNTHETIC_TOKEN"}, b"{}")})
        with self.assertRaises(Exception) as caught:
            reaper.http_json(support.base_url(server) + "/runs", "SYNTHETIC_TOKEN")
        self.assertNotIn("SYNTHETIC_TOKEN", str(caught.exception) + repr(caught.exception))

    def test_a_plain_http_url_to_another_host_is_refused_without_connecting(self):
        attempts = []

        def connect(connection):
            attempts.append(connection.host)
            raise OSError("blocked in the test")

        with mock.patch.object(http.client.HTTPConnection, "connect", connect):
            with self.assertRaises(Exception):
                reaper.http_json("http://203.0.113.9/runs", "SYNTHETIC_TOKEN")
        self.assertEqual(attempts, [])


@unittest.skipIf(reaper is None, "reaper missing")
class BoundaryTests(unittest.TestCase):
    def refused(self, fake):
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 1, out + err)
        self.assertEqual(fake.mutating(), [])

    def test_a_sibling_directory_with_the_same_prefix_is_outside_the_pool(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        fake.domains["cp01"]["xml"] = domain_xml("cp01", ["%s/cp/a" % ROOT, "%s/cp-other/b" % ROOT], ["cp01-net"])
        self.refused(fake)

    def test_dotdot_paths_are_outside_the_pool(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        fake.domains["cp01"]["xml"] = domain_xml("cp01", ["%s/cp/a" % ROOT, "%s/cp/../x/b" % ROOT], ["cp01-net"])
        self.refused(fake)

    def test_a_volume_whose_path_leaves_the_pool_stops_everything(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        fake.pools["pool-cp"]["volumes"]["link"] = "/srv/precious.qcow2"
        self.refused(fake)

    def test_a_node_network_that_does_not_exist_is_not_planned(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01", with_domain=False)
        fake.networks.discard("cp01-net")
        code, out, err = cli(fake, "plan", "--group", "cp")
        self.assertEqual(code, 0, err)
        self.assertNotIn("cp01-net", out)

    def test_a_leading_dash_group_is_refused_even_in_the_joined_form(self):
        for argv in (["plan", "--group=-x"], ["apply", "--group=-x", "--confirm=-x"], ["apply", "--group=cp", "--confirm=-cp"]):
            fake = FakeVirsh()
            self.assertEqual(cli(fake, *argv)[0], 2, argv)
            self.assertEqual(fake.log, [], argv)


@unittest.skipIf(reaper is None, "reaper missing")
class InactiveObjectTests(unittest.TestCase):
    def fake(self, verb, message):
        import subprocess
        class F(FakeVirsh):
            def __call__(self, argv, timeout=120, **kw):
                if list(argv)[3:4] == [verb]:
                    self.log.append(list(argv))
                    return subprocess.CompletedProcess(argv, 1, "", message)
                return super().__call__(argv, timeout, **kw)
        f = F(); f.add_group("cp", "cp01")
        return f

    def test_an_already_stopped_network_and_pool_are_not_errors(self):
        for verb in ("net-destroy", "pool-destroy"):
            fake = self.fake(verb, "error: network is not active")
            code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
            self.assertEqual(code, 0, verb + err)
            self.assertEqual(fake.snapshot(), ([], [], [], {}))

    def test_not_active_is_only_tolerated_when_stopping(self):
        for verb in ("net-undefine", "pool-undefine", "pool-delete", "undefine", "vol-delete"):
            fake = self.fake(verb, "error: object is not active")
            code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
            self.assertEqual(code, 1, verb)
            self.assertRegex(err, r"virsh %s( \S+)? failed" % verb)

    def test_other_stop_errors_are_not_swallowed(self):
        fake = self.fake("net-destroy", "error: Failed to open the socket")
        self.assertEqual(cli(fake, "apply", "--group", "cp", "--confirm", "cp")[0], 1)


@unittest.skipIf(reaper is None, "reaper missing")
class BusyCommandTests(unittest.TestCase):
    def run_busy(self, fetch):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = reaper.main(["busy", "--repo", "o/r", "--run-id", "99"], env={"GITHUB_TOKEN": "T"}, fetch=fetch)
        return code, out.getvalue(), err.getvalue()

    def test_exit_codes(self):
        self.assertEqual(self.run_busy(lambda u, t: {"workflow_runs": []})[0], 0)
        code, out, err = self.run_busy(lambda u, t: {"workflow_runs": [{"id": 5}]} if "in_progress" in u else {"workflow_runs": []})
        self.assertEqual(code, 1)
        self.assertIn("5", out)

    def test_an_unreadable_answer_blocks_the_cleanup(self):
        def broken(u, t):
            raise OSError("down")
        self.assertEqual(self.run_busy(broken)[0], 1)



def foreign(fake, name, xml_extra="", files=("/srv/o.qcow2",), networks=()):
    fake.domains[name] = {"xml": domain_xml(name, files, networks, extra=xml_extra), "state": "running"}


@unittest.skipIf(reaper is None, "reaper missing")
class ReviewFindingTests(unittest.TestCase):
    def refused(self, fake, needle=None):
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 1, out + err)
        self.assertEqual(fake.mutating(), [])
        if needle:
            self.assertIn(needle, err)

    def test_a_foreign_domain_using_a_volume_of_the_pool_by_reference_stops_everything(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        foreign(fake, "other", "<disk type='volume' device='disk'><source pool='pool-cp' volume='ubuntuqcow-cp01'/></disk>")
        self.refused(fake, "disks outside the pool")

    def test_a_foreign_domain_with_a_backing_file_in_the_pool_stops_everything(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        foreign(fake, "other", "<disk type='file' device='disk'><source file='/srv/o2.qcow2'/><backingStore type='file'><source file='%s/cp/ubuntuqcow-cp01'/></backingStore></disk>" % ROOT, files=())
        self.refused(fake, "disks outside the pool")

    def test_a_foreign_domain_sharing_a_directory_of_the_pool_stops_everything(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        foreign(fake, "other", "<filesystem type='mount'><source dir='%s/cp/share'/></filesystem>" % ROOT, files=())
        self.refused(fake, "other")

    def test_a_volume_reference_to_a_volume_the_pool_does_not_have_stops_everything(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        fake.domains["cp01"]["xml"] = domain_xml("cp01", [], ["cp01-net"], extra="<disk type='volume' device='disk'><source pool='pool-cp' volume='ghost'/></disk>")
        self.refused(fake, "not a volume")

    def test_a_volume_reference_into_another_pool_is_a_foreign_disk(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        fake.domains["cp01"]["xml"] = domain_xml("cp01", ["%s/cp/ubuntuqcow-cp01" % ROOT], ["cp01-net"], extra="<disk type='volume' device='disk'><source pool='pool-other' volume='data'/></disk>")
        self.refused(fake, "disks outside the pool")

    def test_a_disk_that_is_not_a_volume_of_the_pool_stops_everything(self):
        for path in ("%s/cp/sub/disk.qcow2" % ROOT, "%s/cp/unlisted.qcow2" % ROOT):
            fake = FakeVirsh(); fake.add_group("cp", "cp01")
            fake.domains["cp01"]["xml"] = domain_xml("cp01", ["%s/cp/ubuntuqcow-cp01" % ROOT, path], ["cp01-net"])
            self.refused(fake, "volume")

    def test_a_network_reached_through_its_bridge_is_shared(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        foreign(fake, "other", "<interface type='bridge'><source bridge='vbr-cp01-net'/></interface>")
        self.refused(fake, "shared")

    def test_a_network_that_forwards_onto_a_shared_host_bridge_is_not_blocked_by_other_guests_on_that_bridge(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        fake.forward["cp01-net"] = "bridge"; fake.bridges["cp01-net"] = "br0"
        foreign(fake, "other", "<interface type='bridge'><source bridge='br0'/></interface>")
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 0, err)
        self.assertIn("other", fake.domains)
        self.assertNotIn("cp01-net", fake.networks)

    def test_a_guest_attached_by_network_name_blocks_the_removal_whatever_the_interface_type(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        fake.forward["cp01-net"] = "bridge"; fake.bridges["cp01-net"] = "br0"
        foreign(fake, "other", "<interface type='bridge'><source network='cp01-net' bridge='br0'/></interface>")
        self.refused(fake, "shared")

    def test_the_domain_shape_real_libvirt_reports_is_accepted_and_removed(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        fake.forward["cp01-net"] = "bridge"; fake.bridges["cp01-net"] = "br0"
        fake.domains["cp01"]["xml"] = (
            "<domain type='kvm'><name>cp01</name><devices>"
            "<disk type='volume' device='disk'><driver name='qemu' type='qcow2'/><source pool='pool-cp' volume='ubuntuqcow-cp01' index='2'/><backingStore/><target dev='vda' bus='virtio'/></disk>"
            "<disk type='file' device='cdrom'><source file='%s/cp/cp01-commoninit.iso' index='1'/><backingStore/><target dev='hdd' bus='ide'/></disk>"
            "<interface type='bridge'><source network='cp01-net' portid='x' bridge='br0'/><target dev='vnet0'/></interface>"
            "<channel type='unix'><source mode='bind' path='/run/libvirt/qemu/channel/1-cp01/org.qemu.guest_agent.0'/></channel>"
            "</devices></domain>" % ROOT)
        code, out, err = cli(fake, "plan", "--group", "cp")
        self.assertEqual(code, 0, err)
        for needle in ("domain  cp01", "network cp01-net", "pool    pool-cp"):
            self.assertIn(needle, out)
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 0, err)
        self.assertEqual(fake.snapshot(), ([], [], [], {}))

    def test_a_pool_that_is_not_a_directory_pool_stops_everything(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        fake.pools["pool-cp"]["type"] = "netfs"
        self.refused(fake, "dir")

    def test_an_inactive_pool_is_refused_with_a_clear_message(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        fake.inactive.add("pool-cp")
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 1)
        self.assertIn("REFUSED", err)
        self.assertIn("pool-start", err)
        self.assertEqual(fake.mutating(), [])

    def test_names_that_virsh_would_read_as_an_id_or_uuid_are_refused(self):
        for bad in ("7", "123e4567-e89b-12d3-a456-426614174000"):
            fake = FakeVirsh(); fake.add_group("cp", "cp01")
            fake.domains[bad] = {"xml": domain_xml(bad, ["/srv/x"]), "state": "running"}
            self.refused(fake)

    def test_unrelated_odd_network_and_pool_names_do_not_block_a_group(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        fake.networks.add("my net"); fake.pools["weird pool"] = {"path": "/x", "volumes": {}}
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 0, err)
        self.assertIn("my net", fake.networks); self.assertIn("weird pool", fake.pools)

    def test_a_trailing_newline_does_not_pass_the_group_or_repository_check(self):
        fake = FakeVirsh()
        self.assertEqual(cli(fake, "plan", "--group", "cp\n")[0], 2)
        self.assertEqual(fake.log, [])
        with self.assertRaises(ValueError):
            reaper.pipeline_busy("a/b\n", "T", "1", lambda u, t: {"workflow_runs": []})

    def test_listing_and_planning_use_a_read_only_connection_and_removal_does_not(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        cli(fake, "list"); cli(fake, "plan", "--group", "cp")
        self.assertTrue(fake.log and all(a in fake.ro_log for a in fake.log))
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertTrue(fake.mutating() and not any(a in fake.ro_log for a in fake.mutating()))

    def test_a_partial_failure_never_leaves_the_network_behind_after_a_rerun(self):
        fake = FakeVirsh(refuse={"vol-delete ubuntuqcow-cp01"}); fake.add_group("cp", "cp01")
        self.assertEqual(cli(fake, "apply", "--group", "cp", "--confirm", "cp")[0], 1)
        fake.refuse = set()
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 0, err)
        self.assertEqual(fake.snapshot(), ([], [], [], {}))

    def test_a_host_that_changes_while_planning_is_refused(self):
        class Racy(FakeVirsh):
            def __call__(self, argv, timeout=120, **kw):
                result = super().__call__(argv, timeout, **kw)
                if "vol-list" in list(argv) and not getattr(self, "raced", False):
                    self.raced = True
                    self.pools["pool-cp"]["volumes"]["late"] = "%s/cp/late" % ROOT
                return result
        fake = Racy(); fake.add_group("cp", "cp01")
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 1)
        self.assertIn("changed", err)
        self.assertEqual(fake.mutating(), [])

    def test_runs_that_are_requested_or_pending_make_the_host_busy_and_a_malformed_answer_is_not_idle(self):
        for status in ("requested", "pending"):
            def fetch(url, token, status=status):
                return {"workflow_runs": [{"id": 3}] if "status=" + status in url else []}
            self.assertEqual(reaper.pipeline_busy("o/r", "T", "99", fetch), [3], status)
        with self.assertRaises(RuntimeError):
            reaper.pipeline_busy("o/r", "T", "99", lambda u, t: {"message": "Bad credentials"})



@unittest.skipIf(reaper is None, "reaper missing")
class HelperTests(unittest.TestCase):
    def test_inside_is_a_strict_directory_prefix_without_parent_references(self):
        root = ROOT + "/cp"
        self.assertTrue(reaper.inside(root + "/disk", root))
        for path in (root, root + "-other/disk", root + "x/disk", root + "/../x/disk", root + "/a/../../x", "/srv/disk", ""):
            self.assertFalse(reaper.inside(path, root), path)

    def test_a_hostile_volume_name_is_refused_before_any_command_uses_it(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        fake.pools["pool-cp"]["volumes"]["--evil"] = "%s/cp/--evil" % ROOT
        code, out, err = cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        self.assertEqual(code, 1)
        self.assertEqual(fake.mutating(), [])
        self.assertFalse([a for a in fake.log if "--evil" in a[3:]])

    def test_the_nvram_file_goes_with_the_domain(self):
        fake = FakeVirsh(); fake.add_group("cp", "cp01")
        cli(fake, "apply", "--group", "cp", "--confirm", "cp")
        undefine = [a for a in fake.mutating() if a[3] == "undefine"]
        self.assertEqual(len(undefine), 1)
        self.assertIn("--nvram", undefine[0])


if __name__ == "__main__":
    unittest.main()
