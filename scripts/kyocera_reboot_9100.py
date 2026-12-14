#!/usr/bin/env python3
"""
Тест перезагрузки принтера через порт 9100 (RAW / JetDirect). Только stdlib, Python 3.6+.

Примеры:
    python3 scripts/kyocera_reboot_9100.py 10.0.0.15 info            # ничего не меняет: модель/статус по PJL
    python3 scripts/kyocera_reboot_9100.py 10.0.0.15 dump            # ничего не меняет: все PJL INFO -> pjl_dump_<ip>.txt
    python3 scripts/kyocera_reboot_9100.py 10.0.0.15 msg             # безвредно: текст на панели (проверка, что PJL принимается)
    python3 scripts/kyocera_reboot_9100.py 10.0.0.15 pjl-reset       # способ 1
    python3 scripts/kyocera_reboot_9100.py 10.0.0.15 ps-restart      # способ 2
    python3 scripts/kyocera_reboot_9100.py 10.0.0.15 hp-pml          # способ 3
    python3 scripts/kyocera_reboot_9100.py 10.0.0.15 all             # 1 -> 2 -> 3, остановится на первом сработавшем

После отправки команды скрипт следит за портами 9100/80 (--watch секунд, по умолчанию 120):
если порты пропали и вернулись - устройство перезагрузилось.

Способы:
  pjl-reset   @PJL RESET - стандартная PJL-команда. По спецификации сбрасывает PJL-окружение,
              на части устройств вызывает перезапуск контроллера. Безопасна (настройки не трогает).
  ps-restart  PostScript: "true 0 startjob {systemdict /quit get exec} if" через PJL ENTER LANGUAGE=KPDL.
              Выход из PS-интерпретатора (у Kyocera это KPDL); некоторые устройства при этом
              перезапускаются целиком. Настройки не трогает.
  hp-pml      @PJL DMCMD ASCIIHEX=... - PML-команда перезагрузки HP (так делает PRET).
              На Kyocera скорее всего будет проигнорирована, оставлена для полноты.

Команд сброса к заводским настройкам (FRPO INIT, prtGeneralReset=6 и т.п.) в скрипте НЕТ намеренно.
"""

import argparse
import socket
import sys
import time

UEL = b"\x1b%-12345X"  # Universal Exit Language - начало/конец PJL-задания


def pjl_job(*lines):
    body = b"".join(line.encode("ascii") + b"\r\n" for line in lines)
    return UEL + b"@PJL\r\n" + body + UEL


PAYLOADS = {
    "pjl-reset": pjl_job("@PJL RESET"),
    "ps-restart": UEL
    + b"@PJL\r\n@PJL ENTER LANGUAGE=KPDL\r\n"  # у Kyocera PostScript называется KPDL
    + b"%!PS\r\ntrue 0 startjob {systemdict /quit get exec} if\r\n"
    + UEL,
    "hp-pml": pjl_job('@PJL DMCMD ASCIIHEX="040006020501010301040104"'),
}

DESCRIPTIONS = {
    "pjl-reset": "@PJL RESET",
    "ps-restart": "PostScript startjob + systemdict /quit",
    "hp-pml": "HP PML DMCMD (reboot)",
}


def send(ip, port, data, read_reply=0, timeout=8.0):
    """Отправить данные на RAW-порт. read_reply=N - читать ответ до N символов \\f или таймаута."""
    with socket.create_connection((ip, port), timeout=timeout) as s:
        s.sendall(data)
        if not read_reply:
            try:
                s.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            time.sleep(1)
            return b""
        s.settimeout(timeout)
        buf = b""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                chunk = s.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            buf += chunk
            if buf.count(b"\x0c") >= read_reply:  # каждый ответ PJL INFO заканчивается form feed
                break
        return buf


def pjl_info(ip, port):
    cmds = ["@PJL INFO ID", "@PJL INFO STATUS"]
    data = pjl_job(*cmds)
    try:
        reply = send(ip, port, data, read_reply=len(cmds))
    except OSError as e:
        print("  ошибка соединения: %s" % e)
        return False
    text = decode(reply)  # Kyocera отдаёт DISPLAY в UTF-8 (кириллица)
    print(text or "  (ответа нет - PJL INFO не поддерживается или порт только принимает данные)")
    return bool(text)


def decode(raw):
    raw = raw.replace(b"\x0c", b"\n")
    try:
        return raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return raw.decode("cp1251", "replace").strip()


# Только чтение: ни один запрос ничего не меняет и не печатает.
DUMP_QUERIES = [
    "@PJL INFO ID",
    "@PJL INFO PRODINFO",
    "@PJL INFO CONFIG",  # языки, опции, возможности
    "@PJL INFO VARIABLES",  # все переменные окружения и допустимые значения
    "@PJL INFO USTATUS",
    "@PJL INFO STATUS",
    "@PJL INFO MEMORY",
    "@PJL INFO PAGECOUNT",
    "@PJL INFO FILESYS",
    "@PJL INFO SUPPLIES",
    "@PJL INFO LOG",
    "@PJL INFO CATEGORIES",
    # серийник у HP: INFO CONFIG его не отдаёт, пробуем другие варианты
    "@PJL INQUIRE SERIALNUMBER",
    "@PJL DINQUIRE SERIALNUMBER",
    "@PJL INFO SERIALNUMBER",
    "@PJL INFO PRODINFO SERIALNUMBER",
    "@PJL INFO DEVICE",
    "@PJL INFO BRIEF",
    '@PJL FSDIRLIST NAME="0:" ENTRY=1 COUNT=200',
    '@PJL FSDIRLIST NAME="0:\\" ENTRY=1 COUNT=200',
]


def pjl_dump(ip, port, path):
    out = []
    for q in DUMP_QUERIES:
        print("%-45s" % q, end=" ", flush=True)
        try:
            reply = decode(send(ip, port, pjl_job(q), read_reply=1, timeout=6))
        except OSError as e:
            reply = ""
            print("ошибка: %s" % e)
        else:
            lines = reply.count("\n") + 1 if reply else 0
            print("%d строк" % lines if reply else "нет ответа")
        out.append("===== %s =====\n%s\n" % (q, reply or "(нет ответа)"))
        time.sleep(1)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out))
    print("\nПолный вывод сохранён в %s" % path)


def port_open(ip, port, timeout=2.0):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def state(ip):
    return {p: port_open(ip, p) for p in (9100, 80)}


def fmt(st):
    return "  ".join("%d:%s" % (p, "UP" if up else "down") for p, up in st.items())


def watch(ip, seconds):
    """Следить за портами. Возвращает True, если устройство пропало и вернулось (перезагрузка)."""
    print("Слежу за %s %d c (Ctrl+C - прервать)..." % (ip, seconds))
    t0 = time.time()
    prev = None
    went_down = None
    last_beat = 0.0
    while time.time() - t0 < seconds:
        st = state(ip)
        el = time.time() - t0
        if st != prev:
            print("  +%5.1fs  %s" % (el, fmt(st)), flush=True)
            prev = st
            last_beat = el
        elif el - last_beat >= 10:
            print("  +%5.1fs  без изменений (%s), жду..." % (el, fmt(st)), flush=True)
            last_beat = el
        all_down = not any(st.values())
        all_up = all(st.values())
        if all_down and went_down is None:
            went_down = el
        if went_down is not None and all_up:
            print(
                "ПЕРЕЗАГРУЗКА: недоступен с +%.0fs, вернулся на +%.0fs (простой ~%.0f c)"
                % (went_down, el, el - went_down)
            )
            return True
        time.sleep(2)
    if went_down is not None:
        print("Устройство пропало на +%.0fs и пока не вернулось - подождите, проверьте вручную." % went_down)
        return True
    print("За %d c устройство не пропадало - этот способ, похоже, не сработал." % seconds)
    return False


def confirm(ip, method, assume_yes):
    if assume_yes:
        return True
    ans = input("Отправить '%s' на %s? Устройство может перезагрузиться. [y/N]: " % (DESCRIPTIONS[method], ip))
    return ans.strip().lower() in ("y", "yes", "д", "да")


def main():
    ap = argparse.ArgumentParser(description="Тест перезагрузки принтера через порт 9100")
    ap.add_argument("ip")
    ap.add_argument("method", choices=["info", "dump", "msg", "msg-clear"] + list(PAYLOADS) + ["all"])
    ap.add_argument("--port", type=int, default=9100)
    ap.add_argument("--watch", type=int, default=120, help="сколько секунд следить за портами после команды")
    ap.add_argument("-y", "--yes", action="store_true", help="не спрашивать подтверждение")
    a = ap.parse_args()

    print("Состояние до: %s" % fmt(state(a.ip)))
    if not port_open(a.ip, a.port):
        print("Порт %d закрыт/недоступен - отправлять нечего." % a.port)
        return 2

    if a.method == "msg-clear":
        send(a.ip, a.port, pjl_job('@PJL RDYMSG DISPLAY=""'))
        print("Сообщение на панели сброшено.")
        return 0

    if a.method == "info":
        pjl_info(a.ip, a.port)
        return 0

    if a.method == "dump":
        pjl_dump(a.ip, a.port, "pjl_dump_%s.txt" % a.ip.replace(":", "_"))
        return 0

    if a.method == "msg":
        send(a.ip, a.port, pjl_job('@PJL RDYMSG DISPLAY="PJL TEST 9100"'))
        print("Отправлено. Если на панели появилось 'PJL TEST 9100' - PJL по 9100 принимается.")
        print("Вернуть обычное сообщение: метод msg-clear.")
        return 0

    print("--- PJL INFO до перезагрузки ---")
    pjl_info(a.ip, a.port)

    methods = list(PAYLOADS) if a.method == "all" else [a.method]
    for m in methods:
        print("\n=== Способ: %s (%s) ===" % (m, DESCRIPTIONS[m]))
        if not confirm(a.ip, m, a.yes):
            print("Пропущено.")
            continue
        try:
            send(a.ip, a.port, PAYLOADS[m])
            print("Отправлено.")
        except OSError as e:
            print("Ошибка отправки: %s" % e)
            continue
        if watch(a.ip, a.watch):
            print("\nСработал способ: %s" % m)
            return 0
    print("\nНи один способ не вызвал перезагрузку.")
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nПрервано.")
        sys.exit(130)
