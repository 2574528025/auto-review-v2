#!/usr/bin/env python3
"""「自动审查v2 / auto-review-v2」通用并行调度引擎（纯 Python 标准库，无需 pip 安装依赖）。

两种核心用法：
1) 三席模式（1 个主模型自审席 + 2 个可自配 OpenAI 兼容 API 席）：
   --prompt-file <md> --out-dir <dir> --self-seat self --self-file <self.md> --wait-self-sec 600
2) 通用多任务并行模式（支持 --resume 分片断点续跑）：
   --tasks-json tasks.json --out-dir <dir> [--resume] [--max-concurrency 6]

大项目/超长任务防卡死机制：
- 双超时：socket 空闲超时 timeout_sec（默认 180s）+ 单任务硬墙钟预算 task_deadline_sec（默认 360s）。
  响应体按 read1 分块读取并逐块检查硬截止时间，杜绝「服务器慢慢滴字节导致永不超时」。
- 收敛重试：默认 max_net_retries=1、max_total_attempts=4，重试前必须确认剩余预算足够，绝不连环重试半小时。
- 并发限流：--max-concurrency（默认 6）封顶同时发出的请求数，避免几十上百任务同时打爆限流（429 风暴）。
- 全程可见与断点落盘：启动/完成/周期心跳实时写 stderr（flush）；每完成一单立即写 .md 并原子更新 summary.json，
  Ctrl-C 中断也不丢已完成进度；--resume / --retry-failed 只补未完成或哈希变化的分片。

质量与安全硬保证：
- max_tokens="max" 先探测 /models 元数据并封顶 max_tokens_cap；遇 API 报上限超限自动降额/换参重试。
- 截断不算成功：finish_reason == "length" 判 truncated，半截正文存 .partial.md，不写正式结果。
- 自审不冒充：任何会话主模型都可以担任自审席，结果如实记录真实主模型标识。
- 防串台：复用仅在 prompt/system_prompt 哈希与落盘文件 sha256 一致时生效。
- 防静默回退：返回模型与请求模型族明显不符判 fallback 不予采用。
"""
import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SKILL_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = SKILL_DIR / "config.json"
MASK = re.compile(r"(sk-[A-Za-z0-9_\-]{6,}|Bearer\s+[^\s\"']+)", re.I)
_HTTP_LOCAL = threading.local()
DEFAULT_IDLE_TIMEOUT = 180.0
DEFAULT_TASK_DEADLINE = 360.0


def log_progress(msg: str):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def mask(text: str, secret: str = "") -> str:
    s = str(text or "")
    if secret and len(secret) >= 6:
        s = s.replace(secret, "***")
    return MASK.sub("***", s)


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _atomic_write_json(path: Path, obj: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def user_config_file() -> Path:
    custom = os.environ.get("ARV2_USER_CONFIG", "").strip()
    if custom:
        return Path(custom).expanduser()
    return Path.home() / ".auto-review-v2" / "config.json"


def normalize_endpoint(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    if u.endswith("/chat/completions"):
        return u
    path_part = re.sub(r"^https?://[^/]+", "", u)
    if path_part:
        return u + "/chat/completions"
    return u + "/v1/chat/completions"


def _seat_overrides_to_dict(raw) -> dict:
    if isinstance(raw, dict):
        return {k: dict(v) for k, v in raw.items() if isinstance(v, dict)}
    if isinstance(raw, list):
        return {s["seat"]: dict(s) for s in raw if isinstance(s, dict) and s.get("seat")}
    return {}


def merge_seat_override(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if v is not None and v != "":
            out[k] = v
        elif k in ("base_url", "model", "api_key_env") and v == "":
            out[k] = v
    return out


def env_prefix(seat_name: str) -> str:
    return "ARV2_" + re.sub(r"[^A-Za-z0-9]", "_", seat_name).upper() + "_"


def load_effective_config(cli_config: str = "") -> dict:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    ordered = {}
    for s in cfg.get("seats", []):
        ordered[s["seat"]] = dict(s)

    layers = []
    upath = user_config_file()
    if upath.is_file():
        try:
            layers.append(json.loads(upath.read_text(encoding="utf-8")))
        except Exception as e:
            print(f"[警告] 用户配置文件解析失败（{upath}）：{e}，已忽略该文件", file=sys.stderr)
    if cli_config:
        cp = Path(cli_config).expanduser()
        layers.append(json.loads(cp.read_text(encoding="utf-8")))

    for layer in layers:
        for k, v in layer.items():
            if k != "seats":
                cfg[k] = v
        for name, ov in _seat_overrides_to_dict(layer.get("seats")).items():
            ordered[name] = merge_seat_override(ordered.get(name, {"seat": name}), ov)

    # 环境变量覆盖
    for name in list(ordered.keys()):
        pre = env_prefix(name)
        env_map = {
            "base_url": os.environ.get(pre + "BASE_URL", ""),
            "api_key": os.environ.get(pre + "API_KEY", ""),
            "api_key_env": os.environ.get(pre + "API_KEY_ENV", ""),
            "model": os.environ.get(pre + "MODEL", ""),
        }
        for k, v in env_map.items():
            if v:
                ordered[name][k] = v
        if os.environ.get(pre + "MAX_TOKENS"):
            raw_mt = os.environ[pre + "MAX_TOKENS"].strip()
            ordered[name]["max_tokens"] = raw_mt.lower() if raw_mt.lower() == "max" else int(raw_mt)
        if os.environ.get(pre + "TIMEOUT_SEC"):
            ordered[name]["timeout_sec"] = float(os.environ[pre + "TIMEOUT_SEC"])
        if os.environ.get(pre + "TASK_DEADLINE_SEC"):
            ordered[name]["task_deadline_sec"] = float(os.environ[pre + "TASK_DEADLINE_SEC"])

    cfg["seats"] = list(ordered.values())
    cfg["_user_config_path"] = str(upath)
    return cfg


def load_models_json() -> dict:
    p = Path.home() / ".codebuddy" / "models.json"
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return {m.get("id"): m for m in data.get("models", []) if isinstance(m, dict)}


def http_get_json(url: str, headers: dict, timeout: float):
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            return None
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _tune_sock_timeout(resp, seconds: float):
    if seconds <= 0:
        return
    for path in (("fp", "raw", "_sock"), ("fp", "_sock"), ("fp", "fp", "raw", "_sock")):
        try:
            obj = resp
            for attr in path:
                obj = getattr(obj, attr)
            obj.settimeout(seconds)
            return
        except Exception:
            continue


def _read_body_with_deadline(resp, idle_timeout: float, deadline: float | None, max_bytes: int = 64 * 1024 * 1024) -> str:
    """分块读取响应体，逐块检查硬墙钟截止时间，防止服务器慢滴字节造成无限挂起。"""
    chunks = []
    total = 0
    read1 = getattr(resp, "read1", None)
    while True:
        now = time.time()
        if deadline is not None and now >= deadline:
            raise TimeoutError("响应传输超过任务硬截止预算（task_deadline_sec 到期）")
        rem = idle_timeout if deadline is None else max(1.0, min(idle_timeout, deadline - now))
        _tune_sock_timeout(resp, rem)
        buf = read1(65536) if callable(read1) else resp.read(65536)
        if not buf:
            break
        chunks.append(buf)
        total += len(buf)
        if total > max_bytes:
            raise ValueError(f"响应体超过大小上限 {max_bytes // (1024 * 1024)}MB，已中止读取")
    return b"".join(chunks).decode("utf-8", errors="replace")


def http_post_json(url: str, payload: dict, headers: dict, timeout: float):
    """保持 (url, payload, headers, timeout) 四参数签名兼容；硬截止时间通过线程局部变量 _HTTP_LOCAL.deadline 传入。"""
    deadline = getattr(_HTTP_LOCAL, "deadline", None)
    rem = timeout if deadline is None else max(1.0, min(float(timeout), deadline - time.time()))
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=rem) as resp:
            raw = _read_body_with_deadline(resp, float(timeout), deadline)
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = None
            return resp.status, parsed, raw
    except urllib.error.HTTPError as e:
        try:
            raw = _read_body_with_deadline(e, min(float(timeout), 30.0), deadline)
        except Exception:
            raw = ""
        finally:
            e.close()
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
        return e.code, parsed, raw


_GW_CACHE: dict[str, dict | None] = {}
_GW_LOCK = threading.Lock()


def gateway_model_meta(endpoint: str, key: str) -> dict | None:
    """探测 /models 元数据。失败返回 None（不作为不可用理由），缓存避免重复探测拖慢大量分片任务。"""
    base = endpoint[:-len("/chat/completions")] if endpoint.endswith("/chat/completions") else endpoint.rstrip("/")
    models_url = base.rstrip("/") + "/models"
    ck = f"{models_url}::{sha256_bytes(key.encode('utf-8'))[:8]}"
    with _GW_LOCK:
        if ck in _GW_CACHE:
            return _GW_CACHE[ck]
    meta = None
    try:
        obj = http_get_json(models_url, {"Authorization": f"Bearer {key}"}, 8)
        if isinstance(obj, dict) and isinstance(obj.get("data"), list):
            meta = {m["id"]: m for m in obj["data"] if isinstance(m, dict) and m.get("id")}
    except Exception:
        meta = None
    with _GW_LOCK:
        _GW_CACHE[ck] = meta
    return meta


def resolve_seat(seat: dict) -> dict:
    model = (seat.get("model") or "").strip()
    base = (seat.get("base_url") or "").strip()
    key = (seat.get("api_key") or "").strip()
    if not key and seat.get("api_key_env"):
        key = os.environ.get(seat["api_key_env"], "").strip()
    cb_out = None
    cb_ctx = None
    if seat.get("provider") == "codebuddy-models" and not base and model:
        entry = load_models_json().get(model) or {}
        if entry:
            base = entry.get("url", "") or ""
            if not key:
                key = entry.get("apiKey", "") or ""
            cb_out = entry.get("maxOutputTokens")
            cb_ctx = entry.get("maxInputTokens")
    info = {"seat": seat.get("seat", model), "model": model, "endpoint": normalize_endpoint(base),
            "key": key, "available": False, "reason": "", "self_review": False,
            "context_length": None, "max_output_tokens": None}

    missing = []
    if not model:
        missing.append("模型名 model")
    if not base:
        missing.append("接口地址 base_url")
    if not key:
        missing.append(f"API Key（设环境变量 {seat.get('api_key_env') or env_prefix(info['seat']) + 'API_KEY'} 或配置 api_key）")
    if missing:
        pre = env_prefix(info["seat"])
        info["reason"] = ("未配置" + "、".join(missing) + f"；可运行 panel.py --setup-seat {info['seat']} "
                         f"--base-url <地址> --model <模型名> --api-key-env <环境变量名> 完成一次配置，"
                         f"或直接设置 {pre}BASE_URL / {pre}API_KEY / {pre}MODEL")
        return info

    meta = gateway_model_meta(info["endpoint"], key)
    mmeta = (meta or {}).get(model, {}) if meta else {}
    info["context_length"] = mmeta.get("context_length") or seat.get("context_length") or cb_ctx
    info["max_output_tokens"] = mmeta.get("max_output_tokens") or seat.get("max_output_tokens") or cb_out
    if seat.get("strict_catalog_check") and meta is not None and model not in meta:
        info["reason"] = f"网关 /models 列表中未找到模型 {model}（已开启 strict_catalog_check）"
        return info
    info["available"] = True
    return info


def effective_max_tokens(seat: dict, info: dict, cfg: dict, override=None) -> int:
    raw = override if override is not None else seat.get("max_tokens", cfg.get("max_tokens", "max"))
    if isinstance(raw, str) and raw.lower() == "max":
        cap = int(info.get("max_output_tokens") or cfg.get("max_tokens_fallback", 32768))
        ceiling = int(seat.get("max_tokens_cap", cfg.get("max_tokens_cap", 65536)))
        return min(cap, ceiling)
    return int(raw)


def verify_self_identity(claim: str = "") -> tuple[bool, str, str]:
    """通用自审身份核验：任何当前主模型都可担任自审席，但须如实记录真实主模型标识、前后声明一致。"""
    env_id = os.environ.get("CODEBUDDY_CURRENT_MODEL_ID", "").strip()
    cl = (claim or "").strip()
    if env_id and cl and env_id.lower() != cl.lower():
        return False, f"环境变量模型 {env_id} 与 --self-model-claim 声明的 {cl} 不一致，拒绝自审收编", ""
    eff = env_id or cl or "in-session-model"
    src = "环境变量" if env_id else ("主调度声明" if cl else "未提供具体模型 ID")
    return True, f"会话主模型自审（标识：{eff}，依据：{src}）", eff


def wait_self_file(self_file: Path, timeout_sec: float, seat_name: str, model: str, identity_note: str = "") -> dict:
    t0 = time.time()
    deadline = t0 + timeout_sec
    while time.time() < deadline:
        try:
            if self_file.is_file() and self_file.stat().st_size > 0:
                b1 = self_file.read_bytes()
                time.sleep(0.6)
                if self_file.is_file():
                    b2 = self_file.read_bytes()
                    if b1 == b2 and b2.decode("utf-8").strip():
                        return {"seat": seat_name, "model": model, "status": "ok",
                                "latency_ms": int((time.time() - t0) * 1000),
                                "returned_model": "in-session", "error": "",
                                "_bytes": b2, "file": "", "identity_note": identity_note,
                                "source": "in-session-self-review"}
        except Exception:
            pass
        time.sleep(0.4)
    return {"seat": seat_name, "model": model, "status": "error", "latency_ms": int((time.time() - t0) * 1000),
            "returned_model": "", "file": "", "_bytes": b"", "source": "in-session-self-review",
            "error": f"等待主模型自审文件超时或内容为空（>{timeout_sec}s）：{self_file}"}


def model_family(m: str) -> str:
    parts = re.split(r"[^a-z0-9]+", (m or "").lower())
    return parts[0] if parts and parts[0] else ""


def call_model(seat: dict, info: dict, system_prompt: str, prompt: str, cfg: dict, overrides: dict | None = None) -> dict:
    ov = overrides or {}
    started = time.time()
    result = {"seat": info["seat"], "model": info["model"], "status": "error",
              "latency_ms": 0, "returned_model": "", "content": "", "error": "", "file": ""}
    seat_max_tokens = effective_max_tokens(seat, info, cfg, ov.get("max_tokens"))
    result["max_tokens"] = seat_max_tokens
    result["context_length"] = info.get("context_length")
    est_tokens = int((len(prompt) + len(system_prompt)) * 0.85)
    result["est_input_tokens"] = est_tokens
    if info.get("context_length") and est_tokens + seat_max_tokens > info["context_length"]:
        result["context_warning"] = (
            f"估算输入约 {est_tokens} tokens + max_tokens={seat_max_tokens} 可能接近或超出上下文窗口 "
            f"{info['context_length']}；不静默裁剪输入，建议减小 --shard-chars 分片预算")

    seat_timeout = float(ov.get("timeout_sec") or seat.get("timeout_sec") or cfg.get("timeout_sec") or DEFAULT_IDLE_TIMEOUT)
    hard_deadline = float(ov.get("task_deadline_sec") or seat.get("task_deadline_sec")
                          or cfg.get("task_deadline_sec") or max(DEFAULT_TASK_DEADLINE, seat_timeout + 120.0))
    hard_deadline = max(1.0, hard_deadline)
    deadline = started + hard_deadline
    result["task_deadline_sec"] = hard_deadline
    max_net_retries = int(ov.get("max_net_retries", seat.get("max_net_retries", cfg.get("max_net_retries", 1))))
    max_total_attempts = int(ov.get("max_total_attempts", seat.get("max_total_attempts", cfg.get("max_total_attempts", 4))))
    result["max_net_retries"] = max_net_retries

    payload = {
        "model": info["model"],
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": seat_max_tokens,
        "stream": False,
    }
    temp = seat.get("temperature", cfg.get("temperature", 0.2))
    if temp is not None:
        payload["temperature"] = temp
    if seat.get("extra_body") and isinstance(seat["extra_body"], dict):
        for k, v in seat["extra_body"].items():
            if k not in ("model", "messages", "stream"):
                payload[k] = v

    headers = {"Authorization": f"Bearer {info['key']}", "Content-Type": "application/json"}
    param_fixes = 0
    net_retries = 0
    attempts = 0
    dropped_temp = False
    swapped_completion_param = False

    while True:
        attempts += 1
        now = time.time()
        if attempts > max_total_attempts or now + 3 > deadline:
            result["latency_ms"] = int((time.time() - started) * 1000)
            result["attempts"] = attempts - 1
            if now + 3 > deadline and result["status"] != "ok":
                result["error"] = (f"超过任务硬截止预算 task_deadline_sec={int(hard_deadline)}s，停止重试"
                                   f"（最后状态/原因：{result['error'] or '响应超时'}）")
            else:
                result["error"] = f"达到单次任务最大尝试次数 max_total_attempts={max_total_attempts}（最后原因：{result['error']}）"
            return result

        try:
            _HTTP_LOCAL.deadline = deadline
            status, data, raw = http_post_json(info["endpoint"], payload, headers, seat_timeout)
            result["latency_ms"] = int((time.time() - started) * 1000)
            result["attempts"] = attempts
            if time.time() > deadline:
                result["status"] = "error"
                result["error"] = f"超过任务硬截止预算 task_deadline_sec={int(hard_deadline)}s（响应返回时已超期，不予采用）"
                return result
            if status != 200:
                result["error"] = f"HTTP {status}: {mask(raw[:400], info['key'])}"
                # 参数兼容自动修正（占一次尝试预算）：temperature 不支持 / max_tokens 超上限 / 需用 max_completion_tokens
                low = (raw or "").lower()
                if status in (400, 422) and param_fixes < 2:
                    if "max_tokens" in low and "max_completion_tokens" in low and not swapped_completion_param:
                        payload["max_completion_tokens"] = payload.pop("max_tokens", seat_max_tokens)
                        swapped_completion_param = True
                        param_fixes += 1
                        result.setdefault("param_adjustments", []).append("改用 max_completion_tokens 参数")
                        log_progress(f"  [参数调整] {info['seat']} 改用 max_completion_tokens 重发")
                        continue
                    if "temperature" in low and "temperature" in payload and not dropped_temp:
                        payload.pop("temperature", None)
                        dropped_temp = True
                        param_fixes += 1
                        result.setdefault("param_adjustments", []).append("去掉接口不支持的 temperature 参数")
                        log_progress(f"  [参数调整] {info['seat']} 去掉 temperature 重发")
                        continue
                    mt_key = "max_completion_tokens" if swapped_completion_param else "max_tokens"
                    cur_mt = int(payload.get(mt_key, seat_max_tokens))
                    if "max_tokens" in low or "max_completion_tokens" in low or "token" in low:
                        cand = None
                        mnum = re.search(r"(?:maximum|max|limit|at most|up to|<=|不超过)[^\d]{0,25}(\d{3,6})", low)
                        if mnum:
                            cand = int(mnum.group(1))
                        if not cand or cand >= cur_mt or cand < 1024:
                            cand = max(4096, cur_mt // 2)
                        if cand < cur_mt and cand >= 1024:
                            payload[mt_key] = cand
                            param_fixes += 1
                            result["max_tokens"] = cand
                            result.setdefault("param_adjustments", []).append(f"接口限制输出上限，自动将 max_tokens 调为 {cand}")
                            log_progress(f"  [参数调整] {info['seat']} max_tokens 降为 {cand} 重发")
                            continue
                if status == 429 or status >= 500:
                    if net_retries < max_net_retries and time.time() + 3 < deadline:
                        net_retries += 1
                        sleep_s = min(2.0 * net_retries, max(0.5, deadline - time.time() - 3))
                        log_progress(f"  [限流/服务端重试] {info['seat']} HTTP {status}，{sleep_s:.1f}s 后第 {net_retries}/{max_net_retries} 次补试")
                        time.sleep(sleep_s)
                        continue
                return result

            if not isinstance(data, dict):
                result["error"] = f"接口返回非 JSON 内容：{mask(raw[:200], info['key'])}"
                return result
            result["returned_model"] = str(data.get("model") or "")
            accept = seat.get("accept_returned", [])
            allowed_ret = [info["model"]] + list(accept)
            ret = result["returned_model"]
            mismatch = False
            if ret and ret not in allowed_ret:
                if seat.get("strict_model_match"):
                    mismatch = True
                elif model_family(ret) and model_family(info["model"]) and model_family(ret) != model_family(info["model"]):
                    mismatch = True
            if mismatch:
                result["status"] = "fallback"
                result["error"] = (f"请求模型 {info['model']}，实际返回模型 {ret}，疑似被网关静默替换，本次结果不计入"
                                   f"（若使用代理部署名映射，可在该席配置 accept_returned 白名单）")
                return result

            choices = data.get("choices") or []
            choice = choices[0] if choices else {}
            result["finish_reason"] = choice.get("finish_reason", "")
            usage = data.get("usage") or {}
            result["completion_tokens"] = usage.get("completion_tokens", 0)
            msg = choice.get("message") or {}
            content = msg.get("content", "")
            if isinstance(content, list):
                content = "\n".join(p.get("text", "") for p in content if isinstance(p, dict))
            if result["finish_reason"] == "length":
                result["status"] = "truncated"
                result["partial_content"] = content
                result["error"] = (f"输出被 max_tokens 截断（finish_reason=length，completion_tokens={result['completion_tokens']}，"
                                   f"已输出 {len(content)} 字符但不完整）；部分文本另存 .partial.md，未写入正式结果")
                return result
            if not content.strip():
                result["status"] = "error"
                hint = f"；completion_tokens={result['completion_tokens']}"
                if msg.get("reasoning_content"):
                    hint += "（有 reasoning_content 但正文为空，通常因推理耗尽输出预算）"
                result["error"] = "返回正文为空" + hint
                return result
            result["content"] = content
            result["status"] = "ok"
            return result
        except Exception as e:  # noqa: BLE001 - 网络/超时/JSON 等统一兜底
            result["latency_ms"] = int((time.time() - started) * 1000)
            result["attempts"] = attempts
            err_txt = mask(f"{type(e).__name__}: {str(e)}", info["key"])[:300]
            result["error"] = err_txt
            if net_retries < max_net_retries and time.time() + 5 < deadline and attempts < max_total_attempts:
                net_retries += 1
                sleep_s = min(2.0 * net_retries, max(0.5, deadline - time.time() - 3))
                log_progress(f"  [网络/超时重试] {info['seat']} {err_txt[:80]}，{sleep_s:.1f}s 后第 {net_retries}/{max_net_retries} 次补试")
                time.sleep(sleep_s)
                continue
            return result
        finally:
            _HTTP_LOCAL.deadline = None


def safe_name(text: str) -> str:
    return re.sub(r"[^\w.\-]+", "_", text).strip("_") or "seat"


def build_seat_plan(seat_cfgs: list[dict], self_seat: str, self_file: Path | None,
                    wait_self_sec: float, self_claim: str = "") -> tuple[list, list[str]]:
    plan, errors = [], []
    for sc in seat_cfgs:
        if self_seat and sc["seat"] == self_seat:
            ok_id, id_note, eff_model = verify_self_identity(self_claim)
            if not ok_id:
                errors.append(f"[{sc['seat']}] {id_note}")
                continue
            info = {"seat": sc["seat"], "model": eff_model, "available": True, "self_review": True,
                    "context_length": None, "max_output_tokens": None, "endpoint": "", "key": ""}
            if self_file and self_file.is_file():
                b = self_file.read_bytes()
                if not b.decode("utf-8", errors="replace").strip():
                    errors.append(f"[{sc['seat']}] 主模型自审文件为空：{self_file}")
                    continue
                plan.append(("self_ready", sc, info, {"bytes": b, "identity_note": id_note}))
            elif wait_self_sec > 0 and self_file:
                self_file.parent.mkdir(parents=True, exist_ok=True)
                plan.append(("self_wait", sc, info, {"identity_note": id_note}))
            else:
                errors.append(f"[{sc['seat']}] --self-file 不存在且未开启 --wait-self-sec：{self_file}")
            continue
        info = resolve_seat(sc)
        if info["available"]:
            plan.append(("api", sc, info, {}))
        else:
            plan.append(("unavailable", sc, info, {}))
    return plan, errors


class _RunInterrupted(Exception):
    def __init__(self, results_by_label: dict):
        super().__init__("interrupted")
        self.results_by_label = results_by_label


def _store_result_files(res: dict, out_dir: Path) -> dict:
    if "_bytes" not in res and "content" not in res and res.get("status") == "ok" and res.get("file") and Path(res["file"]).is_file():
        # 复用（reused）的历史结果已有落盘文件，不覆写、不改哈希
        return res
    raw_bytes = res.pop("_bytes", None)
    partial = res.pop("partial_content", None)
    label = res["seat"]
    if res["status"] == "ok":
        data = raw_bytes if raw_bytes is not None else res.get("content", "").encode("utf-8")
        path = out_dir / f"{safe_name(label)}.md"
        path.write_bytes(data)
        res["file"] = str(path.resolve())
        res["file_sha256"] = sha256_bytes(data)
    elif res["status"] == "truncated" and partial is not None:
        ppath = out_dir / f"{safe_name(label)}.partial.md"
        ppath.write_text(partial, encoding="utf-8")
        res["partial_file"] = str(ppath)
    res.pop("content", None)
    return res


def _execute_jobs(submit_specs: list, immediate: dict, out_dir: Path, max_workers: int,
                  heartbeat_sec: float, build_summary) -> tuple[dict, bool]:
    """通用执行器：先落盘即时结果，再按上限并发提交，实时心跳、每单完成即原子写 summary.json。支持 Ctrl-C 保留进度。"""
    t0 = time.time()
    out_dir.mkdir(parents=True, exist_ok=True)
    results_by_label: dict[str, dict] = {}
    futs: dict[cf.Future, tuple[str, float]] = {}
    total_count = len(submit_specs) + len(immediate)

    for label, res in immediate.items():
        results_by_label[label] = _store_result_files(dict(res), out_dir)
    if immediate:
        _atomic_write_json(out_dir / "summary.json", build_summary(list(results_by_label.values()), time.time() - t0))

    eff_workers = max(1, min(max_workers, max(1, len(submit_specs))))
    pool = cf.ThreadPoolExecutor(max_workers=eff_workers)
    running_started: dict[str, float] = {}
    state_lock = threading.Lock()

    def _wrap_job(lb: str, job_fn):
        def _inner():
            with state_lock:
                running_started[lb] = time.time()
            try:
                return job_fn()
            finally:
                with state_lock:
                    running_started.pop(lb, None)
        return _inner

    interrupted = False
    try:
        for label, fn, note in submit_specs:
            fut = pool.submit(_wrap_job(label, fn))
            futs[fut] = (label, time.time())
            log_progress(f"[启动] {label} {note}")

        pending = set(futs.keys())
        done_count = len(immediate)
        while pending:
            hb = heartbeat_sec if heartbeat_sec and heartbeat_sec > 0 else None
            done, pending = cf.wait(pending, timeout=hb, return_when=cf.FIRST_COMPLETED)
            if not done and pending:
                running_desc = []
                now = time.time()
                with state_lock:
                    snapshot = sorted(running_started.items(), key=lambda kv: kv[1])
                for lb, st in snapshot:
                    running_desc.append(f"{lb}(已跑{int(now - st)}s)")
                queued = max(0, len(pending) - len(running_desc))
                log_progress(f"[心跳] 已完成 {done_count}/{total_count}，运行中 {len(running_desc)} 个"
                             f"（并发上限 {eff_workers}，排队 {queued} 个）："
                             + ", ".join(running_desc[:8]) + (" ..." if len(running_desc) > 8 else ""))
                continue
            for fut in done:
                label, st = futs[fut]
                try:
                    res = fut.result()
                except Exception as e:  # noqa: BLE001
                    res = {"seat": label, "status": "error", "error": f"调度异常: {type(e).__name__}: {e}",
                           "latency_ms": int((time.time() - st) * 1000)}
                res["seat"] = label
                res = _store_result_files(res, out_dir)
                results_by_label[label] = res
                done_count += 1
                lat_s = (res.get("latency_ms") or int((time.time() - st) * 1000)) / 1000.0
                if res.get("status") == "ok":
                    tag = "复用" if res.get("reused") else "OK"
                    log_progress(f"[完成 {done_count}/{total_count}] {label} {tag} 用时{lat_s:.1f}s")
                else:
                    log_progress(f"[未完成 {done_count}/{total_count}] {label} status={res.get('status')} "
                                 f"用时{lat_s:.1f}s 原因={mask(res.get('error', ''), '')[:160]}")
                # 每完成一单立刻原子写 summary.json（与即时结果合并），中断也不丢账
                _atomic_write_json(out_dir / "summary.json", build_summary(list(results_by_label.values()), time.time() - t0))
    except KeyboardInterrupt:
        interrupted = True
        log_progress(f"[中断] 收到 Ctrl-C，正在停止派发新任务；已完成 {len(results_by_label)}/{total_count} 单已实时写入 "
                     f"summary.json 和 .md 文件，可稍后加 --resume 或 --retry-failed 断点续跑。")
        for f in futs:
            f.cancel()
        pool.shutdown(wait=False, cancel_futures=True)
        raise _RunInterrupted(results_by_label)
    finally:
        if not interrupted:
            pool.shutdown(wait=True)
    return results_by_label, False


def run_plan(plan: list, system_prompt: str, prompt: str, cfg: dict, out_dir: Path,
             wait_self_sec: float, prev_ok: dict, prompt_hash: str, sys_hash: str,
             overrides: dict | None = None, max_concurrency: int = 6, heartbeat_sec: float = 15.0) -> tuple[list[dict], float, bool]:
    t0 = time.time()
    plan_order = [info["seat"] for (_kind, _sc, info, _ex) in plan]
    immediate = {}
    submit_specs = []
    for kind, sc, info, extra in plan:
        name = info["seat"]
        if kind == "api" and name in prev_ok:
            immediate[name] = prev_ok[name] | {"reused": True, "prompt_sha256": prompt_hash, "system_prompt_sha256": sys_hash}
            continue
        if kind == "self_ready":
            immediate[name] = {"seat": name, "model": info["model"], "status": "ok",
                               "source": "in-session-self-review", "latency_ms": 0,
                               "returned_model": "in-session", "error": "", "_bytes": extra["bytes"],
                               "identity_note": extra.get("identity_note", ""),
                               "prompt_sha256": prompt_hash, "system_prompt_sha256": sys_hash}
            continue
        if kind == "unavailable":
            immediate[name] = {"seat": name, "model": info["model"], "status": "unavailable",
                               "source": "api", "latency_ms": 0, "returned_model": "", "file": "",
                               "error": info["reason"], "prompt_sha256": prompt_hash,
                               "system_prompt_sha256": sys_hash}
            continue
        if kind == "self_wait":
            def _self_job(sc=sc, name=name, info=info, extra=extra):
                r = wait_self_file(Path(sc["_self_file"]), wait_self_sec, name, info["model"], extra.get("identity_note", ""))
                r["prompt_sha256"] = prompt_hash
                r["system_prompt_sha256"] = sys_hash
                return r
            submit_specs.append((name, _self_job, f"等待自审文件（上限 {int(wait_self_sec)}s）"))
        else:
            def _api_job(sc=sc, info=info, overrides=overrides):
                r = call_model(sc, info, system_prompt, prompt, cfg, overrides)
                r["prompt_sha256"] = prompt_hash
                r["system_prompt_sha256"] = sys_hash
                return r
            submit_specs.append((name, _api_job, f"model={info['model']} 输入约{len(prompt)}字符"))

    def _summary(res_list, elapsed_s):
        ordered = sorted(res_list, key=lambda x: plan_order.index(x["seat"]) if x["seat"] in plan_order else 99)
        ok = [r for r in ordered if r.get("status") == "ok"]
        return {"mode": "seats", "out_dir": str(out_dir), "duration_ms": int(elapsed_s * 1000),
                "prompt_sha256": prompt_hash, "system_prompt_sha256": sys_hash,
                "total": len(plan_order), "ok": len(ok),
                "warnings": [f"{r['seat']}: {r['context_warning']}" for r in ordered if r.get("context_warning")],
                "seats": ordered}

    by_label, interrupted = {}, False
    try:
        by_label, interrupted = _execute_jobs(submit_specs, immediate, out_dir, max_concurrency, heartbeat_sec, _summary)
    except _RunInterrupted as e:
        by_label = e.results_by_label
        interrupted = True
        _atomic_write_json(out_dir / "summary.json", _summary(list(by_label.values()), time.time() - t0))
    ordered = [by_label[n] for n in plan_order if n in by_label]
    return ordered, time.time() - t0, interrupted


def load_prev_ok(out_dir: Path, prompt_hash: str, sys_hash: str) -> tuple[dict, list[str]]:
    prev_ok, notes = {}, []
    sp = out_dir / "summary.json"
    if not sp.is_file():
        return prev_ok, notes
    try:
        prev = json.loads(sp.read_text(encoding="utf-8"))
    except Exception:
        return prev_ok, notes
    for r in prev.get("seats", []):
        if r.get("status") != "ok" or not r.get("file"):
            continue
        fp = Path(r["file"])
        if not fp.is_file():
            continue
        same_prompt = r.get("prompt_sha256") == prompt_hash
        same_sys = r.get("system_prompt_sha256") == sys_hash
        same_file = r.get("file_sha256") and sha256_bytes(fp.read_bytes()) == r["file_sha256"]
        if same_prompt and same_sys and same_file:
            prev_ok[r["seat"]] = r
        else:
            notes.append(f"席位 {r['seat']} 的旧结果因材料/系统提示或文件内容已变化，不复用、重新执行")
    return prev_ok, notes


def load_prev_task_ok(out_dir: Path) -> dict:
    """任务模式断点续跑：按 task_id（即 label）索引上一轮 summary 中 status=ok 的记录。"""
    prev = {}
    sp = out_dir / "summary.json"
    if sp.is_file():
        try:
            for r in json.loads(sp.read_text(encoding="utf-8")).get("seats", []):
                if r.get("status") == "ok":
                    prev[r.get("seat")] = r
        except Exception:
            pass
    return prev


def run_tasks_mode(args, cfg: dict) -> int:
    spec = json.loads(Path(args.tasks_json).read_text(encoding="utf-8"))
    tasks = spec.get("tasks", [])
    if not tasks:
        print("错误：tasks.json 中 tasks 为空", file=sys.stderr)
        return 1
    out_dir = Path(args.out_dir) if args.out_dir else Path.cwd() / "parallel-runs" / time.strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    seat_map = {s["seat"]: s for s in cfg.get("seats", [])}
    max_concurrency = int(args.max_concurrency or cfg.get("max_concurrency", 6))
    heartbeat_sec = float(args.heartbeat_sec if args.heartbeat_sec is not None else cfg.get("heartbeat_sec", 15.0))
    resume_mode = bool(args.resume or args.retry_failed)
    prev_task_ok = load_prev_task_ok(out_dir) if resume_mode else {}

    jobs, errors = [], []
    immediate = {}
    order_labels = []
    seen_ids = set()
    for t in tasks:
        tid = str(t.get("id") or "").strip()
        if not tid or tid in seen_ids:
            errors.append(f"任务 id 缺失或重复：{tid!r}")
            continue
        seen_ids.add(tid)
        out_label = safe_name(tid)
        order_labels.append(out_label)

        if t.get("self"):
            seat_name = t.get("seat") or "self"
            ok_id, id_note, eff_model = verify_self_identity(t.get("self_model") or args.self_model_claim)
            if not ok_id:
                errors.append(f"任务 {tid}: {id_note}")
                continue
            self_f = Path(t["self_file"]) if t.get("self_file") else None
            if self_f and self_f.is_file() and self_f.read_bytes().decode("utf-8", errors="replace").strip():
                b = self_f.read_bytes()
                immediate[out_label] = {"seat": out_label, "model": eff_model, "status": "ok", "latency_ms": 0,
                                       "source": "in-session-self-review", "returned_model": "in-session", "error": "",
                                       "identity_note": id_note, "_bytes": b,
                                       "prompt_sha256": sha256_bytes(b), "system_prompt_sha256": ""}
            elif args.wait_self_sec > 0 and self_f:
                self_f.parent.mkdir(parents=True, exist_ok=True)
                jobs.append((out_label,
                             (lambda self_f=self_f, out_label=out_label, eff_model=eff_model, id_note=id_note:
                              wait_self_file(self_f, args.wait_self_sec, out_label, eff_model, id_note)),
                             f"自审任务（上限 {int(args.wait_self_sec)}s）", "", ""))
            else:
                errors.append(f"任务 {tid}: self 任务需提供非空 self_file（或加 --wait-self-sec）")
            continue

        sc = None
        if t.get("seat"):
            if t["seat"] not in seat_map:
                errors.append(f"任务 {tid}: 未知席位 {t['seat']}（已配置席位：{list(seat_map)}）")
                continue
            sc = dict(seat_map[t["seat"]])
        elif t.get("base_url"):
            sc = {"seat": tid, "base_url": t["base_url"], "api_key": t.get("api_key", ""),
                  "api_key_env": t.get("api_key_env", "")}
        else:
            matched = [s for s in cfg.get("seats", []) if s.get("model") and s.get("model") == t.get("model") and (s.get("base_url") or s.get("provider") == "codebuddy-models")]
            if not matched and t.get("model") and t["model"] in load_models_json():
                matched = [{"seat": t["model"], "provider": "codebuddy-models", "model": t["model"]}]
            if not matched:
                errors.append(f"任务 {tid}: 未找到模型 {t.get('model')} 的接口配置；请指定 seat、补充 base_url，或先用 --setup-seat 配置席位")
                continue
            sc = dict(matched[0])

        if t.get("model"):
            sc["model"] = t["model"]
        for k in ("base_url", "api_key", "api_key_env", "max_tokens", "timeout_sec", "temperature", "accept_returned", "task_deadline_sec"):
            if k in t:
                sc[k] = t[k]
        p_text = t.get("prompt") or ""
        if t.get("prompt_file"):
            p_text = Path(t["prompt_file"]).read_text(encoding="utf-8")
        if not p_text.strip():
            errors.append(f"任务 {tid}: prompt 为空")
            continue
        sys_p = t.get("system_prompt") or cfg.get("system_prompt", "")
        p_hash = sha256_bytes(p_text.encode("utf-8"))
        s_hash = sha256_bytes(sys_p.encode("utf-8"))
        mt_ov = args.max_tokens or None

        if resume_mode and out_label in prev_task_ok:
            pr = prev_task_ok[out_label]
            fp = Path(pr.get("file", ""))
            if (pr.get("prompt_sha256") == p_hash and pr.get("system_prompt_sha256") == s_hash
                    and fp.is_file() and pr.get("file_sha256") and sha256_bytes(fp.read_bytes()) == pr["file_sha256"]):
                immediate[out_label] = pr | {"reused": True, "seat": out_label}
                log_progress(f"[断点续跑] 复用已完成任务 {out_label}（材料哈希一致）")
                continue

        info = resolve_seat(sc)
        ov = {"max_tokens": mt_ov} if mt_ov is not None else None
        if "task_deadline_sec" in t:
            ov = dict(ov or {})
            ov["task_deadline_sec"] = t["task_deadline_sec"]
        if "timeout_sec" in t:
            ov = dict(ov or {})
            ov["timeout_sec"] = t["timeout_sec"]
        if info["available"]:
            jobs.append((out_label,
                         (lambda sc=sc, info=info, sys_p=sys_p, p_text=p_text, cfg=cfg, ov=ov:
                          call_model(sc, info, sys_p, p_text, cfg, ov)),
                         f"model={info['model']} 输入约{len(p_text)}字符", p_hash, s_hash))
        else:
            immediate[out_label] = {"seat": out_label, "model": info["model"], "status": "unavailable",
                                    "error": info["reason"], "latency_ms": 0, "file": "", "source": "api",
                                    "prompt_sha256": p_hash, "system_prompt_sha256": s_hash}

    if errors:
        for e in errors:
            print("错误：" + e, file=sys.stderr)
        return 1

    # 给未复用的 submit job 挂上哈希（_execute_jobs 内 _store_result_files 不改动这两个字段）
    wrapped_specs = []
    for label, fn, note, p_hash, s_hash in jobs:
        def _run_with_hash(fn=fn, p_hash=p_hash, s_hash=s_hash):
            r = fn()
            r["prompt_sha256"] = p_hash
            r["system_prompt_sha256"] = s_hash
            return r
        wrapped_specs.append((label, _run_with_hash, note))

    def _summary(res_list, elapsed_s):
        ordered = sorted(res_list, key=lambda x: order_labels.index(x["seat"]) if x["seat"] in order_labels else 999)
        ok = [r for r in ordered if r.get("status") == "ok"]
        return {"mode": "tasks", "out_dir": str(out_dir), "duration_ms": int(elapsed_s * 1000),
                "max_concurrency": max_concurrency, "resume_mode": resume_mode,
                "total": len(order_labels), "ok": len(ok),
                "warnings": [f"{r['seat']}: {r['context_warning']}" for r in ordered if r.get("context_warning")],
                "seats": ordered}

    t0 = time.time()
    interrupted = False
    try:
        by_label, interrupted = _execute_jobs(wrapped_specs, immediate, out_dir, max_concurrency, heartbeat_sec, _summary)
    except _RunInterrupted as e:
        by_label = e.results_by_label
        interrupted = True
        summary = _summary(list(by_label.values()), time.time() - t0)
        _atomic_write_json(out_dir / "summary.json", summary)
        print(json.dumps(summary, ensure_ascii=False))
        return 130

    summary = _summary(list(by_label.values()), time.time() - t0)
    _atomic_write_json(out_dir / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False))
    ok = summary["ok"]
    if interrupted:
        return 130
    if ok == summary["total"] and ok > 0:
        return 0
    return 2 if ok else 1


def cmd_setup(args) -> int:
    seat = args.setup_seat.strip()
    if not seat:
        print("错误：--setup-seat 不能为空", file=sys.stderr)
        return 1
    entry = {}
    if args.from_codebuddy:
        mj = load_models_json().get(args.from_codebuddy)
        if not mj:
            print(f"错误：~/.codebuddy/models.json 中未找到模型 {args.from_codebuddy}", file=sys.stderr)
            return 1
        entry.update(model=args.from_codebuddy, base_url=mj.get("url", ""), api_key=mj.get("apiKey", ""), api_key_env="")
    else:
        if args.base_url:
            entry["base_url"] = args.base_url
        if args.model:
            entry["model"] = args.model
        if args.api_key_env:
            entry["api_key_env"] = args.api_key_env
            entry.pop("api_key", None)
        elif args.api_key:
            entry["api_key"] = args.api_key
    if args.max_tokens:
        entry["max_tokens"] = args.max_tokens if args.max_tokens.lower() == "max" else int(args.max_tokens)

    up = user_config_file()
    data = {}
    if up.is_file():
        try:
            data = json.loads(up.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    seats_obj = data.setdefault("seats", {})
    old = seats_obj.get(seat, {}) if isinstance(seats_obj, dict) else {}
    old.update(entry)
    seats_obj[seat] = old
    up.parent.mkdir(parents=True, exist_ok=True)
    up.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        if os.name != "nt":
            os.chmod(up, 0o600)
    except Exception:
        pass
    shown = {k: ("***已设置***" if k == "api_key" and v else v) for k, v in old.items() if k != "seat"}
    print(json.dumps({"saved_to": str(up), "seat": seat, "config": shown}, ensure_ascii=False))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="「自动审查v2」通用多 AI 并行调度引擎（支持分片断点续跑与防卡死超时预算）")
    src = ap.add_mutually_exclusive_group(required=False)
    src.add_argument("--prompt-file", help="审查材料 + 审查要求（UTF-8 文本/Markdown）")
    src.add_argument("--prompt", help="直接传审查材料文本")
    src.add_argument("--list", action="store_true", help="只做预检并列出各席位状态")
    src.add_argument("--tasks-json", help="通用多任务并行 JSON")
    ap.add_argument("--setup-seat", default="", help="写入一个 API 席位的用户级配置（写到用户目录，不写进技能包）")
    ap.add_argument("--base-url", default="", help="配合 --setup-seat：OpenAI 兼容 base_url")
    ap.add_argument("--model", default="", help="配合 --setup-seat：模型 ID")
    ap.add_argument("--api-key", default="", help="配合 --setup-seat：API Key（也可写入用户目录，推荐改用 --api-key-env）")
    ap.add_argument("--api-key-env", default="", help="配合 --setup-seat：从哪个环境变量名读取 API Key")
    ap.add_argument("--max-tokens", default="", help="配合 --setup-seat 或本次运行：覆盖输出 token 上限（如 max 或 8192）")
    ap.add_argument("--from-codebuddy", default="", help="配合 --setup-seat：从 ~/.codebuddy/models.json 导入该模型接入参数")
    ap.add_argument("--config-file", default="", help="额外加载一份席位配置 JSON（覆盖用户配置与默认配置）")
    ap.add_argument("--out-dir", default="", help="输出目录（默认 runs/<时间戳>）")
    ap.add_argument("--models", default="", help="逗号分隔的席位名，只跑其中几席（拼错报错退出）")
    ap.add_argument("--self-seat", default="", help="由当前会话主模型亲自完成的席位名（默认取配置中 kind=in-session 的席位）")
    ap.add_argument("--self-file", default="", help="主模型自审意见文件（UTF-8 Markdown）")
    ap.add_argument("--retry-failed", action="store_true", help="补跑失败/截断席（在 tasks 模式下与 --resume 等价）：同材料同哈希的 ok 结果复用")
    ap.add_argument("--resume", action="store_true", help="tasks 模式断点续跑：复用 summary.json 中状态 ok 且提示词/文件哈希一致的任务，只跑剩余任务")
    ap.add_argument("--max-concurrency", type=int, default=0, help="同时发出的最大并发请求数（默认取 config.json 的 6，防止打爆限流）")
    ap.add_argument("--heartbeat-sec", type=float, default=None, help="运行中每隔多少秒向 stderr 打印一次进度心跳（默认 15，0 关闭心跳但保留单任务完成日志）")
    ap.add_argument("--timeout-sec", type=float, default=0.0, help="本次运行覆盖单次 HTTP 空闲超时秒数（默认 180）")
    ap.add_argument("--hard-timeout-sec", type=float, default=0.0, dest="task_deadline_sec", help="本次运行覆盖单个任务总硬墙钟预算秒数（含重试，默认 360）")
    ap.add_argument("--system-prompt", default="", help="覆盖 config.json 的 system_prompt")
    ap.add_argument("--self-model-claim", default="", help="主调度声明的当前会话主模型 ID（用于如实记录与一致性校验）")
    ap.add_argument("--wait-self-sec", type=float, default=0.0,
                    help=">0 时允许 --self-file 尚未落盘：先并发发出 API 请求，同时后台等主模型并行写自审")
    args = ap.parse_args()

    if args.setup_seat:
        return cmd_setup(args)

    if not (args.prompt_file or args.prompt or args.list or args.tasks_json):
        print("错误：请提供 --prompt-file / --prompt / --list / --tasks-json 之一（或用 --setup-seat 配置席位）", file=sys.stderr)
        return 1

    cfg = load_effective_config(args.config_file)
    if args.max_tokens and not args.setup_seat:
        # 非 setup 模式下覆盖 max_tokens（数字或 max）
        raw_mt = str(args.max_tokens).strip()
        args.max_tokens = raw_mt.lower() if raw_mt.lower() == "max" else int(raw_mt)
    if args.tasks_json:
        return run_tasks_mode(args, cfg)

    all_seats = cfg.get("seats", [])
    default_self = next((s["seat"] for s in all_seats if s.get("kind") == "in-session"), "")
    effective_self_seat = args.self_seat or default_self

    seats = list(all_seats)
    if args.models:
        wanted = [s.strip() for s in args.models.split(",") if s.strip()]
        seats = []
        for w in wanted:
            hit = [s for s in all_seats if w in (s.get("seat"), s.get("model"))]
            if not hit:
                print(f"错误：--models 中存在未知席位名 {w}，可选：{[s['seat'] for s in all_seats]}（已拒绝静默少跑）", file=sys.stderr)
                return 1
            if hit[0]["seat"] not in [x["seat"] for x in seats]:
                seats.append(hit[0])

    if args.self_seat and args.self_seat not in [s["seat"] for s in seats]:
        print(f"错误：--self-seat {args.self_seat} 不在本次席位列表中", file=sys.stderr)
        return 1

    if args.list:
        rc = 0
        for s in seats:
            if s["seat"] == effective_self_seat:
                ok_id, note, _eff = verify_self_identity(args.self_model_claim)
                print(f"{s['seat']} -> 主模型自审（in-session）| {'可用（' + note + '）' if ok_id else '不可用：' + note}")
                if not ok_id:
                    rc = 2
                continue
            info = resolve_seat(s)
            if info["available"]:
                mt = effective_max_tokens(s, info, cfg)
                print(f"{s['seat']} -> {info['model']} | 可用 | 接口={info['endpoint']} | 上下文窗口={info['context_length']} "
                      f"| max_tokens={mt} | 超时={s.get('timeout_sec', cfg.get('timeout_sec', 180))}s "
                      f"| 硬预算={s.get('task_deadline_sec', cfg.get('task_deadline_sec', 360))}s")
            else:
                print(f"{s['seat']} -> {s.get('model', '')} | 不可用：{info['reason']}")
                rc = 2
        return rc

    self_file = Path(args.self_file) if args.self_file else None
    if effective_self_seat and effective_self_seat in [s["seat"] for s in seats] and not self_file:
        print(f"错误：本轮包含自审席 {effective_self_seat}，需要同时提供 --self-file（若只想跑外部 API 席，请用 --models model-a,model-b 明确指定）", file=sys.stderr)
        return 1
    if self_file and args.wait_self_sec <= 0 and not self_file.is_file():
        print("错误：--self-file 不存在（或加 --wait-self-sec 让主模型与 API 并行写自审）", file=sys.stderr)
        return 1

    prompt = args.prompt if args.prompt else Path(args.prompt_file).read_text(encoding="utf-8")
    if not prompt.strip():
        print("错误：审查材料为空", file=sys.stderr)
        return 1
    system_prompt = args.system_prompt or cfg.get("system_prompt", "")
    prompt_hash = sha256_bytes(prompt.encode("utf-8"))
    sys_hash = sha256_bytes(system_prompt.encode("utf-8"))

    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.out_dir) if args.out_dir else Path.cwd() / "runs" / stamp
    out_dir.mkdir(parents=True, exist_ok=True)

    seat_cfgs = []
    overrides = {}
    for s in seats:
        s2 = dict(s)
        s2["_self_file"] = str(self_file) if self_file else ""
        seat_cfgs.append(s2)
    if args.max_tokens != "":
        overrides["max_tokens"] = args.max_tokens
    if args.timeout_sec > 0:
        overrides["timeout_sec"] = args.timeout_sec
    if args.task_deadline_sec > 0:
        overrides["task_deadline_sec"] = args.task_deadline_sec
    ov_final = overrides or None

    plan, errors = build_seat_plan(seat_cfgs, effective_self_seat, self_file, args.wait_self_sec, args.self_model_claim)
    if errors:
        for e in errors:
            print("错误：" + e, file=sys.stderr)
        return 1

    prev_ok, notes = ({}, [])
    if args.retry_failed or args.resume:
        prev_ok, notes = load_prev_ok(out_dir, prompt_hash, sys_hash)
    for n in notes:
        log_progress("[续跑提示] " + n)

    max_concurrency = int(args.max_concurrency or cfg.get("max_concurrency", 6))
    heartbeat_sec = float(args.heartbeat_sec if args.heartbeat_sec is not None else cfg.get("heartbeat_sec", 15.0))
    results, elapsed, interrupted = run_plan(plan, system_prompt, prompt, cfg, out_dir, args.wait_self_sec,
                                             prev_ok, prompt_hash, sys_hash, ov_final, max_concurrency, heartbeat_sec)

    stale_dir = out_dir / "_stale"
    for r in results:
        if r.get("reused") or r["status"] == "ok":
            continue
        old_f = out_dir / f"{safe_name(r['seat'])}.md"
        if old_f.is_file():
            stale_dir.mkdir(exist_ok=True)
            old_f.replace(stale_dir / f"{old_f.stem}.{int(time.time())}{old_f.suffix}")

    order = {info["seat"]: i for i, (_kind, _sc, info, _ex) in enumerate(plan)}
    results.sort(key=lambda x: order.get(x["seat"], 99))
    ok = [r for r in results if r["status"] == "ok"]
    warnings = [f"{r['seat']}: {r['context_warning']}" for r in results if r.get("context_warning")]
    summary = {"mode": "seats", "out_dir": str(out_dir), "duration_ms": int(elapsed * 1000),
               "prompt_sha256": prompt_hash, "system_prompt_sha256": sys_hash,
               "interrupted": interrupted, "max_concurrency": max_concurrency,
               "total": len(plan), "ok": len(ok), "warnings": warnings, "reuse_notes": notes, "seats": results}
    _atomic_write_json(out_dir / "summary.json", summary)

    print(json.dumps(summary, ensure_ascii=False))
    if interrupted:
        return 130
    if len(results) == 0:
        return 1
    if len(ok) == len(results) and len(results) == len(plan):
        return 0
    return 2 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
