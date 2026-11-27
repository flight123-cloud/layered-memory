# lmem：分层记忆＋离线"做梦"

本项目参照 Anthropic 文章 *The components of agent memory* 的思路，实现了一个与具体框架无关的记忆核心，并提供四个框架的适配器：**Claude Code、Hermes Agent、DeepSeek Harness (dsh)、DeerFlow 2.0**。

```
transcripts/   第 0 层  对话记录（基准真相，只追加写入，带全文索引）
notes/         第 1 层  笔记，每条都视为"预测"：带出处、置信度、易变性和验证状态
wiki/          第 2 层  wiki 页面，互相链接，index 自动生成
MEMORY.md      第 3 层  注入层，有硬性预算，只有做梦能写
dreams/        每次做梦的报告；整个目录用 git 管理，改错了可以回滚
```

做梦依次执行六步：**补漏**（找出该记却没记的内容，生成的笔记一律是未验证状态）、**核对**（拿笔记和对话记录对质，纠正错误或过时的内容；补漏产生的笔记也要经过这一步）、**整合**进 wiki、**提升**到 MEMORY.md、**体检**（修复死链、找出孤立页面、计算膨胀指标）、**提交**（先在暂存区完成，再逐个文件合并回去并做 git commit；做梦期间其他会话新写或修改的笔记会保留）。每一步互相隔离，某一步失败时其余步骤照常运行；补漏失败时待处理会话不会被清掉，留到下次。

## 设计要点

| 文章观点 | 实现方式 |
|---|---|
| 笔记是预测，可能出错，也可能过时 | 每条笔记都有 `status`（unverified/verified/wrong/stale/superseded）和 `evidence`（指向 `会话#轮次`） |
| 对话记录是基准真相 | 做梦时拿笔记和原始记录对质；框架压缩上下文时，归档只追加、不覆盖（`sync_snapshot`） |
| 注入层必须小 | 默认上限 200 行或 8000 字符，由代码截断，不靠模型自觉；只有做梦能写 MEMORY.md，模型没有写它的工具 |
| 讲目的，不定死规则 | 默认使用"目的模式"提示，同时提供 `strict` 模式给较弱的模型 |
| wiki 会膨胀 | 计算 wiki 与原始记录的体积比和页面数，超过阈值就在下次做梦时强制压缩 |
| 做梦很耗算力 | 按易变性安排复查周期（high 1 天、medium 7 天、low 30 天），并限制每轮的处理量；连续多次判为"证据不足"的笔记会过期（默认 3 次，`dream.max_uncertain`），不会一直占用验证额度 |
| 记忆可能互相矛盾 | 新笔记和已验证笔记内容相近时（比如用户纠正了旧说法），把旧笔记拉进同一批一起核对，由更晚的证据决定谁留下 |
| 对话记录里可能有注入内容 | 工具输出、网页内容一律视为数据；补漏产生的笔记必须经过核对；用 `claude` CLI 做梦时禁用所有工具、MCP 和技能，并在空的临时目录里运行 |

## 安装

```bash
pip install -e /path/to/layered-memory      # 只依赖标准库，Python 3.10+
lmem status
```

做梦需要一个模型。按以下优先级自动识别：`LMEM_LLM` → `ANTHROPIC_API_KEY` → `DEEPSEEK_API_KEY` → `OPENAI_API_KEY` → 本机已安装的 `claude` CLI。

```bash
export LMEM_LLM=openai LMEM_LLM_BASE_URL=https://api.deepseek.com LMEM_LLM_MODEL=deepseek-chat LMEM_LLM_API_KEY=...
# 也可以写进 ~/.lmem/config.json：{"llm": {"provider": "anthropic", "model": "...", "api_key_env": "ANTHROPIC_API_KEY"}}
```

常用命令：`lmem inject`、`lmem search <词>`、`lmem wiki [页面]`、`lmem dream [--dry-run]`、`lmem serve-mcp`、`lmem serve-http`。

HTTP API 默认需要鉴权：除 `/health` 外都要带 `Authorization: Bearer <token>`。token 取 `$LMEM_HTTP_TOKEN`，未设置时自动生成到 `$LMEM_HOME/http.token`（权限 600），DSH 插件会自动读取。带浏览器 `Origin` 头或 `Host` 不是本机地址的请求会被拒绝，POST/PUT 必须是 `application/json`。确实不需要鉴权时用 `lmem serve-http --no-token`。

## 接入四个框架

### 1. Claude Code（插件：hooks＋MCP＋技能＋斜杠命令）

```bash
/plugin marketplace add /path/to/layered-memory
/plugin install lmem@lmem
```

- `SessionStart`：注入 MEMORY.md 和使用说明
- `Stop` / `PreCompact` / `SessionEnd`：归档 `transcript_path`；`SessionEnd` 还会把会话计入待做梦队列，攒够数量后自动在后台做梦
- MCP 工具：`memory_note`、`memory_search`、`wiki_read`
- 斜杠命令：`/lmem:dream`、`/lmem:memory`

项目 ID 默认根据 cwd 推导，可用 `LMEM_PROJECT` 覆盖。

### 2. Hermes Agent（MemoryProvider 插件）

```bash
cp -r adapters/hermes/lmem $HERMES_HOME/plugins/lmem
hermes memory setup     # 选择 lmem；或在 config.yaml 中设置 memory.provider: lmem
```

Hermes 生命周期与 lmem 的对应关系：

- `system_prompt_block`：注入记忆
- `prefetch`：本地全文检索召回
- `sync_turn`：归档对话
- `on_pre_compress`：压缩前抢先归档
- `on_session_end`：计入待做梦队列，可能触发做梦
- 工具通过 `get_tool_schemas` 提供

存储放在 `<hermes_home>/lmem/`，按 profile 隔离。只有 `primary` 上下文写入记忆，subagent、cron 等上下文只读。

### 3. DeerFlow 2.0（MemoryManager 后端）

把 `adapters/deerflow` 加入 PYTHONPATH（或用 pip 安装），然后把 `config.snippet.yaml` 合并进 `config.yaml`：

```yaml
memory:
  mode: tool
  manager_class: lmem_deerflow.manager:LmemDeerFlowManager
  backend_config: { project: deerflow, storage_path: ~/.lmem, per_user: true, per_agent: true }
```

在 `mode: tool` 下，DeerFlow 自带的 `memory_add`、`memory_search` 等工具会直接接到 lmem 上：`memory_add` 写成一条未验证的笔记，界面上的编辑会生成新的已验证笔记取代旧的，删除则把笔记标为 wrong（保留以便追溯）。记忆按用户和 agent 分桶隔离。DeerFlow 没有"会话结束"事件，所以每个 thread 被 `add` 时就计入待做梦队列。

### 4. DeepSeek Harness（Cordis 插件，TypeScript）

```bash
lmem serve-http &      # 也可以不手动启动：插件默认 autoStart，会自己拉起
pnpm dsh web --patch /abs/path/adapters/dsh/cordis.lmem.yml
```

这正是 DSH 自己功能对照表里写的"Memory: section provider + tool"：

- `ctx.systemPrompt.section`：注入记忆
- `ctx.tools.register`：注册三个工具
- `session/event`：在每轮 `turn/end` 时批量归档
- `agent/disposed`：会话结束

## 测试

```bash
python -m pytest -q tests          # 核心测试，以及基于 Hermes 真实 ABC 的适配器测试（需设置 HERMES_SRC）
LMEM_REAL_LLM=1 python -m pytest -q tests/test_real_llm.py -s   # 用真实模型跑一次做梦（约 1 分钟，消耗 token）
<deerflow venv>/bin/python -m pytest tests/test_adapters.py -k deerflow
```

核心测试用一个模拟模型复现了文章里的 Mt. Moon 实验：植入一条错误笔记，验证做梦能发现并纠正它，同时生成 wiki、修复死链、重写 MEMORY.md；另外测试了 dry-run 不写盘、单步失败被隔离、MCP 协议、HTTP API 和 Claude Code hooks。

## 已知限制

- 做梦的提示词已用真实模型（Claude）跑过一个场景：错误笔记被纠正、用户纠正生效、工具输出里的注入指令被忽略、不产生重复笔记。只是单一场景，换用其他模型（如 DeepSeek）时，建议先跑 `LMEM_REAL_LLM=1 python -m pytest -q tests/test_real_llm.py -s`，再跑几次 `lmem dream --dry-run` 看看报告。
- Claude Code 中同一项目并发开多个会话时，MCP 服务通过进程树找到自己所属的会话（hook 登记祖先进程，MCP 服务从最近的祖先往上找），写笔记前先同步一次对话记录，所以笔记关联的会话和轮次都是准确的。其他宿主通过 MCP 接入时，需要在工具参数 `_session_id` 或环境变量 `LMEM_SESSION_ID` 里传会话 ID，否则退回"最近一次启动的会话"。
- DSH 仍是开发者预览版，事件字段以后可能变化，到时调整 `lmem-memory.ts` 里的 `toEvent()` / `sessionIdOf()`。`agent/disposed` 时优先用 `agent.session` 的会话 ID，这一点按文档推断，未在真实 DSH 上验证。
- 检索使用 SQLite FTS5 trigram（中文要求至少 3 个字，更短时退回 LIKE 匹配），没有使用向量检索。向量检索要引入嵌入模型依赖，和"只依赖标准库"的原则冲突，暂未加入。
