"""diff 智能截断 —— 按文件优先级排序后截断。

为什么需要:`git diff` 默认按文件路径字母序输出。在很多项目结构里 `docs/`
字母上排在 `src/` 前,大 PR 的累积 diff 容易让 docs/* 占满 LLM 预算
(40-60K 字符),src/ 实际代码改动反而被挤掉。曾观察到累积 511K 字符的
大 PR 因此被 LLM 误判为"无实质代码变更"。

修复:按"代码 > 测试 > 文档"优先级重排再截断;spec 文档已作为独立上下文
喂给 LLM,diff 里 docs/* 优先级最低(且常被全部丢弃)。

可由环境变量 REVIEW_PRIORITY_ORDER(逗号分隔的目录前缀,前面优先级高)覆盖默认。
"""
from __future__ import annotations

import os


def _csv_env(name: str, default: str) -> tuple[str, ...]:
    raw = os.environ.get(name, default)
    return tuple(item.strip() for item in raw.split(",") if item.strip())


# 越前面越优先送审,越末越容易被截断丢弃。覆盖了多语言常见目录布局:
#   - src/ lib/ include/ — C/C++/Rust
#   - cmd/ internal/ pkg/ — Go
#   - app/ — Rails/Phoenix/Laravel 等
#   - tests/ test/ __tests__/ spec/ — 各语言测试目录
PRIORITY_ORDER = _csv_env(
    "REVIEW_PRIORITY_ORDER",
    "src/,lib/,include/,internal/,pkg/,cmd/,app/,"
    "mcp/,integration/,demo/,examples/,"
    "tests/,test/,__tests__/,spec/",
)


def file_priority(path: str) -> int:
    """返回路径的优先级数字(越小越优先)。"""
    for i, prefix in enumerate(PRIORITY_ORDER):
        if path.startswith(prefix):
            return i
    if path.endswith(".md") or path.startswith("docs/") or path.startswith("doc/"):
        return 100  # 文档优先级最低
    return 50  # 未分类(配置文件、脚本等)中等


def split_by_file(diff: str) -> list[tuple[str, str]]:
    """把 diff 按文件分块,返回 [(file_path, hunk_text)] 列表(保持顺序)。

    每一块从 `diff --git ...` 开始,到下一个 `diff --git` 之前结束。
    file_path 从 `+++ b/<path>` 行抽取(对纯删除文件可能没有,此时回退到 a/path)。
    """
    chunks: list[tuple[str, str]] = []
    current_lines: list[str] = []
    current_a: str = ""  # 从 --- a/ 抽取
    current_b: str = ""  # 从 +++ b/ 抽取

    def flush() -> None:
        if current_lines:
            path = current_b or current_a or "(unknown)"
            chunks.append((path, "".join(current_lines)))

    for line in diff.splitlines(keepends=True):
        if line.startswith("diff --git "):
            flush()
            current_lines = [line]
            current_a = ""
            current_b = ""
        else:
            current_lines.append(line)
            if line.startswith("--- a/"):
                current_a = line[len("--- a/"):].rstrip()
            elif line.startswith("+++ b/"):
                current_b = line[len("+++ b/"):].rstrip()

    flush()
    return chunks


def truncate_smart(diff: str, max_chars: int) -> tuple[str, list[str]]:
    """按优先级排序后填满 max_chars 字节预算。

    Returns:
      (truncated_diff, dropped_files)
      dropped_files: 被丢弃的文件描述列表,形如 "src/foo.c (12,345 chars)",
                     按优先级排序保留,所以丢弃的多是 docs/ 末尾文件。
    """
    chunks = split_by_file(diff)
    if not chunks:
        return diff[:max_chars], []

    # 按优先级 + 路径名排序,保证可重现
    chunks.sort(key=lambda c: (file_priority(c[0]), c[0]))

    kept_parts: list[str] = []
    dropped: list[str] = []
    used = 0
    for path, hunk in chunks:
        hunk_size = len(hunk)
        if used + hunk_size <= max_chars:
            kept_parts.append(hunk)
            used += hunk_size
        else:
            dropped.append(f"{path} ({hunk_size:,} chars)")

    return "".join(kept_parts), dropped


def render_dropped_notice(dropped: list[str], max_chars: int) -> str:
    """生成给 LLM prompt / 报告用的"被丢弃文件"提示块。"""
    if not dropped:
        return ""
    lines = [
        f"⚠️ **diff 超出 {max_chars:,} 字符预算,以下 {len(dropped)} 个文件未送 LLM 审查**(按优先级丢弃,通常是 docs/ 与 *.md):",
    ]
    show = dropped[:30]
    for d in show:
        lines.append(f"  - {d}")
    if len(dropped) > len(show):
        lines.append(f"  - ... 还有 {len(dropped) - len(show)} 个未列出")
    lines.append("")
    lines.append("**LLM 不应基于这部分缺失数据给出 approve 判定**;若关键文件被丢弃应建议拆分 PR。")
    return "\n".join(lines)
