# Setup

One-time preparation of the libvirt host, the accounts and the repository settings. Placeholders: `<jump-host>`, `<libvirt-host>`.

## Host prerequisites

Each row blocked a VM from starting or from being reached when it was missing.

| Area | Requirement |
|---|---|
| Network | A bridge `br0` that carries the host address, with the physical NIC as its only member, and DHCP on that bridge. The libvirt network driver is installed: the module creates `bridge` mode networks. |
| `systemd-machined` | Not masked. libvirt registers every domain with it. |
| `libvirtd` at boot | `sudo systemctl add-wants multi-user.target libvirtd.service`. The module marks every VM to start with its host, but libvirt does that when it starts itself, and with its sockets alone it waits for the first connection. |
| AppArmor | The line `/var/lib/libvirt/pool/** rwk,` in `/etc/apparmor.d/local/abstractions/libvirt-qemu`. Without it QEMU fails with `Permission denied` and no audit denial. No reload is needed. |
| Storage | `/var/lib/libvirt/pool` exists with free space for a 40 GiB thin volume per node. The provider creates the pool directories. |
| Guest agent | The image contains and starts `qemu-guest-agent`. In bridge mode libvirt runs no DHCP, so the address is read through the agent. The vendor Jammy image has none. |
| SPICE | The host QEMU has its SPICE modules: the module requests a SPICE display. |
| Transport | `libvirt_uri` accepts a forwarded Unix socket (`qemu+unix:///system?socket=...`). The workflow uses it when the tunnel is on. |

Do not create or replace `br0`, or touch the management NIC, over SSH: you can cut your own access.

## Accounts

| Account | Setup |
|---|---|
| Jump host | A key line limited to forwarding: `restrict,port-forwarding,permitopen="<libvirt-host>:22",command="/usr/sbin/nologin"`. |
| Libvirt host | An account that may forward the libvirt socket and has no shell: `restrict,port-forwarding,command="/usr/sbin/nologin"`, with `from="<jump-host>"` added. |
| Cluster user | The login user of the VM (`cluster_user`, default `packer`). Its public key goes into `config` as `ssh_authorized_keys`; its private key is the secret `CLUSTER_SSH_KEY`. |

Guest addresses are DHCP leases, so a jump key limited to fixed hosts could not reach them. With the tunnel on, node connections go runner > jump host > libvirt host > node (`ODIM_SSH_VIA=qemu`), and the jump host only forwards to the libvirt host. The libvirt host account can therefore forward to any address that host reaches: keep its key private.

## Secrets

Set them under Settings > Secrets and variables > Actions. Never paste a secret into an issue, a commit or a chat.

> `HOST`, `USERNAME` and `KEY` are the libvirt host here. The P2 repository uses the same names for the OSM host.

| Name | Read by | Value |
|---|---|---|
| `PROXY_HOST`, `PROXY_PORT`, `PROXY_USERNAME` | pipeline, cleanup | Jump host address, SSH port and account. |
| `SSH_PROXY_KEY` | pipeline, cleanup | Private key of the jump host account. |
| `HOST` | pipeline, cleanup | Libvirt host address as the jump host sees it. |
| `USERNAME`, `KEY` | pipeline, cleanup | Libvirt host account and its private key. |
| `CLUSTER_SSH_KEY` | pipeline | Private key of the cluster user. |
| `CLUSTER_PASSWORD` | pipeline | Password of the cluster user, for images without key login. One of `CLUSTER_SSH_KEY` and `CLUSTER_PASSWORD` is required: the run fails before it provisions anything otherwise. |
| `<CORE>_DISPATCH_TOKEN` | pipeline | With `core` only: a fine-grained token with Actions read and write on that core's repository. The name comes from `cores.json` (`token_secret`), for example `FREE5GC_DISPATCH_TOKEN`. |
| `ODIM_KNOWN_HOSTS` | pipeline, cleanup | May be a variable instead; see below. |
| `ODIM_IMAGE_BUCKET` | pipeline | Name of the image bucket ([image bucket](#image-bucket)). |
| `ODIM_AWS_REGION` | pipeline | Region of the bucket, for example `us-east-1`. |
| `ODIM_AWS_ROLE_ARN` | pipeline | ARN of the role the run assumes to read the bucket. Empty: the role is not assumed and `Fetch images` fails for an `image://` reference. |

## Variables

| Name | Effect |
|---|---|
| `ODIM_LIBVIRT_TUNNEL` | `true` opens an SSH tunnel to the libvirt socket and routes node SSH through the libvirt host. Without it Terraform uses its default `qemu+ssh` URI. |
| `ODIM_KNOWN_HOSTS` | Public host keys of the jump host and the libvirt host (`ssh-keyscan`, verified out of band). Set: host keys are checked. Empty: they are not, and the pipeline prints a warning. The cleanup workflow refuses to run without it. |
| `ODIM_COPY_STATE` | `true` copies `terraform.tfstate` to the libvirt host with `scp`. Needs an account with a shell. Off by default. |

## Image bucket

Guest images live in a private S3 bucket under `images/`. The run reads them through an IAM role that it assumes with its GitHub OIDC token, so no AWS key is stored in GitHub. The bucket name, region and role ARN are secrets, not variables: the logs of a public repository are public, and the ARN contains the AWS account id.

| Part | Setting |
|---|---|
| Bucket | Block Public Access on, versioning, SSE-S3 encryption, a policy that denies plain HTTP, and a rule that aborts incomplete multipart uploads. |
| Role trust | The provider `token.actions.githubusercontent.com`, audience `sts.amazonaws.com`, subject `repo:<owner>/<repo>:ref:refs/heads/*`. |
| Role permission | `s3:GetObject` on `<bucket>/images/*`. Nothing else. |

The job has no `environment:` and a pull request run cannot assume the role: both change the subject. Anyone who can push a branch to the repository can read the images.

The bucket is not trusted on its own. `images.sha256` pins every image (`<sha256>  <name>.qcow2`, the output of `sha256sum`), and `Fetch images` deletes a download that does not hash to its pin. To add an image, upload it under a new name (never overwrite an object), add its line to `images.sha256` and its entry to `scripts/odim_profiles.py`.

## Preflight

A read-only audit of a Linux machine for one role. It installs nothing.

```bash
python3 -m scripts.odim_host_preflight --role hypervisor [--probe-libvirt]
python3 -m scripts.odim_host_preflight --role image-builder
python3 -m scripts.odim_host_preflight --role controller
```

| Role | Checks |
|---|---|
| `hypervisor` | Linux x86_64, `/dev/kvm`, `qemu-img`, `virsh`, the bridge `br0`. |
| `image-builder` | Direct access to KVM, Packer with its two plugins, `qemu-img`, `genisoimage`, Ansible. |
| `controller` | Terraform >= 1.9.0, Git, SSH and `scp`, `jq`, `genisoimage`. |

The report is JSON. Exit code 0: the checks passed. 1: a prerequisite failed. 2: invalid arguments. `--probe-libvirt` queries `qemu:///system` read-only; that can start a socket-activated daemon, so run it during preparation.
