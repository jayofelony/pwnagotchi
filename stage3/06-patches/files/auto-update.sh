#!/usr/bin/env bash
# Standalone updater for pwnagotchi itself, independent of the running
# pwnagotchi process (see pwnagotchi/plugins/default/auto-update.py for the
# in-process updater that still handles bettercap/pwngrid). Runs from
# auto-update.timer so a fatal bug that crash-loops pwnagotchi.service can
# still be fixed by a later update, without needing the Python process to
# ever come up.
#
# Scope: this script updates *only* the pwnagotchi package, and only when the
# repo publishes a release tag newer than what's installed. When it does
# update, it also refreshes the device-side system files (scripts, systemd
# units) that ship alongside the package but live outside the venv, because a
# pip install alone would leave them at the old version.

REPO_DIR="/opt/pwnagotchi"
# Source archive of a published release, not the git repo. Updates must come
# from a release the maintainer actually cut, never from whatever happens to be
# at a branch tip or a tag that has since been moved.
ARCHIVE_BASE="https://github.com/jayofelony/pwnagotchi/archive/refs/tags"

if ! wget -q --spider https://github.com; then
  echo "no internet access, skipping update check"
  exit 0
fi

# Check the installed version against the latest published GitHub release -
# not the raw branch tip, which can already be bumped ahead of the last actual
# release for in-progress work - and only download anything when an update to
# that release is actually needed.
# `pwnagotchi --version` imports the whole package, so it returns nothing when
# the Python side is broken - which is exactly the case this updater exists to
# rescue. Fall back to reading __version__ out of the installed file, which
# needs no working interpreter beyond sed.
#
# Without that fallback an unimportable package leaves current_version empty,
# the "already up to date" guard below is skipped, and the script re-downloads,
# re-installs and reboots every hour forever even when the installed version is
# already the newest release. Reinstalling once is the right remedy; doing it
# hourly in a reboot loop is not.
current_version=$(pwnagotchi --version 2>/dev/null)
if [ -z "$current_version" ]; then
  installed_version_file="$(ls -1 /opt/.pwn/lib/python*/site-packages/pwnagotchi/_version.py 2>/dev/null | head -n1)"
  if [ -n "$installed_version_file" ]; then
    current_version="$(sed -n "s/^__version__ *= *['\"]\([^'\"]*\)['\"].*/\1/p" "$installed_version_file")"
    echo "pwnagotchi --version failed; using installed package version ($current_version)"
  fi
fi
latest_tag=$(wget -qO- "https://api.github.com/repos/jayofelony/pwnagotchi/releases/latest" | sed -n 's/.*"tag_name": *"\(v[^"]*\)".*/\1/p')

if [ -z "$latest_tag" ]; then
  echo "could not determine latest pwnagotchi release, skipping update check"
  exit 0
fi

remote_version="${latest_tag#v}"

# true if $1 is a newer-or-equal version than $2 (GNU sort -V version compare)
version_ge() {
  [ "$1" = "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n1)" ]
}

if [ -n "$current_version" ] && version_ge "$current_version" "$remote_version"; then
  if [ "$current_version" = "$remote_version" ]; then
    echo "pwnagotchi is already up to date ($current_version)"
  else
    echo "installed pwnagotchi ($current_version) is newer than the latest release ($remote_version), not downgrading"
  fi
  exit 0
fi

echo "updating pwnagotchi ($current_version -> $remote_version) ..."

# Fetch the release source zip. This deliberately does not use git: a clone or
# a "fetch + reset --hard <tag>" takes whatever that ref points at right now,
# which is not necessarily the code that was reviewed and published as the
# release, and a moved tag would be picked up silently. The zip under
# /archive/refs/tags/<tag> is the artifact belonging to that release.
workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

echo "downloading ${latest_tag} source archive ..."
if ! wget -q -O "$workdir/src.zip" "$ARCHIVE_BASE/${latest_tag}.zip"; then
  echo "failed to download ${latest_tag} source archive, skipping update"
  exit 0
fi

if ! unzip -q "$workdir/src.zip" -d "$workdir/src"; then
  echo "downloaded archive for ${latest_tag} is not a readable zip, skipping update"
  exit 0
fi

# GitHub names the top-level directory after the repo and tag, so resolve it
# rather than assuming a spelling.
extracted="$(find "$workdir/src" -mindepth 1 -maxdepth 1 -type d | head -n1)"
if [ -z "$extracted" ]; then
  echo "source archive for ${latest_tag} was empty, skipping update"
  exit 0
fi

# Check the payload before touching the installed system. Everything below
# either installs from this tree or copies system files out of it, and the
# script reboots at the end, so an archive that is truncated or is actually an
# error page must not get that far.
extracted_version="$(sed -n "s/^__version__ *= *['\"]\([^'\"]*\)['\"].*/\1/p" \
                     "$extracted/pwnagotchi/_version.py" 2>/dev/null)"
if [ -z "$extracted_version" ] || [ ! -f "$extracted/stage3/06-patches/files/pwnlib" ]; then
  echo "source archive for ${latest_tag} is incomplete, skipping update"
  exit 0
fi
if [ "$extracted_version" != "$remote_version" ]; then
  echo "archive for ${latest_tag} contains version $extracted_version, expected $remote_version - skipping update"
  exit 0
fi

rm -rf "$REPO_DIR"
mv "$extracted" "$REPO_DIR"
cd "$REPO_DIR" || exit 1

echo "installing updated pwnagotchi ..."
# Without the venv, pip3 would be the system pip and would install pwnagotchi
# into the wrong prefix while reporting success.
if [ ! -f /opt/.pwn/bin/activate ]; then
  echo "virtualenv /opt/.pwn is missing, refusing to install"
  exit 1
fi

source /opt/.pwn/bin/activate
pip_status=0
pip3 install "$REPO_DIR" --no-cache-dir || pip_status=$?
deactivate

# Stop here if the install failed. Everything past this point syncs system
# files and reboots, so continuing would replace scripts and units with the
# new release's versions while the package they belong to is not installed,
# and then reboot into that mismatch. Leaving the old working install alone
# and retrying on the next hourly run is the better failure mode.
if [ "$pip_status" -ne 0 ]; then
  echo "pip install of $remote_version failed (exit $pip_status), keeping the current installation"
  exit 1
fi

# Sync the same non-Python system files the in-process updater whitelists
# (see SYSTEM_FILES in pwnagotchi/plugins/default/auto-update.py) - a pip
# install only reaches the venv, so scripts/units living outside it need to
# be copied out of the unpacked release separately.
SYSTEM_FILES_DIR="$REPO_DIR/stage3/06-patches/files"
reload_units=0

sync_file() {
  src="$SYSTEM_FILES_DIR/$1"
  dest="$2"
  mode="$3"
  if [ ! -f "$src" ]; then
    echo "system file $1 missing from repo, skipping"
    return
  fi
  if ! cmp -s "$src" "$dest"; then
    tmp="$(mktemp "${dest}.XXXXXX")"
    cp -f "$src" "$tmp"
    chmod "$mode" "$tmp"
    mv -f "$tmp" "$dest"
    echo "synced $1 -> $dest"
    case "$dest" in
      *.service|*.timer) reload_units=1 ;;
    esac
  fi
}

sync_file "pwnlib" "/usr/bin/pwnlib" 755
sync_file "bettercap-launcher" "/usr/bin/bettercap-launcher" 755
sync_file "pwnagotchi-launcher" "/usr/bin/pwnagotchi-launcher" 755
sync_file "auto-update.sh" "/usr/bin/auto-update.sh" 755
sync_file "brcmfmac-watchdog.sh" "/usr/bin/brcmfmac-watchdog.sh" 755
sync_file "01-motd" "/etc/update-motd.d/01-motd" 755
sync_file "pwnagotchi.service" "/etc/systemd/system/pwnagotchi.service" 644
sync_file "bettercap.service" "/etc/systemd/system/bettercap.service" 644
sync_file "pwngrid-peer.service" "/etc/systemd/system/pwngrid-peer.service" 644
sync_file "auto-update.service" "/etc/systemd/system/auto-update.service" 644
sync_file "auto-update.timer" "/etc/systemd/system/auto-update.timer" 644
sync_file "brcmfmac-watchdog.service" "/etc/systemd/system/brcmfmac-watchdog.service" 644
sync_file "profile" "/etc/profile" 644

if [ "$reload_units" -eq 1 ]; then
  systemctl daemon-reload
fi

# Devices imaged before brcmfmac-watchdog.service existed will have just had
# the unit file synced in above for the first time, but a plain file on disk
# doesn't start on boot unless it's enabled - only fresh images get that for
# free, via stage3/06-patches/01-run-chroot.sh at build time. `enable` is
# idempotent, so this is safe to run unconditionally on every update rather
# than trying to detect "is this the first time" - it converges an
# already-enabled or even a previously-half-applied device to the same state.
systemctl enable brcmfmac-watchdog.service

# pip install already copied the package into the venv and sync_file copied
# out the system files it needs, so the unpacked source is just clutter now.
rm -rf "$REPO_DIR"

echo "pwnagotchi updated, rebooting ..."
sync
reboot
