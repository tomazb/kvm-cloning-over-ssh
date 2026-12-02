# Cold-move transfer benchmarks

Use rsync for general cold moves. The measured rclone SFTP settings are a
candidate for dense disk images where a pilot shows a shorter total copy and
verification time. Sparse allocation, file permissions, and retry behavior
matter alongside how much of the link a transfer can use.

## Method

These tests used rsync 3.5.2, rclone 1.75.2, and the OpenSSH SFTP server.
Both clients exchanged their actual transfer protocol with a local receiver
over pipes on tmpfs. The shaped tests imposed a sender bandwidth cap and an
added round-trip delay. Copy times include command startup and staging but
exclude post-copy verification. Every completed copy matched the source
SHA-256. Both qcow2 copies also passed `qemu-img check`.

The tests characterize transfer behavior in the fixture. The effect of
encrypted SSH, TCP, and storage on throughput between real RHEL 9 hosts
still needs a pilot.

## Dense images and link utilization

Copy time and effective file throughput for a 128 MiB dense image at a
50 MiB/s cap. Each result summarizes two runs.

| Transfer | 0 ms added RTT | 80 ms added RTT |
| --- | ---: | ---: |
| Current rsync | 4.36 s / 29.4 MiB/s | 4.72 s / 27.1 MiB/s |
| Rsync, no pre-transfer checksum | 4.06 s / 31.5 MiB/s | 4.47 s / 28.6 MiB/s |
| Rclone with default SFTP settings | 3.69 s / 34.7 MiB/s | 7.86 s / 16.3 MiB/s |
| Rclone with tuned SFTP settings | 3.41 s / 37.6 MiB/s | 4.65 s / 27.5 MiB/s |

The rclone tuning used `--sftp-chunk-size=128Ki` and `--sftp-concurrency=128`.
The default settings allow up to about 2 MiB of SFTP payload in flight
(`32 KiB × 64`). A 50 MiB/s link at 80 ms RTT needs about 4 MiB in flight
to fill it. The tuned settings allow up to about 16 MiB. Rclone 1.75.2
reported `OpenWriterAt` and `OpenChunkWriter` as false for the SFTP receiver,
so `--multi-thread-streams` did not engage for a single upload.

On the unshaped 192 MiB dense image, median copy time across three runs fell
from 3.57 s to 2.74 s when the initial rsync checksum was omitted. Rclone
with default SFTP settings took 2.86 s. The rsync `--checksum` option affects
its pre-transfer change detection. The move verifies SHA-256 after copying.

## Sparse images and destination space

One run per mode with a 100 MiB/s cap. The 512 MiB raw fixture had 4 MiB
allocated. Bytes sent include the transfer protocol overhead.

| Transfer | MiB sent | MiB allocated at target | Copy time |
| --- | ---: | ---: | ---: |
| Current rsync | 512.13 | 4 | 6.72 s |
| Rsync with zstd level 1 | 4.02 | 4 | 3.92 s |
| Tuned rclone SFTP | 512.11 | 512 | 7.76 s |

The qcow2 fixture had a 64.31 MiB file length. It occupied 1.25 MiB on the
source, 1.02 MiB after rsync, and 64.31 MiB after rclone. The current dry run
sizes the destination by allocated blocks. An SFTP implementation that writes
every byte needs a budget based on file length. The rclone SFTP copy also
changed mode `0600` to `0644` with the test receiver's `022` umask, even with
`--metadata`. A replacement would need to set the intended mode before
publishing the directory.

## Restarting a dense transfer

This unshaped test began with a 16 MiB prefix staged for rsync and a 96 MiB
dense source. The rclone run represents a full-file restart.

| Retry strategy | MiB sent | Copy time |
| --- | ---: | ---: |
| Rsync with partial-file reuse | 80.04 | 13.92 s |
| Rsync with partial-file reuse and no pre-transfer checksum | 80.04 | 15.02 s |
| Rsync `--whole-file` | 96.02 | 3.01 s |
| Tuned rclone SFTP | 96.02 | 2.11 s |

In a separate interrupted 192 MiB transfer, rsync kept about 32.8 MiB in
its partial directory and sent about 159.3 MiB on retry. Rclone restarted
the file and sent about 192.0 MiB. Rsync `--whole-file` deliberately
resends the whole file and discards the partial basis for that transfer.

## Changes to pilot

1. Skip the pre-transfer checksum when the staged destination file is
   absent. Retain rsync partial-file handling, post-copy SHA-256, and the
   qcow2 structure check.
2. Test `--compress --compress-choice=zstd --compress-level=1` for sparse
   files on a constrained link. Check that both rsync builds list zstd
   before testing.
3. Compare `rsync --whole-file` with tuned rclone for dense files on the
   same source-to-target link. Use identical offline inputs and distinct
   staging paths. Record total copy and verification time, bytes sent,
   allocation, permissions, and the time to recover an interrupted copy.
4. If tuned rclone wins on the intended link, use an explicit dense-file
   option with a file-length space check and explicit destination file
   modes. Run it on the source with the receiving host's SFTP subsystem.
   Use `--sftp-ssh` with the existing strict OpenSSH host-key policy and
   the source's transfer alias. Rclone appends `-s sftp`, so place the alias
   after the SSH options and leave option parsing active.

## Sources

- [Cold-move staging and verification](https://github.com/tomazb/kvm-cloning-over-ssh/blob/ce7dee1/src/kvm_clone/move.py#L179-L260)
- [Rsync transfer flags in the move command](https://github.com/tomazb/kvm-cloning-over-ssh/blob/ce7dee1/src/kvm_clone/move_host.py#L178-L191)
- [Rsync manual](https://download.samba.org/pub/rsync/rsync.1)
- [Rclone SFTP configuration](https://rclone.org/sftp/)
- [Rclone v1.75.2 SFTP source](https://github.com/rclone/rclone/blob/v1.75.2/backend/sftp/sftp.go)
- [Rclone v1.75.2 multi-thread copy eligibility](https://github.com/rclone/rclone/blob/v1.75.2/fs/operations/multithread.go)
