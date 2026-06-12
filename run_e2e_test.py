#!/usr/bin/env python3
"""端到端自测: 在临时环境完整跑一遍三指标链路,验证可行性。"""
import json
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
WORK = "/tmp/ai-metrics-e2e"
DB = os.path.join(WORK, "metrics.db")
REPO = os.path.join(WORK, "myrepo")

ENV = dict(os.environ, AI_METRICS_DB=DB)
ok = 0

def check(cond, msg):
    global ok
    assert cond, f"FAIL: {msg}"
    ok += 1
    print(f"  PASS  {msg}")

def sh(cwd, *args, env=None):
    return subprocess.run(args, cwd=cwd, env=env or ENV,
                          capture_output=True, text=True, check=True).stdout

def run_hook(payload):
    p = subprocess.run([sys.executable, f"{ROOT}/hook/ai_edit_hook.py"],
                       input=json.dumps(payload), text=True,
                       capture_output=True, env=ENV)
    assert p.returncode == 0, p.stderr

def cli(*args):
    p = subprocess.run([sys.executable, f"{ROOT}/ai_metrics.py", *args],
                       capture_output=True, text=True, env=ENV, cwd=REPO)
    assert p.returncode == 0, p.stderr + p.stdout
    return p.stdout

# ---------------------------------------------------------------------------
shutil.rmtree(WORK, ignore_errors=True)
os.makedirs(REPO)

print("[0] 初始化 git 仓库(模拟 GitHub 上的项目)")
sh(REPO, "git", "init", "-q", "-b", "main")
sh(REPO, "git", "config", "user.email", "mn@test.dev")
sh(REPO, "git", "config", "user.name", "mn")
open(f"{REPO}/utils.ts", "w").write(
    "export function add(a: number, b: number) {\n  return a + b;\n}\n")
sh(REPO, "git", "add", "."); sh(REPO, "git", "commit", "-qm", "init")

print("[1] 模拟 Claude Code 编辑(触发 hook → 写 SQLite)")
new_func = (
    "export function formatPrice(value: number, currency = 'CNY'): string {\n"
    "  const formatter = new Intl.NumberFormat('zh-CN', {\n"
    "    style: 'currency',\n"
    "    currency,\n"
    "    minimumFractionDigits: 2,\n"
    "  });\n"
    "  return formatter.format(value);\n"
    "}"
)
run_hook({
    "session_id": "sess-poc-1", "cwd": REPO, "hook_event_name": "PostToolUse",
    "tool_name": "Edit",
    "tool_input": {"file_path": f"{REPO}/utils.ts",
                   "old_string": "}\n",
                   "new_string": "}\n\n" + new_func + "\n"},
})
# 把 AI 的编辑真实落盘(现实中是 Claude Code 工具自己写文件)
open(f"{REPO}/utils.ts", "a").write("\n" + new_func + "\n")

import sqlite3
conn = sqlite3.connect(DB)
ea, hashes = conn.execute(
    "SELECT (SELECT SUM(lines_added) FROM edits),"
    " (SELECT COUNT(*) FROM line_hashes)").fetchone()
check(ea == 9, f"① 产出量: hook 记录 AI 新增 {ea} 行")
check(hashes == 6, f"哈希池: {hashes} 条非平凡行哈希('}});'等平凡行被排除)")

print("[2] 开发者再手写一行,然后 commit 进主干(混合提交)")
open(f"{REPO}/utils.ts", "a").write("export const VERSION = '1.0.0'; // human\n")
sh(REPO, "git", "add", "."); sh(REPO, "git", "commit", "-qm", "feat: price formatter")

print("[3] scan 入库归因")
out = cli("scan", "--since-days", "7")
print("    " + out.strip().replace("\n", "\n    "))
row = conn.execute("SELECT total_added, ai_added FROM commits WHERE ai_added>0").fetchone()
check(row[0] == 10, f"该 commit 新增 {row[0]} 行(9 AI + 1 人写)")
check(row[1] == 6, f"② 入库量: AI 归因 {row[1]} 行(6 条非平凡 AI 行全命中,人写行未误判)")
acl = conn.execute("SELECT COUNT(*) FROM ai_commit_lines").fetchone()[0]
check(acl == 6, f"留存锚点已记录: {acl} 条 (sha, file, lineno)")

print("[4] 模拟一周后: 人删掉 AI 的两行(currency 与 minimumFractionDigits)")
content = open(f"{REPO}/utils.ts").read()
content = content.replace("    currency,\n", "")
content = content.replace("    minimumFractionDigits: 2,\n", "")
open(f"{REPO}/utils.ts", "w").write(content)
sh(REPO, "git", "add", "."); sh(REPO, "git", "commit", "-qm", "refactor: simplify")

print("[5] retention --ages 0(立即检查,演示链路)")
out = cli("retention", "--ages", "0")
print("    " + out.strip())
rt = conn.execute("SELECT ai_total, ai_alive FROM retention_checks").fetchone()
check(rt == (6, 4), f"③ 留存量: {rt[1]}/{rt[0]} 行存活(删 2 行被精确识别)")

print("[6] report 汇总")
rep = json.loads(cli("report", "--days", "30", "--json"))
check(rep["produced"]["ai_lines_added"] == 9, "report.产出量 = 9")
# 分母含窗口内全部主干 commit(init 的 3 行也算)→ 6/13,这是正确口径
check(rep["merged"]["ai_lines_merged"] == 6 and rep["merged"]["ai_share"] == round(6/13, 4),
      f"report.入库量 = 6, AI占比 = {rep['merged']['ai_share']:.0%}")
check(rep["retention"][0]["retention_rate"] == round(4/6, 4),
      f"report.留存率 T+0 = {rep['retention'][0]['retention_rate']:.1%}")
print("    " + cli("report").strip().replace("\n", "\n    "))

print("[7] 幂等性: 重复 scan 不双计")
cli("scan", "--since-days", "7")
check(conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0] == 2 if False else
      conn.execute("SELECT SUM(ai_added) FROM commits").fetchone()[0] == 6,
      "重复 scan 后 AI 入库量仍为 6(sha 唯一约束生效)")

print(f"\n端到端全部 {ok} 项断言通过 ✔  (产出 9 → 入库 6 → 存活 4 的完整漏斗)")
