"""Regressões do launcher. Não grava no catálogo real nem abre jogos ou lojas."""
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

from core import controller, game_focus, games, store
from core.fullscreen import FullscreenGuard
from core.libraries import LibraryService
from core.retrobat import RetroBatService
from core.settings import AppSettings
from main import Api


class CatalogTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        for mod, key, value in [(store, "BASE", self.base), (games, "LIBRARY", self.base / "library")]:
            p = patch.object(mod, key, value)
            p.start()
            self.addCleanup(p.stop)
        self.gs = games.GameService(mounted=lambda: [])
        self.exe = self.base / "re4.exe"
        self.rom = self.base / "re4.iso"
        self.exe.touch()
        self.rom.touch()
        self.pc = dict(name="Resident Evil 4", exe_path=str(self.exe), platform="PC")

    def test_same_title_independent_art_rename_and_reload(self):
        ids = []
        for i in range(2):
            art = self.base / f"cover{i}.png"
            Image.new("RGB", (10, 14), (i, 0, 0)).save(art)
            form = dict(self.pc, cover=str(art))
            if i:
                self.gs.emulators["ps2"] = dict(name="PCSX2", executable=str(self.exe))
                form.update(launch_type="emulator", emulator_id="ps2", rom_path=str(self.rom), platform="PS2")
            ok, msg, gid = self.gs.save_game(form)
            self.assertTrue(ok, msg)
            ids.append(gid)
        self.assertNotEqual(*ids)
        for i, gid in enumerate(ids):
            with Image.open(store.resolve(self.gs.catalog[gid]["cover"])) as cover:
                self.assertEqual(cover.getpixel((0, 0))[0], i)
        form = self.gs.get_form(ids[1])["form"]
        for title in ("Outro nome", self.pc["name"]):
            form["name"] = title
            self.assertEqual(self.gs.save_game(form, ids[1]), (True, "", ids[1]))
        gs = games.GameService(mounted=lambda: [])
        gs.emulators = self.gs.emulators
        rows = gs.list_ui()
        self.assertEqual([g["n"] for g in rows], [self.pc["name"]] * 2)
        self.assertEqual({g["platform"] for g in rows}, {"PC", "PS2"})
        gs.delete_game(ids[1])
        self.assertIn(ids[0], gs.catalog)
        self.assertTrue(store.resolve(gs.catalog[ids[0]]["cover"]).is_file())

    def test_store_and_retrobat(self):
        libs = LibraryService(self.gs)
        libs.retrobat = Mock()
        pc = dict(name=self.pc["name"], store="steam", store_id="123", launch_type="uri",
                  launch_uri="steam://rungameid/123", install_path=str(self.base), exe_path="")
        ps2 = dict(name=self.pc["name"], store="retrobat", store_id="ps2:re4", launch_type="retrobat",
                   rom_path=str(self.rom), install_path="", exe_path="", rb_system="ps2", rb_system_name="PS2")
        self.assertEqual(libs.import_items([pc, ps2]), (2, 0))
        self.assertEqual(libs.import_items([pc, ps2]), (0, 2))
        self.assertNotEqual(pc["catalog_id"], ps2["catalog_id"])
        self.assertEqual([g["name"] for g in self.gs.catalog.values()], [pc["name"]] * 2)
        started = Mock()
        with patch.object(os, "startfile", create=True) as start:
            self.assertTrue(self.gs.launch(pc["catalog_id"], started=started)[0])
            start.assert_called_once_with(pc["launch_uri"])
            started.assert_called_once_with(None, str(self.base))
            started.reset_mock()
            self.gs.catalog[pc["catalog_id"]].update(owned=True, install_uri="steam://install/123")
            self.assertTrue(self.gs.launch(pc["catalog_id"], started=started)[0])
            started.assert_not_called()

    def test_roms_and_discs(self):
        self.gs.save_game(self.pc)
        self.gs.emulators["ps2"] = {"name": "PCSX2"}
        self.assertEqual(self.gs.import_roms("ps2", [dict(name=self.pc["name"], path=str(self.rom))]), (1, 0))
        for i in (1, 2):
            key, title, status, _ = self.gs.import_disc(dict(name=self.pc["name"], system="ps2",
                                                           serial=f"SLUS-1234{i}", vserial=i, label=f"GAME{i}"))
            self.assertEqual(status, "new")
            self.assertEqual(title, self.pc["name"])
        self.assertEqual(len(self.gs.catalog), 4)
        self.assertEqual({g["name"] for g in self.gs.catalog.values()}, {title})

    def test_preferences_survive_restart(self):
        api = Api(self.gs, Mock(), app=AppSettings())
        api._rb = Mock()
        api.libraries_show_owned(False)
        api._app.set("sfx_vol", 80)
        api._app = AppSettings()
        self.assertIs(api.get_app_state()["show_owned"], False)
        api.libraries_show_owned(True)
        self.assertIs(AppSettings().get("show_owned"), True)

    def test_launch_preserves_achievements(self):
        rb = RetroBatService(AppSettings())
        rb.root = Mock(return_value=self.base)
        rb.system = Mock(return_value={"name": "ps2"})
        rb.command = Mock(return_value=["emulatorLauncher.exe"])
        rb.on_launch, started, popen = Mock(), Mock(), Mock()
        self.assertTrue(rb.launch("ps2", str(self.rom), started=started, popen=popen)[0])
        rb.on_launch.assert_called_once_with("ps2", str(self.rom), popen.return_value)
        started.assert_called_once_with(popen.return_value)

    def test_direct_and_failed_launch(self):
        gid = self.gs.save_game(self.pc)[2]
        started = Mock()
        with patch("core.games.subprocess.Popen") as popen:
            self.assertTrue(self.gs.launch(gid, started=started)[0])
            started.assert_called_once_with(popen.return_value, str(self.base))
            started.reset_mock()
            popen.side_effect = OSError("indisponível")
            self.assertFalse(self.gs.launch(gid, started=started)[0])
            started.assert_not_called()


class ConsoleTest(unittest.TestCase):
    def test_xinput_four_slots_and_no_mixing(self):
        buttons = [controller.START, controller.BACK, 0x30, 0x30]

        def read(index, state):
            if buttons[index] is None:
                return 1167
            state._obj.Gamepad.wButtons = buttons[index]
            return 0

        dll = SimpleNamespace(XInputGetState=read)
        self.assertEqual(controller.combo_slots(dll), {2, 3})
        buttons[:] = [None, 0x30, 0, None]
        self.assertEqual(controller.combo_slots(dll), {1})

    @unittest.skipUnless(os.name == "nt", "Win32")
    def test_boot_focus_stops_at_another_app_or_launch(self):
        guard = FullscreenGuard(None, lambda: True)
        guard.hwnd = Mock(return_value=11)
        guard.front = Mock(return_value=True)
        with patch("core.fullscreen.threading.Thread") as worker, \
                patch.object(game_focus.gui, "GetForegroundWindow", return_value=99), \
                patch.object(game_focus, "foreground_app", side_effect=["anyfse.exe", "editor.exe"]), \
                patch.object(guard.stop_boot, "wait", return_value=False):
            guard.boot_focus()
            run = worker.call_args.kwargs["target"]
            run()
            self.assertEqual(guard.front.call_count, 2)
            guard.stop_boot.set()
            run()
            self.assertEqual(guard.front.call_count, 2)

    @unittest.skipUnless(os.name == "nt", "Win32")
    def test_do_not_take_focus_from_an_unrelated_program(self):
        guard = Mock()
        guard.hwnd.return_value = 11
        focus = game_focus.GameFocus(guard)
        cancel = Mock()
        cancel.wait.return_value = False
        cancel.is_set.return_value = False
        with patch.object(game_focus, "_windows", return_value={12: 123}), \
                patch.object(game_focus.gui, "GetForegroundWindow", return_value=15), \
                patch.object(game_focus, "foreground_app", return_value="editor.exe"), \
                patch.object(game_focus, "activate") as activate:
            focus._watch(cancel, {}, 123, "")
            activate.assert_not_called()
            guard.front.assert_not_called()

    def test_only_new_game_window(self):
        paths = {1: r"d:\games\re4\old.exe", 2: r"d:\games\re4demo\other.exe",
                 3: r"d:\games\re4\steam.exe", 4: r"d:\games\re4\bin\game.exe"}
        windows = {11: 1, 12: 2, 13: 3, 14: 4}
        before = {11: 1}
        self.assertEqual(game_focus._target(windows, before, None, "D:/Games/RE4", paths.get), 14)
        self.assertIsNone(game_focus._target(windows, before, None, "D:/", paths.get))
        self.assertEqual(game_focus._target(windows, before, 2, ""), 12)
        self.assertIsNone(game_focus._target(windows, before, None, "", paths.get))

    @unittest.skipUnless(os.name == "nt", "Win32")
    def test_console_handoff_and_return(self):
        guard = Mock()
        guard.hwnd.return_value = 11
        guard.is_full.return_value = True
        focus = game_focus.GameFocus(guard)
        cancel = Mock()
        cancel.wait.return_value = False
        cancel.is_set.return_value = False
        with patch.object(game_focus, "_windows", side_effect=[{12: 123}, {}]), \
                patch.object(game_focus.gui, "GetForegroundWindow", side_effect=[11, 12, 12, 13]), \
                patch.object(game_focus.gui, "IsWindow", return_value=False), \
                patch.object(game_focus, "foreground_app", return_value="explorer.exe"), \
                patch.object(game_focus, "activate") as activate:
            focus._watch(cancel, {}, 123, "")
            activate.assert_called_once_with(12)
            guard.front.assert_called_once()
            cancelled = threading.Event()
            cancelled.set()
            focus._watch(cancelled, {}, 123, "")
            activate.assert_called_once()

