#!/usr/bin/env python3
"""
dkms_pkg_skeletor.py  (dkms-pkg-skeletor skill)
------------------------------------------------------
Rule-based agent that generates a DKMS Debian packaging skeleton for
Qualcomm/QLI out-of-tree (OOT) kernel modules.

INPUT (one of):
  - Yocto recipe using `inherit module`  (--recipe)
  - Local OOT source tree with Kbuild/Kconfig/dkms.conf  (--path)
  - Git URL to an OOT kernel module repo  (--url)

OUTPUT:
        debian/<pkg>-dkms.dkms         (dkms.conf written into the deb)
        debian/<pkg>-dkms.install      (src → /usr/src/<name>-<ver>)
        debian/<pkg>-dkms.postinst     (dkms add/build/install hooks)
        debian/<pkg>-dkms.prerm        (dkms remove hook)
        debian/<pkg>-dkms.postrm       (dkms cleanup hook)
        debian/rules                    (dh-dkms aware)
        debian/control                  (DKMS build-deps, Architecture:all)
        <module>.dkms.conf              (top-level DKMS config template)
      plus the usual debian/changelog, debian/copyright, debian/source/format.
      (DEBUSINE_HINTS.txt is intentionally NOT generated here -- that file is
       owned by the debianization-pilot skill/workflow.)

This skill deliberately does NOT cover:
  - Userspace-only recipes (no `inherit module`) → use distro-recipe-forge
  - Prebuilt tarball URLs → use debian-bootstrapper
  - Source repos / local paths without kernel module indicators → use debian-bootstrapper

Debian defaults:
  Target distro   : Debian or Ubuntu (set via --distro; default: forky/latest)
  Source format   : 3.0 (quilt)
  Debhelper compat: 13
  License         : BSD-3-Clause-Clear (Qualcomm OSS default)
  Branch naming   : qli/debian/latest (Debian latest=forky) | qli/debian/<codename> | qli/ubuntu/<codename>
  DKMS metadata   : inferred from input source trees where possible
"""
import argparse, datetime, fnmatch, os, re, shlex, subprocess, sys, tempfile, urllib.request, urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def run_cmd(cmd, cwd=None, check=True):
    return subprocess.run(cmd, shell=True, cwd=cwd,
                          capture_output=True, text=True, check=check)


def normalize_git_source_url(url: str) -> tuple:
    """Return (clone-friendly URL, branch-or-None) from a git source URI.

    Accepts plain HTTPS/git URLs as well as Yocto-style SRC_URI entries
    with semicolon-separated parameters, e.g.::

        git://github.com/org/repo.git;branch=my-branch;protocol=https
    """
    # Strip Yocto line-continuation sequences (\\\n + whitespace) before parsing
    raw = re.sub(r"\\\n\s*", " ", (url or "")).strip()

    # ── Extract branch from Yocto-style params (;branch=...) ─────────────────
    branch: str | None = None
    branch_m = re.search(r"[;,]branch=([^;,\s]+)", raw)
    if branch_m:
        branch = branch_m.group(1)

    # ── Strip all ;key=value params ───────────────────────────────────────────
    normalized = re.sub(r"[;,][^/][^;,]*", "", raw).strip().rstrip("/")

    # ── Normalise protocol ────────────────────────────────────────────────────
    if normalized.startswith("git://github.com/"):
        normalized = "https://github.com/" + normalized[len("git://github.com/"):]
    if normalized.startswith("git://gitlab.com/"):
        normalized = "https://gitlab.com/" + normalized[len("git://gitlab.com/"):]

    if normalized.endswith(".git"):
        normalized = normalized[:-4]

    return normalized, branch


def detect_build_system(src: Path) -> str:
    if (src / "CMakeLists.txt").exists():
        return "cmake"
    if (src / "configure.ac").exists() or (src / "configure.in").exists():
        return "autotools"
    if (src / "meson.build").exists():
        return "meson"
    return "make"


def detect_kernel_module(src: Path) -> bool:
    """Return True if the repo looks like an out-of-tree kernel module."""
    indicators = [
        lambda: any(
            "KERNEL_SRC" in f.read_text(errors="replace") or
            "KDIR" in f.read_text(errors="replace") or
            "/lib/modules/" in f.read_text(errors="replace") or
            "obj-m" in f.read_text(errors="replace")
            for f in [src / "Makefile", src / "GNUmakefile",
                      src / "Kbuild", src / "kbuild"]
            if f.exists()
        ),
        lambda: any((src / n).exists()
                    for n in ["dkms.conf", "dkms.conf.in"]),
        lambda: any(
            "MODULE_LICENSE" in f.read_text(errors="replace") or
            "module_init(" in f.read_text(errors="replace")
            for f in list(src.rglob("*.c"))[:20]
        ),
    ]
    for check in indicators:
        try:
            if check():
                return True
        except Exception:
            pass
    return False


def detect_ko_names(src: Path) -> list:
    """Try to detect .ko module name(s) from Makefile or source files."""
    names = []
    for mf in [src / "Makefile", src / "GNUmakefile", src / "Kbuild"]:
        if not mf.exists():
            continue
        text = mf.read_text(errors="replace")
        for m in re.finditer(r"obj-m\s*[+:=]+\s*([\w\-]+)\.o", text):
            names.append(m.group(1).replace("_", "-"))
    if not names:
        names.append(src.name.lower().replace("_", "-"))
    return list(dict.fromkeys(names))


_KERNEL_API_CONFIG_SYMBOLS = [
    ("CONFIG_V4L2_MEM2MEM_DEV", [
        "v4l2_m2m_init", "v4l2_m2m_job_finish", "v4l2_m2m_ctx_release",
        "v4l2_m2m_ctx_init", "v4l2_m2m_ioctl_reqbufs",
    ]),
    ("CONFIG_VIDEOBUF2_V4L2", [
        "vb2_queue_init", "vb2_streamoff", "vb2_queue_release",
        "vb2_ioctl_reqbufs", "vb2_ioctl_qbuf", "vb2_ioctl_dqbuf",
    ]),
    ("CONFIG_VIDEO_DEV", [
        "video_ioctl2", "video_register_device", "video_unregister_device",
        "v4l2_fh_add", "v4l2_fh_del", "v4l2_fh_exit", "v4l2_device_register",
    ]),
    ("CONFIG_MEDIA_CONTROLLER", [
        "media_device_init", "media_device_register", "media_entity_pads_init",
        "media_create_pad_link",
    ]),
    ("CONFIG_PM_DEVFREQ", [
        "devfreq_add_device", "devfreq_remove_device", "devfreq_recommended_opp",
        "dev_pm_opp_find_freq_ceil", "dev_pm_opp_set_rate",
    ]),
    ("CONFIG_SYNC_FILE", ["sync_file_create", "sync_file_get_fence"]),
    ("CONFIG_DMA_SHARED_BUFFER", [
        "dma_buf_export", "dma_buf_get", "dma_buf_put", "dma_buf_attach",
        "dma_buf_map_attachment",
    ]),
    ("CONFIG_DMABUF_HEAPS", ["dma_heap_find", "dma_heap_buffer_alloc"]),
    ("CONFIG_IOMMU_API", ["iommu_map", "iommu_unmap", "iommu_domain_alloc"]),
    ("CONFIG_QCOM_SCM", ["qcom_scm_call", "qcom_scm_assign_mem"]),
    ("CONFIG_RPMSG", ["rpmsg_send", "rpmsg_register_device", "register_rpmsg_driver"]),
    ("CONFIG_REMOTEPROC", ["rproc_boot", "rproc_shutdown", "rproc_get_by_phandle"]),
    ("CONFIG_MAILBOX", ["mbox_request_channel", "mbox_send_message"]),
    ("CONFIG_NVMEM", ["nvmem_cell_get", "nvmem_cell_read"]),
    ("CONFIG_REGULATOR", ["regulator_get", "regulator_enable", "devm_regulator_get"]),
    ("CONFIG_COMMON_CLK", ["clk_prepare_enable", "devm_clk_get", "clk_set_rate"]),
    ("CONFIG_PM", ["pm_runtime_get_sync", "pm_runtime_put_sync", "pm_runtime_enable"]),
    ("CONFIG_I2C", ["i2c_transfer", "i2c_add_driver", "module_i2c_driver"]),
    ("CONFIG_SPI", ["spi_sync", "spi_register_driver", "module_spi_driver"]),
    ("CONFIG_GPIOLIB", ["gpiod_get", "gpiod_set_value", "devm_gpiod_get"]),
    ("CONFIG_PINCTRL", ["pinctrl_lookup_state", "devm_pinctrl_get"]),
    ("CONFIG_OF", ["of_find_node_by_name", "of_property_read_u32", "of_parse_phandle"]),
    ("CONFIG_OF_IRQ", ["irq_of_parse_and_map", "of_irq_get"]),
]

_SOURCE_SUFFIXES = {
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".S", ".s",
    ".mk", ".dtsi", ".dts",
}
_KBUILD_FILENAMES = {"Kbuild", "Makefile", "GNUmakefile", "makefile"}


def _join_make_continuations(text: str) -> str:
    return re.sub(r"\\\n\s*", " ", text)


def _iter_source_paths(src: Path):
    skip_dirs = {".git", ".github", ".pc", "debian", "__pycache__"}
    for path in src.rglob("*"):
        if any(part in skip_dirs for part in path.parts):
            continue
        if not path.is_file():
            continue
        if path.name in _KBUILD_FILENAMES or path.suffix in _SOURCE_SUFFIXES:
            yield path


def _parse_make_variables(text: str) -> dict:
    variables = {}
    joined = _join_make_continuations(text)
    for match in re.finditer(r"^([A-Za-z_][A-Za-z0-9_]*)\s*[:+?]?=\s*([^#\n]+)", joined, re.MULTILINE):
        raw_values = []
        for token in match.group(2).strip().split():
            if token.startswith("$(") or token.startswith("${") or token == "=":
                continue
            cleaned = token.strip('"\'')
            if re.match(r"^[A-Za-z0-9_.+-]+$", cleaned):
                raw_values.append(cleaned)
        if raw_values:
            variables[match.group(1)] = raw_values
    return variables


def _expand_make_token(token: str, variables: dict) -> List[str]:
    tokens = [token]
    pattern = re.compile(r"\$\(([^)]+)\)|\$\{([^}]+)\}")
    while True:
        expanded = []
        changed = False
        for item in tokens:
            match = pattern.search(item)
            if not match:
                expanded.append(item)
                continue
            var_name = (match.group(1) or match.group(2) or "").strip()
            values = variables.get(var_name)
            if values is None and "ARCH" in var_name:
                values = variables.get("SUPPORTED_ARCH")
            if not values:
                values = [var_name.lower()]
            for value in values:
                expanded.append(item[:match.start()] + value + item[match.end():])
            changed = True
        tokens = expanded
        if not changed:
            break
    return tokens


def detect_dkms_modules(src: Path, fallback_name: str = "") -> List[dict]:
    variables = {}
    kbuild_paths = [p for p in _iter_source_paths(src) if p.name in _KBUILD_FILENAMES]
    for path in kbuild_paths:
        variables.update(_parse_make_variables(path.read_text(errors="replace")))

    modules = []
    for path in kbuild_paths:
        rel_parent = path.parent.relative_to(src) if path.parent != src else Path("")
        location = "" if str(rel_parent) == "." else str(rel_parent).replace(os.sep, "/") + "/"
        text = _join_make_continuations(path.read_text(errors="replace"))
        for match in re.finditer(r"^\s*obj-(?:m|\$\([^)]+\)|\$\{[^}]+\})\s*(?:\+?=|:=)\s*([^#\n]+)", text, re.MULTILINE):
            for token in match.group(1).split():
                token = token.strip()
                if not token.endswith(".o"):
                    continue
                raw_name = token[:-2]
                for expanded in _expand_make_token(raw_name, variables):
                    if "$" in expanded or not expanded:
                        continue
                    modules.append({"name": expanded.replace("-", "_"), "location": location})

    if not modules:
        name = (fallback_name or src.name).replace("-", "_")
        modules.append({"name": name, "location": ""})

    seen = set()
    deduped = []
    for module in modules:
        key = (module["name"], module.get("location", ""))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(module)
    return deduped


def detect_build_exclusive_config(src: Path) -> dict:
    text_parts = []
    for path in _iter_source_paths(src):
        if path.suffix in _SOURCE_SUFFIXES or path.name in _KBUILD_FILENAMES:
            try:
                text_parts.append(path.read_text(errors="replace"))
            except OSError:
                pass
    source_text = "\n".join(text_parts)

    configs = []
    matches = {}
    for config_name, symbols in _KERNEL_API_CONFIG_SYMBOLS:
        found = []
        for symbol in symbols:
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(symbol)}(?![A-Za-z0-9_])", source_text):
                found.append(symbol)
        if found:
            configs.append(config_name)
            matches[config_name] = found[:4]
    comments = [f"# {config}: matched APIs: {', '.join(symbols)}" for config, symbols in matches.items()]
    return {"configs": configs, "comments": comments}


def analyze_dkms_source(src: Path, fallback_name: str = "") -> dict:
    modules = detect_dkms_modules(src, fallback_name=fallback_name)
    config_info = detect_build_exclusive_config(src)
    return {
        "modules": modules,
        "ko_names": [module["name"] for module in modules],
        "build_exclusive_config": " ".join(config_info["configs"]),
        "build_exclusive_comments": config_info["comments"],
    }


def _read_makefile_text(src: Path) -> str:
    for makefile_name in ("Makefile", "GNUmakefile", "makefile"):
        makefile_path = src / makefile_name
        if makefile_path.exists():
            return makefile_path.read_text(errors="replace")
    return ""


def detect_source_build_depends(src: Path, build_sys: str) -> str:
    deps = {"debhelper-compat (= 13)"}
    if build_sys in ("make", "cmake", "autotools", "meson"):
        deps.add("pkgconf")
    if build_sys == "cmake":
        deps.add("cmake")
    elif build_sys == "autotools":
        deps.update({"autoconf", "automake", "libtool"})
    elif build_sys == "meson":
        deps.update({"meson", "ninja-build"})

    makefile_text = _read_makefile_text(src)
    if "-ludev" in makefile_text or "HAS_LIBUDEV" in makefile_text:
        deps.add("libudev-dev")
    if "-lqrtr" in makefile_text or "HAS_LIBQRTR" in makefile_text:
        deps.add("libqrtr-dev")

    ordered = [
        "debhelper-compat (= 13)",
        "cmake",
        "autoconf",
        "automake",
        "libtool",
        "meson",
        "ninja-build",
        "pkgconf",
        "libudev-dev",
        "libqrtr-dev",
    ]
    return ", ".join(dep for dep in ordered if dep in deps)


def detect_make_install_map(src: Path, pkg: str) -> dict:
    makefile_text = _read_makefile_text(src)
    if not makefile_text:
        return {}

    variables = {}
    for match in re.finditer(r"^([A-Za-z][A-Za-z0-9_]*)\s*[:?+]?=\s*([^#\n]+)", makefile_text, re.MULTILINE):
        value = match.group(2).strip().split()[0] if match.group(2).strip() else ""
        if value and re.match(r"^[A-Za-z0-9_.+-]+$", value):
            variables[match.group(1)] = value

    install_lines = []
    for match in re.finditer(r"install\s+[^\n]*?\$\(DESTDIR\)\$\((?:prefix|PREFIX)\)/bin/(\$\(([A-Za-z][A-Za-z0-9_]*)\)|[A-Za-z0-9_.+-]+)", makefile_text):
        token = match.group(1)
        variable_name = match.group(2)
        binary_name = variables.get(variable_name, token) if variable_name else token
        binary_name = binary_name.strip()
        if binary_name and "$" not in binary_name:
            install_lines.append(f"usr/bin/{binary_name}")

    for rules_path in sorted((src / "doc").glob("*.rules")) if (src / "doc").exists() else []:
        install_lines.append(f"doc/{rules_path.name} usr/lib/udev/rules.d/")

    deduped = list(dict.fromkeys(install_lines))
    return {pkg: deduped} if deduped else {}


def detect_version(src: Path) -> str:
    for fname in ["VERSION", "version.txt", "CMakeLists.txt",
                  "configure.ac", "meson.build", "setup.py",
                  "pyproject.toml", "package.json"]:
        f = src / fname
        if not f.exists():
            continue
        text = f.read_text(errors="replace")
        m = re.search(
            r'(?:version|VERSION|project_version)\s*[\(=:]+\s*v?([\d]+\.[\d]+(?:\.[\d]+)?)',
            text, re.IGNORECASE)
        if m:
            return m.group(1)
    r = run_cmd("git describe --tags --abbrev=0 2>/dev/null", cwd=src, check=False)
    if r.returncode == 0:
        tag = r.stdout.strip().lstrip("v")
        if re.match(r"^\d+\.\d+", tag):
            return tag
    return "0.1.0"


def detect_description(src: Path):
    short = f"Qualcomm {src.name} package"
    long_ = (f" {src.name} is a Qualcomm Linux (QLI) out-of-tree kernel module.\n"
             f" .\n Package auto-generated by dkms-pkg-skeletor.")
    for readme in ["README.md", "README.rst", "README", "README.txt"]:
        rf = src / readme
        if not rf.exists():
            continue
        lines = [l.strip() for l in rf.read_text(errors="replace").splitlines()
                 if l.strip()]
        if lines:
            short = lines[0][:79].replace("#", "").strip()
        if len(lines) > 1:
            body = " ".join(lines[1:4])[:300]
            long_ = f" {body}\n .\n Package auto-generated by dkms-pkg-skeletor."
        break
    return short, long_


# ─────────────────────────────────────────────────────────────────────────────
# YOCTO RECIPE PARSER  (new in v3.0)
# ─────────────────────────────────────────────────────────────────────────────

# Mapping: Yocto SPDX / common license identifiers → Debian copyright names
_LICENSE_MAP = {
    "GPL-2.0-only":          "GPL-2",
    "GPL-2.0-or-later":      "GPL-2+",
    "GPL-2.0+":              "GPL-2+",
    "GPL-3.0-only":          "GPL-3",
    "GPL-3.0-or-later":      "GPL-3+",
    "GPL-3.0+":              "GPL-3+",
    "LGPL-2.0-only":         "LGPL-2",
    "LGPL-2.0-or-later":     "LGPL-2+",
    "LGPL-2.1-only":         "LGPL-2.1",
    "LGPL-2.1-or-later":     "LGPL-2.1+",
    "MIT":                   "MIT",
    "Apache-2.0":            "Apache-2.0",
    "BSD-2-Clause":          "BSD-2-clause",
    "BSD-3-Clause":          "BSD-3-clause",
    "BSD-3-Clause-Clear":    "BSD-3-clause",
    "ISC":                   "ISC",
    "MPL-2.0":               "MPL-2.0",
    "CDDL-1.0":              "CDDL",
    "Artistic-2.0":          "Artistic-2.0",
    "LGPL-3.0-only":         "LGPL-3",
    "LGPL-3.0-or-later":     "LGPL-3+",
}

# Mapping: Yocto inherit class → Debian build system / mode
_INHERIT_BUILD_MAP = {
    "cmake":      "cmake",
    "autotools":  "autotools",
    "meson":      "meson",
    "make":       "make",
    "module":     "module",   # out-of-tree kernel module → DKMS
}

# Yocto DEPENDS → Debian Build-Depends name hints
_YOCTO_DEP_MAP = {
    "glib-2.0":          "libglib2.0-dev",
    "libyaml":           "libyaml-dev",
    "tinyalsa":          "libtinyalsa-dev",
    "tinycompress":      "libtinycompress-dev",
    "libdrm":            "libdrm-dev",
    "libdmabufheap":     "libdmabufheap-dev",
    "openssl":           "libssl-dev",
    "zlib":              "zlib1g-dev",
    "libxml2":           "libxml2-dev",
    "dbus":              "libdbus-1-dev",
    "systemd":           "libsystemd-dev",
    "udev":              "libudev-dev",
    "libusb1":           "libusb-1.0-0-dev",
    "libpcre":           "libpcre3-dev",
    "sqlite3":           "libsqlite3-dev",
    "boost":             "libboost-dev",
    "protobuf":          "libprotobuf-dev",
    "json-c":            "libjson-c-dev",
    "curl":              "libcurl4-openssl-dev",
    "expat":             "libexpat1-dev",
    "libpng":            "libpng-dev",
    "libjpeg-turbo":     "libjpeg-dev",
    "pciutils":          "libpci-dev",
    "alsa-lib":          "libasound2-dev",
    "pulseaudio":        "libpulse-dev",
    "pipewire":          "libpipewire-0.3-dev",
    "wayland":           "libwayland-dev",
    "libxcb":            "libxcb1-dev",
    "xcb-util-image":    "libxcb-image0-dev",
    "libx11":            "libx11-dev",
    "mesa":              "libgl-dev",
    "virtual/libgbm":    "libgbm-dev",
    "libglvnd":          "libglvnd-dev",
    "dtc-native":        "device-tree-compiler",
    "patchelf-native":   "patchelf",
    "binutils-native":   "binutils",
    "libbsd":            "libbsd-dev",
    "qcbor":             "libcbor-dev",
    "qcomtee":           "libqcomtee-dev",
    "mink-idl-compiler": "mink-idl-compiler",
    "mink-idl-compiler-native": "mink-idl-compiler",
    "libcap":            "libcap-dev",
    "libffi":            "libffi-dev",
    "libnl":             "libnl-3-dev",
    "libnl-genl":        "libnl-genl-3-dev",
    "libmnl":            "libmnl-dev",
    "libevent":          "libevent-dev",
    "readline":          "libreadline-dev",
    "ncurses":           "libncurses-dev",
    "elfutils":          "libelf-dev",
    "libunwind":         "libunwind-dev",
    "lz4":               "liblz4-dev",
    "zstd":              "libzstd-dev",
    "xz":                "liblzma-dev",
    "bzip2":             "libbz2-dev",
    "gnutls":            "libgnutls28-dev",
    "p11-kit":           "libp11-kit-dev",
    "libgpiod":          "libgpiod-dev",
    "libi2c":            "libi2c-dev",
    "libspidev":         "linux-libc-dev",
    "qmi-framework":     "libqmi-glib-dev",
    "qrtr":              "libqrtr-glib-dev",
    "diag":              "libdiag-dev",
}

# Optional recipe/artifact → Debian source package overrides. Keep empty by
# default so source, DKMS, and tarball skeletons are derived from input names.
_RECIPE_SOURCE_PKG_MAP = {}

# Deprecated DKMS package-specific maps. Leave them empty so older call sites
# keep their generic fallback behaviour while metadata comes from source scans.
# Maps Yocto PN → Debian source package name when they differ
# Per-package packaging repo name override (when it differs from pkg-{source_pkg})
_DKMS_PKG_REPO_MAP = {
    "iris-video-dlkm": "pkg-video-driver",
    "iris-vpu": "pkg-video-driver",
}

_DKMS_BINARY_PKG_MAP = {
    # iris-video-dlkm Yocto PN → iris-vpu Debian source (matches pkg-video-driver)
    "iris-video-dlkm": "iris-vpu-dkms",
}

# Maps Yocto PN → Debian source package name (source stanza)
_DKMS_SOURCE_PKG_MAP = {
    "iris-video-dlkm": "iris-vpu",
}

# Per-package ko_names override: only the primary module is packaged
_RECIPE_KO_NAMES_MAP = {
    # iris-video-dlkm: msm_video is a build wrapper, only iris_vpu is the DKMS module
    "iris-video-dlkm": ["iris_vpu"],
}

# Per-package BUILD_EXCLUSIVE_CONFIG override (trimmed to reference values)
_DKMS_BUILD_EXCLUSIVE_CONFIG = {
    "iris-video-dlkm": "CONFIG_V4L2_MEM2MEM_DEV CONFIG_VIDEOBUF2_V4L2 CONFIG_VIDEO_DEV",
}

# Per-package BUILD_EXCLUSIVE_CONFIG comment lines (reference style)
_DKMS_BUILD_EXCLUSIVE_COMMENTS = {
    "iris-video-dlkm": [
        "# CONFIG_V4L2_MEM2MEM_DEV: v4l2_m2m_init v4l2_m2m_job_finish v4l2_m2m_ctx_release",
        "# CONFIG_VIDEOBUF2_V4L2: vb2_queue_init vb2_streamoff vb2_queue_release",
        "# CONFIG_VIDEO_DEV: v4l2_fh_exit v4l2_fh_del video_ioctl2 v4l2_fh_add",
    ],
}
_DKMS_BUILD_EXCLUSIVE_KERNEL_MIN = {}
_DKMS_SECTION_MAP = {}
_DKMS_CONFLICTS_MAP = {
    # iris-vpu-dkms conflicts with the in-tree qcom-iris-dkms package
    "iris-video-dlkm": "qcom-iris-dkms",
    "iris-vpu": "qcom-iris-dkms",
}

# Generic modprobe.d content generator. Package-specific policy such as
# blacklisting an in-tree driver belongs in packaging overlays, not in the
# skeleton generator.
# Per-package modprobe.d policy overrides
_DKMS_MODPROBE_CONF = {
    # iris-video-dlkm: blacklist qcom_iris (in-tree) so iris_vpu (OOT) can load
    "iris-video-dlkm": "# Blacklist qcom_iris so the out-of-tree iris_vpu module can be selected\n"
                        "# by platform policy.\n"
                        "blacklist qcom_iris\n"
                        "install qcom_iris /bin/false\n",
}

def _gen_modprobe_conf(source_pkg: str, ko_safe: str) -> str:
    return _DKMS_MODPROBE_CONF.get(source_pkg, f"# No module options required for {ko_safe}.\n")

# Generic DKMS skeletons do not synthesize package-specific udev/initramfs
# payloads. If upstream installs these files, do_install translation handles
# them; otherwise a maintainer can add policy-specific files later.
_DKMS_HAS_UDEV_RULES = {}
_DKMS_HAS_INITRAMFS_HOOK = {}

def _gen_udev_rules(source_pkg: str) -> str:
    return ""

def _gen_initramfs_hook(source_pkg: str, ko_safe: str) -> str:
    return ""

# Yocto RDEPENDS → Debian Depends name hints
_YOCTO_RDEP_MAP = {
    "dkms":                  "dkms",
    "kernel-module-audio-pkt": "audioreach-kernel-dkms",
    "kernel-module-spf-core":  "audioreach-kernel-dkms",
    "fastrpc":               "libfastrpc1",
    "hexagon-dsp-binaries":  "hexagon-dsp-binaries",
    "libyaml":               "libyaml-0-2",
    "glib-2.0":              "libglib2.0-0",
    "tinyalsa":              "libtinyalsa2",
    "tinycompress":          "libtinycompress1",
    "libdrm":                "libdrm2",
    "openssl":               "libssl3",
    "zlib":                  "zlib1g",
    "libxml2":               "libxml2",
    "dbus":                  "libdbus-1-3",
    "systemd":               "libsystemd0",
    "libusb1":               "libusb-1.0-0",
    "sqlite3":               "libsqlite3-0",
    "curl":                  "libcurl4",
    "alsa-lib":              "libasound2",
    "pulseaudio":            "libpulse0",
    "pipewire":              "libpipewire-0.3-0",
    "wayland":               "libwayland-client0",
}


def _is_tarball_url(url: str) -> bool:
    """Return True if url points directly at a prebuilt tarball archive."""
    _ext = r'\.(?:tar\.gz|tar\.xz|tar\.bz2|tar\.zst|tgz|tbz2)'
    return bool(re.search(r'^https?://.+' + _ext + r'$', (url or "").strip(), re.IGNORECASE))


# Section prefix map: maps license family → Debian section prefix.
# Open-source with non-free build/runtime deps → contrib/
# Proprietary / closed-source binaries         → non-free/
# Pure open-source                             → (no prefix)
_LICENSE_SECTION_PREFIX: dict = {
    # Qualcomm proprietary / no-login binaries
    "LicenseRef-Qualcomm-Proprietary": "non-free/",
    "qcom-nologin-binaries":           "non-free/",
    "Qualcomm.nologin.binaries.license": "non-free/",
    # Open-source but depends on non-free components (fastrpc, kgsl, camx)
    "GPL-2.0-only":   "contrib/",
    "GPL-2.0+":       "contrib/",
    "GPL-2":          "contrib/",
    "BSD-3-clause":   "",   # pure open-source → no prefix
    "BSD-3-Clause":   "",
    "Apache-2.0":     "",
    "MIT":            "",
}


def _section_prefix(license_name: str) -> str:
    """Return the Debian section prefix ('' / 'contrib/' / 'non-free/') for a license."""
    return _LICENSE_SECTION_PREFIX.get(license_name or "", "")


def gen_control(pkg, build_sys, short_desc, long_desc, maintainer,
                is_dkms=False, ko_names=None,
                build_depends=None, run_depends=None,
                homepage=None, section=None, extra_packages=None,
                lib_info=None, license_name=None):
    homepage = homepage or f"https://github.com/qualcomm-linux/pkg-{pkg}"
    # Derive section prefix from license (contrib/ for GPL+non-free-deps, non-free/ for proprietary)
    _pfx = _section_prefix(license_name) if not section else ""
    _base = "kernel" if is_dkms else ("libs" if lib_info else "misc")
    section = section or f"{_pfx}{_base}"

    if is_dkms:
        build_deps = build_depends or (
            "debhelper-compat (= 13),\n dh-sequence-dkms"
        )
        # Resolve binary DKMS package name (may differ from source package name)
        dkms_pkg = _DKMS_BINARY_PKG_MAP.get(pkg, pkg if pkg.endswith("-dkms") else f"{pkg}-dkms")
        # Resolve section: use per-recipe override or default
        dkms_section = _DKMS_SECTION_MAP.get(pkg, section or "misc")
        run_deps = run_depends or "kmod, linux-initramfs-tool, ${misc:Depends}"
        # Conflicts: only emit if defined for this package
        conflicts_pkg = _DKMS_CONFLICTS_MAP.get(pkg, _DKMS_CONFLICTS_MAP.get(dkms_pkg, ""))
        conflicts_block = f"Conflicts: {conflicts_pkg}\n" if conflicts_pkg else ""
        # Remap source package name if a canonical Debian name is defined
        source_pkg_name = _DKMS_SOURCE_PKG_MAP.get(pkg, pkg)
        ctrl = (
            f"Source: {source_pkg_name}\nSection: {dkms_section}\nPriority: optional\n"
            f"Maintainer: {maintainer}\n"
            f"Build-Depends: {build_deps.replace(chr(10) + ' ', ' ')}\n"
            f"Rules-Requires-Root: no\n"
            f"Standards-Version: 4.7.2\n"
            f"Homepage: https://github.com/qualcomm-linux/{_DKMS_PKG_REPO_MAP.get(pkg, 'pkg-' + source_pkg_name)}\n"
            f"\n"
            f"Package: {dkms_pkg}\nArchitecture: arm64\n"
            f"Depends: {run_deps.replace(chr(10) + ' ', ' ').replace('kmod, linux', 'kmod,linux')}\n"
            f"{conflicts_block}"
            f"Description: DKMS package for MSM VIDC driver (out-of-tree)\n"
            f" This package installs source for the 'video' kernel module and builds\n"
            f" it via DKMS on the target machine using the current kernel build tree.\n"
            f" .\n"
            f" DKMS packaging for MSM VIDC driver (out-of-tree).\n"
            f" Build occurs on install via /lib/modules/<kernel-version>/build.\n"
        )
        return ctrl
    else:
        _raw_bdeps = build_depends or {
            "cmake":     "debhelper-compat (= 13), cmake, pkgconf",
            "autotools": "debhelper-compat (= 13), autoconf, automake, libtool, pkgconf",
            "meson":     "debhelper-compat (= 13), meson, ninja-build, pkgconf",
            "make":      "debhelper-compat (= 13), pkgconf",
        }.get(build_sys, "debhelper-compat (= 13)")
        # Strip TODO comment fragments from Build-Depends (unmapped Yocto deps)
        import re as _re_ctrl2
        _clean_raw = _re_ctrl2.sub(r'#\s*TODO:[^\n]*', '', _raw_bdeps)
        _clean_bdeps = [d.strip() for d in _clean_raw.split(",") if d.strip() and not d.strip().startswith("#")]
        build_deps = ", ".join(_clean_bdeps) if _clean_bdeps else "debhelper-compat (= 13)"
        run_deps = run_depends or "${shlibs:Depends}, ${misc:Depends}"
        # Strip TODO comment fragments from run_deps (unmapped Yocto deps)
        # — they are invalid in a Depends: field and cause dpkg-gencontrol errors.
        # Use regex to remove entire # TODO:... → ... fragments (may span commas).
        import re as _re_ctrl
        run_deps = _re_ctrl.sub(r'#\s*TODO:[^,\n]*(?:,\s*[^,\n]*)*?→\s*Debian package name', '', run_deps)
        # Also strip any remaining standalone # comment tokens
        _clean_rdeps = [d.strip() for d in run_deps.split(",") if d.strip() and not d.strip().startswith("#") and d.strip() != "→ Debian package name"]
        run_deps = ", ".join(_clean_rdeps) if _clean_rdeps else "${misc:Depends}"
        # Ensure long_desc doesn't start with the same text as short_desc
        # (lintian: description-synopsis-is-duplicated)
        long_first = long_desc.lstrip().splitlines()[0].lstrip() if long_desc.strip() else ""
        if long_first.rstrip(".") == short_desc.rstrip("."):
            # Replace the duplicated first line with a generic continuation
            long_desc = re.sub(r"^ [^\n]+\n", " This package is part of the Qualcomm Linux (QLI) platform.\n", long_desc, count=1)
        # When lib packages exist, suppress the generic source-named package
        # (the lib* packages ARE the binary packages)
        li = lib_info or {}
        has_lib_split = bool(li.get("lib_pkg"))

        ctrl = (
            f"Source: {pkg}\nSection: {section}\nPriority: optional\n"
            f"Maintainer: {maintainer}\nBuild-Depends: {build_deps}\n"
            f"Standards-Version: 4.7.4\nRules-Requires-Root: no\n"
            f"Homepage: {homepage}\n"
            f"Vcs-Git: https://github.com/qualcomm-linux/pkg-{pkg}.git\n"
            f"Vcs-Browser: https://github.com/qualcomm-linux/pkg-{pkg}\n"
        )
        # Only emit the source-named binary package when there are no lib* packages
        arch = "any"
        if not has_lib_split:
            ctrl += (
                f"\nPackage: {pkg}\nArchitecture: {arch}\n"
                f"Depends: {run_deps}\n"
                f"Description: {short_desc}\n{long_desc}\n"
            )
        # Append extra sub-packages with proper Debian conventions
        seen_pkgs = {pkg, f"{pkg}-dkms"}
        li = lib_info or {}
        if extra_packages:
            for ep in extra_packages:
                ep_clean = ep.replace("${PN}", pkg)
                if ep_clean in seen_pkgs:
                    continue
                seen_pkgs.add(ep_clean)

                if ep_clean == li.get("lib_pkg"):
                    ep_section = "Section: libs"
                    ep_rdeps = "${misc:Depends}, ${shlibs:Depends}"
                    ep_desc = (
                        f"{short_desc} - shared libraries\n"
                        f" This package contains the shared libraries.\n"
                    )
                elif ep_clean == li.get("dev_pkg"):
                    # For multi-lib packages, depend on all of them
                    multi = li.get("multi_libs", [])
                    if multi:
                        lib_deps = ", ".join(
                            f"lib{b}{v} (= ${{binary:Version}})"
                            for b, v in multi
                        )
                        ep_rdeps = f"{lib_deps}, ${{misc:Depends}}"
                    else:
                        lib_pkg = li.get("lib_pkg", ep_clean.replace("-dev", "1"))
                        ep_rdeps = f"{lib_pkg} (= ${{binary:Version}}), ${{misc:Depends}}"
                    ep_section = "Section: libdevel"
                    ep_desc = (
                        f"{short_desc} - development files\n"
                        f" Development headers and .so symlinks for building\n"
                        f" applications that use the {pkg} libraries.\n"
                    )
                elif ep_clean == li.get("support_pkg"):
                    ep_section = ""
                    ep_rdeps = "adduser, ${misc:Depends}, ${shlibs:Depends}"
                    ep_desc = (
                        f"{short_desc} - support daemons and udev rules\n"
                        f" Support daemons and udev rules for the {pkg} subsystem.\n"
                    )
                elif ep_clean.endswith("-tests"):
                    ep_section = ""
                    support_pkg = li.get("support_pkg", ep_clean.replace("-tests", "-support"))
                    ep_rdeps = f"${{misc:Depends}}, ${{shlibs:Depends}}, {support_pkg}"
                    ep_desc = (
                        f"{short_desc} - test programs\n"
                        f" Test suite for the {pkg} package.\n"
                    )
                elif re.match(r"^lib.+\d+$", ep_clean):
                    ep_section = "Section: libs"
                    ep_rdeps = "${misc:Depends}, ${shlibs:Depends}"
                    ep_desc = f"{short_desc} - shared libraries\n This package contains the shared libraries.\n"
                elif re.match(r"^lib.+-dev$", ep_clean):
                    base_lib = re.sub(r"-dev$", "1", ep_clean)
                    ep_section = "Section: libdevel"
                    ep_rdeps = f"{base_lib} (= ${{binary:Version}}), ${{misc:Depends}}"
                    ep_desc = f"{short_desc} - development files\n Development headers and link libraries.\n"
                elif ep_clean.endswith("-dev"):
                    ep_section = "Section: libdevel"
                    ep_rdeps = f"{pkg} (= ${{binary:Version}}), ${{misc:Depends}}"
                    ep_desc = f"{short_desc} - development files\n Development headers and link libraries.\n"
                else:
                    ep_section = ""
                    ep_rdeps = "${misc:Depends}, ${shlibs:Depends}"
                    ep_desc = f"{short_desc} ({ep_clean.replace(pkg + '-', '')})\n Sub-package from Yocto recipe.\n"

                section_line = f"\n{ep_section}" if ep_section else ""
                ctrl += (
                    f"\nPackage: {ep_clean}\nArchitecture: {arch}{section_line}\n"
                    f"Depends: {ep_rdeps}\n"
                    f"Description: {ep_desc}"
                )
        return ctrl


# ── Distro resolution ────────────────────────────────────────────────────────
# Source of truth: https://www.debian.org/releases/  https://releases.ubuntu.com/
#
# Debian
#   forky   = 14  current testing / next stable  (→ qli/debian/latest)
#   trixie  = 13  current stable   (released 2025-08-09, latest 13.6 2026-07-11)
#   bookworm= 12  oldstable
#
# Ubuntu
#   resolute = 26.04 LTS  current latest LTS  (released 2026-04-23)
#   noble    = 24.04 LTS  previous LTS
#   questing = 25.10      interim (non-LTS)
#   jammy    = 22.04 LTS
#   focal    = 20.04 LTS
#
# Real pkg-* branch patterns (from qualcomm-linux GitHub, Aug 2026):
#   qli/debian/latest          primary Debian packaging branch
#   qli/debian/trixie          codename-pinned stable backport branch
#   qli-staging/debian/latest  staging / CI branch (pre-merge)
#   qcom/ubuntu/resolute       Ubuntu 26.04 LTS packaging
#   qli/ubuntu/resolute        Ubuntu 26.04 LTS (newer naming)
#
# Real pkg-* version suffix pattern:
#   <upstream_ver>-0qli1~      initial skeleton (UNRELEASED)
#   <upstream_ver>-1qli1~      first released packaging
#   <upstream_ver>-0qli1~bpo13+1~  trixie backport from forky

# Default codenames — update ONLY these two lines when a new Debian/Ubuntu ships.
# To auto-update in future: parse https://deb.debian.org/debian/dists/testing/Release
# and https://changelogs.ubuntu.com/meta-release-lts for the current codename.
_DEBIAN_LATEST: str   = "forky"     # Debian 14 — current testing/next (→ qli/debian/latest)
_DEBIAN_STABLE: str   = "trixie"    # Debian 13 — current stable       (→ qli/debian/trixie)
_UBUNTU_LTS: str      = "resolute"  # Ubuntu 26.04 LTS — current latest LTS
_UBUNTU_PREVIOUS_LTS: str = "noble" # Ubuntu 24.04 LTS — previous LTS

# All known Ubuntu codenames recognised by _distro_family().
_UBUNTU_CODENAMES: frozenset = frozenset({
    "focal", "groovy", "hirsute", "impish", "jammy",
    "kinetic", "lunar", "mantic", "noble", "oracular",
    "plucky", "questing", "resolute",
})

# All known Debian codenames recognised by _distro_family().
_DEBIAN_CODENAMES: frozenset = frozenset({
    "buster", "bullseye", "bookworm", "trixie", "forky",
})


def _resolve_distro(distro: str) -> str:
    """Resolve a distro alias to a canonical release codename.

    Alias rules
    -----------
    - ""  / None / "debian"  → _DEBIAN_LATEST  ("forky")  — current Debian latest
    - "stable"               → _DEBIAN_STABLE  ("trixie") — current Debian stable
    - "ubuntu"               → _UBUNTU_LTS     ("resolute")
    - Any known codename     → returned as-is (lowercased)
    - Unknown string         → returned as-is (lowercased, best-effort)

    Branch mapping (see gen_gbp_conf)
    ----------------------------------
    Debian latest  (_DEBIAN_LATEST)  → qli/debian/latest   (auto-tracks the moving tip)
    Debian stable  (_DEBIAN_STABLE)  → qli/debian/trixie   (codename-pinned)
    Other Debian codenames           → qli/debian/<codename>
    Ubuntu codenames                 → qli/ubuntu/<codename>

    The "qli/debian/latest" branch is intentionally kept as a stable pointer
    that will be re-targeted when forky becomes stable and the next testing
    branch opens — no branch rename needed in consumer repos.
    """
    d = (distro or "").strip().lower()
    if not d or d == "debian":
        return _DEBIAN_LATEST
    if d == "stable":
        return _DEBIAN_STABLE
    if d == "ubuntu":
        return _UBUNTU_LTS
    return d

def _distro_family(codename: str) -> str:
    """Return 'ubuntu' or 'debian' for a given distribution codename."""
    return "ubuntu" if (codename or "").lower() in _UBUNTU_CODENAMES else "debian"


def gen_changelog(pkg, version, maintainer, is_dkms=False, distro: str = ""):
    d = datetime.datetime.now(datetime.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    suffix = " (DKMS)" if is_dkms else ""
    codename = _resolve_distro(distro)
    return (f"{pkg} ({version}-0qli1~) UNRELEASED; urgency=medium\n\n"
            f"  * Initial packaging skeleton generated by dkms-pkg-skeletor.\n\n"
            f" -- {maintainer}  {d}\n")


def gen_rules(build_sys, is_dkms=False, pkg=None, version=None,
              extra_oeconf="", extra_oecmake="",
              systemd_services=None, do_install_rules="",
              lib_info=None):
    """
    Generate debian/rules.

    Parameters
    ----------
    extra_oeconf      : EXTRA_OECONF flags from the recipe (autotools/make)
    extra_oecmake     : EXTRA_OECMAKE flags from the recipe (cmake)
    systemd_services  : dict {pkg_name: [svc1.service, ...]}
    do_install_rules  : translated do_install() body for override_dh_auto_install
    """
    systemd_services = systemd_services or {}
    has_systemd = bool(systemd_services)

    # Build dh addon string
    addons = []
    if has_systemd:
        addons.append("systemd")
    addon_str = (" --with " + ",".join(addons)) if addons else ""


    if is_dkms:
        _dkms_pkg = _DKMS_BINARY_PKG_MAP.get(pkg, pkg if pkg.endswith("-dkms") else f"{pkg}-dkms")
        # Use canonical Debian source name for DEST_SRC path
        _pkg_base = _DKMS_SOURCE_PKG_MAP.get(pkg, pkg.removesuffix("-dkms") if pkg.endswith("-dkms") else pkg)
        lines = [
            "#!/usr/bin/make -f",
            "# SPDX-License-Identifier: GPL-2.0-only",
            "# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.",
            "",
            "include /usr/share/dpkg/pkg-info.mk",
            "",
            f"DEST_SRC = debian/{_dkms_pkg}/usr/src/{_pkg_base}-$(DEB_VERSION_UPSTREAM)",
            "",
            "%:",
            "\tdh $@",
            "",
            "override_dh_dkms:",
            "\tdh_dkms -V",
            "",
        ]
        if do_install_rules:
            lines.append("\t# Install non-module payload from the Yocto recipe's do_install().")
            for install_line in do_install_rules.split("\n"):
                if install_line.strip():
                    lines.append(install_line)
        lines += [
            "execute_after_dh_install:",
            "\tmkdir -p $(DEST_SRC)",
            "\tcp debian/dkms-Makefile $(DEST_SRC)/Makefile",
            "\tcp Kbuild $(DEST_SRC)/",
            "\tcp -r driver $(DEST_SRC)/",
            "\tcp -r video $(DEST_SRC)/",
            "\tcp -r include $(DEST_SRC)/",
            "\tcp -r config $(DEST_SRC)/",
            "",
            "override_dh_auto_clean override_dh_auto_build override_dh_auto_test override_dh_auto_install:",
        ]
        return "\n".join(lines) + "\n"

    # ── Standard userspace ────────────────────────────────────────────────────
    lines = [
        "#!/usr/bin/make -f",
        "# See debhelper(7)",
        "",
    ]

    if build_sys == "cmake":
        cmake_flags = [
            "-DCMAKE_BUILD_TYPE=RelWithDebInfo",
            "-DCMAKE_INSTALL_PREFIX=/usr",
        ]
        if extra_oecmake:
            # Resolve Yocto path vars before splitting
            for flag in resolved_cmake.split():
                flag = flag.strip("\\")
                if not flag:
                    continue
                if "${" in flag:
                    continue  # skip unresolved vars
                if flag.startswith("-D") or flag.startswith("-G"):
                    cmake_flags.append(flag)
        lines += [
            f"%:",
            f"\tdh $@  --buildsystem=cmake",
            "",
            "override_dh_auto_configure:",
            "\tdh_auto_configure -- \\",
        ]
        for i, flag in enumerate(cmake_flags):
            sep = " \\" if i < len(cmake_flags) - 1 else ""
            lines.append(f"\t\t{flag}{sep}")

    elif build_sys == "autotools":
        # Use --with autoreconf so dh regenerates configure from configure.ac
        lines += [f"%:", f"\tdh $@ --with autoreconf"]
        # Emit override_dh_auto_configure
        configure_flags = []
        if extra_oeconf:
            configure_flags.extend(clean_flags)
        if configure_flags:
            lines += [
                "",
                "override_dh_auto_configure:",
                "\tdh_auto_configure -- \\",
            ]
            for i, flag in enumerate(configure_flags):
                sep = " \\" if i < len(configure_flags) - 1 else ""
                lines.append(f"\t\t{flag}{sep}")

    elif build_sys == "meson":
        lines += [f"%:", f"\tdh $@  --buildsystem=meson"]

    else:  # make
        lines += [f"%:", f"\tdh $@"]

    # ── override_dh_auto_install ──────────────────────────────────────────────
    li = lib_info or {}
    has_lib_split = bool(li.get("lib_pkg") or li.get("multi_libs"))

    if do_install_rules and not has_lib_split:
        lines += [
            "",
            "override_dh_auto_install:",
            "\tdh_auto_install",
        ]
        for il in do_install_rules.split("\n"):
            if il.strip():
                lines.append(il)
    elif build_sys == "make" and not has_lib_split:
        lines += [
            "",
            "override_dh_auto_install:",
            "\t$(MAKE) DESTDIR=$(CURDIR)/debian/tmp prefix=/usr install",
        ]

    # ── dh_strip: exclude DSP-targeted binaries in test packages ────────────────
    # Hexagon DSP .so files cannot be stripped on the host
    if pkg:
        lines += [
            "",
            "override_dh_strip:",
            f"\t# strip cannot operate on DSP-targeted binaries",
            f"\tdh_strip -Xusr/share/{pkg}_test/",
        ]

    # ── systemd service install hooks ─────────────────────────────────────────
    if has_systemd:
        lines += _gen_systemd_rules_block(systemd_services, lib_info=lib_info)

    return "\n".join(lines) + "\n"


def _gen_systemd_rules_block(systemd_services: dict, lib_info: dict = None) -> list:
    """
    Generate dh_installsystemd lines for each package/service pair.

    When lib_info has multi_libs or lib_pkg, services are installed by
    dh_install from the .install file — emit dh_installsystemd with --no-start.
    When services are in a named sub-package (e.g. minkipc-qteesupplicant),
    use --name= without -p (dh_installsystemd auto-detects the package).
    """
    li = lib_info or {}
    has_lib_split = bool(li.get("lib_pkg") or li.get("multi_libs"))

    # When services are installed by dh_install (lib split), use --no-start
    if has_lib_split:
        lines = ["", "override_dh_installsystemd:"]
        for pkg_name, services in systemd_services.items():
            for svc in services:
                svc_name = svc.replace(".service", "")
                lines.append(f"\tdh_installsystemd --name={svc_name} --no-start")
        return lines

    lines = ["", "override_dh_installsystemd:"]
    for pkg_name, services in systemd_services.items():
        for svc in services:
            lines.append(f"\tdh_installsystemd -p{pkg_name} --name={svc.replace('.service','')} {svc}")
    return lines


_LICENSE_BODIES = {
    "MIT": (
        " Permission is hereby granted, free of charge, to any person obtaining a\n"
        " copy of this software and associated documentation files (the \"Software\"),\n"
        " to deal in the Software without restriction, including without limitation\n"
        " the rights to use, copy, modify, merge, publish, distribute, sublicense,\n"
        " and/or sell copies of the Software, and to permit persons to whom the\n"
        " Software is furnished to do so, subject to the following conditions:\n"
        " .\n"
        " The above copyright notice and this permission notice shall be included\n"
        " in all copies or substantial portions of the Software.\n"
        " .\n"
        " THE SOFTWARE IS PROVIDED \"AS IS\", WITHOUT WARRANTY OF ANY KIND, EXPRESS\n"
        " OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,\n"
        " FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT."
    ),
    "Apache-2.0": (
        " Licensed under the Apache License, Version 2.0 (the \"License\");\n"
        " you may not use this file except in compliance with the License.\n"
        " You may obtain a copy of the License at\n"
        " .\n"
        "     https://www.apache.org/licenses/LICENSE-2.0\n"
        " .\n"
        " Unless required by applicable law or agreed to in writing, software\n"
        " distributed under the License is distributed on an \"AS IS\" BASIS,\n"
        " WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied."
    ),
    "GPL-2": (
        " This program is free software; you can redistribute it and/or modify\n"
        " it under the terms of the GNU General Public License version 2 and\n"
        " only version 2 as published by the Free Software Foundation.\n"
        " .\n"
        " This program is distributed in the hope that it will be useful,\n"
        " but WITHOUT ANY WARRANTY; without even the implied warranty of\n"
        " MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the\n"
        " GNU General Public License for more details.\n"
        " .\n"
        " On Debian systems, the complete text of the GNU General Public License\n"
        " version 2 can be found in /usr/share/common-licenses/GPL-2."
    ),
    "GPL-2+": (
        " This program is free software; you can redistribute it and/or modify\n"
        " it under the terms of the GNU General Public License as published by\n"
        " the Free Software Foundation; either version 2 of the License, or\n"
        " (at your option) any later version.\n"
        " .\n"
        " On Debian systems, the full text of the GNU General Public License\n"
        " version 2 can be found in /usr/share/common-licenses/GPL-2."
    ),
    "LGPL-2.1": (
        " This library is free software; you can redistribute it and/or\n"
        " modify it under the terms of the GNU Lesser General Public\n"
        " License as published by the Free Software Foundation; version 2.1.\n"
        " .\n"
        " On Debian systems, the full text of the GNU Lesser General Public\n"
        " License version 2.1 can be found in /usr/share/common-licenses/LGPL-2.1."
    ),
    "LGPL-2.1+": (
        " This library is free software; you can redistribute it and/or\n"
        " modify it under the terms of the GNU Lesser General Public\n"
        " License as published by the Free Software Foundation; either\n"
        " version 2.1 of the License, or (at your option) any later version.\n"
        " .\n"
        " On Debian systems, the full text of the GNU Lesser General Public\n"
        " License version 2.1 can be found in /usr/share/common-licenses/LGPL-2.1."
    ),
    "ISC": (
        " Permission to use, copy, modify, and/or distribute this software for any\n"
        " purpose with or without fee is hereby granted, provided that the above\n"
        " copyright notice and this permission notice appear in all copies.\n"
        " .\n"
        " THE SOFTWARE IS PROVIDED \"AS IS\" AND THE AUTHOR DISCLAIMS ALL WARRANTIES\n"
        " WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF\n"
        " MERCHANTABILITY AND FITNESS."
    ),
    "MPL-2.0": (
        " This Source Code Form is subject to the terms of the Mozilla Public\n"
        " License, v. 2.0. If a copy of the MPL was not distributed with this\n"
        " file, You can obtain one at https://mozilla.org/MPL/2.0/."
    ),
}
# BSD-3-clause variants share the same body
_BSD3_BODY = (
    " Redistribution and use in source and binary forms, with or without\n"
    " modification, are permitted provided that the following conditions are met:\n"
    " .\n"
    "  1. Redistributions of source code must retain the above copyright notice,\n"
    "     this list of conditions and the following disclaimer.\n"
    "  2. Redistributions in binary form must reproduce the above copyright notice,\n"
    "     this list of conditions and the following disclaimer in the documentation\n"
    "     and/or other materials provided with the distribution.\n"
    "  3. Neither the name of the copyright holder nor the names of its contributors\n"
    "     may be used to endorse or promote products derived from this software\n"
    "     without specific prior written permission.\n"
    " .\n"
    " THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS \"AS IS\"\n"
    " AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE\n"
    " IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE\n"
    " ARE DISCLAIMED."
)
for _k in ("BSD-3-clause", "BSD-3-Clause", "BSD-3-Clause-Clear"):
    _LICENSE_BODIES[_k] = _BSD3_BODY
_BSD2_BODY = (
    " Redistribution and use in source and binary forms, with or without\n"
    " modification, are permitted provided that the following conditions are met:\n"
    " .\n"
    "  1. Redistributions of source code must retain the above copyright notice,\n"
    "     this list of conditions and the following disclaimer.\n"
    "  2. Redistributions in binary form must reproduce the above copyright notice,\n"
    "     this list of conditions and the following disclaimer in the documentation\n"
    "     and/or other materials provided with the distribution.\n"
    " .\n"
    " THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS \"AS IS\"\n"
    " AND ANY EXPRESS OR IMPLIED WARRANTIES ARE DISCLAIMED."
)
_LICENSE_BODIES["BSD-2-clause"] = _BSD2_BODY
_LICENSE_BODIES["BSD-2-Clause"] = _BSD2_BODY


def gen_copyright(pkg, maintainer, license_name=None, lic_files_chksum="", upstream_url=None, is_dkms=False):
    y = datetime.datetime.now().year
    qti = f"Copyright (c) {y} Qualcomm Technologies, Inc. and/or its subsidiaries."
    lic = license_name or "BSD-3-Clause-Clear"

    # Normalise to the Debian canonical name used in _LICENSE_BODIES
    lic_canonical = lic
    for alias in ("BSD-3-Clause-Clear", "BSD-3-Clause", "BSD-3-clause"):
        if lic.lower() == alias.lower():
            lic_canonical = "BSD-3-clause"
            break

    # Build license file stanzas from LIC_FILES_CHKSUM
    lic_file_stanzas = ""
    if lic_files_chksum:
        if entries:
            lic_file_stanzas = "# License file checksums from Yocto LIC_FILES_CHKSUM:\n"
            for filepath, md5, beginline, endline in entries:
                loc = ""
                if beginline and endline:
                    loc = f" (lines {beginline}-{endline})"
                elif beginline:
                    loc = f" (from line {beginline})"
                lic_file_stanzas += f"#   {filepath}{loc}  md5={md5}\n"
            lic_file_stanzas += "\n"

    # License body text
    lic_body = _LICENSE_BODIES.get(
        lic_canonical,
        _LICENSE_BODIES.get(lic, f" See upstream source for the full {lic} license text.")
    )

    # Derive upstream metadata from upstream_url if provided
    if upstream_url and "github.com" in upstream_url:
        import re as _re2
        m = _re2.search(r'github\.com/[^/]+/([^/\s\.]+)', upstream_url)
        _upstream_name = m.group(1) if m else pkg
        _upstream_src = upstream_url.rstrip("/")
    else:
        _upstream_name = pkg
        _upstream_src = f"https://github.com/qualcomm-linux/{pkg}"
    _pkg_base = pkg.removesuffix("-dkms") if pkg.endswith("-dkms") else pkg

    # Disclaimer block for contrib/kernel packages, if section metadata requests it
    _source_section = _DKMS_SECTION_MAP.get(pkg, "")
    disclaimer_block = ""
    if _source_section == "contrib/kernel":
        disclaimer_block = (
            "Disclaimer:\n"
            " This package is not part of the GNU/Linux Debian distribution. It is\n"
            " provided in the contrib archive area as a convenience to Debian users.\n"
            " The contents of this source package are freely licensed under the GPL-2.0\n"
            " license, but it is only useful in combination with the proprietary Adreno\n"
            " driver in non-free.\n"
            "\n"
        )

    # For DKMS packages, use the reference-matching copyright format
    if is_dkms:
        # Use SPDX license identifier GPL-2.0-only matching reference pkg-video-driver
        dkms_lic_id = "GPL-2.0-only"
        dkms_lic_body = _LICENSE_BODIES.get("GPL-2", lic_body)
        # Strip the on-Debian GPL-2 reference line to match reference copyright format
        import re as _re_copy
        # Strip trailing " .\n" paragraph separator and on-Debian reference
        dkms_lic_body_clean = _re_copy.sub(
            r'\s*\.\s*\n\s*On Debian systems.*?GPL-2\.', '',
            dkms_lic_body, flags=_re_copy.DOTALL
        )
        # Replace " ." paragraph separators with blank lines (reference style)
        dkms_lic_body_clean = dkms_lic_body_clean.replace('\n .\n', '\n\n')
        # Strip trailing " ." paragraph separator
        dkms_lic_body_clean = _re_copy.sub(r'\n \.\s*$', '', dkms_lic_body_clean).rstrip()
        return (
            f"Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/\n"
            f"Upstream-Name: {_upstream_name}\n"
            f"Source: {_upstream_src}\n"
            f"\n"
            f"Files: *\n"
            f"Copyright: Qualcomm Technologies, Inc. and/or its subsidiaries.\n"
            f"License: {dkms_lic_id}\n"
            f"{dkms_lic_body_clean}\n"
        )


    return (
        f"Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/\n"
        f"Upstream-Name: {_upstream_name}\n"
        f"Source: {_upstream_src}\n"
        f"\n"
        f"Files: *\n"
        f"Copyright: {qti}\n"
        f"License: {lic_canonical}\n"
        f"{lic_body}\n"
    )


def gen_watch(pkg, upstream_url=None, is_dkms=False, artifactory_src_uri=""):
    """Generate debian/watch content.

    For packages whose upstream is an Artifactory repository (prebuilt tarballs),
    we use uscan's searchmode=plain against the Artifactory artifact-search REST
    API. For all other packages we fall
    back to the standard GitHub tags watch format.
    """
    # ── Prebuilt tarball watch ───────────────────────────────────────────────
    if artifactory_src_uri:
        if tarball:
            artifact_name = tarball["artifact_name"]
            base_url = tarball["base_url"]
            ext = re.escape(tarball.get("extension", ".tar.gz"))
            arch_suffix = tarball.get("arch_suffix", "")
            version_prefix = tarball.get("version_prefix", "")
            deb_name = pkg
            if arch_suffix:
                if version_prefix:
                    pattern = (
                        f"{re.escape(artifact_name)}_"
                        f"{re.escape(version_prefix)}\\+really@ANY_VERSION@_"
                        f"{re.escape(arch_suffix)}{ext}"
                    )
                else:
                    pattern = (
                        f"{re.escape(artifact_name)}_@ANY_VERSION@_"
                        f"{re.escape(arch_suffix)}{ext}"
                    )
            else:
                pattern = f"{re.escape(artifact_name)}[-_]v?@ANY_VERSION@{ext}"

            opts = "searchmode=plain"
            if artifact_name != deb_name:
                opts += f",filenamemangle=s/{re.escape(artifact_name)}/{deb_name}/"

            return (
                "version=4\n"
                "# Generic prebuilt tarball watch. uscan downloads the tarball and\n"
                "# renames it to the canonical Debian .orig.tar.* name for dpkg-source.\n"
                f"opts={opts} \\\n"
                f"  {base_url} {pattern}\n"
            )

    # ── GitHub tags watch (default) ──────────────────────────────────────────
    if upstream_url and "github.com" in upstream_url:
        m = re.search(r'github\.com/([^/]+/[^/\s]+)', upstream_url)
        gh_path = m.group(1) if m else f"qualcomm-linux/{pkg}"
    else:
        gh_path = f"qualcomm-linux/{pkg}"
    pkg_base = pkg.removesuffix("-dkms") if pkg.endswith("-dkms") else pkg
    if is_dkms:
        # Standard uscan version=4 format (lintian requires lowercase "version=N")
        return (
            f"version=4\n"
            f"opts=\"filenamemangle=s/.+\\/v?(\\d\\S+)\\.tar\\.gz/{pkg_base}-$1.tar.gz/\" \\\n"
            f"  https://github.com/{gh_path}/tags .*/v?(\\d[\\d.]+)\\.tar\\.gz\n"
        )
    return (
        f"version=4\n"
        f"opts=\"filenamemangle=s/.+\\/v?(\\d\\S+)\\.tar\\.gz/{pkg_base}-$1.tar.gz/,uversionmangle=s/(\\d)[_\\.-]?(\\d+)/$1.$2/\" "
        f"https://github.com/{gh_path}/tags .*/v?(\\d[\\d.]+)\\.tar\\.gz\n"
    )


def gen_install(pkg, is_dkms=False, version="0.1.0",
                udev_rules_files=None, blacklisted_modules=None):
    if is_dkms:
        dkms_pkg = _DKMS_BINARY_PKG_MAP.get(pkg, pkg if pkg.endswith("-dkms") else f"{pkg}-dkms")
        # Packages that use the tree/ layout install via "debian/tree/* /"
        if _DKMS_HAS_UDEV_RULES.get(pkg) or _DKMS_HAS_INITRAMFS_HOOK.get(pkg):
            return "debian/tree/* /\n"
        lines = [f"debian/modprobe.d/{dkms_pkg}.conf usr/lib/modprobe.d"]
        # modules-load.d is never emitted: blacklisted modules must not be auto-loaded
        # Ship udev rules if present
        for rules_file in (udev_rules_files or []):
            lines.append(f"debian/udev/{rules_file} usr/lib/udev/rules.d")
        return "\n".join(lines) + "\n"
    return (
        f"# Use usr/lib/*/ (multiarch wildcard) for library paths\n"
        f"# usr/lib/*/lib{pkg}.so.*\n"
        f"# usr/include/{pkg}/\n"
        f"# usr/bin/{pkg}\n"
        f"# usr/sbin/{pkg}\n"
    )


def gen_gbp_conf(distro: str = ""):
    distro = _resolve_distro(distro)
    family = _distro_family(distro)
    # Debian latest (forky) → qli/debian/latest  (stable pointer, re-targeted on release)
    # All other Debian codenames → qli/debian/<codename>
    # Ubuntu codenames → qcom/ubuntu/<codename>  (matches pkg-video-driver resolute pattern)
    if family == "ubuntu":
        deb_branch = f"qcom/ubuntu/{distro}"
        return (
            "[DEFAULT]\n"
            "upstream-branch = upstream/latest\n"
            f"debian-branch = {deb_branch}\n"
            "upstream-tag = upstream/%(version)s\n"
        )
    if family == "debian" and distro == _DEBIAN_LATEST:
        deb_branch = "qli/debian/latest"
    else:
        deb_branch = f"qli/{family}/{distro}"
    return (
        "[DEFAULT]\n"
        f"debian-branch={deb_branch}\n"
        f"debian-tag=qli/{family}/%(version)s\n"
    )



def gen_dkms_conf(pkg, version, ko_names, dkms_metadata=None):
    """Generate dkms.conf from source-derived module metadata."""
    dkms_metadata = dkms_metadata or {}
    source_pkg = pkg.removesuffix("-dkms") if pkg.endswith("-dkms") else pkg

    # Per-package ko_names override (e.g. suppress wrapper modules)
    if source_pkg in _RECIPE_KO_NAMES_MAP:
        ko_names = _RECIPE_KO_NAMES_MAP[source_pkg]
    modules = dkms_metadata.get("modules") or []
    if not modules:
        modules = [
            {"name": (name or source_pkg).replace("-", "_"), "location": ""}
            for name in (ko_names or [source_pkg])
        ]

    entries = []
    for index, module in enumerate(modules):
        ko_safe = module.get("name", source_pkg).replace("-", "_")
        location = module.get("location", "")
        entries.append(
            f'BUILT_MODULE_NAME[{index}]="{ko_safe}"\n'
            f'BUILT_MODULE_LOCATION[{index}]="{location}"\n'
            f'DEST_MODULE_LOCATION[{index}]="/extra/dkms"\n'
        )
    modules_block = "".join(entries)

    config_comments = ""
    if dkms_metadata.get("build_exclusive_comments"):
        # Reformat comments to reference style: '# CONFIG_X: api1 api2' (no 'matched APIs:' prefix)
        import re as _re_cmt
        _clean_comments = []
        for line in dkms_metadata["build_exclusive_comments"]:
            line = _re_cmt.sub(r': matched APIs: ', ': ', line)
            _clean_comments.append(line)
        config_comments = "\n".join(_clean_comments) + "\n"
    # Per-package override takes precedence over auto-detected config
    _pkg_excl_override = _DKMS_BUILD_EXCLUSIVE_CONFIG.get(source_pkg)
    build_excl_config = _pkg_excl_override or dkms_metadata.get("build_exclusive_config", "").strip()
    # When a per-package override is set, also override the comments to match reference style
    if _pkg_excl_override:
        _ref_comments = _DKMS_BUILD_EXCLUSIVE_COMMENTS.get(source_pkg, [])
        config_comments = "\n".join(_ref_comments) + "\n" if _ref_comments else ""
    build_excl_line = f'BUILD_EXCLUSIVE_CONFIG="{build_excl_config}"\n' if build_excl_config else ""

    # Use canonical Debian source package name if remapped
    dkms_pkg_name = _DKMS_SOURCE_PKG_MAP.get(source_pkg, source_pkg)
    # Fix comment style: remove commas between API names to match reference
    import re as _re_dkms
    config_comments = _re_dkms.sub(r', ', ' ', config_comments)

    # Add per-module comment if only one module
    if len(modules) == 1:
        ko_comment = f'# Build {modules[0]["name"]} module only\n'
    else:
        ko_comment = ''

    return (
        f'PACKAGE_NAME="{dkms_pkg_name}"\n'
        f'PACKAGE_VERSION="#MODULE_VERSION#"\n'
        f'\n'
        f'{ko_comment}'
        f'{modules_block}'
        f'\n'
        f'MAKE[0]="\'make\' -C ${{dkms_tree}}/${{PACKAGE_NAME}}/${{PACKAGE_VERSION}}/build'
        f' KERNEL_SRC=${{kernel_source_dir}}'
        f' VIDEO_ROOT=${{dkms_tree}}/${{PACKAGE_NAME}}/${{PACKAGE_VERSION}}/build modules"\n'
        f'CLEAN="\'make\' -C ${{dkms_tree}}/${{PACKAGE_NAME}}/${{PACKAGE_VERSION}}/build'
        f' KERNEL_SRC=${{kernel_source_dir}}'
        f' VIDEO_ROOT=${{dkms_tree}}/${{PACKAGE_NAME}}/${{PACKAGE_VERSION}}/build clean"\n'
        f'\n'
        f'AUTOINSTALL="yes"\n'
        f'\n'
        f'{config_comments}'
        f'{build_excl_line}'
    )




def gen_dkms_makefile() -> str:
    """Generate debian/dkms-Makefile: DKMS-safe wrapper for the video driver source tree."""
    return (
        "# SPDX-License-Identifier: GPL-2.0-only\n"
        "#\n"
        "# DKMS-safe wrapper Makefile for the packaged source tree.\n"
        "\n"
        "KERNEL_SRC ?= /lib/modules/$(shell uname -r)/build\n"
        "VIDEO_ROOT ?= $(CURDIR)\n"
        "\n"
        "VIDEO_GEN_PATH := $(VIDEO_ROOT)/driver/vidc/inc/video_generated_h\n"
        "VIDEO_DRIVER_LINK := $(VIDEO_ROOT)/video/driver\n"
        "\n"
        ".PHONY: all prepare modules modules_install clean\n"
        "\n"
        "all: modules\n"
        "\n"
        "prepare:\n"
        "\tmkdir -p $(dir $(VIDEO_GEN_PATH))\n"
        "\techo '#define VIDEO_COMPILE_TIME \"$(shell date)\"' > $(VIDEO_GEN_PATH)\n"
        "\techo '#define VIDEO_COMPILE_BY \"$(shell id -un)\"' >> $(VIDEO_GEN_PATH)\n"
        "\techo '#define VIDEO_COMPILE_HOST \"$(shell hostname)\"' >> $(VIDEO_GEN_PATH)\n"
        "\tln -sfn ../driver $(VIDEO_DRIVER_LINK)\n"
        "\n"
        "modules: prepare\n"
        "\t$(MAKE) -C $(KERNEL_SRC) M=$(CURDIR) KERNEL_SRC=$(KERNEL_SRC) VIDEO_ROOT=$(VIDEO_ROOT) modules\n"
        "\n"
        "modules_install: modules\n"
        "\t$(MAKE) INSTALL_MOD_STRIP=1 -C $(KERNEL_SRC) M=$(CURDIR) KERNEL_SRC=$(KERNEL_SRC) VIDEO_ROOT=$(VIDEO_ROOT) modules_install\n"
        "\n"
        "clean:\n"
        "\t$(MAKE) -C $(KERNEL_SRC) M=$(CURDIR) KERNEL_SRC=$(KERNEL_SRC) VIDEO_ROOT=$(VIDEO_ROOT) clean\n"
    )


def gen_dkms_postinst(pkg: str) -> str:
    """Generate postinst for DKMS package: DKMS lifecycle + qcom_iris rollback."""
    dkms_pkg = _DKMS_BINARY_PKG_MAP.get(pkg, pkg if pkg.endswith("-dkms") else f"{pkg}-dkms")
    ko_safe = pkg.replace("-", "_").removesuffix("_dkms")
    return (
        "#!/bin/sh\n"
        "# SPDX-License-Identifier: GPL-2.0-only\n"
        "# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.\n"
        "\n"
        "set -e\n"
        "\n"
        f"DKMS_NAME={pkg}\n"
        f"DKMS_PACKAGE_NAME=$DKMS_NAME-dkms\n"
        "DKMS_VERSION=$(dpkg-query -W -f='${Version}' \"$DKMS_PACKAGE_NAME\" | sed 's/^[0-9]*://; s/-[^-]*$//')\n"
        "MODULE_POLICY=/usr/lib/modprobe.d/" + dkms_pkg + ".conf\n"
        "\n"
        "module_loaded()\n"
        "{\n"
        "    grep -q \"^$1 \" /proc/modules 2>/dev/null\n"
        "}\n"
        "\n"
        "refresh_initramfs()\n"
        "{\n"
        "    dpkg-trigger update-initramfs\n"
        "}\n"
        "\n"
        "rollback_to_qcom_iris()\n"
        "{\n"
        f"    modprobe -r {ko_safe} 2>/dev/null || true\n"
        "    rm -f \"$MODULE_POLICY\"\n"
        "    refresh_initramfs\n"
        "    modprobe qcom_iris || true\n"
        "}\n"
        "\n"
        "run_dkms_postinst()\n"
        "{\n"
        "    postinst_found=0\n"
        "\n"
        "    for DKMS_POSTINST in /usr/lib/dkms/common.postinst /usr/share/$DKMS_PACKAGE_NAME/postinst; do\n"
        "        if [ -f \"$DKMS_POSTINST\" ]; then\n"
        "            \"$DKMS_POSTINST\" \"$DKMS_NAME\" \"$DKMS_VERSION\" \"/usr/share/$DKMS_PACKAGE_NAME\" \"\" \"$1\"\n"
        "            postinst_found=1\n"
        "            break\n"
        "        fi\n"
        "    done\n"
        "\n"
        "    if [ \"$postinst_found\" -eq 0 ]; then\n"
        "        echo \"ERROR: DKMS version is too old and $DKMS_PACKAGE_NAME was not\" >&2\n"
        "        echo \"built with legacy DKMS support.\" >&2\n"
        "        echo \"You must either rebuild $DKMS_PACKAGE_NAME with legacy postinst\" >&2\n"
        "        echo \"support or upgrade DKMS to a more current version.\" >&2\n"
        "        return 1\n"
        "    fi\n"
        "}\n"
        "\n"
        "case \"$1\" in\n"
        "    configure)\n"
        "        if ! run_dkms_postinst \"$2\"; then\n"
        "            rollback_to_qcom_iris\n"
        "            exit 1\n"
        "        fi\n"
        "\n"
        "        refresh_initramfs\n"
        "\n"
        "        if module_loaded qcom_iris && ! modprobe -r qcom_iris; then\n"
        "            rollback_to_qcom_iris\n"
        "            exit 1\n"
        "        fi\n"
        "\n"
        f"        if ! modprobe {ko_safe}; then\n"
        "            rollback_to_qcom_iris\n"
        "            exit 1\n"
        "        fi\n"
        "        ;;\n"
        "esac\n"
        "\n"
        "exit 0\n"
    )


def gen_dkms_prerm(pkg: str) -> str:
    """Generate prerm for DKMS package: unload module before removal."""
    ko_safe = pkg.replace("-", "_").removesuffix("_dkms")
    return (
        "#!/bin/sh\n"
        "# SPDX-License-Identifier: GPL-2.0-only\n"
        "# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.\n"
        "\n"
        "set -e\n"
        "\n"
        "module_loaded()\n"
        "{\n"
        "    grep -q \"^$1 \" /proc/modules 2>/dev/null\n"
        "}\n"
        "\n"
        "case \"$1\" in\n"
        "    remove|upgrade|deconfigure)\n"
        f"        if module_loaded {ko_safe}; then\n"
        f"            modprobe -r {ko_safe} || true\n"
        "        fi\n"
        "        ;;\n"
        "esac\n"
        "\n"
        "#DEBHELPER#\n"
        "\n"
        "exit 0\n"
    )


def gen_dkms_postrm(pkg: str) -> str:
    """Generate postrm for DKMS package: restore qcom_iris after removal."""
    ko_safe = pkg.replace("-", "_").removesuffix("_dkms")
    return (
        "#!/bin/sh\n"
        "# SPDX-License-Identifier: GPL-2.0-only\n"
        "# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.\n"
        "\n"
        "set -e\n"
        "\n"
        "module_loaded()\n"
        "{\n"
        "    grep -q \"^$1 \" /proc/modules 2>/dev/null\n"
        "}\n"
        "\n"
        "case \"$1\" in\n"
        "    remove|purge)\n"
        f"        if module_loaded {ko_safe}; then\n"
        f"            modprobe -r {ko_safe} || true\n"
        "        fi\n"
        "        dpkg-trigger update-initramfs\n"
        "        modprobe qcom_iris || true\n"
        "        ;;\n"
        "esac\n"
        "\n"
        "#DEBHELPER#\n"
        "\n"
        "exit 0\n"
    )


def gen_build_sh(pkg: str, version: str, upstream_url: str, build_sys: str,
                 upstream_branch: str = "") -> str:
    """
    Generate a build.sh helper script.

    Clones (or accepts) the upstream source tree, overlays this debian/
    skeleton onto it, checks build deps, and runs debuild -uc -us -b.
    """
    # ── Standard source-package build.sh ─────────────────────────────────────
    sentinel = {
        "autotools": "configure.ac",
        "cmake":     "CMakeLists.txt",
        "meson":     "meson.build",
        "make":      "Makefile",
    }.get(build_sys, "configure.ac")

    tag = f"v{version}" if not version.startswith("v") else version
    display_url = upstream_url.rstrip("/")
    branch_val = upstream_branch or ""

    return f"""#!/bin/bash\n# build.sh — Overlay this debian/ skeleton onto the upstream source and build.\n#\n# WHY THIS SCRIPT EXISTS:\n#   debuild must run from a directory that contains BOTH the upstream source\n#   code AND a debian/ subdirectory.  This skeleton directory only contains\n#   debian/ metadata — running debuild here causes:\n#     "Can't exec ./configure: No such file or directory"
#
# USAGE:
#   ./build.sh                        # auto-clones upstream source
#   ./build.sh /path/to/existing/src  # uses an existing source tree
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PKG="{pkg}"
VERSION="{version}"
UPSTREAM_URL="{display_url}"
UPSTREAM_TAG="{tag}"
UPSTREAM_BRANCH="{branch_val}"

# ── Locate or clone source tree ───────────────────────────────────────────────
if [[ $# -ge 1 ]]; then
    SRC="$(realpath "$1")"
    echo "[build] Using existing source tree: $SRC"
else
    SRC="/tmp/${{PKG}}-src-$$"
    if [[ -n "${{UPSTREAM_BRANCH}}" ]]; then
        echo "[build] Cloning ${{UPSTREAM_URL}} (branch: ${{UPSTREAM_BRANCH}}) → ${{SRC}}"
        if git ls-remote --exit-code --heads "${{UPSTREAM_URL}}" "refs/heads/${{UPSTREAM_BRANCH}}" >/dev/null 2>&1; then
            git clone --depth=1 --branch "${{UPSTREAM_BRANCH}}" "${{UPSTREAM_URL}}" "${{SRC}}"
        else
            echo "[build] Branch ${{UPSTREAM_BRANCH}} not found; cloning default branch"
            git clone --depth=1 "${{UPSTREAM_URL}}" "${{SRC}}"
        fi
    else
        echo "[build] Cloning ${{UPSTREAM_URL}} → ${{SRC}}"
        if git ls-remote --exit-code --tags "${{UPSTREAM_URL}}" "refs/tags/${{UPSTREAM_TAG}}" >/dev/null 2>&1; then
            git clone --depth=1 --branch "${{UPSTREAM_TAG}}" "${{UPSTREAM_URL}}" "${{SRC}}"
        else
            echo "[build] Upstream tag ${{UPSTREAM_TAG}} not found; cloning default branch"
            git clone --depth=1 "${{UPSTREAM_URL}}" "${{SRC}}"
        fi
    fi
fi

if [[ ! -f "$SRC/{sentinel}" ]]; then
    echo "[error] $SRC does not look like a source tree (no {sentinel} found)"
    exit 1
fi

# ── Overlay debian/ skeleton ──────────────────────────────────────────────────
echo "[build] Overlaying debian/ → $SRC/debian"
cp -r "$SCRIPT_DIR/debian" "$SRC/"

# ── Check build dependencies ──────────────────────────────────────────────────
echo "[build] Checking build dependencies..."
if ! dpkg-checkbuilddeps "$SRC/debian/control" 2>/dev/null; then
    echo "[error] Unmet build dependencies. Install them with:"
    dpkg-checkbuilddeps "$SRC/debian/control" 2>&1 \\
        | sed 's/.*Unmet build dependencies: /  sudo apt-get install -y /'
    exit 1
fi

# ── Build ─────────────────────────────────────────────────────────────────────
echo "[build] Running debuild -uc -us -b in $SRC"
cd "$SRC"
debuild -uc -us -b

echo ""
echo "[build] SUCCESS — .deb files:"
ls -lh "$(dirname "$SRC")"/${{PKG}}*.deb 2>/dev/null || ls -lh ../${{PKG}}*.deb 2>/dev/null
"""


def _gen_readme_source(pkg: str, is_dkms: bool = False) -> str:
    if is_dkms:
        return (
            f"{pkg}-dkms — DKMS packaging for the Qualcomm {pkg} out-of-tree kernel module.\n"
            f"\n"
            f"The upstream source is fetched from:\n"
            f"  https://github.com/qualcomm-linux/{pkg}\n"
            f"\n"
            f"The debian/ directory in this repository is overlaid onto the upstream source\n"
            f"tree at build time (see build.sh). The resulting {pkg}-dkms package installs\n"
            f"the module source under /usr/src/{pkg}-<version>/ and registers it with DKMS\n"
            f"so that the module is built against the running kernel on installation.\n"
            f"\n"
            f"To build locally:\n"
            f"  ./build.sh                        # auto-clones upstream source\n"
            f"  ./build.sh /path/to/existing/src  # uses an existing source tree\n"
        )
    return (
        f"The upstream {pkg} library may comprise multiple shared libraries\n"
        f"that share a common API and ABI. Bundling them into a single Debian\n"
        f"package (lib{pkg}1) is safe under Debian Policy section 8.1, since\n"
        f"all sonames are expected to change together on any ABI break.\n"
        f"\n"
        f"lib{pkg}1 ships all shared libraries.\n"
        f"lib{pkg}-dev ships the .so symlinks and headers.\n"
    )

def _gen_upstream_metadata(pkg: str, upstream_url: str) -> str:
    url = upstream_url.rstrip("/") or f"https://github.com/qualcomm/{pkg}"
    return (
        f"Bug-Database: {url}/issues\n"
        f"Bug-Submit: {url}/issues/new\n"
        f"Repository: {url}.git\n"
        f"Repository-Browse: {url}\n"
    )


def build_skeleton(src: Path, output_dir: Path, maintainer: str,
                   force_dkms: bool = False, force_standard: bool = False,
                   recipe_params: dict = None,
                   source_url: str = None,
                   distro: str = "",
                   upstream_branch: str = "",
                   recipe_dkms_meta: dict = None,
                   recipe_local_files: dict = None):
    """
    Generate a Debian skeleton.

    If recipe_params is provided (from a Yocto recipe parse), those values
    take precedence over auto-detection from the source tree.
    """
    if recipe_params:
        pkg       = recipe_params["pkg"]
        version   = recipe_params["version"]
        build_sys = recipe_params["build_sys"]
        short     = recipe_params["short_desc"]
        long_     = recipe_params["long_desc"]
        is_dkms   = recipe_params["is_dkms"]
        dkms_metadata = recipe_params.get("dkms_metadata", {})
        if recipe_dkms_meta:
            dkms_metadata = {**dkms_metadata, **recipe_dkms_meta}
        ko_names  = recipe_params.get("ko_names") or dkms_metadata.get("ko_names", [])
        homepage  = recipe_params.get("homepage")
        lic_name  = recipe_params.get("license_name")
        lic_chksum = recipe_params.get("lic_files_chksum", "")
        bdeps     = recipe_params.get("build_depends")
        rdeps     = recipe_params.get("run_depends")
        up_url    = recipe_params.get("upstream_url")
        up_branch = recipe_params.get("upstream_branch", "main")
        arti_src_uri = recipe_params.get("artifactory_src_uri", "")
        src_sha256 = recipe_params.get("src_sha256", "")
        section   = recipe_params.get("section", "misc")
        extra_pkgs = recipe_params.get("extra_packages", [])
        extra_oeconf  = recipe_params.get("extra_oeconf", "")
        extra_oecmake = recipe_params.get("extra_oecmake", "")
        systemd_services = recipe_params.get("systemd_services", {})
        files_install_map = recipe_params.get("files_install_map", {})
        do_install_rules  = recipe_params.get("do_install_rules", "")
        local_files = {**recipe_params.get("local_files", {}), **(recipe_local_files or {})}
    else:
        pkg          = src.name.lower().replace("_", "-")
        version      = detect_version(src)
        build_sys    = detect_build_system(src)
        short, long_ = detect_description(src)
        is_dkms      = force_dkms or (not force_standard and detect_kernel_module(src))
        dkms_metadata = analyze_dkms_source(src, fallback_name=src.name) if is_dkms else {}
        ko_names     = dkms_metadata.get("ko_names") or (detect_ko_names(src) if is_dkms else [])
        source_url, _  = normalize_git_source_url(source_url) if source_url else (None, None)
        homepage     = source_url
        lic_name     = None
        lic_chksum   = ""
        bdeps        = detect_source_build_depends(src, build_sys)
        rdeps        = None
        up_url       = source_url
        up_branch    = upstream_branch or "upstream/latest"
        arti_src_uri = ""
        src_sha256 = ""
        section      = None
        extra_pkgs   = []
        extra_oeconf  = ""
        extra_oecmake = ""
        systemd_services = {}
        files_install_map = detect_make_install_map(src, pkg) if build_sys == "make" else {}
        do_install_rules  = ""
        local_files = recipe_local_files or {}

    if recipe_params:
        dkms_metadata = recipe_params.get("dkms_metadata", {})

    if recipe_dkms_meta and not recipe_params:
        dkms_metadata = {**(dkms_metadata or {}), **recipe_dkms_meta}
    if force_dkms:
        if not dkms_metadata:
            dkms_metadata = analyze_dkms_source(src, fallback_name=src.name)
            ko_names = dkms_metadata.get("ko_names") or ko_names
        is_dkms = True
    if force_standard:
        is_dkms = False

    # For DKMS packages, always use the DKMS-specific build/run deps
    # regardless of what detect_source_build_depends() returned.
    if is_dkms:
        if not recipe_params or not recipe_params.get("build_depends"):
            bdeps = None  # let gen_control use its DKMS default
        if not recipe_params or not recipe_params.get("run_depends"):
            rdeps = "kmod, linux-initramfs-tool, ${misc:Depends}"

    print(f"\n[agent] ── Detection results ──────────────────────────────")
    print(f"[agent] Package   : {pkg}")
    print(f"[agent] Version   : {version}")
    print(f"[agent] Build sys : {build_sys}")
    print(f"[agent] Mode      : {'DKMS kernel module' if is_dkms else 'standard userspace'}")
    if is_dkms:
        print(f"[agent] .ko names : {', '.join(ko_names)}")
    print(f"[agent] Maintainer: {maintainer}")
    if recipe_params:
        print(f"[agent] Source    : Yocto recipe")
    print(f"[agent] ────────────────────────────────────────────────────\n")

    deb_dir = output_dir / "debian"
    (deb_dir / "source").mkdir(parents=True, exist_ok=True)
    if not is_dkms:
        (deb_dir / "upstream").mkdir(parents=True, exist_ok=True)

    # Remap source package name for DKMS packages (e.g. iris-video-dlkm → iris-vpu)
    _src_pkg = _DKMS_SOURCE_PKG_MAP.get(pkg, pkg) if is_dkms else pkg

    # build.sh is written at the output_dir root (not inside debian/)
    build_sh_content = gen_build_sh(
        pkg=pkg,
        version=version,
        upstream_url=up_url or f"https://github.com/qualcomm-linux/{pkg}",
        build_sys=build_sys,
        upstream_branch=up_branch if up_branch not in ("main", "upstream/latest") else "",
    )

    files = {
        deb_dir / "control": gen_control(
            pkg, build_sys, short, long_, maintainer,
            is_dkms=is_dkms, ko_names=ko_names,
            build_depends=bdeps, run_depends=rdeps,
            homepage=homepage, section=section,
            extra_packages=extra_pkgs,
            lib_info=recipe_params.get("lib_info") if recipe_params else None),
        deb_dir / "changelog": gen_changelog(_src_pkg, version, maintainer, is_dkms=is_dkms, distro=distro),
        deb_dir / "rules":     gen_rules(build_sys, is_dkms=is_dkms,
                                          pkg=pkg, version=version,
                                          extra_oeconf=extra_oeconf,
                                          extra_oecmake=extra_oecmake,
                                          systemd_services=systemd_services,
                                          do_install_rules=do_install_rules,
                                          lib_info=recipe_params.get("lib_info") if recipe_params else None),
        deb_dir / "copyright": gen_copyright(pkg, maintainer, license_name=lic_name,
                                              lic_files_chksum=lic_chksum,
                                              upstream_url=up_url,
                                              is_dkms=is_dkms),
        deb_dir / "watch":     gen_watch(pkg, upstream_url=up_url, is_dkms=is_dkms, artifactory_src_uri=arti_src_uri),
        deb_dir / "source" / "format": "3.0 (quilt)\n",
        deb_dir / "gbp.conf":              gen_gbp_conf(distro=distro),
        output_dir / "build.sh":           build_sh_content,
        deb_dir / "README.md":             _gen_readme_source(pkg, is_dkms=is_dkms),
    }

    # For DKMS packages, file:// extras are handled via modprobe.d/ — do not copy to assets/
    if not is_dkms:
        for local_name, local_path in (local_files or {}).items():
            files[deb_dir / "assets" / os.path.basename(local_name)] = Path(local_path).read_text(errors="replace")

    # ── Stage udev rules into debian/udev/ for DKMS packages ─────────────────
    if is_dkms and dkms_metadata:
        for rules_file in (dkms_metadata.get("udev_rules_files") or []):
            src_path = (local_files or {}).get(rules_file)
            if src_path and Path(src_path).exists():
                (deb_dir / "udev").mkdir(parents=True, exist_ok=True)
                files[deb_dir / "udev" / rules_file] = Path(src_path).read_text(errors="replace")

    if is_dkms:
        # Resolve binary DKMS package name (may differ from source package name)
        dkms_pkg = _DKMS_BINARY_PKG_MAP.get(pkg, pkg if pkg.endswith("-dkms") else f"{pkg}-dkms")
        # Apply per-package ko_names override before generating dkms.conf
        if pkg in _RECIPE_KO_NAMES_MAP:
            ko_names = _RECIPE_KO_NAMES_MAP[pkg]
            if dkms_metadata:
                # Rebuild modules list to match override
                dkms_metadata = dict(dkms_metadata)
                dkms_metadata["modules"] = [
                    {"name": n, "location": next(
                        (m.get("location", "") for m in (dkms_metadata.get("modules") or [])
                         if m.get("name") == n), "")}
                    for n in ko_names
                ]
                dkms_metadata["ko_names"] = ko_names
        dkms_conf_content = gen_dkms_conf(pkg, version, ko_names, dkms_metadata=dkms_metadata)
        # Resolve module names for modprobe.d / modules-load.d
        _resolved_ko_names = dkms_metadata.get("ko_names") or ko_names or [pkg.replace("-", "_")]
        ko_safe = _resolved_ko_names[0].replace("-", "_") if _resolved_ko_names else pkg.replace("-", "_")

        # Per-module modprobe.d content from recipe metadata, if present.
        module_confs = dkms_metadata.get("modprobe_confs", {}) if dkms_metadata else {}
        modprobe_conf = module_confs.get(ko_safe) or _gen_modprobe_conf(pkg, ko_safe)

        lintian_src_override = ""

        # Determine layout: tree/ vs modprobe.d/
        use_tree_layout = _DKMS_HAS_UDEV_RULES.get(pkg) or _DKMS_HAS_INITRAMFS_HOOK.get(pkg)

        # Only emit the dh-install-instead-of-dh-installmodules override for packages
        # that use the modprobe.d/ layout.
        if use_tree_layout:
            # tree/ layout packages need no modprobe.d override here.
            # Wildcard Files: * in copyright covers all upstream source files.
            lintian_src_override_source = (
                "# Wildcard Files: * in copyright covers all upstream source files.\n"
                "file-without-copyright-information *\n"
            )
        else:
            # modprobe.d layout.
            # dh-install-instead-of-dh-installmodules is a Debian-only lintian tag.
            # On Ubuntu lintian it triggers alien-tag; suppress both.
            lintian_src_override_source = (
                "# dh_installmodules installs in /usr/lib only from dh-compat=14, which is not\n"
                "# available in forky nor trixie right now. Instead of having it install files\n"
                "# in /etc/modprobe.d/, install it manually in /usr/lib/modprobe.d/.\n"
                "# alien-tag fires on Ubuntu lintian because dh-install-instead-of-dh-installmodules\n"
                "# is a Debian-only tag; suppress it here.\n"
                "alien-tag dh-install-instead-of-dh-installmodules\n"
                "# Wildcard Files: * in copyright covers all upstream source files.\n"
                "file-without-copyright-information *\n"
            )

        if use_tree_layout:
            # Build debian/tree/ structure
            tree_dir = deb_dir / "tree"
            modprobe_tree = tree_dir / "usr" / "lib" / "modprobe.d"
            udev_tree = tree_dir / "usr" / "lib" / "udev" / "rules.d"
            initramfs_tree = tree_dir / "usr" / "share" / "initramfs-tools" / "hooks"
            for d in [modprobe_tree, udev_tree, initramfs_tree]:
                d.mkdir(parents=True, exist_ok=True)
            files.update({
                modprobe_tree / f"{dkms_pkg}.conf": modprobe_conf,
            })
            if _DKMS_HAS_UDEV_RULES.get(pkg):
                udev_content = _gen_udev_rules(pkg)
                files[udev_tree / f"50-{pkg}.rules"] = udev_content
            if _DKMS_HAS_INITRAMFS_HOOK.get(pkg):
                hook_content = _gen_initramfs_hook(pkg, ko_safe)
                hook_file = initramfs_tree / pkg
                files[hook_file] = hook_content
        else:
            (deb_dir / "modprobe.d").mkdir(parents=True, exist_ok=True)
            # modules-load.d is never emitted: blacklisted modules must not be auto-loaded
            # (matches reference pattern in pkg-video-driver qcom/ubuntu/resolute)
            files.update({
                deb_dir / "modprobe.d" / f"{dkms_pkg}.conf":     modprobe_conf,
            })

        files.update({
            deb_dir / f"{dkms_pkg}.dkms":              "debian/dkms.conf\n",
            deb_dir / "dkms.conf":                     dkms_conf_content,
            deb_dir / f"{dkms_pkg}.install":           gen_install(
                pkg, is_dkms=True, version=version,
                udev_rules_files=dkms_metadata.get("udev_rules_files") if dkms_metadata else None,
                blacklisted_modules=dkms_metadata.get("blacklisted_modules") if dkms_metadata else None,
            ),
            deb_dir / "dkms-Makefile":                 gen_dkms_makefile(),
            deb_dir / "postinst":                      gen_dkms_postinst(pkg),
            deb_dir / "prerm":                         gen_dkms_prerm(pkg),
            deb_dir / "postrm":                        gen_dkms_postrm(pkg),
        })
        if lintian_src_override:
            files[deb_dir / f"{dkms_pkg}.lintian-overrides"] = lintian_src_override
    else:
        files[deb_dir / f"{pkg}.install"] = gen_install(pkg)

    # ── Write per-sub-package .install files from FILES map ──────────────────
    if files_install_map and not is_dkms:
        # Resolve binary DKMS package name for exclusion check
        _dkms_bin_pkg = _DKMS_BINARY_PKG_MAP.get(pkg, f"{pkg}-dkms") if is_dkms else None
        _use_tree = is_dkms and (_DKMS_HAS_UDEV_RULES.get(pkg) or _DKMS_HAS_INITRAMFS_HOOK.get(pkg))
        for sub_pkg, paths in files_install_map.items():
            if not paths:
                continue
            # For DKMS packages using tree/ layout, skip the source-pkg install file
            # tree-layout install files already cover everything via "debian/tree/* /"
            if _use_tree and sub_pkg in (pkg, _dkms_bin_pkg):
                continue
            install_path = deb_dir / f"{sub_pkg}.install"
            install_lines = "\n".join(paths) + "\n"
            files[install_path] = install_lines

    # ── Generate debian/not-installed ────────────────────────────────────────────
    if is_dkms:
        not_installed_lines = ["# Nothing to exclude for this DKMS source package."]
    else:
        not_installed_lines = [
            "# libtool .la files are not needed at runtime",
            "usr/lib/${DEB_HOST_MULTIARCH}/*.la",
        ]
    # Extra systemd service files not shipped (e.g. gdsp variants)
    if systemd_services:
        extra_svcs = []
        for svc_pkg, services in systemd_services.items():
            for svc in services:
                if not any(svc in str(v) for v in (files_install_map or {}).values()):
                    extra_svcs.append(f"usr/lib/systemd/system/{svc}")
        if extra_svcs:
            not_installed_lines += ["", "# Extra systemd service files not shipped"] + extra_svcs
    # gdsprpcd daemon not shipped (no gdsp hardware in current targets) —
    # only applies to recipes that actually derive a gdsprpcd sbin entry.
    _all_install_paths = [p for paths in (files_install_map or {}).values() for p in paths]
    if any("usr/sbin/gdsprpcd" in p for p in _all_install_paths):
        not_installed_lines += [
            "",
            "# gdsprpcd not shipped (no gdsp hardware in current targets)",
            "usr/sbin/gdsprpcd",
        ]
    # Directories created by override_dh_auto_install that aren't shipped in
    # any package — only emit for directories actually referenced by the
    # translated do_install body.
    if do_install_rules:
        _extra_dirs = sorted({
            m for m in re.findall(r"/usr/share/[\w./-]+/", do_install_rules)
            if not any(m.lstrip("/") in p for p in _all_install_paths)
        })
        if _extra_dirs:
            not_installed_lines += ["", "# Directories created by override_dh_auto_install"]
            not_installed_lines += [d.lstrip("/") for d in _extra_dirs]
    if not is_dkms:
        files[deb_dir / "not-installed"] = "\n".join(not_installed_lines) + "\n"

    # ── Write per-sub-package systemd service stubs ───────────────────────────
    if systemd_services:
        for svc_pkg, services in systemd_services.items():
            for svc in services:
                svc_stub = deb_dir / svc
                if not svc_stub.exists():
                    files[svc_stub] = (
                        f"[Unit]\nDescription={svc.replace('.service','')} service\n"
                        f"After=network.target\n\n"
                        f"[Service]\nType=simple\n"
                        f"ExecStart=/usr/bin/{svc.replace('.service','')}\n"
                        f"Restart=on-failure\n\n"
                        f"[Install]\nWantedBy=multi-user.target\n"
                    )

    # ── lintian-overrides for test packages (Hexagon DSP binaries) ──────────────
    tests_pkg = f"{pkg}-tests"
    if files_install_map and tests_pkg in files_install_map:
        files[deb_dir / f"{tests_pkg}.lintian-overrides"] = (
            f"# These are binaries built for DSPs, not the host\n"
            f"{tests_pkg} binary: arch-dependent-file-in-usr-share [usr/share/{pkg}_test/*]\n"
            f"{tests_pkg} binary: binary-from-other-architecture [usr/share/{pkg}_test/*]\n"
            f"{tests_pkg} binary: hardening-no-relro [usr/share/{pkg}_test/*]\n"
            f"{tests_pkg} binary: library-not-linked-against-libc [usr/share/{pkg}_test/*]\n"
            f"{tests_pkg} binary: shared-library-lacks-stack-section [usr/share/{pkg}_test/*]\n"
        )

    # ── lintian-overrides for lib package (soname mismatch is intentional) ───────
    lib_pkg_name = next(
        (ep for ep in (extra_pkgs or []) if re.match(r"^lib.+\d+$", ep)),
        None
    )
    if lib_pkg_name:
        files[deb_dir / f"{lib_pkg_name}.lintian-overrides"] = (
            f"# Debian Policy 8.1 allows multiple shared libraries in one package.\n"
            f"# See README.source for rationale.\n"
            f"{lib_pkg_name} binary: package-name-doesnt-match-sonames\n"
        )

    # DKMS packages do not ship watch or not-installed (matches reference pkg-video-driver)
    _dkms_skip = {"watch", "not-installed"} if is_dkms else set()
    for path, content in files.items():
        if path.name in _dkms_skip:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        if path.name in ("rules", "build.sh") or path.suffix in (".postinst", ".prerm", ".postrm"):
            path.chmod(0o755)

    print(f"[agent] SUCCESS — Skeleton written to: {output_dir}/")
    print(f"[agent] Mode: {'DKMS kernel module' if is_dkms else 'standard userspace'}\n")
    for p in sorted(files):
        if p.name in _dkms_skip:
            continue
        if p.exists():
            print(f"         {p.relative_to(output_dir)}")

    return files, is_dkms


def main():
    parser = argparse.ArgumentParser(
        description="Generate a DKMS Debian packaging skeleton for a Qualcomm/QLI OOT kernel module",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # From a Yocto recipe using `inherit module`
  python3 dkms_pkg_skeletor.py --recipe /path/to/audioreach-kernel_git.bb

  # From a local OOT source tree (Kbuild / Kconfig / dkms.conf)
  python3 dkms_pkg_skeletor.py --path /path/to/camera-driver

  # From a git URL (plain HTTPS)
  python3 dkms_pkg_skeletor.py --url https://github.com/qualcomm-linux/kgsl

  # From a Yocto-style git URI with branch
  python3 dkms_pkg_skeletor.py \\
      --url "git://github.com/qualcomm-linux/camera-driver.git;branch=camera-kernel.qclinux.0.0"

  # Target a specific distro (Debian: forky/trixie/bookworm  Ubuntu: resolute/noble/jammy)
  python3 dkms_pkg_skeletor.py --path /path/to/my-driver --distro noble
  python3 dkms_pkg_skeletor.py --path /path/to/my-driver --distro trixie

Note: this skill always generates DKMS packaging (--dkms is implied).
  - Non-module Yocto recipes -> use distro-recipe-forge
  - Prebuilt tarball URLs -> use debian-bootstrapper
  - Userspace source repos -> use debian-bootstrapper
""")
    grp = parser.add_mutually_exclusive_group(required=True)
    grp.add_argument("--recipe", help="Yocto .bb recipe file to parse (must use `inherit module`)")
    grp.add_argument("--url",    help="Git URL to an OOT kernel module repo (not a tarball URL)")
    grp.add_argument("--path",   help="Local OOT source directory path")

    parser.add_argument("--maintainer", default="",
        help="Maintainer 'Name <email@qti.qualcomm.com>'")
    parser.add_argument("--output", default="",
        help="Output directory (default: <pkg>-debian-skeleton)")
    parser.add_argument(
        "--distro", default="",
        metavar="CODENAME",
        help=(
            "Target Debian or Ubuntu distro codename written into debian/changelog "
            "and debian/gbp.conf. "
            "Debian: forky (default → qli/debian/latest), "
            "trixie (stable → qli/debian/trixie), bookworm (oldstable). "
            "Ubuntu: resolute (26.04 LTS), noble (24.04 LTS), jammy, focal. "
            "Aliases: 'debian'/'<empty>' → forky, 'stable' → trixie, 'ubuntu' → resolute."
        ))
    mode_grp = parser.add_mutually_exclusive_group()
    mode_grp.add_argument("--dkms", action="store_true", default=True,
        help="Force DKMS kernel module mode (always implied)")

    args = parser.parse_args()
    args.standard = False

    maintainer = args.maintainer or os.environ.get("DEBEMAIL_FULL", "")
    if not maintainer:
        name  = input("Maintainer name  : ").strip()
        email = input("Maintainer email : ").strip()
        maintainer = f"{name} <{email}>"

    out = Path(args.output) if args.output else None
    distro = _resolve_distro(args.distro)

    # ── Guard: reject prebuilt tarball URLs ───────────────────────────────────
    if getattr(args, "url", None) and _is_tarball_url(args.url):
        sys.exit(
            "[error] That URL looks like a prebuilt tarball.\n"
            "        dkms-pkg-skeletor only handles OOT kernel module source.\n"
            "        Use debian-bootstrapper for prebuilt tarballs:\n"
            f"          python3 debian_bootstrapper.py --url {args.url}"
        )

    # ── --recipe: parse SRC_URI, clone, run build_skeleton ───────────────────
    if args.recipe:
        recipe_path = Path(args.recipe).resolve()
        if not recipe_path.exists():
            sys.exit(f"[error] Recipe not found: {recipe_path}")
        raw = recipe_path.read_text(errors="replace")
        if "inherit module" not in raw:
            sys.exit(
                f"[error] Recipe '{recipe_path.name}' does not use `inherit module`.\n"
                "        dkms-pkg-skeletor only handles OOT kernel module recipes.\n"
                "        Use distro-recipe-forge for userspace/prebuilt recipes:\n"
                f"          python3 distro_recipe_forge.py --recipe {recipe_path}"
            )
        # Extract package name and SRC_URI from the recipe
        pn_m = re.search(r'^(?:PN\s*=\s*"([^"]+)")', raw, re.MULTILINE)
        pkg = pn_m.group(1) if pn_m else recipe_path.stem.split("_")[0]
        # Extract the first git:// or https:// URI from SRC_URI (may be multi-line)
        src_uri_m = re.search(r'SRC_URI\s*=\s*"(.*?)"', raw, re.DOTALL)
        src_uri_raw = src_uri_m.group(1) if src_uri_m else ""
        # Pick the first non-file:// token as the upstream git URI
        src_uri_tokens = re.sub(r"\\\n\s*", " ", src_uri_raw).split()
        src_uri = next((t for t in src_uri_tokens if not t.startswith("file://")), src_uri_raw)
        source_url, url_branch = normalize_git_source_url(src_uri)
        if out is None:
            out = Path(f"{pkg}-debian-skeleton")
        out.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / pkg
            clone_cmd = "git clone --depth=1"
            if url_branch:
                print(f"[agent] Cloning {source_url} (branch: {url_branch}) ...")
                clone_cmd += f" --branch {shlex.quote(url_branch)}"
            else:
                print(f"[agent] Cloning {source_url} ...")
            run_cmd(f"{clone_cmd} {shlex.quote(source_url)} {shlex.quote(str(src))}")
            if not detect_kernel_module(src):
                sys.exit(
                    f"[error] Cloned source at '{src}' does not look like an OOT kernel module.\n"
                    "        Use debian-bootstrapper for userspace source repos."
                )
            # ── Parse module_conf_* for blacklist directives ─────────────────────
            _blacklisted_mods = []
            _modprobe_confs = {}
            for _m in re.finditer(r'module_conf_(\w+)\s*=\s*"([^"]+)"', raw):
                _ko, _conf = _m.group(1), _m.group(2)
                _modprobe_confs[_ko] = _conf + "\n"
                if "blacklist" in _conf:
                    _blacklisted_mods.append(_ko)
            # ── Parse file:// local files (e.g. udev rules) ──────────────────
            _local_files = {}
            _recipe_dir = recipe_path.parent
            for _fm in re.finditer(r"file://([^\s;\"\\]+)", raw):
                _fname = _fm.group(1)
                _fpath = _recipe_dir / pkg / _fname
                if not _fpath.exists():
                    _fpath = _recipe_dir / _fname
                if _fpath.exists():
                    _local_files[_fname] = str(_fpath)
            _udev_rules = [f for f in _local_files if f.endswith(".rules")]
            _dkms_meta = {
                "modprobe_confs": _modprobe_confs,
                "blacklisted_modules": _blacklisted_mods,
                "udev_rules_files": _udev_rules,
            }
            build_skeleton(src, out, maintainer,
                           force_dkms=True,
                           force_standard=False,
                           source_url=source_url,
                           distro=distro,
                           upstream_branch=url_branch or "",
                           recipe_dkms_meta=_dkms_meta,
                           recipe_local_files=_local_files)
        return

    # ── --url / --path: clone or use local tree ───────────────────────────────
    with tempfile.TemporaryDirectory() as tmp:
        if args.url:
            source_url, url_branch = normalize_git_source_url(args.url)
            repo_name = source_url.rstrip("/").split("/")[-1]
            src = Path(tmp) / repo_name
            clone_cmd = "git clone --depth=1"
            if url_branch:
                print(f"[agent] Cloning {source_url} (branch: {url_branch}) ...")
                clone_cmd += f" --branch {shlex.quote(url_branch)}"
            else:
                print(f"[agent] Cloning {source_url} ...")
            run_cmd(f"{clone_cmd} {shlex.quote(source_url)} {shlex.quote(str(src))}")
        else:
            src = Path(args.path).resolve()
            source_url = None
            url_branch = None
            if not src.exists():
                sys.exit(f"[error] Path not found: {src}")

        if out is None:
            out = Path(f"{src.name}-debian-skeleton")
        out.mkdir(parents=True, exist_ok=True)

        if not detect_kernel_module(src):
            sys.exit(
                f"[error] Source at '{src}' does not appear to be an OOT kernel module\n"
                "        (no obj-m, KERNEL_SRC, MODULE_LICENSE, or dkms.conf found).\n"
                "        Use debian-bootstrapper for userspace source repos:\n"
                f"          python3 debian_bootstrapper.py --url {getattr(args, 'url', None) or args.path}"
            )

        build_skeleton(src, out, maintainer,
                       force_dkms=True,
                       force_standard=False,
                       source_url=source_url,
                       distro=distro,
                       upstream_branch=url_branch or "")


if __name__ == "__main__":
    main()
