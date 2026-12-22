"""Сколько оперативной памяти свободно прямо сейчас.

Один прогон агента на ноутбуке съедал до 1,3 ГБ. Если взять задачу, когда
памяти уже нет, Windows начнёт выгружать всё на диск, ноутбук встанет колом,
а задача упадёт по таймауту — и сожжёт попытку. Дешевле не брать её вовсе.
"""
from __future__ import annotations

import ctypes
import os


def free_mb() -> float | None:
    """Доступная память в мегабайтах, или None, если не сработал ни один источник.

    Источники по очереди: родной для системы, затем psutil, если стоит, затем
    sysconf. Резервный нужен, чтобы один отказ замера не превращался в «не знаю»
    (замечание Вовы): «не знаю» теперь ставит приём задач на паузу.
    """
    for source in (_windows if os.name == "nt" else _linux, _psutil, _sysconf):
        try:
            value = source()
        except Exception:  # noqa: BLE001 — пробуем следующий источник
            value = None
        if value is not None and value >= 0:
            return value
    return None


def _psutil() -> float | None:
    try:
        import psutil
    except ImportError:
        return None
    return psutil.virtual_memory().available / 1024 / 1024


def _sysconf() -> float | None:
    """Свободные страницы. Грубее MemAvailable (без кэша), но лучше, чем ничего."""
    if not hasattr(os, "sysconf"):
        return None
    pages = os.sysconf("SC_AVPHYS_PAGES")
    size = os.sysconf("SC_PAGE_SIZE")
    return pages * size / 1024 / 1024


def _windows() -> float | None:
    class _Status(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    status = _Status()
    status.dwLength = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return status.ullAvailPhys / 1024 / 1024


def _linux() -> float | None:
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            return parse_meminfo(f.read())
    except OSError:
        return None


def parse_meminfo(text: str) -> float | None:
    """MemAvailable из /proc/meminfo в мегабайтах. Именно Available, а не Free:
    Free не считает кэш, который ядро отдаст по первому требованию, и занижает
    свободную память в разы."""
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) / 1024
    return None
