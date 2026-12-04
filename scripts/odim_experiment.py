# Dispatch the on-demand VIM workflow with an image profile, wait for it, and print a timing table.
# Runs are sequential on purpose: one host, one lab, and a failed run stops the series.
import argparse
import datetime
import http.client
import io
import json
import os
from pathlib import Path
import random
import stat
import sys
import time
import urllib.error
import zipfile

from . import odim_http, odim_profiles

WORKFLOW = "ondemand.yaml"
# This machine's clock and GitHub's may disagree (a WSL clock jumps after the host sleeps); a run counts as ours when it was created at most this long before we dispatched.
CLOCK_SKEW_S = 120
# Seconds one GitHub API request may take.
API_TIMEOUT_S = 60
STEPS = {"Fetch images": "fetch", "Apply Terraform": "apply", "Provision the target node": "provision", "Wait for Kubernetes readiness": "gate", "Destroy after the run": "destroy"}


class ExperimentError(Exception):
    pass


def read_token(path):
    path = Path(path)
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ExperimentError("token file must be a regular file owned by you with mode 600")
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise ExperimentError("cannot read the token file %s (%s)" % (path, type(error).__name__)) from None
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) != 1 or not lines[0].startswith("GITHUB_ACTIONS_TOKEN=") or len(lines[0]) <= len("GITHUB_ACTIONS_TOKEN="):
        raise ExperimentError("token file must hold exactly one GITHUB_ACTIONS_TOKEN entry")
    return lines[0].split("=", 1)[1].strip().strip("\"'")


def read_public_key(path):
    try:
        parts = Path(path).read_text(encoding="utf-8").split()
    except (OSError, UnicodeError) as error:
        raise ExperimentError("cannot read the public key file %s (%s)" % (path, type(error).__name__)) from None
    key = " ".join(parts[:3])
    if not odim_profiles.KEY.fullmatch(key):
        raise ExperimentError("the public key file %s does not hold an ssh-ed25519 public key" % path)
    return key


def check_results_file(path):
    # A run can take an hour: find out now, not after it, that its row has nowhere to go.
    try:
        with open(path, "a", encoding="utf-8"):
            pass
    except OSError as error:
        raise ExperimentError("cannot write the results file %s (%s)" % (path, type(error).__name__)) from None


class _Transient(Exception):
    pass


class Api:
    def __init__(self, base, token, retries=4, delay=5.0):
        if base != "https://api.github.com" and not (base.startswith("http://127.0.0.1:") and base[len("http://127.0.0.1:"):].isdigit()):
            raise ExperimentError("API base must be https://api.github.com (or a loopback test server)")
        self.base = base
        self._token = token
        self._opener = odim_http.build_opener()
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
        try:
            return odim_http.request(method, url, headers=headers, body=data, timeout=API_TIMEOUT_S, opener=self._opener)
        except odim_http.UnsafeUrl as error:
            raise ExperimentError(str(error)) from None
        except odim_http.HttpError as error:
            message = "GitHub API answered %d for %s %s" % (error.status, method, url.split("?")[0].replace(self.base, ""))
            if error.status == 429 or error.status >= 500:
                raise _Transient(message) from None
            raise ExperimentError(message) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError) as error:
            # HTTPException: an answer cut short or garbled on the way; a read is repeated like any other transient failure.
            raise _Transient("GitHub API unreachable (%s)" % type(error).__name__) from None

    def json(self, path):
        return json.loads(self.request("GET", path)[1])


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def dispatch(api, repo, ref, inputs):
    status = api.request("POST", "/repos/%s/actions/workflows/%s/dispatches" % (repo, WORKFLOW), {"ref": ref, "inputs": inputs})[0]
    if status != 204:
        raise ExperimentError("dispatch answered %d" % status)


def _parse_time(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def find_run(api, repo, experiment_id, since, attempts=12, delay=5):
    earliest = _parse_time(since) - datetime.timedelta(seconds=CLOCK_SKEW_S)
    for attempt in range(attempts):
        runs = api.json("/repos/%s/actions/runs?event=workflow_dispatch&per_page=30" % repo)["workflow_runs"]
        mine = [run for run in runs if run["name"] == "ODIM-VIM-" + experiment_id and _parse_time(run["created_at"]) >= earliest]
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
    return round((_parse_time(end) - _parse_time(start)).total_seconds())


def step_timings(api, repo, run_id):
    job = api.json("/repos/%s/actions/runs/%d/jobs" % (repo, run_id))["jobs"][0]
    timings = {value: 0 for value in STEPS.values()}
    present = set()
    for step in job["steps"]:
        if step["name"] in STEPS:
            present.add(step["name"])
            if step.get("started_at") and step.get("completed_at"):
                timings[STEPS[step["name"]]] = _seconds(step["started_at"], step["completed_at"])
    absent = [name for name in STEPS if name not in present]
    if absent and job.get("conclusion") == "success":
        # Still 0 in the row, as for a step that was skipped; but a renamed step must not pass unnoticed.
        print("warning: run %d succeeded but its job has no step named %s; their timings count as 0" % (run_id, ", ".join(repr(name) for name in absent)), file=sys.stderr)
    timings["job"] = _seconds(job["started_at"], job["completed_at"])
    return timings


def artifact_json(api, repo, run_id, filename):
    artifacts = api.json("/repos/%s/actions/runs/%d/artifacts" % (repo, run_id))["artifacts"]
    chosen = [item for item in artifacts if item["name"].startswith("readiness-")]
    if not chosen:
        return None
    status, body, headers = api.request("GET", chosen[0]["archive_download_url"])
    if status in odim_http.REDIRECT_CODES:
        # The Location is whatever the API says: odim_http refuses anything but https (or loopback) before it connects.
        status, body, headers = api.request("GET", headers.get("Location", ""), auth=False)
    if status != 200:
        return None
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        for name in archive.namelist():
            if name.rsplit("/", 1)[-1] == filename:
                return json.loads(archive.read(name))
    return None


def make_row(profile, run_id, conclusion, timings, fetch):
    """One result row; None where a value could not be read (timings or fetch report missing), 0 for a step that did not run."""
    images = fetch.get("images") if isinstance(fetch, dict) else None
    image = images[0] if isinstance(images, list) and images and isinstance(images[0], dict) else {}
    timings = timings or {}
    parts = ("fetch", "apply", "provision", "gate")
    ready = sum(timings[key] for key in parts) if all(key in timings for key in parts) else None
    return {"profile": profile, "run_id": run_id, "conclusion": conclusion, "image": image.get("name"), "image_bytes": image.get("bytes"),
            "fetch_s": timings.get("fetch"), "fetch_mb_per_s": image.get("mb_per_s"), "apply_s": timings.get("apply"), "provision_s": timings.get("provision"), "gate_s": timings.get("gate"),
            "ready_s": ready, "destroy_s": timings.get("destroy"), "total_s": timings.get("job")}


def format_table(rows):
    columns = [("profile", "profile"), ("run_id", "run"), ("conclusion", "result"), ("fetch_s", "fetch"), ("fetch_mb_per_s", "MB/s"), ("apply_s", "apply"), ("provision_s", "prov"),
               ("gate_s", "gate"), ("ready_s", "ready"), ("destroy_s", "destroy"), ("total_s", "total")]
    cells = [[title for _, title in columns]] + [["-" if row[key] is None else str(row[key]) for key, _ in columns] for row in rows]
    widths = [max(len(line[i]) for line in cells) for i in range(len(columns))]
    lines = ["  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip() for line in cells]
    lines.append("seconds; ready = fetch + apply + provision + gate")
    return "\n".join(lines) + "\n"


# What a read of a finished run's details can raise: the API (ExperimentError) or a document of an unexpected shape.
_UNREADABLE = (ExperimentError, LookupError, TypeError, AttributeError, ValueError, zipfile.BadZipFile)


def _read_after_run(run_id, what, read, *arguments):
    try:
        return read(*arguments)
    except _UNREADABLE as error:
        reason = str(error) if isinstance(error, ExperimentError) else type(error).__name__
        print("run %d: could not read the %s (%s); its row keeps None for it" % (run_id, what, reason), file=sys.stderr)
        return None


def run_once(api, repo, ref, profile, public_key, **options):
    experiment_id = "%s-%s" % (profile, datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dt%H%M%S"))
    inputs = odim_profiles.dispatch_inputs(profile, public_key, experiment_id, **options)
    started = now_utc()
    dispatch(api, repo, ref, inputs)
    run_id = find_run(api, repo, experiment_id, started)
    print("%s: run %d dispatched (%s)" % (profile, run_id, experiment_id), flush=True)
    final = wait(api, repo, run_id)
    timings = _read_after_run(run_id, "step timings", step_timings, api, repo, run_id)
    fetch = _read_after_run(run_id, "image fetch report", artifact_json, api, repo, run_id, "image-fetch.json")
    return make_row(profile, run_id, final["conclusion"], timings, fetch)


def block_orders(profiles, repeat, seed=None):
    """The order of the profiles inside each repeat: as given, or, when a seed is set, balanced and reproducible.

    The seed picks a base order. Its rotations are dealt out over the repeats, so each profile goes first equally
    often (in every run of len(profiles) repeats), and the repeats are then shuffled.
    """
    if seed is None:
        return [list(profiles) for _ in range(repeat)]
    chance = random.Random(seed)
    base = list(profiles)
    chance.shuffle(base)
    rotations = [base[start:] + base[:start] for start in range(len(base))]
    blocks = [list(rotations[index % len(rotations)]) for index in range(repeat)]
    chance.shuffle(blocks)
    return blocks


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run the on-demand VIM workflow with image profiles and print a timing table")
    parser.add_argument("--profile", action="append", choices=sorted(odim_profiles.PROFILES), required=True)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--shuffle-seed", type=int, help="shuffle the order of the profiles inside every repeat, reproducibly from this seed")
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
    rows = []
    try:
        api = Api(args.api_base, read_token(args.token_file))
        public_key = read_public_key(args.pubkey_file)
        if args.results:
            check_results_file(args.results)
        series = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        blocks = block_orders(args.profile, args.repeat, args.shuffle_seed)
        if args.shuffle_seed is not None:
            print("order: " + " | ".join(" ".join(block) for block in blocks), flush=True)
        for number, block in enumerate(blocks, 1):
            for profile in block:
                row = dict(run_once(api, args.repo, args.ref, profile, public_key, destroy_after=not args.keep_vms), series=series, block=number)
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
