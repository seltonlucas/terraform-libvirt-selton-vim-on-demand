# GitHub Actions setup

Workflow: `.github/workflows/ondemand.yaml` (manual `workflow_dispatch` or `repository_dispatch`). Set everything under **Settings > Secrets and variables > Actions** of this repository. Never paste a secret into an issue, a commit or a chat.

## Secrets

| Name | Value |
|---|---|
| `PROXY_HOST`, `PROXY_PORT`, `PROXY_USERNAME` | Jump host address, SSH port and account. |
| `SSH_PROXY_KEY` | Private key of the account above. Restrict it on the jump host (`restrict,port-forwarding,permitopen="<libvirt host>:22",command="/usr/sbin/nologin"`). |
| `HOST` | Libvirt host address as seen from the jump host. |
| `USERNAME` | Account on the libvirt host that is allowed to forward the libvirt socket (no shell needed). |
| `KEY` | Private key of that account. |
| `CLUSTER_SSH_KEY` | Private key of the cluster login user (`cluster_user`, default `packer`). The matching public key goes in the `config` input as `ssh_authorized_keys`. |
| `CLUSTER_PASSWORD` | Only when the image has a password login instead of a key. Prefer the key. |
| `<CORE>_DISPATCH_TOKEN` (for example `FREE5GC_DISPATCH_TOKEN`) | Only when `core` is set: a fine-grained token that may dispatch the workflow of that core's repository. Each core has its own secret, named in `cores.json` (`token_secret`). |

`GIT_KEY` is no longer used: both Terraform modules are public and loaded over https.

## Variables (not secret)

| Name | Effect |
|---|---|
| `ODIM_LIBVIRT_TUNNEL=true` | Opens an SSH tunnel to the libvirt socket and the host's image server, and routes node SSH through the libvirt host. Without it Terraform uses its default `qemu+ssh` URI as before. |
| `ODIM_KNOWN_HOSTS` | Public host keys of the jump host and the libvirt host (`ssh-keyscan`, verified out of band). When set, host key checking is on; when empty, it is off as before. |
| `ODIM_COPY_STATE=true` | Copies `terraform.tfstate` to the libvirt host with `scp`. Needs an account with a shell; off by default. |

## Reaching the nodes

Guest addresses come from DHCP, so a jump key limited to fixed hosts cannot reach them. With `ODIM_LIBVIRT_TUNNEL=true` node connections go runner > jump host > libvirt host > node (`ODIM_SSH_VIA=qemu`), so the jump host only ever forwards to the libvirt host. The libvirt-host account can therefore forward to any address that host can reach; keep that account's key private.

## Inputs

`terraform_variables` (or `config`) selects the VMs. Per entry, besides the existing keys:

```
"cluster_user": "packer",
"ssh_authorized_keys": ["ssh-ed25519 AAAA... cluster"]
```

Node addresses are DHCP leases and unknown before the run, so select the node the gate and provisioning act on with `cluster_name` set to a Terraform group (for example `cp`, which has one node). A group with several nodes still needs `target_cluster_ip`.

Runners are discarded after the job and Terraform state stays on the runner, so nothing could remove the VMs afterwards. Set `destroy_after=true` to destroy them as the last step, after the evidence is uploaded. Without it a successful run leaves its VMs, pools and volumes on the libvirt host.

`img` can be a URL on the runner's loopback (`http://127.0.0.1:18099/<file>`) when the tunnel is on: the host's image server is forwarded to that port. Set `provision_guest=true` to install microk8s and the free5gc prerequisites on the target node before the readiness gate (see `docs/guest-provisioning.md`).

## Image server and image profiles

Guest images are served by a small read-only HTTP server on the libvirt host (loopback only, exact file names, `<name>.qcow2` plus `<name>.sha256`). With `ODIM_LIBVIRT_TUNNEL=true` the workflow reaches it at `http://127.0.0.1:18099/<name>`.

Every run starts with the step "Fetch images": each loopback image URL in the Terraform inputs is downloaded to the runner, checked against the served `.sha256`, and timed (bytes, seconds, MB/s in `metrics/image-fetch.json`, uploaded with the other evidence). Terraform then uploads that local copy, so the download time is measured on its own and no run can reuse an earlier copy. A checksum mismatch, a missing checksum file or a truncated download fails the run before anything is created. URLs that are not loopback image-server URLs are left to the provider.

Two profiles exist (`scripts/odim_profiles.py`), differing only in image and provisioning:

| Profile | Image | Provisioning |
|---|---|---|
| `clean` | Ubuntu 22.04 base image | `provision_guest=true` (microk8s and the free5GC prerequisites installed after boot) |
| `prebuilt` | Ubuntu 20.04 image built by the Packer repository (microk8s and prerequisites baked in) | none |

`scripts/odim_experiment.py` dispatches a profile, waits for the run, and prints a timing table (fetch, apply, provision, gate, destroy, total; ready = fetch + apply + provision + gate):

```
python3 -m scripts.odim_experiment --profile clean --profile prebuilt --repeat 3 --results results.jsonl
```

It reads the token from a private file holding one `GITHUB_ACTIONS_TOKEN=` entry (fine-grained, Actions read and write on this repository only), runs the series sequentially, and stops at the first failed run so nothing else starts on a host that may need cleanup. Run the host guard before and after a series.

To add an image, copy `<name>.qcow2` and `<name>.sha256` (`sha256sum` format) into the server directory and add a profile entry.

## Checklist

1. Libvirt host: bridge, AppArmor local rule, `systemd-machined` unmasked (`docs/host-preparation.md`).
2. Jump host: restricted key line for `SSH_PROXY_KEY`.
3. Libvirt host: restricted account and key for `KEY`.
4. Cluster key pair; public key in `config`, private key in `CLUSTER_SSH_KEY`.
5. Variables `ODIM_LIBVIRT_TUNNEL`, `ODIM_KNOWN_HOSTS`.
6. All secrets above.
7. Dispatch with `provision_guest=true` and a `config` that uses an image with `qemu-guest-agent`.
8. Leftover VMs of a group are removed with the `VM cleanup` workflow (same secrets and pinned host keys; `docs/cleanup.md`).
