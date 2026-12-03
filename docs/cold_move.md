# Cold moves between KVM hosts

A cold move relocates a persistent, shut-off KVM HVM guest and preserves its
name, UUID, and MAC addresses. The move keeps the original disk files and UEFI
variables on the source, undefines the source guest, and registers the
destination guest with autostart disabled.

## Prepare the hosts

- Use two Linux hosts with libvirt's system QEMU connection and compatible
  machine types and CPUs. If the guest names an emulator symlink on the source
  that is absent on the destination, preflight resolves the symlink target on the
  source and tries that canonical binary path on the destination, or use
  `--emulator` (an explicit path or `auto`) and `--machine-type` within the
  same chipset family. RHEL 9 controllers need an interpreter that meets the
  project's Python requirement, such as Python 3.11 on RHEL 9.2 or later.
- Configure OpenSSH keys and trusted host keys on the controller for both hosts.
  The source also needs a trusted SSH connection to the destination for rsync.
  Use an OpenSSH alias for custom ports, jump hosts, identity files, or IPv6.
  Use --transfer-host when the source needs a different alias or data network.
  The controller starts rsync on the source, which sends the files directly to
  the destination. The source authenticates using its own OpenSSH configuration.
- The SSH accounts need access to qemu:///system on both hosts, read access to
  the guest files and write access to /var/tmp on both hosts for move locks. The controller's
  destination account needs write access to the destination storage directory
  and permission to define domains. The source's rsync receiver account needs
  access to the private staging directory created by the destination account.
  Preflight verifies that both routes reach the same host and use the same
  destination SSH account.
- Prepare an existing destination image directory on a local filesystem.
  Configure QEMU file ownership and the host's SELinux policy for that pool
  before moving a guest. The move runs restorecon on published files when
  SELinux is enabled. Both hosts need rsync, qemu-img, virsh and standard GNU
  file utilities.
- Shut down the guest cleanly and drain any external HA or automation that
  could redefine or restart it. Detach installation media (or pass
  `--eject-cdrom` to clear attached CD-ROM `<source>` elements at the
  destination) and review the destination bridge or libvirt network, VLAN, and
  DHCP reservations.

The cold move supports standalone raw and qcow2 files, UEFI guests with a
read-only loader that matches on both hosts and an existing file-based NVRAM,
and domain names containing single interior dots (for example `rhel9.6-template`).
It rejects active or transient guests, managed-save state, snapshot and
checkpoint metadata, backing chains, external data files, unsupported disk
types, vTPM, and host-bound devices such as passthrough. Host-passthrough CPU
mode is rejected by default unless `--allow-host-passthrough` is passed on
compatible hosts; QEMU command overrides and host CPU pinning require a portable
guest configuration before the move.

## Review and execute

Use a dry run to see the file and network mappings and estimate the space
needed at the destination. It leaves both hosts and the recovery journal
unchanged.

    kvm-clone --output json move source-kvm target-kvm app01 --dry-run \
      --storage-dir /var/lib/libvirt/images \
      --map-bridge br-prod=br-apps \
      --transfer-host target-from-source

Use `--map-network SOURCE=DEST` for libvirt networks (or `network:DEST` /
`bridge:DEST` to change attachment type), `--map-bridge SOURCE=DEST` for Linux
bridges (including `bridge=network:DEST`, which strips any `portgroup`), and
`--default-network DEST` (`NAME`, `network:NAME`, or `bridge:NAME`) as a
fallback for any unmapped NICs. Explicit `--map-network` / `--map-bridge`
mappings still require matching source interfaces, and all destination networks,
portgroups, and bridges are verified active before the move. Pass
`--allow-host-passthrough` to move `host-passthrough` guests between compatible
hosts, `--cpu-mode` (`host-passthrough` or `host-model`) to reset the CPU
definition on cold moves across CPU vendors (such as AMD to Intel),
`--eject-cdrom` to detach CD-ROM media on the destination, `--machine-type` to
switch to a supported machine version in the same chipset family (for example
`pc-q35-rhel9.8.0` to `pc-q35-rhel9.6.0` or `pc-i440fx-rhel7.6.0` to
`pc-i440fx-rhel10.0.0`), `--video` (`virtio`, `vga`, `qxl`, `bochs`, or `none`)
when the destination removes a legacy display model such as `cirrus`, and
`--emulator` (`PATH` or `auto`) when the destination uses a different QEMU binary
path.

Run the same move without --dry-run after verifying the plan. The tool writes
a private JSON journal on the controller and prints its path. It then
undefines the shut-off source, transfers artifacts into a private destination
directory, compares sizes and SHA-256 digests, and checks qcow2 metadata and
structure. It publishes the verified directory on the same filesystem and
registers the inactive destination using libvirt XML validation.

Start the destination under your maintenance procedure. Verify the console or
guest agent, address and routing, and the application before accepting traffic.
Restore autostart on the destination if required. Keep the source files and
journal until the workload is verified and the rollback window has passed.

## Recover an interrupted move

Pass the journal path printed by the failed run to resume it.

    kvm-clone move-recover /path/to/move.json

The recovery command checks host identity and ownership of move locks and
destination files. It resumes staged transfers or reconciles a destination
definition if the last response was lost.

Before destination definition has been attempted, use the same journal to
restore the original source definition and autostart configuration.

    kvm-clone move-recover /path/to/move.json --rollback

Rollback leaves the source shut off and retains staged or published
destination files for inspection. After inspecting the journal and verifying
that the files are unused, clear their paths before a new move to the same pool. The tool stops offering automatic rollback
at the first destination define attempt. After that point, determine the
destination's actual state, fence it, and reconcile any writes before returning
service to the source. Keep the journal with the move records because it
contains the original definition and exact file mappings.

## Transfer performance

The move command uses rsync over the source-to-target SSH connection.
The transfer benchmarks cover rclone SFTP tuning, sparse images, and
interrupted copies.
[Transfer benchmark results](cold_move_transfer_benchmarks.md)

## Validate a pilot

Use a disposable pair of compatible hosts with SELinux enforcing if that is
your deployment configuration. Test a multi-disk guest with duplicate source
basenames and a UEFI guest. Check the preserved identity, disk contents, guest
networking, and an application read/write after boot. Interrupt the second disk
copy, test both recovery paths, then test a storage conflict and invalid bridge
mapping. Use the same host builds and storage types intended for production.
