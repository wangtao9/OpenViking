"""Context-backed ACL storage and permission resolution."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING, Any, AsyncIterator, Iterable, Literal, Mapping, Protocol, Sequence

from pydantic import BaseModel, ConfigDict, model_validator

from openviking.core.identifiers import validate_identifier_part, validate_user_id
from openviking.core.namespace import uri_parts
from openviking.server.identity import RequestContext, Role
from openviking.storage.expr import And, Eq, FilterExpr, In, Or, PathScope, RawDSL
from openviking_cli.exceptions import InvalidArgumentError

if TYPE_CHECKING:
    from openviking.storage.viking_vector_index_backend import VikingVectorIndexBackend


class AccountConfigReader(Protocol):
    async def get_account(self, account_id: str, field: str) -> Any: ...


class AclPrincipalDirectory(Protocol):
    async def get_user_membership(self, account_id: str, user_id: str) -> Any: ...

    async def get_groups(self, account_id: str) -> list[Any]: ...


class AclLevel(str, Enum):
    READ = "read"
    WRITE = "write"
    MANAGE = "manage"

    def allows(self, action: AclAction) -> bool:
        required = _LEVEL_MASK[AclLevel(action.value)]
        return _LEVEL_MASK[self] & required == required


class AclAction(str, Enum):
    READ = "read"
    WRITE = "write"
    MANAGE = "manage"


class AclMode(str, Enum):
    NONE = "none"
    INHERIT = "inherit"
    RESTRICTED = "restricted"


_LEVEL_MASK = {
    AclLevel.READ: 1,
    AclLevel.WRITE: 3,
    AclLevel.MANAGE: 7,
}
_MASK_LEVEL = {mask: level for level, mask in _LEVEL_MASK.items()}
# A non-grant token keeps empty permissions explicit in scalar list storage.
EMPTY_ACL_GRANT = "none"
ACL_GRANT_FIELDS = ("acl_direct_grants", "acl_inherited_grants")
ACL_MODE_FIELD = "acl_mode"
ACL_NATIVE_GRANTS_FIELD = "acl_grants"
DIRECTORY_ACL_LOCK_TIMEOUT_SECS = 10.0
ACL_CONTEXT_FIELDS = frozenset((ACL_MODE_FIELD, ACL_NATIVE_GRANTS_FIELD, *ACL_GRANT_FIELDS))
_ACL_OUTPUT_FIELDS = ["uri", ACL_MODE_FIELD, *ACL_GRANT_FIELDS]


@dataclass(frozen=True)
class AclEntry:
    principal: str
    level: AclLevel

    def to_dict(self) -> dict[str, str]:
        return {"principal": self.principal, "level": self.level.value}


class AclSpec(BaseModel):
    """Explicit changes to a node's own permissions, never inherited grants."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    entries: tuple[AclEntry, ...] | None = None
    acl_mode: Literal[AclMode.INHERIT, AclMode.RESTRICTED] | None = None

    @model_validator(mode="after")
    def normalize(self) -> "AclSpec":
        if self.entries is None and self.acl_mode is None:
            raise ValueError("entries or acl_mode must be provided")
        if self.entries is not None:
            object.__setattr__(self, "entries", tuple(_normalize_entries(self.entries)))
        return self


class AclUpdate(BaseModel):
    """An authorized ACL change bound to its final target URI."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    uri: str
    acl: AclSpec


@dataclass(frozen=True)
class DirectAcl:
    entries: tuple[AclEntry, ...] = ()

    @classmethod
    def from_entries(cls, entries: Iterable[AclEntry | Mapping[str, Any]]) -> "DirectAcl":
        return cls(tuple(_normalize_entries(entries)))

    @property
    def empty(self) -> bool:
        return not self.entries

    def union(self, other: "DirectAcl") -> "DirectAcl":
        return DirectAcl.from_entries((*self.entries, *other.entries))

    def principals_for(self, action: AclAction) -> frozenset[str]:
        return frozenset(entry.principal for entry in self.entries if entry.level.allows(action))

    def context_fields(self, prefix: str) -> dict[str, Any]:
        grants = [_encode_grant(entry) for entry in self.entries]
        return {f"{prefix}_grants": grants or [EMPTY_ACL_GRANT]}

    @classmethod
    def from_context_fields(cls, record: Mapping[str, Any], prefix: str) -> "DirectAcl":
        raw_grants = record.get(f"{prefix}_grants") or []
        if not isinstance(raw_grants, (list, tuple)):
            raise RuntimeError(f"Invalid ACL grants for {prefix}: expected a list")
        if len(raw_grants) == 1 and raw_grants[0] == EMPTY_ACL_GRANT:
            return cls()
        # 离线索引可能将空列表还原为空字符串元素；仅忽略精确空串。
        raw_grants = [grant for grant in raw_grants if grant != ""]
        return cls.from_entries(_decode_grant(grant) for grant in raw_grants)


@dataclass(frozen=True)
class EffectiveAcl:
    mode: AclMode
    direct: DirectAcl
    inherited: DirectAcl
    # Native serving values are authoritative even while raw rows converge.
    effective_override: DirectAcl | None = None
    raw_grants_present: bool | None = None

    @classmethod
    def from_permissions(
        cls,
        direct: DirectAcl,
        inherited: DirectAcl,
        *,
        mode: AclMode = AclMode.NONE,
        parent_mode: AclMode = AclMode.NONE,
    ) -> "EffectiveAcl":
        if mode != AclMode.RESTRICTED:
            # A restricted ancestor can protect descendants even with no grants.
            mode = (
                AclMode.INHERIT
                if parent_mode != AclMode.NONE or not direct.empty or not inherited.empty
                else AclMode.NONE
            )
        return cls(mode, direct, inherited)

    @property
    def enabled(self) -> bool:
        return self.mode != AclMode.NONE

    @property
    def permissions(self) -> DirectAcl:
        if self.effective_override is not None:
            return self.effective_override
        if self.mode == AclMode.RESTRICTED:
            return self.direct
        return self.inherited.union(self.direct)

    def context_fields(self) -> dict[str, Any]:
        if self.effective_override is not None:
            fields: dict[str, Any] = {ACL_MODE_FIELD: self.mode.value}
            if self.raw_grants_present:
                fields[ACL_NATIVE_GRANTS_FIELD] = [
                    _encode_grant(entry) for entry in self.direct.entries
                ]
            return fields
        return {
            ACL_MODE_FIELD: self.mode.value,
            **self.direct.context_fields("acl_direct"),
            **self.inherited.context_fields("acl_inherited"),
        }


_RESOURCES_ROOT_ACL = EffectiveAcl(
    AclMode.INHERIT,
    DirectAcl((AclEntry("user:*", AclLevel.MANAGE),)),
    DirectAcl(),
)


def normalize_acl_principal(principal: Any) -> str:
    if not isinstance(principal, str):
        raise InvalidArgumentError("principal must be a string")
    normalized = principal.strip()
    kind, separator, identifier = normalized.partition(":")
    if not separator or kind not in {"user", "group"}:
        raise InvalidArgumentError("principal must use user:<id> or group:<id>")
    if kind == "user":
        if identifier != "*":
            error = validate_user_id(identifier)
            if error:
                raise InvalidArgumentError(error)
    else:
        if identifier == "*":
            raise InvalidArgumentError("group:* is not supported")
        error = validate_identifier_part(identifier, "group_id")
        if error:
            raise InvalidArgumentError(error)
    return normalized


def acl_principals(ctx: RequestContext) -> frozenset[str]:
    return frozenset(
        [
            f"user:{ctx.user.user_id}",
            "user:*",
            *(f"group:{value}" for value in ctx.group_ids),
        ]
    )


def normalize_acl_level(value: Any) -> AclLevel:
    if isinstance(value, AclLevel):
        return value
    try:
        return AclLevel(str(value).strip())
    except ValueError as exc:
        raise InvalidArgumentError("ACL level must be read, write, or manage") from exc


def _encode_grant(entry: AclEntry) -> str:
    return f"{_LEVEL_MASK[entry.level]}:{entry.principal}"


def _decode_grant(raw: Any) -> AclEntry:
    if not isinstance(raw, str):
        raise RuntimeError("Invalid ACL grant token: expected a string")
    raw_mask, separator, raw_principal = raw.partition(":")
    try:
        level = _MASK_LEVEL[int(raw_mask)] if separator else None
        principal = normalize_acl_principal(raw_principal)
    except (InvalidArgumentError, KeyError, ValueError) as exc:
        raise RuntimeError(f"Invalid ACL grant token: {raw!r}") from exc
    if level is None or raw != _encode_grant(AclEntry(principal, level)):
        raise RuntimeError(f"Invalid ACL grant token: {raw!r}")
    return AclEntry(principal, level)


def acl_grant_tokens(principals: Iterable[str], action: AclAction) -> list[str]:
    """Return exact scalar-index tokens that satisfy *action* for the principals."""
    required_mask = _LEVEL_MASK[AclLevel(action.value)]
    return [
        _encode_grant(AclEntry(principal, level))
        for principal in sorted(set(principals))
        for level, mask in _LEVEL_MASK.items()
        if mask & required_mask == required_mask
    ]


def acl_filter(
    ctx: RequestContext,
    action: AclAction,
    *,
    denied: bool = False,
    native_inheritance: bool = False,
) -> FilterExpr:
    """Filter shared-resource ACL records; callers handle role and namespace bypasses."""
    grants = acl_grant_tokens(acl_principals(ctx), action)
    if native_inheritance:
        return RawDSL(
            {
                "op": "must_not" if denied else "must",
                "field": ACL_NATIVE_GRANTS_FIELD,
                "conds": grants,
            }
        )
    controlled_modes = [AclMode.INHERIT.value, AclMode.RESTRICTED.value]
    grant_op = "must_not" if denied else "must"
    direct = RawDSL({"op": grant_op, "field": "acl_direct_grants", "conds": grants})
    inherited = RawDSL({"op": grant_op, "field": "acl_inherited_grants", "conds": grants})
    if denied:
        return And(
            [
                In(ACL_MODE_FIELD, controlled_modes),
                direct,
                Or([Eq(ACL_MODE_FIELD, AclMode.RESTRICTED.value), inherited]),
            ]
        )
    # Uncontrolled records retain the shared root's default user:* manage grant.
    return Or(
        [
            RawDSL({"op": "must_not", "field": ACL_MODE_FIELD, "conds": controlled_modes}),
            direct,
            And([Eq(ACL_MODE_FIELD, AclMode.INHERIT.value), inherited]),
        ]
    )


def _normalize_entries(entries: Iterable[AclEntry | Mapping[str, Any]]) -> list[AclEntry]:
    highest: dict[str, AclLevel] = {}
    for raw in entries:
        if isinstance(raw, AclEntry):
            principal, raw_level = raw.principal, raw.level
        else:
            principal = raw.get("principal")
            raw_level = raw.get("level", "")
        principal = normalize_acl_principal(principal)
        level = normalize_acl_level(raw_level)
        current = highest.get(principal)
        if current is None or _LEVEL_MASK[level] > _LEVEL_MASK[current]:
            highest[principal] = level
    return [AclEntry(principal, highest[principal]) for principal in sorted(highest)]


def is_acl_uri(uri: str) -> bool:
    return uri_parts(uri)[:1] == ["resources"]


def acl_ancestors(uri: str) -> list[str]:
    """Return ACL-bearing ancestors from the resource root through *uri*."""
    parts = uri_parts(uri)
    if parts[:1] != ["resources"]:
        raise InvalidArgumentError("ACL is only supported for viking://resources")
    return [f"viking://{'/'.join(parts[:depth])}" for depth in range(1, len(parts) + 1)]


def has_implicit_manage(ctx: RequestContext, uri: str) -> bool:
    return is_acl_uri(uri) and ctx.role in {Role.ADMIN, Role.ROOT}


def acl_permission(acl: EffectiveAcl, ctx: RequestContext) -> AclLevel | None:
    """Resolve the caller's highest grant across its user and group principals."""
    principals = acl_principals(ctx)
    return max(
        (entry.level for entry in acl.permissions.entries if entry.principal in principals),
        key=_LEVEL_MASK.__getitem__,
        default=None,
    )


def acl_allows(acl: EffectiveAcl, ctx: RequestContext, action: AclAction) -> bool:
    permission = acl_permission(acl, ctx)
    return permission is not None and permission.allows(action)


def convert_legacy_acl_records(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Convert an offline raw snapshot for a new model, preserving the input.

    Legacy direct copies at L0/L1/L2 must agree. An ambiguous old empty value
    remains an explicit empty value; inherited grants never become declarations.
    """
    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for row in records:
        grouped.setdefault((str(row.get("account_id", "")), str(row["uri"])), []).append(row)
    sources: dict[tuple[str, str], tuple[Any, dict[str, Any]]] = {}
    for key, rows in grouped.items():
        signatures = []
        for row in rows:
            field = (
                ACL_NATIVE_GRANTS_FIELD if ACL_NATIVE_GRANTS_FIELD in row else "acl_direct_grants"
            )
            present = row.get(field) is not None
            grants = DirectAcl.from_context_fields(row, field.removesuffix("_grants"))
            mode = AclMode(row.get(ACL_MODE_FIELD) or AclMode.INHERIT.value)
            signatures.append(
                (mode.value, present, tuple(_encode_grant(e) for e in grants.entries))
            )
        if len(set(signatures)) != 1:
            raise RuntimeError(f"conflicting legacy ACL copies: {key[1]}")
        canonical = min(rows, key=lambda row: (row.get("level", 2), str(row["id"])))
        mode, present, grants = signatures[0]
        fields: dict[str, Any] = {ACL_MODE_FIELD: mode}
        if present:
            fields[ACL_NATIVE_GRANTS_FIELD] = list(grants)
        sources[key] = (canonical["id"], fields)
    result = []
    for record in records:
        row = {key: value for key, value in record.items() if key not in ACL_CONTEXT_FIELDS}
        uri = str(row["uri"])
        if is_acl_uri(uri):
            canonical_id, fields = sources[(str(row.get("account_id", "")), uri)]
            row.update(
                fields if row["id"] == canonical_id else {ACL_MODE_FIELD: AclMode.INHERIT.value}
            )
        result.append(row)
    return result


class AclManager:
    """Stores ACL state in the context collection."""

    def __init__(
        self,
        context_store: "VikingVectorIndexBackend",
        runtime_config: AccountConfigReader | None = None,
    ) -> None:
        self._context_store = context_store
        self._runtime_config = runtime_config
        self._principal_directory: AclPrincipalDirectory | None = None

    def set_principal_directory(self, directory: AclPrincipalDirectory) -> None:
        """Bind the registered identities used by API key authentication."""
        self._principal_directory = directory

    async def _uses_native_inheritance(self, ctx: RequestContext) -> bool:
        probe = getattr(self._context_store, "native_acl_supported", None)
        return callable(probe) and await probe(ctx) is True

    @staticmethod
    def native_transfer_records(
        records: Sequence[dict[str, Any]],
        destination_fields: Mapping[str, Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Keep destination ACL policy on one canonical record per logical URI."""
        clean = [
            {key: value for key, value in row.items() if key not in ACL_CONTEXT_FIELDS}
            for row in records
        ]
        canonical = AclManager._native_record_map(clean)
        for row in clean:
            uri = str(row["uri"])
            if not is_acl_uri(uri):
                continue
            row[ACL_MODE_FIELD] = AclMode.INHERIT.value
            if row["id"] == canonical[uri]["id"]:
                fields = destination_fields.get(uri, {})
                row[ACL_MODE_FIELD] = fields.get(ACL_MODE_FIELD) or AclMode.INHERIT.value
                if fields.get(ACL_NATIVE_GRANTS_FIELD) is not None:
                    row[ACL_NATIVE_GRANTS_FIELD] = list(fields[ACL_NATIVE_GRANTS_FIELD])
        return clean

    @staticmethod
    def _native_record_map(
        records: Sequence[Mapping[str, Any]],
        selected_ids: Mapping[str, Any] | None = None,
    ) -> dict[str, Mapping[str, Any]]:
        grouped: dict[str, list[Mapping[str, Any]]] = {}
        for record in records:
            uri = str(record["uri"])
            if selected_ids is not None and record.get("id") != selected_ids.get(uri):
                continue
            grouped.setdefault(uri, []).append(record)
        result: dict[str, Mapping[str, Any]] = {}
        for uri, candidates in grouped.items():
            declarations = [
                row
                for row in candidates
                if row.get(ACL_NATIVE_GRANTS_FIELD) is not None
                or row.get(ACL_MODE_FIELD) == AclMode.RESTRICTED.value
            ]
            if len(declarations) > 1 or (selected_ids is not None and len(candidates) > 1):
                raise RuntimeError(f"duplicate canonical ACL declaration: {uri}")
            # L0 is the directory's canonical record; L2 is a file's record.
            # Ordinary L1/L2 sidecars at the same logical URI do not declare ACL.
            result[uri] = (
                declarations[0]
                if declarations
                else min(candidates, key=lambda row: (row.get("level", 2), str(row.get("id", ""))))
            )
        return result

    @staticmethod
    def _native_grants(record: Mapping[str, Any]) -> DirectAcl:
        return DirectAcl.from_context_fields(
            {"acl_grants": record.get(ACL_NATIVE_GRANTS_FIELD, [])}, "acl"
        )

    async def _resolve_native_many(
        self,
        uris: Sequence[str],
        ctx: RequestContext,
        *,
        update: AclUpdate | None = None,
    ) -> dict[str, EffectiveAcl]:
        chains = {uri: acl_ancestors(uri) for uri in uris}
        lookup = {parent for chain in chains.values() for parent in chain}
        raw = self._native_record_map(
            await self._context_store.native_acl_records(lookup, ctx=ctx, effective=False)
        )
        selected = self._native_record_map(
            await self._context_store.native_acl_records(lookup, ctx=ctx, effective=True),
            {uri: record["id"] for uri, record in raw.items()},
        )
        if "viking://resources" not in selected:
            raise RuntimeError("Native ACL requires the canonical resources root")
        missing = set(raw) - set(selected)
        if missing:
            raise RuntimeError(f"Canonical ACL record is not indexed: {sorted(missing)[0]}")
        result: dict[str, EffectiveAcl] = {}
        for uri, chain in chains.items():
            direct = self._native_grants(raw.get(uri, {}))
            mode = AclMode(raw.get(uri, {}).get(ACL_MODE_FIELD) or AclMode.INHERIT.value)
            nearest = next(parent for parent in reversed(chain) if parent in selected)
            effective = self._native_grants(selected[nearest])
            parent = next((parent for parent in reversed(chain[:-1]) if parent in selected), None)
            inherited = self._native_grants(selected[parent]) if parent else DirectAcl()
            if update is not None and update.uri in chain:
                # Preview an authorized change from raw declarations only.
                effective = DirectAcl()
                for ancestor in chain:
                    stored = raw.get(ancestor, {})
                    local = self._native_grants(stored)
                    ancestor_mode = AclMode(stored.get(ACL_MODE_FIELD) or AclMode.INHERIT.value)
                    if ancestor == update.uri:
                        if update.acl.entries is not None:
                            local = DirectAcl.from_entries(update.acl.entries)
                        ancestor_mode = update.acl.acl_mode or ancestor_mode
                    if ancestor == uri:
                        inherited = effective
                        direct, mode = local, ancestor_mode
                    effective = (
                        local if ancestor_mode == AclMode.RESTRICTED else effective.union(local)
                    )
            present = raw.get(uri, {}).get(ACL_NATIVE_GRANTS_FIELD) is not None
            if update is not None and update.uri == uri and update.acl.entries is not None:
                present = True
            result[uri] = EffectiveAcl(mode, direct, inherited, effective, present)
        return result

    async def _native_source_records(
        self,
        records: Sequence[dict[str, Any]],
        ctx: RequestContext,
        *,
        update: AclUpdate | None = None,
    ) -> list[dict[str, Any]]:
        uris = {
            str(row["uri"]) for row in records if row.get("uri") and is_acl_uri(str(row["uri"]))
        }
        raw = self._native_record_map(
            await self._context_store.native_acl_records(uris, ctx=ctx, effective=False)
        )
        incoming = self._native_record_map(
            [
                {key: value for key, value in row.items() if key not in ACL_CONTEXT_FIELDS}
                for row in records
                if str(row.get("uri", "")) in uris
            ]
        )
        output = []
        for record in records:
            row = {key: value for key, value in record.items() if key not in ACL_CONTEXT_FIELDS}
            uri = str(row.get("uri", ""))
            if uri in uris:
                source = raw.get(uri, {})
                canonical = source or incoming[uri]
                is_canonical = row.get("id") == canonical.get("id")
                row[ACL_MODE_FIELD] = (
                    source.get(ACL_MODE_FIELD) or AclMode.INHERIT.value
                    if is_canonical
                    else AclMode.INHERIT.value
                )
                if is_canonical and source.get(ACL_NATIVE_GRANTS_FIELD) is not None:
                    row[ACL_NATIVE_GRANTS_FIELD] = list(source[ACL_NATIVE_GRANTS_FIELD])
                if is_canonical and update is not None and update.uri == uri:
                    if update.acl.entries is not None:
                        row[ACL_NATIVE_GRANTS_FIELD] = [
                            _encode_grant(entry) for entry in update.acl.entries
                        ]
                    if update.acl.acl_mode is not None:
                        row[ACL_MODE_FIELD] = update.acl.acl_mode.value
            output.append(row)
        return output

    async def validate_principals(self, principals: Iterable[str], ctx: RequestContext) -> None:
        """Reject grants that cannot apply within the resource's account."""
        if self._principal_directory is None:
            return
        for principal in sorted(set(principals)):
            kind, _, identifier = normalize_acl_principal(principal).partition(":")
            if kind == "user":
                if identifier == "*":
                    continue
                exists = await self._principal_directory.get_user_membership(
                    ctx.account_id, identifier
                )
            else:
                exists = any(
                    group["group_id"] == identifier
                    for group in await self._principal_directory.get_groups(ctx.account_id)
                )
            if not exists:
                raise InvalidArgumentError(
                    "ACL principal must exist in the resource's account; "
                    "cross-account ACL sharing is not supported"
                )

    def set_runtime_config_manager(self, runtime_config: AccountConfigReader) -> None:
        """Bind the authoritative account configuration reader."""
        self._runtime_config = runtime_config

    async def is_enabled(self, account_id: str) -> bool:
        """Resolve the account ACL switch, loading its config on cache miss."""
        if self._runtime_config is None:
            raise RuntimeError("Runtime config manager is not initialized")
        setting = await self._runtime_config.get_account(account_id, "acl")
        return False if setting is None else bool(setting.enabled)

    @staticmethod
    def _effective_from_record(record: Mapping[str, Any]) -> EffectiveAcl:
        direct = DirectAcl.from_context_fields(record, "acl_direct")
        inherited = DirectAcl.from_context_fields(record, "acl_inherited")
        raw_mode = record.get(ACL_MODE_FIELD, AclMode.NONE.value)
        if raw_mode is None:
            raw_mode = AclMode.NONE.value
        try:
            mode = AclMode(raw_mode)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"Invalid ACL mode: {raw_mode!r}") from exc
        return EffectiveAcl(
            mode=mode,
            direct=direct,
            inherited=inherited,
        )

    @classmethod
    def _effective_from_records(cls, records: Sequence[Mapping[str, Any]]) -> EffectiveAcl:
        if not records:
            return EffectiveAcl(AclMode.NONE, DirectAcl(), DirectAcl())
        # Index records refresh independently. Read one ACL snapshot rather than
        # combining grants from different versions or blocking on disagreement.
        return cls._effective_from_record(records[0])

    @staticmethod
    def _group_by_uri(records: Sequence[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
        grouped: dict[str, list[Mapping[str, Any]]] = {}
        for record in records:
            uri = record.get("uri")
            if uri:
                grouped.setdefault(str(uri), []).append(record)
        return grouped

    async def _records_for_uris(
        self,
        uris: Iterable[str],
        ctx: RequestContext,
    ) -> list[dict[str, Any]]:
        unique = sorted(set(uris))
        records: list[dict[str, Any]] = []
        for offset in range(0, len(unique), 100):
            conditions = [PathScope("uri", uri, depth=0) for uri in unique[offset : offset + 100]]
            records.extend(await self._scroll_all(Or(conditions), _ACL_OUTPUT_FIELDS, ctx))
        return records

    async def _scroll_all(
        self,
        filter_expr: FilterExpr,
        output_fields: list[str],
        ctx: RequestContext,
    ) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            page, cursor = await self._context_store.scroll(
                filter=filter_expr,
                limit=500,
                cursor=cursor,
                output_fields=output_fields,
                # ACL resolution must see records the caller's own grants hide.
                ctx=replace(ctx, bypass_acl=True, data_access=None),
            )
            records.extend(page)
            if cursor is None:
                return records

    async def iter_denied_uris(
        self, uri: str, ctx: RequestContext, *, action: AclAction
    ) -> AsyncIterator[str]:
        """Find denied records in a subtree, validating each URI's current ACL snapshot."""
        scope = And(
            [
                Eq("account_id", ctx.account_id),
                PathScope("uri", uri, depth=-1),
                acl_filter(
                    ctx,
                    action,
                    denied=True,
                    native_inheritance=await self._uses_native_inheritance(ctx),
                ),
            ]
        )
        cursor: str | None = None
        checked: set[str] = set()
        while True:
            records, cursor = await self._context_store.scroll(
                filter=scope,
                limit=100,
                cursor=cursor,
                output_fields=["uri"],
                ctx=replace(ctx, bypass_acl=True, data_access=None),
            )
            batch_candidates: list[str] = []
            for record in records:
                candidate = record["uri"]
                if candidate in checked:
                    continue
                checked.add(candidate)
                batch_candidates.append(candidate)
            if batch_candidates:
                # Index levels can carry older snapshots for the same path.
                resolved = await self.resolve_many(batch_candidates, ctx)
                for candidate in batch_candidates:
                    if not acl_allows(resolved[candidate], ctx, action):
                        yield candidate
            if cursor is None:
                return

    async def _subtree_records(self, uri: str, ctx: RequestContext) -> list[dict[str, Any]]:
        refs = await self._scroll_all(PathScope("uri", uri, depth=-1), ["id"], ctx)
        ids = [str(record["id"]) for record in refs if record.get("id")]
        records: list[dict[str, Any]] = []
        for offset in range(0, len(ids), 500):
            records.extend(
                await self._context_store.get_strict(ids[offset : offset + 500], ctx=ctx)
            )
        return records

    async def get_direct(self, uri: str, ctx: RequestContext) -> DirectAcl:
        return (await self.resolve(uri, ctx)).direct

    async def resolve_many(
        self, uris: Iterable[str], ctx: RequestContext, *, update: AclUpdate | None = None
    ) -> dict[str, EffectiveAcl]:
        unique_uris = list(dict.fromkeys(uris))
        if not unique_uris:
            return {}
        if await self._uses_native_inheritance(ctx):
            return await self._resolve_native_many(unique_uris, ctx, update=update)
        ancestors_by_uri = {uri: acl_ancestors(uri) for uri in unique_uris}
        # Fetch targets together with their non-root ancestors in one batch so
        # L0/L1 sidecars (e.g. /.abstract.md), unindexed paths, and inherited
        # lookups do not trigger a second vector scroll.
        lookup_uris = {
            ancestor
            for ancestors in ancestors_by_uri.values()
            for ancestor in ancestors
            if ancestor != "viking://resources"
        }
        records = await self._records_for_uris(lookup_uris, ctx) if lookup_uris else []
        acl_map = {
            uri: self._effective_from_records(items)
            for uri, items in self._group_by_uri(records).items()
        }
        acl_map["viking://resources"] = _RESOURCES_ROOT_ACL

        result: dict[str, EffectiveAcl] = {}
        for uri in unique_uris:
            if uri == "viking://resources":
                result[uri] = _RESOURCES_ROOT_ACL
                continue
            stored = acl_map.get(uri)
            if (
                stored is not None
                and stored.enabled
                and not (update is not None and update.uri in ancestors_by_uri[uri])
            ):
                result[uri] = stored
                continue
            effective = EffectiveAcl(AclMode.NONE, DirectAcl(), DirectAcl())
            for ancestor in ancestors_by_uri[uri]:
                ancestor_stored = acl_map.get(ancestor)
                direct = ancestor_stored.direct if ancestor_stored is not None else DirectAcl()
                mode = ancestor_stored.mode if ancestor_stored is not None else AclMode.NONE
                if update is not None and ancestor == update.uri:
                    if update.acl.entries is not None:
                        direct = DirectAcl.from_entries(update.acl.entries)
                    if update.acl.acl_mode is not None:
                        mode = update.acl.acl_mode
                effective = EffectiveAcl.from_permissions(
                    direct,
                    effective.permissions,
                    mode=mode,
                    parent_mode=effective.mode,
                )
            result[uri] = effective
        return result

    async def resolve(self, uri: str, ctx: RequestContext) -> EffectiveAcl:
        return (await self.resolve_many([uri], ctx))[uri]

    async def materialize_context_records(
        self,
        records: Sequence[dict[str, Any]],
        ctx: RequestContext,
        *,
        update: AclUpdate | None = None,
    ) -> list[dict[str, Any]]:
        if await self._uses_native_inheritance(ctx):
            return await self._native_source_records(records, ctx, update=update)
        resource_uris: set[str] = set()
        for record in records:
            uri = record.get("uri")
            if not uri:
                continue
            resource_uri = str(uri)
            if not is_acl_uri(resource_uri):
                continue
            resource_uris.add(resource_uri)
        if not resource_uris:
            return list(records)

        if (
            update is None
            and self._runtime_config is not None
            and not await self.is_enabled(ctx.account_id)
        ):
            uncontrolled = EffectiveAcl(AclMode.NONE, DirectAcl(), DirectAcl()).context_fields()
            return [
                {**record, **uncontrolled}
                if str(record.get("uri") or "") in resource_uris
                else dict(record)
                for record in records
            ]

        effective = await self.resolve_many(resource_uris, ctx, update=update)
        return [
            {**record, **effective[str(record["uri"])].context_fields()}
            if str(record.get("uri") or "") in effective
            else dict(record)
            for record in records
        ]

    async def _apply_subtree(
        self,
        root_uri: str,
        records: Sequence[dict[str, Any]],
        ctx: RequestContext,
        *,
        root_direct: DirectAcl | None = None,
        root_mode: AclMode | None = None,
    ) -> EffectiveAcl:
        grouped = self._group_by_uri(records)
        if root_uri not in grouped:
            raise InvalidArgumentError("ACL target has no context record; index it first")

        stored_acl = {uri: self._effective_from_records(items) for uri, items in grouped.items()}
        direct_map = {uri: effective.direct for uri, effective in stored_acl.items()}
        mode_map = {uri: effective.mode for uri, effective in stored_acl.items()}
        if root_direct is not None:
            direct_map[root_uri] = root_direct
        if root_mode is not None:
            mode_map[root_uri] = root_mode

        root_ancestors = acl_ancestors(root_uri)
        parent = root_ancestors[-2] if len(root_ancestors) > 1 else None
        base = (
            await self.resolve(parent, ctx)
            if parent
            else EffectiveAcl(AclMode.NONE, DirectAcl(), DirectAcl())
        )
        effective_by_uri: dict[str, EffectiveAcl] = {}
        root_depth = len(root_ancestors)
        for uri in sorted(grouped, key=lambda value: len(acl_ancestors(value))):
            if uri == "viking://resources":
                effective_by_uri[uri] = _RESOURCES_ROOT_ACL
                continue
            ancestors = acl_ancestors(uri)
            parent_effective = base
            for ancestor in ancestors[root_depth - 1 : -1]:
                parent_effective = effective_by_uri.get(ancestor, parent_effective)
            inherited = parent_effective.permissions
            direct = direct_map.get(uri, DirectAcl())
            effective_by_uri[uri] = EffectiveAcl.from_permissions(
                direct, inherited, mode=mode_map[uri], parent_mode=parent_effective.mode
            )

        updated = [
            {**record, **effective_by_uri[str(record["uri"])].context_fields()}
            for record in records
            if str(record.get("uri") or "") in effective_by_uri
        ]
        ids = await self._context_store._upsert_many_raw(updated, ctx=ctx)
        if len(ids) != len(updated):
            raise RuntimeError(f"Failed to update {len(updated) - len(ids)} context ACL record(s)")
        return effective_by_uri[root_uri]

    async def refresh_context_subtree(self, uri: str, ctx: RequestContext) -> None:
        if await self._uses_native_inheritance(ctx):
            return
        records = await self._subtree_records(uri, ctx)
        if records:
            await self._apply_subtree(uri, records, ctx)

    async def apply_indexed_update(self, update: AclUpdate, ctx: RequestContext) -> None:
        """Apply an authorized ingestion update when the target is already indexed."""
        if await self._records_for_uris([update.uri], ctx):
            await self.set_acl(update.uri, update.acl.entries, ctx, acl_mode=update.acl.acl_mode)

    async def set_acl(
        self,
        uri: str,
        entries: Sequence[AclEntry | Mapping[str, Any]] | None,
        ctx: RequestContext,
        *,
        acl_mode: AclMode | None = None,
    ) -> EffectiveAcl:
        if uri_parts(uri) == ["resources"]:
            raise InvalidArgumentError("ACL cannot be set on viking://resources")
        if entries is None and acl_mode is None:
            raise InvalidArgumentError("entries or acl_mode must be provided")
        proposed_direct = DirectAcl.from_entries(entries) if entries is not None else None
        if proposed_direct is not None:
            await self.validate_principals((e.principal for e in proposed_direct.entries), ctx)
        if await self._uses_native_inheritance(ctx):
            records = await self._context_store.native_acl_records([uri], ctx=ctx, effective=False)
            canonical = self._native_record_map(records).get(uri)
            if canonical is None:
                raise InvalidArgumentError(
                    "Native ACL target requires one canonical context record"
                )
            update = AclUpdate(uri=uri, acl=AclSpec(entries=entries, acl_mode=acl_mode))
            updated = await self._native_source_records([dict(canonical)], ctx, update=update)
            ids = await self._context_store._upsert_many_raw(updated, ctx=ctx)
            if len(ids) != 1:
                raise RuntimeError("Failed to update canonical ACL record")
            return (await self._resolve_native_many([uri], ctx, update=update))[uri]
        old_records = await self._subtree_records(uri, ctx)
        try:
            effective = await self._apply_subtree(
                uri,
                old_records,
                ctx,
                root_direct=proposed_direct,
                root_mode=acl_mode,
            )
        except Exception:
            if old_records:
                await self._context_store._upsert_many_raw(old_records, ctx=ctx)
            raise
        return effective

    @staticmethod
    def to_report(uri: str, effective: EffectiveAcl) -> dict[str, Any]:
        return {
            "uri": uri,
            ACL_MODE_FIELD: effective.mode.value,
            "direct_entries": [entry.to_dict() for entry in effective.direct.entries],
            "inherited_entries": [entry.to_dict() for entry in effective.inherited.entries],
            "effective_entries": [entry.to_dict() for entry in effective.permissions.entries],
        }
