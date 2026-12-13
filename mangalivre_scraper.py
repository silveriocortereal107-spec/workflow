#!/usr/bin/env python3
"""
mangalivre_scraper.py
=====================
Percorre https://mangalivre.to (tema WordPress "Madara") e gera uma base de
dados JSON: mangas, posters, generos, capitulos e links das imagens.

Como funciona
  1. Le a lista de generos do menu.
  2. Para CADA genero comeca na pagina mais recente e segue o botao
     "Older Posts" ate a ultima pagina (guarda quais mangas cada genero tem).
  3. Percorre tambem /manga/ para apanhar mangas sem genero.
  4. Para cada manga unico: detalhes + lista de capitulos (+ imagens com --images).
  5. Incremental: nas execucoes seguintes so volta a pedir mangas com capitulos
     novos e so busca imagens de capitulos que ainda nao tem.

Saida (layout dividido, defeito):
  data/index.json         resumo de todos os mangas
  data/genres.json        generos + lista de slugs de cada genero
  data/mangas/<slug>.json manga completo (capitulos e imagens)

Guarda apenas METADADOS e LINKS. Nao descarrega imagens.

  pip install requests beautifulsoup4 lxml
  python mangalivre_scraper.py --images --workers 4 --delay 0.5 --time-limit 330
"""

import argparse
import json
import os
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib import robotparser
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE = "https://mangalivre.to/"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

PT_MONTHS = {
    "janeiro": 1, "fevereiro": 2, "marco": 3, "março": 3, "abril": 4,
    "maio": 5, "junho": 6, "julho": 7, "agosto": 8, "setembro": 9,
    "outubro": 10, "novembro": 11, "dezembro": 12,
}


# --------------------------------------------------------------------------
# Utilitarios
# --------------------------------------------------------------------------
def clean(text):
    return re.sub(r"\s+", " ", text or "").strip()


def slug_from_url(url):
    parts = [p for p in urlparse(url).path.split("/") if p]
    # /manga/<slug>/  ou  /manga/<slug>/capitulo-1/  ou /genero/<slug>/
    return parts[1] if len(parts) >= 2 else (parts[0] if parts else "")


def parse_pt_date(text):
    """Aceita '24 de junho de 2026' e 'julho 19, 2026'. Devolve 'YYYY-MM-DD' ou None."""
    t = clean(text).lower()
    m = re.search(r"(\d{1,2})\s+de\s+([a-zçã]+)\s+de\s+(\d{4})", t)
    if m:
        day, mon, year = int(m[1]), PT_MONTHS.get(m[2]), int(m[3])
    else:
        m = re.search(r"([a-zçã]+)\s+(\d{1,2}),\s*(\d{4})", t)
        if not m:
            return None
        mon, day, year = PT_MONTHS.get(m[1]), int(m[2]), int(m[3])
    if not mon:
        return None
    try:
        return datetime(year, mon, day).strftime("%Y-%m-%d")
    except ValueError:
        return None


def chapter_number(title, url=""):
    for src in (title, url):
        m = re.search(r"(\d+(?:[.,]\d+)?)", src or "")
        if m:
            try:
                return float(m[1].replace(",", "."))
            except ValueError:
                pass
    return None


def full_size_image(url):
    """Remove o sufixo '-193x278' das miniaturas do WordPress."""
    return re.sub(r"-\d{2,4}x\d{2,4}(\.\w+)$", r"\1", url or "")


def save_json(data, path):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Parsers (funcoes puras: recebem HTML, devolvem dados)
# --------------------------------------------------------------------------
def parse_genres(soup, base=BASE):
    """Lista de generos a partir dos links /genero/<slug>/ do menu."""
    seen = {}
    for a in soup.select("a[href*='/genero/']"):
        href = a.get("href", "").split("?")[0].split("#")[0]
        m = re.search(r"/genero/([^/]+)/?$", href)
        name = clean(a.get_text())
        if m and name and m[1] not in seen:
            seen[m[1]] = {"slug": m[1], "name": name, "url": urljoin(base, href)}
    return list(seen.values())


def parse_catalog(html, base=BASE):
    """Pagina de listagem (/manga/ ou /genero/x/). Devolve (itens, links_de_paginacao)."""
    soup = BeautifulSoup(html, "lxml")
    items = []
    for it in soup.select(".page-item-detail"):
        a = it.select_one(".post-title a")
        if not a:
            continue
        url = urljoin(base, a.get("href", ""))
        img = it.select_one(".item-thumb img")
        thumb = ""
        if img:
            thumb = img.get("src") or img.get("data-src") or ""
        score = it.select_one(".post-total-rating .score")
        latest = []
        for ch in it.select(".chapter-item"):
            ca = ch.select_one("a")
            if ca:
                latest.append({
                    "title": clean(ca.get_text()),
                    "url": urljoin(base, ca.get("href", "")),
                    "date": parse_pt_date(clean(ch.select_one(".post-on").get_text()))
                    if ch.select_one(".post-on") else None,
                })
        thumb_div = it.select_one(".item-thumb")
        post_id = None
        if thumb_div and thumb_div.get("data-post-id"):
            post_id = int(thumb_div["data-post-id"])
        items.append({
            "id": post_id,
            "slug": slug_from_url(url),
            "title": clean(a.get_text()),
            "url": url,
            "poster_thumb": thumb,
            "authors": [clean(x.get_text()) for x in it.select(".author a")],
            "rating": float(score.get_text()) if score and re.match(r"^[\d.]+$", clean(score.get_text())) else None,
            "adult": bool(it.select_one(".manga-title-badges.adult")),
            "latest_chapters": latest,
        })

    # links de paginacao ("Older Posts" / "Newer posts" / numeros)
    nav = []
    for a in soup.select(".nav-previous a, .nav-next a, a[rel=next], a[rel=prev], "
                         ".wp-pagenavi a, .pagination a, a.page-numbers"):
        href = a.get("href")
        if href and href != "#":
            nav.append(urljoin(base, href.split("#")[0]))
    return items, list(dict.fromkeys(nav))


def page_number(url):
    m = re.search(r"/page/(\d+)/?", urlparse(url).path)
    return int(m[1]) if m else 1


def pick_next(nav_links, next_page):
    """Escolhe, entre os links de paginacao, o da pagina `next_page`."""
    for u in nav_links:
        if page_number(u) == next_page and "m_orderby" not in u:
            return u
    return None


def parse_chapter_list(soup, base=BASE):
    """Capitulos da pagina de um manga. Tenta varios layouts (Madara)."""
    chapters = []
    seen = set()

    def add(a, date_text):
        url = urljoin(base, a.get("href", ""))
        if not url or url in seen or "/capitulo" not in url and "chapter" not in url:
            return
        seen.add(url)
        title = clean(a.get_text())
        chapters.append({
            "number": chapter_number(title, url),
            "title": title,
            "slug": url.rstrip("/").rsplit("/", 1)[-1],
            "url": url,
            "date": parse_pt_date(date_text),
        })

    for box in soup.select(".listing-chapters-wrap .chapter-box"):
        a = box.select_one("a")
        d = box.select_one(".chapter-date")
        if a:
            add(a, d.get_text() if d else "")
    if not chapters:  # layout Madara classico
        for li in soup.select("li.wp-manga-chapter"):
            a = li.select_one("a")
            d = li.select_one(".chapter-release-date")
            if a:
                add(a, d.get_text() if d else "")
    return chapters


def parse_manga(html, url, base=BASE):
    soup = BeautifulSoup(html, "lxml")
    title_el = soup.select_one(".post-title h1")
    # remove badges (ex.: "HOT", "18+") do titulo
    if title_el:
        for b in title_el.select("span"):
            b.decompose()
    title = clean(title_el.get_text()) if title_el else ""

    fields = {}
    for item in soup.select(".post-content_item"):
        h, c = item.select_one(".summary-heading"), item.select_one(".summary-content")
        if h and c:
            fields[clean(h.get_text()).lower()] = c

    def links(key):
        el = fields.get(key)
        return [clean(a.get_text()) for a in el.select("a")] if el else []

    def text(key):
        el = fields.get(key)
        return clean(el.get_text(" ")) if el else None

    og = soup.select_one("meta[property='og:image']")
    thumb_el = soup.select_one(".summary_image img")
    thumb = thumb_el.get("src", "") if thumb_el else ""
    poster = og["content"] if og and og.get("content") else full_size_image(thumb)

    bg = soup.select_one(".profile-manga")
    banner = None
    if bg and bg.get("style"):
        m = re.search(r"url\(([^)]+)\)", bg["style"])
        banner = m[1].strip("'\" ") if m else None

    # descricao: tira paragrafos de SEO do proprio site
    desc_parts = []
    for p in soup.select(".description-summary .summary__content p"):
        t = clean(p.get_text(" "))
        if t and not re.search(r"manga\s*livre|mangalivre", t, re.I):
            desc_parts.append(t)

    year = None
    if "lançamento" in fields:
        m = re.search(r"\b(19|20)\d{2}\b", fields["lançamento"].get_text())
        year = int(m[0]) if m else None

    bookmark = soup.select_one(".wp-manga-action-button[data-post]")
    post_id = int(bookmark["data-post"]) if bookmark and bookmark["data-post"].isdigit() else None
    score = soup.select_one(".post-total-rating .score")

    genres = [{"name": n, "slug": slug_from_url(a.get("href", ""))}
              for a in (fields["categorias"].select("a") if "categorias" in fields else [])
              for n in [clean(a.get_text())]]

    chapters = parse_chapter_list(soup, base)

    return {
        "id": post_id,
        "slug": slug_from_url(url),
        "title": title,
        "url": url,
        "alt_titles": [t.strip() for t in re.split(r"[;,]", text("nome alternativo") or "") if t.strip()],
        "poster": poster,
        "poster_thumb": thumb,
        "banner": banner,
        "authors": links("autor(es)"),
        "artists": links("artista(s)"),
        "genres": genres,
        "type": text("tipo"),
        "status": text("status"),
        "release_year": year,
        "rating": float(score.get_text()) if score and re.match(r"^[\d.]+$", clean(score.get_text())) else None,
        "ranking_text": text("avaliação"),
        "adult": any(g["slug"] in ("adulto", "18") for g in genres),
        "description": "\n\n".join(desc_parts) or None,
        "chapters": chapters,
        "_page_has_chapters": bool(chapters),
    }


def parse_chapter_pages(html):
    """Pagina de leitura -> lista de URLs das imagens."""
    soup = BeautifulSoup(html, "lxml")
    imgs = soup.select(".reading-content img.wp-manga-chapter-img") or soup.select(".reading-content img")
    pages = []
    for i, img in enumerate(imgs):
        src = clean(img.get("data-src") or img.get("data-lazy-src") or img.get("src") or "")
        if src and not src.startswith("data:"):
            pages.append({"page": i + 1, "url": src})
    h1 = soup.select_one("#chapter-heading")
    return {"title": clean(h1.get_text()) if h1 else None, "pages": pages}


# --------------------------------------------------------------------------
# Rede (thread-safe, com limite global de pedidos)
# --------------------------------------------------------------------------
class BlockedError(RuntimeError):
    pass


class RobotsError(BlockedError):
    pass


class Fetcher:
    def __init__(self, delay=1.0, retries=4, timeout=30, respect_robots=True):
        self.delay, self.retries, self.timeout = delay, retries, timeout
        self._tl = threading.local()
        self._lock = threading.Lock()
        self._next_slot = 0.0
        self.rp = self._load_robots() if respect_robots else None

    @property
    def session(self):
        if not hasattr(self._tl, "s"):
            s = requests.Session()
            s.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "pt-PT,pt;q=0.9"})
            self._tl.s = s
        return self._tl.s

    def _load_robots(self):
        """Le o robots.txt segundo o RFC 9309: 200 = aplicar regras; 4xx = sem regras
        (ex.: 403 de bloqueio de IP nao e uma regra do site); 5xx/erro = parar."""
        url = urljoin(BASE, "robots.txt")
        status, text = None, ""
        for attempt in range(3):
            try:
                r = self.session.get(url, timeout=self.timeout)
                status, text = r.status_code, r.text
                if status < 500:
                    break
            except requests.RequestException:
                status = None
            time.sleep(2 * (attempt + 1))
        if status == 200:
            rp = robotparser.RobotFileParser()
            rp.parse(text.splitlines())
            if rp.can_fetch(USER_AGENT, BASE):
                log("[robots] robots.txt lido (HTTP 200): acesso permitido")
            else:
                shown = "\n".join("    " + l for l in text.splitlines()[:12])
                log("[robots] robots.txt (HTTP 200) NAO permite este acesso. Conteudo:\n" + shown)
            return rp
        if status is not None and 400 <= status < 500:
            hint = (" Um 403 aqui costuma ser bloqueio do IP do servidor (Cloudflare), nao uma regra do site."
                    if status in (401, 403) else "")
            log(f"[robots] robots.txt devolveu HTTP {status}: sem regras utilizaveis.{hint} A continuar.")
            return None
        raise RobotsError(f"Nao consegui ler o robots.txt (estado: {status}). Por prudencia, parei.")

    def allowed(self, url):
        return self.rp is None or self.rp.can_fetch(USER_AGENT, url)

    def _wait(self):
        with self._lock:
            now = time.time()
            start = max(now, self._next_slot)
            self._next_slot = start + self.delay + random.uniform(0, self.delay * 0.3)
        if start > now:
            time.sleep(start - now)

    def request(self, method, url, **kw):
        if not self.allowed(url):
            raise RobotsError(
                f"O robots.txt do site nao permite aceder a {url}. Parei e nao fiz o pedido. "
                "A opcao --ignore-robots existe, mas passa por cima do pedido do site: decisao tua.")
        last = None
        for attempt in range(1, self.retries + 1):
            self._wait()
            try:
                r = self.session.request(method, url, timeout=self.timeout, **kw)
                if r.status_code in (429, 503):
                    back = int(r.headers.get("Retry-After", 5 * attempt)) if str(
                        r.headers.get("Retry-After", "")).isdigit() else 5 * attempt
                    log(f"  [!] {r.status_code} em {url} - a esperar {back}s")
                    time.sleep(back)
                    continue
                if r.status_code == 404:
                    raise FileNotFoundError(url)
                if r.status_code == 403:
                    raise BlockedError(
                        f"403 em {url}: o site bloqueou este IP (comum em servidores/CI com Cloudflare).")
                r.raise_for_status()
                r.encoding = r.encoding or "utf-8"
                return r.text
            except (FileNotFoundError, BlockedError):
                raise
            except requests.RequestException as e:
                last = e
                time.sleep(2 ** attempt)
        raise RuntimeError(f"falhou apos {self.retries} tentativas: {url} ({last})")

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def post(self, url, **kw):
        return self.request("POST", url, **kw)


def log(msg):
    print(msg, flush=True)


# --------------------------------------------------------------------------
# Armazenamento
#   split : <out-dir>/index.json + genres.json + mangas/<slug>.json   (recomendado)
#   single: um unico ficheiro com tudo
# --------------------------------------------------------------------------
def summarize(m):
    chs = m.get("chapters", [])
    last = chs[-1] if chs else {}
    return {
        "id": m.get("id"), "slug": m["slug"], "title": m["title"], "url": m["url"],
        "poster": m.get("poster"), "poster_thumb": m.get("poster_thumb"),
        "authors": m.get("authors", []), "genres": m.get("genres", []),
        "type": m.get("type"), "status": m.get("status"),
        "release_year": m.get("release_year"), "rating": m.get("rating"),
        "adult": m.get("adult"),
        "chapter_count": len(chs),
        "chapters_with_pages": sum(1 for c in chs if c.get("pages")),
        "last_chapter": last.get("title"), "last_chapter_date": last.get("date"),
        "scraped_at": m.get("scraped_at"),
        "file": f"mangas/{m['slug']}.json",
    }


def read_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except (json.JSONDecodeError, OSError) as e:
            log(f"[!] {path} ilegivel ({e}) - a ignorar")
    return default


class SplitStore:
    def __init__(self, root):
        self.root = root
        os.makedirs(os.path.join(root, "mangas"), exist_ok=True)
        self.index = {e["slug"]: e for e in read_json(os.path.join(root, "index.json"), {}).get("mangas", [])}
        g = read_json(os.path.join(root, "genres.json"), {})
        self.genres, self.genre_index = g.get("genres", []), g.get("genre_index", {})
        self._dirty, self._last_flush = False, time.time()

    def summaries(self):
        return list(self.index.values())

    def get(self, slug):
        return read_json(os.path.join(self.root, "mangas", f"{slug}.json"), None)

    def put(self, m):
        save_json(m, os.path.join(self.root, "mangas", f"{m['slug']}.json"))
        self.index[m["slug"]] = summarize(m)
        self._dirty = True
        if time.time() - self._last_flush > 60:
            self.flush()

    def set_genres(self, genres, genre_index):
        self.genres, self.genre_index = genres, genre_index
        save_json({"genres": genres, "genre_index": genre_index}, os.path.join(self.root, "genres.json"))

    def flush(self, final=False):
        if self._dirty or final:
            mangas = sorted(self.index.values(), key=lambda e: e["title"].lower())
            save_json({"source": BASE, "generated_at": now_iso(), "total_mangas": len(mangas),
                       "mangas": mangas}, os.path.join(self.root, "index.json"))
            self._dirty, self._last_flush = False, time.time()


class SingleStore:
    def __init__(self, path):
        self.path = path
        db = read_json(path, {})
        self.mangas = {m["slug"]: m for m in db.get("mangas", [])}
        self.genres, self.genre_index = db.get("genres", []), db.get("genre_index", {})
        self._dirty, self._last_flush = False, time.time()

    def summaries(self):
        return list(self.mangas.values())

    def get(self, slug):
        return self.mangas.get(slug)

    def put(self, m):
        self.mangas[m["slug"]] = m
        self._dirty = True
        if time.time() - self._last_flush > 120:
            self.flush()

    def set_genres(self, genres, genre_index):
        self.genres, self.genre_index = genres, genre_index
        self._dirty = True

    def flush(self, final=False):
        if self._dirty or final:
            mangas = sorted(self.mangas.values(), key=lambda m: m["title"].lower())
            save_json({"source": BASE, "generated_at": now_iso(), "total_mangas": len(mangas),
                       "genres": self.genres, "genre_index": self.genre_index, "mangas": mangas}, self.path)
            self._dirty, self._last_flush = False, time.time()


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Crawl
# --------------------------------------------------------------------------
class Deadline:
    def __init__(self, minutes):
        self.t = time.time() + minutes * 60 if minutes else None

    def over(self):
        return self.t is not None and time.time() >= self.t


def crawl_listing(f, root_url, deadline, max_pages=None, label=""):
    """Percorre uma listagem do mais recente ao mais antigo, seguindo 'Older Posts'
    ate a ultima pagina. Devolve a lista (ordenada) de entradas do catalogo."""
    root = root_url if root_url.endswith("/") else root_url + "/"
    url, page, seen, entries = root, 1, set(), []
    while url:
        if deadline.over():
            log(f"  [tempo] listagem {label} interrompida na pagina {page}")
            return entries, False
        try:
            html = f.get(url)
        except FileNotFoundError:
            break
        items, nav = parse_catalog(html)
        new = [i for i in items if i["slug"] not in seen]
        if not new:
            break
        for i in new:
            seen.add(i["slug"])
            entries.append(i)
        log(f"  [{label}] pagina {page}: {len(items)} itens ({len(entries)} total)")
        page += 1
        if max_pages and page > max_pages:
            break
        nxt = pick_next(nav, page)
        if nxt is None:
            if nav:        # ha navegacao mas sem 'Older Posts' -> ultima pagina
                break
            nxt = f"{root}page/{page}/"   # sem navegacao visivel: tenta a seguinte
        url = nxt
    return entries, True


def discover_genres(f):
    for u in (BASE, urljoin(BASE, "manga/")):
        try:
            g = parse_genres(BeautifulSoup(f.get(u), "lxml"))
            if g:
                return g
        except FileNotFoundError:
            pass
    return []


MANGA_URL_RE = re.compile(r"^https?://[^/]+/manga/([^/]+)/?$")
SKIP_SITEMAPS = re.compile(r"genre|genero|author|autor|artist|tag|categor|release|ano-de|page|post-sitemap|attachment", re.I)


def discover_via_sitemap(f):
    """Lista de mangas a partir do sitemap XML (Yoast: /sitemap_index.xml)."""
    index_xml = None
    for path in ("sitemap_index.xml", "wp-sitemap.xml", "sitemap.xml"):
        try:
            index_xml = f.get(urljoin(BASE, path))
            break
        except FileNotFoundError:
            continue
    if not index_xml:
        return []
    soup = BeautifulSoup(index_xml, "xml")
    children = [clean(l.get_text()) for l in soup.select("sitemap > loc")]
    if not children:                      # ja e um sitemap de URLs
        children = [None]
    entries, seen = [], set()
    for child in children:
        if child is not None and SKIP_SITEMAPS.search(child):
            continue
        xml = index_xml if child is None else f.get(child)
        for u in BeautifulSoup(xml, "xml").select("url"):
            loc = clean(u.find("loc").get_text()) if u.find("loc") else ""
            m = MANGA_URL_RE.match(loc)
            if m and m[1] not in seen:
                seen.add(m[1])
                lm = u.find("lastmod")
                entries.append({"slug": m[1], "url": loc if loc.endswith("/") else loc + "/",
                                "lastmod": clean(lm.get_text()) if lm else None,
                                "latest_chapters": []})
    entries.sort(key=lambda e: e["lastmod"] or "", reverse=True)   # mais recentes primeiro
    return entries


def discover_via_rest(f, per_page=100, max_pages=500):
    """Lista de mangas pela REST API do WordPress (so funciona se o tipo 'wp-manga'
    estiver exposto; muitos sites nao expoem)."""
    entries, seen = [], set()
    for page in range(1, max_pages + 1):
        url = urljoin(BASE, f"wp-json/wp/v2/wp-manga?per_page={per_page}&page={page}"
                            "&orderby=modified&order=desc&_fields=id,slug,link,modified,title")
        try:
            data = json.loads(f.get(url))
        except (FileNotFoundError, requests.RequestException, RuntimeError, ValueError):
            break
        if not isinstance(data, list) or not data:
            break
        for it in data:
            slug, link = it.get("slug"), it.get("link")
            if slug and link and slug not in seen:
                seen.add(slug)
                entries.append({"id": it.get("id"), "slug": slug, "url": link,
                                "lastmod": it.get("modified"), "latest_chapters": []})
    return entries


def needs_detail(old, entry, refresh, recheck_days=7):
    """So volta a pedir a pagina do manga se for novo, tiver capitulos novos,
    o sitemap indicar alteracao ou os dados forem antigos."""
    if refresh or not old or not old.get("chapters"):
        return True
    known = {c["url"] for c in old["chapters"]}
    if any(c["url"] not in known for c in entry.get("latest_chapters", [])):
        return True
    if entry.get("lastmod") and entry["lastmod"] != old.get("source_lastmod"):
        return True
    if recheck_days and old.get("scraped_at"):
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(old["scraped_at"])
            if age.days >= recheck_days:
                return True
        except ValueError:
            return True
    return False


def rebuild_genre_index(store, genres):
    idx = {}
    for e in store.summaries():
        for g in e.get("genres", []):
            idx.setdefault(g["slug"], []).append(e["slug"])
    known = {g["slug"] for g in genres}
    for slug, name in {g["slug"]: g["name"] for e in store.summaries() for g in e.get("genres", [])}.items():
        if slug not in known:
            genres.append({"slug": slug, "name": name, "url": urljoin(BASE, f"genero/{slug}/")})
    for g in genres:
        g["manga_count"] = len(idx.get(g["slug"], []))
    return genres, idx


def fetch_manga(f, url, existing=None, lastmod=None):
    m = parse_manga(f.get(url), url)
    m["source_lastmod"] = lastmod
    if not m["chapters"]:   # fallback AJAX do Madara
        try:
            ajax = f.post(urljoin(url, "ajax/chapters/"), headers={"X-Requested-With": "XMLHttpRequest"})
            m["chapters"] = parse_chapter_list(BeautifulSoup(ajax, "lxml"))
        except Exception as e:
            log(f"  [!] sem capitulos via AJAX: {e}")
    m.pop("_page_has_chapters", None)
    old = {c["url"]: c for c in (existing or {}).get("chapters", [])}
    for c in m["chapters"]:
        o = old.get(c["url"])
        if o and o.get("pages"):
            c["pages"], c["page_count"] = o["pages"], o.get("page_count", len(o["pages"]))
    m["chapters"].sort(key=lambda c: (c["number"] is None, c["number"] or 0))
    m["chapter_count"] = len(m["chapters"])
    m["scraped_at"] = now_iso()
    return m


def fetch_pages(f, chapter):
    data = parse_chapter_pages(f.get(chapter["url"]))
    return data["pages"]


def fill_images(f, store, m, args, deadline):
    chs = m["chapters"][-args.max_chapters:] if args.max_chapters else m["chapters"]
    todo = [c for c in chs if not c.get("pages")]
    if not todo:
        return True
    done = 0
    batch = max(1, args.workers) * 4
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        for i in range(0, len(todo), batch):
            if deadline.over():
                store.put(m)
                return False
            chunk = todo[i:i + batch]
            futs = {ex.submit(fetch_pages, f, c): c for c in chunk}
            for fut in futs:
                c = futs[fut]
                try:
                    c["pages"] = fut.result()
                    c["page_count"] = len(c["pages"])
                    done += 1
                except BlockedError:
                    raise
                except Exception as e:
                    log(f"    [!] {c['url']}: {e}")
            store.put(m)
            log(f"    {m['title']}: {done}/{len(todo)} capitulos com imagens")
    return True


def run(args, f=None):
    f = f or Fetcher(delay=args.delay, respect_robots=not args.ignore_robots)
    store = SingleStore(args.single_file) if args.single_file else SplitStore(args.out_dir)
    deadline = Deadline(args.time_limit)
    complete = True

    try:
        # ---------- 1) catalogo ----------
        catalog = {}   # slug -> entrada
        genres, rebuild = [], False
        if args.url:
            for u in args.url:
                u = u if u.endswith("/") else u + "/"
                catalog[slug_from_url(u)] = {"slug": slug_from_url(u), "url": u, "latest_chapters": []}
        else:
            genres = discover_genres(f)
            if not genres:
                raise BlockedError("Nao consegui obter a lista de generos.")
            method = args.discovery
            if args.genres:
                wanted = {g.strip() for g in args.genres.split(",")}
                genres = [g for g in genres if g["slug"] in wanted]
                if method != "pages":
                    log("[i] --genres exige percorrer as listagens: a usar discovery=pages")
                    method = "pages"
            log(f"{len(genres)} generos: " + ", ".join(g["slug"] for g in genres))

            entries = []
            if method in ("auto", "sitemap"):
                entries = discover_via_sitemap(f)
                log(f"[sitemap] {len(entries)} mangas" if entries else "[sitemap] indisponivel")
            if not entries and method in ("auto", "rest"):
                entries = discover_via_rest(f)
                log(f"[rest] {len(entries)} mangas" if entries else "[rest] indisponivel")
            if entries:
                catalog = {e["slug"]: e for e in entries}
                rebuild = True      # os generos de cada manga vem da pagina de detalhe
            elif method in ("auto", "pages"):
                log("[pages] a percorrer as listagens (Older Posts)")
                genre_index = dict(store.genre_index)
                for g in genres:
                    log(f"[genero] {g['name']} ({g['slug']})")
                    entries, ok = crawl_listing(f, g["url"], deadline, args.max_pages, g["slug"])
                    complete &= ok
                    if ok or entries:
                        genre_index[g["slug"]] = [e["slug"] for e in entries]
                    for e in entries:
                        catalog.setdefault(e["slug"], e)
                    g["manga_count"] = len(genre_index.get(g["slug"], []))
                    store.set_genres(genres, genre_index)
                    if deadline.over():
                        complete = False
                        break

                if not args.no_all_list and not deadline.over():
                    log("[lista completa] /manga/")
                    entries, ok = crawl_listing(f, urljoin(BASE, "manga/"), deadline, args.max_pages, "todos")
                    complete &= ok
                    extra = 0
                    for e in entries:
                        if e["slug"] not in catalog:
                            catalog[e["slug"]] = e
                            extra += 1
                    log(f"  {extra} mangas que nao aparecem em nenhum genero")
            else:
                raise BlockedError(f"Descoberta '{method}' sem resultados.")

        slugs = list(catalog)
        if args.max_mangas:
            slugs = slugs[:args.max_mangas]
        log(f"\n{len(slugs)} mangas unicos para processar")

        # ---------- 2) detalhes + capitulos + imagens ----------
        for n, slug in enumerate(slugs, 1):
            if deadline.over():
                complete = False
                log("[tempo] limite atingido - a guardar e a sair")
                break
            entry = catalog[slug]
            try:
                old = store.get(slug)
                if needs_detail(old, entry, args.refresh, args.recheck_days):
                    m = fetch_manga(f, entry["url"], old, entry.get("lastmod"))
                    m["adult"] = m["adult"] or entry.get("adult", False)
                    store.put(m)
                    log(f"[{n}/{len(slugs)}] {m['title']} - {m['chapter_count']} capitulos"
                        + (" (atualizado)" if old else ""))
                else:
                    m = old
                    if not args.images:
                        continue
                if args.images:
                    if not fill_images(f, store, m, args, deadline):
                        complete = False
                        break
            except BlockedError:
                raise
            except Exception as e:
                log(f"[!] {slug}: {e}")
    finally:
        if rebuild:
            g2, gi = rebuild_genre_index(store, genres)
            store.set_genres(g2, gi)
        store.flush(final=True)

    log("\nConcluido." if complete else "\nParcial: volta a correr para continuar (retoma sozinho).")
    return complete


def build_parser():
    ap = argparse.ArgumentParser(description="Gera uma base de dados JSON do Manga Livre.")
    ap.add_argument("--out-dir", default="data", help="pasta de saida (layout dividido, defeito: data)")
    ap.add_argument("--single-file", help="em vez da pasta, grava tudo num unico JSON")
    ap.add_argument("--discovery", choices=["auto", "sitemap", "rest", "pages"], default="auto",
                    help="como listar os mangas: sitemap XML, REST API, ou paginas (Older Posts). "
                         "auto = sitemap > rest > pages")
    ap.add_argument("--recheck-days", type=int, default=7,
                    help="refazer a pagina de mangas nao atualizados ha N dias (0 = nunca; defeito 7)")
    ap.add_argument("--genres", help="so estes generos, separados por virgula (ex.: acao,isekai). Omitir = todos")
    ap.add_argument("--url", action="append", help="URL de um manga (repetivel); ignora generos")
    ap.add_argument("--no-all-list", action="store_true", help="nao percorrer /manga/ no fim")
    ap.add_argument("--max-pages", type=int, help="limite de paginas por listagem (testes)")
    ap.add_argument("--max-mangas", type=int, help="limite de mangas (testes)")
    ap.add_argument("--images", action="store_true", help="obter links das imagens de cada capitulo")
    ap.add_argument("--max-chapters", type=int, help="so os N capitulos mais recentes de cada manga")
    ap.add_argument("--refresh", action="store_true", help="refazer a pagina de todos os mangas")
    ap.add_argument("--workers", type=int, default=1, help="pedidos de capitulos em paralelo (defeito 1)")
    ap.add_argument("--delay", type=float, default=1.0, help="segundos minimos entre pedidos (defeito 1.0)")
    ap.add_argument("--time-limit", type=float, help="minutos maximos; guarda e sai com codigo 0")
    ap.add_argument("--ignore-robots", action="store_true", help="nao consultar robots.txt")
    return ap


def main():
    args = build_parser().parse_args()
    try:
        run(args)
    except BlockedError as e:
        log(f"\nERRO: {e}")
        sys.exit(2)
    except KeyboardInterrupt:
        log("\nInterrompido (dados guardados).")
        sys.exit(130)


if __name__ == "__main__":
    main()
