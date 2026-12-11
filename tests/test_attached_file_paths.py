"""The agent is told where every attached file is, whatever its type.

Before, a file with no reader here (STL, 3MF, zip) reached the model as
"[File: name — not supported]" and PDF, Office and text files as their text
alone: the file was on this computer, but the agent had no path to open,
edit or send it back.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from flowly.agent.context import ContextBuilder


def _content(media: list[str], text: str = "bunu düzelt") -> str:
    built = ContextBuilder._build_user_content(object.__new__(ContextBuilder), text, media)
    if isinstance(built, list):
        return "\n".join(block.get("text", "") for block in built if block.get("type") == "text")
    return built


@pytest.mark.parametrize("name", ["kulaklik-askisi.stl", "parca.3mf", "arsiv.zip", "model.step", "veri.bin"])
def test_a_file_with_no_reader_is_given_by_path(tmp_path: Path, name: str):
    path = tmp_path / name
    path.write_bytes(b"\x00\x01binary")

    text = _content([str(path)])

    assert str(path) in text
    assert "not supported" not in text


def test_a_text_file_keeps_its_contents_and_gains_its_path(tmp_path: Path):
    path = tmp_path / "notlar.md"
    path.write_text("# Liste\n- süt\n", encoding="utf-8")

    text = _content([str(path)])

    assert str(path) in text
    assert "- süt" in text


def test_a_pdf_is_given_by_path_whatever_could_be_read_from_it(tmp_path: Path):
    path = tmp_path / "teklif.pdf"
    path.write_bytes(b"%PDF-1.4 not a real pdf")

    assert str(path) in _content([str(path)])


@pytest.mark.parametrize("name", ["rapor.docx", "tablo.xlsx", "sunum.pptx"])
def test_an_office_file_is_given_by_path(tmp_path: Path, name: str):
    path = tmp_path / name
    path.write_bytes(b"PK\x03\x04 not a real office file")

    assert str(path) in _content([str(path)])


def test_the_persons_words_come_first(tmp_path: Path):
    path = tmp_path / "parca.stl"
    path.write_bytes(b"solid")

    assert _content([str(path)], "delik ekle").startswith("delik ekle")


def test_a_damaged_pdf_never_ends_the_turn(tmp_path: Path):
    pytest.importorskip("pymupdf")
    path = tmp_path / "bozuk.pdf"
    path.write_bytes(b"%PDF-1.4 truncated")

    text = _content([str(path)])

    assert "could not extract text" in text
    assert str(path) in text
