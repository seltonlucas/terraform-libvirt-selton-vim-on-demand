"""Remove the libvirt objects one pipeline group left behind, and nothing else.

The unit of removal is the closure of one storage pool, ``pool-<group>``:
the domains whose disks live in that pool, the pool with its volumes, and the
per-node networks (``<node>-net``) of those domains. Anything that does not fit
that picture stops the run before a single object is touched.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET

POOL_ROOT = "/var/lib/libvirt/pool"
GROUP = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
BUSY_STATUSES = ("queued", "in_progress", "waiting", "requested", "pending")
PIPELINE_WORKFLOW = "ondemand.yaml"


class Refusal(Exception):
    """The situation does not match what this tool is allowed to remove."""


def run_virsh(argv, timeout=120, **kwargs):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, **kwargs)


class Virsh:
    def __init__(self, uri, runner, readonly=False):
        self.uri, self.runner, self.readonly = uri, runner, readonly

    def call(self, *args, check=True):
        argv = ["virsh"] + (["-r"] if self.readonly else []) + ["-c", self.uri] + [str(a) for a in args]
        result = self.runner(argv, timeout=120)
        if check and result.returncode != 0:
            raise RuntimeError("virsh %s failed: %s" % (" ".join(str(a) for a in args[:2]), (result.stderr or result.stdout).strip()[:300]))
        return result

    def names(self, *args):
        return [line.strip() for line in self.call(*args).stdout.splitlines() if line.strip()]


def plain(name, kind):
    """A name that can be handed to virsh as a positional argument without being read as an option, id or uuid."""
    if not NAME.fullmatch(name) or name.isdigit() or UUID.fullmatch(name):
        raise Refusal("%s name %r is not a plain name; refusing to build commands from it" % (kind, name))
    return name


def parse_domain(xml_text):
    root = ET.fromstring(xml_text)
    info = {"files": [], "volumes": [], "others": [], "networks": [], "bridges": [], "strings": []}
    for element in root.iter():
        info["strings"].extend(element.attrib.values())
        if element.text and element.text.strip().startswith("/"):
            info["strings"].append(element.text.strip())
    for disk in root.findall("./devices/disk"):
        for source in disk.iter("source"):
            if source.get("file"):
                info["files"].append(source.get("file"))
            elif source.get("pool"):
                info["volumes"].append((source.get("pool"), source.get("volume") or ""))
            else:
                info["others"].append(source.get("dev") or source.get("dir") or source.get("name") or "?")
    for iface in root.findall("./devices/interface"):
        source = iface.find("source")
        if source is None:
            continue
        if source.get("network"):
            info["networks"].append(source.get("network"))
        elif iface.get("type") == "bridge" and source.get("bridge"):
            info["bridges"].append(source.get("bridge"))
    return info


def parse_volumes(text):
    rows, seen_rule = [], False
    for line in text.splitlines():
        if line.startswith("---"):
            seen_rule = True
        elif seen_rule and line.strip():
            parts = line.split(None, 1)
            if len(parts) == 2:
                rows.append((parts[0], parts[1].strip()))
    return rows


def inside(path, root):
    return path.startswith(root.rstrip("/") + "/") and ".." not in path.split("/")


def build_plan(virsh, group):
    pool = "pool-" + group
    pool_root = "%s/%s" % (POOL_ROOT, group)
    domains = [plain(name, "domain") for name in virsh.names("list", "--all", "--name")]
    networks = virsh.names("net-list", "--all", "--name")
    pools = virsh.names("pool-list", "--all", "--name")
    active = virsh.names("pool-list", "--name")
    plan = {"group": group, "pool": None, "volumes": [], "domains": [], "networks": [], "kept": []}
    info = {name: parse_domain(virsh.call("dumpxml", name).stdout) for name in domains}
    paths, volume_names = set(), set()
    if pool in pools:
        if pool not in active:
            raise Refusal("pool %s is not active; start it with 'virsh pool-start %s' and run the cleanup again" % (pool, pool))
        pool_xml = ET.fromstring(virsh.call("pool-dumpxml", pool).stdout)
        if pool_xml.get("type") != "dir":
            raise Refusal("pool %s is of type %r, not a plain dir pool; refusing" % (pool, pool_xml.get("type")))
        path = (pool_xml.findtext("./target/path") or "").rstrip("/")
        if path != pool_root:
            raise Refusal("pool %s points at %r, expected %s; refusing" % (pool, path, pool_root))
        volumes = parse_volumes(virsh.call("vol-list", pool).stdout)
        for name, vpath in volumes:
            plain(name, "volume")
            if not inside(vpath, pool_root):
                raise Refusal("volume %s is at %s, outside the pool directory" % (name, vpath))
        paths, volume_names = {vpath for _, vpath in volumes}, {name for name, _ in volumes}
        plan["pool"], plan["volumes"] = pool, [name for name, _ in volumes]
    for name in domains:
        item = info[name]
        own = [volume for owner, volume in item["volumes"] if owner == pool]
        touching = [s for s in item["strings"] if inside(s, pool_root)]
        if not touching and not own:
            continue
        stray = [s for s in touching if s not in item["files"]]
        if stray:
            raise Refusal("domain %s references the pool directory outside its disks: %s" % (name, ", ".join(stray)))
        foreign = [f for f in item["files"] if not inside(f, pool_root)] + item["others"] + ["%s/%s" % v for v in item["volumes"] if v[0] != pool]
        if foreign:
            raise Refusal("domain %s has disks outside the pool: %s" % (name, ", ".join(foreign)))
        unlisted = [f for f in item["files"] if f not in paths] + [v for v in own if v not in volume_names]
        if unlisted:
            raise Refusal("domain %s uses a disk that is not a volume of %s: %s" % (name, pool, ", ".join(unlisted)))
        plan["domains"].append(name)
    nodes = set(plan["domains"]) | {v[: -len("-commoninit.iso")] for v in plan["volumes"] if v.endswith("-commoninit.iso")}
    for node in sorted(nodes):
        net = node + "-net"
        if net not in networks:
            continue
        net_xml = ET.fromstring(virsh.call("net-dumpxml", net).stdout)
        bridge, forward = net_xml.find("bridge"), net_xml.find("forward")
        # A network that forwards onto an existing host bridge does not own it: removing the network leaves the bridge and its other guests alone.
        owns_bridge = bridge is not None and not (forward is not None and forward.get("mode") == "bridge")
        bridge = bridge.get("name") if owns_bridge else None
        users = [d for d, item in info.items() if d not in plan["domains"] and (net in item["networks"] or (bridge and bridge in item["bridges"]))]
        if users:
            raise Refusal("network %s is shared with domain %s; refusing" % (net, ", ".join(users)))
        plan["networks"].append(net)
    for name in plan["domains"]:
        for net in info[name]["networks"]:
            if net not in plan["networks"] and net not in plan["kept"]:
                plan["kept"].append(net)
    return plan


def is_empty(plan):
    return not (plan["domains"] or plan["pool"] or plan["networks"])


def render(plan):
    lines = ["group: %s" % plan["group"]]
    lines += ["domain  %s" % d for d in plan["domains"]]
    if plan["pool"]:
        lines += ["pool    %s" % plan["pool"]] + ["volume  %s" % v for v in plan["volumes"]]
    lines += ["network %s" % n for n in plan["networks"]]
    lines += ["kept    %s (not dedicated to this group)" % n for n in plan["kept"]]
    return "\n".join(lines)


def step(virsh, verb, name, *extra, tolerate=None):
    result = virsh.call(verb, name, *extra, check=False)
    if result.returncode != 0 and not (tolerate and tolerate in (result.stderr or "")):
        raise RuntimeError("virsh %s %s failed: %s" % (verb, name, (result.stderr or result.stdout).strip()[:300]))


def execute(virsh, plan):
    # Networks go right after the domains, so a failure later on can never leave one behind that a rerun cannot link to the group.
    for name in plan["domains"]:
        if virsh.call("domstate", name).stdout.strip() != "shut off":
            step(virsh, "destroy", name)
        step(virsh, "undefine", name, "--nvram")
    for net in plan["networks"]:
        step(virsh, "net-destroy", net, tolerate="not active")
        step(virsh, "net-undefine", net)
    if plan["pool"]:
        for volume in plan["volumes"]:
            step(virsh, "vol-delete", volume, "--pool", plan["pool"])
        step(virsh, "pool-destroy", plan["pool"], tolerate="not active")
        step(virsh, "pool-delete", plan["pool"])
        step(virsh, "pool-undefine", plan["pool"])
    left = []
    left += [d for d in virsh.names("list", "--all", "--name") if d in plan["domains"]]
    left += [p for p in virsh.names("pool-list", "--all", "--name") if p == plan["pool"]]
    left += [n for n in virsh.names("net-list", "--all", "--name") if n in plan["networks"]]
    if left:
        raise RuntimeError("still present after removal: %s" % ", ".join(left))


def pipeline_busy(repo, token, own_run_id, fetch=None):
    if not REPO.fullmatch(repo or "") or ".." in repo:
        raise ValueError("unsafe repository name")
    fetch = fetch or http_json
    busy = []
    for status in BUSY_STATUSES:
        url = "https://api.github.com/repos/%s/actions/workflows/%s/runs?status=%s&per_page=50" % (repo, PIPELINE_WORKFLOW, status)
        try:
            document = fetch(url, token)
            runs = document["workflow_runs"]
        except Exception as error:
            raise RuntimeError("cannot tell whether a pipeline run is active (%r); treating the host as busy" % (error,))
        busy += [run["id"] for run in runs if str(run["id"]) != str(own_run_id)]
    return busy


def http_json(url, token):
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json", "User-Agent": "odim-reaper"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def parser():
    p = argparse.ArgumentParser(prog="odim_reaper", description=__doc__)
    p.add_argument("--uri", default="qemu:///system")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    for name in ("plan", "apply"):
        s = sub.add_parser(name)
        s.add_argument("--group", required=True)
        if name == "apply":
            s.add_argument("--confirm", required=True)
    busy = sub.add_parser("busy")
    busy.add_argument("--repo", required=True)
    busy.add_argument("--run-id", required=True)
    return p


def main(argv=None, runner=run_virsh, env=None, fetch=None):
    p = parser()
    args = p.parse_args(argv)
    if args.command == "busy":
        token = (env if env is not None else os.environ).get("GITHUB_TOKEN", "")
        try:
            runs = pipeline_busy(args.repo, token, args.run_id, fetch)
        except (RuntimeError, ValueError) as error:
            print("ERROR: %s" % error, file=sys.stderr)
            return 1
        print("pipeline runs active: %s" % (runs or "none"))
        return 1 if runs else 0
    if args.command in ("plan", "apply"):
        if not GROUP.fullmatch(args.group):
            p.error("group must be 1-32 characters of a-z, 0-9 and '-', starting with a letter or digit")
        if args.command == "apply" and args.confirm != args.group:
            p.error("--confirm must repeat the group name exactly")
    reader, writer = Virsh(args.uri, runner, readonly=True), Virsh(args.uri, runner)
    try:
        if args.command == "list":
            for kind, verb in (("domain", "list"), ("network", "net-list"), ("pool", "pool-list")):
                for name in reader.names(verb, "--all", "--name"):
                    print("%-8s%s" % (kind, name))
            return 0
        plan = build_plan(reader, args.group)
        if is_empty(plan):
            print("nothing to remove for group %s" % args.group)
            return 0
        print(render(plan))
        if args.command == "plan":
            print("DRY RUN: nothing was changed")
            return 0
        if build_plan(reader, args.group) != plan:
            raise Refusal("the host changed while the plan was being made; run the cleanup again")
        execute(writer, plan)
        print("removal complete for group %s" % args.group)
        return 0
    except Refusal as error:
        print("REFUSED: %s" % error, file=sys.stderr)
        return 1
    except (RuntimeError, OSError, subprocess.SubprocessError, ET.ParseError) as error:
        print("ERROR: %s" % error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
