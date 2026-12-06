"""Минимальный клиент GitHub REST API: issues и pull requests."""
import logging

import requests

logger = logging.getLogger(__name__)

API = "https://api.github.com"


class GitHubError(RuntimeError):
    pass


class GitHub:
    def __init__(self, token: str, repo: str, session: requests.Session | None = None):
        if "/" not in repo:
            raise ValueError("GITHUB_REPO должен быть в формате owner/repo")
        self.repo = repo
        self.http = session or requests.Session()
        self.http.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })

    def _call(self, method: str, path: str, ok: tuple[int, ...], **kw) -> dict:
        resp = self.http.request(method, f"{API}/repos/{self.repo}{path}", timeout=30, **kw)
        if resp.status_code not in ok:
            raise GitHubError(f"{method} {path} → HTTP {resp.status_code}: {resp.text[:200]}")
        return resp.json() if resp.content else {}

    def create_issue(self, title: str, body: str = "") -> dict:
        d = self._call("POST", "/issues", (201,), json={"title": title, "body": body,
                                                         "labels": ["agent"]})
        return {"number": d["number"], "url": d["html_url"], "title": d["title"]}

    def comment(self, number: int, text: str) -> None:
        self._call("POST", f"/issues/{number}/comments", (201,), json={"body": text})

    def create_pr(self, head: str, base: str, title: str, body: str) -> dict:
        d = self._call("POST", "/pulls", (201,),
                       json={"head": head, "base": base, "title": title, "body": body})
        return {"number": d["number"], "url": d["html_url"]}

    def merge_pr(self, number: int) -> None:
        self._call("PUT", f"/pulls/{number}/merge", (200,), json={"merge_method": "squash"})

    def close_pr(self, number: int) -> None:
        self._call("PATCH", f"/pulls/{number}", (200,), json={"state": "closed"})

    def clone_url(self, token: str) -> str:
        return f"https://x-access-token:{token}@github.com/{self.repo}.git"
