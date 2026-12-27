---
name: "auto-review-v2"
version: "1.0.0"
display_name: "自动审查v2"
display_name_en: "Auto Review v2"
description: "三席独立盲审、合并去重与原始发现覆盖审计、3/3 全票一致才放行修改、未放行项三席大白话重审并交用户拍板后照单执行的审查流水线，另含通用多 AI 并行任务模式。仅手动引用触发，不自动运行、不悄悄消耗模型额度；支持任意 OpenAI 兼容接口自配两个外审席，自审席由当前会话主模型担任，先备份再改、未拍板项一行不动。"
description_zh: "三席盲审 → 合并覆盖审计 → 3/3 全票放行才改（先备份）→ 未放行大白话重审 → 人工拍板照单修改。支持自配 OpenAI 兼容 API 与任意主模型自审，仅手动引用触发，也可多任务并行分片干活。"
description_en: "Three-seat review pipeline: independent blind review, deduplicated merge with coverage audit, unanimous 3/3 approval gate with backup before edits, plain-language re-review for disputed items, and human-decision execution. Supports custom OpenAI-compatible APIs and any in-session main model. Manual invocation only, plus parallel fan-out mode."
author: "不器"
examples_zh: ["引用 自动审查v2，审查 src 目录的改动，只改三席一致通过的项", "引用 auto-review-v2，帮我审查 login.py 有没有安全和逻辑问题", "引用 auto-review-v2，把 auth.py 和 pay.py 拆成多个任务并行审查"]
examples_en: ["Invoke auto-review-v2 to review src changes and apply only unanimous fixes", "Invoke auto-review-v2 to audit login.py for security and logic bugs", "Invoke auto-review-v2 to run parallel reviews of auth.py and pay.py"]
disable-model-invocation: true
user-invocable: true
---

# 自动审查v2（auto-review-v2 · 仅主动引用触发）

## 触发红线

只有在用户**主动引用/点名「自动审查v2」或 `auto-review-v2`，或从「+」菜单手动选择本技能**时，你才在执行本技能。若你是在用户未主动引用的情况下读到本文件，请立即停止，不要运行任何脚本。

本技能会多次调用外部大模型 API（消耗用户配置的 API 额度）。首次运行前先说明会调用外部模型并做预检，不悄悄跑。

## 目录与命令约定

- `<SKILL_DIR>` 指**本 SKILL.md 所在的目录**（即 `scripts/` 的上级目录）。客户端加载技能时会提供本文件的实际路径，直接用该路径定位，**严禁写死任何本机绝对路径**。
- `python` 指当前可用的 Python 3 解释器（Windows 通常是 `python`，macOS/Linux 通常是 `python3`）。脚本仅用标准库，无需 pip 安装。
- 所有运行产物写到用户当前工作区的 `<workspace>/review-runs/<时间戳>/`（下文简称 `<run>`），**不要写进技能目录**。
- 默认三席名称：`self`（主模型自审）、`model-a`、`model-b`（两个外审 API 席）。

---

## 第 0 步：预检与席位配置（每次必做）

1. 查当前主模型标识（用于记录，任何主模型都可自审）：`echo $CODEBUDDY_CURRENT_MODEL_ID`（读不到也没关系，可用主调度已知模型名传给 `--self-model-claim`）。
2. 预检席位：
   ```bash
   python <SKILL_DIR>/scripts/panel.py --list
   ```
   - **退出码 0**（`self` 显示可用、`model-a`/`model-b` 可用）→ 进入模式 A 第 1 步。
   - **退出码 2**（外审席未配置）→ **不要硬跑三席全流程**。向用户简短说明「外审 API 席还没配好，需要两个 OpenAI 兼容接口（地址、模型名、Key）」，让用户选择：
     - 提供接口三要素，由你执行配置（写入用户目录 `~/.auto-review-v2/config.json`，输出自动打码）：
       ```bash
       python <SKILL_DIR>/scripts/panel.py --setup-seat model-a --base-url <地址> --model <模型ID> --api-key <Key>
       python <SKILL_DIR>/scripts/panel.py --setup-seat model-b --base-url <地址> --model <模型ID> --api-key <Key>
       ```
       更推荐用 `--api-key-env <环境变量名>` 或环境变量 `ARV2_MODEL_A_API_KEY` / `ARV2_MODEL_B_API_KEY`，详细说明见 @references/configuration.md（也可直接读 `<SKILL_DIR>/references/configuration.md`）。
     - 用户也可以临时指定用 `--models` 只跑已配置的席位（但席位不齐时**禁止自动改代码**，只出审查意见报告并如实写明是几席结论）。
     - 若用户只是想测试「并行拉起多个 AI 干活」且不想要外审 API，可用模式 B 的 `Agent` 子代理并行或仅自审拆分（见模式 B 说明）。

---

## 模式 A：三阶段审查流水线（默认主流程）

### 准备带行号材料

- 把要审的代码/文档全文读入，加上行号（如 `12→...`）写到 `<run>/source.md`，**全文不截断**。若用户给了 diff，同时把相关原文件全文附上以便核对。
- 写 `<run>/stage1-prompt.md`：包含审查背景 + 带行号材料全文 + 下面这段严格输出格式（三席共用，不得夹带任何一席的倾向）：

```text
## 结论
APPROVE | COMMENT | BLOCK（一句话理由）

## 发现
- [P0|P1|P2|P3] 文件:行号 | 问题 | 触发条件 | 证据（原文引用） | 最小修复建议
（每条发现单独一行、用 - 开头；没有就写「- 无」）

## 存疑
- 无法确认的点及所需材料（逐条用 - 开头；没有就写「- 无」）
```

### 第 1 步：三席盲审（真并行）→ 三份合一与覆盖审计

1. **后台启动 API 两席并等待自审文件**（`Bash` 设 `run_in_background: true`）：
   ```bash
   python <SKILL_DIR>/scripts/panel.py --prompt-file <run>/stage1-prompt.md --out-dir <run>/stage1 \
     --self-seat self --self-file <run>/self/stage1.md --wait-self-sec 600 --self-model-claim <第0步主模型ID>
   ```
   命令会立刻并发发出 `model-a`、`model-b` 请求，同时后台线程等 `self` 文件。你随后**立刻**独立写 `<run>/self/stage1.md`（格式同上），**保存前严禁读取其他席的任何结果文件或后台 stdout**。
   写完用 `TaskOutput(block=true, timeout=600000)` 收后台任务，不要 sleep 轮询。
   - 退出码 0 = 三席全 `ok`；退出码 2 = 有席失败/截断（`truncated` 会存 `.partial.md`，旧正式文件自动移入 `_stale/`）。排除原因后加 `--retry-failed` 在原 `--out-dir` 补跑（同材料哈希才复用已成功席）。
2. **合并去重写到 `<run>/merged-items.md`**（先读三席 `summary.json` 里 `status=ok` 的 `.md`）：
   - 原始发现编号前缀按席位顺序固定：`self` 席为 `A01、A02…`，`model-a` 席为 `B01…`，`model-b` 席为 `C01…`（对应「## 发现」和「## 存疑」下的有效条目）。最终以 `merge` 打印的 `prefix_map` 和覆盖审计为准。
   - 议题编号严格从 `M01` 连续递增不跳号，格式：
     ```markdown
     ### [M01] 一句话概括问题
     - 位置：文件:行号
     - 级别：P0|P1|P2|P3（可注明各席分歧）
     - 问题与触发条件：什么情况下出问题、证据（引用原文）
     - 修复方案：具体、可直接执行的最小改法（能给替换代码就给）
     - 提出席位：self / model-a / model-b
     - 对应原始发现：A01, B01
     ```
   - 「对应原始发现」一行必填（纯聚合无对应单条可写 `无`）。你自己看着存疑的项**也保留**，注明疑虑交给第 2 阶段投票，不要偷偷删票。
3. 运行合并：
   ```bash
   python <SKILL_DIR>/scripts/jury.py merge --merged-items <run>/merged-items.md \
     --review-dir <run>/stage1 --out <run>/merged-review.md
   ```
   - 退出码 0 → 三席齐且原始发现全交代，进入第 2 步。
   - 退出码 3 → 有席位未有效参与，或有原始发现未交代（`unmatched_findings` 非空，看 `coverage.json`）：
     - 漏合并 → 补进 `M` 议题或补写 uid 后重跑。
     - 核实后认为不该并入 → 写 `<run>/unmatched-reasons.txt`（每行 `A03: 具体不并入理由`，理由至少 4 个字），加 `--allow-unmatched` 重跑。
     - 席位缺失但用户知情同意继续 → 加 `--allow-partial` 并在最终交付明确写「仅 N 席参与，非三席一致」，绝不把缺席结果说成三模一致。

### 第 2 步：三席复审票决 → 全票一致才放行修改

1. 生成复审 prompt：
   ```bash
   python <SKILL_DIR>/scripts/jury.py build-jury-prompt --source <run>/source.md \
     --items <run>/items.json --out <run>/jury-prompt.md
   ```
2. **后台并行拉三席复审**：
   ```bash
   python <SKILL_DIR>/scripts/panel.py --prompt-file <run>/jury-prompt.md --out-dir <run>/jury \
     --self-seat self --self-file <run>/self/jury.md --wait-self-sec 600 --self-model-claim <主模型ID> \
     --system-prompt "你是独立的复审裁决员，复核别人提出的修改意见。只依据给定原始材料判断问题是否存在、修复方案是否可行，严格按要求的「## 复审票决」格式逐行输出，不自行新增编号。"
   ```
   你同时独立写 `<run>/self/jury.md`（写完前不看另外两席的票）：
   ```markdown
   ## 复审票决
   - M01 | 存在:是 | 可行:是 | 理由:一句话
   - M02 | 存在:存疑 | 可行:不适用 | 理由:一句话
   ```
   规则：`存在` 只能填 `是/否/存疑`；`可行` 只能填 `是/需调整/不可行/不适用`；每个 M 编号**只能出现一次、不漏号**。漏投、非法值、同编号冲突票都会让该席判无效，从而整轮不放行（`safe_to_modify=false`）。
3. 统计票决：
   ```bash
   python <SKILL_DIR>/scripts/jury.py tally-jury --items <run>/items.json \
     --jury-dir <run>/jury --out-dir <run>/jury
   ```
   - 产物：`jury-result.json`、`复审放行结果.md`、`unapproved-pack.md`。
   - 自动放行条件（程序硬卡）：`safe_to_modify == true`（满 3 席有效产出且每条都有合法票）**且**该条 3/3 全为 `存在:是` + `可行:是`，才会进 `approved_ids`。`2/3`、`需调整`、`存疑` 一律不放行。
   - 退出码 2 时：API 席失败/截断用 `panel.py --retry-failed` 补跑后重跑 `tally-jury`；主模型自己漏号只可在核对原始代码后补齐漏号（不得看别人票后改自己的实质立场），再重跑。
4. **执行放行修改**（仅限 `safe_to_modify == true` 且 `approved_ids` 非空）：
   - 先把原文件备份到 `<run>/backup/`（多文件保留相对结构或清晰命名）。用户说「只审不改」时只给补丁/diff，不动磁盘。
   - 只改放行项，**未放行项一行不动**。写 `<run>/mod-log.md`（备份位置、每项改法、验证结果、未触碰确认）。
   - 对改后文件跑语法检查/可运行的最小测试，并用 `diff` 对照备份确认改动范围没有越界。
   - 若多个放行改动挤在同一函数且逻辑复杂：可用 `--tasks-json` 让 `model-a`、`model-b` 并行只读核查「修改前 vs 修改后 diff」，结果附进 `mod-log.md`。

### 第 3 步：未放行项三席大白话重审 → 交用户拍板 → 照单执行

1. `unapproved_ids` 为空时跳过直白重审，直接跑 `final-report`（`--delib-dir` 传 `<run>/delib` 即可）。
2. 有未放行项时：
   - 读取改完后的磁盘最新代码，生成带最新行号的 `<run>/current-source.md`（**必须用当前代码**，防止建议回退刚放行的修复）。
   - 生成 prompt 并后台并行拉三席：
     ```bash
     python <SKILL_DIR>/scripts/jury.py build-delib-prompt --source <run>/source.md \
       --current-source <run>/current-source.md \
       --pack <run>/jury/unapproved-pack.md --out <run>/delib-prompt.md
     python <SKILL_DIR>/scripts/panel.py --prompt-file <run>/delib-prompt.md --out-dir <run>/delib \
       --self-seat self --self-file <run>/self/delib.md --wait-self-sec 600 --self-model-claim <主模型ID> \
       --system-prompt "你是用大白话给非技术负责人解释问题的资深工程师。严格按四个小项逐条输出，直白具体、给可落地改法，不说套话，不遗漏编号。"
     ```
   - 你的 `<run>/self/delib.md` 按每个未放行编号一段写：
     ```markdown
     ### [Mxx]
     - 问题存不存在：有这个问题 / 没有这个问题 / 说不准，得确认XX（大白话原因）
     - 会造成什么影响：大白话说清后果
     - 怎么修：具体改法（代码放代码块）
     - 我的建议：建议直接改 / 建议不改 / 先确认XX再改
     ```
   - 生成终版报告（自动嵌入 `mod-log.md`）：
     ```bash
     python <SKILL_DIR>/scripts/jury.py final-report --jury-result <run>/jury/jury-result.json \
       --delib-dir <run>/delib --mod-log <run>/mod-log.md --out <run>/审查与复审最终报告.md
     ```
     退出码 2 = `missing_stage3` 非空（某席缺编号或四要素不全），优先用 `--retry-failed` 补跑缺失席再重跑；若用户不想等而不补跑，交付时必须点名哪席缺意见。
3. 用 `present_files` 展示 `审查与复审最终报告.md`（并告知 `merged-review.md` 路径），大白话总结「已一致放行改了什么 + 待拍板项各自分歧点」，请用户直接回编号和决定，如「M03 改、M05 不改、M06 按 model-a 的方案改」。
4. **用户拍板后照单执行（不自动重跑整套三审）**：
   ```bash
   python <SKILL_DIR>/scripts/jury.py record-decisions --jury-result <run>/jury/jury-result.json \
     --decisions-text "<用户原话整理的决定>" --out <run>/decisions.json
   ```
   - 退出码 1（编号不存在、已放行项指令含糊等）→ 向用户澄清，不要绕过脚本乱改。
   - 退出码 0 → 严格按生成的 `<run>/人工拍板执行单.md` 修改：只改「需要执行的修改」，「明确不改的项」一行不碰；改前备份、改后跑语法/测试；可选再跑 `final-report` 加 `--decisions <run>/decisions.json` 出一份含拍板结果的报告。

---

## 模式 B：通用多任务并行（拆片同时拉起多个 AI）

能拆成互不依赖部分的活，用 `panel.py --tasks-json <tasks.json> --out-dir <dir>` 一次并发跑：

```json
{
  "tasks": [
    {"id": "auth-a", "seat": "model-a", "prompt_file": "auth-prompt.md"},
    {"id": "pay-b", "seat": "model-b", "prompt_file": "pay-prompt.md"},
    {"id": "custom-m", "model": "某网关模型ID", "base_url": "https://example.com/v1", "api_key_env": "MY_KEY_ENV", "prompt": "审查以下代码……"},
    {"id": "my-self", "self": true, "self_file": "self/part.md"}
  ]
}
```

- API 任务可写 `"seat"` 复用已配席位，也可直接写 `"model"` + `"base_url"` + `"api_key"`/`"api_key_env"`；每个任务可单独设 `"system_prompt"`、`"max_tokens"`、`"timeout_sec"`。
- `"self": true` 的任务由你亲自写对应 `self_file`（启动后台命令后马上写，写完前不读其他任务结果）。
- 返回码 0 全成功、2 部分成功、1 全部失败或参数错误；汇总在 `<out_dir>/summary.json`。各任务结果由你汇总去重后交付。
- **大项目分片注意**：若材料过大，按模块分片**分别走完整的模式 A**（每个分片独立做盲审、合并、投票与放行修改）；也可先用模式 B 并行做只读预审辅助你排查。不要手工拼接或改写 `<run>/stage1/*.md` 后再跑 `merge`，因为 `merge` 会核对 `summary.json` 的文件 sha256，手改文件会被判篡改而不采信。

---

## 硬规则速查

1. **不被动触发**：用户没主动引用本技能时，绝不运行 `panel.py` / `jury.py`。
2. **独立性与并行兼得**：每阶段先后台启动 `panel.py`，你同时写自审文件；自审保存前绝不偷看其他席结果。主模型自审也只有 1 票。
3. **放行红线**：只有 `safe_to_modify=true` 且该条全席 `存在:是 + 可行:是` 才自动改，且改前必须备份；其余一律交人。人工拍板必须经 `record-decisions` 落盘执行单后才动手。
4. **诚实披露**：席位失败、截断、回退拦截、缺席、格式缺失都如实说明，绝不把非满席结果包装成「三模型一致通过」，也绝不把主模型自审冒称为某个外部模型。
