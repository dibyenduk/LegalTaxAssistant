"""Explicit, non-destructive user seeding.

Existing display names are updated; IDs, email spelling, createdAt, and unrelated
fields are preserved. Role, expertType, and isActive changes require opt-in.
All input and existing-record conflicts are checked before the first write.
Writes are not transactional: a concurrent modification or service failure stops
the run; rerunning safely completes any remaining work.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import ipaddress
import json
import os
import re
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5


class SeedError(ValueError):
    """A safe-to-display validation or persistence failure."""


class UserStore(Protocol):
    def query_items(
        self, container_name: str, query: str, parameters: list[dict[str, Any]]
    ) -> list[dict[str, Any]]: ...

    def create_item(self, container_name: str, item: dict[str, Any]) -> Any: ...

    def replace_item(
        self, container_name: str, item_id: str, item: dict[str, Any], etag: str
    ) -> Any: ...


_EXPERT_TYPES = {"Requestor": None, "LegalExpert": "Legal", "TaxExpert": "Tax"}
_FIELDS = {"email", "displayName", "role", "expertType", "isActive"}
_EMAIL = re.compile(
    r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+@"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z]{2,63}\Z"
)


def validate_users(payload: Any) -> list[dict[str, Any]]:
    """Validate the entire strict input, returning normalized independent rows."""
    if not isinstance(payload, dict) or set(payload) != {"users"}:
        raise SeedError("Input must contain only a users array.")
    rows = payload["users"]
    if not isinstance(rows, list) or not rows:
        raise SeedError("The users array must not be empty.")
    users = []
    emails: set[str] = set()
    for index, row in enumerate(rows, 1):
        prefix = f"User {index}: "
        if not isinstance(row, dict) or set(row) - _FIELDS:
            raise SeedError(prefix + "unknown fields or invalid object.")
        email = row.get("email")
        name = row.get("displayName")
        role = row.get("role")
        if not isinstance(email, str):
            raise SeedError(prefix + "invalid email.")
        email = email.strip().lower()
        local = email.partition("@")[0]
        if (
            len(email) > 254 or len(local) > 64 or not _EMAIL.fullmatch(email)
            or local.startswith(".") or local.endswith(".") or ".." in local
        ):
            raise SeedError(prefix + "invalid email.")
        if email in emails:
            raise SeedError(prefix + "duplicate email.")
        if (
            not isinstance(name, str) or not name.strip()
            or any(ord(char) < 32 or ord(char) == 127 for char in name)
        ):
            raise SeedError(prefix + "invalid displayName.")
        if not isinstance(role, str) or role not in _EXPERT_TYPES:
            raise SeedError(prefix + "invalid role.")
        expert_type = row.get("expertType")
        if expert_type != _EXPERT_TYPES[role]:
            raise SeedError(prefix + "expertType does not match role.")
        active = row.get("isActive", True)
        if not isinstance(active, bool):
            raise SeedError(prefix + "isActive must be boolean.")
        emails.add(email)
        users.append({
            "email": email, "displayName": name.strip(), "role": role,
            "expertType": expert_type, "isActive": active,
        })
    return users


def user_id(email: str) -> str:
    """Stable application-scoped ID for a normalized email."""
    return str(uuid5(NAMESPACE_URL, "LegalTaxAssistant:Users:" + email.strip().lower()))


def seed_users(
    db: UserStore, payload: Any, *, allow_role_updates: bool = False
) -> dict[str, int]:
    """Preflight every row before applying a create/conditional-replace plan."""
    users = validate_users(payload)
    if not isinstance(allow_role_updates, bool):
        raise SeedError("allow_role_updates must be boolean.")
    plan: list[tuple[str, dict[str, Any], str | None]] = []
    selected_ids: set[str] = set()
    unchanged = 0
    now = datetime.now(timezone.utc).isoformat()
    for index, user in enumerate(users, 1):
        new_id = user_id(user["email"])
        records = db.query_items(
            "Users",
            "SELECT * FROM c WHERE LOWER(c.email) = @email OR c.id = @id",
            [{"name": "@email", "value": user["email"]},
             {"name": "@id", "value": new_id}],
        )
        matches = [
            record for record in records
            if isinstance(record.get("email"), str)
            and record["email"].lower() == user["email"]
        ]
        if len(matches) > 1 or len(records) != len(matches):
            raise SeedError(f"User {index}: ambiguous email or deterministic ID conflict.")
        if not matches:
            document = {
                **user, "id": new_id, "createdAt": now, "updatedAt": now,
            }
            action, etag = "created", None
        else:
            existing = matches[0]
            if not isinstance(existing.get("id"), str) or not existing["id"]:
                raise SeedError(f"User {index}: existing record has no valid ID.")
            if existing["id"] != new_id:
                id_matches = db.query_items(
                    "Users", "SELECT * FROM c WHERE c.id = @id",
                    [{"name": "@id", "value": existing["id"]}],
                )
                if len(id_matches) != 1:
                    raise SeedError(f"User {index}: existing ID is ambiguous.")
            if not allow_role_updates and any(
                existing.get(field) != user[field]
                for field in ("role", "expertType", "isActive")
            ):
                raise SeedError(f"User {index}: protected fields differ; use --allow-role-updates.")
            changes = {
                field: user[field]
                for field in ("displayName", "role", "expertType", "isActive")
                if existing.get(field) != user[field]
            }
            document = {**existing, **changes}
            etag = existing.get("_etag")
            if changes:
                if not isinstance(etag, str) or not etag:
                    raise SeedError(f"User {index}: update requires an existing ETag.")
                document["updatedAt"] = now
                action = "updated"
            else:
                action = "unchanged"
        if document["id"] in selected_ids:
            raise SeedError(f"User {index}: existing IDs conflict.")
        selected_ids.add(document["id"])
        if action == "unchanged":
            unchanged += 1
        else:
            plan.append((action, document, etag))
    counts = {"created": 0, "updated": 0, "unchanged": unchanged}
    for action, document, etag in plan:
        if action == "created":
            db.create_item("Users", document)
        else:
            assert etag is not None
            db.replace_item("Users", document["id"], document, etag=etag)
        counts[action] += 1
    return counts


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SeedError("Duplicate JSON fields are not allowed.")
        result[key] = value
    return result


def load_payload(*, file: str | None = None, encoded: str | None = None) -> Any:
    """Read strict UTF-8 JSON without including input contents in failures."""
    try:
        if file is not None:
            text = Path(file).read_text(encoding="utf-8-sig")
        elif encoded is not None:
            text = base64.b64decode(encoded, validate=True).decode("utf-8-sig")
        else:
            raise SeedError("Provide --file, --base64, or SEED_USERS_BASE64.")
    except (OSError, UnicodeError, binascii.Error, ValueError):
        raise SeedError("Unable to read seed input as UTF-8 JSON/base64.") from None
    try:
        return json.loads(text, object_pairs_hook=_unique_object)
    except (json.JSONDecodeError, RecursionError):
        raise SeedError("Invalid or empty JSON input.") from None


def verify_private_endpoint(endpoint: str | None, *, require_private: bool = True) -> None:
    """Require HTTPS and private DNS, or public unicast in explicit Demo mode.

    This is a runtime DNS preflight, not a guarantee against subsequent DNS
    changes or SDK-discovered endpoints. Network policy must enforce isolation.
    """
    try:
        parsed = urlsplit(endpoint or "")
        hostname = parsed.hostname
        port = parsed.port or 443
        if (
            parsed.scheme != "https" or not hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
        ):
            raise ValueError
    except ValueError:
        raise SeedError("COSMOS_ENDPOINT must be a valid HTTPS account endpoint.") from None
    try:
        answers = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError:
        raise SeedError("Cosmos hostname could not be resolved; check the selected mode's DNS configuration.") from None
    private_networks = tuple(ipaddress.ip_network(network) for network in (
        "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
    ))
    if not answers:
        raise SeedError("Cosmos hostname returned no addresses.")
    for answer in answers:
        try:
            address = ipaddress.ip_address(answer[4][0])
        except ValueError:
            raise SeedError("Cosmos DNS returned an invalid address.") from None
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        private = any(address in network for network in private_networks)
        if require_private and not private:
            raise SeedError("Cosmos hostname must resolve exclusively to private IP addresses.")
        if not require_private and (not address.is_global or address.is_multicast):
            raise SeedError("Demo Cosmos hostname must resolve exclusively to public unicast IP addresses.")


class _RuntimeStore:
    """Use the existing client, enforcing SDK ETag conditions explicitly."""

    def __init__(self) -> None:
        from .cosmos_client import CosmosDBClient

        self.db = CosmosDBClient()

    def query_items(self, container_name: str, query: str, parameters: list) -> list:
        return self.db.query_items(container_name, query, parameters)

    def create_item(self, container_name: str, item: dict) -> Any:
        return self.db.create_item(container_name, item)

    def replace_item(self, container_name: str, item_id: str, item: dict, etag: str) -> Any:
        from azure.core import MatchConditions

        # The generic wrapper's if_match keyword does not enforce the SDK condition.
        return self.db._container(container_name).replace_item(
            item=item_id, body=item, etag=etag,
            match_condition=MatchConditions.IfNotModified,
        )


def _run_runtime(payload: Any, *, allow_role_updates: bool) -> dict[str, int]:
    mode = os.environ.get("DEPLOYMENT_MODE", "Standard")
    if mode not in ("Standard", "Demo"):
        raise SeedError("DEPLOYMENT_MODE must be Standard or Demo.")
    verify_private_endpoint(os.environ.get("COSMOS_ENDPOINT"), require_private=mode != "Demo")

    from azure.core.exceptions import AzureError

    try:
        return seed_users(_RuntimeStore(), payload, allow_role_updates=allow_role_updates)
    except AzureError:
        raise SeedError("Database operation failed; seed may be partially applied. Rerun after resolving the failure.") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--file", metavar="PATH", help="UTF-8 user JSON file")
    source.add_argument("--base64", metavar="JSON_BASE64", help="Base64-encoded user JSON")
    parser.add_argument("--allow-role-updates", action="store_true",
                        help="Allow existing role, expertType, and isActive changes")
    args = parser.parse_args(argv)
    try:
        encoded = args.base64
        if args.file is None and encoded is None:
            encoded = os.environ.get("SEED_USERS_BASE64")
        payload = load_payload(file=args.file, encoded=encoded)
        validate_users(payload)
        counts = _run_runtime(payload, allow_role_updates=args.allow_role_updates)
    except SeedError as error:
        print(f"Seed failed: {error}", file=sys.stderr)
        return 1
    print("Seed complete: " + ", ".join(f"{key}={value}" for key, value in counts.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
