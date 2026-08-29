# dkms.conf Field Reference

## Required fields

| Field | Description | Example |
|---|---|---|
| `PACKAGE_NAME` | Module name (matches `debian/control` binary pkg prefix) | `"audioreach-kernel"` |
| `PACKAGE_VERSION` | Set to `"#MODULE_VERSION#"` in skeleton; `dh_dkms -V` substitutes at build time | `"#MODULE_VERSION#"` |
| `MAKE[0]` | Build command — must pass kernel source vars | see below |
| `BUILT_MODULE_NAME[0]` | Output `.ko` name (without `.ko`) | `"snd-audioreach"` |
| `BUILT_MODULE_LOCATION[0]` | Subdir where `.ko` is built | `"audioreach-driver/"` |
| `DEST_MODULE_LOCATION[0]` | Install destination — always `/updates/dkms` | `"/updates/dkms"` |

## Recommended fields

| Field | Value |
|---|---|
| `AUTOINSTALL` | `"yes"` — placed after a blank line following `CLEAN` |
| `BUILD_EXCLUSIVE_CONFIG` | Kconfig symbols (auto-detected from source scan); trimmed to ≤3 core configs |
| `CLEAN` | `make -C ${kernel_source_dir} M=${dkms_tree}/... clean` |

## MAKE[0] pattern for Qualcomm modules

```
MAKE[0]="make -C ${kernel_source_dir} \
  M=${dkms_tree}/${PACKAGE_NAME}-${PACKAGE_VERSION} \
  KERNEL_SRC=${kernel_source_dir} \
  KDIR=${kernel_source_dir} \
  KERNELDIR=${kernel_source_dir} \
  VIDEO_ROOT=${dkms_tree}/${PACKAGE_NAME}-${PACKAGE_VERSION} modules"
```

Pass all three (`KERNEL_SRC`, `KDIR`, `KERNELDIR`) for compatibility with varied upstream
Makefiles. Add module-specific root vars (e.g. `VIDEO_ROOT`, `AUDIO_ROOT`) as needed.

**Do not use `$(pwd)` in `MAKE[0]`** — DKMS changes directory before invoking `MAKE[0]`,
so `$(pwd)` resolves to the kernel source dir, not the module source tree.

## DEST_MODULE_LOCATION

Always use `/updates/dkms` (not `/extra/dkms`). The `/updates/` path has higher
`depmod` priority than `/extra/`, ensuring the DKMS-built module takes precedence
over any in-tree module with the same name.

```
DEST_MODULE_LOCATION[0]="/updates/dkms"
```

## BUILT_MODULE_LOCATION

Must match `MODULES_MODULE_SYMVERS_LOCATION` from the Yocto recipe. For iris-vpu:
```
BUILT_MODULE_LOCATION[0]="video/"
```
For audioreach:
```
BUILT_MODULE_LOCATION[0]="audioreach-driver/"
```

## BUILD_EXCLUSIVE_CONFIG

Auto-detected from Kconfig `depends on` lines. Trim to ≤3 core symbols that are
most likely to be absent on non-Qualcomm kernels. Add a comment line per symbol
listing the kernel API it guards (helps reviewers verify correctness).

```
# CONFIG_V4L2_MEM2MEM_DEV: v4l2_m2m_init v4l2_m2m_job_finish v4l2_m2m_ctx_release
# CONFIG_VIDEOBUF2_V4L2: vb2_queue_init vb2_streamoff vb2_queue_release
# CONFIG_VIDEO_DEV: v4l2_fh_exit v4l2_fh_del video_ioctl2 v4l2_fh_add
BUILD_EXCLUSIVE_CONFIG="CONFIG_V4L2_MEM2MEM_DEV CONFIG_VIDEOBUF2_V4L2 CONFIG_VIDEO_DEV"
```

## PACKAGE_VERSION substitution

The skeleton always sets `PACKAGE_VERSION="#MODULE_VERSION#"`. The `dh_dkms -V`
call in `debian/rules` replaces this with `DEB_VERSION_UPSTREAM` at package build
time. Verify substitution happened by checking the installed `dkms.conf`:

```bash
grep PACKAGE_VERSION /usr/src/<pkg>-<ver>/dkms.conf
# Must show the real version, not #MODULE_VERSION#
```

## Full iris-vpu example

```
PACKAGE_NAME="iris-vpu"
PACKAGE_VERSION="#MODULE_VERSION#"

BUILT_MODULE_NAME[0]="iris_vpu"
BUILT_MODULE_LOCATION[0]="video/"
DEST_MODULE_LOCATION[0]="/updates/dkms"

MAKE[0]="make -C ${kernel_source_dir} \
  M=${dkms_tree}/${PACKAGE_NAME}-${PACKAGE_VERSION} \
  KERNEL_SRC=${kernel_source_dir} \
  KDIR=${kernel_source_dir} \
  KERNELDIR=${kernel_source_dir} \
  VIDEO_ROOT=${dkms_tree}/${PACKAGE_NAME}-${PACKAGE_VERSION} modules"
CLEAN="make -C ${kernel_source_dir} \
  M=${dkms_tree}/${PACKAGE_NAME}-${PACKAGE_VERSION} \
  KERNEL_SRC=${kernel_source_dir} \
  VIDEO_ROOT=${dkms_tree}/${PACKAGE_NAME}-${PACKAGE_VERSION} clean"

AUTOINSTALL="yes"

# CONFIG_V4L2_MEM2MEM_DEV: v4l2_m2m_init v4l2_m2m_job_finish v4l2_m2m_ctx_release
# CONFIG_VIDEOBUF2_V4L2: vb2_queue_init vb2_streamoff vb2_queue_release
# CONFIG_VIDEO_DEV: v4l2_fh_exit v4l2_fh_del video_ioctl2 v4l2_fh_add
BUILD_EXCLUSIVE_CONFIG="CONFIG_V4L2_MEM2MEM_DEV CONFIG_VIDEOBUF2_V4L2 CONFIG_VIDEO_DEV"
```

## Full audioreach-kernel example

```
PACKAGE_NAME="audioreach-kernel"
PACKAGE_VERSION="#MODULE_VERSION#"

BUILT_MODULE_NAME[0]="snd-audioreach"
BUILT_MODULE_LOCATION[0]="audioreach-driver/"
DEST_MODULE_LOCATION[0]="/updates/dkms"

CLEAN="make -C ${kernel_source_dir} M=${dkms_tree}/${PACKAGE_NAME}-${PACKAGE_VERSION} clean"
MAKE[0]="make -C ${kernel_source_dir} M=${dkms_tree}/${PACKAGE_NAME}-${PACKAGE_VERSION} \
  KERNEL_SRC=${kernel_source_dir} KDIR=${kernel_source_dir} KERNELDIR=${kernel_source_dir} modules"

AUTOINSTALL="yes"
BUILD_EXCLUSIVE_CONFIG="CONFIG_ARCH_QCOM"
```
