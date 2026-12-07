"""Минимальный клиент GitHub REST API: issues и pull requests."""
import logging

import requests

logger = logging.getLogger(__name__)

API = "https://api.github.com"


class GitHubError(RuntimeError):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status  # HTTP-код ответа GitHub (0 — не из ответа)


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

    def _call(self, method: str, path: str, ok: tuple[int, ...], repo: str | None = None,
              **kw) -> dict:
        resp = self.http.request(method, f"{API}/repos/{repo or self.repo}{path}",
                                 timeout=30, **kw)
        if resp.status_code not in ok:
            raise GitHubError(f"{method} {path} → HTTP {resp.status_code}: {resp.text[:200]}",
                              resp.status_code)
        return resp.json() if resp.content else {}

    def create_issue(self, title: str, body: str = "", repo: str | None = None) -> dict:
        d = self._call("POST", "/issues", (201,), repo=repo,
                       json={"title": title, "body": body, "labels": ["agent"]})
        return {"number": d["number"], "url": d["html_url"], "title": d["title"]}

    def open_agent_issues(self, label: str = "agent") -> list[dict]:
        """Открытые issues с меткой агента (без PR), старые первыми."""
        items = self._call("GET", "/issues", (200,), params={
            "state": "open", "labels": label, "sort": "created",
            "direction": "asc", "per_page": 50})
        return [{"number": i["number"], "title": i["title"], "body": i.get("body") or ""}
                for i in items if "pull_request" not in i]

    def has_open_pr(self, branch: str) -> bool:
        owner = self.repo.split("/")[0]
        items = self._call("GET", "/pulls", (200,),
                           params={"state": "open", "head": f"{owner}:{branch}"})
        return bool(items)

    def comment(self, number: int, text: str) -> None:
        self._call("POST", f"/issues/{number}/comments", (201,), json={"body": text})

    def create_pr(self, head: str, base: str, title: str, body: str,
                  repo: str | None = None) -> dict:
        d = self._call("POST", "/pulls", (201,), repo=repo,
                       json={"head": head, "base": base, "title": title, "body": body})
        return {"number": d["number"], "url": d["html_url"]}

    def merge_pr(self, number: int, sha: str, repo: str | None = None) -> None:
        """Мерж только того коммита, который проверили. Если голова PR успела измениться,
        GitHub вернёт 409 и ничего не смёржит."""
        if not sha:
            raise ValueError("merge_pr: нужен sha проверенного коммита")
        self._call("PUT", f"/pulls/{number}/merge", (200,), repo=repo,
                   json={"merge_method": "squash", "sha": sha})

    def close_pr(self, number: int) -> None:
        self._call("PATCH", f"/pulls/{number}", (200,), json={"state": "closed"})

    def clone_url(self, token: str, repo: str | None = None) -> str:
        return f"https://x-access-token:{token}@github.com/{repo or self.repo}.git"
