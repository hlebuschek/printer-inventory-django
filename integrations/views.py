"""
API endpoints для интеграций.
"""

import json
import logging
from html import escape

import requests
from django.contrib.auth.decorators import login_required, permission_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods

from contracts.models import ContractDevice

from .api_docs_decorators import (
    api_okdesk_active_grouped_schema,
    api_okdesk_analytics_schema,
    api_okdesk_authors_schema,
    api_okdesk_by_status_schema,
    api_okdesk_closed_schema,
    api_okdesk_daily_comments_schema,
    api_okdesk_daily_stats_schema,
    api_okdesk_issue_detail_schema,
    check_device_glpi_schema,
    check_multiple_devices_glpi_schema,
    create_okdesk_issue_schema,
    export_okdesk_active_all_schema,
    export_okdesk_active_filtered_schema,
    export_okdesk_by_status_schema,
    export_okdesk_closed_filtered_schema,
    export_okdesk_closed_schema,
    export_okdesk_created_schema,
    get_device_sync_status_schema,
    get_devices_not_in_glpi_schema,
    get_glpi_conflicts_schema,
    get_okdesk_issues_schema,
    okdesk_export_download_schema,
    okdesk_post_comment_schema,
    okdesk_refresh_issue_comments_schema,
    okdesk_sync_now_schema,
    okdesk_sync_status_schema,
)
from .glpi.services import (
    check_device_in_glpi,
    check_multiple_devices_in_glpi,
    get_devices_not_in_glpi,
    get_devices_with_conflicts,
    get_last_sync_for_device,
)
from .models import OkdeskEquipment, OkdeskInstance, OkdeskIssue
from .services_okdesk_issue import MODE_STAFF, has_staff_token, okdesk_errors_text
from .services_okdesk_issue import create_issue as create_okdesk_issue_with_fallback
from .services_okdesk_send import redact_okdesk_token

logger = logging.getLogger(__name__)


@login_required
@check_device_glpi_schema
@permission_required("contracts.view_contractdevice", raise_exception=True)
@require_http_methods(["POST"])
@ensure_csrf_cookie
def check_device_glpi(request, device_id):
    """
    Проверяет одно устройство в GLPI.

    POST /integrations/glpi/check-device/<device_id>/
    """
    try:
        device = ContractDevice.objects.get(id=device_id)
    except ContractDevice.DoesNotExist:
        return JsonResponse({"ok": False, "error": "Устройство не найдено"}, status=404)

    # Принудительная проверка или использовать кэш?
    force_check = False
    try:
        body = json.loads(request.body.decode("utf-8"))
        force_check = body.get("force", False)
    except (json.JSONDecodeError, UnicodeDecodeError):
        force_check = request.POST.get("force", "false").lower() == "true"

    try:
        logger.info(f"GLPI check: device_id={device_id}, serial={device.serial_number}, user={request.user.username}")
        sync = check_device_in_glpi(device, user=request.user, force_check=force_check)

        return JsonResponse(
            {
                "ok": True,
                "sync": {
                    "id": sync.id,
                    "status": sync.status,
                    "status_display": sync.get_status_display(),
                    "glpi_ids": sync.glpi_ids,
                    "glpi_count": sync.glpi_count,
                    "is_synced": sync.is_synced,
                    "has_conflict": sync.has_conflict,
                    "glpi_state_id": sync.glpi_state_id,
                    "glpi_state_name": sync.glpi_state_name,
                    "glpi_location": device.glpi_location,
                    "error_message": sync.error_message,
                    "checked_at": sync.checked_at.isoformat(),
                    "checked_by": sync.checked_by.username if sync.checked_by else None,
                },
            }
        )

    except Exception as e:
        logger.exception(f"Ошибка при проверке устройства {device_id} в GLPI: {e}")
        return JsonResponse({"ok": False, "error": str(e)}, status=500)


@login_required
@check_multiple_devices_glpi_schema
@permission_required("contracts.view_contractdevice", raise_exception=True)
@require_http_methods(["POST"])
@ensure_csrf_cookie
def check_multiple_devices_glpi(request):
    """
    Проверяет несколько устройств в GLPI.

    POST /integrations/glpi/check-multiple/
    Body: {"device_ids": [1, 2, 3]}
    """
    import json

    try:
        data = json.loads(request.body)
        device_ids = data.get("device_ids", [])

        if not device_ids:
            return JsonResponse({"ok": False, "error": "Не указаны ID устройств"}, status=400)

        # Ограничение на количество
        if len(device_ids) > 100:
            return JsonResponse({"ok": False, "error": "Максимум 100 устройств за один запрос"}, status=400)

        stats = check_multiple_devices_in_glpi(device_ids, user=request.user)

        return JsonResponse({"ok": True, "stats": stats})

    except json.JSONDecodeError:
        return JsonResponse({"ok": False, "error": "Неверный формат JSON"}, status=400)
    except Exception as e:
        logger.exception(f"Ошибка при массовой проверке устройств в GLPI: {e}")
        return JsonResponse({"ok": False, "error": str(e)}, status=500)


@login_required
@get_device_sync_status_schema
@permission_required("contracts.view_contractdevice", raise_exception=True)
@require_GET
def get_device_sync_status(request, device_id):
    """
    Получает статус последней синхронизации для устройства.

    GET /integrations/glpi/sync-status/<device_id>/
    """
    try:
        device = ContractDevice.objects.get(id=device_id)
    except ContractDevice.DoesNotExist:
        return JsonResponse({"ok": False, "error": "Устройство не найдено"}, status=404)

    sync = get_last_sync_for_device(device)

    if not sync:
        return JsonResponse({"ok": True, "sync": None, "message": "Устройство ещё не проверялось в GLPI"})

    return JsonResponse(
        {
            "ok": True,
            "sync": {
                "id": sync.id,
                "status": sync.status,
                "status_display": sync.get_status_display(),
                "glpi_ids": sync.glpi_ids,
                "glpi_count": sync.glpi_count,
                "is_synced": sync.is_synced,
                "has_conflict": sync.has_conflict,
                "glpi_state_id": sync.glpi_state_id,
                "glpi_state_name": sync.glpi_state_name,
                "error_message": sync.error_message,
                "checked_at": sync.checked_at.isoformat(),
                "checked_by": sync.checked_by.username if sync.checked_by else None,
            },
        }
    )


@login_required
@get_glpi_conflicts_schema
@permission_required("contracts.view_contractdevice", raise_exception=True)
@require_GET
def get_glpi_conflicts(request):
    """
    Получает список устройств с конфликтами в GLPI (найдено несколько карточек).

    GET /integrations/glpi/conflicts/
    """
    devices = get_devices_with_conflicts()

    results = []
    for device in devices:
        sync = get_last_sync_for_device(device)
        results.append(
            {
                "device_id": device.id,
                "serial_number": device.serial_number,
                "model": str(device.model),
                "organization": device.organization.name,
                "glpi_count": sync.glpi_count if sync else 0,
                "glpi_ids": sync.glpi_ids if sync else [],
                "checked_at": sync.checked_at.isoformat() if sync else None,
            }
        )

    return JsonResponse({"ok": True, "count": len(results), "devices": results})


@login_required
@get_devices_not_in_glpi_schema
@permission_required("contracts.view_contractdevice", raise_exception=True)
@require_GET
def get_devices_not_in_glpi_view(request):
    """
    Получает список устройств, не найденных в GLPI.

    GET /integrations/glpi/not-found/
    """
    devices = get_devices_not_in_glpi()

    results = []
    for device in devices:
        sync = get_last_sync_for_device(device)
        results.append(
            {
                "device_id": device.id,
                "serial_number": device.serial_number,
                "model": str(device.model),
                "organization": device.organization.name,
                "checked_at": sync.checked_at.isoformat() if sync else None,
            }
        )

    return JsonResponse({"ok": True, "count": len(results), "devices": results})


@login_required
@get_okdesk_issues_schema
@permission_required("integrations.view_okdesk_issues")
@require_GET
def get_okdesk_issues(request, device_id):
    """
    Получает заявки Okdesk по серийному номеру устройства.
    Также возвращает device_info с картриджами и has_okdesk_token.

    GET /integrations/okdesk/issues/<device_id>/
    """
    from access.models import UserOkdeskToken

    try:
        device = (
            ContractDevice.objects.select_related(
                "organization",
                "city",
                "model__manufacturer",
                "service_provider",
            )
            .prefetch_related("model__model_cartridges__cartridge")
            .get(id=device_id)
        )
    except ContractDevice.DoesNotExist:
        return JsonResponse({"ok": False, "error": "Устройство не найдено"}, status=404)

    # Инстанс Okdesk подрядчика устройства; токен нужен именно для него
    instance = getattr(device.service_provider, "okdesk_instance", None) if device.service_provider else None
    # Подать заявку можно личным токеном или служебным ключом сотрудника инстанса
    has_token = bool(
        instance
        and (has_staff_token(instance) or UserOkdeskToken.objects.filter(user=request.user, instance=instance).exists())
    )

    # Телефон и ФИО пользователя для подписи
    from access.models import UserProfile

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    user_phone = profile.phone
    user_full_name = f"{request.user.last_name} {request.user.first_name}".strip() or request.user.username

    # Собираем информацию об устройстве для формы создания заявки
    cartridge_text = ""
    if device.model:
        cartridges = device.model.model_cartridges.select_related("cartridge").all()
        primary = [mc.cartridge for mc in cartridges if mc.is_primary]
        other = [mc.cartridge for mc in cartridges if not mc.is_primary]
        parts = []
        for c in primary + other:
            name_parts = [c.name]
            if c.part_number:
                name_parts.append(f"({c.part_number})")
            parts.append(" ".join(name_parts))
        cartridge_text = ", ".join(parts)

    device_info = {
        "organization": device.organization.name if device.organization else "",
        "city": device.city.name if device.city else "",
        "address": device.address or "",
        "room_number": device.room_number or "",
        "manufacturer": device.model.manufacturer.name if device.model and device.model.manufacturer else "",
        "model": device.model.name if device.model else "",
        "serial_number": device.serial_number or "",
        "cartridge": cartridge_text,
        "comment": device.comment or "",
    }

    # Ищем заявки — связь идёт через FK contract_device
    results = []
    issues = OkdeskIssue.objects.filter(contract_device=device).order_by("-created_at")

    for issue in issues:
        results.append(
            {
                "id": issue.issue_id,
                "title": issue.title,
                "created_at": issue.created_at.isoformat() if issue.created_at else None,
                "completed_at": issue.completed_at.isoformat() if issue.completed_at else None,
                "status_name": issue.status_name,
                "priority_name": issue.priority_name,
                "assignee_name": issue.assignee_name,
                "is_overdue": issue.is_overdue,
            }
        )

    return JsonResponse(
        {
            "ok": True,
            "issues": results,
            "count": len(results),
            "has_okdesk_token": has_token,
            "okdesk_provider_name": device.service_provider.name if device.service_provider else "",
            "device_info": device_info,
            "user_full_name": user_full_name,
            "user_phone": user_phone,
        }
    )


class _MissingAsEmpty(dict):
    def __missing__(self, key):
        return ""


def _render_issue_custom_params(instance, ctx: dict) -> dict:
    """Собирает issue.custom_parameters по шаблонам из OkdeskInstance.issue_custom_params.

    Инстансы подрядчиков требуют разные обязательные доп. атрибуты
    (например, у Tonex обязательны serialnumber/model/address/person/causeofdefect),
    поэтому маппинг настраивается в админке, а не в коде.
    """
    params = {}
    for code, template in (instance.issue_custom_params or {}).items():
        try:
            value = str(template).format_map(_MissingAsEmpty(ctx)).strip().rstrip(" ,")
        except (ValueError, IndexError):
            logger.warning(f"Некорректный шаблон доп. атрибута Okdesk «{code}» у «{instance.provider_name}»")
            continue
        if value:
            params[code] = value
    return params


@login_required
@create_okdesk_issue_schema
@permission_required("integrations.create_okdesk_issue")
@require_http_methods(["POST"])
@ensure_csrf_cookie
def create_okdesk_issue(request):
    """
    Создаёт заявку в Okdesk: ключом сотрудника инстанса, если он задан, иначе личным
    токеном пользователя (порядок и фолбэки — integrations.services_okdesk_issue).

    POST /integrations/okdesk/create-issue/
    Body: {"device_id": 123, "cartridge": "...", "service_type": "Обслуживание", "comment": "..."}
    """
    from access.models import UserOkdeskToken

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"ok": False, "error": "Неверный формат JSON"}, status=400)

    device_id = data.get("device_id")
    cartridge = data.get("cartridge", "")
    service_type = data.get("service_type", "Обслуживание")
    comment = data.get("comment", "")
    phone = data.get("phone", "").strip()

    if not device_id:
        return JsonResponse({"ok": False, "error": "Не указан device_id"}, status=400)

    try:
        device = ContractDevice.objects.select_related(
            "organization",
            "city",
            "model__manufacturer",
            "service_provider",
        ).get(id=device_id)
    except ContractDevice.DoesNotExist:
        return JsonResponse({"ok": False, "error": "Устройство не найдено"}, status=404)

    if not device.okdesk_enabled:
        return JsonResponse(
            {
                "ok": False,
                "error": (
                    f"Устройство обслуживает «{device.service_provider.name}» — "
                    f"заявки по нему подаются не через Okdesk."
                ),
            },
            status=403,
        )

    instance = getattr(device.service_provider, "okdesk_instance", None) if device.service_provider else None
    if instance is None or not instance.is_active:
        provider_name = device.service_provider.name if device.service_provider else "—"
        return JsonResponse(
            {
                "ok": False,
                "error": (
                    f"Инстанс Okdesk для подрядчика «{provider_name}» не настроен или отключён. "
                    f"Обратитесь к администратору."
                ),
            },
            status=503,
        )

    # Личный токен обязателен, только если у инстанса нет ключа сотрудника
    token_obj = UserOkdeskToken.objects.select_related("user").filter(user=request.user, instance=instance).first()
    if token_obj is None and not has_staff_token(instance):
        return JsonResponse(
            {
                "ok": False,
                "error": (
                    f"API-токен Okdesk для «{instance.provider_name}» не настроен. "
                    f"Добавьте его в меню пользователя → Токен Okdesk."
                ),
            },
            status=403,
        )

    # Сырые значения (без HTML-escape) — для plain-text доп. атрибутов Okdesk
    raw_ctx = {
        "org": device.organization.name if device.organization else "",
        "city": device.city.name if device.city else "",
        "address": device.address or "",
        "room": device.room_number or "",
        "manufacturer": device.model.manufacturer.name if device.model and device.model.manufacturer else "",
        "model": device.model.name if device.model else "",
        "serial": device.serial_number or "",
        "cartridge": cartridge,
        "service_type": service_type,
        "comment": comment,
        "phone": phone,
        "fio": f"{request.user.last_name} {request.user.first_name}".strip() or request.user.username,
    }

    # Формируем HTML-описание по паттерну email
    # escape() защищает от HTML-инъекций в сторонней системе Okdesk
    org = escape(device.organization.name) if device.organization else ""
    city = escape(device.city.name) if device.city else ""
    address = escape(device.address or "")
    room = escape(device.room_number or "")
    manufacturer = escape(device.model.manufacturer.name) if device.model and device.model.manufacturer else ""
    model = escape(device.model.name) if device.model else ""
    serial = escape(device.serial_number or "")
    cartridge = escape(cartridge)
    service_type = escape(service_type)
    comment = escape(comment)
    phone = escape(phone)

    # Сохраняем телефон в профиль пользователя для будущих заявок
    if phone:
        from access.models import UserProfile

        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        if profile.phone != phone:
            profile.phone = phone
            profile.save(update_fields=["phone", "updated_at"])

    # ФИО (Фамилия Имя Отчество) для подписи в письме
    full_fio = f"{request.user.last_name} {request.user.first_name}".strip() or request.user.username
    user_full_name = escape(full_fio)
    # Формат Okdesk — "Фамилия Имя" (без отчества): last_name + первое слово first_name
    first_name_only = (request.user.first_name or "").split()[0] if request.user.first_name else ""
    okdesk_author_name = f"{request.user.last_name} {first_name_only}".strip() or request.user.username
    signature_parts = [f"С уважением, {user_full_name}"]
    if phone:
        signature_parts.append(phone)
    signature = "<br>".join(signature_parts)

    description = f"""
<table border="1" cellpadding="8" cellspacing="0" style="border-collapse: collapse;">
  <thead>
    <tr>
      <th>№</th>
      <th>Организация</th>
      <th>Город</th>
      <th>Адрес</th>
      <th>Кабинет</th>
      <th>Производитель</th>
      <th>Модель</th>
      <th>Серийный номер</th>
      <th>Картридж</th>
      <th>Ремонт/обслуживание</th>
      <th>Комментарии</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td>1</td>
      <td>{org}</td>
      <td>{city}</td>
      <td>{address}</td>
      <td>{room}</td>
      <td>{manufacturer}</td>
      <td>{model}</td>
      <td>{serial}</td>
      <td>{cartridge}</td>
      <td>{service_type}</td>
      <td>{comment}</td>
    </tr>
  </tbody>
</table>
<br>
<p>{signature}</p>
"""

    title = f"Заявка на {service_type.lower()}. {city}. {serial}"

    issue_payload = {"title": title, "description": description}
    custom_params = _render_issue_custom_params(instance, raw_ctx)
    if custom_params:
        issue_payload["custom_parameters"] = custom_params

    # Карточка справочника оборудования подрядчика (локальная копия обновляется
    # задачей sync_okdesk_equipment): у подрядчика заработают фильтры по оборудованию,
    # а модель/адрес подтянутся из карточки. Порядок отправки — services_okdesk_issue
    equipment = None
    if device.serial_number:
        equipment = OkdeskEquipment.objects.filter(
            instance=instance, serial_number__iexact=device.serial_number.strip()
        ).first()

    # Отправляем в Okdesk
    try:
        resp, send_mode = create_okdesk_issue_with_fallback(
            instance, request.user, token_obj, issue_payload, equipment=equipment, serial=device.serial_number or ""
        )

        if send_mode == MODE_STAFF and resp.status_code in (401, 403):
            logger.error(f"Ключ сотрудника Okdesk ({instance.provider_name}) отклонён: HTTP {resp.status_code}")
            return JsonResponse(
                {
                    "ok": False,
                    "error": (
                        f"Служебный ключ Okdesk «{instance.provider_name}» недействителен или без прав "
                        f"на создание заявок. Обратитесь к администратору."
                    ),
                },
                status=502,
            )

        if resp.status_code == 401:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "Неверный API-токен Okdesk. Обновите токен в меню пользователя.",
                },
                status=403,
            )

        if resp.status_code == 422:
            detail = okdesk_errors_text(resp) or "заявка не прошла валидацию"
            logger.error(f"Okdesk отклонил заявку ({instance.provider_name}): {detail}")
            return JsonResponse(
                {"ok": False, "error": f"Okdesk отклонил заявку: {detail}"},
                status=502,
            )

        resp.raise_for_status()
        result = resp.json()
        issue_id = result.get("id")

        # Сохраняем заявку локально, чтобы она сразу отображалась в списке
        if issue_id:
            from django.utils import timezone

            OkdeskIssue.objects.update_or_create(
                instance=instance,
                issue_id=issue_id,
                contract_device=device,
                defaults={
                    "title": title,
                    "created_at": timezone.now(),
                    "status_name": "Открыта",
                    "author_name": okdesk_author_name,
                    "serial_numbers": device.serial_number or "",
                    "company_name": org,
                    "source": OkdeskIssue.SOURCE_CREATED,
                    "created_by": request.user,
                    "synced_at": timezone.now(),
                },
            )

        logger.info(
            f"Okdesk issue #{issue_id} created by {request.user.username} for device {device_id} (mode={send_mode})"
        )

        return JsonResponse({"ok": True, "issue_id": issue_id})

    except requests.Timeout:
        return JsonResponse(
            {
                "ok": False,
                "error": "Сервер Okdesk не отвечает. Попробуйте повторить через несколько минут.",
                "retry": True,
            },
            status=504,
        )
    except requests.ConnectionError:
        return JsonResponse(
            {
                "ok": False,
                "error": "Нет соединения с сервером Okdesk. Проверьте сеть и попробуйте позже.",
                "retry": True,
            },
            status=502,
        )
    except requests.RequestException as e:
        # В сообщении requests — URL с api_token, поэтому вырезаем токен и не логируем traceback
        safe_error = redact_okdesk_token(e)
        logger.error(f"Ошибка при создании заявки в Okdesk: {safe_error}")
        return JsonResponse(
            {
                "ok": False,
                "error": f"Ошибка API Okdesk: {safe_error}. Попробуйте повторить позже.",
                "retry": True,
            },
            status=502,
        )


# ──────────────────────────────────────────────────────────────────────────────
# Service Desk dashboard (Okdesk)
# Все view запрашивают view_okdesk_issues — невидимы пользователям без права.
# Бизнес-логика — в integrations.services_okdesk_dashboard
# ──────────────────────────────────────────────────────────────────────────────


@login_required
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
def okdesk_dashboard_view(request):
    """Страница Service Desk — рендерит шаблон с Vue mount-point."""
    from access.models import UserOkdeskToken

    from .services_okdesk_dashboard import get_user_okdesk_name

    instances = list(
        OkdeskInstance.objects.filter(is_active=True)
        .select_related("service_provider")
        .order_by("service_provider__name")
    )
    token_instance_ids = set(
        UserOkdeskToken.objects.filter(user=request.user, instance__in=instances).values_list("instance_id", flat=True)
    )
    context = {
        "permissions_json": json.dumps(
            {
                "view_okdesk_issues": request.user.has_perm("integrations.view_okdesk_issues"),
                "create_okdesk_issue": request.user.has_perm("integrations.create_okdesk_issue"),
                "post_okdesk_comment": request.user.has_perm("integrations.post_okdesk_comment"),
            }
        ),
        "user_context_json": json.dumps(
            {
                "okdesk_name": get_user_okdesk_name(request.user) or "",
                "has_okdesk_token": bool(token_instance_ids),
                "instances": [
                    {
                        "id": i.id,
                        "provider_name": i.provider_name,
                        "has_token": i.id in token_instance_ids,
                    }
                    for i in instances
                ],
            }
        ),
    }
    return render(request, "integrations/okdesk_dashboard.html", context)


def _mine_param(request):
    return (request.GET.get("mine", "") or "").lower() in ("1", "true", "yes")


def _instance_param(request):
    """Фильтр по инстансу Okdesk из `?instance=<pk>`. Пусто/невалидно → None (все)."""
    raw = (request.GET.get("instance") or "").strip()
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def _resolve_instance_id(request):
    """Инстанс для детальных endpoint'ов (issue_id уникален только внутри
    инстанса). Берёт `?instance=`; если параметра нет, но активный инстанс
    в системе один — использует его (щадит закладки/старые вкладки)."""
    iid = _instance_param(request)
    if iid:
        return iid
    ids = list(OkdeskInstance.objects.filter(is_active=True).values_list("id", flat=True)[:2])
    return ids[0] if len(ids) == 1 else None


def _filter_params(request):
    """Общие фильтры для всех okdesk-эндпоинтов: поиск (по серийнику/
    организации/теме/компании), инициатор и подрядчик (инстанс Okdesk).
    Инициаторов может быть несколько — передаются повторяющимися
    параметрами `?author=A&author=B`."""
    authors = [a.strip() for a in request.GET.getlist("author") if a and a.strip()]
    return {
        "search": (request.GET.get("q", "") or "").strip(),
        "author": authors,
        "instance_id": _instance_param(request),
    }


def _date_range_params(request):
    """Диапазон дат YYYY-MM-DD для табов Active/Closed."""
    return {
        "date_from": (request.GET.get("date_from") or "").strip() or None,
        "date_to": (request.GET.get("date_to") or "").strip() or None,
    }


@login_required
@api_okdesk_daily_stats_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def api_okdesk_daily_stats(request):
    from .services_okdesk_dashboard import get_daily_stats

    target_date = request.GET.get("date") or None
    return JsonResponse(
        get_daily_stats(target_date, user=request.user, mine=_mine_param(request), **_filter_params(request))
    )


@login_required
@api_okdesk_daily_comments_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def api_okdesk_daily_comments(request):
    from .services_okdesk_dashboard import get_daily_comments

    target_date = request.GET.get("date") or None
    page = int(request.GET.get("page", 1) or 1)
    per_page = min(int(request.GET.get("per_page", 50) or 50), 200)
    return JsonResponse(
        get_daily_comments(
            target_date,
            page=page,
            per_page=per_page,
            user=request.user,
            mine=_mine_param(request),
            **_filter_params(request),
        )
    )


@login_required
@api_okdesk_active_grouped_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def api_okdesk_active_grouped(request):
    from .services_okdesk_dashboard import get_active_grouped_by_status

    return JsonResponse(
        {
            "groups": get_active_grouped_by_status(
                user=request.user,
                mine=_mine_param(request),
                **_filter_params(request),
                **_date_range_params(request),
            )
        }
    )


@login_required
@api_okdesk_by_status_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def api_okdesk_by_status(request, status_name):
    from urllib.parse import unquote

    from .services_okdesk_dashboard import get_issues_by_status

    page = int(request.GET.get("page", 1) or 1)
    return JsonResponse(
        get_issues_by_status(
            unquote(status_name),
            page=page,
            user=request.user,
            mine=_mine_param(request),
            **_filter_params(request),
            **_date_range_params(request),
        )
    )


@login_required
@api_okdesk_analytics_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def api_okdesk_analytics(request):
    """Сводная аналитика за период (по умолчанию — последние 30 дней)."""
    from .services_okdesk_analytics import get_okdesk_analytics

    only_created = (request.GET.get("only_period_created", "") or "").lower() in (
        "1",
        "true",
        "yes",
    )
    return JsonResponse(
        get_okdesk_analytics(
            user=request.user,
            mine=_mine_param(request),
            only_period_created=only_created,
            **_filter_params(request),
            **_date_range_params(request),
        )
    )


@login_required
@api_okdesk_authors_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def api_okdesk_authors(request):
    """Список уникальных инициаторов заявок для автодополнения фильтра."""
    from .services_okdesk_dashboard import get_distinct_authors

    q = (request.GET.get("q", "") or "").strip()
    return JsonResponse({"authors": get_distinct_authors(q, limit=200, instance_id=_instance_param(request))})


@login_required
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def api_okdesk_instances(request):
    """Лёгкий список активных инстансов Okdesk для селекта «Подрядчик»."""
    instances = (
        OkdeskInstance.objects.filter(is_active=True)
        .select_related("service_provider")
        .order_by("service_provider__name")
    )
    return JsonResponse({"instances": [{"id": i.id, "provider_name": i.provider_name} for i in instances]})


@login_required
@api_okdesk_closed_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def api_okdesk_closed(request):
    from .services_okdesk_dashboard import get_closed_issues

    page = int(request.GET.get("page", 1) or 1)
    filters = _filter_params(request)
    return JsonResponse(
        get_closed_issues(
            page=page,
            search=filters["search"],
            author=filters["author"],
            instance_id=filters["instance_id"],
            user=request.user,
            mine=_mine_param(request),
            **_date_range_params(request),
        )
    )


@login_required
@api_okdesk_issue_detail_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def api_okdesk_issue_detail(request, issue_id):
    from .services_okdesk_dashboard import get_issue_detail

    instance_id = _resolve_instance_id(request)
    if instance_id is None:
        return JsonResponse({"error": "укажите параметр ?instance=<id>"}, status=400)
    detail = get_issue_detail(instance_id, int(issue_id))
    if not detail:
        return JsonResponse({"error": "issue not found"}, status=404)
    return JsonResponse(detail)


def _start_export(kind, params):
    """Ставит экспорт в Celery, возвращает JsonResponse 202 с task_id."""
    from .tasks import build_okdesk_export_task

    try:
        task_id = build_okdesk_export_task.delay(kind, params).id
    except Exception:
        logger.exception("enqueue okdesk export failed: kind=%s", kind)
        return JsonResponse({"ok": False, "error": "Не удалось поставить задачу"}, status=500)
    return JsonResponse(
        {
            "ok": True,
            "task_id": task_id,
            "status_url": f"/integrations/okdesk/sync-status/?ids={task_id}",
            "download_url": f"/integrations/okdesk/api/export/{task_id}/download/",
        },
        status=202,
    )


@login_required
@export_okdesk_created_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def export_okdesk_created(request, date_str):
    return _start_export("created", {"date_str": date_str, "instance_id": _instance_param(request)})


@login_required
@export_okdesk_closed_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def export_okdesk_closed(request, date_str):
    return _start_export("closed", {"date_str": date_str, "instance_id": _instance_param(request)})


@login_required
@export_okdesk_by_status_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def export_okdesk_by_status(request, status_name):
    from urllib.parse import unquote

    return _start_export("by_status", {"status_name": unquote(status_name), "instance_id": _instance_param(request)})


@login_required
@export_okdesk_active_all_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def export_okdesk_active_all(request):
    return _start_export("active_all", {"instance_id": _instance_param(request)})


@login_required
@export_okdesk_active_filtered_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def export_okdesk_active_filtered(request):
    """Активные заявки с применением текущих фильтров (q/author/mine/date_from/date_to)."""
    return _start_export("active_filtered", _filtered_export_params(request))


@login_required
@export_okdesk_closed_filtered_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def export_okdesk_closed_filtered(request):
    """Закрытые заявки с применением текущих фильтров."""
    return _start_export("closed_filtered", _filtered_export_params(request))


def _filtered_export_params(request):
    """Параметры для filtered-экспортов. user сериализуем через id — Celery
    его подгрузит обратно в таске (см. _resolve_user_for_export)."""
    return {
        "user_id": request.user.id,
        "mine": _mine_param(request),
        **_filter_params(request),
        **_date_range_params(request),
    }


@login_required
@okdesk_export_download_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def okdesk_export_download(request, task_id):
    """Отдаёт готовый Excel из cache по task_id. После успешной отдачи —
    удаляет ключ (одноразовое скачивание)."""
    from base64 import b64decode

    from django.core.cache import cache

    from .tasks import OKDESK_EXPORT_CACHE_PREFIX

    cache_key = f"{OKDESK_EXPORT_CACHE_PREFIX}{task_id}"
    payload = cache.get(cache_key)
    if not payload:
        return JsonResponse(
            {"ok": False, "error": "Файл не готов или истёк срок хранения. Запустите экспорт заново."},
            status=404,
        )
    content = b64decode(payload["content_b64"])
    filename = payload["filename"]
    resp = HttpResponse(
        content,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    resp["Content-Disposition"] = f'attachment; filename="{filename}"'
    cache.delete(cache_key)
    return resp


@login_required
@okdesk_refresh_issue_comments_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_http_methods(["POST"])
def okdesk_refresh_issue_comments(request, issue_id):
    """Запускает фоновую точечную синхронизацию комментариев заявки.

    Возвращает task_id; фронт опрашивает /sync-status/ и после ready=true
    перезагружает заявку из БД. Раньше делался синхронный requests.get
    к Okdesk прямо во view — блокировал ASGI-worker на время сетевого
    ответа Okdesk.
    """
    from .tasks import refresh_okdesk_issue_comments_task

    instance_id = _resolve_instance_id(request)
    if instance_id is None:
        return JsonResponse({"ok": False, "error": "укажите параметр ?instance=<id>"}, status=400)

    try:
        task_id = refresh_okdesk_issue_comments_task.delay(instance_id, int(issue_id)).id
    except Exception:
        logger.exception("enqueue refresh comments failed for issue %s", issue_id)
        return JsonResponse({"ok": False, "error": "Не удалось поставить задачу"}, status=500)
    return JsonResponse({"ok": True, "task_id": task_id}, status=202)


@login_required
@okdesk_post_comment_schema
@permission_required("integrations.post_okdesk_comment", raise_exception=True)
@require_http_methods(["POST"])
@ensure_csrf_cookie
def okdesk_post_comment(request, issue_id):
    """Отправка комментария в Okdesk от имени пользователя.

    Требует личный API-токен (UserOkdeskToken). Возвращает созданный комментарий.
    """
    from .services_okdesk_send import OkdeskSendError, post_comment_to_okdesk

    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "Неверный формат JSON"}, status=400)

    content = (body.get("content") or "").strip()
    is_public = bool(body.get("is_public", True))

    instance_id = _resolve_instance_id(request)
    if instance_id is None:
        return JsonResponse({"ok": False, "error": "укажите параметр ?instance=<id>"}, status=400)
    instance = OkdeskInstance.objects.filter(pk=instance_id, is_active=True).select_related("service_provider").first()
    if instance is None:
        return JsonResponse({"ok": False, "error": "Инстанс Okdesk не найден или отключён"}, status=404)

    try:
        comment = post_comment_to_okdesk(request.user, instance, int(issue_id), content, is_public=is_public)
    except OkdeskSendError as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=e.status_code)
    except Exception:
        logger.exception("post comment failed for issue %s by %s", issue_id, request.user.username)
        return JsonResponse({"ok": False, "error": "Внутренняя ошибка сервера"}, status=500)

    logger.info("Okdesk comment posted: issue=%s user=%s", issue_id, request.user.username)
    return JsonResponse({"ok": True, "comment": comment})


# Anti-spam lock для ручного sync (одновременно может бежать только один)
_SYNC_LOCK_KEY = "okdesk:manual_sync:running"
_SYNC_LOCK_TTL = 60 * 60 * 4  # 4 часа — соответствует time_limit у sync_okdesk_issues


@login_required
@okdesk_sync_now_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_http_methods(["POST"])
def okdesk_sync_now(request):
    """Ручной запуск синхронизации заявок/комментариев из Okdesk API.

    Запуск асинхронный (.delay()): возвращает task_id, фронт опрашивает
    /sync-status/. Раньше использовался .apply().get() в потоке запроса —
    при таймауте Okdesk API это блокировало ASGI-worker и зависало приложение
    для всех пользователей.
    """
    from django.core.cache import cache

    from .tasks import sync_okdesk_comments, sync_okdesk_issues

    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        body = {}

    sync_issues = bool(body.get("issues", True))
    sync_comments = bool(body.get("comments", True))

    if not (sync_issues or sync_comments):
        return JsonResponse({"ok": False, "error": "Нечего синхронизировать"}, status=400)

    # Anti-spam: один ручной sync на инстанс. cache.add — атомарно.
    if not cache.add(_SYNC_LOCK_KEY, "1", timeout=_SYNC_LOCK_TTL):
        return JsonResponse(
            {"ok": False, "error": "Синхронизация уже запущена. Подождите её завершения."},
            status=409,
        )

    try:
        task_ids = {}
        if sync_issues:
            task_ids["issues"] = sync_okdesk_issues.delay().id
        if sync_comments:
            task_ids["comments"] = sync_okdesk_comments.delay().id
    except Exception as e:
        cache.delete(_SYNC_LOCK_KEY)
        logger.exception("Okdesk sync (manual): enqueue failed")
        return JsonResponse({"ok": False, "error": str(e)}, status=500)

    return JsonResponse({"ok": True, "tasks": task_ids})


@login_required
@okdesk_sync_status_schema
@permission_required("integrations.view_okdesk_issues", raise_exception=True)
@require_GET
def okdesk_sync_status(request):
    """Статус задач из последнего sync-now: { tasks: {issues|comments: state} }.

    Параметр ?ids=<id1>,<id2> — task_id'ы, полученные от sync-now.
    Когда все задачи терминальные — снимает anti-spam lock.
    """
    from celery.result import AsyncResult
    from django.core.cache import cache

    raw_ids = (request.GET.get("ids") or "").strip()
    if not raw_ids:
        return JsonResponse({"ok": False, "error": "ids required"}, status=400)
    # release_lock=1 — снять lock ручного sync. Передаётся только из UI sync-now,
    # чтобы refresh-comments / экспорты не сбрасывали lock чужой задачи.
    release_lock = (request.GET.get("release_lock") or "").lower() in ("1", "true", "yes")

    task_ids = [tid for tid in (s.strip() for s in raw_ids.split(",")) if tid]
    results = {}
    all_done = True
    for tid in task_ids:
        res = AsyncResult(tid)
        info = {"state": res.state, "ready": res.ready()}
        if res.ready():
            if res.successful():
                info["result"] = (
                    res.result
                    if isinstance(res.result, (dict, list, str, int, float, bool, type(None)))
                    else str(res.result)
                )
            else:
                info["error"] = str(res.result)
        else:
            all_done = False
        results[tid] = info

    if all_done and release_lock:
        cache.delete(_SYNC_LOCK_KEY)

    return JsonResponse({"ok": True, "all_done": all_done, "tasks": results})
