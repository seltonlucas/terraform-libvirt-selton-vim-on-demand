"""The events that start the pipeline from MQTT: what is accepted, what it becomes, and the bridge that moves it."""
import base64
import contextlib
import http.server
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import yaml

from scripts import odim_context
from scripts import odim_events as events
from scripts import odim_mqtt
from scripts import odim_profiles
from tests.fake_broker import FakeBroker
from tests.support import base_url, serve_http, serve_script
from tests.test_docs import table_first_column

ROOT = Path(__file__).resolve().parents[1]
CONFIG = base64.b64encode(b"nsName: test\n").decode()

NOW = datetime(2026, 12, 9, 17, 0, 0, tzinfo=timezone.utc)
KEY = "ssh-ed25519 " + "A" * 68 + " lab"


def github_equal(left, right):
    """The == of a workflow expression. Equal types compare as they are; otherwise both sides become numbers: true is 1, a string that
    is no number is NaN (docs.github.com, Expressions, Operators)."""
    def number(value):
        if isinstance(value, bool):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value) if value.strip() else 0.0
            except ValueError:
                return float("nan")
        return value
    return left == right if type(left) is type(right) else number(left) == number(right)


def stamp(delta_s=0):
    return (NOW + timedelta(seconds=delta_s)).strftime("%Y-%m-%dT%H:%M:%SZ")


def event(resources=None, **changes):
    """A valid event. Keyword arguments replace top-level fields; ``resources`` replaces keys of the resources (None removes one)."""
    base = {"event_id": "a1b2c3d4e5f60718", "event": "horizontal-scaling", "issued_at": stamp(),
            "resources": {"profile": "prebuilt", "nodes": ["cp01"], "pool": "cp", "memory": 6144, "vcpus": 4}}
    base.update(changes)
    for key, value in (resources or {}).items():
        if value is None:
            del base["resources"][key]
        else:
            base["resources"][key] = value
    return base


def raw(**changes):
    return json.dumps(event(**changes)).encode()


class ParseTests(unittest.TestCase):
    def parse(self, payload, **kwargs):
        return events.parse_event(payload, now=NOW, **kwargs)

    def reject(self, payload, code, field=None, **kwargs):
        with self.assertRaises(events.EventRejected) as caught:
            self.parse(payload, **kwargs)
        self.assertEqual(caught.exception.code, code)
        if field is not None:
            self.assertEqual(caught.exception.field, field)

    def test_a_valid_event_is_normalized(self):
        parsed = self.parse(raw())
        self.assertEqual({key: parsed[key] for key in ("event_id", "event", "profile", "node", "pool", "memory", "vcpus", "core")},
                         {"event_id": "a1b2c3d4e5f60718", "event": "horizontal-scaling", "profile": "prebuilt", "node": "cp01", "pool": "cp", "memory": 6144, "vcpus": 4, "core": ""})

    def test_the_three_events_of_the_architecture_are_accepted_and_nothing_else(self):
        for kind in ("handover", "horizontal-scaling", "service-migration"):
            with self.subTest(kind):
                self.assertEqual(self.parse(raw(event=kind))["event"], kind)
        for kind in ("reboot", "", "Handover", None, 7, ["handover"]):
            with self.subTest(kind):
                self.reject(raw(event=kind), "bad_field", "event")

    def test_a_core_from_the_registry_is_accepted(self):
        self.assertEqual(self.parse(raw(core="free5gc"))["core"], "free5gc")
        for core in ("free6gc", "", None, 5):
            with self.subTest(core):
                self.reject(raw(core=core), "bad_field", "core")

    def test_text_that_is_not_one_json_object_is_refused(self):
        for payload in (b"", b"nope", b"\xff\xfe", b'{"a": NaN}', b'{"a": Infinity}', b"{" * 5000):
            with self.subTest(payload[:12]):
                self.reject(payload, "not_json" if len(payload) < 4096 else "too_large")
        for payload in (b"[]", b'"x"', b"1", b"null"):
            with self.subTest(payload):
                self.reject(payload, "not_an_object")

    def test_a_key_that_appears_twice_is_refused(self):
        text = json.dumps(event()).replace('"event": "horizontal-scaling"', '"event": "handover", "event": "horizontal-scaling"')
        self.reject(text.encode(), "duplicate_key", "event")

    def test_a_large_message_is_refused_without_being_parsed(self):
        self.reject(raw(note="x" * 5000), "too_large")
        self.assertEqual(events.MAX_EVENT_BYTES, 4096)

    def test_a_field_nobody_declared_is_refused_at_every_level(self):
        self.reject(raw(ssh_authorized_keys=["ssh-ed25519 AAAA"]), "unknown_field", "ssh_authorized_keys")
        self.reject(raw(destroy_after=False), "unknown_field", "destroy_after")
        self.reject(raw(resources={"img": "image://other.qcow2"}), "unknown_field", "resources.img")

    def test_the_name_of_a_field_is_reported_only_when_it_is_plain_text(self):
        for name, shown in (("destroy_after", "destroy_after"), ("a b", "?"), ("x" * 41, "?"), ("caf\u00e9", "?"), ("new\nline", "?"), ("", "?")):
            with self.subTest(name):
                payload = event()
                payload[name] = 1
                self.reject(json.dumps(payload).encode(), "unknown_field", shown)
        self.reject(b'{"bad key": 1, "bad key": 2}', "duplicate_key", "?")

    def test_every_required_field_is_required(self):
        for name in ("event_id", "event", "issued_at", "resources"):
            with self.subTest(name):
                payload = event()
                del payload[name]
                self.reject(json.dumps(payload).encode(), "missing_field", name)
        for name in ("profile", "nodes", "pool", "memory", "vcpus"):
            with self.subTest(name):
                self.reject(json.dumps(event(resources={name: None})).encode(), "missing_field", "resources." + name)

    def test_the_event_id_is_a_plain_word_of_8_to_48_characters(self):
        for good in ("abcd1234", "a" * 48, "id.with-dots_and-dashes"):
            with self.subTest(good):
                self.parse(raw(event_id=good))
        for bad in ("short", "a" * 49, "has space1", "-leading-dash", "semi;colon1", "", None, 12345678):
            with self.subTest(bad):
                self.reject(raw(event_id=bad), "bad_field", "event_id")

    def test_the_resources_are_checked_one_by_one(self):
        def with_resource(name, value):
            payload = event()
            payload["resources"][name] = value
            return json.dumps(payload).encode()

        cases = {
            "profile": ("hybrid", "", None, 1),
            "pool": ("Cp", "9cp", "c p", "a" * 32, "", None),
            "nodes": ("cp01", [], ["cp01", "cp02"], [1], ["CP01"], None),
            "memory": (1023, 65537, 0, -1, "6144", 6144.0, True, None),
            "vcpus": (0, 17, "4", 4.0, True, None),
        }
        for name, values in cases.items():
            for value in values:
                with self.subTest(name=name, value=value):
                    self.reject(with_resource(name, value), "bad_field", "resources." + name)
        self.assertEqual(self.parse(raw(resources={"profile": "clean", "vcpus": 2, "memory": 4096}))["profile"], "clean")

    def test_the_limits_are_the_ones_the_pipeline_enforces(self):
        # parse_event must accept exactly what odim_profiles.dispatch_inputs accepts, so that no event passes here and fails later
        def pipeline_accepts(**kwargs):
            try:
                odim_profiles.dispatch_inputs("prebuilt", KEY, "x", **kwargs)
                return True
            except ValueError:
                return False

        def bridge_accepts(**resources):
            try:
                self.parse(raw(resources=resources))
                return True
            except events.EventRejected:
                return False

        for memory in (1023, 1024, 65536, 65537):
            with self.subTest(memory=memory):
                self.assertEqual(bridge_accepts(memory=memory), pipeline_accepts(memory=memory))
        for vcpus in (0, 1, 16, 17):
            with self.subTest(vcpus=vcpus):
                self.assertEqual(bridge_accepts(vcpus=vcpus), pipeline_accepts(vcpus=vcpus))
        for name in ("cp", "a", "a" * 31, "a" * 32, "A", "1a", "a_b", "a-b"):
            with self.subTest(name=name):
                self.assertEqual(bridge_accepts(pool=name), pipeline_accepts(group=name))
                self.assertEqual(bridge_accepts(nodes=[name]), pipeline_accepts(node=name))

    def test_the_time_of_issue_must_be_utc_with_a_z_and_a_real_date(self):
        for bad in ("2026-12-09 17:00:00", "2026-12-09T17:00:00+00:00", "2026-13-09T17:00:00Z", "2026-12-09T17:00Z", "yesterday", "", None, 1796835600):
            with self.subTest(bad):
                self.reject(raw(issued_at=bad), "bad_field", "issued_at")

    def test_an_old_event_is_stale_and_one_from_the_future_is_refused(self):
        self.assertEqual(self.parse(raw(issued_at=stamp(-300)))["issued_at"], NOW - timedelta(seconds=300))
        self.reject(raw(issued_at=stamp(-301)), "stale", "issued_at")
        self.assertEqual(self.parse(raw(issued_at=stamp(60)))["event_id"], "a1b2c3d4e5f60718")
        self.reject(raw(issued_at=stamp(61)), "from_the_future", "issued_at")
        self.reject(raw(issued_at=stamp(-61)), "stale", "issued_at", max_age_s=60)
        self.parse(raw(issued_at=stamp(-60)), max_age_s=60)


class RequestTests(unittest.TestCase):
    def build(self, settings=None, **changes):
        settings = settings or events.Settings(public_key=KEY, core_configs={"free5gc": CONFIG})
        return events.build_request(events.parse_event(raw(**changes), now=NOW), settings)

    def normalize(self, body):
        return odim_context.normalize_event("p1", "repository_dispatch", {"client_payload": body["client_payload"]}, "1", "1")

    def test_the_body_is_a_repository_dispatch_of_the_type_the_workflow_listens_for(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/ondemand.yaml").read_text(encoding="utf-8"))
        listens = workflow.get("on", workflow.get(True))["repository_dispatch"]["types"]
        body = self.build()
        self.assertEqual(set(body), {"event_type", "client_payload"})
        self.assertIn(body["event_type"], listens)

    def test_the_payload_is_what_the_experiment_runner_sends_as_inputs_with_the_flags_as_booleans(self):
        expected = odim_profiles.dispatch_inputs("prebuilt", KEY, "mqtt-a1b2c3d4e5f60718", node="cp01", group="cp", memory=6144, vcpus=4, destroy_after=True)
        self.assertEqual(self.build()["client_payload"], dict(expected, destroy_after=True, provision_guest=False))

    def test_the_destroy_flag_is_a_json_boolean_because_the_workflow_compares_it_with_true(self):
        # ondemand.yaml: github.event.client_payload.destroy_after == true. The string "true" is NaN there and the VM would stay.
        workflow = (ROOT / ".github/workflows/ondemand.yaml").read_text(encoding="utf-8")
        self.assertIn("github.event.client_payload.destroy_after == true", workflow)
        self.assertFalse(github_equal("true", True))
        self.assertTrue(github_equal(self.build()["client_payload"]["destroy_after"], True))
        keep = events.Settings(public_key=KEY, destroy_after=False, core_configs={"free5gc": CONFIG})
        self.assertFalse(github_equal(self.build(keep)["client_payload"]["destroy_after"], True))
        self.assertIs(self.build(core="free5gc")["client_payload"]["destroy_after"], False)

    def test_the_pipeline_accepts_the_payload_and_names_the_run_after_the_event(self):
        body = self.build()
        context = self.normalize(body)
        self.assertEqual((context["experiment_id"], context["cluster_name"], context["core"], context["terraform"]["mode"]), ("mqtt-a1b2c3d4e5f60718", "cp", "", "hcl"))
        workflow = (ROOT / ".github/workflows/ondemand.yaml").read_text(encoding="utf-8")
        self.assertIn("ODIM-VIM-${{ inputs.experiment_id || github.event.client_payload.experiment_id", workflow)

    def test_the_key_in_the_vm_is_the_one_the_bridge_holds(self):
        self.assertIn(KEY, self.build()["client_payload"]["terraform_variables"])

    def test_the_vm_is_destroyed_at_the_end_unless_the_setting_or_a_core_says_otherwise(self):
        keep = events.Settings(public_key=KEY, destroy_after=False, core_configs={"free5gc": CONFIG})
        self.assertIs(self.build()["client_payload"]["destroy_after"], True)
        self.assertIs(self.build(keep)["client_payload"]["destroy_after"], False)
        self.assertIs(self.build(core="free5gc")["client_payload"]["destroy_after"], False)

    def test_the_clean_profile_asks_for_guest_provisioning(self):
        self.assertIs(self.build()["client_payload"]["provision_guest"], False)
        self.assertIs(self.build(resources={"profile": "clean"})["client_payload"]["provision_guest"], True)

    def test_a_core_adds_itself_and_its_configuration_and_the_pipeline_accepts_it(self):
        payload = self.build(core="free5gc")["client_payload"]
        self.assertEqual((payload["core"], payload["config_base64"]), ("free5gc", CONFIG))
        context = self.normalize(self.build(core="free5gc"))
        self.assertEqual((context["core"], context["core_ref"], context["cluster_name"]), ("free5gc", "main", "cp"))

    def test_a_core_without_a_configuration_is_refused_before_anything_is_built(self):
        with self.assertRaises(events.EventRejected) as caught:
            self.build(events.Settings(public_key=KEY), core="free5gc")
        self.assertEqual((caught.exception.code, caught.exception.field), ("core_not_configured", "core"))

    def test_the_request_stays_inside_the_limits_of_the_dispatch_api(self):
        for changes in ({}, {"core": "free5gc"}):
            body = self.build(**changes)
            with self.subTest(changes):
                self.assertLessEqual(len(body["event_type"]), 100)
                self.assertLessEqual(len(body["client_payload"]), 10)
                self.assertLessEqual(len(json.dumps(body).encode()), 65535)

    def test_a_payload_with_more_properties_than_the_api_takes_is_refused(self):
        real = odim_profiles.dispatch_inputs

        def with_three_more(*args, **kwargs):
            return dict(real(*args, **kwargs), extra_one="x", extra_two="x", extra_three="x")

        self.assertEqual(len(self.build()["client_payload"]), 8)
        with mock.patch.object(odim_profiles, "dispatch_inputs", side_effect=with_three_more), self.assertRaises(events.EventRejected) as caught:
            self.build()
        self.assertEqual(caught.exception.code, "too_large")

    def test_a_request_that_would_not_fit_is_refused(self):
        big = events.Settings(public_key=KEY, core_configs={"free5gc": "A" * 70000})
        with self.assertRaises(events.EventRejected) as caught:
            self.build(big, core="free5gc")
        self.assertEqual(caught.exception.code, "too_large")


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.path = Path(self.directory) / "state" / "events.jsonl"

    def test_the_ledger_and_its_folder_are_private(self):
        events.Ledger(self.path).record("event-one", "sending", now=NOW)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)

    def test_an_event_that_may_have_started_a_run_counts_as_seen_and_one_that_was_refused_does_not(self):
        for decision, seen in (("sending", True), ("accepted", True), ("unknown", True), ("rejected", False)):
            with self.subTest(decision):
                ledger = events.Ledger(self.path.with_name(decision + ".jsonl"))
                self.assertFalse(ledger.seen("event-one"))
                ledger.record("event-one", decision, now=NOW)
                self.assertEqual(ledger.seen("event-one"), seen)
                self.assertFalse(ledger.seen("event-two"))

    def test_the_last_word_about_an_event_counts(self):
        ledger = events.Ledger(self.path)
        ledger.record("event-one", "sending", now=NOW)
        ledger.record("event-one", "rejected", now=NOW)
        self.assertFalse(ledger.seen("event-one"))
        ledger.record("event-one", "sending", now=NOW)
        self.assertTrue(ledger.seen("event-one"))

    def test_it_remembers_across_a_restart_and_keeps_what_it_was_told(self):
        events.Ledger(self.path).record("event-one", "accepted", now=NOW, experiment_id="mqtt-event-one", run_id=7)
        again = events.Ledger(self.path)
        self.assertTrue(again.seen("event-one"))
        record = json.loads(self.path.read_text().splitlines()[0])
        self.assertEqual((record["event_id"], record["decision"], record["run_id"], record["time"]), ("event-one", "accepted", 7, stamp()))

    def test_the_time_of_the_last_dispatch_ignores_what_never_left(self):
        ledger = events.Ledger(self.path)
        self.assertIsNone(ledger.last_dispatch())
        ledger.record("one", "sending", now=NOW)
        ledger.record("two", "rejected", now=NOW + timedelta(seconds=50))
        self.assertEqual(ledger.last_dispatch(), NOW)
        ledger.record("three", "unknown", now=NOW + timedelta(seconds=90))
        self.assertEqual(ledger.last_dispatch(), NOW + timedelta(seconds=90))

    def test_a_refusal_after_sending_releases_the_interval_it_started(self):
        ledger = events.Ledger(self.path)
        ledger.record("one", "sending", now=NOW)
        self.assertEqual(ledger.last_dispatch(), NOW)
        ledger.record("one", "rejected", now=NOW + timedelta(seconds=1))
        self.assertIsNone(ledger.last_dispatch())
        self.assertIsNone(events.Ledger(self.path).last_dispatch())

    def test_a_ledger_that_is_not_private_or_not_readable_is_refused_instead_of_trusted(self):
        self.path.parent.mkdir(mode=0o700)
        self.path.write_text('{"event_id": "x", "decision": "accepted", "time": "%s"}\n' % stamp())
        self.path.chmod(0o644)
        with self.assertRaises(events.LedgerError):
            events.Ledger(self.path)
        self.path.chmod(0o600)
        events.Ledger(self.path)
        self.path.write_text("not json\n")
        with self.assertRaises(events.LedgerError):
            events.Ledger(self.path)
        self.path.unlink()
        self.path.symlink_to(self.path.parent / "elsewhere")
        with self.assertRaises(events.LedgerError):
            events.Ledger(self.path)


class PostTests(unittest.TestCase):
    TOKEN = "SYNTHETIC_TOKEN_VALUE"
    REPO = "owner/repo"
    BODY = {"event_type": "ondemand", "client_payload": {"experiment_id": "mqtt-abc"}}

    def target(self, server):
        return events.Target(base_url(server), self.REPO, self.TOKEN)

    def test_a_204_is_accepted_and_the_request_is_the_documented_one(self):
        server = serve_script(self, {"/repos/owner/repo/dispatches": (204, {}, b"")})
        outcome = events.post_dispatch(self.target(server), self.BODY)
        self.assertEqual((outcome.decision, outcome.status), ("accepted", 204))
        (method, path, sent), = server.seen
        headers = {name.lower(): value for name, value in sent.items()}  # header names are case-insensitive; urllib capitalizes them its way
        self.assertEqual((method, path), ("POST", "/repos/owner/repo/dispatches"))
        self.assertEqual(json.loads(server.bodies[0]), self.BODY)
        self.assertEqual((headers["authorization"], headers["accept"], headers["x-github-api-version"], headers["content-type"]),
                         ("Bearer " + self.TOKEN, "application/vnd.github+json", "2022-11-28", "application/json"))

    def test_an_answer_that_says_no_is_a_rejection_and_is_not_repeated(self):
        for status in (401, 403, 404, 422, 429):
            with self.subTest(status):
                server = serve_script(self, {"/repos/owner/repo/dispatches": (status, {}, b'{"message": "no"}')})
                outcome = events.post_dispatch(self.target(server), self.BODY)
                self.assertEqual((outcome.decision, outcome.status, len(server.seen)), ("rejected", status, 1))

    def test_a_server_error_leaves_the_outcome_unknown_and_is_not_repeated(self):
        for status in (500, 502, 503):
            with self.subTest(status):
                server = serve_script(self, {"/repos/owner/repo/dispatches": (status, {}, b"")})
                outcome = events.post_dispatch(self.target(server), self.BODY)
                self.assertEqual((outcome.decision, outcome.status, len(server.seen)), ("unknown", status, 1))

    def test_a_redirect_is_not_followed_and_is_a_rejection(self):
        other = serve_script(self, {"/elsewhere": (204, {}, b"")})
        server = serve_script(self, {"/repos/owner/repo/dispatches": (307, {"Location": base_url(other) + "/elsewhere"}, b"")})
        outcome = events.post_dispatch(self.target(server), self.BODY)
        self.assertEqual((outcome.decision, outcome.status, other.seen), ("rejected", 307, []))

    def test_no_answer_at_all_leaves_the_outcome_unknown(self):
        free = socket.socket()
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
        free.close()
        outcome = events.post_dispatch(events.Target("http://127.0.0.1:%d" % port, self.REPO, self.TOKEN), self.BODY)
        self.assertEqual((outcome.decision, outcome.status), ("unknown", None))

        class Slow(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                time.sleep(1)

            def log_message(self, *args):
                pass

        slow = serve_http(self, Slow)
        started = time.monotonic()
        outcome = events.post_dispatch(self.target(slow), self.BODY, timeout=0.2)
        self.assertEqual((outcome.decision, outcome.status), ("unknown", None))
        self.assertLess(time.monotonic() - started, 0.9)

    def test_the_outcome_never_holds_the_token(self):
        server = serve_script(self, {"/repos/owner/repo/dispatches": (404, {}, ("echo " + self.TOKEN).encode())})
        self.assertNotIn(self.TOKEN, repr(events.post_dispatch(self.target(server), self.BODY)))

    def test_only_the_github_api_or_a_loopback_server_is_a_target(self):
        events.Target("https://api.github.com", self.REPO, self.TOKEN)
        events.Target("http://127.0.0.1:8080", self.REPO, self.TOKEN)
        for url in ("http://api.github.com", "https://api.github.example", "https://evil.test", "http://10.0.0.5:8080", "ftp://127.0.0.1"):
            with self.subTest(url), self.assertRaises(ValueError):
                events.Target(url, self.REPO, self.TOKEN)
        for repo in ("", "owner", "owner/repo/extra", "../x", "owner/.."):
            with self.subTest(repo), self.assertRaises(ValueError):
                events.Target("https://api.github.com", repo, self.TOKEN)
        for token in ("", "two words", "line\nbreak", "nul\x00byte", "tab\there", "caf\u00e9"):
            with self.subTest(token), self.assertRaises(ValueError):
                events.Target("https://api.github.com", self.REPO, token)


class FindRunTests(unittest.TestCase):
    def runs(self, *names, created=None):
        stamp_now = created or (datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"workflow_runs": [{"id": 100 + number, "name": name, "event": "repository_dispatch", "created_at": stamp_now, "html_url": "https://github.example/run/%d" % (100 + number)}
                                  for number, name in enumerate(names)]}

    def serve(self, answers):
        """Serve the answers of ``answers`` one after the other; the last one repeats."""
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                body = json.dumps(answers[min(len(seen), len(answers)) - 1]).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = serve_http(self, Handler)
        server.paths = seen
        return server

    def find(self, server, attempts=3, since=None):
        api = events.ex.Api(base_url(server), "SYNTHETIC_TOKEN_VALUE", retries=0, delay=0)
        return events.find_run(api, "owner/repo", "mqtt-abc", since or datetime.now(timezone.utc), attempts=attempts, delay=0, sleep=lambda seconds: None)

    def test_the_run_named_after_the_experiment_is_found_among_the_others(self):
        server = self.serve([self.runs("ODIM-VIM-mqtt-other", "ODIM-VIM-mqtt-abc")])
        run = self.find(server)
        self.assertEqual((run["id"], run["html_url"]), (101, "https://github.example/run/101"))
        self.assertIn("event=repository_dispatch", server.paths[0])

    def test_it_polls_until_the_run_appears(self):
        server = self.serve([self.runs("ODIM-VIM-mqtt-other"), self.runs(), self.runs("ODIM-VIM-mqtt-abc")])
        self.assertEqual(self.find(server)["id"], 100)
        self.assertEqual(len(server.paths), 3)

    def test_a_run_that_never_appears_is_none_and_not_an_error(self):
        server = self.serve([self.runs("ODIM-VIM-mqtt-other")])
        self.assertIsNone(self.find(server, attempts=2))
        self.assertEqual(len(server.paths), 2)

    def test_a_run_of_long_ago_with_the_same_name_is_not_ours(self):
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        server = self.serve([self.runs("ODIM-VIM-mqtt-abc", created=old)])
        self.assertIsNone(self.find(server, attempts=1))


class FakeGithub:
    """The two requests of the bridge, on a loopback port: POST /dispatches (recorded, answered with ``post_status``) and the list of runs."""

    def __init__(self, testcase, ledger_path=None, clock=lambda: datetime.now(timezone.utc)):
        self.posted, self.at_post, self.headers, self.post_status, self.runs_status = [], [], [], [204], [200]
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                outer.posted.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                outer.headers.append({name.lower(): value for name, value in self.headers.items()})
                outer.at_post.append(ledger_path.read_text() if ledger_path is not None and ledger_path.exists() else "")
                self.send_response(outer.post_status[0])
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                runs = [{"id": 900 + number, "name": "ODIM-VIM-" + body["client_payload"]["experiment_id"], "event": "repository_dispatch",
                         "created_at": clock().strftime("%Y-%m-%dT%H:%M:%SZ"), "html_url": "https://github.example/run/%d" % (900 + number)}
                        for number, body in enumerate(outer.posted)]
                answer = json.dumps({"workflow_runs": runs}).encode()
                self.send_response(outer.runs_status[0])
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *args):
                pass

        self.server = serve_http(testcase, Handler)
        self.url = base_url(self.server)


class BridgeTests(unittest.TestCase):
    TOKEN = "SYNTHETIC_TOKEN_VALUE"

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.clock = [NOW]
        self.github = FakeGithub(self, self.directory / "events.jsonl", lambda: self.clock[0])

    def bridge(self, send=True, core_configs=None, **kwargs):
        kwargs.setdefault("api_retries", 0)  # a failing read is repeated after a real pause in production
        settings = events.Settings(public_key=KEY, core_configs={"free5gc": CONFIG} if core_configs is None else core_configs)
        target = events.Target(self.github.url, "owner/repo", self.TOKEN) if send else None
        return events.Bridge(settings, events.Ledger(self.directory / "events.jsonl"), target=target, send=send, clock=lambda: self.clock[0], sleep=lambda seconds: None, **kwargs)

    def message(self, retain=False, payload=None, **changes):
        return odim_mqtt.Message("odim/config-vim/request", raw(**changes) if payload is None else payload, 1, retain, False, 5)

    def ledger_decisions(self):
        path = self.directory / "events.jsonl"
        return [json.loads(line)["decision"] for line in path.read_text().splitlines()] if path.exists() else []

    def test_a_valid_event_is_dispatched_once_and_its_run_is_read_back(self):
        decision = self.bridge().handle(self.message())
        self.assertEqual((decision["decision"], decision["status"], decision["experiment_id"], decision["run_id"], decision["run_url"]),
                         ("accepted", 204, "mqtt-a1b2c3d4e5f60718", 900, "https://github.example/run/900"))
        self.assertEqual(self.github.posted, [events.build_request(events.parse_event(raw(), now=NOW), events.Settings(public_key=KEY))])
        self.assertEqual(self.ledger_decisions(), ["sending", "accepted"])

    def test_the_ledger_has_the_event_before_the_request_leaves(self):
        self.bridge().handle(self.message())
        self.assertIn('"decision": "sending"', self.github.at_post[0])

    def test_a_dry_run_sends_nothing_records_nothing_and_shows_the_request_without_the_core_configuration(self):
        decision = self.bridge(send=False).handle(self.message(core="free5gc"))
        self.assertEqual(decision["decision"], "dry_run")
        self.assertEqual(decision["request"]["event_type"], "ondemand")
        self.assertEqual(decision["request"]["client_payload"]["config_base64"], "<%d characters>" % len(CONFIG))
        self.assertNotIn(CONFIG, json.dumps(decision))
        self.assertEqual((self.github.posted, self.ledger_decisions()), ([], []))
        self.assertEqual(self.bridge().handle(self.message())["decision"], "accepted")

    def test_the_same_event_twice_is_sent_once_even_after_a_restart(self):
        self.assertEqual(self.bridge().handle(self.message())["decision"], "accepted")
        self.assertEqual(self.bridge().handle(self.message())["decision"], "duplicate")
        self.assertEqual(len(self.github.posted), 1)

    def test_a_retained_message_is_ignored_whatever_it_says(self):
        decision = self.bridge().handle(self.message(retain=True))
        self.assertEqual((decision["decision"], decision["reason"], self.github.posted), ("ignored", "retained", []))

    def test_what_is_not_an_event_is_ignored_with_a_reason_and_is_not_echoed(self):
        for payload, reason in ((b"rm -rf / --no-preserve-root", "not_json"), (raw(destroy_after=False), "unknown_field"), (raw(issued_at=stamp(-301)), "stale"), (raw(event="reboot"), "bad_field")):
            with self.subTest(reason):
                decision = self.bridge().handle(self.message(payload=payload))
                self.assertEqual((decision["decision"], decision["reason"]), ("ignored", reason))
                self.assertNotIn("rm -rf", json.dumps(decision))
        self.assertEqual(self.github.posted, [])

    def test_a_core_without_a_configuration_is_ignored(self):
        decision = self.bridge(core_configs={}).handle(self.message(core="free5gc"))
        self.assertEqual((decision["decision"], decision["reason"], self.github.posted), ("ignored", "core_not_configured", []))

    def test_github_saying_no_is_recorded_and_the_event_may_be_tried_again(self):
        self.github.post_status[0] = 404
        decision = self.bridge().handle(self.message())
        self.assertEqual((decision["decision"], decision["status"]), ("rejected", 404))
        self.assertEqual(self.ledger_decisions(), ["sending", "rejected"])
        self.github.post_status[0] = 204
        self.assertEqual(self.bridge().handle(self.message())["decision"], "accepted")
        self.assertEqual(len(self.github.posted), 2)

    def test_an_unknown_outcome_spends_the_event_and_it_is_never_sent_again(self):
        self.github.post_status[0] = 502
        self.assertEqual(self.bridge().handle(self.message())["decision"], "unknown")
        self.github.post_status[0] = 204
        self.assertEqual(self.bridge().handle(self.message())["decision"], "duplicate")
        self.assertEqual(len(self.github.posted), 1)

    def test_a_second_event_too_soon_is_held_back_and_goes_through_when_the_interval_has_passed(self):
        bridge = self.bridge(min_interval_s=300)
        self.assertEqual(bridge.handle(self.message())["decision"], "accepted")
        self.clock[0] = NOW + timedelta(seconds=100)
        decision = bridge.handle(self.message(event_id="second-event-0001", issued_at=stamp(100)))
        self.assertEqual((decision["decision"], decision["retry_in_s"]), ("rate_limited", 200))
        self.assertEqual(len(self.github.posted), 1)
        self.clock[0] = NOW + timedelta(seconds=300)
        self.assertEqual(bridge.handle(self.message(event_id="second-event-0001", issued_at=stamp(300)))["decision"], "accepted")

    def test_the_interval_survives_a_restart_because_it_is_read_from_the_ledger(self):
        self.bridge(min_interval_s=300).handle(self.message())
        decision = self.bridge(min_interval_s=300).handle(self.message(event_id="second-event-0001"))
        self.assertEqual(decision["decision"], "rate_limited")

    def test_a_run_that_is_not_there_yet_does_not_turn_acceptance_into_an_error(self):
        self.github.runs_status[0] = 500
        decision = self.bridge().handle(self.message())
        self.assertEqual((decision["decision"], decision["run_id"]), ("accepted", None))
        self.assertEqual(self.ledger_decisions(), ["sending", "accepted"])

    def test_nothing_is_sent_when_the_ledger_cannot_be_written(self):
        with mock.patch.object(events.Ledger, "record", side_effect=OSError("read-only")):
            decision = self.bridge().handle(self.message())
        self.assertEqual((decision["decision"], decision["reason"], self.github.posted), ("ignored", "ledger_unwritable", []))

    def test_the_decisions_never_hold_the_token(self):
        for status in (204, 404, 502):
            self.github.post_status[0] = status
            decision = self.bridge().handle(self.message(event_id="event-%d-0000" % status))
            self.clock[0] += timedelta(seconds=400)
            self.assertNotIn(self.TOKEN, json.dumps(decision))
        self.assertNotIn(self.TOKEN, (self.directory / "events.jsonl").read_text())

    def test_only_the_events_acted_on_are_counted(self):
        bridge = self.bridge(send=False)
        bridge.handle(self.message(retain=True))
        bridge.handle(self.message(payload=b"nope"))
        self.assertEqual(bridge.acted, 0)
        bridge.handle(self.message())
        self.assertEqual(bridge.acted, 1)

    def test_sending_needs_a_target(self):
        with self.assertRaises(ValueError):
            events.Bridge(events.Settings(public_key=KEY), events.Ledger(self.directory / "x.jsonl"), target=None, send=True)


class BrokerAddressTests(unittest.TestCase):
    def test_host_and_port(self):
        for text, expected in (("127.0.0.1:1883", ("127.0.0.1", 1883)), ("broker.lab:8883", ("broker.lab", 8883)), ("localhost", ("localhost", 1883)),
                               ("[::1]:1884", ("::1", 1884)), ("[::1]", ("::1", 1883))):
            with self.subTest(text):
                self.assertEqual(events.parse_broker(text), expected)

    def test_a_malformed_address_is_refused(self):
        for text in ("", ":1883", "host:abc", "host:0", "host:65536", "a b:1883", "[::1", "host:1883:5", "host:"):
            with self.subTest(text), self.assertRaises(ValueError):
                events.parse_broker(text)

    def test_only_a_loopback_broker_is_trusted_without_encryption(self):
        for host in ("127.0.0.1", "127.0.0.2", "::1", "localhost"):
            with self.subTest(host):
                self.assertTrue(events.loopback_host(host))
        for host in ("192.0.2.1", "broker.lab", "0.0.0.0", "10.7.230.1", "localhost.example", ""):
            with self.subTest(host):
                self.assertFalse(events.loopback_host(host))


class CliTests(unittest.TestCase):
    TOKEN = "SYNTHETIC_TOKEN_VALUE"

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.broker, self.github = FakeBroker(self), FakeGithub(self)
        self.address = "127.0.0.1:%d" % self.broker.port
        self.key, self.token, self.state = self.directory / "id_ed25519.pub", self.directory / "github-actions.env", self.directory / "state" / "events.jsonl"
        self.key.write_text(KEY + "\n")
        self.token.write_text("GITHUB_ACTIONS_TOKEN=%s\n" % self.TOKEN)
        self.token.chmod(0o600)

    def run_main(self, argv, stop=None):
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stderr(err):  # argparse prints its usage there
                code = events.main(argv, out=out, err=err, stop=stop)
        except SystemExit as exit_:
            code = exit_.code
        return code, [json.loads(line) for line in out.getvalue().splitlines()], out.getvalue() + err.getvalue()

    def listen_args(self, *extra):
        return ["listen", "--broker", self.address, "--public-key-file", str(self.key), "--state-file", str(self.state), "--api-url", self.github.url,
                "--repo", "owner/repo", "--token-file", str(self.token), *extra]

    def listening(self, *extra):
        """Start ``listen`` in a thread, wait until it has subscribed, return (thread, result)."""
        result, stop = {}, threading.Event()

        def run():
            result["code"], result["lines"], result["text"] = self.run_main(self.listen_args(*extra), stop=stop.is_set)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(stop.set)
        self.assertTrue(self.broker.wait_for(lambda: self.broker.subscriptions, 3), "the listener did not subscribe")
        return thread, result

    def publish(self, *extra):
        return self.run_main(["publish", "--broker", self.address, *extra])

    def test_publish_sends_one_valid_event_with_qos_1_and_no_retain(self):
        code, lines, _ = self.publish("--event-id", "demo-event-0001")
        self.assertEqual(code, 0)
        (topic, payload, qos, retain), = self.broker.published
        self.assertEqual((topic, qos, retain), ("odim/config-vim/request", 1, False))
        event = events.parse_event(payload)
        self.assertEqual((event["event_id"], event["event"], event["profile"], event["node"], event["pool"], event["memory"], event["vcpus"], event["core"]),
                         ("demo-event-0001", "horizontal-scaling", "prebuilt", "cp01", "cp", 6144, 4, ""))
        self.assertEqual((lines[0]["decision"], lines[0]["event_id"], lines[0]["topic"]), ("published", "demo-event-0001", "odim/config-vim/request"))

    def test_publish_takes_the_event_and_the_resources_from_the_command_line(self):
        self.publish("--event", "handover", "--profile", "clean", "--node", "cp02", "--pool", "edge", "--memory", "8192", "--vcpus", "2", "--core", "free5gc")
        event = events.parse_event(self.broker.published[0][1])
        self.assertEqual((event["event"], event["profile"], event["node"], event["pool"], event["memory"], event["vcpus"], event["core"]),
                         ("handover", "clean", "cp02", "edge", 8192, 2, "free5gc"))

    def test_each_event_gets_an_identifier_of_its_own(self):
        self.publish()
        self.publish()
        ids = {events.parse_event(item[1])["event_id"] for item in self.broker.published}
        self.assertEqual(len(ids), 2)

    def test_publish_refuses_what_the_bridge_would_refuse_and_sends_nothing(self):
        code, _, text = self.publish("--vcpus", "99")
        self.assertEqual((code, self.broker.published), (2, []))
        self.assertIn("vcpus", text)

    def test_publish_to_a_broker_that_is_not_on_this_machine_needs_to_be_told_so(self):
        code, _, text = self.run_main(["publish", "--broker", "192.0.2.1:1883"])
        self.assertEqual(code, 2)
        self.assertIn("--allow-plaintext", text)

    def test_listen_in_a_dry_run_shows_the_request_and_sends_nothing(self):
        thread, result = self.listening()
        self.assertEqual(self.broker.subscriptions, [("odim/config-vim/request", 0x21)])
        self.publish("--event-id", "demo-event-0002")
        thread.join(5)
        self.assertEqual(result["code"], 0)
        decisions = [line["decision"] for line in result["lines"]]
        self.assertEqual(decisions, ["listening", "dry_run", "stopped"])
        listening, shown, stopped = result["lines"]
        self.assertEqual((listening["mode"], listening["max_events"], stopped["reason"]), ("dry_run", 1, "limit"))
        self.assertEqual((shown["experiment_id"], shown["request"]["event_type"]), ("mqtt-demo-event-0002", "ondemand"))
        self.assertEqual(self.github.posted, [])
        self.assertFalse(self.state.exists())

    def test_listen_in_a_dry_run_does_not_even_read_the_token(self):
        self.token.unlink()
        thread, result = self.listening()
        self.publish()
        thread.join(5)
        self.assertEqual(result["code"], 0)

    def test_listen_with_send_dispatches_once_and_keeps_the_token_out_of_every_line(self):
        thread, result = self.listening("--send")
        self.publish("--event-id", "demo-event-0003")
        thread.join(5)
        self.assertEqual(result["code"], 0)
        accepted = [line for line in result["lines"] if line["decision"] == "accepted"]
        self.assertEqual((len(accepted), accepted[0]["status"], accepted[0]["run_id"]), (1, 204, 900))
        self.assertEqual(len(self.github.posted), 1)
        self.assertEqual(self.github.posted[0]["client_payload"]["experiment_id"], "mqtt-demo-event-0003")
        self.assertEqual(self.github.headers[0]["authorization"], "Bearer " + self.TOKEN)
        self.assertNotIn(self.TOKEN, result["text"] + self.state.read_text())
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)

    def test_listen_with_send_and_a_token_it_cannot_trust_stops_before_it_connects(self):
        self.token.chmod(0o644)
        code, _, text = self.run_main(self.listen_args("--send"))
        self.assertEqual((code, self.broker.connects), (2, []))
        self.assertNotIn(self.TOKEN, text)

    def test_listen_stops_after_the_number_of_events_it_acted_on_and_not_after_noise(self):
        thread, result = self.listening("--max-events", "2", "--min-interval-s", "0")
        self.broker.inject("odim/config-vim/request", b"not json at all")
        self.publish("--event-id", "demo-event-0004")
        self.broker.inject("odim/config-vim/request", b'{"event_id": "x"}')
        self.assertTrue(thread.is_alive())
        self.publish("--event-id", "demo-event-0005")
        thread.join(5)
        decisions = [line["decision"] for line in result["lines"]]
        self.assertEqual(decisions, ["listening", "ignored", "dry_run", "ignored", "dry_run", "stopped"])
        self.assertNotIn("not json at all", result["text"])

    def test_listen_reports_a_lost_broker_and_exits_with_3(self):
        thread, result = self.listening()
        self.broker.drop()
        thread.join(5)
        self.assertEqual(result["code"], 3)
        self.assertEqual(result["lines"][-1]["decision"], "stopped")
        self.assertTrue(result["lines"][-1]["reason"].startswith("broker"))

    def test_a_core_needs_its_configuration_from_a_file(self):
        configuration = self.directory / "params.yaml"
        configuration.write_text("nsName: test\n")
        thread, result = self.listening("--core-config", "free5gc=" + str(configuration))
        self.publish("--core", "free5gc", "--vcpus", "4")
        thread.join(5)
        shown = [line for line in result["lines"] if line["decision"] == "dry_run"][0]["request"]["client_payload"]
        self.assertEqual((shown["core"], shown["destroy_after"], shown["config_base64"]), ("free5gc", False, "<%d characters>" % len(base64.b64encode(b"nsName: test\n"))))

    def test_a_core_configuration_that_is_missing_or_malformed_is_refused_at_the_start(self):
        for argument in ("free5gc=" + str(self.directory / "missing.yaml"), "free5gc", "unknown=" + str(self.key), "=x"):
            with self.subTest(argument):
                code, _, _ = self.run_main(self.listen_args("--core-config", argument))
                self.assertEqual((code, self.broker.connects), (2, []))

    def test_the_vm_is_kept_when_asked(self):
        thread, result = self.listening("--keep-vm")
        self.publish()
        thread.join(5)
        shown = [line for line in result["lines"] if line["decision"] == "dry_run"][0]["request"]["client_payload"]
        self.assertIs(shown["destroy_after"], False)

    def test_a_broker_off_this_machine_is_refused_without_the_flag_and_needs_no_flag_for_loopback(self):
        code, _, text = self.run_main(self.listen_args("--broker", "192.0.2.1:1883"))
        self.assertEqual(code, 2)
        self.assertIn("--allow-plaintext", text)
        self.assertEqual(self.broker.connects, [])

    def test_the_broker_credentials_are_sent_and_the_password_file_must_be_private(self):
        password = self.directory / "mqtt-password"
        password.write_text("s3cret\n")
        password.chmod(0o644)
        code, _, text = self.publish("--username", "bridge", "--password-file", str(password))
        self.assertEqual((code, self.broker.connects), (2, []))
        self.assertNotIn("s3cret", text)
        password.chmod(0o600)
        self.broker.users = {("bridge", "s3cret")}
        self.assertEqual(self.publish("--username", "bridge", "--password-file", str(password))[0], 0)
        self.assertEqual([(c["username"], c["password"]) for c in self.broker.connects], [("bridge", "s3cret")])

    def test_a_refused_login_is_a_clear_error_and_exit_3(self):
        self.broker.users = {("bridge", "s3cret")}
        code, _, text = self.publish()
        self.assertEqual(code, 3)
        self.assertIn("refused", text)

    def test_listening_is_reported_only_once_the_subscription_is_in_place(self):
        self.broker.suback_code = 0x8F
        code, lines, text = self.run_main(self.listen_args())
        self.assertEqual(code, 3)
        self.assertNotIn("listening", [line["decision"] for line in lines])
        self.assertEqual(lines[-1]["decision"], "stopped")
        self.assertIn("refused the subscription", text)

    def test_a_refused_login_is_not_reported_as_listening_either(self):
        self.broker.users = {("bridge", "s3cret")}
        code, lines, _ = self.run_main(self.listen_args())
        self.assertEqual(code, 3)
        self.assertEqual([line["decision"] for line in lines], ["stopped"])

    def test_a_ledger_that_cannot_be_trusted_stops_listen_before_it_connects(self):
        self.state.parent.mkdir(mode=0o700)
        self.state.write_text("")
        self.state.chmod(0o644)
        code, _, text = self.run_main(self.listen_args())
        self.assertEqual((code, self.broker.connects), (2, []))
        self.assertIn("mode 600", text)

    def test_when_sending_the_api_is_github_or_a_loopback_server_and_nothing_else(self):
        code, _, _ = self.run_main(self.listen_args("--send", "--api-url", "https://evil.test"))
        self.assertEqual((code, self.broker.connects), (2, []))

    def test_the_limits_must_make_sense(self):
        for argv in (["--max-events", "0"], ["--min-interval-s", "-1"], ["--max-age-s", "0"]):
            with self.subTest(argv):
                self.assertEqual(self.run_main(self.listen_args(*argv))[0], 2)

    def test_the_module_runs_as_a_script_and_lists_its_commands(self):
        done = subprocess.run([sys.executable, "-m", "scripts.odim_events", "--help"], cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("listen", done.stdout)
        self.assertIn("publish", done.stdout)


class DefaultKeyTests(unittest.TestCase):
    """By default the VM accepts the key the two runners send: the public half of CLUSTER_SSH_KEY, which the readiness gate logs in with."""

    def runner_default(self, script):
        source = (ROOT / "scripts" / script).read_text(encoding="utf-8")
        found = re.findall(r'"--pubkey-file", default=str\(Path\.home\(\) / "([^"]+)"\)', source)
        self.assertEqual(len(found), 1, script)
        return str(Path.home() / found[0])

    def test_the_default_key_is_the_one_the_runners_send(self):
        runners = {self.runner_default("odim_experiment.py"), self.runner_default("odim_chain.py")}
        self.assertEqual(len(runners), 1, "the runners disagree")
        self.assertEqual({events.build_parser().parse_args(["listen"]).public_key_file}, runners)


EVENTS_DOC = ROOT / "docs" / "events.md"


class EventsDocumentationTests(unittest.TestCase):
    """docs/events.md says what the code does: its tables list exactly what the parser accepts and the bridge logs, and its numbers are the code's."""

    @classmethod
    def setUpClass(cls):
        cls.doc = EVENTS_DOC.read_text(encoding="utf-8")
        cls.source = (ROOT / "scripts" / "odim_events.py").read_text(encoding="utf-8")

    def section(self, heading):
        self.assertTrue("\n## " + heading + "\n" in self.doc, "no section " + heading)
        return self.doc.split("\n## " + heading + "\n")[1].split("\n## ")[0]

    def first_column(self, heading):
        return [cell.strip("`") for cell in table_first_column(EVENTS_DOC, heading)]

    def test_the_message_table_lists_exactly_the_fields_the_parser_accepts(self):
        accepted = (events.FIELDS - {"resources"}) | {"resources." + name for name in events.RESOURCES}
        self.assertEqual(sorted(self.first_column("The message")), sorted(accepted))

    def test_the_decision_table_lists_exactly_the_decisions_the_code_logs(self):
        outcomes = {"accepted", "rejected", "unknown"}
        for word in outcomes:
            self.assertTrue('"%s"' % word in self.source, word + " is no longer a decision of the code")
        logged = set(re.findall(r'_decision\(now, "(\w+)"', self.source)) | set(re.findall(r'"decision": "(\w+)"', self.source)) | outcomes
        self.assertEqual(sorted(self.first_column("Decisions")), sorted(logged))

    def test_the_ignored_row_lists_exactly_the_reasons_the_code_gives(self):
        given = set(re.findall(r'EventRejected\("(\w+)"', self.source)) | set(re.findall(r'_ignored\(now, "(\w+)"', self.source))
        row = next((line for line in self.section("Decisions").splitlines() if line.startswith("| `ignored` |")), "")
        self.assertEqual(sorted(set(re.findall(r"`(\w+)`", row.split("|")[2])) - {"reason", "field"}), sorted(given))

    def test_the_options_table_names_every_option_of_both_commands(self):
        defined = set(re.findall(r'add_argument\("(--[a-z][a-z-]*)"', self.source))
        listed = set(re.findall(r"`(--[a-z][a-z-]*)", self.section("Options")))
        self.assertEqual(sorted(defined - listed), [])
        self.assertEqual(sorted(listed - defined), [])

    def test_every_default_in_the_options_table_is_the_parsers(self):
        home, checked = str(Path.home()), 0
        for line in self.section("Options").splitlines():
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            options = re.findall(r"--[a-z][a-z-]*", cells[0]) if line.startswith("| `--") and len(cells) == 4 else []
            if len(options) != 1 or cells[2] in ("none", "off"):
                continue
            args = events.build_parser().parse_args(["publish" if cells[1] == "publish" else "listen"])
            value = getattr(args, options[0][2:].replace("-", "_"))
            with self.subTest(options[0]):
                self.assertEqual(cells[2].strip("`"), str(value).replace(home, "~"))
            checked += 1
        self.assertTrue(checked >= 9, "the table has too few defaults to check")

    def test_the_limits_the_doc_names_are_the_codes(self):
        for text in (str(events.MAX_EVENT_BYTES), "%d s ahead" % events.FUTURE_SKEW_S, "%d to %d" % events.MEMORY_MIB, "%d to %d" % events.VCPUS,
                     "%d to %d" % (8, 48), events.TOPIC, str(events.PAYLOAD_MAX_PROPERTIES), events.odim_profiles.NAME.pattern, *events.EVENTS):
            with self.subTest(text):
                self.assertTrue(text in self.doc, "missing in docs/events.md")
        self.assertEqual(events.EVENT_ID.pattern, "[A-Za-z0-9][A-Za-z0-9._-]{7,47}")

    def row(self, heading, first_cell):
        found = [line for line in self.section(heading).splitlines() if line.startswith("| `" + first_cell + "` |")]
        self.assertEqual(len(found), 1, "no single row " + first_cell)
        return found[0].split("|")[2]

    def test_the_rows_that_list_a_choice_list_exactly_the_choices_of_the_code(self):
        self.assertEqual(sorted(re.findall(r"`([a-z-]+)`", self.row("The message", "event"))), sorted(events.EVENTS))
        self.assertEqual(sorted(re.findall(r"`([a-z-]+)`", self.row("The message", "resources.profile"))), sorted(odim_profiles.PROFILES))
        self.assertTrue(events.TOPIC in self.section("The message"), "the topic is not named where the message is described")

    def test_the_property_counts_the_doc_names_are_the_requests(self):
        settings = events.Settings(public_key=KEY, core_configs={"free5gc": CONFIG})
        plain = events.build_request(events.parse_event(raw(), now=NOW), settings)
        with_core = events.build_request(events.parse_event(raw(core="free5gc"), now=NOW), settings)
        sentence = "`client_payload` has %d properties, %d with a core; the API takes at most %d and under 64 KB" % (
            len(plain["client_payload"]), len(with_core["client_payload"]), events.PAYLOAD_MAX_PROPERTIES)
        self.assertTrue(sentence in self.doc, "the property counts in docs/events.md are not the request's")

    def test_the_example_event_is_accepted_and_is_what_publish_sends_by_default(self):
        example = json.loads(re.search(r"```json\n(.*?)\n```", self.section("The message"), re.S).group(1))
        issued = datetime.strptime(example["issued_at"], events.TIME_FORMAT).replace(tzinfo=timezone.utc)
        parsed = events.parse_event(json.dumps(example).encode(), now=issued)
        defaults = events.build_parser().parse_args(["publish"])
        self.assertEqual((parsed["event"], parsed["profile"], parsed["node"], parsed["pool"], parsed["memory"], parsed["vcpus"], parsed["core"]),
                         (defaults.event, defaults.profile, defaults.node, defaults.pool, defaults.memory, defaults.vcpus, defaults.core or ""))

    def test_the_doc_says_the_flags_are_booleans_and_where_the_ledger_is_not_written(self):
        for text in ("JSON boolean", "A dry run does not write"):
            self.assertTrue(text in self.doc, "missing in docs/events.md: " + text)


if __name__ == "__main__":
    unittest.main()
