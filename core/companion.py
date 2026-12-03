"""Apps "irmãos" do NeoSD, instalados e atualizados pelo próprio NeoSD a partir dos Releases do GitHub.

PhysicFlix (github.com/vitor2kk10/PhysicFlixLauncher): launcher de filmes e séries em mídia física, do mesmo autor.
O NeoSD usa o mesmo esquema de Releases do próprio atualizador (core/updater.py): estável "v2.1.0" e teste
"v2.1.0-teste.N" (pre-release), com o instalador "PhysicFlix-Setup-*.exe" (Inno Setup).
  - Instalado?  registro ...\\Uninstall\\{9C4E2B71-5A3D-4F60-8E1B-7D2C6A0F3B95}_is1 (o AppId do instalador dele) em
                HKCU (instalação só do usuário, o padrão dele) ou HKLM, e as pastas padrão.
  - Instalar:   baixa o Setup do Release, confere tamanho e SHA-256 (digest do GitHub) e roda em silêncio, só para o
                usuário (não pede administrador):  /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS
                /CURRENTUSER /TASKS="ferramentas"   (a tarefa "ferramentas" faz ele baixar ffmpeg/dvdauthor na 1ª abertura).
  - Abrir:      PhysicFlix.exe; no modo console do NeoSD, com "--bigpicture" (o modo de controle dele).
"""
import hashlib
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path

from .updater import API, label, parse_tag

log = logging.getLogger("neosd.companion")
BUSY = ("checking", "downloading", "verifying", "installing")

APPS = {
    "physicflix": {
        "name": "PhysicFlix",
        "repo": "vitor2kk10/PhysicFlixLauncher",
        "setup": re.compile(r"^PhysicFlix-Setup-.*\.exe$", re.I),
        "appid": "{9C4E2B71-5A3D-4F60-8E1B-7D2C6A0F3B95}",
        "exe": "PhysicFlix.exe",
        "console_args": ["--bigpicture"],
        "tasks": "ferramentas",
        "about": "Filmes e séries das suas mídias físicas (DVD e Blu-ray), com cara de streaming.",
    },
}


class CompanionApp:
    def __init__(self, app_id, settings, data_dir, reg=None, http=None, popen=None, env=None, now=time.time):
        self.id, self.cfg = app_id, APPS[app_id]
        self.settings, self.dir = settings, Path(data_dir) / "companions"
        self.reg, self._http, self._popen = reg, http, popen or subprocess.Popen
        self.env = os.environ if env is None else env
        self.now = now
        self.notify = lambda st: None
        self._lock = threading.Lock()
        self.st = {"state": "idle", "msg": "", "latest": None, "done": 0, "total": 0, "checked": 0}

    # ---------- instalado? ----------
    def _key(self):
        return rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{self.cfg['appid']}_is1"

    def installed(self):
        """-> {"exe", "version"} ou None."""
        for hive in ("HKCU", "HKLM"):
            v = (self.reg.values(hive, self._key()) if self.reg else None) or {}
            loc = v.get("InstallLocation") or ""
            exe = os.path.join(loc, self.cfg["exe"]) if loc else ""
            if exe and os.path.isfile(exe):
                return {"exe": exe, "version": str(v.get("DisplayVersion") or ""), "hive": hive, "dir": loc}
        for base in (os.path.join(self.env.get("LOCALAPPDATA", ""), "Programs"), self.env.get("ProgramFiles", "")):
            exe = os.path.join(base, self.cfg["name"], self.cfg["exe"]) if base else ""
            if exe and os.path.isfile(exe):
                return {"exe": exe, "version": "", "hive": "", "dir": os.path.dirname(exe)}
        return None

    def beta(self):
        return bool(self.settings.get(f"{self.id}_beta", True))  # o pedido foi justamente as versões de teste

    def status(self):
        with self._lock:
            st = dict(self.st)
        inst = self.installed()
        st.update(id=self.id, name=self.cfg["name"], about=self.cfg["about"], repo=self.cfg["repo"],
                  installed=bool(inst), version=(inst or {}).get("version", ""), beta=self.beta(),
                  busy=st["state"] in BUSY, tag=self.settings.get(f"{self.id}_tag", ""),
                  can_install=os.name == "nt")
        if st["installed"] and st["tag"]:
            st["version_label"] = label(st["tag"])
        else:
            st["version_label"] = st["version"]
        return st

    def _set(self, **kw):
        with self._lock:
            self.st.update(kw)
        self.notify(self.status())

    # ---------- Releases ----------
    def _get(self, url, **kw):
        http = self._http
        if http is None:
            import requests as http
        return http.get(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "NeoSD-companion"}, **kw)

    def check(self):
        """-> o Release mais novo (teste incluído, se a opção estiver ligada) ou None."""
        self._set(state="checking", msg="Procurando a versão mais nova…")
        try:
            r = self._get(API.format(repo=self.cfg["repo"]), params={"per_page": 20}, timeout=15)
            if r.status_code == 404:
                self._set(state="error", msg="Repositório não encontrado ou privado (os Releases precisam ser públicos).")
                return None
            r.raise_for_status()
            rels = r.json()
        except Exception as e:
            log.info("%s: procurar versão: %s", self.id, e)
            self._set(state="error", msg="Não consegui falar com o GitHub agora (internet?).")
            return None
        best, best_key = None, None
        for rel in rels if isinstance(rels, list) else []:
            if rel.get("draft") or (rel.get("prerelease") and not self.beta()):
                continue
            key = parse_tag(rel.get("tag_name"))
            asset = next((a for a in rel.get("assets") or [] if self.cfg["setup"].match(a.get("name", ""))), None)
            if key and asset and (best_key is None or key > best_key):
                best, best_key = (rel, asset), key
        if not best:
            self._set(state="error", msg="Ainda não há um Release com o instalador do " + self.cfg["name"] + ".")
            return None
        rel, asset = best
        latest = {"tag": rel["tag_name"], "label": label(rel["tag_name"]), "test": bool(rel.get("prerelease")),
                  "notes": (rel.get("body") or "")[:3000], "name": asset["name"], "url": asset["browser_download_url"],
                  "size": int(asset.get("size") or 0), "digest": (asset.get("digest") or "").lower()}
        inst = self.installed()
        cur = self.settings.get(f"{self.id}_tag", "") if inst else ""
        if cur:
            newer = (parse_tag(cur) or ((0,),)) < best_key
        elif inst:  # instalado por fora do NeoSD: compara pela versão do Windows (sem o número do teste)
            ver = tuple(int(x) for x in re.findall(r"\d+", inst["version"]))[:3]
            newer = not ver or best_key[0][:3] > (ver + (0, 0, 0))[:3]
        else:
            newer = True
        self._set(state="available" if newer else "uptodate", latest=latest, checked=self.now(),
                  msg=(f"Versão {latest['label']} disponível." if newer else "Você está na versão mais nova."))
        return latest

    # ---------- instalar ----------
    def install(self):
        with self._lock:
            if self.st["state"] in ("downloading", "verifying", "installing"):
                return False, "Já está instalando."
        if os.name != "nt":
            return False, "Instalar só funciona no Windows."
        threading.Thread(target=self._install, daemon=True, name=f"{self.id}-install").start()
        return True, ""

    def _install(self):
        latest = self.check()
        if not latest:
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        final = self.dir / latest["name"]
        part = final.with_name(final.name + ".part")
        try:
            if not (final.is_file() and final.stat().st_size == latest["size"]):
                self._set(state="downloading", done=0, total=latest["size"], msg=f"Baixando o {self.cfg['name']} {latest['label']}…")
                with self._get(latest["url"], stream=True, timeout=30) as r:
                    r.raise_for_status()
                    done, last = 0, 0.0
                    with open(part, "wb") as f:
                        for chunk in r.iter_content(1 << 20):
                            f.write(chunk)
                            done += len(chunk)
                            if time.monotonic() - last > 0.5:
                                last = time.monotonic()
                                self._set(done=done)
                if latest["size"] and part.stat().st_size != latest["size"]:
                    raise IOError("download incompleto")
                os.replace(part, final)
            self._set(state="verifying", msg="Conferindo o arquivo…")
            if latest["digest"].startswith("sha256:"):
                h = hashlib.sha256()
                with open(final, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
                if h.hexdigest() != latest["digest"][7:]:
                    final.unlink(missing_ok=True)
                    raise IOError("o arquivo veio corrompido")
            self._set(state="installing", msg=f"Instalando o {self.cfg['name']}…")
            inst = self.installed()
            mode = "/ALLUSERS" if inst and inst.get("hive") == "HKLM" else "/CURRENTUSER"  # atualiza no mesmo lugar
            args = [str(final), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS", mode,
                    f'/TASKS={self.cfg["tasks"]}'] + ([f"/DIR={inst['dir']}"] if inst and inst.get("dir") else [])
            log.info("%s: instalando %s", self.id, subprocess.list2cmdline(args))
            proc = self._popen(args)
            code = proc.wait(timeout=900)
            if code != 0 or not self.installed():
                raise IOError(f"o instalador terminou com código {code}")
            self.settings.set(f"{self.id}_tag", latest["tag"])
            final.unlink(missing_ok=True)  # não guarda o instalador
            self._set(state="installed", msg=f"{self.cfg['name']} {latest['label']} instalado!", latest=latest)
        except Exception as e:
            log.warning("%s: instalar: %s", self.id, e)
            part.unlink(missing_ok=True)
            self._set(state="error", msg=f"Não consegui instalar ({e}).")

    # ---------- abrir ----------
    def launch(self, console=False):
        inst = self.installed()
        if not inst:
            return False, f"O {self.cfg['name']} ainda não está instalado."
        args = [inst["exe"]] + (self.cfg["console_args"] if console else [])
        try:
            self._popen(args, cwd=os.path.dirname(inst["exe"]))
        except OSError as e:
            return False, f"Não consegui abrir: {e}"
        return True, ""
