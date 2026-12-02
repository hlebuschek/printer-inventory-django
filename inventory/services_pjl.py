# inventory/services_pjl.py
"""
Опрос по PJL (RAW-порт 9100): сверка SNMP-счётчика и запасной опрос, когда SNMP не ответил.

PJL отдаёт только общий счётчик (INFO PAGECOUNT, лист A3 = 1 страница), серийник (INFO CONFIG, у Kyocera;
у HP LaserJet 3052 серийника нет) и сообщения с панели (INFO STATUS). MAC, разбивки A4/A3 и ч/б/цвет,
уровней тонера нет. Запросы INFO только читают: принтер ничего не печатает и не меняет.

Режим — pjl_mode модели, пусто — как у производителя (contracts.PjlMode):
  off      — порт 9100 не трогаем (устройство без PJL может напечатать запрос как текст);
  collect  — при успешном SNMP-опросе читаем PJL-счётчик в InventoryTask.pjl_total, на опрос не влияет;
  check    — то же + расхождение с SNMP больше PJL_CROSSCHECK_TOLERANCE отклоняет опрос (см. snmp_vs_pjl)
             (Kyocera иногда прибавляет по SNMP счётчик сканирования), а если SNMP не ответил —
             счётчик A4-аппарата снимается по PJL (цветной -> color_a4, ч/б -> bw_a4, по последнему опросу).

Доверие к PJL — по каждому принтеру отдельно (trust_map): PAGECOUNT на разных прошивках считает разное
(стороны дуплекса, служебные страницы, A3 за 2). Отклонение SNMP и запасной опрос работают, только если
в последних PJL_TRUST_SAMPLES успешных SNMP-опросах PJL совпадал с SNMP. Отклонённые сверкой опросы
не успешны и доверие не меняют — защита от счётчика сканирования держится, пока SNMP не придёт в норму.
"""

import logging
import re
import socket
import time
from typing import Dict, Iterable, List, Optional, Tuple

from django.conf import settings
from django.db.models import F, Window
from django.db.models.functions import RowNumber
from django.utils import timezone

from .models import DataSource, InventoryTask, PageCounter, Printer

logger = logging.getLogger(__name__)

UEL = b"\x1b%-12345X"
PJL_PORT = 9100

OFF, COLLECT, CHECK = "off", "collect", "check"


def mode_for(printer: Printer) -> str:
    """Режим PJL для принтера: модель, иначе производитель; без модели — выключен."""
    if not getattr(settings, "PJL_ENABLED", True):
        return OFF
    dm = printer.device_model
    if dm is None:
        return OFF
    return dm.effective_pjl_mode() or OFF


def enabled_for(printer: Printer) -> bool:
    """Запасной опрос (SNMP не ответил) — только в режиме сверки."""
    return mode_for(printer) == CHECK


def _decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1251", "replace")


def pjl_query(ip: str, command: str, timeout: float = 6.0, port: int = PJL_PORT) -> str:
    """Один запрос @PJL INFO ... отдельным соединением; ответ читаем до \\f (конец ответа PJL)."""
    data = UEL + b"@PJL\r\n" + command.encode("ascii") + b"\r\n" + UEL
    buf = b""
    with socket.create_connection((ip, port), timeout=timeout) as s:
        s.sendall(data)
        deadline = time.monotonic() + timeout
        while b"\x0c" not in buf and time.monotonic() < deadline:
            try:
                chunk = s.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            buf += chunk
    text = _decode(buf.split(b"\x0c", 1)[0]).replace("\r", "")
    lines = text.split("\n")
    if lines and lines[0].strip().upper().startswith("@PJL"):
        lines = lines[1:]  # эхо команды
    return "\n".join(lines).strip()


def parse_config_serial(text: str) -> str:
    m = re.search(r'^SERIAL NUMBER\s*=\s*"?([^"\n]*)"?', text, re.M | re.I)
    return m.group(1).strip() if m else ""


def parse_pagecount(text: str) -> Optional[int]:
    m = re.search(r"^\s*(?:PAGECOUNT\s*=\s*)?(\d+)\s*$", text, re.M)
    return int(m.group(1)) if m else None


def parse_status_messages(text: str) -> List[str]:
    """DISPLAY / DISPLAY2 ... из INFO STATUS — то, что сейчас на панели."""
    out = []
    for m in re.finditer(r'^DISPLAY\d*\s*=\s*"([^"]*)"', text, re.M):
        msg = re.sub(r"\s+", " ", m.group(1)).strip(" .")
        if msg:
            out.append(msg)
    return out


def read_device(ip: str, panel: bool = True, timeout: float = 6.0) -> Dict:
    """Серийник, общий счётчик, сообщения панели. OSError — порт недоступен."""
    config = pjl_query(ip, "@PJL INFO CONFIG", timeout=timeout)
    pagecount = pjl_query(ip, "@PJL INFO PAGECOUNT", timeout=timeout)
    status = ""
    if panel:
        try:
            status = pjl_query(ip, "@PJL INFO STATUS", timeout=timeout)
        except OSError:
            pass
    return {
        "serial": parse_config_serial(config),
        "pagecount": parse_pagecount(pagecount),
        "panel": parse_status_messages(status),
    }


def _norm_serial(value: str) -> str:
    return re.sub(r"[^0-9A-Z]", "", (value or "").upper())


def device_format(printer: Printer) -> Tuple[Optional[str], str]:
    """
    По последнему успешному опросу (не PJL): "bw_a4" / "color_a4", либо (None, причина).
    A3-аппарат (были A3-счётчики) — разбивку из общего счётчика не получить, пропускаем.
    """
    last = (
        PageCounter.objects.filter(task__printer=printer, task__status="SUCCESS")
        .exclude(task__data_source=DataSource.PJL)
        .order_by("-task__task_timestamp")
        .first()
    )
    if last is None:
        return None, "нет успешных опросов — неизвестно, A4/A3 и цветной ли аппарат"
    if (last.bw_a3 or 0) > 0 or (last.color_a3 or 0) > 0:
        return None, "A3-аппарат: PJL отдаёт только общий счётчик без разбивки A4/A3"
    if (last.color_a4 or 0) > 0 and not (last.bw_a4 or 0):
        return "color_a4", ""
    return "bw_a4", ""


def fallback_counters(printer: Printer, snmp_error: str) -> Tuple[Optional[Dict], str]:
    """
    Пробует снять счётчик по PJL. Возвращает (counters, note) или (None, причина отказа).
    counters — словарь полей PageCounter; note — пометка для InventoryTask.note.
    """
    field, reason = device_format(printer)
    if field is None:
        return None, reason
    trust = trust_of(printer)
    if not trust["trusted"]:
        return None, f"счётчик по PJL {trust['text']}"
    try:
        dev = read_device(printer.ip_address)
    except OSError as e:
        return None, f"порт {PJL_PORT} недоступен: {e}"
    if not dev["serial"]:
        return None, "PJL не отдал серийный номер"
    if _norm_serial(dev["serial"]) != _norm_serial(printer.serial_number):
        return None, f"серийный номер по PJL {dev['serial']} != {printer.serial_number}"
    if not dev["pagecount"]:
        return None, "PJL не отдал счётчик"

    total = dev["pagecount"]
    counters = {"bw_a3": 0, "bw_a4": 0, "color_a3": 0, "color_a4": 0, "total_pages": total}
    counters[field] = total
    note = f"Счётчик получен по PJL (порт {PJL_PORT}): SNMP не ответил ({snmp_error[:200]}). Расходники не обновлялись."
    if dev["panel"]:
        note += " Панель: " + " / ".join(dev["panel"])
    return counters, note


def crosscheck(printer: Printer, counters: Dict) -> Tuple[Optional[int], str]:
    """
    После успешного SNMP-опроса: (pjl_total для InventoryTask, причина отклонения или "").
    Отклоняем только в режиме check; любые сбои PJL (порт закрыт, нет ответа) опрос не ломают.
    """
    mode = mode_for(printer)
    if mode == OFF:
        return None, ""
    try:
        dev = read_device(printer.ip_address, panel=False, timeout=4.0)
    except OSError as e:
        logger.info(f"PJL crosscheck {printer.ip_address}: порт {PJL_PORT} недоступен: {e}")
        return None, ""
    pjl = dev["pagecount"]
    if not pjl:
        return None, ""
    if dev["serial"] and _norm_serial(dev["serial"]) != _norm_serial(printer.serial_number):
        logger.warning(
            f"PJL crosscheck {printer.ip_address}: серийник по PJL {dev['serial']} != {printer.serial_number}"
        )
        return None, ""
    tolerance = int(getattr(settings, "PJL_CROSSCHECK_TOLERANCE", 50))
    problems = snmp_vs_pjl(counters, pjl, tolerance)
    if not problems:
        return pjl, ""
    logger.warning(f"PJL crosscheck {printer.ip_address} ({mode}): " + "; ".join(problems))
    if mode != CHECK or not dev["serial"]:
        return pjl, ""  # только сбор / не уверены, что это тот же аппарат, — не отклоняем
    trust = trust_of(printer)
    if not trust["trusted"]:
        # PJL этого принтера не доказал, что считает то же, что SNMP, — верим SNMP
        logger.warning(f"PJL crosscheck {printer.ip_address}: не отклоняем, PJL {trust['text']}")
        return pjl, ""
    return pjl, (
        "; ".join(problems) + f" (допуск {tolerance} стр.). Возможно, принтер прибавил по SNMP счётчик сканирования. "
        "Данные отклонены."
    )


def snmp_vs_pjl(counters: Dict, pjl: int, tolerance: int) -> List[str]:
    """
    PJL PAGECOUNT = общий счётчик принтера (печать + копии, лист A3 = 1).
    1) SNMP TOTAL должен совпадать с ним;
    2) A4+A3, которые идут в отчёты, — часть общего: могут быть меньше (A5, Letter, «другие» форматы
       у модифицированного агента не входят), но не больше.
    """
    problems = []
    total = counters.get("total_pages") or 0
    if total and abs(total - pjl) > tolerance:
        problems.append(f"Общий счётчик по SNMP {total} != по PJL (порт {PJL_PORT}) {pjl}, разница {total - pjl:+d}")
    formats = sum(counters.get(k) or 0 for k in ("bw_a4", "bw_a3", "color_a4", "color_a3"))
    if formats - pjl > tolerance:
        problems.append(f"A4+A3 по SNMP {formats} больше общего счётчика по PJL {pjl} на {formats - pjl}")
    return problems


_COUNTER_FIELDS = ("bw_a4", "bw_a3", "color_a4", "color_a3", "total_pages")


def _trust_text(trusted: bool, confirmed: int, needed: int, mismatch: Optional[Dict]) -> str:
    if trusted:
        return f"подтверждён: совпадал с SNMP в последних {needed} опросах"
    if mismatch:
        at = timezone.localtime(mismatch["at"]).strftime("%d.%m %H:%M")
        return (
            f"не подтверждён сверкой с SNMP: {at} по PJL {mismatch['pjl']}, по SNMP {mismatch['snmp']} "
            f"({mismatch['pjl'] - mismatch['snmp']:+d})"
        )
    return f"не подтверждён сверкой с SNMP: совпадений {confirmed} из нужных {needed}"


def trust_map(printer_ids: Iterable[int]) -> Dict[int, Dict]:
    """
    Подтверждён ли PJL у каждого принтера: последние PJL_TRUST_SAMPLES успешных SNMP-опросов (не PJL),
    у которых снят pjl_total, все совпали с SNMP (snmp_vs_pjl). Одним запросом на все принтеры.
    -> {printer_id: {"trusted", "confirmed", "needed", "mismatch": {pjl, snmp, at} | None, "text"}}
    """
    ids = list(printer_ids)
    needed = max(1, int(getattr(settings, "PJL_TRUST_SAMPLES", 3)))
    tolerance = int(getattr(settings, "PJL_CROSSCHECK_TOLERANCE", 50))
    rows = (
        PageCounter.objects.filter(task__printer_id__in=ids, task__status="SUCCESS", task__pjl_total__isnull=False)
        .exclude(task__data_source=DataSource.PJL)
        .annotate(
            rn=Window(
                RowNumber(),
                partition_by=[F("task__printer_id")],
                order_by=[F("task__task_timestamp").desc(), F("task_id").desc()],
            )
        )
        .filter(rn__lte=needed)
        .values("task__printer_id", "task__pjl_total", "task__task_timestamp", "rn", *_COUNTER_FIELDS)
    )
    samples: Dict[int, List[Dict]] = {}
    for r in rows:
        samples.setdefault(r["task__printer_id"], []).append(r)
    out = {}
    for pid in ids:
        confirmed, mismatch = 0, None
        for r in sorted(samples.get(pid, []), key=lambda x: x["rn"]):
            if snmp_vs_pjl(r, r["task__pjl_total"], tolerance):
                snmp = r["total_pages"] or sum(r[k] or 0 for k in _COUNTER_FIELDS[:4])
                mismatch = {"pjl": r["task__pjl_total"], "snmp": snmp, "at": r["task__task_timestamp"]}
                break
            confirmed += 1
        trusted = confirmed >= needed
        out[pid] = {
            "trusted": trusted,
            "confirmed": confirmed,
            "needed": needed,
            "mismatch": mismatch,
            "text": _trust_text(trusted, confirmed, needed, mismatch),
        }
    return out


def trust_of(printer: Printer) -> Dict:
    return trust_map([printer.id])[printer.id]


MODE_LABELS = {OFF: "выключен", COLLECT: "только сбор", CHECK: "сверка + запасной опрос"}
SKIP_PREFIX = "PJL: "


def panel_from_note(note: str) -> str:
    return note.split("Панель: ", 1)[1].strip() if note and "Панель: " in note else ""


def attach_hung_info(rows) -> None:
    """
    Для страницы зависших (HungPrinter): hp.pjl_mode / pjl_mode_label, hp.pjl_ok — последняя задача со счётчиком
    по PJL, hp.pjl_panel — что было на панели, hp.pjl_skip — почему PJL не помог в последний раз (если это позже).
    """
    ids = [hp.printer_id for hp in rows]
    if not ids:
        return
    ok = {
        t.printer_id: t
        for t in InventoryTask.objects.filter(printer_id__in=ids, data_source=DataSource.PJL, status="SUCCESS")
        .order_by("printer_id", "-task_timestamp")
        .distinct("printer_id")
    }
    skip = {
        t.printer_id: t
        for t in InventoryTask.objects.filter(printer_id__in=ids, status="FAILED", note__startswith=SKIP_PREFIX)
        .order_by("printer_id", "-task_timestamp")
        .distinct("printer_id")
    }
    trust = trust_map(ids)
    for hp in rows:
        hp.pjl_mode = mode_for(hp.printer)
        hp.pjl_trust = trust[hp.printer_id] if hp.pjl_mode != OFF else None
        hp.pjl_mode_label = MODE_LABELS.get(hp.pjl_mode, hp.pjl_mode)
        hp.pjl_ok = ok.get(hp.printer_id)
        hp.pjl_panel = panel_from_note(hp.pjl_ok.note) if hp.pjl_ok else ""
        s = skip.get(hp.printer_id)
        newer = s and (hp.pjl_ok is None or s.task_timestamp > hp.pjl_ok.task_timestamp)
        hp.pjl_skip = s.note[len(SKIP_PREFIX) :] if newer else ""
        hp.pjl_skip_at = s.task_timestamp if newer else None
