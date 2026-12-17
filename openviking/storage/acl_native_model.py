"""Validation of the provisioned native ACL model advertised by VikingDB."""

from typing import Any

NATIVE_ACL_INHERITANCE = {
    "field_name": "acl_grants",
    "inheritance_mode": "union_with_reset",
    "reset_when": {"field_name": "acl_mode", "equals": "restricted"},
}


def supports_native_acl_model(collection: dict[str, Any], index: dict[str, Any]) -> bool:
    """Require a ready model and canonical records, beyond schema field presence.

    Provisioning publishes FieldInheritanceModel only after the canonical ACL
    records and the corresponding rebuilt model have passed acceptance.
    Older servers omit this capability and retain materialized ACL behavior.
    """
    fields = {field.get("FieldName"): field for field in collection.get("Fields", [])}
    grants = fields.get("acl_grants", {})
    mode = fields.get("acl_mode", {})
    model = index.get("FieldInheritanceModel", {})
    if not isinstance(model, dict):
        return False
    build_ts = model.get("model_build_ts")
    inherited = model.get("inheritance_fields")
    if not isinstance(inherited, list):
        return False
    return (
        fields.get("uri", {}).get("FieldType") == "path"
        and grants.get("FieldType") == "list<string>"
        and "DefaultValue" not in grants
        and mode.get("FieldType") == "string"
        and mode.get("DefaultValue") != "restricted"
        and model.get("ready") is True
        and model.get("canonical_acl_records") is True
        and model.get("model_format") == "SHINH002"
        and type(build_ts) is int
        and build_ts > 0
        and model.get("inheritance_path_field") == "uri"
        and sum(field == NATIVE_ACL_INHERITANCE for field in inherited) == 1
        and sum(
            isinstance(field, dict) and field.get("field_name") == "acl_grants"
            for field in inherited
        )
        == 1
    )
