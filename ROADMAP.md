# Roadmap · 路线图

## 0.2 (this release · 本版本)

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

## 0.3 (planned · 计划中)

- **Memory timelapse · 记忆延时回放**: replay memory dream by dream (notes appearing, being
  verified, corrected and expiring; the wiki and `MEMORY.md` growing) as a view in `lmem ui`.
  Built on the per-note verdicts that 0.2 reports already record; older reports without them show
  counts only.
  在 `lmem ui` 中按做梦顺序回放记忆的变化：笔记的出现、验证、纠正、过期，wiki 和 `MEMORY.md` 的增长。
  直接使用 0.2 起报告中记录的逐条判定；更早的报告只能显示数量。

## Open questions · 待定

- Vector search: needs an embedding dependency, against the stdlib-only rule.
  向量检索：需要引入嵌入模型依赖，与"只依赖标准库"的原则冲突。
- A short guide to browsing a store in Obsidian (wiki links and note properties look compatible; not yet verified).
  在 Obsidian 中浏览记忆的简短说明（wiki 链接和笔记属性格式看起来兼容，尚未验证）。
