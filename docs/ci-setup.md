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
| `FREE5GC_DISPATCH_TOKEN` | Only with `dispatch_free5gc=true`: a fine-grained token that may dispatch the free5gc repository. |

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

## Checklist

1. Libvirt host: bridge, AppArmor local rule, `systemd-machined` unmasked (`docs/host-preparation.md`).
2. Jump host: restricted key line for `SSH_PROXY_KEY`.
3. Libvirt host: restricted account and key for `KEY`.
4. Cluster key pair; public key in `config`, private key in `CLUSTER_SSH_KEY`.
5. Variables `ODIM_LIBVIRT_TUNNEL`, `ODIM_KNOWN_HOSTS`.
6. All secrets above.
7. Dispatch with `provision_guest=true` and a `config` that uses an image with `qemu-guest-agent`.
