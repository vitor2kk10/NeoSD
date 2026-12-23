"""NEO SD — launcher de jogos com cartucho SD. Janela = pywebview (interface em ui/index.html)."""
import argparse
import ctypes
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

import webview

from core.controller import watch_combo
from core.games import GameService, clean_rom_name
from core import instance
from core.anyfse import AnyFSEService
from core.apps import AppsService
from core.retrobat import RetroBatService
from core.rbsetup import RetroBatSetup
from core.achievements import SteamAchievements
from core.overlay import OverlayService
from core.sfx import SfxService
from core.updater import Updater
from core.discs import DiscService, DiscMonitor, PLAYABLE
from core.retroachievements import RetroAchievementsService, CONSOLES as RA_CONSOLES
from core.network import NetworkService
from core.backdrop import BackdropService
from core.mediaserver import MediaServer
from core.libraries import LibraryService
from core.settings import AppSettings
from core.system import SystemService
from core.media import load_art
from core.scraper import ScraperError, ScraperService
from core.sd import SDMonitor, disk_info, find_cartridge, read_cartridge
from core.store import BASE

HERE = Path(__file__).resolve().parent
UI_FILE = Path(getattr(sys, "_MEIPASS", HERE)) / "ui" / "index.html"  # _MEIPASS = pasta de dados do PyInstaller
DATA, LIBRARY = BASE, BASE / "library"  # dados graváveis (no .exe: %LOCALAPPDATA%\\NeoSD)


class Api:
    """Métodos públicos = chamáveis pelo JavaScript (window.pywebview.api.*)."""

    def __init__(self, service, scraper, libs=None, app=None, apps=None, system=None, backdrop=None):
        self._svc = service      # '_' = escondido do JS
        self._scraper = scraper
        self._libs, self._app, self._apps, self._system = libs, app, apps, system
        self._bd = backdrop
        self._emit = lambda fn, payload: None  # preenchido no main()
        self._window = None
        self._fullscreen = False
        self._guard = None

    def get_games(self):
        return self._svc.list_ui()

    def launch_game(self, game_id):
        started = None
        if self._guard and self._fullscreen:
            try:
                started = self._guard.games.prepare()
            except Exception:
                logging.getLogger("neosd").exception("preparar troca de janela")
        ok, msg = self._svc.launch(game_id, started=started)
        return {"ok": ok, "msg": msg}

    # ---- adicionar / editar jogo ----
    def get_game_form(self, game_id=None):
        return self._svc.get_form(game_id)

    def save_game(self, form, original_id=None):
        ok, msg, game_id = self._svc.save_game(form, original_id)
        return {"ok": ok, "msg": msg, "id": game_id}

    def delete_game(self, game_id):
        return {"ok": self._svc.delete_game(game_id)}

    def _dialog(self, kind, types=(), multiple=False):
        FD = getattr(webview, "FileDialog", None)  # pywebview 5+ ; versões antigas usam as constantes
        if kind == "folder":
            return self._window.create_file_dialog(FD.FOLDER if FD else webview.FOLDER_DIALOG)
        return self._window.create_file_dialog(FD.OPEN if FD else webview.OPEN_DIALOG,
                                               allow_multiple=multiple, file_types=types)

    # ---- perfis (nome, foto, nível e troféus) ----
    def profiles_state(self):
        return self._profiles.state()

    def profile_save(self, data):
        ok, msg, pid = self._profiles.save(data or {})
        return {"ok": ok, "msg": msg, "id": pid, "state": self._profiles.state()}

    def profile_photo(self, pid):
        """Escolher uma foto do PC para o perfil (recortada em quadrado)."""
        result = self._dialog("open", ("Imagens (*.jpg;*.jpeg;*.png;*.webp;*.bmp;*.gif)",))
        if not result:
            return {"ok": False, "cancel": True}
        ok, msg = self._profiles.set_photo(pid, result[0])
        return {"ok": ok, "msg": msg, "state": self._profiles.state()}

    def profile_delete(self, pid):
        return {"ok": self._profiles.delete(pid), "state": self._profiles.state()}

    def profile_select(self, pid):
        return {"ok": self._profiles.select(pid), "state": self._profiles.state()}

    def profile_ask(self, value):
        self._profiles.set_ask(value)
        return {"ok": True}

    def profile_sync(self):
        threading.Thread(target=self._profiles.sync, daemon=True).start()
        return {"ok": True}

    def pick_file(self, kind):
        """Seletor de arquivo nativo. kind: exe | rom | cover | icon | emu_exe | core."""
        types = {"exe": ("Executáveis (*.exe;*.bat)", "Todos os arquivos (*.*)"),
                 "emu_exe": ("Executáveis (*.exe)", "Todos os arquivos (*.*)"),
                 "core": ("Cores libretro (*.dll)", "Todos os arquivos (*.*)"),
                 "rom": ("Todos os arquivos (*.*)",),
                 "cover": ("Imagens (*.jpg;*.jpeg;*.png)",),
                 "icon": ("Imagens (*.jpg;*.jpeg;*.png;*.ico;*.bmp)",)}[kind]
        result = self._dialog("open", types)
        if not result:
            return None
        path = result[0]
        preview = load_art(path, kind)[0] if kind in ("cover", "icon") else None
        return {"path": path, "preview": preview}

    # ---- ajustes rápidos de um jogo (modo console) ----
    def game_set_art(self, game_id, role):
        types = ("Imagens (*.jpg;*.jpeg;*.png;*.webp;*.bmp)",) if role != "icon" else ("Imagens (*.png;*.jpg;*.jpeg;*.ico;*.bmp)",)
        result = self._dialog("open", types)
        if not result:
            return {"ok": False, "msg": ""}
        ok, msg = self._svc.set_art(game_id, role, result[0])
        return {"ok": ok, "msg": msg}

    def game_set_target(self, game_id):
        g = self._svc.get_form(game_id)["form"]
        kind = "rom" if g.get("launch_type") in ("emulator", "retrobat") else "exe"
        types = ("Todos os arquivos (*.*)",) if kind == "rom" else ("Executáveis (*.exe;*.bat;*.lnk)", "Todos os arquivos (*.*)")
        result = self._dialog("open", types)
        if not result:
            return {"ok": False, "msg": ""}
        ok, msg = self._svc.set_target(game_id, result[0])
        return {"ok": ok, "msg": msg}

    def game_rename(self, game_id, name):
        data = self._svc.get_form(game_id)["form"]
        data["name"] = name
        ok, msg, new_id = self._svc.save_game(data, game_id)
        return {"ok": ok, "msg": msg or "Nome atualizado.", "id": new_id}

    def game_pick_exe(self):
        """Adicionar jogo do PC: escolhe o .exe e sugere um nome."""
        result = self._dialog("open", ("Executáveis (*.exe;*.bat;*.lnk)", "Todos os arquivos (*.*)"))
        if not result:
            return None
        return {"path": result[0], "name": self._svc.suggest_name(result[0])}

    # ---- emuladores e ROMs ----
    def get_emulators(self):
        return self._svc.list_emulators()

    def get_emulator_form(self, emulator_id=None):
        return self._svc.get_emulator_form(emulator_id)

    def save_emulator(self, form, original_id=None):
        ok, msg, eid = self._svc.save_emulator(form, original_id)
        return {"ok": ok, "msg": msg, "id": eid}

    def delete_emulator(self, emulator_id):
        return {"ok": self._svc.delete_emulator(emulator_id)}

    def pick_roms(self, emulator_id):
        paths = self._dialog("open", self._svc.rom_file_types(emulator_id), multiple=True)
        return {"items": self._svc.rom_candidates(emulator_id, list(paths or []))}

    def scan_roms_folder(self, emulator_id):
        folder = self._dialog("folder")
        return {"items": self._svc.scan_folder(emulator_id, folder[0]) if folder else []}

    def import_roms(self, emulator_id, items):
        added, skipped = self._svc.import_roms(emulator_id, items)
        return {"ok": True, "added": added, "skipped": skipped}

    # ---- assistente de cartucho ----
    def _sd_call(self, fn, *args):
        from core.cartridge import SetupError
        try:
            return {"ok": True, **fn(*args)}
        except (SetupError, ScraperError) as e:
            return {"ok": False, "msg": str(e)}
        except OSError:
            return {"ok": False, "msg": "Não consegui acessar esta pasta ou unidade. Confira as permissões."}
        except Exception:
            return {"ok": False, "msg": "Não consegui completar esta etapa. Tente outra opção."}

    def sd_cards(self):
        return self._sd_call(lambda: {"items": self._setup.media()})

    def sd_browse(self, folder="", image=False):
        from core.cartridge import browse
        return self._sd_call(browse, folder, image)

    def sd_inspect(self, folder=""):
        if not folder:
            picked = self._dialog("folder")
            if not picked:
                return {"cancel": True}
            folder = picked[0]
        return self._sd_call(self._setup.inspect, folder)

    def sd_search(self, name):
        return self._sd_call(self._setup.search, name)

    def sd_details(self, candidate):
        return self._sd_call(self._setup.details, candidate)

    def sd_cover(self, path):
        from core.cartridge import IMAGES
        if Path(path).suffix.lower() not in IMAGES:
            return {"ok": False, "msg": "Escolha uma imagem."}
        return self._sd_call(lambda: {"path": path, "preview": load_art(path)[0]})

    def sd_create(self, data):
        return self._sd_call(self._setup.start, data)

    def sd_status(self):
        return dict(self._setup.status)

    def sd_cancel(self):
        return self._sd_call(self._setup.stop)

    def detect_sd(self):
        cart = find_cartridge()
        if not cart:
            return {"ok": False}
        return {"ok": True, "drive": cart["drive"], "form": {
            "name": cart["name"], "description": cart["description"], "exe_path": cart["exe"],
            "cover": cart["cover"] or "", "icon": cart["icon"] or "",
            "cover_preview": load_art(cart["cover"], "cover")[0] or "",
            "icon_preview": load_art(cart["icon"], "icon")[0] or ""}}

    def get_art(self, game_id, kind):
        return self._svc.get_art(game_id, kind)

    # ---- apps do PC (aba Apps do modo console) ----
    def apps_list(self, include_missing=False):
        return self._apps.list(include_missing)

    def apps_launch(self, app_id, console=False):
        ok, msg = self._apps.launch(app_id, bool(console))
        return {"ok": ok, "msg": msg}

    # ---- apps irmãos instalados pelo NeoSD (PhysicFlix) ----
    def companion_status(self, app_id):
        c = self._apps.companions.get(app_id)
        return c.status() if c else {"ok": False}

    def companion_check(self, app_id):
        c = self._apps.companions.get(app_id)
        if not c:
            return {"ok": False}
        threading.Thread(target=c.check, daemon=True).start()
        return {"ok": True}

    def companion_install(self, app_id):
        c = self._apps.companions.get(app_id)
        if not c:
            return {"ok": False, "msg": "App desconhecido."}
        ok, msg = c.install()
        return {"ok": ok, "msg": msg}

    def companion_set(self, app_id, key, value):
        if key == "beta" and app_id in self._apps.companions:
            self._app.set(f"{app_id}_beta", bool(value))
        return {"ok": True}

    def apps_pick(self):
        result = self._dialog("open", ("Programas (*.exe;*.bat;*.lnk)", "Todos os arquivos (*.*)"))
        if not result:
            return {"ok": False, "msg": ""}
        ok, msg = self._apps.add(result[0])
        return {"ok": ok, "msg": "" if ok else msg}

    def apps_remove(self, app_id):
        return {"ok": self._apps.remove(app_id)}

    # ---- integração com o Windows / modo Xbox ----
    def system_info(self):
        return self._system.info()

    def system_set(self, key, value):
        ok, msg = self._system.set_option(key, value)
        return {"ok": ok, "msg": msg}

    def system_shortcut(self):
        ok, msg = self._system.create_shortcuts()
        return {"ok": ok, "msg": msg}

    # ---- RetroBat (motor de emulação) ----
    def retrobat_status(self):
        return self._rb.status()

    def retrobat_pick_root(self):
        result = self._dialog("folder")
        if not result:
            return {"ok": False, "msg": ""}
        path = result[0] if isinstance(result, (list, tuple)) else result
        ok, msg = self._rb.set_root(path)
        return {"ok": ok, "msg": msg}

    def retrobat_options(self):
        return self._rb.options() if self._rb.root() else {"global": [], "systems": []}

    def retrobat_set(self, key, value):
        return {"ok": bool(self._rb.set_option(key, value))}

    def retrobat_pick_rom(self):
        """Adicionar ROM: escolhe o arquivo e devolve os sistemas do RetroBat que aceitam essa extensão."""
        if not self._rb.root():
            return {"ok": False, "msg": "RetroBat não encontrado. Indique a pasta em Configurações → Bibliotecas."}
        result = self._dialog("open", ("Todos os arquivos (*.*)",))
        if not result:
            return None
        path = result[0]
        systems = self._rb.systems_for_file(path)
        if not systems:
            return {"ok": False, "msg": "Nenhum sistema do RetroBat aceita arquivos " + (os.path.splitext(path)[1] or "sem extensão") + "."}
        return {"ok": True, "path": path, "name": clean_rom_name(os.path.splitext(os.path.basename(path))[0]), "systems": systems}

    def retrobat_add_rom(self, path, system, name):
        s = self._rb.system(system)
        if not s or not os.path.exists(path):
            return {"ok": False, "msg": "Sistema ou arquivo inválido."}
        if ".m3u" in s.get("extensions", ()) and self._app.get("rb_auto_m3u", True):
            from core.multidisc import siblings, split_disc, write_m3u
            sib = siblings(path, set(s["extensions"]) - {".m3u"})
            m3u = write_m3u(os.path.dirname(path), sib[0], sib[1]) if sib else None
            if m3u:  # "Jogo (Disc 1).cue" escolhido: entra o jogo inteiro, com todos os discos
                path, name = m3u, split_disc(name or "")[0] or sib[0]
        item = {"store": "retrobat", "store_id": f"{system}:{os.path.normcase(path)}", "name": (name or "").strip(),
                "install_path": "", "launch_type": "retrobat", "launch_uri": "", "exe_path": "", "rom_path": path,
                "rb_system": system, "rb_system_name": s["fullname"], "platform": s["fullname"], "size": "",
                "cover_src": "", "hero_src": "", "rating": ""}
        added, _ = self._libs.import_items([item])
        return {"ok": bool(added), "msg": "" if added else "Não consegui adicionar a ROM.", "id": item.get("catalog_id", "")}

    def retrobat_game_emus(self, game_id):
        g = self._svc.catalog.get(game_id) or {}
        cur = g.get("rb_emulator", "")
        cur = f"{cur}/{g.get('rb_core')}" if cur and g.get("rb_core") else cur
        return {"choices": self._rb.game_emulators(g.get("rb_system", "")), "value": cur}

    def retrobat_game_set(self, game_id, value):
        emu, _, core = (value or "").partition("/")
        if emu:
            self._svc.update_game(game_id, {"rb_emulator": emu, "rb_core": core})
        else:
            self._svc.update_game(game_id, {}, remove=("rb_emulator", "rb_core"))
        return {"ok": True}

    def retrobat_emulators(self):
        return self._rb.emulators(thumbs=self._rb_thumb)

    def _rb_thumb(self, path):
        """Logo do emulador reduzido (256 px) e servido pelo servidor local de imagens."""
        try:
            return self._bd.thumb(path, 256)
        except Exception:
            return ""

    def retrobat_open_emulator(self, emu_id):
        ok, msg = self._rb.open_emulator(emu_id)
        return {"ok": ok, "msg": msg}

    # ---- configurar emuladores (opções do RetroBat por sistema/jogo + modo direto no emulador) ----
    def _emu_scope(self, system, game_id):
        """-> (sistema, rom do jogo ou None, jogo ou {}, emulador, núcleo) do escopo pedido."""
        g = (self._svc.catalog.get(game_id) or {}) if game_id else {}
        if g.get("launch_type") == "disc":  # disco físico: sempre direto no PCSX2/DuckStation
            from core.discs import DISC_EMU
            return g.get("disc_system", ""), None, g, DISC_EMU.get(g.get("disc_system", ""), ""), ""
        if g:
            system = g.get("rb_system", system)
        rom = g.get("rom_path") if g else None
        ovr = {"emulator": g.get("rb_emulator", ""), "core": g.get("rb_core", "")} if g else None
        emu, core = self._rb.pick_emulator(system, rom, ovr)
        return system, rom, g, emu, core

    def emu_config(self, system="", game_id=""):
        from core.emuconfig import emu_label
        if not self._rb.root():
            return {"ok": False, "msg": "RetroBat não encontrado."}
        ec = self._emucfg
        system, rom, g, emu, core = self._emu_scope(system, game_id)
        s = self._rb.system(system) or {}
        disc = g.get("launch_type") == "disc"
        exe = ec.exe(emu)
        out = {"ok": True, "system": system, "fullname": s.get("fullname") or g.get("platform") or system,
               "game": game_id or "", "game_name": g.get("name", game_id) if g else "", "disc": disc,
               "emulator": emu, "core": core, "emu_label": emu_label(emu, core), "installed": bool(exe),
               "direct_ok": ec.direct_supported(emu), "sys_direct": ec.system_direct(system),
               "mode": g.get("rb_mode", "") if g else ("direct" if ec.system_direct(system) else "retrobat")}
        if disc:
            out.update(sections=[], emu_choices=[], emu_value="")
            return out
        if g:
            r = self.retrobat_game_emus(game_id)
            out.update(emu_choices=r["choices"], emu_value=r["value"])
        else:
            cfg = self._rb.es_get_all()
            se, sc = cfg.get(f"{system}.emulator", ""), cfg.get(f"{system}.core", "")
            choices = [["", "Automático (padrão do RetroBat)"]]
            for e in s.get("emulators", []):
                choices += [[f'{e["name"]}/{c}', f'{e["name"]} · {c}'] for c in e["cores"]] if e["cores"] else [[e["name"], e["name"]]]
            out.update(emu_choices=choices, emu_value=f"{se}/{sc}" if se and sc else se)
        feats = ec.features(system, emu, core)
        sysv, gamev = ec.values(system, rom)
        sections = {}
        for o in feats:
            o = dict(o)
            o["value"] = (gamev if g else sysv).get(o["key"], "")
            o["inherited"] = sysv.get(o["key"], "") if g else ""
            sections.setdefault(o["section"], []).append(o)
        out["sections"] = [{"name": k, "items": v} for k, v in sections.items()]
        out["changed"] = sum(1 for v in sections.values() for o in v if o["value"] not in ("", None))
        return out

    def emu_config_set(self, system, game_id, key, value):
        ec = self._emucfg
        system, rom, g, emu, core = self._emu_scope(system, game_id)
        if key == "@emu":
            if g:
                return self.retrobat_game_set(game_id, value)
            return {"ok": bool(self._rb.set_option(f"{system}@emu", value))}
        if key == "@mode":
            if g:
                if value in ("direct", "retrobat"):
                    self._svc.update_game(game_id, {"rb_mode": value})
                else:
                    self._svc.update_game(game_id, {}, remove=("rb_mode",))
            else:
                ec.set_system_direct(system, value == "direct")
            return {"ok": True}
        return {"ok": bool(ec.set_value(system, rom, key, value))}

    def emu_config_reset(self, system, game_id=""):
        system, rom, g, emu, core = self._emu_scope(system, game_id)
        keys = {o["key"] for o in self._emucfg.features(system, emu, core)}
        return {"ok": bool(self._emucfg.reset(system, rom, keys))}

    def emu_open_gui(self, system, game_id=""):
        system, rom, g, emu, core = self._emu_scope(system, game_id)
        if emu == "libretro":
            return {"ok": False, "msg": "Este sistema usa o RetroArch, que é configurado pelas opções abaixo."}
        ok, msg = self._emucfg.open_gui(emu)
        return {"ok": ok, "msg": msg, "name": self._emucfg_label(emu)}

    @staticmethod
    def _emucfg_label(emu):
        from core.emuconfig import emu_label
        return emu_label(emu)

    def retrobat_test(self):
        """Diagnóstico: controles vistos pelo SDL do RetroBat e o comando que seria usado."""
        pads = self._rb.controllers()
        return {"pads": pads, "args": " ".join(self._rb.controller_args(pads))}

    # ---- conquistas (Steam) ----
    def _steam_appid(self, game_id):
        g = self._svc.catalog.get(game_id) or {}
        sid = str(g.get("store_id") or "")
        return sid if g.get("store") == "steam" and sid.isdigit() else None

    def _retro(self, game_id):
        """Jogo do RetroBat num sistema que existe no RetroAchievements (senão None)."""
        g = self._svc.catalog.get(game_id) or {}
        if g.get("launch_type") == "disc":
            return g if g.get("disc_system") in RA_CONSOLES else None
        return g if g.get("launch_type") == "retrobat" and g.get("rb_system") in RA_CONSOLES else None

    # ---- disco novo no leitor: janela de pré-configuração ----
    def disc_setup(self, game_id):
        from core.discs import SYSTEMS, disc_set
        g = self._svc.catalog.get(game_id) or {}
        if g.get("launch_type") != "disc":
            return {"ok": False, "msg": "Este jogo não é de disco."}
        discs = getattr(self, "_discs", None)
        hit = discs.find_disc(g) if discs else None
        info = discs.current.get(hit[0], {}) if hit else {}
        sib = sorted(((k, x.get("name", k)) for k, x in self._svc.catalog.items()
                      if k != game_id and x.get("launch_type") == "disc" and x.get("disc_system") == g.get("disc_system")),
                     key=lambda kv: kv[1].casefold())
        return {"ok": True, "id": game_id, "name": g.get("name", game_id), "system": SYSTEMS.get(g.get("disc_system", ""), ""),
                "serial": info.get("serial") or g.get("disc_serial", ""), "drive": hit[0].rstrip("\\") if hit else "",
                "disc_n": hit[1] if hit else 0, "playable": bool(info.get("playable")), "why": info.get("why", ""),
                "discs": [{"n": d.get("n") or i + 1, "serial": d.get("serial", ""), "label": d.get("label", ""),
                           "in": bool(hit) and (d.get("n") or i + 1) == hit[1]} for i, d in enumerate(disc_set(g))],
                "siblings": [{"id": k, "name": n} for k, n in sib], "ra": game_id in self._svc.catalog and bool(self._retro(game_id)),
                "ra_on": self._ra.configured(), "scraper": self._scraper.available(),
                "popup": bool(self._app.get("disc_popup", True))}

    def disc_setup_ach(self, game_id):
        """Conquistas do disco (RetroAchievements): total, já feitas e o nome oficial do jogo no RA."""
        g = self._retro(game_id)
        if not g:
            return {"ok": False, "reason": "Este sistema não tem conquistas no RetroAchievements."}
        r = self._ra.game(g)
        return {k: r.get(k) for k in ("ok", "reason", "title", "total", "unlocked", "points", "points_user", "icon")}

    def disc_join(self, src, dst):
        ok, msg = self._svc.disc_join(src, dst)
        return {"ok": ok, "msg": msg, "id": dst if ok else src}

    def disc_popup_set(self, value):
        self._app.set("disc_popup", bool(value))
        return {"ok": True}

    def _gog_id(self, game_id):
        g = self._svc.catalog.get(game_id) or {}
        sid = str(g.get("store_id") or "")
        return sid if g.get("store") == "gog" and sid.isdigit() else None

    def achievements_summary(self, game_id):
        g = self._retro(game_id)
        if g:
            return {**self._ra.summary(g), "supported": True}
        gid = self._gog_id(game_id)
        if gid:
            r = self._libs.gog().achievements(gid)
            return {"ok": r.get("ok", False), "total": r.get("total", 0), "unlocked": r.get("unlocked", 0),
                    "supported": r.get("ok", False), "source": "gog"}
        appid = self._steam_appid(game_id)
        if not appid:
            return {"ok": False, "supported": False}
        return {**self._ach.summary(appid), "supported": True, "source": "steam"}

    def achievements(self, game_id):
        g = self._retro(game_id)
        if g:
            return {**self._ra.game(g, fresh=True), "supported": True, "source": "ra"}
        gid = self._gog_id(game_id)
        if gid:
            return {**self._libs.gog().achievements(gid), "supported": True, "source": "gog"}
        appid = self._steam_appid(game_id)
        if not appid:
            return {"ok": False, "supported": False, "reason": "Por enquanto, só jogos da Steam, da GOG e do RetroBat têm "
                                                                "conquistas no NeoSD (a Epic não deixa ler as conquistas fora do app dela)."}
        return {**self._ach.game(appid), "supported": True, "source": "steam"}

    # ---- RetroAchievements: procurar de novo / escolher o jogo à mão ----
    def ra_rematch(self, game_id):
        g = self._retro(game_id)
        if not g:
            return {"ok": False, "msg": "Este jogo não tem conquistas no RetroAchievements."}
        if g.get("ra_game"):
            self._svc.update_game(game_id, {}, remove=("ra_game",))
            g = self._retro(game_id)
        gid, why = self._ra.rematch(g)
        return {"ok": bool(gid), "msg": "Jogo encontrado pelo arquivo!" if gid else why}

    def ra_search(self, game_id, query=""):
        from core.multidisc import split_disc
        g = self._retro(game_id)
        console = self._ra.console_of(g) if g else None
        if not console:
            return {"ok": False, "msg": "Este sistema não tem conquistas no RetroAchievements."}
        if not self._ra.configured():
            return {"ok": False, "msg": "Entre com a sua conta do RetroAchievements em Configurações → Emulação."}
        q = (query or "").strip() or split_disc(g.get("name", game_id))[0]
        try:
            items = self._ra.search(console, q)
            if not items and not query and g.get("rom_path"):  # o nome do arquivo às vezes ajuda mais
                items = self._ra.search(console, os.path.basename(g["rom_path"]))
        except Exception as e:
            logging.getLogger("neosd").info("RA busca: %s", e)
            return {"ok": False, "msg": "Não consegui falar com o RetroAchievements (internet ou chave)."}
        return {"ok": True, "query": q, "items": items, "linked": int(g.get("ra_game") or 0),
                "file": os.path.basename(g.get("rom_path", "")) if g.get("rom_path") else ""}

    def ra_link(self, game_id, ra_id):
        g = self._retro(game_id)
        if not g:
            return {"ok": False, "msg": "Este jogo não tem conquistas no RetroAchievements."}
        if ra_id:
            self._svc.update_game(game_id, {"ra_game": int(ra_id)})
        else:
            self._svc.update_game(game_id, {}, remove=("ra_game",))
        r = self._ra.game(self._retro(game_id), fresh=True)
        return {"ok": True, "hash_ok": r.get("hash_ok", True), "title": r.get("title", "")}

    def ra_versions(self, game_id):
        g = self._retro(game_id)
        gid = self._ra.game_id(g)[0] if g else None
        if not gid:
            return {"ok": False, "items": []}
        try:
            return {"ok": True, "items": self._ra.versions(gid)}
        except Exception as e:
            logging.getLogger("neosd").info("RA versões: %s", e)
            return {"ok": False, "items": []}

    # ---- RetroAchievements (conta) ----
    def ra_status(self):
        return self._ra.status()

    def ra_configure(self, data):
        data = data or {}
        st = self._ra.configure(user=data.get("user"), password=data.get("password") or None, key=data.get("key") or None,
                                hardcore=data.get("hardcore"), enabled=data.get("enabled"))
        test = self._ra.test(password=data.get("password") or None) if self._ra.configured() else {"ok": False, "msg": ""}
        return {**st, "test": test}

    def ra_test(self):
        return self._ra.test()

    # ---- sons do modo console ----
    def sfx_play(self, key):
        return self._sfx.play(str(key))

    def sfx_preload(self):
        self._sfx.preload()
        return True

    def sfx_status(self):
        return self._sfx.status()

    def sfx_set(self, key, value):
        if key == "on":
            self._app.set("sfx_on", bool(value))
        elif key == "vol":
            self._app.set("sfx_vol", max(0, min(100, int(value))))
        elif key == "intro":
            self._app.set("console_intro", bool(value))
        return self._sfx.status()

    def sfx_open_folder(self):
        st = self._sfx.status()
        try:
            Path(st["folder"]).mkdir(parents=True, exist_ok=True)
            os.startfile(st["folder"])  # type: ignore[attr-defined]
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def ach_config(self):
        return {"overlay": bool(self._app.get("ach_overlay", True)), "sound": bool(self._app.get("ach_sound", True))}

    def ach_set(self, key, value):
        if key in ("overlay", "sound"):
            self._app.set("ach_" + key, bool(value))
        return self.ach_config()

    def ach_debug(self, game_id=None, delay=0):
        """Debug: simula o desbloqueio de uma conquista REAL de um jogo da Steam (nome e ícone de verdade), passando
        pelo mesmo caminho de uma conquista nova. Nada é alterado na Steam. delay dá tempo de abrir o jogo."""
        import random
        appid = self._steam_appid(game_id) if game_id else None
        apps = [appid] if appid else [str(g.get("store_id")) for g in list(self._svc.catalog.values())
                                       if g.get("store") == "steam" and str(g.get("store_id") or "").isdigit()]
        random.shuffle(apps)
        pick = None
        for a in apps:
            sc = self._ach.schema(a)
            if sc and sc["items"]:
                u = self._ach.user(a)
                locked = [i for i in sc["items"] if not u or i["key"] not in u[0]]
                pick = (a, random.choice(locked or sc["items"]))
                break
        if not pick:  # nenhum jogo da Steam com conquistas: usa uma de exemplo
            pick = ("0", {"name": "Conquista de teste", "desc": "Simulação do NeoSD", "icon": "", "icon_gray": ""})
        delay = max(0, min(60, int(delay or 0)))

        def go():
            time.sleep(delay)
            self._announce([(pick[0], pick[1], int(time.time()))], debug=True)

        threading.Thread(target=go, daemon=True).start()
        g = next((x for x in self._svc.catalog.values() if str(x.get("store_id")) == pick[0] and x.get("store") == "steam"), {})
        return {"ok": True, "name": pick[1]["name"], "game": g.get("name", ""), "delay": delay}

    def ach_test(self):
        ok = self._overlay.show("Conquista de teste", "NeoSD · assim o aviso aparece por cima do jogo", "", "")
        return {"ok": ok, "msg": "" if ok else "O aviso por cima do jogo está desligado."}

    # ---- baixar e instalar o RetroBat oficial ----
    def retrobat_setup_status(self):
        return self._rbs.status()

    def retrobat_setup_start(self):
        ok, msg = self._rbs.start()
        return {"ok": ok, "msg": msg}

    def retrobat_setup_cancel(self):
        return {"ok": self._rbs.cancel()}

    def open_page(self, which):
        """Abre no navegador só páginas conhecidas (nunca um endereço vindo da interface)."""
        import webbrowser
        url = {"retrobat": "https://www.retrobat.org/", "retrobat_releases": self._rbs.st["page"],
               "ra_settings": "https://retroachievements.org/settings", "ra_site": "https://retroachievements.org/"}.get(which)
        if which == "update":  # página do Release (só endereços do GitHub)
            page = ((self._upd.st.get("latest") or {}).get("page") or "")
            url = page if page.startswith("https://github.com/") else None
        if url:
            webbrowser.open(url)
        return {"ok": bool(url)}

    # ---- rede: compartilhar as ROMs ----
    def net_status(self):
        return self._net.status()

    def net_enable(self, make_private=False):
        ok, msg = self._net.enable(bool(make_private))
        return {"ok": ok, "msg": msg}

    def net_disable(self):
        ok, msg = self._net.disable()
        return {"ok": ok, "msg": msg}

    def net_open(self):
        ok, msg = self._net.open_folder()
        return {"ok": ok, "msg": msg}

    def net_set_auto(self, value):
        self._app.set("net_auto_import", bool(value))
        return {"ok": True}

    # ---- AnyFSE (modo Xbox) ----
    def anyfse_status(self):
        return self._anyfse.status()

    def anyfse_install(self):
        ok, msg = self._anyfse.install()
        return {"ok": ok, "msg": msg}

    def anyfse_open(self):
        ok, msg = self._anyfse.open_settings()
        return {"ok": ok, "msg": msg}

    # ---- fundo do modo console / papel de parede ----
    def console_bg(self, game_id, w, h):
        return self._bd.game(game_id, w, h)

    def bg_config(self):
        return self._bd.config()

    def bg_set(self, key, value):
        return {"ok": self._bd.set(key, value)}

    def wallpaper(self, wall_id, w, h):
        return self._bd.wallpaper(wall_id, w, h)

    def wallpaper_add(self):
        result = self._dialog("open", ("Imagens (*.jpg;*.jpeg;*.png;*.webp;*.bmp)",), multiple=True)
        if not result:
            return {"ok": False, "msg": ""}
        added, last_err = [], ""
        for path in result:
            ok, val = self._bd.add(path)
            if ok:
                added.append(val)
            else:
                last_err = val
        if added:
            self._bd.set("wall", added[-1])
            self._bd.set("mode", "wallpaper")
        return {"ok": bool(added), "msg": last_err, "id": added[-1] if added else ""}

    def wallpaper_remove(self, wall_id):
        return {"ok": self._bd.remove(wall_id)}

    # ---- atualizações (GitHub Releases) ----
    def update_status(self):
        return self._upd.status()

    def update_check(self):
        threading.Thread(target=self._upd.check, daemon=True).start()
        return {"ok": True}

    def update_download(self):
        return {"ok": self._upd.download()}

    def update_install(self):
        ok, msg = self._upd.install("--console" if self._fullscreen else "")
        return {"ok": ok, "msg": msg}

    def update_set(self, key, value):
        if key in ("auto", "beta"):
            self._app.set("update_" + key, bool(value))
            if key == "beta":
                threading.Thread(target=self._upd.check, daemon=True).start()
        return self._upd.status()

    def app_exit(self):
        if self._window:
            self._window.destroy()

    # ---- bibliotecas do PC + primeiros passos ----
    def libraries_status(self):
        return self._libs.status()

    def libraries_scan(self, store):
        try:
            return {"items": self._libs.scan(store)}
        except Exception as e:
            return {"ok": False, "msg": f"Não consegui escanear: {e}", "items": []}

    def libraries_scan_folder(self):
        folder = self._dialog("folder")
        if not folder:
            return {"items": [], "cancelled": True}
        return {"items": self._libs.scan(folder=folder[0], store="folder")}

    def libraries_import(self, items):
        added, skipped = self._libs.import_items(items)
        if added and any(i.get("art_urls") or i.get("cover_url") for i in items):
            self._art_fetch()  # capas da Epic e da GOG baixadas em segundo plano
        if added:
            self._profiles.sync_soon(5)  # conquistas dos jogos novos entram nos troféus
        return {"ok": True, "added": added, "skipped": skipped}

    def libraries_refresh(self):
        """Instalou/desinstalou algo pela loja? (chamado ao voltar para o NeoSD; no máximo 1 vez por minuto)."""
        now = time.time()
        if now - getattr(self, "_last_refresh", 0) < 60:
            return {"ok": True, "changed": 0}
        self._last_refresh = now
        n = self._libs.refresh_owned()
        return {"ok": True, "changed": n}

    def libraries_show_owned(self, value):
        self._app.set("show_owned", bool(value))

    def get_app_state(self):
        sc = self._scraper
        rb = self._rb.root()
        return {"show_owned": self._app.get("show_owned"), "first_run": self._app.first_run, "games": len(self._svc.catalog), "emulators": len(self._svc.emulators),
                "scraper_ready": any(p.configured() for p in (sc.igdb, sc.ss, sc.sgdb)),
                "console": bool(self._fullscreen), "retrobat": bool(rb), "rb_games": sum(1 for g in self._svc.catalog.values() if g.get("launch_type") == "retrobat")}

    def about(self):
        """Versão do NeoSD e do RetroBat (seção Sobre / créditos)."""
        try:
            ver = (Path(getattr(sys, "_MEIPASS", HERE)) / "VERSION").read_text(encoding="utf-8").strip()
        except OSError:
            ver = ""
        rb = self._rb.root()
        return {"version": ver, "retrobat": self._rb.version() if rb else "", "retrobat_found": bool(rb)}

    def finish_onboarding(self):
        self._app.finish_onboarding()
        return {"ok": True}

    # ---- scraper ----
    def _safe(self, fn, *a):
        try:
            return fn(*a)
        except ScraperError as e:
            return {"ok": False, "msg": str(e)}

    def scraper_get_config(self):
        return {**self._scraper.get_config(), "pending": self._scraper.pending(),
                "running": self._scraper.batch_running()}

    def scraper_save_config(self, data):
        self._scraper.save_config(data)
        return {"ok": True}

    def scraper_test(self, provider_id):
        ok, msg = self._scraper.test(provider_id)
        return {"ok": ok, "msg": msg}

    def scraper_search(self, game_id, query=None):
        return self._safe(self._scraper.search, game_id, query)

    def scraper_preview(self, game_id, candidate):
        return self._safe(self._scraper.preview, game_id, candidate)

    def scraper_apply(self, game_id, selection):
        return self._safe(self._scraper.apply, game_id, selection)

    def scraper_batch_start(self, force=False):
        """Completar biblioteca. force=True procura de novo também quem foi procurado nos últimos 30 dias."""
        ok, msg, queue = self._scraper.batch_start(lambda p: self._emit("scraperProgress", p), bool(force))
        return {"ok": ok, "msg": msg, "total": len(queue), "queue": queue}

    def scraper_batch_cancel(self):
        self._scraper.batch_cancel()
        return {"ok": True}

    def set_fullscreen(self, value):
        if self._window and bool(value) != self._fullscreen:
            if not value and self._guard:
                self._guard.stop_boot.set()
                self._guard.games.cancel.set()
            self._window.toggle_fullscreen()
            self._fullscreen = bool(value)


def take_install_flag():
    """O instalador do NeoSD grava HKCU\\Software\\NeoSD\\InstallRetroBat=1 quando a opção do RetroBat é marcada."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\NeoSD", 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
            val = winreg.QueryValueEx(k, "InstallRetroBat")[0]
            winreg.DeleteValue(k, "InstallRetroBat")
            return bool(val)
    except (ImportError, OSError):
        return False


def neosd_in_front():
    """A janela em primeiro plano é do NeoSD? (se não for, provavelmente é o jogo)"""
    if os.name != "nt":
        return True
    try:
        u = ctypes.windll.user32
        u.GetForegroundWindow.restype = ctypes.c_void_p
        pid = ctypes.c_ulong()
        u.GetWindowThreadProcessId(ctypes.c_void_p(u.GetForegroundWindow()), ctypes.byref(pid))
        return pid.value == os.getpid()
    except Exception:
        return True


def js(window, code):
    try:
        window.evaluate_js(code)
    except Exception:
        pass  # janela fechando / página ainda carregando


def dark_titlebar(window):
    try:
        hwnd = window.native.Handle.ToInt32()
        value = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (build nova / antiga)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), attr, ctypes.byref(value), 4) == 0:
                break
    except Exception:
        pass


def setup_log():
    """Erros vão para library/neosd.log (até ~1 MB, com 1 backup) para dar pra investigar problemas."""
    import logging
    from logging.handlers import RotatingFileHandler
    if logging.getLogger("neosd").handlers:
        return
    try:
        LIBRARY.mkdir(parents=True, exist_ok=True)
        h = RotatingFileHandler(LIBRARY / "neosd.log", maxBytes=1_000_000, backupCount=1, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logging.getLogger("neosd").addHandler(h)
        logging.getLogger("neosd").setLevel(logging.INFO)
    except OSError:
        pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--console", action="store_true", help="abre direto no modo console (tela cheia)")
    parser.add_argument("--install-retrobat", action="store_true", help="baixa e instala o RetroBat oficial ao abrir")
    args, _ = parser.parse_known_args()
    setup_log()
    app = AppSettings()
    console_start = args.console or bool(app.get("start_console"))
    if not instance.acquire():  # já está aberto: só traz a janela pra frente (e pro modo console, se pedido)
        instance.signal_existing(console_start)
        return
    updater = Updater(app, DATA / "updates")
    if updater.auto() and updater.can_install() and updater.ready_file():
        # atualização já baixada: instala agora, antes de abrir (o instalador reabre o NeoSD no fim)
        updater.quit = lambda: None
        ok, msg = updater.install("--console" if console_start else "")
        if ok:
            logging.getLogger("neosd").info("abrindo o instalador da atualização e saindo")
            return
        logging.getLogger("neosd").warning("atualização ao abrir: %s", msg)
    service = GameService()
    scraper = ScraperService(service)
    libs = LibraryService(service)
    retrobat = RetroBatService(app)
    service.retrobat = libs.retrobat = retrobat
    from core.retrobat import NOT_GAME_SYSTEMS
    purged = service.purge_systems(NOT_GAME_SYSTEMS) + service.purge_duplicates()
    if purged:
        logging.getLogger("neosd").info("removidos %d itens do RetroBat que não são jogos (menu de emuladores)", purged)
    backdrop = BackdropService(app, DATA, service.art_path, MediaServer().start())
    system = SystemService(app, HERE)
    from core.companion import CompanionApp
    companions = {"physicflix": CompanionApp("physicflix", app, LIBRARY, reg=libs.reg)}
    api = Api(service, scraper, libs, app, AppsService(libs, companions=companions), system, backdrop)
    for comp in companions.values():
        comp.notify = lambda st: api._emit("companionStatus", st)
    api._anyfse = AnyFSEService(system)
    api._rb = retrobat
    from core.emuconfig import EmuConfig
    retrobat.emucfg = api._emucfg = EmuConfig(retrobat, app)
    api._net = NetworkService(app, retrobat)
    api._upd = updater
    updater.notify = lambda st: api._emit("updateStatus", st)
    updater.quit = api.app_exit
    ach = api._ach = SteamAchievements(libs.steam_root, LIBRARY)
    overlay = api._overlay = OverlayService(LIBRARY / "achicons", app)
    ra = api._ra = RetroAchievementsService(app, retrobat, LIBRARY)
    from core.profiles import ProfileService
    profiles = api._profiles = ProfileService(LIBRARY, service.catalog, ach, ra, gog=libs.gog())
    profiles.notify = lambda st: api._emit("profilesChanged", st)
    retrobat.on_launch = ra.on_launch
    discs = service.discs = api._discs = DiscService(retrobat, app, log_dir=LIBRARY)
    discs.on_launch = ra.on_launch  # conquistas por cima do jogo também nos discos
    app_dir = Path(sys.executable).parent if getattr(sys, "frozen", False) else HERE
    overlay.sfx = api._sfx = SfxService([DATA / "SFX", app_dir / "SFX"], app,
                                        bundled=UI_FILE.parent.parent / "assets" / "console-audio")
    rbsetup = api._rbs = RetroBatSetup(retrobat, DATA / "downloads", notify=lambda st: api._emit("rbSetup", st))
    window = webview.create_window("NEO SD", str(UI_FILE), js_api=api, width=1360, height=780,
                                   min_size=(1000, 640), background_color="#07070d", fullscreen=console_start)
    api._window = window
    api._fullscreen = console_start
    from core.cartridge import CartridgeSetup
    api._setup = CartridgeSetup(service, scraper)
    api._emit = lambda fn, payload: js(window, f"{fn}({json.dumps(payload)})")

    def games_changed(msg):
        js(window, f"gamesChanged({json.dumps(msg)})")

    from core.artfetch import fetch_all as fetch_art
    api._art_fetch = lambda: threading.Thread(target=fetch_art, args=(service,),
                                              kwargs={"notify": lambda: games_changed(None)}, daemon=True).start()

    def store_watch():  # instalou/desinstalou pela Steam, Epic ou GOG: atualiza sozinho
        time.sleep(15)
        api._art_fetch()  # capas que ficaram para trás (sem internet na hora de adicionar)
        while True:
            try:
                n = libs.refresh_owned()
                if n:
                    games_changed(f"{n} jogo(s) instalado(s) ou desinstalado(s) pelas lojas")
            except Exception:
                logging.getLogger("neosd").exception("atualizar lojas")
            time.sleep(600)

    def on_insert(drive):
        cart = read_cartridge(drive)
        if not cart:
            js(window, 'toast("● game.exe/game.bat não encontrado no cartão",1)')
            return
        name, is_new = service.import_cartridge(cart)
        games_changed(f"● Jogo adicionado: {cart['name']}" if is_new else f"● SD detectado: {drive.rstrip(chr(92) + '/')}")
        if is_new and scraper.cfg.get("auto_on_insert") and scraper.available():
            threading.Thread(target=auto_scrape, args=(name,), daemon=True).start()

    def auto_scrape(game_id):  # cartão novo: busca capa/sinopse/ficha sozinho (só aplica se o acerto for inequívoco)
        try:
            name = service.catalog.get(game_id, {}).get("name", game_id)
            r = scraper.auto(game_id)
        except ScraperError as e:
            return js(window, f"toast({json.dumps('Scraper: ' + str(e))},1)")
        msg = {"applied": f"● Dados de {name} completados", "review": f"● {name}: abra Buscar dados para escolher o jogo certo",
               "notfound": f"● {name}: nada encontrado online"}.get(r["status"], "")
        games_changed(msg)

    def rb_installed(root):  # RetroBat recém-instalado: já traz os jogos (o RetroBat vem com alguns gratuitos)
        try:
            new = [i for i in libs.scan("retrobat") if not i["already"]]
            added = libs.import_items(new)[0] if new else 0
        except Exception:
            logging.getLogger("neosd").exception("importar jogos do RetroBat recém-instalado")
            added = 0
        games_changed(f"● RetroBat pronto{f': {added} jogo' + ('s' if added != 1 else '') + ' adicionado' + ('s' if added != 1 else '') if added else ''}")

    rbsetup.on_installed = rb_installed

    def install_start():  # em tela cheia o instalador do RetroBat ficaria escondido atrás do NeoSD
        if api._fullscreen:
            rbsetup._was_full = True
            window.minimize()

    def install_end():
        if getattr(rbsetup, "_was_full", False):
            rbsetup._was_full = False
            on_combo()

    rbsetup.on_install_start, rbsetup.on_install_end = install_start, install_end

    def on_disc_insert(drive):  # disco no leitor: reconhece, coloca na biblioteca e destaca (como num console)
        info = discs.insert(drive)
        letter = drive.rstrip("\\")
        if not info:
            return
        if info["system"] not in PLAYABLE:
            js(window, f"toast({json.dumps('💿 ' + (info['why'] or 'Disco não reconhecido.'))},1)")
            return
        if info["system"] in RA_CONSOLES:  # identidade no RetroAchievements (conquistas e jogos de vários discos)
            info["ra_hashes"], info["ra_id"] = ra.disc_id(info["system"], drive)
        gid, name, status, disc_n = service.import_disc(info)
        is_new = status == "new"
        many = len((service.catalog.get(gid) or {}).get("disc_set") or []) > 1
        what = f"💿 {name}" + (f" · disco {disc_n}" if many or status == "joined" else "")
        games_changed(f"{what} no leitor {letter}" + ("" if info["playable"] else f" · {info['why']}"))
        running = discs.running()  # trocou de disco no meio do jogo: não mexe na tela nem abre janela
        js(window, f"discIn({json.dumps({'id': gid, 'name': name, 'playable': info['playable'], 'why': info['why'], 'need': info.get('need', ''), 'status': status, 'disc_n': disc_n, 'running': running, 'popup': is_new and not running and bool(app.get('disc_popup', True))})})")
        if is_new and scraper.cfg.get("auto_on_insert") and scraper.available():
            threading.Thread(target=auto_scrape, args=(gid,), daemon=True).start()

    def on_disc_remove(drive):
        discs.remove(drive)
        games_changed("💿 Disco retirado do leitor")

    def on_remove(_drives):
        games_changed("● SD removido")

    def on_tick(drive):
        js(window, f"sdTick({json.dumps(disk_info(drive) if drive else None)})")

    from core.fullscreen import FullscreenGuard
    fsguard = api._guard = FullscreenGuard(window, lambda: api._fullscreen)
    window.events.closed += fsguard.close
    if console_start:
        window.events.shown += fsguard.boot_focus

    def on_combo():  # Start + Back (e 2ª execução, ex.: o AnyFSE abrindo o NeoSD de novo no modo Xbox)
        try:
            fsguard.games.cancel.set()
            if api._fullscreen:
                fsguard.front()  # window.restore() tirava a janela da tela cheia
            else:
                window.restore()
                window.on_top = True
                window.on_top = False
        except Exception:
            pass
        js(window, "consoleWake()")

    def rom_watch():
        """ROMs novas nas pastas do RetroBat (copiadas pela rede, por exemplo) entram sozinhas na biblioteca.
        Arquivos alterados há menos de 30 s são ignorados até a cópia terminar."""
        window.events.loaded.wait(30)
        while True:
            try:
                if app.get("net_auto_import", True) and retrobat.root():
                    now = time.time()
                    new = [i for i in libs.scan("retrobat") if not i["already"]
                           and now - os.path.getmtime(i["rom_path"]) > 30]
                    if new:
                        added, _ = libs.import_items(new)
                        if added:
                            games_changed(f"● {added} jogo{'s' if added > 1 else ''} novo{'s' if added > 1 else ''} do RetroBat adicionado{'s' if added > 1 else ''}")
                            if scraper.cfg.get("auto_on_insert") and scraper.available():
                                for it in new[:10]:
                                    if it.get("catalog_id"):
                                        threading.Thread(target=auto_scrape, args=(it["catalog_id"],), daemon=True).start()
            except Exception:
                logging.getLogger("neosd").exception("verificação de ROMs novas")
            time.sleep(45)

    def announce(new, debug=False):
        """Mostra conquistas novas: jogo na frente -> janela própria por cima dele; NeoSD na frente -> dentro do NeoSD.
        new = [(appid, item do esquema, data)]. debug=True é a simulação de Configurações (nada muda na Steam)."""
        by_app = {str(g.get("store_id")): (gid, g) for gid, g in list(service.catalog.items()) if g.get("store") == "steam"}
        out, front = [], neosd_in_front()
        for appid, it, when in new:
            gid, g = by_app.get(appid, (None, {}))
            icon = it.get("icon") or it.get("icon_gray") or ""
            out.append({"game_id": gid, "game": g.get("name") or (ach.schema(appid) or {}).get("name", "") or "NeoSD",
                        "name": it["name"], "desc": it.get("desc", ""), "time": when, "ikey": f"{appid}_{icon}",
                        "icon": f"https://cdn.akamai.steamstatic.com/steamcommunity/public/images/apps/{appid}/{icon}" if icon else ""})
        show_unlocks(out, debug, front)

    def show_unlocks(out, debug=False, front=None):
        front = neosd_in_front() if front is None else front
        label = "CONQUISTA DESBLOQUEADA · TESTE" if debug else "CONQUISTA DESBLOQUEADA"
        shown = not front and all([overlay.show(o["name"], o["game"], o["icon"], o["ikey"], label) for o in out])
        logging.getLogger("neosd").info("conquistas %s(%s): %s", "de teste " if debug else "novas ",
                                        "por cima do jogo" if shown else "no NeoSD", [(o["game"], o["name"]) for o in out])
        api._emit("achUnlocked", {"items": out, "popup": not shown, "debug": debug})

    api._announce = announce
    def ra_announce(items):  # RetroAchievements
        show_unlocks([{"game_id": None, **i} for i in items])
        profiles.sync_soon(5)
    ra.announce = ra_announce

    def ach_watch():
        """Conquistas novas da Steam: a Steam regrava appcache/stats no instante do desbloqueio."""
        window.events.loaded.wait(30)
        while True:
            try:
                new = ach.poll()
                if new:
                    announce(new)
                    profiles.sync_soon(3)  # troféus e nível do perfil ativo
            except Exception:
                logging.getLogger("neosd").exception("verificação de conquistas")
            time.sleep(2)

    def wake_loop():  # 2ª execução pediu atenção: traz a janela e, se for o caso, entra no modo console
        while True:
            time.sleep(0.7)
            w = instance.poll_wake()
            if w and not fsguard.games.busy:
                on_combo()
                if w.get("console"):
                    js(window, "consoleBoot()")

    def boot():
        fsguard.start()
        window.events.loaded.wait(15)
        if console_start:
            js(window, "consoleBoot()")  # kiosk: sem 'sair' acidental pelo B do controle
        threading.Thread(target=wake_loop, daemon=True).start()
        if args.install_retrobat or take_install_flag():  # pedido pelo instalador do NeoSD (ou pela linha de comando)
            if not retrobat.root():
                rbsetup.start()
        threading.Thread(target=rom_watch, daemon=True).start()
        threading.Thread(target=ach_watch, daemon=True).start()
        updater.start()
        threading.Timer(20, profiles.sync).start()  # troféus que entraram com o NeoSD fechado
        threading.Thread(target=store_watch, daemon=True, name="stores").start()
        dark_titlebar(window)
        SDMonitor(on_insert, on_remove, on_tick).start()
        DiscMonitor(on_disc_insert, on_disc_remove).start()
        watch_combo(on_combo)

    webview.start(boot)


def fatal(exc):
    """Erro na abertura: registra no log e mostra uma janela (no .exe não há terminal para ver o erro)."""
    import logging
    import traceback
    logging.getLogger("neosd").error("falha ao iniciar\n%s", "".join(traceback.format_exception(exc)))
    msg = (f"O NeoSD não conseguiu abrir.\n\n{type(exc).__name__}: {exc}\n\n"
           "Se o erro falar de WebView2, instale o Microsoft Edge WebView2 Runtime "
           "(go.microsoft.com/fwlink/p/?LinkId=2124703).\n\n"
           f"Detalhes em: {LIBRARY / 'neosd.log'}")
    try:
        ctypes.windll.user32.MessageBoxW(None, msg, "NEO SD", 0x10)
    except Exception:
        print(msg, file=sys.stderr)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        setup_log()
        fatal(e)
        sys.exit(1)
