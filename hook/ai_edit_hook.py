#!/usr/bin/env python3
"""
Claude Code PostToolUse hook —— 本地版(零服务器)
===================================================
与服务器版的区别: 不走 HTTP,直接写本地 SQLite。
数据库默认 ~/.ai-metrics/metrics.db(可用环境变量 AI_METRICS_DB 覆盖)。

触发配置(~/.claude/settings.json):
  PostToolUse, matcher = "Edit|MultiEdit|Write|NotebookEdit"

职责:
  1. 记录本次编辑的增删行数(指标① LOC 产出量);
  2. 对每条非平凡新增行存归一化哈希(供 ai_metrics.py scan 做入库归因);
  3. 任何异常都静默 exit 0,绝不干扰 Claude Code 会话。

依赖: 仅 Python 3.8+ 标准库(sqlite3 内置)。

!! normalize_line / is_trivial / line_hash 必须与 ai_metrics.py 完全一致 !!
"""
import difflib
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time

DB_PATH = os.environ.get(
    "AI_METRICS_DB",
    os.path.expanduser("~/.ai-metrics/metrics.db"),
)
TRACKED_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}

# ---- 行归一化: 从共享模块加载(唯一真相来源,杜绝与 ai_metrics.py 版本漂移)----
# 共享模块固定放在数据库同目录 ~/.ai-metrics/normalize.py。hook 被 Claude Code
# 从任意项目目录调起,sys.path 不含 hook 自身目录,故用绝对路径显式加载。
import importlib.util as _ilu

_NORM_PATH = os.path.join(os.path.dirname(DB_PATH), "normalize.py")

def _load_normalize():
    spec = _ilu.spec_from_file_location("ai_metrics_normalize", _NORM_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载归一化模块: {_NORM_PATH}")
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

# 加载失败时让 _norm 为 None,main() 据此静默放弃本次采集(绝不污染数据库)。
try:
    _norm = _load_normalize()
    normalize_line = _norm.normalize_line
    is_trivial = _norm.is_trivial
    line_hash = _norm.line_hash
    is_excluded_file = _norm.is_excluded_file
    is_excluded_line = _norm.is_excluded_line
    NORM_VERSION = _norm.NORM_VERSION
except Exception:
    _norm = None
    NORM_VERSION = -1

# ---- diff 计算(与服务器版相同) --------------------------------------------
def _diff_lines(old: str, new: str):
    ol, nl = old.splitlines(), new.splitlines()
    added, removed = [], 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
        a=ol, b=nl, autojunk=False
    ).get_opcodes():
        if tag in ("replace", "insert"):
            added.extend(nl[j1:j2])
        if tag in ("replace", "delete"):
            removed += i2 - i1
    return added, removed

def extract_changes(tool, ti):
    if tool == "Edit":
        fp = ti.get("file_path")
        if not fp:
            return None
        a, r = _diff_lines(ti.get("old_string") or "", ti.get("new_string") or "")
        return fp, a, r
    if tool == "MultiEdit":
        fp = ti.get("file_path")
        if not fp:
            return None
        a, r = [], 0
        for e in ti.get("edits") or []:
            x, y = _diff_lines(e.get("old_string") or "", e.get("new_string") or "")
            a.extend(x); r += y
        return fp, a, r
    if tool == "Write":
        fp = ti.get("file_path")
        if not fp:
            return None
        return fp, (ti.get("content") or "").splitlines(), 0
    if tool == "NotebookEdit":
        fp = ti.get("notebook_path")
        if not fp:
            return None
        return fp, (ti.get("new_source") or "").splitlines(), 0
    return None

# ---- git 上下文 -------------------------------------------------------------
def _git(cwd, *args):
    try:
        p = subprocess.run(["git", "-C", cwd, *args],
                           capture_output=True, text=True, timeout=2)
        return p.stdout.strip() if p.returncode == 0 else ""
    except Exception:
        return ""

def repo_key_from_remote(url: str) -> str:
    """github.com:user/repo.git 与 https://github.com/user/repo → user/repo"""
    if not url:
        return ""
    u = re.sub(r"\.git$", "", url.strip())
    if u.startswith("git@"):
        u = u.split(":", 1)[-1]
    else:
        u = re.sub(r"^[a-z+]+://", "", u)
        u = u.split("@", 1)[-1]
        u = u.split("/", 1)[-1] if "/" in u else ""
    return u.strip("/").lower()

# ---- SQLite -----------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS edits (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    session_id TEXT DEFAULT '',
    repo_key TEXT DEFAULT '',
    branch TEXT DEFAULT '',
    file_path TEXT DEFAULT '',
    tool TEXT DEFAULT '',
    lines_added INTEGER DEFAULT 0,
    lines_removed INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_edits_ts ON edits(ts);
CREATE TABLE IF NOT EXISTS line_hashes (
    id INTEGER PRIMARY KEY,
    edit_id INTEGER REFERENCES edits(id),
    repo_key TEXT NOT NULL,
    file_path TEXT NOT NULL,
    line_hash TEXT NOT NULL,
    created_ts REAL NOT NULL,
    matched_sha TEXT
);
CREATE INDEX IF NOT EXISTS idx_lh_lookup
    ON line_hashes(repo_key, file_path, line_hash);
CREATE TABLE IF NOT EXISTS commits (
    id INTEGER PRIMARY KEY,
    repo_key TEXT NOT NULL,
    sha TEXT NOT NULL UNIQUE,
    committed_ts REAL NOT NULL,
    author_email TEXT DEFAULT '',
    total_added INTEGER DEFAULT 0,
    total_removed INTEGER DEFAULT 0,
    ai_added INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ai_commit_lines (
    id INTEGER PRIMARY KEY,
    commit_sha TEXT NOT NULL,
    file_path TEXT NOT NULL,
    new_lineno INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_acl_sha ON ai_commit_lines(commit_sha);
CREATE TABLE IF NOT EXISTS retention_checks (
    id INTEGER PRIMARY KEY,
    commit_sha TEXT NOT NULL,
    age_days INTEGER NOT NULL,
    checked_ts REAL NOT NULL,
    ai_total INTEGER NOT NULL,
    ai_alive INTEGER NOT NULL,
    UNIQUE(commit_sha, age_days)
);
"""

def open_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=3)
    conn.execute("PRAGMA journal_mode=WAL")   # hook 可能并发触发
    conn.execute("PRAGMA busy_timeout=3000")
    conn.executescript(SCHEMA)
    return conn

# ---- main -------------------------------------------------------------------
def main():
    if _norm is None:
        # 共享归一化模块加载失败 -> 放弃采集。绝不用残缺逻辑写库导致指纹错位。
        return
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return
    tool = payload.get("tool_name", "")
    if tool not in TRACKED_TOOLS:
        return
    parsed = extract_changes(tool, payload.get("tool_input") or {})
    if not parsed:
        return
    abs_file, added_lines, removed = parsed
    cwd = payload.get("cwd") or os.getcwd()

    top = _git(cwd, "rev-parse", "--show-toplevel")
    if top:
        remote = _git(cwd, "remote", "get-url", "origin")
        # 无 origin 时回退到仓库目录名 —— 必须与 ai_metrics.py 的
        # repo_context() 保持一致,否则 scan 时哈希对不上。
        repo_key = (repo_key_from_remote(remote) if remote
                    else os.path.basename(top).lower())
        branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    else:
        repo_key, branch = "", ""
    rel = (os.path.relpath(os.path.abspath(abs_file), top).replace(os.sep, "/")
           if top else abs_file)

    # 文件级排除: 锁文件/生成代码/构建产物/快照 不参与度量(对齐 Anthropic 官方)。
    # 整条编辑都不记录 —— 这类文件的"产出"不应算作 AI 贡献。
    if is_excluded_file(rel):
        return

    now = time.time()
    conn = open_db()
    try:
        cur = conn.execute(
            "INSERT INTO edits (ts, session_id, repo_key, branch, file_path,"
            " tool, lines_added, lines_removed) VALUES (?,?,?,?,?,?,?,?)",
            (now, payload.get("session_id", ""), repo_key, branch, rel,
             tool, len(added_lines), removed))
        edit_id = cur.lastrowid
        if repo_key:
            rows = []
            for ln in added_lines:
                if is_excluded_line(ln):          # 超长行(疑似压缩/生成)跳过
                    continue
                norm = normalize_line(ln)
                if norm and not is_trivial(norm):
                    rows.append((edit_id, repo_key, rel, line_hash(norm), now))
            if rows:
                conn.executemany(
                    "INSERT INTO line_hashes (edit_id, repo_key, file_path,"
                    " line_hash, created_ts) VALUES (?,?,?,?,?)", rows)
        conn.commit()
    finally:
        conn.close()

if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)