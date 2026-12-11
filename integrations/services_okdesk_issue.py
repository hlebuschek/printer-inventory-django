"""Отправка заявки в Okdesk подрядчика.

1. Если у инстанса задан ключ сотрудника (encrypted_staff_token) — заявка уходит им:
   компания, объект обслуживания и оборудование берутся из карточки справочника
   по серийнику, пользователь — контактным лицом (если найден в Okdesk; иначе без
   контакта, ФИО и телефон остаются в доп. атрибутах). Автор заявки — сотрудник.
2. Ключа сотрудника нет, либо Okdesk его отказал/не ответил — личный токен
   пользователя (если он есть). Ключ контактного лица Okdesk жёстко привязывает к
   основной компании контакта: company_id игнорируется, а оборудование и объект из
   «компаний под наблюдением» отклоняются («... не связан с компанией владельца
   ключа»). Тогда заявка повторяется без привязки к карточке.
"""

import logging

import requests

from .services_okdesk_send import redact_okdesk_token

logger = logging.getLogger(__name__)

LINK_KEYS = ("equipment_ids", "maintenance_entity_id")
FOREIGN_COMPANY_MARKER = "владельца ключа"
REQUEST_TIMEOUT = 15

MODE_STAFF = "staff"
MODE_USER = "user"
MODE_USER_UNLINKED = "user_unlinked"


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
    """Заявка ключом сотрудника. Возвращает ответ Okdesk (любой статус) или None при сетевой ошибке."""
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
    try:
        return _post_issue(instance, staff_token, staff_payload)
    except requests.RequestException as exc:
        logger.warning(f"Okdesk ({instance.provider_name}): ключ сотрудника недоступен: {redact_okdesk_token(exc)}")
        return None


def _post_as_user(instance, token_obj, payload, link, serial):
    """Заявка личным токеном; при отказе «владельца ключа» — повтор без привязки к карточке."""
    user_link = {k: v for k, v in link.items() if k in LINK_KEYS}
    user_token = token_obj.get_token()
    resp = _post_issue(instance, user_token, {**payload, **user_link})
    if not (user_link and resp.status_code == 422 and FOREIGN_COMPANY_MARKER in okdesk_errors_text(resp)):
        return resp, MODE_USER
    logger.warning(
        f"Okdesk ({instance.provider_name}): карточка serial={serial} ({link}) не в компании владельца "
        f"ключа пользователя {token_obj.user.username} — отправляем без привязки к карточке"
    )
    return _post_issue(instance, user_token, payload), MODE_USER_UNLINKED


def create_issue(instance, user, token_obj, payload, equipment=None, serial=""):
    """Создаёт заявку в Okdesk. Возвращает (ответ Okdesk, способ: staff | user | user_unlinked).

    token_obj — личный UserOkdeskToken пользователя или None. Ответ последнего шага
    отдаётся как есть — разбор статуса (401/422/...) остаётся вызывающему. Сетевые
    ошибки пробрасываются; если отправить нечем — NoOkdeskTokenError.
    """
    link = equipment_link(equipment)

    if has_staff_token(instance):
        resp = _post_as_staff(instance, user, payload, link, serial)
        if resp is not None and resp.status_code in (200, 201):
            return resp, MODE_STAFF
        if token_obj is None:
            if resp is None:
                raise requests.ConnectionError("ключ сотрудника Okdesk недоступен")
            return resp, MODE_STAFF
        if resp is not None:
            logger.warning(
                f"Okdesk ({instance.provider_name}): ключ сотрудника не создал заявку по serial={serial} "
                f"(HTTP {resp.status_code}: {okdesk_errors_text(resp)}) — пробуем личный токен {user.username}"
            )

    if token_obj is None:
        raise NoOkdeskTokenError()
    return _post_as_user(instance, token_obj, payload, link, serial)
