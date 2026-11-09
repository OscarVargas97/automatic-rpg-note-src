import re
from pathlib import Path

from core.ingestion import ENTITY_FIELD_CHOICES, IngestionEntity

from .notes import append_to_section

# Structural schema per entity key — folder, which fields are lists of wikilinks vs a single
# wikilink vs a fixed-choice enum (choices themselves live in core.ingestion, the single
# source of truth for the vault's field values, mirroring
# docs/diseno-del-sistema/Esquema del vault de campaña.md). Never add a field or a folder
# here without updating that document first (CLAUDE.md sección 4).
ENTITY_TYPES = {
    "personajes": {
        "carpeta": "personajes",
        "list_fields": ["facciones", "lugares_asociados"],
        "wikilink_scalar_fields": [],
        "descripcion_heading": "Descripción",
        "historial_heading": "Historial en partidas",
    },
    "lugares": {
        "carpeta": "lugares",
        "list_fields": ["facciones_presentes"],
        "wikilink_scalar_fields": ["pertenece_a"],
        "descripcion_heading": "Descripción",
        "historial_heading": "Eventos ocurridos aquí",
    },
    "facciones": {
        "carpeta": "facciones",
        "list_fields": [],
        "wikilink_scalar_fields": ["lider", "sede"],
        "descripcion_heading": "Descripción",
        "historial_heading": "Historial en partidas",
        "extra_headings": ["Objetivos conocidos"],
    },
    "objetos": {
        "carpeta": "objetos",
        "list_fields": [],
        "wikilink_scalar_fields": ["poseedor_actual"],
        "descripcion_heading": "Descripción",
        "historial_heading": "Historial de posesión",
    },
    "hilos-narrativos": {
        "carpeta": "hilos-narrativos",
        "list_fields": ["personajes_involucrados"],
        "wikilink_scalar_fields": [],
        "descripcion_heading": "Qué se sabe",
        "historial_heading": "Historial en partidas",
        "extra_headings": ["Preguntas abiertas"],
    },
}

_WIKILINK = re.compile(r"\[\[([^\]]+)\]\]")
_FRONTMATTER = re.compile(r"^---\n(.*?)\n---\n?(.*)$", re.DOTALL)


def list_existing_entities(vault_path: str) -> dict[str, list[str]]:
    """Note names (filename, no extension) already on disk per entity key — the catalog
    Claude uses to reuse an existing name instead of creating a near-duplicate."""
    base = Path(vault_path) / "campaña"
    catalog = {}
    for key, schema in ENTITY_TYPES.items():
        folder = base / schema["carpeta"]
        catalog[key] = sorted(p.stem for p in folder.glob("*.md")) if folder.is_dir() else []
    return catalog


def _coerce_enum(key: str, field_name: str, value) -> str | None:
    """None means "sin cambios" (see core.ingestion's null convention) — passes through.
    A value outside the documented choices falls back to the first choice rather than
    writing something Esquema del vault de campaña.md doesn't recognize."""
    if value is None:
        return None
    choices = ENTITY_FIELD_CHOICES.get(key, {}).get(field_name)
    if not choices:
        return None
    return value if value in choices else choices[0]


def _quote(value: str) -> str:
    return '"' + value.replace('"', "'") + '"'


def _wikilink_or_empty(name) -> str:
    return _quote(f"[[{name}]]") if name else '""'


def _wikilink_list(names) -> str:
    return "[" + ", ".join(_quote(f"[[{n}]]") for n in names) + "]"


def _new_note_text(key: str, action: IngestionEntity, partida_link: str) -> str:
    schema = ENTITY_TYPES[key]
    enum_fields = ENTITY_FIELD_CHOICES.get(key, {})

    lines = ["---", f"nombre: {_quote(action.nombre)}"]
    for field_name in enum_fields:
        value = _coerce_enum(key, field_name, action.campos.get(field_name))
        # A brand-new note with no signal for a field still needs a value on disk — fall
        # back to the schema's own first choice (the most neutral/unknown-leaning option by
        # convention, e.g. "Desconocido" where it exists).
        lines.append(f"{field_name}: {_quote(value or enum_fields[field_name][0])}")
    for field_name in schema["wikilink_scalar_fields"]:
        lines.append(f"{field_name}: {_wikilink_or_empty(action.campos.get(field_name))}")
    for field_name in schema["list_fields"]:
        lines.append(f"{field_name}: {_wikilink_list(action.campos.get(field_name) or [])}")
    if key == "personajes":
        lines.append("etiquetas: []")
    lines.append(f"partida_de_origen: {_quote(partida_link)}")
    lines.append(f"ultima_mencion: {_quote(partida_link)}")
    lines.append("---")

    body_parts = [f"## {schema['descripcion_heading']}", "", action.descripcion or ""]
    for heading in schema.get("extra_headings", []):
        body_parts += ["", f"## {heading}"]
    body_parts += ["", f"## {schema['historial_heading']}", f"- {partida_link}: {action.linea_historial}"]

    return "\n".join(lines) + "\n\n" + "\n".join(body_parts) + "\n"


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    match = _FRONTMATTER.match(text)
    if not match:
        raise ValueError("La nota no tiene un frontmatter reconocible.")
    fm_block, body = match.groups()
    fields: dict[str, str] = {}
    for line in fm_block.splitlines():
        if not line.strip() or ":" not in line:
            continue
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields, body


def _serialize_frontmatter(fields: dict[str, str]) -> str:
    return "---\n" + "\n".join(f"{k}: {v}" for k, v in fields.items()) + "\n---\n"


def _update_note_text(key: str, current_text: str, action: IngestionEntity, partida_link: str) -> str:
    schema = ENTITY_TYPES[key]
    enum_fields = ENTITY_FIELD_CHOICES.get(key, {})
    fields, body = _parse_frontmatter(current_text)

    for field_name in enum_fields:
        value = _coerce_enum(key, field_name, action.campos.get(field_name))
        if value is not None:
            fields[field_name] = _quote(value)

    for field_name in schema["wikilink_scalar_fields"]:
        value = action.campos.get(field_name)
        if value:  # None or "" both mean "no cambia" here — never blank out a known link
            fields[field_name] = _wikilink_or_empty(value)

    for field_name in schema["list_fields"]:
        new_names = action.campos.get(field_name) or []
        existing_names = _WIKILINK.findall(fields.get(field_name, ""))
        merged = existing_names + [n for n in new_names if n not in existing_names]
        fields[field_name] = _wikilink_list(merged)

    fields["ultima_mencion"] = _quote(partida_link)

    if action.linea_historial:
        body = append_to_section(
            body, schema["historial_heading"], f"- {partida_link}: {action.linea_historial}"
        )

    return _serialize_frontmatter(fields) + body


def apply_entity_action(vault_path: str, action: IngestionEntity, partida_link: str) -> tuple[Path, bool]:
    """Creates or updates the note for one detected entity — decided by whether a note with
    that exact name already exists on disk (not by anything Claude claimed), so a
    misjudgment by the model can't accidentally overwrite an unrelated existing note under a
    wrong assumption. Returns (path, created)."""
    schema = ENTITY_TYPES[action.key]
    folder = Path(vault_path) / "campaña" / schema["carpeta"]
    folder.mkdir(parents=True, exist_ok=True)
    note_path = folder / f"{action.nombre}.md"

    if note_path.exists():
        current_text = note_path.read_text(encoding="utf-8")
        note_path.write_text(
            _update_note_text(action.key, current_text, action, partida_link), encoding="utf-8"
        )
        return note_path, False

    note_path.write_text(_new_note_text(action.key, action, partida_link), encoding="utf-8")
    return note_path, True
