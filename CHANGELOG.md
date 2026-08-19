# Changelog

All notable changes to the `dkms-pkg-skeletor` skill are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/), and the skill
uses [Semantic Versioning](https://semver.org/).

## [1.2.0] — 2026-08-09

### Added
- **assets/** directory with 6 templates:
  - `dkms-params.yml` — input parameters template (input mode, module
    name/version, repo URL, DKMS field overrides for `BUILT_MODULE_NAME`,
    `BUILT_MODULE_LOCATION`, `DEST_MODULE_LOCATION`, `BUILD_EXCLUSIVE_CONFIG`).
  - `dkms-output.yml` — output record written after each run (status, resolved
    dkms.conf values, generated files list, validation results, timestamp, error).
  - `dkms.conf` — blank `dkms.conf` template with all required fields and the
    canonical `MAKE[0]` pattern passing `KERNEL_SRC`, `KDIR`, `KERNELDIR`.
  - `postinst` — `debian/postinst` template with `dkms add/build/install`
    lifecycle and `#DEBHELPER#` hook.
  - `prerm` — `debian/prerm` template with `dkms remove --all` lifecycle and
    `#DEBHELPER#` hook.
  - `DEBUSINE_HINTS.txt` — Debusine CI hints file (`SUITE=trixie`,
    `BUILD_TYPE=dkms`).
- **README.md** updated: added `## Assets` section with copy commands and asset
  descriptions table; updated `## File Structure` tree to include `assets/`.

## [1.1.0] — 2026-08-09

### Added
- **README.md** — comprehensive usage guide covering quick start, supported
  Qualcomm OOT modules list, agent path table (skeleton_agent vs
  deb_skeleton_agent v1/v2), all command forms (recipe, local source, git URL),
  generated files table, validation checklist with manual checks, dkms.conf key
  fields table, file structure, prerequisites, related skills, and examples.
- **CHANGELOG.md** — this file; version history for the skill.

### Changed
- `SKILL.md` front-matter `description` field aligned with the canonical
  skill-registry description used in AGENTS.md.

## [1.0.0] — 2026-07-01

### Added
- Initial skill release.
- Core workflow: locate agent, identify input (recipe/local/URL with `--dkms`),
  generate skeleton, inspect DKMS-specific files, validate, fix generator (not
  output), regenerate final skeleton.
- Generated files: `dkms.conf`, `debian/control`, `debian/rules`,
  `debian/changelog`, `debian/copyright`, `debian/<pkg>-dkms.install`,
  `debian/postinst`, `debian/prerm`, `DEBUSINE_HINTS.txt`.
- Validation checklist: `bash -n`, `py_compile`, `dpkg-checkbuilddeps`.
- Manual checks: `Architecture: all`, `dh-sequence-dkms`, `BUILT_MODULE_LOCATION`,
  `MAKE[0]` kernel vars, `BUILD_EXCLUSIVE_CONFIG` Kconfig scan, `override_dh_install`
  staging, `.install` path under `/usr/src/<name>-<version>/`.
- `references/dkms-conf-guide.md` — dkms.conf field reference and
  Qualcomm-specific patterns.
- `references/dkms-rules-patterns.md` — `debian/rules` patterns for DKMS
  install layout.
- `agents/openai.yaml` — UI metadata for Qgenie interface.
