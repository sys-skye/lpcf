# lpcf

Turns a Novation **Launchpad X** into an **FLpad** by flashing Novation's own FLpad firmware onto it, so FL Studio loads it as a real FLpad. It also handles **Mini MK3 → FLpad Mini**.

```bash
pip install -r requirements.txt
python3 lpcf.py crossflash flpad --to lpx    # downloads, checks and builds flpad-437-for-lpx.syx
# bootloader: unplug, hold Capture MIDI (top right), plug back in
python3 lpcf.py flash flpad-437-for-lpx.syx
python3 lpcf.py restore --to lpx             # back to stock any time
```

Only FLpad → Launchpad X has been tested on hardware. The Mini pair passes every check but hasn't been flashed. Print [flpad-stickers.pdf](flpad-stickers.pdf) for button labels, and don't install updates from Novation Components afterwards.
This is unofficial and may void your warranty. The repo contains no firmware, so please don't share the `.syx` files you generate. Credits: [LP-Firmware-Utility](https://github.com/mat1jaczyyy/LP-Firmware-Utility), [CoreFW](https://github.com/anthonyhfm/launchpad-core-firmware).
