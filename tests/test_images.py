import hashlib
import http.server
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from scripts import odim_images

ROOT = Path(__file__).resolve().parents[1]
PAYLOAD = os.urandom(300000)
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()


def serve(files):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = files.get(self.path)
            if body is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path.endswith("-garbage.qcow2"):
                self.wfile.write(b"HTTP/1.1 abc\r\n\r\n")
                self.close_connection = True
                return
            sent = body[: len(body) // 2] if self.path.endswith("-short.qcow2") else body
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(sent)
            self.close_connection = True

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class DiscoveryTests(unittest.TestCase):
    URL = "http://127.0.0.1:18099/image-a.qcow2"

    def test_loopback_qcow2_urls_are_found_in_json_and_hcl_inputs_once_each_in_order(self):
        data = {"mode": "json", "value": {"config": {"a": {"img": self.URL}, "b": {"img": "http://127.0.0.1:18099/image-b.qcow2"}, "c": {"img": self.URL}}}}
        self.assertEqual(odim_images.find_image_urls(data), [self.URL, "http://127.0.0.1:18099/image-b.qcow2"])
        hcl = {"mode": "hcl", "value": 'config={a={img="%s",nodes=["x"]},b={img="http://127.0.0.1:18099/image-b.qcow2"}}' % self.URL}
        self.assertEqual(odim_images.find_image_urls(hcl), [self.URL, "http://127.0.0.1:18099/image-b.qcow2"])

    def test_other_locations_and_file_types_are_left_to_the_provider(self):
        for img in ("https://cloud-images.ubuntu.com/jammy/x.img", "http://192.0.2.5:8099/x.qcow2", "http://127.0.0.1:18099/x.iso", "/img/local.qcow2", "http://127.0.0.1:18099/../x.qcow2", "http://127.0.0.1:18099/a/b.qcow2"):
            with self.subTest(img):
                self.assertEqual(odim_images.find_image_urls({"mode": "json", "value": {"config": {"a": {"img": img}}}}), [])

    def test_the_mapping_replaces_exactly_the_mapped_urls_in_both_modes(self):
        mapping = {self.URL: "/tmp/odim/images/image-a.qcow2"}
        out = odim_images.apply_image_map({"mode": "json", "value": {"config": {"a": {"img": self.URL, "nodes": ["n"]}, "b": {"img": "https://example.test/o.img"}}}}, mapping)
        self.assertEqual(out["value"]["config"]["a"]["img"], "/tmp/odim/images/image-a.qcow2")
        self.assertEqual(out["value"]["config"]["b"]["img"], "https://example.test/o.img")
        out = odim_images.apply_image_map({"mode": "hcl", "value": 'config={a={img="%s"}}' % self.URL}, mapping)
        self.assertEqual(out["value"], 'config={a={img="/tmp/odim/images/image-a.qcow2"}}')

    def test_an_empty_mapping_changes_nothing(self):
        data = {"mode": "hcl", "value": 'config={a={img="%s"}}' % self.URL}
        self.assertEqual(odim_images.apply_image_map(data, {}), data)


class FetchTests(unittest.TestCase):
    def fetch(self, files, name="image-a.qcow2"):
        server = serve(files)
        self.addCleanup(server.shutdown)
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(folder, ignore_errors=True))
        url = "http://127.0.0.1:%d/%s" % (server.server_address[1], name)
        return folder, url

    def test_a_verified_download_is_saved_and_timed(self):
        folder, url = self.fetch({"/image-a.qcow2": PAYLOAD, "/image-a.qcow2.sha256": (DIGEST + "  image-a.qcow2\n").encode()})
        result = odim_images.fetch_image(url, folder)
        self.assertEqual(Path(result["path"]).read_bytes(), PAYLOAD)
        self.assertEqual((result["bytes"], result["sha256"], result["verified"]), (len(PAYLOAD), DIGEST, True))
        self.assertGreater(result["seconds"], 0)
        self.assertGreater(result["mb_per_s"], 0)
        self.assertEqual(Path(result["path"]).stat().st_mode & 0o777, 0o600)

    def test_a_checksum_mismatch_removes_the_file_and_fails(self):
        folder, url = self.fetch({"/image-a.qcow2": PAYLOAD, "/image-a.qcow2.sha256": ("0" * 64 + "  image-a.qcow2\n").encode()})
        with self.assertRaises(odim_images.FetchError):
            odim_images.fetch_image(url, folder)
        self.assertEqual(list(folder.iterdir()), [])

    def test_a_missing_checksum_file_is_refused_not_skipped(self):
        folder, url = self.fetch({"/image-a.qcow2": PAYLOAD})
        with self.assertRaises(odim_images.FetchError):
            odim_images.fetch_image(url, folder)
        self.assertEqual(list(folder.iterdir()), [])

    def test_a_checksum_file_for_another_name_is_refused(self):
        folder, url = self.fetch({"/image-a.qcow2": PAYLOAD, "/image-a.qcow2.sha256": (DIGEST + "  other.qcow2\n").encode()})
        with self.assertRaises(odim_images.FetchError):
            odim_images.fetch_image(url, folder)

    def test_a_truncated_download_fails_cleanly_and_leaves_no_file(self):
        folder, url = self.fetch({"/image-short.qcow2": PAYLOAD, "/image-short.qcow2.sha256": (DIGEST + "  image-short.qcow2\n").encode()}, name="image-short.qcow2")
        with self.assertRaises(odim_images.FetchError):
            odim_images.fetch_image(url, folder)
        self.assertEqual(list(folder.iterdir()), [])

    def test_a_malformed_http_reply_fails_cleanly_and_leaves_no_file(self):
        folder, url = self.fetch({"/image-garbage.qcow2": PAYLOAD, "/image-garbage.qcow2.sha256": (DIGEST + "  image-garbage.qcow2\n").encode()}, name="image-garbage.qcow2")
        with self.assertRaises(odim_images.FetchError):
            odim_images.fetch_image(url, folder)
        self.assertEqual(list(folder.iterdir()), [])

    def test_an_empty_or_garbled_checksum_file_is_refused(self):
        for body in (b"", b"not a checksum\n", (DIGEST + "  image-a.qcow2  extra\n").encode(), b"abc  image-a.qcow2\n"):
            with self.subTest(body=body[:20]):
                folder, url = self.fetch({"/image-a.qcow2": PAYLOAD, "/image-a.qcow2.sha256": body})
                with self.assertRaises(odim_images.FetchError):
                    odim_images.fetch_image(url, folder)
                self.assertEqual(list(folder.iterdir()), [])

    def test_a_missing_image_fails_cleanly(self):
        folder, url = self.fetch({})
        with self.assertRaises(odim_images.FetchError):
            odim_images.fetch_image(url, folder)
        self.assertEqual(list(folder.iterdir()), [])


class CLITests(unittest.TestCase):
    def run_cli(self, folder, files, terraform_inputs, command, extra=()):
        servers = self.__dict__.setdefault("_servers", {})
        if id(files) not in servers:
            servers[id(files)] = serve(files)
            self.addCleanup(servers[id(files)].shutdown)
        port = servers[id(files)].server_address[1]
        text = json.dumps(terraform_inputs).replace("PORT", str(port))
        context = folder / "context.json"
        context.write_text(json.dumps({"stage": "p1", "experiment_id": "t", "run_id": "1", "run_attempt": 1, "terraform": json.loads(text)}))
        binary = folder / "bin"
        binary.mkdir(exist_ok=True)
        terraform = binary / "terraform"
        terraform.write_text("#!/usr/bin/env python3\nimport json,sys\nopen(%r,'w').write(json.dumps(sys.argv))\n" % str(folder / "argv.json"))
        terraform.chmod(0o700)
        env = dict(os.environ, PATH=str(binary) + os.pathsep + os.environ["PATH"], GITHUB_ENV=str(folder / "env"), GITHUB_OUTPUT=str(folder / "out"))
        return subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), command, *extra], cwd=ROOT, env=env, capture_output=True, text=True)

    def test_fetch_then_plan_uses_the_local_file_and_records_the_download(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            files = {"/image-a.qcow2": PAYLOAD, "/image-a.qcow2.sha256": (DIGEST + "  image-a.qcow2\n").encode()}
            inputs = {"mode": "hcl", "value": 'config={a={img="http://127.0.0.1:PORT/image-a.qcow2",nodes=["n1"]}}'}
            report = folder / "metrics" / "image-fetch.json"
            p = self.run_cli(folder, files, inputs, "fetch-images", ["--report", str(report)])
            self.assertEqual(p.returncode, 0, p.stderr)
            data = json.loads(report.read_text())
            self.assertEqual(data["phase"], "image_fetch")
            self.assertEqual(data["status"], "ok")
            self.assertEqual([i["name"] for i in data["images"]], ["image-a.qcow2"])
            self.assertTrue(data["images"][0]["verified"])
            self.assertNotIn("/", data["images"][0]["name"])
            local = folder / "images" / "image-a.qcow2"
            self.assertEqual(local.read_bytes(), PAYLOAD)
            p = self.run_cli(folder, files, inputs, "plan")
            self.assertEqual(p.returncode, 0, p.stderr)
            argv = json.loads((folder / "argv.json").read_text())
            variable = [a for a in argv if a.startswith("-var=config=")][0]
            self.assertIn('img="%s"' % local, variable)
            self.assertNotIn("127.0.0.1", variable)

    def test_destroy_uses_the_same_local_file(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            files = {"/image-a.qcow2": PAYLOAD, "/image-a.qcow2.sha256": (DIGEST + "  image-a.qcow2\n").encode()}
            inputs = {"mode": "json", "value": {"config": {"a": {"img": "http://127.0.0.1:PORT/image-a.qcow2", "nodes": ["n1"]}}}}
            self.assertEqual(self.run_cli(folder, files, inputs, "fetch-images", ["--report", str(folder / "r.json")]).returncode, 0)
            self.assertEqual(self.run_cli(folder, files, inputs, "destroy").returncode, 0)
            argv = json.loads((folder / "argv.json").read_text())
            tfvars = json.loads((folder / "odim.tfvars.json").read_text())
            self.assertEqual(tfvars["config"]["a"]["img"], str(folder / "images" / "image-a.qcow2"))

    def test_without_a_fetch_the_inputs_are_passed_through_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            inputs = {"mode": "hcl", "value": 'config={a={img="http://127.0.0.1:PORT/image-a.qcow2"}}'}
            self.assertEqual(self.run_cli(folder, {}, inputs, "plan").returncode, 0)
            argv = json.loads((folder / "argv.json").read_text())
            self.assertTrue(any("127.0.0.1" in a for a in argv))

    def test_a_failed_verification_fails_the_step_and_keeps_a_failed_report(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            files = {"/image-a.qcow2": PAYLOAD, "/image-a.qcow2.sha256": ("f" * 64 + "  image-a.qcow2\n").encode()}
            inputs = {"mode": "hcl", "value": 'config={a={img="http://127.0.0.1:PORT/image-a.qcow2"}}'}
            report = folder / "r.json"
            p = self.run_cli(folder, files, inputs, "fetch-images", ["--report", str(report)])
            self.assertNotEqual(p.returncode, 0)
            self.assertEqual(json.loads(report.read_text())["status"], "failed")
            self.assertFalse((folder / "images" / "image-a.qcow2").exists())
            self.assertFalse((folder / "images" / "image-map.json").exists())

    def test_inputs_without_a_loopback_image_make_the_fetch_a_recorded_no_op(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            inputs = {"mode": "hcl", "value": 'config={a={img="https://example.test/x.img"}}'}
            report = folder / "r.json"
            p = self.run_cli(folder, {}, inputs, "fetch-images", ["--report", str(report)])
            self.assertEqual(p.returncode, 0, p.stderr)
            data = json.loads(report.read_text())
            self.assertEqual((data["status"], data["images"]), ("ok", []))


if __name__ == "__main__":
    unittest.main()
