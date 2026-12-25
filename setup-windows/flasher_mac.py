"""Writing the microSD card on a Mac: the same image writer as Windows (flasher.write_image), with macOS's own
disk tools around it.

  - cards are found with `diskutil` and only external SD / USB disks of a sensible size are offered, never the
    Mac's own disk;
  - writing a raw disk needs permission, so the app asks for the card through macOS's own `authopen` (the normal
    password prompt), as Raspberry Pi Imager does. Being root is not enough: macOS refuses a root program that opens a
    card by itself ("Operation not permitted"). The app itself never runs as root;
  - afterwards the card is mounted again so the settings can be added, then ejected.
"""
import os
import plistlib
import re
import socket
import subprocess
import time

import flasher


def _plist(args, timeout=30):
    r = subprocess.run(['/usr/sbin/diskutil'] + args, capture_output=True, timeout=timeout)
    if r.returncode != 0:
        raise IOError((r.stderr or r.stdout).decode('utf-8', 'replace').strip()[:200] or 'diskutil failed')
    return plistlib.loads(r.stdout)


def disk_from_info(info):
    """diskutil info -> the same shape the Windows code uses, so flasher.choose_disks/describe work unchanged."""
    m = re.match(r'^disk(\d+)$', info.get('DeviceIdentifier', ''))
    proto = str(info.get('BusProtocol') or '')
    bus = 'SD' if 'Secure Digital' in proto or 'SD' == proto else 'USB' if 'USB' in proto else proto.upper()
    return {'Number': int(m.group(1)) if m else -1, 'Size': int(info.get('TotalSize') or info.get('Size') or 0), 'Bus': bus,
            'FriendlyName': (info.get('MediaName') or info.get('IORegistryEntryName') or 'Card').strip(),
            'IsBoot': bool(info.get('Internal')) or info.get('MountPoint') == '/',
            'IsSystem': bool(info.get('Internal')) or bool(info.get('APFSContainerReference') and info.get('Internal')),
            'IsOffline': not info.get('WritableMedia', True)}


def list_disks():
    out = []
    for ident in _plist(['list', '-plist', 'external', 'physical']).get('WholeDisks', []):
        try:
            d = disk_from_info(_plist(['info', '-plist', ident]))
            if d['Number'] >= 0:
                out.append(d)
        except Exception:
            pass
    return out


def same_disk(a, b):
    return a['Number'] == b['Number'] and a['Size'] == b['Size']


def authopen(path):
    """Open a disk for reading and writing through macOS's authopen: it shows the password prompt and hands back the open file."""
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        proc = subprocess.Popen(['/usr/libexec/authopen', '-stdoutpipe', '-o', str(os.O_RDWR), path],
                                stdin=subprocess.DEVNULL, stdout=theirs, stderr=subprocess.PIPE)
        theirs.close()                                   # so that waiting ends if authopen gives up
        fds = socket.recv_fds(ours, 64, 1)[1]
        err = proc.communicate()[1].decode('utf-8', 'replace').strip()
    finally:
        ours.close()
        theirs.close()
    if fds:
        return fds[0]
    if not err or 'cancel' in err.lower() or 'authoriz' in err.lower():
        raise IOError('macOS did not allow it (the password was not given?), so the card was not touched')
    raise IOError('macOS would not open the card, so it was not touched: %s' % err[:200])


class RawTarget:
    """/dev/rdiskN, opened through authopen: unbuffered, and every write is a whole number of sectors."""
    def __init__(self, number):
        self.fd = authopen('/dev/rdisk%d' % int(number))

    def write_at(self, offset, data):
        view = memoryview(data)
        while view:
            n = os.pwrite(self.fd, view, offset)
            view, offset = view[n:], offset + n

    def read_at(self, offset, n):
        return os.pread(self.fd, n, offset)

    def flush(self):
        try:
            os.fsync(self.fd)
        except OSError:                                  # a raw disk has no cache of ours to flush; the read-back check follows
            pass

    def close(self):
        os.close(self.fd)


def write(disk, img, progress, cancel):
    """Ask macOS for the card, then write and check it. progress(stage, done, total) as on Windows."""
    number = int(disk['Number'])
    if not any(same_disk(disk, d) for d in list_disks()):
        raise IOError('that card is not there any more: press Refresh and choose it again')
    subprocess.run(['/usr/sbin/diskutil', 'unmountDisk', 'force', '/dev/disk%d' % number], capture_output=True, timeout=60)
    target = RawTarget(number)
    last = {'t': 0}

    def paced(stage, done, total):
        if time.time() - last['t'] > 0.4 or done >= total:
            last['t'] = time.time()
            progress(stage, done, total)
    try:
        flasher.write_image(flasher.http_opener(img['url']), target, int(img['extract_size']), img['extract_sha256'], paced, cancel)
    finally:
        target.close()


def boot_volume(number, wait=60):
    """Mount the freshly written card and find its boot partition (the one with config.txt)."""
    subprocess.run(['/usr/sbin/diskutil', 'mountDisk', '/dev/disk%d' % number], capture_output=True, timeout=60)
    end = time.time() + wait
    while time.time() < end:
        try:
            for part in _plist(['list', '-plist', '/dev/disk%d' % number]).get('AllDisksAndPartitions', [{}])[0].get('Partitions', []):
                mp = part.get('MountPoint')
                if mp and os.path.exists(os.path.join(mp, 'config.txt')):
                    return mp
        except Exception:
            pass
        time.sleep(2)
    raise IOError('the card\'s boot partition did not appear: take the card out, put it back, and use "I already wrote the card"')


def eject(path_or_number):
    target = '/dev/disk%d' % path_or_number if isinstance(path_or_number, int) else path_or_number
    return subprocess.run(['/usr/sbin/diskutil', 'eject', target], capture_output=True, timeout=60).returncode == 0


def boot_drives():
    """Mounted volumes that look like a Raspberry Pi OS boot partition (for "I already wrote the card")."""
    out = []
    for name in sorted(os.listdir('/Volumes')):
        root = os.path.join('/Volumes', name)
        if os.path.exists(os.path.join(root, 'config.txt')) and os.path.exists(os.path.join(root, 'cmdline.txt')):
            out.append((root, name))
    return out


def this_mac_wifi():
    for cmd in (['/usr/sbin/networksetup', '-getairportnetwork', 'en0'], ['/usr/sbin/ipconfig', 'getsummary', 'en0']):
        try:
            txt = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
        except Exception:
            continue
        m = re.search(r'Current Wi-Fi Network:\s*(.+)$', txt, re.M) or re.search(r'^\s*SSID\s*:\s*(.+)$', txt, re.M)
        if m and m.group(1).strip() not in ('<redacted>', ''):
            return m.group(1).strip()
    return ''


def saved_wifi_password(ssid):
    """From the Mac's keychain: macOS asks the user to allow it (their own choice, behind a button)."""
    if not ssid:
        return ''
    try:
        r = subprocess.run(['/usr/bin/security', 'find-generic-password', '-D', 'AirPort network password', '-a', ssid, '-w'],
                           capture_output=True, text=True, timeout=60)
        return r.stdout.strip() if r.returncode == 0 else ''
    except Exception:
        return ''
