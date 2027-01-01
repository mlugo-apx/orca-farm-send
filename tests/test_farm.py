import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, HERE)

if os.environ.get("FARM_SEND_BUNDLE"):
    # Run the same tests against the single-file plugin OrcaSlicer actually loads, with a stand-in
    # for the orca module. Catches anything the bundler loses, which the source modules cannot show.
    import importlib.util
    import types

    orca = types.ModuleType("orca")
    orca.script = types.SimpleNamespace(ScriptPluginCapabilityBase=object)
    orca.base = object
    orca.plugin = lambda cls: cls
    sys.modules["orca"] = orca
    spec = importlib.util.spec_from_file_location("farm_send_bundle", os.environ["FARM_SEND_BUNDLE"])
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    FarmApp = core.FarmApp
    app_module = core          # the module FarmApp looks names up in: everything is in the one file
    print("testing bundle: %s" % os.environ["FARM_SEND_BUNDLE"], file=sys.stderr)
else:
    import core  # noqa: E402
    from app import FarmApp  # noqa: E402
    import app as app_module  # noqa: E402
from fakes import FakeCC1, FakeCC2, FakeMoonraker  # noqa: E402

U1_GCODE = "; HEADER_BLOCK_START\n; total layer number: 12\n; filament used [g] = 0.00, 3.50\n; total filament used [g] = 3.50\n" \
           "; estimated printing time (normal mode) = 1h 2m 3s\n; HEADER_BLOCK_END\nG28\nG1 X1\n" \
           "; CONFIG_BLOCK_START\n; filament_colour = #000000;#FFFFFF\n; filament_settings_id = \"PETG Black\";\"PETG White\"\n" \
           "; filament_type = PETG;PETG\n; post_process = \n; printer_model = Snapmaker U1\n" \
           "; printer_settings_id = Snapmaker U1 (0.4 nozzle) - #1\n; CONFIG_BLOCK_END\n"
CC2_GCODE = U1_GCODE.replace("Snapmaker U1 (0.4 nozzle) - #1", "CC1").replace("printer_model = Snapmaker U1", "printer_model = Elegoo Centauri Carbon 2")
U1_TWO_GCODE = U1_GCODE.replace("filament used [g] = 0.00, 3.50", "filament used [g] = 1.20, 3.50")     # black and white
CC2_TWO_GCODE = CC2_GCODE.replace("filament used [g] = 0.00, 3.50", "filament used [g] = 1.20, 3.50")   # black and white
CC2_FIVE_GCODE = CC2_GCODE.replace("filament used [g] = 0.00, 3.50", "filament used [g] = 1.00, 1.00, 1.00, 1.00, 1.00").replace(
    "filament_colour = #000000;#FFFFFF", "filament_colour = #000000;#FFFFFF;#898989;#F88D36;#000000").replace(
    "filament_settings_id = \"PETG Black\";\"PETG White\"", "filament_settings_id = \"PETG Black\";\"PETG White\";\"PETG Black\";\"PETG White\";\"PETG Black\"").replace(
    "filament_type = PETG;PETG", "filament_type = PETG;PETG;PETG;PETG;PETG")
CC1_GCODE = U1_GCODE.replace("Snapmaker U1 (0.4 nozzle) - #1", "Elegoo Centauri Carbon 0.4 nozzle").replace(
    "printer_model = Snapmaker U1", "printer_model = Elegoo Centauri Carbon").replace("; CONFIG_BLOCK_END", "; curr_bed_type = Cool Plate\n; CONFIG_BLOCK_END")


def write(folder, name, text):
    path = os.path.join(folder, name)
    with open(path, "w") as handle:
        handle.write(text)
    return path


def wait_for(predicate, timeout=6):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class CoreTests(unittest.TestCase):
    def test_meta(self):
        with tempfile.TemporaryDirectory() as folder:
            meta = core.parse_gcode_meta(write(folder, "a.gcode", U1_GCODE))
        self.assertEqual(meta["printer_model"], "Snapmaker U1")
        self.assertEqual(meta["time_s"], 3723)
        self.assertEqual(meta["filament_g"], 3.5)
        self.assertEqual(meta["layers"], 12)
        self.assertEqual(meta["post_process"], "")
        self.assertEqual(meta["filaments"], [{"slot": 2, "grams": 3.5, "color": "#FFFFFF", "preset": "PETG White", "type": "PETG"}])

    def test_meta_large_file_reads_head_and_tail_only(self):
        with tempfile.TemporaryDirectory() as folder:
            head, _, tail = U1_GCODE.partition("G28\nG1 X1\n")
            path = write(folder, "big.gcode", head + ("G1 X10 Y10 E1\n" * 200000) + tail)
            meta = core.parse_gcode_meta(path)
        self.assertEqual(meta["printer_model"], "Snapmaker U1")
        self.assertEqual(meta["time_s"], 3723)

    def test_model_match(self):
        self.assertTrue(core.model_matches("Elegoo Centauri Carbon 2", "Centauri Carbon 2"))
        self.assertTrue(core.model_matches("Elegoo Centauri Carbon 2", "CentauriCarbon2"))
        self.assertTrue(core.model_matches("Snapmaker U1", "Snapmaker U1"))
        self.assertFalse(core.model_matches("Snapmaker U1", "Elegoo Centauri Carbon 2"))
        self.assertFalse(core.model_matches("Elegoo Centauri Carbon", "Elegoo Centauri Carbon 2"))
        self.assertFalse(core.model_matches("", "Snapmaker U1"))
        self.assertFalse(core.model_matches("Snapmaker U1", ""))

    def test_job_filename(self):
        name = core.job_filename("my part/../x.stl", when=0)
        self.assertRegex(name, r"^x_\d{8}-\d{6}\.gcode$")
        self.assertNotIn("/", core.job_filename("a/b\\c:d*e?"))
        self.assertEqual(core.strip_model_suffix("part.STL"), "part")
        self.assertEqual(core.strip_model_suffix(".stl"), ".stl")
        self.assertEqual(core.strip_model_suffix("v1.2 bracket"), "v1.2 bracket")
        # OrcaSlicer numbers copies of an object after the extension.
        self.assertEqual(core.strip_model_suffix("Pool_Drain_v26.stl_2"), "Pool_Drain_v26")
        self.assertEqual(core.strip_model_suffix("bracket.3MF_12"), "bracket")
        self.assertEqual(core.strip_model_suffix("x.stl_a"), "x.stl_a")
        self.assertNotEqual(core.job_filename("a", when=1), core.job_filename("a", when=2))

    def test_part_name_drops_what_farm_send_added_to_the_file_name(self):
        self.assertEqual(core.part_name("Fixed_Lanai_Lighting_Clip_Standard_v3_2_PETG_2h28m_20261127-080532.gcode"),
                         "Fixed_Lanai_Lighting_Clip_Standard_v3_2")
        self.assertEqual(core.part_name("gcodes/Pool_Drain_x4_3h12m_20261120-172323.gcode"), "Pool_Drain")
        self.assertEqual(core.part_name("Pool_Drain_2in_10in_pill_v26.stl_2_PETG_3h25m_20261125-195531.gcode"),
                         "Pool_Drain_2in_10in_pill_v26")
        self.assertEqual(core.part_name("someone_elses_file.gcode"), "someone_elses_file")   # not ours: only .gcode goes
        self.assertEqual(core.part_name(""), "")

    def test_old_files_sent_from_a_kept_plate_are_marked(self):
        items = ["Pool Drain", "Pool", "Rail clip"]
        library = core.job_filename("Pool Drain_x4_3h12m")          # sent from the library
        sliced = core.job_filename("Pool Drain_PLA_3h12m")          # sliced, later kept under that name
        self.assertEqual(core.kept_item(library, items), "Pool Drain")
        self.assertEqual(core.kept_item(sliced, items), "Pool Drain")
        self.assertEqual(core.kept_item(core.job_filename("Pool Drain_x2").upper(), items), "Pool Drain")
        self.assertEqual(core.kept_item(core.job_filename("Pool Drain v2_PLA_1h"), items), "")   # a different part
        self.assertEqual(core.kept_item(core.job_filename("Rail clip holder_PLA_20m"), items), "")
        self.assertEqual(core.kept_item("someone_else.gcode", items), "")
        rows = core.old_list([{"name": "gcodes/" + library, "modified": 5, "size": 9}], ["Pool Drain"])
        self.assertEqual(rows[0]["kept"], "Pool Drain")
        self.assertNotIn("kept", core.old_list([{"name": library}])[0])

    def test_validate(self):
        good = {"name": "U1", "kind": core.KIND_MOONRAKER, "address": "http://192.168.0.60/", "model": "Snapmaker U1"}
        self.assertEqual(core.validate_printer(good)["address"], "192.168.0.60")
        for broken in ({"name": ""}, {"kind": "x"}, {"address": "bad host!"}, {"model": ""}, {"address": "1.2.3.4/../x"}):
            with self.assertRaises(core.FarmError):
                core.validate_printer(dict(good, **broken))

    def test_two_windows_saving_at_once_never_corrupt_a_shared_file(self):
        # 2026-11-29 review: one fixed temp name let two processes swap half-written files.
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "orders.json")
            books = [core.OrderBook(path), core.OrderBook(path)]
            errors = []
            def hammer(book, n):
                try:
                    for i in range(150):
                        book.orders = [{"id": "o%d-%d" % (n, i), "item": "x" * (i % 50), "plates": []}]
                        book.save()
                except Exception as error:
                    errors.append(error)
            threads = [threading.Thread(target=hammer, args=(book, n)) for n, book in enumerate(books)]
            for t in threads: t.start()
            for t in threads: t.join()
            self.assertEqual(errors, [])
            with open(path) as handle:
                json.load(handle)                                   # always whole
            self.assertEqual([n for n in os.listdir(folder) if n.endswith(".tmp")], [])

    def test_a_damaged_store_is_kept_aside_and_an_unreadable_one_is_never_saved_over(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "orders.json")
            with open(path, "w") as handle:
                handle.write('{"version": 1, "orders": [{"id": "a", "pla')       # cut off
            book = core.OrderBook(path)
            self.assertEqual(book.orders, [])
            self.assertIn("damaged", book.problem)
            kept = [n for n in os.listdir(folder) if n.startswith("orders.json.damaged-")]
            self.assertEqual(len(kept), 1)                          # the user's data is still there
            book.orders = [{"id": "b", "plates": []}]
            book.save()                                             # a fresh file is allowed after moving the damaged one aside
            self.assertEqual(core.OrderBook(path).orders[0]["id"], "b")
            # a file that exists but cannot be read is never replaced by an empty store
            if os.geteuid() != 0:
                os.chmod(path, 0)
                try:
                    locked = core.OrderBook(path)
                    self.assertIn("could not be read", locked.problem)
                    locked.orders = []
                    with self.assertRaises(core.FarmError):
                        locked.save()
                    runs = core.RunLog(path)
                    runs._save()                                    # silently skipped, never written
                finally:
                    os.chmod(path, 0o600)
                with open(path) as handle:
                    self.assertEqual(json.load(handle)["orders"][0]["id"], "b")

    def test_an_empty_cc2_roll_is_not_loaded_even_though_it_keeps_its_label(self):
        # Read on CC2-2, 2026-11-29: tray 3 empty (status 0) still reported PETG "RAPID PETG" #898989.
        reply = {"canvas_info": {"canvas_list": [{"canvas_id": 0, "connected": 1, "tray_list": [
            {"tray_id": 0, "filament_type": "PETG", "filament_name": "RAPID PETG", "filament_color": "#000000", "status": 2},
            {"tray_id": 1, "filament_type": "PETG", "filament_name": "RAPID PETG", "filament_color": "#FFFFFF", "status": 1},
            {"tray_id": 2, "filament_type": "PETG", "filament_name": "RAPID PETG", "filament_color": "#898989", "status": 0}]}]}}
        rolls = core.cc2_rolls(reply)
        self.assertEqual([r["loaded"] for r in rolls], [True, True, False])
        self.assertEqual(rolls[0]["name"], "RAPID PETG")
        self.assertEqual(core.toolhead_problem(rolls, 3, "PETG"), "toolhead 3 reports no filament")
        self.assertEqual(core.toolhead_problem(rolls, 2, "PETG"), "")

    def test_a_plate_still_printing_is_never_written_off_by_a_new_start(self):
        # Review 2026-11-29: a start planned from a view that missed another window's plate counted it as 0 good.
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "orders.json")
            a, b = core.OrderBook(path), core.OrderBook(path)
            a.orders = [{"id": "o1", "item": "Clip", "quantity": 48, "plates": []}]
            a.save()
            a.reserve("o1", "p", "P", 24, "rA", expected=48)
            with self.assertRaises(core.FarmError):
                b.reserve("o1", "p", "P", 24, "rB")               # a start is already in progress there
            a.confirm("rA", filename="a.gcode")
            with self.assertRaises(core.FarmError):
                b.reserve("o1", "p", "P", 24, "rB", expected=24)  # its plate is printing, not counted
            self.assertEqual(core.OrderBook(path).get("o1")["plates"][0]["state"], "printing")
            a.count("p", 20)
            a.confirm("rA", filename="again.gcode")               # a late confirm never reopens a count
            self.assertEqual(core.OrderBook(path).get("o1")["plates"][0]["state"], "counted")
            b.reserve("o1", "p", "P", 24, "rB", expected=28)      # counted: the printer takes the next plate

    def _closed_port(self):
        sock = socket.socket(); sock.bind(("127.0.0.1", 0)); port = sock.getsockname()[1]; sock.close()
        return port

    def test_a_connection_that_never_opened_is_known_not_to_have_started_anything(self):
        port = self._closed_port()
        with self.assertRaises(core.NotStarted):
            core.http_request("http://127.0.0.1:%d/printer/print/start" % port, "POST", b"", timeout=2)
        with self.assertRaises(core.NotStarted):
            core.websocket_rpc("127.0.0.1:%d" % port, "server.files.start_local_print", {}, timeout=2)
        # A Centauri Carbon 2 whose session cannot open never received the start request either.
        cc2 = core.make_client({"kind": core.KIND_CC2, "address": "127.0.0.1", "access_code": "x", "mqtt_port": port}, timeout=2)
        cc2._sn = "SERIAL"                     # known already: only the MQTT session is left to fail
        with self.assertRaises(core.NotStarted):
            cc2.start_print("plate.gcode", {"filament_slots": [1]})

    def test_the_start_log_only_forgets_starts_older_than_the_read(self):
        with tempfile.TemporaryDirectory() as folder:
            log = core.StartLog(os.path.join(folder, "starts.json"))
            log.begin("p", "a.gcode", now=time.time())
            at = log.entry("p")["at"]
            log.clear("p", before=at - 5)                         # a read that began before this start
            self.assertIsNotNone(log.entry("p"))
            log.clear("p", before=at + 5)
            self.assertIsNone(log.entry("p"))
            log.begin("p", "b.gcode", now=time.time() + 3600)    # noted "in the future": the clock was set back
            self.assertIsNone(log.pending("p"))

    def test_an_order_change_that_cannot_be_saved_does_not_stay_in_the_window(self):
        if os.geteuid() == 0:
            self.skipTest("root can write anywhere")
        with tempfile.TemporaryDirectory() as folder:
            book = core.OrderBook(os.path.join(folder, "orders.json"))
            book.add("Clip", 10)
            os.chmod(folder, 0o500)                               # nothing can be written there any more
            try:
                with self.assertRaises(core.FarmError):
                    book.add("Other", 5)
                self.assertEqual([o["item"] for o in book.orders], ["Clip"])
            finally:
                os.chmod(folder, 0o700)

    def test_reservations_from_the_future_and_reused_beds(self):
        plate = {"state": "reserved", "sent_at": time.time() + 86400}
        self.assertTrue(core.OrderBook.stale(plate))             # the clock was set back: not counted for a day
        with tempfile.TemporaryDirectory() as folder:
            book = core.OrderBook(os.path.join(folder, "orders.json"))
            book.orders = [{"id": "o1", "item": "Clip", "quantity": 48, "plates": [
                {"printer_id": "p", "parts": 24, "state": "printing", "good": None, "ref": "old"},
                {"printer_id": "p", "parts": 24, "state": "reserved", "good": None, "ref": "new", "sent_at": time.time()}]}]
            book.save()
            book.confirm("new")                                   # a new print was accepted on that bed
            states = [(p["ref"], p["state"], p["good"]) for p in core.OrderBook(book.path).get("o1")["plates"]]
            self.assertEqual(states, [("old", "counted", 0), ("new", "printing", None)])

    def test_a_reservation_nobody_settled_stops_counting(self):
        with tempfile.TemporaryDirectory() as folder:
            book = core.OrderBook(os.path.join(folder, "orders.json"))
            book.orders = [{"id": "o1", "item": "Clip", "quantity": 30, "plates": []}]
            book.save()
            book.reserve("o1", "u1", "U1-1", 24, "r1")
            self.assertEqual(core.OrderBook.totals(book.get("o1"))[2], 6)
            book.get("o1")["plates"][0]["sent_at"] -= core.RESERVE_TTL_S + 1
            self.assertEqual(core.OrderBook.totals(book.get("o1"))[2], 30)   # the window that made it is gone
            book.save()
            book.reserve("o1", "u1", "U1-1", 24, "r2")                      # and it is replaced on that printer
            self.assertEqual(len(core.OrderBook(book.path).get("o1")["plates"]), 1)

    def test_order_parts_are_reserved_at_the_click_and_a_stale_plan_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "orders.json")
            a, b = core.OrderBook(path), core.OrderBook(path)            # two OrcaSlicer windows
            a.orders = [{"id": "o1", "item": "Clip", "quantity": 30, "plates": []}]
            a.save()
            a.reserve("o1", "u1", "U1-1", 24, "r1", expected=30)
            self.assertEqual(core.OrderBook.totals(a.get("o1")), (0, 24, 6))
            with self.assertRaises(core.FarmError):                      # B planned from the same 30
                b.reserve("o1", "cc2", "CC2-1", 24, "r2", expected=30)
            b.reserve("o1", "u2", "U1-2", 6, "r3", expected=6)
            with self.assertRaises(core.FarmError):                      # covered
                b.reserve("o1", "u3", "U1-3", 6, "r4")
            a.release("r3")                                              # nothing was sent there
            self.assertEqual(core.OrderBook.totals(core.OrderBook(path).get("o1")), (0, 24, 6))
            a.confirm("r1", parts=20, filename="x.gcode")                 # the printer kept 20 of 24
            book = core.OrderBook(path)
            self.assertEqual(core.OrderBook.totals(book.get("o1")), (0, 20, 10))
            self.assertEqual(book.open_plate("u1")[1]["filename"], "x.gcode")

    def test_a_variant_roll_does_not_stand_in_for_a_plain_plate(self):
        rolls = [{"slot": 1, "type": "PETG", "name": "PETG-CF", "color": "#000000", "loaded": True},
                 {"slot": 2, "type": "PETG", "name": "RAPID PETG", "color": "#000000", "loaded": True}]
        self.assertIn("CF", core.toolhead_problem(rolls, 1, "PETG", "Elegoo RAPID PETG @ECC2"))
        self.assertEqual(core.toolhead_problem(rolls, 1, "PETG", "Elegoo PETG-CF @ECC2"), "")
        self.assertEqual(core.toolhead_problem(rolls, 2, "PETG", "ELEGOO Rapid PETG - Black"), "")   # RAPID is plain
        self.assertEqual(core.filament_variants("PLA Matte"), {"MATTE"})
        self.assertEqual(core.filament_variants("Prometheus"), set())     # whole words only

    def test_access_codes_are_never_written_to_disk(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "farm_send_printers.json")
            store = core.PrinterStore(path)
            saved = store.upsert({"name": "CC", "kind": core.KIND_CC2, "address": "10.0.0.5", "model": "Centauri Carbon 2",
                                  "access_code": "s3cret"})
            self.assertEqual(store.get(saved["id"])["access_code"], "s3cret")       # held in memory
            self.assertEqual(store.code_source(saved["id"], "access_code"), "typed")
            for name in os.listdir(folder):
                with open(os.path.join(folder, name)) as handle:
                    self.assertNotIn("s3cret", handle.read())
            # Another window, or OrcaSlicer started again, does not have a code typed here.
            self.assertEqual(core.PrinterStore(path).get(saved["id"])["access_code"], "")
            # A reload of this window's own store keeps it.
            time.sleep(0.02)
            core.PrinterStore(path).set_auto_open(False)
            self.assertTrue(store.sync())
            self.assertEqual(store.get(saved["id"])["access_code"], "s3cret")

    def test_codes_come_from_the_presets_and_follow_a_change_there(self):
        with tempfile.TemporaryDirectory() as folder:
            store = core.PrinterStore(os.path.join(folder, "p.json"))
            saved = store.upsert({"name": "CC", "kind": core.KIND_CC2, "address": "10.0.0.5", "model": "Centauri Carbon 2"})
            self.assertTrue(store.set_preset_codes({"10.0.0.5": {"access_code": "fromorca"}}))
            self.assertEqual(store.get(saved["id"])["access_code"], "fromorca")
            self.assertEqual(store.code_source(saved["id"], "access_code"), "preset")
            # An edit that keeps the preset's code does not pin it: a later change in the preset is used.
            store.upsert(dict(store.get(saved["id"]), name="CC renamed"))
            store.set_preset_codes({"10.0.0.5": {"access_code": "changed"}})
            self.assertEqual(store.get(saved["id"])["access_code"], "changed")
            # A different code typed here wins over the preset's until it is cleared.
            store.upsert(dict(store.get(saved["id"]), access_code="typed1"))
            store.set_preset_codes({"10.0.0.5": {"access_code": "again"}})
            self.assertEqual(store.get(saved["id"])["access_code"], "typed1")
            self.assertFalse(store.set_preset_codes({"10.0.0.5": {"access_code": "again"}}))   # nothing new

    def test_codes_left_on_disk_by_earlier_versions_are_removed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "farm_send_printers.json")
            with open(path, "w") as handle:
                json.dump({"version": 1, "printers": [{"id": "p1", "name": "CC", "kind": core.KIND_CC2, "address": "10.0.0.5",
                                                       "model": "Centauri Carbon 2", "access_code": "s3cret"}]}, handle)
            old = os.path.join(folder, "farm_send_printers_secrets.json")
            with open(old, "w") as handle:
                json.dump({"p1": {"access_code": "s3cret"}}, handle)
            store = core.PrinterStore(path)
            self.assertTrue(store.stale_on_disk)
            self.assertEqual(store.get("p1")["access_code"], "")            # not used: the preset gives it
            store.save()
            self.assertFalse(os.path.exists(old))
            with open(path) as handle:
                self.assertNotIn("s3cret", handle.read())
            self.assertFalse(core.PrinterStore(path).stale_on_disk)

    def test_an_older_window_is_noticed(self):
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "windows"))
            with open(os.path.join(folder, "windows", "old.json"), "w") as handle:
                json.dump({"version": "0.5.2", "seen": time.time()}, handle)
            self.assertTrue(core.older_windows_running(folder, "0.5.3"))
            self.assertFalse(core.older_windows_running(folder, "0.5.2"))
            self.assertFalse(core.older_windows_running(folder, "0.5.3", now=time.time() + 600))   # gone a while

    def test_store_roundtrip_and_permissions(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "p.json")
            store = core.PrinterStore(path)
            saved = store.upsert({"name": "CC", "kind": core.KIND_CC2, "address": "10.0.0.5", "model": "Centauri Carbon 2", "access_code": "s3cret"})
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            # a leftover world-readable temp file must not leak its mode into the saved file
            with open(path + ".tmp", "w") as handle:
                handle.write("stale")
            os.chmod(path + ".tmp", 0o644)
            store.save()
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            # A symlink planted at the temp name must never be written through. The link itself is
            # removed and a fresh private file is created in its place; its target stays untouched.
            target = os.path.join(folder, "elsewhere")
            with open(target, "w") as handle:
                handle.write("not ours")
            os.unlink(path + ".tmp")
            os.symlink(target, path + ".tmp")
            store.save()
            with open(target) as handle:
                self.assertEqual(handle.read(), "not ours")
            self.assertFalse(os.path.islink(path))
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            # each save writes through its own temp name, so nothing planted at a fixed name is used
            self.assertEqual([n for n in os.listdir(folder) if n.startswith("p.json.") and n.endswith(".tmp") and n != "p.json.tmp"], [])
            again = core.PrinterStore(path)
            self.assertEqual(again.get(saved["id"])["access_code"], "")      # codes are never saved
            self.assertEqual(again.hosts(), ["10.0.0.5"])
            again.remove(saved["id"])
            self.assertEqual(core.PrinterStore(path).printers, [])

    def test_store_survives_corrupt_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = write(folder, "p.json", "{not json")
            self.assertEqual(core.PrinterStore(path).printers, [])

    def test_presets_import(self):
        with tempfile.TemporaryDirectory() as folder:
            write(folder, "a.json", json.dumps({"name": "Elegoo Centauri Carbon 2 0.4 nozzle - CC1", "inherits": "Elegoo Centauri Carbon 2 0.4 nozzle", "print_host": "192.168.0.65", "printhost_apikey": "AAA"}))
            write(folder, "b.json", json.dumps({"name": "Snapmaker U1 (0.4 nozzle) - #1", "inherits": "Snapmaker U1 (0.4 nozzle)", "print_host": "192.168.0.60"}))
            write(folder, "c.json", json.dumps({"name": "K2", "inherits": "Anycubic Kobra 2 Max 0.4 nozzle", "print_host": ""}))
            write(folder, "d.json", json.dumps({"name": "MK3", "inherits": "Prusa MK3S 0.4 nozzle", "print_host": "192.168.0.78", "host_type": "octoprint"}))
            found = {p["name"]: p for p in core.presets_to_printers(folder)}
        self.assertEqual(set(found), {"CC1", "U1 #1"})
        self.assertEqual(core.short_printer_name("Elegoo Centauri Carbon 2 0.4 nozzle - CC1", "Elegoo Centauri Carbon 2 0.4 nozzle", "Elegoo Centauri Carbon 2"), "CC1")
        self.assertEqual(core.short_printer_name("Snapmaker U1 (0.4 nozzle) - #3", "Snapmaker U1 (0.4 nozzle)", "Snapmaker U1"), "U1 #3")
        self.assertEqual(core.short_printer_name("My printer", "Snapmaker U1 (0.4 nozzle)", "Snapmaker U1"), "My printer")
        self.assertEqual(found["CC1"]["kind"], core.KIND_CC2)
        self.assertEqual(found["CC1"]["access_code"], "AAA")
        self.assertEqual(found["CC1"]["model"], "Elegoo Centauri Carbon 2")
        self.assertEqual(found["U1 #1"]["model"], "Snapmaker U1")
        self.assertEqual(found["U1 #1"]["api_key"], "")


class DebugLogTests(unittest.TestCase):
    """The debug log is meant to be pasted into a public issue. Customer names live in part and file
    names on this farm, so nothing that could identify a person, device or network may reach it."""

    PRINTERS = [{"name": "Kitchen CC2", "address": "192.168.1.50", "access_code": "AB12CD"},
                {"name": "Mike's Garage U1", "address": "printer.local:7125", "api_key": "deadbeef0123456789"}]
    NAMES = ["Sarah Jones keychain", "Kate gift", "Lisa orders", "Wedding - Tom & Lisa", "Amy", "Zo\u00eb"]
    # Real shapes of what printers, Python and Farm Send produce, each holding something private.
    LEAKS = [
        'GET http://192.168.1.77:7125/server/files/metadata?filename=Sarah%20Jones%20Ring.gcode HTTP/1.1',
        '{"result":{"filename":"Emily Rose name tag_PLA_1h2m.gcode","print_stats":{"state":"printing"}}}',
        '{"Id":"","Data":{"Cmd":0,"Data":{},"RequestID":"a1b2","MainboardID":"7f3c0a9d11e2","TimeStamp":1700000000000,"From":1},"Topic":"sdcp/request/7f3c0a9d11e2"}',
        '{"Status":{"CurrentStatus":[1],"PrintInfo":{"Status":13,"CurrentLayer":5,"TotalLayer":200,"Filename":"Anna M\u00fcller Schl\u00fcsselanh\u00e4nger.gcode"}},"Topic":"sdcp/status/7f3c0a9d11e2"}',
        '{"Attributes":{"Name":"Centauri Carbon","MachineName":"Mikes Garage CC","MainboardIP":"192.168.1.88","MainboardID":"7f3c0a9d11e2","FirmwareVersion":"V1.1.46"}}',
        'open C:\\Users\\JohnSmith\\Documents\\orders\\cube.3mf',
        'open C:\\\\Users\\\\JohnSmith\\\\AppData',
        'path /Users/janedoe/Library/OrcaSlicer and /home/janedoe/.config/OrcaSlicer',
        'connect fe80::1ff:fe23:4567:890a%eth0 and [2001:db8::42]:7125 and johns-macbook.local',
        'auth Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJqb2huQGV4LmNvbSJ9.abc and X-Api-Key: deadbeef0123456789',
        'url-encoded name=John%20Smith%40example.com part=Sarah%27s%20ring mail jsmith@example.com',
        'part name Sarah Jones keychain (copy 2) and object: Johnny Appleseed Birthday Plaque',
        '{"plate_name":"Wedding - Tom & Lisa","object_name":"Tom & Lisa topper","folder":"Lisa orders"}',
        '{"exclude_object":{"objects":[{"name":"SARAH_JONES_KEYCHAIN.STL_ID_0_COPY_0"}],"current_object":"SARAH_JONES_KEYCHAIN.STL_ID_0_COPY_0"}}',
        '{"sn":"F012345678","token":"abc","accessCode":"98765432","access-code":"11112222","pin":"4321","lan_code":"55667788"}',
        'Content-Disposition: form-data; name="File"; filename="Kate gift.gcode"',
        "FileNotFoundError: [Errno 2] No such file or directory: '/home/x/Kate gift.gcode'",
        "{'name': 'Ann Lee', 'filename': 'Ann Lee.gcode'}",
        'ssid=MyHomeWiFi_Smiths wifi password: hunter22, mac aa:bb:cc:dd:ee:ff',
        'Kitchen CC2 at 192.168.1.50 code AB12CD; kitchen cc2; Mike\'s Garage U1 at printer.local:7125',
        'thumb data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk',
        'send P1: "Started Amy" ok and "Uploaded Zo\u00eb"',                              # short item names (review 2)
        "OSError: 'C:\\Users\\Sarah Jones\\AppData\\Roaming\\farm_send\\slices\\ab12cd34'",
        'HTTP 404 from printer: File gcodes/Sarah Jones keychain.gcode does not exist',
        'HTTP 404 from printer: File gcodes/Emily Rose name tag.gcode does not exist',      # a name not in the library
    ]
    FORBIDDEN = ["Sarah", "Jones", "Emily", "Rose", "Anna", "M\u00fcller", "Mikes", "Garage", "7f3c0a9d11e2", "192.168",
                 "JohnSmith", "janedoe", "fe80", "2001:db8", "johns-macbook", "eyJ", "deadbeef", "John", "Smith",
                 "jsmith", "Johnny", "Appleseed", "Lisa", "Tom", "SARAH", "F012345678", "98765432", "11112222", "4321",
                 "55667788", "Kate", "Ann Lee", "MyHomeWiFi", "hunter22", "aa:bb", "Kitchen", "kitchen", "AB12CD",
                 "printer.local", "iVBORw0K", "Amy", "Zo\u00eb"]

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.addCleanup(self.folder.cleanup)
        self.log = core.DebugLog(self.folder.name, "w1")
        self.log.set_context(self.PRINTERS, names=self.NAMES)

    def test_nothing_private_survives_redaction(self):
        for line in self.LEAKS:
            out = self.log.redact(line)
            for word in self.FORBIDDEN:
                self.assertNotIn(word, out, "%r leaked from %r: %r" % (word, line, out))

    def test_what_a_trouble_report_needs_survives(self):
        out = self.log.redact('{"Cmd":128,"Data":{"Ack":2},"CurrentLayer":5,"TotalTicks":3600,"code":"000000",'
                              '"state":"complete","FirmwareVersion":"V1.1.46"} temps 210.5/215 eta 01:02:03 '
                              'GET http://P1:7125/server/files/list TotalSize=12345')
        for kept in ('"Cmd":128', '"Ack":2', '"CurrentLayer":5', '"TotalTicks":3600', '"code":"000000"',
                     '"state":"complete"', "V1.1.46", "210.5/215", "01:02:03", ":7125/server/files/list", "TotalSize=12345"):
            self.assertIn(kept, out)
        self.assertIn("P1", self.log.redact("Kitchen CC2"))
        self.assertIn("P2", self.log.redact("printer.local:7125"))

    def test_short_or_numeric_saved_values_do_not_eat_numbers(self):
        self.log.set_context([{"name": "10", "address": "10.0.0.2", "access_code": "1234"}, {"name": "CC"}], names=["Box"])
        out = self.log.redact('{"Status":10,"TotalSize":12345,"CC1":true} Boxes')
        self.assertIn('"Status":10', out)
        self.assertIn('"TotalSize":12345', out)
        self.assertIn('"CC1":true', out)
        self.assertIn("Boxes", out)

    def test_safe_fields_keep_only_one_word_states_and_hex_colors(self):
        code = self.log.file_code
        out = core.debug_json('{"state":"Sarah Jones printing","color":"Jones","filament_color":"#FFAA00",'
                              '"status":"printing","state_message":"File Kate.gcode missing"}', code)
        for word in ("Sarah", "Jones", "Kate"):
            self.assertNotIn(word, out)
        self.assertIn('"filament_color":"#FFAA00"', out)
        self.assertIn('"status":"printing"', out)

    def test_debug_text_is_free_and_harmless_when_off(self):
        core.set_debug_sink(None)
        self.assertEqual(core.debug_reply(b'{"a":1}'), "")
        core.set_debug_sink(lambda event, text: None)
        self.addCleanup(core.set_debug_sink, None)
        self.assertIn("unreadable", core.debug_reply(b"[" * 3000 + b"]" * 3000))     # never raises

    def test_printer_json_is_allow_listed(self):
        code = self.log.file_code
        out = core.debug_json(b'42{"Status":{"PrintInfo":{"Status":13,"Filename":"/local/Kate gift.gcode","Note":"for Kate"},'
                              b'"CurrentStatus":[1]},"state":"printing","message":"File Kate gift.gcode not found"}', code)
        self.assertNotIn("Kate", out)
        self.assertIn('"Status":13', out)
        self.assertIn('"CurrentStatus":[1]', out)
        self.assertIn('"state":"printing"', out)
        self.assertIn("<text:", out)
        self.assertEqual(core.debug_json("not json at all", code), "<15 bytes, not JSON>")
        self.assertEqual(core.debug_json("pong", code), "pong")

    def test_codes_are_stable_but_salted_per_install(self):
        first = self.log.file_code("Kate gift.gcode")
        self.assertEqual(first, self.log.file_code("Kate gift.gcode"))
        self.assertTrue(first.endswith(".gcode>"))
        other = tempfile.TemporaryDirectory(); self.addCleanup(other.cleanup)
        self.assertNotEqual(first, core.DebugLog(other.name).file_code("Kate gift.gcode"))   # a guess cannot be checked
        salt = os.path.join(self.folder.name, core.DEBUG_SALT_FILE)
        if hasattr(os, "getuid"):
            self.assertEqual(stat.S_IMODE(os.stat(salt).st_mode), 0o600)

    def test_writes_only_while_on_redacted_before_cut_and_owner_only(self):
        self.log.write("state", "nothing yet")
        self.assertFalse(os.path.exists(self.log.path))           # off by default
        self.log.until = time.time() + 60
        self.log.write("send", '"Filename":"' + "x" * 950 + ' Sarah Jones Wedding"')
        (line,) = self.log.tail()
        self.assertNotIn("Sarah", line)                            # redacted first, then cut
        self.assertNotIn("Wedding", line)
        if hasattr(os, "getuid"):
            self.assertEqual(stat.S_IMODE(os.stat(self.log.path).st_mode), 0o600)
        self.log.write("send", "after", now=self.log.until + 1)     # switched itself off
        self.assertEqual(len(self.log.tail()), 1)

    def test_repeated_answers_are_counted_not_written(self):
        self.log.until = time.time() + 60
        for ms in range(50):
            self.log.write("http", "GET P1:80/printer/objects/query -> 200 in %d ms: {\"state\":\"printing\",\"eventtime\":%d.5}" % (ms, 384100 + ms))
        self.log.write("http", "GET P1:80/printer/objects/query -> 200 in 9 ms: {\"state\":\"complete\"}")
        lines = self.log.tail()
        self.assertEqual(len(lines), 2)
        self.assertIn("complete", lines[1])
        self.assertIn("repeated 49 more times", lines[1])

    def test_log_is_capped_at_two_files(self):
        self.log.until = time.time() + 60
        for number in range(3000):
            self.log.write("state", "line %d %s" % (number, "ok " * 290))
        self.assertTrue(os.path.exists(self.log.path + ".1"))
        self.assertLessEqual(self.log.size(), 2 * core.DEBUG_LOG_MAX + 2000)
        self.assertIn("line 2999", self.log.tail()[-1])
        self.log.clear()
        self.assertEqual(self.log.size(), 0)

    def test_switch_is_saved_and_turns_itself_off(self):
        store = core.PrinterStore(os.path.join(self.folder.name, "store.json"))
        store.set_debug(True, now=1000.0)
        self.assertEqual(core.PrinterStore(store.path).debug_until, 1000.0 + core.DEBUG_LOG_HOURS * 3600)
        store.set_debug(False)
        self.assertEqual(core.PrinterStore(store.path).debug_until, 0.0)


class CC1Tests(unittest.TestCase):
    """The first Centauri Carbon (experimental). These tests hold the guard rails: a wrong message can
    crash the printer's control program and kill a running print, and nobody on the project owns one."""

    def setUp(self):
        self.fake = FakeCC1(); self.addCleanup(self.fake.close)
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.client = core.make_client(self.fake.printer())
        core._CC1_UPLOAD_PORT.clear()

    def _gcode(self, size=0):
        return write(self.tmp.name, "plate.gcode", CC1_GCODE + ("G1 X2 ; padding\n" * (size // 16)))

    def _all_closed(self):
        self.assertTrue(wait_for(lambda: self.fake.open == 0))
        self.assertEqual(self.fake.clean_closes, self.fake.opened)       # every connection closed properly

    def test_idle_means_every_code_zero_and_no_job_running(self):
        idle = lambda codes, job: core.cc1_is_idle({"CurrentStatus": codes, "PrintInfo": {"Status": job}})
        for job in (0, 8, 9):
            self.assertTrue(idle([0], job), job)
        for job in (1, 5, 6, 7, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 99):
            self.assertFalse(idle([0], job), job)                        # anything else, known or not, is busy
        self.assertFalse(idle([0, 8], 0))
        self.assertFalse(idle([1], 9))
        self.assertFalse(idle([], 0))
        self.assertFalse(core.cc1_is_idle({}))
        self.assertTrue(idle(0, 0))                                      # older firmware: a number, not a list

    def test_status_is_read_and_translated(self):
        self.assertEqual(self.client.status()["state"], "idle")
        self.fake.codes, self.fake.job_status, self.fake.filename = [1], 13, "x.gcode"
        status = self.client.status()
        self.assertEqual((status["state"], status["filename"], status["progress"], status["remaining_s"]), ("printing", "x.gcode", 8.0, 3599))
        self.assertEqual(status["nozzle"], {"current": 215.0, "target": 215.0})
        self.fake.codes, self.fake.job_status = [0], 9
        self.assertEqual(self.client.status()["last_result"], "complete")
        self.fake.job_status = 8
        self.assertEqual(self.client.status()["last_result"], "cancelled")
        self.fake.job_status = 14
        self.assertEqual(self.client.status()["state"], "error")
        self.fake.codes, self.fake.job_status = [0], 6
        self.assertEqual(self.client.status()["state"], "paused")
        self.fake.codes, self.fake.job_status = [42], 0
        self.assertEqual(self.client.status()["state"], "busy")          # an unknown code is never idle
        self.fake.prefix = True                                          # "123{...}" frames from some firmware
        self.fake.codes = [0]
        self.assertEqual(self.client.status()["state"], "idle")
        self._all_closed()
        self.assertEqual(self.fake.bad_commands, [])

    def test_upload_and_start_send_exactly_what_orcaslicer_sends(self):
        path = self._gcode(size=2_500_000)                               # three pieces of 1 MB
        name = self.client.upload(path, "plate_x1.gcode")
        with open(path, "rb") as handle:
            self.assertEqual(self.fake.files["plate_x1.gcode"], handle.read())
        self.assertEqual([part["Offset"] for part in self.fake.upload_parts], ["0", "1048576", "2097152"])
        self.assertEqual(len({part["Uuid"] for part in self.fake.upload_parts}), 1)
        self.client.start_print(name, {"bed_leveling": True, "timelapse": False, "bed_type": "Cool Plate"})
        self.assertEqual(self.fake.started, [{"Filename": "/local/plate_x1.gcode", "StartLayer": 0, "Calibration_switch": 1,
                                              "PrintPlatformType": 1, "Tlp_Switch": 0}])
        self.assertEqual(self.client.status()["state"], "printing")
        self._all_closed()
        self.assertEqual(self.fake.bad_commands, [])

    def test_waits_while_the_printer_checks_a_new_file(self):
        self.fake.check_after_upload = 3
        self.client.upload(self._gcode(), "a.gcode")
        reads = self.fake.status_reads
        self.client.start_print("a.gcode", {})
        self.assertGreaterEqual(self.fake.status_reads - reads, 4)        # three "checking" reads, then idle
        self.assertEqual(len(self.fake.started), 1)

    def test_nothing_is_uploaded_onto_a_busy_printer_or_over_the_running_file(self):
        self.fake.codes, self.fake.job_status, self.fake.filename = [1], 13, "a.gcode"
        with self.assertRaisesRegex(core.FarmError, "Not uploaded: the printer is printing"):
            self.client.upload(self._gcode(), "b.gcode")
        self.fake.codes, self.fake.job_status = [0], 5                   # pausing still holds a job
        with self.assertRaisesRegex(core.FarmError, "Not uploaded"):
            self.client.upload(self._gcode(), "b.gcode")
        self.fake.codes, self.fake.job_status = [0], 9                   # finished, file still current
        with self.assertRaisesRegex(core.FarmError, "same name"):
            self.client.upload(self._gcode(), "a.gcode")
        self.assertEqual(self.fake.upload_parts, [])

    def test_the_start_is_never_sent_twice(self):
        old = core.CC1_START_ACK_WAIT
        core.CC1_START_ACK_WAIT = 0.5
        self.addCleanup(setattr, core, "CC1_START_ACK_WAIT", old)
        self.fake.no_start_ack = True
        # No answer, but the printer shows the print running: that counts as started.
        self.client.upload(self._gcode(), "a.gcode")
        self.client.start_print("a.gcode", {})
        self.assertEqual(len(self.fake.started), 1)
        # No answer and still idle: reported, never sent again.
        self.fake.codes, self.fake.job_status, self.fake.filename = [0], 0, ""
        self.fake.started.clear()
        with self.assertRaisesRegex(core.FarmError, "does not send the start again"):
            self.client.start_print("missing.gcode", {})
        self.assertEqual(len(self.fake.started), 1)
        self._all_closed()

    def test_no_start_when_the_printer_got_busy_after_the_upload(self):
        self.client.upload(self._gcode(), "a.gcode")
        # Someone starts another file at the printer before Farm Send sends its start.
        self.fake.codes, self.fake.job_status, self.fake.filename = [1], 13, "other.gcode"
        with self.assertRaisesRegex(core.FarmError, "not started: the printer is printing"):
            self.client.start_print("a.gcode", {})
        self.assertEqual(self.fake.started, [])

    def test_a_refused_start_is_explained(self):
        self.client.upload(self._gcode(), "a.gcode")
        self.fake.start_ack = 1
        with self.assertRaisesRegex(core.FarmError, "busy"):
            self.client.start_print("a.gcode", {})
        with self.assertRaisesRegex(core.FarmError, "cannot find the file"):
            self.client.start_print("missing.gcode", {})

    def test_firmware_variants_still_work(self):
        self.fake.omit_success = True            # OrcaSlicer only checks code == "000000"
        self.fake.echo_request_id = False        # the answer is matched by its command instead
        self.client.upload(self._gcode(), "a.gcode")
        self.client.start_print("a.gcode", {})
        self.assertEqual(self.client.status()["state"], "printing")

    def test_a_full_printer_says_so(self):
        self.fake.max_clients = 0
        with self.assertRaisesRegex(core.FarmError, "as many apps as it allows"):
            self.client.status()

    def test_upload_tries_the_other_port_and_remembers_it(self):
        spare = socket.socket(); spare.bind(("127.0.0.1", 0)); closed = spare.getsockname()[1]; spare.close()
        client = core.ElegooCC1("127.0.0.1", ws_port=self.fake.ws_port, upload_ports=(closed, self.fake.upload_port))
        client.upload(self._gcode(), "a.gcode")
        self.assertIn("a.gcode", self.fake.files)
        self.assertEqual(core._CC1_UPLOAD_PORT["127.0.0.1"], self.fake.upload_port)

    def test_only_known_commands_are_ever_sent(self):
        sock = self.client._open()
        try:
            for cmd in (258, 259, 320, 386, 387, 403, 129, 131, 512):
                with self.assertRaisesRegex(core.FarmError, "not known to be safe"):
                    self.client._command(sock, cmd, {}, 1)
        finally:
            sock.close()
        self.assertEqual(self.fake.bad_commands, [])

    def test_cancel(self):
        self.client.upload(self._gcode(), "a.gcode")
        self.client.start_print("a.gcode", {})
        self.client.cancel_print()
        status = self.client.status()
        self.assertEqual((status["state"], status["last_result"]), ("idle", "cancelled"))

    def test_import_and_validation(self):
        found = core.preset_to_printer({"print_host": "192.168.1.70", "printer_model": "Elegoo Centauri Carbon",
                                        "name": "Elegoo Centauri Carbon 0.4 nozzle - Shop", "host_type": "elegoolink"})
        self.assertEqual(found["kind"], core.KIND_CC1)
        self.assertEqual(found["access_code"], "")
        cc2 = core.preset_to_printer({"print_host": "192.168.1.71", "printer_model": "Elegoo Centauri Carbon 2",
                                      "name": "Elegoo Centauri Carbon 2 0.4 nozzle - A", "printhost_apikey": "abc"})
        self.assertEqual(cc2["kind"], core.KIND_CC2)
        neptune = core.preset_to_printer({"print_host": "192.168.1.72", "printer_model": "Elegoo Neptune 4", "host_type": "elegoolink"})
        self.assertIsNone(neptune)
        self.assertEqual(core.validate_printer(dict(found, name="CC1"))["kind"], core.KIND_CC1)
        self.assertFalse(core.model_matches("Elegoo Centauri Carbon", "Elegoo Centauri Carbon 2"))


class Cc2RemainingTimeTests(unittest.TestCase):
    """The CC2 reports 0 seconds left while it heats and levels; that read as "done now"."""

    def status(self, remaining, progress, filename="Clip_v3_2_PETG_2h57m_20261221-112018.gcode"):
        return core.normalize_cc2_status({"machine_status": {"status": 2, "progress": progress},
                                          "print_status": {"filename": filename, "remaining_time_sec": remaining}})

    def test_zero_at_start_uses_the_time_in_the_file_name(self):
        out = self.status(0, 0)
        self.assertEqual(out["state"], "printing")
        self.assertEqual(out["remaining_s"], 2 * 3600 + 57 * 60)

    def test_zero_part_way_scales_the_file_name_time(self):
        self.assertEqual(self.status(0, 50)["remaining_s"], (2 * 3600 + 57 * 60) // 2)

    def test_zero_without_a_time_in_the_name_shows_no_time(self):
        self.assertIsNone(self.status(0, 0, filename="nub12.8x6.4_v3_2.gcode")["remaining_s"])

    def test_printer_figure_is_kept_when_it_has_one(self):
        self.assertEqual(self.status(1200, 10)["remaining_s"], 1200)

    def test_zero_at_the_very_end_stays_zero(self):
        self.assertEqual(self.status(0, 99.5)["remaining_s"], 0)

    def test_file_name_times(self):
        self.assertEqual(core.filename_duration("a_PETG_25m_20261217-090907.gcode"), 25 * 60)
        self.assertEqual(core.filename_duration("/x/b_1d2h03m_2026.gcode"), 26 * 3600 + 180)
        self.assertIsNone(core.filename_duration("laura_clip_W136.53_H25.80_nub12.8x6.4_v3.gcode"))


class MoonrakerTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeMoonraker()
        self.addCleanup(self.fake.close)
        self.client = core.Moonraker(self.fake.address)

    def test_upload_never_starts_and_content_is_exact(self):
        with tempfile.TemporaryDirectory() as folder:
            data = os.urandom(700000)
            path = os.path.join(folder, "x.gcode")
            with open(path, "wb") as handle:
                handle.write(data)
            seen = []
            remote = self.client.upload(path, "x_1.gcode", progress=lambda a, b: seen.append((a, b)))
        self.assertEqual(remote, "x_1.gcode")
        self.assertEqual(self.fake.files["x_1.gcode"], data)
        self.assertEqual(self.fake.started, [])
        self.assertEqual(seen[-1], (700000, 700000))

    def test_status_and_start(self):
        status = self.client.status()
        self.assertEqual(status["state"], "idle")
        self.assertEqual(status["nozzle"]["current"], 220.0)  # the active tool, not the parked one
        self.fake.files["a.gcode"] = b"x"
        self.client.start_print("a.gcode")
        self.assertEqual(self.fake.started, ["a.gcode"])
        status = self.client.status()
        self.assertEqual((status["state"], round(status["progress"])), ("printing", 25))
        self.assertEqual(status["remaining_s"], 1800)

    def test_progress_is_the_slicers_figure_the_screen_shows_not_the_share_of_file_read(self):
        # Heating: the header and start G-code are read (the fake's file share is 25%), the slicer's M73 is still 0.
        self.fake.state, self.fake.estimated_time, self.fake.display_progress = "printing", 4000, 0.0
        core._MOONRAKER_ESTIMATES.clear()
        status = self.client.status()
        self.assertEqual((status["progress"], status["remaining_s"]), (0.0, 4000))
        self.fake.display_progress = 0.4
        status = self.client.status()
        self.assertEqual((round(status["progress"]), status["remaining_s"]), (40, 2400))

    def test_time_left_uses_the_slicer_estimate(self):
        self.fake.state, self.fake.estimated_time = "printing", 4000
        core._MOONRAKER_ESTIMATES.clear()
        self.assertEqual(self.client.status()["remaining_s"], 3000)   # 75% of the estimate is left
        self.client.status()
        self.assertEqual(self.fake.metadata_calls, 1)                 # asked once per file

    def test_time_left_early_in_a_print(self):
        # 25 minutes of heating and leveling, 1% of the file printed: no extrapolated 41 hours.
        self.assertIsNone(core.moonraker_remaining(0.01, 1500, None))
        self.assertEqual(core.moonraker_remaining(0.01, 1500, 18849), 18660)
        self.assertEqual(core.moonraker_remaining(0.25, 600, None), 1800)

    def test_start_missing_file_is_an_error(self):
        with self.assertRaises(core.FarmError):
            self.client.start_print("nope.gcode")

    def test_generic_moonraker_falls_back_to_the_standard_start(self):
        self.fake.files["a.gcode"] = b"x"
        self.assertEqual(self.client.start_print("a.gcode", {"bed_leveling": True}), "standard")
        self.assertEqual(self.client.status()["tools"], [])
        self.assertFalse(self.client.status()["has_print_options"])

    def test_snapmaker_start_carries_the_print_options(self):
        fake = FakeMoonraker(snapmaker=True)
        self.addCleanup(fake.close)
        client = core.Moonraker(fake.address)
        fake.files["a.gcode"] = b"x"
        self.assertEqual(client.start_print("a.gcode"), "snapmaker")          # leveling is on unless turned off
        fake.state = "standby"
        client.start_print("a.gcode", {"bed_leveling": False, "flow_calibrate": True, "timelapse": True})
        first, second = (call["options"] for call in fake.start_options)
        self.assertEqual((first["bed_level"], first["flow_calibrate"], first["time_lapse_camera"]), (1, 0, 0))
        self.assertEqual((second["bed_level"], second["flow_calibrate"], second["time_lapse_camera"]), (0, 1, 1))
        self.assertEqual(fake.start_options[0]["type"], "gcode")
        self.assertEqual(fake.started, ["a.gcode", "a.gcode"])
        with self.assertRaises(core.FarmError) as caught:
            client.start_print("missing.gcode")
        self.assertIn("File not found", str(caught.exception))

    def test_oversized_websocket_frame_is_refused_without_reading_it(self):
        import socket as socket_module
        server = socket_module.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        self.addCleanup(server.close)

        def serve():
            conn, _ = server.accept()
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n")
            conn.recv(4096)
            conn.sendall(b"\x81\x7f" + (2 ** 40).to_bytes(8, "big") + b"x" * 64)    # claims a 1 TB text frame
            time.sleep(1)
            conn.close()

        threading.Thread(target=serve, daemon=True).start()
        begin = time.time()
        with self.assertRaises(core.FarmError) as caught:
            core.websocket_rpc("127.0.0.1:%d" % server.getsockname()[1], "x", {}, timeout=5)
        self.assertIn("oversized", str(caught.exception))
        self.assertLess(time.time() - begin, 3)

    def test_snapmaker_reports_what_each_toolhead_holds(self):
        fake = FakeMoonraker(snapmaker=True)
        self.addCleanup(fake.close)
        tools = core.Moonraker(fake.address).status()["tools"]
        self.assertEqual(tools[1], {"slot": 2, "color": "#FFFFFF", "type": "PETG", "name": "", "loaded": True})
        self.assertFalse(tools[3]["loaded"])

    def test_api_key(self):
        fake = FakeMoonraker(api_key="k")
        self.addCleanup(fake.close)
        with self.assertRaises(core.FarmError) as caught:
            core.Moonraker(fake.address).status()
        self.assertIn("Access denied", str(caught.exception))
        self.assertEqual(core.Moonraker(fake.address, "k").status()["state"], "idle")

    def test_unreachable_is_fast_and_clean(self):
        begin = time.time()
        with self.assertRaises(core.FarmError):
            core.Moonraker("127.0.0.1:9", timeout=2).status()
        self.assertLess(time.time() - begin, 4)


class CC2Tests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeCC2()
        self.addCleanup(self.fake.close)
        self.client = core.ElegooCC2(self.fake.address, "abc123", mqtt_port=self.fake.mqtt_port)

    def test_identify_and_status(self):
        self.assertEqual(self.client.identify()["model"], "Centauri Carbon 2")
        self.assertEqual(self.client.status()["state"], "idle")
        self.fake.status_code = 2
        status = self.client.status()
        self.assertEqual((status["state"], status["progress"], status["remaining_s"]), ("printing", 40.0, 1200))
        self.fake.status_code = 5
        self.assertEqual(self.client.status()["state"], "busy")

    def test_chunked_upload_reassembles(self):
        with tempfile.TemporaryDirectory() as folder:
            data = os.urandom(2 * core.CHUNK + 12345)
            path = os.path.join(folder, "x.gcode")
            with open(path, "wb") as handle:
                handle.write(data)
            seen = []
            remote = self.client.upload(path, "pi\u00e8ce+(v2) [a]_1.gcode", progress=lambda a, b: seen.append(a))
        self.assertEqual(remote, "pi_ce+(v2)_[a]_1.gcode")   # ASCII, and identical to what start_print will send
        self.assertEqual(self.fake.files[remote], data)
        self.assertEqual(len(seen), 3)
        self.assertEqual(self.fake.started, [])

    def test_wrong_code(self):
        with self.assertRaises(core.FarmError) as caught:
            core.ElegooCC2(self.fake.address, "nope", mqtt_port=self.fake.mqtt_port).identify()
        self.assertIn("Access denied", str(caught.exception))

    def test_start_and_bed_mesh_retry(self):
        self.fake.files["a.gcode"] = b"x"
        self.fake.need_mesh_force = True
        self.client.start_print("a.gcode", {"bed_leveling": False, "timelapse": True})
        self.assertEqual(self.fake.started, ["a.gcode"])
        first, second = self.fake.start_requests
        self.assertEqual(first["storage_media"], "local")
        self.assertEqual(first["config"]["printer_check"], False)
        self.assertEqual(first["config"]["delay_video"], True)
        self.assertNotIn("bedlevel_force", first["config"])
        self.assertTrue(second["config"]["bedlevel_force"])

    def test_start_names_the_roll_of_each_filament(self):
        self.fake.files["a.gcode"] = b"x"
        self.assertEqual(self.client.start_print("a.gcode", {"filament_slots": [1]}), "roll 1")
        self.assertEqual(self.fake.start_requests[-1]["config"]["slot_map"], [{"t": 0, "canvas_id": 0, "tray_id": 0}])
        self.fake.status_code = 1
        self.assertEqual(self.client.start_print("a.gcode", {"filament_slots": [3, 2]}), "rolls 2, 3")
        self.assertEqual(self.fake.start_requests[-1]["config"]["slot_map"],
                         [{"t": 1, "canvas_id": 0, "tray_id": 1}, {"t": 2, "canvas_id": 0, "tray_id": 2}])
        self.fake.status_code = 1
        self.assertEqual(self.client.start_print("a.gcode", {"filament_slots": [1], "toolhead_map": {1: 2}}), "roll 2")
        self.assertEqual(self.fake.start_requests[-1]["config"]["slot_map"], [{"t": 0, "canvas_id": 0, "tray_id": 1}])

    def test_start_without_rolls_names_none(self):
        self.fake.files["a.gcode"] = b"x"
        self.assertEqual(self.client.start_print("a.gcode"), "")                  # file with unknown filaments
        self.assertNotIn("slot_map", self.fake.start_requests[-1]["config"])
        self.fake.status_code, self.fake.rolls = 1, []                             # no Canvas unit
        self.assertEqual(self.client.start_print("a.gcode", {"filament_slots": [1]}), "")
        self.assertNotIn("slot_map", self.fake.start_requests[-1]["config"])

    def test_start_refuses_a_filament_without_a_roll(self):
        self.fake.files["a.gcode"] = b"x"
        self.fake.rolls = self.fake.rolls[:2]
        with self.assertRaises(core.FarmError) as caught:
            self.client.start_print("a.gcode", {"filament_slots": [1, 3]})
        self.assertIn("no roll 3", str(caught.exception))
        self.assertEqual(self.fake.started, [])

    def test_printer_that_never_reports_rolls_is_asked_once(self):
        core._CC2_NO_ROLLS.discard(self.client.host)
        self.addCleanup(core._CC2_NO_ROLLS.discard, self.client.host)
        self.fake.files["a.gcode"] = b"x"
        self.fake.rolls = None
        self.assertEqual(self.client.status()["tools"], [])
        self.assertEqual(self.client.status()["tools"], [])
        self.assertEqual(self.fake.roll_calls, 1)
        self.assertEqual(self.client.start_print("a.gcode", {"filament_slots": [1]}), "")
        self.assertEqual(self.fake.started, ["a.gcode"])

    def test_status_lists_the_rolls(self):
        tools = self.client.status()["tools"]
        self.assertEqual([t["slot"] for t in tools], [1, 2, 3, 4])
        self.assertEqual(tools[0], {"slot": 1, "color": "#000000", "type": "PETG", "name": "", "loaded": True})

    def test_start_errors(self):
        with self.assertRaises(core.FarmError) as caught:
            self.client.start_print("missing.gcode")
        self.assertIn("not on the printer", str(caught.exception))
        self.fake.files["a.gcode"] = b"x"
        self.fake.status_code = 2
        with self.assertRaises(core.FarmError) as caught:
            self.client.start_print("a.gcode")
        self.assertIn("busy", str(caught.exception))

    def test_too_many_clients(self):
        self.fake.register_error = "too many clients"
        with self.assertRaises(core.FarmError) as caught:
            self.client.status()
        self.assertIn("too many", str(caught.exception))

    def test_many_polls_use_one_client_slot(self):
        for _ in range(12):
            self.assertEqual(self.client.status()["state"], "idle")
        fresh = core.ElegooCC2(self.fake.address, "abc123", mqtt_port=self.fake.mqtt_port)
        for _ in range(12):
            fresh.status()
        self.assertEqual(len(self.fake.registered), 1)

    def test_concurrent_requests_do_not_cross(self):
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.client.status()["state"])) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results, ["idle"] * 8)

    def test_list_and_delete(self):
        self.fake.files["a.gcode"] = b"x"
        self.assertEqual(self.client.list_files(), ["a.gcode"])
        self.client.delete_file("a.gcode")
        self.assertEqual(self.client.list_files(), [])


class InstallLayoutTests(unittest.TestCase):
    """A plugin installed from a file and one installed from the Plugin Hub live in different folders."""

    def test_data_dir_and_saved_printers_for_both_layouts(self):
        with tempfile.TemporaryDirectory() as data:
            plugins = os.path.join(data, "orca_plugins")
            layouts = {
                "file": (os.path.join(plugins, "farm_send.py", "farm_send.py"),
                         os.path.join(plugins, "plugin_data", "farm_send")),
                "hub": (os.path.join(plugins, "_subscribed", "user-123", "farm_send", "farm_send_any.py"),
                        os.path.join(plugins, "plugin_data", "_subscribed", "user-123", "farm_send")),
            }
            for name, (plugin_file, storage) in layouts.items():
                self.assertEqual(core.data_dir_of(plugin_file), data, name)
                self.assertEqual(core.data_dir_of(storage), data, name)
                os.makedirs(storage)
                store = core.PrinterStore(os.path.join(storage, core.STORE_FILE))
                store.upsert({"name": name, "kind": core.KIND_MOONRAKER, "address": "10.0.0.%d" % (len(name)), "model": "Snapmaker U1"})
            # Each copy asks for network access to its OWN printers only, never the other copy's.
            hosts = lambda name: sorted(host for path in core.saved_store_files(data, layouts[name][0])
                                        for host in core.PrinterStore(path).hosts())
            self.assertEqual(hosts("file"), ["10.0.0.4"])
            self.assertEqual(hosts("hub"), ["10.0.0.3"])
            # another plugin's data is not this plugin's business
            os.makedirs(os.path.join(plugins, "plugin_data", "other_plugin"))
            open(os.path.join(plugins, "plugin_data", "other_plugin", "secrets.json"), "w").close()
            self.assertEqual(len(core.saved_store_files(data, layouts["file"][0])), 1)
            # a hub copy that has saved nothing yet asks for nothing
            fresh = os.path.join(plugins, "_subscribed", "user-999", "farm_send", "farm_send_any.py")
            self.assertEqual(core.saved_store_files(data, fresh), [])

    def test_import_uses_the_presets_orcaslicer_has_loaded(self):
        with tempfile.TemporaryDirectory() as folder:
            live = [
                {"name": "Snapmaker U1 (0.4 nozzle) - #1", "print_host": "10.1.1.60", "printhost_apikey": "", "host_type": "moonraker",
                 "printer_model": "Snapmaker U1", "inherits": "Snapmaker U1 (0.4 nozzle)"},
                {"name": "Elegoo Centauri Carbon 2 0.4 nozzle - CC1", "print_host": ["10.1.1.65"], "printhost_apikey": "code1",
                 "host_type": None, "printer_model": "Elegoo Centauri Carbon 2", "inherits": "Elegoo Centauri Carbon 2 0.4 nozzle"},
                {"name": "Some other printer", "print_host": "", "printhost_apikey": None, "host_type": None, "printer_model": "X", "inherits": ""},
            ]
            stale_dir = os.path.join(folder, "stale")           # a second preset folder on disk: must be ignored
            os.makedirs(stale_dir)
            write(stale_dir, "old.json", json.dumps({"name": "Snapmaker U1 (0.4 nozzle) - #1", "inherits": "Snapmaker U1 (0.4 nozzle)",
                                                     "print_host": "10.9.9.99", "host_type": "moonraker"}))
            posts = []
            app = FarmApp(os.path.join(folder, "store"), posts.append, preset_dirs=[stale_dir], list_presets=lambda: live) \
                if os.makedirs(os.path.join(folder, "store")) is None else None
            app.handle({"command": "import_presets"})
            self.assertEqual(sorted(p["address"] for p in app.store.printers), ["10.1.1.60", "10.1.1.65"])
            cc = [p for p in app.store.printers if p["kind"] == core.KIND_CC2][0]
            self.assertEqual(cc["access_code"], "code1")

    def test_a_poll_reads_the_codes_from_the_presets_into_memory(self):
        with tempfile.TemporaryDirectory() as folder:
            live = [{"name": "Elegoo Centauri Carbon 2 0.4 nozzle - CC1", "print_host": "10.1.1.65", "printhost_apikey": "code1",
                     "host_type": None, "printer_model": "Elegoo Centauri Carbon 2", "inherits": "Elegoo Centauri Carbon 2 0.4 nozzle"}]
            store_dir = os.path.join(folder, "store")
            os.makedirs(store_dir)
            app = FarmApp(store_dir, lambda message: None, list_presets=lambda: live)
            app.handle({"command": "import_presets"})
            cc = app.store.printers[0]
            self.assertEqual(cc["access_code"], "code1")
            self.assertEqual(app.store.code_source(cc["id"], "access_code"), "preset")
            # OrcaSlicer started again: nothing on disk, the first poll reads the preset.
            again = FarmApp(store_dir, lambda message: None, list_presets=lambda: live)
            self.assertEqual(again.store.get(cc["id"])["access_code"], "")
            again.handle({"command": "init"})                  # the panel's first message, before any poll
            self.assertEqual(again.store.get(cc["id"])["access_code"], "code1")
            for root, _, names in os.walk(store_dir):
                for name in names:
                    with open(os.path.join(root, name), "rb") as handle:
                        self.assertNotIn(b"code1", handle.read(), name)

    def test_paths_outside_orcaslicer_give_nothing(self):
        self.assertEqual(core.data_dir_of("/somewhere/else/file.py"), "")
        self.assertEqual(core.data_dir_of(""), "")
        self.assertEqual(core.saved_store_files(""), [])


class WorkerPoolTests(unittest.TestCase):
    """All background work runs on workers started once, never on a thread started while a panel
    message is being handled (OrcaSlicer can credit such a thread to another plugin)."""

    def _pool_class(self):
        return core.WorkerPool if hasattr(core, "WorkerPool") else __import__("app").WorkerPool

    def test_jobs_run_and_a_failing_job_does_not_stop_the_workers(self):
        pool = self._pool_class()(size=3)
        pool.start()
        pool.start()                                   # starting twice adds no threads
        self.assertEqual(len(pool._threads), 3)
        done = []
        pool.submit(lambda: 1 / 0)
        for n in range(20):
            pool.submit(done.append, n)
        self.assertTrue(wait_for(lambda: len(done) == 20))
        self.assertEqual(sorted(done), list(range(20)))

    def test_no_thread_is_started_while_handling_panel_messages(self):
        fake = FakeMoonraker()
        self.addCleanup(fake.close)
        pool = self._pool_class()(size=6)
        pool.start()                                   # what execute() does, once
        with tempfile.TemporaryDirectory() as folder:
            posts = []
            app = FarmApp(folder, posts.append, spawn=pool.submit)
            printer = app.store.upsert({"name": "U1", "kind": core.KIND_MOONRAKER, "address": fake.address, "model": "Snapmaker U1"})
            started = []
            original = threading.Thread.start
            # Record what each new thread is for at the moment it starts. The fake printer's own
            # web server starts one thread per request; those are not the plugin's.
            threading.Thread.start = lambda self_: (started.append(repr(getattr(self_, "_target", None))), original(self_))[1]
            try:
                for command in ({"command": "init"}, {"command": "poll"}, {"command": "refresh"},
                                {"command": "refresh", "id": printer["id"]}, {"command": "check_storage"},
                                {"command": "cleanup", "printer_ids": [printer["id"]]}):
                    app.handle(command)
                self.assertTrue(wait_for(lambda: app.status.get(printer["id"], {}).get("state") == "idle"))
                self.assertTrue(wait_for(lambda: printer["id"] in app.storage))
            finally:
                threading.Thread.start = original
            mine = [t for t in started if "process_request" not in t and "serve_forever" not in t]
            self.assertEqual(mine, [], "a thread was started while handling a panel message")

    def test_before_start_jobs_still_run(self):
        pool = self._pool_class()(size=2)
        done = []
        pool.submit(done.append, "x")
        self.assertTrue(wait_for(lambda: done == ["x"]))


class CC2UploadTests(unittest.TestCase):
    """The printer refuses a burst of connections with HTTP 429, so a plate goes up over one."""

    def setUp(self):
        self.fake = FakeCC2(); self.addCleanup(self.fake.close)
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "plate.gcode")
        with open(self.path, "wb") as handle:
            handle.write(os.urandom(10_000))
        self.client = core.ElegooCC2(self.fake.address, "abc123", mqtt_port=self.fake.mqtt_port)
        old = (core.CHUNK, core.CC2_UPLOAD_PAUSE)
        core.CHUNK, core.CC2_UPLOAD_PAUSE = 1000, 0.01                # ten pieces, quick retries
        self.addCleanup(lambda: setattr(core, "CHUNK", old[0]) or setattr(core, "CC2_UPLOAD_PAUSE", old[1]))

    def test_all_pieces_share_one_connection(self):
        seen = []
        self.client.upload(self.path, "plate.gcode", progress=lambda sent, total: seen.append(sent))
        with open(self.path, "rb") as handle:
            self.assertEqual(self.fake.files["plate.gcode"], handle.read())
        self.assertEqual(len(self.fake.put_connections), 1)
        self.assertEqual(seen[-1], 10_000)

    def test_busy_printer_is_retried_and_the_piece_is_resent(self):
        self.fake.busy_puts = 3
        self.client.upload(self.path, "plate.gcode")
        with open(self.path, "rb") as handle:
            self.assertEqual(self.fake.files["plate.gcode"], handle.read())

    def test_gives_up_with_a_plain_message_when_it_stays_busy(self):
        self.fake.busy_puts = 99
        with self.assertRaises(core.FarmError) as caught:
            self.client.upload(self.path, "plate.gcode")
        self.assertIn("HTTP 429", str(caught.exception))
        self.assertNotIn("plate.gcode", self.fake.files)


class LibraryTests(unittest.TestCase):
    """Plates kept for reprinting: save from a slice, send later without slicing, pick the toolhead."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.addCleanup(self.folder.cleanup)
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.u1, self.cc2 = FakeMoonraker(snapmaker=True), FakeCC2()
        for fake in (self.u1, self.cc2):
            self.addCleanup(fake.close)
        self.posts = []
        self.app = FarmApp(self.folder.name, self.posts.append, default_name=lambda: "rail clip.stl")
        self.p_u1 = self.app.store.upsert({"name": "U1 #1", "kind": core.KIND_MOONRAKER, "address": self.u1.address,
                                           "model": "Snapmaker U1", "nozzle": 0.4})
        self.p_cc2 = self.app.store.upsert({"name": "CC1", "kind": core.KIND_CC2, "address": self.cc2.address,
                                            "model": "Centauri Carbon 2", "access_code": "abc123", "mqtt_port": self.cc2.mqtt_port})

    def _slice_and_save(self, item="Rail clip", parts=24, gcode=U1_GCODE):
        path = write(self.tmp.name, ".1.0.gcode", gcode)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        job = self.app.jobs[0]
        self.assertTrue(wait_for(lambda: job["ready"] or job["error"]))
        self.app.handle({"command": "library_save", "job_id": job["id"], "item": item, "parts": parts})
        return [post for post in self.posts if post.get("command") == "library_result"][-1]

    def _send(self, entry_id, printers, start=True, **extra):
        self.app.handle(dict({"command": "library_send", "id": entry_id, "printer_ids": [p["id"] for p in printers], "start": start}, **extra))
        self.assertTrue(wait_for(lambda: all(not self.app.sends.get(p["id"], {"active": True})["active"] for p in printers)))
        return [self.app.sends[p["id"]] for p in printers]

    def _status(self, printer):
        seen = lambda: len([post for post in self.posts if post.get("command") == "status" and post.get("id") == printer["id"]])
        before = seen()
        self.app.poll(force=True, only=printer["id"])
        self.assertTrue(wait_for(lambda: seen() > before))            # a fresh read, not the one already held

    def test_save_survives_the_project_closing_and_a_restart(self):
        self.assertTrue(self._slice_and_save()["ok"])
        (view,) = self.app.snapshot()["library"]
        self.assertEqual((view["item"], view["parts"], view["printer_model"]), ("Rail clip", 24, "Snapmaker U1"))
        self.assertEqual(view["printers"], [self.p_u1["id"]])
        self.assertEqual([f["slot"] for f in view["filaments"]], [2])
        self.app.project_closed()                                   # the slice copy goes, the kept plate stays
        other = FarmApp(self.folder.name, lambda message: None)
        (entry,) = other.library()
        with open(entry["path"]) as handle:
            self.assertEqual(handle.read(), U1_GCODE)
        self.assertEqual(entry["md5"], core.file_md5(entry["path"]))

    def test_a_newer_install_is_announced_and_an_older_one_is_not(self):
        own = tempfile.TemporaryDirectory(); self.addCleanup(own.cleanup)
        folder = self.app.storage_dir = own.name   # empty: the app recorded its own version in self.folder
        self.assertEqual(core.version_key("0.3.13"), (0, 3, 13))
        self.assertEqual(core.version_key("dev"), ())
        self.assertGreater(core.version_key("0.3.10"), core.version_key("0.3.9"))   # not compared as text
        core.record_version(folder, "0.3.13")
        core.record_version(folder, "0.3.12")            # an older window starting later changes nothing
        self.assertEqual(core.newest_installed(folder), "0.3.13")
        self.app.version = lambda: "0.3.12"
        self.app.check_newer(now=1000.0)
        self.assertEqual(self.app.snapshot()["newer"], "0.3.13")
        self.app.version = lambda: "0.3.13"
        self.app.check_newer(now=1010.0)                  # asked again within the minute: not looked at
        self.assertEqual(self.app.newer, "0.3.13")
        self.app.check_newer(now=1100.0)
        self.assertEqual(self.app.newer, "")
        self.app.version = lambda: "dev"                  # a source checkout never claims to be outdated
        self.app.check_newer(now=1200.0)
        self.assertEqual(self.app.newer, "")

    def _sent_earlier(self, item, ages_h):
        """Print history: one send of this plate name per age, in hours before now."""
        self.app.runs.sync()
        self.app.runs.runs += [{"id": "r%d" % i, "printer_id": self.p_u1["id"], "printer": "U1 #1", "file": "%s_20261201-000000.gcode" % item,
                                "item": item, "started_at": time.time() - age * 3600, "result": "finished"} for i, age in enumerate(ages_h)]
        self.app.runs._save()

    def test_a_plate_sent_before_or_already_in_the_library_says_so(self):
        # 2026-12-16: 276 of 293 prints were sliced fresh; one clip was sliced 9 times while in the library.
        job_view = lambda: self.app.snapshot()["jobs"][-1]
        path = write(self.tmp.name, ".1.0.gcode", U1_GCODE)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        self.assertTrue(wait_for(lambda: self.app.jobs[0]["ready"]))
        self.assertEqual((job_view()["sent_before"], job_view()["in_library"]), (0, None))     # new: nothing to say
        # Three sends, one of them to two printers a minute apart: 3 times. Another plate's sends don't count.
        self._sent_earlier("Rail_Clip", [50, 30, 30.02, 2])
        self._sent_earlier("rail clip v2", [1])
        self.assertEqual(job_view()["sent_before"], 3)
        # Saved now: this exact slice says "saved", no hint.
        self.assertTrue(self._slice_and_save(item="Lanai rail clips")["ok"])
        view = [j for j in self.app.snapshot()["jobs"]][-1]
        self.assertTrue(view["saved_as"])
        self.assertEqual((view["sent_before"], view["in_library"]), (0, None))
        self.assertEqual(self.app.library()[0]["source"], "rail clip")
        # Sliced again later (a new slice is a different file): the library plate of the same name is pointed to,
        # although its library name is different.
        kept = self.app.library()[0]["md5"]
        path = write(self.tmp.name, ".1.0.gcode", U1_GCODE + "; sliced again\n")
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        self.assertTrue(wait_for(lambda: any(j["ready"] and j.get("md5") not in (None, kept) for j in self.app.jobs)))
        new = next(j for j in self.app.jobs if j.get("md5") != kept)
        view = next(v for v in self.app.snapshot()["jobs"] if v["id"] == new["id"])
        self.assertFalse(view["saved_as"])
        self.assertEqual(view["in_library"]["item"], "Lanai rail clips")
        # Only for the printer type it was kept for: the same name sliced for the CC2 is not in the library.
        self.assertIsNone(core.library_match(self.app.library(), "rail clip", "Elegoo Centauri Carbon 2"))

    def test_plate_names_match_loosely_but_keep_their_version(self):
        key = core.plate_key
        self.assertEqual(key("Fixed Lanai_Lighting_Clip_Standard v3_2.stl"), key("fixed lanai lighting clip standard v3.2"))
        self.assertNotEqual(key("clip v3.2"), key("clip v3.3"))
        self.assertEqual(key("bracket.stl_2"), key("Bracket"))
        index = core.send_index([{"item": "clip v3.2", "started_at": t} for t in (100, 200, 5000, 9000)] +
                                [{"item": "", "file": "clip v3.2_20261201-000000.gcode", "started_at": 20000}])
        self.assertEqual(core.send_batches(index, "Clip_v3_2"), 4)            # 100 and 200 are one send
        self.assertEqual(core.send_batches(index, "clip v3.2", before=5000), 1)
        self.assertEqual(core.send_batches(index, "other"), 0)
        old = [{"id": "a", "item": "U1 Regular Clips Fixed Lanai Lighting Clip Standard v3.2", "printer_model": "Snapmaker U1", "saved_at": 1},
               {"id": "b", "item": "Clip", "printer_model": "Snapmaker U1", "saved_at": 2},
               {"id": "c", "item": "Anything", "source": "clip", "printer_model": "Snapmaker U1", "saved_at": 3}]
        self.assertEqual(core.library_match(old, "Fixed_Lanai_Lighting_Clip_Standard_v3_2", "Snapmaker U1")["id"], "a")
        self.assertEqual(core.library_match(old, "clip", "Snapmaker U1")["id"], "c")           # newest of b and c
        self.assertIsNone(core.library_match(old, "Lanai_Lighting_Clip_Standard_v3_3", "Snapmaker U1"))
        self.assertIsNone(core.library_match(old, "lip", "Snapmaker U1"))   # short names never match inside others

    def test_cc2_prints_a_kept_plate_from_the_roll_picked_in_the_dialog(self):
        self.assertTrue(self._slice_and_save(gcode=CC2_GCODE)["ok"])
        (entry,) = self.app.library()
        self._status(self.p_cc2)
        (result,) = self._send(entry["id"], [self.p_cc2], roll=3)
        self.assertTrue(result["ok"], result)
        # the plate was sliced with filament 2; the printer is told to print it from roll 3
        self.assertEqual(self.cc2.start_requests[-1]["config"]["slot_map"], [{"t": 1, "canvas_id": 0, "tray_id": 2}])
        self.assertIn("from roll 3", result["text"])

    def _card_send(self, printer, **extra):
        self.app.handle(dict({"command": "send", "printer_ids": [printer["id"]], "start": True, "options": {}}, **extra))
        self.assertTrue(wait_for(lambda: not self.app.sends.get(printer["id"], {"active": True})["active"]))
        return self.app.sends[printer["id"]]

    def test_cc2_card_send_prints_from_the_roll_picked_in_the_dialog(self):
        # 2026-12-05: the card's Upload and print offers Print from roll too, not only the library send.
        path = write(self.tmp.name, ".1.0.gcode", CC2_GCODE)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        self.assertTrue(wait_for(lambda: self.app.jobs[0]["ready"] or self.app.jobs[0]["error"]))
        self.cc2.rolls[2] = ("#F88D36", "PETG")              # roll 3 holds another color: picking it is the choice
        self._status(self.p_cc2)
        result = self._card_send(self.p_cc2, roll=3)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.cc2.start_requests[-1]["config"]["slot_map"], [{"t": 1, "canvas_id": 0, "tray_id": 2}])
        self.assertIn("from roll 3", result["text"])

    def test_cc2_card_send_moves_every_color_and_lets_colors_share_a_roll(self):
        path = write(self.tmp.name, ".1.0.gcode", CC2_TWO_GCODE)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        self.assertTrue(wait_for(lambda: self.app.jobs[0]["ready"] or self.app.jobs[0]["error"]))
        self._status(self.p_cc2)
        result = self._card_send(self.p_cc2, rolls={"1": 3, "2": 4})
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.cc2.start_requests[-1]["config"]["slot_map"],
                         [{"t": 0, "canvas_id": 0, "tray_id": 2}, {"t": 1, "canvas_id": 0, "tray_id": 3}])

    def test_cc2_card_send_lets_two_colors_share_a_roll(self):
        path = write(self.tmp.name, ".1.0.gcode", CC2_TWO_GCODE)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        self.assertTrue(wait_for(lambda: self.app.jobs[0]["ready"] or self.app.jobs[0]["error"]))
        self._status(self.p_cc2)
        result = self._card_send(self.p_cc2, rolls={"2": 1})                  # both colors from roll 1
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.cc2.start_requests[-1]["config"]["slot_map"],
                         [{"t": 0, "canvas_id": 0, "tray_id": 0}, {"t": 1, "canvas_id": 0, "tray_id": 0}])

    def test_cc2_color_check_stays_on_the_colors_left_as_sliced(self):
        path = write(self.tmp.name, ".1.0.gcode", CC2_TWO_GCODE)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        self.assertTrue(wait_for(lambda: self.app.jobs[0]["ready"] or self.app.jobs[0]["error"]))
        self.cc2.rolls[0] = ("#F88D36", "PETG")                               # roll 1: orange where black was sliced
        self._status(self.p_cc2)
        result = self._card_send(self.p_cc2, rolls={"2": 4})                  # filament 1 still as sliced
        self.assertIn("roll 1 holds a different color", result["text"])
        self.assertEqual(self.cc2.started, [])
        result = self._card_send(self.p_cc2, rolls={"1": 3, "2": 4})          # both moved: no color check
        self.assertTrue(result["ok"], result)

    def test_cc2_refuses_a_color_numbered_past_its_rolls_until_one_is_picked(self):
        path = write(self.tmp.name, ".1.0.gcode", CC2_FIVE_GCODE)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        self.assertTrue(wait_for(lambda: self.app.jobs[0]["ready"] or self.app.jobs[0]["error"]))
        self._status(self.p_cc2)
        result = self._card_send(self.p_cc2)
        self.assertIn("roll 5", result["text"])
        self.assertEqual(self.cc2.started, [])
        result = self._card_send(self.p_cc2, rolls={"5": 1})
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(self.cc2.start_requests[-1]["config"]["slot_map"]), 5)

    def test_cc2_card_send_refuses_a_picked_roll_of_another_material(self):
        path = write(self.tmp.name, ".1.0.gcode", CC2_GCODE)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        self.assertTrue(wait_for(lambda: self.app.jobs[0]["ready"] or self.app.jobs[0]["error"]))
        self.cc2.rolls[2] = ("#FFFFFF", "PLA")
        self._status(self.p_cc2)
        result = self._card_send(self.p_cc2, roll=3)
        self.assertFalse(result["ok"])
        self.assertIn("roll 3", result["text"])
        self.assertEqual(self.cc2.started, [])

    def test_cc2_refuses_a_kept_plate_in_another_color_until_confirmed(self):
        # 2026-12-01: CC2 roll colors are compared too, with the same confirm as a Snapmaker.
        self.assertTrue(self._slice_and_save(gcode=CC2_GCODE)["ok"])
        (entry,) = self.app.library()
        self.cc2.rolls[1] = ("#F88D36", "PETG")                               # orange where the plate wants white
        self._status(self.p_cc2)
        (result,) = self._send(entry["id"], [self.p_cc2])
        self.assertIn("roll 2 holds a different color", result["text"])
        self.assertEqual(self.cc2.started, [])
        (result,) = self._send(entry["id"], [self.p_cc2], options={"any_color": True})
        self.assertTrue(result["ok"], result)

    def test_save_needs_a_name_a_count_and_a_fresh_slice(self):
        self.assertFalse(self._slice_and_save(item="  ")["ok"])
        self.assertFalse(self._slice_and_save(parts=0)["ok"])
        self.assertFalse(self._slice_and_save(parts="many")["ok"])
        self.assertEqual(self.app.library(), [])
        self.app.handle({"command": "library_save", "job_id": "nope", "item": "X", "parts": 1})
        self.assertIn("no longer here", self.posts[-2]["text"] if self.posts[-1].get("command") == "state" else self.posts[-1]["text"])

    def test_send_as_sliced_and_from_another_toolhead(self):
        self._slice_and_save()
        entry_id = self.app.library()[0]["id"]
        self.app.project_closed()
        self._status(self.p_u1)
        (sent,) = self._send(entry_id, [self.p_u1])
        self.assertTrue(sent["ok"], sent)
        self.assertEqual(self.u1.start_options[-1]["options"]["map_table"], [[0, 0], [1, 1], [2, 2], [3, 3]])
        self.assertIn("Rail_clip_x24", self.u1.started[-1])
        self.u1.state = "standby"; self._status(self.p_u1)
        self.app.handle({"command": "bed_cleared", "id": self.p_u1["id"]})   # as a person would
        (sent,) = self._send(entry_id, [self.p_u1], toolhead=1)      # the file is for toolhead 2; print it from 1
        self.assertTrue(sent["ok"], sent)
        self.assertEqual(self.u1.start_options[-1]["options"]["map_table"], [[0, 0], [1, 0], [2, 2], [3, 3]])

    def test_library_send_moves_snapmaker_colors_and_refuses_a_fifth_toolhead(self):
        self._slice_and_save(gcode=U1_TWO_GCODE)
        entry_id = self.app.library()[0]["id"]
        self._status(self.p_u1)
        (sent,) = self._send(entry_id, [self.p_u1], toolheads={"1": 5})
        self.assertIn("only filaments 1 to 4", sent["text"])
        self.assertEqual(self.u1.started, [])
        (sent,) = self._send(entry_id, [self.p_u1], toolheads={"1": 3, "2": 1})
        self.assertTrue(sent["ok"], sent)
        self.assertEqual(self.u1.start_options[-1]["options"]["map_table"], [[0, 2], [1, 0], [2, 2], [3, 3]])

    def test_send_is_refused_for_an_empty_toolhead_wrong_material_or_wrong_printer(self):
        self._slice_and_save()
        entry_id = self.app.library()[0]["id"]
        self._status(self.p_u1); self._status(self.p_cc2)
        started = len(self.u1.started)
        (empty,) = self._send(entry_id, [self.p_u1], toolhead=4)     # the fake reports toolhead 4 empty
        self.assertIn("toolhead 4 reports no filament", empty["text"])
        self.u1.tools["filament_type"][0] = "PLA"
        self._status(self.p_u1)
        (material,) = self._send(entry_id, [self.p_u1], toolhead=1)
        self.assertIn("holds PLA", material["text"])
        (wrong,) = self._send(entry_id, [self.p_cc2])
        self.assertIn("sliced for Snapmaker U1", wrong["text"])
        self.assertEqual(len(self.u1.started), started)
        self.assertEqual(self.cc2.started, [])
        (upload,) = self._send(entry_id, [self.p_u1], start=False)   # uploading without printing is still fine
        self.assertTrue(upload["ok"], upload)

    def test_remap_is_refused_on_a_printer_that_cannot_do_it(self):
        plain = FakeMoonraker()                                       # an ordinary Klipper printer
        self.addCleanup(plain.close)
        printer = self.app.store.upsert({"name": "Other", "kind": core.KIND_MOONRAKER, "address": plain.address, "model": "Snapmaker U1"})
        self._slice_and_save()
        self._status(printer)
        (sent,) = self._send(self.app.library()[0]["id"], [printer], toolhead=1)
        self.assertFalse(sent["ok"])
        self.assertIn("cannot print from a different toolhead", sent["text"])
        self.assertEqual(plain.started, [])

    def test_delete_removes_both_files_and_a_half_entry_is_ignored(self):
        self._slice_and_save()
        entry = self.app.library()[0]
        os.remove(entry["path"])                                      # G-code gone: not listed
        self.app._library_cache = None
        self.assertEqual(self.app.library(), [])
        self._slice_and_save(item="Second")
        entry = self.app.library()[0]
        self.app.handle({"command": "library_delete", "id": entry["id"]})
        self.assertEqual(self.app.library(), [])
        self.assertFalse(os.path.exists(entry["path"]))

    def test_plan_whole_plates_when_no_printer_can_skip_parts(self):
        big, small = {"id": "b", "parts": 24, "printer_model": "Snapmaker U1"}, {"id": "s", "parts": 6, "printer_model": "Snapmaker U1"}
        cc = {"id": "c", "parts": 12, "printer_model": "Centauri Carbon 2"}
        u1 = lambda n: {"id": "u%d" % n, "model": "Snapmaker U1", "kind": core.KIND_MOONRAKER}
        plan = core.plan_order(30, [u1(1), u1(2), u1(3)], [big, small, cc])          # unlabelled plates: whole ones
        self.assertEqual([(x["printer_id"], x["entry_id"], x["parts"]) for x in plan], [("u1", "b", 24), ("u2", "s", 6)])
        self.assertEqual([x["entry_id"] for x in core.plan_order(4, [u1(1)], [big, small])], ["s"])       # smallest overshoot
        self.assertEqual(core.plan_order(10, [{"id": "k", "model": "Kobra"}], [big]), [])
        self.assertEqual(core.plan_order(0, [u1(1)], [big]), [])

    def test_plan_spreads_an_order_evenly_over_printers_that_can_skip_parts(self):
        plate = {"id": "p", "parts": 28, "objects": 28, "printer_model": "Snapmaker U1"}
        cc28 = {"id": "c28", "parts": 28, "printer_model": "Centauri Carbon 2"}
        cc2 = {"id": "c2", "parts": 2, "printer_model": "Centauri Carbon 2"}
        u1 = lambda n: {"id": "u%d" % n, "model": "Snapmaker U1", "kind": core.KIND_MOONRAKER}
        cc = lambda n: {"id": "c%d" % n, "model": "Centauri Carbon 2", "kind": core.KIND_CC2}
        counts = lambda plan: [(x["printer_id"], x["parts"]) for x in plan]
        self.assertEqual(counts(core.plan_order(10, [u1(1), u1(2), u1(3)], [plate])), [("u1", 4), ("u2", 3), ("u3", 3)])
        # A CC2 with only the full plate would print 28 for a share of 2: left out, the U1s take it all.
        self.assertEqual(counts(core.plan_order(10, [cc(1), cc(2), u1(1), u1(2), u1(3)], [plate, cc28])), [("u1", 4), ("u2", 3), ("u3", 3)])
        # With a small CC2 plate kept, it is two per printer.
        self.assertEqual(counts(core.plan_order(10, [cc(1), cc(2), u1(1), u1(2), u1(3)], [plate, cc28, cc2])),
                         [("c1", 2), ("c2", 2), ("u1", 2), ("u2", 2), ("u3", 2)])
        self.assertEqual(counts(core.plan_order(100, [u1(1), u1(2)], [plate])), [("u1", 28), ("u2", 28)])   # capped by the plate
        self.assertEqual(counts(core.plan_order(1, [u1(1), u1(2)], [plate])), [("u1", 1)])

    def test_order_is_worked_off_and_remembered(self):
        self._slice_and_save()                                        # Rail clip x24 for the U1
        self._status(self.p_u1)
        self.app.handle({"command": "order_save", "item": "Rail clip", "quantity": 40, "toolhead": 1, "note": "black"})
        (order,) = self.app.snapshot()["orders"]
        self.assertEqual((order["remaining"], order["in_library"], order["toolhead"]), (40, True, 1))
        self.app.handle({"command": "order_plan", "id": order["id"]})
        plan = [post for post in self.posts if post.get("command") == "order_plan"][-1]
        self.assertEqual([(x["printer_id"], x["parts"]) for x in plan["plan"]], [(self.p_u1["id"], 24)])
        self.app.handle({"command": "order_send", "id": order["id"], "picks": plan["plan"], "options": {}})
        # The parts count as printing from the click (reserved), before the upload and the start.
        self.assertEqual(self.app.snapshot()["orders"][0]["printing"], 24)
        self.assertTrue(wait_for(lambda: (self.app.sends.get(self.p_u1["id"]) or {}).get("started")))
        self.assertEqual(self.u1.start_options[-1]["options"]["map_table"][1], [1, 0])          # the order's toolhead
        self.assertEqual(self.app.snapshot()["orders"][0]["remaining"], 16)
        self.assertEqual(self.app.snapshot()["order_plates"][self.p_u1["id"]]["parts"], 24)
        self.app.handle({"command": "order_plan", "id": order["id"]})                            # that printer is taken now
        self.assertEqual([post for post in self.posts if post.get("command") == "order_plan"][-1]["plan"], [])
        self.app.handle({"command": "bed_cleared", "id": self.p_u1["id"], "good": 22})          # two came out bad
        order = self.app.snapshot()["orders"][0]
        self.assertEqual((order["good"], order["printing"], order["remaining"]), (22, 0, 18))
        again = FarmApp(self.folder.name, lambda message: None).snapshot()["orders"][0]          # survives a restart
        self.assertEqual((again["good"], again["remaining"], again["note"]), (22, 18, "black"))
        self.app.handle({"command": "order_delete", "id": order["id"]})
        self.assertEqual(self.app.snapshot()["orders"], [])

    def test_a_failed_start_does_not_count_toward_the_order(self):
        self._slice_and_save()
        self._status(self.p_u1)
        self.app.handle({"command": "order_save", "item": "Rail clip", "quantity": 24, "toolhead": 4})   # toolhead 4 is empty
        order = self.app.snapshot()["orders"][0]
        self.app.handle({"command": "order_send", "id": order["id"], "options": {},
                         "picks": [{"printer_id": self.p_u1["id"], "entry_id": self.app.library()[0]["id"]}]})
        self.assertTrue(wait_for(lambda: self.app.sends.get(self.p_u1["id"], {}).get("ok") is False))
        self.assertEqual(self.app.snapshot()["orders"][0]["printing"], 0)
        self.assertEqual(self.u1.started, [])

    def test_open_at_start_setting_defaults_on_and_is_remembered(self):
        self.assertTrue(self.app.snapshot()["auto_open"])
        self.app.handle({"command": "set_auto_open", "on": False})
        self.assertFalse(self.app.snapshot()["auto_open"])
        again = core.PrinterStore(self.app.store.path)
        self.assertFalse(again.auto_open)
        self.assertEqual(len(again.printers), 2)
        self.app.handle({"command": "set_auto_open", "on": True})
        self.assertTrue(core.PrinterStore(self.app.store.path).auto_open)

    def test_open_at_start_is_not_retried_after_an_attempt_that_never_finished(self):
        self.assertTrue(core.auto_open_begin(self.folder.name))
        self.assertFalse(core.auto_open_begin(self.folder.name))     # the earlier attempt left its mark
        core.auto_open_done(self.folder.name)
        self.assertTrue(core.auto_open_begin(self.folder.name))
        core.auto_open_done(self.folder.name)
        core.auto_open_done(self.folder.name)                        # removing twice is harmless

    def test_saving_into_a_folder_that_does_not_exist_yet_makes_it(self):
        self.app.handle({"command": "library_folder", "action": "add", "name": "Clips"})
        path = write(self.tmp.name, ".1.0.gcode", U1_GCODE)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        job = self.app.jobs[0]
        self.assertTrue(wait_for(lambda: job["ready"] or job["error"]))
        self.app.handle({"command": "library_save", "job_id": job["id"], "item": "Rail clip", "parts": 24,
                         "folder": "Clips / Brand new"})
        self.assertEqual(self.app.library()[0]["folder"], "Clips / Brand new")
        self.assertIn("Clips / Brand new", self.app.snapshot()["folders"])

    def _two_plates(self):
        jobs = []
        for index in (0, 1):
            path = write(self.tmp.name, ".1.%d.gcode" % index, U1_GCODE + "; plate %d\n" % index)
            self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
            job = self.app.jobs[0]
            self.assertTrue(wait_for(lambda: job["ready"] or job["error"]))
            jobs.append(job)
        return jobs

    def test_save_all_keeps_every_plate_with_its_own_name_and_folder(self):
        first, second = self._two_plates()
        self.app.handle({"command": "library_save_all", "rows": [
            {"job_id": first["id"], "item": "Basket small", "parts": 1, "folder": "Baskets / U1"},
            {"job_id": second["id"], "item": "Basket large", "parts": 2, "folder": ""}]})
        result = [post for post in self.posts if post.get("command") == "library_result"][-1]
        self.assertTrue(result["ok"], result)
        kept = {e["item"]: e for e in self.app.library()}
        self.assertEqual(kept["Basket small"]["folder"], "Baskets / U1")
        self.assertEqual(kept["Basket large"]["folder"], "")
        self.assertEqual(kept["Basket large"]["parts"], 2)
        views = {view["plate"]: view for view in self.app.snapshot()["jobs"]}
        self.assertEqual(views[1]["saved_as"], "Basket small")       # the panel marks them as saved
        self.assertEqual(views[2]["saved_as"], "Basket large")

    def test_save_all_saves_nothing_when_one_row_is_wrong(self):
        first, second = self._two_plates()
        self.app.handle({"command": "library_save_all", "rows": [
            {"job_id": first["id"], "item": "Basket small", "parts": 1, "folder": ""},
            {"job_id": second["id"], "item": "", "parts": 2, "folder": ""}]})
        result = [post for post in self.posts if post.get("command") == "library_result"][-1]
        self.assertFalse(result["ok"])
        self.assertIn("Plate 2", result["text"])
        self.assertEqual(self.app.library(), [])

    def test_a_sliced_plate_reports_its_labelled_parts_and_clear_drops_one_type_only(self):
        first, second = self._two_plates()
        view = self.app.snapshot()["jobs"][0]
        self.assertEqual(view["objects"], core.count_objects(first["path"]))
        self.assertEqual(view["saved_as"], "")
        self.app.handle({"command": "library_save", "job_id": first["id"], "item": "Kept", "parts": 3})
        self.app.handle({"command": "clear_slices", "key": first["key"]})
        self.assertEqual(self.app.jobs, [])
        self.assertFalse(os.path.exists(first["path"]))
        self.assertEqual(len(self.app.library()), 1)                 # the kept plate is untouched

    def _slice(self, name, gcode, plate=None):
        path = write(self.tmp.name, name, gcode)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "", plate)
        job = self.app.jobs[0]
        self.assertTrue(wait_for(lambda: job["ready"] or job["error"]))
        self.assertEqual(job["error"], "")
        return job

    def _restore(self, key):
        before = {id(job) for job in self.app.jobs}
        self.app.handle({"command": "restore_slices", "key": key})
        pending = [job for job in self.app.jobs if id(job) not in before]
        self.assertTrue(wait_for(lambda: all(job["ready"] or job["error"] for job in pending)))
        return pending

    def test_a_cleared_plate_comes_back_from_orcas_own_file(self):
        # Slice on an unchanged plate does not export again, so Bring back is the only way to get it back (2026-12-06).
        job = self._slice(".1.0.gcode", U1_GCODE, plate=1)
        key, md5 = job["key"], job["md5"]
        self.app.handle({"command": "clear_slices", "key": key})
        self.assertEqual(self.app.jobs, [])
        self.assertEqual(self.app.snapshot()["restorable"], {key: 1})
        (back,) = self._restore(key)
        self.assertEqual((back["error"], back["ready"], back["md5"], back["plate"], back["orca_plate"]), ("", True, md5, 1, True))
        self.assertTrue(os.path.exists(back["path"]))
        self.assertEqual(self.app.snapshot()["job_for"][self.p_u1["id"]], back["id"])       # the U1 card sends it again
        self.assertEqual(self.app.snapshot()["restorable"], {})
        self.assertEqual(self._restore(key), [])                                           # nothing left to bring back

    def test_a_cleared_plate_cannot_come_back_once_sliced_again_changed_or_closed(self):
        job = self._slice(".1.0.gcode", U1_GCODE)
        self.app.handle({"command": "clear_slices", "key": job["key"]})
        self.app.mark_stale()                                   # the plate was edited after Clear
        self.assertEqual(self.app.snapshot()["restorable"], {})

        job = self._slice(".1.0.gcode", U1_GCODE)
        self.app.handle({"command": "clear_slices", "key": job["key"]})
        time.sleep(0.01)
        write(self.tmp.name, ".1.0.gcode", U1_TWO_GCODE)        # OrcaSlicer sliced again into the same file
        self.assertEqual(self.app.snapshot()["restorable"], {})
        notes = []
        self.app._notify = lambda level, text: notes.append(text)
        self.assertEqual(self._restore(job["key"]), [])
        self.assertIn("sliced again", notes[0])

        job = self._slice(".1.0.gcode", U1_GCODE)
        self.app.handle({"command": "clear_slices", "key": job["key"]})
        self.app.project_closed()
        self.assertEqual(self.app.snapshot()["restorable"], {})

    def test_a_cleared_plate_whose_file_changed_unseen_is_refused(self):
        # Same size and time but other content: the md5 read at Clear decides.
        job = self._slice(".1.0.gcode", U1_GCODE)
        self.app.handle({"command": "clear_slices", "key": job["key"]})
        path, stat = job["source"], os.stat(job["source"])
        with open(path, "w") as handle:
            handle.write(U1_GCODE.replace("3.50", "3.51"))
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        (back,) = self._restore(job["key"])
        self.assertIn("changed since the plate was cleared", back["error"])
        self.assertFalse(back["ready"])
        self.assertEqual([j for j in self.app.jobs if j["ready"]], [])

    def test_bringing_back_an_earlier_printer_types_plate_leaves_the_newest_slice_in_charge(self):
        u1 = self._slice(".1.0.gcode", U1_GCODE)
        cc2 = self._slice(".2.0.gcode", CC2_GCODE)              # sliced for the next type: the U1 plate is settled
        self.app.handle({"command": "clear_slices", "key": u1["key"]})
        (back,) = self._restore(u1["key"])
        self.assertTrue(back["settled"])
        self.assertFalse(cc2.get("settled"))
        self.app.mark_stale()                                   # only the newest slice tracks the plate
        self.assertTrue(cc2["stale"])
        self.assertFalse(back["stale"])
        view = self.app.snapshot()["job_for"]
        self.assertEqual((view[self.p_u1["id"]], view[self.p_cc2["id"]]), (back["id"], cc2["id"]))

    def test_a_deleted_plate_takes_its_cleared_slice_with_it(self):
        self._slice(".1.0.gcode", U1_GCODE + "; plate 1\n", plate=1)
        job = self._slice(".1.1.gcode", U1_GCODE + "; plate 2\n", plate=2)
        self.app.handle({"command": "clear_slices", "key": job["key"]})
        self.app.plate_deleted(1)
        (back,) = self._restore(job["key"])
        self.assertEqual((back["error"], back["plate"]), ("", 1))      # plate 2 became plate 1

    def test_removing_one_plate_keeps_the_others_and_restore_brings_it_back(self):
        one = self._slice(".1.0.gcode", U1_GCODE + "; plate 1\n", plate=1)
        two = self._slice(".1.1.gcode", U1_GCODE + "; plate 2\n", plate=2)
        three = self._slice(".1.2.gcode", U1_GCODE + "; plate 3\n", plate=3)
        self.app.handle({"command": "choose_plate", "id": two["id"]})
        self.app.handle({"command": "pick_plate", "printer_id": self.p_u1["id"], "plate": 2})
        self.app.handle({"command": "remove_slice", "id": two["id"]})
        self.assertEqual([j["plate"] for j in self.app.jobs], [3, 1])
        self.assertFalse(os.path.exists(two["path"]))
        state = self.app.snapshot()
        self.assertEqual(state["job_for"][self.p_u1["id"]], three["id"])     # the newest plate left is sent instead
        self.assertNotIn(self.p_u1["id"], state["picks"])
        self.assertEqual(state["restorable"], {two["key"]: 1})
        self.app.handle({"command": "choose_plate", "id": one["id"]})     # the user moves on to plate 1
        (back,) = self._restore(two["key"])
        self.assertEqual((back["error"], back["plate"]), ("", 2))
        self.assertEqual(self.app.snapshot()["job_for"][self.p_u1["id"]], one["id"])   # restore does not take the dot
        self.assertTrue(back["settled"])                                    # plate 3, sliced later, tracks the plate

    def test_restoring_the_plate_the_cards_sent_sends_it_again(self):
        self._slice(".1.0.gcode", U1_GCODE + "; plate 1\n", plate=1)
        two = self._slice(".1.1.gcode", U1_GCODE + "; plate 2\n", plate=2)
        self.app.handle({"command": "remove_slice", "id": two["id"]})
        (back,) = self._restore(two["key"])
        self.assertEqual(self.app.snapshot()["job_for"][self.p_u1["id"]], back["id"])

    def test_a_second_window_does_not_remove_the_first_windows_sliced_plates(self):
        first, second = self._two_plates()
        other = FarmApp(self.folder.name, [].append, default_name=lambda: "x.stl")     # another window starts
        self.assertTrue(os.path.exists(first["path"]))
        self.assertTrue(os.path.exists(second["path"]))
        self.assertNotEqual(other.slice_dir, self.app.slice_dir)
        # Copies nobody touched for longer than the keep time are dropped, folder and all.
        other._clear_slice_dir(now=time.time() + 13 * 3600)
        self.assertFalse(os.path.exists(first["path"]))
        self.assertFalse(os.path.exists(self.app.slice_dir))

    def test_run_log_records_a_started_print_and_how_it_ended(self):
        self._slice_and_save(parts=24)
        entry = self.app.library()[0]
        self._send(entry["id"], [self.p_u1])
        self.assertTrue(wait_for(lambda: (self.app.sends.get(self.p_u1["id"]) or {}).get("started")))
        run = self.app.runs.runs[-1]
        self.assertEqual((run["printer"], run["item"], run["parts"], run["source"]), ("U1 #1", "Rail clip", 24, "library"))
        self.assertIsNone(run["result"])
        # another window sees it, and an ending is matched by printer and file
        other = core.RunLog(self.app.runs.path)
        self.assertEqual(len(other.runs), 1)
        self.assertFalse(other.end(self.p_u1["id"], "finished", "something_else.gcode"))
        self.assertTrue(other.end(self.p_u1["id"], "finished", run["file"]))
        self.assertFalse(other.end(self.p_u1["id"], "cancelled", run["file"]))      # already closed
        self.assertTrue(self.app.runs.good(self.p_u1["id"], 22))
        self.app.handle({"command": "runs"})
        shown = [post for post in self.posts if post.get("command") == "runs"][-1]
        self.assertEqual(shown["runs"][0]["result"], "finished")
        self.assertEqual(shown["runs"][0]["good"], 22)
        self.assertEqual(shown["printers"], [{"name": "U1 #1", "started": 1, "finished": 1, "failed": 0, "not_printer": 0, "pauses": 0}])

    def test_run_log_names_a_plate_sent_straight_from_a_slice_and_bed_cleared_drops_the_note(self):
        path = write(self.tmp.name, ".1.0.gcode", U1_GCODE)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        job = self.app.jobs[0]
        self.assertTrue(wait_for(lambda: job["ready"] or job["error"]))
        self.app.handle({"command": "send", "printer_ids": [self.p_u1["id"]], "start": True, "options": {}})
        self.assertTrue(wait_for(lambda: (self.app.sends.get(self.p_u1["id"]) or {}).get("started")))
        run = self.app.runs.runs[-1]
        self.assertEqual(run["item"], "rail clip")              # the plate, not the printer's name
        self.assertEqual(run["source"], "sliced")
        # a note about how the last print ended stays on the card until the bed is cleared
        pid = self.p_u1["id"]
        with self.app.lock:
            self.app.notices[pid] = {"level": "info", "text": "U1 #1 finished x.gcode", "at": 1.0, "state": "idle"}
            self.app.status[pid] = {"state": "idle", "notice": dict(self.app.notices[pid]), "needs_clearing": True}
        self.app.handle({"command": "bed_cleared", "id": pid})
        self.assertNotIn(pid, self.app.notices)
        self.assertNotIn("notice", self.app.status[pid])
        self.assertFalse(self.app.status[pid]["needs_clearing"])

    def test_a_busy_cc2_is_told_it_takes_files_only_when_idle_before_any_upload(self):
        # R2.5 (0.6.13): the whole file went up and the printer answered a bare HTTP 400.
        path = write(self.tmp.name, ".1.0.gcode", CC2_GCODE)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        self.assertTrue(wait_for(lambda: self.app.jobs[0]["ready"]))
        pid = self.p_cc2["id"]
        self.cc2.status_code, self.cc2.progress = 2, 40
        self._status(self.p_cc2)
        self.app.handle({"command": "send", "printer_ids": [pid], "start": False, "options": {}})
        self.assertTrue(wait_for(lambda: not self.app.sends.get(pid, {"active": True})["active"]))
        sent = self.app.sends[pid]
        self.assertFalse(sent["ok"])
        self.assertIn("takes files only when idle", sent["text"])
        self.assertEqual(self.cc2.files, {})
        self.cc2.status_code, self.cc2.progress = 1, None
        self._status(self.p_cc2)
        self.app.handle({"command": "send", "printer_ids": [pid], "start": False, "options": {}})
        self.assertTrue(wait_for(lambda: self.app.sends[pid].get("ok")), self.app.sends[pid])

    def test_print_history_gets_the_print_before_the_start_and_loses_it_if_refused(self):
        # R2.6 (0.6.13): the entry was written after the start, so a crash in between left no record.
        path = write(self.tmp.name, ".1.0.gcode", CC2_GCODE)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        self.assertTrue(wait_for(lambda: self.app.jobs[0]["ready"]))
        pid = self.p_cc2["id"]
        seen = []
        real = core.ElegooCC2.start_print
        def refuse(client, *args, **kwargs):
            seen.append([r.get("file") for r in self.app.runs.runs if r.get("printer_id") == pid])
            raise core.NotStarted("Not started: the printer refused it")
        core.ElegooCC2.start_print = refuse
        self.addCleanup(setattr, core.ElegooCC2, "start_print", real)
        self._status(self.p_cc2)
        before = len(self.app.runs.runs)
        self.app.handle({"command": "send", "printer_ids": [pid], "start": True, "options": {}})
        self.assertTrue(wait_for(lambda: not self.app.sends.get(pid, {"active": True})["active"]))
        self.assertFalse(self.app.sends[pid]["ok"])
        self.assertTrue(seen and seen[0], seen)                            # written before the request
        self.assertEqual(len(self.app.runs.runs), before)                  # and removed: nothing started
        core.ElegooCC2.start_print = real
        self._status(self.p_cc2)
        self.app.handle({"command": "send", "printer_ids": [pid], "start": True, "options": {}})
        self.assertTrue(wait_for(lambda: self.app.sends[pid].get("started")), self.app.sends[pid])
        self.assertEqual(len(self.app.runs.runs), before + 1)

    def test_a_sliced_plate_does_not_start_on_a_printer_holding_another_material(self):
        # 2026-11-29: clips sliced for PLA started on both CC2s, which held PETG on every roll.
        def slice_cc2(material):
            path = write(self.tmp.name, ".1.0.gcode", CC2_GCODE.replace("filament_type = PETG;PETG", "filament_type = %s" % material))
            self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
            job = self.app.jobs[0]
            self.assertTrue(wait_for(lambda: job["ready"] or job["error"]))
        pid = self.p_cc2["id"]
        slice_cc2("PLA;PLA")
        self._status(self.p_cc2)
        self.app.handle({"command": "send", "printer_ids": [pid], "start": True, "options": {}})
        sent = self.app.sends[pid]
        self.assertFalse(sent["ok"])
        self.assertIn("roll 2 holds PETG and the plate was sliced for PLA", sent["text"])
        self.assertEqual(self.cc2.files, {})                       # refused before anything was uploaded
        self.assertEqual(self.cc2.started, [])
        self.app.handle({"command": "send", "printer_ids": [pid], "start": False, "options": {}})   # Upload only still works
        self.assertTrue(wait_for(lambda: self.app.sends[pid].get("ok")), self.app.sends[pid])
        self.assertEqual(self.cc2.started, [])
        slice_cc2("PETG;PETG")                                     # the right material starts
        self.app.handle({"command": "send", "printer_ids": [pid], "start": True, "options": {}})
        self.assertTrue(wait_for(lambda: self.app.sends[pid].get("started")), self.app.sends[pid])

    def test_run_result_reads_how_a_print_ended(self):
        printing = {"state": "printing", "progress": 40}
        self.assertEqual(core.run_result(printing, {"state": "idle", "last_result": "cancelled"}), "cancelled")
        self.assertEqual(core.run_result(printing, {"state": "idle", "last_result": "complete"}), "finished")
        self.assertEqual(core.run_result({"state": "printing", "progress": 100}, {"state": "idle"}), "finished")
        self.assertEqual(core.run_result(printing, {"state": "idle"}), "stopped")
        self.assertEqual(core.run_result(printing, {"state": "error"}), "error")
        self.assertIsNone(core.run_result(printing, {"state": "printing", "progress": 41}))
        self.assertIsNone(core.run_result(None, {"state": "idle"}))
        self.assertIsNone(core.run_result({"state": "idle"}, {"state": "idle"}))

    def test_report_details_leave_out_names_addresses_and_codes(self):
        self.app.handle({"command": "report"})
        text = [post for post in self.posts if post.get("command") == "report"][-1]["text"]
        self.assertIn("Farm Send", text)
        self.assertIn("Snapmaker U1", text)
        self.assertIn("Centauri Carbon 2", text)
        for secret in ("abc123", self.u1.address, self.cc2.address, "U1 #1", "CC1"):
            self.assertNotIn(secret, text)

    def test_order_input_is_checked_and_toolhead_names_are_kept(self):
        for bad in ({"item": "", "quantity": 5}, {"item": "X", "quantity": 0}, {"item": "X", "quantity": "lots"}):
            self.app.handle(dict({"command": "order_save"}, **bad))
        self.assertEqual(self.app.snapshot()["orders"], [])
        self.app.handle({"command": "save_toolhead_names", "names": ["Black", "White", "Gray"]})
        self.assertEqual(FarmApp(self.folder.name, lambda message: None).snapshot()["toolhead_names"], ["Black", "White", "Gray", ""])

    def test_two_windows_do_not_overwrite_each_other(self):
        other = FarmApp(self.folder.name, lambda message: None)       # a second OrcaSlicer window, opened earlier
        added = self.app.store.upsert({"name": "U1 #9", "kind": core.KIND_MOONRAKER, "address": "192.0.2.9", "model": "Snapmaker U1"})
        other.store.set_cleanup({"mode": "count", "keep": 7})         # it saves a different setting
        names = lambda store: sorted(p["name"] for p in store.printers)
        self.assertIn("U1 #9", names(other.store))                    # ... without dropping the new printer
        self.app.handle({"command": "order_save", "item": "A", "quantity": 3})
        other.handle({"command": "order_save", "item": "B", "quantity": 4})
        self.assertEqual(sorted(o["item"] for o in self.app.snapshot()["orders"]), ["A", "B"])
        self.assertEqual(self.app.store.cleanup["keep"], 7)
        self._slice_and_save()
        self.assertEqual(len(other.snapshot()["library"]), 1)         # a plate kept in one window shows in the other
        self.assertIsNotNone(other.store.get(added["id"]))

    def test_folders_and_editing_a_kept_plate(self):
        path = write(self.tmp.name, ".1.0.gcode", U1_GCODE)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        job = self.app.jobs[0]
        self.assertTrue(wait_for(lambda: job["ready"]))
        self.app.handle({"command": "library_save", "job_id": job["id"], "item": "Rail clip", "parts": 24, "folder": "  Fence   clips "})
        (view,) = self.app.snapshot()["library"]
        self.assertEqual(view["folder"], "Fence clips")
        self.app.handle({"command": "library_edit", "id": view["id"], "item": "Rail clip v2", "parts": 20, "folder": "Deck"})
        (view,) = FarmApp(self.folder.name, lambda message: None).snapshot()["library"]      # written to disk
        self.assertEqual((view["item"], view["parts"], view["folder"], view["printer_model"]), ("Rail clip v2", 20, "Deck", "Snapmaker U1"))
        self.app.handle({"command": "library_edit", "id": view["id"], "item": "", "parts": 20, "folder": "Deck"})
        self.assertFalse([post for post in self.posts if post.get("command") == "library_result"][-1]["ok"])
        self.assertEqual(self.app.snapshot()["library"][0]["item"], "Rail clip v2")            # a bad edit changes nothing
        with open(self.app.library()[0]["path"]) as handle:
            self.assertEqual(handle.read(), U1_GCODE)                                           # the G-code is never touched

    def test_folders_can_be_made_renamed_and_removed(self):
        folder = lambda **m: self.app.handle(dict({"command": "library_folder"}, **m))
        folder(action="add", name=" Fence  clips ")
        self.assertEqual(self.app.snapshot()["folders"], ["Fence clips"])                        # an empty folder stays
        self._slice_and_save()
        entry_id = self.app.library()[0]["id"]
        self.app.handle({"command": "library_edit", "id": entry_id, "item": "Rail clip", "parts": 24, "folder": "Fence clips"})
        folder(action="rename", name="Fence clips", new="Clips")
        self.assertEqual(self.app.snapshot()["folders"], ["Clips"])
        self.assertEqual(self.app.snapshot()["library"][0]["folder"], "Clips")                   # its plate moved with it
        self.assertEqual(FarmApp(self.folder.name, lambda message: None).snapshot()["folders"], ["Clips"])
        folder(action="add", name="")
        self.assertFalse([post for post in self.posts if post.get("command") == "library_result"][-1]["ok"])
        folder(action="remove", name="Clips")
        snap = self.app.snapshot()
        self.assertEqual((snap["folders"], len(snap["library"]), snap["library"][0]["folder"]), ([], 1, ""))   # plate kept
        self.assertTrue(os.path.isfile(self.app.library()[0]["path"]))

    def test_folders_inside_folders(self):
        folder = lambda **m: self.app.handle(dict({"command": "library_folder"}, **m))
        folders = lambda: self.app.snapshot()["folders"]
        folder(action="add", name="Clips/ Vertical /Left")
        self.assertEqual(folders(), ["Clips", "Clips / Vertical", "Clips / Vertical / Left"])    # parents come with it
        self._slice_and_save()
        plate = lambda: self.app.snapshot()["library"][0]
        self.app.handle({"command": "library_edit", "id": plate()["id"], "item": "Rail clip", "parts": 24, "folder": "Clips / Vertical / Left"})
        folder(action="rename", name="Clips / Vertical", new="Clips / Upright")                  # carries what is inside
        self.assertEqual(folders(), ["Clips", "Clips / Upright", "Clips / Upright / Left"])
        self.assertEqual(plate()["folder"], "Clips / Upright / Left")
        folder(action="rename", name="Clips", new="Clips / Upright / Deeper")                    # not into itself
        self.assertIn("into itself", [post for post in self.posts if post.get("command") == "library_result"][-1]["text"])
        folder(action="remove", name="Clips / Upright")                                          # contents move up one level
        self.assertEqual(folders(), ["Clips", "Clips / Left"])
        self.assertEqual(plate()["folder"], "Clips / Left")
        folder(action="remove", name="Clips")
        self.assertEqual((folders(), plate()["folder"]), (["Left"], "Left"))
        self.assertEqual(FarmApp(self.folder.name, lambda message: None).snapshot()["folders"], ["Left"])
        self.assertEqual(FarmApp.folder_path("a/b/c/d/e/f"), "a / b / c / d")                    # depth is capped
        self.assertTrue(os.path.isfile(self.app.library()[0]["path"]))

    def _save_labelled(self, parts=4):
        """A U1 plate whose parts are labelled one by one, kept in the library."""
        labels = "".join("EXCLUDE_OBJECT_DEFINE NAME=clip_%d CENTER=1,1 POLYGON=[[0,0]]\n" % n for n in range(parts))
        path = write(self.tmp.name, ".1.0.gcode", labels + U1_GCODE)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        job = self.app.jobs[0]
        self.assertTrue(wait_for(lambda: job["ready"]))
        self.app.handle({"command": "library_save", "job_id": job["id"], "item": "Clip", "parts": parts})
        self.u1.objects = ["clip_%d" % n for n in range(parts)]
        old = (core.KEEP_PARTS_POLL, core.KEEP_PARTS_WAIT)
        core.KEEP_PARTS_POLL, core.KEEP_PARTS_WAIT = 0.01, 3
        self.addCleanup(lambda: setattr(core, "KEEP_PARTS_POLL", old[0]) or setattr(core, "KEEP_PARTS_WAIT", old[1]))
        self._status(self.p_u1)
        return self.app.snapshot()["library"][0]

    def test_print_only_some_parts_of_a_plate(self):
        view = self._save_labelled(4)
        self.assertTrue(view["countable"])
        (sent,) = self._send(view["id"], [self.p_u1], keep=1)
        self.assertTrue(sent["ok"], sent)
        self.assertIn("printing 1 of 4 parts", sent["text"])
        self.assertEqual(self.u1.excluded, ["clip_1", "clip_2", "clip_3"])     # the first part is kept
        self.assertEqual(self.u1.cancels, 0)

    def test_the_whole_plate_needs_no_skips(self):
        view = self._save_labelled(4)
        (sent,) = self._send(view["id"], [self.p_u1], keep=4)
        self.assertTrue(sent["ok"], sent)
        self.assertEqual(self.u1.excluded, [])
        self.assertNotIn("parts", sent["text"])

    def test_unconfirmed_skips_cancel_the_print(self):
        view = self._save_labelled(4)
        self.u1.ignore_skips = True                                            # the printer never confirms
        (sent,) = self._send(view["id"], [self.p_u1], keep=2)
        self.assertFalse(sent["ok"])
        self.assertIn("The print was cancelled", sent["text"])
        self.assertEqual(self.u1.cancels, 1)

    def test_an_order_plate_whose_part_count_failed_is_counted_at_bed_cleared(self):
        view = self._save_labelled(4)
        self.app.handle({"command": "order_save", "item": "Clip", "quantity": 3})
        order = self.app.snapshot()["orders"][0]
        self.u1.ignore_skips = True
        self.app.handle({"command": "order_send", "id": order["id"], "remaining": 3, "options": {},
                         "picks": [{"printer_id": self.p_u1["id"], "entry_id": view["id"], "parts": 3}]})
        self.assertTrue(wait_for(lambda: "cancelled" in ((self.app.sends.get(self.p_u1["id"]) or {}).get("text") or "")))
        # The cancelled print may have left parts: the plate waits for its count instead of vanishing.
        self.assertTrue(wait_for(lambda: self.p_u1["id"] in self.app.snapshot()["order_plates"]))
        self.assertTrue(self.app.beds.get(self.p_u1["id"]))

    def test_a_part_count_is_refused_where_it_cannot_work(self):
        self._slice_and_save()                                                 # no labelled parts in this G-code
        view = self.app.snapshot()["library"][0]
        self.assertFalse(view["countable"])
        self._status(self.p_u1)
        (sent,) = self._send(view["id"], [self.p_u1], keep=2)
        self.assertIn("cannot print a part count", sent["text"])
        labelled = self._save_labelled(4)
        (upload,) = self._send(labelled["id"], [self.p_u1], start=False, keep=2)
        self.assertIn("needs Start print", upload["text"])
        self.assertEqual(self.u1.started, [])

    def test_an_order_prints_only_what_it_needs(self):
        view = self._save_labelled(4)
        self.app.handle({"command": "order_save", "item": "Clip", "quantity": 3})
        order = self.app.snapshot()["orders"][0]
        self.app.handle({"command": "order_plan", "id": order["id"]})
        plan = [post for post in self.posts if post.get("command") == "order_plan"][-1]["plan"]
        self.assertEqual([(x["parts"], x["plate"]) for x in plan], [(3, 4)])
        self.app.handle({"command": "order_send", "id": order["id"], "picks": plan, "options": {}})
        self.assertEqual(self.app.snapshot()["orders"][0]["printing"], 3)       # reserved at the click
        self.assertTrue(wait_for(lambda: (self.app.sends.get(self.p_u1["id"]) or {}).get("started")))
        self.assertEqual(self.u1.excluded, ["clip_3"])
        self.assertEqual(self.app.snapshot()["order_plates"][self.p_u1["id"]]["parts"], 3)
        self.assertEqual(self.app.snapshot()["orders"][0]["remaining"], 0)

    def test_the_plate_number_is_the_one_orcaslicer_shows_not_the_file_counter(self):
        # 2026-11-29: OrcaSlicer's file names count every plate made this session, so plates 1 and 2
        # arrived as .1.gcode and .2.gcode and showed as Plates 2 and 3.
        def export(counter, plate, text):
            path = os.path.join(self.tmp.name, ".4242.%d.gcode" % counter)
            with open(path, "w") as handle:
                handle.write(text)
            self.app.on_slice_started(); self.app.on_gcode_exported(path, "", plate)
            job = self.app.jobs[0]
            self.assertTrue(wait_for(lambda: job["ready"] or job["error"]), job)
            return job
        export(1, 1, U1_GCODE)
        export(2, 2, U1_GCODE + "; second plate\n")
        self.assertEqual(sorted(view["plate"] for view in self.app.snapshot()["jobs"]), [1, 2])
        export(1, 1, U1_GCODE + "; resliced\n")                             # re-slicing plate 1 replaces plate 1 only
        self.assertEqual(sorted(view["plate"] for view in self.app.snapshot()["jobs"]), [1, 2])
        self.app.plate_deleted(1)                                            # plate 1 deleted in OrcaSlicer: 2 becomes 1
        self.assertEqual([view["plate"] for view in self.app.snapshot()["jobs"]], [1])
        held = self.app.jobs[0]["path"]
        export(7, None, U1_GCODE + "; old numbering\n")                    # not read from OrcaSlicer: the file's counter
        self.assertEqual(sorted(view["plate"] for view in self.app.snapshot()["jobs"]), [1, 8])
        # a correctly numbered slice replaces the badly numbered one: Slice all of 2 plates shows 2 plates
        export(9, 1, U1_GCODE); export(10, 2, U1_GCODE + "; second plate\n")
        self.assertEqual(sorted(view["plate"] for view in self.app.snapshot()["jobs"]), [1, 2])
        self.assertFalse(os.path.exists(held))

    def test_every_plate_of_a_project_is_held(self):
        def export(plate, text):
            path = os.path.join(self.tmp.name, ".4242.%d.gcode" % plate)
            with open(path, "w") as handle:
                handle.write(text)
            self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
            job = self.app.jobs[0]
            self.assertTrue(wait_for(lambda: job["ready"] or job["error"]), job)
            return job
        first = export(0, U1_GCODE)
        second = export(1, U1_GCODE + "; second plate\n")                    # "Slice all": one export per plate
        jobs = {view["plate"]: view for view in self.app.snapshot()["jobs"]}
        self.assertEqual(sorted(jobs), [1, 2])
        self.assertTrue(jobs[2]["chosen"] and not jobs[1]["chosen"])          # the cards send the newest slice
        self.assertEqual(self.app.snapshot()["job_for"][self.p_u1["id"]], second["id"])
        self.app.handle({"command": "choose_plate", "id": first["id"]})
        self.assertEqual(self.app.snapshot()["job_for"][self.p_u1["id"]], first["id"])
        self.app.handle({"command": "library_save", "job_id": first["id"], "item": "Left", "parts": 2})
        self.app.handle({"command": "library_save", "job_id": second["id"], "item": "Right", "parts": 2})
        self.assertEqual(sorted(view["item"] for view in self.app.snapshot()["library"]), ["Left", "Right"])
        again = export(0, U1_GCODE + "; resliced\n")                          # re-slicing plate 1 replaces plate 1 only
        self.assertEqual(sorted(view["plate"] for view in self.app.snapshot()["jobs"]), [1, 2])
        self.assertFalse(os.path.exists(first["path"]))
        self.assertTrue(os.path.exists(second["path"]) and os.path.exists(again["path"]))

    def test_a_swapped_color_is_caught_unless_confirmed(self):
        self._slice_and_save()                                               # sliced for toolhead 2, white
        entry_id = self.app.library()[0]["id"]
        self.u1.tools["filament_color_rgba"][1] = "FFD400FF"                 # someone loaded yellow there
        self._status(self.p_u1)
        (sent,) = self._send(entry_id, [self.p_u1])
        self.assertIn("toolhead 2 holds a different color", sent["text"])
        self.assertEqual(self.u1.started, [])
        (sent,) = self._send(entry_id, [self.p_u1], options={"any_color": True})
        self.assertTrue(sent["ok"], sent)
        self.assertEqual(core.color_gap("#000000", "#101010"), 48)           # near-black still counts as black
        self.assertEqual(core.color_gap("#FFFFFF", None), 0)

    def test_a_print_cancelled_while_heating_leaves_the_bed_clear(self):
        self.assertIsNone(core.bed_needs_clearing(False, {"state": "printing", "extruded_mm": 0.0}))
        self.assertTrue(core.bed_needs_clearing(False, {"state": "printing", "extruded_mm": 12.5}))
        self.assertTrue(core.bed_needs_clearing(False, {"state": "printing"}))               # not reported: assume a part

    def test_toolhead_map_table(self):
        self.assertEqual(core.toolhead_map_table(None), [[0, 0], [1, 1], [2, 2], [3, 3]])
        self.assertEqual(core.toolhead_map_table({2: 1}), [[0, 0], [1, 0], [2, 2], [3, 3]])
        self.assertEqual(core.toolhead_map_table({"3": "4", 9: 1, "x": 2}), [[0, 0], [1, 1], [2, 3], [3, 3]])
        self.assertEqual(core.toolhead_problem([], 2, "PETG"), "")   # nothing reported: nothing to check


class SharedSlotTests(unittest.TestCase):
    """Every OrcaSlicer window of one user shares a single client slot per Centauri Carbon 2."""

    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.addCleanup(core.set_shared_dir, None)
        core.set_shared_dir(self.folder)

    def _new_window(self):
        core._CC2_CLIENT_IDS.clear()   # what a second OrcaSlicer process starts with

    def test_same_id_across_processes_and_different_per_printer_and_computer(self):
        mine = core._cc2_client_id("SN1")
        # A real second process, always from the source module: the id rule is the same code.
        script = "import sys; sys.path.insert(0, %r); import core; core.set_shared_dir(%r); print(core._cc2_client_id('SN1'))"
        other = subprocess.run([sys.executable, "-c", script % (os.path.join(HERE, "..", "src"), self.folder)],
                               capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(mine, other)
        self.assertEqual(len(mine), 10)
        self.assertNotEqual(mine, core._cc2_client_id("SN2"))
        with tempfile.TemporaryDirectory() as elsewhere:   # another computer has another token
            core.set_shared_dir(elsewhere)
            self.assertNotEqual(mine, core._cc2_client_id("SN1"))

    def test_token_file_is_private_and_survives_damage(self):
        first = core._cc2_client_id("SN1")
        path = os.path.join(self.folder, "cc2_client_token")
        if os.name == "posix":
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path, "w") as handle:
            handle.write("garbage")
        self._new_window()
        again = core._cc2_client_id("SN1")
        self.assertEqual(len(again), 10)
        self.assertNotEqual(first, again)
        self._new_window()
        self.assertEqual(again, core._cc2_client_id("SN1"))

    def test_windows_take_turns(self):
        first, second = core._cc2_file_lock("SN1"), core._cc2_file_lock("SN1")
        self.assertTrue(first.acquire(1))
        self.assertFalse(second.acquire(0.2))
        self.assertTrue(core._cc2_file_lock("SN2").acquire(0.2))   # another printer is not held up
        first.release()
        self.assertTrue(second.acquire(1))
        second.release()

    def test_many_windows_fit_in_one_printer_slot(self):
        fake = FakeCC2()
        self.addCleanup(fake.close)
        fake.max_clients = 1
        for _ in range(4):
            self._new_window()
            client = core.ElegooCC2(fake.address, "abc123", mqtt_port=fake.mqtt_port)
            self.assertEqual(client.status()["state"], "idle")
        self.assertEqual(len(fake.registered), 1)

    def test_without_a_shared_folder_each_process_has_its_own_id(self):
        core.set_shared_dir(None)
        first = core._cc2_client_id("SN1")
        self._new_window()
        self.assertNotEqual(first, core._cc2_client_id("SN1"))


class AppTests(unittest.TestCase):
    def setUp(self):
        core._CC2_LAST_JOBS.clear()     # no newest-job cache carried over from another test's fake printer
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.orca_tmp = tempfile.TemporaryDirectory()      # stands in for OrcaSlicer's temp folder
        self.addCleanup(self.orca_tmp.cleanup)
        self.u1, self.u1b, self.cc2 = FakeMoonraker(), FakeMoonraker(), FakeCC2()
        for fake in (self.u1, self.u1b, self.cc2):
            self.addCleanup(fake.close)
        self.posts, self.notes = [], []
        self.app = FarmApp(self.folder.name, self.posts.append, lambda level, text: self.notes.append((level, text)),
                           default_name=lambda: "widget.stl")
        self.p_u1 = self.app.store.upsert({"name": "U1 #1", "kind": core.KIND_MOONRAKER, "address": self.u1.address, "model": "Snapmaker U1"})
        self.p_u1b = self.app.store.upsert({"name": "U1 #2", "kind": core.KIND_MOONRAKER, "address": self.u1b.address, "model": "Snapmaker U1"})
        self.p_cc2 = self.app.store.upsert({"name": "CC1", "kind": core.KIND_CC2, "address": self.cc2.address, "model": "Centauri Carbon 2",
                                            "access_code": "abc123", "mqtt_port": self.cc2.mqtt_port})
        self.addCleanup(self._settle)      # runs before the folders are removed (cleanups run last-in first)

    def _settle(self):
        """Let background status reads and sends finish: they write shared files (learnt nozzle size,
        bed job ids) that would otherwise land in a folder being removed."""
        wait_for(lambda: not self.app._status_busy and not self.app._maint_busy and not any((s or {}).get("active") for s in self.app.sends.values()))
        time.sleep(0.3)

    def _fresh_status(self, printer):
        seen = lambda: len([p for p in self.posts if p.get("command") == "status" and p.get("id") == printer["id"]])
        before = seen()
        self.app.poll(force=True, only=printer["id"])
        self.assertTrue(wait_for(lambda: seen() > before))
        return self.app.status[printer["id"]]

    def test_a_print_that_ran_unseen_makes_the_bed_need_clearing(self):
        # 2026-11-29 review: the bed flag only knew prints a panel saw. The printer's own job id tells.
        pid = self.p_u1["id"]
        self.assertFalse(self._fresh_status(self.p_u1)["needs_clearing"])
        self.assertEqual(self.app.bed_jobs.get(pid), "000001")           # noted while the bed counts as clear
        self.u1.jobs.append("000002")                                    # printed at the screen, no panel open
        self.assertTrue(self._fresh_status(self.p_u1)["needs_clearing"])
        self.slice()
        (sent,) = self.send([self.p_u1], True)
        self.assertIn("clear the bed", sent["text"])
        self.assertEqual(self.u1.started, [])
        self.app.handle({"command": "bed_cleared", "id": pid})
        self.assertEqual(self.app.bed_jobs.get(pid), "000002")
        (sent,) = self.send([self.p_u1], True)
        self.assertTrue(sent["started"], sent)
        # A job that ran between the last status read and the start is caught at the start itself.
        self.u1.state = "standby"
        self.app.handle({"command": "bed_cleared", "id": pid})
        self._fresh_status(self.p_u1)
        self.app.handle({"command": "bed_cleared", "id": pid})
        self.u1.jobs.append("00000F")
        (sent,) = self.send([self.p_u1], True)
        self.assertIn("did not see", sent["text"])
        self.assertEqual(len(self.u1.started), 1)

    def test_a_start_whose_answer_was_lost_blocks_other_starts_there(self):
        pid = self.p_u1["id"]
        self._fresh_status(self.p_u1)
        self.slice()
        self.u1.drop_start_reply = "unstarted"
        (sent,) = self.send([self.p_u1], True)
        self.assertIn("may have started", sent["text"])
        self.assertTrue(self.app.starts.pending(pid)["uncertain"])
        # Another OrcaSlicer window (same storage folder) cannot start there either.
        other = FarmApp(self.folder.name, [].append, lambda level, text: None, default_name=lambda: "widget.stl")
        with self.assertRaises(core.FarmError):
            other.starts.begin(pid, "second.gcode")
        self.u1.drop_start_reply = False
        (again,) = self.send([self.p_u1], True)
        self.assertIn("has not reported printing", again["text"])
        self.assertEqual(self.u1.started, [])
        self.u1.state = "printing"                                       # another file printing is not it
        self._fresh_status(self.p_u1)
        self.assertIsNotNone(self.app.starts.pending(pid))
        self.u1.started.append(self.app.starts.pending(pid)["file"])     # it did start after all
        self._fresh_status(self.p_u1)
        self.assertIsNone(self.app.starts.pending(pid))                  # cleared once it reports printing it

    def test_two_windows_never_start_on_one_printer_at_the_same_moment(self):
        pid = self.p_u1["id"]
        self._fresh_status(self.p_u1)
        self.slice()
        self.app.starts.begin(pid, "from-the-other-window.gcode")       # another window is mid-start
        (sent,) = self.send([self.p_u1], True)
        self.assertIn("has not reported printing", sent["text"])
        self.assertEqual(self.u1.started, [])

    def _order(self, quantity):
        self.app.handle({"command": "order_save", "item": "widget", "quantity": quantity})
        return self.app.snapshot()["orders"][-1]

    def _library_widget(self):
        job = self.slice()
        self.app.handle({"command": "library_save", "job_id": job["id"], "item": "widget", "parts": 24})
        return [e for e in self.app.library() if e.get("item") == "widget"][0]

    def test_a_refused_or_unreachable_order_start_gives_its_parts_back(self):
        # Review 2026-11-29: a refused start was counted as printing for good, and the printer then
        # dropped out of order planning with no way back.
        pid = self.p_u1["id"]
        self._fresh_status(self.p_u1)
        entry = self._library_widget()
        order = self._order(30)
        self.u1.state = "printing"                     # the printer says no (HTTP 400 "printer busy")
        self.app.handle({"command": "order_send", "id": order["id"], "remaining": 30, "options": {},
                         "picks": [{"printer_id": pid, "entry_id": entry["id"], "parts": 24}]})
        self.assertTrue(wait_for(lambda: not (self.app.sends.get(pid) or {}).get("active", True)))
        # (refused before the start call: the printer was not idle) -> released, nothing pending
        self.assertEqual(self.app.snapshot()["orders"][-1]["remaining"], 30)
        self.assertIsNone(self.app.starts.pending(pid))
        self.u1.state = "standby"
        self._fresh_status(self.p_u1)
        self.app.handle({"command": "bed_cleared", "id": pid})   # the refused attempt was seen as a print
        self.u1.files.clear()                          # the start finds no file: the printer refuses it
        real_upload = core.Moonraker.upload
        try:
            core.Moonraker.upload = lambda self_, path, name, progress=None, cancelled=None: name
            self.app.handle({"command": "order_send", "id": order["id"], "remaining": 30, "options": {},
                             "picks": [{"printer_id": pid, "entry_id": entry["id"], "parts": 24}]})
            self.assertTrue(wait_for(lambda: not (self.app.sends.get(pid) or {}).get("active", True)))
        finally:
            core.Moonraker.upload = real_upload
        sent = self.app.sends[pid]
        self.assertIn("refused", sent["text"])
        self.assertNotIn("may have started", sent["text"])
        self.assertEqual(self.app.snapshot()["orders"][-1]["remaining"], 30)
        self.assertIsNone(self.app.starts.pending(pid))
        self.assertIn(pid, [p["id"] for p in self.app._free_printers()])

    def test_an_uncertain_order_start_is_settled_by_the_status_reads(self):
        pid = self.p_u1["id"]
        self._fresh_status(self.p_u1)
        entry = self._library_widget()
        order = self._order(30)
        self.u1.drop_start_reply = "unstarted"
        self.app.handle({"command": "order_send", "id": order["id"], "remaining": 30, "options": {},
                         "picks": [{"printer_id": pid, "entry_id": entry["id"], "parts": 24}]})
        self.assertTrue(wait_for(lambda: not (self.app.sends.get(pid) or {}).get("active", True)))
        self.assertIn("may have started", self.app.sends[pid]["text"])
        self.assertEqual(self.app.snapshot()["orders"][-1]["printing"], 24)   # held while unsure
        # It never started: once the pending time is over, an idle printer with the same job gives the parts back.
        data = json.load(open(self.app.starts.path))
        data[pid]["at"] -= core.START_PENDING_S + 5
        core.replace_private(self.app.starts.path, json.dumps(data))
        self._fresh_status(self.p_u1)
        self.assertTrue(wait_for(lambda: self.app.snapshot()["orders"][-1]["remaining"] == 30))
        self.assertIsNone(self.app.starts.entry(pid))
        # Another job ran there (started at the screen): not this start, so nothing is counted for it.
        self.u1.drop_start_reply = "unstarted"
        self.app.handle({"command": "order_send", "id": order["id"], "remaining": 30, "options": {},
                         "picks": [{"printer_id": pid, "entry_id": entry["id"], "parts": 24}]})
        self.assertTrue(wait_for(lambda: not (self.app.sends.get(pid) or {}).get("active", True)))
        self.u1.started.append("something_else.gcode"); self.u1.jobs.append("0000A9")
        self._fresh_status(self.p_u1)
        self.assertNotIn(pid, self.app.snapshot()["order_plates"])
        self.assertIsNotNone(self.app.starts.entry(pid))                 # still unsure until its time is over
        # Its own file ran and ended between two reads (a newer job with its file): the parts count.
        self.u1.started.append(self.app.starts.entry(pid)["file"]); self.u1.jobs.append("0000AA")
        self._fresh_status(self.p_u1)
        self.assertTrue(wait_for(lambda: self.app.snapshot()["order_plates"].get(pid, {}).get("parts") == 24))
        self.assertIsNone(self.app.starts.entry(pid))

    def test_a_status_read_leaves_a_part_skip_plate_to_the_sending_window(self):
        # R2.1 (0.6.13): a read that saw the printer printing confirmed the plate with the planned count
        # before the sending window learnt how many parts the printer kept.
        pid = self.p_u1["id"]
        order = self._order(30)
        self.app.orders.reserve(order["id"], pid, "U1 #1", 24, "ref-k")
        self.app.starts.begin(pid, "clip.gcode", ref="ref-k", job=None, keep=True)
        self.app._settle_start(pid, {"state": "printing", "filename": "clip.gcode"}, time.time() + 1)
        plate = self.app.orders._plates("ref-k")[0]
        self.assertEqual(plate["state"], "reserved")                    # not counted at the planned 24
        self.assertIsNotNone(self.app.starts.entry(pid))
        self.app.orders.confirm("ref-k", parts=18, filename="clip.gcode")   # the window's own count
        self.assertEqual(self.app.orders._plates("ref-k")[0]["parts"], 18)
        # Without a part skip, the read settles it as before.
        self.app.starts.clear(pid)
        self.app.orders.reserve(self._order(10)["id"], self.p_u1b["id"], "U1 #2", 10, "ref-n")
        self.app.starts.begin(self.p_u1b["id"], "plain.gcode", ref="ref-n", job=None)
        self.app._settle_start(self.p_u1b["id"], {"state": "printing", "filename": "plain.gcode"}, time.time() + 1)
        self.assertEqual(self.app.orders._plates("ref-n")[0]["state"], "printing")

    def test_an_order_being_started_cannot_be_deleted(self):
        # R2.4 (0.6.13): the delete went through and the start then confirmed into a missing order.
        order = self._order(30)
        self.app.orders.reserve(order["id"], self.p_u1["id"], "U1 #1", 24, "ref-d")
        notes = []
        self.app._notify = lambda level, text: notes.append((level, text))
        self.app.handle({"command": "order_delete", "id": order["id"]})
        self.assertTrue(self.app.orders.get(order["id"]))
        self.assertTrue(any("being started on U1 #1" in text for level, text in notes), notes)
        self.app.orders.confirm("ref-d", filename="w.gcode")             # started: now it can go
        self.app.handle({"command": "order_delete", "id": order["id"]})
        self.assertIsNone(self.app.orders.get(order["id"]))

    def test_a_refused_pick_does_not_spoil_the_rest_of_the_plan(self):
        self._fresh_status(self.p_u1); self._fresh_status(self.p_u1b)
        entry = self._library_widget()
        order = self._order(48)
        self._fresh_status(self.p_cc2)
        # The first pick is refused by a check (a CC2 cannot take this U1 plate); the second must still go.
        self.app.handle({"command": "order_send", "id": order["id"], "remaining": 48, "options": {},
                         "picks": [{"printer_id": self.p_cc2["id"], "entry_id": entry["id"], "parts": 24},
                                   {"printer_id": self.p_u1b["id"], "entry_id": entry["id"], "parts": 24}]})
        self.assertTrue(wait_for(lambda: (self.app.sends.get(self.p_u1b["id"]) or {}).get("started")),
                        self.app.sends.get(self.p_u1b["id"]))
        self.assertIn("sliced for", self.app.sends[self.p_cc2["id"]]["text"])

    def test_a_print_cancelled_before_it_extruded_is_not_taken_for_an_unseen_one(self):
        pid = self.p_u1["id"]
        self._fresh_status(self.p_u1)
        self.u1.jobs.append("000002"); self.u1.state = "printing"; self.u1.extruded = 0.0   # seen running, nothing extruded
        self._fresh_status(self.p_u1)
        self.u1.state = "standby"                                    # cancelled before extruding
        self.assertFalse(self._fresh_status(self.p_u1)["needs_clearing"])
        self.assertEqual(self.app.bed_jobs.get(pid), "000002")

    def test_a_bed_cleared_outcome_that_cannot_be_saved_is_reported(self):
        # R2.6 (0.6.13): a maintenance write that timed out (the stop reason) was dropped without a word.
        pid = self.p_u1["id"]
        self._fresh_status(self.p_u1)
        with self.app.lock:
            self.app.status[pid] = dict(self.app.status[pid], ended="cancelled", last_job_file="clip.gcode")
        notes = []
        self.app._notify = lambda level, text: notes.append((level, text))
        held = core._FileLock(self.app.maint.path + ".lock")
        self.assertTrue(held.acquire(2))                    # another window holds the maintenance file
        try:
            self.app.handle({"command": "bed_cleared", "id": pid, "reason": "other"})
        finally:
            held.release()
        self.assertTrue(any("could not be saved to the maintenance record" in t for _, t in notes), notes)

    def test_after_bed_cleared_an_idle_u1_reads_just_idle(self):
        # 2026-12-21: U1-1 read "Idle (last print complete)" while CC2-1, equally cleared, read "Idle".
        pid = self.p_u1["id"]
        self.u1.state = "complete"
        self.assertEqual(self._fresh_status(self.p_u1)["state_text"], "Idle (last print complete)")
        self.app.handle({"command": "bed_cleared", "id": pid})
        self.assertEqual(self.app.status[pid]["state_text"], "Idle")
        self.assertEqual(self._fresh_status(self.p_u1)["state_text"], "Idle")        # and on the next reads

    def test_bed_cleared_without_a_job_number_starts_afresh(self):
        pid = self.p_u1["id"]
        self._fresh_status(self.p_u1)
        with self.app.lock:
            self.app.status[pid] = dict(self.app.status[pid], last_job=None)   # history could not be read
        self.u1.jobs.append("000007")
        self.app.handle({"command": "bed_cleared", "id": pid})
        self.assertIsNone(self.app.bed_jobs.get(pid))
        self.assertFalse(self._fresh_status(self.p_u1)["needs_clearing"])
        self.assertEqual(self.app.bed_jobs.get(pid), "000007")

    def test_editing_a_printer_keeps_fields_the_form_does_not_show(self):
        self._fresh_status(self.p_u1)
        self.assertTrue(wait_for(lambda: self.app.store.get(self.p_u1["id"]).get("nozzle") == 0.4))
        form = {k: self.app.store.get(self.p_u1["id"]).get(k, "") for k in ("id", "name", "kind", "address", "model", "api_key")}
        self.app.handle({"command": "save_printer", "printer": dict(form, name="U1 renamed")})
        saved = self.app.store.get(self.p_u1["id"])
        self.assertEqual((saved["name"], saved["nozzle"]), ("U1 renamed", 0.4))

    def test_a_busy_printer_with_another_file_never_gives_an_unsure_start_back(self):
        # Review 2026-11-29: an unsure start released after 10 minutes while the printer printed something.
        pid = self.p_u1["id"]
        self._fresh_status(self.p_u1)
        entry = self._library_widget()
        order = self._order(30)
        self.u1.drop_start_reply = "unstarted"
        self.app.handle({"command": "order_send", "id": order["id"], "remaining": 30, "options": {},
                         "picks": [{"printer_id": pid, "entry_id": entry["id"], "parts": 24}]})
        self.assertTrue(wait_for(lambda: not (self.app.sends.get(pid) or {}).get("active", True)))
        data = json.load(open(self.app.starts.path))
        data[pid]["at"] -= core.START_PENDING_S + 5
        core.replace_private(self.app.starts.path, json.dumps(data))
        self.u1.started.append("renamed_by_printer.gcode"); self.u1.state = "printing"
        self._fresh_status(self.p_u1)
        self.assertEqual(self.app.snapshot()["orders"][-1]["printing"], 24)   # kept while it is busy
        self.assertIsNotNone(self.app.starts.entry(pid))
        # A status read that began before the start was noted settles nothing.
        self.app._settle_start(pid, {"state": "idle", "last_job": "000001"}, data[pid]["at"] - 1)
        self.assertIsNotNone(self.app.starts.entry(pid))
        self.assertEqual(self.app.snapshot()["orders"][-1]["printing"], 24)

    def test_an_order_that_cannot_be_saved_never_leaves_the_card_preparing(self):
        pid = self.p_u1["id"]
        self._fresh_status(self.p_u1)
        entry = self._library_widget()
        order = self._order(30)
        real = core.OrderBook.reserve
        def failing(*args, **kwargs):
            raise PermissionError(13, "Permission denied")
        core.OrderBook.reserve = failing
        try:
            self.app.handle({"command": "order_send", "id": order["id"], "remaining": 30, "options": {},
                             "picks": [{"printer_id": pid, "entry_id": entry["id"], "parts": 24}]})
        finally:
            core.OrderBook.reserve = real
        self.assertFalse(self.app.sends[pid]["active"])
        self.assertIn("could not be saved", self.app.sends[pid]["text"])

    def test_a_centauri_carbon_that_refuses_a_start_is_free_again_at_once(self):
        fake = FakeCC1(); self.addCleanup(fake.close)
        cc1 = self.app.store.upsert(fake.printer())
        self.slice(CC1_GCODE)
        self.app.handle({"command": "bed_cleared", "id": cc1["id"]})
        fake.start_ack = 1                                         # the printer answers "busy"
        (sent,) = self.send([cc1], True)
        self.assertIn("refused", sent["text"])
        self.assertNotIn("may have started", sent["text"])
        self.assertIsNone(self.app.starts.entry(cc1["id"]))

    def test_a_centauri_carbon_2_print_that_ran_unseen_makes_the_bed_need_clearing(self):
        # Read on the real CC2s, 2026-11-29/30: the running job's uuid becomes its history id when it ends,
        # an idle printer reports no uuid, and the newest history entry survives a power cycle.
        pid = self.p_cc2["id"]
        self.cc2.history.append({"task_id": "earlier-job", "task_name": "earlier.gcode", "task_status": 1})
        core._CC2_LAST_JOBS.clear()
        self.assertFalse(self._fresh_status(self.p_cc2)["needs_clearing"])
        self.assertEqual(self.app.bed_jobs.get(pid), "earlier-job")
        self.cc2.history.append({"task_id": "screen-job-1", "task_name": "at_the_screen.gcode", "task_status": 1})
        core._CC2_LAST_JOBS.clear()                                      # (the idle history is read once a minute)
        self.assertTrue(self._fresh_status(self.p_cc2)["needs_clearing"])
        self.app.handle({"command": "bed_cleared", "id": pid})
        self.assertEqual(self.app.bed_jobs.get(pid), "screen-job-1")
        self.slice(CC2_GCODE)
        (sent,) = self.send([self.p_cc2], True)
        self.assertTrue(sent["started"], sent)
        running = self._fresh_status(self.p_cc2)
        self.assertEqual(running["last_job"], self.cc2.job_uuid)      # the live job id while printing
        self.assertEqual(self.app.bed_jobs.get(pid), self.cc2.job_uuid)

    def test_a_note_cleared_in_one_window_leaves_every_window(self):
        # 2026-11-30: beds cleared in one OrcaSlicer window left "finished ..." on the cards of the others.
        pid, other_pid = self.p_u1["id"], self.p_u1b["id"]
        other = FarmApp(self.folder.name, [].append, lambda level, text: None, default_name=lambda: "widget.stl")
        for app in (self.app, other):
            app.notices[pid] = {"level": "info", "text": "U1 #1 finished x", "at": time.time() - 60, "file": "x.gcode", "state": "idle"}
            app._save_notices()
        time.sleep(0.02)
        other.handle({"command": "bed_cleared", "id": pid})              # cleared in the other window
        self.assertTrue(self.app._sync_notices())
        self.assertNotIn(pid, self.app.notices)
        # A save in one window keeps a note the other window has just added.
        other.notices[other_pid] = {"level": "info", "text": "U1 #2 finished y", "at": time.time(), "file": "y.gcode", "state": "idle"}
        other._save_notices()
        self.app._save_notices()
        self.assertIn(other_pid, self.app._load_notices())

    def test_a_note_cleared_elsewhere_is_not_written_back_by_this_window(self):
        pid, other_pid = self.p_u1["id"], self.p_u1b["id"]
        other = FarmApp(self.folder.name, [].append, lambda level, text: None, default_name=lambda: "widget.stl")
        for app in (self.app, other):
            app.notices[pid] = {"level": "info", "text": "U1 #1 finished x", "at": time.time() - 60, "file": "x.gcode", "state": "idle"}
            app._save_notices()
        time.sleep(0.02)
        other.handle({"command": "bed_cleared", "id": pid})
        # This window saves (another printer finished) before its next poll would have synced.
        self.app.notices[other_pid] = {"level": "info", "text": "U1 #2 finished y", "at": time.time(), "file": "y.gcode", "state": "idle"}
        self.app._save_notices()
        self.assertNotIn(pid, self.app._load_notices())
        self.assertNotIn(pid, self.app.notices)

    def test_a_cc2_job_that_just_ended_keeps_its_id_while_the_history_catches_up(self):
        pid = self.p_cc2["id"]
        self.cc2.history.append({"task_id": "earlier-job", "task_name": "earlier.gcode", "task_status": 1})
        self._fresh_status(self.p_cc2)
        self.slice(CC2_GCODE)
        (sent,) = self.send([self.p_cc2], True)
        running = self._fresh_status(self.p_cc2)["last_job"]
        self.cc2.status_code = 1                       # ended; the fake has not written its history line yet
        real = self.cc2.history
        self.cc2.job_uuid_hidden, self.cc2.job_uuid = self.cc2.job_uuid, ""
        self.assertEqual(self._fresh_status(self.p_cc2)["last_job"], running)

    def test_an_idle_panel_keeps_its_sliced_plates_marked_in_use(self):
        self.slice()
        old = time.time() - app_module.SLICE_KEEP_S - 60
        os.utime(self.app.slice_dir, (old, old))
        self.app._slice_touched = -1e9                    # (the touch is throttled to every few minutes)
        self.app.handle({"command": "poll"})              # the panel's timer, no full refresh
        self.assertGreater(os.path.getmtime(self.app.slice_dir), time.time() - 60)

    def test_the_panel_never_receives_access_codes(self):
        shown = [p for p in self.app.snapshot()["printers"] if p["id"] == self.p_cc2["id"]][0]
        self.assertNotIn("access_code", shown)
        self.assertNotIn("abc123", json.dumps(self.app.snapshot()))
        self.assertEqual(shown["code_from"], "typed")
        # The edit form sends an empty code: the saved one is kept. A typed one replaces it.
        form = {k: shown[k] for k in ("id", "name", "kind", "address", "model")}
        self.app.handle({"command": "save_printer", "printer": dict(form, access_code="", name="CC renamed")})
        self.assertEqual(self.app.store.get(self.p_cc2["id"])["access_code"], "abc123")
        self.app.handle({"command": "save_printer", "printer": dict(form, access_code="zz9")})
        self.assertEqual(self.app.store.get(self.p_cc2["id"])["access_code"], "zz9")

    def test_the_u1_nozzle_size_is_learnt_from_the_printer(self):
        self.assertIsNone(self.app.store.get(self.p_u1["id"]).get("nozzle"))
        self._fresh_status(self.p_u1)
        self.assertTrue(wait_for(lambda: self.app.store.get(self.p_u1["id"]).get("nozzle") == 0.4))

    def slice(self, text=U1_GCODE, model_name=""):
        """Slice 'the plate': OrcaSlicer always rewrites the same temp file, whatever the printer."""
        path = write(self.orca_tmp.name, ".1.0.gcode", text)
        self.app.on_slice_started()
        self.app.on_gcode_exported(path, model_name)
        job = self.app.jobs[0]
        self.assertTrue(wait_for(lambda: job["ready"] or job["error"]))
        return job

    def send(self, printers, start):
        self.app.handle({"command": "send", "printer_ids": [p["id"] for p in printers], "start": start})
        self.assertTrue(wait_for(lambda: all(not self.app.sends.get(p["id"], {"active": True})["active"] for p in printers)))
        return [self.app.sends[p["id"]] for p in printers]

    def copies(self):
        folder = self.app.slice_dir            # each window keeps its sliced copies in its own folder
        # jobs.json (and its temporary copy during a save) lists the plates; it is not a sliced copy.
        return sorted(name for name in os.listdir(folder) if not name.startswith("jobs.json")) if os.path.isdir(folder) else []

    def _saved_ids(self):
        try:
            with open(os.path.join(self.app.slice_dir, "jobs.json")) as handle:
                return sorted(row["id"] for row in json.load(handle)["jobs"])
        except (OSError, ValueError):
            return []

    def _statuses(self):
        return [post["id"] for post in self.posts if post.get("command") == "status"]

    def _read(self, printer):
        count = len(self._statuses())
        self.app.handle({"command": "refresh", "id": printer["id"]})
        self.assertTrue(wait_for(lambda: len(self._statuses()) > count))
        return self.app.status[printer["id"]]

    def test_the_card_says_how_the_print_on_the_bed_ended(self):
        self.cc2.status_code, self.cc2.progress = 2, 40
        self._read(self.p_cc2)
        self.cc2.status_code, self.cc2.progress = 1, None       # idle well short of the end: stopped
        status = self._read(self.p_cc2)
        self.assertTrue(status["needs_clearing"])
        self.assertEqual(status["ended"], "stopped")
        self.cc2.status_code, self.cc2.progress = 2, 100
        status = self._read(self.p_cc2)
        self.assertNotIn("ended", status)                        # printing again: nothing ended
        self.cc2.status_code, self.cc2.progress = 1, None
        self.assertEqual(self._read(self.p_cc2)["ended"], "finished")

    def test_bed_cleared_still_asks_why_a_cc2_print_stopped_after_orca_restarts(self):
        # 2026-12-15: five prints cancelled, Orca restarted, Bed cleared: only the U1s (which report a
        # cancelled print themselves) asked why. The CC2 only reports a print that ran to the end.
        pid = self.p_cc2["id"]
        self.slice(CC2_GCODE)
        (sent,) = self.send([self.p_cc2], True)
        self.assertTrue(sent["started"], sent)
        self.cc2.status_code, self.cc2.progress = 2, 40
        self._read(self.p_cc2)
        self.cc2.status_code, self.cc2.progress = 1, None       # stopped at the printer
        self.assertEqual(self._read(self.p_cc2)["ended"], "stopped")
        self.assertEqual(self.app.runs.runs[-1]["result"], "stopped")
        self.app.endings.clear()                                  # what a restart forgets
        core._CC2_LAST_JOBS.clear()
        status = self._read(self.p_cc2)
        self.assertTrue(status["needs_clearing"])
        self.assertEqual(status["ended"], "stopped")             # from Print history
        self.app.handle({"command": "bed_cleared", "id": pid, "reason": "operator"})
        self.assertEqual(self.app.runs.runs[-1]["reason"], "operator")
        # Answered once: a print of another file, or a run already answered, is not asked about.
        self.assertEqual(self.app.runs.ending(pid, self.app.runs.runs[-1]["file"]), "")
        self.app.runs.runs[-1].pop("reason")
        self.assertEqual(self.app.runs.ending(pid, "other.gcode"), "")

    def test_notice_when_a_print_finishes_pauses_or_fails(self):
        self.assertNotIn("notice", self._read(self.p_u1))       # first look: nothing to report
        self.u1.state = "printing"
        self.assertNotIn("notice", self._read(self.p_u1))       # starting is not news
        self.u1.state = "paused"
        self.assertEqual(self._read(self.p_u1)["notice"]["level"], "pause")      # orange: the printer waits for you
        self.assertEqual(self.notes[-1], ("pause", "U1 #1 paused \u00b7 busy \u00b7 0%\nThe printer gave no reason. Check the printer, then resume on it."))
        self.assertEqual(len(self.notes), 1)
        self._read(self.p_u1)
        self.assertEqual(len(self.notes), 1)                    # told once, but the card keeps the note
        self.assertIn("notice", self.app.status[self.p_u1["id"]])
        self.u1.state = "printing"                              # resumed: the pause note goes away
        self.assertNotIn("notice", self._read(self.p_u1))
        self.assertEqual(self.notes[-1], ("info", "U1 #1 resumed busy"))   # and Orca hears it is over
        self.u1.state = "complete"
        status = self._read(self.p_u1)
        self.assertEqual(self.notes[-1], ("info", "U1 #1 finished busy"))
        self.assertEqual(status["notice"]["text"], "U1 #1 finished busy")
        self.assertEqual(status["notice"]["file"], "busy.gcode")                  # the full name, for hover
        self.assertIn("notice", self._read(self.p_u1))          # stays on the card while idle
        self.u1.state = "printing"                              # next print: the old note is cleared
        self.assertNotIn("notice", self._read(self.p_u1))
        self.u1.state = "error"
        self._read(self.p_u1)
        self.assertEqual(self.notes[-1][0], "error")
        self.assertIn("stopped with an error", self.notes[-1][1])
        self.assertEqual(len(self.notes), 4)

    def test_a_pause_says_why_when_the_printer_tells(self):
        self.u1.state = "printing"
        self._read(self.p_u1)
        self.u1.state = "paused"     # as U1-2 reported its runout on 2026-12-02 (toolheads counted from 0)
        self.u1.exception = {"id": 523, "index": 2, "code": 38, "message": "detect filament tangled!", "level": 2}
        status = self._read(self.p_u1)
        self.assertEqual(status["reason"], "filament tangled on toolhead 3")
        self.assertEqual(self.notes[-1], ("pause", "U1 #1 paused \u00b7 busy \u00b7 0%\n"
                                                   "Filament tangled on toolhead 3. Free the filament, then resume on the printer."))
        self.assertEqual(status["notice"]["reason"], "filament tangled on toolhead 3")
        self.u1.state, self.u1.exception = "printing", {}       # the printer empties it on resume
        status = self._read(self.p_u1)
        self.assertEqual(status["reason"], "")
        self.assertNotIn("notice", status)
        self.assertEqual(self.notes[-1], ("info", "U1 #1 resumed busy"))
        self.u1.state = "paused"                                # paused by hand: no reason, none made up
        self._read(self.p_u1)
        self.assertIn("The printer gave no reason.", self.notes[-1][1])

    def test_history_keeps_what_happened_once_for_every_window(self):
        other = FarmApp(self.folder.name, [].append, lambda level, text: None)     # a second OrcaSlicer window
        self.u1.state = "printing"
        self._read(self.p_u1)
        other._watched[self.p_u1["id"]] = dict(self.app._watched[self.p_u1["id"]])
        self.u1.state, self.u1.exception = "paused", {"id": 523, "index": 1, "code": 0, "message": "runout", "level": 2}
        self._read(self.p_u1)
        other._status_worker(other.store.get(self.p_u1["id"]))                     # it sees the same pause
        self.u1.state, self.u1.exception = "printing", {}
        self._read(self.p_u1)
        self.u1.state = "complete"
        self._read(self.p_u1)
        self.app.handle({"command": "bed_cleared", "id": self.p_u1["id"]})
        kinds = [(e["printer"], e["kind"]) for e in self.app.events.entries()]
        self.assertEqual(kinds, [("U1 #1", "paused"), ("U1 #1", "resumed"), ("U1 #1", "finished"), ("U1 #1", "cleared")])
        paused = self.app.events.entries()[0]
        self.assertEqual((paused["reason"], paused["level"], paused["file"]), ("toolhead 2 ran out of filament", "pause", "busy.gcode"))
        self.app.handle({"command": "history"})
        shown = [post for post in self.posts if post.get("command") == "history"][-1]
        self.assertEqual([e["kind"] for e in shown["events"]], ["cleared", "finished", "resumed", "paused"])   # newest first
        self.assertEqual(shown["printers"], ["U1 #1"])

    def test_a_pause_is_kept_on_the_print_it_happened_in(self):
        self.slice(U1_GCODE)
        (sent,) = self.send([self.p_u1], True)
        self.assertTrue(sent["ok"], sent)
        name = self.app.runs.runs[-1]["file"]
        self.assertIn(("info", "U1 #1 started printing widget"), [(l, t.replace("Farm Send: ", "")) for l, t in self.notes])
        self.u1.state = "printing"
        self._read(self.p_u1)
        self.u1.state, self.u1.exception = "paused", {"id": 532, "index": 0, "code": 1, "message": "dirty", "level": 2}
        self._read(self.p_u1)
        self._read(self.p_u1)                                                   # still paused: one pause
        self.assertFalse(self.app.runs.paused(self.p_u1["id"], "camera saw a dirty bed", name))   # another window saw it too
        self.u1.state, self.u1.exception = "printing", {}
        self._read(self.p_u1)
        run = self.app.runs.runs[-1]
        self.assertEqual(run["file"], name)
        self.assertEqual([p["reason"] for p in run["pauses"]], ["camera saw a dirty bed"])
        self.assertIsNotNone(run["pauses"][0]["resumed_at"])
        self.app.handle({"command": "runs"})
        shown = [post for post in self.posts if post.get("command") == "runs"][-1]
        self.assertEqual(shown["runs"][0]["pauses"], ["camera saw a dirty bed"])
        self.assertEqual(shown["printers"][0]["pauses"], 1)
        self.assertIn("started", [e["kind"] for e in self.app.events.entries()])

    def test_an_alert_names_its_printer_so_orca_can_link_to_it(self):
        told = []
        app = FarmApp(self.folder.name, self.posts.append, lambda level, text: None,
                      notify_printer=lambda level, text, printer_id: told.append((level, printer_id)))
        app._watched[self.p_u1["id"]] = {"state": "printing", "filename": "a.gcode", "progress": 10, "errors": []}
        self.u1.state = "paused"
        app._status_worker(app.store.get(self.p_u1["id"]))
        self.assertEqual(told, [("pause", self.p_u1["id"])])
        app.focus(self.p_u1["id"])                                       # the link was clicked: the panel is opening
        app.handle({"command": "init"})                                  # and says it has loaded
        self.assertEqual([p["id"] for p in self.posts if p.get("command") == "focus"], [self.p_u1["id"], self.p_u1["id"]])
        app.handle({"command": "init"})                                  # told once
        self.assertEqual(len([p for p in self.posts if p.get("command") == "focus"]), 2)

    def test_a_cc2_pause_names_its_code(self):
        self.cc2.status_code = 2
        self._read(self.p_cc2)
        self.cc2.paused, self.cc2.exceptions = True, [707]
        status = self._read(self.p_cc2)
        self.assertEqual(status["state"], "paused")
        self.assertEqual(status["reason"], "toolhead front cover detached (code 707)")
        self.assertIn("CC1 paused \u00b7 busy \u00b7 40%\nToolhead front cover detached (code 707). Close the toolhead cover", self.notes[-1][1])
        self.cc2.paused, self.cc2.exceptions = False, []
        self._read(self.p_cc2)
        self.assertIn("resumed", self.notes[-1][1])
        self.cc2.status_code, self.cc2.exceptions = 1, [1211, 99999]   # an idle warning, one code unknown
        self.assertEqual(self._read(self.p_cc2)["state_text"], "Idle (warning: filament ran out (CANVAS) (code 1211); code 99999)")

    def test_pause_reasons_from_the_firmware_tables(self):
        reason = core.moonraker_reason
        self.assertEqual(reason({"id": 523, "index": 1, "code": 0, "message": "e1_filament runout", "level": 2}),
                         "toolhead 2 ran out of filament")
        self.assertEqual(reason({"id": 532, "index": 0, "code": 2, "message": "detected noodle", "level": 2}), "camera saw spaghetti")
        self.assertEqual(reason({"id": 525, "index": 0, "code": 3, "message": "preload fail: x\nmore", "level": 2}),
                         "preload fail: x (error 525-0-3)")
        self.assertEqual(reason({}), "")
        self.assertEqual(reason(None), "")
        self.assertEqual(reason({"id": 523, "index": 0, "code": 0, "message": "", "level": 2}), "")
        self.assertEqual(core.cc2_reason([109, 109]), "filament ran out (code 109)")
        self.assertEqual(core.cc2_reason([]), "")
        idle_u1 = core.normalize_moonraker_status({"print_stats": {"state": "standby", "exception": {"id": 523, "index": 0, "code": 0, "message": "m"}}})
        self.assertEqual(idle_u1["reason"], "")                 # only a paused or stopped printer has a reason

    def test_notice_survives_a_network_blip_and_reports_cancel(self):
        self.u1.state = "printing"
        self._read(self.p_u1)
        address = self.p_u1["address"]
        self.app.store.upsert(dict(self.p_u1, address="127.0.0.1:9"))   # unreachable for one read
        self.assertEqual(self._read(self.p_u1)["state"], "offline")
        self.assertEqual(self.notes, [])                                # offline alone is not news
        self.app.store.upsert(dict(self.p_u1, address=address))
        self.u1.state = "cancelled"
        self._read(self.p_u1)
        self.assertEqual(self.notes, [("info", "U1 #1: busy was cancelled")])

    def test_cc2_finish_is_only_claimed_at_100_percent(self):
        self.cc2.status_code = 2
        self._read(self.p_cc2)
        self.cc2.status_code, self.cc2.progress = 1, 100     # idle, and the printer still shows 100%
        self._read(self.p_cc2)
        self.assertIn("CC1 finished", self.notes[-1][1])
        self.cc2.status_code, self.cc2.progress = 2, None
        self._read(self.p_cc2)
        self.cc2.status_code = 1                             # idle at 0%: stopped early, not finished
        self._read(self.p_cc2)
        self.assertIn("CC1 stopped printing", self.notes[-1][1])
        self.assertIn("at 40%", self.notes[-1][1])

    def test_bed_flags_survive_writes_at_the_same_time(self):
        # 2026-12-14: a status read and a send (or two OrcaSlicer windows) each wrote back an older copy, and a
        # "clear the bed first" flag vanished; LibraryTests' part-count test failed once from it.
        path = os.path.join(self.folder.name, "race_beds.json")
        logs = [core.BedLog(path), core.BedLog(path)]
        def run(log, prefix):
            for i in range(60):
                log.set("%s%d" % (prefix, i), True)
        threads = [threading.Thread(target=run, args=(log, prefix)) for log, prefix in ((logs[0], "a"), (logs[0], "b"), (logs[1], "c"))]
        [t.start() for t in threads]; [t.join() for t in threads]
        fresh = core.BedLog(path)
        self.assertEqual([k for p in "abc" for k in ["%s%d" % (p, i) for i in range(60)] if fresh.get(k) is not True], [])

    def test_a_damaged_or_unreadable_beds_file_never_makes_a_bed_look_clear(self):
        # R2.2 (0.6.13): a damaged file loaded as empty, and the next save wrote the empty copy over it.
        path = os.path.join(self.folder.name, "hurt_beds.json")
        with open(path, "w") as handle:
            handle.write('{"p1": true, "p2": fal')                      # cut short
        beds = core.BedLog(path, fail_closed=True)
        self.assertIs(beds.get("p1"), True)
        self.assertIs(beds.get("p2"), True)                          # unknown after the damage: clear it first
        beds.set("p2", False)                                        # Bed cleared
        fresh = core.BedLog(path, fail_closed=True)
        self.assertEqual((fresh.get("p1"), fresh.get("p2")), (True, False))
        self.assertTrue([n for n in os.listdir(self.folder.name) if n.startswith("hurt_beds.json.damaged-")])
        # Other one-value-per-printer files (cleanup times, job ids) keep their old meaning: damaged = none.
        other = os.path.join(self.folder.name, "hurt_jobs.json")
        with open(other, "w") as handle:
            handle.write("{nope")
        self.assertIsNone(core.BedLog(other).get("p1"))
        # Cannot be read at all (no read permission): every bed needs clearing, and nothing is written over it.
        blocked = os.path.join(self.folder.name, "blocked_beds.json")
        with open(blocked, "w") as handle:
            handle.write('{"p1": true, "p9": true}')
        os.chmod(blocked, 0)
        self.addCleanup(os.chmod, blocked, 0o600)
        stuck = core.BedLog(blocked, fail_closed=True)
        self.assertIs(stuck.get("p1"), True)
        stuck.set("p1", False)
        os.chmod(blocked, 0o600)
        with open(blocked) as handle:
            self.assertEqual(json.load(handle), {"p1": True, "p9": True})

    def test_an_unreadable_start_record_refuses_a_start_instead_of_writing_over_it(self):
        # R2.3 (0.6.13): an unreadable file read as empty and begin() saved over other windows' pending starts.
        path = os.path.join(self.folder.name, "blocked_starts.json")
        with open(path, "w") as handle:
            json.dump({"other": {"at": time.time(), "file": "a.gcode", "uncertain": False}}, handle)
        os.chmod(path, 0)
        self.addCleanup(os.chmod, path, 0o600)
        starts = core.StartLog(path)
        with self.assertRaises(core.FarmError) as caught:
            starts.begin("p1", "b.gcode")
        self.assertIn("cannot be read", str(caught.exception))
        starts.uncertain("other", "a.gcode")                          # a change is dropped, not written over it
        os.chmod(path, 0o600)
        with open(path) as handle:
            self.assertEqual(list(json.load(handle)), ["other"])
        # Damaged: moved aside, this start refused once, the next one goes.
        with open(path, "w") as handle:
            handle.write('{"other": {"at": 1')
        with self.assertRaises(core.FarmError) as caught:
            starts.begin("p1", "b.gcode")
        self.assertIn("set aside", str(caught.exception))
        starts.begin("p1", "b.gcode")
        self.assertEqual(starts.entry("p1")["file"], "b.gcode")

    def test_print_history_keeps_what_two_windows_wrote_at_the_same_time(self):
        path = os.path.join(self.folder.name, "race_runs.json")
        logs = [core.RunLog(path), core.RunLog(path)]
        def run(log, prefix):
            for i in range(40):
                log.start({"id": "%s%d" % (prefix, i), "name": "P"}, "f.gcode")
        threads = [threading.Thread(target=run, args=(log, prefix)) for log, prefix in ((logs[0], "a"), (logs[1], "b"))]
        [t.start() for t in threads]; [t.join() for t in threads]
        self.assertEqual(len(core.RunLog(path).runs), 80)

    def test_status_alert_rules(self):
        idle, printing = {"state": "idle"}, {"state": "printing", "filename": "a.gcode", "progress": 50, "errors": []}
        alert = core.status_alert
        self.assertIsNone(alert(None, printing, "P"))
        self.assertIsNone(alert(idle, printing, "P"))
        self.assertIsNone(alert(printing, {"state": "offline"}, "P"))
        self.assertIsNone(alert(printing, {"state": "busy"}, "P"))
        self.assertIsNone(alert({"state": "error"}, {"state": "error", "state_text": "Error"}, "P"))
        problem = alert(printing, dict(printing, errors=[205]), "P")
        self.assertEqual((problem["level"], problem["text"]),
                         ("error", "P reports a problem \u00b7 a \u00b7 50%\nChamber temperature sensor disconnected (code 205). Check the printer."))
        self.assertEqual((alert(dict(printing, state="paused"), printing, "P")["text"]), "P resumed a")
        # CC2-1 on 2026-12-14: the last read before the end said 99%, and the card showed "Finished · 99%".
        done = alert(dict(printing, progress=99.0), {"state": "idle", "last_result": ""}, "P")
        self.assertEqual((done["kind"], done["progress"], done["text"]), ("finished", None, "P finished a"))
        early = alert(dict(printing, progress=42.0), {"state": "idle", "last_result": ""}, "P")
        self.assertEqual((early["kind"], early["progress"]), ("stopped", 42.0))
        self.assertIsNone(alert(dict(printing, errors=[205]), dict(printing, errors=[205]), "P"))

    def test_a_pause_alert_names_the_part_shortly_the_material_and_what_to_do(self):
        long_name = "nicolle_clip_W142.88_H39.69_nub12.8x6.4_v3_qty22_PETG_2h10m_20261214-084700.gcode"
        printing = {"state": "printing", "filename": long_name, "progress": 61.6, "errors": [],
                    "tools": [{"slot": 1, "type": "PLA"}, {"slot": 2, "type": "PETG", "loaded": False}]}
        paused = dict(printing, state="paused", reason="toolhead 2 ran out of filament")
        a = core.status_alert(printing, paused, "U1-2")
        self.assertEqual(a["text"], "U1-2 paused \u00b7 nicolle_clip \u00b7 62%\n"
                                    "Toolhead 2 (PETG) ran out of filament. Load filament, then resume on the printer.")
        self.assertEqual((a["kind"], a["level"], a["part"]), ("paused", "pause", "nicolle_clip_W142.88_H39.69_nub12.8x6.4_v3_qty22"))
        self.assertEqual(a["file"], long_name)                                     # the full names stay for the card and history
        self.assertEqual(a["short"], "nicolle_clip")                               # what the card's band shows
        camera = core.status_alert(printing, dict(printing, state="paused", reason="camera saw a dirty bed"), "U1-2")
        self.assertIn("Camera saw a dirty bed. Check the bed, then resume", camera["text"])
        stopped = core.status_alert(printing, {"state": "error", "state_text": "Error: MCU shutdown"}, "U1-2")
        self.assertEqual(stopped["level"], "error")
        self.assertEqual(core.short_part("Pool_Drain_2in_8in_rect_chamfered_v26"), "Pool_Drain")
        self.assertEqual(core.short_part("Bracket"), "Bracket")
        self.assertEqual(core.short_part("A" * 40), "A" * 27 + "\u2026")
        self.assertEqual(core.short_part("ab_12mm"), "ab_12mm")                    # too little left before the size: not cut

    def test_debug_log_keeps_farm_sends_own_reasons_and_hides_printer_wording(self):
        # Every phrase Farm Send itself writes passes unchanged, in any case and with a final period.
        own = (list(core.CC2_EXCEPTIONS.values()) + list(core.CC2_STATUS_TEXT.values()) + list(core.CC1_PRINT_TEXT.values())
               + list(core.U1_CAMERA_REASONS.values()))
        own = ["%s (code 1)" % t if t in core.CC2_EXCEPTIONS.values() else t for t in own]
        own += ["toolhead 2 ran out of filament", "Toolhead 2 (PETG) ran out of filament.", "filament tangled on toolhead 4 (PLA-CF)",
                "Idle (warning: filament ran out (CANVAS) (code 1211); code 9999)", "Idle (last print complete)",
                "Idle (error 3, 4)", "the print failed", "my mistake", "other reason", "Paused", ""]
        for text in own + [t.capitalize() + "." for t in own if t]:
            self.assertEqual(core.debug_printer_text(text), text)
        # The printer's own wording keeps only its length (and the U1's error numbers, digits only).
        self.assertEqual(core.debug_printer_text("Nozzle clog in /home/sarah/x (error 523-1-99)."),
                         "printer text (46 chars) (error 523-1-99)")
        self.assertEqual(core.debug_printer_text("Error: Move out of range: 410.0 3.0 0.2"), "Error: printer text (32 chars)")
        self.assertEqual(core.debug_printer_text("Klipper: shutdown"), "Klipper: printer text (8 chars)")
        self.assertEqual(core.debug_printer_text("Toolhead 2 (Sarah PLA) ran out of filament"), "printer text (42 chars)")
        self.assertEqual(core.debug_printer_text("Calibrating_sarah"), "printer text (17 chars)")   # a state word Farm Send doesn't know
        self.assertEqual(core.debug_printer_text("filament ran out (code 109) sarah"), "printer text (33 chars)")
        # Numbers in a reason come from the printer as numbers only, never as its text.
        self.assertEqual(core.moonraker_reason({"id": "x y", "index": 0, "code": True, "message": "m"}), "m (error ?-0-?)")
        self.assertEqual(core.cc2_reason(["sarah"]), "code ?")

    def test_debug_log_records_a_real_send_without_the_customers_name(self):
        self.app.handle({"command": "set_debug", "on": True})
        self.assertTrue(self.app.snapshot()["debug"]["on"])
        self.slice(U1_GCODE, "Sarah Jones keychain.stl")
        self.slice(CC2_GCODE, "Sarah Jones keychain.stl")
        self.send([self.p_u1, self.p_cc2], True)
        self._read(self.p_u1)
        lines = self.app.debug_log.tail(2000)
        text = "\n".join(lines)
        for event in (" log-on ", " http ", " mqtt ", " send ", " state "):
            self.assertIn(event, text)
        for word in ("Sarah", "Jones", "keychain", "SARAH", "abc123", "127.0.0.1", "U1 #1", "CC1"):
            self.assertNotIn(word, text, word)
        self.assertIn("P1", text)
        # Every Event log entry is in the debug log too, names hidden: started on both printers.
        started = [l for l in lines if " event " in l and " started" in l]
        self.assertEqual(len(started), 2, started)
        self.assertTrue(all(re.search(r' event P\d started file="<file-[0-9a-f]{6}\.gcode>"', l) for l in started), started)
        self.u1.state = "paused"
        self._read(self.p_u1)
        paused = [l for l in self.app.debug_log.tail(2000) if " event " in l and " paused" in l]
        self.assertEqual(len(paused), 1, paused)
        self.assertIn("level=pause", paused[0])
        self.assertEqual(len([e for e in self.app.events.entries() if e["kind"] in ("started", "paused")]),
                         len(started) + len(paused))                            # one debug line per Event log entry
        for word in ("Sarah", "Jones", "keychain", "U1 #1", "CC1"):
            self.assertNotIn(word, "\n".join(self.app.debug_log.tail(2000)), word)
        # A reason the printer worded itself (an exception Farm Send doesn't know) keeps only its length and numbers.
        self.u1.state = "printing"
        self._read(self.p_u1)
        self.u1.state, self.u1.exception = "paused", {"id": 599, "index": 0, "code": 7, "message": "macro SARAH_PURGE failed", "level": 2}
        self._read(self.p_u1)
        log = "\n".join(self.app.debug_log.tail(2000))
        self.assertNotIn("SARAH_PURGE", log)
        self.assertIn('reason="printer text (40 chars) (error 599-0-7)"', log)
        self.assertIn("SARAH_PURGE", [e for e in self.app.events.entries() if e["kind"] == "paused"][-1]["reason"])   # the Event log keeps it
        self.app.handle({"command": "debug_log", "action": "show"})
        shown = [post for post in self.posts if post.get("command") == "debug_log"][-1]["text"]
        self.assertNotIn("Sarah", shown)
        self.app.handle({"command": "set_debug", "on": False})
        before = len(self.app.debug_log.tail(5000))
        self._read(self.p_u1)
        self.assertEqual(len(self.app.debug_log.tail(5000)), before)          # off: nothing more is written
        self.app.handle({"command": "debug_log", "action": "clear"})
        self.assertEqual(self.app.debug_log.size(), 0)

    def test_an_experimental_centauri_carbon_beside_the_others(self):
        fake = FakeCC1(); self.addCleanup(fake.close)
        cc1 = self.app.store.upsert(fake.printer())
        self.slice(CC1_GCODE)
        self.app.handle({"command": "bed_cleared", "id": cc1["id"]})
        (sent,) = self.send([cc1], True)
        self.assertTrue(sent["ok"], sent)
        self.assertEqual(sent["text"], "Started widget")
        self.assertEqual(fake.started[0]["PrintPlatformType"], 1)                 # Cool Plate, read from the G-code
        self.assertEqual(self._read(cc1)["state"], "printing")
        fake.codes, fake.job_status = [0], 9                                       # finished
        status = self._read(cc1)
        self.assertEqual(status["state"], "idle")
        self.assertTrue(status["needs_clearing"])
        (again,) = self.send([cc1], True)                                          # Bed cleared is still required
        self.assertFalse(again["ok"])
        self.assertIn("clear the bed", again["text"])
        self.app.check_storage(force=True, only=cc1["id"])
        time.sleep(0.3)
        self.assertNotIn(cc1["id"], self.app.storage)                              # file lists are never asked of it
        self.assertEqual(fake.bad_commands, [])
        u1 = self.app.snapshot()["types"]
        self.assertTrue(any("Centauri Carbon" in (t.get("label") or "") for t in u1))

    def test_a_blocked_printer_is_not_asked_again_until_refresh(self):
        calls = []
        real = app_module.make_client
        def blocked(printer, timeout=6):
            calls.append(printer["id"])
            raise PermissionError("network not approved")
        app_module.make_client = blocked
        self.addCleanup(setattr, app_module, "make_client", real)
        self.app.check_storage = lambda *args, **kwargs: None              # count status checks only
        self.app.poll(force=True, only=self.p_u1["id"])
        self.assertTrue(wait_for(lambda: (self.app.status.get(self.p_u1["id"]) or {}).get("state_text") == "Blocked"))
        before = calls.count(self.p_u1["id"])
        self.app._status_at.clear()
        self.app.poll()                                                    # the timed poll skips it
        time.sleep(0.3)
        self.assertEqual(calls.count(self.p_u1["id"]), before)
        self.app.poll(force=True, only=self.p_u1["id"])                    # Refresh asks again
        self.assertTrue(wait_for(lambda: calls.count(self.p_u1["id"]) == before + 1))

    def test_a_printer_removed_elsewhere_stops_being_polled(self):
        other = FarmApp(self.folder.name, lambda message: None)           # another window removes it
        other.store.remove(self.p_u1b["id"])
        seen = []
        real = app_module.make_client
        app_module.make_client = lambda printer, timeout=6: seen.append(printer["id"]) or real(printer, timeout)
        self.addCleanup(setattr, app_module, "make_client", real)
        self.app.poll(force=True)
        time.sleep(0.5)
        self.assertNotIn(self.p_u1b["id"], seen)

    def test_a_card_note_survives_a_plugin_reload_until_bed_cleared(self):
        self.u1.state = "printing"
        self._read(self.p_u1)
        self.u1.state = "complete"
        note = self._read(self.p_u1)["notice"]
        self.assertIn("finished", note["text"])
        reloaded = FarmApp(self.folder.name, lambda message: None)            # the plugin was reloaded
        self.assertEqual(reloaded.notices[self.p_u1["id"]]["text"], note["text"])
        self.assertEqual(reloaded.notices[self.p_u1["id"]]["file"], note["file"])
        reloaded.handle({"command": "bed_cleared", "id": self.p_u1["id"]})
        self.assertNotIn(self.p_u1["id"], FarmApp(self.folder.name, lambda message: None).notices)

    def test_a_damaged_notes_file_is_ignored(self):
        for broken in ("not json", "[]", '{"x": 5}', '{"x": {"text": 5, "state": "idle"}}', '{"x": {"text": "t"}}'):
            with open(os.path.join(self.folder.name, "farm_send_notices.json"), "w") as handle:
                handle.write(broken)
            self.assertEqual(FarmApp(self.folder.name, lambda message: None).notices, {}, broken)

    def test_print_history_shows_clean_names_and_the_plate_view_has_time_and_grams(self):
        job = self.slice()
        view = self.app.snapshot()["jobs"][0]
        self.assertEqual((view["time_s"], view["filament_g"]), (3723, 3.5))          # 1h 2m 3s, 3.50 g
        self.app.runs.start(self.p_u1, "Pool_Drain_v26.stl_2_PETG_3h25m_20261125-195531.gcode", item="Pool_Drain_v26.stl_2")
        self.app.runs.start(self.p_u1, "Clip_x4_1h00m_20261125-195531.gcode", item="")
        self.app.handle({"command": "runs"})
        rows = [post for post in self.posts if post.get("command") == "runs"][-1]["runs"]
        self.assertEqual([row["item"] for row in rows[:2]], ["Clip", "Pool_Drain_v26"])
        self.assertTrue(job["ready"])

    def test_send_messages_name_the_part_and_keep_the_file_name_for_hover(self):
        self.slice()
        (sent,) = self.send([self.p_u1], False)
        self.assertEqual(sent["text"], "Uploaded widget")
        self.assertTrue(sent["file"].startswith("widget_") and sent["file"].endswith(".gcode"), sent["file"])
        self.app.handle({"command": "bed_cleared", "id": self.p_u1["id"]})
        (sent,) = self.send([self.p_u1], True)
        self.assertTrue(sent["text"].startswith("Started widget. "), sent["text"])   # the fake is not a Snapmaker
        self.assertTrue(sent["file"].endswith(".gcode"))
        self.assertIn(("info", "Farm Send: U1 #1 started printing widget"), self.notes)

    def test_bed_must_be_cleared_before_the_next_print(self):
        self.slice()
        (sent,) = self.send([self.p_u1], True)                 # first print: the bed is not flagged
        self.assertTrue(sent["ok"], sent)
        self.assertFalse(self._read(self.p_u1)["needs_clearing"])   # printing: nothing to clear yet
        self.u1.state = "complete"
        self.assertTrue(self._read(self.p_u1)["needs_clearing"])
        started = list(self.u1.started)
        (sent,) = self.send([self.p_u1], True)                 # a second print would land on the first
        self.assertFalse(sent["ok"])
        self.assertIn("clear the bed", sent["text"])
        self.assertEqual(self.u1.started, started)
        (sent,) = self.send([self.p_u1], False)                # uploading without printing is harmless
        self.assertTrue(sent["ok"], sent)
        self.app.handle({"command": "bed_cleared", "id": self.p_u1["id"]})
        self.assertFalse(self.app.status[self.p_u1["id"]]["needs_clearing"])
        self.assertFalse(self._read(self.p_u1)["needs_clearing"])   # still "complete": not flagged again
        (sent,) = self.send([self.p_u1], True)
        self.assertTrue(sent["ok"], sent)
        self.assertEqual(len(self.u1.started), len(started) + 1)

    def test_bed_flag_survives_a_restart_and_is_shared_between_windows(self):
        self.u1.state = "printing"
        self._read(self.p_u1)
        self.u1.state = "complete"
        other = FarmApp(self.folder.name, lambda message: None)          # a second window, or after a restart
        self.assertTrue(other.beds.get(self.p_u1["id"]))
        self.app.handle({"command": "bed_cleared", "id": self.p_u1["id"]})
        self.assertFalse(other.beds.get(self.p_u1["id"]))                # cleared here, seen there
        if os.name == "posix":
            mode = os.stat(os.path.join(self.folder.name, "farm_send_beds.json")).st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_bed_rule(self):
        rule = core.bed_needs_clearing
        self.assertTrue(rule(None, {"state": "printing"}))
        self.assertTrue(rule(False, {"state": "paused"}))
        self.assertIsNone(rule(True, {"state": "idle", "last_result": ""}))        # stays until the user clears it
        self.assertIsNone(rule(False, {"state": "idle", "last_result": "complete"}))  # cleared: old result is not news
        self.assertTrue(rule(None, {"state": "idle", "last_result": "complete"}))  # first seen with a finished print
        self.assertFalse(rule(None, {"state": "idle", "last_result": ""}))
        self.assertIsNone(rule(True, {"state": "offline"}))

    def test_types_list_one_row_per_printer_type(self):
        types = {row["label"]: row for row in self.app.snapshot()["types"]}
        self.assertEqual(sorted(types), ["Centauri Carbon 2", "Snapmaker U1"])
        self.assertEqual(types["Snapmaker U1"]["printers"], ["U1 #1", "U1 #2"])
        self.assertIsNone(types["Snapmaker U1"]["combo"])
        job = self.slice()
        snapshot = self.app.snapshot()
        (view,) = snapshot["jobs"]
        u1 = [row for row in snapshot["types"] if row["label"] == "Snapmaker U1"][0]
        self.assertEqual(view["key"], u1["key"])              # the panel matches plate to type by this
        self.assertEqual(job["key"], u1["key"])

    def _stock(self, fake, ages_days):
        """Put files of the given ages on a fake printer; returns their names, oldest last."""
        names = []
        for index, days in enumerate(ages_days):
            name = "old_%02d_%dd.gcode" % (index, days)
            fake.files[name] = b"x" * 1000
            fake.file_times[name] = time.time() - days * 86400
            names.append(name)
        return names

    def _cleanup(self, printers):
        self.app.handle({"command": "cleanup", "printer_ids": [p["id"] for p in printers]})
        self.assertTrue(wait_for(lambda: all(not self.app.sends.get(p["id"], {"active": True})["active"] for p in printers)))
        return [self.app.sends[p["id"]] for p in printers]

    def test_cleanup_removes_only_old_files_on_both_printer_types(self):
        for fake in (self.u1, self.cc2):
            self._stock(fake, [1, 10, 40, 90])
        self._read(self.p_u1), self._read(self.p_cc2)
        self.app.handle({"command": "save_cleanup", "rule": {"mode": "age", "days": 30}})
        self.assertTrue(wait_for(lambda: self.app.storage.get(self.p_cc2["id"], {}).get("removable") == 2
                                 and self.app.storage.get(self.p_u1["id"], {}).get("removable") == 2))
        self.assertEqual(self.app.storage[self.p_cc2["id"]]["count"], 4)
        # The clean-up dialog lists by name what the rule removes, oldest first.
        listed = self.app.storage[self.p_cc2["id"]]["old"]
        self.assertEqual([item["name"] for item in listed], ["old_03_90d.gcode", "old_02_40d.gcode"])
        self.assertTrue(listed[0]["modified"] < listed[1]["modified"])
        results = self._cleanup([self.p_u1, self.p_cc2])
        for result in results:
            self.assertTrue(result["ok"], result)
            self.assertIn("Removed 2 old files", result["text"])
        for fake in (self.u1, self.cc2):
            self.assertEqual(sorted(fake.files), ["old_00_1d.gcode", "old_01_10d.gcode"])
        self.assertEqual(self.app.storage[self.p_cc2["id"]]["removable"], 0)
        self.assertEqual(self.app.storage[self.p_cc2["id"]]["old"], [])
        (again,) = self._cleanup([self.p_u1])
        self.assertIn("Nothing to remove", again["text"])

    def test_cleanup_keeps_the_file_being_printed_and_skips_a_busy_cc2(self):
        names = self._stock(self.u1, [50, 60, 70])
        self.u1.files["busy.gcode"] = b"x"
        self.u1.file_times["busy.gcode"] = time.time() - 80 * 86400   # old, but it is printing
        self.u1.state = "printing"
        self._stock(self.cc2, [50, 60])
        self.cc2.status_code = 2
        self._read(self.p_u1), self._read(self.p_cc2)
        u1, cc2 = self._cleanup([self.p_u1, self.p_cc2])
        self.assertTrue(u1["ok"], u1)
        self.assertEqual(sorted(self.u1.files), ["busy.gcode"])
        self.assertFalse(cc2["ok"])
        self.assertIn("busy", cc2["text"])
        self.assertEqual(len(self.cc2.files), 2)
        self.assertEqual(self.cc2.delete_calls, 0)
        self.assertEqual(len(names), 3)

    def test_cleanup_by_count_pages_through_a_full_cc2_and_reports_stuck_files(self):
        names = self._stock(self.cc2, list(range(1, 251)))        # 250 files: three pages of 100
        self.cc2.stuck = {names[-1]}                              # the printer keeps one and still says ok
        self._read(self.p_cc2)
        self.app.handle({"command": "save_cleanup", "rule": {"mode": "count", "keep": 20}})
        self.assertTrue(wait_for(lambda: self.app.storage.get(self.p_cc2["id"], {}).get("removable") == 230))
        self.assertTrue(self.app.storage[self.p_cc2["id"]]["many"])
        (result,) = self._cleanup([self.p_cc2])
        self.assertFalse(result["ok"])
        self.assertIn("Removed 229 old files", result["text"])
        self.assertIn("1 could not be removed", result["text"])
        self.assertEqual(sorted(self.cc2.files), sorted(names[:20] + [names[-1]]))
        self.assertEqual(self.cc2.delete_calls, 23)               # ten files per request, one session

    def test_automatic_cleanup_is_off_by_default_and_runs_once_a_day(self):
        self._stock(self.u1, [40, 50])
        self._read(self.p_u1)
        self.app.check_storage(force=True, only=self.p_u1["id"])
        self.assertTrue(wait_for(lambda: self.app.storage.get(self.p_u1["id"], {}).get("removable") == 2))
        time.sleep(0.3)
        self.assertEqual(len(self.u1.files), 2)                   # counted, not touched
        self.app.handle({"command": "save_cleanup", "rule": {"mode": "age", "days": 30, "auto": True}})
        self.assertTrue(wait_for(lambda: not self.u1.files))
        self.assertTrue(wait_for(lambda: any("removed 2 old files" in text for _, text in self.notes)))
        self._stock(self.u1, [45])                                # more old files the same day: left alone
        self.app.check_storage(force=True, only=self.p_u1["id"])
        self.assertTrue(wait_for(lambda: self.app.storage[self.p_u1["id"]].get("removable") == 1))
        time.sleep(0.3)
        self.assertEqual(len(self.u1.files), 1)

    def test_cleanup_rules(self):
        now = 1000 * 86400.0
        files = [{"name": "f%d.gcode" % d, "modified": now - d * 86400, "size": 1} for d in (1, 5, 31, 60)]
        files.append({"name": "undated.gcode", "modified": 0, "size": 1})
        pick = lambda rule, protect=(): [f["name"] for f in core.files_to_clean(files, rule, protect, now)]
        self.assertEqual(pick({"mode": "age", "days": 30}), ["f60.gcode", "f31.gcode"])       # oldest first, undated kept
        self.assertEqual(pick({"mode": "age", "days": 30}, ["sub/f60.gcode"]), ["f31.gcode"])
        self.assertEqual(pick({"mode": "count", "keep": 2}), ["undated.gcode", "f60.gcode", "f31.gcode"])
        self.assertEqual(pick({"mode": "count", "keep": 99}), [])
        self.assertEqual(core.clean_rule({"mode": "nonsense", "days": 0, "keep": "x"}),
                         {"mode": "age", "days": 1, "keep": 50, "auto": False})
        self.assertEqual(core.rule_text({"mode": "count", "keep": 20}), "keep the newest 20 files")
        self.assertEqual(core.storage_summary(files)["count"], 5)

    def _film(self, fake, name, days, cover=True):
        """Put one time-lapse recording of the given age into a fake printer's camera folder."""
        when = time.time() - days * 86400
        fake.camera = fake.camera or {}
        fake.camera[name + ".mp4"] = (when, 5000000)
        fake.camera[name + ".jpg"] = (when, 1000)
        if cover:
            fake.camera[name + "_cover.jpg"] = (when, 2000)

    def test_recordings_are_grouped_and_the_running_one_is_kept(self):
        now = 1000 * 86400.0
        sets = core.video_sets([{"path": "a_1.mp4", "modified": now - 50 * 86400, "size": 10},
                                {"path": "a_1.jpg", "modified": now - 50 * 86400, "size": 1},
                                {"path": "a_1_cover.jpg", "modified": now - 49 * 86400, "size": 2},
                                {"path": "b_2.jpg", "modified": now - 70 * 86400, "size": 3},      # pictures left after its video went
                                {"path": "monitor.jpg", "modified": now - 90 * 86400, "size": 4},  # the live picture
                                {"path": "notes.txt", "modified": now - 90 * 86400, "size": 5}])
        byname = {item["name"]: item for item in sets}
        self.assertEqual(sorted(byname), ["a_1", "b_2"])
        self.assertEqual((byname["a_1"]["size"], sorted(byname["a_1"]["parts"]), byname["a_1"]["video"]),
                         (13, ["a_1.jpg", "a_1.mp4", "a_1_cover.jpg"], True))
        self.assertEqual(byname["a_1"]["modified"], now - 49 * 86400)
        rule = {"mode": "age", "days": 30}
        self.assertEqual([item["name"] for item in core.videos_to_clean(sets, rule, now=now)], ["b_2", "a_1"])
        self.assertEqual([item["name"] for item in core.videos_to_clean(sets, rule, running="a.gcode", now=now)], ["b_2"])

    def test_video_cleanup_removes_old_recordings_and_leaves_gcode_alone(self):
        self.u1.snapmaker = True     # camera folder read-only, recordings removed through the camera service
        self._stock(self.u1, [40, 90])
        self._film(self.u1, "new_part_20260101120000", 2)
        self._film(self.u1, "old_part_20250101120000", 45)
        self._film(self.u1, "older_part_20240101120000", 120, cover=False)
        self.u1.camera["monitor.jpg"] = (time.time() - 300 * 86400, 9000)
        self._read(self.p_u1), self._read(self.p_cc2)
        self.app.handle({"command": "save_cleanup", "kind": "videos", "rule": {"mode": "age", "days": 30, "auto": True}})
        self.assertTrue(wait_for(lambda: (self.app.storage.get(self.p_u1["id"], {}).get("videos") or {}).get("removable") == 2
                                 and "videos" in self.app.storage.get(self.p_cc2["id"], {})))
        videos = self.app.storage[self.p_u1["id"]]["videos"]
        self.assertEqual((videos["count"], videos["removable_bytes"]), (3, 5003000 + 5001000))
        self.assertEqual([item["name"] for item in videos["old"]], ["older_part_20240101120000", "old_part_20250101120000"])
        self.assertEqual(self.app.storage[self.p_cc2["id"]]["videos"]["count"], 0)   # the fake CC2's history is empty
        self.assertFalse(self.app.store.video_cleanup["auto"])                   # recordings are never removed automatically
        self.app.handle({"command": "cleanup", "kind": "videos", "printer_ids": [self.p_u1["id"]]})
        self.assertTrue(wait_for(lambda: not self.app.sends.get(self.p_u1["id"], {"active": True})["active"]))
        result = self.app.sends[self.p_u1["id"]]
        self.assertTrue(result["ok"], result)
        self.assertIn("Removed 2 old recordings (10 MB)", result["text"])
        self.assertEqual(sorted(self.u1.camera), ["monitor.jpg", "new_part_20260101120000.jpg", "new_part_20260101120000.mp4", "new_part_20260101120000_cover.jpg"])
        self.assertEqual(len(self.u1.files), 2)                                  # the G-code is untouched
        self.assertEqual(self.app.storage[self.p_u1["id"]]["videos"]["removable"], 0)
        self.assertEqual(self.app.storage[self.p_u1["id"]]["removable"], 2)      # and still counted under its own rule

    def test_video_cleanup_on_a_plain_moonraker_deletes_file_by_file(self):
        fake = FakeMoonraker()       # no Snapmaker camera service; its camera folder is writable
        self.addCleanup(fake.close)
        self._film(fake, "part_20250101120000", 60)
        client = core.make_client({"kind": core.KIND_MOONRAKER, "address": fake.address, "name": "plain"}, timeout=5)
        client.delete_videos(core.video_sets([{"path": name, "modified": when, "size": size} for name, (when, size) in fake.camera.items()]))
        self.assertEqual(fake.camera, {})

    def test_video_cleanup_keeps_the_recording_of_the_running_print(self):
        self.u1.snapmaker = True     # camera folder read-only, recordings removed through the camera service
        self._film(self.u1, "busy_20250101120000", 60)       # the fake prints busy.gcode
        self._film(self.u1, "other_20250102120000", 60)
        self.u1.state = "printing"
        self._read(self.p_u1)
        self.app.handle({"command": "cleanup", "kind": "videos", "printer_ids": [self.p_u1["id"]]})
        self.assertTrue(wait_for(lambda: not self.app.sends.get(self.p_u1["id"], {"active": True})["active"]))
        self.assertIn("Removed 1 old recording ", self.app.sends[self.p_u1["id"]]["text"])
        self.assertEqual(sorted(self.u1.camera), ["busy_20250101120000.jpg", "busy_20250101120000.mp4", "busy_20250101120000_cover.jpg"])

    def _cc2_film(self, name, days, exported=False, status=1, gcode=None):
        """One finished print with time-lapse frames in the fake CC2's history, optionally exported."""
        when = int(time.time() - days * 86400)
        self.cc2.history.append({"task_id": "id-" + name, "task_name": gcode or name, "begin_time": when - 600, "end_time": when,
                                 "task_status": status, "time_lapse_video_status": 2 if exported else 1,
                                 "time_lapse_video_url": ("video/%s.mp4" if exported else "picture/%s") % name,
                                 "time_lapse_video_size": 1000000 if exported else 0, "time_lapse_video_duration": 1})
        self.cc2.media.update("picture/%s/%04d.jpeg" % (name, index) for index in range(3))
        if exported:
            self.cc2.media.add("video/%s.mp4" % name)

    def test_cc2_recordings_come_from_the_history_and_unsafe_names_are_left_out(self):
        tasks = [{"task_id": "a", "task_status": 1, "end_time": 50, "time_lapse_video_status": 1, "time_lapse_video_url": "picture/part.gcode2026"},
                 {"task_id": "b", "task_status": 1, "end_time": 60, "time_lapse_video_status": 2, "time_lapse_video_url": "video/done.gcode2026.mp4", "time_lapse_video_size": 7},
                 {"task_id": "c", "task_status": 4, "end_time": 70, "time_lapse_video_status": 1, "time_lapse_video_url": "picture/printing"},
                 {"task_id": "d", "task_status": 1, "end_time": 80, "time_lapse_video_status": 0, "time_lapse_video_url": ""},
                 {"task_id": "e", "task_status": 1, "end_time": 90, "time_lapse_video_status": 1, "time_lapse_video_url": "picture/../../gcode/local"},
                 {"task_id": "f", "task_status": 1, "end_time": 90, "time_lapse_video_status": 1, "time_lapse_video_url": "picture/a/b"},
                 {"task_id": "g", "task_status": 1, "end_time": 90, "time_lapse_video_status": 1, "time_lapse_video_url": "elsewhere/x"}]
        found = core.cc2_recordings(tasks)
        self.assertEqual([(item["name"], item["video"], item["size"], item["task"]) for item in found],
                         [("part.gcode2026", False, 0, "a"), ("done.gcode2026", True, 7, "b")])
        for bad in ("", "..", "a..b", "a/b", "a\\b", "x/../y", ".hidden", "a\nb"):
            self.assertEqual(core.cc2_safe_name(bad), "", bad)
        self.assertEqual(core.cc2_safe_name("ECC2_0.4_clip Rapid PETG _0.2_1h.gcode20261120"), "ECC2_0.4_clip Rapid PETG _0.2_1h.gcode20261120")

    def test_cc2_video_cleanup_removes_video_frames_and_history_line(self):
        self._cc2_film("new.gcode20261119", 3)
        self._cc2_film("old.gcode20261001", 50)
        self._cc2_film("exported.gcode20260901", 80, exported=True)
        self._stock(self.cc2, [1, 90])
        self._read(self.p_cc2)
        self.app.handle({"command": "save_cleanup", "kind": "videos", "rule": {"mode": "age", "days": 30}})
        self.assertTrue(wait_for(lambda: (self.app.storage.get(self.p_cc2["id"], {}).get("videos") or {}).get("removable") == 2))
        self.assertEqual(self.app.storage[self.p_cc2["id"]]["videos"]["count"], 3)
        self.app.handle({"command": "cleanup", "kind": "videos", "printer_ids": [self.p_cc2["id"]]})
        self.assertTrue(wait_for(lambda: not self.app.sends.get(self.p_cc2["id"], {"active": True})["active"]))
        result = self.app.sends[self.p_cc2["id"]]
        self.assertTrue(result["ok"], result)
        self.assertIn("Removed 2 old recordings", result["text"])
        self.assertEqual(sorted(self.cc2.media), ["picture/new.gcode20261119/%04d.jpeg" % index for index in range(3)])
        self.assertEqual([task["task_name"] for task in self.cc2.history], ["new.gcode20261119"])
        self.assertEqual(len(self.cc2.files), 2)      # the G-code is untouched

    def test_removing_the_newest_cc2_recording_does_not_make_the_bed_need_clearing(self):
        # Review 2026-11-30: a recording takes its history line with it, so the newest job looked different.
        pid = self.p_cc2["id"]
        self._cc2_film("older.gcode20261101", 9)
        self._cc2_film("newest.gcode20261120", 3)
        core._CC2_LAST_JOBS.clear()
        self.assertFalse(self._read(self.p_cc2)["needs_clearing"])
        self.assertEqual(self.app.bed_jobs.get(pid), "id-newest.gcode20261120")
        self.app.handle({"command": "save_cleanup", "kind": "videos", "rule": {"mode": "age", "days": 1}})
        self.app.handle({"command": "cleanup", "kind": "videos", "printer_ids": [pid]})
        self.assertTrue(wait_for(lambda: not self.app.sends.get(pid, {"active": True})["active"]))
        self.assertEqual(self.cc2.history, [])
        self.cc2.history.append({"task_id": "id-older-kept", "task_name": "x", "begin_time": 1, "task_status": 1})
        self.assertFalse(self._read(self.p_cc2)["needs_clearing"])

    def test_cc2_video_cleanup_asks_only_for_frames_up_to_the_layer_count(self):
        core._CC2_LAYERS.clear()
        self.cc2.files["counted.gcode"] = b"G28\n"
        self.cc2.layers["counted.gcode"] = 2
        self._cc2_film("counted.gcode20261001", 50, gcode="counted.gcode")
        self._cc2_film("gone.gcode20261002", 50, gcode="gone.gcode")      # its G-code is no longer stored
        client = core.make_client(self.p_cc2, timeout=5)
        found = {item["name"]: item for item in client.list_videos()}
        self.assertEqual(found["counted.gcode20261001"]["layers"], 2)
        self.assertEqual(found["gone.gcode20261002"]["layers"], 0)
        self.cc2.delete_calls = 0
        client.delete_videos([found["counted.gcode20261001"]])
        self.assertEqual(self.cc2.delete_calls, 1)       # frames 0-6 in one request
        self.cc2.delete_calls = 0
        client.delete_videos([found["gone.gcode20261002"]])
        self.assertEqual(self.cc2.delete_calls, core.CC2_FRAME_LIMIT // core.CC2_FRAME_BATCH)
        self.assertEqual(self.cc2.media, set())
        self.assertEqual(self.cc2.history, [])
        self.assertIn("counted.gcode", self.cc2.files)   # the G-code is untouched
        # The counts outlast a restart: a new window reads them from the storage folder, not the printer.
        core._CC2_LAYERS.clear()
        self.cc2.files.pop("counted.gcode")
        self._cc2_film("counted.gcode20261003", 40, gcode="counted.gcode")
        self.cc2.history[-1]["task_id"] = "id-counted.gcode20261001"
        self.assertEqual(client.list_videos()[0]["layers"], 2)

    def test_cc2_video_cleanup_keeps_the_history_line_when_the_video_would_not_go(self):
        self._cc2_film("exported.gcode20260901", 80, exported=True)
        self.cc2.media_stuck.add("video/exported.gcode20260901.mp4")
        self._read(self.p_cc2)
        self.app.handle({"command": "cleanup", "kind": "videos", "printer_ids": [self.p_cc2["id"]]})
        self.assertTrue(wait_for(lambda: not self.app.sends.get(self.p_cc2["id"], {"active": True})["active"]))
        result = self.app.sends[self.p_cc2["id"]]
        self.assertFalse(result["ok"], result)
        self.assertIn("1 could not be removed", result["text"])
        self.assertEqual(len(self.cc2.history), 1)

    def test_cc2_video_cleanup_waits_for_an_idle_printer(self):
        self._cc2_film("old.gcode20261001", 50)
        self._read(self.p_cc2)
        self.cc2.status_code = 2
        self.app.handle({"command": "cleanup", "kind": "videos", "printer_ids": [self.p_cc2["id"]]})
        self.assertTrue(wait_for(lambda: not self.app.sends.get(self.p_cc2["id"], {"active": True})["active"]))
        self.assertFalse(self.app.sends[self.p_cc2["id"]]["ok"])
        self.assertEqual(len(self.cc2.history), 1)

    def test_snapshot_carries_the_version_for_the_panel_title(self):
        self.assertTrue(self.app.snapshot()["version"])

    def test_video_rule_is_saved_apart_from_the_gcode_rule(self):
        self.app.handle({"command": "save_cleanup", "rule": {"mode": "count", "keep": 12}})
        self.app.handle({"command": "save_cleanup", "kind": "videos", "rule": {"mode": "age", "days": 7}})
        other = FarmApp(self.folder.name, lambda message: None)
        self.assertEqual((other.store.cleanup["mode"], other.store.cleanup["keep"]), ("count", 12))
        self.assertEqual((other.store.video_cleanup["mode"], other.store.video_cleanup["days"]), ("age", 7))
        self.assertEqual(self.app.snapshot()["video_cleanup"]["text"], "keep files newer than 7 days")

    def test_cleanup_rule_is_saved(self):
        self.app.handle({"command": "save_cleanup", "rule": {"mode": "count", "keep": 12}})
        other = FarmApp(self.folder.name, lambda message: None)
        self.assertEqual((other.store.cleanup["mode"], other.store.cleanup["keep"]), ("count", 12))
        self.assertEqual(self.app.snapshot()["cleanup"]["text"], "keep the newest 12 files")

    def test_plate_for_another_nozzle_size_is_blocked(self):
        self.slice(U1_GCODE.replace("; printer_model = Snapmaker U1", "; nozzle_diameter = 0.6,0.6,0.6,0.6\n; printer_model = Snapmaker U1"))
        self.assertEqual(self.app.jobs[0]["meta"].get("nozzle_diameter"), "0.6,0.6,0.6,0.6")
        self.p_u1 = self.app.store.upsert(dict(self.p_u1, nozzle=0.4))      # as Import records it
        blocked, unknown = self.send([self.p_u1, self.p_u1b], True)         # U1 #2 has no nozzle size on record
        self.assertFalse(blocked["ok"])
        self.assertIn("0.6 mm nozzle", blocked["text"])
        self.assertIn("0.4 mm", blocked["text"])
        self.assertTrue(unknown["ok"], unknown)
        self.assertEqual(self.u1.started, [])
        self.assertEqual(len(self.u1b.started), 1)

    def test_nozzle_helpers_and_import_fills_missing_size(self):
        self.assertEqual(core.first_number("0.4,0.4"), 0.4)
        self.assertEqual(core.first_number(["0.6"]), 0.6)
        self.assertIsNone(core.first_number(""))
        self.assertEqual(core.nozzle_mismatch("0.4", 0.4), "")
        self.assertEqual(core.nozzle_mismatch(None, 0.4), "")
        self.assertIn("0.6 mm nozzle", core.nozzle_mismatch("0.6;0.6", "0.4"))
        live = [{"name": "Snapmaker U1 (0.4 nozzle) - #1", "print_host": self.p_u1["address"], "host_type": "moonraker",
                 "printer_model": "Snapmaker U1", "inherits": "Snapmaker U1 (0.4 nozzle)", "nozzle_diameter": ["0.4", "0.4", "0.4", "0.4"]}]
        self.app._list_presets = lambda: live
        self.app.handle({"command": "import_presets"})
        self.assertEqual(self.app.store.get(self.p_u1["id"])["nozzle"], 0.4)
        self.assertEqual(len(self.app.store.printers), 3)                   # nothing added twice

    def test_plain_moonraker_start_says_options_were_not_applied(self):
        self.slice()
        (sent,) = self.send([self.p_u1], True)                              # the fake is a plain Moonraker printer
        self.assertTrue(sent["ok"], sent)
        self.assertIn("does not accept start options", sent["text"])

    def test_refresh_one_printer_and_all(self):
        self.app.handle({"command": "poll"})
        self.assertTrue(wait_for(lambda: len(self._statuses()) == 3))
        before = time.time()
        self.app.handle({"command": "poll"})          # too soon: the timed poll asks nobody
        time.sleep(0.3)
        self.assertEqual(len(self._statuses()), 3)
        self.app.handle({"command": "refresh", "id": self.p_cc2["id"]})   # the button asks now
        self.assertTrue(wait_for(lambda: len(self._statuses()) == 4))
        self.assertEqual(self._statuses()[-1], self.p_cc2["id"])
        self.assertGreaterEqual(self.app.status[self.p_cc2["id"]]["checked_at"], before)
        self.app.handle({"command": "refresh"})
        self.assertTrue(wait_for(lambda: len(self._statuses()) == 7))
        self.assertEqual(sorted(self._statuses()[4:]), sorted(p["id"] for p in (self.p_u1, self.p_u1b, self.p_cc2)))

    def test_capture_and_view(self):
        job = self.slice()
        snapshot = self.app.snapshot()
        (view,) = snapshot["jobs"]
        self.assertTrue(view["ready"])
        self.assertEqual(view["display_name"], "widget")
        self.assertIn("1h02m", view["summary"])
        self.assertEqual(view["printers"], ["U1 #1", "U1 #2"])
        self.assertEqual(snapshot["job_for"], {self.p_u1["id"]: job["id"], self.p_u1b["id"]: job["id"], self.p_cc2["id"]: None})
        self.assertFalse(snapshot["slicing"])
        self.assertEqual(self.copies(), [job["id"] + ".gcode"])

    def test_upload_only_does_not_start(self):
        self.slice()
        (result,) = self.send([self.p_u1], start=False)
        self.assertTrue(result["ok"], result)
        (name,) = self.u1.files
        self.assertRegex(name, r"^widget_PETG_1h02m_\d{8}-\d{6}\.gcode$")
        self.assertEqual(self.u1.files[name].decode(), U1_GCODE)
        self.assertEqual(self.u1.started, [])

    def slice_plate(self, plate, text):
        """Slice one plate of a several-plate project, numbered as OrcaSlicer shows it."""
        path = write(self.orca_tmp.name, ".1.%d.gcode" % plate, text)
        self.app.on_slice_started()
        self.app.on_gcode_exported(path, "", plate)
        job = self.app.jobs[0]
        self.assertTrue(wait_for(lambda: job["ready"] or job["error"]), job)
        return job

    def test_each_card_sends_the_plate_it_picked(self):
        # 2026-12-01: plate 1 to one printer and plate 2 to the next took a tick, an upload, another tick
        # and another upload. Each card now picks its own plate, and one Upload to all sends both.
        one = self.slice_plate(1, U1_GCODE)
        self.slice_plate(2, U1_GCODE + "; plate two\n")
        u1, u1b = self.p_u1["id"], self.p_u1b["id"]
        snapshot = self.app.snapshot()
        self.assertEqual(snapshot["plate_choices"][u1], [1, 2])
        self.assertEqual(snapshot["plate_choices"][self.p_cc2["id"]], [])
        self.app.handle({"command": "pick_plate", "printer_id": u1, "plate": 1})
        self.app.handle({"command": "pick_plate", "printer_id": u1b, "plate": 2})
        self.assertEqual(self.app.snapshot()["picks"], {u1: 1, u1b: 2})
        self.assertEqual(self._saved_picks(), {u1: 1, u1b: 2})                # a plugin reload keeps them
        self.send([self.p_u1, self.p_u1b], start=False)
        self.assertNotIn("plate two", list(self.u1.files.values())[0].decode())
        self.assertIn("plate two", list(self.u1b.files.values())[0].decode())
        # Re-slicing plate 2 keeps the card on plate 2: the pick is the plate number, not the slice.
        again = self.slice_plate(2, U1_GCODE + "; plate two again\n")
        self.assertEqual(self.app.snapshot()["job_for"][u1b], again["id"])
        self.assertEqual(self.app.snapshot()["job_for"][u1], one["id"])
        # A plate that is not held, or nonsense, puts the card back on the ticked plate.
        self.app.handle({"command": "pick_plate", "printer_id": u1, "plate": 9})
        self.app.handle({"command": "pick_plate", "printer_id": "nobody", "plate": 1})
        self.assertEqual(self.app.snapshot()["picks"], {u1b: 2})
        # Plate 1 deleted in OrcaSlicer: plate 2 becomes plate 1, and the card follows it.
        self.app.handle({"command": "pick_plate", "printer_id": u1, "plate": 1})
        self.app.plate_deleted(1)
        self.assertEqual(self.app.snapshot()["picks"], {u1b: 1})
        self.assertEqual(self.app.snapshot()["job_for"][u1b], again["id"])
        # Ticking a plate in the Plates list sets every card of that type to it again.
        self.slice_plate(2, U1_GCODE + "; new plate two\n")
        self.app.handle({"command": "pick_plate", "printer_id": u1, "plate": 2})
        self.app.handle({"command": "choose_plate", "id": again["id"]})
        self.assertEqual(self.app.snapshot()["picks"], {})
        self.assertEqual(self.app.snapshot()["job_for"][u1], again["id"])

    def test_spread_plates_gives_each_printer_the_next_plate_and_skips_a_mismatch(self):
        self.slice_plate(1, U1_GCODE)
        self.slice_plate(2, U1_GCODE + "; plate two\n")
        u1, u1b = self.p_u1["id"], self.p_u1b["id"]
        self.u1.snapmaker = self.u1b.snapmaker = True                         # report their loaded filament
        self._fresh_status(self.p_u1); self._fresh_status(self.p_u1b)
        result = lambda: [p for p in self.posts if p.get("command") == "spread_result"][-1]
        self.app.handle({"command": "spread_plates", "printer_ids": [u1, u1b, self.p_cc2["id"]]})
        self.assertEqual(self.app.snapshot()["picks"], {u1: 1, u1b: 2})       # the CC2 has no plate: left out
        self.assertTrue(result()["ok"])
        self.assertIn("Plate 2 \u2192 U1 #2", result()["text"])
        # U1 #2 now holds PLA where both plates print PETG: skipped, and it keeps the plate it had.
        self.u1b.tools["filament_type"][1] = "PLA"
        self._fresh_status(self.p_u1b)
        self.app.handle({"command": "pick_plate", "printer_id": u1, "plate": 2})
        self.app.handle({"command": "spread_plates", "printer_ids": [u1, u1b]})
        self.assertEqual(self.app.snapshot()["picks"], {u1: 1, u1b: 2})
        self.assertFalse(result()["ok"])
        self.assertIn("Skipped: U1 #2 (toolhead 2 holds PLA", result()["text"])
        # More printers than plates: the turn starts again at plate 1.
        self.u1b.tools["filament_type"][1] = "PETG"
        self._fresh_status(self.p_u1b)
        self.app.handle({"command": "spread_plates", "printer_ids": [u1b, u1]})
        self.assertEqual(self.app.snapshot()["picks"], {u1b: 1, u1: 2})
        # A roll of the right material in the wrong color is skipped too.
        self.u1b.tools["filament_color_rgba"][1] = "F88D36FF"                 # orange where the plates want white
        self._fresh_status(self.p_u1b)
        self.app.handle({"command": "spread_plates", "printer_ids": [u1, u1b]})
        self.assertIn("Skipped: U1 #2 (toolhead 2 holds a different color", result()["text"])

    def test_an_upload_onto_a_printer_without_the_plates_filament_says_it_was_not_started(self):
        # 2026-12-01: an upload to CC2-2, which lacked the gray roll the plate prints from, read just
        # "Uploaded", and was taken for a print that would run.
        self.slice()
        self.u1.snapmaker = True
        self.u1.tools["filament_color_rgba"][1] = "898989FF"                  # gray where the plate wants white
        self._fresh_status(self.p_u1)
        (sent,) = self.send([self.p_u1], start=False)
        self.assertTrue(sent["ok"] and sent["warn"], sent)
        self.assertIn("not started: toolhead 2 holds a different color", sent["text"])
        self.u1.tools["filament_color_rgba"][1] = "FFFFFFFF"
        self._fresh_status(self.p_u1)
        (sent,) = self.send([self.p_u1], start=False)
        self.assertFalse(sent["warn"])
        self.assertNotIn("not started", sent["text"])

    def test_the_panel_takes_every_part_of_the_state_it_is_sent(self):
        # 2026-12-01: 0.5.5's plate buttons never showed in OrcaSlicer: the panel copies the state's parts
        # from a fixed list, and the new ones were not on it, while every test of the plugin passed.
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "panel.html"), encoding="utf-8") as handle:
            page = handle.read()
        listed = re.search(r'command === "state"\) \{\s*\[([^\]]*)\]', page)
        self.assertIsNotNone(listed)
        taken = set(re.findall(r'"(\w+)"', listed.group(1)))
        for key in self.app.snapshot():
            if key == "command":
                continue
            self.assertTrue(key in taken or re.search(r"message\.%s\b" % key, page), "the panel drops the state's %r" % key)

    def test_a_sliced_plate_starts_in_another_color_only_when_confirmed(self):
        # 2026-12-01: a sliced plate started whatever color was loaded; only the dialog mentioned it.
        # Now, as for library sends, both printer types refuse until the loaded color is confirmed.
        self.slice()                                                          # prints from toolhead 2, white
        self.u1.snapmaker = True
        self.u1.tools["filament_color_rgba"][1] = "F88D36FF"                  # orange PETG loaded there
        self._fresh_status(self.p_u1)
        (sent,) = self.send([self.p_u1], True)
        self.assertIn("Not started: toolhead 2 holds a different color", sent["text"])
        self.assertEqual(self.u1.started, [])
        self.app.handle({"command": "send", "printer_ids": [self.p_u1["id"]], "start": True, "options": {"any_color": True}})
        self.assertTrue(wait_for(lambda: not self.app.sends[self.p_u1["id"]]["active"]))
        self.assertTrue(self.app.sends[self.p_u1["id"]]["started"], self.app.sends[self.p_u1["id"]])
        # A Centauri Carbon 2 the same, in its own words.
        self.slice(CC2_GCODE)
        self.cc2.rolls[1] = ("#F88D36", "PETG")
        self._fresh_status(self.p_cc2)
        (sent,) = self.send([self.p_cc2], True)
        self.assertIn("Not started: roll 2 holds a different color", sent["text"])
        self.assertEqual(self.cc2.started, [])

    def _saved_picks(self):
        with open(os.path.join(self.app.slice_dir, "jobs.json")) as handle:
            return json.load(handle).get("picks")

    def test_plate_view_names_the_toolhead_and_colour(self):
        self.slice()
        self.assertEqual(self.app.snapshot()["jobs"][0]["filaments"][0]["slot"], 2)
        self.assertEqual(self.app.snapshot()["jobs"][0]["filaments"][0]["color"], "#FFFFFF")

    def test_started_line_is_dropped_once_the_printer_is_idle_again(self):
        self.slice()
        self.send([self.p_u1], start=True)
        self.assertTrue(self.app.sends[self.p_u1["id"]]["started"])
        self.app.poll(force=True)
        time.sleep(0.5)
        self.assertIn(self.p_u1["id"], self.app.sends)              # still printing: keep it
        self.u1.state = "cancelled"
        self.app.sends[self.p_u1["id"]]["at"] -= 60
        self.app.poll(force=True)
        self.assertTrue(wait_for(lambda: self.p_u1["id"] not in self.app.sends))

    def test_upload_and_print(self):
        self.slice()
        (result,) = self.send([self.p_u1], start=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.u1.started, list(self.u1.files))
        self.assertTrue(any(level == "info" for level, _ in self.notes))

    def test_wrong_type_is_blocked_before_any_network_call(self):
        self.slice()
        (result,) = self.send([self.p_cc2], start=True)
        self.assertFalse(result["ok"])
        self.assertIn("Blocked", result["text"])
        self.assertEqual((self.cc2.files, self.cc2.started), ({}, []))

    def test_slice_for_both_types_then_send_everything_at_once(self):
        u1_job = self.slice(U1_GCODE)
        cc2_job = self.slice(CC2_GCODE)       # same temp file, rewritten: the U1 plate must survive
        self.assertEqual({job["id"] for job in self.app.jobs}, {u1_job["id"], cc2_job["id"]})
        self.assertEqual(len(self.copies()), 2)
        snapshot = self.app.snapshot()
        self.assertEqual(snapshot["job_for"], {self.p_u1["id"]: u1_job["id"], self.p_u1b["id"]: u1_job["id"], self.p_cc2["id"]: cc2_job["id"]})
        results = self.send([self.p_u1, self.p_u1b, self.p_cc2], start=True)
        self.assertEqual([r["ok"] for r in results], [True, True, True], results)
        self.assertEqual(list(self.u1.files), list(self.u1b.files))                 # one name for the U1 batch
        self.assertEqual(next(iter(self.u1.files.values())).decode(), U1_GCODE)     # each type got its own plate
        self.assertEqual(next(iter(self.cc2.files.values())).decode(), CC2_GCODE)
        self.assertEqual((len(self.u1.started), len(self.u1b.started), len(self.cc2.started)), (1, 1, 1))

    def test_a_slice_for_a_printer_outside_the_farm_leaves_no_trace(self):
        u1_job = self.slice(U1_GCODE)
        other = U1_GCODE.replace("printer_model = Snapmaker U1", "printer_model = Anycubic Kobra 2 Max")
        path = write(self.orca_tmp.name, ".1.0.gcode", other)
        self.app.current = {"model": "Anycubic Kobra 2 Max"}
        self.app.on_slice_started()
        self.assertFalse(self.app.snapshot()["slicing"])          # not announced while it slices
        self.app.on_gcode_exported(path, "")
        self.assertTrue(wait_for(lambda: [job["id"] for job in self.app.jobs] == [u1_job["id"]]))
        self.assertEqual(len(self.copies()), 1)                   # only the U1 plate's copy
        snapshot = self.app.snapshot()
        self.assertNotIn("anycubic", " ".join(row["key"] for row in snapshot["types"]))
        self.assertEqual(snapshot["job_for"][self.p_u1["id"]], u1_job["id"])   # the U1 plate is still the one sent

    def test_cc2_upload_and_print(self):
        self.slice(CC2_GCODE)
        (result,) = self.send([self.p_cc2], start=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.cc2.started, list(self.cc2.files))
        self.assertEqual(self.u1.files, {})
        # the test plate prints with filament 2 only, so the printer is told: tool 1 from roll 2
        self.assertEqual(self.cc2.start_requests[-1]["config"]["slot_map"], [{"t": 1, "canvas_id": 0, "tray_id": 1}])
        self.assertIn("from roll 2", result["text"])

    def test_print_refused_when_busy_but_file_stays(self):
        self.u1.state = "printing"
        self.slice()
        (result,) = self.send([self.p_u1], start=True)
        self.assertFalse(result["ok"])
        self.assertIn("not started", result["text"])
        self.assertEqual((len(self.u1.files), self.u1.started), (1, []))

    def test_offline_printer_fails_cleanly_and_others_succeed(self):
        self.u1b.close()
        self.slice()
        results = self.send([self.p_u1, self.p_u1b], start=False)
        self.assertEqual([r["ok"] for r in results], [True, False])
        self.assertIn("Cannot reach", results[1]["text"])

    def test_reslice_for_same_type_replaces_only_that_type(self):
        self.slice(CC2_GCODE)
        old = self.slice(U1_GCODE)
        new = self.slice(U1_GCODE + "; changed\n")
        self.assertEqual(len(self.app.jobs), 2)
        self.assertNotIn(old["id"] + ".gcode", self.copies())
        self.assertEqual(len(self.copies()), 2)
        self.send([self.p_u1], start=False)
        self.assertTrue(next(iter(self.u1.files.values())).decode().endswith("; changed\n"))
        self.assertEqual(self.app.snapshot()["job_for"][self.p_u1["id"]], new["id"])

    def test_orca_rewriting_its_temp_file_does_not_change_what_is_sent(self):
        self.slice(U1_GCODE)
        write(self.orca_tmp.name, ".1.0.gcode", "; something else entirely, never announced\n")
        (result,) = self.send([self.p_u1], start=False)
        self.assertTrue(result["ok"], result)
        self.assertEqual(next(iter(self.u1.files.values())).decode(), U1_GCODE)

    def test_sending_keeps_working_while_the_next_type_is_slicing(self):
        self.slice(U1_GCODE)
        self.app.on_slice_started()
        (result,) = self.send([self.p_u1], start=False)
        self.assertTrue(result["ok"], result)

    def test_no_model_in_gcode_cannot_be_sent(self):
        job = self.slice("G28\n; nothing useful\n")
        self.assertFalse(job["ready"])
        self.assertIn("printer model", job["error"])
        (result,) = self.send([self.p_u1], start=False)
        self.assertFalse(result["ok"])
        self.assertEqual(self.copies(), [])

    def test_failed_capture_does_not_discard_good_plates(self):
        good = self.slice(U1_GCODE)
        self.slice("G28\n; nothing useful\n")
        self.assertEqual(self.app.snapshot()["job_for"][self.p_u1["id"]], good["id"])
        (result,) = self.send([self.p_u1], start=False)
        self.assertTrue(result["ok"], result)

    def stale_by_type(self):
        return {view["printer_model"]: view["stale"] for view in self.app.snapshot()["jobs"]}

    def test_rearranging_for_the_next_type_does_not_flag_earlier_plates(self):
        self.slice(U1_GCODE)
        self.app.mark_stale()                 # bed re-arranged to fit the other printer
        self.assertEqual(self.stale_by_type(), {"Snapmaker U1": True})
        self.slice(CC2_GCODE)                 # slicing for the next type settles the U1 plate
        self.assertEqual(self.stale_by_type(), {"Snapmaker U1": False, "Elegoo Centauri Carbon 2": False})
        self.app.mark_stale()                 # a change now can only make the newest slice out of date
        self.assertEqual(self.stale_by_type(), {"Snapmaker U1": False, "Elegoo Centauri Carbon 2": True})
        self.slice(U1_GCODE)                  # re-slicing U1 makes it the newest, and settles CC2
        self.app.mark_stale()
        self.assertEqual(self.stale_by_type(), {"Snapmaker U1": True, "Elegoo Centauri Carbon 2": False})

    def test_same_layout_for_both_types_shows_no_warning(self):
        self.slice(U1_GCODE)
        self.slice(CC2_GCODE)
        self.assertEqual(set(self.stale_by_type().values()), {False})

    def test_a_plugin_reload_gives_the_window_its_sliced_plates_back(self):
        u1 = self.slice(U1_GCODE)
        cc2 = self.slice(CC2_GCODE)
        self.assertTrue(wait_for(lambda: self._saved_ids() == sorted([u1["id"], cc2["id"]])))
        window = os.path.basename(self.app.slice_dir)
        reloaded = FarmApp(self.folder.name, lambda message: None, window_id=window)
        self.assertEqual(sorted(job["id"] for job in reloaded.jobs), sorted([u1["id"], cc2["id"]]))
        again = {job["id"]: job for job in reloaded.jobs}[u1["id"]]
        self.assertEqual((again["path"], again["key"], again["meta"]["printer_model"]), (u1["path"], u1["key"], "Snapmaker U1"))
        self.assertEqual(reloaded._job_for(self.p_u1)["id"], u1["id"])            # the cards still send it
        self.assertEqual(reloaded._job_for(self.p_cc2)["id"], cc2["id"])
        self.assertTrue(reloaded.snapshot()["jobs"][0]["ready"])
        # A different window, or OrcaSlicer started again, does not take them.
        self.assertEqual(FarmApp(self.folder.name, lambda message: None).jobs, [])

    def test_a_reload_after_the_project_closed_brings_nothing_back(self):
        self.slice(U1_GCODE)
        self.assertTrue(wait_for(lambda: len(self._saved_ids()) == 1))
        self.app.project_closed()
        self.assertEqual(self._saved_ids(), [])
        window = os.path.basename(self.app.slice_dir)
        self.assertEqual(FarmApp(self.folder.name, lambda message: None, window_id=window).jobs, [])

    def test_a_damaged_plate_file_never_stops_the_panel(self):
        window = os.path.basename(self.app.slice_dir)
        os.makedirs(self.app.slice_dir, exist_ok=True)
        for broken in ('{"jobs":5}', '{"jobs":[],"chosen":["a"]}', '{"jobs":[],"chosen":{"k":["x"]}}',
                       '{"jobs":[{"id":["x"],"ready":true,"key":"k","file":"a.gcode","meta":{}}]}',
                       '{"jobs":[{"id":"x","ready":true,"key":"k","file":"a.gcode","meta":"oops"}]}', "not json", "[]"):
            with open(os.path.join(self.app.slice_dir, "jobs.json"), "w") as handle:
                handle.write(broken)
            again = FarmApp(self.folder.name, lambda message: None, window_id=window)
            self.assertEqual(again.jobs, [], broken)
            again.snapshot()                                       # and the panel can draw

    def test_plate_saves_at_the_same_time_keep_the_newest(self):
        self.slice(U1_GCODE)
        self.slice(CC2_GCODE)
        threads = [threading.Thread(target=self.app._save_jobs) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(self._saved_ids()), 2)
        self.assertFalse(os.path.exists(os.path.join(self.app.slice_dir, "jobs.json.tmp")))

    def test_a_reload_skips_a_saved_plate_whose_copy_is_gone(self):
        job = self.slice(U1_GCODE)
        self.assertTrue(wait_for(lambda: len(self._saved_ids()) == 1))
        os.remove(job["path"])
        window = os.path.basename(self.app.slice_dir)
        self.assertEqual(FarmApp(self.folder.name, lambda message: None, window_id=window).jobs, [])

    def test_project_close_removes_copies(self):
        self.slice(U1_GCODE)
        self.slice(CC2_GCODE)
        self.app.project_closed()
        self.assertEqual(self.app.snapshot()["jobs"], [])
        self.assertEqual(self.copies(), [])

    def test_leftover_copies_are_cleared_at_startup_only_once_they_are_old(self):
        self.slice(U1_GCODE)
        self.assertEqual(len(self.copies()), 1)
        later = FarmApp(self.folder.name, lambda message: None)          # another window, or a restart soon after
        self.assertEqual(len(self.copies()), 1)
        old = time.time() - 13 * 3600
        os.utime(self.app.slice_dir, (old, old))
        loose = os.path.join(self.folder.name, "slices", "left-by-an-older-version.gcode")
        with open(loose, "w") as handle:
            handle.write("G28\n")
        os.utime(loose, (old, old))
        FarmApp(self.folder.name, lambda message: None)
        self.assertEqual(self.copies(), [])
        self.assertFalse(os.path.exists(loose))
        self.assertTrue(later is not None)

    def test_poll_reports_each_printer(self):
        self.u1b.close()
        self.cc2.status_code = 2
        self.app.handle({"command": "init"})
        self.assertTrue(wait_for(lambda: len(self.app.status) == 3))
        self.assertEqual(self.app.status[self.p_u1["id"]]["state"], "idle")
        self.assertEqual(self.app.status[self.p_u1b["id"]]["state"], "offline")
        self.assertEqual(self.app.status[self.p_cc2["id"]]["state"], "printing")

    def test_form_test_and_save(self):
        self.app.handle({"command": "test_printer", "printer": {"name": "x", "kind": core.KIND_MOONRAKER, "address": self.u1.address, "model": ""}})
        reply = [p for p in self.posts if p.get("command") == "form_result"][-1]
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["model"], "Snapmaker U1")
        self.app.handle({"command": "save_printer", "printer": {"name": "", "kind": core.KIND_MOONRAKER, "address": "1.2.3.4", "model": "m"}})
        self.assertFalse([p for p in self.posts if p.get("command") == "form_result"][-1]["ok"])
        self.app.handle({"command": "save_printer", "printer": {"name": "U1 #3", "kind": core.KIND_MOONRAKER, "address": "1.2.3.4", "model": "Snapmaker U1"}})
        self.assertTrue([p for p in self.posts if p.get("command") == "form_result"][-1]["saved"])
        self.assertEqual(len(core.PrinterStore(self.app.store.path).printers), 4)

    def test_cancel_during_upload(self):
        self.slice(U1_GCODE.replace("G1 X1\n", "G1 X1\n" * 400000))
        original = core.Moonraker.upload

        def slow(client, path, filename, progress=None, cancelled=None):
            def paced(sent, total):
                time.sleep(0.05)
                if progress:
                    progress(sent, total)
            return original(client, path, filename, progress=paced, cancelled=cancelled)

        core.Moonraker.upload = slow
        self.addCleanup(setattr, core.Moonraker, "upload", original)
        self.app.handle({"command": "send", "printer_ids": [self.p_u1["id"]], "start": True})
        self.assertTrue(wait_for(lambda: (self.app.sends.get(self.p_u1["id"]) or {}).get("percent")))
        self.app.handle({"command": "cancel_send", "id": self.p_u1["id"]})
        self.assertTrue(wait_for(lambda: not self.app.sends[self.p_u1["id"]]["active"]))
        self.assertFalse(self.app.sends[self.p_u1["id"]]["ok"])
        self.assertEqual(self.u1.started, [])


class ComboTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.selected = {"model": "Snapmaker U1", "printer": "Snapmaker U1 (0.4 nozzle) - #1", "process": "0.20 Standard",
                         "filaments": ["PETG Black", "PETG White"]}
        self.applied, self.fail, self.skip = [], None, []

        def apply(combo):
            self.assertIsNot(threading.current_thread(), threading.main_thread())   # never on the UI thread
            if self.fail:
                raise RuntimeError(self.fail)
            self.applied.append(combo)
            self.selected = {"model": combo["label"], "printer": combo["printer"], "process": combo["process"],
                             "filaments": list(combo["filaments"])}
            return list(self.skip)

        self.posts = []
        self.app = FarmApp(self.folder.name, self.posts.append, read_presets=lambda: dict(self.selected), apply_presets=apply)
        self.app.store.upsert({"name": "U1 #1", "kind": core.KIND_MOONRAKER, "address": "10.0.0.1", "model": "Snapmaker U1"})
        self.app.store.upsert({"name": "CC1", "kind": core.KIND_CC2, "address": "10.0.0.2", "model": "Centauri Carbon 2"})

    def note(self):
        return self.app.snapshot()["combo_note"]

    def test_remember_use_and_persist(self):
        self.app.handle({"command": "init"})
        self.app.handle({"command": "save_combo"})
        self.selected = {"model": "Elegoo Centauri Carbon 2", "printer": "CC1 preset", "process": "0.20 CC2", "filaments": ["Rapid PETG"]}
        self.app.handle({"command": "save_combo"})
        combos = {c["label"]: c for c in self.app.snapshot()["combos"]}
        self.assertEqual(set(combos), {"Snapmaker U1", "Elegoo Centauri Carbon 2"})
        self.assertEqual(combos["Snapmaker U1"]["printers"], ["U1 #1"])
        self.assertEqual(combos["Elegoo Centauri Carbon 2"]["printers"], ["CC1"])   # printer says "Centauri Carbon 2"
        self.assertTrue(combos["Elegoo Centauri Carbon 2"]["active"])
        self.assertFalse(combos["Snapmaker U1"]["active"])
        self.app.handle({"command": "load_combo", "key": combos["Snapmaker U1"]["key"]})
        self.assertTrue(wait_for(lambda: self.applied and not self.note()["busy"]))
        self.assertEqual(self.applied[0]["printer"], "Snapmaker U1 (0.4 nozzle) - #1")
        self.assertEqual(self.applied[0]["filaments"], ["PETG Black", "PETG White"])
        self.assertTrue(self.note()["ok"])
        self.app.handle({"command": "poll"})
        self.assertTrue({c["label"]: c["active"] for c in self.app.snapshot()["combos"]}["Snapmaker U1"])
        again = core.PrinterStore(self.app.store.path)
        self.assertEqual((len(again.combos), len(again.printers)), (2, 2))

    def test_saving_again_replaces_the_type_entry(self):
        self.app.handle({"command": "save_combo"})
        self.selected["process"] = "0.28 Draft"
        self.app.handle({"command": "save_combo"})
        self.assertEqual([c["process"] for c in self.app.snapshot()["combos"]], ["0.28 Draft"])

    def test_failure_and_partial_apply_are_reported(self):
        self.app.handle({"command": "save_combo"})
        key = self.app.snapshot()["combos"][0]["key"]
        self.fail = "Switching the edited printer preset was canceled"
        self.app.handle({"command": "load_combo", "key": key})
        self.assertTrue(wait_for(lambda: "canceled" in self.note()["text"]))
        self.assertFalse(self.note()["ok"])
        self.assertFalse(self.note()["busy"])
        self.fail, self.skip = None, ["filament 2 (not offered)"]
        self.app.handle({"command": "load_combo", "key": key})
        self.assertTrue(wait_for(lambda: "filament 2" in self.note()["text"]))
        self.assertFalse(self.note()["ok"])

    def test_delete_and_missing_selection(self):
        self.app.handle({"command": "save_combo"})
        self.app.handle({"command": "delete_combo", "key": self.app.snapshot()["combos"][0]["key"]})
        self.assertEqual(self.app.snapshot()["combos"], [])
        self.selected = {"model": "", "printer": "", "process": "", "filaments": []}
        self.app.handle({"command": "save_combo"})
        self.assertFalse(self.note()["ok"])
        self.assertEqual(core.PrinterStore(self.app.store.path).combos, {})

    def test_old_store_without_combos_still_loads(self):
        path = write(self.folder.name, "old.json", json.dumps({"version": 1, "printers": [{"id": "a", "name": "x"}]}))
        store = core.PrinterStore(path)
        self.assertEqual((len(store.printers), store.combos), (1, {}))


class MaintenanceTests(unittest.TestCase):
    """0.5.8: print hours per printer and maintenance reminders by print hours or days."""

    def setUp(self):
        core._CC2_LAST_JOBS.clear()
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.u1, self.cc2 = FakeMoonraker(), FakeCC2()
        for fake in (self.u1, self.cc2):
            self.addCleanup(fake.close)
        self.posts, self.notes = [], []
        self.app = FarmApp(self.folder.name, self.posts.append, lambda level, text: self.notes.append((level, text)))
        self.p_u1 = self.app.store.upsert({"name": "U1-1", "kind": core.KIND_MOONRAKER, "address": self.u1.address, "model": "Snapmaker U1"})
        self.p_cc2 = self.app.store.upsert({"name": "CC2-1", "kind": core.KIND_CC2, "address": self.cc2.address, "model": "Centauri Carbon 2",
                                            "access_code": "abc123", "mqtt_port": self.cc2.mqtt_port})
        self.addCleanup(lambda: wait_for(lambda: not self.app._maint_busy))

    def read(self, printer):
        seen = lambda: len([p for p in self.posts if p.get("command") == "maintenance" and p.get("id") == printer["id"]])
        before = seen()
        self.app.check_maintenance(force=True, only=printer["id"])
        self.assertTrue(wait_for(lambda: seen() > before and not self.app._maint_busy))
        return self.app._maint_view(printer)

    def save(self, printer, **fields):
        self.app.handle(dict({"command": "maint_save", "printer_id": printer["id"]}, **fields))
        wait_for(lambda: not self.app._maint_busy)
        return self.app._maint_view(printer)

    def test_task_state_by_hours_or_days(self):
        now = 1_800_000_000.0
        task = {"interval_h": 50, "interval_days": 30, "done_s": 100 * 3600.0, "done_at": now - 10 * 86400}
        state = core.maint_task_state(task, 140 * 3600.0, now)
        self.assertEqual((state["due"], state["soon"], state["text"]), (False, False, "due in 10 h / 20 d"))
        self.assertTrue(core.maint_task_state(task, 146 * 3600.0, now)["soon"])            # last tenth of 50 h
        state = core.maint_task_state(task, 160 * 3600.0, now)
        self.assertEqual((state["due"], state["text"]), (True, "overdue by 10 h"))
        state = core.maint_task_state(dict(task, interval_h=None), 160 * 3600.0, now + 25 * 86400)
        self.assertEqual((state["due"], state["text"]), (True, "overdue by 5 d"))          # days alone also make it due
        self.assertEqual(core.maint_task_state({"name": "x"}, None, now)["text"], "no interval set")

    def test_history_prints_are_counted_once_and_only_after_the_starting_figure(self):
        entry = {"base_s": 1744.8 * 3600, "base_at": 1000.0, "counted_s": 0.0, "seen": []}
        rows = [{"task_id": "old", "begin_time": 100, "end_time": 900},          # in the screen's figure already
                {"task_id": "across", "begin_time": 400, "end_time": 1600},      # running when the figure was read
                {"task_id": "after", "begin_time": 2000, "end_time": 5600},
                {"task_id": "running", "begin_time": 6000, "end_time": 0}]       # not ended: counted once it ends
        self.assertEqual(core.maint_count(entry, rows), 600 + 3600)
        self.assertEqual(core.maint_count(entry, rows), 0)                       # read again: nothing twice
        rows[3]["end_time"] = 6060
        self.assertEqual(core.maint_count(entry, rows), 60)
        self.assertAlmostEqual(core.maint_hours_s(entry) / 3600, 1744.8 + (600 + 3600 + 60) / 3600)

    def test_cleaned_tasks_keep_when_they_were_done_and_drop_bad_input(self):
        old = [{"id": "t1", "name": "Grease", "interval_h": None, "interval_days": 90, "done_s": 5.0, "done_at": 7.0, "notified": 7.0}]
        out = core.clean_tasks([{"id": "t1", "name": " Grease rods ", "interval_h": "200", "interval_days": "90"},
                                {"id": "forged", "name": "Belts", "interval_h": "-3", "interval_days": "abc"},
                                {"name": "   "}, "junk"], old, 99.0, now=50.0)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0], {"id": "t1", "name": "Grease rods", "interval_h": 200.0, "interval_days": 90.0,
                                  "done_s": 5.0, "done_at": 7.0, "notified": 7.0, "off": False})
        self.assertNotEqual(out[1]["id"], "forged")                       # an id the file does not know is not trusted
        self.assertEqual((out[1]["interval_h"], out[1]["interval_days"], out[1]["done_s"], out[1]["done_at"]), (None, None, 99.0, 50.0))

    def test_snapmaker_hours_come_from_the_printer_and_a_due_task_is_told_once(self):
        view = self.read(self.p_u1)
        self.assertEqual((view["mode"], view["hours"], view["can_printer"]), ("printer", 1000.0, True))
        self.assertEqual(len(view["tasks"]), 6)
        self.assertFalse(view["due"])                                     # defaults count from the first reading
        tasks = [dict(t, interval_h=5 if i == 0 else t["interval_h"]) for i, t in enumerate(view["tasks"])]
        self.save(self.p_u1, mode="printer", tasks=tasks)
        self.u1.print_seconds += 6 * 3600
        view = self.read(self.p_u1)
        self.assertEqual((view["hours"], view["due"]), (1006.0, 1))
        self.assertEqual(self.notes, [("warning", "Farm Send: U1-1 maintenance due: %s" % tasks[0]["name"])])
        self.read(self.p_u1)
        other = FarmApp(self.folder.name, [].append, lambda level, text: self.notes.append((level, text)))
        other.check_maintenance(force=True, only=self.p_u1["id"])          # a second OrcaSlicer window
        wait_for(lambda: not other._maint_busy)
        self.assertEqual(len(self.notes), 1)                              # told once, in one window
        self.app.handle({"command": "maint_done", "printer_id": self.p_u1["id"], "task_id": tasks[0]["id"]})
        view = self.app._maint_view(self.p_u1)
        self.assertEqual((view["due"], view["tasks"][0]["text"]), (0, "due in 5 h / 30 d"))
        self.u1.print_seconds += 5 * 3600
        self.read(self.p_u1)
        self.assertEqual(len(self.notes), 2)                              # a new round is told again

    def test_cc2_hours_start_from_the_screen_figure_and_add_its_history(self):
        view = self.read(self.p_cc2)
        self.assertEqual((view["mode"], view["base_set"], view["can_printer"]), ("counted", False, False))
        tasks = [dict(t, interval_h=10) for t in view["tasks"]]
        view = self.save(self.p_cc2, mode="printer", base_h=1744.8, tasks=tasks)    # "printer" is refused for a CC2
        self.assertEqual(view["mode"], "counted")
        self.assertAlmostEqual(view["hours"], 1744.8)
        self.assertEqual(view["due"], 0)                                  # entering the figure makes nothing due
        base_at = view["base_at"]
        self.cc2.history.extend([{"task_id": "before", "task_name": "a.gcode", "begin_time": base_at - 7200, "end_time": base_at - 3600, "task_status": 1},
                                 {"task_id": "screen", "task_name": "b.gcode", "begin_time": base_at + 10, "end_time": base_at + 10 + 4 * 3600, "task_status": 1}])
        view = self.read(self.p_cc2)
        self.assertAlmostEqual(view["hours"], 1748.8)
        self.read(self.p_cc2)
        self.assertAlmostEqual(self.app._maint_view(self.p_cc2)["hours"], 1748.8)  # each print counted once
        self.assertEqual(self.notes, [])
        self.cc2.history.append({"task_id": "long", "task_name": "c.gcode", "begin_time": base_at + 20000, "end_time": base_at + 20000 + 7 * 3600, "task_status": 1})
        view = self.read(self.p_cc2)
        self.assertEqual(view["due"], 6)
        self.assertEqual(len(self.notes), 6)

    def test_a_task_switched_off_is_never_due_and_counts_afresh_when_back_on(self):
        now = 1_800_000_000.0
        self.assertEqual(core.maint_task_state({"interval_days": 1, "done_at": now - 9e6, "off": True}, 0, now)["text"], "off")
        old = [{"id": "t1", "name": "PEI", "interval_h": None, "interval_days": 90, "done_s": 5.0, "done_at": 7.0, "notified": 7.0, "off": True}]
        (back,) = core.clean_tasks([{"id": "t1", "name": "PEI", "interval_days": 90, "off": False}], old, 99.0, now=50.0)
        self.assertEqual((back["off"], back["done_s"], back["done_at"], back["notified"]), (False, 99.0, 50.0, None))
        view = self.read(self.p_u1)
        tasks = [dict(t, interval_h=5, off=(i == 0)) for i, t in enumerate(view["tasks"])]
        self.save(self.p_u1, mode="printer", tasks=tasks)
        self.u1.print_seconds += 6 * 3600
        view = self.read(self.p_u1)
        self.assertEqual((view["tasks"][0]["off"], view["tasks"][0]["text"], view["due"]), (True, "off", 5))
        self.assertNotIn(tasks[0]["name"], " ".join(text for _, text in self.notes))

    def test_tasks_are_shared_by_printers_of_one_model_but_done_stays_per_printer(self):
        cc2b = self.app.store.upsert({"name": "CC2-2", "kind": core.KIND_CC2, "address": "127.0.0.1:9", "model": "Centauri Carbon 2",
                                      "access_code": "x"})
        self.read(self.p_cc2)
        self.read(self.p_u1)
        self.app.maint.change(cc2b["id"], lambda e: dict(core.maint_entry(core.KIND_CC2), tasks=[
            dict(t, done_at=111.0, done_s=0.0) for t in core.default_tasks(core.KIND_CC2)]))
        view = self.app._maint_view(self.p_cc2)
        tasks = [dict(t, off=(t["name"] == "Clean the PEI plate")) for t in view["tasks"]] + [{"name": "Check the nozzle wipe", "interval_days": 14}]
        self.save(self.p_cc2, mode="counted", tasks=tasks)
        mine, other = self.app._maint_view(self.p_cc2), self.app._maint_view(cc2b)
        self.assertEqual([(t["id"], t["name"], t["off"]) for t in mine["tasks"]], [(t["id"], t["name"], t["off"]) for t in other["tasks"]])
        self.assertEqual(len(other["tasks"]), 7)
        self.assertEqual(other["tasks"][1]["done_at"], 111.0)              # its own done time is kept
        self.assertNotEqual(mine["tasks"][1]["done_at"], 111.0)
        self.assertNotIn("Check the nozzle wipe", [t["name"] for t in self.app._maint_view(self.p_u1)["tasks"]])
        cc2c = self.app.store.upsert({"name": "CC2-3", "kind": core.KIND_CC2, "address": "127.0.0.1:9", "model": "Centauri Carbon 2",
                                      "access_code": "x"})
        self.app.check_maintenance(force=True, only=cc2c["id"])           # a new printer takes its model's list
        wait_for(lambda: not self.app._maint_busy and self.app.maint.get(cc2c["id"]))
        self.assertEqual([t["name"] for t in self.app._maint_view(cc2c)["tasks"]], [t["name"] for t in mine["tasks"]])

    def test_each_printer_family_has_its_own_catalog_and_starting_list(self):
        fam = core.maint_family
        self.assertEqual([fam(core.KIND_MOONRAKER, "Snapmaker U1"), fam(core.KIND_MOONRAKER, "Voron 2.4"), fam(core.KIND_CC2, "x"),
                          fam(core.KIND_CC1, "x")], ["u1", "klipper", "cc2", "cc1"])
        self.assertNotIn("Clean the pogo pins", [t["name"] for t in core.default_tasks(core.KIND_MOONRAKER, model="Voron 2.4")])
        cc1 = core.default_tasks(core.KIND_CC1)
        self.assertEqual(([t["id"] for t in cc1], {t["interval_days"] for t in cc1}), (["t1", "t2", "t3", "t4", "t5"], {90}))
        u1 = [t["name"] for t in core.default_tasks(core.KIND_MOONRAKER, model="Snapmaker U1")]
        extra = [c["name"] for c in core.maint_catalog(core.KIND_MOONRAKER, "Snapmaker U1") if c["name"] not in u1]
        self.assertEqual((len(u1), len(extra)), (6, 3))                    # extras are offered, not switched on
        view = self.read(self.p_cc2)
        self.assertIn("Check the nozzle wiper and purge chute", [c["name"] for c in view["catalog"]])
        self.assertEqual(view["catalog"][0]["source"], "Elegoo Centauri Carbon 2 wiki")

    def test_a_removed_printer_drops_its_maintenance(self):
        self.read(self.p_u1)
        self.assertIsNotNone(self.app.maint.get(self.p_u1["id"]))
        self.app.handle({"command": "delete_printer", "id": self.p_u1["id"]})
        self.assertIsNone(self.app.maint.get(self.p_u1["id"]))

    def test_done_is_kept_in_the_history_with_date_and_print_hours(self):
        """0.6.0: each Done is listed (what, when, at how many print hours), newest first."""
        self.read(self.p_u1)
        task = self.app._maint_view(self.p_u1)["tasks"][0]
        self.app.handle({"command": "maint_done", "printer_id": self.p_u1["id"], "task_id": task["id"]})
        self.app.handle({"command": "maint_done", "printer_id": self.p_u1["id"], "task_id": "no-such-task"})
        view = self.app._maint_view(self.p_u1)
        self.assertEqual(len(view["history"]), 1)                    # an unknown task leaves nothing
        self.assertEqual(view["history"][0]["name"], task["name"])
        self.assertAlmostEqual(view["history"][0]["hours"], view["hours"])
        self.assertLess(abs(view["history"][0]["at"] - time.time()), 60)
        entry = self.app.maint.get(self.p_u1["id"])
        for _ in range(core.MAINT_HISTORY_MAX + 5):
            core.maint_log_done(entry, {"id": "t1", "name": "x"})
        self.assertEqual(len(entry["history"]), core.MAINT_HISTORY_MAX)

    def clear_bed(self, printer, ended, reason=None, file="part.gcode"):
        with self.app.lock:
            self.app.status[printer["id"]] = {"state": "idle", "needs_clearing": True, "ended": ended, "last_job_file": file}
        message = {"command": "bed_cleared", "id": printer["id"]}
        if reason is not None:
            message["reason"] = reason
        self.app.handle(message)
        return self.app._maint_view(printer)["results"]

    def test_a_stop_counts_against_the_printer_only_when_the_user_says_it_failed(self):
        """0.6.0: the printer reports a failed print and a stop by mistake the same way; Bed cleared asks."""
        p = self.p_cc2
        self.clear_bed(p, "finished")
        self.clear_bed(p, "finished", reason="failed")                # a finished print never has a reason
        self.clear_bed(p, "cancelled", reason="failed")
        self.clear_bed(p, "stopped", reason="operator")
        self.clear_bed(p, "cancelled", reason="other")
        self.clear_bed(p, "cancelled")                                 # not answered: not known
        self.clear_bed(p, "cancelled", reason="forged")                # junk from the panel: not known
        self.clear_bed(p, "error")                                     # the printer's own error: failed
        r = self.clear_bed(p, "")                                      # how it ended was not seen
        self.assertEqual({k: r[k] for k in ("finished", "failed", "operator", "other", "unknown")},
                         {"finished": 2, "failed": 2, "operator": 1, "other": 1, "unknown": 3})
        self.assertAlmostEqual(r["rate"], 0.5)
        self.assertEqual(self.app.maint.get(p["id"])["outcomes"][1]["reason"], None)
        # older than 30 days: no longer in the figures
        old = core.outcome_stats(self.app.maint.get(p["id"]), now=time.time() + 31 * 86400)
        self.assertEqual(old["finished"] + old["failed"] + old["unknown"], 0)
        self.assertIsNone(old["rate"])

    def test_the_reason_reaches_the_print_history_only_for_the_same_file(self):
        p = self.p_u1
        run_id = self.app.runs.start(p, "clip.gcode", item="clip")
        self.app.runs.end(p["id"], "cancelled", "clip.gcode")
        self.clear_bed(p, "cancelled", reason="operator", file="other.gcode")   # a print started at the printer
        self.assertNotIn("reason", self.app.runs.runs[-1])
        self.clear_bed(p, "cancelled", reason="operator", file="/usr/data/gcodes/clip.gcode")
        self.assertEqual(self.app.runs.runs[-1]["reason"], "operator")
        self.clear_bed(p, "cancelled", reason="failed", file="clip.gcode")     # told once: not changed later
        self.assertEqual(self.app.runs.runs[-1]["reason"], "operator")
        self.app.handle({"command": "runs"})
        totals = [x for x in self.posts if x.get("command") == "runs"][-1]["printers"][0]
        self.assertEqual((totals["failed"], totals["not_printer"]), (0, 1))
        self.assertEqual(self.app.runs.runs[-1]["id"], run_id)


def panel_html():
    """The panel exactly as OrcaSlicer gets it: from the bundle when testing the bundle, else the source file."""
    html = getattr(core, "PANEL_HTML", "")
    if not html:
        with open(os.path.join(HERE, "..", "src", "panel.html")) as handle:
            html = handle.read()
    return html


try:
    from playwright.sync_api import sync_playwright
except ImportError:          # the panel tests need Playwright with Chromium; install.sh insists on them
    sync_playwright = None


@unittest.skipIf(sync_playwright is None and not os.environ.get("FARM_SEND_REQUIRE_PANEL"),
                 "Playwright is not installed: the panel dialogs are not checked")
class PanelDialogTests(unittest.TestCase):
    """The panel's own JavaScript, run in Chromium against the real plugin's state with fake printers.

    The Python tests check what the printer is told; these check that the dialogs offer the choices
    and pass them on. 2026-12-05: 0.6.1's roll picker was built, then wiped by a later `options =`
    in the same dialog, and only a look in Orca showed it."""

    @classmethod
    def setUpClass(cls):
        if sync_playwright is None:
            raise AssertionError("FARM_SEND_REQUIRE_PANEL is set but Playwright is not installed")
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.addCleanup(self.folder.cleanup)
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.u1, self.cc2 = FakeMoonraker(snapmaker=True), FakeCC2()
        for fake in (self.u1, self.cc2):
            self.addCleanup(fake.close)
        self.posts = []
        self.app = FarmApp(self.folder.name, self.posts.append, default_name=lambda: "rail clip.stl")
        self.p_u1 = self.app.store.upsert({"name": "U1 #1", "kind": core.KIND_MOONRAKER, "address": self.u1.address,
                                           "model": "Snapmaker U1", "nozzle": 0.4})
        self.p_cc2 = self.app.store.upsert({"name": "CC1", "kind": core.KIND_CC2, "address": self.cc2.address,
                                            "model": "Centauri Carbon 2", "access_code": "abc123", "mqtt_port": self.cc2.mqtt_port})
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        # Orca's bridge: what the panel posts is kept, and the test hands it the plugin's messages.
        self.page.evaluate("window.__sent = []; window.orca = { postMessage: function (m) { window.__sent.push(m); },"
                                  " onMessage: function (cb) { window.__recv = cb; } }; 0")
        self.page.set_content("<!doctype html><html><body>" + panel_html() + "</body></html>")

    def tearDown(self):
        self.assertEqual(self.errors, [], "the panel threw")

    def _slice(self, gcode):
        path = write(self.tmp.name, ".1.0.gcode", gcode)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        job = self.app.jobs[-1]
        self.assertTrue(wait_for(lambda: job["ready"] or job["error"]))
        return job

    def _poll(self, printer):
        seen = lambda: len([post for post in self.posts if post.get("command") == "status" and post.get("id") == printer["id"]])
        before = seen()
        self.app.poll(force=True, only=printer["id"])
        self.assertTrue(wait_for(lambda: seen() > before))

    def _show_state(self):
        self.page.evaluate("s => window.__recv(s)", json.loads(json.dumps(self.app.snapshot())))

    def _sent(self, command):
        return [m for m in self.page.evaluate("window.__sent") if m.get("command") == command]

    def test_the_tasks_table_fits_a_narrow_panel_and_opens_a_printer_on_click(self):
        # 2026-12-31: a long task name pushed the Open button (the way to Done) out of a 340 px panel.
        self.page.set_viewport_size({"width": 340, "height": 900})
        long = "Deep clean the PEI plate with dish soap and warm water, then rinse"
        state = json.loads(json.dumps(self.app.snapshot()))
        state["maintenance"][self.p_u1["id"]] = {"hours": 710, "mode": "printer", "tasks": [
            {"id": "a", "name": "Check the belt tension", "soon": True, "left_days": 1.8, "text": "due in 1.8 d"},
            {"id": "b", "name": long, "soon": True, "left_days": 2.5, "text": "due in 2.5 d"},
            {"id": "c", "name": "Clean the pogo pins", "left_days": 92, "text": "due in 92 d"}]}
        state["maintenance"][self.p_cc2["id"]] = {"hours": 1956, "mode": "printer", "tasks": [
            {"id": "d", "name": "Grease the rails", "due": True, "left_days": -3, "text": "overdue by 3 d"},
            {"id": "e", "name": long, "due": True, "left_days": -1, "text": "overdue by 1 d"}]}
        self.page.evaluate("s => window.__recv(s)", state)
        self.page.click("button[data-tab='upkeep']")
        right = self.page.eval_on_selector("#maint", "e => e.getBoundingClientRect().right")
        cells = self.page.eval_on_selector_all("#maint td", "cs => cs.map(c => c.getBoundingClientRect().right)")
        self.assertTrue(cells and max(cells) <= right + 0.5, (max(cells), right))
        u1 = "#maint tr[data-maint='%s']" % self.p_u1["id"]
        cc2 = "#maint tr[data-maint='%s']" % self.p_cc2["id"]
        self.assertEqual(self.page.inner_text(u1 + " td:nth-child(3)"), "2 soon")
        self.assertEqual(self.page.inner_text(u1 + " td:nth-child(4)"), "in 1.8 d")
        self.assertEqual(self.page.inner_text(cc2 + " td:nth-child(3)"), "2 due")
        self.assertEqual(self.page.inner_text(cc2 + " td:nth-child(4)"), "3 d late")
        tip = self.page.get_attribute(u1, "title")
        self.assertIn("Check the belt tension (due in 1.8 d)", tip)
        self.assertIn(long, tip)
        self.assertNotIn("pogo", tip)
        self.page.click(u1)
        self.assertIn("U1 #1 maintenance", self.page.inner_text("#dialog"))
        self.assertEqual(len(self.page.query_selector_all("#dialog button[data-done]")), 3)
        self.page.keyboard.press("Escape")
        self.assertEqual(self.page.inner_text("#dialog"), "")

    def test_counted_hours_say_they_run_ahead_of_the_printer_screen(self):
        # 2027-01-01: both CC2s read ~15 h above their screens after 60 prints (heating and leveling counted).
        state = json.loads(json.dumps(self.app.snapshot()))
        state["maintenance"][self.p_cc2["id"]] = {"hours": 1500, "mode": "counted", "base_set": True, "base_h": 1400,
                                                  "base_at": time.time() - 86400, "counted_h": 100, "tasks": []}
        self.page.evaluate("s => window.__recv(s)", state)
        self.page.click("button[data-tab='upkeep']")
        self.page.click("#maint tr[data-maint='%s']" % self.p_cc2["id"])
        text = self.page.inner_text("#dialog")
        self.assertIn("printed since", text)
        self.assertIn("heating and leveling included", text)
        self.assertIn("Re-enter the screen's figure under Edit", text)

    def test_the_repeat_hints_show_and_show_it_opens_the_library(self):
        path = write(self.tmp.name, ".1.0.gcode", U1_GCODE)
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        self.assertTrue(wait_for(lambda: self.app.jobs[0]["ready"]))
        self.app.runs.runs += [{"id": "r%d" % age, "printer_id": self.p_u1["id"], "printer": "U1 #1", "file": "rail clip_20261201-000000.gcode",
                                "item": "rail clip", "started_at": time.time() - age * 3600, "result": "finished"} for age in (40, 20)]
        self.app.runs._save()
        self._show_state()
        self.assertIn("Sent 2 times before and not in the library", self.page.inner_text("#job"))
        self.app.handle({"command": "library_save", "job_id": self.app.jobs[0]["id"], "item": "Rail clips", "parts": 4})
        kept = self.app.library()[0]["md5"]
        path = write(self.tmp.name, ".1.0.gcode", U1_GCODE + "; again\n")
        self.app.on_slice_started(); self.app.on_gcode_exported(path, "")
        self.assertTrue(wait_for(lambda: self.app.jobs and all(j["ready"] and j.get("md5") not in (None, kept) for j in self.app.jobs)))
        self._show_state()
        text = self.page.inner_text("#job")
        self.assertIn("In the library as Rail clips", text)
        self.assertNotIn("Sent 2 times", text)
        self.page.click("[data-lib-show]")
        self.assertEqual(self.page.input_value("#lib-search"), "Rail clips")

    def test_cc2_card_dialog_offers_the_roll_and_sends_the_one_picked(self):
        self._slice(CC2_GCODE)                         # one filament: slot 2
        self._poll(self.p_cc2)
        self._show_state()
        self.page.click("[data-start='%s']" % self.p_cc2["id"])
        # Both the roll picker and the start options: the 0.6.1 bug kept only the options.
        self.assertEqual(self.page.locator("#dialog #c-roll-2").count(), 1)
        self.assertEqual(self.page.locator("#dialog #opt-level").count(), 1)
        self.assertEqual(self.page.input_value("#c-roll-2"), "")          # as sliced, preselected
        self.page.select_option("#c-roll-2", "3")
        self.assertEqual(self.page.input_value("#c-roll-2"), "3")         # kept through the redraw
        self.assertEqual(self.page.locator("#dialog #opt-level").count(), 1)
        self.page.click("#dlg-ok")
        (message,) = self._sent("send")
        self.assertEqual((message["rolls"], message["start"], message["printer_ids"]), ({"2": 3}, True, [self.p_cc2["id"]]))
        # The message as the panel sent it starts the print from roll 3.
        self.app.handle(message)
        self.assertTrue(wait_for(lambda: not self.app.sends.get(self.p_cc2["id"], {"active": True})["active"]))
        self.assertTrue(self.app.sends[self.p_cc2["id"]]["ok"], self.app.sends[self.p_cc2["id"]])
        self.assertEqual(self.cc2.start_requests[-1]["config"]["slot_map"], [{"t": 1, "canvas_id": 0, "tray_id": 2}])

    def test_clear_then_bring_back_from_the_panel(self):
        job = self._slice(U1_GCODE)
        self._show_state()
        self.page.click("[data-type-clear='%s']" % job["key"])
        self.page.click("#dlg-ok")
        (message,) = self._sent("clear_slices")
        self.app.handle(message)
        self._show_state()
        self.assertEqual(self.page.locator("[data-type-clear]").count(), 0)
        restore = self.page.locator("[data-type-restore='%s']" % job["key"])
        self.assertEqual(restore.inner_text(), "Restore")
        # It sits in the footer, where Clear was, and reads as a button before any hover.
        self.assertEqual(restore.evaluate("b => b.parentNode.querySelector('[data-type-presets]') !== null"), True)
        self.assertNotEqual(restore.evaluate("b => getComputedStyle(b).borderTopColor"), "rgba(0, 0, 0, 0)")
        restore.click(timeout=3000)
        (message,) = self._sent("restore_slices")
        self.app.handle(message)
        self.assertTrue(wait_for(lambda: any(j["ready"] for j in self.app.jobs)))
        self._show_state()
        self.assertEqual(self.page.locator("[data-type-restore]").count(), 0)
        self.assertEqual(self.page.locator("[data-type-clear='%s'].dz" % job["key"]).count(), 1)  # held again, Clear in red

    def test_each_plate_has_its_own_remove_when_there_are_several(self):
        path = write(self.tmp.name, ".1.0.gcode", U1_GCODE + "; 1\n")
        self.app.on_gcode_exported(path, "", 1)
        self.assertTrue(wait_for(lambda: self.app.jobs[0]["ready"]))
        self._show_state()
        self.assertEqual(self.page.locator("[data-plate-remove]").count(), 0)         # one plate: the footer Clear does it
        self.assertEqual(self.page.inner_text("[data-type-clear]"), "Clear")
        path = write(self.tmp.name, ".1.1.gcode", U1_GCODE + "; 2\n")
        self.app.on_gcode_exported(path, "", 2)
        self.assertTrue(wait_for(lambda: self.app.jobs[0]["ready"]))
        self._show_state()
        self.assertEqual(self.page.locator("[data-plate-remove]").count(), 2)
        self.assertEqual(self.page.inner_text("[data-type-clear]"), "Clear all (2)")
        first = self.page.locator("[data-plate-remove]").first
        self.assertEqual(first.get_attribute("aria-label"), "Remove Plate 1")
        first.click()
        (message,) = self._sent("remove_slice")
        self.app.handle(message)
        self._show_state()
        self.assertEqual(self.page.locator("[data-plate-remove]").count(), 0)
        # The keyboard lands on Restore, the only control left that undoes it.
        self.assertEqual(self.page.evaluate("document.activeElement.getAttribute('data-type-restore')"), "u1")
        self.assertEqual(self.page.inner_text("[data-type-restore]"), "Restore (1)")

    def test_upload_only_and_snapmaker_dialogs_offer_no_roll(self):
        self._slice(CC2_GCODE)
        self._slice(U1_GCODE)
        self._poll(self.p_cc2); self._poll(self.p_u1)
        self._show_state()
        self.page.click("[data-upload='%s']" % self.p_cc2["id"])           # upload only: nothing starts, no roll
        self.assertEqual(self.page.locator("#dialog select[data-roll-slot]").count(), 0)
        self.page.click("#dlg-cancel")
        self.page.click("[data-start='%s']" % self.p_u1["id"])
        self.assertEqual(self.page.locator("#dialog [id^=c-roll-]").count(), 0)     # a Snapmaker has toolheads, not rolls
        self.assertEqual(self.page.locator("#dialog #c-tool-2").count(), 1)
        self.assertEqual(self.page.locator("#dialog #opt-flow").count(), 1)
        self.page.click("#dlg-ok")
        (message,) = self._sent("send")
        self.assertEqual((message.get("rolls"), message.get("toolheads")), ({}, {}))

    def test_snapmaker_two_color_plate_gets_one_toolhead_choice_per_color(self):
        self._slice(U1_TWO_GCODE)
        self._poll(self.p_u1)
        self._show_state()
        self.page.click("[data-start='%s']" % self.p_u1["id"])
        self.assertEqual(self.page.locator("#dialog select[data-roll-slot]").count(), 2)
        self.page.select_option("#c-tool-1", "3")       # (the stand-in U1's toolhead 4 is empty)
        self.page.select_option("#c-tool-2", "1")       # white printed from toolhead 1, swapped
        self.assertTrue(self.page.is_enabled("#dlg-ok"))
        self.page.click("#dlg-ok")
        (message,) = self._sent("send")
        self.assertEqual(message["toolheads"], {"1": 3, "2": 1})
        self.app.handle(message)
        self.assertTrue(wait_for(lambda: not self.app.sends.get(self.p_u1["id"], {"active": True})["active"]))
        self.assertTrue(self.app.sends[self.p_u1["id"]]["ok"], self.app.sends[self.p_u1["id"]])
        self.assertEqual(self.u1.start_options[-1]["options"]["map_table"], [[0, 2], [1, 0], [2, 2], [3, 3]])

    def test_library_dialog_offers_the_roll_and_sends_the_one_picked(self):
        job = self._slice(CC2_GCODE)
        self.app.handle({"command": "library_save", "job_id": job["id"], "item": "Rail clip", "parts": 4})
        self._poll(self.p_cc2)
        self._show_state()
        self.page.click("[data-view='library']")
        (entry,) = self.app.library()
        self.page.click("[data-lib-send='%s']" % entry["id"])
        self.assertEqual(self.page.locator("#dialog #l-roll-2").count(), 1)
        self.page.select_option("#l-roll-2", "3")
        self.page.click("#dlg-ok")
        (message,) = self._sent("library_send")
        self.assertEqual((message["rolls"], message["id"]), ({"2": 3}, entry["id"]))

    def test_two_color_plate_gets_one_roll_choice_per_color(self):
        # 2026-12-05: black on roll 1 and white on roll 2, printed from rolls 3 and 4 instead.
        self._slice(CC2_TWO_GCODE)
        self._poll(self.p_cc2)
        self._show_state()
        self.page.click("[data-start='%s']" % self.p_cc2["id"])
        self.assertEqual(self.page.locator("#dialog select[data-roll-slot]").count(), 2)    # one per color, no more
        self.page.select_option("#c-roll-1", "3")
        self.page.select_option("#c-roll-2", "4")
        self.assertEqual((self.page.input_value("#c-roll-1"), self.page.input_value("#c-roll-2")), ("3", "4"))
        self.assertTrue(self.page.is_enabled("#dlg-ok"))       # moved rolls are the choice of color: no confirm
        self.page.click("#dlg-ok")
        (message,) = self._sent("send")
        self.assertEqual(message["rolls"], {"1": 3, "2": 4})
        self.app.handle(message)
        self.assertTrue(wait_for(lambda: not self.app.sends.get(self.p_cc2["id"], {"active": True})["active"]))
        self.assertTrue(self.app.sends[self.p_cc2["id"]]["ok"], self.app.sends[self.p_cc2["id"]])
        self.assertEqual(self.cc2.start_requests[-1]["config"]["slot_map"],
                         [{"t": 0, "canvas_id": 0, "tray_id": 2}, {"t": 1, "canvas_id": 0, "tray_id": 3}])

    def test_more_colors_than_rolls_needs_a_roll_for_each_extra_one(self):
        self._slice(CC2_FIVE_GCODE)
        self._poll(self.p_cc2)
        self._show_state()
        self.page.click("[data-start='%s']" % self.p_cc2["id"])
        self.assertEqual(self.page.locator("#dialog select[data-roll-slot]").count(), 5)
        self.assertEqual(self.page.locator("#c-roll-5 option").count(), 5)      # Pick a roll + the printer's 4 rolls
        self.assertFalse(self.page.is_enabled("#dlg-ok"))                       # filament 5 has no roll yet
        self.page.select_option("#c-roll-5", "1")                               # black again: shares roll 1
        self.assertTrue(self.page.is_enabled("#dlg-ok"))
        self.page.click("#dlg-ok")
        (message,) = self._sent("send")
        self.assertEqual(message["rolls"], {"5": 1})


    def test_a_pause_shows_as_an_orange_band_and_show_printer_opens_its_card(self):
        self.u1.state = "printing"
        self._poll(self.p_u1)
        self.u1.state, self.u1.exception = "paused", {"id": 523, "index": 0, "code": 0, "message": "runout", "level": 2}
        self._poll(self.p_u1)
        self.page.evaluate("window.__recv({command: 'focus', id: 'nobody'})")          # an unknown printer: nothing breaks
        self._show_state()
        band = self.page.locator("[data-card='%s'] .alert.lv-pause" % self.p_u1["id"])
        self.assertEqual(band.count(), 1)
        self.assertIn("Paused", band.inner_text())
        self.assertIn("Load filament, then resume on the printer.", band.inner_text())
        self.page.click("[data-tab='upkeep']")
        self.page.evaluate("m => window.__recv(m)", {"command": "focus", "id": self.p_u1["id"]})
        self.assertTrue(self.page.locator("#tab-printers").is_visible())               # back on the Printers tab
        self.assertEqual(self.page.locator("[data-card='%s'].flash" % self.p_u1["id"]).count(), 1)

    def test_history_dialog_lists_and_filters_what_happened(self):
        self.u1.state = "printing"
        self._poll(self.p_u1)
        self.u1.state = "paused"
        self._poll(self.p_u1)
        self.u1.state = "printing"
        self._poll(self.p_u1)
        self._show_state()
        self.page.click("#btn-history")
        self.assertEqual(len(self._sent("history")), 1)
        self.app.handle({"command": "history"})
        shown = [post for post in self.posts if post.get("command") == "history"][-1]
        self.page.evaluate("m => window.__recv(m)", json.loads(json.dumps(shown)))
        self.assertEqual(self.page.locator("#btn-history").inner_text(), "Event log")    # not "History": too close to Print history
        self.assertEqual(self.page.locator("#dialog h4").first.inner_text(), "Event log")
        self.assertEqual(self.page.locator("#dialog .hist-row").count(), 2)
        self.assertIn("paused", self.page.locator("#dialog").inner_text())
        self.page.select_option("#h-only", "alerts")
        self.assertEqual(self.page.locator("#dialog .hist-row").count(), 1)
        self.page.click("#h-close")

    def test_a_long_popup_closes_from_the_x_at_the_top_and_with_escape(self):
        rows = [{"at": 1765700000 + i, "printer": "U1-1", "kind": "finished", "when": "12-14 10:00",
                 "level": "info", "text": "Finished part %d" % i, "part": "part %d" % i} for i in range(200)]
        message = {"command": "history", "events": rows, "printers": ["U1-1"]}
        self.page.evaluate("m => window.__recv(m)", message)
        self.assertEqual(self.page.locator("#dialog .hist-row").count(), 200)
        self.page.evaluate("document.getElementById('dlg-body').scrollTop = 1e9")   # scrolled to the bottom
        box, view = self.page.locator("#dlg-x").bounding_box(), self.page.locator("#dialog").bounding_box()
        self.assertLess(box["y"], view["y"] + 20)                                     # the × is still at the top
        self.page.click("#dlg-x")
        self.assertFalse(self.page.locator("#overlay").is_visible())
        self.page.evaluate("m => window.__recv(m)", message)
        self.page.keyboard.press("Escape")
        self.assertFalse(self.page.locator("#overlay").is_visible())
        self.page.evaluate("m => window.__recv(m)", {"command": "runs", "rows": [], "totals": {}})
        self.assertEqual(self.page.locator("#dlg-x").count(), 1)                      # Print history has it too
        self.page.click("#dlg-x")
        self.assertFalse(self.page.locator("#overlay").is_visible())

if __name__ == "__main__":
    unittest.main(verbosity=1)
