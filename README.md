# pragent

**通用 spec-driven 项目的装配契约评审工具**,把 LLM 跨模型评审 + 静态 caller 分析组合起来,**完全外置**调用,不修改目标项目任何配置。

适用语言:C / C++ / Go / Python / Java / Rust / ... —— 凡是有 `src/` + `tests/` 二分目录布局、用 spec 文档驱动开发、能在 git 仓库中跑的项目都能用。源码目录、测试目录、关键词都可由环境变量定制。

**只解决两件事**:

1. **跨模型评审** —— 如果目标项目代码主要由某一家模型(如 Claude)生成,用 DeepSeek 做第三方意见,降低自审盲区。
2. **装配契约检查** —— 解决"spec 任务全打勾 + IT 全过 ≠ 生产链路真在跑"这一失败模式。

---

## 为什么不直接用 CodeRabbit/pr-agent

它们解决不了**装配 gap**(典型场景):

> spec 列了 60+ 个 task,全部打 done;集成测试全过;但端到端跑一遍发现没有任何副作用 ——
> 因为新增的 `*AdapterRegister` / `*Init` 函数仅在测试 SetUp 中被调用,生产入口没人接;
> `*Run()` 是空骨架(只有 `CheckPrereq + return OK`,从未真正调算法库);
> 持久化用的 `*DAO Insert` 写了但业务流程里没人调。

CodeRabbit 看不到这种问题,因为它只看 diff 不 grep 代码库的 caller 分布。本工具:

- **确定性预分析**:`git grep` 数 `src/` vs `tests/` 的 caller,识别 `TEST-ONLY` / `ORPHAN` 符号
- **延期标记 vs spec 对账**:扫源码里 `T-XX 暂未` / `P\d 范围` / `留待后续` 与 spec 中的 task ID 交叉验证
- **空骨架检测**:启发式找形如 `*Run(ctx, outResult)` 但函数体只 `CheckRunPrereq + return OK` 的伪实现
- **历史失败模式自动注入**:`postmortem` / `gap` / `lesson` / `retro` 名字的 spec 文档自动作为 prompt 上下文

---

## 安装

### 1. 系统依赖

```bash
pip install --user openai
# git 与 jq(可选)目标项目通常已装
```

### 2. clone 本仓库

```bash
git clone <pragent-repo> ~/code/pragent
```

### 3. 配置 DeepSeek API Key

```bash
export REVIEW_API_KEY="sk-xxxxx"   # DeepSeek API Key,加到 ~/.bashrc / ~/.zshrc
```

**不需要**修改目标项目的任何配置(`.claude/settings.json` / `.gitignore` / `.git/hooks` 等都不动)。

---

## 使用

### 本地模式(评审当前工作分支)

```bash
cd ~/code/your-project
~/code/pragent/review.sh
```

diff = `$BASE_BRANCH...HEAD`(默认 base 是 `origin/main`)。

### PR 模式(评审已提交的 PR/MR)

```bash
cd ~/code/your-project                                    # cwd 必须是该 PR 仓库的本地 clone
~/code/pragent/review.sh https://github.com/team/proj/pull/42
~/code/pragent/review.sh https://gitcode.com/team/proj/merge_requests/13
```

### 单 commit 模式

只评审某个 commit 的改动(diff = `<commit>^..<commit>`):

```bash
~/code/pragent/review.sh 88e436ff                  # 短或长 SHA 都行
~/code/pragent/review.sh HEAD~3                    # 也支持 HEAD~N / 分支名 / 标签
```

适合场景:逐个 commit 查 wiring gap、重要改动单独留档评审记录。

### 范围模式

```bash
~/code/pragent/review.sh feature/foo...feature/bar       # 三点(默认):自分叉点起
~/code/pragent/review.sh 88e436ff..f1a8f13f              # 两点:线性 commit 区间
~/code/pragent/review.sh origin/main..my-branch          # 类似本地模式但端点显式
```

注:内部 git diff 始终使用三点(`...`)语义,所以两点写法实际效果与三点等同。

### 全项目模式

扫描**整个代码库当前快照**的装配契约缺口(不是看某次改动,而是看现在这个状态有没有积累的 wiring gap):

```bash
cd ~/code/your-project
~/code/pragent/review.sh --full
# 或
~/code/pragent/review.sh --full-project
```

适合场景:
- **接手新项目**:第一次入库,先扫一遍整体健康度
- **大版本前**:发布前找有没有"看上去都做了但其实没接通"的遗留
- **季度体检**:几个月没看的代码库可能积累了 dead-code / orphan symbols

行为细节:
- **跳过 Layer 3** —— 通用语义评审在全代码库上不实用(diff 几十 MB,LLM 看不完)
- **Layer 4 跑全量** —— 扫所有 `src/include/lib/...` 下的 `*Register/*Bind/*Init/*Run/*Insert/...` 函数,数 caller 分布、找延期标记、检测空骨架
- 内部用 `git diff <empty-tree>..HEAD` 取得"整个仓库当前内容"作为虚拟 diff,这样现有预分析代码零改动复用
- 实测在中型项目(~1200 文件)上能识别 500+ 装配类符号、近百条 TODO 标记

**预期产出**:`spec-check.json` 里的 `wiring_gaps` 列表会比较长;LLM 会按"是否真孤立"还是"合理对外暴露(库函数/插件接口)"分类,你拿去**逐条人工过一遍**,真孤立的就是历史装配缺口。

脚本会:
1. 解析 URL 得到 `owner/repo/number/host`
2. `git fetch origin pull/42/head` 或 `merge-requests/13/head`,存到 `refs/pragent/<host>/<owner>/<repo>/<n>`
3. 用该 ref 作为 HEAD,跑 Layer 3 + Layer 4
4. caller 计数搜 **PR head 的 tree**(`git grep <ref>`),不依赖你当前工作分支的内容

支持平台:GitHub / GitLab / GitCode(GitLab-based)/ Gitee。自托管实例可用 `PR_REFSPEC` 覆盖。

### 产物

落到 `~/code/pragent/runs/<project>/<sha>-<timestamp>/`(PR 模式目录名前缀 `pr-<n>-`):

- `review-report.md` —— DeepSeek 跨模型评审报告
- `review-report.json` —— 结构化数据
- `spec-check.json` —— 装配契约检查结果(`wiring_gaps[]` / `unfilled_defer_markers[]` / `task_review[]` / `preanalysis`)
- `pr-description.md` —— 自动组装的 PR 描述,本地模式可直接 `gh pr create --body-file`,PR 模式则是事后 review 总结

### 显式指定 spec(推荐)

`docs/design/specs/` 有几十篇时启发式可能选不准 —— 一个 PR 跨多个模块、或者多个 spec 文档共同支撑一个 task 时尤其明显。直接说清楚要审哪些:

```bash
# 单个 spec
SPEC_FILES=docs/design/specs/feature-x.md ~/code/pragent/review.sh

# 多个 spec —— 用逗号分隔,不要空格(空格会被 shell 当成新参数)
SPEC_FILES=docs/design/specs/feature-x.md,docs/design/specs/feature-x-postmortem.md \
  ~/code/pragent/review.sh

# 路径里有空格的话用引号包整个 SPEC_FILES 值
SPEC_FILES="docs/design/specs/foo bar.md,docs/design/specs/baz.md" \
  ~/code/pragent/review.sh

# PR 模式同样支持
SPEC_FILES=docs/design/specs/spec-a.md,docs/design/specs/spec-b.md \
  ~/code/pragent/review.sh https://github.com/team/proj/pull/42
```

行为规则:

- **路径相对于目标项目根目录**(`cwd`),例如 `docs/design/specs/foo.md`,不要写绝对路径
- **任意一个路径不存在**,该路径**只发警告**(`以下路径不存在已忽略: ...`),其余继续
- **全部路径都不存在** → 退化到启发式匹配;启发式也没命中才警告"无 spec 上下文"
- **`SPEC_FILES` 里的 spec 不会再被启发式过滤** —— 你指定几个就用几个,顺序保留
- **经验文档**(文件名含 `postmortem|gap|lesson|retro|review`)**会自动追加**作为 prompt 上下文,**不需要**显式塞进 `SPEC_FILES`
- DeepSeek 上下文上限:Layer 3 中 spec 总长 ≤20K、Layer 4 ≤30K 字符。挑 5 篇以上 spec 容易触发截断,够用就好

实际产物里能看到本次评审用了哪些 spec,见 `review-report.md` 顶部"审查依据 spec"块,以及 `spec-check.json:specs_reviewed[]` / `spec_selection_reason` 字段。

### 切换 base branch

```bash
BASE_BRANCH=origin/dev ~/code/pragent/review.sh
```

### 单独跑某一层(调试)

```bash
# 默认产物去 cwd;通过 REVIEW_OUTPUT_DIR 重定向
REVIEW_OUTPUT_DIR=/tmp/myreview python3 ~/code/pragent/tools/spec-compliance.py
```

---

## Layer 4 装配契约检查的产出

`spec-check.json` 关键字段示例:

```json
{
  "aligned": false,
  "summary": "存在 wiring gap:3 个 *AdapterRegister 仅在测试 SetUp 中被调用",
  "wiring_gaps": [
    {
      "pattern": "register_no_caller",
      "symbol": "FooModuleAdapterRegister",
      "evidence": "src/ 0 处 caller,tests/ 3 处(均在 SetUp)",
      "expected_caller_location": "main.c 或 init 阶段调用点",
      "severity": "critical"
    }
  ],
  "unfilled_defer_markers": [
    {
      "file": "src/foo/foo_runtime.c",
      "line": 251,
      "marker": "T-08 暂未把 ctx 接入 task pipeline",
      "missing_spec_task": "T-08 的 follow-up 在 spec 中不存在"
    }
  ],
  "task_review": [
    {
      "task_id": "T-31",
      "task_summary": "3 个 task 注册 + Scheduler 调度",
      "q1_src_caller": "否 - 仅测试 SetUp 调用 Register",
      "q2_observable_side_effect": "否 - 业务表无 INSERT 调用",
      "q3_it_via_public_api": "否 - IT 直接 stub 输入数组",
      "q4_phase_exit_e2e_assertion": "否 - exit 写'IT done + 覆盖率',无端到端硬指标",
      "verdict": "fail"
    }
  ],
  "preanalysis": {
    "callers": [...],         // 表 A:符号 caller 分布
    "defer_markers": [...],   // 表 B:延期标记对账
    "skeleton_runs": [...]    // 表 C:空骨架嫌疑
  }
}
```

---

## Claude Code 集成(可选)

把 `.claude/commands/spec-review.md` 复制到用户级:

```bash
mkdir -p ~/.claude/commands
cp ~/code/pragent/.claude/commands/spec-review.md ~/.claude/commands/
```

然后在任何 Claude Code 会话里说 `/spec-review`,Claude 会跑 `~/code/pragent/review.sh` 并解读产物。

**注意:不要把 `spec-review.md` 放进目标项目的 `.claude/commands/`** —— 这是个人工作流,不是团队约定。

---

## 环境变量

| 变量 | 必需 | 默认 | 说明 |
|---|---|---|---|
| `REVIEW_API_KEY` | ✅ | — | 评审用 API Key(目前指向 DeepSeek) |
| `DEEPSEEK_MODEL` | | `deepseek-chat` | DeepSeek 模型 |
| `BASE_BRANCH` | | `origin/main` | diff 的 base branch |
| `HEAD_REF` | | `HEAD` | diff 的 head ref;PR 模式自动设置 |
| `SPEC_FILES` | | — | 显式指定 spec(逗号分隔)绕过启发式 |
| `REVIEW_OUTPUT_DIR` | | `runs/<project>/<sha>-<ts>` | 产物目录(`review.sh` 默认会设置) |
| `PR_REFSPEC` | | — | 覆盖远程 PR refspec 推断(自托管 GitLab 等场景) |
| `REVIEW_HTTP_PROXY` | | — | 给 DeepSeek 调用单独指定 HTTP 代理(默认绕开系统代理) |
| `REVIEW_MAX_DIFF` | | `200000` (L3) / `150000` (L4) | diff 截断字符上限 |
| `REVIEW_MAX_SPEC` | | `50000` | spec 截断字符上限 |
| `REVIEW_MAX_LESSONS` | | `30000` | 经验文档(postmortem 等)截断上限 |
| `REVIEW_API_TIMEOUT` | | `300` | 单次 API 调用超时秒数(大 prompt 生成需 60-120s) |
| `REVIEW_SRC_ROOTS` | | `src,include,lib,internal,pkg,cmd,app,mcp,integration,demo` | 数 src/ caller 时扫的目录(逗号分隔) |
| `REVIEW_TEST_ROOTS` | | `tests,test,__tests__,spec,specs` | 测试目录(逗号分隔) |
| `REVIEW_PRIORITY_ORDER` | | (见 `_diff_utils.py`) | diff 截断重排时的目录优先级 |
| `REVIEW_SUSPICIOUS_SUFFIXES` | | `Register,Bind,Init,Run,Dispatch,Execute,...` | 装配类可疑函数名后缀 |
| `REVIEW_TRIVIAL_CALLS` | | (见 `spec-compliance.py`) | *Run 空骨架检测中视为"非业务"的函数/宏白名单 |

---

## 项目结构

```
review.sh                     # 唯一入口,从目标项目 cwd 调用
tools/
  ai-review.py                # Layer 3:DeepSeek 语义评审
  spec-compliance.py          # Layer 4:装配契约检查
  _spec_utils.py              # spec/经验文档发现 + 挑选
  _pr_utils.py                # PR/MR URL 解析 + git fetch ref
.claude/
  commands/spec-review.md     # 用户级 slash command 模板
runs/                         # 评审产物(gitignored)
docs/design/
  claude-code-c-review-pipeline.md  # 原始设计文档
CLAUDE.md                     # 给 Claude Code 的项目说明
```

---

## 设计原则

1. **不修改目标项目任何文件** —— 包括 `.claude/`、`.gitignore`、`.git/hooks`、源代码
2. **不重复目标项目已有检查** —— 编译、静态分析、测试等都由目标项目自己的 pre-commit / CI 跑,本工具不再重复
3. **不阻断 PR 创建** —— 给参考意见,合不合入用户决定
4. **跨模型评审优先** —— 由某一家模型写的代码,应由不同家族模型审,降低自审盲区
5. **装配契约是核心差异化** —— spec-driven 项目最容易踩"任务全打勾但生产没接通"的坑,通用 PR 评审工具看不到,本工具专攻

---

## 常见问题

**Q: 为什么不阻断 PR?**
目标项目通常已有 pre-commit / CI / 现成的 PR 评审工具等多重保障,**本工具是个人补充**,不是团队闸门。给参考意见即可,合不合入由用户判断。

**Q: 装配契约检查准吗?**
确定性预分析(caller 计数 / 延期标记对账)是 100% 准的;LLM 解读部分可能误判"骨架先行是计划内"。所以输出的 `wiring_gaps` 要逐条人工过一遍 —— 工具是辅助,不是审判。

**Q: 大 PR 怎么办?**
默认 diff 截断阈值已设到 150-200K 字符(对应 DeepSeek-V3 128K tokens 上下文窗口的 60-80%),一般 PR 完全够用。仍超阈值会按"src/include/tests > docs/"优先级智能截断 —— 不会出现"docs/ 把预算占光、LLM 没看到代码"那种字母序截断的坑。如果 PR 极大(500K+ 字符),可用 `REVIEW_MAX_DIFF=400000` 调高,代价只是单次 API 成本从 ¥0.1 涨到 ¥0.2。

**Q: spec 文件几十个,启发式选不准?**
用 `SPEC_FILES` 显式指定。

**Q: postmortem 文档会被误当作 spec 吗?**
不会。文件名含 `postmortem|gap|lesson|retro|review` 的会自动归类为"经验文档"挂到 prompt,不参与"实现 vs spec"对比。

**Q: 我系统装了 Clash/V2Ray(`ALL_PROXY=socks://...`),会不会和 DeepSeek 调用冲突?**
不会。脚本默认绕开所有系统代理(`trust_env=False`),DeepSeek 国内可直连。如果你确实需要让脚本走代理,设 `REVIEW_HTTP_PROXY=http://proxy:8080` 显式指定。SOCKS 代理需要 `pip install httpx[socks]` 且用 `socks5://` 或 `socks5h://` scheme。
