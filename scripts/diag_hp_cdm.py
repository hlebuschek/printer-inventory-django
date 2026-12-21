#!/usr/bin/env python3
"""Опрос одного HP по HTTPS: python diag_hp_cdm.py. Только стандартная библиотека."""

import http.client
import io
import ipaddress
import json
import ssl
import sys
from datetime import datetime
from pathlib import Path

QUERIES = (
    ("Счётчики устройства", "/cdm/deviceUsage/v1/lifetimeCounters"),
    ("Картриджи", "/cdm/supply/v1/suppliesPublic"),
    ("Счётчики расходников", "/cdm/supply/v1/lifetimeCounters"),
    ("Состояние расходников", "/cdm/supply/v1/supplyAssessment"),
    ("Статистика", "/cdm/system/v1/statistics"),
)
NETWORKS = tuple(ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
MAX_BYTES = 2 * 1024 * 1024


def ask_ip():
    while True:
        try:
            address = ipaddress.IPv4Address(input("IP принтера: ").strip())
            if any(address in net for net in NETWORKS):
                return str(address)
        except ValueError:
            pass
        print("Введите один локальный IPv4 без https:// и порта, например 192.168.1.25.")


def read_json(ip, path, context):
    # Прямое соединение: не используем системный прокси и не следуем перенаправлениям.
    connection = http.client.HTTPSConnection(ip, timeout=7, context=context)
    result = {}
    try:
        connection.request("GET", path, headers={"Accept": "application/json"})
        response = connection.getresponse()
        result["status"] = response.status
        if response.status != 200:
            result["error"] = {
                401: "Требуется авторизация",
                403: "Доступ запрещён",
                404: "Метод не найден",
            }.get(response.status, "Метод не вернул данные")
            return result
        body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            result["error"] = "Ответ больше 2 МиБ"
        else:
            result["data"] = json.loads(body)
    except (ValueError, RecursionError):
        result["error"] = "Ответ не удалось прочитать как JSON"
    except (OSError, http.client.HTTPException) as exc:
        result["error"] = f"Ошибка соединения: {exc}"
    finally:
        connection.close()
    return result


def main():
    print("HP CDM — только чтение. Используйте доверенную сеть: сертификат принтера не проверяется.")
    ip = ask_ip()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    now = datetime.now().astimezone()
    results = {}
    for index, (label, path) in enumerate(QUERIES, 1):
        print(f"\n[{index}/{len(QUERIES)}] {label}: {path}", flush=True)
        result = results[path] = read_json(ip, path, context)
        if "status" in result:
            print("HTTP", result["status"])
        if "error" in result:
            print(result["error"])
        else:
            preview = json.dumps(result["data"], indent=2, ensure_ascii=False)
            print(preview[:2500])
            if len(preview) > 2500:
                print("... Полный ответ — в отчёте.")

    count = sum("data" in item for item in results.values())
    print(f"\nПолучено ответов JSON: {count} из {len(QUERIES)}.")
    report = {"time": now.isoformat(), "results": results}
    filename = f"hp_cdm_{now:%Y%m%d_%H%M%S_%f}.json"
    for folder in dict.fromkeys((Path.cwd(), Path.home())):
        try:
            with (folder / filename).open("x", encoding="utf-8") as output:
                json.dump(report, output, ensure_ascii=False, indent=2)
        except OSError as exc:
            print(f"Ошибка записи в {folder}: {exc}")
            continue
        print("Отчёт:", folder / filename)
        return 0 if count else 1
    return 1


if __name__ == "__main__":
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")
    try:
        code = main()
        if sys.stdin.isatty() and sys.platform == "win32":
            input("Нажмите Enter для выхода...")
        sys.exit(code)
    except (KeyboardInterrupt, EOFError):
        sys.exit(1)
