#!/usr/bin/env python3
"""Crawler público para sites WordPress/WP-Manga. Gera uma base JSON.

Não contorna CAPTCHA, autenticação, paywalls ou bloqueios. Respeita robots.txt.
"""
import argparse, json, re, sys, time, hashlib
from collections import deque
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse, urldefrag, urlunparse, parse_qsl, urlencode
import xml.etree.ElementTree as ET
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup
from urllib.robotparser import RobotFileParser

UA = 'MangaMetadataCrawler/2.0 (+GitHub Actions; public metadata indexer)'
MANGA_RE = re.compile(r'^/manga/([^/]+)/?$', re.I)
CHAPTER_RE = re.compile(r'^/manga/([^/]+)/capitulo-([^/]+)/?$', re.I)


def norm(url, keep_query=False):
    if not url: return ''
    url = urldefrag(url.strip())[0]
    p = urlparse(url)
    query = urlencode(sorted(parse_qsl(p.query, keep_blank_values=True))) if keep_query else ''
    path = re.sub(r'/+', '/', p.path or '/')
    if not path.endswith('/'): path += '/'
    return urlunparse((p.scheme.lower(), p.netloc.lower(), path, '', query, ''))


def slug_from_manga_url(url):
    m = MANGA_RE.match(urlparse(url).path)
    return m.group(1) if m else None


class MangaCrawler:
    def __init__(self, base, delay=1.0, timeout=30, max_pages=0, max_mangas=0):
        self.base = norm(base)
        self.host = urlparse(self.base).netloc.lower()
        self.delay, self.timeout = max(0.25, delay), timeout
        self.max_pages, self.max_mangas = max_pages, max_mangas
        self.last_request = 0.0
        self.visited_pages, self.errors = set(), []
        self.session = requests.Session()
        self.session.headers.update({'User-Agent': UA, 'Accept-Language': 'pt-PT,pt;q=0.9,en;q=0.7'})
        retry = Retry(total=4, connect=4, read=3, backoff_factor=1.5,
                      status_forcelist=(429, 500, 502, 503, 504),
                      allowed_methods=frozenset(['GET']))
        self.session.mount('https://', HTTPAdapter(max_retries=retry))
        self.session.mount('http://', HTTPAdapter(max_retries=retry))
        self.robots = RobotFileParser()
        self.robots.set_url(urljoin(self.base, 'robots.txt'))
        try:
            self.robots.read(); self.robots_available = True
        except Exception:
            self.robots_available = False

    def same_host(self, url):
        return urlparse(url).netloc.lower() == self.host

    def allowed(self, url):
        return self.same_host(url) and (not self.robots_available or self.robots.can_fetch(UA, url))

    def get_response(self, url):
        url = norm(url, keep_query=True)
        if not self.allowed(url):
            return None
        wait = self.delay - (time.time() - self.last_request)
        if wait > 0: time.sleep(wait)
        try:
            r = self.session.get(url, timeout=self.timeout)
            self.last_request = time.time()
            if r.status_code in (401, 403, 429):
                self.errors.append({'url': url, 'error': f'HTTP {r.status_code}'}); return None
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            self.errors.append({'url': url, 'error': str(e)[:300]})
            print(f'[WARN] {url}: {e}', file=sys.stderr)
            return None

    def soup(self, url):
        r = self.get_response(url)
        if not r or 'html' not in r.headers.get('Content-Type', '').lower(): return None
        return BeautifulSoup(r.text, 'html.parser')

    def abs_url(self, value, page):
        if not value: return None
        value = value.strip()
        if value.startswith(('data:', 'javascript:', 'mailto:', '#')): return None
        u = urljoin(page, value)
        return u if urlparse(u).scheme in ('http', 'https') else None

    def image_url(self, img, page):
        if not img: return None
        for key in ('data-src', 'data-lazy-src', 'data-original', 'data-lazy', 'data-original-src', 'src'):
            v = img.get(key)
            if v and not v.startswith('data:'): return self.abs_url(v, page)
        srcset = img.get('data-srcset') or img.get('srcset')
        if srcset:
            parts = [x.strip().split()[0] for x in srcset.split(',') if x.strip()]
            if parts: return self.abs_url(parts[-1], page)
        return None

    def sitemap_urls(self):
        """Lê sitemap_index/wp-sitemap/sitemap recursivamente, sem limite fixo de sub-sitemaps."""
        queue = deque(urljoin(self.base, x) for x in
                      ('wp-sitemap.xml', 'sitemap_index.xml', 'sitemap.xml'))
        seen_maps, urls = set(), set()
        while queue:
            sm = queue.popleft()
            if sm in seen_maps or not self.same_host(sm): continue
            seen_maps.add(sm)
            r = self.get_response(sm)
            if not r: continue
            try:
                root = ET.fromstring(r.content)
                tag = root.tag.lower()
                locs = [e.text.strip() for e in root.iter()
                        if e.tag.lower().endswith('}loc') and e.text]
                if tag.endswith('sitemapindex'):
                    for loc in locs:
                        if self.same_host(loc) and loc not in seen_maps: queue.append(loc)
                else:
                    for loc in locs:
                        u = norm(loc, keep_query=True)
                        if self.same_host(u): urls.add(u)
            except ET.ParseError:
                continue
        print(f'[INFO] Sitemaps: {len(seen_maps)}; URLs indexados: {len(urls)}')
        return urls

    def discover(self):
        sitemap = self.sitemap_urls()
        manga_urls, chapter_urls, listing_urls = set(), set(), set()
        genre_urls = set()
        # Sitemaps são uma fonte de descoberta, não presumimos que incluam tudo.
        for u in sitemap:
            path = urlparse(u).path
            mm, cm = MANGA_RE.match(path), CHAPTER_RE.match(path)
            if mm: manga_urls.add(norm(u))
            elif cm:
                chapter_urls.add(norm(u)); manga_urls.add(norm(urljoin(self.base, f'manga/{cm.group(1)}/')))
            elif '/genero/' in path or '/genre/' in path: genre_urls.add(norm(u))

        seeds = [urljoin(self.base, 'manga/'), self.base] + sorted(genre_urls)
        queue = deque(norm(x, keep_query=True) for x in seeds)
        # Segue listagens e paginação. Detalhes são recolhidos numa segunda fase.
        while queue:
            if self.max_pages and len(self.visited_pages) >= self.max_pages: break
            u = queue.popleft()
            key = norm(u)  # ordenações diferentes da mesma listagem não precisam repetir
            if key in self.visited_pages or not self.allowed(u): continue
            self.visited_pages.add(key)
            s = self.soup(u)
            if not s: continue
            for a in s.select('a[href]'):
                target = self.abs_url(a.get('href'), u)
                if not target or not self.same_host(target): continue
                p = urlparse(target).path
                cm, mm = CHAPTER_RE.match(p), MANGA_RE.match(p)
                if cm:
                    chapter_urls.add(norm(target)); manga_urls.add(norm(urljoin(self.base, f'manga/{cm.group(1)}/')))
                elif mm:
                    manga_urls.add(norm(target))
                elif re.search(r'/(genero|genre)/[^/]+(?:/page/\d+)?/?$', p, re.I):
                    genre_urls.add(norm(target)); queue.append(norm(target, keep_query=True))
                elif re.search(r'/(manga|genero/[^/]+|genre/[^/]+)/page/\d+/?$', p, re.I):
                    queue.append(norm(target, keep_query=True))
            # Detecta links de paginação sem depender exclusivamente do nome do URL.
            for a in s.select('.pagination a[href], .nav-links a[href], a.next.page-numbers[href], a[rel="next"][href]'):
                target = self.abs_url(a.get('href'), u)
                if target and self.same_host(target): queue.append(norm(target, keep_query=True))
            if self.max_mangas and len(manga_urls) >= self.max_mangas: break
        print(f'[INFO] Listagens visitadas: {len(self.visited_pages)}')
        print(f'[INFO] Mangás descobertos: {len(manga_urls)}; capítulos descobertos: {len(chapter_urls)}')
        return sorted(manga_urls), sorted(chapter_urls)

    def parse_manga(self, url):
        s = self.soup(url)
        if not s: return None
        can = s.select_one('link[rel="canonical"]')
        page = self.abs_url(can.get('href'), url) if can else url
        title_el = s.select_one('.post-title h1, .post-title, h1')
        title = title_el.get_text(' ', strip=True) if title_el else (s.title.get_text(' ', strip=True) if s.title else '')
        poster = None
        for sel in (' .summary_image img', '.summary_image img', '.manga-thumb img', '.post-thumbnail img'):
            img = s.select_one(sel.strip())
            if img:
                poster = self.image_url(img, page)
                if poster: break
        if not poster:
            og = s.select_one('meta[property="og:image"]')
            if og: poster = self.abs_url(og.get('content'), page)
        desc_el = s.select_one('.summary__content, .description-summary, .manga-excerpt, .summary-content')
        description = desc_el.get_text(' ', strip=True) if desc_el else ''
        genres = list(dict.fromkeys(a.get_text(' ', strip=True) for a in
                       s.select('.genres-content a, .manga-genres a, a[href*="/genero/"], a[href*="/genre/"]')
                       if a.get_text(strip=True)))
        meta = {}
        for item in s.select('.post-content_item'):
            lab = item.select_one('.summary-heading')
            val = item.select_one('.summary-content')
            if lab and val:
                key = lab.get_text(' ', strip=True).strip(':').lower()
                values = [a.get_text(' ', strip=True) for a in val.select('a') if a.get_text(strip=True)]
                meta[key] = values or [val.get_text(' ', strip=True)]
        def meta_values(*terms):
            out=[]
            for k,v in meta.items():
                if any(t in k for t in terms): out.extend(x for x in v if x)
            return list(dict.fromkeys(out))
        chapters = {}
        for a in s.select('a[href]'):
            h = self.abs_url(a.get('href'), page)
            if not h: continue
            cm = CHAPTER_RE.match(urlparse(h).path)
            if cm and cm.group(1) == slug_from_manga_url(page):
                n = cm.group(2)
                chapters[norm(h)] = {'number': n, 'title': a.get_text(' ', strip=True) or f'Capítulo {n}',
                                     'url': norm(h), 'images': []}
        return {'id': slug_from_manga_url(page) or slug_from_manga_url(url),
                'title': title, 'url': norm(page), 'poster': poster,
                'description': description, 'genres': genres,
                'authors': meta_values('autor', 'author'),
                'artists': meta_values('artista', 'artist', 'desenh'),
                'status': meta_values('status'),
                'alternative_titles': meta_values('alternativo', 'alternative'),
                'chapters': list(chapters.values())}

    def parse_chapter(self, url):
        s = self.soup(url)
        if not s: return []
        images=[]
        for selector in ('img.wp-manga-chapter-img', '.reading-content img', '.chapter-content img', '.page-break img'):
            for img in s.select(selector):
                u = self.image_url(img, url)
                if u and u not in images: images.append(u)
            if images: break
        return images

    def run(self):
        manga_urls, chapter_urls = self.discover()
        records={}
        for i,u in enumerate(manga_urls,1):
            print(f'[MANGA {i}/{len(manga_urls)}] {u}')
            item=self.parse_manga(u)
            if item and item.get('id'): records[item['id']]=item
        # Incorpora capítulos encontrados em sitemap/listagens mesmo que a página do mangá não os liste.
        for cu in chapter_urls:
            cm=CHAPTER_RE.match(urlparse(cu).path)
            if not cm: continue
            slug,num=cm.groups()
            if slug not in records:
                records[slug]={'id':slug,'title':slug.replace('-',' ').title(),
                    'url':norm(urljoin(self.base,f'manga/{slug}/')),'poster':None,
                    'description':'','genres':[],'authors':[],'artists':[],'status':[],
                    'alternative_titles':[],'chapters':[]}
            rec=records[slug]
            if not any(c['url']==cu for c in rec['chapters']):
                rec['chapters'].append({'number':num,'title':f'Capítulo {num}','url':cu,'images':[]})
        total=sum(len(x['chapters']) for x in records.values())
        done=0
        for rec in records.values():
            rec['chapters'].sort(key=lambda c: [int(x) if x.isdigit() else x.lower() for x in re.split(r'(\d+)',c['number'])])
            for ch in rec['chapters']:
                print(f'[CAPÍTULO {done+1}/{total}] {rec["id"]} {ch["number"]}')
                ch['images']=self.parse_chapter(ch['url']); done+=1
        manga_list=sorted(records.values(),key=lambda x:x['title'].casefold())
        result={'source':self.base,'generated_at':datetime.now(timezone.utc).isoformat(),
          'crawler':{'pages_visited':len(self.visited_pages),'manga_count':len(manga_list),
                     'chapter_count':total,'chapters_processed':done,
                     'chapters_with_images':sum(bool(c['images']) for m in manga_list for c in m['chapters']),
                     'errors_count':len(self.errors),'robots_txt_found':self.robots_available,
                     'limited_by_max_pages':bool(self.max_pages and len(self.visited_pages)>=self.max_pages)},
          'manga_count':len(manga_list),'mangas':manga_list,'errors':self.errors,
          'notice':'Índice das páginas públicas acessíveis e descobertas. Não é possível garantir cobertura absoluta: robots.txt, paginação dinâmica, falhas, autenticação ou bloqueios do servidor podem limitar os resultados.'}
        return result


def main():
    p=argparse.ArgumentParser(description='Crawler online WP-Manga -> JSON')
    p.add_argument('--base',default='https://mangalivre.to')
    p.add_argument('--out',default='manga_database.json')
    p.add_argument('--delay',type=float,default=1.0)
    p.add_argument('--timeout',type=int,default=30)
    p.add_argument('--max-pages',type=int,default=0,help='0 = sem limite artificial')
    p.add_argument('--max-mangas',type=int,default=0,help='0 = sem limite artificial')
    args=p.parse_args()
    crawler=MangaCrawler(args.base,args.delay,args.timeout,args.max_pages,args.max_mangas)
    data=crawler.run()
    with open(args.out,'w',encoding='utf-8') as f: json.dump(data,f,ensure_ascii=False,indent=2)
    print(f"\n[OK] JSON: {args.out} | {data['manga_count']} mangás | {data['crawler']['chapter_count']} capítulos | {data['crawler']['chapters_with_images']} capítulos com imagens | {data['crawler']['errors_count']} erros")
    if data['crawler']['errors_count'] or data['crawler']['limited_by_max_pages']:
        print('[AVISO] A recolha terminou com avisos; consulta o campo errors no JSON.')

if __name__=='__main__': main()
