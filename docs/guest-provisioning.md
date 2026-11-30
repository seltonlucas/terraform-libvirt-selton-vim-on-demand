# Guest provisioning

The workflow input `provision_guest` (default `false`) provisions the selected node after `terraform apply` and before the readiness gate.

1. `python3 -m scripts.odim_ci provision` waits for SSH on the target (same proxy, user and credentials as the gate).
2. It uploads `provision/guest_provision.sh` and runs it with stdin closed.
3. It writes `metrics/guest-provisioning.json` (status, return code, last 40 output lines, script hash) and fails the step unless the script exits 0.

`provision/guest_provision.sh` mirrors `packer_free5gc/ansible/playbook.yaml` on Ubuntu 22.04:

- microk8s `1.26/stable` with the `storage`, `community`, `dns`, `multus`, `ingress` and `helm3` addons.
- `net.ipv4.ip_forward=1`, the CNI `allow_ip_forwarding` setting and the kubelet `--allowed-unsafe-sysctls` argument.
- gtp5g built from tag `v0.9.16` for the running kernel. The UPF image `v4.0.0` only loads with gtp5g `>=0.9.5` and `<0.10.0`; an unpinned clone gets 0.10.x and the UPF crashes.
- If `archive.ubuntu.com` does not answer over HTTP, apt switches to `FALLBACK_MIRROR`.

The script can be re-run. Versions can be overridden with `MICROK8S_CHANNEL`, `GTP5G_TAG`, `ADDONS` and `FALLBACK_MIRROR`.

The free5gc chart is installed afterwards with `scripts/deploy-helm.sh` from the `free5gc-osm` repository. It names the ipvlan master after the default-route interface (`ens3` on cloud images, `eth0` on the Packer image) and uses `bitnamilegacy/mongodb`, because `bitnami/mongodb:7.0.9-debian-12-r4` no longer exists. Keep the chart's default `ulcl` user plane; `single` leaves the SMF pointing at UPFs that are not deployed.

## Clean-VM provisioning compared with the Packer image

Both paths were run on the same libvirt host with the same free5gc chart and `scripts/deploy-helm.sh`. The result is identical: microk8s v1.26.15 (snap revision 6673), gtp5g 0.9.16, 16 of 16 free5gc pods ready, and the SMF associated with all three UPFs.

| | Clean VM + `provision/guest_provision.sh` | Packer image (`packer_free5gc`) |
|---|---|---|
| OS and kernel | Ubuntu 22.04, 5.15 | Ubuntu 20.04, 5.4 |
| One-off cost | none | build, about 13 minutes, 3.1 GB qcow2 (20 GiB virtual) |
| Per run, before the node is usable | provisioning, about 13 to 14 minutes (apt dominates) | none; microk8s is ready seconds after boot |
| Per run, boot | seconds to minutes | the 3.1 GB image has to be uploaded, about 8 minutes in total with the first lease |
| free5gc chart to ready | 7 to 15 minutes, depending on image pull speed | about 7 minutes |
| Login user | whatever the image or cloud-init provides | `packer`, baked into the image |
| Identity | fresh | hostname `ubuntu-microk8s`, machine-id and SSH host keys are baked in (the cleanup scripts in the template are commented out) |
| `helm3` addon | enabled by the script | not enabled; `deploy-helm.sh` enables it |
| Reproducibility | versions pinned in the script (microk8s channel, gtp5g tag); apt packages float | fixed at build time |

The Packer image is the faster path per run and the clean-VM path needs no image pipeline. Before the image is used for repeated runs, enable the cleanup scripts so each VM gets its own machine-id and host keys.

