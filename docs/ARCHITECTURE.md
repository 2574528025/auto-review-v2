# 架构设计与防坑机制（ARCHITECTURE）

本文档面向想二次开发、审查代码安全性或理解设计取舍的开发者。

## 1. 模块边界

| 文件 | 职责 | 不该由它做的事 |
|---|---|---|
| `scripts/panel.py` | 并发调度：席位解析、鉴权与网络请求（双超时硬预算）、并发限流与心跳、自审等待与收编、截断/回退检测、原子增量 summary 与断点续跑、通用任务扇出 | 不修改业务代码、不做议题合并与票决 |
| `scripts/jury.py` | 确定性规则：覆盖审计、合并文件生成、票决解析与放行判定、单批/分批 prompt 构建与代码窗口抽取、四要素完整性校验、拍板指令校验 | 不主动发网络请求、不直接改业务源码 |
| `scripts/shard.py` | 超大项目分片构建（FFD 装箱、大文件重叠切分）与三阶段（findings/votes/delib）分片结果汇总桥接、缺片与漏票完整性门禁 | 不直接发 HTTP 请求（复用 `panel.py`）、不放宽票决放行规则 |
| `SKILL.md` | 给主调度（会话内大模型）看的 SOP：何时停、何时叫人、独立性纪律、修改前备份与验证义务 | 不把安全关键判定交给自然语言自觉 |

设计原则：**能用脚本确定性判定的，绝不让 LLM “看着办”**（比如全票放行、编号覆盖、哈希复用、退出码）。LLM 只负责它需要判断力的部分（审查代码、去重归纳、改代码、写大白话解释）。

## 2. 配置解析与密钥保护

`panel.py` 的配置优先级（高 → 低）：
1. 命令行显式参数与 `--config-file <json>`；
2. 环境变量 `ARV2_<SEAT>_<FIELD>`（如 `ARV2_MODEL_A_API_KEY`）；
3. 用户配置文件 `~/.auto-review-v2/config.json`（或环境变量 `ARV2_USER_CONFIG` 指定路径）；
4. 技能自带 `config.json`（只有默认结构，不含密钥和回环地址）。

细节：
- `--setup-seat` 只写用户目录配置，**绝不回写技能目录内的 `config.json`**，避免把 Key 打包进 zip 或推上公开仓库。
- `api_key_env` 与 `api_key` 都支持；终端打印与 `summary.json` 错误摘要里会对长串凭证做打码。
- HTTP 客户端只用标准库 `urllib.request`，无 `requests` 依赖。`base_url` 支持多种常见写法并自动归一化到 `chat/completions`。
- 失败自动重试：对 `429` / `5xx` 有限次数退避重试；对 `400` 且报错指向 `max_tokens` 超限 / `max_completion_tokens` / `temperature` 不支持时，自动调整参数重试，并把调整记录写入结果的 `param_adjustments`。

## 3. 模型身份与防“假三审”

- **`self` 席位**：代表当前会话主模型，不绑定特定厂商。脚本通过 `--self-model-claim` 或环境变量（如 `CODEBUDDY_CURRENT_MODEL_ID`）记录真实模型 ID 到 `summary.json`；缺失时如实标 `unknown`，绝不硬编码成某个模型名。
- **外审 API 席位**：默认启用“模型族名一致性”检查。比如请求 `deepseek-v4.1-flash` 却返回 `spark-x2.6`（某些网关的静默兜底行为）会判 `status=fallback`。
  - 同族带日期后缀/大小写差异不会误杀；
  - Azure 部署名、企业自定义别名可通过 `accept_returned: ["别名1", "别名2"]` 白名单放行，或用 `strict_model_match: true` 要求完全一致。
- **复用哈希**：`--retry-failed` 比较 `prompt_sha256` 与 `system_sha256`，不一致的旧 `ok` 结果也重跑。自审文件复用前还会核对文件本身哈希。

## 4. 截断、旧文件与 `_stale/` 隔离

LLM 审查输出常见的脏状态有三类，处理方式如下：
1. `finish_reason=length`：即使 content 非空，也判 `truncated`，把现有文本写到 `<seat>.partial.md`，结果状态置非 `ok`（原因写明调大 `max_tokens_cap` 后 `--retry-failed`）。
2. 空回复：推理模型把 token 全花在 reasoning 上导致正文为空，判失败并提示拉满 `max_tokens`。
3. 同目录重跑残留旧文件：某席本次运行失败/不可用时，如果 `<out_dir>/<seat>.md` 已存在且不是本次成功产出的，自动移入 `<out_dir>/_stale/`，防止后续 `jury.py` 或主模型 `Read` 误把上一轮的好结果当本轮结果。
4. `jury.py merge` 侧二次防御：读取 `<review-dir>/summary.json`，只把 `status == "ok"` 且**文件 sha256 与 summary 记录一致**的席位文本纳入合并与覆盖审计，发现不一致直接拒绝静默采信。

## 5. 合并覆盖审计（Coverage Audit）

原始发现编号前缀默认按默认席位顺序取 `self → A`、`model-a → B`、`model-b → C`；若用户通过 `--seats` 或 `ARV2_SEATS` 自定义席位，则按顺序分配 `A, B, C...`，冲突时自动避让，并在 `items.json` 的 `prefix_map` 中写明映射关系（同一轮 `merge` 内前缀固定，跨轮不会漂移）。

覆盖判定口径：
- 只认 `对应原始发现[ \t]*[:：][ \t]*(...)` 这一行里的 uid，避免代码正文里出现 `A01` 被误判为“已交代”；
- 未覆盖 uid 必须在 `--allow-unmatched` 文件里以 `A03: 具体理由`（或 `- A03: 理由`）形式交代，空泛短词不计入有效理由。

## 6. 票决与自动放行条件

解析时兼容常见 Markdown 加粗写法，严格限定枚举值：
- `存在` ∈ {`是`, `否`, `存疑`}
- `可行` ∈ {`是`, `需调整`, `不可行`, `不适用`}

判定链：
1. 三席（或由 `--expected-seats` 指定的席位数）全部有效产出；
2. 每个议题每席恰好一条合法票；同一席对同一议题投出不同票记为冲突票，该议题不放行；
3. 以上全部满足才置 `safe_to_modify = true`；
4. 单条议题只有在 `safe_to_modify == true` 且三票同时满足 `存在:是` 且 `可行:是` 时才进入 `approved_ids`。

## 7. 防回退（Anti-Revert）与人工拍板闭环

在端到端自检中曾发现一个真实高危问题：
> 放行阶段刚把 `os.system` 改成安全的 `subprocess.run([...])`，第三阶段模型看的是**修改前的旧代码**，于是建议在未放行项修复中“删掉不再使用的 `import subprocess`”或把代码块整体替换回 `os.system`。

根治办法写进了协议本身：
- `build-delib-prompt --current-source` 必传最新代码，prompt 中明确标注“原始行号仅用于追溯 M 编号来源，当前代码以本文件为准”；
- `unapproved-pack.md` 头部自动生成“已放行清单与禁止回退约束”，明确禁止在新建议中撤销已放行改动；
- `final-report` 除检查四要素完整性外，还检查 `approved` 非空时 `safe_to_modify` 必须为 `true`，否则返回退出码 `2`。

`record-decisions` 的防笔误规则：
- 从文本中扫描 `M\d+` 及其后的动作短语（支持分号、逗号、换行分隔）；
- 动作必须命中明确语义（改 / 按某席方案改 / 不改 / 保留等），含糊词直接报错；
- 编号必须在 `jury-result.json` 的议题集合内，否则返回 `1` 且不写输出文件；
- 输出 `decisions.json` 供 `final-report --decisions` 嵌入最终报告，也可单独生成执行单。

## 8. 防卡死机制（v1.1.0）：为什么旧版会卡几十分钟、新版不会

旧版卡死的根因不是单一 bug，而是五个因素叠加：
1. 非流式 `resp.read()` 配 `timeout=600` 只限制单次 socket 空闲——服务器每隔几十秒滴几个字节（慢响应/假活）就能合法挂 10 分钟以上；
2. 网络/429/5xx 重试 2 次（最多 3 次尝试）再叠参数修正重发，单席最坏可卡 30–80 分钟；
3. 运行期零输出，`summary.json` 只在全部结束后写一次——Ctrl-C 后已完成分片没有 summary 记录，`merge` 因缺 summary 或 sha256 不符拒收，`--retry-failed` 也复用不了；
4. `--tasks-json` 按任务数无上限开线程，几十个并发同时打爆服务商限流形成 429 重试风暴；
5. SOP 让“每个模块分片分别走完整模式 A”，拆 N 片要跑 3N 场三审加 N 次合并改码，阶段 3 还把新旧两份全文一起塞进 prompt。

对应的代码级根治：

- **双超时 + 硬截止墙钟预算**：`timeout_sec`（默认 180s）限制单次 socket 空闲；`task_deadline_sec`（默认 360s，`--hard-timeout-sec` 覆盖）限制**单个任务含所有重试与退避的总墙钟时间**，显式传入的预算不再被强制抬高到 `seat_timeout+10`。响应体通过 `_read_body_with_deadline` 用 `read1(65536)` 分块读取，每块前后检查截止时间并动态收紧 socket `settimeout`，慢滴字节在预算到期时立即抛 `TimeoutError` 中止。
- **收敛重试**：默认 `max_net_retries=1`（429/5xx/网络异常最多 2 次尝试）、`max_total_attempts=4`、400 参数修正最多 2 次；每次重试前检查剩余预算，退避 sleep 用 `min(backoff, remaining)` 截断。预算耗尽立即返回 `status="error"` 并写明“硬截止/预算”原因。
- **真并发限流与准确心跳**：线程池 `max_workers = min(max_concurrency, len(submit_specs))`（默认 6）；工作函数内部记录 `running_started`（带锁字典），心跳展示的是**正在线程里执行的任务数**与已跑秒数，而不是把队列里未开跑的任务也算作“进行中”。
- **增量原子落盘与 Ctrl-C 保进度**：`_atomic_write_json` 先写 `summary.json.tmp.<pid>` 再 `os.replace`；初始先落盘 `--resume` 复用的即时结果，之后每完成一单立刻重写 `summary.json`。捕获 `KeyboardInterrupt` 后 `pool.shutdown(wait=False, cancel_futures=True)` 取消排队任务并返回退出码 `130`（注意：已发出的在途 HTTP 请求随其硬截止到期结束，但主进程不再无限期等待）。复用结果不覆写已有 `.md`（`_store_result_files` 守卫）。
- **断点续跑哈希契约**：`--resume`（tasks 模式下 `--retry-failed` 等价）按任务 label 匹配旧 `summary.json` 中 `status=="ok"` 且 `prompt_sha256`、`system_prompt_sha256`、`file_sha256` 全部一致的结果；任一材料或提示词变化只重跑受影响的分片。

## 9. 大项目分片与三阶段桥接的安全不变量

分片模式最容易破坏的是“三席覆盖审计 + 全票放行”的安全前提，本设计的硬约束是：

1. **单一事实来源的拼装**：`shard.py collect` 汇总 API 席结果时，只认 `<api-results-dir>/summary.json` 里 `status == "ok"` 且 `file_sha256` 匹配的 `<label>.md`，**绝不采信目录里孤立的 `.md` 或 `.partial.md`**（防止旧文件/截断文件混入）。
2. **全席全批次齐才 `ok`**：某席只要有任一分片/批次缺失或非 ok，写出的 `<seat>.md` 状态即标 `partial`、`summary.json` 对应 `status="partial"`，`collect` 退出码为 `3`。这样下游 `jury.py merge`、`tally-jury`、`final-report` 原有的“非 ok 拒绝”逻辑**无需任何特判就自动拦截**，不会出现“少审了两个模块却全票放行”。
   - `votes` 额外检查所有 `item_ids_all` 是否都有合法票行；同编号出现不同立场票时保留全部冲突行让 `jury.parse_votes` 判冲突不放行，而不是悄悄吞掉其中一票。
   - `delib` 按 `item_ids_all` 顺序重排 `### [Mxx]` 块并检查缺失编号；`final-report` 的四要素完整性与 `safe_to_modify` 检查作为最后一道闸。
3. **紧凑格式与行号可还原**：分片代码采用 `### 文件：<relpath>` 头 + `<lineno> | <代码>` 行格式，避免每行重复长路径前缀；FFD（首次适应递减）装箱减少半空桶（实测 32 文件 13.6 万字符从 24 片降到 12 片）。`jury.parse_source_index` 能解析该格式并还原为 `路径:行号 | 代码`。
4. **分批上下文窗口的安全方向是“收紧”**：`select_source_context` 按议题里 `文件:行号` 抽取 ±25（投票）/±30（重审）行窗口，并明示“若证据不在窗口内请投存疑/写清缺证”。因为投票里 `存疑` **永不自动放行**，上下文抽窄只会导致更多议题转人工（false negative for auto-approve），绝不会把不该放行的议题误判放行（no false positive）。每批 delib prompt 固定嵌入 pack 顶部的「禁止回退清单」，代码只取当前代码窗口，不叠原始旧代码全文。

## 10. 已知边界（不藏着）

- **上下文窗口大小由宿主模型/服务商决定**：常规 A 模式默认全文发送不裁剪（超窗口会返回 context length 错误并如实判失败，不偷偷截断冒充成功）；分片 A-分片与分批投票/重审用字符预算与相关行窗口控制输入体积，代价是跨文件远处关联在分片内不可见——因此分片 prompt 提供 `## 存疑` 区让模型写跨文件疑点，且证据不足时投票转 `存疑` 走人工拍板。
- **并发上限不是万能药**：`--max-concurrency`（默认 6）降低 429 概率，但服务商 TPM/RPM 限额极低时仍需手动降到 2–3；单任务硬预算到期会牺牲该分片本次尝试，靠 `--resume` 在空闲时段补齐。
- **ThreadPoolExecutor 在途请求无法强制杀线程**：Python 标准库线程不可被安全强杀，Ctrl-C 后我们取消排队任务并不等待在途任务（exit 130），在途 HTTP 连接受硬截止和 socket 超时约束会自行到期关闭。
- **自审独立性依赖主模型遵守 SOP**：`SKILL.md` 明确规定自审落盘前禁看外审结果，脚本保证字节级收编并记录哈希，但主模型若在写自审前主动 Read 外审文件属于行为层违规，使用者可在日志中核查文件时间戳。
