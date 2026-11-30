# inventory/tasks.py
import logging
from typing import Any, Dict, Optional

from celery import shared_task
from django.utils import timezone

from .models import InventoryTask, Printer
from .services import run_inventory_for_printer

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=2, default_retry_delay=30, priority=9, queue="high_priority")
def run_inventory_task_priority(
    self, printer_id: int, user_id: Optional[int] = None, xml_path: Optional[str] = None
) -> Dict[str, Any]:
    """
    Приоритетная задача опроса принтера (для пользовательских запросов).
    БЕЗ rate limiting через Redis - для 30 пользователей не нужно.
    """
    try:
        # Проверяем существование принтера
        try:
            printer = Printer.objects.get(pk=printer_id)
        except Printer.DoesNotExist:
            logger.error(f"Printer {printer_id} does not exist")
            return {"success": False, "error": f"Printer {printer_id} not found"}

        # Запускаем инвентаризацию
        logger.info(f"Starting PRIORITY inventory for printer {printer_id} " f"({printer.ip_address})")
        success, message = run_inventory_for_printer(printer_id, xml_path, triggered_by="manual")

        result = {
            "success": success,
            "message": message,
            "printer_id": printer_id,
            "printer_ip": printer.ip_address,
            "timestamp": timezone.now().isoformat(),
            "priority": True,
            "user_id": user_id,
        }

        logger.info(f"PRIORITY inventory completed for printer {printer_id}: " f"{'SUCCESS' if success else 'FAILED'}")
        return result

    except Exception as exc:
        logger.error(f"Error in priority inventory task for printer {printer_id}: {exc}", exc_info=True)

        # Повторяем задачу если не достигли лимита
        if self.request.retries < self.max_retries:
            logger.info(f"Retrying priority inventory for printer {printer_id}, " f"attempt {self.request.retries + 1}")
            raise self.retry(exc=exc, countdown=30)

        return {
            "success": False,
            "error": str(exc),
            "printer_id": printer_id,
            "timestamp": timezone.now().isoformat(),
            "priority": True,
        }


@shared_task(bind=True, max_retries=3, default_retry_delay=60, priority=1, queue="low_priority", ignore_result=True)
def run_inventory_task(self, printer_id: int, xml_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Обычная задача опроса принтера (для периодического демона).
    Низкий приоритет.
    Результаты не сохраняются в Redis (ignore_result=True) для экономии памяти.
    """
    try:
        # Проверяем существование принтера
        try:
            printer = Printer.objects.get(pk=printer_id)
        except Printer.DoesNotExist:
            logger.error(f"Printer {printer_id} does not exist")
            return {"success": False, "error": f"Printer {printer_id} not found"}

        # Запускаем инвентаризацию
        logger.info(f"Starting inventory for printer {printer_id} ({printer.ip_address})")
        success, message = run_inventory_for_printer(printer_id, xml_path, triggered_by="daemon")

        result = {
            "success": success,
            "message": message,
            "printer_id": printer_id,
            "printer_ip": printer.ip_address,
            "timestamp": timezone.now().isoformat(),
            "priority": False,
        }

        logger.info(f"Inventory completed for printer {printer_id}: " f"{'SUCCESS' if success else 'FAILED'}")
        return result

    except Exception as exc:
        logger.error(f"Error in inventory task for printer {printer_id}: {exc}", exc_info=True)

        # Повторяем задачу если не достигли лимита
        if self.request.retries < self.max_retries:
            logger.info(f"Retrying inventory for printer {printer_id}, " f"attempt {self.request.retries + 1}")
            raise self.retry(exc=exc, countdown=60 * (2**self.request.retries))

        return {
            "success": False,
            "error": str(exc),
            "printer_id": printer_id,
            "timestamp": timezone.now().isoformat(),
            "priority": False,
        }


@shared_task(bind=True, queue="daemon")
def inventory_daemon_task(self):
    """
    Периодическая задача для опроса всех принтеров.
    Запускает обычные (низкоприоритетные) задачи.

    ОПТИМИЗАЦИЯ:
    - Проверяет размер очереди перед добавлением новых задач
    - Фильтрует принтеры по активным организациям
    - Предотвращает переполнение очереди Redis
    """
    import os

    import redis

    from django.conf import settings

    logger.warning("=" * 80)
    logger.warning("STARTING INVENTORY DAEMON TASK")
    logger.warning(f"Task ID: {self.request.id}")
    logger.warning(f"Timestamp: {timezone.now()}")
    logger.warning("=" * 80)

    try:
        # Проверяем размер очереди в Redis
        max_queue_size = int(os.getenv("MAX_QUEUE_SIZE", "10000"))  # По умолчанию 10,000 задач

        try:
            # Используем настройки Redis напрямую
            redis_client = redis.StrictRedis(
                host=settings.REDIS_HOST, port=settings.REDIS_PORT, db=3, decode_responses=True  # Celery broker DB
            )

            current_queue_size = redis_client.llen("low_priority")
            logger.warning(f"Current low_priority queue size: {current_queue_size:,}")

            if current_queue_size > max_queue_size:
                logger.error(
                    f"⚠️  QUEUE OVERFLOW PROTECTION: "
                    f"Queue size ({current_queue_size:,}) exceeds limit ({max_queue_size:,}). "
                    f"Skipping this run to prevent Redis overflow."
                )
                return {
                    "success": False,
                    "error": f"Queue overflow: {current_queue_size:,} tasks pending",
                    "queue_size": current_queue_size,
                    "max_queue_size": max_queue_size,
                    "timestamp": timezone.now().isoformat(),
                }

        except Exception as redis_exc:
            logger.warning(f"Could not check Redis queue size (continuing anyway): {redis_exc}")
            current_queue_size = 0

        # Фильтруем принтеры:
        # 1. Только из активных организаций (если organization.active=True)
        # 2. Или принтеры без организации (для совместимости)
        from django.db.models import Q

        printers = (
            Printer.objects.filter(Q(organization__active=True) | Q(organization__isnull=True))
            .select_related("organization")
            .order_by("id")
        )

        total_count = printers.count()

        logger.warning(f"Found {total_count} printers in active organizations")

        # Логируем первые и последние ID для проверки
        if printers.exists():
            first_id = printers.first().id
            last_id = printers.last().id
            logger.warning(f"Printer IDs range: {first_id} to {last_id}")

        if not printers.exists():
            logger.warning("No printers found - exiting")
            return {"success": True, "message": "No printers to poll", "count": 0}

        # Запускаем задачи для каждого принтера
        task_ids = []
        failed_to_queue = []
        sample_ips = []

        for idx, printer in enumerate(printers, 1):
            try:
                # Используем обычную (низкоприоритетную) задачу
                task = run_inventory_task.apply_async(args=[printer.id], priority=1)
                task_ids.append(task.id)

                # Сохраняем примеры IP
                if len(sample_ips) < 20:
                    org_name = printer.organization.name if printer.organization else "No Org"
                    sample_ips.append(f"{printer.id}:{printer.ip_address} ({org_name})")

                # Логируем прогресс каждые 100 принтеров
                if idx % 100 == 0:
                    logger.warning(f"Progress: {idx}/{total_count} tasks queued")

            except Exception as e:
                logger.error(f"FAILED to queue task for printer {printer.id} ({printer.ip_address}): {e}")
                failed_to_queue.append(printer.id)

        logger.warning("=" * 80)
        logger.warning("DAEMON COMPLETED")
        logger.warning(f"Successfully queued: {len(task_ids)}/{total_count}")
        logger.warning(f"Failed to queue: {len(failed_to_queue)}")
        logger.warning(f"Queue size before: {current_queue_size:,}")
        logger.warning(f"Queue size after: ~{current_queue_size + len(task_ids):,}")

        if failed_to_queue:
            logger.error(f"Failed printer IDs: {failed_to_queue}")

        logger.warning(f"Sample queued (first 20): {sample_ips}")
        logger.warning("=" * 80)

        return {
            "success": True,
            "message": f"Queued {len(task_ids)}/{total_count} inventory tasks",
            "task_ids": task_ids[:10],
            "failed_ids": failed_to_queue,
            "total_printers": total_count,
            "queued_tasks": len(task_ids),
            "previous_queue_size": current_queue_size,
            "timestamp": timezone.now().isoformat(),
        }

    except Exception as exc:
        logger.error("=" * 80)
        logger.error(f"CRITICAL ERROR IN DAEMON TASK: {exc}", exc_info=True)
        logger.error("=" * 80)
        return {
            "success": False,
            "error": str(exc),
            "timestamp": timezone.now().isoformat(),
        }


@shared_task
def cleanup_queue_if_needed():
    """
    Задача для проверки и очистки переполненных очередей Celery.

    Если очередь превышает критический размер (MAX_QUEUE_SIZE * 2),
    удаляет старые задачи, оставляя только последние MAX_QUEUE_SIZE задач.

    ВАЖНО: Запускается перед inventory_daemon_task для предотвращения переполнения.
    """
    import os

    import redis

    from django.conf import settings

    try:
        max_queue_size = int(os.getenv("MAX_QUEUE_SIZE", "10000"))
        critical_size = max_queue_size * 2  # Критический порог

        # Используем настройки Redis напрямую
        redis_client = redis.StrictRedis(
            host=settings.REDIS_HOST,
            port=settings.REDIS_PORT,
            db=3,  # Celery broker DB
            decode_responses=False,  # Для работы с сырыми данными
        )

        queue_name = "low_priority"
        current_size = redis_client.llen(queue_name)

        logger.info(f"Queue {queue_name} size: {current_size:,} (critical threshold: {critical_size:,})")

        if current_size > critical_size:
            # Переполнение! Удаляем старые задачи
            logger.warning(
                f"⚠️  QUEUE CLEANUP TRIGGERED: " f"{queue_name} has {current_size:,} tasks (limit: {critical_size:,})"
            )

            # Удаляем задачи с начала очереди (старые), оставляя последние max_queue_size
            to_remove = current_size - max_queue_size

            logger.warning(f"Removing {to_remove:,} old tasks from queue...")

            for _ in range(to_remove):
                redis_client.lpop(queue_name)

            new_size = redis_client.llen(queue_name)
            logger.warning(f"✅ Queue cleanup completed: " f"removed {to_remove:,} tasks, new size: {new_size:,}")

            return {
                "success": True,
                "cleaned": True,
                "removed_tasks": to_remove,
                "queue_size_before": current_size,
                "queue_size_after": new_size,
                "timestamp": timezone.now().isoformat(),
            }
        else:
            logger.info(f"✓ Queue size OK ({current_size:,} < {critical_size:,})")
            return {
                "success": True,
                "cleaned": False,
                "queue_size": current_size,
                "timestamp": timezone.now().isoformat(),
            }

    except Exception as exc:
        logger.error(f"Error in queue cleanup: {exc}", exc_info=True)
        return {
            "success": False,
            "error": str(exc),
            "timestamp": timezone.now().isoformat(),
        }


@shared_task
def cleanup_old_inventory_data():
    """
    Задача для очистки старых данных инвентаризации (БД и Redis).

    Стратегия очистки:
    - Для данных старше 90 дней: оставляем только последнюю запись за каждый день для каждого принтера
    - Для данных младше 90 дней: храним всё (для детальной отладки)

    Это позволяет сохранить полную историю за годы при минимальном использовании места.
    """
    try:
        from datetime import timedelta

        import redis

        from django.db.models import Max
        from django.db.models.functions import TruncDate

        # 1. Умная очистка БД: оставляем последнюю запись за каждый день
        cutoff_date = timezone.now() - timedelta(days=90)

        # Находим ID последних записей за каждый день для каждого принтера
        # TruncDate обрезает timestamp до даты (без времени)
        tasks_to_keep = (
            InventoryTask.objects.filter(task_timestamp__lt=cutoff_date)
            .annotate(date=TruncDate("task_timestamp"))  # Группируем по дате
            .values("printer_id", "date")  # Для каждого принтера и даты
            .annotate(max_id=Max("id"))  # Находим ID последней записи
            .values_list("max_id", flat=True)
        )

        # Подсчитываем сколько записей удалим
        tasks_to_delete = InventoryTask.objects.filter(task_timestamp__lt=cutoff_date).exclude(
            id__in=list(tasks_to_keep)
        )
        deleted_count = tasks_to_delete.count()
        kept_count = len(tasks_to_keep)

        # Удаляем все старые записи, кроме последних за каждый день
        tasks_to_delete.delete()

        logger.info(
            f"Cleaned up {deleted_count} old inventory tasks from database "
            f"(kept {kept_count} records - one per day per printer)"
        )

        # 2. Очистка старых ключей Celery из Redis
        redis_deleted = 0
        try:
            # Получаем подключение к Redis для Celery (DB 3)
            from django.conf import settings

            redis_client = redis.StrictRedis(
                host=settings.CACHES["default"]["LOCATION"].split(":")[0].replace("redis://", ""),
                port=int(settings.CACHES["default"]["LOCATION"].split(":")[1].split("/")[0]),
                db=3,  # Celery broker/results DB
                decode_responses=True,
            )

            # Получаем все ключи результатов Celery
            cursor = 0
            while True:
                cursor, keys = redis_client.scan(cursor, match="celery-task-meta-*", count=100)

                if keys:
                    # Проверяем TTL и удаляем просроченные ключи
                    for key in keys:
                        ttl = redis_client.ttl(key)
                        # Если TTL = -1 (ключ без срока действия) или ключ просрочен
                        if ttl == -1 or ttl == -2:
                            redis_client.delete(key)
                            redis_deleted += 1

                if cursor == 0:
                    break

            logger.info(f"Cleaned up {redis_deleted} old Celery result keys from Redis")

        except Exception as redis_exc:
            logger.warning(f"Redis cleanup failed (non-critical): {redis_exc}")

        return {
            "success": True,
            "deleted_tasks": deleted_count,
            "kept_tasks": kept_count,
            "redis_keys_deleted": redis_deleted,
            "timestamp": timezone.now().isoformat(),
        }

    except Exception as exc:
        logger.error(f"Error in cleanup task: {exc}", exc_info=True)
        return {
            "success": False,
            "error": str(exc),
            "timestamp": timezone.now().isoformat(),
        }


# ──────────────────────────────────────────────────────────────────────────────
# СКАНИРОВАНИЕ СЕТЕЙ
# Своя очередь netscan со своим воркером: не ждёт за бэклогом опроса (low_priority
# бывает до 10 000 задач) и не делит воркер с daemon — ручной скан стартует сразу.
# ──────────────────────────────────────────────────────────────────────────────

NETSCAN_QUEUE = "netscan"


@shared_task(queue=NETSCAN_QUEUE, ignore_result=True)
def dispatch_due_network_scans():
    """Ставит в очередь сканирование включённых сетей, у которых подошёл интервал."""
    from .services_netscan import due_networks, start_run

    started = 0
    for network in due_networks():
        run = start_run(network)
        if run:
            scan_network_chunk_task.apply_async((run.id, 0), queue=NETSCAN_QUEUE)
            started += 1
    if started:
        logger.info(f"netscan: запущено сканирование {started} сетей")
    return started


@shared_task(queue=NETSCAN_QUEUE, ignore_result=True, soft_time_limit=60 * 12, time_limit=60 * 15)
def scan_network_chunk_task(run_id: int, index: int = 0):
    """Сканирует один кусок сети и ставит следующий; после последнего — подводит итог прогона."""
    from .models import NetworkScanRun
    from .services_netscan import finish_run, scan_chunk

    run = NetworkScanRun.objects.select_related("network").filter(pk=run_id).first()
    if not run or run.status != NetworkScanRun.RUNNING:
        return

    try:
        scan_chunk(run, index)
    except Exception as exc:
        logger.exception(f"netscan: ошибка куска {index} прогона {run_id}")
        NetworkScanRun.objects.filter(pk=run_id).update(error=f"{run.error}кусок {index}: {exc}\n"[-10000:])

    if index + 1 < run.chunks_total:
        scan_network_chunk_task.apply_async((run_id, index + 1), queue=NETSCAN_QUEUE)
    else:
        finish_run(run)


@shared_task(queue=NETSCAN_QUEUE, ignore_result=True, soft_time_limit=60 * 12, time_limit=60 * 15)
def check_network_glpi_task(network_id: int):
    """Сверяет с GLPI пачку найденных в сети устройств и ставит следующую, пока не проверены все."""
    from .models import ScanNetwork
    from .services_netscan_glpi import _finish, check_batch

    network = ScanNetwork.objects.filter(pk=network_id).first()
    if not network:
        return
    try:
        more = check_batch(network)
    except Exception as exc:
        logger.exception(f"netscan-glpi: ошибка сверки сети {network_id}")
        _finish(network, str(exc)[:2000])
        return
    if more:
        check_network_glpi_task.apply_async((network_id,), queue=NETSCAN_QUEUE)


@shared_task(queue=NETSCAN_QUEUE, ignore_result=True, soft_time_limit=60 * 12, time_limit=60 * 15)
def push_network_glpi_task(network_id: int, user_id: int = None):
    """Ставит на опрос в GLPI пачку найденных в сети устройств и ставит следующую, пока не обработаны все."""
    from django.contrib.auth import get_user_model

    from .models import ScanNetwork
    from .services_netscan_glpi_push import _finish_push, push_batch

    network = ScanNetwork.objects.filter(pk=network_id).first()
    if not network:
        return
    user = get_user_model().objects.filter(pk=user_id).first() if user_id else None
    try:
        more = push_batch(network, user)
    except Exception as exc:
        logger.exception(f"netscan→GLPI: ошибка постановки сети {network_id}")
        _finish_push(network, str(exc)[:2000])
        return
    if more:
        push_network_glpi_task.apply_async((network_id, user_id), queue=NETSCAN_QUEUE)


# ──────────────────────────────────────────────────────────────────────────────
# ПЕРЕЗАГРУЗКА ПРИНТЕРОВ С ЗАВИСШИМ SNMP
# Своя очередь printer_reboot и свой воркер на 1 процесс: Selenium тяжёлый, а перезагрузки
# по одной не перегружают сеть и проще разбирать по логу.
# ──────────────────────────────────────────────────────────────────────────────

REBOOT_QUEUE = "printer_reboot"


@shared_task(queue=REBOOT_QUEUE, ignore_result=True, soft_time_limit=60 * 5, time_limit=60 * 6)
def detect_hung_printers_task():
    """Раз в час: кто за сутки ни разу не ответил по SNMP, но отвечает по вебу."""
    from .services_reboot import detect_hung, set_detect_progress

    set_detect_progress(started_at=timezone.now().isoformat(), finished_at=None, error="")
    try:
        stats = detect_hung()
    except Exception as exc:
        logger.error(f"printer_reboot: поиск зависших упал: {exc}", exc_info=True)
        set_detect_progress(finished_at=timezone.now().isoformat(), error=str(exc))
        raise
    set_detect_progress(finished_at=timezone.now().isoformat(), stats=stats)
    return stats


@shared_task(queue=REBOOT_QUEUE, ignore_result=True)
def dispatch_night_reboots_task():
    """Каждые 10 минут в ночном окне: запланированные — в очередь перезагрузки."""
    from .services_reboot import take_due_reboots

    printer_ids = take_due_reboots()
    for printer_id in printer_ids:
        reboot_printer_task.apply_async((printer_id, "night"), queue=REBOOT_QUEUE)
    if printer_ids:
        logger.info(f"printer_reboot: в очередь перезагрузки {len(printer_ids)} принтеров")
    return len(printer_ids)


@shared_task(queue=REBOOT_QUEUE, ignore_result=True, soft_time_limit=60 * 4, time_limit=60 * 5)
def reboot_printer_task(printer_id: int, trigger: str = "night", user_id: Optional[int] = None):
    from django.conf import settings

    from .models import HungPrinter
    from .services_reboot import reboot_printer

    try:
        out = reboot_printer(printer_id, trigger=trigger, user_id=user_id)
    except Exception as exc:
        logger.error(f"printer_reboot: перезагрузка принтера {printer_id} упала: {exc}", exc_info=True)
        HungPrinter.objects.filter(printer_id=printer_id).update(
            state=HungPrinter.FAILED, message=f"Ошибка: {exc}"[:2000]
        )
        return {"result": "error", "message": str(exc)}

    if out.get("result") == "sent":
        wait = out["wait_minutes"] * 60
        # Внеочередной опрос после загрузки и проверка результата чуть позже (опрос идёт до 5 мин)
        run_inventory_task_priority.apply_async((printer_id,), countdown=wait)
        extra = int(getattr(settings, "REBOOT_VERIFY_EXTRA_MINUTES", 6)) * 60
        verify_reboot_task.apply_async((printer_id, out["log_id"]), countdown=wait + extra, queue=REBOOT_QUEUE)
    return out


@shared_task(queue=REBOOT_QUEUE, ignore_result=True)
def verify_reboot_task(printer_id: int, log_id: int):
    from .services_reboot import verify_after_reboot

    return verify_after_reboot(printer_id, log_id)
