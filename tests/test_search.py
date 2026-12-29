import unittest

from main import (
    canonical_url,
    clean_isbn,
    host_matches,
    is_isbn,
    merge_results,
    make_result,
    relevance,
)


class SearchQualityTests(unittest.TestCase):
    def test_isbn_13_valid_and_invalid(self):
        self.assertTrue(is_isbn("978-7-04-061053-6"))
        self.assertFalse(is_isbn("978-7-04-061053-7"))
        self.assertEqual(clean_isbn("978-7-04-061053-6"), "9787040610536")
        self.assertEqual(clean_isbn("ISBN-13: 978-7-04-061053-6"), "9787040610536")

    def test_isbn_10(self):
        self.assertTrue(is_isbn("0-306-40615-2"))
        self.assertTrue(is_isbn("0-8044-2957-X"))

    def test_relevance_prefers_exact_book_title(self):
        self.assertEqual(relevance("诡秘之主", "诡秘之主"), 1.0)
        self.assertGreater(relevance("诡秘之主", "诡秘之主 最新章节"), 0.9)
        self.assertLess(relevance("诡秘之主", "双色球历史开奖数据"), 0.3)

    def test_host_matching_rejects_lookalike_domains(self):
        self.assertTrue(host_matches("book.qidian.com", ("qidian.com",)))
        self.assertFalse(host_matches("qidian.com.example.org", ("qidian.com",)))

    def test_canonical_url_removes_tracking_and_fragment(self):
        self.assertEqual(
            canonical_url("https://Example.com/book/1/?from=bing#top"),
            "https://example.com/book/1",
        )

    def test_merge_removes_same_novel_title_across_sources(self):
        results = [
            make_result("Bing", "诡秘之主", "https://www.qidian.com/book/1?from=bing", score=0.9),
            make_result("DuckDuckGo", "诡秘之主", "https://www.qidian.com/book/1?from=ddg", score=0.8),
        ]
        merged = merge_results(results, "novels")
        self.assertEqual(len(merged), 1)
        self.assertIn("Bing", merged[0]["source"])
        self.assertIn("DuckDuckGo", merged[0]["source"])

    def test_merge_preserves_distinct_book_authors(self):
        results = [
            make_result("Google Books", "同名书", "https://books.example/a", authors=["甲"], score=0.9),
            make_result("Open Library", "同名书", "https://books.example/b", authors=["乙"], score=0.8),
        ]
        self.assertEqual(len(merge_results(results, "books")), 2)


class DirectSourceTests(unittest.TestCase):
    def test_share_and_preview_ids(self):
        for url in ("https://pan.baidu.com/s/abc?pwd=1234",
                    "https://books.google.com/books?id=abc"):
            self.assertEqual(canonical_url(url), url)

    def test_links_are_preserved(self):
        rows = [make_result(site, "同名书", "https://example.org/" + site, authors=["甲"])
                for site in ("first", "second")]
        merged = merge_results(rows, "all")
        self.assertEqual(len(merged), 1)
        self.assertEqual(len(merged[0]["links"]), 2)

    def test_query_is_not_a_partial_author_match(self):
        from main import match
        self.assertFalse(match("活着", "活法", ["活着的鱼"]))

    def test_isbn_excludes_web_and_novels(self):
        import main
        from unittest.mock import patch
        with patch.object(main, "search_books", return_value=[("test", list)]) as books, \
             patch.object(main, "search_novels") as novels, patch.object(main, "search_netdisk") as pan:
            main.search(main.SearchRequest(query="978-7-04-061053-6"))
            books.assert_called_once_with("9787040610536")
            novels.assert_not_called()
            pan.assert_not_called()

    def test_stream_groups_exact_match_before_related_titles(self):
        import main
        from unittest.mock import patch
        rows = [make_result("甲", "活着之上", "https://example.org/1"),
                make_result("乙", "活着", "https://example.org/2")]
        with patch.object(main, "search_books", return_value=[("test", list, rows), ("other", list)]):
            events = list(main.snapshots(main.SearchRequest(query="活着", category="books")))
        self.assertEqual([r["done"] for r in events], [1, 2])
        self.assertEqual([r["exact"] for r in events[-1]["results"]], [True, False])

    def test_qidian_author_and_url(self):
        import main
        from unittest.mock import patch
        html = '<a href="//m.qidian.com/chapter/123/0/" title="测试在线阅读"><p class="_searchBookAuthor_1">甲</p></a>'
        with patch.object(main, "fetch_html", return_value=html):
            rows = main.novels("测试", "qidian")
            self.assertEqual(rows[0]["authors"], ["甲"])
            self.assertEqual(rows[0]["url"], "https://m.qidian.com/book/123/")


class FileAndSiteTests(unittest.TestCase):
    def test_alias_and_both_formats(self):
        import main
        for q in ("三国演义", "紅樓夢", "西游记"):
            card = main.search(main.SearchRequest(category="downloads", query=q))["results"][0]
            self.assertTrue(card["exact"])
            self.assertEqual([f["type"] for f in card["files"]], ["epub","txt"])

    def test_small_sites_only(self):
        import main
        self.assertEqual([j[0] for j in main.search_novels("测试","small")], ["菠萝包轻小说", "书耽"])

    def test_unknown_id_and_format_do_not_fetch(self):
        import main
        from unittest.mock import patch
        with patch.object(main.requests, "get") as get:
            for key, fmt in [("111111111", "txt"), ("24264", "html")]:
                with self.assertRaises(main.HTTPException):
                    main.download(key, fmt)
            get.assert_not_called()

    def test_error_page_is_not_an_attachment(self):
        import main
        from unittest.mock import patch
        with patch.object(main.requests, "get") as get:
            mock = get.return_value.__enter__.return_value
            mock.status_code = 200
            mock.iter_content.return_value = [b"<html>blocked</html>"]
            for fmt in ("txt","epub"):
                resp = main.download("24264",fmt)
                self.assertEqual(resp.status_code, 502)
                self.assertNotIn("content-disposition", resp.headers)


class BackupTests(unittest.TestCase):
    def test_failure_does_not_hide_sibling(self):
        import main
        from unittest.mock import patch
        def bad():
            raise ValueError()
        row = make_result("乙", "测试", "https://example.org/b")
        with patch.object(main,"search_novels",return_value=[("甲",bad),("乙",list,[row])]):
            data=main.search(main.SearchRequest(query="测试",category="novels",platform="small"))
        self.assertEqual(data["results"][0]["links"][0]["kind"],"novels")
        self.assertIn("甲暂不可用",data["errors"])

    def test_deadline_does_not_join_slow_worker(self):
        import main, threading, time
        from unittest.mock import patch
        gate = threading.Event()
        t = time.monotonic()
        try:
            with patch.object(main,"SEARCH_LIMIT",.12), patch.object(main,"search_books",
                    return_value=[("慢源",gate.wait,2),("快源",list,[make_result("快源","测试","https://example.org/b")])]):
                events=list(main.snapshots(main.SearchRequest(query="测试",category="books")))
            self.assertLess(time.monotonic()-t,1)
            self.assertEqual(events[0]["source"],"快源")
            self.assertEqual(events[-1]["count"],1)
            self.assertIn("慢源超时",events[-1]["errors"])
        finally:
            gate.set()

    def test_same_work_keeps_three_more_links(self):
        import main
        from unittest.mock import patch
        html = '<title>红袖读书 小说阅读网 QQ阅读</title><h4><a href="/book/1"><cite>测试</cite></a></h4><a class="name default">乙</a><a title="测试" href="//book.qq.com/book-detail/2"></a><a href="//book.qq.com/book-writer/6">乙</a>'
        with patch.object(main,"fetch_html",return_value=html):
            rows=[make_result("甲","测试","https://example.org/book/8",authors=["乙"])]
            for key in main.EXTRA:
                rows.extend(main.extra_novels("测试",key))
        self.assertEqual(len(main.merge_results(rows,"novels")[0]["links"]),4)

    def test_index_does_not_include_unrelated_or_fake_domain(self):
        import main
        from unittest.mock import patch
        with patch.object(main,"search_engine",return_value=[
            ("Bing","测试","https://qidian.com.fake.com/book/1"),
            ("Bing","无关","https://m.qidian.com/book/2"),
            ("Bing","测试","https://m.qidian.com/book/3")]):
            rows=main.indexed_novels("测试","qidian")
        self.assertEqual(len(rows),1)
        self.assertTrue(rows[0]["record"])


class ReadingTests(unittest.TestCase):
    def test_first_chapter_targets(self):
        import main
        self.assertEqual(main.reading_action("https://m.qidian.com/book/123/")["href"],
                         "https://m.qidian.com/chapter/123/0/")
        self.assertIsNone(main.reading_action("https://m.qidian.com.example.com/book/123/"))

    def test_trial_cannot_redirect_to_another_book(self):
        import main
        from unittest.mock import patch
        with patch.object(main.requests, "get") as get:
            get.return_value.status_code=200
            get.return_value.content=b'data-firstchapterjumpurl="/chapter/987/654"'
            for book, path in [("987","chapter/987/654"),("123","book/123")]:
                self.assertEqual(main.read_first("hongxiu",book).headers["location"],
                                 "https://www.hongxiu.com/"+path)

    def test_no_40_title_cutoff(self):
        rows=[make_result("书站","书名"+str(n),"https://example.com/"+str(n)) for n in range(51)]
        self.assertEqual(len(merge_results(rows,"books")),51)

    def test_traditional_and_simplified(self):
        import main
        self.assertEqual(main.match("詭秘之主","诡秘之主"),1)

    def test_wikisource_skips_chapter_noise(self):
        import main
        from unittest.mock import patch
        data={"pages":[{"key":t,"title":t} for t in ["吶喊","吶喊/序","吶喊者"]]}
        with patch.object(main,"get_json",return_value=data):
            self.assertEqual([r["title"] for r in main.wikisource("呐喊")],["呐喊"])


class MobileCatalogTests(unittest.TestCase):
    def test_locks_and_chapter_redirect(self):
        import main
        from unittest.mock import patch
        html = ('<title>测试最新章节</title><li><a href="https://mip.ciweimao.com/chapter/123">第一章</a></li>'
                '<li><a href="https://mip.ciweimao.com/chapter/124"><i class="icon-lock"></i>第二章</a></li>')
        self.assertEqual(main.cwm_index(html),[("123","第一章",False),("124","第二章",True)])
        with patch.object(main,"fetch_html",return_value=html):
            self.assertEqual(main.mobile_catalog("1",True).headers["location"],"https://mip.ciweimao.com/chapter/123")
            self.assertIn("🔒 第二章",main.mobile_catalog("1").body.decode())

    def test_segment_retrieval_requires_all_terms(self):
        import main
        from unittest.mock import patch
        with patch.object(main,"novels",return_value=[{"title":"方舟与圣骏堡"},{"title":"圣骏堡"}]):
            self.assertEqual(main.cwm_segments("方舟 圣骏堡"),[{"title":"方舟与圣骏堡"}])


class InAppReadingTests(unittest.TestCase):
    def test_recognized_sources_only(self):
        from reader import reader_key
        self.assertEqual(reader_key("https://www.ciweimao.com/book/42"),"ciweimao/42")
        self.assertEqual(reader_key("https://www.gutenberg.org/ebooks/24264"),"pg/24264")
        self.assertIsNone(reader_key("https://www.ciweimao.com.example.org/book/42"))
        self.assertIsNone(reader_key("https://www.ciweimao.com/book/../42"))

    def test_locked_and_unknown_entries_never_fetch_body(self):
        from unittest.mock import patch
        from fastapi import Response, HTTPException
        import reader
        with patch.object(reader,"catalog_for",return_value={"entries":[{"id":"21","locked":True}]}), patch.object(reader,"fetch") as fetch:
            blocked=reader.chapter("ciweimao","2","21",Response())
            self.assertTrue(blocked["locked"])
            self.assertEqual(blocked["paragraphs"],[])
            with self.assertRaises(HTTPException):
                reader.chapter("ciweimao","2","22",Response())
            fetch.assert_not_called()

    def test_public_text_only(self):
        from reader import paragraphs
        html = """<div class="read-bd" id="J_BookRead">
            <p class="chapter">甲<span>ignore</span><a>评论</a>
            <p class="chapter">乙<script>ignore</script></div>"""
        self.assertEqual(paragraphs("ciweimao",html),["甲","乙"])
        page='<main id="c-33"><p>正文</p></main>'
        self.assertEqual(paragraphs("qidian",page),[])
        self.assertEqual(paragraphs("qidian",page+'"vipStatus":1'),[])
        self.assertEqual(paragraphs("qidian",page+'"vipStatus":0'),["正文"])

    def test_qq_list_lock_is_outside_link(self):
        from reader import parse_catalog
        rows = '<li><a href="//book.qq.com/book-read/2/1"><span class="name">开头</span></a><i class="lock"></i></li>'
        self.assertTrue(parse_catalog("qq","2",rows)["entries"][0]["locked"])

    def test_not_a_proxy(self):
        from unittest.mock import patch
        from fastapi import HTTPException
        import reader
        with patch.object(reader,"fetch") as fetch:
            for site,book in [("other","23"),("qidian","a?url"),("qq","0/2")]:
                with self.assertRaises(HTTPException):
                    reader.catalog_for(site,book)
            fetch.assert_not_called()


class AlternateTests(unittest.TestCase):
    def setUp(self):
        self.book={"title":"书名","author":"甲","entries":[
            {"name":"第六章 相遇","id":"6","locked":False},
            {"name":"第七章 入城","id":"7","locked":True},
            {"name":"第八章 离去","id":"8","locked":True}]}
        self.other={**self.book,"entries":[{"name":"第6章 相遇","id":"11","locked":False},
            {"name":"第7章 入城","id":"12","locked":False}]}

    def test_context_across_numbering(self):
        from main import equivalent_entry
        self.assertEqual(equivalent_entry(self.book,"7",self.other)["id"],"12")
        self.other["entries"][0]["name"]="第6章 意外"
        self.assertIsNone(equivalent_entry(self.book,"7",self.other))

    def test_reject_wrong_author_or_title(self):
        from main import equivalent_entry
        for field,value in [("author","乙"),("author",""),("title","书名续集")]:
            self.assertIsNone(equivalent_entry(self.book,"7",{**self.other,field:value}))

    def test_ambiguous_or_locked_alternative_is_skipped(self):
        from main import equivalent_entry
        self.other["entries"].append({"name":"第九章 入城","id":"20","locked":False})
        self.assertIsNone(equivalent_entry(self.book,"7",self.other))
        self.other["entries"].pop()
        self.other["entries"][1]["locked"]=True
        self.assertIsNone(equivalent_entry(self.book,"7",self.other))

    def test_alternate_distinguishes_external_page_from_readable_text(self):
        import main,reader
        from unittest.mock import patch
        with patch.object(reader,"catalog_for",return_value=self.book), \
             patch.object(main,"other_editions",return_value=[("qq","123")]), \
             patch.object(main,"resolve_edition",return_value={"source":"QQ阅读","url":"https://book.qq.com/book-read/123/12","paragraphs":[]}):
            doc=main.alternate("qidian","1","7",main.Response())
            self.assertEqual(doc["paragraphs"],[])
            self.assertEqual(doc["links"][0]["source"],"QQ阅读")

    def test_only_load_verified_public_match(self):
        import main,reader
        from unittest.mock import patch
        with patch.object(reader,"catalog_for",return_value={**self.other,"source":"乙站"}), patch.object(reader,"chapter") as load:
            load.return_value={"paragraphs":["公开样例"],"locked":False}
            doc=main.alternate_candidate(self.book,"7","qq","123")
            self.assertEqual(doc["source"],"乙站")
            self.assertEqual(load.call_args.args[:3],("qq","123","12"))
            self.other["entries"][1]["locked"]=True
            self.assertIsNone(main.alternate_candidate(self.book,"7","qq","123"))
            self.assertEqual(load.call_count,1)


class DiagnosticTests(unittest.TestCase):
    def test_only_explicit_no_results_404_is_empty(self):
        import main
        from unittest.mock import patch
        response = main.requests.Response()
        response.status_code = 404
        with patch.object(main,"fetch_html", side_effect=main.requests.HTTPError(response=response)):
            response._content = "暂无结果，换个词试试～".encode()
            self.assertEqual(main.extra_novels("测试","qq"),[])
            response._content = b"bad path"
            with self.assertRaises(main.requests.HTTPError):
                main.extra_novels("测试","qq")

    def test_mobile_hongxiu_and_readnovel(self):
        import main
        from unittest.mock import patch
        html = ('<title>红袖读书 小说阅读网</title><a href="/book/5" class="book-layout">'
                '<h4 class="book-title"><mark>方舟</mark>故事</h4>'
                '<span class="book-author book-author-gray"> 作者甲 </span></a>')
        with patch.object(main,"fetch_html", return_value=html):
            for key in ("hongxiu","readnovel"):
                self.assertEqual(main.extra_novels("方舟故事",key)[0]["authors"],["作者甲"])
                self.assertEqual(main.extra_novels("人在方舟",key),[])

    def test_retry_by_author_after_empty_and_preserve_title(self):
        import main,reader
        from unittest.mock import patch,Mock
        book={"title":"方舟故事，旧城往事","author":"作者甲"}
        row=main.make_result("QQ阅读",book["title"],"https://book.qq.com/book-detail/42",authors=["作者甲"])
        fn=Mock(side_effect=[[],[row]])
        with patch.object(reader,"recent_catalogs",return_value=[]), patch.object(main,"alternate_candidate",return_value={"paragraphs":["样例"]}) as alt:
            doc=main.resolve_edition(book,"7","qq",fn)
            self.assertEqual(doc["queries"],2)
            self.assertEqual(fn.call_args.args[0],"作者甲")
            self.assertEqual(alt.call_args.args[3],"42")

    def test_error_is_reported_even_after_short_title_retry(self):
        import main,reader
        from unittest.mock import patch,Mock
        fn=Mock(side_effect=[main.requests.Timeout(),[],[]])
        with patch.object(reader,"recent_catalogs",return_value=[]):
            doc=main.resolve_edition({"title":"方舟故事，旧城往事","author":"甲"},"7","qq",fn)
        self.assertIn("超时",doc["warning"])
        self.assertEqual(fn.call_args.args[0],"旧城往事")


if __name__ == "__main__":
    unittest.main()


class WebDiscoveryTests(unittest.TestCase):
    def test_unsafe(self):
        import main
        for url in ('http://example.org/a','https://127.0.0.1/','https://[::1]/',
                    'https://a.com@b.com/','https://example.org:9000/','https://a.com/a.apk'):
            self.assertIsNone(main.web_url(url))

    def test_private_dns(self):
        import main
        from unittest.mock import patch
        with patch('socket.getaddrinfo', return_value=[(0,0,0,0,('10.0.0.4',443))]):
            self.assertFalse(main.verify_web({'url':'https://example.org/book'},'书名','',''))

    def test_chapter(self):
        import main
        from unittest.mock import patch, MagicMock
        r=MagicMock(status_code=200)
        r.read.return_value=('<div mu="https://example.org/1"><h3>人在方舟 第一章</h3>'
            '<div mu="https://example.org/67"><h3>人在方舟 绿毛耄耋</h3>').encode()
        with patch('urllib.request.build_opener') as get:
            get.return_value.open.return_value.__enter__.return_value=r
            hits,_=main.discover('百度','人在方舟','','绿毛耄耋')
            self.assertEqual([h['url'] for h in hits],['https://example.org/67'])
            self.assertFalse(hits[0]['verified'])
            r.read.return_value='安全验证'.encode()
            self.assertEqual(main.discover('百度','人在方舟','','')[1],'需要验证')


class MoreNovelTests(unittest.TestCase):
    def test_zh_search(self):
        import main
        from unittest.mock import patch
        book=dict(bookId=21,name='<font>新书</font>',authorName='作者')
        with patch.object(main,'get_json',return_value={'code':0,'data':{'datas':{'list':[book]}}}):
            result=main.merge_results(main.zongheng('新书'),'novels')
            self.assertEqual(result[0]['links'][0]['reader'],'zh/21')
            self.assertFalse(main.zongheng('无关'))

    def test_zh_catalog(self):
        import reader
        page='<title>新书最新章节</title>作者：</i><a>作者</a>'
        for cls,cid in [(' col-4',12),('vip col-4',13)]:
            page+=f'<li class="{cls}"><a  href="https://book.zongheng.com/chapter/21/{cid}.html">章节</a>'
        data=reader.parse_catalog('zh','21',page)
        self.assertEqual([e['locked'] for e in data['entries']],[False,True])
        self.assertEqual(data['author'],'作者')
        self.assertEqual(reader.paragraphs('zh','<div class="content" data-prescription="0" data-decoder=""><p>故事</p></div>'),['故事'])
        self.assertFalse(reader.paragraphs('zh','<div class="content" data-prescription="1"><p>订阅</p></div>'))

    def test_new_channels(self):
        import main,reader
        self.assertEqual(reader.reader_key('https://book.sfacg.com/Novel/42/'),'sf/42')
        self.assertEqual(reader.reader_key('https://www.shubl.com/book/book_detail/17'),'sd/17')
        self.assertTrue({'sd','sf','zh'}<=set(dict(main.other_editions({},'ciweimao'))))

    def test_inserted_notices(self):
        import main
        def edition(names):
            return dict(title='新书',author='作者',entries=[dict(name=n,id=str(i),locked=False) for i,n in enumerate(names)])
        a=edition(['开头','第二章 失踪的信','结尾'])
        b=edition(['开头','请假','第2章 失踪的信','上架感言','结尾'])
        self.assertEqual(main.equivalent_entry(a,'1',b)['id'],'2')
        b['author']='另一个作者'
        self.assertIsNone(main.equivalent_entry(a,'1',b))
