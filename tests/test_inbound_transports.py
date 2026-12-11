"""What each transport does with a file the person sent (relay and direct gateway).

Written against the transports' own ``_save_attachments`` so it runs on code
from before ``flowly.media.inbound`` too: there a file lost its name and a file
that could not be taken vanished without a word.
"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


@pytest.fixture
def media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))
    directory = tmp_path / "home" / "media"
    directory.mkdir(parents=True)
    return directory


def _save(transport: str):
    if transport == "gateway":
        from flowly.gateway.server import _save_attachments
    else:
        from flowly.channels.web import _save_attachments
    return _save_attachments


@pytest.mark.parametrize("transport", ["gateway", "relay"])
def test_a_sent_file_keeps_its_name(media: Path, transport: str):
    paths = _save(transport)([{"fileName": "kulaklik-askisi.stl", "content": _b64(b"solid")}], media)

    assert [Path(p).name for p in paths] == ["kulaklik-askisi.stl"]


@pytest.mark.parametrize("transport", ["gateway", "relay"])
def test_a_damaged_file_is_refused_by_name_not_dropped(media: Path, transport: str):
    with pytest.raises(Exception, match="scan.pdf"):
        _save(transport)([{"fileName": "scan.pdf", "content": "%%% not base64 %%%"}], media)


def test_the_gateway_refuses_a_file_over_its_cap_by_name(media: Path, monkeypatch: pytest.MonkeyPatch):
    from flowly.gateway import server

    monkeypatch.setattr(server, "_MAX_ATTACHMENT_BYTES", 8)
    with pytest.raises(Exception, match="big.bin"):
        server._save_attachments([{"fileName": "big.bin", "content": _b64(b"x" * 16)}], media)
