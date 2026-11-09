import re


def append_to_section(body: str, heading: str, line: str) -> str:
    """Appends one line at the end of a `## <heading>` section of a note's markdown body,
    leaving everything else — including any other section, human-written or not — untouched.
    If the heading isn't there yet (shouldn't happen for a note this code wrote itself), adds
    it at the end rather than silently dropping the line.

    Used both for entity notes' "## Historial en partidas" (or equivalent) and for a
    Partida's "## Entidades nuevas"/"## Entidades actualizadas".
    """
    marker = f"## {heading}"
    idx = body.find(marker)
    if idx == -1:
        return body.rstrip("\n") + f"\n\n{marker}\n{line}\n"

    next_match = re.search(r"\n## ", body[idx + len(marker):])
    if next_match:
        section_end = idx + len(marker) + next_match.start()
        section, rest = body[idx:section_end], body[section_end:]
    else:
        section, rest = body[idx:], ""

    return body[:idx] + section.rstrip("\n") + f"\n{line}\n" + rest
