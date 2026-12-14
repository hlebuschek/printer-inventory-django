# inventory/services_reboot_live.py
"""
Запись сценария кликами по скриншоту (конструктор сценария перезагрузки).

Живая сессия Selenium держится между запросами в процессе веб-сервера (daphne — один процесс):
не больше LIVE_MAX сессий, без действий закрывается через LIVE_TTL секунд.
Клик по скриншоту -> элемент под точкой (с заходом во фреймы) -> устойчивый селектор -> действие
на живом аппарате -> шаг сценария. Режим «перезагрузка» шаг только записывает, не нажимая.
"""

import atexit
import logging
import re
import threading
import time
import uuid
from typing import Dict, List, Optional

from .services_reboot import _wait_ready, macs_in, serial_matches, unreachable

logger = logging.getLogger(__name__)

# Кнопки, которые нельзя нажимать при записи: рядом с «Перезапуском» почти всегда «Сброс»/«Инициализация».
# HARD — никогда; SOFT — только если в той же надписи есть перезапуск (пункт меню «Reset / Restart»).
DANGER_HARD = re.compile(
    r"factory|initiali[sz]|default settings|\bformat\b|\bdelete\b|инициализ|заводск|удал|форматир", re.I
)
DANGER_SOFT = re.compile(r"\breset\b|сброс|\bclear\b|очист", re.I)
# «Перезапуск», «Перезапустить устройство» (Kyocera), «Перезагрузка», Restart/Reboot
SAFE_RESTART = re.compile(r"restart|reboot|перезагр|перезапус|рестарт", re.I)


def danger_level(text: str) -> str:
    """
    "hard" — не нажимаем никогда (сброс к заводским, инициализация, удаление);
    "soft" — «Сброс», «Reset», «Очистить»: у Kyocera так называется и вкладка, где лежит перезапуск,
    поэтому нажимаем только после явного подтверждения пользователя; "" — обычная кнопка.
    """
    text = text or ""
    if DANGER_HARD.search(text):
        return "hard"
    if DANGER_SOFT.search(text) and not SAFE_RESTART.search(text):
        return "soft"
    return ""


def is_dangerous(text: str) -> bool:
    return bool(danger_level(text))


LIVE_MAX = 2
LIVE_TTL = 600

_SESSIONS: Dict[str, "LiveSession"] = {}
_GUARD = threading.Lock()
_reaper_started = False

# Элемент под точкой и его устойчивый селектор (уникальность проверяется по документу)
LOCATE_JS = r"""
const [x, y, mode] = arguments;
let el = document.elementFromPoint(x, y);
if (!el) return null;
const r0 = el.getBoundingClientRect();
if (el.tagName === 'IFRAME' || el.tagName === 'FRAME') {
  const frames = [...document.querySelectorAll('iframe,frame')];
  return {frame: el, left: r0.left, top: r0.top,
          key: el.getAttribute('name') || el.id || ('index:' + frames.indexOf(el))};
}
if (['click', 'reboot'].includes(mode)) {
  el = el.closest('a,button,input,select,textarea,label,[onclick],[role=button]') || el;
} else if (['login', 'password', 'text'].includes(mode)) {
  el = el.closest('input,textarea,select') || el;
}
function uniq(xp) {
  try { return document.evaluate('count(' + xp + ')', document, null, XPathResult.NUMBER_TYPE, null).numberValue === 1; }
  catch (e) { return false; }
}
function full(e) {
  const parts = [];
  for (; e && e.nodeType === 1; e = e.parentNode) {
    let i = 1;
    for (let s = e.previousElementSibling; s; s = s.previousElementSibling) if (s.tagName === e.tagName) i++;
    parts.unshift(e.tagName.toLowerCase() + '[' + i + ']');
  }
  return '/' + parts.join('/');
}
const tag = el.tagName.toLowerCase();
const cands = [];
if (el.id) cands.push('//*[@id="' + el.id + '"]');
const name = el.getAttribute('name');
if (name) cands.push('//' + tag + '[@name="' + name + '"]');
const text = (el.innerText || '').trim();
if (text && text.length <= 40 && !text.includes('"') && !['serial', 'mac', 'value'].includes(mode))
  cands.push('//' + tag + '[normalize-space(.)="' + text + '"]');
const value = el.getAttribute('value');
if (value && ['input', 'button'].includes(tag) && !value.includes('"')) cands.push('//' + tag + '[@value="' + value + '"]');
if ((el.getAttribute('type') || '').toLowerCase() === 'password') cands.push('//input[@type="password"]');
// Подпись в соседней ячейке строки: «Serial Number | VCF9Z12345», «User Name | [поле]».
// Для серийника/MAC это главное: значение у каждого аппарата своё, а подпись одна на модель.
const cell = el.closest('td,th');
if (cell) {
  let lab = cell.previousElementSibling;
  while (lab && !(lab.innerText || '').trim()) lab = lab.previousElementSibling;
  const lt = lab ? (lab.innerText || '').trim() : '';
  if (lt && lt.length <= 40 && !lt.includes('"')) {
    const ltag = lab.tagName.toLowerCase(), ctag = cell.tagName.toLowerCase();
    const inner = el === cell ? '' : '//' + tag + (el.getAttribute('type') ? '[@type="' + el.getAttribute('type') + '"]' : '');
    cands.unshift('//' + ltag + '[normalize-space(.)="' + lt + '"]/following-sibling::' + ctag + '[1]' + inner);
  }
}
const fp = full(el);
const best = cands.find(uniq) || fp;
return {el: el, tag: tag, type: (el.getAttribute('type') || '').toLowerCase(),
        text: (text || value || el.placeholder || '').slice(0, 120), sel: best, alt: best === fp ? [] : [fp]};
"""


class LiveSession:
    def __init__(self, user_id, printer, driver, base_url, username, password, chain):
        self.id = uuid.uuid4().hex
        self.user_id = user_id
        self.printer = printer
        self.driver = driver
        self.base_url = base_url
        self.username = username
        self.password = password
        self.chain = chain
        self.rec_frame: List[str] = []  # фрейм, в котором «стоит» записанный сценарий
        self.lock = threading.Lock()
        self.last_used = time.monotonic()

    def touch(self):
        self.last_used = time.monotonic()

    def close(self):
        from .selenium_guard import quit_driver

        quit_driver(self.driver)


def _reaper():
    from .selenium_guard import kill_orphans

    while True:
        time.sleep(30)
        try:
            kill_orphans()
        except Exception as e:
            logger.warning(f"printer_reboot live: уборка сирот: {e}")
        now = time.monotonic()
        with _GUARD:
            stale = [s for s in _SESSIONS.values() if now - s.last_used > LIVE_TTL]
            for s in stale:
                _SESSIONS.pop(s.id, None)
        for s in stale:
            logger.info(f"printer_reboot live: закрыта по простою сессия {s.id} ({s.printer.ip_address})")
            s.close()


def close_all():
    """При штатном завершении процесса веб-сервера — закрыть браузеры всех записей."""
    with _GUARD:
        sessions = list(_SESSIONS.values())
        _SESSIONS.clear()
    for s in sessions:
        s.close()


def _ensure_reaper():
    global _reaper_started
    with _GUARD:
        if not _reaper_started:
            atexit.register(close_all)
            threading.Thread(target=_reaper, name="reboot-live-reaper", daemon=True).start()
            _reaper_started = True


def start(user_id, printer, data: Dict, username: str, password: str, chain: str, driver_factory=None) -> "LiveSession":
    from .web_parser import create_selenium_driver, join_printer_url, printer_base_url, validate_printer_url

    base_url = printer_base_url(printer, data.get("protocol") or "http")
    start_url = join_printer_url(base_url, data.get("start_path") or "/")
    ok, err = validate_printer_url(start_url)
    if not ok:
        raise ValueError(err)
    err = unreachable(printer, data.get("protocol") or "http")
    if err:
        raise ValueError(err)
    _ensure_reaper()
    with _GUARD:
        mine = [s for s in _SESSIONS.values() if s.user_id == user_id]
        for s in mine:  # у пользователя одна запись: новая закрывает старую
            _SESSIONS.pop(s.id, None)
    for s in mine:
        s.close()
    with _GUARD:
        if len(_SESSIONS) >= LIVE_MAX:
            raise ValueError(f"уже идут {LIVE_MAX} записи у других пользователей — попробуйте позже")
    from .selenium_guard import kill_orphans, quit_driver, track

    kill_orphans()
    driver = (driver_factory or create_selenium_driver)()
    track(driver)
    try:
        driver.get(start_url)
        _wait_ready(driver)
    except Exception:
        quit_driver(driver)
        raise
    sess = LiveSession(user_id, printer, driver, base_url, username, password, chain)
    with _GUARD:
        _SESSIONS[sess.id] = sess
    return sess


def get(sid: str, user_id) -> Optional["LiveSession"]:
    with _GUARD:
        sess = _SESSIONS.get(sid)
    if sess is None or sess.user_id != user_id:
        return None
    sess.touch()
    return sess


def stop(sid: str, user_id) -> bool:
    with _GUARD:
        sess = _SESSIONS.get(sid)
        if sess is None or sess.user_id != user_id:
            return False
        _SESSIONS.pop(sid, None)
    sess.close()
    return True


def snapshot(sess: "LiveSession") -> Dict:
    """Скриншот или текст открытого диалога (пока диалог открыт, страница недоступна)."""
    d = sess.driver
    try:
        return {"alert": d.switch_to.alert.text, "screenshot": "", "url": ""}
    except Exception:
        pass
    return {"alert": "", "screenshot": d.get_screenshot_as_base64(), "url": d.current_url}


def _frame_steps(sess: "LiveSession", path: List[str]) -> List[Dict]:
    if path == sess.rec_frame:
        return []
    steps = [{"type": "switch_frame", "selector": "default", "wait": 0.5}] if sess.rec_frame or not path else []
    steps += [{"type": "switch_frame", "selector": key, "wait": 1} for key in path]
    sess.rec_frame = list(path)
    return steps


def act(sess: "LiveSession", mode: str, x: float, y: float, text: str = "", force: bool = False) -> Dict:
    """
    mode: click | login | password | text | serial | mac | reboot.
    x, y — точка на скриншоте в пикселях изображения.
    -> {"steps": [...новые шаги...], "message": str, "ok": bool, + snapshot}
    """
    d = sess.driver
    with sess.lock:
        d.switch_to.default_content()
        dpr = float(d.execute_script("return window.devicePixelRatio || 1") or 1)
        X, Y = x / dpr, y / dpr
        path: List[str] = []
        info = None
        for _ in range(6):  # вложенные фреймы
            info = d.execute_script(LOCATE_JS, X, Y, mode)
            if not info:
                return {"ok": False, "steps": [], "message": "под этой точкой нет элемента", **snapshot(sess)}
            if "frame" in info:
                d.switch_to.frame(info["frame"])
                path.append(info["key"])
                X -= info["left"]
                Y -= info["top"]
                continue
            break
        el = info["el"]
        sel, alt = info["sel"], info["alt"]
        steps: List[Dict] = []
        ok, message = True, ""

        if mode in ("click", "reboot") and info["tag"] in ("html", "body", "form", "table", "tbody", "tr", "frameset"):
            return {
                "ok": False,
                "steps": [],
                "message": "под точкой нет кнопки или ссылки — щёлкните точнее",
                **snapshot(sess),
            }
        if mode == "click" and info["tag"] != "a" and SAFE_RESTART.search(info["text"] or ""):
            # Кнопка самой перезагрузки: при записи её не нажимаем — иначе аппарат уйдёт в рестарт днём
            return {
                "ok": False,
                "steps": [],
                "message": f"«{info['text'][:60]}» похоже на кнопку перезагрузки — выберите режим "
                "«Кнопка перезагрузки (не нажимать)», она запишется без нажатия",
                **snapshot(sess),
            }
        level = danger_level(info["text"]) if mode in ("click", "reboot") else ""
        if level == "hard":
            return {
                "ok": False,
                "steps": [],
                "message": f"«{info['text'][:60]}» похоже на сброс/удаление настроек — не нажимаю и не записываю",
                **snapshot(sess),
            }
        if level == "soft" and not force:
            return {
                "ok": False,
                "confirm": True,
                "steps": [],
                "message": f"«{info['text'][:60]}» похоже на сброс. Если это вкладка или пункт меню (у Kyocera "
                "перезапуск лежит во вкладке «Сброс»), подтвердите — нажму и запишу шаг",
                **snapshot(sess),
            }
        if mode == "click":
            el.click()
            steps.append({"type": "click", "selector": sel, "alt": alt, "wait": 2})
            message = f"Клик: {info['text'] or sel}"
        elif mode in ("login", "password", "text"):
            if info["tag"] not in ("input", "textarea"):
                return {"ok": False, "steps": [], "message": "это не поле ввода — щёлкните по полю", **snapshot(sess)}
            value = {"login": "{username}", "password": "{password}"}.get(mode, text)
            real = {"login": sess.username, "password": sess.password}.get(mode, text)
            el.clear()
            el.send_keys(real)
            steps.append({"type": "send_keys", "selector": sel, "alt": alt, "value": value, "wait": 1})
            message = {"login": "Введён логин", "password": "Введён пароль"}.get(mode, f"Введено «{text}»")
            if mode != "text" and not real:
                ok, message = False, message + " — но учётка не задана, поле осталось пустым"
        elif mode == "serial":
            value = info["text"]
            ok = serial_matches(sess.printer.serial_number, value)
            if ok:
                steps.append({"type": "check_serial", "xpath": sel, "wait": 1})
                message = f"Серийник на странице «{value[:60]}» совпал с карточкой"
            else:
                message = (
                    f"«{value[:60]}» — не серийник этого аппарата (в карточке {sess.printer.serial_number}), "
                    "шаг не записан"
                )
        elif mode == "mac":
            found = macs_in(info["text"])
            expected = macs_in(sess.printer.mac_address or "")
            if not found:
                ok, message = False, f"в «{info['text'][:60]}» нет MAC-адреса, шаг не записан"
            elif expected and expected[0] not in found:
                ok, message = False, f"MAC на странице {found[0]}, в карточке {expected[0]} — шаг не записан"
            else:
                steps.append({"type": "check_mac", "xpath": sel, "wait": 1})
                message = (
                    f"MAC на странице {found[0]} совпал"
                    if expected
                    else f"MAC на странице {found[0]}; в карточке MAC не заполнен — у такого аппарата шаг пропустится"
                )
        elif mode == "value":
            # Веб-парсер: значение для правила. Шаг не пишем — правило = шаги до этой страницы + XPath
            from .web_parser import extract_numeric_value

            value = (info["text"] or "").strip()
            pick = {"text": value[:200], "xpath": sel, "alt": alt}
            try:
                pick["number"] = extract_numeric_value(value)
            except Exception:
                pick["number"] = None
            res_steps = _frame_steps(sess, path)
            return {
                "ok": bool(value),
                "steps": res_steps,
                "pick": pick,
                "message": f"Значение «{value[:60]}»" if value else "у элемента нет текста — щёлкните по самому числу",
                **snapshot(sess),
            }
        elif mode == "reboot":
            steps.append({"type": "click", "selector": sel, "alt": alt, "wait": 3, "reboot": True})
            message = (
                f"Записано без нажатия: {info['text'] or sel}. Если аппарат после этой кнопки спрашивает "
                "подтверждение — добавьте «Подтвердить диалог» и отметьте как перезагрузку"
            )
        else:
            return {"ok": False, "steps": [], "message": f"неизвестный режим {mode}", **snapshot(sess)}

        steps = _frame_steps(sess, path) + steps  # переход во фрейм — только вместе с записанным шагом
        if mode not in ("serial", "mac", "reboot"):
            time.sleep(1)
            try:
                d.switch_to.alert  # noqa: B018 — диалог после действия: страницу не трогаем
            except Exception:
                _wait_ready(d)
        return {"ok": ok, "steps": steps, "message": message, **snapshot(sess)}


def answer_alert(sess: "LiveSession", accept: bool) -> Dict:
    with sess.lock:
        alert = sess.driver.switch_to.alert
        text = alert.text
        steps = []
        if accept:
            alert.accept()
            steps.append({"type": "accept_alert", "wait": 2})
        else:
            alert.dismiss()
        time.sleep(1)
        _wait_ready(sess.driver)
        return {
            "ok": True,
            "steps": steps,
            "message": ("Диалог подтверждён" if accept else "Диалог отменён (шаг не записан)") + f": {text[:80]}",
            **snapshot(sess),
        }


def navigate(sess: "LiveSession", action: str, start_path: str = "/") -> Dict:
    """restart — снова стартовая страница (запись продолжается с начала), scroll_down / scroll_up."""
    d = sess.driver
    with sess.lock:
        d.switch_to.default_content()
        if action == "restart":
            from .web_parser import join_printer_url

            d.get(join_printer_url(sess.base_url, start_path or "/"))
            _wait_ready(d)
            sess.rec_frame = []
        elif action in ("scroll_down", "scroll_up"):
            d.execute_script("window.scrollBy(0, arguments[0])", 600 if action == "scroll_down" else -600)
            time.sleep(0.5)
        return {"ok": True, "steps": [], "message": "", **snapshot(sess)}
