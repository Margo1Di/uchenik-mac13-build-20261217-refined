"""Контролируемый Sherpa API; не загружает модель и не открывает устройства."""
from types import SimpleNamespace
from unittest.mock import Mock
import numpy as np


def fake_recognizer(text='Контрольная речь', *, endpoint_samples=None, recognize=None):
    stream = SimpleNamespace(samples=[], finished=False)
    stream.accept_waveform = Mock(side_effect=lambda rate, samples: stream.samples.append(samples.copy()))
    stream.input_finished = Mock(side_effect=lambda: setattr(stream, 'finished', True))
    recognizer = Mock()
    recognizer.create_stream.return_value = stream
    recognizer.is_ready.return_value = False
    recognizer.is_endpoint.side_effect = lambda s: bool(endpoint_samples and sum(map(len, s.samples)) >= endpoint_samples)
    def result(s):
        parts = s.samples[:-1] if s.finished else s.samples
        samples = np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)
        return recognize(samples, 16000) if recognize else text
    recognizer.get_result.side_effect = result
    recognizer.reset.side_effect = lambda s: s.samples.clear()
    return recognizer
