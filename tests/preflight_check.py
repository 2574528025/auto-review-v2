"""打包与上架前预检脚本。

依赖：PyYAML（pip install pyyaml）
用途：
1. 把 auto-review-v2/ 技能目录打成标准 zip（输出到 dist/auto-review-v2.zip，已加入 .gitignore）。
2. 校验 zip 层级、frontmatter 必填字段、隐私路径、回环地址和疑似密钥。
3. 校验仓库 assets/icon.png 是否为 512x512 且不超过 500KB。
"""

import re
import struct
import sys
import zipfile
from pathlib import Path

try:
    import yaml
except ImportError:
    print("缺少依赖 PyYAML，请先运行：python -m pip install pyyaml", file=sys.stderr)
    sys.exit(1)

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "auto-review-v2"
ZIP = ROOT / "dist" / "auto-review-v2.zip"
ICON = ROOT / "assets" / "icon.png"

errors = []


def ok(name, cond, detail=""):
    print(("PASS: " if cond else "FAIL: ") + name + (f" | {detail}" if detail and not cond else ""))
    if not cond:
        errors.append(name)


# 1. 打包 zip：根目录为 auto-review-v2/，排除缓存/测试/密钥文件
for p in list(PKG.rglob("__pycache__")):
    for f in p.iterdir():
        f.unlink()
    p.rmdir()

allowed_top = {"SKILL.md", "config.json", "scripts", "references"}
for p in PKG.iterdir():
    ok(f"包根目录内容合规：{p.name}", p.name in allowed_top, p.name)

ZIP.parent.mkdir(parents=True, exist_ok=True)
if ZIP.exists():
    ZIP.unlink()
with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
    for p in sorted(PKG.rglob("*")):
        if p.is_file():
            arc = f"auto-review-v2/{p.relative_to(PKG).as_posix()}"
            zf.write(p, arc)

with zipfile.ZipFile(ZIP) as zf:
    names = zf.namelist()
    ok("zip 含 auto-review-v2/SKILL.md", "auto-review-v2/SKILL.md" in names)
    bad_names = [
        n for n in names
        if "__MACOSX" in n or "__pycache__" in n or n.endswith((".pyc", ".DS_Store")) or "_skillhub_meta" in n
    ]
    ok("zip 无元数据/缓存垃圾文件", not bad_names, str(bad_names))
    depth_bad = [n for n in names if len(n.split("/")) - 1 > 2]
    ok("zip 目录层级不超过两级", not depth_bad, str(depth_bad))
    skill_md = zf.read("auto-review-v2/SKILL.md").decode("utf-8")
    ok("zip 大小 <= 3MB", ZIP.stat().st_size <= 3 * 1024 * 1024, f"{ZIP.stat().st_size} bytes")

# 2. YAML frontmatter 严格解析与必填字段
m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", skill_md, re.S)
ok("SKILL.md frontmatter 存在", bool(m))
fm = yaml.safe_load(m.group(1))
ok("frontmatter 解析为字典", isinstance(fm, dict))

required = ["name", "display_name", "display_name_en", "description", "description_zh", "description_en", "version", "author"]
for k in required:
    ok(f"必填字段 {k} 非空", isinstance(fm.get(k), str) and fm[k].strip() != "")

ok("name 为小写 kebab-case", bool(re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", fm.get("name", ""))), fm.get("name"))
ok("name 与 zip 根目录名一致", fm.get("name") == "auto-review-v2")
ok("version 为 SemVer", bool(re.fullmatch(r"\d+\.\d+\.\d+", str(fm.get("version")))))
ok("无 agent_created 等本地字段", "agent_created" not in fm)
ok("description <= 1024 字符", len(fm["description"]) <= 1024, str(len(fm["description"])))

for k in ("examples_zh", "examples_en"):
    v = fm.get(k)
    ok(f"{k} 为列表且 <=3 条", isinstance(v, list) and 1 <= len(v) <= 3 and all(isinstance(x, str) and x.strip() for x in v))

ok("SKILL.md 不超过 500 行", len(skill_md.splitlines()) <= 500, str(len(skill_md.splitlines())))

# 3. 隐私/密钥/路径扫描
leaks = []
secret_re = re.compile(r"sk-[A-Za-z0-9_\-]{12,}")
for p in PKG.rglob("*"):
    if p.is_file() and p.suffix in (".py", ".md", ".json", ".txt"):
        t = p.read_text(encoding="utf-8")
        if re.search(r"[A-Za-z]:[/\\]Users[/\\][^/\\]+", t):
            leaks.append(f"{p.relative_to(PKG)}: 含个人 Windows 用户目录路径")
        if secret_re.search(t):
            leaks.append(f"{p.relative_to(PKG)}: 疑似硬编码 sk- 密钥")
        if "127.0.0.1" in t or "localhost" in t:
            leaks.append(f"{p.relative_to(PKG)}: 写死本地回环地址")
ok("包内无个人路径/写死回环地址/疑似密钥", not leaks, str(leaks))

# 4. 图标规格：512x512 PNG <= 500KB
data = ICON.read_bytes()
w, h = struct.unpack(">II", data[16:24])
ok("图标为 512x512 且 <=500KB", w == 512 and h == 512 and len(data) <= 500 * 1024, f"{w}x{h}, {len(data)}B")

if errors:
    print(f"\n预检未通过，共 {len(errors)} 项问题：{errors}")
    sys.exit(1)
print(f"\n预检全部通过！zip: {ZIP} ({ZIP.stat().st_size} bytes)，图标: {ICON} ({ICON.stat().st_size} bytes)")
