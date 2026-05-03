# Claude Code + GitCode + C 项目的 AI 评审流水线

## 一、重新定义问题(基于你的真实场景)

| 维度 | 现状 | 影响方案选择 |
|---|---|---|
| 仓库 | GitCode 团队项目,**无服务端 AI 评审** | 不能假设有 webhook 服务,从客户端入手 |
| 代码语言 | C(核心)+ gtest(测试)+ Python(工具) | 必须有 C 专用静态分析,不能只靠 LLM |
| 工作流 | Ubuntu + Claude Code CLI + spec 驱动 + 自动建 PR | 评审要嵌入 Claude Code 流程,**在 PR 创建之前**完成 |
| 关键痛点 | Claude Code 写完代码就直接 PR,没有第三方校验 | 需要在 PR 创建前强制走一遍质检 |
| 资源 | 已有 DeepSeek API Key | LLM 评审用 DeepSeek,与 Claude 模型家族不同 ✅ |

**核心策略**:**先解决你自己的问题,再渐进推广到团队**。

- **第一阶段(本地)**:在 Claude Code 工作流里嵌入「PR 前必走」的 review pipeline。这一步不需要团队批准、不需要服务器,你今天就能跑。
- **第二阶段(团队)**:积累一段时间数据后,把同一套脚本迁移到 GitCode CI,惠及全团队。

---

## 二、推荐架构:四层防御

针对 C 项目的特点,**LLM 不是唯一答案,而是最后一道**。前面的确定性工具能 cover 大部分问题:

```
Claude Code 写完任务
        │
        ▼
┌─────────────────────────────────────────────┐
│ Layer 1: 编译 + 测试 (gtest)                │
│   - gcc/clang -Wall -Wextra -Werror -fsan*  │
│   - gtest 全跑过,失败直接中止               │
└─────────────────────────────────────────────┘
        │
        ▼
┌─────────────────────────────────────────────┐
│ Layer 2: C 静态分析                          │
│   - cppcheck (经典,误报低)                  │
│   - clang-tidy (规则丰富,可定制)            │
│   - clang-format --dry-run (格式)           │
│   Python: ruff + mypy                       │
└─────────────────────────────────────────────┘
        │
        ▼
┌─────────────────────────────────────────────┐
│ Layer 3: DeepSeek AI 语义评审               │
│   - 输入:diff + spec(关键!)                │
│   - 用 C 项目专用 prompt                    │
│   - 输出结构化 JSON                         │
└─────────────────────────────────────────────┘
        │
        ▼
┌─────────────────────────────────────────────┐
│ Layer 4: Spec 一致性检查                     │
│   - 让 DeepSeek 对比 spec 与实现             │
│   - 是否覆盖了 spec 所有需求?                │
│   - 是否引入了 spec 之外的功能?              │
└─────────────────────────────────────────────┘
        │
        ▼
全部通过 → Claude Code 创建 PR(把 review 报告作为 PR 描述)
任一失败 → 中止,把问题反馈给 Claude Code 让它修
```

**关键洞察**:**Spec 驱动开发是你的隐藏优势**。CodeRabbit、Qodo 等工具看不到你的 spec,只能基于 diff 猜意图。你有 spec,就可以做「实现 vs 设计」的对齐校验,这是付费工具都难做到的。

---

## 三、Layer 1-2:确定性工具链(必须先打牢)

### 安装(Ubuntu)

```bash
# C 工具链
sudo apt-get install -y \
  build-essential \
  cppcheck \
  clang-tidy \
  clang-format \
  valgrind \
  lcov

# Python 工具链
pip install ruff mypy pytest
```

### `tools/static-check.sh`

```bash
#!/bin/bash
# 跑所有确定性检查,任一失败立即退出
set -e

CHANGED_C=$(git diff --name-only origin/main...HEAD | grep -E '\.(c|h|cpp|hpp)$' || true)
CHANGED_PY=$(git diff --name-only origin/main...HEAD | grep -E '\.py$' || true)

# ---- C 静态分析 ----
if [[ -n "$CHANGED_C" ]]; then
  echo "▶ cppcheck"
  cppcheck --enable=warning,style,performance,portability \
           --error-exitcode=1 \
           --inline-suppr \
           --suppress=missingIncludeSystem \
           --std=c11 \
           $CHANGED_C

  echo "▶ clang-tidy"
  clang-tidy $CHANGED_C -- -std=c11 -I./include

  echo "▶ clang-format check"
  clang-format --dry-run --Werror $CHANGED_C
fi

# ---- Python 静态分析 ----
if [[ -n "$CHANGED_PY" ]]; then
  echo "▶ ruff"
  ruff check $CHANGED_PY

  echo "▶ mypy"
  mypy --ignore-missing-imports $CHANGED_PY
fi

# ---- 编译 + 测试 ----
echo "▶ build with sanitizers"
mkdir -p build && cd build
cmake -DCMAKE_C_FLAGS="-Wall -Wextra -Werror -fsanitize=address,undefined -g -O1" \
      -DCMAKE_BUILD_TYPE=Debug ..
make -j$(nproc)

echo "▶ gtest"
ctest --output-on-failure

echo "✅ Layer 1-2 全部通过"
```

**为什么这一层至关重要**:LLM 评审在「内存泄漏、空指针解引用、整型溢出、未初始化变量」这类问题上**经常漏报**,但 cppcheck + clang-tidy + ASan/UBSan 抓这些是确定性的。**先用工具把能机械检测的全干掉,LLM 才能专心审上下文相关的问题**。

---

## 四、Layer 3:DeepSeek AI 语义评审

### `tools/ai-review.py`

```python
#!/usr/bin/env python3
"""
对当前 PR 的 diff 做 AI 语义评审。
- 用 DeepSeek(与 Claude 不同模型家族,降低自审盲区)
- 针对 C/gtest/Python 项目定制 prompt
- 输出结构化 Markdown 报告 + JSON
"""
import os
import sys
import json
import subprocess
from pathlib import Path
from openai import OpenAI

API_KEY = os.environ["DEEPSEEK_API_KEY"]
MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
BASE_BRANCH = os.environ.get("BASE_BRANCH", "origin/main")
MAX_DIFF = 60000  # ~60K 字符,留足上下文

client = OpenAI(api_key=API_KEY, base_url="https://api.deepseek.com")

SYSTEM_PROMPT = """你是一位资深 C 项目代码评审专家,熟悉 Linux 系统编程、嵌入式 C、gtest 测试框架。
评审重点(按优先级):

【Critical 级别 - 必须修复】
1. 内存安全:野指针、二次释放、内存泄漏、缓冲区溢出
2. 并发问题:数据竞争、死锁、未保护的共享状态
3. 边界条件:数组越界、整型溢出、size_t 与 int 混用
4. 错误处理:malloc/calloc 返回值未检查、系统调用错误未处理
5. 资源泄漏:fd 未关闭、锁未释放、动态内存路径不一致

【Warning 级别 - 强烈建议修复】
6. API 误用:不安全的字符串函数(strcpy/sprintf/gets)
7. 测试缺失:核心逻辑无对应 gtest case、edge case 未覆盖
8. 类型问题:隐式类型转换、有符号/无符号混用
9. 可读性问题:魔法数字、过深嵌套、过长函数

【Info 级别 - 可选优化】
10. 性能:不必要的拷贝、循环里的 malloc、cache 不友好访问

不要纠结代码风格(让 clang-format 处理)。
不要重复同一类问题(同一文件同类问题归并为一条)。
对每条问题必须给出**具体的修改建议代码**,而不是空话。

只输出严格的 JSON,格式如下:
{
  "summary": "一句话总评",
  "verdict": "approve" | "request_changes" | "comment",
  "issues": [
    {
      "severity": "critical" | "warning" | "info",
      "file": "src/foo.c",
      "line": "42-45",
      "category": "memory" | "concurrency" | "boundary" | "error_handling" | "resource" | "api_misuse" | "test" | "type" | "readability" | "performance",
      "title": "问题标题",
      "description": "问题描述",
      "suggestion": "具体修改建议(可含代码片段)"
    }
  ]
}
"""

def get_diff() -> str:
    return subprocess.check_output(
        ["git", "diff", BASE_BRANCH + "...HEAD", "--unified=5", "--no-color"],
        text=True
    )

def get_spec_context() -> str:
    """读取 spec 目录下的所有 md,作为评审上下文"""
    spec_dir = Path("specs")
    if not spec_dir.exists():
        spec_dir = Path("docs/specs")
    if not spec_dir.exists():
        return ""
    contents = []
    for md in sorted(spec_dir.rglob("*.md")):
        contents.append(f"### {md}\n{md.read_text()[:3000]}")
    return "\n\n".join(contents)

def review(diff: str, spec: str) -> dict:
    user_msg = f"""请评审以下代码变更。

【项目 Spec(设计意图,作为评审基准)】
{spec[:20000] if spec else "(无 spec 提供)"}

【代码变更 diff】
```diff
{diff[:MAX_DIFF]}
```

请按系统提示的 JSON 格式输出评审结果。"""

    resp = client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        temperature=0,
        response_format={"type": "json_object"},
        max_tokens=8000,
    )
    return json.loads(resp.choices[0].message.content)

def render_markdown(result: dict) -> str:
    icon = {"critical": "🔴", "warning": "🟡", "info": "🔵"}
    lines = [
        "# 🤖 AI Code Review (DeepSeek)",
        "",
        f"**总评**: {result['summary']}",
        f"**判定**: `{result['verdict']}`",
        "",
        f"## 问题清单 ({len(result['issues'])} 条)",
        "",
    ]
    for i, issue in enumerate(result["issues"], 1):
        lines += [
            f"### {i}. {icon.get(issue['severity'], '⚪')} [{issue['severity'].upper()}] {issue['title']}",
            f"- **文件**: `{issue['file']}:{issue['line']}`",
            f"- **分类**: {issue['category']}",
            f"- **描述**: {issue['description']}",
            f"- **建议**:\n```\n{issue['suggestion']}\n```",
            "",
        ]
    return "\n".join(lines)

if __name__ == "__main__":
    diff = get_diff()
    if not diff.strip():
        print("无 diff,跳过")
        sys.exit(0)

    spec = get_spec_context()
    result = review(diff, spec)

    # 输出
    md = render_markdown(result)
    Path("review-report.md").write_text(md)
    Path("review-report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(md)

    # critical 问题直接挂掉,阻止 PR
    has_critical = any(i["severity"] == "critical" for i in result["issues"])
    if has_critical or result["verdict"] == "request_changes":
        print("\n❌ 发现严重问题,请修复后再创建 PR", file=sys.stderr)
        sys.exit(1)
    print("\n✅ AI Review 通过")
```

---

## 五、Layer 4:Spec 一致性检查

这是你 spec 驱动工作流独有的能力。

### `tools/spec-compliance.py`

```python
#!/usr/bin/env python3
"""检查实现是否符合 spec"""
import os, sys, json, subprocess
from pathlib import Path
from openai import OpenAI

client = OpenAI(api_key=os.environ["DEEPSEEK_API_KEY"],
                base_url="https://api.deepseek.com")

PROMPT = """你是需求一致性审查官。下面给你 spec 和最新的代码 diff,
请判断:

1. spec 中列出的需求,实现是否全部覆盖了?(列出未覆盖项)
2. 实现是否引入了 spec 之外的功能?(列出超出范围项)
3. 实现的关键设计决策(数据结构、接口签名、错误处理策略)是否与 spec 一致?
4. 测试是否覆盖了 spec 中描述的核心场景?

只输出 JSON:
{
  "aligned": true | false,
  "missing_requirements": ["需求 1", ...],
  "out_of_scope": ["超出 spec 的功能", ...],
  "design_deviations": ["与 spec 不一致的设计点", ...],
  "test_gaps": ["未被测试覆盖的 spec 场景", ...]
}
"""

def main():
    spec_dir = Path("specs")
    if not spec_dir.exists():
        print("无 specs 目录,跳过 spec 检查")
        return 0

    spec_text = "\n\n".join(p.read_text() for p in spec_dir.rglob("*.md"))
    diff = subprocess.check_output(
        ["git", "diff", "origin/main...HEAD", "--unified=3"], text=True
    )

    resp = client.chat.completions.create(
        model="deepseek-chat",
        messages=[
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": f"## SPEC\n{spec_text[:30000]}\n\n## DIFF\n```diff\n{diff[:40000]}\n```"},
        ],
        temperature=0,
        response_format={"type": "json_object"},
    )
    result = json.loads(resp.choices[0].message.content)
    Path("spec-check.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))

    print("\n# 📋 Spec 一致性检查")
    if not result["aligned"]:
        print("❌ 实现与 spec 存在偏差:")
        for k in ["missing_requirements", "out_of_scope", "design_deviations", "test_gaps"]:
            items = result.get(k, [])
            if items:
                print(f"\n## {k}")
                for x in items:
                    print(f"- {x}")
        return 1
    print("✅ 实现与 spec 对齐")
    return 0

if __name__ == "__main__":
    sys.exit(main())
```

---

## 六、入口脚本:`pre-pr-review.sh`

```bash
#!/bin/bash
# 在 Claude Code 创建 PR 之前调用此脚本
# 任何一层失败都会阻止 PR 创建
set -e

echo "════════════════════════════════"
echo " 🛡️  PR 前自检流水线"
echo "════════════════════════════════"

echo ""
echo "── Layer 1-2: 静态检查 + 测试 ──"
./tools/static-check.sh

echo ""
echo "── Layer 3: AI 语义评审 ──"
python3 tools/ai-review.py

echo ""
echo "── Layer 4: Spec 一致性 ──"
python3 tools/spec-compliance.py

echo ""
echo "════════════════════════════════"
echo " ✅ 全部通过,可以创建 PR"
echo "════════════════════════════════"
echo ""
echo "📄 评审报告已生成:"
echo "   - review-report.md"
echo "   - review-report.json"
echo "   - spec-check.json"
```

---

## 七、与 Claude Code 工作流集成

### 方式 A:Claude Code Hook(最干净,推荐)

Claude Code 支持在特定时机执行 hook。在 `.claude/settings.json` 中配置:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "if echo \"$CLAUDE_TOOL_INPUT\" | grep -qE 'gh pr create|git push.*HEAD'; then ./pre-pr-review.sh || exit 2; fi"
          }
        ]
      }
    ]
  }
}
```

效果:每次 Claude Code 准备执行 `gh pr create` 或 `git push` 之前,**自动**触发 review。失败就阻止操作。

### 方式 B:Slash Command(显式触发)

创建 `.claude/commands/ship.md`:

```markdown
---
description: 跑完整 review 流水线,通过后创建 PR
---

请执行以下步骤,任一失败都停止并把错误反馈给我修复:

1. 运行 `./pre-pr-review.sh`
2. 如果通过,把 `review-report.md` 的内容附加到 PR 描述
3. 创建 PR:`gh pr create --fill --body-file review-report.md`
4. 输出 PR 链接

如果 review 失败,**不要创建 PR**,而是分析报告,告诉我哪些问题需要修,然后等待我决定是修复还是接受风险。
```

之后在 Claude Code 里说 `/ship` 就会走完整流程。

### 方式 C:修改 spec 模板

把「跑 pre-pr-review」写进你 spec 模板的 Definition of Done:

```markdown
## Definition of Done
- [ ] 实现完成,代码可编译
- [ ] gtest 全部通过
- [ ] **运行 ./pre-pr-review.sh 全部通过**
- [ ] 创建 PR,review-report.md 作为 PR 描述
```

Claude Code 在 spec 驱动模式下会主动按 DoD 收尾。

---

## 八、PR 描述自动化

让 Claude Code 创建 PR 时,**把 review 结果作为 PR 描述的一部分**——这样团队成员看 PR 时就能直接看到 AI 评审已经做过了什么:

```bash
# pre-pr-review.sh 末尾追加
cat > pr-description.md <<EOF
## 变更说明

$(git log origin/main..HEAD --pretty=format:"- %s")

## 自动化检查结果

$(cat review-report.md)

## Spec 一致性

$(jq -r 'if .aligned then "✅ 与 spec 对齐" else "⚠️ 存在偏差,详见 spec-check.json" end' spec-check.json)

---
*本 PR 在创建前已通过 cppcheck / clang-tidy / gtest / DeepSeek AI 评审 / Spec 一致性检查*
EOF
```

然后 Claude Code 用 `gh pr create --body-file pr-description.md` 创建 PR。

---

## 九、第二阶段:推广到团队 CI

等你跑顺了一两周,把脚本提交到仓库,加一个 GitCode CI 配置,**让全团队都受益**(同时不需要本地装环境):

`.gitcode-ci.yml`(简化示例):

```yaml
stages:
  - check
  - review

static-check:
  stage: check
  image: ubuntu:24.04
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request"
  script:
    - apt-get update && apt-get install -y build-essential cmake cppcheck clang-tidy python3-pip
    - pip install ruff mypy
    - ./tools/static-check.sh

ai-review:
  stage: review
  image: python:3.12
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request"
  script:
    - pip install openai
    - python3 tools/ai-review.py
    - python3 tools/spec-compliance.py
  artifacts:
    paths:
      - review-report.md
      - spec-check.json
```

并在 GitCode 项目的 CI/CD 变量里配置 `DEEPSEEK_API_KEY`。

**推广话术**(和团队沟通时可用):
> 「我已经在本地用了两周,在 X 个 PR 中拦下了 Y 个 bug。现在想把这套流程加到 CI,所有 PR 自动跑,平均增加 30 秒,DeepSeek 月成本 < 50 元。」

---

## 十、针对你 5 个具体痛点的对应

| 你的现状 | 解决方式 |
|---|---|
| ① 团队仓库没集成 AI 评审 | 第一阶段全部本地跑,无需团队改动 |
| ② C / gtest / Python 栈 | cppcheck + clang-tidy + ASan + ruff + mypy + 专用 prompt |
| ③ Claude Code + spec 驱动 + 自动 PR | hook / slash command / DoD 三种集成方式任选 |
| ④ Claude Code 代码缺评审 | DeepSeek 不同模型家族评审,避免自审盲区 |
| ⑤ 已有 DeepSeek API Key | 直接拿来用,成本最低,response_format=json_object 保证结构化 |

---

## 十一、几个容易踩的坑

1. **不要让 ASan / UBSan 跑生产 build**,只在 review 流水线里开
2. **`-Werror` 在评审 build 启用,避免 warning 滑过去**;但生产 build 视团队约定
3. **DeepSeek 上下文有限**,大 PR 要拆分,或者只 review 改动的 hunk 而不是整个文件
4. **不要把 spec 的所有内容都塞进 prompt**,只放本次任务相关的 spec(可以让 Claude Code 自己选择要附加哪几份 spec)
5. **review-report.md 不要 commit 进仓库**,加到 .gitignore;只通过 PR 描述展示
6. **gtest 失败但 build 成功的情况要严格区分** —— `ctest` 退出码非 0 一定要让流水线挂掉
7. **Claude Code hook 失败时退出码用 2**,这样 Claude Code 会把错误反馈给自己,可以基于错误自动修复
8. **DeepSeek 偶尔会输出非严格 JSON**,代码里要加 try/except 重试一次,prompt 里强调"严格 JSON"

---

## 十二、最快上手路径(今晚就能跑)

```bash
# 1. 在你项目根目录
mkdir -p tools

# 2. 把上面三个脚本复制进去
# tools/static-check.sh
# tools/ai-review.py
# tools/spec-compliance.py
# pre-pr-review.sh

chmod +x tools/static-check.sh pre-pr-review.sh

# 3. 装依赖
sudo apt-get install -y cppcheck clang-tidy clang-format
pip install openai ruff mypy

# 4. 设置环境变量(加到 ~/.bashrc 或 ~/.zshrc)
export DEEPSEEK_API_KEY="sk-xxxxx"

# 5. 测试一遍
./pre-pr-review.sh

# 6. 配置 Claude Code hook 或 slash command
mkdir -p .claude/commands
# 把上面的 /ship 命令写进 .claude/commands/ship.md

# 7. 之后开发完,在 Claude Code 里说 /ship 即可
```

---

## 十三、效果度量(用数据说服自己和团队)

跑两周后看几个数:

- **拦截率**:多少 PR 被 review 拦下,避免了直接合并
- **问题分布**:critical / warning / info 各多少,集中在哪些类别
- **采纳率**:你修了多少条建议,忽略了多少条(忽略率高就调 prompt)
- **成本**:DeepSeek 月度 API 消耗(单人 < 30 元/月)
- **耗时**:每次 review 多少秒(目标 < 1 分钟)

这些数据是你向团队推广 CI 集成时最有力的证据。
