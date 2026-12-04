# Dispatch the on-demand VIM workflow with an image profile, wait for it, and print a timing table.
# Runs are sequential on purpose: one host, one lab, and a failed run stops the series.
import argparse
import datetime
import io
import json
import os
from pathlib import Path
import stat
import sys
import time
import urllib.error
import urllib.request
import zipfile

from . import odim_profiles

WORKFLOW = "ondemand.yaml"
STEPS = {"Fetch images": "fetch", "Terraform Apply": "apply", "Provision target node": "provision", "Wait for target Kubernetes readiness": "gate", "Destroy after the run": "destroy"}


class ExperimentError(Exception):
    pass


def read_token(path):
    path = Path(path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise ExperimentError("token file must be a regular file owned by you with mode 600")
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(lines) != 1 or not lines[0].startswith("GITHUB_ACTIONS_TOKEN=") or len(lines[0]) <= len("GITHUB_ACTIONS_TOKEN="):
        raise ExperimentError("token file must hold exactly one GITHUB_ACTIONS_TOKEN entry")
    return lines[0].split("=", 1)[1].strip().strip("\"'")


class _Transient(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Api:
    def __init__(self, base, token, retries=4, delay=5.0):
        if base != "https://api.github.com" and not (base.startswith("http://127.0.0.1:") and base[len("http://127.0.0.1:"):].isdigit()):
            raise ExperimentError("API base must be https://api.github.com (or a loopback test server)")
        self.base = base
        self._token = token
        self._opener = urllib.request.build_opener(_NoRedirect)
        self._retries = retries
        self._delay = delay

    def request(self, method, url, body=None, auth=True):
        # Reads are retried on network errors, 429 and 5xx; a POST is never repeated (it could start a second run).
        attempts = 1 + (self._retries if method == "GET" else 0)
        for attempt in range(attempts):
            try:
                return self._once(method, url, body, auth)
            except _Transient as error:
                if attempt + 1 == attempts:
                    raise ExperimentError(str(error)) from None
                time.sleep(self._delay * (attempt + 1))

    def _once(self, method, url, body, auth):
        if url.startswith("/"):
            url = self.base + url
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "odim-experiment"}
        if auth and url.startswith(self.base + "/"):
            headers["Authorization"] = "Bearer " + self._token
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self._opener.open(request, timeout=60) as response:
                return response.status, response.read(), dict(response.headers)
        except urllib.error.HTTPError as error:
            error.close()
            if error.code in (301, 302, 303, 307, 308):
                return error.code, b"", dict(error.headers)
            message = "GitHub API answered %d for %s %s" % (error.code, method, url.split("?")[0].replace(self.base, ""))
            if error.code == 429 or error.code >= 500:
                raise _Transient(message) from None
            raise ExperimentError(message) from None
        except (urllib.error.URLError, OSError) as error:
            raise _Transient("GitHub API unreachable (%s)" % type(error).__name__) from None

    def json(self, path):
        return json.loads(self.request("GET", path)[1])


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def dispatch(api, repo, ref, inputs):
    status = api.request("POST", "/repos/%s/actions/workflows/%s/dispatches" % (repo, WORKFLOW), {"ref": ref, "inputs": inputs})[0]
    if status != 204:
        raise ExperimentError("dispatch answered %d" % status)


def find_run(api, repo, experiment_id, since, attempts=12, delay=5):
    for attempt in range(attempts):
        runs = api.json("/repos/%s/actions/runs?event=workflow_dispatch&per_page=30" % repo)["workflow_runs"]
        mine = [run for run in runs if run["name"] == "ODIM-VIM-" + experiment_id and run["created_at"] >= since]
        if mine:
            return max(mine, key=lambda run: run["created_at"])["id"]
        if attempt + 1 < attempts:
            time.sleep(delay)
    raise ExperimentError("the dispatched run did not appear")


def wait(api, repo, run_id, timeout=7200, interval=20):
    deadline = time.monotonic() + timeout
    while True:
        run = api.json("/repos/%s/actions/runs/%d" % (repo, run_id))
        if run["status"] == "completed":
            return run
        if time.monotonic() >= deadline:
            raise ExperimentError("timed out waiting for run %d" % run_id)
        time.sleep(interval)


def _seconds(start, end):
    parse = lambda text: datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    return round((parse(end) - parse(start)).total_seconds())


def step_timings(api, repo, run_id):
    job = api.json("/repos/%s/actions/runs/%d/jobs" % (repo, run_id))["jobs"][0]
    timings = {value: 0 for value in STEPS.values()}
    for step in job["steps"]:
        if step["name"] in STEPS and step.get("started_at") and step.get("completed_at"):
            timings[STEPS[step["name"]]] = _seconds(step["started_at"], step["completed_at"])
    timings["job"] = _seconds(job["started_at"], job["completed_at"])
    return timings


def artifact_json(api, repo, run_id, filename):
    artifacts = api.json("/repos/%s/actions/runs/%d/artifacts" % (repo, run_id))["artifacts"]
    chosen = [item for item in artifacts if item["name"].startswith("readiness-")]
    if not chosen:
        return None
    status, body, headers = api.request("GET", chosen[0]["archive_download_url"])
    if status in (301, 302, 303, 307, 308):
        status, body, headers = api.request("GET", headers.get("Location", ""), auth=False)
    if status != 200:
        return None
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        for name in archive.namelist():
            if name.rsplit("/", 1)[-1] == filename:
                return json.loads(archive.read(name))
    return None


def make_row(profile, run_id, conclusion, timings, fetch):
    image = (fetch or {}).get("images") or [{}]
    image = image[0]
    return {"profile": profile, "run_id": run_id, "conclusion": conclusion, "image": image.get("name"), "image_bytes": image.get("bytes"),
            "fetch_s": timings["fetch"], "fetch_mb_per_s": image.get("mb_per_s"), "apply_s": timings["apply"], "provision_s": timings["provision"], "gate_s": timings["gate"],
            "ready_s": timings["fetch"] + timings["apply"] + timings["provision"] + timings["gate"], "destroy_s": timings["destroy"], "total_s": timings["job"]}


def format_table(rows):
    columns = [("profile", "profile"), ("run_id", "run"), ("conclusion", "result"), ("fetch_s", "fetch"), ("fetch_mb_per_s", "MB/s"), ("apply_s", "apply"), ("provision_s", "prov"),
               ("gate_s", "gate"), ("ready_s", "ready"), ("destroy_s", "destroy"), ("total_s", "total")]
    cells = [[title for _, title in columns]] + [["-" if row[key] is None else str(row[key]) for key, _ in columns] for row in rows]
    widths = [max(len(line[i]) for line in cells) for i in range(len(columns))]
    lines = ["  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip() for line in cells]
    lines.append("seconds; ready = fetch + apply + provision + gate")
    return "\n".join(lines) + "\n"


def run_once(api, repo, ref, profile, public_key, **options):
    experiment_id = "%s-%s" % (profile, datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dt%H%M%S"))
    inputs = odim_profiles.dispatch_inputs(profile, public_key, experiment_id, **options)
    started = now_utc()
    dispatch(api, repo, ref, inputs)
    run_id = find_run(api, repo, experiment_id, started)
    print("%s: run %d dispatched (%s)" % (profile, run_id, experiment_id), flush=True)
    final = wait(api, repo, run_id)
    return make_row(profile, run_id, final["conclusion"], step_timings(api, repo, run_id), artifact_json(api, repo, run_id, "image-fetch.json"))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run the on-demand VIM workflow with image profiles and print a timing table")
    parser.add_argument("--profile", action="append", choices=sorted(odim_profiles.PROFILES), required=True)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--ref", default="main")
    parser.add_argument("--repo", default="seltonlucas/terraform-libvirt-selton-vim-on-demand")
    parser.add_argument("--token-file", default=str(Path.home() / ".config/odim/github-actions.env"))
    parser.add_argument("--pubkey-file", default=str(Path.home() / ".ssh/id_ed25519_odim_cluster.pub"))
    parser.add_argument("--api-base", default="https://api.github.com")
    parser.add_argument("--results", help="append one JSON line per run to this file")
    parser.add_argument("--keep-vms", action="store_true", help="do not destroy the VMs at the end of the run")
    args = parser.parse_args(argv)
    if not 1 <= args.repeat <= 20:
        parser.error("--repeat must be between 1 and 20")
    api = Api(args.api_base, read_token(args.token_file))
    parts = Path(args.pubkey_file).read_text(encoding="utf-8").split()
    public_key = " ".join(parts[:3])
    rows = []
    try:
        for _ in range(args.repeat):
            for profile in args.profile:
                row = run_once(api, args.repo, args.ref, profile, public_key, destroy_after=not args.keep_vms)
                rows.append(row)
                if args.results:
                    with open(args.results, "a", encoding="utf-8") as stream:
                        stream.write(json.dumps(row) + "\n")
                if row["conclusion"] != "success":
                    print("run %d did not succeed; stopping the series so nothing else starts on a host that may need cleanup" % row["run_id"], file=sys.stderr)
                    raise SystemExit(1)
    except ExperimentError as error:
        print("experiment stopped: %s" % error, file=sys.stderr)
        return 2
    finally:
        if rows:
            print(format_table(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
