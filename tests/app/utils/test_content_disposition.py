import unicodedata
from urllib.parse import unquote

import pytest

from app.utils.content_disposition import content_disposition

NFD_NAME = unicodedata.normalize("NFD", "españa 1.jpg")


def _filename_star(value: str) -> str | None:
    for part in value.split("; "):
        if part.startswith("filename*=UTF-8''"):
            return unquote(part.removeprefix("filename*=UTF-8''"))
    return None


@pytest.mark.parametrize(
    "filename",
    [
        "photo.png",
        "my photo.png",
        NFD_NAME,
        "españa.jpg",
        "写真.png",
        "🎉.gif",
        'a"b;c,d\\e.png',
        "line\r\nbreak.png",
    ],
)
def test_value_is_always_latin1_encodable(filename):
    content_disposition(filename).encode("latin-1")


def test_plain_ascii_name_has_no_extended_param():
    assert content_disposition("photo.png") == 'inline; filename="photo.png"'


def test_name_with_space_is_quoted():
    value = content_disposition("my photo.png")

    assert value.startswith('inline; filename="my photo.png"')
    assert _filename_star(value) == "my photo.png"


@pytest.mark.parametrize("filename", [NFD_NAME, "españa 1.jpg"])
def test_accents_fall_back_to_ascii_and_round_trip_as_nfc(filename):
    value = content_disposition(filename)

    assert value.startswith('inline; filename="espana 1.jpg"')
    assert _filename_star(value) == unicodedata.normalize("NFC", "españa 1.jpg")


def test_non_latin_script_round_trips():
    value = content_disposition("写真.png")

    assert _filename_star(value) == "写真.png"


def test_quotes_and_control_chars_cannot_break_the_header():
    value = content_disposition('a"b\r\nc.png')

    assert '"a_b__c.png"' in value
    assert "\r" not in value and "\n" not in value
    assert _filename_star(value) == 'a"b\r\nc.png'


@pytest.mark.parametrize("filename", [None, ""])
def test_missing_filename_omits_params(filename):
    assert content_disposition(filename) == "inline"
