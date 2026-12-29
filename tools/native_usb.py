#!/usr/bin/env python3
"""Install CachyOS to an EXTERNAL USB disk instead of the internal drive (experimental).

Stages, all run as root from the live USB. Every stage is a dry run unless --apply is given:

  plan     choose the target USB disk and record its identity (no writes)
  format   partition it, create LUKS2 + Btrfs and mount it on /mnt (ERASES the USB disk)
  ...      then run tools/configure_cachyos.py packages / configure as usual; it detects this plan
  build    sign a boot set whose kernel command line opens the USB root
  validate boot-test the candidate with the ChromiumOS Android loader (no disk writes)
  commit   write the four signed Android partitions to the USB, with read-back

Safety: this tool refuses every internal or non-USB disk, the disk the live system was started
from, any disk with a mounted partition, and anything outside a size window. It never opens the
internal drive for writing. Read docs/usb-install.md before using it.
"""
import argparse
import getpass
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lapis.common import ROOT, board, output, read_json, require, run, save_json, sha256
from lapis.gpt import ENTRY, read_gpt, tables
from lapis.boot import build_set
from tools.native import NAMES, STATE, TARGET, digest, typed, write_all

MIB = 1024 ** 2
# A "32 GB" stick is about 30 to 32 * 1000**3 bytes; accept anything marketed as 32 GB.
MIN_BYTES = 28 * 1000 ** 3
VBMETA_TYPE = '88434509-d9d1-487d-b82c-15ef964cbd4b'
LINUX_TYPE = '0fc63daf-8483-4772-8e79-3d69d8477de4'
# Same type GUIDs, sizes and slot attributes as the factory layout and the project's live image.
LAYOUT = [('boot_a', 64 * MIB, LINUX_TYPE), ('init_boot_a', 8 * MIB, LINUX_TYPE),
          ('vendor_boot_a', 32 * MIB, LINUX_TYPE), ('vbmeta_a', 4 * MIB, VBMETA_TYPE), ('misc', 1 * MIB, LINUX_TYPE)]
ROOT_NAME = 'cachyos_root'
SLOT_A_ATTRS = (15 << 48) | (1 << 56)  # priority 15, successful
BACKUP = STATE / 'usb-backup'


def active():
    """True when the recorded plan targets a USB disk (used by configure_cachyos.py)."""
    plan = STATE / 'plan.json'
    return plan.is_file() and read_json(plan).get('mode') == 'usb'


# ---------------------------------------------------------------- pure layout code (unit-tested)

def build_layout(disk_bytes, disk_guid=None, *, guids=None):
    """Return (primary, secondary, partitions) for a fresh 128-entry GPT on a 512-byte-sector disk."""
    require(disk_bytes % 512 == 0 and disk_bytes >= MIN_BYTES, 'USB disk too small or not sector aligned')
    sectors = disk_bytes // 512
    disk_guid = disk_guid or uuid.uuid4()
    entries = bytearray(128 * 128)
    parts, cursor = [], MIB
    last_usable = sectors - 34
    plan = [(n, s, t) for n, s, t in LAYOUT] + [(ROOT_NAME, None, LINUX_TYPE)]
    for index, (name, size, typ) in enumerate(plan):
        start = cursor // 512
        if size is None:
            end = ((last_usable + 1) * 512 // MIB * MIB) // 512 - 1  # whole MiB, leaving the tail free
        else:
            end = (cursor + size) // 512 - 1
        require(end > start and end <= last_usable, 'Layout does not fit')
        guid = (guids[index] if guids else uuid.uuid4())
        attrs = SLOT_A_ATTRS if name == 'vbmeta_a' else 0
        entries[index * 128:(index + 1) * 128] = ENTRY.pack(uuid.UUID(typ).bytes_le, guid.bytes_le, start, end, attrs,
                                                            name.encode('utf-16-le'))
        parts.append(dict(index=index + 1, name=name, type_guid=typ, partuuid=str(guid), start_lba=start, end_lba=end,
                          size=(end - start + 1) * 512, attributes=attrs))
        cursor = (end + 1) * 512
    header = [b'EFI PART', 0x10000, 92, 0, 0, 1, sectors - 1, 34, last_usable, disk_guid.bytes_le, 2, 128, 128, 0]
    mbr = bytearray(512)
    mbr[446:462] = bytes([0, 0, 2, 0, 0xee, 0xff, 0xff, 0xff]) + (1).to_bytes(4, 'little') + min(sectors - 1, 0xffffffff).to_bytes(4, 'little')
    mbr[510:512] = b'\x55\xaa'
    primary, secondary = tables(header, entries, bytes(mbr))
    return primary, secondary, parts, str(disk_guid)


# ---------------------------------------------------------------- device safety

def lsblk(device, columns):
    import json
    info = json.loads(output(['lsblk', '--json', '--bytes', '--nodeps', '-o', columns, device]))['blockdevices']
    require(len(info) == 1, 'Ambiguous disk')
    return info[0]


def booted_from():
    """Whole disks the running live system (and this tool's own files) came from."""
    sources = set()
    for mount in ('/run/archiso/bootmnt', '/', str(ROOT)):
        found = subprocess.run(['findmnt', '-no', 'SOURCE', '--target', mount], capture_output=True, text=True).stdout.strip()
        src = found.split('[')[0]
        if src.startswith('/dev/'):
            parents = subprocess.run(['lsblk', '-s', '-n', '-r', '-o', 'PATH,TYPE', src], capture_output=True, text=True).stdout
            sources |= {line.split()[0] for line in parents.splitlines() if line.endswith(' disk')}
    return sources


def inspect(device):
    device = Path(device)
    require(os.geteuid() == 0 and sys.platform == 'linux', 'Run as root on the live Googlebook')
    require(re.fullmatch(r'/dev/sd[a-z]+', str(device)), 'Use a whole USB disk such as /dev/sdb, never a partition')
    require(stat.S_ISBLK(device.stat().st_mode), 'Not a block device')
    d = lsblk(str(device), 'PATH,TYPE,TRAN,RO,SIZE,LOG-SEC,MODEL,SERIAL,WWN')
    require(d['type'] == 'disk' and d['tran'] == 'usb' and not d['ro'], 'Require a writable whole USB disk')
    require(d['log-sec'] == 512, 'Only 512-byte logical sectors are supported')
    require(d['size'] >= MIN_BYTES, 'USB disk must be at least 32 GB (marketing size; 28 * 10^9 bytes)')
    require(d['size'] <= 8 * 1024 ** 4, 'Unexpectedly large disk; refusing')
    require(str(device) not in booted_from(), 'This is the disk the live system runs from (or holds this toolkit)')
    mounts = subprocess.run(['lsblk', '-n', '-r', '-o', 'MOUNTPOINTS', str(device)], capture_output=True, text=True, check=True).stdout
    require(not any(line.strip() for line in mounts.splitlines()), 'A partition of this disk is mounted')
    for part in Path('/sys/class/block').glob(device.name + '*'):
        require(not list((part / 'holders').glob('*')), 'A partition has active holders (LUKS or device-mapper)')
    # Hard guarantee: no internal disk is ever acceptable, whatever it reports.
    node = Path('/sys/class/block') / device.name
    require('/usb' in str(node.resolve()), 'The disk is not on a USB bus')
    return dict(device=str(device), bytes=d['size'], model=(d.get('model') or '').strip(),
                serial=(d.get('serial') or '').strip(), wwn=(d.get('wwn') or '').strip())


# ---------------------------------------------------------------- stages

def plan(args):
    require(not STATE.exists(), 'Existing install state: do not restart or reformat blindly')
    require(board()[0] == 'Ruby', 'CachyOS has only been surveyed on Ruby')
    require(subprocess.run(['findmnt', '-no', 'FSTYPE', '/'], capture_output=True, text=True).stdout.strip() == 'overlay', 'Boot the live USB first')
    info = inspect(args.device)
    STATE.mkdir(mode=0o700)
    record = dict(mode='usb', device=info['device'], disk_bytes=info['bytes'], model=info['model'], serial=info['serial'],
                  wwn=info['wwn'], luks_uuid=str(uuid.uuid4()), disk_guid=str(uuid.uuid4()))
    save_json(STATE / 'plan.json', record)
    print(f"Target: {info['device']}  {info['bytes'] / 1e9:.1f} GB  {info['model']}")
    print('Private plan saved. No disk changes. The whole disk will be erased by the format stage.')
    print('Unplug other USB drives you do not need, then run: native_usb.py format --apply')


def current():
    """Return (plan, device, gpt-or-None) for the planned USB disk after re-checking its identity."""
    p = read_json(STATE / 'plan.json')
    require(p.get('mode') == 'usb', 'The recorded plan is not a USB plan')
    device = Path(p['device'])
    info = inspect_identity(device, p)
    gpt = None
    if (STATE / 'format.json').is_file():
        with device.open('rb') as f:
            gpt = read_gpt(f, info['bytes'])
        require(gpt.guid == p['disk_guid'], 'USB disk GPT changed since format')
    return p, device, gpt


def inspect_identity(device, p):
    if (STATE / 'format.json').is_file():
        # Mounted by design after format: check identity without the "nothing mounted" rules.
        d = lsblk(str(device), 'PATH,TYPE,TRAN,RO,SIZE,LOG-SEC,MODEL,SERIAL,WWN')
        require(d['type'] == 'disk' and d['tran'] == 'usb' and d['log-sec'] == 512, 'Planned disk changed')
        info = dict(bytes=d['size'], model=(d.get('model') or '').strip(), serial=(d.get('serial') or '').strip(), wwn=(d.get('wwn') or '').strip())
        require(str(device) not in booted_from(), 'Refuse the disk the live system runs from')
    else:
        info = inspect(device)
    require((info['bytes'], info['model'], info['serial'], info['wwn']) == (p['disk_bytes'], p['model'], p['serial'], p['wwn']),
            'USB disk identity differs from the plan; re-run plan')
    return info


def wait_for(path, seconds=15):
    for _ in range(seconds * 10):
        if path.exists():
            return path.resolve()
        time.sleep(0.1)
    raise RuntimeError('Timed out waiting for ' + str(path))


def part_node(partuuid):
    return wait_for(Path('/dev/disk/by-partuuid') / partuuid)


def format_usb(args):
    p = read_json(STATE / 'plan.json')
    require(p.get('mode') == 'usb', 'Not a USB plan')
    device = Path(p['device'])
    require(not (STATE / 'format-started').exists(), 'Format already attempted; inspect before retrying')
    inspect_identity(device, p)
    mapper_name = board()[1]['mapper']
    require(not Path('/dev/mapper/' + mapper_name).exists(), 'Root mapper already exists (is the internal system open?)')
    require(subprocess.run(['mountpoint', '-q', TARGET]).returncode != 0, '/mnt already mounted')
    primary, secondary, parts, _ = build_layout(p['disk_bytes'], uuid.UUID(p['disk_guid']))
    print(f"Will ERASE the whole disk {device} ({p['model']}, {p['disk_bytes'] / 1e9:.1f} GB) and create:")
    for part in parts:
        print(f"  {part['index']}. {part['name']:<14} {part['size'] / MIB:>10.0f} MiB")
    print('The internal drive is not touched.')
    if not args.apply:
        print('Dry run; no writes.')
        return
    typed(f'ERASE {device}')
    password = getpass.getpass('New disk password for the USB (never sent or saved): ')
    require(len(password) >= 12 and '\n' not in password and '\0' not in password, 'Use at least 12 characters')
    require(password == getpass.getpass('Repeat disk password: '), 'Passwords differ')
    (STATE / 'format-started').touch(mode=0o600)
    run(['wipefs', '-a', device])
    with device.open('r+b', buffering=0) as f:
        f.write(primary)
        f.seek(p['disk_bytes'] - len(secondary))
        f.write(secondary)
        os.fsync(f.fileno())
        checked = read_gpt(f, p['disk_bytes'])
    require(checked.guid == p['disk_guid'] and [x['name'] for x in checked.partitions()] == [x['name'] for x in parts], 'GPT read-back failed')
    run(['blockdev', '--rereadpt', device])
    run(['udevadm', 'settle'])
    nodes = {x['name']: part_node(x['partuuid']) for x in parts}
    for name, node in nodes.items():
        require(str(node).startswith(str(device)), f'{name} is not on the planned disk')
        # Clear stale signatures left by whatever was on the disk before.
        with node.open('r+b', buffering=0) as f:
            f.write(bytes(4 * MIB) if name == ROOT_NAME else bytes(min(4 * MIB, next(x['size'] for x in parts if x['name'] == name))))
            os.fsync(f.fileno())
    root = nodes[ROOT_NAME]
    secret = password.encode()
    run(['cryptsetup', 'luksFormat', '--type', 'luks2', '--batch-mode', '--uuid', p['luks_uuid'],
         '--label', 'CACHYOS', '--cipher', 'aes-xts-plain64', '--key-size', '512', '--pbkdf', 'argon2id',
         '--pbkdf-memory', '1048576', '--iter-time', '2000', '--key-file', '-', root], input=secret)
    run(['cryptsetup', 'open', '--key-file', '-', root, mapper_name], input=secret)
    del secret, password
    BACKUP.mkdir(mode=0o700, exist_ok=True)
    run(['cryptsetup', 'luksHeaderBackup', root, '--header-backup-file', BACKUP / 'luks-header.bin'])
    (BACKUP / 'luks-header.bin').chmod(0o600)
    mapper = '/dev/mapper/' + mapper_name
    run(['mkfs.btrfs', '-f', '-L', 'CachyOS', mapper])
    TARGET.mkdir(exist_ok=True)
    run(['mount', mapper, TARGET])
    for name in ('@', '@home', '@log', '@pkg'):
        run(['btrfs', 'subvolume', 'create', TARGET / name])
    run(['umount', TARGET])
    run(['mount', '-o', 'noatime,compress=zstd:3,subvol=@', mapper, TARGET])
    for subvol, relative in [('@home', 'home'), ('@log', 'var/log'), ('@pkg', 'var/cache/pacman/pkg')]:
        folder = TARGET / relative
        folder.mkdir(parents=True, exist_ok=True)
        run(['mount', '-o', 'noatime,compress=zstd:3,subvol=' + subvol, mapper, folder])
    p['partitions'] = parts
    save_json(STATE / 'plan.json', p)
    save_json(STATE / 'format.json', dict(btrfs_uuid=output(['blkid', '-s', 'UUID', '-o', 'value', mapper])))
    os.sync()
    print('USB formatted and mounted on /mnt. Copy', BACKUP / 'luks-header.bin', 'to an offline drive before you reboot.')
    print('Next: python3 tools/configure_cachyos.py packages ... and configure (it uses this USB plan).')


def mounted():
    require((STATE / 'format.json').is_file(), 'Complete the format stage first')
    require(output(['findmnt', '-no', 'FSTYPE', '--mountpoint', TARGET]) == 'btrfs', 'Target not mounted')
    p = read_json(STATE / 'plan.json')
    mapper = '/dev/mapper/' + board()[1]['mapper']
    require(output(['findmnt', '-no', 'SOURCE', '--mountpoint', TARGET]).startswith(mapper + '['), 'Wrong mounted target')
    root = next(x for x in p['partitions'] if x['name'] == ROOT_NAME)
    node = Path('/dev/disk/by-partuuid') / root['partuuid']
    require(output(['cryptsetup', 'luksUUID', node.resolve()]) == p['luks_uuid'], 'LUKS identity changed')
    require(str(node.resolve()).startswith(p['device']), 'Root partition is not on the planned USB disk')


def checked_backup(device):
    """configure_cachyos.py expects a directory with luks-header.bin; here it lives in RAM state."""
    require((BACKUP / 'luks-header.bin').is_file(), 'LUKS header backup missing; run format first')
    return BACKUP


def usb_cmdline(p):
    mapper = board()[1]['mapper']
    return (f"cryptdevice=UUID={p['luks_uuid']}:{mapper} root=/dev/mapper/{mapper} rootfstype=btrfs rootflags=subvol=@ rw "
            'rootdelay=15 zswap.enabled=0 modprobe.blacklist=xe initramfs_async=0 console=tty0 loglevel=3 log_buf_len=4M '
            'printk.time=1 panic=30 fbcon=nodefer plymouth.enable=0 rd.plymouth=0 xe.gsc_firmware_path=')


def build(args):
    p, device, gpt = current()
    mounted()
    require((STATE / 'configured.json').is_file(), 'Configure the target first (tools/configure_cachyos.py configure)')
    configured = read_json(STATE / 'configured.json')
    kernel = TARGET / configured['kernel'].lstrip('/')
    initramfs = TARGET / configured['initramfs'].lstrip('/')
    require(initramfs.stat().st_size < 29 * 1024 ** 2, 'Initramfs too large')
    cmdline = usb_cmdline(p)
    sizes = {x['name']: x['size'] for x in gpt.partitions()}
    require(all(n in sizes for n in NAMES), 'Boot partitions missing on the USB disk')
    candidate = STATE / 'candidate'
    require(not candidate.exists(), 'Candidate already built; remove only /run/lapis-install/candidate to rebuild')
    build_set(kernel, initramfs, cmdline, candidate, ROOT / 'vendor', sizes={n: sizes[n] for n in NAMES}, installed=True,
              kernel_sha256=configured['kernel_sha256'])
    (TARGET / 'etc/kernel').mkdir(exist_ok=True)
    (TARGET / 'etc/kernel/cmdline').write_text(cmdline + '\n')
    (TARGET / 'etc/asus-boot').mkdir(parents=True, exist_ok=True)
    shutil.copy2(candidate / 'avb-private.pem', TARGET / 'etc/asus-boot/avb-private.pem')
    print('Candidate built; no writes to the USB boot partitions. Next: validate.')


def regions(p, gpt):
    manifest = read_json(STATE / 'candidate/manifest.json')
    require([x['name'] for x in manifest['images']] == list(NAMES), 'Unexpected boot set')
    parts = {x['name']: x for x in gpt.partitions()}
    result = []
    for rec in manifest['images']:
        src = STATE / 'candidate' / (rec['name'] + '.img')
        part = parts[rec['name']]
        require(src.stat().st_size == part['size'] == rec['size'] and sha256(src) == rec['sha256'], 'Candidate changed')
        result.append((part['start_lba'] * 512, src.read_bytes(), rec['name']))
    return result


def validate(args):
    p, device, gpt = current()
    todo = regions(p, gpt)
    image = STATE / 'loader-test.sparse.img'
    require(not image.exists(), 'Existing loader fixture; remove only this file before retrying')
    with image.open('xb') as f:
        f.truncate(gpt.disk_bytes)
        f.write(gpt.primary)
        f.seek(gpt.disk_bytes - len(gpt.secondary))
        f.write(gpt.secondary)
        for offset, data, _ in todo:
            f.seek(offset)
            f.write(data)
    loader = args.loader.resolve()
    require(loader.is_file(), 'Build the loader harness first (tools/build_loader.py)')
    result = subprocess.run([str(loader), '-b', '1', str(image)], cwd=STATE, capture_output=True, text=True)
    (STATE / 'loader-validation.log').write_text(result.stdout + result.stderr)
    image.unlink()
    require(result.returncode == 0 and 'vb2api_load_kernel() returned 0' in result.stdout, 'Loader failed; inspect private log')
    save_json(STATE / 'validated.json', dict(manifest_sha256=sha256(STATE / 'candidate/manifest.json'),
                                           regions=[dict(offset=o, sha256=digest(d)) for o, d, _ in todo]))
    print('ChromiumOS Android loader accepted the candidate. This is not a physical boot test.')


def commit(args):
    p, device, gpt = current()
    mounted()
    require(not (STATE / 'commit-started').exists(), 'Commit already attempted; inspect before retrying')
    proof = read_json(STATE / 'validated.json')
    require(proof['manifest_sha256'] == sha256(STATE / 'candidate/manifest.json'), 'Candidate changed after validation')
    todo = regions(p, gpt)
    require(proof['regions'] == [dict(offset=o, sha256=digest(d)) for o, d, _ in todo], 'Validated regions differ')
    print(f'Will write the four signed boot partitions to {device} ({p["model"]}). The internal drive is not touched.')
    if not args.apply:
        print('Dry run passed; no writes')
        return
    typed(f'WRITE BOOT TO {device}')
    (STATE / 'commit-started').touch(mode=0o600)
    fd = os.open(device, os.O_RDWR | os.O_SYNC)
    try:
        for offset, data, name in todo:
            write_all(fd, offset, data)
            require(os.pread(fd, len(data), offset) == data, 'Read-back failed: ' + name)
    finally:
        os.close(fd)
    save_json(STATE / 'committed.json', dict(status='All boot regions passed read-back', disk_guid=p['disk_guid']))
    saved = TARGET / 'var/lib/asus-boot/installation'
    shutil.copytree(STATE, saved, ignore=shutil.ignore_patterns('*.sparse.img'), dirs_exist_ok=False)
    os.sync()
    print('USB boot set committed. Shut down, UNPLUG THE LIVE USB, keep only this USB, power on and choose')
    print('"Boot from external drive". Back up', BACKUP / 'luks-header.bin', 'before you forget.')


def main():
    os.umask(0o022)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subs = parser.add_subparsers(dest='command', required=True)
    q = subs.add_parser('plan'); q.add_argument('--device', required=True, type=Path); q.set_defaults(fn=plan)
    q = subs.add_parser('format'); q.add_argument('--apply', action='store_true'); q.set_defaults(fn=format_usb)
    q = subs.add_parser('build'); q.set_defaults(fn=build)
    q = subs.add_parser('validate'); q.add_argument('--loader', type=Path, default=ROOT / 'build/load_android_test'); q.set_defaults(fn=validate)
    q = subs.add_parser('commit'); q.add_argument('--apply', action='store_true'); q.set_defaults(fn=commit)
    args = parser.parse_args()
    args.fn(args)


if __name__ == '__main__':
    main()
