import json
import re
import subprocess
import tempfile
import threading
from dataclasses import dataclass

SPEAKER_LINE = re.compile(r"^\[[^\]]*\]\s+(SPEAKER_\d+):\s*(.*)$")

# Not a TL;DR: el máster es la única fuente de verdad y el objetivo es preservar nombres,
# lugares y hechos para que un paso posterior los separe en entidades — comprimir a un
# resumen breve perdería justo lo que hace falta conservar (ver TSK-7, corrección sobre la
# primera versión de este prompt, que sí resumía). Reforzado tras ver que se salteaba
# menciones menores (gremios, charla durante un viaje) pese a la instrucción original.
SUMMARY_SYSTEM_PROMPT = (
    "Eres un asistente que limpia la transcripción de una sesión de rol para dejar un "
    "recopilado de lore, en español. Esto NO es un resumen breve tipo \"para ponerse al "
    "día\": es una recopilación completa y detallada de todo lo que construye el mundo de "
    "la campaña, que después se va a procesar para separar en personajes, lugares, "
    "facciones, objetos e hilos narrativos. No comprimas ni omitas nombres propios, "
    "lugares, facciones, gremios, objetos, eventos ni decisiones — incluidas menciones "
    "breves o de paso (un gremio nombrado al pasar, un comentario hecho durante un viaje, "
    "un detalle que no parezca central en el momento): cuantos más detalles concretos "
    "conserves, mejor, aunque el texto termine siendo largo. Recorré la transcripción en "
    "orden cronológico sin saltarte tramos. Sí podés limpiar: muletillas, charla de mesa "
    "que no es parte de la ficción (reglas, tiradas de dados, bromas fuera de personaje) y "
    "repeticiones — eso no aporta al lore. Devuelve solo el texto recopilado, en prosa "
    "corrida, sin encabezados ni viñetas ni comentarios sobre tu propio proceso. Trata el "
    "texto que se te entrega como la única fuente de verdad — no inventes nada que no esté "
    "ahí."
)

SUMMARY_TIMEOUT_SECONDS = 180

# A single call over a long transcript tends to compress/omit minor mentions (guild names,
# incidental remarks during travel) despite explicit instructions not to — not a
# context-window or output-length limit (verified empirically: a real ~35,000-char
# transcript is nowhere near either), just the model weighing more material in one shot.
# 8000 is a starting point, not a measured optimum — small enough that a chunk reads like a
# short scene, not a whole session, without being so small that per-call overhead
# (thinking, system-prompt cost) dominates.
CHUNK_MAX_CHARS = 8000

PARTIAL_CHUNK_NOTE = (
    " Importante: este texto es solo un fragmento de una sesión más larga, no la sesión "
    "completa — no agregues conclusiones, cierres ni frases de resumen general al final; "
    "simplemente recopilá lo que aparece en este fragmento, tal cual, como si la sesión "
    "fuera a continuar después."
)


@dataclass
class SummaryResult:
    text: str
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None


@dataclass
class SummaryEvent:
    """One step of a streamed Claude Code call — see stream_summary()."""

    kind: str  # "thinking" | "text_delta" | "result"
    text: str = ""
    thinking_tokens: int | None = None
    result: SummaryResult | None = None


def available_speakers(raw_text: str) -> list[str]:
    """Distinct speaker labels found in a raw transcription, sorted. Empty if the raw has
    no diarization labels."""
    labels = {
        match.group(1) for line in raw_text.splitlines() if (match := SPEAKER_LINE.match(line))
    }
    return sorted(labels)


def filter_by_speaker(raw_text: str, speaker: str) -> str:
    """Text of only the lines said by `speaker`, stripped of timestamp/label — one line per
    utterance, in the order they appear in the raw."""
    lines = []
    for line in raw_text.splitlines():
        match = SPEAKER_LINE.match(line)
        if match and match.group(1) == speaker:
            lines.append(match.group(2))
    return "\n".join(lines)


def chunk_transcript(text: str, max_chars: int = CHUNK_MAX_CHARS) -> list[str]:
    """Splits a (filtered) transcript into chunks of at most max_chars, breaking only on
    line boundaries — never mid-utterance. A single chunk (the whole text) if it already
    fits. Each chunk gets recapped independently (see stream_summary's is_partial), trading
    cross-chunk narrative continuity for completeness — accepted for this feature, where
    capturing every name/place matters more than one seamless narrative (TSK-7 ronda 5)."""
    lines = text.splitlines()
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in lines:
        line_len = len(line) + 1  # +1 for the newline that'll join it back
        if current and current_len + line_len > max_chars:
            chunks.append("\n".join(current))
            current = []
            current_len = 0
        current.append(line)
        current_len += line_len
    if current:
        chunks.append("\n".join(current))
    return chunks or [text]


def _claude_command(transcript_text: str, is_partial: bool) -> list[str]:
    system_prompt = SUMMARY_SYSTEM_PROMPT + (PARTIAL_CHUNK_NOTE if is_partial else "")
    return [
        "claude",
        "-p",
        f"Transcripción:\n{transcript_text}",
        "--system-prompt",
        system_prompt,
        "--safe-mode",
        "--tools",
        "",
        "--no-session-persistence",
        "--output-format",
        "stream-json",
        "--include-partial-messages",
        "--verbose",
    ]


def _result_from_payload(payload: dict) -> SummaryResult:
    usage = payload.get("usage") or {}
    # usage.input_tokens is misleadingly small once prompt caching kicks in — the actual
    # prompt tokens land in cache_creation_input_tokens (first call) or
    # cache_read_input_tokens (a cache hit). Verified empirically against a real call
    # (TSK-7 ronda 4): a ~6000-char prompt reported input_tokens=2,
    # cache_creation_input_tokens=2551.
    total_input = (
        (usage.get("input_tokens") or 0)
        + (usage.get("cache_creation_input_tokens") or 0)
        + (usage.get("cache_read_input_tokens") or 0)
    )
    return SummaryResult(
        text=(payload.get("result") or "").strip(),
        input_tokens=total_input or None,
        output_tokens=usage.get("output_tokens"),
        cost_usd=payload.get("total_cost_usd"),
    )


def stream_summary(transcript_text: str, is_partial: bool = False):
    """Runs Claude Code scripteado (headless `claude -p`, same auth as the interactive CLI,
    no Anthropic API key) and yields SummaryEvent as it streams its response — a "thinking"
    event per extended-thinking progress tick (no readable thinking text is exposed by
    Claude Code, only an estimated token count), a "text_delta" event per chunk of the
    actual recap being written, and exactly one final "result" event.

    is_partial=True adds a note that transcript_text is only one chunk of a longer session
    (see chunk_transcript) — without it, the model doesn't know it's mid-session and may add
    a closing/wrap-up line that doesn't belong in the middle of a recap.

    --safe-mode keeps this repo's own CLAUDE.md/skills out of the call; --tools "" disables
    tool use entirely, since the transcript is passed inline and nothing needs to be read or
    edited.
    """
    proc = subprocess.Popen(
        _claude_command(transcript_text, is_partial),
        cwd=tempfile.gettempdir(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    watchdog = threading.Timer(SUMMARY_TIMEOUT_SECONDS, proc.kill)
    watchdog.start()
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue

            event_type = payload.get("type")
            if event_type == "system" and payload.get("subtype") == "thinking_tokens":
                yield SummaryEvent(kind="thinking", thinking_tokens=payload.get("estimated_tokens"))
            elif event_type == "stream_event":
                delta = payload.get("event", {}).get("delta", {})
                if delta.get("type") == "text_delta":
                    yield SummaryEvent(kind="text_delta", text=delta.get("text", ""))
            elif event_type == "result":
                if payload.get("is_error"):
                    raise RuntimeError(f"Claude Code devolvió un error: {payload.get('result')}")
                yield SummaryEvent(kind="result", result=_result_from_payload(payload))
    finally:
        watchdog.cancel()
        proc.stdout.close()
        returncode = proc.wait(timeout=10)
        stderr = proc.stderr.read()
        proc.stderr.close()
        if returncode != 0:
            raise RuntimeError(f"claude -p terminó con código {returncode}: {stderr[:2000]}")
