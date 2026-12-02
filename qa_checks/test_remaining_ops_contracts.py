"""先生画面の起動、Windows ホットスポットへの切替、OS 初回設定の運用契約。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import webbrowser
from pathlib import Path

import pytest

from server.main import _open_teacher_page_when_ready
from server.network import InterfaceAddress, select_address
from tests.integration.test_first_run import powershell
from tests.integration.test_network_advertising import render_qr_text, run_startup, write_config


ROOT = Path(__file__).resolve().parents[1]
WINDOWS = pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell の初期設定")
README = ROOT / "README.md"


class _Readiness:
    def __init__(self, ready: bool = False) -> None:
        self.ready = ready


def test_ops03_teacher_page_never_opens_before_pipeline_is_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OPS-03: 待機上限へ達しても、未準備の画面を開かない。"""
    pipeline = _Readiness()
    opened: list[str] = []

    async def no_wait(_: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    monkeypatch.setattr(webbrowser, "open", opened.append)

    asyncio.run(_open_teacher_page_when_ready(pipeline, "http://127.0.0.1/teacher"))

    assert opened == [], "pipeline.ready=False のまま先生ページが開かれた"


@pytest.mark.parametrize("ready_after", [3, 600])
def test_ops03_teacher_page_opens_once_when_pipeline_becomes_ready(
    monkeypatch: pytest.MonkeyPatch, ready_after: int,
) -> None:
    """OPS-03: ready遷移後は対象URLを1回だけ開く。"""
    pipeline = _Readiness()
    opened: list[str] = []
    sleeps = 0

    async def become_ready(_: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps == ready_after:
            pipeline.ready = True

    monkeypatch.setattr(asyncio, "sleep", become_ready)
    monkeypatch.setattr(webbrowser, "open", opened.append)

    url = "http://127.0.0.1/teacher"
    asyncio.run(_open_teacher_page_when_ready(pipeline, url))

    assert sleeps == ready_after
    assert opened == [url]


WFD = r"{5d624f94-8850-40c3-a3fa-a4fd2080baf3}\vwifimp_wfd\fixture"


def windows_inventory(
    *, states="'On'", bound_state="On", pnp_id=WFD, up=True, second=False, second_ip=True,
    host_ip="192.168.137.1", host_guid="7a3fdb32-0ac1-4611-99cb-917200492b75",
):
    """標準ユーザーの CIM と WinRT の応答を渡し、製品の IPv4 列挙を実行する。"""
    script = r"""
    class FixtureNetwork {
        static [object[]] GetHostNames() {
            $adapter = [pscustomobject]@{NetworkAdapterId=[guid]$global:hostGuid}
            return @([pscustomobject]@{Type='Ipv4'; CanonicalName=$global:hostIp;
                IPInformation=[pscustomobject]@{NetworkAdapter=$adapter}})
        }
        static [object[]] GetConnectionProfiles() {
            $connections = foreach ($state in (& $global:states)) {
                $connection = [pscustomobject]@{TetheringOperationalState=$state}
                $connection | Add-Member ScriptMethod GetNetworkConnectivityLevel { 'LocalAccess' }
                $connection
            }
            return @($connections)
        }
    }
    class FixtureTethering {
        static [object] CreateFromConnectionProfile([object]$connection) { return $connection }
        static [object] CreateFromConnectionProfile([object]$connection, [object]$adapter) {
            if ($connection.TetheringOperationalState -ne 'On' -or $null -eq $adapter.NetworkAdapterId) {
                throw 'Not the active connection / private adapter'
            }
            return [pscustomobject]@{TetheringOperationalState=$global:boundState}
        }
    }
    function Get-NetAdapter {
        [pscustomobject]@{ifIndex=1; HardwareInterface=$true; Status='Up'}
        [pscustomobject]@{ifIndex=2; Virtual=$true; Status=$hotspotStatus; PnPDeviceID=$pnp;
            InterfaceGuid='7a3fdb32-0ac1-4611-99cb-917200492b75'}
        if ($second) { [pscustomobject]@{ifIndex=3; Virtual=$true; Status='Up'; PnPDeviceID=$pnp} }
    }
    function Get-NetIPAddress {
        [pscustomobject]@{InterfaceIndex=1; InterfaceAlias='Wi-Fi'; IPAddress='192.168.1.34';
            AddressState='Preferred'}
        [pscustomobject]@{InterfaceIndex=2; InterfaceAlias='ローカル エリア接続* 10';
            IPAddress='192.168.137.1'; AddressState='Preferred'}
        if ($second -and $secondIp) { [pscustomobject]@{InterfaceIndex=3; InterfaceAlias='Wi-Fi Direct 2';
            IPAddress='10.42.0.1'; AddressState='Preferred'} }
    }
    function New-Object($ComObject) {
        throw [UnauthorizedAccessException]::new('Standard user cannot enumerate ICS connections')
    }
    """
    result = powershell(
        f"$pnp='{pnp_id}'; $second=${str(second).lower()}; $secondIp=${str(second_ip).lower()}; "
        f"$global:hostIp='{host_ip}'; $global:hostGuid='{host_guid}'; "
        f"$global:states={{ {states} }}; $global:boundState='{bound_state}'; "
        f"$hotspotStatus='{'Up' if up else 'Disconnected'}'; {script}; "
        f"& '{ROOT / 'scripts/network_interfaces.ps1'}' -NetworkInformationType FixtureNetwork -TetheringManagerType FixtureTethering"
    )
    assert result.returncode == 0, result.stderr
    return [InterfaceAddress(**item) for item in json.loads(result.stdout)]


@WINDOWS
def test_ops13_restart_after_hotspot_switch_publishes_new_hotspot_ip(tmp_path, monkeypatch, capsys):
    """旧 Wi-Fi を残して再起動し、先生 API・画面の URL と QR が共有側に変わる。"""
    config = write_config(tmp_path, None)
    for state, ip in [("'Off'", "192.168.1.34"), ("'Off', 'On'", "192.168.137.1")]:
        inventory = windows_inventory(states=state)
        monkeypatch.setattr("server.network.list_addresses", lambda: inventory)
        startup, served = run_startup(monkeypatch, capsys, config)
        assert served.get("status") == 200, startup
        info = served["body"]
        url = f"http://{ip}:8000/?code={info['code']}"
        assert info["join_url"] == url
        assert f"生徒用URL  : {url}" in startup
        assert render_qr_text(info) == {"qr": url, "url": url}


@WINDOWS
@pytest.mark.parametrize("args", [
    {"states": "'Unknown'"}, {"states": "'Off', 'InTransition'"}, {"states": ""},
    {"states": "throw 'WinRT unavailable'"}, {"second": True},
    {"second": True, "second_ip": False}, {"states": "'InTransition'", "up": False},
    {"up": False}, {"pnp_id": r"ROOT\VMWARE\0001"},
    {"bound_state": "Off"}, {"bound_state": "Unknown"}, {"bound_state": "InTransition"},
    {"host_ip": "192.168.1.34"}, {"host_guid": "af7dd934-be74-4d97-8873-15bc2ac6793c"},
])
def test_ops13_uncertain_or_missing_hotspot_requires_selection(args):
    addresses = windows_inventory(**args)
    with pytest.raises(ValueError, match="選択"):
        select_address(addresses)
    assert select_address(addresses, "192.168.1.34").ip == "192.168.1.34"


@WINDOWS
def test_ops13_explicit_ip_duplicate_ip_and_ordinary_virtual_adapters():
    verified = windows_inventory()
    assert select_address(verified, "192.168.1.34").ip == "192.168.1.34"
    with pytest.raises(ValueError, match="選択"):
        select_address([*verified, InterfaceAddress("VPN", "192.168.137.1", True, "virtual")])
    for states in ("'Off'", "throw 'WinRT unavailable'"):
        ordinary = windows_inventory(states=states, pnp_id=r"ROOT\VMWARE\0001")
        assert select_address(ordinary).ip == "192.168.1.34"


def run_os_setup(root, mode, mock_os, *, admin=True):
    """実 setup と実配布初回を隔離したフォルダから実行し、(マーカー, 出力) を返す。"""
    scripts = root / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    for script in ("os_setup.ps1", "first_run_admin.ps1", "launcher.ps1"):
        shutil.copy2(ROOT / "scripts" / script, scripts)
    if mode == "development":
        shutil.copy2(ROOT / "setup.ps1", root)
        marker = root / ".venv/.setup-complete"
        python_path = root / ".venv/Scripts/python.exe"
        python_path.parent.mkdir(parents=True, exist_ok=True)
        python_path.touch()
        # 製品のスクリプトをそのまま呼び、権限判定と外部 Python の実行先だけ固定する。
        driver = (
            r"""
            function cmd { 'Python 3.12.0' }
            function Invoke-TestPython {
                $global:LASTEXITCODE = 0
                if ($args[0] -eq '-c') { '18080 18443' }
            }
            $null = Set-PSBreakpoint -Variable venvPy -Mode Read -Action {
                Set-Variable -Name venvPy -Scope 1 -Value 'Invoke-TestPython'
            }
            """
            + "$null = Set-PSBreakpoint -Variable isAdmin -Mode Read -Action { "
            + f"Set-Variable -Name isAdmin -Scope 1 -Value ${str(admin).lower()} }}; "
            + f"& '{root / 'setup.ps1'}'; exit $LASTEXITCODE"
        )
    else:
        marker = root / "data/.first-run-complete"
        installer = root / "vc_redist.x64.exe"
        installer.touch()
        log = root / "data/first-run.log"
        driver = f"""
            function Start-Process {{ [pscustomobject]@{{ExitCode=0}} }}
            . '{scripts / "launcher.ps1"}'
            $elevate = {{
                & '{scripts / "first_run_admin.ps1"}' -HttpPort 18080 -HttpsPort 18443 `
                    -VcRedist '{installer}' -LogPath '{log}'
                $LASTEXITCODE
            }}
            $status = Invoke-FirstRun -Marker '{marker}' -CertFile '{root / "cert.pem"}' `
                -LogPath '{log}' -HttpPort 18080 -HttpsPort 18443 -Elevate $elevate -MakeCert {{ 0 }}
            if ($status -ne 'completed') {{ exit 1 }}
        """
    result = powershell(mock_os + "\n" + driver)
    return marker, result


MOCK_OS = r"""
function Get-NetFirewallRule { [CmdletBinding()] param($DisplayName, $PolicyStore)
    [pscustomobject]@{ DisplayName=$DisplayName; Enabled='True'; Direction='Inbound'; Action='Allow' }
}
function Get-NetFirewallPortFilter { [CmdletBinding()] param([Parameter(ValueFromPipeline)]$Rule)
    process { [pscustomobject]@{Protocol='TCP'; LocalPort=$Rule.DisplayName.Split(' ')[-1]} }
}
function New-NetFirewallRule { throw 'unexpected new firewall rule' }
function powercfg { Write-Host "POWER $($args[1])"; $global:LASTEXITCODE = 0 }
"""


@WINDOWS
@pytest.mark.parametrize("mode", ["development", "distribution"])
@pytest.mark.parametrize("setting", ["standby-timeout-ac", "hibernate-timeout-ac"])
@pytest.mark.parametrize("failure", ["exit", "throw"])
def test_ops14_powercfg_failures_prevent_setup_completion_marker(tmp_path, mode, setting, failure):
    fail = "$global:LASTEXITCODE = 31" if failure == "exit" else "throw 'test policy error'"
    commands = MOCK_OS + f"""
    function powercfg {{
        Write-Host "POWER $($args[1])"
        $global:LASTEXITCODE = 0
        if ($args[1] -eq '{setting}') {{ {fail} }}
    }}
    """
    marker, result = run_os_setup(tmp_path, mode, commands)
    assert result.returncode != 0, result.stdout
    assert not marker.exists()
    assert "POWER standby-timeout-ac" in result.stdout
    assert "POWER hibernate-timeout-ac" in result.stdout
    assert setting in (result.stdout + result.stderr).split(f"POWER {setting}", 1)[1]


@WINDOWS
@pytest.mark.parametrize("mode", ["development", "distribution"])
@pytest.mark.parametrize("valid, invalid", [
    ("Enabled='True'", "Enabled='False'"),
    ("Direction='Inbound'", "Direction='Outbound'"),
    ("Action='Allow'", "Action='Block'"),
    ("Protocol='TCP'", "Protocol='UDP'"),
    ("LocalPort=$Rule.DisplayName.Split(' ')[-1]", "LocalPort='8000'"),
])
def test_ops14_existing_firewall_rule_is_revalidated_before_accepting_it(
    tmp_path, mode, valid, invalid,
):
    marker, result = run_os_setup(tmp_path, mode, MOCK_OS.replace(valid, invalid))
    assert result.returncode != 0, result.stdout
    assert not marker.exists()
    assert "LinguaBridge TCP 18080" in result.stdout + result.stderr


@WINDOWS
@pytest.mark.parametrize("mode", ["development", "distribution"])
def test_ops14_correct_existing_rules_allow_retry(tmp_path, mode):
    if mode == "development":
        # setup.ps1 を明示的にやり直す場合は、前回の成功マーカーも失効する。
        previous, first = run_os_setup(tmp_path, mode, MOCK_OS)
        assert first.returncode == 0 and previous.is_file()
    marker, failed = run_os_setup(tmp_path, mode, MOCK_OS.replace("Protocol='TCP'", "Protocol='UDP'"))
    assert failed.returncode != 0
    assert not marker.exists()
    marker, success = run_os_setup(tmp_path, mode, MOCK_OS)
    assert success.returncode == 0, success.stdout + success.stderr
    assert marker.is_file()


@WINDOWS
def test_ops14_non_admin_development_setup_skips_os_settings_and_completes(tmp_path):
    mock_os = MOCK_OS + "function Get-NetFirewallRule { throw 'unexpected firewall access' }"
    marker, result = run_os_setup(tmp_path, "development", mock_os, admin=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.is_file()
    assert "管理者権限がありません。ファイアウォール許可とスリープ無効化はスキップされます。" in result.stdout
    assert "POWER " not in result.stdout


def test_ops14_non_admin_docs_include_concrete_firewall_and_power_steps() -> None:
    """OPS-14: 非管理者に、後で実行できる具体的な手動手順を渡す。"""
    readme = README.read_text(encoding="utf-8")
    required_steps = {
        "New-NetFirewallRule": "受信TCPポートの許可コマンド",
        "powercfg /change standby-timeout-ac 0": "AC時スリープ無効化",
        "powercfg /change hibernate-timeout-ac 0": "AC時休止無効化",
    }
    missing = [
        description
        for command, description in required_steps.items()
        if command not in readme
    ]

    assert missing == [], f"非管理者向けの具体的な手動手順が不足: {missing}"
