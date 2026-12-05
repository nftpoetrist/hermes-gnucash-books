# hermes-gnucash-books

A [Hermes Agent](https://github.com/NousResearch/hermes-agent) plugin that lets the agent read your
**[GnuCash](https://www.gnucash.org/) books**: the account tree with balances, account registers
and transaction search. Your books stay on your machine. The plugin reads them read-only and
offline: it never writes them, starts GnuCash or uses the network.

It is useful for questions such as "how much is left on the Visa?", "what did groceries cost
in March?", "what are my investments worth at the last prices?", or "find the payment to the
plumber". Answers come from your own books, in GnuCash's numbers.

This plugin is not affiliated with the GnuCash project. It reads GnuCash's file formats with
Python's standard library, following GnuCash's own code (`libgnucash`, 5.x) for every rule that
decides a number. Those rules are listed below.

## Tools

| Tool | What it does |
|---|---|
| `gnucash_list` | Lists the configured books: id, file, format, number of accounts and transactions, first and last transaction date, currencies and securities used, number of prices, when the file was saved, and whether GnuCash has it open. |
| `gnucash_accounts` | The account tree in the Accounts page's order, with full names (`Assets:Current Assets:Checking`), type, commodity and placeholder/hidden flags. For each account: `balance` (its own splits), `cleared` and `reconciled` when they differ, and `total` (with its subaccounts, converted to the account's commodity at the latest prices, like the Total column). `total_by_commodity` gives the parts before conversion, and `no_price_for` names commodities that had no price. `as_of` limits balances to a date; `name` filters accounts. |
| `gnucash_transactions` | Transactions with all their splits (account, amount, value, memo, action, reconcile state), number, description, notes, a void reason, and any imbalance. With `account`, the account's register in GnuCash's order, with each transaction's amount and the running balance after it; `subaccounts` adds the accounts below. Filter by date range and by words that must all appear in the description, number, notes, memos or actions (case and accents ignored). |

The tools are offered to the model only while at least one book is configured.

## Install

```bash
hermes plugins install gnucash-books --enable
```

No dependencies: the plugin uses only the Python standard library (`xml.parsers.expat`, `gzip` and
`sqlite3`).

## Configure

```yaml
plugins:
  entries:
    gnucash-books:
      settings:
        books:                     # GnuCash files and/or folders holding them
          - ~/Documents/household.gnucash
          - ~/Documents/Business
        reversed_balances: credit  # optional: credit (default), income_expense or none
```

- A book can be in any of GnuCash's file formats: **XML**, **compressed XML** (GnuCash's default)
  or **SQLite**. The format is recognised by content, not by name; `.gnucash` and `.xac` files are
  found in folders.
- A folder is scanned for books, without its subfolders. Each book's id is its file name without
  the extension. The backups GnuCash keeps beside a book (`name.20241231120000.gnucash`) and its
  `.log` files are skipped.
- `reversed_balances` is GnuCash's "Reverse Balanced Accounts" preference (Preferences > Accounts).
  GnuCash keeps that preference on your computer, not in the book, so set it here if you changed it:
  - `credit`, GnuCash's default: income, liabilities, payables, equity and credit cards are shown positive;
  - `income_expense`: income and expense accounts are reversed;
  - `none`: debits positive, credits negative.

Books kept in a MySQL or PostgreSQL database are not supported; save a copy as SQLite or XML.

## How the numbers follow GnuCash

- **Balances** (`xaccAccountRecomputeBalance`):
  - an account's balance is the sum of its splits' amounts;
  - cleared counts every split that is not "not reconciled";
  - reconciled counts reconciled and frozen splits;
  - a voided transaction counts zero (GnuCash zeroes its amounts when voiding);
  - a stock-split entry is ignored if the account held nothing before or after it, as GnuCash does.
- **Totals** (the Accounts page's Total column, `gnc_pricedb_convert_balance_latest_price`):
  - each subaccount's balance is converted to the account's commodity and added, rounding at the
    commodity's smallest unit;
  - a pair with prices in the price database uses its newest price, in either direction;
  - otherwise the conversion goes through a third commodity, with the newest price of each
    commodity up to now;
  - with no price at all, GnuCash counts the amount as zero. So does this plugin, and it says so in
    `no_price_for`.
  Like GnuCash's Total, it includes transactions dated in the future unless you pass `as_of`.
- **Signs**: by account type, as the preference above decides.
- **Decimals**: by the commodity's smallest unit. Currencies take theirs from ISO 4217 (JPY has
  none, KWD has three), as GnuCash does, because an XML book does not store them. An account can
  set its own unit.
- **Dates**: `xaccTransGetDatePostedGDate`. The date is the posted date GnuCash saves with each
  transaction, or the UTC date of the posted time in files without one. It does not shift with your
  time zone.
- **Register order** (`xaccSplitOrder`): posted date; book-closing entries last on their day;
  number, compared as a number when both start with one (9 before 101); entry date; description.
  The book option "Use Split Action Field for Number" is honoured.
- **Account order**: the Accounts page's default, by name. Case and accents are ignored first
  ("apples" before "Converted"), close to how GnuCash's locale collation sorts, and the account
  code breaks ties.
- **Hidden, placeholder, notes**: read from the account's slots (XML) or columns (SQLite).
- **Not part of the books**: scheduled-transaction templates. The "template" accounts and
  transactions are left out, as GnuCash leaves them out of the Accounts page.

## What it does on your machine (disclosure)

- **Reads only the books you configure.** Folders are listed only to find books. For an XML book
  it also checks whether a `.LCK` file exists, to tell you GnuCash has it open.
- **Never writes, never locks.**
  - SQLite books are opened read-only (`mode=ro`, `PRAGMA query_only`). A book in WAL mode is opened
    `immutable`, so no `-wal` or `-shm` file is created.
  - If GnuCash is in the middle of writing a SQLite book (a non-empty `-journal` or `-wal` file),
    the plugin says so and reads nothing; try again a moment later.
  - It never creates GnuCash's lock and does not mind GnuCash having the book open.
  - The tests compare every file's bytes and modification time before and after running the tools.
- **No network.** The tests run all three tools with sockets refused.
- **Nothing kept between calls.** Each call reads the book again, so another profile never sees it.
- **No credentials, no shell commands, no background work.**
- **Bounded and safe parsing.** A book larger than 512 MB (unpacked XML or SQLite) is not read.
  XML with a document type declaration is refused, so entity expansion cannot be abused; a real
  GnuCash file has none. Reading an XML book stops after 60 seconds.
- **The answers are your financial data.** They go to the model you use, like anything else the
  agent reads. Configure only the books you want the agent to see.

## Limits

- Read-only. It cannot enter or change transactions; use GnuCash for that.
- No reports: there is no income statement or balance sheet over a period. The agent can get one
  from two `as_of` balances, or from a register.
- Business features (invoices, customers, vendors, employees), budgets, scheduled transactions and
  lots are not read.
- A GnuCash 1.x XML file must first be opened and saved with GnuCash 2 or later.
- Nothing is cached, so every call reads the book again. Measured on an Apple M4 with Python 3.14,
  for a book of 50,000 transactions and 300 accounts, a call takes about 1.8 s for compressed XML
  and 0.85 s for SQLite. A typical household book takes a few hundredths of a second.

## Tested with

Before each release the tests run on Python 3.11 and 3.14 with `-X dev` and ResourceWarnings as
errors.

- **The test books** are written in GnuCash's own formats: XML as GnuCash 5 writes it (with slots,
  a price database and template transactions) and SQLite with GnuCash's table definitions. Their
  expected figures are worked out by hand from the rules above.
  - currencies with and without minor units;
  - stocks and a mutual fund priced only in another currency;
  - a stock split, and one recorded before any shares;
  - a voided transaction, an unbalanced one, and book-closing entries;
  - a hidden account, a future-dated transaction, and the split-action option;
  - books written in another time zone.
- **GnuCash's own screenshots.** The Tutorial and Concepts Guide's multi-currency example
  (`currency_main1`-`3`, gnucash-docs) is read from its files. Its Total column matches the
  screenshots: 10,000.00, 20,000.00 and 21,995.61 USD (EUR 10,000 at 1.1867; HKD 1,000 at
  0.12861). The manual's investment-lots example matches the Investment Lots report's end amount
  (6 RIO), end value ($900.00 at $150) and realized gain ($1,020.00).
- **piecash 1.3.0** (an independent GnuCash SQL library) agrees on every account balance of its
  own test books that it can open (8 books). The only difference is scheduled-transaction template
  accounts, which this plugin leaves out.
- **Real files from GnuCash's source tree** read without error, including the XML backend's test
  files and the `doc/examples` books. The one exception is a 1.x file, which is reported as such.
- **Mutation checks.** Each of 35 deliberate changes to the rules above (price direction and date,
  both rounding modes, stock splits, cleared and reconciled states, the date slot, closing order,
  number order, templates, the WAL and journal checks, and more) makes a test fail.

Set `GNUCASH_BOOKS_REAL` to books or folders (separated by the OS path separator) to also run the
tests on your own books: every tool runs, and each account's balance is checked against its splits.

```bash
python -m pytest -c tests/pytest.ini tests
```

## License

MIT
