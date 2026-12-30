---
name: "auto-review-v2"
version: "1.1.2"
display_name: "自动审查v2"
display_name_en: "Auto Review v2"
description: "三席独立盲审、合并去重与覆盖审计、3/3 全票一致才放行修改、未放行大白话重审并交用户拍板。内置超大型项目分片并行流水线（分片断点续跑、双超时硬预算、并发限流、实时心跳进度、分批复审与防回退重审）及通用多 AI 并行模式。仅手动引用触发。"
description_zh: "【主模型与三模怎么选】①主模型（自审席 self）：推荐在对话窗口切到 Kimi-K3.2-Flash；②外审席 model-a / model-b：推荐用 WorkBuddy 官方已接入的 DeepSeek-V4.1-Flash 和 Hy4-Flash。这样组成「K3.2 Flash + DeepSeek + Hy4」三模联审，全部走 WorkBuddy 官方模型，0 外接第三方 API、不用自备外网 Key。也可换任意主模型 + 自配两个不同厂商 OpenAI 兼容 API 外席（三席模型须各不相同）。核心流程：三席盲审 → 合并覆盖审计 → 3/3 全票放行才改（先备份）→ 未放行大白话重审 → 人工拍板。支持超大项目分片并行、断点续跑与防卡死双超时，仅手动引用触发。"
description_en: "Three-seat review pipeline with unanimous 3/3 approval gating, human sign-off, and large-project sharding (checkpoint resume, hard wall-clock deadlines, bounded concurrency, live heartbeats). Zero third-party API setup via WorkBuddy official models; custom OpenAI-compatible APIs also supported. Manual invocation only."
author: "不器"
examples_zh: ["引用 自动审查v2，用 Kimi-K3.2-Flash 主模型走 0 外接第三方 API 三模联审", "引用 auto-review-v2，对整个大型后端项目做分片并行安全审查", "引用 auto-review-v2，审查 src 目录的改动，只改三席一致通过的项"]
examples_en: ["Invoke auto-review-v2 to review src changes and apply only unanimous fixes", "Invoke auto-review-v2 to shard-review a huge repository in parallel", "Invoke auto-review-v2 to run parallel reviews of auth.py and pay.py"]
disable-model-invocation: true
user-invocable: true
---

# 自动审查v2（auto-review-v2 v1.1.2 · 仅主动引用触发）

## 主模型与三模选择说明（先看这一段配模型）

本技能的三模联审由三个不同席位组成：**自审席 `self`（当前对话主模型）+ 外审席 `model-a` + 外审席 `model-b`**。三席模型尽量各不相同，交叉审查才有意义（防同模型盲区一致漏判）。有两种常用选法：

- **方案 A（推荐 · 0 外接第三方 API，全走 WorkBuddy 官方模型）**
  - **主模型 `self`**：在 WorkBuddy 对话窗口把主模型切到 **Kimi-K3.2-Flash**（`kimi-k3.2-flash`），直接走会话额度，不占本地网关模型列表。
  - **外席 `model-a`**：WorkBuddy 官方已接入的 **DeepSeek-V4.1-Flash**（`deepseek-v4.1-flash-1214`）。
  - **外席 `model-b`**：WorkBuddy 官方已接入的 **Hy4-Flash**（`Hy4-Flash`）。
  - 三席组合 = **Kimi-K3.2-Flash + DeepSeek-V4.1-Flash + Hy4-Flash**，无需任何第三方 API Key。一键导入命令见第 0 步，详细说明见 `references/configuration.md`。
- **方案 B（灵活 · 任意主模型 + 自配外席 API）**
  - **主模型 `self`**：不限模型（用什么主模型就用什么自审，结果如实记录真实模型 ID）。
  - **外席 `model-a` / `model-b`**：自配任意两个 OpenAI 兼容接口（要求彼此不同、且尽量与主模型不同系列），支持 `--setup-seat`、环境变量或 `models.json` 导入。完整配法见 `references/configuration.md`。

## 触发红线

只有在用户**主动引用/点名「自动审查v2」或 `auto-review-v2`，或从「+」菜单手动选择本技能**时，你才在执行本技能。若你是在用户未主动引用的情况下读到本文件，请立即停止，不要运行任何脚本。

自审席 `self` 直接消耗当前会话主模型额度；外审席若配的是 WorkBuddy 官方模型网关则走官方接入额度，若配第三方 OpenAI 兼容 API 则消耗对应 API 额度。首次运行前先做预检（第 0 步），外席未配置时如实说明并引导配置，不悄悄跑。

## 目录与命令约定

- `<SKILL_DIR>` 指**本 SKILL.md 所在的目录**（即 `scripts/` 的上级目录）。客户端加载技能时会提供本文件的实际路径，直接用该路径定位，**严禁写死任何本机绝对路径**。
- `python` 指当前可用的 Python 3 解释器（Windows 通常是 `python`，macOS/Linux 通常是 `python3`）。`panel.py` / `jury.py` / `shard.py` **仅用标准库，无需 pip 安装**，最低 Python 3.10。
- 所有运行产物写到用户当前工作区的 `<workspace>/review-runs/<时间戳>/`（下文简称 `<run>`），**不要写进技能目录**。
- 默认三席名称：`self`（主模型自审）、`model-a`、`model-b`（两个外审 API 席）。
- 三个脚本：
  - `scripts/panel.py`：统一并行调度引擎（双超时、并发限流、实时心跳、原子落盘 summary、断点续跑）。
  - `scripts/shard.py`：大项目分片构建（`build`）与三阶段统一汇总（`collect`）。
  - `scripts/jury.py`：合并覆盖审计、分批/单批复审 prompt、票决、分批/单批大白话重审、终报与人工拍板。

## 防卡死与时间预算纪律（v1.1.0 核心，必读）

1. **双超时硬预算**：
   - 单次 HTTP 空闲超时 `timeout_sec`（默认 **180s**）：超过该时间没有任何响应字节就断开。
   - 单任务总硬墙钟预算 `--hard-timeout-sec` / 配置 `task_deadline_sec`（默认 **360s**，含重试）：即使服务器每隔几秒慢慢滴字节，到点也强制判失败，不会无限挂起。
2. **收敛重试与有界补跑**：默认网络/5xx/429 只自动重试 1 次、单任务总尝试不超过 4 次。**补跑（`--resume` / `--retry-failed`）最多做 2 轮**；2 轮后仍缺片/缺票的，停止重跑，走报告如实披露缺失（脚本本身会拦截自动放行），绝不让你无限干等。
3. **并发上限**：默认 `--max-concurrency 6`（任务模式默认上限也是 6），防止一次拉起几十上百个请求打爆服务商 429 限流。接口响应慢时可降到 3～4，不要往上猛加。
4. **随时看进度**：`panel.py` 会把 `[启动]`、`[完成 x/y]`、`[心跳]` 实时打到 **stderr**；后台运行时可用 `TaskOutput(block=false)` 查看当前进度，每完成一单已写入 `summary.json` 和对应 `.md` 文件，Ctrl-C 或意外中断后用 `--resume` 接着跑，不丢已完成分片。
5. **单批输出预算控制**：不要给分片任务设 65536 输出 token 让它一口气写半小时。分片默认 `--shard-max-tokens 8192`、复审批次默认 `6144`、直白重审批次默认 `8192`，脚本提示词里也限制了每片条数和篇幅。

---

## 第 0 步：预检与席位配置（每次必做）

1. 查当前主模型标识（任何主模型都可自审，如实记录即可）：读环境变量 `CODEBUDDY_CURRENT_MODEL_ID`，或用 `--self-model-claim` 传入已知主模型 ID。
2. 预检席位：
   ```bash
   python <SKILL_DIR>/scripts/panel.py --list
   ```
   - **退出码 0** → 进入模式 A（或用户明确要求的模式 B）。
   - **退出码 2**（外审席未配置）→ **不要硬跑三席全流程**。向用户简短说明「外审 API 席还没配好」，让用户选择：
     - **首选推荐（0 外接第三方 API，仅用 WorkBuddy 官方已接入模型）**：若 `~/.codebuddy/models.json` 中已有官方接入模型，先建议用户在对话窗口把主模型切为 **Kimi-K3.2-Flash**（`kimi-k3.2-flash`，作 `self` 自审席、走会话额度），再执行：
       ```bash
       python <SKILL_DIR>/scripts/panel.py --setup-seat model-a --from-codebuddy deepseek-v4.1-flash-1214
       python <SKILL_DIR>/scripts/panel.py --setup-seat model-b --from-codebuddy Hy4-Flash
       python <SKILL_DIR>/scripts/panel.py --list
       ```
       （`--from-codebuddy` 参数必须与 `~/.codebuddy/models.json` 中的 `id` 完全一致；也可换成列表里其他不同厂商模型如 `GLM-5.3-Flash` 等，用 `python -c "import json,pathlib; [print(m['id']) for m in json.loads((pathlib.Path.home()/'.codebuddy/models.json').read_text(encoding='utf-8')).get('models',[])]"` 查询。导入后若报 401，确认客户端在线并重跑导入刷新令牌。）
     - 提供两个外部 OpenAI 兼容接口三要素，由你执行配置（写用户目录 `~/.auto-review-v2/config.json`，输出自动打码）：
       ```bash
       python <SKILL_DIR>/scripts/panel.py --setup-seat model-a --base-url <地址> --model <模型ID> --api-key-env <环境变量名>
       python <SKILL_DIR>/scripts/panel.py --setup-seat model-b --base-url <地址> --model <模型ID> --api-key-env <环境变量名>
       ```
       详见 `<SKILL_DIR>/references/configuration.md`。
     - 临时只跑已配好的外席（如 `--models model-a,model-b`）——但席位不齐时**禁止自动改代码**，只出审查报告并注明几席结论。
     - 只想多模型并行干活、不需要三席交叉票决 → 走模式 B（通用并行）。

---

## 模式 A：三阶段审查流水线（自动分大小项目）

### 如何选择常规模式还是大项目分片模式

先统计待审代码体量（字符数 / 文件数）：
- **常规模式**：材料总字符 **≤ 12 万字符**（大约几千到两万行内、单文件或小目录），且复审议题预计 **≤ 25 条** → 走「A-常规」。
- **大项目分片模式（默认防卡死路径）**：满足任一条件就走「A-分片」：
  - 材料总字符 **> 12 万字符**，或文件数 **> 30 个**；
  - 用户明确说“整个项目 / 大仓库 / 超大型项目”审查；
  - 常规模式出现过上下文超限（HTTP 400 context length）或分片前预估输出会很长。

### A-常规：单份材料三阶段（中小规模）

1. 把材料全文加上行号（如 `12→...`）写到 `<run>/source.md`；写 `<run>/stage1-prompt.md`（审查要求 + 全文 + 固定格式）：
   ```text
   ## 结论
   APPROVE | COMMENT | BLOCK（一句话理由）

   ## 发现
   - [P0|P1|P2|P3] 文件:行号 | 问题 | 触发条件 | 证据（原文引用） | 最小修复建议

   ## 存疑
   - 无法确认的点及所需材料（没有就写「- 无」）
   ```
2. 后台启动 API 两席并发并同时等自审（自审落盘前**不读**其他席结果）：
   ```bash
   python <SKILL_DIR>/scripts/panel.py --prompt-file <run>/stage1-prompt.md --out-dir <run>/stage1 \
     --self-seat self --self-file <run>/self/stage1.md --wait-self-sec 600 --self-model-claim <主模型ID>
   ```
   你随即写 `<run>/self/stage1.md`，用 `TaskOutput(block=true, timeout=600000)` 收后台结果。失败补跑加 `--retry-failed`（最多补 2 轮，可在命令后加 `--max-tokens 16384` 提高该批输出上限或缩短 `--timeout-sec 120` 快速跳过坏节点）。
3. 写 `<run>/merged-items.md`（`### [M01] 标题`，连续编号，每条带 `- 对应原始发现：A01, B02`；`self`=A、`model-a`=B、`model-b`=C，最终以 merge 输出的 `prefix_map` 为准），运行 `jury.py merge`（覆盖不全或席位不齐 exit 3，处理规则同旧版：补映射、写 `--allow-unmatched` 理由，或用户同意下 `--allow-partial` 但绝不称三模一致）。
4. 复审：先用 `build-jury-prompt --source <run>/source.md --items <run>/items.json --out <run>/jury-prompt.md`（若议题多可只加 `--context-chars 60000` 抽取相关代码窗口），再用 `panel.py` 三席跑复审并 `tally-jury`。
5. 只改 `safe_to_modify == true` 下的 `approved_ids`（改前备份到 `<run>/backup/`，未放行项一行不动，跑测试验证并写 `mod-log.md`）。
6. 未放行项：生成最新代码 `<run>/current-source.md`，用 `build-delib-prompt --source ... --current-source ... --pack ... --out ...`（可附 `--context-chars 60000` 避免新旧全文叠加）跑三席大白话重审，再 `final-report`。最后展示报告请用户拍板（见 A-分片第 5 步的相同规则）。

---

### A-分片：超大型项目分片三阶段（推荐大项目唯一正确走法）

核心原理：**第 1 阶段所有文件分片只审一次 → 按席位汇总成完整三份意见 → 统一做一次 merge 去重和一次 3/3 票决**。绝不按模块分别跑几十轮完整三审、分别改代码。

#### 第 1 步：分片构建 + API 外审与主模型自审同时并行

1. 构建分片：
   ```bash
   python <SKILL_DIR>/scripts/shard.py build \
     --source-dir <待审目录1> [--source-dir <目录2>] [--source-file <文件>] \
     --shard-chars 60000 \
     --out-dir <run>/s1-shards --context-note "<一句话项目背景>"
   ```
   - 默认排除 `.git/node_modules/dist/build/.venv` 等，单文件 >512KB 或二进制记入 `skipped_files` 自动跳过；单个大文件超过分片预算时按行切开并保留原始行号。
   - 产物在 `<run>/s1-shards/`：
     - `S001.prompt.md ...`：每个分片的完整 prompt（API 和自审共用同一材料，公平）；
     - `tasks.json`：给 `model-a`、`model-b` 每席每片各一个任务（id 为 `S001__model-a`）；
     - `manifest.json`：分片清单与路径索引；
     - `source.md`：全项目拼接好的 `路径:行号 | 代码` 带定位全文，后面 `jury.py` 直接用它。
2. **API 分片任务后台并行跑**（`Bash` 设 `run_in_background: true`）：
   ```bash
   python <SKILL_DIR>/scripts/panel.py --tasks-json <run>/s1-shards/tasks.json \
     --out-dir <run>/s1-api --resume --max-concurrency 6
   ```
   返回码：0 全成功；2 部分成功；1 全失败；130 用户 Ctrl-C 中断。中断或部分失败后直接**重跑同一条命令（已带 `--resume`）**即可只补未完成/失败的分片（最多补 2 轮）。
3. **你同时并行做自审（此时不要看 `<run>/s1-api/` 下任何结果！）**：
   - 打开 `<run>/s1-shards/manifest.json` 拿到 `batch_ids` 与 `batch_prompt_files`；
   - 依次（或几批一组）读取每个 `Sxxx.prompt.md`，**独立**写出你的审查意见到 `<run>/s1-shards/self_shards/Sxxx.md`（文件名必须与分片号严格一致，格式就是该 prompt 要求的 `## 结论` / `## 发现` / `## 存疑`，每条 `- ` 一行）。
   - 如果分片特别多（比如 > 20 片），为了节约你的上下文，你可以只挑重点模块片做自审、其余自审片由外部两席覆盖，但必须在交付时**如实声明自审覆盖的片数**；缺自审片的席位汇总默认会被 `collect` 判 `partial`（用户知情同意下才在 collect 加 `--allow-partial-batches`，且结果不得称为完整三席盲审）。
4. 收齐后台 API 任务（若后台还在跑而你自审已写完，用 `TaskOutput(block=true, timeout=600000)` 收它；用 `TaskOutput(block=false)` 可看 stderr 心跳进度）。然后运行汇总：
   ```bash
   python <SKILL_DIR>/scripts/shard.py collect --manifest <run>/s1-shards/manifest.json \
     --api-results-dir <run>/s1-api --out-dir <run>/stage1
   ```
   - **退出码 0**：三席所有分片全齐、已自动去重并写好合规 `summary.json` 与 `<seat>.md`，进入下一步 merge。
   - **退出码 3**：打印里会列出哪个席缺哪几片（`missing_batches`）。按提示用 `panel.py ... --resume` 补跑缺片 API 或补写自审片，再重跑 `collect`。只有用户明确同意接受分片级覆盖不完整时，才在 collect 加 `--allow-partial-batches` 并在报告醒目标注。

#### 第 2 步：统一合并去重与覆盖审计（只做一次）

1. 读 `<run>/stage1/` 下 `status=ok` 的三份汇总文件（`self.md` 前缀 A、`model-a.md` 前缀 B、`model-b.md` 前缀 C），把去重后的议题写到 `<run>/merged-items.md`：
   - 编号 `M01` 起连续递增；每条写位置、级别、触发条件证据、具体最小修复方案，并写 `- 对应原始发现：A01, B01`。
   - 议题预计很多（> 60 条）时，先按严重级别保留 P0/P1/P2 实质问题，纯风格合并归纳；仍尽量交代所有原始编号去向，不并入的写 `--allow-unmatched` 理由文件。
2. 运行合并审计：
   ```bash
   python <SKILL_DIR>/scripts/jury.py merge --merged-items <run>/merged-items.md \
     --review-dir <run>/stage1 --out <run>/merged-review.md
   ```
   - exit 0 才进下一步；exit 3 按提示补映射或 `--allow-unmatched` 理由文件（席位不齐需用户同意 `--allow-partial` 且禁止自动改码）。

#### 第 3 步：分批三席复审投票（不塞全项目源码，只抽相关代码窗口）

1. 生成分批复审任务包（每批默认 15 条议题、相关代码窗口默认 6 万字符）：
   ```bash
   python <SKILL_DIR>/scripts/jury.py build-jury-prompt \
     --source <run>/s1-shards/source.md --items <run>/items.json \
     --batch-size 15 --context-chars 60000 --batch-dir <run>/jury-batches
   ```
2. 后台拉起 API 分批复审（带 `--resume`）：
   ```bash
   python <SKILL_DIR>/scripts/panel.py --tasks-json <run>/jury-batches/tasks.json \
     --out-dir <run>/jury-api --resume --max-concurrency 6
   ```
3. **你同时在后台任务跑着时独立写自己的复审票**：逐个读 `<run>/jury-batches/Bxxx.prompt.md`，按其中 `## 复审票决` 格式写到 `<run>/jury-batches/self_batches/Bxxx.md`（写完前不看 `<run>/jury-api/` 结果）。
   - 规则不变：`存在`∈`是/否/存疑`，`可行`∈`是/需调整/不可行/不适用`，本批列出的每个 M 编号恰好投一次票；窗口里证据不够的投 `存在:存疑`，不要猜。
4. 收后台结果后汇总并票决：
   ```bash
   python <SKILL_DIR>/scripts/shard.py collect --manifest <run>/jury-batches/manifest.json --kind votes \
     --api-results-dir <run>/jury-api --out-dir <run>/jury
   python <SKILL_DIR>/scripts/jury.py tally-jury --items <run>/items.json \
     --jury-dir <run>/jury --out-dir <run>/jury
   ```
   - `collect` 退出码 3：某席缺批次或漏投 M 编号（看 `missing_batches`/`missing_items`），补 API 分片或在你核对原始代码后补写自己漏投的编号（不得照抄别人票）后重跑 collect。
   - `tally-jury` 退出码 2 = `safe_to_modify=false`（缺票/无效票/冲突超门槛等），**禁止自动改代码**，先补齐票决。只有 `safe_to_modify == true` 才改 `approved_ids`（`--expected-seats` 默认 3，少席参与不会放行）。
5. **放行修改**：改前把原文件备份到 `<run>/backup/`；只改 `approved_ids`，未放行项一行不动；改后跑测试/语法检查并核对 `diff`，写 `<run>/mod-log.md`。

#### 第 4 步：分批未放行大白话重审（基于最新代码与禁止回退清单）

1. 读当前磁盘代码生成 `<run>/current-source.md`（格式同样建议每行 `路径:行号 | 代码`，方便脚本抽取相关片段）。若 `unapproved_ids` 为空可跳过生成重审任务，直接把 `--delib-dir` 指向 `<run>/delib` 跑 `final-report`。
2. 有未放行项时生成分批重审包：
   ```bash
   python <SKILL_DIR>/scripts/jury.py build-delib-prompt \
     --source <run>/s1-shards/source.md --current-source <run>/current-source.md \
     --pack <run>/jury/unapproved-pack.md \
     --batch-size 12 --context-chars 60000 --batch-dir <run>/delib-batches
   ```
   - 每个批次自动带上**禁止回退清单**与**当前代码相关片段**（不再把新旧两份全项目代码叠在一起）。
3. 后台跑 `panel.py --tasks-json <run>/delib-batches/tasks.json --out-dir <run>/delib-api --resume --max-concurrency 6`；你同时读 `Dxxx.prompt.md` 独立写 `### [Mxx]` 四要素（`问题存不存在` / `会造成什么影响` / `怎么修` / `我的建议`）到 `<run>/delib-batches/self_batches/Dxxx.md`。
4. 汇总并生成终报：
   ```bash
   python <SKILL_DIR>/scripts/shard.py collect --manifest <run>/delib-batches/manifest.json --kind delib \
     --api-results-dir <run>/delib-api --out-dir <run>/delib
   python <SKILL_DIR>/scripts/jury.py final-report --jury-result <run>/jury/jury-result.json \
     --delib-dir <run>/delib --mod-log <run>/mod-log.md --out <run>/审查与复审最终报告.md
   ```
   - `final-report` exit 2 = 仍有缺段/四要素缺失或 `safe_to_modify=false`，按 `missing_stage3` 补齐或如实向用户说明缺失项，绝不拿残次报告冒充完整结论。

#### 第 5 步：交付与人工拍板（不自动重跑整套审查）

- 用 `present_files` 展示终报，大白话讲清「一致放行已改且验证的项 + 未放行分歧点 + 哪些分片/席位未参与（若有）」。
- 用户回复拍板后运行 `jury.py record-decisions`（越权编号或含糊指令 exit 1 不落盘），严格按生成的 `人工拍板执行单.md` 修改（改前备份、改后测试），不自动重跑三审。

---

## 模式 B：通用多任务并行（拆片同时拉起多个 AI 干活）

适用于“不是三席审查流水线，就是把 N 个独立子任务同时分给多个模型干”的场景。

```bash
python <SKILL_DIR>/scripts/panel.py --tasks-json <tasks.json> --out-dir <dir> \
  --resume --max-concurrency 6 --heartbeat-sec 15
```

- `tasks.json` 每项可写 `"seat"` 复用已配席位，或临时 `"model" + "base_url" + "api_key_env"`；可单独设 `"system_prompt"`、`"max_tokens"`、`"timeout_sec"`、`"task_deadline_sec"`（秒）；`"self": true` 任务由你写 `self_file`。
- `--resume`（或 `--retry-failed`）会复用同 prompt/system 哈希且 `.md` 文件 sha 未变的 `ok` 结果，只重跑其余任务；每完成一单立即落盘 summary 和 `.md`，Ctrl-C 也安全。

---

## 硬规则速查

1. **不被动触发**：用户没主动引用本技能时，绝不运行 `panel.py` / `shard.py` / `jury.py`。
2. **独立性与并行兼得**：自审（无论单份还是逐片/逐批）在落盘保存前绝不读取外部席结果；主模型自审也只有 1 票。
3. **放行红线**：只有 `safe_to_modify=true` 且该条全席 `存在:是 + 可行:是` 才自动改，改前必须备份；其余一律交人。人工拍板必须经 `record-decisions` 落盘执行单后才动手。
4. **防卡死不空耗**：严格遵守时间预算和「补跑最多 2 轮」纪律；任何时候都能通过 stderr 心跳和 `summary.json` 看到跑到哪了。
5. **诚实披露**：席位失败、分片缺失、截断、回退拦截、缺席、上下文窗口裁剪导致的存疑，都如实说明，绝不把部分结果包装成「三模型一致通过」。
