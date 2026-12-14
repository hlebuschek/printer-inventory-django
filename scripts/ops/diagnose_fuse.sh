#!/usr/bin/env bash
# Диагностика затенённых FUSE-монтирований GLPI Agent + попытка освобождения
# через рестарт системного демона glpi-agent.
#
# Контекст: в mount-таблице ~1000 томов glpi-AppImage, но их директории в /tmp
# не видны и umount говорит "not mounted" — признак затенённых монтирований
# или томов в приватном namespace сервиса.
#
# Запуск: sudo bash scripts/ops/diagnose_fuse.sh

set -u

[ "$(id -u)" -eq 0 ] || { echo "ОШИБКА: запускать через sudo" >&2; exit 1; }

log() { echo -e "\n\033[1;34m==> $*\033[0m"; }

fuse_count() { grep -c fuse /proc/mounts; }

# ─── 1. Слои на /tmp ─────────────────────────────────────────────────────
log "Слои монтирования на /tmp (больше одной строки = есть затенение)"
findmnt /tmp || echo "  /tmp — не отдельная точка монтирования (часть корня)"

# ─── 2. Счётчики ─────────────────────────────────────────────────────────
log "Счётчики"
echo "fuse-монтирований всего:        $(fuse_count)"
echo "из них glpi (.mount_glpi):      $(awk '$2 ~ /mount_glpi/' /proc/mounts | wc -l)"
echo "директорий /tmp/.mount_glpi-*:  $(ls -d /tmp/.mount_glpi-* 2>/dev/null | wc -l)"

# ─── 3. Видны ли пути из mount-таблицы в файловой системе ────────────────
log "Проверка видимости точек из mount-таблицы"
VISIBLE=0
SHADOWED=0
while read -r mp; do
    if [ -d "$mp" ]; then VISIBLE=$((VISIBLE + 1)); else SHADOWED=$((SHADOWED + 1)); fi
done < <(awk '$2 ~ /mount_glpi/ {print $2}' /proc/mounts)
echo "видимых (директория есть):   $VISIBLE"
echo "затенённых (директории нет): $SHADOWED"

# ─── 4. Демон glpi-agent и PrivateTmp ────────────────────────────────────
log "Системный демон glpi-agent"
if systemctl list-unit-files glpi-agent.service >/dev/null 2>&1 \
   && systemctl status glpi-agent >/dev/null 2>&1; then
    systemctl status glpi-agent --no-pager | head -5
    GLPI_SVC=1
else
    echo "  сервис glpi-agent не найден; процессы демона:"
    ps aux | grep -E "glpi-agent.*daemon|glpi-agent: waiting" | grep -v grep || echo "  нет"
    GLPI_SVC=0
fi

log "PrivateTmp у сервисов"
for s in glpi-agent celery-worker celery-beat daphne; do
    echo "  $s: $(systemctl show "$s" -p PrivateTmp 2>/dev/null | cut -d= -f2 || echo '?')"
done

# ─── 5. Пробуем освободить тома рестартом glpi-agent ─────────────────────
BEFORE=$(fuse_count)
if [ "$GLPI_SVC" -eq 1 ]; then
    log "Рестарт glpi-agent (до: $BEFORE fuse-монтирований)"
    systemctl restart glpi-agent
    sleep 5
    AFTER=$(fuse_count)
    echo "после рестарта: $AFTER"
    if [ "$AFTER" -lt "$BEFORE" ]; then
        echo "  ✓ рестарт освободил $((BEFORE - AFTER)) монтирований"
    else
        echo "  рестарт ничего не освободил — тома держит не namespace демона"
    fi
else
    # демон без сервиса — убиваем процесс, systemd его не вернёт, поэтому только сообщаем
    log "Демон вне systemd — рестарт пропускаю (убивать вручную не рискую)"
fi

# ─── Вердикт ─────────────────────────────────────────────────────────────
log "ВЕРДИКТ"
FINAL=$(fuse_count)
echo "fuse-монтирований сейчас: $FINAL, лимит: $(grep -E '^\s*mount_max' /etc/fuse.conf 2>/dev/null || echo 'default 1000')"
if [ "$FINAL" -lt 100 ]; then
    echo "Чисто. Можно вернуть mount_max к разумному значению или оставить как есть."
else
    echo "Остались затенённые тома. Работе не мешают (лимит поднят)."
    echo "Начисто уберутся перезагрузкой сервера — планируй на удобное окно."
fi
