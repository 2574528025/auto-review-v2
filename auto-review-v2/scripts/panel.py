#!/usr/bin/env python3
"""「自动审查v2 / auto-review-v2」通用并行调度引擎（纯 Python 标准库，无需 pip 安装依赖）。

两种核心用法：
1) 三席模式（1 个主模型自审席 + 2 个可自配 OpenAI 兼容 API 席）：
   --prompt-file <md> --out-dir <dir> --self-seat self --self-file <self.md> --wait-self-sec 600
2) 通用多任务并行模式：--tasks-json tasks.json --out-dir <dir> [--wait-self-sec 600]

通用席位配置优先级（高 -> 低）：
  环境变量（如 ARV2_MODEL_A_API_KEY / BASE_URL / MODEL）
  > --config-file 指定的 JSON > 用户配置文件（默认 ~/.auto-review-v2/config.json，可用 ARV2_USER_CONFIG 改路径）
  > 技能自带 config.json 默认值。
可用 --setup-seat 将某席位配置安全写入用户目录（不写入技能目录、不打印明文 Key）。

质量与安全硬保证：
- 输入全文发送不静默裁剪；max_tokens="max" 先探测 /models 元数据，不支持时给兜底上限，遇 API 报上限超限自动降额重试。
- 截断不算成功：finish_reason == "length" 判 truncated，半截正文存 .partial.md，不写正式结果。
- 自审不冒充：任何会话主模型都可以担任自审席，但结果如实记录真实主模型标识，绝不把 A 模型标成 B 模型。
- 防串台：--retry-failed 仅在 prompt/system_prompt 哈希与落盘文件 sha256 一致时复用旧结果。
- 防静默回退：返回模型与请求模型族明显不符（如请求 deepseek 返回 spark）判 fallback 不予采用。
"""
import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import sys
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


def mask(text: str, secret: str = "") -> str:
    s = str(text or "")
    if secret and len(secret) >= 6:
        s = s.replace(secret, "***")
    return MASK.sub("***", s)


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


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


def http_post_json(url: str, payload: dict, headers: dict, timeout: float):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = None
            return resp.status, parsed, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
        return e.code, parsed, raw


_GW_CACHE: dict[str, dict | None] = {}


def gateway_model_meta(endpoint: str, key: str) -> dict | None:
    """探测 /models 元数据。很多商业 API 不支持或需鉴权，失败返回 None（不作为不可用理由）。"""
    base = endpoint[:-len("/chat/completions")] if endpoint.endswith("/chat/completions") else endpoint.rstrip("/")
    models_url = base.rstrip("/") + "/models"
    ck = f"{models_url}::{sha256_bytes(key.encode('utf-8'))[:8]}"
    if ck in _GW_CACHE:
        return _GW_CACHE[ck]
    meta = None
    try:
        obj = http_get_json(models_url, {"Authorization": f"Bearer {key}"}, 8)
        if isinstance(obj, dict) and isinstance(obj.get("data"), list):
            meta = {m["id"]: m for m in obj["data"] if isinstance(m, dict) and m.get("id")}
    except Exception:
        meta = None
    _GW_CACHE[ck] = meta
    return meta


def resolve_seat(seat: dict) -> dict:
    model = (seat.get("model") or "").strip()
    base = (seat.get("base_url") or "").strip()
    key = (seat.get("api_key") or "").strip()
    if not key and seat.get("api_key_env"):
        key = os.environ.get(seat["api_key_env"], "").strip()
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
    info["context_length"] = mmeta.get("context_length") or seat.get("context_length")
    info["max_output_tokens"] = mmeta.get("max_output_tokens") or seat.get("max_output_tokens")
    if seat.get("strict_catalog_check") and meta is not None and model not in meta:
        info["reason"] = f"网关 /models 列表中未找到模型 {model}（已开启 strict_catalog_check）"
        return info
    info["available"] = True
    return info


def effective_max_tokens(seat: dict, info: dict, cfg: dict) -> int:
    raw = seat.get("max_tokens", cfg.get("max_tokens", "max"))
    if isinstance(raw, str) and raw.lower() == "max":
        cap = int(info.get("max_output_tokens") or cfg.get("max_tokens_fallback", 32768))
        ceiling = int(seat.get("max_tokens_cap", cfg.get("max_tokens_cap", 65536)))
        return min(cap, ceiling)
    return int(raw)


def verify_self_identity(claim: str = "") -> tuple[bool, str, str]:
    """通用自审身份核验：任何当前主模型都可担任自审席，但须如实记录真实模型标识、前后声明一致。"""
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


def call_model(seat: dict, info: dict, system_prompt: str, prompt: str, cfg: dict) -> dict:
    started = time.time()
    result = {"seat": info["seat"], "model": info["model"], "status": "error",
              "latency_ms": 0, "returned_model": "", "content": "", "error": "", "file": ""}
    seat_max_tokens = effective_max_tokens(seat, info, cfg)
    result["max_tokens"] = seat_max_tokens
    result["context_length"] = info.get("context_length")
    est_tokens = int((len(prompt) + len(system_prompt)) * 0.85)
    result["est_input_tokens"] = est_tokens
    if info.get("context_length") and est_tokens + seat_max_tokens > info["context_length"]:
        result["context_warning"] = (
            f"估算输入约 {est_tokens} tokens + max_tokens={seat_max_tokens} 可能接近或超出上下文窗口 "
            f"{info['context_length']}；按规则不静默裁剪输入，建议拆成多任务并行")

    seat_timeout = seat.get("timeout_sec", cfg.get("timeout_sec", 600))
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
    max_net_retries = 2
    dropped_temp = False
    swapped_completion_param = False

    while True:
        try:
            status, data, raw = http_post_json(info["endpoint"], payload, headers, seat_timeout)
            result["latency_ms"] = int((time.time() - started) * 1000)
            if status != 200:
                result["error"] = f"HTTP {status}: {mask(raw[:400], info['key'])}"
                # 参数兼容自动修正：temperature 不支持 / max_tokens 超上限 / 需用 max_completion_tokens
                low = (raw or "").lower()
                if status in (400, 422) and param_fixes < 4:
                    if "max_tokens" in low and "max_completion_tokens" in low and not swapped_completion_param:
                        payload["max_completion_tokens"] = payload.pop("max_tokens", seat_max_tokens)
                        swapped_completion_param = True
                        param_fixes += 1
                        result.setdefault("param_adjustments", []).append("改用 max_completion_tokens 参数")
                        continue
                    if "temperature" in low and "temperature" in payload and not dropped_temp:
                        payload.pop("temperature", None)
                        dropped_temp = True
                        param_fixes += 1
                        result.setdefault("param_adjustments", []).append("去掉接口不支持的 temperature 参数")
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
                            continue
                if (status == 429 or status >= 500) and net_retries < max_net_retries:
                    net_retries += 1
                    time.sleep(3)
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
            result["error"] = f"{type(e).__name__}: {mask(str(e), info['key'])[:300]}"
            if net_retries < max_net_retries:
                net_retries += 1
                time.sleep(3)
                continue
            return result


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


def run_plan(plan: list, system_prompt: str, prompt: str, cfg: dict, out_dir: Path,
             wait_self_sec: float, prev_ok: dict, prompt_hash: str, sys_hash: str) -> tuple[list[dict], float]:
    t0 = time.time()
    results, futures_meta = [], {}
    pool = cf.ThreadPoolExecutor(max_workers=max(1, len(plan)))
    try:
        for kind, sc, info, extra in plan:
            name = info["seat"]
            if kind == "api" and name in prev_ok:
                results.append(prev_ok[name] | {"reused": True})
                continue
            if kind == "self_ready":
                path = out_dir / f"{safe_name(name)}.md"
                path.write_bytes(extra["bytes"])
                results.append({"seat": name, "model": info["model"], "status": "ok",
                                "source": "in-session-self-review", "latency_ms": 0,
                                "returned_model": "in-session", "error": "", "file": str(path),
                                "file_sha256": sha256_bytes(extra["bytes"]),
                                "identity_note": extra.get("identity_note", ""),
                                "prompt_sha256": prompt_hash, "system_prompt_sha256": sys_hash})
                continue
            if kind == "unavailable":
                results.append({"seat": name, "model": info["model"], "status": "unavailable",
                                "source": "api", "latency_ms": 0, "returned_model": "", "file": "",
                                "error": info["reason"], "prompt_sha256": prompt_hash,
                                "system_prompt_sha256": sys_hash})
                continue
            if kind == "self_wait":
                fut = pool.submit(wait_self_file, Path(sc["_self_file"]), wait_self_sec, name, info["model"], extra.get("identity_note", ""))
            else:
                fut = pool.submit(call_model, sc, info, system_prompt, prompt, cfg)
            futures_meta[fut] = info

        for fut in cf.as_completed(futures_meta):
            info = futures_meta[fut]
            res = fut.result()
            raw_bytes = res.pop("_bytes", None)
            partial = res.pop("partial_content", None)
            res.setdefault("prompt_sha256", prompt_hash)
            res.setdefault("system_prompt_sha256", sys_hash)
            if res["status"] == "ok":
                data = raw_bytes if raw_bytes is not None else res["content"].encode("utf-8")
                path = out_dir / f"{safe_name(res['seat'])}.md"
                path.write_bytes(data)
                res["file"] = str(path)
                res["file_sha256"] = sha256_bytes(data)
            elif res["status"] == "truncated" and partial is not None:
                ppath = out_dir / f"{safe_name(res['seat'])}.partial.md"
                ppath.write_text(partial, encoding="utf-8")
                res["partial_file"] = str(ppath)
            res.pop("content", None)
            res.setdefault("source", "in-session-self-review" if info.get("self_review") else "api")
            results.append(res)
    finally:
        pool.shutdown(wait=True)
    return results, time.time() - t0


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


def run_tasks_mode(args, cfg: dict) -> int:
    spec = json.loads(Path(args.tasks_json).read_text(encoding="utf-8"))
    tasks = spec.get("tasks", [])
    if not tasks:
        print("错误：tasks.json 中 tasks 为空", file=sys.stderr)
        return 1
    out_dir = Path(args.out_dir) if args.out_dir else Path.cwd() / "parallel-runs" / time.strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    seat_map = {s["seat"]: s for s in cfg.get("seats", [])}

    jobs, errors = [], []
    seen_ids = set()
    for t in tasks:
        tid = str(t.get("id") or "").strip()
        if not tid or tid in seen_ids:
            errors.append(f"任务 id 缺失或重复：{tid!r}")
            continue
        seen_ids.add(tid)
        out_label = safe_name(tid)

        if t.get("self"):
            seat_name = t.get("seat") or "self"
            ok_id, id_note, eff_model = verify_self_identity(t.get("self_model") or args.self_model_claim)
            if not ok_id:
                errors.append(f"任务 {tid}: {id_note}")
                continue
            self_f = Path(t["self_file"]) if t.get("self_file") else None
            if self_f and self_f.is_file() and self_f.read_bytes().decode("utf-8", errors="replace").strip():
                jobs.append(("task_self_ready", out_label, {"bytes": self_f.read_bytes(), "identity_note": id_note, "model": eff_model}))
            elif args.wait_self_sec > 0 and self_f:
                self_f.parent.mkdir(parents=True, exist_ok=True)
                jobs.append(("task_self_wait", out_label, {"self_file": str(self_f), "model": eff_model, "identity_note": id_note}))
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
            matched = [s for s in cfg.get("seats", []) if s.get("model") and s.get("model") == t.get("model") and s.get("base_url")]
            if not matched:
                errors.append(f"任务 {tid}: 未找到模型 {t.get('model')} 的接口配置；请指定 seat、补充 base_url，或先用 --setup-seat 配置席位")
                continue
            sc = dict(matched[0])

        if t.get("model"):
            sc["model"] = t["model"]
        for k in ("base_url", "api_key", "api_key_env", "max_tokens", "timeout_sec", "temperature", "accept_returned"):
            if k in t:
                sc[k] = t[k]
        p_text = t.get("prompt") or ""
        if t.get("prompt_file"):
            p_text = Path(t["prompt_file"]).read_text(encoding="utf-8")
        if not p_text.strip():
            errors.append(f"任务 {tid}: prompt 为空")
            continue
        info = resolve_seat(sc)
        if info["available"]:
            jobs.append(("task_api", out_label, {"sc": sc, "info": info, "sys": t.get("system_prompt") or cfg.get("system_prompt", ""), "prompt": p_text}))
        else:
            jobs.append(("task_unavailable", out_label, {"model": info["model"], "error": info["reason"]}))

    if errors:
        for e in errors:
            print("错误：" + e, file=sys.stderr)
        return 1

    t0 = time.time()
    results = []
    with cf.ThreadPoolExecutor(max_workers=max(1, len(jobs))) as pool:
        futs = {}
        for kind, label, payload in jobs:
            if kind == "task_api":
                fut = pool.submit(call_model, payload["sc"], payload["info"], payload["sys"], payload["prompt"], cfg)
                futs[fut] = (label, "api")
            elif kind == "task_self_wait":
                fut = pool.submit(wait_self_file, Path(payload["self_file"]), args.wait_self_sec,
                                  label, payload["model"], payload["identity_note"])
                futs[fut] = (label, "self")
            elif kind == "task_unavailable":
                results.append({"seat": label, "model": payload["model"], "status": "unavailable",
                                "error": payload["error"], "latency_ms": 0, "file": "", "source": "api"})
            elif kind == "task_self_ready":
                path = out_dir / f"{label}.md"
                path.write_bytes(payload["bytes"])
                results.append({"seat": label, "model": payload.get("model", "in-session"), "status": "ok", "latency_ms": 0,
                                "source": "in-session-self-review", "returned_model": "in-session", "error": "",
                                "identity_note": payload["identity_note"], "file": str(path),
                                "file_sha256": sha256_bytes(payload["bytes"])})

        for fut in cf.as_completed(futs):
            label, kind = futs[fut]
            res = fut.result()
            res["seat"] = label
            raw = res.pop("_bytes", None)
            part = res.pop("partial_content", None)
            res.setdefault("source", "in-session-self-review" if kind == "self" else "api")
            if res["status"] == "ok":
                data = raw if raw is not None else res["content"].encode("utf-8")
                path = out_dir / f"{label}.md"
                path.write_bytes(data)
                res["file"] = str(path)
                res["file_sha256"] = sha256_bytes(data)
            elif res["status"] == "truncated" and part is not None:
                ppath = out_dir / f"{label}.partial.md"
                ppath.write_text(part, encoding="utf-8")
                res["partial_file"] = str(ppath)
            res.pop("content", None)
            results.append(res)

    order = {label: i for i, (_, label, _p) in enumerate(jobs)}
    results.sort(key=lambda r: order.get(r["seat"], 99))
    ok = [r for r in results if r.get("status") == "ok"]
    warnings = [f"{r['seat']}: {r['context_warning']}" for r in results if r.get("context_warning")]
    summary = {"mode": "tasks", "out_dir": str(out_dir), "duration_ms": int((time.time() - t0) * 1000),
               "total": len(results), "ok": len(ok), "warnings": warnings, "seats": results}
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))
    if len(ok) == len(results) and ok:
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
    ap = argparse.ArgumentParser(description="「自动审查v2」通用多 AI 并行调度引擎")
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
    ap.add_argument("--max-tokens", default="", help="配合 --setup-seat：如 max 或 32768")
    ap.add_argument("--from-codebuddy", default="", help="配合 --setup-seat：从 ~/.codebuddy/models.json 导入该模型接入参数")
    ap.add_argument("--config-file", default="", help="额外加载一份席位配置 JSON（覆盖用户配置与默认配置）")
    ap.add_argument("--out-dir", default="", help="输出目录（默认 runs/<时间戳>）")
    ap.add_argument("--models", default="", help="逗号分隔的席位名，只跑其中几席（拼错报错退出）")
    ap.add_argument("--self-seat", default="", help="由当前会话主模型亲自完成的席位名（默认取配置中 kind=in-session 的席位）")
    ap.add_argument("--self-file", default="", help="主模型自审意见文件（UTF-8 Markdown）")
    ap.add_argument("--retry-failed", action="store_true", help="只补跑失败/截断席，同材料同哈希的 ok 席结果复用")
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
                print(f"{s['seat']} -> {info['model']} | 可用 | 接口={info['endpoint']} | 上下文窗口={info['context_length']} | max_tokens={mt}")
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
    for s in seats:
        s2 = dict(s)
        s2["_self_file"] = str(self_file) if self_file else ""
        seat_cfgs.append(s2)

    plan, errors = build_seat_plan(seat_cfgs, effective_self_seat, self_file, args.wait_self_sec, args.self_model_claim)
    if errors:
        for e in errors:
            print("错误：" + e, file=sys.stderr)
        return 1

    prev_ok, notes = ({}, [])
    if args.retry_failed:
        prev_ok, notes = load_prev_ok(out_dir, prompt_hash, sys_hash)
    for n in notes:
        print("[续跑提示] " + n, file=sys.stderr)

    results, elapsed = run_plan(plan, system_prompt, prompt, cfg, out_dir, args.wait_self_sec,
                                prev_ok, prompt_hash, sys_hash)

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
               "total": len(results), "ok": len(ok), "warnings": warnings, "reuse_notes": notes, "seats": results}
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps(summary, ensure_ascii=False))
    if len(results) == 0:
        return 1
    if len(ok) == len(results):
        return 0
    return 2 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
