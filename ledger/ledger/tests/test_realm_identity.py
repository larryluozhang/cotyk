"""ADR-REALM-v1 §7-1 验收：Realm Identity + Signed Manifest。

- 账本建 default realm 身份：realm_id 固定 UUID、realm_epoch=1、
  Realm 独立 Ed25519 密钥（私钥 data/ 0600）；
- GET /api/v1/realm/manifest 签发 Manifest，签名可验；
- realm_id 跨重启固定（第二次 ensure 不改写）；
- 验签拒绝篡改（错误 realm_id/坏签名 → False）。
"""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ledger import realm_identity
from ledger.realm import migrate_up as realm_migrate_up


class RealmIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.db_path = self.data_dir / "ledger.db"
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        realm_migrate_up(self.conn)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _key(self) -> Path:
        return self.data_dir / "realm_signing.key"

    def test_identity_uuid_and_epoch(self):
        realm_id, epoch = realm_identity.ensure_realm_identity(
            self.conn, self._key())
        self.assertNotEqual(realm_id, "default")
        self.assertEqual(len(realm_id.split("-")), 5)  # UUID 形态
        self.assertEqual(epoch, 1)
        key = self._key()
        self.assertTrue(key.exists())
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        self.assertNotEqual(
            key.read_text().strip(),
            (self.data_dir / "ledger_signing.key").read_text().strip()
            if (self.data_dir / "ledger_signing.key").exists() else "")

    def test_realm_id_fixed_across_calls(self):
        first, _ = realm_identity.ensure_realm_identity(self.conn, self._key())
        second, _ = realm_identity.ensure_realm_identity(self.conn, self._key())
        self.assertEqual(first, second)

    def test_manifest_sign_and_verify(self):
        manifest = realm_identity.sign_manifest(self.conn, self._key())
        self.assertTrue(realm_identity.verify_manifest(manifest))
        self.assertEqual(manifest["realm_epoch"], 1)
        tampered = dict(manifest, realm_id="0"*36)
        self.assertFalse(realm_identity.verify_manifest(tampered))
        bad_sig = dict(manifest, signature="00" + manifest["signature"][2:])
        self.assertFalse(realm_identity.verify_manifest(bad_sig))

    def test_manifest_stable_realm_id(self):
        m1 = realm_identity.sign_manifest(self.conn, self._key())
        m2 = realm_identity.sign_manifest(self.conn, self._key())
        self.assertEqual(m1["realm_id"], m2["realm_id"])
        self.assertNotEqual(m1["signature"], m2["signature"])  # expires_at 变


class ManifestEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.db_path = self.data_dir / "ledger.db"
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        realm_migrate_up(conn)
        conn.commit()
        conn.close()
        os.environ["LEDGER_DB"] = str(self.db_path)
        os.environ["LEDGER_API_AUTH"] = "0"
        os.environ["LEDGER_REALM_KEY"] = str(self.data_dir / "realm_signing.key")

    def tearDown(self):
        os.environ.pop("LEDGER_DB", None)
        os.environ.pop("LEDGER_API_AUTH", None)
        os.environ.pop("LEDGER_REALM_KEY", None)
        self.tmp.cleanup()

    def test_endpoint_signed_manifest(self):
        from fastapi.testclient import TestClient
        from ledger.api import create_app
        client = TestClient(create_app())
        resp = client.get("/api/v1/realm/manifest")
        self.assertEqual(resp.status_code, 200)
        manifest = resp.json()["manifest"]
        self.assertEqual(resp.json()["signed_by"], "ledger")
        self.assertTrue(realm_identity.verify_manifest(manifest))
        self.assertNotEqual(manifest["realm_id"], "default")


if __name__ == "__main__":
    unittest.main()
