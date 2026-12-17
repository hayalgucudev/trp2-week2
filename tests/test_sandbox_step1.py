import json
import os
import tempfile
import unittest
from unittest.mock import patch


class SandboxStep1Tests(unittest.TestCase):
    def test_config_missing_simhours_vars_do_not_crash(self):
        keys = ["SIMHOURS_MODEL_OPENAI_BASE_URL", "SIMHOURS_MODEL_ANTHROPIC_BASE_URL",
                "SIMHOURS_MODEL_API_KEY", "SIMHOURS_BUDGET_USD", "SIMHOURS_GIT_REMOTE", "SIMHOURS_WORKDIR"]
        old = {k: os.environ.get(k) for k in keys}
        try:
            for k in keys:
                os.environ.pop(k, None)
            from harness import config
            self.assertEqual(config.model_openai_base_url(), "")
            self.assertEqual(config.model_anthropic_base_url(), "")
            self.assertEqual(config.model_api_key(), "")
            self.assertIsNone(config.budget_usd())
            self.assertEqual(config.git_remote(), "")
            self.assertFalse(config.simhours_env_present())
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_describe_works_without_simhours_env(self):
        keys = ["SIMHOURS_MODEL_OPENAI_BASE_URL", "SIMHOURS_MODEL_ANTHROPIC_BASE_URL",
                "SIMHOURS_MODEL_API_KEY", "SIMHOURS_BUDGET_USD", "SIMHOURS_GIT_REMOTE",
                "SIMHOURS_WORKDIR", "DATA_DIR"]
        old = {k: os.environ.get(k) for k in keys}
        try:
            for k in keys:
                os.environ.pop(k, None)
            with tempfile.TemporaryDirectory() as td:
                os.environ["DATA_DIR"] = td
                from harness.server import tool_describe
                d = tool_describe({})
                self.assertEqual(d["contract_version"], "1")
                self.assertIn("harnesses", d)
                self.assertTrue(d.get("sandbox_ready"))
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_model_client_budget_refusal(self):
        from harness.model import ModelClient, BudgetExceeded
        with tempfile.TemporaryDirectory() as td:
            old = {k: os.environ.get(k) for k in ["SIMHOURS_MODEL_ANTHROPIC_BASE_URL", "SIMHOURS_MODEL_API_KEY",
                                                   "SIMHOURS_BUDGET_USD", "SIMHOURS_WORKDIR"]}
            try:
                os.environ["SIMHOURS_WORKDIR"] = td
                os.environ["SIMHOURS_MODEL_ANTHROPIC_BASE_URL"] = "https://example.invalid"
                os.environ["SIMHOURS_MODEL_API_KEY"] = "test-key"
                os.environ["SIMHOURS_BUDGET_USD"] = "0.000001"
                mc = ModelClient()
                # budget check should refuse before/around call when projected+spent exceeds budget
                mc.spent_usd = 0.000002
                with self.assertRaises(BudgetExceeded):
                    mc._check_budget(0.0)
                # ledger path helper works under workdir
                self.assertTrue(mc._ledger_path().startswith(td))
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
