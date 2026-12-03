"""CLI entry points for the cold move and its journal."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import click
import yaml

from .constants import DEFAULT_DISK_POOL_PATH
from .exceptions import KVMCloneError
from .move import (
    default_journal,
    lock_journal,
    new_move,
    read_journal,
    resume_move,
    rollback_move,
    write_journal,
)
from .move_host import Host, ssh_endpoint
from .move_plan import (
    MovePlan,
    NetworkMappings,
    build_plan,
    parse_network_mappings,
    parse_network_target,
    read_xml,
)


def read_mappings(
    networks: tuple[str, ...], bridges: tuple[str, ...]
) -> NetworkMappings:
    try:
        return parse_network_mappings(networks, bridges)
    except ValueError as exc:
        raise click.BadParameter(str(exc)) from exc


def validate_default_network_option(default_network: str | None) -> None:
    if default_network is not None:
        try:
            parse_network_target(default_network, "network")
        except ValueError as exc:
            raise click.BadParameter(
                str(exc), param_hint="'--default-network'"
            ) from exc


def emit(ctx: click.Context, data: dict[str, Any], message: str) -> None:
    output = ctx.obj["output_format"]
    if output == "json":
        click.echo(json.dumps(data, indent=2))
    elif output == "yaml":
        click.echo(yaml.safe_dump(data, sort_keys=False).rstrip())
    elif not ctx.obj["quiet"]:
        click.echo(message)


def _attached_cdroms(root: ET.Element) -> list[str]:
    targets = []
    for disk in root.findall("./devices/disk"):
        if disk.get("device") != "cdrom":
            continue
        source = disk.find("source")
        if source is not None and (len(source) or source.attrib):
            target = disk.find("target")
            targets.append(
                target.get("dev") or "cdrom" if target is not None else "cdrom"
            )
    return targets


def _video_models(root: ET.Element) -> list[str]:
    return [
        model_type
        for model in root.findall("./devices/video/model")
        if (model_type := (model.get("type") or "").strip())
    ]


def _describe_cpu(cpu: ET.Element | None) -> str:
    if cpu is None:
        return "<default>"
    mode = cpu.get("mode", "custom")
    model_text = (cpu.findtext("model") or "").strip()
    return f"{mode} ({model_text})" if model_text else mode


def show_plan(ctx: click.Context, plan: MovePlan) -> None:
    files = [
        {
            "source": item.source,
            "destination": f"{plan.final_dir}/{item.filename}",
            "format": item.format,
            "file_bytes": item.size,
            "allocated_bytes": item.allocated,
            "virtual_bytes": item.virtual_size,
        }
        for item in plan.files
    ]
    source_root = read_xml(plan.source_xml)
    target_root = read_xml(plan.target_xml)
    nics = []
    for interface in target_root.findall("./devices/interface"):
        source = interface.find("source")
        mac = interface.find("mac")
        kind = interface.get("type", "")
        if source is not None:
            nics.append(
                {
                    "type": kind,
                    "source": source.get(kind),
                    "mac": mac.get("address") if mac is not None else None,
                }
            )
    source_os = source_root.find("./os/type")
    target_os = target_root.find("./os/type")
    source_machine = source_os.get("machine") if source_os is not None else None
    target_machine = target_os.get("machine") if target_os is not None else None
    source_emulator = (source_root.findtext("./devices/emulator") or "").strip() or None
    target_emulator = (target_root.findtext("./devices/emulator") or "").strip() or None
    source_cpu = source_root.find("cpu")
    target_cpu = target_root.find("cpu")
    cpu_mode = target_cpu.get("mode", "custom") if target_cpu is not None else None
    source_cpu_mode = (
        source_cpu.get("mode", "custom") if source_cpu is not None else None
    )
    cpu_changed = (
        ET.tostring(source_cpu, encoding="unicode") if source_cpu is not None else None
    ) != (
        ET.tostring(target_cpu, encoding="unicode") if target_cpu is not None else None
    )
    source_video_models = _video_models(source_root)
    target_video_models = _video_models(target_root)
    remaining_cdroms = set(_attached_cdroms(target_root))
    ejected_cdroms = [
        dev for dev in _attached_cdroms(source_root) if dev not in remaining_cdroms
    ]
    estimated = sum(max(4096, item.allocated) for item in plan.files)

    cpu_line: str | None = None
    if cpu_changed and cpu_mode is not None:
        source_desc = _describe_cpu(source_cpu)
        if source_cpu_mode == cpu_mode:
            cpu_line = f"CPU mode: {source_desc} -> {cpu_mode} (reset for destination)"
        elif cpu_mode == "host-passthrough":
            cpu_line = f"CPU mode: {source_desc} -> host-passthrough (compatibility check skipped)"
        else:
            cpu_line = f"CPU mode: {source_desc} -> {cpu_mode}"
    elif cpu_mode == "host-passthrough":
        cpu_line = "CPU mode: host-passthrough (compatibility check skipped)"

    video_line: str | None = None
    if target_video_models and target_video_models != source_video_models:
        before = ", ".join(source_video_models) if source_video_models else "<default>"
        video_line = f"Video models: {before} -> {', '.join(target_video_models)}"

    lines = [
        f"Plan for {plan.name} ({plan.uuid}) from {plan.source} to {plan.destination}",
        f"Estimated allocated bytes {estimated} of {plan.available} available",
        *(
            [f"Machine type: {source_machine} -> {target_machine}"]
            if target_machine and source_machine and target_machine != source_machine
            else []
        ),
        *(
            [f"Emulator: {source_emulator or '<default>'} -> {target_emulator}"]
            if target_emulator and target_emulator != source_emulator
            else []
        ),
        *([cpu_line] if cpu_line is not None else []),
        *([video_line] if video_line is not None else []),
        *([f"Ejected CD-ROMs: {', '.join(ejected_cdroms)}"] if ejected_cdroms else []),
        *(f"  {item['source']} -> {item['destination']}" for item in files),
        *(f"  {nic['type']} {nic['source']} ({nic['mac']})" for nic in nics),
        "The move keeps the source files and defines the destination shut off.",
    ]
    emit(
        ctx,
        {
            "name": plan.name,
            "uuid": plan.uuid,
            "source": plan.source,
            "destination": plan.destination,
            "transfer_host": plan.transfer_host,
            "machine_type": target_machine,
            "emulator": target_emulator,
            "cpu_mode": cpu_mode,
            "ejected_cdroms": ejected_cdroms,
            "video_models": target_video_models,
            "available_bytes": plan.available,
            "estimated_bytes": estimated,
            "files": files,
            "interfaces": nics,
        },
        "\n".join(lines),
    )


@click.command()
@click.argument("source")
@click.argument("destination")
@click.argument("domain")
@click.option("--dry-run", is_flag=True, help="Show the plan for a shut-off guest.")
@click.option(
    "--storage-dir",
    default=DEFAULT_DISK_POOL_PATH,
    show_default=True,
    help="Existing destination image directory.",
)
@click.option(
    "--transfer-host", help="Destination SSH endpoint as seen from the source."
)
@click.option(
    "--map-network",
    multiple=True,
    metavar="SOURCE=DEST",
    help="Map a libvirt network (DEST, 'network:DEST', or 'bridge:DEST').",
)
@click.option(
    "--map-bridge",
    multiple=True,
    metavar="SOURCE=DEST",
    help="Map a Linux bridge (DEST, 'bridge:DEST', or 'network:DEST').",
)
@click.option(
    "--default-network",
    metavar="DEST",
    help="Fallback destination network for unmapped NICs (NAME, 'network:NAME', or 'bridge:NAME').",
)
@click.option(
    "--allow-host-passthrough",
    is_flag=True,
    help="Allow moving guests with host-passthrough CPU configuration.",
)
@click.option(
    "--eject-cdrom",
    is_flag=True,
    help="Detach attached CD-ROM media in the destination definition.",
)
@click.option(
    "--machine-type",
    help="Override the destination QEMU machine type within the same chipset family.",
)
@click.option(
    "--emulator",
    help="Override the destination emulator binary path, or pass 'auto'.",
)
@click.option(
    "--cpu-mode",
    type=click.Choice(["host-passthrough", "host-model"]),
    help="Reset destination CPU mode for a cold boot (for example across CPU vendors).",
)
@click.option(
    "--video",
    type=click.Choice(["virtio", "vga", "qxl", "bochs", "none"]),
    help="Override destination video device model types (for example cirrus to virtio).",
)
@click.option(
    "--timeout",
    type=click.IntRange(min=1),
    default=120,
    show_default=True,
    help="SSH metadata command timeout in seconds.",
)
@click.option(
    "--transfer-timeout",
    type=click.IntRange(min=1),
    default=21600,
    show_default=True,
    help="Timeout for each copy or verification command in seconds.",
)
@click.option(
    "--journal",
    type=click.Path(dir_okay=False),
    help="Path for a new recovery journal.",
)
@click.pass_context
def move(
    ctx: click.Context,
    source: str,
    destination: str,
    domain: str,
    dry_run: bool,
    storage_dir: str,
    transfer_host: str | None,
    map_network: tuple[str, ...],
    map_bridge: tuple[str, ...],
    default_network: str | None,
    allow_host_passthrough: bool,
    eject_cdrom: bool,
    machine_type: str | None,
    emulator: str | None,
    cpu_mode: str | None,
    video: str | None,
    timeout: int,
    transfer_timeout: int,
    journal: str | None,
) -> None:
    """Move a shut-off VM between libvirt hosts and preserve its identity."""
    validate_default_network_option(default_network)
    try:
        plan = build_plan(
            Host(source, timeout),
            Host(destination, timeout),
            domain,
            storage_dir,
            ssh_endpoint(transfer_host or destination),
            read_mappings(map_network, map_bridge),
            transfer_timeout,
            allow_host_passthrough=allow_host_passthrough,
            eject_cdrom=eject_cdrom,
            machine_type=machine_type,
            emulator=emulator,
            cpu_mode=cpu_mode,
            video=video,
            default_network=default_network,
        )
        if dry_run:
            show_plan(ctx, plan)
            return
        state = new_move(plan)
        path = Path(journal) if journal else default_journal(state.operation)
        path = path.expanduser().absolute()
        with lock_journal(path):
            write_journal(path, state, create=True)
            click.echo(f"Move journal {path}", err=True)
            resume_move(path, state)
    except (KVMCloneError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc

    emit(
        ctx,
        {
            "status": state.phase,
            "name": plan.name,
            "uuid": plan.uuid,
            "journal": str(path),
        },
        f"Moved {plan.name} to {plan.destination}. The move command leaves boot and service checks to the operator.",
    )


@click.command("move-recover")
@click.argument("journal", type=click.Path(exists=True, dir_okay=False))
@click.option(
    "--rollback", is_flag=True, help="Restore the source before destination definition."
)
@click.pass_context
def move_recover(ctx: click.Context, journal: str, rollback: bool) -> None:
    """Resume a move from its journal or restore the source before cutover."""
    path = Path(journal)
    try:
        with lock_journal(path):
            state = read_journal(path)
            if rollback:
                rollback_move(path, state)
            else:
                resume_move(path, state)
    except (KVMCloneError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    emit(
        ctx,
        {"status": state.phase, "name": state.plan.name, "journal": str(journal)},
        f"Move for {state.plan.name} is {state.phase.replace('_', ' ')}.",
    )
