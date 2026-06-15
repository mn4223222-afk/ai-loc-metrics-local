#!/usr/bin/env python3
"""
ai_metrics.py —— AI 编码三指标本地分析器(零服务器版)
======================================================
配合 hook/ai_edit_hook.py 使用。数据库: ~/.ai-metrics/metrics.db
(环境变量 AI_METRICS_DB 可覆盖,需与 hook 一致)

命令(都在 git 仓库目录里运行,或用 --repo 指定路径):

  python3 ai_metrics.py scan        [--since-days 14] [--repo PATH]
      抓取 origin 主干新 commit,把新增行与 AI 行哈希匹配 → 指标② 入库量
      (会先 git fetch;GitHub 上 squash/merge 进 main 的代码由此进入统计)

  python3 ai_metrics.py retention   [--ages 7 30 90] [--repo PATH]
      对到期 commit 跑 git blame 存活判定 → 指标③ 留存量
      (POC 演示可用 --ages 0 立即检查,验证链路)

  python3 ai_metrics.py report      [--days 30] [--json]
      汇总三指标。--json 输出机器可读格式(可直接喂 Vue 看板)。

依赖: Python 3.8+ 标准库 + git。无需安装任何包。

口径与服务器版一致:
  - 只统计 origin 主干(origin/HEAD 指向的分支),跳过 merge commit;
  - 平凡行(归一化后 <6 字符)不参与归因(保守口径);
  - 哈希消费制 + commit sha 唯一约束,防双重计数;
  - 匹配时间窗: 编辑发生在 commit 之前 21 天内(对齐官方,允许 10 分钟时钟偏差);
  - 留存: blame 归属 == 原 commit 且原行号命中 → 存活;改/删 → 不存活。

!! normalize_line / is_trivial / line_hash 必须与 hook 完全一致 !!
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict

DB_PATH = os.environ.get(
    "AI_METRICS_DB", os.path.expanduser("~/.ai-metrics/metrics.db"))

HASH_TTL_SECONDS = 21 * 86400   # 对齐官方: 仅匹配 commit 前 21 天内的 AI 编辑
CLOCK_SKEW_SECONDS = 600         # 往后容忍 10 分钟时钟偏差(我们锚定 commit 而非PR合并,
                                 # "编辑晚于commit"基本不可能,故无需官方的"合并后2天")

# ---------------------------------------------------------------------------
# 归一化: 从共享模块加载(与 hook 唯一真相来源,杜绝版本漂移)
# 优先 ~/.ai-metrics/normalize.py(hook 用的同一个文件),保证两边真正同源;
# 找不到时回退到本脚本同目录的 normalize.py(开发/测试场景)。
# ---------------------------------------------------------------------------
import importlib.util as _ilu

def _load_normalize():
    candidates = [
        os.path.join(os.path.dirname(DB_PATH), "normalize.py"),          # 与 hook 同源(首选)
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "normalize.py"),  # 同目录回退
    ]
    for path in candidates:
        if os.path.exists(path):
            spec = _ilu.spec_from_file_location("ai_metrics_normalize", path)
            mod = _ilu.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod, path
    sys.exit("错误: 找不到归一化模块 normalize.py。请确认它位于 ~/.ai-metrics/ "
             "或与 ai_metrics.py 同目录。hook 与 scan 必须共用同一份归一化逻辑。")

_norm, _norm_path = _load_normalize()
normalize_line = _norm.normalize_line
is_trivial = _norm.is_trivial
line_hash = _norm.line_hash
is_excluded_file = _norm.is_excluded_file
is_excluded_line = _norm.is_excluded_line
NORM_VERSION = _norm.NORM_VERSION

def repo_key_from_remote(url: str) -> str:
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

# ---------------------------------------------------------------------------
# 与 hook/ai_edit_hook.py 的 SCHEMA 一致(CREATE IF NOT EXISTS,可安全重复执行)。
# scan/retention 自带建表,使其在"纯人工仓库 / hook 从未运行过"时也不会崩。
_SCHEMA = """
CREATE TABLE IF NOT EXISTS edits (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, session_id TEXT DEFAULT '',
    repo_key TEXT DEFAULT '', branch TEXT DEFAULT '', file_path TEXT DEFAULT '',
    tool TEXT DEFAULT '', lines_added INTEGER DEFAULT 0, lines_removed INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS line_hashes (
    id INTEGER PRIMARY KEY, edit_id INTEGER, repo_key TEXT NOT NULL,
    file_path TEXT NOT NULL, line_hash TEXT NOT NULL, created_ts REAL NOT NULL,
    matched_sha TEXT);
CREATE INDEX IF NOT EXISTS idx_lh_lookup ON line_hashes(repo_key, file_path, line_hash);
CREATE TABLE IF NOT EXISTS commits (
    id INTEGER PRIMARY KEY, repo_key TEXT NOT NULL, sha TEXT NOT NULL UNIQUE,
    committed_ts REAL NOT NULL, author_email TEXT DEFAULT '',
    total_added INTEGER DEFAULT 0, total_removed INTEGER DEFAULT 0,
    ai_added INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS ai_commit_lines (
    id INTEGER PRIMARY KEY, commit_sha TEXT NOT NULL, file_path TEXT NOT NULL,
    new_lineno INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idx_acl_sha ON ai_commit_lines(commit_sha);
CREATE TABLE IF NOT EXISTS retention_checks (
    id INTEGER PRIMARY KEY, commit_sha TEXT NOT NULL, age_days INTEGER NOT NULL,
    checked_ts REAL NOT NULL, ai_total INTEGER NOT NULL, ai_alive INTEGER NOT NULL,
    UNIQUE(commit_sha, age_days));
"""

def db():
    first_time = not os.path.exists(DB_PATH)
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(_SCHEMA)   # 幂等建表,保证表一定存在
    conn.commit()
    if first_time:
        # 数据库此前不存在:大概率 hook 还没装好,提示但不阻断(纯人工仓库 scan 也应能跑)
        print(f"提示: 首次创建数据库 {DB_PATH}。若 hook 未配置,产出量与入库归因将为空。",
              file=sys.stderr)
    return conn

def git(repo: str, *args: str, check=True) -> str:
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip()[:200]}")
    return p.stdout

def trunk_ref(repo: str) -> str:
    """origin 主干引用。优先 origin/HEAD,回退 origin/main、origin/master,
    都没有(纯本地仓库)时退回本地 HEAD 分支。"""
    out = git(repo, "symbolic-ref", "-q", "refs/remotes/origin/HEAD", check=False).strip()
    if out:
        return out.replace("refs/remotes/", "")
    for cand in ("origin/main", "origin/master"):
        if git(repo, "rev-parse", "-q", "--verify", cand, check=False).strip():
            return cand
    return git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()

def repo_context(path: str):
    top = git(path, "rev-parse", "--show-toplevel").strip()
    remote = git(top, "remote", "get-url", "origin", check=False).strip()
    key = repo_key_from_remote(remote) if remote else os.path.basename(top).lower()
    return top, key

# ---------------------------------------------------------------------------
# scan: 入库归因
# ---------------------------------------------------------------------------
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

def parse_show_diff(diff_text: str):
    """解析 `git show --unified=0` 输出。
    返回 {file_path: [(new_lineno, content), ...]}, total_removed
    被排除的文件(锁/生成/构建/快照)整个跳过;超长行(疑似压缩)跳过。
    对齐 Anthropic 官方排除规则,避免生成代码污染入库量与分母。"""
    files: dict[str, list] = defaultdict(list)
    removed = 0
    cur_path = None
    cur_excluded = False
    new_lineno = 0
    for raw in diff_text.splitlines():
        if raw.startswith("+++ "):
            p = raw[4:].strip()
            cur_path = None if p == "/dev/null" else re.sub(r'^"?b/', "", p).strip('"')
            cur_excluded = bool(cur_path) and is_excluded_file(cur_path)
            continue
        if cur_excluded:                 # 被排除文件的所有增删行都不计
            continue
        m = _HUNK.match(raw)
        if m:
            new_lineno = int(m.group(1))
            continue
        if cur_path is None:
            if raw.startswith("-") and not raw.startswith("---"):
                removed += 1
            continue
        if raw.startswith("+") and not raw.startswith("+++"):
            content = raw[1:]
            if not is_excluded_line(content):   # 超长行不计
                files[cur_path].append((new_lineno, content))
            new_lineno += 1
        elif raw.startswith("-") and not raw.startswith("---"):
            removed += 1
    return files, removed

def cmd_scan(args):
    repo, repo_key = repo_context(args.repo)
    conn = db()
    print(f"仓库: {repo_key}  ({repo})")

    if git(repo, "remote", "get-url", "origin", check=False).strip():
        print("git fetch origin ...")
        git(repo, "fetch", "--quiet", "origin", check=False)
    ref = trunk_ref(repo)
    print(f"主干: {ref}")

    log = git(repo, "log", ref, "--no-merges",
              f"--since={args.since_days}.days",
              "--format=%H|%ct|%ae").strip()
    if not log:
        print("窗口内主干无新 commit。"); return

    new_cnt = matched_total = 0
    for line in log.splitlines():
        sha, cts, email = line.split("|", 2)
        cts = int(cts)
        if conn.execute("SELECT 1 FROM commits WHERE sha=?", (sha,)).fetchone():
            continue
        diff = git(repo, "show", sha, "--unified=0", "--no-color",
                   "--format=", check=False)
        files, removed = parse_show_diff(diff)
        total_added = sum(len(v) for v in files.values())
        ai_added = 0
        ai_lines = []
        for fp, lines in files.items():
            for lineno, content in lines:
                norm = normalize_line(content)
                if not norm or is_trivial(norm):
                    continue
                h = line_hash(norm)
                row = conn.execute(
                    """SELECT id FROM line_hashes
                        WHERE repo_key=? AND file_path=? AND line_hash=?
                          AND matched_sha IS NULL
                          AND created_ts <= ? AND created_ts >= ?
                        ORDER BY created_ts LIMIT 1""",
                    (repo_key, fp, h,
                     cts + CLOCK_SKEW_SECONDS, cts - HASH_TTL_SECONDS),
                ).fetchone()
                if row:
                    conn.execute("UPDATE line_hashes SET matched_sha=? WHERE id=?",
                                 (sha, row[0]))
                    ai_added += 1
                    ai_lines.append((sha, fp, lineno))
        conn.execute(
            "INSERT INTO commits (repo_key, sha, committed_ts, author_email,"
            " total_added, total_removed, ai_added) VALUES (?,?,?,?,?,?,?)",
            (repo_key, sha, cts, email, total_added, removed, ai_added))
        if ai_lines:
            conn.executemany(
                "INSERT INTO ai_commit_lines (commit_sha, file_path, new_lineno)"
                " VALUES (?,?,?)", ai_lines)
        conn.commit()
        new_cnt += 1
        matched_total += ai_added
        flag = " ◀ AI" if ai_added else ""
        print(f"  {sha[:10]}  +{total_added:<5} -{removed:<5} AI入库 {ai_added}{flag}")
    print(f"完成: 新处理 {new_cnt} 个 commit,AI 入库共 {matched_total} 行。")

# ---------------------------------------------------------------------------
# retention: blame 留存
# ---------------------------------------------------------------------------
_BLAME_HEAD = re.compile(r"^([0-9a-f]{40}) (\d+) (\d+)(?: (\d+))?$")


def resolve_current_path(repo: str, ref: str, sha: str, old_path: str) -> str | None:
    """追踪文件从入库 commit(sha)到 HEAD(ref)的重命名链,返回它在 HEAD 上的
    当前路径;若文件已被删除则返回 None;若没改名则原样返回 old_path。

    实现: 用 `git log sha..ref --name-status -M --diff-filter=R` 列出区间内所有
    重命名记录(R<相似度><TAB>旧路径<TAB>新路径),按提交时间从旧到新建立
    old->new 映射链,从入库路径开始逐步滚动到最终路径。

    为何不用 --follow: git 的 --follow 对起始路径敏感,常把"改名"识别成
    D(删)+A(增)而非 R(已在沙箱实测复现),导致追踪断裂。区间 -M 方式更稳。

    为什么需要它: blame 只能对 HEAD 上当前存在的路径生效。文件改名后用旧路径
    blame 会失败 -> AI 行被误判为不存活。此函数消除这一偏差。
    """
    # 1. 旧路径在 HEAD 仍存在 -> 没改名,直接用
    chk = subprocess.run(["git", "-C", repo, "cat-file", "-e", f"{ref}:{old_path}"],
                         capture_output=True, text=True)
    if chk.returncode == 0:
        return old_path

    # 2. 扫描 sha..ref 区间的重命名记录。--format 用 reverse 拿到从旧到新的顺序。
    out = git(repo, "log", f"{sha}..{ref}", "--name-status", "-M",
              "--diff-filter=R", "--reverse", "--format=", check=False)
    # 建立映射: 逐条 R 记录顺序应用
    current = old_path
    for line in out.splitlines():
        if line.startswith("R"):
            parts = line.split("\t")
            if len(parts) >= 3 and parts[1] == current:
                current = parts[2]   # 滚动到新名字

    # 3. 验证最终路径在 HEAD 存在
    chk = subprocess.run(["git", "-C", repo, "cat-file", "-e", f"{ref}:{current}"],
                         capture_output=True, text=True)
    return current if chk.returncode == 0 else None


def blame_alive(repo: str, ref: str, file_path: str,
                target_sha: str, linenos: set) -> int:
    out = git(repo, "blame", "--line-porcelain", "-w", ref, "--", file_path,
              check=False)
    alive = 0
    for line in out.splitlines():
        m = _BLAME_HEAD.match(line)
        # --line-porcelain 每行独立头 "<sha> <orig> <final> [count]",
        # 逐行判定、忽略 count(组大小提示),否则双重计数。
        if m and m.group(1) == target_sha and int(m.group(2)) in linenos:
            alive += 1
    return alive

def cmd_retention(args):
    repo, repo_key = repo_context(args.repo)
    conn = db()
    if git(repo, "remote", "get-url", "origin", check=False).strip():
        git(repo, "fetch", "--quiet", "origin", check=False)
    ref = trunk_ref(repo)
    now = time.time()
    for age in sorted(set(args.ages)):
        rows = conn.execute(
            """SELECT sha FROM commits
                WHERE repo_key=? AND ai_added>0 AND committed_ts <= ?
                  AND sha NOT IN (SELECT commit_sha FROM retention_checks
                                   WHERE age_days=?)""",
            (repo_key, now - age * 86400, age)).fetchall()
        if not rows:
            print(f"[T+{age}天] 无到期待检查 commit"); continue
        for (sha,) in rows:
            lines = conn.execute(
                "SELECT file_path, new_lineno FROM ai_commit_lines"
                " WHERE commit_sha=?", (sha,)).fetchall()
            by_file: dict[str, set] = defaultdict(set)
            for fp, ln in lines:
                by_file[fp].add(ln)
            total, alive = len(lines), 0
            renamed_note = []
            for fp, lns in by_file.items():
                # 先把入库时的旧路径解析为 HEAD 上的当前路径(跨重命名追踪)
                cur = resolve_current_path(repo, ref, sha, fp)
                if cur is None:
                    continue                      # 文件已删除 -> 该文件 AI 行全不存活
                if cur != fp:
                    renamed_note.append(f"{fp}→{cur}")
                alive += blame_alive(repo, ref, cur, sha, lns)
            conn.execute(
                "INSERT OR IGNORE INTO retention_checks"
                " (commit_sha, age_days, checked_ts, ai_total, ai_alive)"
                " VALUES (?,?,?,?,?)", (sha, age, now, total, alive))
            conn.commit()
            rate = f"{alive / total:.0%}" if total else "-"
            extra = f"  [跟踪重命名: {', '.join(renamed_note)}]" if renamed_note else ""
            print(f"[T+{age}天] {sha[:10]}  存活 {alive}/{total}  ({rate}){extra}")

# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------
def cmd_report(args):
    conn = db()
    since = time.time() - args.days * 86400
    p = conn.execute(
        "SELECT COALESCE(SUM(lines_added),0), COALESCE(SUM(lines_removed),0),"
        " COUNT(DISTINCT session_id) FROM edits WHERE ts >= ?", (since,)).fetchone()
    m = conn.execute(
        "SELECT COALESCE(SUM(total_added),0), COALESCE(SUM(ai_added),0), COUNT(*)"
        " FROM commits WHERE committed_ts >= ?", (since,)).fetchone()
    r = conn.execute(
        "SELECT age_days, SUM(ai_total), SUM(ai_alive) FROM retention_checks"
        " GROUP BY age_days ORDER BY age_days").fetchall()

    data = {
        "window_days": args.days,
        "produced": {"ai_lines_added": p[0], "ai_lines_removed": p[1],
                     "sessions": p[2]},
        "merged": {"trunk_lines_added": m[0], "ai_lines_merged": m[1],
                   "trunk_commits": m[2],
                   "ai_share": round(m[1] / m[0], 4) if m[0] else None,
                   "merge_rate_vs_produced":
                       round(m[1] / p[0], 4) if p[0] else None},
        "retention": [
            {"age_days": a, "ai_merged": t, "ai_alive": s,
             "retention_rate": round(s / t, 4) if t else None}
            for a, t, s in r],
    }
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2)); return

    print(f"\n=== AI 编码三指标(近 {args.days} 天) ===")
    print(f"① 产出量  AI 写入 +{p[0]} / -{p[1]} 行,{p[2]} 个会话")
    share = f"{data['merged']['ai_share']:.1%}" if data['merged']['ai_share'] is not None else "-"
    mr = data['merged']['merge_rate_vs_produced']
    mr = f"{mr:.1%}" if mr is not None else "-"
    print(f"② 入库量  主干新增 {m[0]} 行,其中 AI {m[1]} 行"
          f"(AI占比 {share},产出→入库转化 {mr},commit {m[2]} 个)")
    if r:
        for a, t, s in r:
            rate = f"{s / t:.1%}" if t else "-"
            print(f"③ 留存量  T+{a}天: {s}/{t} 行存活(留存率 {rate})")
    else:
        print("③ 留存量  暂无数据(先跑 scan,再跑 retention)")
    print()

# ---------------------------------------------------------------------------
def cmd_doctor(args):
    """自检: 验证 hook 与 scan 用的是同一份归一化逻辑。
    这是方案最致命隐患(版本漂移导致指纹静默对不上)的兜底检查。"""
    import hashlib as _h
    print("=== AI LOC Metrics 自检 (doctor) ===\n")
    ok = True

    # 1. scan(本进程)加载的归一化
    print(f"scan 加载的归一化模块: {_norm_path}")
    print(f"scan 归一化版本 NORM_VERSION = {NORM_VERSION}")
    probe = "  const X = 'Hello';  "
    scan_norm = normalize_line(probe)
    scan_fp = line_hash(scan_norm)
    print(f"scan 探针归一化: {scan_norm!r}  指纹={scan_fp}\n")

    # 2. hook 实际部署位置
    hook_path = os.path.expanduser("~/.claude/hooks/ai_edit_hook.py")
    if not os.path.exists(hook_path):
        print(f"⚠ 未找到已部署的 hook: {hook_path}")
        print("  (若你尚未配置 hook,请先部署;否则产出量与指纹采集不会发生)")
        ok = False
    else:
        # 加载 hook 模块,取它实际用的 normalize 来做同样的探针
        spec = _ilu.spec_from_file_location("deployed_hook", hook_path)
        try:
            hm = _ilu.module_from_spec(spec); spec.loader.exec_module(hm)
            if getattr(hm, "_norm", "MISSING") is None:
                print(f"✘ hook 加载共享归一化模块失败!")
                print(f"  hook 期望路径: {os.path.join(os.path.dirname(hm.DB_PATH), 'normalize.py')}")
                print("  -> hook 将放弃采集。请确认 normalize.py 已部署到该位置。")
                ok = False
            else:
                hook_norm = hm.normalize_line(probe)
                hook_fp = hm.line_hash(hook_norm)
                hook_ver = hm.NORM_VERSION
                print(f"hook 部署位置: {hook_path}")
                print(f"hook 归一化版本 NORM_VERSION = {hook_ver}")
                print(f"hook 探针归一化: {hook_norm!r}  指纹={hook_fp}\n")
                if hook_fp == scan_fp and hook_ver == NORM_VERSION:
                    print("✔ hook 与 scan 归一化【完全一致】—— 指纹可正确匹配。")
                else:
                    print("✘ hook 与 scan 归一化【不一致】!这会导致指纹大面积静默对不上。")
                    print("  修复: 确保两者加载同一个 ~/.ai-metrics/normalize.py,")
                    print("        且 hook 文件本身是最新版(从共享模块加载,而非内嵌旧逻辑)。")
                    ok = False
        except Exception as e:
            print(f"✘ 无法加载已部署的 hook 进行比对: {e}")
            ok = False

    print("\n" + ("自检通过 ✔" if ok else "自检发现问题 ✘ —— 请按上方提示修复后再采集/扫描。"))
    if not ok:
        sys.exit(1)

# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="扫描主干新 commit,做 AI 入库归因")
    s.add_argument("--repo", default=".")
    s.add_argument("--since-days", type=int, default=14)
    s.set_defaults(fn=cmd_scan)

    s = sub.add_parser("retention", help="对到期 commit 做留存检查")
    s.add_argument("--repo", default=".")
    s.add_argument("--ages", nargs="+", type=int, default=[7, 30, 90])
    s.set_defaults(fn=cmd_retention)

    s = sub.add_parser("report", help="三指标汇总")
    s.add_argument("--days", type=int, default=30)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_report)

    s = sub.add_parser("doctor", help="自检: 校验 hook 与 scan 归一化是否同源一致")
    s.set_defaults(fn=cmd_doctor)

    args = ap.parse_args()
    args.fn(args)

if __name__ == "__main__":
    main()