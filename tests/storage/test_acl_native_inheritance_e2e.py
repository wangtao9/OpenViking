"""Opt-in acceptance against a pre-created private VikingDB index.

OPENVIKING_NATIVE_ACL_E2E is a JSON object containing host, project_name,
collection_name, index_name, account_id, dimension, and optional headers.
The account and collection must be dedicated to this test. Provisioning must
have published a ready SHINH002 model and a canonical resources-root record.
"""

import asyncio
import json
import os
import time

import pytest

from openviking.server.identity import RequestContext, Role
from openviking.storage.acl import AclAction, AclManager, acl_filter
from openviking.storage.expr import And, Eq, PathScope
from openviking.storage.vector_ids import vector_record_id
from openviking_cli.session.user_id import UserIdentifier


@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("OPENVIKING_NATIVE_ACL_E2E"),
    reason="dedicated pre-created native ACL index is not configured",
)
async def test_native_acl_eight_node_acceptance():
    from openviking.storage.vectordb_adapters.vikingdb_private_adapter import (
        VikingDBPrivateCollectionAdapter,
    )
    from openviking.storage.viking_vector_index_backend import (
        VikingVectorIndexBackend,
        _SingleAccountBackend,
    )
    from openviking_cli.utils.config.vectordb_config import VectorDBBackendConfig

    config = json.loads(os.environ["OPENVIKING_NATIVE_ACL_E2E"])
    account = config["account_id"]
    assert account and account != "default", "a dedicated test account is required"
    adapter = VikingDBPrivateCollectionAdapter(
        host=config["host"],
        headers=config.get("headers"),
        project_name=config["project_name"],
        collection_name=config["collection_name"],
        index_name=config["index_name"],
    )
    assert await asyncio.to_thread(adapter.native_acl_supported), "native ACL model is not ready"
    paths = {
        "A": "A",
        "B": "A/B",
        "C": "A/B/C",
        "D": "A/B/C/D",
        "E": "A/B/C/D/E",
        "F": "A/B/C/D/E/F",
        "G": "A/B/C/D/E/F/G",
        "X": "A/X",
    }
    grants = {
        "A": ["7:user:alice"],
        "C": ["3:user:bob"],
        "E": ["1:user:carol"],
        "F": ["3:user:dave"],
        "G": [],
        "X": ["7:user:eve"],
    }
    rows = {}
    for name, path in paths.items():
        uri = f"viking://resources/{path}"
        row = {
            "id": vector_record_id(account, uri),
            "uri": uri,
            "level": 2,
            "name": name,
            "context_type": "resource",
            "account_id": account,
            "owner_user_id": "alice",
            "updated_at": "2026-12-17T00:00:00Z",
            "vector": [1.0] + [0.0] * (config["dimension"] - 1),
            "acl_mode": "restricted" if name in {"A", "D", "F", "X"} else "inherit",
        }
        if name in grants:
            row["acl_grants"] = grants[name]
        rows[name] = row
    created = {row["id"] for row in rows.values()}

    def context(user):
        return RequestContext(user=UserIdentifier(account, user), role=Role.USER)

    scope = And([Eq("account_id", account), PathScope("uri", "viking://resources/A")])

    async def visible(user):
        condition = And([scope, acl_filter(context(user), AclAction.READ, native_inheritance=True)])
        found = await asyncio.to_thread(
            adapter.query, filter=condition, limit=32, output_fields=["name", "uri", "acl_grants"]
        )
        count = await asyncio.to_thread(adapter.count, condition)
        assert count == len(found)
        return {record["name"] for record in found}

    async def expect_visible(expected):
        deadline = time.monotonic() + 30
        while True:
            actual = {user: await visible(user) for user in expected}
            if actual == expected:
                return
            if time.monotonic() >= deadline:
                assert actual == expected
            await asyncio.sleep(0.2)

    baseline = {
        "alice": {"A", "B", "C"},
        "bob": {"C"},
        "carol": {"E"},
        "dave": {"F", "G"},
        "eve": {"X"},
    }
    try:
        await asyncio.to_thread(adapter.upsert, list(rows.values()))
        await expect_visible(baseline)
        raw = await asyncio.to_thread(adapter.get, [rows["C"]["id"]])
        assert raw[0]["acl_grants"] == ["3:user:bob"]

        backend_config = VectorDBBackendConfig(
            backend="vikingdb",
            name=config["collection_name"],
            index_name=config["index_name"],
            dimension=config["dimension"],
            vikingdb={"host": config["host"], "headers": config.get("headers", {})},
        )
        backend = _SingleAccountBackend(backend_config, account, shared_adapter=adapter)
        store = object.__new__(VikingVectorIndexBackend)
        store._native_acl_accounts = set()

        async def bound_backend(ctx):
            assert ctx.account_id == account
            return backend

        store._get_backend_for_context = bound_backend
        manager = AclManager(store)
        report = manager.to_report(
            rows["D"]["uri"], await manager.resolve(rows["D"]["uri"], context("alice"))
        )
        assert report["direct_entries"] == report["effective_entries"] == []
        assert {entry["principal"] for entry in report["inherited_entries"]} == {
            "user:alice",
            "user:bob",
        }

        await asyncio.to_thread(
            adapter.update_data,
            [{"id": rows["D"]["id"], "account_id": account, "acl_mode": "inherit"}],
        )
        await expect_visible(
            {**baseline, "alice": {"A", "B", "C", "D", "E"}, "bob": {"C", "D", "E"}}
        )
        await asyncio.to_thread(adapter.upsert, list(rows.values()))
        await expect_visible(baseline)
        await asyncio.to_thread(
            adapter.update_data,
            [{"id": rows["F"]["id"], "account_id": account, "acl_mode": "inherit"}],
        )
        await expect_visible({**baseline, "carol": {"E", "F", "G"}})
        reset_only = {key: value for key, value in rows["F"].items() if key != "acl_grants"}
        await asyncio.to_thread(adapter.upsert, reset_only)
        await expect_visible({**baseline, "dave": set()})
        await asyncio.to_thread(adapter.upsert, list(rows.values()))
        await expect_visible(baseline)
        moved = []
        old_ids = []
        for name in ("B", "C", "D", "E", "F", "G"):
            row = dict(rows[name])
            row["uri"] = row["uri"].replace("/A/B", "/A/X/B", 1)
            old_ids.append(row["id"])
            row["id"] = vector_record_id(account, row["uri"])
            created.add(row["id"])
            moved.append(row)
        await asyncio.to_thread(adapter.upsert, moved)
        await asyncio.to_thread(adapter.delete, old_ids)
        await expect_visible({**baseline, "alice": {"A"}, "eve": {"X", "B", "C"}})
    finally:
        await asyncio.to_thread(adapter.delete, sorted(created))
