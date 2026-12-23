"""Montagem do cartucho lido por core.sd. O jogo precisa funcionar fora da instalação.
O cartão recebe uma cópia verificada antes do game.bat aparecer. Só então, se pedido,
a pasta de origem vai para a Lixeira do Windows. Não há formatação nem substituição.
"""
import hashlib
import os
import shutil
import stat
import sys
import threading
import time
import uuid
from pathlib import Path

from . import sd
from .games import safe_name
from .media import load_art
from .store import BASE, resolve

RESERVED = {"game.exe", "game.bat", "nome.txt", "sinopse.txt", "icon.png", "icon.jpg",
            "cover.png", "cover.jpg", "gamedata"}
IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
BLOCK = 2 ** 20


class SetupError(Exception):
    pass


def cards():
    items = []
    for drive, serial in sd.snapshot().items():
        if serial is None:
            continue
        try:
            label, _, _, _, fs = sd.win32api.GetVolumeInformation(drive)
            space = shutil.disk_usage(drive)
            taken = next((p.name for p in Path(drive).iterdir() if p.name.lower() in RESERVED), "")
            items.append(dict(drive=drive, serial=serial, label=label or "SD / USB", fs=fs,
                              free=space.free, total=space.total, taken=taken))
        except Exception:
            continue
    return items


def _local(path):
    p = Path(path)
    if not p.is_absolute() or len(p.drive) != 2 or sd.win32file.GetDriveType(p.anchor) != sd.win32file.DRIVE_FIXED:
        raise SetupError("Escolha uma pasta em um disco local do PC.")
    if p.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise SetupError("Escolha a pasta real do jogo, sem links ou atalhos.")
    p = p.resolve(strict=True)
    if len(p.drive) != 2 or sd.win32file.GetDriveType(p.anchor) != sd.win32file.DRIVE_FIXED:
        raise SetupError("Selecione o caminho real em um disco local.")
    return p


def browse(folder, image):
    """Seletor para usar só com o controle, inclusive sem o Explorer no modo Xbox."""
    if not folder:
        roots = [d for d in sd.win32api.GetLogicalDriveStrings().split("\0") if d
                 and sd.win32file.GetDriveType(d) == sd.win32file.DRIVE_FIXED]
        home = Path.home()
        places = [home / k for k in ("Desktop", "Downloads", "Pictures", "Documents")]
        return dict(folder="", parent="", items=[dict(path=str(p), name=str(p), file=False)
                                                for p in places + list(map(Path, roots)) if p.is_dir()])
    p = _local(folder)
    items = []
    for child in p.iterdir():
        try:
            if child.lstat().st_file_attributes & (stat.FILE_ATTRIBUTE_SYSTEM | stat.FILE_ATTRIBUTE_REPARSE_POINT):
                continue
            file = child.is_file()
            if child.is_dir() or (file and image and child.suffix.lower() in IMAGES):
                items.append(dict(path=str(child), name=child.name, file=file))
        except OSError:
            continue
    return dict(folder=str(p), parent=str(p.parent) if p.parent != p else "",
                items=sorted(items, key=lambda i: (i["file"], i["name"].casefold())))


def _guard(p):
    # Além da raiz, recusa pastas coletivas e o próprio launcher.
    home = Path.home()
    protected = [home, Path.cwd(), BASE, Path(sys.executable), Path(__file__)]
    protected += [home / k for k in ("Desktop", "Downloads", "Pictures", "Documents", "Music", "Videos", "AppData")]
    protected += [Path(os.environ[k]) for k in ("ProgramFiles", "ProgramFiles(x86)", "ProgramData",
                                                "LOCALAPPDATA", "APPDATA", "OneDrive") if os.environ.get(k)]
    win = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    if (not p.is_dir() or p == p.parent or p.is_relative_to(win)
            or any(q.is_relative_to(p) for q in protected)
            or p.name.casefold() in {"steamapps", "common", "steamlibrary", "jogos", "games", "program files",
                                     "program files (x86)", "users", "windowsapps", "windows", "programdata"}):
        raise SetupError("Escolha apenas a pasta de um jogo portátil, não a pasta que contém vários jogos ou programas.")


def _inventory(root):
    """Não segue atalhos de diretório, junções ou arquivos de nuvem."""
    _guard(root)
    files, dirs = {}, []
    def scan(folder):
        for path in folder.iterdir():
            info = path.lstat()
            if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or path.is_symlink():
                raise SetupError(f"Há um link ou arquivo de nuvem em {path.name}. Use uma pasta local sem links.")
            rel = path.relative_to(root)
            if stat.S_ISDIR(info.st_mode):
                if path.name.casefold() in (".git", "$recycle.bin", "system volume information"):
                    raise SetupError("Esta pasta contém um projeto ou dados do sistema. Escolha só o jogo pronto.")
                dirs.append(rel)
                scan(path)
            elif stat.S_ISREG(info.st_mode):
                files[rel] = (info.st_size, info.st_mtime_ns, info.st_ino)
            else:
                raise SetupError(f"Não consigo copiar {path.name}.")
    scan(root)
    return files, set(dirs)


def _bat(exe):
    # Só aceita um caminho relativo vindo do inventário. Aspas, %% e delayed expansion
    # desligada mantêm espaços, %, ! e & como parte do nome. %~dp0 acompanha a letra.
    escape = lambda s: str(s).replace("%", "%%")
    folder = "gamedata" if exe.parent == Path(".") else "gamedata\\" + escape(exe.parent)
    return ('@echo off\r\nsetlocal DisableDelayedExpansion\r\nchcp 65001 >nul\r\n'
            f'cd /d "%~dp0{folder}" || exit /b 1\r\n".\\{escape(exe.name)}"\r\n').encode("utf-8")


def _recycle(folder):
    """FOFX_RECYCLEONDELETE solicita a Lixeira. Sem segunda tentativa com remoção permanente."""
    import pythoncom
    from win32com.shell import shell, shellcon
    pythoncom.CoInitialize()
    try:
        op = pythoncom.CoCreateInstance(shell.CLSID_FileOperation, None, pythoncom.CLSCTX_INPROC_SERVER,
                                       shell.IID_IFileOperation)
        op.SetOperationFlags(0x80000 | shellcon.FOF_ALLOWUNDO | shellcon.FOF_SILENT |
                             shellcon.FOF_NOERRORUI | shellcon.FOFX_EARLYFAILURE)
        item = shell.SHCreateItemFromParsingName(str(folder), None, shell.IID_IShellItem)
        op.DeleteItem(item)
        op.PerformOperations()
        return not op.GetAnyOperationsAborted() and not folder.exists()
    finally:
        pythoncom.CoUninitialize()


class CartridgeSetup:
    def __init__(self, games, scraper, media=cards, recycle=_recycle, local=_local):
        self.games, self.scraper, self.media, self.recycle, self.local = games, scraper, media, recycle, local
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.status = {"busy": False}
        self.plan = None

    def inspect(self, folder):
        root = self.local(folder)
        files, dirs = _inventory(root)
        exes = [p for p in files if p.suffix.lower() in (".exe", ".bat") and files[p][0]]
        if not exes:
            raise SetupError("Não encontrei um .exe ou .bat na pasta. Selecione a pasta do jogo completo.")
        exes.sort(key=lambda p: (any(x in p.name.lower() for x in ("unins", "setup", "crash", "redist")),
                                 p.stem.casefold() != root.name.casefold(), len(p.parts), -files[p][0]))
        token = uuid.uuid4().hex
        with self.lock:
            if self.status["busy"]:
                raise SetupError("Aguarde a montagem atual.")
            self.plan = (token, root, files, dirs, exes)
        with self.games.lock:
            g = next((g for g in self.games.catalog.values() if g.get("exe_path")
                      and Path(g["exe_path"]) == root / exes[0] and g.get("source") != "sd"), {})
        art = resolve(g.get("cover"))
        preview = load_art(art)[0] if art else None
        return dict(token=token, folder=str(root), size=sum(s[0] for s in files.values()), count=len(files),
                    largest=max(s[0] for s in files.values()), exes=list(map(str, exes)), name=g.get("name") or root.name,
                    description=g.get("description", ""), cover=str(art) if preview else "", preview=preview)

    def search(self, name):
        sc = self.scraper
        hints = sc.hints_for({"name": name})
        found, warnings = sc._search(name, hints)
        return dict(items=found[:8], warnings=warnings)

    def details(self, candidate):
        sc = self.scraper
        meta = dict(candidate)
        extras, _ = sc._enrich(meta, sc.hints_for({"name": meta["title"]}))
        return dict(description=meta.get("description", ""), covers=sc._art(meta, extras)["cover"])

    def start(self, data):
        with self.lock:
            if self.status["busy"]:
                raise SetupError("Já há uma montagem em andamento.")
            if not self.plan or data.get("token") != self.plan[0]:
                raise SetupError("Selecione a pasta do jogo novamente.")
            self.cancel.clear()
            self.status = dict(busy=True, msg="Preparando cartucho…", percent=0, can_cancel=True)
            t = threading.Thread(target=self._run, args=(self.plan, data), name="cartucho", daemon=True)
            try:
                t.start()
            except Exception:
                self.status = dict(busy=False)
                raise
            return dict(started=True)

    def stop(self):
        with self.lock:
            if self.status.get("can_cancel"):
                self.cancel.set()
        return {}

    def _check(self):
        if self.cancel.is_set():
            raise SetupError("Montagem cancelada. A pasta original continua no PC.")

    def _card(self, d):
        card = next((c for c in self.media() if c["drive"] == d["drive"] and c["serial"] == d["serial"]), None)
        if not card:
            raise SetupError("O cartão foi removido ou trocado. Confira a unidade e selecione de novo.")
        return card

    def _run(self, plan, d):
        try:
            result = self._build(plan, d)
        except (SetupError, OSError) as e:
            result = dict(ok=False, msg=str(e))
        except Exception:
            result = dict(ok=False, msg="Não consegui montar o cartão. Confira a pasta, a capa e o espaço livre.")
        with self.lock:
            if result.get("ok"):
                self.plan = None
            self.status = dict(busy=False, **result)

    def _assets(self, d, exe):
        name = d["name"].strip()
        if not name or len(name) > 120 or any(ord(c) < 32 for c in name) or Path(safe_name(name)).is_reserved():
            raise SetupError("Informe um nome válido de até 120 caracteres.")
        cover = d.get("cover")
        if not cover:
            raise SetupError("Escolha uma capa para o cartucho.")
        try:
            if d.get("online"):
                raw = self.scraper.http.download(cover)
            else:
                p = Path(cover)
                if p.suffix.lower() not in IMAGES or p.stat().st_size > 40 * BLOCK:
                    raise SetupError("Use uma imagem de até 40 MB.")
                raw = p.read_bytes()
            jpg = self.scraper._prep(raw, "cover")[0]
            icon = self.scraper._prep(raw, "icon")[0]
        except SetupError:
            raise
        except Exception:
            raise SetupError("Não consegui abrir a capa. Tente outra imagem ou escolha uma do PC.")
        return {"nome.txt": name.encode(), "sinopse.txt": d.get("description", "").strip().encode(),
                "cover.jpg": jpg, "icon.png": icon, "game.bat": _bat(exe)}


    def _build(self, plan, d):
        _, root, files, dirs, exes = plan
        exe = next((p for p in exes if str(p) == d["exe"]), None)
        if exe is None:
            raise SetupError("Escolha o executável do jogo.")
        card = self._card(d)
        target = Path(card["drive"])
        if root.is_relative_to(target) or target.is_relative_to(root):
            raise SetupError("O jogo e o cartão devem estar em unidades diferentes.")
        if card["taken"]:
            raise SetupError(f"Já existe {card['taken']} no cartão. Use outro cartão ou faça um backup e libere a raiz.")
        size = sum(f[0] for f in files.values())
        if card["fs"].upper().startswith("FAT") and max(f[0] for f in files.values()) >= 2**32:
            raise SetupError("Há um arquivo com 4 GB ou mais. Use outro cartão em exFAT ou NTFS.")
        assets = self._assets(d, exe)
        if card["free"] < size + sum(map(len, assets.values())):
            raise SetupError("O cartão não tem espaço livre suficiente.")
        if _inventory(root) != (files, dirs):
            raise SetupError("O conteúdo da pasta mudou. Selecione a pasta novamente.")
        self._check()
        self._card(d)
        stage = target / (".neosd-" + uuid.uuid4().hex)
        stage.mkdir()
        published = []
        try:
            self._transfer(root, stage / "gamedata", files, dirs, size, d)
            for key, data in assets.items():
                self._check()
                with (stage / key).open("xb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                if (stage / key).read_bytes() != data:
                    raise SetupError(f"Falha ao conferir {key} no cartão.")
            with self.lock:
                self._check()
                self.status = dict(busy=True, percent=99, msg="Finalizando cartucho…", can_cancel=False)
            if self._card(d)["taken"]:
                raise SetupError("O cartão recebeu outros arquivos durante a montagem.")
            # No Windows rename falha se o destino existir. Publica game.bat por último:
            # só depois disso o monitor já pode tratar a mídia como um cartucho.
            for key in ["gamedata", *assets]:
                self._card(d)
                path = target / key
                if os.path.lexists(path):
                    raise SetupError(f"Já existe {key} no destino.")
                (stage / key).rename(path)
                published.append(path)
        except Exception:
            # A pasta temporária é exclusiva desta montagem. Nunca limpar em outra mídia.
            try:
                self._card(d)
                if (stage.is_dir() and stage.resolve(strict=True) == stage
                        and stage.parent == target and stage.name.startswith(".neosd-")):
                    for path in reversed(published):
                        path.rename(stage / path.name)
                    shutil.rmtree(stage)
            except Exception:
                raise SetupError("Montagem interrompida. A origem foi mantida. Confira se há arquivos parciais no cartão.")
            raise
        try:
            stage.rmdir()
        except OSError:
            pass
        msg = "Cartucho pronto. A pasta original foi mantida no PC."
        moved = False
        self._card(d)
        cart = sd.read_cartridge(str(target) + os.sep)
        if not cart or cart["serial"] != d["serial"] or not (target / "gamedata" / exe).is_file():
            raise SetupError("Não consegui reler o cartucho. A pasta original continua no PC.")
        if d.get("move") is True:
            msg = "Cartucho pronto. Não foi possível mover a pasta original com segurança. Ela ficou no PC."
            try:
                if _inventory(root) == (files, dirs):
                    self._card(d)
                    moved = self.recycle(root)
            except Exception:
                pass
            if moved:
                msg = "Cartucho pronto. A pasta original foi para a Lixeira do Windows."
        try:
            self.games.import_cartridge(cart, moved_from=root / exe if moved else None)
        except Exception:
            msg += " Reconecte o cartão para atualizar a biblioteca."
        return dict(ok=True, msg=msg, moved=moved, percent=100)

    def _transfer(self, root, dest, files, dirs, size, d):
        dest.mkdir()
        for folder in dirs:
            self._check()
            (dest / folder).mkdir(parents=True, exist_ok=True)
        done, last, hashes = 0, 0, {}
        for verify in (False, True):
            self._card(d)
            for rel, (length, _, _) in files.items():
                self._check()
                src = (dest if verify else root) / rel
                digest = hashlib.sha256()
                with src.open("rb") as f:
                    out = None if verify else (dest / rel).open("xb")
                    try:
                        while data := f.read(BLOCK):
                            self._check()
                            digest.update(data)
                            if out:
                                out.write(data)
                            done += len(data)
                            now = time.monotonic()
                            if now - last >= .2:
                                last = now
                                self._card(d)
                                self.status = dict(busy=True, can_cancel=True, percent=min(98, 49 * done // size),
                                                   msg="Conferindo arquivos…" if verify else "Copiando jogo…",
                                                   file=rel.name)
                        if out:
                            out.flush()
                            os.fsync(out.fileno())
                        if f.tell() != length:
                            raise SetupError(f"O tamanho de {rel.name} mudou durante a montagem.")
                    finally:
                        if out:
                            out.close()
                if verify and hashes[rel] != digest.digest():
                    raise SetupError(f"A cópia de {rel.name} não passou na verificação.")
                hashes[rel] = digest.digest()

