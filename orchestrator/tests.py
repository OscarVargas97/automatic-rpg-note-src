import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import Client, TestCase

from core.summary import SummaryEvent, SummaryResult

from .models import CampaignProject, TranscriptionJob
from .partida import write_partida_note
from .tasks import run_generate_summary

RAW_TEXT = (
    "## audio1.wav\n"
    "[0.00 - 2.00] SPEAKER_00: Bienvenidos a la sesión de hoy.\n"
    "[2.00 - 4.00] SPEAKER_01: Genial, empecemos.\n"
    "[4.00 - 6.00] SPEAKER_00: El grupo entra a la cripta abandonada.\n"
)


class GenerateSummaryViewTests(TestCase):
    """The view only validates and kicks off the Huey task — run_generate_summary is
    mocked here so these tests don't depend on the actual generation work."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        vault_path = str(Path(self.tmp.name) / "vault")
        self.project = CampaignProject.objects.create(name="Mesa de prueba", vault_path=vault_path)

        raws_dir = Path(vault_path) / "raws"
        raw_path = raws_dir / "raw.md"
        raw_path.write_text(RAW_TEXT, encoding="utf-8")

        self.job = TranscriptionJob.objects.create(
            project=self.project,
            status=TranscriptionJob.DONE,
            speaker_count=2,
            raw_path=str(raw_path),
        )
        self.client = Client()

    @patch("orchestrator.views.run_generate_summary")
    def test_kicks_off_the_task_and_marks_in_progress(self, mock_run):
        response = self.client.post(
            f"/jobs/{self.job.pk}/generate-summary/", {"master_speaker": "SPEAKER_00"}
        )
        self.assertEqual(response.status_code, 200)
        mock_run.assert_called_once_with(self.job.pk, "SPEAKER_00")

        self.job.refresh_from_db()
        self.assertEqual(self.job.summary_status, TranscriptionJob.SUMMARY_IN_PROGRESS)
        self.assertEqual(self.job.summary_log, "")
        # Persisted in the DB, not just in the response — a page reload before the
        # background task finishes must still see "generando".
        self.assertContains(response, "Generando resumen de partida")

    @patch("orchestrator.views.run_generate_summary")
    def test_cannot_trigger_twice_while_in_progress(self, mock_run):
        self.job.summary_status = TranscriptionJob.SUMMARY_IN_PROGRESS
        self.job.save(update_fields=["summary_status"])

        response = self.client.post(
            f"/jobs/{self.job.pk}/generate-summary/", {"master_speaker": ""}
        )
        self.assertEqual(response.status_code, 400)
        mock_run.assert_not_called()

    @patch("orchestrator.views.run_generate_summary")
    def test_cannot_trigger_once_partida_exists(self, mock_run):
        self.job.partida_path = "/some/Partida 1.md"
        self.job.save(update_fields=["partida_path"])

        response = self.client.post(
            f"/jobs/{self.job.pk}/generate-summary/", {"master_speaker": ""}
        )
        self.assertEqual(response.status_code, 400)
        mock_run.assert_not_called()

    def test_rejects_job_not_done(self):
        self.job.status = TranscriptionJob.IN_PROGRESS
        self.job.save(update_fields=["status"])
        response = self.client.post(f"/jobs/{self.job.pk}/generate-summary/", {"master_speaker": ""})
        self.assertEqual(response.status_code, 400)


class DiscardSummaryViewTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = CampaignProject.objects.create(
            name="Mesa de prueba", vault_path=str(Path(self.tmp.name) / "vault")
        )
        self.job = TranscriptionJob.objects.create(
            project=self.project,
            status=TranscriptionJob.DONE,
            summary_status=TranscriptionJob.SUMMARY_DONE,
            partida_path="/some/Partida 1.md",
            master_speaker="SPEAKER_00",
            summary_input_tokens=100,
            summary_output_tokens=50,
            summary_cost_usd=0.01,
            summary_log="[00:00:00] Listo.\n",
        )
        self.client = Client()

    def test_discards_and_reopens_the_generate_form(self):
        response = self.client.post(f"/jobs/{self.job.pk}/discard-summary/")
        self.assertEqual(response.status_code, 200)

        self.job.refresh_from_db()
        self.assertEqual(self.job.summary_status, TranscriptionJob.SUMMARY_NOT_STARTED)
        self.assertEqual(self.job.partida_path, "")
        self.assertEqual(self.job.master_speaker, "")
        self.assertIsNone(self.job.summary_input_tokens)
        self.assertEqual(self.job.summary_log, "")
        self.assertContains(response, "Generar resumen de partida")

    def test_rejects_while_in_progress(self):
        self.job.summary_status = TranscriptionJob.SUMMARY_IN_PROGRESS
        self.job.save(update_fields=["summary_status"])

        response = self.client.post(f"/jobs/{self.job.pk}/discard-summary/")
        self.assertEqual(response.status_code, 400)
        self.job.refresh_from_db()
        self.assertEqual(self.job.summary_status, TranscriptionJob.SUMMARY_IN_PROGRESS)


class RunGenerateSummaryTests(TestCase):
    """run_generate_summary is a Huey task (like transcribe_job) — run synchronously here
    with .call_local(), bypassing the queue. core.summary.stream_summary is mocked to a
    canned sequence of events so no real `claude -p` call happens."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        vault_path = str(Path(self.tmp.name) / "vault")
        self.project = CampaignProject.objects.create(name="Mesa de prueba", vault_path=vault_path)

        raws_dir = Path(vault_path) / "raws"
        raw_path = raws_dir / "raw.md"
        raw_path.write_text(RAW_TEXT, encoding="utf-8")

        self.job = TranscriptionJob.objects.create(
            project=self.project,
            status=TranscriptionJob.DONE,
            speaker_count=2,
            raw_path=str(raw_path),
            summary_status=TranscriptionJob.SUMMARY_IN_PROGRESS,
        )

    @patch("orchestrator.tasks.stream_summary")
    def test_completes_and_writes_partida(self, mock_stream):
        mock_stream.return_value = iter(
            [
                SummaryEvent(kind="thinking", thinking_tokens=100),
                SummaryEvent(kind="text_delta", text="El grupo llegó "),
                SummaryEvent(kind="text_delta", text="a la cripta."),
                SummaryEvent(
                    kind="result",
                    result=SummaryResult(
                        text="El grupo llegó a la cripta.",
                        input_tokens=2551,
                        output_tokens=40,
                        cost_usd=0.0031,
                    ),
                ),
            ]
        )

        run_generate_summary.call_local(self.job.pk, "SPEAKER_00")

        transcript_passed = mock_stream.call_args[0][0]
        self.assertIn("Bienvenidos a la sesión de hoy.", transcript_passed)
        self.assertIn("El grupo entra a la cripta abandonada.", transcript_passed)
        self.assertNotIn("Genial, empecemos.", transcript_passed)  # SPEAKER_01, not máster
        # A short transcript is a single chunk — not a fragment of a longer session.
        self.assertEqual(mock_stream.call_args.kwargs.get("is_partial"), False)

        self.job.refresh_from_db()
        self.assertEqual(self.job.summary_status, TranscriptionJob.SUMMARY_DONE)
        self.assertEqual(self.job.master_speaker, "SPEAKER_00")
        self.assertTrue(self.job.partida_path)
        self.assertEqual(self.job.summary_input_tokens, 2551)
        self.assertEqual(self.job.summary_output_tokens, 40)
        self.assertEqual(self.job.summary_cost_usd, 0.0031)
        self.assertEqual(self.job.summary_live_preview, "")  # cleared once done
        self.assertIn("Generando recopilado con Claude Code", self.job.summary_log)
        self.assertIn("Listo — resumen guardado en", self.job.summary_log)

        partida_text = Path(self.job.partida_path).read_text(encoding="utf-8")
        self.assertIn("numero_de_sesion: 1", partida_text)
        self.assertIn("## Resumen\n\nEl grupo llegó a la cripta.", partida_text)

    @patch("orchestrator.tasks.stream_summary")
    def test_uses_full_transcript_without_speaker_selection(self, mock_stream):
        mock_stream.return_value = iter(
            [
                SummaryEvent(
                    kind="result",
                    result=SummaryResult(
                        text="Resumen sin distinguir hablantes.",
                        input_tokens=None,
                        output_tokens=None,
                        cost_usd=None,
                    ),
                ),
            ]
        )
        run_generate_summary.call_local(self.job.pk, "")
        transcript_passed = mock_stream.call_args[0][0]
        # chunk_transcript normalizes a trailing newline away — inconsequential for the
        # actual recap, so compare stripped rather than requiring byte-for-byte equality.
        self.assertEqual(transcript_passed.strip(), RAW_TEXT.strip())

    @patch("orchestrator.tasks.stream_summary", side_effect=RuntimeError("claude no disponible"))
    def test_marks_error_and_logs_it_when_claude_code_fails(self, mock_stream):
        run_generate_summary.call_local(self.job.pk, "SPEAKER_00")

        self.job.refresh_from_db()
        self.assertEqual(self.job.summary_status, TranscriptionJob.SUMMARY_ERROR)
        self.assertEqual(self.job.partida_path, "")
        self.assertEqual(self.job.summary_live_preview, "")
        self.assertIn("claude no disponible", self.job.summary_error_message)
        self.assertIn("Error:", self.job.summary_log)

    @patch("orchestrator.tasks.stream_summary")
    def test_fails_loudly_if_no_result_event_arrives(self, mock_stream):
        mock_stream.return_value = iter([SummaryEvent(kind="thinking", thinking_tokens=50)])

        run_generate_summary.call_local(self.job.pk, "SPEAKER_00")

        self.job.refresh_from_db()
        self.assertEqual(self.job.summary_status, TranscriptionJob.SUMMARY_ERROR)
        self.assertEqual(self.job.partida_path, "")

    @patch("orchestrator.tasks.stream_summary")
    @patch("orchestrator.tasks.chunk_transcript")
    def test_recaps_each_chunk_independently_and_joins_them(self, mock_chunk, mock_stream):
        # Force a multi-chunk split regardless of how short the test transcript is, so this
        # test doesn't depend on tuning CHUNK_MAX_CHARS.
        mock_chunk.return_value = ["fragmento uno", "fragmento dos"]
        mock_stream.side_effect = [
            iter(
                [
                    SummaryEvent(
                        kind="result",
                        result=SummaryResult(
                            text="Recopilado del fragmento uno.",
                            input_tokens=100,
                            output_tokens=20,
                            cost_usd=0.001,
                        ),
                    )
                ]
            ),
            iter(
                [
                    SummaryEvent(
                        kind="result",
                        result=SummaryResult(
                            text="Recopilado del fragmento dos.",
                            input_tokens=200,
                            output_tokens=30,
                            cost_usd=0.002,
                        ),
                    )
                ]
            ),
        ]

        run_generate_summary.call_local(self.job.pk, "SPEAKER_00")

        self.assertEqual(mock_stream.call_count, 2)
        self.assertEqual(mock_stream.call_args_list[0].args[0], "fragmento uno")
        self.assertEqual(mock_stream.call_args_list[1].args[0], "fragmento dos")
        # Every chunk after splitting is a fragment of a longer session, even the last one —
        # the model doesn't know it's the last chunk while writing it.
        self.assertTrue(mock_stream.call_args_list[0].kwargs.get("is_partial"))
        self.assertTrue(mock_stream.call_args_list[1].kwargs.get("is_partial"))

        self.job.refresh_from_db()
        self.assertEqual(self.job.summary_status, TranscriptionJob.SUMMARY_DONE)
        self.assertEqual(self.job.summary_input_tokens, 300)
        self.assertEqual(self.job.summary_output_tokens, 50)
        self.assertAlmostEqual(self.job.summary_cost_usd, 0.003)
        self.assertIn("parte 1/2", self.job.summary_log)
        self.assertIn("parte 2/2", self.job.summary_log)

        partida_text = Path(self.job.partida_path).read_text(encoding="utf-8")
        self.assertIn(
            "Recopilado del fragmento uno.\n\nRecopilado del fragmento dos.", partida_text
        )


class WritePartidaNoteTests(TestCase):
    """Regression test for a real incident: a miscalculated numero_de_sesion collided with
    an existing note and silently overwrote a different session's real content. This
    reproduces the collision (a pre-existing note whose frontmatter next_session_number
    can't parse, so it computes 1 again) and checks the guard refuses to touch it."""

    def test_never_overwrites_an_existing_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = CampaignProject.objects.create(name="Mesa", vault_path=tmp)
            partidas_dir = Path(tmp) / "campaña" / "partidas"
            partidas_dir.mkdir(parents=True, exist_ok=True)
            existing = partidas_dir / "Partida 1.md"
            original_content = "contenido real de otra sesión, sin frontmatter parseable"
            existing.write_text(original_content, encoding="utf-8")

            job = TranscriptionJob.objects.create(
                project=project, status=TranscriptionJob.DONE, raw_path=""
            )

            with self.assertRaises(FileExistsError):
                write_partida_note(project, job, "resumen nuevo")

            self.assertEqual(existing.read_text(encoding="utf-8"), original_content)


class DetectSpeakersTests(TestCase):
    def test_detects_speaker_labels_from_raw_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw_path = Path(tmp) / "raw.md"
            raw_path.write_text(RAW_TEXT, encoding="utf-8")
            project = CampaignProject.objects.create(name="Mesa", vault_path=str(Path(tmp) / "vault"))
            job = TranscriptionJob.objects.create(
                project=project, status=TranscriptionJob.DONE, raw_path=str(raw_path)
            )
            self.assertEqual(job.detect_speakers(), ["SPEAKER_00", "SPEAKER_01"])

    def test_empty_when_no_raw_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = CampaignProject.objects.create(name="Mesa", vault_path=tmp)
            job = TranscriptionJob.objects.create(project=project, status=TranscriptionJob.PENDING)
            self.assertEqual(job.detect_speakers(), [])
