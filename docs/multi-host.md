# Multi-host scanning with pdsh

**Status: `cdm export`, `cdm merge` and `cdm import --policy` are built.** GPFS
goes through policy import; export/merge covers what a policy scan cannot see
([ADR 0008](adr/0008-a-dump-is-a-whole-snapshot-merged-all-or-nothing.md)). The
sharded walk is not built; it is in the [roadmap](roadmap.md)'s backlog.

Reference: [chaos/pdsh](https://github.com/chaos/pdsh), GPL-2.0.

## What pdsh gives us

`pdsh` runs a command on many hosts in parallel. The `exec` rcmd module is the
relevant one — it "executes an arbitrary command for each target host", with
the first remote argument being the local command to run:

```bash
pdsh -R exec -w node[1-64] ssh -x -l %u %h cdm scan /local/scratch
```

Substitutions available in the exec module:

| token | expands to |
|---|---|
| `%h` | target hostname |
| `%u` | remote username |
| `%n` | target rank, `0..n-1` |
| `%%` | a literal `%` |

`-w` takes a hostlist (`node[1-64]`, files, filters), and `-f` sets the fanout
— the number of commands running at once, default 32.

## Two different uses, often confused

**Fan-out across machines.** Each node scans its own local storage and returns
results. This is the obvious one, and it is what `host` is for.

**Rank-sharding one tree.** `%n` gives each invocation an index, which means
`pdsh -R exec` can drive N parallel workers over a *single* filesystem with no
remote hosts involved at all. Useful on a shared mount that one thread cannot
walk fast enough.

These need different things from `cdm`, and only the first needs a `host`
column. Don't build one and assume it covers the other.

## The constraint that shapes the design

**The index must never live on the shared filesystem.** SQLite's locking relies
on POSIX advisory locks behaving correctly, which is not dependable over NFS and
is a bad bet on GPFS or Lustre. N nodes writing one index file over a parallel
filesystem is how you get a corrupted database, and it will corrupt
intermittently under load rather than fail cleanly in testing.

So the model is **scan local, merge central**, not **write shared**:

1. Each host scans to its own local index, on local disk.
2. Each host emits a portable dump of its rows.
3. A collector merges the dumps into one index, keyed by `(host, path)`.

That is why `(host, path)` is the primary key rather than `path` alone.

## Doing it

Each node scans its own disk into its own index, also on its own disk:

```bash
pdsh -w node[1-64] cdm scan /local/scratch
pdsh -w node[1-64] cdm export > nodes.cdm-export
cdm merge nodes.cdm-export
```

`pdsh` puts `host: ` in front of every line and mixes the hosts together;
`cdm merge` separates them again. To get one file per host instead, pipe through
`dshbak -d DIR`. That is worth doing for many nodes, because a merge is all or
nothing: with separate files, a node that failed can be left out.

- Every machine needs a host name of its own. If several are called
  `localhost`, scan with `CDM_HOST` set.
- An NFS or SMB mount is scanned by **one** machine, under a logical name:
  `CDM_HOST=nfs-home cdm scan /home`, then `CDM_HOST=nfs-home cdm export`. Forty
  nodes scanning it would report every file forty times.
- A dump names every file on the host. `-o` creates it readable only by you; with
  shell redirection, set `umask 077` first.

## What is not built

- A rank-shard flag for the second use case — something like
  `cdm scan PATH --shard N/TOTAL`, splitting on top-level subdirectories rather
  than a hash of the path, because the file list isn't known until the walk has
  already happened.

## Why not on GPFS

On Spectrum Scale, a POSIX walk is the wrong tool regardless of how many nodes
run it in parallel. `mmapplypolicy` reads inode metadata directly and produces
a listing orders of magnitude faster than `scandir` across any number of
workers.

So GPFS goes through `cdm import --policy FILE`, which loads an `mmapplypolicy`
listing into the same schema: same index, same queries, none of the crawling.
`cdm merge` refuses rows that came from one.

## Licensing

pdsh is GPL-2.0; this project is Apache-2.0. Invoking `pdsh` as a subprocess is
not linking and creates no derivative work, so there is no conflict in
*calling* it. Do not vendor pdsh source into this tree.
