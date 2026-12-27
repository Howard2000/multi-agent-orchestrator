import io
import os
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from orch import confirm


@pytest.mark.parametrize("kind", ["null", "pipe", "closed", "missing"])
def test_redirected_input(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with open(os.devnull, encoding="utf-8") as devnull:
        reader, writer = os.pipe()
        with os.fdopen(reader, encoding="utf-8") as pipe, os.fdopen(writer, "w", encoding="utf-8") as output:
            output.write("T1\n")
            output.flush()
            if kind == "closed":
                devnull.close()
            stream = pipe if kind == "pipe" else None if kind == "missing" else devnull
            monkeypatch.setattr(sys, "stdin", stream)
            assert not confirm._is_console(stream)
            monkeypatch.setattr("builtins.input", Mock(side_effect=AssertionError("must not prompt")))
            with pytest.raises(confirm.ConfirmationError, match="mintty"):
                confirm.require_person("Approve? ", "T1")


def test_redirected_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    check = confirm._is_console
    monkeypatch.setattr(confirm, "_is_console", lambda stream: stream is sys.stdin or check(stream))
    with (tmp_path / "out").open("w", encoding="utf-8") as out:
        monkeypatch.setattr(sys, "stdout", out)
        with pytest.raises(confirm.ConfirmationError, match="output"):
            confirm.require_person("Approve? ", "T1")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows console handles")
def test_windows_console(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ctypes
    import msvcrt

    mode = Mock(return_value=1)
    monkeypatch.setattr(ctypes.windll.kernel32, "GetConsoleMode", mode)
    with (tmp_path / "in").open("w+", encoding="utf-8") as stdin, (tmp_path / "out").open("w", encoding="utf-8") as out:
        stdin.write("T1\n")
        stdin.seek(0)
        monkeypatch.setattr(sys, "stdin", stdin)
        monkeypatch.setattr(sys, "stdout", out)
        confirm.require_person("Approve? ", "T1")
        assert [call.args[0].value for call in mode.call_args_list] == [
            msvcrt.get_osfhandle(stream.fileno()) for stream in (stdin, out)
        ]


@pytest.mark.parametrize("text", ["", "\n", "t1\n", " T1\n", "T1 \n", "wrong\nT1\n"])
def test_wrong_answer_or_eof(text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))
    monkeypatch.setattr(confirm, "_is_console", lambda stream: True)
    with pytest.raises(confirm.Declined):
        confirm.require_person("Approve? ", "T1")


def test_exact_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("T1\n"))
    monkeypatch.setattr(confirm, "_is_console", lambda stream: True)
    confirm.require_person("Approve? ", "T1")
