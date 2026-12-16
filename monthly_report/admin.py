import calendar
import csv
from datetime import datetime

from django.contrib import admin, messages
from django.db import models
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from inventory.models import Organization

from .models import BulkChangeLog, CounterChangeLog, MonthControl, MonthlyReport
from .models_modelspec import PrinterModelSpec, SerialEditOverride


@admin.register(PrinterModelSpec)
class PrinterModelSpecAdmin(admin.ModelAdmin):
    list_display = ("model_name", "is_color", "paper_format", "enforce", "allow_manual_edit", "updated_at")
    list_filter = ("is_color", "paper_format", "enforce", "allow_manual_edit")
    list_editable = ("allow_manual_edit",)
    search_fields = ("model_name",)


@admin.register(MonthlyReport)
class MonthlyReportAdmin(admin.ModelAdmin):
    # Навигация по датам (по полю month)
    date_hierarchy = "month"

    # Колонки списка
    list_display = (
        "month_fmt",
        "organization",
        "branch",
        "city",
        "equipment_model",
        "serial_number",
        "inventory_number",
        "total_prints",
        "k1_display",
        "k2_display",
    )

    # Фильтры и поиск
    list_filter = ("month", "organization", "city", "branch", "equipment_model")
    search_fields = (
        "organization",
        "branch",
        "city",
        "address",
        "equipment_model",
        "serial_number",
        "inventory_number",
    )

    # Порядок и пагинация
    ordering = ("-month", "organization", "branch", "city", "equipment_model", "serial_number")
    list_per_page = 50

    # Поля, считаемые автоматически (не редактируем вручную)
    readonly_fields = ("total_prints", "k1", "k2")

    # Группировка полей в форме
    fieldsets = (
        (
            _("Общая информация"),
            {
                "fields": (
                    "month",
                    "organization",
                    "branch",
                    "city",
                    "address",
                    "equipment_model",
                    "serial_number",
                    "inventory_number",
                )
            },
        ),
        (_("Показания счётчиков A4"), {"fields": ("a4_bw_start", "a4_bw_end", "a4_color_start", "a4_color_end")}),
        (_("Показания счётчиков A3"), {"fields": ("a3_bw_start", "a3_bw_end", "a3_color_start", "a3_color_end")}),
        (_("Итоги печати"), {"fields": ("total_prints",)}),
        (
            _("SLA / заявки"),
            {
                "fields": (
                    "normative_availability",
                    "actual_downtime",
                    "total_requests",
                    "non_overdue_requests",
                    "k1",
                    "k2",
                )
            },
        ),
    )

    # Действия
    actions = ("export_as_csv", "recalculate_metrics", "rename_organization")

    # ----- Сохранение: как ручная правка на фронте -----

    def save_model(self, request, obj, form, change):
        """Флаги ручного ввода, журнал, пересчёт total_prints группы дублей и WebSocket — как в api_update_counters."""
        from .forms import COUNTER_FIELDS
        from .services.counter_edit import finalize_counter_edit

        old = None
        if change:
            old = (
                MonthlyReport.objects.filter(pk=obj.pk)
                .values("month", "serial_number", "inventory_number", *COUNTER_FIELDS)
                .first()
            )
        changes = {}
        for name in sorted(COUNTER_FIELDS):
            new_value = getattr(obj, name)
            old_value = old[name] if old else None
            if old is None and not new_value:
                continue  # новая строка: нули/пустые не журналируем
            if old_value != new_value:
                changes[name] = (old_value, new_value)
                if name.endswith("_end"):
                    # иначе следующий опрос принтера перезапишет введённое значение
                    obj.mark_field_as_manually_edited(name)

        super().save_model(request, obj, form, change)

        old_group = (old["month"], old["serial_number"], old["inventory_number"]) if old else None
        finalize_counter_edit(
            obj,
            request.user,
            changes,
            request=request,
            comment="Ручное редактирование через админку",
            old_group=old_group,
        )
        self.message_user(request, _("Итог за месяц пересчитан: %(total)s") % {"total": obj.total_prints})

    def delete_model(self, request, obj):
        from .services import recompute_group

        key = (obj.month, obj.serial_number, obj.inventory_number)
        super().delete_model(request, obj)
        recompute_group(*key)  # оставшиеся строки группы дублей

    def delete_queryset(self, request, queryset):
        from .services import recompute_group

        keys = set(queryset.values_list("month", "serial_number", "inventory_number"))
        super().delete_queryset(request, queryset)
        for key in keys:
            recompute_group(*key)

    # ----- Представления колонок -----

    @admin.display(description=_("Месяц"))
    def month_fmt(self, obj):
        return obj.month.strftime("%Y-%m")

    @admin.display(description=_("K1 (доступность)"))
    def k1_display(self, obj):
        return "" if obj.k1 is None else f"{obj.k1:.1f}%"

    @admin.display(description=_("K2 (сроки заявок)"))
    def k2_display(self, obj):
        return "" if obj.k2 is None else f"{obj.k2:.1f}%"

    # ----- Actions -----

    @admin.action(description=_("Экспортировать выбранные в CSV"))
    def export_as_csv(self, request, queryset):
        fields = [
            "month",
            "organization",
            "branch",
            "city",
            "address",
            "equipment_model",
            "serial_number",
            "inventory_number",
            "a4_bw_start",
            "a4_bw_end",
            "a4_color_start",
            "a4_color_end",
            "a3_bw_start",
            "a3_bw_end",
            "a3_color_start",
            "a3_color_end",
            "total_prints",
            "normative_availability",
            "actual_downtime",
            "total_requests",
            "non_overdue_requests",
            "k1",
            "k2",
        ]
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="monthly_report.csv"'
        writer = csv.writer(response, delimiter=";")
        writer.writerow(fields)
        for obj in queryset:
            row = []
            for f in fields:
                val = getattr(obj, f, "")
                if f == "month" and val:
                    val = val.strftime("%Y-%m-%d")
                row.append(val)
            writer.writerow(row)
        return response

    @admin.action(description=_("Пересчитать показатели (total_prints, k1, k2)"))
    def recalculate_metrics(self, request, queryset):
        from .services import recompute_for_report

        count = 0
        for obj in queryset:
            obj.save()  # k1, k2 считаются в MonthlyReport.save()
            # total_prints раскладывается по группам дублей сервисом, save() его не трогает
            recompute_for_report(obj)
            count += 1
        self.message_user(request, _(f"Пересчитано записей: {count}"))

    @admin.action(description=_("Сменить организацию у выбранных записей"))
    def rename_organization(self, request, queryset):
        if request.POST.get("apply"):
            org_id = request.POST.get("target_organization")
            if not org_id:
                self.message_user(request, _("Выберите целевую организацию"), level=messages.ERROR)
                return None
            try:
                target = Organization.objects.get(pk=org_id)
            except Organization.DoesNotExist:
                self.message_user(request, _("Организация не найдена"), level=messages.ERROR)
                return None

            old_names = list(queryset.values_list("organization", flat=True).distinct())
            updated = queryset.update(organization=target.name)
            self.message_user(
                request,
                _("Обновлено записей: %(count)d. " 'Было: %(old)s → Стало: "%(new)s"')
                % {"count": updated, "old": ", ".join(f'"{n}"' for n in old_names), "new": target.name},
                level=messages.SUCCESS,
            )
            return None

        current_orgs = queryset.values_list("organization", flat=True).order_by("organization").distinct()
        organizations = Organization.objects.filter(active=True).order_by("name")
        context = {
            **self.admin_site.each_context(request),
            "title": _("Сменить организацию"),
            "queryset": queryset,
            "current_orgs": list(current_orgs),
            "organizations": organizations,
            "action_name": "rename_organization",
            "selected_count": queryset.count(),
            "opts": self.model._meta,
        }
        return render(request, "admin/monthly_report/monthlyreport/rename_organization.html", context)


# ---- Админка MonthControl ----


class EditableNowFilter(admin.SimpleListFilter):
    title = "Статус редактирования"
    parameter_name = "editable"

    def lookups(self, request, model_admin):
        return (
            ("open", "Открыт"),
            ("closed", "Закрыт"),
        )

    def queryset(self, request, qs):
        now = timezone.now()
        if self.value() == "open":
            return qs.filter(edit_until__gt=now)
        if self.value() == "closed":
            return qs.filter(models.Q(edit_until__lte=now) | models.Q(edit_until__isnull=True))
        return qs


@admin.action(description="Открыть до конца месяца")
def open_until_month_end(modeladmin, request, queryset):
    tz = timezone.get_current_timezone()
    updates = []
    for mc in queryset:
        m = mc.month
        last = calendar.monthrange(m.year, m.month)[1]
        end_dt = timezone.make_aware(datetime(m.year, m.month, last, 23, 59, 59), tz)
        mc.edit_until = end_dt
        updates.append(mc)
    if updates:
        MonthControl.objects.bulk_update(updates, ["edit_until"])


@admin.action(description="Закрыть редактирование")
def close_editing(modeladmin, request, queryset):
    queryset.update(edit_until=None)


@admin.register(MonthControl)
class MonthControlAdmin(admin.ModelAdmin):
    list_display = ("month", "is_editable_icon", "edit_until")
    list_filter = (EditableNowFilter, "month", "edit_until")
    search_fields = ("month",)
    ordering = ("-month",)
    actions = (open_until_month_end, close_editing)

    def is_editable_icon(self, obj):
        return obj.is_editable  # свойство модели

    is_editable_icon.boolean = True
    is_editable_icon.short_description = "Открыт?"


@admin.register(CounterChangeLog)
class CounterChangeLogAdmin(admin.ModelAdmin):
    list_display = ("timestamp", "user", "monthly_report", "field_name", "old_value", "new_value", "change_source")
    list_filter = ("change_source", "field_name", "timestamp")
    search_fields = ("user__username", "monthly_report__organization")
    readonly_fields = ("timestamp",)
    list_select_related = ("user", "monthly_report")
    # Без raw_id форма рендерит <select> со всеми строками MonthlyReport (десятки тысяч) -> секунды и мегабайты HTML
    raw_id_fields = ("monthly_report", "user")


@admin.register(BulkChangeLog)
class BulkChangeLogAdmin(admin.ModelAdmin):
    list_display = ("started_at", "user", "operation_type", "records_affected", "success")
    list_filter = ("operation_type", "success", "started_at")
    readonly_fields = ("started_at", "finished_at")
    list_select_related = ("user",)
    raw_id_fields = ("user",)


@admin.register(SerialEditOverride)
class SerialEditOverrideAdmin(admin.ModelAdmin):
    list_display = (
        "serial_number",
        "allow_manual_edit",
        "is_active_display",
        "expires_at",
        "reason",
        "created_by",
        "created_at",
    )
    list_filter = ("allow_manual_edit",)
    search_fields = ("serial_number", "reason")
    readonly_fields = ("created_by", "created_at", "updated_at")

    @admin.display(description=_("Активен"), boolean=True)
    def is_active_display(self, obj):
        return obj.is_active

    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)
