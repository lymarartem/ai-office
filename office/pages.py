"""Живая ссылка на сайт после Merge.

Сайт, который нельзя открыть по ссылке, заказчику не покажешь: до этого бот
доводил работу до влитого PR, а дальше владелец сам искал, где посмотреть
результат. Здесь — самый короткий путь к ссылке: GitHub Pages публикует ветку
по умолчанию сам, если в репозитории он включён. Бот только узнаёт адрес и
дожидается, пока GitHub соберёт именно влитый коммит.

Включать Pages бот не берётся: это настройка репозитория, делается один раз
руками, и решение, что сайт станет публичным, — за владельцем.
"""
from __future__ import annotations

import asyncio

from office.github import GitHubError

PAGES_WAIT = 180   # сколько ждать сборки, секунд; обычно хватает минуты
PAGES_POLL = 10

SETUP_HINT = ("🌐 У {repo} не включена публикация, поэтому живой ссылки нет.\n"
              "Включить один раз: репозиторий на GitHub → Settings → Pages → "
              "Deploy from a branch → main, папка / (root). После этого каждый "
              "Merge будет обновлять сайт, а ссылку пришлю сам.")


async def follow(gh, repo: str, commit: str, *, wait: float = PAGES_WAIT,
                 poll: float = PAGES_POLL, sleep=asyncio.sleep) -> str:
    """Текст для владельца: ссылка, подсказка или честное «не смог узнать»."""
    try:
        site = await asyncio.to_thread(gh.pages, repo)
    except GitHubError as e:
        if e.status in (401, 403):
            return (f"🌐 Не смог узнать адрес сайта {repo}: токену не хватает права "
                    "Pages (чтение). Добавь его токену — и ссылка будет приходить сама.")
        return f"🌐 Не смог узнать адрес сайта {repo}: {e}"
    if site is None:
        return SETUP_HINT.format(repo=repo)
    url = site.get("html_url") or ""
    waited = 0.0
    while True:
        try:
            build = await asyncio.to_thread(gh.latest_pages_build, repo)
        except GitHubError:
            build = None  # сборку не видно — ссылку всё равно отдадим
        if build and commit and build.get("commit") == commit:
            status = build.get("status")
            if status == "built":
                return f"🌐 Сайт обновлён: {url}"
            if status == "errored":
                why = (build.get("error") or {}).get("message") or "причину GitHub не назвал"
                return f"⚠️ GitHub Pages не собрал сайт ({why}). Старая версия: {url}"
        if waited >= wait:
            return (f"🌐 Сайт: {url}\nСборка нового коммита ещё идёт — "
                    "обычно это минута-две, потом обнови страницу.")
        await sleep(poll)
        waited += poll
