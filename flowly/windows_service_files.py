"""The text files Flowly's Windows background service is made of, in the
encodings Windows itself reads them in.

* The supervisor ``.vbs`` is read by Windows Script Host, which takes a file
  without a byte-order mark as the system's ANSI code page and a file with a
  UTF-16LE BOM as Unicode. Core wrote it as UTF-8 without a BOM until 4.1, so
  on a profile like ``C:\\Users\\Eray Türk`` WSH read ``Ã¼`` for ``ü``: the
  gateway's interpreter path, ``FLOWLY_HOME`` and the working directory named
  folders that do not exist, and the service never started. It is written as
  UTF-16LE with a BOM now, and read back in whichever of the two it is in.
* The Startup-folder ``.cmd`` (the no-admin fallback) is read by cmd.exe in
  the console's OEM code page, which no single encoding Python can pick here
  matches for every machine. It names the supervisor through
  ``%USERPROFILE%``, which cmd.exe expands as Unicode, so the file itself is
  ASCII whatever the profile's name.
"""
from __future__ import annotations

import codecs
import os
import re
from collections.abc import Mapping
from pathlib import Path, PureWindowsPath


def read_script(path: Path, *, errors: str = "strict") -> str:
    """A service script's text: UTF-16 with a BOM (Core 4.1+), else UTF-8 (written before)."""
    data = path.read_bytes()
    if data.startswith(codecs.BOM_UTF16_LE) or data.startswith(codecs.BOM_UTF16_BE):
        return data.decode("utf-16", errors=errors)
    if data.startswith(codecs.BOM_UTF8):
        return data[len(codecs.BOM_UTF8):].decode("utf-8", errors=errors)
    return data.decode("utf-8", errors=errors)


def write_script(path: Path, text: str) -> None:
    """Writes a supervisor script the way Windows Script Host reads Unicode: UTF-16LE with a BOM.

    Line ends are written as given (the supervisor uses CRLF).
    """
    path.write_bytes(codecs.BOM_UTF16_LE + text.encode("utf-16-le"))


def script_misread_by_windows(path: Path) -> bool:
    """True for a supervisor Core wrote before 4.1 that Windows Script Host cannot read as
    written: no BOM, and bytes outside ASCII (a UTF-8 path like ``C:\\Users\\Eray Türk``)."""
    try:
        data = path.read_bytes()
    except OSError:
        return False
    if data.startswith(codecs.BOM_UTF16_LE) or data.startswith(codecs.BOM_UTF16_BE):
        return False
    return any(byte >= 0x80 for byte in data)


def _cmd_literal(text: str) -> str:
    # In a batch file `%` starts a variable; `%%` is a literal one.
    return text.replace("%", "%%")


def startup_launcher_text(vbs_path: Path, home: Path) -> str:
    """The Startup-folder ``.cmd`` that starts the supervisor at logon, in ASCII.

    Raises ValueError when the supervisor's path cannot be written in ASCII even
    through ``%USERPROFILE%`` (it lives under the profile, so only a non-ASCII
    service label could cause that).
    """
    vbs = PureWindowsPath(str(vbs_path))
    profile = PureWindowsPath(str(home))
    try:
        relative = vbs.relative_to(profile)
    except ValueError:
        target = _cmd_literal(str(vbs))
    else:
        target = "%USERPROFILE%\\" + _cmd_literal(str(relative))
    if not target.isascii():
        raise ValueError(f"The supervisor's path cannot be written to a Startup-folder launcher: {vbs}")
    return f'@echo off\r\nstart "" wscript.exe "{target}"\r\n'


_CMD_VARIABLE = re.compile(r"%%|%([^%\r\n]+)%")


def launcher_vbs_path(content: str, environ: Mapping[str, str] | None = None) -> Path | None:
    """The supervisor a Startup-folder ``.cmd`` starts, with its ``%VARIABLES%`` expanded.

    Reads both the ASCII launcher above and the literal path older Cores wrote.
    """
    match = re.search(r"wscript(?:\.exe)?\s+\"([^\"]+\.vbs)\"", content, re.IGNORECASE)
    if match is None:
        return None
    env = os.environ if environ is None else environ
    lowered = {key.upper(): value for key, value in env.items()}

    def expand(variable: re.Match[str]) -> str:
        if variable.group(1) is None:
            return "%"
        return lowered.get(variable.group(1).upper(), variable.group(0))

    return Path(_CMD_VARIABLE.sub(expand, match.group(1)))
