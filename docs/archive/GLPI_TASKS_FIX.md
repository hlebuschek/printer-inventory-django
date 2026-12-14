# Исправление проблемы с застрявшими GLPI задачами в Celery

## Проблема

Задачи `check_all_devices_in_glpi` застревают в очереди `low_priority` и не выполняются, несмотря на то, что:
- Workers запущены и работают
- Команда `python manage.py sync_glpi` выполняется успешно
- Время выполнения (ETA) задач уже прошло

## Причина

В `printer_inventory/celery.py` задача `check_all_devices_in_glpi` не была явно импортирована, из-за чего workers не могли её обработать. Были импортированы только:

```python
from integrations.tasks import export_monthly_report_to_glpi  # noqa: F401
```

Но не были импортированы:
- `check_all_devices_in_glpi`
- `check_single_device_in_glpi`

## Решение

### 1. Исправление кода

Добавлен явный импорт всех задач из `integrations.tasks` в `printer_inventory/celery.py`:

```python
from integrations.tasks import (  # noqa: F401
    export_monthly_report_to_glpi,
    check_all_devices_in_glpi,
    check_single_device_in_glpi
)
```

### 2. Очистка застрявших задач

Создано два скрипта для очистки застрявших задач:

#### Вариант 1: Bash скрипт (быстрый)

```bash
scripts/glpi/cleanup_glpi_tasks.sh
```

#### Вариант 2: Python скрипт (рекомендуемый)

```bash
# Предварительный просмотр
python scripts/glpi/cleanup_glpi_tasks.py --dry-run

# Очистка
python scripts/glpi/cleanup_glpi_tasks.py
```

### 3. Перезапуск workers

После очистки задач необходимо перезапустить workers:

```bash
# Если используется systemd
sudo systemctl restart celery-worker*

# Или через start_workers.sh
./stop_workers.sh
./start_workers.sh
```

### 4. Проверка

После перезапуска проверьте:

```bash
# Проверка задач в очереди
scripts/glpi/find_glpi_tasks.sh

# Проверка workers
scripts/ops/diagnose_workers.sh

# Проверка логов
tail -f logs/celery.log | grep -i glpi
```

## Тестирование

### Быстрый запуск (рекомендуется)

Используйте удобный скрипт для запуска:

```bash
# Запуск с отображением прогресса (рекомендуется после релиза)
scripts/glpi/run_glpi_check.sh sync

# Запуск в фоне
scripts/glpi/run_glpi_check.sh async

# Проверка статуса
scripts/glpi/run_glpi_check.sh status TASK_ID
```

### Запуск через management команду

```bash
# Синхронный режим с прогресс-баром
python manage.py check_glpi --sync

# Асинхронный режим
python manage.py check_glpi

# Проверка статуса задачи
python manage.py check_glpi --status TASK_ID
```

### Ручной запуск через shell

```python
python manage.py shell
```

```python
from integrations.tasks import check_all_devices_in_glpi

# Запуск задачи в фоне
result = check_all_devices_in_glpi.delay()
print(f"Task ID: {result.id}")

# Проверка статуса
print(f"Status: {result.status}")

# Получение результата (ждет завершения)
print(result.get(timeout=300))
```

### Проверка расписания

Задача настроена на выполнение каждый день в 02:00:

```python
# settings.py
CELERY_BEAT_SCHEDULE = {
    'glpi-check-all-devices-daily': {
        'task': 'integrations.tasks.check_all_devices_in_glpi',
        'schedule': crontab(hour=2, minute=0),  # 02:00 каждый день
        'options': {
            'queue': 'high_priority',  # Высокий приоритет для быстрого выполнения
            'priority': 5
        }
    },
}
```

### Логирование и прогресс

Задача теперь выводит подробные логи:

- **Начало выполнения**: Banner с эмодзи и информацией о пользователе
- **Прогресс каждые 10 устройств**: Процент выполнения и статистика
- **Финальный отчет**: Время выполнения, итоговая статистика, детали конфликтов
- **Обновление состояния**: Через `self.update_state()` для отслеживания через Celery

Пример вывода в логах:

```
======================================================================
🚀 НАЧАЛО ПРОВЕРКИ УСТРОЙСТВ В GLPI
======================================================================
✓ Используется пользователь: glpi_sync
📊 Найдено устройств для проверки: 150
----------------------------------------------------------------------
📈 Прогресс: 10/150 (6%) | Найдено: 8, Конфликтов: 0, Не найдено: 2, Ошибок: 0
📈 Прогресс: 20/150 (13%) | Найдено: 16, Конфликтов: 1, Не найдено: 3, Ошибок: 0
...
======================================================================
✅ ПРОВЕРКА ЗАВЕРШЕНА
======================================================================
⏱️  Время выполнения: 45.3с (0.8м)
📊 Проверено устройств: 150/150
✓  Найдено (1 карточка): 140
⚠️  Конфликты (>1 карточки): 3
❌ Не найдено в GLPI: 5
❗ Ошибок при проверке: 2
----------------------------------------------------------------------
⚠️  ОБНАРУЖЕНО 3 КОНФЛИКТОВ:
  • Device #12 (ABC123): 2 карточек в GLPI - IDs: [456, 789]
  • Device #45 (XYZ789): 3 карточек в GLPI - IDs: [111, 222, 333]
======================================================================
```

## Профилактика

### Регулярный мониторинг

Добавьте в cron проверку застрявших задач:

```bash
# Каждые 6 часов
0 */6 * * * cd /path/to/project && scripts/glpi/find_glpi_tasks.sh >> logs/glpi_tasks_monitor.log 2>&1
```

### Алерты

Настройте алерты в вашей системе мониторинга:
- Количество задач в очереди > 15000
- Задачи с `retries > 2`
- Задачи с истекшим ETA

## Дополнительная информация

### Структура задачи

```python
@shared_task(bind=True, max_retries=3)
def check_all_devices_in_glpi(self):
    """
    Ежедневная задача: проверяет все устройства в GLPI.

    - Получает все устройства с серийными номерами
    - Проверяет каждое устройство через GLPI API
    - Сохраняет результаты в модель GLPISync
    - В случае ошибки делает retry с экспоненциальной задержкой
    """
```

### Retry политика

- **max_retries**: 3
- **Задержка**: экспоненциальная
  - 1-я попытка: сразу
  - 2-я попытка: через 5 минут (300s)
  - 3-я попытка: через 20 минут (1200s)
  - 4-я попытка: через 80 минут (4800s)

### Логирование

Задача логирует:
- Начало выполнения: `"Starting daily GLPI check for all devices"`
- Количество устройств: `"Found {N} devices to check"`
- Конфликты: `"Found {N} devices with conflicts"`
- Ошибки: `"Fatal error in GLPI check task: {exc}"`

Логи можно посмотреть в:
- Django logs: `tail -f logs/django.log`
- Celery logs: `tail -f logs/celery.log`

## Связанные файлы

### Код задач
- `printer_inventory/celery.py` - конфигурация Celery, явный импорт задач
- `integrations/tasks.py` - определение задач с улучшенным логированием
- `integrations/glpi/services.py` - бизнес-логика GLPI
- `integrations/glpi/client.py` - GLPI API клиент
- `integrations/models.py` - модель GLPISync

### Настройки
- `printer_inventory/settings.py` - настройки расписания и маршрутизации:
  - `CELERY_BEAT_SCHEDULE` - расписание задач
  - `CELERY_TASK_ROUTES` - маршрутизация по очередям (high_priority)

### Утилиты
- `integrations/management/commands/check_glpi.py` - management команда с прогресс-баром
- `scripts/glpi/run_glpi_check.sh` - быстрый запуск проверки
- `scripts/glpi/cleanup_glpi_tasks.py` - очистка застрявших задач
- `scripts/glpi/cleanup_glpi_tasks.sh` - альтернативный скрипт очистки

## Изменения (Changelog)

### v2.0 - Улучшенное логирование и приоритеты

**Изменено:**
- ✅ Задачи GLPI теперь идут в очередь `high_priority` для быстрого выполнения
- ✅ Добавлено подробное логирование с эмодзи и прогресс-баром
- ✅ Логирование каждые 10 устройств
- ✅ Отслеживание прогресса через `self.update_state()`
- ✅ Финальный отчет с временем выполнения и детальной статистикой

**Добавлено:**
- ➕ Management команда `python manage.py check_glpi` с поддержкой:
  - `--sync` - синхронный режим с прогресс-баром
  - `--status TASK_ID` - проверка статуса задачи
- ➕ Скрипт `scripts/glpi/run_glpi_check.sh` для быстрого запуска
- ➕ Подробное логирование конфликтов и ошибок

**Файлы:**
- `printer_inventory/settings.py`: изменена очередь на `high_priority`
- `integrations/tasks.py`: улучшено логирование
- `integrations/management/commands/check_glpi.py`: новая команда
- `scripts/glpi/run_glpi_check.sh`: новый скрипт

### v1.0 - Исправление регистрации задач

**Проблема:**
- Задачи застревали в очереди из-за отсутствия явного импорта

**Решение:**
- ✅ Добавлен явный импорт всех задач в `printer_inventory/celery.py`
- ➕ Созданы скрипты для очистки застрявших задач

**Файлы:**
- `printer_inventory/celery.py`: добавлен импорт
- `scripts/glpi/cleanup_glpi_tasks.py`: новый скрипт
- `scripts/glpi/cleanup_glpi_tasks.sh`: новый скрипт

## Контакты

При возникновении проблем:
1. Проверьте логи workers: `journalctl -u celery-worker* -n 100`
2. Запустите проверку вручную: `scripts/glpi/run_glpi_check.sh sync`
3. Проверьте подключение к GLPI: `python manage.py sync_glpi --limit 1 --force`
4. Проверьте Redis: `redis-cli -n 3 INFO`
5. Проверьте логи Celery: `tail -f logs/celery.log | grep -i glpi`
