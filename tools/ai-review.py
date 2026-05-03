#!/usr/bin/env python3
"""Layer 3:对当前 PR 的 diff 做 AI 语义评审。

- 用 DeepSeek(与 Claude 不同模型家族,降低自审盲区)
- 针对 C/gtest/Python 项目定制 prompt
- 输出结构化 Markdown 报告 + JSON
- 发现 critical 问题或 verdict=request_changes 时以非零退出码中止
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from _diff_utils import render_dropped_notice, truncate_smart
from _review_client import chat_json, make_client
from _spec_utils import render_spec_text, select_specs

MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
BASE_BRANCH = os.environ.get("BASE_BRANCH", "origin/main")
HEAD_REF = os.environ.get("HEAD_REF", "HEAD")
OUTPUT_DIR = Path(os.environ.get("REVIEW_OUTPUT_DIR", "."))
# DeepSeek-V3 上下文 128K tokens(中英混排约 250-300K 字符可用)
# 默认放到 200K diff + 50K spec,留约 60K 给系统 prompt + 输出 + buffer
MAX_DIFF = int(os.environ.get("REVIEW_MAX_DIFF", "200000"))
MAX_SPEC = int(os.environ.get("REVIEW_MAX_SPEC", "50000"))

client = make_client()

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
        ["git", "diff", f"{BASE_BRANCH}...{HEAD_REF}", "--unified=5", "--no-color"],
        text=True,
    )


def get_spec_context() -> tuple[str, list[Path], str]:
    """返回 (拼接后的 spec 文本, 实际使用的 spec 路径列表, 选择说明)。"""
    specs, reason = select_specs(BASE_BRANCH, top_n=3)
    text = render_spec_text(specs, per_file_limit=3000) if specs else ""
    return text, specs, reason


def call_deepseek(diff: str, spec: str) -> dict:
    truncated_diff, dropped = truncate_smart(diff, MAX_DIFF)
    notice = render_dropped_notice(dropped, MAX_DIFF)
    if notice:
        print(notice, file=sys.stderr)

    user_msg = f"""请评审以下代码变更。

【项目 Spec(设计意图,作为评审基准)】
{spec[:MAX_SPEC] if spec else "(无 spec 提供)"}

{notice}

【代码变更 diff(已按优先级 src/include/tests > docs/ 重排)】
```diff
{truncated_diff}
```

请按系统提示的 JSON 格式输出评审结果。"""

    return chat_json(
        client,
        label="DeepSeek (Layer 3)",
        model=MODEL,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        temperature=0,
        response_format={"type": "json_object"},
        max_tokens=8000,
    )


def review(diff: str, spec: str) -> dict:
    """调用 DeepSeek;若首次返回非严格 JSON 则重试一次。"""
    try:
        return call_deepseek(diff, spec)
    except json.JSONDecodeError:
        print("⚠️ DeepSeek 首次返回非严格 JSON,重试一次", file=sys.stderr)
        return call_deepseek(diff, spec)


def compute_truncation_info(diff: str) -> dict:
    _, dropped = truncate_smart(diff, MAX_DIFF)
    return {
        "diff_full_chars": len(diff),
        "diff_budget_chars": MAX_DIFF,
        "diff_truncated": bool(dropped),
        "dropped_files": dropped,
    }


def render_markdown(
    result: dict, specs_used: list[Path], spec_reason: str,
    truncation: dict | None = None,
) -> str:
    icon = {"critical": "🔴", "warning": "🟡", "info": "🔵"}
    issues = result.get("issues", [])
    lines = [
        "# 🤖 AI Code Review (DeepSeek)",
        "",
        f"**总评**: {result.get('summary', '(无)')}",
        f"**判定**: `{result.get('verdict', 'comment')}`",
        "",
    ]
    if truncation and truncation.get("diff_truncated"):
        full = truncation["diff_full_chars"]
        budget = truncation["diff_budget_chars"]
        dropped = truncation.get("dropped_files") or []
        lines += [
            "## ⚠️ Diff 截断警告",
            "",
            f"diff 全量 **{full:,} 字符** 超出 LLM 预算 {budget:,},"
            f"以下 **{len(dropped)} 个文件**未送审(按 src/include/tests > docs/ 优先级丢弃):",
            "",
        ]
        for d in dropped[:30]:
            lines.append(f"- `{d}`")
        if len(dropped) > 30:
            lines.append(f"- ...还有 {len(dropped) - 30} 个未列出")
        lines += [
            "",
            "**总评/判定仅基于送审的部分**,关键代码可能在被丢弃的文件中。建议拆分 PR。",
            "",
        ]
    lines += [
        "## 审查依据 spec",
        "",
        f"_选择策略_: {spec_reason}",
        "",
    ]
    if specs_used:
        for p in specs_used:
            lines.append(f"- `{p}`")
    else:
        lines.append("_本次评审未使用 spec 上下文_")
    lines += [
        "",
        f"## 问题清单 ({len(issues)} 条)",
        "",
    ]
    if not issues:
        lines.append("_未发现需要关注的问题_")
        lines.append("")
    for i, issue in enumerate(issues, 1):
        lines += [
            f"### {i}. {icon.get(issue.get('severity'), '⚪')} "
            f"[{issue.get('severity', '').upper()}] {issue.get('title', '')}",
            f"- **文件**: `{issue.get('file', '')}:{issue.get('line', '')}`",
            f"- **分类**: {issue.get('category', '')}",
            f"- **描述**: {issue.get('description', '')}",
            f"- **建议**:\n```\n{issue.get('suggestion', '')}\n```",
            "",
        ]
    return "\n".join(lines)


def main() -> int:
    diff = get_diff()
    if not diff.strip():
        print("无 diff,跳过 AI 评审")
        return 0

    spec, specs_used, spec_reason = get_spec_context()
    print(f"▶ spec 选择:{spec_reason}")
    for p in specs_used:
        print(f"   - {p}")

    truncation = compute_truncation_info(diff)
    if truncation["diff_truncated"]:
        full = truncation["diff_full_chars"]
        kept_pct = MAX_DIFF / full * 100
        print(
            f"⚠️ diff 全长 {full:,} 字符,LLM 仅看到前 {MAX_DIFF:,} "
            f"({kept_pct:.1f}%);丢弃 {len(truncation['dropped_files'])} 个低优先文件",
            file=sys.stderr,
        )

    result = review(diff, spec)
    result["specs_reviewed"] = [str(p) for p in specs_used]
    result["spec_selection_reason"] = spec_reason
    result["truncation"] = truncation

    md = render_markdown(result, specs_used, spec_reason, truncation)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUTPUT_DIR / "review-report.md").write_text(md, encoding="utf-8")
    (OUTPUT_DIR / "review-report.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(md)

    has_critical = any(
        i.get("severity") == "critical" for i in result.get("issues", [])
    )
    if has_critical or result.get("verdict") == "request_changes":
        print("\n❌ 发现严重问题,请修复后再创建 PR", file=sys.stderr)
        return 1

    print("\n✅ AI Review 通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
