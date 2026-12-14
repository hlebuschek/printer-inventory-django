# inventory/services_reboot.py
"""
Принтеры с зависшим SNMP: поиск, ночная перезагрузка через веб-интерфейс, проверка результата.

Зависший — за REBOOT_HUNG_HOURS (24 ч) ни одного ответа по SNMP, но веб отвечает
(GET перед каждым опросом, services._http_check). Такие принтеры после перезагрузки обычно
снова отдают SNMP. Перезагрузку ставит человек («на ночь»), выполняется она в окне
REBOOT_WINDOW_START..REBOOT_WINDOW_END по времени сервера по сценарию модели (RebootScenario).

Защита от перезагрузки чужого устройства: шаг «Сверить серийник» обязан пройти до шагов,
помеченных как перезагрузка, — иначе команда не отправляется.
"""

import logging
import re
import time
from datetime import timedelta
from typing import Dict, List, Optional, Tuple

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from django.utils import timezone

from .models import (
    ConnectionType,
    DataSource,
    HungPrinter,
    InventoryTask,
    PollingMethod,
    Printer,
    PrinterRebootLog,
    RebootScenario,
)
from .utils import probe_web

logger = logging.getLogger(__name__)

# Ошибки опроса, при которых принтер не ответил по SNMP (тексты из services.run_inventory_for_printer).
# «MAC уже занят», «серийник не совпал» и т.п. — SNMP ответил, такие FAILED зависанием не считаем.
SNMP_ERROR_PREFIXES = (
    "GLPI failed",
    "XML missing",
    "No valid page counters",
    "XML parse error",
    "SNMP failed",
    "SNMP XML parse error",
)

ACTION_TYPES = {
    "open": "Открыть страницу",
    "click": "Клик",
    "send_keys": "Ввод текста",
    "wait": "Пауза",
    "accept_alert": "Подтвердить диалог",
    "switch_frame": "Перейти во фрейм",
    "check_serial": "Сверить серийник",
    "check_mac": "Сверить MAC",
    "key": "Нажать клавишу",
}
KEYS = {"Enter": "ENTER", "Tab": "TAB", "Escape": "ESCAPE", "Space": "SPACE"}
# Шаг, помеченный reboot=True, отправляет перезагрузку: в тесте не выполняется
REBOOT_STEP_TYPES = {"click", "accept_alert", "send_keys"}

DETECT_CACHE_KEY = "printer_reboot:detect"


def _setting(name, default):
    return getattr(settings, name, default)


def hung_hours() -> int:
    return int(_setting("REBOOT_HUNG_HOURS", 24))


# ──────────────────────────────────────────────────────────────────────────────
# ПОИСК ЗАВИСШИХ
# ──────────────────────────────────────────────────────────────────────────────


def _snmp_error_q(prefix="") -> Q:
    q = Q()
    for p in SNMP_ERROR_PREFIXES:
        q |= Q(**{f"{prefix}error_message__startswith": p})
    return q


def _polled_printers(since):
    """Активные сетевые принтеры с SNMP-опросом и признаками за окно since..сейчас."""
    window = InventoryTask.objects.filter(printer=OuterRef("pk"), task_timestamp__gte=since)
    # Счётчик, снятый по PJL (порт 9100), — не ответ SNMP: принтер остаётся зависшим
    last_task = (
        InventoryTask.objects.filter(printer=OuterRef("pk"))
        .exclude(data_source=DataSource.PJL)
        .order_by("-task_timestamp")
    )
    return (
        Printer.objects.filter(
            is_active=True,
            connection_type=ConnectionType.NETWORK,
            polling_method__in=[PollingMethod.SNMP, PollingMethod.HYBRID],
        )
        .annotate(
            polled=Exists(window),
            # SNMP ответил: успех/ошибка валидации или FAILED не из-за SNMP
            answered=Exists(window.exclude(data_source=DataSource.PJL).exclude(Q(status="FAILED") & _snmp_error_q())),
            last_success=Subquery(last_task.filter(status="SUCCESS").values("task_timestamp")[:1]),
            last_error_msg=Subquery(last_task.values("error_message")[:1]),
        )
        .filter(polled=True)
    )


def _success_since(printer_id: int, since) -> bool:
    return (
        InventoryTask.objects.filter(printer_id=printer_id, status="SUCCESS", task_timestamp__gt=since)
        .exclude(data_source=DataSource.PJL)
        .exists()
    )


def detect_hung(now=None) -> Dict:
    """
    Обновляет HungPrinter по истории опросов. Возвращает счётчики.

    Если «зависли» больше REBOOT_MASS_FAILURE_SHARE опрошенных принтеров — это сбой у нас
    (GLPI-агент, сеть сервера), а не у принтеров: состояния не трогаем.
    """
    now = now or timezone.now()
    since = now - timedelta(hours=hung_hours())

    polled = _polled_printers(since)
    polled_total = polled.count()
    candidates = list(
        polled.filter(answered=False, last_success__isnull=False).select_related("device_model__manufacturer")
    )

    share = float(_setting("REBOOT_MASS_FAILURE_SHARE", 0.3))
    if polled_total and len(candidates) > 20 and len(candidates) / polled_total > share:
        msg = (
            f"Не ответили по SNMP {len(candidates)} из {polled_total} принтеров — похоже на сбой опроса "
            "на нашей стороне, состояния не меняли"
        )
        logger.warning(f"printer_reboot: {msg}")
        return {"polled": polled_total, "hung": 0, "web_error": 0, "offline": 0, "recovered": 0, "mass_failure": msg}

    existing = {hp.printer_id: hp for hp in HungPrinter.objects.filter(printer__in=[p.id for p in candidates])}
    stats = {"polled": polled_total, "hung": 0, "web_error": 0, "offline": 0, "recovered": 0, "mass_failure": ""}

    for p in candidates:
        web_state = web_state_of(p, since)
        stats[{HungPrinter.HUNG: "hung", HungPrinter.WEB_ERROR: "web_error"}.get(web_state, "offline")] += 1
        info = {
            "checked_at": now,
            "last_success_at": p.last_success,
            "last_error": p.last_error_msg or "",
            "http_ok": p.http_ok,
            "http_checked_at": p.http_checked_at,
            "http_code": p.http_code,
            "http_note": p.http_note,
        }
        hp = existing.get(p.id)
        if hp is None:
            HungPrinter.objects.create(printer=p, state=web_state, detected_at=now, **info)
            continue
        if hp.state == HungPrinter.RECOVERED:
            info.update(state=web_state, detected_at=now, message="", recovered_at=None)
        elif hp.state in WEB_STATES:
            info["state"] = web_state
        # SCHEDULED/QUEUED/RUNNING/WAIT_POLL/FAILED/NOT_HELPED — состояние ведёт перезагрузка
        for field, value in info.items():
            setattr(hp, field, value)
        hp.save()

    # Закрываем тех, кто снова отвечает
    candidate_ids = {p.id for p in candidates}
    open_rows = (
        HungPrinter.objects.exclude(state__in=[HungPrinter.RECOVERED, HungPrinter.QUEUED, HungPrinter.RUNNING])
        .exclude(printer_id__in=candidate_ids)
        .select_related("printer")
    )
    for hp in open_rows:
        if not hp.printer.is_active:
            hp.delete()
            continue
        if _success_since(hp.printer_id, hp.detected_at):
            _mark_recovered(hp, now, "Снова отвечает по SNMP")
            stats["recovered"] += 1
    return stats


WEB_STATES = (HungPrinter.HUNG, HungPrinter.WEB_ERROR, HungPrinter.OFFLINE)


def web_state_of(printer: Printer, since) -> str:
    """По последней HTTP-проверке перед опросом: веб жив / отдаёт ошибку / не отвечает (или давно не проверяли)."""
    if printer.http_checked_at is None or printer.http_checked_at < since:
        return HungPrinter.OFFLINE
    if printer.http_ok:
        return HungPrinter.HUNG
    if printer.http_code is not None:
        return HungPrinter.WEB_ERROR
    return HungPrinter.OFFLINE


def _mark_recovered(hp: HungPrinter, now, message: str):
    if hp.state == HungPrinter.WAIT_POLL:
        message = "Помогла перезагрузка"
        _close_last_log(hp.printer_id, recovered=True, now=now)
    elif hp.state == HungPrinter.SCHEDULED:
        message = "Ожил сам — перезагрузка отменена"
    hp.state = HungPrinter.RECOVERED
    hp.recovered_at = now
    hp.failed_reboots = 0
    hp.message = message
    hp.save()


def _close_last_log(printer_id: int, recovered: bool, now):
    log = (
        PrinterRebootLog.objects.filter(printer_id=printer_id, result=PrinterRebootLog.SENT, recovered__isnull=True)
        .order_by("-started_at")
        .first()
    )
    if log:
        log.recovered = recovered
        log.verified_at = now
        log.save(update_fields=["recovered", "verified_at"])


def detect_progress() -> Dict:
    return cache.get(DETECT_CACHE_KEY) or {}


def set_detect_progress(**data):
    state = detect_progress()
    state.update(data)
    cache.set(DETECT_CACHE_KEY, state, 60 * 60 * 6)


# ──────────────────────────────────────────────────────────────────────────────
# УЧЁТКИ И ГОТОВНОСТЬ К ПЕРЕЗАГРУЗКЕ
# ──────────────────────────────────────────────────────────────────────────────


def needs_credentials(actions: List[Dict]) -> bool:
    return any("{username}" in str(a.get("value", "")) or "{password}" in str(a.get("value", "")) for a in actions)


def resolve_credentials(printer: Printer, scenario: Optional[RebootScenario]) -> Tuple[str, str, str]:
    """(логин, пароль, откуда): своя учётка аппарата главнее учётки по умолчанию из сценария."""
    from .models import PrinterWebCredential

    try:
        cred = printer.web_credential
    except PrinterWebCredential.DoesNotExist:
        cred = None
    try:
        if cred and cred.username:
            return cred.username, cred.get_password(), "printer"
        if scenario and scenario.default_username:
            return scenario.default_username, scenario.get_default_password(), "scenario"
    except Exception as e:  # пароль зашифрован другим SECRET_KEY
        logger.error(f"printer_reboot: не расшифровать пароль для {printer.ip_address}: {e}")
    return "", "", ""


def _path_ok(path) -> bool:
    from .web_parser import join_printer_url

    try:
        join_printer_url("http://0.0.0.0", path)
    except ValueError:
        return False
    return True


def _step_errors(actions, label: str) -> List[str]:
    errors = []
    for i, a in enumerate(actions, 1):
        kind = a.get("type") if isinstance(a, dict) else None
        if kind not in ACTION_TYPES:
            errors.append(f"{label}, шаг {i}: неизвестный тип «{kind}»")
            continue
        if kind in ("click", "send_keys") and not a.get("selector"):
            errors.append(f"{label}, шаг {i}: не указан селектор")
        if kind == "open" and not _path_ok(a.get("path")):
            errors.append(f"{label}, шаг {i}: путь страницы должен начинаться с / и не содержать «@», пробелов")
        if kind in ("check_serial", "check_mac") and not a.get("xpath"):
            errors.append(f"{label}, шаг {i}: не указан XPath")
        if kind == "key" and a.get("key") not in KEYS:
            errors.append(f"{label}, шаг {i}: клавиша {a.get('key')!r} не поддерживается")
        if a.get("reboot") and kind not in REBOOT_STEP_TYPES:
            errors.append(f"{label}, шаг {i}: перезагрузкой можно пометить только клик, ввод или подтверждение диалога")
    return errors


def validate_scenario(identify_actions, actions) -> List[str]:
    """
    Ошибки сценария; пустой список — можно выполнять.
    Заход 1 «Опознание» (identify_actions) — вход и сверка серийника (+ MAC), без нажатий перезагрузки.
    Заход 2 «Перезагрузка» (actions) — свой вход и шаги, помеченные reboot. Без захода 1
    (старый формат одной цепочкой) сверка серийника обязана стоять до шагов перезагрузки.
    """
    identify_actions = identify_actions or []
    if not isinstance(actions, list) or not actions:
        return ["нет шагов перезагрузки"]
    if not isinstance(identify_actions, list):
        return ["шаги опознания не разобрать"]
    errors = _step_errors(identify_actions, "опознание") + _step_errors(actions, "перезагрузка")
    reboot_at = next((i for i, a in enumerate(actions) if isinstance(a, dict) and a.get("reboot")), None)
    if reboot_at is None:
        errors.append("ни один шаг перезагрузки не помечен как «перезагрузка»")
    if any(isinstance(a, dict) and a.get("reboot") for a in identify_actions):
        errors.append("в опознании не должно быть шагов перезагрузки")
    if identify_actions:
        if not any(a.get("type") == "check_serial" for a in identify_actions if isinstance(a, dict)):
            errors.append("в опознании нужен шаг «Сверить серийник»")
    else:
        check_at = next(
            (i for i, a in enumerate(actions) if isinstance(a, dict) and a.get("type") == "check_serial"), None
        )
        if check_at is None or (reboot_at is not None and check_at > reboot_at):
            errors.append("нужен заход «Опознание» со сверкой серийника")
    return errors


def scenario_errors(scenario: RebootScenario) -> List[str]:
    return validate_scenario(scenario.identify_actions, scenario.actions)


def reboot_blockers(printer: Printer, hp: Optional[HungPrinter] = None, manual: bool = False) -> List[str]:
    """Почему этот принтер нельзя перезагрузить. manual — ручной запуск (без ограничения интервала)."""
    scenario = getattr(printer.device_model, "reboot_scenario", None) if printer.device_model_id else None
    if scenario is None:
        return ["нет сценария перезагрузки для модели"]
    if not scenario.is_active:
        return ["сценарий для модели выключен"]
    blockers = []
    errors = scenario_errors(scenario)
    if errors:
        blockers.append("сценарий не готов: " + "; ".join(errors))
    if (
        needs_credentials((scenario.identify_actions or []) + scenario.actions)
        and not resolve_credentials(printer, scenario)[0]
    ):
        blockers.append("не задан логин/пароль веб-интерфейса")
    if not manual and hp and hp.last_reboot_at:
        interval = timedelta(hours=int(_setting("REBOOT_MIN_INTERVAL_HOURS", 72)))
        if timezone.now() - hp.last_reboot_at < interval:
            next_at = timezone.localtime(hp.last_reboot_at + interval)
            blockers.append(f"уже перезагружали, следующая не раньше {next_at:%d.%m %H:%M}")
    return blockers


# ──────────────────────────────────────────────────────────────────────────────
# ПЛАНИРОВАНИЕ НА НОЧЬ
# ──────────────────────────────────────────────────────────────────────────────

SCHEDULABLE = [HungPrinter.HUNG, HungPrinter.FAILED, HungPrinter.NOT_HELPED]


def schedule(hp: HungPrinter, user) -> Tuple[bool, str]:
    if hp.state not in SCHEDULABLE:
        return False, f"нельзя запланировать в состоянии «{hp.get_state_display()}»"
    blockers = reboot_blockers(hp.printer, hp)
    if blockers:
        return False, "; ".join(blockers)
    hp.state = HungPrinter.SCHEDULED
    hp.scheduled_at = timezone.now()
    hp.scheduled_by = user
    hp.message = f"Перезагрузка ночью ({window_text()})"
    hp.save()
    return True, hp.message


def schedule_all(user) -> Tuple[int, int]:
    """Ставит на ночь все «SNMP не отвечает, веб доступен», которые можно перезагрузить. (поставлено, пропущено)"""
    done = skipped = 0
    rows = HungPrinter.objects.filter(state=HungPrinter.HUNG).select_related(
        "printer__device_model__reboot_scenario", "printer__web_credential"
    )
    for hp in rows:
        ok, _ = schedule(hp, user)
        done += ok
        skipped += not ok
    return done, skipped


def cancel(hp: HungPrinter) -> bool:
    if hp.state != HungPrinter.SCHEDULED:
        return False
    hp.state = HungPrinter.HUNG
    hp.message = "Перезагрузка отменена"
    hp.scheduled_at = None
    hp.scheduled_by = None
    hp.save()
    return True


def window_text() -> str:
    return f"{_setting('REBOOT_WINDOW_START', 1):02d}:00–{_setting('REBOOT_WINDOW_END', 5):02d}:00"


def in_window(now=None) -> bool:
    hour = timezone.localtime(now or timezone.now()).hour
    return int(_setting("REBOOT_WINDOW_START", 1)) <= hour < int(_setting("REBOOT_WINDOW_END", 5))


def night_started_at(now=None):
    local = timezone.localtime(now or timezone.now())
    return local.replace(hour=int(_setting("REBOOT_WINDOW_START", 1)), minute=0, second=0, microsecond=0)


def take_due_reboots(now=None) -> List[int]:
    """Переводит запланированные в «в очереди» (в окне, с лимитом за ночь). Возвращает id принтеров."""
    now = now or timezone.now()
    if not in_window(now):
        return []
    done_tonight = PrinterRebootLog.objects.filter(
        trigger=PrinterRebootLog.NIGHT, started_at__gte=night_started_at(now)
    ).count()
    capacity = int(_setting("REBOOT_MAX_PER_NIGHT", 50)) - done_tonight
    if capacity <= 0:
        return []
    with transaction.atomic():
        rows = list(
            HungPrinter.objects.select_for_update()
            .filter(state=HungPrinter.SCHEDULED)
            .order_by("scheduled_at")[:capacity]
        )
        for hp in rows:
            hp.state = HungPrinter.QUEUED
            hp.message = "В очереди на перезагрузку"
            hp.save(update_fields=["state", "message"])
    return [hp.printer_id for hp in rows]


def queue_manual(printer: Printer, user) -> Tuple[bool, str]:
    """Перезагрузить сейчас (кнопка). HungPrinter заводим, чтобы было видно состояние и итог."""
    hp = HungPrinter.objects.filter(printer=printer).first()
    if hp and hp.state in (HungPrinter.QUEUED, HungPrinter.RUNNING):
        return False, "уже перезагружается"
    blockers = reboot_blockers(printer, hp, manual=True)
    if blockers:
        return False, "; ".join(blockers)
    if hp is None:
        hp = HungPrinter(printer=printer, detected_at=timezone.now())
    hp.state = HungPrinter.QUEUED
    hp.message = "В очереди на перезагрузку (вручную)"
    hp.save()
    return True, hp.message


# ──────────────────────────────────────────────────────────────────────────────
# ПЕРЕЗАГРУЗКА
# ──────────────────────────────────────────────────────────────────────────────


def reboot_printer(printer_id: int, trigger: str = PrinterRebootLog.NIGHT, user_id: Optional[int] = None) -> Dict:
    """Выполняет сценарий для принтера. Возвращает {result, message, log_id, wait_minutes}."""
    printer = Printer.objects.select_related("device_model__reboot_scenario").get(pk=printer_id)
    hp = HungPrinter.objects.filter(printer=printer).first()
    now = timezone.now()

    if trigger == PrinterRebootLog.NIGHT and not in_window(now):
        if hp and hp.state == HungPrinter.QUEUED:
            hp.state = HungPrinter.SCHEDULED
            hp.message = f"Окно {window_text()} закончилось — перенесено на следующую ночь"
            hp.save(update_fields=["state", "message"])
        return {"result": PrinterRebootLog.SKIPPED, "message": "вне ночного окна"}

    if hp is None:
        hp = HungPrinter.objects.create(printer=printer, state=HungPrinter.QUEUED, detected_at=now)

    log = PrinterRebootLog.objects.create(printer=printer, trigger=trigger, user_id=user_id)

    def finish(result, message, state, steps=None):
        log.result = result
        log.message = message
        log.steps_log = steps or []
        log.finished_at = timezone.now()
        log.save()
        hp.state = state
        hp.message = message
        hp.save()
        return {"result": result, "message": message, "log_id": log.id}

    if trigger == PrinterRebootLog.NIGHT and _success_since(printer.id, hp.detected_at):
        _mark_recovered(hp, now, "Ожил сам — перезагрузка не понадобилась")
        log.result, log.message, log.finished_at = PrinterRebootLog.SKIPPED, hp.message, timezone.now()
        log.save()
        return {"result": log.result, "message": log.message, "log_id": log.id}

    blockers = reboot_blockers(printer, hp, manual=trigger == PrinterRebootLog.MANUAL)
    if blockers:
        return finish(PrinterRebootLog.SKIPPED, "; ".join(blockers), HungPrinter.FAILED)

    hp.state = HungPrinter.RUNNING
    hp.message = "Перезагружается"
    hp.save(update_fields=["state", "message"])

    web = probe_web(printer.ip_address)
    hp.http_ok, hp.http_code, hp.http_note, hp.http_checked_at = web["ok"], web["code"], web["note"][:200], now
    if web["code"] is None:
        return finish(PrinterRebootLog.SKIPPED, f"Веб не отвечает: {web['note']}", HungPrinter.OFFLINE)
    if not web["ok"]:
        return finish(
            PrinterRebootLog.SKIPPED,
            f"Веб отвечает ошибкой (HTTP {web['code']}: {web['note']}) — перезагрузить только вручную",
            HungPrinter.WEB_ERROR,
        )

    scenario = printer.device_model.reboot_scenario
    username, password, _ = resolve_credentials(printer, scenario)
    res = run_scenario(printer, scenario_data(scenario), username, password, mode="reboot")

    if res["serial_ok"] is False or res.get("mac_ok") is False:
        return finish(PrinterRebootLog.SERIAL_MISMATCH, res["error"], HungPrinter.FAILED, res["steps"])
    if not res["reboot_sent"]:
        return finish(PrinterRebootLog.ERROR, res["error"] or "команда не отправлена", HungPrinter.FAILED, res["steps"])

    hp.last_reboot_at = timezone.now()
    hp.save(update_fields=["last_reboot_at"])
    wait = scenario.boot_wait_minutes
    out = finish(
        PrinterRebootLog.SENT,
        f"Команда отправлена, опрос через {wait} мин",
        HungPrinter.WAIT_POLL,
        res["steps"],
    )
    out["wait_minutes"] = wait
    return out


def verify_after_reboot(printer_id: int, log_id: int) -> Dict:
    """Через N минут после перезагрузки: был ли успешный опрос. Не помогло REBOOT_MAX_FAILED раз — стоп."""
    log = PrinterRebootLog.objects.filter(pk=log_id).first()
    if log is None:  # принтер/лог удалили, пока ждали опроса
        return {"recovered": None}
    hp = HungPrinter.objects.filter(printer_id=printer_id).first()
    now = timezone.now()
    recovered = _success_since(printer_id, log.started_at)
    if log.recovered is None:
        log.recovered = recovered
        log.verified_at = now
        log.save(update_fields=["recovered", "verified_at"])
    if not hp or hp.state != HungPrinter.WAIT_POLL:
        return {"recovered": recovered}
    if recovered:
        _mark_recovered(hp, now, "Помогла перезагрузка")
        return {"recovered": True}
    limit = int(_setting("REBOOT_MAX_FAILED", 2))
    hp.failed_reboots += 1
    if hp.failed_reboots >= limit:
        hp.state = HungPrinter.NOT_HELPED
        hp.message = f"После {hp.failed_reboots} перезагрузок опрос так и не прошёл — нужен выезд/проверка"
    else:
        hp.state = HungPrinter.HUNG
        hp.message = f"После перезагрузки опрос не прошёл ({hp.failed_reboots} из {limit})"
    hp.save()
    return {"recovered": False}


# ──────────────────────────────────────────────────────────────────────────────
# ВЫПОЛНЕНИЕ СЦЕНАРИЯ (Selenium)
# ──────────────────────────────────────────────────────────────────────────────


class IdentityMismatch(Exception):
    """На странице другой серийник или MAC — это не тот аппарат."""


SerialMismatch = IdentityMismatch


def scenario_data(scenario: RebootScenario) -> Dict:
    return {
        "protocol": scenario.protocol,
        "start_path": scenario.start_path,
        "identify_actions": scenario.identify_actions or [],
        "actions": scenario.actions,
    }


def _norm_serial(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def serial_matches(expected: str, text: str) -> bool:
    exp = _norm_serial(expected)
    return len(exp) >= 4 and exp in _norm_serial(text)


_MAC_RE = re.compile(r"([0-9A-Fa-f]{2}[:-]?){5}[0-9A-Fa-f]{2}")


def macs_in(text: str) -> List[str]:
    """MAC-адреса в тексте в виде AA:BB:CC:DD:EE:FF (с : или - или без разделителей)."""
    out = []
    for m in _MAC_RE.finditer(str(text or "")):
        raw = re.sub(r"[:-]", "", m.group(0)).upper()
        out.append(":".join(raw[i : i + 2] for i in range(0, 12, 2)))
    return out


def _fill(value: str, username: str, password: str) -> str:
    return str(value or "").replace("{username}", username).replace("{password}", password)


def _wait_ready(driver):
    from selenium.webdriver.support.ui import WebDriverWait

    try:
        WebDriverWait(driver, 15).until(lambda d: d.execute_script("return document.readyState") == "complete")
    except Exception:
        pass
    time.sleep(1)


# Кликабельные элементы текущей страницы/фрейма — для конструктора сценария
COLLECT_JS = r"""
function xp(el) {
  if (el.id) return '//*[@id="' + el.id + '"]';
  const name = el.getAttribute('name');
  const tag = el.tagName.toLowerCase();
  if (name) return '//' + tag + '[@name="' + name + '"]';
  const parts = [];
  for (; el && el.nodeType === 1; el = el.parentNode) {
    let i = 1;
    for (let s = el.previousElementSibling; s; s = s.previousElementSibling) if (s.tagName === el.tagName) i++;
    parts.unshift(el.tagName.toLowerCase() + '[' + i + ']');
  }
  return '/' + parts.join('/');
}
const out = [];
for (const el of document.querySelectorAll('a,button,input,select,textarea,[onclick],[role=button]')) {
  const r = el.getBoundingClientRect();
  if (r.width === 0 && r.height === 0) continue;
  const type = (el.getAttribute('type') || '').toLowerCase();
  let text = (el.innerText || el.title || el.alt || el.placeholder || '').trim();
  if (!text && ['button', 'submit', 'reset'].includes(type)) text = el.value || '';
  out.push({tag: el.tagName.toLowerCase(), type: type, id: el.id || '', name: el.getAttribute('name') || '',
            text: text.slice(0, 80), xpath: xp(el)});
  if (out.length >= 200) break;
}
const frames = [...document.querySelectorAll('iframe,frame')].map(
  f => ({name: f.name || '', id: f.id || '', src: f.getAttribute('src') || ''}));
return {elements: out, frames: frames};
"""


def _element(driver, selector: str, clickable: bool = False, alt=()):
    """Элемент по селектору; если не нашёлся — по запасным (запись Chrome Recorder хранит несколько)."""
    from selenium.common.exceptions import TimeoutException
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait

    from .web_parser import get_selector_type

    candidates = [selector] + [a for a in (alt or []) if a and a != selector]
    last = None
    for n, sel in enumerate(candidates):
        locator = (get_selector_type(sel), sel)
        cond = EC.element_to_be_clickable(locator) if clickable else EC.presence_of_element_located(locator)
        try:
            return WebDriverWait(driver, 15 if n == 0 else 3).until(cond)
        except TimeoutException as e:
            last = e
    raise last


def _read_xpath(driver, step: Dict) -> str:
    from lxml import html

    from .web_parser import apply_regex_processing

    found = html.fromstring(driver.page_source).xpath(step["xpath"])
    if isinstance(found, list):
        value = " ".join(f.text_content().strip() if hasattr(f, "text_content") else str(f) for f in found)
    else:
        value = str(found)
    return apply_regex_processing(value, step.get("regex", ""), "").strip()


def _page_title(driver) -> str:
    from lxml import html

    try:
        return (html.fromstring(driver.page_source).findtext(".//title") or "").strip()[:80]
    except Exception:
        return ""


def _do_step(driver, step: Dict, base_url: str, printer: Printer, username: str, password: str, res: Dict) -> str:
    from selenium.webdriver.common.keys import Keys
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait

    from .web_parser import get_selector_type, join_printer_url

    kind = step.get("type")
    wait = float(step.get("wait") or 1)
    selector = step.get("selector", "")
    alt = step.get("alt") or []

    if kind == "open":
        driver.get(join_printer_url(base_url, step.get("path")))
        _wait_ready(driver)
        return f"Открыта {step['path']}"
    # Свои click/ввод, а не web_parser.execute_action: тот после клика зовёт execute_script (jQuery),
    # а при открытом confirm() Chromium на любой такой вызов закрывает диалог «Отмена» —
    # и шаг «Подтвердить диалог» уже нечего подтверждать (так ведёт себя Restart у Kyocera).
    if kind == "click":
        _element(driver, selector, clickable=True, alt=alt).click()
        time.sleep(wait)
        return f"Клик: {selector}"
    if kind == "send_keys":
        raw = str(step.get("value", ""))
        el = _element(driver, selector, alt=alt)
        el.clear()
        el.send_keys(_fill(raw, username, password))
        time.sleep(wait)
        shown = "***" if "{password}" in raw else raw.replace("{username}", username)
        return f"Ввод: {selector} = {shown}"
    if kind == "key":
        driver.switch_to.active_element.send_keys(getattr(Keys, KEYS[step["key"]]))
        time.sleep(wait)
        return f"Клавиша {step['key']}"
    if kind == "wait":
        time.sleep(wait)
        return f"Пауза {wait:g} с"
    if kind == "accept_alert":
        alert = WebDriverWait(driver, int(step.get("timeout") or 10)).until(EC.alert_is_present())
        text = alert.text
        alert.accept()
        time.sleep(wait)
        return f"Диалог подтверждён: {text[:80]}"
    if kind == "switch_frame":
        if selector in ("", "default"):
            driver.switch_to.default_content()
            return "Вернулись на основную страницу"
        if selector == "parent":
            driver.switch_to.parent_frame()
            return "Перешли в родительский фрейм"
        if selector.startswith("index:"):
            driver.switch_to.frame(int(selector[6:]))  # порядковый номер фрейма (так пишет Chrome Recorder)
        elif re.fullmatch(r"[\w-]+", selector):
            driver.switch_to.frame(selector)  # name или id фрейма
        else:
            driver.switch_to.frame(driver.find_element(get_selector_type(selector), selector))
        time.sleep(wait)
        return f"Перешли во фрейм {selector}"
    if kind == "check_serial":
        time.sleep(wait)
        value = _read_xpath(driver, step)
        if not value:
            # Серийника нет вовсе — это не «чужой аппарат», а сломанная/другая страница (например 404 у Kyocera)
            title = _page_title(driver)
            raise ValueError(f"на странице нет серийника по XPath{f' (страница: {title})' if title else ''}")
        if not serial_matches(printer.serial_number, value):
            raise IdentityMismatch(
                f"Серийник на странице «{value[:60]}», в карточке {printer.serial_number} — не перезагружаем"
            )
        res["serial_ok"] = True
        return f"Серийник совпал: {value[:60]}"
    if kind == "check_mac":
        expected = macs_in(printer.mac_address or "")
        if not expected:
            return "MAC в карточке не заполнен — не сверяем"
        time.sleep(wait)
        value = _read_xpath(driver, step)
        found = macs_in(value)
        if not found:
            title = _page_title(driver)
            raise ValueError(f"на странице нет MAC по XPath{f' (страница: {title})' if title else ''}")
        if expected[0] not in found:
            res["mac_ok"] = False
            raise IdentityMismatch(f"MAC на странице {', '.join(found)}, в карточке {expected[0]} — не перезагружаем")
        res["mac_ok"] = True
        return f"MAC совпал: {expected[0]}"
    raise ValueError(f"неизвестный тип шага {kind}")


def unreachable(printer: Printer, protocol: str, timeout: float = 4) -> str:
    """
    Быстрая проверка порта веб-интерфейса до запуска браузера. Без неё недоступный аппарат держит
    Selenium до таймаута загрузки страницы, а прогон в конструкторе выглядит зависшим.
    Пустая строка — порт открыт.
    """
    import socket

    port = 443 if protocol == "https" else 80
    try:
        with socket.create_connection((printer.ip_address, port), timeout=timeout):
            return ""
    except OSError as e:
        reason = "таймаут" if isinstance(e, socket.timeout) else (e.strerror or str(e))
        return f"Аппарат {printer.ip_address} не отвечает по {protocol} (порт {port}: {reason}) — он в сети?"


def _open_driver(driver_factory, start_url: str, res: Dict, label: str):
    from . import selenium_guard
    from .web_parser import create_selenium_driver

    selenium_guard.kill_orphans()
    driver = (driver_factory or create_selenium_driver)()
    selenium_guard.track(driver)
    try:
        driver.get(start_url)
        _wait_ready(driver)
    except Exception:
        _quit(driver)  # иначе браузер, не открывший страницу, остался бы жить: вызывающий его не получит
        raise
    res["steps"].append({"n": 0, "ok": True, "pass": label, "text": f"Открыта {start_url}"})
    return driver


def _quit(driver):
    from . import selenium_guard

    selenium_guard.quit_driver(driver)


def _run_chain(driver, steps, ctx: Dict, res: Dict, label: str, mode: str, upto, reboot_allowed) -> bool:
    """Выполняет одну цепочку. False — остановились на ошибке/несовпадении (дальше не идём)."""
    from .web_parser import short_error

    reboot_idx = [i for i, a in enumerate(steps) if a.get("reboot")]
    last_reboot = reboot_idx[-1] if reboot_idx else None
    for i, step in enumerate(steps):
        n = i + 1
        if upto is not None and n > upto:
            return True
        is_reboot = bool(step.get("reboot"))
        if mode == "preview" and is_reboot:
            res["steps"].append(
                {"n": n, "ok": True, "pass": label, "text": "Шаг перезагрузки — в тесте не выполняется"}
            )
            return True
        if is_reboot and not reboot_allowed():
            res["error"] = "Аппарат не опознан (серийник не сверен) — команду перезагрузки не отправляем"
            res["steps"].append({"n": n, "ok": False, "pass": label, "text": res["error"]})
            return False
        try:
            text = _do_step(driver, step, ctx["base_url"], ctx["printer"], ctx["username"], ctx["password"], res)
            res["steps"].append({"n": n, "ok": True, "pass": label, "text": text})
            if is_reboot and i == last_reboot:
                res["reboot_sent"] = True
        except IdentityMismatch as e:
            if res["mac_ok"] is not False:
                res["serial_ok"] = False
            res["error"] = str(e)
            res["steps"].append({"n": n, "ok": False, "pass": label, "text": str(e)})
            return False
        except Exception as e:
            if res["reboot_sent"]:
                # принтер уже уходит в перезагрузку — страница может не отвечать
                res["steps"].append(
                    {"n": n, "ok": True, "pass": label, "text": f"После команды перезагрузки: {short_error(e)}"}
                )
                return True
            kind = ACTION_TYPES.get(step.get("type"), step.get("type"))
            res["error"] = f"{label.capitalize()}, шаг {n} ({kind}): {short_error(e)}"
            res["steps"].append({"n": n, "ok": False, "pass": label, "text": res["error"]})
            return False
    return True


def run_scenario(
    printer: Printer,
    data: Dict,
    username: str = "",
    password: str = "",
    mode: str = "reboot",
    upto: Optional[int] = None,
    driver_factory=None,
    chain: str = "reboot",
) -> Dict:
    """
    mode="reboot" — заход 1 «Опознание» (вход, серийник, MAC) отдельной сессией браузера; только если
    аппарат опознан — заход 2 «Перезагрузка» новой сессией. Без захода 1 (старый формат) серийник
    сверяется в той же цепочке до шагов перезагрузки.
    mode="preview" — для конструктора: одна цепочка chain ("identify" | "reboot"), без шагов перезагрузки,
    со скриншотом, адресом и кликабельными элементами страницы.
    """
    from .web_parser import join_printer_url, printer_base_url, short_error, validate_printer_url

    res = {
        "steps": [],
        "serial_ok": None,
        "mac_ok": None,
        "reboot_sent": False,
        "error": "",
        "url": "",
        "screenshot": "",
        "elements": [],
        "frames": [],
        "alert": "",
        "html": "",
    }
    identify = data.get("identify_actions") or []
    actions = data.get("actions") or []
    try:
        base_url = printer_base_url(printer, data.get("protocol") or "http")
        start_url = join_printer_url(base_url, data.get("start_path") or "/")
    except ValueError as e:
        res["error"] = str(e)
        return res
    ok, err = validate_printer_url(start_url)
    if not ok:
        res["error"] = err
        return res
    ctx = {"base_url": base_url, "printer": printer, "username": username, "password": password}
    res["error"] = unreachable(printer, data.get("protocol") or "http")
    if res["error"]:
        return res

    driver = None
    try:
        if mode == "preview":
            label = "опознание" if chain == "identify" else "перезагрузка"
            driver = _open_driver(driver_factory, start_url, res, label)
            _run_chain(driver, identify if chain == "identify" else actions, ctx, res, label, mode, upto, lambda: False)
            _collect_page(driver, res)
            return res

        if identify:
            driver = _open_driver(driver_factory, start_url, res, "опознание")
            done = _run_chain(driver, identify, ctx, res, "опознание", mode, None, lambda: False)
            _quit(driver)
            driver = None
            if not done or not res["serial_ok"]:
                res["error"] = res["error"] or "Аппарат не опознан: шаг «Сверить серийник» не выполнен"
                return res
            reboot_allowed = lambda: True  # noqa: E731
        else:
            reboot_allowed = lambda: bool(res["serial_ok"])  # noqa: E731

        driver = _open_driver(driver_factory, start_url, res, "перезагрузка")
        _run_chain(driver, actions, ctx, res, "перезагрузка", mode, None, reboot_allowed)
    except Exception as e:
        # недоступный аппарат — штатная ситуация, стектрейс Selenium в логе не нужен
        logger.warning(f"printer_reboot: сценарий {printer.ip_address}: {short_error(e)}")
        if not res["reboot_sent"]:
            res["error"] = res["error"] or short_error(e)
    finally:
        _quit(driver)
    return res


def _collect_page(driver, res: Dict):
    from selenium.common.exceptions import NoAlertPresentException

    try:
        res["alert"] = driver.switch_to.alert.text
        return  # пока открыт диалог, скриншот и DOM недоступны
    except NoAlertPresentException:
        pass
    except Exception:
        pass
    try:
        res["url"] = driver.current_url
        res["screenshot"] = driver.get_screenshot_as_base64()
        res["html"] = driver.page_source[:2_000_000]  # для проверки XPath в конструкторе (текущий фрейм)
        page = driver.execute_script(COLLECT_JS) or {}
        res["elements"] = page.get("elements", [])
        res["frames"] = page.get("frames", [])
    except Exception as e:
        res["steps"].append({"n": None, "ok": False, "text": f"Не удалось снять страницу: {e}"})
