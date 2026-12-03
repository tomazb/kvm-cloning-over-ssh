"""Verify the SSH endpoints used by Paramiko, libvirt and rsync."""

import shlex
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import paramiko
import pytest

from kvm_clone.libvirt_wrapper import LibvirtWrapper
from kvm_clone.security import SSHSecurity
from kvm_clone.sync import VMSynchronizer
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
        assert "-s" in command
        assert command[-2:] == [
            "/source disk",
            "operator@storage.example.test:/target disk",
        ]
        assert str(ssh_files) not in shell
    finally:
        await transport.close_all()


@pytest.mark.asyncio
async def test_session_trust_is_scoped_to_the_requested_alias(
    ssh_files: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SSHSecurity, "_policy", None)
    SSHSecurity.add_trusted_host("storage_target")
    client = MagicMock()
    monkeypatch.setattr("kvm_clone.transport.paramiko.SSHClient", lambda: client)
    transport = SSHTransport()
    key_name = "[storage.example.test]:2222"
    key = MagicMock(spec=paramiko.PKey)
    key.get_name.return_value = "ssh-rsa"
    try:
        async with transport.connect("storage_target"):
            policy = client.set_missing_host_key_policy.call_args.args[0]
            policy.missing_host_key(client, key_name, key)
            with pytest.raises(paramiko.SSHException, match="not found"):
                SSHSecurity.get_known_hosts_policy().missing_host_key(
                    client, key_name, key
                )
            known = MagicMock(spec=paramiko.PKey)
            known.get_name.return_value = "ssh-rsa"
            policy._host_keys.add(key_name, "ssh-rsa", known)
            with pytest.raises(paramiko.SSHException, match="Host key mismatch"):
                policy.missing_host_key(client, key_name, key)
    finally:
        await transport.close_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["storage_target", "2001:db8::8"])
@pytest.mark.parametrize("vm_name", ["guest", "rhel9.6-template"])
async def test_checkpoint_accepts_the_sync_endpoint(
    host: str, vm_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = SSHTransport()
    execute = AsyncMock(return_value=("", "", 0))

    @asynccontextmanager
    async def connect(endpoint: str) -> AsyncIterator[SimpleNamespace]:
        assert endpoint == host
        yield SimpleNamespace(execute_command=execute)

    monkeypatch.setattr(transport, "connect", connect)
    try:
        await VMSynchronizer(transport, LibvirtWrapper())._create_checkpoint(
            host, vm_name
        )
        cmd = shlex.split(execute.await_args.args[0])
        assert cmd[:3] == ["virsh", "snapshot-create-as", vm_name]
        assert cmd[3].startswith(f"{vm_name}_sync_checkpoint_")
    finally:
        await transport.close_all()
