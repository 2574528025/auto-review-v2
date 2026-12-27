# 示例说明

## 文件

- `vulnerable_target.py`：故意预埋了 5 类典型问题的演示代码（SQL 拼接注入、`os.system` 命令注入、路径穿越未校验、`open()` 未关闭句柄导致异常泄漏风险、浮点算钱与常数口径问题）。
  - 在本技能的真实端到端测试中，三个模型能发现这些问题；合并后前 5 个安全/资源议题通常可拿到全票放行，浮点算钱（涉及 `+0.1` 业务常数含义不明）经常被拦为未放行并进入大白话重审，非常适合用来体验“3:0 才放行”和防回退机制。
- `tasks-parallel.example.json`：模式 B（通用多任务并行）配置示例。
  - 第 1 项用 `seat` 指定已配置席位；
  - 第 2 项用 `prompt_file` 直接读取文件全文当提示词（路径相对于你运行命令时的工作目录，示例默认在仓库根目录执行）；
  - 第 3 项演示临时指定 `base_url` + `model` + `api_key_env`，不依赖预设席位（JSON 中 `<...>` 占位文字请替换成真实模型 ID 再运行）。

## 试跑模式 B

在仓库根目录执行：

```bash
python auto-review-v2/scripts/panel.py \
  --config-file <你的席位配置.json> \
  --tasks-json examples/tasks-parallel.example.json \
  --out-dir e2e-output/parallel-demo
```

## 试跑完整三阶段

推荐直接在 WorkBuddy 对话里手动引用「自动审查v2」技能，把 `examples/vulnerable_target.py` 交给它说：“用自动审查v2 审一下这个文件”。主模型会自动执行自审落盘、拉起外审并发、合并覆盖审计、三席投票、备份与放行修改、未放行大白话重审，最后停下来等你拍板。
