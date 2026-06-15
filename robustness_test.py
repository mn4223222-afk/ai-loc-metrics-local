#!/usr/bin/env python3
"""
robustness_test.py —— AI LOC 度量方案 健壮性 & 准确度测试套件
==============================================================
覆盖 12 个场景,每个场景独立建临时 git 仓库、模拟 hook 采集、跑 scan/retention,
断言归因与留存结果是否符合预期。最后输出准确度汇总报告。

设计原则:
  - 用真实 git 操作(不 mock git),最大程度贴近 GitLab/GitHub 真实环境;
  - 每个场景用独立数据库,互不污染;
  - 既验证"算得对"(准确度),也验证"不乱算"(鲁棒性/防双算)。

运行: python3 robustness_test.py
依赖: Python3 + git(与生产环境一致)
"""
import importlib.util
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.abspath(__file__))

# ---- 动态加载被测模块 ------------------------------------------------------
def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod

hook = load("hook", os.path.join(ROOT, "hook/ai_edit_hook.py"))

# ---- 测试基础设施 ----------------------------------------------------------
RESULTS = []  # (场景号, 名称, 通过?, 说明)

class Scenario:
    """每个场景: 独立工作区 + 独立 db + 一个裸 remote(模拟 GitLab 远端)。"""
    def __init__(self, idx, name):
        self.idx = idx
        self.name = name
        # macOS 的 /var/folders 临时目录是指向 /private/var 的软链接,而 git
        # rev-parse 返回的是解析后的真实路径。若不统一,hook 算出的相对路径会
        # 错乱(出现一长串 ../../),导致指纹 file_path 与 scan 时对不上 -> 归因全 0。
        # 用 realpath 解析,与 git 看到的真实路径保持一致。(真实项目无此问题,
        # 因为项目路径不在软链接下;这纯属临时目录测试的环境修正。)
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix=f"rob{idx}_"))
        self.repo = os.path.join(self.dir, "work")
        self.remote = os.path.join(self.dir, "remote.git")
        self.db = os.path.join(self.dir, "metrics.db")
        os.makedirs(self.repo)
        # 把共享归一化模块放到 db 同目录 —— hook 和 scan 都从这里加载(模拟真实
        # ~/.ai-metrics/normalize.py 部署)。这样测试也覆盖了"共享模块加载"路径。
        shutil.copy(os.path.join(ROOT, "normalize.py"),
                    os.path.join(self.dir, "normalize.py"))
        # 裸仓库当 origin(模拟 gitlab 远端)
        self._run("git", "init", "--bare", "-q", self.remote, cwd=self.dir)
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.email", "dev@test")
        self._git("config", "user.name", "dev")
        self._git("remote", "add", "origin", self.remote)
        # hook 与 scan 共用同一个 db
        os.environ["AI_METRICS_DB"] = self.db

    def _run(self, *args, cwd=None):
        return subprocess.run(args, cwd=cwd or self.repo,
                              capture_output=True, text=True, check=True).stdout

    def _git(self, *args):
        return self._run("git", *args)

    def write(self, path, content):
        full = os.path.join(self.repo, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(content)

    def append(self, path, content):
        with open(os.path.join(self.repo, path), "a") as f:
            f.write(content)

    def read(self, path):
        return open(os.path.join(self.repo, path)).read()

    def ai_edit(self, path, old, new, ts_offset=0):
        """模拟 Claude Code 编辑: 调真实 hook 进 stdin,再把内容落盘。
        ts_offset: 给 hook 记录的时间做偏移(秒),用于测时间窗。"""
        import json
        payload = {
            "session_id": f"s-{self.idx}", "cwd": self.repo,
            "hook_event_name": "PostToolUse", "tool_name": "Edit",
            "tool_input": {"file_path": os.path.join(self.repo, path),
                           "old_string": old, "new_string": new},
        }
        env = dict(os.environ, AI_METRICS_DB=self.db)
        subprocess.run([sys.executable, os.path.join(ROOT, "hook/ai_edit_hook.py")],
                       input=json.dumps(payload), text=True,
                       capture_output=True, env=env, check=False)
        if ts_offset:
            conn = sqlite3.connect(self.db)
            conn.execute("UPDATE line_hashes SET created_ts = created_ts + ? "
                         "WHERE id IN (SELECT id FROM line_hashes ORDER BY id DESC LIMIT "
                         "(SELECT COUNT(*) FROM line_hashes WHERE matched_sha IS NULL))",
                         (ts_offset,))
            conn.commit(); conn.close()

    def ai_write(self, path, content):
        """模拟 Write 工具写新文件。"""
        import json
        payload = {
            "session_id": f"s-{self.idx}", "cwd": self.repo,
            "hook_event_name": "PostToolUse", "tool_name": "Write",
            "tool_input": {"file_path": os.path.join(self.repo, path),
                           "content": content},
        }
        env = dict(os.environ, AI_METRICS_DB=self.db)
        subprocess.run([sys.executable, os.path.join(ROOT, "hook/ai_edit_hook.py")],
                       input=json.dumps(payload), text=True,
                       capture_output=True, env=env, check=False)
        self.write(path, content)

    def commit(self, msg):
        self._git("add", "-A")
        self._git("commit", "-q", "-m", msg)
        return self._git("rev-parse", "HEAD").strip()

    def push(self):
        self._git("push", "-q", "origin", "main")
        # 模拟远端跟踪: scan 会 fetch origin。本地已是最新,fetch 后 origin/main 对齐
        self._git("fetch", "-q", "origin")
        # 设 origin/HEAD 让 trunk_ref 找得到
        self._run("git", "remote", "set-head", "origin", "main", cwd=self.repo)

    def scan(self, since_days=14):
        env = dict(os.environ, AI_METRICS_DB=self.db)
        return subprocess.run(
            [sys.executable, os.path.join(ROOT, "ai_metrics.py"),
             "scan", "--repo", self.repo, "--since-days", str(since_days)],
            capture_output=True, text=True, env=env, check=False)

    def retention(self, ages):
        env = dict(os.environ, AI_METRICS_DB=self.db)
        return subprocess.run(
            [sys.executable, os.path.join(ROOT, "ai_metrics.py"),
             "retention", "--repo", self.repo, "--ages", *map(str, ages)],
            capture_output=True, text=True, env=env, check=False)

    # ---- 查询数据库 ----
    def q1(self, sql, *p):
        c = sqlite3.connect(self.db)
        r = c.execute(sql, p).fetchone()
        c.close()
        return r

    def commits_ai(self):
        return self.q1("SELECT COALESCE(SUM(total_added),0), COALESCE(SUM(ai_added),0) "
                       "FROM commits")

    def cleanup(self):
        shutil.rmtree(self.dir, ignore_errors=True)


def record(idx, name, passed, detail):
    RESULTS.append((idx, name, passed, detail))
    mark = "✔ PASS" if passed else "✘ FAIL"
    print(f"  [{mark}] 场景{idx}: {name}")
    print(f"           {detail}")


# 一段足够长的"非平凡"AI 代码,行数可控
def ai_block():
    return (
        "export function calcDiscount(price, vipLevel) {\n"
        "  if (typeof price !== 'number' || price < 0) {\n"
        "    throw new Error('price must be a non-negative number');\n"
        "  }\n"
        "  const rates = { 1: 0.95, 2: 0.9, 3: 0.85 };\n"
        "  const rate = rates[vipLevel] || 1;\n"
        "  return Math.round(price * rate * 100) / 100;\n"
        "}\n"
    )
# 非平凡行(归一化后>=6字符): 第1/2/3/5/6/7行 = 6 行
# 平凡行: '}' (第4行) 和结尾 '}' = 2 行,会被 is_trivial 过滤
AI_BLOCK_NONTRIVIAL = 6


# ===========================================================================
# 场景 1: 纯 AI 提交 —— 全部非平凡 AI 行应被归因
# ===========================================================================
def scenario_1():
    s = Scenario(1, "纯AI提交-全归因")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        s.ai_write("src/discount.js", ai_block())
        s.commit("feat: discount")
        s.push()
        s.scan()
        total, ai = s.commits_ai()
        ok = (ai == AI_BLOCK_NONTRIVIAL)
        record(1, "纯AI提交-全归因", ok,
               f"主干新增 {total} 行, AI 归因 {ai} 行 (预期 AI={AI_BLOCK_NONTRIVIAL}, "
               f"含 seed 1 行 + 代码 8 行, 2 平凡行被过滤)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 2: 纯人工提交 —— AI 入库必须为 0(零误判)
# ===========================================================================
def scenario_2():
    s = Scenario(2, "纯人工提交-零误判")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        # 人手写,不经过 hook
        s.write("src/human.js",
                "export const VERSION = '2.0.0';\n"
                "export function humanMade(a, b) {\n"
                "  return a * b + 42;\n"
                "}\n")
        s.commit("feat: human code")
        s.push()
        s.scan()
        total, ai = s.commits_ai()
        ok = (ai == 0)
        record(2, "纯人工提交-零误判", ok,
               f"主干新增 {total} 行, AI 归因 {ai} 行 (预期 AI=0, 人写代码不应被误判)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 3: 人机混合 —— 只算 AI 部分
# ===========================================================================
def scenario_3():
    s = Scenario(3, "人机混合提交")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        s.ai_write("src/m.js", ai_block())          # AI: 6 非平凡行
        s.append("src/m.js",                         # 人追加 2 非平凡行
                 "export const TAX = 0.06; // human\n"
                 "export const CURRENCY = 'CNY'; // human\n")
        s.commit("feat: mixed")
        s.push()
        s.scan()
        total, ai = s.commits_ai()
        ok = (ai == AI_BLOCK_NONTRIVIAL)
        record(3, "人机混合提交", ok,
               f"AI 归因 {ai} 行 (预期 {AI_BLOCK_NONTRIVIAL}; 人写的 2 行 TAX/CURRENCY 不应计入)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 4: 平凡行过滤 —— 大量括号/空行不应被算作 AI
# ===========================================================================
def scenario_4():
    s = Scenario(4, "平凡行过滤")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        # 一段几乎全是平凡行的 AI 代码
        s.ai_write("src/trivial.js",
                   "function f() {\n"      # 非平凡
                   "  {\n"                  # 平凡
                   "    }\n"                # 平凡
                   "  }\n"                  # 平凡
                   "}\n"                    # 平凡
                   "\n"                     # 空行
                   ");\n")                  # 平凡
        s.commit("feat: trivial heavy")
        s.push()
        s.scan()
        total, ai = s.commits_ai()
        # 只有 "function f() {" 一行非平凡
        ok = (ai == 1)
        record(4, "平凡行过滤", ok,
               f"AI 归因 {ai} 行 (预期 1; 仅 'function f() {{' 非平凡, 其余括号/空行被过滤)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 5: 格式化鲁棒性 —— 提交前缩进/空白被改,仍应匹配
# ===========================================================================
def scenario_5():
    s = Scenario(5, "格式化后仍匹配")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        s.ai_write("src/fmt.js", ai_block())
        # 模拟 Prettier: 把所有 2 空格缩进变 4 空格 + 行尾加空格
        content = s.read("src/fmt.js")
        reformatted = "\n".join(
            ("    " + ln.lstrip()) if ln.strip() else ln
            for ln in content.split("\n"))
        s.write("src/fmt.js", reformatted)
        s.commit("feat: formatted")
        s.push()
        s.scan()
        total, ai = s.commits_ai()
        ok = (ai == AI_BLOCK_NONTRIVIAL)
        record(5, "格式化后仍匹配", ok,
               f"AI 归因 {ai} 行 (预期 {AI_BLOCK_NONTRIVIAL}; 归一化应吸收缩进/空白变化)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 6: 内容改写 —— AI 行被人改了内容,应判为人写(不再归因)
# ===========================================================================
def scenario_6():
    s = Scenario(6, "内容改写后不归因")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        s.ai_write("src/rw.js", ai_block())
        # 人把其中两行的实际内容改掉(非空白改动)
        content = s.read("src/rw.js")
        content = content.replace(
            "  const rates = { 1: 0.95, 2: 0.9, 3: 0.85 };",
            "  const rates = { 1: 0.8, 2: 0.7, 3: 0.6, 4: 0.5 };")  # 改写
        content = content.replace(
            "  return Math.round(price * rate * 100) / 100;",
            "  return parseFloat((price * rate).toFixed(2));")       # 改写
        s.write("src/rw.js", content)
        s.commit("feat: rewritten")
        s.push()
        s.scan()
        total, ai = s.commits_ai()
        # 6 非平凡行中 2 行被改写 → 应只归因 4 行
        ok = (ai == AI_BLOCK_NONTRIVIAL - 2)
        record(6, "内容改写后不归因", ok,
               f"AI 归因 {ai} 行 (预期 {AI_BLOCK_NONTRIVIAL-2}; 被改写的 2 行应判为人写)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 7: 行位置移动 —— 留存 blame 应仍能追到原 commit
# ===========================================================================
def scenario_7():
    s = Scenario(7, "行移动后留存仍识别")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        s.ai_write("src/mv.js", ai_block())
        sha = s.commit("feat: ai")
        s.push()
        s.scan()
        _, ai = s.commits_ai()
        # 人在文件顶部插入若干行 → AI 代码整体下移,但内容不变
        content = s.read("src/mv.js")
        s.write("src/mv.js",
                "// header comment line 1\n"
                "// header comment line 2\n"
                "import x from 'x';\n" + content)
        s.commit("chore: add header (shifts ai code down)")
        s.push()
        r = s.retention([0])
        row = s.q1("SELECT ai_total, ai_alive FROM retention_checks")
        ok = row and row[0] == ai and row[1] == ai  # 全部仍存活
        record(7, "行移动后留存仍识别", bool(ok),
               f"留存 {(row[1] if row else '-')}/{(row[0] if row else '-')} (预期全部存活={ai}; blame 应追踪到行号偏移)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 8: 重复 scan —— 幂等,不重复计数
# ===========================================================================
def scenario_8():
    s = Scenario(8, "重复scan幂等")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        s.ai_write("src/idem.js", ai_block())
        s.commit("feat: ai")
        s.push()
        s.scan()
        _, ai1 = s.commits_ai()
        s.scan(); s.scan()                 # 再扫两次
        _, ai2 = s.commits_ai()
        ncommits = s.q1("SELECT COUNT(*) FROM commits")[0]
        ok = (ai1 == ai2 == AI_BLOCK_NONTRIVIAL)
        record(8, "重复scan幂等", ok,
               f"首次 AI={ai1}, 三次后 AI={ai2}, commit 记录数={ncommits} "
               f"(预期值不变, sha 唯一约束防重复)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 9: merge commit —— 应被跳过,不双算
# ===========================================================================
def scenario_9():
    s = Scenario(9, "merge_commit跳过")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        # 建分支写 AI 代码
        s._git("checkout", "-q", "-b", "feature")
        s.ai_write("src/feat.js", ai_block())
        s.commit("feat: on branch")
        # 回主干,制造一个真正的 merge commit(--no-ff)
        s._git("checkout", "-q", "main")
        s.write("other.txt", "main side\n"); s.commit("main: other")
        s._git("merge", "--no-ff", "-q", "feature", "-m", "Merge branch 'feature'")
        s.push()
        s.scan()
        # merge commit 被 --no-merges 跳过;feature 上的原始 commit 才被算。
        # AI 行只应被算一次(在 feature 那个 commit 上)
        _, ai = s.commits_ai()
        merge_in_db = s.q1("SELECT COUNT(*) FROM commits WHERE total_added=0 AND ai_added=0")
        ok = (ai == AI_BLOCK_NONTRIVIAL)
        record(9, "merge_commit跳过", ok,
               f"AI 归因 {ai} 行 (预期 {AI_BLOCK_NONTRIVIAL}; merge commit 不应导致双算)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 10: 时间窗外旧指纹 —— 编辑发生在 commit 之后 / 超 45 天,不匹配
# ===========================================================================
def scenario_10():
    s = Scenario(10, "时间窗外不匹配")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        # 让 hook 记录的指纹时间戳 = 当前+1天(即"未来"编辑,晚于 commit)
        s.ai_edit("src/late.js", "",  # 用 edit 触发,便于打 ts_offset
                  "")  # 占位,下面真正写
        # 直接用 write 触发并把时间推到未来
        import json
        payload = {"session_id": "s10", "cwd": s.repo,
                   "hook_event_name": "PostToolUse", "tool_name": "Write",
                   "tool_input": {"file_path": os.path.join(s.repo, "src/late.js"),
                                  "content": ai_block()}}
        subprocess.run([sys.executable, os.path.join(ROOT, "hook/ai_edit_hook.py")],
                       input=json.dumps(payload), text=True, capture_output=True,
                       env=dict(os.environ, AI_METRICS_DB=s.db), check=False)
        s.write("src/late.js", ai_block())
        # 把所有未匹配指纹的时间推到 +2 天后(晚于即将创建的 commit + 超出 skew)
        conn = sqlite3.connect(s.db)
        conn.execute("UPDATE line_hashes SET created_ts = created_ts + ?",
                     (2 * 86400,))
        conn.commit(); conn.close()
        s.commit("feat: ai but edit ts in future")
        s.push()
        s.scan()
        _, ai = s.commits_ai()
        ok = (ai == 0)
        record(10, "时间窗外不匹配", ok,
               f"AI 归因 {ai} 行 (预期 0; 编辑时间晚于 commit 超出 10 分钟容差, 不应匹配)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 11: AI 行被删 —— 留存判为不存活
# ===========================================================================
def scenario_11():
    s = Scenario(11, "删除后留存归零")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        s.ai_write("src/del.js", ai_block())
        s.commit("feat: ai")
        s.push()
        s.scan()
        _, ai = s.commits_ai()
        # 人删掉整个文件
        os.remove(os.path.join(s.repo, "src/del.js"))
        s.commit("chore: remove ai file")
        s.push()
        s.retention([0])
        row = s.q1("SELECT ai_total, ai_alive FROM retention_checks")
        ok = row and row[0] == ai and row[1] == 0
        record(11, "删除后留存归零", bool(ok),
               f"留存 {(row[1] if row else '-')}/{(row[0] if row else '-')} (预期存活 0; 文件被删, AI 行应判为不存活)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 12: AI 行原样保留 —— 留存判为存活
# ===========================================================================
def scenario_12():
    s = Scenario(12, "保留则留存100%")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        s.ai_write("src/keep.js", ai_block())
        s.commit("feat: ai")
        s.push()
        s.scan()
        _, ai = s.commits_ai()
        # 啥也不改,只在别处加无关文件
        s.write("README.md", "# project\n"); s.commit("docs: readme")
        s.push()
        s.retention([0])
        row = s.q1("SELECT ai_total, ai_alive FROM retention_checks")
        ok = row and row[0] == ai and row[1] == ai
        record(12, "保留则留存100%", bool(ok),
               f"留存 {(row[1] if row else '-')}/{(row[0] if row else '-')} (预期全部存活; 代码未动)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 13: 纯重命名 —— 文件改名但内容不变,留存应仍为 100%
# ===========================================================================
def scenario_13():
    s = Scenario(13, "重命名后留存保留")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        s.ai_write("src/old_name.js", ai_block())
        s.commit("feat: ai")
        s.push()
        s.scan()
        _, ai = s.commits_ai()
        # 人把文件改名(git mv,内容不变)
        s._git("mv", "src/old_name.js", "src/new_name.js")
        s.commit("refactor: rename file")
        s.push()
        s.retention([0])
        row = s.q1("SELECT ai_total, ai_alive FROM retention_checks")
        ok = row and row[0] == ai and row[1] == ai
        record(13, "重命名后留存保留", bool(ok),
               f"留存 {(row[1] if row else '-')}/{(row[0] if row else '-')} "
               f"(预期全部存活={ai}; 改名后应追踪到新路径, 不应误判为不存活)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 14: 重命名 + 删部分行 —— 改名同时删掉 2 行 AI 代码,留存应为 总数-2
# ===========================================================================
def scenario_14():
    s = Scenario(14, "重命名加删行")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        s.ai_write("src/a.js", ai_block())
        s.commit("feat: ai")
        s.push()
        s.scan()
        _, ai = s.commits_ai()
        # 先改名
        s._git("mv", "src/a.js", "src/b.js")
        # 再在新文件里删掉 2 行 AI 代码
        content = s.read("src/b.js")
        content = content.replace("  const rates = { 1: 0.95, 2: 0.9, 3: 0.85 };\n", "")
        content = content.replace("  const rate = rates[vipLevel] || 1;\n", "")
        s.write("src/b.js", content)
        s.commit("refactor: rename and trim")
        s.push()
        s.retention([0])
        row = s.q1("SELECT ai_total, ai_alive FROM retention_checks")
        ok = row and row[0] == ai and row[1] == ai - 2
        record(14, "重命名加删行", bool(ok),
               f"留存 {(row[1] if row else '-')}/{(row[0] if row else '-')} "
               f"(预期存活={ai-2}; 改名后仍能 blame, 删掉的 2 行判为不存活)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 15: 文件排除 —— 锁文件/构建目录的 AI 编辑不应计入归因
# ===========================================================================
def scenario_15():
    s = Scenario(15, "排除锁文件与构建目录")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        # AI 写一个正常源码文件(应计入)
        s.ai_write("src/real.js", ai_block())
        # AI 写一个锁文件 + 一个 dist 构建产物(都应被排除)
        s.ai_write("package-lock.json",
                   '{\n  "name": "demo",\n  "version": "1.0.0",\n'
                   '  "dependencies": { "lodash": "4.17.21" }\n}\n')
        s.ai_write("dist/bundle.js",
                   "export function generatedThing(a, b) {\n  return a + b + 1;\n}\n")
        s.commit("feat: real + lockfile + dist")
        s.push()
        s.scan()
        total, ai = s.commits_ai()
        # 只有 src/real.js 的 6 非平凡行应被归因;lock 和 dist 完全不计
        ok = (ai == AI_BLOCK_NONTRIVIAL)
        record(15, "排除锁文件与构建目录", ok,
               f"AI 归因 {ai} 行 (预期 {AI_BLOCK_NONTRIVIAL}; "
               f"package-lock.json 与 dist/ 应被排除,不计入)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 16: 平凡行阈值对齐官方(>3字符且非纯标点)
# ===========================================================================
def scenario_16():
    s = Scenario(16, "官方阈值>3字符")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        # 一段含 4-5 字符短行的 Python 代码
        # 有实质内容的短行(应计入): pass / x = 0 / break / i = 1
        # 纯标点行(应排除): 单独的 } 、 ): 之类
        s.ai_write("svc.py",
                   "def handle(items):\n"        # 计入(长)
                   "    total = 0\n"             # 计入
                   "    for it in items:\n"      # 计入
                   "        if it < 0:\n"        # 计入
                   "            x = 0\n"         # 计入(5字符,旧规则会丢!)
                   "        total = total + it\n"  # 计入
                   "    return total\n")          # 计入
        s.commit("feat: handler")
        s.push()
        s.scan()
        total, ai = s.commits_ai()
        # 7 行全是有实质内容的非平凡行(seed 的 'x' 是 1 字符被丢)
        # 关键: 'x = 0'(5字符)在旧 <6 规则下会被丢,新 >3 规则下应计入
        ok = (ai == 7)
        record(16, "官方阈值>3字符", ok,
               f"AI 归因 {ai} 行 (预期 7; 含 'x = 0' 等 4-5 字符短行, "
               f"旧规则会漏算,官方>3规则应全部计入)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 17: 21天时间窗(对齐官方)—— 超过 21 天的旧编辑不应被归因
# ===========================================================================
def scenario_17():
    s = Scenario(17, "21天窗口外不归因")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        s.ai_write("src/old.js", ai_block())
        # 把这批指纹的时间往前推到 22 天前(超出 21 天窗口)
        import sqlite3 as _sq
        conn = _sq.connect(s.db)
        conn.execute("UPDATE line_hashes SET created_ts = created_ts - ?",
                     (22 * 86400,))
        conn.commit(); conn.close()
        s.commit("feat: ai written 22 days ago")
        s.push()
        s.scan()
        _, ai = s.commits_ai()
        ok = (ai == 0)
        record(17, "21天窗口外不归因", ok,
               f"AI 归因 {ai} 行 (预期 0; 编辑发生在 commit 前 22 天,超出 21 天窗口应排除)")
    finally:
        s.cleanup()


# ===========================================================================
# 场景 18: 21天窗口内 —— 20天前的编辑应正常归因(边界内侧验证)
# ===========================================================================
def scenario_18():
    s = Scenario(18, "21天窗口内正常归因")
    try:
        s.write("seed.txt", "x\n"); s.commit("seed")
        s.ai_write("src/recent.js", ai_block())
        import sqlite3 as _sq
        conn = _sq.connect(s.db)
        conn.execute("UPDATE line_hashes SET created_ts = created_ts - ?",
                     (20 * 86400,))   # 20 天前,仍在窗口内
        conn.commit(); conn.close()
        s.commit("feat: ai written 20 days ago")
        s.push()
        s.scan()
        _, ai = s.commits_ai()
        ok = (ai == AI_BLOCK_NONTRIVIAL)
        record(18, "21天窗口内正常归因", ok,
               f"AI 归因 {ai} 行 (预期 {AI_BLOCK_NONTRIVIAL}; 编辑在 commit 前 20 天,窗口内应归因)")
    finally:
        s.cleanup()


# ===========================================================================
def main():
    print("=" * 70)
    print("AI LOC 度量方案 —— 健壮性 & 准确度测试套件 (12 场景)")
    print("=" * 70)
    groups = [
        ("A 组:准确度", [scenario_1, scenario_2, scenario_3, scenario_4]),
        ("B 组:格式化与改写鲁棒性", [scenario_5, scenario_6, scenario_7]),
        ("C 组:防双算 / 幂等 / 边界", [scenario_8, scenario_9, scenario_10, scenario_17, scenario_18]),
        ("D 组:留存准确度", [scenario_11, scenario_12, scenario_13, scenario_14]),
        ("E 组:文件排除", [scenario_15]),
        ("F 组:平凡行阈值对齐官方", [scenario_16]),
    ]
    for title, fns in groups:
        print(f"\n【{title}】")
        for fn in fns:
            try:
                fn()
            except Exception as e:
                import traceback
                record(fn.__name__, fn.__name__, False,
                       f"异常: {e}\n{traceback.format_exc()[-300:]}")

    print("\n" + "=" * 70)
    passed = sum(1 for *_, ok, _ in [(r[0], r[1], r[2], r[3]) for r in RESULTS] if ok)
    total = len(RESULTS)
    print(f"准确度汇总: {passed}/{total} 场景通过")
    print("=" * 70)
    if passed < total:
        print("\n未通过场景(需关注):")
        for idx, name, ok, detail in RESULTS:
            if not ok:
                print(f"  ✘ 场景{idx} {name}: {detail}")
        sys.exit(1)
    else:
        print("\n全部场景通过 ✔ 方案在测试覆盖范围内表现符合预期。")


if __name__ == "__main__":
    main()