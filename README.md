# ODIM on-demand VIM provisioning

P1 builds a Kubernetes VM on a libvirt/KVM host from GitHub Actions, waits until the cluster is ready, and can hand it to a 5G core pipeline (P2). One dispatch runs the chain, and every run uploads its evidence as artifacts.

## Architecture

```mermaid
flowchart LR
    operator["Operator or experiment runner"] -->|workflow_dispatch| p1["P1: ODIM VIM provisioning"]
    mqtt["MQTT event"] -->|"broker, then the bridge"| p1
    p1 -->|"SSH through the jump host"| host["libvirt host: VM with microk8s"]
    p1 -->|"after the readiness gate"| p2["P2: Deploy functions"]
    p2 --> osm["OSM"]
    osm --> ns["Network service"]
    cleanup["ODIM VM cleanup"] -->|"removes leftovers"| host
    image["Packer image"] -->|"upload"| bucket["Image bucket"]
    bucket -->|"image://, digest checked"| p1
```

## Glossary

| Term | Meaning |
|---|---|
| P1 | This repository: it provisions the VM and checks readiness. |
| P2 | The pipeline of a 5G core that deploys functions through OSM, for example `free5gc-osm`. |
| Core | A 5G core pipeline P1 can hand the cluster to. Cores are listed in `cores.json`. |
| Group | A key of the Terraform `config` map, for example `cp`. It names the storage pool `pool-<group>`. |
| VIM | The environment OSM deploys onto. Here: one microk8s VM. |
| NS | Network service: what OSM instantiates from the descriptors. |
| Jump host | The SSH host the runner connects through. It only forwards to the libvirt host. |
| Libvirt host | The KVM server that runs the VMs. |
| Profile | An image and provisioning variant for experiments: `clean` or `prebuilt`. |
| Image bucket | The private S3 bucket that holds the guest images. `images.sha256` pins their digests. |
| Gate | The readiness check (SSH, API, nodes) that must pass before a handoff. |
| Handoff | P1 dispatching the core's workflow after the gate. |

## Quick start

1. Prepare the libvirt host and the accounts ([setup](docs/setup.md)).
2. Set the repository secrets and variables ([secrets](docs/setup.md#secrets)).
3. Run the workflow `ODIM VIM provisioning` ([run it](docs/pipeline.md#run-it)).
4. Read the artifact `readiness-<run id>-<attempt>` ([artifacts](docs/pipeline.md#artifacts)).
5. Add `core=free5gc` to continue with P2 ([cores](docs/cores.md)).
6. Set `destroy_after`, or run `ODIM VM cleanup`, to free the host ([cleanup](docs/cleanup.md)).

## Documentation

| Document | Workflow | Read it when |
|---|---|---|
| [Setup](docs/setup.md) | | You prepare a host, accounts, secrets and variables. |
| [Pipeline](docs/pipeline.md) | `ODIM VIM provisioning` | You run or debug the pipeline: inputs, stages, gate, profiles, chain series, handoff, artifacts. |
| [Cores](docs/cores.md) | | You hand a cluster to a core or add a core. |
| [Events](docs/events.md) | `ODIM VIM provisioning` | You start the pipeline from an MQTT message. |
| [Cleanup](docs/cleanup.md) | `ODIM VM cleanup` | A run left a VM behind. |

## Repository map and checks

| Path | Content |
|---|---|
| `.github/workflows/` | The workflows above, `ODIM guard offline tests` and `Terraform Checks`. |
| `scripts/` | Python tools, run as `python3 -m scripts.<name>`: the steps the workflows run and their libraries, and auxiliary tools you run by hand ([which is which](docs/pipeline.md#scripts)). |
| `provision/guest_provision.sh` | Installs microk8s and the free5GC prerequisites on a clean image. |
| `cores.json` | The registry of cores. |
| `images.sha256` | The pinned digests of the guest images. |
| `main.tf`, `variables.tf`, `outputs.tf`, `providers.tf` | The Terraform root. |
| `tests/` | The offline tests. |

`python3 -m unittest discover -s tests` runs the offline suite: no network, no hosts. CI runs it on every pull request and push to `main`, next to the Terraform checks (format, validate, tflint, tfsec, generated docs).

## Related repositories

| Repository | Role |
|---|---|
| `<owner>/free5gc-osm` | P2: deploys free5GC through OSM and tears it down. |
| `<owner>/openairinterface-osm` | P2: deploys the OAI 5G core through OSM and tears it down. |
| `<owner>/packer_free5gc` | Builds the prebuilt image. |
| `<owner>/terraform-libvirt-selton-kubernetes` | Terraform module for the VM, pinned in `main.tf`. |
| `<owner>/terraform-libvirt-selton-groundwork` | Terraform module for the pool and network, loaded by the module above. |

## Terraform reference

<!-- BEGIN_TF_DOCS -->
## Requirements

| Name | Version |
|------|---------|
| <a name="requirement_terraform"></a> [terraform](#requirement\_terraform) | >= 1.9.0 |
| <a name="requirement_libvirt"></a> [libvirt](#requirement\_libvirt) | 0.8.3 |

## Providers

No providers.

## Modules

| Name | Source | Version |
|------|--------|---------|
| <a name="module_kubernetes"></a> [kubernetes](#module\_kubernetes) | git::https://github.com/seltonlucas/terraform-libvirt-selton-kubernetes.git | 0.0.3 |

## Resources

No resources.

## Inputs

| Name | Description | Type | Default | Required |
|------|-------------|------|---------|:--------:|
| <a name="input_config"></a> [config](#input\_config) | map with configurations | `map(any)` | <pre>{<br/>  "cp": {<br/>    "img": "https://cloud-images.ubuntu.com/jammy/current/jammy-server-cloudimg-amd64.img",<br/>    "libvirt_disk_path": "/var/lib/libvirt/pool/cp",<br/>    "memory": "6144",<br/>    "nodes": [<br/>      "cp01"<br/>    ],<br/>    "pool": "cp",<br/>    "vcpus": 2<br/>  },<br/>  "edge": {<br/>    "img": "https://cloud-images.ubuntu.com/jammy/current/jammy-server-cloudimg-amd64.img",<br/>    "libvirt_disk_path": "/var/lib/libvirt/pool/kubernetes",<br/>    "memory": "4096",<br/>    "nodes": [<br/>      "edge01",<br/>      "edge02"<br/>    ],<br/>    "pool": "kubernetes",<br/>    "vcpus": 2<br/>  }<br/>}</pre> | no |
| <a name="input_libvirt_uri"></a> [libvirt\_uri](#input\_libvirt\_uri) | libvirt connection URI; override to reach libvirt through a forwarded socket | `string` | `"qemu+ssh://selton@qemu/system?known_hosts_verify=ignore&sshauth=privkey"` | no |

## Outputs

| Name | Description |
|------|-------------|
| <a name="output_k8s"></a> [k8s](#output\_k8s) | n/a |
<!-- END_TF_DOCS -->
