# Changelog

## 0.6.13

Fixes found while planning the print queue; each could make Farm Send's records wrong in a rare case.

- **An order counts the parts the printer actually kept.** When a Snapmaker U1 was told to print only some parts of an order plate, a status read in any window could record the plate at the planned number before the printer said how many it kept, and the real count was then ignored. The plate now waits for the sending window's count.
- **A damaged or unreadable "clear the bed first" file can no longer make a bed look clear.** It loaded as empty, and the next save wrote the empty copy over it. Now every printer reads "clear the bed first" until you click Bed cleared, and nothing is written over a file that cannot be read.
- **An unreadable start record refuses the start instead of being written over.** That record keeps two OrcaSlicer windows from starting on one printer at once; writing over it could lose another window's start in progress.
- **An order can't be deleted while one of its plates is being started** on a printer. Before, the start then confirmed into an order that no longer existed.
- **Sending to a busy Centauri Carbon 2 says why before uploading.** It takes files only when idle; before, the whole file went up and the printer answered a bare "HTTP 400".
- **Print history gets a print before it is started**, so a crash at that moment can't leave a print unrecorded. A start the printer refuses removes it again.
- **A Bed cleared answer that can't be saved to the maintenance record is reported** (the file busy in another window or unreadable), instead of being dropped without a word. The same for copying a task list to another printer of the model.
- **After Bed cleared, an idle printer just says "Idle".** A Snapmaker U1 said "Idle (last print complete)" until its finish screen was tapped, while a Centauri Carbon 2 never says it, so the same state read differently from printer to printer.
- **Counted print hours say how they are counted.** A printer whose hours Farm Send counts from a figure you entered (Centauri Carbon 2, Centauri Carbon) counts each print from start to end, heating and leveling included, so after a few weeks it runs a little ahead of the printer's own screen (about 15 minutes a print on a CC2). Its maintenance window now says so and suggests re-entering the screen's figure under Edit now and then.

## 0.6.12

- **Maintenance tab: a cleaner Tasks table.** Each printer's row now shows how many tasks are waiting ("4 soon" in orange, "2 due" in red, "ok") and when the soonest one falls due ("in 1.8 d", or "3 d late"). Hover a row to see which tasks they are; click anywhere on the row to open the printer and mark them Done (×, Esc or a click outside closes it).
- **Fixed: a long task name pushed the Failed column and the Open button off the side of the panel**, so there was no visible way to mark tasks done. The table now always fits the panel.

## 0.6.11

- **Fixed: a Centauri Carbon 2 card said "0m left" and "done" at the current time while the printer was still heating and leveling.** The CC2 reports 0 seconds left at that stage. Until a print is nearly done, Farm Send now uses the slicer's print time from the file name instead (the U1 cards already use the slicer's estimate), or shows no time rather than a wrong one.
- **Centauri Carbon (the first model) is no longer marked experimental.** A user tested it on their own printer and confirmed it works. The Add dialog lists it as "Elegoo Centauri Carbon", the note under it says what it does and doesn't do yet, and the "experimental" tag on its card is gone.

## 0.6.10

- **Sliced plates say when they are repeats.** A plate you have sent before and never kept says **Sent 8 times before and not in the library**, next to its Save button. A plate with the same name as a library plate for that printer type says **In the library as ...** with **Show it**, which opens the Library on that plate, so next time it can go from there without slicing. Names match loosely (case, spaces, underscores and the file extension don't count) but version numbers do, so v3.2 and v3.3 stay apart. Plates saved from now on also remember the name they were sliced under, to match later slices of the same part whatever you named it in the library.

## 0.6.9

- **Bed cleared asks why a Centauri Carbon 2 print stopped, also after OrcaSlicer restarts.** The CC2 only reports a print that ran to the end, so Farm Send knew a print was stopped only from watching it stop, and forgot that when OrcaSlicer closed. After a restart, Bed cleared on a CC2 cleared without asking "Why?", and a stopped print was left without a reason in Print history. It now also checks Print history, which every window shares and which is kept across restarts. The U1 reports a cancelled print itself and already asked.

## 0.6.8

- **The debug log keeps only reasons Farm Send wrote itself.** 0.6.7 hid printer messages it recognized by their shape. Now a reason or status is written to the debug log only when it is Farm Send's own wording ("toolhead 2 (PETG) ran out of filament", a CC2 error from its table, "Idle (last print complete)", your Bed cleared answer); anything else, including any kind of printer message added later, is written as "printer text (N chars)", plus the U1's error numbers. Numbers in a reason are now taken from the printer only as numbers, never as its text. The Event log and the card still show the full message.

## 0.6.7

- **History is now called Event log.** The footer read **History · Print history**, and the two were easy to mix up. **Event log** is the timeline of everything that happened at the printers; **Print history** is one row per print with how it ended. Same list, same file, nothing lost.
- **Event log entries go into the debug log too.** While the debug log is on, every Event log entry (started, paused with its reason, error, finished, Bed cleared, maintenance due...) is also written there, in order with the printer traffic around it. Names are hidden as usual: printers show as P1, P2..., files as short codes, and part names are left out.
- **Printer wording stays out of the debug log.** Reasons Farm Send words itself ("toolhead 2 ran out of filament", a CC2 error code, your Bed cleared choice) are written as they are. Text the printer itself sent, such as an unknown U1 error or a Klipper error message, is written only as its length and error numbers, because it can name a macro, file or folder. The Event log and the card still show the full message.

## 0.6.6

- **"Clear the bed first" can no longer be lost.** The flag that holds a printer until you click **Bed cleared** was saved without a lock. When a status read and a send in one OrcaSlicer window, or two windows, saved at the same moment, one could write back an older copy and wipe the other's flag, and Farm Send could then start a print on a bed that still held parts. Found through a test that failed once; in a stress test about half of the flags written at the same time were lost. Changes are now made under a lock on the file as it is at that moment. The same fix covers each printer's last-job record and last cleanup time.
- **Close a popup from the top.** Every popup now has a **×** in its top corner that stays in place while you scroll, so long lists such as the Event log and Print history no longer need scrolling to the bottom to close. **Escape** closes a popup too.
- **Print history keeps every entry when two windows write at once.** Every window records endings and, since 0.6.4, pauses; one window's older copy could overwrite another's entry. It is now written under the same kind of lock.

## 0.6.5

- **A finished print no longer shows "99%".** The card's alert band and History showed how far the print was for every alert, and the last read before a print ends is often 99%, so a finished print looked stuck at 99%. The percent now shows only for pauses, errors and prints that stopped early.

## 0.6.4

- **Clearer printer alerts.** OrcaSlicer's notices lead with the printer and a short part name ("U1-2 paused · nicolle_clip · 62%"), then the reason and what to do: "Toolhead 2 (PETG) ran out of filament. Load filament, then resume on the printer." A pause is orange (the printer waits for you), errors stay red, finished, cancelled and resumed fade. The "Farm Send:" prefix is gone from them. **Show printer** in the notice opens the panel on that printer's card.
- **Alert band on the card.** The card shows the same alert as a colored band: what happened, the part, how far the print was, when, how long a paused printer has waited, and what to do. It goes when the printer moves on, as before.
- **History.** A new **History** list at the bottom of the panel keeps what happened at every printer: starts and uploads from the panel, pauses with their reason, resumes, errors, finished, cancelled and stopped prints, Bed cleared and maintenance due, including prints started at the printer. Filter by printer or kind, copy as CSV. Shared by every OrcaSlicer window, an event seen by two windows is kept once.
- **Pauses in Print history.** Each print lists its pauses, their reasons and how long it waited; the table counts pauses per printer.

## 0.6.3

- **Snapmaker progress matches the printer's screen.** A Snapmaker card showed 1% as soon as a print was sent, while the printer still said 0%: Farm Send used the share of the file the printer had read, and the file's start is read before heating. It now shows the slicer's progress the printer's screen shows, and works out the time left from it. A printer that does not report it keeps the old figure. Centauri Carbon cards already showed the printer's own figure.

## 0.6.2

- **Print from roll for every color.** On a Centauri Carbon 2, the send dialog (card or Library) now has one roll choice per color of the plate, so a black and white plate sliced for rolls 1 and 2 can print from rolls 3 and 4, or any other combination. Several colors can share a roll, so a plate with more colors than the printer has rolls can print: each color numbered past the last roll needs a roll picked. The roll list comes from the rolls the printer reports. The material is checked in every roll used; the color only for colors left as sliced.
- **Print from toolhead for every color.** A Snapmaker U1 gets the same: one toolhead choice per color, on the card's Upload and print and in the Library send (which only offered it for one-color plates). Filaments 1 to 4 can be moved, since the printer's start map has four rows.
- **Restore cleared plates.** After **Clear** on a printer type, **Restore** beside it brings the plates back, read again from OrcaSlicer's own sliced file. Before, a cleared plate came back only by changing the model, because clicking Slice on an unchanged plate does not slice again. It works until the plate is changed or sliced again, or the project is closed.
- **Remove one plate.** With several plates held for a printer type, each plate's row has an **×** that removes only that plate; the footer button reads **Clear all (N)**. No confirm: **Restore** brings removed plates back. When the removed plate was the one the cards send, they send the newest plate left.
- **Buttons look like buttons.** The small in-panel buttons (Clear, Edit presets, Select all, Open and the others) now show their outline at rest instead of only under the cursor. Clear is outlined in red.

## 0.6.1

- **Print from roll on the card.** A printer card's **Upload and print** dialog now offers **Print from roll** for a one-filament plate on a Centauri Carbon 2, as the Library send already did. The printer switches to the roll picked before the first layer. The material in that roll is checked; its color is not, because picking the roll is picking the color.

## 0.6.0

- **Why a print stopped.** The printer reports a failed print and a print you stopped by mistake the same way. Now, when the print on the bed was stopped or cancelled, **Bed cleared** asks why: **The print failed**, **My mistake** or **Other reason** (or leave it empty: not known). Only a failed print counts against the printer; an error the printer reports itself counts as failed without asking. It works for every print you clear, whoever started it.
- **Failed prints per printer.** The Maintenance tab's Tasks table has a **Failed 30 d** column: failed prints of the last 30 days out of those that finished or failed, in amber from 10%. Each printer's maintenance window lists its last 30 days (finished, failed, my mistake, other reason, not known). Print history splits its "Not" column into **Failed** and **Not printer**, names the reason on each print and in the CSV copy.
- **Maintenance history.** Each **Done** is kept with its date and the printer's print hours at the time. **History** in a printer's maintenance window lists them, newest first.

## 0.5.9

- **Switch a maintenance task off.** Each task has a tick box under Edit. A task switched off never falls due and gives no reminder; it stays in the list, greyed out, so it can be switched back on. Switched back on, it counts from that moment.
- **Common tasks for each printer.** Edit > Add a task offers a list of common maintenance tasks for the printer's model, or a custom task. Snapmaker U1: the core components guide plus PEI deep clean, nozzle cold pull and extruder maintenance. Centauri Carbon 2: Elegoo's maintenance guide plus nozzle wiper and purge chute, extruder gear wear, nozzle clogs and bed level. The first Centauri Carbon now gets its own list from Elegoo's routine maintenance page (it had the CC2's), and other Klipper printers a general list instead of the U1's.
- **One task list per printer model.** Editing the tasks of one Centauri Carbon 2 changes them on every Centauri Carbon 2, and likewise for the Snapmaker U1s. Print hours, where they come from, and when each task was last done stay each printer's own. A printer added later takes its model's list.

## 0.5.8

- **Maintenance.** The panel now has two tabs: **Printers** (plates and printer cards) and **Maintenance** (a Tasks box and the Stored box). The Maintenance tab shows a red count when tasks are due. The Tasks box shows each printer's print hours and the next task due. **Open** a printer to set where its hours come from and to edit its tasks. Each task is due after a number of print hours, a number of days, or whichever comes first; **Done** starts its count again. When a task falls due, OrcaSlicer shows a reminder that stays until it is closed, once per task until it is marked done.
- **Print hours.** A Snapmaker U1 reports its own lifetime print time, which is used as it is. A Centauri Carbon 2 does not report its total over the network (it is only on its Device Info screen), so you enter that figure once and Farm Send adds every print in the printer's history after it, including prints started at the screen or from another slicer. Any printer can also be counted from a starting figure instead.
- Default tasks come from the makers' guides: Snapmaker's U1 core components maintenance guide (shafts, carbon rod and belts monthly, lead screws and steel pins quarterly, pogo pins every 4 to 6 months) and Elegoo's Centauri Carbon 2 maintenance guide (PEI plate, X/Y and Z shafts, lead screw, gear box, belts, auto-feeding module), at the 3 months Elegoo gives for the Centauri Carbon. Both give calendar intervals only, so print-hour intervals start empty for you to set.

## 0.5.7

- **A pause says why.** When a printer pauses, the OrcaSlicer notice and the printer card now give the reason the printer reports: "U1-2 paused clip_deckrail: toolhead 2 ran out of filament", "filament tangled on toolhead 3", "camera saw spaghetti", or on a Centauri Carbon 2 "filament ran out (CANVAS) (code 1211)" and "toolhead front cover detached (code 707)". A pause made by hand gives no reason. The CC2's codes come from ElegooSlicer's own table, the Snapmaker U1's from Snapmaker's published U1 firmware; both are listed in `docs/printer-error-codes.md`. A code not in the table shows as its number.
- **A resume is told too.** OrcaSlicer gives plugins no way to take a notice back, so the red pause notice stayed up after the printer was printing again. Now a short "resumed" notice follows it (it fades on its own), and the card's pause note clears as before.
- A CC2 idle with a warning reads "Idle (warning: filament ran out (code 109))" instead of a bare number, and a new code while printing is named the same way.

## 0.5.6

- **A wrong color stops Upload and print until you confirm it.** When a printer holds the right material in a clearly different color than the plate was sliced with, Upload and print of a sliced plate no longer starts it: the dialog lists the printers and their loaded color, and Start print waits for **Print in the loaded color anyway**. Snapmaker U1s and Centauri Carbon 2s alike.
- Library sends now compare a Centauri Carbon 2's roll colors too (before, only a Snapmaker's toolheads), with the same confirm. A CC2's roll colors are the ones set on the printer's screen: keep them matching what is loaded, or the check asks for a confirm that is not needed.

## 0.5.5

- **Each printer card picks its own plate.** When several plates are sliced for one printer type, every card shows plate buttons (1, 2, ...), and its Upload and Upload and print send that plate. Upload to all and Upload and print on all send each selected printer the plate on its card, so plate 1 to CC2-1 and plate 2 to CC2-2 is one send. Ticking a plate in the Plates list sets every card of that type back to it. A card keeps its plate number when that plate is sliced again, and follows OrcaSlicer's renumbering when a plate is deleted.
- **Spread plates.** With two or more printers selected, Spread plates gives plate 1 to the first, plate 2 to the next, and so on. A printer whose nozzle, loaded material or loaded color does not suit a plate gets the next plate that suits it, or is skipped and named beside the button.
- **A printer without the plate's filament says so.** The card warns, before anything is clicked, when the roll or toolhead its plate prints from is empty or holds a different material or color. An upload only onto such a printer reads "Uploaded ..., not started: ..." in amber instead of a plain "Uploaded".

## 0.5.4

- **Printer access codes and API keys are no longer saved to disk.** Farm Send reads them from your OrcaSlicer printer presets (the code OrcaSlicer's own Send uses) into memory when the panel opens, and again about every 30 s, so a code changed in a preset is picked up without a restart. A code typed in a printer's edit form is used until OrcaSlicer closes; for one that should last, put it in that printer's preset. Codes saved by earlier versions are removed from the storage folder the first time the panel runs. The panel's page never receives a code: the edit form says where the one in use comes from (your preset, or typed this session) and keeps it when the field is left empty.

## 0.5.3

- Printer access codes and API keys are kept in a file of their own (`farm_send_printers_secrets.json`, owner-only) instead of inside the printer list, and they never reach the panel's page: the edit form shows "saved" and keeps the code when the field is left empty; typing a new one replaces it. A printer list saved by an earlier version is moved over on its next save; while another OrcaSlicer window still runs an older Farm Send, the codes stay in the list as well, so that window can still reach the printers.

## 0.5.2

- **Fix:** an OrcaSlicer window left idle for half a day no longer loses its sliced plates when another window starts. The plates' folder was only marked in use when the whole panel refreshed, so a window opened later took it for abandoned and removed it.
- **Fix: a print can no longer start onto a bed that holds a print Farm Send never saw** (Snapmaker U1 and Centauri Carbon 2). The printer's own job number is noted when its bed is cleared; if another job ran since (started at the printer, from another slicer, or while no panel was open), the card asks for Bed cleared again and a start is refused. On a Centauri Carbon 2 the job number is the running print's, or the newest entry of its print history (checked on two printers, also after a power cycle).
- **Fix: a Bed cleared in one OrcaSlicer window now takes the "finished" note off the cards in every window.** Before, the other windows kept showing it.
- **Fix: no second print on a printer while a start is on its way.** A start is noted in the storage folder that every OrcaSlicer window shares before the request goes out; another window or a second click is refused until the printer reports printing. When a start's answer is lost, Farm Send says the print may have started and starts nothing else there until the printer reports printing that file, or for 10 minutes. A start the printer refuses, or one whose connection never opened, frees the printer at once. On a Centauri Carbon 2, a print started and then cancelled before Farm Send sees it running also keeps the printer blocked for those 10 minutes; a Snapmaker U1 shows the job in its history, so it is settled at the next status read.
- **Fix: orders no longer plan the same parts twice.** Parts count as printing from the moment a plate is started (before the upload and before a Snapmaker confirms skipped parts), shared between windows; a plan made before another window started parts is refused with "plan it again" A start that may have happened keeps its parts until the printer shows whether it is printing that file.
- A roll or toolhead labelled with a variant (CF, GF, HF, PRO, SILK, MATTE, WOOD, MARBLE, GLOW, TRANSLUCENT) is not used for a plate whose filament preset does not name it, e.g. a PETG-CF roll for a RAPID PETG plate.
- The Snapmaker U1's nozzle size is read from the printer when its preset has none, so the nozzle check runs there too; the send dialogs say when a nozzle size is unknown.
- Library plates are saved through a temporary file of their own.
- **Fix:** a Centauri Carbon 2 roll that is empty (the printer keeps its material and colour label) now shows as empty and a plate is not started from it. Before, every roll counted as loaded.
- **Fix:** shared files (printers, orders, print history, bed and card notes) are saved through a temporary file of their own, so two OrcaSlicer windows saving at the same moment can no longer swap half-written files. A file that is damaged is kept aside (`<name>.damaged-<time>`) and the panel says so; a file that exists but cannot be read is never saved over with an empty one.
- The send confirmation says when a printer reports nothing loaded, or a plate's G-code lists no filament: the material check cannot run there, and before it passed silently.
- Filament weights show two decimals (122.65 g), as OrcaSlicer shows them.
- **Fix:** sliced plates are numbered as OrcaSlicer shows them. The number came from OrcaSlicer's temporary file name, which counts every plate made in the session, so after a plate was added and removed, plates 1 and 2 showed as 2 and 3. Plates held with the old numbers are replaced by the next slice of that printer type, and deleting a plate in OrcaSlicer drops its slice and numbers the plates after it one lower.
- **Fix:** Upload and print of a sliced plate now refuses to start on a printer that reports a different material loaded in a roll or toolhead the plate prints from (a PLA plate on Centauri Carbon 2s holding PETG started before; library and order sends already refused). The send confirmation lists such printers in its warning box, offers Upload only, and leaves out Start print when no printer could start.
- The link at the bottom of the panel is now **Feedback**: it says where to suggest something or comment (the Farm Send page in Orca Cloud) and leads to **Report a problem** as before.
- The loaded-roll check in the send confirmation starts with a capital ("Roll 1 has") when it is shown without the printer's name.


## 0.5.1

- Send confirmation: the expected finish time has its own **Done** row instead of breaking across lines at the end of the Print row; the file size is left out there; the printer and gram total only shows when two or more printers are sent; a Centauri Carbon 2 plate says **Roll 1** (it has rolls, not toolheads), also in the library and plate rows and the loaded-roll check; a single printer's name is not repeated in front of that check.

## 0.5.0

A visual refresh after a design review; nothing about sending or printing changed.

- Header on one line: refresh, **+** (Import from presets / Add by address) and the Settings gear as icons.
- Buttons: the in-panel text links (Clear, Edit presets, Select all available, Unselect all, Toolhead names, Expand/Collapse all folders, Details) are now quiet buttons with a proper click area; every button is at least 24 px tall and shows a focus outline for keyboard use. Clean up has a red outline; the solid red stays in its confirm.
- Status tags (Idle, Printing, Finished...) are a soft tint without a border, so they never look like buttons. Coloured text is lighter on a dark theme (darker on a light one) so it is easier to read.
- Plates, Library, Orders and G-code / Videos switch as a neutral segmented control; the accent colour now only marks the main action.
- Printer cards: **Bed cleared** is the main button on a finished card; a printer with no plate for its type shows the reason instead of greyed-out buttons; a free printer no longer repeats "Idle" in a tag.
- Send confirmation: warnings first, the plate's facts as rows with the expected finish time, printers as name tags (address on hover), and a total of printers and grams.
- Print history: grouped by day, each result as a coloured tag, a table per printer with the share of prints that finished, a menu to show one printer, and clean names for older entries ("part.stl_2" shown as "part").
- The update notice and "Debug log on" are small buttons. "Report a problem or request an enhancement" is now "Report a problem".

## 0.4.2

- The note on a printer card ("U1-1 finished ...", "cancelled", "paused") survives a plugin reload and an OrcaSlicer restart. It is kept in `farm_send_notices.json` in the plugin's storage folder and still leaves the card at Bed cleared or when the printer moves on.

## 0.4.1

- Printer cards: the "finished", "cancelled" and "paused" note names the part ("U1-1 finished Fixed_Lanai_Lighting_Clip_Standard_v3_2") instead of the long file name, the same as Orca's notification. The note and the printing line stay on one line and end in "..." when the name is too long; hover shows the full note and file name.

## 0.4.0

- **Elegoo Centauri Carbon (the first model), experimental.** Never run on a real one by the developer: it was built from OrcaSlicer's own Elegoo upload code and Elegoo's SDK, and tested against a stand-in. Live status, upload, start (bed leveling and time-lapse from the send dialog, plate type from the G-code), and Bed cleared. Not yet: stored files, clean-up, time-lapse recordings, part skipping, Canvas roll picking. It only ever sends status, printer-info and start commands; uploads only to an idle printer and never over the file being printed; checks again right before the start; never sends a start twice; closes each connection properly. Cards say "experimental". Owners: please report how it went.
- **Settings** (gear in the header): open the panel at start (moved here from the bottom of the panel) and the debug log.
- A printer whose network access OrcaSlicer is asking you about is not asked again every few seconds: one permission prompt, then it waits for **Refresh**. Before, an unanswered prompt queued another one at every status check. A printer removed in another window also stops being checked at once.
- **Debug log** for trouble reports: off until switched on, switches itself off after 24 hours, two files of 1 MB at most, owner-only. It records printer requests and answers, state changes, sends and errors; an answer that repeats unchanged is counted rather than written again, so the log holds hours of changes. Before anything is written, codes, keys, addresses, device ids, host names and home folders are removed, printers become P1, P2..., file and part names become salted codes (they can carry customers' names), and printer replies keep only fields known to be safe. **Show log** in Settings and **Debug log** in the report dialog show it to copy.

From 0.3.22 (not released on its own):

- Sliced plates survive a plugin reload. Reloading Farm Send (for example after installing a new version) used to drop every plate held under Plates; the window now gets them back, with the plate each printer type sends still picked. Closing the project, or restarting OrcaSlicer, still clears them.
- "Uploaded" and "Started" lines on the printer cards, and the notifications, name the part ("Started Pool_Drain_v26") instead of the long file name; the file name is in the hover text.
- In the clean-up dialog's file list, a file sent from a kept plate, or sliced under a name you later kept, is marked "in the library as <name>", so you can see it can be sent again without slicing. The match is by name only.

## 0.3.21

- Tidier panel text. Library plates and sliced plates show their facts as labelled rows (Print, Toolhead, Process, Kept) that wrap instead of being cut off at the panel edge, and preset names drop the printer they are for ("@Elegoo CC2 0.4 nozzle"), since the printer is already shown.
- A printing card shows the part name ("Pool_Drain_v26") instead of the file name the send gave it; the full file name is in the hover text. The extra line "Print: printer is printing" is gone: the card's state already says so.
- OrcaSlicer's copy number after an object's extension ("part.stl_2") is left out of plate names and of the names of files sent.
- Each sliced printer type has its printers, "clear" and "presets" on one line.
- The clean-up dialog lists the old files or recordings of each printer by name, date and size, under "Show the N files", before you confirm.

## 0.3.20

- After Upload to all or Upload and print on all, the printers that were sent to are unselected. Before, they stayed selected, so after switching to another printer type and slicing, the busy printers were still picked.

## 0.3.19

- The Stored box is a table: one row per printer, with columns for files (or recordings), size, oldest and how many are old under the rule.

## 0.3.18

- The orange "↻ 0.3.x" label is now a button: clicking it shows the steps to load the newer Farm Send. The hint on hover stays.

## 0.3.17

- When a newer Farm Send is installed, the panel shows a small orange "↻ 0.3.x" label next to its title instead of a line of text. Hover over it to see how to load it.

## 0.3.16

- A printer whose bed still holds a print now says how that print ended: "Stopped" for one stopped partway (it used to say "Finished"), "Cancelled", or "Finished". When the panel did not see the print end, it uses what the printer reports, or "Print on bed".
- The README's verification table was checked against real printer records: remapped-toolhead and part-count prints, real print endings, the CC2 roll choice and saved layer counts are now listed as seen on real printers, and a new list names what has only been checked against the test printers.

## 0.3.15

- A plate sliced for a printer that is not in Farm Send (one you use on its own) no longer shows up in the panel, and no copy of it is kept. The plates held for your farm's printer types stay as they were. To use a new printer type with Farm Send, add the printer first, then slice.

## 0.3.14

- When a newer Farm Send has been installed while an OrcaSlicer window still runs the older one, the panel says so at the top, with how to load it: Plugins > Refresh, untick and tick Farm Send, then run it. Each window notes its version in the plugin's storage folder when it starts, and the panel looks there about once a minute; nothing is sent anywhere.

## 0.3.13

- **Fixed: time-lapse clean-up on Snapmaker U1s did nothing.** A U1 keeps its recordings in a folder the file API can only read, so every removal failed with "HTTP 405 Method Not Allowed". Recordings are now removed through Snapmaker's own camera service, the way Snapmaker's app does it; tried on a U1, the video, picture and cover all went. Earlier notes said this had been checked on real U1s: it had only been checked against the test printer, which allowed it.
- **Choose the roll for a Centauri Carbon 2.** When you send a one-filament plate from the library, the dialog has "Print from roll", like the toolhead choice for Snapmaker U1s. Material and temperatures stay as sliced; the start is refused if the printer reports a different material on that roll.
- Centauri Carbon 2 layer counts for time-lapse clean-up are saved in the plugin's storage folder, so they survive restarting OrcaSlicer.

## 0.3.12

- **Faster Centauri Carbon 2 time-lapse clean-up.** The printer saves one frame per layer, so Farm Send now reads each print's layer count from its G-code file and removes just those frames, usually in one request (well under a second) where it used to take 12 to 20 seconds per print. Tried on a CC2: after removing the frames up to the layer count plus 5, the printer could no longer make a video of that print. When the G-code has already been removed from the printer, the clean-up removes the first 3000 frames as before. Layer counts are read when the Videos tab lists the recordings and kept until Orca closes, so a later G-code clean-up does not lose them.

## 0.3.11

- The panel shows its version next to the title, so you can see which build a window is running.

## 0.3.10

- **Clean up time-lapses on a Centauri Carbon 2.** The Videos tab now lists the time-lapses each CC2 holds (the frames of each finished print, plus its video if you exported one) and removes old ones under the same rule as the Snapmaker recordings, only when you click Clean up and only while the printer is idle. Removing one also removes that print from the printer's history list. This reaches the files through a path the printer does not officially offer, so a firmware update may stop it; an exported video is checked to be gone, frame deletions cannot be checked, and prints over 3000 layers keep their later frames.
- Every button has an outline like the cards, including Upload and print. Details and Cancel on a card are small buttons where they were underlined text.
- "In use" on a printer type is a label like "Idle". The stored-files box has a pencil next to refresh for changing the rule, and Clean up sits at the bottom of the box.

## 0.3.9

- **Clean up time-lapse recordings (Snapmaker U1).** The stored-files box has two tabs, G-code and Videos. Videos counts the recordings each printer keeps and removes the old ones with their pictures. It has its own rule (newer than N days, or the newest N), separate from the one for G-code. Recordings are only removed when you click Clean up, never automatically; the dialog shows how many and how much space per printer first. The recording of a print that is running and the camera's live picture are always kept.
- A Centauri Carbon 2 keeps no finished videos to clean: it makes one only when asked to.

## 0.3.8

- A Snapmaker card now lists what each toolhead holds, as small tags under "details", the same way a Centauri Carbon 2 card lists its rolls. An empty toolhead says so.
- Every printer card folds to one line and opens again, not only the busy ones: click the name, the state label or the arrow.

## 0.3.7

- **Clearer printer cards.** Cards have a visible gray outline and a lighter fill, a colored edge and a state label for the printer's state (green idle, blue printing, amber needs attention, red error), and lighter text for the details. The finish time stands on its own at the right, and a folded busy printer shows a thin progress line. The rolls of a Centauri Carbon 2 are shown as small tags.
- **Less on each card.** Temperatures, the rolls and the time of the last check are behind a "details" link on the card. A printer that is printing and cannot take a file no longer shows the two greyed-out send buttons.

## 0.3.6

- **Fix: a Centauri Carbon 2 now prints from the roll the plate was sliced with.** Filament 1 prints from roll 1, filament 2 from roll 2, and so on. Before, the start named no roll and the printer reused the roll of its previous print, so a plate sliced with filament 1 could print from roll 2. The start message says which roll was named.
- A Centauri Carbon 2 card lists the rolls in its Canvas unit, as the printer reports them. The colors are the ones entered on the printer.
- A plate that prints with a filament number the printer has no roll for is not started.
- The printer groups (Needs attention, Available, Busy) fold: click a heading to hide or show its printers. A folded group still shows a printer that is selected or sending.

## 0.3.5

- Clicking **Bed cleared** now also removes the note about how the last print ended, so a free printer no longer shows its previous file.
- Print history names the plate for a print sent straight from "Sliced now". It recorded the printer's name there.

## 0.3.4

- **Print history.** Every print started from the panel is recorded: what, on which printer, when, how many parts, and how it ended (finished, cancelled, error, or stopped early). A good-parts count entered at "Bed cleared" is added to it. **Print history** at the bottom of the panel shows the list with a count per printer, and copies it as CSV. Prints started at the printer are not recorded, and an ending is only seen while the panel is open.
- The printer tag on a library row now sits in front of the name, where a long name cannot push it out of view.

## 0.3.3

- **Fix: a second OrcaSlicer window no longer removes the first window's sliced plates.** The copies of sliced plates were kept in one shared folder that every window emptied when its panel started, and since 0.3.2 the panel starts by itself. Sending or saving a plate from the first window then failed until it was sliced again. Each window now keeps its own copies.
- **A tidier "Sliced now".** Each sliced plate is one line; click it for the details. The printer type OrcaSlicer is set to stays open and the other types fold to one line, so slicing for a second printer type no longer doubles the list.
- **Save all to library.** One dialog for every plate of a project not saved yet: a name, a parts count and a folder for each, with one "folder for all" on top.
- A plate that is already in the library shows "saved" instead of the Save button.
- The parts count is filled in from the labelled objects in the G-code where there are any, and a suggested name includes the plate number.
- **clear** drops the sliced plates of one printer type. Library rows show a short printer tag such as U1 or CC2.
- The Sliced now / Library / Orders tabs no longer break onto two lines in a narrow panel.

## 0.3.2

- **The panel opens by itself when OrcaSlicer starts.** OrcaSlicer has no run-at-start for plugins, so the plugin opens its panel on the first event OrcaSlicer sends it while starting. Once per session: close it and it stays closed. A checkbox at the bottom of the panel turns this off. If OrcaSlicer ever goes down while the panel is opening itself, the setting turns itself off on the next start.
- **Library:** the Save to library and Edit dialogs can make a new folder on the spot, inside the folder picked. Folders start collapsed; the folder you just saved into opens.

## 0.3.1

- The link at the bottom of the panel now reads "Report a problem or request an enhancement", and the GitHub repository has a form for each.

## 0.3.0

- **Print only some parts of a kept plate (Snapmaker U1).** The library send dialog has "Parts to print per printer". Below the full count, the printer is told to skip the other parts as it starts, and the panel waits for the printer to confirm before it reports the start. If the printer does not confirm, the print is cancelled. One full plate in the library now covers any quantity. It needs a plate whose parts are labelled one by one (OrcaSlicer's "Label objects", on by default for Klipper printers) and a parts count that matches. The time and grams shown stay those of the full plate. Verified on a U1 up to the printer confirming 26 of 28 parts skipped before any extrusion; a print of the remaining parts has not been run yet.
- **Orders are back, split evenly.** An order of 10 over five free printers is 2 each on printers that can skip parts. A printer that prints whole plates only, such as a Centauri Carbon 2, gets the kept plate nearest its share and is left out when that plate would be more than double the share. Each count can be edited before starting.
- **Every plate of a project is held.** After Slice all, each plate has its own row and Save to library button, and you choose which one the printer cards send. Re-slicing a plate replaces that plate only.
- A print cancelled before it extruded anything (still heating or leveling) no longer flags the bed as needing to be cleared. Klipper printers only; a Centauri Carbon 2 does not report this.
- **Color check for library sends.** Printing as sliced is refused when the toolhead reports a clearly different color than the plate was sliced with, until you confirm the loaded color in the dialog. The dialog also warns when the ticked printers hold different colors in the chosen toolhead.
- **Report a problem.** A link at the bottom of the panel collects the plugin version, system, and each printer's model and state for a GitHub issue. Printer names, addresses and access codes are left out.

## 0.2.3

- **Fixes "HTTP 429 from printer" when sending to a Centauri Carbon 2.** Any plate larger than about 3 MB failed partway through the upload. The plugin opened a new connection for every 1 MB piece, and the printer refuses a burst of connections. The upload now uses one kept-open connection, as OrcaSlicer's own Elegoo uploader does, and a busy reply or dropped connection is retried instead of failing the send. A 23 MB plate that failed before now uploads in about 5 seconds.

## 0.2.2

- **Library folders, with folders inside folders.** **New folder** makes one at the top; the plus on a folder makes one inside it (up to four levels). The pencil and bin rename or remove a folder. Renaming carries everything inside along. Removing a folder keeps what is in it: its plates and subfolders move up one level. Pick a folder when you save a plate, or move a plate later with its pencil. Folders open and close one by one or with expand all / collapse all, a folder shows how many plates are inside it at any depth, and a search looks in every folder.
- **Edit a kept plate.** The pencil on a library row renames the item, corrects the parts count or moves it to another folder. The G-code is not touched.
- "Save to library" is now a button on the sliced plate's row.
- **Orders are switched off for now.** The tab planned whole plates only; splitting a small order into a few parts per printer needs a different approach, so the tab is hidden until that exists. Nothing else depends on it. "toolhead names" moved to the Library view.

## 0.2.1

- Fixes 0.2.0, where a sliced or kept plate no longer showed its filament color: the plugin read the wrong setting name from the G-code. Use 0.2.1 instead of 0.2.0.

## 0.2.0

- **Library.** Click "save to library" on a sliced plate, give it an item name and the number of parts on it, and it is kept on this computer. The Plates box has a Library view with search; Send uploads a kept plate to the printers you tick and starts them, without opening the project or slicing again.
- **Pick the toolhead at send time (Snapmaker U1).** A one-filament plate can be printed from any toolhead, so one kept file covers every color. The send dialog lists what each printer's toolheads hold. A send is refused when the chosen toolhead reports no filament or holds a different material than the plate was sliced for. Material and temperatures stay as sliced.
- The usual guards apply to library sends: printer type, nozzle size and the bed-cleared step.
- **Orders.** An order is a quantity of one library item, with an optional toolhead and note. **Print next** proposes kept plates for the printers that are free right now (largest plate that does not overshoot, a few extras allowed) and starts the ones you tick. The order shows good, printing and still-to-start counts and survives a restart.
- **Good parts at Bed cleared.** When the plate on a bed belonged to an order, Bed cleared asks how many parts came out good. Only those count; a plate that failed defaults to 0.
- **Toolhead names.** Optional labels for the four toolhead positions (for example Black, White), shown wherever a toolhead is picked. Labels only: color is not checked.
- Two OrcaSlicer windows no longer overwrite each other's saved printers, presets, cleanup rule or orders: each change is applied on top of what the other window saved.

## 0.1.4

- A plate sliced for one nozzle size is no longer sent to a printer set up with another. The printer's nozzle size is taken from its printer preset when you click Import; click Import once to record it for printers you already added.
- On Klipper printers other than the Snapmaker U1, start options (bed leveling, time-lapse) cannot be passed. The panel now says so after starting, instead of implying they were applied.

## 0.1.3

- Fixed: with another plugin's tab open, OrcaSlicer could raise a flood of permission prompts naming that other plugin but listing your printers' addresses. Farm Send's background work now runs on workers started once when the panel opens, which OrcaSlicer credits to Farm Send correctly.
- Fixed: OrcaSlicer could ask to allow an "open" or "os.chmod" operation with no visible target, repeatedly, when the plugin saved its settings from a background worker. Settings files are now written only with calls that name the file.

## 0.1.2

- Import now asks OrcaSlicer for the printer presets it has loaded, instead of reading preset files. A signed-in user has two preset folders on disk, and the old Import mixed printers from both.
- A copy installed from the Plugin Hub and a copy installed from a file no longer read each other's printer list, so neither asks for network access to the other's addresses.
- Note: the two copies cannot be active at the same time. Deactivate one before activating the other.

## 0.1.1

- Fixed: a copy installed from the OrcaSlicer Plugin Hub could not find its saved printers or your printer presets, because hub installs use a different folder layout than file installs. File installs were not affected.

## 0.1.0

First public release.

- Send a sliced plate to Elegoo Centauri Carbon 2 and Snapmaker U1 printers: upload, or upload and start.
- One plate kept per printer type; send to several printers at once, each getting the plate sliced for its type.
- Start options: bed leveling, flow calibration (Snapmaker), time-lapse.
- Live status per printer with time left and expected finish time; refresh one printer or all.
- Printers grouped into Needs attention, Available and Busy.
- Notification when a print finishes, is cancelled, pauses or errors.
- "Bed cleared" step before a printer can be started again.
- Remembered presets per printer type, switched in one click.
- Stored-file counts per printer and cleanup of old files by age or count.
- Guards: G-code only goes to its own printer model; every start is confirmed.
