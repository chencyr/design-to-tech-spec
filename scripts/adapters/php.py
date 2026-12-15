"""PHP 語言轉接層：讓 check.py 的第 10 到 14、16、18、19、25 項看得懂 PHP 程式碼。

全部用正規表示式讀原始碼，不執行 PHP。已知限制：
- 方法內容（第 12 項的「修改」）假設方法之間用 4 格縮排的 public／protected／private／abstract 或 /** 分隔。
- 測試只認 PHPUnit 風格的 `function testXxx(`；Pest 的 `it('...')`、`test('...')` 認不出來。
- 第 19 項用方法名稱找呼叫者，同名方法可能誤判；誤判的用刻意省略宣告排除。
- 第 25 項的依賴只看 use 宣告和以反斜線開頭的完整類別名稱：
  - 抓不到執行時才決定的依賴：用字串向容器取物件（`app('xxx')`）、設定檔裡的類別字串、事件監聽。這類依賴靠測試或審查重點補。
  - 同一個命名空間裡沒寫 use 的類別不會列出；它們通常屬於同一個模組，不影響結果。

新增其他語言時，照這個檔案的函式名稱與回傳值，另寫一個 `<語言>.py`。NAME、detect 是必要的；
其他函式可以只寫一部分，缺函式的檢查項目會改成人工核對（references/checks.md 第 7 節）。
"""
import re

NAME = "PHP"

DEFAULTS = {
    "source_paths": ["app", "src"],
    "test_paths": ["tests"],
    "migration_paths": ["database/migrations", "migrations"],
}

# 第 15 項：區塊裡出現、但不需要在專案程式碼裡找到的字
BUILTINS = {
    "array", "count", "empty", "function", "isset", "list", "new", "return", "unset",
    "array_map", "array_filter", "array_keys", "array_values", "hash", "implode", "explode",
    "in_array", "json_decode", "json_encode", "sprintf", "sha1", "md5", "strlen",
}


def detect(exists):
    """exists(path) -> bool。repo 根目錄有 composer.json 就當成 PHP 專案。"""
    return exists("composer.json")


def class_grep_pattern(name):
    """git grep -E 用：宣告這個類別（或介面、trait、enum）的那一行。"""
    return rf"^[[:space:]]*((abstract|final|readonly)[[:space:]]+)*(class|interface|trait|enum)[[:space:]]+{name}([[:space:]]|$|\{{)"


def has_method(src, meth):
    return re.search(rf"function\s+{meth}\s*\(", src) is not None


def method_body(src, meth):
    m = re.search(rf"^.*function\s+{meth}\s*\(.*?(?=^\s{{4}}(?:public|protected|private|abstract|/\*\*)|\Z)",
                  src, re.S | re.M)
    return m.group(0).strip() if m else None


def public_methods(src):
    """[(是否靜態, 方法名)]，不含建構子。"""
    out = set()
    for static, meth in re.findall(r"public\s+(static\s+)?function\s+(\w+)\s*\(", src):
        if not meth.startswith("__"):
            out.add((bool(static), meth))
    return sorted(out)


def static_call_pattern(cls, meth):
    return rf"{cls}::{meth}\("


def instance_call_pattern(meth):
    return rf"->{meth}\("


def declared_type(src):
    """檔案宣告的第一個類別：(名稱, 父類別或 None)。不是類別檔就回 None。"""
    m = re.search(r"^\s*(?:(?:abstract|final|readonly)\s+)*(?:class|interface|trait|enum)\s+(\w+)"
                  r"(?:\s+extends\s+([\w\\]+))?", src, re.M)
    if not m:
        return None
    parent = (m.group(2) or "").rsplit("\\", 1)[-1] or None
    return m.group(1), parent


def is_exception(path, name, parent):
    return ("/Exception" in path or name.endswith("Exception")
            or bool(parent and re.search(r"(Exception|Error)$", parent)))


def created_tables(src):
    out = []
    for a, b in re.findall(r"CREATE TABLE(?: IF NOT EXISTS)?\s+`?(\w+)`?|Schema::create\(\s*['\"](\w+)['\"]", src):
        out.append(a or b)
    return out


def is_source(path):
    """第 25 項只看這些檔案。"""
    return path.endswith(".php")


def _strip_comments(src):
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return "\n".join(line for line in src.splitlines() if not line.lstrip().startswith(("//", "#")))


def dependencies(src, path):
    """這個檔案依賴的完整名稱（第 25 項）：檔案裡的 use 宣告（含群組寫法、use function、use const），
    以及程式裡以反斜線開頭的完整類別名稱。回傳去掉開頭反斜線的名稱，例如 `App\\Holds\\Hold`。
    closure 的 `use ($x)` 不在行首、後面接括號，不會被當成 use 宣告。"""
    code = _strip_comments(src)
    out = set()
    for m in re.finditer(r"^\s*use\s+(?:function\s+|const\s+)?([^;(]+);", code, re.M):
        body = m.group(1).strip()
        grouped = re.match(r"([\w\\]+)\\\{([^}]*)\}", body)
        if grouped:
            prefix = grouped.group(1).lstrip("\\")
            for part in grouped.group(2).split(","):
                name = re.split(r"\s+as\s+", part.strip())[0].strip()
                if name:
                    out.add(f"{prefix}\\{name}")
            continue
        for part in body.split(","):
            name = re.split(r"\s+as\s+", part.strip())[0].strip().lstrip("\\")
            if "\\" in name:  # 類別本體裡 `use SomeTrait;` 的短名稱略過
                out.add(name)
    for m in re.finditer(r"(?<![\w\\])\\([A-Z]\w*(?:\\\w+)+)", code):
        out.add(m.group(1))
    return sorted(out)
