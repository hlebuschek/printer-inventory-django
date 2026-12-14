# ИСПРАВЛЕНИЕ: Worker для low_priority не запущен

## 🔴 Проблема

**Симптомы:**
- Очередь `low_priority` растёт: 9,919 → 19,334+ задач
- Workers для `high_priority` и `daemon` работают
- **Worker для `low_priority` отсутствует!**

## 📊 Диагностика (на production сервере)

```bash
cd /var/www/printer-inventory
source .venv/bin/activate

# Проверка запущенных workers
ps aux | grep "celery.*worker.*low_priority" | grep -v grep

# Если пусто - worker НЕ ЗАПУЩЕН!
```

Или используйте скрипт диагностики:

```bash
scripts/ops/diagnose_workers.sh
```

## 🚀 Решение 1: Быстрый запуск (5 минут)

**Запустите только low_priority worker, не трогая остальные:**

```bash
cd /var/www/printer-inventory
source .venv/bin/activate

scripts/ops/start_low_priority_worker.sh
```

Скрипт:
- ✅ Проверит не запущен ли уже
- ✅ Запустит worker с правильными параметрами
- ✅ Покажет статус и логи

**Мониторинг:**

```bash
# Смотреть как очередь уменьшается
watch -n 5 'redis-cli -n 3 LLEN low_priority'

# Логи worker'а
tail -f logs/celery_low.log
```

**Ожидаемый результат:**
- Очередь начнёт **УМЕНЬШАТЬСЯ**
- В логах будут появляться сообщения о выполнении задач

---

## 🚀 Решение 2: Полный перезапуск (10 минут)

**Если у вас слишком много процессов (40+), лучше перезапустить всё:**

```bash
cd /var/www/printer-inventory
source .venv/bin/activate

# 1. Остановить все Celery процессы
pkill -f celery

# Подождать завершения
sleep 5

# Проверить что все остановлены
ps aux | grep celery | grep -v grep

# Если остались - принудительное завершение
pkill -9 -f celery

# 2. Запустить всё заново
nohup ./start_workers.sh > logs/celery.log 2>&1 &

# 3. Проверить что запустились ВСЕ workers
sleep 3
scripts/ops/diagnose_workers.sh
```

**Должно быть запущено:**
- `high_priority`: 4+ процессов (concurrency=4)
- `low_priority`: 2+ процессов (concurrency=2) ← **ВАЖНО!**
- `daemon`: 1+ процессов (concurrency=1)
- `beat`: 1 процесс

---

## 🔍 Проверка причины падения

**Если low_priority worker постоянно падает, проверьте логи:**

```bash
# Ошибки при запуске
grep -i error logs/celery_low.log | tail -20

# Ошибки в основном логе
grep -i "low_priority" logs/celery.log | tail -20

# Системные логи (если используется systemd)
journalctl -u celery-worker-low -n 50
```

**Частые причины падения:**

1. **Ошибки импорта** - проверьте что все зависимости установлены:
   ```bash
   pip install -r requirements.txt
   pip install -r requirements/daphne-requirements.txt
   ```

2. **Недостаточно памяти** - проверьте `free -h`

3. **Ошибки в задачах** - посмотрите traceback в логах

4. **Неправильные права на файлы** - worker должен запускаться от `www-data`:
   ```bash
   chown -R www-data:www-data /var/www/printer-inventory
   ```

---

## 📈 Мониторинг после запуска

### Проверка скорости обработки (5 минут):

```bash
# Запишите размер очереди
BEFORE=$(redis-cli -n 3 LLEN low_priority)
echo "Очередь: $BEFORE"

# Подождите 5 минут
sleep 300

# Проверьте снова
AFTER=$(redis-cli -n 3 LLEN low_priority)
PROCESSED=$((BEFORE - AFTER))

echo "Было: $BEFORE"
echo "Стало: $AFTER"
echo "Обработано: $PROCESSED задач за 5 минут"
echo "Скорость: $(($PROCESSED / 5)) задач/мин"
```

**Нормальная скорость обработки:**
- ~10-50 задач/минуту (зависит от принтеров)

**Если скорость обработки низкая:**
- Увеличьте `concurrency` с 2 до 4 в `start_workers.sh`
- Перезапустите workers

---

## 🛠 Долгосрочное решение: systemd

**Настройте автоперезапуск через systemd:**

### 1. Создайте файл `/etc/systemd/system/celery-worker-low.service`:

```ini
[Unit]
Description=Celery Worker (Low Priority Queue)
After=network.target redis.service

[Service]
Type=forking
User=www-data
Group=www-data
WorkingDirectory=/var/www/printer-inventory
Environment="PATH=/var/www/printer-inventory/.venv/bin"

ExecStart=/var/www/printer-inventory/.venv/bin/celery \
    -A printer_inventory worker \
    --queues=low_priority \
    --loglevel=INFO \
    --concurrency=2 \
    --max-tasks-per-child=200 \
    --hostname=worker_low@%%h \
    --pidfile=/var/run/celery/worker_low.pid \
    --logfile=/var/www/printer-inventory/logs/celery_low.log \
    --detach

Restart=always
RestartSec=10
StandardOutput=syslog
StandardError=syslog
SyslogIdentifier=celery-worker-low

[Install]
WantedBy=multi-user.target
```

### 2. Активируйте сервис:

```bash
# Создайте папку для PID файлов
sudo mkdir -p /var/run/celery
sudo chown www-data:www-data /var/run/celery

# Перезагрузите systemd
sudo systemctl daemon-reload

# Включите автозапуск
sudo systemctl enable celery-worker-low

# Запустите сервис
sudo systemctl start celery-worker-low

# Проверьте статус
sudo systemctl status celery-worker-low

# Логи
sudo journalctl -u celery-worker-low -f
```

**Преимущества:**
- ✅ Автоперезапуск при падении
- ✅ Автозапуск при перезагрузке сервера
- ✅ Централизованные логи через journald
- ✅ Контроль через `systemctl`

---

## 📋 Чеклист после исправления

- [ ] Worker для `low_priority` запущен
- [ ] Очередь начала уменьшаться
- [ ] Скорость обработки нормальная (10+ задач/мин)
- [ ] Логи не показывают ошибок
- [ ] Настроен systemd для автоперезапуска (опционально)
- [ ] Добавлен мониторинг (Grafana, Prometheus, etc.)

---

## ❓ FAQ

**Q: Почему worker для low_priority не запустился из start_workers.sh?**

A: Возможные причины:
1. Ошибка при запуске (см. логи)
2. Недостаточно ресурсов
3. Используется старая версия скрипта
4. Worker упал после запуска

**Q: Сколько процессов должно быть для low_priority?**

A: Минимум 2 (из-за `--concurrency=2`), обычно 2-3 процесса.

**Q: Можно ли увеличить concurrency?**

A: Да! В `start_workers.sh` измените:
```bash
--concurrency=4  # было 2
```

**Q: Как проверить что worker обрабатывает задачи?**

A: Смотрите логи:
```bash
tail -f logs/celery_low.log | grep "Task.*succeeded"
```

**Q: Очередь всё равно растёт, что делать?**

A:
1. Увеличьте concurrency до 4
2. Снизьте частоту daemon (каждые 2 часа вместо 1)
3. Увеличьте MAX_QUEUE_SIZE для более агрессивной очистки
4. Добавьте больше workers (запустите start_workers.sh дважды с разными hostname)

---

## 📞 Поддержка

При проблемах предоставьте:
1. Вывод `scripts/ops/diagnose_workers.sh`
2. Логи: `logs/celery_low.log` (последние 100 строк)
3. Размер очереди: `redis-cli -n 3 LLEN low_priority`
4. Вывод: `ps aux | grep celery | grep -v grep`
