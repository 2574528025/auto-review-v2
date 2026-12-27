#!/usr/bin/env python3
"""「自动审查v2」超大型项目分片构建与汇总器（纯标准库）。

解决「大项目一次性塞全项目卡死 / 分片结果无法进入三审合并与票决」的结构性问题：
1. `build`：把大目录/多文件按字符预算拆成小分片，生成：
   - 每个分片一个自包含 prompt（<bid>.prompt.md，API 席与主模型自审共用同一份材料，保证公平盲审）；
   - 给外部 API 席的 tasks.json（任务 id = <bid>__<seat>，配 panel.py --tasks-json ... --resume 并发与断点续跑）；
   - 给主模型自审席的分片清单（manifest.json 中 batch_prompt_files 和 self_dir，主模型逐片独立写 <self_dir>/<bid>.md）；
   - 全项目拼接好的 source.md（带「相对路径:行号 | 代码」定位），供后续 build-jury-prompt 等命令直接使用。
2. `collect`：把各分片/批次结果按席位汇总成 jury.py 原生兼容的 <seat>.md + summary.json（含 sha256），支持三种：
   - findings（第一阶段审查）：合并各片「## 发现」「## 存疑」去重条目，交给 jury.py merge 做覆盖审计；
   - votes（第二阶段复审）：合并各批复审票决行（不吞冲突票），交给 jury.py tally-jury；
   - delib（第三阶段重审）：合并各批「### [Mxx]」四要素段落，交给 jury.py final-report。

严格红线：
- 只有某席所有分片/批次均有效（ok 且 sha 一致）且要求的议题/编号无缺失时，该席 summary status 才写为 ok；
  缺片/缺票默认标 partial，merge/tally-jury/final-report 会据此拒绝放行。
"""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jury  # noqa: E402
import panel  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_INCLUDE = (
    ".py,.js,.jsx,.ts,.tsx,.vue,.svelte,.java,.go,.c,.h,.cpp,.cc,.hpp,.cs,.rb,.php,.rs,.sql,"
    ".json,.yaml,.yml,.toml,.md,.txt,.html,.css,.scss,.sh,.bash,.zsh,.ps1,.bat,.kt,.kts,.swift,.scala,"
    ".lua,.r,.m,.mm,.gradle,.xml,.ini,.cfg,.env.example,.dockerfile"
)
DEFAULT_EXCLUDE = ".git,.hg,.svn,node_modules,dist,build,out,target,.venv,venv,__pycache__,.mypy_cache,.pytest_cache,vendor,.next,.nuxt,.cache,.idea,.vscode,coverage,review-runs"

SHARD_FMT = """## 结论
APPROVE | COMMENT | BLOCK（一句话理由）

## 发现
- [P0|P1|P2|P3] 文件:行号 | 问题 | 触发条件 | 证据（简短原文引用） | 最小修复建议
（每条发现单独一行、用 - 开头，不写多行大段代码；没有就写「- 无」）

## 存疑
- 无法确认的点及所需材料（逐条用 - 开头；没有就写「- 无」）"""


def build_prompt_for_shard(bid: str, idx: int, total: int, shard_body: str, context_note: str) -> str:
    return (
        f"你是一名独立代码审查员，正在审查一个超大项目的第 {idx}/{total} 个分片（分片编号 {bid}）。\n"
        + (f"项目背景补充：{context_note}\n" if context_note else "")
        + "只审查本分片给出的代码，不要臆测未给出文件的具体实现；跨文件关联存疑的写进「## 存疑」。\n"
        + "**速度要求**：优先挑真实高危问题（安全漏洞、崩溃、数据损坏/串改、资源泄漏、明显逻辑错误），风格类小问题忽略；"
        + "本分片最多报最关键的 12 条发现，每条一句话证据、修复建议简明，总输出控制在 1200 tokens 左右，直接给结论不寒暄。\n"
        + "定位格式：材料以 `### 文件：路径/文件.py` 标明文件，下面每行形如 `123 | 代码` 代表第 123 行；你报告位置时请写成 `文件:行号`（如 `app/utils/a.py:123`）。\n\n"
        + "输出格式（严格只用下面这三个二级标题，不要另起同级标题）：\n\n" + SHARD_FMT + "\n\n"
        + f"# 分片 {bid} 代码全文\n\n" + shard_body + "\n"
    )


def _collect_source_files(source_dirs: list[str], source_files: list[str], include_csv: str,
                          exclude_csv: str, max_file_kb: float) -> tuple[list[tuple[str, Path]], list[dict]]:
    inc = {x.strip().lower() for x in include_csv.split(",") if x.strip()}
    exc = {x.strip() for x in exclude_csv.split(",") if x.strip()}
    files: list[tuple[str, Path]] = []  # (relpath_label, abs_path)
    skipped: list[dict] = []
    seen_rel: set[str] = set()

    def _accept(p: Path) -> tuple[bool, str]:
        name = p.name.lower()
        if name in ("dockerfile", "makefile") or "dockerfile." in name:
            pass
        elif not any(name.endswith(ext) for ext in inc):
            return False, f"非目标扩展名（后缀不在 include 列表）"
        try:
            sz = p.stat().st_size
        except OSError as e:
            return False, f"无法读取文件状态: {e}"
        if sz > max_file_kb * 1024:
            return False, f"单文件 {sz // 1024}KB 超过 --max-file-kb={max_file_kb}KB（疑似生成物/压缩包，默认跳过）"
        try:
            head = p.read_bytes()[:4096]
            if b"\x00" in head:
                return False, "包含 NUL 字节，判定为二进制文件跳过"
        except OSError as e:
            return False, f"读取失败: {e}"
        return True, ""

    for sd in source_dirs:
        root = Path(sd).resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"--source-dir 不存在：{root}")
        prefix = root.name
        for dp, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in exc and not d.startswith(".git"))
            for fn in sorted(filenames):
                fp = Path(dp) / fn
                ok_f, why = _accept(fp)
                rel = (Path(prefix) / fp.relative_to(root)).as_posix()
                if not ok_f:
                    if "扩展名" not in why:
                        skipped.append({"file": rel, "reason": why})
                    continue
                if rel in seen_rel:
                    rel = f"{prefix}-{rel}"
                seen_rel.add(rel)
                files.append((rel, fp.resolve()))

    for sf in source_files:
        fp = Path(sf).resolve()
        if not fp.is_file():
            raise FileNotFoundError(f"--source-file 不存在：{fp}")
        ok_f, why = _accept(fp)
        rel = fp.name if fp.name not in seen_rel else (Path(fp.parent.name) / fp.name).as_posix()
        if not ok_f:
            skipped.append({"file": rel, "reason": why})
            continue
        seen_rel.add(rel)
        files.append((rel, fp))

    return files, skipped


def _file_chunks(rel: str, text: str, shard_chars: int, overlap_lines: int) -> list[str]:
    """把单文件按字符预算在换行处切开；超大文件分多段时保留原始行号并给相邻段少量重叠上下文。
    采用文件头标路径 + 行首只写行号的紧凑格式，避免每行重复几十字符路径撑爆分片预算。"""
    raw_lines = text.splitlines()
    if not raw_lines:
        raw_lines = [""]
    parts, cur, cur_chars, start_idx = [], [], 0, 0
    for i, line in enumerate(raw_lines):
        s = f"{i + 1} | {line}"
        if cur and cur_chars + len(s) + 1 > shard_chars - 120:
            parts.append("\n".join(cur))
            adv = max(1, i - start_idx - overlap_lines)
            start_idx = start_idx + adv
            cur, cur_chars = [], 0
            for k in range(start_idx, i):
                prev_s = f"{k + 1} | {raw_lines[k]}"
                cur.append(prev_s)
                cur_chars += len(prev_s) + 1
        cur.append(s)
        cur_chars += len(s) + 1
    if cur:
        parts.append("\n".join(cur))
    if len(parts) == 1:
        return [f"### 文件：{rel}\n" + parts[0]]
    out = []
    for j, body in enumerate(parts):
        out.append(f"### 文件：{rel}（第 {j + 1}/{len(parts)} 段，原始行号保持不变）\n" + body)
    return out


def cmd_build(args) -> int:
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    shard_chars = int(args.shard_chars)
    files, skipped = _collect_source_files(args.source_dir or [], args.source_file or [],
                                           args.include or DEFAULT_INCLUDE,
                                           args.exclude or DEFAULT_EXCLUDE,
                                           float(args.max_file_kb))
    if not files:
        print("错误：按当前 --source-dir/--source-file 与扩展名过滤后没有可审文件（可调 --include 或 --exclude）", file=sys.stderr)
        return 1

    chunks = []
    for rel, fp in files:
        t = fp.read_text(encoding="utf-8", errors="replace")
        for c in _file_chunks(rel, t, shard_chars, int(args.overlap_lines)):
            chunks.append((rel, c))

    # 首次适应递减（FFD）装包：大文件块优先放进最匹配的桶，避免顺序装包「半桶就封箱」造成分片数翻倍
    indexed = sorted(enumerate(chunks), key=lambda x: -len(x[1][1]))
    bins: list[list] = []
    bin_chars: list[int] = []
    for orig_idx, (rel, c) in indexed:
        placed = False
        clen = len(c) + 2
        for bi in range(len(bins)):
            if bin_chars[bi] + clen <= shard_chars:
                bins[bi].append((orig_idx, rel, c))
                bin_chars[bi] += clen
                placed = True
                break
        if not placed:
            bins.append([(orig_idx, rel, c)])
            bin_chars.append(clen)
    # 桶内恢复原始文件顺序，桶间按最早出现文件顺序排序，保证分片顺序可预测
    packs = []
    for b in sorted(bins, key=lambda b: min(x[0] for x in b)):
        b_sorted = sorted(b, key=lambda x: x[0])
        packs.append([(rel, c) for _i, rel, c in b_sorted])

    api_seats = [s.strip() for s in args.api_seats.split(",") if s.strip()]
    self_seat = args.self_seat.strip() or "self"
    all_seats = list(dict.fromkeys([self_seat] + api_seats))

    self_dir = out_dir / "self_shards"
    self_dir.mkdir(parents=True, exist_ok=True)
    batch_ids, prompts, prompt_files, batch_files = [], {}, {}, {}
    source_all_parts = []
    for i, pack in enumerate(packs):
        bid = f"S{i + 1:03d}"
        body = "\n\n".join(c for _r, c in pack)
        batch_ids.append(bid)
        batch_files[bid] = sorted({r for r, _c in pack})
        prompts[bid] = build_prompt_for_shard(bid, i + 1, len(packs), body, args.context_note or "")
        prompt_files[bid] = str((out_dir / f"{bid}.prompt.md").resolve())
        source_all_parts.append(body)

    for bid, text in prompts.items():
        (out_dir / f"{bid}.prompt.md").write_text(text, encoding="utf-8")

    task_items = []
    for bid in batch_ids:
        for seat in api_seats:
            task_items.append({
                "id": f"{bid}__{seat}",
                "seat": seat,
                "prompt_file": prompt_files[bid],
                "max_tokens": int(args.shard_max_tokens),
            })
    tasks_path = out_dir / "tasks.json"
    tasks_path.write_text(json.dumps({"tasks": task_items}, ensure_ascii=False, indent=2), encoding="utf-8")

    source_md = out_dir / "source.md"
    source_md.write_text("# 分片项目完整带行号材料\n\n" + "\n\n".join(source_all_parts) + "\n", encoding="utf-8")

    manifest = {
        "kind": "findings",
        "batch_prefix": "S",
        "batch_ids": batch_ids,
        "seats": all_seats,
        "self_seat": self_seat,
        "api_seats": api_seats,
        "self_dir": str(self_dir.resolve()),
        "batch_prompt_files": prompt_files,
        "batch_files": batch_files,
        "tasks_json": str(tasks_path.resolve()),
        "shard_chars": shard_chars,
        "files_included": [rel for rel, _fp in files],
        "skipped_files": skipped,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "batch_dir": str(out_dir), "manifest": str((out_dir / "manifest.json")),
        "total_files": len(files), "skipped_files": len(skipped), "batches": len(batch_ids),
        "batch_ids": batch_ids, "shard_chars": shard_chars,
        "api_tasks": len(task_items), "tasks_json": str(tasks_path),
        "self_dir": str(self_dir), "source_md": str(source_md),
        "next": {
            "api_run": f"python <SKILL_DIR>/scripts/panel.py --tasks-json {tasks_path} --out-dir <api_results_dir> --resume --max-concurrency 6",
            "self_work": f"主模型逐个读取 {out_dir} 下的 Sxxx.prompt.md 独立写自审到 {self_dir}/Sxxx.md（不读外审结果）",
            "collect": "python <SKILL_DIR>/scripts/shard.py collect --manifest <manifest.json> --api-results-dir <api_results_dir> --out-dir <stage1_dir>",
        },
    }, ensure_ascii=False))
    return 0


def _extract_section_bullets(text: str) -> tuple[list[str], list[str]]:
    findings, doubts, cur = [], [], None
    for line in text.splitlines():
        h = re.match(r"^#{2,3}[ \t]*(.+?)[ \t]*$", line)
        if h:
            title = h.group(1)
            cur = "f" if "发现" in title else ("d" if "存疑" in title else None)
            continue
        b = re.match(r"^[ \t]*[-*][ \t]+(.+?)[ \t]*$", line)
        if b and cur:
            val = b.group(1).strip()
            if not val or val.strip("。．.（）() ").lower() in {"无", "暂无", "没有", "none", "nil", "n/a"}:
                continue
            (findings if cur == "f" else doubts).append("- " + val)
    return findings, doubts


def _dedup(seq: list[str]) -> list[str]:
    seen, out = set(), []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _merge_seat_batches(kind: str, texts: list[str], manifest: dict) -> tuple[str, list[str]]:
    """返回 (合并后席位全文, 缺失的议题编号列表[仅 votes/delib 用])。"""
    item_ids_all = manifest.get("item_ids_all") or []
    if kind == "findings":
        f_all, d_all = [], []
        for t in texts:
            f, d = _extract_section_bullets(t)
            f_all.extend(f)
            d_all.extend(d)
        f_all, d_all = _dedup(f_all), _dedup(d_all)
        content = (
            "## 结论\nCOMMENT（分片汇总：共 " + str(len(f_all)) + " 条去重发现、" + str(len(d_all)) + " 条存疑；详见下列条目）\n\n"
            + "## 发现\n" + ("\n".join(f_all) if f_all else "- 无") + "\n\n"
            + "## 存疑\n" + ("\n".join(d_all) if d_all else "- 无") + "\n"
        )
        return content, []
    if kind == "votes":
        lines = []
        for t in texts:
            for line in t.splitlines():
                if jury.VOTE_LINE.match(line.strip()):
                    lines.append(line.strip())
        lines = _dedup(lines)
        content = "## 复审票决\n" + ("\n".join(lines) if lines else "（本席无有效票行）") + "\n"
        if item_ids_all:
            parsed, _w = jury.parse_votes(content)
            missing_items = [i for i in item_ids_all if i not in parsed]
        else:
            missing_items = []
        return content, missing_items
    # delib
    blocks, found_order = {}, []
    for t in texts:
        d = jury.parse_stage3(t)
        for iid in sorted(d.keys(), key=lambda x: int(x[1:]) if x[1:].isdigit() else 99999):
            if iid not in blocks and d[iid].strip():
                blocks[iid] = d[iid].strip()
                found_order.append(iid)
    if item_ids_all:
        ordered_ids = [i for i in item_ids_all if i in blocks]
        missing_items = [i for i in item_ids_all if i not in blocks]
    else:
        ordered_ids, missing_items = found_order, []
    content = "\n\n".join(f"### [{iid}]\n{blocks[iid]}" for iid in ordered_ids) + ("\n" if ordered_ids else "（无有效段落）\n")
    return content, missing_items


def cmd_collect(args) -> int:
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    kind = args.kind or manifest.get("kind", "findings")
    if kind not in ("findings", "votes", "delib"):
        print(f"错误：未知汇总类型 kind={kind}", file=sys.stderr)
        return 1
    batch_ids = manifest["batch_ids"]
    seats = manifest["seats"]
    self_seat = manifest.get("self_seat", "self")
    self_dir = Path(args.self_dir or manifest.get("self_dir") or (Path(args.manifest).parent / "self_batches"))

    api_by_label = {}
    if manifest.get("api_seats") or args.api_results_dir:
        if not args.api_results_dir:
            print("错误：存在外部 API 席时必须提供 --api-results-dir（panel.py 输出目录）", file=sys.stderr)
            return 1
        sp = Path(args.api_results_dir) / "summary.json"
        if not sp.is_file():
            print(f"错误：未找到 API 结果目录的 summary.json：{sp}", file=sys.stderr)
            return 1
        try:
            sdata = json.loads(sp.read_text(encoding="utf-8"))
            for r in sdata.get("seats", []):
                api_by_label[r.get("seat")] = r
        except Exception as e:
            print(f"错误：解析 {sp} 失败：{e}", file=sys.stderr)
            return 1

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    seat_summary, seat_stats = [], {}
    all_ok = True

    for seat in seats:
        is_self = seat == self_seat
        texts, missing, missing_detail = [], [], []
        for bid in batch_ids:
            if is_self:
                fp = self_dir / f"{bid}.md"
                if fp.is_file() and fp.read_bytes().decode("utf-8", errors="replace").strip():
                    texts.append(fp.read_text(encoding="utf-8"))
                else:
                    missing.append(bid)
                    missing_detail.append(f"{bid}: 自审文件不存在或为空（{fp}）")
            else:
                label = f"{bid}__{seat}"
                r = api_by_label.get(label)
                if not r or r.get("status") != "ok":
                    st = r.get("status", "未运行") if r else "未运行"
                    reason = (r.get("error", "") if r else "")[:140]
                    missing.append(bid)
                    missing_detail.append(f"{bid}: 分片任务 {label} status={st}（{reason}）")
                    continue
                fp = Path(r.get("file", ""))
                raw = fp.read_bytes() if fp.is_file() else b""
                if not raw or (r.get("file_sha256") and jury.sha256_bytes(raw) != r["file_sha256"]):
                    missing.append(bid)
                    missing_detail.append(f"{bid}: 结果文件缺失或 sha 校验不符")
                    continue
                texts.append(raw.decode("utf-8"))

        merged_text, missing_items = _merge_seat_batches(kind, texts, manifest) if texts else ("", [])
        hard_ok = bool(texts) and not missing and (not missing_items or kind == "findings")
        if kind != "findings" and missing_items and kind == "votes":
            # 漏投的议题由 tally-jury 也会查，但 collect 阶段提前标出来并阻止 ok 更直观
            hard_ok = False
        partial_allowed = args.allow_partial_batches and bool(texts) and kind != "votes"
        status = "ok" if (hard_ok or partial_allowed) else "partial"
        if not texts:
            status = "error"
        if status != "ok":
            all_ok = False

        out_path = out_dir / f"{panel.safe_name(seat)}.md"
        err_msg = ""
        if status != "ok":
            parts = []
            if missing:
                parts.append(f"缺 {len(missing)}/{len(batch_ids)} 个批次：{', '.join(missing[:10])}")
            if missing_items:
                parts.append(f"缺议题结果：{', '.join(missing_items[:10])}")
            err_msg = "；".join(parts) or "未产出有效内容"
        fbytes = merged_text.encode("utf-8")
        out_path.write_bytes(fbytes)
        seat_summary.append({
            "seat": seat,
            "model": ("in-session" if is_self else seat),
            "status": status,
            "file": str(out_path) if texts else "",
            "file_sha256": jury.sha256_bytes(fbytes) if texts else "",
            "source": "sharded-collect",
            "batch_coverage": f"{len(texts)}/{len(batch_ids)}",
            "missing_batches": missing,
            "missing_items": missing_items,
            "error": err_msg,
        })
        seat_stats[seat] = {
            "status": status,
            "batches_ok": len(texts),
            "batches_total": len(batch_ids),
            "missing_batches": missing,
            "missing_items_count": len(missing_items),
            "error": err_msg,
        }

    summary = {
        "mode": "sharded-collect",
        "kind": kind,
        "out_dir": str(out_dir),
        "manifest": str(Path(args.manifest).resolve()),
        "total": len(seats),
        "ok": sum(1 for r in seat_summary if r["status"] == "ok"),
        "seats": seat_summary,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    resume_hint = ""
    if not all_ok and manifest.get("tasks_json"):
        resume_hint = (f"外部 API 缺片可用 panel.py --tasks-json {manifest['tasks_json']} "
                       f"--out-dir {args.api_results_dir} --resume 补跑后，再重新运行本 collect 命令")
    print(json.dumps({"out_dir": str(out_dir), "kind": kind, "all_seats_ok": all_ok,
                      "seats": seat_stats, "resume_hint": resume_hint}, ensure_ascii=False))
    return 0 if all_ok else 3


def main() -> int:
    ap = argparse.ArgumentParser(description="「自动审查v2」大项目分片构建与三阶段汇总工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="把大型源码目录/多文件按字符预算拆成小分片，生成 prompt、API tasks.json 与 manifest")
    b.add_argument("--source-dir", action="append", default=[], help="要审查的源码目录（可重复传多个目录）")
    b.add_argument("--source-file", action="append", default=[], help="单独指定的源码文件（可重复传多个文件）")
    b.add_argument("--include", default="", help="扩展名白名单（逗号分隔，默认常见代码/文档后缀）")
    b.add_argument("--exclude", default="", help="目录排除名单（逗号分隔，默认排除 .git/node_modules/dist 等）")
    b.add_argument("--max-file-kb", type=float, default=512.0, help="单文件超过该 KB 视为大生成物跳过并记入 manifest（默认 512KB）")
    b.add_argument("--shard-chars", type=int, default=60000, help="每片最大字符预算（默认 60000，约 2-4 万 tokens；模型较小可调 30000）")
    b.add_argument("--overlap-lines", type=int, default=15, help="单文件跨片切分时的相邻段重叠行数（保持上下文，默认 15）")
    b.add_argument("--out-dir", required=True, help="分片工作目录（如 <run>/s1-shards）")
    b.add_argument("--api-seats", default="model-a,model-b", help="外部 API 席列表（tasks.json 中为每席生成全部片任务）")
    b.add_argument("--self-seat", default="self", help="主模型自审席名（默认 self）")
    b.add_argument("--shard-max-tokens", type=int, default=8192, help="单分片 API 输出预算（默认 8192，避免单席生成几万 token 拖十几分钟）")
    b.add_argument("--context-note", default="", help="项目背景一句话补充（如「这是一个订单支付微服务，重点看并发与金额」）")
    b.set_defaults(func=cmd_build)

    c = sub.add_parser("collect", help="把分片/批次结果按席位汇总成 jury.py 兼容的 <seat>.md 和 summary.json")
    c.add_argument("--manifest", required=True, help="shard.py build 或 jury.py --batch-size 生成的 manifest.json")
    c.add_argument("--kind", default="", help="覆盖汇总类型：findings / votes / delib（默认读 manifest 的 kind）")
    c.add_argument("--api-results-dir", default="", help="panel.py 跑 tasks.json 的输出目录（含 summary.json）")
    c.add_argument("--self-dir", default="", help="主模型自审批次文件 <bid>.md 所在目录（默认 manifest 里的 self_dir）")
    c.add_argument("--out-dir", required=True, help="汇总后的目标阶段目录（如 <run>/stage1、<run>/jury、<run>/delib）")
    c.add_argument("--allow-partial-batches", action="store_true", help="仅 findings/delib 缺片时允许标 ok（明确知情才用；votes 不支持绕过）")
    c.set_defaults(func=cmd_collect)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
