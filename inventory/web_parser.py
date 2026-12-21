# inventory/web_parser.py

import ipaddress
import json
import logging
import os
import platform
import re
import socket
import xml.etree.ElementTree as ET
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse
from xml.dom import minidom

from lxml import html
from requests.adapters import HTTPAdapter
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from urllib3.util.ssl_ import create_urllib3_context

from .utils import USAGE_TAGS

logger = logging.getLogger(__name__)


# Облачные metadata-адреса вне link-local (Alibaba, AWS IPv6) — приватные сети принтеров при этом разрешены
_METADATA_NETS = [ipaddress.ip_network(n) for n in ("100.100.100.200/32", "fd00:ec2::254/128")]
# Путь страницы на аппарате: один ведущий «/», без «@» (userinfo уводит хост), обратного слэша и пробелов
_PRINTER_PATH_RE = re.compile(r"/(?!/)[^@\\\s]*")


def _blocked_ip_reason(ip) -> str:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_multicast or ip.is_reserved:
        return f"Запрещённый IP-адрес: {ip}"
    if any(ip in net for net in _METADATA_NETS):
        return "Запрещённый IP-адрес: cloud metadata endpoint"
    return ""


def _resolve_host(hostname: str):
    """IP хоста: канонический IP как есть, остальное (имена, 127.1, 0x7f000001, 2130706433) — через резолвер."""
    try:
        return [ipaddress.ip_address(hostname)]
    except ValueError:
        pass
    infos = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
    return [ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos]


def validate_printer_url(url: str) -> Tuple[bool, str]:
    """
    Валидирует URL для веб-парсинга принтеров.
    Разрешает только http/https; хост резолвится, и все его адреса проверяются: запрещены loopback,
    0.0.0.0/::, link-local (169.254.169.254), multicast, зарезервированные и metadata-адреса.
    Приватные сети разрешены — принтеры живут в них.
    """
    if not url or not isinstance(url, str):
        return False, "URL не указан"

    try:
        parsed = urlparse(url)
    except Exception:
        return False, "Некорректный URL"

    if parsed.scheme not in ("http", "https"):
        return False, f"Недопустимый протокол: {parsed.scheme}. Разрешены только http и https"
    if "@" in parsed.netloc or "\\" in url:
        return False, "URL не должен содержать «@» и «\\» в адресе хоста"

    hostname = parsed.hostname
    if not hostname:
        return False, "URL не содержит hostname"

    try:
        addresses = _resolve_host(hostname)
    except (OSError, UnicodeError, ValueError):
        return False, f"Не удалось определить IP-адрес хоста {hostname}"
    if not addresses:
        return False, f"Не удалось определить IP-адрес хоста {hostname}"
    for ip in addresses:
        reason = _blocked_ip_reason(ip)
        if reason:
            return False, reason

    return True, ""


def printer_base_url(printer, protocol: str) -> str:
    """http(s)://<IP аппарата>; протокол — только http/https."""
    if protocol not in ("http", "https"):
        raise ValueError(f"недопустимый протокол {protocol!r}: разрешены http и https")
    host = str(printer.ip_address or "")
    if ":" in host:
        host = f"[{host}]"
    return f"{protocol}://{host}"


def join_printer_url(base_url: str, path) -> str:
    """
    base_url + путь страницы так, чтобы хост не сменился: «@127.1/», «//evil/», «\\evil» отклоняются.
    Используется везде, где Selenium открывает страницу аппарата по пути из правила, сценария или запроса.
    """
    path = path or "/"
    if not isinstance(path, str) or not _PRINTER_PATH_RE.fullmatch(path):
        raise ValueError(f"недопустимый путь страницы {str(path)[:80]!r}: нужен /путь без «@», «\\» и пробелов")
    url = base_url + path
    if urlparse(url).netloc != urlparse(base_url).netloc:
        raise ValueError(f"путь {path[:80]!r} меняет адрес аппарата")
    return url


def _validate_rule_url(url: str, printer) -> Tuple[bool, str]:
    """
    Валидация URL, собранного из правила парсинга: общий блоклист +
    хост обязан совпадать с IP принтера (защита от userinfo-инъекции
    вида url_path="@169.254.169.254/...").
    """
    is_valid, error = validate_printer_url(url)
    if not is_valid:
        return False, error

    hostname = urlparse(url).hostname or ""
    try:
        if ipaddress.ip_address(hostname) == ipaddress.ip_address(printer.ip_address):
            return True, ""
    except ValueError:
        if hostname == printer.ip_address:
            return True, ""
    return False, f"Хост URL ({hostname}) не совпадает с IP принтера ({printer.ip_address})"


class SSLAdapter(HTTPAdapter):
    """Адаптер для старых SSL протоколов"""

    def init_poolmanager(self, *args, **kwargs):
        context = create_urllib3_context()
        context.set_ciphers("DEFAULT@SECLEVEL=1")
        context.check_hostname = False
        context.verify_mode = 0
        kwargs["ssl_context"] = context
        return super().init_poolmanager(*args, **kwargs)


# inventory/web_parser.py


def create_selenium_driver():
    """
    Создает Selenium WebDriver для Microsoft Edge в headless режиме.
    """
    try:
        from selenium.webdriver.edge.options import Options as EdgeOptions
        from selenium.webdriver.edge.service import Service

        edge_options = EdgeOptions()

        # Headless режим
        edge_options.add_argument("--headless=new")

        # Базовые настройки
        edge_options.add_argument("--no-sandbox")
        edge_options.add_argument("--disable-dev-shm-usage")
        edge_options.add_argument("--disable-gpu")
        edge_options.add_argument("--window-size=1920,1080")

        # SSL и сертификаты
        edge_options.add_argument("--ignore-certificate-errors")
        edge_options.add_argument("--allow-insecure-localhost")
        edge_options.add_argument("--ignore-ssl-errors")

        # User Agent
        edge_options.add_argument(
            "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36 Edg/120.0.0.0"
        )

        # Отключаем автоматизацию
        edge_options.add_argument("--disable-blink-features=AutomationControlled")
        edge_options.add_experimental_option("excludeSwitches", ["enable-automation"])
        edge_options.add_experimental_option("useAutomationExtension", False)

        # Определяем путь к драйверу и браузеру
        current_dir = os.path.dirname(os.path.abspath(__file__))

        if platform.system() == "Darwin":  # macOS
            driver_path = os.path.join(current_dir, "edgedriver_mac64_m1", "msedgedriver")
            edge_binary = "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"

        elif platform.system() == "Linux":
            driver_path = os.path.join(current_dir, "edgedriver_linux64", "msedgedriver")

            # 🔥 ЯВНО УКАЗЫВАЕМ ПУТЬ К EDGE
            edge_binary = "/usr/bin/microsoft-edge"

            # Проверяем существование
            if not os.path.exists(edge_binary):
                # Пробуем альтернативные пути
                for alt_path in ["/usr/bin/microsoft-edge-stable", "/opt/microsoft/msedge/msedge"]:
                    if os.path.exists(alt_path):
                        edge_binary = alt_path
                        break
                else:
                    raise FileNotFoundError(f"Microsoft Edge not found. Tried: {edge_binary}")

        else:
            raise ValueError("Unsupported platform: Only macOS and Linux are supported.")

        # Проверяем драйвер
        if not os.path.exists(driver_path):
            raise FileNotFoundError(f"Driver not found at {driver_path}")

        # Делаем драйвер исполняемым
        os.chmod(driver_path, 0o755)

        # Указываем путь к браузеру
        if os.path.exists(edge_binary):
            edge_options.binary_location = edge_binary
            logger.info(f"Using Edge binary: {edge_binary}")
        else:
            raise FileNotFoundError(f"Edge binary not found: {edge_binary}")

        from .selenium_guard import kill_orphans, track

        kill_orphans()  # браузеры, оставшиеся от убитых процессов (деплой, kill воркера)
        service = Service(executable_path=driver_path)
        driver = webdriver.Edge(service=service, options=edge_options)
        track(driver)
        driver.set_page_load_timeout(30)

        logger.info("✓ Edge WebDriver created successfully (headless mode)")
        logger.info(f"Driver: {driver_path}")
        logger.info(f"Browser: {edge_binary}")

        return driver

    except Exception as e:
        logger.error(f"Failed to create Edge WebDriver: {e}", exc_info=True)

        # Подробное сообщение об ошибке
        error_msg = f"Could not create Edge WebDriver: {str(e)}\n"
        error_msg += f"Platform: {platform.system()}\n"

        if platform.system() == "Linux":
            error_msg += "\nTroubleshooting for Linux:\n"
            error_msg += "1. Check Edge installation: which microsoft-edge\n"
            error_msg += "2. Check driver: ls -la inventory/edgedriver_linux64/msedgedriver\n"
            error_msg += "3. Test manually: /usr/bin/microsoft-edge --version\n"
            error_msg += "4. Check permissions: ls -la /usr/bin/microsoft-edge\n"

        raise RuntimeError(error_msg)


def apply_regex_processing(value: str, regex_pattern: str, regex_replacement: str) -> str:
    """Применяет регулярное выражение для обработки значения"""

    if not regex_pattern:
        return value

    try:
        if regex_replacement:
            processed = re.sub(regex_pattern, regex_replacement, str(value))
        else:
            match = re.search(regex_pattern, str(value))
            if match:
                processed = match.group(1) if match.groups() else match.group(0)
            else:
                processed = value

        return str(processed).upper()
    except Exception as e:
        logger.error(f"Regex processing error: {e}")
        return value


def extract_numeric_value(value: str) -> int:
    """Извлекает числовое значение из строки"""

    cleaned = str(value).replace(" ", "").replace(",", "").split(".")[0]
    numbers = re.findall(r"\d+", cleaned)

    if numbers:
        return int("".join(numbers))

    return 0


def normalize_mac_address(mac: str) -> Optional[str]:
    """Нормализует MAC-адрес к формату XX:XX:XX:XX:XX:XX"""

    mac_clean = re.sub(r"[:\-\s]", "", str(mac).upper())

    if re.match(r"^[0-9A-F]{12}$", mac_clean):
        return ":".join([mac_clean[i : i + 2] for i in range(0, 12, 2)])

    return None


def short_error(e: Exception) -> str:
    """Selenium в str(e) кладёт многострочный stacktrace — в логах и UI он бесполезен"""
    msg = str(e).split("Stacktrace:", 1)[0].strip()
    msg = re.sub(r"^Message:\s*", "", msg).strip().rstrip(";").strip()
    return msg or type(e).__name__


def substitute_formula_vars(formula: str, context: Dict[str, int]) -> str:
    """Подставляет значения переменных в формулу.

    Замена по границам слова: иначе rule_1 частично затирает rule_12."""
    formula_str = formula
    for var_name in sorted(context, key=len, reverse=True):
        formula_str = re.sub(rf"\b{re.escape(var_name)}\b", str(context[var_name]), formula_str)
    return formula_str


def safe_eval_formula(formula: str, context: Dict[str, int]) -> int:
    """Безопасно вычисляет математическую формулу"""

    import ast

    try:
        formula_str = substitute_formula_vars(formula, context)

        # Проверяем что остались только допустимые символы
        allowed_chars = set("0123456789+-*/(). ")
        if not all(c in allowed_chars for c in formula_str):
            raise ValueError(f"Недопустимые символы в формуле: {formula_str}")

        # Парсим формулу в AST
        tree = ast.parse(formula_str, mode="eval")

        # Разрешенные операции
        allowed_nodes = (
            ast.Expression,
            ast.BinOp,
            ast.UnaryOp,
            ast.Num,
            ast.Constant,
            ast.Add,
            ast.Sub,
            ast.Mult,
            ast.Div,
            ast.FloorDiv,
            ast.Mod,
            ast.Pow,
            ast.UAdd,
            ast.USub,
        )

        # Проверяем что все узлы разрешены
        for node in ast.walk(tree):
            if not isinstance(node, allowed_nodes):
                raise ValueError(f"Недопустимая операция: {type(node).__name__}")

        # Безопасно вычисляем
        result = eval(compile(tree, "", "eval"), {"__builtins__": {}}, {})
        return int(result)

    except Exception as e:
        raise ValueError(f"Ошибка вычисления формулы '{formula}': {str(e)}")


def execute_web_parsing(printer, rules: list, trace: Optional[list] = None) -> Tuple[bool, Dict[str, Any], str]:
    """
    Выполняет веб-парсинг принтера по заданным правилам.

    Args:
        trace: если передан список, в него пишется пошаговый результат каждого
               правила (raw/processed/итоговое значение, подстановка формул, ошибки)

    Returns:
        (success, results_dict, error_message)
    """

    if not rules:
        return False, {}, "Нет правил парсинга"

    results = {}
    errors = []
    rule_results = {}  # Для вычисляемых полей

    def _trace(entry: dict):
        if trace is not None:
            trace.append(entry)

    driver = None

    try:
        driver = create_selenium_driver()

        # Группируем правила по URL
        rules_by_url = {}
        for rule in rules:
            url = f"{rule.protocol}://{printer.ip_address}{rule.url_path}"
            if url not in rules_by_url:
                rules_by_url[url] = []
            rules_by_url[url].append(rule)

        # Обрабатываем каждый URL
        # display_url — без credentials: только он попадает в trace, ошибки и логи
        for display_url, url_rules in rules_by_url.items():
            is_valid, validation_error = _validate_rule_url(display_url, printer)
            if not is_valid:
                error_msg = f"Недопустимый URL {display_url}: {validation_error}"
                errors.append(error_msg)
                logger.warning(f"Blocked web parsing URL for printer {printer.pk}: {validation_error}")
                for rule in url_rules:
                    if not rule.is_calculated:
                        _trace(
                            {
                                "rule_id": rule.id,
                                "field_name": rule.field_name,
                                "url": display_url,
                                "raw_value": None,
                                "processed_value": None,
                                "final_value": None,
                                "error": error_msg,
                            }
                        )
                continue

            try:
                url = display_url
                parsed_base = urlparse(display_url)

                # Аутентификация если нужна
                if printer.web_username:
                    from urllib.parse import urlunparse

                    parsed = urlparse(display_url)
                    url = urlunparse(
                        (
                            parsed.scheme,
                            f"{printer.web_username}:{printer.web_password}@{parsed.netloc}",
                            parsed.path,
                            parsed.params,
                            parsed.query,
                            parsed.fragment,
                        )
                    )

                # Для записанных кликами правил: open — путь на этом аппарате, {username}/{password} — учётка
                action_ctx = {
                    "base_url": f"{parsed_base.scheme}://{parsed_base.netloc}",
                    "username": printer.web_username or "",
                    "password": printer.web_password or "",
                }
                # Правила с действиями мутируют DOM (клики, ввод), поэтому им нужна
                # свежая загрузка страницы. Правила без действий выполняем первыми
                # на одной общей загрузке.
                ordered_rules = sorted(url_rules, key=lambda r: bool(r.actions_chain))
                fresh_page = False

                # Обрабатываем правила для этого URL
                for rule in ordered_rules:
                    if rule.is_calculated:
                        continue  # Вычисляемые поля обработаем позже

                    try:
                        actions = json.loads(rule.actions_chain) if rule.actions_chain else []

                        if not fresh_page or actions:
                            driver.get(url)
                            fresh_page = True

                        # Выполняем цепочку действий если есть
                        if actions:
                            for action in actions:
                                execute_action(driver, action, action_ctx)
                            fresh_page = False

                        # Парсим значение
                        tree = html.fromstring(driver.page_source)
                        result = tree.xpath(rule.xpath)

                        if result:
                            if isinstance(result, list):
                                raw_value = (
                                    result[0].text_content().strip()
                                    if hasattr(result[0], "text_content")
                                    else str(result[0])
                                )
                            else:
                                raw_value = (
                                    result.text_content().strip() if hasattr(result, "text_content") else str(result)
                                )

                            # Применяем regex
                            processed_value = apply_regex_processing(
                                raw_value, rule.regex_pattern, rule.regex_replacement
                            )

                            # Обработка в зависимости от типа поля
                            if rule.field_name == "mac_address":
                                final_value = normalize_mac_address(processed_value)
                                results[rule.field_name] = final_value
                            elif rule.field_name == "serial_number":
                                final_value = processed_value
                                results[rule.field_name] = processed_value
                            else:
                                # Для счетчиков извлекаем числовое значение
                                numeric_value = extract_numeric_value(processed_value)
                                final_value = numeric_value
                                rule_results[rule.id] = numeric_value
                                # Переменные (variable_*) — только для формул, не сохраняем в результаты
                                if not rule.field_name.startswith("variable_"):
                                    results[rule.field_name] = numeric_value

                            _trace(
                                {
                                    "rule_id": rule.id,
                                    "field_name": rule.field_name,
                                    "url": display_url,
                                    "raw_value": raw_value,
                                    "processed_value": processed_value,
                                    "final_value": final_value,
                                    "error": None,
                                }
                            )
                        else:
                            error_msg = f"XPath не дал результата для {rule.field_name}: {rule.xpath}"
                            errors.append(error_msg)
                            _trace(
                                {
                                    "rule_id": rule.id,
                                    "field_name": rule.field_name,
                                    "url": display_url,
                                    "raw_value": None,
                                    "processed_value": None,
                                    "final_value": None,
                                    "error": error_msg,
                                }
                            )

                    except Exception as e:
                        errors.append(f"Ошибка парсинга {rule.field_name}: {short_error(e)}")
                        logger.error(f"Parsing error for {rule.field_name}: {e}", exc_info=True)
                        _trace(
                            {
                                "rule_id": rule.id,
                                "field_name": rule.field_name,
                                "url": display_url,
                                "raw_value": None,
                                "processed_value": None,
                                "final_value": None,
                                "error": short_error(e),
                            }
                        )

            except Exception as e:
                errors.append(f"Ошибка загрузки {display_url}: {short_error(e)}")
                logger.error(f"URL loading error {display_url}: {e}", exc_info=True)
                for rule in url_rules:
                    if not rule.is_calculated:
                        _trace(
                            {
                                "rule_id": rule.id,
                                "field_name": rule.field_name,
                                "url": display_url,
                                "raw_value": None,
                                "processed_value": None,
                                "final_value": None,
                                "error": f"Ошибка загрузки страницы: {short_error(e)}",
                            }
                        )

        # Обрабатываем вычисляемые поля
        for rule in rules:
            if not rule.is_calculated:
                continue

            calc_entry = {
                "rule_id": rule.id,
                "field_name": rule.field_name,
                "is_calculated": True,
                "formula": rule.calculation_formula,
                "context": None,
                "substituted_formula": None,
                "final_value": None,
                "error": None,
            }
            try:
                source_rule_ids = json.loads(rule.source_rules) if rule.source_rules else []
                formula = rule.calculation_formula

                if not source_rule_ids or not formula:
                    calc_entry["error"] = f"Вычисляемое поле {rule.field_name} не имеет источников или формулы"
                    errors.append(calc_entry["error"])
                    _trace(calc_entry)
                    continue

                # Создаем контекст для вычисления
                context = {}
                missing = []
                for rule_id in source_rule_ids:
                    if rule_id in rule_results:
                        context[f"rule_{rule_id}"] = rule_results[rule_id]
                    else:
                        missing.append(rule_id)
                        errors.append(f"Правило {rule_id} не имеет результата для формулы {rule.field_name}")

                calc_entry["context"] = dict(context)

                if missing:
                    calc_entry["error"] = f"Нет результатов исходных правил: {missing}"
                    _trace(calc_entry)
                    continue

                # Вычисляем формулу
                calc_entry["substituted_formula"] = substitute_formula_vars(formula, context)
                result_value = safe_eval_formula(formula, context)
                results[rule.field_name] = result_value
                calc_entry["final_value"] = result_value
                _trace(calc_entry)

            except Exception as e:
                errors.append(f"Ошибка вычисления {rule.field_name}: {str(e)}")
                logger.error(f"Calculation error for {rule.field_name}: {e}", exc_info=True)
                calc_entry["error"] = str(e)
                _trace(calc_entry)

    finally:
        if driver:
            from .selenium_guard import quit_driver

            quit_driver(driver)

    if not results:
        return False, {}, "; ".join(errors) if errors else "Нет результатов"

    return True, results, "; ".join(errors) if errors else ""


def get_selector_type(selector):
    """Определяет тип селектора: XPath или CSS"""
    if not selector:
        return By.CSS_SELECTOR
    # XPath обычно начинается с / или // или содержит специфичные символы
    if selector.startswith("/") or selector.startswith("("):
        return By.XPATH
    # Проверка на XPath функции и оси
    xpath_indicators = [
        "[",
        "@",
        "contains(",
        "text()",
        "following-sibling",
        "preceding-sibling",
        "ancestor",
        "descendant",
        "parent",
        "child",
    ]
    if any(indicator in selector for indicator in xpath_indicators):
        return By.XPATH
    return By.CSS_SELECTOR


def _find(driver, selector: str, alt=(), clickable: bool = False):
    """Элемент по селектору; не нашёлся — по запасным (их пишет запись кликами / Chrome Recorder)."""
    from selenium.common.exceptions import TimeoutException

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


def _alert_open(driver) -> bool:
    try:
        driver.switch_to.alert  # noqa: B018
        return True
    except Exception:
        return False


ACTION_KEYS = {"Enter": "ENTER", "Tab": "TAB", "Escape": "ESCAPE", "Space": "SPACE"}


def execute_action(driver, action: dict, ctx: Optional[Dict[str, str]] = None):
    """
    Выполняет действие в браузере.

    Типы: click, send_keys, wait (как раньше) и для записанных кликами правил — open (путь на том же
    аппарате), switch_frame (name/id, index:N, XPath, default, parent), key (Enter/Tab/Escape/Space),
    accept_alert. В send_keys {username}/{password} подставляются из учётки принтера (ctx).
    parse — не действие, а описание правила для интерфейса: пропускаем.
    """

    import time

    from selenium.webdriver.common.keys import Keys

    ctx = ctx or {}
    action_type = action.get("type")
    selector = action.get("selector")
    value = action.get("value", "")
    wait = action.get("wait", 1)
    alt = action.get("alt") or []

    if action_type == "click":
        element = _find(driver, selector, alt, clickable=True)
        element.click()
        time.sleep(wait)

        # При открытом confirm()/alert() любой execute_script закрывает диалог «Отмена» —
        # следующий шаг «Подтвердить диалог» уже нечего было бы подтверждать
        if not _alert_open(driver):
            try:
                WebDriverWait(driver, 5).until(
                    lambda d: d.execute_script('return typeof jQuery === "undefined" || jQuery.active === 0')
                )
            except Exception:
                pass

    elif action_type == "send_keys":
        element = _find(driver, selector, alt)
        element.clear()
        text = (
            str(value).replace("{username}", ctx.get("username") or "").replace("{password}", ctx.get("password") or "")
        )
        element.send_keys(text)
        time.sleep(wait)

    elif action_type == "wait":
        time.sleep(wait)

    elif action_type == "open":
        driver.get(join_printer_url(ctx.get("base_url") or "", action.get("path", "/")))
        time.sleep(wait)

    elif action_type == "switch_frame":
        if selector in ("", None, "default"):
            driver.switch_to.default_content()
        elif selector == "parent":
            driver.switch_to.parent_frame()
        elif selector.startswith("index:"):
            driver.switch_to.frame(int(selector[6:]))
        elif re.fullmatch(r"[\w-]+", selector):
            driver.switch_to.frame(selector)  # name или id фрейма
        else:
            driver.switch_to.frame(driver.find_element(get_selector_type(selector), selector))
        time.sleep(wait)

    elif action_type == "key":
        driver.switch_to.active_element.send_keys(getattr(Keys, ACTION_KEYS[action["key"]]))
        time.sleep(wait)

    elif action_type == "accept_alert":
        WebDriverWait(driver, int(action.get("timeout") or 10)).until(EC.alert_is_present()).accept()
        time.sleep(wait)


def export_to_xml(printer, results: Dict[str, Any]) -> str:
    """Экспортирует результаты в XML формат совместимый с GLPI"""

    root = ET.Element("REQUEST")

    # DEVICEID
    device_id = ET.SubElement(root, "DEVICEID")
    device_id.text = results.get("serial_number", "unknown")

    # QUERY
    query = ET.SubElement(root, "QUERY")
    query.text = "WEBQUERY"

    # CONTENT
    content = ET.SubElement(root, "CONTENT")

    # DEVICE
    device = ET.SubElement(content, "DEVICE")

    # INFO
    info = ET.SubElement(device, "INFO")

    model_elem = ET.SubElement(info, "MODEL")
    model_elem.text = printer.model_display or ""

    name_elem = ET.SubElement(info, "NAME")
    name_elem.text = printer.model_display or ""

    serial_elem = ET.SubElement(info, "SERIAL")
    serial_elem.text = results.get("serial_number", printer.serial_number) or ""

    mac_elem = ET.SubElement(info, "MAC")
    mac_elem.text = results.get("mac_address", printer.mac_address) or ""

    manufacturer_elem = ET.SubElement(info, "MANUFACTURER")
    if printer.device_model and printer.device_model.manufacturer:
        manufacturer_elem.text = printer.device_model.manufacturer.name
    else:
        manufacturer_elem.text = "Unknown"

    type_elem = ET.SubElement(info, "TYPE")
    type_elem.text = "PRINTER"

    # IPS
    ips_elem = ET.SubElement(info, "IPS")
    ip_elem = ET.SubElement(ips_elem, "IP")
    clean_ip = printer.ip_address.replace("http://", "").replace("https://", "").split(":")[0].split("/")[0]
    ip_elem.text = clean_ip

    # PAGECOUNTERS
    pagecounters = ET.SubElement(device, "PAGECOUNTERS")

    total_elem = ET.SubElement(pagecounters, "TOTAL")
    total_elem.text = str(results.get("counter", 0))

    bw_a4_elem = ET.SubElement(pagecounters, "BW_A4")
    bw_a4_elem.text = str(results.get("counter_a4_bw", 0))

    bw_a3_elem = ET.SubElement(pagecounters, "BW_A3")
    bw_a3_elem.text = str(results.get("counter_a3_bw", 0))

    color_a4_elem = ET.SubElement(pagecounters, "COLOR_A4")
    color_a4_elem.text = str(results.get("counter_a4_color", 0))

    color_a3_elem = ET.SubElement(pagecounters, "COLOR_A3")
    color_a3_elem.text = str(results.get("counter_a3_color", 0))

    for field, tag in USAGE_TAGS.items():
        if results.get(field) is not None:
            ET.SubElement(pagecounters, tag).text = str(results[field])

    # CARTRIDGES (расходники)
    if results.get("transfer_kit") or any(k.startswith(("toner_", "drum_")) for k in results):
        cartridges = ET.SubElement(device, "CARTRIDGES")
        if results.get("transfer_kit"):
            ET.SubElement(cartridges, "TRANSFERKIT").text = str(results["transfer_kit"])

        for color in ["black", "cyan", "magenta", "yellow"]:
            toner_key = f"toner_{color}"
            drum_key = f"drum_{color}"

            if toner_key in results:
                toner_elem = ET.SubElement(cartridges, f"TONER{color.upper()}")
                toner_elem.text = str(results[toner_key])

            if drum_key in results:
                drum_elem = ET.SubElement(cartridges, f"DRUM{color.upper()}")
                drum_elem.text = str(results[drum_key])

    # MODULEVERSION
    moduleversion = ET.SubElement(content, "MODULEVERSION")
    moduleversion.text = "6.8"

    # PROCESSNUMBER
    processnumber = ET.SubElement(content, "PROCESSNUMBER")
    processnumber.text = "1"

    # Форматируем XML
    xml_str = ET.tostring(root, encoding="unicode")
    dom = minidom.parseString(xml_str)
    pretty_xml = dom.toprettyxml(indent="  ")

    # Убираем лишние строки
    lines = [line for line in pretty_xml.split("\n") if line.strip()]
    pretty_xml = "\n".join(lines[1:])

    return pretty_xml
