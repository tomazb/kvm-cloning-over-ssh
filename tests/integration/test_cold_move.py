"""Exercise the CLI and recovery with two disposable host filesystems."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import AsyncMock
from xml.etree import ElementTree as ET

import pytest
from click.testing import CliRunner

from kvm_clone.cli import cli
from kvm_clone.models import SyncResult
from kvm_clone.move_host import Host, MoveError
from kvm_clone.sync import VMSynchronizer

GUEST_ID = "d1f23e94-ac95-4f4e-9ab1-6865dff2d887"
MAC = "52:54:00:12:34:56"
SOURCE_DISKS = ("/disk pool A/guest.raw", "/disk pool B/guest.raw")
POOL = "/var/lib/libvirt/images"
FIRMWARE = "/usr/share/edk2/OVMF_CODE.fd"
NVRAM = "/var/lib/libvirt/nvram/guest.fd"
ORIGINAL_XML = f"""<domain type="kvm">
  <name>guest</name><uuid>{GUEST_ID}</uuid>
  <os><type arch="x86_64" machine="pc-q35-rhel9.4.0">hvm</type></os>
  <devices>
    <disk type="file" device="disk">
      <driver name="qemu" type="raw"/><source file="{SOURCE_DISKS[0]}"/><target dev="vda"/>
    </disk>
    <disk type="file" device="disk">
      <driver name="qemu" type="raw"/><source file="{SOURCE_DISKS[1]}"/><target dev="vdb"/>
    </disk>
    <interface type="bridge"><mac address="{MAC}"/><source bridge="br-source"/></interface>
  </devices>
</domain>"""


@dataclass
class FixtureHost:
    root: Path
    machine_id: str
    domain: str | None = None
    state: str = "shut off"
    autostart: bool = True
    managed_save: str = "no"
    snapshots: str = ""
    checkpoints: str = ""
    capabilities_xml: str = "<domainCapabilities/>"
    rejected_emulators: set[str] = field(default_factory=set)
    rejected_machines: set[str] = field(default_factory=set)
    cpu_compare_error: str | None = None
    networks: dict[str, tuple[bool, tuple[str, ...]]] = field(
        default_factory=lambda: {"default": (True, ())}
    )
    calls: list[tuple[str, ...]] = field(default_factory=list)

    def path(self, remote_path: str) -> Path:
        return self.root / remote_path.lstrip("/")

    def create_file(self, remote_path: str, data: bytes) -> None:
        path = self.path(remote_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def domain_identifiers(xml: str) -> tuple[str | None, str | None]:
    root = ET.fromstring(xml)
    return root.findtext("name"), root.findtext("uuid")


class TwoHosts:
    def __init__(self, path: Path) -> None:
        self.source = FixtureHost(path / "a", "a" * 32, ORIGINAL_XML)
        self.target = FixtureHost(path / "b", "b" * 32)
        self.source.create_file(SOURCE_DISKS[0], b"1" * 4096)
        self.source.create_file(SOURCE_DISKS[1], b"2" * 4096)
        self.source.path("/var/tmp").mkdir(parents=True)
        self.target.path("/var/tmp").mkdir(parents=True)
        self.target.path(POOL).mkdir(parents=True)
        self.target.path("/sys/class/net/br-target/bridge").mkdir(parents=True)
        self.target_has_qemu_img = True
        self.copy_failure: str | None = None
        self.corrupt_file: str | None = None
        self.publish_failure = False
        self.define_ack_lost = False
        self.transfer_identity = self.target.machine_id
        self.receiver_uid = 1000
        self.available = 128 * 1024**2
        self.copies: list[str] = []
        self.runner = CliRunner()

    def move(self, *args: str):
        return self.runner.invoke(
            cli,
            [
                "move",
                "src",
                "dst",
                "guest",
                "--map-bridge",
                "br-source=br-target",
                *args,
            ],
        )

    def recover(self, journal: Path, *args: str):
        return self.runner.invoke(cli, ["move-recover", str(journal), *args])

    def run(
        self,
        endpoint: Host,
        args: tuple[str, ...],
        input_text: str | None,
        allowed: tuple[int, ...],
    ):
        host = {"src": self.source, "dst": self.target}[endpoint.endpoint]
        host.calls.append(args)
        command = args[0]
        if command == "cat":
            assert args == ("cat", "/etc/machine-id")
            return subprocess.CompletedProcess(args, 0, host.machine_id, "")
        if command == "id":
            assert args == ("id", "-u")
            return subprocess.CompletedProcess(args, 0, "1000", "")
        if command == "ssh":
            assert args[-2] in {"dst", "dst-data"}
            if args[-1] == "id -u":
                return subprocess.CompletedProcess(args, 0, str(self.receiver_uid), "")
            assert args[-1] == "cat /etc/machine-id"
            return subprocess.CompletedProcess(args, 0, self.transfer_identity, "")
        if command == "virsh":
            assert args[:3] == ("virsh", "-c", "qemu:///system")
            return subprocess.CompletedProcess(
                args, 0, self.virsh(host, args[3:], input_text), ""
            )
        if command == "findmnt":
            return subprocess.CompletedProcess(args, 0, "xfs", "")
        if command == "realpath":
            requested = host.path(args[-1])
            scoped = requested.resolve(strict=True).relative_to(host.root)
            return subprocess.CompletedProcess(args, 0, "/" + str(scoped), "")
        if command == "df":
            return subprocess.CompletedProcess(
                args, 0, f"Avail\n{self.available}\n", ""
            )
        if args == ("qemu-img", "--version"):
            if host is self.target and not self.target_has_qemu_img:
                raise MoveError("qemu-img is unavailable on the destination")
            return subprocess.CompletedProcess(args, 0, "qemu-img fixture", "")
        if command == "qemu-img" and args[-2] == "qcow2":
            result = subprocess.run(
                [*args[:-1], str(host.path(args[-1]))],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode not in allowed:
                raise MoveError(result.stderr)
            return result
        if command == "qemu-img":
            assert args[1] == "info" and args[-2] == "raw"
            size = host.path(args[-1]).stat().st_size
            return subprocess.CompletedProcess(
                args, 0, json.dumps({"format": "raw", "virtual-size": size}), ""
            )
        if command == "rsync":
            if args[1] == "--version":
                return subprocess.CompletedProcess(args, 0, "rsync fixture", "")
            assert host is self.source
            assert "-sptS" in args and "--partial-dir=.rsync-partial" in args
            src, target = args[-2:]
            remote, path = target.split(":", 1)
            assert remote in {"dst", "dst-data"}
            self.copies.append(src)
            if src == self.copy_failure:
                raise MoveError("injected rsync interruption")
            shutil.copyfile(host.path(src), self.target.path(path))
            if src == self.corrupt_file:
                self.target.path(path).write_bytes(b"x" * host.path(src).stat().st_size)
            return subprocess.CompletedProcess(args, 0, "", "")
        if command == "mv" and self.publish_failure:
            raise MoveError("injected mv failure")
        if command == "sync":
            # Other commands act on real temporary files; no fixture needs syncfs.
            return subprocess.CompletedProcess(args, 0, "", "")
        assert command in {
            "test",
            "stat",
            "sha256sum",
            "readlink",
            "ln",
            "rm",
            "ls",
            "chmod",
            "mkdir",
            "mv",
        }
        argv = [str(host.path(arg)) if arg.startswith("/") else arg for arg in args]
        result = subprocess.run(argv, capture_output=True, text=True, check=False)
        if command == "readlink" and result.returncode == 0:
            # Marker targets are relative operation identifiers.
            assert not result.stdout.startswith("/")
        if result.returncode not in allowed:
            raise MoveError(
                f"{endpoint.endpoint}: {command} exited {result.returncode}: {result.stderr}"
            )
        return result

    def virsh(self, host: FixtureHost, args: tuple[str, ...], xml: str | None) -> str:
        action = args[0]
        if action == "list":
            if host.domain is None:
                return ""
            return domain_identifiers(host.domain)[1] or ""
        if action == "define":
            assert args == ("define", "--validate", "/dev/stdin")
            assert xml is not None
            assert host.domain is None
            if host is self.target:
                assert self.source.domain is None, "two startable copies of the guest"
            host.domain = xml
            host.autostart = False
            if host is self.target and self.define_ack_lost:
                self.define_ack_lost = False
                raise MoveError("connection lost after define")
            return "Domain defined"
        if action == "domcapabilities":
            assert "--machine" in args
            machine = args[args.index("--machine") + 1]
            if machine in host.rejected_machines:
                raise MoveError(f"unsupported machine {machine}")
            if "--emulatorbin" in args:
                emulator = args[args.index("--emulatorbin") + 1]
                if emulator in host.rejected_emulators:
                    raise MoveError(f"missing emulator {emulator}")
            return host.capabilities_xml
        if action == "hypervisor-cpu-compare":
            if host.cpu_compare_error:
                raise MoveError(host.cpu_compare_error)
            return "CPU matches host capabilities"
        if action == "net-info":
            net_name = args[args.index("--network") + 1]
            if net_name not in host.networks:
                raise MoveError(f"Network not found: {net_name}")
            active, _ = host.networks[net_name]
            return f"Name: {net_name}\nActive: {'yes' if active else 'no'}\n"
        if action == "net-dumpxml":
            net_name = args[args.index("--network") + 1]
            if net_name not in host.networks:
                raise MoveError(f"Network not found: {net_name}")
            _, portgroups = host.networks[net_name]
            pg_xml = "".join(f"<portgroup name='{pg}'/>" for pg in portgroups)
            return f"<network><name>{net_name}</name>{pg_xml}</network>"
        assert host.domain is not None
        if action == "dominfo":
            name, uid = domain_identifiers(host.domain)
            return (
                f"Name: {name}\nUUID: {uid}\nPersistent: yes\nState: {host.state}\n"
                f"Autostart: {'enable' if host.autostart else 'disable'}\n"
                f"Managed save: {host.managed_save}\n"
            )
        if action == "dumpxml":
            return host.domain
        if action == "snapshot-list":
            return host.snapshots
        if action == "checkpoint-list":
            return host.checkpoints
        if action == "undefine":
            if ET.fromstring(host.domain).find("./os/nvram") is not None:
                assert "--keep-nvram" in args
            assert host.state == "shut off"
            host.domain = None
            return ""
        if action == "autostart":
            host.autostart = "--disable" not in args
            return ""
        raise AssertionError(f"Unexpected {action}")


@pytest.fixture()
def hosts(monkeypatch, tmp_path):
    pair = TwoHosts(tmp_path)

    def run(host, *args, input_text=None, allowed=(0,), timeout=None):
        return pair.run(host, args, input_text, allowed)

    monkeypatch.setattr(Host, "run", run)
    return pair


@pytest.mark.integration
def test_plan_and_move_preserve_identity_and_uefi(hosts, tmp_path):
    root = ET.fromstring(ORIGINAL_XML)
    os_xml = root.find("os")
    ET.SubElement(os_xml, "loader", readonly="yes", type="pflash").text = FIRMWARE
    ET.SubElement(os_xml, "nvram").text = NVRAM
    hosts.source.domain = ET.tostring(root, encoding="unicode")
    hosts.source.create_file(FIRMWARE, b"firmware")
    hosts.target.create_file(FIRMWARE, b"firmware")
    hosts.source.create_file(NVRAM, b"UEFI variables")

    journal = tmp_path / "move.json"
    result = hosts.runner.invoke(
        cli,
        [
            "--output",
            "json",
            "move",
            "src",
            "dst",
            "guest",
            "--dry-run",
            "--transfer-host",
            "dst-data",
            "--map-bridge",
            "br-source=br-target",
            "--journal",
            str(journal),
        ],
    )
    assert result.exit_code == 0, result.output
    assert not journal.exists()
    assert hosts.source.domain is not None and hosts.target.domain is None
    assert hosts.copies == []
    plan = json.loads(result.stdout)
    assert plan["transfer_host"] == "dst-data"
    assert plan["interfaces"] == [{"mac": MAC, "source": "br-target", "type": "bridge"}]
    assert [Path(file["destination"]).name for file in plan["files"]] == [
        "vda.raw",
        "vdb.raw",
        "nvram.fd",
    ]

    result = hosts.move("--journal", str(journal), "--transfer-host", "dst-data")
    assert result.exit_code == 0, result.output
    assert json.loads(journal.read_text())["phase"] == "complete"
    assert journal.stat().st_mode & 0o777 == 0o600
    assert hosts.source.domain is None
    assert not hosts.target.autostart
    assert hosts.target.state == "shut off"
    dest = ET.fromstring(hosts.target.domain)
    assert domain_identifiers(hosts.target.domain) == ("guest", GUEST_ID)
    assert dest.find("./devices/interface/mac").get("address") == MAC
    assert dest.find("./devices/interface/source").get("bridge") == "br-target"
    dest_paths = [disk.get("file") for disk in dest.findall("./devices/disk/source")]
    assert len(set(dest_paths)) == 2
    for original, moved in zip(SOURCE_DISKS, dest_paths):
        assert (
            hosts.target.path(moved).read_bytes()
            == hosts.source.path(original).read_bytes()
        )
    assert (
        hosts.target.path(dest.findtext("./os/nvram")).read_bytes() == b"UEFI variables"
    )
    assert hosts.source.path(NVRAM).read_bytes() == b"UEFI variables"
    assert list(hosts.source.path("/var/tmp").glob("*")) == []
    assert any(
        call[0] == "rsync" and call[-1].startswith("dst-data:")
        for call in hosts.source.calls
    )


@pytest.mark.integration
@pytest.mark.parametrize(
    ("attribute", "value", "error"),
    [
        ("state", "running", "persistent, shut-off guest"),
        ("managed_save", "yes", "managed-save"),
        ("snapshots", "snap1", "snapshot or checkpoint"),
        ("checkpoints", "check1", "snapshot or checkpoint"),
    ],
)
def test_refuses_unsafe_source_state(hosts, tmp_path, attribute, value, error):
    setattr(hosts.source, attribute, value)
    journal = tmp_path / "move.json"
    result = hosts.move("--journal", str(journal))
    assert result.exit_code == 1
    assert error in result.output
    assert not journal.exists() and hosts.copies == []
    assert hosts.source.domain == ORIGINAL_XML


@pytest.mark.integration
@pytest.mark.parametrize("failure", ["copy", "checksum", "publish"])
def test_failed_transfer_is_resumable(hosts, tmp_path, failure):
    journal = tmp_path / "move.json"
    if failure == "copy":
        hosts.copy_failure = SOURCE_DISKS[1]
    elif failure == "checksum":
        hosts.corrupt_file = SOURCE_DISKS[1]
    else:
        hosts.publish_failure = True
    result = hosts.move("--journal", str(journal))
    assert result.exit_code == 1
    assert str(journal) in result.output
    assert hosts.source.domain is None and hosts.target.domain is None
    assert json.loads(journal.read_text())["phase"] == "fenced"
    hosts.copy_failure = None
    hosts.corrupt_file = None
    hosts.publish_failure = False
    result = hosts.recover(journal)
    assert result.exit_code == 0, result.output
    assert hosts.source.domain is None and hosts.target.domain is not None
    assert json.loads(journal.read_text())["phase"] == "complete"


@pytest.mark.integration
def test_rollback_restores_source_xml_and_autostart(hosts, tmp_path):
    journal = tmp_path / "move.json"
    hosts.copy_failure = SOURCE_DISKS[1]
    assert hosts.move("--journal", str(journal)).exit_code == 1
    result = hosts.recover(journal, "--rollback")
    assert result.exit_code == 0, result.output
    assert hosts.source.domain == ORIGINAL_XML
    assert hosts.source.autostart
    assert hosts.target.domain is None
    assert hosts.recover(journal, "--rollback").exit_code == 0
    assert hosts.recover(journal).exit_code == 1


@pytest.mark.integration
def test_resume_after_destination_define_ack_is_lost(hosts, tmp_path):
    journal = tmp_path / "move.json"
    hosts.define_ack_lost = True
    assert hosts.move("--journal", str(journal)).exit_code == 1
    assert hosts.source.domain is None and hosts.target.domain is not None
    assert json.loads(journal.read_text())["phase"] == "defining"
    copied = hosts.copies.copy()
    result = hosts.recover(journal, "--rollback")
    assert result.exit_code == 1
    assert "Destination definition was attempted" in result.output
    # The destination may have been started out of band after it was defined.
    os_xml = ET.fromstring(hosts.target.domain)
    disk = os_xml.find("./devices/disk/source").get("file")
    hosts.target.path(disk).write_bytes(b"new guest data")
    assert hosts.recover(journal).exit_code == 0
    assert hosts.copies == copied
    assert hosts.target.path(disk).read_bytes() == b"new guest data"


@pytest.mark.integration
@pytest.mark.parametrize(
    "problem",
    [
        "backing",
        "space",
        "existing",
        "wrong_receiver",
        "wrong_receiver_user",
        "root_receiver_user",
        "mac",
    ],
)
def test_preflight_leaves_both_hosts_alone(hosts, tmp_path, problem):
    if problem == "backing":
        root = ET.fromstring(hosts.source.domain)
        ET.SubElement(root.find("./devices/disk"), "backingStore", type="file")
        hosts.source.domain = ET.tostring(root, encoding="unicode")
    elif problem == "space":
        hosts.available = 4096
    elif problem == "existing":
        target_file = hosts.target.path(f"{POOL}/guest-{GUEST_ID}/existing")
        target_file.parent.mkdir()
        target_file.write_text("existing data")
    elif problem == "mac":
        other_xml = ORIGINAL_XML.replace(
            GUEST_ID, "412ec8d4-8b78-43c2-9d4c-e6ef63b16bd9"
        )
        hosts.target.domain = other_xml.replace(
            "<name>guest</name>", "<name>other</name>"
        )
    elif problem == "wrong_receiver_user":
        hosts.receiver_uid = 1001
    elif problem == "root_receiver_user":
        hosts.receiver_uid = 0
    else:
        hosts.transfer_identity = "c" * 32
    xml = hosts.source.domain
    journal = tmp_path / "move.json"
    assert hosts.move("--journal", str(journal)).exit_code == 1
    assert hosts.source.domain == xml and not journal.exists() and not hosts.copies
    if problem == "existing":
        assert target_file.read_text() == "existing data"


@pytest.mark.integration
def test_sync_cli_forwards_default_parallelism(monkeypatch):
    workflow = AsyncMock(
        return_value=SyncResult("operation", True, "guest", "src", "dst", 0.0, 0, 0)
    )
    monkeypatch.setattr(VMSynchronizer, "sync", workflow)
    result = CliRunner().invoke(cli, ["sync", "src", "dst", "guest"])
    assert result.exit_code == 0, result.output
    assert workflow.await_args.kwargs["sync_options"].parallel > 0


@pytest.mark.integration
def test_waits_for_another_destination_cutover(hosts, tmp_path):
    lock = hosts.target.path("/var/tmp/kvm-clone-move-define.lock")
    lock.symlink_to("another-operation")
    journal = tmp_path / "move.json"
    result = hosts.move("--journal", str(journal))
    assert result.exit_code == 1
    assert "another destination cutover is in progress" in result.output
    assert hosts.target.domain is None and lock.is_symlink()
    copied = hosts.copies.copy()
    lock.unlink()
    assert hosts.recover(journal).exit_code == 0
    assert hosts.copies == copied


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("qemu-img") is None, reason="qemu-img is required")
@pytest.mark.parametrize("overlay", [False, True])
def test_actual_qcow2_images_are_inspected_and_checked(hosts, tmp_path, overlay):
    root = ET.fromstring(ORIGINAL_XML)
    first = root.find("./devices/disk")
    path = "/disk pool A/guest.qcow2"
    first.find("source").set("file", path)
    first.find("driver").set("type", "qcow2")
    hosts.source.domain = ET.tostring(root, encoding="unicode")
    original = hosts.source.path(path)
    if overlay:
        base = original.parent / "base.qcow2"
        subprocess.run(
            ["qemu-img", "create", "-f", "qcow2", str(base), "32M"],
            check=True,
            capture_output=True,
        )
        args = ["-F", "qcow2", "-b", base.name, original.name]
    else:
        args = [original.name, "32M"]
    subprocess.run(
        ["qemu-img", "create", "-f", "qcow2", *args],
        cwd=original.parent,
        check=True,
        capture_output=True,
    )
    journal = tmp_path / "move.json"
    result = hosts.move("--journal", str(journal))
    if overlay:
        assert result.exit_code == 1
        assert "requires a standalone" in result.output
        assert not journal.exists()
    else:
        assert result.exit_code == 0, result.output
        target_image = hosts.target.path(f"{POOL}/guest-{GUEST_ID}/vda.qcow2")
        assert original.read_bytes() == target_image.read_bytes()
        assert any(call[:2] == ("qemu-img", "check") for call in hosts.target.calls)


@pytest.mark.integration
def test_missing_destination_qemu_img_keeps_source_defined(hosts, tmp_path):
    hosts.target_has_qemu_img = False
    journal = tmp_path / "move.json"
    result = hosts.move("--journal", str(journal))
    assert result.exit_code == 1
    assert "qemu-img is unavailable on the destination" in result.output
    assert hosts.source.domain == ORIGINAL_XML
    assert not journal.exists()
    assert not hosts.copies


@pytest.mark.integration
def test_rollback_allows_unrelated_destination_name_collision(hosts, tmp_path):
    journal = tmp_path / "move.json"
    hosts.copy_failure = SOURCE_DISKS[1]
    result = hosts.move("--journal", str(journal))
    assert result.exit_code == 1, result.output
    assert hosts.source.domain is None
    other = ORIGINAL_XML.replace(GUEST_ID, "412ec8d4-8b78-43c2-9d4c-e6ef63b16bd9")
    other = other.replace(MAC, "52:54:00:00:00:01")
    hosts.target.domain = other

    result = hosts.recover(journal, "--rollback")
    assert result.exit_code == 0, result.output
    assert hosts.source.domain == ORIGINAL_XML
    assert hosts.target.domain == other


@pytest.mark.integration
@pytest.mark.parametrize(
    "device_xml",
    [
        '<serial type="unix"><source mode="connect" path="/run/guest-console.sock"/></serial>',
        '<parallel type="dev"><source path="/dev/parport0"/></parallel>',
        '<console type="pty"><log file="/var/log/guest-console.log"/></console>',
    ],
)
def test_preflight_rejects_host_bound_character_devices(hosts, tmp_path, device_xml):
    root = ET.fromstring(ORIGINAL_XML)
    devices = root.find("devices")
    assert devices is not None
    devices.append(ET.fromstring(device_xml))
    hosts.source.domain = ET.tostring(root, encoding="unicode")
    xml = hosts.source.domain
    journal = tmp_path / "move.json"
    result = hosts.move("--journal", str(journal))
    assert result.exit_code == 1
    assert "require destination configuration" in result.output
    assert hosts.source.domain == xml and not journal.exists() and not hosts.copies


@pytest.mark.integration
def test_preflight_allows_standard_pty_serial_console(hosts):
    root = ET.fromstring(ORIGINAL_XML)
    devices = root.find("devices")
    assert devices is not None
    devices.append(ET.fromstring('<serial type="pty"><target port="0"/></serial>'))
    hosts.source.domain = ET.tostring(root, encoding="unicode")
    result = hosts.move("--dry-run")
    assert result.exit_code == 0, result.output


@pytest.mark.integration
def test_move_accepts_dotted_vm_name(hosts, tmp_path):
    dotted_name = "rhel9.6-template"
    root = ET.fromstring(ORIGINAL_XML)
    name_elem = root.find("name")
    assert name_elem is not None
    name_elem.text = dotted_name
    hosts.source.domain = ET.tostring(root, encoding="unicode")

    dry = hosts.runner.invoke(
        cli,
        [
            "move",
            "src",
            "dst",
            dotted_name,
            "--dry-run",
            "--map-bridge",
            "br-source=br-target",
        ],
    )
    assert dry.exit_code == 0, dry.output

    journal = tmp_path / "dotted.json"
    result = hosts.runner.invoke(
        cli,
        [
            "move",
            "src",
            "dst",
            dotted_name,
            "--map-bridge",
            "br-source=br-target",
            "--journal",
            str(journal),
        ],
    )
    assert result.exit_code == 0, result.output
    assert hosts.source.domain is None
    assert domain_identifiers(hosts.target.domain) == (dotted_name, GUEST_ID)


@pytest.mark.integration
def test_host_passthrough_requires_opt_in_and_target_support(hosts, tmp_path):
    root = ET.fromstring(ORIGINAL_XML)
    ET.SubElement(root, "cpu", mode="host-passthrough", migratable="on")
    hosts.source.domain = ET.tostring(root, encoding="unicode")
    hosts.target.capabilities_xml = (
        "<domainCapabilities><cpu>"
        '<mode name="host-passthrough" supported="yes"/>'
        "</cpu></domainCapabilities>"
    )

    journal = tmp_path / "passthrough.json"
    rejected = hosts.move("--journal", str(journal))
    assert rejected.exit_code == 1
    assert "--allow-host-passthrough" in rejected.output
    assert not journal.exists()

    dry = hosts.move("--dry-run", "--allow-host-passthrough")
    assert dry.exit_code == 0, dry.output
    assert "CPU mode: host-passthrough" in dry.output

    hosts.target.capabilities_xml = (
        "<domainCapabilities><cpu>"
        '<mode name="host-passthrough" supported="no"/>'
        "</cpu></domainCapabilities>"
    )
    unsupported = hosts.move("--dry-run", "--allow-host-passthrough")
    assert unsupported.exit_code == 1
    assert "does not support host-passthrough" in unsupported.output

    hosts.target.capabilities_xml = (
        "<domainCapabilities><cpu>"
        '<mode name="host-passthrough" supported="yes"/>'
        "</cpu></domainCapabilities>"
    )
    moved = hosts.move("--journal", str(journal), "--allow-host-passthrough")
    assert moved.exit_code == 0, moved.output
    dest_cpu = ET.fromstring(hosts.target.domain).find("cpu")
    assert dest_cpu is not None and dest_cpu.get("mode") == "host-passthrough"


@pytest.mark.integration
def test_eject_cdrom_clears_missing_media_and_rollback_restores_source(hosts, tmp_path):
    root = ET.fromstring(ORIGINAL_XML)
    devices = root.find("devices")
    assert devices is not None
    cdrom = ET.SubElement(devices, "disk", type="file", device="cdrom")
    ET.SubElement(cdrom, "driver", name="qemu", type="raw")
    ET.SubElement(cdrom, "source", file="/var/lib/libvirt/ISOs/missing.iso")
    ET.SubElement(cdrom, "target", dev="sda", bus="sata")
    ET.SubElement(cdrom, "readonly")
    source_xml = ET.tostring(root, encoding="unicode")
    hosts.source.domain = source_xml

    journal = tmp_path / "cdrom.json"
    rejected = hosts.move("--journal", str(journal))
    assert rejected.exit_code == 1
    assert "pass --eject-cdrom" in rejected.output
    assert not journal.exists()

    dry = hosts.runner.invoke(
        cli,
        [
            "--output",
            "json",
            "move",
            "src",
            "dst",
            "guest",
            "--map-bridge",
            "br-source=br-target",
            "--dry-run",
            "--eject-cdrom",
        ],
    )
    assert dry.exit_code == 0, dry.output
    assert json.loads(dry.stdout)["ejected_cdroms"] == ["sda"]

    # Test rollback restores the original attached CD-ROM XML on source.
    hosts.copy_failure = SOURCE_DISKS[1]
    failed = hosts.move("--journal", str(journal), "--eject-cdrom")
    assert failed.exit_code == 1
    rolled_back = hosts.recover(journal, "--rollback")
    assert rolled_back.exit_code == 0, rolled_back.output
    assert hosts.source.domain == source_xml

    hosts.copy_failure = None
    final_journal = tmp_path / "cdrom-complete.json"
    moved = hosts.move("--journal", str(final_journal), "--eject-cdrom")
    assert moved.exit_code == 0, moved.output
    dest_disks = ET.fromstring(hosts.target.domain).findall("./devices/disk")
    dest_cdrom = next(d for d in dest_disks if d.get("device") == "cdrom")
    assert dest_cdrom.find("source") is None


@pytest.mark.integration
def test_emulator_symlink_canonicalization_and_explicit_overrides(hosts, tmp_path):
    symlink_path = "/usr/bin/qemu-system-x86_64"
    canonical_path = "/usr/libexec/qemu-kvm"
    root = ET.fromstring(ORIGINAL_XML)
    devices = root.find("devices")
    assert devices is not None
    emulator_elem = ET.Element("emulator")
    emulator_elem.text = symlink_path
    devices.insert(0, emulator_elem)
    hosts.source.domain = ET.tostring(root, encoding="unicode")

    hosts.source.create_file(canonical_path, b"qemu")
    bin_dir = hosts.source.path("/usr/bin")
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "qemu-system-x86_64").symlink_to("../libexec/qemu-kvm")
    hosts.target.rejected_emulators = {symlink_path}

    auto_resolved_journal = tmp_path / "emu-canonical.json"
    moved = hosts.move("--journal", str(auto_resolved_journal))
    assert moved.exit_code == 0, moved.output
    assert (
        ET.fromstring(hosts.target.domain).findtext("./devices/emulator")
        == canonical_path
    )

    # Re-stage source for explicit --emulator and --emulator auto checks.
    hosts.source.domain = ET.tostring(root, encoding="unicode")
    hosts.target.domain = None
    hosts.target.path(f"{POOL}/guest-{GUEST_ID}").rename(
        hosts.target.path(f"{POOL}/old-1")
    )

    explicit = hosts.move("--dry-run", "--emulator", "/custom/qemu-kvm")
    assert explicit.exit_code == 0, explicit.output
    assert any(
        call[:4] == ("virsh", "-c", "qemu:///system", "domcapabilities")
        and "--emulatorbin" in call
        and call[call.index("--emulatorbin") + 1] == "/custom/qemu-kvm"
        for call in hosts.target.calls
    )

    hosts.target.capabilities_xml = "<domainCapabilities><path>/usr/libexec/target-qemu-kvm</path></domainCapabilities>"
    hosts.target.calls.clear()
    auto_flag = hosts.move(
        "--journal", str(tmp_path / "emu-auto.json"), "--emulator", "auto"
    )
    assert auto_flag.exit_code == 0, auto_flag.output
    assert (
        ET.fromstring(hosts.target.domain).findtext("./devices/emulator")
        == "/usr/libexec/target-qemu-kvm"
    )
    assert any(
        call[:4] == ("virsh", "-c", "qemu:///system", "domcapabilities")
        and "--emulatorbin" not in call
        for call in hosts.target.calls
    )


@pytest.mark.integration
def test_machine_type_override_same_family_and_rejections(hosts, tmp_path):
    root = ET.fromstring(ORIGINAL_XML)
    os_type = root.find("./os/type")
    assert os_type is not None
    os_type.set("machine", "pc-q35-rhel9.8.0")
    ET.SubElement(root, "cpu", mode="host-model")
    hosts.source.domain = ET.tostring(root, encoding="unicode")
    hosts.source.capabilities_xml = (
        "<domainCapabilities><cpu>"
        '<mode name="host-model" supported="yes">'
        '<model fallback="allow">EPYC-Genoa</model>'
        "<vendor>AMD</vendor>"
        "</mode></cpu></domainCapabilities>"
    )
    hosts.target.rejected_machines = {"pc-q35-rhel9.8.0"}

    journal = tmp_path / "machine-override.json"
    invalid = hosts.move("--dry-run", "--machine-type", "bad machine!")
    assert invalid.exit_code == 1
    assert "Invalid machine type" in invalid.output

    unrecognized = hosts.move("--dry-run", "--machine-type", "microvm")
    assert unrecognized.exit_code == 1
    assert "chipset family" in unrecognized.output

    moved = hosts.move("--journal", str(journal), "--machine-type", "pc-q35-rhel9.6.0")
    assert moved.exit_code == 0, moved.output
    dest_os_type = ET.fromstring(hosts.target.domain).find("./os/type")
    assert (
        dest_os_type is not None and dest_os_type.get("machine") == "pc-q35-rhel9.6.0"
    )

    assert any(
        call[:4] == ("virsh", "-c", "qemu:///system", "domcapabilities")
        and call[call.index("--machine") + 1] == "pc-q35-rhel9.8.0"
        for call in hosts.source.calls
    )
    assert any(
        call[:4] == ("virsh", "-c", "qemu:///system", "domcapabilities")
        and call[call.index("--machine") + 1] == "pc-q35-rhel9.6.0"
        for call in hosts.target.calls
    )
    assert any(
        call[:4] == ("virsh", "-c", "qemu:///system", "hypervisor-cpu-compare")
        and call[call.index("--machine") + 1] == "pc-q35-rhel9.6.0"
        for call in hosts.target.calls
    )

    # Cross-chipset overrides must be rejected without modifying either host.
    i440fx_root = ET.fromstring(ORIGINAL_XML)
    i440fx_os = i440fx_root.find("./os/type")
    assert i440fx_os is not None
    i440fx_os.set("machine", "pc-i440fx-rhel7.6.0")
    hosts.source.domain = ET.tostring(i440fx_root, encoding="unicode")
    hosts.target.domain = None
    hosts.target.path(f"{POOL}/guest-{GUEST_ID}").rename(
        hosts.target.path(f"{POOL}/old-machine")
    )
    cross_journal = tmp_path / "cross.json"
    cross = hosts.move(
        "--journal", str(cross_journal), "--machine-type", "pc-q35-rhel10.0.0"
    )
    assert cross.exit_code == 1
    assert "chipset family" in cross.output
    assert not cross_journal.exists()

    i440fx_journal = tmp_path / "i440fx.json"
    i440fx_moved = hosts.move(
        "--journal", str(i440fx_journal), "--machine-type", "pc-i440fx-rhel10.0.0"
    )
    assert i440fx_moved.exit_code == 0, i440fx_moved.output
    i440fx_dest_os = ET.fromstring(hosts.target.domain).find("./os/type")
    assert (
        i440fx_dest_os is not None
        and i440fx_dest_os.get("machine") == "pc-i440fx-rhel10.0.0"
    )


@pytest.mark.integration
@pytest.mark.parametrize("target_mode", ["host-model", "host-passthrough"])
def test_cpu_mode_override_strips_source_vendor_details_and_rolls_back(
    hosts, tmp_path, target_mode
):
    root = ET.fromstring(ORIGINAL_XML)
    cpu = ET.SubElement(root, "cpu", mode="custom", check="partial")
    ET.SubElement(cpu, "model", fallback="forbid").text = "EPYC-Genoa"
    ET.SubElement(cpu, "vendor").text = "AMD"
    ET.SubElement(cpu, "topology", sockets="1", dies="1", cores="4", threads="1")
    ET.SubElement(cpu, "feature", policy="require", name="svm")
    source_xml = ET.tostring(root, encoding="unicode")
    hosts.source.domain = source_xml
    hosts.target.cpu_compare_error = "incompatible vendor AMD"
    hosts.target.capabilities_xml = (
        "<domainCapabilities><cpu>"
        '<mode name="host-model" supported="yes"/>'
        '<mode name="host-passthrough" supported="yes"/>'
        "</cpu></domainCapabilities>"
    )

    dry = hosts.move("--dry-run", "--cpu-mode", target_mode)
    assert dry.exit_code == 0, dry.output
    assert f"CPU mode: custom (EPYC-Genoa) -> {target_mode}" in dry.output
    assert not any(
        call[:4] == ("virsh", "-c", "qemu:///system", "hypervisor-cpu-compare")
        for call in hosts.target.calls
    )

    # Reject if destination reports the requested CPU mode as unsupported.
    hosts.target.capabilities_xml = (
        "<domainCapabilities><cpu>"
        f'<mode name="{target_mode}" supported="no"/>'
        "</cpu></domainCapabilities>"
    )
    unsupported = hosts.move("--dry-run", "--cpu-mode", target_mode)
    assert unsupported.exit_code == 1
    assert f"does not support {target_mode} CPU mode" in unsupported.output

    # Verify rollback restores original AMD EPYC XML intact.
    hosts.target.capabilities_xml = (
        "<domainCapabilities><cpu>"
        '<mode name="host-model" supported="yes"/>'
        '<mode name="host-passthrough" supported="yes"/>'
        "</cpu></domainCapabilities>"
    )
    hosts.copy_failure = SOURCE_DISKS[1]
    rollback_journal = tmp_path / f"cpu-{target_mode}-rb.json"
    assert (
        hosts.move(
            "--journal", str(rollback_journal), "--cpu-mode", target_mode
        ).exit_code
        == 1
    )
    assert hosts.recover(rollback_journal, "--rollback").exit_code == 0
    assert hosts.source.domain == source_xml

    hosts.copy_failure = None
    hosts.target.calls.clear()
    journal = tmp_path / f"cpu-{target_mode}.json"
    moved = hosts.move("--journal", str(journal), "--cpu-mode", target_mode)
    assert moved.exit_code == 0, moved.output
    assert not any(
        call[:4] == ("virsh", "-c", "qemu:///system", "hypervisor-cpu-compare")
        for call in hosts.target.calls
    )
    dest_cpu = ET.fromstring(hosts.target.domain).find("cpu")
    assert dest_cpu is not None
    assert dest_cpu.attrib == {"mode": target_mode}
    assert dest_cpu.find("model") is None
    assert dest_cpu.find("vendor") is None
    assert dest_cpu.find("feature") is None
    topology = dest_cpu.find("topology")
    assert topology is not None and topology.attrib == {
        "sockets": "1",
        "dies": "1",
        "cores": "4",
        "threads": "1",
    }


@pytest.mark.integration
def test_video_override_and_unsupported_destination_video_check(hosts, tmp_path):
    root = ET.fromstring(ORIGINAL_XML)
    devices = root.find("devices")
    assert devices is not None
    cirrus_video = ET.SubElement(devices, "video")
    cirrus_model = ET.SubElement(
        cirrus_video,
        "model",
        type="cirrus",
        ram="65536",
        vram="16384",
        vgamem="8192",
        heads="1",
        primary="yes",
    )
    ET.SubElement(cirrus_model, "acceleration", accel3d="no")
    qxl_video = ET.SubElement(devices, "video")
    ET.SubElement(qxl_video, "model", type="qxl", vram="65536", heads="2")
    source_xml = ET.tostring(root, encoding="unicode")
    hosts.source.domain = source_xml
    hosts.target.capabilities_xml = (
        "<domainCapabilities><devices>"
        '<video supported="yes"><enum name="modelType">'
        "<value>virtio</value><value>vga</value><value>qxl</value>"
        "</enum></video>"
        "</devices></domainCapabilities>"
    )

    rejected = hosts.move("--dry-run")
    assert rejected.exit_code == 1
    assert "does not support video model 'cirrus'" in rejected.output
    assert "pass --video to override" in rejected.output

    unsupported_override = hosts.move("--dry-run", "--video", "bochs")
    assert unsupported_override.exit_code == 1
    assert "does not support video model 'bochs'" in unsupported_override.output

    dry_json = hosts.runner.invoke(
        cli,
        [
            "--output",
            "json",
            "move",
            "src",
            "dst",
            "guest",
            "--map-bridge",
            "br-source=br-target",
            "--dry-run",
            "--video",
            "virtio",
        ],
    )
    assert dry_json.exit_code == 0, dry_json.output
    assert json.loads(dry_json.stdout)["video_models"] == ["virtio", "virtio"]

    hosts.copy_failure = SOURCE_DISKS[1]
    rollback_journal = tmp_path / "video-rb.json"
    assert (
        hosts.move("--journal", str(rollback_journal), "--video", "virtio").exit_code
        == 1
    )
    assert hosts.recover(rollback_journal, "--rollback").exit_code == 0
    assert hosts.source.domain == source_xml

    hosts.copy_failure = None
    journal = tmp_path / "video.json"
    moved = hosts.move("--journal", str(journal), "--video", "virtio")
    assert moved.exit_code == 0, moved.output
    dest_models = ET.fromstring(hosts.target.domain).findall("./devices/video/model")
    assert len(dest_models) == 2
    assert dest_models[0].attrib == {"type": "virtio", "heads": "1", "primary": "yes"}
    assert dest_models[0].find("acceleration") is None
    assert dest_models[1].attrib == {"type": "virtio", "heads": "2"}


@pytest.mark.integration
def test_cross_type_network_mapping_and_rollback(hosts, tmp_path):
    root = ET.fromstring(ORIGINAL_XML)
    devices = root.find("devices")
    assert devices is not None
    net_nic = ET.SubElement(devices, "interface", type="network")
    ET.SubElement(net_nic, "mac", address="52:54:00:aa:bb:cc")
    ET.SubElement(net_nic, "source", network="pfsenselan", portgroup="vlan10")
    source_xml = ET.tostring(root, encoding="unicode")
    hosts.source.domain = source_xml
    hosts.target.networks = {"default": (True, ())}

    bad_prefix = hosts.runner.invoke(
        cli,
        [
            "move",
            "src",
            "dst",
            "guest",
            "--dry-run",
            "--map-bridge",
            "br-source=vlan:foo",
        ],
    )
    assert bad_prefix.exit_code == 2
    assert "Unsupported network target prefix" in bad_prefix.output

    # Verify rollback restores original bridge and network+portgroup XML.
    hosts.copy_failure = SOURCE_DISKS[1]
    rb_journal = tmp_path / "net-cross-rb.json"
    failed = hosts.runner.invoke(
        cli,
        [
            "move",
            "src",
            "dst",
            "guest",
            "--journal",
            str(rb_journal),
            "--map-bridge",
            "br-source=network:default",
            "--map-network",
            "pfsenselan=bridge:br-target",
        ],
    )
    assert failed.exit_code == 1
    assert hosts.recover(rb_journal, "--rollback").exit_code == 0
    assert hosts.source.domain == source_xml

    hosts.copy_failure = None
    journal = tmp_path / "net-cross.json"
    moved = hosts.runner.invoke(
        cli,
        [
            "move",
            "src",
            "dst",
            "guest",
            "--journal",
            str(journal),
            "--map-bridge",
            "br-source=network:default",
            "--map-network",
            "pfsenselan=bridge:br-target",
        ],
    )
    assert moved.exit_code == 0, moved.output
    dest_nics = ET.fromstring(hosts.target.domain).findall("./devices/interface")
    assert len(dest_nics) == 2
    assert dest_nics[0].get("type") == "network"
    assert dest_nics[0].find("source").attrib == {"network": "default"}
    assert dest_nics[1].get("type") == "bridge"
    assert dest_nics[1].find("source").attrib == {"bridge": "br-target"}


@pytest.mark.integration
def test_default_network_fallback_precedence_and_strict_explicit_mappings(
    hosts, tmp_path
):
    root = ET.fromstring(ORIGINAL_XML)
    devices = root.find("devices")
    assert devices is not None
    nic2 = ET.SubElement(devices, "interface", type="network")
    ET.SubElement(nic2, "mac", address="52:54:00:aa:bb:01")
    ET.SubElement(nic2, "source", network="pfsenselan")
    nic3 = ET.SubElement(devices, "interface", type="network")
    ET.SubElement(nic3, "mac", address="52:54:00:aa:bb:02")
    ET.SubElement(nic3, "source", network="opnsenselan")
    hosts.source.domain = ET.tostring(root, encoding="unicode")
    hosts.target.networks = {"default": (True, ())}

    bad_default = hosts.runner.invoke(
        cli,
        ["move", "src", "dst", "guest", "--dry-run", "--default-network", "vlan:foo"],
    )
    assert bad_default.exit_code == 2
    assert "Unsupported network target prefix" in bad_default.output

    # Unmatched explicit --map-network must still fail even when --default-network is set.
    unmatched = hosts.runner.invoke(
        cli,
        [
            "move",
            "src",
            "dst",
            "guest",
            "--dry-run",
            "--map-network",
            "nonexistent=default",
            "--default-network",
            "default",
        ],
    )
    assert unmatched.exit_code == 1
    assert "Network mappings do not match the domain XML" in unmatched.output

    # Explicit --map-network takes precedence over --default-network for opnsenselan.
    journal = tmp_path / "net-default.json"
    moved = hosts.runner.invoke(
        cli,
        [
            "move",
            "src",
            "dst",
            "guest",
            "--journal",
            str(journal),
            "--map-network",
            "opnsenselan=bridge:br-target",
            "--default-network",
            "default",
        ],
    )
    assert moved.exit_code == 0, moved.output
    dest_nics = ET.fromstring(hosts.target.domain).findall("./devices/interface")
    assert [
        (nic.get("type"), nic.find("source").get(nic.get("type"))) for nic in dest_nics
    ] == [
        ("network", "default"),
        ("network", "default"),
        ("bridge", "br-target"),
    ]
