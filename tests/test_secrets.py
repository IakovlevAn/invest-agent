from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from invest_agent.secrets import PrivateFileRefreshTokenStore, SecretStoreError


class PrivateFileStoreTests(unittest.TestCase):
    def token_file(self, payload: bytes, *, mode: int = 0o600) -> Path:
        descriptor, raw_path = tempfile.mkstemp(
            prefix="invest-agent-token.", dir=tempfile.gettempdir()
        )
        path = Path(raw_path)
        try:
            os.write(descriptor, payload)
        finally:
            os.close(descriptor)
        path.chmod(mode)
        self.addCleanup(path.unlink, missing_ok=True)
        return path

    def test_reads_single_line_private_token(self) -> None:
        store = PrivateFileRefreshTokenStore(
            self.token_file(b"refresh-token\n"), allowed_roots=(Path(tempfile.gettempdir()),)
        )

        self.assertEqual(store.get(), "refresh-token")

    def test_rejects_whitespace_inside_token(self) -> None:
        store = PrivateFileRefreshTokenStore(
            self.token_file(b"partial token\n"), allowed_roots=(Path(tempfile.gettempdir()),)
        )

        with self.assertRaisesRegex(SecretStoreError, "пробел"):
            store.get()

    def test_rejects_broad_permissions(self) -> None:
        store = PrivateFileRefreshTokenStore(
            self.token_file(b"secret", mode=0o644), allowed_roots=(Path(tempfile.gettempdir()),)
        )

        with self.assertRaisesRegex(SecretStoreError, "600"):
            store.get()

    def test_atomically_rotates_token(self) -> None:
        path = self.token_file(b"old-refresh")
        store = PrivateFileRefreshTokenStore(path, allowed_roots=(Path(tempfile.gettempdir()),))

        store.set("rotated-refresh")

        self.assertEqual(store.get(), "rotated-refresh")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_rejects_file_outside_approved_roots(self) -> None:
        # A checkout may itself be under the allowed temporary root.
        # Use an existing system file on the supported POSIX hosts. The
        # constructor resolves its path but never opens it.
        outside = Path("/etc/hosts")
        with self.assertRaisesRegex(SecretStoreError, "вне разрешённого"):
            PrivateFileRefreshTokenStore(outside)


if __name__ == "__main__":
    unittest.main()
