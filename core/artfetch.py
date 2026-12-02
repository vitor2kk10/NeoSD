"""Baixa as capas e fundos que vêm como endereço (jogos não instalados da Epic e da GOG: "art_urls" no catálogo) e
guarda em library/<jogo>/ (capa até 600x900, fundo até 1920x1080, em JPG), como as outras artes."""
import io
import logging
import threading

from .store import LIBRARY, resolve, save_json

log = logging.getLogger("neosd.artfetch")
MAX = {"cover": (600, 900), "hero": (1920, 1080)}
_running = threading.Lock()


def fetch_all(games, http=None, notify=lambda: None):
    """Para cada jogo com "art_urls", baixa o que ainda falta. -> quantas imagens entraram."""
    if not _running.acquire(blocking=False):
        return 0
    try:
        if http is None:
            import requests as http
        from PIL import Image
        from .games import safe_name
        with games.lock:
            todo = [(k, dict(g.get("art_urls") or {})) for k, g in games.catalog.items() if g.get("art_urls")]
        got = 0
        for key, urls in todo:
            done = {}
            for role, url in urls.items():
                with games.lock:
                    g = games.catalog.get(key) or {}
                    cur = resolve(g.get(role))
                if cur and cur.is_file():
                    continue
                try:
                    r = http.get(url, timeout=25, headers={"User-Agent": "NeoSD"})
                    r.raise_for_status()
                    if len(r.content) > 25_000_000:
                        continue
                    im = Image.open(io.BytesIO(r.content)).convert("RGB")
                    im.thumbnail(MAX[role], Image.LANCZOS)
                    safe = safe_name(g.get("name", key))
                    d = LIBRARY / safe
                    d.mkdir(parents=True, exist_ok=True)
                    im.save(d / f"{role}.jpg", "JPEG", quality=88)
                    done[role] = f"library/{safe}/{role}.jpg"
                    got += 1
                except Exception as e:
                    log.info("arte de %s (%s): %s", key, role, e)
            with games.lock:
                g = games.catalog.get(key)
                if g is not None:
                    g.update(done)
                    if done or all(resolve(g.get(r)) for r in urls):
                        g.pop("art_urls", None)
            if done and got % 10 == 0:
                with games.lock:
                    save_json("catalog.json", games.catalog)
                notify()
        if got:
            with games.lock:
                save_json("catalog.json", games.catalog)
            notify()
        return got
    finally:
        _running.release()
