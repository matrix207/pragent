#!/usr/bin/env python3
"""Layer 4:装配契约一致性检查(Wiring Gap 检测)。

设计动机:在 spec-driven 开发中常见的失败模式 ——
spec 任务表打勾 + 测试全过 ≠ 生产链路真在跑。
具体表现:Adapter Register 仅在测试 SetUp 调、Run 是空骨架、DAO 无 caller、
代码中的延期标记(TODO/T-XX 暂未)未回填到 spec。

本工具组合两层:
  1. 确定性预分析(ripgrep): 找新增/修改的可疑符号 + 数 src/ vs tests/ caller、
     提取延期标记、对账 spec task ID
  2. DeepSeek 解读: 结合 spec + 经验/复盘文档 + 预分析表,判断哪些是真 wiring gap

可由环境变量定制源代码 / 测试目录与"非业务调用"白名单(见模块顶部常量)。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from _diff_utils import render_dropped_notice, truncate_smart
from _review_client import chat_json, make_client
from _spec_utils import discover_lesson_docs, render_spec_text, select_specs

MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
BASE_BRANCH = os.environ.get("BASE_BRANCH", "origin/main")
HEAD_REF = os.environ.get("HEAD_REF", "HEAD")
OUTPUT_DIR = Path(os.environ.get("REVIEW_OUTPUT_DIR", "."))
FULL_PROJECT = os.environ.get("REVIEW_FULL_PROJECT", "").strip() in ("1", "true", "yes")
# DeepSeek-V3 上下文 128K tokens(中英混排约 250-300K 字符可用)
# Layer 4 还要装预分析三张表 + 经验文档,diff 比 Layer 3 给得稍少
MAX_SPEC = int(os.environ.get("REVIEW_MAX_SPEC", "50000"))
MAX_LESSONS = int(os.environ.get("REVIEW_MAX_LESSONS", "30000"))
MAX_DIFF = int(os.environ.get("REVIEW_MAX_DIFF", "150000"))

client = make_client()


def _csv_env(name: str, default: str) -> tuple[str, ...]:
    raw = os.environ.get(name, default)
    return tuple(item.strip() for item in raw.split(",") if item.strip())


# 关注的可疑函数名后缀 —— 装配契约相关词汇,可通过 REVIEW_SUSPICIOUS_SUFFIXES 覆盖
SUSPICIOUS_SUFFIXES = _csv_env(
    "REVIEW_SUSPICIOUS_SUFFIXES",
    "Register,Bind,Init,Run,Dispatch,Execute,"
    "Insert,Update,Delete,Upsert,DAO,Audit,Hook",
)

# 源代码目录(数 src/ caller 时扫这些目录),通过 REVIEW_SRC_ROOTS 覆盖
SRC_ROOTS = _csv_env(
    "REVIEW_SRC_ROOTS",
    "src,include,lib,internal,pkg,cmd,app,mcp,integration,demo",
)

# 测试目录,通过 REVIEW_TEST_ROOTS 覆盖
TEST_ROOTS = _csv_env(
    "REVIEW_TEST_ROOTS",
    "tests,test,__tests__,spec,specs",
)

# 在 *Run 空骨架检测中视为"非业务调用"的函数/宏白名单。这些通常是 prereq 检查、
# 状态码、错误处理等通用模式,出现这些不算"真正接通业务"。可通过环境变量扩充
# 来覆盖你项目特有的状态宏(如 `XXX_OK` / `STATUS_T` / `RC_OK` 等)。
TRIVIAL_CALLS = set(_csv_env(
    "REVIEW_TRIVIAL_CALLS",
    "OK,SUCCESS,FAIL,ERROR,STATUS_OK,RETURN_OK,"
    "CheckPrereq,CheckRunPrereq,Validate,EnsureValid,"
    "Log,LogInfo,LogError,Trace",
))

# 函数定义抽取(C/C++):匹配添加行 ^+ 后形如 "ret_type FuncName(" 的定义
FUNC_DEF_RE = re.compile(
    r"^\+\s*(?:static\s+|inline\s+|extern\s+)*"
    r"(?:[A-Za-z_][\w\s\*]*?\s+\*?)"
    r"([A-Za-z_]\w*)\s*\([^)]*\)\s*\{?\s*$",
    re.MULTILINE,
)

# 延期标记 pattern(中英混合)
# 注:中文项目常用全角标点(`:` U+FF1A、`,` U+FF0C、`。` U+3002),需一并匹配,
# 否则 `/* TODO:...` 这类真 TODO 会漏检。
DEFER_RE = re.compile(
    r"(T-\d+\s*(?:暂未|尚未|留待|未接入|TODO|FIXME)"
    r"|P\d+\s*范围"
    r"|留待后续"
    r"|暂未(?:接入|实现|启用)"
    r"|TODO[:\s\uFF1A]"   # ASCII 冒号 / 空白 / 全角冒号
    r"|FIXME[:\s\uFF1A])",
)

# spec 中的 task ID 提取
SPEC_TASK_ID_RE = re.compile(r"\bT-\d{2,}\b")


def get_diff() -> str:
    # 全项目模式 base 是 git 空树(不是 commit),三点语法不可用,改用两点
    diff_op = ".." if FULL_PROJECT else "..."
    return subprocess.check_output(
        ["git", "diff", f"{BASE_BRANCH}{diff_op}{HEAD_REF}", "--unified=3", "--no-color"],
        text=True,
    )


def extract_changed_files(diff: str) -> list[str]:
    """从 diff 提取改动的文件路径,只关心 .c/.h/.cpp/.hpp/.cc。"""
    files: list[str] = []
    for line in diff.splitlines():
        m = re.match(r"^\+\+\+ b/(.+)$", line)
        if m and re.search(r"\.(c|h|cpp|hpp|cc|cxx)$", m.group(1)):
            files.append(m.group(1))
    return files


def extract_added_symbols(diff: str) -> list[tuple[str, str]]:
    """从 diff 抽取新增/修改的函数定义,返回 [(symbol, file)]。"""
    results: list[tuple[str, str]] = []
    current_file = ""
    for line in diff.splitlines():
        m = re.match(r"^\+\+\+ b/(.+)$", line)
        if m:
            current_file = m.group(1)
            continue
        if not current_file or not re.search(r"\.(c|cpp|cc|cxx)$", current_file):
            continue
        m = FUNC_DEF_RE.match(line)
        if m:
            sym = m.group(1)
            if sym in {"if", "for", "while", "switch", "return", "sizeof"}:
                continue
            if any(sym.endswith(suf) or suf in sym for suf in SUSPICIOUS_SUFFIXES):
                results.append((sym, current_file))
    seen: set[tuple[str, str]] = set()
    deduped: list[tuple[str, str]] = []
    for s in results:
        if s not in seen:
            seen.add(s)
            deduped.append(s)
    return deduped


def _has_cmd(cmd: str) -> bool:
    return subprocess.run(
        ["which", cmd], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ).returncode == 0


def _grep_callers(symbol: str, roots: list[str]) -> list[str]:
    """优先 git grep(快、尊重 .gitignore),否则退化到 grep -rn。

    PR 模式(HEAD_REF != "HEAD"):git grep <ref>,搜 PR 头的 tree,
    避免搜到用户当前 working tree(可能与 PR 内容不同)。
    """
    existing = [r for r in roots if Path(r).exists()]
    pattern = rf"\b{re.escape(symbol)}\s*\("
    use_git_grep = _has_cmd("git") and Path(".git").exists()
    is_pr_mode = HEAD_REF != "HEAD"
    if use_git_grep and is_pr_mode:
        cmd = ["git", "grep", "-n", "-E", pattern, HEAD_REF, "--"]
        if existing:
            cmd.extend(existing)
    elif not existing:
        return []
    elif use_git_grep:
        cmd = ["git", "grep", "-n", "-E", pattern, "--", *existing]
    elif _has_cmd("rg"):
        cmd = ["rg", "--no-heading", "-n", pattern, *existing]
    else:
        cmd = ["grep", "-rn", "-E", pattern, *existing]
    try:
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL)
    except subprocess.CalledProcessError:
        return []
    lines = [line for line in out.splitlines() if line.strip()]
    if is_pr_mode and use_git_grep:
        # git grep <ref> 输出格式 "ref:file:line:content",剥掉前缀
        prefix = f"{HEAD_REF}:"
        lines = [l[len(prefix):] if l.startswith(prefix) else l for l in lines]
    return lines


def count_callers(symbol: str, exclude_file: str) -> dict:
    """统计符号在 src/ 与 tests/ 下的 caller(排除定义文件本身)。

    扫描的目录由 REVIEW_SRC_ROOTS / REVIEW_TEST_ROOTS 环境变量决定。
    """
    src_raw = _grep_callers(symbol, list(SRC_ROOTS))
    test_raw = _grep_callers(symbol, list(TEST_ROOTS))
    src_hits = [l for l in src_raw if l.split(":", 2)[0] != exclude_file]
    test_hits = [l for l in test_raw if l.split(":", 2)[0] != exclude_file]
    return {
        "symbol": symbol,
        "defined_in": exclude_file,
        "src_callers": len(src_hits),
        "test_callers": len(test_hits),
        "src_sample": src_hits[:3],
        "test_sample": test_hits[:3],
    }


def classify_caller(row: dict) -> str:
    if row["src_callers"] == 0 and row["test_callers"] == 0:
        return "ORPHAN"  # 函数无任何 caller
    if row["src_callers"] == 0 and row["test_callers"] > 0:
        return "TEST-ONLY"  # 仅测试调用 → wiring gap 嫌疑
    return "WIRED"


SOURCE_EXT_RE = re.compile(r"\.(c|h|cpp|hpp|cc|cxx|py)$")
# 行首是 `*` 或 `#`(允许前导空白)→ 视为注释延续/Python 注释
COMMENT_LINE_PREFIX_RE = re.compile(r"^\s*[#*]")


def _looks_like_comment(text: str, marker_start: int) -> bool:
    """启发式:`text` 在 `marker_start` 之前是否构成注释上下文。

    支持的注释形式:
      - C/C++/Java/Go/Rust 行注释:`// ...` 出现在 marker 之前
      - C 块注释开头同行:`/* ... ` 在 marker 之前(且没有更晚的 `*/`)
      - C 块注释延续行:行以可选空白 + `*` 开头
      - Python/shell:`#` 出现在 marker 之前

    不能完美区分"`#`/`/`/`*` 出现在字符串字面量中"的情况,但已经能滤掉
    绝大多数误报(像 prompt 模板里的描述文字、regex 字面量等)。
    """
    before = text[:marker_start]
    if "//" in before:
        return True
    if "#" in before:
        return True
    block_open = before.rfind("/*")
    block_close = before.rfind("*/")
    if block_open > block_close:
        return True
    if COMMENT_LINE_PREFIX_RE.match(text):
        return True
    return False


def find_defer_markers(diff: str) -> list[dict]:
    """从 diff 提取延期标记。仅扫描代码源文件,跳过 .md/.txt/.yml 等
    (避免把文档/复盘里引用的代码片段当作真标记)。
    并且仅当标记出现在**注释上下文**中才算数 —— 跳过字符串字面量/正则模式
    本身的命中,避免 prompt 模板和 regex r-string 触发误报。"""
    results: list[dict] = []
    current_file = ""
    line_no = 0
    in_hunk = False
    for line in diff.splitlines():
        m = re.match(r"^\+\+\+ b/(.+)$", line)
        if m:
            current_file = m.group(1)
            in_hunk = False
            continue
        if not SOURCE_EXT_RE.search(current_file or ""):
            continue
        m = re.match(r"^@@\s+-\d+(?:,\d+)?\s+\+(\d+)(?:,\d+)?\s+@@", line)
        if m:
            line_no = int(m.group(1)) - 1
            in_hunk = True
            continue
        if not in_hunk or not current_file:
            continue
        if line.startswith("-"):
            continue
        if line.startswith("+"):
            line_no += 1
            text = line[1:]
        elif line.startswith(" "):
            line_no += 1
            text = line[1:]
        else:
            continue
        m = DEFER_RE.search(text)
        if not (m and line.startswith("+")):
            continue
        if not _looks_like_comment(text, m.start()):
            continue  # 命中在字符串字面量/regex 模式里,不算真标记
        task_id_m = re.search(r"T-\d+", text)
        results.append({
            "file": current_file,
            "line": line_no,
            "marker": m.group(0).strip(),
            "task_id": task_id_m.group(0) if task_id_m else None,
            "context": text.strip()[:200],
        })
    return results


def cross_check_defer(markers: list[dict], spec_text: str) -> list[dict]:
    """对账延期标记中的 task ID 是否在 spec 中存在。

    无 spec(spec_text 为空)时,把 in_spec 标记为 None 表示"无法对账",
    避免把所有标记都误报成"漏建 task"。
    """
    if not spec_text:
        for m in markers:
            m["in_spec"] = None
        return markers
    spec_ids = set(SPEC_TASK_ID_RE.findall(spec_text))
    for m in markers:
        if m["task_id"]:
            m["in_spec"] = m["task_id"] in spec_ids
        else:
            m["in_spec"] = False  # 无 task ID 的延期标记一律视为未回填
    return markers


def detect_skeleton_runs(diff: str) -> list[dict]:
    """启发式:在 diff 中找形如 *Run(...) 且函数体疑似空骨架的实现。

    判定规则:函数体内只出现 CheckRunPrereq + status = OK + return OK 模式,
    没有任何其他函数调用。
    """
    results: list[dict] = []
    current_file = ""
    lines = diff.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^\+\+\+ b/(.+)$", line)
        if m:
            current_file = m.group(1)
            i += 1
            continue
        if not current_file or not re.search(r"\.(c|cpp|cc)$", current_file):
            i += 1
            continue
        m = re.match(
            r"^\+\s*(?:static\s+)?int\s+(\w*Run)\s*\([^)]*\)\s*\{?\s*$",
            line,
        )
        if not m:
            i += 1
            continue
        sym = m.group(1)
        body_lines: list[str] = []
        depth = 1 if line.rstrip().endswith("{") else 0
        j = i + 1
        while j < len(lines) and j - i < 30:
            l = lines[j]
            if l.startswith("+"):
                content = l[1:]
                if "{" in content:
                    depth += content.count("{")
                if "}" in content:
                    depth -= content.count("}")
                body_lines.append(content)
                if depth <= 0:
                    break
            j += 1
        body = "\n".join(body_lines)
        non_trivial_calls = re.findall(
            r"\b([A-Z]\w+|[a-z]\w*Execute|[a-z]\w*Dispatch)\s*\(", body
        )
        non_trivial_calls = [c for c in non_trivial_calls if c not in TRIVIAL_CALLS]
        if not non_trivial_calls and "return" in body:
            results.append({
                "symbol": sym,
                "file": current_file,
                "reason": "函数体仅 CheckRunPrereq/状态设置/return,未调任何业务函数",
            })
        i = j + 1
    return results


def render_preanalysis(
    callers: list[dict], markers: list[dict], skeletons: list[dict]
) -> str:
    """把预分析结果渲染成 markdown 表格,塞进 prompt。"""
    out: list[str] = []

    out.append("### 表 A:可疑符号的 caller 分布")
    if callers:
        out.append("| 符号 | 定义文件 | src/ caller | tests/ caller | 分类 |")
        out.append("|---|---|---|---|---|")
        for row in callers:
            out.append(
                f"| `{row['symbol']}` | {row['defined_in']} | "
                f"{row['src_callers']} | {row['test_callers']} | "
                f"**{classify_caller(row)}** |"
            )
        wiring_suspects = [r for r in callers if classify_caller(r) != "WIRED"]
        if wiring_suspects:
            out.append("")
            out.append("⚠️ 以下符号未在 src/ 找到 caller(典型 wiring gap):")
            for r in wiring_suspects:
                out.append(f"  - `{r['symbol']}` ({r['defined_in']})")
                if r["test_sample"]:
                    out.append(f"    tests/ 调用样本:{r['test_sample'][0]}")
    else:
        out.append("(无可疑符号变更)")
    out.append("")

    out.append("### 表 B:延期标记 vs spec task ID 对账")
    if markers:
        out.append("| 文件:行 | 标记 | 关联 task ID | spec 中是否存在 |")
        out.append("|---|---|---|---|")
        for m in markers:
            tid = m["task_id"] or "(无)"
            if m["in_spec"] is None:
                in_spec = "(无 spec,未对账)"
            elif m["in_spec"]:
                in_spec = "✓"
            else:
                in_spec = "❌ 漏建 task"
            out.append(
                f"| {m['file']}:{m['line']} | `{m['marker']}` | {tid} | {in_spec} |"
            )
    else:
        out.append("(diff 中未发现延期标记)")
    out.append("")

    out.append("### 表 C:Adapter Run 空骨架嫌疑")
    if skeletons:
        for s in skeletons:
            out.append(f"- `{s['symbol']}` ({s['file']}):{s['reason']}")
    else:
        out.append("(未发现 *Run 空骨架嫌疑)")
    out.append("")

    return "\n".join(out)


SYSTEM_PROMPT = """你是装配契约审查官,核心使命:发现"看起来代码都写完了,但生产环境里没人调用"
的装配遗漏(Wiring Gap)。本项目历史上反复犯这个失败模式 —— spec task 全打勾、
IT 全过、但 trigger 后 DB 0 行,因为 Adapter 没注册、Run 是空骨架、DAO 无 caller。

你会收到三类输入:
  - 项目 spec(本次 PR 应实现的需求/任务清单)
  - 团队经验文档(历史复盘,含失败模式与防再发改进规范)
  - 确定性预分析表(已 ripgrep 出可疑符号、延期标记、骨架嫌疑)

【4 类必查模式 —— 引用预分析表 A/B/C 给出判断】

模式 1:Register/Bind/Init 类函数无 src/ caller(参表 A 的 TEST-ONLY/ORPHAN)
  - 真问题判定:函数预期被生产 init(如 mcp_main.c / instance_core.c)调用,
    但实际只在测试 SetUp 中被调
  - 输出位置:wiring_gaps[]

模式 2:Adapter Run 空骨架未接通算法库(参表 C)
  - 真问题判定:函数名形如 PhaseLightRun / ConflictSlotUpdateRun,函数体只
    CheckRunPrereq + return OK,没调任何算法 dispatch/execute
  - 例外:如果当前阶段就是规划好的"骨架先行",需在 spec 中明确标注

模式 3:延期标记未回填到 spec(参表 B 中"漏建 task"行)
  - 真问题判定:代码里 `T-XX 暂未` / `P\\d 范围` / `留待后续` 标记,但 spec 没建对应 follow-up task
  - 输出位置:unfilled_defer_markers[]

模式 4:DAO/Insert/Update 等持久化函数无业务流程 caller(参表 A 的 ORPHAN)
  - 真问题判定:函数定义存在,但 src/ 的业务路径(scheduler/orchestrator/dispatcher)
    上没有调用点 → audit hook 漏接

【对每个可识别的 spec task,必答 4 问】
1. 这个 task 的产物是否在 src/ (非 tests/) 里被调用?调用点 file:line?
2. 调用之后的副作用是否能在 DB / 文件系统 / 外部系统里观测?
3. 验收 IT 是否只调公开 API + 查副作用,不依赖 SetUp 手工组装?
4. 该 task 所在 phase 的 exit criteria 是否含"端到端可观测"硬指标(如"DB 行数 ≥ N")?

任意一问"否/不确定"→ 该 task aligned=false。

只输出严格的 JSON,schema:
{
  "aligned": true | false,
  "summary": "一句话总评,必须明确指出是否存在 wiring gap",
  "wiring_gaps": [
    {
      "pattern": "register_no_caller" | "skeleton_run" | "dao_no_caller",
      "symbol": "<新增的可疑函数名>",
      "evidence": "src/ 0 处 caller,tests/ N 处(均在 SetUp)",
      "expected_caller_location": "<期望被调用的位置,如 main 入口或 init 阶段>",
      "severity": "critical" | "warning"
    }
  ],
  "unfilled_defer_markers": [
    {
      "file": "<源文件路径>",
      "line": <行号>,
      "marker": "<代码里的延期标记原文,如 'T-XX 暂未实现 ...'>",
      "missing_spec_task": "<spec 中应有但缺失的 follow-up task 描述>"
    }
  ],
  "task_review": [
    {
      "task_id": "<spec 中的 task ID>",
      "task_summary": "<task 简述>",
      "q1_src_caller": "否/是 - <证据>",
      "q2_observable_side_effect": "否/是 - <证据>",
      "q3_it_via_public_api": "否/是 - <证据>",
      "q4_phase_exit_e2e_assertion": "否/是 - <证据>",
      "verdict": "pass" | "fail"
    }
  ],
  "missing_requirements": ["spec 列出但实现未覆盖的需求"],
  "out_of_scope": ["实现引入但 spec 未提的功能"],
  "test_gaps": ["spec 描述但测试未覆盖的场景"]
}
"""


def call_deepseek(user_msg: str) -> dict:
    return chat_json(
        client,
        label="DeepSeek (Layer 4)",
        model=MODEL,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        temperature=0,
        response_format={"type": "json_object"},
        max_tokens=8000,
    )


def main() -> int:
    specs_used, spec_reason = select_specs(BASE_BRANCH, top_n=3)
    print(f"▶ spec 选择:{spec_reason}")
    for p in specs_used:
        print(f"   - {p}")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    spec_text = render_spec_text(specs_used) if specs_used else ""

    lessons = [p for p in discover_lesson_docs() if p not in specs_used]
    if lessons:
        print(f"▶ 自动挂载经验文档({len(lessons)} 篇):")
        for p in lessons:
            print(f"   - {p}")
    lesson_text = render_spec_text(lessons, per_file_limit=4000) if lessons else ""

    diff = get_diff()
    if not diff.strip():
        print("无 diff,跳过 spec 一致性检查")
        return 0

    print("▶ 确定性预分析:抽取符号 + ripgrep caller + 找延期标记 + 检测骨架")
    # 注:确定性预分析在【完整 diff】上做,不受 LLM prompt 截断影响。
    # 表 A(caller 分布)、表 C(空骨架)与 spec 无关,无 spec 时同样有效;
    # 表 B(延期标记 vs spec task ID)在无 spec 时退化为只列标记。
    added_syms = extract_added_symbols(diff)
    callers = [count_callers(sym, file) for sym, file in added_syms]
    markers = cross_check_defer(find_defer_markers(diff), spec_text)
    skeletons = detect_skeleton_runs(diff)
    preanalysis_md = render_preanalysis(callers, markers, skeletons)
    print(f"   - 可疑符号 {len(callers)} 个;延期标记 {len(markers)} 个;骨架嫌疑 {len(skeletons)} 个")

    has_signal = bool(callers) or bool(markers) or bool(skeletons)
    if not specs_used and not has_signal:
        # 无 spec 且预分析三表全空 → 真没什么需要 LLM 判断,直接收工
        print("跳过 LLM 调用(无 spec 且预分析无可疑信号)")
        result = {
            "aligned": True,
            "skipped": True,
            "summary": "无 spec 上下文且预分析未发现可疑符号/骨架/延期标记",
            "spec_selection_reason": spec_reason,
            "specs_reviewed": [],
            "lessons_attached": [str(p) for p in lessons],
            "preanalysis": {
                "callers": callers,
                "defer_markers": markers,
                "skeleton_runs": skeletons,
            },
        }
        (OUTPUT_DIR / "spec-check.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return 0

    truncated_diff, dropped = truncate_smart(diff, MAX_DIFF)
    notice = render_dropped_notice(dropped, MAX_DIFF)
    if notice:
        print(notice, file=sys.stderr)

    if spec_text:
        spec_section = spec_text[:MAX_SPEC]
        no_spec_hint = ""
    else:
        spec_section = "(本次评审无可用 spec)"
        no_spec_hint = (
            "\n⚠️ 本次评审 **无 spec 上下文**,请只基于预分析表 A/C 与 diff 判断 wiring gap;"
            "task_review/missing_requirements/out_of_scope/test_gaps 在没有 spec 时输出空数组。\n"
        )

    full_project_hint = (
        "\n📦 **本次为全项目装配契约扫描**(diff = 空树...HEAD,即整个仓库当前快照)。"
        "\n请重点判断:表 A 中 src/ 0 caller 的符号哪些是真孤立(可能是死代码或漏接装配),"
        "哪些是合理的对外暴露(库函数/插件接口/未来扩展点)。"
        "由于 diff 体量极大且会被截断,**请优先依据预分析表 A/B/C 而非 diff 内容**判断。\n"
    ) if FULL_PROJECT else ""

    user_msg = f"""请审查本次代码变更是否存在装配契约缺口(Wiring Gap)。{no_spec_hint}{full_project_hint}
【项目 spec】
{spec_section}

【团队经验文档(历史失败模式)】
{lesson_text[:MAX_LESSONS] if lesson_text else "(无)"}

【确定性预分析(基于完整 diff,不受截断影响)】
{preanalysis_md}

{notice}

【代码变更 diff(已按优先级 src/include/tests > docs/ 重排)】
```diff
{truncated_diff}
```

请按 system prompt 的 JSON schema 输出,引用预分析表 A/B/C 的具体行作为证据。"""

    try:
        result = call_deepseek(user_msg)
    except json.JSONDecodeError:
        print("⚠️ DeepSeek 首次返回非严格 JSON,重试一次", file=sys.stderr)
        result = call_deepseek(user_msg)

    result["specs_reviewed"] = [str(p) for p in specs_used]
    result["lessons_attached"] = [str(p) for p in lessons]
    result["spec_selection_reason"] = spec_reason
    result["preanalysis"] = {
        "callers": callers,
        "defer_markers": markers,
        "skeleton_runs": skeletons,
    }
    result["truncation"] = {
        "diff_full_chars": len(diff),
        "diff_budget_chars": MAX_DIFF,
        "diff_truncated": bool(dropped),
        "dropped_files": dropped,
    }

    (OUTPUT_DIR / "spec-check.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print("\n# 📋 装配契约一致性检查")
    print(f"审查依据 spec ({len(specs_used)} 个):")
    for p in specs_used:
        print(f"  - {p}")
    if lessons:
        print(f"经验文档 ({len(lessons)} 篇):")
        for p in lessons:
            print(f"  - {p}")
    print()
    print(f"总评:{result.get('summary', '(无)')}")
    print()

    fail = False
    gaps = result.get("wiring_gaps") or []
    if gaps:
        fail = True
        print("❌ 发现装配缺口:")
        for g in gaps:
            print(
                f"  - [{g.get('severity', '?').upper()}] {g.get('pattern')}: "
                f"`{g.get('symbol')}`  → {g.get('evidence', '')}"
            )

    unfilled = result.get("unfilled_defer_markers") or []
    if unfilled:
        fail = True
        print("\n❌ 延期标记未回填 spec:")
        for u in unfilled:
            print(f"  - {u.get('file')}:{u.get('line')}  {u.get('marker')}")

    failed_tasks = [
        t for t in (result.get("task_review") or []) if t.get("verdict") == "fail"
    ]
    if failed_tasks:
        fail = True
        print("\n❌ 4 问 review 未通过的 task:")
        for t in failed_tasks:
            print(f"  - {t.get('task_id')}: {t.get('task_summary')}")
            for q in ("q1_src_caller", "q2_observable_side_effect",
                      "q3_it_via_public_api", "q4_phase_exit_e2e_assertion"):
                ans = t.get(q, "")
                if ans.startswith("否"):
                    print(f"      {q}: {ans}")

    for key in ("missing_requirements", "out_of_scope", "test_gaps"):
        items = result.get(key) or []
        if items:
            print(f"\n## {key}")
            for x in items:
                print(f"  - {x}")
            if key == "missing_requirements":
                fail = True

    if fail or not result.get("aligned", True):
        return 1

    print("✅ 实现与 spec 对齐,未发现装配缺口")
    return 0


if __name__ == "__main__":
    sys.exit(main())
