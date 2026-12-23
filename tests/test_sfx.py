"""Instalação limpa, pacote parcial e troca de sons sem depender de áudio real."""
import os
import sys
import tempfile
import unittest
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.sfx import SfxService, SYSTEM_SOUNDS
from core.wavplayer import _read


class TestSfx(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.user = root / "usuario" / "SFX"
        self.app = root / "app" / "SFX"
        self.bundled = root / "assets" / "console-audio"
        self.media = root / "Media"
        self.media.mkdir()
        for sounds in SYSTEM_SOUNDS.values():
            (self.media / (sounds[0] + ".wav")).write_bytes(b"x" * 50)

    def service(self):
        return SfxService([self.user, self.app], {}, self.bundled, self.media)

    def test_clean_install(self):
        s = self.service()
        self.assertEqual(len(s.sounds()), 9)
        self.assertTrue(all(item["source"] == "Windows" for item in s.status()["sounds"]))
        self.assertEqual(s.status()["folder"], str(self.user))
        self.assertFalse(self.user.exists())

    def test_user_overrides_by_action(self):
        for d in (self.app, self.user, self.bundled):
            d.mkdir(parents=True)
        package = self.bundled / "move.wav"
        local = self.app / "move.mp3"
        custom = self.user / "17. Focus Move Psfx Focus Move.mp3"
        for f in (package, local, custom):
            f.write_bytes(b"x")
        s = self.service()
        self.assertEqual(s.sounds()["move"], custom)
        self.assertEqual(s.sounds()["intro"].parent, self.media)
        custom.unlink()
        self.assertEqual(s.sounds()["move"], local)
        local.unlink()
        self.assertEqual(s.sounds()["move"], package)
        package.unlink()
        self.assertEqual(s.sounds()["move"].parent, self.media)

    def test_missing_sound(self):
        (self.media / "Windows Unlock.wav").unlink()
        self.assertEqual(self.service().sounds()["intro"].name, "Windows Startup.wav")

    def test_no_windows_pack(self):
        s = SfxService([self.user], {}, media=False)
        self.assertEqual(s.sounds(), {})
        self.assertFalse(s.play("intro"))

    def test_disabled(self):
        s = self.service()
        s.settings.update(sfx_on=False, ach_sound=False)
        self.assertFalse(s.play("move"))
        self.assertFalse(s.play("trophy"))
        self.assertIsNone(s._thread)

    def test_volume(self):
        path = str(self.media / "volume.wav")
        with wave.open(path, "wb") as wav:
            wav.setparams((1, 2, 44100, 0, "NONE", ""))
            wav.writeframes(b"\x80\x00\x80\xff")
        self.assertEqual(_read(path, 50)[1].raw, b"\x40\x00\xc0\xff")
        self.assertEqual(_read(path, 0)[1].raw, bytes(4))

    @unittest.skipUnless(os.name == "nt", "Windows")
    def test_local_sounds(self):
        s = SfxService([self.user], {})
        if not s.sounds():
            self.skipTest("Windows sem o pacote de mídia")
        for path in s.sounds().values():
            self.assertIsNotNone(_read(str(path), 80))


if __name__ == "__main__":
    unittest.main()
