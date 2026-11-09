import json
from unittest.mock import MagicMock, patch

from django.test import TestCase

from core.ingestion import run_ingestion
from core.summary import (
    PARTIAL_CHUNK_NOTE,
    available_speakers,
    chunk_transcript,
    filter_by_speaker,
    stream_summary,
)

RAW_WITH_SPEAKERS = (
    "## audio1.wav\n"
    "[0.00 - 2.00] SPEAKER_00: Bienvenidos a la sesión de hoy.\n"
    "[2.00 - 4.00] SPEAKER_01: Genial, empecemos.\n"
    "[4.00 - 6.00] SPEAKER_00: Se abre la puerta de la cripta.\n"
)

RAW_WITHOUT_SPEAKERS = (
    "## audio1.wav\n"
    "[0.00 - 2.00] Bienvenidos a la sesión de hoy.\n"
    "[2.00 - 4.00] Genial, empecemos.\n"
)


class AvailableSpeakersTests(TestCase):
    def test_finds_distinct_labels_sorted(self):
        self.assertEqual(available_speakers(RAW_WITH_SPEAKERS), ["SPEAKER_00", "SPEAKER_01"])

    def test_empty_without_diarization(self):
        self.assertEqual(available_speakers(RAW_WITHOUT_SPEAKERS), [])


class FilterBySpeakerTests(TestCase):
    def test_keeps_only_matching_speaker_text(self):
        result = filter_by_speaker(RAW_WITH_SPEAKERS, "SPEAKER_00")
        self.assertEqual(
            result,
            "Bienvenidos a la sesión de hoy.\nSe abre la puerta de la cripta.",
        )

    def test_unknown_speaker_yields_empty_text(self):
        self.assertEqual(filter_by_speaker(RAW_WITH_SPEAKERS, "SPEAKER_09"), "")


class ChunkTranscriptTests(TestCase):
    def test_short_text_is_a_single_chunk(self):
        text = "línea uno\nlínea dos\nlínea tres"
        self.assertEqual(chunk_transcript(text, max_chars=1000), [text])

    def test_splits_on_line_boundaries_without_cutting_a_line(self):
        lines = [f"línea {i} con algo de texto" for i in range(10)]
        text = "\n".join(lines)
        # Small enough that it must split into more than one chunk, but every line is much
        # shorter than max_chars, so no line should ever be cut mid-way.
        chunks = chunk_transcript(text, max_chars=80)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("\n".join(chunks), text)
        for chunk in chunks:
            for line in chunk.splitlines():
                self.assertIn(line, lines)

    def test_empty_text_yields_one_empty_chunk(self):
        self.assertEqual(chunk_transcript(""), [""])


class _FakeProc:
    """Stand-in for subprocess.Popen — real shape verified against an actual
    `claude -p --output-format stream-json` call (TSK-7 ronda 4)."""

    def __init__(self, lines, returncode=0, stderr=""):
        import io

        self.stdout = io.StringIO("\n".join(lines) + "\n")
        self.stderr = io.StringIO(stderr)
        self.returncode = returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        pass


class StreamSummaryTests(TestCase):
    """Events and field names here are taken from a real `claude -p --output-format
    stream-json --include-partial-messages` call, not guessed — see core/summary.py's
    docstring and the ronda-4 registro de cierre in TSK-7."""

    def _lines(self, extra_usage=None):
        usage = {
            "input_tokens": 2,
            "cache_creation_input_tokens": 2551,
            "cache_read_input_tokens": 0,
            "output_tokens": 40,
        }
        if extra_usage:
            usage.update(extra_usage)
        return [
            json.dumps({"type": "system", "subtype": "init"}),
            json.dumps(
                {
                    "type": "system",
                    "subtype": "thinking_tokens",
                    "estimated_tokens": 100,
                }
            ),
            json.dumps(
                {
                    "type": "stream_event",
                    "event": {
                        "type": "content_block_delta",
                        "index": 1,
                        "delta": {"type": "text_delta", "text": "Hola "},
                    },
                }
            ),
            json.dumps(
                {
                    "type": "stream_event",
                    "event": {
                        "type": "content_block_delta",
                        "index": 1,
                        "delta": {"type": "text_delta", "text": "mundo."},
                    },
                }
            ),
            json.dumps(
                {
                    "type": "result",
                    "is_error": False,
                    "result": "Hola mundo.",
                    "total_cost_usd": 0.0031,
                    "usage": usage,
                }
            ),
        ]

    @patch("core.summary.subprocess.Popen")
    def test_yields_thinking_then_text_then_result(self, mock_popen):
        mock_popen.return_value = _FakeProc(self._lines())
        events = list(stream_summary("transcripción de prueba"))

        self.assertEqual([e.kind for e in events], ["thinking", "text_delta", "text_delta", "result"])
        self.assertEqual(events[0].thinking_tokens, 100)
        self.assertEqual(events[1].text + events[2].text, "Hola mundo.")

        result = events[3].result
        self.assertEqual(result.text, "Hola mundo.")
        # input_tokens is the *sum* of input_tokens + cache_creation_input_tokens +
        # cache_read_input_tokens — the top-level field alone is misleading once prompt
        # caching kicks in (verified: a real call reported input_tokens=2 for a ~6000-char
        # prompt, with the real size showing up in cache_creation_input_tokens).
        self.assertEqual(result.input_tokens, 2 + 2551 + 0)
        self.assertEqual(result.output_tokens, 40)
        self.assertEqual(result.cost_usd, 0.0031)

    @patch("core.summary.subprocess.Popen")
    def test_raises_on_error_result(self, mock_popen):
        lines = [
            json.dumps({"type": "result", "is_error": True, "result": "algo falló"}),
        ]
        mock_popen.return_value = _FakeProc(lines)
        with self.assertRaises(RuntimeError):
            list(stream_summary("transcripción de prueba"))

    @patch("core.summary.subprocess.Popen")
    def test_raises_on_nonzero_exit_code(self, mock_popen):
        mock_popen.return_value = _FakeProc(self._lines(), returncode=1, stderr="boom")
        with self.assertRaises(RuntimeError):
            list(stream_summary("transcripción de prueba"))

    @patch("core.summary.subprocess.Popen")
    def test_is_partial_adds_the_fragment_note_to_the_system_prompt(self, mock_popen):
        mock_popen.return_value = _FakeProc(self._lines())
        list(stream_summary("transcripción de prueba", is_partial=True))

        command = mock_popen.call_args.args[0]
        system_prompt = command[command.index("--system-prompt") + 1]
        self.assertIn(PARTIAL_CHUNK_NOTE, system_prompt)

    @patch("core.summary.subprocess.Popen")
    def test_not_partial_omits_the_fragment_note(self, mock_popen):
        mock_popen.return_value = _FakeProc(self._lines())
        list(stream_summary("transcripción de prueba"))

        command = mock_popen.call_args.args[0]
        system_prompt = command[command.index("--system-prompt") + 1]
        self.assertNotIn(PARTIAL_CHUNK_NOTE, system_prompt)


EMPTY_CATALOG = {
    "personajes": [],
    "lugares": [],
    "facciones": [],
    "objetos": [],
    "hilos-narrativos": [],
}


def _envelope(result_payload, usage=None, is_error=False, cost=0.002):
    return json.dumps(
        {
            "is_error": is_error,
            "result": json.dumps(result_payload) if not is_error else result_payload,
            "usage": usage
            or {"input_tokens": 2, "cache_creation_input_tokens": 500, "output_tokens": 80},
            "total_cost_usd": cost,
        }
    )


class RunIngestionTests(TestCase):
    """core.ingestion.run_ingestion — Tema #9. Uses `claude -p --output-format json`
    (non-streaming, unlike core.summary.stream_summary): the output is one structured JSON
    object, not prose worth showing live, so subprocess.run is mocked directly rather than
    the _FakeProc/Popen shape StreamSummaryTests uses."""

    @patch("core.ingestion.subprocess.run")
    def test_parses_entities_and_ambiguous_mentions(self, mock_run):
        payload = {
            "entidades": [
                {
                    "key": "personajes",
                    "nombre": "Kael Vantor",
                    "campos": {"tipo": "PJ", "estado": "Vivo", "relacion_con_grupo": "Aliado"},
                    "linea_historial": "Llegó a la ciudad y se unió al grupo.",
                    "descripcion": "Un guerrero forastero (ficticio, de ejemplo).",
                }
            ],
            "ambiguas": ["un guardia sin nombre"],
        }
        mock_run.return_value = MagicMock(returncode=0, stdout=_envelope(payload), stderr="")

        result = run_ingestion("texto de prueba", EMPTY_CATALOG)

        self.assertEqual(len(result.entities), 1)
        entity = result.entities[0]
        self.assertEqual(entity.key, "personajes")
        self.assertEqual(entity.nombre, "Kael Vantor")
        self.assertEqual(entity.campos["estado"], "Vivo")
        self.assertEqual(result.ambiguous, ["un guardia sin nombre"])
        # Same input-token correction as core.summary: sum the three usage fields.
        self.assertEqual(result.input_tokens, 2 + 500)
        self.assertEqual(result.output_tokens, 80)
        self.assertEqual(result.cost_usd, 0.002)

    @patch("core.ingestion.subprocess.run")
    def test_drops_entities_missing_a_recognized_key_or_name(self, mock_run):
        payload = {
            "entidades": [
                {"key": "no-es-una-key-valida", "nombre": "X", "campos": {}},
                {"key": "personajes", "nombre": "", "campos": {}},
                {"key": "lugares", "nombre": "Ciudad de Test", "campos": {}},
            ],
            "ambiguas": [],
        }
        mock_run.return_value = MagicMock(returncode=0, stdout=_envelope(payload), stderr="")

        result = run_ingestion("texto de prueba", EMPTY_CATALOG)

        self.assertEqual([e.nombre for e in result.entities], ["Ciudad de Test"])

    @patch("core.ingestion.subprocess.run")
    def test_raises_on_error_envelope(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0, stdout=_envelope("algo falló", is_error=True), stderr=""
        )
        with self.assertRaises(RuntimeError):
            run_ingestion("texto de prueba", EMPTY_CATALOG)

    @patch("core.ingestion.subprocess.run")
    def test_raises_on_nonzero_exit_code(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="boom")
        with self.assertRaises(RuntimeError):
            run_ingestion("texto de prueba", EMPTY_CATALOG)

    @patch("core.ingestion.subprocess.run")
    def test_raises_when_result_field_is_not_valid_json(self, mock_run):
        envelope = json.dumps({"is_error": False, "result": "esto no es JSON", "usage": {}})
        mock_run.return_value = MagicMock(returncode=0, stdout=envelope, stderr="")
        with self.assertRaises(RuntimeError):
            run_ingestion("texto de prueba", EMPTY_CATALOG)

    @patch("core.ingestion.subprocess.run")
    def test_existing_catalog_is_included_in_the_prompt(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=_envelope({"entidades": [], "ambiguas": []}),
            stderr="",
        )
        catalog = {**EMPTY_CATALOG, "personajes": ["Kael Vantor"]}
        run_ingestion("texto de prueba", catalog)

        command = mock_run.call_args.args[0]
        system_prompt = command[command.index("--system-prompt") + 1]
        self.assertIn("Kael Vantor", system_prompt)
