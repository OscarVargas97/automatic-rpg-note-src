import re
from pathlib import Path

from django.db import models
from django.utils import timezone

# Literal folder names of the campaign vault schema — defined by
# docs/diseno-del-sistema/Esquema del vault de campaña.md, not free to translate: this is
# what the user actually sees in their Obsidian vault.
CAMPAIGN_FOLDERS = [
    "personajes",
    "lugares",
    "facciones",
    "objetos",
    "hilos-narrativos",
    "partidas",
]

_WINDOWS_DRIVE_PATH = re.compile(r"^([A-Za-z]):[\\/]")


def normalize_windows_path(path: str) -> str:
    """Translates a pasted Windows-style path (C:\\Users\\... or C:/Users/...) to its WSL
    mount equivalent (/mnt/c/Users/...). Server runs under WSL, where Windows drives are
    reachable but only under /mnt/<drive letter>, not their native C:\\ form. Paths that
    aren't Windows-style are returned unchanged."""
    match = _WINDOWS_DRIVE_PATH.match(path)
    if not match:
        return path
    drive = match.group(1).lower()
    rest = path[match.end():].replace("\\", "/")
    return f"/mnt/{drive}/{rest}"


def vault_exists(vault_path: str) -> bool:
    """True if vault_path already has the minimum campaign vault structure."""
    base = Path(vault_path)
    return (base / "raws").is_dir() and (base / "campaña").is_dir()


def ensure_vault_structure(vault_path: str) -> None:
    """Creates raws/ and campaña/{...}/ under vault_path if missing. Never touches existing files."""
    base = Path(vault_path)
    base.mkdir(parents=True, exist_ok=True)
    (base / "raws").mkdir(exist_ok=True)
    for folder in CAMPAIGN_FOLDERS:
        (base / "campaña" / folder).mkdir(parents=True, exist_ok=True)


class CampaignProject(models.Model):
    """A campaign/vault destination — not to be confused with the Django project itself."""

    name = models.CharField(max_length=200)
    vault_path = models.CharField(
        max_length=1000,
        help_text="Filesystem path to this campaign's Obsidian vault.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.name

    def save(self, *args, **kwargs):
        # A relative vault_path would resolve against the server process's cwd instead of
        # a real vault location — reject it before ensure_vault_structure() can act on it.
        if not Path(self.vault_path).is_absolute():
            raise ValueError(f"vault_path debe ser una ruta absoluta: {self.vault_path!r}")
        super().save(*args, **kwargs)
        ensure_vault_structure(self.vault_path)


class TranscriptionJob(models.Model):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    ERROR = "error"
    STATUS_CHOICES = [
        (PENDING, "Pendiente"),
        (IN_PROGRESS, "En curso"),
        (DONE, "Listo"),
        (ERROR, "Error"),
    ]

    project = models.ForeignKey(
        CampaignProject, on_delete=models.CASCADE, related_name="jobs"
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=PENDING)
    progress = models.FloatField(
        default=0.0, help_text="Percent (0-100) of total audio duration transcribed so far."
    )
    speaker_count = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Number of distinct speakers to diarize into. Empty means no diarization.",
    )
    raw_path = models.CharField(max_length=1000, blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    master_speaker = models.CharField(
        max_length=50,
        blank=True,
        default="",
        help_text="Speaker label picked as the game master for the session summary. "
        "Empty means the summary was generated without distinguishing speakers.",
    )
    partida_path = models.CharField(
        max_length=1000,
        blank=True,
        default="",
        help_text="Filesystem path of the Partida note this job's summary was written to, "
        "if the summary has been generated.",
    )
    summary_input_tokens = models.PositiveIntegerField(null=True, blank=True)
    summary_output_tokens = models.PositiveIntegerField(null=True, blank=True)
    summary_cost_usd = models.FloatField(
        null=True,
        blank=True,
        help_text="Estimated equivalent cost reported by Claude Code for this job's "
        "summary call — not a real reading of subscription quota, just for reference.",
    )
    SUMMARY_NOT_STARTED = "not_started"
    SUMMARY_IN_PROGRESS = "in_progress"
    SUMMARY_DONE = "done"
    SUMMARY_ERROR = "error"
    SUMMARY_STATUS_CHOICES = [
        (SUMMARY_NOT_STARTED, "Sin generar"),
        (SUMMARY_IN_PROGRESS, "Generando"),
        (SUMMARY_DONE, "Listo"),
        (SUMMARY_ERROR, "Error"),
    ]
    summary_status = models.CharField(
        max_length=20, choices=SUMMARY_STATUS_CHOICES, default=SUMMARY_NOT_STARTED
    )
    summary_log = models.TextField(
        blank=True,
        default="",
        help_text="Phase-by-phase progress log for the background summary generation "
        "(Tema #7, ronda 3).",
    )
    summary_live_preview = models.TextField(
        blank=True,
        default="",
        help_text="Tema #7 ronda 4: overwritten (not appended) as the summary streams in — "
        "either a 'Pensando…' status or the recap text being written so far. Cleared once "
        "summary_status leaves 'in_progress'.",
    )
    summary_error_message = models.TextField(blank=True, default="")
    ENTITIES_NOT_STARTED = "not_started"
    ENTITIES_IN_PROGRESS = "in_progress"
    ENTITIES_DONE = "done"
    ENTITIES_ERROR = "error"
    ENTITIES_STATUS_CHOICES = [
        (ENTITIES_NOT_STARTED, "Sin procesar"),
        (ENTITIES_IN_PROGRESS, "Procesando"),
        (ENTITIES_DONE, "Listo"),
        (ENTITIES_ERROR, "Error"),
    ]
    entities_status = models.CharField(
        max_length=20, choices=ENTITIES_STATUS_CHOICES, default=ENTITIES_NOT_STARTED
    )
    entities_log = models.TextField(
        blank=True,
        default="",
        help_text="Phase-by-phase progress log for the background entity ingestion "
        "(Tema #9) — same shape as summary_log.",
    )
    entities_error_message = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Job #{self.pk} — {self.project.name} ({self.status})"

    def detect_speakers(self) -> list[str]:
        """Speaker labels found in this job's raw, for the "who is the máster" picker.
        Empty if there's no raw yet or the job wasn't diarized."""
        if not self.raw_path:
            return []
        from core.summary import available_speakers

        try:
            raw_text = Path(self.raw_path).read_text(encoding="utf-8")
        except OSError:
            return []
        return available_speakers(raw_text)

    def append_summary_log(self, message: str) -> None:
        """Appends one phase-progress line and persists it immediately — the summary
        generation runs on a background thread, so each line needs to land in the database
        as it happens for a polling page reload to see it."""
        timestamp = timezone.now().strftime("%H:%M:%S")
        self.summary_log = f"{self.summary_log}[{timestamp}] {message}\n"
        self.save(update_fields=["summary_log", "updated_at"])

    def retry(self) -> None:
        """Re-queues a failed transcription from scratch (Tema #8), reusing the same
        UploadedAudio rows — no re-upload needed. Deletes the partial raw file left by the
        failed attempt, if any: unlike a Partida note, this is disposable intermediate
        output from an attempt that never finished, not lore a human wrote, so it doesn't
        fall under "nunca se borra contenido real"."""
        if self.raw_path:
            Path(self.raw_path).unlink(missing_ok=True)
        self.status = self.PENDING
        self.progress = 0.0
        self.error_message = ""
        self.raw_path = ""
        self.save(
            update_fields=["status", "progress", "error_message", "raw_path", "updated_at"]
        )

    def mark_as_failed(self, reason: str) -> None:
        """Manual escape hatch for a job stuck in_progress without advancing (Tema #8) — no
        automatic staleness detection (no real incident yet to calibrate a time threshold
        against, see decision log). Puts the job in the same error state a normal
        transcription failure would, so the retry button appears."""
        self.status = self.ERROR
        self.error_message = reason
        self.save(update_fields=["status", "error_message", "updated_at"])

    def append_entities_log(self, message: str) -> None:
        """Same shape as append_summary_log, for the entity-ingestion background job."""
        timestamp = timezone.now().strftime("%H:%M:%S")
        self.entities_log = f"{self.entities_log}[{timestamp}] {message}\n"
        self.save(update_fields=["entities_log", "updated_at"])

    def discard_summary(self) -> None:
        """Forgets this job's generated summary so the "generar" form reappears — Tema #7
        ronda 4. Never deletes the Partida note file on disk: only the reference in the job
        is cleared, matching "nunca borra contenido real" (see the ronda-3 incident that
        this rule exists to prevent). The orphaned note, if any, is left for a human to deal
        with; the next generation gets a fresh, higher numero_de_sesion.

        Also resets the entity-ingestion fields (Tema #9): they were tied to the
        partida_path being cleared here, so a stale "Listo" would block reprocessing the
        summary this job generates next without actually describing it anymore."""
        self.master_speaker = ""
        self.partida_path = ""
        self.summary_input_tokens = None
        self.summary_output_tokens = None
        self.summary_cost_usd = None
        self.summary_status = self.SUMMARY_NOT_STARTED
        self.summary_log = ""
        self.summary_live_preview = ""
        self.summary_error_message = ""
        self.entities_status = self.ENTITIES_NOT_STARTED
        self.entities_log = ""
        self.entities_error_message = ""
        self.save(
            update_fields=[
                "master_speaker",
                "partida_path",
                "summary_input_tokens",
                "summary_output_tokens",
                "summary_cost_usd",
                "summary_status",
                "summary_log",
                "summary_live_preview",
                "summary_error_message",
                "entities_status",
                "entities_log",
                "entities_error_message",
                "updated_at",
            ]
        )


class UploadedAudio(models.Model):
    job = models.ForeignKey(
        TranscriptionJob, on_delete=models.CASCADE, related_name="audios"
    )
    file = models.FileField(upload_to="uploaded_audios/%Y/%m/%d/")
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self) -> str:
        return self.file.name
