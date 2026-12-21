#!/bin/sh
# Накладывает модифицированные MibSupport-модули (счётчики A3/A4, HP CDM)
# поверх установленного glpi-agent.
#
# Guard: перед заменой сверяем sha256 установленных апстрим-файлов со списком
# известных чистых версий (pristine.sha256).
# Если апстрим изменил какой-то из этих файлов — сборка падает: правки нужно
# пересмотреть вручную, а не молча затирать новый функционал.
set -eu

SRC_DIR="$(dirname "$0")/mibsupport"
DST_DIR="/usr/share/glpi-agent/lib/GLPI/Agent/SNMP/MibSupport"
PRISTINE="$(dirname "$0")/pristine.sha256"

[ -d "$DST_DIR" ] || { echo "ERROR: $DST_DIR not found — glpi-agent не установлен?" >&2; exit 1; }

fail=0
while read -r hash name; do
    [ -f "$SRC_DIR/$name" ] || { echo "ERROR: нет локального $name" >&2; exit 1; }
    installed="$DST_DIR/$name"
    if [ ! -f "$installed" ]; then
        echo "ERROR: $installed отсутствует в установленном агенте" >&2
        fail=1
        continue
    fi
    actual=$(sha256sum "$installed" | cut -d' ' -f1)
    if [ "$actual" != "$hash" ]; then
        echo "ERROR: апстрим изменил $name (sha256 $actual != ожидаемый $hash)." >&2
        echo "       Сравните новый файл с docker/glpi-agent/mibsupport/$name, перенесите правки" >&2
        echo "       и обновите pristine.sha256." >&2
        fail=1
    fi
done < "$PRISTINE"

[ "$fail" -eq 0 ] || exit 1

# HpCDM — новый модуль SNMP, а не автоматически загружаемый MibSupport.
cdm="$DST_DIR/../HpCDM.pm"
if [ -e "$cdm" ] || [ -L "$cdm" ]; then
    echo "ERROR: в агенте уже есть HpCDM.pm — проверьте совместимость" >&2
    exit 1
fi
install -m 0644 "$(dirname "$0")/HpCDM.pm" "$cdm"
while read -r hash name; do
    install -m 0644 "$SRC_DIR/$name" "$DST_DIR/$name"
    echo "patched: $name"
done < "$PRISTINE"
