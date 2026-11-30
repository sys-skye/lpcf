# lpcf

Turns a Novation **Launchpad X** into an **FLpad** by flashing Novation's own FLpad firmware onto it, so FL Studio loads it as a real FLpad. It also handles **Mini MK3 → FLpad Mini**.

## Quickstart

You need Python 3.8+ and a Launchpad X connected over USB.

```bash
git clone https://github.com/sys-skye/lpcf && cd lpcf
pip install -r requirements.txt
python3 lpcf.py crossflash flpad --to lpx    # downloads, checks and builds flpad-437-for-lpx.syx
```

Next, put the Launchpad in **bootloader mode**: unplug it, hold the top-right button (Capture MIDI), plug it back in, then let go. Then:

```bash
python3 lpcf.py identify                     # should list "Launchpad X, bootloader"
python3 lpcf.py flash flpad-437-for-lpx.syx  # type FLASH to confirm
```

The Launchpad restarts as an FLpad. In FL Studio, open MIDI settings and enable **FLpad MIDI** and **FLpad DAW**. For Mini MK3, use `crossflash flpadmini --to minimk3`.

## How to revert

The crossflash never touches the original bootloader, so you can always go back:

1. Unplug the Launchpad, hold the top-right button (now labelled Shift), plug it back in, then let go.
2. Run `python3 lpcf.py restore --to lpx`. For a Mini, use `--to minimk3`. This downloads the latest stock firmware from Novation and flashes it.

If you'd rather not use Python, open [fw.mat1jaczyyy.com](https://fw.mat1jaczyyy.com) while the Launchpad is in bootloader mode and flash the stock Launchpad X firmware from there.

## Notes

- Only FLpad → Launchpad X has been tested on hardware. The Mini pair passes every check but hasn't been flashed yet.
- Don't install updates from Novation Components on a crossflashed Launchpad. Run `crossflash` again on the new build instead. Sending Custom Modes from Components is fine.
- Print [flpad-stickers.pdf](flpad-stickers.pdf) for the button labels.
- This is unofficial and may void your warranty. The repo contains no Novation firmware, so please don't share the `.syx` files you generate.

Credits: [LP-Firmware-Utility](https://github.com/mat1jaczyyy/LP-Firmware-Utility), [CoreFW](https://github.com/anthonyhfm/launchpad-core-firmware).
