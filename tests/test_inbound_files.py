"""Files a person sends: their own names, and a refusal by name (flowly.media.inbound)."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from flowly.media.authority import PRIVATE_PREFIX
from flowly.media.inbound import (
    MAX_NAME_CHARS,
    InboundFileError,
    inbound_file_name,
    save_attachments,
)
from flowly.media.serving import resolve_media_id


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


@pytest.fixture
def media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))
    directory = tmp_path / "home" / "media"
    directory.mkdir(parents=True)
    return directory


@pytest.mark.parametrize(
    ("sent", "mime", "kept"),
    [
        ("model.stl", "", "model.stl"),
        ("Kulaklık askısı.3mf", "", "Kulaklık askısı.3mf"),
        ("../../etc/passwd", "", "passwd"),
        ("C:\\Users\\me\\rapor.pdf", "application/pdf", "rapor.pdf"),
        (".bashrc", "", "bashrc"),
        ("a..b.stl", "", "a.b.stl"),
        ("plan<v2>?.pdf", "", "plan_v2__.pdf"),
        ("con.txt", "text/plain", "_con.txt"),
        ("notes. ", "", "notes"),
        ("", "image/png", "file.png"),
        (None, "", "file"),
        ("photo", "image/jpeg", "photo.jpg"),
        (f"{PRIVATE_PREFIX}x.png", "", "x.png"),
        ("line\nbreak\x00.txt", "", "linebreak.txt"),
    ],
)
def test_a_received_file_keeps_its_name_where_it_can(sent, mime, kept):
    assert inbound_file_name(sent, mime) == kept


def test_every_received_name_is_a_valid_media_id(media: Path):
    for sent in ("../x", ".", "..", "...", "a/../b", "\\\\server\\share\\f.bin", " . ", "日本語.stl"):
        name = inbound_file_name(sent, "")
        (media / name).write_bytes(b"x")
        path, error, _status = resolve_media_id(name, media)
        assert path == (media / name).resolve(), (sent, name, error)


def test_a_long_name_is_shortened_and_keeps_its_type():
    name = inbound_file_name("x" * 400 + ".step", "")
    assert len(name) <= MAX_NAME_CHARS
    assert name.endswith(".step")


def test_an_inline_file_is_saved_under_the_name_it_was_sent_with(media: Path):
    paths = save_attachments([{"fileName": "model.stl", "mimeType": "", "content": _b64(b"solid x")}], media)

    assert paths == [str(media / "model.stl")]
    assert (media / "model.stl").read_bytes() == b"solid x"


def test_a_second_file_of_the_same_name_never_replaces_the_first(media: Path):
    first = save_attachments([{"fileName": "model.stl", "content": _b64(b"first")}], media)
    second = save_attachments([{"fileName": "model.stl", "content": _b64(b"second")}], media)

    assert Path(first[0]).read_bytes() == b"first"
    assert Path(second[0]).read_bytes() == b"second"
    assert Path(second[0]).name.startswith("model-") and Path(second[0]).suffix == ".stl"


def test_line_wrapped_base64_is_taken(media: Path):
    data = bytes(range(256)) * 4
    wrapped = "\n".join(_b64(data)[i:i + 76] for i in range(0, len(_b64(data)), 76))

    paths = save_attachments([{"fileName": "blob.bin", "content": wrapped}], media)

    assert Path(paths[0]).read_bytes() == data


def test_damaged_data_refuses_the_file_by_name(media: Path):
    with pytest.raises(InboundFileError) as refused:
        save_attachments([{"fileName": "scan.pdf", "content": "not base64 at all!"}], media)

    assert refused.value.name == "scan.pdf"
    assert "scan.pdf" in str(refused.value)
    assert not [p for p in media.iterdir() if not p.name.startswith(".")]


def test_a_file_over_the_cap_refuses_the_file_by_name(media: Path):
    with pytest.raises(InboundFileError) as refused:
        save_attachments([{"fileName": "big.mov", "content": _b64(b"x" * 64)}], media, max_bytes=32)

    assert refused.value.name == "big.mov"


def test_the_gateway_refuses_an_oversized_file_instead_of_dropping_it(media: Path, monkeypatch: pytest.MonkeyPatch):
    from flowly.gateway import server

    monkeypatch.setattr(server, "_MAX_ATTACHMENT_BYTES", 8)
    with pytest.raises(InboundFileError):
        server._save_attachments([{"fileName": "big.bin", "content": _b64(b"x" * 16)}], media)


def test_an_entry_without_a_file_is_not_a_file(media: Path):
    assert save_attachments([{"fileName": "nothing"}, "not a dict"], media) == []  # type: ignore[list-item]


def test_an_uploaded_file_stays_an_address(media: Path):
    url = "https://cdn.example.test/u/s/c/photo.png"
    assert save_attachments([{"cdnUrl": url, "fileName": "photo.png"}], media) == [url]
