"""Checked OpenSSH commands for cold moves."""

from __future__ import annotations

import re
import shlex
import stat
import subprocess
from dataclasses import dataclass
from pathlib import PurePosixPath

from .exceptions import KVMCloneError

SSH = (
    "ssh",
    "-T",
    "-oBatchMode=yes",
    "-oStrictHostKeyChecking=yes",
    "-oForwardAgent=no",
    "-oConnectTimeout=15",
    "-oServerAliveInterval=20",
    "-oServerAliveCountMax=3",
)


class MoveError(KVMCloneError):
    """The cold move could not safely proceed."""


def ssh_endpoint(value: str) -> str:
    """Accept an OpenSSH alias, hostname or user@hostname."""
    if not re.fullmatch(
        r"(?:[a-zA-Z0-9_][\w.-]*@)?[a-zA-Z0-9][a-zA-Z0-9_.-]*", value, re.ASCII
    ):
        raise MoveError(f"Invalid SSH endpoint {value!r}. Use an SSH alias for IPv6.")
    return value


def absolute_path(value: str) -> str:
    if (
        not value.startswith("/")
        or value.startswith("//")
        or ".." in PurePosixPath(value).parts
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise MoveError(f"Expected an absolute Linux path, got {value!r}")
    return str(PurePosixPath(value))


@dataclass(frozen=True)
class Host:
    endpoint: str
    timeout: int

    def __post_init__(self) -> None:
        ssh_endpoint(self.endpoint)

    def run(
        self,
        *args: str,
        input_text: str | None = None,
        allowed: tuple[int, ...] = (0,),
        timeout: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        command = shlex.join(("env", "LC_ALL=C", *args))
        try:
            result = subprocess.run(
                [*SSH, "--", self.endpoint, command],
                input=input_text,
                stdin=subprocess.DEVNULL if input_text is None else None,
                capture_output=True,
                text=True,
                timeout=timeout or self.timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise MoveError(f"{self.endpoint}: {args[0]} failed: {exc}") from exc
        if result.returncode not in allowed:
            detail = result.stderr.strip() or result.stdout.strip()
            raise MoveError(
                f"{self.endpoint}: {shlex.join(args[:3])} exited "
                f"{result.returncode}: {detail}"
            )
        return result

    def output(self, *args: str) -> str:
        return self.run(*args).stdout.strip()

    def virsh(self, *args: str, input_text: str | None = None) -> str:
        return self.run(
            "virsh", "-c", "qemu:///system", *args, input_text=input_text
        ).stdout.strip()

    def domain_info(self, domain: str) -> dict[str, str]:
        output = self.virsh("dominfo", "--domain", domain)
        return {
            key.strip(): value.strip()
            for line in output.splitlines()
            for key, separator, value in [line.partition(":")]
            if separator
        }

    def domain_uuids(self) -> set[str]:
        return set(self.virsh("list", "--all", "--uuid").splitlines())

    def endpoint_output(self, *args: str, through: str | None = None) -> str:
        if through is None:
            return self.output(*args)
        return self.output(*SSH, "--", ssh_endpoint(through), shlex.join(args))

    def identity(self, through: str | None = None) -> str:
        value = self.endpoint_output("cat", "/etc/machine-id", through=through)
        if not re.fullmatch(r"[a-f0-9]{32}", value):
            raise MoveError(f"Could not identify Linux host {through or self.endpoint}")
        return value

    def uid(self, through: str | None = None) -> int:
        value = self.endpoint_output("id", "-u", through=through)
        if not re.fullmatch(r"[0-9]+", value):
            raise MoveError(
                f"Could not determine the SSH account on {through or self.endpoint}"
            )
        return int(value)

    def test(self, *args: str) -> bool:
        return self.run("test", *args, allowed=(0, 1)).returncode == 0

    def exists(self, path: str) -> bool:
        return self.test("-e", path) or self.test("-L", path)

    def local_path(self, path: str) -> str:
        resolved = absolute_path(
            self.output("realpath", "-e", "--", absolute_path(path))
        )
        fstype = self.output("findmnt", "-n", "-o", "FSTYPE", "--target", resolved)
        if (
            not fstype
            or fstype.startswith("fuse")
            or fstype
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
            raise MoveError(f"{self.endpoint}: {resolved} needs local file storage")
        return resolved

    def file_sizes(self, path: str) -> tuple[int, int]:
        if self.test("-L", path):
            raise MoveError(f"{self.endpoint}: unexpected symlink {path}")
        try:
            mode, size, blocks, block_size = self.output(
                "stat", "-Lc", "%f %s %b %B", "--", path
            ).split()
            if stat.S_ISREG(int(mode, 16)):
                return int(size), int(blocks) * int(block_size)
        except ValueError as exc:
            raise MoveError(
                f"{self.endpoint}: unreadable file metadata for {path}"
            ) from exc
        raise MoveError(f"{self.endpoint}: expected a regular file at {path}")

    def checksum(self, path: str, timeout: int) -> str:
        result = self.run("sha256sum", "--", path, timeout=timeout).stdout
        digest = result.split(maxsplit=1)[0].removeprefix("\\") if result else ""
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise MoveError(f"{self.endpoint}: could not read SHA-256 for {path}")
        return digest

    def copy_file(self, source: str, endpoint: str, target: str, timeout: int) -> None:
        self.run(
            "rsync",
            "-sptS",
            "--checksum",
            "--partial-dir=.rsync-partial",
            "-e",
            shlex.join(SSH),
            "--",
            source,
            f"{ssh_endpoint(endpoint)}:{target}",
            timeout=timeout,
        )
