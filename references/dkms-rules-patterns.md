# debian/rules Patterns for DKMS

## Minimal DKMS rules

```makefile
#!/usr/bin/make -f
export DH_VERBOSE = 1

DKMS_NAME    ?= audioreach-kernel
DKMS_VERSION ?= 6.6.52

%:
	dh $@ --with dkms

override_dh_auto_build:
	# Nothing to build at package-build time; DKMS builds at install time

override_dh_auto_install:
	# Nothing to install at package-build time

override_dh_auto_test:
	# Skip test suite (requires running kernel)

override_dh_install:
	dh_install
	install -d debian/$(DKMS_NAME)-dkms/usr/src/$(DKMS_NAME)-$(DKMS_VERSION)
	cp -a . debian/$(DKMS_NAME)-dkms/usr/src/$(DKMS_NAME)-$(DKMS_VERSION)/ || true

override_dh_dkms:
	dh_dkms -V $(DKMS_VERSION)
```

## Install ordering

- `override_dh_auto_install` runs **before** `dh_install` — no-op for DKMS.
- `override_dh_install` runs `dh_install` first, then stages source tree.
- `execute_after_dh_install` (alternative) — use for cpio source copy and `dkms.conf` placement into `DEST_SRC`.

## debian/<pkg>-dkms.install

```
# Install source tree under /usr/src/<name>-<version>/
# (handled by override_dh_install in rules; this file covers docs/extras)
usr/share/doc/audioreach-kernel-dkms/*
```

## Maintainer scripts

### postinst
```bash
#!/bin/sh
set -e
case "$1" in
  configure)
    dkms add     -m audioreach-kernel -v 6.6.52 --rpm_safe_upgrade || true
    dkms build   -m audioreach-kernel -v 6.6.52 || true
    dkms install -m audioreach-kernel -v 6.6.52 --force || true
    ;;
esac
#DEBHELPER#
exit 0
```

### prerm
```bash
#!/bin/sh
set -e
case "$1" in
  remove|upgrade|deconfigure)
    dkms remove -m audioreach-kernel -v 6.6.52 --all --rpm_safe_upgrade || true
    ;;
esac
#DEBHELPER#
exit 0
```

## debian/control binary stanza

```
Package: audioreach-kernel-dkms
Architecture: all
Depends: dkms (>= 3.0), ${misc:Depends}
Description: audioreach-kernel out-of-tree kernel module (DKMS)
 DKMS package for the audioreach-kernel out-of-tree kernel module.
```
