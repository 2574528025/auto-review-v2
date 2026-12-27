# 架构设计与防坑机制（ARCHITECTURE）

本文档面向想二次开发、审查代码安全性或理解设计取舍的开发者。

## 1. 模块边界

| 文件 | 职责 | 不该由它做的事 |
|---|---|---|
| `scripts/panel.py` | 并发调度：席位解析、鉴权与网络请求、自审等待与收编、截断/回退检测、补跑复用、通用任务扇出 | 不修改业务代码、不做议题合并与票决 |
| `scripts/jury.py` | 确定性规则：覆盖审计、合并文件生成、票决解析与放行判定、prompt 构建、四要素完整性校验、拍板指令校验 | 不主动发网络请求、不直接改业务源码 |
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

## 8. 已知边界（不藏着）

- **上下文窗口大小由宿主客户端决定**：`panel.py` 拉满的是输出 `max_tokens` 预算，输入默认全文发送不裁剪；如果输入超出模型上下文窗口，服务商接口会返回 context length 错误，脚本如实判失败，不会偷偷截断原文冒充成功。
- **进程内并行 ≠ 无限并发**：API 并发线程池规模与服务商限流（RPM/TPM）有关；触发 `429` 会自动退避重试，失败席可稍后用 `--retry-failed` 补跑。
- **自审独立性依赖主模型遵守 SOP**：`SKILL.md` 明确规定自审落盘前禁看外审结果，脚本保证字节级收编并记录哈希，但主模型若在写自审前主动 Read 外审文件属于行为层违规，使用者可在日志中核查文件时间戳。
