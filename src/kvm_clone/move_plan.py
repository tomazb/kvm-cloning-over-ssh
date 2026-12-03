"""Read-only preflight and domain XML translation for a cold move."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import PurePosixPath
from uuid import UUID
from xml.etree import ElementTree as ET

from .move_host import Host, MoveError, absolute_path
from .security import SecurityValidator

CPU_MODE_OVERRIDES = frozenset({"host-passthrough", "host-model"})
VIDEO_MODELS = frozenset({"virtio", "vga", "qxl", "bochs", "none"})

NetworkTarget = tuple[str, str]
NetworkMappings = dict[tuple[str, str], NetworkTarget]


@dataclass(frozen=True)
class MoveFile:
    source: str
    filename: str
    size: int
    allocated: int
    format: str | None = None
    virtual_size: int | None = None


@dataclass(frozen=True)
class MovePlan:
    source: str
    destination: str
    transfer_host: str
    source_id: str
    destination_id: str
    name: str
    uuid: str
    autostart: bool
    source_xml: str
    target_xml: str
    final_dir: str
    files: list[MoveFile]
    available: int
    timeout: int
    transfer_timeout: int

    @property
    def nvram(self) -> bool:
        return any(item.format is None for item in self.files)


def read_xml(xml: str) -> ET.Element:
    try:
        return ET.fromstring(xml)
    except ET.ParseError as exc:
        raise MoveError(f"Invalid libvirt XML: {exc}") from exc


def source_config(source: Host, domain: str) -> tuple[str, str, bool]:
    info = source.domain_info(domain)
    if info.get("Persistent") != "yes" or info.get("State") != "shut off":
        raise MoveError(
            f"{domain} must be a persistent, shut-off guest on {source.endpoint}"
        )
    if info.get("Managed save") != "no":
        raise MoveError(f"{domain} has or may have a managed-save image")
    try:
        identifier = str(UUID(info["UUID"]))
        autostart = {"enable": True, "disable": False}[info["Autostart"]]
    except (KeyError, ValueError) as exc:
        raise MoveError(f"Could not read persistent identity of {domain}") from exc
    for cmd in ("snapshot-list", "checkpoint-list"):
        if source.virsh(cmd, "--domain", identifier, "--name"):
            raise MoveError(f"{domain} has snapshot or checkpoint metadata")
    config = source.virsh("dumpxml", "--inactive", "--domain", identifier)
    if read_xml(config).findtext("uuid") != identifier:
        raise MoveError(f"Domain UUID changed while inspecting {domain}")
    return identifier, config, autostart


def image_info(host: Host, path: str, image_format: str) -> int:
    try:
        info = json.loads(
            host.output("qemu-img", "info", "--output=json", "-f", image_format, path)
        )
        details = info.get("format-specific", {}).get("data", {})
        if (
            info.get("backing-filename")
            or details.get("data-file")
            or info.get("snapshots")
            or info.get("encrypted")
            or details.get("encrypt")
        ):
            raise MoveError(
                f"{path} requires a standalone, unencrypted image without snapshots"
            )
        size = info["virtual-size"]
        if info["format"] == image_format and isinstance(size, int) and size > 0:
            return size
    except (AttributeError, KeyError, ValueError, TypeError) as exc:
        raise MoveError(
            f"{host.endpoint}: unreadable qemu-img metadata for {path}"
        ) from exc
    raise MoveError(f"{host.endpoint}: unexpected image format or size for {path}")


def macs(root: ET.Element) -> set[str]:
    return {
        mac.get("address", "").lower()
        for mac in root.findall("./devices/interface/mac")
        if mac.get("address")
    }


def check_conflicts(
    target: Host, config: ET.Element, *, match_name: bool = True
) -> None:
    name = config.findtext("name")
    uid = config.findtext("uuid")
    assigned = macs(config)
    uuids = target.domain_uuids()
    if uid in uuids:
        raise MoveError(f"Destination already has the UUID of {name}")
    persistent = set(
        target.virsh("list", "--all", "--persistent", "--uuid").splitlines()
    )
    for existing in sorted(uuids):
        other = read_xml(target.virsh("dumpxml", "--domain", existing))
        if match_name and other.findtext("name") == name:
            raise MoveError(
                f"Destination already has a domain with the name or UUID of {name}"
            )
        addresses = macs(other)
        if existing in persistent:
            addresses |= macs(
                read_xml(target.virsh("dumpxml", "--inactive", "--domain", existing))
            )
        conflicts = addresses & assigned
        if conflicts:
            raise MoveError(
                f"Destination MAC collision: {', '.join(sorted(conflicts))}"
            )


def parse_network_target(value: str, default_kind: str) -> NetworkTarget:
    """Parse a network or bridge target string into (kind, name)."""
    if ":" in value:
        prefix, _, name = value.partition(":")
        if prefix not in {"network", "bridge"}:
            raise ValueError(
                f"Unsupported network target prefix {prefix!r}; "
                "use NAME, 'network:NAME', or 'bridge:NAME'"
            )
        kind = prefix
    else:
        kind, name = default_kind, value
    if (
        not name
        or name.startswith("-")
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in name)
    ):
        raise ValueError(f"Invalid destination {kind} name: {name!r}")
    if kind == "bridge" and (
        not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", name) or ".." in name
    ):
        raise ValueError(f"Invalid destination bridge name: {name!r}")
    return (kind, name)


def parse_network_mappings(
    networks: Iterable[str], bridges: Iterable[str]
) -> NetworkMappings:
    """Parse CLI --map-network and --map-bridge options."""
    mappings: NetworkMappings = {}
    for source_kind, values in (("network", networks), ("bridge", bridges)):
        for value in values:
            original, separator, replacement = value.partition("=")
            if (
                not separator
                or not original
                or not replacement
                or (source_kind, original) in mappings
            ):
                raise ValueError(
                    f"Use one SOURCE=DEST mapping per {source_kind}, got {value!r}"
                )
            mappings[(source_kind, original)] = parse_network_target(
                replacement, source_kind
            )
    return mappings


def normalize_network_mappings(
    mappings: Mapping[tuple[str, str], str | NetworkTarget],
) -> NetworkMappings:
    """Normalize explicit network/bridge mappings into validated (kind, name) targets."""
    normalized: NetworkMappings = {}
    for (src_kind, src_name), dest in mappings.items():
        if src_kind not in {"network", "bridge"} or not src_name:
            raise ValueError(
                f"Unsupported network mapping source: {(src_kind, src_name)!r}"
            )
        if isinstance(dest, tuple):
            kind_val, name_val = dest
            normalized[(src_kind, src_name)] = (
                parse_network_target(f"{kind_val}:{name_val}", src_kind)
                if kind_val
                else parse_network_target(name_val, src_kind)
            )
        else:
            normalized[(src_kind, src_name)] = parse_network_target(dest, src_kind)
    return normalized


def resolve_network_overrides(
    mappings: Mapping[tuple[str, str], str | NetworkTarget],
    default_network: str | None,
) -> tuple[NetworkMappings, NetworkTarget | None]:
    """Normalize explicit network mappings and optional fallback network target."""
    normalized = normalize_network_mappings(mappings)
    default_target = (
        parse_network_target(default_network, "network")
        if default_network is not None
        else None
    )
    return normalized, default_target


def rewrite_network_interfaces(
    root: ET.Element,
    mappings: Mapping[tuple[str, str], str | NetworkTarget],
    default_target: NetworkTarget | None = None,
    *,
    strict: bool = True,
) -> list[tuple[str, str, str | None, bool]]:
    """Apply explicit and fallback network/bridge rewrites to domain XML."""
    normalized = normalize_network_mappings(mappings)

    used: set[tuple[str, str]] = set()
    resolved: list[tuple[str, str, str | None, bool]] = []
    for nic in root.findall("./devices/interface"):
        kind = nic.get("type")
        source = nic.find("source")
        if (
            kind not in {"network", "bridge"}
            or source is None
            or nic.find("virtualport") is not None
            or nic.find("script") is not None
        ):
            if strict:
                raise MoveError(
                    f"Unsupported network interface type or attachment: {kind!r}"
                )
            continue
        assert kind is not None
        original = source.get(kind)
        if not original:
            if strict:
                raise MoveError(f"Missing network source for {kind} interface")
            continue
        key = (kind, original)
        remapped = False
        if key in normalized:
            used.add(key)
            target_kind, target_name = normalized[key]
            remapped = True
        elif default_target is not None:
            target_kind, target_name = default_target
            remapped = True
        else:
            target_kind, target_name = kind, original

        if (target_kind, target_name) != (kind, original):
            nic.set("type", target_kind)
            if target_kind != kind:
                source.attrib.pop(kind, None)
                if target_kind == "bridge":
                    source.attrib.pop("portgroup", None)
            source.set(target_kind, target_name)

        portgroup = source.get("portgroup") if target_kind == "network" else None
        resolved.append((target_kind, target_name, portgroup, remapped))

    if used != normalized.keys():
        raise MoveError(
            f"Network mappings do not match the domain XML: {sorted(normalized.keys() - used)}"
        )
    return resolved


def network_sources(
    target: Host,
    root: ET.Element,
    mappings: Mapping[tuple[str, str], str | NetworkTarget],
    *,
    default_target: NetworkTarget | None = None,
) -> None:
    resolved = rewrite_network_interfaces(root, mappings, default_target, strict=True)
    checked: set[tuple[str, str, str | None]] = set()
    for target_kind, target_name, portgroup, _ in resolved:
        entry = (target_kind, target_name, portgroup)
        if entry in checked:
            continue
        checked.add(entry)
        if target_kind == "bridge":
            if (
                not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", target_name)
                or ".." in target_name
                or not target.test("-d", f"/sys/class/net/{target_name}/bridge")
            ):
                raise MoveError(
                    f"{target.endpoint}: Linux bridge {target_name!r} is unavailable"
                )
        else:
            info = target.virsh("net-info", "--network", target_name)
            if not re.search(r"^Active:\s+yes\s*$", info, re.MULTILINE):
                raise MoveError(
                    f"{target.endpoint}: network {target_name!r} is inactive"
                )
            if portgroup:
                network_xml = read_xml(
                    target.virsh("net-dumpxml", "--network", target_name)
                )
                if not any(
                    x.get("name") == portgroup for x in network_xml.findall("portgroup")
                ):
                    raise MoveError(
                        f"{target.endpoint}: portgroup {portgroup!r} is missing on {target_name!r}"
                    )


def _machine_family(machine: str) -> str | None:
    if machine == "q35" or machine.startswith("pc-q35-"):
        return "q35"
    if (
        machine == "pc"
        or machine.startswith("pc-i440fx-")
        or re.fullmatch(r"pc-\d+(?:\.\d+)*", machine)
    ):
        return "i440fx"
    return None


def eject_cdrom_media(disk: ET.Element) -> bool:
    """Clear attached media from a CD-ROM disk element in place."""
    if disk.get("device") != "cdrom":
        return False
    had_media = False
    for tag in ("source", "backingStore", "auth", "encryption"):
        for child in list(disk.findall(tag)):
            if tag != "source" or len(child) or child.attrib:
                had_media = True
            disk.remove(child)
    if had_media and disk.get("type") != "file":
        disk.set("type", "file")
    return had_media


def _set_emulator(root: ET.Element, path: str) -> None:
    devices = root.find("devices")
    if devices is None:
        devices = ET.SubElement(root, "devices")
    emulator = devices.find("emulator")
    if emulator is None:
        emulator = ET.Element("emulator")
        devices.insert(0, emulator)
    emulator.text = path


def _apply_cpu_mode(root: ET.Element, mode: str) -> None:
    cpu = root.find("cpu")
    if cpu is None:
        cpu = ET.SubElement(root, "cpu")
    for tag in ("model", "vendor", "feature"):
        for child in list(cpu.findall(tag)):
            cpu.remove(child)
    cpu.attrib.clear()
    cpu.set("mode", mode)


def _supported_video_models(target_caps: ET.Element) -> set[str] | None:
    video_caps = target_caps.find("./devices/video")
    if video_caps is None:
        return None
    if video_caps.get("supported") == "no":
        return set()
    enum = video_caps.find("./enum[@name='modelType']")
    if enum is None:
        return None
    return {
        (value.text or "").strip()
        for value in enum.findall("value")
        if (value.text or "").strip()
    }


def _check_and_update_video(
    target: Host,
    target_caps: ET.Element,
    root: ET.Element,
    video: str | None,
) -> None:
    supported = _supported_video_models(target_caps)
    if video is not None:
        if video not in VIDEO_MODELS:
            raise MoveError(f"Unsupported video model: {video!r}")
        if supported is not None and video not in supported:
            raise MoveError(
                f"{target.endpoint}: destination does not support video model {video!r}"
            )
        for video_elem in root.findall("./devices/video"):
            model = video_elem.find("model")
            if model is None:
                model = ET.SubElement(video_elem, "model")
            if model.get("type") == video:
                continue
            preserved = {
                key: value
                for key in ("heads", "primary")
                if (value := model.get(key)) is not None
            }
            model.attrib.clear()
            model.set("type", video)
            for key, value in preserved.items():
                model.set(key, value)
            for parent in (model, video_elem):
                for accel in list(parent.findall("acceleration")):
                    parent.remove(accel)
        return

    if supported is None:
        return
    for model in root.findall("./devices/video/model"):
        model_type = (model.get("type") or "").strip()
        if model_type and model_type not in supported:
            raise MoveError(
                f"{target.endpoint}: destination does not support video model {model_type!r} "
                "(pass --video to override)"
            )


def _check_cpu(
    source: Host,
    target: Host,
    root: ET.Element,
    target_caps: ET.Element,
    source_args: tuple[str, ...],
    target_args: tuple[str, ...],
    source_emulator: str | None,
    target_emulator: str | None,
    *,
    allow_host_passthrough: bool,
    cpu_mode: str | None,
) -> None:
    if cpu_mode is not None:
        if cpu_mode not in CPU_MODE_OVERRIDES:
            raise MoveError(f"Unsupported CPU mode override: {cpu_mode!r}")
        cpu_caps = target_caps.find("./cpu")
        if (
            cpu_caps is not None
            and cpu_caps.find(f"./mode[@name={cpu_mode!r}][@supported='yes']") is None
        ):
            raise MoveError(
                f"{target.endpoint}: destination does not support {cpu_mode} CPU mode"
            )
        _apply_cpu_mode(root, cpu_mode)
        return

    cpu = root.find("cpu")
    if cpu is None:
        return
    mode = cpu.get("mode", "custom")
    if mode == "host-passthrough":
        if not allow_host_passthrough:
            raise MoveError(
                "Host-passthrough CPUs require an explicit portable CPU configuration "
                "(or pass --allow-host-passthrough)"
            )
        cpu_caps = target_caps.find("./cpu")
        if (
            cpu_caps is not None
            and cpu_caps.find("./mode[@name='host-passthrough'][@supported='yes']")
            is None
        ):
            raise MoveError(
                f"{target.endpoint}: destination does not support host-passthrough CPU mode"
            )
        return
    if mode == "host-model":
        caps = read_xml(
            source.virsh(
                "domcapabilities",
                *source_args,
                *(("--emulatorbin", source_emulator) if source_emulator else ()),
            )
        )
        host_model = caps.find("./cpu/mode[@name='host-model'][@supported='yes']")
        if host_model is None or host_model.find("model") is None:
            raise MoveError("Cannot determine the source host CPU model from libvirt")
        guest_cpu = ET.Element("cpu", mode="custom", match="exact")
        guest_cpu.extend(
            deepcopy(child)
            for child in host_model
            if child.tag in {"model", "vendor", "feature"}
        )
        required_features = {
            child.get("name"): child for child in cpu.findall("feature")
        }
        for child in guest_cpu.findall("feature"):
            if child.get("name") in required_features:
                guest_cpu.remove(child)
        guest_cpu.extend(deepcopy(child) for child in required_features.values())
        cpu = guest_cpu
    elif mode != "custom":
        raise MoveError(f"Unsupported guest CPU mode {mode!r}")
    if cpu.find("model") is not None:
        target.virsh(
            "hypervisor-cpu-compare",
            "/dev/stdin",
            "--error",
            *target_args,
            *(("--emulator", target_emulator) if target_emulator else ()),
            input_text=ET.tostring(cpu, encoding="unicode"),
        )
    elif mode == "custom" and cpu.findall("feature"):
        raise MoveError("CPU features without an explicit CPU model cannot be compared")


def check_hypervisor(
    source: Host,
    target: Host,
    root: ET.Element,
    *,
    allow_host_passthrough: bool = False,
    machine_type: str | None = None,
    emulator: str | None = None,
    cpu_mode: str | None = None,
    video: str | None = None,
) -> None:
    os_type = root.find("./os/type")
    if os_type is None or os_type.text != "hvm" or root.get("type") != "kvm":
        raise MoveError("Only persistent KVM HVM guests are supported")
    arch = os_type.get("arch")
    source_machine = os_type.get("machine")
    if not arch or not source_machine:
        raise MoveError("The domain XML must specify architecture and machine type")
    if machine_type is not None:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", machine_type):
            raise MoveError(f"Invalid machine type: {machine_type!r}")
        if machine_type != source_machine:
            source_family = _machine_family(source_machine)
            target_family = _machine_family(machine_type)
            if (
                source_family is None
                or target_family is None
                or source_family != target_family
            ):
                raise MoveError(
                    f"Cannot switch machine chipset family from {source_machine!r} to "
                    f"{machine_type!r}; convert guest controllers and PCI addresses before moving"
                )
        target_machine = machine_type
        os_type.set("machine", target_machine)
    else:
        target_machine = source_machine

    source_args = ("--arch", arch, "--machine", source_machine, "--virttype", "kvm")
    target_args = ("--arch", arch, "--machine", target_machine, "--virttype", "kvm")
    raw_emulator = root.findtext("./devices/emulator")
    source_emulator = (
        raw_emulator.strip() if raw_emulator and raw_emulator.strip() else None
    )

    target_emulator: str | None
    if emulator == "auto":
        target_caps = read_xml(target.virsh("domcapabilities", *target_args))
        resolved = (target_caps.findtext("./path") or "").strip()
        if not resolved:
            raise MoveError(
                f"{target.endpoint}: destination libvirt did not report a default KVM emulator path"
            )
        target_emulator = absolute_path(resolved)
        _set_emulator(root, target_emulator)
    elif emulator is not None:
        target_emulator = absolute_path(emulator)
        target_caps = read_xml(
            target.virsh(
                "domcapabilities", *target_args, "--emulatorbin", target_emulator
            )
        )
        _set_emulator(root, target_emulator)
    else:
        try:
            target_caps = read_xml(
                target.virsh(
                    "domcapabilities",
                    *target_args,
                    *(("--emulatorbin", source_emulator) if source_emulator else ()),
                )
            )
            target_emulator = source_emulator
        except MoveError as exc:
            if source_emulator is not None and source.test("-L", source_emulator):
                try:
                    canonical = absolute_path(
                        source.output("realpath", "-e", "--", source_emulator)
                    )
                except MoveError:
                    raise exc from None
                if canonical == source_emulator:
                    raise
                target_caps = read_xml(
                    target.virsh(
                        "domcapabilities", *target_args, "--emulatorbin", canonical
                    )
                )
                target_emulator = canonical
                _set_emulator(root, target_emulator)
            else:
                raise

    _check_cpu(
        source,
        target,
        root,
        target_caps,
        source_args,
        target_args,
        source_emulator,
        target_emulator,
        allow_host_passthrough=allow_host_passthrough,
        cpu_mode=cpu_mode,
    )
    _check_and_update_video(target, target_caps, root, video)


def destination_matches(root: ET.Element, expected: ET.Element) -> bool:
    def disks(config: ET.Element) -> dict[str | None, tuple[str | None, str | None]]:
        result = {}
        for disk in config.findall("./devices/disk"):
            if disk.get("device", "disk") == "disk":
                target = disk.find("target")
                source = disk.find("source")
                driver = disk.find("driver")
                if target is not None and source is not None:
                    result[target.get("dev")] = (
                        source.get("file"),
                        driver.get("type") if driver is not None else None,
                    )
        return result

    def interfaces(config: ET.Element) -> set[tuple[str, str, str]]:
        result = set()
        for nic in config.findall("./devices/interface"):
            mac = nic.find("mac")
            source = nic.find("source")
            kind = nic.get("type", "")
            if mac is not None and source is not None:
                result.add((mac.get("address", "").lower(), kind, source.get(kind, "")))
        return result

    def cdrom_sources(
        config: ET.Element,
    ) -> dict[str | None, tuple[tuple[str, str], ...]]:
        result = {}
        for disk in config.findall("./devices/disk"):
            if disk.get("device", "disk") == "cdrom":
                target = disk.find("target")
                source = disk.find("source")
                if (
                    target is not None
                    and source is not None
                    and (len(source) or source.attrib)
                ):
                    result[target.get("dev")] = tuple(sorted(source.attrib.items()))
        return result

    def nvram_path(config: ET.Element) -> str | None:
        nvram = config.find("./os/nvram")
        if nvram is None:
            return None
        source = nvram.find("source")
        return source.get("file") if source is not None else nvram.text

    return (
        root.findtext("name") == expected.findtext("name")
        and root.findtext("uuid") == expected.findtext("uuid")
        and interfaces(root) == interfaces(expected)
        and disks(root) == disks(expected)
        and cdrom_sources(root) == cdrom_sources(expected)
        and nvram_path(root) == nvram_path(expected)
    )


def image_files(
    source: Host,
    target: Host,
    root: ET.Element,
    final: str,
    *,
    eject_cdrom: bool = False,
) -> list[MoveFile]:
    files: list[MoveFile] = []
    targets: set[str] = set()
    sources: set[str] = set()
    for disk in root.findall("./devices/disk"):
        device = disk.get("device", "disk")
        path_element = disk.find("source")
        if device == "cdrom":
            if eject_cdrom:
                eject_cdrom_media(disk)
                continue
            if path_element is None or (
                not len(path_element) and not path_element.attrib
            ):
                continue
        if (
            device != "disk"
            or disk.get("type") != "file"
            or path_element is None
            or disk.find("shareable") is not None
            or disk.find(".//dataStore") is not None
            or disk.find(".//encryption") is not None
        ):
            hint = (
                " (pass --eject-cdrom to detach CD-ROM media)"
                if device == "cdrom"
                else ""
            )
            raise MoveError(
                f"Unsupported disk or media type: {device!r}, {disk.get('type')!r}{hint}"
            )
        backing = disk.find("backingStore")
        if backing is not None and (len(backing) or backing.attrib):
            raise MoveError("External backing chains require a separate transfer path")
        driver = disk.find("driver")
        target_element = disk.find("target")
        label = target_element.get("dev", "") if target_element is not None else ""
        image_format = driver.get("type", "") if driver is not None else ""
        if image_format not in {"raw", "qcow2"} or not re.fullmatch(
            r"[a-zA-Z0-9_-]+", label
        ):
            raise MoveError(f"Unsupported format or target for disk {label!r}")
        path = source.local_path(path_element.get("file", ""))
        if label in targets or path in sources:
            raise MoveError(f"Repeated disk target or source file for {label}")
        targets.add(label)
        sources.add(path)
        size, allocated = source.file_sizes(path)
        virtual_size = image_info(source, path, image_format)
        filename = f"{label}.{image_format}"
        files.append(
            MoveFile(path, filename, size, allocated, image_format, virtual_size)
        )
        path_element.set("file", f"{final}/{filename}")

    if not files:
        raise MoveError("No supported disk images found in the domain XML")

    os_xml = root.find("os")
    assert os_xml is not None
    loader = os_xml.find("loader")
    nvram = os_xml.find("nvram")
    if os_xml.find("varstore") is not None:
        raise MoveError("UEFI varstore devices require a separate transfer path")
    if nvram is None and (os_xml.get("firmware") == "efi" or loader is not None):
        raise MoveError(
            "UEFI guests need an explicit loader and an existing NVRAM file"
        )
    if nvram is not None:
        if loader is None or loader.get("readonly") != "yes" or not loader.text:
            raise MoveError("UEFI guests need an explicit read-only firmware loader")
        firmware = absolute_path(loader.text)
        if source.checksum(firmware, source.timeout) != target.checksum(
            firmware, target.timeout
        ):
            raise MoveError(f"UEFI firmware differs on the destination at {firmware}")
        template = nvram.get("template")
        if template and not target.test("-r", absolute_path(template)):
            raise MoveError(
                f"UEFI NVRAM template is unavailable on the destination: {template}"
            )
        nv_source = nvram.find("source")
        nv_path = nv_source.get("file") if nv_source is not None else nvram.text
        if nvram.get("type", "file") != "file" or not nv_path:
            raise MoveError("Only file-based UEFI NVRAM is supported")
        nv_path = source.local_path(nv_path)
        if nv_path in sources:
            raise MoveError("The NVRAM file is also attached as a guest disk")
        size, allocated = source.file_sizes(nv_path)
        filename = "nvram.fd"
        files.append(MoveFile(nv_path, filename, size, allocated))
        if nv_source is None:
            nvram.text = f"{final}/{filename}"
        else:
            nv_source.set("file", f"{final}/{filename}")
    return files


def free_bytes(target: Host, directory: str) -> int:
    try:
        return int(
            target.output("df", "--output=avail", "-B1", "--", directory).splitlines()[
                -1
            ]
        )
    except (IndexError, ValueError) as exc:
        raise MoveError(
            f"{target.endpoint}: could not read available space at {directory}"
        ) from exc


def check_receiver(
    source: Host, target: Host, transfer_host: str, target_id: str
) -> None:
    if source.identity(transfer_host) != target_id:
        raise MoveError(
            f"The rsync receiver {transfer_host!r} resolves to a different host"
        )
    receiver_uid = source.uid(transfer_host)
    if receiver_uid != target.uid():
        raise MoveError(
            f"The rsync receiver {transfer_host!r} uses a different account than controller SSH. "
            "Use the same destination account for controller SSH and rsync."
        )


def build_plan(
    source: Host,
    target: Host,
    name: str,
    storage_dir: str,
    transfer_host: str,
    mappings: Mapping[tuple[str, str], str | NetworkTarget],
    transfer_timeout: int,
    *,
    allow_host_passthrough: bool = False,
    eject_cdrom: bool = False,
    machine_type: str | None = None,
    emulator: str | None = None,
    cpu_mode: str | None = None,
    video: str | None = None,
    default_network: str | None = None,
) -> MovePlan:
    SecurityValidator.validate_vm_name(name)
    default_target: NetworkTarget | None = None
    if default_network is not None:
        try:
            default_target = parse_network_target(default_network, "network")
        except ValueError as exc:
            raise MoveError(str(exc)) from exc
    source_id, target_id = source.identity(), target.identity()
    if source_id == target_id:
        raise MoveError("Source and destination resolve to the same host")
    check_receiver(source, target, transfer_host, target_id)
    identifier, original, autostart = source_config(source, name)
    root = read_xml(original)
    if root.findtext("name") != name:
        raise MoveError("The source guest name changed during inspection")
    for element in (
        "./devices/hostdev",
        "./devices/filesystem",
        "./devices/tpm",
        "./devices/shmem",
        "./devices/memory[@model='nvdimm']",
        "./devices/memory[@model='virtio-pmem']",
        "./launchSecurity",
        "./os/kernel",
        "./os/initrd",
        "./os/dtb",
        "./numatune",
        "./cputune/vcpupin",
        "./cputune/emulatorpin",
        "./cputune/iothreadpin",
        "./seclabel[@type='static']",
        "{http://libvirt.org/schemas/domain/qemu/1.0}commandline",
        "{http://libvirt.org/schemas/domain/qemu/1.0}override",
    ):
        if root.find(element) is not None:
            raise MoveError(f"The cold move does not support {element}")

    for kind in ("channel", "serial", "parallel", "console"):
        for device in root.findall(f"./devices/{kind}"):
            source_elem = device.find("source")
            log_elem = device.find("log")
            if (
                device.get("type") in {"dev", "file", "pipe"}
                or (source_elem is not None and source_elem.get("path"))
                or (log_elem is not None and log_elem.get("file"))
            ):
                raise MoveError(
                    f"Host-bound {kind} device paths require destination configuration"
                )
    directory = target.local_path(storage_dir)
    if not target.test("-d", directory) or not target.test("-w", directory):
        raise MoveError(
            f"{target.endpoint}: storage directory is not writable: {directory}"
        )
    final = str(PurePosixPath(directory) / f"{name}-{identifier}")
    if target.exists(final):
        raise MoveError(
            f"{target.endpoint}: destination storage already exists at {final}"
        )
    check_conflicts(target, root)
    check_hypervisor(
        source,
        target,
        root,
        allow_host_passthrough=allow_host_passthrough,
        machine_type=machine_type,
        emulator=emulator,
        cpu_mode=cpu_mode,
        video=video,
    )
    try:
        network_sources(target, root, mappings, default_target=default_target)
    except ValueError as exc:
        raise MoveError(str(exc)) from exc
    files = image_files(source, target, root, final, eject_cdrom=eject_cdrom)
    available = free_bytes(target, directory)
    required = sum(max(4096, item.allocated) for item in files)
    if available < required:
        raise MoveError(
            f"{target.endpoint}: {available} bytes free, {required} bytes estimated at {directory}"
        )
    for host in (source, target):
        if not host.test("-w", "/var/tmp"):
            raise MoveError(
                f"{host.endpoint}: move locks need write access to /var/tmp"
            )
    source.output("rsync", "--version")
    target.output("rsync", "--version")
    target.output("qemu-img", "--version")
    if target.exists("/sys/fs/selinux/enforce"):
        target.run("restorecon", "-n", directory)
    return MovePlan(
        source=source.endpoint,
        destination=target.endpoint,
        transfer_host=transfer_host,
        source_id=source_id,
        destination_id=target_id,
        name=name,
        uuid=identifier,
        autostart=autostart,
        source_xml=original,
        target_xml=ET.tostring(root, encoding="unicode"),
        final_dir=final,
        files=files,
        available=available,
        timeout=source.timeout,
        transfer_timeout=transfer_timeout,
    )
