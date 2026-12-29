# Install CachyOS on an external USB drive (experimental)

Run CachyOS on the Lenovo Googlebook 15 (Ruby) from a **second USB drive**, with an encrypted root and **without ever writing to the internal drive**. This is an alternative to the internal install in [cachyos-ruby.md](cachyos-ruby.md); it reuses the same signed-Android-partition boot path.

> [!WARNING]
> Experimental. Completed end to end once, on one laptop and one USB stick (see [Validation record](#validation-record)). The target USB drive is erased completely. The bootloader must already be unlocked, and unlocking erases the laptop. Read the whole page before you start.

## Contents

1. [What it does](#what-it-does)
2. [Requirements](#requirements)
3. [Procedure](#procedure)
4. [First boot](#first-boot)
5. [Choose a desktop](#choose-a-desktop): [GNOME](#option-a-gnome) or [niri + Noctalia](#option-b-niri--noctalia)
6. [Audio, sensors, kernel updates](#audio-sensors-and-kernel-updates)
7. [Troubleshooting](#troubleshooting)
8. [Security notes](#security-notes)
9. [Validation record](#validation-record)

## What it does

`tools/native_usb.py` is a separate path from the internal installer (`tools/native.py`). It never opens the internal drive for writing. It accepts only:

- a whole disk (`/dev/sdX`, not a partition), on the USB bus, with 512-byte sectors,
- sold as **32 GB or larger** (at least 28 × 10⁹ bytes),
- that is not the disk the live system runs from and has nothing mounted.

| | |
| --- | --- |
| Partitions | `boot_a` 64 MiB, `init_boot_a` 8 MiB, `vendor_boot_a` 32 MiB, `vbmeta_a` 4 MiB (signed, slot A, priority 15), `misc` 1 MiB, `cachyos_root` (rest) |
| Root | LUKS2 (argon2id) + Btrfs (`@`, `@home`, `@log`, `@pkg`), disk passphrase typed at boot, root account locked, `sudo` with your login password |
| Boot images | Signed with a fresh AVB key stored in the encrypted root (`/etc/asus-boot/avb-private.pem`) |
| Kernel command line | Opens the root by LUKS UUID (not by `/dev/sdX`), `rootdelay=15` for slow USB enumeration |
| Initramfs | `assets/installed/mkinitcpio-usb.conf`: adds `usb_storage`, `uas`, `sd_mod` (the xHCI driver is built into linux-cachyos). `corebootdrm` is dropped automatically when the kernel has no such module |
| Kernel updates | `kernel_update.py` finds the USB again by its GPT disk GUID, so `/dev/sdX` may change between boots |

## Requirements

- The [live USB](live-usb.md), built with `--console-only` from a checkout that contains this page, booted on the Googlebook. AC power. Wi-Fi connected with `iwctl`.
- A **second** USB drive (a USB SSD or NVMe enclosure is much faster than a cheap stick), sold as 32 GB or larger. **It is erased.**
- The [Googlebook recovery USB](recovery.md) and a backup of anything you care about. Unlocking the bootloader already erased the laptop once.
- Only the live USB and the target USB plugged in during the install.
- The internal drive must still hold the factory system if you want the audio and sensor installers later: they *read* Lenovo's firmware from its `super` partition (never write).

## Procedure

Run everything as root in the live session, in the toolkit directory:

```sh
cd /opt/asus-googlebook-omarchy
lsblk -d -o PATH,SIZE,MODEL,TRAN        # identify the TARGET stick, not the live USB
```

**1. Plan.** Read-only checks. It refuses anything that is not a suitable USB disk.

```sh
python3 tools/native_usb.py plan --device /dev/sdX
```

**2. Format.** A dry run first, then apply. `--apply` asks you to type `ERASE /dev/sdX` and to choose the **disk passphrase** you will type at every boot.

```sh
python3 tools/native_usb.py format
python3 tools/native_usb.py format --apply
findmnt /mnt                            # expect /dev/mapper/cachyos-root[/@], btrfs
```

**3. Install the packages.** Asks for the login/sudo password *first* (at least 12 characters, three attempts; `--min-password-length N` changes the minimum), then installs CachyOS over the network. This is not the disk passphrase.

```sh
python3 tools/configure_cachyos.py packages --user YOU --name 'Your Name' \
    --timezone Europe/Berlin --keymap de
```

**4. Configure.** Detects the USB plan automatically.

```sh
python3 tools/configure_cachyos.py configure
```

**5. Build, validate and write the boot images.**

```sh
mkdir -p /mnt/opt/lapis-kit && cp -a . /mnt/opt/lapis-kit/
arch-chroot /mnt python3 /opt/lapis-kit/tools/build_loader.py
python3 tools/native_usb.py build
python3 tools/native_usb.py validate --loader /mnt/opt/lapis-kit/build/load_android_test
python3 tools/native_usb.py commit            # dry run
python3 tools/native_usb.py commit --apply    # asks you to type WRITE BOOT TO /dev/sdX
```

`validate` runs Google's own Android loader on the candidate boot set. Do not continue if it fails. `commit --apply` writes the four boot partitions and reads each one back.

**6. Back up the LUKS header (recommended for a drive you will keep) and shut down cleanly.**

```sh
cp /run/lapis-install/usb-backup/luks-header.bin /path/to/another/drive/
sync; umount -R /mnt; cryptsetup close cachyos-root; poweroff
```

`/run` is RAM: the header copy there disappears at power-off.

## First boot

Unplug the live USB. With only the new drive connected, power on, choose **Boot from external drive** on the developer startup screen, type the disk passphrase, and log in at the text console.

```sh
findmnt /                      # btrfs on /dev/mapper/cachyos-root
uname -r                       # the linux-cachyos release
systemctl --failed             # should list nothing
nmtui                          # connect Wi-Fi
sudo pacman -Syu               # a kernel update is only staged, never written automatically
```

The installed system boots to a **text console**. A graphical desktop is the next step, and it is your choice.

## Choose a desktop

Both options were installed and used on the same drive. GNOME is the conventional one; niri + Noctalia is the desktop the rest of this project documents. You can have both installed and pick one at the login screen, or remove the one you do not want.

| | GNOME | niri + Noctalia |
| --- | --- | --- |
| Style | Familiar, mouse-driven, Activities overview | Scrolling tiling compositor, keyboard-driven |
| Login | `gdm` graphical login | Started from the text console (see below) |
| Effort | One command, then enable `gdm` | More manual: installs, config file edits |
| Size | About 1.5 to 2 GB (lean set below) | Much smaller |

> [!NOTE]
> The installer's `ruby-gpu.service` is ordered before `display-manager.service`, so GDM starts only after the Intel Xe driver is loaded. Xe is blacklisted early on purpose so the LUKS prompt stays on the firmware framebuffer.

### Option A: GNOME

```sh
sudo pacman -S gnome-shell gdm gnome-session gnome-control-center gnome-console \
    nautilus gnome-text-editor gnome-keyring gnome-backgrounds xdg-desktop-portal-gnome
sudo systemctl enable gdm.service
sudo systemctl set-default graphical.target       # the installer defaults to the text console
sudo reboot
```

For the full set of GNOME applications use `sudo pacman -S gnome` instead. Prompts you may see:

- *providers for `xdg-desktop-portal-impl`*: choose the `gnome` one.
- *providers for `geocode-glib-2`*: the default (first, the optimized build) is fine.

After login:

- **Keyboard layout.** Settings → Keyboard → Input Sources, or `gsettings set org.gnome.desktop.input-sources sources "[('xkb', 'de')]"`. For the GDM login screen as well: `sudo localectl set-x11-keymap de`.
- **Launcher.** Press the Super key (Activities overview) and type, or Super + A for the app grid. Pin apps with right-click → *Add to Favorites*.
- **Touchpad.** Settings → Mouse & Touchpad (tap to click, two-finger secondary click).
- **Task manager.** `sudo pacman -S gnome-system-monitor`.
- **A permanent dock** is a GNOME extension. *Dash to Dock* is in the AUR, not in the official repositories; check `pacman -Ss gnome-shell-extension` for what is packaged. Extensions can break when GNOME updates.

### Option B: niri + Noctalia

```sh
sudo pacman -S niri noctalia xwayland-satellite alacritty fuzzel
```

`alacritty` and `fuzzel` are the terminal and launcher that niri's default keys start (`Super + T`, `Super + D`). Without them those keys appear to do nothing. When pacman asks for an `xdg-desktop-portal-impl` provider, `xdg-desktop-portal-gtk` is the light choice; add `xdg-desktop-portal-gnome` for screen sharing. (`noctalia-greeter` is a graphical login screen for niri; it was installed but not used here, so this page describes starting niri from the text console.)

Start it from the text console with `niri-session`. niri creates `~/.config/niri/config.kdl` on first start. Edit the existing blocks; do not add second `input { }` blocks:

```kdl
input {
    keyboard {
        xkb {
            layout "de"            // niri ignores the console keymap and starts with "us"
        }
    }
    touchpad {
        tap                        // tap-to-click is off by default
        natural-scroll
        click-method "clickfinger" // 1/2/3-finger click = left/right/middle; or "button-areas"
    }
}

spawn-at-startup "noctalia"        // the bar and launcher shell; top level, outside any block
```

Right-clicking the empty niri desktop does nothing; it has no desktop menu.

**Starting niri automatically after login.** Add this line to `~/.config/fish/config.fish` (the installer's default shell is fish):

```fish
if status is-interactive; and test (tty) = /dev/tty1; and test -z "$WAYLAND_DISPLAY"; niri-session; end
```

> [!IMPORTANT]
> Keep `status is-interactive`. `niri-session` re-runs itself through your login shell (`fish -l -c ...`), which reads `config.fish` again. Without the guard the line starts `niri-session` again inside that shell, login hangs, and after a while you land back at the login prompt. Leaving out `exec` means a failed start leaves you at a shell. If you are caught in the loop, press Alt + → for the next console, log in there and fix the file.

Noctalia's first start shows a welcome dialog (including an optional anonymous startup ping). Its log may complain about a missing sound theme and keyring; installing `sound-theme-freedesktop` and `gnome-keyring` should address that.

### Switching later

```sh
sudo pacman -Rns niri noctalia xwayland-satellite fuzzel                  # remove niri
sudo pacman -Rns gdm gnome-shell gnome-session                            # remove GNOME
sudo systemctl set-default multi-user.target                              # back to the text console
```

## Audio, sensors and kernel updates

- **Audio** does not work out of the box (only HDMI is detected). After the first boot: `sudo pacman -S --needed alsa-utils android-tools erofs-utils`, then `sudo /opt/lapis-kit/tools/install_ruby_audio.sh`, then reboot. The script reads Lenovo's speaker firmware from the factory `super` partition on the internal drive (read-only) and writes only to the USB drive. Details in [cachyos-ruby.md](cachyos-ruby.md#audio). Sensors: `tools/install_ruby_sensors.sh`.
- **Kernel updates** arrive through `pacman -Syu`, which only *stages* a validated boot set. Nothing is written to the boot partitions until you run `kernel_update.py commit`. Wait with that until you want the new kernel: a bad boot set stops the drive from booting.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `plan` says the disk must be at least 32 GB | Sticks sold as 32 GB (about 30 × 10⁹ bytes) are accepted. Older checkouts had a 32 GiB limit. |
| `packages` stops because of the password | The password is asked first, with three attempts, before anything is installed. Use `--min-password-length` to lower the minimum. Never delete `/run/lapis-install/packages-started` to retry; start over from `format` if a half-finished install is in the way. |
| `mkinitcpio`: `module not found: 'corebootdrm'` | linux-cachyos 7.x has no such module (simpledrm is built in). Current checkouts drop it automatically and check for `framebuffer-coreboot` instead. |
| `build` says *Configure the target first* | `/run/lapis-install/configured.json` is missing: `configure` did not finish. Fix the error it stopped on. |
| `build` says *Candidate already built* | Remove only the candidate: `rm -r /run/lapis-install/candidate`, then build again. |
| `validate` rejects the set | Nothing was written to the USB boot partitions. Fix the cause and rebuild. |
| The USB does not boot | It never touched the internal drive: unplug it and boot the internal system or the recovery USB as before. |
| Login prompt returns after the password | The niri autostart loop: see the *Important* note above. Alt + → gives another console. |
| Keys do nothing in niri | `alacritty` / `fuzzel` are not installed, or the layout is still `us`. |
| WSL: *Read-only file system* while building the live image | Run `wsl --shutdown` from Windows PowerShell (not inside the distribution) and build again. |

## Security notes

- The bootloader stays unlocked. The kernel and initramfs are not encrypted, so an attacker with physical access could replace them. LUKS protects data at rest, not boot integrity.
- Keep the LUKS header backup and the AVB key (inside the encrypted root) off the drive, or at least copy the header off it.
- Anyone can boot the drive on any unlocked Ruby, but the root stays locked without the passphrase.
- The login password is also the `sudo` password; the disk passphrase is a separate secret.

## Validation record

| | |
| --- | --- |
| Unit tests | `tests/test_native_usb.py` (layout, GPT, safety checks, kernel-update changes, password prompt) |
| Hardware | One Lenovo Googlebook 15 (Ruby), one "32 GB" USB stick, linux-cachyos 7.4.0-6 from the CachyOS repositories of 28 December 2026 |
| Completed | `plan`, `format`, `packages`, `configure`, `build`, `validate`, `commit`; boot from the external drive with disk unlock; Wi-Fi, Intel graphics, touchpad; speaker audio after `install_ruby_audio.sh`; GNOME (GDM) and niri + Noctalia sessions |
| Not tested | Other laptops, firmware versions or USB devices; suspend and the fingerprint, sensor and power-mode installers on the USB install; committing a kernel update with `kernel_update.py commit`; the Noctalia greeter |

Reports from other units are welcome: exact SKU, firmware version, drive model, the stage you reached and what you saw. Keep serial numbers, disk UUIDs, passwords, network names and backups out of issues.
