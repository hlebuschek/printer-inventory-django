# inventory/views/reboot_views.py
"""Принтеры с зависшим SNMP: список, планирование перезагрузки на ночь, учётки, сценарии перезагрузки."""

import json
from urllib.parse import quote

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.db.models import Count, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from contracts.models import DeviceModel

from ..forms import RebootScenarioForm
from ..models import HungPrinter, Printer, PrinterRebootLog, PrinterWebCredential, RebootScenario
from ..services_reboot import (
    ACTION_TYPES,
    cancel,
    detect_progress,
    hung_hours,
    needs_credentials,
    queue_manual,
    reboot_blockers,
    resolve_credentials,
    run_scenario,
    scenario_errors,
    schedule,
    schedule_all,
    set_detect_progress,
    validate_scenario,
    window_text,
)
from .. import services_pjl
from .. import services_reboot_live as live
from ..services_reboot_recorder import convert as convert_recording

PERM = "inventory.manage_printer_reboot"

ACTIVE_STATES = [
    HungPrinter.HUNG,
    HungPrinter.SCHEDULED,
    HungPrinter.QUEUED,
    HungPrinter.RUNNING,
    HungPrinter.WAIT_POLL,
    HungPrinter.FAILED,
    HungPrinter.NOT_HELPED,
]
TABS = [
    ("active", "SNMP завис, веб доступен"),
    ("web_error", "Веб с ошибкой (только вручную)"),
    ("offline", "Не отвечают совсем"),
    ("recovered", "Восстановились"),
    ("history", "История перезагрузок"),
]
TAB_FILTERS = {
    "active": Q(state__in=ACTIVE_STATES),
    "web_error": Q(state=HungPrinter.WEB_ERROR),
    "offline": Q(state=HungPrinter.OFFLINE),
    "recovered": Q(state=HungPrinter.RECOVERED),
}
CRED_LABELS = {"printer": "своя", "scenario": "по умолчанию", "": "нет"}


_JS_ESCAPES = {ord("<"): "\\u003C", ord(">"): "\\u003E", ord("&"): "\\u0026"}


def _js_json(value):
    """JSON для вставки внутрь <script> через |safe: строки из БД не закроют тег (</script>)."""
    return json.dumps(value, ensure_ascii=False).translate(_JS_ESCAPES)


def _rows(tab):
    rows = list(
        HungPrinter.objects.filter(TAB_FILTERS[tab])
        .select_related(
            "printer__device_model__manufacturer",
            "printer__device_model__reboot_scenario",
            "printer__organization",
            "printer__web_credential",
            "scheduled_by",
        )
        .order_by("state", "printer__ip_address")
    )
    for hp in rows:
        hp.blockers = reboot_blockers(hp.printer, hp)
        scenario = getattr(hp.printer.device_model, "reboot_scenario", None) if hp.printer.device_model_id else None
        hp.scenario = scenario
        hp.cred_source = resolve_credentials(hp.printer, scenario)[2]
        hp.cred_label = CRED_LABELS[hp.cred_source]
        hp.needs_cred = bool(scenario and needs_credentials((scenario.identify_actions or []) + scenario.actions))
    services_pjl.attach_hung_info(rows)
    return rows


def _logs():
    return PrinterRebootLog.objects.select_related(
        "printer__device_model__manufacturer", "printer__organization", "user"
    ).order_by("-started_at")


@login_required
@permission_required(PERM, raise_exception=True)
@require_GET
def hung_list(request):
    tab = request.GET.get("tab") or "active"
    if tab not in dict(TABS):
        tab = "active"
    counts = dict(HungPrinter.objects.values_list("state").order_by().annotate(n=Count("id")))
    tab_counts = {
        "active": sum(counts.get(s, 0) for s in ACTIVE_STATES),
        "web_error": counts.get(HungPrinter.WEB_ERROR, 0),
        "offline": counts.get(HungPrinter.OFFLINE, 0),
        "recovered": counts.get(HungPrinter.RECOVERED, 0),
        "history": PrinterRebootLog.objects.count(),
    }
    ctx = {
        "app": "printer_reboot",
        "tab": tab,
        "tabs": [(key, title, tab_counts[key]) for key, title in TABS],
        "window": window_text(),
        "hung_hours": hung_hours(),
        "detect": detect_progress(),
        "scenarios_total": RebootScenario.objects.count(),
    }
    if tab == "history":
        ctx["logs"] = _logs()[:500]
    else:
        rows = _rows(tab)
        ctx["rows"] = rows
        ctx["schedulable"] = sum(1 for hp in rows if hp.state == HungPrinter.HUNG and not hp.blockers)
    return render(request, "inventory/reboot/hung_list.html", ctx)


@login_required
@permission_required(PERM, raise_exception=True)
@require_GET
def hung_status(request):
    """Живой статус: поиск зависших и состояния строк, по которым идёт работа."""
    rows = HungPrinter.objects.exclude(state=HungPrinter.RECOVERED).values("id", "state", "message")
    names = dict(HungPrinter.STATE_CHOICES)
    return JsonResponse(
        {
            "detect": detect_progress(),
            "rows": [{**r, "state_display": names.get(r["state"], r["state"])} for r in rows],
            "now": timezone.now().isoformat(),
        }
    )


@login_required
@permission_required(PERM, raise_exception=True)
@require_POST
def hung_detect_now(request):
    from ..tasks import detect_hung_printers_task

    set_detect_progress(queued_at=timezone.now().isoformat(), started_at=None, finished_at=None, error="", stats=None)
    detect_hung_printers_task.delay()
    messages.info(request, "Поиск зависших принтеров поставлен в очередь")
    return redirect("inventory:reboot_hung_list")


def _back(request):
    return redirect(request.POST.get("next") or reverse("inventory:reboot_hung_list"))


@login_required
@permission_required(PERM, raise_exception=True)
@require_POST
def hung_schedule(request, pk):
    hp = get_object_or_404(HungPrinter.objects.select_related("printer__device_model"), pk=pk)
    ok, msg = schedule(hp, request.user)
    (messages.success if ok else messages.error)(request, f"{hp.printer.ip_address}: {msg}")
    return _back(request)


@login_required
@permission_required(PERM, raise_exception=True)
@require_POST
def hung_cancel(request, pk):
    hp = get_object_or_404(HungPrinter, pk=pk)
    if cancel(hp):
        messages.success(request, f"{hp.printer.ip_address}: перезагрузка отменена")
    else:
        messages.error(request, f"{hp.printer.ip_address}: отменить можно только запланированную перезагрузку")
    return _back(request)


@login_required
@permission_required(PERM, raise_exception=True)
@require_POST
def hung_schedule_all(request):
    done, skipped = schedule_all(request.user)
    text = f"Запланировано на ночь ({window_text()}): {done}"
    if skipped:
        text += f", пропущено {skipped} (нет сценария, учётки или недавно перезагружали)"
    messages.success(request, text)
    return _back(request)


@login_required
@permission_required(PERM, raise_exception=True)
@require_POST
def printer_reboot_now(request, printer_id):
    """Перезагрузить сейчас — из списка или из конструктора сценария (проверка на живом аппарате)."""
    from ..tasks import reboot_printer_task

    printer = get_object_or_404(Printer.objects.select_related("device_model__reboot_scenario"), pk=printer_id)
    ok, msg = queue_manual(printer, request.user)
    if ok:
        reboot_printer_task.apply_async((printer.id, PrinterRebootLog.MANUAL, request.user.id))
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"ok": ok, "message": msg}, status=200 if ok else 400)
    (messages.success if ok else messages.error)(request, f"{printer.ip_address}: {msg}")
    return _back(request)


@login_required
@permission_required(PERM, raise_exception=True)
@require_GET
def printer_reboot_progress(request, printer_id):
    """Состояние ручной перезагрузки и шаги последнего прогона (для конструктора)."""
    hp = HungPrinter.objects.filter(printer_id=printer_id).first()
    log = PrinterRebootLog.objects.filter(printer_id=printer_id).order_by("-started_at").first()
    return JsonResponse(
        {
            "state": hp.state if hp else "",
            "state_display": hp.get_state_display() if hp else "",
            "message": hp.message if hp else "",
            "log": (
                {
                    "started_at": timezone.localtime(log.started_at).strftime("%d.%m %H:%M:%S"),
                    "result": log.get_result_display() if log.result else "выполняется",
                    "message": log.message,
                    "steps": log.steps_log,
                    "recovered": log.recovered,
                }
                if log
                else None
            ),
        }
    )


@login_required
@permission_required(PERM, raise_exception=True)
@require_POST
def printer_credential(request, printer_id):
    """Логин/пароль веб-интерфейса аппарата. Пустой пароль — оставить прежний; clear=1 — удалить учётку."""
    printer = get_object_or_404(Printer, pk=printer_id)
    if request.POST.get("clear"):
        PrinterWebCredential.objects.filter(printer=printer).delete()
        return JsonResponse({"ok": True, "username": "", "has_password": False})
    username = (request.POST.get("username") or "").strip()
    if not username:
        return JsonResponse({"ok": False, "error": "Укажите логин"}, status=400)
    cred, _ = PrinterWebCredential.objects.get_or_create(printer=printer, defaults={"username": username})
    cred.username = username
    password = request.POST.get("password") or ""
    if password:
        cred.set_password(password)
    cred.updated_by = request.user
    cred.save()
    return JsonResponse({"ok": True, "username": cred.username, "has_password": bool(cred.password_enc)})


@login_required
@permission_required(PERM, raise_exception=True)
@require_GET
def hung_export(request):
    from ..services_reboot_export import HUNG_COLUMNS, LOG_COLUMNS, to_xlsx

    tab = request.GET.get("tab") or "active"
    if tab == "history":
        content = to_xlsx(_logs(), LOG_COLUMNS, "Перезагрузки")
    else:
        if tab not in TAB_FILTERS:
            tab = "active"
        content = to_xlsx(_rows(tab), HUNG_COLUMNS, "Зависший SNMP")
    filename = f"snmp_hung_{tab}_{timezone.localtime():%Y%m%d_%H%M}.xlsx"
    response = HttpResponse(content, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
    return response


# ──────────────────────────────────────────────────────────────────────────────
# СЦЕНАРИИ ПЕРЕЗАГРУЗКИ
# ──────────────────────────────────────────────────────────────────────────────


@login_required
@permission_required(PERM, raise_exception=True)
@require_GET
def scenario_list(request):
    scenarios = list(RebootScenario.objects.select_related("device_model__manufacturer", "updated_by"))
    model_ids = [s.device_model_id for s in scenarios]
    printers = dict(
        Printer.objects.filter(device_model_id__in=model_ids, is_active=True)
        .values_list("device_model_id")
        .order_by()
        .annotate(n=Count("id"))
    )
    hung = dict(
        HungPrinter.objects.filter(printer__device_model_id__in=model_ids, state__in=ACTIVE_STATES)
        .values_list("printer__device_model_id")
        .order_by()
        .annotate(n=Count("id"))
    )
    for s in scenarios:
        s.errors = scenario_errors(s)
        s.printers_total = printers.get(s.device_model_id, 0)
        s.hung_total = hung.get(s.device_model_id, 0)
    # Модели, которые зависают, а сценария нет — подсказка, с чего начать
    missing = (
        HungPrinter.objects.filter(state__in=ACTIVE_STATES, printer__device_model__isnull=False)
        .exclude(printer__device_model_id__in=model_ids)
        .values("printer__device_model_id", "printer__device_model__manufacturer__name", "printer__device_model__name")
        .order_by()
        .annotate(n=Count("id"))
        .order_by("-n")
    )
    return render(
        request,
        "inventory/reboot/scenario_list.html",
        {"app": "printer_reboot", "scenarios": scenarios, "missing": missing},
    )


@login_required
@permission_required(PERM, raise_exception=True)
def scenario_edit(request, pk=None):
    instance = get_object_or_404(RebootScenario, pk=pk) if pk else None
    if request.method == "POST":
        form = RebootScenarioForm(request.POST, instance=instance)
        if form.is_valid():
            scenario = form.save(commit=False)
            scenario.updated_by = request.user
            scenario.save()
            errors = scenario_errors(scenario)
            if errors:
                messages.warning(request, "Сохранено, но перезагружать по нему пока нельзя: " + "; ".join(errors))
            else:
                messages.success(request, f"Сценарий для {scenario.device_model} сохранён")
            return redirect("inventory:reboot_scenario_edit", pk=scenario.pk)
    else:
        initial = {}
        if not instance and request.GET.get("model"):
            initial["device_model"] = request.GET["model"]
        form = RebootScenarioForm(instance=instance, initial=initial)
    return render(
        request,
        "inventory/reboot/scenario_form.html",
        {
            "app": "printer_reboot",
            "form": form,
            "scenario": instance,
            "action_types": ACTION_TYPES,
            "action_types_json": _js_json(ACTION_TYPES),
            # производитель — для поиска модели (в подписи он не повторяется, если уже есть в названии)
            "model_makers_json": _js_json(dict(DeviceModel.objects.values_list("id", "manufacturer__name"))),
            "chains": [
                ("identify", "Заход 1 — опознание", "Вход и сверка серийника (и MAC). Ничего не нажимает."),
                (
                    "reboot",
                    "Заход 2 — перезагрузка",
                    "Новый вход и кнопка перезапуска. Выполняется, только если заход 1 опознал аппарат.",
                ),
            ],
            "has_default_password": bool(instance and instance.default_password_enc),
        },
    )


@login_required
@permission_required(PERM, raise_exception=True)
@require_POST
def scenario_delete(request, pk):
    scenario = get_object_or_404(RebootScenario, pk=pk)
    name = str(scenario.device_model)
    scenario.delete()
    messages.success(request, f"Сценарий для {name} удалён")
    return redirect("inventory:reboot_scenario_list")


@login_required
@permission_required(PERM, raise_exception=True)
@require_GET
def scenario_printers(request):
    """Аппараты модели — на ком прогонять сценарий в конструкторе."""
    model = get_object_or_404(DeviceModel, pk=request.GET.get("model"))
    printers = (
        Printer.objects.filter(device_model=model, is_active=True, connection_type="NETWORK")
        .select_related("organization", "web_credential", "hang")
        .order_by("ip_address")[:500]
    )
    out = []
    for p in printers:
        try:
            cred = p.web_credential
        except PrinterWebCredential.DoesNotExist:
            cred = None
        try:
            hang = p.hang
        except HungPrinter.DoesNotExist:
            hang = None
        out.append(
            {
                "id": p.id,
                "ip": p.ip_address,
                "serial": p.serial_number,
                "mac": p.mac_address or "",
                "org": p.organization.name if p.organization_id else "",
                "username": cred.username if cred else "",
                "has_password": bool(cred and cred.password_enc),
                "hung": hang.get_state_display() if hang and hang.state != HungPrinter.RECOVERED else "",
            }
        )
    return JsonResponse({"printers": out})


def _preview_target(request, data):
    """Аппарат, учётка и данные сценария из редактора (ещё не сохранённые)."""
    printer = get_object_or_404(Printer, pk=data.get("printer_id"))
    scenario = RebootScenario.objects.filter(pk=data.get("scenario_id")).first() if data.get("scenario_id") else None
    username, password, _ = resolve_credentials(printer, scenario)
    if data.get("default_username") and not username:
        username, password = data["default_username"], data.get("default_password") or ""
    identify, actions = data.get("identify_actions") or [], data.get("actions") or []
    if not isinstance(identify, list) or not isinstance(actions, list):
        raise ValueError("шаги сценария не разобрать")
    scenario_data = {
        "protocol": data.get("protocol") or "http",
        "start_path": data.get("start_path") or "/",
        "identify_actions": identify,
        "actions": actions,
    }
    return printer, username, password, scenario_data


def _json_body(request):
    try:
        return json.loads(request.body or "{}")
    except ValueError:
        return {}


@login_required
@permission_required(PERM, raise_exception=True)
@require_POST
def scenario_preview(request):
    """
    Прогон одного захода без перезагрузки: chain="identify" — опознание, "reboot" — шаги перезагрузки
    до первого помеченного «перезагрузка». Учётка — аппарата или по умолчанию из сценария.
    """
    data = _json_body(request)
    try:
        printer, username, password, scenario_data = _preview_target(request, data)
    except ValueError as e:
        return JsonResponse({"error": str(e)}, status=400)
    upto = data.get("upto")
    res = run_scenario(
        printer,
        scenario_data,
        username,
        password,
        mode="preview",
        upto=int(upto) if upto else None,
        chain="identify" if data.get("chain") == "identify" else "reboot",
    )
    res["validation"] = validate_scenario(scenario_data["identify_actions"], scenario_data["actions"])
    res["username"] = username
    return JsonResponse(res)


@login_required
@permission_required(PERM, raise_exception=True)
@require_POST
def scenario_import(request):
    """Запись Chrome DevTools Recorder (JSON) -> шаги сценария. Ничего не сохраняет."""
    upload = request.FILES.get("file")
    if not upload or upload.size > 2 * 1024 * 1024:
        return JsonResponse({"error": "нужен JSON-файл записи до 2 МБ"}, status=400)
    try:
        recording = json.loads(upload.read().decode("utf-8-sig"))
        out = convert_recording(recording, chain="identify" if request.POST.get("chain") == "identify" else "reboot")
    except (ValueError, UnicodeDecodeError, AttributeError) as e:
        return JsonResponse({"error": f"не удалось разобрать запись: {e}"}, status=400)
    return JsonResponse(out)


@login_required
@permission_required(PERM, raise_exception=True)
@require_POST
def scenario_live(request):
    """
    Запись сценария кликами по скриншоту. op: start | act | alert | nav | stop.
    Сессия Selenium живёт в процессе веб-сервера между запросами (см. services_reboot_live).
    """
    from ..web_parser import short_error

    data = _json_body(request)
    op = data.get("op")
    try:
        if op == "start":
            printer, username, password, scenario_data = _preview_target(request, data)
            sess = live.start(
                request.user.id, printer, scenario_data, username, password, data.get("chain") or "reboot"
            )
            return JsonResponse({"ok": True, "sid": sess.id, "username": username, **live.snapshot(sess)})
        sess = live.get(data.get("sid") or "", request.user.id)
        if op == "stop":
            live.stop(data.get("sid") or "", request.user.id)
            return JsonResponse({"ok": True})
        if sess is None:
            return JsonResponse({"error": "сессия записи закрыта (10 минут без действий) — начните заново"}, status=410)
        if op == "act":
            res = live.act(
                sess,
                data.get("mode") or "click",
                float(data["x"]),
                float(data["y"]),
                data.get("text") or "",
                force=bool(data.get("force")),
            )
        elif op == "alert":
            res = live.answer_alert(sess, bool(data.get("accept")))
        elif op == "nav":
            res = live.navigate(sess, data.get("action") or "", data.get("start_path") or "/")
        else:
            return JsonResponse({"error": f"неизвестная операция {op}"}, status=400)
        return JsonResponse(res)
    except (ValueError, KeyError) as e:
        return JsonResponse({"error": str(e)}, status=400)
    except Exception as e:
        return JsonResponse({"error": short_error(e)}, status=502)
