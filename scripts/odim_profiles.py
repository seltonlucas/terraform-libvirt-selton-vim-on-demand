# Image profiles for the on-demand VIM pipeline: the same VM request, with the image either prepared in
# advance (prebuilt) or provisioned after boot (clean); prebuilt-oai is prebuilt with the OAI core's container
# images preloaded. Builds the workflow_dispatch inputs only.
import re

PROFILES = {
    "clean": {"image": "odim-jammy-20261109-qga.qcow2", "provision_guest": True},
    "prebuilt": {"image": "odim-packer-focal-20261130.qcow2", "provision_guest": False},
    "prebuilt-oai": {"image": "odim-packer-focal-oai-20261223.qcow2", "provision_guest": False},
}
KEY = re.compile(r"ssh-ed25519 [A-Za-z0-9+/]{68}( [A-Za-z0-9._@-]{1,64})?")
NAME = re.compile(r"[a-z][a-z0-9-]{0,30}")
EXPERIMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _integer(value, low, high, label):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError("invalid " + label)
    return value


def dispatch_inputs(profile, public_key, experiment_id, node="cp01", group="cp", memory=6144, vcpus=2, destroy_after=True):
    if profile not in PROFILES:
        raise ValueError("unknown profile")
    if not isinstance(public_key, str) or not KEY.fullmatch(public_key):
        raise ValueError("invalid public key")
    if not isinstance(experiment_id, str) or not EXPERIMENT.fullmatch(experiment_id):
        raise ValueError("invalid experiment id")
    for value in (node, group):
        if not isinstance(value, str) or not NAME.fullmatch(value):
            raise ValueError("invalid node or group name")
    memory = _integer(memory, 1024, 65536, "memory")
    vcpus = _integer(vcpus, 1, 16, "vcpus")
    chosen = PROFILES[profile]
    hcl = ('config={%s={img="image://%s",nodes=["%s"],pool="%s",libvirt_disk_path="/var/lib/libvirt/pool/%s",memory="%d",vcpus=%d,'
           'cluster_user="packer",ssh_authorized_keys=["%s"]}}') % (group, chosen["image"], node, group, group, memory, vcpus, public_key)
    return {
        "terraform_variables": hcl,
        "cluster_name": group,
        "cluster_user": "packer",
        "provision_guest": "true" if chosen["provision_guest"] else "false",
        "destroy_after": "true" if destroy_after else "false",
        "minimum_ready_nodes": "1",
        "readiness_timeout_s": "900",
        "experiment_id": experiment_id,
    }
