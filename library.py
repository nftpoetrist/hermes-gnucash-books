"""Book discovery, balances as GnuCash computes them, and the three tools' results."""
from __future__ import annotations

import functools
import re
import time
import unicodedata
from datetime import date, datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any

from . import books
from .books import Account, Book, BookError, Transaction

SEARCH_SECONDS = 60
MAX_LIMIT = 100
MAX_ACCOUNTS = 500
MAX_BOOKS = 50
BOOK_SUFFIXES = (".gnucash", ".xac")
_BACKUP = re.compile(r"\.\d{14}\.(gnucash|xac)$")

# gnc-ui-util.cpp, gnc_configure_reverse_balance: which account types GnuCash shows with the sign
# reversed. "credit" is GnuCash's default preference.
REVERSED = {
    "credit": {"LIABILITY", "PAYABLE", "EQUITY", "INCOME", "CREDIT"},
    "income_expense": {"INCOME", "EXPENSE"},
    "none": set(),
}
RECONCILED = {"n": "not reconciled", "c": "cleared", "y": "reconciled", "f": "frozen", "v": "voided"}


class SettingsError(Exception):
    pass


class LookupFailed(Exception):
    pass


# --- Settings and discovery ---------------------------------------------------------------------

def configured_paths(value) -> list[Path]:
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise SettingsError("books must be a list of GnuCash files or folders")
    return [Path(v.strip()).expanduser() for v in value]


def reversed_setting(value) -> str:
    if value in (None, ""):
        return "credit"
    if value not in REVERSED:
        raise SettingsError("reversed_balances must be credit, income_expense or none")
    return value


def _book_files(folder: Path) -> list[Path]:
    try:
        names = sorted(p for p in folder.iterdir() if p.is_file())
    except OSError:
        return []
    return [p for p in names if p.suffix.lower() in BOOK_SUFFIXES and not _BACKUP.search(p.name)
            and not p.name.startswith(".")]


def discover(paths: list[Path]) -> tuple[dict[str, Path], list[str]]:
    """Book ids (file names without the extension) to files, and what went wrong."""
    found: dict[str, Path] = {}
    problems: list[str] = []
    for path in paths:
        if path.is_file():
            files = [path]
        elif path.is_dir():
            files = _book_files(path)
            if not files:
                problems.append(f"{path}: no .gnucash files in this folder")
        else:
            problems.append(f"{path}: not found")
            continue
        for file in files:
            book_id = file.name[: -len(file.suffix)] if file.suffix else file.name
            if book_id in found:
                if found[book_id].resolve() != file.resolve():
                    problems.append(f"{file}: another book is already called {book_id!r}; skipped")
                continue
            if len(found) >= MAX_BOOKS:
                problems.append(f"more than {MAX_BOOKS} books configured; the rest are skipped")
                break
            found[book_id] = file
    return found, problems


class Library:
    def __init__(self, paths: list[Path], reversal: str):
        self.files, self.problems = discover(paths)
        self.reversal = reversal

    def pick(self, book_id: str | None) -> str:
        if book_id is None:
            if len(self.files) == 1:
                return next(iter(self.files))
            if not self.files:
                raise LookupFailed("no readable GnuCash book is configured")
            raise LookupFailed(f"several books are configured; pass book (one of {', '.join(self.files)})")
        if book_id not in self.files:
            raise LookupFailed(f"no configured book {book_id!r}; gnucash_list shows them")
        return book_id

    def open(self, book_id: str, deadline: float | None = None) -> Book:
        try:
            return books.read_book(self.files[book_id], deadline)
        except BookError as exc:
            raise LookupFailed(str(exc)) from None


# --- Amounts and dates ---------------------------------------------------------------------------

def _decimals(fraction: int) -> int | None:
    digits, value = 0, fraction
    while value > 1 and value % 10 == 0:
        value //= 10
        digits += 1
    return digits if value == 1 else None


def _digits(scaled: Fraction, places: int) -> str:
    sign = "-" if scaled < 0 else ""
    digits = str(abs(scaled.numerator)).rjust(places + 1, "0")
    return sign + (digits[:-places] + "." + digits[-places:] if places else digits)


def amount(value: Fraction, fraction: int) -> str:
    """An amount with as many decimals as the commodity's smallest unit has, more if the stored
    amount is finer: exact, as GnuCash prints a decimal amount (PrintAmountInternal). An amount
    with no exact decimal form, which a book rarely holds, is rounded to the smallest unit, half
    away from zero."""
    places = _decimals(fraction) or 0
    scaled = value * 10 ** places
    while scaled.denominator != 1 and places < 18:
        places += 1
        scaled = value * 10 ** places
    if scaled.denominator != 1:
        places = _decimals(fraction) or 0
        scaled = round_to(value, 10 ** places, half_up=True) * 10 ** places
    return _digits(scaled, places)


def price_text(value: Fraction) -> str:
    """A price as stored, in decimals; one with no exact decimal form gets 10 decimals."""
    places, scaled = 0, value
    while scaled.denominator != 1 and places < 18:
        places += 1
        scaled = value * 10 ** places
    if scaled.denominator != 1:
        places = 10
        scaled = Fraction(round(value * 10 ** places))
    return _digits(scaled, places)


def round_to(value: Fraction, fraction: int, half_up: bool) -> Fraction:
    """Round to 1/fraction: GNC_HOW_RND_ROUND (to even) or GNC_HOW_RND_ROUND_HALF_UP (away from zero)."""
    scaled = value * fraction
    if scaled.denominator == 1:
        return value
    if half_up:
        whole = int(abs(scaled) + Fraction(1, 2))
        result = whole if scaled >= 0 else -whole
    else:
        result = round(scaled)
    return Fraction(result, fraction)


def local_date(stamp: int | None) -> date | None:
    """A time's date in this machine's time zone (price dates, as the price editor shows them)."""
    if stamp is None:
        return None
    try:
        return datetime.fromtimestamp(stamp).date()
    except (OverflowError, OSError, ValueError):
        return None


def posted_day(transaction: Transaction) -> date | None:
    """xaccTransGetDatePostedGDate: the date-posted slot GnuCash saves with each transaction, else
    the posted time's date in UTC. Either way the date does not move with the time zone."""
    if transaction.posted_date is not None:
        return transaction.posted_date
    if transaction.posted is None:
        return None
    try:
        return datetime.fromtimestamp(transaction.posted, timezone.utc).date()
    except (OverflowError, OSError, ValueError):
        return None


def parse_date(text: str | None, name: str) -> date | None:
    if text is None:
        return None
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        raise LookupFailed(f"{name} must be a date like 2024-12-31") from None


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def commodity_label(book: Book, key: tuple[str, str] | None) -> str | None:
    if key is None:
        return None
    return key[1] if key[0] == "CURRENCY" else f"{key[0]}:{key[1]}"


# --- Balances, as Account.cpp computes them -------------------------------------------------------

def _strtoull(text: str) -> tuple[int, str]:
    match = re.match(r"\s*([+-]?)(\d*)", text)
    digits = match.group(2) if match else ""
    if not digits:
        return 0, text
    number = int(digits) % 2 ** 64
    if match.group(1) == "-":
        number = (-number) % 2 ** 64
    return number, text[match.end():]


def _order_num(a: str, b: str) -> int:
    """order_by_int64_or_string (Transaction.cpp)."""
    na, rest_a = _strtoull(a)
    nb, rest_b = _strtoull(b)
    if na and nb:
        if na != nb:
            return -1 if na < nb else 1
        a, b = rest_a, rest_b
    return (a > b) - (a < b)


def _cmp(a, b) -> int:
    return (a > b) - (a < b)


def transaction_order(book: Book, ta: Transaction, tb: Transaction, action_a: str | None = None,
                      action_b: str | None = None) -> int:
    """xaccTransOrder_num_action: posted date, closing last, number, entered date, description."""
    result = _cmp(ta.posted or 0, tb.posted or 0)
    if result:
        return result
    result = _cmp(ta.closing, tb.closing)
    if result:
        return result
    if action_a is not None and action_b is not None:
        result = _order_num(action_a, action_b)
    else:
        result = _order_num(ta.num, tb.num)
    if result:
        return result
    result = _cmp(ta.entered or 0, tb.entered or 0)
    if result:
        return result
    return _cmp(ta.description, tb.description) or _cmp(ta.guid, tb.guid)


def _split_key(book: Book):
    def compare(a, b):
        (ta, sa), (tb, sb) = a, b
        if book.split_action_for_num:
            result = transaction_order(book, ta, tb, sa.action, sb.action)
        else:
            result = transaction_order(book, ta, tb)
        if result:
            return result
        for x, y in ((sa.memo, sb.memo), (sa.action, sb.action), (sa.reconciled, sb.reconciled),
                     (sa.quantity, sb.quantity), (sa.value, sb.value),
                     (sa.reconcile_date or 0, sb.reconcile_date or 0), (sa.guid, sb.guid)):
            result = _cmp(x, y)
            if result:
                return result
        return 0
    return functools.cmp_to_key(compare)


def account_splits(book: Book) -> dict[str, list[tuple[Transaction, Any]]]:
    """Each account's splits in register order (xaccSplitOrder)."""
    by_account: dict[str, list] = {guid: [] for guid in book.accounts}
    for transaction in book.transactions:
        for split in transaction.splits:
            if split.account in by_account:
                by_account[split.account].append((transaction, split))
    key = _split_key(book)
    for entries in by_account.values():
        entries.sort(key=key)
    return by_account


def running_balances(entries, until: date | None = None):
    """xaccAccountRecomputeBalance: balance, cleared and reconciled balances, and the balance after
    each split. A stock split adds its amount unless the balance before or after it is zero."""
    balance = cleared = reconciled = Fraction(0)
    after = []
    for transaction, split in entries:
        if until is not None:
            day = posted_day(transaction)
            if day is not None and day > until:
                after.append(None)
                continue
        amount_ = split.quantity
        if split.stock_split:
            if balance == 0 or balance + amount_ == 0:
                after.append(balance)
                continue
        balance += amount_
        if split.reconciled != "n":
            cleared += amount_
        if split.reconciled in ("y", "f"):
            reconciled += amount_
        after.append(balance)
    return balance, cleared, reconciled, after


# --- Prices, as gnc-pricedb.cpp converts balances ------------------------------------------------

class Prices:
    """Latest-price conversion (gnc_pricedb_convert_balance_latest_price)."""

    def __init__(self, book: Book, now: int):
        self.book, self.now = book, now
        self.by_pair: dict[frozenset, list] = {}
        self.by_commodity: dict[tuple[str, str], list] = {}
        for price in book.prices:
            if price.commodity is None or price.currency is None or price.time is None:
                continue
            self.by_pair.setdefault(frozenset((price.commodity, price.currency)), []).append(price)
            self.by_commodity.setdefault(price.commodity, []).append(price)
            if price.currency != price.commodity:
                self.by_commodity.setdefault(price.currency, []).append(price)
        order = lambda p: (-p.time, p.guid)  # compare_prices_by_date: newest first, then GUID
        for prices in list(self.by_pair.values()) + list(self.by_commodity.values()):
            prices.sort(key=order)

    def direct(self, source, target) -> Fraction:
        prices = self.by_pair.get(frozenset((source, target)))
        if not prices:
            return Fraction(0)
        price = prices[0]  # gnc_pricedb_lookup_latest: newest, whatever its date
        if price.value == 0:
            return Fraction(0)
        return price.value if price.commodity == source else 1 / price.value

    def latest_any(self, target):
        """gnc_pricedb_lookup_latest_any_currency: for each other commodity, the newest price not
        after now (latest_before)."""
        found, others = [], set()
        for price in self.by_commodity.get(target, []):
            if price.time > self.now:
                continue
            other = price.currency if price.commodity == target else price.commodity
            if other in others:
                continue
            others.add(other)
            found.append(price)
        return found

    def indirect(self, source, target) -> Fraction:
        from_prices = self.latest_any(source)
        to_prices = self.latest_any(target) if from_prices else []
        for p1 in from_prices:
            for p2 in to_prices:
                f_com, f_cur, t_com, t_cur = p1.commodity, p1.currency, p2.commodity, p2.currency
                if ((t_com in (f_com, f_cur) and t_com not in (source, target))
                        or (t_cur in (f_com, f_cur) and t_cur not in (source, target))):
                    return self._convert(source, target, p1, p2)
        return Fraction(0)

    @staticmethod
    def _convert(source, target, p1, p2) -> Fraction:
        """convert_price (gnc-pricedb.cpp)."""
        if p1.value == 0 or p2.value == 0:
            return Fraction(0)
        if (p1.commodity == source and p2.commodity == target) or (p1.currency == source and p2.currency == target):
            price = p2.value / p1.value
            return price if p1.currency == source else 1 / price
        price = p1.value * p2.value
        return 1 / price if p1.currency == source else price

    def rate(self, source, target) -> Fraction:
        if source == target:
            return Fraction(1)
        price = self.direct(source, target)
        if price == 0:
            price = self.indirect(source, target)
        return price

    def convert(self, value: Fraction, source, target) -> tuple[Fraction, bool]:
        """convert_amount_at_date: rounded to the target's fraction; no price gives zero, as in GnuCash."""
        if value == 0 or source == target:
            return value, True
        rate = self.rate(source, target)
        if rate == 0:
            return Fraction(0), False
        return round_to(value * rate, self.book.fraction(target), half_up=False), True


# --- Tool results --------------------------------------------------------------------------------

def _book_summary(book_id: str, path: Path, book: Book) -> dict[str, Any]:
    days = [d for d in (posted_day(t) for t in book.transactions) if d is not None]
    used = {a.commodity for a in book.accounts.values() if a.commodity and a.type != "ROOT"}
    currencies = sorted(commodity_label(book, k) for k in used if k[0] == "CURRENCY")
    others = sorted(commodity_label(book, k) for k in used if k[0] != "CURRENCY")
    summary: dict[str, Any] = {
        "book": book_id,
        "path": str(path),
        "format": {"xml": "XML", "xml-gzip": "XML (compressed)", "sqlite": "SQLite"}[book.format],
        "accounts": sum(1 for a in book.accounts.values() if a.type != "ROOT"),
        "transactions": len(book.transactions),
        "first_date": min(days).isoformat() if days else None,
        "last_date": max(days).isoformat() if days else None,
        "currencies": currencies,
        "securities": others,
        "prices": len(book.prices),
    }
    mtime = books.file_mtime(path)
    if mtime is not None:
        summary["saved"] = datetime.fromtimestamp(mtime).isoformat(timespec="seconds")
    if book.open_in_gnucash:
        summary["open_in_gnucash"] = True
    return summary


def list_books(library: Library) -> dict[str, Any]:
    results, problems = [], list(library.problems)
    deadline = time.monotonic() + SEARCH_SECONDS
    for book_id, path in library.files.items():
        try:
            results.append(_book_summary(book_id, path, library.open(book_id, deadline)))
        except LookupFailed as exc:
            problems.append(str(exc))
    payload: dict[str, Any] = {"books": results}
    if problems:
        payload["problems"] = problems
    return payload


def _sign_note(reversal: str) -> str:
    return {
        "credit": "As GnuCash shows them by default, balances of Income, Liability, Payable, Equity and "
                  "Credit Card accounts have their sign reversed (a positive income or debt).",
        "income_expense": "Balances of Income and Expense accounts have their sign reversed.",
        "none": "Balances are debits positive, credits negative, for every account.",
    }[reversal]


def accounts(library: Library, book_id: str | None, name: str | None, as_of: str | None,
             include_hidden: bool, limit: int, offset: int) -> dict[str, Any]:
    book_id = library.pick(book_id)
    until = parse_date(as_of, "as_of")
    book = library.open(book_id, time.monotonic() + SEARCH_SECONDS)
    splits = account_splits(book)
    prices = Prices(book, int(time.time()))
    flip = REVERSED[library.reversal]
    root = book.accounts[book.root]

    own: dict[str, tuple] = {}
    for guid, entries in splits.items():
        own[guid] = running_balances(entries, until)[:3]

    rows = []

    def walk(account: Account, depth: int):
        for child in account.children:
            rows.append((child, depth))
            walk(child, depth + 1)
    walk(root, 0)

    needle = _fold(name) if name else None
    shown = [(a, d) for a, d in rows
             if (include_hidden or not a.hidden) and (needle is None or needle in _fold(a.full_name))]
    page = shown[offset: offset + limit]
    results = []
    for account, depth in page:
        sign = -1 if account.type in flip else 1
        fraction = book.account_scu(account)
        balance, cleared, reconciled = own[account.guid]
        target = account.commodity
        total = balance
        by_commodity: dict[tuple[str, str] | None, Fraction] = {target: balance}
        missing = set()
        descendants = list(_descendants(account))
        target_fraction = book.fraction(target) if target else 100
        for child in descendants:
            child_balance = own[child.guid][0]
            by_commodity[child.commodity] = by_commodity.get(child.commodity, Fraction(0)) + child_balance
            if target is None:
                continue
            converted, ok = prices.convert(child_balance, child.commodity, target)
            if not ok:
                missing.add(commodity_label(book, child.commodity))
            # xaccAccountBalanceHelper adds at the currency's fraction, rounding half up
            total = round_to(total + converted, target_fraction, half_up=True)
        row: dict[str, Any] = {
            "account": account.full_name,
            "depth": depth,
            "type": account.type,
            "commodity": commodity_label(book, account.commodity),
            "balance": amount(sign * balance, fraction),
            "total": amount(sign * total, fraction),
        }
        if cleared != balance:
            row["cleared"] = amount(sign * cleared, fraction)
        if reconciled != balance:
            row["reconciled"] = amount(sign * reconciled, fraction)
        other_commodities = {k: v for k, v in by_commodity.items() if k != target and v != 0}
        if other_commodities:
            row["total_by_commodity"] = {
                commodity_label(book, k): amount(sign * v, book.fraction(k)) for k, v in
                sorted(other_commodities.items(), key=lambda kv: commodity_label(book, kv[0]) or "")}
            row["total_by_commodity"][commodity_label(book, target)] = amount(sign * by_commodity[target], fraction)
        if missing:
            row["no_price_for"] = sorted(m for m in missing if m)
        for key in ("code", "description", "notes"):
            if getattr(account, key):
                row[key] = getattr(account, key)
        if account.placeholder:
            row["placeholder"] = True
        if account.hidden:
            row["hidden"] = True
        results.append(row)

    payload: dict[str, Any] = {
        "book": book_id,
        "as_of": until.isoformat() if until else None,
        "total_accounts": len(shown),
        "accounts": results,
        "signs": _sign_note(library.reversal),
        "totals": "total includes subaccounts, converted to the account's commodity at the latest price "
                  "in the book's price database, as GnuCash's Total column does; total_by_commodity lists "
                  "the unconverted parts.",
    }
    if offset + limit < len(shown):
        payload["next_offset"] = offset + limit
    used = {a.commodity for a, _ in page if a.commodity} | {
        c.commodity for a, _ in page for c in _descendants(a) if c.commodity}
    latest = _latest_prices(book, used)
    if latest:
        payload["latest_prices"] = latest
    if library.problems:
        payload["problems"] = library.problems
    return payload


def _descendants(account: Account):
    for child in account.children:
        yield child
        yield from _descendants(child)


def _latest_prices(book: Book, used: set) -> list[dict[str, Any]]:
    newest: dict[tuple, Any] = {}
    for price in book.prices:
        if price.time is None or price.commodity not in used and price.currency not in used:
            continue
        pair = (price.commodity, price.currency)
        if pair not in newest or (price.time, price.guid) > (newest[pair].time, newest[pair].guid):
            newest[pair] = price
    rows = []
    for (commodity, currency), price in sorted(newest.items(), key=lambda kv: (commodity_label(book, kv[0][0]) or "",
                                                                                commodity_label(book, kv[0][1]) or "")):
        rows.append({"commodity": commodity_label(book, commodity), "currency": commodity_label(book, currency),
                     "price": price_text(price.value), "date": local_date(price.time).isoformat()
                     if local_date(price.time) else None, "source": price.source})
    return rows[:50]


def _find_account(book: Book, name: str) -> Account:
    wanted = name.strip().strip(":")
    exact = [a for a in book.accounts.values() if a.full_name == wanted]
    if exact:
        return exact[0]
    folded = _fold(wanted)
    same = [a for a in book.accounts.values() if _fold(a.full_name) == folded]
    if len(same) == 1:
        return same[0]
    ends = [a for a in book.accounts.values() if _fold(a.full_name).endswith(":" + folded) or _fold(a.name) == folded]
    if len(ends) == 1:
        return ends[0]
    if ends:
        raise LookupFailed(f"account {name!r} is ambiguous: " + ", ".join(sorted(a.full_name for a in ends)[:10]))
    raise LookupFailed(f"no account {name!r} in this book; gnucash_accounts lists them")


def transactions(library: Library, book_id: str | None, account_name: str | None, subaccounts: bool,
                 start: str | None, end: str | None, query: str | None, newest_first: bool,
                 limit: int, offset: int) -> dict[str, Any]:
    book_id = library.pick(book_id)
    first, last = parse_date(start, "from"), parse_date(end, "to")
    book = library.open(book_id, time.monotonic() + SEARCH_SECONDS)
    flip = REVERSED[library.reversal]
    words = _fold(query).split() if query else []

    account = _find_account(book, account_name) if account_name else None
    scope = None
    if account is not None:
        scope = {account.guid} | ({a.guid for a in _descendants(account)} if subaccounts else set())

    running: dict[str, Fraction] = {}
    if account is not None and not subaccounts:
        entries = account_splits(book)[account.guid]
        after = running_balances(entries)[3]
        for (transaction, _), balance in zip(entries, after):
            if balance is not None:
                running[transaction.guid] = balance  # the last split of the transaction wins
        ordered = []
        seen = set()
        for transaction, _ in entries:
            if transaction.guid not in seen:
                seen.add(transaction.guid)
                ordered.append(transaction)
    else:
        ordered = sorted(book.transactions, key=functools.cmp_to_key(lambda a, b: transaction_order(book, a, b)))
        if scope is not None:
            ordered = [t for t in ordered if any(s.account in scope for s in t.splits)]

    def matches(transaction: Transaction) -> bool:
        day = posted_day(transaction)
        if first and (day is None or day < first):
            return False
        if last and (day is None or day > last):
            return False
        if words:
            text = " ".join([transaction.description, transaction.num, transaction.notes] +
                            [s.memo + " " + s.action for s in transaction.splits])
            folded = _fold(text)
            if not all(word in folded for word in words):
                return False
        return True

    found = [t for t in ordered if matches(t)]
    if newest_first:
        found.reverse()
    page = found[offset: offset + limit]
    results = [_transaction_row(book, t, account, scope, running, flip) for t in page]
    payload: dict[str, Any] = {
        "book": book_id,
        "account": account.full_name if account else None,
        "total": len(found),
        "transactions": results,
        "signs": _sign_note(library.reversal) + " Split amounts are as entered: debits positive.",
    }
    if offset + limit < len(found):
        payload["next_offset"] = offset + limit
    if library.problems:
        payload["problems"] = library.problems
    return payload


def _transaction_row(book: Book, transaction: Transaction, account: Account | None, scope, running, flip):
    currency_fraction = book.fraction(transaction.currency)
    day = posted_day(transaction)
    row: dict[str, Any] = {"date": day.isoformat() if day else None}
    if transaction.num:
        row["num"] = transaction.num
    row["description"] = transaction.description
    if transaction.notes:
        row["notes"] = transaction.notes
    row["currency"] = commodity_label(book, transaction.currency)
    if transaction.void_reason:
        row["voided"] = transaction.void_reason
    splits = []
    for split in transaction.splits:
        target = book.accounts.get(split.account)
        if target is None:
            continue
        fraction = book.account_scu(target)
        entry: dict[str, Any] = {"account": target.full_name, "amount": amount(split.quantity, fraction)}
        if target.commodity != transaction.currency:
            entry["value"] = amount(split.value, currency_fraction)
            entry["commodity"] = commodity_label(book, target.commodity)
        if split.memo:
            entry["memo"] = split.memo
        if split.action:
            entry["action"] = split.action
        entry["reconciled"] = RECONCILED.get(split.reconciled, split.reconciled)
        splits.append(entry)
    row["splits"] = splits
    imbalance = sum((s.value for s in transaction.splits), Fraction(0))
    if imbalance != 0:
        row["unbalanced_by"] = amount(imbalance, currency_fraction)
    if account is not None and scope is not None:
        own = [s for s in transaction.splits if s.account in scope]
        if len(scope) == 1:
            sign = -1 if account.type in flip else 1
            fraction = book.account_scu(account)
            row["amount"] = amount(sign * sum((s.quantity for s in own), Fraction(0)), fraction)
            if transaction.guid in running:
                row["balance"] = amount(sign * running[transaction.guid], fraction)
    return row
