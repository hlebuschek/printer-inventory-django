#!/usr/bin/env bash
# Чистка мёртвых FUSE-монтирований GLPI AppImage, v3.
#
# Диагноз: FUSE-демоны томов убиты, точки отдают "Transport endpoint is not
# connected" — из файловой системы не видны, но ядро их держит. Поэтому
# чистим по /proc/mounts (таблица ядра), а не по глобу /tmp.
#
# Запуск: sudo bash scripts/ops/cleanup_fuse.sh

set -u

[ "$(id -u)" -eq 0 ] || { echo "ОШИБКА: запускать через sudo" >&2; exit 1; }

log() { echo -e "\n\033[1;34m==> $*\033[0m"; }
glpi_mounts() { awk '$2 ~ /mount_glpi/ {print $2}' /proc/mounts; }

BEFORE=$(glpi_mounts | wc -l)
log "glpi-монтирований по таблице ядра: $BEFORE"

log "Останавливаю celery-worker и celery-beat"
systemctl stop celery-worker celery-beat
pkill -f glpi-net 2>/dev/null || true
sleep 2

log "Размонтирую по /proc/mounts (umount -l)"
FAILED=0
FIRST_ERR=""
while read -r m; do
    if ! umount -l "$m" 2>/dev/null; then
        FAILED=$((FAILED + 1))
        [ -z "$FIRST_ERR" ] && FIRST_ERR=$(umount -l "$m" 2>&1 | head -1)
    fi
done < <(glpi_mounts)

AFTER=$(glpi_mounts | wc -l)
echo "  было: $BEFORE, осталось: $AFTER, ошибок umount: $FAILED"
[ -n "$FIRST_ERR" ] && echo "  пример ошибки: $FIRST_ERR"

log "Убираю пустые остаточные директории /tmp/.mount_glpi-*"
REMOVED=0
for d in /tmp/.mount_glpi-*; do
    [ -d "$d" ] || continue
    rmdir "$d" 2>/dev/null && REMOVED=$((REMOVED + 1))
done
echo "  удалено: $REMOVED"

log "Запускаю celery-worker и celery-beat"
systemctl start celery-worker celery-beat
sleep 3
for s in celery-worker celery-beat; do
    systemctl is-active --quiet "$s" && echo "  ✓ $s" || echo "  ✗ $s НЕ ЗАПУСТИЛСЯ"
done

# ─── Контроль утечки: растёт ли счётчик при работающем опросе ───────────
log "Контроль утечки: замер через 60 секунд..."
T0=$(glpi_mounts | wc -l)
sleep 60
T1=$(glpi_mounts | wc -l)
echo "  было: $T0, стало: $T1"

log "ИТОГ"
echo "fuse всего: $(grep -c fuse /proc/mounts) (лимит: $(grep -E '^\s*mount_max' /etc/fuse.conf 2>/dev/null || echo 'default 1000'))"
if [ "$T1" -gt "$((T0 + 3))" ]; then
    echo "ВНИМАНИЕ: счётчик растёт — утечка продолжается, нужен разбор,"
    echo "почему опросы оставляют монтирования (таймауты? kill?)."
    echo "Собери примеры: journalctl -u celery-worker --since '10 min ago' | grep -iE 'timeout|kill|glpi' | tail -20"
else
    echo "Рост в пределах нормы (активные опросы). Чисто."
fi
