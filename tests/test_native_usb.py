import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import uuid

from lapis.gpt import read_gpt
from tools import native_usb, kernel_update

GIB = 1024 ** 3


def disk(size):
    primary, secondary, parts, guid = native_usb.build_layout(size)
    data = bytearray(size)  # a sparse-ish in-memory disk is fine at test sizes
    data[:len(primary)] = primary
    data[-len(secondary):] = secondary
    return data, parts, guid


class LayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.size = 33 * GIB
        cls.fd = tempfile.TemporaryFile()
        cls.fd.truncate(cls.size)
        primary, secondary, cls.parts, cls.guid = native_usb.build_layout(cls.size)
        cls.fd.write(primary)
        cls.fd.seek(cls.size - len(secondary))
        cls.fd.write(secondary)

    def test_gpt_is_valid_and_matches_slot_a_layout(self):
        gpt = read_gpt(self.fd, self.size)
        parts = {p['name']: p for p in gpt.partitions()}
        self.assertEqual(list(parts), ['boot_a', 'init_boot_a', 'vendor_boot_a', 'vbmeta_a', 'misc', 'cachyos_root'])
        self.assertEqual(parts['boot_a']['size'], 64 * 1024**2)
        self.assertEqual(parts['init_boot_a']['size'], 8 * 1024**2)
        self.assertEqual(parts['vendor_boot_a']['size'], 32 * 1024**2)
        self.assertEqual(parts['vbmeta_a']['size'], 4 * 1024**2)
        self.assertEqual(parts['vbmeta_a']['type_guid'], native_usb.VBMETA_TYPE)
        self.assertEqual(parts['vbmeta_a']['attributes'] >> 48 & 15, 15)
        self.assertTrue(parts['vbmeta_a']['attributes'] >> 56 & 1)
        for name in ('boot_a', 'init_boot_a', 'vendor_boot_a', 'misc', 'cachyos_root'):
            self.assertEqual(parts[name]['attributes'], 0)
        self.assertEqual(gpt.guid, self.guid)

    def test_partitions_are_mib_aligned_and_root_takes_the_rest(self):
        gpt = read_gpt(self.fd, self.size)
        for p in gpt.partitions():
            self.assertEqual(p['start_lba'] * 512 % (1024**2), 0, p['name'])
        root = gpt.partitions()[-1]
        self.assertGreater(root['size'], 30 * GIB)
        self.assertLess((gpt.header[8] - root['end_lba']) * 512, 2 * 1024**2)

    def test_protective_mbr(self):
        self.fd.seek(0)
        mbr = self.fd.read(512)
        self.assertEqual(mbr[510:512], b'\x55\xaa')
        self.assertEqual(mbr[450], 0xee)

    def test_too_small_disk_is_refused(self):
        with self.assertRaises(RuntimeError):
            native_usb.build_layout(16 * GIB)
        with self.assertRaises(RuntimeError):
            native_usb.build_layout(33 * GIB + 1)

    def test_usb_cmdline_names_the_luks_uuid_not_a_device(self):
        with mock.patch.object(native_usb, 'board', return_value=('Ruby', {'mapper': 'cachyos-root'})):
            line = native_usb.usb_cmdline({'luks_uuid': 'abc'})
        self.assertIn('cryptdevice=UUID=abc:cachyos-root', line)
        self.assertIn('rootdelay=', line)
        self.assertNotIn('/dev/sd', line)
        self.assertNotIn('nvme', line)


class SafetyTests(unittest.TestCase):
    def test_partition_and_internal_names_are_refused(self):
        for name in ('/dev/nvme0n1', '/dev/sda1', '/dev/mmcblk0', '/dev/sd'):
            with mock.patch('os.geteuid', return_value=0), self.assertRaises(RuntimeError):
                native_usb.inspect(name)

    def test_requires_root(self):
        with mock.patch('os.geteuid', return_value=1000), self.assertRaises(RuntimeError):
            native_usb.inspect('/dev/sdb')

    def test_active_reads_the_plan_mode(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(native_usb, 'STATE', Path(d)):
            self.assertFalse(native_usb.active())
            (Path(d) / 'plan.json').write_text('{"mode": "usb"}')
            self.assertTrue(native_usb.active())
            (Path(d) / 'plan.json').write_text('{"device": "/dev/nvme0n1"}')
            self.assertFalse(native_usb.active())


class SizeLimitTests(unittest.TestCase):
    def test_marketing_32gb_stick_is_accepted(self):
        # Typical "32 GB" sticks hold 30.0 to 31.9 * 10^9 bytes.
        self.assertLessEqual(native_usb.MIN_BYTES, 30 * 1000 ** 3)
        native_usb.build_layout(30 * 1000 ** 3 // 512 * 512)

    def test_clearly_too_small_stick_is_refused(self):
        self.assertGreater(native_usb.MIN_BYTES, 16 * 1000 ** 3)


class KernelUpdateUsbTests(unittest.TestCase):
    def test_initramfs_check_needs_usb_drivers_for_usb(self):
        listing = 'framebuffer-coreboot.ko\nencrypt\nnvme\n'
        with mock.patch.object(kernel_update, 'output', return_value=listing):
            kernel_update.check_initramfs('x')  # internal install: fine
            with self.assertRaises(RuntimeError):
                kernel_update.check_initramfs('x', usb=True)
        with mock.patch.object(kernel_update, 'output', return_value='framebuffer-coreboot.ko\nencrypt\nusb-storage.ko\n'):
            kernel_update.check_initramfs('x', usb=True)
            with self.assertRaises(RuntimeError):
                kernel_update.check_initramfs('x')

    def test_initramfs_check_does_not_need_corebootdrm(self):
        # linux-cachyos 7.4 has no corebootdrm module (simpledrm is built in); xHCI is built in too.
        listing = 'usr/lib/modules/x/kernel/drivers/firmware/coreboot/framebuffer-coreboot.ko\nhooks/encrypt\nusb-storage.ko\n'
        with mock.patch.object(kernel_update, 'output', return_value=listing):
            kernel_update.check_initramfs('x', usb=True)

    def test_usb_disk_is_found_by_gpt_guid(self):
        primary, secondary, parts, guid = native_usb.build_layout(33 * GIB)
        with tempfile.TemporaryDirectory() as d:
            raw = Path(d) / 'sdb'
            with raw.open('wb') as f:
                f.truncate(1024 * 1024)
                f.write(b'')
            with raw.open('r+b') as f:
                f.seek(512); f.write(primary[512:1024])
            sysblock = Path(d) / 'sys'
            (sysblock / 'sdb').mkdir(parents=True)
            real_path = Path
            def fake_path(*a):
                if a and a[0] == '/sys/class/block':
                    return sysblock
                if a[:1] == ('/dev',):
                    return raw if a[1] == 'sdb' else real_path(*a)
                return real_path(*a)
            with mock.patch.object(kernel_update, 'Path', fake_path):
                found = kernel_update.locate_usb_disk({'disk_guid': guid})
            self.assertEqual(found, raw)
            with mock.patch.object(kernel_update, 'Path', fake_path), self.assertRaises(RuntimeError):
                kernel_update.locate_usb_disk({'disk_guid': str(uuid.uuid4())})


if __name__ == '__main__':
    unittest.main()


class PasswordPromptTests(unittest.TestCase):
    """packages() asks for the login password first and retries instead of aborting."""

    def run_packages(self, answers, min_len=12):
        import argparse
        import tools.configure_cachyos as cc
        args = argparse.Namespace(user='nrm', name='N R', timezone='Europe/Berlin', keymap='de',
                                  hostname='googlebook', shell='/usr/bin/fish', min_password_length=min_len)
        prompts = iter(answers)
        with mock.patch.object(cc, 'current'), mock.patch.object(cc, 'mounted'), \
                mock.patch.object(cc, 'board', return_value=('Ruby', '')), \
                mock.patch.object(cc.sys.stdin, 'isatty', return_value=True), \
                mock.patch.object(cc, 'subprocess_ok', return_value=False), \
                mock.patch.object(cc.getpass, 'getpass', side_effect=lambda *_: next(prompts)):
            cc.packages(args)

    def test_valid_password_goes_on_to_the_network_check(self):
        with self.assertRaisesRegex(RuntimeError, 'No network'):
            self.run_packages(['correct horse battery', 'correct horse battery'])

    def test_short_password_is_asked_again(self):
        with self.assertRaisesRegex(RuntimeError, 'No network'):
            self.run_packages(['short', 'correct horse battery', 'correct horse battery'])

    def test_three_bad_attempts_stop_before_anything_is_installed(self):
        with self.assertRaisesRegex(RuntimeError, 'No valid password'):
            self.run_packages(['a', 'b', 'c'])

    def test_minimum_length_is_configurable(self):
        with self.assertRaisesRegex(RuntimeError, 'No network'):
            self.run_packages(['pw8chars', 'pw8chars'], min_len=8)
