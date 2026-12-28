"""Native ACL adapter tests; these do not replace VikingDB service acceptance."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openviking.server.identity import RequestContext, Role
from openviking.storage.acl import (
    ACL_CONTEXT_FIELDS,
    AclAction,
    AclManager,
    AclMode,
    acl_allows,
    acl_filter,
)
from openviking.storage.acl_native_model import supports_native_acl_model
from openviking.storage.expr import RawDSL
from openviking_cli.session.user_id import UserIdentifier


def context(user="alice"):
    return RequestContext(user=UserIdentifier("default", user), role=Role.USER)


def uri(path):
    return "viking://resources/" + path


RAW = {
    "A": {"acl_mode": "restricted", "acl_grants": ["7:user:alice"]},
    "A/B": {"acl_mode": "inherit"},
    "A/B/C": {"acl_mode": "inherit", "acl_grants": ["3:user:bob"]},
    "A/B/C/D": {"acl_mode": "restricted"},
    "A/B/C/D/E": {"acl_mode": "inherit", "acl_grants": ["1:user:carol"]},
    "A/B/C/D/E/F": {"acl_mode": "restricted", "acl_grants": ["3:user:dave"]},
    "A/B/C/D/E/F/G": {"acl_mode": "inherit", "acl_grants": []},
    "A/X": {"acl_mode": "restricted", "acl_grants": ["7:user:eve"]},
}
EFFECTIVE = {
    "A": ["7:user:alice"],
    "A/B": ["7:user:alice"],
    "A/B/C": ["7:user:alice", "3:user:bob"],
    "A/B/C/D": [],
    "A/B/C/D/E": ["1:user:carol"],
    "A/B/C/D/E/F": ["3:user:dave"],
    "A/B/C/D/E/F/G": ["3:user:dave"],
    "A/X": ["7:user:eve"],
}


def native_store():
    async def records(uris, *, ctx, effective):
        assert ctx.account_id == "default"
        rows = []
        if "viking://resources" in uris:
            rows.append(
                {
                    "uri": "viking://resources",
                    "id": "resources",
                    "account_id": "default",
                    "acl_mode": "inherit",
                    "acl_grants": ["7:user:*"],
                }
            )
        for path, fields in RAW.items():
            if uri(path) in uris:
                record = {"uri": uri(path), "id": path, "account_id": "default", **fields}
                if effective:
                    record["acl_grants"] = EFFECTIVE[path]
                rows.append(record)
        return rows

    return SimpleNamespace(
        native_acl_supported=AsyncMock(return_value=True),
        native_acl_records=records,
        _upsert_many_raw=AsyncMock(side_effect=lambda rows, **_: [r["id"] for r in rows]),
    )


def test_native_filter_requires_effective_grants_even_for_missing_raw_fields():
    assert "acl_grants" in ACL_CONTEXT_FIELDS
    filtered = acl_filter(context(), AclAction.READ, native_inheritance=True)
    assert isinstance(filtered, RawDSL)
    assert filtered.payload["field"] == "acl_grants"
    assert filtered.payload["op"] == "must"
    denied = acl_filter(context(), AclAction.READ, denied=True, native_inheritance=True)
    assert denied.payload["op"] == "must_not"


def test_native_capability_requires_ready_matching_model_and_canonical_records():
    collection = {
        "Fields": [
            {"FieldName": "uri", "FieldType": "path"},
            {"FieldName": "acl_grants", "FieldType": "list<string>"},
            {"FieldName": "acl_mode", "FieldType": "string", "DefaultValue": "none"},
        ]
    }
    model = {
        "model_format": "SHINH002",
        "model_build_ts": 123,
        "ready": True,
        "canonical_acl_records": True,
        "inheritance_path_field": "uri",
        "inheritance_fields": [
            {
                "field_name": "acl_grants",
                "inheritance_mode": "union",
                "cut_when": {"field_name": "acl_mode", "equals": "restricted"},
            }
        ],
    }
    assert not supports_native_acl_model(collection, {})
    assert supports_native_acl_model(collection, {"FieldInheritanceModel": model})
    for key, value in (
        ("ready", False),
        ("canonical_acl_records", False),
        ("model_format", "SHINH001"),
        ("model_build_ts", True),
        ("inheritance_fields", []),
    ):
        assert not supports_native_acl_model(
            collection, {"FieldInheritanceModel": {**model, key: value}}
        )
    for field in (
        {"field_name": "acl_grants", "inheritance_mode": "union"},
        {
            "field_name": "acl_grants",
            "inheritance_mode": "union",
            "reset_when": {"field_name": "acl_mode", "equals": "restricted"},
        },
        {"field_name": "acl_grants", "inheritance_mode": "union", "cut_when": None},
        {"field_name": "acl_grants", "inheritance_mode": "union", "cut_when": {}},
        *(
            {
                "field_name": "acl_grants",
                "inheritance_mode": "union",
                "cut_when": {"field_name": "acl_mode", "equals": value},
            }
            for value in (0, 1, False, True, "inherit")
        ),
        {
            "field_name": "acl_grants",
            "inheritance_mode": "union_with_reset",
            "cut_when": {"field_name": "acl_mode", "equals": "restricted"},
        },
    ):
        assert not supports_native_acl_model(
            collection, {"FieldInheritanceModel": {**model, "inheritance_fields": [field]}}
        )


@pytest.mark.asyncio
async def test_native_reports_keep_raw_direct_parent_effective_and_selected_effective_separate():
    manager = AclManager(native_store())
    paths = [uri(path) for path in RAW]
    results = await manager.resolve_many(paths, context())
    assert results[uri("A/B")].direct.empty
    assert results[uri("A/B/C/D")].permissions.empty
    assert {e.principal for e in results[uri("A/B/C/D")].inherited.entries} == {
        "user:alice",
        "user:bob",
    }
    assert results[uri("A/B/C/D/E/F/G")].direct.empty
    expected = {
        "alice": {"A", "A/B", "A/B/C"},
        "bob": {"A/B/C"},
        "carol": {"A/B/C/D/E"},
        "dave": {"A/B/C/D/E/F", "A/B/C/D/E/F/G"},
        "eve": {"A/X"},
    }
    for user, visible in expected.items():
        assert {
            path for path in RAW if acl_allows(results[uri(path)], context(user), AclAction.READ)
        } == visible


@pytest.mark.asyncio
async def test_native_ingestion_preserves_missing_and_explicit_empty_raw_grants():
    manager = AclManager(native_store())
    paths = ["A/B", "A/B/C/D/E/F/G"]
    rows = [{"id": path, "uri": uri(path), "acl_grants": ["7:user:attacker"]} for path in paths]
    stored = await manager.materialize_context_records(rows, context())
    assert "acl_grants" not in stored[0]
    assert stored[1]["acl_grants"] == []
    assert all("acl_inherited_grants" not in row for row in stored)


@pytest.mark.asyncio
async def test_native_acl_update_writes_only_canonical_target_and_retains_mode():
    store = native_store()
    manager = AclManager(store)
    await manager.set_acl(uri("A/B/C/D"), [], context(), acl_mode=AclMode.INHERIT)
    written = store._upsert_many_raw.call_args.args[0]
    assert len(written) == 1
    assert written[0]["uri"] == uri("A/B/C/D")
    assert written[0]["acl_grants"] == []
    assert written[0]["acl_mode"] == "inherit"
    assert "acl_inherited_grants" not in written[0]


@pytest.mark.asyncio
async def test_native_requires_canonical_records_and_rejects_duplicate_declarations():
    store = native_store()
    manager = AclManager(store)
    with pytest.raises(Exception, match="canonical"):
        await manager.set_acl(uri("missing"), [], context())
    original = store.native_acl_records

    async def duplicate(uris, **kwargs):
        rows = await original(uris, **kwargs)
        return rows + rows[:1]

    store.native_acl_records = duplicate
    with pytest.raises(RuntimeError, match="duplicate"):
        await manager.resolve(uri("A"), context())


@pytest.mark.asyncio
async def test_semantic_levels_share_one_canonical_acl_declaration():
    store = native_store()
    original = store.native_acl_records

    async def levels(uris, **kwargs):
        rows = await original(uris, **kwargs)
        if uri("A") in uris:
            rows.append(
                {
                    "uri": uri("A"),
                    "id": "A-overview",
                    "level": 1,
                    "account_id": "default",
                    "acl_mode": "inherit",
                    **({"acl_grants": EFFECTIVE["A"]} if kwargs["effective"] else {}),
                }
            )
        return rows

    store.native_acl_records = levels
    manager = AclManager(store)
    assert acl_allows(await manager.resolve(uri("A"), context()), context(), AclAction.MANAGE)
    written = await manager.materialize_context_records(
        [{"uri": uri("A"), "id": "A"}, {"uri": uri("A"), "id": "A-overview", "level": 1}], context()
    )
    assert written[0]["acl_grants"] == ["7:user:alice"]
    assert "acl_grants" not in written[1]
    assert written[1]["acl_mode"] == "inherit"


@pytest.mark.asyncio
async def test_native_does_not_fall_back_to_parent_for_an_unindexed_raw_reset():
    store = native_store()
    original = store.native_acl_records

    async def pending(uris, **kwargs):
        rows = await original(uris, **kwargs)
        return [row for row in rows if not (kwargs["effective"] and row["uri"] == uri("A/B/C/D"))]

    store.native_acl_records = pending
    with pytest.raises(RuntimeError, match="not indexed"):
        await AclManager(store).resolve(uri("A/B/C/D"), context())


def test_transfer_assigns_destination_declarations_to_one_semantic_level():
    rows = [
        {"uri": uri("target"), "id": "target-L0", "level": 0},
        {"uri": uri("target"), "id": "target-L1", "level": 1},
    ]
    fields = {uri("target"): {"acl_mode": "restricted", "acl_grants": []}}
    stored = AclManager.native_transfer_records(rows, fields)
    assert stored[0]["acl_mode"] == "restricted"
    assert stored[0]["acl_grants"] == []
    assert stored[1]["acl_mode"] == "inherit"
    assert "acl_grants" not in stored[1]


def test_transfer_without_destination_acl_inherits_and_private_scope_clears_acl():
    rows = [
        {"uri": uri("new"), "id": "new", "acl_mode": "restricted", "acl_grants": ["7:user:alice"]},
        {"uri": "viking://user/alice/resources/file", "id": "private", "acl_grants": []},
    ]
    stored = AclManager.native_transfer_records(rows, {})
    assert stored[0]["acl_mode"] == "inherit"
    assert "acl_grants" not in stored[0]
    assert not set(stored[1]) & ACL_CONTEXT_FIELDS


def test_legacy_conversion_uses_direct_grants_and_coalesces_semantic_copies():
    from openviking.storage import acl as module

    convert = getattr(module, "convert_legacy_acl_records", None)
    assert callable(convert), "legacy ACL conversion is missing"
    rows = [
        {
            "uri": uri("A"),
            "id": "a0",
            "level": 0,
            "acl_mode": "restricted",
            "acl_direct_grants": ["3:user:bob"],
            "acl_inherited_grants": ["7:user:alice"],
        },
        {
            "uri": uri("A"),
            "id": "a1",
            "level": 1,
            "acl_mode": "restricted",
            "acl_direct_grants": ["3:user:bob"],
            "acl_inherited_grants": ["7:user:alice"],
        },
        {"uri": uri("empty"), "id": "e", "acl_mode": "restricted", "acl_direct_grants": []},
        {
            "uri": uri("missing"),
            "id": "m",
            "acl_mode": "inherit",
            "acl_inherited_grants": ["7:user:alice"],
        },
    ]
    stored = convert(rows)
    assert stored[0]["acl_grants"] == ["3:user:bob"]
    assert stored[0]["acl_mode"] == "restricted"
    assert stored[1]["acl_mode"] == "inherit"
    assert "acl_grants" not in stored[1]
    assert stored[2]["acl_grants"] == []
    assert "acl_grants" not in stored[3]
    assert all("acl_inherited_grants" not in row for row in stored)
    assert rows[1]["acl_mode"] == "restricted"


def test_legacy_conversion_rejects_conflicting_copies_and_preserves_empty_marker():
    from openviking.storage import acl as module

    convert = getattr(module, "convert_legacy_acl_records", None)
    assert callable(convert), "legacy ACL conversion is missing"
    row = {"uri": uri("A"), "id": "a0", "acl_mode": "inherit", "acl_direct_grants": ["none"]}
    assert convert([row])[0]["acl_grants"] == []
    with pytest.raises(RuntimeError, match="conflicting"):
        convert([row, {**row, "id": "a1", "acl_direct_grants": ["1:user:bob"]}])


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["copy", "move"])
async def test_native_transfer_writes_one_destination_declaration_and_keeps_rollback_source(
    operation,
):
    from openviking.storage.viking_vector_index_backend import (
        VikingVectorIndexBackend,
        _PreparedVectorTransfer,
    )

    backend = object.__new__(VikingVectorIndexBackend)
    backend.acl_manager = AclManager(native_store())
    backend._clear_transfer_targets = AsyncMock()
    backend._upsert_many_raw = AsyncMock(side_effect=lambda rows, **_: [r["id"] for r in rows])
    backend._strict_transfer_delete = AsyncMock(side_effect=lambda ctx, ids, **_: len(ids))
    source = uri("source")
    target = uri("target")
    rows = (
        {
            "uri": source,
            "id": "s0",
            "level": 0,
            "acl_mode": "restricted",
            "acl_grants": ["3:user:bob"],
        },
        {"uri": source, "id": "s1", "level": 1, "acl_mode": "inherit"},
    )
    prepared = _PreparedVectorTransfer(
        account_id="default",
        source_uri=source,
        target_uri=target,
        recursive=False,
        source_records=rows,
        batches=1,
        native_acl=True,
        target_acl_fields={target: {"acl_mode": "restricted", "acl_grants": []}},
    )
    run = (
        backend._copy_prepared_uri_mapping
        if operation == "copy"
        else backend._move_prepared_uri_mapping
    )
    result = await run(context(), prepared)
    written = backend._upsert_many_raw.call_args.args[0]
    assert written[0]["acl_mode"] == "restricted"
    assert written[0]["acl_grants"] == []
    assert written[1]["acl_mode"] == "inherit"
    assert "acl_grants" not in written[1]
    assert result.written == 2
    if operation == "move":
        assert result.source_acl[source]["acl_grants"] == ["3:user:bob"]


@pytest.mark.asyncio
async def test_raw_native_lookup_finds_records_before_the_search_index_is_ready():
    from openviking.storage.vector_ids import vector_record_id
    from openviking.storage.viking_vector_index_backend import VikingVectorIndexBackend

    target = uri("pending")
    record = {
        "id": vector_record_id("default", target, 0),
        "uri": target,
        "account_id": "default",
        "level": 0,
        "acl_mode": "restricted",
    }
    storage = SimpleNamespace(
        scroll=AsyncMock(return_value=([], None)),
        get_strict=AsyncMock(side_effect=lambda ids: [record] if record["id"] in ids else []),
    )
    backend = object.__new__(VikingVectorIndexBackend)
    backend.native_acl_supported = AsyncMock(return_value=True)
    backend._get_backend_for_context = AsyncMock(return_value=storage)
    assert await backend.native_acl_records([target], ctx=context(), effective=False) == [record]


@pytest.mark.asyncio
async def test_missing_descendant_cannot_bypass_an_unindexed_raw_ancestor_reset():
    store = native_store()
    original = store.native_acl_records

    async def pending(uris, **kwargs):
        rows = await original(uris, **kwargs)
        return [row for row in rows if not (kwargs["effective"] and row["uri"] == uri("A/B/C/D"))]

    store.native_acl_records = pending
    with pytest.raises(RuntimeError, match="not indexed"):
        await AclManager(store).resolve(uri("A/B/C/D/new"), context())


@pytest.mark.parametrize(
    ("schema_condition", "model_condition"),
    [("CutWhen", None), ("ResetWhen", None), (None, "cut_when"), (None, "reset_when")],
)
def test_configured_but_unready_native_model_cannot_fall_back_after_restart(
    schema_condition, model_condition
):
    from openviking.storage.vectordb_adapters.vikingdb_private_adapter import (
        VikingDBPrivateCollectionAdapter,
    )

    adapter = object.__new__(VikingDBPrivateCollectionAdapter)
    adapter._index_name = "default"
    adapter._native_acl_was_enabled = False
    condition = {"field_name": "acl_mode", "equals": "restricted"}
    schema_field = {"FieldName": "acl_grants"}
    if schema_condition:
        schema_field[schema_condition] = condition
    model_fields = []
    if model_condition:
        model_fields.append(
            {"field_name": "acl_grants", "inheritance_mode": "union", model_condition: condition}
        )
    adapter._collection_meta = {"Fields": [schema_field]}
    adapter._collection = SimpleNamespace(
        get_index=lambda _: {
            "FieldInheritanceModel": {
                "inheritance_fields": model_fields,
                "ready": False,
            }
        }
    )
    adapter.get_collection = lambda: adapter._collection
    with pytest.raises(RuntimeError, match="no longer ready"):
        adapter.native_acl_supported()
