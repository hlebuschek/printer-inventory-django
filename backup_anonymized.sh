#!/bin/bash
# Обезличенный бэкап БД по cron — как обычный бэкап (pg_dump | gzip), но через manage.py anonymized_backup:
# организации, адреса, ФИО, email, IP, MAC, серийники заменены, пароли/токены удалены.
# Копию можно отдавать и крутить как угодно.
#
# cron (пример — после обычного бэкапа, раз в неделю в воскресенье в 04:00):
#   0 4 * * 0 /var/www/printer-inventory/backup_anonymized.sh
#
# Пользователю БД из .env (DB_USER) нужно право CREATEDB: команда делает временную копию базы.
#   sudo -u postgres psql -c "ALTER ROLE django_user CREATEDB;"

# Параметры
APP_DIR="${APP_DIR:-/var/www/printer-inventory}"
DB_NAME="${DB_NAME:-inventory_printer}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/postgresql}"
DATE=$(date +%Y_%m_%d)
RETENTION_DAYS=30  # Хранить бекапы 30 дней
LOG_FILE="${LOG_FILE:-/var/log/postgresql_backup.log}"
RUN_LOG="${RUN_LOG:-/var/log/postgresql_backup_anonymized.log}"  # подробный вывод команды
FILE="${DB_NAME}_anon_backup_${DATE}.sql.gz"

# Python из venv проекта
if [ -x "$APP_DIR/.venv/bin/python" ]; then
    PY="$APP_DIR/.venv/bin/python"
else
    PY="$APP_DIR/venv/bin/python"
fi

# Создать директорию если нет
mkdir -p $BACKUP_DIR

# Не запускать второй экземпляр, если прошлый ещё идёт
exec 9>/tmp/backup_anonymized.lock
if command -v flock >/dev/null && ! flock -n 9; then
    echo "$(date): Anonymized backup skipped - previous run still in progress" >> $LOG_FILE
    exit 0
fi

# Бекап: копия -> обезличивание -> проверка утечек -> .sql.gz
cd "$APP_DIR" || exit 1
if "$PY" manage.py anonymized_backup --output "$BACKUP_DIR/$FILE" >> "$RUN_LOG" 2>&1; then
    # Удалить старые бекапы (только после успешного)
    find $BACKUP_DIR -name "${DB_NAME}_anon_backup_*.sql.gz" -mtime +$RETENTION_DAYS -delete
    echo "$(date): Anonymized backup completed - $FILE" >> $LOG_FILE
else
    echo "$(date): Anonymized backup FAILED - see $RUN_LOG" >> $LOG_FILE
    exit 1
fi
