"""
Main client class for KVM cloning operations.

This module implements the primary interface for KVM virtual machine cloning
and synchronization operations over SSH connections.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from types import TracebackType
from typing import Any

from typing_extensions import Self

from .cloner import VMCloner
from .exceptions import KVMCloneError
from .libvirt_wrapper import LibvirtWrapper
from .models import (
    CloneOptions,
    CloneResult,
    OperationStatus,
    OperationStatusEnum,
    OperationType,
    ProgressInfo,
    SyncOptions,
    SyncResult,
    VMInfo,
)
from .sync import VMSynchronizer
from .transport import SSHTransport


class KVMCloneClient:
    """
    Main client for KVM cloning operations.

    Args:
        config (Optional[Dict[str, Any]]): Configuration dictionary
        ssh_key_path (Optional[str]): Path to SSH private key
        timeout (int): Default operation timeout in seconds

    Attributes:
        config (Dict[str, Any]): Current configuration
        timeout (int): Operation timeout

    Raises:
        ConfigurationError: If configuration is invalid
        ConnectionError: If unable to establish connections
    """

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        ssh_key_path: str | None = None,
        timeout: int = 3600,
    ) -> None:
        """Initialize the KVM clone client."""
        self.config = config or self._load_default_config()
        self.timeout = timeout
        self.ssh_key_path = ssh_key_path or self.config.get("ssh_key_path")
        self.logger = logging.getLogger(__name__)

        # Initialize components
        self.transport = SSHTransport(key_path=self.ssh_key_path, timeout=timeout)
        self.libvirt = LibvirtWrapper()
        self.cloner = VMCloner(self.transport, self.libvirt)
        self.synchronizer = VMSynchronizer(self.transport, self.libvirt)

        # Operation tracking
        self._operations: dict[str, OperationStatus] = {}

    def _load_default_config(self) -> dict[str, Any]:
        """Load default configuration."""
        return {
            "ssh_key_path": None,
            "ssh_port": 22,
            "parallel_transfers": 4,
            "verify_transfers": True,
            "compress_transfers": False,
            "timeout": 3600,
        }

    async def clone_vm(
        self,
        source_host: str,
        dest_host: str,
        vm_name: str,
        *,
        new_name: str | None = None,
        force: bool = False,
        dry_run: bool = False,
        parallel: int = 4,
        compress: bool = False,
        verify: bool = True,
        preserve_mac: bool = False,
        network_config: dict[str, Any] | None = None,
        network_mappings: dict[tuple[str, str], tuple[str, str]] | None = None,
        default_network: str | None = None,
        bandwidth_limit: str | None = None,
        staged: bool = False,
        resume: str | None = None,
        eject_cdrom: bool = False,
        progress_callback: Callable[[ProgressInfo], None] | None = None,
    ) -> CloneResult:
        """
        Clone a virtual machine from source to destination host.

        Args:
            source_host: Source host (hostname or IP)
            dest_host: Destination host (hostname or IP)
            vm_name: Name of VM to clone
            new_name: Name for cloned VM (default: {vm_name}_clone)
            force: Overwrite existing VM
            dry_run: Show what would be done without executing
            parallel: Number of parallel transfers
            compress: Enable compression during transfer
            verify: Verify integrity after transfer
            preserve_mac: Preserve MAC addresses
            network_config: Custom network configuration
            network_mappings: Explicit network/bridge mappings keyed by (kind, name)
            default_network: Fallback destination network for unmapped NICs
            bandwidth_limit: Rate limit per remote rsync transfer
            staged: Stage and verify files before defining the clone
            resume: Operation ID of a staged clone to resume
            eject_cdrom: Detach CD-ROM media in the cloned VM definition
            progress_callback: Callback for progress updates

        Returns:
            CloneResult: Result of the clone operation
        """
        clone_options = CloneOptions(
            new_name=new_name,
            force=force,
            dry_run=dry_run,
            parallel=parallel,
            compress=compress,
            verify=verify,
            preserve_mac=preserve_mac,
            network_config=network_config,
            network_mappings=dict(network_mappings or {}),
            default_network=default_network,
            bandwidth_limit=(
                bandwidth_limit
                if bandwidth_limit is not None
                else self.config.get("bandwidth_limit")
            ),
            staged=staged,
            resume=resume,
            eject_cdrom=eject_cdrom,
        )

        result = await self.cloner.clone(
            source_host=source_host,
            dest_host=dest_host,
            vm_name=vm_name,
            clone_options=clone_options,
            progress_callback=progress_callback,
        )

        # Track operation status
        self._operations[result.operation_id] = OperationStatus(
            operation_id=result.operation_id,
            operation_type=OperationType.CLONE,
            status=OperationStatusEnum.COMPLETED
            if result.success
            else OperationStatusEnum.FAILED,
            result=result,
            completed=datetime.now(),
        )
        return result

    async def sync_vm(
        self,
        source_host: str,
        dest_host: str,
        vm_name: str,
        *,
        target_name: str | None = None,
        checkpoint: bool = False,
        delta_only: bool = True,
        bandwidth_limit: str | None = None,
        allow_disk_mismatch: bool = False,
        progress_callback: Callable[[ProgressInfo], None] | None = None,
    ) -> SyncResult:
        """
        Synchronize an existing VM between hosts (incremental transfer).

        Args:
            source_host: Source host (hostname or IP)
            dest_host: Destination host (hostname or IP)
            vm_name: Name of VM to synchronize
            target_name: Target VM name on destination
            checkpoint: Create checkpoint before sync
            delta_only: Transfer only changed blocks
            bandwidth_limit: Bandwidth limit (e.g., '100M', '1G')
            allow_disk_mismatch: Allow sync even if disk counts don't match
            progress_callback: Callback for progress updates

        Returns:
            SyncResult: Result of the sync operation
        """
        sync_options = SyncOptions(
            target_name=target_name,
            checkpoint=checkpoint,
            delta_only=delta_only,
            bandwidth_limit=bandwidth_limit,
            allow_disk_mismatch=allow_disk_mismatch,
        )

        result = await self.synchronizer.sync(
            source_host=source_host,
            dest_host=dest_host,
            vm_name=vm_name,
            sync_options=sync_options,
            progress_callback=progress_callback,
        )
        self._operations[result.operation_id] = OperationStatus(
            operation_id=result.operation_id,
            operation_type=OperationType.SYNC,
            status=OperationStatusEnum.COMPLETED
            if result.success
            else OperationStatusEnum.FAILED,
            result=result,
            completed=datetime.now(),
        )
        return result

    async def list_vms(
        self, hosts: list[str], *, status_filter: str | None = None
    ) -> dict[str, list[VMInfo] | str]:
        """
        List virtual machines on specified hosts.
        Queries all hosts concurrently for better performance.

        Args:
            hosts: List of hosts to query
            status_filter: Filter by status ('all', 'running', 'stopped', 'paused')

        Returns:
            Dict mapping host names to either lists of VM information or error strings
        """

        async def query_host(host: str) -> tuple[str, list[VMInfo] | str]:
            """Query a single host and return result."""
            try:
                async with self.transport.connect(host) as conn:
                    vms = await self.libvirt.list_vms(conn, status_filter)
                    return (host, vms)
            except (KVMCloneError, OSError) as e:
                error_msg = f"Failed to list VMs: {e}"
                self.logger.exception(f"{error_msg} on {host}")
                return (host, error_msg)

        # Query all hosts concurrently
        tasks = [query_host(host) for host in hosts]
        results_list = await asyncio.gather(*tasks)

        # Convert list of tuples to dict
        results = dict(results_list)
        return results

    def get_operation_status(self, operation_id: str) -> OperationStatus | None:
        """
        Get status of a specific operation.

        Args:
            operation_id: Specific operation ID to check

        Returns:
            OperationStatus or None if not found
        """
        return self._operations.get(operation_id)

    def cancel_operation(self, operation_id: str) -> bool:
        """
        Cancel a running operation.

        Args:
            operation_id: Operation ID to cancel

        Returns:
            True if operation was cancelled, False otherwise
        """
        operation = self._operations.get(operation_id)
        if operation and operation.status == OperationStatusEnum.RUNNING:
            operation.status = OperationStatusEnum.CANCELLED
            return True
        return False

    def cleanup_failed_operations(self) -> list[str]:
        """
        Clean up failed operations and return their IDs.

        Returns:
            List of cleaned up operation IDs
        """
        failed_ops = [
            op_id
            for op_id, op in self._operations.items()
            if op.status == OperationStatusEnum.FAILED
        ]

        for op_id in failed_ops:
            del self._operations[op_id]

        return failed_ops

    async def __aenter__(self) -> Self:
        """Async context manager entry."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Async context manager exit - cleanup all connections."""
        try:
            # Close all SSH connections
            await self.transport.close_all()

            # Close all libvirt connections
            await self.libvirt.cleanup_stale_connections()

            # Also call libvirt's close_all for complete cleanup
            self.libvirt.close_all_connections()
        except (KVMCloneError, OSError):
            self.logger.exception("Error during cleanup")
