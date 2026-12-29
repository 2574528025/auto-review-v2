# 模型席位配置指南（auto-review-v2）

本技能默认使用 **3 个独立席位**（可用 `--models` / `--seats` 调整，但自动放行默认要求满 3 席）：

| 默认席位名 | 默认类型 | 谁来跑 | 需要准备什么 |
|---|---|---|---|
| `self` | `in-session` 主模型自审 | 当前会话主模型亲自写文件（与 API 并行） | 无需 API Key；支持任意主模型，结果如实标注当前模型 |
| `model-a` | `api` | 第一个外部模型（OpenAI 兼容接口） | 接口地址 `base_url`、模型名 `model`、API Key |
| `model-b` | `api` | 第二个外部模型（建议与 A 不同厂商/系列，交叉审查更有效） | 同上 |

> 为什么 B/C 建议选不同模型？三个席位若调同一个模型，观点高度同源，交叉审查价值会明显下降。

## 推荐方案：0 外接第三方 API，仅靠 WorkBuddy 官方模型实现三模联审

不想自己去 DeepSeek、腾讯云、Moonshot 等平台注册、实名、充值和申请 API Key？可以直接复用 **WorkBuddy 官方接入的模型**，推荐搭配如下（已在真实环境跑通预检与三席调用）：

| 席位 | 角色 | 推荐模型选择 | 接口与费用来源 |
|---|---|---|---|
| `self` | 自审席（会话内独立审查） | **Kimi-K3.2-Flash**（模型 ID `kimi-k3.2-flash`）——**对话窗口主模型也选它** | 直接由当前会话主模型承担，走 WorkBuddy 会话模型额度，**0 外接 API** |
| `model-a` | 外审席 1 | **DeepSeek-V4.1-Flash**（官方接入 ID `deepseek-v4.1-flash-1214`） | WorkBuddy 官方已接入模型（`~/.codebuddy/models.json`），无需自购 Key |
| `model-b` | 外审席 2 | **混元 Hy4-Flash**（官方接入 ID `Hy4-Flash`） | WorkBuddy 官方已接入模型，无需自购 Key |

> 「0 外接第三方 API」的准确含义：**不需要任何外部厂商的 API Key 或外部账号**，三个模型全部来自 WorkBuddy 官方模型体系（自审走当前会话，两外席走 WorkBuddy/CodeBuddy 本地模型网关通道，仅消耗 WorkBuddy 官方模型/会话额度）。
> 前置条件：WorkBuddy 客户端保持运行（本地模型网关随客户端在线），且本机 `~/.codebuddy/models.json` 中包含上述模型条目。

### 三步配好（一次导入，常规模式与 A-分片全部自动生效）

在技能目录下执行（macOS/Linux 用 `python3` 替换 `python`）：

1. **先把对话窗口的主模型切换为 `Kimi-K3.2-Flash`**（这样 `self` 自审席就是 Kimi，三席正好是 Kimi + DeepSeek + Hy4 三个不同模型家族）。
2. 一键从 `models.json` 导入两个外席的接口参数：
   ```bash
   python scripts/panel.py --setup-seat model-a --from-codebuddy deepseek-v4.1-flash-1214
   python scripts/panel.py --setup-seat model-b --from-codebuddy Hy4-Flash
   ```
   该命令会把网关接口地址 `url` 与本地网关令牌 `apiKey` 快照保存到**用户目录** `~/.auto-review-v2/config.json`（终端输出自动打码、文件权限收紧，绝不写进技能包）。
3. 预检验证：
   ```bash
   python scripts/panel.py --list
   ```
   退出码为 `0` 即全部就绪：`self` 显示「主模型自审（标识：kimi-k3.2-flash）」，`model-a` 和 `model-b` 均显示「可用」。之后引用技能或直接跑 `jury.py` / `shard.py` 流程，**不需要再传任何额外配置参数**。

### 查看本机可用官方模型 ID（想换外席模型看这里）

`--from-codebuddy` 的参数必须与 `models.json` 里的 `id` **完全一致（大小写敏感）**。用下面命令安全列出本机可用模型（只打印 ID 与名称，不输出 Key）：

```bash
python -c "import json,pathlib; [print(m['id'], '|', m.get('name','')) for m in json.loads((pathlib.Path.home()/'.codebuddy/models.json').read_text(encoding='utf-8')).get('models',[])]"
```

- 本机常见官方接入模型除了 `deepseek-v4.1-flash-1214` 和 `Hy4-Flash`，还可能有 `GLM-5.3-Flash`、`qwen3.8-flash`、`spark-x2.6` 等（以你本机列表为准）。可以把 `model-a` / `model-b` 换成其中任意两个不同厂商系列模型，只要外席彼此不同且与主模型不同即可。
- 注意：**本地网关模型列表里不一定上架了 Kimi-K3.2-Flash**，所以不要强行 `--from-codebuddy kimi-k3.2-flash`；把 Kimi-K3.2-Flash 放在对话窗口主模型自审席，正好绕开这个限制。

### 备选：免落盘明文 Key 的 `--config-file` 方式

如果不希望把网关令牌快照写进 `~/.auto-review-v2/config.json`，可以用 `"provider": "codebuddy-models"` 配置文件（每次运行时动态读取 `~/.codebuddy/models.json` 里的最新地址与 Key）。下面是一份完整无密钥示例，**直接把它保存为当前工作区的 `arv2-official.config.json`**（`<SKILL_DIR>` 替换为本技能 `SKILL.md` 所在目录）：

```json
{
  "seats": [
    { "seat": "self", "kind": "in-session" },
    { "seat": "model-a", "provider": "codebuddy-models", "model": "deepseek-v4.1-flash-1214", "max_tokens": "max" },
    { "seat": "model-b", "provider": "codebuddy-models", "model": "Hy4-Flash", "max_tokens": "max" }
  ],
  "max_concurrency": 6,
  "timeout_sec": 180,
  "task_deadline_sec": 360
}
```

然后在当前工作区执行：

```bash
python <SKILL_DIR>/scripts/panel.py --prompt-file review-prompt.md \
  --config-file arv2-official.config.json \
  --self-seat self --self-file self/stage1.md --wait-self-sec 900
```

> 注意：`--config-file` 只对当前这条 `panel.py` 命令生效。跑 **A-分片**（`shard.py` 生成的 `tasks.json` 引用席位名 `model-a`/`model-b`）时，请先执行上面的 `--setup-seat` 导入，后续断点续跑才能自动找到外席接口。模式 B 的 `tasks.json` 里也可以直接给任务写 `"model": "deepseek-v4.1-flash-1214"`，命中 `models.json` 时会自动接入本地网关，无需预配。

### 这套配置的三个实用避坑点

- **网关令牌刷新**：导入相当于保存了当时的网关地址与令牌快照。若之后报 `HTTP 401` 或连接拒绝，先确认 WorkBuddy 客户端在线，再重跑一次上面两条 `--setup-seat ... --from-codebuddy ...` 命令刷新即可。
- **推理模型输出预算**：DeepSeek-V4.1 与 Hy4 都是推理模型，思考（reasoning）过程也消耗输出 token。默认 `max_tokens: "max"` 会自动取模型上限并受 `max_tokens_cap`（默认 65536）封顶，无需改动。若手动设数字，常规三审建议 **≥ 32768**；分片模式单批默认 `8192`（投票批 `6144`），若某批因思考过长触发截断（`finish_reason=length`），调大 `--shard-max-tokens 16384` 或 `--batch-max-tokens` 后带 `--resume` 只补失败分片即可，不要整批重跑。

---

## 方式一：命令行一次配置（推荐，写入用户目录而非技能目录）

在技能目录下执行（`python` 在 macOS/Linux 上通常是 `python3`）：

```bash
python scripts/panel.py --setup-seat model-a --base-url https://api.deepseek.com/v1 --model <模型ID> --api-key-env DEEPSEEK_API_KEY
python scripts/panel.py --setup-seat model-b --base-url https://api.moonshot.cn/v1 --model <模型ID> --api-key-env MOONSHOT_API_KEY
```

然后在运行前设置对应的环境变量（Windows PowerShell 示例）：

```powershell
$env:DEEPSEEK_API_KEY = "你的 Key"
$env:MOONSHOT_API_KEY = "你的 Key"
```

如果不想设环境变量，也可以直接保存 Key 到用户目录（会写入 `~/.auto-review-v2/config.json`，不会写进技能包，输出也会打码）：

```bash
python scripts/panel.py --setup-seat model-a --base-url <接口地址> --model <模型ID> --api-key <你的Key>
```

如果本机装有 CodeBuddy IDE 并已在 `~/.codebuddy/models.json` 配好自定义模型，可直接导入：

```bash
python scripts/panel.py --setup-seat model-a --from-codebuddy <models.json里的模型id>
```

## 方式二：环境变量覆盖（免写配置文件，适合临时或 CI）

默认席位的环境变量名规则为 `ARV2_<席位名大写、横线换下划线>_<字段>`：

- 第一外审席 `model-a`：`ARV2_MODEL_A_BASE_URL`、`ARV2_MODEL_A_MODEL`、`ARV2_MODEL_A_API_KEY`
- 第二外审席 `model-b`：`ARV2_MODEL_B_BASE_URL`、`ARV2_MODEL_B_MODEL`、`ARV2_MODEL_B_API_KEY`

## 方式三：直接编辑用户配置文件

路径：Windows 为 `%USERPROFILE%\.auto-review-v2\config.json`，macOS/Linux 为 `~/.auto-review-v2/config.json`（可用环境变量 `ARV2_USER_CONFIG` 指定别的路径）。

`seats` 支持对象字典写法（也支持数组写法）：

```json
{
  "seats": {
    "model-a": {
      "base_url": "https://api.deepseek.com/v1",
      "model": "<模型ID>",
      "api_key_env": "DEEPSEEK_API_KEY",
      "max_tokens": "max",
      "timeout_sec": 600
    },
    "model-b": {
      "base_url": "<第二个接口地址>",
      "model": "<模型ID>",
      "api_key": "<也可直接写Key，但更推荐用 api_key_env>",
      "max_tokens": "max",
      "timeout_sec": 600
    }
  }
}
```

单次运行临时换一套席位配置（不动用户目录）：加 `--config-file <json路径>`。`jury.py` 的 `--seats` 需与 `panel.py` 的席位名保持一致（默认都是 `self,model-a,model-b`；`jury.py` 也可用环境变量 `ARV2_SEATS` 改默认席位）。

## 超时、重试与并发预算（防卡死参数，v1.1.0 起默认生效）

单席任务如果接口慢或服务器挂着不出结果，现在的默认行为是**快速判失败、可断点续跑**，而不是一卡卡半小时。相关参数可写在 `config.json` 顶层、`seats` 单席、用户配置文件，或对应的环境变量里：

| 参数 | 默认值 | 含义 | 环境变量覆盖（以 model-a 为例） |
|---|---|---|---|
| `timeout_sec` | `180` | 单次 HTTP socket 空闲超时秒数（连接/读阻塞超过这么久无数据就抛超时） | `ARV2_MODEL_A_TIMEOUT_SEC` |
| `task_deadline_sec` | `360` | 单个任务总硬墙钟预算秒数（含内部重试）。响应体分块读取，每块检查截止时间；到期直接判失败、不再重试 | `ARV2_MODEL_A_TASK_DEADLINE_SEC` |
| `max_net_retries` | `1` | 网络异常或 HTTP 429 / 5xx 最多额外重试次数（即最多尝试 2 次，每次 2s 起步退避且退避不超剩余预算） | 可在席位配置里写 `"max_net_retries": 2` |
| `max_total_attempts` | `4` | 单次任务含参数自动修正重发在内的总尝试次数上限（参数修正最多 2 次） | 席位配置 `"max_total_attempts"` |
| `max_concurrency` | `6` | `panel.py` 同时发出的最大并发请求数，防几十上百分片同时打爆服务商限流 | CLI `--max-concurrency` |
| `heartbeat_sec` | `15` | 运行中每隔多少秒往 stderr 打一次 `[心跳]` 进度（含已完成数和各任务已跑秒数）；`0` 关闭周期心跳 | CLI `--heartbeat-sec` |

**CLI 临时覆盖参数**（对本次 `panel.py` 运行生效，不改配置文件）：
- `--timeout-sec <秒>`：覆盖单次空闲超时；
- `--hard-timeout-sec <秒>`：覆盖单任务总硬墙钟预算；
- `--max-tokens <数值或 max>`：覆盖本次所有任务的输出预算（例如单文件大审改用 `16384`，分片默认已在 tasks 里设 `8192`）；
- `--resume`（`--tasks-json` 模式，或 `--retry-failed`）：只补跑未完成、失败、截断或 prompt/system/文件哈希变化的分片，**直接重跑同一条命令就能接着跑**。

> 运行中你随时可以中断（Ctrl-C）：每完成一单脚本已原子更新 `summary.json` 并写好 `.md`，中断时也会保存进度并返回退出码 `130`，稍后加 `--resume` 不会重复消耗已跑完分片的 API 费用。

## 大项目分片与分批参数（配合 `shard.py`）

| 参数 / 位置 | 默认值 | 说明 |
|---|---|---|
| `shard.py build --shard-chars` | `60000` | 每片最大字符预算（中文+代码混合约 2–4 万 tokens）。若模型上下文较小（如 32K），建议调到 `20000~30000` |
| `shard.py build --shard-max-tokens` | `8192` | 单分片 API 输出预算，防止模型一片写几万 token；同时提示词限制每片最多 12 条重点发现 |
| `shard.py build --max-file-kb` | `512` | 单文件超过该 KB 视为大生成物跳过并记入 `manifest.json` 的 `skipped_files` |
| `shard.py build --overlap-lines` | `15` | 单个超大文件跨片切分时相邻两片重叠的上下文行数（保留原始行号） |
| `jury.py build-jury-prompt --batch-size` | 不设则单份 | 设 `15` 时每批 15 条议题，生成批次 prompt、`tasks.json` 和 `manifest.json` |
| `jury.py build-jury-prompt --context-chars` | 单份默认 `0`（全文）；分批默认 `60000` | 只从材料里抽议题涉及的文件行号 ±25 行窗口。证据不足的议题模型应投 `存疑`（存疑永不自动放行） |
| `jury.py` 分批 `--batch-max-tokens` | 投票批 `6144`；直白重审批 `8192` | 单批 API 输出预算（兼容推理模型 reasoning 消耗，同时防止单批生成过长拖慢整批） |
| `jury.py build-delib-prompt --batch-size` / `--context-chars` | 同上 | 每个未放行重审批次都带「禁止回退清单」+ 当前代码相关片段（默认不叠旧代码全文） |

## 接口兼容与高级参数说明

- **`base_url` 写法**：支持填到 `.../v1`、填完整 `.../v1/chat/completions`，或填带路径前缀的兼容地址（如 `https://dashscope.aliyuncs.com/compatible-mode/v1`）。若只填域名根地址会自动补 `/v1/chat/completions`。
- **`max_tokens: "max"`**：取 `/models` 元数据里的 `max_output_tokens` 与 `max_tokens_cap`（默认 65536，防止个别网关返回虚高元数据）的较小值；元数据拿不到时用 `max_tokens_fallback`（默认 32768）。如果接口报“超过最大 token 上限”或提示用 `max_completion_tokens`，脚本会**自动按提示降额或换参数重试**（在总尝试次数预算内），并在结果 `param_adjustments` 里记录。
- **推理模型正文为空**：部分推理模型（reasoning）会先消耗大量输出 token 做思考，`max_tokens` 太小会导致正文为空或 `finish_reason=length`。若仍截断，会在 `<out_dir>/<标签>.partial.md` 存下半截文本，正式结果不算成功；建议用 `shard.py` 缩小每片规模或单独给该任务提高 `max_tokens` 后用 `--resume` 补跑。
- **代理/网关模型名映射**：脚本默认按“模型族名”防静默回退（例如请求 `deepseek-...` 却返回 `spark-...` 会判 `fallback` 丢弃结果，而同族别名/带日期后缀不会误伤）。若你用的是 Azure 部署名或自定义别名，返回名与请求名不同，可在该席加 `"accept_returned": ["你的返回模型名"]` 加白名单，或设 `"strict_model_match": true` 强制严格一致。
- **不支持 `temperature` 的模型**：若接口 400 提示不支持 `temperature`，脚本会自动去掉该参数重试并记录（占用一次 `max_total_attempts` 预算）。

## 预检与排错

跑正式流程前先预检：

```bash
python scripts/panel.py --list
```

- 全部可用退出码为 `0`；有席位不可用退出码为 `2`，并打印具体缺什么。
- 常见错误：
  - `HTTP 401`：Key 错或没读到环境变量（确认子进程能读到该环境变量，或用 `--setup-seat` 写入用户配置）。
  - `HTTP 404`：`base_url` 路径不对或模型名在该服务商不存在，核对服务商文档的接入地址与模型 ID。
  - `HTTP 429`：触发限流；先降低 `--max-concurrency`（如降到 3），脚本会自动重试 1 次，仍失败可用 `--resume` 稍后补跑失败分片。
  - 超时/硬截止错误（`超过任务硬截止预算`）：该分片或批次太久没跑完。若是分片太大，用更小的 `--shard-chars` 重新分片；若只是网络抖动，直接重跑带 `--resume` 的命令。
  - `unavailable`：席位配置缺失，预检阶段就会列出，不会傻等超时。
