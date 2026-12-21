# Plugin Hub listing (copy into cloud.orcaslicer.com > Plugins > Shared Plugins > +)

| Field | Value |
|---|---|
| File | `dist/farm_send_any.py` |
| Name | Farm Send |
| Version | 0.6.11 |
| Type | Script |
| Min. OrcaSlicer version | 2.5.0 (the only choice the form offers) |
| Icon | `docs/icon.png` (square; the hub stores it at 320 x 320) |
| Description media | `docs/screenshot.png`, `docs/listing/send-and-watch.png`, `docs/listing/library-and-maintenance.png`, `docs/listing/plates-and-options.png`, `docs/listing/history-and-event-log.png`, `docs/listing/maintenance-0610.png` |
| Tags | print farm, send, multi printer, elegoo, centauri carbon 2, centauri carbon, snapmaker u1, moonraker |
| Public Plugin | on |

## Description

Draft 2026-12-16 for review. Image lines marked IMAGE are uploaded through the form's image tray; the hub shows images at most 448 px tall, so each one is made to fit at full size.

<!-- paste from here -->
**Slice once per printer type, then start the plate on several printers at once, and watch them all from one docked panel.** Made for small print farms.

IMAGE: docs/screenshot.png (two Snapmaker U1s printing two plates, panel docked beside the 3D view)

### Works with

| Printer | What works | Tested |
|---|---|---|
| Elegoo Centauri Carbon 2 | Upload and start on several printers at once, roll choice from the Canvas unit | Yes, two printers |
| Snapmaker U1 | Upload and start, bed leveling, flow calibration, time-lapse, toolhead choice | Yes, three printers (firmware 2.1.2) |
| Other Moonraker / Klipper printers | Upload and a plain start | Not tested beyond the U1 |
| Elegoo Centauri Carbon (first model) | Status, upload and start | Yes, tested by a user and confirmed to work |

Developed on Linux. Windows and macOS are untested; reports welcome.

### Get started

1. Subscribe here, then in OrcaSlicer: ☰ menu > **Plugins**, tick **Activate** and answer the permission prompts.
2. In the panel, **+** > **Import from presets** adds the printers you already have in OrcaSlicer.
3. Slice a plate for each printer type, then **Upload and print** on a card, or **Select all available** > **Upload and print on all**.

### What it does

**Send**

- G-code sliced for one printer model, or one nozzle size, is never sent to another.
- Checks the loaded filament and color against the plate before it starts, and asks first if they differ.
- Every plate of a multi-plate project is held after Slice all; **Spread plates** gives plate 1 to the first printer, plate 2 to the next.

**Watch**

- Printers grouped into Needs attention, Available and Busy, with progress, time left, finish time and temperatures.
- An OrcaSlicer notice when a print finishes, pauses or fails, naming the reason and what to do.
- **Bed cleared** before the next print, so a new print never starts onto a finished one. A stopped print asks why, so only real failures count against the printer.

**Library and orders**

- Keep a plate and send it again later without opening the project or slicing. Folders inside folders.
- A plate you have sent before says so ("Sent 8 times before and not in the library"), and one already kept says where.
- On a Snapmaker U1, pick the toolhead when you send, and print only some parts of a kept plate.
- Orders: enter a quantity and it is split over the free printers, with a count of good parts.

**History and maintenance**

- Print history: what ran where, how it ended, pauses, and failure rate per printer. Copy as CSV.
- Event log: every start, pause, error and finish the panel saw, including prints started at the printer.
- Maintenance reminders by print hours or days, with each maker's common tasks, and a Done history.
- Stored G-code and time-lapse counts per printer, with clean-up by age or count.

IMAGE: docs/listing/plates-and-options.png
*One plate per printer type. The send dialog sets bed leveling and time-lapse, and holds back a print in the wrong color until you say so.*

IMAGE: docs/listing/send-and-watch.png
*The send dialog checks each plate's filament against the printer; the cards show what needs you and what is printing.*

IMAGE: docs/listing/library-and-maintenance.png
*Kept plates in folders, ready to send. One printer's maintenance tasks with Done.*

IMAGE: docs/listing/history-and-event-log.png
*Print history counts how each printer's prints ended and why; the Event log lists everything the panel saw.*

IMAGE: docs/listing/maintenance-0610.png
*The Maintenance tab: print hours, failed prints and stored files per printer, with a clean-up rule.*

### Privacy and the security review

Farm Send connects only to the printer addresses you save, on your own network. No cloud, no telemetry, no update check. The hub's review rates it as follows:

- **Reads your printer, filament and process profiles (Medium).** It reads your OrcaSlicer printer presets to find your printers and their addresses, and each printer's access code or API key into memory so it can talk to that printer. It never saves a code, never shows one in the panel, and sends it only to the printer it belongs to.
- **Sends commands or print files to your printer (Low).** Uploads, print starts, status checks and clean-up of old files, only to the printers you added.
- **Connects to the internet (Low).** Only to the printer addresses you saved; it asks OrcaSlicer for network access to those addresses only.
- **Runs code that isn't in the reviewed files (Low).** It downloads and runs nothing. The flagged line writes Farm Send's own debug log file.

The debug log is off until you switch it on in Settings. Codes, addresses and file names are removed before anything is written, and it stays on your computer.

### Problems and feedback

**It starts real prints. Look at the bed before you confirm.**

Found a problem or want something added? Click **Feedback** > **Report a problem** at the bottom of the panel. Using it? Say in the comments which printers you run and how many; it decides what gets supported next.

Full instructions, release notes and the source: https://github.com/mlugo-apx/orca-farm-send
<!-- paste to here -->

## Changelog

First public release. See CHANGELOG.md.
