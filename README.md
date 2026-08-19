# dkms-pkg-skeletor — DKMS Debian Skeleton Generator for OOT Kernel Modules

A Codex/Qgenie skill that generates DKMS Debian package skeletons for Qualcomm/QLI out-of-tree (OOT) kernel modules — producing `dkms.conf`, `debian/control`, `debian/rules`, maintainer scripts, and `.install` files in the `pkg-*-dkms` / `qcom/debian/trixie` layout, wired into Debusine CI.

> **Scope:** DKMS packaging for OOT kernel modules (`inherit module` recipes).
> Does NOT cover source/userspace packages (use `distro-recipe-forge` or `debian-bootstrapper`).

---

## Quick Start

| Goal | Invocation |
|------|-----------|
| Package an OOT module from a recipe | `$dkms-pkg-skeletor` with `--recipe path/to/driver.bb --dkms` |
| Package from a local source tree | `$dkms-pkg-skeletor` with `--local ./driver --dkms` |
| Package from a git URL | `$dkms-pkg-skeletor` with `--url https://github.com/org/driver.git --dkms` |

Trigger phrases (any of these start the skill):

```
$dkms-pkg-skeletor   dkms package   oot kernel module   inherit module   package kgsl   package audioreach-kernel
```

---

## Supported Modules

Common Qualcomm OOT modules this skill handles:

- `kgsl` — Qualcomm GPU kernel driver
- `video/iris` — Video codec kernel module
- `camx` — Camera kernel module
- `audioreach` — AudioReach kernel module
- `EVA KMD` — EVA kernel mode driver
- `OOT WLAN` — Out-of-tree WLAN driver
- Any recipe using `inherit module`

---

## Agent Paths

| Agent | Path |
|-------|------|
| `skeleton_agent` (primary) | `/local/mnt/workspace/phaniy/AI_Agent/deb-skeleton-agent/agent/skeleton_agent.py` |
| `dkms_pkg_skeletor.py` v1/v2 | `/local/mnt/workspace/phaniy/AI_Agent/dkms_pkg_skeletor.py` |

---

## Commands

```bash
cd /local/mnt/workspace/phaniy/AI_Agent

# From a Yocto recipe (inherit module)
python3 -m agent.skeleton_agent \
  --name audioreach-kernel \
  --version 6.6.52 \
  --repo-url https://github.com/Audioreach/audioreach-kernel \
  --source-dir ./audioreach-kernel \
  --output-dir ./audioreach-kernel-debian-skeleton \
  --build-type dkms

# From a recipe using dkms_pkg_skeletor.py (v1/v2)
python3 dkms_pkg_skeletor.py \
  --recipe /path/to/driver.bb \
  --dkms \
  --distro trixie \
  --output driver-debian-skeleton \
  --maintainer 'Name <email>'

# From a local source tree
python3 dkms_pkg_skeletor.py \
  --local ./driver-source \
  --dkms \
  --output driver-debian-skeleton \
  --maintainer 'Name <email>'
```

---

## Generated Files

| File | Purpose |
|------|---------|
| `dkms.conf` | DKMS build/install configuration |
| `debian/control` | Source + `<pkg>-dkms` binary stanza (`Architecture: all`) |
| `debian/rules` | `dh $@ --with dkms`; DKMS install layout |
| `debian/changelog` | Version + suite |
| `debian/copyright` | License (DEP-5 format) |
| `debian/<pkg>-dkms.install` | Source tree under `/usr/src/<name>-<ver>/` |
| `debian/postinst` | `dkms add/build/install` lifecycle |
| `debian/prerm` | `dkms remove` lifecycle |
| `DEBUSINE_HINTS.txt` | CI suite/build-type hints for Debusine |

---

## Validation Checklist

```bash
bash -n <skeleton>/debian/rules
python3 -m py_compile agent/skeleton_agent.py
dpkg-checkbuilddeps <skeleton>/debian/control
```

Manual checks:

- `debian/control`: `Architecture: all`, `dh-sequence-dkms` or `dkms (>= 3.0)` in `Build-Depends`.
- `dkms.conf`: `BUILT_MODULE_LOCATION` matches `MODULES_MODULE_SYMVERS_LOCATION` from recipe.
- `dkms.conf`: `MAKE[0]` passes `KERNEL_SRC`, `KDIR`, and `KERNELDIR`.
- `BUILD_EXCLUSIVE_CONFIG` auto-detected from Kconfig API scan — verify against module's actual dependencies.
- `debian/rules`: `override_dh_install` stages source; `execute_after_dh_install` does cpio copy + `dkms.conf` placement.
- `debian/<pkg>-dkms.install` installs source under `/usr/src/<name>-<version>/`.

---

## dkms.conf Key Fields

| Field | Description |
|-------|-------------|
| `PACKAGE_NAME` | Module name (e.g. `audioreach-kernel`) |
| `PACKAGE_VERSION` | Module version (e.g. `6.6.52`) |
| `BUILT_MODULE_NAME[0]` | Compiled `.ko` filename without extension |
| `BUILT_MODULE_LOCATION[0]` | Relative path to the compiled `.ko` |
| `DEST_MODULE_LOCATION[0]` | Install path under `/lib/modules/<kver>/` |
| `MAKE[0]` | Build command; must pass `KERNEL_SRC`, `KDIR`, `KERNELDIR` |
| `CLEAN` | Clean command |
| `BUILD_EXCLUSIVE_CONFIG` | Kconfig guards (auto-detected from Kconfig scan) |

---

## File Structure

```
dkms-pkg-skeletor/
├── SKILL.md                              # Main skill definition and workflow
├── README.md                             # This file
├── CHANGELOG.md                          # Version history
├── agents/
│   └── openai.yaml                       # UI metadata (display name, short description)
├── assets/
│   ├── dkms-params.yml                   # Input parameters template
│   ├── dkms-output.yml                   # Output record template
│   ├── dkms.conf                         # Blank dkms.conf template
│   ├── postinst                          # debian/postinst maintainer script template
│   ├── prerm                             # debian/prerm maintainer script template
│   └── DEBUSINE_HINTS.txt                # Debusine CI hints file (BUILD_TYPE=dkms)
└── references/
    ├── dkms-conf-guide.md                # dkms.conf field reference and Qualcomm-specific patterns
    └── dkms-rules-patterns.md            # debian/rules patterns for DKMS install layout
```

---

## Prerequisites

- `python3` with the agent available at `/local/mnt/workspace/phaniy/AI_Agent`
- `dpkg-dev` tools for validation (`dpkg-checkbuilddeps`)
- `dkms` package available in the target environment
- Target suite: **Debian trixie**

---

## Related Skills

| Skill | Use when |
|-------|---------|
| `distro-recipe-forge` | Recipe does NOT use `inherit module` (userspace/source package) |
| `debian-bootstrapper` | Bootstrapping a new `pkg-*` repo with no recipe |
| `debianization-pilot` | Orchestrating the full Debianization onboarding workflow |

---

## Examples

```bash
# Package the audioreach kernel module
python3 -m agent.skeleton_agent \
  --name audioreach-kernel \
  --version 6.6.52 \
  --repo-url https://github.com/Audioreach/audioreach-kernel \
  --source-dir ./audioreach-kernel \
  --output-dir ./audioreach-kernel-debian-skeleton \
  --build-type dkms

# Package kgsl from a recipe
python3 dkms_pkg_skeletor.py \
  --recipe /path/to/meta-qcom/recipes-graphics/kgsl/kgsl_6.6.bb \
  --dkms \
  --distro trixie \
  --output kgsl-debian-skeleton \
  --maintainer 'Qualcomm Linux Team <linux-mainline@quicinc.com>'

# Package an OOT WLAN driver from local source
python3 dkms_pkg_skeletor.py \
  --local ./qca-wifi-host-cmn \
  --dkms \
  --output qca-wifi-debian-skeleton \
  --maintainer 'Qualcomm Linux Team <linux-mainline@quicinc.com>'
```

---

## Assets

Copy templates from the skill's `assets/` directory:

```bash
SKILL_DIR="/usr2/pyarra/.config/qgenie-cli/agent/skills/dkms-pkg-skeletor"

# Input parameters template — fill in before running the skill
cp "$SKILL_DIR/assets/dkms-params.yml" <WORK_DIR>/dkms-params.yml

# Output record — written by the skill after each run
cp "$SKILL_DIR/assets/dkms-output.yml" <WORK_DIR>/dkms-output.yml

# Blank dkms.conf template
cp "$SKILL_DIR/assets/dkms.conf" <WORK_DIR>/dkms.conf

# Maintainer scripts
cp "$SKILL_DIR/assets/postinst" <REPO>/debian/postinst
cp "$SKILL_DIR/assets/prerm"    <REPO>/debian/prerm

# DEBUSINE_HINTS.txt — copy into the pkg-*-dkms repo root
cp "$SKILL_DIR/assets/DEBUSINE_HINTS.txt" <REPO>/DEBUSINE_HINTS.txt
```

### Asset descriptions

| File | Purpose |
|------|---------|
| `dkms-params.yml` | Input parameters (input mode, module name/version, repo URL, DKMS overrides) |
| `dkms-output.yml` | Output record written after each run (status, dkms.conf resolved values, validation) |
| `dkms.conf` | Blank `dkms.conf` template with all required fields and `MAKE[0]` kernel-var pattern |
| `postinst` | `debian/postinst` template — `dkms add/build/install` lifecycle |
| `prerm` | `debian/prerm` template — `dkms remove` lifecycle |
| `DEBUSINE_HINTS.txt` | Debusine CI hints file (`SUITE=trixie`, `BUILD_TYPE=dkms`) |
