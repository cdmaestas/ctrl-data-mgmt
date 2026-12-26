# Runbook: cataloguing an IBM Storage Scale filesystem

For the administrator of a Storage Scale cluster. It covers listing a fileset or
a whole filesystem, importing it, finding duplicates and cold data, keeping the
index current, and adding files the policy engine cannot see.

cdm never needs root, never runs anything on the cluster, and never changes or
deletes a file. It prints scripts and rules; you review them and run them.

## Before you start

**Pick one machine to hold the index.** It should mount the filesystem, because
finding duplicates means reading files, and have room on a **local** disk.
Never put the index on GPFS, NFS or any other shared filesystem: SQLite's
locking is not dependable there and the index can be corrupted
([why](multi-host.md#the-constraint-that-shapes-the-design)).

| need | how much |
|---|---|
| Python | 3.9 or newer; nothing else |
| Space for the index | about 800 MB per million files, and as much again free while an import runs |
| Space for a listing | about 300 bytes per file, twice over while it is being written: once in `$TMPDIR` (default `/tmp`), once at its destination |
| Root | only to run the listing script, and any migration you decide on |

`mmapplypolicy` also needs temporary space of its own; see its `-s` and `-g`
options if `/tmp` is small.

**Install.** cdm is not on PyPI yet, so install from GitHub:

```bash
pipx install git+https://github.com/cdmaestas/ctrl-data-mgmt
```

With no pipx or no route to GitHub, copy a checkout to the machine and run it in
place, from the top of the checkout. It has no dependencies:

```bash
python3 -m cdm --version
```

**Decide where the index lives and who can read it.** It names every file it
covers. cdm creates it readable only by the user who runs it, by default in
`~/.local/share/ctrl-data-mgmt/`. If home directories are on GPFS or NFS, move
it to local disk, in every shell and cron job that runs cdm:

```bash
export CDM_DATA_DIR=/var/local/cdm
```

## 1. List a fileset

**Start with one fileset.** `--whole-filesystem` lists every user's files: the
listing and the index then hold everyone's file names, and file names are often
sensitive in themselves. Check that your site's rules allow it first.

```bash
cdm policy --device fs1 --fileset proj > cdm-list.sh
```

Read `cdm-list.sh`. It runs a single `LIST` rule with `mmapplypolicy -I defer`,
which reads metadata and moves, changes and deletes nothing. Then, as root, on
a node that mounts the filesystem:

```bash
sh cdm-list.sh /var/local/cdm/fs1-proj.list.raw
```

- The scan loads the metadata disks. On a large filesystem run it at a quiet
  time, and spread it with `cdm policy --nodes nsdNodes`.
- The listing appears only when it is complete, readable by root alone. If you
  import as another user, hand it over with `chown`; do not make it readable to
  everyone.
- The name must end in `.raw`.

## 2. Import it

```bash
cdm import --policy /var/local/cdm/fs1-proj.list.raw --root /gpfs/fs1/proj
```

`--root` is the fileset's junction, or the mount point for a whole filesystem.
cdm can work it out, but naming it every time keeps repeat imports under the
same root whatever the listing contains.

The import first proves the listing complete, then writes in one transaction.
**If it fails, the index has not changed.** In testing, 10 million
entries took under 6 minutes and 400 MB of memory on a fast laptop; a server's
disk and processor may be slower. Afterwards:

```bash
rm /var/local/cdm/fs1-proj.list.raw
cdm roots
cdm doctor
```

`doctor` says whether access times can be trusted. They follow the filesystem's
`mmlsfs -S` setting: with `yes`, Storage Scale does not record reads, so cdm
treats "last read" as unknown and will not suggest cold data.

## 3. Use it

```bash
cdm storage                                   # space by pool and fileset
cdm du /gpfs/fs1/proj --depth 2               # biggest directories
cdm find --root /gpfs/fs1/proj --larger-than 100G --accessed-before 180d
cdm suggest                                   # what is worth doing, ranked
cdm guide                                     # what to do next
```

Everything here is answered from the index, not the filesystem, so it is as old
as the last import. Check a file is still what the index says before acting on
it.

## 4. Find duplicates

A listing has no file contents, so candidates must be read. Only files that
share a size with another are read, and only 128 KiB of each:

```bash
cdm hash --root /gpfs/fs1/proj --min-size 1M --progress
cdm dupes --min-size 1M --verify
```

- Run it where the filesystem is mounted, as a user who can read the files. It
  reports how many it could not read.
- It can be stopped and rerun; it continues where it left off.
- `dupes --verify` reads the candidates in full. Raise `--min-size` to limit it.

## 5. Review a tiering suggestion

When files that have been neither modified nor read for 180 days are still on
the fast pool, `cdm suggest` drafts a `MIGRATE` rule. It is a draft: cdm does not
know your quotas, your other policies or your users' plans.

1. Check the pools are the ones you mean. `--fast-pool` defaults to `system`;
   the destination is the one other pool in use, or `--cold-pool`.
   `--cold-after` sets the age.
2. Save the rule as `cdm-tier.pol` and read it. `FOR FILESET` should name only
   the fileset you listed.
3. Dry-run it as root. This reports what would move and moves nothing:

   ```bash
   mmapplypolicy fs1 -P cdm-tier.pol -I test
   ```

4. Compare the files and bytes chosen with what `cdm suggest` reported. They
   differ a little, since the filesystem has moved on. If they differ a lot,
   import again and start over.
5. Check the destination has room (`mmdf fs1`), and tell the owners.
6. Only then run it for real, at a quiet time. The rule is not installed as the
   filesystem's policy; it runs once.

## 6. Keep it current

`cdm guide` asks for a new import after 7 days. Each import replaces the last, so
deleted files disappear, and hashes are kept for files that did not change.

A nightly job, as root, using the script you reviewed in step 1:

```sh
#!/bin/sh
# /usr/local/sbin/cdm-nightly
set -eu
umask 077
export CDM_DATA_DIR=/var/local/cdm
list=/var/local/cdm/fs1-proj.list.raw
sh /usr/local/sbin/cdm-list-fs1-proj.sh "$list"
/usr/local/bin/cdm import --policy "$list" --root /gpfs/fs1/proj
rm -f "$list"
```

`set -e` stops the job if the listing fails, leaving yesterday's index in place.
Keep both scripts writable only by root, since root runs them. Run as root like
this, the index belongs to root too.

`cdm guide --schedule` is for scanned folders, not imported listings.

## 7. Add files the policy engine cannot see

Node-local scratch disks, workstations and NFS mounts are scanned where they
are, then merged:

```bash
cdm scan /local/scratch && cdm export -o node7.cdm-export     # on each node
cdm merge node*.cdm-export                                    # where the index is
cdm find --all-hosts --larger-than 10G
```

- Each node keeps its own index on its own local disk.
- A merge is all or nothing. If one file is incomplete it is named and nothing
  is merged; leave it out and run the merge again.
- A dump names every file it covers. Treat it like a listing.
- Do not scan a Storage Scale filesystem this way; import a listing instead.

[multi-host.md](multi-host.md) shows how to do this with `pdsh`.

## When something goes wrong

| message | what to do |
|---|---|
| `could not read the cluster name or the atime setting` | Run the script as root on a cluster node; `mmlscluster` and `mmlsfs` must work there |
| `mmapplypolicy failed; nothing was written` | The reason is in the lines above it. `/tmp` filling up is common |
| `has no end marker, so it is incomplete` | The copy was cut short. Copy it again, or list again |
| `end marker says N rows, read M` | The listing was altered or damaged. List again |
| `is outside the root` | `--root` is not a parent of everything listed. Use the junction or the mount point |
| `complete but lists nothing; pass --root` | The fileset is empty, or the name is wrong. With `--root`, everything indexed under it is removed |
| `is this machine's own name` | The dump was made on this machine, or on one with the same hostname. Leave out this machine's own dump and scan here instead; if it came from another machine, scan and export there again with `CDM_HOST` set to a different name |
| `other users on this machine can read it` | The directory's filesystem ignores file modes. Move the index with `CDM_DATA_DIR` |
| `database is locked` | Another cdm command is writing. Wait for it to finish |

To start again, `cdm forget /gpfs/fs1/proj` drops the listing from the index. It
touches nothing on the filesystem.

## Check a release on a real cluster

The automated tests use one sanitized listing and made-up data. Before relying
on a new version, run this on a real cluster and record the results in the pull
request, **without file, fileset, node or cluster names**. Use a throwaway index
so your real one is not involved:

```bash
export CDM_DATA_DIR=$(mktemp -d /var/tmp/cdm-check.XXXXXX)
```

If the filesystem is empty, or its own data should stay out of this, fill a new
directory with made-up files first. From a checkout of this repository:

```bash
python3 scripts/sample_tree.py /gpfs/fs1/cdm-sample
```

It prints what cdm should find there. Do check 6 before anything reads the cold
files, since reading one makes it recent. Check 6 also needs data in a second
storage pool; where the files land is up to the placement policy.

1. **Whole-filesystem import.**

   ```bash
   cdm policy --device fs1 --whole-filesystem > cdm-list.sh
   sudo sh cdm-list.sh /var/tmp/fs1.list.raw
   sudo chown "$(id -un)" /var/tmp/fs1.list.raw
   cdm import --policy /var/tmp/fs1.list.raw --root /gpfs/fs1
   ```

   The listing is readable by root alone, hence the `chown`. It is needed again
   each time you list.

   *Pass:* the entry count equals the one the script printed, less one if the
   mount point itself was listed. Note the entries per second.

2. **The commands work on the rows.** Run `cdm storage`, `cdm du /gpfs/fs1`,
   `cdm find --larger-than 10G`, `cdm suggest` and `cdm guide`.
   *Pass:* each answers, and one file from `find` matches `stat` for size and
   modification time. Compare `cdm storage` with `mmdf fs1`: cdm adds up file
   sizes, not allocated blocks, so expect the same proportions, not the same
   numbers.

3. **A damaged listing changes nothing.**

   ```bash
   cdm roots > before
   head -n -1 /var/tmp/fs1.list.raw > /var/tmp/cut.list.raw
   cdm import --policy /var/tmp/cut.list.raw --root /gpfs/fs1; echo "exit $?"
   cdm roots | diff before - && echo unchanged
   ```

   *Pass:* "no end marker", `exit 1`, `unchanged`.

4. **Duplicates.** Copy a file of over 1 MiB beside itself, list and import
   again, then run `cdm hash --root DIR` on that directory and `cdm dupes
   --verify`. *Pass:* the pair is reported as verified. Delete the copy, list
   and import again. *Pass:* it is gone from `cdm find`.

5. **Two hosts merge.** On two nodes, each with its own `CDM_DATA_DIR` on local
   disk, scan the same path (such as `/etc`), then export. Copy both dumps to
   one place and merge them into a third index:

   ```bash
   export CDM_DATA_DIR=$(mktemp -d /var/tmp/cdm-merge.XXXXXX)
   export CDM_HOST=cdm-check-merge
   cdm merge *.cdm-export
   ```

   Without `CDM_HOST`, merging on either of the two nodes is refused: cdm will
   not let a dump stand in for that machine's own scan. *Pass:* `cdm roots`
   shows both hosts, and `cdm find --all-hosts` lists the path once for each.
   Then `unset CDM_HOST`, and set `CDM_DATA_DIR` back to the first throwaway
   index.

6. **A tiering draft**, if there is one: save it and run `mmapplypolicy fs1 -P
   cdm-tier.pol -I test`. *Pass:* it is accepted, and the files chosen are about
   what `cdm suggest` reported. Do not run it without `-I test`.

Then delete the listings, the dumps and the throwaway indexes.
