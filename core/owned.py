"""Jogos que a pessoa TEM nas lojas, instalados ou não, lidos dos arquivos que os próprios clientes guardam no PC
(sem login, sem chave, sem internet):

Steam  - appcache/appinfo.vdf (binário, formato 0x07564429 = v29 com tabela de textos no fim): nome e tipo de cada app
         que o cliente conhece. Fica só "Game", e só se o jogo aparece na biblioteca (pasta em
         appcache/librarycache/<appid>) ou já foi jogado nesta conta (userdata/<conta>/config/localconfig.vdf).
Epic   - C:\\ProgramData\\Epic\\EpicGamesLauncher\\Data\\Catalog\\catcache.bin: JSON em base64 com os itens da
         biblioteca (título, namespace, id, appId, capas, desenvolvedora). A Epic grava os acentos como "?"
         ("Edi??o"): o NeoSD conserta os casos comuns e tira os "?" de ® e ™.
GOG    - C:\\ProgramData\\GOG.com\\Galaxy\\storage\\galaxy-2.0.db (SQLite do GOG Galaxy): LibraryReleases (jogos da
         conta), GamePieces (título, imagens, metadados), InstalledBaseProducts (onde está instalado) e as conquistas
         (Achievements, LocalizedAchievements, UserAchievements, com a raridade).
"""
import base64
import json
import logging
import os
import re
import sqlite3
import struct
import threading
from pathlib import Path

log = logging.getLogger("neosd.owned")
_cache = {}
_lock = threading.Lock()


def _cached(path, parse):
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return None
    with _lock:
        hit = _cache.get(str(path))
        if hit and hit[0] == mt:
            return hit[1]
    try:
        data = parse(path)
    except Exception:
        log.exception("lendo %s", path)
        data = None
    with _lock:
        _cache[str(path)] = (mt, data)
    return data


# ============================================================ Steam
def parse_appinfo(path):
    """-> {appid: {"name", "type", "parent"}} de appinfo.vdf (v27, v28 e v29)."""
    b = Path(path).read_bytes()
    magic = struct.unpack_from("<I", b, 0)[0]
    strs, pos = None, 8
    if magic == 0x07564429:  # v29: chaves viram índices de uma tabela de textos no fim do arquivo
        so = struct.unpack_from("<q", b, 8)[0]
        n, p, strs = struct.unpack_from("<I", b, so)[0], so + 4, []
        for _ in range(n):
            e = b.index(b"\0", p)
            strs.append(b[p:e].decode("utf-8", "replace"))
            p = e + 1
        pos = 16
    elif magic not in (0x07564427, 0x07564428):
        raise ValueError(f"appinfo.vdf em formato desconhecido ({magic:#x})")
    head = 4 + 4 + 8 + 20 + 4 + (20 if magic != 0x07564427 else 0)

    def cstr(p):
        e = b.index(b"\0", p)
        return b[p:e].decode("utf-8", "replace"), e + 1

    def kv(p, depth=0):
        out = {}
        while True:
            t = b[p]
            p += 1
            if t in (8, 11):
                return out, p
            if strs is not None:
                k = strs[struct.unpack_from("<i", b, p)[0]]
                p += 4
            else:
                k, p = cstr(p)
            if t == 0:
                v, p = kv(p, depth + 1)
            elif t == 1:
                v, p = cstr(p)
            elif t in (2, 3, 4, 6):
                v = struct.unpack_from("<f" if t == 3 else "<i", b, p)[0]
                p += 4
            elif t in (7, 10):
                v = struct.unpack_from("<Q" if t == 7 else "<q", b, p)[0]
                p += 8
            else:
                raise ValueError(f"tipo {t}")
            if depth < 3:  # só o começo (common) interessa; o resto é lido e descartado
                out[k] = v
    apps = {}
    while pos + 8 <= len(b):
        appid, size = struct.unpack_from("<II", b, pos)
        if appid == 0:
            break
        try:
            d, _ = kv(pos + 8 + head)
            com = (d.get("appinfo") or d).get("common") or {}
            if com.get("name"):
                apps[appid] = {"name": com["name"], "type": str(com.get("type", "")).lower(),
                               "parent": str(com.get("parent", "") or "")}
        except Exception:
            pass
        pos += 8 + size
    return apps


def steam_owned(root, account=None):
    """[{appid, name, played}] — jogos da conta Steam deste PC (instalados ou não)."""
    root = Path(root)
    apps = _cached(root / "appcache" / "appinfo.vdf", parse_appinfo) or {}
    lib = set()
    try:
        lib = {int(x.name) for x in (root / "appcache" / "librarycache").iterdir() if x.name.isdigit()}
    except OSError:
        pass
    played = set()
    users = [account] if account else []
    try:
        users += [x.name for x in (root / "userdata").iterdir() if x.name.isdigit() and x.name not in users]
    except OSError:
        pass
    for acc in users[:1] if account else users:
        try:
            s = (root / "userdata" / str(acc) / "config" / "localconfig.vdf").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        i = s.find('"apps"')
        played |= {int(x) for x in re.findall(r'\n\t{5}"(\d+)"\n\t{5}\{', s[i:] if i >= 0 else "")}
    out = []
    for appid, a in apps.items():
        if a["type"] != "game" or appid in (480,) or (appid not in lib and appid not in played):
            continue
        out.append({"appid": str(appid), "name": a["name"], "played": appid in played})
    return out


# ============================================================ Epic
PT_FIX = {"Edi??o": "Edição", "Edi?ao": "Edição", "Gal?xia": "Galáxia", "Irm?o": "Irmão", "Cole??o": "Coleção",
          "Vers?o": "Versão", "Defini??o": "Definição", "?ltima": "Última", "S?rie": "Série", "Hist?ria": "História",
          "Aventura?": "Aventura", "Pok?mon": "Pokémon"}


def fix_epic_title(t):
    t = t or ""
    for bad, good in PT_FIX.items():
        t = t.replace(bad, good)
    t = re.sub(r"(?<=[\w)!.])\?+(?=\s|:|$)", "", t)  # "Rocket League?" (®), "The Sims? 4" (™)
    t = re.sub(r"\s\?+(\s|$)", r" - \1", t).replace(" -  ", " - ").strip()  # "Inquisition ? Edição" (—)
    return re.sub(r"\s{2,}", " ", t).strip(" -")


def _parse_catcache(path):
    return json.loads(base64.b64decode(Path(path).read_bytes()))


SKIP_EPIC = re.compile(r"(public testing|audience access|\btest\b|playtest|\bbeta\b|dedicated server)", re.I)


def epic_owned(programdata):
    """[{app, namespace, id, name, developer, description, cover, hero}] da biblioteca da Epic."""
    f = Path(programdata) / "Epic" / "EpicGamesLauncher" / "Data" / "Catalog" / "catcache.bin"
    items = _cached(f, _parse_catcache) or []
    out, seen = [], set()
    for it in items if isinstance(items, list) else []:
        cats = [c.get("path", "") for c in it.get("categories") or []]
        if "games" not in cats or any(c.startswith("addons") for c in cats):
            continue
        rel = it.get("releaseInfo") or [{}]
        app = rel[0].get("appId", "")
        title = fix_epic_title(it.get("title", ""))
        if not app or not title or app in seen or SKIP_EPIC.search(title):
            continue
        if rel[0].get("platform") and "Windows" not in rel[0]["platform"]:
            continue
        seen.add(app)
        imgs = {k.get("type"): k.get("url") for k in it.get("keyImages") or []}
        out.append({"app": app, "namespace": it.get("namespace", ""), "id": it.get("id", ""), "name": title,
                    "developer": it.get("developer", "") or "",
                    "description": "" if "?" in (it.get("description") or "") else it.get("description", ""),
                    "cover": imgs.get("DieselGameBoxTall") or imgs.get("Thumbnail") or "",
                    "hero": imgs.get("DieselGameBox") or imgs.get("DieselGameBoxWide") or ""})
    return out


# ============================================================ GOG Galaxy
SKIP_GOG = re.compile(r"(\bbundle\b|welcome gift|goodies|soundtrack|artbook|\bdemo\b|\bprologue demo\b)", re.I)


class GogGalaxy:
    def __init__(self, programdata):
        self.db = Path(programdata) / "GOG.com" / "Galaxy" / "storage" / "galaxy-2.0.db"

    def found(self):
        return self.db.is_file()

    def _con(self):
        # só leitura: o GOG Galaxy pode estar aberto usando o banco
        return sqlite3.connect(f"file:{self.db.as_posix()}?mode=ro", uri=True, timeout=3)

    def owned(self):
        """[{id, name, cover, hero, developer, genre, release, installed_path}] (só jogos da GOG)."""
        if not self.found():
            return []
        out = []
        try:
            con = self._con()
            try:
                keys = [r[0] for r in con.execute("SELECT releaseKey FROM LibraryReleases WHERE releaseKey LIKE 'gog_%'")]
                inst = dict(con.execute("SELECT productId, installationPath FROM InstalledBaseProducts").fetchall())
                pieces = {}
                for rk, typ, val in con.execute(
                        "SELECT p.releaseKey, t.type, p.value FROM GamePieces p JOIN GamePieceTypes t ON t.id = p.gamePieceTypeId "
                        "WHERE t.type IN ('originalTitle', 'title', 'originalImages', 'originalMeta', 'summary') "
                        "AND p.releaseKey LIKE 'gog_%'"):
                    pieces.setdefault(rk, {})[typ] = val
                dlc = {r[0] for r in con.execute("SELECT releaseKey FROM ReleaseProperties WHERE isDlc = 1")}
            finally:
                con.close()
        except sqlite3.Error as e:
            log.info("GOG Galaxy: %s", e)
            return []
        for rk in keys:
            if rk in dlc:
                continue
            p = pieces.get(rk, {})
            j = lambda k: _json(p.get(k)) or {}
            title = (j("title").get("title") or j("originalTitle").get("title") or "").strip()
            if not title or SKIP_GOG.search(title):
                continue
            img, meta = j("originalImages"), j("originalMeta")
            pid = rk.split("_", 1)[1]
            rel = meta.get("releaseDate")
            out.append({"id": pid, "name": title, "cover": img.get("verticalCover") or "", "hero": img.get("background") or "",
                        "developer": ", ".join(meta.get("developers") or []), "genre": ", ".join((meta.get("genres") or [])[:3]),
                        "release": str(__import__("time").gmtime(rel).tm_year) if isinstance(rel, (int, float)) else "",
                        "description": (j("summary").get("*") or "") if isinstance(j("summary"), dict) else "",
                        "installed_path": inst.get(int(pid)) if pid.isdigit() else None})
        return out

    def achievements(self, product_id):
        """Conquistas de um jogo da GOG, no mesmo formato das da Steam."""
        if not self.found():
            return {"ok": False, "reason": "GOG Galaxy não encontrado neste PC."}
        rk = f"gog_{product_id}"
        try:
            con = self._con()
            try:
                rows = con.execute(
                    "SELECT a.apikey, a.imageUnlockedUrl, a.imageLockedUrl, a.isVisible, a.rarity, l.name, l.description, "
                    "u.isUnlocked, u.unlockTime FROM Achievements a "
                    "LEFT JOIN LocalizedAchievements l ON l.gameReleaseKey = a.gameReleaseKey AND l.apikey = a.apikey "
                    "LEFT JOIN UserAchievements u ON u.gameReleaseKey = a.gameReleaseKey AND u.apikey = a.apikey "
                    "WHERE a.gameReleaseKey = ?", (rk,)).fetchall()
            finally:
                con.close()
        except sqlite3.Error as e:
            return {"ok": False, "reason": f"Não consegui ler o GOG Galaxy ({e})."}
        if not rows:
            return {"ok": False, "reason": "Este jogo não tem conquistas no GOG (ou o GOG Galaxy ainda não baixou)."}
        items, seen = [], set()
        for key, on, off, vis, rar, name, desc, unl, when in rows:
            if key in seen:
                continue
            seen.add(key)
            got = bool(unl)
            items.append({"key": key, "name": name or key, "desc": desc or "", "hidden": not vis, "unlocked": got,
                          "time": _ts(when) if got else 0, "icon": (on if got else off) or on or "",
                          "rarity": float(rar) if rar is not None else None})
        n = sum(1 for i in items if i["unlocked"])
        return {"ok": True, "total": len(items), "unlocked": n, "items": items, "source": "gog"}

    def unlocked_all(self):
        """{chave: raridade} de todas as conquistas da GOG já feitas, e jogos 100%."""
        if not self.found():
            return {}, []
        try:
            con = self._con()
            try:
                rows = con.execute(
                    "SELECT u.gameReleaseKey, u.apikey, a.rarity FROM UserAchievements u LEFT JOIN Achievements a "
                    "ON a.gameReleaseKey = u.gameReleaseKey AND a.apikey = u.apikey WHERE u.isUnlocked = 1").fetchall()
                tot = dict(con.execute("SELECT gameReleaseKey, COUNT(*) FROM Achievements GROUP BY gameReleaseKey").fetchall())
            finally:
                con.close()
        except sqlite3.Error:
            return {}, []
        got, per = {}, {}
        for rk, key, rar in rows:
            got[f"gog:{rk}:{key}"] = rar
            per[rk] = per.get(rk, 0) + 1
        plats = [f"gog:{rk}" for rk, n in per.items() if tot.get(rk) and n >= tot[rk]]
        return got, plats


def _json(s):
    try:
        return json.loads(s) if s else None
    except ValueError:
        return None


def _ts(s):
    import calendar
    import time as _t
    try:
        return int(calendar.timegm(_t.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S")))
    except (ValueError, TypeError):
        return 0
