"""
Общая обработка ручной правки счётчиков строки месячного отчёта.

Вызывается после сохранения строки и веб-интерфейсом (views.api_update_counters), и админкой
(MonthlyReportAdmin.save_model), чтобы оба пути одинаково писали журнал, пересчитывали total_prints
и рассылали обновления по WebSocket.
"""

from __future__ import annotations

import logging
from typing import Dict, List, Optional, Tuple

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db.models import Avg, Count
from django.utils import timezone

from ..models import MonthlyReport
from . import recompute_for_report, recompute_group
from .audit_service import AuditService

logger = logging.getLogger(__name__)


def annotate_anomalies(reports, current_month, threshold=2000):
    """
    Аннотирует записи информацией об аномалиях печати
    Возвращает словарь {report_id: anomaly_info}

    Args:
        reports: Список объектов MonthlyReport
        current_month: Дата текущего месяца (date object)
        threshold: Порог превышения среднего для определения аномалии (по умолчанию 2000)

    Returns:
        dict: Словарь вида {report_id: anomaly_info_dict}
    """
    if not reports:
        return {}

    serial_numbers = [r.serial_number for r in reports if r.serial_number]

    if not serial_numbers:
        return {r.id: {"is_anomaly": False, "has_history": False} for r in reports}

    # Получаем средние значения для всех серийных номеров одним запросом
    averages = (
        MonthlyReport.objects.filter(serial_number__in=serial_numbers, month__lt=current_month)
        .values("serial_number")
        .annotate(avg_prints=Avg("total_prints"), month_count=Count("id"))
    )

    # Создаем словарь для быстрого поиска
    avg_dict = {}
    for item in averages:
        if item["month_count"] > 0:
            avg_dict[item["serial_number"]] = {"avg": item["avg_prints"], "count": item["month_count"]}

    # Вычисляем аномалию для каждого отчета
    result = {}
    for r in reports:
        # Проверка на отрицательное значение (сброс счётчика)
        is_negative = r.total_prints < 0

        if r.serial_number in avg_dict:
            avg_data = avg_dict[r.serial_number]
            avg = avg_data["avg"]
            difference = r.total_prints - avg

            # Аномалия = превышение среднего ИЛИ отрицательное значение
            is_excess = difference > threshold
            is_anomaly = is_excess or is_negative

            # Определяем тип аномалии
            if is_excess and is_negative:
                anomaly_type = "both"  # И превышение, и сброс (крайне редко)
            elif is_negative:
                anomaly_type = "negative"  # Сброс счётчика
            elif is_excess:
                anomaly_type = "excess"  # Превышение среднего
            else:
                anomaly_type = None

            result[r.id] = {
                "is_anomaly": is_anomaly,
                "anomaly_type": anomaly_type,
                "has_history": True,
                "average": round(avg, 0),
                "months_count": avg_data["count"],
                "difference": round(difference, 0),
                "percentage": round((difference / avg * 100), 1) if avg > 0 else 0,
                "threshold": threshold,
            }
        else:
            # Нет истории - проверяем только отрицательное значение
            result[r.id] = {
                "is_anomaly": is_negative,
                "anomaly_type": "negative" if is_negative else None,
                "has_history": False,
            }

    return result


def _group_totals(obj: MonthlyReport) -> List[dict]:
    """id и total_prints всех строк группы дублей obj (ключ — пара серийник+инв., как в recompute_group)."""
    sn = (obj.serial_number or "").strip()
    inv = (obj.inventory_number or "").strip()

    group_reports = []
    if sn or inv:
        qs = MonthlyReport.objects.filter(month=obj.month)
        if sn:
            qs = qs.filter(serial_number__iexact=sn)
        else:
            qs = qs.filter(inventory_number__iexact=inv)
        group_reports = [
            {"id": r["id"], "total_prints": r["total_prints"]}
            for r in qs.values("id", "total_prints", "serial_number", "inventory_number")
            if (r["serial_number"] or "").strip() == sn and (r["inventory_number"] or "").strip() == inv
        ]
    if not any(r["id"] == obj.id for r in group_reports):
        # Строка без ключей (или не найденная по ним) — её итог тоже надо разослать
        group_reports.append(MonthlyReport.objects.filter(pk=obj.pk).values("id", "total_prints").first())
    return group_reports


def _broadcast(obj: MonthlyReport, user, changes: Dict[str, Tuple], group_reports: List[dict]) -> None:
    channel_layer = get_channel_layer()
    room_group_name = f"monthly_report_{obj.month.year}_{obj.month.month:02d}"

    # Уведомление для каждого изменённого поля
    for field_name, (old_val, new_val) in changes.items():
        manual_field_name = None
        is_manual = False
        if field_name.endswith("_end"):
            manual_field_name = f"{field_name}_manual"
            is_manual = getattr(obj, manual_field_name, False)

        async_to_sync(channel_layer.group_send)(
            room_group_name,
            {
                "type": "counter_update",
                "report_id": obj.id,
                "field": field_name,
                "old_value": old_val,
                "new_value": new_val,
                "is_manual": is_manual,
                "manual_field": manual_field_name,
                "user_username": user.username,
                "user_full_name": user.get_full_name() or user.username,
                "timestamp": timezone.now().isoformat(),
            },
        )
    logger.info(f"WebSocket broadcast sent for {len(changes)} field changes in report {obj.id}")

    # Итоги всей группы — только если менялись end-поля (как раньше во view)
    end_fields_changed = any(field.endswith("_end") for field in changes)
    if end_fields_changed and group_reports:
        logger.info(f"Sending total_prints updates for {len(group_reports)} records in group")
        group_ids = [r["id"] for r in group_reports]
        group_objects = list(MonthlyReport.objects.filter(id__in=group_ids))
        group_anomaly_data = annotate_anomalies(group_objects, obj.month, threshold=2000)

        for report_data in group_reports:
            report_anomaly_info = group_anomaly_data.get(report_data["id"], {"is_anomaly": False, "has_history": False})
            async_to_sync(channel_layer.group_send)(
                room_group_name,
                {
                    "type": "total_prints_update",
                    "report_id": report_data["id"],
                    "total_prints": report_data["total_prints"],
                    "is_anomaly": report_anomaly_info.get("is_anomaly", False),
                    "anomaly_info": report_anomaly_info,
                },
            )


def finalize_counter_edit(
    obj: MonthlyReport,
    user,
    changes: Dict[str, Tuple],
    *,
    request=None,
    comment: str,
    change_source: str = "manual",
    old_group: Optional[Tuple] = None,
) -> List[dict]:
    """
    Всё, что должно произойти после сохранения ручной правки счётчиков строки:
    журнал (CounterChangeLog), пересчёт total_prints группы дублей, WebSocket-рассылка.

    changes — {поле: (старое, новое)} только реально изменённых счётчиков; флаги *_manual
    вызывающий ставит сам до сохранения. old_group — (month, serial, inventory) до правки, если ключи
    группы могли измениться (админка): тогда пересчитывается и группа, из которой строка ушла.
    Возвращает [{id, total_prints}] строк группы; obj перечитан из БД.
    """
    if changes:
        try:
            AuditService.log_multiple_changes(
                monthly_report=obj,
                user=user,
                changes=changes,
                request=request,
                change_source=change_source,
                comment=comment,
            )
        except Exception as e:
            # Не прерываем выполнение если аудит не сработал
            logger.error(f"Ошибка записи аудита: {e}")

    # пересчитываем только свою группу (и прежнюю, если строка из неё ушла)
    recompute_for_report(obj)
    if old_group and old_group != (obj.month, obj.serial_number, obj.inventory_number):
        recompute_group(*old_group)

    group_reports = _group_totals(obj)
    obj.refresh_from_db()

    if changes:
        try:
            _broadcast(obj, user, changes, group_reports)
        except Exception as e:
            # Не прерываем выполнение если WebSocket не сработал
            logger.error(f"Ошибка отправки WebSocket уведомления: {e}")

    return group_reports
