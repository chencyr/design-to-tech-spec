#!/usr/bin/env python3
"""Implement Tech Spec Doc 的自動檢查（22 項，見 references/checks.md）。

用法：
  撰寫時（只看文件）：
    python3 scripts/check.py <文件目錄>
  實作途中或完成後（對照程式碼）：
    python3 scripts/check.py <文件目錄> --repo <程式 repo> [--rev HEAD] [--target <目標分支> | --base <基準版>]

<文件目錄> 裡要有 index.md、diagrams/*.puml，以及 build.py 產生的 out/*.svg。

選項：
  --config <檔案>  檢查設定，預設讀 <文件目錄>/check.json（沒有這個檔也可以）
  --write          把結果寫進 index.md 的 <!-- check-results:start --> 和 <!-- check-results:end --> 之間

結束碼：0＝全部通過（可宣告類有宣告也算）；1＝有不通過；2＝用法或環境錯誤。
只讀 git 裡 commit 過的內容（git show、git grep），不會改動程式 repo。
"""
import argparse
import datetime
import importlib.util
import json
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent

PAGE_WIDTH, MIN_FONT, BASE_FONT, MAX_SCALED_H = 1100, 10, 13, 1800
MAX_W = PAGE_WIDTH * BASE_FONT / MIN_FONT  # 1,430px：縮到頁寬後，13px 的字不小於 10px

TYPE_OF = {"robustness": "robustness", "frame": "robustness", "class": "class", "sequence": "sequence",
           "activity": "activity", "state": "state", "er": "er"}

LIMITS = {"robustness": {"節點": 15, "連線": 20}, "class": {"類別": 15, "模組": 15},
          "sequence": {"參與者": 6, "訊息": 15}, "activity": {"動作": 15, "泳道": 4},
          "state": {"狀態": 8}, "er": {"表": 10}}

IMPL_CHECKS = {10, 11, 12, 13, 14, 16, 18, 19}  # 需要語言轉接層
REPO_CHECKS = IMPL_CHECKS | {15}                 # 需要程式 repo

MARK_START, MARK_END = "<!-- check-results:start -->", "<!-- check-results:end -->"

# 前後不是英數或底線：中文字在 Python 的 \w 裡，不能用 \b 切
A_L, A_R = r"(?<![A-Za-z0-9_])", r"(?![A-Za-z0-9_])"

CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
# 類別圖的元素宣告：名稱可以有點（set separator none 時的 threading.Thread）
CLASS_DECL = re.compile(r'(abstract(?:\s+class)?|class|interface|enum|struct|protocol|record|dataclass|exception|annotation)'
                        r'\s+([\w.]+)((?:\s+<<[^>]+>>)*)([^{]*)(\{)?\s*$')
# 類別圖裡不該出現的元素：拿來代替類別的方塊
NON_CLASS = ("rectangle", "component", "card", "node", "agent", "artifact", "folder", "frame", "cloud", "storage",
             "usecase", "object", "map", "actor", "boundary", "control", "entity", "database", "queue",
             "collections", "file", "stack", "hexagon", "person")
ARROW = r'[<*o#x}+^|]*[-.]+(?:\[[^\]]*\])?(?:up|down|left|right|le|ri|do|u|d|l|r)?[-.]*[>*o#x{+^|]*'


class UsageError(Exception):
    pass


# ---------- 讀圖 ----------

class Diagram:
    def __init__(self, path):
        self.path = path
        self.name = path.stem
        m = re.match(r'(o-\d+|d\d+-\d+)-([a-z]+)', self.name)
        if not m or m.group(2) not in TYPE_OF:
            raise UsageError(f"圖的檔名不符規則：{path.name}（應為 o-01-robustness.puml、d2-1-frame.puml 這類）")
        self.overview = self.name.startswith("o-")
        self.type = TYPE_OF[m.group(2)]
        raw = path.read_text(encoding="utf-8")
        self.declared = {m.group(1).strip() for m in re.finditer(r"^\s*'\s*刻意省略:\s*([^｜\n]+)｜", raw, re.M)}
        self.text = "\n".join(l for l in raw.splitlines() if not l.strip().startswith("'"))
        self.flat = self.text.replace("\\n", "")

    @property
    def label(self):
        a, b = self.name.split("-")[:2]
        return f"{a.upper()}-{b}"

    def elements(self):
        """穩健圖節點、循序圖參與者：alias → {kind, lines}。"""
        out = {}
        for m in re.finditer(r'^\s*(actor|boundary|control|entity|participant|database|queue|collections)\s+"([^"]*)"\s+as\s+(\w+)',
                             self.text, re.M):
            out[m.group(3)] = {"kind": m.group(1), "lines": m.group(2).split("\\n")}
        return out

    def links(self):
        """兩個 alias 之間的連線，不含 hidden。回傳 (起, 箭頭, 迄)。"""
        out = []
        for m in re.finditer(r'^\s*(\w+)\s+(<?[-.]+(?:\[([^\]]*)\])?[-.]*>?)\s+(\w+)', self.text, re.M):
            if "hidden" in (m.group(3) or ""):
                continue
            out.append((m.group(1), m.group(2), m.group(4)))
        return out

    def robustness_edges(self):
        el = self.elements()
        return [(a, b) for a, _, b in self.links() if a in el and b in el]

    def messages(self):
        return [(m.group(1), m.group(2), m.group(3)) for m in
                re.finditer(r'^\s*(\w+)\s+-+>\s+(\w+)\s*:\s*(.+)$', self.text, re.M)]

    def classes(self):
        """類別圖：name → {stereos, sections: {段落: [方法]}, resp: 職責（沒寫是空字串）}。"""
        out = {}
        cur, section = None, "（無分段）"
        for line in self.text.splitlines():
            s = line.strip()
            m = CLASS_DECL.match(s)
            if m:
                cur = m.group(2)
                c = out.setdefault(cur, {"stereos": [], "sections": {}, "resp": ""})
                c["stereos"] += [x.strip() for x in re.findall(r'<<([^>]+)>>', m.group(3) or "")]
                section = "（無分段）"
                if not m.group(5):
                    cur = None
                continue
            if cur and s == "}":
                cur = None
                continue
            if cur:
                rm = re.match(r'職責[：:]\s*(\S.*)$', s)
                if rm:
                    out[cur]["resp"] = out[cur]["resp"] or rm.group(1).strip()
                    continue
                sm = re.match(r'\.\.\s*(.+?)\s*\.\.$', s)
                if sm:
                    section = sm.group(1)
                    continue
                mm = re.match(r'(?:\{abstract\}\s*|\{static\}\s*)*[+#~-]?(?:\{abstract\}\s*|\{static\}\s*)*(\w+)\(', s)
                if mm:
                    out[cur]["sections"].setdefault(section, []).append(mm.group(1))
        return out

    def inherits(self):
        """(子, 父)。"""
        pairs = []
        for pat, child_first in ((r'(\w+)\s+<\|[-.]+\s+(\w+)', False), (r'(\w+)\s+[-.]+\|>\s+(\w+)', True)):
            for m in re.finditer(r'^\s*' + pat, self.text, re.M):
                pairs.append((m.group(1), m.group(2)) if child_first else (m.group(2), m.group(1)))
        return pairs

    def class_outline(self):
        """第 21 項要看的東西：類別本體、註記、圖例以外的行，以及其中的 package、連線、extends。"""
        lines, skip, body, notes = [], None, False, set()
        for line in self.text.splitlines():
            s = line.strip()
            if body:
                body = s != "}"
                continue
            if skip:
                if re.match(skip, s):
                    skip = None
                continue
            nm = re.match(r'note\s+(?:"[^"]*"\s+)?as\s+(\w+)', s)
            if nm:
                notes.add(nm.group(1))
            if re.match(r'note\b', s) and ":" not in s and not re.match(r'note\s+"', s):  # 多行的註記
                skip = r'end\s*note$'
                continue
            if re.match(r'legend\b', s):
                skip = r'end\s*legend$'
                continue
            m = CLASS_DECL.match(s)
            if m and m.group(5):
                body = True
            lines.append(s)
        text = "\n".join(lines)
        packages = [(m.group(1) if m.group(1) is not None else m.group(2), m.group(3))
                    for m in re.finditer(r'^package\s+(?:"([^"]*)"|([^\s"{<]+))(?:\s+as\s+(\w+))?', text, re.M)]
        declared = set(self.classes())
        declared |= {alias or label for label, alias in packages}
        declared |= notes
        declared |= set(re.findall(r'^(?:abstract\s+)?(?:class|interface|enum)\s+"[^"]*"\s+as\s+(\w+)', text, re.M))
        ends = set()
        for m in re.finditer(r'^([\w.]+)\s+(?:"[^"]*"\s+)?' + ARROW + r'\s+(?:"[^"]*"\s+)?([\w.]+)', text, re.M):
            ends |= {m.group(1), m.group(2)}
        for m in CLASS_DECL.finditer(text):
            for par in re.findall(r'\b(?:extends|implements)\s+([\w.]+(?:\s*,\s*[\w.]+)*)', m.group(4) or ""):
                ends |= {x.strip() for x in par.split(",")}
        return {
            "quoted": re.findall(r'^(?:abstract\s+)?(?:class|interface|enum)\s+"([^"]*)"', text, re.M),
            "packages": packages,
            "undeclared": sorted(ends - declared),
            "non_class": sorted(set(re.findall(r'^(' + "|".join(NON_CLASS) + r')\s+["\w]', text, re.M))),
        }

    def er_tables(self):
        return set(re.findall(r'^\s*entity\s+"(\w+)"', self.text, re.M)) if self.type == "er" else set()

    def blocks(self):
        code = re.findall(r'<code>(.*?)</code>', self.text, re.S)
        js = re.findall(r'^json\s+"[^"]*"\s+as\s+\w+\s*\{(.*?)^\}', self.text, re.S | re.M)
        return code + js

    def counts(self):
        """概觀圖元素上限要數的東西（第 20 項）。"""
        if self.type == "robustness":
            return {"節點": len(self.elements()), "連線": len(self.robustness_edges())}
        if self.type == "class":
            classes = self.classes()
            packages = re.findall(r'^\s*package\s+', self.text, re.M)
            if not classes and packages:  # 模組總覽：只畫模組和依賴
                return {"模組": len(packages)}
            return {"類別": len(classes)}
        if self.type == "sequence":
            el = self.elements()
            return {"參與者": len(el), "訊息": sum(1 for a, _, b in self.links() if a in el and b in el)}
        if self.type == "activity":
            actions = re.findall(r'^\s*:(.*?)[;|<>/\]}]\s*$', self.text, re.S | re.M)
            lanes = set(re.findall(r'^\s*\|(?:#\w+\|)?([^|\n]+)\|', self.text, re.M))
            return {"動作": len(actions), "泳道": len(lanes)}
        if self.type == "state":
            names = set(re.findall(r'^\s*state\s+(?:"[^"]*"\s+as\s+)?(\w+)', self.text, re.M))
            for a, _, b in self.links():
                names |= {a, b}
            return {"狀態": len(names)}
        if self.type == "er":
            return {"表": len(self.er_tables())}
        return {}


# ---------- 讀 index.md ----------

def md_tables(md):
    """所有 markdown 表格：[(表頭, [列])]。"""
    tables, cur = [], None
    for line in md.splitlines():
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if cur is None:
                cur = (cells, [])
            elif not all(re.fullmatch(r':?-+:?', c) for c in cells):
                cur[1].append(cells)
        elif cur is not None:
            tables.append(cur)
            cur = None
    if cur is not None:
        tables.append(cur)
    return tables


def tables_with(md, first_header):
    return [t for t in md_tables(md) if t[0][0] == first_header]


# ---------- 程式 repo（只讀 git） ----------

class Repo:
    def __init__(self, path, adapter, cfg):
        self.path = path
        self.ad = adapter
        self.cfg = cfg

    def run(self, *args, check=False):
        r = subprocess.run(["git", "-C", self.path] + list(args), capture_output=True, text=True)
        if check and r.returncode != 0:
            raise UsageError(f"git {' '.join(args)} 失敗：{r.stderr.strip()}")
        return r.stdout

    def rev_ok(self, rev):
        return subprocess.run(["git", "-C", self.path, "rev-parse", "--verify", "-q", rev + "^{commit}"],
                              capture_output=True).returncode == 0

    def short(self, rev):
        return self.run("rev-parse", "--short", rev).strip()

    def exists(self, rev, path):
        return subprocess.run(["git", "-C", self.path, "cat-file", "-e", f"{rev}:{path}"],
                              capture_output=True).returncode == 0

    @lru_cache(maxsize=None)
    def class_file(self, rev, name, kind="source"):
        paths = self.cfg[f"{kind}_paths"]
        out = self.run("grep", "-l", "-E", "-e", self.ad.class_grep_pattern(name), rev, "--", *paths)
        files = [l.split(":", 1)[1] for l in out.splitlines() if l]
        return files[0] if files else None

    @lru_cache(maxsize=None)
    def show(self, rev, path):
        return self.run("show", f"{rev}:{path}")

    def has_method(self, rev, cls, meth):
        f = self.class_file(rev, cls)
        return bool(f) and self.ad.has_method(self.show(rev, f), meth)

    def method_body(self, rev, cls, meth):
        f = self.class_file(rev, cls)
        return self.ad.method_body(self.show(rev, f), meth) if f else None

    @lru_cache(maxsize=None)
    def grep_fixed(self, rev, text):
        paths = self.cfg["source_paths"] + self.cfg["migration_paths"]
        return bool(self.run("grep", "-l", "-F", "-e", text, rev, "--", *paths).strip())

    def grep_files(self, rev, pattern, paths):
        out = self.run("grep", "-l", "-E", "-e", pattern, rev, "--", *paths)
        return [l.split(":", 1)[1] for l in out.splitlines() if l]


def load_adapter(lang):
    sys.dont_write_bytecode = True  # 不在 skill 目錄留下 __pycache__
    path = SCRIPTS / "adapters" / f"{lang}.py"
    if not path.exists():
        return None
    spec = importlib.util.spec_from_file_location(f"adapter_{lang}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def available_adapters():
    return sorted(p.stem for p in (SCRIPTS / "adapters").glob("*.py") if not p.stem.startswith("_"))


def resolve_base(repo, rev, target, base):
    """基準版＝變更分支和目標分支的分岔點（git merge-base）。"""
    if base:
        if not repo.rev_ok(base):
            raise UsageError(f"找不到基準版 {base}")
        return base, f"指定的 {base}"
    if target and not repo.rev_ok(target):
        raise UsageError(f"找不到目標分支 {target}")
    candidates = [target] if target else []
    if not target:
        head = repo.run("symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD").strip()
        candidates += [c for c in (head, "develop", "origin/develop", "main", "origin/main", "master", "origin/master") if c]
    for t in candidates:
        if repo.rev_ok(t):
            mb = repo.run("merge-base", t, rev).strip()
            if mb:
                return mb, f"`{rev}` 和 `{t}` 的分岔點"
    raise UsageError("算不出基準版：用 --target 指定目標分支，或用 --base 直接指定")


# ---------- 主程式 ----------

def first_sentence(text, limit=80):
    """未決摘要只列問題那一句；太長才截，截之前拿掉反引號，避免切在程式碼標記中間。"""
    m = re.search(r"[。？?]", text)  # 問句保留問號，敘述句去掉句號
    head = (text[:m.end()] if m and m.group() != "。" else text[:m.start()] if m else text).strip()
    if len(head) > limit:
        head = head.replace("`", "")[:limit] + "…"
    return head


def run_checks(doc, repo, rev, base, cfg, lang_note):
    diagrams = [Diagram(p) for p in sorted((doc / "diagrams").glob("*.puml"))]
    if not diagrams:
        raise UsageError(f"{doc / 'diagrams'} 裡沒有 .puml")
    md = (doc / "index.md").read_text(encoding="utf-8")
    md_body = md.split(MARK_START)[0] + (md.split(MARK_END, 1)[1] if MARK_END in md else "")
    out_dir = doc / "out"

    declared = set()
    for d in diagrams:
        declared |= d.declared
    declared |= {m.group(1).strip() for m in re.finditer(r'^-?\s*刻意省略:\s*([^｜\n]+)｜', md_body, re.M)}
    used_decl = set()

    def is_declared(*items):
        """宣告可以寫名稱、`類別.方法`，或 `類別.*`（整個類別）。"""
        for item in items:
            if item in declared:
                used_decl.add(item)
                return True
        return False

    overview = [d for d in diagrams if d.overview]
    ov_text = "\n".join(d.flat for d in overview)

    cls_methods, cls_info, parent = {}, {}, {}
    for d in diagrams:
        if d.type != "class":
            continue
        for name, c in d.classes().items():
            info = cls_info.setdefault(name, {"stereos": set(), "sections": {}})
            info["stereos"] |= set(c["stereos"])
            for sec, ms in c["sections"].items():
                info["sections"].setdefault(sec, set()).update(ms)
                cls_methods.setdefault(name, set()).update(ms)
        for child, par in d.inherits():
            parent.setdefault(child, set()).add(par)

    def methods_of(name, seen=None):
        seen = seen or set()
        if name in seen:
            return set()
        seen.add(name)
        ms = set(cls_methods.get(name, set()))
        for p in parent.get(name, ()):
            ms |= methods_of(p, seen)
        return ms

    all_methods = set().union(*cls_methods.values()) if cls_methods else set()
    results = []  # (編號, 檢查, 時機, 類型, 問題清單 或 None＝未執行, 備註, 不適用的原因)

    def add(no, title, when, kind, problems, note="", na=None):
        """na：檢查對象是 0 個時的原因。沒有東西可查不算通過，報告寫「不適用」。"""
        results.append((no, title, when, kind, problems, note, na if problems == [] else None))

    ad = repo.ad if repo else None

    def skipped(no):
        if no in REPO_CHECKS and not repo:
            return "未執行：實作後才跑，要加 `--repo`"
        if no in IMPL_CHECKS and not ad:
            return f"人工核對：{lang_note}"
        return None

    # 1 穩健圖連線規則
    allowed = {frozenset(["actor", "boundary"]), frozenset(["boundary", "control"]), frozenset(["control"]),
               frozenset(["control", "entity"])}
    probs, n = [], 0
    for d in diagrams:
        if d.type != "robustness":
            continue
        el = d.elements()
        for a, b in d.robustness_edges():
            n += 1
            ta, tb = el[a]["kind"], el[b]["kind"]
            if frozenset([ta, tb]) not in allowed:
                probs.append(f"{d.name}：{el[a]['lines'][0]}（{ta}）→ {el[b]['lines'][0]}（{tb}）")
    add(1, "穩健圖的連線符合規則", "設計", "阻擋", probs, f"{n} 條連線", None if n else "沒有穩健圖的連線")

    # 2 循序圖訊息 → 類別圖方法
    probs, n = [], 0
    for d in diagrams:
        if d.type != "sequence":
            continue
        el = d.elements()
        for frm, to, label in d.messages():
            if frm == to or to not in el or el[to]["kind"] in ("database", "actor", "queue", "collections"):
                continue
            m = re.match(r'(\w+)\(', label)
            if not m:
                continue
            cls = next((l for l in el[to]["lines"] if l in cls_info), None)
            n += 1
            if cls is None:
                probs.append(f"{d.name}：參與者「{el[to]['lines'][0]}」對不到類別圖上的類別（訊息 `{m.group(1)}`）")
            elif m.group(1) not in methods_of(cls):
                probs.append(f"{d.name}：`{cls}.{m.group(1)}()` 不在類別圖")
    add(2, "循序圖的訊息，在類別圖上找得到對應方法", "設計", "阻擋", probs, f"{n} 則訊息",
        None if n else "沒有呼叫方法的循序圖訊息")

    # 3 狀態圖、活動圖提到的方法 → 類別圖
    probs, n = [], 0
    for d in diagrams:
        if d.type not in ("state", "activity"):
            continue
        body = re.sub(r'<code>.*?</code>', '', d.text, flags=re.S).replace("\\n", " ")
        body = re.sub(r'\(([^()]*)\)', '()', body)  # 括號裡是參數，不是方法
        for ident in sorted(set(re.findall(A_L + r'([a-z]+[A-Z][A-Za-z0-9_]*)' + A_R, body))):
            n += 1
            if ident not in all_methods and not is_declared(ident):
                probs.append(f"{d.name}：`{ident}`")
    add(3, "狀態圖、活動圖提到的方法，在類別圖上找得到", "設計", "可宣告", probs, f"{n} 個方法",
        None if n else "狀態圖、活動圖沒有提到方法")

    # 4 穩健圖的資料表 → ER
    er = set().union(*[d.er_tables() for d in diagrams])
    probs, n = [], 0
    for d in diagrams:
        if d.type != "robustness":
            continue
        for e in d.elements().values():
            if e["kind"] != "entity":
                continue
            for t in re.findall(A_L + r'([a-z][a-z0-9]*(?:_[a-z0-9]+)*)' + A_R, " ".join(e["lines"])):
                n += 1
                if t not in er and not is_declared(t):
                    probs.append(f"{d.name}：`{t}`")
    add(4, "穩健圖的資料表，在 ER 圖上找得到", "設計", "可宣告", probs, f"{n} 處", None if n else "穩健圖沒有資料表")

    # 5 範圍清單 → 概觀圖
    scope = tables_with(md_body, "類型")
    scope_rows = scope[0][1] if scope else []
    probs, scope_items = [], set()
    if not scope:
        probs.append("找不到範圍清單（第一欄表頭是「類型」的表格）")
    for row in scope_rows:
        for item in [x.strip() for x in row[1].split("、") if x.strip()]:
            scope_items.add(item)
            if item not in ov_text:
                probs.append(f"`{item}`（{row[0]}）")
    add(5, "範圍清單的每一項，至少出現在一張概觀圖", "設計", "阻擋", probs, f"{len(scope_items)} 項")

    # 6 細節圖元素 → 概觀圖
    probs, n = [], 0
    for d in diagrams:
        if d.overview:
            continue
        names = [e["lines"][0] for e in d.elements().values()]
        if d.type == "class":
            names += list(d.classes().keys())
        for nm in names:
            n += 1
            if nm not in ov_text:
                probs.append(f"{d.name}：「{nm}」")
    add(6, "細節圖的元素，在概觀圖上找得到", "設計", "阻擋", probs, f"{n} 個元素",
        None if n else ("細節圖沒有可比對的元素" if any(not d.overview for d in diagrams) else "還沒有細節圖"))

    # 7 同一個 alias 在各圖標籤第一行一致
    seen, probs = {}, []
    for d in diagrams:
        for alias, e in d.elements().items():
            first = e["lines"][0]
            if alias in seen and seen[alias][0] != first:
                probs.append(f"`{alias}`：{seen[alias][1]}「{seen[alias][0]}」≠ {d.name}「{first}」")
            seen.setdefault(alias, (first, d.name))
    add(7, "同一個項目在各圖名稱一致", "設計", "阻擋", probs, f"{len(seen)} 個 alias")

    # 8 SVG 大小
    probs, n = [], 0
    for d in diagrams:
        svg = out_dir / f"{d.name}.svg"
        if not svg.exists():
            probs.append(f"{d.name}：沒有 SVG（先跑 build.py）")
            continue
        m = re.search(r'viewBox="[\d.]+ [\d.]+ ([\d.]+) ([\d.]+)"', svg.read_text(encoding="utf-8"))
        if not m:
            probs.append(f"{d.name}：讀不到 SVG 的 viewBox")
            continue
        w, h = float(m.group(1)), float(m.group(2))
        n += 1
        scaled_h = h * min(1, PAGE_WIDTH / w)
        if w > MAX_W or scaled_h > MAX_SCALED_H:
            probs.append(f"{d.name}：{w:.0f} × {h:.0f}px")
    add(8, "SVG 大小在硬邊界內", "設計", "阻擋", probs, f"{n} 張；寬 ≤ {MAX_W:.0f}px、縮放後高 ≤ {MAX_SCALED_H}px")

    # 9 未決
    probs = []
    for t in tables_with(md_body, "編號"):
        for row in t[1]:
            if row[0].startswith("Q") and "未決" in row[-1]:
                probs.append(f"{row[0]}：{first_sentence(row[1])}")
    add(9, "沒有殘留的未決項目", "設計定案", "阻擋", probs)

    # 10 類別與方法存在於程式碼
    if skipped(10):
        add(10, "類別和方法在程式碼裡存在", "實作後", "阻擋", None, skipped(10))
    else:
        probs, n = [], 0
        for name in sorted(cls_info):
            n += 1
            if not repo.class_file(rev, name):
                probs.append(f"類別 `{name}` 找不到")
                continue
            for meth in sorted(cls_methods.get(name, ())):
                if not repo.has_method(rev, name, meth):
                    probs.append(f"`{name}.{meth}()` 找不到")
        add(10, "類別和方法在程式碼裡存在", "實作後", "阻擋", probs, f"{n} 個類別")

    # 11 類別標記 vs 基準版
    if skipped(11):
        add(11, "類別的新增、修改標記對得上基準版", "實作後", "阻擋", None, skipped(11))
    else:
        probs, n = [], 0
        for name, info in sorted(cls_info.items()):
            st = info["stereos"]
            if "ext" in st:
                continue
            n += 1
            existed = bool(repo.class_file(base, name))
            if "new" in st and existed:
                probs.append(f"`{name}` 標為新增，但基準版已存在")
            if "new" not in st and not existed:
                probs.append(f"`{name}` 標為{'修改' if 'changed' in st else '既有'}，但基準版不存在")
        add(11, "類別的新增、修改標記對得上基準版", "實作後", "阻擋", probs, f"{n} 個類別")

    # 12 方法標記 vs 基準版
    if skipped(12):
        add(12, "方法的新增、修改標記對得上基準版", "實作後", "阻擋", None, skipped(12))
    else:
        probs, n = [], 0
        for name, info in sorted(cls_info.items()):
            if "changed" not in info["stereos"]:
                continue
            for sec, ms in info["sections"].items():
                for meth in sorted(ms):
                    n += 1
                    in_base = repo.has_method(base, name, meth)
                    in_rev = repo.has_method(rev, name, meth)
                    if sec.startswith("既有") and not in_base:
                        probs.append(f"`{name}.{meth}()` 標為既有，但基準版沒有")
                    elif sec == "本變更新增" and (in_base or not in_rev):
                        probs.append(f"`{name}.{meth}()` 標為新增，但{'基準版已有' if in_base else '基準版與本版都沒有'}")
                    elif sec == "本變更修改":
                        if not (in_base and in_rev):
                            probs.append(f"`{name}.{meth}()` 標為修改，但兩版不是都有")
                        elif repo.method_body(base, name, meth) == repo.method_body(rev, name, meth):
                            probs.append(f"`{name}.{meth}()` 標為修改，但內容沒變")
                    elif sec == "本變更刪除" and (not in_base or in_rev):
                        probs.append(f"`{name}.{meth}()` 標為刪除，但對不上")
        add(12, "方法的新增、修改標記對得上基準版", "實作後", "阻擋", probs, f"{n} 個方法")

    # 13 刪除標記
    if skipped(13):
        add(13, "刪除標記對得上基準版", "實作後", "阻擋", None, skipped(13))
    else:
        removed = [(d.name, m.group(1)) for d in diagrams for m in re.finditer(r'(\w+)[^\n]*<<removed>>', d.text)]
        probs = [f"{dn}：`{name}`" for dn, name in removed
                 if not repo.class_file(base, name) or repo.class_file(rev, name)]
        add(13, "刪除標記對得上基準版", "實作後", "阻擋", probs, f"{len(removed)} 個刪除標記",
            None if removed else "沒有刪除標記")

    # 14 程式錨點
    if skipped(14):
        add(14, "程式錨點在程式碼裡存在", "實作後", "阻擋", None, skipped(14))
    else:
        probs, n = [], 0
        for row in scope_rows:
            for anchor in re.findall(r'`([^`]+)`', row[2] if len(row) > 2 else ""):
                n += 1
                cls, _, meth = anchor.partition("::")
                if not repo.class_file(rev, cls):
                    probs.append(f"`{anchor}`：類別找不到")
                elif meth and not repo.has_method(rev, cls, meth):
                    probs.append(f"`{anchor}`：方法找不到")
        add(14, "程式錨點在程式碼裡存在", "實作後", "阻擋", probs, f"{n} 個錨點", None if n else "範圍清單沒有程式錨點")

    # 15 圖內補充區塊的識別字（不碰語法：在程式碼裡找同樣的字串）
    if skipped(15):
        add(15, "圖內區塊寫到的方法、欄位、錯誤碼在程式碼裡存在", "實作後", "阻擋", None, skipped(15))
    else:
        ignore = set(cfg.get("ignore_identifiers", [])) | (getattr(ad, "BUILTINS", set()) if ad else set())
        code_re = cfg.get("error_code_pattern")
        probs, n = [], 0
        for d in diagrams:
            for block in d.blocks():
                idents = set(re.findall(A_L + r'([A-Za-z_][A-Za-z0-9_]*)\(', block))
                idents |= set(re.findall(r'"([a-z]+(?:_[a-z0-9]+)+)"\s*:', block))
                idents |= set(re.findall(A_L + r'([a-z]+_[a-z0-9_]+)' + A_R, block))
                if code_re:
                    idents |= set(re.findall(code_re, block))
                for ident in sorted(idents - ignore):
                    n += 1
                    if not repo.grep_fixed(rev, ident):
                        probs.append(f"{d.name}：`{ident}`")
        add(15, "圖內區塊寫到的方法、欄位、錯誤碼在程式碼裡存在", "實作後", "阻擋", probs, f"{n} 個識別字",
            None if n else "圖內區塊沒有要核對的識別字")

    # 16 保證條件的測試
    g_tables = [t for t in tables_with(md_body, "編號") if len(t[0]) >= 3 and t[0][2] == "測試"]
    if skipped(16):
        add(16, "保證條件對應的測試存在", "實作後", "阻擋", None, skipped(16))
    else:
        probs, notes, n = [], [], 0
        for t in g_tables:
            for row in t[1]:
                n += 1
                cell = row[2]
                if cell.startswith("無法自動測試"):
                    if "替代驗證" in cell:
                        notes.append(f"{row[0]} 標「無法自動測試」並寫了替代驗證：實作後由人工確認已做")
                    else:
                        probs.append(f"{row[0]}：標「無法自動測試」但沒寫替代驗證")
                    continue
                tests = re.findall(r'`(\w+)::(\w+)`', cell)
                if not tests:
                    probs.append(f"{row[0]}：沒有對應的測試")
                    continue
                for tc, tm in tests:
                    f = repo.class_file(rev, tc, "test")
                    if not f or not ad.has_method(repo.show(rev, f), tm):
                        probs.append(f"{row[0]}：`{tc}::{tm}` 找不到")
        add(16, "保證條件對應的測試存在", "實作後", "阻擋", probs,
            f"{n} 條保證條件" + ("；" + "；".join(notes) if notes else ""), None if n else "沒有保證條件")

    # 17 所有假設都已查證（「待查證」是假設另外的標示，不是狀態）
    # 撰寫時假設還沒查證是正常的：只擋「圖上的編號不在假設表」，待查證的只列數量
    probs, a_ids, pending = [], set(), []
    for t in tables_with(md_body, "編號"):
        for row in t[1]:
            if re.fullmatch(r'A-?\d+', row[0]):
                a_ids.add(row[0])
                if not row[-1].startswith("已查證"):
                    pending.append(f"{row[0]}：{row[-1]}")
    for d in diagrams:
        for a in re.findall(r'<<假設>>\s*(A-?\d+)', d.text):
            if a not in a_ids:
                probs.append(f"{d.name}：{a} 不在假設表")
    if repo:
        add(17, "所有假設都已查證", "實作後", "阻擋", probs + pending, f"{len(a_ids)} 個假設", None if a_ids else "沒有假設")
    elif probs:
        add(17, "所有假設都已查證", "實作後", "阻擋", probs, "設計時核對圖上的假設編號")
    else:
        add(17, "所有假設都已查證", "實作後", "阻擋", None,
            f"設計時：圖上的假設編號都在假設表（通過）。查證：未執行，{len(pending)} 個待查證，跑實作檢核項前要查完"
            if pending else f"設計時：圖上的假設編號都在假設表（通過）。查證：{len(a_ids)} 個都已查證，實作後再跑一次")

    # 18 程式碼新增的類別、資料表都在範圍清單上
    if skipped(18):
        add(18, "程式碼裡新增的類別和資料表，都在範圍清單上（例外類別除外）", "實作後", "可宣告", None, skipped(18))
    else:
        scope_names = set(scope_items)
        for row in scope_rows:
            scope_names |= {a.partition("::")[0] for a in re.findall(r'`([^`]+)`', row[2] if len(row) > 2 else "")}
        diff = repo.run("diff", "--name-status", "--no-renames", base, rev, "--", *cfg["change_paths"])
        probs, n, skipped_exc = [], 0, 0
        for line in diff.splitlines():
            status, path = line.split("\t", 1)
            if status != "A":
                continue
            src = repo.show(rev, path)
            if any(path.startswith(p.rstrip("/") + "/") for p in cfg["migration_paths"]):
                for t in ad.created_tables(src):
                    n += 1
                    if t not in scope_names and not is_declared(t):
                        probs.append(f"資料表 `{t}`")
                continue
            decl = ad.declared_type(src)
            if not decl:
                continue
            name, par = decl
            if ad.is_exception(path, name, par):
                skipped_exc += 1
                continue
            n += 1
            if name not in scope_names and not is_declared(name, f"{name}.*"):
                probs.append(f"類別 `{name}`（{path}）")
        add(18, "程式碼裡新增的類別和資料表，都在範圍清單上（例外類別除外）", "實作後", "可宣告", probs,
            f"{n} 項；略過例外類別 {skipped_exc} 個")

    # 19 新增類別中被其他類別呼叫的方法，都畫在圖上
    if skipped(19):
        add(19, "新增類別中被其他類別呼叫的方法，都畫在圖上", "實作後", "可宣告", None, skipped(19))
    else:
        depth = int(cfg.get("module_depth", 3))
        probs, n = [], 0
        for name, info in sorted(cls_info.items()):
            if "new" not in info["stereos"]:
                continue
            f = repo.class_file(rev, name)
            if not f:
                continue
            on_diagram = methods_of(name)
            for sub, pars in parent.items():  # 子類別覆寫父類別的擴充方法：父類別列了就算
                if name in pars:
                    on_diagram |= methods_of(sub)
            names = [name] + sorted(parent.get(name, ()))
            module = "/".join(f.split("/")[:depth])
            for static, meth in ad.public_methods(repo.show(rev, f)):
                if static:  # 靜態方法：只認 `類別::方法(`
                    callers = repo.grep_files(rev, ad.static_call_pattern(name, meth), cfg["source_paths"])
                else:  # 實例方法：認 `->方法(`，而且那個檔案提到這個類別（或父類別），或在同一個模組目錄
                    callers = [c for c in repo.grep_files(rev, ad.instance_call_pattern(meth), cfg["source_paths"])
                               if c.startswith(module + "/")
                               or re.search(rf"\b({'|'.join(names)})\b", repo.show(rev, c))]
                callers = [c for c in callers if c != f]
                if not callers:
                    continue
                n += 1
                if meth not in on_diagram and not is_declared(meth, f"{name}.{meth}", f"{name}.*"):
                    probs.append(f"`{name}.{meth}()`（呼叫者 {len(callers)} 個檔案，例如 `{callers[0].rsplit('/', 1)[-1]}`）")
        add(19, "新增類別中被其他類別呼叫的方法，都畫在圖上", "實作後", "可宣告", probs, f"{n} 個被呼叫的方法",
            None if n else "新增類別的方法沒有被其他類別呼叫")

    # 20 概觀圖的元素上限
    probs, summary = [], []
    for d in overview:
        c = d.counts()
        summary.append(f"{d.label} " + "、".join(f"{k} {v}" for k, v in c.items()))
        over = [f"{k} {c[k]} > {lim}" for k, lim in LIMITS[d.type].items() if c.get(k, 0) > lim]
        if over:
            probs.append(f"{d.name}：" + "、".join(over) + "（只能拆，不能刪）")
    add(20, "概觀圖的元素數量在上限內", "設計", "阻擋", probs, f"{len(overview)} 張概觀圖")

    # 21 類別圖用程式裡的名稱，每個元素寫出職責（references/diagrams.md 第 4 節）
    probs, n, resp_of = [], 0, {}
    class_diagrams = [d for d in diagrams if d.type == "class"]
    if not any(d.overview for d in class_diagrams):
        probs.append("沒有概觀類別圖：類別圖一律要畫；程式以模組、函式為主時，照 diagrams.md 4.3 翻譯成類別圖")
    for d in class_diagrams:
        outline = d.class_outline()
        for q in outline["quoted"]:
            probs.append(f"{d.name}：`{q}` 用引號寫類別名稱；直接寫程式裡的名稱，不加引號和別名")
        for kind in outline["non_class"]:
            probs.append(f"{d.name}：用了 `{kind}`；類別圖只用 class、interface、enum、package")
        for name in outline["undeclared"]:
            probs.append(f"{d.name}：`{name}` 只出現在連線或 extends，沒有宣告，圖上會是沒有職責的空方塊")
        for name, c in d.classes().items():
            n += 1
            if CJK.search(name):
                probs.append(f"{d.name}：`{name}` 不是程式裡的名稱；名稱用程式裡的名稱，說明寫在「職責：」那一行")
            if not c["resp"]:
                probs.append(f"{d.name}：`{name}` 沒有寫職責（大括號裡第一行寫「職責：…」）")
            else:
                resp_of.setdefault(name, {}).setdefault(c["resp"], []).append(d.label)
        for label, _ in outline["packages"]:
            n += 1
            parts = label.split("\\n")
            shown = " ".join(parts)
            if CJK.search(parts[0]):
                probs.append(f"{d.name}：package「{shown}」第一行不是程式裡的名稱（目錄、namespace，或組裡各模組的名稱）")
            if len(parts) < 2:
                probs.append(f"{d.name}：package「{shown}」沒有寫職責（第二行起寫職責；別張圖的模組寫「見 O-xx」）")
    for name, texts in sorted(resp_of.items()):
        if len(texts) > 1:
            probs.append(f"`{name}` 在各圖的職責寫法不一樣：" + "；".join(f"{'、'.join(v)}「{t}」" for t, v in texts.items()))
    add(21, "類別圖用程式裡的名稱，每個元素寫出職責", "設計", "阻擋", probs,
        f"{len(class_diagrams)} 張類別圖、{n} 個元素")

    # 22 細節判斷表（references/design-points.md 1.4）
    probs, covered = [], set()
    judge = [t for t in md_tables(md_body) if len(t[0]) >= 3 and t[0][:2] == ["項目", "結論"]]
    if not judge:
        probs.append("找不到細節判斷表（表頭「項目｜結論｜依據」，放在第 5 節開頭）")
    ov_raw = "\n".join(d.text for d in overview)
    for row in (judge[0][1] if judge else []):
        row = row + [""] * (3 - len(row))
        items = [x.strip().strip("`") for x in row[0].split("、") if x.strip()]
        covered |= set(items)
        where = "、".join(items)
        parts = [p.strip() for p in re.split(r"[；;]", row[1]) if p.strip()]
        if not parts:
            probs.append(f"「{where}」沒有結論")
        for part in parts:
            dm = re.fullmatch(r"D(\d+)", part)
            nm = re.fullmatch(r"標名稱[：:]\s*(.+)", part)
            if dm:
                if not re.search(rf"^###\s+D{dm.group(1)}(?!\d)", md_body, re.M):
                    probs.append(f"「{where}」的結論 {part}，文件裡沒有這個設計重點")
                elif not re.search(r"照慣例會錯|概觀推不出", row[2]):
                    probs.append(f"「{where}」的依據沒寫「照慣例會錯：…」或「概觀推不出：…」")
            elif part == "概觀推得出":
                if not re.search(r"O-\d+", row[2]):
                    probs.append(f"「{where}」判成概觀推得出，依據要寫看哪張概觀圖（O-xx）")
            elif nm:
                name = nm.group(1).strip().strip("`")
                if not re.search(r"<<\s*" + re.escape(name) + r"\s*(?:[：:]|>>)", ov_raw):
                    probs.append(f"「{where}」標名稱 {name}，但概觀圖上沒有 `<<{name}：角色>>` 的標記")
            else:
                probs.append(f"「{where}」的結論「{part}」不是 Dn、概觀推得出、標名稱：<名稱> 其中一種")
    need = []
    for row in scope_rows:
        if row[0] in ("處理元件", "feature"):
            need += [x.strip() for x in row[1].split("、") if x.strip()]
    for item in need:
        if item not in covered:
            probs.append(f"`{item}` 不在細節判斷表上")
    add(22, "每個處理元件、每個功能編號，在細節判斷表上都有結論", "設計", "阻擋", probs,
        f"{len(judge[0][1]) if judge else 0} 列、{len(need)} 個要判斷的項目")

    # 只有全部檢查都跑過，「沒用到的宣告」才有意義
    unused = sorted(declared - used_decl) if repo and ad else []
    return results, summary, used_decl, declared, unused


def render(results, summary, used_decl, declared, unused, header):
    lines = [header, ""]
    na = [r for r in results if r[6]]
    ran = [r for r in results if r[4] is not None and not r[6]]
    failed = [r for r in ran if r[4]]
    manual = [r for r in results if r[4] is None and r[5].startswith("人工核對")]
    not_run = [r for r in results if r[4] is None and not r[5].startswith("人工核對")]
    summary_line = f"**執行 {len(ran)} 項，{len(ran) - len(failed)} 項通過，{len(failed)} 項不通過"
    if manual:
        summary_line += f"；{len(manual)} 項要人工核對"
    if na:
        summary_line += f"；{len(na)} 項不適用"
    if not_run:
        summary_line += f"；{len(not_run)} 項實作後才跑"
    summary_line += f"。** 用了 {len(used_decl)} 個刻意省略宣告（共 {len(declared)} 個）。"
    lines += [summary_line, "", "| # | 檢查 | 時機 | 類型 | 結果 |", "|---|---|---|---|---|"]
    for no, title, when, kind, probs, note, why_na in results:
        if why_na:
            res = f"不適用：{why_na}"
        elif probs is None:
            res = note
        else:
            res = "通過" if not probs else f"**不通過 {len(probs)} 項**"
            if note:
                res += f"（{note}）"
        lines.append(f"| {no} | {title} | {when} | {kind} | {res} |")
    for no, title, when, kind, probs, note, _ in results:
        if probs:
            lines += ["", f"**第 {no} 項不通過的內容**", ""] + [f"- {p}" for p in probs]
    if unused:
        lines += ["", "**沒用到的宣告**（可能是多寫的，或省略的項目已經補畫）：" + "、".join(f"`{u}`" for u in unused)]
    lines += ["", "**各概觀圖的元素數量**（第 20 項）：" + "；".join(summary)]
    return "\n".join(lines) + "\n", bool(failed)


def main():
    ap = argparse.ArgumentParser(description="Implement Tech Spec Doc 的自動檢查")
    ap.add_argument("doc", help="文件目錄（裡面有 index.md、diagrams/、out/）")
    ap.add_argument("--repo", help="程式 repo；不給就只跑設計時的檢查")
    ap.add_argument("--rev", default="HEAD", help="要檢查的版本，預設 HEAD")
    ap.add_argument("--target", help="目標分支；基準版＝它和 --rev 的分岔點")
    ap.add_argument("--base", help="直接指定基準版（例如已經合併的變更）")
    ap.add_argument("--config", help="檢查設定，預設 <文件目錄>/check.json")
    ap.add_argument("--write", action="store_true", help="把結果寫進 index.md 的標記之間")
    args = ap.parse_args()

    try:
        doc = Path(args.doc).resolve()
        if not (doc / "index.md").exists():
            raise UsageError(f"{doc} 裡沒有 index.md")
        cfg_path = Path(args.config) if args.config else doc / "check.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}

        repo, rev, base, lang_note = None, args.rev, None, ""
        today = datetime.date.today().isoformat()
        if args.repo:
            probe = Repo(args.repo, None, cfg)
            if not probe.rev_ok(rev):
                raise UsageError(f"{args.repo} 裡找不到版本 {rev}")
            lang = cfg.get("lang", "auto")
            if lang == "auto":
                lang = next((a for a in available_adapters()
                             if load_adapter(a).detect(lambda p: probe.exists(rev, p))), "none")
            ad = load_adapter(lang) if lang != "none" else None
            if lang != "none" and not ad:
                raise UsageError(f"沒有 {lang} 的語言轉接層；現有：{'、'.join(available_adapters())}；或在 check.json 設 \"lang\": \"none\"")
            defaults = getattr(ad, "DEFAULTS", {}) if ad else {}
            for key in ("source_paths", "test_paths", "migration_paths"):
                cfg.setdefault(key, defaults.get(key, ["."] if key == "source_paths" else []))
            cfg.setdefault("change_paths", cfg["source_paths"] + cfg["migration_paths"])
            repo = Repo(args.repo, ad, cfg)
            base, base_note = resolve_base(repo, rev, args.target, args.base)
            if repo.short(base) == repo.short(rev):
                print(f"警告：基準版和 {rev} 是同一個 commit（變更可能已經合併）。請用 --base 指定合併前的版本。",
                      file=sys.stderr)
            lang_note = "沒有這個語言的轉接層，由 agent 照清單核對"
            header = (f"檢查日期 {today}。版本 `{rev}`（`{repo.short(rev)}`），基準版 `{repo.short(base)}`（{base_note}）。"
                      f"語言轉接層：{ad.NAME if ad else '無，第 10 到 14、16、18、19 項要人工核對'}。")
        else:
            header = f"檢查日期 {today}。只檢查文件（沒有指定程式 repo）。"

        results, summary, used, declared, unused = run_checks(doc, repo, rev, base, cfg, lang_note)
    except UsageError as e:
        print(f"錯誤：{e}", file=sys.stderr)
        return 2

    text, failed = render(results, summary, used, declared, unused, header)
    print(text, end="")
    if args.write:
        md_path = doc / "index.md"
        md = md_path.read_text(encoding="utf-8")
        if MARK_START not in md or MARK_END not in md:
            print(f"錯誤：index.md 裡沒有 {MARK_START} 和 {MARK_END}，結果沒有寫入", file=sys.stderr)
            return 2
        head, rest = md.split(MARK_START, 1)
        _, tail = rest.split(MARK_END, 1)
        note = "<!-- 這一段由 scripts/check.py 產生，不要手改 -->\n"
        md_path.write_text(f"{head}{MARK_START}\n{note}\n{text}\n{MARK_END}{tail}", encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
