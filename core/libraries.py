"""Scanners das bibliotecas de jogos instaladas no PC: Steam, GOG, Epic Games e pasta personalizada.
Nada é copiado: o launcher só guarda ONDE cada jogo está (e a capa local da Steam, se existir)."""
import difflib
import glob
import json
import ntpath
import os
import re
import logging
import threading
from pathlib import Path

try:
    import winreg
except ImportError:  # fora do Windows (testes): sem registro
    winreg = None

from .games import METADATA_KEYS, clean_rom_name, safe_name

log = logging.getLogger("neosd.libraries")
STORE_NAMES = {"steam": "Steam", "gog": "GOG", "epic": "Epic Games", "folder": "Pasta", "retrobat": "RetroBat"}
ALLOWED_URI = ("steam://", "com.epicgames.launcher://", "goggalaxy://")
STEAM_SKIP_IDS = {"228980"}  # Steamworks Common Redistributables
STEAM_SKIP_NAMES = re.compile(r"^(proton\b|steam linux runtime|steamworks)", re.I)
EXE_SKIP = re.compile(r"(unins|uninst|setup|install|redist|vcredist|vc_redist|dxsetup|dotnet|crashhandler|crashreport|"
                      r"unitycrash|prereq|cleanup|updater|7z|notification|helper|ue4prereq)", re.I)


# ---------- registro do Windows (injetável) ----------
class WinReg:
    HIVES = {"HKLM": "HKEY_LOCAL_MACHINE", "HKCU": "HKEY_CURRENT_USER"}

    def _open(self, hive, path):
        return winreg.OpenKey(getattr(winreg, self.HIVES[hive]), path)

    def values(self, hive, path):
        if winreg is None:
            return None
        try:
            with self._open(hive, path) as k:
                out, i = {}, 0
                while True:
                    try:
                        name, val, _ = winreg.EnumValue(k, i)
                    except OSError:
                        return out
                    out[name] = val
                    i += 1
        except OSError:
            return None

    def subkeys(self, hive, path):
        if winreg is None:
            return []
        try:
            with self._open(hive, path) as k:
                out, i = [], 0
                while True:
                    try:
                        out.append(winreg.EnumKey(k, i))
                    except OSError:
                        return out
                    i += 1
        except OSError:
            return []


# ---------- formatos ----------
def parse_vdf(text):
    """Parser do formato KeyValues da Valve (libraryfolders.vdf, appmanifest_*.acf)."""
    toks = re.findall(r'"((?:[^"\\]|\\.)*)"|([{}])', text)
    pos = 0

    def obj():
        nonlocal pos
        d = {}
        while pos < len(toks):
            s, brace = toks[pos]
            if brace == "}":
                pos += 1
                return d
            key, pos = s, pos + 1
            if pos >= len(toks):
                break
            s2, b2 = toks[pos]
            if b2 == "{":
                pos += 1
                d[key] = obj()
            else:
                d[key] = re.sub(r"\\(.)", r"\1", s2)
                pos += 1
        return d
    return obj()


def fmt_size(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    return f"{n / 1024 ** 3:.1f} GB" if n >= 1024 ** 3 else f"{n / 1024 ** 2:.0f} MB" if n else ""


def _read(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _first(patterns):
    for p in patterns:
        m = sorted(glob.glob(p))
        if m:
            return m[0]
    return ""


def _norm(p):
    return os.path.normcase(os.path.normpath(p)) if p else ""


def pick_exe(folder, max_depth=2):
    """Executável principal de uma pasta de jogo: ignora instaladores/crash handlers e prefere
    nome parecido com o da pasta, arquivo grande e pouca profundidade."""
    name = os.path.basename(folder.rstrip("\\/")).lower()
    best, best_score = "", float("-inf")
    base = folder.rstrip("\\/").count(os.sep)
    for root, dirs, files in os.walk(folder):
        depth = root.count(os.sep) - base
        if depth >= max_depth:
            dirs[:] = []
        for f in files:
            stem, ext = os.path.splitext(f)
            if ext.lower() not in (".exe", ".bat") or EXE_SKIP.search(f):
                continue
            try:
                size = os.path.getsize(os.path.join(root, f))
            except OSError:
                continue
            score = (difflib.SequenceMatcher(None, re.sub(r"\W", "", stem.lower()), re.sub(r"\W", "", name)).ratio() * 3
                     + min(size / 50e6, 2.0) - depth * 0.7 - (0.8 if ext.lower() == ".bat" else 0))
            if score > best_score:
                best, best_score = os.path.join(root, f), score
    return best


def clean_folder_name(n):
    n = clean_rom_name(n.replace("_", " "))
    if " " not in n and n.count(".") >= 2:  # The.Witcher.3 -> The Witcher 3
        n = n.replace(".", " ")
    return re.sub(r"\s*-\s*(gog|goG|repack|setup)$", "", n, flags=re.I).strip() or n


# ---------- serviço ----------
class LibraryService:
    def __init__(self, games, reg=None, steam_root=None, programdata=None):
        self.games, self.reg = games, reg or WinReg()
        self._steam_root, self._programdata = steam_root, programdata
        self.retrobat = None  # RetroBatService (ligado no main)
        self._import_lock = threading.Lock()  # escaneamento manual e importação automática não rodam juntos

    # -- localizar lojas
    def steam_root(self):
        if self._steam_root is not None:
            return self._steam_root if os.path.isdir(self._steam_root or "") else ""
        for hive, path, key in (("HKCU", r"Software\Valve\Steam", "SteamPath"),
                                ("HKLM", r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath")):
            v = (self.reg.values(hive, path) or {}).get(key)
            if v and os.path.isdir(v):
                return os.path.normpath(v)
        guess = os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Steam")
        return guess if os.path.isdir(guess) else ""

    def steam_libraries(self, root):
        libs = [root]
        vdf = parse_vdf(_read(os.path.join(root, "steamapps", "libraryfolders.vdf")))
        for v in (vdf.get("libraryfolders") or vdf.get("LibraryFolders") or {}).values():
            p = v.get("path") if isinstance(v, dict) else v if isinstance(v, str) else None
            if p and os.path.isdir(p) and _norm(p) not in [_norm(x) for x in libs]:
                libs.append(os.path.normpath(p))
        return libs

    def programdata(self):
        return self._programdata if self._programdata is not None else os.environ.get("ProgramData", r"C:\ProgramData")

    def gog(self):
        from .owned import GogGalaxy
        return GogGalaxy(self.programdata())

    def epic_dir(self):
        pd = self._programdata if self._programdata is not None else os.environ.get("ProgramData", r"C:\ProgramData")
        d = os.path.join(pd, "Epic", "EpicGamesLauncher", "Data", "Manifests")
        return d if os.path.isdir(d) else ""

    GOG_KEY = r"SOFTWARE\WOW6432Node\GOG.com\Games"

    def status(self):
        root = self.steam_root()
        gog = self.reg.subkeys("HKLM", self.GOG_KEY)
        galaxy = self.gog().found()
        epic = self.epic_dir()
        epic_cat = os.path.isfile(os.path.join(self.programdata(), "Epic", "EpicGamesLauncher", "Data", "Catalog", "catcache.bin"))
        return [
            {"id": "steam", "name": "Steam", "found": bool(root), "detail": root,
             "hint": f"{len(self.steam_libraries(root))} biblioteca(s) · instalados e não instalados" if root else ""},
            {"id": "gog", "name": "GOG", "found": bool(gog) or galaxy,
             "detail": "GOG Galaxy" if galaxy else "Registro do Windows" if gog else "",
             "hint": "instalados e não instalados" if galaxy else f"{len(gog)} item(ns) registrado(s)" if gog else ""},
            {"id": "epic", "name": "Epic Games", "found": bool(epic) or epic_cat, "detail": epic,
             "hint": "instalados e não instalados" if epic_cat else ""},
        ] + self._retrobat_status()

    def _retrobat_status(self):
        rb = self.retrobat
        root = rb.root() if rb else None
        if not root:
            return [{"id": "retrobat", "name": "RetroBat", "found": False, "detail": "", "hint": ""}]
        systems = rb.summary()
        n = sum(x["count"] for x in systems)
        return [{"id": "retrobat", "name": "RetroBat", "found": True, "detail": str(root),
                 "hint": f"{n} jogo(s) em {len(systems)} sistema(s)"}]

    # -- scanners
    def _steam_art(self, root, appid):
        cache = glob.escape(os.path.join(root, "appcache", "librarycache"))
        cover = _first([f"{cache}/{appid}_library_600x900.jpg", f"{cache}/{appid}/library_600x900.jpg",
                        f"{cache}/{appid}/*/library_600x900.jpg"])
        hero = _first([f"{cache}/{appid}_library_hero.jpg", f"{cache}/{appid}/library_hero.jpg",
                       f"{cache}/{appid}/*/library_hero.jpg"])
        return cover, hero

    def scan_steam(self):
        root, items = self.steam_root(), []
        if not root:
            return items
        for lib in self.steam_libraries(root):
            for mf in sorted(glob.glob(os.path.join(glob.escape(lib), "steamapps", "appmanifest_*.acf"))):
                st = parse_vdf(_read(mf)).get("AppState") or {}
                appid, name = st.get("appid", ""), st.get("name", "")
                path = os.path.join(lib, "steamapps", "common", st.get("installdir", ""))
                if not appid or not name or appid in STEAM_SKIP_IDS or STEAM_SKIP_NAMES.search(name):
                    continue
                if not int(st.get("StateFlags", "0") or 0) & 4 or not os.path.isdir(path):  # 4 = instalado por completo
                    continue
                cover, hero = self._steam_art(root, appid)
                items.append({"store": "steam", "store_id": appid, "name": name, "install_path": path,
                              "launch_type": "uri", "launch_uri": f"steam://rungameid/{appid}", "exe_path": "",
                              "size": fmt_size(st.get("SizeOnDisk")), "cover_src": cover, "hero_src": hero})
        return items

    def scan_gog(self):
        items = []
        for sub in self.reg.subkeys("HKLM", self.GOG_KEY):
            v = self.reg.values("HKLM", f"{self.GOG_KEY}\\{sub}") or {}
            name, path = v.get("gameName", ""), v.get("path", "")
            exe = v.get("launchCommand") or v.get("exe") or ""
            if exe and not ntpath.isabs(exe):
                exe = os.path.join(path, exe)
            if not name or v.get("dependsOn") or not exe or not os.path.exists(exe):  # DLC/extras ficam de fora
                continue
            items.append({"store": "gog", "store_id": str(v.get("gameID", sub)), "name": name, "install_path": path,
                          "launch_type": "direct", "launch_uri": "", "exe_path": exe, "size": "",
                          "cover_src": "", "hero_src": ""})
        return items

    def scan_epic(self):
        d, items = self.epic_dir(), []
        for f in sorted(glob.glob(os.path.join(glob.escape(d), "*.item"))) if d else []:
            try:
                m = json.loads(_read(f))
            except ValueError:
                continue
            cats = [str(c).lower() for c in m.get("AppCategories") or []]
            loc, name = m.get("InstallLocation", ""), m.get("DisplayName", "")
            if not name or m.get("bIsIncompleteInstall") or not os.path.isdir(loc) or (cats and "games" not in cats):
                continue
            ident = "%3A".join([m.get("CatalogNamespace", ""), m.get("CatalogItemId", ""), m.get("AppName", "")])
            items.append({"store": "epic", "store_id": m.get("AppName", ""), "name": name, "install_path": loc,
                          "launch_type": "uri", "exe_path": os.path.join(loc, m.get("LaunchExecutable", "")),
                          "launch_uri": f"com.epicgames.launcher://apps/{ident}?action=launch&silent=true",
                          "size": fmt_size(m.get("InstallSize")), "cover_src": "", "hero_src": ""})
        return items

    # -- jogos da conta que NÃO estão instalados (core/owned.py)
    def owned_steam(self, installed_ids):
        from .owned import steam_owned
        root = self.steam_root()
        if not root:
            return []
        items = []
        for a in steam_owned(root):
            if a["appid"] in installed_ids or a["appid"] in STEAM_SKIP_IDS or STEAM_SKIP_NAMES.search(a["name"]):
                continue
            cover, hero = self._steam_art(root, a["appid"])
            items.append({"store": "steam", "store_id": a["appid"], "name": a["name"], "install_path": "",
                          "launch_type": "uri", "launch_uri": f"steam://rungameid/{a['appid']}",
                          "install_uri": f"steam://install/{a['appid']}", "owned": True, "exe_path": "", "size": "",
                          "cover_src": cover, "hero_src": hero})
        return items

    def owned_epic(self, installed_ids):
        from .owned import epic_owned
        items = []
        for a in epic_owned(self.programdata()):
            if a["app"] in installed_ids:
                continue
            ident = "%3A".join([a["namespace"], a["id"], a["app"]])
            items.append({"store": "epic", "store_id": a["app"], "name": a["name"], "install_path": "",
                          "launch_type": "uri", "exe_path": "", "size": "", "owned": True,
                          "launch_uri": f"com.epicgames.launcher://apps/{ident}?action=launch&silent=true",
                          "install_uri": f"com.epicgames.launcher://apps/{ident}?action=install",
                          "cover_src": "", "hero_src": "", "cover_url": a["cover"], "hero_url": a["hero"],
                          "developer": a["developer"], "description": a["description"]})
        return items

    def owned_gog(self, installed_ids):
        items = []
        for a in self.gog().owned():
            if a["id"] in installed_ids:
                continue
            if a["installed_path"] and os.path.isdir(a["installed_path"]):  # instalado pelo Galaxy, fora do registro
                items.append({"store": "gog", "store_id": a["id"], "name": a["name"], "install_path": a["installed_path"],
                              "launch_type": "uri", "exe_path": "", "size": "",
                              "launch_uri": f"goggalaxy://openGameView/{a['id']}", "cover_src": "", "hero_src": "",
                              "cover_url": a["cover"], "hero_url": a["hero"], "developer": a["developer"],
                              "genre": a["genre"], "release_date": a["release"]})
                continue
            items.append({"store": "gog", "store_id": a["id"], "name": a["name"], "install_path": "",
                          "launch_type": "uri", "exe_path": "", "size": "", "owned": True,
                          "launch_uri": f"goggalaxy://openGameView/{a['id']}",
                          "install_uri": f"goggalaxy://openGameView/{a['id']}",
                          "cover_src": "", "hero_src": "", "cover_url": a["cover"], "hero_url": a["hero"],
                          "developer": a["developer"], "genre": a["genre"], "release_date": a["release"]})
        return items

    def scan_owned(self, store, installed=None):
        """Jogos da conta que não estão instalados (store = steam, epic ou gog)."""
        if installed is None:
            installed = {"steam": self.scan_steam, "epic": self.scan_epic, "gog": self.scan_gog}[store]()
        ids = {str(i["store_id"]) for i in installed}
        fn = {"steam": self.owned_steam, "epic": self.owned_epic, "gog": self.owned_gog}[store]
        try:
            return fn(ids)
        except Exception:
            log.exception("jogos não instalados (%s)", store)
            return []

    def refresh_owned(self):
        """Instalou ou desinstalou pela loja: atualiza o cadastro (não instalado <-> instalado). -> quantos mudaram."""
        inst, found = {}, set()
        for st, fn in (("steam", self.scan_steam), ("epic", self.scan_epic), ("gog", self.scan_gog)):
            try:
                got = fn()
            except Exception:
                log.exception("atualizar %s", st)
                continue
            found.add(st)
            inst.update({(st, str(i["store_id"])): i for i in got})
        if not self.steam_root():
            found.discard("steam")
        changed = 0
        gs = self.games
        with gs.lock:
            for g in gs.catalog.values():
                st, sid = g.get("store"), str(g.get("store_id") or "")
                if st not in found or not sid:
                    continue
                it = inst.get((st, sid))
                if g.get("owned") and it:  # instalou
                    g.pop("owned", None)
                    g.update(install_path=it["install_path"], launch_type=it["launch_type"])
                    if it["launch_type"] == "uri":
                        g["launch_uri"] = it["launch_uri"]
                    if it.get("exe_path"):
                        g["exe_path"] = it["exe_path"]
                    if it.get("size"):
                        g["size"] = it["size"]
                    changed += 1
                elif (not g.get("owned") and not it and g.get("install_path") and not os.path.isdir(g["install_path"])
                      and g.get("launch_type") in ("uri", "direct")):  # desinstalou: continua na biblioteca, para instalar
                    uri = {"steam": f"steam://install/{sid}", "gog": f"goggalaxy://openGameView/{sid}",
                           "epic": str(g.get("launch_uri", "")).replace("action=launch", "action=install")}[st]
                    if not uri.startswith(ALLOWED_URI):
                        continue
                    g.update(owned=True, install_uri=uri)
                    if st == "gog":
                        g.update(launch_type="uri", launch_uri=uri)
                    changed += 1
            if changed:
                from .store import save_json
                save_json("catalog.json", gs.catalog)
        if changed:
            log.info("lojas: %d jogo(s) instalado(s)/desinstalado(s) desde a última vez", changed)
        return changed

    def scan_retrobat(self):
        """Jogos das pastas roms do RetroBat, com nome, sinopse e imagens das gamelist.xml."""
        rb, items = self.retrobat, []
        if not rb or not rb.root():
            return items
        for sm in rb.summary():
            for g in rb.games(sm["name"]):
                info = g["info"]
                year = (info.get("releasedate") or "")[:4]
                try:
                    rating = round(float(info.get("rating") or "") * 10, 1)  # gamelist: 0..1
                except ValueError:
                    rating = ""
                try:
                    size = fmt_size(os.path.getsize(g["rom"])) if os.path.isfile(g["rom"]) else ""
                except OSError:
                    size = ""
                items.append({"store": "retrobat", "store_id": f'{g["system"]}:{os.path.normcase(g["rom"])}',
                              "name": info.get("name") or clean_rom_name(g["name"]), "install_path": "",
                              "launch_type": "retrobat", "launch_uri": "",
                              "exe_path": "", "rom_path": g["rom"], "rb_system": g["system"],
                              "rb_system_name": g["system_name"], "size": size,
                              "cover_src": info.get("thumbnail") or info.get("boxart") or info.get("image") or "",
                              "hero_src": info.get("fanart") or "",
                              "description": info.get("desc", ""), "developer": info.get("developer", ""),
                              "genre": info.get("genre", ""), "release_date": year, "rating": rating,
                              "platform": g["system_name"]})
        return items

    def scan_folder(self, root):
        items = []
        try:
            entries = sorted((e for e in os.scandir(root) if e.is_dir()), key=lambda e: e.name.casefold())
        except OSError:
            return items
        for e in entries:
            exe = pick_exe(e.path)
            if exe:
                items.append({"store": "folder", "store_id": "", "name": clean_folder_name(e.name),
                              "install_path": e.path, "launch_type": "direct", "launch_uri": "", "exe_path": exe,
                              "size": "", "cover_src": "", "hero_src": ""})
        return items

    def scan(self, store, folder=None, owned=True):
        """owned=True inclui os jogos da conta que não estão instalados (Steam, Epic, GOG)."""
        fn = {"steam": self.scan_steam, "gog": self.scan_gog, "epic": self.scan_epic, "retrobat": self.scan_retrobat}

        def one(st):
            got = fn[st]()
            if owned and st in ("steam", "epic", "gog"):
                got += self.scan_owned(st, got)
            return got
        if store == "all":
            items = [i for s in self.status() if s["found"] for i in one(s["id"])]
        elif store == "folder":
            items = self.scan_folder(folder)
        else:
            items = one(store)
        items.sort(key=lambda i: bool(i.get("owned")))  # todos os instalados primeiro, depois os para instalar
        for it in items:
            it["already"] = self._known(it)
        return items

    def _known(self, it):
        with self.games.lock:
            for g in self.games.catalog.values():
                if it["store_id"] and g.get("store") == it["store"] and g.get("store_id") == it["store_id"]:
                    return True
                if it.get("rom_path") and _norm(g.get("rom_path")) == _norm(it["rom_path"]):
                    return True
                if it["exe_path"] and _norm(g.get("exe_path")) == _norm(it["exe_path"]):
                    return True
                if it["install_path"] and _norm(g.get("install_path")) == _norm(it["install_path"]):
                    return True
        return False

    def _absorb_discs(self, it):
        """Jogo de vários discos virou um .m3u: os cadastros antigos de cada disco viram um só (o do disco 1 fica,
        com capa, tempo jogado e conquistas, apontando para o .m3u; os outros saem). Não duplica o jogo."""
        from .multidisc import read_m3u, split_disc
        discs = {_norm(p) for p in read_m3u(it["rom_path"])}
        if not discs:
            return
        gs = self.games
        with gs.lock:
            olds = [(k, g) for k, g in gs.catalog.items()
                    if g.get("launch_type") == "retrobat" and _norm(g.get("rom_path")) in discs]
            if not olds or any(_norm(g.get("rom_path")) == _norm(it["rom_path"]) for g in gs.catalog.values()):
                return
            olds.sort(key=lambda kv: split_disc(Path(kv[1].get("rom_path", "")).stem)[1] or 99)
            keep_k, keep = olds[0]
            keep.update(rom_path=it["rom_path"], store_id=it.get("store_id", keep.get("store_id", "")))
            for k, g in olds[1:]:
                for f in ("cover", "hero", "icon", "description", "genre", "developer", "release_date", "rating"):
                    if not keep.get(f) and g.get(f):
                        keep[f] = g[f]
                gs.catalog.pop(k, None)
            base = split_disc(keep.get("name") or keep_k)[0]
            if base:  # "FF7 (Disc 1)" -> "FF7" (só o nome mostrado; a chave do cadastro continua a mesma)
                keep["name"] = base
            from .store import save_json
            save_json("catalog.json", gs.catalog)
        log.info("discos juntados em %s", it["rom_path"])

    # -- importar
    def import_items(self, items):
        """Cria um jogo por item (ignora o que não passar na validação). Retorna (adicionados, ignorados)."""
        with self._import_lock:
            return self._import_items(items)

    def _import_items(self, items):
        added = skipped = 0
        gs = self.games
        for it in items:
            if it.get("launch_type") == "retrobat" and str(it.get("rom_path", "")).lower().endswith(".m3u"):
                self._absorb_discs(it)
            if self._known(it):  # já está na biblioteca (mesma loja/ID, mesma ROM, mesmo .exe): não duplica
                skipped += 1
                continue
            name = (it.get("name") or "").strip()
            lt = it.get("launch_type")
            if it.get("install_uri") and not str(it["install_uri"]).startswith(ALLOWED_URI):
                skipped += 1
                continue
            ok = bool(name) and ((lt == "direct" and os.path.exists(it.get("exe_path", "")))
                                 or (lt == "retrobat" and self.retrobat is not None and os.path.exists(it.get("rom_path", ""))
                                     and bool(self.retrobat.system(it.get("rb_system", ""))))
                                 or (lt == "uri" and str(it.get("launch_uri", "")).startswith(ALLOWED_URI)))
            if not ok:
                skipped += 1
                continue
            with gs.lock:
                base, n = name, 2
                while name in gs.catalog:
                    name, n = f"{base} ({n})", n + 1
            safe = safe_name(name)
            entry = {"name": name, "description": "", "icon": None, "launch_type": lt, "source": "local",
                     "store": it.get("store", ""), "store_id": it.get("store_id", ""),
                     "install_path": it.get("install_path", ""),
                     "cover": gs._adopt_art(it.get("cover_src"), safe, "cover"),
                     "hero": gs._adopt_art(it.get("hero_src"), safe, "hero")}
            entry.update({k: "" for k in METADATA_KEYS})
            entry["size"] = it.get("size", "")
            if lt == "retrobat":
                entry.update(rom_path=it["rom_path"], rb_system=it["rb_system"], rb_system_name=it.get("rb_system_name", ""),
                             description=it.get("description", ""), platform=it.get("platform", ""),
                             developer=it.get("developer", ""), genre=it.get("genre", ""),
                             release_date=it.get("release_date", ""))
                if it.get("rating") != "":
                    entry["rating"] = it.get("rating")
            elif lt == "uri":
                entry["launch_uri"] = it["launch_uri"]
                if it.get("exe_path"):
                    entry["exe_path"] = it["exe_path"]
                if it.get("owned"):  # da conta, mas não instalado: "Instalar" abre a loja
                    entry.update(owned=True, install_uri=it.get("install_uri", ""))
                for k in ("developer", "genre", "release_date", "description"):
                    if it.get(k):
                        entry[k] = it[k]
                if it.get("cover_url") or it.get("hero_url"):  # capas da Epic/GOG: baixadas depois (artfetch)
                    entry["art_urls"] = {k: it[f"{k}_url"] for k in ("cover", "hero") if it.get(f"{k}_url")}
            else:
                entry["exe_path"] = it["exe_path"]
            with gs.lock:
                gs.catalog[name] = entry
            added += 1
        if added:
            from .store import save_json
            with gs.lock:
                save_json("catalog.json", gs.catalog)
        return added, skipped
