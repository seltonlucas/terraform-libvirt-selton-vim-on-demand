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
