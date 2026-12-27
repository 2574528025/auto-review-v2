import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "auto-review-v2"
sys.path.insert(0, str(PKG / "scripts"))
import panel  # noqa: E402
import jury   # noqa: E402

tmp = Path(tempfile.mkdtemp(prefix="arv2-offline-"))
user_cfg = tmp / "user-home-config.json"
passed = []


def check(name, cond, extra=""):
    if not cond:
        raise AssertionError(f"FAIL: {name} | {extra}")
    passed.append(name)
    print("PASS:", name)


BASE_ENV = {k: v for k, v in os.environ.items() if not k.startswith("ARV2_")}
BASE_ENV["ARV2_USER_CONFIG"] = str(user_cfg)
BASE_ENV["CODEBUDDY_CURRENT_MODEL_ID"] = "some-other-main-model"


def run_cli(script, argv, env_extra=None):
    env = dict(BASE_ENV)
    if env_extra:
        env.update(env_extra)
    p = subprocess.run([sys.executable, str(PKG / "scripts" / script)] + argv,
                       capture_output=True, text=True, encoding="utf-8", env=env, timeout=90)
    return p.returncode, p.stdout, p.stderr


# 1. 预检与通用自审席
rc, so, se = run_cli("panel.py", ["--list"])
check("无API配置时预检退出2且自审席可用", rc == 2 and "self -> 主模型自审" in so and "可用（" in so, (rc, so))
check("预检提示不含本机用户目录路径", Path.home().as_posix() not in so and "C:/Users" not in so)

sf = tmp / "self.md"
sf.write_text("## 结论\nCOMMENT\n## 发现\n- [P1] a.py:1 | x | y | z | w\n", encoding="utf-8")
rc, so, se = run_cli("panel.py", ["--prompt", "hi", "--out-dir", str(tmp / "s_self"), "--models", "self",
                                  "--self-seat", "self", "--self-file", str(sf)])
j = json.loads((tmp / "s_self" / "summary.json").read_text(encoding="utf-8"))
check("非K3.2主模型也可担任自审席且如实记录模型ID", rc == 0 and j["seats"][0]["model"] == "some-other-main-model"
      and j["seats"][0]["source"] == "in-session-self-review", (rc, se))

rc, so, se = run_cli("panel.py", ["--prompt", "hi", "--models", "self", "--self-seat", "self",
                                  "--self-file", str(sf), "--self-model-claim", "claimed-different-model"])
check("环境模型与声明模型不一致时拒绝自审收编(exit 1)", rc == 1 and "不一致" in se)

rc, so, se = run_cli("panel.py", ["--prompt", "hi", "--models", "model-bb"])
check("拼错席位名报错(exit 1)", rc == 1 and "未知席位名" in se)

# 2. --setup-seat 写入用户目录 + 打码 + 环境变量覆盖
rc, so, se = run_cli("panel.py", ["--setup-seat", "model-a", "--base-url", "http://127.0.0.1:9/v1",
                                  "--model", "m-alpha", "--api-key", "sk-secret123456789"])
saved = json.loads(user_cfg.read_text(encoding="utf-8"))
check("setup-seat 写入用户配置且输出打码", rc == 0 and saved["seats"]["model-a"]["api_key"] == "sk-secret123456789"
      and "sk-secret123456789" not in so)

rc, so, se = run_cli("panel.py", ["--list"], {
    "ARV2_MODEL_B_BASE_URL": "http://127.0.0.1:9/v1",
    "ARV2_MODEL_B_MODEL": "m-beta",
    "ARV2_MODEL_B_API_KEY": "sk-b123456789",
})
check("setup-seat 后配合环境变量预检全通(exit 0)", rc == 0, (rc, so))

# 3. call_model 单测（mock http_post_json）
orig_http = panel.http_post_json
info = {"seat": "model-a", "model": "deepseek-chat", "endpoint": "http://x/v1/chat/completions",
        "key": "uuid-key-abcdef123456", "context_length": None, "max_output_tokens": None}
try:
    panel.http_post_json = lambda *a, **kw: (200, {"model": "deepseek-chat", "choices": [
        {"finish_reason": "length", "message": {"content": "半截"}}], "usage": {"completion_tokens": 999}}, "{}")
    r = panel.call_model({"max_tokens": "max"}, info, "s", "p", {"max_tokens_fallback": 32768})
    check("finish_reason=length 正文非空也判 truncated", r["status"] == "truncated")

    calls = []
    def fake_max_tokens_too_big(url, payload, headers, timeout):
        calls.append(dict(payload))
        if payload.get("max_tokens", 0) > 8192:
            return 400, {}, '{"error":{"message":"max_tokens is too large, maximum 8192 allowed"}}'
        return 200, {"model": "deepseek-chat", "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]}, "{}"
    panel.http_post_json = fake_max_tokens_too_big
    r = panel.call_model({"max_tokens": "max"}, info, "s", "p", {"max_tokens_fallback": 32768})
    check("API报max_tokens超上限时自动降额重试成功并记录", r["status"] == "ok" and r["max_tokens"] == 8192 and len(calls) == 2, r)

    def fake_temp_unsupported(url, payload, headers, timeout):
        if "temperature" in payload:
            return 400, {}, '{"error":{"message":"Unsupported parameter: temperature"}}'
        return 200, {"model": "deepseek-chat", "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]}, "{}"
    panel.http_post_json = fake_temp_unsupported
    r = panel.call_model({"max_tokens": 4096}, info, "s", "p", {})
    check("接口不支持temperature时自动去掉重试成功", r["status"] == "ok" and "temperature" in r.get("param_adjustments", [""])[0])

    panel.http_post_json = lambda *a, **kw: (200, {"model": "spark-x2.6", "choices": [
        {"finish_reason": "stop", "message": {"content": "wrong model"}}]}, "{}")
    r = panel.call_model({"max_tokens": 4096}, info, "s", "p", {})
    check("请求deepseek返回spark判fallback拦截", r["status"] == "fallback")

    panel.http_post_json = lambda *a, **kw: (401, {}, '{"error":"bad key uuid-key-abcdef123456"}')
    r = panel.call_model({"max_tokens": 4096}, info, "s", "p", {})
    check("非sk格式Key在报错信息中被脱敏", "uuid-key-abcdef123456" not in r["error"], r["error"])
finally:
    panel.http_post_json = orig_http

check("normalize_endpoint 兼容根地址/v1/完整路径",
      panel.normalize_endpoint("https://api.deepseek.com") == "https://api.deepseek.com/v1/chat/completions"
      and panel.normalize_endpoint("https://api.deepseek.com/v1") == "https://api.deepseek.com/v1/chat/completions"
      and panel.normalize_endpoint("https://api.deepseek.com/v1/chat/completions") == "https://api.deepseek.com/v1/chat/completions")


# 4. 真实本地 HTTP 服务 + 子进程 CLI 测真并行重叠
API_DELAY = 3.0


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.endswith("/models"):
            body = json.dumps({"data": [{"id": "m-alpha", "context_length": 1000000, "max_output_tokens": 32000},
                                        {"id": "m-beta", "context_length": 1000000, "max_output_tokens": 32000}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        req = json.loads(self.rfile.read(length).decode("utf-8"))
        time.sleep(API_DELAY)
        model = req.get("model", "")
        content = f"## 发现\n- [P1] t.py:1 | {model}发现的问题 | 触发 | 证据 | 修法\n"
        body = json.dumps({"model": model, "choices": [{"finish_reason": "stop", "message": {"content": content}}],
                           "usage": {"completion_tokens": 60}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{port}/v1"
api_env = {
    "ARV2_MODEL_A_BASE_URL": base, "ARV2_MODEL_A_MODEL": "m-alpha", "ARV2_MODEL_A_API_KEY": "k-a-123456",
    "ARV2_MODEL_B_BASE_URL": base, "ARV2_MODEL_B_MODEL": "m-beta", "ARV2_MODEL_B_API_KEY": "k-b-123456",
}

self_late = tmp / "late-self.md"
t0 = time.time()
def write_late():
    time.sleep(2.5)
    self_late.write_text("## 发现\n- [P1] t.py:2 | 主模型自审发现 | 触发 | 证据 | 修法\n", encoding="utf-8")
th = threading.Thread(target=write_late)
th.start()
rc, so, se = run_cli("panel.py", ["--prompt", "测试材料", "--out-dir", str(tmp / "p1"),
                                  "--self-seat", "self", "--self-file", str(self_late),
                                  "--wait-self-sec", "30"], env_extra=api_env)
th.join()
wall = time.time() - t0
j = json.loads((tmp / "p1" / "summary.json").read_text(encoding="utf-8"))
check(f"真三席重叠并行成功（总耗时 {wall:.2f}s < 5s，串行应>5.5s）", rc == 0 and j["ok"] == 3 and wall < 5.0, (rc, wall, se))
check("self 与 API 结果文件名符合 jury 默认席位", (tmp / "p1" / "self.md").is_file()
      and (tmp / "p1" / "model-a.md").is_file() and (tmp / "p1" / "model-b.md").is_file())

# tasks-json 并发重叠
tself = tmp / "tself.md"
tasks_p = tmp / "tasks.json"
tasks_p.write_text(json.dumps({"tasks": [
    {"id": "t1", "seat": "model-a", "prompt": "a"},
    {"id": "t2", "model": "m-beta", "base_url": base, "api_key_env": "ARV2_MODEL_B_API_KEY", "prompt": "b"},
    {"id": "ts", "self": True, "self_file": str(tself)},
]}), encoding="utf-8")
t0 = time.time()
def write_tself():
    time.sleep(2.0)
    tself.write_text("自审分片完成", encoding="utf-8")
th = threading.Thread(target=write_tself)
th.start()
rc, so, se = run_cli("panel.py", ["--tasks-json", str(tasks_p), "--out-dir", str(tmp / "pt"),
                                  "--wait-self-sec", "30"], env_extra=api_env)
th.join()
wall = time.time() - t0
tj = json.loads((tmp / "pt" / "summary.json").read_text(encoding="utf-8"))
check(f"tasks-json 多任务(含自审+自定义接口)并发重叠成功({wall:.2f}s)", rc == 0 and tj["ok"] == 3 and wall < 5.0, (rc, wall))

# --retry-failed 同材料复用、异材料重跑
rc, so, se = run_cli("panel.py", ["--prompt", "测试材料", "--out-dir", str(tmp / "p1"),
                                  "--models", "model-a", "--retry-failed"], env_extra=api_env)
j2 = json.loads((tmp / "p1" / "summary.json").read_text(encoding="utf-8"))
check("--retry-failed 同材料哈希复用成功结果", rc == 0 and j2["seats"][0].get("reused") is True)

# 5. jury 通用席位前缀 A/B/C 与流程测试
rev = tmp / "rev"
rev.mkdir()
(rev / "self.md").write_text("## 发现\n- [P1] a.py:1 | 问题一\n- [P2] a.py:9 | 问题二独有\n", encoding="utf-8")
(rev / "model-a.md").write_text("## 发现\n- [P1] a.py:1 | 问题一\n", encoding="utf-8")
(rev / "model-b.md").write_text("## 发现\n- [P2] b.py:3 | 旧残留文件不该读\n", encoding="utf-8")


def mk_sum(seat, st, fn):
    p = rev / fn
    b = p.read_bytes() if p.exists() else b""
    return {"seat": seat, "status": st, "file": str(p) if st == "ok" else "",
            "file_sha256": jury.sha256_bytes(b) if st == "ok" else ""}


(rev / "summary.json").write_text(json.dumps({"seats": [
    mk_sum("self", "ok", "self.md"), mk_sum("model-a", "ok", "model-a.md"), mk_sum("model-b", "truncated", "model-b.md")
]}), encoding="utf-8")

mi = tmp / "mi.md"
mi.write_text("### [M01] 问题一\n- 对应原始发现：A01, B01\n", encoding="utf-8")
out_md = tmp / "merged.md"
rc, so, se = run_cli("jury.py", ["merge", "--merged-items", str(mi), "--review-dir", str(rev), "--out", str(out_md)])
check("merge 不采信非 ok 残留文件且检出 A02 未交代、model-b 缺席(exit 3)",
      rc == 3 and "A02" in so and "model-b" not in json.loads(so)["participating_seats"], (rc, so))

(rev / "model-b.md").write_text("## 发现\n- [P2] b.py:3 | 第三席独有发现\n", encoding="utf-8")
(rev / "summary.json").write_text(json.dumps({"seats": [
    mk_sum("self", "ok", "self.md"), mk_sum("model-a", "ok", "model-a.md"), mk_sum("model-b", "ok", "model-b.md")
]}), encoding="utf-8")
mi.write_text("### [M01] 问题一\n- 代码里有个变量叫 A02\n- 对应原始发现：A01, B01\n", encoding="utf-8")
rc, so, se = run_cli("jury.py", ["merge", "--merged-items", str(mi), "--review-dir", str(rev), "--out", str(out_md)])
check("正文变量名 A02 不算覆盖交代，A02 与 C01 均被检出", rc == 3 and "A02" in so and "C01" in so, (rc, so))

reasons = tmp / "reasons.txt"
reasons.write_text("A02: 需要特殊 root 环境才触发，本项目不适用\n", encoding="utf-8")
mi.write_text("### [M01] 问题一\n- 位置：a.py:1\n- 对应原始发现：A01, B01\n\n### [M02] 问题三\n- 位置：b.py:3\n- 对应原始发现：C01\n", encoding="utf-8")
rc, so, se = run_cli("jury.py", ["merge", "--merged-items", str(mi), "--review-dir", str(rev), "--out", str(out_md),
                                 "--allow-unmatched", str(reasons)])
check("补齐 A02 不并入理由后 merge exit 0 并输出 prefix_map", rc == 0 and json.loads(so)["prefix_map"] == {"self": "A", "model-a": "B", "model-b": "C"})

src = tmp / "source.md"
src.write_text("1→import os\n2→def run(cmd):\n3→    os.system(cmd)\n", encoding="utf-8")
run_cli("jury.py", ["build-jury-prompt", "--source", str(src), "--items", str(out_md.parent / "items.json"),
                    "--out", str(tmp / "jp.md")])

jury_dir = tmp / "jury"
jury_dir.mkdir()
vote_ok = "## 复审票决\n- M01 | 存在:是 | 可行:是 | 理由:证据成立\n- M02 | 存在:是 | 可行:是 | 理由:同意\n"
for s in ("self", "model-a", "model-b"):
    (jury_dir / f"{s}.md").write_text(vote_ok, encoding="utf-8")
rc, so, se = run_cli("jury.py", ["tally-jury", "--items", str(out_md.parent / "items.json"),
                                 "--jury-dir", str(jury_dir), "--out-dir", str(jury_dir)])
jr = json.loads((jury_dir / "jury-result.json").read_text(encoding="utf-8"))
check("三席全投 是+是 时 safe_to_modify=true 且全放行(exit 0)", rc == 0 and jr["safe_to_modify"] is True and jr["approved_ids"] == ["M01", "M02"])

(jury_dir / "model-a.md").write_text(vote_ok + "- M02 | 存在:否 | 可行:不适用 | 理由:冲突票\n", encoding="utf-8")
rc, so, se = run_cli("jury.py", ["tally-jury", "--items", str(out_md.parent / "items.json"),
                                 "--jury-dir", str(jury_dir), "--out-dir", str(jury_dir)])
jr = json.loads((jury_dir / "jury-result.json").read_text(encoding="utf-8"))
check("同编号冲突票判该议题不放行但不误判满席无效", rc == 0 and jr["approved_ids"] == ["M01"] and jr["unapproved_ids"] == ["M02"])

(jury_dir / "model-a.md").write_text("## 复审票决\n- M01 | 存在:是 | 可行:是 | 理由:成立\n", encoding="utf-8")
rc, so, se = run_cli("jury.py", ["tally-jury", "--items", str(out_md.parent / "items.json"),
                                 "--jury-dir", str(jury_dir), "--out-dir", str(jury_dir)])
jr = json.loads((jury_dir / "jury-result.json").read_text(encoding="utf-8"))
check("漏投票导致 safe_to_modify=false(exit 2)", rc == 2 and jr["safe_to_modify"] is False)

# 恢复 M01 放行、M02 不放行场景供 Stage3 测试
(jury_dir / "model-a.md").write_text("## 复审票决\n- M01 | 存在:是 | 可行:是 | 理由:成立\n- M02 | 存在:是 | 可行:需调整 | 理由:参数化更好\n", encoding="utf-8")
(jury_dir / "self.md").write_text("## 复审票决\n- M01 | 存在:是 | 可行:是 | 理由:成立\n- M02 | 存在:是 | 可行:需调整 | 理由:要改\n", encoding="utf-8")
(jury_dir / "model-b.md").write_text("## 复审票决\n- M01 | 存在:是 | 可行:是 | 理由:成立\n- M02 | 存在:是 | 可行:需调整 | 理由:再议\n", encoding="utf-8")
rc, so, se = run_cli("jury.py", ["tally-jury", "--items", str(out_md.parent / "items.json"),
                                 "--jury-dir", str(jury_dir), "--out-dir", str(jury_dir)])
check("混合票决：M01 放行、M02 未放行且退出码 0", rc == 0 and json.loads(so)["safe_to_modify"] is True)

cur = tmp / "current-source.md"
cur.write_text("1→import subprocess\n2→def run(cmd):\n3→    subprocess.run([cmd], check=True)\n", encoding="utf-8")
rc, so, se = run_cli("jury.py", ["build-delib-prompt", "--source", str(src), "--current-source", str(cur),
                                 "--pack", str(jury_dir / "unapproved-pack.md"), "--out", str(tmp / "dp.md")])
dp_text = (tmp / "dp.md").read_text(encoding="utf-8")
check("delib-prompt 含当前代码与禁止回退清单", rc == 0 and "subprocess.run([cmd]" in dp_text and "禁止回退" in dp_text)

delib_dir = tmp / "delib"
delib_dir.mkdir()
sec_good = "### [M02]\n- 问题存不存在：有这个问题\n- 会造成什么影响：可能执行危险命令\n- 怎么修：改用列表参数\n- 我的建议：建议直接改\n"
(delib_dir / "self.md").write_text(sec_good, encoding="utf-8")
(delib_dir / "model-a.md").write_text("**### [M02]**\n- **问题存不存在**：有\n- **会造成什么影响**：风险\n- **怎么修**：\n```python\nsubprocess.run([\"ls\"])\n```\n- **我的建议**：改\n", encoding="utf-8")
(delib_dir / "model-b.md").write_text(sec_good, encoding="utf-8")
modlog = tmp / "mod-log.md"
modlog.write_text("M01 已参数化修复并备份", encoding="utf-8")
fr = tmp / "final.md"
rc, so, se = run_cli("jury.py", ["final-report", "--jury-result", str(jury_dir / "jury-result.json"),
                                 "--delib-dir", str(delib_dir), "--mod-log", str(modlog), "--out", str(fr)])
check("final-report 兼容粗体Markdown且代码块内换行不截断(exit 0, missing_stage3=[])",
      rc == 0 and json.loads(so)["missing_stage3"] == [], (rc, so))

(delib_dir / "model-b.md").write_text("### [M02]\n- 问题存不存在：有\n", encoding="utf-8")
rc, so, se = run_cli("jury.py", ["final-report", "--jury-result", str(jury_dir / "jury-result.json"),
                                 "--delib-dir", str(delib_dir), "--out", str(fr)])
check("final-report 缺四要素判 exit 2 并列 missing_stage3", rc == 2 and json.loads(so)["missing_stage3"])

rc, so, se = run_cli("jury.py", ["record-decisions", "--jury-result", str(jury_dir / "jury-result.json"),
                                 "--decisions-text", "M99 改", "--out", str(tmp / "d_bad.json")])
check("record-decisions 拦截越权编号 M99(exit 1)", rc == 1 and not (tmp / "d_bad.json").exists())

rc, so, se = run_cli("jury.py", ["record-decisions", "--jury-result", str(jury_dir / "jury-result.json"),
                                 "--decisions-text", "M02 按 model-a 的方案改; M01 不改", "--out", str(tmp / "d_ok.json")])
dj = json.loads((tmp / "d_ok.json").read_text(encoding="utf-8"))
check("record-decisions 支持未放行改/已放行撤回", rc == 0 and {d["id"]: d["action"] for d in dj["decisions"]} == {"M02": "apply", "M01": "skip"})

srv.shutdown()
print(f"\n全部 {len(passed)} 项离线断言通过！测试临时目录：{tmp}")
