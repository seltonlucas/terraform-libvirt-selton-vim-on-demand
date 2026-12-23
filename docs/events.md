# Events

An MQTT message can start the pipeline. `scripts/odim_events.py` has two commands: `listen`, the bridge between a broker and GitHub, and `publish`, which stands in for the Monitoring and Automation Manager and sends one event. Both are auxiliary ([scripts](pipeline.md#scripts)): the pipeline starts without them.

GitHub Actions cannot subscribe to a broker, so a process has to listen and call the API. The bridge turns a valid event into a `repository_dispatch` of type `ondemand`, the trigger `ODIM VIM provisioning` already has ([run it](pipeline.md#run-it)).

```
publish, or any MQTT client --> broker --> listen --> POST /repos/<owner>/<repo>/dispatches --> ODIM VIM provisioning --> P2 (with a core)
```

The topic is named after the first message of Pipeline 1, `config-vim.request(resources)`: the event carries the resources.

## Try it without GitHub

`listen` shows the request and sends nothing unless `--send` is given. It needs the cluster user's SSH public key (`--public-key-file`) and a broker. Mosquitto 2 started without a configuration accepts local clients only, which is enough here. Wait for the `listening` line before you publish: nothing is retained, so an event sent earlier is lost.

```bash
mosquitto                                                           # terminal 1
python3 -m scripts.odim_events listen                               # terminal 2
python3 -m scripts.odim_events publish --event horizontal-scaling   # terminal 3
```

`listen` prints one JSON line for each decision, among them `dry_run` with the request, and stops after the first event it acts on.

## Dispatch for real

Add `--send`. A sent event starts a real run of `ODIM VIM provisioning`. The token comes from `--token-file` (mode 600, one `GITHUB_ACTIONS_TOKEN=` entry) and is read only with `--send`. For this endpoint GitHub asks a fine-grained token for the repository permission `Contents: write` ([Create a repository dispatch event](https://docs.github.com/en/rest/repos/repos#create-a-repository-dispatch-event)); `Actions: write`, which `workflow_dispatch` needs, is not enough. Without it GitHub answers 403 and the decision is `rejected`.

```bash
python3 -m scripts.odim_events listen --send
```

A `repository_dispatch` always runs the workflow as it is on the default branch; there is no `ref`. The API answers 204 without a run id, so the bridge looks for the run named `ODIM-VIM-mqtt-<event_id>` for about 30 seconds.

## The message

Topic `odim/config-vim/request`, QoS 1, not retained, one JSON object of at most 4096 bytes. A field that is not listed, a repeated key and a retained message are refused.

| Field | Rule | Becomes |
|---|---|---|
| `event_id` | 8 to 48 characters of `A-Za-z0-9._-`, starting with a letter or digit, new for every event | `experiment_id` `mqtt-<event_id>`, so the run is `ODIM-VIM-mqtt-<event_id>` |
| `event` | `handover`, `horizontal-scaling` or `service-migration` | Logged. The kind is recorded, not interpreted. |
| `issued_at` | UTC as `YYYY-MM-DDTHH:MM:SSZ`, the time of sending; at most `--max-age-s` old and 60 s ahead | |
| `resources.profile` | `clean`, `prebuilt` or `prebuilt-oai` ([profiles](pipeline.md#profiles)) | The image and `provision_guest` |
| `resources.nodes` | one name, `[a-z][a-z0-9-]{0,30}` | `nodes` of the Terraform `config` |
| `resources.pool` | the same pattern | The Terraform group: `pool`, `cluster_name` |
| `resources.memory` | MiB, 1024 to 65536 | `memory` |
| `resources.vcpus` | 1 to 16; the free5GC core needs 4 | `vcpus` |
| `core` | optional, a name from `cores.json` | `core` and `config_base64` |

`publish` sends this event, with a random `event_id`, unless an option changes a field:

```json
{"event_id": "demo-0001", "event": "horizontal-scaling", "issued_at": "2026-01-01T12:00:00Z",
 "resources": {"profile": "prebuilt", "nodes": ["cp01"], "pool": "cp", "memory": 6144, "vcpus": 4}}
```

## What the bridge sends

The inputs of [the experiment runner](pipeline.md#inputs), built from the event and from what the operator gave `listen`. An event cannot set anything else: not the SSH key, the image name, `destroy_after` or `core_ref`.

| Input | Value |
|---|---|
| `terraform_variables`, `cluster_name`, `provision_guest` | From the resources. The VM accepts the key of `--public-key-file`. |
| `experiment_id` | `mqtt-<event_id>` |
| `destroy_after` | `true`, so the run removes its VM. `false` with `--keep-vm`, and with a core, whose deployment needs the VM. |
| `core`, `config_base64` | The core of the event and the file given as `--core-config CORE=FILE`. An event that asks for a core without one is ignored. |

`destroy_after` and `provision_guest` go as JSON booleans, not as the strings a manual run takes. The destroy step compares `github.event.client_payload.destroy_after` with `true`, which the string `"true"` never equals, so a string would leave the VM running. `client_payload` has 8 properties, 10 with a core; the API takes at most 10 and under 64 KB.

## Options

| Option | Command | Default | Effect |
|---|---|---|---|
| `--broker` | both | `127.0.0.1:1883` | `host`, `host:port` or `[address]:port`. |
| `--topic` | both | `odim/config-vim/request` | Where to publish, or what to subscribe to. |
| `--username`, `--password-file` | both | none | Log in. The file holds one line and has mode 600. |
| `--allow-plaintext` | both | off | Accept an unencrypted connection to a broker that is not on this machine. |
| `--event`, `--event-id`, `--profile`, `--node`, `--pool`, `--memory`, `--vcpus`, `--core` | publish | as the example | One option for each field of the message. |
| `--send` | listen | off | Dispatch for real. |
| `--repo` | listen | `seltonlucas/terraform-libvirt-selton-vim-on-demand` | The repository that receives the dispatch. |
| `--public-key-file` | listen | `~/.ssh/id_ed25519_odim_cluster.pub` | The key the VM accepts: the public half of the secret `CLUSTER_SSH_KEY` ([secrets](setup.md#secrets)). |
| `--token-file` | listen | `~/.config/odim/github-actions.env` | The token for `--send`. |
| `--api-url` | listen | `https://api.github.com` | Only that, or a server on 127.0.0.1 for tests. |
| `--state-file` | listen | `~/.local/state/odim/events.jsonl` | The ledger. |
| `--max-events` | listen | `1` | Stop after acting on this many events. |
| `--min-interval-s` | listen | `300` | The least time between two dispatches. |
| `--max-age-s` | listen | `300` | Older events are stale. |
| `--keep-vm` | listen | off | Do not destroy the VM at the end of the run. |
| `--core-config CORE=FILE` | listen | none | The configuration sent with an event that asks for CORE. |

## Decisions

Both commands write one JSON line for each step, with `time` and `decision`. A line about a message adds `event_id`, `event` and `experiment_id` when it has them. The payload of a refused message is never echoed.

| `decision` | Meaning | Counts toward `--max-events` |
|---|---|---|
| `listening` | `listen` is subscribed. | - |
| `ignored` | Not acted on. `reason` is `retained`, `too_large`, `not_json`, `not_an_object`, `duplicate_key`, `unknown_field`, `missing_field`, `bad_field`, `stale`, `from_the_future`, `core_not_configured` or `ledger_unwritable`; `field` names the culprit. | no |
| `duplicate` | The event id was sent before. | no |
| `rate_limited` | A dispatch left less than `--min-interval-s` ago. `retry_in_s` says when to try again. | no |
| `dry_run` | Valid. `request` shows what would be sent, without the core configuration. | yes |
| `accepted` | GitHub answered 2xx. `run_id` and `run_url` are null until the run shows up. It does not mean the run works. | yes |
| `rejected` | GitHub refused (4xx, or a redirect, which is not followed). Nothing started; the same event may be sent again. | yes |
| `unknown` | A 5xx or no answer: the request may have been processed. It is never sent again; look for the run. | yes |
| `stopped` | `listen` ended. `reason` is `limit`, `interrupted` or `broker:` and the error. | - |
| `published` | `publish` sent the event. | - |

The ledger (`--state-file`, mode 600) holds one line for each step of an event. The line `sending` is written before the request leaves, so a crash cannot make an event go twice. A ledger that cannot be read or has the wrong mode stops `listen` before it connects. A dry run does not write it.

## Safety

| Control | Effect |
|---|---|
| Dry run by default | Nothing is sent without `--send`. |
| Strict message | Fields, ranges and names are checked as `odim_profiles` checks them. Whatever fails is ignored. |
| Fresh events only | `issued_at` must be recent, the connection keeps no session, and a retained message is neither requested nor acted on. |
| One at a time | `listen` stops after `--max-events` and holds a second dispatch back for `--min-interval-s`, counted from the ledger, so a restart does not reset it. |
| One request per event | The POST is never repeated; an unknown outcome spends the event. |
| Token | The only targets are the GitHub API and a loopback server. The token is never printed or logged. |
| Plain connection | A broker off this machine is refused without `--allow-plaintext`. TLS is not implemented. |
| Who may publish | Whoever can publish to the topic can start a VM. Limit it with the broker's access rules. |

## Not covered

TLS to the broker, a session that survives a restart, reconnection (a lost connection ends `listen` with status 3, so run it under a supervisor), several nodes in one event, and a trigger for P2 alone.

Exit status: 0; 2 for usage, configuration or a file that cannot be trusted; 3 when the broker refuses or is lost; 130 when `listen` is interrupted. The client, `scripts/odim_mqtt.py`, speaks MQTT 5.0 with QoS 0 and 1 and uses only the standard library.
