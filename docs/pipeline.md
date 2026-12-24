# Pipeline

The workflow `ODIM VIM provisioning` (`.github/workflows/ondemand.yaml`) creates the VM, provisions it when asked, waits for Kubernetes and can hand the cluster to a core.

## Run it

With the experiment runner, which builds the inputs from a profile ([profiles](#profiles)):

```bash
python3 -m scripts.odim_experiment --profile clean --repeat 1 --results results.jsonl
```

By hand: Actions > `ODIM VIM provisioning` > Run workflow, or a `repository_dispatch` of type `ondemand` with the same names under `client_payload`, `destroy_after` as a JSON boolean ([events](events.md#what-the-bridge-sends)). Give the VMs as the HCL argument `terraform_variables`, or as a `config` object in the payload, never both. Nothing in the inputs is run as shell code.

```
config={cp={img="image://<image>.qcow2",nodes=["cp01"],pool="cp",libvirt_disk_path="/var/lib/libvirt/pool/cp",memory="6144",vcpus=4,cluster_user="packer",ssh_authorized_keys=["ssh-ed25519 AAAA... cluster"]}}
```

`img` may be `image://<image>.qcow2`: an image pinned in `images.sha256`, downloaded from the image bucket ([image bucket](setup.md#image-bucket)). Other locations are left to the provider. `memory` is in MiB. The free5GC core needs `vcpus=4`; on 2 the network service never becomes ready.

## Inputs

| Input | Default | Meaning |
|---|---|---|
| `terraform_variables` | required | The HCL `config=` argument above. |
| `cluster_name` | | The Terraform group the gate and provisioning act on, for example `cp`. Node addresses are DHCP leases, so the group is how one node is selected. Required with `core`. |
| `target_cluster_ip` | | Selects one node when a group has several. The first address is never chosen silently. |
| `cluster_user` | `packer` | Login user of the node. It needs passwordless sudo. |
| `provision_guest` | `false` | Install microk8s and the free5GC prerequisites after boot. |
| `minimum_ready_nodes` | `1` | Nodes that must be Ready. |
| `readiness_timeout_s` | `900` | Gate deadline in seconds. |
| `core` | empty | The core to hand the ready cluster to ([cores](cores.md)). Empty: no handoff. |
| `core_ref` | empty | Branch of the core repository to run instead of the registered one. Needs `core`. |
| `config_base64` | | The core configuration, passed on to the core. Required with `core`. |
| `experiment_id` | run id | Names the run `ODIM-VIM-<id>` and ties P1 and P2 evidence together. |
| `destroy_after` | `false` | Destroy the VMs as the last step, after the evidence is uploaded. Without it a successful run leaves them. Refused together with `core`, because the VM would go while the core deploys onto it. |

## Stages

| Step | What it does |
|---|---|
| Check out the repository | |
| Validate the event | Normalizes the inputs into a private context file. Refuses malformed values, unknown cores and the removed inputs `dispatch_free5gc` and `free5gc_ref` before anything is created. |
| Set up Terraform | |
| Install genisoimage and sshpass | The cloud-init ISOs need the first, password logins the second. |
| Configure SSH | Writes the keys and the SSH config. Pins host keys when `ODIM_KNOWN_HOSTS` is set. |
| Check handoff credentials before provisioning | Fails within seconds when no cluster credential, or no token for the chosen core, is present. |
| Open libvirt tunnel | With `ODIM_LIBVIRT_TUNNEL`: forwards the libvirt socket to the runner. |
| Assume the image reader role | With `ODIM_AWS_ROLE_ARN`: trades the run's OIDC token for read access to the image bucket. Only `Fetch images` receives it. |
| Fetch images | Downloads every `image://` reference from the bucket, checks it against the digest pinned in `images.sha256` and times it (`metrics/image-fetch.json`). Terraform then uploads that local copy. An unpinned name, a wrong digest or a truncated download fails the run before anything is created. |
| Initialize Terraform | |
| Plan Terraform | |
| Apply Terraform | |
| Destroy after a failed apply | Removes what the failed apply created. |
| Copy the Terraform state | With `ODIM_COPY_STATE`. |
| Read the node addresses | Writes `k8s.json` from the Terraform output for the next steps. |
| Provision the target node | With `provision_guest`: runs `provision/guest_provision.sh` and writes `metrics/guest-provisioning.json`. Exits 124 when SSH never comes up or the script times out. |
| Wait for Kubernetes readiness | The gate (`metrics/vim-readiness.json`). |
| Record the disabled handoff | Without a core: records that nothing was dispatched. |
| Hand over to the core | With a core and a passed gate: dispatches the core's workflow (`metrics/dispatch.json`). |
| Upload the evidence | The artifact `readiness-<run id>-<attempt>`. |
| Destroy after the run | With `destroy_after`. |

## Readiness gate

An assigned IP does not mean the cluster can take a core. Over SSH through the proxy, the gate requires:

1. SSH to the node works.
2. `/readyz` of the Kubernetes API answers successfully.
3. At least `minimum_ready_nodes` nodes are registered and `Ready=True`, and one of them is schedulable.
4. Three consecutive observations pass, 5 seconds apart. A failed observation resets the count.

The deadline is `readiness_timeout_s`, on a monotonic clock, and every query is bounded. A timeout exits 124 and authorizes nothing; an invalid configuration fails closed. P2 repeats the gate before it changes OSM. READY means the gate passed, not that a UE can register or traffic flows.

| `reason` in `vim-readiness.json` | Meaning |
|---|---|
| `ssh_unavailable` | SSH to the node failed. |
| `api_not_ready` | `/readyz` did not answer successfully. |
| `nodes_unavailable`, `invalid_or_unavailable_response` | The node list could not be read. |
| `nodes_not_ready`, `not_enough_ready_nodes`, `no_schedulable_nodes` | The nodes do not meet criterion 3. |
| `probe_timeout`, `timeout` | A query exceeded its bound, or the deadline passed before three consecutive passes. |

## Profiles

`scripts/odim_profiles.py` defines three profiles. `clean` and `prebuilt` differ only in the image and in whether the node is provisioned after boot; `prebuilt-oai` is `prebuilt` with the OAI core's container images in the image.

| | `clean` | `prebuilt` |
|---|---|---|
| Image | Ubuntu 22.04 cloud image with the guest agent | Ubuntu 20.04 image from the Packer repository, microk8s baked in |
| Provisioning | `provision_guest=true` | none |
| One-off cost | none | an image build, about 13 minutes and 3 GB |
| Identity | fresh | hostname, machine-id and SSH host keys baked in |
| Reproducibility | versions pinned in the script, apt packages float | fixed at build time |

`prebuilt-oai` boots `odim-packer-focal-oai-20261223.qcow2`, the same Packer build with the 15 container images of the OAI core pulled into microk8s at build time (`preload_images_file` of the Packer repository, list `oai/oai-5g-basic/images.txt` of `openairinterface-osm`), so a deploy with `core=oai` pulls no image. It is 4.68 GB against 3.15 GB, so the apply transfers 1.53 GB more. The image keeps the digests it preloaded in `/etc/odim/preloaded-images.txt`.

`provision/guest_provision.sh` installs microk8s `1.26/stable` with the addons `storage`, `community`, `dns`, `multus`, `ingress` and `helm3`, applies the forwarding and sysctl settings the UPF needs, and builds gtp5g from `v0.9.16` for the running kernel (UPF `v4.0.0` loads only with gtp5g from 0.9.5 up to, not including, 0.10.0). It can be re-run. `MICROK8S_CHANNEL`, `GTP5G_TAG`, `ADDONS` and `FALLBACK_MIRROR` override its defaults; the mirror replaces `archive.ubuntu.com` when that does not answer over HTTP.

Both profiles reach the same cluster: the same chart gives 16 of 16 pods ready, with the SMF associated with all three UPFs. Which gets there sooner depends on the link to the libvirt host, because the prebuilt image is three times larger. Measure it:

```bash
python3 -m scripts.odim_experiment --profile clean --profile prebuilt --repeat 3 --results results.jsonl
```

The runner dispatches each profile, waits for the run and prints a timing table in seconds: fetch, apply, provision, gate, destroy, total (ready = fetch + apply + provision + gate). With `--shuffle-seed N` the profiles run in a balanced random order inside each repeat (each goes first equally often) and the order is printed first. It reads the token from a private file with one `GITHUB_ACTIONS_TOKEN=` entry (fine-grained, Actions read and write on this repository only) and runs the series one run at a time, stopping at the first failure so that nothing else starts on a host that may need cleanup. Run `ODIM VM cleanup` in `list` mode before and after a series.

Each row also carries the `series` (the start of the invocation) and the `block` (the repeat number). To compare two profiles from a results file:

```bash
python3 -m scripts.odim_report results.jsonl --table table.tex --figure figure.svg
```

The report uses the successful runs that carry every timing. It prints, per phase, the mean and the 95 % confidence interval (Student's t) of each profile and the difference paired by block (`--compare FIRST SECOND`, default `prebuilt clean`). `--table` writes a `booktabs` tabular without caption (`--decimal-comma` writes `1{,}5`); `--figure` writes an SVG with the mean seconds of each phase and one dot per run. Include the SVG with the `svg` package or convert it, for example with `rsvg-convert -f pdf -o figure.pdf figure.svg`.

## Chain series

`scripts/odim_chain.py` measures the two pipelines as one chain. It dispatches `ODIM VIM provisioning` with `core=free5gc` (four vCPUs, `destroy_after` off), follows the handoff to the core's run, then runs `OSM teardown` (with `remove_catalogue`) and `ODIM VM cleanup`, so every chain starts with no VM, no network service and no descriptors.

```bash
python3 -m scripts.odim_chain --profile prebuilt --repeat 20 --results chain.jsonl
python3 -m scripts.odim_chain_report chain.jsonl --table chain.tex
```

The results file must be new; the cleanup records go to `chain.housekeeping.jsonl`. `--check` reads the token, the key, the commits and the parameter file, prints them and stops before the first dispatch. A chain whose P1 or P2 run ends in a plain failure stays in the file as a failed row, its lab is emptied like any other, and the series goes on. The series stops after `--max-failed-in-a-row` failed chains in a row (default 2), at the first chain without a handoff, with a cancelled or timed-out run or with evidence that does not match, and at the first teardown or cleanup that fails every try (a failed one is dispatched again after a pause of 180 s, up to three runs in all, and every run stays in the record), so nothing starts on a lab that needs a look. `--resume` continues a stopped series in the same files with the next block number and the same series stamp. After emptying the lab by hand add `--recovered`; when the last chain failed add `--accept-failed`, and the runner empties the lab of that chain first if nobody did. The teardown and the cleanup run from `main`; `--ref` and `--core-ref` choose the branches of the chain.

| Field | Meaning |
|---|---|
| `p1_job_s`, `p2_job_s`, `sum_jobs_s` | The duration of the P1 job, of the P2 job, and their sum. |
| `wall_s` | From the creation of the P1 run to the end of the P2 job. It is shorter than the sum because P1 uploads its evidence while P2 starts. |
| `ns_ready_wall_s` | From the creation of the P1 run to the end of `Monitor NS readiness`. |
| `fetch_s`, `apply_s`, `provision_s`, `gate_s`, `p1_ready_s`, `handover_s` | The steps of P1; ready = fetch + apply + provision + gate. |
| `p2_gate_s`, `p2_setup_s`, `p2_register_s`, `p2_create_s`, `p2_monitor_s` | The steps of P2; setup is the OSM token, the descriptors, the VIM and the kubeconfig. |
| `p1_steps`, `p2_steps` | The seconds of every step, by name. |
| `evidence` | `ok` when the handoff record, `ns-readiness.json` and `cluster-readiness.json` belong to this chain and are ready, and no run was repeated; otherwise the reason. |

The total has its own interval, taken over the totals of the chains. NS ready is OSM's state together with the pods; it does not show that a UE registers or that traffic flows.

## Handoff

With `core` set, P1 dispatches the core's workflow once the gate has passed. The evidence it sends must belong to the same experiment, run and attempt, hold three valid observations and be recent. The target is validated before the POST, and the run id in the response is read back to confirm branch, event and experiment. A POST is never retried.

`metrics/dispatch.json`, field `status`:

| Status | Meaning |
|---|---|
| `disabled` | `core` is empty. Nothing was sent. |
| `accepted` | The core's run was created and read back. It does not mean the core works. |
| `blocked`, `rejected` | No dispatch was confirmed: the gate or the configuration did not allow it, or the API refused it. |
| `unknown` | The response was lost or the read-back failed. Find the run in the core's repository and reconcile; never resend automatically. |

## Artifacts

`readiness-<run id>-<attempt>` holds `metrics/*.json`: `image-fetch.json`, `guest-provisioning.json`, `vim-readiness.json` and `dispatch.json`. It excludes the private context, `config_base64`, the kubeconfig and tokens. The reports name the target IP and node counts: sanitize them before publishing, and export what you need before the repository's retention expires it.

## Scripts

`scripts/` holds the code the workflows run and the tools you run by hand. A Step is called by a workflow, a Library is imported by a step, and an Auxiliary script is neither: no workflow calls it and no step imports it, so the pipeline runs the same without it. Add a row when you add a script: `tests/test_script_roles.py` fails until the roles match the code.

| Script | Role | What it does |
|---|---|---|
| `odim_ci.py` | Step | Runs the steps of `ODIM VIM provisioning` ([stages](#stages)). |
| `odim_reaper.py` | Step | Runs `ODIM VM cleanup`: lists and removes what one group left behind ([cleanup](cleanup.md)). |
| `odim_context.py` | Library | Turns the event into a private context file, never into shell text. |
| `odim_cores.py` | Library | Reads `cores.json`, the registry of cores ([cores](cores.md)). |
| `odim_dispatch.py` | Library | Builds and sends the handoff to a core ([handoff](#handoff)). |
| `odim_guard.py` | Library | The readiness checks ([readiness gate](#readiness-gate)). |
| `odim_images.py` | Library | Fetches the images and checks their digests ([image bucket](setup.md#image-bucket)). |
| `odim_provision.py` | Library | Runs the provisioning script on the target node of a clean image. |
| `odim_http.py` | Library | The one HTTP opener of the scripts: it follows no redirect. |
| `odim_experiment.py` | Auxiliary | Dispatches the workflow from a profile, waits and prints a timing table ([run it](#run-it)). |
| `odim_report.py` | Auxiliary | Summarizes the experiment runner's rows for the two profiles. |
| `odim_chain.py` | Auxiliary | Runs P1 and P2 as one chain and empties the lab after each ([chain series](#chain-series)). |
| `odim_chain_report.py` | Auxiliary | Summarizes the chain rows. |
| `odim_events.py` | Auxiliary | Starts the pipeline from an MQTT message, and sends one ([events](events.md)). |
| `odim_mqtt.py` | Auxiliary | The MQTT client behind `odim_events.py`. |
| `odim_profiles.py` | Auxiliary | The image profiles and the inputs a dispatching tool sends ([profiles](#profiles)). |
| `odim_host_preflight.py` | Auxiliary | The read-only audit of a host ([preflight](setup.md#preflight)). |

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `Cluster authentication is required before provisioning` | Neither `CLUSTER_SSH_KEY` nor `CLUSTER_PASSWORD` is set. | Set one. |
| `A dedicated <NAME> secret is required for automatic dispatch` | The token secret named in `cores.json` is missing. | Create it ([secrets](setup.md#secrets)). |
| `Fetch images` fails on a checksum | The object in the bucket is not the pinned one, or the pin is wrong. | Upload the image under a new name and pin its digest ([image bucket](setup.md#image-bucket)). |
| `Fetch images`: `the image bucket is not set up` | A repository secret is missing, empty or misspelled; a variable of the same name is not read. The message names which. | Set it ([secrets](setup.md#secrets)). |
| `Fetch images`: `HTTP 403 AccessDenied` | The role may not read `images/<name>`, or no such object exists. | Check the role's permission and the object name. |
| `Assume the image reader role`: `Not authorized to perform sts:AssumeRoleWithWebIdentity` | The run does not match the role's trust policy: repository, branch pattern or audience. A pull request run has another subject. | [Image bucket](setup.md#image-bucket). |
| QEMU `Permission denied` on a volume | The AppArmor rule is missing. | [Host prerequisites](setup.md#host-prerequisites). |
| The VM boots but never gets an address | The image has no `qemu-guest-agent`. | Use an image that has it. |
| The gate exits 124 | See the `reason` table. | Read `metrics/vim-readiness.json`. |
| The network service does not become READY | The VM has too few vCPUs. | Use `vcpus=4`. |
| A run was cancelled after Terraform created the VM, or a handoff left it running | Nothing destroyed it. | `ODIM VM cleanup` ([cleanup](cleanup.md)). |
