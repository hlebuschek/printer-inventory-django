# Security review, декабрь 2026

Проверка всего проекта после аудита июня 2026 (docs/SECURITY_AUDIT.md). Только чтение кода + локальные
проверки (Django test client, WebsocketCommunicator, вызовы валидаторов, pip-audit, npm audit). Принтеры и
прод не трогались. Обход 541 маршрута: анонимно открыты только login, health, USB register, reauth-complete
и /api/schema/; пользователь без прав везде получает 403/302.

Уровни: H - высокий, M - средний, L - низкий.

## 0. Статус исправлений

Исправлено в коде (тесты: inventory/tests/test_security_review.py, monthly_report/tests_security.py):
H1, H2, H3, H4, H5, M2, M3, M4, M5, M6, L2, L4, L7, L11, L12 (0.0.0.0/loopback принтера не пропускает
проверка URL), XSS в toast на страницах входа (L из области 3).
Механизм: inventory/web_parser.py — validate_printer_url (резолв хоста, запрет loopback/unspecified/
link-local/reserved/metadata, без «@» и «\»), printer_base_url + join_printer_url (путь страницы не может
сменить хост) во всех местах, где Selenium открывает страницу аппарата; fetch_page/execute_action/proxy_page
ходят только на IP принтеров из базы; proxy_page — без авто-редиректов, CSP sandbox, X-Frame-Options SAMEORIGIN.

H6 (зависимости): requirements.txt обновлён, pip-audit — 0 уязвимостей; офлайн-набор pip_packages_2026-12-13.zip.

M1: перебор пароля ограничен — access/login_throttle.py (5 неудач на логин / 20 на IP за 15 мин, все формы
локального входа и админка; настройки LOGIN_FAILURE_LIMIT, LOGIN_IP_FAILURE_LIMIT, LOGIN_LOCKOUT_SECONDS).
Сам локальный вход на проде по-прежнему открыт (мимо Keycloak/MFA).

Осталось: H7, M8, M9 (deploy/Docker — вместе с владельцем прода), M7 (USB-агент), L1, L3, L5, L6, L8-L10, L13, L14.
Новая настройка: TRUSTED_PROXY_IPS (по умолчанию 127.0.0.1,::1) — в Docker задать адрес контейнера nginx.

## 1. Высокий приоритет

H1. Reflected XSS на /inventory/ по ссылке.
    inventory/views/printer_list_vue_view.py:35-41 + inventory/templates/inventory/index.html:12
    data-initial-data='{{ initial_data_json|safe }}': json.dumps не экранирует одинарную кавычку,
    ?q_ip=x' onfocus='alert(1)' autofocus ... выходит из атрибута. Жертва - любой с доступом к инвентарю.
    CSP разрешает 'unsafe-inline' -> выполнение JS. Тот же шаблон |safe в web_parser_vue.html,
    access/*.html, okdesk_dashboard.html, contractdevice_list_vue.html.
    Исправление: json_script или убрать |safe.

H2. proxy_page (/inventory/api/web-parser/proxy-page/?url=, право view_web_parsing - есть у роли "Просмотр").
    inventory/views/web_parser_views.py:296-444
    - стр. 444: HttpResponse(f"Error loading page: {e}") text/html - reflected XSS через порт в URL;
    - SSRF: allow_redirects=True, валидатор обходится (127.1, 0x7f000001, 2130706433, 0.0.0.0, [::],
      localtest.me, *.nip.io, [::ffff:169.254.169.254]); текст ошибки - сканер портов внутренней сети;
    - ответ отдаётся с нашего origin с CSP "default-src * 'unsafe-eval'" и X-Frame-Options ALLOWALL:
      сейчас контент не доходит только из-за бага cache.set(bytes) (500), после его починки - XSS.
    Исправление: прокси только на printer.ip_address по printer_id+path, без редиректов, sandbox CSP,
    ошибки без текста исключения; право manage_web_parsing.

H3. Валидатор URL принтера обходится (TODO #2 не закрыт + новые обходы).
    inventory/web_parser.py:25-57 validate_printer_url. Нужен разбор через ipaddress после getaddrinfo,
    запрет loopback/unspecified/link-local/reserved/ipv4-mapped, проверка хоста на каждом переходе.

H4. Selenium уходит с принтера на чужой хост через path/protocol/start_path.
    inventory/views/reboot_views.py:418-470 (preview выполняет шаги ДО validate_scenario),
    inventory/services_reboot.py:698,895-903, services_reboot_live.py:413-420 (nav/restart),
    web_parser_views.py:899-916 (live nav), web_parser.py:682 (шаг open в правилах).
    path='@0x7f000001:8000/admin/' -> 'http://<IP принтера>@0x7f000001:8000/...' = loopback;
    скриншот и HTML возвращаются пользователю. protocol из запроса не проверяется.
    Права: manage_printer_reboot / manage_web_parsing.
    Исправление: protocol in (http, https), path = fullmatch(r'/[^@\\]*'), validate до прогона,
    после каждого перехода urlparse(current_url).hostname == printer.ip_address.

H5. WebSocket: нет проверки Origin (cross-site WebSocket hijacking).
    printer_inventory/asgi.py:15 (нет AllowedHostsOriginValidator), на проде SESSION_COOKIE_SAMESITE=None.
    Внешний сайт, открытый залогиненным пользователем, читает поток /ws/inventory/ и /ws/monthly-report/
    (IP, серийники, счётчики, ФИО редакторов). Consumers проверяют только is_anonymous - не права
    и не is_active.

H6. Django 6.0.7 устарел на 4 патча (SQLi в range/in с алиасами, cache poisoning, утечки в admin) -> 6.0.11.
    Там же: DRF 3.17.1 -> 3.18.2 (DoS без входа), Twisted 26.4.0 -> >=26.10 (request smuggling),
    autobahn 23.6.2 -> >=26.7.1 (WS decompression bomb до проверки прав), lxml 5.1.0 -> >=6.1.
    npm audit: 0 уязвимостей.

H7. deploy.sh:121 chown -R www-data на весь /var/www/printer-inventory, включая .venv и код,
    а следующий deploy.sh от root запускает .venv/bin/python и npm из этого каталога:
    любое RCE в daphne/celery становится root на следующем деплое.
    Исправление: код и .venv root:root, www-data пишет только media/, logs/, inventory_output/;
    .env root:www-data 640.

## 2. Средний приоритет

M1. Локальный вход по паролю открыт на проде (/accounts/django-login/, /login/, /admin/login/),
    без rate limit/lockout, мимо Keycloak/MFA и whitelist. В копии БД 5 superuser с паролями.
    -> флаг отключения в settings или доступ только с IP админов + django-axes.
M2. Path traversal при сохранении XML (регресс #7): inventory/views/printer_views.py:378
    f"{printer.serial_number}.xml" без санитизации (в services.py она есть).
M3. Mass assignment: WebParsingRule.field_name не проверяется по FIELD_CHOICES (web_parser_views.py:80),
    poll_printer делает setattr(printer, field_name, значение со страницы) (printer_views.py:342):
    можно переписать ip_address, organization_id, is_active.
M4. Закрытый месяц: monthly_report/views.py:2146 reset_manual_flags не проверяет MonthControl.is_editable
    (переписывает *_end в закрытом месяце); api_reset_manual_flag (стр. ~979) пропускает при отсутствии
    MonthControl.
M5. DOM XSS из комментариев Okdesk: frontend/src/components/okdesk/OkdeskIssueDetailModal.vue:408,
    OkdeskTodayTab.vue:237 - temp.innerHTML с сырым HTML (img onerror срабатывает). Пишут внешние контакты.
M6. Formula injection в Excel-выгрузках (netscan, okdesk dashboard, export_views, monthly, supplies):
    строки с SNMP/Okdesk, начинающиеся с = + - @, становятся формулами.
M7. USB API: один мастер-ключ на всех агентах; повторная регистрация с чужим agent_id перевыпускает токен
    (отзывает легитимный агент); любой агент шлёт счётчики для любого серийника; нет throttle на register.
M8. deploy.sh: бэкапы .env и pg_dump в /var/www/backups с umask 022 (читаемы всем) -> umask 077, chmod 700.
M9. Docker: .dockerignore исключает только .env - .env.docker (SECRET_KEY, пароли, токены) попадает в образ;
    нет USER (всё от root); glpi-agent latest без sha256; Keycloak dev admin/admin123 на 0.0.0.0:8080
    в docker-compose.

## 3. Низкий приоритет

L1. Отзыв доступа: удалённый из whitelist/деактивированный пользователь сохраняет OIDC-сессию и WS
    (WhitelistCheckMiddleware не включён в MIDDLEWARE, heartbeat продлевает токен).
L2. IP в журналах аудита из X-Forwarded-For[0] без проверки прокси: access/services/change_log_service.py:54,
    monthly_report/services/audit_service.py:37,113 (регресс #9).
L3. OIDC_DEFAULT_GROUPS=['Наблюдатель'] даёт новым пользователям run_inventory, правку счётчиков,
    создание заявок Okdesk; группы нет в bootstrap_roles.
L4. /api/schema/ доступна анонимно.
L5. Printer.web_password хранится и показывается в админке открытым текстом; пароль прокси лежит
    в сессии открытым текстом.
L6. Кэши sessions и inventory на pickle (default уже JSON); Redis без пароля.
L7. WebParserPage.vue:1222 v-html с сырым str(e) от Selenium (регресс #6).
L8. Токен Okdesk может попасть в лог без redact: integrations/okdesk_enrichment.py:350,
    services_okdesk_send.py (ловится не весь RequestException).
L9. str(e) с внутренними деталями в JSON-ответах (monthly_report/views.py, integrations/views.py).
L10. Нет лимитов размера при разборе xlsx (загрузка отчёта, вложения Okdesk).
L11. re.match с '$' в _validate_ip/_validate_community пропускает '\n' (на Linux безвредно) -> fullmatch.
L12. Printer.ip_address допускает 127.0.0.1/0.0.0.0 -> правила/PJL бьют в сам сервер.
L13. backup_anonymized.sh: lock в /tmp с усечением (exec 9>); GitHub Actions без permissions: и без SHA-пинов;
     deploy.sh rsync тащит .env.docker, *.zip, *.xlsx.
L14. Транзитивные зависимости: urllib3, certifi, PyJWT, sqlparse, msgpack, cryptography, tornado (flower).

## 4. Статус прошлого аудита

Исправлено и держится: #1 (command injection, shell=False), #3/#10 (логирование токенов/claims),
#11 (CSP без unsafe-eval глобально), #14 (SECRET_KEY), #15 (токены Okdesk в админке), #16, #17.
Частично / регресс: #2 и TODO #2 (SSRF - H2-H4), #4 (WS - H5), #6 (L7), #7 (M2), #8 (L6), #9 (L2),
#12 (M3), #13 (M4). TODO #1 (XFF ips[-1]) фактически мёртвый код, TODO #5 (reauth_complete) безопасен.

Хорошо: SQL параметризован, pickle/yaml/exec нет, Celery только json, XXE закрыт (expat),
секреты Okdesk/PrinterWebCredential шифруются Fernet, USB-токены хэшируются, в истории git секретов нет,
csrf_exempt только на USB-эндпоинтах, open redirect закрыт.
