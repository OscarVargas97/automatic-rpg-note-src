import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import Client, TestCase

from core.ingestion import IngestionEntity
from core.summary import SummaryEvent, SummaryResult

from .entities import apply_entity_action
from .models import CampaignProject, TranscriptionJob
from .partida import read_resumen_section, update_partida_entities, write_partida_note
from .tasks import process_entities, run_generate_summary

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


class RetryJobViewTests(TestCase):
    """Tema #8: reintentar un trabajo en error, reusando los audios ya subidos."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        vault_path = str(Path(self.tmp.name) / "vault")
        self.project = CampaignProject.objects.create(name="Mesa de prueba", vault_path=vault_path)

        raws_dir = Path(vault_path) / "raws"
        raws_dir.mkdir(parents=True, exist_ok=True)
        self.partial_raw = raws_dir / "partial.md"
        self.partial_raw.write_text("## audio1.wav\n[0.00 - 1.00] texto a medias", encoding="utf-8")

        self.job = TranscriptionJob.objects.create(
            project=self.project,
            status=TranscriptionJob.ERROR,
            progress=42.0,
            error_message="El modelo no pudo leer el audio.",
            raw_path=str(self.partial_raw),
        )
        self.client = Client()

    @patch("orchestrator.views.transcribe_job")
    def test_resets_fields_deletes_partial_raw_and_requeues(self, mock_transcribe):
        response = self.client.post(f"/jobs/{self.job.pk}/retry/")
        self.assertEqual(response.status_code, 200)
        mock_transcribe.assert_called_once_with(self.job.pk)

        self.job.refresh_from_db()
        self.assertEqual(self.job.status, TranscriptionJob.PENDING)
        self.assertEqual(self.job.progress, 0.0)
        self.assertEqual(self.job.error_message, "")
        self.assertEqual(self.job.raw_path, "")
        self.assertFalse(self.partial_raw.exists())

    @patch("orchestrator.views.transcribe_job")
    def test_rejects_when_not_in_error_state(self, mock_transcribe):
        self.job.status = TranscriptionJob.DONE
        self.job.save(update_fields=["status"])

        response = self.client.post(f"/jobs/{self.job.pk}/retry/")
        self.assertEqual(response.status_code, 400)
        mock_transcribe.assert_not_called()


class MarkFailedViewTests(TestCase):
    """Tema #8: escape manual para un trabajo colgado en in_progress."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = CampaignProject.objects.create(
            name="Mesa de prueba", vault_path=str(Path(self.tmp.name) / "vault")
        )
        self.job = TranscriptionJob.objects.create(
            project=self.project, status=TranscriptionJob.IN_PROGRESS, progress=17.0
        )
        self.client = Client()

    def test_marks_as_failed_and_shows_retry_button(self):
        response = self.client.post(f"/jobs/{self.job.pk}/mark-failed/")
        self.assertEqual(response.status_code, 200)

        self.job.refresh_from_db()
        self.assertEqual(self.job.status, TranscriptionJob.ERROR)
        self.assertTrue(self.job.error_message)
        self.assertContains(response, "Reintentar transcripción")

    def test_rejects_when_not_in_progress(self):
        self.job.status = TranscriptionJob.DONE
        self.job.save(update_fields=["status"])

        response = self.client.post(f"/jobs/{self.job.pk}/mark-failed/")
        self.assertEqual(response.status_code, 400)
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, TranscriptionJob.DONE)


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


class ApplyEntityActionTests(TestCase):
    """orchestrator.entities.apply_entity_action — Tema #9. Pure filesystem logic, no DB
    involved, but kept in this TestCase for consistency with the rest of the suite."""

    def test_creates_a_new_note_with_the_type_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            action = IngestionEntity(
                key="personajes",
                nombre="Kael Vantor",
                campos={
                    "tipo": "PJ",
                    "estado": "Vivo",
                    "relacion_con_grupo": "Aliado",
                    "facciones": ["Gremio de Herreros"],
                },
                linea_historial="Se unió al grupo (ficticio, de ejemplo).",
                descripcion="Un guerrero forastero (ficticio, de ejemplo).",
            )
            path, created = apply_entity_action(tmp, action, "[[Partida 1]]")

            self.assertTrue(created)
            self.assertEqual(path, Path(tmp) / "campaña" / "personajes" / "Kael Vantor.md")
            text = path.read_text(encoding="utf-8")
            self.assertIn('estado: "Vivo"', text)
            self.assertIn('facciones: ["[[Gremio de Herreros]]"]', text)
            self.assertIn('partida_de_origen: "[[Partida 1]]"', text)
            self.assertIn('ultima_mencion: "[[Partida 1]]"', text)
            self.assertIn("Un guerrero forastero", text)
            self.assertIn("## Historial en partidas\n- [[Partida 1]]: Se unió al grupo", text)

    def test_updating_merges_lists_skips_null_fields_and_never_touches_the_description(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = IngestionEntity(
                key="personajes",
                nombre="Kael Vantor",
                campos={"tipo": "PJ", "estado": "Vivo", "facciones": ["Gremio de Herreros"]},
                linea_historial="Llegó a la ciudad (ficticio).",
                descripcion="Descripción original (ficticio, de ejemplo).",
            )
            path, _ = apply_entity_action(tmp, first, "[[Partida 1]]")

            second = IngestionEntity(
                key="personajes",
                # None ("sin cambios") for tipo, a real change for estado, a second faction
                # to merge in rather than replace.
                nombre="Kael Vantor",
                campos={
                    "tipo": None,
                    "estado": "Muerto",
                    "relacion_con_grupo": None,
                    "facciones": ["Orden del Alba"],
                },
                linea_historial="Murió defendiendo la puerta (ficticio).",
                descripcion="esto no debería aparecer en la nota actualizada",
            )
            path2, created2 = apply_entity_action(tmp, second, "[[Partida 2]]")

            self.assertFalse(created2)
            self.assertEqual(path, path2)
            text = path.read_text(encoding="utf-8")
            self.assertIn('tipo: "PJ"', text)  # unchanged (null in the update)
            self.assertIn('estado: "Muerto"', text)  # real change applied
            self.assertIn(
                'facciones: ["[[Gremio de Herreros]]", "[[Orden del Alba]]"]', text
            )  # union, not replace
            self.assertIn('ultima_mencion: "[[Partida 2]]"', text)
            self.assertIn('partida_de_origen: "[[Partida 1]]"', text)  # never changes
            self.assertIn("Descripción original", text)
            self.assertNotIn("esto no debería aparecer", text)
            self.assertIn("- [[Partida 1]]: Llegó a la ciudad", text)  # first line kept
            self.assertIn("- [[Partida 2]]: Murió defendiendo la puerta", text)  # appended

    def test_wikilink_scalar_field_written_and_preserved_when_null_on_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = IngestionEntity(
                key="objetos",
                nombre="Espada de Prueba",
                campos={"tipo": "Arma", "poseedor_actual": "Kael Vantor"},
                linea_historial="Encontrada en la cripta (ficticio).",
                descripcion="Un arma ficticia de ejemplo.",
            )
            path, _ = apply_entity_action(tmp, first, "[[Partida 1]]")
            self.assertIn('poseedor_actual: "[[Kael Vantor]]"', path.read_text(encoding="utf-8"))

            second = IngestionEntity(
                key="objetos",
                nombre="Espada de Prueba",
                campos={"tipo": None, "poseedor_actual": None},
                linea_historial="Sigue en poder del grupo (ficticio).",
            )
            apply_entity_action(tmp, second, "[[Partida 2]]")
            text = path.read_text(encoding="utf-8")
            self.assertIn('poseedor_actual: "[[Kael Vantor]]"', text)  # preserved, not blanked


class PartidaEntitySectionsTests(TestCase):
    def _write_partida(self, tmp):
        project = CampaignProject.objects.create(name="Mesa de prueba", vault_path=tmp)
        job = TranscriptionJob.objects.create(project=project, status=TranscriptionJob.DONE)
        return write_partida_note(project, job, "Kael Vantor llegó a la ciudad ficticia.")

    def test_read_resumen_section_extracts_only_that_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_partida(tmp)
            self.assertEqual(
                read_resumen_section(path), "Kael Vantor llegó a la ciudad ficticia."
            )

    def test_update_partida_entities_groups_by_key_and_skips_empty_groups(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_partida(tmp)
            update_partida_entities(
                path,
                created=[("personajes", "Kael Vantor"), ("facciones", "Gremio de Herreros")],
                updated=[("lugares", "Ciudad de Test")],
            )
            text = path.read_text(encoding="utf-8")
            self.assertIn(
                "## Entidades nuevas\n### Personajes\n- [[Kael Vantor]]\n\n"
                "### Facciones\n- [[Gremio de Herreros]]",
                text,
            )
            self.assertIn(
                "## Entidades actualizadas\n### Lugares\n- [[Ciudad de Test]]", text
            )
            # A group with nothing to report (e.g. Objetos) never appears.
            self.assertNotIn("### Objetos", text)


class JobProcessEntitiesViewTests(TestCase):
    """The view only validates and kicks off the Huey task — process_entities is mocked
    here, same pattern as GenerateSummaryViewTests."""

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
        )
        self.client = Client()

    @patch("orchestrator.views.process_entities")
    def test_kicks_off_the_task_and_marks_in_progress(self, mock_process):
        response = self.client.post(f"/jobs/{self.job.pk}/process-entities/")
        self.assertEqual(response.status_code, 200)
        mock_process.assert_called_once_with(self.job.pk)

        self.job.refresh_from_db()
        self.assertEqual(self.job.entities_status, TranscriptionJob.ENTITIES_IN_PROGRESS)
        self.assertContains(response, "Procesando entidades")

    @patch("orchestrator.views.process_entities")
    def test_rejects_without_a_partida(self, mock_process):
        self.job.partida_path = ""
        self.job.save(update_fields=["partida_path"])
        response = self.client.post(f"/jobs/{self.job.pk}/process-entities/")
        self.assertEqual(response.status_code, 400)
        mock_process.assert_not_called()

    @patch("orchestrator.views.process_entities")
    def test_rejects_while_in_progress(self, mock_process):
        self.job.entities_status = TranscriptionJob.ENTITIES_IN_PROGRESS
        self.job.save(update_fields=["entities_status"])
        response = self.client.post(f"/jobs/{self.job.pk}/process-entities/")
        self.assertEqual(response.status_code, 400)
        mock_process.assert_not_called()

    @patch("orchestrator.views.process_entities")
    def test_rejects_once_already_done(self, mock_process):
        self.job.entities_status = TranscriptionJob.ENTITIES_DONE
        self.job.save(update_fields=["entities_status"])
        response = self.client.post(f"/jobs/{self.job.pk}/process-entities/")
        self.assertEqual(response.status_code, 400)
        mock_process.assert_not_called()


class ProcessEntitiesTaskTests(TestCase):
    """process_entities is a Huey task (like run_generate_summary) — run synchronously here
    with .call_local(), bypassing the queue. core.ingestion.run_ingestion is mocked so no
    real `claude -p` call happens."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.vault_path = str(Path(self.tmp.name) / "vault")
        self.project = CampaignProject.objects.create(
            name="Mesa de prueba", vault_path=self.vault_path
        )
        self.job = TranscriptionJob.objects.create(
            project=self.project, status=TranscriptionJob.DONE
        )
        self.partida_path = write_partida_note(
            self.project, self.job, "Kael Vantor llegó a la ciudad ficticia."
        )
        self.job.partida_path = str(self.partida_path)
        self.job.entities_status = TranscriptionJob.ENTITIES_IN_PROGRESS
        self.job.save(update_fields=["partida_path", "entities_status"])

    @patch("orchestrator.tasks.run_ingestion")
    def test_creates_entities_and_fills_partida_sections(self, mock_run_ingestion):
        from core.ingestion import IngestionResult

        mock_run_ingestion.return_value = IngestionResult(
            entities=[
                IngestionEntity(
                    key="personajes",
                    nombre="Kael Vantor",
                    campos={"tipo": "PJ", "estado": "Vivo"},
                    linea_historial="Llegó a la ciudad (ficticio).",
                    descripcion="Un guerrero ficticio de ejemplo.",
                )
            ],
            ambiguous=["un guardia sin nombre"],
            input_tokens=500,
            output_tokens=80,
            cost_usd=0.002,
        )

        process_entities.call_local(self.job.pk)

        transcript_passed = mock_run_ingestion.call_args.args[0]
        self.assertEqual(transcript_passed, "Kael Vantor llegó a la ciudad ficticia.")

        self.job.refresh_from_db()
        self.assertEqual(self.job.entities_status, TranscriptionJob.ENTITIES_DONE)
        self.assertIn("1 nota(s) nueva(s)", self.job.entities_log)
        self.assertIn("un guardia sin nombre", self.job.entities_log)

        note_path = Path(self.vault_path) / "campaña" / "personajes" / "Kael Vantor.md"
        self.assertTrue(note_path.exists())

        partida_text = self.partida_path.read_text(encoding="utf-8")
        self.assertIn("### Personajes\n- [[Kael Vantor]]", partida_text)

    @patch("orchestrator.tasks.run_ingestion", side_effect=RuntimeError("claude no disponible"))
    def test_marks_error_and_logs_it_when_claude_code_fails(self, mock_run_ingestion):
        process_entities.call_local(self.job.pk)

        self.job.refresh_from_db()
        self.assertEqual(self.job.entities_status, TranscriptionJob.ENTITIES_ERROR)
        self.assertIn("claude no disponible", self.job.entities_error_message)
        self.assertIn("Error:", self.job.entities_log)

    def test_errors_loudly_if_the_partida_has_no_resumen_section(self):
        self.partida_path.write_text("sin encabezado de resumen", encoding="utf-8")

        process_entities.call_local(self.job.pk)

        self.job.refresh_from_db()
        self.assertEqual(self.job.entities_status, TranscriptionJob.ENTITIES_ERROR)
