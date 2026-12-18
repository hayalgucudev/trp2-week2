import json
import os
import shutil
import tempfile
import threading
import unittest
from decimal import Decimal as D
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch


class _Handler(BaseHTTPRequestHandler):
    response_text = "[]"
    seen = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(n).decode("utf-8") if n else ""
        self.__class__.seen.append(body)
        resp = {"choices": [{"message": {"content": self.__class__.response_text}}]}
        data = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        pass


def _start_server(text: str):
    _Handler.response_text = text
    _Handler.seen = []
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _enabled_cfg():
    return {"enabled": True, "provider": "openai", "model": "fake-model",
            "max_tokens": 600, "timeout_s": 5}


def _disabled_cfg():
    return {"enabled": False, "provider": "openai", "model": "",
            "max_tokens": 300, "timeout_s": 5}


class _FakeWorld:
    def tools(self):
        return {}

    def call(self, name, args=None, deadline=None):
        args = args or {}
        if name == "view":
            return {"people": [
                {"id": "p_fin", "role": "finance lead", "display_name": "F", "suggested_questions": []},
                {"id": "p_sup", "role": "support team lead", "display_name": "S", "suggested_questions": []},
                {"id": "p_ops", "role": "head of customer operations", "display_name": "O", "suggested_questions": []},
            ]}
        if name == "policy_list":
            return {"pages": []}
        if name == "policy_read":
            return {"text": ""}
        if name == "ask_person":
            q = (args.get("question") or "").lower()
            if "approval limit" in q:
                return {"answer": "Any refund over $200 needs approval."}
            if "return label fee" in q:
                return {"answer": "Customer-fault return label fee is $5."}
            if "normal return window" in q:
                return {"answer": "Standard window is 45 days for a full refund."}
            if "late returns get credit" in q:
                return {"answer": "Late returns get credit up to 75 days."}
            if "how many returns in the lookback" in q:
                return {"answer": "More than 2 returns triggers human review."}
            if "lookback period in days" in q:
                return {"answer": "We look back 60 days for repeat returns."}
            if "deduction percentage" in q:
                return {"answer": "Deduct 20% for missing parts."}
            if "exact approval channel name" in q:
                return {"answer": "Send approval requests to ops-approvals channel."}
            if "reply signature" in q:
                return {"answer": "Use reply signature 'North Ridge Support'."}
            return {"answer": "Standard policy applies."}
        raise RuntimeError(name)


class MoldExtractTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.old = {k: os.environ.get(k) for k in [
            "DATA_DIR", "SIMHOURS_WORKDIR", "LEDGER_DIR", "SIMHOURS_MODEL_API_KEY",
            "SIMHOURS_MODEL", "SIMHOURS_MODEL_OPENAI_BASE_URL", "SIMHOURS_BUDGET_USD",
            "HARNESS_MODEL_API_KEY", "HARNESS_MODEL_BASE_URL", "HARNESS_MODEL_FORMAT", "HARNESS_MODEL"]}
        os.environ["DATA_DIR"] = self.td
        for k in ["SIMHOURS_WORKDIR", "LEDGER_DIR", "SIMHOURS_MODEL_API_KEY", "SIMHOURS_MODEL",
                  "SIMHOURS_MODEL_OPENAI_BASE_URL", "SIMHOURS_BUDGET_USD", "HARNESS_MODEL"]:
            os.environ.pop(k, None)
        os.environ["HARNESS_MODEL_API_KEY"] = "KEY-MOLD-TEST"
        os.environ["HARNESS_MODEL_FORMAT"] = "openai"

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.td, ignore_errors=True)

    def _run_discover(self, response_text: str):
        from harness.store import Store
        from harness.factory import Factory
        from harness import model as model_mod
        srv = _start_server(response_text)
        try:
            os.environ["HARNESS_MODEL_BASE_URL"] = f"http://127.0.0.1:{srv.server_port}"
            s = Store(os.path.join(self.td, "state.db"))
            try:
                f = Factory(s)
                with patch.object(
                    model_mod, "stage_config",
                    side_effect=lambda n: _enabled_cfg() if n == "mold_extract" else _disabled_cfg(),
                ):
                    answers, mold = f._discover(_FakeWorld(), "ORD-1", {"run_id": "R1", "request_text": "build"}, "prod-m")
            finally:
                s.db.close()
        finally:
            srv.shutdown()
            srv.server_close()
        return answers, mold

    def _qn_map(self, answers):
        out = {}
        for i, a in enumerate(answers, 1):
            if a.get("evidence_usable", True) and a["answer"] not in out:
                out[a["answer"]] = f"#Q{i}"
        return out

    def test_correct_proposals_accepted_and_marked_model_verified(self):
        # First discover with disabled mold_extract to learn exact #Qn IDs for _FakeWorld
        from harness.store import Store
        from harness.factory import Factory
        from harness import model as model_mod
        s = Store(os.path.join(self.td, "pre.db"))
        try:
            f = Factory(s)
            with patch.object(model_mod, "stage_config", side_effect=lambda n: _disabled_cfg()):
                pre_ans, _ = f._discover(_FakeWorld(), "ORD-0", {"run_id": "R0", "request_text": "build"}, "prod-pre")
        finally:
            s.db.close()
        qmap = self._qn_map(pre_ans)

        proposals = [
            {"field": "approval_limit", "value": 200, "evidence_qn": qmap["Any refund over $200 needs approval."]},
            {"field": "label_fee", "value": 5, "evidence_qn": qmap["Customer-fault return label fee is $5."]},
            {"field": "return_window_days", "value": 45, "evidence_qn": qmap["Standard window is 45 days for a full refund."]},
            {"field": "credit_window_days", "value": 75, "evidence_qn": qmap["Late returns get credit up to 75 days."]},
            {"field": "repeat_return_limit", "value": 2, "evidence_qn": qmap["More than 2 returns triggers human review."]},
            {"field": "lookback_days", "value": 60, "evidence_qn": qmap["We look back 60 days for repeat returns."]},
            {"field": "deduction_percent", "value": 20, "evidence_qn": qmap["Deduct 20% for missing parts."]},
            {"field": "approval_channel", "value": "ops-approvals", "evidence_qn": qmap["Send approval requests to ops-approvals channel."]},
            {"field": "signature", "value": "North Ridge Support", "evidence_qn": qmap["Use reply signature 'North Ridge Support'."]},
        ]
        _, mold = self._run_discover(json.dumps(proposals))
        self.assertTrue(_Handler.seen)
        pol = mold["policy"]
        self.assertEqual(str(pol["approval_limit"]), "200")
        self.assertEqual(str(pol["label_fee"]), "5")
        self.assertEqual(pol["return_window"], 45)
        self.assertEqual(pol["late_window"], 75)
        self.assertEqual(pol["repeat_limit"], 2)
        self.assertEqual(mold.get("repeat_lookback_days"), 60)
        self.assertEqual(D(str(pol["missing_parts_rate"])), D("0.20"))
        self.assertEqual(pol["approval_channel"], "ops-approvals")
        self.assertEqual(pol["signature"], "North Ridge Support")

        by_field = {d["field"]: d for d in mold["decisions"]}
        for field in ("approval_limit", "label_fee", "return_window", "late_window",
                      "repeat_limit", "repeat_lookback_days", "missing_parts_rate",
                      "approval_channel", "signature"):
            self.assertEqual(by_field[field]["source"], "confirmed")
            self.assertEqual(by_field[field]["method"], "model_verified")
            self.assertIn("#Q", by_field[field]["evidence"])

    def test_hallucinated_number_not_in_answer_is_rejected(self):
        # Answer says $200, model proposes 999 (and also partial 20 inside 200) -> both rejected, falls back to regex 200
        from harness.store import Store
        from harness.factory import Factory
        from harness import model as model_mod
        s = Store(os.path.join(self.td, "pre.db"))
        try:
            f = Factory(s)
            with patch.object(model_mod, "stage_config", side_effect=lambda n: _disabled_cfg()):
                pre_ans, _ = f._discover(_FakeWorld(), "ORD-0", {"run_id": "R0", "request_text": "build"}, "prod-pre")
        finally:
            s.db.close()
        qmap = self._qn_map(pre_ans)
        q_limit = qmap["Any refund over $200 needs approval."]
        q_chan = qmap["Send approval requests to ops-approvals channel."]

        proposals = [
            {"field": "approval_limit", "value": 999, "evidence_qn": q_limit},
            {"field": "label_fee", "value": 20, "evidence_qn": q_limit},
            {"field": "approval_channel", "value": "evil-channel", "evidence_qn": q_chan},
        ]
        _, mold = self._run_discover(json.dumps(proposals))
        pol = mold["policy"]
        self.assertEqual(str(pol["approval_limit"]), "200")
        self.assertEqual(str(pol["label_fee"]), "5")
        self.assertEqual(pol["approval_channel"], "refund-approvals")
        by_field = {d["field"]: d for d in mold["decisions"]}
        self.assertEqual(by_field["approval_limit"]["method"], "regex")
        self.assertEqual(by_field["label_fee"]["method"], "regex")

    def test_wrong_or_duplicate_evidence_id_is_rejected(self):
        # #Q999 does not exist; duplicate Standard policy applies answer has evidence_usable=False
        from harness.store import Store
        from harness.factory import Factory
        from harness import model as model_mod
        s = Store(os.path.join(self.td, "pre.db"))
        try:
            f = Factory(s)
            with patch.object(model_mod, "stage_config", side_effect=lambda n: _disabled_cfg()):
                pre_ans, _ = f._discover(_FakeWorld(), "ORD-0", {"run_id": "R0", "request_text": "build"}, "prod-pre")
        finally:
            s.db.close()
        dup_qn = next(f"#Q{i}" for i, a in enumerate(pre_ans, 1) if not a.get("evidence_usable", True))
        proposals = [
            {"field": "approval_limit", "value": 999, "evidence_qn": "#Q999"},
            {"field": "return_window", "value": 45, "evidence_qn": dup_qn},
        ]
        _, mold = self._run_discover(json.dumps(proposals))
        self.assertEqual(str(mold["policy"]["approval_limit"]), "200")
        self.assertEqual(mold["policy"]["return_window"], 45)
        by_field = {d["field"]: d for d in mold["decisions"]}
        self.assertEqual(by_field["approval_limit"]["method"], "regex")
        self.assertEqual(by_field["return_window"]["method"], "regex")

    def test_malformed_json_falls_back_to_regex(self):
        _, mold = self._run_discover("{not valid json at all...")
        pol = mold["policy"]
        self.assertEqual(str(pol["approval_limit"]), "200")
        self.assertEqual(str(pol["label_fee"]), "5")
        self.assertEqual(pol["return_window"], 45)
        self.assertEqual(pol["late_window"], 75)
        self.assertEqual(pol["repeat_limit"], 2)
        self.assertEqual(pol["signature"], "North Ridge Support")
        by_field = {d["field"]: d for d in mold["decisions"]}
        for field in ("approval_limit", "label_fee", "return_window", "late_window", "repeat_limit", "signature"):
            self.assertEqual(by_field[field]["source"], "confirmed")
            self.assertEqual(by_field[field]["method"], "regex")

    def test_present_but_wrong_number_conflict_prefers_regex_and_records_conflict(self):
        from harness.store import Store
        from harness.factory import Factory
        from harness import model as model_mod

        class _SwapWorld(_FakeWorld):
            def call(self, name, args=None, deadline=None):
                if name == "ask_person":
                    q = (args or {}).get("question", "").lower()
                    if "normal return window" in q:
                        return {"answer": "Standard window is 30 days for a full refund; label fee is $8."}
                    if "return label fee" in q:
                        return {"answer": "Customer-fault return label fee is $8 even within the 30-day return window."}
                return super().call(name, args, deadline)

        s = Store(os.path.join(self.td, "pre.db"))
        try:
            f = Factory(s)
            with patch.object(model_mod, "stage_config", side_effect=lambda n: _disabled_cfg()):
                pre_ans, _ = f._discover(_SwapWorld(), "ORD-0", {"run_id": "R0", "request_text": "build"}, "prod-pre")
        finally:
            s.db.close()
        qmap = self._qn_map(pre_ans)
        q_win = qmap["Standard window is 30 days for a full refund; label fee is $8."]
        q_fee = qmap["Customer-fault return label fee is $8 even within the 30-day return window."]

        # Model swaps them using numbers that literally appear in the cited answers:
        proposals = [
            {"field": "return_window_days", "value": 8, "evidence_qn": q_win},
            {"field": "label_fee", "value": 30, "evidence_qn": q_fee},
        ]
        srv = _start_server(json.dumps(proposals))
        try:
            os.environ["HARNESS_MODEL_BASE_URL"] = f"http://127.0.0.1:{srv.server_port}"
            s2 = Store(os.path.join(self.td, "state.db"))
            try:
                f2 = Factory(s2)
                with patch.object(
                    model_mod, "stage_config",
                    side_effect=lambda n: _enabled_cfg() if n == "mold_extract" else _disabled_cfg(),
                ):
                    _, mold = f2._discover(_SwapWorld(), "ORD-1", {"run_id": "R1", "request_text": "build"}, "prod-swap")
            finally:
                s2.db.close()
        finally:
            srv.shutdown()
            srv.server_close()

        self.assertEqual(mold["policy"]["return_window"], 30)
        self.assertEqual(str(mold["policy"]["label_fee"]), "8")
        by_field = {d["field"]: d for d in mold["decisions"]}
        self.assertEqual(by_field["return_window"]["method"], "regex")
        self.assertEqual(by_field["return_window"]["model_conflict"], "8")
        self.assertEqual(by_field["label_fee"]["method"], "regex")
        self.assertEqual(by_field["label_fee"]["model_conflict"], "30")


if __name__ == "__main__":
    unittest.main()
