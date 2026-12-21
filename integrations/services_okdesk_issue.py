"""Отправка заявки в Okdesk подрядчика.

Личный токен позволяет указать и компанию под наблюдением. Если токена нет
или Okdesk явно отказал в доступе, используем ключ сотрудника с той же
привязкой к карточке и по возможности указываем пользователя как контакт.
"""

import logging

import requests

from .services_okdesk_send import redact_okdesk_token

logger = logging.getLogger(__name__)

FOREIGN_COMPANY_MARKER = "владельца ключа"
REQUEST_TIMEOUT = 15

MODE_STAFF = "staff"
MODE_USER = "user"


class NoOkdeskTokenError(Exception):
    """Нет ни ключа сотрудника у инстанса, ни личного токена у пользователя."""


def okdesk_errors_text(resp) -> str:
    """Достаёт человекочитаемый текст из тела ошибки Okdesk ({"errors": ...})."""
    try:
        errors = resp.json().get("errors")
    except Exception:
        return ""
    if isinstance(errors, dict):
        parts = []
        for v in errors.values():
            parts.extend(v if isinstance(v, list) else [str(v)])
        return "; ".join(parts)
    if isinstance(errors, list):
        return "; ".join(str(e) for e in errors)
    return str(errors or "")


def has_staff_token(instance) -> bool:
    return bool(instance and instance.encrypted_staff_token)


def equipment_link(equipment) -> dict:
    """Поля привязки заявки к карточке оборудования: оборудование, объект обслуживания, компания."""
    if equipment is None:
        return {}
    raw = equipment.raw_data or {}
    link = {"equipment_ids": [equipment.equipment_id]}
    # Площадка принимается при создании как maintenance_entity_id, а в GET /issues/{id}
    # возвращается как service_object_id (проверено заявкой #77)
    maintenance_entity_id = (raw.get("maintenance_entity") or {}).get("id")
    if maintenance_entity_id:
        link["maintenance_entity_id"] = maintenance_entity_id
    company_id = (raw.get("company") or {}).get("id")
    if company_id:
        link["company_id"] = company_id
    return link


def _post_issue(instance, api_token, payload):
    return requests.post(
        f"{instance.api_url}/issues/",
        params={"api_token": api_token},
        json={"issue": payload},
        verify=instance.verify_ssl,
        timeout=REQUEST_TIMEOUT,
    )


def find_contact_id(instance, staff_token, user):
    """Ищет контакт пользователя ключом сотрудника: по email, затем по точному ФИО (только единственное совпадение)."""

    def get(params):
        resp = requests.get(
            f"{instance.api_url}/contacts/",
            params={"api_token": staff_token, **params},
            verify=instance.verify_ssl,
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            return None
        return resp.json()

    if user.email:
        found = get({"email": user.email})
        if isinstance(found, dict) and found.get("id"):
            return found["id"]

    if user.last_name and user.first_name:
        full_name = f"{user.last_name} {user.first_name}".strip().lower()
        found = get({"search_string": user.last_name})
        if isinstance(found, dict):
            found = [found]
        matches = [
            c.get("id")
            for c in found or []
            if c.get("id") and (c.get("name") or "").strip().lower().startswith(full_name)
        ]
        if len(matches) == 1:
            return matches[0]
    return None


def resolve_contact_id(instance, user, staff_token):
    """id контакта пользователя в Okdesk подрядчика; найденный запоминается в OkdeskContactLink."""
    from .models import OkdeskContactLink

    link = OkdeskContactLink.objects.filter(instance=instance, user=user).first()
    if link:
        return link.contact_id
    try:
        contact_id = find_contact_id(instance, staff_token, user)
    except (requests.RequestException, ValueError) as exc:
        logger.warning(
            f"Okdesk ({instance.provider_name}): не удалось найти контакт {user.username}: "
            f"{redact_okdesk_token(exc)}"
        )
        return None
    if contact_id:
        OkdeskContactLink.objects.update_or_create(instance=instance, user=user, defaults={"contact_id": contact_id})
    return contact_id


def _post_as_staff(instance, user, payload, link, serial):
    """Заявка ключом сотрудника с поиском контактного лица."""
    staff_token = instance.get_staff_token()
    staff_payload = {**payload, **link}
    contact_id = resolve_contact_id(instance, user, staff_token)
    if contact_id:
        staff_payload["contact_id"] = contact_id
    else:
        logger.warning(
            f"Okdesk ({instance.provider_name}): контакт пользователя {user.username} не найден — "
            f"заявка по serial={serial} уйдёт ключом сотрудника без контактного лица"
        )
    return _post_issue(instance, staff_token, staff_payload)


def create_issue(instance, user, token_obj, payload, equipment=None, serial=""):
    """Возвращает (ответ Okdesk, способ: user | staff). При сетевой ошибке не дублируем POST."""
    link = equipment_link(equipment)
    if token_obj is not None:
        resp = _post_issue(instance, token_obj.get_token(), {**payload, **link})
        denied = resp.status_code in (401, 403) or (
            resp.status_code == 422 and FOREIGN_COMPANY_MARKER in okdesk_errors_text(resp)
        )
        if not denied or not has_staff_token(instance):
            return resp, MODE_USER
        logger.warning(
            f"Okdesk ({instance.provider_name}): отказ по личному токену {user.username} "
            f"(HTTP {resp.status_code}, serial={serial}) — используем ключ сотрудника"
        )
    elif not has_staff_token(instance):
        raise NoOkdeskTokenError()
    return _post_as_staff(instance, user, payload, link, serial), MODE_STAFF
