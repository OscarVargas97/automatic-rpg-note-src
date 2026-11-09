import time
from datetime import datetime, timezone
from pathlib import Path

from huey.contrib.djhuey import db_task

from core.ingestion import run_ingestion
from core.summary import chunk_transcript, filter_by_speaker, stream_summary
from core.transcription import get_audio_duration, load_model

from .entities import apply_entity_action, list_existing_entities
from .models import TranscriptionJob
from .partida import read_resumen_section, update_partida_entities, write_partida_note

# How often summary_live_preview gets persisted while streaming — a save on every single
# token would hammer SQLite for no visible benefit given the UI polls every 3s anyway.
LIVE_PREVIEW_SAVE_INTERVAL_SECONDS = 1.0


@db_task()
def transcribe_job(job_id: int) -> None:
    """Transcribes a TranscriptionJob's audios and writes the raw into the project's raws/.

    Each audio is transcribed separately (faster-whisper decodes whatever format it is) and
    the resulting segments are merged with a cumulative time offset — raw audio is never
    concatenated, see decision log 2026-08-07 in docs/meta/contexto-para-ia.md.
    """
    job = TranscriptionJob.objects.select_related("project").get(pk=job_id)
    job.status = TranscriptionJob.IN_PROGRESS
    job.progress = 0.0
    job.save(update_fields=["status", "progress", "updated_at"])

    try:
        model, _device = load_model()
        audios = list(job.audios.all())
        total_duration = sum(get_audio_duration(a.file.path) for a in audios)

        # Diarization is opt-in per job (speaker_count set at upload) — importing
        # core.diarization pulls in PyTorch/SpeechBrain, so it stays out of the process for
        # jobs that don't ask for it.
        diarize = label_for = None
        vad_model = embedding_model = None
        if job.speaker_count:
            from core.diarization import diarize, label_for, load_diarization_models

            vad_model, embedding_model = load_diarization_models()

        lines: list[str] = []
        offset = 0.0
        last_saved_pct = -1

        for audio in audios:
            diarization_windows: list[tuple[float, float, str]] = []
            if job.speaker_count:
                diarization_windows = diarize(
                    audio.file.path, job.speaker_count, vad_model, embedding_model
                )

            segments, _info = model.transcribe(audio.file.path)
            lines.append(f"## {audio.file.name}")
            audio_end = offset
            for seg in segments:
                start = offset + seg.start
                end = offset + seg.end
                audio_end = max(audio_end, end)

                prefix = ""
                if diarization_windows:
                    speaker = label_for(diarization_windows, seg.start, seg.end)
                    if speaker:
                        prefix = f"{speaker}: "

                lines.append(f"[{start:.2f} - {end:.2f}] {prefix}{seg.text.strip()}")

                # Segments arrive every few seconds of audio — cheap enough to persist
                # progress on each one, throttled to one write per whole percentage point.
                if total_duration > 0:
                    pct = min(100.0, end / total_duration * 100)
                    if int(pct) != last_saved_pct:
                        last_saved_pct = int(pct)
                        job.progress = pct
                        job.save(update_fields=["progress", "updated_at"])
            offset = audio_end

        raws_dir = Path(job.project.vault_path) / "raws"
        raws_dir.mkdir(parents=True, exist_ok=True)
        filename = f"{datetime.now(timezone.utc):%Y-%m-%d_%H%M%S}_job-{job.pk}.md"
        raw_path = raws_dir / filename
        raw_path.write_text("\n".join(lines), encoding="utf-8")

        job.raw_path = str(raw_path)
        job.status = TranscriptionJob.DONE
        job.progress = 100.0
        job.save(update_fields=["raw_path", "status", "progress", "updated_at"])

        # Extension point: this is where Claude ingestion would hook in (Pipeline de
        # ingesta y enrutamiento.md) once that piece exists — today the pipeline ends at
        # the raw file.
    except Exception as exc:
        job.status = TranscriptionJob.ERROR
        job.error_message = str(exc)
        job.save(update_fields=["status", "error_message", "updated_at"])


@db_task()
def run_generate_summary(job_id: int, master_speaker: str) -> None:
    """Generates a job's session summary (Tema #7). Huey task, same pattern as
    transcribe_job — the app starts Huey's own consumer automatically
    (orchestrator/apps.py), so this doesn't need a separate `make huey` command, while still
    keeping the job in a durable, separate-from-the-request queue (a click shouldn't require
    a manually-started process, but the "generating" state surviving a page reload — or the
    request itself never finishing — is worth the queue). See decision log 2026-08-08 in
    docs/meta/contexto-para-ia.md.

    The (filtered) transcript is split into chunks (core.summary.chunk_transcript) and
    recapped chunk by chunk, each an independent stream_summary() call — a single call over
    a long transcript was skipping minor mentions (guild names, incidental remarks) despite
    instructions not to; smaller spans read more completely, at the cost of each chunk's
    recap not being aware of the others. Streams from core.summary.stream_summary() and
    keeps job.summary_live_preview updated with "Pensando…" (Claude Code doesn't expose the
    actual thinking text, only an estimated token count) and then the recap text as it's
    written, throttled to avoid saving on every single token.
    """
    job = TranscriptionJob.objects.select_related("project").get(pk=job_id)
    try:
        job.append_summary_log(
            f"Filtrando transcripción de {master_speaker or 'todos los hablantes (sin distinguir)'}…"
        )
        raw_text = Path(job.raw_path).read_text(encoding="utf-8")
        transcript = filter_by_speaker(raw_text, master_speaker) if master_speaker else raw_text
        if not transcript.strip():
            raise ValueError("No hay contenido de ese hablante en la transcripción.")

        chunks = chunk_transcript(transcript)
        texts: list[str] = []
        input_tokens_total = 0
        output_tokens_total = 0
        cost_usd_total = 0.0
        any_tokens = any_cost = False

        for i, chunk in enumerate(chunks, start=1):
            part_label = f" (parte {i}/{len(chunks)})" if len(chunks) > 1 else ""
            job.append_summary_log(f"Generando recopilado con Claude Code{part_label}…")

            result = None
            text_so_far = ""
            last_saved = 0.0
            for event in stream_summary(chunk, is_partial=len(chunks) > 1):
                if event.kind == "thinking":
                    preview = f"Pensando… (~{event.thinking_tokens} tokens)"
                elif event.kind == "text_delta":
                    text_so_far += event.text
                    preview = text_so_far
                elif event.kind == "result":
                    result = event.result
                    continue
                else:
                    continue

                job.summary_live_preview = f"[Parte {i}/{len(chunks)}]\n{preview}" if len(chunks) > 1 else preview
                now = time.monotonic()
                if now - last_saved >= LIVE_PREVIEW_SAVE_INTERVAL_SECONDS:
                    job.save(update_fields=["summary_live_preview", "updated_at"])
                    last_saved = now

            if result is None:
                raise RuntimeError(f"Claude Code no devolvió un resultado final (parte {i}/{len(chunks)}).")

            texts.append(result.text)
            if result.input_tokens is not None:
                input_tokens_total += result.input_tokens
                any_tokens = True
            if result.output_tokens is not None:
                output_tokens_total += result.output_tokens
                any_tokens = True
            if result.cost_usd is not None:
                cost_usd_total += result.cost_usd
                any_cost = True

        job.append_summary_log("Guardando en la nota de Partida…")
        partida_path = write_partida_note(job.project, job, "\n\n".join(texts))

        job.master_speaker = master_speaker
        job.partida_path = str(partida_path)
        job.summary_input_tokens = input_tokens_total if any_tokens else None
        job.summary_output_tokens = output_tokens_total if any_tokens else None
        job.summary_cost_usd = cost_usd_total if any_cost else None
        job.summary_status = TranscriptionJob.SUMMARY_DONE
        job.summary_live_preview = ""
        job.append_summary_log(f"Listo — resumen guardado en {partida_path}.")
        job.save(
            update_fields=[
                "master_speaker",
                "partida_path",
                "summary_input_tokens",
                "summary_output_tokens",
                "summary_cost_usd",
                "summary_status",
                "summary_live_preview",
                "updated_at",
            ]
        )
    except Exception as exc:
        job.summary_status = TranscriptionJob.SUMMARY_ERROR
        job.summary_error_message = str(exc)
        job.summary_live_preview = ""
        job.append_summary_log(f"Error: {exc}")
        job.save(
            update_fields=[
                "summary_status",
                "summary_error_message",
                "summary_live_preview",
                "updated_at",
            ]
        )


@db_task()
def process_entities(job_id: int) -> None:
    """Classifies and routes a job's already-generated Partida summary into the campaign
    vault's entity notes (Tema #9) — the resto of Pipeline de ingesta y enrutamiento.md that
    Tema #7 explicitly left unimplemented. Huey task, same pattern as run_generate_summary:
    a single (non-streaming) call to core.ingestion.run_ingestion classifies the whole
    "## Resumen" text at once — the resumen is already the curated, complete lore recap
    (Tema #7), so there's no evidence yet that it needs chunking the way the raw transcript
    did.

    For each detected entity, orchestrator.entities.apply_entity_action decides new-vs-
    existing by checking the filesystem directly (not by trusting Claude's own judgment),
    then writes the note. Finishes by filling the Partida's "## Entidades nuevas"/
    "## Entidades actualizadas" sections — the last piece Esquema del vault de campaña.md
    describes and no code wrote until now.
    """
    job = TranscriptionJob.objects.select_related("project").get(pk=job_id)
    try:
        job.append_entities_log("Leyendo el resumen de la Partida…")
        partida_path = Path(job.partida_path)
        resumen = read_resumen_section(partida_path)
        if not resumen:
            raise ValueError("La Partida no tiene contenido en '## Resumen' para procesar.")

        job.append_entities_log("Clasificando entidades con Claude Code…")
        existing = list_existing_entities(job.project.vault_path)
        result = run_ingestion(resumen, existing)

        partida_link = f"[[{partida_path.stem}]]"
        created: list[tuple[str, str]] = []
        updated: list[tuple[str, str]] = []
        for action in result.entities:
            _, was_created = apply_entity_action(job.project.vault_path, action, partida_link)
            (created if was_created else updated).append((action.key, action.nombre))

        if result.ambiguous:
            job.append_entities_log(
                "Menciones ambiguas, sin nota: " + "; ".join(result.ambiguous)
            )

        job.append_entities_log("Actualizando la Partida con las entidades detectadas…")
        update_partida_entities(partida_path, created, updated)

        job.entities_status = TranscriptionJob.ENTITIES_DONE
        job.append_entities_log(
            f"Listo — {len(created)} nota(s) nueva(s), {len(updated)} actualizada(s), "
            f"{len(result.ambiguous)} mención(es) ambigua(s)."
        )
        job.save(update_fields=["entities_status", "updated_at"])
    except Exception as exc:
        job.entities_status = TranscriptionJob.ENTITIES_ERROR
        job.entities_error_message = str(exc)
        job.append_entities_log(f"Error: {exc}")
        job.save(
            update_fields=["entities_status", "entities_error_message", "updated_at"]
        )
