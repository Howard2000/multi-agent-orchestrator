import pytest

from orch.audit_rules import kill_by_name


@pytest.mark.parametrize("command", [
    "taskkill /IM python.exe",
    "TASKKILL.EXE /F -Im python.exe",
    "Stop-Process -Name python",
    "STOP-PROCESS -ProcessName:python",
    "Get-Process python | Stop-Process -Force",
    "Get-Process -Name python | Where-Object Enabled | Stop-Process",
    "pkill -f python",
    "/usr/bin/killall python",
    """wmic process where "name='python.exe'" delete""",
    "WMIC PROCESS WHERE Name = 'python.exe' CALL TERMINATE",
    r"""& 'C:\Program Files\PowerShell\7\pwsh.exe' -Command "Get-Process 'python' | Stop-Process" """,
    "echo done && taskkill /im python.exe",
])
def test_kill_by_name(command: str) -> None:
    assert kill_by_name(command)


@pytest.mark.parametrize("command", [
    "taskkill /PID 123 /F",
    "Stop-Process -Id 123",
    "Get-Process -Id 123 | Stop-Process",
    "Get-Process | Stop-Process",
    "Get-Process python; Get-Process -Id 123 | Stop-Process",
    "Get-Process python; Stop-Process -Id 123",
    """wmic process where "processid=123" call terminate""",
    """wmic process where "name='python.exe'" get processid""",
    "echo 'taskkill /IM python.exe; killall python'",
    "echo pkill",
])
def test_other_commands(command: str) -> None:
    assert not kill_by_name(command)
