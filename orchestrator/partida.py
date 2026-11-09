import re
from pathlib import Path

from .notes import append_to_section

# Frontmatter field this scans for is defined by
# docs/diseno-del-sistema/Esquema del vault de campaña.md, "Partidas" section.
_SESSION_NUMBER = re.compile(r'^numero_de_sesion:\s*(\d+)', re.MULTILINE)

# Order and display label match "## Entidades nuevas"/"## Entidades actualizadas" grouping
# ("agrupado por key") from Esquema del vault de campaña.md.
ENTITY_KEY_LABELS = {
    "personajes": "Personajes",
    "lugares": "Lugares",
    "facciones": "Facciones",
    "objetos": "Objetos",
    "hilos-narrativos": "Hilos narrativos",
}


def next_session_number(partidas_dir: Path) -> int:
    """Max numero_de_sesion already on disk, plus one — same rule as a task's id."""
    numbers = []
    for note in partidas_dir.glob("*.md"):
        match = _SESSION_NUMBER.search(note.read_text(encoding="utf-8"))
        if match:
            numbers.append(int(match.group(1)))
    return max(numbers, default=0) + 1


def write_partida_note(project, job, summary: str) -> Path:
    """Creates the Partida note for a finished job's session summary (Tema #7). Only
    ## Resumen is filled — entity detection/routing (## Entidades nuevas/actualizadas) is
    out of scope until the full ingestion pipeline exists, so those sections stay empty."""
    partidas_dir = Path(project.vault_path) / "campaña" / "partidas"
    partidas_dir.mkdir(parents=True, exist_ok=True)

    number = next_session_number(partidas_dir)
    note_path = partidas_dir / f"Partida {number}.md"
    # Never overwrite a note that's already there — a miscalculated number colliding with
    # an existing file must fail loudly (summary_status = error), not silently destroy a
    # real session's content. This guard exists because exactly that happened once.
    if note_path.exists():
        raise FileExistsError(
            f"{note_path} ya existe — no se sobrescribe. numero_de_sesion calculado "
            f"({number}) colisiona con una nota existente; revisar manualmente."
        )

    frontmatter = "\n".join(
        [
            "---",
            f"numero_de_sesion: {number}",
            f'fecha: "{job.created_at.date().isoformat()}"',
            f'campaña: "{project.name}"',
            "participantes: []",
            f'transcripcion_fuente: "{job.raw_path}"',
            "---",
        ]
    )
    raw_link = f"[[{Path(job.raw_path).stem}]]" if job.raw_path else ""
    body = "\n\n".join(
        [
            "## Resumen",
            summary,
            "## Entidades nuevas",
            "## Entidades actualizadas",
            "## Decisiones y cabos sueltos",
            "## Transcripción cruda",
            raw_link,
        ]
    )
    note_path.write_text(f"{frontmatter}\n\n{body}\n", encoding="utf-8")
    return note_path


def _grouped_wikilinks(entries: list[tuple[str, str]]) -> str:
    """entries: list of (key, nombre). Renders one `### <Key label>` group per key that has
    at least one entry, in the fixed order of ENTITY_KEY_LABELS — empty keys are skipped."""
    groups: dict[str, list[str]] = {}
    for key, nombre in entries:
        groups.setdefault(key, []).append(nombre)

    blocks = []
    for key, label in ENTITY_KEY_LABELS.items():
        if key not in groups:
            continue
        lines = "\n".join(f"- [[{nombre}]]" for nombre in groups[key])
        blocks.append(f"### {label}\n{lines}")
    return "\n\n".join(blocks)


def read_resumen_section(partida_path: Path) -> str:
    """Extracts the "## Resumen" section text of a Partida note — the source of truth Tema
    #9 classifies into entities. Empty string if the note has no such section."""
    text = partida_path.read_text(encoding="utf-8")
    marker = "## Resumen"
    idx = text.find(marker)
    if idx == -1:
        return ""
    start = idx + len(marker)
    next_match = re.search(r"\n## ", text[start:])
    end = start + next_match.start() if next_match else len(text)
    return text[start:end].strip()


def update_partida_entities(
    partida_path: Path,
    created: list[tuple[str, str]],
    updated: list[tuple[str, str]],
) -> None:
    """Fills a Partida's "## Entidades nuevas" and "## Entidades actualizadas" sections with
    wikilinks to what the ingestion pipeline (Tema #9) just created or touched, grouped by
    key. A no-op for a group with nothing to report — the section stays empty, same as
    write_partida_note left it."""
    text = partida_path.read_text(encoding="utf-8")
    if created:
        text = append_to_section(text, "Entidades nuevas", _grouped_wikilinks(created))
    if updated:
        text = append_to_section(text, "Entidades actualizadas", _grouped_wikilinks(updated))
    partida_path.write_text(text, encoding="utf-8")
