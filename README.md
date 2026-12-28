# 自动审查v2（auto-review-v2）

<p align="center">
  <img src="assets/icon.png" alt="auto-review-v2 icon" width="128" />
</p>

<p align="center">
  <a href="https://github.com/2574528025/auto-review-v2/actions/workflows/tests.yml"><img alt="CI" src="https://github.com/2574528025/auto-review-v2/actions/workflows/tests.yml/badge.svg"></a>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-yellow.svg"></a>
  <img alt="Python 3.10+" src="https://img.shields.io/badge/Python-3.10%2B-blue.svg">
  <img alt="WorkBuddy Skill" src="https://img.shields.io/badge/WorkBuddy-Skill-6366f1.svg">
</p>

> 给 [WorkBuddy](https://www.workbuddy.cn/) 用的**多 AI 交叉审查与分阶段放行技能**：
> 当前主模型 + 两个可自配的 OpenAI 兼容外部模型**并行挑毛病** → **去重合并 + 原始发现覆盖审计** → **三席全票复审投票** → **备份后只改全票放行项** → **未放行项用大白话重审** → **人工拍板照单执行**。
> 另外内置通用并行引擎，能把任何可拆分的独立任务同时拉起多个 AI 一起干。

- **语言**：简体中文为主（English README: [README_EN.md](README_EN.md)）
- **运行环境**：Python 3.10+；调度脚本 `panel.py` 纯 Python 标准库实现，**零 pip 依赖**
- **默认触发方式**：**仅主动引用触发，绝不被动触发**（`disable-model-invocation: true`）
- **作者 / 开源协议**：不器（GitHub: [@2574528025](https://github.com/2574528025)）/ [MIT](LICENSE)

---

## 一、一句话工作流程

> **三个 AI 一起挑毛病 → 合成一张带编号的问题清单 → 三个 AI 投票表决 → 3:0 全票通过的马上改 → 没通过的让三个 AI 各说一遍人话 → 你拍板，照你说的改。**

```mermaid
flowchart TD
    A[用户手动引用 自动审查v2] --> B[阶段1：三席并行盲审<br/>self 自审与 model-a / model-b API 真并发]
    B --> C{三席产出是否有效<br/>防截断/防假模型/字节级收编}
    C -- 否 --> C1[补跑失败席 retry-failed<br/>或如实告知缺席风险]
    C -- 是 --> D[合并去重 merged-items.md<br/>覆盖审计：原始发现条条有着落]
    D -- 漏交代 exit 3 --> D1[补映射或写不并入理由]
    D1 --> D
    D -- 通过 --> E[阶段2：三席复审投票<br/>问题是否存在 + 修复方案是否可行]
    E --> F{safe_to_modify 且单议题 3:0<br/>存在:是 且 可行:是}
    F -- 是（放行项） --> G[先备份原文件<br/>只改放行项 + 测试验证 + diff 核查]
    F -- 否（未放行项） --> H[阶段3：大白话四要素重审<br/>携带最新代码与防回退清单]
    G --> H
    H --> I[终版报告 final-report<br/>人工拍板 record-decisions]
    I --> J[严格按执行单修改<br/>不自动重跑整套审查]
```

想看更细的大白话解释和每一步产物说明，读 **[docs/WORKFLOW.md](docs/WORKFLOW.md)**；想看为什么这么设计、防了哪些坑，读 **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**。

---

## 二、为什么不是“把代码同时丢给三个模型”那么简单

普通的多模型互审很容易踩下面这些坑，本技能都在流程和代码里做了硬约束：

1. **自审与 API 真重叠**：主模型写自审文件的同时，脚本后台线程在等自审落盘、前台 API 请求已经在跑，不互相干等。
2. **盲审独立性**：主模型落盘自审前禁止读其他席结果；自审文件字节级复制收编，防止事后偷改。
3. **截断不算成功**：`finish_reason=length` 即使正文非空也判 `truncated`，半截话存 `.partial.md`，绝不混进正式结论。
4. **防旧结果误用**：补跑 `--retry-failed` 只复用“提示词与系统提示哈希一致且 `status: ok`”的结果；材料变了自动重跑；失败席同名旧 `.md` 移入 `_stale/`。
5. **防网关静默换模型**：核对返回的 `returned_model` 模型族名，请求 A 模型却返回陌生 B 模型判 `fallback` 丢弃；支持 `accept_returned` 白名单兼容自定义部署别名。
6. **合并覆盖审计（防漏账）**：三席的每条原始发现都有唯一编号（如 `A01`、`B03`）。合并清单每条须标 `对应原始发现：A01, B01`，未交代且未写不并入理由直接 `exit 3` 拦截。
7. **缺票不放行**：3 席必须全有效产出、每议题每席都有合法且不冲突的票（`safe_to_modify=True`），才谈得上自动放行。
8. **全票才放行**：单议题必须 **3:0 全为 `存在:是` + `可行:是`**。任何“存疑 / 需调整 / 不可行 / 漏投 / 冲突票”都不自动改。
9. **防回退修复（关键安全设计）**：第 3 阶段重审未放行项时，同时给模型看**已合入放行修改的最新代码**和**禁止回退清单**，防止外部模型基于旧代码建议删库、回退安全修复。
10. **人工拍板防越权**：`record-decisions` 校验编号真实存在、拒绝含糊指令、拒绝改动非未放行项（除显式写“Mxx 不改”撤回放行项），越权直接拒绝落盘。
11. **输出预算可管可控且不怕报错**：支持 `max_tokens: "max"`（取模型元数据上限与 `max_tokens_cap` 的较小值）或分片任务固定预算（如 8192）；接口若报参数超限、不支持 `temperature` 或要求用 `max_completion_tokens`，自动降额/换参重试并记录。
12. **防卡死双超时与收敛重试（v1.1.0）**：`timeout_sec`（默认 180s）管单次 socket 空闲，`task_deadline_sec`（默认 360s，`--hard-timeout-sec` 可覆盖）管**单个任务含重试的总硬墙钟时间**；响应体分块读取并逐块检查截止时间，慢滴字节也拖不死；429/5xx 默认只重试 1 次、总尝试封顶 4 次、退避 sleep 受剩余预算约束。
13. **大项目分片三审 + 分批票决/重审（v1.1.0）**：`scripts/shard.py` 按字符预算（FFD 装箱、大文件保留原行号带重叠切分）把超大仓库切成 `S001..` 分片并行审，再用 `collect` 汇总成标准三席结果，**完整复用合并覆盖审计、3:0 票决与全票放行流程**，不需要每个模块各跑一遍完整三审。
14. **心跳、增量落盘与断点续跑（v1.1.0）**：stderr 实时打印 `[启动]`、`[完成 x/y]` 与周期 `[心跳]`（真实运行中数量 + 排队数）；每完成一单立刻原子写 `summary.json`；Ctrl-C 退出码 `130` 且已完成的进度不丢，加 `--resume` 只补失败或未跑的任务（材料哈希变了自动重跑）；`--max-concurrency`（默认 6）限制并发避免 429 风暴。

---

## 三、安装到 WorkBuddy

### 方式 A：从 WorkBuddy 开放平台技能市场安装（推荐普通用户）

本技能已正式上架 **WorkBuddy 官方技能市场**（技能 ID `os_10f0b21870c23ccb`，市场显示名「自动审查v2」，开发者昵称「不器」），审核通过后自动发布到市场。
直接在 WorkBuddy「专家·技能·连接器 → 技能市场」搜索 **自动审查v2** 一键安装即可。市场已发布版本与 GitHub 主分支保持同一套核心流水线（超大项目分片 v1.1.0 过审后自动升级替换线上版本）。

### 方式 B：直接从 GitHub 手动安装（立即可用）

1. 下载本仓库（`Code` → `Download ZIP`，或 `git clone`），把其中的 **`auto-review-v2/` 文件夹**复制到 WorkBuddy 用户技能目录：

   - Windows：`%USERPROFILE%\.workbuddy\skills\auto-review-v2\`
   - macOS / Linux：`~/.workbuddy/skills/auto-review-v2/`

   复制后确认 `SKILL.md` 的路径是 `~/.workbuddy/skills/auto-review-v2/SKILL.md`（不要多套一层同名目录）。

2. **确认“仅手动触发”配置**（包内 `SKILL.md` 已带 `disable-model-invocation: true`、`user-invocable: true`）。如希望双保险，在 `~/.workbuddy/settings.json` 的 `skillOverrides` 中加上（保留原有其它项，不要覆盖整个文件）：

   ```json
   {
     "skillOverrides": {
       "auto-review-v2": "user-invocable-only"
     }
   }
   ```

   > 注意：`skillOverrides` 的键必须与 `SKILL.md` frontmatter 里的 `name` 完全一致，这里是 `auto-review-v2`（不是中文显示名）。

3. **新开一个 WorkBuddy 对话**（或重开「+」菜单刷新技能列表），在输入框左下角 **「+」→ 技能** 里选择 **自动审查v2**，或直接手动引用 `auto-review-v2`。
   日常只说“帮我看看这段代码有没有 bug”而**不引用技能**时，它**不会**自动启动。

---

## 四、首次使用前：配置三个模型席位

默认三席如下（**任意主模型都能担任 `self` 自审席**，不再锁死特定模型；外审席支持任何 OpenAI 兼容接口）：

| 席位 | 类型 | 谁来跑 | 需要什么 |
|---|---|---|---|
| `self` | 主模型自审 | 当前会话的主模型亲自写文件 | 不需要 API Key |
| `model-a` | 外部 API | 第 1 个外部模型 | `base_url`、模型 ID、API Key |
| `model-b` | 外部 API | 第 2 个外部模型（建议不同厂商/系列） | 同上 |

### 0. 推荐方案：0 外接第三方 API，仅靠 WorkBuddy 官方模型三模联审（已实测）

如果你不想自己去外部厂商申请 API Key，最省心的配置是：

| 席位 | 推荐模型 | 怎么实现 |
|---|---|---|
| `self`（自审席） | **Kimi-K3.2-Flash**（`kimi-k3.2-flash`） | **对话窗口主模型选 `Kimi-K3.2-Flash`**，由会话主模型亲自承担自审，走会话额度 |
| `model-a`（外审席 1） | **DeepSeek-V4.1-Flash**（`deepseek-v4.1-flash-1214`） | WorkBuddy 官方已接入模型，一键从本机 `models.json` 导入 |
| `model-b`（外审席 2） | **混元 Hy4-Flash**（`Hy4-Flash`） | WorkBuddy 官方已接入模型，一键从本机 `models.json` 导入 |

保持 WorkBuddy 客户端在线（本地模型网关随客户端运行），在技能目录下执行以下命令即可：

```bash
python scripts/panel.py --setup-seat model-a --from-codebuddy deepseek-v4.1-flash-1214
python scripts/panel.py --setup-seat model-b --from-codebuddy Hy4-Flash
python scripts/panel.py --list   # 退出码 0 即三席全部可用
```

这样三席正好是 **Kimi + DeepSeek + Hy4 三个不同模型家族**，全程 **0 外部 API Key、0 外部厂商对接**，只消耗 WorkBuddy 官方模型/会话额度；配置写入用户目录 `~/.auto-review-v2/config.json`（自动打码、不进技能包），常规模式、复审投票和超大型项目 A-分片都会自动沿用。

> 小贴士：`--from-codebuddy` 后面的 ID 必须与 `~/.codebuddy/models.json` 里的 `id` 完全一致（如 DeepSeek 带日期后缀 `deepseek-v4.1-flash-1214`）；也可换成 `GLM-5.3-Flash`、`qwen3.8-flash` 等本机已接入的其他官方模型。若日后报 401，重跑这两条导入命令刷新网关令牌即可。更多细节（含不落盘 Key 的 `--config-file` 免密配置示例 [examples/config-workbuddy-official.example.json](examples/config-workbuddy-official.example.json)）见 [auto-review-v2/references/configuration.md](auto-review-v2/references/configuration.md)。

### 1. 接入外部自购 API Key（可选替代方案，写入用户目录而非技能包）

在 `~/.workbuddy/skills/auto-review-v2/`（或仓库内的技能目录）下执行：

```bash
python scripts/panel.py --setup-seat model-a \
  --base-url https://api.deepseek.com/v1 \
  --model <DeepSeek模型ID> \
  --api-key-env DEEPSEEK_API_KEY

python scripts/panel.py --setup-seat model-b \
  --base-url https://api.moonshot.cn/v1 \
  --model <Kimi模型ID> \
  --api-key-env MOONSHOT_API_KEY
```

设置环境变量（Windows PowerShell 示例）：

```powershell
$env:DEEPSEEK_API_KEY = "你的Key"
$env:MOONSHOT_API_KEY = "你的Key"
```

也支持：
- 本机已装 CodeBuddy IDE 且 `~/.codebuddy/models.json` 已配好模型：直接 `--setup-seat model-a --from-codebuddy <模型ID>` 一键导入；
- 环境变量临时覆盖：`ARV2_MODEL_A_BASE_URL` / `ARV2_MODEL_A_MODEL` / `ARV2_MODEL_A_API_KEY`（`model-b` 同理）；
- 临时指定配置文件：`--config-file my-seats.json`（密钥存文件时强烈建议用 `api_key_env` 而不是明文 `api_key`）。

### 2. 跑预检，确认三席都可用

```bash
python scripts/panel.py --list
```

- 输出每席的可用状态、接口地址（自动打码 Key）、模型名与 `max_tokens` 上限。
- 全部可用退出码为 `0`；有席位不可用退出码非 `0` 并打印具体原因（缺 Key、URL 不通、401、404 等）。

> 完整字段、代理别名白名单（`accept_returned`）、`max_tokens` 上限封顶与自动重试规则见 **[auto-review-v2/references/configuration.md](auto-review-v2/references/configuration.md)**。

---

## 五、怎么用

### 1. 在 WorkBuddy 里（最省心）

手动引用技能后直接说话即可，例如：

- “用自动审查v2 审一下 `src/` 里的鉴权和支付逻辑，未放行的问题给我大白话解释。”
- “审完按放行结果改，最后让我拍板。”
- 审完后接着回复拍板意见：“M05 按 self 的 Decimal 方案改；M06 不改；M01 不改”（撤回已放行项 M01）。

主模型会按 `SKILL.md` 自动编排 `panel.py` 与 `jury.py`，你只负责**最后拍板**。

### 2. 脱离 AI 对话，手动跑流水线脚本（进阶）

脚本也可以单独当命令行工具用（以代码审查为例）：

```bash
SKILL=~/.workbuddy/skills/auto-review-v2

# 第 1 步：API 席并发跑 + 等待自审文件落盘（脚本启动后由主模型写 self/stage1.md）
python $SKILL/scripts/panel.py \
  --prompt-file stage1-prompt.md \
  --out-dir out/stage1 \
  --self-seat self \
  --self-file self/stage1.md \
  --wait-self-sec 600 \
  --self-model-claim "<当前主模型ID>"

# 主模型写好去重议题 merged-items.md（含 ### [M01] 与「对应原始发现：A01, B02」）后合并审计
python $SKILL/scripts/jury.py merge \
  --merged-items merged-items.md \
  --review-dir out/stage1 \
  --out out/merged-review.md

# 第 2 步：复审投票与统计（jury 阶段同样用 panel.py 拉起三席）
python $SKILL/scripts/jury.py build-jury-prompt \
  --source source.md --items out/items.json --out jury-prompt.md
python $SKILL/scripts/jury.py tally-jury \
  --items out/items.json --jury-dir out/jury --out-dir out/jury

# 放行项：先备份，只改 approved_ids，验证并写 mod-log.md
# 第 3 步：未放行项大白话重审（务必传 --current-source 最新代码）
python $SKILL/scripts/jury.py build-delib-prompt \
  --source source.md --current-source current-source.md \
  --pack out/jury/unapproved-pack.md --out delib-prompt.md
python $SKILL/scripts/jury.py final-report \
  --jury-result out/jury/jury-result.json \
  --delib-dir out/delib --mod-log mod-log.md \
  --out out/审查与复审最终报告.md

# 人工拍板后生成执行单
python $SKILL/scripts/jury.py record-decisions \
  --jury-result out/jury/jury-result.json \
  --decisions-text "M06 改; M07 按 model-a 的方案改" \
  --out out/decisions.json
```

### 模式 B：通用多任务并行（不限于三席）

任何能拆成独立子任务的工作（比如同时审 20 个模块、并行翻译、并行分析日志），写一份 `tasks.json` 一次拉起（默认并发上限 6）：

```bash
python scripts/panel.py --tasks-json tasks.json --out-dir out/parallel --resume --max-concurrency 6
```

任务里可指定已配置席位 `seat`、临时 `base_url` + `model` 直连、或 `self: true` 主模型自审任务；单个任务可用 `"task_deadline_sec"` / `"timeout_sec"` / `"max_tokens"` 覆盖预算。示例见 [examples/tasks-parallel.example.json](examples/tasks-parallel.example.json)。

### 超大型项目（>12 万字符或 >30 文件）：分片模式 A-分片

```bash
# 1. 切分片并生成 API 任务（S001..，自审 prompt 同名放在 out/shards/）
python $SKILL/scripts/shard.py build --source-dir repo/src --out-dir out/shards --shard-chars 60000 --api-seats model-a,model-b

# 2. 后台跑外部 API 席分片（可同时由主模型独立把各分片写进 out/shards/self_shards/Sxxx.md）
python $SKILL/scripts/panel.py --tasks-json out/shards/tasks.json --out-dir out/s1-api --resume --max-concurrency 6

# 3. 汇总各分片为标准三席结果（缺片/截断会写 partial 并 exit 3，绝不冒充满席）
python $SKILL/scripts/shard.py collect --manifest out/shards/manifest.json --kind findings \
  --api-results-dir out/s1-api --self-dir out/shards/self_shards --out-dir out/s1-collected

# 4. 正常走 jury.py merge → 分批投票 → 只改放行项 → 分批重审 → final-report：
python $SKILL/scripts/jury.py build-jury-prompt --source out/shards/source.md --items out/items.json \
  --batch-size 15 --context-chars 60000 --batch-dir out/jury-batches --out out/jury-batches-index.md
python $SKILL/scripts/jury.py build-delib-prompt --source out/shards/source.md --current-source current-source.md \
  --pack out/jury/unapproved-pack.md --batch-size 12 --context-chars 60000 --batch-dir out/delib-batches --out out/delib-batches-index.md
```

> 分批票决与重审只抽取议题行号 ±25/±30 行的相关代码窗口（而非每次塞全仓库），并在 prompt 里要求证据不足投 `存疑`——`存疑` 永不自动放行。某分片或某批次超时失败时，**最多补跑 2 轮**（`--resume`），仍不齐就如实告知缺哪片/哪批，由你决定是否缩小范围继续，绝不无限重跑。

---

## 六、退出码与排错速查

| 命令 / 场景 | 退出码 | 含义与处理 |
|---|---|---|
| `panel.py --list` | `0` | 三席全部可用 |
| `panel.py --list` | 非 `0` | 有席位不可用，按输出补 Key 或改 `base_url` |
| `jury.py merge` | `0` | 合并完成，席位齐且原始发现全部交代 |
| `jury.py merge` | `3` | 有席位缺失，或存在未交代的原始发现。补映射，或在 `--allow-unmatched` 文件中写 `A03: 不并入理由` |
| `jury.py tally-jury` | `0` | 票已收齐且有效席位数达标（**注意：不等于所有议题都放行**，放行看 `jury-result.json` 的 `approved_ids`） |
| `jury.py tally-jury` | `2` | 有席位缺票/输出无效或席位数不足，`safe_to_modify=false`。**此时不要改代码** |
| `jury.py final-report` | `0` | 放行结果可信且所有未放行项的四要素意见齐全 |
| `jury.py final-report` | `2` | 缺某席未放行意见，或 `safe_to_modify=false` 却存在放行项；补跑或如实声明，不要直接改 |
| `jury.py record-decisions` | `1` | 拍板里点了不存在的编号或指令含糊，未落盘；修正措辞重发即可 |
| `panel.py --tasks-json` | `2` | 部分任务超时或失败（`summary.json` 已完整记录），加 `--resume` 只补跑失败项 |
| `panel.py`（任意模式） | `130` | 收到 Ctrl-C 中断退出，已完成结果已实时落盘，可直接 `--resume` 续跑 |
| `shard.py collect` | `3` | 某席分片/批次未齐、票决漏编号或票/段不齐全（写 `partial`），下游自动拒绝放行 |

---

## 七、开发与测试

仓库内 `auto-review-v2/` 与提交到 WorkBuddy 市场的 zip **逐字节一致**。测试脚本零第三方依赖（打包预检脚本额外用到 `PyYAML`）：

```bash
# 1. 离线故障注入测试（含本地模拟 HTTP 服务，验证并发重叠、截断拦截、防回退等）
python tests/offline_tests.py

# 1b. 大项目与防卡死专项测试（慢滴字节硬截止、重试收敛、并发上限、断点续跑、分片与分批闭环）
python tests/large_project_tests.py

# 2. 打包与上架规范预检（生成 dist/auto-review-v2.zip）
python -m pip install pyyaml
python tests/preflight_check.py
```

仓库结构：

```text
auto-review-v2/                 # 仓库根目录
├── auto-review-v2/             # 可直接复制到 ~/.workbuddy/skills/ 的技能包
│   ├── SKILL.md                # 技能主说明与三阶段编排纪律（frontmatter name: auto-review-v2）
│   ├── config.json             # 默认席位与参数配置
│   ├── scripts/
│   │   ├── panel.py            # 统一并行调度引擎（双超时硬预算/并发限流/心跳/断点续跑）
│   │   ├── jury.py             # 合并审计、票决、分批窗口抽取、防回退重审与拍板闭环
│   │   └── shard.py            # 超大项目分片构建（FFD 装箱）与三阶段分片汇总桥接
│   └── references/
│       └── configuration.md    # 模型接口与高级参数详细说明
├── assets/icon.png             # 512×512 图标
├── docs/
│   ├── WORKFLOW.md             # 直白版全流程说明与产物清单
│   └── ARCHITECTURE.md         # 设计取舍与防坑机制原理
├── examples/                   # 示例任务与含预埋缺陷的演示代码
└── tests/                      # 离线测试与打包预检
```

欢迎提 Issue 和 PR！修改 `scripts/` 后请务必跑通 `python tests/offline_tests.py`，CI 会在 Ubuntu / Windows + Python 3.10 / 3.13 上自动验证。

---

## 八、安全与隐私说明

- 技能源码本身**不包含任何 API Key、内网地址或个人路径**。
- 你主动发给外审模型的代码/材料会通过 HTTPS 发送给**你自己配置**的模型服务商。审查敏感代码前，请确认所选服务商符合你的数据合规要求。
- 修改代码前主模型会先备份原文件；但自动审查不能替代人工 Code Review、单元测试和安全审计，生产环境合入前请自行复核 diff。
