# ChatGPT 材料管道

把历史聊天整理为可继续写作的 Markdown：验证来源、筛选候选、生成初稿、独立复核，再由用户明确导入内容库。生成不等于入库，入库不等于发表。

筛选摘要只负责定位。明确要求记录、存档或补充的材料应回读原始问答和现稿后处理；普通闲聊不强行成稿。新任务冻结原文优先规则，保存的AI回答注明归属，旧任务不自动升级或重发。流程与有界上下文见 [内容契约](docs/content-flow.md)。

运行时会在本地工作区记录来源、请求、原始回复、用量与恢复信息；这些私人数据不随公开仓库提供。模型只写正文，程序维护身份和来源关系；这些校验不代表内容经过外部事实核查。

## 安装

需要 Python 3.11 或更新版本，以及已经安装的 `uv`。将两个仓库放在同一父目录，保留以下目录名：

```sh
git clone https://github.com/TraceOnSnow/obsidian-workflow.git
git clone https://github.com/TraceOnSnow/chatgpt-pipeline.git
cd chatgpt-pipeline
python3 scripts/workbench.py setup
.venv/bin/python -m chatgpt_pipeline --help
.venv/bin/python scripts/memory-import.py --help
```

setup 只创建项目内 `.venv` 并安装锁定依赖，不创建材料工作区或笔记库，不调用模型。离线索引本身只用 Python 标准库；上述完整安装还会安装同级 [obsidian-workflow](https://github.com/TraceOnSnow/obsidian-workflow) 提供的 `markdown-library`，供后续入库使用。

## 准备自己的来源

来源、账号标识、工作区、笔记库和密钥均不随仓库提供。以下路径需要替换为自己的明确路径，输出目录必须位于本仓库 `runtime/` 下且尚不存在。原始来源只读，不根据文件名或聊天标题推断账号关系。

已有上传器产生的 `chatgpt-upload-commit` 数据时，可以先验证再索引。普通导出 JSON 不能冒充上传 commit：

```sh
.venv/bin/python -m chatgpt_pipeline verify \
  /absolute/path/to/exports/account-a \
  /absolute/path/to/exports/account-a/commits/HASH.commit.json
.venv/bin/python -m chatgpt_pipeline ingest \
  --exports /absolute/path/to/exports \
  --database runtime/index.sqlite3
.venv/bin/python -m chatgpt_pipeline status --database runtime/index.sqlite3
.venv/bin/python -m chatgpt_pipeline bulk-prepare \
  --database runtime/index.sqlite3 --out runtime/selection-example
```

### claude.ai 来源

同一浏览器扩展（chatgpt-organizer 0.4.0 起）也导出 claude.ai 对话，账号目录与 ChatGPT 并列，上传 commit 格式相同。catalog 顶层带 `"source": "claude"`，包内 `raw` 是 claude.ai 原样的 `chat_messages`（父指针树）和 `current_leaf_message_uuid`；没有 `source` 字段的 catalog 按 ChatGPT 处理，包的来源必须与 catalog 一致。校验另外核对 `content_sha256` 覆盖 `chat_messages`、`raw.uuid` 与会话 ID、URL 必须是 `https://claude.ai/chat/<id>`。

规范化沿用 `current-branch-v1` 的输出结构，后续计划、筛选、成稿、`archive-read` 不区分来源：从叶子沿父指针独立重建当前分支并与包内 `messages` 逐条比对，断链、分叉无指针、截断或未知块类型都标为 blocked。正文取 `text` 块，多块用空行相连；claude.ai 把长粘贴转成无文件名附件，这类 `extracted_content` 并入本人消息正文，有文件名的附件和图片只记引用。thinking、tool_use、tool_result 不进正文，只剩这些块的回复按 `reasoning`／`tool_call` 排除。输入指纹带 `source: claude`，与 ChatGPT 指纹不会相撞。

新账号没有任何已处理批次时，增量计划和封批需要显式 `--new-source`（全部消息视为未处理）；工作区里已有该账号批次时拒绝，改用 `--workspace` 推导基线：

```sh
.venv/bin/python -m chatgpt_pipeline incremental-plan \
  /absolute/path/to/exports/claude-account --new-source \
  --workspace runtime/workbench --vault /absolute/path/to/vault \
  --profile profiles/personal-memory-v1.json --out runtime/claude-example/plan.json
```

已有处理批次后，可用只读增量计划核对新会话和续聊，再决定是否授权新一轮筛选。它校验指定或最新的已发布 commit，与基线逐条比较消息（ID、角色、正文 SHA 都相同才算已处理），统计本人消息条数、字数和语音标记，列出工作区回执与 Library 来源登记，并按现有分块和预占公式估算调用数与费用上限。基线默认取 `--workspace` 中 imports 已登记的密封批次实际排队的消息（各 job `input.json` 里 `primary=true` 的条目）；按日期截断前的消息、只作上下文的消息和批次跳过的会话都不算已处理。显式传 `--baseline-catalog`（须与某个已发布 commit 逐字节一致）时，整份 catalog 视为已处理，输出会标注 `treated_as_processed=whole_catalog`。传 `--vault` 时，Library 证据里消息 ID、角色、正文 SHA 完全一致的本人消息从待处理中扣除并计为 `covered_by_library`；只登记了会话的旧来源仍只作提示。工作区数据库以 `mode=ro` 只读事务读取，存在 `state.sqlite3-journal` 时拒绝运行。不调用模型、不写工作区或笔记库，输出文件必须尚不存在：

```sh
.venv/bin/python -m chatgpt_pipeline incremental-plan \
  /absolute/path/to/exports/account-a \
  --workspace runtime/workbench --vault /absolute/path/to/vault \
  --since 2026-01-01T00:00:00+00:00 \
  --out runtime/catchup-example/plan.json --summary runtime/catchup-example/plan.md
```

成稿目标数要等筛选、复核和编辑合并之后才知道，计划只给出每目标两次调用的预占上限和验证器允许的条目上限，不是报价；实际费用以运行账本为准。

要回原始聊天按本人原话整理时，用只读的 `archive-read` 在已校验 commit 里找会话，不必自己 grep 档案或拼消息。按本人消息正文关键词（大小写不敏感，也匹配标题；多个关键词默认全部命中，`--any` 任一命中）、本人消息日期范围、会话 ID（完整或 8 位以上唯一前缀）和是否含语音筛选；纯日期按 `--tz` 解释，`--until` 含当天。候选列表给出 ID、首末本人消息时间、本人消息数、语音数、标题和截断的命中片段。加 `--conversation` 输出该会话的规范化本人消息，每条带消息 ID、时间和 `text_sha256`；`--context` 另附前一条助手回复的截断上下文（不是本人原话）。默认 JSON，`--format markdown` 输出可读稿：

```sh
.venv/bin/python -m chatgpt_pipeline archive-read /absolute/path/to/exports/account-a \
  --since 2026-01-09 --until 2026-01-10 --tz America/Chicago --voice --keyword 记录
.venv/bin/python -m chatgpt_pipeline archive-read /absolute/path/to/exports/account-a \
  --conversation CONVERSATION_ID --context --format markdown --out runtime/read-example/chat.md
```

现稿已经覆盖某段聊天时，`covered-evidence` 生成可直接交给 `markdown-library cover-source --source` 的 `chatgpt-source-first-covered-v1` JSON。默认取该会话全部有文字的本人消息，`--message` 可显式指定（可含助手消息，但至少一条本人消息，最多 200 条）；`text_sha256` 与管线内部一致，是规范化消息正文 UTF-8 字节的 sha256。`input_source` 记录 commit、catalog、对象路径与哈希及选取方式。正文被 catalog 标为过期或规范化有缺口时拒绝生成（过期可显式 `--allow-stale`）：

```sh
.venv/bin/python -m chatgpt_pipeline covered-evidence /absolute/path/to/exports/account-a \
  --conversation CONVERSATION_ID --decision "现稿已覆盖这段的要点" --out runtime/cover-example/covered.json
```

两个命令都只校验并读取档案：不调用模型、不读写工作区或笔记库；`--out` 只写新文件（0600），已存在即拒绝，写文件时终端只打印计数。每次运行都会完整校验 commit，档案按小时更新时可用 `--commit` 固定同一版本。

也可以直接准备官方导出的 ZIP。适配器读取 `conversations.json` 或 `conversations-N.json`，记录 ZIP、成员、账号、会话和消息指纹，不解压媒体。`account-a` 是示例标识，同一个真实账号应持续使用同一个自定标识：

```sh
.venv/bin/python scripts/memory-import.py prepare \
  --zip /absolute/path/to/ChatGPT-export.zip \
  --out runtime/memory-example \
  --profile profiles/example.json --account-key account-a
```

[示例 profile](profiles/example.json) 是通用合成配置，只含筛选和复核提示；可以复制修改后用于新批次。prepare 离线冻结实际提示与 SHA，不会改写旧批次。可用 `--index runtime/index.sqlite3` 对照已有索引：只跳过同账号、同会话、同正文指纹的材料，不猜测不同账号的关联。附件和未知结构记录为缺口，有文字不表示理解了图片或音频。

### Claude Code 来源

Claude Code 的会话记录（`~/.claude/projects/<项目>/<会话>.jsonl`）不是上传 commit，也一直在追加，所以先用 `claude-code-snapshot` 转成同构的只读快照，再走与 claude.ai 相同的 verify → normalize → `incremental-plan`／`incremental-prepare` → 筛选流程：

```sh
.venv/bin/python -m chatgpt_pipeline claude-code-snapshot \
  --dir /absolute/path/to/.claude/projects/<project> \
  --out-root runtime/claude-code --until 2026-01-31T00:00:00+08:00
.venv/bin/python -m chatgpt_pipeline incremental-plan runtime/claude-code/<account-key> --new-source \
  --workspace runtime/workbench --profile profiles/personal-memory-v1.json --out runtime/claude-code-example/plan.json
```

- 只读项目目录顶层的 `*.jsonl`，子 Agent 记录（子目录）不读；每个文件只读到运行开始时的大小，不完整的最后一行留给下次；`--until` 丢掉之后的记录。`--session` 可只取指定会话（catalog 标 `listing_complete: false`）。
- 本人消息：`origin.kind=human` 的 user 记录和 `humanTurn` 的 `queued_command` 中途插话，排除规则与下面的 `claude-code-messages` 相同（工具结果、任务通知、peer、压缩摘要、技能注入、中断、本地命令、`!` 命令模式的输入输出、Agent 启动的会话），正文里任何位置的 `<system-reminder>` 都去掉。另外把收尾按钮回复、只剩密钥、只有斜杠命令名、只有图片的消息标为排除。`last-prompt`、`queue-operation` 等元数据里的原话副本不读。
- 每个本人回合只带一条助手回复作上下文：下一条本人消息之前最后一条有文字的助手记录，截到 800 字并注明原长；自己开启一轮的任务通知或 peer 消息之后的助手文字不算。一轮要等下一条本人消息出现才算结束，读到末尾还没结束的一轮暂不带回复，所以重做快照只会追加、不会改动已有消息。工具调用、工具结果和思考不进正文。
- 会话身份是记录里的 `sessionId`，消息身份是 `uuid`。resume／fork 复制到新文件的记录保留原 sessionId，只采用文件名等于该 sessionId 的那份；同一 uuid 出现在两个会话自己的文件里时归最早开始的会话。没有本人消息的会话不进 catalog。
- 密钥：`redact.py` 在写快照前把已知供应商格式（Anthropic、OpenAI 风格、OpenRouter、Google API key／OAuth 授权码与令牌、GitHub、GitLab、AWS、Slack、Stripe、HuggingFace、npm、JWT、私钥块、URL 凭据、Bearer）、关键词赋值（password／token／api key 等）和无前缀高熵串替换为 `[REDACTED:<规则>]`，不保留原值或哈希；会话标题同样处理。normalize 再扫一遍，仍有命中、或快照用的规则版本与当前不同，就把整个会话标为 blocked，不会封进批次（重建快照即可）。没有关键词的 32 位纯十六进制密钥无法与摘要区分，不处理。sessionId 来自日志内容，先校验格式再用作快照路径。
- 快照放在本仓库 `runtime/` 下，账号键是项目目录路径的 sha256。每条记录带源文件、行号和行哈希，catalog 记录每个文件读到的字节数和前缀哈希；`claude-code-check-origin <账号目录>` 重新核对这些前缀（原文件只追加，不是 unchanged 就说明被改写或删除）。重跑快照会生成新 commit，内容未变的会话复用原对象。

筛选之后，很多保留条目在当时的会话里已经写进了库。两个命令帮助区分「只登记来源」和「起草新稿」：

```sh
# 只读：每个保留条目对应的本人消息之后，会话里做过哪些库写操作
.venv/bin/python -m chatgpt_pipeline claude-code-library-evidence --batch runtime/batches/<batch> \
  --vault /path/to/vault --out runtime/<dir>/library-evidence.json
# 默认只预览；本人批准后加 --apply
.venv/bin/python -m chatgpt_pipeline claude-code-apply --batch runtime/batches/<batch> --rows 4,7,p1 \
  --vault /path/to/vault --account-root runtime/claude-code/<account-key> [--apply]
```

- `claude-code-library-evidence`：基于下面的库写启发式，按条目列出 `direct`（条目自己的消息之后）和 `following`（之后 `--follow` 条本人消息内，默认 3）的写操作。写操作带上工具结果里打印出的笔记 ID、Vault 路径和是否出错；给 `--vault` 时只读库的状态文件，把 ID／路径对到现有笔记。状态是 `written_direct`／`written_following`／`write_without_note`／`preview_or_failed_only`／`none`，只是线索：同一条消息后常连写多篇，`none` 也不代表库里没有。
- `claude-code-apply`：执行批次 `classify/<行>.json` 里本人批准的行。`a` 行对每篇覆盖它的笔记做 `cover-source`（用计划里记下的笔记哈希守卫，笔记之后被改过就报错、不写）；`b`／`c` 行把审过的 `drafts/` 稿件 `import` 进收件箱，来源 ID 为 `claude-code:<会话>:<首条消息>`，来源记录由 `covered-evidence` 生成；`d` 行跳过。`--rows` 接受行号、`p1` 这样的待复核行，或整类 `a`／`b`／`c`。不带 `--apply` 时什么都不写；带上时逐步回读，并追加 `<批次>/apply-log.jsonl`。稿件含疑似密钥会被拒绝。重复执行时已登记的来源返回 `existing`，不会重复建稿。

### Claude Code 会话中的本人消息（只读）

`claude-code-messages` 只读取一个项目会话目录顶层的 `*.jsonl`（子 Agent 记录在子目录，不读），抽出本人输入：`origin.kind=human` 的 user 记录，以及 `humanTurn` 的中途插话（`queued_command`）。工具结果、任务通知、peer 转述、压缩摘要、技能/宿主注入、中断提示、本地命令输出和 Agent 启动会话的说明都排除，并按原因计数。开头/结尾的 `<system-reminder>` 被剥掉，`<pasted_content>` 区段标出位置、不算本人字数（`own_chars`）。以记录 `uuid` 去重，会话归属取记录里的 `sessionId`；与上一轮收尾按钮标签完全一致的短回复标为 `is_button_reply`。

```sh
.venv/bin/python -m chatgpt_pipeline claude-code-messages \
  --dir /absolute/path/to/.claude/projects/<project> \
  --out runtime/example/claude-code-messages.jsonl \
  --segments runtime/example/claude-code-segments.json \
  --since 2026-01-01 --until 2026-01-31
```

`--since`/`--until` 的日期按 Asia/Shanghai 自然日（`--until` 含当天），也接受 ISO 时间。输出文件必须尚不存在，可选 `--format json`、`--no-context`（不带上一条助手回复末尾 200 字）。不调用模型，不写 Vault 或 workbench，不复制原始会话。

查重辅助（都是启发式，字段名带 `heuristic`）：

- `--library-writes`：每条本人消息加 `library_writes_heuristic`，即从这条消息到下一条本人消息之前，助手的库写调用。先沿 parentUuid 链归属；链在压缩处断开时，按文件顺序归属。识别的调用有四类：Bash 里的 `markdown-library` create/replace/edit/import/organize/move/merge/publish-article/cover-source（含变量、shell 函数和 Python 列表包装，以及之后再运行的这类辅助脚本）；库 MCP 的 create/replace/edit/merge/move/organize；对 Vault 路径的 Edit/Write。默认只预览的子命令，没带 `--apply` 时记为 `applied: false`。命令里的笔记 ID 和 Vault 路径（含 `$V/NN_目录/x.md` 写法）记入 `note_ids`／`vault_paths`；对应的工具结果另记在 `result`（是否出错、打印出的 UUID 和 Vault 相对路径）。子 Agent 记录和直接改文件的脚本看不到，所以“没有写操作”不能证明内容没进库。
- `--dictation`：加确定性的 `dictation_candidate`。去掉粘贴和链接后，本人原话不少于 60 字（不计空白）；不是按钮回复，也不是斜杠命令；含经历/感想特征词或保存意图词。规则常量在 `claude_code.py` 的 `DICTATION_*`。
- `--uncovered-dictation FILE`：另写一个 JSON，列出没有 applied 库写的口述候选，按（会话，上海日期）分组。每条只有 uuid、日期、字数和前 80 字，放私密目录。

## 有限筛选与初稿

准备后先检查 `runtime/memory-example/scope.json`、`gaps.json` 和 `progress.json`。以下命令会发送付费请求；只有在确认所选来源和累计预算后才执行。示例预算为该筛选批次累计 0.10 USD，并非单次调用额度或处理完成保证：

```sh
.venv/bin/python scripts/memory-import.py run \
  --out runtime/memory-example --workers 1 --budget-usd 0.10 --call \
  --key-file /absolute/private/openrouter.env
.venv/bin/python scripts/memory-import.py export --out runtime/memory-example
.venv/bin/python scripts/memory-import.py notes-init \
  --out runtime/memory-example --workspace runtime/workbench-example
```

密钥文件使用 `OPENROUTER_API_KEY=...` 格式，不写入 Git；直接 CLI 模型入口也支持 `OPENROUTER_API_KEY` 环境变量。模型和供应商策略由现有源码定义，实际可用性及价格以供应商为准。

### 增量批次与 Agent 执行

上一轮之后新增的聊天，可以直接按 `incremental-plan` 的结果封一个筛选批次，不另写准备脚本。`incremental-prepare` 只为计划里未处理的消息建任务：切块方式、前文上下文（之前最后一条本人消息和最后一条消息）、筛选配置与源文优先规则都和之前的增量批次一样，库里已登记覆盖的本人消息不会再进批次。它只准备，不调用模型：

```sh
.venv/bin/python -m chatgpt_pipeline incremental-prepare /absolute/path/to/exports/account-a \
  --workspace runtime/workbench --vault /absolute/path/to/vault \
  --profile profiles/personal-memory-v1.json --out runtime/batches/incremental-example
```

封好的批次可以照常用 `bulk-run --call` 交给 HTTP 供应商，也可以交给 Agent 执行。Agent 执行时冻结的请求、提示词和校验器都不变，只是换了执行者：`agent-tasks` 把尚未执行的任务导出成文件，包括每个任务的 system 和 user 原文，以及已完成的保留结果对应的复核任务；Agent 按 system 的要求写出 JSON 回答，再用 `agent-record` 交回。这条命令用和 HTTP 回复相同的 `validate` 检查；不合格的回答不落盘，可以改好再交，已完成的任务不会被覆盖。`--check` 只校验、不保存：

```sh
.venv/bin/python -m chatgpt_pipeline agent-tasks \
  --batch runtime/batches/incremental-example --out runtime/batches/incremental-example/agent-tasks
.venv/bin/python -m chatgpt_pipeline agent-record --batch runtime/batches/incremental-example \
  --job JOB_ID --response answer.json --executor claude-code:MODEL_ID [--check]
```

也可以不经过 Agent 会话，用 `agent-run-cli` 逐个任务调用一次 Claude Code 的 `claude -p`，额度记在订阅上（令牌来自 `claude setup-token`，文件权限必须是 600）。每次调用都是独立的：
- system 和 user 两段原文原样传入，`--system-prompt` 替换掉 Claude Code 自带的提示词；
- 关闭全部工具、MCP 和斜杠命令，不保存会话；
- 进程只拿到临时 HOME、PATH 和令牌，在空的临时目录里运行，读不到项目 CLAUDE.md、用户设置、记忆，也读不到外层会话的 `ANTHROPIC_BASE_URL` 等环境变量。

回答如果包在 ```json 代码块里，会先去掉代码块，再交给同一个 `record` 校验。没通过的回答和失败的调用记在批次的 `cli-runs/` 下，任务保持 prepared，同一轮不重试；重跑命令只会处理还没完成的任务。筛选完成后会按 `bulk-run` 的规则生成复核任务，并在下一轮接着跑。每个任务另存 `agent-cli.json`，记录用量和耗时；其中 CLI 按 API 价格估算的 `total_cost_usd` 只作参考，不计入账本。

```sh
.venv/bin/python -m chatgpt_pipeline agent-run-cli --batch runtime/batches/incremental-example \
  --cli /path/to/claude --token-file /path/to/claude-token [--model claude-opus-5-5] [--workers 3] [--limit N]
```

`--cli` 也可以给 CLI 版本目录（例如桌面端的 `~/.claude/remote/ccd-cli/`），会用其中最新的可执行文件；下载到一半的文件不可执行，不会被选中。实际用的路径记在输出的 `cli_path` 里。

Agent 执行的结果另存 `agent-receipt.json`，记录执行者、请求与回答哈希。它不写 `attempt.json`、`usage.json`，不进入供应商费用账本。`bulk-export` 的 `agent_executed_jobs` 统计这些任务，筛选完成后的 `notes-init` 等后续步骤照旧。如果保留下来的条目已由 Agent 直接整理进库，并各自登记了来源（新笔记用 `import --source-id`，已有笔记用 `cover-source`），就用 `notes-init --register-only` 只登记批次，不把候选放进工作台待办。这样之后的增量计划会把这批排队过的消息算作已处理。

notes-init 只准备候选，不生成或导入笔记。打开只读模式网页，先查看材料：

```sh
.venv/bin/python -m chatgpt_pipeline workbench-serve \
  --workspace runtime/workbench-example --port 8766 --no-resume
```

浏览器访问 `http://127.0.0.1:8766`。需要生成时，结束当前实例，使用同一工作区显式增加 `--call --key-file /absolute/private/openrouter.env` 后启动。不要同时运行两个实例。生成阶段与独立复核最多两次调用；新笔记工作区使用源码中独立的累计预算上限，筛选与笔记账本分别保留。

新任务使用 [markdown-content-v1](docs/content-flow.md)。复核异常保留完整可读初稿并显示待复核状态；空、截断和供应商错误不会当作完成。模型调用先记账，未知结果保留费用预留；重启不清零，不自动重发没有回复的请求。已有回复优先离线恢复，不能通过换目录或任务身份绕开账本。

## 明确入库

先用 `obsidian-workflow` 初始化自己的空笔记库，再在网页启动命令中增加 `--vault /absolute/path/to/your-vault`。库工具的安装、初始化与编辑方式见其 [README](https://github.com/TraceOnSnow/obsidian-workflow)。点击导入才会写入；待复核稿还需明确确认。来源身份去重让重复入库复用已有笔记，保留之后的用户编辑；不会把来源档案一起搬入笔记库。

网站可选接入 [homepage](https://github.com/TraceOnSnow/homepage)。本项目不要求该仓库，也不负责网站部署或自动发表私人正文。私人稿和发表稿分别维护。

## 验证与部署边界

```sh
PYTHONPATH=src:../obsidian-workflow/src \
  .venv/bin/python -m unittest discover -s tests -v
node --check src/chatgpt_pipeline/web/app.js
```

测试使用临时来源、工作区和模拟模型回复；部分 HTTP 测试需要允许绑定本机回环端口。

仓库包含内容处理程序及可选的部署辅助脚本。CLI 中的作者默认路径、生产启动器中的固定服务名及路径检查，是原部署示例；使用前显式指定自己的来源、输出、Vault 和密钥路径。`scripts/workbench.py start/stop` 会检查同名用户服务，首次使用优先采用上面的模块入口，不照搬生产服务配置。工作区和备份包含私人正文、模型输入及回复，应自行保护，不能提交到公开仓库。

## 本地配置与协作

代码直接在此仓库开发，通过标准 `git add`、`git commit`、`git push` 协作。真实数据、运行目录、凭据及本地部署说明由 `.gitignore` 排除；共享Skill可按需读取同目录的私有 `LOCAL.md`。个人资料不写入共享示例或默认配置。
