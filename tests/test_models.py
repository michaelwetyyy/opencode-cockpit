import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("cockpit", Path(__file__).resolve().parents[1] / "bin/oc-cockpit.py")
cockpit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cockpit)


class DriftTest(unittest.TestCase):
    def test_config_failure_does_not_reuse_previous_model(self):
        session = {"id": "one", "model": "provider/alpha"}
        responses = {"/config": None, "/session": [session], "/session/status": {}}
        with patch.object(cockpit, "FLEET_MODEL", "provider/beta"), \
             patch.object(cockpit, "get", side_effect=responses.get), \
             patch.object(cockpit, "load_state", return_value={}), \
             patch.object(cockpit, "save_state"), \
             patch.object(cockpit, "VIEW", "live"), \
             patch.object(cockpit, "render_live", return_value=None) as render:
            cockpit.main()
            render.assert_called_once()
            self.assertIn("model unknown", cockpit.drift_bit(session))
            responses["/config"] = {"model": " provider/alpha "}
            cockpit.main()
            self.assertEqual(cockpit.drift_bit(session), "")

    def test_model_identity(self):
        with patch.object(cockpit, "FLEET_MODEL", "provider/alpha"):
            for model in ("alpha", "provider/alpha", {"providerID": "provider", "modelID": "alpha"}):
                self.assertEqual(cockpit.drift_bit({"model": model}), "")
            for model in ("provider/alpha-2", "other/alpha"):
                self.assertIn("⚠", cockpit.drift_bit({"model": model}))
            for model in (None, {}, " ", "provider/", {"id": []}):
                self.assertIn("model unknown", cockpit.drift_bit({"model": model}))
