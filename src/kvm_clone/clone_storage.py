"""File staging and recovery for an opt-in cold clone."""

from __future__ import annotations

import json
import re
import shlex
import stat
import xml.etree.ElementTree as ET
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from pathlib import PurePosixPath

from .constants import DEFAULT_DISK_POOL_PATH
from .exceptions import TransferError, ValidationError
from .libvirt_wrapper import LibvirtWrapper
from .models import CloneOptions, VMState
from .move_host import MoveError
from .move_plan import (
    eject_cdrom_media,
    resolve_network_overrides,
    rewrite_network_interfaces,
)
from .security import CommandBuilder, SecurityValidator
from .transport import SSHConnection, SSHTransport

MANIFEST = ".kvm-clone.json"


@dataclass(frozen=True)
class CloneDisk:
    source: str
    filename: str
    size: int
    stamp: str


async def run(conn: SSHConnection, *args: str) -> str:
    stdout, stderr, status = await conn.execute_command(shlex.join(args))
    if status != 0:
        raise ValidationError(f"{conn.host}: {args[0]} failed: {stderr.strip()}")
    return stdout.strip()


async def exists(conn: SSHConnection, path: str) -> bool:
    quoted = shlex.quote(path)
    _, stderr, status = await conn.execute_command(
        f"test -e {quoted} || test -L {quoted}"
    )
    if status > 1:
        raise ValidationError(f"{conn.host}: cannot test {path}: {stderr.strip()}")
    return status == 0


async def regular_file(
    conn: SSHConnection, path: str, *, private: bool = False
) -> tuple[int, str]:
    text = await run(conn, "stat", "-c", "%f %s %h %y", "--", path)
    try:
        mode, size, links, stamp = text.split(maxsplit=3)
        if stat.S_ISREG(int(mode, 16)) and (not private or links == "1"):
            return int(size), stamp
    except ValueError:
        pass
    raise ValidationError(f"{conn.host}: expected a regular file at {path}")


async def owned_directory(conn: SSHConnection, path: str) -> None:
    uid = await run(conn, "id", "-u")
    try:
        mode, owner = (await run(conn, "stat", "-c", "%f %u", "--", path)).split()
        bits = int(mode, 16)
        if owner == uid and stat.S_ISDIR(bits) and not bits & 0o022:
            return
    except ValueError:
        pass
    raise ValidationError(
        f"{conn.host}: staging directory is unsafe or unowned: {path}"
    )


async def checksum(conn: SSHConnection, path: str) -> str:
    result = await run(conn, "sha256sum", "--", path)
    digest = result.split(" ", 1)[0].removeprefix("\\")
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValidationError(f"{conn.host}: could not read SHA-256 for {path}")
    return digest


async def verified(
    source: SSHConnection, target: SSHConnection, disk: CloneDisk, path: str
) -> bool:
    if not await exists(target, path):
        return False
    size, _ = await regular_file(target, path, private=True)
    return size == disk.size and await checksum(source, disk.source) == await checksum(
        target, path
    )


async def verify_source(source: SSHConnection, disk: CloneDisk) -> None:
    if await regular_file(source, disk.source) != (disk.size, disk.stamp):
        raise ValidationError(f"Source disk changed while cloning: {disk.source}")


async def plan_disks(
    source: SSHConnection,
    xml: ET.Element,
    final: str,
    *,
    eject_cdrom: bool = False,
) -> list[CloneDisk]:
    if (
        xml.find("./os/nvram") is not None
        or xml.find("./devices/filesystem") is not None
    ):
        raise ValidationError(
            "Staged clone supports guests with file disks and no external NVRAM or filesystems"
        )

    disks: list[CloneDisk] = []
    for element in xml.findall("./devices/disk"):
        if eject_cdrom and element.get("device") == "cdrom":
            eject_cdrom_media(element)
            continue
        src = element.find("source")
        if src is None and element.get("device") in {"cdrom", "floppy"}:
            continue
        path = src.get("file", "") if src is not None else ""
        posix = PurePosixPath(path)
        if (
            src is None
            or element.get("type") != "file"
            or not posix.is_absolute()
            or ".." in posix.parts
        ):
            raise ValidationError(
                "Staged clone requires absolute file-backed disk paths"
            )

        driver = element.find("driver")
        image_format = driver.get("type", "raw") if driver is not None else "raw"
        if image_format not in {"raw", "qcow2"}:
            raise ValidationError(f"Unsupported staged disk format: {image_format}")
        size, stamp = await regular_file(source, path)
        if image_format == "qcow2":
            metadata = json.loads(
                await run(
                    source,
                    "qemu-img",
                    "info",
                    "--output=json",
                    "-f",
                    "qcow2",
                    "--",
                    path,
                )
            )
            data = metadata.get("format-specific", {}).get("data", {})
            if (
                "backing-filename" in metadata
                or "data-file" in data
                or "data-file" in metadata
            ):
                raise ValidationError(
                    f"Staged clone requires a self-contained QCOW2 disk: {path}"
                )

        filename = f"disk-{len(disks) + 1}-{posix.name}"
        disks.append(CloneDisk(path, filename, size, stamp))
        src.set("file", f"{final}/{filename}")

    if not disks:
        raise ValidationError("Staged clone requires at least one file-backed disk")
    return disks


async def read_manifest(
    target: SSHConnection, directory: str, plan: dict[str, object]
) -> str:
    await owned_directory(target, directory)
    filename = f"{directory}/{MANIFEST}"
    await regular_file(target, filename, private=True)
    try:
        saved = json.loads(await run(target, "cat", "--", filename))
        if isinstance(saved, dict) and saved.get("plan") == plan:
            definition = saved.get("xml")
            if isinstance(definition, str):
                return definition
    except ValueError:
        pass
    raise ValidationError(
        f"Clone operation does not match the saved plan in {directory}"
    )


async def write_manifest(
    target: SSHConnection, stage: str, plan: dict[str, object], xml: str
) -> None:
    await run(target, "mkdir", "-m", "0700", "--", stage)
    tmp_path = f"{stage}/{MANIFEST}.tmp"
    final_path = f"{stage}/{MANIFEST}"
    data = shlex.quote(json.dumps({"plan": plan, "xml": xml}))
    _, stderr, status = await target.execute_command(
        f"umask 077; printf '%s' {data} > {shlex.quote(tmp_path)}"
    )
    if status != 0:
        raise ValidationError(f"Could not write clone manifest: {stderr.strip()}")
    await run(target, "mv", "-f", "--", tmp_path, final_path)
    await run(target, "sync", "-f", "--", stage)


async def preflight_space(
    target: SSHConnection, pool: str, disks: list[CloneDisk]
) -> None:
    output = await run(target, "df", "-B1", "--output=avail", "--", pool)
    try:
        available = int(output.splitlines()[-1])
    except (IndexError, ValueError) as exc:
        raise ValidationError(f"Could not check space in {pool}") from exc
    required = sum(disk.size for disk in disks)
    if available < required:
        raise ValidationError(
            f"Insufficient space in {pool}: need {required} bytes, have {available}"
        )


async def validate_target_networks(
    target: SSHConnection,
    targets: list[tuple[str, str, str | None, bool]],
) -> None:
    """Verify remapped target bridges and active libvirt networks exist."""
    checked: set[tuple[str, str, str | None]] = set()
    for target_kind, target_name, portgroup, remapped in targets:
        if not remapped:
            continue
        entry = (target_kind, target_name, portgroup)
        if entry in checked:
            continue
        checked.add(entry)
        if target_kind == "bridge":
            _, _, status = await target.execute_command(
                shlex.join(("test", "-d", f"/sys/class/net/{target_name}/bridge"))
            )
            if status != 0:
                raise ValidationError(
                    f"{target.host}: Linux bridge {target_name!r} is unavailable"
                )
        else:
            info = await run(
                target,
                "virsh",
                "-c",
                "qemu:///system",
                "net-info",
                "--network",
                target_name,
            )
            if not re.search(r"^Active:\s+yes\s*$", info, re.MULTILINE):
                raise ValidationError(
                    f"{target.host}: network {target_name!r} is inactive"
                )
            if portgroup:
                network_xml = await run(
                    target,
                    "virsh",
                    "-c",
                    "qemu:///system",
                    "net-dumpxml",
                    "--network",
                    target_name,
                )
                try:
                    parsed = ET.fromstring(network_xml)
                except ET.ParseError as exc:
                    raise ValidationError(
                        f"{target.host}: invalid XML for network {target_name!r}: {exc}"
                    ) from exc
                if not any(
                    x.get("name") == portgroup for x in parsed.findall("portgroup")
                ):
                    raise ValidationError(
                        f"{target.host}: portgroup {portgroup!r} is missing on {target_name!r}"
                    )


async def stage_disk(
    transport: SSHTransport,
    source: SSHConnection,
    target: SSHConnection,
    target_alias: str,
    disk: CloneDisk,
    stage: str,
    receiver_lock: str,
    bandwidth_limit: str | None,
) -> None:
    await verify_source(source, disk)
    destination = f"{stage}/{disk.filename}"
    flags = ["--sparse", "--checksum", "--partial-dir=.rsync-partial"]
    lock = shlex.join(("flock", "--nonblock", "--", receiver_lock))
    if (source.host, source.port, source.username) == (
        target.host,
        target.port,
        target.username,
    ):
        rsync = CommandBuilder.build_rsync_command(
            disk.source, destination, additional_options=flags
        )
        command = f"{lock} {rsync}"
    else:
        flags.append(f"--rsync-path={lock} rsync")
        command = transport.build_rsync_command(
            disk.source,
            destination,
            target_alias,
            bandwidth_limit=bandwidth_limit,
            additional_options=flags,
        )
    _, stderr, status = await source.execute_command(command)
    if status != 0:
        raise TransferError(
            f"Staged copy failed: {stderr.strip()}", source.host, target.host
        )


async def clone_staged(
    transport: SSHTransport,
    libvirt: LibvirtWrapper,
    source_host: str,
    dest_host: str,
    vm_name: str,
    new_name: str,
    options: CloneOptions,
    operation: str,
) -> int:
    """Stage verified disk files and publish them before defining the guest."""
    if options.force:
        raise ValidationError("Staged clones require a free destination name")
    if options.network_config:
        raise ValidationError("Staged clones do not support custom network_config")
    SecurityValidator.validate_vm_name(vm_name)
    SecurityValidator.validate_vm_name(new_name)

    async with (
        transport.connect(source_host) as source,
        transport.connect(dest_host) as target,
    ):
        vm = await libvirt.get_vm_info(source, vm_name)
        if vm.state != VMState.STOPPED:
            raise ValidationError("Stop the source VM before a staged clone")
        pool = await run(target, "realpath", "-e", "--", DEFAULT_DISK_POOL_PATH)
        if not PurePosixPath(pool).is_absolute():
            raise ValidationError("Could not resolve the destination storage directory")
        await run(target, "test", "-d", pool)
        filesystem = await run(
            target, "findmnt", "-n", "-o", "FSTYPE", "--target", pool
        )
        if (
            not filesystem
            or filesystem.startswith("fuse")
            or filesystem
            in {
                "nfs",
                "nfs4",
                "cifs",
                "smb3",
                "ceph",
                "glusterfs",
                "gfs2",
                "ocfs2",
            }
        ):
            raise ValidationError(f"Staged clone needs local storage at {pool}")

        stage = f"{pool}/.kvm-clone-{operation}"
        final = f"{pool}/{new_name}"
        xml = ET.fromstring(
            await libvirt.clone_vm_definition(
                source, vm_name, new_name, options.preserve_mac
            )
        )
        uuid = xml.find("uuid")
        if uuid is None:
            uuid = ET.SubElement(xml, "uuid")
        uuid.text = operation
        try:
            normalized_mappings, default_target = resolve_network_overrides(
                options.network_mappings, options.default_network
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        if normalized_mappings or default_target is not None:
            try:
                resolved_networks = rewrite_network_interfaces(
                    xml, normalized_mappings, default_target, strict=False
                )
            except (MoveError, ValueError) as exc:
                raise ValidationError(str(exc)) from exc
            await validate_target_networks(target, resolved_networks)
        disks = await plan_disks(source, xml, final, eject_cdrom=options.eject_cdrom)
        definition = ET.tostring(xml, encoding="unicode")
        plan: dict[str, object] = {
            "version": 1,
            "operation": operation,
            "source": [source.host, source.port, source.username, vm.uuid],
            "destination": [target.host, target.port, target.username, new_name, pool],
            "preserve_mac": options.preserve_mac,
            "disks": [asdict(disk) for disk in disks],
        }
        if options.eject_cdrom:
            plan["eject_cdrom"] = True
        if normalized_mappings:
            plan["network_mappings"] = [
                [src_kind, src_name, dst_kind, dst_name]
                for (src_kind, src_name), (dst_kind, dst_name) in sorted(
                    normalized_mappings.items()
                )
            ]
        if default_target is not None:
            plan["default_network"] = list(default_target)

        lock_path = f"{pool}/.kvm-clone-{new_name}.lock"
        receiver_lock = f"{pool}/.kvm-clone-{operation}.data.lock"
        async with (
            nullcontext() if options.dry_run else target.exclusive_file_lock(lock_path)
        ):
            staged = await exists(target, stage)
            published = await exists(target, final)
            if options.resume is not None:
                if staged == published:
                    raise ValidationError(
                        "Expected one staging or published directory for this clone operation"
                    )
                definition = await read_manifest(
                    target, final if published else stage, plan
                )
            elif staged or published:
                raise ValidationError(
                    f"Clone storage path already exists for {new_name}"
                )

            if await libvirt.vm_exists(target, new_name):
                destination = await libvirt.get_vm_info(target, new_name)
                expected_paths = sorted(f"{final}/{disk.filename}" for disk in disks)
                if (
                    published
                    and destination.uuid == operation
                    and sorted(disk.path for disk in destination.disks)
                    == expected_paths
                ):
                    return 0
                raise ValidationError(f"VM '{new_name}' already exists on destination")

            pending = (
                [
                    disk
                    for disk in disks
                    if not await verified(
                        source,
                        target,
                        disk,
                        f"{final if published else stage}/{disk.filename}",
                    )
                ]
                if staged or published
                else disks
            )
            if published and pending:
                raise ValidationError(
                    "Published clone files no longer match the source"
                )
            await preflight_space(target, pool, pending)
            if options.dry_run:
                return 0

            if not published:
                if not staged:
                    await write_manifest(target, stage, plan, definition)
                for disk in pending:
                    await stage_disk(
                        transport,
                        source,
                        target,
                        dest_host,
                        disk,
                        stage,
                        receiver_lock,
                        options.bandwidth_limit,
                    )
                async with target.exclusive_file_lock(receiver_lock):
                    for disk in disks:
                        path = f"{stage}/{disk.filename}"
                        if not await verified(source, target, disk, path):
                            raise ValidationError(
                                f"Staged disk failed SHA-256 verification: {path}"
                            )
                        await verify_source(source, disk)
                    current = await libvirt.get_vm_info(source, vm_name)
                    if current.uuid != vm.uuid or current.state != VMState.STOPPED:
                        raise ValidationError("Source VM changed while cloning")
                    await run(target, "chmod", "0711", "--", stage)
                    await run(target, "mv", "-nT", "--", stage, final)
                    if await exists(target, stage):
                        raise ValidationError(
                            f"Destination storage appeared during clone: {final}"
                        )
                    await read_manifest(target, final, plan)
                await run(target, "rm", "-f", "--", receiver_lock)

            if await exists(target, "/sys/fs/selinux/enforce"):
                await run(target, "restorecon", "-RF", "--", final)
            await run(target, "sync", "-f", "--", final)
            if await libvirt.vm_exists(target, new_name):
                raise ValidationError(f"VM '{new_name}' appeared during clone")
            await libvirt.create_vm_from_xml(target, definition)
            return sum(disk.size for disk in pending)
