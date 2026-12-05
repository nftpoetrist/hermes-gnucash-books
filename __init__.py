"""GnuCash books for Hermes: read the user's GnuCash files, offline and read-only.

Configure ``plugins.entries.gnucash-books.settings.books`` with GnuCash files (XML, compressed XML or
SQLite) or folders holding them. The plugin registers three fixed tools, ``gnucash_list``,
``gnucash_accounts`` and ``gnucash_transactions``, offered to the model only while at least one
path is configured. Books are read with the standard library and never written; nothing goes over
the network.
"""
from __future__ import annotations

import json
import logging

from . import library, schemas

logger = logging.getLogger(__name__)

TOOLSET = "gnucash_books"


def _json(payload) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _error(message: str) -> str:
    return _json({"error": message})


def _string(args: dict, key: str):
    """(value, error): absent is None; present must be a non-empty string."""
    value = args.get(key)
    if value is None:
        return None, None
    if not isinstance(value, str) or not value.strip():
        return None, _error(f"{key} must be a non-empty string")
    if len(value) > 500:
        return None, _error(f"{key} must be at most 500 characters")
    return value.strip(), None


def _integer(args: dict, key: str, default: int, low: int, high: int):
    value = args.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        return None, _error(f"{key} must be an integer from {low} to {high}")
    return value, None


def _boolean(args: dict, key: str, default: bool):
    value = args.get(key, default)
    if not isinstance(value, bool):
        return None, _error(f"{key} must be true or false")
    return value, None


def register(ctx):
    def settings():
        paths = library.configured_paths(ctx.get_config("books", default=[]))
        if not paths:
            raise library.SettingsError(
                "no GnuCash books are configured (plugins.entries.gnucash-books.settings.books)")
        return paths, library.reversed_setting(ctx.get_config("reversed_balances", default=None))

    def open_library():
        paths, reversal = settings()
        return library.Library(paths, reversal)

    def run(name, work):
        try:
            return _json(work())
        except (library.SettingsError, library.LookupFailed) as exc:
            return _error(str(exc))
        except Exception as exc:
            logger.warning("%s failed: %s", name, exc)
            return _error(f"{name} failed: {exc}")

    def list_books(args: dict, **kwargs) -> str:
        return run("gnucash_list", lambda: library.list_books(open_library()))

    def accounts(args: dict, **kwargs) -> str:
        values = {}
        for key in ("book", "name", "as_of"):
            values[key], problem = _string(args, key)
            if problem:
                return problem
        include_hidden, problem = _boolean(args, "include_hidden", False)
        if problem:
            return problem
        limit, problem = _integer(args, "limit", 200, 1, library.MAX_ACCOUNTS)
        if problem:
            return problem
        offset, problem = _integer(args, "offset", 0, 0, 10**9)
        if problem:
            return problem
        return run("gnucash_accounts", lambda: library.accounts(
            open_library(), values["book"], values["name"], values["as_of"], include_hidden, limit, offset))

    def transactions(args: dict, **kwargs) -> str:
        values = {}
        for key in ("book", "account", "from", "to", "query"):
            values[key], problem = _string(args, key)
            if problem:
                return problem
        subaccounts, problem = _boolean(args, "subaccounts", False)
        if problem:
            return problem
        if subaccounts and values["account"] is None:
            return _error("subaccounts goes with account")
        newest_first, problem = _boolean(args, "newest_first", True)
        if problem:
            return problem
        limit, problem = _integer(args, "limit", 20, 1, library.MAX_LIMIT)
        if problem:
            return problem
        offset, problem = _integer(args, "offset", 0, 0, 10**9)
        if problem:
            return problem
        return run("gnucash_transactions", lambda: library.transactions(
            open_library(), values["book"], values["account"], subaccounts, values["from"], values["to"],
            values["query"], newest_first, limit, offset))

    def available() -> bool:
        try:
            return bool(settings()[0])
        except library.SettingsError:
            return False

    for name, schema, handler, description in (
        ("gnucash_list", schemas.GNUCASH_LIST, list_books, "List the configured GnuCash books"),
        ("gnucash_accounts", schemas.GNUCASH_ACCOUNTS, accounts, "GnuCash accounts with balances"),
        ("gnucash_transactions", schemas.GNUCASH_TRANSACTIONS, transactions, "Search GnuCash transactions"),
    ):
        ctx.register_tool(name=name, toolset=TOOLSET, schema=schema, handler=handler,
                          check_fn=available, description=description)
