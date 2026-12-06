# Mochi: a pixel-art laptop pet for Linux

Mochi is a tiny pixel-art laptop that lives in the bottom-right corner of your screen.
Its face glows on its own little screen, its keyboard deck has a 4-zone RGB underglow,
and it reacts to what your laptop is doing.

![Mochi's reactions](docs/reactions.png)

## What it reacts to

| When | Mochi |
|---|---|
| A terminal command that took 10 s or more finishes | Cheers with confetti, looks sad if it failed, shrugs on Ctrl+C |
| CPU or a GPU (Radeon / NVIDIA) at 80 °C / 90 °C or more | Sweats / turns red, pants and fans itself |
| CPU or a GPU above 75 % busy for a few seconds | "Focus" face |
| NVIDIA GPU wakes up / goes back to sleep | Says so (only on laptops with a switchable NVIDIA GPU) |
| Battery at 20 % or less, on battery | Sleepy, with a battery icon; warns at 20 % and 10 % |
| Charger plugged in / battery reaches its charge limit | "Yum, power!" / celebrates |
| Music playing (any MPRIS player, e.g. a browser) | Headphones on, bobbing, music notes |
| No input for 5 minutes | Falls asleep (Zzz) |
| 2 hours without a break / after 1 AM | Stretch-break reminder / "sleep soon?" |
| Click / drag / right-click | Giggles and shows CPU, GPU, battery and RAM / moves (position is remembered) / menu |

It hides while a fullscreen app (game, video) is focused, and clicks pass through
everything except Mochi itself. Uses about 2 % of one CPU core and ~50 MB of RAM.

**GPU sensing never wakes a sleeping NVIDIA GPU:** the AMD iGPU is read from sysfs; `nvidia-smi` runs (in a background
thread, at most every 8 s) only while `/sys/bus/pci/devices/<gpu>/power/runtime_status` says `active`.

### Optional integrations

- **Legion RGB keyboard:** if `~/.config/legion-keyboard-control/settings.json` exists
  (from [legion-keyboard-custom](https://github.com/qayam-shaikh/legion-keyboard-custom)), Mochi's
  face, antenna and underglow copy the keyboard's colours, and it names the new lighting when
  the profile changes. Override the path with `LEGION_KEYBOARD_CONFIG`.
- **Touchpad guard:** if a touchpad watchdog logs resets to
  `~/.local/state/touchpad-guard/events.log`, Mochi says when the touchpad was fixed.

## Install

Tested on Ubuntu 24.04, GNOME on X11.

```bash
sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-3.0 x11-utils   # usually already installed
git clone https://github.com/qayam-shaikh/mochi-laptop-pet.git
cd mochi-laptop-pet
./install.sh
```

This installs, for your user only (no root):

- `~/.local/share/laptop-pet/mochi.py`: the pet
- `~/.local/bin/pet`: the control command
- `~/.config/systemd/user/laptop-pet.service`: starts Mochi at every login
- a short hook at the end of `~/.bashrc` (backup saved first) that reports commands taking
  10 s or more. Editors, pagers, `ssh`, `top` and similar interactive commands are ignored.

## Use

```bash
pet            # status
pet demo       # show every reaction
pet hide 1h    # hide for an hour (also: 30m, or no time = until `pet show`)
pet show       # bring it back
pet say "hi"   # make it talk
pet off        # stop it, also at login (pet on to start again)
```

## Uninstall

```bash
./uninstall.sh
```

## How it works

A single Python file using GTK 3 and Cairo. It draws on a transparent, borderless,
always-on-top window with an input shape covering only Mochi and its speech bubble.
It reads `/sys/class/power_supply`, `/sys/class/hwmon` (k10temp / coretemp), `/proc/stat`
and `/proc/meminfo`, GNOME's idle monitor and MPRIS over D-Bus. Other programs talk to it by
appending lines to `$XDG_RUNTIME_DIR/laptop-pet/events`:

```
done <exit-code> <seconds> <command>     # a command finished
ctl say <text> | ctl react <name> | ctl hide [seconds] | ctl show | ctl demo | ctl status
```

## License

MIT
