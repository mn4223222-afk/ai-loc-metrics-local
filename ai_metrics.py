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
  - 匹配时间窗: 编辑发生在 commit 之前 45 天内(允许 10 分钟时钟偏差);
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

HASH_TTL_SECONDS = 45 * 86400
CLOCK_SKEW_SECONDS = 600

# ---------------------------------------------------------------------------
# 与 hook 逐字节一致的归一化
# ---------------------------------------------------------------------------
_WS = re.compile(r"\s+")

def normalize_line(line: str) -> str:
    return _WS.sub(" ", line.strip())

def is_trivial(norm: str) -> bool:
    return len(norm) < 6

def line_hash(norm: str) -> str:
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]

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
def db():
    if not os.path.exists(DB_PATH):
        sys.exit(f"未找到数据库 {DB_PATH}。请先配置 hook 并用 Claude Code 编辑过代码。")
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.execute("PRAGMA busy_timeout=5000")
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
    返回 {file_path: [(new_lineno, content), ...]}, total_removed"""
    files: dict[str, list] = defaultdict(list)
    removed = 0
    cur_path = None
    new_lineno = 0
    for raw in diff_text.splitlines():
        if raw.startswith("+++ "):
            p = raw[4:].strip()
            cur_path = None if p == "/dev/null" else re.sub(r'^"?b/', "", p).strip('"')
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
            files[cur_path].append((new_lineno, raw[1:]))
            new_lineno += 1
        elif raw.startswith("-") and not raw.startswith("---"):
            removed += 1
        # --unified=0 没有上下文行,无需推进行号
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
            for fp, lns in by_file.items():
                alive += blame_alive(repo, ref, fp, sha, lns)
            conn.execute(
                "INSERT OR IGNORE INTO retention_checks"
                " (commit_sha, age_days, checked_ts, ai_total, ai_alive)"
                " VALUES (?,?,?,?,?)", (sha, age, now, total, alive))
            conn.commit()
            rate = f"{alive / total:.0%}" if total else "-"
            print(f"[T+{age}天] {sha[:10]}  存活 {alive}/{total}  ({rate})")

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

    args = ap.parse_args()
    args.fn(args)

if __name__ == "__main__":
    main()
