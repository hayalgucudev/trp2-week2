import json, re, unittest
from pathlib import Path
from unittest import mock


from harness.release import build_release_args, build_change_live_args, conform_args_to_tool_schema
from harness.world import WorldClient, WorldError

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "world_schemas.json"


def load_schemas():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _resolve_ref(schema, root):
    if not isinstance(schema, dict):
        return schema
    ref = schema.get("$ref")
    if not isinstance(ref, str):
        return schema
    if ref.startswith("#/"):
        node = root
        for part in ref[2:].split("/"):
            if not isinstance(node, dict):
                return schema
            node = node.get(part)
        if isinstance(node, dict):
            merged = dict(node)
            for k, v in schema.items():
                if k != "$ref":
                    merged.setdefault(k, v)
            return merged
    return schema


def _matches(value, schema, root):
    errs = []
    _validate(value, schema, root, "$", errs)
    return errs


def _validate(value, schema, root, path, errs):
    if not isinstance(schema, dict):
        return
    schema = _resolve_ref(schema, root)
    if "anyOf" in schema:
        # valid if any branch matches
        for br in schema["anyOf"]:
            e = []
            _validate(value, br, root, path, e)
            if not e:
                return
        errs.append(f"{path}: anyOf did not match")
        return
    t = schema.get("type")
    if t == "null":
        if value is not None:
            errs.append(f"{path}: expected null")
        return
    if t == "string":
        if not isinstance(value, str):
            errs.append(f"{path}: expected string")
            return
        if "minLength" in schema and len(value) < schema["minLength"]:
            errs.append(f"{path}: minLength")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errs.append(f"{path}: maxLength")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            errs.append(f"{path}: pattern")
        if "enum" in schema and value not in schema["enum"]:
            errs.append(f"{path}: enum")
        return
    if t == "integer":
        if not isinstance(value, int) or isinstance(value, bool):
            errs.append(f"{path}: expected integer")
        return
    if t == "number":
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            errs.append(f"{path}: expected number")
        return
    if t == "boolean":
        if not isinstance(value, bool):
            errs.append(f"{path}: expected boolean")
        return
    if t == "object":
        if not isinstance(value, dict):
            errs.append(f"{path}: expected object")
            return
        props = schema.get("properties") or {}
        required = schema.get("required") or []
        for k in required:
            if k not in value:
                errs.append(f"{path}: missing required {k}")
        additional = schema.get("additionalProperties", True)
        pattern_props = schema.get("patternProperties") or {}
        for k, v in value.items():
            kp = f"{path}.{k}"
            if k in props:
                _validate(v, props[k], root, kp, errs)
                continue
            matched = False
            for pat, ps in pattern_props.items():
                if re.fullmatch(pat, k):
                    _validate(v, ps, root, kp, errs)
                    matched = True
                    break
            if matched:
                continue
            if additional is False:
                errs.append(f"{path}: additional property {k} not allowed")
            elif isinstance(additional, dict):
                _validate(v, additional, root, kp, errs)
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            errs.append(f"{path}: maxProperties")
        return
    if t == "array":
        if not isinstance(value, list):
            errs.append(f"{path}: expected array")
            return
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for i, item in enumerate(value):
                _validate(item, item_schema, root, f"{path}[{i}]", errs)
        return
    # no type: accept


class FakeRejectingWorld:
    """Simulates the world's tool validation: rejects unknown top-level/nested keys per schema."""

    def __init__(self, schemas):
        self.schemas = schemas

    def validate(self, tool, args):
        schema = self.schemas[tool]
        errs = _matches(args, schema, schema)
        # mimic world's error style
        bad = []
        for e in errs:
            # extract field names for the message
            m = re.search(r"additional property (\S+) not allowed", e)
            if m:
                bad.append(m.group(1).replace("$.", ""))
            m2 = re.search(r"missing required (\S+)", e)
            if m2:
                bad.append(m2.group(1))
        if errs:
            fields = ",".join(bad) if bad else "schema"
            raise WorldError(f"invalid_args: {tool}:check {fields}")
        return True


class ReleaseSchemaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schemas = load_schemas()

    def test_schemas_fixture_has_three_tools(self):
        self.assertEqual(set(self.schemas.keys()), {"ask_person", "mark_build_complete", "report_change_live"})

    def test_release_full_validates(self):
        release = build_release_args(
            product_id="halden-abc12345",
            version="1.0.0",
            repo_url="https://github.com/hayalgucudev/trp2-week2",
            commit_sha="82600c9",
            webhook_url="https://example.com/webhook",
            endpoints={"health": "https://example.com/health"},
            notes="Deterministic refund desk. Defaults marked in mold: none",
        )
        args = {"order_id": "ORD-1", "release": release}
        errs = _matches(args, self.schemas["mark_build_complete"], self.schemas["mark_build_complete"])
        self.assertEqual(errs, [])
        FakeRejectingWorld(self.schemas).validate("mark_build_complete", args)

    def test_release_minimal_no_remote_no_commit_validates(self):
        release = build_release_args(
            product_id="halden-abc12345",
            version="1.0.0",
            repo_url=None,
            commit_sha=None,
            webhook_url=None,
            endpoints=None,
            notes=None,
        )
        self.assertEqual(release, {"product_id": "halden-abc12345", "version": "1.0.0"})

        args = {"order_id": "ORD-2", "release": release}
        errs = _matches(args, self.schemas["mark_build_complete"], self.schemas["mark_build_complete"])
        self.assertEqual(errs, [])
        FakeRejectingWorld(self.schemas).validate("mark_build_complete", args)

    def test_release_builder_omits_invalid_and_truncates_notes(self):
        release = build_release_args(
            product_id="p",
            version="1.0.0",
            repo_url="file:///tmp/nope",
            commit_sha="ZZZZZZZ",
            webhook_url="http://insecure.example.com/hook",
            endpoints={"health": "http://bad", "Bad-Key": "https://ok.example.com", "ok": "https://ok.example.com/path"},
            notes="x" * 5000,
        )
        self.assertNotIn("repo_url", release)
        self.assertNotIn("commit_sha", release)
        self.assertNotIn("webhook_url", release)
        self.assertEqual(release["endpoints"], {"ok": "https://ok.example.com/path"})
        self.assertEqual(len(release["notes"]), 1800)

    def test_unknown_fields_conformed_for_mark_build_complete(self):
        bad_release = {
            "product_id": "halden-abc12345",
            "version": "1.0.0",
            "repo_url": "https://github.com/hayalgucudev/trp2-week2",
            "commit_sha": "82600c9",
            "run_id": "RUN-123",            # not allowed
            "virtual_now": "2026-01-01T00:00:00Z",  # not allowed
            "notes": "ok",
        }
        args = {"order_id": "ORD-3", "release": bad_release}
        # raw would be rejected
        with self.assertRaises(WorldError) as ctx:
            FakeRejectingWorld(self.schemas).validate("mark_build_complete", args)
        self.assertIn("invalid_args:", str(ctx.exception))

        conformed, dropped = conform_args_to_tool_schema("mark_build_complete", args, self.schemas["mark_build_complete"])
        self.assertIn("release.run_id", dropped)
        self.assertIn("release.virtual_now", dropped)
        self.assertNotIn("run_id", conformed["release"])
        self.assertNotIn("virtual_now", conformed["release"])
        # conformed passes
        errs = _matches(conformed, self.schemas["mark_build_complete"], self.schemas["mark_build_complete"])
        self.assertEqual(errs, [])
        FakeRejectingWorld(self.schemas).validate("mark_build_complete", conformed)

    def test_worldclient_conforms_unknown_nested_fields(self):
        # simulate WorldClient with schema loaded; ensure _adapt drops nested unknown keys
        client = WorldClient("https://example.invalid/mcp", "tok", label="test")
        client._schemas = self.schemas
        client._initialized = True
        raw = {
            "order_id": "ORD-4",
            "release": {
                "product_id": "halden-abc12345",
                "version": "1.0.0",
                "commit_sha": "82600c9",
                "run_id": "RUN-123",
                "virtual_now": "2026-01-01T00:00:00Z",
            },
        }
        adapted = client._adapt("mark_build_complete", raw)
        self.assertNotIn("run_id", adapted["release"])
        self.assertNotIn("virtual_now", adapted["release"])
        self.assertEqual(adapted["release"]["version"], "1.0.0")
        FakeRejectingWorld(self.schemas).validate("mark_build_complete", adapted)

    def test_report_change_live_args_validate(self):
        args = build_change_live_args(order_id="ORD-5", version="1.1.0", commit_sha="82600c9abcd", endpoints=None)
        self.assertEqual(set(args.keys()), {"order_id", "version", "commit_sha"})
        errs = _matches(args, self.schemas["report_change_live"], self.schemas["report_change_live"])
        self.assertEqual(errs, [])
        FakeRejectingWorld(self.schemas).validate("report_change_live", args)

    def test_report_change_live_rejects_unknown_and_conforms(self):
        bad = {"order_id": "ORD-6", "version": "1.1.0", "run_id": "RUN-1", "virtual_now": "now"}
        with self.assertRaises(WorldError):
            FakeRejectingWorld(self.schemas).validate("report_change_live", bad)
        conformed, dropped = conform_args_to_tool_schema("report_change_live", bad, self.schemas["report_change_live"])
        self.assertEqual(conformed, {"order_id": "ORD-6", "version": "1.1.0"})
        self.assertIn("run_id", dropped)
        self.assertIn("virtual_now", dropped)
        FakeRejectingWorld(self.schemas).validate("report_change_live", conformed)

    def test_builder_never_includes_run_id_virtual_now(self):
        release = build_release_args(product_id="p", version="2.0.0", repo_url="https://github.com/x/y",
                                     commit_sha="0123456", notes="n")
        self.assertNotIn("run_id", release)
        self.assertNotIn("virtual_now", release)

    def test_builder_omits_invalid_required_values(self):
        release = build_release_args(version="x" * 65, product_id=123, notes=123)
        self.assertEqual(release, {})
        self.assertEqual(build_change_live_args(order_id="bad id!", version=""), {})

    def test_worldclient_logs_dropped_paths_without_values(self):
        client = WorldClient("https://example.invalid/mcp", "tok", label="test")
        client._schemas = self.schemas
        client._initialized = True
        raw = {"order_id": "ORD-7", "release": {"version": "1.0.0", "run_id": "SECRET_RUN_ID"}}
        with mock.patch("harness.world.log.capture") as capture:
            adapted = client._adapt("mark_build_complete", raw)
        self.assertNotIn("run_id", adapted["release"])
        paths = [c.kwargs.get("path") for c in capture.call_args_list if c.args[0] == "arg_dropped"]
        self.assertIn("release.run_id", paths)
        for c in capture.call_args_list:
            self.assertNotIn("SECRET_RUN_ID", repr(c))

    def test_worldclient_call_conforms_all_args(self):
        client = WorldClient("https://example.invalid/mcp", "tok", label="test")
        client._schemas = self.schemas
        client._initialized = True
        sent = {}

        def fake_rpc(method, params=None):
            if method == "tools/call":
                sent.update(params or {})
                return {"structuredContent": {"ok": True}}
            return {}

        client._rpc = fake_rpc
        raw = {"order_id": "ORD-8", "release": {
            "version": "1.0.0", "run_id": "R", "virtual_now": "N", "notes": "ok"}}
        with mock.patch("harness.world.log.capture"):
            out = client.call("mark_build_complete", raw)
        self.assertTrue(out["ok"])
        self.assertEqual(set(sent["arguments"]["release"]), {"version", "notes"})



if __name__ == "__main__":
    unittest.main()
