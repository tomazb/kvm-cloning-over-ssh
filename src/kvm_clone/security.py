"""
Security utilities for KVM cloning operations.

This module provides input validation, command sanitization, and path security
functions to prevent common security vulnerabilities.
"""

from __future__ import annotations

import re
import shlex
from copy import copy
from ipaddress import IPv6Address
from pathlib import Path
from typing import Any

import paramiko

from .exceptions import ValidationError


class SecurityValidator:
    """Security validation utilities."""

    # Valid patterns for various inputs
    VM_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$")
    HOSTNAME_PATTERN = re.compile(r"^[a-zA-Z0-9.-]+$")
    SNAPSHOT_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")

    @staticmethod
    def validate_vm_name(name: str) -> str:
        """
        Validate and sanitize VM name.

        Args:
            name: VM name to validate

        Returns:
            str: Validated VM name

        Raises:
            ValidationError: If VM name is invalid
        """
        if not name or not isinstance(name, str):
            raise ValidationError("VM name must be a non-empty string")

        if len(name) > 64:
            raise ValidationError("VM name must be 64 characters or less")

        if (
            not SecurityValidator.VM_NAME_PATTERN.match(name)
            or ".." in name
            or name.endswith(".")
        ):
            raise ValidationError(
                "VM name can only contain letters, numbers, underscores, hyphens, and single interior dots, and cannot start with a dot or hyphen"
            )

        return name

    @staticmethod
    def validate_hostname(hostname: str) -> str:
        """
        Validate and sanitize hostname.

        Args:
            hostname: Hostname to validate

        Returns:
            str: Validated hostname

        Raises:
            ValidationError: If hostname is invalid
        """
        if not hostname or not isinstance(hostname, str):
            raise ValidationError("Hostname must be a non-empty string")

        if len(hostname) > 253:
            raise ValidationError("Hostname must be 253 characters or less")

        if not SecurityValidator.HOSTNAME_PATTERN.match(hostname):
            raise ValidationError(
                "Hostname can only contain letters, numbers, dots, and hyphens"
            )

        return hostname

    @staticmethod
    def validate_ssh_hostname(hostname: str) -> str:
        """Accept a host alias, DNS name, or IPv6 address for SSH."""
        if hostname.startswith("[") and hostname.endswith("]"):
            hostname = hostname[1:-1]
        if ":" in hostname:
            try:
                address = IPv6Address(hostname)
                if address.scope_id is None or re.fullmatch(
                    r"[a-zA-Z0-9._-]+", address.scope_id
                ):
                    return hostname
            except ValueError:
                pass
        elif re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,252}", hostname):
            return hostname
        raise ValidationError("Invalid SSH hostname")

    @staticmethod
    def validate_ssh_username(username: str | None) -> str | None:
        if username is not None and not re.fullmatch(
            r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", username
        ):
            raise ValidationError("Invalid SSH username")
        return username

    @staticmethod
    def validate_snapshot_name(name: str) -> str:
        """
        Validate and sanitize snapshot name.

        Args:
            name: Snapshot name to validate

        Returns:
            str: Validated snapshot name

        Raises:
            ValidationError: If snapshot name is invalid
        """
        if not name or not isinstance(name, str):
            raise ValidationError("Snapshot name must be a non-empty string")

        if len(name) > 64:
            raise ValidationError("Snapshot name must be 64 characters or less")

        if not SecurityValidator.SNAPSHOT_NAME_PATTERN.match(name):
            raise ValidationError(
                "Snapshot name can only contain letters, numbers, underscores, and hyphens"
            )

        return name

    @staticmethod
    def sanitize_path(path: str, base_dir: str | None = None) -> str:
        """
        Sanitize and validate file path to prevent path traversal attacks.

        Args:
            path: File path to sanitize
            base_dir: Base directory to restrict access to

        Returns:
            str: Sanitized path

        Raises:
            ValidationError: If path is invalid or attempts traversal
        """
        if not path or not isinstance(path, str):
            raise ValidationError("Path must be a non-empty string")

        # Convert to Path object for normalization
        path_obj = Path(path)

        # If base_dir is provided, ensure path stays within it
        if base_dir:
            base_path = Path(base_dir).resolve()
            try:
                resolved_path = (base_path / path_obj).resolve()
                # Use is_relative_to when available (Py >=3.9); fallback to commonpath
                try:
                    is_within = resolved_path.is_relative_to(base_path)
                except AttributeError:
                    from os.path import commonpath

                    is_within = commonpath([str(base_path), str(resolved_path)]) == str(
                        base_path
                    )
                if not is_within:
                    raise ValidationError(f"Path traversal detected: {path}")
                return str(resolved_path)
            except (OSError, ValueError) as e:
                raise ValidationError(f"Invalid path: {path}") from e

        # Basic path validation without base directory restriction
        try:
            normalized_path = path_obj.resolve()
            return str(normalized_path)
        except (OSError, ValueError) as e:
            raise ValidationError(f"Invalid path: {path}") from e


class CommandBuilder:
    """Secure command building utilities."""

    @staticmethod
    def build_safe_command(template: str, **kwargs: Any) -> str:
        """
        Build a safe shell command with properly quoted parameters.

        Args:
            template: Command template with {param} placeholders
            **kwargs: Parameters to substitute in template

        Returns:
            str: Safe command with quoted parameters
        """
        # Quote all parameters to prevent injection
        quoted_kwargs = {}
        for key, value in kwargs.items():
            if value is not None:
                quoted_kwargs[key] = shlex.quote(str(value))
            else:
                quoted_kwargs[key] = ""

        return template.format(**quoted_kwargs)

    @staticmethod
    def validate_bandwidth_limit(bandwidth_limit: str | None) -> None:
        if bandwidth_limit is not None and not re.fullmatch(
            r"[0-9]+[KMG]?", bandwidth_limit
        ):
            raise ValidationError(f"Invalid bandwidth limit format: {bandwidth_limit}")

    @staticmethod
    def build_rsync_command(
        source_path: str,
        dest_path: str,
        dest_host: str | None = None,
        bandwidth_limit: str | None = None,
        additional_options: list[str] | None = None,
        *,
        dest_port: int = 22,
        dest_user: str | None = None,
    ) -> str:
        """
        Build a safe rsync command.

        Args:
            source_path: Source file/directory path
            dest_path: Destination file/directory path
            dest_host: Destination host (for remote sync)
            bandwidth_limit: Bandwidth limit (e.g., "100M")
            additional_options: Additional rsync options
            dest_port: SSH port for the remote receiver
            dest_user: SSH user for the remote receiver

        Returns:
            str: Safe rsync command
        """
        cmd_parts = ["rsync", "-avz", "--progress"]

        # Add bandwidth limit if specified
        CommandBuilder.validate_bandwidth_limit(bandwidth_limit)
        if bandwidth_limit is not None:
            cmd_parts.extend(["--bwlimit", bandwidth_limit])

        # Add additional options if provided
        if additional_options:
            for option in additional_options:
                # Basic validation for rsync options
                if not re.match(r"^--?[a-zA-Z0-9-]+(?:=.+)?$", option):
                    raise ValidationError(f"Invalid rsync option: {option}")
                cmd_parts.append(option)

        dest_target = dest_path
        if dest_host:
            host = SecurityValidator.validate_ssh_hostname(dest_host)
            user = SecurityValidator.validate_ssh_username(dest_user)
            if not 1 <= dest_port <= 65535:
                raise ValidationError("SSH port must be between 1 and 65535")
            shell = shlex.join(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "StrictHostKeyChecking=yes",
                    "-o",
                    "ForwardAgent=no",
                    "-o",
                    f"HostName={host}",
                    "-p",
                    str(dest_port),
                ]
            )
            address = f"[{host}]" if ":" in host else host
            prefix = f"{user}@" if user else ""
            dest_target = f"{prefix}{address}:{dest_path}"
            cmd_parts.extend(["-s", "-e", shell])

        cmd_parts.extend(["--", source_path, dest_target])
        return shlex.join(cmd_parts)

    @staticmethod
    def build_virsh_command(action: str, vm_name: str, *args: Any) -> str:
        """
        Build a safe virsh command.

        Args:
            action: Virsh action (e.g., "snapshot-create-as")
            vm_name: VM name
            *args: Additional arguments

        Returns:
            str: Safe virsh command
        """
        # Validate action
        valid_actions = {
            "snapshot-create-as",
            "snapshot-delete",
            "snapshot-list",
            "dominfo",
            "list",
            "start",
            "shutdown",
            "destroy",
        }

        if action not in valid_actions:
            raise ValidationError(f"Invalid virsh action: {action}")

        # Validate VM name
        vm_name = SecurityValidator.validate_vm_name(vm_name)

        # Build command with quoted parameters
        cmd_parts = ["virsh", action, shlex.quote(vm_name)]

        for arg in args:
            if arg is not None:
                cmd_parts.append(shlex.quote(str(arg)))

        return " ".join(cmd_parts)


class KnownHostsPolicy(paramiko.MissingHostKeyPolicy):
    """
    Custom SSH host key policy that reads from known_hosts file.

    This policy verifies host keys against a known_hosts file (default: ~/.ssh/known_hosts).
    It also supports session-only trusted hosts that bypass verification.
    """

    def __init__(
        self,
        known_hosts_file: str | None = None,
        trusted_hosts: set | None = None,
    ):
        """
        Initialize the known hosts policy.

        Args:
            known_hosts_file: Path to known_hosts file (default: ~/.ssh/known_hosts)
            trusted_hosts: Set of hostnames to trust for this session only
        """
        self._known_hosts_file = known_hosts_file or str(
            Path.home() / ".ssh" / "known_hosts"
        )
        self._trusted_hosts: set = trusted_hosts or set()
        self._trusted_endpoint: str | None = None
        self._host_keys = paramiko.HostKeys()

        # Load known hosts file if it exists
        known_hosts_path = Path(self._known_hosts_file).expanduser()
        if known_hosts_path.exists():
            try:
                self._host_keys.load(str(known_hosts_path))
            except OSError:
                # File exists but couldn't be read - continue with empty keys
                pass

    def for_endpoint(self, alias: str, host: str, port: int) -> KnownHostsPolicy:
        """Scope alias-based trust to one resolved Paramiko connection."""
        alias_key = alias if port == 22 else f"[{alias}]:{port}"
        if alias not in self._trusted_hosts and alias_key not in self._trusted_hosts:
            return self
        policy = copy(self)
        policy._trusted_endpoint = host if port == 22 else f"[{host}]:{port}"
        return policy

    def missing_host_key(
        self, client: paramiko.SSHClient, hostname: str, key: paramiko.PKey
    ) -> None:
        """
        Handle missing host key.

        Args:
            client: SSHClient instance
            hostname: Remote hostname
            key: Host key

        Raises:
            paramiko.SSHException: If host key is not trusted
        """
        # Check if host is in the session trust list
        if hostname in self._trusted_hosts:
            return

        # Check if we have this host in known_hosts
        # Try both the hostname and potential IP variants
        stored_keys = self._host_keys.lookup(hostname)
        if stored_keys is not None:
            stored_key = stored_keys.get(key.get_name())
            if stored_key is not None:
                if stored_key == key:
                    return
                raise paramiko.SSHException(
                    f"Host key mismatch for {hostname}! "
                    f"This could indicate a man-in-the-middle attack."
                )

        if hostname == self._trusted_endpoint:
            return

        # Host not found - reject by default
        raise paramiko.SSHException(
            f"Host '{hostname}' not found in known hosts file "
            f"({self._known_hosts_file}). Use --trust-host to add it."
        )

    def add_trusted_host(self, hostname: str) -> None:
        """Add a host to the session trust list."""
        self._trusted_hosts.add(hostname)


class SSHSecurity:
    """SSH security utilities."""

    # Shared policy instance for session-based trust
    _policy: KnownHostsPolicy | None = None

    @classmethod
    def get_known_hosts_policy(
        cls,
        known_hosts_file: str | None = None,
        trusted_hosts: set | None = None,
    ) -> KnownHostsPolicy:
        """
        Get a secure SSH host key policy.

        Uses a shared policy instance to maintain session-based trusted hosts.

        Args:
            known_hosts_file: Path to known_hosts file (default: ~/.ssh/known_hosts)
            trusted_hosts: Set of hostnames to trust for this session only

        Returns:
            KnownHostsPolicy: Secure host key policy that reads known_hosts
        """
        if cls._policy is None:
            cls._policy = KnownHostsPolicy(
                known_hosts_file=known_hosts_file,
                trusted_hosts=trusted_hosts,
            )
        else:
            # Add any new trusted hosts to existing policy
            if trusted_hosts:
                for host in trusted_hosts:
                    cls._policy.add_trusted_host(host)
        return cls._policy

    @classmethod
    def add_trusted_host(cls, hostname: str) -> None:
        """
        Add a host to the session trust list.

        Args:
            hostname: Host to trust for this session
        """
        if cls._policy is None:
            cls._policy = KnownHostsPolicy(trusted_hosts={hostname})
        else:
            cls._policy.add_trusted_host(hostname)

    @classmethod
    def reset_policy(cls) -> None:
        """Reset the shared policy (useful for testing)."""
        cls._policy = None

    @staticmethod
    def validate_ssh_key_path(key_path: str) -> str:
        """
        Validate SSH private key path.

        Args:
            key_path: Path to SSH private key

        Returns:
            str: Validated key path

        Raises:
            ValidationError: If key path is invalid
        """
        if not key_path:
            raise ValidationError("SSH key path cannot be empty")

        key_file = Path(key_path).expanduser()

        if not key_file.exists():
            raise ValidationError(f"SSH key file not found: {key_path}")

        if not key_file.is_file():
            raise ValidationError(f"SSH key path is not a file: {key_path}")

        # Check file permissions (should be readable only by owner)
        stat_info = key_file.stat()
        if stat_info.st_mode & 0o077:
            raise ValidationError(
                f"SSH key file has insecure permissions: {key_path}. "
                "Key files should be readable only by the owner (chmod 600)."
            )

        return str(key_file)
