import io
import unittest

import numpy as np

from src.local_audio import _windowed_vad


class WindowedVadTest(unittest.TestCase):
    def test_speech_crossing_boundaries_and_tail(self):
        audio = np.zeros(62 * 16000 + 15, dtype="<f4")
        spans = [(0, 10000), (29 * 16000, 31 * 16000), (59 * 16000, len(audio))]
        for a, b in spans:
            audio[a:b] = 1

        def detect(window):
            self.assertLessEqual(len(window), 34 * 16000)
            edges = np.flatnonzero(np.diff(window, prepend=0, append=0))
            return [dict(start=int(a), end=int(b)) for a, b in edges.reshape(-1, 2)]

        result = _windowed_vad(io.BytesIO(audio.tobytes()), detect)
        self.assertEqual(result, [dict(start=a, end=b) for a, b in spans])

    def test_invalid_pcm(self):
        for data in (b"", b"x"):
            with self.assertRaises(RuntimeError):
                _windowed_vad(io.BytesIO(data), lambda _: [])
