# inventory/selenium_guard.py
"""
Учёт процессов Selenium (msedgedriver/chromedriver и браузер под ним), чтобы они не копились в памяти.

driver.quit() закрывает драйвер и браузер, но только если до него дошло дело. Если процесс-владелец
убит (перезапуск daphne при деплое, kill воркера по жёсткому лимиту Celery), драйвер с браузером
остаются сиротами — по ~250 МБ каждый, навсегда. Поэтому:
  - каждый запущенный драйвер записывается в файл: владелец (pid нашего процесса) + pid драйвера
    и его дочерних процессов;
  - при следующем запуске браузера (и раз в 30 с в процессе с живыми сессиями записи) записи, чей
    владелец уже мёртв, добиваются — драйвер и всё его дерево процессов;
  - перед kill проверяется, что по pid действительно драйвер/браузер (pid мог достаться другому
    процессу).
Linux и macOS (через ps); на Windows — ничего не делает.
"""

import json
import logging
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from typing import Dict, List

logger = logging.getLogger(__name__)

PIDS_FILE = os.path.join(tempfile.gettempdir(), "printer_inventory_selenium_pids.json")
# Что можно убивать: сам драйвер или браузер, запущенный им (у таких есть --enable-automation/--headless,
# у вспомогательных процессов — --type=). Обычный браузер пользователя под это не попадает.
BROWSER_RE = re.compile(r"msedgedriver|chromedriver|--enable-automation|--headless|--type=", re.I)
_LOCK = threading.Lock()
SUPPORTED = os.name == "posix"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _processes() -> Dict[int, tuple]:
    """pid -> (ppid, command)."""
    try:
        out = subprocess.run(["ps", "-eo", "pid=,ppid=,command="], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return {}
    procs = {}
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            procs[int(parts[0])] = (int(parts[1]), parts[2] if len(parts) > 2 else "")
    return procs


def _tree(root: int, procs: Dict[int, tuple]) -> List[int]:
    """root и все его потомки."""
    children: Dict[int, List[int]] = {}
    for pid, (ppid, _) in procs.items():
        children.setdefault(ppid, []).append(pid)
    out, stack = [], [root]
    while stack:
        pid = stack.pop()
        if pid in procs and pid not in out:
            out.append(pid)
            stack.extend(children.get(pid, []))
    return out


def _driver_pid(driver) -> int:
    try:
        return int(driver.service.process.pid)
    except Exception:
        return 0


def _load() -> List[Dict]:
    try:
        with open(PIDS_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save(records: List[Dict]):
    tmp = f"{PIDS_FILE}.{os.getpid()}"
    try:
        with open(tmp, "w") as f:
            json.dump(records, f)
        os.replace(tmp, PIDS_FILE)
    except Exception as e:
        logger.warning(f"selenium_guard: не записать {PIDS_FILE}: {e}")


def _locked(fn):
    """Read-modify-write файла под блокировкой (несколько процессов: daphne, воркеры)."""

    def wrapper(*args, **kwargs):
        with _LOCK:
            try:
                import fcntl

                lock = open(PIDS_FILE + ".lock", "w")
                fcntl.flock(lock, fcntl.LOCK_EX)
            except Exception:
                lock = None
            try:
                return fn(*args, **kwargs)
            finally:
                if lock:
                    lock.close()

    return wrapper


@_locked
def track(driver):
    """Записать только что созданный драйвер (и уже запущенный под ним браузер)."""
    pid = _driver_pid(driver)
    if not SUPPORTED or not pid:
        return
    records = [r for r in _load() if r.get("driver") != pid]
    records.append({"owner": os.getpid(), "driver": pid, "pids": _tree(pid, _processes()), "at": int(time.time())})
    _save(records)


@_locked
def untrack(driver):
    pid = _driver_pid(driver)
    if not SUPPORTED or not pid:
        return
    _save([r for r in _load() if r.get("driver") != pid])


def _kill(pids: List[int], procs: Dict[int, tuple]) -> int:
    targets = [p for p in pids if p in procs and BROWSER_RE.search(procs[p][1]) and p != os.getpid()]
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in targets:
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        if sig == signal.SIGTERM:
            deadline = time.time() + 3
            while time.time() < deadline and any(_alive(p) for p in targets):
                time.sleep(0.2)
        targets = [p for p in targets if _alive(p)]
        if not targets:
            break
    return len(targets)


def quit_driver(driver):
    """driver.quit(), а если драйвер или браузер после этого живы — добить всё дерево."""
    if not driver:
        return
    pid = _driver_pid(driver)
    tree = _tree(pid, _processes()) if SUPPORTED and pid else []
    try:
        driver.quit()
    except Exception as e:
        logger.warning(f"selenium_guard: driver.quit(): {e}")
    if tree:
        procs = _processes()
        left = [p for p in tree if p in procs]
        if left:
            _kill(left, procs)
    untrack(driver)


@_locked
def kill_orphans() -> int:
    """Добить драйверы, чей владелец умер. Возвращает число убитых процессов."""
    if not SUPPORTED:
        return 0
    records = _load()
    if not records:
        return 0
    procs = _processes()
    keep, killed = [], 0
    for r in records:
        owner = int(r.get("owner") or 0)
        if owner and _alive(owner):
            keep.append(r)
            continue
        pids = set(int(p) for p in r.get("pids") or [])
        if r.get("driver"):
            pids |= set(_tree(int(r["driver"]), procs))
        for p in list(pids):  # браузер мог уже отцепиться от драйвера — его потомки тоже
            pids |= set(_tree(p, procs))
        alive = [p for p in pids if p in procs and BROWSER_RE.search(procs[p][1])]
        if alive:
            _kill(alive, procs)
            killed += len(alive)
            logger.warning(f"selenium_guard: добиты процессы браузера от умершего процесса {owner}: {sorted(alive)}")
    _save(keep)
    return killed
