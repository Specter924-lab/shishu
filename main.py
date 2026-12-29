from concurrent.futures import ThreadPoolExecutor, as_completed
from difflib import SequenceMatcher
from html.parser import HTMLParser
import re
import unicodedata
from urllib.parse import urlparse, parse_qs, unquote, urlunparse

import requests
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

app = FastAPI(title="拾书")
app.mount("/static", StaticFiles(directory="static"), name="static")

TIMEOUT = (3, 6)
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; Shishu/2.0; +https://github.com/Specter924-lab/shishu)",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.5"
}
PAN_HOSTS = (
    "pan.baidu.com", "aliyundrive.com", "alipan.com", "pan.quark.cn",
    "cloud.189.cn", "123pan.com", "pan.xunlei.com", "drive.google.com",
    "1drv.ms", "onedrive.live.com"
)
NOVEL_HOSTS = ("qidian.com", "ciweimao.com")
BOOK_HOSTS = (
    "book.douban.com", "douban.com", "nlc.cn", "国家图书馆.cn",
    "books.com.tw", "dangdang.com", "jd.com", "amazon.cn",
    "bookschina.com", "cnpub.com.cn", "zhonghuashuju.com.cn",
    "reader.dangdang.com", "weread.qq.com"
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
    return "".join(ch for ch in value if ch.isalnum())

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
    return urlunparse((parsed.scheme, host, path, "", "", ""))

def merge_results(results, category):
    ordered = sorted(results, key=lambda x: x.get("_score", 0), reverse=True)
    merged, by_key = [], {}
    for item in ordered:
        url = canonical_url(item.get("url", ""))
        if not url:
            continue
        title_key = normalize_text(item.get("title", ""))
        author_key = normalize_text(" ".join(item.get("authors", [])))
        key = (title_key, author_key) if category == "books" else title_key
        if not title_key:
            key = ("url", url)
        if key not in by_key:
            item["url"] = url
            item["sources"] = [item["source"]]
            by_key[key] = item
            merged.append(item)
        else:
            current = by_key[key]
            if item["source"] not in current["sources"]:
                current["sources"].append(item["source"])
            if item.get("description") and item["description"] not in current.get("description", ""):
                current["description"] = (current.get("description", "") + " " + item["description"]).strip()
    for item in merged:
        item["source"] = " / ".join(item.pop("sources", [item["source"]]))
        item.pop("_score", None)
    return merged[:40]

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
        title_score = relevance(query, title)
        author_score = max((relevance(query, name) for name in info.get("authors", [])), default=0.0)
        score = max(title_score, author_score * 0.92)
        if score < 0.48:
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
        title_score = relevance(query, title)
        author_score = max((relevance(query, name) for name in item.get("author_name", [])), default=0.0)
        score = max(title_score, author_score * 0.92)
        if score < 0.48:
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
    if "duckduckgo.com" in parsed.netloc:
        target = parse_qs(parsed.query).get("uddg", [""])[0]
        if target:
            return unquote(target)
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

def build_queries(query, category, platform):
    if category == "novels":
        queries = []
        if platform in ("all", "ciweimao"):
            queries.extend([
                f'site:ciweimao.com "{query}"',
                f'site:ciweimao.com "{query}" 小说',
            ])
        if platform in ("all", "qidian"):
            queries.extend([
                f'site:qidian.com "{query}"',
                f'site:book.qidian.com "{query}"',
            ])
        return list(dict.fromkeys(queries))

    if category == "netdisk":
        names = {
            "ciweimao": '("刺猬猫" OR "欢乐书客")',
            "qidian": '("起点中文网" OR "起点")',
            "all": '("刺猬猫" OR "欢乐书客" OR "起点中文网" OR "起点")'
        }
        focus = names.get(platform, names["all"])
        pans = '("pan.baidu.com" OR "aliyundrive.com" OR "alipan.com" OR "pan.quark.cn" OR "cloud.189.cn" OR "123pan.com" OR "pan.xunlei.com")'
        return [f'"{query}" {focus} {pans}', f'"{query}" {focus} 网盘 分享']

    return [f'"{query}" 图书', f'"{query}" 出版社 ISBN',
            f'site:book.douban.com "{query}"', f'site:nlc.cn "{query}" 图书']

def search_web(query, category, platform):
    queries = build_queries(query, category, platform)
    domains = NOVEL_HOSTS if category == "novels" else PAN_HOSTS if category == "netdisk" else BOOK_HOSTS
    results, errors, jobs = [], [], []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for search_query in queries:
            for engine in ("DuckDuckGo", "Bing"):
                jobs.append((pool.submit(search_engine, engine, search_query), engine))
        for future, engine in jobs:
            try:
                for eng, title, url in future.result():
                    host = (urlparse(url).hostname or "").lower()
                    if not host_matches(host, domains):
                        continue
                    score = relevance(query, title)
                    threshold = 0.38 if category == "netdisk" else 0.46
                    if score < threshold:
                        continue
                    label = {"novels": "起点 / 刺猬猫网页",
                             "netdisk": "公开网盘候选",
                             "books": "出版图书相关网页"}[category]
                    results.append(make_result(label, title, url,
                        "检索来源：" + eng, [], score))
            except Exception:
                errors.append(engine + "暂不可用")
    return results, list(dict.fromkeys(errors))

def search_books(query):
    if is_isbn(query):
        return search_books_isbn(clean_isbn(query))
    tasks = []
    results, errors = [], []
    with ThreadPoolExecutor(max_workers=3) as pool:
        tasks = [
            pool.submit(search_google_books_title, query),
            pool.submit(search_open_library_title, query),
            pool.submit(search_web, query, "books", "all")
        ]
        for index, future in enumerate(tasks):
            try:
                value = future.result()
                if index == 2:
                    results.extend(value[0])
                    errors.extend(value[1])
                else:
                    results.extend(value)
            except Exception:
                errors.append(("Google Books", "Open Library", "网页搜索")[index] + "暂不可用")
    return results, errors

def search_novels(query, platform):
    return search_web(query, "novels", platform)

def search_netdisk(query, platform):
    return search_web(query, "netdisk", platform)

@app.get("/", response_class=HTMLResponse)
def home():
    with open("static/index.html", encoding="utf-8") as file:
        return HTMLResponse(file.read(), headers={"Cache-Control": "no-store"})

@app.get("/health")
def health():
    return {"ok": True, "app": "shishu-search-v2"}

@app.post("/api/search")
def search(req: SearchRequest):
    query = req.query.strip()
    if not query:
        return {"count": 0, "results": [], "errors": ["请输入书名或作者"]}
    if len(query) > 100:
        return {"count": 0, "results": [], "errors": ["搜索词最多 100 个字符"]}

    category = req.category if req.category in ("all", "books", "novels", "netdisk") else "all"
    platform = req.platform if req.platform in ("all", "ciweimao", "qidian") else "all"
    if category == "books" and len(clean_isbn(query)) in (10, 13) and not is_isbn(query):
        return {"count": 0, "results": [], "errors": ["ISBN 校验未通过，请检查号码后重试"]}

    categories = ("books", "novels", "netdisk") if category == "all" else (category,)
    tasks, results, errors = [], [], []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for item_category in categories:
            if item_category == "books":
                tasks.append(pool.submit(search_books, query))
            elif item_category == "novels":
                tasks.append(pool.submit(search_novels, query, platform))
            else:
                tasks.append(pool.submit(search_netdisk, query, platform))

        for future in as_completed(tasks):
            try:
                value = future.result()
                results.extend(value[0])
                errors.extend(value[1])
            except Exception:
                errors.append("数据源暂不可用")

    final_results = merge_results(results, category if category != "all" else "all")
    return {"count": len(final_results), "results": final_results, "errors": list(dict.fromkeys(errors))[:8]}
