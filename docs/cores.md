# Cores

P1 builds the cluster and, when asked, hands it over to a 5G core pipeline. Each core lives in its own repository. P1 knows them only through `cores.json`:

```json
{
  "cores": {
    "free5gc": {"repository": "seltonlucas/free5gc-osm", "workflow": "deploy.yaml", "ref": "main", "token_secret": "FREE5GC_DISPATCH_TOKEN"}
  }
}
```

| Field | Meaning |
|---|---|
| name (`free5gc`) | The tag you pass as the `core` input. Lowercase letters, digits and `-`. |
| `repository` | `owner/name` of the core repository. |
| `workflow` | File name of the workflow to dispatch in that repository. |
| `ref` | Branch dispatched by default. |
| `token_secret` | Name of the repository secret in the Terraform repository that holds the token for this core's repository. Must end in `_DISPATCH_TOKEN`, so an entry cannot point at an unrelated secret. |

## Choosing a core

Start P1 with `core=free5gc` (or put `"core": "free5gc"` in a `repository_dispatch` payload). When the cluster is ready, P1 dispatches that core's workflow and records the run in `metrics/dispatch.json` (including the core name). With `core` empty (the default) nothing is dispatched and the report says `disabled`.

- `core_ref` runs another branch of the core repository, for testing. It needs a `core`.
- An unknown core is refused before anything is provisioned.
- `cluster_name` and `config_base64` are required with a core: they are what the core receives.
- The core's own secret (`token_secret`, for example `FREE5GC_DISPATCH_TOKEN`) must exist **in the Terraform repository**; it is checked before provisioning starts, and the message names the missing secret. One token per core repository keeps each token as narrow as possible.
- `dispatch_free5gc` and `free5gc_ref` no longer exist and are rejected.

## What a core repository must provide

The workflow named in `cores.json` must:

1. accept `workflow_dispatch` with the inputs `cluster_ip`, `cluster_name`, `config_base64`, `experiment_id`, `minimum_ready_nodes`, `readiness_timeout_s`, `cluster_user`, `upstream_run_id` and `upstream_run_attempt` (all strings);
2. set `run-name: ODIM-<experiment_id>`, because P1 reads the created run back and compares this title to verify it started the right run;
3. do its own readiness check before changing OSM, and report in terms of the experiment id.

A core repository should also offer a teardown workflow, so what a core leaves in OSM can be removed (see the teardown guide in the free5gc repository for the model).

## Adding a core

1. Create the core repository with a workflow meeting the contract above, and check that it runs when dispatched by hand with those inputs.
2. Create a fine-grained token with Actions read and write on that repository only, and save it as a secret in the Terraform repository under the name you put in `token_secret` (for example `OPEN5GS_DISPATCH_TOKEN`).
3. Add the entry to `cores.json` in a pull request. The registry is validated on load (name, `owner/name`, a plain `.yaml` or `.yml` file name, a safe branch name, a `..._DISPATCH_TOKEN` secret name, no other keys), and a malformed registry stops the run before any VM is created.
4. Run P1 with `core=<name>` and `core_ref=<branch>` first, then merge when the handoff behaves.

Only the registry names a core. No P1 script or workflow mentions one.
