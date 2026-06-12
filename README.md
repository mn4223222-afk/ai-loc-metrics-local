# AI LOC Metrics(本地版)—— 零服务器、零运维的三指标 POC

**适用场景**:你是前端开发,暂时没有公司 GitLab 权限、不会/不想碰 Linux 服务器,
但想先在**自己的 GitHub 仓库**上跑通"产出量 → 入库量 → 留存量"完整链路,
验证可行性、攒出真实数据,之后再迁移到公司环境。

**只需要**:你自己的电脑 + Python 3.8+ + git。不需要 Docker、不需要服务器、
**不需要 GitHub Token**(GitHub 只是远端,`git fetch` 后所有 merge 进 main 的
commit 都在你本地的 `origin/main` 里,全部分析在本地完成)。

```
Claude Code ──PostToolUse hook──▶ ~/.ai-metrics/metrics.db (SQLite)
                                          ▲
GitHub(你的仓库)                          │ 哈希匹配
   │ PR merge 进 main                     │
   └─ git fetch ─▶ 本地 origin/main ──▶ ai_metrics.py scan / retention / report
```

三指标口径(与服务器版/Anthropic 官方 Contribution metrics 同思路):

| 指标 | 定义 | 命令 |
|---|---|---|
| ① 产出量 | Claude Code 写入工作区的行数 | hook 自动记录 |
| ② 入库量 | 进入 `origin/main` 的新增行中归因到 AI 的行数(行哈希匹配) | `scan` |
| ③ 留存量 | 入库的 AI 行在 T+N 天仍存活于主干(git blame 判定) | `retention` |

---

## 第 1 步:安装 hook(3 分钟)

```bash
# 1. 放置 hook 脚本
mkdir -p ~/.claude/hooks
cp hook/ai_edit_hook.py ~/.claude/hooks/
```

编辑 `~/.claude/settings.json`(没有就新建),合并进 hooks 配置:

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "Edit|MultiEdit|Write|NotebookEdit",
        "hooks": [
          { "type": "command", "command": "python3 ~/.claude/hooks/ai_edit_hook.py", "timeout": 10 }
        ]
      }
    ]
  }
}
```

> Windows 用户:command 改成 `python %USERPROFILE%\.claude\hooks\ai_edit_hook.py`,
> 数据库会落在 `%USERPROFILE%\.ai-metrics\metrics.db`。

## 第 2 步:验证 hook 生效(2 分钟)

在你任意一个 GitHub 项目目录里启动 `claude`,让它随便改点代码,然后:

```bash
sqlite3 ~/.ai-metrics/metrics.db \
  "SELECT datetime(ts,'unixepoch','localtime'), repo_key, file_path, tool,
          lines_added, lines_removed FROM edits ORDER BY id DESC LIMIT 5;"
```

能看到记录 = 指标①链路通。(没装 sqlite3 命令也无妨,直接跳到第 4 步用 report 看。)
会话里按 `Ctrl-R` 可以看到 hook 的执行记录。

## 第 3 步:日常使用(你的真实工作流,不用改变任何习惯)

1. 用 Claude Code 正常开发(hook 在后台静默记录);
2. 正常 `git commit` → push → 在 GitHub 上提 PR → merge 进 main
   (squash / merge / rebase 三种合并方式都支持);
3. **任意时刻**在项目目录里跑归因(建议每天或每次 merge 后):

```bash
python3 /path/to/ai_metrics.py scan          # 默认扫近 14 天
```

输出形如:
```
  076b78197b  +10    -0     AI入库 6 ◀ AI
```

## 第 4 步:留存分析与报表

```bash
# 留存检查(到期的 commit 才会被检查;首次演示可用 --ages 0 立即验证链路)
python3 /path/to/ai_metrics.py retention --ages 7 30 90

# 三指标汇总
python3 /path/to/ai_metrics.py report --days 30
# === AI 编码三指标(近 30 天) ===
# ① 产出量  AI 写入 +9 / -0 行,1 个会话
# ② 入库量  主干新增 13 行,其中 AI 6 行(AI占比 46.2%,产出→入库转化 66.7%)
# ③ 留存量  T+7天: 4/6 行存活(留存率 66.7%)

# 喂给你的 Vue3 看板:
python3 /path/to/ai_metrics.py report --json
```

建议把 scan+retention 挂成本地定时(macOS 用 launchd / crontab,
Windows 用任务计划程序),或干脆每天手动跑一次——单人数据量,秒级完成。

## 自测(改完代码必跑)

```bash
python3 run_e2e_test.py
# 10 项断言,完整模拟: hook → 混合提交 → scan 归因 → 人删 AI 代码 → blame 留存 → report
```

---

## 口径细节(对外讲数据时的"防拷问"要点)

与服务器版一致,重点重申:

1. **入库分母含主干全部新增行**(包括纯人写的 commit)——所以"AI 占比"才是
   真正的 AI Share of Committed Code,与 Cursor/Qoder 口径对齐;
2. **平凡行(归一化后 <6 字符)不归因**:`});`、`}` 等不算 AI,口径保守;
3. **人改过的 AI 行算人写**(行哈希精确匹配,改一处即不匹配)。Anthropic 官方
   用的是"重写超 20% 不归因"的模糊版本,我们的更严格;
4. **留存判定**:行被改或删 = 不存活;仅空白/缩进调整 = 存活(blame -w);
5. **merge commit 自动跳过**(--no-merges),squash merge 在 main 上是普通
   commit,正常统计;重复 scan 幂等(sha 唯一约束);
6. **限于你自己的提交**:别人 merge 进 main 的代码会进分母(主干总新增),
   不会进分子(没有对应哈希)——多人仓库下"AI 占比"会被稀释,单人仓库无此问题。
   汇报时如需"个人口径",report 的 merge_rate_vs_produced(产出→入库转化率)
   不受他人提交影响,更适合个人 POC;
7. **lock 文件**:`package-lock.json` 等若由 Claude Code 的 Bash 跑 npm install
   生成,不经过 Edit/Write 工具,天然不计产出;但若进了 commit 会撑大入库分母。
   在多 lock 文件项目建议 scan 前后心里有数(v2 可加排除清单,Anthropic 官方
   也是排除 lock/generated 文件的)。

## 之后怎么迁移到公司环境

这套本地版与之前的服务器版(GitLab webhook + Postgres)**口径与核心算法完全相同**
(归一化哈希、diff 解析、blame 判定是同一份逻辑)。等你拿到公司 GitLab 权限:
- 数据汇报层面:本地版攒下的数据就是你方案评审时的真实 POC 证据;
- 技术迁移层面:hook 从"写 SQLite"换回"POST 服务端"(服务器版已就绪),
  scan 的本地 git 扫描换成 GitLab webhook + Diff API,其余不变。

---

**最后更新**: 2026-06-12 | 欢迎反馈和改进建议
