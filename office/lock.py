"""Замок на один экземпляр бота.

Два запущенных бота дерутся за getUpdates: Telegram отдаёт сообщение кому-то одному,
и команды пропадают без единой ошибки в логе. Блокировку снимает сама операционная
система при завершении процесса, поэтому зависших замков после падения не остаётся.

Про Windows: msvcrt.locking блокирует байт по текущей позиции в файле, и запись в этот
же байт потом запрещена даже своему процессу. Поэтому замок ставится далеко за концом
файла, а pid пишется в начало — области не пересекаются, и файл остаётся читаемым.
"""
import os
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

LOCK_OFFSET = 1 << 20  # байт, который мы только блокируем и никогда не пишем
PID_WIDTH = 32


class AlreadyRunning(RuntimeError):
    pass


class SingleInstance:
    """Файловый замок. Держит файл открытым всё время работы процесса."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._fh = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "r+b" if self.path.exists() else "w+b")
        try:
            self._lock(fh)
        except OSError as e:
            fh.close()
            raise AlreadyRunning(self._busy_message()) from e
        self._fh = fh
        self._write_pid(fh)

    def _busy_message(self) -> str:
        """Человеку нужно знать, какое именно окно закрывать, а не что «замок занят»."""
        owner = self.pid()
        if owner is None:
            return (f"Бот уже запущен (замок {self.path}), но чей процесс — определить не вышло. "
                    "Закрой окно, в котором он работает.")
        kill = (f"Stop-Process -Id {owner}" if os.name == "nt" else f"kill {owner}")
        return (f"Бот уже запущен, процесс {owner}. Закрой то окно, где он крутится, "
                f"или заверши его: {kill}")

    def _lock(self, fh) -> None:
        if os.name == "nt":
            fh.seek(LOCK_OFFSET)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _write_pid(self, fh) -> None:
        try:
            fh.seek(0)
            fh.write(str(os.getpid()).ljust(PID_WIDTH).encode("ascii"))
            fh.flush()
        except OSError:
            pass  # pid — удобство для человека, на работу замка он не влияет

    def pid(self) -> int | None:
        """Чей замок, по записи в файле. None, если прочитать не удалось."""
        try:
            raw = self.path.read_bytes()[:PID_WIDTH].decode("ascii").strip()
        except (OSError, UnicodeDecodeError):
            return None
        return int(raw) if raw.isdigit() else None

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if os.name == "nt":
                self._fh.seek(LOCK_OFFSET)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass  # процесс всё равно завершается, замок снимет система
        finally:
            self._fh.close()
            self._fh = None

    def __enter__(self) -> "SingleInstance":
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()
