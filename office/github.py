"""Минимальный клиент GitHub REST API: issues и pull requests."""
import logging

import requests

logger = logging.getLogger(__name__)

API = "https://api.github.com"


class GitHubError(RuntimeError):
    """Ошибка от GitHub или наш собственный диагноз поверх неё.

    `hint` — объяснение, которое можно показать владельцу как есть. Без него
    сообщение приходится обобщать: ответ GitHub написан по-английски, часто это
    кусок JSON, и владельцу он ничего не говорит. А вот когда причину выяснили
    мы сами, обобщать её — значит выбросить готовый ответ и заменить догадкой.
    """

    def __init__(self, message: str, status: int = 0, hint: str = ""):
        super().__init__(message)
        self.status = status  # HTTP-код ответа GitHub (0 — не из ответа)
        self.hint = hint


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

    def check_access(self, repo: str) -> None:
        """Может ли ЭТОТ токен работать с репозиторием. Иначе GitHubError.

        Раньше здесь смотрели `permissions.push` из ответа о репозитории, и это
        был честный ответ на бесполезный вопрос. Поле считается по правам
        владельца, а не токена: публичный репозиторий читается вообще без
        разрешения, а владельцу push положен всегда. Проверка давала зелёный на
        репозиторий, которого токен не касался, и провал всплывал потом — при
        первой же записи, кодом 403 и без связи с командой, которая его вызвала.

        Теперь спрашиваем то, что GitHub считает по токену: список соавторов он
        отдаёт только обладателю push. Побочных действий у запроса нет.

        Чего это по-прежнему не ловит: токен с доступом к репозиторию, но без
        права на Issues. Такое всплывёт на первой записи — зато с понятным
        сообщением, а не молча.
        """
        d = self._call("GET", "", (200,), repo=repo)
        if not d.get("has_issues", True):
            raise GitHubError(f"в {repo} выключены Issues — агенту негде брать задачи", 403,
                              hint=f"В репозитории {repo} выключены Issues, а агент берёт "
                                   "задачи только оттуда. Включи их в настройках "
                                   "репозитория: Settings → General → Features → Issues.")
        try:
            self._call("GET", "/collaborators", (200,), repo=repo,
                       params={"per_page": 1})
        except GitHubError as e:
            if e.status in (401, 403, 404):
                raise GitHubError(
                    f"токен не даёт писать в {repo}. Добавь репозиторий в "
                    "Repository access токена и выдай права Contents, Issues и "
                    "Pull requests.", 403,
                    hint=f"Токен не даёт писать в {repo}. Проверь у него две вещи: "
                         "репозиторий добавлен в Repository access, и выданы права "
                         "Contents, Issues и Pull requests.") from e
            raise

    def create_issue(self, title: str, body: str = "", repo: str | None = None) -> dict:
        d = self._call("POST", "/issues", (201,), repo=repo,
                       json={"title": title, "body": body, "labels": ["agent"]})
        return {"number": d["number"], "url": d["html_url"], "title": d["title"]}

    def open_agent_issues(self, label: str = "agent",
                          repo: str | None = None) -> list[dict]:
        """Открытые issues с меткой агента (без PR), старые первыми.

        Репозиторий обязателен по смыслу: раньше метод всегда читал тот, что в
        .env, а прочитанное помечалось активным проектом. Задача из одного
        репозитория уехала бы делаться в другой.
        """
        items = self._call("GET", "/issues", (200,), repo=repo, params={
            "state": "open", "labels": label, "sort": "created",
            "direction": "asc", "per_page": 50})
        return [{"number": i["number"], "title": i["title"], "body": i.get("body") or ""}
                for i in items if "pull_request" not in i]

    def has_open_pr(self, branch: str) -> bool:
        """Открыт ли PR из ветки. Ветки agent/issue-N есть у каждого проекта, поэтому
        чужой проект указывают явно: «owner/repo:ветка» (в имени ветки «:» запрещено)."""
        repo, _, branch = branch.rpartition(":")
        repo = repo or self.repo
        owner = repo.split("/")[0]
        items = self._call("GET", "/pulls", (200,), repo=repo,
                           params={"state": "open", "head": f"{owner}:{branch}"})
        return bool(items)

    def open_agent_prs(self, repo: str | None = None) -> list[tuple[int, int]]:
        """Открытые PR агента: (номер PR, номер задачи из ветки agent/issue-N)."""
        items = self._call("GET", "/pulls", (200,), repo=repo,
                           params={"state": "open", "per_page": 100})
        out = []
        for pr in items if isinstance(items, list) else []:
            ref = (pr.get("head") or {}).get("ref", "")
            if ref.startswith("agent/issue-") and ref[len("agent/issue-"):].isdigit():
                out.append((int(pr["number"]), int(ref[len("agent/issue-"):])))
        return out

    def comment(self, number: int, text: str, repo: str | None = None) -> None:
        self._call("POST", f"/issues/{number}/comments", (201,), repo=repo,
                   json={"body": text})

    def create_pr(self, head: str, base: str, title: str, body: str,
                  repo: str | None = None) -> dict:
        d = self._call("POST", "/pulls", (201,), repo=repo,
                       json={"head": head, "base": base, "title": title, "body": body})
        return {"number": d["number"], "url": d["html_url"]}

    def merge_pr(self, number: int, sha: str, repo: str | None = None) -> str:
        """Мерж только того коммита, который проверили. Если голова PR успела измениться,
        GitHub вернёт 409 и ничего не смёржит.

        Возвращает коммит, который появился в основной ветке. При squash он
        другой, чем проверенный: именно его потом собирает GitHub Pages.
        """
        if not sha:
            raise ValueError("merge_pr: нужен sha проверенного коммита")
        d = self._call("PUT", f"/pulls/{number}/merge", (200,), repo=repo,
                       json={"merge_method": "squash", "sha": sha})
        return d.get("sha", "")

    def checks(self, sha: str, repo: str | None = None) -> list[dict]:
        """Проверки GitHub (Actions и прочие check runs) на коммите: имя, статус, итог."""
        d = self._call("GET", f"/commits/{sha}/check-runs", (200,), repo=repo,
                       params={"per_page": 100})
        return [{"name": r.get("name", ""), "status": r.get("status", ""),
                 "conclusion": r.get("conclusion")} for r in d.get("check_runs", [])]

    def _maybe(self, path: str, repo: str | None) -> dict | None:
        """GET, где 404 значит «этого нет», а не ошибку."""
        try:
            return self._call("GET", path, (200,), repo=repo)
        except GitHubError as e:
            if e.status == 404:
                return None
            raise

    def pages(self, repo: str | None = None) -> dict | None:
        """Настройки GitHub Pages: html_url и прочее. None — публикация не включена."""
        return self._maybe("/pages", repo)

    def latest_pages_build(self, repo: str | None = None) -> dict | None:
        """Последняя сборка Pages: commit и status (built, building, errored)."""
        return self._maybe("/pages/builds/latest", repo)

    def close_pr(self, number: int, repo: str | None = None) -> None:
        self._call("PATCH", f"/pulls/{number}", (200,), repo=repo, json={"state": "closed"})

    def clone_url(self, token: str, repo: str | None = None) -> str:
        """Адрес без токена: git пишет его в .git/config рабочей копии, а её читает
        агент. Токен git получает через окружение — см. worker.git_auth_env."""
        return f"https://github.com/{repo or self.repo}.git"
