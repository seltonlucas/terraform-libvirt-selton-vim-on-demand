# Cleaning up leftover VMs

The `VM cleanup` workflow removes what one pipeline group left on the libvirt host: its VM, its storage pool and volumes, and the networks that only that VM used. It exists for the cases the pipeline cannot clean up itself, for example when the core handoff is on and `destroy_after` would remove the VM under the core's deployment, or when a run was cancelled after Terraform created the VM.

It never runs by itself. Someone has to start it from the Actions tab (`workflow_dispatch`), and it needs the same repository secrets and the pinned host keys as the pipeline.

## Inputs

| Input | Meaning |
|---|---|
| `group` | The pipeline group, for example `cp`. The pool is named `pool-<group>`. 1 to 32 characters of `a-z`, `0-9` and `-`. |
| `mode` | `list` shows every domain, network and pool on the host. `dry-run` (the default) shows what would be removed. `apply` removes it. |
| `confirm` | Type the group name again. Only `apply` reads it, and `apply` fails when it differs. |

Start with `list`, then `dry-run`, read the plan, and only then `apply`. `list` and `dry-run` can be started from any branch and use a read-only libvirt connection. `apply` only starts from the default branch.

## What is removed

The unit of removal is the closure of one storage pool:

1. The domains with a disk in `<pool root>/<group>`. A running domain is stopped first, and its NVRAM file goes with it.
2. The networks named `<node>-net` of those domains, when no other domain uses them. A guest attached by network name always blocks the removal; a guest on the network's bridge blocks it only when the network creates that bridge itself, not when it forwards onto an existing host bridge. Networks that are not dedicated to the VM (for example a shared `default`) are listed as kept and not touched.
3. The volumes of the pool, then the pool itself, including its directory.

Networks are removed before the volumes on purpose: if a later step fails, a rerun can still find everything that belongs to the group.

Nothing else is removed. Other groups, other pools and unrelated networks are never part of the plan.

## When it refuses

The run stops before changing anything when:

- a domain name or a volume name of the pool is not a plain name (letters, digits, `.`, `_`, `-`), or is all digits or a UUID, which virsh would read as an id;
- the pool is not a plain directory pool, does not point at `<pool root>/<group>`, or a volume path leaves that directory;
- the pool is not active (start it with `virsh pool-start`, then run the cleanup again);
- a domain of the group has a disk outside the pool, a block device, or a disk file that is not a volume of the pool;
- a domain has a disk outside the pool next to a disk in it, or refers to paths inside the pool directory other than through its own disks (backing files, shared directories and similar). A disk given as pool and volume name counts as a disk in the pool when the volume exists there;
- a node network is shared with a domain outside the group;
- the host changed between the two readings made before the removal starts;
- `apply` is requested while a run of the pipeline workflow is queued, pending, waiting or in progress, or when that cannot be determined. The check runs right before the removal.

After a removal it lists the host again and fails if any planned object is still there. A second `apply` for the same group finds nothing to remove and succeeds.

## Evidence

Each run uploads the host listing before and after, the plan and the removal output as the artifact `cleanup-<run id>`. The listing names every domain, network and pool on the host, so keep the repository private or restrict who can read run artifacts.

## Limits

- The group is the only selector. There is no age or prefix based sweep and no schedule.
- The libvirt key used by the pipeline can manage every object on the host. This workflow limits what it does with that key; it does not reduce what the key could do. A host-side restriction needs a separate privileged change on the libvirt host.
- Cleanups never overlap each other (`concurrency`), but a pipeline run started while a cleanup is in progress is not blocked. Do not start both at once. Only runs of the pipeline workflow in this repository are checked, not other tools that use the same host.
- A removal that stops half way (for example a volume that cannot be deleted) can be rerun after the cause is fixed. If it left the pool inactive, start it first.
