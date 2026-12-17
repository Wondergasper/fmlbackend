"""
test_m2_storage_wallet_challenger.py — Empirical Verification Harness for M2 Pass 2 Edge Cases

Tests:
1. Storage upload error handling (unreachable storage bucket, corrupted file payloads).
2. Wallet update failures and partial transaction rollbacks.
"""

import os
import io
import unittest
from unittest.mock import MagicMock, patch
from fastapi.testclient import TestClient

from main import app
from database import supabase_admin
from dependencies import get_current_user

client = TestClient(app)


def create_mock_db_chain(return_data=None):
    mock_chain = MagicMock()
    mock_chain.select.return_value = mock_chain
    mock_chain.insert.return_value = mock_chain
    mock_chain.update.return_value = mock_chain
    mock_chain.delete.return_value = mock_chain
    mock_chain.eq.return_value = mock_chain
    mock_chain.or_.return_value = mock_chain
    mock_chain.in_.return_value = mock_chain
    mock_chain.order.return_value = mock_chain
    mock_chain.single.return_value = mock_chain
    mock_result = MagicMock()
    if isinstance(return_data, dict):
        mock_result.data = [return_data]
    elif return_data is not None:
        mock_result.data = return_data
    else:
        mock_result.data = []
    mock_chain.execute.return_value = mock_result
    return mock_chain


class TestStorageUploadEdgeCases(unittest.TestCase):
    """Test suite for Storage Upload edge cases in Milestone 2."""

    @patch("routers.uploads.supabase_admin")
    def test_upload_image_supabase_unreachable_exception(self, mock_supabase):
        """Verify handling when Supabase storage raises an exception during upload."""
        mock_user = MagicMock()
        mock_user.id = "vendor-123"
        app.dependency_overrides[get_current_user] = lambda: mock_user

        mock_supabase.storage.from_.return_value.upload.side_effect = Exception("Connection refused to Supabase Storage")

        file_content = b"\xFF\xD8\xFF\xE0\x00\x10JFIF"
        with patch("dependencies.supabase_admin") as mock_dep_sp:
            mock_dep_sp.table.return_value = create_mock_db_chain({"role": "vendor"})
            response = client.post(
                "/uploads/image",
                files={"file": ("test.jpg", io.BytesIO(file_content), "image/jpeg")}
            )

        app.dependency_overrides.clear()
        self.assertEqual(response.status_code, 502)
        self.assertIn("Storage upload failed", response.json()["detail"])

    def test_upload_corrupted_file_payload_with_valid_header(self):
        """
        Verify that a corrupted/non-image payload (e.g. PHP script or garbage bytes)
        is now REJECTED (HTTP 415) because the server validates file content via
        magic-byte inspection rather than trusting the client-supplied Content-Type.

        This test was previously documenting the vulnerability (expected 201).
        After the security fix, the correct expected response is 415.
        """
        mock_user = MagicMock()
        mock_user.id = "vendor-123"
        app.dependency_overrides[get_current_user] = lambda: mock_user

        corrupted_payload = b"<?php echo 'malicious code'; ?> corrupt binary garbage data 12345"

        with patch("routers.uploads.supabase_admin") as mock_supabase, patch("dependencies.supabase_admin") as mock_dep_sp:
            mock_dep_sp.table.return_value = create_mock_db_chain({"role": "vendor"})
            mock_supabase.storage.from_.return_value.upload.return_value = {"path": "products/vendor-123/test.jpg"}
            
            response = client.post(
                "/uploads/image",
                files={"file": ("malicious.php", io.BytesIO(corrupted_payload), "image/jpeg")}
            )

        app.dependency_overrides.clear()
        # FIXED: magic-byte validation now rejects this payload
        self.assertEqual(response.status_code, 415)
        self.assertIn("does not match", response.json()["detail"])


class TestWalletTransactionRollbackEdgeCases(unittest.TestCase):
    """Test suite for Wallet Update failures and partial transaction rollbacks."""

    def test_topup_wallet_partial_failure_profiles_updated_tx_logs_fail(self):
        """An RPC failure must not trigger any separate balance or ledger writes."""
        import asyncio
        from types import SimpleNamespace
        from fastapi import BackgroundTasks, HTTPException
        from routers import wallet
        db=MagicMock()
        db.rpc.return_value.execute.side_effect=RuntimeError("ledger insert failed")
        transaction={"status":"success","reference":"pay-1","currency":"NGN","amount":10000,"metadata":{"purpose":"wallet_topup","user_id":"buyer"}}
        with patch.object(wallet,"supabase_admin",db), patch.object(wallet,"verify_paystack_transaction",return_value=transaction):
            try:
                asyncio.run(wallet.topup_wallet(wallet.TopupRequest(amount_kobo=10000,reference="pay-1"),BackgroundTasks(),SimpleNamespace(id="buyer")))
                self.fail("Expected a closed failure")
            except HTTPException as exc:
                self.assertEqual(exc.status_code,503)
        db.table.assert_not_called()

    def test_resolve_dispute_multi_vendor_partial_rollback(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch
        from fastapi import HTTPException
        from routers import disputes
        import asyncio
        db=MagicMock()
        db.rpc.return_value.execute.return_value.data={"id":"dispute","status":"Resolved","resolution_outcome":"Release to Vendor"}
        db.rpc.return_value.execute.side_effect=RuntimeError('recipient update failed')
        with patch.object(disputes,"supabase_admin",db):
            try:
                asyncio.run(disputes.resolve_dispute("dispute",disputes.DisputeResolve(resolution_outcome="Release to Vendor",resolution_notes="Reviewed"),SimpleNamespace(id="admin")))
                assert False, "Expected resolution failure"
            except HTTPException as exc:
                assert exc.status_code == 503
        db.rpc.assert_called_once_with("marketplace_resolve_dispute",{"p_dispute_id":"dispute","p_actor_id":"admin","p_outcome":"Release to Vendor","p_notes":"Reviewed"})
        db.table.assert_not_called()

if __name__ == "__main__":
    unittest.main()
