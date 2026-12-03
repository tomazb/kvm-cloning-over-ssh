"""Verify the SSH endpoints used by Paramiko, libvirt and rsync."""

import shlex
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

from kvm_clone.libvirt_wrapper import LibvirtWrapper
from kvm_clone.transport import SSHTransport


@pytest.fixture
def ssh_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    identity = ssh / "transfer_key"
    identity.touch(mode=0o600)
    (ssh / "config").write_text(
        f"Host storage_target\n"
        "    HostName storage.example.test\n"
        "    Port 2222\n"
        "    User operator\n"
        f"    IdentityFile {identity}\n"
    )
    return identity


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_key", [False, True])
async def test_controller_connections_use_alias_settings(
    ssh_files: Path, monkeypatch: pytest.MonkeyPatch, explicit_key: bool
) -> None:
    override = ssh_files.with_name("override key")
    override.touch(mode=0o600)
    client = MagicMock()
    monkeypatch.setattr("kvm_clone.transport.paramiko.SSHClient", lambda: client)
    libvirt_open = MagicMock()
    monkeypatch.setattr("kvm_clone.libvirt_wrapper.libvirt.open", libvirt_open)
    transport = SSHTransport(key_path=str(override) if explicit_key else None)
    try:
        async with transport.connect("storage_target") as conn:
            await LibvirtWrapper().connect_to_host(conn)
        kwargs = client.connect.call_args.kwargs
        assert kwargs["hostname"] == "storage.example.test"
        assert kwargs["port"] == 2222
        assert kwargs["username"] == "operator"
        assert kwargs["key_filename"] == (
            str(override) if explicit_key else [str(ssh_files)]
        )
        client.set_missing_host_key_policy.assert_called_once()

        uri = urlsplit(libvirt_open.call_args.args[0])
        assert (uri.hostname, uri.username, uri.port) == (
            "storage_target",
            "operator",
            2222,
        )
        query = parse_qs(uri.query)
        assert query["no_tty"] == ["1"]
        assert query.get("keyfile") == ([str(override)] if explicit_key else None)
    finally:
        await transport.close_all()


@pytest.mark.asyncio
async def test_rsync_uses_resolved_receiver_with_strict_host_keys(
    ssh_files: Path,
) -> None:
    transport = SSHTransport(key_path=str(ssh_files))
    try:
        endpoint = transport.resolve_host("storage_target", 22, "alternate")
        assert (endpoint.port, endpoint.username) == (22, "alternate")
        command = shlex.split(
            transport.build_rsync_command(
                "/source disk", "/target disk", "storage_target"
            )
        )
        shell = shlex.split(command[command.index("-e") + 1])
        assert shell[0] == "ssh"
        assert "StrictHostKeyChecking=yes" in shell
        assert "BatchMode=yes" in shell
        assert "HostName=storage.example.test" in shell
        assert shell[shell.index("-p") + 1] == "2222"
        assert "--secluded-args" in command
        assert command[-2:] == [
            "/source disk",
            "operator@storage.example.test:/target disk",
        ]
        assert str(ssh_files) not in shell
    finally:
        await transport.close_all()
