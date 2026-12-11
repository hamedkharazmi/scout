import asyncio
import ssl
import socket
import unittest
from unittest.mock import Mock, patch

from scout.public_research import FetchError, PublicFetcher, _PinnedHTTPSConnection


class PublicResearchTests(unittest.TestCase):
    def test_url_policy_and_hostname_normalization(self):
        fetcher = PublicFetcher(["Example.COM"])
        self.assertEqual(fetcher._validate_url("https://example.com/a"), ("example.com", "/a"))
        for url in (
            "http://example.com/", "https://example.com:444/", "https://user@example.com/",
            "https://example.com/#x", "https://not-example.com/", "https://example.com./",
            "https://example.com/?q=1", "https://example.com/%3Fq=1", "https://example.com/a\\b",
            "https://example.com/%5c%5cattacker.example/", "https://example.com/a\r\nb",
        ):
            with self.subTest(url=url), self.assertRaises(FetchError):
                fetcher._validate_url(url)

    def test_dns_rejects_private_mixed_and_mapped_addresses(self):
        private = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        mixed = private + [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
        mapped = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:8.8.8.8", 443, 0, 0))]
        multicast = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("224.0.0.1", 443))]
        multicast6 = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("ff02::1", 443, 0, 0))]
        tunnel = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2002:0808:0808::1", 443, 0, 0))]
        for records in (private, mixed, mapped, multicast, multicast6, tunnel):
            fetcher = PublicFetcher(["example.com"], resolver=lambda *a, _records=records, **k: _records)
            with self.assertRaises(FetchError) as err:
                fetcher._addresses("example.com")
            self.assertEqual(err.exception.code, "unsafe_address")

    def test_dns_public_addresses_are_returned_and_pin_host_is_tls_name(self):
        records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
        fetcher = PublicFetcher(["example.com"], resolver=lambda *a, **k: records)
        self.assertEqual(fetcher._addresses("example.com"), ["8.8.8.8"])
        connection = _PinnedHTTPSConnection("example.com", "8.8.8.8", 1, ssl.create_default_context())
        self.assertEqual(connection.host, "example.com")
        self.assertEqual(connection._address, "8.8.8.8")

    def test_redirect_target_is_revalidated(self):
        fetcher = PublicFetcher(["example.com"], max_redirects=2)
        with patch.object(fetcher, "_request", side_effect=[(302, "https://evil.example/a", b"", None)]) as request:
            with self.assertRaises(FetchError) as err:
                asyncio.run(fetcher.fetch("https://example.com/"))
        self.assertEqual(err.exception.code, "host_not_allowed")
        request.assert_called_once()

    def test_document_extraction_and_oversize_handling(self):
        fetcher = PublicFetcher(["example.com"], max_bytes=1000)
        with patch.object(fetcher, "_request", return_value=(200, "", b"<title>Example</title><script>bad()</script><p>Hello <b>world</b></p>", "text/html; charset=utf-8")):
            doc = asyncio.run(fetcher.fetch("https://example.com/"))
        self.assertEqual(doc.title, "Example")
        self.assertIn("Hello world", doc.text)
        self.assertIn("\n", doc.text)
        self.assertNotIn("bad()", doc.text)
        with patch.object(fetcher, "_request", side_effect=FetchError("too_large")):
            with self.assertRaises(FetchError) as err:
                asyncio.run(fetcher.fetch("https://example.com/"))
        self.assertEqual(err.exception.code, "too_large")

    def test_plain_and_json_content_types(self):
        fetcher = PublicFetcher(["example.com"])
        with patch.object(fetcher, "_request", return_value=(200, "", b"hello\nworld", "text/plain")):
            self.assertEqual(asyncio.run(fetcher.fetch("https://example.com/")).text, "hello\nworld")
        with patch.object(fetcher, "_request", return_value=(200, "", b'{"title":"T","text":"body"}', "application/json")):
            doc = asyncio.run(fetcher.fetch("https://example.com/"))
        self.assertEqual((doc.title, doc.text), ("T", "T body"))

    def test_navigation_is_skipped_and_paragraphs_remain_separate(self):
        fetcher = PublicFetcher(["example.com"])
        html = b"<nav>menu links</nav><p>first paragraph</p><p>second paragraph</p>"
        with patch.object(fetcher, "_request", return_value=(200, "", html, "text/html")):
            doc = asyncio.run(fetcher.fetch("https://example.com/"))
        self.assertEqual(doc.text, "first paragraph\nsecond paragraph")

    def test_github_public_repository_json_uses_labelled_metadata(self):
        fetcher = PublicFetcher(["api.github.com"])
        data = b'{"full_name":"octo/project","fork":false,"html_url":"https://github.com/octo/project","homepage":"https://example.org","license":{"spdx_id":"MIT"},"created_at":"2020-01-01T00:00:00Z"}'
        with patch.object(fetcher, "_request", return_value=(200, "", data, "application/json")):
            doc = asyncio.run(fetcher.fetch("https://api.github.com/repos/octo/project"))
        self.assertEqual(doc.title, "octo/project")
        self.assertEqual(doc.text, "Full name: octo/project\nFork: False\nOfficial URL: https://github.com/octo/project\nHomepage: https://example.org\nLicense SPDX: MIT")

    def test_github_search_is_fixed_bounded_and_does_not_follow_redirects(self):
        fetcher = PublicFetcher(["api.github.com"])
        data = b'{"items":[{"full_name":"octo/project","html_url":"https://private.example/"},{"full_name":"bad/../path"}]}'
        with patch.object(fetcher, "_request", return_value=(200, "", data, "application/json")) as request:
            self.assertEqual(asyncio.run(fetcher.search_github("project alpha")), ["https://api.github.com/repos/octo/project"])
            with self.assertRaises(FetchError):
                asyncio.run(fetcher.search_github("project&redirect=https://private.example"))
            request.assert_called_once_with("api.github.com", "/search/repositories?q=project+alpha+in%3Aname&per_page=3")
        with patch.object(fetcher, "_request", return_value=(302, "https://private.example", b"", None)) as request:
            with self.assertRaises(FetchError):
                asyncio.run(fetcher.search_github("project"))
            request.assert_called_once()

    def test_http_statuses_use_distinct_safe_codes(self):
        fetcher = PublicFetcher(["example.com", "api.github.com"])
        cases = [(429, {}, "rate_limited"), (404, {}, "not_found"),
                 (403, {"X-RateLimit-Remaining": "0"}, "rate_limited"),
                 (403, {"X-RateLimit-Remaining": "2"}, "fetch_failed")]
        for status, headers, code in cases:
            response = Mock(status=status)
            response.getheader.side_effect = lambda name, _headers=headers: _headers.get(name)
            connection = Mock()
            connection.getresponse.return_value = response
            with self.subTest(status=status, headers=headers), patch.object(fetcher, "_addresses", return_value=["8.8.8.8"]), patch("scout.public_research._PinnedHTTPSConnection", return_value=connection):
                host = "api.github.com" if status == 403 else "example.com"
                with self.assertRaises(FetchError) as err:
                    fetcher._request(host, "/")
                self.assertEqual(err.exception.code, code)


if __name__ == "__main__":
    unittest.main()
