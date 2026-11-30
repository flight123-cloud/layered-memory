# Roadmap · 路线图

## 0.2 (released · 已发布)

- `lmem ui`: a local page to look back at memory: overview, injected memory, notes traced to
  their transcript turn, dream history with `MEMORY.md` diffs, wiki, transcripts.
  本地回溯界面：概览、注入内容、可追溯到对话原文的笔记、带 `MEMORY.md` 差异的做梦记录、wiki、对话记录。
- Note actions: confirm, mark wrong, correct, send back for re-check, dream now. Only notes change;
  the next dream applies them to the wiki and `MEMORY.md`.
  笔记操作：确认、标记为错误、更正、退回重新核对、立即做梦。操作只改笔记，下次做梦时应用到 wiki 和 `MEMORY.md`。
- Runs on a server too: `lmem ui start|stop|status|url`, a login link that survives restarts, and a
  docker compose sidecar for DeerFlow, viewed from your computer through an SSH tunnel.
  也能跑在服务器上：`lmem ui start|stop|status|url`、重启后不变的登录链接，以及给 DeerFlow 用的 docker compose 附属容器，本地通过 SSH 隧道查看。
- Dream reports record every per-note verdict and the injected memory before and after, so the
  history can be replayed later.
  做梦报告记录逐条笔记的判定和注入内容的前后对比，为之后的回放留下数据。

## 0.3 (this release · 本版本)

- **Memory replay · 记忆回放**: a view in `lmem ui` that plays memory back dream by dream: notes
  appearing, being verified, corrected and expiring; your actions; the injected memory and wiki
  growing. Reports from before 0.2 carry counts only; those frames are marked, and the replay is
  reconciled to the real current state at the end.
  在 `lmem ui` 中按做梦顺序回放记忆：笔记的出现、验证、纠正、过期，你的操作，注入内容和 wiki 的增长。
  0.2 之前的报告只有数量，这些帧会标出，回放结束时按实际状态校准。
- Exact timestamps on notes, actions and dreams, so events within the same second are ordered
  correctly; dream reports can no longer overwrite each other within one second.
  笔记、操作和做梦都记录精确时间，同一秒内的事件也能正确排序；同一秒内的两次做梦不会再互相覆盖报告。

## Open questions · 待定

- Conflict detection between notes uses word overlap, so a paraphrased contradiction (e.g. "install
  with npm" vs. "this repo uses pnpm") is only caught at the older note's next scheduled re-check.
  A model-based check on new notes would catch it at once, at some cost per dream.
  笔记间的冲突检测基于词语重合，换了说法的矛盾（如"用 npm 安装"和"本仓库用 pnpm"）要等旧笔记下次按计划复查时才会发现。
  对新笔记做一次基于模型的冲突检查可以立即发现，但每次做梦会多一些开销。
- Vector search: needs an embedding dependency, against the stdlib-only rule.
  向量检索：需要引入嵌入模型依赖，与"只依赖标准库"的原则冲突。
- A short guide to browsing a store in Obsidian (wiki links and note properties look compatible; not yet verified).
  在 Obsidian 中浏览记忆的简短说明（wiki 链接和笔记属性格式看起来兼容，尚未验证）。
