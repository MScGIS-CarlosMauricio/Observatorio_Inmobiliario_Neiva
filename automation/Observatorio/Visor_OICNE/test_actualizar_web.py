import base64
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import actualizar_web as job
from datos import PUBLIC_FIELDS


NOW = datetime(2026, 10, 27, tzinfo=timezone.utc)


def record(**changes):
    item = {
        "municipality": "Neiva", "source_url": "https://example.com/venta/1",
        "retrieved_at": NOW.isoformat(), "offer_type": "VENTA", "property_type": "CASA",
        "source": "Portal", "price": 100000000, "currency": "COP",
        "geometry": None, "telefono": "PRIVATE", "NPN": "PRIVATE",
    }
    return dict(item, **changes)


class AutomationTests(unittest.TestCase):
    def test_only_public_web_attributes_and_no_fictitious_geometry(self):
        row = job.public_capture(record(), NOW)
        self.assertEqual(set(row["properties"]), set(PUBLIC_FIELDS))
        self.assertEqual(row["properties"]["layer"], "capturas")
        self.assertIsNone(row["geometry"])
        self.assertNotIn("PRIVATE", json.dumps(row))
        self.assertEqual(row["properties"]["price"], 100000000)

    def test_invalid_dates_and_non_neiva_rejected(self):
        for item in (
            record(municipality="Rivera"), record(source_url="javascript:alert(1)"),
            record(retrieved_at=NOW.replace(tzinfo=None).isoformat()),
            record(retrieved_at=(NOW + timedelta(days=1)).isoformat()),
        ):
            with self.subTest(item=item), self.assertRaises(ValueError):
                job.public_capture(item, NOW)

    def test_missing_secret_or_approval_never_collects(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(job.recolectar, "run") as collect:
            with self.assertRaisesRegex(ValueError, "secreto"):
                job.main()
            collect.assert_not_called()
        with patch.dict(os.environ, {"OICNE_SUPABASE_WRITE_KEY": "test"}, clear=True):
            with self.assertRaisesRegex(ValueError, "autorización"):
                job.main()

    def test_partial_run_publishes_states_then_returns_failure(self):
        def collect(mode, sources, output, limit):
            self.assertEqual(limit, 2)
            self.assertEqual(len(sources), 16)
            job.recolectar.persist([record()], output)
            return {"sources": [
                {"id": source["id"], "name": source["name"], "state": "error",
                 "count": 0, "checked_at": NOW.isoformat(), "message": "HTTP 403"}
                for source in sources
            ]}
        captured = []
        def rpc(name, payload, key):
            if name == "oicne_actualizar_web":
                captured.append(payload)
                return {"web_publicadas": 1}
            return {"features": [job.public_capture(record(), NOW)]}
        with patch.dict(os.environ, {
            "OICNE_SUPABASE_WRITE_KEY": "sb_secret_test", "OICNE_AUTOMATION_APPROVED": "true",
        }), patch.object(job.recolectar, "run", side_effect=collect), patch.object(
            job, "enrich_locations", side_effect=lambda rows: rows
        ), patch.object(job, "rpc", side_effect=rpc):
            self.assertEqual(job.main(), 0)
        self.assertEqual(set(captured[0]), {"capturas", "estados"})
        self.assertEqual(len(captured[0]["estados"]), 16)
        self.assertTrue(all(row["properties"]["layer"] == "capturas" for row in captured[0]["capturas"]))

    def test_publication_error_is_not_silenced(self):
        with patch.dict(os.environ, {
            "OICNE_SUPABASE_WRITE_KEY": "sb_secret_test", "OICNE_AUTOMATION_APPROVED": "true",
        }), patch.object(job.recolectar, "run", return_value={"sources": []}), patch.object(
            job, "rpc", side_effect=RuntimeError("HTTP 403")
        ):
            with self.assertRaisesRegex(RuntimeError, "403"):
                job.main()

    def test_http_errors_do_not_disclose_key(self):
        for error in (
            HTTPError("https://example.com", 401, "no", {}, None),
            URLError("failed"),
        ):
            with patch.object(job, "urlopen", side_effect=error):
                with self.assertRaises(RuntimeError) as caught:
                    job.rpc("oicne_dataset", {}, "SECRET_VALUE")
                self.assertNotIn("SECRET_VALUE", str(caught.exception))

    def test_legacy_jwt_uses_bearer_authorization(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b"{}"

        with patch.object(job, "urlopen", return_value=Response()) as request_call:
            job.rpc("oicne_dataset", {"dataset": "ofertas"}, "eyJpayload.signature")
        request = request_call.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer eyJpayload.signature")

    def test_public_and_non_service_keys_are_rejected_without_exposing_them(self):
        with self.assertRaisesRegex(ValueError, "no publishable"):
            job.validate_write_key("sb_publishable_example")
        with self.assertRaisesRegex(ValueError, "service_role"):
            payload = base64.urlsafe_b64encode(b'{"role":"anon"}').rstrip(b"=").decode()
            job.validate_write_key(f"eyJx.{payload}.signature")


if __name__ == "__main__":
    unittest.main()
