import hashlib
import ssl
import unittest
from importlib import resources
from unittest.mock import Mock, patch

from invest_agent import http

EXPECTED_ROOT_SHA256 = "d26d2d0231b7c39f92cc738512ba54103519e4405d68b5bd703e9788ca8ecf31"


class _Response:
    status = 200
    headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def read(self):
        return b"{}"


class MoexTlsTest(unittest.TestCase):
    def tearDown(self):
        http._moex_opener.cache_clear()
        http._moex_ssl_context.cache_clear()

    def test_packaged_root_has_expected_single_certificate(self):
        pem = (
            resources.files("invest_agent")
            .joinpath("certs/russian_trusted_root_ca.pem")
            .read_text(encoding="ascii")
        )

        verified = http._verified_moex_root_pem(pem)

        self.assertEqual(
            hashlib.sha256(ssl.PEM_cert_to_DER_cert(verified)).hexdigest(),
            EXPECTED_ROOT_SHA256,
        )
        self.assertEqual(verified.count("-----BEGIN CERTIFICATE-----"), 1)

    def test_rejects_root_with_wrong_fingerprint(self):
        pem = (
            resources.files("invest_agent")
            .joinpath("certs/russian_trusted_root_ca.pem")
            .read_text(encoding="ascii")
        )
        changed = pem.replace("MIIFwj", "NIIFwj", 1)

        with self.assertRaisesRegex(RuntimeError, "fingerprint mismatch"):
            http._verified_moex_root_pem(changed)

    def test_rejects_bundle_with_second_certificate(self):
        pem = (
            resources.files("invest_agent")
            .joinpath("certs/russian_trusted_root_ca.pem")
            .read_text(encoding="ascii")
        )

        with self.assertRaisesRegex(RuntimeError, "exactly one"):
            http._verified_moex_root_pem(pem + pem)

    @patch("invest_agent.http.urllib.request.urlopen")
    @patch("invest_agent.http._moex_opener")
    def test_extra_trust_is_used_only_for_exact_moex_https_host(self, moex_opener, urlopen):
        special = Mock()
        special.open.return_value = _Response()
        moex_opener.return_value = special
        urlopen.return_value = _Response()
        transport = http.UrllibTransport()

        transport.request(method="GET", url="https://iss.moex.com/path", headers={})
        transport.request(method="GET", url="https://trade-api.bcs.ru/path", headers={})
        transport.request(method="GET", url="https://iss.moex.com.example.org/path", headers={})
        transport.request(method="GET", url="http://iss.moex.com/path", headers={})

        special.open.assert_called_once()
        self.assertEqual(urlopen.call_count, 3)

    def test_moex_opener_rejects_redirects(self):
        handler = http._RejectRedirects()

        self.assertIsNone(
            handler.redirect_request(
                Mock(), Mock(), 302, "Found", {}, "https://example.org/redirect"
            )
        )

    @patch("invest_agent.http.ssl.create_default_context")
    @patch("invest_agent.http.resources.files")
    def test_missing_root_fails_before_context_creation(self, resource_files, create_context):
        resource_files.side_effect = FileNotFoundError

        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            http._moex_ssl_context()

        create_context.assert_not_called()


if __name__ == "__main__":
    unittest.main()
