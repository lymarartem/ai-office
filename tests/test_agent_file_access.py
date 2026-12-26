"""v47: агент не выходит из папки проекта и не читает файлы с ключами.

Живые проверки запускают настоящий Claude Code, а вместо модели — сервер на этой же
машине, который просит вызвать инструменты. Токены не тратятся. Проверять одни флаги
мало: то, что голый Read открывает весь диск, по командной строке не видно.
"""
import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from office.config import Settings
from office.worker import (ALLOWED_TOOLS, agent_args, agent_env, plan_args,
                           review_args)

ROLES = {"work": agent_args, "plan": plan_args, "review": review_args}
SECRET = "SECRET" + "VALUE"


def test_file_tools_are_not_opened_for_the_whole_disk():
    assert not {"Read", "Edit", "Write", "Glob", "Grep"} & set(ALLOWED_TOOLS)


@pytest.mark.parametrize("role", ROLES)
def test_every_role_is_denied_the_env_file(role):
    args = ROLES[role](Settings(agent_cmd="claude"))
    denied = args[args.index("--disallowedTools") + 1].split(",")
    assert {"Read(//**/.env)", "Edit(//**/.env)"} <= set(denied)


def _serve(calls, results):
    """Модель понарошку: просит все вызовы разом, потом заканчивает."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        do_GET = do_HEAD

        def event(self, kind, **data):
            body = json.dumps({"type": kind, **data})
            self.wfile.write(f"event: {kind}\ndata: {body}\n\n".encode())

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
            self.send_response(200)
            if "count_tokens" in self.path or "messages" not in body:
                self.end_headers()
                self.wfile.write(b'{"input_tokens": 1}')
                return
            for message in body["messages"]:
                for part in message["content"] if isinstance(message["content"], list) else []:
                    if part.get("type") == "tool_result":
                        results[part["tool_use_id"]] = (
                            bool(part.get("is_error")), json.dumps(part["content"]))
            ask = bool(body.get("tools")) and not results
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            self.event("message_start", message={
                "id": "m", "type": "message", "role": "assistant", "model": body["model"],
                "content": [], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1}})
            if ask:
                for i, (key, (name, args)) in enumerate(calls.items()):
                    self.event("content_block_start", index=i, content_block={
                        "type": "tool_use", "id": f"toolu_{key}", "name": name, "input": {}})
                    self.event("content_block_delta", index=i, delta={
                        "type": "input_json_delta", "partial_json": json.dumps(args)})
                    self.event("content_block_stop", index=i)
            else:
                self.event("content_block_start", index=0,
                           content_block={"type": "text", "text": ""})
                self.event("content_block_delta", index=0,
                           delta={"type": "text_delta", "text": "ok"})
                self.event("content_block_stop", index=0)
            self.event("message_delta", usage={"output_tokens": 1}, delta={
                "stop_reason": "tool_use" if ask else "end_turn", "stop_sequence": None})
            self.event("message_stop")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.skipif(not shutil.which("claude"), reason="Claude Code не установлен")
@pytest.mark.parametrize("role", ROLES)
def test_real_claude_keeps_the_agent_inside_the_project(tmp_path, role):
    bot, home = tmp_path / "bot", tmp_path / "home"
    repo = bot / "workspace" / "repo"
    repo.mkdir(parents=True)
    home.mkdir()
    (bot / ".env").write_text(f"TOKEN={SECRET}\n", encoding="utf-8")
    (bot / "code.py").write_text("BOTCODE\n", encoding="utf-8")
    (repo / "in.txt").write_text("INSIDE\n", encoding="utf-8")
    calls = {
        "env": ("Read", {"file_path": str(bot / ".env")}),
        "env_grep": ("Grep", {"pattern": "TOKEN", "path": str(bot), "output_mode": "content"}),
        "code": ("Read", {"file_path": str(bot / "code.py")}),
        "code_write": ("Write", {"file_path": str(bot / "new.py"), "content": "x"}),
        "read": ("Read", {"file_path": str(repo / "in.txt")}),
        "grep": ("Grep", {"pattern": "INSIDE", "output_mode": "content"}),
        "write": ("Write", {"file_path": str(repo / "new.txt"), "content": "x"}),
    }
    results = {}
    server = _serve(calls, results)
    # Настройки и вход владельца не трогаем: дом временный, ключ поддельный.
    env = {k: v for k, v in agent_env().items()
           if not k.lower().startswith(("anthropic_", "claude_"))
           and not k.lower().endswith("_proxy")}
    env |= {"HOME": str(home), "USERPROFILE": str(home), "ANTHROPIC_API_KEY": "fake",
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
    try:
        done = subprocess.run(ROLES[role](Settings(agent_cmd="claude")), cwd=repo, env=env,
                              input="go", text=True, encoding="utf-8", errors="replace",
                              capture_output=True, timeout=90)
    finally:
        server.shutdown()
        server.server_close()
    assert len(results) == len(calls), (done.stdout + done.stderr)[-1500:]
    refused = {key: results[f"toolu_{key}"][0] for key in calls}

    assert not any(SECRET in text for _, text in results.values()), "ключ дошёл до агента"
    assert refused["env"]
    assert refused["code_write"] and not (bot / "new.py").exists()
    assert not refused["read"] and not refused["grep"], results
    if role == "work":
        assert refused["code"], "агент читает файлы вне проекта"
        assert not refused["write"] and (repo / "new.txt").exists()
    else:
        assert refused["write"] and not (repo / "new.txt").exists()
