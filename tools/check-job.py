"""Где именно отказывает создание Job Object на этой машине.

Повторяет шаги office/proctree._attach_job по одному и печатает код ошибки
Windows после каждого. Нужен потому, что в самом _attach_job любой отказ
превращается в None без объяснения, и снаружи видно только результат.

Запуск:  .venv\\Scripts\\python tools\\check-job.py
"""
import ctypes
import subprocess
import sys
from ctypes import wintypes

if sys.platform != "win32":
    raise SystemExit("Этот скрипт только для Windows.")

k = ctypes.WinDLL("kernel32", use_last_error=True)
k.CreateJobObjectW.restype = wintypes.HANDLE
k.OpenProcess.restype = wintypes.HANDLE


class Basic(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.POINTER(ctypes.c_ulong)),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD)]


class Io(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in
                ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                 "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class Ext(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", Io),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


def try_flags(name, flags, mem_limit, rights=0x0400 | 0x0001 | 0x1F0000):
    print(f"\n--- {name}: LimitFlags={hex(flags)}, JobMemoryLimit={mem_limit}")
    job = k.CreateJobObjectW(None, None)
    print("  CreateJobObjectW:", job, "| err:", ctypes.get_last_error())
    if not job:
        return
    limits = Ext()
    limits.BasicLimitInformation.LimitFlags = flags
    if mem_limit:
        limits.JobMemoryLimit = mem_limit
    ok = k.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
    print("  SetInformationJobObject:", bool(ok), "| err:", ctypes.get_last_error())
    if not ok:
        k.CloseHandle(job)
        return
    proc = subprocess.Popen([sys.executable, "-c",
                             "a=bytearray(90*1024*1024)\nimport time;time.sleep(1.2)"])
    h = k.OpenProcess(rights, False, proc.pid)
    print("  OpenProcess:", h, "| err:", ctypes.get_last_error())
    if h:
        assigned = k.AssignProcessToJobObject(job, h)
        print("  AssignProcessToJobObject:", bool(assigned), "| err:", ctypes.get_last_error())
        k.CloseHandle(h)
        if assigned:
            proc.wait()
            info = Ext()
            got = wintypes.DWORD(0)
            r = k.QueryInformationJobObject(job, 9, ctypes.byref(info),
                                            ctypes.sizeof(info), ctypes.byref(got))
            print("  QueryInformationJobObject:", bool(r), "| err:", ctypes.get_last_error())
            print("  PeakJobMemoryUsed:", info.PeakJobMemoryUsed,
                  f"({info.PeakJobMemoryUsed / 1024 / 1024:.0f} МБ)")
            print("  PeakProcessMemoryUsed:", info.PeakProcessMemoryUsed)
    try:
        proc.kill()
    except Exception:
        pass
    k.CloseHandle(job)


print("Python:", sys.version)
print("ctypes.sizeof(Ext):", ctypes.sizeof(Ext))
SET_QUOTA = 0x0100 | 0x0001 | 0x0400 | 0x00100000  # SET_QUOTA|TERMINATE|QUERY|SYNCHRONIZE

try_flags("как было: без PROCESS_SET_QUOTA", 0x00002000, 0)
try_flags("с PROCESS_SET_QUOTA, без лимита памяти", 0x00002000, 0, SET_QUOTA)
try_flags("с PROCESS_SET_QUOTA и лимитом 8 ГБ", 0x00002000 | 0x00000200, 8 << 30, SET_QUOTA)
