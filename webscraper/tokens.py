"""Estimación de tokens y paginación del Markdown."""

from __future__ import annotations

import hashlib
import math
import re



# --------------------------------------------------------------------------- #
# Estimación de tokens (sin dependencias)
# --------------------------------------------------------------------------- #
# El tokenizador de Claude no es público, así que se estima por tipo de fragmento. Los pesos se
# ajustaron contra el máximo de dos tokenizadores BPE públicos (cl100k y o200k) en 41 textos
# reales (Markdown de webs en 19 idiomas con 13 escrituras, prosa literaria en 6 idiomas, un PDF,
# JSON y código) y muestras de base64, JWT, hashes y emojis. En fragmentos no usados para
# ajustar quedó entre 0,89 y 1,30 veces la referencia (p1-p99; mediana 1,10): los pesos llevan
# +10 % para que tienda a pasarse. Lo que más se queda corto es la prosa italiana (~0,88).

_HAN = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f"   # kanji, hanzi, kana
_HANGUL = "\uac00-\ud7af\u1100-\u11ff\u3130-\u318f"
_LATIN = "A-Za-z\u00c0-\u024f\u1e00-\u1eff"
_EMOJI = "\U0001F000-\U0001FAFF\u2600-\u27bf\u2b00-\u2bff\ufe0f\u200d\U000E0020-\U000E007F"
_B64 = "A-Za-z0-9+/_\\-"
# Bloques Unicode completos (letras y signos combinados) por familia de escritura:
# (bloques, coste por palabra, coste por carácter)
_SCRIPTS: dict[str, tuple[str, float, float]] = {
    "cyr": ("\u0400-\u052f", 1.74, 0.40),
    "greek": ("\u0370-\u03ff\u1f00-\u1fff", 0.0, 1.09),
    "hebrew": ("\u0590-\u05ff", 0.13, 1.14),
    "arabic": ("\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff\ufb50-\ufdff\ufe70-\ufeff", 2.71, 0.28),
    "indic": ("\u0900-\u0dff", 0.96, 1.01),                            # devanagari ... sinhala
    "sea": ("\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff", 0.33, 0.93),   # tailandés, lao, birmano, jemer
    "armenian": ("\u0530-\u058f", 1.87, 1.83),
    "georgian": ("\u10a0-\u10ff\u1c90-\u1cbf\u2d00-\u2d2f", 0.0, 2.11),
    "ethiopic": ("\u1200-\u139f\u2d80-\u2ddf", 0.27, 2.90),
}
_TOKEN_PIECE = re.compile(
    # base64, JWT, IDs aleatorios: mayúsculas, minúsculas y dígitos mezclados (16+ caracteres)
    rf"(?P<blob>(?<![{_B64}])(?=[{_B64}]*\d)(?=[{_B64}]*[a-z])(?=[{_B64}]*[A-Z])[{_B64}]{{16,}}=*)"
    rf"|(?P<hex>(?<![A-Za-z0-9])(?=[0-9a-fA-F]*\d)(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{{16,}}(?![A-Za-z0-9]))"
    rf"|(?P<emoji>[{_EMOJI}]+)|(?P<han>[{_HAN}])|(?P<hangul>[{_HANGUL}]+)"
    + "".join(f"|(?P<{name}>[{blocks}]+)" for name, (blocks, _, _) in _SCRIPTS.items())
    + rf"|(?P<latin>[{_LATIN}]+)|(?P<other>[^\W\d_]+)|(?P<num>\d+)|(?P<nl>\n+)|(?P<sp>[ \t]{{2,}})"
    rf"|(?P<ws>\s)|(?P<sym>[^\w\s]+)|(?P<rest>.)", re.S)
_TOKEN_MARGIN = 1.10


def _piece_cost(kind: str, piece: str) -> float:
    """Tokens estimados de un fragmento. Crece con la longitud del fragmento (lo usa el corte
    por caracteres de _token_window_end)."""
    if kind == "latin":       # palabra latina: más larga o con acentos, más tokens
        accents = 0 if piece.isascii() else sum(1 for ch in piece if ord(ch) > 127)
        cost = 0.36 + 0.21 * len(piece) + 1.28 * accents
    elif kind == "ws":        # un espacio simple va pegado a la palabra siguiente
        return 0.0
    elif kind in _SCRIPTS:
        _, per_word, per_char = _SCRIPTS[kind]
        cost = per_word + per_char * len(piece)
    elif kind == "han":
        cost = 1.28
    elif kind == "hangul":
        cost = 1.61 * len(piece)
    elif kind == "num":       # los tokenizadores agrupan los dígitos de 3 en 3
        cost = 1.56 * math.ceil(len(piece) / 3)
    elif kind == "sym":       # puntuación y símbolos de Markdown (**, ](, |, ...)
        cost = 0.48 + 0.011 * (len(piece) - 1)
    elif kind == "blob":
        cost = 0.71 * len(piece)
    elif kind == "hex":
        cost = 0.55 * len(piece)
    elif kind == "emoji":     # por bytes: modificadores de tono, ZWJ y banderas suman
        cost = 0.69 * len(piece.encode("utf-8", "surrogatepass"))
    elif kind == "other":     # escrituras poco comunes: estimación prudente
        cost = 1.56 + 3.63 * len(piece)
    elif kind == "nl":
        cost = 1.05
    elif kind == "sp":        # sangrías y celdas vacías de tablas
        cost = 1.54
    else:                     # rest: guion bajo o signo combinado suelto (va pegado a lo vecino)
        cost = 0.0
    return cost * _TOKEN_MARGIN


def estimate_tokens(text: str) -> int:
    """Tokens aproximados de `text` para un LLM (suele pasarse ~10 %; rara vez se queda corto)."""
    # Suma simple en el mismo orden que _token_window_end: ambos dan el mismo número
    total = 0.0
    for m in _TOKEN_PIECE.finditer(text):
        total += _piece_cost(m.lastgroup, m.group())
    return math.ceil(total)


def _token_window_end(text: str, start: int, budget: int) -> int:
    """Mayor posición `end` tal que text[start:end] cabe en `budget` tokens estimados.

    Corta entre fragmentos; solo si el primer fragmento de la ventana ya no cabe entero (una
    «palabra» de miles de letras, una tira base64...) lo parte por caracteres. Siempre avanza
    al menos un carácter."""
    limit = budget - 1e-6     # margen para que la suma no supere el presupuesto por redondeo
    used = 0.0
    for m in _TOKEN_PIECE.finditer(text, start):
        kind, piece = m.lastgroup, m.group()
        cost = _piece_cost(kind, piece)
        if used + cost <= limit:
            used += cost
            continue
        if m.start() > start:            # cortar entre fragmentos, sin partir palabras ni números
            return m.start()
        # El coste de un prefijo crece con su longitud: búsqueda binaria del mayor que cabe
        lo, hi = 0, len(piece) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _piece_cost(kind, piece[:mid]) <= limit:
                lo = mid
            else:
                hi = mid - 1
        return max(m.start() + lo, start + 1)
    return len(text)


def content_hash(text: str) -> str:
    """Huella corta del Markdown completo: si cambia entre llamadas, los offsets ya no cuadran."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def window_end(text: str, offset: int, max_chars: int = 0, max_tokens: int | None = None) -> int:
    """Fin de la ventana que empieza en `offset` (por tokens si max_tokens > 0, por caracteres si
    max_chars > 0, o todo), retrocediendo hasta un salto de párrafo si hay uno en su mitad final."""
    total = len(text)
    if max_tokens and max_tokens > 0:
        end = _token_window_end(text, offset, max_tokens)
    elif max_chars > 0:
        end = min(total, offset + max_chars)
    else:
        end = total
    if end < total:
        cut = text.rfind("\n\n", offset + (end - offset) // 2, end)
        if cut != -1:
            end = cut
    return end


def paginate(text: str, offset: int, max_chars: int = 0, expected_hash: str | None = None,
             max_tokens: int | None = None) -> dict:
    """Corta el texto en una ventana que empieza en `offset` e intenta terminar en un párrafo.

    El tamaño se mide en tokens estimados si se da `max_tokens` (> 0), o en caracteres con
    `max_chars` (> 0); con ambos a 0 devuelve todo. Los offsets siempre son posiciones de
    carácter. Con `expected_hash` (el `content_hash` de una llamada anterior) avisa si el
    contenido cambió entre llamadas: entonces los offsets anteriores ya no apuntan al mismo sitio."""
    total = len(text)
    offset = max(0, min(offset, total))
    end = window_end(text, offset, max_chars, max_tokens)
    return {
        "markdown": text[offset:end],
        "offset": offset,
        "total_chars": total,
        "next_offset": end if end < total else None,
        "truncated": end < total,
        "tokens_estimated": estimate_tokens(text[offset:end]),
        "total_tokens_estimated": estimate_tokens(text),
        "content_hash": content_hash(text),
        **({"content_changed": True} if expected_hash and expected_hash.strip().lower() != content_hash(text)
           else {}),
    }
