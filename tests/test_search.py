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


if __name__ == "__main__":
    unittest.main()
