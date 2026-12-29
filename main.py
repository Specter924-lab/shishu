from pathlib import Path
from tempfile import SpooledTemporaryFile
from zipfile import ZipFile, BadZipFile
from fastapi import HTTPException
from html import unescape, escape
from urllib.parse import quote, parse_qsl, urlencode
import base64
import json
from fastapi.responses import StreamingResponse, RedirectResponse
from opencc import OpenCC
from functools import lru_cache

# Titles only. Never modify the original text or source URLs.
_t2s = OpenCC("t2s")
@lru_cache(maxsize=4096)
def simplified(value):
    return _t2s.convert(value)

from concurrent.futures import ThreadPoolExecutor, as_completed, Future, TimeoutError
from threading import BoundedSemaphore, Lock
from difflib import SequenceMatcher
from html.parser import HTMLParser
import re
import unicodedata
from urllib.parse import urlparse, parse_qs, urlunparse

import requests
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import reader
from fastapi import Response
from reader import reader_key, router

app = FastAPI(title="拾书")
app.include_router(router)
app.mount("/static", StaticFiles(directory="static"), name="static")

TIMEOUT = (2, 3)
SEARCH_LIMIT = 6.5
WORKERS = ThreadPoolExecutor(max_workers=32)
SLOTS = {}
SLOT_LOCK = Lock()


def source_slot(name):
    with SLOT_LOCK:
        if name not in SLOTS:
            SLOTS[name] = BoundedSemaphore(4)
        return SLOTS[name]


HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; Shishu/2.0; +https://github.com/Specter924-lab/shishu)",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.5"
}
PAN_HOSTS = (
    "pan.baidu.com", "aliyundrive.com", "alipan.com", "pan.quark.cn",
    "cloud.189.cn", "123pan.com", "pan.xunlei.com", "drive.google.com",
    "1drv.ms", "onedrive.live.com"
)

class SearchRequest(BaseModel):
    query: str
    category: str = "all"
    platform: str = "all"

def make_result(source, title, url, description="", authors=None, score=0.0):
    return {
        "source": source, "title": title or "未提供标题",
        "url": url or "", "description": description or "",
        "authors": authors or [], "_score": score
    }

def get_json(url, params=None):
    response = requests.get(url, params=params, headers=HEADERS, timeout=TIMEOUT)
    response.raise_for_status()
    return response.json()

def clean_isbn(value):
    value = re.sub(r"(?i)ISBN(?:-1[03])?\s*[:：]?", "", value or "")
    return re.sub(r"[^0-9Xx]", "", value).upper()

def is_isbn(value):
    code = clean_isbn(value)
    if len(code) == 13 and code.isdigit():
        total = sum(int(ch) * (1 if i % 2 == 0 else 3) for i, ch in enumerate(code[:12]))
        return (10 - total % 10) % 10 == int(code[-1])
    if len(code) == 10 and re.fullmatch(r"[0-9]{9}[0-9X]", code):
        total = sum((10 - i) * (10 if ch == "X" else int(ch)) for i, ch in enumerate(code))
        return total % 11 == 0
    return False

def normalize_text(value):
    value = unicodedata.normalize("NFKC", value or "").casefold()
    return "".join(ch for ch in simplified(value) if ch.isalnum())

def relevance(query, title):
    q, t = normalize_text(query), normalize_text(title)
    if not q or not t:
        return 0.0
    if q == t:
        return 1.0
    if q in t:
        return 0.96
    if t in q and len(t) >= 2:
        return 0.88
    ratio = SequenceMatcher(None, q, t).ratio()
    if len(q) >= 3:
        qgrams = {q[i:i + 2] for i in range(len(q) - 1)}
        tgrams = {t[i:i + 2] for i in range(len(t) - 1)}
        overlap = len(qgrams & tgrams) / max(1, len(qgrams))
        ratio = max(ratio, overlap * 0.82)
    return ratio

def host_matches(host, domains):
    host = (host or "").lower().split(":")[0]
    return any(host == domain or host.endswith("." + domain) for domain in domains)

def canonical_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    host = parsed.hostname.lower()
    path = re.sub(r"/+$", "", parsed.path) or "/"
    params = [(k,v) for k,v in parse_qsl(parsed.query, keep_blank_values=True)
              if not k.lower().startswith("utm_") and k.lower() not in ("from", "spm", "gclid")]
    fragment = "" if parsed.fragment == "top" else parsed.fragment
    if host_matches(host, ("qidian.com", "douban.com", "sfacg.com", "shuge.org")):
        path = path.rstrip("/") + "/"
    return urlunparse((parsed.scheme, host, path, "", urlencode(params), fragment))


def cwm_index(html):
    entries = []
    for number, raw in re.findall(
            r'<li[^>]*>\s*<a href="https://mip\.ciweimao\.com/chapter/(\d+)"[^>]*>(.*?)</a>',
            html, re.S):
        title = unescape(re.sub(r"<[^>]+>", "", raw)).strip()
        if title:
            entries.append((number, title, "icon-lock" in raw))
    return entries


@app.get("/catalog/ciweimao/{book_id}", response_class=HTMLResponse)
def mobile_catalog(book_id: str, first: bool = False):
    if not re.fullmatch(r"[0-9]{1,15}", book_id):
        raise HTTPException(404)
    detail = "https://mip.ciweimao.com/book/" + book_id
    root = "https://mip.ciweimao.com/chapter/"
    try:
        page = fetch_html(detail)
    except (requests.RequestException, ValueError):
        return RedirectResponse(detail, status_code=302)
    entries = cwm_index(page)
    if not entries:
        return RedirectResponse(detail, status_code=302)
    if first:
        start = re.search(r'href="https://mip\.ciweimao\.com/chapter/(\d+)" class="read-now"', page)
        return RedirectResponse(root + (start[1] if start else entries[0][0]), status_code=302)
    name = re.search(r"<title>(.*?)最新章节", page)
    title = escape(name[1]) if name else "刺猬猫章节目录"
    rows = "".join(f'<a href="{root}{cid}">{"🔒 " if locked else ""}{escape(label)}</a>'
                   for cid,label,locked in entries)
    return HTMLResponse(f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>{title} · 目录</title>
    <style>body{{margin:auto;max-width:640px;padding:18px;font:16px/1.6 system-ui;color:#254638;background:#f7faf8}}
    h1{{font-size:20px}}p{{font-size:14px}}a{{display:block;padding:12px 0;color:#126149;text-decoration:none;border-bottom:1px solid #deeae4}}</style>
    <h1>{title}</h1><p>刺猬猫 · {len(entries)} 条目录记录。🔒 表示原站标记为锁定，实际阅读权限以原站为准。</p>
    <a href="{detail}">原站作品页 ↗</a>{rows}</html>""")


def cwm_segments(query, platform="ciweimao"):
    parts = [s for s in re.split(r"[，,。！!？?、：:;；\s]+", query) if len(normalize_text(s)) >= 2]
    if len(parts) < 2:
        return []
    # A distinctive final phrase often survives title edits and abbreviations.
    term = parts[-1] if len(parts[-1]) >= 3 else max(parts, key=len)
    return [row for row in novels(term, platform)
            if all(normalize_text(part) in normalize_text(row["title"]) for part in parts)]


def reading_action(url):
    """Resolve only known platform detail URLs. No arbitrary proxy targets."""
    routes = [
        (r'https://m\.qidian\.com/book/(\d+)/?', '首章', 'https://m.qidian.com/chapter/{}/0/'),
        (r'https://www\.ciweimao\.com/book/(\d+)/?', '手机首章', '/catalog/ciweimao/{}?first=true'),
        (r'https://book\.qq\.com/book-detail/(\d+)/?', '首章', 'https://book.qq.com/book-read/{}/1'),
        (r'https://book\.sfacg\.com/Novel/(\d+)/?', '章节目录', 'https://book.sfacg.com/Novel/{}/MainIndex/'),
        (r'https://www\.shubl\.com/book/book_detail/(\d+)/?', '开始阅读', '/read/sd/{}'),
        (r'https://www\.hongxiu\.com/book/(\d+)/?', '试读', '/read/hongxiu/{}'),
        (r'https://www\.readnovel\.com/book/(\d+)/?', '试读', '/read/readnovel/{}'),
    ]
    for pattern, label, template in routes:
        found = re.fullmatch(pattern, url)
        if found:
            return {"label": label, "href": template.format(found[1])}
    if url.startswith("https://weread.qq.com/web/reader/"):
        return {"label": "阅读", "href": url}
    if url.startswith("https://zh.wikisource.org/wiki/"):
        return {"label": "查看原文", "href": url}
    return None


@app.get("/read/{site}/{book_id}")
def read_first(site: str, book_id: str):
    if site not in ("sd", "hongxiu", "readnovel") or not re.fullmatch(r"[0-9]{1,20}", book_id):
        raise HTTPException(404)
    if site == "sd":
        root = "https://www.shubl.com"
        detail = root + "/book/book_detail/" + book_id
        pattern = r"window\.open\('https://www\.shubl\.com(/chapter/book_chapter_detail/\d+)'\)[^>]*>\s*开始阅读"
    else:
        root = "https://www." + site + ".com"
        detail = root + "/book/" + book_id
        pattern = rf'data-firstchapterjumpurl="(/chapter/{book_id}/[0-9]+)"'
    try:
        page = requests.get(detail, headers=HEADERS, timeout=TIMEOUT, allow_redirects=False)
        if page.status_code == 200:
            first = re.search(pattern, page.content.decode("utf-8", "replace"))
            if first:
                return RedirectResponse(root + first[1], status_code=302)
    except requests.RequestException:
        pass
    return RedirectResponse(detail, status_code=302)


def wikisource(query):
    data = get_json("https://zh.wikisource.org/w/rest.php/v1/search/title", {"q": query})
    out = []
    for page in data["pages"]:
        title = simplified(page["title"])
        if "/" in title or ":" in title:
            continue
        rank = match(query, title)
        if rank and (rank == 1 or title.startswith(query + " (") or title.startswith(query + "（")):
            url = "https://zh.wikisource.org/wiki/" + quote(page["key"], safe="")
            out.append(make_result("中文维基文库", title, url, page.get("description") or "", score=rank+.09))
    return out


def merge_results(results, category):
    groups, urls = {}, {}
    for row in sorted(results, key=lambda r: -r.get("_score", 0)):
        url = canonical_url(row["url"])
        if not url:
            continue
        kind = row.get("_kind", category)
        key = urls.setdefault(url, ("share" if kind == "netdisk" else "work", normalize_text(row["title"]),
                                    normalize_text(" ".join(row["authors"]))))
        if key not in groups:
            groups[key] = {**row, "url": url, "links": []}
        card = groups[key]
        if row.get("files"):
            card["files"] = list({f["path"]: f for f in card.get("files", []) + row["files"]}.values())
        if url not in [link["url"] for link in card["links"]]:
            link = {"source": row["source"], "url": url, "kind": kind, "record": bool(row.get("record"))}
            if not link["record"]:
                key = reader_key(url)
                if key:
                    link["reader"] = key
                action = reading_action(url)
                if action:
                    link["read"] = action
                    if action["href"].startswith("/catalog/"):
                        link["catalog"] = action["href"].split("?")[0]
            card["links"].append(link)
        if row["source"] not in card["source"].split(" / "):
            card["source"] += " / " + row["source"]
        if not card["description"]:
            card["description"] = row["description"]
    for card in groups.values():
        card.pop("_score", None)
        card.pop("_kind", None)
    return list(groups.values())


def google_book_isbns(info):
    return {
        clean_isbn(identifier.get("identifier", ""))
        for identifier in info.get("industryIdentifiers", [])
        if identifier.get("type", "").startswith("ISBN")
    }

def search_books_isbn(isbn):
    results, errors = [], []
    tasks = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks.append(pool.submit(get_json, "https://www.googleapis.com/books/v1/volumes",
                                 {"q": "isbn:" + isbn, "maxResults": 20}))
        tasks.append(pool.submit(get_json, "https://openlibrary.org/search.json",
                                 {"isbn": isbn, "limit": 20, "fields": "title,author_name,isbn,key"}))
        for index, future in enumerate(tasks):
            try:
                data = future.result()
                if index == 0:
                    for item in data.get("items", []):
                        info = item.get("volumeInfo", {})
                        ids = google_book_isbns(info)
                        if isbn not in ids:
                            continue
                        results.append(make_result(
                            "Google Books · ISBN 精确匹配", info.get("title"),
                            info.get("previewLink") or info.get("infoLink"),
                            info.get("description", ""), info.get("authors", []), 1.0
                        ))
                else:
                    for item in data.get("docs", []):
                        ids = {clean_isbn(code) for code in item.get("isbn", [])}
                        if isbn not in ids:
                            continue
                        key = item.get("key", "")
                        results.append(make_result(
                            "Open Library · ISBN 精确匹配", item.get("title"),
                            "https://openlibrary.org" + key if key else "",
                            "", item.get("author_name", []), 1.0
                        ))
            except Exception:
                errors.append(("Google Books" if index == 0 else "Open Library") + "暂不可用")
    return results, errors

def search_google_books_title(query):
    data = get_json("https://www.googleapis.com/books/v1/volumes",
                    {"q": query, "maxResults": 30, "printType": "books", "orderBy": "relevance"})
    out = []
    for item in data.get("items", []):
        info = item.get("volumeInfo", {})
        title = info.get("title", "")
        score = match(query, title, info.get("authors", []))
        if not score:
            continue
        out.append(make_result("Google Books", title,
            info.get("previewLink") or info.get("infoLink"),
            info.get("description", ""), info.get("authors", []), score))
    return out

def search_open_library_title(query):
    data = get_json("https://openlibrary.org/search.json",
                    {"q": query, "limit": 40, "fields": "title,author_name,key,first_publish_year"})
    out = []
    for item in data.get("docs", []):
        title = item.get("title", "")
        score = match(query, title, item.get("author_name", []))
        if not score:
            continue
        key = item.get("key", "")
        year = item.get("first_publish_year")
        out.append(make_result("Open Library", title,
            "https://openlibrary.org" + key if key else "",
            ("首版年份：" + str(year)) if year else "", item.get("author_name", []), score))
    return out

class LinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.items, self.active, self.in_h2 = [], None, False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "")
        if tag == "h2":
            self.in_h2 = True
        if tag == "a" and ("result__a" in classes or "b_title" in classes
                           or "result-link" in classes or self.in_h2):
            self.active = {"title": "", "url": attrs.get("href", "")}

    def handle_data(self, data):
        if self.active is not None:
            self.active["title"] += data

    def handle_endtag(self, tag):
        if tag == "a" and self.active is not None:
            if self.active["title"].strip() and self.active["url"]:
                self.items.append(self.active)
            self.active = None
        if tag == "h2":
            self.in_h2 = False

def unwrap_url(url):
    if url.startswith("//"):
        url = "https:" + url
    parsed = urlparse(url)
    if host_matches(parsed.hostname, ("bing.com",)) and parsed.path == "/ck/a":
        token = parse_qs(parsed.query).get("u", [""])[0]
        if token.startswith("a1"):
            try:
                return base64.urlsafe_b64decode(token[2:] + "===").decode()
            except ValueError:
                return ""
    if host_matches(parsed.hostname, ("duckduckgo.com",)):
        return parse_qs(parsed.query).get("uddg", [url])[0]
    return url

def search_engine(engine, query):
    if engine == "DuckDuckGo":
        response = requests.post("https://html.duckduckgo.com/html/",
            data={"q": query}, headers=HEADERS, timeout=TIMEOUT)
    else:
        response = requests.get("https://www.bing.com/search",
            params={"q": query, "count": 10}, headers=HEADERS, timeout=TIMEOUT)
    response.raise_for_status()
    parser = LinkParser()
    parser.feed(response.text)
    return [(engine, row["title"].strip(), unwrap_url(row["url"]))
            for row in parser.items[:10]]

def match(query, title, authors=()):
    q, t = normalize_text(query), normalize_text(title)
    if not q or not t:
        return 0
    if q == t:
        return 1
    if q in t and len(q) >= 2:
        return (0.83 if t.startswith(q) else 0.68) + 0.13 * len(q)/len(t)
    if any(q == normalize_text(a) for a in authors):
        return 0.8
    return 0


def fetch_html(url):
    response = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    response.raise_for_status()
    if response.status_code != 200:
        raise ValueError("incomplete response")
    return response.content.decode('utf-8', 'replace')


def douban(query):
    if is_isbn(query):
        code = clean_isbn(query)
        html = fetch_html("https://book.douban.com/isbn/" + code + "/")
        meta = dict(re.findall(r'<meta property="([^"]+)" content="([^"]*)"', html))
        url = meta.get("og:url", "")
        if not re.fullmatch(r'https://book\.douban\.com/subject/\d+/?', url):
            raise ValueError("no book metadata")
        if clean_isbn(meta.get("book:isbn")) != code or not meta.get("og:title"):
            return []
        return [make_result("豆瓣读书", unescape(meta["og:title"]), url,
                            "ISBN " + code, [meta.get("book:author", "")], 1.1)]
    rows = get_json("https://book.douban.com/j/subject_suggest", {"q": query})
    out = []
    for row in rows:
        title, author = row.get("title"), row.get("author_name") or ""
        score = match(query, title, [author])
        if row.get("type") == "b" and str(row.get("id")).isdigit() and score:
            out.append(make_result("豆瓣读书", title,
                f"https://book.douban.com/subject/{row['id']}/",
                str(row.get("year") or ""), [author], score))
    return out


def weread(query, category):
    data = get_json("https://weread.qq.com/web/search/global", {"keyword": query})
    out = []
    for row in data["books"]:
        info = row["bookInfo"]
        if info.get("ispub") != (1 if category == "books" else 2):
            continue
        url = info.get("readerLink") or ""
        title = re.sub(r'（同名[^）]*原著）$', '', info.get("title", ""))
        author = info.get("author") or ""
        score = match(query, title, [author])
        if score and re.fullmatch(r'https://weread\.qq\.com/web/reader/\w+', url):
            out.append(make_result("微信读书", title, url,
                info.get("publisher") or (info.get("intro") or "")[:110], [author], score + .02))
    return out


def novels(query, platform):
    q = quote(query, safe="")
    if platform == "qidian":
        html = fetch_html("https://m.qidian.com/search?kw=" + q)
        rows = re.findall(r'href="(?:https:)?//m\.qidian\.com/(?:chapter|book)/(\d+)/[^"]*"[^>]*title="([^"]+?)在线阅读"((?:(?!</a>).)*?)</a>', html, re.S)
        author_pattern = r'searchBookAuthor[^>]*>(.*?)</p>'
        source, base = "起点中文网", "https://m.qidian.com/book/"
    else:
        html = fetch_html("https://www.ciweimao.com/get-search-book-list/0-0-0-0-0-0/全部/" + q + "/1")
        rows = re.findall(r'<p class="tit"><a href="https://www\.ciweimao\.com/book/(\d+)"[^>]*title="([^"]+)"(.*?)</p>\s*(<p>小说作者：.*?</p>)', html, re.S)
        rows = [(i,t,a) for i,t,_,a in rows]
        author_pattern = r'<a[^>]*>(.*?)</a>'
        source, base = "刺猬猫", "https://www.ciweimao.com/book/"
    if not rows and ("<title>" not in html or (platform == "qidian" and "起点中文网" not in html)):
        raise ValueError("missing results page")
    out = []
    for bid, title, block in rows:
        author = re.search(author_pattern, block, re.S)
        authors = [unescape(re.sub("<[^>]+>", "", author[1])).strip()] if author else []
        title = unescape(title)
        score = match(query, title, authors)
        if score:
            out.append(make_result(source, title, base + bid + ("/" if platform == "qidian" else ""), "", authors, score + .05))
    return out


def run_sources(jobs):
    results, errors = [], []
    with ThreadPoolExecutor(max_workers=6) as pool:
        pending = [(name, pool.submit(fn, *args)) for name, fn, *args in jobs]
        for name, future in pending:
            try:
                value = future.result()
                if isinstance(value, tuple):
                    value, warnings = value
                    errors.extend(warnings)
                results.extend(value)
            except Exception:
                errors.append(name + "暂不可用")
    return results, errors


# Source: https://www.gutenberg.org/cache/epub/feeds/pg_catalog.csv.gz
# Chinese text records only. Simplified titles are search aliases, not translations.
with Path(__file__).with_name("gutenberg-zh.tsv").open(encoding="utf8") as catalog:
    PG = {key: (simple, original) for key, simple, original in
          (line.rstrip("\n").split("\t") for line in catalog)}

def editions(query):
    aliases = {"三国演义": "三国志演义", "三國演義": "三国志演义"}
    query = aliases.get(query, query)
    out = []
    for key, (simple, original) in PG.items():
        score = max(match(query, simple), match(query, original))
        if not score:
            continue
        result = make_result("古腾堡计划", simple, f"https://www.gutenberg.org/ebooks/{key}",
                             f"原题《{original}》 · 以原文版本下载", score=score + .14)
        result["files"] = [{"type": fmt, "path": f"/download/{key}/{fmt}"}
                           for fmt in ("epub", "txt")]
        result["title_match"] = score == 1
        out.append(result)
    return out


@app.get("/download/{key}/{fmt}")
def download(key: str, fmt: str):
    if key not in PG or fmt not in ("epub", "txt"):
        raise HTTPException(404, "未收录该文件")
    suffix = "-images-3.epub" if fmt == "epub" else ".txt"
    url = f"https://www.gutenberg.org/cache/epub/{key}/pg{key}{suffix}"
    # Check the file before sending attachment headers. Never forward HTML errors.
    buf = SpooledTemporaryFile(max_size=1024*1024)
    try:
        with requests.get(url, headers=HEADERS, timeout=(5, 18), stream=True,
                          allow_redirects=False) as r:
            if r.status_code != 200:
                raise ValueError()
            for block in r.iter_content(65536):
                if buf.tell() + len(block) > 32*1024*1024:
                    raise ValueError()
                buf.write(block)
        size = buf.tell()
        buf.seek(0)
        if fmt == "epub":
            with ZipFile(buf) as doc:
                if doc.getinfo("mimetype").file_size > 64 or doc.read("mimetype").strip() != b"application/epub+zip":
                    raise ValueError()
        elif b"gutenberg" not in buf.read(4096).lower():
            raise ValueError()
        buf.seek(0)
    except (requests.RequestException, ValueError, BadZipFile, KeyError, OSError, RuntimeError):
        buf.close()
        return HTMLResponse(f'<p>文件暂时无法获取，请换一种格式或<a href="https://www.gutenberg.org/ebooks/{key}">查看原书页</a>。</p>', status_code=502)
    filename = quote(PG[key][0], safe="") + "." + fmt
    def chunks():
        try:
            while chunk := buf.read(65536):
                yield chunk
        finally:
            buf.close()
    return StreamingResponse(chunks(), media_type="application/epub+zip" if fmt == "epub" else "text/plain",
        headers={"Content-Length": str(size), "X-Content-Type-Options": "nosniff",
                 "Content-Disposition": f"attachment; filename=book-{key}.{fmt}; filename*=UTF-8''{filename}"})


def niche(query, site):
    q = quote(query, safe="")
    if site == "sf":
        page = fetch_html("https://s.sfacg.com/?Key=" + q + "&S=1")
        rows = re.findall(r'<a href="(https://book\.sfacg\.com/Novel/\d+/?)"[^>]*orange_link2">(.*?)</a></strong><br\s*/?>\s*综合信息：\s*([^/<]*)', page, re.S)
        label = "菠萝包轻小说"
    elif site == "sd":
        page = fetch_html("https://www.shubl.com/index/get_search_book_list/" + q)
        rows = re.findall(r'<a class="text-default book-name"[^>]*href="(https://www\.shubl\.com/book/book_detail/\d+)">(.*?)</a>\s*<div[^>]+>\s*作者：([^<]*)', page, re.S)
        label = "书耽"
    else:
        data = get_json("https://www.shuge.org/wp-json/wp/v2/search", {"search": query})
        rows = [(i["url"], i["title"], "") for i in data if i.get("subtype") == "portfolio"
                and i["url"].startswith("https://www.shuge.org/view/")]
        label = "书格"
    out = []
    for url, raw, author in rows:
        title = unescape(re.sub("<[^>]+>", "", raw)).strip()
        authors = [unescape(author.strip())] if author.strip() else []
        rank = match(query, title, authors)
        if rank:
            out.append(make_result(label, title, url, "", authors, rank + .08))
    return out


def search_books(query):
    jobs = [("豆瓣读书", douban, query)]
    if is_isbn(query):
        jobs.append(("ISBN", search_books_isbn, clean_isbn(query)))
    else:
        jobs.extend([("古腾堡计划", editions, query), ("书格", niche, query, "shu"),
                     ("中文维基文库", wikisource, query),
                     ("微信读书", weread, query, "books"),
                     ("Google Books", search_google_books_title, query),
                     ("Open Library", search_open_library_title, query)])
    return jobs


EXTRA = {"qq": ("QQ阅读", "book.qq.com"),
         "hongxiu": ("红袖读书", "www.hongxiu.com"),
         "readnovel": ("小说阅读网", "www.readnovel.com")}


def extra_novels(query, key):
    label, host = EXTRA[key]
    root = "https://" + host
    q = quote(query, safe="")
    if key == "qq":
        try:
            page = fetch_html(root + "/book-search/" + q)
        except requests.HTTPError as exc:
            res = exc.response
            if res is not None and res.status_code == 404:
                message = res.content.decode("utf-8", "replace")
                if "暂无结果，换个词试试" in message or "不在关键词库中" in message:
                    return []
            raise
    else:
        # Mobile search accepts free text even when the desktop keyword page is missing.
        try:
            page = fetch_html("https://m." + host[4:] + "/search?kw=" + q)
            if 'class="book-layout"' not in page and '<h4><a href="/book/' not in page:
                raise ValueError("unrecognized mobile layout")
        except (requests.RequestException, ValueError):
            page = fetch_html(root + "/search?kw=" + q)
    if not re.search(r"<title>[^<]*(QQ阅读|红袖|小说阅读网)", page):
        raise ValueError("Unexpected search response")
    out = []
    if key == "qq":
        chunks = re.split(r'<a title="([^"]+)" href="//book\.qq\.com(/book-detail/\d+)"', page)
        records = zip(chunks[1::3], chunks[2::3], chunks[3::3])
        author_re = r'<a href="//book\.qq\.com/book-writer/[^"]*"[^>]*>(.*?)</a>'
    elif 'class="book-layout"' in page:
        chunks = re.split(r'<a href="(/book/\d+)" class="book-layout"[^>]*>', page)
        records = []
        for path, block in zip(chunks[1::2], chunks[2::2]):
            block = block.split("</a>", 1)[0]
            name = re.search(r'<h4 class="book-title">(.*?)</h4>', block, re.S)
            if name:
                records.append((name[1], path, block))
        author_re = r'<span class="book-author[^"]*">(.*?)</span>'
    else:
        chunks = re.split(r'<h4>\s*<a href="(/book/\d+)"[^>]*>(.*?)</a>\s*</h4>', page, flags=re.S)
        records = zip(chunks[2::3], chunks[1::3], chunks[3::3])
        author_re = r'<a [^>]*class="name[^"]*"[^>]*>(.*?)</a>'
    records = list(records)
    if not records and not re.search(r"暂无结果|没有找到相关|没有搜到相关", page):
        raise ValueError("Unrecognized search results")
    for raw, path, block in records:
        title = unescape(re.sub(r"<[^>]+>", "", raw)).strip()
        author = re.search(author_re, block, re.S)
        authors = [unescape(re.sub(r"<[^>]+>", "", author[1])).strip()] if author else []
        rank = match(query, title, authors)
        if rank:
            out.append(make_result(label, title, root + path, "", authors, rank + .01))
    return out


# Keep book records separate from live reading links.
def novel_catalog(query):
    rows = []
    for item in douban(query):
        if normalize_text(item["title"]) == normalize_text(query):
            item.update(source="豆瓣书目", _score=.85, record=True)
            rows.append(item)
    return rows


def indexed_novels(query, platform):
    host = "ciweimao.com" if platform == "ciweimao" else "qidian.com"
    rows = []
    for _, title, url in search_engine("Bing", f'site:{host}/book/ "{query}"'):
        parsed = urlparse(url)
        if not host_matches(parsed.hostname, (host,)) or not re.fullmatch(r"/book/\d+/?", parsed.path):
            continue
        if len(normalize_text(query)) < 2 or normalize_text(query) not in normalize_text(title):
            continue
        rows.append(make_result("网页索引 · 未核验", title, url, "仅有索引记录，原链接可能已失效。", score=.55))
        rows[-1]["record"] = True
    return rows


def zongheng(query, site="zh"):
    data=get_json("https://search.zongheng.com/search/book",{"keyword":query})
    if data.get("code")!=0:
        raise ValueError("纵横未完成检索")
    results=[]
    for book in data["data"]["datas"]["list"] or []:
        bid=str(book["bookId"])
        title=reader.plain(book["name"])
        authors=[reader.plain(book.get("authorName") or "")]
        score=match(query,title,authors)
        if score and re.fullmatch("[0-9]{1,20}",bid):
            results.append(make_result("纵横中文网",title,f"https://book.zongheng.com/book/{bid}.html",
                                       reader.plain(book.get("description") or "")[:100],authors,score+.05))
    return results


def search_novels(query, platform):
    jobs = [(label, novels, query, key) for key,label in
            [("qidian", "起点"), ("ciweimao", "刺猬猫")] if platform in ("all", key)]
    if platform in ("all","zh"):
        jobs.append(("纵横中文网",zongheng,query,"zh"))
    for key, label in (("sf", "菠萝包轻小说"), ("sd", "书耽")):
        if platform in ("all", "small", key):
            jobs.append((label, niche, query, key))
    for key, (label, _) in EXTRA.items():
        if platform in ("all", key):
            jobs.append((label, extra_novels, query, key))
    if platform == "all":
        jobs.append(("微信读书", weread, query, "novels"))
    if re.search(r"[，,。！!？?、：:;；\s]", query):
        for site,label in (("ciweimao","刺猬猫"),("qidian","起点")):
            if platform in ("all",site):
                jobs.append((label+"分词", cwm_segments, query, site))
    if platform in ("qidian", "ciweimao"):
        jobs.append(("网页索引", indexed_novels, query, platform))
    return jobs


def search_netdisk(query, platform):
    focus = {"all": "", "qidian": " 起点", "ciweimao": " 刺猬猫"}[platform]
    terms = [f'site:{host} "{query}"{focus}' for host in ("pan.baidu.com", "pan.quark.cn", "alipan.com")]
    terms.append(f'"{query}"{focus} 网盘 分享')
    def candidates(engine, term):
        out = []
        for _, title, url in search_engine(engine, term):
            parsed = urlparse(url)
            if not host_matches(parsed.hostname, PAN_HOSTS) or not re.search(
                    r'/(s|share|t|file|folders|drive/folders)/[^/]+', parsed.path):
                continue
            title = re.split(r'\s*[-_|]\s*(?:百度网盘|夸克网盘|阿里云盘)', title)[0]
            score = match(query, title)
            if score:
                out.append(make_result("公开分享 · " + parsed.hostname, title, url, score=score))
        return out
    return run_sources([(engine, candidates, engine, term)
                        for term in terms for engine in ("DuckDuckGo","Bing")])


@app.get("/", response_class=HTMLResponse)
def home():
    with open("static/index.html", encoding="utf-8") as file:
        return HTMLResponse(file.read(), headers={"Cache-Control": "no-store"})

@app.get("/health")
def health():
    return {"ok": True, "app": "shishu-search-v11"}

def snapshots(req: SearchRequest):
    query = unicodedata.normalize("NFKC", req.query).strip().strip("《》").strip()
    if not query:
        yield {"count": 0, "results": [], "errors": ["请输入书名或作者"]}
        return
    if len(query) > 100:
        yield {"count": 0, "results": [], "errors": ["搜索词最多 100 个字符"]}
        return

    query = simplified(query)
    category = req.category if req.category in ("all", "books", "novels", "netdisk", "downloads") else "all"
    platform = req.platform if req.platform in ("all", "ciweimao", "qidian", "sf", "sd", "small", "zh", *EXTRA) else "all"
    if category in ("all", "books") and re.fullmatch(r"(?i)(?:ISBN(?:-1[03])?[: ]*)?[0-9Xx —–-]+", query) and len(clean_isbn(query)) in (10, 13):
        category = "books"
        query = clean_isbn(query)
    if category == "books" and len(clean_isbn(query)) in (10, 13) and not is_isbn(query):
        yield {"count": 0, "results": [], "errors": ["ISBN 校验未通过，请检查号码后重试"]}
        return

    categories = ("books", "novels", "netdisk") if category == "all" else (category,)
    jobs, results, errors = [], [], []
    for kind in categories:
        if kind == "downloads":
            sources = [("古腾堡计划", editions, query)]
        elif kind == "books":
            sources = search_books(query)
        elif kind == "novels":
            sources = search_novels(query, platform)
            if category == "novels" and platform == "all" and not is_isbn(query):
                sources.append(("豆瓣书目", novel_catalog, query))
        else:
            sources = [("公开网盘", search_netdisk, query, platform)]
        jobs.extend((kind, *source) for source in sources)

    def event(name, done):
        cards = merge_results(results, category)
        for card in cards:
            card["title_match"] = card.get("title_match", False) or normalize_text(query) == normalize_text(card["title"])
            card["exact"] = (card["title_match"] or is_isbn(query)
                             or any(normalize_text(query) == normalize_text(a) for a in card["authors"]))
        cards.sort(key=lambda card: (not card["exact"], bool(card.get("record"))))
        return {"count": len(cards), "results": cards, "errors": list(dict.fromkeys(errors)),
                "done": done, "total": len(jobs), "source": name}

    pending = {}
    for kind, name, fn, *args in jobs:
        slot = source_slot(name)
        if not slot.acquire(blocking=False):
            future = Future()
            future.set_exception(RuntimeError("source busy"))
        else:
            future = WORKERS.submit(fn, *args)
            future.add_done_callback(lambda _, gate=slot: gate.release())
        pending[future] = (kind, name)

    try:
        for future in as_completed(tuple(pending), timeout=SEARCH_LIMIT):
            kind, name = pending.pop(future)
            try:
                value = future.result()
                if isinstance(value, tuple):
                    value, warnings = value
                    errors.extend(warnings)
                for row in value:
                    if canonical_url(row["url"]):
                        results.append(dict(row, _kind=kind))
            except Exception:
                errors.append(name + "暂不可用")
            yield event(name, len(jobs) - len(pending))
    except TimeoutError:
        for _, name in pending.values():
            errors.append(name + "超时")
        yield event("已跳过慢速来源", len(jobs))
    finally:
        for future in pending:
            future.cancel()


@app.post("/api/search")
def search(req: SearchRequest):
    for result in snapshots(req):
        pass
    return result


@app.post("/api/search/stream")
def stream(req: SearchRequest):
    lines = (json.dumps(row, ensure_ascii=False) + "\n" for row in snapshots(req))
    return StreamingResponse(lines, media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

# A source may number chapters per volume, or count announcements as chapters.
# Require unique matching headings, and context when numbering differs.
def chapter_caption(label):
    label = re.sub(r"^\s*第\s*[0-9０-９零〇一二三四五六七八九十百千万两兩]+\s*[章节回話话]\s*", "", label)
    return normalize_text(label)


def equivalent_entry(primary, cid, other, include_locked=False):
    for field in ("title", "author"):
        wanted = normalize_text(primary.get(field, ""))
        if not wanted or wanted != normalize_text(other.get(field, "")):
            return None
    src, dst = primary["entries"], other["entries"]
    pos = next((i for i, entry in enumerate(src) if entry["id"] == cid), None)
    if pos is None:
        return None
    target = chapter_caption(src[pos]["name"])
    if not target:
        return None
    a = [chapter_caption(e["name"]) for e in src]
    b = [chapter_caption(e["name"]) for e in dst]
    if a.count(target) != 1 or b.count(target) != 1:
        return None
    idx = b.index(target)
    if dst[idx]["locked"] and not include_locked:
        return None
    same = normalize_text(src[pos]["name"]) == normalize_text(dst[idx]["name"])
    context = any(0 <= pos+d < len(a) and 0 <= idx+d < len(b)
                  and a[pos+d] and a[pos+d] == b[idx+d] for d in (-1, 1))
    # Some editions add announcements and volume prefaces between chapters.
    nearby = all(any(a[i] and a[i]==b[j] and a.count(a[i])==b.count(b[j])==1
                     for i in range(pos+d,pos+3*d,d) if 0<=i<len(a)
                     for j in range(idx+d,idx+3*d,d) if 0<=j<len(b)) for d in (-1,1))
    if context or (nearby and len(target)>=3) or (same and pos == idx and len(target) >= 4):
        return dst[idx]


def alternate_candidate(source, cid, site, bid, audit=None):
    other = reader.catalog_for(site, bid)
    row = equivalent_entry(source, cid, other, include_locked=True)
    if not row or row["locked"]:
        if audit is not None:
            audit["status"] = "同章也锁定" if row else "未确认同书同章"
        return None
    doc = reader.chapter(site, bid, row["id"], Response())
    if doc["locked"]:
        return None
    return {**doc, "source": other["source"], "name": row["name"]}


def other_editions(source, site):
    for key in reader.SITES:
        if key != site:
            fn = novels if key in ("ciweimao", "qidian") else extra_novels
            if key in ("sd","sf"):
                fn=niche
            elif key=="zh":
                fn=zongheng
            yield key, fn


def edition_terms(source):
    title = source["title"]
    parts = [part for part in re.split(r"[，,。！!？?、：:;；\s]+", title) if len(normalize_text(part)) >= 3]
    return list(dict.fromkeys([title, source["author"]] + (parts[-1:] if len(parts)>1 else [])))


def reason(exc):
    if isinstance(exc, (requests.Timeout, TimeoutError)):
        return "请求超时"
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, ValueError):
        return "页面结构未识别"
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    return "请求未完成"


def resolve_edition(source, cid, site, fn):
    title, author = (normalize_text(source[field]) for field in ("title", "author"))
    audit = {"status": "未检出同名同作者作品", "queries": 0}
    seen = set()
    errors = []
    def inspect(bid):
        if bid in seen:
            return None
        seen.add(bid)
        try:
            return alternate_candidate(source, cid, site, bid, audit)
        except Exception as exc:
            errors.append("目录或章节" + reason(exc))

    for (key, bid), cached in reader.recent_catalogs():
        if key == site and normalize_text(cached["title"]) == title and normalize_text(cached["author"]) == author:
            doc = inspect(bid)
            if doc:
                return {**doc, **audit}
    for term in edition_terms(source):
        try:
            rows = fn(term, site)
            audit["queries"] += 1
        except Exception as exc:
            errors.append("检索" + reason(exc))
            if isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code in (403,429):
                break
            continue
        for row in rows:
            if normalize_text(row["title"]) != title:
                continue
            names = [normalize_text(a) for a in row["authors"] if a]
            if names and author not in names:
                continue
            rid = reader_key(row["url"])
            if rid and rid.startswith(site + "/"):
                doc = inspect(rid.split("/")[1])
                if doc:
                    return {**doc, **audit}
        if seen and not errors:
            break
    if errors:
        audit["warning"] = "、".join(dict.fromkeys(errors))
        if not audit["queries"] and not seen:
            audit["status"] = "未能核对"
    return {"paragraphs": [], **audit}


@app.get("/api/alternate/{site}/{bid}/{cid}")
def alternate(site: str, bid: str, cid: str, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    source = reader.catalog_for(site, bid)
    if not any(row["id"] == cid for row in source["entries"]):
        raise HTTPException(404, "目录没有该章节")
    if not normalize_text(source.get("author","")):
        return {"paragraphs": [], "message":"未能核实作者，已停止自动匹配。"}
    pending, checks, links = {}, [], []
    for key, candidate in other_editions(source, site):
        gate = source_slot("alternate-" + key)
        label = reader.SITES[key][0]
        if not gate.acquire(blocking=False):
            checks.append({"source":label, "status":"繁忙", "warning":"请稍后重试"})
            continue
        future = WORKERS.submit(resolve_edition, source, cid, key, candidate)
        future.add_done_callback(lambda _, slot=gate: slot.release())
        pending[future] = label
    try:
        for future in as_completed(tuple(pending), timeout=14):
            label = pending.pop(future)
            try:
                doc = future.result()
            except Exception as exc:
                checks.append({"source":label,"status":"未能核对","warning":reason(exc)})
                continue
            if doc["paragraphs"]:
                return doc
            info = {"source": label, "status": doc.get("status"), "queries":doc.get("queries",0)}
            if doc.get("url"):
                links.append({"source": doc["source"], "url": doc["url"]})
                info["status"] = "同章仅有原站链接"
            if doc.get("warning"):
                info["warning"] = doc["warning"]
            checks.append(info)
    except TimeoutError:
        checks.extend({"source":label,"status":"未能核对","warning":"请求超时"} for label in pending.values())
    finally:
        for future in pending:
            future.cancel()
    complete = sum(not item.get("warning") for item in checks)
    msg = f"已完成 {complete}/{len(checks)} 个平台的核对，未找到可确认的同章公开正文。"
    if links:
        msg = "找到同章目录，但未返回可直接显示的正文。可到原站查看。"
    if complete < len(checks):
        msg += "有渠道未完整返回，可稍后重试。"
    return {"paragraphs": [], "message": msg, "links": links, "checks": checks}


# Independent HTML discovery. Only engine results can be fetched, never a client URL.
import ipaddress
import socket
import urllib3
from urllib.robotparser import RobotFileParser
from time import monotonic
from fastapi import Query

_WEB = {
    "百度": "https://www.baidu.com/s?wd=",
    "必应": "https://www.bing.com/search?q=",
    "DuckDuckGo": "https://html.duckduckgo.com/html/?q=",
    "维基文库": "https://zh.wikisource.org/w/index.php?fulltext=1&search=",
}
_web_pool = ThreadPoolExecutor(max_workers=12)
_web_slots = BoundedSemaphore(3)
_web_cache = {}
_web_lock = Lock()


def web_items(engine, html):
    if engine == "百度":
        for part in re.split(r'\bmu="', html)[1:]:
            h = re.search(r'<h3\b[^>]*>(.*?)</h3>', part, re.S)
            if h:
                yield unescape(part.split('"')[0]), unescape(re.sub('<[^>]+>', '', h[1]))
    elif engine == "维基文库":
        for url, label in re.findall(r'mw-search-result-heading">\s*<a href="(/wiki/[^"]+)"[^>]*>(.*?)</a>', html, re.S):
            yield "https://zh.wikisource.org"+unescape(url), unescape(re.sub('<[^>]+>', '', label))
    else:
        parser = LinkParser()
        parser.feed(html)
        for item in parser.items:
            yield unwrap_url(item["url"]), item["title"]


def web_url(url):
    if len(url)>1600 or re.search(r'[\s\\\x00-\x1f]',url):
        return
    p = urlparse(url)
    if p.scheme != "https" or not re.fullmatch(r'(?:[a-z0-9-]{1,63}\.)+[a-z]{2,24}',p.netloc.lower()):
        return
    if host_matches(p.hostname, ("bing.com","baidu.com","duckduckgo.com","localhost","internal","local","onrender.com")):
        return
    if p.path.startswith("//") or re.search(r'\.(exe|zip|apk|dmg|rar|js|pdf|msi|iso|mobileconfig)$',p.path,re.I):
        return
    return requests.utils.requote_uri(p._replace(fragment="").geturl())


def discover(engine, title, author, chapter):
    terms = title if engine=="维基文库" else '"'+title+'" '+('"'+chapter+'"' if chapter else author+' 全文')
    if chapter and engine=="必应":
        terms=title+" "+chapter
    elif chapter and engine=="DuckDuckGo" and author:
        terms='"'+chapter+'" "'+author+'"'
    import urllib.request
    import urllib.error
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*args):
            return None
    req=urllib.request.Request(_WEB[engine]+quote(terms),headers=HEADERS)
    try:
        with urllib.request.build_opener(NoRedirect).open(req,timeout=8) as resp:
            html=resp.read(1800000).decode("utf8","replace")
    except urllib.error.HTTPError as err:
        with err:
            return [], "需要验证" if "captcha" in err.headers.get("Location","") else "未完成 HTTP "+str(err.code)
    if re.search(r'安全验证|请输入验证码|anomaly-modal|b_captcha|captcha-form', html):
        return [], "需要验证"
    items = list(web_items(engine,html))
    hits = []
    for url,label in items:
        label = " ".join(label.split())[:180]
        norm = normalize_text(label)
        if normalize_text(title) not in norm or (chapter and normalize_text(chapter) not in norm):
            continue
        if re.search("求书|求资源|求下载|书评|求助|百度知道|读后感|推荐榜|演唱会|视频|歌词|歌曲|有声书|电影",label):
            continue
        url = web_url(url)
        if url:
            hits.append(dict(url=url,title=label,engine=engine,verified=False))
    return hits, ("有候选" if hits else "标题未匹配" if items else "未解析到列表")


def verify_web(hit, title, author, chapter):
    p = urlparse(hit["url"])
    ips = [ipaddress.ip_address(a[4][0]) for a in socket.getaddrinfo(p.hostname,443,socket.AF_INET,socket.SOCK_STREAM)]
    if not ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved for ip in ips):
        return False
    # Pin the public address through both requests, keeping TLS verification and SNI.
    with urllib3.HTTPSConnectionPool(str(ips[0]),port=443,server_hostname=p.hostname,
            assert_hostname=p.hostname,cert_reqs="CERT_REQUIRED",timeout=2,retries=False) as pool:
        def read(path,limit):
            with pool.urlopen("GET",path,headers={"Host":p.hostname,"User-Agent":"ShishuBot/1.0",
                    "Accept-Encoding":"identity"},redirect=False,preload_content=False) as r:
                if path=="/robots.txt" and r.status in (404,410):
                    return ""
                if r.status!=200 or r.headers.get("Content-Encoding","identity")!="identity":
                    raise ValueError()
                if path!="/robots.txt" and "text/html" not in r.headers.get("Content-Type",""):
                    raise ValueError()
                b=r.read(limit+1)
                if len(b)>limit and path=="/robots.txt":
                    raise ValueError()
                return b.decode("utf8","replace")
        rules=RobotFileParser()
        rules.parse(read("/robots.txt",128000).splitlines())
        if not rules.can_fetch("ShishuBot",hit["url"]) or rules.crawl_delay("ShishuBot"):
            return False
        html=read(p._replace(scheme="",netloc="").geturl() or "/",512000)
    html=re.sub(r'<(style|script|noscript)\b[^>]*>.*?</\1>', '', html, flags=re.I|re.S)
    heads=normalize_text(unescape(re.sub('<[^>]*>', '', ' '.join(re.findall(
        r'<(?:title|h[12])\b[^>]*>(.*?)</(?:title|h[12])>',html,re.I|re.S))))[:3000])
    if normalize_text(title) not in heads or normalize_text(chapter) not in heads:
        return False
    visible=unescape(re.sub('<[^>]*>', '',html))
    return not author or normalize_text(author) in normalize_text(visible[:8000])


def web_batch(jobs, seconds):
    try:
        for task in as_completed(jobs,timeout=seconds):
            try:
                yield jobs[task],task.result()
            except Exception:
                continue
    except TimeoutError:
        pass
    finally:
        for task in jobs:
            task.cancel()


@app.get("/api/web")
def search_web(query: str=Query(max_length=100), author: str=Query("",max_length=80),
               chapter: str=Query("",max_length=150)):
    title=query.strip(" 《》\"")
    chapter=chapter_caption(chapter) or normalize_text(chapter)
    if len(normalize_text(title))<2 or "://" in title:
        raise HTTPException(400,"请输入至少两个字的书名")
    key=(title,author,chapter)
    with _web_lock:
        saved=_web_cache.get(key)
        if saved and saved[0]>monotonic():
            return saved[1]
    if not _web_slots.acquire(False):
        raise HTTPException(429,"网页检索繁忙，请稍后重试")
    try:
        checks={e:"超时或连接失败" for e in _WEB}
        found={}
        for engine,(hits,state) in web_batch({_web_pool.submit(discover,e,title,author,chapter):e for e in _WEB},9):
            checks[engine]=state
            for hit in hits:
                found.setdefault(hit["url"].rstrip("/"),hit)
        selected={}
        for hit in found.values():
            selected.setdefault(urlparse(hit["url"]).hostname,hit)
        hits=list(selected.values())[:8]
        for hit,ok in web_batch({_web_pool.submit(verify_web,h,title,author,chapter):h for h in hits[:4]},5):
            hit["verified"]=ok
        result=dict(results=sorted(hits,key=lambda h:not h["verified"]),checks=checks)
        if hits:
            with _web_lock:
                if len(_web_cache)>=128:
                    _web_cache.pop(next(iter(_web_cache)))
                _web_cache[key]=(monotonic()+300,result)
        return result
    finally:
        _web_slots.release()
