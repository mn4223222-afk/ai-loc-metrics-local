"""
归一化共享模块 —— 唯一真相来源(Single Source of Truth)
=========================================================
hook(ai_edit_hook.py)和分析器(ai_metrics.py)都从这里加载归一化逻辑,
从根本上杜绝两边版本漂移(那会导致指纹大面积静默对不上)。

部署位置: ~/.ai-metrics/normalize.py
  两个调用方都用绝对路径加载它,不依赖 import 搜索路径(因为 hook 被
  Claude Code 从任意项目目录调起,sys.path 不含 hook 自身所在目录)。

口径对齐 Anthropic 官方 Contribution metrics:
  whitespace trimmed, multiple spaces collapsed, quotes standardized, lowercased.
  (https://code.claude.com/docs/en/analytics)

NORM_VERSION: 归一化算法版本号。任何改动 normalize_line/is_trivial/line_hash
  行为的修改,都必须 +1。指纹入库时会带上它,scan 时比对,版本不一致会显式报警
  而不是静默丢数据。
"""
import hashlib
import re

NORM_VERSION = 4   # v2=+引号+小写; v3=+文件排除; v4=平凡行阈值对齐官方(>3字符且非纯标点)

_WS = re.compile(r"\s+")
# 各种单/双/反/中文弯引号统一为直双引号 ",避免 'x' 与 "x" 视作不同行
_QUOTES = {
    "'": '"', "`": '"',
    "\u2018": '"', "\u2019": '"',   # ' ' 弯单引号
    "\u201c": '"', "\u201d": '"',   # " " 弯双引号
}
_QUOTE_RE = re.compile("|".join(re.escape(q) for q in _QUOTES))
# 纯括号/琐碎标点行(无任何字母/数字/下划线/非ASCII实质内容)→ 视为平凡
_TRIVIAL_PUNCT_RE = re.compile(r"^[\s(){}\[\];,.:=<>+\-*/&|!?]*$")


def normalize_line(line: str) -> str:
    """修剪空白 → 引号标准化 → 转小写 → 折叠多空格。"""
    s = line.strip()
    s = _QUOTE_RE.sub(lambda m: _QUOTES[m.group()], s)
    s = s.lower()
    s = _WS.sub(" ", s)
    return s.strip()


def is_trivial(norm: str) -> bool:
    """官方口径(对齐 Anthropic Contribution metrics):
    有效行 = 归一化后【超过 3 字符】且【不是仅含括号/琐碎标点】的行。
    即排除: 长度 <=3 的行,以及任意长度的纯括号/标点行(如 '}, {'、'=> {')。
    官方原文: lines with more than 3 characters after normalization,
    excluding empty lines and lines with only brackets or trivial punctuation."""
    if len(norm) <= 3:
        return True
    if _TRIVIAL_PUNCT_RE.match(norm):
        return True
    return False


def line_hash(norm: str) -> str:
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


# ===========================================================================
# 文件 / 行 排除规则 —— 对齐 Anthropic 官方 Contribution metrics
# (https://code.claude.com/docs/en/analytics)
# 官方排除: 锁文件、生成代码、构建目录、测试快照、超长(疑似压缩/生成)行。
# hook 和 scan 都用这里的规则,保证"采集"与"归因"排除范围一致。
# ===========================================================================
MAX_LINE_LEN = 1000   # 超过此长度的行视为压缩/生成,不参与度量

# 路径中任一目录段命中即排除
_EXCLUDE_DIRS = {
    "node_modules", "dist", "build", "target", "vendor",
    ".next", "out", "__pycache__", "__snapshots__", "coverage", ".git",
}
# 文件名精确命中即排除(各语言锁文件)
_EXCLUDE_FILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "npm-shrinkwrap.json",
    "cargo.lock", "composer.lock", "gemfile.lock", "poetry.lock",
    "pdm.lock", "go.sum",
}
# 文件名后缀命中即排除(压缩文件、source map、快照、锁)
_EXCLUDE_SUFFIX = (
    ".min.js", ".min.css", ".bundle.js", ".bundle.css",
    ".snap", ".map", ".lock",
)
# 生成代码命名模式(protobuf、grpc、各类 codegen)
_GENERATED_RE = re.compile(
    r"\.pb\.(go|cc|h)$|_pb2(_grpc)?\.py$|\.generated\.|\.g\.dart$|\.designer\.cs$"
)


def is_excluded_file(path: str) -> bool:
    """path: 仓库相对路径。True=该文件不参与度量(锁/生成/构建/快照)。
    注意按『路径段』匹配目录、按『精确文件名』匹配锁文件,
    避免误伤 distribution.js / build_config.py 这类含子串的正常文件。"""
    # 只剥离开头的 "./" 前缀。注意不能用 lstrip("./") —— 那会把 .next/.git
    # 这类以点开头的目录名的点也删掉,导致漏排除(已被测试抓到)。
    p = path.lower().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    parts = p.split("/")
    name = parts[-1]
    if any(seg in _EXCLUDE_DIRS for seg in parts[:-1]):
        return True
    if name in _EXCLUDE_FILES:
        return True
    if p.endswith(_EXCLUDE_SUFFIX):
        return True
    if _GENERATED_RE.search(p):
        return True
    return False


def is_excluded_line(line: str) -> bool:
    """超长行(疑似压缩/生成代码)不参与度量。"""
    return len(line) > MAX_LINE_LEN