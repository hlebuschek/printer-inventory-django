# inventory/views/web_parser_views.py

import ipaddress
import json
import logging
import re
from html import escape as html_escape
from urllib.parse import urljoin, urlparse

from lxml import html

from django.contrib.auth.decorators import login_required, permission_required
from django.db import models
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_http_methods, require_POST

from access.services.change_log_service import ChangeLogService

from ..models import Printer, WebParsingRule
from ..web_parser import join_printer_url
from ..web_parser import validate_printer_url as _validate_printer_url

logger = logging.getLogger(__name__)


_RULE_FIELDS = {name for name, _ in WebParsingRule.FIELD_CHOICES}


def _printer_url_error(url):
    """
    Ошибка для URL из браузера пользователя (fetch_page, execute_action, proxy_page) или "".
    Кроме общего блоклиста хост обязан быть IP принтера из базы: сервер ходит только на аппараты.
    """
    ok, error = _validate_printer_url(url)
    if not ok:
        return error
    host = urlparse(url).hostname or ""
    try:
        ip = str(ipaddress.ip_address(host))
    except ValueError:
        return f"Укажите IP-адрес принтера, а не имя хоста ({host})"
    if not Printer.objects.filter(ip_address=ip).exists():
        return f"Адреса {ip} нет среди принтеров"
    return ""


def _actions_error(actions):
    """Шаги правила: «open» — только путь на этом же аппарате."""
    for i, action in enumerate(actions or [], 1):
        if isinstance(action, dict) and action.get("type") == "open":
            try:
                join_printer_url("http://0.0.0.0", action.get("path"))
            except ValueError as e:
                return f"Шаг {i}: {e}"
    return ""


def _rule_data(rule):
    """Данные правила для сравнения в логе изменений (без ссылки на принтер)."""
    data = ChangeLogService.get_model_data(rule)
    data.pop("printer", None)
    return data


@login_required
@permission_required("inventory.access_inventory_app", raise_exception=True)
@permission_required("inventory.manage_web_parsing", raise_exception=True)
@require_POST
def save_web_parsing_rule(request):
    """Сохранение, обновление или удаление правила веб-парсинга"""
    data = json.loads(request.body)

    # Проверка на удаление
    if data.get("delete"):
        edit_id = data.get("edit_id")
        if edit_id:
            try:
                rule = WebParsingRule.objects.get(id=edit_id)
                printer = rule.printer
                rule_label = rule.get_field_name_display()
                rule.delete()
                ChangeLogService.log_related_change(
                    printer,
                    {"web_parsing_rule": {"old": rule_label, "new": None, "label": "Правило веб-парсинга"}},
                    user=request.user,
                    request=request,
                )
                return JsonResponse({"success": True, "message": "Правило удалено"})
            except WebParsingRule.DoesNotExist:
                return JsonResponse({"success": False, "error": "Правило не найдено"}, status=404)
        return JsonResponse({"success": False, "error": "Не указан ID правила для удаления"}, status=400)

    # Проверка на редактирование
    edit_id = data.get("edit_id")
    old_data = None
    if edit_id and edit_id != 0:
        # Обновление существующего правила
        try:
            rule = WebParsingRule.objects.get(id=edit_id)
            old_data = _rule_data(rule)
        except WebParsingRule.DoesNotExist:
            return JsonResponse({"success": False, "error": "Правило не найдено"}, status=404)
    else:
        # Создание нового правила
        rule = WebParsingRule(printer_id=data["printer_id"])

    # Обновление полей
    protocol = data.get("protocol", "http")
    if protocol not in ("http", "https"):
        return JsonResponse({"success": False, "error": "Недопустимый протокол. Разрешены http и https"}, status=400)
    url_path = data.get("url_path") or "/"
    try:
        join_printer_url("http://0.0.0.0", url_path)
    except ValueError:
        return JsonResponse(
            {"success": False, "error": "Путь URL должен начинаться с «/» и не содержать «@», «\\» и пробелов"},
            status=400,
        )
    if data.get("field_name") not in _RULE_FIELDS:
        return JsonResponse({"success": False, "error": "Неизвестное поле правила"}, status=400)
    rule.protocol = protocol
    rule.url_path = url_path
    rule.field_name = data["field_name"]
    rule.xpath = data.get("xpath", "")
    # фронтенд шлёт regex_pattern; «regex» — старое имя (шаблоны, API)
    rule.regex_pattern = data.get("regex_pattern", data.get("regex", "")) or ""
    rule.regex_replacement = data.get("regex_replacement", "")
    rule.is_calculated = data.get("is_calculated", False)
    # Фронтенд отправляет selected_rules, сохраняем в source_rules
    rule.source_rules = data.get("selected_rules", data.get("source_rules", ""))
    rule.calculation_formula = data.get("calculation_formula", "")
    # actions может быть массивом, преобразуем в JSON строку
    actions = data.get("actions", data.get("actions_chain", ""))
    if isinstance(actions, str) and actions:
        try:
            actions_list = json.loads(actions)
        except ValueError:
            return JsonResponse({"success": False, "error": "Цепочка действий не разбирается как JSON"}, status=400)
    else:
        actions_list = actions if isinstance(actions, list) else []
    actions_error = _actions_error(actions_list if isinstance(actions_list, list) else [])
    if actions_error:
        return JsonResponse({"success": False, "error": actions_error}, status=400)
    if isinstance(actions, list):
        rule.actions_chain = json.dumps(actions)
    elif isinstance(actions, str):
        rule.actions_chain = actions
    else:
        rule.actions_chain = ""

    rule.save()

    if old_data is None:
        # Создание нового правила
        ChangeLogService.log_related_change(
            rule.printer,
            {"web_parsing_rule": {"old": None, "new": rule.get_field_name_display(), "label": "Правило веб-парсинга"}},
            user=request.user,
            request=request,
        )
    else:
        changes = ChangeLogService.compute_changes(WebParsingRule, old_data, _rule_data(rule))
        if changes:
            for change in changes.values():
                change["label"] = f"Правило «{rule.get_field_name_display()}»: {change['label']}"
            ChangeLogService.log_related_change(rule.printer, changes, user=request.user, request=request)

    return JsonResponse({"success": True, "id": rule.id})


@login_required
@permission_required("inventory.access_inventory_app", raise_exception=True)
@permission_required("inventory.view_web_parsing", raise_exception=True)
def get_rules(request, printer_id):
    """Получение списка правил для принтера"""
    printer = get_object_or_404(Printer, pk=printer_id)
    rules = WebParsingRule.objects.filter(printer=printer).order_by("field_name")

    rules_data = [
        {
            "id": rule.id,
            "field_name": rule.field_name,
            "protocol": rule.protocol,
            "url_path": rule.url_path,
            "xpath": rule.xpath,
            "regex": rule.regex_pattern,
            "actions_chain": rule.actions_chain or "",
            "is_calculated": rule.is_calculated,
            "calculation_formula": rule.calculation_formula,
            "source_rules": rule.source_rules or "",
            "selected_rules": rule.source_rules or "",
        }
        for rule in rules
    ]

    return JsonResponse({"rules": rules_data})


@login_required
@permission_required("inventory.access_inventory_app", raise_exception=True)
@permission_required("inventory.manage_web_parsing", raise_exception=True)
@require_POST
def test_xpath(request):
    """Тестирование XPath на странице"""
    data = json.loads(request.body)
    html_content = data.get("html")
    xpath_expr = data.get("xpath")

    try:
        tree = html.fromstring(html_content)
        result = tree.xpath(xpath_expr)

        if result:
            if isinstance(result, list):
                result_text = [r.text_content().strip() if hasattr(r, "text_content") else str(r) for r in result]
                raw_value = result_text[0] if result_text else ""
            else:
                raw_value = result.text_content().strip() if hasattr(result, "text_content") else str(result)
        else:
            return JsonResponse({"success": False, "error": "XPath не вернул результатов"}, status=400)

        return JsonResponse({"success": True, "raw_result": raw_value})

    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=400)


@login_required
@permission_required("inventory.access_inventory_app", raise_exception=True)
@permission_required("inventory.manage_web_parsing", raise_exception=True)
@require_POST
def test_all_rules(request, printer_id):
    """Прогон всех сохранённых правил принтера как при реальном опросе.

    Каждый URL загружается заново (со стартовой страницы), возвращается
    пошаговая трассировка: raw/processed/итоговое значение каждого правила,
    контекст и подставленная формула расчётных полей."""
    from ..web_parser import execute_web_parsing

    printer = get_object_or_404(Printer, pk=printer_id)
    rules = list(WebParsingRule.objects.filter(printer=printer))

    if not rules:
        return JsonResponse({"success": False, "error": "У принтера нет правил парсинга"}, status=400)

    trace = []
    try:
        success, results, error_message = execute_web_parsing(printer, rules, trace=trace)
    except Exception as e:
        logger.error(f"test_all_rules failed for printer {printer_id}: {e}", exc_info=True)
        return JsonResponse({"success": False, "error": str(e), "trace": trace}, status=500)

    return JsonResponse(
        {
            "success": success,
            "results": results,
            "errors": error_message,
            "trace": trace,
        }
    )


@login_required
@permission_required("inventory.access_inventory_app", raise_exception=True)
@permission_required("inventory.manage_web_parsing", raise_exception=True)
@require_POST
def fetch_page(request):
    """Загрузка веб-страницы принтера"""
    import time

    from selenium.common.exceptions import TimeoutException
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support import expected_conditions as EC  # <-- Добавьте этот импорт
    from selenium.webdriver.support.ui import WebDriverWait

    from ..web_parser import create_selenium_driver

    data = json.loads(request.body)
    url = data.get("url")
    username = data.get("username", "")
    password = data.get("password", "")

    # Валидация URL (защита от SSRF): только аппараты из базы
    error_msg = _printer_url_error(url)
    if error_msg:
        return JsonResponse({"success": False, "error": error_msg}, status=400)

    driver = None
    try:
        driver = create_selenium_driver()

        if username:
            from urllib.parse import urlparse, urlunparse

            parsed = urlparse(url)
            url = urlunparse(
                (
                    parsed.scheme,
                    f"{username}:{password}@{parsed.netloc}",
                    parsed.path,
                    parsed.params,
                    parsed.query,
                    parsed.fragment,
                )
            )

        driver.get(url)

        WebDriverWait(driver, 15).until(lambda d: d.execute_script("return document.readyState") == "complete")

        try:
            WebDriverWait(driver, 10).until(
                lambda d: d.execute_script('return typeof jQuery === "undefined" || jQuery.active === 0')
            )
        except Exception:
            pass

        time.sleep(2)

        try:
            WebDriverWait(driver, 10).until(EC.presence_of_element_located((By.CSS_SELECTOR, "tbody tr")))
            time.sleep(1)
        except TimeoutException:
            pass

        page_source = driver.page_source
        final_url = driver.current_url

        # Сохраняем credentials в сессии для proxy_page (чтобы не передавать через GET)
        if username:
            request.session["_proxy_auth"] = {"url": final_url, "username": username, "password": password}
        else:
            request.session.pop("_proxy_auth", None)

        return JsonResponse({"success": True, "content": page_source, "url": final_url})

    except Exception as e:
        logger.error(f"Error in fetch_page: {e}", exc_info=True)
        return JsonResponse({"success": False, "error": "Ошибка загрузки страницы"}, status=400)

    finally:
        if driver:
            from ..selenium_guard import quit_driver

            quit_driver(driver)


# Страница принтера — чужой HTML. sandbox без allow-same-origin даёт ей уникальный origin: её скрипты
# работают (меню аппаратов на JS), но не видят cookie, CSRF-токен и API приложения.
_PROXY_CSP = "sandbox allow-scripts allow-forms allow-popups; default-src * 'unsafe-inline' 'unsafe-eval' data: blob:"
_PROXY_MAX_REDIRECTS = 5
_PROXY_CACHE_SECONDS = 300


def _proxy_response(content, content_type):
    response = HttpResponse(content, content_type=content_type)
    response["Content-Security-Policy"] = _PROXY_CSP
    response["X-Frame-Options"] = "SAMEORIGIN"  # в iframe — только на наших страницах
    return response


@login_required
@permission_required("inventory.access_inventory_app", raise_exception=True)
@permission_required("inventory.view_web_parsing", raise_exception=True)
def proxy_page(request):
    """Прокси для отображения страницы принтера в iframe (быстрая версия через requests)"""
    import hashlib

    import requests
    import urllib3
    from requests.adapters import HTTPAdapter
    from requests.auth import HTTPBasicAuth
    from urllib3.util.ssl_ import create_urllib3_context

    from django.core.cache import cache

    # Отключаем предупреждения SSL
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    # Адаптер для старых SSL протоколов
    class SSLAdapter(HTTPAdapter):
        def init_poolmanager(self, *args, **kwargs):
            context = create_urllib3_context()
            context.set_ciphers("DEFAULT@SECLEVEL=1")
            context.check_hostname = False
            context.verify_mode = 0
            kwargs["ssl_context"] = context
            return super().init_poolmanager(*args, **kwargs)

    url = request.GET.get("url")
    if not url:
        return HttpResponse("URL not provided", status=400, content_type="text/plain; charset=utf-8")

    # Защита от SSRF: только принтеры из базы, адрес проверяется и после каждого редиректа
    error_msg = _printer_url_error(url)
    if error_msg:
        return HttpResponse(f"Invalid URL: {error_msg}", status=400, content_type="text/plain; charset=utf-8")
    host = urlparse(url).netloc

    # Credentials читаем из сессии (сохраняются при fetch_page), не из GET-параметров
    username = ""
    password = ""
    proxy_auth = request.session.get("_proxy_auth")
    if proxy_auth and isinstance(proxy_auth, dict):
        # Проверяем что credentials относятся к тому же хосту
        stored_host = urlparse(proxy_auth.get("url", "")).netloc
        if stored_host and stored_host == host:
            username = proxy_auth.get("username", "")
            password = proxy_auth.get("password", "")

    logger.info(f"proxy_page called with URL: {url}")

    # Кеширование (5 минут); в кеше (JSON-сериализатор) — только текст HTML
    cache_key = "proxy_page_" + hashlib.md5(f"{url}_{username}".encode()).hexdigest()
    cached = cache.get(cache_key)
    if isinstance(cached, dict) and isinstance(cached.get("html"), str):
        return _proxy_response(cached["html"].encode("utf-8"), cached.get("content_type") or "text/html")

    try:
        # Создаём сессию с SSL адаптером
        session = requests.Session()
        session.mount("https://", SSLAdapter())
        session.mount("http://", SSLAdapter())

        # Аутентификация
        auth = None
        if username:
            auth = HTTPBasicAuth(username, password)

        # Загружаем страницу; редиректы — вручную и только в пределах того же аппарата
        current = url
        for _ in range(_PROXY_MAX_REDIRECTS + 1):
            resp = session.get(
                current,
                timeout=10,
                verify=False,
                auth=auth,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
                    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
                    "Accept-Encoding": "gzip, deflate",
                    "Connection": "keep-alive",
                    "Upgrade-Insecure-Requests": "1",
                    "Referer": current.rsplit("/", 1)[0] + "/" if "/" in current.split("://")[-1] else current + "/",
                },
                allow_redirects=False,
            )
            if not resp.is_redirect:
                break
            current = urljoin(current, resp.headers.get("Location", ""))
            if urlparse(current).hostname != urlparse(url).hostname or _printer_url_error(current):
                return HttpResponse(
                    "Принтер перенаправляет на другой адрес — прокси туда не ходит",
                    status=400,
                    content_type="text/plain; charset=utf-8",
                )
        else:
            return HttpResponse("Слишком много перенаправлений", status=502, content_type="text/plain; charset=utf-8")

        # Получаем контент
        content = resp.content
        content_type = resp.headers.get("Content-Type", "text/html")

        # Модифицируем HTML для работы в iframe
        if "text/html" in content_type:
            content = content.decode("utf-8", errors="ignore")

            # Удаляем meta теги X-Frame-Options из HTML принтера (если есть)
            content = re.sub(
                r'<meta\s+http-equiv=["\']?X-Frame-Options["\']?\s+content=["\']?[^"\']*["\']?\s*/?>',
                "",
                content,
                flags=re.IGNORECASE,
            )

            # Добавляем base tag для корректной загрузки ресурсов (адрес экранирован — он из запроса)
            base_url = current.rsplit("/", 1)[0] if "/" in current.split("://")[-1] else current
            base_tag = f'<base href="{html_escape(base_url)}/">'

            # Скрипт для подавления ошибок в консоли
            script_inject = "<script>window.console.error = function() {};</script>"

            if "<head>" in content:
                content = content.replace("<head>", f"<head>{base_tag}{script_inject}", 1)
            elif "<HEAD>" in content:
                content = content.replace("<HEAD>", f"<HEAD>{base_tag}{script_inject}", 1)
            else:
                content = base_tag + script_inject + content

            cache.set(cache_key, {"html": content, "content_type": content_type}, _PROXY_CACHE_SECONDS)
            content = content.encode("utf-8")

        return _proxy_response(content, content_type)

    except Exception:
        # Текст исключения содержит URL из запроса — наружу только общий ответ, детали в лог
        logger.exception("Error in proxy_page")
        return HttpResponse(
            "Не удалось загрузить страницу принтера", status=502, content_type="text/plain; charset=utf-8"
        )


@login_required
@permission_required("inventory.access_inventory_app", raise_exception=True)
@permission_required("inventory.manage_web_parsing", raise_exception=True)
@require_POST
def execute_action(request):
    """Выполнение цепочки действий и получение HTML"""
    import time

    from selenium.common.exceptions import TimeoutException
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait

    from ..web_parser import apply_regex_processing, create_selenium_driver

    data = json.loads(request.body)
    url = data.get("url")
    actions = data.get("actions", [])
    username = data.get("username", "")
    password = data.get("password", "")

    # Валидация URL (защита от SSRF): только аппараты из базы
    error_msg = _printer_url_error(url)
    if error_msg:
        return JsonResponse({"success": False, "error": error_msg}, status=400)

    driver = None
    try:
        driver = create_selenium_driver()

        if username:
            from urllib.parse import urlparse, urlunparse

            parsed = urlparse(url)
            url = urlunparse(
                (
                    parsed.scheme,
                    f"{username}:{password}@{parsed.netloc}",
                    parsed.path,
                    parsed.params,
                    parsed.query,
                    parsed.fragment,
                )
            )

        driver.get(url)

        WebDriverWait(driver, 15).until(lambda d: d.execute_script("return document.readyState") == "complete")

        try:
            WebDriverWait(driver, 10).until(
                lambda d: d.execute_script('return typeof jQuery === "undefined" || jQuery.active === 0')
            )
        except Exception:
            pass

        time.sleep(2)

        try:
            WebDriverWait(driver, 10).until(EC.presence_of_element_located((By.CSS_SELECTOR, "tbody tr")))
            time.sleep(1)
        except TimeoutException:
            pass

        action_log = []
        parsed_results = {}

        from ..web_parser import get_selector_type

        for action in actions:
            action_type = action.get("type")
            selector = action.get("selector")
            value = action.get("value", "")
            wait = action.get("wait", 1)

            # Экранируем пользовательские значения для защиты от XSS (v-html на фронте)
            safe_selector = html_escape(str(selector)) if selector else ""
            safe_value = html_escape(str(value)) if value else ""

            try:
                if action_type == "click":
                    selector_type = get_selector_type(selector)
                    element = WebDriverWait(driver, 15).until(EC.element_to_be_clickable((selector_type, selector)))
                    element.click()
                    action_log.append(f"✓ Click: {safe_selector}")
                    time.sleep(wait)
                    time.sleep(1)

                    try:
                        WebDriverWait(driver, 5).until(
                            lambda d: d.execute_script('return typeof jQuery === "undefined" || jQuery.active === 0')
                        )
                    except Exception:
                        pass

                elif action_type == "send_keys":
                    selector_type = get_selector_type(selector)
                    element = WebDriverWait(driver, 15).until(EC.presence_of_element_located((selector_type, selector)))
                    element.clear()
                    element.send_keys(value)
                    action_log.append(f"✓ Input: {safe_selector} = {safe_value}")
                    time.sleep(wait)

                elif action_type == "wait":
                    time.sleep(wait)
                    action_log.append(f"✓ Wait: {wait}s")

                elif action_type == "parse":
                    xpath_expr = action.get("xpath")
                    regex_pattern = action.get("regex", "")
                    var_name = action.get("var_name", "parsed_value")
                    safe_xpath = html_escape(str(xpath_expr)) if xpath_expr else ""
                    safe_var = html_escape(str(var_name)) if var_name else ""

                    time.sleep(1)

                    tree = html.fromstring(driver.page_source)
                    result = tree.xpath(xpath_expr)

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

                        processed_value = apply_regex_processing(raw_value, regex_pattern, "")
                        parsed_results[var_name] = processed_value
                        safe_processed = html_escape(str(processed_value))
                        action_log.append(f"✓ Parse: {safe_xpath} = {safe_processed} (as {safe_var})")
                    else:
                        action_log.append(f"✗ Parse: {safe_xpath} - не найдено")
                        parsed_results[var_name] = ""

            except Exception as e:
                safe_error = html_escape(str(e))
                action_log.append(f"✗ Error on {html_escape(str(action_type))}: {safe_error}")
                return JsonResponse({"success": False, "error": str(e), "action_log": action_log}, status=400)

        page_source = driver.page_source
        final_url = driver.current_url

        return JsonResponse(
            {
                "success": True,
                "html": page_source,
                "url": final_url,
                "action_log": action_log,
                "parsed_results": parsed_results,
            }
        )

    except Exception as e:
        import traceback

        logger.error(f"Error in execute_action: {traceback.format_exc()}")
        return JsonResponse({"success": False, "error": str(e)}, status=400)

    finally:
        if driver:
            from ..selenium_guard import quit_driver

            quit_driver(driver)


@login_required
@permission_required("inventory.view_printer", raise_exception=True)
def export_printer_xml(request, printer_id):
    """Экспорт данных принтера в XML формат для GLPI"""
    from ..web_parser import export_to_xml

    printer = get_object_or_404(Printer, pk=printer_id)

    results = {
        "serial_number": printer.serial_number,
        "mac_address": printer.mac_address,
        "counter": getattr(printer, "counter", 0),
        "counter_a4_bw": getattr(printer, "counter_a4_bw", 0),
        "counter_a3_bw": getattr(printer, "counter_a3_bw", 0),
        "counter_a4_color": getattr(printer, "counter_a4_color", 0),
        "counter_a3_color": getattr(printer, "counter_a3_color", 0),
    }

    xml_content = export_to_xml(printer, results)

    response = HttpResponse(xml_content, content_type="application/xml")
    response["Content-Disposition"] = f'attachment; filename="{printer.serial_number}_export.xml"'

    return response


@login_required
@permission_required("inventory.manage_web_parsing", raise_exception=True)
@require_POST
def save_template(request):
    """Сохранение правил как шаблона"""
    data = json.loads(request.body)

    printer_id = data.get("printer_id")
    template_name = data.get("template_name")
    description = data.get("description", "")
    is_public = data.get("is_public", False)

    printer = get_object_or_404(Printer, pk=printer_id)

    if not printer.device_model:
        return JsonResponse({"success": False, "error": "У принтера не указана модель оборудования"}, status=400)

    # Получаем все правила принтера
    rules = WebParsingRule.objects.filter(printer=printer)

    if not rules.exists():
        return JsonResponse({"success": False, "error": "Нет правил для сохранения"}, status=400)

    # Формируем конфигурацию
    rules_config = []
    for rule in rules:
        rule_data = {
            "protocol": rule.protocol,
            "url_path": rule.url_path,
            "field_name": rule.field_name,
            "xpath": rule.xpath,
            "regex_pattern": rule.regex_pattern,
            "regex_replacement": rule.regex_replacement,
            "is_calculated": rule.is_calculated,
            "actions_chain": rule.actions_chain,
        }

        if rule.is_calculated:
            # ids нужны, чтобы при применении шаблона переписать rule_<id> в формуле
            rule_data["source_rules_fields"] = []
            rule_data["source_rules_ids"] = []
            if rule.source_rules:
                source_ids = json.loads(rule.source_rules)
                for sid in source_ids:
                    src_rule = rules.filter(id=sid).first()
                    if src_rule:
                        rule_data["source_rules_fields"].append(src_rule.field_name)
                        rule_data["source_rules_ids"].append(sid)

            rule_data["calculation_formula"] = rule.calculation_formula

        rules_config.append(rule_data)

    # Создаем шаблон
    from ..models import WebParsingTemplate

    template = WebParsingTemplate.objects.create(
        name=template_name,
        device_model=printer.device_model,
        description=description,
        rules_config=rules_config,
        created_by=request.user,
        is_public=is_public and request.user.has_perm("inventory.can_create_public_templates"),
    )

    return JsonResponse({"success": True, "template_id": template.id, "message": f'Шаблон "{template_name}" сохранен'})


@login_required
@permission_required("inventory.manage_web_parsing", raise_exception=True)
def get_templates(request):
    """Получение доступных шаблонов"""
    from ..models import WebParsingTemplate

    device_model_id = request.GET.get("device_model_id")

    if not device_model_id:
        return JsonResponse({"templates": []})

    # Публичные шаблоны + шаблоны текущего пользователя
    templates = (
        WebParsingTemplate.objects.filter(device_model_id=device_model_id)
        .filter(models.Q(is_public=True) | models.Q(created_by=request.user))
        .values("id", "name", "description", "created_at", "created_by__username", "usage_count", "is_public")
    )

    return JsonResponse({"templates": list(templates)})


@login_required
@permission_required("inventory.manage_web_parsing", raise_exception=True)
def get_all_templates(request):
    """Получение всех доступных шаблонов"""
    from ..models import WebParsingTemplate

    templates = WebParsingTemplate.objects.all().order_by("name").values("id", "name", "description")

    return JsonResponse({"templates": list(templates)})


@login_required
@permission_required("inventory.manage_web_parsing", raise_exception=True)
@require_POST
def apply_template(request):
    """Применение шаблона к принтеру"""
    from ..models import WebParsingTemplate

    data = json.loads(request.body)
    printer_id = data.get("printer_id")
    template_id = data.get("template_id")
    overwrite = data.get("overwrite", False)

    printer = get_object_or_404(Printer, pk=printer_id)
    template = get_object_or_404(WebParsingTemplate, pk=template_id)

    # Проверяем совместимость
    if printer.device_model_id != template.device_model_id:
        return JsonResponse(
            {
                "success": False,
                "error": f"Шаблон для модели {template.device_model}, а принтер - {printer.device_model}",
            },
            status=400,
        )

    # Удаляем старые правила если нужно
    deleted_count = 0
    if overwrite:
        deleted_count, _ = WebParsingRule.objects.filter(printer=printer).delete()

    # Применяем правила из шаблона
    rules_config = template.rules_config
    created_rules = {}  # field_name -> rule_id для вычисляемых полей

    # Сначала создаем обычные правила
    for rule_data in rules_config:
        if rule_data.get("is_calculated"):
            continue

        rule = WebParsingRule.objects.create(
            printer=printer,
            protocol=rule_data["protocol"],
            url_path=rule_data["url_path"],
            field_name=rule_data["field_name"],
            xpath=rule_data.get("xpath", ""),
            regex_pattern=rule_data.get("regex_pattern", ""),
            regex_replacement=rule_data.get("regex_replacement", ""),
            actions_chain=rule_data.get("actions_chain", ""),
            is_calculated=False,
        )

        created_rules[rule_data["field_name"]] = rule.id

    # Потом создаем вычисляемые правила
    for rule_data in rules_config:
        if not rule_data.get("is_calculated"):
            continue

        # Преобразуем field_name в ID
        source_fields = rule_data.get("source_rules_fields", [])
        source_ids = [created_rules[field] for field in source_fields if field in created_rules]

        # Формула ссылается на id правил исходного принтера (rule_116 + rule_117) —
        # переписываем их на id только что созданных правил, иначе подстановка не сработает
        formula = rule_data.get("calculation_formula", "")
        old_ids = rule_data.get("source_rules_ids", [])
        if formula and old_ids:
            id_map = {
                str(old): str(created_rules[field])
                for old, field in zip(old_ids, source_fields)
                if field in created_rules
            }
            formula = re.sub(r"\brule_(\d+)\b", lambda m: f"rule_{id_map.get(m.group(1), m.group(1))}", formula)

        WebParsingRule.objects.create(
            printer=printer,
            protocol=rule_data["protocol"],
            url_path=rule_data["url_path"],
            field_name=rule_data["field_name"],
            is_calculated=True,
            source_rules=json.dumps(source_ids),
            calculation_formula=formula,
        )

    # Увеличиваем счетчик использования
    template.usage_count += 1
    template.save(update_fields=["usage_count"])

    ChangeLogService.log_related_change(
        printer,
        {
            "web_parsing_template": {
                "old": f"удалено прежних правил: {deleted_count}" if overwrite else None,
                "new": f"«{template.name}» ({len(rules_config)} правил)",
                "label": "Применён шаблон парсинга",
            }
        },
        user=request.user,
        request=request,
    )

    return JsonResponse(
        {"success": True, "message": f'Применено {len(rules_config)} правил из шаблона "{template.name}"'}
    )


@login_required
@permission_required("inventory.manage_web_parsing", raise_exception=True)
@require_http_methods(["DELETE"])
def delete_template(request, template_id):
    """Удаление шаблона"""
    from ..models import WebParsingTemplate

    template = get_object_or_404(WebParsingTemplate, pk=template_id)

    # Проверяем права
    if not template.created_by == request.user and not request.user.is_superuser:
        return JsonResponse({"success": False, "error": "Вы можете удалять только свои шаблоны"}, status=403)

    template.delete()

    return JsonResponse({"success": True, "message": "Шаблон удален"})


@login_required
@permission_required("inventory.access_inventory_app", raise_exception=True)
@permission_required("inventory.manage_web_parsing", raise_exception=True)
@require_POST
def web_parser_live(request):
    """
    Запись правил кликами по скриншоту (живая сессия Selenium, как в конструкторе сценария перезагрузки).
    op: start | act | alert | nav | stop. В режиме act/mode=value возвращается pick — текст и XPath
    значения; правило из него (шаги до страницы + XPath) сохраняет фронтенд через save-rule.
    """
    from .. import services_reboot_live as live
    from ..web_parser import short_error

    try:
        data = json.loads(request.body or "{}")
    except ValueError:
        data = {}
    op = data.get("op")
    try:
        if op == "start":
            printer = get_object_or_404(Printer, pk=data.get("printer_id"))
            path = data.get("url_path") or "/"
            if not path.startswith("/"):
                raise ValueError("путь должен начинаться с /")
            # учётка со страницы, иначе — сохранённая у принтера (её же подставит опрос)
            username = data.get("username") or printer.web_username or ""
            password = data.get("password") or (printer.web_password or "" if username == printer.web_username else "")
            sess = live.start(
                request.user.id,
                printer,
                {"protocol": data.get("protocol") or "http", "start_path": path},
                username,
                password,
                "parser",
            )
            return JsonResponse({"ok": True, "sid": sess.id, "username": username, **live.snapshot(sess)})
        if op == "stop":
            live.stop(data.get("sid") or "", request.user.id)
            return JsonResponse({"ok": True})
        sess = live.get(data.get("sid") or "", request.user.id)
        if sess is None:
            return JsonResponse({"error": "сессия записи закрыта (10 минут без действий) — начните заново"}, status=410)
        if op == "act":
            res = live.act(
                sess,
                data.get("mode") or "click",
                float(data["x"]),
                float(data["y"]),
                data.get("text") or "",
                force=bool(data.get("force")),
            )
        elif op == "alert":
            res = live.answer_alert(sess, bool(data.get("accept")))
        elif op == "nav":
            res = live.navigate(sess, data.get("action") or "", data.get("url_path") or "/")
        else:
            return JsonResponse({"error": f"неизвестная операция {op}"}, status=400)
        return JsonResponse(res)
    except (ValueError, KeyError) as e:
        return JsonResponse({"error": str(e)}, status=400)
    except Http404:
        return JsonResponse({"error": "принтер не найден"}, status=404)
    except Exception as e:
        return JsonResponse({"error": short_error(e)}, status=502)
