#!/usr/bin/env python3
"""「自动审查v2」技能：合并覆盖审计、三模复审票决、未放行直白重审与人工拍板闭环工具。

子命令：
  merge               三份合一（核对 summary.json 防旧文件混入）+ 原始发现覆盖审计 + items.json
  build-jury-prompt   生成 Stage 2 复审 prompt
  tally-jury          统计票决：默认要求满席（3 席）有效票且每条 3/3 一致 存在:是+可行:是 才 safe_to_modify
  build-delib-prompt  生成 Stage 3 直白重审 prompt
  final-report        汇总放行与未放行直白意见（缺段/四要素不全返回 2，可嵌入修改记录与拍板决定）
  record-decisions    把用户人工拍板落成 decisions.json + 执行单，严格校验编号防止越权改代码
"""
import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ITEM_HEAD = re.compile(r"^\*{0,2}#{3}[ \t]*\*{0,2}\[?(M\d+)\]?\*{0,2}[ \t]*[:：\-—]?[ \t]*([^\n]*)$", re.M)
VOTE_LINE = re.compile(
    r"^\*{0,2}[ \t]*[-*]?[ \t]*\*{0,2}\[?(M\d+)\]?\*{0,2}[ \t]*[|｜][ \t]*\*{0,2}"
    r"存在[ \t]*\*{0,2}[ \t]*[:：][ \t]*([^|｜\n]+)[|｜][ \t]*\*{0,2}"
    r"可行[ \t]*\*{0,2}[ \t]*[:：][ \t]*([^|｜\n]+)[|｜][ \t]*\*{0,2}"
    r"(?:理由[ \t]*\*{0,2}[ \t]*[:：][ \t]*)?(.+?)[ \t]*\*{0,2}$",
    re.M,
)
STAGE3_HEAD = re.compile(r"^\*{0,2}#{2,4}[ \t]*\*{0,2}\[?(M\d+)\]?\*{0,2}[ \t]*(?:[:：\-—][ \t]*)?([^\n]*)$", re.M)

YES_E = {"是", "存在", "yes", "true", "y"}
NO_E = {"否", "不存在", "no", "false", "n"}
UNSURE_E = {"存疑", "不确定", "无法确认", "unknown"}
YES_F = {"是", "可行", "yes", "true", "y"}
NO_F = {"需调整", "不可行", "不适用", "否", "不可直接落地", "no", "false", "n"}

DEFAULT_SEATS = [s.strip() for s in os.environ.get("ARV2_SEATS", "self,model-a,model-b").split(",") if s.strip()]


def seat_prefixes(seats: list[str]) -> dict:
    """按席位顺序分配 A、B、C… 原始发现编号前缀，席位名任意时也不会重号。"""
    if len(seats) > 26:
        raise ValueError("席位数量最多支持 26 个")
    return {s: chr(ord("A") + i) for i, s in enumerate(seats)}


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def parse_items(text: str) -> list[dict]:
    matches = list(ITEM_HEAD.finditer(text))
    items, seen = [], set()
    for i, m in enumerate(matches):
        iid = m.group(1).upper()
        if iid in seen:
            raise ValueError(f"议题编号重复：{iid}（每个编号只能出现一次）")
        seen.add(iid)
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        h2 = re.search(r"^##[ \t]+", text[m.end():end], re.M)
        body_end = m.end() + h2.start() if h2 else end
        body = text[m.start():body_end].strip()
        items.append({"id": iid, "num": int(iid[1:]), "title": m.group(2).strip(), "body": body})
    return items


def check_item_ids(items: list[dict]) -> list[str]:
    errors = []
    nums = sorted(x["num"] for x in items)
    expect = list(range(1, len(items) + 1))
    if nums != expect:
        errors.append(f"议题编号必须从 M01 连续递增（当前：{[x['id'] for x in items]}），请重排后再合并")
    return errors


def load_valid_seat_texts(directory: Path, seats: list[str]) -> tuple[dict, dict, list]:
    """只读取 summary.json 里 status==ok 且文件 sha 未变的席位结果，防止读到上一轮残留文件。
    返回 (texts, seat_meta, warnings)。若 summary.json 不存在（如手工单测），退回直接读 <seat>.md 并给警告。"""
    texts, meta, warnings = {}, {}, []
    sp = directory / "summary.json"
    summary_by_seat = {}
    if sp.is_file():
        try:
            summary = json.loads(sp.read_text(encoding="utf-8"))
            summary_by_seat = {r.get("seat"): r for r in summary.get("seats", [])}
        except Exception as e:
            warnings.append(f"summary.json 解析失败（{e}），本次不采信该目录任何席位文件")
            return texts, meta, warnings
    else:
        warnings.append(f"{directory} 下未找到 summary.json，按目录内文件直接读取（请确认非旧文件残留）")

    for s in seats:
        r = summary_by_seat.get(s)
        if r is not None:
            if r.get("status") != "ok":
                meta[s] = {"status": r.get("status"), "error": r.get("error", "")}
                continue
            fp = Path(r["file"]) if r.get("file") else directory / f"{s}.md"
            if not fp.is_file():
                warnings.append(f"席位 {s} 在 summary 标为 ok 但文件不存在：{fp}")
                continue
            raw = fp.read_bytes()
            if r.get("file_sha256") and sha256_bytes(raw) != r["file_sha256"]:
                warnings.append(f"席位 {s} 文件在生成 summary 后被修改（sha 不符），不予采信：{fp}")
                continue
            texts[s] = raw.decode("utf-8")
            meta[s] = {"status": "ok", "returned_model": r.get("returned_model", ""),
                       "source": r.get("source", "api"), "reused": bool(r.get("reused"))}
        else:
            # summary 存在但没该席：绝不读目录里可能残留的旧文件
            if sp.is_file():
                warnings.append(f"席位 {s} 不在 summary.json 中，忽略目录内任何同名旧文件")
                continue
            p = directory / f"{s}.md"
            if p.is_file():
                texts[s] = p.read_text(encoding="utf-8")
                meta[s] = {"status": "ok-no-summary", "source": "manual"}
    return texts, meta, warnings


# ---------------- 覆盖审计（防止主模型合并时漏掉某席独有发现） ----------------

def extract_findings(seat: str, text: str, prefix: str = "") -> list[dict]:
    """提取该席「## 发现」与「## 存疑」下的 bullet 条目，分配 <前缀>01、<前缀>02 等编号。"""
    prefix = prefix or seat_prefixes([seat])[seat]
    out = []
    cur_sec = None
    for line in text.splitlines():
        h = re.match(r"^#{2,3}[ \t]*(.+?)[ \t]*$", line)
        if h:
            title = h.group(1)
            cur_sec = "finding" if "发现" in title else ("doubt" if "存疑" in title else None)
            continue
        b = re.match(r"^[ \t]*[-*][ \t]+(.+)$", line)
        if b and cur_sec:
            raw = b.group(1).strip()
            if raw.startswith(("无", "没有", "（无", "无。")) and len(raw) < 12:
                continue
            out.append({"uid": f"{prefix}{len(out) + 1:02d}", "seat": seat,
                        "section": cur_sec, "raw": raw})
    return out


LOC_RE = re.compile(r"(\w[\w./\\-]*\.(?:py|js|ts|tsx|vue|java|go|c|cpp|h|md|json|yaml|yml|sql))?[ \t]*[:：第]?[ \t]*(\d+)[ \t]*(?:行|[-~—]\d+)?")


def audit_coverage(all_findings: list[dict], items_text: str, items: list[dict],
                   allow_file: str = "", valid_prefixes: set | None = None) -> dict:
    # 1) 显式映射：只认「对应原始发现：A01, B02」字段行里属于本轮席位前缀的 uid，避免正文变量名被误算已交代
    explicit_uids = set()
    for m in re.finditer(r"对应原始发现[ \t]*[:：][ \t]*([^\n]+)", items_text):
        for tok in re.findall(r"\b([A-Z]{1,2})(\d{2,})\b", m.group(1).upper()):
            if valid_prefixes is None or tok[0] in valid_prefixes:
                explicit_uids.add(tok[0] + tok[1])
    # 2) allow_file（主模型对无法并入项写的不并入说明）中出现的 uid 也算已交代，但要求附理由
    waived = {}
    if allow_file and Path(allow_file).is_file():
        for line in Path(allow_file).read_text(encoding="utf-8").splitlines():
            m = re.match(r"^[ \t]*[-*]?[ \t]*([A-Z]{1,2}\d{2,})[ \t]*[:：|｜][ \t]*(.+)$", line)
            if m and len(m.group(2).strip()) >= 4 and (valid_prefixes is None or m.group(1)[0].upper() in valid_prefixes):
                waived[m.group(1).upper()] = m.group(2).strip()

    unmatched = []
    for f in all_findings:
        uid = f["uid"]
        if uid in explicit_uids or uid in waived:
            continue
        # 宽松兜底：若发现原文中的关键行号+关键词能在某议题里找到，给候选提示（仍算未显式交代，需主模型确认）
        cand = []
        for it in items:
            if any(k in it["body"] for k in re.findall(r"[\u4e00-\u9fff]{2,4}", f["raw"])[:4] if len(k) >= 2):
                cand.append(it["id"])
        f["candidate_items"] = cand[:3]
        unmatched.append(f)
    return {"total_raw_findings": len(all_findings), "explicitly_mapped": len(all_findings) - len(unmatched),
            "waived_count": len(waived), "unmatched_count": len(unmatched), "unmatched": unmatched}


def cmd_merge(args) -> int:
    try:
        items_text = Path(args.merged_items).read_text(encoding="utf-8").strip()
        items = parse_items(items_text)
    except (ValueError, OSError) as e:
        print(f"错误：合并清单解析失败：{e}", file=sys.stderr)
        return 1
    if not items:
        print("错误：合并清单里没有解析到 `### [M01] 标题` 格式的议题", file=sys.stderr)
        return 1
    id_errs = check_item_ids(items)
    if id_errs:
        for e in id_errs:
            print("错误：" + e, file=sys.stderr)
        return 1

    seats = [s.strip() for s in args.seats.split(",") if s.strip()]
    review_dir = Path(args.review_dir)
    texts, meta, warnings = load_valid_seat_texts(review_dir, seats)
    for w in warnings:
        print("[合并提示] " + w, file=sys.stderr)

    # 覆盖审计：各席原始发现是否都在合并清单里得到交代
    pmap = seat_prefixes(seats)
    all_findings = []
    for s in seats:
        if s in texts:
            all_findings.extend(extract_findings(s, texts[s], pmap[s]))
    cov = audit_coverage(all_findings, items_text, items, args.allow_unmatched, set(pmap.values()))
    cov["prefix_map"] = pmap

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    participating = [s for s in seats if s in texts]
    missing = [s for s in seats if s not in texts]

    appendix = ["", "---", "", "## 附：三席原始审查意见全文（一字未改）", ""]
    for s in seats:
        appendix += [f"### 席位原文：{s}", ""]
        if s in texts:
            tag = meta[s].get("source", "")
            appendix += [f"> 来源：{tag}" + ("（本轮复用）" if meta[s].get("reused") else ""), "", texts[s].strip(), ""]
        else:
            err = meta.get(s, {}).get("error", "未通过状态/哈希校验")
            appendix += [f"（本席未有效参与，原文不予采用。原因：{err}）", ""]

    first_last = f"{items[0]['id']}..{items[-1]['id']}"
    header_note = (
        f"> 本文件由独立审查意见整合而成：第一部分为去重合并后的修改意见清单（共 {len(items)} 项，编号 {first_last}），"
        f"第二部分完整附上有效参与席位的原始审查意见。\n"
        f"> 原始发现编号前缀对应：" + "，".join(f"{s}={pmap[s]}" for s in seats) + "（如 A01 代表该席第 1 条发现）\n"
        f"> **本轮有效参与席位 {len(participating)}/{len(seats)}**：{', '.join(participating) or '无'}"
        + (f"；**未有效参与席位**：{', '.join(missing)}" if missing else "") + "\n\n"
    )
    cov_lines = ["## 原始发现覆盖审计（防主模型合并漏票）", "",
                 f"- 三席原始发现/存疑条目总数：{cov['total_raw_findings']}",
                 f"- 合并清单已显式标注对应原始编号：{cov['explicitly_mapped']}",
                 f"- 经说明文件确认不并入：{cov['waived_count']}",
                 f"- **未交代去向的原始条目：{cov['unmatched_count']}**", ""]
    for f in cov["unmatched"]:
        cov_lines.append(f"- `{f['uid']}`（{f['seat']}）：{f['raw']}" + (f"（疑似相关议题：{', '.join(f.get('candidate_items', []))}）" if f.get("candidate_items") else ""))

    full_doc = (header_note + "# 三份审查意见整合文件\n\n## 一、合并修改意见清单\n\n" + items_text
                + "\n\n---\n\n" + "\n".join(cov_lines) + "\n" + "\n".join(appendix))
    out.write_text(full_doc, encoding="utf-8")
    (out.parent / "items.json").write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    (out.parent / "coverage.json").write_text(json.dumps(cov, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps({"merged_file": str(out), "items_count": len(items), "item_ids": [x["id"] for x in items],
                      "participating_seats": participating, "missing_seats": missing,
                      "unmatched_findings": [f["uid"] for f in cov["unmatched"]],
                      "prefix_map": pmap}, ensure_ascii=False))

    # 防呆：席位不齐 或 有未交代的原始发现 -> 返回非 0 提醒主模型处理
    if missing or (cov["unmatched_count"] > 0 and not args.allow_partial):
        return 3
    return 0


# ---------------- 第二阶段：票决 ----------------

JURY_RULES = """## 你的任务（第二阶段：审查修改意见本身，不是重新自由找茬）

上面给了你原始材料和合并后的修改意见清单。请你逐条独立判断：
1. 问题是否存在（对照原始材料核实：触发条件成立吗？证据真实吗？）
2. 修复方案是否可行（照这个方案改能解决问题吗？会不会引入新问题或改错位置？）

判定口径（严格遵守）：
- 只有当你同时认可「问题存在」且「原修复方案可以直接落地」时，才写 `存在:是 | 可行:是`。
- 如果方案只需顺手补一句显而易见的小细节就能用，且你认可按此落地，仍可判 `可行:是` 并在理由里点明；只有方案思路不对、治标不治本、有明显副作用或位置搞错时，才判 `可行:需调整` 或 `可行:不可行`。
- 问题在材料里证据不足、无法确认的，写 `存在:存疑`，不要猜。

## 输出格式（必须严格遵守，程序按行解析）
先输出且只输出下面这一节标题与逐条票决（每个编号必须且只能出现一次，顺序与清单一致，不要漏号、不要新增编号）：

## 复审票决
- M01 | 存在:是 | 可行:是 | 理由:一句话说清判断依据
- M02 | 存在:否 | 可行:不适用 | 理由:一句话说清为什么不成立

字段说明：
- `存在` 只能填：是 / 否 / 存疑（禁止填「可行」「不适用」）
- `可行` 只能填：是 / 需调整 / 不可行 / 不适用（当存在填「否」或「存疑」时，可行可填「不适用」）
- `理由` 一句话即可，别换行；同一编号不要写第二行（重复且内容不一致会判冲突不放行）。

票决列表之后，如有必要可另起 `## 补充说明` 写两三句整体意见（可选，没有就不写）。"""


JURY_SYS = ("你是独立的复审裁决员，复核别人提出的修改意见。只依据给定原始材料判断问题是否存在、"
            "修复方案是否可行，严格按要求的「## 复审票决」格式逐行输出，不自行新增编号。")
DELIB_SYS = ("你是用大白话给非技术负责人解释问题的资深工程师。严格按四个小项逐条输出，"
             "直白具体、给可落地改法，不说套话，不遗漏编号。")

REF_RE = re.compile(r"([A-Za-z0-9_./\\\-]+\.[A-Za-z0-9]{1,10})\s*[:：#]\s*(?:第\s*)?(\d{1,6})")


def parse_source_index(src_text: str) -> tuple[dict, dict]:
    """解析带行号材料，返回 (by_path: {path: {lineno: 内容文本}}, alias_to_path: {小写路径/文件名: 规范路径})。
    兼容三种行格式：`### 文件：path` 头下的 `123 | code`、`path:123 | code` 行内路径、`123→code` 单文件编号。"""
    by_path: dict[str, dict[int, str]] = {}
    alias_to_path: dict[str, str] = {}
    cur_file = "source.md"
    for raw in src_text.splitlines():
        mh = re.match(r"^###\s*文件[:：]\s*([^\s（(]+)", raw)
        if mh:
            cur_file = mh.group(1).replace("\\", "/")
            alias_to_path[cur_file.lower()] = cur_file
            alias_to_path.setdefault(cur_file.rsplit("/", 1)[-1].lower(), cur_file)
            by_path.setdefault(cur_file, {})
            continue
        m = re.match(r"^([A-Za-z0-9_./\\\-]+):(\d+)(?:\s*\|\s)(.*)$", raw)
        if m:
            p, ln, content = m.group(1).replace("\\", "/"), int(m.group(2)), m.group(3)
        else:
            m2 = re.match(r"^(\d+)\s*(?:\||→)\s?(.*)$", raw)
            if not m2:
                continue
            p, ln, content = cur_file, int(m2.group(1)), m2.group(2)
        by_path.setdefault(p, {})[ln] = content
        alias_to_path[p.lower()] = p
        base = p.rsplit("/", 1)[-1].lower()
        alias_to_path.setdefault(base, p)
    return by_path, alias_to_path


def select_source_context(src_text: str, item_bodies: list[str], context_chars: int, window: int = 25) -> str:
    """按议题中引用的「文件:行号」抽取 ±window 行窗口，累计不超过 context_chars。
    安全方向：抽不到的证据不硬凑，提示模型证据不足时投「存疑」（存疑永不自动放行）。"""
    if context_chars <= 0:
        return src_text.strip()
    by_path, alias_to_path = parse_source_index(src_text)
    intervals: list[tuple[str, int, int]] = []
    for body in item_bodies:
        targets = []
        for m in REF_RE.finditer(body):
            ref_path, ln = m.group(1).replace("\\", "/").lower(), int(m.group(2))
            canon = alias_to_path.get(ref_path) or alias_to_path.get(ref_path.rsplit("/", 1)[-1])
            if canon:
                targets.append((canon, ln))
        if not targets and "source.md" in by_path:
            # 旧单文件行号格式（1→...）：匹配「12行」「:12」「:12-15」里的数字
            for m in re.finditer(r"(?:[:：第]\s*)(\d{1,5})(?:\s*(?:行|[-~—]\d+))?", body):
                targets.append(("source.md", int(m.group(1))))
        for p, ln in targets:
            if ln in by_path.get(p, {}):
                intervals.append((p, max(1, ln - window), ln + window))

    # 合并同文件重叠区间并保持首次出现顺序
    merged: list[tuple[str, int, int]] = []
    for p, a, b in intervals:
        hit = None
        for i, (mp, ma, mb) in enumerate(merged):
            if mp == p and not (b < ma or a > mb):
                hit = i
                merged[i] = (p, min(ma, a), max(mb, b))
                break
        if hit is None:
            merged.append((p, a, b))

    out_blocks = []
    used = 0
    budget_note = False
    for p, a, b in merged:
        lines = [f"{p}:{ln} | {by_path[p][ln]}" for ln in range(a, b + 1) if ln in by_path.get(p, {})]
        if not lines:
            continue
        block = f"### 相关代码：{p}（行 {a}-{b}）\n" + "\n".join(lines) + "\n"
        if used + len(block) > context_chars:
            remain = context_chars - used
            if remain > 500:
                out_blocks.append(block[:remain])
                used += remain
            budget_note = True
            break
        out_blocks.append(block)
        used += len(block)

    if not out_blocks:
        # 议题没写清行号时，给材料开头的少量代码作为上下文兜底（仍受预算约束）
        head = src_text.strip()[:max(2000, context_chars // 2)]
        out_blocks.append(head)

    note = ("（以下为按议题定位抽取的相关代码窗口，非全项目全文。若某议题判断所需的上下文不在窗口内，"
            "投票时请投 `存在:存疑` / `可行:需调整`，写解释时请注明证据不足需确认，严禁在证据不足时当成已证实放行。）")
    if budget_note:
        note += "（部分窗口因 context_chars 预算未全部展开。）"
    return note + "\n\n" + "\n\n".join(out_blocks)


def _write_batch_bundle(out_dir: Path, kind: str, batch_ids: list[str], prompts: dict[str, str],
                        all_seats: list[str], self_seat: str, api_seats: list[str],
                        item_ids_all: list[str], batch_max_tokens: int, sys_prompt: str,
                        extra_manifest: dict | None = None) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    self_dir = out_dir / "self_batches"
    self_dir.mkdir(parents=True, exist_ok=True)
    prompt_files = {}
    for bid in batch_ids:
        fp = out_dir / f"{bid}.prompt.md"
        fp.write_text(prompts[bid], encoding="utf-8")
        prompt_files[bid] = str(fp.resolve())

    task_items = []
    for bid in batch_ids:
        for seat in api_seats:
            task_items.append({
                "id": f"{bid}__{seat}",
                "seat": seat,
                "prompt_file": prompt_files[bid],
                "max_tokens": batch_max_tokens,
                "system_prompt": sys_prompt,
            })
    tasks_path = out_dir / "tasks.json"
    tasks_path.write_text(json.dumps({"tasks": task_items}, ensure_ascii=False, indent=2), encoding="utf-8")

    manifest = {
        "kind": kind,
        "batch_prefix": batch_ids[0][:1] if batch_ids else "B",
        "batch_ids": batch_ids,
        "seats": all_seats,
        "self_seat": self_seat,
        "api_seats": api_seats,
        "self_dir": str(self_dir.resolve()),
        "batch_prompt_files": prompt_files,
        "tasks_json": str(tasks_path.resolve()),
        "item_ids_all": item_ids_all,
    }
    if extra_manifest:
        manifest.update(extra_manifest)
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def cmd_build_jury_prompt(args) -> int:
    src = Path(args.source).read_text(encoding="utf-8")
    items = json.loads(Path(args.items).read_text(encoding="utf-8"))
    batch_size = int(getattr(args, "batch_size", 0) or 0)
    context_chars = args.context_chars if getattr(args, "context_chars", None) is not None else (60000 if batch_size > 0 else 0)

    if batch_size <= 0:
        if not args.out:
            print("错误：非分批模式必须提供 --out", file=sys.stderr)
            return 1
        body = "\n\n".join(it["body"] for it in items)
        ctx_label = "## 原始材料相关片段（带定位信息，判断依据以此为准）" if context_chars > 0 else "## 原始材料（带定位信息，判断依据以此为准）"
        text = (
            "你是一名独立代码/方案复审员，现在要对「其他模型提出的修改意见」做复核票决。只依据给定原始材料判断，不臆造材料里没有的事实。\n\n"
            + ctx_label + "\n\n" + select_source_context(src, [it["body"] for it in items], context_chars) + "\n\n"
            + f"## 待复审的修改意见清单（共 {len(items)} 条）\n\n" + body + "\n\n"
            + JURY_RULES + "\n"
        )
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
        print(json.dumps({"jury_prompt": args.out, "chars": len(text), "context_chars": context_chars}, ensure_ascii=False))
        return 0

    batch_dir = Path(args.batch_dir) if args.batch_dir else (
        Path(args.out).parent / "jury-batches" if args.out else Path(args.items).resolve().parent / "jury-batches")
    api_seats = [s.strip() for s in args.api_seats.split(",") if s.strip()]
    all_seats = list(dict.fromkeys([args.self_seat] + api_seats))
    batch_ids, prompts, batch_item_map = [], {}, {}
    for start in range(0, len(items), batch_size):
        group = items[start:start + batch_size]
        bid = f"B{len(batch_ids) + 1:03d}"
        batch_ids.append(bid)
        batch_item_map[bid] = [it["id"] for it in group]
        body = "\n\n".join(it["body"] for it in group)
        ctx = select_source_context(src, [it["body"] for it in group], context_chars)
        prompts[bid] = (
            "你是一名独立代码/方案复审员，现在要对「其他模型提出的修改意见」做复核票决。只依据给定原始材料判断，不臆造事实。\n"
            f"本批次是第 {len(batch_ids)} 批（只评审下面列出的 {len(group)} 个编号，不要写清单之外的编号）。\n\n"
            + "## 原始材料相关片段（判断依据以此为准）\n\n" + ctx + "\n\n"
            + f"## 本批待复审的修改意见清单（共 {len(group)} 条）\n\n" + body + "\n\n"
            + JURY_RULES + "\n"
        )
    manifest = _write_batch_bundle(
        batch_dir, "jury", batch_ids, prompts, all_seats, args.self_seat, api_seats,
        [it["id"] for it in items], int(args.batch_max_tokens), JURY_SYS,
        {"batch_item_ids": batch_item_map, "context_chars": context_chars},
    )
    if args.out:
        Path(args.out).write_text(
            "# 分批复审说明\n\n复审已拆分为以下批次任务包，主模型读取对应 prompt 文件逐批独立写票决到 `self_batches/<批次>.md`：\n\n"
            + "\n".join(f"- `{bid}`：`{fp}`" for bid, fp in manifest["batch_prompt_files"].items()) + "\n",
            encoding="utf-8")
    print(json.dumps({"batch_mode": True, "batch_dir": str(batch_dir), "batches": len(batch_ids),
                      "batch_ids": batch_ids, "manifest": str((batch_dir / 'manifest.json').resolve()),
                      "tasks_json": manifest["tasks_json"], "self_dir": manifest["self_dir"],
                      "context_chars": context_chars}, ensure_ascii=False))
    return 0


def norm_token(val: str, kind: str) -> str:
    v = val.strip().strip("`*。.").lower()
    v_main = re.split(r"[（(]", v)[0].strip()
    candidates = {v_main, v}
    if kind == "e":
        if candidates & YES_E:
            return "yes"
        if candidates & NO_E:
            return "no"
        if candidates & UNSURE_E:
            return "unsure"
        return "other"
    if kind == "f":
        if candidates & YES_F:
            return "yes"
        if candidates & NO_F:
            return "no"
        return "other"
    return "other"


def parse_votes(text: str) -> tuple[dict, list[str]]:
    votes, warnings, conflicts = {}, [], set()
    for m in VOTE_LINE.finditer(text):
        iid = m.group(1).upper()
        e_raw, f_raw, reason = m.group(2).strip(), m.group(3).strip(), m.group(4).strip()
        en, fn = norm_token(e_raw, "e"), norm_token(f_raw, "f")
        if iid in votes:
            prev = votes[iid]
            if prev["exists"] != en or prev["feasible"] != fn:
                conflicts.add(iid)
                warnings.append(f"编号 {iid} 出现内容冲突的重复投票（{prev['exists_raw']}/{prev['feasible_raw']} vs {e_raw}/{f_raw}），按不放行处理")
            else:
                warnings.append(f"编号 {iid} 重复投票（内容一致），仅计一票")
            continue
        valid_fields = en in ("yes", "no", "unsure") and fn in ("yes", "no")
        votes[iid] = {
            "exists_raw": e_raw, "feasible_raw": f_raw,
            "exists": en, "feasible": fn, "valid_fields": valid_fields,
            "pass": False, "reason": reason,
        }
        votes[iid]["pass"] = valid_fields and en == "yes" and fn == "yes"

    for iid in conflicts:
        votes[iid]["pass"] = False
        votes[iid]["conflict"] = True
    return votes, warnings


def cmd_tally_jury(args) -> int:
    items = json.loads(Path(args.items).read_text(encoding="utf-8"))
    seats = [s.strip() for s in args.seats.split(",") if s.strip()]
    expected_seats = args.expected_seats or len(seats)
    jury_dir = Path(args.jury_dir)
    valid_ids = {it["id"] for it in items}

    seat_votes, seat_warnings, seat_valid_file = {}, {}, {}
    texts, meta, load_warns = load_valid_seat_texts(jury_dir, seats)
    for w in load_warns:
        print("[票决提示] " + w, file=sys.stderr)
    for s in seats:
        if s not in texts:
            seat_votes[s] = {}
            seat_warnings[s] = [f"该席未有效产出（状态：{meta.get(s, {}).get('status', '缺失')}），不计入有效票"]
            seat_valid_file[s] = False
        else:
            v, w = parse_votes(texts[s])
            seat_votes[s] = v
            seat_warnings[s] = w
            seat_valid_file[s] = True

    missing_by_seat = {}
    extra_by_seat = {}
    for s in seats:
        missing_by_seat[s] = [it["id"] for it in items
                              if it["id"] not in seat_votes[s] or not seat_votes[s][it["id"]].get("valid_fields")]
        extra_by_seat[s] = sorted(k for k in seat_votes[s] if k not in valid_ids)

    incomplete_seats = [s for s in seats if (not seat_valid_file[s]) or missing_by_seat[s]]
    valid_voting_seats = [s for s in seats if s not in incomplete_seats]
    # 核心红线：有效投票席位数必须达到预期席位数（默认 3），才允许自动放行修改
    seats_sufficient = len(valid_voting_seats) >= expected_seats and len(valid_voting_seats) == len(seats)
    safe_to_modify = seats_sufficient and not incomplete_seats

    approved, unapproved = [], []
    for it in items:
        iid = it["id"]
        votes = {s: seat_votes[s].get(iid) for s in seats}
        # 只有该席投了有效字段才算有效票；缺票/非法值一律阻止放行
        valid_votes = {s: v for s, v in votes.items() if v is not None and v.get("valid_fields")}
        all_pass = safe_to_modify and all(votes[s] is not None and votes[s].get("pass") for s in seats)

        entry = {"id": iid, "title": it["title"], "body": it["body"],
                 "approved": all_pass, "votes": votes}
        if all_pass:
            entry["tag"] = f"{len(seats)}/{len(seats)} 一致放行（问题存在且方案可行）"
            approved.append(entry)
        else:
            present = list(valid_votes.values())
            no_exists = [v for v in present if v["exists"] == "no"]
            unsure_exists = [v for v in present if v["exists"] == "unsure"]
            yes_exists = [v for v in present if v["exists"] == "yes"]
            if not safe_to_modify:
                tag = "席位票决未齐或存在无效/漏投票（未达放行门槛）"
            elif present and len(no_exists) == len(seats):
                tag = "三席一致认定问题不存在"
            elif present and len(no_exists) + len(unsure_exists) == len(seats):
                tag = "三席倾向问题不存在或存疑"
            elif present and len(yes_exists) == len(seats):
                tag = "都认可问题存在，但修复方案可行性未获一致通过"
            else:
                tag = "问题是否存在或方案可行性存在分歧"
            entry["tag"] = tag
            unapproved.append(entry)

    result = {"approved_count": len(approved), "unapproved_count": len(unapproved),
              "approved_ids": [x["id"] for x in approved],
              "unapproved_ids": [x["id"] for x in unapproved],
              "safe_to_modify": safe_to_modify,
              "seats_sufficient": seats_sufficient,
              "expected_seats": expected_seats,
              "incomplete_seats": incomplete_seats,
              "missing_by_seat": {s: m for s, m in missing_by_seat.items() if m},
              "extra_by_seat": {s: e for s, e in extra_by_seat.items() if e},
              "seat_warnings": seat_warnings,
              "seats": seats,
              "items": approved + unapproved}
    out_dir = Path(args.out_dir) if args.out_dir else jury_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "jury-result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    def fmt_vote(v):
        if v is None:
            return "未有效投票（缺票或字段非法）"
        mark = "✅放行票" if v["pass"] else "❌不放行"
        return f"{mark}（存在:{v['exists_raw']} / 可行:{v['feasible_raw']}）— {v['reason']}"

    n_s = len(seats)
    lines = ["# 第二阶段：三模复审票决结果", "",
             f"- **是否达到自动放行安全门槛（safe_to_modify）**：{'✅ 是' if safe_to_modify else '❌ 否（票决不齐/席位数不足，禁止据此直接改代码，请先补齐票决）'}",
             f"- 放行（{n_s}/{n_s} 一致认定问题存在且修复方案可行）：**{len(approved)}** 项 — {', '.join(result['approved_ids']) or '无'}",
             f"- 未放行（进入第三阶段三模直白重审，交人工判断）：**{len(unapproved)}** 项 — {', '.join(result['unapproved_ids']) or '无'}",
             f"- 投票不完整席位：{', '.join(incomplete_seats) if incomplete_seats else '无（三席均对全部议题有效投票）'}", ""]
    if result["missing_by_seat"]:
        for s, m in result["missing_by_seat"].items():
            lines.append(f"  - {s} 漏投/无效字段编号：{', '.join(m)}")
        lines.append("")

    lines += ["## 已放行清单", ""]
    for x in approved:
        lines += [f"- **{x['id']} {x['title']}**：三席一致通过"]
    lines += ["", "## 未放行清单及各席理由", ""]
    for x in unapproved:
        lines += [f"### {x['id']} {x['title']}（{x['tag']}）"]
        for s in seats:
            lines.append(f"- {s}：{fmt_vote(x['votes'][s])}")
        lines.append("")
    (out_dir / "复审放行结果.md").write_text("\n".join(lines), encoding="utf-8")

    pack = ["# 未放行修改意见（需第三轮直白重审）", "",
            f"以下 {len(unapproved)} 条修改意见在上一轮复审中未获得「{n_s}/{n_s} 一致放行」，请逐条重新独立核查并给出直白判断。", "",
            "## 已在上一轮放行并落地的修改（绝对禁止回退、覆盖或删除这些修复！）", ""]
    if approved:
        for a in approved:
            pack.append(f"- **{a['id']} {a['title']}**（必须保留其已落地的安全/功能修复效果）")
    else:
        pack.append("- 无")
    pack.append("")
    for x in unapproved:
        pack += ["---", "", x["body"], "",
                 "**上一轮各席未放行的理由（供参考，你要自己核实原始代码后再表态，不必盲从）**：",
                 f"- 未放行类型：{x['tag']}"]
        for s in seats:
            pack.append(f"- {s}：{fmt_vote(x['votes'][s])}")
        pack.append("")
    (out_dir / "unapproved-pack.md").write_text("\n".join(pack), encoding="utf-8")

    print(json.dumps({"approved_count": len(approved), "unapproved_count": len(unapproved),
                      "approved_ids": result["approved_ids"], "unapproved_ids": result["unapproved_ids"],
                      "safe_to_modify": safe_to_modify,
                      "incomplete_seats": incomplete_seats,
                      "missing_by_seat": result["missing_by_seat"]}, ensure_ascii=False))
    return 2 if incomplete_seats or not seats_sufficient else 0


# ---------------- 第三阶段：直白重审与最终报告 ----------------

DELIB_RULES = """## 你的任务（第三轮：对未放行项给出直白意见，帮非技术负责人拍板）

这些修改意见上一轮大家没达成一致。请你重新对照原始代码/材料独立核查一遍，然后用**特别直白的大白话**给出你的判断，就像当面跟一个不懂术语的老板解释一样。

要求：
- 不许写「综上所述」「存在一定风险」「建议进一步评估」这种空话套话。
- 每个编号必须输出且只输出一段，严格按下面的格式（小标题文字原样照抄）：

### [Mxx]
- 问题存不存在：直接写「有这个问题」「没有这个问题」或「说不准，得确认XX」三选一开头，再用一两句大白话说为什么（点明第几行、输入什么/发生什么时出事）。
- 会造成什么影响：一两句大白话说清最坏后果，比如「外人能猜到下载链接，把别人没公开的文件全下载走」「两个人同时操作，库存会变成负数」。
- 怎么修：说清具体怎么改。原方案靠谱就直接说按原方案改，并把关键改法或替换后的代码写清楚；原方案不好就给出你认为对的改法。给代码时可放在缩进代码块里。
- 我的建议：直接写「建议直接改」「建议不改」或「先确认XX再改」三选一开头，最多补一句话原因。

## 极其重要：基于当前代码判断，严禁回退已放行修改
- 部分放行项已经在原代码上落地修改，有些未放行项的前提可能因此被顺带改变（例如原本未使用的导入已被新代码用上，或某行代码已经重写）。
- 请对照「当前代码状态」判断该问题现在是否仍然存在；若前提已消失，直接说明「现在已经没有这个问题了」并建议不改。
- 给出替换代码或改法时，必须在「当前代码状态」的基础上改，**绝对禁止把已放行的安全修复（如参数化查询、subprocess 列表调用等）改回旧写法**。

不要遗漏输入中给出的任何未放行编号，不要新增编号。"""


def _parse_pack_items(pack_text: str) -> tuple[str, list[dict]]:
    """从 unapproved-pack.md 拆出（禁止回退头部，未放行议题列表）。禁止回退头部必须嵌入每个分批。"""
    parts = re.split(r"\n---\n", pack_text)
    guard_header = parts[0].strip() if parts else ""
    items, seen = [], set()
    for seg in parts[1:]:
        m = ITEM_HEAD.search(seg)
        if not m:
            continue
        iid = m.group(1).upper()
        if iid in seen:
            continue
        seen.add(iid)
        body = seg[m.start():].strip()
        items.append({"id": iid, "body": body})
    return guard_header, items


def cmd_build_delib_prompt(args) -> int:
    src = Path(args.source).read_text(encoding="utf-8")
    pack = Path(args.pack).read_text(encoding="utf-8")
    has_cur = bool(args.current_source and Path(args.current_source).is_file())
    cur = Path(args.current_source).read_text(encoding="utf-8") if has_cur else ""
    batch_size = int(getattr(args, "batch_size", 0) or 0)
    context_chars = args.context_chars if getattr(args, "context_chars", None) is not None else (60000 if batch_size > 0 else 0)

    if batch_size <= 0:
        if not args.out:
            print("错误：非分批模式必须提供 --out", file=sys.stderr)
            return 1
        if has_cur and context_chars > 0:
            # 局部窗口模式只取当前代码窗口，避免新旧两份全文叠加膨胀和诱导回退
            _g, pk_items = _parse_pack_items(pack)
            bodies = [x["body"] for x in pk_items] or [pack]
            material = (
                "## 当前代码状态相关片段（已合入放行修改后的真实代码，判断与改法一律以此为准）\n\n"
                + select_source_context(cur, bodies, context_chars, window=30) + "\n\n"
            )
        elif has_cur:
            material = (
                "## 当前代码状态（已合入放行修改后的真实代码，判断与改法一律以此为准）\n\n" + cur.strip() + "\n\n"
                + "## 原始审查材料（仅供追溯未放行议题当初的行号与证据，不要照抄旧代码作为替换代码）\n\n" + src.strip() + "\n\n"
            )
        else:
            material = "## 原始材料（判断依据以此为准）\n\n" + src.strip() + "\n\n"
        text = (
            "你是一名独立审查员，现在用大白话帮你老板拍板有争议的修改意见。只依据给定材料，不臆造事实。\n\n"
            + material + pack.strip() + "\n\n" + DELIB_RULES + "\n"
        )
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
        print(json.dumps({"delib_prompt": args.out, "chars": len(text), "context_chars": context_chars}, ensure_ascii=False))
        return 0

    guard_header, pk_items = _parse_pack_items(pack)
    batch_dir = Path(args.batch_dir) if args.batch_dir else (
        Path(args.out).parent / "delib-batches" if args.out else Path(args.pack).resolve().parent / "delib-batches")
    api_seats = [s.strip() for s in args.api_seats.split(",") if s.strip()]
    all_seats = list(dict.fromkeys([args.self_seat] + api_seats))
    base_src = cur if has_cur else src
    batch_ids, prompts, batch_item_map = [], {}, {}
    for start in range(0, len(pk_items), batch_size):
        group = pk_items[start:start + batch_size]
        bid = f"D{len(batch_ids) + 1:03d}"
        batch_ids.append(bid)
        batch_item_map[bid] = [it["id"] for it in group]
        ctx = select_source_context(base_src, [it["body"] for it in group], context_chars, window=30)
        prompts[bid] = (
            "你是一名独立审查员，现在用大白话帮你老板拍板有争议的修改意见。只依据给定材料，不臆造事实。\n"
            f"本批次是第 {len(batch_ids)} 批（只输出下面列出的 {len(group)} 个编号的直白判断，不要写清单之外的编号）。\n\n"
            + guard_header + "\n\n"
            + ("## 当前代码状态相关片段（已合入放行修改后的真实代码，判断与改法一律以此为准）\n\n"
               if has_cur else "## 原始材料相关片段（判断依据以此为准）\n\n")
            + ctx + "\n\n"
            + "## 本批未放行修改意见\n\n" + "\n\n---\n\n".join(it["body"] for it in group) + "\n\n"
            + DELIB_RULES + "\n"
        )
    manifest = _write_batch_bundle(
        batch_dir, "delib", batch_ids, prompts, all_seats, args.self_seat, api_seats,
        [it["id"] for it in pk_items], int(args.batch_max_tokens), DELIB_SYS,
        {"batch_item_ids": batch_item_map, "context_chars": context_chars, "uses_current_source": has_cur},
    )
    if args.out:
        Path(args.out).write_text(
            "# 分批直白重审说明\n\n主模型读取对应批次 prompt 文件，逐批独立把四要素意见写入 `self_batches/<批次>.md`：\n\n"
            + "\n".join(f"- `{bid}`：`{fp}`" for bid, fp in manifest["batch_prompt_files"].items()) + "\n",
            encoding="utf-8")
    print(json.dumps({"batch_mode": True, "batch_dir": str(batch_dir), "batches": len(batch_ids),
                      "batch_ids": batch_ids, "manifest": str((batch_dir / 'manifest.json').resolve()),
                      "tasks_json": manifest["tasks_json"], "self_dir": manifest["self_dir"],
                      "context_chars": context_chars}, ensure_ascii=False))
    return 0


def parse_stage3(text: str) -> dict:
    matches = list(STAGE3_HEAD.finditer(text))
    out = {}
    for i, m in enumerate(matches):
        iid = m.group(1).upper()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        chunk = text[m.end():end].strip()
        h2 = re.search(r"^##[ \t]+", chunk, re.M)
        if h2:
            chunk = chunk[:h2.start()].strip()
        if iid not in out:
            out[iid] = chunk.strip("*").strip() if chunk.startswith("**") or chunk.endswith("**") else chunk
    return out


def extract_bullet(section: str, label: str) -> str:
    """逐行提取指定字段（兼容 `- **字段**：值` 粗体写法）：保留多行与代码块，遇下一个字段或标题才停止。"""
    lines = section.splitlines()
    label_re = re.compile(rf"^-[ \t]*\*{{0,2}}[ \t]*{re.escape(label)}[ \t]*\*{{0,2}}[ \t]*[:：][ \t]*")
    next_re = re.compile(r"^-\s*\*{0,2}[^\s:：*]{1,20}\*{0,2}\s*[:：]")
    start, buf, in_fence = None, [], False
    for i, line in enumerate(lines):
        is_fence = bool(re.match(r"^\s*```|^\s*~~~", line))
        if start is not None and i > start and not in_fence and not is_fence:
            if next_re.match(line) or re.match(r"^\*{0,2}#{2,4}\s", line):
                break
        if label_re.match(line):
            start = i
            first = label_re.sub("", line)
            buf = [first]
            continue
        if start is not None and i > start:
            buf.append(line)
        if is_fence:
            in_fence = not in_fence
    return "\n".join(buf).strip() if start is not None else ""


def cmd_final_report(args) -> int:
    data = json.loads(Path(args.jury_result).read_text(encoding="utf-8"))
    seats = data.get("seats") or [s.strip() for s in args.seats.split(",") if s.strip()]
    approved = [x for x in data["items"] if x["approved"]]
    unapproved = [x for x in data["items"] if not x["approved"]]
    delib_dir = Path(args.delib_dir) if args.delib_dir else None

    delib_parsed = {}
    if delib_dir and unapproved:
        texts, _meta, _w = load_valid_seat_texts(delib_dir, seats)
        for s in seats:
            delib_parsed[s] = parse_stage3(texts[s]) if s in texts else {}
    else:
        for s in seats:
            delib_parsed[s] = {}

    decisions = {}
    if args.decisions and Path(args.decisions).is_file():
        d = json.loads(Path(args.decisions).read_text(encoding="utf-8"))
        decisions = {x["id"]: x for x in d.get("decisions", [])}

    missing_detail = []
    for s in seats:
        for x in unapproved:
            sec = delib_parsed[s].get(x["id"], "")
            lack = [lab for lab in ("问题存不存在", "会造成什么影响", "怎么修") if not extract_bullet(sec, lab)]
            if not sec or lack:
                missing_detail.append(f"{s}:{x['id']}" + (f"（缺{','.join(lack)}）" if lack else "（无段落）"))

    lines = ["# 三模审查与复审最终报告", "",
             f"- 合并议题总数：{len(data['items'])}",
             f"- **第二阶段复审三模一致放行（可直接修改）**：{len(approved)} 项",
             f"- **需人工拍板（未放行，经三席直白重审）**：{len(unapproved)} 项",
             f"- **直白重审完整性**：{'✅ 完整' if not missing_detail else '❌ 有缺失（见下方清单，缺项仅代表已返回席位意见）'}", ""]
    if missing_detail:
        lines += ["> ⚠️ **以下席位/条目未返回完整四要素直白意见**：" + "；".join(missing_detail[:20]) + ("…" if len(missing_detail) > 20 else ""), ""]
    lines += ["---", "", f"## 第一部分：已放行修改清单（{len(approved)} 项，一致通过）", ""]

    if not approved:
        lines.append("本轮没有一致放行的修改项。\n")
    for x in approved:
        lines += [f"### {x['id']} {x['title']}", ""]
        body_inner = x["body"].split("\n", 1)[1] if "\n" in x["body"] else ""
        lines += [body_inner.strip(), "", "**三席复审意见**："]
        for s in seats:
            v = x["votes"].get(s)
            lines.append(f"- {s}：{v['reason'] if v else '无'}")
        lines.append("")

    lines += ["## 放行项实际修改记录（由主调度填写）", ""]
    if args.mod_log and Path(args.mod_log).is_file():
        lines.append(Path(args.mod_log).read_text(encoding="utf-8").strip())
    else:
        lines.append("<!-- 主调度在此处写明：改了哪些文件、备份位置、每项放行议题是如何落地的、做了哪些语法/测试/diff 核查；若只出补丁未改文件也说明。 -->")
    lines += ["", "---", "", f"## 第二部分：未放行项人工判断材料（{len(unapproved)} 项，三席直白重审）", ""]

    if not unapproved:
        lines.append("所有议题均已获一致放行，没有未放行项，无需人工拍板。\n")
    else:
        ids_hint = f"「{unapproved[0]['id']} 改」「{unapproved[-1]['id']} 不改」"
        lines.append(f"> 怎么看下面的内容：每条先告诉你三席各自觉得「有没有这个问题、建议改不改」，再放三席各自的大白话原话（问题存不存在、造成影响、怎么修）。看完你直接回复编号+决定（例如{ids_hint}，或「编号 按某席的方案改」）即可。\n")
        for x in unapproved:
            lines += [f"### {x['id']} {x['title']}", "",
                      f"- **为什么没直接放行**：{x['tag']}"]
            if x["id"] in decisions:
                d = decisions[x["id"]]
                lines.append(f"- **用户拍板结果**：{'执行修改' if d['action'] == 'apply' else '不修改'} — {d['instruction']}")
            lines += ["", "**三席态度速览**："]
            for s in seats:
                sec = delib_parsed[s].get(x["id"], "")
                exist = extract_bullet(sec, "问题存不存在") or "（该席未按格式返回，见下方原文）"
                advice = extract_bullet(sec, "我的建议")
                exist_short = exist.replace("\n", " ").split("。")[0][:60]
                advice_short = advice.replace("\n", " ")[:40] if advice else ""
                lines.append(f"- {s}：{exist_short}" + (f"；建议：{advice_short}" if advice_short else ""))
            lines += ["", "**三席各自的直白判断（原话摘录）**：", ""]
            for s in seats:
                sec = delib_parsed[s].get(x["id"], "")
                lines.append(f"#### 来自 {s}")
                lines.append(sec if sec else ("（该席本轮未返回完整意见或席位调用失败；其上一轮理由：" +
                                              (x["votes"][s]["reason"] if x.get("votes", {}).get(s) and x["votes"][s] else "无") + "）"))
                lines.append("")
            lines += ["**原始问题与修复方案对照（合并稿原文）**：", "", x["body"], "", "---", ""]

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({"final_report": str(out), "approved": len(approved),
                      "unapproved": len(unapproved), "missing_stage3": missing_detail}, ensure_ascii=False))
    # safe_to_modify 为 False 时不允许拿报告里的放行清单直接改代码；缺直白意见时返回 2 提醒主调度补跑或如实声明
    if missing_detail or (approved and not data.get("safe_to_modify", True)):
        return 2
    return 0


# ---------------- 人工拍板落盘（防越权、防笔误） ----------------

def cmd_record_decisions(args) -> int:
    data = json.loads(Path(args.jury_result).read_text(encoding="utf-8"))
    approved_ids = set(data.get("approved_ids", []))
    unapproved_ids = set(data.get("unapproved_ids", []))
    all_ids = approved_ids | unapproved_ids

    raw_text = args.decisions_text or ""
    if args.decisions_file:
        raw_text = Path(args.decisions_file).read_text(encoding="utf-8")
    # 支持「M06 改、M07 按 model-a 方案改；M09 不改」或逐行
    parts = [p.strip() for p in re.split(r"[;\n；]+", raw_text) if p.strip()]
    if len(parts) <= 1 and "、" in raw_text:
        parts = [p.strip() for p in raw_text.split("、") if p.strip()]

    decisions, errors = [], []
    seen = set()
    for part in parts:
        m = re.match(r"^[\-*\s]*\[?(M\d+)\]?\s*[:：|｜]?\s*(.+)$", part, re.I)
        if not m:
            errors.append(f"无法识别这条拍板（请用「M06 改」或「M07 按某席方案改」格式）：{part}")
            continue
        iid, body = m.group(1).upper(), m.group(2).strip()
        if iid in seen:
            errors.append(f"{iid} 重复拍板，请合并成一条明确指令")
            continue
        seen.add(iid)
        if iid not in all_ids:
            errors.append(f"{iid} 不在本轮议题编号（{sorted(all_ids)}）中，已拒绝（防止改错对象）")
            continue
        if iid in approved_ids:
            # 已放行项若用户明确说「不改」则尊重用户；其他指令提示无需拍板
            if re.search(r"不改|别改|不要改|跳过|取消", body):
                decisions.append({"id": iid, "action": "skip", "instruction": body, "note": "用户撤回该放行项修改"})
            else:
                errors.append(f"{iid} 已在第二阶段一致放行；若要改它无需拍板，若要取消请写「{iid} 不改」")
            continue
        if re.search(r"^(不改|不要改|别改|不改了|跳过|先不改|放弃)", body):
            decisions.append({"id": iid, "action": "skip", "instruction": body})
        else:
            decisions.append({"id": iid, "action": "apply", "instruction": body})

    if errors:
        for e in errors:
            print("拍板错误：" + e, file=sys.stderr)
        return 1
    if not decisions:
        print("拍板错误：没有解析到任何有效决定", file=sys.stderr)
        return 1

    out_file = Path(args.out)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps({"decisions": decisions}, ensure_ascii=False, indent=2), encoding="utf-8")

    apply_list = [d for d in decisions if d["action"] == "apply"]
    skip_list = [d for d in decisions if d["action"] == "skip"]
    title_by_id = {x["id"]: x["title"] for x in data.get("items", [])}
    md = ["# 人工拍板执行单（主调度必须严格照单修改，不得顺手改未列项）", "",
          "## 需要执行的修改", ""]
    if not apply_list:
        md.append("- 无")
    for d in apply_list:
        md.append(f"- **{d['id']}**（{title_by_id.get(d['id'], '')}）：{d['instruction']}")
    md += ["", "## 明确不改的项", ""]
    if not skip_list:
        md.append("- 无")
    for d in skip_list:
        md.append(f"- **{d['id']}**：{d['instruction']}")
    md_path = out_file.parent / "人工拍板执行单.md"
    md_path.write_text("\n".join(md) + "\n", encoding="utf-8")
    print(json.dumps({"decisions_json": str(out_file), "sheet": str(md_path),
                      "apply": [d["id"] for d in apply_list], "skip": [d["id"] for d in skip_list]}, ensure_ascii=False))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="「自动审查v2」复审、票决、覆盖审计与人工拍板工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("merge")
    p.add_argument("--merged-items", required=True, help="主模型写好的去重议题清单 md（含 ### [M01] 标题，标注「对应原始发现：A01, B02」）")
    p.add_argument("--review-dir", required=True, help="第一阶段 panel.py 的输出目录（含 summary.json）")
    p.add_argument("--seats", default=",".join(DEFAULT_SEATS))
    p.add_argument("--out", required=True)
    p.add_argument("--allow-unmatched", default="", help="可选：对未并入议题的原始发现逐条写不并入理由的文件（如 A03: 理由）")
    p.add_argument("--allow-partial", action="store_true", help="明知有席位缺失或未覆盖项仍继续（仅在用户同意或已声明时）")
    p.set_defaults(func=cmd_merge)

    p = sub.add_parser("build-jury-prompt")
    p.add_argument("--source", required=True)
    p.add_argument("--items", required=True)
    p.add_argument("--out", default="", help="单批模式输出 prompt 路径；分批模式下可选写一份批次索引 md")
    p.add_argument("--batch-size", type=int, default=0, help=">0 时按该议题数拆成多批，生成批次 prompt、tasks.json 和 manifest.json")
    p.add_argument("--context-chars", type=int, default=None, help="每个 prompt 中相关代码窗口的最大字符预算（0 为全文；分批模式默认 60000）")
    p.add_argument("--batch-dir", default="", help="分批模式输出目录（默认取 --out 或 items 同级下的 jury-batches）")
    p.add_argument("--api-seats", default="model-a,model-b", help="分批 tasks.json 里的外部 API 席位（主模型自审席不在 tasks 内，由主模型并行逐批写）")
    p.add_argument("--self-seat", default="self", help="主模型自审席名称（写入 manifest 供 collect 核对）")
    p.add_argument("--batch-max-tokens", type=int, default=6144, help="单批复审输出预算（默认 6144，兼顾推理模型 reasoning 消耗且避免长篇废话拖慢）")
    p.set_defaults(func=cmd_build_jury_prompt)

    p = sub.add_parser("tally-jury")
    p.add_argument("--items", required=True)
    p.add_argument("--jury-dir", required=True)
    p.add_argument("--seats", default=",".join(DEFAULT_SEATS))
    p.add_argument("--expected-seats", type=int, default=3, help="自动放行所需的最低有效席位数（默认 3，即三席缺一都不自动放行）")
    p.add_argument("--out-dir", default="")
    p.set_defaults(func=cmd_tally_jury)

    p = sub.add_parser("build-delib-prompt")
    p.add_argument("--source", required=True, help="原始带行号材料（追溯当初行号用）")
    p.add_argument("--current-source", default="", help="执行完放行修改后的当前代码（带行号），强烈建议提供以防基于旧代码误改/回退放行项")
    p.add_argument("--pack", required=True)
    p.add_argument("--out", default="", help="单批模式输出 prompt 路径；分批模式下可选写索引 md")
    p.add_argument("--batch-size", type=int, default=0, help=">0 时按未放行议题数拆成多批（每个分批都带禁止回退清单与当前代码相关片段）")
    p.add_argument("--context-chars", type=int, default=None, help="每批代码窗口字符预算（0 为全文；分批模式默认 60000，且只取当前代码不叠旧代码全文）")
    p.add_argument("--batch-dir", default="", help="分批模式输出目录（默认 delib-batches）")
    p.add_argument("--api-seats", default="model-a,model-b")
    p.add_argument("--self-seat", default="self")
    p.add_argument("--batch-max-tokens", type=int, default=8192, help="单批直白重审输出预算（默认 8192）")
    p.set_defaults(func=cmd_build_delib_prompt)

    p = sub.add_parser("final-report")
    p.add_argument("--jury-result", required=True)
    p.add_argument("--delib-dir", default="")
    p.add_argument("--seats", default=",".join(DEFAULT_SEATS))
    p.add_argument("--mod-log", default="", help="主模型写好的放行修改记录 md（自动嵌入报告，免手改长报告）")
    p.add_argument("--decisions", default="", help="record-decisions 生成的 decisions.json（可选，嵌入用户拍板结果）")
    p.add_argument("--out", required=True)
    p.set_defaults(func=cmd_final_report)

    p = sub.add_parser("record-decisions")
    p.add_argument("--jury-result", required=True)
    p.add_argument("--decisions-text", default="", help="如「M06 改; M07 按 model-a 的方案改; M09 不改」")
    p.add_argument("--decisions-file", default="", help="UTF-8 文本文件，逐行一条拍板")
    p.add_argument("--out", required=True, help="输出 decisions.json 路径")
    p.set_defaults(func=cmd_record_decisions)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
