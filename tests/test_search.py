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


if __name__ == "__main__":
    unittest.main()
