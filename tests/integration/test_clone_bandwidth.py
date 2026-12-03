"""Exercise the clone CLI through the rsync command boundary."""

import shlex
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from kvm_clone.cli import cli
from kvm_clone.libvirt_wrapper import LibvirtWrapper
from kvm_clone.models import DiskInfo, VMState
from kvm_clone.transport import SSHTransport


@pytest.mark.parametrize(
    ("limit", "default_limit", "expected"),
    [(None, None, None), (None, "40M", "40M"), ("100M", "40M", "100M")],
)
def test_clone_passes_rate_to_rsync(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    limit: str | None,
    default_limit: str | None,
    expected: str | None,
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        f'default_bandwidth_limit: "{default_limit}"\n' if default_limit else "{}\n"
    )
    execute = AsyncMock(return_value=("", "", 0))

    @asynccontextmanager
    async def connect(
        transport: SSHTransport, host: str
    ) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(host=host, execute_command=execute)

    monkeypatch.setattr(SSHTransport, "connect", connect)
    monkeypatch.setattr(
        LibvirtWrapper,
        "vm_exists",
        AsyncMock(side_effect=[True, False]),
    )
    monkeypatch.setattr(
        LibvirtWrapper,
        "get_vm_info",
        AsyncMock(
            return_value=SimpleNamespace(
                state=VMState.STOPPED,
                memory=1024,
                disks=[DiskInfo("/images/disk.qcow2", 100, "qcow2", "vda")],
            )
        ),
    )
    monkeypatch.setattr(
        LibvirtWrapper,
        "get_host_resources",
        AsyncMock(
            return_value=SimpleNamespace(available_memory=2048, available_disk=1000)
        ),
    )
    monkeypatch.setattr(
        LibvirtWrapper,
        "clone_vm_definition",
        AsyncMock(return_value="<domain><name>guest_clone</name></domain>"),
    )
    monkeypatch.setattr(LibvirtWrapper, "create_vm_from_xml", AsyncMock())
    args = ["--config", str(config), "clone", "source", "target", "guest"]
    if limit is not None:
        args.extend(["--bandwidth-limit", limit])
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, (result.output, result.exception)
    execute.assert_awaited_once()
    command = shlex.split(execute.await_args.args[0])
    assert command[0] == "rsync"
    if expected is None:
        assert "--bwlimit" not in command
    else:
        assert command[command.index("--bwlimit") + 1] == expected


def test_clone_rejects_invalid_rate_before_connecting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("{}\n")
    connect = AsyncMock()
    monkeypatch.setattr(SSHTransport, "connect", connect)
    result = CliRunner().invoke(
        cli,
        [
            "--config",
            str(config),
            "clone",
            "source",
            "target",
            "guest",
            "--dry-run",
            "--bandwidth-limit",
            "invalid",
        ],
    )
    assert result.exit_code == 1
    assert "Invalid bandwidth limit format" in result.output
    connect.assert_not_called()
