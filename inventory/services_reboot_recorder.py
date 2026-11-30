# inventory/services_reboot_recorder.py
"""
Импорт записи Chrome DevTools Recorder (JSON) в шаги сценария перезагрузки.

Запись делается в обычном Chrome у пользователя: DevTools -> Recorder -> Start recording, пройти по
веб-интерфейсу, Export -> JSON. Формат — puppeteer replay: {"title", "steps": [{"type": "navigate"|"click"|
"change"|"keyDown"|..., "selectors": [["aria/Войти"], ["#login"], ["xpath//html/..."], ...], "frame": [0]}]}.

Каждый элемент в записи описан несколькими селекторами — берём самый устойчивый, остальные кладём
в alt (исполнитель пробует их, если основной не нашёлся). Введённые логин/пароль заменяются на
{username}/{password}, чтобы пароль не остался в сценарии.
"""

import re
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

PASSWORD_HINTS = ("pass", "pwd", "парол", "secret")
USERNAME_HINTS = ("user", "login", "логин", "account", "admin", "имя", "name")
KEYS = {"Enter", "Tab", "Escape"}


def _flat(selectors) -> List[str]:
    """Только одноуровневые селекторы (многоуровневые — это проход через shadow DOM)."""
    out = []
    for chain in selectors or []:
        if isinstance(chain, list) and len(chain) == 1 and isinstance(chain[0], str):
            out.append(chain[0])
        elif isinstance(chain, str):
            out.append(chain)
    return out


def _quote(text: str) -> Optional[str]:
    if '"' not in text:
        return f'"{text}"'
    if "'" not in text:
        return f"'{text}'"
    return None


def _to_ours(sel: str) -> Optional[Tuple[int, str]]:
    """(приоритет, селектор в нашем формате XPath/CSS). Меньше — устойчивее."""
    if sel.startswith("xpath/"):
        xp = sel[len("xpath/") :]
        # короткий XPath по id/name — устойчивый, полный путь от /html — хрупкий
        return (1 if "@id=" in xp or "@name=" in xp else 5), xp
    if sel.startswith("pierce/"):
        css = sel[len("pierce/") :]
        return (2 if css.startswith("#") else 4), css
    if sel.startswith("aria/"):
        q = _quote(sel[len("aria/") :].split("[role=")[0].strip())
        # доступное имя у поля берётся из <label>/соседней ячейки — по тексту найдётся подпись, а не поле;
        # поэтому aria — последний запасной вариант
        return (6, f"//*[@aria-label={q} or @title={q} or normalize-space(.)={q} or @value={q}]") if q else None
    if sel.startswith("text/"):
        q = _quote(sel[len("text/") :].strip())
        return (3, f"//*[normalize-space(.)={q} or @value={q}][not(*[normalize-space(.)={q}])]") if q else None
    if sel.startswith("#") and re.fullmatch(r"#[\w-]+", sel):
        return 0, f'//*[@id="{sel[1:]}"]'
    return 4, sel  # прочий CSS


def pick_selectors(selectors) -> Tuple[str, List[str]]:
    ranked = sorted({r for r in (_to_ours(s) for s in _flat(selectors)) if r}, key=lambda r: r[0])
    if not ranked:
        return "", []
    best = ranked[0][1]
    return best, [sel for _, sel in ranked[1:] if sel != best]


def _hint(selectors) -> str:
    return " ".join(_flat(selectors)).lower()


def convert(recording: Dict, chain: str = "reboot") -> Dict:
    """
    -> {"steps": [...], "start_path": str|None, "warnings": [...]}
    chain="reboot": последний клик (и подтверждение после него) помечается как перезагрузка.
    """
    steps: List[Dict] = []
    warnings: List[str] = []
    start_path = None
    frame = []  # текущий фрейм (индексы, как в записи)
    raw_steps = recording.get("steps") if isinstance(recording, dict) else None
    if not isinstance(raw_steps, list):
        raise ValueError("это не запись Chrome Recorder: нет списка steps")

    def go_frame(target):
        nonlocal frame
        target = list(target or [])
        if target == frame:
            return
        steps.append({"type": "switch_frame", "selector": "default", "wait": 0.5})
        for idx in target:
            steps.append({"type": "switch_frame", "selector": f"index:{idx}", "wait": 0.5})
        frame = target

    for n, st in enumerate(raw_steps, 1):
        kind = st.get("type")
        if kind in ("setViewport", "keyUp", "hover", "scroll", "close", "waitForExpression", "customStep"):
            continue
        if kind == "navigate":
            parts = urlsplit(st.get("url", ""))
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            if start_path is None and not steps:
                start_path = path
            else:
                steps.append({"type": "open", "path": path, "wait": 1})
            frame = []
            continue
        if kind == "waitForElement":
            steps.append({"type": "wait", "wait": 2})
            continue
        if kind == "keyDown":
            if st.get("key") in KEYS:
                go_frame(st.get("frame"))
                steps.append({"type": "key", "key": st["key"], "wait": 1})
            continue
        if kind not in ("click", "doubleClick", "change"):
            warnings.append(f"шаг {n}: тип «{kind}» пропущен")
            continue
        selector, alt = pick_selectors(st.get("selectors"))
        if not selector:
            warnings.append(f"шаг {n}: у элемента нет пригодного селектора — пропущен")
            continue
        go_frame(st.get("frame"))
        if kind == "change":
            hint = _hint(st.get("selectors"))
            prev = raw_steps[n - 2] if n >= 2 else {}
            if prev.get("type") == "click" and set(_flat(prev.get("selectors"))) & set(_flat(st.get("selectors"))):
                hint += " " + _hint(prev.get("selectors"))  # у клика по полю бывает aria-подпись, у ввода — нет
                if steps and steps[-1].get("_raw") == n - 1:
                    steps.pop()  # клик по полю перед вводом не нужен
            value = st.get("value", "")
            if any(h in hint for h in PASSWORD_HINTS):
                value = "{password}"
            elif any(h in hint for h in USERNAME_HINTS):
                value = "{username}"
            else:
                warnings.append(
                    f"шаг {n}: введено «{value[:30]}» — если это логин или пароль, замените на {{username}} / {{password}}"
                )
            steps.append({"type": "send_keys", "selector": selector, "alt": alt, "value": value, "wait": 1})
        else:
            steps.append({"type": "click", "selector": selector, "alt": alt, "wait": 2, "_raw": n})

    for step in steps:
        step.pop("_raw", None)

    if chain == "reboot":
        clicks = [i for i, s in enumerate(steps) if s["type"] == "click"]
        if clicks:
            steps[clicks[-1]]["reboot"] = True
            warnings.append(
                "последний клик помечен как перезагрузка; если после него аппарат спрашивает подтверждение, "
                "добавьте шаг «Подтвердить диалог» и тоже отметьте его как перезагрузку"
            )
        else:
            warnings.append("в записи нет кликов — отметьте шаг перезагрузки вручную")
    elif chain == "identify":
        warnings.append("добавьте шаги «Сверить серийник» (и «Сверить MAC») — запись их не содержит")
    return {"steps": steps, "start_path": start_path, "warnings": warnings}
