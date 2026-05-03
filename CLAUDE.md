# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 仓库定位

本仓库是一个**通用的、外置的代码评审工具**,服务于任意 spec-driven 开发项目(C/C++/Go/Python/Java/...)。**不修改目标项目的任何配置**,从目标项目根目录调用即可。

适用场景:目标项目已有完善的本地 / CI 检查链(pre-commit、CI、CodeRabbit、pr-agent 等),你需要在其之上额外加一道**跨模型 AI 评审 + 装配契约校验**,但不希望把工具配置搅进目标项目的协作约定里。

```
review.sh                     # 唯一入口,本地模式 & PR 模式都从这里进
tools/
  ai-review.py                # Layer 3:DeepSeek 跨模型语义评审
  spec-compliance.py          # Layer 4:装配契约检查(Wiring Gap 检测)
  _spec_utils.py              # 共享:spec/经验文档发现 + 挑选
  _pr_utils.py                # PR/MR URL 解析 + git fetch ref
.claude/
  commands/spec-review.md     # 用户级 slash command 模板(参考用)
runs/                         # 评审产物落地点(已 gitignore)
  <project>/<sha>-<ts>/       # 本地模式
  <project>/pr-<n>-<sha>-<ts>/# PR 模式
docs/design/
  claude-code-c-review-pipeline.md  # 原始设计文档(供溯源)
```

## 设计原则

1. **不修改目标项目任何文件**。目标项目通常已有自己的 `.claude/`、pre-commit、CI 等成熟配置 —— 我们的工具完全外置,只读不写。
2. **不重复目标项目已有的检查**。本工具不跑编译、不跑静态分析(cppcheck / clang-tidy / ruff / mypy / cmake+ASan 等),那些是目标项目自己 CI 与 pre-commit 的职责。
3. **聚焦两件事**:
   - **跨模型评审** —— 如果目标项目代码主要由某一家模型(如 Claude)生成,引入另一家(DeepSeek)做第三方意见,降低自审盲区。
   - **装配契约检查** —— spec-driven 开发的典型失败模式:任务列表打勾 + 测试全过 ≠ 生产链路真在跑。CodeRabbit / pr-agent 等通用工具不擅长此类问题(它们看不到代码库 caller 分布)。
4. **产物外置**。所有评审报告写到 `$PRAGENT_HOME/runs/<project>/<sha>-<ts>/`,**不在目标项目落任何文件**(目标项目根本无需 .gitignore 任何条目)。
5. **不阻断 PR 创建**。本工具是"参考意见"性质;最终是否合入由用户判断。无 PreToolUse hook、无 git pre-push hook。

## 两层评审流水线

- **Layer 3 —— AI 语义评审(`tools/ai-review.py`)**:DeepSeek `deepseek-chat`、`temperature=0`、`response_format=json_object`。结合相关 spec 评审 diff,产物 `review-report.md` + `review-report.json`。
- **Layer 4 —— 装配契约检查(`tools/spec-compliance.py`)**:专攻"spec 全打勾 ≠ 生产真在跑"。详见下节。

入口脚本为 `pre-pr-review.sh`,顺序执行四层、任一失败即中止。产物文件为 `review-report.md`、`review-report.json`、`spec-check.json`、`pr-description.md`。

## Layer 4 装配契约检查(`tools/spec-compliance.py`)细节

**核心假设**:LLM 看不到代码库,所以单凭 diff + spec 判断不出"新增的 `*Register` 函数有没有被生产代码调用"。脚本先做确定性预分析(ripgrep)把这个事实查清楚,再喂给 DeepSeek 解读。

**确定性预分析三张表**(`spec-compliance.py` 内的 `extract_added_symbols` / `count_callers` / `find_defer_markers` / `detect_skeleton_runs`):

- **表 A:可疑符号 caller 分布** —— 从 diff 抽取新增/修改的函数(名字含 `Register`/`Bind`/`Init`/`Run`/`Insert`/`Update`/`DAO`/`Audit`),用 `git grep` 数它在 `src/`、`include/`、`mcp/`、`integration/`、`demo/` 与 `tests/` 下的 caller 行数。`src=0 & test>0` → **TEST-ONLY**(典型 wiring gap);`src=0 & test=0` → **ORPHAN**(孤立)。
- **表 B:延期标记 vs spec task ID 对账** —— 在 diff 的源文件(`.c/.h/.cpp/.hpp/.py`,**不扫 `.md`** 避免文档里引用的代码片段被误判)中 grep `T-XX 暂未/留待/未接入/TODO/FIXME` 与 `P\d 范围` / `留待后续` / `暂未接入`,对每个标记交叉对账 spec 中是否存在同号 `T-XX` task。
- **表 C:Adapter Run 空骨架嫌疑** —— 找形如 `*Run(ctx, outResult)` 且函数体仅 `CheckRunPrereq + status=OK + return OK`、无业务函数调用的实现。

**DeepSeek 的 4 类必查模式**(prompt 中明示,引用上述三张表作证):
1. Register/Bind/Init 类函数无 src/ caller(参表 A 的 TEST-ONLY/ORPHAN)
2. Adapter Run 空骨架未接通算法库(参表 C)
3. 延期标记未回填到 spec(参表 B)
4. DAO/Insert/Update 等持久化函数无业务流程 caller(参表 A 的 ORPHAN)

**对每个识别出的 spec task 必答 4 问**:
1. task 产物是否在 `src/` (非 `tests/`) 里被调用?调用点 file:line?
2. 调用之后的副作用是否能在 SQLite 表 / 文件系统 / 外部系统里观测?
3. 验收 IT 是否只调公开 API + 查副作用,不依赖 SetUp 手工组装?
4. 该 task 所在 phase 的 exit criteria 是否含"端到端可观测"硬指标(如"DB 行数 ≥ N")?

**自动挂载经验文档**:`_spec_utils.py:discover_lesson_docs()` 扫描 `SPEC_ROOTS` 下文件名含 `postmortem|gap|lesson|retro|review` 的 md(每篇截断 4000 字符,合计上限 12000),作为"团队历史失败模式"喂给 prompt,让 AI 用同样的语言识别同类问题。

**`spec-check.json` 输出新增字段**:
- `wiring_gaps[]` —— `{pattern, symbol, evidence, expected_caller_location, severity}`
- `unfilled_defer_markers[]` —— `{file, line, marker, missing_spec_task}`
- `task_review[]` —— 每个 task 的 4 问答案 + verdict
- `preanalysis` —— 三张表的原始数据(callers/defer_markers/skeleton_runs)

**ripgrep 不可用时**:`count_callers` 优先用 `git grep`(目标项目是 git 仓库时),次选 `rg`,最后 fallback 到 `grep -rn`。

## 常用命令

```bash
# 本地模式:评审当前工作分支(diff = $BASE_BRANCH...HEAD)
cd ~/code/your-project
~/code/pragent/review.sh

# PR 模式:评审已提交的 PR/MR(diff = $BASE_BRANCH...<PR head>)
~/code/pragent/review.sh https://github.com/team/proj/pull/42
~/code/pragent/review.sh https://gitcode.com/team/proj/merge_requests/13

# 单 commit 模式:diff = <commit>^...<commit>
~/code/pragent/review.sh 88e436ff
~/code/pragent/review.sh HEAD~3

# 范围模式(两点 / 三点都支持,内部统一走三点)
~/code/pragent/review.sh 88e436ff..f1a8f13f
~/code/pragent/review.sh origin/main...my-feature

# 全项目模式(扫整个代码库的装配契约,跳过 Layer 3 通用语义评审)
~/code/pragent/review.sh --full
~/code/pragent/review.sh --full-project

# 单独跑某一层(REVIEW_OUTPUT_DIR 默认 cwd)
python3 ~/code/pragent/tools/ai-review.py
python3 ~/code/pragent/tools/spec-compliance.py

# 切换 base branch(默认 origin/main)
BASE_BRANCH=origin/dev ~/code/pragent/review.sh

# 显式指定本次 PR 对应的 spec(绕过启发式匹配)
SPEC_FILES=docs/design/specs/feature-x.md ~/code/pragent/review.sh
```

依赖:`python3` + `openai`、`git`(用于 `git diff` 与 `git grep` caller 计数)、`jq`(可选,用于 PR 描述渲染)。
**不再需要** cppcheck / clang-tidy / cmake / ruff / mypy(那些目标项目的 pre-commit 已在做)。

## 必须遵守的设计约束

- **由 DeepSeek 而非 Claude 执行 AI 评审。** 这是有意设计 —— 不同模型家族可以降低自审盲区。未经讨论不要切换为 Anthropic 模型。
- **Spec 上下文是核心差异化能力。** 「实现 vs 设计」的对齐校验是这套方案相对 CodeRabbit/Qodo 的独有价值。Spec 选择策略(`tools/_spec_utils.py`):
  - 候选根目录:`specs/`、`docs/specs/`、`docs/design/specs/`(任一存在即扫描)
  - 优先级 1:环境变量 `SPEC_FILES`(逗号分隔的相对路径)显式指定
  - 优先级 2:按改动文件 stem 与 spec 文件 stem 做子串匹配,选 top-3 最相关的 spec
  - 都不命中:警告"无 spec 上下文",此时:
    - **Layer 3** 退化为通用语义评审(失去"实现 vs 设计"对齐能力,只查内存安全/并发/边界等通用问题)
    - **Layer 4 不再整体跳过** —— 表 A(caller 分布)与表 C(空骨架)与 spec 无关,仍执行;表 B(延期标记)退化为只列标记不对账,`in_spec=None`。预分析三表全空才真正跳过 LLM 调用,否则带"无 spec 模式"提示喂给 LLM,继续查 wiring gap(只是 task_review/missing_requirements 等输出空数组)
  - `review-report.md` / `spec-check.json` 中始终记录本次实际使用的 spec 路径与选择策略
- **产物只能落 `$PRAGENT_HOME/runs/<project>/<sha>-<ts>/`**,绝不写到目标项目 cwd。Python 脚本通过 `REVIEW_OUTPUT_DIR` env var 控制,`review.sh` 负责设置。
- **不要在 pragent 仓库加 `.claude/settings.json` PreToolUse hook**。已删除 —— 任何 hook 都会与目标项目自有 hook 冲突。本工具不阻断 PR 创建。
- **DeepSeek 上下文截断预算**(默认值,可由 env 覆盖):
  - Layer 3:`REVIEW_MAX_DIFF=200000`、`REVIEW_MAX_SPEC=50000`
  - Layer 4:`REVIEW_MAX_DIFF=150000`、`REVIEW_MAX_SPEC=50000`、`REVIEW_MAX_LESSONS=30000`
  - 选择依据:DeepSeek-V3 上下文 128K tokens ≈ 250-300K 字符可用,留 50-60K 给系统 prompt + 输出 + buffer。**不要为成本牺牲正确性** —— 200K diff 输入 ≈ 80K tokens,API 成本 ¥0.08/次(cache miss)、¥0.008/次(cache hit)。
- **diff 截断必须按"代码优先"重排,而不是字母序**(`tools/_diff_utils.py:truncate_smart`)。`git diff` 默认按文件路径字母序输出,大 PR 里 `docs/` 排在 `src/` 前会让 LLM 预算被设计文档吃光、看不到实际代码 —— 已在 PR#216 上观察到 DeepSeek 误判"无实质代码变更 / approve"的虚假信心。优先级:`src/ > include/ > mcp/integration/demo/ > tests/ > docs/、*.md`。被丢弃的文件列表会:(1) stderr 警告;(2) 写进 prompt 让 LLM 知道有遗漏不能虚假 approve;(3) 写进 `review-report.md` 顶部 + JSON `truncation` 字段供事后查证。
- **DeepSeek 偶尔返回非严格 JSON**,两个 Python 脚本均已加一次重试。
- **`REVIEW_API_KEY`** 是必需的环境变量(供 Layer 3/4 调用 DeepSeek 用,命名特意 provider-agnostic,便于将来切换底层模型);以下为可选覆盖项:
  - `DEEPSEEK_MODEL`(默认 `deepseek-chat`)
  - `BASE_BRANCH`(默认 `origin/main`)
  - `HEAD_REF`(默认 `HEAD`,PR 模式由 `review.sh` 自动设为 `refs/pragent/<host>/<owner>/<repo>/<n>`)
  - `SPEC_FILES`(显式指定 spec)
  - `REVIEW_OUTPUT_DIR`(产物目录)
  - `PR_REFSPEC`(覆盖远程 PR refspec 推断,例如自托管 GitLab 实例)
  - `REVIEW_HTTP_PROXY`(给 DeepSeek 调用单独指定代理,如 `http://proxy:8080`)
  - 项目特定调优(让本工具适配你的项目结构与命名约定):
    - `REVIEW_SRC_ROOTS`(数 src/ caller 时扫的目录,默认 `src,include,lib,internal,pkg,cmd,app,mcp,integration,demo`)
    - `REVIEW_TEST_ROOTS`(测试目录,默认 `tests,test,__tests__,spec,specs`)
    - `REVIEW_PRIORITY_ORDER`(diff 截断重排时的目录优先级,默认 `src/,lib/,include/,internal/,pkg/,cmd/,app/,mcp/,integration/,demo/,examples/,tests/,test/,__tests__/,spec/`)
    - `REVIEW_SUSPICIOUS_SUFFIXES`(从 diff 抽符号时关注的后缀/词缀,默认 `Register,Bind,Init,Run,Dispatch,Execute,Insert,Update,Delete,Upsert,DAO,Audit,Hook`)
    - `REVIEW_TRIVIAL_CALLS`(检测 *Run 空骨架时视为"非业务"的函数/宏白名单,默认含通用项 + 常见状态码;扩充时通常追加你项目的 `XX_OK / SUCCESS_T / status_ok` 之类)
- **DeepSeek 调用默认 `httpx.Client(trust_env=False)`**,**忽略所有 ALL_PROXY/HTTP_PROXY 等环境变量**。理由:用户常有全局 SOCKS 代理(Clash/V2Ray,如 `socks://127.0.0.1:7897/`),httpx 不接受 `socks://` scheme 会直接抛 ValueError;而 DeepSeek 在国内可直连无需代理。如果确实需要走代理,用 `REVIEW_HTTP_PROXY` 显式指定 HTTP/HTTPS 代理(socks 需 `httpx[socks]` 装好后用 `socks5://` 或 `socks5h://`)。
- **DeepSeek 调用必须流式**(`tools/_review_client.py:chat_json`)。理由:200K 字符 prompt + `temperature=0` 真实生成耗时 60-120 秒,非流式调用脚本会"卡住不动",用户体验上以为死机。流式实现:`stream=True` + 每收 ~200 chars 打 `.` 到 stderr + 完成后打总字数与耗时。`REVIEW_API_TIMEOUT` env var 控制超时(默认 300 秒)。
- **全项目模式(`--full` / `--full-project`)实现**:用 git 空树(SHA1 `4b825dc...` 或 `git mktree </dev/null` 动态拿)作为 base,等价于"整个仓库都是新增内容"。这样现有 diff-based 的全部预分析逻辑零修改地工作。注意:三点(`...`)语法需要两侧都是 commit,空树不是 commit;所以全项目模式下 `get_diff()` 自动切换为两点(`..`)。`REVIEW_FULL_PROJECT=1` 由 `review.sh` 设置,Python 脚本据此调整 prompt 与 diff 语法。全项目模式跳过 Layer 3(全代码库做通用语义评审不实用),只跑 Layer 4 装配契约扫描。

## PR 模式细节(`tools/_pr_utils.py`)

支持的 URL 格式:
- GitHub:`https://github.com/<owner>/<repo>/pull/<n>` → refspec `pull/<n>/head`
- GitLab/GitCode:`https://<host>/<owner>/<repo>/(-)?/merge_requests/<n>` → refspec `merge-requests/<n>/head`
- Gitee:`https://gitee.com/<owner>/<repo>/pulls/<n>` → refspec `pull/<n>/head`

执行流程:
1. URL 解析得出 `owner/repo/number/host`
2. 校验 cwd 的 `git remote get-url origin` 是否包含 `<owner>/<repo>`(不一致只警告,继续抓取)
3. `git fetch origin +<refspec>:refs/pragent/<host>/<owner>/<repo>/<n>` 把 PR head 抓到本地 ref
4. 设置 `HEAD_REF=<上面的 local ref>` 后调用 Python 工具

PR 模式下 caller 计数会用 `git grep <HEAD_REF>` 搜 PR 头的 tree(而不是用户当前 working tree),这样即使用户没切到该 PR 分支也能正确分析。`_grep_callers` 内部会自动剥掉 `git grep <ref>` 输出的 `<ref>:` 前缀。

## 语言约定

设计文档及所有 prompt 均使用中文撰写。实现脚本时,**面向用户的 prompt 字符串与 `SYSTEM_PROMPT` 内容请保持原样的中文,不要翻译为英文**。代码标识符与 shell 输出可与原文档保持一致(中英任意)。
