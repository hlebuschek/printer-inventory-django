#!/bin/bash

# Воркер для высокоприоритетных задач (пользовательские запросы)
celery -A printer_inventory worker \
    --queues=high_priority \
    --loglevel=INFO \
    --concurrency=4 \
    --max-tasks-per-child=100 \
    --hostname=worker_high@%h &

# Воркер для низкоприоритетных задач (периодические)
celery -A printer_inventory worker \
    --queues=low_priority \
    --loglevel=INFO \
    --concurrency=11 \
    --max-tasks-per-child=200 \
    --hostname=worker_low@%h &

# Воркер для интерактивных экспортов (Excel) — отдельная очередь,
# чтобы экспорт не ждал за бэклогом массового опроса в low_priority
celery -A printer_inventory worker \
    --queues=exports \
    --loglevel=INFO \
    --concurrency=2 \
    --max-tasks-per-child=100 \
    --hostname=worker_exports@%h &

# Воркер для сканирования сетей (glpi-netdiscovery по диапазонам) — своя очередь,
# чтобы скан не ждал за бэклогом опроса. 2 процесса = 2 сети параллельно.
celery -A printer_inventory worker \
    --queues=netscan \
    --loglevel=INFO \
    --concurrency=2 \
    --max-tasks-per-child=50 \
    --hostname=worker_netscan@%h &

# Воркер перезагрузки принтеров с зависшим SNMP (Selenium) — 1 процесс, перезагрузки по одной
celery -A printer_inventory worker \
    --queues=printer_reboot \
    --loglevel=INFO \
    --concurrency=1 \
    --max-tasks-per-child=50 \
    --hostname=worker_reboot@%h &

# Воркер для задач демона
celery -A printer_inventory worker \
    --queues=daemon \
    --loglevel=INFO \
    --concurrency=1 \
    --max-tasks-per-child=50 \
    --hostname=worker_daemon@%h &

# Celery Beat для периодических задач
celery -A printer_inventory beat --loglevel=INFO &

wait