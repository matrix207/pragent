"""DeepSeek client 构造 + 流式调用辅助。

为什么需要 trust_env=False:用户可能有全局 ALL_PROXY=socks://... 的 Clash/V2Ray
配置,而 httpx 不接受 socks:// 这类 scheme(需 httpx[socks] + socks5://)。openai
SDK 默认会读环境变量自动配代理,导致 client 初始化阶段就抛 ValueError。

为什么需要流式 + 大超时:200K 字符的 prompt + temperature=0,DeepSeek 实际生成
需要 60-120 秒,默认 60s 超时不够;脚本无任何反馈用户会以为死机。
"""
from __future__ import annotations

import json
import os
import sys
import time

import httpx
from openai import OpenAI


def make_client() -> OpenAI:
    api_key = os.environ.get("REVIEW_API_KEY")
    if not api_key:
        print("❌ 环境变量 REVIEW_API_KEY 未设置", file=sys.stderr)
        sys.exit(1)

    timeout_s = float(os.environ.get("REVIEW_API_TIMEOUT", "300"))
    proxy = os.environ.get("REVIEW_HTTP_PROXY", "").strip()
    client_kwargs: dict = {
        "trust_env": False,
        "timeout": httpx.Timeout(timeout_s, connect=10.0),
    }
    if proxy:
        # newer httpx (>=0.26) 用 proxy=,旧版用 proxies=,运行时探测
        try:
            http_client = httpx.Client(**client_kwargs, proxy=proxy)
        except TypeError:
            http_client = httpx.Client(**client_kwargs, proxies=proxy)
    else:
        http_client = httpx.Client(**client_kwargs)

    return OpenAI(
        api_key=api_key,
        base_url="https://api.deepseek.com",
        http_client=http_client,
    )


def chat_json(client: OpenAI, *, label: str = "DeepSeek", **kwargs) -> dict:
    """流式调用 chat completion,实时打进度到 stderr,返回解析好的 JSON dict。

    比 `client.chat.completions.create(...)` 多做的事:
      - stream=True,边收边显示
      - 每收到约 200 字符打一个 `.`,让用户看到模型在生成
      - 累计 token 数、耗时显示在 stderr
      - 最终把累计字符串解析成 JSON dict 返回
    """
    kwargs["stream"] = True
    started = time.time()
    print(f"▶ 调用 {label} (流式输出,Ctrl-C 可中止)...", file=sys.stderr, flush=True)

    stream = client.chat.completions.create(**kwargs)
    chunks: list[str] = []
    n_chars = 0
    last_dot_at = 0
    for chunk in stream:
        try:
            delta = chunk.choices[0].delta.content
        except (AttributeError, IndexError):
            continue
        if not delta:
            continue
        chunks.append(delta)
        n_chars += len(delta)
        # 每 ~200 字符打一个点
        if n_chars - last_dot_at >= 200:
            sys.stderr.write(".")
            sys.stderr.flush()
            last_dot_at = n_chars

    elapsed = time.time() - started
    sys.stderr.write(
        f" ✓ 完成 ({n_chars:,} chars / {elapsed:.1f}s / "
        f"{n_chars/max(elapsed,0.01):.0f} chars/s)\n"
    )
    sys.stderr.flush()

    full_text = "".join(chunks)
    return json.loads(full_text)
