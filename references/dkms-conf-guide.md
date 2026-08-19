# dkms.conf Field Reference

## Required fields

| Field | Description | Example |
|---|---|---|
| `PACKAGE_NAME` | Module name (matches `debian/control` binary pkg prefix) | `"audioreach-kernel"` |
| `PACKAGE_VERSION` | Upstream version | `"6.6.52"` |
| `MAKE[0]` | Build command — must pass kernel source vars | see below |
| `BUILT_MODULE_NAME[0]` | Output `.ko` name (without `.ko`) | `"snd-audioreach"` |
| `BUILT_MODULE_LOCATION[0]` | Subdir where `.ko` is built | `"audioreach-driver/"` |
| `DEST_MODULE_LOCATION[0]` | Install destination | `"/updates/dkms"` |

## Recommended fields

| Field | Value |
|---|---|
| `AUTOINSTALL` | `"yes"` |
| `BUILD_EXCLUSIVE_CONFIG` | Kconfig symbol (auto-detected from source scan) |
| `CLEAN` | `make -C ${kernel_source_dir} M=... clean` |

## MAKE[0] pattern for Qualcomm modules

```
MAKE[0]="make -C ${kernel_source_dir} M=${dkms_tree}/${PACKAGE_NAME}-${PACKAGE_VERSION}/build \
  KERNEL_SRC=${kernel_source_dir} KDIR=${kernel_source_dir} KERNELDIR=${kernel_source_dir} modules"
```

Pass all three (`KERNEL_SRC`, `KDIR`, `KERNELDIR`) for compatibility with varied upstream Makefiles.

## BUILT_MODULE_LOCATION

Must match `MODULES_MODULE_SYMVERS_LOCATION` from the Yocto recipe. For audioreach:
```
BUILT_MODULE_LOCATION[0]="audioreach-driver/"
```

## BUILD_EXCLUSIVE_CONFIG

Auto-detected from Kconfig `depends on` lines. Verify against the module's actual kernel config dependencies. Example:
```
BUILD_EXCLUSIVE_CONFIG="CONFIG_ARCH_QCOM"
```

## Full audioreach-kernel example

```
PACKAGE_NAME="audioreach-kernel"
PACKAGE_VERSION="6.6.52"
CLEAN="make -C ${kernel_source_dir} M=${dkms_tree}/${PACKAGE_NAME}-${PACKAGE_VERSION}/build clean"
MAKE[0]="make -C ${kernel_source_dir} M=${dkms_tree}/${PACKAGE_NAME}-${PACKAGE_VERSION}/build KERNEL_SRC=${kernel_source_dir} KDIR=${kernel_source_dir} KERNELDIR=${kernel_source_dir} modules"
BUILT_MODULE_NAME[0]="snd-audioreach"
BUILT_MODULE_LOCATION[0]="audioreach-driver/"
DEST_MODULE_LOCATION[0]="/updates/dkms"
AUTOINSTALL="yes"
BUILD_EXCLUSIVE_CONFIG="CONFIG_ARCH_QCOM"
```
