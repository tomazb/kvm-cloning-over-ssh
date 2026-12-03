# KVM Cloning over SSH

A tool for copying/syncing KVM virtual machines from one machine to another using libvirt API over SSH.

This project provides functionality to clone and synchronize KVM virtual machines between different hosts by leveraging the libvirt API through SSH connections. The code uses the fastest method to achieve reliable VM transfer between machines.

## 🚀 Quick Start

### Installation

```bash
# Clone the repository
git clone https://github.com/tomazb/kvm-cloning-over-ssh.git
cd kvm-cloning-over-ssh

# Install dependencies (includes CLI entry point)
poetry install
```

### Basic Usage

```bash
# Clone a VM from one host to another
kvm-clone clone source-host dest-host vm-name

# Synchronize an existing VM (incremental update)
kvm-clone sync source-host dest-host vm-name

# List VMs on hosts
kvm-clone list host1 host2

# Get help
kvm-clone --help
```

## Cold moves

Use the cold-move workflow to relocate a shut-off persistent guest with local disk
images while preserving its name, UUID, and MAC addresses.

```bash
kvm-clone move source-host dest-host vm-name --dry-run
kvm-clone move source-host dest-host vm-name
```

The move keeps the source disks and registers an inactive destination guest.
See the [cold-move guide](docs/cold_move.md) for supported guests, SSH setup,
storage and network mapping, cutover checks, and recovery.

## 📋 Features

### ✅ Implemented
- **Complete VM Cloning** - Full VM cloning between hosts with disk images and configuration
- **Incremental Synchronization** - Delta-based sync for efficient updates
- **SSH Transport** - Secure transfers using SSH with key-based authentication
- **Libvirt Integration** - Native libvirt API support for VM management
- **CLI Interface** - Comprehensive command-line interface with all major operations
- **Async Operations** - Non-blocking operations with progress tracking
- **Configuration Management** - YAML-based configuration files
- **Error Handling** - Robust error handling with detailed error messages
- **Type Safety** - Full type annotations for better development experience

### 🔒 Security (Phase 1 - COMPLETED ✅)
- **Command Injection Protection** - All shell commands use secure parameter quoting
- **SSH Security Hardening** - Secure host key verification (no auto-accept)
- **Path Traversal Prevention** - File path validation and sanitization
- **Input Validation** - Comprehensive validation for VM names, hostnames, and paths
- **Security Test Suite** - Dedicated security tests ensuring vulnerability protection

### 🎯 Code Quality (Phase 2 - COMPLETED ✅)
- **Structured Logging** - JSON-formatted logs with timestamps and context
- **Error Handling** - Specific exception handling with proper chaining
- **Configuration Validation** - Type-safe configuration loading and validation
- **Resource Management** - Proper cleanup in error conditions

### 🚧 In Development
- **Enhanced Test Coverage** - Expanding test suite to reach 90% coverage
- **Performance Optimization** - Parallel transfers and bandwidth limiting
- **Advanced Features** - Resume capability, compression, integrity verification

## 🏗️ Architecture

The project follows a modular architecture:

```
src/kvm_clone/
├── client.py          # Main client class (KVMCloneClient)
├── cloner.py          # VM cloning operations
├── sync.py            # VM synchronization operations  
├── transport.py       # SSH transport layer
├── libvirt_wrapper.py # Libvirt API wrapper
├── models.py          # Data models and structures
├── exceptions.py      # Custom exceptions
├── security.py        # Security utilities and validation
├── config.py          # Configuration loading and validation
├── logging.py         # Structured JSON logging
└── cli.py             # Command-line interface
```

## 📖 Documentation

- **[API Specification](api_spec.md)** - Complete API documentation
- **[Technical Specification](docs/technical_spec.md)** - Architecture and design details
- **[Security Report](docs/SECURITY_FIXES_REPORT.md)** - Security fixes and improvements
- **[TODO](TODO.md)** - Current status and roadmap
- **[Contributing](CONTRIBUTING.md)** - How to contribute to the project

## 🔧 Development

### Requirements

- Python 3.10+
- Poetry for dependency management
- libvirt development libraries
- SSH access to target hosts

### Setting up Development Environment

```bash
# Clone and switch to develop branch
git clone https://github.com/tomazb/kvm-cloning-over-ssh.git
cd kvm-cloning-over-ssh
git checkout develop

# Install dependencies
poetry install

# Run tests
poetry run pytest

# Run with coverage
poetry run pytest --cov=src/kvm_clone

# Install pre-commit hooks (when available)
pre-commit install
```

### Running Tests

```bash
# Run all tests
poetry run pytest

# Run specific test categories
poetry run pytest -m unit
poetry run pytest -m integration
poetry run pytest -m slow

# Run with coverage report
poetry run pytest --cov=src/kvm_clone --cov-report=html
```

## 🌟 Usage Examples

### Clone a VM

```bash
# Basic clone
kvm-clone clone source.example.com dest.example.com my-vm

# Clone with custom name and compression
kvm-clone clone source.example.com dest.example.com my-vm \
  --new-name my-vm-backup \
  --compress \
  --verify

# Cap a single remote disk transfer at a time
kvm-clone clone source.example.com dest.example.com my-vm \
  --bandwidth-limit 100M --parallel 1

# Force overwrite existing VM
kvm-clone clone source.example.com dest.example.com my-vm \
  --force \
  --new-name existing-vm
```

The rate applies per remote disk transfer. Set `default_bandwidth_limit` in the
configuration to supply a default for `clone`. Only network copies use the cap.

### Staged clone and resume

Run this mode with a stopped source guest and regular raw or self-contained
QCOW2 disks. Both hosts need GNU coreutils and rsync, the source needs
`qemu-img` for QCOW2, and the target needs `findmnt` and `flock`.

```bash
kvm-clone clone source.example.com dest.example.com my-vm --staged
kvm-clone clone source.example.com dest.example.com my-vm --staged --eject-cdrom \
  --map-bridge infrabr0=network:default --default-network default
kvm-clone clone source.example.com dest.example.com my-vm --resume <operation-id>
```

Keep the operation ID from the CLI output. Retry with the same hosts, guest
name and clone options, including `--new-name`, `--eject-cdrom`,
`--map-network`, `--map-bridge`, and `--default-network` if used. The
destination SSH
account needs write access to the image pool. Use the same receiver account
for the source-side rsync connection. `--staged --dry-run` checks the plan and
available space. Pass `--eject-cdrom` to detach attached CD-ROM media instead of
requiring or copying ISO images, `--map-network` / `--map-bridge` (`SOURCE=DEST`,
`network:DEST`, or `bridge:DEST`) for explicit NIC translation, and
`--default-network` (`DEST`, `network:DEST`, or `bridge:DEST`) as a fallback for
unmapped NICs. The clone publishes under
`/var/lib/libvirt/images/<target-name>/` after copying and verifying one disk at
a time, then defines the guest. The staged path checks file sizes and SHA-256
digests before publishing.

### SSH aliases

`clone` and `sync` use `Host`, `HostName`, `User`, `Port`, and `IdentityFile`
from the controller's `~/.ssh/config`. An explicit `--ssh-key` or
`ssh_key_path` selects the controller's key before alias identities.

For a remote disk copy, the source host connects directly to the resolved
destination address and port. Set up a trusted destination host key and
credentials for that connection on the source host.

### Synchronize VMs

```bash
# Basic sync
kvm-clone sync source.example.com dest.example.com my-vm

# Sync with bandwidth limit and checkpoint
kvm-clone sync source.example.com dest.example.com my-vm \
  --bandwidth-limit 100M \
  --checkpoint
```

### List and Manage VMs

```bash
# List all VMs on multiple hosts
kvm-clone list host1.example.com host2.example.com

# List only running VMs
kvm-clone list host1.example.com --status running

# Output as JSON
kvm-clone list host1.example.com --format json
```

### Configuration

```bash
# Initialize default configuration
kvm-clone config init

# Show current configuration
kvm-clone config show
```

## 🐍 Python API

```python
import asyncio
from kvm_clone import KVMCloneClient, CloneOptions


async def clone_vm():
    async with KVMCloneClient() as client:
        result = await client.clone_vm(
            source_host="source.example.com",
            dest_host="dest.example.com",
            vm_name="my-vm",
            new_name="my-vm-clone",
            compress=True,
            verify=True,
        )

        if result.success:
            print(f"Successfully cloned VM: {result.new_vm_name}")
        else:
            print(f"Clone failed: {result.error}")


# Run the async function
asyncio.run(clone_vm())
```

## 📊 Project Status

This repository is **under active development**. We recently completed a major implementation milestone:

### What's Implemented
- ✅ Core logic for cloning KVM virtual machines over SSH via libvirt
- ✅ Complete package structure with proper modules
- ✅ SSH transport layer with paramiko
- ✅ Libvirt wrapper for VM management
- ✅ Comprehensive CLI interface
- ✅ Data models and exception handling
- ✅ Security hardening (Phase 1 complete)
- ✅ Structured logging and error handling (Phase 2 complete)
- ✅ Configuration validation (Phase 2 complete)
- ✅ Full test suite (39/39 tests passing)

### What's Next
- 🚧 Progress tracking implementation (byte-level monitoring)
- 🚧 Performance optimization and advanced features
- 🚧 Enhanced documentation and user guides

See [TODO.md](TODO.md) for the complete roadmap and current status.

## 🤝 Contributing

Contributions are welcome! Please read [CONTRIBUTING.md](CONTRIBUTING.md) to understand our spec-first process. 

### Development Workflow
1. **Development Branch**: `develop` - All new features and fixes
2. **Production Branch**: `master` - Protected with 90% test coverage requirement
3. **Pull Requests**: Create PRs from `develop` to `master` when ready

If you are proposing a change, start by opening an issue to discuss the specification.

## 📄 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

---

## 🔗 Links

- **Repository**: https://github.com/tomazb/kvm-cloning-over-ssh
- **Issues**: https://github.com/tomazb/kvm-cloning-over-ssh/issues
- **Discussions**: https://github.com/tomazb/kvm-cloning-over-ssh/discussions