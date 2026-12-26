"""Снятие всего дерева процессов, а не только прямого потомка.

`Popen.kill()` убивает ровно того, кого запустил. Агент на Windows запускается как
`claude.CMD`, которая поднимает `node.exe`; убив `.CMD`, мы оставляем узел работать —
он доедает токены и держит файлы в рабочей папке. На POSIX то же самое с любым
скриптом-обёрткой.

Windows: Job Object. Процесс создаётся в задании с флагом
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, и всё, что он породит, попадает туда же. Выйти из
задания потомок не может — ограничение держит ядро. Это строго надёжнее `taskkill /T`,
который обходит дерево по записям о родителях и не догонит процесс, успевший отцепиться.

Порядок важен: процесс создаётся приостановленным, кладётся в задание и только потом
запускается. Раньше он стартовал сразу, а в задание попадал мгновением позже — и всё,
что он успевал породить в это мгновение, оставалось снаружи и переживало /cancel.

POSIX: группа процессов. Потомок становится лидером новой группы (`setsid`), и сигнал
шлётся всей группе через отрицательный pid.
"""
from __future__ import annotations

import ctypes
import logging
import os
import signal
import subprocess
import threading
import time

logger = logging.getLogger(__name__)

WINDOWS = os.name == "nt"
# Потомок уходит в собственную группу/задание — иначе Ctrl+C в терминале владельца
# прилетел бы и агенту, а снять одно только дерево агента было бы нельзя.
CREATE_NEW_PROCESS_GROUP = 0x00000200
# Процесс создаётся, но не выполняет ни одной инструкции, пока его не разбудят.
CREATE_SUSPENDED = 0x00000004
PROCESS_SUSPEND_RESUME = 0x0800
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

# Что означают коды, которые Windows возвращает на этих шагах чаще всего.
WINDOWS_ERRORS = {
    5: "отказано в доступе — у ручки процесса нет нужного права",
    6: "неверная ручка",
    87: "неверный параметр — не сходится размер или содержимое структуры",
}


def _no_job(step: str, kernel=None) -> None:
    """Записать, на чём сорвалось создание задания, и вернуть None.

    Единственная дверь наружу при отказе: пока их было несколько, одна из них
    молчала, и снаружи это выглядело как исправно работающее задание.
    """
    # get_last_error есть только на Windows: на других системах эта функция
    # вызывается лишь из тестов, и падать там ей незачем.
    code = getattr(ctypes, "get_last_error", lambda: 0)() if kernel is not None else 0
    why = WINDOWS_ERRORS.get(code, "")
    tail = f" вернул ошибку {code}{f' ({why})' if why else ''}" if kernel is not None else ""
    logger.warning("Задание Windows не создано: %s%s. Дерево процессов придётся "
                   "снимать запасным путём.", step, tail)
    return None

PROCESS_SET_QUOTA = 0x0100
# Права, которые нужны, чтобы поместить процесс в задание. PROCESS_SET_QUOTA
# здесь главное: без него AssignProcessToJobObject отвечает ACCESS_DENIED, и
# задание тихо не создаётся — а вместе с ним пропадает и KILL_ON_JOB_CLOSE,
# который не даёт агенту пережить бота. Маска выглядела щедрой (QUERY,
# TERMINATE, STANDARD_RIGHTS_ALL) и при этом не содержала единственного права,
# которое эта функция спрашивает: STANDARD_RIGHTS специфические права не
# включает.
JOB_RIGHTS = (PROCESS_SET_QUOTA
              | 0x0001        # PROCESS_TERMINATE — снимать дерево
              | 0x0400        # PROCESS_QUERY_INFORMATION
              | 0x00100000)   # SYNCHRONIZE


def spawn_kwargs() -> dict:
    """Что добавить в create_subprocess_exec, чтобы дерево можно было снять целиком."""
    if WINDOWS:
        # Приостановленным: ProcessTree сначала положит его в задание и только
        # потом разбудит. Без ProcessTree такой процесс не проснётся никогда.
        return {"creationflags": CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED}
    return {"start_new_session": True}


class ProcessTree:
    """Держит дерево одного запущенного процесса и умеет снять его целиком."""

    def __init__(self, proc, strict: bool | None = None):
        self.proc = proc
        strict = strict_isolation() if strict is None else strict
        # На Windows пик считает ядро, спрашивать можно когда угодно. На POSIX
        # /proc исчезает вместе с процессом, поэтому следим, пока он жив.
        self.watch = None if WINDOWS else _PosixPeak(proc.pid)
        self._pgid = None
        if not WINDOWS:
            try:
                self._pgid = os.getpgid(proc.pid)
            except (ProcessLookupError, OSError, AttributeError):
                pass
        self.job = _attach_job(proc) if WINDOWS else None
        # Строгий режим (по умолчанию): нет задания — нет запуска. Процесс ещё
        # спит и не успел ничего породить, снять его сейчас — чисто. Без задания
        # снимать пришлось бы через taskkill, который не догонит отцепившегося
        # потомка, — то есть гарантии остановки нет, а без неё агента не пускаем.
        # Замечание Вовы: раньше агента будили и без задания.
        if WINDOWS and self.job is None and strict:
            self._kill_group()
            self.close()
            raise RuntimeError(
                "Не запускаю: Windows не дала поместить процесс в Job Object, а без "
                "него нет гарантии, что после отмены не останутся процессы агента. "
                "Причина в журнале. Отключить строгость: STRICT_ISOLATION=0 в .env.")
        # Будим и без задания только в нестрогом режиме: снимать будем хуже, но
        # спящий агент — это задача, которая молча висит до таймаута.
        # Не проснулся — снимаем сразу и говорим, а не ждём таймаута.
        if WINDOWS and not _resume(proc.pid):
            self.kill()
            self.close()
            raise RuntimeError("Агент создан, но не запустился: Windows не дала его "
                               "разбудить. Подробности в журнале.")

    def kill(self) -> bool:
        """Снять дерево и убедиться, что от него ничего не осталось.

        True — подтверждено: живых процессов дерева нет. False — снять пытались,
        но подтвердить не смогли; это записано в журнал с числом оставшихся.
        Исключений не поднимает: процесс мог завершиться и сам.
        """
        if self.job is not None and self.job.terminate():
            left = _wait_until(self.job.active_processes, KILL_CONFIRM_SECONDS)
            if left == 0:
                return True
            logger.error("После остановки в задании остались процессы: %s",
                         "неизвестно сколько" if left is None else left)
            return False
        self._kill_group()
        if WINDOWS:
            # taskkill не отчитывается за отцепившихся потомков: подтвердить нечем.
            logger.warning("Дерево снято запасным путём (taskkill) — остановку всех "
                           "процессов подтвердить нельзя")
            return False
        left = _wait_until(lambda: _posix_group_alive(self._pgid), KILL_CONFIRM_SECONDS)
        if left == 0:
            return True
        logger.error("После остановки в группе процессов остались живые: %s", left)
        return False

    def peak_bytes(self) -> int | None:
        """Пик памяти дерева за этот запуск, или None, если замерить нечем."""
        if self.job is not None:
            return self.job.peak_bytes()
        return self.watch.peak if self.watch is not None else None

    def close(self) -> bool:
        """Отпустить задание. True — всё освобождено; False — ручка осталась.

        Не обнуляем self.job, пока ядро не подтвердило закрытие: потерянная
        ручка — это задание, которое уже нечем опросить и нечем снять.
        """
        if self.watch is not None:
            self.watch.stop()
        if self.job is not None:
            if not self.job.close():
                return False
            self.job = None
        return True

    def _kill_group(self) -> None:
        pid = self.proc.pid
        if WINDOWS:
            # Запасной путь, когда задание создать не вышло: лучше неполно, чем никак.
            # Со своим потолком времени: зависший taskkill не должен держать /cancel.
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                               capture_output=True, check=False, timeout=KILL_TIMEOUT)
            except subprocess.TimeoutExpired:
                logger.error("taskkill не уложился в %s с — дерево могло остаться",
                             KILL_TIMEOUT)
            except OSError as e:
                logger.error("taskkill не запустился: %s", e)
            return
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass


KILL_TIMEOUT = 15          # секунд на запасной taskkill
KILL_CONFIRM_SECONDS = 5   # сколько ждать, пока ядро подтвердит, что дерево пусто


def strict_isolation() -> bool:
    """Не запускать процесс, которого не удалось изолировать. По умолчанию — да."""
    # Пустое значение — «не задано», то есть строго, а не «выключено».
    return os.getenv("STRICT_ISOLATION", "1").strip().lower() not in ("0", "false", "no", "off")


def _wait_until(count, seconds: float, step: float = 0.1):
    """Опрашивать count(), пока не станет 0 или не выйдет время. Последнее значение."""
    deadline = time.monotonic() + seconds
    left = count()
    while left != 0 and time.monotonic() < deadline:
        time.sleep(step)
        left = count()
    return left


def _posix_group_alive(pgid) -> int | None:
    """Сколько живых (не зомби) процессов в группе. None — узнать нечем."""
    if pgid is None or not os.path.isdir("/proc"):
        return None
    alive = 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", encoding="ascii", errors="replace") as f:
                stat = f.read()
        except OSError:
            continue
        # Имя процесса в скобках может содержать пробелы — режем после ")".
        fields = stat[stat.rfind(")") + 2:].split()
        if len(fields) > 2 and fields[2] == str(pgid) and fields[0] != "Z":
            alive += 1
    return alive


class _BasicAccounting(ctypes.Structure):
    """JOBOBJECT_BASIC_ACCOUNTING_INFORMATION: нужен из него ActiveProcesses."""
    _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                ("ThisPeriodTotalUserTime", ctypes.c_int64),
                ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                ("TotalPageFaultCount", ctypes.c_uint32), ("TotalProcesses", ctypes.c_uint32),
                ("ActiveProcesses", ctypes.c_uint32),
                ("TotalTerminatedProcesses", ctypes.c_uint32)]


class _Job:
    """Windows Job Object вокруг одного процесса."""

    def __init__(self, handle, kernel, limits_type=None):
        self.handle = handle
        self.kernel = kernel
        self.limits_type = limits_type

    def peak_bytes(self) -> int | None:
        """Пик памяти всего задания: ядро считает его само, опрашивать не нужно.

        Сюда входит и то, что агент породил сам, — на Windows это `node.exe` под
        `claude.CMD`, то есть как раз тот процесс, который и ест. Считать по
        одному прямому потомку значило бы смотреть на обёртку и видеть почти ноль.
        """
        if self.handle is None or self.limits_type is None:
            return None
        try:
            info = self.limits_type()
            got = ctypes.c_uint32(0)
            ok = self.kernel.QueryInformationJobObject(
                self.handle, 9, ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(got))
            return int(info.PeakJobMemoryUsed) if ok else None
        except Exception as e:  # noqa: BLE001 — без замера работаем, просто без цифры
            logger.debug("Пик памяти задания не прочитан: %s", e)
            return None

    def terminate(self) -> bool:
        if self.handle is None:
            return False
        return bool(self.kernel.TerminateJobObject(self.handle, 1))

    def active_processes(self) -> int | None:
        """Сколько процессов ещё живо в задании. None — спросить не вышло."""
        if self.handle is None:
            return None
        try:
            info = _BasicAccounting()
            got = ctypes.c_uint32(0)
            ok = self.kernel.QueryInformationJobObject(
                self.handle, 1, ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(got))
            return int(info.ActiveProcesses) if ok else None
        except Exception as e:  # noqa: BLE001
            logger.debug("Число процессов задания не прочитано: %s", e)
            return None

    def close(self) -> bool:
        """Закрыть ручку и проверить ответ ядра. False — закрыть не вышло.

        Недействительную ручку (ERROR_INVALID_HANDLE) отпускаем: числом, которое
        ядро уже не признаёт, пользоваться нельзя — оно может оказаться чужой
        ручкой. Любой другой отказ оставляет ручку у нас, чтобы повторить.
        """
        if self.handle is None:
            return True
        if self.kernel.CloseHandle(self.handle):
            self.handle = None
            return True
        err = _last_error(self.kernel)
        logger.error("CloseHandle задания не удался (код %s)", err)
        if err == ERROR_INVALID_HANDLE:
            self.handle = None
        return False


ERROR_INVALID_HANDLE = 6


def _last_error(kernel) -> int | None:
    try:
        return int(ctypes.get_last_error())
    except Exception:  # noqa: BLE001 — на POSIX и в тестах кода ошибки нет
        return getattr(kernel, "last_error", None)


def _attach_job(proc):
    """Создать задание, положить в него процесс и вернуть ручку. None, если не вышло."""
    try:
        import ctypes
        from ctypes import wintypes

        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                              ctypes.c_void_p, wintypes.DWORD]
        k.SetInformationJobObject.restype = wintypes.BOOL
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k.AssignProcessToJobObject.restype = wintypes.BOOL
        k.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k.TerminateJobObject.restype = wintypes.BOOL
        k.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                ctypes.c_void_p, wintypes.DWORD,
                                                ctypes.POINTER(ctypes.c_uint32)]
        k.QueryInformationJobObject.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL

        class _BasicLimits(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                        ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.POINTER(ctypes.c_ulong)),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class _IoCounters(ctypes.Structure):
            _fields_ = [("ReadOperationCount", ctypes.c_ulonglong),
                        ("WriteOperationCount", ctypes.c_ulonglong),
                        ("OtherOperationCount", ctypes.c_ulonglong),
                        ("ReadTransferCount", ctypes.c_ulonglong),
                        ("WriteTransferCount", ctypes.c_ulonglong),
                        ("OtherTransferCount", ctypes.c_ulonglong)]

        class _ExtendedLimits(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", _BasicLimits),
                        ("IoInfo", _IoCounters),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        # Каждый отказ называет себя. Эта функция уже один раз молча возвращала
        # None: не хватало одного права, задание не создавалось вовсе, и вместе
        # с ним не работал KILL_ON_JOB_CLOSE — а снаружи всё выглядело исправно.
        # Выяснять такое вручную по шагам стоит получаса; строка в журнале —
        # ничего.
        job = k.CreateJobObjectW(None, None)
        if not job:
            return _no_job("CreateJobObjectW", k)
        limits = _ExtendedLimits()
        # Задание умирает вместе с последней ручкой — то есть вместе с ботом.
        # Переживший бота агент был бы процессом, которого уже некому остановить.
        # Лимит памяти не ставим: пик Windows считает и без него, а настоящий
        # лимит однажды сработал бы и убил задачу на ровном месте.
        limits.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
        if not k.SetInformationJobObject(job, 9, ctypes.byref(limits),
                                         ctypes.sizeof(limits)):
            k.CloseHandle(job)
            return _no_job("SetInformationJobObject", k)
        handle = k.OpenProcess(JOB_RIGHTS, False, proc.pid)
        if not handle:
            k.CloseHandle(job)
            return _no_job("OpenProcess", k)
        ok = k.AssignProcessToJobObject(job, handle)
        k.CloseHandle(handle)
        if not ok:
            k.CloseHandle(job)
            return _no_job("AssignProcessToJobObject", k)
        return _Job(job, k, _ExtendedLimits)
    except Exception as e:  # noqa: BLE001 — без задания работаем, просто менее надёжно
        return _no_job(f"неожиданная ошибка {type(e).__name__}: {e}", None)


def _resume(pid: int) -> bool:
    """Разбудить процесс, созданный приостановленным. False — если не вышло.

    NtResumeProcess снимает приостановку со всех потоков разом. На процессе,
    который и не спал, она ничего не делает — поэтому вызывать её безопасно
    всегда, а не только когда мы уверены во флаге.
    """
    try:
        from ctypes import wintypes

        k = ctypes.WinDLL("kernel32", use_last_error=True)
        nt = ctypes.WinDLL("ntdll")
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        nt.NtResumeProcess.argtypes = [wintypes.HANDLE]
        nt.NtResumeProcess.restype = ctypes.c_long
        handle = k.OpenProcess(PROCESS_SUSPEND_RESUME, False, pid)
        if not handle:
            logger.error("Не разбудил агента: OpenProcess вернул ошибку %s",
                         ctypes.get_last_error())
            return False
        try:
            status = nt.NtResumeProcess(handle)
        finally:
            k.CloseHandle(handle)
        if status != 0:
            logger.error("Не разбудил агента: NtResumeProcess вернул 0x%08X",
                         status & 0xFFFFFFFF)
            return False
        return True
    except Exception as e:  # noqa: BLE001 — решение принимает вызывающий
        logger.error("Не разбудил агента: %s: %s", type(e).__name__, e)
        return False


class _PosixPeak:
    """Пик памяти дерева на POSIX: опрос, потому что /proc умирает вместе с процессом.

    Смотрим корень и его прямых потомков — этого хватает: агент запускается
    напрямую, без цепочки обёрток, которая есть на Windows. Внуков не обходим
    намеренно: рекурсия по /proc на каждом тике стоила бы дороже, чем точность,
    которую она даёт, а завысить здесь нельзя — RSS родителя и потомка частично
    общий, и сумма и так щедрая.

    Поток демонический: если процесс почему-то не умрёт, он не удержит выход.
    """

    TICK = 0.5

    def __init__(self, pid: int):
        self.pid = pid
        self.peak: int | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"peak:{pid}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self.TICK):
            total = self._sample()
            if total is None:
                return  # процесс кончился: последнее значение и есть пик
            if self.peak is None or total > self.peak:
                self.peak = total

    def _sample(self) -> int | None:
        root = _rss(self.pid)
        if root is None:
            return None
        return root + sum(filter(None, (_rss(kid) for kid in _children(self.pid))))


def _rss(pid: int) -> int | None:
    """Текущая память процесса в байтах, или None, если его больше нет."""
    try:
        with open(f"/proc/{pid}/statm", encoding="ascii") as f:
            pages = int(f.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return None


def _children(pid: int) -> list[int]:
    """Прямые потомки процесса по данным ядра."""
    kids: list[int] = []
    try:
        tasks = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return kids
    for tid in tasks:
        try:
            with open(f"/proc/{pid}/task/{tid}/children", encoding="ascii") as f:
                kids += [int(x) for x in f.read().split()]
        except (OSError, ValueError):
            continue
    return kids
