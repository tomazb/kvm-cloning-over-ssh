"""CLI entry points for the cold move and its journal."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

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
from .move_plan import MovePlan, build_plan, read_xml


def read_mappings(
    networks: tuple[str, ...], bridges: tuple[str, ...]
) -> dict[tuple[str, str], str]:
    mappings = {}
    for kind, values in (("network", networks), ("bridge", bridges)):
        for value in values:
            original, separator, replacement = value.partition("=")
            if (
                not separator
                or not original
                or not replacement
                or (kind, original) in mappings
            ):
                raise click.BadParameter(
                    f"Use one SOURCE=DEST mapping per {kind}, got {value!r}"
                )
            mappings[kind, original] = replacement
    return mappings


def emit(ctx: click.Context, data: dict[str, Any], message: str) -> None:
    output = ctx.obj["output_format"]
    if output == "json":
        click.echo(json.dumps(data, indent=2))
    elif output == "yaml":
        click.echo(yaml.safe_dump(data, sort_keys=False).rstrip())
    elif not ctx.obj["quiet"]:
        click.echo(message)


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
    nics = []
    for interface in read_xml(plan.target_xml).findall("./devices/interface"):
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
    estimated = sum(max(4096, item.allocated) for item in plan.files)
    lines = [
        f"Plan for {plan.name} ({plan.uuid}) from {plan.source} to {plan.destination}",
        f"Estimated allocated bytes {estimated} of {plan.available} available",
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
    "--map-network", multiple=True, metavar="SOURCE=DEST", help="Map a libvirt network."
)
@click.option(
    "--map-bridge", multiple=True, metavar="SOURCE=DEST", help="Map a Linux bridge."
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
    timeout: int,
    transfer_timeout: int,
    journal: str | None,
) -> None:
    """Move a shut-off VM between libvirt hosts and preserve its identity."""
    try:
        plan = build_plan(
            Host(source, timeout),
            Host(destination, timeout),
            domain,
            storage_dir,
            ssh_endpoint(transfer_host or destination),
            read_mappings(map_network, map_bridge),
            transfer_timeout,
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
