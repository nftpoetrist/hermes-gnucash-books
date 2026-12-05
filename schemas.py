"""Tool schemas the model reads."""

_BOOK = {
    "type": "string",
    "description": "Which book (an id from gnucash_list). Needed only when more than one book is configured.",
}

GNUCASH_LIST = {
    "name": "gnucash_list",
    "description": (
        "List the GnuCash books the user has configured: id, file, format, number of accounts and "
        "transactions, first and last transaction date, currencies and securities used, and when the "
        "file was last saved. Read-only; works offline."
    ),
    "parameters": {"type": "object", "properties": {}},
}

GNUCASH_ACCOUNTS = {
    "name": "gnucash_accounts",
    "description": (
        "The account tree of a GnuCash book with balances, computed as GnuCash computes them: balance "
        "(this account's own splits), cleared and reconciled balances when they differ, and total "
        "(with subaccounts, converted to the account's commodity at the book's latest prices, like "
        "GnuCash's Total column; total_by_commodity gives the unconverted parts). Signs follow GnuCash's "
        "default display: income and debts are positive. as_of limits balances to transactions posted "
        "on or before a date. Accounts are listed in tree order with their full names "
        "(Assets:Current Assets:Checking), type, commodity, and placeholder/hidden flags."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "book": _BOOK,
            "name": {"type": "string", "description": "Only accounts whose full name contains this text (case ignored)."},
            "as_of": {"type": "string", "description": "Balances as of the end of this date, YYYY-MM-DD. Default: all transactions, future ones included, as GnuCash's Total."},
            "include_hidden": {"type": "boolean", "description": "Also list hidden accounts (default false; their amounts always count in parents' totals)."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Accounts per call (default 200)."},
            "offset": {"type": "integer", "minimum": 0, "description": "Skip this many accounts (from next_offset)."},
        },
    },
}

GNUCASH_TRANSACTIONS = {
    "name": "gnucash_transactions",
    "description": (
        "Transactions of a GnuCash book with all their splits (account, amount, memo, reconcile state), "
        "description, number, notes and date. With account (a full name such as 'Assets:Checking', or a "
        "unique last part such as 'Checking'), lists that account's register in GnuCash's order with each "
        "transaction's amount and the running balance after it; subaccounts adds the accounts below it. "
        "Filter by date range and by words that must all appear in the description, number, notes, memos "
        "or actions (case and accents ignored). Newest first unless newest_first is false."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "book": _BOOK,
            "account": {"type": "string", "description": "Account full name or a unique last part of it."},
            "subaccounts": {"type": "boolean", "description": "Include transactions of the account's subaccounts (default false)."},
            "from": {"type": "string", "description": "First posting date, YYYY-MM-DD."},
            "to": {"type": "string", "description": "Last posting date, YYYY-MM-DD."},
            "query": {"type": "string", "description": "Words that must all appear (description, number, notes, memo, action)."},
            "newest_first": {"type": "boolean", "description": "Default true. False lists in register order, oldest first."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Transactions per call (default 20)."},
            "offset": {"type": "integer", "minimum": 0, "description": "Skip this many transactions (from next_offset)."},
        },
    },
}
