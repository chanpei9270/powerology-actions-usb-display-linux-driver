#!/bin/bash
# Register evdi 1.15.0 with DKMS so it rebuilds on every kernel update.
# Run with sudo.
set -e
# Path to an extracted evdi source tree (>= 1.14.15 for kernel 7.0 support).
#   git clone --branch v1.15.0 https://github.com/DisplayLink/evdi
SRC="${1:?usage: sudo ./install-dkms.sh /path/to/evdi-1.15.0}"
SRC="$(cd "$SRC" && pwd)"
VER="$(awk -F'"' '/^PACKAGE_VERSION/{print $2}' "$SRC/module/dkms.conf" 2>/dev/null \
       || awk -F= '/^PACKAGE_VERSION/{print $2}' "$SRC/module/dkms.conf")"
[ -n "$VER" ] || { echo "cannot determine evdi version from $SRC/module/dkms.conf"; exit 1; }
echo "evdi version: $VER"

[ "$(id -u)" -eq 0 ] || { echo "run with sudo"; exit 1; }
[ -f "$SRC/module/dkms.conf" ] || { echo "no module/dkms.conf under $SRC"; exit 1; }

echo "== removing any previous evdi DKMS registration =="
dkms remove -m evdi -v "$VER" --all 2>/dev/null || true

echo "== staging source in /usr/src/evdi-$VER =="
rm -rf "/usr/src/evdi-$VER"
mkdir -p "/usr/src/evdi-$VER"
# copy pristine sources only; stale .o files confuse the DKMS build
(cd "$SRC/module" && make clean >/dev/null 2>&1 || true)
cp -r "$SRC/module/." "/usr/src/evdi-$VER/"
find "/usr/src/evdi-$VER" -name '*.o' -o -name '*.ko' -o -name '.*.cmd' \
     -o -name 'Module.symvers' -o -name 'modules.order' | xargs -r rm -f

echo "== dkms add / build / install =="
dkms add     -m evdi -v "$VER"
dkms build   -m evdi -v "$VER"
dkms install -m evdi -v "$VER" --force

echo "== installing libevdi $VER system-wide =="
if [ -f "$SRC/library/libevdi.so.$VER" ]; then
  install -m 755 "$SRC/library/libevdi.so.$VER" /usr/lib/libevdi.so.$VER
  ln -sf "libevdi.so.$VER" /usr/lib/libevdi.so.1
  ldconfig
else
  echo "note: library not built; run 'make -C library' in the evdi tree"
fi

echo "== load on boot with two devices =="
echo evdi > /etc/modules-load.d/evdi.conf
echo "options evdi initial_device_count=2" > /etc/modprobe.d/evdi.conf

depmod -a
echo
dkms status evdi
echo "done."
