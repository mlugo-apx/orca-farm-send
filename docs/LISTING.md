# Plugin Hub listing (copy into cloud.orcaslicer.com > Plugins > Shared Plugins > +)

| Field | Value |
|---|---|
| File | `dist/farm_send_any.py` |
| Name | Farm Send |
| Version | 0.6.10 |
| Type | Script |
| Min. OrcaSlicer version | 2.5.0 (the only choice the form offers) |
| Icon | `docs/icon.png` (square; the hub stores it at 320 x 320) |
| Description media | `docs/screenshot.png` |
| Tags | print farm, send, multi printer, elegoo, centauri carbon 2, centauri carbon, snapmaker u1, moonraker |
| Public Plugin | on |

## Description

Farm Send is a docked panel for small print farms. Slice a plate once per printer type, then upload it and start it on several printers at once.

- Elegoo Centauri Carbon 2: upload and start, on several printers at once from one dialog.
- Snapmaker U1: upload and start, with bed leveling, flow calibration and time-lapse options.
- Elegoo Centauri Carbon (the first model): EXPERIMENTAL, never run on a real one by the developer. Status, upload and start only. Owners: please try it with the debug log on and report.
- Live status for every printer: progress, time left, expected finish time, temperatures.
- Printers grouped into Needs attention, Available and Busy.
- A notification when a print finishes, pauses or fails.
- A "Bed cleared" step so a new print is never started onto a finished one.
- Stored-file counts per printer and cleanup of old G-code by age or count.
- G-code sliced for one printer model is never sent to another.
- A library of kept plates: send a part you print often without opening the project or slicing again. On the Snapmaker U1, pick the toolhead when you send, so one kept plate covers every color.
- Library folders, with folders inside folders, to keep kept plates organized.
- Print only some parts of a kept plate on a Snapmaker U1: the printer skips the rest, so one full plate covers any quantity.
- Orders: enter a quantity and it is split evenly over the free printers, with a count of good parts.
- Every plate of a multi-plate project is held after Slice all.
- Print history: what was started on which printer and how it ended, with a CSV copy.
- Maintenance reminders by print hours or days, with common tasks for each printer model, a Done history, and failed prints per printer (Bed cleared asks whether a stopped print failed or was stopped by mistake).
- A debug log for trouble reports, off until you switch it on in Settings. Codes, addresses and file names are removed before anything is written.

**What it reads and where it goes**

- It reads your OrcaSlicer presets: which printer, process and filament presets are selected, and, when you click Import, your own printer presets (name, model, nozzle size, address and access code or API key). OrcaSlicer has no permission prompt for reading presets, so nothing asks you.
- It connects only to the printer addresses you save, on your own network, to send files and commands. Nothing read from your presets goes anywhere else: no cloud, no telemetry, no update check.
- Printer access codes and API keys are never saved by the plugin: they are read from your OrcaSlicer printer presets into memory, or typed in the panel and kept until OrcaSlicer closes, and never shown in the panel.
- The debug log, when you switch it on, stays on your computer; you copy it into a report yourself.

Early release. Developed and tested on Linux with two Centauri Carbon 2s and three Snapmaker U1s (firmware 2.1.2). Windows and macOS are untested; reports welcome. It talks only to the printer addresses you save: no cloud, no telemetry.

Full instructions, a worked example of an order over two printer types, release notes and the source: https://github.com/mlugo-apx/orca-farm-send

Using it? Say in the comments which printers you run and how many; it decides what gets supported next. Found a problem? Click **Feedback** > **Report a problem** at the bottom of the panel and open an issue at https://github.com/mlugo-apx/orca-farm-send/issues

It starts real prints. Look at the bed before you confirm.

## Changelog

First public release. See CHANGELOG.md.
