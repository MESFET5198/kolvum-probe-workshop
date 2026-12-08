# Kolvum Probe

Lumina Studio Creative Workshop module for connecting to the Kolvum S1 optical filament probe over USB or LAN HTTP, calibrating, measuring gradient strips, fitting E/k & fluorescence, and importing Stage-A material archives directly into Lumina.

- Upgrading from an earlier build: uninstall the old `filamentscope.probe` plugin in Lumina first (otherwise both plugins will be listed).
- New exports land under `Kolvum/` in Lumina's material library; earlier exports remain under `FilamentScope/` (and `Lumina-Box/`).

## Requirements

- Desktop Lumina Studio (the browser build runs official modules only) with Workshop API ≥ 1.2.0.
- The host must grant the `material.import` permission.
  A host without it cannot install the module. Tested on a Lumina build with that permission; import worked.
- **Wi-Fi:** the probe and the PC on the same network; enter the probe's address (IP or
  `kolvum-xxxx.local`) in the header.
- **USB:** plug the probe into the PC that runs Lumina, choose USB and its port (Espressif ports are listed first).
  Everything works over USB, including the Wi-Fi page to put the probe on the network; once it has joined, the
  header offers "Use Wi-Fi (ip)". Close serial monitors / flashers first: one program at a time can hold the port.
  Uses pyserial (locked in `backend/pylock.toml`) and declares `external-files` for the serial device.

## Colour model

The plugin loads `/reconstruction.js` and `/fit.js` from the connected probe at runtime (over USB or Wi-Fi) and
refreshes them whenever the probe reports a different reconstruction version, so fits always match the probe's WebUI
without bundling the proprietary measurement core in this repository.

## Tests

`python -m pytest tests` (USB transport and wireless HTTP OTA against mocks).

## Build

`python build_plugin.py` packs `kolvum.probe-1.0.0.lumina-workshop`.

## Source

The plugin's source, the device protocol and the export formats are in
[MESFET5198/kolvum](https://github.com/MESFET5198/kolvum). `ui/index.html` here is built from `lumina-plugin/` in that
repository and contains no proprietary measurement core.

## License

The module (`ui/`, `backend/main.py`, `build_plugin.py`, `tests/`) and the bundled Workshop SDK
(`backend/lumina_workshop_backend/`) are [GPL-3.0-or-later](LICENSE).
