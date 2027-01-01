"""Farm Send application logic: jobs, printer cards, sends. No OrcaSlicer imports; the plugin
shell supplies post()/notify() and forwards panel messages and slicer events."""
# BUNDLE-STRIP-BEGIN
import os
import re
import sys
import json
import queue
import threading
import time
import uuid

from core import (send_index, send_batches, library_match, DebugLog, debug, debug_trace, debug_printer_text, set_debug_sink, videos_to_clean, newest_installed, record_version, version_key, RunLog, EventLog, run_result, toolhead_color_problem, count_objects, file_stamp, OrderBook, plan_order, CC2_MANY_FILES, KIND_CC1, KIND_MOONRAKER, DEBUG_LOG_HOURS, nozzle_mismatch, toolhead_problem, write_private, replace_private, StartLog, START_PENDING_S, NotStarted, host_of, file_md5, STORE_FILE, KIND_CC2, WATCHED_STATES, BedLog, FarmError, bed_needs_clearing, files_to_clean, rule_text,
                  storage_summary, old_list, PrinterStore, MaintenanceLog, MAINTENANCE_FILE, maint_entry, maint_hours_s, maint_count,
                  maint_task_state, clean_tasks, maint_catalog, maint_log_done, maint_log_outcome, outcome_stats, outcome_reason, can_start, job_filename, make_client, model_key, model_matches,
                  parse_gcode_meta, preset_to_printer, presets_to_printers, set_shared_dir, status_alert, strip_model_suffix, validate_printer, part_name)
# BUNDLE-STRIP-END

SLICE_DIR = "slices"
SLICE_KEEP_S = 12 * 3600      # sliced copies of a window that is gone are dropped after this long
SLICE_TOUCH_S = 600
DEBUG_TAIL_LINES = 400        # newest debug log lines offered for a trouble report
NOTICES_FILE = "farm_send_notices.json"
JOBS_FILE = "jobs.json"       # in each window's slice folder: the plates it holds, read back after a reload
JOB_SAVED_KEYS = ("id", "name", "captured_at", "ready", "stale", "settled", "meta", "key", "plate", "orca_plate", "objects", "md5")
LIBRARY_DIR = "library"   # kept plates: <id>.gcode plus <id>.json describing it
STATUS_MIN_INTERVAL = 3.0
NEWER_CHECK_INTERVAL = 60.0    # seconds between looks for a newer installed Farm Send
STATUS_MIN_INTERVAL_CC2 = 8.0   # each CC2 poll is a full MQTT connect + register; be gentle
STORAGE_INTERVAL = 600.0        # how often each printer's stored files are counted
AUTO_CLEAN_INTERVAL = 86400.0   # automatic cleanup runs at most once a day per printer
MAINT_INTERVAL = 600.0          # how often each printer's print hours are read for the maintenance reminders
BLOCKED_TEXT = "OrcaSlicer blocked network access to this printer. Approve the permission prompt, then click Refresh."


def _clock(when):
    return time.strftime("%H:%M", time.localtime(when))


def _file_sig(stat):
    """Size and modification time of a file, to tell whether OrcaSlicer rewrote it."""
    return [stat.st_size, stat.st_mtime_ns]


def _short_duration(seconds):
    if seconds is None:
        return ""
    hours, minutes = int(seconds) // 3600, (int(seconds) % 3600) // 60
    return ("%dh%02dm" % (hours, minutes)) if hours else ("%dm" % max(1, minutes))


def quiet_idle(text):
    """An idle printer whose bed was cleared reads just "Idle". A Snapmaker U1 says "(last print complete)" until
    its finish screen is tapped and a Centauri Carbon 2 never says it, so after Bed cleared the note only made
    the same state read differently from printer to printer (0.6.12 and older)."""
    text = str(text or "")
    return "Idle" if text.lower().startswith("idle (last print") else text


class WorkerPool:
    """A fixed set of background threads that run the plugin's network and file work.

    Why not start a thread per job: OrcaSlicer decides which plugin a thread belongs to at the
    moment the thread is started, from whichever plugin it believes is running right then. A
    message from a docked panel is delivered without that being set, so a thread started while
    handling one can be credited to another plugin: its printer requests then raise permission
    prompts in that other plugin's name, or are refused. Threads started from the plugin's own
    execute() call are credited correctly, so all workers are started there, once, and jobs are
    handed to them through a queue."""

    def __init__(self, size=16):
        self.size, self._jobs, self._threads = size, queue.Queue(), []
        self._lock = threading.Lock()

    @property
    def started(self):
        return bool(self._threads)

    def start(self):
        """Start the workers. Call only from a place where OrcaSlicer knows the plugin is running."""
        with self._lock:
            if self._threads:
                return
            for _ in range(self.size):
                thread = threading.Thread(target=self._run, daemon=True)
                thread.start()
                self._threads.append(thread)

    def submit(self, target, *args):
        if not self._threads:
            # Not started (tests, or a slice event before the panel was ever opened): run it now on
            # a thread of its own, as before.
            threading.Thread(target=target, args=args, daemon=True).start()
            return
        self._jobs.put((target, args))

    def _run(self):
        while True:
            target, args = self._jobs.get()
            try:
                target(*args)
            except Exception:
                pass   # a failing job must not take a worker down; each job reports its own errors


# A Snapmaker's start carries a map for filaments 1 to 4 only (core.toolhead_map_table).
SNAPMAKER_MAP_SLOTS = 4


def roll_choice(message, filaments, key="rolls", single="roll"):
    """{filament number: roll or toolhead} from a send message. "rolls" maps any filament of the plate to a
    roll of a Centauri Carbon 2, "toolheads" to a Snapmaker toolhead; the older "roll" moves a one-filament
    plate. Bad entries are dropped."""
    wanted = {}
    for slot, roll in (message.get(key) or {}).items():
        try:
            wanted[int(slot)] = int(roll)
        except (TypeError, ValueError):
            pass
    try:
        roll = int(message.get(single) or 0) if single else 0
    except (TypeError, ValueError):
        roll = 0
    if roll and len(filaments) == 1:
        wanted[int(filaments[0].get("slot") or 0)] = roll
    return wanted


def roll_plan(filaments, wanted, tools, any_color, word="roll"):
    """Which roll each filament of a plate prints from on a Centauri Carbon 2, and why it cannot start.

    wanted: {filament number: roll} picked in the dialog; the rest print as sliced (filament N from roll N).
    Several filaments may print from one roll, so a plate with more colors than rolls can print (2026-12-05,
    the user: "we shouldn't be limited to 4 colors"). The material is checked in every roll used; the color
    only where a filament prints as sliced, because picking a roll is picking its color.
    Returns (problem, color_only, mapping): mapping holds only the filaments moved to another roll."""
    mapping = {}
    for filament in filaments:
        try:
            slot = int(filament.get("slot"))
        except (TypeError, ValueError):
            continue
        roll = wanted.get(slot, slot)
        if roll != slot:
            if word == "toolhead" and not (1 <= slot <= SNAPMAKER_MAP_SLOTS and 1 <= roll <= SNAPMAKER_MAP_SLOTS):
                return "a Snapmaker can move only filaments 1 to %d between toolheads 1 to %d" % (
                    SNAPMAKER_MAP_SLOTS, SNAPMAKER_MAP_SLOTS), False, mapping
            mapping[slot] = roll
        problem = toolhead_problem(tools, roll, filament.get("type"), filament.get("preset"))
        if problem:
            return problem.replace("toolhead", word), False, mapping
    if not any_color:
        for filament in filaments:
            slot = filament.get("slot")
            if slot in mapping:
                continue
            problem = toolhead_color_problem(tools, slot, filament.get("color"))
            if problem:
                return problem.replace("toolhead", word), True, mapping
    return "", False, mapping


class FarmApp:
    def __init__(self, storage_dir, post, notify=None, preset_dirs=(), default_name=None, spawn=None,
                 read_presets=None, apply_presets=None, list_presets=None, window_id=None, notify_printer=None):
        self.store = PrinterStore(os.path.join(storage_dir, STORE_FILE))
        set_shared_dir(storage_dir)   # every OrcaSlicer window shares one client slot per CC2
        self.storage_dir = storage_dir
        self.newer = ""           # a newer Farm Send recorded in the storage folder than this window runs
        self.endings = {}         # printer id -> how its last print ended, as this window saw it
        self._newer_at = 0.0
        record_version(storage_dir, self.version())
        self.beds = BedLog(os.path.join(storage_dir, "farm_send_beds.json"), fail_closed=True)
        self.orders = OrderBook(os.path.join(storage_dir, "farm_send_orders.json"))
        self.runs = RunLog(os.path.join(storage_dir, "farm_send_runs.json"))
        self.events = EventLog(os.path.join(storage_dir, "farm_send_events.json"))
        self.starts = StartLog(os.path.join(storage_dir, "farm_send_starts.json"))
        # The printer's own id of its newest job when its bed was last known clear (Snapmaker U1 for now).
        self.bed_jobs = BedLog(os.path.join(storage_dir, "farm_send_bed_jobs.json"))
        self.cleaned = BedLog(os.path.join(storage_dir, "farm_send_cleaned.json"))   # last automatic cleanup per printer
        self.maint = MaintenanceLog(os.path.join(storage_dir, MAINTENANCE_FILE))
        self._maint_at, self._maint_busy, self._maint_error = {}, set(), {}
        self.storage = {}         # printer id -> {count, bytes, oldest, removable, many, error}
        self._storage_at = {}
        self._storage_busy = set()
        self._post = post
        self._notify = notify or (lambda level, text: None)
        # An alert about one printer: OrcaSlicer adds a "Show printer" link to it when the shell can.
        self._notify_printer = notify_printer or (lambda level, text, printer_id: self._notify(level, text))
        self._focus = None        # (printer id, when): a card to show once the panel has loaded
        self.preset_dirs = list(preset_dirs)
        # list_presets() returns the printer presets OrcaSlicer has loaded right now, each as a dict
        # of its settings. UI thread only. When given, Import uses it instead of reading files.
        self._list_presets = list_presets
        self._default_name = default_name or (lambda: "")
        self._spawn = spawn or self._spawn_thread
        self.lock = threading.RLock()
        self._jobs_save_lock = threading.Lock()
        # One sliced plate per printer type, newest first. Each is the plugin's OWN copy of the G-code,
        # because OrcaSlicer rewrites its temp file on the next slice: without a copy, slicing for
        # the second printer type would destroy the plate sliced for the first.
        self.jobs = []
        # Each OrcaSlicer window keeps its sliced copies in a folder of its own, so a second window
        # starting up never removes the plates another window still holds. window_id names that
        # folder; the plugin passes the same one again after a reload, so the window gets its plates back.
        self.slice_root = os.path.join(storage_dir, SLICE_DIR)
        self.slice_dir = os.path.join(self.slice_root, window_id or uuid.uuid4().hex[:8])
        self._slice_touched = time.monotonic()
        self.library_dir = os.path.join(storage_dir, LIBRARY_DIR)
        self._library_cache, self._library_stamp = None, None
        self.chosen = {}        # printer type key -> id of the sliced plate its cards send
        self.picks = {}         # printer id -> plate number its card sends instead (a plate number, so a re-slice keeps it)
        # Plates taken off with Clear that can still come back: OrcaSlicer keeps its own sliced file, and
        # clicking Slice on an unchanged plate does not slice (or export) again, so without this a cleared
        # plate could only come back by changing the model (2026-12-06). This window and session only.
        self.cleared = []
        self._send_marker, self._send_index = None, {}   # Print history by plate name, for "sent before"
        self._saved_names = {}  # md5 of a kept plate -> its item name, refreshed with every snapshot
        self._clear_slice_dir()
        self._load_jobs()
        # The debug log, off unless switched on in Settings. Every printer request and answer passes
        # through core.debug(), which lands here; redaction happens in DebugLog before anything is written.
        self.debug_log = DebugLog(storage_dir, window=os.path.basename(self.slice_dir))
        self._refresh_debug()
        self.slicing = False
        self.status = {}          # printer id -> normalized status
        self._status_at = {}
        self._status_busy = set()
        self._watched = {}        # printer id -> last status in a watched state, for change notices
        # printer id -> {level, text, at, file, state}: the last change, kept on the card. Saved to a file
        # so a plugin reload (or an OrcaSlicer restart) does not drop "U1-1 finished ..." from the card.
        self._notices_path = os.path.join(storage_dir, NOTICES_FILE)
        self.notices = self._load_notices()
        self._notices_stamp = file_stamp(self._notices_path)
        self._notes_cleared = {}       # printer id -> when this window took its note off (saved to the file)
        self.sends = {}           # printer id -> {active, text, percent, ok}
        self._cancel = {}
        # Slicing presets. read_presets() must run on the UI thread and returns the current selection
        # {"model", "printer", "process", "filaments"}; apply_presets(combo) switches to a saved one
        # and must run OFF the UI thread, because it waits for OrcaSlicer's own selection dialogs.
        self._read_presets = read_presets
        self._apply_presets = apply_presets
        self.current = None
        self.combo_note = {"text": "", "ok": True, "busy": False}

    def _clear_slice_dir(self, now=None):
        """Drop sliced copies left behind by windows that are gone. There is no way to ask whether
        another window is still open, so a folder counts as left behind once nothing in it has changed
        for SLICE_KEEP_S; an open window refreshes its folder while its panel is in use."""
        now = time.time() if now is None else now
        try:
            names = os.listdir(self.slice_root)
        except OSError:
            return
        for name in names:
            path = os.path.join(self.slice_root, name)
            try:
                if path == self.slice_dir or now - os.path.getmtime(path) < SLICE_KEEP_S:
                    continue
                if os.path.isdir(path):
                    for inner in os.listdir(path):
                        if inner.endswith(".gcode") or inner.endswith(".part") or inner == JOBS_FILE or (inner.startswith(JOBS_FILE + ".") and inner.endswith(".tmp")):
                            self._remove_file(os.path.join(path, inner))
                    os.rmdir(path)
                elif name.endswith(".gcode") or name.endswith(".part"):      # from before 0.3.3
                    self._remove_file(path)
            except OSError:
                pass

    def _load_notices(self):
        """The notes printer cards showed before a reload. Anything odd in the file is ignored."""
        try:
            with open(self._notices_path, "r", encoding="utf-8") as handle:
                saved = json.load(handle)
        except (OSError, ValueError):
            return {}
        notes = {}
        for printer_id, note in (saved.items() if isinstance(saved, dict) else []):
            if not isinstance(note, dict) or not isinstance(note.get("text"), str) or not isinstance(note.get("state"), str):
                continue
            at = note.get("at")
            notes[str(printer_id)] = {"level": "error" if note.get("level") == "error" else "info", "text": note["text"][:300],
                                      "at": float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else time.time(),
                                      "file": str(note.get("file") or "")[:200], "state": note["state"][:20]}
        return notes

    def _save_notices(self):
        """Write the card notes down, whole, through a temporary file. Never breaks a status read."""
        with self._jobs_save_lock:
            # First follow what other windows changed (a note cleared there must not be written back), then
            # merge with the file instead of writing over it: another window may have noted a print this window
            # has not seen end. Only notes this window took off are removed (and not one noted after that).
            self._sync_notices(locked=True)
            saved = self._load_notices()
            with self.lock:
                cleared, self._notes_cleared = dict(self._notes_cleared), {}
                notes = {key: dict(value) for key, value in self.notices.items()}
            for printer_id, when in cleared.items():
                if printer_id in saved and saved[printer_id].get("at", 0) <= when:
                    del saved[printer_id]
            for printer_id, note in notes.items():
                if printer_id not in saved or note.get("at", 0) >= saved[printer_id].get("at", 0):
                    saved[printer_id] = note
            try:
                replace_private(self._notices_path, json.dumps(saved))
                self._notices_stamp = file_stamp(self._notices_path)
            except OSError:
                pass

    def _sync_notices(self, locked=False):
        if not locked:
            with self._jobs_save_lock:
                return self._sync_notices(locked=True)
        return self._sync_notices_now()

    def _sync_notices_now(self):
        """Follow the card notes another OrcaSlicer window saved. A note this window shows that the file no
        longer has, and that is older than the file, was cleared there (Bed cleared): it goes here too.
        Before 0.5.2 such notes stayed on the cards of every other window. Returns True when a note changed."""
        stamp = file_stamp(self._notices_path)
        if stamp == self._notices_stamp:
            return False
        self._notices_stamp = stamp
        written = stamp[0] / 1e9 if stamp else time.time()
        saved = self._load_notices()
        changed = False
        with self.lock:
            for printer_id in list(self.notices):
                if printer_id not in saved and self.notices[printer_id].get("at", 0) <= written:
                    del self.notices[printer_id]
                    status = self.status.get(printer_id)
                    if status is not None and "notice" in status:
                        self.status[printer_id] = {k: v for k, v in status.items() if k != "notice"}
                    changed = True
            for printer_id, note in saved.items():
                mine = self.notices.get(printer_id)
                if self.store.get(printer_id) is None:
                    continue                    # a note of a printer removed meanwhile
                if mine is None or note.get("at", 0) > mine.get("at", 0):
                    self.notices[printer_id] = note
                    status = self.status.get(printer_id)
                    if status is not None:
                        self.status[printer_id] = dict(status, notice=note)
                    changed = True
        return changed

    def _load_jobs(self):
        """Take back the plates this window held before the plugin was reloaded. Only plates whose
        copy is still in this window's folder come back; anything odd in the file is ignored, so a
        damaged file can never stop the panel from starting."""
        try:
            with open(os.path.join(self.slice_dir, JOBS_FILE), "r", encoding="utf-8") as handle:
                saved = json.load(handle)
            rows = saved.get("jobs") if isinstance(saved, dict) else None
            jobs = []
            for entry in rows if isinstance(rows, list) else []:
                if not isinstance(entry, dict) or entry.get("ready") is not True:
                    continue
                if not isinstance(entry.get("id"), str) or not isinstance(entry.get("key"), str) or not entry["key"]:
                    continue
                if not isinstance(entry.get("meta"), dict) or not isinstance(entry.get("file"), str):
                    continue
                name = os.path.basename(entry["file"])
                path = os.path.join(self.slice_dir, name)
                if not name.endswith(".gcode") or not os.path.isfile(path):
                    continue
                job = {k: entry.get(k) for k in JOB_SAVED_KEYS}
                job.update({"path": path, "source": "", "ready": True, "error": "", "stale": bool(entry.get("stale")),
                            "settled": bool(entry.get("settled")), "name": str(entry.get("name") or ""),
                            "plate": entry.get("plate") if isinstance(entry.get("plate"), int) else 1,
                            "orca_plate": entry.get("orca_plate") is True,
                            "objects": entry.get("objects") if isinstance(entry.get("objects"), int) else 0,
                            "md5": entry.get("md5") if isinstance(entry.get("md5"), str) else "",
                            "captured_at": entry.get("captured_at") if isinstance(entry.get("captured_at"), (int, float)) else time.time()})
                jobs.append(job)
            ids = {job["id"] for job in jobs}
            chosen = saved.get("chosen") if isinstance(saved, dict) else None
            self.chosen = {k: v for k, v in (chosen.items() if isinstance(chosen, dict) else [])
                           if isinstance(k, str) and isinstance(v, str) and v in ids}
            picks = saved.get("picks") if isinstance(saved, dict) else None
            self.picks = {k: v for k, v in (picks.items() if isinstance(picks, dict) else [])
                          if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v >= 1}
            self.jobs = jobs
        except Exception:
            self.jobs, self.chosen, self.picks = [], {}, {}

    def _save_jobs(self):
        """Write down the plates this window holds, so a plugin reload does not lose them. Saved whole
        through a temporary file and a rename, one save at a time, so a crash or two saves at once
        never leave a half-written or older file behind."""
        with self._jobs_save_lock:
            with self.lock:
                rows = [dict({k: job.get(k) for k in JOB_SAVED_KEYS}, file=os.path.basename(job["path"]))
                        for job in self.jobs if job["ready"] and job["path"]]
                chosen, picks = dict(self.chosen), dict(self.picks)
            path = os.path.join(self.slice_dir, JOBS_FILE)
            try:
                if not rows:
                    self._remove_file(path)
                    return
                os.makedirs(self.slice_dir, exist_ok=True)
                replace_private(path, json.dumps({"jobs": rows, "chosen": chosen, "picks": picks}))
            except OSError:
                pass      # the plates still work in this session; only a reload would lose them

    def _touch_slice_dir(self):
        """Mark this window's sliced copies as still in use. Cheap, and at most every few minutes."""
        if time.monotonic() - self._slice_touched < SLICE_TOUCH_S:
            return
        self._slice_touched = time.monotonic()
        try:
            os.utime(self.slice_dir, None)
        except OSError:
            pass

    @staticmethod
    def _copy_file(source, target):
        """Plain read-then-write copy.

        shutil.copyfile is avoided on purpose: OrcaSlicer's plugin audit treats it as a read/write
        request on BOTH paths and prompts for write access to its temp G-code. Opening the source
        read-only needs just the read grant the plugin already declares."""
        with open(source, "rb") as reader, open(target, "wb") as writer:
            for block in iter(lambda: reader.read(1024 * 1024), b""):
                writer.write(block)

    @staticmethod
    def _remove_file(path):
        try:
            os.remove(path)
        except OSError:
            pass

    @staticmethod
    def _spawn_thread(target, *args):
        thread = threading.Thread(target=target, args=args, daemon=True)
        thread.start()
        return thread

    def post(self, message):
        try:
            self._post(message)
        except Exception:
            pass

    # ---- slicer events (called from the slicing worker thread: never touch the UI here) ----------
    def on_slice_started(self):
        with self.lock:
            self.slicing = True
        self.post({"command": "state", "slicing": True})

    def on_slice_done(self):
        with self.lock:
            self.slicing = False
        self.post_state()

    def on_gcode_exported(self, path, name="", plate=None):
        """plate: the plate's number as OrcaSlicer shows it (1 = the first), read from OrcaSlicer when the
        export finished; None when it could not be read."""
        if not path or not path.lower().endswith(".gcode"):
            return
        # "Slice all" on a project with several plates arrives as one export per plate. OrcaSlicer names
        # each plate's file .<process id>.<n>.gcode, but n counts every plate made this session
        # (GLOBAL_PLATE_INDEX in PartPlate.cpp), not the plate's place: after a plate was added and removed,
        # plates 1 and 2 arrived as 2 and 3 (2026-11-29). It is only the fallback.
        orca_plate = isinstance(plate, int) and not isinstance(plate, bool) and plate >= 1
        if not orca_plate:
            match = re.search(r"\.(\d+)\.gcode$", os.path.basename(path), re.I)
            plate = int(match.group(1)) + 1 if match else 1
        job = {"id": uuid.uuid4().hex[:10], "source": path, "path": "", "name": name or "", "captured_at": time.time(),
               "ready": False, "error": "", "stale": False, "meta": {}, "key": "", "plate": plate,
               "orca_plate": orca_plate}
        with self.lock:
            self.slicing = False
            # Earlier failed or still-pending captures are superseded by this slice.
            self.jobs = [existing for existing in self.jobs if existing["ready"]]
            self.jobs.insert(0, job)
        self.post_state()
        self._spawn(self._read_job, job)

    def _read_job(self, job):
        """Copy the freshly sliced G-code into plugin storage, then read its metadata."""
        copy = os.path.join(self.slice_dir, job["id"] + ".gcode")
        try:
            os.makedirs(self.slice_dir, exist_ok=True)
            before = os.stat(job["source"])
            self._copy_file(job["source"], copy + ".part")
            after = os.stat(job["source"])
            if (before.st_size, before.st_mtime) != (after.st_size, after.st_mtime) or os.path.getsize(copy + ".part") != after.st_size:
                raise FarmError("The plate was sliced again while it was being read. The newer slice replaces it.")
            os.replace(copy + ".part", copy)
            job["source_sig"] = _file_sig(after)
            meta = parse_gcode_meta(copy)
            if not meta.get("printer_model"):
                raise FarmError("The sliced G-code does not name a printer model, so it cannot be matched to a printer.")
            job["objects"], job["md5"] = count_objects(copy), file_md5(copy)
            restore = job.get("restore")
            if restore and job["md5"] != restore["md5"]:
                raise FarmError("OrcaSlicer's sliced file changed since the plate was cleared. Slice the plate again.")
            replaced = []
            with self.lock:
                if job not in self.jobs:          # project closed or superseded while copying
                    replaced.append(copy)
                elif not self._farm_model(meta["printer_model"]):
                    # Sliced for a printer that is not in the farm (a printer used on its own): not
                    # Farm Send's business, so it is dropped without a trace and the plates held for
                    # the farm's printer types stay as they were.
                    self.jobs = [other for other in self.jobs if other is not job]
                    replaced.append(copy)
                else:
                    job["path"], job["meta"], job["key"] = copy, meta, model_key(meta["printer_model"])
                    # The newest slice of a plate replaces the older slice of that same plate for that
                    # printer type. Other plates of the project, and other printer types, are kept.
                    # A plate numbered from the file name (before 0.5.2, or when OrcaSlicer could not be asked)
                    # may carry a wrong number, so a correctly numbered slice of that printer type replaces
                    # it too: two plates held as 2 and 3 after Slice all of plates 1 and 2 (2026-11-29).
                    same = lambda other: other is not job and other["key"] == job["key"] and (
                        other.get("plate") == job["plate"] or (job.get("orca_plate") and not other.get("orca_plate")))
                    replaced += [other["path"] for other in self.jobs if same(other)]
                    self.jobs = [other for other in self.jobs if not same(other)]
                    job["ready"] = True
                    if restore:
                        # A plate brought back keeps its old place: the cards send it again only if they did
                        # before (or nothing else of its type is held), and a plate that was finished work
                        # (an earlier slice) stays so, leaving the newest slice to track the plate.
                        job["settled"] = bool(restore.get("settled")) or any(
                            o is not job and o["ready"] and not o.get("settled") for o in self.jobs)   # sliced since
                        # (a plate ticked since the removal stays ticked).
                        if (restore.get("chosen") and job["key"] not in self.chosen) or \
                                not [o for o in self.jobs if o is not job and o["ready"] and o.get("key") == job["key"]]:
                            self.chosen[job["key"]] = job["id"]
                    else:
                        self.chosen[job["key"]] = job["id"]        # the plate just sliced is the one the cards send
                        # Plates sliced earlier for other printer types are finished work. Re-arranging
                        # the bed for the next type is normal and must not flag them as out of date, so
                        # only the newest slice keeps tracking changes to the plate.
                        for other in self.jobs:
                            if other is not job:
                                other["settled"], other["stale"] = True, False
            for path in replaced:
                self._remove_file(path)
        except FarmError as error:
            job["error"] = str(error)
        except PermissionError:
            job["error"] = "OrcaSlicer blocked reading the sliced G-code. Approve the permission prompt and slice again."
        except OSError as error:
            job["error"] = "Cannot read the sliced G-code: %s" % (error.strerror or error)
        except Exception as error:      # never leave the panel stuck on "Reading..."
            debug("error", "reading a slice: %s" % debug_trace())
            job["error"] = "Could not read the sliced G-code: %s" % error
        if job["error"]:
            self._remove_file(copy + ".part")
            self._remove_file(copy)
        self._save_jobs()
        self.post_state()

    def _refresh_debug(self):
        """Bring the debug log's switch and its list of things to hide up to date."""
        log = getattr(self, "debug_log", None)
        if log is None:
            return
        log.until = self.store.debug_until
        if not log.enabled():
            # Off: no sink at all, so no debug text is even built.
            set_debug_sink(None)
            return
        set_debug_sink(log.write, log.file_code)
        names = set()
        try:
            for entry in self.library():
                names.update((entry.get("item"), entry.get("folder")))
        except Exception:
            pass
        names.update(order.get("item") for order in self.orders.orders)
        names.update(self.orders.toolhead_names)
        names.update(job.get("name") for job in self.jobs)
        names.update(self.library_folders())
        log.set_context(self.store.printers, names=[n for n in names if n], secrets=self._debug_secrets())

    def _debug_secrets(self):
        """Values that must never reach the debug log besides the printers' own codes and keys."""
        try:
            with open(os.path.join(self.storage_dir, "cc2_client_token"), "r", encoding="ascii") as handle:
                return [handle.read().strip()]
        except OSError:
            return []

    def _debug_view(self):
        log = self.debug_log
        return {"on": log.enabled(), "until": _clock(log.until) if log.enabled() else "",
                "until_day": time.strftime("%a", time.localtime(log.until)) if log.enabled() else "",
                "hours": DEBUG_LOG_HOURS, "size": log.size(),
                # Shown only in this panel, so the user can tell P1, P2... apart. Never written to the log.
                "labels": [{"label": "P%d" % number, "name": printer.get("name", "")}
                           for number, printer in enumerate(self.store.printers, 1)]}

    def _cmd_set_debug(self, message):
        try:
            self.store.set_debug(bool(message.get("on")))
        except OSError as error:
            self._notify("error", "Farm Send: could not save the setting: %s" % (error.strerror or error))
        self._refresh_debug()
        if self.debug_log.enabled():
            self.debug_log.write("log-on", "Farm Send %s on %s; switched on until %s" % (
                globals().get("PLUGIN_VERSION", "dev"), sys.platform, _clock(self.debug_log.until)))
        self.post_state()

    def _cmd_debug_log(self, message):
        """Copy (send the newest lines to the panel to show and copy) or clear the debug log."""
        if message.get("action") == "clear":
            self.debug_log.clear()
            self.post_state()
            return
        lines = self.debug_log.tail(DEBUG_TAIL_LINES)
        self.post({"command": "debug_log", "text": "\n".join(lines) if lines else "(the debug log is empty)"})

    def _farm_model(self, model):
        """True when a printer in the farm is of this model."""
        return any(model_matches(model, printer.get("model")) for printer in self.store.printers)

    def mark_stale(self):
        """The plate on screen changed. Only the newest slice can be out of date because of it."""
        changed = False
        with self.lock:
            # A cleared newest slice no longer matches the plate: it cannot come back.
            kept = [entry for entry in self.cleared if entry["settled"]]
            changed = len(kept) != len(self.cleared)
            self.cleared = kept
            for job in self.jobs:
                if job["ready"] and not job.get("settled") and not job["stale"]:
                    job["stale"] = changed = True
        if changed:
            self._save_jobs()
            self.post_state()

    def project_closed(self):
        with self.lock:
            paths = [job["path"] for job in self.jobs if job["path"]]
            self.jobs, self.slicing, self.cleared = [], False, []
        for path in paths:
            self._remove_file(path)
        self._save_jobs()
        self.post_state()

    def plate_deleted(self, plate):
        """Plate number `plate` (1 = the first) was deleted in OrcaSlicer: drop its slices, and number
        the plates after it one lower, as OrcaSlicer does."""
        if not (isinstance(plate, int) and not isinstance(plate, bool) and plate >= 1):
            return
        with self.lock:
            gone = [job for job in self.jobs if job.get("plate") == plate]
            self.jobs = [job for job in self.jobs if job.get("plate") != plate]
            for job in self.jobs:
                if isinstance(job.get("plate"), int) and job["plate"] > plate:
                    job["plate"] -= 1
            # A card's own plate follows OrcaSlicer's renumbering; a card whose plate is gone sends the ticked one.
            self.picks = {pid: (n - 1 if n > plate else n) for pid, n in self.picks.items() if n != plate}
            self.cleared = [entry for entry in self.cleared if entry["plate"] != plate]
            for entry in self.cleared:
                if entry["plate"] > plate:
                    entry["plate"] -= 1
        for job in gone:
            if job.get("path"):
                self._remove_file(job["path"])
        self._save_jobs()
        self.post_state()

    def _job_for(self, printer):
        """The sliced plate the printer's card sends: the one chosen for its type (the newest slice
        unless the user picked another plate), or None."""
        ready = [job for job in self.jobs if job["ready"] and model_matches(job["meta"].get("printer_model"), printer.get("model"))]
        pick = self.picks.get(printer.get("id"))
        for job in ready:
            if pick is not None and job.get("plate") == pick:
                return job
        for job in ready:
            if self.chosen.get(job["key"]) == job["id"]:
                return job
        return ready[0] if ready else None

    def _plates_for(self, printer):
        """The sliced plates a printer could be sent, in plate order."""
        return sorted((job for job in self.jobs if job["ready"] and model_matches(job["meta"].get("printer_model"), printer.get("model"))),
                      key=lambda job: job.get("plate") or 0)

    def _chosen_plate(self, key):
        """Of the plates held for one printer type, the one its cards send."""
        ready = [job for job in self.jobs if job["ready"] and job.get("key") == key]
        return next((job for job in ready if self.chosen.get(key) == job["id"]), ready[0] if ready else None)

    def _cmd_choose_plate(self, message):
        """Several plates are held for one printer type: send this one from the printer cards."""
        with self.lock:
            job = next((j for j in self.jobs if j["id"] == message.get("id") and j["ready"]), None)
            if job is not None:
                self.chosen[job["key"]] = job["id"]
                # Ticking a plate in the Plates list sets every card of that type to it again.
                self._drop_picks(job["key"])
        self._save_jobs()
        self.post_state()

    def _drop_picks(self, key):
        """Forget the cards' own plates for one printer type (called holding the lock)."""
        for printer in self.store.printers:
            if model_key(printer.get("model") or "") == key:
                self.picks.pop(printer["id"], None)

    def _cmd_pick_plate(self, message):
        """One printer's card sends this plate number, whatever plate is ticked for its type."""
        printer_id, plate = message.get("printer_id"), message.get("plate")
        with self.lock:
            printer = self.store.get(printer_id)
            if printer is None:
                return
            if not (isinstance(plate, int) and not isinstance(plate, bool)) or \
                    not any(job.get("plate") == plate for job in self._plates_for(printer)):
                self.picks.pop(printer_id, None)
            else:
                self.picks[printer_id] = plate
        self._save_jobs()
        self.post_state()

    def _plate_problem(self, printer, job):
        """Why this plate should not go to this printer, judged from its nozzle and loaded filament, or ""."""
        wrong = nozzle_mismatch(job["meta"].get("nozzle_diameter"), printer.get("nozzle"))
        if wrong:
            return wrong
        tools = (self.status.get(printer["id"]) or {}).get("tools") or []
        for filament in job["meta"].get("filaments") or []:
            problem = toolhead_problem(tools, filament.get("slot"), filament.get("type"), filament.get("preset"))
            if problem:
                return problem.replace("toolhead", "roll") if printer.get("kind") == KIND_CC2 else problem
        return ""

    def _loaded_problem(self, printer, job):
        """What the printer has loaded that does not suit the plate: the wrong or no material, or a
        different color in a roll or toolhead the plate prints from. "" when it suits or cannot be seen."""
        problem = self._plate_problem(printer, job)
        if problem:
            return problem
        tools = (self.status.get(printer["id"]) or {}).get("tools") or []
        for filament in job["meta"].get("filaments") or []:
            problem = toolhead_color_problem(tools, filament.get("slot"), filament.get("color"))
            if problem:
                return problem.replace("toolhead", "roll") if printer.get("kind") == KIND_CC2 else problem
        return ""

    def _cmd_spread_plates(self, message):
        """Give the listed printers the plates of their type in turn: plate 1 to the first, plate 2 to the
        next, starting again at plate 1 when there are more printers than plates. A printer whose nozzle,
        loaded material or loaded color does not suit the plate due gets the next plate that suits it; a printer no plate
        suits is skipped and keeps what it had."""
        given, skipped = [], []
        with self.lock:
            turn = {}                               # printer type key -> index of the plate due next
            for printer_id in message.get("printer_ids") or []:
                printer = self.store.get(printer_id)
                if printer is None:
                    continue
                plates = self._plates_for(printer)
                if not plates:
                    continue
                key = plates[0]["key"]
                start = turn.get(key, 0)
                problem = ""
                for step in range(len(plates)):
                    job = plates[(start + step) % len(plates)]
                    why = self._loaded_problem(printer, job)
                    if why:
                        problem = problem or why
                        continue
                    self.picks[printer_id] = job["plate"]
                    turn[key] = (start + step + 1) % len(plates)
                    given.append("Plate %s \u2192 %s" % (job["plate"], printer["name"]))
                    break
                else:
                    skipped.append("%s (%s)" % (printer["name"], problem))
        text = ", ".join(given) if given else "No plate was given out."
        if skipped:
            text += ". Skipped: " + "; ".join(skipped) + "."
        self.post({"command": "spread_result", "ok": not skipped, "text": text})
        self._save_jobs()
        self.post_state()

    def _job_base_name(self, job):
        if not job["name"]:
            try:
                job["name"] = self._default_name() or ""
            except Exception:
                job["name"] = ""
        job["name"] = strip_model_suffix(job["name"])
        return job["name"] or "plate"

    def _job_view(self, job):
        meta = job["meta"]
        bits = []
        if meta.get("time_s") is not None:
            bits.append(_short_duration(meta["time_s"]))
        if meta.get("filament_g") is not None:
            bits.append("%.2f g" % meta["filament_g"])   # as OrcaSlicer shows it
        if meta.get("layers"):
            bits.append("%d layers" % meta["layers"])
        if meta.get("filament_type"):
            bits.append(meta["filament_type"].split(";")[0])
        if meta.get("size"):
            bits.append("%.1f MB" % (meta["size"] / 1048576.0))
        return {
            "id": job["id"], "ready": job["ready"], "error": job["error"], "stale": job["stale"], "key": job.get("key", ""),
            "plate": job.get("plate", 1),
            "objects": job.get("objects") or 0,
            "saved_as": self._saved_names.get(job.get("md5") or "", ""),
            **self._repeat_hint(job),
            "chosen": job is self._chosen_plate(job.get("key")),
            "display_name": self._job_base_name(job), "summary": " · ".join(bits),
            "time_s": meta.get("time_s"), "filament_g": meta.get("filament_g"),
            "printer_model": meta.get("printer_model", ""), "sliced_at": _clock(job["captured_at"]),
            "post_process": bool((meta.get("post_process") or "").strip()),
            "filaments": list(meta.get("filaments") or []),
            "nozzle": meta.get("nozzle_diameter"),
            "presets": " \u00b7 ".join(part for part in (meta.get("process_preset"), meta.get("filament_preset")) if part),
            "printers": [p["name"] for p in self.store.printers if model_matches(meta.get("printer_model"), p.get("model"))],
        }

    def _repeat_hint(self, job):
        """For a plate that is not in the library as this exact slice: how many times a plate of this name
        was sent before it was sliced, and the library plate of the same name for this printer type, if
        one is there. Both nudge toward sending from the library instead of slicing again."""
        if job.get("stale") or self._saved_names.get(job.get("md5") or ""):
            return {"sent_before": 0, "in_library": None}
        name = self._job_base_name(job)
        entry = library_match(self.library(), name, job["meta"].get("printer_model", ""))
        return {"sent_before": send_batches(self._send_index, name, before=job.get("captured_at")),
                "in_library": {"id": entry["id"], "item": entry.get("item", ""), "folder": entry.get("folder", ""),
                               "saved": time.strftime("%b %d", time.localtime(entry.get("saved_at") or 0))} if entry else None}

    def snapshot(self):
        with self.lock:
            # Another OrcaSlicer window may have saved printers, orders or library plates since.
            self.store.sync()
            self.orders.sync()
            self._refresh_debug()
            stamp = file_stamp(self.library_dir)
            if stamp != self._library_stamp:
                self._library_stamp, self._library_cache = stamp, None
            self._saved_names = {e["md5"]: e.get("item", "") for e in self.library() if e.get("md5")}
            self.runs.sync()          # for the "sent before" count on the sliced plates
            marker = (len(self.runs.runs), self.runs.runs[-1].get("started_at") if self.runs.runs else None)
            if marker != self._send_marker:
                self._send_marker, self._send_index = marker, send_index(self.runs.runs)
            if self.jobs:
                self._touch_slice_dir()
            job_for, plate_choices = {}, {}
            for printer in self.store.printers:
                match = self._job_for(printer)
                job_for[printer["id"]] = match["id"] if match else None
                plate_choices[printer["id"]] = [job["plate"] for job in self._plates_for(printer)]
            return {
                "command": "state",
                # Access codes and API keys never go to the panel's page: it only learns where one comes from
                # ("preset", "typed" or "" for none).
                "printers": [dict({k: p.get(k, "") for k in ("id", "name", "kind", "address", "model")}, nozzle=p.get("nozzle"),
                                  code_from=self.store.code_source(p["id"], "access_code"),
                                  key_from=self.store.code_source(p["id"], "api_key"))
                             for p in self.store.printers],
                "jobs": [self._job_view(job) for job in self.jobs],
                "job_for": job_for,
                # The plate numbers each card can pick from, and the cards that picked their own.
                "plate_choices": plate_choices,
                "picks": dict(self.picks),
                # Printer type key -> how many cleared plates can still come back.
                "restorable": self._restorable_counts(),
                # A slice for a printer outside the farm is not announced either.
                "slicing": self.slicing and (not (self.current or {}).get("model") or self._farm_model(self.current["model"])),
                "status": dict(self.status),
                "sends": dict(self.sends),
                "combos": self._combo_views(),
                "types": self._type_views(),
                "library": self._library_views(),
                "folders": self.library_folders(),
                "orders": self._order_views(),
                "order_plates": self._open_plates(),
                "toolhead_names": list(self.orders.toolhead_names),
                "storage": dict(self.storage),
                "maintenance": self._maint_views(),
                "cleanup": dict(self.store.cleanup, text=rule_text(self.store.cleanup)),
                "video_cleanup": dict(self.store.video_cleanup, text=rule_text(self.store.video_cleanup)),
                "version": self.version(),
                "newer": self.newer,
                # A shared file that was damaged (kept aside) or could not be read (nothing is saved over it).
                "problems": [p for p in (self.store.problem, self.orders.problem, self.runs.problem, self.maint.problem) if p],
                "current": dict(self.current) if self.current else None,
                "combo_note": dict(self.combo_note),
                "can_switch": self._apply_presets is not None,
                "auto_open": self.store.auto_open,
                "debug": self._debug_view(),
            }

    def _combo_views(self):
        current = self.current or {}
        views = []
        for key, combo in sorted(self.store.combos.items(), key=lambda item: item[1].get("label", "").lower()):
            active = (current.get("printer") == combo.get("printer") and current.get("process") == combo.get("process")
                      and list(current.get("filaments") or [])[:len(combo.get("filaments") or [])] == list(combo.get("filaments") or []))
            views.append({"key": key, "label": combo.get("label", key), "printer": combo.get("printer", ""),
                          "process": combo.get("process", ""), "filaments": list(combo.get("filaments") or []),
                          "active": bool(active),
                          "printers": [p["name"] for p in self.store.printers if model_key(p.get("model")) == key]})
        return views

    def _restorable_counts(self):
        counts = {}
        for entry in self._restorable():
            counts[entry["key"]] = counts.get(entry["key"], 0) + 1
        return counts

    def _type_views(self):
        """One row per printer type the user works with: its printers, its remembered presets and
        whether OrcaSlicer is set to that type right now. The panel adds the plate held for it."""
        current_key = model_key((self.current or {}).get("model") or "")
        combos = {view["key"]: view for view in self._combo_views()}
        rows = {}
        for printer in self.store.printers:
            key = model_key(printer.get("model"))
            if key:
                rows.setdefault(key, {"key": key, "label": printer.get("model", ""), "printers": []})["printers"].append(printer["name"])
        for key, combo in combos.items():
            rows.setdefault(key, {"key": key, "label": combo["label"], "printers": []})["label"] = combo["label"]
        for job in self.jobs:
            if job["ready"] and job.get("key") and not job.get("settled"):
                rows.setdefault(job["key"], {"key": job["key"], "label": job["meta"].get("printer_model", ""), "printers": []})
        for key, row in rows.items():
            row["combo"] = combos.get(key)
            row["selected"] = bool(current_key) and current_key == key
        return sorted(rows.values(), key=lambda row: row["label"].lower())

    def refresh_current(self):
        """Re-read OrcaSlicer's selected presets. UI thread only. Returns True when they changed."""
        if self._read_presets is None:
            return False
        try:
            current = self._read_presets()
        except Exception:
            return False
        if current != self.current:
            self.current = current
            return True
        return False

    def post_state(self):
        self.post(self.snapshot())

    # ---- panel messages (called on the UI thread: keep it quick) ------------------------------------
    def handle(self, message):
        command = (message or {}).get("command")
        handler = getattr(self, "_cmd_" + str(command), None)
        # Before any message, the first one included: a printer read without its code is refused.
        changed = self._refresh_preset_codes()
        if changed:
            with self.lock:
                self._storage_at.clear()          # read again with the code: an earlier read may have been refused
        if handler is not None:
            handler(message)
        if changed and command != "init":
            self.post_state()

    def _cmd_init(self, message):
        self.refresh_current()
        self.post_state()
        self.poll(force=True)
        focus, self._focus = self._focus, None
        if focus and time.time() - focus[1] < 60:
            self.post({"command": "focus", "id": focus[0]})   # the panel was opened by an alert's link

    def focus(self, printer_id):
        """Show this printer's card: an alert's "Show printer" link. The panel may still be loading, so
        it is told again when it says it is ready."""
        self._focus = (printer_id, time.time())
        self.post({"command": "focus", "id": printer_id})

    def _cmd_history(self, message):
        """The history log, newest first, with the printers in it for the filter."""
        events = self.events.entries()
        rows = [{"at": e.get("at"), "when": time.strftime("%b %d %H:%M", time.localtime(float(e.get("at") or 0))),
                 "printer": e.get("printer", ""), "kind": e.get("kind", ""), "level": e.get("level", "info"),
                 "part": e.get("part", ""), "file": e.get("file", ""), "reason": e.get("reason", ""),
                 "progress": e.get("progress"), "text": e.get("text", "")} for e in reversed(events[-1000:])]
        self.post({"command": "history", "events": rows, "total": len(events),
                   "printers": sorted({r["printer"] for r in rows if r["printer"]})})

    def _cmd_poll(self, message):
        if self.refresh_current():
            self.post_state()
        self._mark_running()
        if self.jobs:
            # On every poll, not only when the whole panel refreshes: an idle panel can go more than
            # SLICE_KEEP_S without a full refresh, and another window starting then removed this window's
            # sliced copies as abandoned (2026-11-30: plates held since the day before were gone).
            self._touch_slice_dir()
        self.poll()

    def _refresh_preset_codes(self, force=False):
        """Read the printers' access codes and API keys from OrcaSlicer's printer presets into memory.
        They are never written by Farm Send. UI thread only (panel messages); about every 30 s, so a code
        changed in a preset reaches the printer within a poll or two. True when a printer's code changed."""
        now = time.monotonic()
        if not force and now - getattr(self, "_codes_read_at", -1e9) < 30:
            return False
        self._codes_read_at = now
        try:
            if self._list_presets is not None:
                found = [preset_to_printer(preset) for preset in self._list_presets()]
            else:
                found = [printer for folder in self.preset_dirs for printer in presets_to_printers(folder)]
        except Exception:
            return False
        codes = {}
        for printer in found:
            if printer and (printer.get("access_code") or printer.get("api_key")):
                codes.setdefault(printer["address"], {"access_code": printer.get("access_code") or "",
                                                       "api_key": printer.get("api_key") or ""})
        with self.lock:
            if self.store.stale_on_disk:
                # A file written by an earlier version still holds codes: rewrite it without them.
                try:
                    self.store.sync()
                    self.store.save()
                except (FarmError, OSError):
                    pass
            return self.store.set_preset_codes(codes)

    def _mark_running(self):
        """Note in shared storage, about once a minute, which Farm Send this open panel runs. A later
        version uses it to warn about older windows still open (planned print queue)."""
        now = time.monotonic()
        if now - getattr(self, "_marked_at", -1e9) < 60:
            return
        self._marked_at = now
        folder = os.path.join(self.storage_dir, "windows")
        try:
            os.makedirs(folder, exist_ok=True)
            replace_private(os.path.join(folder, os.path.basename(self.slice_dir) + ".json"),
                            json.dumps({"version": self.version(), "seen": time.time()}))
            for name in os.listdir(folder):       # marks of windows gone for a day
                path = os.path.join(folder, name)
                if name.endswith(".json") and time.time() - os.path.getmtime(path) > 86400:
                    self._remove_file(path)
        except OSError:
            pass

    def report_text(self):
        """Facts worth pasting into a trouble report. No printer names, addresses, codes or keys."""
        lines = ["Farm Send %s" % globals().get("PLUGIN_VERSION", "dev"), "System: %s" % sys.platform,
                 "OrcaSlicer version: (Help > About)", ""]
        with self.lock:
            printers = [dict(p) for p in self.store.printers]
            status, sends = dict(self.status), dict(self.sends)
            lines.append("Library plates: %d, open orders: %d" % (len(self._library_views()), len(self.orders.orders)))
        lines.append("Printers: %d" % len(printers))
        for number, printer in enumerate(printers, 1):
            state = status.get(printer["id"]) or {}
            lines.append("%d. %s (%s): %s" % (number, printer.get("model") or "unknown model", printer.get("kind", ""),
                                              state.get("state_text") or state.get("state") or "not checked yet"))
            for label, text in (("error", state.get("error")), ("notice", (state.get("notice") or {}).get("text")),
                                ("last send", (sends.get(printer["id"]) or {}).get("text"))):
                if text:
                    lines.append("   %s: %s" % (label, text))
        return "\n".join(lines)

    def _cmd_runs(self, message):
        """The history of prints the panel started, newest first, with a count per printer."""
        self.runs.sync()
        rows, totals = [], {}
        for run in reversed(self.runs.runs[-300:]):
            took = (run["ended_at"] - run["started_at"]) if run.get("ended_at") else None
            rows.append({"when": time.strftime("%b %d %H:%M", time.localtime(run.get("started_at") or 0)),
                         # Older entries kept OrcaSlicer's copy suffix ("part.stl_2"); shown clean.
                         "printer": run.get("printer", ""), "item": strip_model_suffix(run.get("item") or "") or part_name(run.get("file", "")),
                         "parts": run.get("kept") or run.get("parts"), "of": run.get("parts") if run.get("kept") else None,
                         "result": run.get("result") or "open", "good": run.get("good"), "reason": run.get("reason"),
                         "took": _short_duration(took) if took else "", "source": run.get("source", ""),
                         "pauses": [p.get("reason") or "no reason given" for p in run.get("pauses") or []],
                         "paused": _short_duration(sum(max(0.0, float(p.get("resumed_at") or run.get("ended_at") or time.time()) - float(p.get("at") or 0))
                                                      for p in run.get("pauses") or [])) if run.get("pauses") else ""})
        for run in self.runs.runs:
            row = totals.setdefault(run.get("printer") or "?", {"started": 0, "finished": 0, "failed": 0, "not_printer": 0, "pauses": 0})
            row["started"] += 1
            row["pauses"] += len(run.get("pauses") or [])
            if run.get("result") == "finished":
                row["finished"] += 1
            elif run.get("result") in ("cancelled", "error", "stopped"):
                # Stopped by the user's own mistake or for another reason (told at Bed cleared): not the printer's.
                row["not_printer" if run.get("reason") in ("operator", "other") else "failed"] += 1
        self.post({"command": "runs", "runs": rows, "total": len(self.runs.runs),
                   "printers": [dict(name=name, **row) for name, row in sorted(totals.items())]})

    def _cmd_report(self, message):
        self.post({"command": "report", "text": self.report_text()})

    def _cmd_bed_cleared(self, message):
        """The user took the finished print off this printer's bed."""
        printer_id = message.get("id")
        counted = None
        with self.lock:
            if self.store.get(printer_id) is None:
                return
            self.beds.set(printer_id, False)
            before = self.status.get(printer_id) or {}
            ended, ended_file = before.get("ended") or "", before.get("last_job_file") or before.get("filename") or ""
            job = before.get("last_job")
            if job:
                self.bed_jobs.set(printer_id, job)
            else:
                # The printer's newest job is unknown right now: the next status read notes it afresh,
                # instead of comparing against a job from before this clear.
                self.bed_jobs.forget(printer_id)
            # Clearing the bed is the user saying they have seen how the print ended, so the note
            # about it leaves the card too. A printer that is free should not show its last file.
            had_note = self.notices.pop(printer_id, None) is not None
            self._notes_cleared[printer_id] = time.time()
            status = self.status.get(printer_id)
            if status is not None:
                status = dict(status, needs_clearing=False)
                if status.get("state") == "idle":
                    status["state_text"] = quiet_idle(status.get("state_text"))
                status.pop("notice", None)
                self.status[printer_id] = status
        self._save_notices()          # also when this window had no note: another window may have saved one
        if status is not None:
            self.post({"command": "status", "id": printer_id, "status": status})
        # How that print ended, and for a stop why (the user's answer): the printer's print results.
        reason = message.get("reason")
        printer = self.store.get(printer_id) or {}

        def note(entry):
            entry = entry or maint_entry(printer.get("kind"), model=printer.get("model") or "")
            maint_log_outcome(entry, ended, reason, ended_file)
            return entry
        noted = self.maint.change(printer_id, note)
        why = {"failed": "the print failed", "operator": "my mistake", "other": "other reason"}.get(outcome_reason(ended, reason) or "", "")
        self.events.add(printer, "cleared", "%s: bed cleared%s" % (printer.get("name", ""), (", " + why) if why else ""),
                        part=part_name(ended_file) if ended_file else "", filename=ended_file, reason=why)
        if ended in ("cancelled", "stopped", "error"):
            self.runs.reason(printer_id, outcome_reason(ended, reason), ended_file)
        if noted is not None:
            self.post({"command": "maintenance", "id": printer_id, "maintenance": self._maint_view(printer, noted)})
        elif ended:
            # 0.6.12 and older dropped this without a word when the maintenance file was busy or unreadable.
            self._notify("error", "Farm Send: %s: how the last print ended could not be saved to the maintenance "
                         "record (the file is busy in another OrcaSlicer window or cannot be read). Print history "
                         "has it." % printer.get("name", ""))
        if message.get("good") is not None:
            # This bed held a plate of an order: how many came out good. Counted after the bed is cleared (a
            # count that fails never keeps a bed from being cleared) and outside self.lock, since it waits
            # for the orders lock that every OrcaSlicer window shares.
            try:
                good = int(message.get("good"))
            except (TypeError, ValueError):
                good = None
            if good is not None:
                self.runs.good(printer_id, good)          # the print history keeps it whatever the order does
                try:
                    counted = self.orders.count(printer_id, good)
                except (FarmError, OSError) as error:
                    self._notify("error", "Farm Send: the bed is cleared, but the order's good parts were not counted: %s" % error)
        if counted is not None:
            self.post_state()

    def _cmd_refresh(self, message):
        """Refresh button: ask now instead of waiting for the next timed poll. One printer, or all."""
        printer_id = message.get("id")
        self.poll(force=True, only=printer_id if isinstance(printer_id, str) and printer_id else None)

    def _set_combo_note(self, text, ok=True, busy=False):
        with self.lock:
            self.combo_note = {"text": text, "ok": ok, "busy": busy}

    def _cmd_save_combo(self, message):
        self.refresh_current()
        current = self.current or {}
        try:
            if not current.get("model"):
                raise FarmError("Select a printer preset in OrcaSlicer first")
            self.store.set_combo(current["model"], current.get("printer"), current.get("process"), current.get("filaments"))
            self._set_combo_note("Saved the current presets for %s." % current["model"])
        except FarmError as error:
            self._set_combo_note(str(error), ok=False)
        except OSError as error:
            self._set_combo_note("Could not save: %s" % (error.strerror or error), ok=False)
        self.post_state()

    def _cmd_delete_combo(self, message):
        try:
            self.store.remove_combo(message.get("key"))
            self._set_combo_note("")
        except OSError as error:
            self._set_combo_note("Could not save: %s" % (error.strerror or error), ok=False)
        self.post_state()

    def _cmd_load_combo(self, message):
        combo = self.store.combos.get(message.get("key"))
        if combo is None or self._apply_presets is None:
            return
        with self.lock:
            if self.combo_note.get("busy"):
                return
            self.combo_note = {"text": "Switching presets to %s..." % combo.get("label", ""), "ok": True, "busy": True}
        self.post_state()
        self._spawn(self._load_combo_worker, dict(combo))

    def _load_combo_worker(self, combo):
        try:
            skipped = self._apply_presets(combo) or []
            text = "Presets set for %s. Slice the plate." % combo.get("label", "")
            if skipped:
                text += " Not applied: %s." % "; ".join(skipped)
            self._set_combo_note(text, ok=not skipped)
        except Exception as error:
            debug("error", "switching presets: %s" % debug_trace())
            self._set_combo_note("Presets not switched: %s" % error, ok=False)
        # The selection is re-read on the next poll, which runs on the UI thread.
        self.post_state()

    def _with_saved_secrets(self, incoming):
        """The form sends a code or key only when one is typed: an empty field keeps the saved one."""
        incoming = dict(incoming or {})
        existing = self.store.get(incoming.get("id")) if incoming.get("id") else None
        if existing is not None:
            for key in ("access_code", "api_key"):
                if not str(incoming.get(key) or "").strip() and existing.get(key):
                    incoming[key] = existing[key]
        return incoming

    def _cmd_test_printer(self, message):
        try:
            sent = self._with_saved_secrets(message.get("printer"))
            printer = validate_printer(dict(sent, model=sent.get("model") or "?"))
            info = make_client(printer, timeout=4).identify()
            model = info.get("model", "")
            text = "Connected: %s%s" % (model or "printer", (" · firmware " + info["firmware"]) if info.get("firmware") else "")
            self.post({"command": "form_result", "ok": True, "text": text, "model": model})
        except FarmError as error:
            self.post({"command": "form_result", "ok": False, "text": str(error)})
        except PermissionError:
            self.post({"command": "form_result", "ok": False, "text": "OrcaSlicer blocked the connection. Approve the prompt and test again."})

    def _cmd_save_printer(self, message):
        incoming = self._with_saved_secrets(message.get("printer"))
        # The edit form shows only some fields: keep the others (the nozzle size from the presets or the
        # printer, test ports) instead of dropping them on every edit.
        existing = self.store.get(incoming.get("id")) if isinstance(incoming, dict) and incoming.get("id") else None
        if existing is not None and isinstance(incoming, dict):
            kept = dict(existing)
            if incoming.get("address") and host_of(str(incoming["address"])) != host_of(str(existing.get("address") or "")):
                kept.pop("nozzle", None)      # another printer now: its nozzle size is learnt or imported afresh
                kept.pop("nozzle_learnt", None)
            incoming = dict(kept, **incoming)
        try:
            with self.lock:                   # the status reads may learn a nozzle size at the same moment
                printer = self.store.upsert(incoming)
        except FarmError as error:
            self.post({"command": "form_result", "ok": False, "text": str(error)})
            return
        except OSError as error:
            self.post({"command": "form_result", "ok": False, "text": "Could not save: %s" % (error.strerror or error)})
            return
        with self.lock:
            self.status.pop(printer["id"], None)
            self._status_at.pop(printer["id"], None)
        self.post({"command": "form_result", "ok": True, "saved": True, "text": "Saved"})
        self.post_state()
        self.poll(force=True)

    def _cmd_delete_printer(self, message):
        printer_id = message.get("id")
        with self.lock:
            if self.sends.get(printer_id, {}).get("active"):
                return
            self.store.remove(printer_id)
            had_note = printer_id in self.notices
            for table in (self.status, self._status_at, self.sends, self._watched, self.notices, self.storage, self._storage_at):
                table.pop(printer_id, None)
            self.cleaned.forget(printer_id)
            self.beds.forget(printer_id)
            self._notes_cleared[printer_id] = time.time()
            self.bed_jobs.forget(printer_id)
        self.maint.change(printer_id, lambda entry: None)
        if had_note:
            self._save_notices()
        self.post_state()

    def _cmd_import_presets(self, message):
        self._refresh_preset_codes(force=True)
        added, seen = [], {p["address"] for p in self.store.printers}
        candidates = []
        if self._list_presets is not None:
            try:
                candidates = [printer for printer in (preset_to_printer(preset) for preset in self._list_presets()) if printer]
            except Exception:
                candidates = []
        else:
            for folder in self.preset_dirs:
                candidates += presets_to_printers(folder)
        for candidate in candidates:
            if candidate["address"] in seen:
                # Already saved: only fill in a nozzle size it does not have yet.
                for known in self.store.printers:
                    if known["address"] == candidate["address"] and candidate.get("nozzle") and not known.get("nozzle"):
                        try:
                            self.store.upsert(dict(known, nozzle=candidate["nozzle"]))
                        except (FarmError, OSError):
                            pass
                continue
            try:
                self.store.upsert(candidate)
            except (FarmError, OSError):
                continue
            seen.add(candidate["address"])
            added.append("%s (%s)" % (candidate["name"], candidate["address"]))
        if added:
            text = "Added %d printer%s from your printer presets:" % (len(added), "" if len(added) == 1 else "s")
        else:
            text = ("No new printers found. Import reads user printer presets that have a printer address set, "
                    "for Centauri Carbon 2 and Snapmaker printers.")
        self.post({"command": "import_result", "text": text, "added": added})
        self.post_state()
        self.poll(force=True)

    def _cmd_cancel_send(self, message):
        event = self._cancel.get(message.get("id"))
        if event is not None:
            event.set()

    def _cmd_send(self, message):
        """Send to each listed printer the plate that was sliced for its type."""
        start = bool(message.get("start"))
        options = message.get("options") or {}
        work = []
        with self.lock:
            names = {}
            for printer_id in message.get("printer_ids") or []:
                printer = self.store.get(printer_id)
                if printer is None:
                    continue
                if self.sends.get(printer_id, {}).get("active"):
                    continue
                if start and self.beds.get(printer_id) and self.status.get(printer_id, {}).get("state") == "idle":
                    self._set_send(printer_id, False, "Not started: clear the bed, then click Bed cleared.", ok=False)
                    continue
                job = self._job_for(printer)
                if job is None:
                    other = next((j for j in self.jobs if j["ready"]), None)
                    if other is not None:
                        problem = "Blocked: no plate sliced for %s (the sliced plate is for %s)" % (
                            printer.get("model"), other["meta"].get("printer_model") or "another printer")
                    else:
                        problem = "No sliced plate for this printer type. Slice one first."
                    self._set_send(printer_id, False, problem, ok=False)
                    continue
                wrong = nozzle_mismatch(job["meta"].get("nozzle_diameter"), printer.get("nozzle"))
                if wrong:
                    self._set_send(printer_id, False, "Blocked: %s." % wrong, ok=False)
                    continue
                mine = dict(options)
                if start and printer.get("kind") == KIND_CC2:
                    # The rolls picked in the dialog (0.6.1: card sends too; 0.6.2: any filament, any roll).
                    used = job["meta"].get("filaments") or []
                    tools = (self.status.get(printer_id) or {}).get("tools") or []
                    problem, color_only, mapping = roll_plan(used, roll_choice(message, used), tools, options.get("any_color"))
                    if problem:
                        self._set_send(printer_id, False, "Not started: %s. %s" % (problem, "Pick the roll with that color, or confirm the loaded color."
                                       if color_only else "Pick another roll, or use Upload only."), ok=False)
                        continue
                    if mapping:
                        mine["toolhead_map"] = mapping
                elif start and printer.get("kind") == KIND_MOONRAKER and roll_choice(message, job["meta"].get("filaments") or [], "toolheads", None):
                    # Toolheads picked in the dialog (0.6.2), with the same rules as the rolls of a CC2.
                    used = job["meta"].get("filaments") or []
                    tools = (self.status.get(printer_id) or {}).get("tools") or []
                    problem, color_only, mapping = roll_plan(used, roll_choice(message, used, "toolheads", None), tools,
                                                             options.get("any_color"), word="toolhead")
                    if problem:
                        self._set_send(printer_id, False, "Not started: %s. %s" % (problem, "Pick the toolhead with that color, or confirm the loaded color."
                                       if color_only else "Pick another toolhead, or use Upload only."), ok=False)
                        continue
                    mine["toolhead_map"] = mapping
                elif start:
                    # The same check a library send makes: a plate sliced for one material must not start
                    # on a printer that reports another loaded where the plate prints from (2026-11-29: PLA
                    # clips started on two CC2s holding PETG). Upload only stays possible.
                    tools = (self.status.get(printer_id) or {}).get("tools") or []
                    problem = ""
                    for filament in job["meta"].get("filaments") or []:
                        problem = problem or toolhead_problem(tools, filament.get("slot"), filament.get("type"), filament.get("preset"))
                    if problem:
                        if printer.get("kind") == KIND_CC2:
                            problem = problem.replace("toolhead", "roll")
                        self._set_send(printer_id, False, "Not started: %s. Slice for the loaded filament, or use Upload only." % problem, ok=False)
                        continue
                    # Right material, clearly different color: a farm print in the wrong color is a wasted print,
                    # so it starts only when the user confirmed the loaded color in the dialog (2026-12-01, both
                    # printer types; the library send checks the same way).
                    if not options.get("any_color"):
                        for filament in job["meta"].get("filaments") or []:
                            problem = problem or toolhead_color_problem(tools, filament.get("slot"), filament.get("color"))
                        if problem:
                            if printer.get("kind") == KIND_CC2:
                                problem = problem.replace("toolhead", "roll")
                            self._set_send(printer_id, False, "Not started: %s. Load that color, or confirm the loaded color." % problem, ok=False)
                            continue
                if job["id"] not in names:
                    # One file name per plate, fixed now so every printer of that type gets the same one.
                    meta = job["meta"]
                    parts = [self._job_base_name(job)]
                    if meta.get("filament_type"):
                        parts.append(meta["filament_type"].split(";")[0])
                    if meta.get("time_s"):
                        parts.append(_short_duration(meta["time_s"]))
                    names[job["id"]] = job_filename("_".join(parts))
                self._cancel[printer_id] = threading.Event()
                self._set_send(printer_id, True, "Preparing...", percent=0)
                # An upload only onto a printer that could not print the plate as loaded says so in its
                # result, so "Uploaded" is not read as "ready to print" (2026-12-01: CC2-2 lacked the gray roll).
                unfit = "" if start else self._loaded_problem(printer, job)
                work.append((dict(printer), {"path": job["path"], "name": names[job["id"]], "unfit": unfit,
                                             "item": self._job_base_name(job),
                                             "slots": [f.get("slot") for f in job["meta"].get("filaments") or []]}, mine))
        for printer, snapshot, mine in work:
            self._spawn(self._send_worker, printer, snapshot, start, mine)

    def _set_send(self, printer_id, active, text, percent=None, ok=None, started=False, file="", warn=False):
        entry = {"active": active, "text": text, "percent": percent, "ok": ok, "started": started, "file": file,
                 "warn": warn, "at": time.monotonic()}
        if not active or percent in (None, 0, 100):       # not every upload percent
            printer = self.store.get(printer_id) or {}
            debug("send", '%s: "%s"%s%s' % (printer.get("name", printer_id), text,
                                           "" if ok is None else (" ok" if ok else " FAILED"),
                                           (' file="%s"' % file) if file else ""))
        with self.lock:
            self.sends[printer_id] = entry
        self.post({"command": "send", "id": printer_id, "send": entry})

    def _send_worker(self, printer, snapshot, start, options):
        printer_id, name = printer["id"], printer["name"]
        cancel = self._cancel.get(printer_id) or threading.Event()
        order = snapshot.get("order")
        # began: this window holds the printer's pending start. sent: the start call was made; from then on a
        # failure that is not the printer's own refusal may have started the print (a lost answer looks the
        # same as a connection that never opened). done: the start succeeded and the order plate was handed
        # to confirm (which may still fail; that is reported, not retried).
        began = sent = done = succeeded = refused = limit_failed = False
        run_id = None
        job = None
        remote = ""
        try:
            if not os.path.exists(snapshot["path"]):
                raise FarmError("That sliced plate was replaced by a newer slice. Send again.")
            client = make_client(printer)
            if printer.get("kind") == KIND_CC2:
                # A CC2 refuses files while it prints (a bare HTTP 400 after the whole upload): say so first.
                now_state = client.status()
                if now_state.get("state") != "idle":
                    raise NotStarted("Not sent: a Centauri Carbon 2 takes files only when idle, and %s is %s. "
                                     "Send it when the print is done." % (name, str(now_state.get(
                                         "state_text") or now_state.get("state") or "busy").lower()))
            last = [0.0]

            def progress(sent, total):
                now = time.monotonic()
                if now - last[0] >= 0.25 or sent >= total:
                    last[0] = now
                    self._set_send(printer_id, True, "Uploading %d%%" % (100 * sent // max(1, total)), percent=100.0 * sent / max(1, total))

            self._set_send(printer_id, True, "Uploading 0%", percent=0)
            remote = client.upload(snapshot["path"], snapshot["name"], progress=progress, cancelled=cancel.is_set)
            # Messages name the part, not the long file name; the file name stays on hover.
            label = snapshot.get("item") or remote
            if not start:
                unfit = snapshot.get("unfit")
                self._set_send(printer_id, False, "Uploaded %s%s" % (label, ", not started: %s" % unfit if unfit else ""),
                               ok=True, file=remote, warn=bool(unfit))
                self._notify("info", "Farm Send: uploaded %s to %s" % (label, name))
                self.events.add(printer, "uploaded", "%s: uploaded %s" % (name, label), part=label, filename=remote)
                return
            if cancel.is_set():
                raise FarmError("Cancelled after upload. The file is on the printer but was not started.")
            self._set_send(printer_id, True, "Starting print...", percent=100)
            status = client.status()
            if not can_start(status):
                raise FarmError("Uploaded, but not started: the printer is %s." % status.get("state_text", status.get("state")).lower())
            known, job = self.bed_jobs.get(printer_id), status.get("last_job")
            # (job is also the baseline that tells later whether an uncertain start ran.)
            if known and job and job != known:
                self.beds.set(printer_id, True)
                raise FarmError("Uploaded, but not started: %s ran a print Farm Send did not see since its bed was "
                                "cleared. Check the bed, then click Bed cleared." % name)
            # No other window starts on this printer meanwhile; ref and job let any window settle the order plate.
            self.starts.begin(printer_id, remote, ref=(order or {}).get("ref"), job=job, keep=bool(snapshot.get("keep")))
            began = True
            # Which filament numbers the file prints with: a CC2 is told which roll each one uses.
            extra = {}
            if printer.get("kind") == KIND_CC1:
                # The Centauri Carbon is told which plate is on the bed; the slicer wrote it into the file.
                extra["bed_type"] = parse_gcode_meta(snapshot["path"]).get("bed_type") or ""
            # Print history gets the print before the request, so a crash after it still leaves a record
            # (0.6.12 and older wrote it after the start). A start that certainly did not happen removes it.
            try:
                run_id = self.runs.start(printer, remote, item=snapshot.get("item") or snapshot.get("name") or "",
                                         parts=snapshot.get("parts"), kept=snapshot.get("keep"),
                                         source=snapshot.get("source", "sliced"), toolhead=snapshot.get("toolhead"))
            except Exception:       # noqa: BLE001 - a history write never stops a print
                debug("error", "print history before start: %s" % debug_trace())
            sent = True
            how = client.start_print(remote, dict(options or {}, filament_slots=[s for s in snapshot.get("slots") or [] if s], **extra))
            note = ""
            if how and how.startswith("roll"):
                note = " from %s" % how
            elif how == "standard":
                # Only Snapmaker firmware takes start options. Say so instead of implying they applied.
                note = ". This printer does not accept start options, so bed leveling and time-lapse follow its own settings"
            if snapshot.get("keep"):
                self._set_send(printer_id, True, "Started. Telling the printer to print %d part%s only..." % (
                    snapshot["keep"], "" if snapshot["keep"] == 1 else "s"), percent=100)
                try:
                    kept, total = client.keep_parts(snapshot["keep"], cancelled=cancel.is_set)
                except Exception as error:      # noqa: BLE001 - any failure: the skips are unconfirmed
                    # Unconfirmed skips would print the whole plate, so stop it here.
                    try:
                        client.cancel_print()
                        stopped = "The print was cancelled."
                    except FarmError:
                        stopped = "CANCEL IT ON THE PRINTER: it may print the whole plate."
                    raise FarmError("Could not limit the plate to %d parts (%s). %s" % (snapshot["keep"], error, stopped))
                note = ": printing %d of %d parts%s" % (kept, total, note)
                snapshot["kept"] = kept
            if order:
                # Reserved when the start was decided; now printing, with the count the printer kept. The print
                # runs whatever happens to this bookkeeping, so a failure here is reported, never as a failed start.
                done = True
                try:
                    self.orders.confirm(order["ref"], parts=snapshot.get("kept"), filename=remote)
                except Exception as error:      # noqa: BLE001 - the print started; never report it as failed
                    self._notify("error", "Farm Send: %s started, but the order could not be updated (%s). "
                                 "Check the order's count." % (name, error))
                if snapshot.get("keep"):
                    self.starts.clear(printer_id)      # the status reads left this plate to us: settled now
                self.post_state()
            succeeded = True
            self._set_send(printer_id, False, "Started %s%s" % (label, note), ok=True, started=True, file=remote)
            self._notify("info", "Farm Send: %s started printing %s" % (name, label))
            self.events.add(printer, "started", "%s started printing %s" % (name, label), part=label, filename=remote)
        except FarmError as error:
            text = str(error)
            # A printer's own refusal, or a check before the request, means nothing started. A part-skip
            # that could not be confirmed cancelled the print, which may have left parts on the bed.
            refused = isinstance(error, NotStarted) or text.startswith(("Not started", "Could not limit"))
            limit_failed = text.startswith("Could not limit")
            if limit_failed:
                self.beds.set(printer_id, True)
            elif sent and not refused:
                # The request went out but the answer was lost: the printer may well be printing.
                text = "%s may have started printing (%s). Check the printer. Farm Send starts nothing else there until it reports printing, or for %d minutes." % (
                    name, text, START_PENDING_S // 60)
            self._set_send(printer_id, False, text, ok=False)
            self._notify("error", "Farm Send: %s: %s" % (name, text))
        except PermissionError:
            refused = True          # OrcaSlicer itself stopped the connection: nothing reached the printer
            self._set_send(printer_id, False, BLOCKED_TEXT, ok=False)
        except FileNotFoundError:
            # A re-slice for this printer type, or closing the project, removed the copy mid-upload.
            self._set_send(printer_id, False, "The sliced plate was replaced or closed during the upload. Send again.", ok=False)
        except OSError as error:
            self._set_send(printer_id, False, "Cannot read the sliced G-code: %s" % (error.strerror or error), ok=False)
        except Exception as error:  # never leave a card stuck on "Uploading"
            debug("error", "send: %s" % debug_trace())
            self._set_send(printer_id, False, "Unexpected error: %s" % error, ok=False)
        finally:
            uncertain = sent and not refused and not succeeded
            try:
                if began and not succeeded:
                    if uncertain:
                        # It may be printing: keep others off it. The status reads settle it, and the order
                        # plate with it: printing this file, or a newer job that printed it = started; idle and
                        # not having run it after START_PENDING_S = not started.
                        self.starts.uncertain(printer_id, remote, ref=(order or {}).get("ref"), job=job)
                    else:
                        self.starts.clear(printer_id)        # nothing started: the printer is free again
                if run_id and not succeeded and not uncertain and not limit_failed:
                    self.runs.drop(run_id)                   # certainly not started: no print to record
                if order and not done:
                    if limit_failed:
                        # The part-skip could not be confirmed and the print was cancelled: parts may be on
                        # the bed, and Bed cleared asks how many came out good.
                        self.orders.confirm(order["ref"], filename=remote)
                    elif not uncertain:
                        self.orders.release(order["ref"])    # nothing printed for the order
                    self.post_state()
            except Exception:       # noqa: BLE001 - bookkeeping must never leave the card stuck
                debug("error", "send bookkeeping: %s" % debug_trace())
            self._cancel.pop(printer_id, None)
            self.poll(force=True, only=printer_id)
            self.check_storage(force=True, only=printer_id)

    # ---- library: plates kept for reprinting -------------------------------------------------------
    def library(self):
        """Every kept plate, read from the folder. Each plate is a G-code file with a small JSON file
        next to it; there is no index to drift out of step. A plate whose G-code is missing is skipped."""
        if self._library_cache is None:
            entries = []
            try:
                names = sorted(os.listdir(self.library_dir))
            except OSError:
                names = []
            for name in names:
                if not name.endswith(".json"):
                    continue
                try:
                    with open(os.path.join(self.library_dir, name), "r", encoding="utf-8") as handle:
                        entry = json.load(handle)
                except (OSError, ValueError):
                    continue
                path = os.path.join(self.library_dir, name[:-5] + ".gcode")
                if isinstance(entry, dict) and entry.get("id") == name[:-5] and os.path.isfile(path):
                    if "objects" not in entry:          # kept before part counts were recorded: count once
                        try:
                            entry["objects"] = count_objects(path)
                            replace_private(os.path.join(self.library_dir, name), json.dumps(entry, indent=1))
                        except OSError:
                            entry.pop("objects", None)
                    entries.append(dict(entry, path=path))
            entries.sort(key=lambda entry: (str(entry.get("folder", "")).lower(), str(entry.get("item", "")).lower(),
                                            entry.get("parts") or 0))
            self._library_cache = entries
        return self._library_cache

    FOLDERS_FILE = "folders.json"   # folders the user made, so an empty one is still there
    FOLDER_SEP = " / "              # a folder inside a folder is a path: "Clips / Vertical"
    FOLDER_DEPTH = 4

    @classmethod
    def folder_path(cls, value):
        """A folder path as typed, tidied: parts trimmed, empty parts dropped, depth and length capped."""
        parts = [" ".join(part.split())[:40] for part in str(value or "").split("/")]
        return cls.FOLDER_SEP.join([part for part in parts if part][:cls.FOLDER_DEPTH])

    @classmethod
    def _under(cls, path, folder):
        """path is folder itself or somewhere inside it."""
        return path == folder or path.startswith(folder + cls.FOLDER_SEP)

    def library_folders(self):
        """Every folder, sorted: the ones made by hand plus any a kept plate names."""
        names = set()
        try:
            with open(os.path.join(self.library_dir, self.FOLDERS_FILE), "r", encoding="utf-8") as handle:
                names = {str(n) for n in json.load(handle) if isinstance(n, str) and n}
        except (OSError, ValueError, TypeError):
            pass
        names |= {e["folder"] for e in self.library() if e.get("folder")}
        for name in list(names):            # a folder's parents exist too
            parts = name.split(self.FOLDER_SEP)
            names |= {self.FOLDER_SEP.join(parts[:depth]) for depth in range(1, len(parts))}
        return sorted(names, key=str.lower)

    def _save_folders(self, names):
        os.makedirs(self.library_dir, exist_ok=True)
        replace_private(os.path.join(self.library_dir, self.FOLDERS_FILE), json.dumps(sorted(set(names), key=str.lower)))
        self._library_cache = None

    def _move_folder(self, old, new):
        """Everything in folder old, at any depth, goes to the same place under new ("" = top level)."""
        moved = lambda path: (new + path[len(old):]).lstrip(" /") if new else path[len(old):].lstrip(" /")
        for entry in self.library():
            if self._under(entry.get("folder", ""), old):
                saved = {k: v for k, v in entry.items() if k != "path"}
                saved["folder"] = self.folder_path(moved(entry["folder"]))
                replace_private(os.path.join(self.library_dir, entry["id"] + ".json"), json.dumps(saved, indent=1))
        self._library_cache = None
        return moved

    def _cmd_library_folder(self, message):
        """action add / rename / remove. name and new are full paths. Removing a folder keeps what is
        in it: its plates and its subfolders move up into the folder that held it."""
        name, new, action = self.folder_path(message.get("name")), self.folder_path(message.get("new")), message.get("action")
        folders = self.library_folders()
        try:
            if action == "add":
                if not name:
                    raise FarmError("Give the folder a name")
                self._save_folders(folders + [name])
            elif action in ("rename", "remove") and name in folders:
                if action == "rename":
                    if not new:
                        raise FarmError("Give the folder a name")
                    if self._under(new, name) and new != name:
                        raise FarmError("A folder cannot be moved into itself")
                else:
                    new = self.FOLDER_SEP.join(name.split(self.FOLDER_SEP)[:-1])      # its parent, or the top level
                moved = self._move_folder(name, new)
                kept = [f for f in folders if not self._under(f, name)]
                inside = [self.folder_path(moved(f)) for f in folders if self._under(f, name) and (action == "rename" or f != name)]
                self._save_folders([f for f in kept + inside if f])
            self.post({"command": "library_result", "ok": True, "text": ""})
        except FarmError as error:
            self.post({"command": "library_result", "ok": False, "text": str(error)})
        except OSError as error:
            self.post({"command": "library_result", "ok": False, "text": "Could not save: %s" % (error.strerror or error)})
        self.post_state()

    def _library_views(self):
        views = []
        for entry in self.library():
            bits = []
            if entry.get("time_s") is not None:
                bits.append(_short_duration(entry["time_s"]))
            if entry.get("filament_g") is not None:
                bits.append("%.2f g" % entry["filament_g"])
            if entry.get("layers"):
                bits.append("%d layers" % entry["layers"])
            views.append({"id": entry["id"], "item": entry.get("item", ""), "parts": entry.get("parts") or 0,
                          "folder": entry.get("folder", ""),
                          # A part count can be chosen when every part is labelled on its own.
                          "countable": bool(entry.get("parts")) and entry.get("objects") == entry.get("parts") and entry["parts"] > 1,
                          "key": entry.get("key", ""), "printer_model": entry.get("printer_model", ""),
                          "summary": " \u00b7 ".join(bits), "filaments": list(entry.get("filaments") or []),
                          "presets": entry.get("presets", ""), "saved_at": entry.get("saved_at") or 0,
                          "nozzle": entry.get("nozzle_diameter"),
                          "printers": [p["id"] for p in self.store.printers
                                       if model_matches(entry.get("printer_model"), p.get("model"))]})
        return views

    @staticmethod
    def _library_fields(message):
        """Item name, parts count and folder as typed, tidied. Raises FarmError when unusable."""
        item = " ".join(str(message.get("item") or "").split())[:80]
        folder = FarmApp.folder_path(message.get("folder"))
        try:
            parts = int(message.get("parts"))
        except (TypeError, ValueError):
            parts = 0
        if not item:
            raise FarmError("Give the item a name")
        if not 1 <= parts <= 9999:
            raise FarmError("Enter how many parts are on this plate")
        return item, parts, folder

    def _cmd_library_edit(self, message):
        """Rename a kept plate, correct its parts count, or move it to another folder."""
        entry = next((e for e in self.library() if e["id"] == message.get("id")), None)
        try:
            if entry is None:
                raise FarmError("That library plate no longer exists.")
            item, parts, folder = self._library_fields(message)
            saved = {k: v for k, v in entry.items() if k != "path"}
            saved.update(item=item, parts=parts, folder=folder)
            replace_private(os.path.join(self.library_dir, entry["id"] + ".json"), json.dumps(saved, indent=1))
            self._library_cache = None
            self.post({"command": "library_result", "ok": True, "text": "Updated %s x%d." % (item, parts)})
        except FarmError as error:
            self.post({"command": "library_result", "ok": False, "text": str(error)})
        except OSError as error:
            self.post({"command": "library_result", "ok": False, "text": "Could not save: %s" % (error.strerror or error)})
        self.post_state()

    def _library_keep(self, job, item, parts, folder):
        """Copy one sliced plate into the library. Raises FarmError or OSError."""
        if job is None:
            raise FarmError("That plate is no longer here. Slice it again.")
        if job.get("stale"):
            raise FarmError("The plate changed after this slice. Slice again, then save.")
        os.makedirs(self.library_dir, exist_ok=True)
        entry_id = "%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), job["id"][:6])
        target = os.path.join(self.library_dir, entry_id + ".gcode")
        self._copy_file(job["path"], target + ".part")
        os.replace(target + ".part", target)
        meta = job["meta"]
        entry = {"id": entry_id, "item": item, "parts": parts, "folder": folder, "key": job.get("key", ""),
                 "source": self._job_base_name(job),     # the name it was sliced under, to match later slices
                 "printer_model": meta.get("printer_model", ""), "time_s": meta.get("time_s"),
                 "filament_g": meta.get("filament_g"), "layers": meta.get("layers"),
                 "filaments": list(meta.get("filaments") or []), "nozzle_diameter": meta.get("nozzle_diameter"),
                 "presets": " \u00b7 ".join(x for x in (meta.get("process_preset"), meta.get("filament_preset")) if x),
                 "saved_at": time.time(), "size": os.path.getsize(target), "md5": file_md5(target),
                 "objects": count_objects(target)}
        # The description is written last: a plate only counts as kept once it is complete.
        replace_private(os.path.join(self.library_dir, entry_id + ".json"), json.dumps(entry, indent=1))
        self._library_cache = None
        return entry

    def _cmd_library_save(self, message):
        """Keep the plate sliced just now, under an item name and with the number of parts on it."""
        with self.lock:
            job = next((j for j in self.jobs if j["id"] == message.get("job_id") and j["ready"]), None)
        try:
            item, parts, folder = self._library_fields(message)
            self._library_keep(job, item, parts, folder)
            self.post({"command": "library_result", "ok": True, "text": "Saved %s x%d to the library." % (item, parts)})
        except FarmError as error:
            self.post({"command": "library_result", "ok": False, "text": str(error)})
        except OSError as error:
            self.post({"command": "library_result", "ok": False, "text": "Could not save: %s" % (error.strerror or error)})
        self.post_state()

    def _cmd_library_save_all(self, message):
        """Keep several sliced plates in one go. rows: [{job_id, item, parts, folder}]. Every row is
        checked before anything is copied, so a typing mistake never leaves half of them saved."""
        rows = [row for row in (message.get("rows") or []) if isinstance(row, dict)]
        try:
            if not rows:
                raise FarmError("Nothing to save")
            todo = []
            with self.lock:
                jobs = {j["id"]: j for j in self.jobs if j["ready"]}
            for number, row in enumerate(rows, 1):
                job = jobs.get(row.get("job_id"))
                label = "Plate %s" % job["plate"] if job else "Row %d" % number
                try:
                    item, parts, folder = self._library_fields(row)
                    if job is None:
                        raise FarmError("That plate is no longer here. Slice it again.")
                    if job.get("stale"):
                        raise FarmError("The plate changed after this slice. Slice again, then save.")
                except FarmError as error:
                    raise FarmError("%s: %s" % (label, error))
                todo.append((job, item, parts, folder))
            for job, item, parts, folder in todo:
                self._library_keep(job, item, parts, folder)
            self.post({"command": "library_result", "ok": True,
                       "text": "Saved %d plate%s to the library." % (len(todo), "" if len(todo) == 1 else "s")})
        except FarmError as error:
            self.post({"command": "library_result", "ok": False, "text": str(error)})
        except OSError as error:
            self._library_cache = None
            self.post({"command": "library_result", "ok": False, "text": "Could not save: %s" % (error.strerror or error)})
        self.post_state()

    def _cmd_clear_slices(self, message):
        """Drop the sliced plates held for one printer type. Kept library plates are not touched."""
        key = message.get("key")
        with self.lock:
            gone = [job for job in self.jobs if job.get("key") == key and job["ready"]]
            chosen = self._chosen_plate(key)
            self.jobs = [job for job in self.jobs if job not in gone]
            self.chosen.pop(key, None)
            self._drop_picks(key)
            for job in gone:
                self._remember_cleared(job, job is chosen)
        for job in gone:
            self._remove_file(job["path"])
        self._save_jobs()
        self.post_state()

    def _cmd_remove_slice(self, message):
        """Drop one sliced plate (the x on its row). Restore brings it back like a Clear. When it was the plate
        the cards send, they send the newest plate left of that type."""
        with self.lock:
            job = next((j for j in self.jobs if j["id"] == message.get("id") and j["ready"]), None)
            if job is None:
                return
            key, chosen = job["key"], self._chosen_plate(job["key"])
            self.jobs = [other for other in self.jobs if other is not job]
            if chosen is job:
                self.chosen.pop(key, None)
            # A card that picked this plate's number sends the ticked plate again.
            for printer in self.store.printers:
                if model_key(printer.get("model") or "") == key and self.picks.get(printer["id"]) == job.get("plate"):
                    self.picks.pop(printer["id"], None)
            self._remember_cleared(job, chosen is job)
        self._remove_file(job["path"])
        self._save_jobs()
        self.post_state()

    def _remember_cleared(self, job, chosen):
        """Keep what is needed to bring a dropped plate back (called holding the lock). Only a plate read from
        OrcaSlicer's file this session can come back, from that same file."""
        if job.get("source") and job.get("source_sig") and job.get("md5"):
            self.cleared = [entry for entry in self.cleared if entry["source"] != job["source"]]
            self.cleared.append({"key": job["key"], "source": job["source"], "sig": job["source_sig"], "md5": job["md5"],
                                 "name": job.get("name") or "", "plate": job.get("plate") or 1,
                                 "orca_plate": bool(job.get("orca_plate")), "settled": bool(job.get("settled")),
                                 "chosen": chosen})

    def _restorable(self, key=None):
        """Cleared plates whose OrcaSlicer file is still the one that was read (the same size and time).
        A slice since then rewrites that file, so this also drops a plate that was sliced again."""
        found = []
        for entry in self.cleared:
            if key is not None and entry["key"] != key:
                continue
            try:
                if _file_sig(os.stat(entry["source"])) == entry["sig"]:
                    found.append(entry)
            except OSError:
                pass
        return found

    def _cmd_restore_slices(self, message):
        """Bring back the plates of one printer type taken off with Clear, from OrcaSlicer's own sliced files."""
        key = message.get("key")
        with self.lock:
            entries = self._restorable(key)
            self.cleared = [entry for entry in self.cleared if entry["key"] != key]
            jobs = []
            for entry in entries:
                job = {"id": uuid.uuid4().hex[:10], "source": entry["source"], "path": "", "name": entry["name"],
                       "captured_at": time.time(), "ready": False, "error": "", "stale": False, "meta": {}, "key": "",
                       "plate": entry["plate"], "orca_plate": entry["orca_plate"], "restore": entry}
                self.jobs.insert(0, job)
                jobs.append(job)
        if not jobs:
            self._notify("error", "Farm Send: those plates cannot come back: the plate changed or was sliced again since. Slice it again.")
        self.post_state()
        for job in jobs:
            self._spawn(self._read_job, job)

    def _cmd_library_delete(self, message):
        entry = next((e for e in self.library() if e["id"] == message.get("id")), None)
        if entry is not None:
            for name in (entry["id"] + ".json", entry["id"] + ".gcode"):   # description first: never half an entry
                try:
                    os.remove(os.path.join(self.library_dir, name))
                except OSError:
                    pass
            self._library_cache = None
        self.post_state()

    def _cmd_library_send(self, message):
        """Send a kept plate to the listed printers. toolhead: print a one-filament plate from this
        toolhead instead of the one it was sliced for (Snapmaker only). roll: the same for a Centauri
        Carbon 2, printing from this roll of its Canvas unit."""
        entry = next((e for e in self.library() if e["id"] == message.get("id")), None)
        self._library_start(entry, message.get("printer_ids") or [], bool(message.get("start")),
                            dict(message.get("options") or {}), message.get("toolhead"), keep=message.get("keep"),
                            rolls=roll_choice(message, (entry or {}).get("filaments") or []),
                            toolheads=roll_choice(message, (entry or {}).get("filaments") or [], "toolheads", None))

    def _library_start(self, entry, printer_ids, start, options, toolhead=None, order_id=None, keep=None, rolls=None, expected=None, toolheads=None):
        """keep: print only this many parts of the plate (Snapmaker / Klipper printers; the rest are
        skipped on the printer). None or the full count prints the whole plate."""
        work = []
        try:
            keep = int(keep) if keep is not None else None
        except (TypeError, ValueError):
            keep = None
        if entry is not None and keep is not None and keep >= (entry.get("parts") or 0):
            keep = None
        with self.lock:
            name = None
            for printer_id in printer_ids:
                printer = self.store.get(printer_id)
                if printer is None or self.sends.get(printer_id, {}).get("active"):
                    continue
                problem = ""
                if entry is None:
                    problem = "That library plate no longer exists."
                elif not model_matches(entry.get("printer_model"), printer.get("model")):
                    problem = "Blocked: this plate was sliced for %s." % (entry.get("printer_model") or "another printer")
                elif nozzle_mismatch(entry.get("nozzle_diameter"), printer.get("nozzle")):
                    problem = "Blocked: %s." % nozzle_mismatch(entry.get("nozzle_diameter"), printer.get("nozzle"))
                elif start and self.beds.get(printer_id) and self.status.get(printer_id, {}).get("state") == "idle":
                    problem = "Not started: clear the bed, then click Bed cleared."
                mine = dict(options)
                fewer = keep if (keep and printer.get("kind") == KIND_MOONRAKER) else None
                if not problem and fewer:
                    if not start:
                        problem = "Not sent: a part count needs Start print, because the printer skips the other parts as it starts."
                    elif fewer < 1 or entry.get("objects") != entry.get("parts"):
                        problem = "Not started: this plate cannot print a part count."
                if not problem and start:
                    used = entry.get("filaments") or []
                    tools = (self.status.get(printer_id) or {}).get("tools") or []
                    if toolhead and printer.get("kind") == KIND_MOONRAKER:
                        if len(used) != 1:
                            problem = "Not started: only a one-filament plate can be moved to another toolhead."
                        else:
                            mine["toolhead_map"] = {used[0]["slot"]: int(toolhead)}
                            problem = toolhead_problem(tools, int(toolhead), used[0].get("type"), used[0].get("preset"))
                    elif toolheads and printer.get("kind") == KIND_MOONRAKER:
                        problem, color_only, mapping = roll_plan(used, toolheads, tools, mine.get("any_color"), word="toolhead")
                        if color_only:
                            problem += ". Pick the toolhead with the right color, or confirm the loaded color"
                        mine["toolhead_map"] = mapping
                    elif printer.get("kind") == KIND_CC2:
                        problem, color_only, mapping = roll_plan(used, rolls or {}, tools, mine.get("any_color"))
                        if color_only:
                            problem += ". Pick the roll with the right color, or confirm the loaded color"
                        if mapping:
                            mine["toolhead_map"] = mapping
                    else:
                        for filament in used:   # printing as sliced: every toolhead it uses must be usable
                            problem = problem or toolhead_problem(tools, filament.get("slot"), filament.get("type"), filament.get("preset"))
                        # A CC2's roll colors are the ones set on the printer; they are compared too (2026-12-01,
                        # the user's choice), with the same confirm in the dialog when they are set differently.
                        if not problem and not mine.get("any_color"):
                            # As sliced means the sliced color. A swapped spool is caught here unless the
                            # user confirmed the loaded color in the dialog.
                            for filament in used:
                                problem = problem or toolhead_color_problem(tools, filament.get("slot"), filament.get("color"))
                            if problem:
                                problem += ". Pick the toolhead with the right color, or confirm the loaded color"
                                if printer.get("kind") == KIND_CC2:
                                    problem = problem.replace("toolhead", "roll")
                    if problem and not problem.startswith("Not started"):
                        problem = "Not started: %s." % problem
                if problem:
                    self._set_send(printer_id, False, problem, ok=False)
                    continue
                if name is None:
                    label = "%s_x%d" % (entry.get("item") or "plate", entry.get("parts") or 0)
                    if entry.get("time_s"):
                        label += "_" + _short_duration(entry["time_s"])
                    name = job_filename(label)
                self._cancel[printer_id] = threading.Event()
                self._set_send(printer_id, True, "Preparing...", percent=0)
                snapshot = {"path": entry["path"], "name": name, "item": entry.get("item", ""),
                            "slots": [f.get("slot") for f in entry.get("filaments") or []],
                            "parts": entry.get("parts"), "source": "order" if order_id else "library",
                            "toolhead": int(toolhead) if toolhead and printer.get("kind") == KIND_MOONRAKER else None}
                if fewer:
                    snapshot["keep"] = fewer
                if order_id and start:
                    snapshot["order"] = {"id": order_id, "parts": fewer or entry.get("parts") or 0, "ref": uuid.uuid4().hex[:12]}
                work.append((dict(printer), snapshot, mine))
        reserved = 0
        for printer, snapshot, mine in work:
            if snapshot.get("order"):
                # The parts count as printing from now on, in every window, so Print next cannot plan
                # them again while this plate uploads or its part count is confirmed.
                try:
                    self.orders.reserve(snapshot["order"]["id"], printer["id"], printer["name"],
                                        snapshot["order"]["parts"], snapshot["order"]["ref"], expected=expected)
                except (FarmError, OSError) as error:
                    self._cancel.pop(printer["id"], None)
                    self._set_send(printer["id"], False, str(error) if isinstance(error, FarmError) else
                                   "Not started: the order could not be saved (%s)." % (error.strerror or error), ok=False)
                    continue
                reserved += snapshot["order"]["parts"]
            self._spawn(self._send_worker, printer, snapshot, start, mine)
        return reserved

    # ---- orders: a quantity of one item, worked off plate by plate ---------------------------------
    def _order_views(self):
        items = {str(e.get("item", "")).lower() for e in self.library()}
        views = []
        for order in self.orders.orders:
            good, printing, remaining = OrderBook.totals(order)
            views.append({"id": order["id"], "item": order["item"], "quantity": order["quantity"],
                          "toolhead": order.get("toolhead"), "note": order.get("note", ""),
                          "good": good, "printing": printing, "remaining": remaining,
                          "in_library": order["item"].lower() in items,
                          "plates": [{k: plate.get(k) for k in ("printer_id", "printer_name", "parts", "state", "good")}
                                     for plate in order["plates"]]})
        return views

    def _open_plates(self):
        found = {}
        for order in self.orders.orders:
            for plate in order["plates"]:
                if plate.get("state") == "printing":
                    found[plate["printer_id"]] = {"order_id": order["id"], "item": order["item"], "parts": plate.get("parts") or 0}
        return found

    def _cmd_order_save(self, message):
        item = " ".join(str(message.get("item") or "").split())[:80]
        try:
            quantity = int(message.get("quantity"))
        except (TypeError, ValueError):
            quantity = 0
        try:
            toolhead = int(message.get("toolhead"))
        except (TypeError, ValueError):
            toolhead = None
        if item and 1 <= quantity <= 99999:
            self.orders.add(item, quantity, toolhead if toolhead in (1, 2, 3, 4) else None,
                            " ".join(str(message.get("note") or "").split())[:60])
        self.post_state()

    def _cmd_order_delete(self, message):
        try:
            self.orders.delete(message.get("id"))
        except FarmError as error:
            self._notify("error", "Farm Send: %s" % error)
        self.post_state()

    def _cmd_save_toolhead_names(self, message):
        names = message.get("names")
        if isinstance(names, list):
            try:
                self.orders.set_toolhead_names(names)
            except FarmError as error:
                self._notify("error", "Farm Send: %s" % error)
        self.post_state()

    def _free_printers(self):
        busy = self._open_plates()
        return [p for p in self.store.printers
                if self.status.get(p["id"], {}).get("state") == "idle" and not self.beds.get(p["id"])
                and not self.sends.get(p["id"], {}).get("active") and p["id"] not in busy]

    def _cmd_order_plan(self, message):
        """Propose the next plates for an order across the printers that are free right now."""
        order = self.orders.get(message.get("id"))
        if order is None:
            return
        entries = [e for e in self.library() if str(e.get("item", "")).lower() == order["item"].lower()]
        with self.lock:
            free = self._free_printers()
        remaining = OrderBook.totals(order)[2]
        self.post({"command": "order_plan", "id": order["id"], "remaining": remaining,
                   "plan": plan_order(remaining, free, entries),
                   "usable": [p["id"] for p in free if plan_order(1, [p], entries)]})

    def _cmd_order_send(self, message):
        """Start the confirmed plates of a plan. Each pick is {printer_id, entry_id}."""
        order = self.orders.get(message.get("id"))
        if order is None:
            return
        entries = {e["id"]: e for e in self.library() if str(e.get("item", "")).lower() == order["item"].lower()}
        with self.lock:
            free = {p["id"] for p in self._free_printers()}
        # What was still needed when this plan was made, lowered by each pick of the plan in turn: a
        # reservation is refused when the order changed meanwhile (another window started parts).
        expected = message.get("remaining") if isinstance(message.get("remaining"), int) else None
        for pick in message.get("picks") or []:
            entry = entries.get(pick.get("entry_id"))
            if entry is None or pick.get("printer_id") not in free:
                if self.store.get(pick.get("printer_id")):
                    self._set_send(pick["printer_id"], False, "Not started: the printer is no longer free. Plan the order again.", ok=False)
                continue
            free.discard(pick["printer_id"])
            reserved = self._library_start(entry, [pick["printer_id"]], True, dict(message.get("options") or {}),
                                           order.get("toolhead"), order_id=order["id"], keep=pick.get("parts"), expected=expected)
            if expected is not None:
                expected -= reserved          # only parts actually reserved; a refused pick takes none

    # ---- stored files and cleanup ------------------------------------------------------------------
    def check_storage(self, force=False, only=None):
        """Count the files stored on each printer, now and then. A slow, quiet background job."""
        now = time.monotonic()
        todo = []
        with self.lock:
            for printer in self.store.printers:
                printer_id = printer["id"]
                if only is not None and printer_id != only:
                    continue
                if printer_id in self._storage_busy or self.sends.get(printer_id, {}).get("active"):
                    continue
                if printer.get("kind") == KIND_CC1:
                    continue        # experimental: only status, upload and start are sent to it

                if not force and printer_id in self._storage_at and now - self._storage_at[printer_id] < STORAGE_INTERVAL:
                    continue
                self._storage_busy.add(printer_id)
                self._storage_at[printer_id] = now
                todo.append(dict(printer))
        for printer in todo:
            self._spawn(self._storage_worker, printer)

    def _protected(self, printer_id):
        """Files a cleanup must not touch: whatever the printer is printing or has loaded."""
        status = self.status.get(printer_id) or {}
        return [status["filename"]] if status.get("filename") else []

    def _cleanup_block(self, printer):
        """Why old files cannot be removed from this printer right now, or ''."""
        status = self.status.get(printer["id"]) or {}
        state = status.get("state")
        if state in (None, "unknown", "offline"):
            return "printer is not reachable"
        if printer.get("kind") == KIND_CC2 and state != "idle":
            return "printer is busy; it is cleaned when idle"
        return ""

    def _video_summary(self, printer_id, videos):
        """Counts for a printer's time-lapse recordings; None when it keeps none we can list."""
        if videos is None:
            return None
        old = videos_to_clean(videos, self.store.video_cleanup, (self.status.get(printer_id) or {}).get("filename"))
        return dict(storage_summary(videos), removable=len(old), removable_bytes=sum(item.get("size") or 0 for item in old),
                    old=old_list(old))

    def _set_storage(self, printer, files=None, error="", videos=False):
        """videos: the printer's recordings, None when it has none to list, False = unchanged."""
        printer_id = printer["id"]
        with self.lock:
            if self.store.get(printer_id) is None:
                return None
            before = self.storage.get(printer_id) or {}
            if files is None:
                entry = dict(before, error=error)
            else:
                entry = storage_summary(files)
                entry["videos"] = before.get("videos")
                old = files_to_clean(files, self.store.cleanup, self._protected(printer_id))
                entry["removable"] = len(old)
                entry["old"] = old_list(old, [e.get("item") for e in self.library()
                                              if e.get("item") and model_matches(e.get("printer_model"), printer.get("model"))])
                entry["many"] = printer.get("kind") == KIND_CC2 and entry["count"] >= CC2_MANY_FILES
                entry["error"] = ""
            if videos is not False:
                entry["videos"] = self._video_summary(printer_id, videos)
            self.storage[printer_id] = entry
        self.post({"command": "storage", "id": printer_id, "storage": entry})
        return entry

    def _storage_worker(self, printer):
        printer_id = printer["id"]
        entry = None
        try:
            client = make_client(printer, timeout=8)
            files = client.list_stored()
            try:
                videos = client.list_videos() if hasattr(client, "list_videos") else None
            except FarmError:
                videos = None      # the G-code count still stands
            entry = self._set_storage(printer, files, videos=videos)
        except FarmError as error:
            self._set_storage(printer, error=str(error))
        except Exception:
            self._set_storage(printer, error="Could not read the stored files")
        finally:
            with self.lock:
                self._storage_busy.discard(printer_id)
        # Automatic cleanup: only when the user switched it on, at most once a day per printer.
        if entry and entry.get("removable") and self.store.cleanup.get("auto"):
            with self.lock:
                last = self.cleaned.get(printer_id) or 0
                due = time.time() - last >= AUTO_CLEAN_INTERVAL and not self._cleanup_block(printer) \
                    and not self.sends.get(printer_id, {}).get("active")
                if due:
                    self.cleaned.set(printer_id, time.time())
                    self._cancel[printer_id] = threading.Event()
                    self._set_send(printer_id, True, "Removing old files...", percent=0)
            if due:
                self._cleanup_worker(printer, automatic=True)

    def _cmd_save_cleanup(self, message):
        try:
            if message.get("kind") == "videos":
                self.store.set_video_cleanup(message.get("rule"))
            else:
                self.store.set_cleanup(message.get("rule"))
        except OSError as error:
            self._notify("error", "Farm Send: could not save the cleanup rule: %s" % (error.strerror or error))
        self.post_state()
        self.check_storage(force=True)

    def _cmd_set_auto_open(self, message):
        try:
            self.store.set_auto_open(message.get("on"))
        except OSError as error:
            self._notify("error", "Farm Send: could not save the setting: %s" % (error.strerror or error))
        self.post_state()

    def _cmd_check_storage(self, message):
        self.check_storage(force=True)

    # ---- maintenance: print hours per printer and reminders ------------------------------------------------------------
    def check_maintenance(self, force=False, only=None):
        """Read each printer's print hours now and then (a quiet background job) and remind when a task falls due."""
        now = time.monotonic()
        todo = []
        with self.lock:
            for printer in self.store.printers:
                printer_id = printer["id"]
                if (only is not None and printer_id != only) or printer_id in self._maint_busy:
                    continue
                if not force and printer_id in self._maint_at and now - self._maint_at[printer_id] < MAINT_INTERVAL:
                    continue
                if (self.status.get(printer_id) or {}).get("state_text") == "Blocked":
                    continue        # OrcaSlicer asked the user about it: another read would queue another prompt
                self._maint_busy.add(printer_id)
                self._maint_at[printer_id] = now
                todo.append(dict(printer))
        for printer in todo:
            self._spawn(self._maint_worker, printer)

    def _own_runs(self, printer_id):
        """The prints Farm Send saw end on a printer, as history rows, for a printer whose own history is not read."""
        self.runs.sync()
        return [{"task_id": "run-" + str(run.get("id")), "begin_time": run.get("started_at"), "end_time": run.get("ended_at")}
                for run in self.runs.runs if run.get("printer_id") == printer_id and run.get("ended_at")]

    def _maint_worker(self, printer):
        printer_id, kind = printer["id"], printer.get("kind")
        mode = (self.maint.get(printer_id) or {}).get("mode") or ("printer" if kind == KIND_MOONRAKER else "counted")
        seconds, history, error = None, None, ""
        try:
            if mode == "printer" and kind == KIND_MOONRAKER:
                seconds = make_client(printer, timeout=8).print_seconds()
                if seconds is None:
                    error = "The printer did not report its print time"
            elif kind == KIND_CC2:
                history = make_client(printer, timeout=8).print_history()
            else:
                history = self._own_runs(printer_id)
        except FarmError as problem:
            error = str(problem)
        except PermissionError:
            error = BLOCKED_TEXT
        except Exception:
            debug("error", "maintenance read of %s: %s" % (printer.get("name", ""), debug_trace()))
            error = "Could not read the print hours"
        due_now = []
        siblings = [self.maint.get(other["id"]) for other in self.store.printers
                    if other["id"] != printer_id and model_key(other.get("model")) == model_key(printer.get("model"))]
        shared = next(([{k: t.get(k) for k in ("id", "name", "interval_h", "interval_days", "off")} for t in e.get("tasks") or []]
                       for e in siblings if e), None)

        def update(entry):
            if entry is None:
                # A printer seen for the first time takes the task list its model already has.
                entry = maint_entry(kind, model=printer.get("model") or "")
                if shared is not None:
                    entry["tasks"] = clean_tasks(shared, [], None, trust_ids=True)
            if seconds is not None:
                entry["printer_s"] = seconds
            if history is not None:
                maint_count(entry, history)
            if seconds is not None or history is not None:
                entry["read_at"] = time.time()
            hours = maint_hours_s(entry)
            for task in entry.get("tasks") or []:
                if task.get("done_s") is None and hours is not None:
                    task["done_s"] = hours          # first reading: tasks count from now
                state = maint_task_state(task, hours)
                # Told once per round: Done starts a new round (done_at changes). Another window that reads the
                # same file sees "notified" already set, so a due task is told in one window only.
                if state["due"] and task.get("notified") != task.get("done_at"):
                    task["notified"] = task.get("done_at")
                    due_now.append(task.get("name", ""))
            return entry
        try:
            with self.lock:
                if self.store.get(printer_id) is None:
                    return
                self._maint_error[printer_id] = error
            entry = self.maint.change(printer_id, update)
        finally:
            with self.lock:
                self._maint_busy.discard(printer_id)
        if entry is not None:
            self.post({"command": "maintenance", "id": printer_id, "maintenance": self._maint_view(printer, entry)})
        for name in due_now:
            self._notify("warning", "Farm Send: %s maintenance due: %s" % (printer.get("name") or "Printer", name))
            self.events.add(printer, "maintenance", "%s maintenance due: %s" % (printer.get("name") or "Printer", name),
                            level="warning", reason=name)

    def _maint_view(self, printer, entry=None):
        """What the panel shows for one printer. Hours are print hours."""
        kind = printer.get("kind")
        entry = entry or self.maint.get(printer["id"]) or maint_entry(kind, model=printer.get("model") or "")
        hours = maint_hours_s(entry)
        tasks = []
        for task in entry.get("tasks") or []:
            state = maint_task_state(task, hours)
            tasks.append(dict({k: task.get(k) for k in ("id", "name", "interval_h", "interval_days", "done_at", "off")},
                              due=state["due"], soon=state["soon"], text=state["text"]))
        return {"mode": entry.get("mode"), "can_printer": kind == KIND_MOONRAKER,
                "hours": None if hours is None else hours / 3600.0,
                "base_h": float(entry.get("base_s") or 0) / 3600.0, "base_set": bool(entry.get("base_set")),
                "base_at": entry.get("base_at"), "counted_h": float(entry.get("counted_s") or 0) / 3600.0,
                "read_at": entry.get("read_at"), "error": self._maint_error.get(printer["id"], ""),
                "catalog": maint_catalog(kind, printer.get("model") or ""),
                "own_runs": kind not in (KIND_CC2, KIND_MOONRAKER) or (kind == KIND_MOONRAKER and entry.get("mode") != "printer"),
                "tasks": tasks, "due": sum(1 for t in tasks if t["due"]), "soon": sum(1 for t in tasks if t["soon"]),
                "history": [{"name": row.get("name", ""), "at": row.get("at"),
                             "hours": None if row.get("hours_s") is None else float(row["hours_s"]) / 3600.0}
                            for row in (entry.get("history") or [])[-50:]][::-1],
                "results": outcome_stats(entry)}

    def _maint_views(self):
        return {printer["id"]: self._maint_view(printer) for printer in self.store.printers}

    def _cmd_maint_save(self, message):
        printer = self.store.get(message.get("printer_id"))
        if printer is None:
            return
        kind, now = printer.get("kind"), time.time()
        mode = message.get("mode")
        try:
            base_h = float(message["base_h"]) if message.get("base_h") not in (None, "") else None
        except (TypeError, ValueError):
            base_h = None
        if base_h is not None and not 0 <= base_h <= 200000:
            base_h = None

        def update(entry):
            entry = entry or maint_entry(kind, now, printer.get("model") or "")
            before = maint_hours_s(entry)
            if mode == "counted" or (mode == "printer" and kind == KIND_MOONRAKER):
                entry["mode"] = mode
            if entry["mode"] == "counted" and base_h is not None:
                # A new starting figure (read off the printer's screen): count the prints that end from now on.
                entry.update(base_s=base_h * 3600.0, base_at=now, counted_s=0.0, base_set=True)
            after = maint_hours_s(entry)
            if before is not None and after is not None and after != before:
                # The hour count moved (a figure entered, or a different source): each task keeps the hours
                # it has run since it was last done, instead of falling due or resetting.
                for task in entry.get("tasks") or []:
                    if task.get("done_s") is not None:
                        task["done_s"] = float(task["done_s"]) + (after - before)
            if isinstance(message.get("tasks"), list):
                entry["tasks"] = clean_tasks(message["tasks"], entry.get("tasks"), after, now)
            return entry
        saved = self.maint.change(printer["id"], update)
        if saved is None:
            self._notify("error", "Farm Send: could not save the maintenance settings for %s" % printer.get("name", ""))
        elif isinstance(message.get("tasks"), list):
            # One task list per printer model: every other printer of this model gets the same tasks. Hours,
            # the hour source and when each task was last done stay each printer's own.
            tasks = [{k: t.get(k) for k in ("id", "name", "interval_h", "interval_days", "off")} for t in saved.get("tasks") or []]
            for other in self.store.printers:
                if other["id"] == printer["id"] or model_key(other.get("model")) != model_key(printer.get("model")):
                    continue

                def share(entry, other=other):
                    entry = entry or maint_entry(other.get("kind"), now, other.get("model") or "")
                    entry["tasks"] = clean_tasks(tasks, entry.get("tasks"), maint_hours_s(entry), now, trust_ids=True)
                    return entry
                if self.maint.change(other["id"], share) is None:
                    self._notify("error", "Farm Send: the task list could not be copied to %s (the maintenance file "
                                 "is busy or cannot be read). Save again." % other.get("name", ""))
        self.post_state()
        self.check_maintenance(force=True, only=printer["id"])

    def _cmd_maint_done(self, message):
        printer = self.store.get(message.get("printer_id"))
        if printer is None:
            return
        task_id, now = message.get("task_id"), time.time()

        def update(entry):
            entry = entry or maint_entry(printer.get("kind"), now, printer.get("model") or "")
            hours = maint_hours_s(entry)
            for task in entry.get("tasks") or []:
                if task.get("id") == task_id:
                    task.update(done_s=hours, done_at=now, notified=None)
                    maint_log_done(entry, task, now)
            return entry
        if self.maint.change(printer["id"], update) is None:
            self._notify("error", "Farm Send: could not save that the task was done")
        self.post_state()

    def _cmd_cleanup(self, message):
        """Remove the files the rule marks as old from each listed printer."""
        work = []
        with self.lock:
            for printer_id in message.get("printer_ids") or []:
                printer = self.store.get(printer_id)
                if printer is None or self.sends.get(printer_id, {}).get("active"):
                    continue
                block = self._cleanup_block(printer)
                if block:
                    self._set_send(printer_id, False, "Not cleaned: %s." % block, ok=False)
                    continue
                self._cancel[printer_id] = threading.Event()
                self._set_send(printer_id, True, "Checking stored files...", percent=0)
                work.append(dict(printer))
        for printer in work:
            self._spawn(self._video_cleanup_worker if message.get("kind") == "videos" else self._cleanup_worker, printer)

    def _video_cleanup_worker(self, printer):
        """Remove the time-lapse recordings the video rule marks as old. Only ever started by hand."""
        printer_id = printer["id"]
        cancel = self._cancel.get(printer_id) or threading.Event()
        try:
            client = make_client(printer, timeout=8)
            if not hasattr(client, "list_videos"):
                raise FarmError("Not cleaned: this printer's recordings cannot be listed.")
            status = client.status()      # asked now: the recording of the running print must be kept
            if printer.get("kind") == KIND_CC2 and status.get("state") != "idle":
                raise FarmError("Not cleaned: the printer is %s." % str(status.get("state_text") or status.get("state")).lower())
            videos = client.list_videos()
            if videos is None:
                raise FarmError("Not cleaned: this printer's recordings cannot be listed.")
            chosen = videos_to_clean(videos, self.store.video_cleanup, status.get("filename"))
            if not chosen:
                self._set_send(printer_id, False, "No recordings to remove: %s." % rule_text(self.store.video_cleanup), ok=True)
                self._set_storage(printer, videos=videos)
                return

            def progress(done, total):
                self._set_send(printer_id, True, "Removing old recordings: %d of %d" % (done, total), percent=100.0 * done / max(1, total))

            progress(0, len(chosen))
            try:
                client.delete_videos(chosen, progress=progress, cancelled=cancel.is_set)
            finally:
                # A Centauri Carbon 2 recording takes its print-history entry with it. If that was the job noted
                # when the bed was cleared, the newest job would look different and the bed would wrongly need
                # clearing: note the newest job afresh instead.
                removed = {item.get("task") for item in chosen if item.get("task")}
                if removed and self.bed_jobs.get(printer_id) in removed:
                    self.bed_jobs.forget(printer_id)
                if removed and hasattr(client, "forget_last_job"):
                    client.forget_last_job()
            left = client.list_videos() or []     # count what is really gone
            still = {item["name"] for item in left}
            gone = [item for item in chosen if item["name"] not in still]
            freed = sum(item.get("size") or 0 for item in gone) / 1048576.0
            text = "Removed %d old recording%s (%.0f MB)" % (len(gone), "" if len(gone) == 1 else "s", freed)
            if len(gone) < len(chosen):
                text += ", %d could not be removed" % (len(chosen) - len(gone)) if not cancel.is_set() else ", stopped early"
            self._set_send(printer_id, False, text, ok=len(gone) == len(chosen) or cancel.is_set())
            self._set_storage(printer, videos=left)
        except FarmError as error:
            self._set_send(printer_id, False, str(error), ok=False)
        except PermissionError:
            self._set_send(printer_id, False, BLOCKED_TEXT, ok=False)
        except Exception as error:
            debug("error", "send: %s" % debug_trace())
            self._set_send(printer_id, False, "Unexpected error: %s" % error, ok=False)
        finally:
            self._cancel.pop(printer_id, None)

    def _cleanup_worker(self, printer, automatic=False):
        printer_id, name = printer["id"], printer["name"]
        cancel = self._cancel.get(printer_id) or threading.Event()
        try:
            client = make_client(printer, timeout=8)
            # Ask the printer again right now: what it is printing decides what must be kept.
            status = client.status()
            if printer.get("kind") == KIND_CC2 and status.get("state") != "idle":
                raise FarmError("Not cleaned: the printer is %s." % str(status.get("state_text") or status.get("state")).lower())
            protect = [status["filename"]] if status.get("filename") else []
            files = client.list_stored()
            chosen = files_to_clean(files, self.store.cleanup, protect)
            if not chosen:
                self._set_send(printer_id, False, "Nothing to remove: %s." % rule_text(self.store.cleanup), ok=True)
                self._set_storage(printer, files)
                return

            def progress(done, total):
                self._set_send(printer_id, True, "Removing old files: %d of %d" % (done, total), percent=100.0 * done / max(1, total))

            progress(0, len(chosen))
            client.delete_files([item["name"] for item in chosen], progress=progress, cancelled=cancel.is_set)
            # The printer says "ok" even when it kept a file, so count what is really gone.
            left = client.list_stored()
            still = {item["name"] for item in left}
            gone = [item for item in chosen if item["name"] not in still]
            freed = sum(item.get("size") or 0 for item in gone) / 1048576.0
            text = "Removed %d old file%s (%.0f MB)" % (len(gone), "" if len(gone) == 1 else "s", freed)
            if len(gone) < len(chosen):
                text += ", %d could not be removed" % (len(chosen) - len(gone)) if not cancel.is_set() else ", stopped early"
            self._set_send(printer_id, False, text, ok=len(gone) == len(chosen) or cancel.is_set())
            self._set_storage(printer, left)
            if automatic and gone:
                self._notify("info", "Farm Send: %s: %s" % (name, text.lower()))
        except FarmError as error:
            self._set_send(printer_id, False, str(error), ok=False)
        except PermissionError:
            self._set_send(printer_id, False, BLOCKED_TEXT, ok=False)
        except Exception as error:
            debug("error", "send: %s" % debug_trace())
            self._set_send(printer_id, False, "Unexpected error: %s" % error, ok=False)
        finally:
            self._cancel.pop(printer_id, None)

    # ---- status polling --------------------------------------------------------------------------
    @staticmethod
    def version():
        return str(globals().get("PLUGIN_VERSION", "dev"))

    def check_newer(self, now=None):
        """Look, at most once a minute, for a newer Farm Send installed since this window loaded it."""
        now = time.monotonic() if now is None else now
        if self._newer_at and now - self._newer_at < NEWER_CHECK_INTERVAL:
            return
        self._newer_at = now
        found = newest_installed(self.storage_dir)
        newer = found if version_key(found) > version_key(self.version()) and version_key(self.version()) else ""
        if newer != self.newer:
            self.newer = newer
            self.post_state()

    def poll(self, force=False, only=None):
        now = time.monotonic()
        todo = []
        if self._sync_notices():
            self.post_state()
        with self.lock:
            # A printer removed in another window (or anywhere else) must stop being asked at once.
            self.store.sync()
            for printer in self.store.printers:
                printer_id = printer["id"]
                if only is not None and printer_id != only:
                    continue
                if printer_id in self._status_busy:
                    continue
                if not force and (self.status.get(printer_id) or {}).get("state_text") == "Blocked":
                    # OrcaSlicer asked the user about this printer. Asking again every few seconds would
                    # queue one permission prompt per poll; the next try waits for Refresh.
                    continue
                interval = STATUS_MIN_INTERVAL_CC2 if printer.get("kind") in (KIND_CC2, KIND_CC1) else STATUS_MIN_INTERVAL
                if not force and now - self._status_at.get(printer_id, 0) < interval:
                    continue
                self._status_busy.add(printer_id)
                todo.append(dict(printer))
        for printer in todo:
            self._spawn(self._status_worker, printer)
        if only is None:
            self.check_storage()
            self.check_maintenance()
            self.check_newer(now)

    def _settle_start(self, printer_id, status, asked_at):
        """Settle a start noted for this printer from a status read. It took effect when the printer prints this
        start's file, or reports a newer job that printed this file (it ran between two reads). It did not
        happen when, after START_PENDING_S, the printer is idle and has not run this file. While the printer
        is busy with another file, or with no file named, nothing is decided. The order plate follows."""
        entry = self.starts.entry(printer_id)
        if entry is None or float(entry.get("at") or 0) >= asked_at:
            return
        state, ref = status.get("state"), entry.get("ref")
        ours = os.path.basename(str(entry.get("file") or ""))
        if state in ("offline", "unknown"):
            return
        if state != "idle":
            seen = status.get("filename") or ""
            if not seen or os.path.basename(seen) != ours:
                return          # busy with another file, or naming none (loading filament...): wait
        elif state == "idle" and entry.get("job") and status.get("last_job") and status["last_job"] != entry["job"]:
            seen = status.get("last_job_file") or ""      # a job ran and ended between two reads
        else:
            seen = None
        # Only this start's own file counts: a print started at the screen meanwhile is not it.
        started = bool(seen is not None and ours and os.path.basename(seen) == ours)
        if started and ref and entry.get("keep") and not StartLog.expired(entry):
            # The sending window is still telling the printer which parts to skip; only it knows how many the
            # printer kept. Confirming here would count the planned number (0.6.12 and older did).
            return
        try:
            if started:
                if ref:
                    self.orders.confirm(ref, filename=entry.get("file") or "")
                    if state == "idle":
                        self.beds.set(printer_id, True)      # it printed and ended between two reads
                self.starts.clear(printer_id, before=asked_at)
            elif state == "idle" and StartLog.expired(entry):
                if ref:
                    self.orders.release(ref)
                self.starts.clear(printer_id, before=asked_at)
            else:
                return
        except Exception:       # noqa: BLE001 - never cut a status read short; try again on the next one
            debug("error", "settle start: %s" % debug_trace())
            return
        if ref:
            self.post_state()

    def _status_worker(self, printer):
        printer_id = printer["id"]
        asked_at = time.time()       # a start noted after this moment is not settled by this read
        try:
            status = make_client(printer, timeout=5).status()
        except FarmError as error:
            status = {"state": "offline", "state_text": "Offline", "detail": str(error), "filename": "", "progress": None,
                      "remaining_s": None, "nozzle": None, "bed": None, "errors": []}
        except PermissionError:
            status = {"state": "offline", "state_text": "Blocked", "detail": BLOCKED_TEXT, "filename": "", "progress": None,
                      "remaining_s": None, "nozzle": None, "bed": None, "errors": []}
        except Exception as error:
            debug("error", "status of %s: %s" % (printer.get("name", ""), debug_trace()))
            status = {"state": "offline", "state_text": "Error", "detail": str(error), "filename": "", "progress": None,
                      "remaining_s": None, "nozzle": None, "bed": None, "errors": []}
        ended, ended_file = None, ""
        notes_changed = False
        with self.lock:
            self._status_busy.discard(printer_id)
            self._status_at[printer_id] = time.monotonic()
            if self.store.get(printer_id) is None:
                return
            status["checked_at"] = time.time()   # wall clock, shown on the card
            before = (self.status.get(printer_id) or {}).get("state")
            if before != status.get("state"):
                debug("state", '%s: %s -> %s (%s) %s %s' % (
                    printer.get("name", ""), before, status.get("state"), debug_printer_text(status.get("state_text", "")),
                    ('file="%s"' % status["filename"]) if status.get("filename") else "no file", status.get("detail") or ""))
            event = None
            if status.get("state") in WATCHED_STATES:
                name = (self.store.get(printer_id) or printer).get("name") or "Printer"
                event = status_alert(self._watched.get(printer_id), status, name)
                # A resume is told in Orca only: on the card it would sit for the rest of the print, and the
                # pause note it answers is cleared below.
                resumed = (self._watched.get(printer_id) or {}).get("state") == "paused" and status["state"] == "printing"
                ended = run_result(self._watched.get(printer_id), status)
                ended_file = (self._watched.get(printer_id) or {}).get("filename") or ""
                self._watched[printer_id] = status
                note = self.notices.get(printer_id)
                if event and not resumed:
                    notes_changed = True
                    self.notices[printer_id] = {"level": event["level"], "text": event["head"], "detail": event["detail"],
                                                "kind": event["kind"], "reason": event["reason"], "advice": event["advice"],
                                                "progress": event["progress"], "part": event["part"], "short": event["short"], "at": status["checked_at"],
                                                "file": os.path.basename(ended_file or status.get("filename") or ""),
                                                "state": status["state"]}
                elif note and note["state"] != status["state"] and status["state"] in ("idle", "printing"):
                    # Over once the printer moved on: the next print runs, a pause was resumed, an
                    # error was cleared. A note raised while printing stays for the rest of the print.
                    del self.notices[printer_id]
                    self._notes_cleared[printer_id] = time.time()
                    notes_changed = True
            if printer_id in self.notices:
                status["notice"] = self.notices[printer_id]
            change = bed_needs_clearing(self.beds.get(printer_id), status)
            if change is not None:
                self.beds.set(printer_id, change)
            job = status.get("last_job")
            if job:
                if change is False or status.get("state") in ("printing", "paused"):
                    # Farm Send decided the bed is clear, or sees this job running: either way it is not a
                    # job that ran unseen (a print cancelled before it extruded leaves the bed clear).
                    self.bed_jobs.set(printer_id, job)
                elif not self.beds.get(printer_id):
                    known = self.bed_jobs.get(printer_id)
                    if known is None:
                        self.bed_jobs.set(printer_id, job)
                    elif known != job and status.get("state") == "idle":
                        # A job ran that no status read saw running: the bed may hold it. Ask for Bed cleared again.
                        self.beds.set(printer_id, True)
                        debug("bed", "%s: a job ran unseen since the bed was cleared" % printer.get("name", ""))
            status["needs_clearing"] = status.get("state") == "idle" and bool(self.beds.get(printer_id))
            if status.get("state") == "idle" and not status["needs_clearing"]:
                status["state_text"] = quiet_idle(status.get("state_text"))
            if ended:
                self.endings[printer_id] = ended
            elif status.get("state") in ("printing", "paused"):
                self.endings.pop(printer_id, None)
            if status["needs_clearing"]:
                # How the print on the bed ended: seen ending in this window, else what the printer
                # reports about its last print, else how Print history says it ended (kept across restarts
                # and windows: the Centauri Carbon 2 never reports a stop). "" when none is known.
                last = {"complete": "finished", "cancelled": "cancelled"}.get(status.get("last_result") or "", "")
                status["ended"] = self.endings.get(printer_id) or last or self.runs.ending(
                    printer_id, status.get("last_job_file") or status.get("filename") or "")
            self.status[printer_id] = status
            # "Started <file>" is only true while that print runs. Once the printer is idle again
            # (finished or cancelled) the line would be stale, so it is dropped.
            sent = self.sends.get(printer_id)
            stale = bool(sent and sent.get("started") and not sent.get("active") and status.get("state") == "idle"
                         and time.monotonic() - sent.get("at", 0) > 30)
            if stale:
                del self.sends[printer_id]
        if stale:
            self.post({"command": "send", "id": printer_id, "send": None})
        self._settle_start(printer_id, status, asked_at)
        size = status.get("nozzle_size")
        if size and (not printer.get("nozzle") or (printer.get("nozzle_learnt") and printer.get("nozzle") != size)):
            # Learnt from the printer when the presets gave none (Snapmaker U1), so the nozzle check runs; a size
            # learnt this way follows the printer. A size from the presets is never overwritten.
            with self.lock:
                known = self.store.get(printer_id)
                if known is not None and (not known.get("nozzle") or (known.get("nozzle_learnt") and known.get("nozzle") != size)):
                    try:
                        self.store.upsert(dict(known, nozzle=size, nozzle_learnt=True))
                    except (FarmError, OSError):
                        pass
        if notes_changed:
            self._save_notices()
        if ended:
            self.runs.end(printer_id, ended, ended_file)
        if event:
            self.events.add(printer, event["kind"], event["text"].replace("\n", ". ", 1).rstrip(".") + ("." if event["detail"] else ""),
                            level=event["level"], part=event["part"], filename=event["file"], reason=event["reason"],
                            progress=event["progress"])
            if event["kind"] == "paused":
                self.runs.paused(printer_id, event["reason"], event["file"])
            elif event["kind"] == "resumed":
                self.runs.resumed(printer_id)
            self._notify_printer(event["level"], event["text"], printer_id)
        self.post({"command": "status", "id": printer_id, "status": status})
