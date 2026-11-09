from pathlib import Path

from django.conf import settings
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.text import slugify

from .models import (
    CampaignProject,
    TranscriptionJob,
    UploadedAudio,
    normalize_windows_path,
    vault_exists,
)
from .tasks import process_entities, run_generate_summary, transcribe_job


def _default_vault_base() -> Path:
    """Where campaign vaults live by default (settings.DEFAULT_VAULT_BASE_DIR) — falls back
    to the server's home directory if that folder isn't there (e.g. a different machine)."""
    base = Path(normalize_windows_path(settings.DEFAULT_VAULT_BASE_DIR))
    return base if base.is_dir() else Path.home()


def project_list(request):
    projects = CampaignProject.objects.all()
    return render(
        request,
        "orchestrator/projects.html",
        {"projects": projects, "default_vault_base": str(_default_vault_base())},
    )


def browse_folders(request):
    """In-app folder browser for picking vault_path — server and browser are the same
    machine (single local user), but a web page can never read a real OS filesystem path
    from a native file picker, so this walks the server's filesystem instead."""
    raw_path = normalize_windows_path(request.GET.get("path", "").strip())
    current = Path(raw_path) if raw_path else _default_vault_base()
    if not current.is_dir():
        current = Path.home()

    try:
        subfolders = sorted(
            (p for p in current.iterdir() if p.is_dir() and not p.name.startswith(".")),
            key=lambda p: p.name.lower(),
        )
    except PermissionError:
        subfolders = []

    parent = current.parent if current != current.parent else None

    return render(
        request,
        "orchestrator/_folder_browser.html",
        {
            "current_path": str(current),
            "parent_path": str(parent) if parent else "",
            "subfolders": [{"name": p.name, "path": str(p)} for p in subfolders],
        },
    )


def project_create(request):
    if request.method != "POST":
        return HttpResponseBadRequest("Método no permitido")

    name = request.POST.get("name", "").strip()
    base_path = normalize_windows_path(request.POST.get("vault_path", "").strip())
    mode = request.POST.get("mode", "new")

    error = None
    if not name or not base_path:
        error = "Nombre y ruta son obligatorios."
    elif not Path(base_path).is_absolute():
        # A relative path resolves against the server process's cwd (the repo root when
        # running via `make run`), silently creating vault folders inside this repo.
        error = "La ruta debe ser absoluta (usa 'Elegir carpeta…' para evitar errores)."

    vault_path = base_path
    if not error and mode == "new":
        # "new" mode: the path picked is the parent folder — the project's own folder is
        # named after it, so the vault lives at <base_path>/<slug(name)>.
        slug = slugify(name)
        if not slug:
            error = "El nombre debe incluir alguna letra o número para poder nombrar la carpeta."
        else:
            vault_path = str(Path(base_path) / slug)

    if not error and CampaignProject.objects.filter(vault_path=vault_path).exists():
        error = "Ya hay un proyecto cargado en esa carpeta."
    elif not error and mode == "existing" and not vault_exists(vault_path):
        error = (
            "Esa ruta no tiene la estructura de un vault (raws/ y campaña/) todavía — "
            "si es la primera vez, usa 'Crear proyecto nuevo'."
        )

    if error:
        projects = CampaignProject.objects.all()
        return render(
            request,
            "orchestrator/projects.html",
            {
                "projects": projects,
                "error": error,
                "default_vault_base": str(_default_vault_base()),
            },
        )

    # CampaignProject.save() ensures raws/ and campaña/{...}/ under vault_path (idempotent):
    # in "existing" mode it touches nothing because they're already there; in "new" mode it
    # creates them.
    CampaignProject.objects.create(name=name, vault_path=vault_path)
    return redirect("orchestrator:project_list")


def project_edit(request, project_id):
    project = get_object_or_404(CampaignProject, pk=project_id)
    if request.method != "POST":
        return HttpResponseBadRequest("Método no permitido")

    name = request.POST.get("name", "").strip()
    vault_path = normalize_windows_path(request.POST.get("vault_path", "").strip())

    error = None
    if not name or not vault_path:
        error = "Nombre y ruta del vault son obligatorios."
    elif not Path(vault_path).is_absolute():
        error = "La ruta debe ser absoluta (usa 'Elegir carpeta…' para evitar errores)."
    elif (
        CampaignProject.objects.exclude(pk=project.pk)
        .filter(vault_path=vault_path)
        .exists()
    ):
        error = "Ya hay otro proyecto cargado con esa ruta de vault."

    if error:
        jobs = project.jobs.all()
        return render(
            request,
            "orchestrator/project_detail.html",
            {"project": project, "jobs": jobs, "edit_error": error, "editing": True},
        )

    # CampaignProject.save() ensures raws/ and campaña/{...}/ under the (possibly new)
    # vault_path — idempotent, never touches files that already exist.
    project.name = name
    project.vault_path = vault_path
    project.save()
    return redirect("orchestrator:project_detail", project_id=project.pk)


def project_delete(request, project_id):
    """Deletes the CampaignProject row (and its jobs/audios rows via cascade) only —
    never touches the vault on disk nor uploaded audio files."""
    project = get_object_or_404(CampaignProject, pk=project_id)
    if request.method not in ("POST", "DELETE"):
        return HttpResponseBadRequest("Método no permitido")

    project.delete()

    if request.headers.get("HX-Request"):
        return HttpResponse("")
    return redirect("orchestrator:project_list")


def project_detail(request, project_id):
    project = get_object_or_404(CampaignProject, pk=project_id)
    jobs = project.jobs.all()
    return render(
        request, "orchestrator/project_detail.html", {"project": project, "jobs": jobs}
    )


def job_create(request, project_id):
    project = get_object_or_404(CampaignProject, pk=project_id)
    if request.method != "POST":
        return HttpResponseBadRequest("Método no permitido")

    files = request.FILES.getlist("audios")
    if not files:
        return HttpResponseBadRequest("Hace falta subir al menos un audio.")

    speaker_count_raw = request.POST.get("speaker_count", "").strip()
    speaker_count = None
    if speaker_count_raw:
        if not speaker_count_raw.isdigit() or int(speaker_count_raw) < 2:
            return HttpResponseBadRequest(
                "El número de hablantes debe ser al menos 2 (dejalo vacío si no querés "
                "diarización)."
            )
        speaker_count = int(speaker_count_raw)

    job = TranscriptionJob.objects.create(project=project, speaker_count=speaker_count)
    for order, file in enumerate(files):
        UploadedAudio.objects.create(job=job, file=file, order=order)

    transcribe_job(job.pk)

    return render(request, "orchestrator/_job_row.html", {"job": job})


def job_status(request, job_id):
    job = get_object_or_404(TranscriptionJob, pk=job_id)
    return render(request, "orchestrator/_job_row.html", {"job": job})


def job_generate_summary(request, job_id):
    """Kicks off the background generation of a finished job's session summary, filtered to
    the speaker picked as the máster (source of truth per TSK-7). The actual work — and its
    log — happens in run_generate_summary, a Huey task like transcribe_job: the app starts
    Huey's own consumer automatically (orchestrator/apps.py), so this doesn't need a
    separate `make huey` command, while keeping the durable queue — the "generating" state
    survives a page reload, or the request never finishing. Once partida_path is set, this
    can't be run again for the same job — use job_discard_summary first."""
    job = get_object_or_404(TranscriptionJob, pk=job_id)
    if request.method != "POST":
        return HttpResponseBadRequest("Método no permitido")
    if job.status != TranscriptionJob.DONE:
        return HttpResponseBadRequest("El trabajo todavía no terminó de transcribirse.")
    if job.partida_path:
        return HttpResponseBadRequest("Este trabajo ya tiene un resumen generado.")
    if job.summary_status == TranscriptionJob.SUMMARY_IN_PROGRESS:
        return HttpResponseBadRequest("Ya se está generando el resumen de este trabajo.")

    master_speaker = request.POST.get("master_speaker", "").strip()
    job.summary_status = TranscriptionJob.SUMMARY_IN_PROGRESS
    job.summary_log = ""
    job.summary_live_preview = ""
    job.summary_error_message = ""
    job.save(
        update_fields=[
            "summary_status",
            "summary_log",
            "summary_live_preview",
            "summary_error_message",
            "updated_at",
        ]
    )

    run_generate_summary(job.pk, master_speaker)

    return render(request, "orchestrator/_job_row.html", {"job": job})


def job_retry(request, job_id):
    """Re-queues a failed transcription job from scratch (Tema #8), reusing the audios
    already uploaded — no need to re-upload or touch the database by hand. Only allowed
    while the job is in error state; a job stuck in_progress without advancing needs
    job_mark_failed first to get there."""
    job = get_object_or_404(TranscriptionJob, pk=job_id)
    if request.method != "POST":
        return HttpResponseBadRequest("Método no permitido")
    if job.status != TranscriptionJob.ERROR:
        return HttpResponseBadRequest("Solo se puede reintentar un trabajo en estado Error.")

    job.retry()
    transcribe_job(job.pk)

    return render(request, "orchestrator/_job_row.html", {"job": job})


def job_mark_failed(request, job_id):
    """Manually marks a stuck in_progress job as failed (Tema #8), so the retry button
    (job_retry) appears — the only way to distinguish "colgado" from "simplemente lento" is
    the user's own judgment; see the decision log for why there's no automatic threshold."""
    job = get_object_or_404(TranscriptionJob, pk=job_id)
    if request.method != "POST":
        return HttpResponseBadRequest("Método no permitido")
    if job.status != TranscriptionJob.IN_PROGRESS:
        return HttpResponseBadRequest("Solo se puede marcar como fallido un trabajo en curso.")

    job.mark_as_failed("Marcado como fallido manualmente desde la interfaz.")

    return render(request, "orchestrator/_job_row.html", {"job": job})


def job_discard_summary(request, job_id):
    """Forgets a job's generated (or errored) summary so it can be generated again — Tema
    #7. Not allowed mid-generation: there's a Huey task running for this job, and nothing
    here stops it. Never touches the Partida note file itself (see
    TranscriptionJob.discard_summary)."""
    job = get_object_or_404(TranscriptionJob, pk=job_id)
    if request.method != "POST":
        return HttpResponseBadRequest("Método no permitido")
    if job.summary_status == TranscriptionJob.SUMMARY_IN_PROGRESS:
        return HttpResponseBadRequest("No se puede descartar mientras se está generando.")
    if job.entities_status == TranscriptionJob.ENTITIES_IN_PROGRESS:
        return HttpResponseBadRequest("No se puede descartar mientras se procesan sus entidades.")

    job.discard_summary()

    return render(request, "orchestrator/_job_row.html", {"job": job})


def job_process_entities(request, job_id):
    """Kicks off Tema #9's entity classification/routing over a job's already-generated
    Partida summary — same Huey-task pattern as job_generate_summary (a click enqueues
    process_entities instead of running it in the request). Once entities_status leaves
    "not_started"/"error" this can't be triggered again for the same job: reprocessing would
    duplicate historial lines and re-merge the same list fields, since nothing here is aware
    of what an earlier run already wrote for this same job."""
    job = get_object_or_404(TranscriptionJob, pk=job_id)
    if request.method != "POST":
        return HttpResponseBadRequest("Método no permitido")
    if not job.partida_path:
        return HttpResponseBadRequest(
            "Este trabajo todavía no tiene un resumen de partida generado."
        )
    if job.entities_status in (
        TranscriptionJob.ENTITIES_IN_PROGRESS,
        TranscriptionJob.ENTITIES_DONE,
    ):
        return HttpResponseBadRequest(
            "Las entidades de este trabajo ya se están procesando o ya se procesaron."
        )

    job.entities_status = TranscriptionJob.ENTITIES_IN_PROGRESS
    job.entities_log = ""
    job.entities_error_message = ""
    job.save(
        update_fields=["entities_status", "entities_log", "entities_error_message", "updated_at"]
    )

    process_entities(job.pk)

    return render(request, "orchestrator/_job_row.html", {"job": job})
