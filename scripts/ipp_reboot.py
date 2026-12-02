#!/usr/bin/env python3
"""
Проверка перезагрузки принтера по IPP (без Django, только стандартная библиотека Python 3.8+).

Команды:
  probe   - только чтение: какие IPP-операции принтер поддерживает (есть ли Restart-Printer),
            модель, прошивка, требования к авторизации. Ничего не меняет.
  snmp    - прочитать sysUpTime по SNMP (жив ли SNMP-агент и когда устройство стартовало).
  restart - отправить Restart-Printer (или другую операцию через --op) и, по желанию, следить,
            ожил ли SNMP и сбросился ли sysUpTime (сброс = устройство реально перезагрузилось,
            а не только перезапустилась IPP-служба).

Примеры:
  python3 ipp_reboot.py probe 10.0.0.15 10.0.0.16
  python3 ipp_reboot.py probe -f hosts.txt --csv result.csv
  python3 ipp_reboot.py snmp 10.0.0.15 --community public
  python3 ipp_reboot.py restart 10.0.0.15 --user admin --watch 600
  python3 ipp_reboot.py restart 10.0.0.15 --op identify          # безвредно: принтер мигает/пищит
  python3 ipp_reboot.py restart 10.0.0.15 --op 0x002A            # произвольный код операции

Пароль: --password, или переменная окружения IPP_PASSWORD, или спросит интерактивно при --user.
"""

import argparse
import csv
import getpass
import os
import socket
import ssl
import struct
import sys
import time
import urllib.error
import urllib.request

# --------------------------------------------------------------------------- IPP справочники

OPERATIONS = {
    0x0002: "Print-Job",
    0x0003: "Print-URI",
    0x0004: "Validate-Job",
    0x0005: "Create-Job",
    0x0006: "Send-Document",
    0x0007: "Send-URI",
    0x0008: "Cancel-Job",
    0x0009: "Get-Job-Attributes",
    0x000A: "Get-Jobs",
    0x000B: "Get-Printer-Attributes",
    0x000C: "Hold-Job",
    0x000D: "Release-Job",
    0x000E: "Restart-Job",
    0x0010: "Pause-Printer",
    0x0011: "Resume-Printer",
    0x0012: "Purge-Jobs",
    0x0013: "Set-Printer-Attributes",
    0x0014: "Set-Job-Attributes",
    0x0015: "Get-Printer-Supported-Values",
    0x0016: "Create-Printer-Subscriptions",
    0x0017: "Create-Job-Subscriptions",
    0x0018: "Get-Subscription-Attributes",
    0x0019: "Get-Subscriptions",
    0x001A: "Renew-Subscription",
    0x001B: "Cancel-Subscription",
    0x001C: "Get-Notifications",
    0x0022: "Enable-Printer",
    0x0023: "Disable-Printer",
    0x0024: "Pause-Printer-After-Current-Job",
    0x0025: "Hold-New-Jobs",
    0x0026: "Release-Held-New-Jobs",
    0x0027: "Deactivate-Printer",
    0x0028: "Activate-Printer",
    0x0029: "Restart-Printer",
    0x002A: "Shutdown-Printer",
    0x002B: "Startup-Printer",
    0x002C: "Reprocess-Job",
    0x002D: "Cancel-Current-Job",
    0x002E: "Suspend-Current-Job",
    0x002F: "Resume-Job",
    0x0030: "Promote-Job",
    0x0031: "Schedule-Job-After",
    0x0033: "Cancel-Document",
    0x0034: "Get-Document-Attributes",
    0x0035: "Get-Documents",
    0x0036: "Delete-Document",
    0x0037: "Set-Document-Attributes",
    0x0038: "Cancel-Jobs",
    0x0039: "Cancel-My-Jobs",
    0x003A: "Resubmit-Job",
    0x003B: "Close-Job",
    0x003C: "Identify-Printer",
    0x003D: "Validate-Document",
}
# Операции, которые могут перезапустить устройство (RFC 3998)
RESTART_OPS = {0x0029: "Restart-Printer", 0x002A: "Shutdown-Printer", 0x002B: "Startup-Printer"}
OP_ALIASES = {"restart": 0x0029, "shutdown": 0x002A, "startup": 0x002B, "identify": 0x003C}

STATUS = {
    0x0000: "successful-ok",
    0x0001: "successful-ok-ignored-or-substituted-attributes",
    0x0002: "successful-ok-conflicting-attributes",
    0x0400: "client-error-bad-request",
    0x0401: "client-error-forbidden",
    0x0402: "client-error-not-authenticated",
    0x0403: "client-error-not-authorized",
    0x0404: "client-error-not-possible",
    0x0405: "client-error-timeout",
    0x0406: "client-error-not-found",
    0x0407: "client-error-gone",
    0x040B: "client-error-attributes-or-values-not-supported",
    0x0500: "server-error-internal-error",
    0x0501: "server-error-operation-not-supported",
    0x0502: "server-error-service-unavailable",
    0x0503: "server-error-version-not-supported",
    0x0504: "server-error-device-error",
    0x0505: "server-error-temporary-error",
    0x0506: "server-error-not-accepting-jobs",
    0x0507: "server-error-busy",
}
PRINTER_STATE = {3: "idle", 4: "processing", 5: "stopped"}

TAG_OPERATION, TAG_END = 0x01, 0x03
T_INTEGER, T_BOOLEAN, T_ENUM = 0x21, 0x22, 0x23
T_DATETIME, T_RESOLUTION, T_RANGE = 0x31, 0x32, 0x33
T_BEGCOL, T_ENDCOL, T_MEMBER = 0x34, 0x37, 0x4A
T_NAME, T_KEYWORD, T_URI, T_CHARSET, T_LANG = 0x42, 0x44, 0x45, 0x47, 0x48

# Пути IPP-службы у разных производителей (HP: /ipp/print, старые Jetdirect: /ipp, /ipp/port1)
DEFAULT_PATHS = ["/ipp/print", "/ipp", "/ipp/printer", "/ipp/port1", "/"]

REQUESTED = [
    "operations-supported",
    "printer-make-and-model",
    "printer-firmware-string-version",
    "printer-firmware-version",
    "printer-info",
    "printer-state",
    "printer-state-reasons",
    "printer-up-time",
    "printer-uri-supported",
    "uri-security-supported",
    "uri-authentication-supported",
    "ipp-versions-supported",
]


def _attr(tag: int, name: str, value: bytes) -> bytes:
    n = name.encode()
    return struct.pack(">BH", tag, len(n)) + n + struct.pack(">H", len(value)) + value


def build_request(op: int, uri: str, user: str, request_id: int = 1, version=(2, 0), requested=None) -> bytes:
    body = struct.pack(">BBHI", version[0], version[1], op, request_id)
    body += bytes([TAG_OPERATION])
    body += _attr(T_CHARSET, "attributes-charset", b"utf-8")
    body += _attr(T_LANG, "attributes-natural-language", b"en")
    body += _attr(T_URI, "printer-uri", uri.encode())
    body += _attr(T_NAME, "requesting-user-name", (user or "ipp-probe").encode())
    for i, kw in enumerate(requested or []):
        body += _attr(T_KEYWORD, "requested-attributes" if i == 0 else "", kw.encode())
    body += bytes([TAG_END])
    return body


def _decode(tag: int, raw: bytes):
    if tag in (T_INTEGER, T_ENUM) and len(raw) == 4:
        return struct.unpack(">i", raw)[0]
    if tag == T_BOOLEAN and len(raw) == 1:
        return bool(raw[0])
    if tag == T_RANGE and len(raw) == 8:
        return "%d-%d" % struct.unpack(">ii", raw)
    if tag == T_RESOLUTION and len(raw) == 9:
        x, y, u = struct.unpack(">iiB", raw)
        return f"{x}x{y}{'dpi' if u == 3 else 'dpcm'}"
    if tag == T_DATETIME and len(raw) == 11:
        y, mo, d, h, mi, s = struct.unpack(">HBBBBB", raw[:7])
        return f"{y:04d}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d}"
    if tag >= 0x40:
        return raw.decode("utf-8", "replace")
    return raw.hex()


def parse_response(data: bytes):
    """-> (status_code, {attr_name: [values]}) ; коллекции сворачиваются в '<collection>'."""
    if len(data) < 8:
        raise ValueError(f"ответ слишком короткий ({len(data)} байт) — это не IPP")
    status = struct.unpack(">H", data[2:4])[0]
    attrs, pos, last, depth = {}, 8, None, 0
    while pos < len(data):
        tag = data[pos]
        pos += 1
        if tag == TAG_END:
            break
        if tag < 0x10:  # разделитель группы
            continue
        nlen = struct.unpack(">H", data[pos : pos + 2])[0]
        name = data[pos + 2 : pos + 2 + nlen].decode("utf-8", "replace")
        pos += 2 + nlen
        vlen = struct.unpack(">H", data[pos : pos + 2])[0]
        raw = data[pos + 2 : pos + 2 + vlen]
        pos += 2 + vlen
        if tag == T_BEGCOL:
            depth += 1
            if depth == 1:
                if name:
                    last = name
                attrs.setdefault(last, []).append("<collection>")
            continue
        if tag == T_ENDCOL:
            depth = max(0, depth - 1)
            continue
        if depth:
            continue
        if name:
            last = name
        attrs.setdefault(last, []).append(_decode(tag, raw))
    return status, attrs


# --------------------------------------------------------------------------- транспорт


def _ssl_ctx():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # у принтеров самоподписанные сертификаты
    return ctx


def http_url(scheme: str, host: str, port: int, path: str) -> str:
    return f"{'https' if scheme == 'ipps' else 'http'}://{host}:{port}{path}"


def ipp_post(url: str, body: bytes, user=None, password=None, timeout=10.0) -> bytes:
    handlers = [urllib.request.HTTPSHandler(context=_ssl_ctx())]
    if user and password is not None:
        mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        mgr.add_password(None, url, user, password)
        handlers += [urllib.request.HTTPBasicAuthHandler(mgr), urllib.request.HTTPDigestAuthHandler(mgr)]
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/ipp"})
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()


def call(op, scheme, host, port, path, user, password, timeout, requested=None):
    """Одна IPP-операция; при version-not-supported повторяет с IPP/1.1. -> (status, attrs, used_version)."""
    uri = f"{scheme}://{host}:{port}{path}"
    url = http_url(scheme, host, port, path)
    status, attrs, version = None, {}, (2, 0)
    for version in ((2, 0), (1, 1)):
        data = ipp_post(
            url, build_request(op, uri, user, version=version, requested=requested), user, password, timeout
        )
        status, attrs = parse_response(data)
        if status != 0x0503:
            break
    return status, attrs, version


def endpoints(port_arg, path_arg, tls_only):
    if port_arg:
        schemes = [("ipps", port_arg)] if tls_only else [("ipp", port_arg), ("ipps", port_arg)]
    else:
        schemes = [("ipps", 443), ("ipps", 631)] if tls_only else [("ipp", 631), ("ipps", 443), ("ipps", 631)]
    paths = [path_arg] if path_arg else DEFAULT_PATHS
    for scheme, port in schemes:
        for path in paths:
            yield scheme, port, path


def tcp_open(host, port, timeout=2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def find_endpoint(host, args, user, password):
    """Первый адрес, где Get-Printer-Attributes отвечает успешно. -> (scheme, port, path, status, attrs) | None."""
    errors = []
    eps = list(endpoints(args.port, args.path, args.tls_only))
    ports = {port for _, port, _ in eps}
    closed = {p for p in ports if not tcp_open(host, p, args.timeout)}
    for scheme, port, path in eps:
        if port in closed:
            continue
        try:
            status, attrs, _ = call(0x000B, scheme, host, port, path, user, password, args.timeout, REQUESTED)
        except urllib.error.HTTPError as e:
            errors.append(f"{scheme}:{port}{path} HTTP {e.code}")
            continue
        except (urllib.error.URLError, OSError, ValueError, struct.error) as e:
            errors.append(f"{scheme}:{port}{path} {getattr(e, 'reason', e)}")
            continue
        if status < 0x0400:
            return scheme, port, path, status, attrs
        errors.append(f"{scheme}:{port}{path} {status_name(status)}")
    if closed == ports:
        errors.insert(0, "закрыты порты " + ", ".join(map(str, sorted(ports))))
    return None, errors


def status_name(code: int) -> str:
    return f"0x{code:04X} {STATUS.get(code, '?')}"


def op_name(code) -> str:
    return OPERATIONS.get(code, f"0x{code:04X}") if isinstance(code, int) else str(code)


# --------------------------------------------------------------------------- SNMP sysUpTime (минимальный BER)


def _ber_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _tlv(tag: int, payload: bytes) -> bytes:
    return bytes([tag]) + _ber_len(len(payload)) + payload


def _ber_int(v: int) -> bytes:
    return _tlv(0x02, v.to_bytes(max(1, (v.bit_length() + 8) // 8), "big", signed=True))


def _oid(dotted: str) -> bytes:
    parts = [int(x) for x in dotted.split(".")]
    out = bytes([40 * parts[0] + parts[1]])
    for p in parts[2:]:
        chunk = [p & 0x7F]
        p >>= 7
        while p:
            chunk.insert(0, 0x80 | (p & 0x7F))
            p >>= 7
        out += bytes(chunk)
    return _tlv(0x06, out)


def _read_tlv(buf: bytes, pos: int):
    tag = buf[pos]
    ln = buf[pos + 1]
    pos += 2
    if ln & 0x80:
        k = ln & 0x7F
        ln = int.from_bytes(buf[pos : pos + k], "big")
        pos += k
    return tag, buf[pos : pos + ln], pos + ln


def snmp_uptime(host: str, community: str = "public", timeout: float = 3.0, retries: int = 1):
    """sysUpTime.0 в секундах (SNMP v2c) или None, если агент молчит."""
    oid = "1.3.6.1.2.1.1.3.0"
    req_id = int(time.time()) & 0x7FFFFFFF
    varbind = _tlv(0x30, _oid(oid) + b"\x05\x00")
    pdu = _tlv(0xA0, _ber_int(req_id) + _ber_int(0) + _ber_int(0) + _tlv(0x30, varbind))
    msg = _tlv(0x30, _ber_int(1) + _tlv(0x04, community.encode()) + pdu)
    for _ in range(retries + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(timeout)
            try:
                s.sendto(msg, (host, 161))
                data, _ = s.recvfrom(4096)
            except OSError:
                continue
        try:
            _, seq, _ = _read_tlv(data, 0)
            pos = 0
            for _ in range(2):  # version, community
                _, _, pos = _read_tlv(seq, pos)
            _, pdu_body, _ = _read_tlv(seq, pos)
            pos = 0
            for _ in range(3):  # request-id, error-status, error-index
                _, _, pos = _read_tlv(pdu_body, pos)
            _, vbl, _ = _read_tlv(pdu_body, pos)
            _, vb, _ = _read_tlv(vbl, 0)
            _, _, p2 = _read_tlv(vb, 0)
            tag, val, _ = _read_tlv(vb, p2)
            if tag == 0x43:  # TimeTicks
                return int.from_bytes(val, "big") / 100.0
        except (IndexError, ValueError):
            return None
    return None


def fmt_uptime(sec):
    if sec is None:
        return "нет ответа"
    d, rem = divmod(int(sec), 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    return f"{d}д {h:02d}:{m:02d}:{s:02d}"


# --------------------------------------------------------------------------- команды


def get_password(args):
    if not args.user:
        return None
    if args.password is not None:
        return args.password
    if os.environ.get("IPP_PASSWORD") is not None:
        return os.environ["IPP_PASSWORD"]
    return getpass.getpass(f"Пароль для {args.user}: ")


def read_hosts(args):
    hosts = list(args.hosts)
    if args.file:
        with open(args.file, encoding="utf-8") as fh:
            hosts += [ln.split("#")[0].strip() for ln in fh if ln.split("#")[0].strip()]
    if not hosts:
        sys.exit("Не указаны адреса принтеров")
    return hosts


def cmd_probe(args):
    password = get_password(args)
    rows = []
    for host in read_hosts(args):
        print(f"\n=== {host}")
        found = find_endpoint(host, args, args.user, password)
        if found[0] is None:
            print("  IPP не отвечает: " + "; ".join(found[1][:6]))
            rows.append({"host": host, "ipp": "нет", "error": "; ".join(found[1][:6])})
            continue
        scheme, port, path, status, attrs = found
        ops = [v for v in attrs.get("operations-supported", []) if isinstance(v, int)]
        first = lambda k: (attrs.get(k) or [""])[0]  # noqa: E731
        state = first("printer-state")
        restart_ops = [RESTART_OPS[o] for o in ops if o in RESTART_OPS]
        uptime = snmp_uptime(host, args.community, args.timeout) if not args.no_snmp else None
        print(f"  Адрес IPP:     {scheme}://{host}:{port}{path}  ({status_name(status)})")
        print(f"  Модель:        {first('printer-make-and-model') or first('printer-info')}")
        fw = ", ".join(str(v) for v in attrs.get("printer-firmware-string-version", [])) or ", ".join(
            str(v) for v in attrs.get("printer-firmware-version", [])
        )
        print(f"  Прошивка:      {fw or '-'}")
        print(
            f"  Состояние:     {PRINTER_STATE.get(state, state)}; {', '.join(map(str, attrs.get('printer-state-reasons', [])))}"
        )
        print(f"  IPP версии:    {', '.join(map(str, attrs.get('ipp-versions-supported', []))) or '-'}")
        uris = attrs.get("printer-uri-supported", [])
        sec = attrs.get("uri-security-supported", [])
        auth = attrs.get("uri-authentication-supported", [])
        for i, u in enumerate(uris):
            s = sec[i] if i < len(sec) else "?"
            a = auth[i] if i < len(auth) else "?"
            print(f"  URI:           {u}  (security={s}, auth={a})")
        if not args.no_snmp:
            print(f"  SNMP uptime:   {fmt_uptime(uptime)}")
        print(f"  Операции ({len(ops)}): {', '.join(op_name(o) for o in sorted(ops))}")
        verdict = (
            "ДА: " + ", ".join(restart_ops) if restart_ops else "НЕТ (Restart/Shutdown/Startup-Printer не объявлены)"
        )
        print(f"  Перезагрузка по IPP: {verdict}")
        rows.append(
            {
                "host": host,
                "ipp": f"{scheme}://{host}:{port}{path}",
                "model": first("printer-make-and-model") or first("printer-info"),
                "firmware": fw,
                "state": PRINTER_STATE.get(state, state),
                "restart_ops": ", ".join(restart_ops),
                "auth": ", ".join(map(str, auth)),
                "security": ", ".join(map(str, sec)),
                "snmp_uptime": fmt_uptime(uptime) if not args.no_snmp else "",
                "operations": ", ".join(op_name(o) for o in sorted(ops)),
                "error": "",
            }
        )
    if args.csv:
        fields = ["host", "ipp", "model", "firmware", "state", "restart_ops", "auth", "security", "snmp_uptime"]
        fields += ["operations", "error"]
        with open(args.csv, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.DictWriter(fh, fieldnames=fields, delimiter=";")
            w.writeheader()
            w.writerows(rows)
        print(f"\nCSV: {os.path.abspath(args.csv)}")
    total = len(rows)
    able = sum(1 for r in rows if r.get("restart_ops"))
    print(
        f"\nИтого: {total} адресов, IPP отвечает у {sum(1 for r in rows if r['ipp'] != 'нет')}, перезагрузка объявлена у {able}"
    )


def cmd_snmp(args):
    for host in read_hosts(args):
        print(f"{host}: sysUpTime = {fmt_uptime(snmp_uptime(host, args.community, args.timeout))}")


def parse_op(text: str) -> int:
    t = text.strip().lower()
    if t in OP_ALIASES:
        return OP_ALIASES[t]
    try:
        return int(t, 0)
    except ValueError:
        sys.exit(f"Неизвестная операция {text!r}: restart, shutdown, startup, identify или код (0x0029)")


def watch(host, args, before):
    """Следим за IPP-портом и SNMP: упал ли, поднялся ли, сбросился ли sysUpTime."""
    print(f"\nНаблюдение до {args.watch} с (Ctrl+C - прервать). SNMP uptime до команды: {fmt_uptime(before)}")
    port = args.port or 631
    start = time.time()
    went_down = False
    last = None
    try:
        while time.time() - start < args.watch:
            ipp_up = tcp_open(host, port, 2) or tcp_open(host, 443, 2)
            up = snmp_uptime(host, args.community, 2, 0)
            line = f"IPP/HTTPS {'открыт' if ipp_up else 'закрыт'}, SNMP {fmt_uptime(up)}"
            if line != last:
                print(f"  +{int(time.time() - start):4d} с  {line}")
                last = line
            if not ipp_up:
                went_down = True
            if up is not None and (before is None or up < before):
                print(f"\nSNMP отвечает, sysUpTime {fmt_uptime(up)} - устройство перезагрузилось (сброс аптайма).")
                return
            time.sleep(5)
    except KeyboardInterrupt:
        print("\nПрервано.")
        return
    if before is not None and went_down:
        print("\nПорт пропадал, но sysUpTime не сбросился - похоже, перезапустилась только служба.")
    elif before is None:
        print("\nSNMP так и не ответил.")
    else:
        print("\nsysUpTime не сбросился - устройство не перезагружалось.")


def cmd_restart(args):
    password = get_password(args)
    op = parse_op(args.op)
    host = args.hosts[0] if args.hosts else sys.exit("Укажите один адрес")
    found = find_endpoint(host, args, args.user, password)
    if found[0] is None:
        sys.exit(f"IPP не отвечает: {'; '.join(found[1][:6])}")
    scheme, port, path, _, attrs = found
    ops = [v for v in attrs.get("operations-supported", []) if isinstance(v, int)]
    model = (attrs.get("printer-make-and-model") or [""])[0]
    print(f"{host}: {model}; IPP {scheme}://{host}:{port}{path}")
    if op not in ops:
        print(
            f"Внимание: {op_name(op)} нет в operations-supported - скорее всего принтер ответит operation-not-supported."
        )
    before = snmp_uptime(host, args.community, args.timeout)
    print(f"SNMP uptime сейчас: {fmt_uptime(before)}")
    if not args.yes:
        if input(f"Отправить {op_name(op)} на {host}? [y/N] ").strip().lower() not in ("y", "yes", "д", "да"):
            sys.exit("Отменено")
    try:
        status, resp, ver = call(op, scheme, host, port, path, args.user, password, args.timeout)
    except urllib.error.HTTPError as e:
        hint = " - нужна авторизация (--user)" if e.code == 401 else ""
        sys.exit(f"HTTP {e.code}{hint}")
    except (urllib.error.URLError, OSError) as e:
        # Соединение может оборваться, если принтер ушёл в перезагрузку сразу
        print(f"Соединение оборвалось: {getattr(e, 'reason', e)} (возможно, принтер уже перезагружается)")
        status, resp, ver = None, {}, None
    if status is not None:
        print(f"Ответ IPP/{ver[0]}.{ver[1]}: {status_name(status)}")
        msg = resp.get("status-message")
        if msg:
            print(f"Сообщение: {msg[0]}")
        if status in (0x0402, 0x0403, 0x0401):
            print("Нужен логин администратора (--user/--password) и, вероятно, IPPS (--tls-only).")
    if args.watch and (status is None or status < 0x0400):
        watch(host, args, before)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, multi=True):
        sp.add_argument("hosts", nargs="*" if multi else 1, help="IP или имя принтера")
        sp.add_argument("--timeout", type=float, default=8.0, help="таймаут, с (по умолчанию 8)")
        sp.add_argument("--community", default="public", help="SNMP community (по умолчанию public)")

    def ipp_opts(sp):
        sp.add_argument("--user", help="логин (если принтер требует авторизацию)")
        sp.add_argument("--password", help="пароль (лучше через IPP_PASSWORD или спросит)")
        sp.add_argument("--port", type=int, help="порт IPP (по умолчанию пробуем 631 и 443)")
        sp.add_argument("--path", help="путь службы (по умолчанию пробуем /ipp/print, /ipp, ...)")
        sp.add_argument("--tls-only", action="store_true", help="только IPPS (https)")

    sp = sub.add_parser("probe", help="только чтение: поддерживает ли принтер перезагрузку по IPP")
    common(sp)
    ipp_opts(sp)
    sp.add_argument("-f", "--file", help="файл со списком адресов, по одному в строке")
    sp.add_argument("--csv", help="сохранить результат в CSV (; разделитель, открывается в Excel)")
    sp.add_argument("--no-snmp", action="store_true", help="не читать SNMP uptime")
    sp.set_defaults(func=cmd_probe)

    sp = sub.add_parser("snmp", help="прочитать sysUpTime по SNMP")
    common(sp)
    sp.add_argument("-f", "--file", help="файл со списком адресов")
    sp.set_defaults(func=cmd_snmp)

    sp = sub.add_parser("restart", help="отправить Restart-Printer (или --op) на один принтер")
    common(sp)
    ipp_opts(sp)
    sp.add_argument("--op", default="restart", help="restart | shutdown | startup | identify | код, напр. 0x0029")
    sp.add_argument("--watch", type=int, default=0, help="следить N секунд, ожил ли SNMP (рекомендуется 600)")
    sp.add_argument("-y", "--yes", action="store_true", help="не спрашивать подтверждение")
    sp.set_defaults(func=cmd_restart)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
