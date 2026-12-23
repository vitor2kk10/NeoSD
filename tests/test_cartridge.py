"""Testes Windows do assistente. Tudo, inclusive a Lixeira simulada, fica em uma pasta temporária."""
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from unittest.mock import patch
from PIL import Image
from core import sd, games, store, cartridge
from core.scraper import ScraperService
from core.cartridge import CartridgeSetup, RESERVED
from main import Api

class Tests(unittest.TestCase):

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        base = Path(t.name)
        self.root = root = base / 'Jogo & Cia'
        self.target = target = base / 'sd'
        self.bin = base / 'lixeira'
        target.mkdir()
        (root / 'vazia').mkdir(parents=True)
        (root / 'bin').mkdir()
        (root / 'bin' / 'Ação 100%!.exe').write_bytes(b'fake game')
        (root / 'dados').write_bytes(b'x' * 2000000)
        (root / 'uninstall.exe').write_bytes(b'placeholder')
        self.img = base / 'capa.png'
        Image.new('RGB', (42, 60), 'red').save(self.img)
        for mod, key, value in [(store, 'BASE', base), (games, 'LIBRARY', base / 'library')]:
            swap = patch.object(mod, key, value)
            swap.start()
            self.addCleanup(swap.stop)
        self.games = games.GameService()
        self.card = dict(drive=str(target), serial=41, free=9999999999, fs='exFAT')

        def media():
            return [dict(**self.card, taken=next((p.name for p in target.iterdir() if p.name in RESERVED), ''))]
        self.sc = ScraperService(self.games)
        self.api = Api(self.games, self.sc)
        self.api._setup = self.w = CartridgeSetup(self.games, self.sc, media, lambda p: bool(p.rename(self.bin)))
        i = self.api.sd_inspect(str(root))
        self.assertTrue(i['ok'], i)
        self.assertEqual(i['exes'][0], 'bin\\Ação 100%!.exe')
        self.d = dict(**self.card, exe=i['exes'][0], token=i['token'], name='Jogo Novo', description='Sinopse ação', cover=str(self.img), move=True)

    def run_job(self):
        with patch('core.sd.volume_serial', return_value=41):
            self.assertTrue(self.api.sd_create(self.d)['ok'])
            for i in range(200):
                s = self.api.sd_status()
                if not s['busy']:
                    return s
                time.sleep(0.025)
            self.fail('timeout')

    def failSafe(self):
        s = self.run_job()
        self.assertFalse(s['ok'], s)
        self.assertTrue(self.root.exists())
        self.assertFalse((self.target / 'game.bat').exists())

    def test_move(self):
        (self.target / 'manter.txt').write_text('original')
        r = self.run_job()
        self.assertTrue(r.get('moved'), r)
        self.assertEqual((self.target / 'manter.txt').read_text(), 'original')
        self.assertTrue((self.target / 'gamedata' / 'vazia').is_dir())
        self.assertFalse(self.root.exists())
        self.assertEqual((self.target / 'gamedata' / 'dados').read_bytes(), (self.bin / 'dados').read_bytes())
        cart = sd.read_cartridge(str(self.target))
        self.assertEqual(cart['description'], self.d['description'])
        with Image.open(cart['icon']) as icon:
            self.assertEqual(icon.size, (256, 256))
        with Image.open(cart['cover']) as cover:
            self.assertEqual(cover.format, 'JPEG')
        bat = Path(cart['exe']).read_text('utf8')
        self.assertIn('%~dp0gamedata\\bin', bat)
        self.assertIn('Ação 100%%!.exe', bat)
        self.assertEqual(self.games.catalog['Jogo Novo']['sd_serial'], 41)

    def test_copy_and_collision(self):
        self.games.catalog['Jogo Novo'] = {'source': 'local', 'launch_type': 'uri', 'store': 'steam'}
        self.d['move'] = False
        r = self.run_job()
        self.assertTrue(r['ok'], r)
        self.assertTrue(self.root.is_dir())
        self.assertEqual(self.games.catalog['Jogo Novo']['source'], 'local')
        self.assertEqual(self.games.catalog['Jogo Novo (SD)']['sd_serial'], 41)
        with patch('core.sd.volume_serial', return_value=41):
            self.games.import_cartridge(sd.read_cartridge(str(self.target)))
        self.assertEqual(len(self.games.catalog), 2)

    def test_online(self):

        class Fake:

            def download(_, url):
                return self.img.read_bytes()
        self.sc._http = Fake()
        self.d.update(cover='https://example.com', online=True)
        self.assertTrue(self.run_job()['ok'])

    def test_space(self):
        self.card.update(free=1)
        self.failSafe()

    def test_changed(self):
        (self.root / 'extra').write_text('new')
        self.failSafe()

    def test_taken(self):
        (self.target / 'cover.jpg').write_text('old')
        self.failSafe()
        self.assertEqual((self.target / 'cover.jpg').read_text(), 'old')

    def test_replaced(self):
        self.card.update(serial=88)
        self.failSafe()

    def test_invalid_exe(self):
        self.d.update(exe='..\\bad.exe')
        self.failSafe()

    def test_cancel(self):
        transfer = self.w._transfer

        def stop(*args):
            self.api.sd_cancel()
            transfer(*args)
        self.w._transfer = stop
        self.failSafe()
        self.assertFalse(list(self.target.iterdir()))

    def test_corruption(self):
        original = Path.open

        def changed(path, mode='r', *args, **kw):
            if path.name == 'dados' and mode == 'rb' and path.is_relative_to(self.target):
                with original(path, 'r+b') as f:
                    f.write(b'!')
            return original(path, mode, *args, **kw)
        with patch.object(Path, 'open', changed):
            result = self.run_job()
        self.assertIn('não passou na verificação', result['msg'])
        self.assertFalse(list(self.target.iterdir()))
        self.assertTrue(self.root.is_dir())

    def test_write_error(self):
        with patch('os.fsync', side_effect=OSError('falha')):
            self.failSafe()
        self.assertFalse(list(self.target.iterdir()))

    def test_partial(self):
        rename = Path.rename

        def broken(p, d):
            if p.name == 'game.bat':
                raise PermissionError('fail')
            return rename(p, d)
        with patch.object(Path, 'rename', broken):
            self.failSafe()
        self.assertFalse(list(self.target.iterdir()))

    def test_recycle_refused(self):
        self.w.recycle = lambda p: False
        r = self.run_job()
        self.assertTrue(r['ok'] and (not r['moved']))
        self.assertTrue(self.root.exists())

    def test_move_registered(self):
        self.games.catalog['Antes'] = dict(name='Antes', source='local', exe_path=str(self.root / self.d['exe']))
        r = self.run_job()
        self.assertTrue(r['ok'])
        self.assertEqual(self.games.catalog['Antes']['source'], 'sd')
        self.assertEqual(self.games.catalog['Antes']['name'], 'Jogo Novo')

    def test_bad_cover(self):
        self.img.write_bytes(b'bad')
        self.failSafe()

    def test_batch(self):
        exe = Path('bin & Ação 100%!') / 'Jogo %abc%!.bat'
        fake = self.target / 'gamedata' / exe
        fake.parent.mkdir(parents=True)
        fake.write_bytes(b'@echo ok>teste.txt\r\n')
        (self.target / 'game.bat').write_bytes(cartridge._bat(exe))
        subprocess.run(['cmd.exe', '/d', '/c', 'game.bat'], cwd=self.target, check=True, timeout=8)
        self.assertEqual((fake.parent / 'teste.txt').read_text().strip(), 'ok')

    def test_scraper(self):

        class Fake:

            def json(_, method, url, params):
                if 'storesearch' in url:
                    return {'items': [{'id': 123}]}
                return {'123': {'success': True, 'data': {'name': 'Exemplo', 'short_description': 'Teste'}}}
        self.sc._http = Fake()
        r = self.api.sd_search('Exemplo')
        self.assertTrue(r['ok'], r)
        details = self.api.sd_details(r['items'][0])
        self.assertEqual(details['description'], 'Teste')
        self.assertIn('123/', details['covers'][0]['url'])
        self.assertFalse(self.games.catalog)

    def test_fat32(self):
        self.card.update(fs='FAT32')
        rel = next(iter(self.w.plan[2]))
        self.w.plan[2][rel] = (2 ** 32, 0, 0)
        self.assertIn('4 GB', self.run_job()['msg'])
        self.assertTrue(self.root.exists())

    def test_different_letter(self):
        self.d['move'] = False
        self.assertTrue(self.run_job()['ok'])
        other = self.target.rename(self.target.with_name('other'))
        mounted = [dict(drive=str(other), serial=41, name=self.d['name'])]
        game = self.games.catalog[self.d['name']]
        # Na simulação uma pasta temporária faz o papel da raiz do cartão.
        game['exe_path'] = 'F:\\game.bat'
        self.assertEqual(self.games._paths(game, mounted)['exe'], str(other / 'game.bat'))
        self.assertIsNone(self.games._paths(game, []))
if __name__ == '__main__':
    unittest.main()
