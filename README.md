# Farm Send for OrcaSlicer

A docked panel for small print farms: slice a plate once per printer type, then upload it and start it on several printers at once, with live status for every printer.

<img src="docs/screenshot.png" alt="OrcaSlicer with the Farm Send panel docked beside the 3D view: two plates sliced for Snapmaker U1, PETG parts and PLA supports, ready to send to two printers" width="860">

## Works with

| Printer | What works | Tested |
|---|---|---|
| Elegoo Centauri Carbon 2 | Upload and start on several printers at once, roll choice from the Canvas unit | Yes, two printers |
| Snapmaker U1 | Upload and start, bed leveling, flow calibration, time-lapse, toolhead choice | Yes, three printers (firmware 2.1.2) |
| Other Moonraker / Klipper printers | Upload and a plain start | Not tested beyond the U1 |
| Elegoo Centauri Carbon (first model) | Status, upload and start ([details](#centauri-carbon)) | Yes, tested by a user and confirmed to work |

Developed on Linux. Windows and macOS are untested; reports welcome. More in [Status: early release](#status-early-release).

## Get started

1. Install it from OrcaSlicer's Plugin Hub (search **farm send**) or from a file, then tick **Activate** and answer the permission prompts. See [Install](#install).
2. In the panel, **+** > **Import from presets** adds the printers you already have in OrcaSlicer.
3. Slice a plate for each printer type, then **Upload and print** on a card, or **Select all available** > **Upload and print on all**.

## The panel

<img src="docs/panel.png" alt="Farm Send panel on its Printers tab: U1-3 finished and waiting for Bed cleared, CC2-1 open at 96 percent, three more printers busy with progress and finish times" width="336">

Each printer card shows its state, and while printing its progress, time left and expected finish time. **Details** on a card adds temperatures, when it was last checked, and what is loaded: the rolls of a Centauri Carbon 2's Canvas unit or the four toolheads of a U1, as small tags with color and material. Status updates on its own every few seconds; the circular arrow in the header asks every printer now, and the one on a card asks that printer. The version is shown next to the panel title.

While the panel is open, OrcaSlicer shows a notification when a print finishes, is cancelled, pauses, resumes, or a printer stops with an error. A pause or error names the reason when the printer gives one (a runout and which toolhead, a tangle, the CC2's front cover off; see [docs/printer-error-codes.md](docs/printer-error-codes.md)). Each notice leads with the printer and a short part name, then the reason and what to do ("Toolhead 2 (PETG) ran out of filament. Load filament, then resume on the printer."). A pause is orange, since the printer waits for you; errors are red; finished, cancelled and resumed fade away. **Show printer** in the notice opens the panel on that printer's card. The same alert stays on the card as a colored band, with how long the printer has waited, until the printer moves on; a resume is told in OrcaSlicer only, since OrcaSlicer cannot take a notice back. Nothing is reported while OrcaSlicer is closed, and the notification appears inside OrcaSlicer, not as a system notification.

## Status: early release

Farm Send uses OrcaSlicer's Python plugin system (OrcaSlicer 2.5.1 or newer), which OrcaSlicer itself calls experimental.

| | |
|---|---|
| Developed and tested on | Linux, OrcaSlicer 2.5.1 and 2.5.2 (2.5.2 checked 2026-11-21: plugin loads, live status, slice capture) |
| Windows, macOS | **Not tested.** Reports welcome |
| Centauri Carbon 2 | Tested on two printers, single-filament jobs. Slicer filament slot N prints from roll N of the Canvas unit (verified with slot 1 on two printers). Multi-color jobs are not tested |
| Snapmaker U1 | Tested on three printers, firmware 2.1.2. Slicer filament slot N prints on toolhead N |
| Centauri Carbon (first model) | Tested by a user and confirmed to work (December 2026). Built from OrcaSlicer's own Elegoo upload code and Elegoo's SDK |

The printer protocols were worked out from the vendors' own clients, not from published specifications. A firmware update can break them.

**It starts real prints on real machines.** Look at the bed before you confirm.

## Use

The panel reads top to bottom in the order you work:

1. **Plates** has one row per printer type. Each row shows the plate held for that type (time, grams, layers, toolhead and color), or "Not sliced yet". Slice once for each type you want to print on.
2. The printer list is grouped: **Needs attention** (paused, error, offline, or a finished print still on the bed), **Available** (idle with a clear bed) and **Busy** (one line each; click a line for details). Each group folds with the arrow in front of its name, and each card folds with the arrow in its corner.
3. On a printer card click **Upload**, or **Upload and print**, and confirm. The printer gets the plate sliced for its type.

To send everything at once, click **Select all available**, then **Upload and print on all**.
The U1s get the U1 plate and the CC2s get the CC2 plate, in one action.

**Several plates for one printer type**

<img src="docs/send-two-plates.png" alt="Start printing dialog: plate 1 to U1-1 and plate 2 to U1-2, PETG in toolhead 1 and PLA for supports in toolhead 2, with the loaded-color warning and Print in the loaded colors anyway" width="324">

After **Slice all** of a project with several plates, each card of that type shows plate buttons (1, 2, ...): the card sends the plate picked there, and the plate ticked in the Plates list until you pick one. To send plate 1 to one printer and plate 2 to another, pick them on the two cards, select both and click **Upload and print on all**. Or select the printers and click **Spread plates**: plate 1 goes to the first, plate 2 to the next, and so on. A printer whose loaded material or color does not suit a plate gets the next plate that suits it, or is skipped and named beside the button.
A card warns when the roll or toolhead its plate prints from is empty or holds another material or color. An upload only onto such a printer says "not started" and why.
Upload and print refuses a printer holding another material there. One holding the right material in a clearly different color starts only after you tick **Print in the loaded color anyway** in the dialog (Snapmaker U1 and Centauri Carbon 2; a CC2's roll colors are the ones set on its screen).

The plugin keeps its own copy of each slice, because OrcaSlicer overwrites its temp G-code on the next slice.
A slice for a printer model that has no printer in Farm Send is ignored: nothing is shown and nothing is kept. Add the printer first, then slice.
Slicing again for a type replaces that type's plate only.
You can re-arrange the bed between types: the "plate changed" warning only ever applies to the most recent slice. Copies are deleted when the project closes.

**Presets per printer type**

Select the printer, process and filament presets you use for one printer type, click **Edit presets** on that type's row, then **Remember current**.
**Use presets** on the row then switches all three OrcaSlicer selections back in one click. Then slice.
**In use** marks the type whose remembered presets OrcaSlicer is set to right now. **Forget** in the presets dialog drops what was remembered for that type.
If a preset has unsaved edits, OrcaSlicer shows its normal save or discard dialog first.
The plugin cannot press Slice for you.

**Library**

<img src="docs/library.png" alt="Library view: folders of kept plates with add, rename and delete buttons, above the five printer cards" width="336">

For parts you print again and again. On a sliced plate's row click **Save**, name the item and enter how many parts are on the plate (the count is filled in when the G-code labels its parts). A plate already in the library shows **saved**. A plate sliced again that has the same name as a library plate for that printer type says **In the library as ...** with **Show it**, so next time it can go from the library without slicing (a part that changed under the same name still matches: Save keeps the new slice too). A plate that was sent before and was never kept says **Sent N times before**; one send to several printers counts once.
Centauri Carbon 2 G-code does not label its parts, so type that count yourself. In OrcaSlicer, right-click a part and open **Instances > Set number of instances**: the box shows how many copies are on the plate (click Cancel).
The plate is kept on this computer, in the plugin's own data folder, and survives closing the project and restarting OrcaSlicer.
You can also put it in a folder. The save dialog can make a new folder on the spot, inside the folder you picked. Folders start collapsed. **New folder** in the Library view makes one at the top, and the plus on a folder makes one inside it, up to four levels. The pencil and bin on a folder rename or remove it; removing a folder keeps what is in it and moves it up one level. The pencil on a library row renames the item, corrects the count or moves it to another folder.
In the Plates box, **Library** lists what you kept, grouped by folder, with search. **Send** shows the printers of the right type with their state, and the total parts for the printers you tick, then uploads and starts them. No project, no slicing.

A kept plate is the G-code exactly as sliced: printer type, nozzle, material and temperatures do not change. To change any of those, slice again and save a new plate.
On Snapmaker U1s a one-filament plate can be printed from any toolhead, so one kept plate covers every color: choose the toolhead in the send dialog, which lists what each printer's toolheads hold.
The same toolhead number is used on every printer you tick, so this assumes your printers keep the same color in the same position.
A start is refused when that toolhead reports no filament or holds a different material. Printing as sliced is also refused when the toolhead reports a clearly different color than the plate was sliced with, until you confirm the loaded color in the dialog. When you pick another toolhead, the dialog shows what each printer holds there and warns if they differ.
Two complete prints through a remapped toolhead have run on real U1s (a pool drain plate sent to toolhead 4 on U1-2 and U1-3, both finished).

**Printing part of a plate (Snapmaker U1)**

In the library send dialog, **Parts to print per printer** defaults to the full plate. Enter less and the printer is told to skip the other parts as it starts; the panel reports the start only after the printer confirms, and cancels the print if it does not. So one full plate in the library covers any quantity.
This works when the plate's parts are labelled one by one in the G-code and that number equals the parts count you entered. The kept parts are the first ones in the plate's own order. The time and grams shown are still those of the full plate.
On a Centauri Carbon 2 with a Canvas unit, the start tells the printer which roll each filament number prints from: filament 1 from roll 1, and so on. Left unsaid, the printer reuses the rolls of its previous print. The card lists the rolls as the printer reports them; their colors are the ones entered on the printer, and printing as sliced in a clearly different color needs the same confirm as on a Snapmaker. **Print from roll** in the send dialog (a card's Upload and print, or a Library send) picks the roll for each color of the plate, one choice per color: a black and white plate sliced for rolls 1 and 2 can print from rolls 3 and 4, or both colors from one roll. A plate with more colors than the printer has rolls can print too: each color numbered past the last roll needs a roll picked, and several colors share it. The start is refused when the printer reports a different material in a roll used. Colors left as sliced keep the color check; a roll picked by hand is taken as the color wanted. A Snapmaker U1 offers the same per color with its toolheads (**Print from toolhead**), for filaments 1 to 4. Multi-color starts are tested against stand-in printers only so far.

A Centauri Carbon 2 prints whole plates only, so keep a small plate for it if you want small quantities there.

**Orders**

For "I need 10 of these". In the Plates box open **Orders**, click **New order**, pick a library item and enter the quantity. Optionally pick the toolhead for Snapmaker printers and add a note.
**Print next** splits what is left evenly over the printers that are free right now: idle, bed cleared, and no uncounted plate on them. Ten parts over five printers that can skip parts is two each. A printer that prints whole plates only gets the kept plate nearest its share, and is left out when that plate would be more than double the share. Edit any count, untick what you do not want, then **Start prints**.
When a plate finishes, **Bed cleared** on that printer asks how many parts came out good. Only good parts count. The order line shows good, printing and still to start, and is remembered across restarts.

An order uses every printer type that has a kept plate under the item's name, so to use the whole farm, keep one plate per printer type under the **same name**. For example, an order of 110 clips on two Centauri Carbon 2s and three Snapmaker U1s:

1. Open the part, pick the U1 presets, right-click the part and use **Instances > Fill bed with instances** (or **Clone > Fill**). Slice, then **Save** as "Horizontal Slat Clip". Here the bed held 21.
2. Click **Use presets** for the Centauri Carbon 2. The U1 bed is larger, so set the copies back to one (**Instances > Set number of instances**) and fill again. Slice, then **Save** under the same name with the count, 15 here.
3. In **Orders**, **New order** for that item, quantity 110. **Print next** offered 15 on each CC2 (whole plates) and 21 on each U1: 93 in the first round, 17 left for the next. In that next round the CC2s sit out, because their 15-part plate is more than double their share.

Fill spaces parts by their convex outline, so parts with hooks or notches pack loosely. More parts per plate can save a whole round.

**Several plates in one project**

After **Slice all**, every plate is held for its printer type, one line each; click a line for its details. **Save all to library** names and keeps every plate not saved yet in one dialog, each with its own name, parts count and folder. The dot in front of a plate marks the one the printer cards send; click another plate's dot to change it. The printer type OrcaSlicer is set to stays open and the others fold to one line; the **×** on a plate removes that plate, **Clear all** drops every sliced plate of a type, and **Restore** beside it returns them until the plate is changed or sliced again. Slicing a plate again replaces that plate only. Sliced plates are kept when Farm Send is reloaded; closing the project or restarting OrcaSlicer clears them.

**Toolhead names**

**toolhead names** in the Library view lets you label the four toolhead positions (Black, White and so on) if you keep them the same on every printer. These are labels only; the color check compares what the printer reports with what the plate was sliced with.

**Stored files and cleanup**

<img src="docs/videos.png" alt="Stored box on its Videos tab: a table of recordings, size and oldest recording per printer, how many are old under the rule, and Clean up" width="320">

The **Stored** box, on the **Maintenance** tab, lists every printer with its file count, size and oldest file, and how many files count as old under your rule.
The pencil next to refresh sets the rule: keep files newer than N days, or keep the newest N files. **Clean up** shows what will be removed per printer, with each file's name, date and size under **Show the N files**, and asks before deleting. A file sent from a kept plate is marked "in the library as <name>" (matched by name). Every printer is ticked in that dialog; untick any you want to leave alone.
The file a printer is printing is always kept. A Centauri Carbon 2 is only cleaned while idle. Deleted files cannot be brought back.

The **Videos** tab of the same box does this for time-lapse recordings, with its own rule. Recordings are removed only when you click Clean up, never automatically.

- **Snapmaker U1**: each recording is removed together with its pictures, through Snapmaker's camera service (the camera folder is read-only to the file API). The recording of a print that is running and the camera's live picture are kept.
- **Centauri Carbon 2**: a recording is the frames of one finished print (one per layer), plus its video if one was exported. Farm Send reads the print's layer count from its G-code file and removes just those frames, usually in one request; when the G-code is already gone from the printer it removes the first 3000 frames. Layer counts are saved in the plugin's storage folder, so they are not lost when OrcaSlicer restarts. Removing a recording also removes that print from the printer's history list. It works only while the printer is idle and relies on a path the printer does not officially offer (verified on two printers on 2026-11-21), so a firmware update may stop it. Frame deletions cannot be checked one by one: the printer answers "ok" either way.

"Clean automatically, once a day" is off by default and only runs while the panel is open, so it does not replace a scheduled job for an unattended farm.
A Centauri Carbon 2 holding 250 or more files shows a warning on its card: uploads began failing on printers holding 355 and 516 files.

**Guards**

- G-code sliced for one printer model cannot be sent to another model. Checked in the plugin, not only in the page.
- "Upload and print" only starts when the printer reports idle. If it is busy the file is still uploaded and you are told it was not started.
- Every start asks for confirmation and names the printers.
- Uploaded files are named `<object>_<filament>_<time>_<YYYYMMDD-HHMMSS>.gcode`, so nothing is overwritten.
- A printer with no plate sliced for its type cannot be sent to.
- A plate sliced for a different nozzle size than the printer preset records is refused. Click **Import** once so the plugin knows each printer's nozzle size; a printer with no size on record is not checked.
- After a print ends, the printer is held under Needs attention and cannot be started again until you click **Bed cleared** on its card. Uploading without printing is still allowed. This is remembered across restarts and shared between OrcaSlicer windows. It only knows about prints the panel saw, or a printer that reports a completed print when first seen, so still look at the bed.

## Centauri Carbon

Added in 0.4.0 at a user's request, written from OrcaSlicer's own Elegoo upload code (`ElegooLink.cpp`), Elegoo's `elegoo-link` SDK and Elegoo's protocol notes. Tested by a user and confirmed to work (December 2026). More reports are welcome, good or bad.

What it does: live status (state, progress, time left, temperatures), upload, start (with bed leveling and time-lapse from the send dialog, and the plate type read from the G-code), and Bed cleared like every other printer. Add it with **Add** and the type "Elegoo Centauri Carbon", or **Import** a printer preset for it. It has no access code.

What it does not do yet: stored-file counts, clean-up, time-lapse recordings, printing only some parts of a plate, and picking a Canvas roll (multi-color plates print as the printer maps them). Those use printer commands that, sent wrong, can crash the printer's control program, so this version never sends them.

Safety rules it follows, each covered by a test:
- Only three commands are ever sent: status, printer info and start. (Stop is built and tested, but nothing in the panel uses it yet.)
- Nothing is uploaded unless the printer clearly reports idle, and never under the name of the file it is printing.
- The printer is checked again right before the start, after it has finished checking the new file.
- The start is sent once. If the printer does not answer, Farm Send reads its status and shows it; it never sends the start again.
- Each connection is closed properly (the printer accepts only about five at once, shared with Elegoo's app and slicers), and the status is read at most every 8 seconds.

To report: turn on the debug log in **Settings** (the gear in the header), send one plate, then use **Feedback** > **Report a problem** and add the log. Say which firmware the printer runs. Not known yet, and the log will tell: which network port the printer takes uploads on (Farm Send tries 80, then 3030), and how it reports a finished print.

## Settings and the debug log

The gear in the header opens **Settings**: whether the panel opens when OrcaSlicer starts, and the **debug log**.

The debug log records what Farm Send asks each printer and what the printer answers, plus state changes, sends and errors, so a problem can be traced. It is off until you switch it on, and it switches itself off after 24 hours. It keeps two files of at most 1 MB each (`farm_send_debug.log` in the plugin's storage folder, readable only by your account), and **Show log** in Settings shows the newest lines to copy.

It is meant to be pasted into a public issue, so before anything is written it is cleaned:
- Access codes, API keys, passwords, tokens, device serials and board ids, network names and MAC addresses are removed.
- Printer names and addresses become P1, P2, ... (Settings shows which is which; that list is never written to the log). Other IP addresses and local host names are replaced too.
- File, part, item, folder and toolhead names can carry a customer's name, so each becomes a short code such as `<file-3fa2c1.gcode>`, the same every time on your computer, so lines about one file can still be matched. The codes are salted per install, so a guessed name cannot be checked against them.
- What printers send is passed through a list of fields known to be safe (states, codes, numbers, temperatures, versions); any other text is replaced by its length.
- Your home folder in a path becomes `~`.

Nothing is sent anywhere: you copy it yourself. Read it before you post it.

## Install

1. Install it one of two ways (only one copy can be active, see the note below):
   - **From OrcaSlicer's Plugin Hub** (needs a free Orca Cloud account): ☰ menu (next to File) > **Plugins** > **Install plugin**. OrcaSlicer opens the Plugin Hub in your browser; search **farm send** and subscribe to the one result.
   - **From a file** (no account): download `farm_send_any.py` from the [latest release](https://github.com/mlugo-apx/orca-farm-send/releases/latest). In OrcaSlicer: ☰ menu > **Plugins** > the small arrow beside **Install plugin** > **Install local plugin**, then pick the file.
2. Tick **Activate**. OrcaSlicer asks once for: read access to its own temp G-code folder, permission to start threads, and network access to each saved printer address. Answering No stops the plugin from loading.
3. Expand the row and click the run arrow. The panel docks to the right of the 3D view.
4. The **+** in the header offers **Import from presets**, which pulls printers from the printer presets OrcaSlicer has loaded (address and access code), and **Add by address**, which adds one by hand; **Test connection** fills in the model. On a printer card, the circular arrow asks that printer for its status now, and the pencil edits its name, address or access code, or removes it.

To load a newer build into a running OrcaSlicer: Plugins > **Refresh**, untick and tick Farm Send, then run it. When a newer version has been installed than the one the window is running, an orange "↻ 0.3.x" label replaces the version next to the panel title; click it (or hover over it) for these steps.

From then on the panel opens by itself when OrcaSlicer starts. It opens once per session, so closing it keeps it closed. Untick **Open this panel when OrcaSlicer starts** in **Settings** (the gear) to open it only from the Plugins dialog.
After adding a printer, OrcaSlicer asks for network access to it the next time the plugin loads.

If you install both the Plugin Hub copy and a local file copy, only one can be active at a time; OrcaSlicer reports a "capability collision" for the second. Each copy keeps its own printer list.

## Permissions and privacy

- **Network**: only the printer addresses you save. The plugin contacts nothing else: no cloud, no telemetry, no update check.
- **Files**: read access to OrcaSlicer's temp G-code folder, to copy each slice. Everything it writes stays in its own storage folder.
- **Presets**: the panel reads which printer, process and filament presets are selected, and **Import** reads your own printer presets (name, model, nozzle size, address and API key) to offer them as printers. OrcaSlicer has no permission prompt for reading presets, so nothing asks you; nothing read this way leaves your computer except to reach the printer itself.
- **Access codes and API keys are never saved by Farm Send.** They are read from your OrcaSlicer printer presets into memory, where OrcaSlicer already keeps them for its own Send. A code typed in a printer's edit form lasts until OrcaSlicer closes; to keep one, put it in that printer's preset (several printers sharing one preset each need their code typed once per session). The printer list in `<OrcaSlicer config>/orca_plugins/plugin_data/farm_send/farm_send_printers.json` holds names and addresses only.
- Printers are reached over plain HTTP, MQTT and websocket on your local network, as the vendors' own slicers do. Use it on a network you trust.
- **Debug log**: off unless you switch it on in Settings; cleaned of codes, addresses and names before anything is written; never sent anywhere. See [Settings and the debug log](#settings-and-the-debug-log).

## Maintenance

<img src="docs/maintenance.png" alt="Maintenance tab in 0.6.10: the Tasks table with each printer's print hours, next task and failed prints in the last 30 days, above the Stored table and Clean up" width="400"> <img src="docs/maintenance-dialog.png" alt="CC2-1 maintenance dialog: 1750 h 48 min print hours, six tasks with when each is due and a Done button, prints in the last 30 days, and Edit, History and Close" width="322">

The **Maintenance** tab (next to **Printers**, with a count when something is due, orange for soon and red for overdue) holds the **Tasks** box and the **Stored** box. Tasks has one row per printer: print hours, how many tasks are waiting ("4 soon", "2 due" or "ok"), when the soonest falls due ("in 1.8 d" or "3 d late") and failed prints. Hover a row to see which tasks; **click the row** to open the printer, mark tasks **Done** and edit it:

- **Print hours.** A Snapmaker U1 reports its lifetime print time itself (Moonraker's job totals). A Centauri Carbon 2 keeps its total only on the Device Info screen, which is not reachable over the network: enter that figure once (hours and minutes), and Farm Send adds every print in the printer's history that ends after it, whoever started it. The CC2 keeps only its last 50 prints, so a gap of more than about 50 prints with no OrcaSlicer open loses some; correct it by entering the screen's figure again. Any other printer adds the prints Farm Send saw end. Hours are read every 10 minutes while the panel is open.
- **Tasks.** One list per printer model: editing a CC2's tasks changes them on every CC2 (each printer keeps its own hours and done times). Untick a task under Edit to switch it off without losing it. **Add a task** offers common tasks for the printer's model (from the maker's wiki where there is one: Snapmaker U1, Centauri Carbon 2, Centauri Carbon; a general list for other Klipper printers), or a custom one. Each task is due after its print hours, its days, or whichever comes first. **Done** starts the count again from now. A due task shows a reminder in OrcaSlicer that stays until closed, once per task until it is marked done. Defaults come from the makers' guides (calendar intervals); print-hour intervals are yours to set.

- **History.** Each Done is kept with its date and print hours; **History** lists them, newest first.
- **Print results.** When the print on the bed was stopped or cancelled, **Bed cleared** asks why: the print failed, my mistake, or another reason (leave it empty if not sure). A printer cannot tell these apart itself. Only a failed print, or an error the printer reports, counts against the printer. The Tasks table's **Failed 30 d** column shows failed prints of the last 30 days out of those that finished or failed (amber from 10%), and the printer's window lists all of them. Counted for every print cleared with Bed cleared, whoever started it.

Kept in `farm_send_maintenance.json` in the plugin's storage folder, shared by every OrcaSlicer window.

## Event log

<img src="docs/listing/history-and-event-log.png" alt="Print history next to the Event log: per-printer counts of started, finished, failed and not-printer prints with the finish rate, the day's awning clip prints with how they ended and why, and the Event log's bed cleared, cancelled, stopped early and started entries" width="764">

**Event log** at the bottom of the panel lists what happened at the printers, newest first: prints started or uploaded from the panel, pauses with their reason, resumes, errors, finished, cancelled and stopped prints, **Bed cleared** (with the reason you gave) and maintenance due. Unlike Print history it includes prints started at the printer, as long as an OrcaSlicer window with the panel open saw them. Menus show one printer, or only pauses and errors, finished prints and so on; **Copy as CSV** copies what is shown. It is kept in `farm_send_events.json` in the plugin's storage folder (newest 2000 entries, 180 days), shared by every OrcaSlicer window; an event two windows both saw is kept once. It holds printer and part names and stays on your computer. While the debug log is on, every Event log entry is also written there with the names hidden, so a problem report shows what happened alongside the printer traffic.

## Print history

**Print history** at the bottom of the panel lists every print started from the panel: the item, the printer, when, how many parts, how long it took and how it ended (finished, cancelled, error, or stopped early), plus the good-parts count if you entered one at **Bed cleared**, and each pause with its reason and how long the print waited. A table counts, per printer, started, finished, failed and "not printer" prints (stopped by your own mistake or another reason, as told at **Bed cleared**) the share that finished out of finished and failed, and how many times prints paused; each print names its reason; a menu shows one printer's prints only; entries are grouped by day. **Copy as CSV** puts the list on the clipboard for a spreadsheet. It is kept in `farm_send_runs.json` in the plugin's storage folder, newest 2000 prints. Prints started at the printer are not recorded, and an ending is only noticed while the panel is open.

## Reporting a problem or requesting an enhancement

Open an issue at https://github.com/mlugo-apx/orca-farm-send/issues and pick the form that fits. For an enhancement, describe what you want to do and how you do it today. For a problem, click **Feedback** at the bottom of the panel and then **Report a problem** first: it collects the plugin version, your system, and each printer's model and state, ready to paste. Printer names, addresses and access codes are left out; messages can include file names, so read it before posting. Add your OrcaSlicer version, the printer's firmware version, what you clicked, and the exact message shown. For a problem that comes back, switch on the [debug log](#settings-and-the-debug-log), make it happen again, and add the log.

## Develop

```
python3 tests/test_farm.py            # tests against in-process fake printers
python3 tests/hardware_check.py       # read-only check of your real printers
python3 tests/hardware_check.py --upload "U1 #2"   # 1 KB upload, list, delete. Never prints.
./install.sh                          # rebuild and copy over the installed plugin
```

`src/core.py` holds the printer protocols, `src/app.py` the logic, `src/panel.html` the UI, `src/shell.py` the OrcaSlicer glue.
`build.py` bundles them into the single file OrcaSlicer requires.

## How it works

- **Capture**: OrcaSlicer fires a `GCodeExportFinished` lifecycle event after each slice with the path of the plate's temp G-code. No preset or post-processing change is needed. Post-processing scripts are therefore not applied; the panel warns when the preset has any.
- **CC2**: chunked HTTP `PUT /upload` with an MD5 header, then MQTT on port 1883 (register, status `1002`, start `1020`). One client id per printer is reused, because the printer has only a few client slots and holds each for about a minute. Every OrcaSlicer window of one user shares that id and takes turns through a lock file in the plugin storage folder, so several windows together use one slot.
- **Snapmaker U1**: `/server/files/upload` with `print=false`, then `server.files.start_local_print` over the websocket with `bed_level`, `flow_calibrate` and `time_lapse_camera` options. That method does not exist over HTTP. A plain Moonraker start carries no options, and the U1 then skips auto bed leveling. Stock OrcaSlicer's U1 start G-code tries `SET_PRINT_AUTO_BED_LEVELING`, which firmware 2.1.2 rejects as unknown.
- **Other Moonraker printers**: fall back to `/printer/print/start`.
- The plate box and the confirmation show the toolhead, color and grams the G-code uses, and what the printer reports as loaded in that toolhead.

## What has been verified, and how

Tested 2026-11-18 to 22 on OrcaSlicer 2.5.1 and 2.5.2 (Linux) with two Centauri Carbon 2s (called "CC1" and "CC2" in the older rows, "CC2-1" and "CC2-2" now) and three Snapmaker U1s.

The first in-app checks ran in an OrcaSlicer instance on a hidden virtual display (Xvfb), started through the desktop launcher. Since 2026-11-20 they run in a visible OrcaSlicer window.

| What | How it was verified |
|---|---|
| Status, all 5 printers | Real printers |
| Upload, list, delete on U1 #1, #2, #3 | Real printers, during a print, print unaffected |
| Upload-and-print refused on a busy U1 | Real printer: file uploaded, not started |
| Cross-model block | Real sliced G-code, refused before any network call |
| One CC2 slot shared by all windows | Real CC1 and CC2: 8 processes at once, 96 requests, no errors, one client id per printer |
| Refresh one printer and Refresh all, finish time, last-checked time | Clicked inside OrcaSlicer 2.5.1 against all five real printers |
| Notices for finished, cancelled, stopped | Real printers with the panel open: the print history holds 3 finished, 1 cancelled and 5 stopped endings read from real U1s and CC2s; a CC2 stopped at 42% showed "stopped printing ... at 42%" on its card (2026-11-21). Paused and error notices: fake printers only |
| Plates per printer type, grouped printer list, expandable busy rows, presets dialog, Bed cleared | Clicked inside OrcaSlicer 2.5.1 against all five real printers |
| Stored-file counts, cleanup rule and confirmation dialog | Real printers: counts and rule previews on all five; dialogs opened inside OrcaSlicer 2.5.1 and cancelled |
| Cleanup deleting files | Fake printers (250-file CC2, kept-file case). Real CC2: paging and batch delete proven with probe files only. No real user file has been deleted |
| Time left on a U1 | Real U1s: 4h55m shown 44 minutes into a 5h14m job (was 11 to 12 hours) |
| CC2 slot leak fixed | Real CC2: 40 polls in 65 s, second client still connects |
| Install, activate, panel, Import, live cards | Inside OrcaSlicer 2.5.1 |
| Slice capture event | Inside OrcaSlicer 2.5.1: event received with the temp path |
| CC2 upload, list, delete | Real CC1 and CC2 (2026-11-19) |
| First Centauri Carbon: status, upload and start | Tested by a user on their own printer, who confirmed it works (December 2026) |
| Upload and start on U1 #1 and #2, single and batch | Real printers, 2026-11-19, 24-clip plate in white on toolhead 2 |
| U1 start with bed leveling option | Real printers: leveling flag on, and the printer's "does not do auto-leveling" message no longer appears |
| Start print on CC2, with bed leveling | Real CC1 and CC2 from the panel inside OrcaSlicer: 25-layer test tile completed on both (2026-11-19) |
| Slice capture, copy and plate display | Inside OrcaSlicer 2.5.1 |
| Slice for U1, switch presets, slice for CC2, both plates kept | Inside OrcaSlicer 2.5.1 |
| "Use presets" switching printer, filament slots and process, both directions | Inside OrcaSlicer 2.5.1 |
| Select all available, grouped confirmation | Inside OrcaSlicer 2.5.1, cancelled before sending |
| CC2 prints from the roll the slicer names | Real CC2-1 and CC2-2: started with filament 1 sent to roll 1, both switched from roll 2 to roll 1 before the first layer (2026-11-20) |
| U1 time-lapse clean-up | Real U1-1 (2026-11-21): one recording removed through Snapmaker's camera service, its video, picture and cover gone. The 0.3.9 to 0.3.12 file-by-file removal failed on every U1 with HTTP 405 |
| CC2 time-lapse clean-up | Real CC2-1: 24 recordings down to 21, G-code untouched (2026-11-21) |
| CC2 frames end at the layer count | Real CC2-1: frames 0 to 41 of a 37-layer print removed in one request; asking the printer to export it afterwards made no video (2026-11-21) |
| Part count (printer skips the other parts) | Real U1-2: Left_Vertical_Clip plate of 28, 2 kept, 26 skipped, finished |
| Library send, "Print from roll" on a CC2 | Real CC2-1 (2026-11-21): a 10 mm cube sliced for roll 1 printed from roll 2; the printer switched to roll 2 before layer 1 and the card said "from roll 2" |
| CC2 layer counts kept for clean-up | Real: the storage folder holds counts for 20 and 26 recordings on the two CC2s |
| Slice for a printer outside the farm is ignored | Inside OrcaSlicer 2.5.1 (0.3.15): a cube sliced for an Anycubic Kobra 2 Max left no plate row, no "Slicing..." and no kept copy |
| Order split and start | Real, inside OrcaSlicer 2.5.2 (2026-11-22): an order of 110 clips with kept plates for both printer types; Print next planned 15 on each CC2 and 21 on each U1, and all five uploaded and started |
| Orders after the first round | Real, on all five printers (reported by the user, 2026-11-27): finished prints showed Bed cleared, the good-part counts went in, and Print next carried on |
| Card notes kept and cleared | Real, OrcaSlicer 2.5.2 (2026-11-27): U1-2's "finished" note was still on its card after a plugin reload (0.4.2), cut with "..." on one line; Bed cleared on four printers removed each note and its saved copy |
| Newer-version pill and Stored table | Inside OrcaSlicer 2.5.2 (2026-11-21): a window on an older build showed the orange pill after 0.3.19 was installed, clicking it opened the reload steps, and after the reload the Stored box showed as a table |

### Checked only against the test printers

These pass the automated tests, which use stand-in printers, but have not been seen working on a real printer or in real use:

- **Automatic daily G-code clean-up**, and G-code clean-up deleting real files (only probe files have been deleted on a real CC2; U1 file delete is proven).
- **Paused and error notices.** The U1 runout reason was read from a real U1-2 runout (2026-12-02, exception 523/1/0); tangles, camera checks and every CC2 code come from the firmware and ElegooSlicer tables, not from a real pause.
- **Clean-up guards**: a busy CC2 refusing video clean-up, and a U1 keeping the recording of the print that is running.
- **Maintenance reminders** (0.5.8): the U1 total and CC2 history reads were checked against the real printers by hand (2026-12-03); the reminders and counting have run only against the stand-in printers.
- **Multi-color CC2 jobs** (several rolls in one print) and **Windows / macOS**.
- **Sliced plates surviving a plugin reload** (0.3.22) inside OrcaSlicer itself: proven by tests; the window-id part relies on OrcaSlicer keeping Python running across a reload, read from its source.

The U1 time-lapse clean-up shipped in 0.3.9 to 0.3.12 passed its tests and failed on every real U1, because the stand-in printer allowed what the real one refuses. The stand-in now refuses it too, but treat this list as untested until it moves into the table above.
