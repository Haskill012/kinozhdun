"""Regression checks for narration before it is mixed with trailer audio."""
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

from bot.services import evening_trailer as trailer


def voice(seconds=0.5):
    return struct.pack("<hh", 500, -500) * int(trailer.SAMPLE_RATE * seconds / 2)


class ShortsVoiceGuardTest(unittest.TestCase):
    def test_expected_pronunciation_only(self):
        self.assertEqual(trailer.voice_text("Вуди, Базза и Бонни"), "В+уди, Б+азза и Б+онни")
        self.assertEqual(trailer.voice_text("Боннин новый сериал"), "Боннин новый сериал")

    def test_valid_speech_signal_with_intentional_pause(self):
        self.assertAlmostEqual(trailer.check_voice(voice() + bytes(24000) + voice(), trailer.SAMPLE_RATE), 1)

    def test_no_narration_or_long_silence_is_rejected(self):
        for audio in (b"", bytes(48000), voice() + bytes(192000) + voice()):
            with self.subTest(size=len(audio)), self.assertRaises(ValueError):
                trailer.check_voice(audio, trailer.SAMPLE_RATE)

    def test_single_repeat_for_empty_narration(self):
        with patch.object(trailer, "narrate", side_effect=[bytes(48000), voice()]) as synth:
            self.assertEqual(trailer.checked_narration("Вуди"), voice())
            self.assertEqual(synth.call_count, 2)

    def test_outage_does_not_trigger_repeat(self):
        with patch.object(trailer, "narrate", side_effect=RuntimeError("service unavailable")) as synth:
            with self.assertRaises(RuntimeError):
                trailer.checked_narration("Вуди")
            synth.assert_called_once()

    def test_cached_silent_voice_is_rejected_before_mixing(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with wave.open(str(root / "speech-0.wav"), "wb") as wav:
                wav.setparams((1, 2, trailer.SAMPLE_RATE, 0, "NONE", "not compressed"))
                wav.writeframes(bytes(48000))
            with self.assertRaises(ValueError):
                trailer.prepare_audio([{"speech": "Фраза"}], root / "out.wav", root)


if __name__ == "__main__":
    unittest.main()
