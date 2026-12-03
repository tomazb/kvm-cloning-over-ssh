"""Resumable cold movement of a stopped KVM guest."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from uuid import UUID, uuid4

from .move_host import Host, MoveError
from .move_plan import (
    MoveFile,
    MovePlan,
    check_conflicts,
    destination_matches,
    image_info,
    network_sources,
    read_xml,
    source_config,
)

DESTINATION_LOCK = "/var/tmp/kvm-clone-move-define.lock"
PHASES = {
    "planned",
    "fencing",
    "fenced",
    "defining",
    "complete",
    "rolling_back",
    "rolled_back",
}


@dataclass
class MoveState:
    operation: str
    plan: MovePlan
    phase: str = "planned"

    @property
    def source_lock(self) -> str:
        return f"/var/tmp/kvm-clone-move-{self.plan.uuid}.lock"

    @property
    def staging_dir(self) -> str:
        return str(
            PurePosixPath(self.plan.final_dir).parent / f".kvm-clone-{self.operation}"
        )


def new_move(plan: MovePlan) -> MoveState:
    return MoveState(str(uuid4()), plan)


def default_journal(operation: str) -> Path:
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state_home / "kvm-clone" / "moves" / f"{operation}.json"


@contextmanager
def lock_journal(path: Path) -> Iterator[None]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(
        path.with_suffix(path.suffix + ".lock"),
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
        0o600,
    )
    with os.fdopen(fd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise MoveError(f"Another process is using journal {path}") from exc
        yield


def write_journal(path: Path, state: MoveState, *, create: bool = False) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".move-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump({"version": 1, **asdict(state)}, file, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        if create:
            os.link(temporary, path)
        else:
            os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_journal(path: Path) -> MoveState:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        operation = str(UUID(data["operation"]))
        if data["version"] != 1 or data["phase"] not in PHASES:
            raise ValueError("Unsupported move journal version or phase")
        plan = data["plan"]
        if str(UUID(plan["uuid"])) != plan["uuid"]:
            raise ValueError("Invalid domain UUID")
        plan["files"] = [MoveFile(**item) for item in plan["files"]]
        return MoveState(operation, MovePlan(**plan), data["phase"])
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise MoveError(f"Invalid move journal {path}: {exc}") from exc


def set_phase(path: Path, state: MoveState, phase: str) -> None:
    state.phase = phase
    write_journal(path, state)


def marker_owner(host: Host, path: str) -> str | None:
    if host.test("-L", path):
        return host.output("readlink", "--", path)
    if host.exists(path):
        raise MoveError(f"{host.endpoint}: unexpected object at {path}")
    return None


def claim_source(source: Host, state: MoveState) -> None:
    owner = marker_owner(source, state.source_lock)
    if owner is None and state.phase == "planned":
        source.run("ln", "-sT", "--", state.operation, state.source_lock)
        owner = marker_owner(source, state.source_lock)
    if owner != state.operation:
        raise MoveError(
            f"{source.endpoint}: source move lock is missing or belongs to another operation"
        )


def claim_destination(target: Host, state: MoveState) -> None:
    owner = marker_owner(target, DESTINATION_LOCK)
    if owner is None:
        target.run("ln", "-sT", "--", state.operation, DESTINATION_LOCK)
        owner = marker_owner(target, DESTINATION_LOCK)
    if owner != state.operation:
        raise MoveError(
            f"{target.endpoint}: another destination cutover is in progress"
        )


def release_marker(host: Host, path: str, operation: str) -> None:
    if host.test("-L", path) and host.output("readlink", "--", path) == operation:
        host.run("rm", "--", path)


def release_locks(source: Host, target: Host, state: MoveState) -> None:
    release_marker(target, DESTINATION_LOCK, state.operation)
    release_marker(source, state.source_lock, state.operation)


def check_source_config(source: Host, plan: MovePlan) -> None:
    if source_config(source, plan.uuid) != (plan.uuid, plan.source_xml, plan.autostart):
        raise MoveError("Source definition or autostart changed since preflight")


def check_endpoints(source: Host, target: Host, plan: MovePlan) -> None:
    if source.identity() != plan.source_id or target.identity() != plan.destination_id:
        raise MoveError("Source or destination host identity changed since preflight")


def validate_directory(target: Host, directory: str) -> None:
    if target.test("-L", directory) or not target.test("-d", directory):
        raise MoveError(f"{target.endpoint}: expected a real directory at {directory}")


def verify_file(
    source: Host, target: Host, item: MoveFile, path: str, timeout: int
) -> None:
    if (
        source.file_sizes(item.source)[0] != item.size
        or target.file_sizes(path)[0] != item.size
    ):
        raise MoveError(f"File length changed while copying {item.source}")
    if source.checksum(item.source, timeout) != target.checksum(path, timeout):
        raise MoveError(f"SHA-256 mismatch for {item.source} -> {path}")
    if (
        item.format is not None
        and image_info(target, path, item.format) != item.virtual_size
    ):
        raise MoveError(f"Unexpected virtual size for {path}")
    if item.format == "qcow2":
        target.run("qemu-img", "check", "-f", "qcow2", path, timeout=timeout)


def verify_published(source: Host, target: Host, state: MoveState) -> None:
    plan = state.plan
    directory = plan.final_dir
    validate_directory(target, directory)
    if marker_owner(target, f"{directory}/.kvm-clone-owner") != state.operation:
        raise MoveError(
            f"Destination storage belongs to another operation at {directory}"
        )
    if target.exists(state.staging_dir):
        raise MoveError(f"Both staging and final storage exist for {state.operation}")
    for item in plan.files:
        verify_file(
            source, target, item, f"{directory}/{item.filename}", plan.transfer_timeout
        )


def publish_files(source: Host, target: Host, state: MoveState) -> None:
    plan = state.plan
    directory = plan.final_dir
    stage = state.staging_dir
    parent = str(PurePosixPath(directory).parent)
    if target.local_path(parent) != parent:
        raise MoveError(
            f"Destination storage directory changed since preflight: {parent}"
        )
    if target.exists(directory):
        verify_published(source, target, state)
    else:
        if not target.exists(stage):
            target.run("mkdir", "-m", "0700", "--", stage)
        validate_directory(target, stage)
        owner_path = f"{stage}/.kvm-clone-owner"
        owner = marker_owner(target, owner_path)
        if owner is None and not target.output("ls", "-A", "--", stage):
            target.run("ln", "-sT", "--", state.operation, owner_path)
            owner = marker_owner(target, owner_path)
        if owner != state.operation:
            raise MoveError(f"Staging storage belongs to another operation at {stage}")

        if source.identity(plan.transfer_host) != plan.destination_id:
            raise MoveError("The rsync receiver now resolves to a different host")
        for item in plan.files:
            destination = f"{stage}/{item.filename}"
            if target.exists(destination):
                target.file_sizes(destination)
            if (
                source.local_path(item.source) != item.source
                or source.file_sizes(item.source)[0] != item.size
            ):
                raise MoveError(f"Source file changed since preflight: {item.source}")
            source.copy_file(
                item.source, plan.transfer_host, destination, plan.transfer_timeout
            )
            verify_file(source, target, item, destination, plan.transfer_timeout)

        target.run("chmod", "0711", "--", stage)
        # Both directories have the same parent. A collision leaves staging intact.
        target.run("mv", "-nT", "--", stage, directory)
        if (
            target.exists(stage)
            or marker_owner(target, f"{directory}/.kvm-clone-owner") != state.operation
        ):
            raise MoveError(f"Could not publish staging without replacing {directory}")
    if target.exists("/sys/fs/selinux/enforce"):
        target.run("restorecon", "-RF", directory)
    target.run("sync", "-f", "--", directory, timeout=plan.transfer_timeout)


def verify_definition(target: Host, plan: MovePlan) -> None:
    actual = read_xml(target.virsh("dumpxml", "--inactive", "--domain", plan.uuid))
    if not destination_matches(actual, read_xml(plan.target_xml)):
        raise MoveError("Destination definition does not match the saved move plan")


def resume_move(path: Path, state: MoveState) -> None:
    plan = state.plan
    if state.phase in {"rolling_back", "rolled_back"}:
        raise MoveError(f"This move is {state.phase.replace('_', ' ')}")
    source = Host(plan.source, plan.timeout)
    target = Host(plan.destination, plan.timeout)
    check_endpoints(source, target, plan)
    if state.phase == "complete":
        verify_definition(target, plan)
        release_locks(source, target, state)
        return

    claim_source(source, state)
    if state.phase == "planned":
        check_source_config(source, plan)
        check_conflicts(target, read_xml(plan.target_xml))
        if target.exists(plan.final_dir):
            raise MoveError(f"Destination storage already exists at {plan.final_dir}")
        set_phase(path, state, "fencing")

    if state.phase == "fencing":
        if plan.uuid in source.domain_uuids():
            check_source_config(source, plan)
            keep_nvram = ("--keep-nvram",) if plan.nvram else ()
            source.virsh("undefine", "--domain", plan.uuid, *keep_nvram)
        if plan.uuid in source.domain_uuids():
            raise MoveError(
                "Source domain is still present. Destination activation is blocked."
            )
        set_phase(path, state, "fenced")

    if plan.uuid in source.domain_uuids():
        raise MoveError("Source domain reappeared. Destination activation is blocked.")
    if state.phase == "fenced":
        check_conflicts(target, read_xml(plan.target_xml))
        publish_files(source, target, state)

    claim_destination(target, state)
    if state.phase == "defining" and plan.uuid in target.domain_uuids():
        # A previous define request may have succeeded before SSH disconnected.
        verify_definition(target, plan)
    else:
        expected = read_xml(plan.target_xml)
        check_conflicts(target, expected)
        network_sources(target, expected, {})
        if plan.uuid in source.domain_uuids():
            raise MoveError(
                "Source domain reappeared. Destination activation is blocked."
            )
        if state.phase == "defining":
            verify_published(source, target, state)
        set_phase(path, state, "defining")
        target.virsh("define", "--validate", "/dev/stdin", input_text=plan.target_xml)
        verify_definition(target, plan)

    set_phase(path, state, "complete")
    release_locks(source, target, state)


def rollback_move(path: Path, state: MoveState) -> None:
    if state.phase in {"defining", "complete"}:
        raise MoveError(
            "Destination definition was attempted. Reconcile target state and any guest writes before restoring the source."
        )
    plan = state.plan
    source = Host(plan.source, plan.timeout)
    target = Host(plan.destination, plan.timeout)
    check_endpoints(source, target, plan)
    if state.phase == "rolled_back":
        release_locks(source, target, state)
        return

    has_lock = marker_owner(source, state.source_lock) == state.operation
    if state.phase == "planned":
        # No source domain mutation was requested by this operation.
        set_phase(path, state, "rolled_back")
        if has_lock:
            release_locks(source, target, state)
        return
    if not has_lock:
        raise MoveError(
            "The source move lock is missing or belongs to another operation"
        )

    check_conflicts(target, read_xml(plan.target_xml))
    set_phase(path, state, "rolling_back")
    if plan.uuid not in source.domain_uuids():
        source.virsh("define", "--validate", "/dev/stdin", input_text=plan.source_xml)
    uid, xml, autostart = source_config(source, plan.uuid)
    if uid != plan.uuid or not destination_matches(
        read_xml(xml), read_xml(plan.source_xml)
    ):
        raise MoveError("The source definition conflicts with the original move plan")
    if autostart != plan.autostart:
        source.virsh(
            "autostart",
            "--domain",
            plan.uuid,
            *(("--disable",) if not plan.autostart else ()),
        )
    set_phase(path, state, "rolled_back")
    release_locks(source, target, state)
