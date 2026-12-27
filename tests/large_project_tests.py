"""大项目 / 超长任务防卡死与分片全流程离线测试（零第三方依赖，自起本地 HTTP 服务）。"""
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "auto-review-v2"
SCRIPTS = PKG / "scripts"
sys.path.insert(0, str(SCRIPTS))
import jury  # noqa: E402
import panel  # noqa: E402

tmp = Path(tempfile.mkdtemp(prefix="arv2-large-"))
user_cfg = tmp / "user-config.json"
BASE_ENV = {k: v for k, v in os.environ.items() if not k.startswith("ARV2_")}
BASE_ENV["ARV2_USER_CONFIG"] = str(user_cfg)
BASE_ENV["CODEBUDDY_CURRENT_MODEL_ID"] = "test-main-model"
passed = []


def check(name, cond, extra=""):
    if not cond:
        raise AssertionError(f"FAIL: {name} | {extra}")
    passed.append(name)
    print("PASS:", name, flush=True)


def run_cli(script, argv, env_extra=None, timeout=90):
    env = dict(BASE_ENV)
    if env_extra:
        env.update(env_extra)
    p = subprocess.run([sys.executable, str(SCRIPTS / script)] + argv,
                       capture_output=True, text=True, encoding="utf-8", env=env, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


# ---------------- 可控行为模拟服务器 ----------------
STATE = {
    "mode": "normal",            # normal | trickle | fail500 | slow | mark3_fail
    "active": 0,
    "max_active": 0,
    "received_prompts": [],
    "count_500": 0,
}
LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        b = b'{"data": []}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        req = json.loads(raw.decode("utf-8"))
        user_content = next((m["content"] for m in req["messages"] if m["role"] == "user"), "")
        model = req.get("model", "m")
        with LOCK:
            STATE["received_prompts"].append(user_content[:120])

        if STATE["mode"] == "trickle":
            # 每 0.4s 发几个字节持续滴水，永不发完：验证硬截止时间（不是只看 socket 空闲）能杀掉它
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            try:
                for _ in range(40):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    time.sleep(0.4)
            except Exception:
                pass
            return

        if STATE["mode"] == "fail500":
            time.sleep(0.05)
            b = b'{"error":"simulated upstream 500"}'
            self.send_response(500)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            with LOCK:
                STATE["count_500"] += 1
            return

        delay = 1.4 if STATE["mode"] == "slow" else 0.35
        with LOCK:
            STATE["active"] += 1
            STATE["max_active"] = max(STATE["max_active"], STATE["active"])
        try:
            time.sleep(delay)
            if STATE["mode"] == "mark3_fail" and "分片3标记" in user_content:
                b = b'{"error":"fail shard3"}'
                self.send_response(500)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
                return
            body = json.dumps({
                "model": model,
                "choices": [{"finish_reason": "stop", "message": {"content": f"ok-{model}-{len(user_content)}"}}],
                "usage": {"completion_tokens": 20},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        finally:
            with LOCK:
                STATE["active"] -= 1


srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{port}/v1"
api_env = {
    "ARV2_MODEL_A_BASE_URL": base, "ARV2_MODEL_A_MODEL": "m-alpha", "ARV2_MODEL_A_API_KEY": "k-a-123456",
    "ARV2_MODEL_B_BASE_URL": base, "ARV2_MODEL_B_MODEL": "m-beta", "ARV2_MODEL_B_API_KEY": "k-b-123456",
}

# 1. 慢滴字节硬截止拦截：idle timeout 给 8s 但硬预算给 3s，必须在 ~5s 内判失败退出
STATE["mode"] = "trickle"
t0 = time.time()
rc, so, se = run_cli("panel.py", ["--prompt", "hi", "--models", "model-a", "--out-dir", str(tmp / "trickle"),
                                  "--timeout-sec", "8", "--hard-timeout-sec", "3"], env_extra=api_env)
wall = time.time() - t0
sdata = json.loads((tmp / "trickle" / "summary.json").read_text(encoding="utf-8"))
check(f"服务器慢滴字节挂起时硬截止生效（实际 {wall:.2f}s 退出，远小于旧版 600s）",
      rc == 1 and sdata["ok"] == 0 and wall < 7.0 and "硬截止" in sdata["seats"][0]["error"], (rc, wall, sdata["seats"][0]["error"]))

# 2. 持续 500 重试收敛：默认 max_net_retries=1 → 总请求数应恰好为 2 而非无限/3次
STATE["mode"] = "fail500"
with LOCK:
    STATE["count_500"] = 0
t0 = time.time()
rc, so, se = run_cli("panel.py", ["--prompt", "hi", "--models", "model-a", "--out-dir", str(tmp / "f500")], env_extra=api_env)
wall = time.time() - t0
check("持续 HTTP 500 只重试 1 次（总请求=2）且 2 秒内快速失败", rc == 1 and STATE["count_500"] == 2 and wall < 5.0,
      (rc, STATE["count_500"], wall))

# 3. 并发上限：8 任务给 --max-concurrency 2 时服务端观测到最大并发 <= 2
STATE["mode"] = "slow"
with LOCK:
    STATE["max_active"] = 0
t_tasks = tmp / "conc_tasks.json"
t_tasks.write_text(json.dumps({"tasks": [{"id": f"t{i}", "seat": "model-a", "prompt": f"q{i}"} for i in range(8)]}), encoding="utf-8")
rc, so, se = run_cli("panel.py", ["--tasks-json", str(t_tasks), "--out-dir", str(tmp / "conc2"), "--max-concurrency", "2",
                                  "--heartbeat-sec", "0.5"], env_extra=api_env)
max_a = STATE["max_active"]
check(f"并发上限生效（--max-concurrency 2 实测最大并发 {max_a} <= 2，8 单全部 ok）", rc == 0 and max_a <= 2 and max_a >= 1, (rc, max_a))
check("运行中 stderr 输出启动/完成与周期心跳日志（不再黑盒静默）",
      "[启动]" in se and "[完成" in se and "[心跳]" in se, se[-500:])

# 4. tasks-json 断点续跑 --resume：部分失败后补跑只重发失败分片；改材料后对应分片自动失效重跑
STATE["mode"] = "mark3_fail"
with LOCK:
    STATE["received_prompts"] = []
r_tasks = tmp / "resume_tasks.json"
mk_tasks = lambda p2: {"tasks": [
    {"id": "S001__model-a", "seat": "model-a", "prompt": "分片1正常"},
    {"id": "S002__model-a", "seat": "model-a", "prompt": p2},
    {"id": "S003__model-a", "seat": "model-a", "prompt": "分片3标记"},
]}
r_tasks.write_text(json.dumps(mk_tasks("分片2正常")), encoding="utf-8")
resume_dir = tmp / "resume_out"
rc1, so1, _ = run_cli("panel.py", ["--tasks-json", str(r_tasks), "--out-dir", str(resume_dir)], env_extra=api_env)
check("3 个任务中 1 个失败时退出码 2 且 summary.json 完整落盘（2 ok / 1 error）",
      rc1 == 2 and json.loads(so1)["ok"] == 2 and len(json.loads(so1)["seats"]) == 3, (rc1, so1))

STATE["mode"] = "normal"
with LOCK:
    STATE["received_prompts"] = []
rc2, so2, _ = run_cli("panel.py", ["--tasks-json", str(r_tasks), "--out-dir", str(resume_dir), "--resume"], env_extra=api_env)
with LOCK:
    sent2 = list(STATE["received_prompts"])
check("--resume 断点续跑只重发失败分片、复用 2 个成功分片且最终退出码 0",
      rc2 == 0 and len(sent2) == 1 and "分片3标记" in sent2[0] and json.loads(so2)["ok"] == 3, (rc2, sent2))

r_tasks.write_text(json.dumps(mk_tasks("分片2材料已修改")), encoding="utf-8")
with LOCK:
    STATE["received_prompts"] = []
rc3, so3, _ = run_cli("panel.py", ["--tasks-json", str(r_tasks), "--out-dir", str(resume_dir), "--resume"], env_extra=api_env)
with LOCK:
    sent3 = list(STATE["received_prompts"])
check("断点续跑遇到某分片材料哈希变化时只重跑变化分片",
      rc3 == 0 and len(sent3) == 1 and "分片2材料已修改" in sent3[0], (rc3, sent3))

# 5. shard.py build：多文件 + 单文件超预算切分保留原行号 + 排除 node_modules 与二进制 + 跳过超大文件
src_root = tmp / "bigproj" / "src"
(src_root / "pkg").mkdir(parents=True)
(tmp / "bigproj" / "node_modules").mkdir(parents=True)
for i in range(20):
    (src_root / "pkg" / f"mod{i}.py").write_text(
        f"def f{i}(x):\n    return x + {i}\n" * 30, encoding="utf-8")
(tmp / "bigproj" / "node_modules" / "junk.py").write_text("os.system('bad')", encoding="utf-8")
(src_root / "binary.py").write_bytes(b"abc\x00def")
# 超大单文件（~120KB 代码）用于测跨段切分
big_lines = [f"def handler_{i}(req):\n    return req['k{i}'] + {i}" for i in range(1800)]
(src_root / "huge.py").write_text("\n".join(big_lines) + "\n", encoding="utf-8")

s1_work = tmp / "s1-shards"
rc, so, se = run_cli("shard.py", ["build", "--source-dir", str(tmp / "bigproj"), "--shard-chars", "25000",
                                  "--out-dir", str(s1_work)])
binfo = json.loads(so)
manifest_path = Path(binfo["manifest"])
manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
check(f"大项目自动分片成功（{binfo['total_files']} 个代码文件拆成 {binfo['batches']} 片，跳过二进制与 node_modules）",
      rc == 0 and binfo["batches"] >= 3 and binfo["skipped_files"] == 1 and binfo["api_tasks"] == binfo["batches"] * 2,
      (rc, binfo))
source_all = Path(binfo["source_md"]).read_text(encoding="utf-8")
check("分片拼接的完整 source.md 保留原文件路径与行号定位且切分不丢行",
      "### 文件：bigproj/src/huge.py" in source_all and "1799 | def handler_899" in source_all and "1800 |     return req" in source_all and "junk.py" not in source_all,
      len(source_all))
ctx_test = jury.select_source_context(source_all, ["- 位置：src/huge.py:1800 | 问题"], 4000)
check("相关代码窗口抽取能把紧凑格式还原成 路径:行号 定位并取到目标行",
      "bigproj/src/huge.py:1800" in ctx_test and "handler_899" in ctx_test, ctx_test[:300])

# 模拟 API 结果落盘到 panel 输出目录（带合法 summary + sha）
s1_api = tmp / "s1-api-results"
s1_api.mkdir()
api_rows = []
for tid in binfo["batch_ids"]:
    for seat in ("model-a", "model-b"):
        fp = s1_api / f"{tid}__{seat}.md"
        txt = (f"## 结论\nCOMMENT\n\n## 发现\n- [P1] src/huge.py:10 | SQL拼接风险({tid}) | 外部输入 | x=1 | 参数化\n\n"
               f"## 存疑\n- 无\n")
        fp.write_text(txt, encoding="utf-8")
        api_rows.append({"seat": f"{tid}__{seat}", "status": "ok", "file": str(fp),
                         "file_sha256": jury.sha256_bytes(fp.read_bytes()), "source": "api"})
(s1_api / "summary.json").write_text(json.dumps({"seats": api_rows}, ensure_ascii=False), encoding="utf-8")

# 主模型自审逐片写文件（少写最后一片测试缺片拦截！）
self_s1_dir = Path(manifest["self_dir"])
for bid in manifest["batch_ids"][:-1]:
    (self_s1_dir / f"{bid}.md").write_text(
        "## 结论\nCOMMENT\n## 发现\n- [P2] src/pkg/mod0.py:5 | 逻辑小瑕疵 | 触发 | 证据 | 修法\n## 存疑\n- 无\n", encoding="utf-8")

stage1_out = tmp / "stage1"
rc, so, se = run_cli("shard.py", ["collect", "--manifest", str(manifest_path),
                                  "--api-results-dir", str(s1_api), "--out-dir", str(stage1_out)])
col1 = json.loads(so)
check("自审缺最后一个分片时 collect 判 self=partial 并返回退出码 3（缺片绝不冒充满席）",
      rc == 3 and col1["seats"]["self"]["status"] == "partial" and col1["seats"]["model-a"]["status"] == "ok", (rc, so))

# 补齐 self 最后一片后 collect 通过，merge 原生接受 summary+sha 且 prefix_map 正确
(bid_last := manifest["batch_ids"][-1])
(self_s1_dir / f"{bid_last}.md").write_text(
    "## 结论\nCOMMENT\n## 发现\n- [P2] src/pkg/mod0.py:5 | 逻辑小瑕疵 | 触发 | 证据 | 修法\n## 存疑\n- 无\n", encoding="utf-8")
rc, so, se = run_cli("shard.py", ["collect", "--manifest", str(manifest_path),
                                  "--api-results-dir", str(s1_api), "--out-dir", str(stage1_out)])
check("补齐自审分片后 collect 三席全 ok（exit 0）且每席原始发现已去重",
      rc == 0 and json.loads(so)["all_seats_ok"] is True, (rc, so))

# 读三席发现并做 merge 覆盖审计测试
t_self = (stage1_out / "self.md").read_text(encoding="utf-8")
t_a = (stage1_out / "model-a.md").read_text(encoding="utf-8")
t_b = (stage1_out / "model-b.md").read_text(encoding="utf-8")
f_self = len(jury.extract_findings("self", t_self, "A"))
f_a = len(jury.extract_findings("model-a", t_a, "B"))
f_b = len(jury.extract_findings("model-b", t_b, "C"))
# 20个分片里每个片都有 1 条相同 self 发现 → 去重后只剩 1 条 A01
check(f"跨分片重复自审发现自动去重（self {f_self} 条、model-a {f_a} 条、model-b {f_b} 条，B/C 按片各保留）",
      f_self == 1 and f_a == len(manifest["batch_ids"]) and f_b == f_a, (f_self, f_a, f_b))
mi = tmp / "merged-items.md"
b_uids = ", ".join(f"B{i:02d}" for i in range(1, f_a + 1))
c_uids = ", ".join(f"C{i:02d}" for i in range(1, f_b + 1))
mi.write_text(
    f"### [M01] SQL拼接风险\n- 位置：src/huge.py:10\n- 修复方案：参数化\n- 对应原始发现：A01, {b_uids}\n\n"
    f"### [M02] 逻辑小瑕疵\n- 位置：src/pkg/mod0.py:5\n- 修复方案：校验输入\n- 对应原始发现：{c_uids}\n", encoding="utf-8")
rc, so, se = run_cli("jury.py", ["merge", "--merged-items", str(mi), "--review-dir", str(stage1_out),
                                 "--out", str(tmp / "merged-review.md")])
check("分片汇总结果直接通过 jury.py merge 哈希与覆盖审计（exit 0，prefix_map A/B/C 正确）",
      rc == 0 and json.loads(so)["prefix_map"] == {"self": "A", "model-a": "B", "model-b": "C"}, (rc, so, se))

# 6. 分批复审 build-jury-prompt --batch-size → collect votes → tally-jury（含上下文窗口裁剪与漏票拦截）
items_j = tmp / "items.json"
items_j.write_text(json.dumps([
    {"id": f"M{i:02d}", "num": i, "title": f"议题{i}", "body": f"### [M{i:02d}] 议题{i}\n- 位置：src/huge.py:{i * 50}\n- 问题与触发条件：示例\n- 修复方案：修{i}"}
    for i in range(1, 9)
]), encoding="utf-8")
jb_dir = tmp / "jury-batches"
rc, so, se = run_cli("jury.py", ["build-jury-prompt", "--source", str(Path(binfo["source_md"])),
                                 "--items", str(items_j), "--batch-size", "3",
                                 "--context-chars", "6000", "--batch-dir", str(jb_dir)])
jman = json.loads((jb_dir / "manifest.json").read_text(encoding="utf-8"))
jtasks = json.loads((jb_dir / "tasks.json").read_text(encoding="utf-8"))["tasks"]
check("复审按 3 条一批拆为 3 批（B001..B003）且 tasks.json 含 API 席任务、主模型批次 prompt 落盘",
      rc == 0 and jman["batch_ids"] == ["B001", "B002", "B003"] and len(jtasks) == 6, (rc, so))
p_b1 = (jb_dir / "B001.prompt.md").read_text(encoding="utf-8")
p_b3 = (jb_dir / "B003.prompt.md").read_text(encoding="utf-8")
check("分批复审每批只含本批 M 编号且附带相关代码窗口、不塞全项目 500KB 源码",
      "M01" in p_b1 and "M04" not in p_b1.split("本批待复审的修改意见清单")[1] and len(p_b1) < 20000 and "相关代码" in p_b1
      and "M07" in p_b3, (len(p_b1),))

# 构造模型分批结果（M01 全员放行，M02 model-a 判需调整 → 未放行，其余全放行）
def write_jury_batch_results(self_overrides=None):
    api_dir = tmp / "jury-api-results"
    api_dir.mkdir(exist_ok=True)
    rows = []
    for t in jtasks:
        lbl = t["id"]
        prompt_t = Path(t["prompt_file"]).read_text(encoding="utf-8")
        ids = re.findall(r"\bM\d{2}\b", prompt_t.split("## 本批待复审的修改意见清单")[1].split("## 你的任务")[0])
        ids = list(dict.fromkeys(ids))
        lines = []
        for iid in ids:
            if iid == "M02" and lbl.endswith("model-a"):
                lines.append(f"- {iid} | 存在:是 | 可行:需调整 | 理由:需兼容边界")
            else:
                lines.append(f"- {iid} | 存在:是 | 可行:是 | 理由:证据成立")
        fp = api_dir / f"{lbl}.md"
        fp.write_text("## 复审票决\n" + "\n".join(lines) + "\n", encoding="utf-8")
        rows.append({"seat": lbl, "status": "ok", "file": str(fp), "file_sha256": jury.sha256_bytes(fp.read_bytes())})
    (api_dir / "summary.json").write_text(json.dumps({"seats": rows}), encoding="utf-8")
    self_dir = Path(jman["self_dir"])
    for bid, item_ids in jman["batch_item_ids"].items():
        lines = []
        for iid in item_ids:
            if self_overrides and iid in self_overrides:
                continue
            if iid == "M02":
                lines.append(f"- {iid} | 存在:是 | 可行:需调整 | 理由:主模型也要求小调整")
            else:
                lines.append(f"- {iid} | 存在:是 | 可行:是 | 理由:主模型核实存在")
        (self_dir / f"{bid}.md").write_text("## 复审票决\n" + "\n".join(lines) + "\n", encoding="utf-8")
    return api_dir


j_api_dir = write_jury_batch_results(self_overrides={"M04"})
j_final_dir = tmp / "jury-final"
rc, so, se = run_cli("shard.py", ["collect", "--manifest", str(jb_dir / "manifest.json"), "--kind", "votes",
                                  "--api-results-dir", str(j_api_dir), "--out-dir", str(j_final_dir)])
check("自审批次漏投 M04 时 collect 直接判 self=partial（exit 3）防止缺票进票决",
      rc == 3 and json.loads(so)["seats"]["self"]["status"] == "partial", (rc, so))

write_jury_batch_results()
rc, so, se = run_cli("shard.py", ["collect", "--manifest", str(jb_dir / "manifest.json"), "--kind", "votes",
                                  "--api-results-dir", str(j_api_dir), "--out-dir", str(j_final_dir)])
check("三席分票补全后 collect votes exit 0", rc == 0 and json.loads(so)["all_seats_ok"] is True)
rc, so, se = run_cli("jury.py", ["tally-jury", "--items", str(items_j), "--jury-dir", str(j_final_dir),
                                 "--out-dir", str(j_final_dir)])
jr = json.loads((j_final_dir / "jury-result.json").read_text(encoding="utf-8"))
check("分批票决汇总后 jury.py tally-jury 原生判定 M02 未放行、其余 7 项放行且 safe_to_modify=true",
      rc == 0 and jr["safe_to_modify"] is True and jr["approved_count"] == 7 and jr["unapproved_ids"] == ["M02"], (rc, so))

# 7. 分批大白话重审 build-delib-prompt --batch-size → collect delib → final-report
cur_src = tmp / "current-source.md"
cur_src.write_text(Path(binfo["source_md"]).read_text(encoding="utf-8").replace("return req['k", "return safe_get('k")[:200000], encoding="utf-8")
db_dir = tmp / "delib-batches"
rc, so, se = run_cli("jury.py", ["build-delib-prompt", "--source", str(Path(binfo["source_md"])),
                                 "--current-source", str(cur_src),
                                 "--pack", str(j_final_dir / "unapproved-pack.md"),
                                 "--batch-size", "1", "--context-chars", "8000", "--batch-dir", str(db_dir)])
dman = json.loads((db_dir / "manifest.json").read_text(encoding="utf-8"))
d_prompt = (db_dir / "D001.prompt.md").read_text(encoding="utf-8")
check("未放行项仅 1 个时只生成 1 个重审批次，且该批含禁止回退清单、当前代码片段而不叠原始全文",
      rc == 0 and dman["batch_ids"] == ["D001"] and "禁止回退" in d_prompt and "当前代码" in d_prompt and len(d_prompt) < 15000,
      (rc, len(d_prompt)))

d_api_dir = tmp / "delib-api-results"
d_api_dir.mkdir()
d_rows = []
for bid in dman["batch_ids"]:
    for seat in ("model-a", "model-b"):
        sec = (f"### [M02]\n- 问题存不存在：有这个问题\n- 会造成什么影响：边界数据会算错钱\n"
               f"- 怎么修：\n```python\ndef calc(x):\n    return x + 0.1\n```\n- 我的建议：建议直接改\n")
        fp = d_api_dir / f"{bid}__{seat}.md"
        fp.write_text(sec, encoding="utf-8")
        d_rows.append({"seat": f"{bid}__{seat}", "status": "ok", "file": str(fp), "file_sha256": jury.sha256_bytes(fp.read_bytes())})
(d_api_dir / "summary.json").write_text(json.dumps({"seats": d_rows}), encoding="utf-8")
for bid in dman["batch_ids"]:
    (Path(dman["self_dir"]) / f"{bid}.md").write_text(
        "### [M02]\n- 问题存不存在：有这个问题\n- 会造成什么影响：金额有尾差\n- 怎么修：用 Decimal 计算\n- 我的建议：建议直接改\n", encoding="utf-8")

d_final_dir = tmp / "delib-final"
rc, so, se = run_cli("shard.py", ["collect", "--manifest", str(db_dir / "manifest.json"), "--kind", "delib",
                                  "--api-results-dir", str(d_api_dir), "--out-dir", str(d_final_dir)])
check("分批直白重审 collect delib 汇总四要素（含代码块内冒号/换行）成功 exit 0", rc == 0, (rc, so))
fr_out = tmp / "final-report.md"
rc, so, se = run_cli("jury.py", ["final-report", "--jury-result", str(j_final_dir / "jury-result.json"),
                                 "--delib-dir", str(d_final_dir), "--out", str(fr_out)])
fr_txt = fr_out.read_text(encoding="utf-8")
check("jury.py final-report 直接接受分片重审汇总并完整保留代码块（exit 0, missing_stage3=[]）",
      rc == 0 and json.loads(so)["missing_stage3"] == [] and "def calc(x):" in fr_txt and "return x + 0.1" in fr_txt, (rc, so))

srv.shutdown()
# 5. 覆盖审计对超过 99 条的原始编号（如 B100）必须精确匹配，且不能把 B100 误算成 B10 已交代
_audit_items = [{"id": "M01", "body": "### [M01] x\n- 对应原始发现：B100\n"}]
_cov = jury.audit_coverage([{"uid": "B10", "raw": "a"}, {"uid": "B100", "raw": "b"}],
                           "### [M01] x\n- 对应原始发现：B100\n", _audit_items)
check("覆盖审计支持三位编号 B100 且不把 B100 误判为 B10 已交代",
      [x["uid"] for x in _cov["unmatched"]] == ["B10"], _cov)

# 6. 票决解析兼容省略「理由:」标签但 存在/可行 字段仍严格枚举（真实 DeepSeek 输出形态）
_vp, _vp_bad = jury.parse_votes("## 复审票决\n- M01 | 存在:是 | 可行:是 | users.py:6 拼接 SQL 风险成立\n- M02 | 存在:存疑 | 可行:不适用 | 上下文不足\n")
check("票决解析兼容省略 理由: 前缀且严格识别存在/可行字段",
      not _vp_bad and _vp["M01"]["pass"] is True and _vp["M02"]["pass"] is False and _vp["M02"]["exists"] == "unsure", str(_vp)[:200])

print(f"\n全部 {len(passed)} 项大项目防卡死/分片测试通过！临时目录：{tmp}")
