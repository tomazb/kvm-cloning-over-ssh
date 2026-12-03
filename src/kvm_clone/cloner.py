"""
VM cloning operations.

This module handles the actual VM cloning process including disk image transfer
and VM definition creation.
"""

from __future__ import annotations

import asyncio
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from .clone_storage import clone_staged, eject_cdrom_media
from .exceptions import (
    KVMCloneError,
    LibvirtError,
    TransferError,
    ValidationError,
    VMNotFoundError,
)
from .libvirt_wrapper import LibvirtWrapper
from .logging import logger
from .models import (
    CloneOptions,
    CloneResult,
    DiskInfo,
    OperationType,
    ProgressInfo,
    ValidationResult,
)
from .move_host import MoveError
from .move_plan import resolve_network_overrides, rewrite_network_interfaces
from .progress import create_disk_progress_info
from .security import CommandBuilder, SecurityValidator
from .transport import SSHTransport


class VMCloner:
    """Handles VM cloning operations."""

    def __init__(self, transport: SSHTransport, libvirt_wrapper: LibvirtWrapper):
        """Initialize VM cloner."""
        self.transport = transport
        self.libvirt = libvirt_wrapper

    async def clone(
        self,
        source_host: str,
        dest_host: str,
        vm_name: str,
        clone_options: CloneOptions,
        progress_callback: Callable[[ProgressInfo], None] | None = None,
    ) -> CloneResult:
        """
        Clone a virtual machine from source to destination host.

        Args:
            source_host: Source host (hostname or IP)
            dest_host: Destination host (hostname or IP)
            vm_name: Name of VM to clone
            clone_options: Cloning options
            progress_callback: Callback for progress updates

        Returns:
            CloneResult: Result of the clone operation
        """
        operation_id = str(uuid.uuid4())
        start_time = datetime.now()
        new_vm_name = clone_options.new_name or f"{vm_name}_clone"

        logger.info(
            f"Starting clone operation {operation_id}: {vm_name} from {source_host} to {dest_host}",
            operation_id=operation_id,
            vm_name=vm_name,
            source_host=source_host,
            dest_host=dest_host,
        )

        try:
            CommandBuilder.validate_bandwidth_limit(clone_options.bandwidth_limit)
            if clone_options.resume is not None:
                try:
                    operation_id = str(uuid.UUID(clone_options.resume))
                except ValueError as exc:
                    operation_id = ""
                    raise ValidationError(
                        "Resume requires a valid clone operation ID"
                    ) from exc

            if clone_options.staged or clone_options.resume is not None:
                size = await clone_staged(
                    self.transport,
                    self.libvirt,
                    source_host,
                    dest_host,
                    vm_name,
                    new_vm_name,
                    clone_options,
                    operation_id,
                )
                return CloneResult(
                    operation_id=operation_id,
                    success=True,
                    vm_name=vm_name,
                    new_vm_name=new_vm_name,
                    source_host=source_host,
                    dest_host=dest_host,
                    duration=(datetime.now() - start_time).total_seconds(),
                    bytes_transferred=size,
                )

            # Validate prerequisites
            validation = await self.validate_prerequisites(
                source_host, dest_host, vm_name, clone_options
            )
            if not validation.valid:
                error_msg = f"Validation failed: {'; '.join(validation.errors)}"
                logger.error(
                    error_msg,
                    operation_id=operation_id,
                    validation_errors=validation.errors,
                )
                return CloneResult(
                    operation_id=operation_id,
                    success=False,
                    vm_name=vm_name,
                    new_vm_name=new_vm_name,
                    source_host=source_host,
                    dest_host=dest_host,
                    duration=0.0,
                    bytes_transferred=0,
                    error=error_msg,
                    validation=validation,
                )

            if clone_options.dry_run:
                logger.info(
                    f"Dry run completed for {operation_id}", operation_id=operation_id
                )
                return CloneResult(
                    operation_id=operation_id,
                    success=True,
                    vm_name=vm_name,
                    new_vm_name=new_vm_name,
                    source_host=source_host,
                    dest_host=dest_host,
                    duration=0.0,
                    bytes_transferred=0,
                    validation=validation,
                )

            # Get VM information from source
            async with self.transport.connect(source_host) as source_conn:
                try:
                    vm_info = await self.libvirt.get_vm_info(source_conn, vm_name)
                except LibvirtError as e:
                    raise VMNotFoundError(vm_name, source_host) from e

                # Clone VM definition
                new_xml = await self.libvirt.clone_vm_definition(
                    source_conn, vm_name, new_vm_name, clone_options.preserve_mac
                )
                root = ET.fromstring(new_xml)
                if (
                    clone_options.network_mappings
                    or clone_options.default_network is not None
                ):
                    try:
                        normalized, default_target = resolve_network_overrides(
                            clone_options.network_mappings,
                            clone_options.default_network,
                        )
                        rewrite_network_interfaces(
                            root, normalized, default_target, strict=False
                        )
                    except (MoveError, ValueError) as exc:
                        raise ValidationError(str(exc)) from exc
                ejected_cdrom_targets: set[str] = set()
                if clone_options.eject_cdrom:
                    for disk_elem in root.findall("./devices/disk"):
                        if disk_elem.get("device") == "cdrom":
                            target_elem = disk_elem.find("target")
                            if target_elem is not None and target_elem.get("dev"):
                                ejected_cdrom_targets.add(target_elem.get("dev", ""))
                            eject_cdrom_media(disk_elem)

                disks_to_transfer = [
                    disk
                    for disk in vm_info.disks
                    if not (
                        clone_options.eject_cdrom
                        and (
                            disk.device == "cdrom"
                            or disk.target in ejected_cdrom_targets
                        )
                    )
                ]

                # Transfer disk images and collect path mappings
                disk_path_mappings = {}  # old_path -> new_path mapping

                # Use semaphore for parallel transfers with concurrency limit
                semaphore = asyncio.Semaphore(clone_options.parallel)

                async def transfer_disk_with_limit(
                    index: int, disk: DiskInfo
                ) -> tuple[str, str, int]:
                    """Transfer a single disk with semaphore limiting."""
                    async with semaphore:
                        if progress_callback:
                            progress_callback(
                                create_disk_progress_info(
                                    operation_id=operation_id,
                                    operation_type=OperationType.CLONE,
                                    disk_index=index,
                                    total_disks=len(disks_to_transfer),
                                    bytes_transferred=0,  # Individual disk progress
                                    total_bytes=disk.size,
                                    disk_path=disk.path,
                                )
                            )

                        dest_path = await self._transfer_disk_image(
                            source_host,
                            dest_host,
                            disk.path,
                            new_vm_name,
                            progress_callback,
                            operation_id,
                            bandwidth_limit=clone_options.bandwidth_limit,
                        )
                        return (disk.path, dest_path, disk.size)

                # Transfer all disks in parallel with concurrency limit
                tasks = [
                    transfer_disk_with_limit(i, disk)
                    for i, disk in enumerate(disks_to_transfer)
                ]
                results = await asyncio.gather(*tasks)

                # Collect mappings and total transferred bytes
                transferred_bytes = 0
                for old_path, new_path, size in results:
                    disk_path_mappings[old_path] = new_path
                    transferred_bytes += size

                # Update XML with new disk paths using ElementTree
                for disk_elem in root.findall(".//disk[@type='file']"):
                    source_elem = disk_elem.find("source")
                    if source_elem is not None:
                        old_path = source_elem.get("file", "")
                        if old_path in disk_path_mappings:
                            source_elem.set("file", disk_path_mappings[old_path])

                new_xml = ET.tostring(root, encoding="unicode")

                # Create VM on destination
                async with self.transport.connect(dest_host) as dest_conn:
                    await self.libvirt.create_vm_from_xml(dest_conn, new_xml)

            duration = (datetime.now() - start_time).total_seconds()

            logger.info(
                f"Clone operation {operation_id} completed successfully",
                operation_id=operation_id,
                duration=duration,
            )

            return CloneResult(
                operation_id=operation_id,
                success=True,
                vm_name=vm_name,
                new_vm_name=new_vm_name,
                source_host=source_host,
                dest_host=dest_host,
                duration=duration,
                bytes_transferred=transferred_bytes,
                validation=validation,
                warnings=validation.warnings,
            )

        except (KVMCloneError, OSError) as e:
            duration = (datetime.now() - start_time).total_seconds()
            logger.error(
                f"Clone operation {operation_id} failed: {e}",
                operation_id=operation_id,
                exc_info=True,
            )

            return CloneResult(
                operation_id=operation_id,
                success=False,
                vm_name=vm_name,
                new_vm_name=new_vm_name,
                source_host=source_host,
                dest_host=dest_host,
                duration=duration,
                bytes_transferred=0,
                error=str(e),
            )

    async def validate_prerequisites(
        self,
        source_host: str,
        dest_host: str,
        vm_name: str,
        clone_options: CloneOptions,
    ) -> ValidationResult:
        """
        Validate prerequisites for cloning operation.

        Args:
            source_host: Source host
            dest_host: Destination host
            vm_name: VM name to clone
            clone_options: Clone options

        Returns:
            ValidationResult: Validation results
        """
        errors: list[str] = []
        warnings: list[str] = []
        vm_info = None

        try:
            try:
                resolve_network_overrides(
                    clone_options.network_mappings, clone_options.default_network
                )
            except ValueError as e:
                errors.append(str(e))
                return ValidationResult(valid=False, errors=errors, warnings=warnings)

            # Verify source VM exists
            async with self.transport.connect(source_host) as source_conn:
                if not await self.libvirt.vm_exists(source_conn, vm_name):
                    errors.append(
                        f"VM '{vm_name}' not found on source host {source_host}"
                    )
                else:
                    # Get VM info for further validation
                    vm_info = await self.libvirt.get_vm_info(source_conn, vm_name)

                    # Check if VM is running
                    if vm_info.state.value == "running":
                        warnings.append(
                            f"VM '{vm_name}' is currently running. Consider stopping it before cloning."
                        )

            # Check destination
            new_vm_name = clone_options.new_name or f"{vm_name}_clone"
            async with self.transport.connect(dest_host) as dest_conn:
                if await self.libvirt.vm_exists(dest_conn, new_vm_name):
                    if not clone_options.force:
                        errors.append(
                            f"VM '{new_vm_name}' already exists on destination host {dest_host}"
                        )
                    else:
                        warnings.append(
                            f"VM '{new_vm_name}' will be overwritten on destination host"
                        )

                # Check destination resources
                try:
                    resources = await self.libvirt.get_host_resources(dest_conn)

                    # Validate memory: VM memory (MB) vs available memory (MB)
                    if vm_info is not None:
                        if resources.available_memory < vm_info.memory:
                            errors.append(
                                f"Insufficient memory on destination: "
                                f"available {resources.available_memory}MB, "
                                f"required {vm_info.memory}MB"
                            )

                        # Validate disk space: disk sizes (bytes) vs available disk (bytes)
                        total_disk_required = sum(
                            disk.size
                            for disk in vm_info.disks
                            if not (
                                clone_options.eject_cdrom and disk.device == "cdrom"
                            )
                        )
                        if resources.available_disk < total_disk_required:
                            available_gb = resources.available_disk / (1024**3)
                            required_gb = total_disk_required / (1024**3)
                            errors.append(
                                f"Insufficient disk space on destination: "
                                f"available {available_gb:.1f}GB, "
                                f"required {required_gb:.1f}GB"
                            )
                except (KVMCloneError, OSError) as e:
                    warnings.append(f"Could not check destination resources: {e}")

        except (KVMCloneError, OSError) as e:
            errors.append(f"Validation error: {e}")

        return ValidationResult(
            valid=len(errors) == 0, errors=errors, warnings=warnings
        )

    async def _transfer_disk_image(
        self,
        source_host: str,
        dest_host: str,
        source_path: str,
        new_vm_name: str,
        progress_callback: Callable[[ProgressInfo], None] | None,
        operation_id: str,
        *,
        bandwidth_limit: str | None = None,
    ) -> str:
        """
        Transfer a disk image from source to destination.

        Args:
            source_host: Source host
            dest_host: Destination host
            source_path: Source disk image path
            new_vm_name: New VM name for destination path
            progress_callback: Progress callback
            operation_id: Operation ID for progress tracking

        Returns:
            str: Destination path of transferred disk
        """
        try:
            # Validate inputs
            source_host = SecurityValidator.validate_ssh_hostname(source_host)
            dest_host = SecurityValidator.validate_ssh_hostname(dest_host)
            new_vm_name = SecurityValidator.validate_vm_name(new_vm_name)

            # Generate destination path with path traversal protection
            source_file = Path(source_path)
            base_dir = "/var/lib/libvirt/images"
            dest_filename = f"{new_vm_name}_{source_file.name}"
            dest_path = SecurityValidator.sanitize_path(dest_filename, base_dir)

            # Build secure command
            async with self.transport.connect(source_host) as source_conn:
                if dest_host == source_host:
                    # Local copy using secure command building
                    command = CommandBuilder.build_safe_command(
                        "cp {source} {dest}", source=source_path, dest=dest_path
                    )
                else:
                    # Remote copy using secure rsync command
                    command = self.transport.build_rsync_command(
                        source_path=source_path,
                        dest_path=dest_path,
                        dest_host=dest_host,
                        bandwidth_limit=bandwidth_limit,
                    )

                _stdout, stderr, exit_code = await source_conn.execute_command(command)

                if exit_code != 0:
                    raise TransferError(
                        f"Transfer failed: {stderr}", source_host, dest_host
                    )

            return dest_path

        except ValidationError as e:
            raise TransferError(f"Validation error: {e}", source_host, dest_host) from e
        except (KVMCloneError, OSError) as e:
            raise TransferError(str(e), source_host, dest_host) from e
