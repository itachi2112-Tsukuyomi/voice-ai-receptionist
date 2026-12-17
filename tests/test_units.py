import struct

import pytest

from app.sentences import SentenceChunker, is_hindi
from app.store import mask_phone
from app.tts import strip_wav_header


def test_sentences_stream_out_as_they_complete():
    c = SentenceChunker()
    assert c.feed("नमस्ते, कल सुबह दस बजे ") == []
    assert c.feed("खाली है। कौन सा समय ठीक ") == ["नमस्ते, कल सुबह दस बजे खाली है।"]
    assert c.feed("रहेगा? ") == ["कौन सा समय ठीक रहेगा?"]
    assert c.flush() == []


def test_short_fragments_are_joined_to_the_next_sentence():
    c = SentenceChunker()
    assert c.feed("Okay. Your appointment is booked for Friday. ") == ["Okay. Your appointment is booked for Friday."]
    assert c.feed("Bye") == [] and c.flush() == ["Bye"]


def test_language_detection_for_voice_choice():
    assert is_hindi("कल सुबह 10 बजे")
    assert not is_hindi("Tomorrow at 10 am")


def test_strip_wav_header():
    data = b"\x7f" * 10
    fmt = struct.pack("<HHIIHH", 7, 1, 8000, 8000, 1, 8)
    wav = b"RIFF" + struct.pack("<I", 4 + 8 + len(fmt) + 8 + len(data)) + b"WAVE"
    wav += b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(data)) + data
    assert strip_wav_header(wav) == data
    assert strip_wav_header(data) == data


@pytest.mark.parametrize(("phone", "masked"), [("+919812345678", "*********5678"), (None, "hidden"), ("", "hidden")])
def test_phone_numbers_are_masked(phone, masked):
    assert mask_phone(phone) == masked
