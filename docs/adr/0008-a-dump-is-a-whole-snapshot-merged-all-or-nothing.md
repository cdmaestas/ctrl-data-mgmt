# 0008 — A dump is a whole snapshot, and a merge is all or nothing

**Context.** A policy listing cannot see node-local disks, workstations or
network filesystems without a policy engine. Those are scanned where they are,
and `cdm export` / `cdm merge` bring the results into one index. The first
design note had merge replace rows one `(host, path)` at a time.

**Decision.**

- **A snapshot is a root and everything below it**, including roots nested
  inside, with a header, an end marker holding the row count, and a digest.
  Merge replaces that host's rows under that root. Row-by-row merging could
  never remove a file deleted at the source, and exporting only the rows the
  outer root owns would make a nested root's files look deleted.
- **All or nothing across every file given.** Each file is read and checked
  completely before anything is written, then checked again while writing in one
  transaction. One bad file stops the whole merge, and every bad file is named.
  The cost: one dead node blocks a 64-node merge until it is left out.
- **Export refuses an unfinished scan**, whose rows are part old and part new.
- **Merge refuses** Storage Scale listings, this machine's own name, a scan older
  than the one it holds, and the same host and root twice in one merge -- which
  is what several machines all named `localhost` look like.
- **Merged rows stay out of answers unless asked for** with `--all-hosts`. Their
  paths mean nothing on this machine, so `suggest`, `guide`, `hash` and `cdm mcp`
  leave them out, and `dupes --verify` never opens them.

**Why.** This is the rule scans and imports already follow: absence is only
inferred from something proven complete. The digest is there because a count
cannot see a damaged line that still parses.

**Consequences.** No schema change: `roots.source` gains the value `merge`. Two
separate merges from different machines sharing a name cannot be told apart, so
each needs its own `CDM_HOST`. A change to the dump's columns needs a new
format number.
