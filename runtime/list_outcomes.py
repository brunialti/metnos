"""Truthful, bounded presentation of partially processed vector calls."""
from collections import Counter


def reasons(rows):
    """Closed categories: no unbounded paths or internal exception strings."""
    from messages import get as message
    groups = Counter()
    fixed = {message(key) for key in ("MSG_MOVE_CAUSE_FOLDER", "MSG_MOVE_CAUSE_SYSTEM_FILE")}
    name_taken = message("MSG_MOVE_CAUSE_NAME_TAKEN")
    for row in rows:
        code = str(row.get("error_code") or row.get("error_class") or "")
        category = ("TIME" if code in {"timeout", "remote_timeout", "ERR_FS_REQUEST_EXPIRED",
                    "ERR_FS_REQUEST_TIMEOUT", "ERR_FS_INVOCATION_INVALID"} else
                    "PERMISSION" if code in {"permission_denied", "ERR_FS_PERMISSION_REQUIRED"} else
                    "CHANGED" if code == "ERR_FS_SOURCE_CHANGED" else
                    "FIXED" if code in {"unsafe_target", "ERR_REFUSE_MOVE"} else "OTHER")
        groups[row["error"] if (code == "ERR_REFUSE_MOVE" and row.get("error") in fixed
                                or row.get("error_class") == "conflict" and row.get("error") == name_taken)
               else category] += 1
    return "; ".join(message("MSG_LIST_REFUSED_CAUSE", count=count, cause=name) if name in fixed or name == name_taken
                     else message("MSG_LIST_CAUSE_" + name, count=count)
                     for name, count in sorted(groups.items()))


def is_read_receipt(executor, effect):
    """Include older file readers whose contract predates execution effects."""
    filesystem = getattr(executor, "filesystem", None) or {}
    return effect == "read_only" or (effect is None and filesystem.get("operation") == "read")


_READ_CAUSES = {
    "forbidden": "SITE_REFUSED",
    "ERR_MAIL_AUTH_REJECTED": "MAIL_REFUSED",
    "permission_denied": "PERMISSION",
    "ERR_PERMISSION_DENIED": "PERMISSION",
    "ERR_FS_PERMISSION_REQUIRED": "PERMISSION",
    "ERR_PATH_NOT_FOUND": "MISSING",
    "ERR_FOLDER_NOT_FOUND": "FOLDER",
    "not_found": "MISSING",
    "timeout": "TIMEOUT",
    "remote_timeout": "TIMEOUT",
    "network": "CONNECTION",
    "ERR_EXT_SVC_UNAVAILABLE": "CONNECTION",
    "ERR_IMAP_CMD": "MAIL_COMMAND",
    "ERR_PARSE_FAIL": "FORMAT",
    "non_html": "FORMAT",
    "invalid_content": "FORMAT",
    "unsupported": "FORMAT",
    "rate_limited": "SITE_RATE",
}


def _read_failure_notice(value, done, failed):
    from messages import get as message

    failures = value.get("failed")
    rows = [row for row in failures if isinstance(row, dict)] if isinstance(failures, list) else []
    if not rows:
        rows = [row for row in (value.get("entries") or []) if isinstance(row, dict)
                and row.get("ok") is False and row.get("error_code")]
    groups = {}
    for row in rows[:failed]:
        if row.get("url"):
            unit = "PAGE"
        elif row.get("path"):
            unit = "FILE"
        elif row.get("uid") or row.get("message_id"):
            unit = "MESSAGE"
        elif row.get("account"):
            unit = "ACCOUNT"
        else:
            unit = "ITEM"
        cause = _READ_CAUSES.get(str(row.get("error_class"))) or _READ_CAUSES.get(
            str(row.get("error_code")), "UNKNOWN")
        groups.setdefault(unit, Counter())[cause] += 1
    if len(rows) < failed:
        groups.setdefault("ITEM", Counter())["UNKNOWN"] += failed - len(rows)

    notices = []
    for unit, causes in groups.items():
        count = sum(causes.values())
        total = None
        if unit == "ACCOUNT":
            accounts = value.get("accounts")
            if isinstance(accounts, list) and value.get("truncated_what") != "accounts_unread":
                total = len(accounts)
        elif len(groups) == 1 and unit != "MESSAGE":
            completed = value.get("input_ok_count", done) if unit == "FILE" else done
            if type(completed) is int and completed >= 0:
                total = completed + failed
        details = []
        for cause, number in causes.items():
            description = message("MSG_READ_FAILURE_CAUSE_" + cause)
            details.append(description if len(causes) == 1 else message(
                "MSG_READ_FAILURE_DETAIL", count=number, cause=description))
        noun = message("MSG_READ_FAILURE_UNIT_" + unit + ("_ONE" if count == 1 else "_MANY"))
        with_total = total is not None and total >= count
        notices.append(message("MSG_READ_FAILURE_TOTAL" if with_total else "MSG_READ_FAILURE",
                               count=count, unit=noun, total=total, cause="; ".join(details)))
    return "\n\n".join(notices)


def normalize(value, *, continuing=False, read_only=False):
    """Show confirmed counts without changing the authoritative result status.

    The counts are the tool's confirmed counts. Results without a vector
    receipt, or without a successful item, retain their original semantics.
    A continuing read keeps the notice without claiming to be the final answer.
    """
    if not isinstance(value, dict): return value
    done, failed = value.get("ok_count"), value.get("fail_count")
    if (read_only and type(failed) is int and failed > 0
            and value.get("decision") != "accepted"
            and isinstance(value.get("entries"), list) and "results" not in value):
        notice = _read_failure_notice(value, done, failed)
        result = {**value, "_read_failure_notice": notice, "_list_partial_notice": notice}
        if type(done) is int and done > 0:
            result["partial"] = True
        if continuing:
            if result.get("final_message_hint") == value.get("_read_failure_notice"):
                result.pop("final_message_hint", None)
        elif not result.get("final_message_hint"):
            result["final_message_hint"] = notice
        return result
    if (type(done) is not int or type(failed) is not int or done <= 0 or failed <= 0
            or not any(isinstance(value.get(key), list) for key in ("results", "entries", "items"))
            or value.get("decision") == "accepted"):
        return value
    from messages import get as message
    text = message("MSG_LIST_PARTIAL", done=done, total=done+failed)
    failures = value.get("failed") if isinstance(value.get("failed"), list) else []
    causes = reasons([row for row in failures if isinstance(row, dict)])
    if causes: text += " " + causes
    reported = len(failures)
    if reported < failed:
        text += " " + message("MSG_LIST_UNREPORTED", count=failed-reported)
        if value.get("_list_unreported_reason"):
            text += " " + value["_list_unreported_reason"]
    result = {**value, "partial": True, "_list_partial_notice": text}
    if not continuing:
        result["final_message_hint"] = text
    return result
