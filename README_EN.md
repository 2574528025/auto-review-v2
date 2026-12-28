# auto-review-v2 (自动审查v2)

<p align="center">
  <img src="assets/icon.png" alt="auto-review-v2 icon" width="128" />
</p>

> A multi-model cross-review and gated-modification skill for [WorkBuddy](https://www.workbuddy.cn/).
> The current in-session LLM plus two user-configured OpenAI-compatible models review in parallel, findings are merged with coverage auditing, only unanimous (3/3) fixes are applied after backup, rejected items get plain-language re-deliberation on the latest code, and final changes follow explicit human sign-off.

中文主文档：[README.md](README.md) · License: [MIT](LICENSE) · Python: **3.10+** (zero third-party dependencies for the runner)

## Why it exists

Asking three models to review the same code at once is easy; making their output safe to act on is not. `auto-review-v2` adds hard engineering gates around that idea:

- **True overlap**: `self` (the session's main model, any model family) writes its review while `model-a` and `model-b` API calls run concurrently. Self-review files are collected byte-for-byte before any peer output is read.
- **Zero-dependency HTTP runner** (`scripts/panel.py`, Python standard library `urllib`): works with any OpenAI-compatible `/v1/chat/completions` endpoint (DeepSeek, Moonshot, OpenAI, Azure-compatible gateways, local proxies, etc.).
- **Truncation & fallback protection**: `finish_reason=length` is marked `truncated` (saved as `.partial.md`, never counted as a valid review). Silent model fallback (requesting family A, receiving unrelated family B) is rejected unless whitelisted via `accept_returned`.
- **Safe retry**: `--retry-failed` reuses a previous `ok` result only when prompt/system hashes match; stale `.md` files from failed seats are moved to `_stale/`.
- **Merge coverage audit**: every raw finding gets an ID (`A01`, `B01`, ...). Unaccounted findings or missing seats cause `merge` to exit with code `3` unless explicitly waived with written reasons.
- **Strict unanimous gating**: `tally-jury` requires all 3 seats to return valid, non-conflicting votes (`safe_to_modify=true`), and each item is auto-approved only if all 3 vote `存在:是` + `可行:是`. Anything else stays untouched.
- **Anti-revert deliberation**: Stage 3 re-reviews unapproved items using `--current-source` (code *after* approved fixes) plus a do-not-revert list, so reviewers don't accidentally suggest rolling back a security fix.
- **Human decision loop**: `record-decisions` validates IDs and unambiguous instructions before emitting `decisions.json`. No automatic infinite re-review loop.
- **Anti-stall dual timeouts & bounded retries (v1.1.0)**: `timeout_sec` (default 180s, socket idle) plus `task_deadline_sec` (default 360s, hard wall-clock budget per task *including retries*, CLI `--hard-timeout-sec`). Response bodies are read in chunks with deadline checks, so a server trickling one byte at a time cannot hang a seat. Default 429/5xx retries drop to 1, total attempts cap at 4, and backoff sleeps are bounded by the remaining budget.
- **Bounded concurrency, live heartbeat & crash-safe resume (v1.1.0)**: `--max-concurrency` (default 6) prevents thread storms / 429 cascades; stderr prints `[提交]`, `[完成 x/y]` and periodic `[心跳]` showing real running vs queued counts; `summary.json` is atomically updated after every finished task; Ctrl-C exits with code `130` without losing completed work, and `--resume` re-runs only failed/missing or hash-changed tasks.
- **Native sharding for huge repos (v1.1.0)**: `scripts/shard.py` packs source files (FFD bin-packing, line-preserving overlapping chunks for huge single files) into shards `S001..`, generates parallel API tasks, and `collect` bridges results back into standard `<seat>.md` + `summary.json` inputs for `jury.py`. Incomplete shards/batches are marked `partial` (exit `3`) and **never** pass coverage, vote, or final-report gates. Jury voting and plain-language deliberation also support `--batch-size` with relevant-line context windows (`--context-chars`) instead of stuffing the entire repository into every prompt, and the SOP caps catch-up retries at 2 rounds.

## Install (manual from GitHub)

1. Copy `auto-review-v2/` from this repository into `~/.workbuddy/skills/auto-review-v2/` (Windows: `%USERPROFILE%\.workbuddy\skills\auto-review-v2\`).
2. Optional belt-and-suspenders manual-only setting in `~/.workbuddy/settings.json`:
   ```json
   { "skillOverrides": { "auto-review-v2": "user-invocable-only" } }
   ```
   The key must match frontmatter `name: auto-review-v2`.
3. Start a new WorkBuddy chat and invoke the skill manually from the **+ → Skills** menu (displayed as **自动审查v2**). It never triggers passively (`disable-model-invocation: true`).

## Configure external model seats

### Recommended: Zero third-party API keys (use WorkBuddy's built-in models only)

You do not need to buy or apply for external DeepSeek / Moonshot / Tencent API keys. With the chat window main model set to **Kimi-K3.2-Flash** (`kimi-k3.2-flash`), the `self` seat runs in-session (0 external API), and the two external seats import directly from WorkBuddy's officially connected models via `~/.codebuddy/models.json`:

```bash
# Keep the WorkBuddy client running (its local model gateway must be online).
# 1. Select Kimi-K3.2-Flash as the chat model in the WorkBuddy chat window.
# 2. Import the two external seats from ~/.codebuddy/models.json:
python scripts/panel.py --setup-seat model-a --from-codebuddy deepseek-v4.1-flash-1214
python scripts/panel.py --setup-seat model-b --from-codebuddy Hy4-Flash
python scripts/panel.py --list   # exit code 0 = all three seats ready
```

This gives you a **Kimi + DeepSeek + Hy4** three-model jury consuming only WorkBuddy official model/session quotas. IDs are case-sensitive and must match `~/.codebuddy/models.json` (alternatives on the gateway may include `GLM-5.3-Flash` or `qwen3.8-flash`). To avoid writing a gateway token snapshot into `~/.auto-review-v2/config.json` when invoking `panel.py` directly, use `--config-file examples/config-workbuddy-official.example.json` (`provider: "codebuddy-models"` reads `models.json` dynamically on every run). Full notes are in [auto-review-v2/references/configuration.md](auto-review-v2/references/configuration.md).

### Configure third-party OpenAI-compatible API keys (optional)

```bash
cd ~/.workbuddy/skills/auto-review-v2

python scripts/panel.py --setup-seat model-a \
  --base-url https://api.deepseek.com/v1 \
  --model <model-id> \
  --api-key-env DEEPSEEK_API_KEY

python scripts/panel.py --setup-seat model-b \
  --base-url https://api.moonshot.cn/v1 \
  --model <model-id> \
  --api-key-env MOONSHOT_API_KEY

export DEEPSEEK_API_KEY=... MOONSHOT_API_KEY=...   # PowerShell: $env:DEEPSEEK_API_KEY="..."
python scripts/panel.py --list
```

Config resolution order: CLI overrides / `--config-file` > environment variables (`ARV2_<SEAT>_BASE_URL`, `ARV2_<SEAT>_MODEL`, `ARV2_<SEAT>_API_KEY`) > user config `~/.auto-review-v2/config.json` (path overridable via `ARV2_USER_CONFIG`) > bundled `config.json` defaults.
Full options (including importing CodeBuddy's `~/.codebuddy/models.json` via `--from-codebuddy`, `max_tokens: "max"` capping and automatic parameter-retry handling) are documented in [auto-review-v2/references/configuration.md](auto-review-v2/references/configuration.md).

## Parallel task fan-out (Mode B)

Beyond code review, `panel.py --tasks-json tasks.json --resume --max-concurrency 6` fans out arbitrary independent tasks to multiple models concurrently (or mixes API tasks with in-session `self` tasks). See [examples/tasks-parallel.example.json](examples/tasks-parallel.example.json).

For repos larger than ~120k characters or 30 files, use the sharded pipeline (`shard.py build` → `panel.py --tasks-json` in background + main model writing `self_shards/Sxxx.md` → `shard.py collect` → `jury.py merge` → batched `build-jury-prompt` / `build-delib-prompt` with `shard.py collect --kind votes` / `--kind delib`). Every batch uses a small `max_tokens` budget (8192 / 4096 / 8192) so a single slow generation cannot stall the run.

## Tests

```bash
python tests/offline_tests.py
python tests/large_project_tests.py
python -m pip install pyyaml && python tests/preflight_check.py
```

## Privacy & disclaimer

Reviewed code is sent over HTTPS to the model providers *you* configure. The skill never modifies files outside the review target without backing them up first, but automated review is not a substitute for human code review and tests. Licensed under the [MIT License](LICENSE).
