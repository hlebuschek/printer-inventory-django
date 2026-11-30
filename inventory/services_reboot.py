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
}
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
    last_task = InventoryTask.objects.filter(printer=OuterRef("pk")).order_by("-task_timestamp")
    return (
        Printer.objects.filter(
            is_active=True,
            connection_type=ConnectionType.NETWORK,
            polling_method__in=[PollingMethod.SNMP, PollingMethod.HYBRID],
        )
        .annotate(
            polled=Exists(window),
            # SNMP ответил: успех/ошибка валидации или FAILED не из-за SNMP
            answered=Exists(window.exclude(Q(status="FAILED") & _snmp_error_q())),
            last_success=Subquery(last_task.filter(status="SUCCESS").values("task_timestamp")[:1]),
            last_error_msg=Subquery(last_task.values("error_message")[:1]),
        )
        .filter(polled=True)
    )


def _success_since(printer_id: int, since) -> bool:
    return InventoryTask.objects.filter(printer_id=printer_id, status="SUCCESS", task_timestamp__gt=since).exists()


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


def validate_actions(actions) -> List[str]:
    """Ошибки сценария; пустой список — сценарий можно выполнять."""
    if not isinstance(actions, list) or not actions:
        return ["нет шагов"]
    errors = []
    first_reboot = None
    first_check = None
    for i, a in enumerate(actions, 1):
        kind = a.get("type") if isinstance(a, dict) else None
        if kind not in ACTION_TYPES:
            errors.append(f"шаг {i}: неизвестный тип «{kind}»")
            continue
        if kind in ("click", "send_keys") and not a.get("selector"):
            errors.append(f"шаг {i}: не указан селектор")
        if kind == "open" and not str(a.get("path", "")).startswith("/"):
            errors.append(f"шаг {i}: путь страницы должен начинаться с /")
        if kind == "check_serial":
            if not a.get("xpath"):
                errors.append(f"шаг {i}: не указан XPath серийника")
            if first_check is None:
                first_check = i
        if a.get("reboot"):
            if kind not in REBOOT_STEP_TYPES:
                errors.append(f"шаг {i}: перезагрузкой можно пометить только клик, ввод или подтверждение диалога")
            if first_reboot is None:
                first_reboot = i
    if first_reboot is None:
        errors.append("ни один шаг не помечен как «перезагрузка»")
    if first_check is None or (first_reboot is not None and first_check > first_reboot):
        errors.append("до шагов перезагрузки нужен шаг «Сверить серийник»")
    return errors


def reboot_blockers(printer: Printer, hp: Optional[HungPrinter] = None, manual: bool = False) -> List[str]:
    """Почему этот принтер нельзя перезагрузить. manual — ручной запуск (без ограничения интервала)."""
    scenario = getattr(printer.device_model, "reboot_scenario", None) if printer.device_model_id else None
    if scenario is None:
        return ["нет сценария перезагрузки для модели"]
    if not scenario.is_active:
        return ["сценарий для модели выключен"]
    blockers = []
    errors = validate_actions(scenario.actions)
    if errors:
        blockers.append("сценарий не готов: " + "; ".join(errors))
    if needs_credentials(scenario.actions) and not resolve_credentials(printer, scenario)[0]:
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

    if res["serial_ok"] is False:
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


class SerialMismatch(Exception):
    pass


def scenario_data(scenario: RebootScenario) -> Dict:
    return {"protocol": scenario.protocol, "start_path": scenario.start_path, "actions": scenario.actions}


def _norm_serial(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def serial_matches(expected: str, text: str) -> bool:
    exp = _norm_serial(expected)
    return len(exp) >= 4 and exp in _norm_serial(text)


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


def _element(driver, selector: str, clickable: bool = False):
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait

    from .web_parser import get_selector_type

    locator = (get_selector_type(selector), selector)
    cond = EC.element_to_be_clickable(locator) if clickable else EC.presence_of_element_located(locator)
    return WebDriverWait(driver, 15).until(cond)


def _do_step(driver, step: Dict, base_url: str, printer: Printer, username: str, password: str, res: Dict) -> str:
    from lxml import html
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait

    from .web_parser import apply_regex_processing, get_selector_type

    kind = step.get("type")
    wait = float(step.get("wait") or 1)
    selector = step.get("selector", "")

    if kind == "open":
        driver.get(base_url + step["path"])
        _wait_ready(driver)
        return f"Открыта {step['path']}"
    # Свои click/ввод, а не web_parser.execute_action: тот после клика зовёт execute_script (jQuery),
    # а при открытом confirm() Chromium на любой такой вызов закрывает диалог «Отмена» —
    # и шаг «Подтвердить диалог» уже нечего подтверждать (так ведёт себя Restart у Kyocera).
    if kind == "click":
        _element(driver, selector, clickable=True).click()
        time.sleep(wait)
        return f"Клик: {selector}"
    if kind == "send_keys":
        raw = str(step.get("value", ""))
        el = _element(driver, selector)
        el.clear()
        el.send_keys(_fill(raw, username, password))
        time.sleep(wait)
        shown = "***" if "{password}" in raw else raw.replace("{username}", username)
        return f"Ввод: {selector} = {shown}"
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
        if re.fullmatch(r"[\w-]+", selector):
            driver.switch_to.frame(selector)  # name или id фрейма
        else:
            driver.switch_to.frame(driver.find_element(get_selector_type(selector), selector))
        time.sleep(wait)
        return f"Перешли во фрейм {selector}"
    if kind == "check_serial":
        time.sleep(wait)
        found = html.fromstring(driver.page_source).xpath(step["xpath"])
        if isinstance(found, list):
            value = " ".join(f.text_content().strip() if hasattr(f, "text_content") else str(f) for f in found)
        else:
            value = str(found)
        value = apply_regex_processing(value, step.get("regex", ""), "")
        if not value.strip():
            # Серийника нет вовсе — это не «чужой аппарат», а сломанная/другая страница (например 404 у Kyocera)
            title = (html.fromstring(driver.page_source).findtext(".//title") or "").strip()
            raise ValueError(f"на странице нет серийника по XPath{f' (страница: {title[:80]})' if title else ''}")
        if not serial_matches(printer.serial_number, value):
            raise SerialMismatch(
                f"Серийник на странице «{value.strip()[:60] or 'не найден'}», "
                f"в карточке {printer.serial_number} — не перезагружаем"
            )
        res["serial_ok"] = True
        return f"Серийник совпал: {value.strip()[:60]}"
    raise ValueError(f"неизвестный тип шага {kind}")


def run_scenario(
    printer: Printer,
    data: Dict,
    username: str = "",
    password: str = "",
    mode: str = "reboot",
    upto: Optional[int] = None,
    driver_factory=None,
) -> Dict:
    """
    mode="reboot" — выполняет все шаги; шаги reboot=True только после успешной сверки серийника.
    mode="preview" — для конструктора: останавливается перед первым шагом перезагрузки (или на шаге upto)
    и возвращает скриншот, адрес и кликабельные элементы страницы.
    """
    from .web_parser import create_selenium_driver, short_error, validate_printer_url

    res = {
        "steps": [],
        "serial_ok": None,
        "reboot_sent": False,
        "error": "",
        "url": "",
        "screenshot": "",
        "elements": [],
        "frames": [],
        "alert": "",
        "html": "",
    }
    actions = data.get("actions") or []
    base_url = f"{data.get('protocol') or 'http'}://{printer.ip_address}"
    start_url = base_url + (data.get("start_path") or "/")
    ok, err = validate_printer_url(start_url)
    if not ok:
        res["error"] = err
        return res

    reboot_idx = [i for i, a in enumerate(actions) if a.get("reboot")]
    last_reboot = reboot_idx[-1] if reboot_idx else None

    driver = None
    try:
        driver = (driver_factory or create_selenium_driver)()
        driver.get(start_url)
        _wait_ready(driver)
        res["steps"].append({"n": 0, "ok": True, "text": f"Открыта {start_url}"})

        for i, step in enumerate(actions):
            n = i + 1
            if upto is not None and n > upto:
                break
            is_reboot = bool(step.get("reboot"))
            if mode == "preview" and is_reboot:
                res["steps"].append({"n": n, "ok": True, "text": "Шаг перезагрузки — в тесте не выполняется"})
                break
            if is_reboot and not res["serial_ok"]:
                res["error"] = "Серийник не сверен — команду перезагрузки не отправляем"
                res["steps"].append({"n": n, "ok": False, "text": res["error"]})
                break
            try:
                text = _do_step(driver, step, base_url, printer, username, password, res)
                res["steps"].append({"n": n, "ok": True, "text": text})
                if is_reboot and i == last_reboot:
                    res["reboot_sent"] = True
            except SerialMismatch as e:
                res["serial_ok"] = False
                res["error"] = str(e)
                res["steps"].append({"n": n, "ok": False, "text": str(e)})
                break
            except Exception as e:
                if res["reboot_sent"]:
                    # принтер уже уходит в перезагрузку — страница может не отвечать
                    res["steps"].append({"n": n, "ok": True, "text": f"После команды перезагрузки: {short_error(e)}"})
                    break
                res["error"] = f"Шаг {n} ({ACTION_TYPES.get(step.get('type'), step.get('type'))}): {short_error(e)}"
                res["steps"].append({"n": n, "ok": False, "text": res["error"]})
                break

        if mode == "preview":
            _collect_page(driver, res)
    except Exception as e:
        # недоступный аппарат — штатная ситуация, стектрейс Selenium в логе не нужен
        logger.warning(f"printer_reboot: сценарий {printer.ip_address}: {short_error(e)}")
        if not res["reboot_sent"]:
            res["error"] = res["error"] or short_error(e)
    finally:
        if driver:
            try:
                driver.quit()
            except Exception:
                pass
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
