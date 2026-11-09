import json
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field

# Field choices mirror docs/diseno-del-sistema/Esquema del vault de campaña.md exactly — do
# not add values here without updating that document first (CLAUDE.md sección 4).
ENTITY_FIELD_CHOICES = {
    "personajes": {
        "tipo": ["PJ", "NPC", "Deidad / Entidad", "Antagonista"],
        "estado": ["Vivo", "Muerto", "Desaparecido", "Desconocido"],
        "relacion_con_grupo": ["Aliado", "Neutral", "Hostil", "Desconocido"],
    },
    "lugares": {
        "tipo": ["Región", "Ciudad", "Edificio", "Punto de interés", "Plano / Reino"],
    },
    "facciones": {
        "tipo": ["Gremio", "Reino", "Culto", "Familia", "Organización criminal", "Otro"],
        "relacion_con_grupo": ["Aliado", "Neutral", "Hostil", "Desconocido"],
    },
    "objetos": {
        "tipo": ["Arma", "Artefacto mágico", "Documento", "Llave narrativa", "Otro"],
    },
    "hilos-narrativos": {
        "estado": ["Abierto", "En progreso", "Resuelto", "Abandonado"],
    },
}

INGESTION_TIMEOUT_SECONDS = 180


@dataclass
class IngestionEntity:
    key: str
    nombre: str
    campos: dict = field(default_factory=dict)
    linea_historial: str = ""
    descripcion: str = ""


@dataclass
class IngestionResult:
    entities: list[IngestionEntity]
    ambiguous: list[str]
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None


def _catalog_text(existing: dict[str, list[str]]) -> str:
    lines = []
    for key, names in existing.items():
        joined = ", ".join(names) if names else "(ninguna todavía)"
        lines.append(f"- {key}: {joined}")
    return "\n".join(lines)


def _schema_text() -> str:
    lines = []
    for key, fields_ in ENTITY_FIELD_CHOICES.items():
        field_lines = "; ".join(f'"{name}" ∈ {choices}' for name, choices in fields_.items())
        lines.append(f"- {key}: {field_lines}" if field_lines else f"- {key}: (sin campos de opción fija)")
    return "\n".join(lines)


def _build_system_prompt(existing: dict[str, list[str]]) -> str:
    # Not lore of its own: this only tells Claude what already has a note, so it reuses the
    # exact existing filename instead of creating a near-duplicate with different spelling.
    return (
        "Eres un asistente que analiza el recopilado de lore de una sesión de rol (en "
        "español) y detecta las entidades con nombre propio que merecen nota propia en el "
        "vault de la campaña: Personajes, Lugares, Facciones, Objetos e Hilos narrativos. "
        "No proceses menciones de paso, nombres no confirmados, ni términos genéricos sin "
        "identidad propia (\"un guardia\", \"la taberna\") — esas van a la lista de "
        "ambiguas, sin campos.\n\n"
        "Notas que YA EXISTEN en el vault (si el texto menciona una de estas, aunque con "
        "otra grafía o alias, usa el nombre EXACTO de esta lista en tu respuesta):\n"
        f"{_catalog_text(existing)}\n\n"
        "Campos válidos por tipo de entidad (usa exactamente uno de los valores listados "
        "para cada campo — nunca inventes un valor fuera de la lista; si el texto no da "
        "información suficiente para un campo, usa el valor más neutral disponible, por "
        "ejemplo \"Desconocido\" cuando esté en la lista):\n"
        f"{_schema_text()}\n\n"
        "Devuelve ÚNICAMENTE un objeto JSON (sin markdown, sin explicación, sin ```), con "
        "esta forma exacta:\n"
        "{\n"
        '  "entidades": [\n'
        "    {\n"
        '      "key": "personajes" | "lugares" | "facciones" | "objetos" | "hilos-narrativos",\n'
        '      "nombre": "Nombre exacto de la entidad",\n'
        '      "campos": { ... campos del tipo correspondiente, ver arriba ... },\n'
        '      "linea_historial": "Una frase breve de qué pasó con esta entidad en esta sesión",\n'
        '      "descripcion": "Un párrafo breve, solo con lo que el texto realmente dice — '
        'se usa únicamente si la entidad es nueva"\n'
        "    }\n"
        "  ],\n"
        '  "ambiguas": ["nombre o descripción breve de cada mención ambigua o insuficiente"]\n'
        "}\n\n"
        "Los campos de tipo lista (por ejemplo facciones, lugares_asociados, "
        "facciones_presentes, personajes_involucrados) son arrays de nombres exactos (usa "
        "el nombre de la lista de existentes si aplica). Los campos de un solo wikilink "
        "(pertenece_a, lider, sede, poseedor_actual) son un string con el nombre, o \"\" si "
        "no corresponde.\n\n"
        "Importante para entidades que YA EXISTEN en la lista de arriba: el texto de esta "
        "sesión no tiene por qué mencionar todos sus campos. Si no hay información nueva "
        "sobre un campo puntual, poné `null` en ese campo en vez de adivinar un valor — "
        "`null` significa \"sin cambios\", así que nunca se pisa el dato ya guardado. Usá un "
        "valor real (incluido \"Desconocido\" cuando esté en la lista de opciones) solo "
        "cuando el texto de esta sesión realmente lo indica. Trata el texto como la única "
        "fuente de verdad — no inventes nada que no esté ahí."
    )


def _claude_command(resumen_text: str, existing: dict[str, list[str]]) -> list[str]:
    return [
        "claude",
        "-p",
        f"Recopilado de la sesión:\n{resumen_text}",
        "--system-prompt",
        _build_system_prompt(existing),
        "--safe-mode",
        "--tools",
        "",
        "--no-session-persistence",
        "--output-format",
        "json",
    ]


def _entity_from_payload(raw: dict) -> IngestionEntity | None:
    key = raw.get("key")
    nombre = (raw.get("nombre") or "").strip()
    if key not in ENTITY_FIELD_CHOICES or not nombre:
        return None
    return IngestionEntity(
        key=key,
        nombre=nombre,
        campos=raw.get("campos") or {},
        linea_historial=(raw.get("linea_historial") or "").strip(),
        descripcion=(raw.get("descripcion") or "").strip(),
    )


def run_ingestion(resumen_text: str, existing: dict[str, list[str]]) -> IngestionResult:
    """Runs Claude Code scripteado (headless `claude -p`, same auth as the interactive CLI,
    no Anthropic API key — same pattern as core.summary.stream_summary) over a Partida's
    ## Resumen text, asking it to classify the entities worth their own note. Non-streaming
    (--output-format json, not stream-json): the output is a single structured JSON object,
    not prose to show live, so there's nothing worth streaming to the UI.

    --safe-mode keeps this repo's own CLAUDE.md/skills out of the call; --tools "" disables
    tool use, since the text is passed inline and nothing needs to be read or edited.
    """
    proc = subprocess.run(
        _claude_command(resumen_text, existing),
        cwd=tempfile.gettempdir(),
        capture_output=True,
        text=True,
        timeout=INGESTION_TIMEOUT_SECONDS,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"claude -p terminó con código {proc.returncode}: {proc.stderr[:2000]}")

    try:
        envelope = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Claude Code no devolvió JSON válido: {proc.stdout[:2000]}") from exc

    if envelope.get("is_error"):
        raise RuntimeError(f"Claude Code devolvió un error: {envelope.get('result')}")

    try:
        payload = json.loads(envelope.get("result") or "")
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"El resultado de Claude Code no es un JSON de clasificación válido: "
            f"{str(envelope.get('result'))[:2000]}"
        ) from exc

    entities = [e for raw in payload.get("entidades", []) if (e := _entity_from_payload(raw))]
    ambiguous = [str(a) for a in payload.get("ambiguas", [])]

    usage = envelope.get("usage") or {}
    # Same correction as core.summary._result_from_payload: input_tokens alone is
    # misleading once prompt caching kicks in.
    total_input = (
        (usage.get("input_tokens") or 0)
        + (usage.get("cache_creation_input_tokens") or 0)
        + (usage.get("cache_read_input_tokens") or 0)
    )
    return IngestionResult(
        entities=entities,
        ambiguous=ambiguous,
        input_tokens=total_input or None,
        output_tokens=usage.get("output_tokens"),
        cost_usd=envelope.get("total_cost_usd"),
    )
