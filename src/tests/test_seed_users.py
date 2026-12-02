"""Seeder tests using only the standard library and an in-memory Cosmos fake."""

from __future__ import annotations

import base64
import copy
import io
import json
import socket
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mcp_server import seed_users as seed


def payload(*rows: dict) -> dict:
    return {"users": list(rows) or [
        {"email": "requestor@example.com", "displayName": "Requestor", "role": "Requestor"}
    ]}


def existing(**changes: object) -> dict:
    return {
        "id": "legacy-id", "email": "REQUESTOR@example.com",
        "displayName": "Requestor", "role": "Requestor", "expertType": None,
        "isActive": True, "createdAt": "original-created", "updatedAt": "original-updated",
        "_etag": "etag-1", "preferences": {"keep": True}, **changes,
    }


class FakeCosmos:
    def __init__(self, *items: dict):
        self.items = copy.deepcopy(list(items))
        self.queries: list = []
        self.writes: list = []

    def query_items(self, container_name: str, query: str, parameters: list) -> list:
        assert container_name == "Users"
        self.queries.append((query, parameters))
        values = {entry["name"]: entry["value"] for entry in parameters}
        return copy.deepcopy([
            item for item in self.items
            if item.get("id") == values["@id"] or (
                "@email" in values and isinstance(item.get("email"), str)
                and item["email"].lower() == values["@email"]
            )
        ])

    def create_item(self, container_name: str, item: dict) -> None:
        assert container_name == "Users"
        if any(record["id"] == item["id"] for record in self.items):
            raise RuntimeError("conflict")
        self.writes.append(("create", copy.deepcopy(item)))
        self.items.append({**copy.deepcopy(item), "_etag": "created-etag"})

    def replace_item(self, container_name: str, item_id: str, item: dict, etag: str) -> None:
        assert container_name == "Users"
        for index, record in enumerate(self.items):
            if record["id"] == item_id:
                if etag != record["_etag"]:
                    raise RuntimeError("precondition failed")
                self.writes.append(("replace", copy.deepcopy(item), etag))
                self.items[index] = {**copy.deepcopy(item), "_etag": "replaced-etag"}
                return
        raise RuntimeError("not found")


class ValidationTests(unittest.TestCase):
    def test_example_and_normalization(self):
        example = Path(__file__).resolve().parents[2] / "config" / "users.example.json"
        self.assertEqual(len(seed.validate_users(seed.load_payload(file=str(example)))), 3)
        document = payload()
        document["users"][0].update(email=" REQUESTOR@Example.COM ", displayName=" Requestor ")
        self.assertEqual(seed.validate_users(document)[0]["email"], "requestor@example.com")
        self.assertEqual(seed.validate_users(document)[0]["displayName"], "Requestor")
        self.assertEqual(document["users"][0]["email"], " REQUESTOR@Example.COM ")

    def test_all_invalid_inputs_are_rejected_before_queries(self):
        invalid = [None, [], {}, {"users": []}, {"users": {}},
                   {"users": [None]}, {"users": [{}]},
                   {**payload(), "unknown": True}]
        for changes in [
            {"email": None}, {"email": ""}, {"email": "bad"},
            {"email": "a..b@example.com"}, {"email": ".a@example.com"},
            {"email": "a.@example.com"}, {"email": "a@-example.com"},
            {"email": "a\n@example.com"}, {"email": "x" * 65 + "@example.com"},
            {"displayName": None}, {"displayName": " "}, {"displayName": 1},
            {"displayName": "line\nbreak"}, {"role": "Admin"}, {"role": []},
            {"expertType": "Legal"}, {"isActive": "true"}, {"isActive": 1},
            {"unknown": "secret"}, {"role": "LegalExpert"},
            {"role": "TaxExpert", "expertType": "Legal"},
        ]:
            document = payload()
            document["users"][0].update(changes)
            invalid.append(document)
        invalid.append(payload(payload()["users"][0], {
            "email": "REQUESTOR@example.com", "displayName": "Other", "role": "Requestor",
        }))
        for document in invalid:
            with self.subTest(document=document):
                db = FakeCosmos()
                with self.assertRaises(seed.SeedError):
                    seed.seed_users(db, document)
                self.assertEqual(db.queries, [])
                self.assertEqual(db.writes, [])

    def test_base64_and_duplicate_json_fields(self):
        encoded = base64.b64encode(json.dumps(payload()).encode()).decode()
        self.assertEqual(seed.load_payload(encoded=encoded), payload())
        for text in ["", "not-base64", base64.b64encode(b"").decode(),
                     base64.b64encode(b"\xff").decode(),
                     base64.b64encode(b'{"users":[],"users":[]}').decode()]:
            with self.subTest(text=text), self.assertRaises(seed.SeedError):
                seed.load_payload(encoded=text)

    def test_empty_and_missing_file(self):
        with patch.object(Path, "read_text", return_value=""):
            with self.assertRaises(seed.SeedError):
                seed.load_payload(file="unused")
        with patch.object(Path, "read_text", side_effect=FileNotFoundError("sensitive path")):
            with self.assertRaisesRegex(seed.SeedError, "^Unable to read"):
                seed.load_payload(file="unused")


class SeedingTests(unittest.TestCase):
    def test_create_and_idempotent_rerun(self):
        db = FakeCosmos()
        self.assertEqual(seed.seed_users(db, payload()), {"created": 1, "updated": 0, "unchanged": 0})
        original = copy.deepcopy(db.items)
        self.assertEqual(db.items[0]["id"], seed.user_id("REQUESTOR@example.com"))
        self.assertEqual(db.items[0]["email"], "requestor@example.com")
        self.assertEqual(seed.seed_users(db, payload()), {"created": 0, "updated": 0, "unchanged": 1})
        self.assertEqual(db.items, original)
        self.assertEqual(len(db.writes), 1)

    def test_existing_uppercase_email_is_not_duplicated(self):
        db = FakeCosmos(existing())
        self.assertEqual(seed.seed_users(db, payload())["unchanged"], 1)
        self.assertEqual(db.writes, [])
        self.assertIn("LOWER(c.email)", db.queries[0][0])

    def test_display_name_update_preserves_identity_and_unrelated_fields(self):
        before = existing(displayName="Old")
        db = FakeCosmos(before)
        self.assertEqual(seed.seed_users(db, payload())["updated"], 1)
        after = db.items[0]
        for field in ("id", "email", "createdAt", "preferences"):
            self.assertEqual(after[field], before[field])
        self.assertEqual(after["displayName"], "Requestor")
        self.assertNotEqual(after["updatedAt"], before["updatedAt"])
        self.assertEqual(db.writes[0][2], "etag-1")

    def test_protected_changes_require_opt_in(self):
        for changes in [
            {"role": "TaxExpert", "expertType": "Tax"},
            {"expertType": "Legal"}, {"isActive": False},
        ]:
            with self.subTest(changes=changes):
                db = FakeCosmos(existing(**changes))
                with self.assertRaisesRegex(seed.SeedError, "protected fields"):
                    seed.seed_users(db, payload())
                self.assertEqual(db.writes, [])
                self.assertEqual(seed.seed_users(db, payload(), allow_role_updates=True)["updated"], 1)
                self.assertEqual(db.items[0]["role"], "Requestor")
                self.assertIsNone(db.items[0]["expertType"])
                self.assertTrue(db.items[0]["isActive"])

    def test_explicit_deactivation_and_expert_transition(self):
        db = FakeCosmos(existing())
        document = payload({
            "email": "requestor@example.com", "displayName": "Expert", "role": "LegalExpert",
            "expertType": "Legal", "isActive": False,
        })
        seed.seed_users(db, document, allow_role_updates=True)
        self.assertEqual(db.items[0]["expertType"], "Legal")
        self.assertFalse(db.items[0]["isActive"])
        self.assertEqual(seed.seed_users(db, document)["unchanged"], 1)

    def test_all_preflight_failures_precede_any_write(self):
        new_user = {"email": "new@example.com", "displayName": "New", "role": "Requestor"}
        cases = [
            [existing(), existing(id="duplicate-id")],
            [existing(role="TaxExpert", expertType="Tax")],
            [existing(displayName="Old", _etag=None)],
            [existing(id="")],
            [existing(), existing(email="someone@example.com")],
            [existing(id=seed.user_id("requestor@example.com"), email="other@example.com")],
        ]
        for records in cases:
            with self.subTest(records=records):
                db = FakeCosmos(*records)
                with self.assertRaises(seed.SeedError):
                    seed.seed_users(db, payload(new_user, payload()["users"][0]))
                self.assertEqual(db.writes, [])

    def test_service_failures_are_not_swallowed(self):
        db = FakeCosmos(existing(displayName="Old"))
        with patch.object(db, "replace_item", side_effect=RuntimeError("precondition failed")):
            with self.assertRaisesRegex(RuntimeError, "precondition failed"):
                seed.seed_users(db, payload())

    def test_runtime_adapter_enforces_real_sdk_etag_condition(self):
        store = seed._RuntimeStore.__new__(seed._RuntimeStore)
        store.db = Mock()
        condition = object()
        core = SimpleNamespace(MatchConditions=SimpleNamespace(IfNotModified=condition))
        with patch.dict("sys.modules", {"azure.core": core}):
            store.replace_item("Users", "legacy-id", {"id": "legacy-id"}, "etag-1")
        store.db._container.return_value.replace_item.assert_called_once_with(
            item="legacy-id", body={"id": "legacy-id"}, etag="etag-1", match_condition=condition,
        )


class CLITests(unittest.TestCase):
    def invoke(self, args: list[str], env: dict | None = None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict("os.environ", env or {}, clear=True), redirect_stdout(stdout), redirect_stderr(stderr):
            result = seed.main(args)
        return result, stdout.getvalue(), stderr.getvalue()

    def test_cli_sources_and_summary_only(self):
        encoded = base64.b64encode(json.dumps(payload()).encode()).decode()
        counts = {"created": 1, "updated": 0, "unchanged": 0}
        for args, env, allowed in [
            (["--base64", encoded], {}, False),
            ([], {"SEED_USERS_BASE64": encoded}, False),
            (["--base64", encoded, "--allow-role-updates"], {}, True),
            (["--file", "client.json"], {"SEED_USERS_BASE64": "ignored"}, False),
        ]:
            with self.subTest(args=args), patch.object(seed, "_run_runtime", return_value=counts) as run:
                with patch.object(Path, "read_text", return_value=json.dumps(payload())):
                    code, out, err = self.invoke(args, env)
                self.assertEqual(code, 0)
                self.assertEqual(out, "Seed complete: created=1, updated=0, unchanged=0\n")
                self.assertEqual(err, "")
                self.assertEqual(run.call_args.kwargs["allow_role_updates"], allowed)

    def test_invalid_cli_never_initializes_runtime(self):
        bad = base64.b64encode(json.dumps({"users": [{"email": "private@example.com"}]}).encode()).decode()
        for args in [[], ["--base64", bad], ["--base64", "invalid"], ["--base64", ""]]:
            with self.subTest(args=args), patch.object(seed, "_run_runtime") as run:
                code, out, err = self.invoke(args)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertNotIn("private@example.com", err)
                self.assertNotIn(bad, err)
                run.assert_not_called()

    def test_cli_failure_is_nonzero(self):
        encoded = base64.b64encode(json.dumps(payload()).encode()).decode()
        with patch.object(seed, "_run_runtime", side_effect=seed.SeedError("Database operation failed.")):
            self.assertEqual(self.invoke(["--base64", encoded])[0], 1)

    def test_conflicting_sources_and_boolean_value_are_rejected(self):
        for args in [["--file", "a", "--base64", "b"], ["--allow-role-updates", "false"]]:
            with self.subTest(args=args), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    seed.main(args)
                self.assertEqual(error.exception.code, 2)


class PrivateEndpointTests(unittest.TestCase):
    endpoint = "https://account.documents.azure.com:443/"

    @staticmethod
    def answers(*addresses: str) -> list:
        return [
            (socket.AF_INET6 if ":" in address else socket.AF_INET,
             socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443))
            for address in addresses
        ]

    def test_only_private_answers_are_accepted(self):
        for addresses in [
            ("10.0.1.4",), ("172.16.0.4", "172.31.255.254"),
            ("192.168.1.4", "fd00::4"), ("::ffff:10.0.1.4",),
        ]:
            with self.subTest(addresses=addresses):
                with patch.object(seed.socket, "getaddrinfo", return_value=self.answers(*addresses)) as resolve:
                    seed.verify_private_endpoint(self.endpoint)
                resolve.assert_called_once_with(
                    "account.documents.azure.com", 443, type=socket.SOCK_STREAM,
                )

    def test_public_mixed_and_non_private_answers_are_rejected(self):
        for addresses in [
            ("8.8.8.8",), ("10.0.1.4", "8.8.8.8"),
            ("10.0.1.4", "2606:4700:4700::1111"),
            ("127.0.0.1",), ("169.254.1.4",), ("0.0.0.0",), ("224.0.0.1",),
            ("::1",), ("fe80::4",), ("::",), ("ff02::1",),
            ("192.0.2.1",), ("2001:db8::1",), ("not-an-address",),
            ("::ffff:8.8.8.8",), (),
        ]:
            with self.subTest(addresses=addresses):
                with patch.object(seed.socket, "getaddrinfo", return_value=self.answers(*addresses)):
                    with self.assertRaises(seed.SeedError):
                        seed.verify_private_endpoint(self.endpoint)

    def test_dns_failure_is_sanitized(self):
        with patch.object(seed.socket, "getaddrinfo", side_effect=socket.gaierror("sensitive details")):
            with self.assertRaisesRegex(seed.SeedError, "^Cosmos hostname could not be resolved"):
                seed.verify_private_endpoint(self.endpoint)

    def test_demo_requires_only_public_unicast_answers(self):
        for addresses in [("8.8.8.8",), ("2606:4700:4700::1111",), ("::ffff:8.8.8.8",)]:
            with self.subTest(addresses=addresses), patch.object(
                seed.socket, "getaddrinfo", return_value=self.answers(*addresses),
            ):
                seed.verify_private_endpoint(self.endpoint, require_private=False)
        for addresses in [
            ("10.0.1.4",), ("8.8.8.8", "192.168.1.4"), ("fd00::4",),
            ("127.0.0.1",), ("169.254.1.4",), ("0.0.0.0",), ("224.0.0.1",),
            ("::1",), ("fe80::4",), ("::",), ("ff0e::1",), ("::ffff:10.0.1.4",),
            ("192.0.2.1",), ("2001:db8::1",), ("not-an-address",), (),
        ]:
            with self.subTest(addresses=addresses), patch.object(
                seed.socket, "getaddrinfo", return_value=self.answers(*addresses),
            ), self.assertRaises(seed.SeedError):
                seed.verify_private_endpoint(self.endpoint, require_private=False)

    def test_demo_still_requires_https_endpoint(self):
        with patch.object(seed.socket, "getaddrinfo") as resolve, self.assertRaises(seed.SeedError):
            seed.verify_private_endpoint("http://account.documents.azure.com", require_private=False)
        resolve.assert_not_called()

    def test_invalid_runtime_mode_fails_before_dns_or_database(self):
        with patch.dict("os.environ", {"DEPLOYMENT_MODE": "demo"}, clear=True), patch.object(
            seed, "verify_private_endpoint",
        ) as verify, patch.object(seed, "_RuntimeStore") as store, self.assertRaises(seed.SeedError):
            seed._run_runtime(payload(), allow_role_updates=False)
        verify.assert_not_called()
        store.assert_not_called()

    def test_runtime_passes_explicit_mode_to_dns_check(self):
        for mode, private in (("Standard", True), ("Demo", False)):
            with self.subTest(mode=mode), patch.dict("os.environ", {
                "DEPLOYMENT_MODE": mode, "COSMOS_ENDPOINT": self.endpoint,
            }, clear=True), patch.object(seed, "verify_private_endpoint") as verify, patch.object(
                seed, "_RuntimeStore",
            ), patch.object(seed, "seed_users", return_value={"created": 3}):
                self.assertEqual(seed._run_runtime(payload(), allow_role_updates=False), {"created": 3})
            verify.assert_called_once_with(self.endpoint, require_private=private)

    def test_invalid_endpoint_does_not_resolve(self):
        for endpoint in [
            None, "", "account.documents.azure.com", "http://account.documents.azure.com",
            "https://", "https://[invalid", "https://host:invalid", "https://host:99999",
            "https://user:secret@host", "https://host/path", "https://host/?secret=1",
        ]:
            with self.subTest(endpoint=endpoint), patch.object(seed.socket, "getaddrinfo") as resolve:
                with self.assertRaises(seed.SeedError):
                    seed.verify_private_endpoint(endpoint)
                resolve.assert_not_called()

    def test_runtime_checks_dns_before_constructing_database(self):
        with patch.dict("os.environ", {"COSMOS_ENDPOINT": self.endpoint}, clear=True):
            with patch.object(seed.socket, "getaddrinfo", return_value=self.answers("8.8.8.8")):
                with patch.object(seed, "_RuntimeStore") as store:
                    with self.assertRaises(seed.SeedError):
                        seed._run_runtime(payload(), allow_role_updates=False)
                    store.assert_not_called()

    def test_cli_dns_failure_returns_nonzero_without_payload(self):
        encoded = base64.b64encode(json.dumps(payload()).encode()).decode()
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict("os.environ", {"COSMOS_ENDPOINT": self.endpoint}, clear=True):
            with patch.object(seed.socket, "getaddrinfo", side_effect=socket.gaierror()):
                with patch.object(seed, "_RuntimeStore") as store:
                    with redirect_stdout(stdout), redirect_stderr(stderr):
                        self.assertEqual(seed.main(["--base64", encoded]), 1)
                    store.assert_not_called()
        self.assertEqual(stdout.getvalue(), "")
        self.assertNotIn("requestor@example.com", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
