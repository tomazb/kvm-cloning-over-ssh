"""Run staged clone through its real CLI using local filesystem fixtures."""

import asyncio
import re
import shlex
import shutil
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner, Result

from kvm_clone.cli import cli
from kvm_clone.libvirt_wrapper import LibvirtWrapper
from kvm_clone.models import VMState
from kvm_clone.transport import SSHTransport


class CloneFixture:
    def __init__(self, path: Path):
        self.pool = path / "pool"
        self.pool.mkdir()
        self.source = path / "source"
        self.source.mkdir()
        self.disks = [self.source / "disk 1.raw", self.source / "disk 2.raw"]
        for index, disk in enumerate(self.disks):
            disk.write_bytes(bytes([65 + index]) * (2048 + index))

        self.config = path / "config.yaml"
        self.config.write_text("{}\n")
        self.available = 2**30
        self.fail_once: str | None = None
        self.corrupt_copy = False
        self.receiver_active = False
        self.fail_before_define = False
        self.lose_define_reply = False
        self.copies: list[str] = []
        self.destination: SimpleNamespace | None = None
        self.definitions = 0
        self.attached_cdrom: str | None = None
        self.vm_name = "guest"
        self.defined_xml: str | None = None
        self.interfaces: list[tuple[str, str, str | None]] = []
        self.networks: dict[str, tuple[bool, tuple[str, ...]]] = {"default": (True, ())}
        self.bridges: set[str] = set()

    async def execute(self, command: str) -> tuple[str, str, int]:
        return await asyncio.to_thread(self._execute, command)

    def _execute(self, command: str) -> tuple[str, str, int]:
        argv = shlex.split(command)
        if argv[0] == "df":
            assert argv[-1] == str(self.pool)
            return f"Avail\n{self.available}\n", "", 0
        if argv[0] == "findmnt":
            return "xfs\n", "", 0
        if argv[0] == "sync":
            return "", "", 0
        if argv[0] == "test" and "/sys/fs/selinux/enforce" in argv:
            return "", "", 1
        if (
            argv[0] == "test"
            and len(argv) >= 3
            and argv[1] == "-d"
            and argv[2].startswith("/sys/class/net/")
            and argv[2].endswith("/bridge")
        ):
            bridge = argv[2].removeprefix("/sys/class/net/").removesuffix("/bridge")
            return "", "", 0 if bridge in self.bridges else 1
        if argv[0] == "virsh":
            action = argv[3]
            if action == "net-info":
                net_name = argv[argv.index("--network") + 1]
                if net_name not in self.networks:
                    return "", f"error: Network not found: {net_name}", 1
                active, _ = self.networks[net_name]
                return f"Name: {net_name}\nActive: {'yes' if active else 'no'}\n", "", 0
            if action == "net-dumpxml":
                net_name = argv[argv.index("--network") + 1]
                if net_name not in self.networks:
                    return "", f"error: Network not found: {net_name}", 1
                _, portgroups = self.networks[net_name]
                pg_xml = "".join(f"<portgroup name='{pg}'/>" for pg in portgroups)
                return f"<network><name>{net_name}</name>{pg_xml}</network>", "", 0
        if argv[0] == "rsync":
            disk = Path(argv[-2])
            destination = Path(argv[-1].removeprefix("target:"))
            assert destination.parent.parent == self.pool
            assert "--partial-dir=.rsync-partial" in argv
            receiver = next(flag for flag in argv if flag.startswith("--rsync-path="))
            receiver_argv = shlex.split(receiver.split("=", 1)[1])
            assert receiver_argv[-1] == "rsync"
            assert ".data.lock" in receiver
            Path(receiver_argv[-2]).touch()
            self.copies.append(disk.name)
            if self.fail_once == disk.name:
                self.fail_once = None
                return "", "connection closed", 1
            if self.corrupt_copy:
                destination.write_bytes(b"X" * disk.stat().st_size)
            else:
                shutil.copyfile(disk, destination)
            return "", "", 0
        if argv[0] == "umask":
            Path(argv[-1]).write_text(argv[-3])
            return "", "", 0
        if "||" in argv:
            split = argv.index("||")
            present = subprocess.run(argv[:split], check=False).returncode == 0
            linked = subprocess.run(argv[split + 1 :], check=False).returncode == 0
            return "", "", 0 if present or linked else 1
        result = subprocess.run(argv, capture_output=True, text=True, check=False)
        return result.stdout, result.stderr, result.returncode

    def disk_xml(self) -> str:
        target_name = f"{self.vm_name}_clone"
        xml = ET.fromstring(f"<domain><name>{target_name}</name><devices /></domain>")
        devices = xml.find("devices")
        assert devices is not None
        for path in self.disks:
            disk = ET.SubElement(devices, "disk", type="file", device="disk")
            ET.SubElement(disk, "driver", type="raw")
            ET.SubElement(disk, "source", file=str(path))
        if self.attached_cdrom is not None:
            cdrom = ET.SubElement(devices, "disk", type="file", device="cdrom")
            ET.SubElement(cdrom, "driver", type="raw")
            ET.SubElement(cdrom, "source", file=self.attached_cdrom)
            ET.SubElement(cdrom, "target", dev="sda", bus="sata")
            ET.SubElement(cdrom, "readonly")
        for idx, (kind, src_name, portgroup) in enumerate(self.interfaces):
            iface = ET.SubElement(devices, "interface", type=kind)
            ET.SubElement(iface, "mac", address=f"52:54:00:11:22:{idx + 10:02x}")
            src_attrib = {kind: src_name}
            if portgroup and kind == "network":
                src_attrib["portgroup"] = portgroup
            ET.SubElement(iface, "source", **src_attrib)
        return ET.tostring(xml, encoding="unicode")

    async def define(self, _conn: SimpleNamespace, definition: str) -> None:
        self.definitions += 1
        if self.fail_before_define:
            self.fail_before_define = False
            raise OSError("libvirt connection closed before definition")
        self.defined_xml = definition
        xml = ET.fromstring(definition)
        disks = [
            SimpleNamespace(path=d.attrib["file"])
            for d in xml.findall("./devices/disk/source")
        ]
        assert [Path(d.path).read_bytes() for d in disks] == [
            d.read_bytes() for d in self.disks
        ]
        self.destination = SimpleNamespace(uuid=xml.findtext("uuid"), disks=disks)
        if self.lose_define_reply:
            self.lose_define_reply = False
            raise OSError("libvirt connection closed after definition")

    def invoke(self, *args: str) -> Result:
        return CliRunner().invoke(
            cli,
            [
                "--config",
                str(self.config),
                "clone",
                "source",
                "target",
                self.vm_name,
                *args,
            ],
        )

    def operation(self, result: Result) -> str:
        match = re.search(r"Clone operation ID: ([a-f0-9-]+)", result.output)
        assert match is not None, result.output
        return match.group(1)


@pytest.fixture
def clone_fixture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> CloneFixture:
    fixture = CloneFixture(tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        "kvm_clone.clone_storage.DEFAULT_DISK_POOL_PATH", str(fixture.pool)
    )

    @asynccontextmanager
    async def exclusive_lock(path: str) -> AsyncIterator[None]:
        assert Path(path).parent == fixture.pool
        if fixture.receiver_active and path.endswith(".data.lock"):
            raise OSError("receiver still active")
        yield

    @asynccontextmanager
    async def connect(
        _transport: SSHTransport, host: str
    ) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(
            host=host,
            port=22,
            username=None,
            execute_command=fixture.execute,
            exclusive_file_lock=exclusive_lock,
        )

    async def vm_info(
        _wrapper: LibvirtWrapper, conn: SimpleNamespace, _name: str
    ) -> SimpleNamespace:
        if conn.host == "source":
            return SimpleNamespace(uuid="source-guest-id", state=VMState.STOPPED)
        assert fixture.destination is not None
        return fixture.destination

    async def vm_exists(
        _wrapper: LibvirtWrapper, _conn: SimpleNamespace, _name: str
    ) -> bool:
        return fixture.destination is not None

    monkeypatch.setattr(SSHTransport, "connect", connect)
    monkeypatch.setattr(LibvirtWrapper, "get_vm_info", vm_info)
    monkeypatch.setattr(LibvirtWrapper, "vm_exists", vm_exists)
    monkeypatch.setattr(
        LibvirtWrapper,
        "clone_vm_definition",
        AsyncMock(side_effect=lambda *_args, **_kwargs: fixture.disk_xml()),
    )
    monkeypatch.setattr(
        LibvirtWrapper, "create_vm_from_xml", AsyncMock(side_effect=fixture.define)
    )
    return fixture


def test_staged_preflight_checks_actual_pool_without_writing(
    clone_fixture: CloneFixture,
) -> None:
    result = clone_fixture.invoke("--staged", "--dry-run")
    assert result.exit_code == 0, (result.output, result.exception)
    assert not list(clone_fixture.pool.iterdir())
    clone_fixture.available = 1
    result = clone_fixture.invoke("--staged", "--dry-run")
    assert result.exit_code == 1
    assert "Insufficient space" in result.output
    assert not list(clone_fixture.pool.iterdir())
    assert not clone_fixture.copies


def test_resume_keeps_verified_disks_and_defines_after_publish(
    clone_fixture: CloneFixture,
) -> None:
    clone_fixture.fail_once = clone_fixture.disks[1].name
    first = clone_fixture.invoke("--staged")
    assert first.exit_code == 1
    operation = clone_fixture.operation(first)
    stage = clone_fixture.pool / f".kvm-clone-{operation}"
    assert (stage / ".kvm-clone.json").exists()
    assert not (clone_fixture.pool / "guest_clone").exists()
    assert clone_fixture.definitions == 0

    rejected = clone_fixture.invoke("--resume", operation, "--preserve-mac")
    assert rejected.exit_code == 1
    assert "does not match the saved plan" in rejected.output

    resumed = clone_fixture.invoke("--resume", operation)
    assert resumed.exit_code == 0, (resumed.output, resumed.exception)
    assert not stage.exists()
    assert clone_fixture.copies == ["disk 1.raw", "disk 2.raw", "disk 2.raw"]
    assert clone_fixture.definitions == 1
    assert clone_fixture.destination is not None
    assert clone_fixture.destination.uuid == operation


@pytest.mark.parametrize("reply_lost", [False, True])
def test_resume_after_publish_does_not_transfer_again(
    clone_fixture: CloneFixture, reply_lost: bool
) -> None:
    clone_fixture.lose_define_reply = reply_lost
    clone_fixture.fail_before_define = not reply_lost
    first = clone_fixture.invoke("--staged")
    assert first.exit_code == 1
    assert (clone_fixture.pool / "guest_clone").is_dir()
    second = clone_fixture.invoke("--resume", clone_fixture.operation(first))
    assert second.exit_code == 0, (second.output, second.exception)
    assert clone_fixture.copies == ["disk 1.raw", "disk 2.raw"]
    assert clone_fixture.definitions == (1 if reply_lost else 2)


def test_failed_checksum_leaves_only_staging(clone_fixture: CloneFixture) -> None:
    clone_fixture.corrupt_copy = True
    result = clone_fixture.invoke("--staged")
    assert result.exit_code == 1
    assert "failed SHA-256 verification" in result.output
    assert not (clone_fixture.pool / "guest_clone").exists()
    assert clone_fixture.definitions == 0


def test_receiver_lock_blocks_publish_until_transfer_exits(
    clone_fixture: CloneFixture,
) -> None:
    clone_fixture.receiver_active = True
    result = clone_fixture.invoke("--staged")
    assert result.exit_code == 1
    assert "receiver still active" in result.output
    assert not (clone_fixture.pool / "guest_clone").exists()

    clone_fixture.receiver_active = False
    result = clone_fixture.invoke("--resume", clone_fixture.operation(result))
    assert result.exit_code == 0, (result.output, result.exception)
    assert clone_fixture.copies == ["disk 1.raw", "disk 2.raw"]


def test_unrelated_destination_is_left_intact(clone_fixture: CloneFixture) -> None:
    clone_fixture.destination = SimpleNamespace(uuid="another-guest", disks=[])
    final = clone_fixture.pool / "guest_clone"
    final.mkdir()
    existing = final / "existing.raw"
    existing.write_bytes(b"another guest's storage")

    result = clone_fixture.invoke("--staged")
    assert result.exit_code == 1
    assert existing.read_bytes() == b"another guest's storage"
    assert not clone_fixture.copies
    assert clone_fixture.definitions == 0


@pytest.mark.asyncio
async def test_remote_lock_releases_its_channel_on_error() -> None:
    from kvm_clone.transport import SSHConnection

    connection = SSHConnection("target")
    connection.client = MagicMock()
    session = connection.client
    stdin, stdout = MagicMock(), MagicMock()
    stdout.readline.return_value = "locked\n"
    session.exec_command.return_value = (stdin, stdout, MagicMock())

    with pytest.raises(RuntimeError, match="copy failed"):
        async with connection.exclusive_file_lock("/storage/example.lock"):
            raise RuntimeError("copy failed")

    assert shlex.split(session.exec_command.call_args.args[0])[:4] == [
        "flock",
        "--nonblock",
        "--",
        "/storage/example.lock",
    ]
    stdout.channel.close.assert_called_once()
    stdin.close.assert_called_once()


def test_staged_rejects_network_config(
    clone_fixture: CloneFixture, tmp_path: Path
) -> None:
    network_config = tmp_path / "net.yaml"
    network_config.write_text("bridges: {}\n")
    result = clone_fixture.invoke("--staged", "--network-config", str(network_config))
    assert result.exit_code == 1
    assert "Staged clones do not support custom network_config" in result.output
    assert not list(clone_fixture.pool.iterdir())
    assert not clone_fixture.copies


def test_invalid_resume_id_does_not_emit_operation_id(
    clone_fixture: CloneFixture,
) -> None:
    result = clone_fixture.invoke("--resume", "not-a-uuid")
    assert result.exit_code == 1
    assert "Resume requires a valid clone operation ID" in result.output
    assert "Clone operation ID:" not in result.output


def test_staged_clone_removes_receiver_lock_after_publish(
    clone_fixture: CloneFixture,
) -> None:
    result = clone_fixture.invoke("--staged")
    assert result.exit_code == 0, (result.output, result.exception)
    assert not list(clone_fixture.pool.glob("*.data.lock"))
    assert not (clone_fixture.pool / "guest_clone" / ".kvm-clone.json.tmp").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target_user", "expect_remote"),
    [("writer", True), ("reader", False)],
)
async def test_stage_disk_uses_remote_receiver_when_ssh_accounts_differ(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    target_user: str,
    expect_remote: bool,
) -> None:
    from kvm_clone.clone_storage import CloneDisk, stage_disk
    from kvm_clone.transport import SSHConnection

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    (ssh_dir / "config").write_text(
        "Host target_alias\n"
        "    HostName same.example.test\n"
        "    Port 22\n"
        f"    User {target_user}\n"
    )
    stamp = "2026-01-01 00:00:00 +0000"
    commands: list[str] = []

    async def execute(command: str) -> tuple[str, str, int]:
        commands.append(command)
        if command.startswith("stat "):
            return f"8180 1024 1 {stamp}\n", "", 0
        return "", "", 0

    source = SSHConnection("same.example.test", port=22, username="reader")
    target = SSHConnection("same.example.test", port=22, username=target_user)
    monkeypatch.setattr(source, "execute_command", execute)
    disk = CloneDisk("/source/disk.raw", "disk-1-disk.raw", 1024, stamp)
    transport = SSHTransport()
    try:
        await stage_disk(
            transport,
            source,
            target,
            "target_alias",
            disk,
            "/pool/.kvm-clone-op",
            "/pool/.kvm-clone-op.data.lock",
            None,
        )
    finally:
        await transport.close_all()

    rsync_cmd = shlex.split(commands[-1])
    if expect_remote:
        assert "rsync" == rsync_cmd[0]
        assert "-e" in rsync_cmd
        assert any(arg.startswith("--rsync-path=") for arg in rsync_cmd)
        assert (
            rsync_cmd[-1]
            == f"{target_user}@same.example.test:/pool/.kvm-clone-op/disk-1-disk.raw"
        )
    else:
        assert rsync_cmd[0] == "flock"
        assert "-e" not in rsync_cmd
        assert not any(arg.startswith("--rsync-path=") for arg in rsync_cmd)


def test_staged_clone_accepts_dotted_vm_name(clone_fixture: CloneFixture) -> None:
    clone_fixture.vm_name = "rhel9.6-template"
    result = clone_fixture.invoke("--staged")
    assert result.exit_code == 0, (result.output, result.exception)
    assert (clone_fixture.pool / "rhel9.6-template_clone").is_dir()
    assert clone_fixture.defined_xml is not None
    assert ET.fromstring(clone_fixture.defined_xml).findtext("name") == (
        "rhel9.6-template_clone"
    )


def test_staged_eject_cdrom_skips_missing_iso_and_enforces_resume_plan(
    clone_fixture: CloneFixture,
) -> None:
    clone_fixture.attached_cdrom = "/var/lib/libvirt/ISOs/missing.iso"

    rejected = clone_fixture.invoke("--staged", "--dry-run")
    assert rejected.exit_code == 1
    assert not clone_fixture.copies

    clone_fixture.fail_once = clone_fixture.disks[1].name
    first = clone_fixture.invoke("--staged", "--eject-cdrom")
    assert first.exit_code == 1
    operation = clone_fixture.operation(first)

    # Use an existing ISO path on source so plan mismatch reaches manifest check cleanly.
    iso = clone_fixture.source / "installer.iso"
    iso.write_bytes(b"ISO")
    clone_fixture.attached_cdrom = str(iso)
    mismatch = clone_fixture.invoke("--resume", operation)
    assert mismatch.exit_code == 1
    assert "does not match the saved plan" in mismatch.output

    clone_fixture.attached_cdrom = "/var/lib/libvirt/ISOs/missing.iso"
    resumed = clone_fixture.invoke("--resume", operation, "--eject-cdrom")
    assert resumed.exit_code == 0, (resumed.output, resumed.exception)
    assert clone_fixture.defined_xml is not None
    cdroms = [
        disk
        for disk in ET.fromstring(clone_fixture.defined_xml).findall("./devices/disk")
        if disk.get("device") == "cdrom"
    ]
    assert len(cdroms) == 1
    assert cdroms[0].find("source") is None


@pytest.mark.asyncio
async def test_non_staged_clone_eject_cdrom_skips_iso_transfer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime

    from kvm_clone.client import KVMCloneClient
    from kvm_clone.models import DiskInfo, NetworkInfo, ResourceInfo, VMInfo

    source_xml = """<domain type="kvm">
      <name>guest_clone</name>
      <devices>
        <disk type="file" device="disk">
          <driver name="qemu" type="qcow2"/>
          <source file="/var/lib/libvirt/images/guest.qcow2"/>
          <target dev="vda" bus="virtio"/>
        </disk>
        <disk type="file" device="cdrom">
          <driver name="qemu" type="raw"/>
          <source file="/var/lib/libvirt/ISOs/installer.iso"/>
          <target dev="sda" bus="sata"/>
          <readonly/>
        </disk>
      </devices>
    </domain>"""

    vm_info = VMInfo(
        name="guest",
        uuid="source-uuid",
        state=VMState.STOPPED,
        memory=2048,
        vcpus=2,
        disks=[
            DiskInfo(
                path="/var/lib/libvirt/images/guest.qcow2",
                size=10 * 1024**3,
                format="qcow2",
                target="vda",
                device="disk",
            ),
            DiskInfo(
                path="/var/lib/libvirt/ISOs/installer.iso",
                size=14 * 1024**3,
                format="raw",
                target="sda",
                device="cdrom",
            ),
        ],
        networks=[
            NetworkInfo(
                interface="eth0", mac_address="52:54:00:11:22:33", network="default"
            )
        ],
        host="source",
        created=datetime.now(),
        last_modified=datetime.now(),
    )

    @asynccontextmanager
    async def fake_connect(
        _self: SSHTransport, host: str
    ) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(host=host, port=22, username=None)

    defined_xmls: list[str] = []
    transferred_paths: list[str] = []

    async def fake_transfer(
        _self: object,
        _source_host: str,
        _dest_host: str,
        source_path: str,
        new_vm_name: str,
        *_args: object,
        **_kwargs: object,
    ) -> str:
        transferred_paths.append(source_path)
        return f"/var/lib/libvirt/images/{new_vm_name}.qcow2"

    async def fake_define(
        _self: LibvirtWrapper, _conn: SimpleNamespace, xml: str
    ) -> None:
        defined_xmls.append(xml)

    async def fake_vm_exists(
        _self: LibvirtWrapper, conn: SimpleNamespace, _name: str
    ) -> bool:
        return conn.host == "source"

    monkeypatch.setattr(SSHTransport, "connect", fake_connect)
    monkeypatch.setattr(LibvirtWrapper, "vm_exists", fake_vm_exists)
    monkeypatch.setattr(LibvirtWrapper, "get_vm_info", AsyncMock(return_value=vm_info))
    monkeypatch.setattr(
        LibvirtWrapper,
        "get_host_resources",
        AsyncMock(
            return_value=ResourceInfo(8192, 4096, 12 * 1024**3, 12 * 1024**3, 8, 10.0)
        ),
    )
    monkeypatch.setattr(
        LibvirtWrapper, "clone_vm_definition", AsyncMock(return_value=source_xml)
    )
    monkeypatch.setattr(LibvirtWrapper, "create_vm_from_xml", fake_define)

    from kvm_clone.cloner import VMCloner

    monkeypatch.setattr(VMCloner, "_transfer_disk_image", fake_transfer)

    async with KVMCloneClient() as client:
        result = await client.clone_vm("source", "target", "guest", eject_cdrom=True)

    assert result.success, result.error
    assert transferred_paths == ["/var/lib/libvirt/images/guest.qcow2"]
    assert result.bytes_transferred == 10 * 1024**3
    assert len(defined_xmls) == 1
    root = ET.fromstring(defined_xmls[0])
    disks = root.findall("./devices/disk")
    assert (
        disks[0].find("source").get("file")
        == "/var/lib/libvirt/images/guest_clone.qcow2"
    )
    assert disks[1].get("device") == "cdrom"
    assert disks[1].find("source") is None


def test_staged_network_mappings_default_and_resume_validation(
    clone_fixture: CloneFixture,
) -> None:
    clone_fixture.interfaces = [
        ("bridge", "infrabr0", None),
        ("network", "pfsenselan", "vlan10"),
        ("bridge", "serversbr0", None),
    ]
    clone_fixture.networks = {"default": (True, ())}
    clone_fixture.bridges = {"br0"}

    # Missing target bridge fails preflight before copying disks.
    missing_bridge = clone_fixture.invoke(
        "--staged",
        "--dry-run",
        "--map-network",
        "pfsenselan=bridge:missingbr",
    )
    assert missing_bridge.exit_code == 1
    assert "Linux bridge 'missingbr' is unavailable" in missing_bridge.output
    assert not clone_fixture.copies

    # Inactive target network fails preflight before copying disks.
    clone_fixture.networks = {"default": (False, ())}
    inactive_net = clone_fixture.invoke(
        "--staged",
        "--dry-run",
        "--map-bridge",
        "infrabr0=network:default",
    )
    assert inactive_net.exit_code == 1
    assert "network 'default' is inactive" in inactive_net.output
    assert not clone_fixture.copies

    # Valid cross-type explicit mappings + fallback --default-network + --resume check.
    clone_fixture.networks = {"default": (True, ())}
    clone_fixture.fail_once = clone_fixture.disks[1].name
    first = clone_fixture.invoke(
        "--staged",
        "--map-bridge",
        "infrabr0=network:default",
        "--map-network",
        "pfsenselan=bridge:br0",
        "--default-network",
        "default",
    )
    assert first.exit_code == 1
    operation = clone_fixture.operation(first)

    mismatch = clone_fixture.invoke(
        "--resume",
        operation,
        "--map-bridge",
        "infrabr0=network:default",
        "--map-network",
        "pfsenselan=bridge:br0",
    )
    assert mismatch.exit_code == 1
    assert "does not match the saved plan" in mismatch.output

    resumed = clone_fixture.invoke(
        "--resume",
        operation,
        "--map-bridge",
        "infrabr0=network:default",
        "--map-network",
        "pfsenselan=bridge:br0",
        "--default-network",
        "default",
    )
    assert resumed.exit_code == 0, (resumed.output, resumed.exception)
    assert clone_fixture.defined_xml is not None
    dest_nics = ET.fromstring(clone_fixture.defined_xml).findall("./devices/interface")
    assert [(nic.get("type"), nic.find("source").attrib) for nic in dest_nics] == [
        ("network", {"network": "default"}),
        ("bridge", {"bridge": "br0"}),
        ("network", {"network": "default"}),
    ]


@pytest.mark.asyncio
async def test_non_staged_clone_rewrites_network_mappings_and_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime

    from kvm_clone.client import KVMCloneClient
    from kvm_clone.models import DiskInfo, NetworkInfo, ResourceInfo, VMInfo

    source_xml = """<domain type="kvm">
      <name>guest_clone</name>
      <devices>
        <disk type="file" device="disk">
          <driver name="qemu" type="qcow2"/>
          <source file="/var/lib/libvirt/images/guest.qcow2"/>
          <target dev="vda" bus="virtio"/>
        </disk>
        <interface type="bridge">
          <mac address="52:54:00:11:22:33"/>
          <source bridge="infrabr0"/>
          <model type="virtio"/>
        </interface>
        <interface type="network">
          <mac address="52:54:00:11:22:44"/>
          <source network="pfsenselan" portgroup="vlan10"/>
          <model type="virtio"/>
        </interface>
      </devices>
    </domain>"""

    vm_info = VMInfo(
        name="guest",
        uuid="source-uuid",
        state=VMState.STOPPED,
        memory=2048,
        vcpus=2,
        disks=[
            DiskInfo(
                path="/var/lib/libvirt/images/guest.qcow2",
                size=10 * 1024**3,
                format="qcow2",
                target="vda",
                device="disk",
            ),
        ],
        networks=[
            NetworkInfo(
                interface="eth0", mac_address="52:54:00:11:22:33", network="infrabr0"
            )
        ],
        host="source",
        created=datetime.now(),
        last_modified=datetime.now(),
    )

    @asynccontextmanager
    async def fake_connect(
        _self: SSHTransport, host: str
    ) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(host=host, port=22, username=None)

    defined_xmls: list[str] = []

    async def fake_transfer(
        _self: object,
        _source_host: str,
        _dest_host: str,
        _source_path: str,
        new_vm_name: str,
        *_args: object,
        **_kwargs: object,
    ) -> str:
        return f"/var/lib/libvirt/images/{new_vm_name}.qcow2"

    async def fake_define(
        _self: LibvirtWrapper, _conn: SimpleNamespace, xml: str
    ) -> None:
        defined_xmls.append(xml)

    async def fake_vm_exists(
        _self: LibvirtWrapper, conn: SimpleNamespace, _name: str
    ) -> bool:
        return conn.host == "source"

    monkeypatch.setattr(SSHTransport, "connect", fake_connect)
    monkeypatch.setattr(LibvirtWrapper, "vm_exists", fake_vm_exists)
    monkeypatch.setattr(LibvirtWrapper, "get_vm_info", AsyncMock(return_value=vm_info))
    monkeypatch.setattr(
        LibvirtWrapper,
        "get_host_resources",
        AsyncMock(
            return_value=ResourceInfo(8192, 4096, 12 * 1024**3, 12 * 1024**3, 8, 10.0)
        ),
    )
    monkeypatch.setattr(
        LibvirtWrapper, "clone_vm_definition", AsyncMock(return_value=source_xml)
    )
    monkeypatch.setattr(LibvirtWrapper, "create_vm_from_xml", fake_define)

    from kvm_clone.cloner import VMCloner

    monkeypatch.setattr(VMCloner, "_transfer_disk_image", fake_transfer)

    async with KVMCloneClient() as client:
        result = await client.clone_vm(
            "source",
            "target",
            "guest",
            network_mappings={("bridge", "infrabr0"): ("network", "default")},
            default_network="bridge:br0",
        )

    assert result.success, result.error
    assert len(defined_xmls) == 1
    dest_nics = ET.fromstring(defined_xmls[0]).findall("./devices/interface")
    assert [(nic.get("type"), nic.find("source").attrib) for nic in dest_nics] == [
        ("network", {"network": "default"}),
        ("bridge", {"bridge": "br0"}),
    ]
