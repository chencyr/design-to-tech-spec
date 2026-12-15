#!/usr/bin/env python3
"""Implement Tech Spec Doc 的自動檢查（25 項，見 references/checks.md）。

用法：
  撰寫時（只看文件）：
    python3 scripts/check.py <文件目錄>
  實作途中或完成後（對照程式碼）：
    python3 scripts/check.py <文件目錄> --repo <程式 repo> [--rev HEAD] [--target <目標分支> | --base <基準版>]

<文件目錄> 裡要有 index.md、diagrams/*.puml，以及 build.py 產生的 out/*.svg。

選項：
  --config <檔案>     檢查設定，預設讀 <文件目錄>/check.json（沒有這個檔也可以）
  --write             把結果寫進 index.md 的 <!-- check-results:start --> 和 <!-- check-results:end --> 之間
  --show-deps <檔案>  不跑檢查，只印出這個檔案（--rev 的版本）依賴了誰、各對到哪個模組；可以重複給，要搭配 --repo。
                      用來確認語言轉接層抓得對不對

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

# 需要語言轉接層的項目，以及各自用到的函式。轉接層可以只實作一部分：缺函式的項目改成人工核對
REQUIRES = {
    10: ("class_grep_pattern", "has_method"),
    11: ("class_grep_pattern",),
    12: ("class_grep_pattern", "has_method", "method_body"),
    13: ("class_grep_pattern",),
    14: ("class_grep_pattern", "has_method"),
    16: ("class_grep_pattern", "has_method"),
    18: ("declared_type", "is_exception", "created_tables"),
    19: ("class_grep_pattern", "public_methods", "static_call_pattern", "instance_call_pattern"),
    25: ("is_source", "dependencies"),
}
IMPL_CHECKS = set(REQUIRES)
REPO_CHECKS = IMPL_CHECKS | {15}  # 需要程式 repo

# 第 23 項：架構需求的六個維度（references/architecture.md 第 2 節），以及落點可以寫的節名
DIMENSIONS = ("持久化", "非同步與事件", "外部整合", "規模", "安全與資料敏感度", "多處寫入一致性")
LANDING_SECTIONS = ("範圍清單", "非功能需求", "依賴的既有機制", "上線與遷移", "模組與依賴", "方案選擇")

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
        m = re.match(r'(o-\d+|d\d+-\d+|p-\d+)-([a-z]+)', self.name)
        if not m or m.group(2) not in TYPE_OF:
            raise UsageError(f"圖的檔名不符規則：{path.name}（應為 o-01-robustness.puml、d2-1-frame.puml、p-01-robustness.puml 這類）")
        self.overview = self.name.startswith("o-")
        # P 圖：方案比較時每個方案一張粗版穩健圖。不是概觀圖也不是細節圖，只適用第 1、8、17 項
        self.proposal = self.name.startswith("p-")
        if self.proposal and m.group(2) != "robustness":
            raise UsageError(f"{path.name}：P 圖只能是粗版穩健圖（p-01-robustness.puml）")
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

    def code_lines(self):
        """多行註記、圖例以外的行（去掉頭尾空白）：註記裡的程式片段不能被當成類別宣告。"""
        out, skip = [], None
        for line in self.text.splitlines():
            s = line.strip()
            if skip:
                if re.match(skip, s):
                    skip = None
                continue
            if re.match(r'note\b', s) and ":" not in s and not re.match(r'note\s+"', s):
                skip = r'end\s*note$'
                continue
            if re.match(r'legend\b', s):
                skip = r'end\s*legend$'
                continue
            out.append(s)
        return out

    def classes(self):
        """類別圖：name → {stereos, sections: {段落: [方法]}, resp: 職責（沒寫是空字串）}。"""
        out = {}
        cur, section = None, "（無分段）"
        for s in self.code_lines():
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

    def class_modules(self):
        """類別圖的模組歸屬（第 24 項）。回傳：
        owner：類別 → 所在最內層 package 標籤的第一行（模組名稱）；不在 package 裡、在 <<ext>> package 裡，
               或 package 第一行列了好幾個模組、而類別名稱不是其中之一的，是 None。
        aliases：package 的別名與標籤 → 第一行，給 package 之間的連線用。
        packages：[(第一行, 是否 <<ext>>)]。"""
        owner, aliases, packages, stack, body = {}, {}, [], [], False
        for s in self.code_lines():
            if body:
                body = s != "}"
                continue
            pm = re.match(r'package\s+(?:"([^"]*)"|([^\s"{<]+))(?:\s+as\s+(\w+))?([^{]*)(\{)?\s*$', s)
            if pm:
                label = pm.group(1) if pm.group(1) is not None else pm.group(2)
                first = label.split("\\n")[0].replace("\\\\", "\\").strip()
                ext = "<<ext>>" in (pm.group(4) or "")
                packages.append((first, ext))
                aliases[label] = first
                if pm.group(3):
                    aliases[pm.group(3)] = first
                if pm.group(5):
                    stack.append(None if ext else first)
                continue
            m = CLASS_DECL.match(s)
            if m:
                pkg = next((x for x in reversed(stack) if x != "{"), None)
                names = [x.strip() for x in pkg.split("、")] if pkg else []
                owner[m.group(2)] = (pkg if len(names) == 1 else m.group(2) if m.group(2) in names else None)
                body = bool(m.group(5))
                continue
            if s == "}":
                if stack:
                    stack.pop()
            elif s.endswith("{"):  # together { … } 這類區塊
                stack.append("{")
        return owner, aliases, packages

    def class_deps(self):
        """類別圖上的依賴：[(來源, 目標, 依據)]。
        連線看箭頭：A --> B、A ..> B、A <-- B、組合 A *-- B 都算；兩端都沒有箭頭的 A -- B 不算。
        繼承：<|--、<|..、宣告裡的 extends、implements，子依賴父。
        型別：類別本體裡 `名稱: 型別`、`): 型別` 的型別（呼叫端只留下宣告過的類別）。"""
        deps, cur = [], None
        for s in self.code_lines():
            if cur:
                if s == "}":
                    cur = None
                elif not re.match(r'職責[：:]', s):
                    for typ in re.findall(r'(?<![：])\:\s*([^,()]+)', s):
                        deps += [(cur, t, "型別") for t in re.findall(r'[A-Za-z_][\w.]*', typ)]
                continue
            m = CLASS_DECL.match(s)
            if m:
                for par in re.findall(r'\b(?:extends|implements)\s+([\w.]+(?:\s*,\s*[\w.]+)*)', m.group(4) or ""):
                    deps += [(m.group(2), x.strip(), "繼承") for x in par.split(",")]
                cur = m.group(2) if m.group(5) else None
                continue
            lm = re.match(r'([\w.]+)\s+(?:"[^"]*"\s+)?(' + ARROW + r')\s+(?:"[^"]*"\s+)?([\w.]+)', s)
            if not lm or "hidden" in lm.group(2):
                continue
            a, arrow, b = lm.group(1), lm.group(2), lm.group(3)
            left = re.match(r'[<*o#x}+^|]*', arrow).group()
            right = re.search(r'[>*o#x{+^|]*$', arrow).group()
            if right.endswith(">") or right in ("*", "o"):
                deps.append((a, b, "繼承" if right == "|>" else "連線"))
            if left.startswith("<") or left in ("*", "o"):
                deps.append((b, a, "繼承" if left == "<|" else "連線"))
        return deps

    def er_tables(self):
        return set(re.findall(r'^\s*entity\s+"(\w+)"', self.text, re.M)) if self.type == "er" else set()

    def er_changed(self):
        """ER 圖上標 <<new>> 或 <<changed>> 的表（第 23 項）。"""
        if self.type != "er":
            return set()
        return set(re.findall(r'^\s*entity\s+"(\w+)"[^\n{]*<<(?:new|changed)>>', self.text, re.M))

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


def read_md(doc):
    """index.md 本文：拿掉 check.py 寫入的結果區段，避免讀到上一次的結果。"""
    md = (doc / "index.md").read_text(encoding="utf-8")
    return md.split(MARK_START)[0] + (md.split(MARK_END, 1)[1] if MARK_END in md else "")


def norm(text):
    """第 24、25 項比對程式位置用：連續的反斜線、/、.、: 換成 /，去掉頭尾的 /。大小寫不動。"""
    return re.sub(r"[\\/.:]+", "/", text).strip("/")


def module_table(md):
    """模組與依賴表（references/architecture.md 第 4 節）。
    回傳 (模組, 問題)。模組：名稱 → {locs: 程式位置, norm: 正規化後的程式位置, allowed: 可以依賴}；找不到表時是 None。"""
    found = [t for t in md_tables(md) if len(t[0]) >= 3 and t[0][0] == "模組" and t[0][1] == "程式位置"
             and t[0][-1] == "可以依賴"]
    if not found:
        return None, ["找不到模組與依賴表（表頭「模組｜程式位置｜職責｜可以依賴」，放在第 2 節最後）"]
    header, rows = found[0]
    mods, probs = {}, []
    for row in rows:
        row = row + [""] * (len(header) - len(row))
        name, cell = row[0].strip().strip("`"), row[-1].strip()
        if not name:
            probs.append("模組與依賴表有一列沒有模組名稱")
            continue
        if name in mods:
            probs.append(f"模組 `{name}` 寫了兩列")
        locs = re.findall(r"`([^`]+)`", row[1])
        if not locs:
            probs.append(f"`{name}` 沒有程式位置（反引號包住，用「、」分隔）")
        if not cell:
            probs.append(f"`{name}` 的「可以依賴」是空的；不依賴其他模組寫「無」")
        allowed = set() if cell in ("", "無") else {x.strip().strip("`") for x in cell.split("、") if x.strip()}
        mods[name] = {"locs": locs, "norm": [norm(x) for x in locs], "allowed": allowed - {name}}
    if not mods:
        probs.append("模組與依賴表沒有任何一列")
    for name, m in mods.items():
        for a in sorted(m["allowed"] - set(mods)):
            probs.append(f"`{name}` 可以依賴的 `{a}` 不在模組表上")
    return mods, probs


def module_of(text, mods):
    """路徑或完整名稱屬於哪個模組：對所有程式位置做前綴比對，前綴之後要是 / 或結尾；對到好幾個取最長的。"""
    target, best = norm(text), (0, None)
    for name, m in mods.items():
        for loc in m["norm"]:
            if loc and (target == loc or target.startswith(loc + "/")) and len(loc) > best[0]:
                best = (len(loc), name)
    return best[1]


def cycles(nodes, edges):
    """有向圖裡大小超過 1 的強連通元件：[[節點…]]。"""
    reach = {}
    for n in nodes:
        seen, stack = set(), [n]
        while stack:
            for y in edges.get(stack.pop(), ()):
                if y not in seen:
                    seen.add(y)
                    stack.append(y)
        reach[n] = seen
    comps, done = [], set()
    for n in sorted(nodes):
        if n in done:
            continue
        comp = sorted({n} | {m for m in reach[n] if n in reach.get(m, set())})
        done |= set(comp)
        if len(comp) > 1:
            comps.append(comp)
    return comps


def num_ranges(nums):
    """[10, 11, 12, 13, 14, 16] → 「10 到 14、16」。"""
    out, nums = [], sorted(nums)
    i = 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(f"{nums[i]} 到 {nums[j]}" if j - i >= 2 else "、".join(str(x) for x in nums[i:j + 1]))
        i = j + 1
    return "、".join(out)


def missing_funcs(ad, no):
    return [f for f in REQUIRES[no] if not callable(getattr(ad, f, None))] if ad else list(REQUIRES[no])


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


BUILTIN_ADAPTERS = SCRIPTS / "adapters"


def adapter_dirs(cfg, doc):
    """找語言轉接層的目錄：先 check.json 的 adapters_dir（專案自己的），再 skill 內建的。"""
    dirs = []
    if cfg.get("adapters_dir"):
        p = Path(cfg["adapters_dir"]).expanduser()
        p = p if p.is_absolute() else doc / p
        if not p.is_dir():
            raise UsageError(f"check.json 的 adapters_dir 不是目錄：{p}")
        dirs.append(p.resolve())
    dirs.append(BUILTIN_ADAPTERS)
    return dirs


def load_adapter(lang, dirs):
    sys.dont_write_bytecode = True  # 不在 skill 或專案目錄留下 __pycache__
    for d in dirs:
        path = d / f"{lang}.py"
        if not path.exists():
            continue
        spec = importlib.util.spec_from_file_location(f"adapter_{lang}_{len(str(d))}", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        missing = [x for x in ("NAME", "detect") if not hasattr(mod, x)]
        if missing:
            raise UsageError(f"轉接層 {path} 缺少 {'、'.join(missing)}（這兩個是必要的）")
        mod.PATH = path
        return mod
    return None


def available_adapters(dirs):
    out = []
    for d in dirs:
        out += [p.stem for p in sorted(d.glob("*.py")) if not p.stem.startswith("_") and p.stem not in out]
    return out


def show_deps(repo, rev, paths, mods):
    """--show-deps：每個檔案依賴了誰、各對到哪個模組、有沒有違規。只讀，不跑檢查。"""
    lines = []
    for path in paths:
        path = path.strip("/")
        if not repo.exists(rev, path):
            raise UsageError(f"{rev} 裡沒有 {path}")
        own = module_of(path, mods)
        lines.append(f"{path}（{rev}）：" + (f"屬於 {own}" if own else "不屬於模組表上的任何模組，第 25 項會略過這個檔案"))
        deps = repo.ad.dependencies(repo.show(rev, path), path)
        if not deps:
            lines.append("  （轉接層沒有找到任何依賴）")
        for dep in deps:
            mod = module_of(dep, mods)
            if not mod:
                verdict = "不在模組表（第 25 項略過）"
            elif not own or mod == own:
                verdict = mod + ("（同一個模組）" if mod == own else "")
            elif mod in mods[own]["allowed"]:
                verdict = f"{mod}：允許"
            else:
                verdict = f"{mod}：違規，模組表沒有允許 {own} 依賴 {mod}"
            lines.append(f"  {dep} → {verdict}")
    return "\n".join(lines) + "\n"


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
    md_body = read_md(doc)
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
        if no in IMPL_CHECKS:
            if not ad:
                return f"人工核對：{lang_note}"
            missing = missing_funcs(ad, no)
            if missing:
                return "人工核對：轉接層沒有 " + "、".join(f"`{f}`" for f in missing)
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
        if d.type != "robustness" or d.proposal:  # 落選方案的資料表不必出現在 ER 圖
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
        if d.overview or d.proposal:
            continue
        names = [e["lines"][0] for e in d.elements().values()]
        if d.type == "class":
            names += list(d.classes().keys())
        for nm in names:
            n += 1
            if nm not in ov_text:
                probs.append(f"{d.name}：「{nm}」")
    add(6, "細節圖的元素，在概觀圖上找得到", "設計", "阻擋", probs, f"{n} 個元素",
        None if n else ("細節圖沒有可比對的元素" if any(not d.overview and not d.proposal for d in diagrams)
                       else "還沒有細節圖"))

    # 7 同一個 alias 在各圖標籤第一行一致
    seen, probs = {}, []
    for d in diagrams:
        if d.proposal:  # 同一個別名在落選方案裡可以是別的名字
            continue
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
        removed = [(d.name, m.group(1)) for d in diagrams if not d.proposal
                   for m in re.finditer(r'(\w+)[^\n]*<<removed>>', d.text)]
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
            if d.proposal:
                continue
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

    # 23 架構需求（references/architecture.md 第 2 節）：只寫觸發了的維度；一維都沒觸發時寫一行「無架構影響」
    probs, seen_dims = [], []
    arch = tables_with(md_body, "維度")
    none_line = re.search(r"^\s*(?:[-*]\s*)?無架構影響[：:]", md_body, re.M)
    ids = {row[0] for t in tables_with(md_body, "編號") for row in t[1]}
    if arch and none_line:
        probs.append("1.3 同時有架構需求表和「無架構影響」那一行，只留一種")
    elif not arch and not none_line:
        probs.append("找不到架構需求（1.3：第一欄表頭是「維度」的表；一維都沒觸發時寫一行「無架構影響：…」）")
    if arch and not arch[0][1]:
        probs.append("架構需求表沒有任何一列；一維都沒觸發時，不放表格，改寫一行「無架構影響：…」")
    for row in (arch[0][1] if arch else []):
        row = row + [""] * (4 - len(row))
        dim = row[0].strip()
        if dim not in DIMENSIONS:
            probs.append(f"「{dim}」不是六個維度之一；第一欄照原字寫：{'、'.join(DIMENSIONS)}")
            continue
        if dim in seen_dims:
            probs.append(f"「{dim}」寫了兩列")
        seen_dims.append(dim)
        for col, val in zip(("推論", "證據", "落點"), row[1:4]):
            if not val.strip():
                probs.append(f"「{dim}」的{col}是空的")
        land = row[3]
        d_refs = re.findall(A_L + r"D(\d+)(?![\d-])", land)
        q_refs = re.findall(A_L + r"(Q-?\d+)", land)
        a_refs = re.findall(A_L + r"(A-?\d+)", land)
        if land.strip() and not (d_refs or q_refs or a_refs or any(x in land for x in LANDING_SECTIONS)):
            probs.append(f"「{dim}」的落點認不出來：寫 Dn、Q-nn、A-nn，或節名（{'、'.join(LANDING_SECTIONS)}）")
        for dn in d_refs:
            if not re.search(rf"^###\s+D{dn}(?!\d)", md_body, re.M):
                probs.append(f"「{dim}」的落點 D{dn}，文件裡沒有這個設計重點")
        for ref in q_refs + a_refs:
            if ref not in ids:
                probs.append(f"「{dim}」的落點 {ref}，不在未決表或假設表")
        if row[2].strip().startswith("無") and not a_refs:
            probs.append(f"「{dim}」的證據寫「無」，落點要掛一個 A-nn（推測要查證）")
    er_changed = sorted(set().union(*[d.er_changed() for d in overview]))
    if er_changed and "持久化" not in seen_dims:
        probs.append(f"ER 概觀圖有新增或修改的表（{'、'.join(er_changed)}），架構需求卻沒有持久化這一列")
    add(23, "架構需求：觸發了的維度都有推論、證據與落點", "設計", "阻擋", probs,
        f"{len(seen_dims)} 個維度" if arch else ("無架構影響" if none_line else ""))

    # 24 模組與依賴表、類別圖的跨模組依賴、循環（references/architecture.md 第 4 節）
    mods, probs = module_table(md_body)
    note24 = ""
    if mods is not None:
        owner, conflict = {}, set()
        for d in diagrams:
            if d.type != "class":
                continue
            own, aliases, packages = d.class_modules()
            for first, ext in packages:
                for name in [x.strip() for x in first.split("、")]:
                    if not ext and name not in mods:
                        probs.append(f"{d.label}：package「{name}」不在模組與依賴表上")
            for cls, mod in own.items():
                if mod is None:
                    continue
                if owner.get(cls, mod) != mod and cls not in conflict:
                    conflict.add(cls)
                    probs.append(f"`{cls}` 在不同的圖屬於不同的模組：{owner[cls]}、{mod}")
                owner.setdefault(cls, mod)
            d.module_aliases = aliases
        n_cross, reported = 0, set()
        for d in diagrams:
            if d.type != "class":
                continue
            for src, dst, why in d.class_deps():
                ms = owner.get(src, d.module_aliases.get(src))
                mt = owner.get(dst, d.module_aliases.get(dst))
                if why == "型別" and dst not in cls_info:  # 型別只算圖上宣告過的類別
                    continue
                if not ms or not mt or ms == mt or ms not in mods or mt not in mods:
                    continue
                n_cross += 1
                if mt not in mods[ms]["allowed"] and (d.label, src, dst) not in reported:
                    reported.add((d.label, src, dst))
                    probs.append(f"{d.label}：`{src}`（{ms}）→ `{dst}`（{mt}），模組表沒有允許 {ms} 依賴 {mt}（{why}）")
        edges = {name: set(m["allowed"]) for name, m in mods.items()}
        accepted = []
        for item in sorted(declared):
            a, sep, b = item.partition("->")
            a, b = a.strip(), b.strip()
            if not sep or a not in mods:
                continue  # 不是模組層級的宣告（第 25 項的宣告寫檔案路徑）
            if b not in edges[a]:
                probs.append(f"宣告 `{item}`，但模組表沒有允許 {a} 依賴 {b}")
                continue
            edges[a].discard(b)
            accepted.append((a, b, item))
        for comp in cycles(mods, edges):
            probs.append(f"{'、'.join(comp)} 互相依賴，形成循環：先試著拆（architecture.md 4.2）；拆不掉才對其中一條寫刻意省略宣告")
        full = cycles(mods, {name: set(m["allowed"]) for name, m in mods.items()})
        kept = []
        for a, b, item in accepted:
            if any(a in comp and b in comp for comp in full):
                is_declared(item)
                kept.append(f"{a}->{b}")
        note24 = f"{len(mods)} 個模組、類別圖上 {n_cross} 條跨模組依賴"
        if kept:
            note24 += "；接受的循環（有宣告）：" + "、".join(kept)
    add(24, "模組與依賴表完整，類別圖的跨模組依賴都在允許範圍內，沒有循環", "設計", "阻擋", probs, note24)

    # 25 程式碼裡跨模組的依賴（語言轉接層讀 import）
    t25 = "程式碼裡跨模組的依賴都在允許範圍內"
    if skipped(25):
        add(25, t25, "實作後", "可宣告", None, skipped(25))
    elif mods is None:
        add(25, t25, "實作後", "可宣告", ["找不到模組與依賴表，沒有東西可以比對"])
    else:
        diff = repo.run("diff", "--name-status", "--no-renames", base, rev, "--", *cfg["source_paths"])
        probs, old, n, files = [], [], 0, 0
        for line in diff.splitlines():
            status, path = line.split("\t", 1)
            if status not in ("A", "M") or not ad.is_source(path):
                continue
            src_mod = module_of(path, mods)
            if not src_mod:
                continue
            files += 1
            # 基準版就違規的（同一個檔案、同一個依賴）是既有違規，不擋：舊程式一定有，全擋這項就沒辦法用
            before = set(ad.dependencies(repo.show(base, path), path)) if status == "M" else set()
            for dep in ad.dependencies(repo.show(rev, path), path):
                dst = module_of(dep, mods)
                if not dst or dst == src_mod:
                    continue
                n += 1
                if dst in mods[src_mod]["allowed"]:
                    continue
                where = f"`{path}`（{src_mod}）→ `{dep}`（{dst}）"
                if dep in before:
                    old.append(where)
                elif not is_declared(f"{path}->{dep}"):
                    probs.append(f"{where}：模組表沒有允許 {src_mod} 依賴 {dst}")
        note = f"{files} 個檔案、{n} 條跨模組依賴"
        if old:
            note += f"；基準版就有的違規 {len(old)} 條，不擋，例如 " + "、".join(old[:3])
        add(25, t25, "實作後", "可宣告", probs, note, None if n else "本變更沒有跨模組的依賴")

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
    ap.add_argument("--show-deps", action="append", metavar="檔案",
                    help="不跑檢查，只印出這個檔案依賴了誰、各對到哪個模組（可以重複，要搭配 --repo）")
    args = ap.parse_args()

    try:
        doc = Path(args.doc).resolve()
        if not (doc / "index.md").exists():
            raise UsageError(f"{doc} 裡沒有 index.md")
        cfg_path = Path(args.config) if args.config else doc / "check.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}

        repo, rev, base, lang_note = None, args.rev, None, ""
        today = datetime.date.today().isoformat()
        if args.show_deps and not args.repo:
            raise UsageError("--show-deps 要搭配 --repo")
        if args.repo:
            probe = Repo(args.repo, None, cfg)
            if not probe.rev_ok(rev):
                raise UsageError(f"{args.repo} 裡找不到版本 {rev}")
            dirs = adapter_dirs(cfg, doc)
            lang = cfg.get("lang", "auto")
            if lang == "auto":
                lang = next((a for a in available_adapters(dirs)
                             if load_adapter(a, dirs).detect(lambda p: probe.exists(rev, p))), "none")
            ad = load_adapter(lang, dirs) if lang != "none" else None
            if lang != "none" and not ad:
                raise UsageError(f"沒有 {lang} 的語言轉接層；現有：{'、'.join(available_adapters(dirs))}；"
                                 f"或在 check.json 設 \"lang\": \"none\"")
            defaults = getattr(ad, "DEFAULTS", {}) if ad else {}
            for key in ("source_paths", "test_paths", "migration_paths"):
                cfg.setdefault(key, defaults.get(key, ["."] if key == "source_paths" else []))
            cfg.setdefault("change_paths", cfg["source_paths"] + cfg["migration_paths"])
            repo = Repo(args.repo, ad, cfg)
            if args.show_deps:
                if not callable(getattr(ad, "dependencies", None)):
                    raise UsageError("語言轉接層沒有 dependencies，不能用 --show-deps")
                mods, mod_probs = module_table(read_md(doc))
                if mods is None:
                    raise UsageError(mod_probs[0])
                print(show_deps(repo, rev, args.show_deps, mods), end="")
                return 0
            base, base_note = resolve_base(repo, rev, args.target, args.base)
            if repo.short(base) == repo.short(rev):
                print(f"警告：基準版和 {rev} 是同一個 commit（變更可能已經合併）。請用 --base 指定合併前的版本。",
                      file=sys.stderr)
            lang_note = "沒有這個語言的轉接層，由 agent 照清單核對"
            manual = [no for no in sorted(IMPL_CHECKS) if missing_funcs(ad, no)]
            if not ad:
                desc = f"無，第 {num_ranges(manual)} 項要人工核對"
            else:
                desc = ad.NAME
                if ad.PATH.parent != BUILTIN_ADAPTERS:
                    desc += f"（專案的轉接層 `{ad.PATH}`）"
                if manual:
                    desc += f"；轉接層缺函式，第 {num_ranges(manual)} 項要人工核對"
            header = (f"檢查日期 {today}。版本 `{rev}`（`{repo.short(rev)}`），基準版 `{repo.short(base)}`（{base_note}）。"
                      f"語言轉接層：{desc}。")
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
