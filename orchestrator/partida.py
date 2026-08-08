import re
from pathlib import Path

# Frontmatter field this scans for is defined by
# docs/diseno-del-sistema/Esquema del vault de campaña.md, "Partidas" section.
_SESSION_NUMBER = re.compile(r'^numero_de_sesion:\s*(\d+)', re.MULTILINE)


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
