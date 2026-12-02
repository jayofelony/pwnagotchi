import os
import re
import tempfile
import contextlib
import shutil
import subprocess
#import _thread
import threading
import logging

from time import sleep
from distutils.dir_util import copy_tree

mounts = list()


@contextlib.contextmanager
def ensure_write(filename, mode='w'):
    path = os.path.dirname(filename)
    fd, tmp = tempfile.mkstemp(dir=path)

    with os.fdopen(fd, mode) as f:
        yield f
        f.flush()
        os.fsync(f.fileno())

    os.replace(tmp, filename)


def size_of(path):
    """
    Calculate the sum of all the files in path
    """
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            total += os.path.getsize(os.path.join(root, f))
    return total


def is_mountpoint(path):
    """
    Checks if path is mountpoint
    """
    return subprocess.run(["mountpoint", "-q", path]).returncode == 0


def setup_mounts(config):
    """
    Sets up all the configured mountpoints
    """
    global mounts
    fs_cfg = config['fs']['memory']
    if not fs_cfg['enabled']:
        return

    for name, options in fs_cfg['mounts'].items():
        if not options['enabled']:
            continue
        try:
            logging.debug("[FS] Trying to setup mount %s (%s)", name, options['mount'])
            size, unit = re.match(r"(\d+)([a-zA-Z]+)", options['size']).groups()
            target = os.path.join('/run/pwnagotchi/disk/', os.path.basename(options['mount'].rstrip('/')))

            is_mounted = is_mountpoint(target)
            logging.debug("[FS] %s is %s mounted", options['mount'],
                          "already" if is_mounted else "not yet")

            m = MemoryFS(
                options['mount'],
                target,
                size=options['size'],
                zram=options['zram'],
                zram_disk_size=f"{int(size)*2}{unit}",
                rsync=options['rsync'],
                setup_zram=not is_mounted)

            if not is_mounted:
                if not m.mount():
                    logging.warning("[FS] Error while mounting %s", m.mountpoint)
                    continue

                if not m.sync(to_ram=True):
                    logging.warning("[FS] Error while syncing to %s", m.mountpoint)
                    m.umount()
                    continue

            interval = int(options['sync'])
            if interval:
                logging.debug("[FS] Starting thread to sync %s (interval: %d)",
                              options['mount'], interval)
                threading.Thread(target=m.daemonize, args=(interval,), name="File Sys", daemon=True).start()
            else:
                logging.debug("[FS] Not syncing %s, because interval is 0",
                              options['mount'])

            mounts.append(m)
        except Exception as e:
            logging.warning("[FS] Failed to setup mount %s (%s): %s", name, options.get('mount'), e)


class MemoryFS:
    @staticmethod
    def zram_install():
        if not os.path.exists("/sys/class/zram-control"):
            logging.debug("[FS] Installing zram")
            return subprocess.run(["modprobe", "zram"]).returncode == 0
        return True


    @staticmethod
    def zram_dev():
        logging.debug("[FS] Adding zram device")
        return open("/sys/class/zram-control/hot_add", "rt").read().strip("\n")


    def __init__(self, mount, disk, size="40M",
                 zram=True, zram_alg="lz4", zram_disk_size="100M",
                 zram_fs_type="ext4", rsync=True, setup_zram=True):
        self.mountpoint = mount
        self.disk = disk
        self.size = size
        self.zram = zram
        self.zram_alg = zram_alg
        self.zram_disk_size = zram_disk_size
        self.zram_fs_type = zram_fs_type
        self.zdev = None
        self.rsync = rsync
        self._setup(setup_zram=setup_zram)


    def _setup(self, setup_zram=True):
        if self.zram and setup_zram and MemoryFS.zram_install():
            # setup zram
            self.zdev = MemoryFS.zram_dev()
            with open(f"/sys/block/zram{self.zdev}/comp_algorithm", "wt") as f:
                f.write(self.zram_alg)
            with open(f"/sys/block/zram{self.zdev}/disksize", "wt") as f:
                f.write(self.zram_disk_size)
            with open(f"/sys/block/zram{self.zdev}/mem_limit", "wt") as f:
                f.write(self.size)
            logging.debug("[FS] Creating fs (type: %s)", self.zram_fs_type)
            subprocess.run(["mke2fs", "-t", self.zram_fs_type, f"/dev/zram{self.zdev}"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # ensure mountpoints exist
        if not os.path.exists(self.disk):
            logging.debug("[FS] Creating %s", self.disk)
            os.makedirs(self.disk)

        if not os.path.exists(self.mountpoint):
            logging.debug("[FS] Creating %s", self.mountpoint)
            os.makedirs(self.mountpoint)


    def daemonize(self, interval=60):
        logging.debug("[FS] Daemonized...")
        while True:
            try:
                self.sync()
            except Exception as e:
                logging.warning("[FS] Background sync failed for %s: %s", self.mountpoint, e)
            sleep(interval)


    def sync(self, to_ram=False):
        source, dest = (self.disk, self.mountpoint) if to_ram else (self.mountpoint, self.disk)
        needed, actually_free = size_of(source), shutil.disk_usage(dest)[2]
        if actually_free >= needed:
            logging.debug("[FS] Syncing %s -> %s", source, dest)
            if self.rsync:
                cmd = ["rsync", "-aXv", "--inplace", "--no-whole-file"]
                # Mirror deletions only when loading disk -> RAM; never wipe the persistent backup.
                if to_ram:
                    cmd.append("--delete-after")
                cmd.extend([f"{source}/", f"{dest}/"])
                res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if res.returncode != 0:
                    logging.warning("[FS] rsync failed (%s -> %s) with code %d", source, dest, res.returncode)
                    return False
            else:
                copy_tree(source, dest, preserve_symlinks=True)
            subprocess.run(["sync"])
            return True
        return False


    def mount(self):
        if subprocess.run(["mount", "--bind", self.mountpoint, self.disk]).returncode:
            return False

        if subprocess.run(["mount", "--make-private", self.disk]).returncode:
            return False

        if self.zram and self.zdev is not None:
            if subprocess.run(["mount", "-t", self.zram_fs_type,
                               "-o", "nosuid,noexec,nodev,user=pwnagotchi",
                               f"/dev/zram{self.zdev}", f"{self.mountpoint}/"]).returncode:
                return False
        else:
            if subprocess.run(["mount", "-t", "tmpfs",
                               "-o", f"nosuid,noexec,nodev,mode=0755,size={self.size}",
                               "pwnagotchi", f"{self.mountpoint}/"]).returncode:
                return False

        return True


    def umount(self):
        if subprocess.run(["umount", "-l", self.mountpoint]).returncode:
            return False

        if subprocess.run(["umount", "-l", self.disk]).returncode:
            return False
        return True
