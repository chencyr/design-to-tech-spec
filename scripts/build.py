#!/usr/bin/env python3
"""產生 Implement Tech Spec Doc 的圖、檢查結果和 HTML。

用法：
  python3 scripts/build.py <文件目錄> [check.py 的選項，例如 --repo <路徑> --target develop]

步驟：
  (1) diagrams/*.puml → out/*.svg（PlantUML，需要 Graphviz）
  (2) 跑 check.py，結果寫進 index.md 的 <!-- check-results:start --> 和 <!-- check-results:end --> 之間
  (3) index.md → index.html（pandoc；SVG 內嵌，單一檔案）。沒有 pandoc 時略過這一步，index.md 本身仍可閱讀

index.md 用一般的 markdown 圖片語法放圖：![O-01 穩健圖](out/o-01-robustness.svg)
每一張 .puml 都要放進 index.md，否則中止。
結束碼：0＝完成且檢查全部通過；1＝完成但有檢查不通過；2＝無法完成。
"""
import html
import re
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent

CSS = """
:root { --fg:#1f2328; --muted:#59636e; --line:#d1d9e0; --bg-soft:#f6f8fa; --accent:#0b6bcb; }
* { box-sizing: border-box; }
body { margin:0; font-family: -apple-system, "PingFang TC", "Noto Sans TC", "Microsoft JhengHei", sans-serif;
       color:var(--fg); line-height:1.7; font-size:16px; background:#fff; }
main { max-width: 1100px; margin: 0 auto; padding: 32px 24px 80px; }
h1 { font-size: 28px; margin: 0 0 16px; }
h2 { font-size: 22px; margin: 48px 0 12px; padding-bottom: 6px; border-bottom: 1px solid var(--line); }
h3 { font-size: 18px; margin: 32px 0 8px; }
table { border-collapse: collapse; width: 100%; margin: 12px 0; font-size: 15px; }
th, td { border: 1px solid var(--line); padding: 6px 10px; text-align: left; vertical-align: top; }
th { background: var(--bg-soft); }
code { background: var(--bg-soft); padding: 1px 5px; border-radius: 4px; font-size: 0.92em; }
.figure { border: 1px solid var(--line); border-radius: 8px; padding: 12px; margin: 12px 0 16px; background:#fff; }
.figure .scroll { overflow: auto; max-height: 80vh; }
.figure .tools { font-size: 14px; color: var(--muted); margin-top: 8px; }
.figure .tools a { color: var(--accent); }
.meta { color: var(--muted); font-size: 14px; }
"""

IMG = re.compile(r'(?:<p>\s*)?(?:<figure>\s*)?<img src="out/([\w-]+)\.svg"[^>]*>(?:\s*<figcaption>.*?</figcaption>)?'
                 r'(?:\s*</figure>)?(?:\s*</p>)?', re.S)


def fail(msg):
    print(f"錯誤：{msg}", file=sys.stderr)
    sys.exit(2)


def render_svgs(doc):
    if not shutil.which("plantuml"):
        fail("找不到 plantuml（需要 PlantUML 與 Graphviz）")
    pumls = sorted(p for p in (doc / "diagrams").glob("*.puml"))
    if not pumls:
        fail(f"{doc / 'diagrams'} 裡沒有 .puml")
    out = doc / "out"
    out.mkdir(exist_ok=True)
    r = subprocess.run(["plantuml", "-charset", "UTF-8", "-tsvg", "-o", str(out)] + [str(p) for p in pumls],
                       capture_output=True, text=True)
    if r.returncode != 0:
        fail("PlantUML 產生失敗：\n" + (r.stderr or r.stdout))
    return {p.stem: out / f"{p.stem}.svg" for p in pumls}


def figure(stem, svg_path):
    svg = svg_path.read_text(encoding="utf-8")
    svg = re.sub(r'^<\?xml[^>]*\?>', '', svg).strip()
    # 縮放到版面寬度，但不超過原尺寸：拿掉固定寬高，改用 viewBox
    vb = re.search(r'viewBox="[\d.]+ [\d.]+ ([\d.]+) [\d.]+"', svg)
    native = float(vb.group(1)) if vb else 1000
    head_end = svg.index(">") + 1
    head = re.sub(r'\s(width|height)="[^"]*"', '', svg[:head_end])
    head = re.sub(r'\sstyle="[^"]*"', '', head)
    head = head[:-1] + f' style="width:100%;max-width:{native:.0f}px;height:auto;">'
    svg = head + svg[head_end:]
    return (f'<div class="figure" id="fig-{stem}"><div class="scroll">{svg}</div>'
            f'<div class="tools">原始檔 <code>diagrams/{stem}.puml</code>｜'
            f'<a href="out/{stem}.svg" target="_blank">在新分頁開啟原尺寸</a></div></div>')


def main():
    if len(sys.argv) < 2 or sys.argv[1].startswith("-"):
        print(__doc__)
        return 2
    doc = Path(sys.argv[1]).resolve()
    if not (doc / "index.md").exists():
        fail(f"{doc} 裡沒有 index.md")

    svgs = render_svgs(doc)

    md = (doc / "index.md").read_text(encoding="utf-8")
    placed = set(re.findall(r'\]\(out/([\w-]+)\.svg\)', md))
    missing = sorted(set(svgs) - placed)
    if missing:
        fail("這些圖沒有放進 index.md：" + "、".join(missing))
    unknown = sorted(placed - set(svgs))
    if unknown:
        fail("index.md 引用了不存在的圖：" + "、".join(unknown))

    r = subprocess.run([sys.executable, "-I", str(SCRIPTS / "check.py"), str(doc), "--write"] + sys.argv[2:],
                       capture_output=True, text=True)
    if r.returncode == 2:
        fail("check.py：" + r.stderr.strip())
    check_failed = r.returncode == 1
    print(r.stdout.splitlines()[2] if len(r.stdout.splitlines()) > 2 else r.stdout)

    if not shutil.which("pandoc"):
        print("沒有 pandoc，略過 index.html；index.md 和 out/*.svg 已更新。")
        return 1 if check_failed else 0

    md = (doc / "index.md").read_text(encoding="utf-8")
    md = re.sub(r'^---\n.*?\n---\n', '', md, flags=re.S)
    body = subprocess.run(["pandoc", "-f", "gfm", "-t", "html", "--wrap=none"], input=md,
                          capture_output=True, text=True, check=True).stdout
    body = IMG.sub(lambda m: figure(m.group(1), svgs[m.group(1)]), body)
    title_m = re.search(r'^# (.+)$', md, re.M)
    title = title_m.group(1) if title_m else doc.name
    page = f"""<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title><style>{CSS}</style></head>
<body><main>{body}
<p class="meta">由 scripts/build.py 產生；請改 index.md 與 diagrams/*.puml，不要直接改這個檔案。</p>
</main></body></html>"""
    (doc / "index.html").write_text(page, encoding="utf-8")
    print(f"已產生 {doc / 'index.html'}")
    return 1 if check_failed else 0


if __name__ == "__main__":
    sys.exit(main())
