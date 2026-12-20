import base64
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import factory as fm
from harness import log, server, stage
from harness.store import Store
from harness.world import WorldError
from tests.fake_world import FakeWorld

ROOT = Path(__file__).resolve().parents[1]
DOCUMENTED_STATES = ["queued", "discovering", "building", "testing", "deploying", "live", "failed"]
ORDER_STATUS_SCHEMA = {
    "type": "object",
    "properties": {
        "state": {"type": "string", "enum": DOCUMENTED_STATES},
        "stage": {"type": "string"},
        "note": {"type": "string"},
        "release": {"type": "string"},
    },
    "required": ["state", "stage", "note", "release"],
    "additionalProperties": False,
}


def validate(value, schema, root=None, path="$"):
    errors = []
    _validate(value, schema, root or schema, path, errors)
    return errors


def _validate(value, schema, root, path, errors):
    if not isinstance(schema, dict):
        return
    if schema.get("nullable") and value is None:
        return
    if "anyOf" in schema:
        for branch in schema["anyOf"]:
            if not _validate(value, branch, root, path, []):
                return
        errors.append(f"{path}: anyOf did not match")
        return
    t = schema.get("type")
    if isinstance(t, list):
        if not any(_type_ok(value, x) for x in t):
            errors.append(f"{path}: type not in {t}")
            return
    elif t and not _type_ok(value, t):
        errors.append(f"{path}: expected {t}")
        return
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: not in enum")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: minLength")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: maxLength")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            errors.append(f"{path}: pattern")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing required {key}")
        props = schema.get("properties") or {}
        patterns = schema.get("patternProperties") or {}
        for key, child in value.items():
            child_path = f"{path}.{key}"
            if key in props:
                _validate(child, props[key], root, child_path, errors)
                continue
            matched = False
            for pattern, child_schema in patterns.items():
                if re.fullmatch(pattern, key):
                    _validate(child, child_schema, root, child_path, errors)
                    matched = True
                    break
            if matched:
                continue
            additional = schema.get("additionalProperties", True)
            if additional is False:
                errors.append(f"{child_path}: additional property")
            elif isinstance(additional, dict):
                _validate(child, additional, root, child_path, errors)
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, child in enumerate(value):
            _validate(child, schema["items"], root, f"{path}[{i}]", errors)


def _type_ok(value, t):
    if t == "null":
        return value is None
    if t == "string":
        return isinstance(value, str)
    if t == "object":
        return isinstance(value, dict)
    if t == "array":
        return isinstance(value, list)
    if t == "boolean":
        return isinstance(value, bool)
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return True


class _ShimWorld:
    def __init__(self, url, token, label="world"):
        self.url, self.token, self.label = url, token, label

    def tools(self):
        from tests.fake_world import SCHEMAS
        return SCHEMAS

    def call(self, tool, args, deadline=None):
        state = FrontDoorSchemaTest.STATE
        if state["reject"] and tool == "mark_build_complete":
            raise WorldError("invalid_args: mark_build_complete:check release.run_id,release.virtual_now")
        out, is_err = state["world"].call(tool, args)
        if is_err:
            raise WorldError(str(out)[:300])
        return out


class _NoThread:
    def __init__(self, *_a, **_kw):
        pass

    def start(self):
        pass


class _StopBuilding(BaseException):
    pass


class FrontDoorSchemaTest(unittest.TestCase):
    STATE = {"world": None, "reject": False}

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="front-door-schema-")
        cls.old_env = {k: os.environ.get(k) for k in (
            "DATA_DIR", "LEDGER_DIR", "SIMHOURS_WORKDIR", "GIT_COMMIT", "PUBLIC_URL",
            "SIMHOURS_SIGNING_SECRET", "SIMHOURS_SECRET")}
        os.environ["DATA_DIR"] = cls.tmp
        os.environ["LEDGER_DIR"] = cls.tmp
        os.environ["SIMHOURS_WORKDIR"] = cls.tmp
        os.environ["GIT_COMMIT"] = "abc1234def5678"
        os.environ["PUBLIC_URL"] = "https://example.invalid"
        for key in ("SIMHOURS_SIGNING_SECRET", "SIMHOURS_SECRET"):
            os.environ.pop(key, None)
        cls.patches = [
            mock.patch.object(log, "capture", lambda *_a, **_kw: None),
            mock.patch.object(stage, "export_to_repo", lambda *_a, **_kw: None),
            mock.patch.object(fm, "WorldClient", _ShimWorld),
        ]
        for p in cls.patches:
            p.start()
        cls.addClassCleanup(cls._restore)

        world = FakeWorld()
        world.orders["O-1"] = {"order_id": "O-1", "customer": "c@example.com",
                               "delivered_at": "2026-12-01", "lines": [
                                   {"line_id": "L1", "name": "Rain jacket", "paid": 10000,
                                    "refunded": 0, "list_price": 10000}]}
        cls.STATE["world"] = world
        cls.STATE["reject"] = False
        cls.store = Store(os.path.join(cls.tmp, "harness.db"))
        cls.factory = fm.Factory(cls.store)
        server.FACTORY = cls.factory
        cls.world = {"mcp_url": "https://fake.invalid/mcp", "factory_token": "f", "app_token": "a"}
        cls.answers = cls._build_answers()

    @classmethod
    def _restore(cls):
        for p in reversed(cls.patches):
            p.stop()
        for key, value in cls.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    @classmethod
    def _new_args(cls, oid, run, text="Build a refund desk for Halden Trail."):
        return {"order_id": oid, "run_id": run, "kind": "new_product", "request_text": text,
                "world": cls.world, "virtual_now": "2026-12-14T10:00:00-05:00"}

    @classmethod
    def _submit(cls, args):
        with mock.patch.object(fm.threading, "Thread", _NoThread):
            return server.TOOLS["submit_order"](args)

    @classmethod
    def _status(cls, oid):
        return server.TOOLS["order_status"]({"order_id": oid})

    @classmethod
    def _build_answers(cls):
        answers = {}
        inputs = {}

        a = cls._new_args("A-QUEUED", "R-A")
        cls._submit(a)
        inputs["queued"] = a
        answers["queued"] = cls._status("A-QUEUED")

        b = cls._new_args("B-BUILDING", "R-B")
        bpid = cls._submit(b)["product_id"]
        orig_set = fm._set

        def stop_at_building(store, key, **fields):
            result = orig_set(store, key, **fields)
            if fields.get("state") == "building":
                raise _StopBuilding()
            return result

        with mock.patch.object(fm, "_set", stop_at_building):
            try:
                cls.factory._run_new(cls.factory._order_key("B-BUILDING", "R-B"), "B-BUILDING", b, bpid)
            except _StopBuilding:
                pass
        inputs["building"] = b
        answers["building"] = cls._status("B-BUILDING")

        c = cls._new_args("C-SUCCESS", "R-C")
        cpid = cls._submit(c)["product_id"]
        cls.factory._run_new(cls.factory._order_key("C-SUCCESS", "R-C"), "C-SUCCESS", c, cpid)
        inputs["live"] = c
        answers["live"] = cls._status("C-SUCCESS")
        cls.completed = cls.STATE["world"].completed

        d = cls._new_args("D-REJECTED", "R-D")
        dpid = cls._submit(d)["product_id"]
        cls.STATE["reject"] = True
        try:
            cls.factory._run_new(cls.factory._order_key("D-REJECTED", "R-D"), "D-REJECTED", d, dpid)
        finally:
            cls.STATE["reject"] = False
        inputs["failed"] = d
        answers["failed"] = cls._status("D-REJECTED")

        e = {"order_id": "E-CHANGE", "run_id": "R-E", "kind": "change", "product_id": cpid,
             "request_text": "Return window is 45 days from November 15 to December 31; approval limit drops to $150.",
             "world": cls.world, "virtual_now": "2026-12-15T10:00:00-05:00"}
        cls._submit(e)
        inputs["change"] = e
        answers["change"] = cls._status("E-CHANGE")

        inputs["unknown"] = {"order_id": "NO-SUCH-ORDER"}
        answers["unknown"] = cls._status("NO-SUCH-ORDER")
        cls.inputs = inputs
        return answers

    def assert_schema_valid(self, answer):
        errors = validate(answer, ORDER_STATUS_SCHEMA)
        self.assertEqual(errors, [], f"{answer} -> {errors}")

    def test_all_states_validate(self):
        self.assertEqual(set(self.answers), {"queued", "building", "live", "failed", "change", "unknown"})
        for label, answer in self.answers.items():
            with self.subTest(state=label):
                self.assert_schema_valid(answer)

    def test_order_id_input_is_string(self):
        for label, args in self.inputs.items():
            with self.subTest(state=label):
                self.assertIsInstance(args["order_id"], str)

    def test_documented_status_values_only(self):
        for label, answer in self.answers.items():
            with self.subTest(state=label):
                self.assertIn(answer["state"], DOCUMENTED_STATES)

    def test_no_null_where_string_documented(self):
        for label, answer in self.answers.items():
            with self.subTest(state=label):
                for key in ("state", "stage", "note", "release"):
                    self.assertIsInstance(answer[key], str)

    def test_no_extra_undocumented_keys(self):
        for label, answer in self.answers.items():
            with self.subTest(state=label):
                self.assertEqual(set(answer), set(ORDER_STATUS_SCHEMA["properties"]))

    def test_failed_state_has_string_reason(self):
        failed = self.answers["failed"]
        self.assertEqual(failed["state"], "failed")
        self.assertIn("invalid_args: mark_build_complete:check", failed["note"])

    def test_successful_mark_build_complete_reached_fake_world(self):
        self.assertIsNotNone(self.completed)
        release = self.completed["release"]
        self.assertNotIn("run_id", release)
        self.assertNotIn("virtual_now", release)
        self.assertEqual(release["version"], "1.0.0")
        self.assertEqual(self.answers["live"]["release"], "1.0.0")

    def test_checker_supports_required_keywords(self):
        schema = {"type": "object", "properties": {
            "a": {"type": "string", "minLength": 1, "maxLength": 3, "pattern": "^[a-z]+$"},
            "b": {"type": ["string", "null"], "nullable": True},
            "c": {"type": "array", "items": {"type": "integer"}},
            "d": {"anyOf": [{"type": "boolean"}, {"enum": ["x"]}]},
        }, "required": ["a"], "additionalProperties": False}
        self.assertEqual(validate({"a": "abc", "b": None, "c": [1, 2], "d": True}, schema), [])
        self.assertNotEqual(validate({"a": "abcd"}, schema), [])
        self.assertNotEqual(validate({"a": "a", "extra": 1}, schema), [])


if __name__ == "__main__":
    unittest.main()
