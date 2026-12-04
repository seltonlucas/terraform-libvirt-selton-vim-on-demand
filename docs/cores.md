# Cores

P1 builds the cluster and, when asked, hands it to the pipeline of a 5G core. Each core lives in its own repository, and P1 knows it only through `cores.json`:

```json
{
  "cores": {
    "free5gc": {"repository": "<owner>/free5gc-osm", "workflow": "deploy.yaml", "ref": "main", "token_secret": "FREE5GC_DISPATCH_TOKEN"}
  }
}
```

| Field | Meaning |
|---|---|
| name (`free5gc`) | The value of the `core` input: lowercase letters, digits and `-`. |
| `repository` | `owner/name` of the core repository. |
| `workflow` | File name of the workflow to dispatch there (`.yaml` or `.yml`). |
| `ref` | Branch dispatched by default. |
| `token_secret` | Name of the secret in this repository that holds the token for that repository. It must end in `_DISPATCH_TOKEN`, so an entry cannot name an unrelated secret. |

## Using a core

Start P1 with `core=free5gc`, or `"core": "free5gc"` in a `repository_dispatch` payload. When the gate passes, P1 dispatches the core's workflow and records the run in `metrics/dispatch.json`. With `core` empty nothing is dispatched.

- `core_ref` runs another branch of the core repository, for testing. It needs a `core`.
- An unknown core is refused before anything is created. So is a missing token secret; the message names it.
- `cluster_name` and `config_base64` are required with a core: they are what the core receives.
- Keep one fine-grained token per core repository (Actions read and write on that repository only).

## What a core repository provides

1. A workflow, named in `cores.json`, with `workflow_dispatch` inputs `cluster_ip`, `cluster_name`, `config_base64`, `experiment_id`, `minimum_ready_nodes`, `readiness_timeout_s`, `cluster_user`, `upstream_run_id` and `upstream_run_attempt`, all strings.
2. `run-name: ODIM-<experiment_id>`. P1 reads the created run back and compares this title to confirm it started the right run.
3. Its own readiness check before it changes anything, reported under the experiment id.
4. A teardown workflow, so that what the core leaves behind can be removed.

## Adding a core

1. Create the repository and check that the workflow runs when dispatched by hand with those inputs.
2. Create the token and save it as the secret named in `token_secret`, for example `OPEN5GS_DISPATCH_TOKEN`.
3. Add the entry to `cores.json` in a pull request. The registry is validated when it loads (name, `owner/name`, file name, branch name, secret name, no other keys), and a malformed registry stops the run before any VM exists.
4. Run P1 with `core=<name>` and `core_ref=<branch>` first, and merge once the handoff behaves.

Only the registry names a core. No P1 script or workflow mentions one.
