"""Проверка замера пиковой памяти на этой машине.

Запуск:  .venv\\Scripts\\python tools\\check-peak.py

Печатает, что вернул каждый шаг. Нужен, потому что ветка для Windows пишется
вслепую: проверить её можно только там, где она работает.
"""
import subprocess
import sys
import time

sys.path.insert(0, ".")
from office import proctree  # noqa: E402

HOG = "a = bytearray(90 * 1024 * 1024)\nimport time; time.sleep(1.5)\n"

print("платформа:", sys.platform, "| WINDOWS =", proctree.WINDOWS)
proc = subprocess.Popen([sys.executable, "-c", HOG])
tree = proctree.ProcessTree(proc)
print("задание создано:", tree.job is not None)
if tree.job is not None:
    print("  тип структуры:", tree.job.limits_type)
    print("  ручка:", tree.job.handle)

time.sleep(0.8)
print("пик на живом процессе:", tree.peak_bytes())
proc.wait()
time.sleep(0.2)
peak = tree.peak_bytes()
print("пик после завершения:", peak, "" if peak is None else f"({peak / 1024 / 1024:.0f} МБ)")

if tree.job is not None and peak in (None, 0):
    import ctypes
    info = tree.job.limits_type()
    got = ctypes.c_uint32(0)
    ok = tree.job.kernel.QueryInformationJobObject(
        tree.job.handle, 9, ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(got))
    print("  QueryInformationJobObject вернул:", bool(ok),
          "| GetLastError:", ctypes.get_last_error() if not ok else 0)
    print("  PeakJobMemoryUsed:", info.PeakJobMemoryUsed)
    print("  PeakProcessMemoryUsed:", info.PeakProcessMemoryUsed)
    print("  JobMemoryLimit:", info.JobMemoryLimit)
    print("  LimitFlags:", hex(info.BasicLimitInformation.LimitFlags))
tree.close()
