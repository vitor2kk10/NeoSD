"""Efeitos sonoros do modo console.

Sons personalizados na pasta SFX do usuário ou ao lado do executável têm prioridade.
O pacote público pode incluir efeitos próprios em assets/console-audio. Para cada
ação ainda sem arquivo, usamos um WAV instalado pelo Windows, sem redistribuí-lo.

O controle não conta como clique no WebView2. Reproduzimos no Python com waveOut
para PCM e com MCI para os arquivos comprimidos.
"""
import ctypes
import logging
import os
import queue
import re
import threading
from pathlib import Path

log = logging.getLogger("neosd.sfx")
EXTS = (".mp3", ".wav", ".wma")
# ordem importa: o primeiro padrão que bater leva o arquivo ("open home" antes de "enter"/"ok" etc.)
KEYS = (
    ("intro", ("open home", "home", "intro", "startup", "boot", "abertura")),
    ("trophy", ("trophy", "achievement", "conquista", "trofeu", "troféu")),
    ("move", ("focus move", "move", "cursor", "naveg")),
    ("tab", ("change pan", "panel", "tab", "aba")),
    ("backspace", ("backspace", "delete", "apagar")),  # antes de "back", que está dentro de "backspace"
    ("back", ("cancel", "back", "voltar")),
    ("confirm", ("yes", "confirm", "jogar")),
    ("enter", ("enter", "select", "ok")),
    ("error", ("error", "erro")),
)
POOL = {"move": 6, "tab": 3, "enter": 3, "back": 3, "confirm": 2, "error": 3, "backspace": 4, "intro": 1, "trophy": 2}
NAMES = {"intro": "Abrir o modo console", "trophy": "Conquista", "move": "Mover o foco", "tab": "Trocar de aba",
         "back": "Voltar / cancelar", "confirm": "Confirmar / jogar", "enter": "Abrir / selecionar",
         "backspace": "Apagar no teclado", "error": "Erro"}


# Seleção explícita: o restante de Windows/Media inclui alarmes e toques longos.
# Só consulta essa lista no início. Algumas instalações têm um tema reduzido.
SYSTEM_SOUNDS = {
    "intro": ("Windows Unlock", "Windows Startup"),
    "trophy": ("Windows Proximity Notification", "chimes"),
    "move": ("Windows Navigation Start", "Windows Menu Command"),
    "tab": ("Windows Information Bar", "Windows Menu Command"),
    "enter": ("Windows Startup", "Windows Default"),
    "back": ("Windows Recycle", "Windows Minimize"),
    "backspace": ("Windows Menu Command", "Windows Navigation Start"),
    "error": ("Windows Pop-up Blocked", "Windows Error"),
    "confirm": ("Windows Hardware Insert", "Windows Ding"),
}


def system_sounds(media):
    sounds = {}
    if media:
        for key, names in SYSTEM_SOUNDS.items():
            for name in (*names, "Windows Default", "ding"):
                path = Path(media) / (name + ".wav")
                try:
                    if path.is_file() and path.stat().st_size > 44:
                        sounds[key] = path
                        break
                except OSError:
                    continue
    return sounds


def _norm(stem):
    s = re.sub(r"^\s*\d+[\s.\-_]*", "", stem.lower())  # "17. Focus Move" -> "focus move"
    return re.sub(r"[\s_\-]+", " ", s).strip()


def match(files):
    """{chave: caminho} a partir de uma lista de arquivos de som."""
    out, rest = {}, []
    for f in files:
        n = _norm(Path(f).stem)
        if n in dict(KEYS) and n not in out:  # nome exato da chave ("move.mp3")
            out[n] = f
        else:
            rest.append((n, f))
    for key, pats in KEYS:
        if key in out:
            continue
        for n, f in rest:
            if f not in out.values() and any(p in n for p in pats):
                out[key] = f
                break
    return out


class SfxService:
    def __init__(self, folders, settings, bundled=None, media=None):
        self.folders = list(dict.fromkeys(Path(f) for f in folders))
        self.bundled = Path(bundled) if bundled else None
        if media is None and os.name == "nt" and os.environ.get("SystemRoot"):
            media = Path(os.environ["SystemRoot"]) / "Media"
        self._system = system_sounds(media)
        self.settings = settings
        self._map, self._sig = {}, None
        self._q = queue.Queue()
        self._thread = None
        self._lock = threading.Lock()

    # ---------- arquivos ----------
    def sounds(self):
        # Resolver por pasta preserva um "17. Focus Move.mp3" personalizado mesmo
        # quando a instalação traz um "move.wav" com o nome exato.
        with self._lock:
            groups, sig = [], []
            for folder in [*self.folders, self.bundled]:
                if not folder:
                    continue
                files = []
                try:
                    for f in sorted(folder.iterdir()):
                        if f.suffix.lower() in EXTS and f.is_file():
                            st = f.stat()
                            if st.st_size:
                                files.append(f)
                                sig.append((f, st.st_mtime_ns, st.st_size))
                except FileNotFoundError:
                    pass
                except OSError:
                    log.debug("Pasta de sons indisponível: %s", folder)
                groups.append(files)
            if sig != self._sig:
                resolved = dict(self._system)
                for files in reversed(groups):
                    resolved.update(match(files))
                self._sig, self._map = sig, resolved
                log.info("sons: %s", {k: v.name for k, v in resolved.items()})
            return self._map

    def _origin(self, key, path):
        if path is None:
            return ""
        if path == self._system.get(key):
            return "Windows"
        if path.parent == self.bundled:
            return "NeoSD"
        return "Personalizado"

    def status(self):
        m = self.sounds()
        return {"enabled": bool(self.settings.get("sfx_on", True)), "volume": int(self.settings.get("sfx_vol", 80)),
                "intro": bool(self.settings.get("console_intro", True)),
                "folder": str(self.folders[0]) if self.folders else "",
                "sounds": [{"key": k, "name": NAMES[k], "file": m[k].name if k in m else "",
                            "source": self._origin(k, m.get(k))} for k, _ in KEYS]}

    def has(self, key):
        return key in self.sounds()

    # ---------- tocar ----------
    def _ensure_thread(self):
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, daemon=True, name="sfx")
                self._thread.start()

    def play(self, key):
        """Toca na thread de áudio. Conquista segue a opção 'Som do aviso'; o resto, 'Sons do modo console'."""
        if os.name != "nt":
            return False
        on = self.settings.get("ach_sound", True) if key == "trophy" else self.settings.get("sfx_on", True)
        path = self.sounds().get(key)
        if not on or not path:
            return False
        self._ensure_thread()
        self._q.put(("play", key, str(path)))
        return True

    def preload(self):
        """Abre os tocadores dos sons de navegação antes do primeiro uso (o primeiro 'open' do MCI é lento)."""
        if os.name == "nt" and self.settings.get("sfx_on", True):
            sounds = self.sounds()
            for key in ("move", "tab", "enter", "back", "confirm", "error"):
                if key in sounds:
                    self._ensure_thread()
                    self._q.put(("load", key, str(sounds[key])))

    def _run(self):
        """Cada som tem vários tocadores (POOL) usados em rodízio: apertar de novo usa outro tocador e o som
        anterior termina normalmente, em vez de ser cortado e reiniciado (o que soava como corte e salto de volume)."""
        from ctypes import wintypes
        from .wavplayer import WavPlayer
        wav = WavPlayer()
        mci = ctypes.windll.winmm.mciSendStringW
        mci.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]
        user32 = ctypes.windll.user32
        msg = wintypes.MSG()
        opened, vols, turn = {}, {}, {}  # alias -> arquivo; alias -> volume aplicado; som -> próximo tocador

        def send(cmd):
            err = mci(cmd, None, 0, None)
            if err:
                buf = ctypes.create_unicode_buffer(256)
                ctypes.windll.winmm.mciGetErrorStringW(err, buf, 256)
                log.warning("som: %s -> %s", cmd[:90], buf.value)
            return err

        def voice(key, path, i):
            alias = f"neosd_{key}_{i}"
            if opened.get(alias) != path:
                if alias in opened:
                    send(f"close {alias}")
                    opened.pop(alias, None)
                if send(f'open "{path}" type mpegvideo alias {alias}'):
                    return None
                opened[alias] = path
                vols.pop(alias, None)
            vol = max(0, min(100, int(self.settings.get("sfx_vol", 80)))) * 10
            if vols.get(alias) != vol:
                send(f"setaudio {alias} volume to {vol}")
                vols[alias] = vol
            return alias

        while True:
            wav.collect()
            try:
                batch = [self._q.get(timeout=0.02)]
            except queue.Empty:
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # o MCI usa mensagens do Windows
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                continue
            while True:  # junta o que chegou de uma vez: no máximo 2 toques iguais por rodada
                try:
                    batch.append(self._q.get_nowait())
                except queue.Empty:
                    break
            count = {}
            for op, key, path in batch:
                try:
                    n = POOL.get(key, 2)
                    volume = max(0, min(100, int(self.settings.get("sfx_vol", 80))))
                    if op == "play":
                        count[key] = count.get(key, 0) + 1
                        if count[key] > 2 or not volume:
                            continue
                    if path.lower().endswith(".wav") and wav.use(key, path, volume, op == "load"):
                        continue
                    if op == "load":
                        for i in range(n):
                            if not voice(key, path, i):
                                break
                        continue
                    i = turn.get(key, 0)
                    turn[key] = (i + 1) % n
                    alias = voice(key, path, i)
                    if alias and not send(f"play {alias} from 0"):
                        continue
                    fallback = self._system.get(key)
                    if fallback and str(fallback) != path:
                        wav.use(key, str(fallback), volume)
                except Exception:
                    log.exception("tocar som %s", key)
