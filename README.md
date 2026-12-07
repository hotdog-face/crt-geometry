# crt-geometry

A phone/desktop web remote for a CRT's service-menu **geometry and convergence**. It sends the TV's own IR remote codes through a small USB IR blaster, so you can nudge width, height, pincushion, corners, linearity and convergence from the couch while watching the picture.

- A picture for each item showing what it does, so you don't have to memorise service-menu abbreviations.
- "Show me what's wrong": drag-the-outline handles produce up to three suggested changes, each with an Apply button.
- A position check: the app counts presses to track the menu page and item, and refuses to change a value until you confirm the TV shows what the app thinks it shows.
- Verified saves: the save is logged, and "Check the save" restarts the set and shows the value that should have stuck.

![Before and after on a Sony KV-40XBR800](docs/before-after.jpg)

*A KV-40XBR800 before and after (tilt and geometry), with a 240p Test Suite grid on screen.*

![Main screen](docs/screenshot-main.png)
![Adjust panel](docs/screenshot-adjust.png)

## SAFETY: read before using

- **Service menus can wreck your settings, or the set.** Only the items in the profile's `geometry.items` list can be changed by the app.
- **Photograph every service page first** so you can restore the original values by hand.
- **Never send a digit followed by ENTER in a Sony service menu.** It can initialise all service data. `ir.py` and `geo.py` refuse it.
- **On this chassis (Sony KV-40XBR800) saving is MUTE then ENTER back to back (about 0.35 s).** An ENTER sent seconds later does not write. The app sends them together; do not power off until SERVICE returns to normal.
- **VPIN stops at 31.** D-CONV **CADJ** and **CPY2** must never change (CPY1/CPY2 never set to 1). These are enforced by the profile (`never_change`, `max`).
- **Convergence here is horizontal only.** Vertical misconvergence needs magnets, not the menu.
- **Never open the set. CRTs hold lethal high voltage**, even when unplugged. Everything here works from the outside with the remote.
- Use at your own risk; there is no warranty (see LICENSE).

## Hardware

- M5Stack ATOM Lite (built-in IR LED), USB to the computer, taped or aimed at the TV's IR sensor.
- A phone or laptop browser on the same network.
- A test pattern source on the TV: the 240p Test Suite from any console/MiSTer/PC, or the optional MiSTer pattern feature.
- Optional: a phone or webcam to photograph the screen (uploads are saved with the current values).

## Setup

1. Flash the firmware (needs [arduino-cli](https://arduino.github.io/arduino-cli/) with the esp32 core):
   ```
   arduino-cli compile --fqbn esp32:esp32:m5stack-atom firmware/atom_ir
   arduino-cli upload  --fqbn esp32:esp32:m5stack-atom -p <serial port> firmware/atom_ir
   ```
2. `pip install numpy pillow pyserial`  (Python 3.9+; serial uses the POSIX `termios` module, so macOS/Linux)
3. `cp config.example.json config.json` and edit it.
4. Run `python3 geo.py` (add `--tv <profile>`; add `--dry-run` to try the UI without hardware: keys are logged to stderr).
5. Open `http://localhost:8097`, or `http://<computer-ip>:8097` on a phone.

Config keys: `serial_port` (null = auto-detect), `port`, `tv` (profile id; default is the only profile present), `history_dir`, `mister_host` (optional: a MiSTer's address enables drawn test patterns, otherwise show a pattern from any source), `photo_dir`.

## Adding another TV profile

Copy `tvs/sony-kv40xbr800.json` to `tvs/<your-tv>.json` and edit:

- `ir` and `keys`: protocol, address, bit count, and a code per remote key (the firmware accepts SONY, NEC, RC5, RC6, JVC, SAMSUNG, SHARP).
- `service.enter` / `geometry.enter`: the key sequence that opens the service menu.
- `geometry.devices`: service-menu pages in the order the next/previous keys walk them; `names`: item names per page; `items`: `[page, name, label, group, hint]` for what the app may change (groups: size, shape, lin, adv, conv).
- `geometry.max` per-item limits, `never_change` items, `save` keys and gap, `nav` keys, `home` (page and item shown on entry).
- Take item names from the service manual, then verify each on screen. Keep the "photograph first" rule.

Then run with `--tv <your-tv>`. The item pictures in `index.html` are keyed by item name; unknown names need a picture entry.

## Credits

Built around the M5Stack ATOM Lite and Sony's published service manuals. MIT licensed; contributions welcome.

## Tip jar

If it's useful to you, you can [buy me a coffee on Ko-fi](https://ko-fi.com/Y4G62AHO0A). It helps keep these projects going.
