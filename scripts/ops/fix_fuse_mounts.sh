#!/usr/bin/env bash
# Чистка утёкших FUSE-монтирований GLPI Agent (AppImage), v2.
#
# Что делает:
#   1. Поднимает лимит mount_max в /etc/fuse.conf (мгновенно снимает аварию)
#   2. Останавливает воркеры
#   3. Убивает процессы AppImage-рантайма, которые держат тома (из-за них
#      umount в прошлый раз вернул busy)
#   4. Размонтирует /tmp/.mount_glpi-*
#   5. Поднимает воркеры, смоук-тест агента
#
# Запуск: sudo bash scripts/ops/fix_fuse_mounts.sh

set -u

[ "$(id -u)" -eq 0 ] || { echo "ОШИБКА: запускать через sudo" >&2; exit 1; }

log() { echo -e "\n\033[1;34m==> $*\033[0m"; }

BEFORE=$(mount | grep -c fuse)
log "FUSE-монтирований до чистки: $BEFORE"

HOLDERS=$(ps aux | grep -E "\.mount_glpi|glpi-agent" | grep -v grep | wc -l)
echo "процессов-держателей (glpi-agent/AppImage): $HOLDERS"
ps aux | grep -E "\.mount_glpi|glpi-agent" | grep -v grep | head -5 || true

# ─── 1. Лимит FUSE ───────────────────────────────────────────────────────
log "Лимит mount_max в /etc/fuse.conf"
if grep -qE '^\s*mount_max' /etc/fuse.conf 2>/dev/null; then
    grep -E '^\s*mount_max' /etc/fuse.conf
    echo "  уже задан — не трогаю"
else
    echo "mount_max = 10000" >> /etc/fuse.conf
    echo "  добавлен: mount_max = 10000"
fi

# ─── 2. Останавливаем воркеры ────────────────────────────────────────────
log "Останавливаю celery-worker и celery-beat"
systemctl stop celery-worker celery-beat

# ─── 3. Убиваем держателей ───────────────────────────────────────────────
log "Убиваю процессы GLPI Agent и AppImage-рантайма"
pkill -f glpi-net 2>/dev/null || true
pkill -9 -f 'glpi-agent-modified' 2>/dev/null || true
pkill -9 -f '\.mount_glpi' 2>/dev/null || true
sleep 3
LEFT=$(ps aux | grep -E "\.mount_glpi|glpi-agent" | grep -v grep | wc -l)
echo "  осталось процессов: $LEFT"

# ─── 4. Размонтирование ──────────────────────────────────────────────────
log "Размонтирую /tmp/.mount_glpi-*"
CLEANED=0
FAILED=0
FIRST_ERR=""
for m in /tmp/.mount_glpi-*; do
    [ -d "$m" ] || continue
    if umount "$m" 2>/dev/null || umount -l "$m" 2>/dev/null; then
        rmdir "$m" 2>/dev/null || true
        CLEANED=$((CLEANED + 1))
    else
        FAILED=$((FAILED + 1))
        [ -z "$FIRST_ERR" ] && FIRST_ERR=$(umount "$m" 2>&1 | head -1)
    fi
done
echo "  размонтировано: $CLEANED, не удалось: $FAILED"
[ -n "$FIRST_ERR" ] && echo "  пример ошибки umount: $FIRST_ERR"

AFTER=$(mount | grep -c fuse)
log "FUSE-монтирований после чистки: $AFTER (было $BEFORE)"

# ─── 5. Старт и смоук-тест ───────────────────────────────────────────────
log "Запускаю celery-worker и celery-beat"
systemctl start celery-worker celery-beat
sleep 3
for s in celery-worker celery-beat; do
    systemctl is-active --quiet "$s" && echo "  ✓ $s" || echo "  ✗ $s НЕ ЗАПУСТИЛСЯ"
done

APP_DIR="${APP_DIR:-/var/www/printer-inventory}"
GLPI_PATH=$(grep -E '^GLPI_PATH=' "$APP_DIR/.env" 2>/dev/null | cut -d= -f2- | tr -d '"' || true)
DISC="${GLPI_PATH:-/usr/local/bin}/glpi-netdiscovery"
if [ -x "$DISC" ]; then
    log "Смоук-тест: $DISC --version"
    if OUT=$("$DISC" --version 2>&1); then
        echo "  ✓ $(echo "$OUT" | head -1)"
    else
        echo "  ✗ агент не запускается:"
        echo "$OUT" | head -3
    fi
fi

# ─── Итог ────────────────────────────────────────────────────────────────
log "ИТОГ"
if [ "$AFTER" -lt 50 ]; then
    echo "Чистка удалась. Контроль: journalctl -u celery-worker -f"
else
    echo "Монтирования остались ($AFTER), но лимит поднят до 10000 — опрос работает."
    echo "Пришли вывод скрипта для дальнейшего разбора; радикально чистится перезагрузкой."
fi
