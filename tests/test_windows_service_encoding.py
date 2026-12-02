"""The Windows service under a profile whose name is not ASCII.

Core wrote the supervisor ``.vbs`` and the Startup-folder ``.cmd`` as UTF-8.
Windows Script Host reads a script without a byte-order mark in the ANSI code
page and cmd.exe reads a batch file in the OEM one, so under
``C:\\Users\\Eray Türk`` every path in them named a folder that does not exist
(``TÃ¼rk``) and the service never started. These tests read the files the way
Windows does.
"""

from __future__ import annotations

import codecs
import io
import subprocess
import sys
from pathlib import Path, PurePath, PureWindowsPath
from types import SimpleNamespace

import pytest
from rich.console import Console

from flowly import windows_service_files
from flowly.cli import service_cmd
from flowly.diagnostics.checks import _service_command_and_home
from flowly.integrations import gateway_autostart

LABEL = "ai.flowly.gateway"
PORT = 19877


def as_windows_script_host_reads(data: bytes) -> str:
    """WSH: Unicode with a UTF-16LE BOM, otherwise the ANSI code page (1254 on a Turkish system)."""
    if data.startswith(codecs.BOM_UTF16_LE):
        return data[2:].decode("utf-16-le")
    return data.decode("cp1254", errors="replace")


def as_cmd_reads(data: bytes) -> str:
    """cmd.exe reads a batch file in the console's OEM code page (857 on a Turkish system)."""
    return data.decode("cp857", errors="replace")


@pytest.fixture
def turkish_profile(tmp_path, monkeypatch):
    profile = tmp_path / "Eray Türk"
    service_dir = profile / "AppData" / "Local" / "flowly"
    service_dir.mkdir(parents=True)
    xml = service_dir / f"{LABEL}.xml"
    home = profile / ".flowly"

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: profile))
    monkeypatch.setenv("FLOWLY_HOME", str(home))
    monkeypatch.setenv("APPDATA", str(profile / "AppData" / "Roaming"))
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setattr(service_cmd, "console", Console(file=io.StringIO(), force_terminal=False, color_system=None))
    monkeypatch.setattr(service_cmd.platform, "system", lambda: "Windows")
    monkeypatch.setattr(service_cmd, "_service_paths", lambda _label: (None, None, xml))
    monkeypatch.setattr(service_cmd, "_provider_configured", lambda: True)
    program = str(profile / "AppData" / "Local" / "Programs" / "Flowly" / "python.exe")
    monkeypatch.setattr(service_cmd, "_resolve_flowly_exec_argv", lambda: [program, "-m", "flowly"])
    monkeypatch.setattr(service_cmd, "_get_log_dir", lambda: tmp_path / "logs")
    monkeypatch.setattr(service_cmd, "_detect_public_ip", lambda: "")
    monkeypatch.setattr(service_cmd, "_is_windows_admin", lambda: False)
    monkeypatch.setattr(service_cmd, "_require_service_health", lambda port, *, manager, timeout=0: None)

    from flowly.config import loader

    config = SimpleNamespace(gateway=SimpleNamespace(host="127.0.0.1", token="", port=PORT))
    monkeypatch.setattr(loader, "load_config", lambda: config)
    monkeypatch.setattr(loader, "save_config", lambda _config: None)
    return SimpleNamespace(profile=profile, xml=xml, vbs=xml.with_suffix(".vbs"), home=home, program=program)


def _install() -> None:
    service_cmd.service_install(
        label=LABEL, port=PORT, verbose=False, start=True, force=False,
        persona="", cwd="", host="", remote=False, token="",
    )


def test_the_supervisor_names_the_profile_as_windows_script_host_reads_it(turkish_profile, monkeypatch):
    monkeypatch.setattr(service_cmd.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(service_cmd, "_run_cmd", lambda args, check=True: subprocess.CompletedProcess(args, 0, "", ""))

    _install()

    script = as_windows_script_host_reads(turkish_profile.vbs.read_bytes())
    assert f'env.Item("FLOWLY_HOME") = "{turkish_profile.home}"' in script
    assert turkish_profile.program in script
    assert "Ã" not in script
    # Core and the doctor read it back the same.
    argv, home = _service_command_and_home(turkish_profile.xml, "Windows")
    assert home == str(turkish_profile.home)
    assert argv[0] == turkish_profile.program
    assert service_cmd._extract_port_from_win_xml(turkish_profile.xml) == PORT


def test_the_startup_launcher_names_the_supervisor_as_cmd_reads_it(turkish_profile, monkeypatch):
    # No admin: Task Scheduler refuses, and the Startup-folder launcher is installed instead.
    monkeypatch.setattr(service_cmd.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 1, "", "Access is denied"))
    monkeypatch.setattr(service_cmd.subprocess, "Popen", lambda *a, **k: None)

    _install()

    data = service_cmd._windows_startup_launcher(LABEL).read_bytes()
    assert data.isascii()
    launched = windows_service_files.launcher_vbs_path(as_cmd_reads(data), {"USERPROFILE": str(turkish_profile.profile)})
    assert PureWindowsPath(str(launched)) == PureWindowsPath(str(turkish_profile.vbs))


def test_a_supervisor_from_before_is_still_read_and_converted_when_rewritten(tmp_path, monkeypatch):
    xml = tmp_path / f"{LABEL}.xml"
    vbs = xml.with_suffix(".vbs")
    command = subprocess.list2cmdline([r"C:\Users\Eray Türk\python.exe", "gateway", "--token", "s3cret", "--port", "18790", "--wait-for-provider"])
    old = 'env.Item("FLOWLY_HOME") = "C:\\Users\\Eray Türk\\.flowly"\r\nDo\r\n  sh.Run "' + command.replace('"', '""') + '", 0, True\r\nLoop\r\n'
    vbs.write_bytes(old.encode("utf-8"))  # what Core wrote before 4.1
    monkeypatch.setattr(service_cmd.platform, "system", lambda: "Windows")
    monkeypatch.setattr(service_cmd, "_service_paths", lambda _label: (None, None, xml))

    assert windows_service_files.script_misread_by_windows(vbs) is True
    assert service_cmd._extract_port_from_win_xml(xml) == 18790
    assert service_cmd._service_waits_for_provider(LABEL) is True

    assert service_cmd._drop_baked_token(LABEL) is True
    data = vbs.read_bytes()
    assert data.startswith(codecs.BOM_UTF16_LE)
    assert "s3cret" not in windows_service_files.read_script(vbs)
    assert "C:\\Users\\Eray Türk\\.flowly" in as_windows_script_host_reads(data)
    assert windows_service_files.script_misread_by_windows(vbs) is False
    assert service_cmd._service_waits_for_provider(LABEL) is True


def test_an_ascii_supervisor_from_before_is_not_misread():
    assert windows_service_files.script_misread_by_windows(Path("/nonexistent/x.vbs")) is False


def test_an_ascii_supervisor_from_before_works_as_is(tmp_path):
    vbs = tmp_path / "a.vbs"
    vbs.write_bytes(b'sh.Run "C:\\Users\\eray\\python.exe gateway", 0, True\r\n')
    assert windows_service_files.script_misread_by_windows(vbs) is False
    windows_service_files.write_script(vbs, "sh.Run 1\r\n")
    assert windows_service_files.script_misread_by_windows(vbs) is False


def test_autostart_installs_again_over_a_misread_supervisor(tmp_path, monkeypatch):
    xml = tmp_path / f"{LABEL}.xml"
    xml.write_text("<Task/>", encoding="utf-16")
    vbs = xml.with_suffix(".vbs")
    monkeypatch.setattr(service_cmd, "_service_paths", lambda _label: (None, None, xml))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))

    vbs.write_bytes('env.Item("FLOWLY_HOME") = "C:\\Users\\Eray Türk\\.flowly"\r\n'.encode("utf-8"))
    assert gateway_autostart._unit_installed() is False

    windows_service_files.write_script(vbs, 'env.Item("FLOWLY_HOME") = "C:\\Users\\Eray Türk\\.flowly"\r\n')
    assert gateway_autostart._unit_installed() is True


def test_the_launcher_reads_launchers_from_before_and_escapes_percent():
    old = '@echo off\r\nstart "" wscript.exe "C:\\Users\\eray\\AppData\\Local\\flowly\\ai.flowly.gateway.vbs"\r\n'
    assert str(windows_service_files.launcher_vbs_path(old, {})) == str(Path("C:\\Users\\eray\\AppData\\Local\\flowly\\ai.flowly.gateway.vbs"))

    text = windows_service_files.startup_launcher_text(
        PurePath("C:\\Users\\a\\AppData\\Local\\fl%ow\\x.vbs"), PurePath("C:\\Users\\a"))
    assert text == '@echo off\r\nstart "" wscript.exe "%USERPROFILE%\\AppData\\Local\\fl%%ow\\x.vbs"\r\n'
    found = windows_service_files.launcher_vbs_path(text, {"UserProfile": "C:\\Users\\Eray Türk"})
    assert str(found) == str(Path("C:\\Users\\Eray Türk\\AppData\\Local\\fl%ow\\x.vbs"))

    with pytest.raises(ValueError):
        windows_service_files.startup_launcher_text(PurePath("D:\\Türk\\x.vbs"), PurePath("C:\\Users\\a"))
