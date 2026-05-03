"""PR/MR URL 解析与远程 ref 抓取。

支持:
  GitHub:  https://github.com/<owner>/<repo>/pull/<n>
  GitLab:  https://gitlab.com/<owner>/<repo>/-/merge_requests/<n>
  GitCode: https://gitcode.com/<owner>/<repo>/merge_requests/<n>
  Gitee:   https://gitee.com/<owner>/<repo>/pulls/<n>

抓取策略:`git fetch origin <refspec>:refs/pragent/pr-<n>`,refspec 按 host 推断:
  GitHub:        pull/<n>/head
  GitLab/GitCode: merge-requests/<n>/head
  Gitee:         pull/<n>/head

可用 PR_REFSPEC 环境变量显式覆盖 refspec 推断。
"""
from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from urllib.parse import urlparse

GITHUB_HOSTS = {"github.com"}
GITLAB_LIKE_HOSTS = {"gitlab.com", "gitcode.com", "gitcode.net"}
GITEE_HOSTS = {"gitee.com"}


@dataclass
class PRRef:
    host: str
    owner: str
    repo: str
    number: int

    @property
    def remote_refspec(self) -> str:
        override = os.environ.get("PR_REFSPEC", "").strip()
        if override:
            return override
        if self.host in GITLAB_LIKE_HOSTS:
            return f"merge-requests/{self.number}/head"
        return f"pull/{self.number}/head"

    @property
    def local_ref(self) -> str:
        safe_host = self.host.replace(".", "-")
        return f"refs/pragent/{safe_host}/{self.owner}/{self.repo}/{self.number}"


def parse_pr_url(url: str) -> PRRef:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if not host:
        raise ValueError(f"无法识别 URL host:{url}")

    parts = [p for p in parsed.path.strip("/").split("/") if p]

    keyword = None
    for kw in ("pull", "pulls", "merge_requests", "merge-requests"):
        if kw in parts:
            keyword = kw
            break
    if keyword is None:
        raise ValueError(
            f"URL 中找不到 pull/pulls/merge_requests/merge-requests:{url}"
        )

    idx = parts.index(keyword)
    if idx < 2 or idx + 1 >= len(parts):
        raise ValueError(f"URL 路径格式异常(owner/repo/<keyword>/<n>):{url}")

    owner = parts[0]
    repo_parts = parts[1:idx]
    if repo_parts and repo_parts[-1] == "-":
        repo_parts = repo_parts[:-1]
    if not repo_parts:
        raise ValueError(f"URL 中找不到 repo 名:{url}")
    repo = "/".join(repo_parts)

    try:
        number = int(parts[idx + 1])
    except ValueError:
        raise ValueError(f"PR/MR 编号不是整数:{parts[idx + 1]}")

    return PRRef(host=host, owner=owner, repo=repo, number=number)


def verify_local_repo(pr: PRRef, remote: str = "origin") -> tuple[bool, str]:
    """验证 cwd 的 git remote URL 是否包含 owner/repo。"""
    try:
        url = subprocess.check_output(
            ["git", "remote", "get-url", remote],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except subprocess.CalledProcessError:
        return False, f"未找到 remote '{remote}'"
    if f"{pr.owner}/{pr.repo}" not in url:
        return False, f"remote '{remote}'={url} 与 PR 仓库 {pr.owner}/{pr.repo} 不匹配"
    return True, url


def fetch_pr(pr: PRRef, remote: str = "origin") -> str:
    """git fetch PR ref 到 pr.local_ref,返回 head SHA。"""
    refspec = f"+{pr.remote_refspec}:{pr.local_ref}"
    subprocess.check_call(
        ["git", "fetch", "--quiet", remote, refspec],
    )
    head_sha = subprocess.check_output(
        ["git", "rev-parse", pr.local_ref], text=True
    ).strip()
    return head_sha


def main() -> int:
    if len(sys.argv) != 2:
        print("用法:python3 _pr_utils.py <PR_URL>", file=sys.stderr)
        return 2

    url = sys.argv[1]
    try:
        pr = parse_pr_url(url)
    except ValueError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1

    print(f"# 解析:host={pr.host} owner={pr.owner} repo={pr.repo} number={pr.number}",
          file=sys.stderr)

    ok, info = verify_local_repo(pr)
    if not ok:
        print(f"⚠️ {info}(继续抓取,但请确认 cwd 是正确的本地 clone)", file=sys.stderr)

    print(f"# 抓取 ref:{pr.remote_refspec} → {pr.local_ref}", file=sys.stderr)
    try:
        head_sha = fetch_pr(pr)
    except subprocess.CalledProcessError as exc:
        print(f"❌ git fetch 失败:{exc}", file=sys.stderr)
        return 1

    # 输出 KEY=VALUE 格式,review.sh 用 eval 接收
    print(f"PR_HOST={pr.host}")
    print(f"PR_OWNER={pr.owner}")
    print(f"PR_REPO={pr.repo}")
    print(f"PR_NUMBER={pr.number}")
    print(f"PR_URL={url}")
    print(f"HEAD_REF={pr.local_ref}")
    print(f"HEAD_SHA={head_sha}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
