# Cleaning up leftover VMs

The workflow `ODIM VM cleanup` removes what one pipeline group left on the libvirt host: its VM, its storage pool and volumes, and the networks that only that VM used. Use it when a run could not clean up after itself: a cancelled run, or a core handoff, which leaves the VM under the core's deployment (P1 refuses `destroy_after` with a core).

It never runs by itself. Start it from the Actions tab. It uses the same secrets as the pipeline and the pinned host keys: without `ODIM_KNOWN_HOSTS` it refuses to run.

## Inputs

| Input | Meaning |
|---|---|
| `group` | The pipeline group, for example `cp` (pool `pool-<group>`). 1 to 32 characters of `a-z`, `0-9` and `-`. |
| `mode` | `list` shows every domain, network and pool on the host. `dry-run` (the default) shows what would be removed. `apply` removes it. |
| `confirm` | The group name again. Only `apply` reads it, and it fails when the value differs. |

## Procedure

1. Run `list` and read the host.
2. Run `dry-run` and read the plan.
3. Run `apply` with `confirm` set to the group. It starts only from `main`.
4. The run lists the host again and fails if a planned object is still there. A second `apply` finds nothing and succeeds.

`list` and `dry-run` can start from any branch and use a read-only libvirt connection.

## What is removed

The unit of removal is the closure of one storage pool:

1. The domains with a disk in `<pool root>/<group>`. A running domain is stopped first, and its NVRAM goes with it.
2. The networks named `<node>-net` of those domains, when no other domain uses them. A guest attached by network name always blocks the removal. A guest on the network's bridge blocks it only when the network creates that bridge itself, not when it forwards onto an existing host bridge. Other networks, for example `default`, are listed as kept.
3. The volumes of the pool, then the pool and its directory.

Networks go before the volumes on purpose: if a later step fails, a rerun still finds everything that belongs to the group. Other groups, other pools and unrelated networks are never part of the plan.

## When it refuses

The run stops before it changes anything.

| Refusal | Fix |
|---|---|
| A domain or volume name is not a plain name (letters, digits, `.`, `_`, `-`), or it is all digits or a UUID. | Rename it by hand on the host. |
| The pool is not a plain directory pool, does not point at `<pool root>/<group>`, or a volume path leaves that directory. | Correct the pool definition. |
| The pool is not active. | `virsh pool-start <pool>`, then run again. |
| A domain has a disk outside the pool, a block device, a file that is not a volume of the pool, or other paths inside the pool directory (backing files, shared directories). A disk given as pool and volume name counts as inside when the volume exists. | Inspect the domain, and remove it by hand if it is yours. |
| A node network is shared with a domain outside the group. | Detach that domain first. |
| The host changed between the two readings made before the removal. | Run again. |
| `apply` while a run of the pipeline workflow is queued, pending, waiting or in progress, or when that cannot be determined. The check runs right before the removal. | Wait for the run to finish. |

## Evidence

Each run uploads the artifact `cleanup-<run id>`: the host listing before the removal (and after it, for `apply`), the plan and the removal output. The listing names every domain, network and pool on the host, so keep the repository private or restrict who can read artifacts.

## Limits

- The group is the only selector: no age or prefix sweep, no schedule.
- The libvirt key can manage every object on the host. This workflow limits what it does with the key, not what the key can do. Restricting the key takes a privileged change on the libvirt host.
- Cleanups never overlap each other, but a pipeline run started during a cleanup is not blocked. Only runs of the pipeline workflow in this repository are checked, not other tools that use the host.
- A removal that stopped half way can be rerun once the cause is fixed. If it left the pool inactive, start it first.
