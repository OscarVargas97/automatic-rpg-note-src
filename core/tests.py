import json
from unittest.mock import patch

from django.test import TestCase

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
