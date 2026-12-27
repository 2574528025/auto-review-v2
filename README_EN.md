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

## Install (manual from GitHub)

1. Copy `auto-review-v2/` from this repository into `~/.workbuddy/skills/auto-review-v2/` (Windows: `%USERPROFILE%\.workbuddy\skills\auto-review-v2\`).
2. Optional belt-and-suspenders manual-only setting in `~/.workbuddy/settings.json`:
   ```json
   { "skillOverrides": { "auto-review-v2": "user-invocable-only" } }
   ```
   The key must match frontmatter `name: auto-review-v2`.
3. Start a new WorkBuddy chat and invoke the skill manually from the **+ → Skills** menu (displayed as **自动审查v2**). It never triggers passively (`disable-model-invocation: true`).

## Configure external model seats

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

Beyond code review, `panel.py --tasks-json tasks.json` fans out arbitrary independent tasks to multiple models concurrently (or mixes API tasks with in-session `self` tasks). See [examples/tasks-parallel.example.json](examples/tasks-parallel.example.json).

## Tests

```bash
python tests/offline_tests.py
python -m pip install pyyaml && python tests/preflight_check.py
```

## Privacy & disclaimer

Reviewed code is sent over HTTPS to the model providers *you* configure. The skill never modifies files outside the review target without backing them up first, but automated review is not a substitute for human code review and tests. Licensed under the [MIT License](LICENSE).
