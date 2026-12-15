"""
Обезличивание копии БД (manage.py anonymized_backup).

Каждое текстовое / JSON / IP / email / файловое поле всех моделей должно быть явно описано в SPEC:
правилом замены или "keep". Поле без описания — ошибка (check_coverage): новое конфиденциальное поле
не утечёт молча, команда и тест упадут.

Замены согласованные: одно исходное значение везде получает одну и ту же замену (anon.m в SQL),
поэтому связи по строкам не рвутся — MonthlyReport.organization == Organization.name, серийник
в договоре == в опросе == в ежемесячном отчёте == в GLPI, IP в одной /16 остаются в одной /16.

Всё выполняется SQL-ем во ВРЕМЕННОЙ базе; боевая только читается pg_dump.
"""

import re
from typing import Dict, List, Optional, Tuple

# ──────────────────────────────────────────────────────────────────────────────
# ПРАВИЛА
#   keep            — не трогать (справочники, настройки, счётчики)
#   wipe            — затереть ('' / NULL)
#   json_wipe       — затереть JSON ({} или [])
#   scrub / json_scrub — технический текст: IP, MAC, email, известные серийники, организации, города,
#                   адреса и ФИО внутри текста заменяются
#   known           — в тексте заменяются только известные организации, города, адреса и ФИО
#   ip / cidr / mac — согласованная замена адресов
#   map:<вид>       — согласованная замена по справочнику вида (org, city, address, serial, user ...)
#   sql:<выражение> — своё SQL-выражение (видит старые значения строки)
# TRUNCATE — таблицы, которые очищаются целиком (сессии, токены, пароли).
# ──────────────────────────────────────────────────────────────────────────────

TRUNCATE = ["django_session", "access_userokdesktoken", "inventory_printerwebcredential"]

_NONEMPTY = "CASE WHEN {c} IS NULL OR {c} = '' THEN {c} ELSE {v} END"


def _nonempty(col: str, value: str) -> str:
    return "sql:" + _NONEMPTY.format(c=col, v=value)


STRIP_VALUES = "sql:anon.strip_values({c})"
STRIP_VALUES_JSON = "sql:anon.strip_values({c}::text)::jsonb"

SPEC: Dict[str, Dict[str, str]] = {
    # ── django / auth ──
    "django_admin_log": {"object_id": "keep", "object_repr": "wipe", "change_message": "wipe"},
    "auth_permission": {"name": "keep", "codename": "keep"},
    "auth_group": {"name": "keep"},
    "django_content_type": {"app_label": "keep", "model": "keep"},
    "django_session": {"session_key": "wipe", "session_data": "wipe"},  # TRUNCATE
    "auth_user": {
        "password": "sql:'!'",  # непригодный пароль Django — войти можно только после set_password
        "username": "map:user",
        "first_name": _nonempty("first_name", "'Пользователь'"),
        "last_name": _nonempty("last_name", "lpad(id::text, 4, '0')"),
        "email": _nonempty("email", "anon.m('user', username) || '@example.invalid'"),
    },
    # ── inventory ──
    "inventory_organization": {"name": "map:org", "code": "map:orgcode"},
    "inventory_printer": {
        "ip_address": "ip",
        "serial_number": "map:serial",
        "model": "keep",
        "snmp_community": _nonempty("snmp_community", "'public'"),
        "mac_address": "mac",
        "usb_identifier": _nonempty("usb_identifier", "'USB\\ANON\\' || id"),
        "web_username": "wipe",
        "web_password": "wipe",
        "http_note": "wipe",
    },
    "inventory_inventorytask": {"error_message": "scrub", "agent_id": "map:agent", "note": "scrub"},
    "inventory_pagecounter": {
        c: "keep"
        for c in (
            "drum_black",
            "drum_cyan",
            "drum_magenta",
            "drum_yellow",
            "toner_black",
            "toner_cyan",
            "toner_magenta",
            "toner_yellow",
        )
    },
    "inventory_webparsingrule": {
        "url_path": "keep",
        "xpath": "keep",
        "regex_pattern": "keep",
        "regex_replacement": "keep",
        "source_rules": "keep",
        "calculation_formula": "keep",
        "actions_chain": STRIP_VALUES,  # send_keys могут содержать логин/пароль открытым текстом
    },
    "inventory_webparsingtemplate": {"name": "keep", "description": "wipe", "rules_config": STRIP_VALUES_JSON},
    "inventory_printerchangelog": {"old_values": "json_scrub", "new_values": "json_scrub", "comment": "scrub"},
    "inventory_usbagent": {
        "agent_id": "map:agent",
        "token_hash": "sql:md5(random()::text || id::text)",
        "hostname": "map:host",
        "agent_version": "keep",
    },
    "inventory_scannetwork": {
        "name": "map:netname",
        "cidr": "cidr",
        "snmp_community": _nonempty("snmp_community", "'public'"),
        "comment": "wipe",
        "glpi_check_error": "scrub",
        "glpi_push_error": "scrub",
    },
    "inventory_networkscanrun": {"stats": "json_scrub", "error": "scrub"},
    "inventory_discovereddevice": {
        "identity": "sql:anon.identity(identity)",
        "ip_address": "ip",
        "serial_number": "map:serial",
        "mac_address": "mac",
        "manufacturer": "keep",
        "model": "keep",
        "device_type": "keep",
        "snmp_name": "wipe",
        "message": "scrub",
        "glpi_message": "scrub",
        "glpi_name": "wipe",
        "glpi_entity": "wipe",
        "glpi_ip": "ip",
        "glpi_push_message": "scrub",
        "glpi_push_problem": "scrub",
    },
    "inventory_rebootscenario": {
        "start_path": "keep",
        "actions": STRIP_VALUES_JSON,
        "identify_actions": STRIP_VALUES_JSON,
        "default_username": "wipe",
        "default_password_enc": "wipe",
        "comment": "wipe",
    },
    "inventory_printerwebcredential": {"username": "wipe", "password_enc": "wipe"},  # TRUNCATE
    "inventory_hungprinter": {"message": "scrub", "last_error": "scrub", "http_note": "wipe"},
    "inventory_printerrebootlog": {"message": "scrub", "steps_log": "json_scrub"},
    # ── contracts ──
    "contracts_city": {"name": "map:city"},
    "contracts_manufacturer": {"name": "keep"},
    "contracts_devicemodel": {"name": "keep"},
    "contracts_cartridge": {"name": "keep", "part_number": "keep", "capacity": "keep", "comment": "keep"},
    "contracts_devicemodelcartridge": {"comment": "keep"},
    "contracts_contractstatus": {"name": "keep", "color": "keep"},
    "contracts_serviceprovider": {
        "name": "keep",
        "code": "keep",
        "support_email": _nonempty("support_email", "'support-' || id || '@example.invalid'"),
    },
    "contracts_contractdevice": {
        "address": "map:address",
        "room_number": "map:room",  # бывает «ТЭЦ-6, ЦУ, здание гаража», «ст. Тагот, ОТК»
        "serial_number": "map:serial",
        "comment": "wipe",
        "glpi_location": "map:address",
    },
    "contracts_acceptancedocument": {
        "file": _nonempty(
            "file", "'acceptance/document_' || id || coalesce(substring(file from '\\.[A-Za-z0-9]{1,5}$'), '')"
        ),
        "original_name": _nonempty(
            "original_name", "'document_' || id || coalesce(substring(original_name from '\\.[A-Za-z0-9]{1,5}$'), '')"
        ),
    },
    "contracts_importsession": {"name": "wipe", "stats": "json_scrub"},
    "contracts_importfile": {
        "original_name": _nonempty("original_name", "'import_' || id || '.xlsx'"),
        "sheet_name": "keep",
    },
    "contracts_importrow": {
        "raw": "json_wipe",
        "sn_lower": "sql:anon.sn_lower(sn_lower)",
        "resolved": "json_wipe",
        "errors": "json_scrub",
        "warnings": "json_scrub",
        "apply_error": "scrub",
    },
    "contracts_autopollcandidate": {
        "serial_number": "map:serial",
        "glpi_name": "wipe",
        "glpi_ip": "ip",
        "verify_message": "scrub",
        "error": "scrub",
    },
    # ── access ──
    "access_entitychangelog": {"changes": "json_wipe", "object_repr": "wipe", "ip_address": "ip", "user_agent": "wipe"},
    "access_alloweduser": {
        "username": "map:user",
        "email": _nonempty("email", "anon.m('user', username) || '@example.invalid'"),
        "full_name": _nonempty("full_name", "'Пользователь ' || anon.m('user', username)"),
        "added_by": "map:user",
        "notes": "wipe",
    },
    "access_userprofile": {"phone": "wipe"},
    "access_userokdesktoken": {"encrypted_token": "wipe"},  # TRUNCATE
    # ── monthly_report ──
    "monthly_report_monthlyreport": {
        "organization": "map:org",  # CharField, совпадает с Organization.name — та же замена
        "branch": "map:branch",
        "city": "map:city",
        "address": "map:address",
        "glpi_location": "map:address",
        "equipment_model": "known",  # бывает «ЦТЭ Усть-Илимск» вместо модели
        "serial_number": "map:serial",
        "inventory_number": "map:invnum",
        "device_ip": "ip",
    },
    "monthly_report_counterchangelog": {"ip_address": "ip", "user_agent": "wipe", "comment": "wipe"},
    "monthly_report_bulkchangelog": {
        "fields_changed": "keep",
        "operation_params": "sql:anon.scrub(anon.strip_key({c}::text, 'filename'))::jsonb",  # имя файла от пользователя
        "error_message": "wipe",  # «unknown_organizations: ['ООО …']» — организации из Excel, которых нет в базе
        "ip_address": "ip",
    },
    "monthly_report_printermodelspec": {"model_name": "known"},  # та же замена, что у equipment_model
    "monthly_report_serialeditoverride": {"serial_number": "map:serial", "reason": "wipe"},
    # ── integrations ──
    "integrations_glpisync": {
        "searched_serial": "map:serial",
        "glpi_ids": "keep",
        "glpi_data": "json_wipe",
        "glpi_state_name": "keep",
        "error_message": "scrub",
    },
    "integrations_integrationlog": {"message": "scrub", "details": "json_wipe"},
    "integrations_glpicrosscheck": {
        "serial_number": "map:serial",
        "ip_address": "ip",
        "organization_name": "map:org",
        "glpi_name": "wipe",
        "glpi_state_name": "keep",
        "batch_id": "keep",
    },
    "integrations_okdeskinstance": {
        "api_url": _nonempty("api_url", "'https://okdesk-' || id || '.example.invalid/api/v1'"),
        "encrypted_token": "wipe",
        "encrypted_staff_token": "wipe",
        "issue_custom_params": "keep",
    },
    "integrations_okdeskissue": {
        "title": _nonempty("title", "'Заявка ' || id"),
        "status_name": "keep",
        "priority_name": "keep",
        "author_name": "map:person",
        "assignee_name": "map:person",
        "company_name": "map:org",
        "serial_numbers": "sql:anon.serial_list({c})",  # только серийники: любой токен с цифрой
    },
    "integrations_okdeskcomment": {"author_name": "map:person", "content": "wipe"},
    "integrations_okdeskequipment": {
        "serial_number": "map:serial",
        "inventory_number": "map:invnum",
        "company_name": "map:org",
        "maintenance_entity_name": "map:address",
        "kind_name": "keep",
        "manufacturer_name": "keep",
        "model_name": "keep",
        "address": "map:address",
        "raw_data": "json_wipe",
    },
    # ── supplies_report ──
    "supplies_report_reportgroup": {
        "name": "map:group",
        "location_label": "map:address",
        "subject_template": "keep",
        "body_intro": "wipe",
        "body_signature": "wipe",
        "to_emails": "wipe",
        "cc_emails": "wipe",
        "from_email": "wipe",
        "auto_send_weekdays": "keep",
        "last_send_error": "scrub",
    },
    "supplies_report_reportgroupitem": {"location": "map:address", "additional_info": "wipe"},
}

# Нормализация ключа для вида: одно значение в разном регистре — одна замена
MAP_KEY = {
    "serial": "anon.up(btrim({c}))",
    "invnum": "anon.up(btrim({c}))",
    "address": "btrim({c})",
    "room": "btrim({c})",
    "person": "btrim({c})",
    "host": "anon.low(btrim({c}))",
}
# Второй проход: scrub ищет в тексте только уже известные серийники и названия
SECOND_PASS = {"scrub", "json_scrub", "known"}

# Перед вторым проходом: известные названия с ключом в нижнем регистре (считаем один раз, а не на каждый текст)
KNOWN_SQL = """
DROP TABLE IF EXISTS anon.known;
CREATE TABLE anon.known AS
  SELECT anon.low(key) AS lk, dst, key ~ '[А-Яа-яЁё]' AS cyr FROM anon.map
  WHERE kind IN ('org', 'city', 'address', 'room', 'person', 'branch') AND length(key) >= 5;
"""


# ──────────────────────────────────────────────────────────────────────────────
# ПОКРЫТИЕ
# ──────────────────────────────────────────────────────────────────────────────


def sensitive_columns() -> Dict[str, List[str]]:
    """Все столбцы, где может оказаться текст: char/text/JSON/IP/email/url/файл, кроме полей с choices."""
    from django.apps import apps
    from django.db import models

    kinds = (models.CharField, models.TextField, models.JSONField, models.GenericIPAddressField, models.FileField)
    out: Dict[str, List[str]] = {}
    for model in apps.get_models():
        meta = model._meta
        if not meta.managed or meta.proxy:
            continue
        for field in meta.concrete_fields:
            if isinstance(field, kinds) and not field.choices:
                out.setdefault(meta.db_table, []).append(field.column)
    return out


def check_coverage() -> Tuple[List[str], List[str]]:
    """(неописанные столбцы, лишние записи SPEC). Оба списка должны быть пусты."""
    actual = sensitive_columns()
    missing = [f"{t}.{c}" for t, cols in sorted(actual.items()) for c in cols if c not in SPEC.get(t, {})]
    stale = [f"{t}.{c}" for t, cols in sorted(SPEC.items()) for c in cols if c not in actual.get(t, [])]
    return missing, stale


# ──────────────────────────────────────────────────────────────────────────────
# SQL
# ──────────────────────────────────────────────────────────────────────────────

SETUP_SQL = r"""
DROP SCHEMA IF EXISTS anon CASCADE;
CREATE SCHEMA anon;
CREATE TABLE anon.map (kind text, key text, n int NOT NULL, dst text NOT NULL, PRIMARY KEY (kind, key));
CREATE TABLE anon.counter (kind text PRIMARY KEY, n int NOT NULL);
-- Тексты ошибок повторяются («XML missing for <IP> after GLPI»): считаем scrub один раз на значение
CREATE TABLE anon.scrub_cache (old text PRIMARY KEY, new text);
CREATE TABLE anon.known (lk text, dst text, cyr boolean);  -- заполняет KNOWN_SQL перед вторым проходом
-- Написания, которые нормализация склеила бы в одну замену, хотя уникальный индекс различает их
-- («aa:bb:..» и «AA:BB:..» у двух активных принтеров): им — своя замена (split_unique_conflicts)
CREATE TABLE anon.split (kind text, raw text, PRIMARY KEY (kind, raw));
-- Исходные значения уникальных столбцов (anon.up): замена не должна совпасть с ещё не заменённой строкой
CREATE TABLE anon.taken (kind text, dst text, PRIMARY KEY (kind, dst));
-- Столбцы без справочника (sql:, known): совпавшим значениям — суффикс « #n» (anon.dedup)
CREATE TABLE anon.fix (tbl text, col text, raw text, n int NOT NULL, PRIMARY KEY (tbl, col, raw));

-- lower/upper не трогают кириллицу в базе с локалью C — нормализуем регистр сами
CREATE FUNCTION anon.low(p text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT translate(lower(p), 'АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ', 'абвгдеёжзийклмнопрстуфхцчшщъыьэюя')
$$;
CREATE FUNCTION anon.up(p text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT translate(upper(p), 'абвгдеёжзийклмнопрстуфхцчшщъыьэюя', 'АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ')
$$;

CREATE FUNCTION anon.fmt(p_kind text, n int) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE p_kind
    WHEN 'org' THEN 'Организация ' || lpad(n::text, 4, '0')
    WHEN 'orgcode' THEN 'ORG' || lpad(n::text, 4, '0')
    WHEN 'branch' THEN 'Филиал ' || lpad(n::text, 3, '0')
    WHEN 'city' THEN 'Город ' || lpad(n::text, 2, '0')
    WHEN 'address' THEN 'Адрес ' || lpad(n::text, 5, '0')
    WHEN 'room' THEN 'Помещение ' || lpad(n::text, 5, '0')
    WHEN 'person' THEN 'Сотрудник ' || lpad(n::text, 4, '0')
    WHEN 'user' THEN 'user_' || lpad(n::text, 4, '0')
    WHEN 'serial' THEN 'SN' || lpad(n::text, 6, '0')
    WHEN 'invnum' THEN 'INV' || lpad(n::text, 6, '0')
    WHEN 'agent' THEN 'agent-' || lpad(n::text, 4, '0')
    WHEN 'host' THEN 'host-' || lpad(n::text, 4, '0')
    WHEN 'netname' THEN 'Сеть ' || lpad(n::text, 3, '0')
    WHEN 'group' THEN 'Группа рассылки ' || lpad(n::text, 3, '0')
    -- /16 исходной сети -> 10.0, 10.1, ... (11.x после 256 сетей): адреса внутри /16 не меняются
    WHEN 'net16' THEN (10 + (n - 1) / 256)::text || '.' || ((n - 1) % 256)::text
    WHEN 'ipother' THEN '10.254.' || (n / 256)::text || '.' || (n % 256)::text
    WHEN 'mac' THEN '02:00:' || regexp_replace(lpad(to_hex(n), 8, '0'), '(..)(..)(..)(..)', '\1:\2:\3:\4')
    ELSE p_kind || '-' || n
  END
$$;

-- Согласованная замена: то же значение -> та же замена во всех таблицах
CREATE FUNCTION anon.m(p_kind text, p_key text) RETURNS text LANGUAGE plpgsql AS $$
DECLARE r text; k int;
BEGIN
  IF p_key IS NULL OR btrim(p_key) = '' THEN RETURN p_key; END IF;
  SELECT dst INTO r FROM anon.map WHERE kind = p_kind AND key = p_key;
  IF r IS NOT NULL THEN RETURN r; END IF;
  LOOP  -- номера, чья замена совпала бы с исходным значением уникального столбца, пропускаем
    INSERT INTO anon.counter AS c VALUES (p_kind, 1) ON CONFLICT (kind) DO UPDATE SET n = c.n + 1 RETURNING c.n INTO k;
    r := anon.fmt(p_kind, k);
    EXIT WHEN NOT EXISTS (SELECT 1 FROM anon.taken WHERE kind = p_kind AND dst = anon.up(r));
  END LOOP;
  INSERT INTO anon.map VALUES (p_kind, p_key, k, r);
  RETURN r;
END $$;

CREATE FUNCTION anon.dedup(p_tbl text, p_col text, p_raw text, p_val text, p_max int) RETURNS text LANGUAGE sql STABLE AS $$
  SELECT coalesce(
    (SELECT CASE WHEN p_max IS NULL THEN p_val || ' #' || n ELSE left(p_val, p_max - length(' #' || n)) || ' #' || n END
     FROM anon.fix WHERE tbl = p_tbl AND col = p_col AND raw = p_raw),
    p_val)
$$;

-- Ключ справочника: нормализованный, а для написаний из anon.split — отдельный
CREATE FUNCTION anon.skey(p_kind text, p_raw text, p_key text) RETURNS text LANGUAGE sql STABLE AS $$
  SELECT CASE WHEN EXISTS (SELECT 1 FROM anon.split WHERE kind = p_kind AND raw = p_raw)
              THEN p_key || ' #' || p_raw ELSE p_key END
$$;

CREATE FUNCTION anon.ip(p text) RETURNS text LANGUAGE plpgsql AS $$
DECLARE parts text[];
BEGIN
  IF p IS NULL OR p = '' THEN RETURN p; END IF;
  IF p ~ '^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$' THEN
    parts := string_to_array(p, '.');
    RETURN anon.m('net16', parts[1] || '.' || parts[2]) || '.' || parts[3] || '.' || parts[4];
  END IF;
  RETURN anon.m('ipother', p);
END $$;

CREATE FUNCTION anon.cidr(p text) RETURNS text LANGUAGE sql AS $$
  SELECT CASE WHEN p IS NULL OR p = '' THEN p
              WHEN position('/' in p) > 0 THEN anon.ip(split_part(p, '/', 1)) || '/' || split_part(p, '/', 2)
              ELSE anon.ip(p) END
$$;

CREATE FUNCTION anon.mac(p text) RETURNS text LANGUAGE sql AS $$
  SELECT CASE WHEN p IS NULL OR btrim(p) = '' THEN p ELSE anon.m('mac', anon.skey('mac', p, upper(replace(btrim(p), '-', ':')))) END
$$;

CREATE FUNCTION anon.sn_lower(p text) RETURNS text LANGUAGE sql AS $$
  SELECT CASE WHEN p IS NULL OR btrim(p) = '' THEN p ELSE lower(anon.m('serial', anon.up(btrim(p)))) END
$$;

-- DiscoveredDevice.identity: sn:<serial lower> | mac:<MAC> (см. services_netscan._identity)
CREATE FUNCTION anon.identity(p text) RETURNS text LANGUAGE plpgsql AS $$
DECLARE part text; out text[] := '{}';
BEGIN
  IF p IS NULL OR p = '' THEN RETURN p; END IF;
  FOREACH part IN ARRAY string_to_array(p, '|') LOOP
    IF part LIKE 'sn:%' THEN out := out || ('sn:' || anon.sn_lower(substr(part, 4)));
    ELSIF part LIKE 'mac:%' THEN out := out || ('mac:' || coalesce(anon.mac(substr(part, 5)), ''));
    ELSE out := out || part; END IF;
  END LOOP;
  RETURN left(array_to_string(out, '|'), 150);
END $$;

-- Значение ключа JSON (и в JSON, и в JSON-в-строке) -> "": значения send_keys (логин/пароль), имена файлов
CREATE FUNCTION anon.strip_key(p text, k text) RETURNS text LANGUAGE sql AS $$
  SELECT CASE WHEN p IS NULL OR p = '' THEN p ELSE
    regexp_replace(
      regexp_replace(p, '"' || k || '"\s*:\s*"(\\.|[^"\\])*"', '"' || k || '": ""', 'g'),
      '\\"' || k || '\\"\s*:\s*\\"(\\\\.|[^"\\])*\\"', '\\"' || k || '\\": \\"\\"', 'g')
  END
$$;

CREATE FUNCTION anon.strip_values(p text) RETURNS text LANGUAGE sql AS $$
  SELECT anon.strip_key(p, 'value')
$$;

-- Поле со списком серийников (Okdesk): любой токен с цифрой — серийник, даже короткий
CREATE FUNCTION anon.serial_list(p text) RETURNS text LANGUAGE plpgsql AS $$
DECLARE ms text[]; tok text; orig text[] := '{}'; repl text[] := '{}'; i int;
BEGIN
  IF p IS NULL OR p = '' THEN RETURN p; END IF;
  FOR ms IN SELECT regexp_matches(p, '([A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9-]{2,})', 'g') LOOP
    tok := ms[1];
    IF tok ~ '\d' AND NOT tok = ANY(orig) THEN orig := orig || tok; repl := repl || anon.m('serial', anon.up(tok)); END IF;
  END LOOP;
  FOR i IN SELECT g FROM generate_subscripts(orig, 1) g ORDER BY length(orig[g]) DESC LOOP
    p := replace(p, orig[i], chr(1) || i || chr(2));
  END LOOP;
  FOR i IN 1 .. coalesce(array_length(orig, 1), 0) LOOP
    p := replace(p, chr(1) || i || chr(2), repl[i]);
  END LOOP;
  RETURN p;
END $$;

-- Известные (уже заменённые) организации, города, адреса, помещения и ФИО внутри текста, без учёта регистра.
-- Справочник anon.known строится один раз перед вторым проходом (KNOWN_SQL), когда все замены уже есть.
-- Длинные первыми: «Усть-Илимск» раньше «Илимск».
CREATE FUNCTION anon.replace_known(t text) RETURNS text LANGUAGE plpgsql AS $$
DECLARE rec record; pos int; low text; v_cyr boolean;
BEGIN
  IF t IS NULL OR t = '' THEN RETURN t; END IF;
  low := anon.low(t);
  v_cyr := t ~ '[А-Яа-яЁё]';
  FOR rec IN SELECT lk, dst FROM anon.known WHERE (v_cyr OR NOT known.cyr) AND strpos(low, lk) > 0 ORDER BY length(lk) DESC LOOP
    pos := strpos(low, rec.lk);
    WHILE pos > 0 LOOP
      t := overlay(t placing rec.dst from pos for length(rec.lk));
      low := anon.low(t);
      pos := strpos(low, rec.lk);
    END LOOP;
  END LOOP;
  RETURN t;
END $$;

CREATE FUNCTION anon.scrub(t text) RETURNS text LANGUAGE plpgsql AS $$
DECLARE r text;
BEGIN
  IF t IS NULL OR t = '' THEN RETURN t; END IF;
  SELECT new INTO r FROM anon.scrub_cache WHERE old = t;
  IF FOUND THEN RETURN r; END IF;
  r := anon.replace_known(anon.scrub_text(t));
  INSERT INTO anon.scrub_cache VALUES (t, r);
  RETURN r;
END $$;

-- Технический текст: email, IP, MAC и уже известные серийники внутри строки
CREATE FUNCTION anon.scrub_text(t text) RETURNS text LANGUAGE plpgsql AS $$
DECLARE ms text[]; tok text; d text; orig text[] := '{}'; repl text[] := '{}'; i int;
BEGIN
  IF t IS NULL OR t = '' THEN RETURN t; END IF;
  t := regexp_replace(t, '[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+', 'user@example.invalid', 'g');
  FOR ms IN SELECT regexp_matches(t, '(?:^|[^0-9.])(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})(?![0-9])', 'g') LOOP
    tok := ms[1];
    IF NOT tok = ANY(orig) THEN orig := orig || tok; repl := repl || anon.ip(tok); END IF;
  END LOOP;
  FOR ms IN SELECT regexp_matches(t, '([0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5})', 'g') LOOP
    tok := ms[1];
    IF NOT tok = ANY(orig) THEN orig := orig || tok; repl := repl || anon.mac(tok); END IF;
  END LOOP;
  -- внутренние имена хостов и домен: psa-glpi01-i01.ie.corp -> host-0001.example.invalid
  FOR ms IN SELECT regexp_matches(
      t, '([A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9-]+)*\.(?:corp|local|lan|internal|intra|ru|su|com|net|org))(?![A-Za-z0-9.-])',
      'gi') LOOP
    tok := ms[1];
    IF NOT tok = ANY(orig) THEN orig := orig || tok; repl := repl || (anon.m('host', anon.low(tok)) || '.example.invalid'); END IF;
  END LOOP;
  -- логины пользователей как отдельные слова: «Сканирование сети, вручную (sosninao): …»
  FOR ms IN SELECT regexp_matches(t, '(?:^|[^A-Za-z0-9._@-])([A-Za-z0-9][A-Za-z0-9._-]{2,})(?![A-Za-z0-9._@-])', 'g') LOOP
    tok := ms[1];
    IF NOT tok = ANY(orig) THEN
      SELECT dst INTO d FROM anon.map WHERE kind = 'user' AND key IN (tok, lower(tok)) LIMIT 1;
      IF d IS NOT NULL THEN orig := orig || tok; repl := repl || d; END IF;
    END IF;
  END LOOP;
  -- серийники бывают набраны кириллицей («В107440738240158»)
  FOR ms IN SELECT regexp_matches(t, '([A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9-]{4,})', 'g') LOOP
    tok := ms[1];
    IF NOT tok = ANY(orig) THEN
      SELECT dst INTO d FROM anon.map WHERE kind = 'serial' AND key = anon.up(tok);
      -- серийник, которого нет в наших таблицах (пришёл по SNMP: «серийный номер (CNCRS1C253 != ...)»):
      -- похожее на серийник — от 8 символов, буквы и не меньше 3 цифр — тоже заменяем
      IF d IS NULL AND length(tok) >= 8 AND tok ~ '[A-Za-zА-Яа-яЁё]' AND tok ~ '(\d.*){3}'
         AND tok !~ '^(SN|INV)\d{6}$' AND tok !~* '^0x' THEN  -- 0x564cbe5de03e — адрес из стектрейса
        d := anon.m('serial', anon.up(tok));
      END IF;
      IF d IS NOT NULL THEN orig := orig || tok; repl := repl || d; END IF;
    END IF;
  END LOOP;
  -- в два прохода через метки: замена не должна попасть под следующую замену
  FOR i IN SELECT g FROM generate_subscripts(orig, 1) g ORDER BY length(orig[g]) DESC LOOP
    t := replace(t, orig[i], chr(1) || i || chr(2));
  END LOOP;
  FOR i IN 1 .. coalesce(array_length(orig, 1), 0) LOOP
    t := replace(t, chr(1) || i || chr(2), repl[i]);
  END LOOP;
  RETURN t;
END $$;
"""


def rule_sql(col: str, rule: str, col_type: str) -> str:
    """SQL-выражение нового значения столбца. col_type — data_type из information_schema."""
    c = f'"{col}"'
    is_inet = col_type == "inet"
    is_json = col_type in ("jsonb", "json")
    if rule.startswith("sql:"):
        return rule[4:].replace("{c}", c)  # не format: в выражениях бывают regex с {1,5}
    if rule.startswith("map:"):
        kind = rule[4:]
        key = MAP_KEY.get(kind, "{c}").format(c=c)
        return f"anon.m('{kind}', anon.skey('{kind}', {c}::text, {key}))"
    if rule == "wipe":
        if is_json:
            return f"CASE WHEN {c} IS NULL THEN NULL ELSE '{{}}'::jsonb END"
        if is_inet:
            return "NULL"
        return f"CASE WHEN {c} IS NULL THEN NULL ELSE '' END"
    if rule == "json_wipe":
        return (
            f"CASE WHEN {c} IS NULL THEN NULL WHEN jsonb_typeof({c}) = 'array' THEN '[]'::jsonb ELSE '{{}}'::jsonb END"
        )
    if rule == "json_scrub":
        return f"anon.scrub({c}::text)::jsonb"
    if rule == "scrub":
        return f"anon.scrub({c})"
    if rule == "known":
        return f"anon.replace_known({c})"
    if rule == "ip":
        return f"anon.ip(host({c}))::inet" if is_inet else f"anon.ip({c})"
    if rule == "cidr":
        return f"anon.cidr({c})"
    if rule == "mac":
        return f"anon.mac({c})"
    raise ValueError(f"неизвестное правило {rule!r} для {col}")


def column_types(cur) -> Dict[Tuple[str, str], str]:
    cur.execute(
        "SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_schema = 'public'"
    )
    return {(t, c): dt for t, c, dt in cur.fetchall()}


UniqueCols = Dict[Tuple[str, str], Optional[int]]  # (таблица, столбец) под уникальным индексом -> макс. длина


def _split_kind(rule: str) -> str:
    """Вид справочника, в котором значение можно развести своей заменой (anon.split); '' — нельзя."""
    if rule == "mac":
        return "mac"
    if rule.startswith("map:"):
        return rule[4:]
    return ""


def _dedup_ok(rule: str, col_type: str) -> bool:
    """Можно ли развести суффиксом « #n» (только текст и только правила без справочника)."""
    return (
        not _split_kind(rule)
        and rule not in ("keep", "wipe", "ip", "cidr")
        and col_type in ("text", "character varying")
    )


def phase_sets(
    table: str, phase: int, types: Dict[Tuple[str, str], str], unique: Optional[UniqueCols] = None
) -> Tuple[Dict[str, str], str]:
    """({столбец: SQL нового значения}, WHERE) для таблицы и прохода; ({}, "") — менять нечего."""
    exprs = {}
    for col, rule in SPEC.get(table, {}).items():
        if rule == "keep" or (rule in SECOND_PASS) != (phase == 2):
            continue
        if (table, col) not in types:
            raise ValueError(f"в базе нет столбца {table}.{col}")
        expr = rule_sql(col, rule, types[(table, col)])
        if unique and (table, col) in unique and _dedup_ok(rule, types[(table, col)]):
            maxlen = unique[(table, col)]
            expr = f"anon.dedup('{table}', '{col}', \"{col}\"::text, {expr}, {'NULL' if maxlen is None else maxlen})"
        exprs[col] = expr
    # Пустые значения все правила оставляют как есть — не переписываем такие строки
    # (иначе UPDATE перепишет миллионы строк задач опроса ради пустого agent_id)
    where = " OR ".join(f"(\"{col}\" IS NOT NULL AND \"{col}\"::text NOT IN ('', '{{}}', '[]'))" for col in exprs)
    return exprs, where


def build_updates(types: Dict[Tuple[str, str], str], unique: Optional[UniqueCols] = None) -> List[Tuple[int, str, str]]:
    """[(проход, таблица, UPDATE ...)] — по одному UPDATE на таблицу и проход."""
    out = []
    for table in SPEC:
        if table in TRUNCATE:
            continue
        for phase in (1, 2):
            exprs, where = phase_sets(table, phase, types, unique)
            if exprs:
                sets = ", ".join(f'"{col}" = {expr}' for col, expr in exprs.items())
                out.append((phase, table, f'UPDATE "{table}" SET {sets} WHERE {where}'))
    return sorted(out, key=lambda x: x[0])


def _unique_indexes(cur, table: str) -> List[Tuple[str, Optional[str], List[str]]]:
    """[(определение, условие, ключи)] уникальных индексов таблицы (и PK, и constraints)."""
    cur.execute(
        """
        SELECT pg_get_indexdef(i.indexrelid), pg_get_expr(i.indpred, i.indrelid, true),
               array(SELECT pg_get_indexdef(i.indexrelid, k, true) FROM generate_series(1, i.indnkeyatts) k)
        FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE i.indisunique AND n.nspname = 'public' AND t.relname = %s
        """,
        [table],
    )
    return cur.fetchall()


def _touched(cols, indexdef: str) -> List[str]:
    return [c for c in cols if re.search(rf'(?<![\w"]){re.escape(c)}(?!\w)|"{re.escape(c)}"', indexdef)]


def unique_columns(cur) -> UniqueCols:
    """Заменяемые столбцы, входящие в уникальные индексы (с ограничением длины)."""
    cur.execute(
        "SELECT table_name, column_name, character_maximum_length FROM information_schema.columns "
        "WHERE table_schema = 'public'"
    )
    maxlen = {(t, c): n for t, c, n in cur.fetchall()}
    out: UniqueCols = {}
    for table, cols in SPEC.items():
        if table in TRUNCATE:
            continue
        changed = [c for c, rule in cols.items() if rule != "keep"]
        for indexdef, _, _ in _unique_indexes(cur, table):
            for col in _touched(changed, indexdef):
                out[(table, col)] = maxlen.get((table, col))
    return out


def reserve_unique_values(cur, unique: UniqueCols) -> int:
    """
    Исходные значения уникальных столбцов -> anon.taken: генератор замен их пропускает. Иначе замена
    (MAC 02:00:.., серийник SN000123, сеть 10.x) может совпасть с ещё не заменённым значением другой строки,
    и UPDATE упадёт посередине, хотя в итоге значения различались бы.
    """
    for (table, col), _ in unique.items():
        rule, c = SPEC[table][col], f'"{col}"'
        nonempty = f"{c} IS NOT NULL AND btrim({c}::text) <> ''"
        if rule == "mac":
            pairs = [("'mac'", f"upper(replace(btrim({c}), '-', ':'))")]
        elif rule.startswith("map:"):
            pairs = [(f"'{rule[4:]}'", f"btrim({c}::text)")]
        elif rule in ("ip", "cidr"):
            host = f"split_part(btrim({c}::text), '/', 1)"
            pairs = [
                ("'net16'", f"split_part({host}, '.', 1) || '.' || split_part({host}, '.', 2)"),
                ("'ipother'", host),
            ]
        else:
            continue  # без справочника: совпадения ловит split_unique_conflicts
        for kind, value in pairs:
            cur.execute(
                f'INSERT INTO anon.taken SELECT DISTINCT {kind}, anon.up({value}) FROM "{table}" WHERE {nonempty} '
                "ON CONFLICT DO NOTHING"
            )
    cur.execute("SELECT count(*) FROM anon.taken")
    return cur.fetchone()[0]


def split_unique_conflicts(
    cur, table: str, phase: int, types: Dict[Tuple[str, str], str], unique: Optional[UniqueCols] = None
) -> List[str]:
    """
    Перед UPDATE таблицы: для каждого её уникального индекса считаем будущие значения и ищем
      - совпадения после замены: нормализация склеивает «aa:bb:..» и «AA:BB:..» двух активных принтеров
        (на проде так упал unique_active_mac);
      - совпадения замены с ещё не заменённым значением другой строки (UPDATE падает посередине).
    Такие значения разводим: у справочников (mac, map:) — своя замена для этого написания (anon.split, во всех
    таблицах одинаковая), у остальных текстовых — суффикс « #n» (anon.fix). Возвращает «таблица.столбец» на
    каждое разведённое значение. Неразводимый конфликт (inet) — ValueError до UPDATE.
    """
    exprs, where = phase_sets(table, phase, types, unique)
    if not exprs:
        return []
    columns = sorted(c for t, c in types if t == table)
    resolved = []
    for indexdef, pred, keys in _unique_indexes(cur, table):
        touched = _touched(exprs, indexdef)
        if not touched:
            continue
        # строки с будущими значениями под теми же именами столбцов: ключи и условие индекса считаются как есть
        new_cols = ", ".join(
            (f'CASE WHEN {where} THEN {exprs[c]} ELSE "{c}" END' if c in touched else f'"{c}"') + f' AS "{c}"'
            for c in columns
        )
        raw_cols = ", ".join(f'"{c}"::text AS "_raw_{c}"' for c in touched)
        new_rows = f'(SELECT {new_cols}, {raw_cols}, ctid AS _ctid FROM "{table}") n'
        key_sql = ", ".join(keys)
        key_text = f"concat_ws(chr(1), {key_sql})"
        all_keys = f"num_nonnulls({key_sql}) = {len(keys)}"  # NULL в ключе уникальность не нарушает
        cond = pred or "true"
        raw_names = ", ".join(f'"_raw_{c}"' for c in touched)
        raw_aggs = ", ".join(f'array_agg(DISTINCT "_raw_{c}")' for c in touched)
        a_raws = ", ".join(f'a."_raw_{c}"' for c in touched)
        for _ in range(5):
            # 1) совпадения в итоге: все исходные написания группы, кроме первого
            cur.execute(f"SELECT {raw_aggs} FROM {new_rows} " f"WHERE {cond} GROUP BY {key_sql} HAVING count(*) > 1")
            todo = []
            for raws in cur.fetchall():
                for col, values in zip(touched, raws):
                    values = sorted(v for v in values if v is not None)
                    if len(values) > 1:
                        todo += [(col, v) for v in values[1:]]
                        break
                else:
                    todo.append((touched[0], None))
            # 2) замена совпала с исходным значением другой, ещё не заменённой строки
            cur.execute(
                f"SELECT {a_raws} FROM (SELECT {key_text} AS k, _ctid, {raw_names} FROM {new_rows} "
                f"WHERE {cond} AND {all_keys}) a "
                f'JOIN (SELECT {key_text} AS k, ctid AS _ctid FROM "{table}" WHERE {cond} AND {all_keys} AND ({where})) b '
                "ON a.k = b.k AND a._ctid <> b._ctid"
            )
            for raws in cur.fetchall():
                changed = [(c, v) for c, v in zip(touched, raws) if v not in (None, "")]
                todo.append(changed[0] if changed else (touched[0], None))
            if not todo:
                break
            for col, raw in dict.fromkeys(todo):
                rule = SPEC[table][col]
                kind = _split_kind(rule)
                if raw is not None and kind:
                    cur.execute("INSERT INTO anon.split VALUES (%s, %s) ON CONFLICT DO NOTHING", [kind, raw])
                elif raw is not None and unique and (table, col) in unique and _dedup_ok(rule, types[(table, col)]):
                    cur.execute(
                        "INSERT INTO anon.fix SELECT %s, %s, %s, coalesce(max(n), 0) + 1 FROM anon.fix "
                        "WHERE tbl = %s AND col = %s ON CONFLICT (tbl, col, raw) DO UPDATE SET n = excluded.n",
                        [table, col, raw, table, col],
                    )
                else:
                    raise ValueError(
                        f"{table}: после замены совпадут значения уникального индекса ({indexdef}), "
                        f"столбец {col} развести нельзя. Измените правило в access/anonymize.SPEC."
                    )
                resolved.append(f"{table}.{col}")
        else:
            raise ValueError(f"{table}: не удалось развести совпадения уникального индекса ({indexdef}) за 5 попыток")
    return resolved


# ──────────────────────────────────────────────────────────────────────────────
# ПРОВЕРКА РЕЗУЛЬТАТА: исходные значения не должны встретиться в итоговом дампе
# ──────────────────────────────────────────────────────────────────────────────

NEEDLE_QUERIES = {
    "IP": """
        SELECT DISTINCT host(ip_address) FROM inventory_printer
        UNION SELECT DISTINCT host(device_ip) FROM monthly_report_monthlyreport WHERE device_ip IS NOT NULL
        UNION SELECT DISTINCT host(ip_address) FROM inventory_discovereddevice WHERE ip_address IS NOT NULL
    """,
    "MAC": """
        SELECT DISTINCT upper(mac_address) FROM inventory_printer WHERE coalesce(mac_address, '') <> ''
        UNION SELECT DISTINCT upper(mac_address) FROM inventory_discovereddevice WHERE mac_address <> ''
    """,
    "серийник": """
        SELECT DISTINCT btrim(serial_number) FROM inventory_printer
        UNION SELECT DISTINCT btrim(serial_number) FROM contracts_contractdevice
        UNION SELECT DISTINCT btrim(serial_number) FROM monthly_report_monthlyreport
    """,
    "организация": """
        SELECT name FROM inventory_organization UNION SELECT DISTINCT organization FROM monthly_report_monthlyreport
    """,
    "город": "SELECT name FROM contracts_city UNION SELECT DISTINCT city FROM monthly_report_monthlyreport",
    "адрес": """
        SELECT DISTINCT btrim(address) FROM contracts_contractdevice
        UNION SELECT DISTINCT btrim(address) FROM monthly_report_monthlyreport
        UNION SELECT DISTINCT btrim(glpi_location) FROM contracts_contractdevice
    """,
    "email": """
        SELECT email FROM auth_user UNION SELECT email FROM access_alloweduser
        UNION SELECT support_email FROM contracts_serviceprovider
    """,
    "ФИО": """
        SELECT btrim(first_name || ' ' || last_name) FROM auth_user
        UNION SELECT last_name FROM auth_user UNION SELECT full_name FROM access_alloweduser
        UNION SELECT DISTINCT author_name FROM integrations_okdeskissue
        UNION SELECT DISTINCT assignee_name FROM integrations_okdeskissue
        UNION SELECT DISTINCT author_name FROM integrations_okdeskcomment
    """,
    "логин": "SELECT username FROM auth_user UNION SELECT username FROM access_alloweduser",
}

# Короткие и общие строки дали бы ложные совпадения (серийник «12345» в счётчике, логин admin)
MIN_LEN = {
    "IP": 7,
    "MAC": 17,
    "серийник": 6,
    "организация": 6,
    "город": 5,
    "адрес": 10,
    "email": 6,
    "ФИО": 6,
    "логин": 5,
}
GENERIC = {"admin", "administrator", "root", "test", "user", "guest", "operator", "public", "system"}


def collect_needles(cur) -> Dict[str, str]:
    """{исходное значение (lower): вид}. Снимается до замены."""
    needles: Dict[str, str] = {}
    for kind, query in NEEDLE_QUERIES.items():
        cur.execute(query)
        for (value,) in cur.fetchall():
            value = (value or "").strip()
            if len(value) < MIN_LEN[kind] or value.lower() in GENERIC:
                continue
            # серийник — одно слово из букв и цифр; «ECOSYS M5521cdn» в поле серийника — это модель
            if kind == "серийник" and (
                " " in value or not (any(ch.isdigit() for ch in value) and any(ch.isalpha() for ch in value))
            ):
                continue
            if kind == "IP" and (value.startswith("127.") or value.startswith("0.")):
                continue
            needles.setdefault(value.lower(), kind)
    return needles


_COARSE = re.compile(r"[0-9a-zа-яё@._:+-]+")  # IP, MAC, email целиком
_FINE = re.compile(r"[0-9a-zа-яё]+")  # серийник/логин внутри «sn:r5m8606066», «user=ivanov»
_EDGE = ".:-+_@"


class LeakScanner:
    """
    Ищет исходные значения в строках дампа за один проход.
    Однословные — по набору токенов, многословные — по первому слову и затем подстрокой.
    """

    def __init__(self, needles: Dict[str, str]):
        self.needles = needles
        self.coarse, self.fine, self.first = set(), set(), {}
        for needle in needles:
            words = _FINE.findall(needle)
            if " " in needle.strip() or (len(words) > 1 and not _COARSE.fullmatch(needle)):
                self.first.setdefault(words[0] if words else needle, []).append(needle)
            elif _FINE.fullmatch(needle):
                self.fine.add(needle)
            else:
                self.coarse.add(needle)

    def find(self, line: str) -> List[str]:
        low = line.lower()
        found = set()
        for tok in _COARSE.findall(low):
            tok = tok.strip(_EDGE)
            if tok in self.coarse or tok in self.fine:
                found.add(tok)
        for tok in _FINE.findall(low):
            if tok in self.fine:
                found.add(tok)
            for needle in self.first.get(tok, ()):
                if needle in low:
                    found.add(needle)
        return sorted(found)
