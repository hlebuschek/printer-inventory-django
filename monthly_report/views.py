from __future__ import annotations

import calendar
import json
import logging
import re
import time
from datetime import date, datetime

from asgiref.sync import async_to_sync

from channels.layers import get_channel_layer
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.cache import cache
from django.db.models import Count, OuterRef, Q, Subquery
from django.db.models.functions import TruncMonth
from django.http import HttpResponseBadRequest, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods, require_POST
from printer_inventory.filter_params import filter_params
from django.views.generic import ListView

from .forms import ContractDeviceMismatchError, ExcelUploadForm, UnknownOrganizationsError
from .models import CounterChangeLog, MonthControl, MonthlyReport
from .models_modelspec import SerialEditOverride
from .services import recompute_for_report
from .services.audit_service import AuditService
from .specs import (
    allowed_counter_fields,
    clear_serial_override_cache,
    get_serial_override,
    get_spec_for_model_name,
    is_auto_locked,
    prefetch_spec_caches,
)
from .api_docs_decorators import (
    api_change_history_schema,
    api_delete_month_schema,
    api_device_report_schema,
    api_glpi_export_status_schema,
    api_month_changes_list_schema,
    api_month_detail_schema,
    api_month_diff_schema,
    api_month_users_stats_schema,
    api_months_list_schema,
    api_reset_manual_flag_schema,
    api_start_glpi_export_schema,
    api_sync_from_inventory_schema,
    api_toggle_auto_sync_schema,
    api_toggle_month_published_schema,
    api_toggle_serial_override_schema,
    api_update_counters_schema,
)

logger = logging.getLogger(__name__)


def _would_be_auto_locked(report, spec):
    """
    Проверяет, был бы отчёт автозаблокирован для обычного пользователя
    (без учёта прав override_auto_lock и SerialEditOverride).
    Используется для определения, показывать ли кнопку toggle override.
    """
    from datetime import timedelta

    from django.conf import settings

    # Если модель разрешает ручное редактирование — не блокируется
    if spec and spec.allow_manual_edit:
        return False

    freshness_days = getattr(settings, "AUTO_LOCK_FRESHNESS_DAYS", 7)
    if not report.inventory_last_ok:
        return False

    age = timezone.now() - report.inventory_last_ok
    if age > timedelta(days=freshness_days):
        return False

    has_auto = any(
        [
            report.a4_bw_end_auto,
            report.a4_color_end_auto,
            report.a3_bw_end_auto,
            report.a3_color_end_auto,
        ]
    )
    return has_auto


COUNTER_FIELDS = {
    "a4_bw_start",
    "a4_bw_end",
    "a4_color_start",
    "a4_color_end",
    "a3_bw_start",
    "a3_bw_end",
    "a3_color_start",
    "a3_color_end",
}


def _to_int(x):
    """Безопасное преобразование в int с валидацией"""
    try:
        if x in (None, ""):
            return 0
        # Удаляем пробелы и проверяем на валидность
        s = str(x).strip().replace(" ", "")

        # Проверяем что строка содержит только цифры
        if not s.isdigit():
            raise ValueError(f"Недопустимые символы в значении: {x}")

        num = int(s)

        # Ограничиваем максимальное значение (100 миллионов)
        MAX_VALUE = 100_000_000
        if num > MAX_VALUE:
            raise ValueError(f"Слишком большое значение: {num} (максимум {MAX_VALUE})")

        return num
    except ValueError:
        # Пробрасываем ошибку валидации выше
        raise
    except Exception:
        return 0


def _get_duplicate_groups(month_dt):
    """
    Возвращает группы дублирующихся серийников с позициями строк.
    Результат: {(serial, inventory): [(report_id, position), ...]}
    """
    from collections import defaultdict

    reports = (
        MonthlyReport.objects.filter(month=month_dt)
        .values("id", "serial_number", "inventory_number", "order_number")
        .order_by("order_number", "id")
    )

    groups = defaultdict(list)
    for r in reports:
        sn = (r["serial_number"] or "").strip()
        inv = (r["inventory_number"] or "").strip()
        if not sn and not inv:
            continue
        groups[(sn, inv)].append(r)

    # Оставляем только группы с дублями и определяем позиции
    result = {}
    for key, reports_list in groups.items():
        if len(reports_list) >= 2:
            # Сортируем по order_number и id для стабильного порядка
            sorted_reports = sorted(reports_list, key=lambda x: (x["order_number"], x["id"]))
            result[key] = [(r["id"], pos) for pos, r in enumerate(sorted_reports)]

    return result


class MonthListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """
    Список месяцев с отчетами (Vue.js компонент).
    Данные загружаются через API endpoint api_months_list.
    """

    template_name = "monthly_report/month_list_vue.html"
    context_object_name = "months"
    permission_required = "monthly_report.access_monthly_report"
    # raise_exception = False - редиректим на LOGIN_URL вместо 403

    def get_queryset(self):
        # Возвращаем пустой queryset, так как данные загружаются через API
        return MonthlyReport.objects.none()

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        # Vue компонент загружает данные самостоятельно через API
        return ctx


def _month_page_state(user, month_date):
    """
    Статус месяца и права пользователя для страницы месяца.
    Отдаётся и в HTML страницы (data-initial-data), и в api_month_detail: кнопки и плашки, зависящие от них,
    рисуются сразу, а не после загрузки таблицы (иначе таблица прыгает вниз).
    """
    mc = MonthControl.objects.filter(month=month_date).first()
    return {
        "is_editable": bool(mc and mc.edit_until and timezone.now() < mc.edit_until),
        "edit_until": timezone.localtime(mc.edit_until).strftime("%d.%m %H:%M") if (mc and mc.edit_until) else None,
        "auto_sync_enabled": mc.auto_sync_enabled if mc else True,
        "is_published": mc.is_published if mc else False,
        "permissions": {
            "edit_counters_start": user.has_perm("monthly_report.edit_counters_start"),
            "edit_counters_end": user.has_perm("monthly_report.edit_counters_end"),
            "sync_from_inventory": user.has_perm("monthly_report.sync_from_inventory"),
            "can_manage_months": user.has_perm("monthly_report.can_manage_month_visibility"),
            "override_auto_lock": user.has_perm("monthly_report.override_auto_lock"),
            "view_change_history": user.has_perm("monthly_report.view_change_history"),
        },
    }


class MonthDetailView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """
    Детальная страница месяца с отчетами (Vue.js компонент).
    Данные загружаются через API endpoint api_month_detail.
    """

    template_name = "monthly_report/month_detail_vue.html"
    context_object_name = "reports"
    permission_required = "monthly_report.access_monthly_report"
    # raise_exception = False - редиректим на LOGIN_URL вместо 403
    paginate_by = 100

    PER_CHOICES = [100, 200, 500, 1000, 2000, 5000]
    DEFAULT_PER = 100

    def dispatch(self, request, *args, **kwargs):
        """Проверяем, опубликован ли месяц для обычных пользователей"""
        from datetime import date

        from django.http import HttpResponseForbidden

        # Получаем дату месяца
        y, m = self._month_tuple()
        month_date = date(y, m, 1)

        # Проверяем права на управление видимостью месяцев
        can_manage_months = request.user.has_perm("monthly_report.can_manage_month_visibility")

        # Если нет прав на управление видимостью, проверяем публикацию
        if not can_manage_months:
            month_control = MonthControl.objects.filter(month=month_date).first()
            is_published = month_control.is_published if month_control else False

            if not is_published:
                return HttpResponseForbidden("Этот месяц еще не опубликован. Обратитесь к администратору.")

        return super().dispatch(request, *args, **kwargs)

    FILTER_MAP = {
        "org": "organization__icontains",
        "branch": "branch__icontains",
        "city": "city__icontains",
        "address": "address__icontains",
        "model": "equipment_model__icontains",
        "serial": "serial_number__icontains",
        "inv": "inventory_number__icontains",
        "num": None,
    }

    SORT_MAP = {
        "org": "organization",
        "branch": "branch",
        "city": "city",
        "address": "address",
        "model": "equipment_model",
        "serial": "serial_number",
        "inv": "inventory_number",
        "total": "total_prints",
        "k1": "k1",
        "k2": "k2",
        "A": "normative_availability",
        "D": "actual_downtime",
        "L": "non_overdue_requests",
        "W": "total_requests",
        "num": "order_number",
    }

    def get_paginate_by(self, queryset):
        per = self.request.GET.get("per", "").strip()
        if per == "all":
            return None
        try:
            per_i = int(per)
            if per_i in self.PER_CHOICES:
                return per_i
        except (TypeError, ValueError):
            pass
        return self.DEFAULT_PER

    def _month_tuple(self):
        # Поддержка как нового формата (year, month отдельно), так и старого (month='2025-11')
        if "year" in self.kwargs and "month" in self.kwargs:
            return int(self.kwargs["year"]), int(self.kwargs["month"])
        else:
            # Старый формат для совместимости
            y, m = self.kwargs["month"].split("-")
            return int(y), int(m)

    def get_queryset(self):
        # Возвращаем пустой queryset, так как данные загружаются через API
        return MonthlyReport.objects.none()

    def get_context_data(self, **kwargs):
        # НЕ вызываем super() чтобы избежать проблем с пустым queryset
        y, m = self._month_tuple()

        context = {
            "year": y,
            "month": m,
            "month_str": f"{y:04d}-{m:02d}",
            # Статус месяца и права - сразу в HTML, чтобы кнопки не появлялись после загрузки таблицы
            "initial_data_json": json.dumps(_month_page_state(self.request.user, date(y, m, 1)), ensure_ascii=False),
        }

        return context

    # Сохраняем старую реализацию для совместимости (если понадобится)
    def get_queryset_old(self):
        import re

        y, m = self._month_tuple()
        qs = MonthlyReport.objects.filter(month__year=y, month__month=m)

        # Общий поиск
        q = self.request.GET.get("q", "").strip()
        if q:
            qs = qs.filter(
                Q(organization__icontains=q)
                | Q(branch__icontains=q)
                | Q(city__icontains=q)
                | Q(address__icontains=q)
                | Q(equipment_model__icontains=q)
                | Q(serial_number__icontains=q)
                | Q(inventory_number__icontains=q)
            )

        # Фильтры по полям с поддержкой множественного выбора
        filter_fields = {
            "org": "organization",
            "branch": "branch",
            "city": "city",
            "address": "address",
            "model": "equipment_model",
            "serial": "serial_number",
            "inv": "inventory_number",
        }

        for param_key, field_name in filter_fields.items():
            multi_value = self.request.GET.get(f"{param_key}__in", "").strip()
            single_value = self.request.GET.get(param_key, "").strip()

            if multi_value:
                # Используем || как разделитель для множественного выбора
                values = [v.strip() for v in multi_value.split("||") if v.strip()]

                if values:
                    q_objects = []
                    for value in values:
                        # Нормализуем пробелы
                        normalized = " ".join(value.split())
                        q_objects.append(Q(**{f"{field_name}__iexact": normalized}))

                    if q_objects:
                        combined_q = q_objects[0]
                        for q_obj in q_objects[1:]:
                            combined_q |= q_obj
                        qs = qs.filter(combined_q)
            elif single_value:
                # Одиночное значение - частичное совпадение
                qs = qs.filter(**{f"{field_name}__icontains": single_value})

        # Специальная обработка для поля "num" (номер по порядку)
        num_value = self.request.GET.get("num__in") or self.request.GET.get("num", "")
        num_value = num_value.strip()

        if num_value:
            if "," in num_value:
                # Множественный выбор номеров
                try:
                    nums = [int(v.strip()) for v in num_value.split(",") if v.strip().isdigit()]
                    if nums:
                        qs = qs.filter(order_number__in=nums)
                except (ValueError, TypeError):
                    pass
            else:
                # Одиночное значение или диапазон
                if re.fullmatch(r"\d+", num_value):
                    qs = qs.filter(order_number=int(num_value))
                elif re.fullmatch(r"\d+\s*-\s*\d+", num_value):
                    a, b = [int(x) for x in re.split(r"\s*-\s*", num_value)]
                    if a > b:
                        a, b = b, a
                    qs = qs.filter(order_number__gte=a, order_number__lte=b)
                else:
                    nums = [int(n) for n in re.findall(r"\d+", num_value)]
                    if nums:
                        qs = qs.filter(order_number__in=nums)

        # Сортировка
        sort = self.request.GET.get("sort", "").strip()
        if sort:
            desc = sort.startswith("-")
            key = sort[1:] if desc else sort
            field = self.SORT_MAP.get(key)
            if field:
                qs = qs.order_by(("-" if desc else "") + field)
        else:
            qs = qs.order_by("order_number", "organization", "city", "equipment_model", "serial_number")

        if self.request.GET.get("anomalies") == "1":
            # Получаем текущий месяц для расчета аномалий
            from datetime import date

            month_dt = date(y, m, 1)

            # Аннотируем средними значениями за предыдущие месяцы
            from django.db.models import Avg, F

            # Подзапрос для получения среднего количества отпечатков
            avg_subquery = (
                MonthlyReport.objects.filter(serial_number=OuterRef("serial_number"), month__lt=month_dt)
                .values("serial_number")
                .annotate(avg=Avg("total_prints"))
                .values("avg")
            )

            # Аннотируем queryset средними значениями
            qs = qs.annotate(historical_avg=Subquery(avg_subquery))

            # Фильтруем только аномалии (превышение > 2000)
            THRESHOLD = 2000
            qs = qs.filter(historical_avg__isnull=False, total_prints__gt=F("historical_avg") + THRESHOLD)

        return qs


@login_required
@api_sync_from_inventory_schema
@require_POST
def api_sync_from_inventory(request, year: int, month: int):
    """
    API для синхронизации данных с inventory.
    """
    if not request.user.has_perm("monthly_report.sync_from_inventory"):
        return JsonResponse({"ok": False, "error": "Нет права: monthly_report.sync_from_inventory"}, status=403)

    month_date = date(int(year), int(month), 1)
    mc = MonthControl.objects.filter(month=month_date).first()
    if not (mc and mc.edit_until and timezone.now() < mc.edit_until):
        return JsonResponse({"ok": False, "error": "Отчёт закрыт"}, status=403)

    # Проверяем флаг автосинхронизации
    if not mc.auto_sync_enabled:
        return JsonResponse(
            {
                "ok": False,
                "error": "Автосинхронизация отключена для данного месяца. "
                "Включите автосинхронизацию в настройках месяца для обновления данных.",
                "auto_sync_disabled": True,
            },
            status=403,
        )

    try:
        from .services_inventory_sync import sync_month_from_inventory

        result = sync_month_from_inventory(month_date, only_empty=True) or {}
        result.setdefault("ok", True)
        return JsonResponse(result)
    except Exception as e:
        logger.exception(f"Ошибка синхронизации: {e}")
        return JsonResponse({"ok": False, "error": str(e)}, status=500)


@permission_required("monthly_report.upload_monthly_report", raise_exception=True)
def upload_excel(request):
    """
    Загрузка Excel с аудитом массовой операции
    """
    if request.method == "POST":
        form = ExcelUploadForm(request.POST, request.FILES)
        if form.is_valid():
            # Начинаем логирование массовой операции
            bulk_log = AuditService.start_bulk_operation(
                user=request.user,
                operation_type="excel_upload",
                operation_params={
                    "filename": request.FILES["excel_file"].name,
                    "month": form.cleaned_data["month"].isoformat(),
                    "replace_month": form.cleaned_data.get("replace_month", False),
                    "allow_edit": form.cleaned_data.get("allow_edit", False),
                },
                request=request,
                month=form.cleaned_data["month"],
            )

            try:
                count = form.process_data()

                # Завершаем логирование успешно
                AuditService.finish_bulk_operation(
                    bulk_log=bulk_log, records_affected=count, fields_changed=["multiple_counters"], success=True
                )

                # Получаем месяц для формирования URL
                month_str = form.cleaned_data["month"].strftime("%Y-%m")
                month_url = f"/monthly-report/{month_str}/"

                # Возвращаем JSON для Vue.js компонента
                return JsonResponse(
                    {
                        "success": True,
                        "count": count,
                        "bulk_log_id": bulk_log.id,
                        "month_url": month_url,
                        "message": f"Успешно загружено {count} записей",
                    }
                )
            except UnknownOrganizationsError as e:
                AuditService.finish_bulk_operation(
                    bulk_log=bulk_log,
                    records_affected=0,
                    fields_changed=[],
                    success=False,
                    error_message=f"unknown_organizations: {e.unknown}",
                )
                return JsonResponse(
                    {
                        "success": False,
                        "error": (
                            "В файле найдены организации, отсутствующие в справочнике. "
                            "Приведите названия в соответствие со справочником и загрузите снова."
                        ),
                        "unknown_organizations": e.unknown,
                    },
                    status=400,
                )
            except ContractDeviceMismatchError as e:
                AuditService.finish_bulk_operation(
                    bulk_log=bulk_log,
                    records_affected=0,
                    fields_changed=[],
                    success=False,
                    error_message=(
                        f"contract_mismatch: missing={len(e.missing)}, org_mismatch={len(e.org_mismatch)}, "
                        f"missing_serial={len(e.missing_serial)}"
                    ),
                )
                return JsonResponse(
                    {
                        "success": False,
                        "error": (
                            "Файл отклонён: часть принтеров без серийного номера, отсутствует в договорах "
                            "или числится за другой организацией."
                        ),
                        "missing_in_contracts": e.missing,
                        "organization_mismatches": e.org_mismatch,
                        "missing_serial": e.missing_serial,
                    },
                    status=400,
                )
            except Exception as e:
                # Завершаем логирование с ошибкой
                AuditService.finish_bulk_operation(
                    bulk_log=bulk_log, records_affected=0, fields_changed=[], success=False, error_message=str(e)
                )
                return JsonResponse({"success": False, "error": str(e)}, status=400)
        else:
            # Форма невалидна
            errors = []
            for field, field_errors in form.errors.items():
                for error in field_errors:
                    errors.append(f"{field}: {error}")
            return JsonResponse({"success": False, "error": ", ".join(errors)}, status=400)
    else:
        form = ExcelUploadForm()
    # Используем Vue.js шаблон
    return render(request, "monthly_report/upload_vue.html", {"form": form})


@login_required
@api_update_counters_schema
@require_POST
def api_update_counters(request, pk: int):
    """
    Обновляет счётчики одной записи при открытом месяце + записывает аудит
    + помечает отредактированные *_end поля как ручные (отключает автосинхронизацию)
    + НОВАЯ ЛОГИКА: проверка ограничений для дублирующихся серийников
    """
    obj = get_object_or_404(MonthlyReport, pk=pk)

    # окно редактирования
    mc = MonthControl.objects.filter(month=obj.month).first()
    if not (mc and getattr(mc, "is_editable", False)):
        return HttpResponseForbidden(_("Отчёт закрыт для редактирования"))

    # права пользователя
    user = request.user
    can_start = user.has_perm("monthly_report.edit_counters_start")
    can_end = user.has_perm("monthly_report.edit_counters_end")

    allowed_by_perm = set()
    if can_start:
        allowed_by_perm |= {"a4_bw_start", "a4_color_start", "a3_bw_start", "a3_color_start"}
    if can_end:
        allowed_by_perm |= {"a4_bw_end", "a4_color_end", "a3_bw_end", "a3_color_end"}
    if not allowed_by_perm:
        return HttpResponseForbidden(_("Нет прав для изменения счётчиков"))

    # НОВАЯ ЛОГИКА: ограничения по дублям
    duplicate_groups = _get_duplicate_groups(obj.month)

    # Находим информацию о дубле для данной записи
    dup_info = None
    for (sn, inv), report_positions in duplicate_groups.items():
        for report_id, position in report_positions:
            if report_id == obj.id:
                dup_info = {"position": position, "group_size": len(report_positions)}
                break
        if dup_info:
            break

    # Определяем ограничения по дублям
    if dup_info:
        if dup_info["position"] == 0:
            # Первая строка в группе дублей - только A4
            allowed_by_dup = {"a4_bw_start", "a4_bw_end", "a4_color_start", "a4_color_end"}
        else:
            # Остальные строки в группе дублей - только A3
            allowed_by_dup = {"a3_bw_start", "a3_bw_end", "a3_color_start", "a3_color_end"}
    else:
        # Обычная строка - без ограничений по дублям
        allowed_by_dup = COUNTER_FIELDS

    # ограничения по справочнику модели
    spec = get_spec_for_model_name(obj.equipment_model)
    allowed_by_spec = allowed_counter_fields(spec)

    # итоговый whitelist
    allowed_fields = allowed_by_perm & allowed_by_dup
    if allowed_by_spec:
        allowed_fields &= allowed_by_spec

    # Автоблокировка end-полей для автоматически опрашиваемых принтеров
    if is_auto_locked(obj, user):
        allowed_fields -= {f for f in allowed_fields if f.endswith("_end")}

    if not allowed_fields:
        error_msg = _("Для этой записи редактирование счётчиков запрещено правилами.")
        if dup_info:
            if dup_info["position"] == 0:
                error_msg = _("Первая строка группы дублей — редактирование только полей A4.")
            else:
                error_msg = _(f"Строка #{dup_info['position'] + 1} группы дублей — редактирование только полей A3.")
        return HttpResponseForbidden(error_msg)

    # парсим payload
    try:
        payload = json.loads(request.body.decode("utf-8")) if request.body else {}
    except json.JSONDecodeError:
        return HttpResponseBadRequest("invalid json")

    fields = payload.get("fields", payload if isinstance(payload, dict) else {})
    if not isinstance(fields, dict):
        return HttpResponseBadRequest("invalid fields")

    # Собираем изменения для аудита
    changes_for_audit = {}
    updated, ignored = [], []
    manually_edited_fields = []
    manual_flag_fields = []
    validation_errors = []  # НОВОЕ

    for name, val in fields.items():
        if name not in COUNTER_FIELDS:
            continue
        if name not in allowed_fields:
            ignored.append(name)
            continue

        old_value = getattr(obj, name)

        # НОВОЕ: валидация с обработкой ошибок
        try:
            new_value = _to_int(val)
        except ValueError as e:
            validation_errors.append(f"{name}: {str(e)}")
            continue  # Пропускаем это поле и идем дальше

        # Записываем изменение
        setattr(obj, name, new_value)
        updated.append(name)

        # Сохраняем для аудита только если значение изменилось
        if old_value != new_value:
            changes_for_audit[name] = (old_value, new_value)

        # НОВАЯ ЛОГИКА: помечаем *_end поля как отредактированные вручную
        if name.endswith("_end") and old_value != new_value:
            obj.mark_field_as_manually_edited(name)
            manually_edited_fields.append(name)

            manual_flag_field = f"{name}_manual"
            if hasattr(obj, manual_flag_field):
                manual_flag_fields.append(manual_flag_field)

    # НОВОЕ: проверяем ошибки валидации ПОСЛЕ цикла
    if validation_errors:
        return JsonResponse(
            {"ok": False, "error": "Ошибка валидации данных", "validation_errors": validation_errors}, status=400
        )

    if not updated:
        return JsonResponse(
            {"ok": False, "error": _("Нет разрешённых к изменению полей"), "ignored_fields": ignored}, status=400
        )

    # ИСПРАВЛЕНИЕ: сохраняем объект включая флаги ручного редактирования
    all_fields_to_update = updated + manual_flag_fields
    obj.save(update_fields=all_fields_to_update)

    # АУДИТ: Записываем историю изменений
    if changes_for_audit:
        try:
            AuditService.log_multiple_changes(
                monthly_report=obj,
                user=user,
                changes=changes_for_audit,
                request=request,
                change_source="manual",
                comment="Ручное редактирование через веб-интерфейс",
            )
        except Exception as e:
            # Не прерываем выполнение если аудит не сработал
            logger.error(f"Ошибка записи аудита: {e}")

    # пересчитываем только свою группу
    recompute_for_report(obj)

    # GRANULAR UPDATE: Получаем все записи группы для отправки обновлений total_prints
    # Формируем запрос для группы (аналогично recompute_group)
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

    obj.refresh_from_db()

    # Вычисляем информацию об аномалии для обновлённого объекта
    anomaly_data = _annotate_anomalies_api([obj], obj.month, threshold=2000)
    anomaly_info = anomaly_data.get(obj.id, {"is_anomaly": False, "has_history": False})

    # REAL-TIME UPDATE: Отправляем WebSocket уведомление об изменениях другим пользователям
    if changes_for_audit:
        try:
            channel_layer = get_channel_layer()
            # Формируем имя группы по году-месяцу
            year = obj.month.year
            month = obj.month.month
            room_group_name = f"monthly_report_{year}_{month:02d}"

            # Отправляем уведомление для каждого измененного поля
            for field_name, (old_val, new_val) in changes_for_audit.items():
                # Определяем, является ли это поле ручным редактированием
                manual_field_name = None
                is_manual = False
                if field_name.endswith("_end"):
                    # Для end полей проверяем соответствующий флаг manual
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
            logger.info(f"WebSocket broadcast sent for {len(changes_for_audit)} field changes in report {obj.id}")

            # GRANULAR UPDATE: Если были изменены end поля, отправляем обновления total_prints для всей группы
            # Это позволяет избежать полной перезагрузки таблицы на фронте
            end_fields_changed = any(field.endswith("_end") for field in changes_for_audit.keys())
            if end_fields_changed and group_reports:
                logger.info(f"Sending total_prints updates for {len(group_reports)} records in group")

                # Оптимизация: получаем все объекты группы за один запрос
                group_ids = [r["id"] for r in group_reports]
                group_objects = list(MonthlyReport.objects.filter(id__in=group_ids))

                # Вычисляем аномалии для всех записей группы за один раз
                group_anomaly_data = _annotate_anomalies_api(group_objects, obj.month, threshold=2000)

                # Отправляем обновления
                for report_data in group_reports:
                    report_anomaly_info = group_anomaly_data.get(
                        report_data["id"], {"is_anomaly": False, "has_history": False}
                    )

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

        except Exception as e:
            # Не прерываем выполнение если WebSocket не сработал
            logger.error(f"Ошибка отправки WebSocket уведомления: {e}")

    # НОВОЕ: добавляем информацию об ограничениях в ответ
    response_data = {
        "ok": True,
        "report": {
            "id": obj.id,
            "a4_bw_start": obj.a4_bw_start,
            "a4_bw_end": obj.a4_bw_end,
            "a4_color_start": obj.a4_color_start,
            "a4_color_end": obj.a4_color_end,
            "a3_bw_start": obj.a3_bw_start,
            "a3_bw_end": obj.a3_bw_end,
            "a3_color_start": obj.a3_color_start,
            "a3_color_end": obj.a3_color_end,
            "total_prints": obj.total_prints,
            "is_anomaly": anomaly_info.get("is_anomaly", False),
            "anomaly_info": anomaly_info,
        },
        "updated_fields": updated,
        "ignored_fields": ignored,
        "changes_logged": len(changes_for_audit),
        "manually_edited_fields": manually_edited_fields,  # НОВОЕ: информируем фронтенд
        "message": (
            f"Поля {', '.join(manually_edited_fields)} помечены как отредактированные вручную и больше не будут обновляться автоматически"
            if manually_edited_fields
            else None
        ),
    }

    # Добавляем информацию об ограничениях для UI
    if dup_info:
        response_data["duplicate_info"] = {
            "is_duplicate": True,
            "position": dup_info["position"],
            "group_size": dup_info["group_size"],
            "restriction": "Только A4" if dup_info["position"] == 0 else "Только A3",
        }

    return JsonResponse(response_data)


# Добавьте в views.py.back:


@login_required
@permission_required("monthly_report.view_change_history", raise_exception=True)
def change_history_view(request, pk: int):
    """
    Перенаправление на страницу изменений месяца с фильтром по устройству.
    Объединено с month_changes_view для единого интерфейса.
    """
    monthly_report = get_object_or_404(MonthlyReport, pk=pk)

    # Перенаправляем на страницу изменений месяца с фильтром по serial_number
    year = monthly_report.month.year
    month = monthly_report.month.month
    serial_number = monthly_report.serial_number

    # Формируем URL с фильтром
    from urllib.parse import urlencode

    params = {"device_serial": serial_number}
    url = f"/monthly-report/month-changes/{year}/{month}/?{urlencode(params)}"

    return redirect(url)


@login_required
@api_change_history_schema
@permission_required("monthly_report.view_change_history", raise_exception=True)
def api_change_history(request, pk: int):
    """
    API endpoint для получения истории изменений в JSON формате
    """
    monthly_report = get_object_or_404(MonthlyReport, pk=pk)

    # Получаем историю изменений
    history_qs = AuditService.get_change_history(monthly_report, limit=100)

    # Сериализуем историю
    history_data = []
    for change in history_qs:
        history_data.append(
            {
                "id": change.id,
                "timestamp": change.timestamp.isoformat(),
                "user_username": change.user.username if change.user else "",
                "user_full_name": change.user.get_full_name() if change.user else "",
                "field": change.field_name,  # Исправлено: field_name вместо field
                "field_display": change.get_field_display_name(),
                "old_value": change.old_value,
                "new_value": change.new_value,
                "change_delta": change.change_delta,
                "change_source": change.change_source,
                "ip_address": change.ip_address or "",
                "comment": change.comment or "",
            }
        )

    # Сериализуем monthly_report
    report_data = {
        "id": monthly_report.id,
        "month": monthly_report.month.isoformat(),
        "organization": monthly_report.organization or "",
        "branch": monthly_report.branch or "",
        "city": monthly_report.city or "",
        "address": monthly_report.address or "",
        "equipment_model": monthly_report.equipment_model or "",
        "serial_number": monthly_report.serial_number or "",
        "inventory_number": monthly_report.inventory_number or "",
        "a4_bw_start": monthly_report.a4_bw_start,
        "a4_bw_end": monthly_report.a4_bw_end,
        "a4_bw_end_auto": monthly_report.a4_bw_end_auto,
        "a4_bw_end_manual": monthly_report.a4_bw_end_manual,
        "a4_color_start": monthly_report.a4_color_start,
        "a4_color_end": monthly_report.a4_color_end,
        "a4_color_end_auto": monthly_report.a4_color_end_auto,
        "a4_color_end_manual": monthly_report.a4_color_end_manual,
        "a3_bw_start": monthly_report.a3_bw_start,
        "a3_bw_end": monthly_report.a3_bw_end,
        "a3_bw_end_auto": monthly_report.a3_bw_end_auto,
        "a3_bw_end_manual": monthly_report.a3_bw_end_manual,
        "a3_color_start": monthly_report.a3_color_start,
        "a3_color_end": monthly_report.a3_color_end,
        "a3_color_end_auto": monthly_report.a3_color_end_auto,
        "a3_color_end_manual": monthly_report.a3_color_end_manual,
        "total_prints": monthly_report.total_prints or 0,
    }

    return JsonResponse({"ok": True, "report": report_data, "history": history_data})


@login_required
@require_POST
def revert_change(request, change_id: int):
    """
    Откат изменения
    """
    change_log = get_object_or_404(CounterChangeLog, pk=change_id)

    # Проверяем права (оставляем как было — право на завершение периода/конец)
    if not request.user.has_perm("monthly_report.edit_counters_end"):
        return JsonResponse({"ok": False, "error": "Нет прав на откат изменений"}, status=403)

    # Проверяем что месяц открыт для редактирования
    mc = MonthControl.objects.filter(month=change_log.monthly_report.month).first()
    if not (mc and mc.is_editable):
        return JsonResponse({"ok": False, "error": "Месяц закрыт для редактирования"}, status=403)

    try:
        AuditService.revert_change(change_log, request.user, request)
        return JsonResponse({"ok": True, "message": "Изменение успешно отменено"})
    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=400)


@login_required
@api_reset_manual_flag_schema
@permission_required("monthly_report.can_reset_auto_polling", raise_exception=True)
@require_POST
def api_reset_manual_flag(request, pk: int):
    """
    Сброс флага ручного редактирования - поле вернется к автосинхронизации
    Требуется право can_reset_auto_polling
    """
    ALLOWED_RESET_FIELDS = {"a4_bw_end", "a4_color_end", "a3_bw_end", "a3_color_end"}

    obj = get_object_or_404(MonthlyReport, pk=pk)

    # Проверка окна редактирования
    from .models import MonthControl

    mc = MonthControl.objects.filter(month=obj.month).first()
    if not (mc and mc.is_editable):  # как в api_update_counters: без MonthControl месяц закрыт
        return JsonResponse({"ok": False, "error": "Месяц закрыт для редактирования"}, status=403)

    try:
        payload = json.loads(request.body.decode("utf-8"))
        field_name = payload.get("field")

        if field_name not in ALLOWED_RESET_FIELDS:
            return JsonResponse({"ok": False, "error": "Недопустимое поле"}, status=400)

        # Сбрасываем флаг ручного редактирования
        setattr(obj, f"{field_name}_manual", False)

        # Синхронизируем с auto значением
        auto_field = f"{field_name}_auto"
        auto_value = getattr(obj, auto_field, 0)
        setattr(obj, field_name, auto_value)

        obj.save(update_fields=[field_name, f"{field_name}_manual"])

        # *_end поменялся — итог группы надо пересчитать, иначе total_prints остаётся старым
        recompute_for_report(obj)
        obj.refresh_from_db(fields=["total_prints"])

        return JsonResponse(
            {
                "ok": True,
                "message": f"Поле {field_name} возвращено к автоматическому режиму",
                "new_value": auto_value,
                "total_prints": obj.total_prints,
            }
        )

    except Exception as e:
        logger.exception(f"Ошибка сброса флага для report {pk}: {e}")
        return JsonResponse({"ok": False, "error": "Внутренняя ошибка сервера"}, status=500)


@login_required
@permission_required("monthly_report.access_monthly_report", raise_exception=True)
def export_month_excel(request, year: int, month: int):
    """
    Экспорт месяца в Excel
    """
    from datetime import date

    from .services.excel_export import export_month_to_excel

    month_date = date(int(year), int(month), 1)

    try:
        return export_month_to_excel(month_date)
    except Exception as e:
        logger.exception(f"Ошибка экспорта Excel: {e}")
        return JsonResponse({"ok": False, "error": str(e)}, status=500)


# Версия в префиксе: при изменении состава метрик старые записи кэша просто перестают читаться
MONTH_METRICS_CACHE_PREFIX = "month_metrics_v3"
# Открытый месяц меняется постоянно (автоопрос, правки) - держим недолго, закрытый - сутки.
# Любое изменение месяца всё равно сбрасывает кэш через версию (invalidate_month_metrics_cache).
MONTH_METRICS_TTL_OPEN = 60 * 60
MONTH_METRICS_TTL_CLOSED = 60 * 60 * 24

_A4_FIELDS = {"a4_bw_start", "a4_bw_end", "a4_color_start", "a4_color_end"}
_A3_FIELDS = {"a3_bw_start", "a3_bw_end", "a3_color_start", "a3_color_end"}


def _month_metrics_version_key(month_dt):
    return f"{MONTH_METRICS_CACHE_PREFIX}:ver:{month_dt.year}-{month_dt.month:02d}"


def _month_metrics_cache_key(month_dt, allowed_by_perm):
    # Версия месяца в ключе: сброс кэша = смена версии, независимо от того, с какими наборами прав
    # метрики были закэшированы (раньше чистились только 4 «типовых» набора).
    version = cache.get(_month_metrics_version_key(month_dt)) or 0
    perm_key = "_".join(sorted(allowed_by_perm))
    return f"{MONTH_METRICS_CACHE_PREFIX}:{month_dt.year}-{month_dt.month:02d}:{version}:{perm_key}"


def _calculate_month_metrics(month_dt, allowed_by_perm, timeout=MONTH_METRICS_TTL_OPEN):
    """
    Вычисляет метрики месяца (процент заполненности и количество пользователей).
    Результат кэшируется в Redis на timeout секунд.

    Args:
        month_dt: Дата месяца (date object)
        allowed_by_perm: Set разрешенных полей по правам пользователя
        timeout: TTL кэша (MONTH_METRICS_TTL_OPEN / MONTH_METRICS_TTL_CLOSED)

    Returns:
        dict: {
            'completion_percentage': float,  # Процент заполненных полей
            'unique_users_count': int,       # Количество пользователей редактировавших отчет
            'auto_fill_potential_percentage': float,  # Процент записей которые могут быть заполнены автоматически
            'auto_fill_actual_percentage': float,     # Процент записей которые были заполнены автоматически и не изменены
            'auto_fill_plus_unchanged_percentage': float,  # Фактически + записи без изменений счётчика за месяц
        }
    """
    # Права нужны в ключе потому что процент заполненности зависит от того какие поля может редактировать пользователь
    cache_key = _month_metrics_cache_key(month_dt, allowed_by_perm)

    # Пытаемся получить из кэша
    cached = cache.get(cache_key)
    if cached is not None:
        logger.debug(f"Cache HIT for month metrics: {month_dt}")
        return cached

    logger.debug(f"Cache MISS for month metrics: {month_dt}, calculating...")

    # Расчет процента заполненности
    completion_percentage = None
    auto_fill_potential_percentage = None
    auto_fill_actual_percentage = None
    auto_fill_plus_unchanged_percentage = None

    # Только нужные поля: полные строки отчёта тянуть в разы дольше
    end_fields = [f for f in COUNTER_FIELDS if f.endswith("_end")]
    month_reports = (
        MonthlyReport.objects.filter(month=month_dt)
        .order_by()
        .values("id", "equipment_model", "device_ip", *COUNTER_FIELDS, *(f"{f}_manual" for f in end_fields))
    )

    total_records = 0
    filled_records = 0

    # Метрики автозаполнения
    records_with_ip = 0  # Записи у которых есть device_ip (могут быть заполнены автоматически)
    records_auto_filled = 0  # Записи которые были заполнены автоматически и не изменены вручную
    records_unchanged = 0  # Не автозаполненные записи, у которых конечные счётчики равны начальным

    # Позиция строки в группе дублей: report_id -> 0 (A4) / 1+ (A3)
    dup_position = {
        report_id: position
        for positions in _get_duplicate_groups(month_dt).values()
        for report_id, position in positions
    }
    spec_fields_cache = {}  # equipment_model -> разрешённые спецификацией поля

    for report in month_reports:
        # Вычисляем разрешенные поля для этого отчета
        # 1. Ограничения по дублям
        # Логика: первая позиция = A4 формат, вторая позиция = A3 формат
        position = dup_position.get(report["id"])
        if position is None:
            allowed_by_dup = COUNTER_FIELDS  # Не дубль - разрешены все поля
        elif position == 0:
            allowed_by_dup = _A4_FIELDS
        else:
            allowed_by_dup = _A3_FIELDS

        # 2. Ограничения по модели устройства
        model_name = report["equipment_model"]
        if model_name not in spec_fields_cache:
            spec_fields_cache[model_name] = allowed_counter_fields(get_spec_for_model_name(model_name))
        allowed_by_spec = spec_fields_cache[model_name]

        # 3. Итоговые разрешения = пересечение всех ограничений
        allowed_final = allowed_by_perm & allowed_by_dup
        # Применяем ограничения по спецификации только если они установлены
        if allowed_by_spec:
            allowed_final &= allowed_by_spec

        # Получаем разрешенные end поля
        allowed_end_fields = {f for f in allowed_final if f.endswith("_end")}

        # Проверяем есть ли незаполненные среди разрешенных
        total_records += 1
        if not any(report[field] == 0 for field in allowed_end_fields):
            filled_records += 1

        # Метрики автозаполнения
        # 1. Потенциальное автозаполнение - есть ли device_ip
        has_device_ip = bool(report["device_ip"])
        if has_device_ip:
            records_with_ip += 1

        # 2. Фактическое автозаполнение - заполнено автоматически и не изменено вручную, и поля не нулевые
        # ВАЖНО: проверяем только среди записей с device_ip (потенциал)
        if (
            has_device_ip
            and allowed_end_fields
            and not any(report[f"{field}_manual"] for field in allowed_end_fields)
            and any(report[field] > 0 for field in allowed_end_fields)
        ):
            records_auto_filled += 1
            continue

        # 3. Без изменений за месяц (склад/простой): конечные счётчики заполнены и все равны начальным
        # (нулевая пара 0=0, например цвет у ч/б аппарата без спецификации, не мешает).
        # Неважно, внесены они вручную или автоматически - ручной работы по такой позиции почти нет.
        if (
            allowed_end_fields
            and any(report[field] > 0 for field in allowed_end_fields)
            and all(report[field] == report[field[: -len("_end")] + "_start"] for field in allowed_end_fields)
        ):
            records_unchanged += 1

    # Рассчитываем процент заполненности
    if total_records > 0:
        completion_percentage = round((filled_records / total_records) * 100, 1)
        auto_fill_potential_percentage = round((records_with_ip / total_records) * 100, 1)
        auto_fill_actual_percentage = round((records_auto_filled / total_records) * 100, 1)
        auto_fill_plus_unchanged_percentage = round(
            ((records_auto_filled + records_unchanged) / total_records) * 100, 1
        )

    # Расчет количества уникальных пользователей
    unique_users_count = (
        CounterChangeLog.objects.filter(monthly_report__month=month_dt).values("user").distinct().count()
    )

    result = {
        "completion_percentage": completion_percentage,
        "unique_users_count": unique_users_count,
        "auto_fill_potential_percentage": auto_fill_potential_percentage,
        "auto_fill_actual_percentage": auto_fill_actual_percentage,
        "auto_fill_plus_unchanged_percentage": auto_fill_plus_unchanged_percentage,
    }

    cache.set(cache_key, result, timeout)

    return result


def invalidate_month_metrics_cache(month_dt):
    """
    Инвалидирует кэш метрик для указанного месяца (для всех наборов прав сразу).
    Вызывается при изменении данных MonthlyReport (сигналы, bulk-операции).

    Args:
        month_dt: Дата месяца (date object)
    """
    # Новая версия -> старые ключи месяца больше не читаются и истекают сами.
    # Версия живёт дольше любого ключа данных: если она всё же истечёт, ключей под версией 0 старше TTL уже нет.
    cache.set(_month_metrics_version_key(month_dt), time.time_ns(), MONTH_METRICS_TTL_CLOSED + 3600)

    logger.debug(f"Invalidated month metrics cache for {month_dt}")


@login_required
@api_months_list_schema
@permission_required("monthly_report.access_monthly_report", raise_exception=True)
def api_months_list(request):
    """
    API endpoint для получения списка месяцев (для Vue.js компонента)
    """
    import calendar

    months_data = (
        MonthlyReport.objects.annotate(month_trunc=TruncMonth("month"))
        .values("month_trunc")
        .annotate(count=Count("id"))
        .order_by("-month_trunc")
    )

    def month_key(dt):
        return dt.date() if hasattr(dt, "date") else dt

    keys = [month_key(rec["month_trunc"]) for rec in months_data]
    controls = {mc.month: mc for mc in MonthControl.objects.filter(month__in=keys)}
    now = timezone.now()

    # Проверяем права на управление видимостью месяцев
    can_manage_months = request.user.has_perm("monthly_report.can_manage_month_visibility")

    # Проверяем права редактирования для расчета процента заполненности
    can_start = request.user.has_perm("monthly_report.edit_counters_start")
    can_end = request.user.has_perm("monthly_report.edit_counters_end")

    # Формируем set разрешенных полей по правам
    allowed_by_perm = set()
    if can_start:
        allowed_by_perm |= {"a4_bw_start", "a4_color_start", "a3_bw_start", "a3_color_start"}
    if can_end:
        allowed_by_perm |= {"a4_bw_end", "a4_color_end", "a3_bw_end", "a3_color_end"}

    # Предварительно вычисляем наборы inventory_number для каждого месяца (для diff)
    # Используем inventory_number как ключ идентификации позиции. Один запрос на все месяцы.
    # Как в api_month_diff: на inventory_number берётся последняя строка в порядке Meta.ordering
    # (повторяющиеся номера вроде «отсутствует» иначе дают расхождение карточки с окном сравнения).
    month_inv_has_ip = {month_key(rec["month_trunc"]): {} for rec in months_data}
    for mdt, inv, ip in MonthlyReport.objects.order_by("month", "order_number").values_list(
        "month", "inventory_number", "device_ip"
    ):
        mdt = month_key(mdt).replace(day=1)
        if mdt in month_inv_has_ip:
            month_inv_has_ip[mdt][inv] = bool(ip)
    month_inv_numbers = {mdt: set(inv_map) for mdt, inv_map in month_inv_has_ip.items()}
    # inventory_number'ы с device_ip
    month_ip_numbers = {
        mdt: {inv for inv, has_ip in inv_map.items() if has_ip} for mdt, inv_map in month_inv_has_ip.items()
    }

    # Сортируем месяцы по дате для определения предыдущего месяца
    sorted_month_keys = sorted(month_inv_numbers.keys())

    result = []
    for rec in months_data:
        month_dt = month_key(rec["month_trunc"])
        mc = controls.get(month_dt)

        # Фильтруем неопубликованные месяцы для обычных пользователей
        is_published = mc.is_published if mc else False  # По умолчанию скрыт
        if not is_published and not can_manage_months:
            continue  # Скрываем неопубликованный месяц от обычных пользователей

        # Форматируем название месяца на русском
        month_name = calendar.month_name[month_dt.month] if month_dt.month <= 12 else "Unknown"
        # Переводим на русский
        month_names_ru = {
            "January": "Январь",
            "February": "Февраль",
            "March": "Март",
            "April": "Апрель",
            "May": "Май",
            "June": "Июнь",
            "July": "Июль",
            "August": "Август",
            "September": "Сентябрь",
            "October": "Октябрь",
            "November": "Ноябрь",
            "December": "Декабрь",
        }
        month_name = month_names_ru.get(month_name, month_name)

        # Получаем метрики из кэша или вычисляем (закрытый месяц почти не меняется - кэш дольше)
        is_editable = bool(mc and mc.edit_until and now < mc.edit_until)
        metrics = _calculate_month_metrics(
            month_dt,
            allowed_by_perm,
            timeout=MONTH_METRICS_TTL_OPEN if is_editable else MONTH_METRICS_TTL_CLOSED,
        )
        completion_percentage = metrics["completion_percentage"]
        unique_users_count = metrics["unique_users_count"]
        auto_fill_potential_percentage = metrics.get("auto_fill_potential_percentage")
        auto_fill_actual_percentage = metrics.get("auto_fill_actual_percentage")

        month_data = {
            "month_str": f"{month_dt.year}-{month_dt.month:02d}",
            "year": month_dt.year,
            "month_number": month_dt.month,
            "month_name": month_name,
            "count": rec["count"],
            "is_editable": is_editable,
            "is_published": is_published,
            "edit_until": timezone.localtime(mc.edit_until).strftime("%d.%m %H:%M") if (mc and mc.edit_until) else None,
            "completion_percentage": completion_percentage,
            "unique_users_count": unique_users_count,
        }

        # Добавляем метрики автозаполнения только если есть право на их просмотр
        if request.user.has_perm("monthly_report.view_monthly_report_metrics"):
            month_data["auto_fill_potential_percentage"] = auto_fill_potential_percentage
            month_data["auto_fill_actual_percentage"] = auto_fill_actual_percentage
            month_data["auto_fill_plus_unchanged_percentage"] = metrics.get("auto_fill_plus_unchanged_percentage")

        # Вычисляем diff с предыдущим месяцем
        idx = sorted_month_keys.index(month_dt) if month_dt in sorted_month_keys else -1
        if idx > 0:
            prev_month_dt = sorted_month_keys[idx - 1]
            current_set = month_inv_numbers.get(month_dt, set())
            prev_set = month_inv_numbers.get(prev_month_dt, set())
            month_data["diff_added"] = len(current_set - prev_set)
            month_data["diff_removed"] = len(prev_set - current_set)
            month_data["diff_prev_month"] = f"{prev_month_dt.year}-{prev_month_dt.month:02d}"

            # Изменения потенциала (device_ip) среди общих позиций
            common = current_set & prev_set
            curr_ip = month_ip_numbers.get(month_dt, set())
            prev_ip = month_ip_numbers.get(prev_month_dt, set())
            # IP gained/lost только среди позиций, присутствующих в обоих месяцах
            ip_gained = (curr_ip & common) - (prev_ip & common)
            ip_lost = (prev_ip & common) - (curr_ip & common)
            month_data["diff_ip_gained"] = len(ip_gained)
            month_data["diff_ip_lost"] = len(ip_lost)
        else:
            month_data["diff_added"] = None
            month_data["diff_removed"] = None
            month_data["diff_prev_month"] = None
            month_data["diff_ip_gained"] = None
            month_data["diff_ip_lost"] = None

        result.append(month_data)

    return JsonResponse(
        {
            "ok": True,
            "months": result,
            "permissions": {
                "upload_monthly_report": request.user.has_perm("monthly_report.upload_monthly_report"),
                "manage_months": can_manage_months,
                "view_monthly_report_metrics": request.user.has_perm("monthly_report.view_monthly_report_metrics"),
                "can_delete_month": request.user.has_perm("monthly_report.can_delete_month"),
                "sync_from_inventory": request.user.has_perm("monthly_report.sync_from_inventory"),
            },
        }
    )


@login_required
@api_month_diff_schema
@permission_required("monthly_report.access_monthly_report", raise_exception=True)
def api_month_diff(request, year, month):
    """
    API endpoint для получения детального diff между двумя соседними месяцами.
    Возвращает список добавленных/удалённых позиций и изменения потенциала автозаполнения.
    """
    from django.apps import apps

    current_month_dt = date(year, month, 1)
    can_view_metrics = request.user.has_perm("monthly_report.view_monthly_report_metrics")

    # Находим предыдущий месяц, в котором есть данные
    prev_months = (
        MonthlyReport.objects.filter(month__lt=current_month_dt)
        .values_list("month", flat=True)
        .distinct()
        .order_by("-month")[:1]
    )
    if not prev_months:
        resp = {"ok": True, "added": [], "removed": [], "prev_month": None}
        if can_view_metrics:
            resp.update(ip_gained=[], ip_lost=[], autofill_gained=[], autofill_lost=[])
        return JsonResponse(resp)

    prev_month_dt = prev_months[0]

    # Получаем записи текущего и предыдущего месяцев
    current_reports = {r.inventory_number: r for r in MonthlyReport.objects.filter(month=current_month_dt)}
    prev_reports = {r.inventory_number: r for r in MonthlyReport.objects.filter(month=prev_month_dt)}

    current_keys = set(current_reports.keys())
    prev_keys = set(prev_reports.keys())

    added_keys = current_keys - prev_keys
    removed_keys = prev_keys - current_keys
    common_keys = current_keys & prev_keys

    def report_to_dict(r, extra=None):
        d = {
            "inventory_number": r.inventory_number,
            "serial_number": r.serial_number,
            "equipment_model": r.equipment_model,
            "organization": r.organization,
            "branch": r.branch,
            "city": r.city,
            "address": r.address,
        }
        if extra:
            d.update(extra)
        return d

    added = sorted(
        [report_to_dict(current_reports[k]) for k in added_keys],
        key=lambda x: x["inventory_number"],
    )
    removed = sorted(
        [report_to_dict(prev_reports[k]) for k in removed_keys],
        key=lambda x: x["inventory_number"],
    )

    resp = {
        "ok": True,
        "current_month": f"{current_month_dt.year}-{current_month_dt.month:02d}",
        "prev_month": f"{prev_month_dt.year}-{prev_month_dt.month:02d}",
        "added": added,
        "removed": removed,
    }

    # Метрики потенциала/автозаполнения — только для пользователей с правом
    if not can_view_metrics:
        return JsonResponse(resp)

    def has_auto_fill(r):
        """Проверяет, заполнена ли запись автоматически (есть IP, не ручное, есть значения)."""
        if not r.device_ip:
            return False
        end_fields = ["a4_bw_end", "a4_color_end", "a3_bw_end", "a3_color_end"]
        has_value = False
        for f in end_fields:
            if getattr(r, f, 0) > 0:
                has_value = True
            if getattr(r, f"{f}_manual", False):
                return False
        return has_value

    ip_gained = []
    ip_lost = []
    autofill_gained = []
    autofill_lost = []

    for k in common_keys:
        curr = current_reports[k]
        prev = prev_reports[k]

        prev_has_ip = bool(prev.device_ip)
        curr_has_ip = bool(curr.device_ip)

        if not prev_has_ip and curr_has_ip:
            ip_gained.append(report_to_dict(curr, {"device_ip": curr.device_ip}))
        elif prev_has_ip and not curr_has_ip:
            ip_lost.append(report_to_dict(curr, {"prev_device_ip": prev.device_ip}))

        prev_auto = has_auto_fill(prev)
        curr_auto = has_auto_fill(curr)

        if not prev_auto and curr_auto:
            autofill_gained.append(report_to_dict(curr, {"device_ip": curr.device_ip}))
        elif prev_auto and not curr_auto:
            reason = ""
            if not curr.device_ip:
                reason = "Нет IP-адреса"
            else:
                for f in ["a4_bw_end", "a4_color_end", "a3_bw_end", "a3_color_end"]:
                    if getattr(curr, f"{f}_manual", False):
                        reason = "Ручное редактирование"
                        break
                if not reason:
                    has_val = any(
                        getattr(curr, f, 0) > 0 for f in ["a4_bw_end", "a4_color_end", "a3_bw_end", "a3_color_end"]
                    )
                    if not has_val:
                        reason = "Нет данных счётчиков"
            autofill_lost.append(
                report_to_dict(
                    curr,
                    {
                        "device_ip": curr.device_ip or prev.device_ip,
                        "reason": reason,
                    },
                )
            )

    # ── Проверка текущего статуса в inventory для потерянных устройств ──
    # Собираем серийные номера устройств которые потеряли IP или автозаполнение
    lost_serials = set()
    for item in ip_lost:
        if item.get("serial_number"):
            lost_serials.add(item["serial_number"])
    for item in autofill_lost:
        if item.get("serial_number"):
            lost_serials.add(item["serial_number"])

    # Проверяем текущее состояние этих устройств в inventory
    printer_now = {}  # serial_number -> {ip, last_ok, has_counters}
    if lost_serials:
        try:
            Printer = apps.get_model("inventory", "Printer")
            InventoryTask = apps.get_model("inventory", "InventoryTask")

            printers_qs = Printer.objects.filter(serial_number__in=list(lost_serials)).values(
                "id", "serial_number", "ip_address"
            )

            for p in printers_qs:
                sn = p["serial_number"]
                # Берём последний успешный опрос этого принтера (вообще, не за месяц)
                last_task = (
                    InventoryTask.objects.filter(
                        printer_id=p["id"],
                        status="SUCCESS",
                    )
                    .order_by("-task_timestamp")
                    .values("task_timestamp")
                    .first()
                )
                printer_now[sn] = {
                    "current_ip": p["ip_address"],
                    "last_ok": last_task["task_timestamp"].isoformat() if last_task else None,
                }
        except LookupError:
            pass  # inventory app не установлен

    # Аннотируем ip_lost и autofill_lost текущим статусом
    for item in ip_lost:
        sn = item.get("serial_number", "")
        now_info = printer_now.get(sn)
        if now_info and now_info["current_ip"]:
            item["recoverable"] = True
            item["current_ip"] = now_info["current_ip"]
            item["last_poll"] = now_info["last_ok"]
        else:
            item["recoverable"] = False

    for item in autofill_lost:
        sn = item.get("serial_number", "")
        now_info = printer_now.get(sn)
        if now_info and now_info["current_ip"] and now_info["last_ok"]:
            item["recoverable"] = True
            item["current_ip"] = now_info["current_ip"]
            item["last_poll"] = now_info["last_ok"]
        else:
            item["recoverable"] = False

    ip_gained.sort(key=lambda x: x["inventory_number"])
    ip_lost.sort(key=lambda x: x["inventory_number"])
    autofill_gained.sort(key=lambda x: x["inventory_number"])
    autofill_lost.sort(key=lambda x: x["inventory_number"])

    recoverable_ip = sum(1 for x in ip_lost if x.get("recoverable"))
    recoverable_autofill = sum(1 for x in autofill_lost if x.get("recoverable"))

    resp.update(
        {
            "ip_gained": ip_gained,
            "ip_lost": ip_lost,
            "autofill_gained": autofill_gained,
            "autofill_lost": autofill_lost,
            "recoverable_ip_count": recoverable_ip,
            "recoverable_autofill_count": recoverable_autofill,
        }
    )

    return JsonResponse(resp)


def _annotate_anomalies_api(reports, current_month, threshold=2000):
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
    from django.db.models import Avg, Count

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


# Сентинел "(Пустые)" в множественном выборе ColumnFilter
EMPTY_SENTINEL = "__empty__"

# Оператор из ColumnFilter (<key>__op) → Django lookup
TEXT_OP_LOOKUPS = {
    "contains": "icontains",
    "ncontains": "icontains",  # применяется через exclude
    "eq": "iexact",
    "startswith": "istartswith",
}


def _apply_text_filter(qs, g, param_key, field_name):
    """Колонный фильтр: <key> (текст + __op), <key>__in (точный список, __empty__, op=nin)."""
    multi_value = g.get(f"{param_key}__in", "").strip()
    # Пробелы не обрезаем: "иркутск " (с пробелом) — осознанная граница слова
    single_value = g.get(param_key, "")
    op = g.get(f"{param_key}__op", "").strip()

    if multi_value:
        values = [v.strip() for v in multi_value.split("||") if v.strip()]
        if not values:
            return qs
        include_empty = EMPTY_SENTINEL in values
        values = [v for v in values if v != EMPTY_SENTINEL]
        cond = Q()
        for value in values:
            normalized = " ".join(value.split())
            cond |= Q(**{f"{field_name}__iexact": normalized})
        if include_empty:
            cond |= Q(**{field_name: ""}) | Q(**{f"{field_name}__isnull": True})
        return qs.exclude(cond) if op == "nin" else qs.filter(cond)

    if single_value.strip():
        lookup = TEXT_OP_LOOKUPS.get(op, "icontains")
        condition = {f"{field_name}__{lookup}": single_value}
        return qs.exclude(**condition) if op == "ncontains" else qs.filter(**condition)

    return qs


def _apply_numeric_filter(qs, g, param_key, field_name):
    """Числовой колонный фильтр: операторы eq/gt/gte/lt/lte/range (a..b), __in с op=nin,
    плюс старые форматы: точное число, диапазон "a-b", список через запятую."""
    multi_raw = (g.get(f"{param_key}__in") or "").strip()
    single_raw = (g.get(param_key) or "").strip()
    op = g.get(f"{param_key}__op", "").strip()
    raw = multi_raw or single_raw
    if not raw:
        return qs

    def _ints(parts):
        return [int(v.strip()) for v in parts if v.strip().lstrip("-").isdigit()]

    if multi_raw or "||" in raw:
        sep = "||" if "||" in raw else ","
        values = _ints(raw.split(sep))
        if values:
            kw = {f"{field_name}__in": values}
            return qs.exclude(**kw) if op == "nin" else qs.filter(**kw)
        return qs

    if op == "range" and ".." in raw:
        nums = _ints(raw.split("..", 1))
        if len(nums) == 2:
            a, b = sorted(nums)
            return qs.filter(**{f"{field_name}__gte": a, f"{field_name}__lte": b})
        return qs

    if op in {"gt", "gte", "lt", "lte"} and re.fullmatch(r"-?\d+", raw):
        return qs.filter(**{f"{field_name}__{op}": int(raw)})

    # Старые форматы (и op=eq)
    if "," in raw:
        values = _ints(raw.split(","))
        if values:
            return qs.filter(**{f"{field_name}__in": values})
        return qs
    if re.fullmatch(r"-?\d+", raw):
        return qs.filter(**{field_name: int(raw)})
    m = re.fullmatch(r"(-?\d+)\s*-\s*(-?\d+)", raw)
    if m:
        a, b = sorted(int(x) for x in m.groups())
        return qs.filter(**{f"{field_name}__gte": a, f"{field_name}__lte": b})
    return qs


@login_required
@api_month_detail_schema
@permission_required("monthly_report.access_monthly_report", raise_exception=True)
def api_month_detail(request, year, month):
    """
    API endpoint для получения данных месяца (для Vue.js компонента)
    """
    params = filter_params(request)
    from datetime import date

    from django.core.paginator import Paginator

    try:
        month_date = date(int(year), int(month), 1)
    except ValueError:
        return JsonResponse({"ok": False, "error": "Invalid date"}, status=400)

    # Проверяем права на управление видимостью месяцев
    can_manage_months = request.user.has_perm("monthly_report.can_manage_month_visibility")

    # Если нет прав на управление видимостью, проверяем публикацию
    if not can_manage_months:
        month_control = MonthControl.objects.filter(month=month_date).first()
        is_published = month_control.is_published if month_control else False

        if not is_published:
            return JsonResponse(
                {"ok": False, "error": "Этот месяц еще не опубликован. Обратитесь к администратору."}, status=403
            )

    # Базовый queryset
    qs = MonthlyReport.objects.filter(month__year=year, month__month=month)

    # Общий поиск
    q = params.get("q", "").strip()
    if q:
        qs = qs.filter(
            Q(organization__icontains=q)
            | Q(branch__icontains=q)
            | Q(city__icontains=q)
            | Q(address__icontains=q)
            | Q(glpi_location__icontains=q)
            | Q(equipment_model__icontains=q)
            | Q(serial_number__icontains=q)
            | Q(inventory_number__icontains=q)
        )

    # Фильтры по столбцам (текстовые поля)
    filter_fields = {
        "org": "organization",
        "branch": "branch",
        "city": "city",
        "address": "address",
        "glpi_addr": "glpi_location",
        "model": "equipment_model",
        "serial": "serial_number",
        "inv": "inventory_number",
        # total обрабатывается отдельно ниже как числовое поле
    }

    # До колонных фильтров — для вариантов колонок без их собственного фильтра (как в Excel)
    qs_before_column_filters = qs

    for param_key, field_name in filter_fields.items():
        qs = _apply_text_filter(qs, params, param_key, field_name)

    # Числовые фильтры
    qs = _apply_numeric_filter(qs, params, "num", "order_number")
    qs = _apply_numeric_filter(qs, params, "total", "total_prints")

    # Сортировка
    sort_map = {
        "org": "organization",
        "branch": "branch",
        "city": "city",
        "address": "address",
        "glpi_addr": "glpi_location",
        "model": "equipment_model",
        "serial": "serial_number",
        "inv": "inventory_number",
        "total": "total_prints",
        "k1": "k1",
        "k2": "k2",
        "num": "order_number",
    }

    sort_param = params.get("sort", "num")
    if sort_param.startswith("-"):
        sort_field = sort_param[1:]
        descending = True
    else:
        sort_field = sort_param
        descending = False

    if sort_field in sort_map:
        order_by = f"-{sort_map[sort_field]}" if descending else sort_map[sort_field]
        qs = qs.order_by(order_by)
    else:
        qs = qs.order_by("order_number")

    # Фильтр по аномалиям (если запрошен)
    show_anomalies = params.get("show_anomalies") == "true"
    if show_anomalies:
        # Получаем все серийные номера для расчета среднего
        all_reports = list(qs)
        anomaly_flags = _annotate_anomalies_api(all_reports, month_date, threshold=2000)
        # Фильтруем только аномальные
        anomaly_ids = [report_id for report_id, info in anomaly_flags.items() if info.get("is_anomaly", False)]
        qs = qs.filter(id__in=anomaly_ids)

    # Сохраняем отфильтрованный queryset для формирования choices (кросс-фильтрация)
    # Это queryset содержит все примененные фильтры: по столбцам, поиску, аномалиям
    base_qs_for_choices = qs

    # Сохраняем флаг фильтра незаполненных (будет применен после вычисления allowed полей)
    show_unfilled = params.get("show_unfilled") == "true"

    # Получаем дубли до пагинации
    duplicate_groups = _get_duplicate_groups(month_date)

    # ВАЖНО: Всегда получаем ВСЕ записи без пагинации
    # Пагинация будет применена один раз в конце после сериализации и фильтрации
    # Это необходимо потому что:
    # 1. Фильтр show_unfilled работает на уровне Python (не SQL)
    # 2. Нужно правильно посчитать total для пагинации
    all_reports_list = list(qs)

    # Вычисляем аномалии для отчетов
    anomaly_flags = _annotate_anomalies_api(all_reports_list, month_date, threshold=2000)

    # Проверяем права редактирования
    can_start = request.user.has_perm("monthly_report.edit_counters_start")
    can_end = request.user.has_perm("monthly_report.edit_counters_end")

    # Формируем set разрешенных полей по правам
    allowed_by_perm = set()
    if can_start:
        allowed_by_perm |= {"a4_bw_start", "a4_color_start", "a3_bw_start", "a3_color_start"}
    if can_end:
        allowed_by_perm |= {"a4_bw_end", "a4_color_end", "a3_bw_end", "a3_color_end"}

    # Bulk-резолв: какие серийники относятся к USB-принтерам — для бейджа USB·AUTO
    from inventory.models import Printer as _Printer

    _all_serials = {(r.serial_number or "").strip() for r in all_reports_list if r.serial_number}
    _usb_serials = set()
    if _all_serials:
        _usb_serials = set(
            _Printer.objects.filter(
                serial_number__in=_all_serials,
                connection_type="USB",
                is_active=True,
            ).values_list("serial_number", flat=True)
        )

    # Сериализуем записи и применяем фильтр незаполненных если нужно
    # Спецификации и исключения по серийникам - двумя запросами на месяц, а не по запросу на строку
    prefetch_spec_caches((r.equipment_model for r in all_reports_list), (r.serial_number for r in all_reports_list))
    # Позиция строки в группе дублей: report_id -> (ключ группы, позиция, размер группы)
    dup_by_report = {
        report_id: (key, position, len(positions))
        for key, positions in duplicate_groups.items()
        for report_id, position in positions
    }
    reports = []
    for report in all_reports_list:
        # Определяем позицию в группе дублей
        dup_info = None
        is_dup = False
        dup_position = 0
        if report.id in dup_by_report:
            (serial, inv), position, group_size = dup_by_report[report.id]
            is_dup = True
            dup_position = position
            dup_info = {
                "group_key": f"{serial}_{inv}",
                "position": position,
                "total_in_group": group_size,
                "is_first": position == 0,
            }

        # Вычисляем разрешенные поля для этого отчета
        # 1. Ограничения по дублям
        if is_dup:
            if dup_position == 0:
                # Первая строка в группе дублей - только A4
                allowed_by_dup = {"a4_bw_start", "a4_bw_end", "a4_color_start", "a4_color_end"}
            else:
                # Остальные строки в группе дублей - только A3
                allowed_by_dup = {"a3_bw_start", "a3_bw_end", "a3_color_start", "a3_color_end"}
        else:
            # Обычная строка - без ограничений по дублям
            allowed_by_dup = COUNTER_FIELDS

        # 2. Ограничения по модели устройства
        spec = get_spec_for_model_name(report.equipment_model)
        allowed_by_spec = allowed_counter_fields(spec)

        # 3. Итоговые разрешения = пересечение всех ограничений
        allowed_final = allowed_by_perm & allowed_by_dup
        # Применяем ограничения по спецификации только если они установлены
        if allowed_by_spec:
            allowed_final &= allowed_by_spec

        # 4. Автоблокировка end-полей для автоматически опрашиваемых принтеров
        auto_locked = is_auto_locked(report, request.user)
        if auto_locked:
            allowed_final -= {f for f in allowed_final if f.endswith("_end")}

        # would_be_auto_locked: была бы блокировка для обычного пользователя
        # (без учёта прав override_auto_lock и SerialEditOverride)
        # Нужен для показа кнопки toggle override пользователям с override_auto_lock
        would_be_auto_locked = _would_be_auto_locked(report, spec)
        # Проверяем активный SerialEditOverride
        override = get_serial_override(report.serial_number)
        serial_override_active = bool(override and override.is_active and override.allow_manual_edit)

        # Фильтр незаполненных: проверяем только разрешенные end поля
        if show_unfilled:
            # Получаем разрешенные end поля
            allowed_end_fields = {f for f in allowed_final if f.endswith("_end")}
            # Проверяем есть ли незаполненные среди разрешенных
            has_unfilled = False
            for field in allowed_end_fields:
                if getattr(report, field, 0) == 0:
                    has_unfilled = True
                    break
            # Если все разрешенные end поля заполнены - пропускаем запись
            if not has_unfilled:
                continue

        # Формируем словарь ui_allow_* флагов
        ui_allow = {}
        for field in COUNTER_FIELDS:
            ui_allow[f"ui_allow_{field}"] = field in allowed_final

        reports.append(
            {
                "id": report.id,
                "month": report.month.isoformat(),
                "order_number": report.order_number,
                "organization": report.organization,
                "branch": report.branch,
                "city": report.city,
                "address": report.address,
                "glpi_location": report.glpi_location,
                "equipment_model": report.equipment_model,
                "serial_number": report.serial_number,
                "inventory_number": report.inventory_number,
                # Счётчики
                "a4_bw_start": report.a4_bw_start,
                "a4_bw_end": report.a4_bw_end,
                "a4_color_start": report.a4_color_start,
                "a4_color_end": report.a4_color_end,
                "a3_bw_start": report.a3_bw_start,
                "a3_bw_end": report.a3_bw_end,
                "a3_color_start": report.a3_color_start,
                "a3_color_end": report.a3_color_end,
                # Флаги ручного редактирования
                "a4_bw_end_manual": report.a4_bw_end_manual,
                "a4_color_end_manual": report.a4_color_end_manual,
                "a3_bw_end_manual": report.a3_bw_end_manual,
                "a3_color_end_manual": report.a3_color_end_manual,
                # Авто значения
                "a4_bw_end_auto": report.a4_bw_end_auto,
                "a4_color_end_auto": report.a4_color_end_auto,
                "a3_bw_end_auto": report.a3_bw_end_auto,
                "a3_color_end_auto": report.a3_color_end_auto,
                "total_prints": report.total_prints,
                "k1": report.k1,
                "k2": report.k2,
                # Информация о дублях
                "duplicate_info": dup_info,
                # Информация для бейджей IP·AUTO / USB·AUTO
                "device_ip": report.device_ip,
                "is_usb": (report.serial_number or "").strip() in _usb_serials,
                "inventory_last_ok": report.inventory_last_ok.isoformat() if report.inventory_last_ok else None,
                # Аномалия (на основе исторического среднего)
                "is_anomaly": anomaly_flags.get(report.id, {}).get("is_anomaly", False),
                "anomaly_info": anomaly_flags.get(report.id),
                # Автоблокировка end-полей
                "auto_locked": auto_locked,
                "would_be_auto_locked": would_be_auto_locked,
                "serial_override_active": serial_override_active,
                # ui_allow_* флаги
                **ui_allow,
            }
        )

    # Обработка пагинации и choices
    per_page = params.get("per_page", "100")
    page_num = params.get("page", "1")

    try:
        per_page = int(per_page) if per_page != "all" else 10000
    except ValueError:
        per_page = 100

    try:
        page_num = int(page_num)
    except ValueError:
        page_num = 1

    # Choices для фильтров (на основе отфильтрованных данных для кросс-фильтрации)
    if show_unfilled:
        # Собираем ID всех записей которые попали в reports (прошли show_unfilled фильтр)
        # ВАЖНО: делаем это ДО пагинации, чтобы choices содержали все доступные значения
        all_filtered_ids = [r["id"] for r in reports]
        # Применяем фильтр по ID к base queryset для формирования choices
        qs_for_choices = base_qs_for_choices.filter(id__in=all_filtered_ids)

        # Применяем пагинацию к списку сериализованных записей
        paginator = Paginator(reports, per_page)
        page_obj = paginator.get_page(page_num)
        reports = list(page_obj)
    else:
        # Обычный режим без show_unfilled - choices из base_qs_for_choices
        qs_for_choices = base_qs_for_choices

        # Применяем пагинацию к списку сериализованных записей
        paginator = Paginator(reports, per_page)
        page_obj = paginator.get_page(page_num)
        reports = list(page_obj)

    def _choices_qs(exclude_param):
        """Варианты колонки: фильтры всех остальных колонок, но без фильтра самой колонки (как в Excel).
        В спецрежимах (show_unfilled/show_anomalies) — как раньше, по полностью отфильтрованным данным."""
        if show_unfilled or show_anomalies:
            return qs_for_choices
        cqs = qs_before_column_filters
        for pk, fn in filter_fields.items():
            if pk != exclude_param:
                cqs = _apply_text_filter(cqs, params, pk, fn)
        if exclude_param != "num":
            cqs = _apply_numeric_filter(cqs, params, "num", "order_number")
        if exclude_param != "total":
            cqs = _apply_numeric_filter(cqs, params, "total", "total_prints")
        return cqs

    choices = {
        "org": sorted(set(_choices_qs("org").values_list("organization", flat=True).distinct())),
        "branch": sorted(set(_choices_qs("branch").values_list("branch", flat=True).distinct())),
        "city": sorted(set(_choices_qs("city").values_list("city", flat=True).distinct())),
        "address": sorted(set(_choices_qs("address").values_list("address", flat=True).distinct())),
        "glpi_addr": sorted(
            set(_choices_qs("glpi_addr").exclude(glpi_location="").values_list("glpi_location", flat=True).distinct())
        ),
        "model": sorted(set(_choices_qs("model").values_list("equipment_model", flat=True).distinct())),
        "serial": sorted(set(_choices_qs("serial").values_list("serial_number", flat=True).distinct())),
        "inv": sorted(set(_choices_qs("inv").values_list("inventory_number", flat=True).distinct())),
        "total": sorted(set(_choices_qs("total").values_list("total_prints", flat=True).distinct())),
    }

    return JsonResponse(
        {
            "ok": True,
            "reports": reports,
            "pagination": {
                "total": paginator.count,
                "per_page": per_page,
                "current_page": page_obj.number,
                "total_pages": paginator.num_pages,
                "has_next": page_obj.has_next(),
                "has_previous": page_obj.has_previous(),
            },
            "choices": choices,
            # is_editable, edit_until, auto_sync_enabled, is_published, permissions
            **_month_page_state(request.user, month_date),
        },
        # Кириллица как есть, а не \uXXXX: ответ на 100 строк ~на треть меньше
        json_dumps_params={"ensure_ascii": False},
    )


@login_required
@permission_required("monthly_report.access_monthly_report", raise_exception=True)
@permission_required("monthly_report.can_reset_auto_polling", raise_exception=True)
@require_http_methods(["POST"])
def reset_manual_flags(request):
    """
    Сбросить флаги ручного редактирования для записи отчета.
    Возвращает принтер на автоматический опрос.
    Требуется право can_reset_auto_polling
    """
    data = json.loads(request.body)
    report_id = data.get("report_id")

    if not report_id:
        return JsonResponse({"success": False, "error": "report_id обязателен"}, status=400)

    try:
        report = MonthlyReport.objects.get(pk=report_id)
    except MonthlyReport.DoesNotExist:
        return JsonResponse({"success": False, "error": "Отчет не найден"}, status=404)

    # Сброс переписывает счётчики конца месяца — только в открытом месяце
    mc = MonthControl.objects.filter(month=report.month).first()
    if not (mc and mc.is_editable):
        return JsonResponse({"success": False, "error": "Месяц закрыт для редактирования"}, status=403)

    # Список полей для сброса
    counter_fields = [
        ("a4_bw_end", "A4 ч/б конец"),
        ("a4_color_end", "A4 цвет конец"),
        ("a3_bw_end", "A3 ч/б конец"),
        ("a3_color_end", "A3 цвет конец"),
    ]

    # Сбрасываем флаги и логируем изменения
    reset_count = 0
    for field_name, field_label in counter_fields:
        manual_flag = f"{field_name}_manual"

        # Проверяем, был ли флаг установлен
        if getattr(report, manual_flag, False):
            # Получаем старое и новое значения
            old_value = getattr(report, field_name, 0)
            auto_value = getattr(report, f"{field_name}_auto", 0)

            # Сбрасываем флаг
            setattr(report, manual_flag, False)

            # Обновляем счетчик на автоматическое значение
            setattr(report, field_name, auto_value)

            # Логируем изменение
            AuditService.log_counter_change(
                monthly_report=report,
                user=request.user,
                field_name=field_name,
                old_value=old_value,
                new_value=auto_value,
                request=request,
                change_source="manual",
                comment="Сброс флага ручного редактирования - возврат на автоопрос",
            )

            reset_count += 1

    report.save()

    # *_end мог поменяться — пересчитываем итог группы, иначе total_prints остаётся старым
    recompute_for_report(report)
    report.refresh_from_db(fields=["total_prints"])

    return JsonResponse(
        {
            "success": True,
            "message": f"Сброшено флагов: {reset_count}. Принтер возвращен на автоматический опрос.",
            "reset_count": reset_count,
            "total_prints": report.total_prints,
        }
    )


@login_required
@api_toggle_serial_override_schema
@permission_required("monthly_report.override_auto_lock", raise_exception=True)
@require_http_methods(["POST"])
def api_toggle_serial_override(request):
    """
    Создать или удалить SerialEditOverride для серийного номера.
    Позволяет пользователю с правом override_auto_lock разблокировать/заблокировать
    ручное редактирование end-полей для конкретного серийника.
    """
    data = json.loads(request.body)
    serial_number = (data.get("serial_number") or "").strip()
    allow = data.get("allow", True)

    if not serial_number:
        return JsonResponse({"ok": False, "error": "serial_number обязателен"}, status=400)

    if allow:
        mode = data.get("mode", "permanent")  # 'this_month' | 'permanent' | 'until_date'

        if mode == "this_month":
            year = data.get("year")
            month = data.get("month")
            if not year or not month:
                return JsonResponse(
                    {"ok": False, "error": "year и month обязательны для режима this_month"}, status=400
                )
            last_day = calendar.monthrange(int(year), int(month))[1]
            expires_at = timezone.make_aware(datetime(int(year), int(month), last_day, 23, 59, 59))
        elif mode == "until_date":
            raw = data.get("expires_at")
            if not raw:
                return JsonResponse({"ok": False, "error": "expires_at обязателен для режима until_date"}, status=400)
            expires_at = datetime.fromisoformat(raw)
            if timezone.is_naive(expires_at):
                expires_at = timezone.make_aware(expires_at)
        else:  # permanent
            expires_at = None

        SerialEditOverride.objects.update_or_create(
            serial_number=serial_number,
            defaults={
                "allow_manual_edit": True,
                "created_by": request.user,
                "expires_at": expires_at,
            },
        )
    else:
        SerialEditOverride.objects.filter(serial_number__iexact=serial_number).delete()

    # Очищаем кэш SerialEditOverride
    clear_serial_override_cache()

    return JsonResponse({"ok": True, "serial_override_active": allow})


@login_required
@api_toggle_month_published_schema
@permission_required("monthly_report.can_manage_month_visibility", raise_exception=True)
@require_http_methods(["POST"])
def api_toggle_month_published(request):
    """
    Переключение статуса публикации месяца.
    Только пользователи с правом can_manage_month_visibility могут управлять публикацией.
    """
    try:
        data = json.loads(request.body)
        year = data.get("year")
        month = data.get("month")
        is_published = data.get("is_published")

        if not year or not month:
            return JsonResponse({"success": False, "error": "Требуются параметры year и month"}, status=400)

        if is_published is None:
            return JsonResponse({"success": False, "error": "Требуется параметр is_published"}, status=400)

        # Создаём дату месяца (первое число)
        month_date = date(int(year), int(month), 1)

        # Получаем или создаём MonthControl
        month_control, created = MonthControl.objects.get_or_create(month=month_date)

        # Обновляем статус публикации
        month_control.is_published = is_published
        month_control.save()

        action = "опубликован" if is_published else "скрыт"
        logger.info(f"Месяц {month_date} {action} пользователем {request.user.username}")

        return JsonResponse({"success": True, "message": f"Месяц успешно {action}", "is_published": is_published})

    except Exception as e:
        logger.exception(f"Ошибка при изменении статуса публикации месяца: {e}")
        return JsonResponse({"success": False, "error": str(e)}, status=500)


@login_required
@api_toggle_auto_sync_schema
@permission_required("monthly_report.can_manage_month_visibility", raise_exception=True)
@require_http_methods(["POST"])
def api_toggle_auto_sync(request):
    """
    Переключение флага автосинхронизации для месяца.
    Только пользователи с правом can_manage_month_visibility могут управлять автосинхронизацией.
    """
    try:
        data = json.loads(request.body)
        year = data.get("year")
        month = data.get("month")
        auto_sync_enabled = data.get("auto_sync_enabled")

        if not year or not month:
            return JsonResponse({"success": False, "error": "Требуются параметры year и month"}, status=400)

        if auto_sync_enabled is None:
            return JsonResponse({"success": False, "error": "Требуется параметр auto_sync_enabled"}, status=400)

        # Создаём дату месяца (первое число)
        month_date = date(int(year), int(month), 1)

        # Получаем или создаём MonthControl
        month_control, created = MonthControl.objects.get_or_create(month=month_date)

        # Обновляем флаг автосинхронизации
        month_control.auto_sync_enabled = auto_sync_enabled
        month_control.save()

        action = "включена" if auto_sync_enabled else "отключена"
        logger.info(f"Автосинхронизация для месяца {month_date} {action} пользователем {request.user.username}")

        return JsonResponse(
            {"success": True, "message": f"Автосинхронизация успешно {action}", "auto_sync_enabled": auto_sync_enabled}
        )

    except Exception as e:
        logger.exception(f"Ошибка при изменении флага автосинхронизации: {e}")
        return JsonResponse({"success": False, "error": str(e)}, status=500)


@login_required
@api_delete_month_schema
@permission_required("monthly_report.can_delete_month", raise_exception=True)
@require_http_methods(["POST"])
def api_delete_month(request):
    """
    Удаление месяца и всех связанных данных.
    Только пользователи с правом can_delete_month могут удалять месяцы.

    ВНИМАНИЕ: Удаляет ВСЕ данные месяца безвозвратно:
    - Все записи MonthlyReport
    - MonthControl
    - Логи изменений (CounterChangeLog)
    """
    bulk_log = None
    try:
        data = json.loads(request.body)
        year = data.get("year")
        month = data.get("month")

        if not year or not month:
            return JsonResponse({"success": False, "error": "Требуются параметры year и month"}, status=400)

        # Создаём дату месяца (первое число)
        month_date = date(int(year), int(month), 1)

        # Подсчитываем количество записей для логирования
        reports_count = MonthlyReport.objects.filter(month=month_date).count()

        if reports_count == 0:
            return JsonResponse({"success": False, "error": "Месяц не найден или уже удалён"}, status=404)

        # Начинаем логирование операции удаления
        bulk_log = AuditService.start_bulk_operation(
            user=request.user,
            operation_type="month_delete",
            operation_params={
                "year": year,
                "month": month,
                "month_str": month_date.strftime("%Y-%m"),
            },
            request=request,
            month=month_date,
        )

        # Удаляем все связанные данные
        # Django автоматически удалит связанные записи через CASCADE
        MonthlyReport.objects.filter(month=month_date).delete()
        MonthControl.objects.filter(month=month_date).delete()

        # Завершаем логирование
        AuditService.finish_bulk_operation(
            bulk_log=bulk_log, records_affected=reports_count, fields_changed=[], success=True
        )

        logger.warning(
            f"Месяц {month_date.strftime('%Y-%m')} удалён пользователем {request.user.username}. "
            f"Удалено записей: {reports_count}"
        )

        return JsonResponse(
            {
                "success": True,
                "message": f'Месяц {month_date.strftime("%B %Y")} успешно удалён',
                "deleted_records": reports_count,
            }
        )

    except Exception as e:
        logger.exception(f"Ошибка при удалении месяца: {e}")

        # Логируем ошибку если bulk_log был создан
        if bulk_log:
            AuditService.finish_bulk_operation(
                bulk_log=bulk_log, records_affected=0, fields_changed=[], success=False, error_message=str(e)
            )

        return JsonResponse({"success": False, "error": f"Ошибка при удалении: {str(e)}"}, status=500)


@login_required
@api_month_users_stats_schema
@permission_required("monthly_report.view_monthly_report_metrics", raise_exception=True)
def api_month_users_stats(request, year: int, month: int):
    """
    API endpoint для получения статистики по пользователям за месяц.
    Возвращает список пользователей и количество УНИКАЛЬНЫХ УСТРОЙСТВ которые они редактировали:

    Логика подсчета:
    - Каждое устройство считается только один раз, даже если его редактировали несколько раз
    - Устройство попадает либо в edited_auto, либо в filled_empty (не в оба одновременно)
    - Определяем тип изменения по ПЕРВОМУ изменению каждого поля устройства:
      * Если первое изменение поля было с old_value > 0 - это редактирование авто/существующего
      * Если первое изменение поля было с old_value = 0 - это заполнение пустого
    - Последующие корректировки своего ввода НЕ считаются "редактированием авто"
    - Устройство попадает в edited_auto только если хотя бы для одного поля
      первое изменение было с old_value > 0

    Результат:
    - edited_auto_count: уникальные устройства где редактировались автоматические значения
    - filled_empty_count: уникальные устройства где заполнялись только пустые поля
    - changes_count: всего уникальных устройств (edited_auto + filled_empty, без пересечений)

    Требуется право view_monthly_report_metrics.
    """
    try:
        month_date = date(int(year), int(month), 1)

        # Получаем все изменения за месяц, отсортированные по времени (важно для определения первого)
        changes = (
            CounterChangeLog.objects.filter(
                monthly_report__month=month_date, change_source="manual"  # Только ручные изменения
            )
            .select_related("user", "monthly_report")
            .order_by("timestamp")
        )

        # Сначала определяем тип изменения для каждого поля каждого устройства
        # по ПЕРВОМУ изменению этого поля
        # Ключ: (report_id, field_name), Значение: bool (True = первое изменение было с old_value > 0)
        # Поля *_start никогда не бывают «автоматическими» — они из импорта/создания отчёта.
        _auto_fields = {"a4_bw_end", "a4_color_end", "a3_bw_end", "a3_color_end"}
        first_change_was_auto = {}

        for change in changes:
            key = (change.monthly_report_id, change.field_name)
            if key not in first_change_was_auto:
                # Это первое изменение данного поля - запоминаем был ли old_value > 0
                old_value = change.old_value or 0
                first_change_was_auto[key] = old_value > 0 and change.field_name in _auto_fields

        # Теперь группируем по пользователям и устройствам
        from collections import defaultdict

        users_dict = defaultdict(
            lambda: {
                "username": None,
                "first_name": "",
                "last_name": "",
                "devices_info": {},  # {report_id: {'has_edited_auto': bool}}
            }
        )

        for change in changes:
            if not change.user:
                continue

            username = change.user.username
            user_stat = users_dict[username]

            # Сохраняем информацию о пользователе
            if not user_stat["username"]:
                user_stat["username"] = username
                user_stat["first_name"] = change.user.first_name or ""
                user_stat["last_name"] = change.user.last_name or ""

            # ID устройства (monthly_report)
            report_id = change.monthly_report_id

            # Инициализируем информацию об устройстве если её нет
            if report_id not in user_stat["devices_info"]:
                user_stat["devices_info"][report_id] = {"has_edited_auto": False}

            # Проверяем тип изменения по первому изменению данного поля
            key = (report_id, change.field_name)
            if first_change_was_auto.get(key, False):
                # Первое изменение этого поля было с ненулевым old_value
                # Значит это было редактирование авто/существующего значения
                user_stat["devices_info"][report_id]["has_edited_auto"] = True

        # Получаем ФИО из таблицы AllowedUser
        from access.models import AllowedUser

        usernames = list(users_dict.keys())
        allowed_users = {
            au.username: au.full_name for au in AllowedUser.objects.filter(username__in=usernames) if au.full_name
        }

        # Формируем результат - подсчитываем уникальные устройства по категориям
        users_data = []
        for username, stat in users_dict.items():
            # Приоритет: full_name из AllowedUser -> first_name + last_name -> username
            full_name = allowed_users.get(username)

            if not full_name:
                full_name = f"{stat['first_name']} {stat['last_name']}".strip()

            if not full_name:
                full_name = username

            # Разделяем устройства на категории с приоритетом у edited_auto
            edited_auto_devices = set()
            filled_empty_devices = set()

            for report_id, info in stat["devices_info"].items():
                if info["has_edited_auto"]:
                    # Устройство редактировалось с автоматическим значением
                    edited_auto_devices.add(report_id)
                else:
                    # Устройство только заполнялось (все изменения были с пустыми значениями)
                    filled_empty_devices.add(report_id)

            users_data.append(
                {
                    "username": username,
                    "full_name": full_name,
                    "changes_count": len(edited_auto_devices) + len(filled_empty_devices),  # Всего уникальных устройств
                    "edited_auto_count": len(edited_auto_devices),  # Уникальные устройства с редактированием авто
                    "filled_empty_count": len(filled_empty_devices),  # Уникальные устройства только с заполнением
                }
            )

        # Сортируем по общему количеству устройств
        users_data.sort(key=lambda x: x["changes_count"], reverse=True)

        return JsonResponse(
            {
                "ok": True,
                "users": users_data,
                "total_users": len(users_data),
                "total_changes": sum(u["changes_count"] for u in users_data),
                "total_edited_auto": sum(u["edited_auto_count"] for u in users_data),
                "total_filled_empty": sum(u["filled_empty_count"] for u in users_data),
            }
        )

    except Exception as e:
        logger.exception(f"Ошибка при получении статистики пользователей: {e}")
        return JsonResponse({"ok": False, "error": str(e)}, status=500)


@login_required
@permission_required("monthly_report.view_monthly_report_metrics", raise_exception=True)
def month_changes_view(request, year: int, month: int):
    """
    Страница просмотра всех изменений месяца с фильтрацией (Vue.js компонент).
    """
    month_names = [
        "Январь",
        "Февраль",
        "Март",
        "Апрель",
        "Май",
        "Июнь",
        "Июль",
        "Август",
        "Сентябрь",
        "Октябрь",
        "Ноябрь",
        "Декабрь",
    ]

    # Получаем разрешения пользователя
    permissions = {
        "can_reset_auto_polling": request.user.has_perm("monthly_report.can_reset_auto_polling"),
    }

    context = {
        "year": year,
        "month": month,
        "month_name": month_names[month - 1] if 1 <= month <= 12 else "Неизвестно",
        "permissions": json.dumps(permissions),
    }
    return render(request, "monthly_report/month_changes_vue.html", context)


@login_required
@api_month_changes_list_schema
@permission_required("monthly_report.view_monthly_report_metrics", raise_exception=True)
def api_month_changes_list(request, year: int, month: int):
    """
    API endpoint для получения списка всех изменений месяца.
    Возвращает плоский список изменений для клиентской фильтрации и группировки.
    Требуется право view_monthly_report_metrics.
    """
    try:
        month_date = date(int(year), int(month), 1)

        # Получаем все изменения за месяц
        changes = (
            CounterChangeLog.objects.filter(
                monthly_report__month=month_date, change_source="manual"  # Только ручные изменения
            )
            .select_related("user", "monthly_report")
            .order_by("-timestamp")
        )

        # Получаем ФИО из таблицы AllowedUser для всех пользователей
        from access.models import AllowedUser

        usernames = list(set(c.user.username for c in changes if c.user))
        allowed_users = {
            au.username: au.full_name for au in AllowedUser.objects.filter(username__in=usernames) if au.full_name
        }

        field_labels = {
            "a4_bw_start": "A4 ч/б начало",
            "a4_bw_end": "A4 ч/б конец",
            "a4_color_start": "A4 цвет начало",
            "a4_color_end": "A4 цвет конец",
            "a3_bw_start": "A3 ч/б начало",
            "a3_bw_end": "A3 ч/б конец",
            "a3_color_start": "A3 цвет начало",
            "a3_color_end": "A3 цвет конец",
        }

        # Определяем тип первого изменения для каждого (report, field):
        # только первое ручное изменение поля определяет, было ли значение автоматическим.
        # Последующие правки — корректировки ранее введённого вручную значения.
        # Поля *_start никогда не бывают «автоматическими» — они из импорта/создания отчёта.
        _auto_fields = {"a4_bw_end", "a4_color_end", "a3_bw_end", "a3_color_end"}
        first_change_was_auto = {}
        for change in sorted(changes, key=lambda c: c.timestamp):
            key = (change.monthly_report_id, change.field_name)
            if key not in first_change_was_auto:
                old_value = change.old_value or 0
                first_change_was_auto[key] = old_value > 0 and change.field_name in _auto_fields

        # Формируем простой список изменений
        changes_list = []
        for change in changes:
            if not change.user:
                continue

            # Получаем полное имя пользователя
            username = change.user.username
            full_name = allowed_users.get(username)
            if not full_name:
                full_name = f"{change.user.first_name} {change.user.last_name}".strip()
            if not full_name:
                full_name = username

            # Определяем тип изменения по первому изменению данного поля
            key = (change.monthly_report_id, change.field_name)
            old_value = change.old_value or 0
            if old_value == 0:
                change_type = "filled_empty"
            elif first_change_was_auto.get(key, False):
                change_type = "edited_auto"
            else:
                change_type = "edited_manual"

            field_label = field_labels.get(change.field_name, change.field_name)

            changes_list.append(
                {
                    "id": change.id,
                    "timestamp": change.timestamp.isoformat(),
                    "user_username": username,
                    "user_full_name": full_name,
                    "field_name": change.field_name,
                    "field_label": field_label,
                    "old_value": change.old_value,
                    "new_value": change.new_value,
                    "change_type": change_type,
                    "change_source": change.change_source,
                    "ip_address": change.ip_address,
                    # Информация об устройстве
                    "report_id": change.monthly_report.id,
                    "organization": change.monthly_report.organization,
                    "branch": change.monthly_report.branch,
                    "city": change.monthly_report.city,
                    "address": change.monthly_report.address,
                    "equipment_model": change.monthly_report.equipment_model,
                    "serial_number": change.monthly_report.serial_number,
                    "inventory_number": change.monthly_report.inventory_number,
                }
            )

        # Собираем информацию о manual flags для всех устройств месяца
        device_manual_flags = {}
        unique_report_ids = set(c.monthly_report.id for c in changes)

        if unique_report_ids:
            reports_with_flags = MonthlyReport.objects.filter(id__in=unique_report_ids).values(
                "serial_number",
                "id",
                "a4_bw_end_manual",
                "a4_color_end_manual",
                "a3_bw_end_manual",
                "a3_color_end_manual",
            )

            for report in reports_with_flags:
                has_flags = (
                    report["a4_bw_end_manual"]
                    or report["a4_color_end_manual"]
                    or report["a3_bw_end_manual"]
                    or report["a3_color_end_manual"]
                )
                device_manual_flags[report["serial_number"]] = {
                    "has_manual_flags": has_flags,
                    "report_id": report["id"],
                }

        return JsonResponse(
            {
                "ok": True,
                "changes": changes_list,
                "total_changes": len(changes_list),
                "device_manual_flags": device_manual_flags,
            }
        )

    except Exception as e:
        logger.exception(f"Ошибка при получении списка изменений: {e}")
        return JsonResponse({"ok": False, "error": str(e)}, status=500)


@login_required
@api_device_report_schema
@permission_required("monthly_report.view_monthly_report_metrics", raise_exception=True)
def api_device_report(request, year: int, month: int, serial_number: str):
    """
    API endpoint для получения данных MonthlyReport конкретного устройства.
    Используется для отображения информации об устройстве и счетчиках.
    """
    try:
        month_date = date(int(year), int(month), 1)

        # Находим отчет для данного устройства в данном месяце
        report = MonthlyReport.objects.filter(month=month_date, serial_number=serial_number).first()

        if not report:
            return JsonResponse({"ok": False, "error": "Отчет для данного устройства не найден"}, status=404)

        # Формируем данные отчета
        report_data = {
            "id": report.id,
            "organization": report.organization,
            "branch": report.branch,
            "city": report.city,
            "address": report.address,
            "equipment_model": report.equipment_model,
            "serial_number": report.serial_number,
            "inventory_number": report.inventory_number,
            "counters": {
                "a4_bw_start": report.a4_bw_start,
                "a4_bw_end": report.a4_bw_end,
                "a4_bw_end_auto": report.a4_bw_end_auto,
                "a4_bw_end_manual": report.a4_bw_end_manual,
                "a4_color_start": report.a4_color_start,
                "a4_color_end": report.a4_color_end,
                "a4_color_end_auto": report.a4_color_end_auto,
                "a4_color_end_manual": report.a4_color_end_manual,
                "a3_bw_start": report.a3_bw_start,
                "a3_bw_end": report.a3_bw_end,
                "a3_bw_end_auto": report.a3_bw_end_auto,
                "a3_bw_end_manual": report.a3_bw_end_manual,
                "a3_color_start": report.a3_color_start,
                "a3_color_end": report.a3_color_end,
                "a3_color_end_auto": report.a3_color_end_auto,
                "a3_color_end_manual": report.a3_color_end_manual,
            },
        }

        return JsonResponse({"ok": True, "report": report_data})

    except Exception as e:
        logger.exception(f"Ошибка при получении данных устройства: {e}")
        return JsonResponse({"ok": False, "error": str(e)}, status=500)


@login_required
@api_start_glpi_export_schema
@permission_required("monthly_report.sync_from_inventory", raise_exception=False)
@require_http_methods(["POST"])
def api_start_glpi_export(request):
    """
    API для запуска выгрузки счетчиков в GLPI.

    POST /monthly-report/api/glpi-export/start/
    Body (optional): {"month": "2024-12-01"}  # ISO format

    Returns:
        {
            'ok': True,
            'task_id': str,  # ID задачи Celery для отслеживания
            'message': str
        }
    """
    try:
        # Проверяем доступность интеграции с GLPI
        try:
            from integrations.tasks import export_monthly_report_to_glpi
        except ImportError:
            return JsonResponse({"ok": False, "error": "Интеграция с GLPI не установлена"}, status=400)

        # Получаем месяц из запроса (опционально)
        month = None
        if request.body:
            try:
                data = json.loads(request.body)
                month = data.get("month")
            except json.JSONDecodeError:
                pass

        # Запускаем асинхронную задачу
        task = export_monthly_report_to_glpi.delay(month=month)

        logger.info(f"Started GLPI export task {task.id}, month={month}")

        return JsonResponse({"ok": True, "task_id": task.id, "message": "Выгрузка запущена"})

    except Exception as e:
        logger.exception(f"Ошибка при запуске выгрузки в GLPI: {e}")
        return JsonResponse({"ok": False, "error": str(e)}, status=500)


@login_required
@api_glpi_export_status_schema
@permission_required("monthly_report.sync_from_inventory", raise_exception=False)
@require_http_methods(["GET"])
def api_glpi_export_status(request, task_id):
    """
    API для получения статуса выгрузки в GLPI.

    GET /monthly-report/api/glpi-export/status/<task_id>/

    Returns:
        {
            'ok': True,
            'state': str,  # PENDING, PROGRESS, SUCCESS, FAILURE
            'current': int,  # Текущее количество обработанных
            'total': int,  # Общее количество
            'percent': int,  # Процент выполнения
            'message': str,  # Сообщение о прогрессе
            'result': dict  # Результат (если завершено)
        }
    """
    try:
        from celery.result import AsyncResult

        # Получаем результат задачи
        task = AsyncResult(task_id)

        response = {
            "ok": True,
            "state": task.state,
        }

        if task.state == "PENDING":
            # Задача в очереди
            response.update({"current": 0, "total": 1, "percent": 0, "message": "Ожидание начала выполнения..."})

        elif task.state == "PROGRESS":
            # Задача выполняется
            info = task.info or {}
            response.update(
                {
                    "current": info.get("current", 0),
                    "total": info.get("total", 1),
                    "percent": info.get("percent", 0),
                    "message": info.get("message", "Выполнение..."),
                }
            )

        elif task.state == "SUCCESS":
            # Задача завершена успешно
            result = task.result or {}
            response.update(
                {
                    "current": result.get("exported", 0),
                    "total": result.get("total", 0),
                    "percent": 100,
                    "message": result.get("message", "Завершено"),
                    "result": result,
                }
            )

        elif task.state == "FAILURE":
            # Задача завершилась с ошибкой
            response.update(
                {
                    "current": 0,
                    "total": 1,
                    "percent": 0,
                    "message": f"Ошибка: {str(task.info)}",
                    "error": str(task.info),
                }
            )

        else:
            # Неизвестное состояние
            response.update({"current": 0, "total": 1, "percent": 0, "message": f"Состояние: {task.state}"})

        return JsonResponse(response)

    except Exception as e:
        logger.exception(f"Ошибка при получении статуса задачи {task_id}: {e}")
        return JsonResponse({"ok": False, "error": str(e)}, status=500)
