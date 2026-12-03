#!/usr/bin/env python3
"""
Command-line interface for KVM cloning operations.

This module provides the CLI interface as specified in the API documentation.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path
from typing import Any

import click
import yaml

from kvm_clone import KVMCloneClient
from kvm_clone.config import config_loader
from kvm_clone.constants import DEFAULT_OPERATION_TIMEOUT
from kvm_clone.exceptions import ConfigurationError, KVMCloneError
from kvm_clone.move_cli import (
    move,
    move_recover,
    read_mappings,
    validate_default_network_option,
)
from kvm_clone.security import SSHSecurity

# ASCII markers for terminal compatibility
SUCCESS_MARKER = "[OK]"
ERROR_MARKER = "[ERROR]"
FAIL_MARKER = "[FAIL]"


# Configure logging
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)


def setup_logging(
    verbose: bool = False, quiet: bool = False, log_level: str = "INFO"
) -> None:
    """Setup logging configuration."""
    if quiet:
        level = logging.ERROR
    elif verbose:
        level = logging.DEBUG
    else:
        level = getattr(logging, log_level.upper(), logging.INFO)

    logging.getLogger().setLevel(level)


def load_config(config_path: str | None) -> dict[str, Any]:
    """Load configuration from file."""
    try:
        app_config = config_loader.load_config(config_path)
        # Convert back to dict for compatibility with existing code
        # In a full refactor, we would use AppConfig object directly
        return {
            "ssh_key_path": app_config.ssh_key_path,
            "default_timeout": app_config.default_timeout,
            "log_level": app_config.log_level,
            "known_hosts_file": app_config.known_hosts_file,
            "parallel_transfers": app_config.default_parallel_transfers,
            "bandwidth_limit": app_config.default_bandwidth_limit,
        }
    except ConfigurationError as e:
        click.echo(f"Warning: {e}", err=True)
        return {}


def progress_callback(progress_info: Any) -> None:
    """Progress callback for operations."""
    click.echo(
        f"\rProgress: {progress_info.progress_percent:.1f}% "
        f"({progress_info.bytes_transferred}/{progress_info.total_bytes} bytes) "
        f"Speed: {progress_info.speed / 1024 / 1024:.1f} MB/s",
        nl=False,
    )


@click.group()
@click.option("--config", "-c", default=None, help="Configuration file path")
@click.option("--verbose", "-v", is_flag=True, help="Enable verbose logging")
@click.option("--quiet", "-q", is_flag=True, help="Suppress non-error output")
@click.option(
    "--output",
    "-o",
    type=click.Choice(["text", "json", "yaml"]),
    default="text",
    help="Output format",
)
@click.option(
    "--log-level",
    type=click.Choice(["DEBUG", "INFO", "WARN", "ERROR"]),
    default="INFO",
    help="Log level",
)
@click.option(
    "--trust-host",
    multiple=True,
    help="Trust specified host for this session (can be repeated)",
)
@click.version_option()
@click.pass_context
def cli(
    ctx: Any,
    config: Any,
    verbose: bool,
    quiet: bool,
    output: str,
    log_level: str,
    trust_host: tuple,
) -> None:
    """KVM cloning over SSH tool."""
    setup_logging(verbose, quiet, log_level)

    # Add trusted hosts to SSH security policy
    for host in trust_host:
        SSHSecurity.add_trusted_host(host)

    # Load configuration
    config_data = load_config(config)

    # Store in context
    ctx.ensure_object(dict)
    ctx.obj["config"] = config_data
    ctx.obj["output_format"] = output
    ctx.obj["verbose"] = verbose
    ctx.obj["quiet"] = quiet


@cli.command()
@click.argument("source_host")
@click.argument("dest_host")
@click.argument("vm_name")
@click.option("--new-name", "-n", help="Name for cloned VM")
@click.option("--force", "-f", is_flag=True, help="Overwrite existing VM")
@click.option("--dry-run", is_flag=True, help="Show what would be done")
@click.option(
    "--parallel", "-p", type=int, default=4, help="Number of parallel transfers"
)
@click.option("--compress", is_flag=True, help="Enable compression during transfer")
@click.option(
    "--verify", is_flag=True, default=True, help="Verify integrity after transfer"
)
@click.option("--timeout", type=int, default=3600, help="Operation timeout in seconds")
@click.option("--ssh-key", "-k", help="SSH private key path")
@click.option("--preserve-mac", is_flag=True, help="Preserve MAC addresses")
@click.option("--staged", is_flag=True, help="Stage and verify disks for a stopped VM")
@click.option("--resume", help="Resume a staged clone by operation ID")
@click.option(
    "--eject-cdrom",
    is_flag=True,
    help="Detach CD-ROM media in the cloned VM definition",
)
@click.option(
    "--map-network",
    multiple=True,
    metavar="SOURCE=DEST",
    help="Map a libvirt network (DEST, 'network:DEST', or 'bridge:DEST')",
)
@click.option(
    "--map-bridge",
    multiple=True,
    metavar="SOURCE=DEST",
    help="Map a Linux bridge (DEST, 'bridge:DEST', or 'network:DEST')",
)
@click.option(
    "--default-network",
    metavar="DEST",
    help="Fallback destination network for unmapped NICs (NAME, 'network:NAME', or 'bridge:NAME')",
)
@click.option(
    "--bandwidth-limit", "-b", help='Rate limit per remote disk transfer (e.g., "100M")'
)
@click.option(
    "--network-config",
    type=click.Path(exists=True),
    help="Custom network configuration file",
)
@click.pass_context
def clone(
    ctx: Any,
    source_host: str,
    dest_host: str,
    vm_name: str,
    new_name: str | None,
    force: bool,
    dry_run: bool,
    parallel: int,
    compress: bool,
    verify: bool,
    timeout: int,
    ssh_key: str | None,
    preserve_mac: bool,
    network_config: str | None,
    bandwidth_limit: str | None,
    staged: bool,
    resume: str | None,
    eject_cdrom: bool,
    map_network: tuple[str, ...],
    map_bridge: tuple[str, ...],
    default_network: str | None,
) -> None:
    """Clone a virtual machine from source to destination host."""
    validate_default_network_option(default_network)
    mappings = read_mappings(map_network, map_bridge)

    def _load_network_config(path: str) -> Any:
        with open(path, "r") as handle:
            return yaml.safe_load(handle)

    async def run_clone() -> None:
        try:
            # Read the file in a worker thread so open() does not block the loop
            network_cfg = None
            if network_config:
                network_cfg = await asyncio.to_thread(
                    _load_network_config, network_config
                )

            # Create client
            client_config = ctx.obj["config"].copy()
            if ssh_key:
                client_config["ssh_key_path"] = ssh_key

            async with KVMCloneClient(config=client_config, timeout=timeout) as client:
                if not ctx.obj["quiet"]:
                    click.echo(
                        f"Cloning VM '{vm_name}' from {source_host} to {dest_host}..."
                    )

                result = await client.clone_vm(
                    source_host=source_host,
                    dest_host=dest_host,
                    vm_name=vm_name,
                    new_name=new_name,
                    force=force,
                    dry_run=dry_run,
                    parallel=parallel,
                    compress=compress,
                    verify=verify,
                    preserve_mac=preserve_mac,
                    network_config=network_cfg,
                    network_mappings=mappings,
                    default_network=default_network,
                    bandwidth_limit=bandwidth_limit,
                    staged=staged,
                    resume=resume,
                    eject_cdrom=eject_cdrom,
                    progress_callback=progress_callback
                    if not ctx.obj["quiet"]
                    else None,
                )

                if not ctx.obj["quiet"]:
                    click.echo()  # New line after progress

                if staged or resume is not None:
                    if dry_run and result.success:
                        click.echo(f"{SUCCESS_MARKER} Staged clone preflight passed")
                        return
                    if not dry_run and result.operation_id:
                        click.echo(f"Clone operation ID: {result.operation_id}")

                if result.success:
                    click.echo(
                        f"{SUCCESS_MARKER} Successfully cloned VM '{vm_name}' to '{result.new_vm_name}'"
                    )
                    click.echo(f"  Duration: {result.duration:.1f}s")
                    click.echo(f"  Bytes transferred: {result.bytes_transferred}")

                    if result.warnings:
                        for warning in result.warnings:
                            click.echo(f"  Warning: {warning}", err=True)
                else:
                    click.echo(f"{FAIL_MARKER} Clone failed: {result.error}", err=True)
                    sys.exit(1)

        except KVMCloneError as e:
            click.echo(f"{ERROR_MARKER} Error: {e}", err=True)
            sys.exit(e.error_code)
        except OSError as e:
            click.echo(f"{ERROR_MARKER} System error: {e}", err=True)
            sys.exit(1)

    asyncio.run(run_clone())


@cli.command()
@click.argument("source_host")
@click.argument("dest_host")
@click.argument("vm_name")
@click.option("--target-name", "-t", help="Target VM name on destination")
@click.option("--checkpoint", is_flag=True, help="Create checkpoint before sync")
@click.option(
    "--delta-only", is_flag=True, default=True, help="Transfer only changed blocks"
)
@click.option("--bandwidth-limit", "-b", help='Bandwidth limit (e.g., "100M", "1G")')
@click.option("--ssh-key", "-k", help="SSH private key path")
@click.option(
    "--timeout",
    type=int,
    default=DEFAULT_OPERATION_TIMEOUT,
    help="Operation timeout in seconds",
)
@click.option(
    "--allow-disk-mismatch",
    is_flag=True,
    help="Allow sync even if disk counts don't match (may lose data)",
)
@click.pass_context
def sync(
    ctx: Any,
    source_host: str,
    dest_host: str,
    vm_name: str,
    target_name: str | None,
    checkpoint: bool,
    delta_only: bool,
    bandwidth_limit: str | None,
    ssh_key: str | None,
    timeout: int,
    allow_disk_mismatch: bool,
) -> None:
    """Synchronize an existing VM between hosts (incremental transfer)."""

    async def run_sync() -> None:
        try:
            # Create client
            client_config = ctx.obj["config"].copy()
            if ssh_key:
                client_config["ssh_key_path"] = ssh_key

            async with KVMCloneClient(config=client_config, timeout=timeout) as client:
                if not ctx.obj["quiet"]:
                    click.echo(
                        f"Synchronizing VM '{vm_name}' from {source_host} to {dest_host}..."
                    )

                result = await client.sync_vm(
                    source_host=source_host,
                    dest_host=dest_host,
                    vm_name=vm_name,
                    target_name=target_name,
                    checkpoint=checkpoint,
                    delta_only=delta_only,
                    bandwidth_limit=bandwidth_limit,
                    allow_disk_mismatch=allow_disk_mismatch,
                    progress_callback=progress_callback
                    if not ctx.obj["quiet"]
                    else None,
                )

                if not ctx.obj["quiet"]:
                    click.echo()  # New line after progress

                if result.success:
                    click.echo(
                        f"{SUCCESS_MARKER} Successfully synchronized VM '{vm_name}'"
                    )
                    click.echo(f"  Duration: {result.duration:.1f}s")
                    click.echo(f"  Bytes transferred: {result.bytes_transferred}")
                    click.echo(f"  Blocks synchronized: {result.blocks_synchronized}")
                else:
                    click.echo(f"{FAIL_MARKER} Sync failed: {result.error}", err=True)
                    sys.exit(1)

        except KVMCloneError as e:
            click.echo(f"{ERROR_MARKER} Error: {e}", err=True)
            sys.exit(e.error_code)
        except OSError as e:
            click.echo(f"{ERROR_MARKER} System error: {e}", err=True)
            sys.exit(1)

    asyncio.run(run_sync())


@cli.command()
@click.argument("hosts", nargs=-1)
@click.option(
    "--status",
    "-s",
    type=click.Choice(["all", "running", "stopped", "paused"]),
    default="all",
    help="Filter by status",
)
@click.option("--ssh-key", "-k", help="SSH private key path")
@click.pass_context
def list_vms(
    ctx: Any,
    hosts: tuple[str, ...],
    status: str,
    ssh_key: str | None,
) -> None:
    """List virtual machines on specified hosts."""

    async def run_list() -> None:
        try:
            if not hosts:
                hosts_list = ["localhost"]
            else:
                hosts_list = list(hosts)

            # Create client
            client_config = ctx.obj["config"].copy()
            if ssh_key:
                client_config["ssh_key_path"] = ssh_key

            # Get output format from global context
            output_format = ctx.obj.get("output_format", "text")

            async with KVMCloneClient(config=client_config) as client:
                results = await client.list_vms(hosts_list, status_filter=status)

                if output_format in ("text", "table"):
                    for host, vms in results.items():
                        click.echo(f"\n{host}:")
                        if isinstance(vms, str):
                            click.echo(f"  {ERROR_MARKER} {vms}")
                            continue
                        if vms:
                            click.echo(
                                f"{'Name':<20} {'State':<10} {'Memory':<8} {'vCPUs':<6}"
                            )
                            click.echo("-" * 50)
                            for vm in vms:
                                click.echo(
                                    f"{vm.name:<20} {vm.state.value:<10} {vm.memory:<8} {vm.vcpus:<6}"
                                )
                        else:
                            click.echo("  No VMs found")
                elif output_format == "json":
                    import json

                    # Convert to JSON-serializable format
                    json_data: dict[str, Any] = {}
                    for host, vms in results.items():
                        if isinstance(vms, str):
                            json_data[host] = {"error": vms}
                            continue
                        json_data[host] = [
                            {
                                "name": vm.name,
                                "state": vm.state.value,
                                "memory": vm.memory,
                                "vcpus": vm.vcpus,
                                "uuid": vm.uuid,
                            }
                            for vm in vms
                        ]
                    click.echo(json.dumps(json_data, indent=2))

        except KVMCloneError as e:
            click.echo(f"{ERROR_MARKER} Error: {e}", err=True)
            sys.exit(e.error_code)
        except OSError as e:
            click.echo(f"{ERROR_MARKER} System error: {e}", err=True)
            sys.exit(1)

    asyncio.run(run_list())


@cli.group()
def config() -> None:
    """Manage configuration settings."""


@config.command("show")
@click.pass_context
def config_show(ctx: Any) -> None:
    """Display current configuration."""
    config_data = ctx.obj["config"]
    if config_data:
        click.echo(yaml.dump(config_data, default_flow_style=False))
    else:
        click.echo("No configuration found")


@config.command("init")
@click.option("--config-dir", default="~/.kvm-clone", help="Configuration directory")
def config_init(config_dir: str) -> None:
    """Initialize default configuration."""
    config_path = Path(config_dir).expanduser()
    config_path.mkdir(parents=True, exist_ok=True)

    config_file = config_path / "config.yaml"

    # Generate config that matches AppConfig schema
    default_config = {
        "ssh_key_path": None,
        "default_timeout": DEFAULT_OPERATION_TIMEOUT,
        "log_level": "INFO",
        "known_hosts_file": None,
        "default_parallel_transfers": 4,
        "default_bandwidth_limit": None,
    }

    with open(config_file, "w") as f:
        yaml.dump(default_config, f, default_flow_style=False)

    click.echo(f"Configuration initialized at {config_file}")


cli.add_command(move)
cli.add_command(move_recover)


if __name__ == "__main__":
    cli()
