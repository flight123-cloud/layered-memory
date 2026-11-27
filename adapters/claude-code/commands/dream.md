---
description: Run lmem's dreaming pass now (verify notes, fill gaps, update the wiki, rewrite MEMORY.md)
allowed-tools: Bash(lmem:*)
argument-hint: "[--dry-run]"
---

Run the memory dreaming pass for this project and report what changed.

1. Run `lmem dream $ARGUMENTS` with Bash. It can take a few minutes.
2. From the JSON report, summarize in a few lines: notes verified, wrong or stale notes and their
   corrections, new notes, wiki pages created or updated, links fixed, and any warnings.
3. If `metrics.compress_needed` is true, say the wiki has grown large and the next dream will compress it.
4. If it used `--dry-run`, say that nothing was written.
