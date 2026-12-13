"""Acciones de página (--actions) para el navegador."""

from __future__ import annotations

import json
import re



MAX_ACTIONS = 20              # acciones de página por llamada
MAX_ACTION_WAIT_MS = 10_000   # tope de una acción {"wait": ms}
MAX_TYPE_CHARS = 2_000        # tope del texto de una acción {"type": ...}
SCROLL_BOTTOM_ROUNDS = 10     # vueltas de {"scroll": "bottom"} (scroll infinito)

# Acción -> claves adicionales que admite
ACTION_KINDS: dict[str, tuple[str, ...]] = {
    "click": (), "type": ("text",), "press": ("selector",), "scroll": (), "wait": (), "wait_for": (),
}


def parse_actions(value) -> list[dict]:
    """Valida y normaliza las acciones de página (JSON en texto, un dict o una lista de dicts).

    Acciones: {"click": sel}, {"type": sel, "text": "..."}, {"press": "Enter", "selector": sel?},
    {"scroll": "bottom" | píxeles}, {"wait": ms}, {"wait_for": sel}. Lanza ValueError si algo no cuadra."""
    if value is None or value == "" or value == []:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as e:
            raise ValueError(f"Las acciones no son JSON válido: {e}") from None
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        raise ValueError("Las acciones deben ser una lista JSON de objetos, p. ej. [{\"click\": \"#mas\"}].")
    if len(value) > MAX_ACTIONS:
        raise ValueError(f"Demasiadas acciones ({len(value)}); el máximo es {MAX_ACTIONS}.")

    def selector(i, v, what="selector"):
        if not isinstance(v, str) or not v.strip() or len(v) > 500:
            raise ValueError(f"Acción {i}: el {what} debe ser un texto no vacío (máx. 500 caracteres).")
        return v.strip()

    out = []
    for i, a in enumerate(value, 1):
        if not isinstance(a, dict):
            raise ValueError(f"Acción {i}: debe ser un objeto JSON, p. ej. {{\"click\": \"#mas\"}}.")
        kinds = [k for k in ACTION_KINDS if k in a]
        if len(kinds) != 1:
            raise ValueError(f"Acción {i}: usa exactamente una de {', '.join(ACTION_KINDS)}.")
        kind = kinds[0]
        extra = set(a) - {kind, *ACTION_KINDS[kind]}
        if extra:
            raise ValueError(f"Acción {i}: clave no admitida para {kind!r}: {', '.join(sorted(extra))}.")
        v = a[kind]
        if kind in ("click", "wait_for"):
            out.append({kind: selector(i, v)})
        elif kind == "type":
            text = a.get("text")
            if not isinstance(text, str) or len(text) > MAX_TYPE_CHARS:
                raise ValueError(f"Acción {i}: 'type' necesita \"text\" (texto de hasta {MAX_TYPE_CHARS} caracteres).")
            out.append({"type": selector(i, v), "text": text})
        elif kind == "press":
            if not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9+]{1,40}", v):
                raise ValueError(f"Acción {i}: 'press' espera una tecla como \"Enter\" o \"Control+a\".")
            act = {"press": v}
            if "selector" in a:
                act["selector"] = selector(i, a["selector"])
            out.append(act)
        elif kind == "scroll":
            if v == "bottom":
                out.append({"scroll": "bottom"})
            elif isinstance(v, int) and not isinstance(v, bool) and -100_000 <= v <= 100_000 and v:
                out.append({"scroll": v})
            else:
                raise ValueError(f"Acción {i}: 'scroll' espera \"bottom\" o un número de píxeles (±100000).")
        else:  # wait
            if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= MAX_ACTION_WAIT_MS:
                raise ValueError(f"Acción {i}: 'wait' espera milisegundos entre 0 y {MAX_ACTION_WAIT_MS}.")
            out.append({"wait": v})
    return out


def describe_action(a: dict) -> str:
    """Texto corto de una acción para los avisos (sin el texto tecleado, que puede ser largo)."""
    kind = next(k for k in ACTION_KINDS if k in a)
    if kind == "type":
        return f"type {a['type']!r}"
    if kind == "press" and a.get("selector"):
        return f"press {a['press']!r} en {a['selector']!r}"
    return f"{kind} {a[kind]!r}"


def actions_budget_s(actions: list[dict], step_ms: int) -> float:
    """Segundos que pueden llegar a tardar las acciones (para el plazo total del navegador)."""
    total = 0.0
    for a in actions:
        if "wait" in a:
            total += a["wait"] / 1000
        elif a.get("scroll") == "bottom":
            total += SCROLL_BOTTOM_ROUNDS * 1.0
        elif "scroll" in a:
            total += 0.5
        else:   # click / type / press / wait_for: hasta un paso completo más la espera a que se asiente
            total += step_ms / 1000 + 5
    return total
