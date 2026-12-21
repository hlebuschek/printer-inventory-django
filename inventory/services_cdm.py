"""Распознавание данных HP в готовом XML. К CDM обращается только GLPI Agent."""

import re


def is_hp(printer, info=None):
    info = info or {}
    model = printer.device_model
    names = [info.get("MANUFACTURER"), info.get("MODEL"), printer.model]
    if model:
        names += [model.name, getattr(model.manufacturer, "name", "")]
    return hp_name(*names)


def hp_name(*names):
    return any(re.match(r"^\s*(hp\b|hewlett[ -]+packard\b|(?:color )?laserjet\b)", str(name), re.I) for name in names)


def toner_fields(device):
    cart = device.get("CARTRIDGES") or {}
    if not isinstance(cart, dict):
        return set()
    fields = set()
    for color in ("black", "cyan", "magenta", "yellow"):
        level = str(cart.get("TONER" + color.upper(), "")).strip()
        if re.fullmatch(r"(?:100|[0-9]{1,2})%?", level):
            fields.add("toner_" + color)
    return fields


def covers_rules(printer, device, rules):
    if not rules or not is_hp(printer, device.get("INFO")):
        return False
    fields = toner_fields(device)
    return all(not rule.is_calculated and rule.field_name in fields for rule in rules)
