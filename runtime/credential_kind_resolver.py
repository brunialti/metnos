"""Derive the account-kind filter from the current query, also on reused plans."""
from __future__ import annotations


def resolve_credential_kind(tool: str, args: dict, query: str, *,
                            args_schema: dict | None = None) -> dict:
    """The runtime-owned public-account input declares the supported domain.

    Generic account queries clear a former filter; an explicit kind replaces
    it. Other arguments and executors retain their existing behavior.
    """
    del tool
    if not isinstance(args, dict) or not isinstance(args_schema, dict):
        return args
    properties = args_schema.get("properties", {})
    if not isinstance(properties, dict):
        return args
    accounts = properties.get("credential_accounts", {})
    kind_arg = properties.get("kind", {})
    if (not isinstance(accounts, dict) or not isinstance(kind_arg, dict)
            or accounts.get("runtime_source") != "credential_accounts"
            or kind_arg.get("type") != "string"):
        return args
    import detection_lexicon as dl

    forms_by_kind = dl.mapping("credentials.requested_kind")
    if not forms_by_kind:
        return args
    requested = [kind for kind, forms in forms_by_kind.items()
                 if dl.match_any(forms, query or "", mode="word")]
    result = dict(args)
    result.pop("kind", None)
    if len(requested) == 1:
        result["kind"] = requested[0]
    return result
