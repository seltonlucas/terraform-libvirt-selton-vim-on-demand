import datetime
import hashlib
import http.server
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.parse

from scripts import odim_images
from tests import support

ROOT = Path(__file__).resolve().parents[1]
PAYLOAD = os.urandom(300000)
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
BUCKET = "odim-images-0123456789"
REGION = "us-east-1"
CREDENTIALS = ("fake-access-id-0001", "fake/secret+key/0001+abcdefghijklmnopqrstuvwxyz", "fake+session/token==")
REF_A = "image://image-a.qcow2"

# Signatures of GET requests for S3 objects: host, path, region, credentials, date, seconds valid, signature.
# The first row is the example of the AWS documentation for Signature Version 4 in the query string. The others were
# produced by botocore 1.44.9 (S3SigV4QueryAuth) from the same inputs.
SIGNED = [
    ('examplebucket.s3.amazonaws.com', '/test.txt', 'us-east-1', ("AKIAIOSFODNN7" + "EXAMPLE", 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY', ""),
     '20130524T000000Z', 86400, 'aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404'),
    ('odim-images-0123456789.s3.us-east-1.amazonaws.com', '/images/odim-jammy-20261109-qga.qcow2', 'us-east-1', ('fake-access-id-0002', 'fake/secret+with/slashes+and+pluses-0002-abcdefghij', 'fake+token/with+plus/and=equals=='),
     '20261204T231500Z', 900, '0f4ec24d22583f20a9133221e3a4481a76f8b9e2b0c7321c553fb1193cc7fd95'),
    ('127.0.0.1:9000', '/odim-images-0123456789/images/odim-packer-focal-20261130.qcow2', 'sa-east-1', ('fake-access-id-0003', 'another/fake+secret/0003+0123456789abcdefghijklmnop', 'short-token'),
     '20270101T000000Z', 60, '8eb6940e076e1f5f30d2c94a82aa6f8af7c40fe0121e3d83f64b5ef60d1b7f40'),
]

def fake_bucket(testcase, objects):
    """A fake bucket addressed path-style on a loopback port.

    ``objects`` maps an object name to its bytes. Every request is recorded in ``server.seen`` together with whether its
    signature is the one the credentials produce for exactly that host, path and date.
    """
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            parts = urllib.parse.urlsplit(self.path)
            query = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
            host = self.headers.get("Host")
            try:
                moment = datetime.datetime.strptime(query.get("X-Amz-Date", ""), "%Y%m%dT%H%M%SZ")
                again = odim_images.presigned_get("http://" + host, host, parts.path, REGION, CREDENTIALS, moment, int(query.get("X-Amz-Expires", "0")))
            except ValueError:
                again = None
            seen.append({"path": parts.path, "query": query, "host": host, "signed_ok": again == "http://" + host + self.path})
            prefix = "/%s/images/" % BUCKET
            name = parts.path[len(prefix):] if parts.path.startswith(prefix) else None
            if name is not None and name.endswith("-garbage.qcow2"):
                self.wfile.write(b"HTTP/1.1 abc\r\n\r\n")
                self.close_connection = True
                return
            if name is not None and name.endswith("-denied.qcow2"):
                return self.error(403, "AccessDenied")
            body = objects.get(name)
            if body is None:
                return self.error(404, "NoSuchKey")
            sent = body[: len(body) // 2] if name.endswith("-short.qcow2") else body
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(sent)
            self.close_connection = True

        def error(self, status, code):
            body = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><Error><Code>%s</Code><Message>x</Message></Error>" % code).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = support.serve_http(testcase, Handler)
    server.seen = seen
    return server


def environment(server=None, **changes):
    values = {"ODIM_IMAGE_BUCKET": BUCKET, "AWS_REGION": REGION, "AWS_ACCESS_KEY_ID": CREDENTIALS[0], "AWS_SECRET_ACCESS_KEY": CREDENTIALS[1], "AWS_SESSION_TOKEN": CREDENTIALS[2]}
    if server is not None:
        values["AWS_ENDPOINT_URL_S3"] = support.base_url(server)
    values.update(changes)
    return {key: value for key, value in values.items() if value is not None}


def assert_no_secret(testcase, text):
    for secret in CREDENTIALS[1:]:
        testcase.assertNotIn(secret, text)
    for fragment in ("X-Amz", "Signature=", "127.0.0.1", BUCKET):
        testcase.assertNotIn(fragment, text)


def temporary_folder(testcase):
    folder = Path(tempfile.mkdtemp())
    testcase.addCleanup(shutil.rmtree, folder, ignore_errors=True)
    return folder


class DiscoveryTests(unittest.TestCase):
    def test_image_references_are_found_in_json_and_hcl_inputs_once_each_in_order(self):
        data = {"mode": "json", "value": {"config": {"a": {"img": REF_A}, "b": {"img": "image://image-b.qcow2"}, "c": {"img": REF_A}}}}
        self.assertEqual(odim_images.find_image_urls(data), [REF_A, "image://image-b.qcow2"])
        hcl = {"mode": "hcl", "value": 'config={a={img="%s",nodes=["x"]},b={img="image://image-b.qcow2"}}' % REF_A}
        self.assertEqual(odim_images.find_image_urls(hcl), [REF_A, "image://image-b.qcow2"])

    def test_other_locations_are_left_to_the_provider(self):
        for img in ("https://cloud-images.ubuntu.com/jammy/x.img", "http://127.0.0.1:18099/x.qcow2", "s3://bucket/images/x.qcow2", "/img/local.qcow2", "IMAGE://x.qcow2"):
            with self.subTest(img):
                self.assertEqual(odim_images.find_image_urls({"mode": "json", "value": {"config": {"a": {"img": img}}}}), [])

    def test_a_malformed_reference_is_refused_and_never_handed_to_the_provider(self):
        for img in ("image://x.iso", "image://../x.qcow2", "image://a/b.qcow2", "image://x.qcow2?y=1", "image://", "image://.hidden.qcow2", "image://" + "a" * 130 + ".qcow2"):
            for variables in ({"mode": "json", "value": {"config": {"a": {"img": img}}}}, {"mode": "hcl", "value": 'config={a={img="%s"}}' % img}):
                with self.subTest(img[:30], mode=variables["mode"]), self.assertRaises(odim_images.FetchError):
                    odim_images.find_image_urls(variables)

    def test_the_mapping_replaces_exactly_the_mapped_references_in_both_modes(self):
        mapping = {REF_A: "/tmp/odim/images/image-a.qcow2"}
        out = odim_images.apply_image_map({"mode": "json", "value": {"config": {"a": {"img": REF_A, "nodes": ["n"]}, "b": {"img": "https://example.test/o.img"}}}}, mapping)
        self.assertEqual(out["value"]["config"]["a"]["img"], "/tmp/odim/images/image-a.qcow2")
        self.assertEqual(out["value"]["config"]["b"]["img"], "https://example.test/o.img")
        out = odim_images.apply_image_map({"mode": "hcl", "value": 'config={a={img="%s"}}' % REF_A}, mapping)
        self.assertEqual(out["value"], 'config={a={img="/tmp/odim/images/image-a.qcow2"}}')

    def test_an_empty_mapping_changes_nothing(self):
        data = {"mode": "hcl", "value": 'config={a={img="%s"}}' % REF_A}
        self.assertEqual(odim_images.apply_image_map(data, {}), data)

    def test_a_saved_map_keeps_only_image_references_that_point_at_absolute_paths(self):
        folder = temporary_folder(self)
        odim_images.save_map(folder, {REF_A: "/tmp/a.qcow2", "image://image-b.qcow2": "relative.qcow2", "http://127.0.0.1:18099/c.qcow2": "/tmp/c.qcow2"})
        self.assertEqual(odim_images.load_map(folder), {REF_A: "/tmp/a.qcow2"})


class ManifestTests(unittest.TestCase):
    def manifest(self, text):
        path = temporary_folder(self) / "images.sha256"
        path.write_text(text, encoding="utf-8")
        return path

    def test_every_line_pins_a_name_and_blank_lines_are_ignored(self):
        path = self.manifest("%s  a.qcow2\n\n%s  b-1.2.qcow2\n" % ("a" * 64, "0" * 64))
        self.assertEqual(odim_images.load_manifest(path), {"a.qcow2": "a" * 64, "b-1.2.qcow2": "0" * 64})

    def test_lines_that_are_not_in_the_format_of_sha256sum_are_refused(self):
        good = "a" * 64
        for text in ("%s a.qcow2\n" % good, "%s  a.qcow2  extra\n" % good, "%s  a.iso\n" % good, "%s  ../a.qcow2\n" % good, "%s  a.qcow2\n" % good.upper(),
                     "%s  a.qcow2\n" % good[:-1], "%s *a.qcow2\n" % good, "# comment\n"):
            with self.subTest(text[:30]), self.assertRaises(odim_images.FetchError):
                odim_images.load_manifest(self.manifest(text))

    def test_a_name_pinned_twice_an_empty_file_and_a_missing_file_are_refused(self):
        good = "a" * 64
        for text in ("%s  a.qcow2\n%s  a.qcow2\n" % (good, "b" * 64), "", "\n\n"):
            with self.subTest(text[:30]), self.assertRaises(odim_images.FetchError):
                odim_images.load_manifest(self.manifest(text))
        with self.assertRaises(odim_images.FetchError):
            odim_images.load_manifest(temporary_folder(self) / "missing")

    def test_the_manifest_of_the_repository_is_the_default_and_is_well_formed(self):
        self.assertEqual(odim_images.DEFAULT_MANIFEST, ROOT / "images.sha256")
        self.assertTrue(odim_images.load_manifest(odim_images.DEFAULT_MANIFEST))


class PresignTests(unittest.TestCase):
    def sign(self, row):
        host, path, region, credentials, stamp, expires, _ = row
        return odim_images.presigned_get("https://" + host, host, path, region, credentials, datetime.datetime.strptime(stamp, "%Y%m%dT%H%M%SZ"), expires)

    def test_the_signatures_equal_the_published_example_and_the_ones_botocore_makes(self):
        for row in SIGNED:
            with self.subTest(host=row[0]):
                self.assertTrue(self.sign(row).endswith("&X-Amz-Signature=" + row[6]), "the signature differs")

    def test_the_request_carries_the_scope_the_date_the_lifetime_and_only_the_host_header(self):
        host, path, region, credentials, stamp, expires, _ = SIGNED[1]
        url = urllib.parse.urlsplit(self.sign(SIGNED[1]))
        query = dict(urllib.parse.parse_qsl(url.query))
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", host, path))
        self.assertEqual(query["X-Amz-Algorithm"], "AWS4-HMAC-SHA256")
        self.assertEqual(query["X-Amz-Credential"], "%s/%s/%s/s3/aws4_request" % (credentials[0], stamp[:8], region))
        self.assertEqual((query["X-Amz-Date"], query["X-Amz-Expires"], query["X-Amz-SignedHeaders"]), (stamp, str(expires), "host"))
        self.assertEqual(query["X-Amz-Security-Token"], credentials[2])

    def test_the_token_is_sent_only_when_there_is_one(self):
        self.assertNotIn("X-Amz-Security-Token", self.sign(SIGNED[0]))
        self.assertIn("X-Amz-Security-Token=", self.sign(SIGNED[1]))

    def test_the_values_are_percent_encoded_in_the_query_and_left_alone_in_the_path(self):
        url = self.sign(SIGNED[1])
        self.assertIn("%2F", url)
        self.assertIn("%2B", url)
        self.assertNotIn("+", url.split("?", 1)[1])
        self.assertEqual(urllib.parse.urlsplit(url).path, "/images/odim-jammy-20261109-qga.qcow2")

    def test_a_bucket_is_addressed_virtual_host_style_on_the_regional_endpoint_and_path_style_on_a_test_endpoint(self):
        moment = datetime.datetime(2026, 12, 4, 23, 15)
        real = urllib.parse.urlsplit(odim_images.object_url(BUCKET, "x.qcow2", REGION, CREDENTIALS, moment))
        self.assertEqual((real.scheme, real.netloc, real.path), ("https", "%s.s3.%s.amazonaws.com" % (BUCKET, REGION), "/images/x.qcow2"))
        test = urllib.parse.urlsplit(odim_images.object_url(BUCKET, "x.qcow2", REGION, CREDENTIALS, moment, "http://127.0.0.1:9000"))
        self.assertEqual((test.scheme, test.netloc, test.path), ("http", "127.0.0.1:9000", "/%s/images/x.qcow2" % BUCKET))


class FetchTests(unittest.TestCase):
    def fetch(self, objects, name="image-a.qcow2", pinned=None, **changes):
        server = fake_bucket(self, objects)
        folder = temporary_folder(self)
        pinned = {name: DIGEST} if pinned is None else pinned
        return server, folder, lambda: odim_images.fetch_image("image://" + name, folder, pinned, environment(server, **changes))

    def test_a_verified_download_is_saved_timed_and_signed_for_the_host_it_went_to(self):
        server, folder, run = self.fetch({"image-a.qcow2": PAYLOAD})
        result = run()
        self.assertEqual(Path(result["path"]).read_bytes(), PAYLOAD)
        self.assertEqual((result["name"], result["bytes"], result["sha256"], result["verified"]), ("image-a.qcow2", len(PAYLOAD), DIGEST, True))
        self.assertEqual(sorted(result), ["bytes", "mb_per_s", "name", "path", "seconds", "sha256", "verified"])
        self.assertGreater(result["seconds"], 0)
        self.assertGreater(result["mb_per_s"], 0)
        self.assertEqual(Path(result["path"]).stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(server.seen), 1)
        request = server.seen[0]
        self.assertTrue(request["signed_ok"], "the signature does not match the request")
        self.assertEqual(request["path"], "/%s/images/image-a.qcow2" % BUCKET)
        self.assertTrue(request["query"]["X-Amz-Credential"].startswith(CREDENTIALS[0] + "/"))
        self.assertEqual((request["query"]["X-Amz-Security-Token"], request["query"]["X-Amz-SignedHeaders"]), (CREDENTIALS[2], "host"))
        self.assertEqual(request["query"]["X-Amz-Expires"], str(odim_images.PRESIGN_EXPIRES_S))

    def test_a_digest_that_differs_from_the_pin_removes_the_file_and_fails(self):
        _, folder, run = self.fetch({"image-a.qcow2": PAYLOAD}, pinned={"image-a.qcow2": "0" * 64})
        with self.assertRaisesRegex(odim_images.FetchError, "checksum mismatch"):
            run()
        self.assertEqual(list(folder.iterdir()), [])

    def test_a_name_without_a_pin_is_refused_before_any_request(self):
        server, folder, run = self.fetch({"image-a.qcow2": PAYLOAD}, pinned={"other.qcow2": DIGEST})
        with self.assertRaisesRegex(odim_images.FetchError, "no digest"):
            run()
        self.assertEqual((server.seen, list(folder.iterdir())), ([], []))

    def test_a_truncated_download_fails_cleanly_and_leaves_no_file(self):
        _, folder, run = self.fetch({"image-short.qcow2": PAYLOAD}, name="image-short.qcow2")
        with self.assertRaises(odim_images.FetchError):
            run()
        self.assertEqual(list(folder.iterdir()), [])

    def test_a_malformed_http_reply_fails_cleanly_and_leaves_no_file(self):
        _, folder, run = self.fetch({"image-garbage.qcow2": PAYLOAD}, name="image-garbage.qcow2")
        with self.assertRaises(odim_images.FetchError):
            run()
        self.assertEqual(list(folder.iterdir()), [])

    def test_the_answer_of_the_bucket_is_reported_by_status_and_error_code_only(self):
        for name, expected in (("image-denied.qcow2", "HTTP 403 AccessDenied"), ("image-missing.qcow2", "HTTP 404 NoSuchKey")):
            with self.subTest(name):
                _, folder, run = self.fetch({}, name=name)
                with self.assertRaises(odim_images.FetchError) as caught:
                    run()
                self.assertIn(expected, str(caught.exception))
                assert_no_secret(self, str(caught.exception))
                self.assertEqual(list(folder.iterdir()), [])

    def test_an_unreachable_bucket_fails_cleanly_without_the_address_in_the_message(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            closed = "http://127.0.0.1:%d" % sock.getsockname()[1]
        _, folder, run = self.fetch({}, AWS_ENDPOINT_URL_S3=closed)
        with self.assertRaises(odim_images.FetchError) as caught:
            run()
        self.assertIn("failed", str(caught.exception))
        assert_no_secret(self, str(caught.exception))
        self.assertEqual(list(folder.iterdir()), [])

    def test_an_image_larger_than_the_limit_is_refused(self):
        _, folder, run = self.fetch({"image-a.qcow2": PAYLOAD})
        original = odim_images.MAX_BYTES
        odim_images.MAX_BYTES = len(PAYLOAD) - 1
        self.addCleanup(setattr, odim_images, "MAX_BYTES", original)
        with self.assertRaisesRegex(odim_images.FetchError, "larger"):
            run()
        self.assertEqual(list(folder.iterdir()), [])

    def test_a_setting_that_is_missing_or_malformed_names_the_secret_and_sends_nothing(self):
        cases = (("ODIM_IMAGE_BUCKET", None, "ODIM_IMAGE_BUCKET"), ("ODIM_IMAGE_BUCKET", "Bad_Bucket", "ODIM_IMAGE_BUCKET"), ("ODIM_IMAGE_BUCKET", "has.dots", "ODIM_IMAGE_BUCKET"),
                 ("ODIM_IMAGE_BUCKET", "a" * 64, "ODIM_IMAGE_BUCKET"), ("AWS_REGION", None, "ODIM_AWS_REGION"), ("AWS_REGION", "us_east_1", "ODIM_AWS_REGION"),
                 ("AWS_REGION", "../x", "ODIM_AWS_REGION"), ("AWS_ACCESS_KEY_ID", None, "ODIM_AWS_ROLE_ARN"), ("AWS_SECRET_ACCESS_KEY", "", "ODIM_AWS_ROLE_ARN"),
                 ("AWS_SESSION_TOKEN", None, "ODIM_AWS_ROLE_ARN"))
        for key, value, variable in cases:
            with self.subTest(key=key, value=value):
                server, folder, run = self.fetch({"image-a.qcow2": PAYLOAD}, **{key: value})
                with self.assertRaises(odim_images.FetchError) as caught:
                    run()
                self.assertIn(variable, str(caught.exception))
                self.assertIn("repository secrets", str(caught.exception))
                assert_no_secret(self, str(caught.exception))
                self.assertEqual((server.seen, list(folder.iterdir())), ([], []))

    def test_a_stray_space_or_newline_around_the_bucket_or_the_region_is_ignored(self):
        # A value pasted into the web form of a secret often carries one.
        server, folder, run = self.fetch({"image-a.qcow2": PAYLOAD}, ODIM_IMAGE_BUCKET=BUCKET + "\n", AWS_REGION=" " + REGION + " \n")
        self.assertEqual(run()["bytes"], len(PAYLOAD))
        self.assertEqual(server.seen[0]["path"], "/%s/images/image-a.qcow2" % BUCKET)
        self.assertTrue(server.seen[0]["signed_ok"], "the signature does not match the request")

    def test_only_a_loopback_http_endpoint_is_accepted_as_an_override(self):
        for endpoint in ("https://example.test", "http://example.test:9000", "http://127.0.0.1.example.test:9000", "http://127.0.0.1", "http://127.0.0.1:9000/x", "ftp://127.0.0.1:9000"):
            with self.subTest(endpoint):
                server, folder, run = self.fetch({"image-a.qcow2": PAYLOAD}, AWS_ENDPOINT_URL_S3=endpoint)
                with self.assertRaisesRegex(odim_images.FetchError, "endpoint"):
                    run()
                self.assertEqual((server.seen, list(folder.iterdir())), ([], []))

    def test_only_an_image_reference_is_fetched(self):
        server = fake_bucket(self, {"image-a.qcow2": PAYLOAD})
        for url in ("http://127.0.0.1:18099/image-a.qcow2", "image://x.iso", "image-a.qcow2", ""):
            with self.subTest(url), self.assertRaises(odim_images.FetchError):
                odim_images.fetch_image(url, temporary_folder(self), {"image-a.qcow2": DIGEST}, environment(server))
        self.assertEqual(server.seen, [])


class CLITests(unittest.TestCase):
    def run_cli(self, folder, server, terraform_inputs, command, extra=(), **changes):
        context = folder / "context.json"
        context.write_text(json.dumps({"stage": "p1", "experiment_id": "t", "run_id": "1", "run_attempt": 1, "terraform": terraform_inputs}))
        binary = folder / "bin"
        binary.mkdir(exist_ok=True)
        terraform = binary / "terraform"
        terraform.write_text("#!/usr/bin/env python3\nimport json,sys\nopen(%r,'w').write(json.dumps(sys.argv))\n" % str(folder / "argv.json"))
        terraform.chmod(0o700)
        env = dict(os.environ, PATH=str(binary) + os.pathsep + os.environ["PATH"], GITHUB_ENV=str(folder / "env"), GITHUB_OUTPUT=str(folder / "out"))
        for key in ("ODIM_IMAGE_BUCKET", "AWS_REGION", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_ENDPOINT_URL_S3"):
            env.pop(key, None)
        env.update(environment(server, **changes))
        return subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), command, *extra], cwd=ROOT, env=env, capture_output=True, text=True)

    def fetch(self, folder, server, inputs, pinned=None, **changes):
        manifest = folder / "images.sha256"
        manifest.write_text("".join("%s  %s\n" % (digest, name) for name, digest in ({"image-a.qcow2": DIGEST} if pinned is None else pinned).items()))
        return self.run_cli(folder, server, inputs, "fetch-images", ["--report", str(folder / "metrics" / "image-fetch.json"), "--manifest", str(manifest)], **changes)

    def inputs(self, reference=REF_A):
        return {"mode": "hcl", "value": 'config={a={img="%s",nodes=["n1"]}}' % reference}

    def test_fetch_then_plan_uses_the_local_file_and_records_the_download(self):
        folder = temporary_folder(self)
        server = fake_bucket(self, {"image-a.qcow2": PAYLOAD})
        p = self.fetch(folder, server, self.inputs())
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads((folder / "metrics" / "image-fetch.json").read_text())
        self.assertEqual((data["phase"], data["status"]), ("image_fetch", "ok"))
        self.assertEqual([i["name"] for i in data["images"]], ["image-a.qcow2"])
        self.assertTrue(data["images"][0]["verified"])
        local = folder / "images" / "image-a.qcow2"
        self.assertEqual(local.read_bytes(), PAYLOAD)
        p = self.run_cli(folder, None, self.inputs(), "plan")
        self.assertEqual(p.returncode, 0, p.stderr)
        argv = json.loads((folder / "argv.json").read_text())
        variable = [a for a in argv if a.startswith("-var=config=")][0]
        self.assertIn('img="%s"' % local, variable)
        self.assertNotIn("image://", variable)

    def test_destroy_uses_the_same_local_file(self):
        folder = temporary_folder(self)
        server = fake_bucket(self, {"image-a.qcow2": PAYLOAD})
        inputs = {"mode": "json", "value": {"config": {"a": {"img": REF_A, "nodes": ["n1"]}}}}
        self.assertEqual(self.fetch(folder, server, inputs).returncode, 0)
        self.assertEqual(self.run_cli(folder, None, inputs, "destroy").returncode, 0)
        tfvars = json.loads((folder / "odim.tfvars.json").read_text())
        self.assertEqual(tfvars["config"]["a"]["img"], str(folder / "images" / "image-a.qcow2"))

    def test_without_a_fetch_the_inputs_are_passed_through_unchanged(self):
        folder = temporary_folder(self)
        self.assertEqual(self.run_cli(folder, None, self.inputs(), "plan").returncode, 0)
        argv = json.loads((folder / "argv.json").read_text())
        self.assertTrue(any(REF_A in a for a in argv))

    def test_a_digest_that_is_not_the_pinned_one_fails_the_step_and_keeps_a_failed_report(self):
        folder = temporary_folder(self)
        server = fake_bucket(self, {"image-a.qcow2": PAYLOAD})
        p = self.fetch(folder, server, self.inputs(), pinned={"image-a.qcow2": "f" * 64})
        self.assertNotEqual(p.returncode, 0)
        report = json.loads((folder / "metrics" / "image-fetch.json").read_text())
        self.assertEqual(report["status"], "failed")
        self.assertIn("checksum mismatch", report["reason"])
        self.assertFalse((folder / "images" / "image-a.qcow2").exists())
        self.assertFalse((folder / "images" / "image-map.json").exists())

    def test_an_unpinned_or_malformed_reference_fails_before_any_download(self):
        for reference in ("image://image-b.qcow2", "image://../image-a.qcow2", "image://image-a.iso"):
            with self.subTest(reference):
                folder = temporary_folder(self)
                server = fake_bucket(self, {"image-a.qcow2": PAYLOAD, "image-b.qcow2": PAYLOAD})
                p = self.fetch(folder, server, self.inputs(reference))
                self.assertNotEqual(p.returncode, 0)
                self.assertEqual(json.loads((folder / "metrics" / "image-fetch.json").read_text())["status"], "failed")
                self.assertEqual(server.seen, [])

    def test_a_missing_bucket_setting_fails_the_step_with_the_secret_to_set(self):
        folder = temporary_folder(self)
        server = fake_bucket(self, {"image-a.qcow2": PAYLOAD})
        p = self.fetch(folder, server, self.inputs(), ODIM_IMAGE_BUCKET=None)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("ODIM_IMAGE_BUCKET", p.stderr)
        self.assertIn("repository secrets", p.stderr)
        self.assertEqual(server.seen, [])

    def test_inputs_without_an_image_reference_make_the_fetch_a_recorded_no_op_that_needs_no_manifest_or_credentials(self):
        folder = temporary_folder(self)
        report = folder / "r.json"
        inputs = {"mode": "hcl", "value": 'config={a={img="https://example.test/x.img"}}'}
        p = self.run_cli(folder, None, inputs, "fetch-images", ["--report", str(report), "--manifest", str(folder / "missing")], ODIM_IMAGE_BUCKET=None, AWS_REGION=None, AWS_ACCESS_KEY_ID=None)
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(report.read_text())
        self.assertEqual((data["status"], data["images"]), ("ok", []))

    def test_the_default_manifest_is_the_one_of_the_repository(self):
        folder = temporary_folder(self)
        server = fake_bucket(self, {})
        p = self.run_cli(folder, server, self.inputs("image://not-in-the-repository.qcow2"), "fetch-images", ["--report", str(folder / "r.json")])
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("no digest in images.sha256", p.stderr)

    def test_nothing_secret_reaches_the_report_the_output_or_the_error_stream(self):
        for objects, pinned in (({"image-a.qcow2": PAYLOAD}, None), ({"image-a.qcow2": PAYLOAD}, {"image-a.qcow2": "f" * 64}), ({}, None), ({"image-denied.qcow2": PAYLOAD}, {"image-denied.qcow2": DIGEST})):
            with self.subTest(objects=sorted(objects), pinned=bool(pinned)):
                folder = temporary_folder(self)
                server = fake_bucket(self, objects)
                reference = REF_A if "image-denied.qcow2" not in objects else "image://image-denied.qcow2"
                p = self.fetch(folder, server, self.inputs(reference), pinned=pinned)
                text = p.stdout + p.stderr + (folder / "metrics" / "image-fetch.json").read_text()
                assert_no_secret(self, text)


if __name__ == "__main__":
    unittest.main()
