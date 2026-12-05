"""Reading GnuCash books: the XML file format (plain or gzip) and the SQLite format.

Both are read into the same small model. The rules follow GnuCash's own code (``libgnucash``):
element and column names from ``backend/xml`` and ``backend/sql``, dates as ``GncDateTime``
parses them, flags as the engine's key-value slots hold them. Scheduled-transaction templates
are not part of the book's accounts and are left out, as GnuCash leaves them out of balances.
"""
from __future__ import annotations

import gzip
import os
import re
import sqlite3
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any
from xml.parsers import expat

MAX_BOOK_BYTES = 512 * 1024 * 1024  # uncompressed XML, or the SQLite file
READ_CHUNK = 1024 * 1024

# ISO 4217 minor units that are not 1/100, from GnuCash's iso-4217-currencies.xml. An XML book does
# not store a currency's fraction: GnuCash takes it from that table.
CURRENCY_FRACTIONS = {
    "AFN": 1, "BHD": 1000, "BYB": 1, "CLF": 10000, "CLP": 1, "DJF": 1, "IQD": 1000, "IRR": 1,
    "ITL": 1, "JOD": 1000, "JPY": 1, "KMF": 1, "KRW": 1, "KWD": 1000, "LYD": 1000, "MGA": 5,
    "MGF": 500, "OMR": 1000, "TJR": 1, "TND": 1000, "VND": 1, "VUV": 1, "XAG": 1000000,
    "XAU": 1000000, "XDR": 1, "XPD": 1000000, "XPT": 1000000, "XSU": 1, "XTS": 1000000,
    "XXX": 1000000,
}


class BookError(Exception):
    """A book that cannot be read; the message says why."""


@dataclass
class Commodity:
    space: str
    mnemonic: str
    fullname: str = ""
    fraction: int = 0

    @property
    def key(self) -> tuple[str, str]:
        return (self.space, self.mnemonic)

    @property
    def is_currency(self) -> bool:
        return self.space == "CURRENCY"


@dataclass
class Account:
    guid: str
    name: str
    type: str
    commodity: tuple[str, str] | None
    commodity_scu: int
    non_standard_scu: bool
    parent: str | None
    code: str = ""
    description: str = ""
    notes: str = ""
    hidden: bool = False
    placeholder: bool = False
    children: list["Account"] = field(default_factory=list)
    full_name: str = ""


@dataclass
class Split:
    guid: str
    account: str
    memo: str
    action: str
    reconciled: str
    reconcile_date: int | None
    value: Fraction
    quantity: Fraction
    stock_split: bool = False


@dataclass
class Transaction:
    guid: str
    currency: tuple[str, str] | None
    num: str
    posted: int | None
    entered: int | None
    description: str
    notes: str = ""
    void_reason: str = ""
    closing: bool = False
    splits: list[Split] = field(default_factory=list)
    posted_date: date | None = None  # the date-posted slot: the day the user entered


@dataclass
class Price:
    guid: str
    commodity: tuple[str, str]
    currency: tuple[str, str]
    time: int | None
    source: str
    type: str
    value: Fraction


@dataclass
class Book:
    path: Path
    format: str
    commodities: dict[tuple[str, str], Commodity] = field(default_factory=dict)
    accounts: dict[str, Account] = field(default_factory=dict)
    root: str | None = None
    transactions: list[Transaction] = field(default_factory=list)
    prices: list[Price] = field(default_factory=list)
    split_action_for_num: bool = False
    open_in_gnucash: bool = False

    def commodity(self, key: tuple[str, str] | None) -> Commodity | None:
        if key is None:
            return None
        found = self.commodities.get(key)
        if found is None:
            found = Commodity(key[0], key[1], fraction=_default_fraction(key))
            self.commodities[key] = found
        return found

    def fraction(self, key: tuple[str, str] | None) -> int:
        commodity = self.commodity(key)
        return commodity.fraction if commodity and commodity.fraction > 0 else 100

    def account_scu(self, account: Account) -> int:
        """``xaccAccountGetCommoditySCU``: the account's own SCU if non-standard, else the commodity's."""
        if account.non_standard_scu or account.commodity is None:
            return account.commodity_scu or self.fraction(account.commodity)
        return self.fraction(account.commodity)


def _default_fraction(key: tuple[str, str]) -> int:
    if key[0] == "CURRENCY":
        return CURRENCY_FRACTIONS.get(key[1], 100)
    return 0


def _space(space: str) -> str:
    # GnuCash reads the legacy namespace name ISO4217 as CURRENCY (gnc-commodity.cpp).
    return "CURRENCY" if space == "ISO4217" else space


# --- Values --------------------------------------------------------------------------------------

_NUMERIC = re.compile(r"\s*(-?\d+)\s*(?:/\s*(\d+))?\s*$")


def numeric(text: str | None) -> Fraction:
    """A GnuCash numeric as stored: ``num/denom`` (or a plain integer)."""
    match = _NUMERIC.match(text or "")
    if not match:
        raise BookError(f"not a GnuCash number: {text!r}")
    denom = int(match.group(2) or 1)
    if denom == 0:
        return Fraction(0)  # GnuCash treats x/0 as an error value; it contributes nothing here
    return Fraction(int(match.group(1)), denom)


_DELIM_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})(?:\.(\d{0,9}))?\s*([+-]\d{2}(?::?\d{2})?)?$")
_NON_DELIM = re.compile(r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(?:\.(\d{0,9}))?\s*([+-]\d{2}\s*(?::?\d{2})?)?$")


def parse_time(text: str | None) -> int | None:
    """Seconds since the epoch, as ``GncDateTime(const char*)`` parses dates (gnc-datetime.cpp):
    ``YYYY-MM-DD HH:MM:SS[.f] [+-HH[:]MM]`` or ``YYYYMMDDHHMMSS``, UTC when there is no offset.
    An offset under an hour is taken as UTC (GnuCash bug 767824)."""
    if not text:
        return None
    text = text.strip()
    match = _DELIM_ISO.match(text) or _NON_DELIM.match(text)
    if not match:
        return None
    try:
        moment = datetime(*(int(match.group(i)) for i in range(1, 7)), tzinfo=timezone.utc)
    except ValueError:
        return None
    offset = 0
    zone = match.group(8)
    if zone:
        digits = re.sub(r"[\s:]", "", zone)
        sign = -1 if digits[0] == "-" else 1
        hours = int(digits[1:3])
        minutes = int(digits[3:5]) if len(digits) >= 5 else 0
        offset = sign * (hours * 3600 + minutes * 60)
        if offset != 0 and abs(offset) < 3600:
            offset = 0
    return int((moment - timedelta(seconds=offset)).timestamp())


# --- Opening files -------------------------------------------------------------------------------

def sniff(path: Path) -> str:
    try:
        with open(path, "rb") as handle:
            head = handle.read(16)
    except OSError as exc:
        raise BookError(f"{path}: {exc.strerror or exc}") from None
    if head.startswith(b"\x1f\x8b"):
        return "xml-gzip"
    if head.startswith(b"SQLite format 3\x00"):
        return "sqlite"
    stripped = head.lstrip(b"\xef\xbb\xbf \t\r\n")
    if stripped.startswith(b"<"):
        return "xml"
    raise BookError(f"{path}: not a GnuCash book (neither XML nor SQLite)")


def read_book(path: Path, deadline: float | None = None) -> Book:
    kind = sniff(path)
    if kind == "sqlite":
        book = _read_sqlite(path)
    else:
        book = _read_xml(path, kind, deadline)
        book.open_in_gnucash = Path(str(path) + ".LCK").exists()
    _link(book)
    return book


def _tree_order(account: Account):
    """The Accounts page's default order: by name as the locale collates it (here: case and accents
    ignored first), then xaccAccountOrder (code, then name, then GUID)."""
    folded = unicodedata.normalize("NFKD", account.name.casefold())
    plain = "".join(c for c in folded if not unicodedata.combining(c))
    return (plain, account.name, account.code, account.guid)


def _link(book: Book) -> None:
    for account in book.accounts.values():
        account.children = []
    for account in book.accounts.values():
        parent = book.accounts.get(account.parent) if account.parent else None
        if parent is not None:
            parent.children.append(account)
    if book.root is None:
        roots = [a for a in book.accounts.values() if a.type == "ROOT"]
        if roots:
            book.root = roots[0].guid
    for account in book.accounts.values():
        account.children.sort(key=_tree_order)
    root = book.accounts.get(book.root) if book.root else None
    if root is None:
        raise BookError(f"{book.path}: the book has no root account")

    def name(account: Account, prefix: str):
        for child in account.children:
            child.full_name = f"{prefix}{child.name}"
            name(child, child.full_name + ":")
    name(root, "")


# --- XML -----------------------------------------------------------------------------------------

class _Node:
    __slots__ = ("tag", "attrs", "children", "text")

    def __init__(self, tag: str, attrs: dict[str, str]):
        self.tag, self.attrs, self.children, self.text = tag, attrs, [], []

    def child(self, tag: str) -> "_Node | None":
        for node in self.children:
            if node.tag == tag:
                return node
        return None

    def value(self, tag: str, default: str = "") -> str:
        node = self.child(tag)
        return node.string() if node is not None else default

    def string(self) -> str:
        return "".join(self.text)


_RECORDS = {"gnc:commodity", "gnc:account", "gnc:transaction", "book:slots", "book:id", "price"}
_CONTAINERS = {"gnc-v2", "gnc:book", "gnc:pricedb"}


class _XmlBook:
    """Streams a GnuCash XML file with expat, keeping one top-level record at a time.

    Names are matched as written (``act:name``), as GnuCash's own parser does. A document type
    declaration is refused, so entity tricks cannot blow up the parse."""

    def __init__(self, book: Book, deadline: float | None):
        self.book, self.deadline = book, deadline
        self.stack: list[str] = []
        self.current: list[_Node] = []
        self.skip_depth = 0

    def start(self, tag: str, attrs: dict[str, str]):
        self.stack.append(tag)
        if len(self.stack) == 1 and tag != "gnc-v2":
            if tag == "gnc":
                raise BookError(f"{self.book.path}: a GnuCash 1.x XML file; open and save it with GnuCash 2 "
                                "or later to read it")
            raise BookError(f"{self.book.path}: XML, but not a GnuCash book (its root element is <{tag}>)")
        if self.skip_depth:
            self.skip_depth += 1
            return
        if self.current:
            node = _Node(tag, attrs)
            self.current[-1].children.append(node)
            self.current.append(node)
            return
        parent = self.stack[-2] if len(self.stack) > 1 else None
        if parent in _CONTAINERS and tag not in _RECORDS and tag not in _CONTAINERS:
            self.skip_depth = 1  # template transactions, scheduled transactions, budgets, business objects
            return
        if tag in _RECORDS and (parent in _CONTAINERS):
            self.current.append(_Node(tag, attrs))

    def end(self, tag: str):
        self.stack.pop()
        if self.skip_depth:
            self.skip_depth -= 1
            return
        if not self.current:
            return
        node = self.current.pop()
        if not self.current:
            self.record(node)

    def data(self, text: str):
        if self.current and not self.skip_depth:
            self.current[-1].text.append(text)

    def record(self, node: _Node):
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise BookError(f"{self.book.path}: reading took too long")
        handler = {
            "gnc:commodity": self.commodity,
            "gnc:account": self.account,
            "gnc:transaction": self.transaction,
            "price": self.price,
            "book:slots": self.book_slots,
        }.get(node.tag)
        if handler:
            handler(node)

    @staticmethod
    def commodity_ref(node: _Node | None) -> tuple[str, str] | None:
        if node is None:
            return None
        return (_space(node.value("cmdty:space").strip()), node.value("cmdty:id").strip())

    def commodity(self, node: _Node):
        key = self.commodity_ref(node)
        if key is None or key[0] == "template":
            return
        fraction = node.value("cmdty:fraction").strip()
        self.book.commodities[key] = Commodity(
            key[0], key[1], node.value("cmdty:name"),
            int(fraction) if fraction.lstrip("-").isdigit() else _default_fraction(key))

    def account(self, node: _Node):
        slots = _slots(node.child("act:slots"))
        commodity = self.commodity_ref(node.child("act:commodity"))
        scu = node.value("act:commodity-scu").strip()
        parent = node.child("act:parent")
        hidden = _kvp_bool(slots.get("hidden")) or _xml_bool(node.child("act:hidden"))
        placeholder = _kvp_bool(slots.get("placeholder")) or _xml_bool(node.child("act:placeholder"))
        account = Account(
            guid=node.value("act:id").strip(), name=node.value("act:name"), type=node.value("act:type").strip(),
            commodity=commodity, commodity_scu=int(scu) if scu.isdigit() else 0,
            non_standard_scu=node.child("act:non-standard-scu") is not None,
            parent=parent.string().strip() if parent is not None else None,
            code=node.value("act:code"), description=node.value("act:description"),
            notes=_kvp_str(slots.get("notes")), hidden=hidden, placeholder=placeholder)
        self.book.accounts[account.guid] = account
        if account.type == "ROOT" and account.parent is None and self.book.root is None:
            self.book.root = account.guid

    def transaction(self, node: _Node):
        slots = _slots(node.child("trn:slots"))
        splits = []
        holder = node.child("trn:splits")
        for item in holder.children if holder is not None else []:
            if item.tag != "trn:split":
                continue
            split_slots = _slots(item.child("split:slots"))
            reconciled = item.value("split:reconciled-state").strip() or "n"
            splits.append(Split(
                guid=item.value("split:id").strip(), account=item.value("split:account").strip(),
                memo=item.value("split:memo"), action=item.value("split:action"),
                reconciled=reconciled[0], reconcile_date=_ts(item.child("split:reconcile-date")),
                value=numeric(item.value("split:value", "0/1")), quantity=numeric(item.value("split:quantity", "0/1")),
                stock_split=_kvp_str(split_slots.get("split-type")) == "stock-split"))
        self.book.transactions.append(Transaction(
            guid=node.value("trn:id").strip(), currency=self.commodity_ref(node.child("trn:currency")),
            num=node.value("trn:num"), posted=_ts(node.child("trn:date-posted")),
            entered=_ts(node.child("trn:date-entered")), description=node.value("trn:description"),
            notes=_kvp_str(slots.get("notes")), void_reason=_kvp_str(slots.get("void-reason")),
            closing=_kvp_int(slots.get("book_closing")) != 0, splits=splits,
            posted_date=_kvp_date(slots.get("date-posted"))))

    def price(self, node: _Node):
        if "gnc:pricedb" not in self.stack:
            return
        self.book.prices.append(Price(
            guid=node.value("price:id").strip(), commodity=self.commodity_ref(node.child("price:commodity")),
            currency=self.commodity_ref(node.child("price:currency")), time=_ts(node.child("price:time")),
            source=node.value("price:source"), type=node.value("price:type"),
            value=numeric(node.value("price:value", "0/1"))))

    def book_slots(self, node: _Node):
        options = _slots(node).get("options")
        if isinstance(options, dict):
            accounts = options.get("Accounts")
            if isinstance(accounts, dict):
                self.book.split_action_for_num = _kvp_str(accounts.get("Use Split Action Field for Number")) == "t"


def _ts(node: _Node | None) -> int | None:
    if node is None:
        return None
    dates = [child for child in node.children if child.tag == "ts:date"]
    if len(dates) != 1:
        return None
    return parse_time(dates[0].string())


def _xml_bool(node: _Node | None) -> bool:
    return node is not None and node.string().strip()[:4].lower() == "true"


def _slots(node: _Node | None) -> dict[str, Any]:
    """A slots element as a dict; frames nest."""
    found: dict[str, Any] = {}
    if node is None:
        return found
    for slot in node.children:
        if slot.tag != "slot":
            continue
        key = slot.value("slot:key")
        value = slot.child("slot:value")
        if value is None:
            continue
        kind = value.attrs.get("type", "string")
        if kind == "frame":
            found[key] = _slots(value)
        elif kind in ("integer", "int64"):
            try:
                found[key] = int(value.string().strip())
            except ValueError:
                pass
        elif kind in ("string", "guid"):
            found[key] = value.string()
        elif kind == "gdate":
            found[key] = gdate(value.value("gdate"))
        elif kind == "timespec":
            found[key] = _ts(value)
        else:
            found[key] = value.string()
    return found


def gdate(text: str | None) -> date | None:
    """A date slot: ``YYYY-MM-DD`` in XML, ``YYYYMMDD`` in SQL."""
    digits = (text or "").strip().replace("-", "")
    if len(digits) != 8 or not digits.isdigit():
        return None
    try:
        return date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
    except ValueError:
        return None


def _kvp_date(value: Any) -> date | None:
    return value if isinstance(value, date) else None


def _kvp_str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _kvp_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _kvp_bool(value: Any) -> bool:
    """``get_kvp_boolean_path``: an integer other than 0, or the string ``true``."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value != 0
    return value == "true"


def _refuse_doctype(*args):
    raise BookError("the file declares a document type, which GnuCash books do not")


def _read_xml(path: Path, kind: str, deadline: float | None) -> Book:
    book = Book(path=path, format=kind)
    reader = _XmlBook(book, deadline)
    parser = expat.ParserCreate()
    parser.StartElementHandler = reader.start
    parser.EndElementHandler = reader.end
    parser.CharacterDataHandler = reader.data
    parser.StartDoctypeDeclHandler = _refuse_doctype
    parser.EntityDeclHandler = _refuse_doctype
    parser.buffer_text = True
    opener = gzip.open if kind == "xml-gzip" else open
    total = 0
    try:
        with opener(path, "rb") as handle:
            while True:
                chunk = handle.read(READ_CHUNK)
                total += len(chunk)
                if total > MAX_BOOK_BYTES:
                    raise BookError(f"{path}: larger than {MAX_BOOK_BYTES // (1024 * 1024)} MB unpacked, not read")
                parser.Parse(chunk, not chunk)
                if not chunk:
                    break
    except expat.ExpatError as exc:
        raise BookError(f"{path}: not valid XML ({exc})") from None
    except (OSError, EOFError, gzip.BadGzipFile) as exc:
        raise BookError(f"{path}: {getattr(exc, 'strerror', None) or exc}") from None
    if not book.accounts:
        raise BookError(f"{path}: no GnuCash accounts in this XML file")
    return book


# --- SQLite --------------------------------------------------------------------------------------

def _sqlite_uri(path: Path) -> str:
    """Read-only, and never writing: a WAL-mode file is opened immutable (only when its log is empty)."""
    with open(path, "rb") as handle:
        header = handle.read(100)
    wal = len(header) >= 20 and header[18] == 2 and header[19] == 2
    for suffix in ("-wal", "-journal"):
        log = Path(str(path) + suffix)
        if log.exists() and log.stat().st_size > 0:
            raise BookError(f"{path}: GnuCash is writing this book right now ({log.name} is not empty); try again")
    quoted = path.resolve().as_posix().replace("?", "%3f").replace("#", "%23")
    return f"file:{quoted}?mode=ro" + ("&immutable=1" if wal else "")


def _read_sqlite(path: Path) -> Book:
    if path.stat().st_size > MAX_BOOK_BYTES:
        raise BookError(f"{path}: larger than {MAX_BOOK_BYTES // (1024 * 1024)} MB, not read")
    book = Book(path=path, format="sqlite")
    try:
        connection = sqlite3.connect(_sqlite_uri(path), uri=True)
    except sqlite3.Error as exc:
        raise BookError(f"{path}: {exc}") from None
    try:
        connection.execute("PRAGMA query_only = ON")
        _load_sqlite(connection, book)
    except sqlite3.DatabaseError as exc:
        raise BookError(f"{path}: not a readable GnuCash database ({exc})") from None
    finally:
        connection.close()
    return book


def _sql_slots(connection: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Slots by object GUID, keyed by their full path (``options/Accounts/...``). A frame is a row of
    type 9 whose ``guid_val`` holds the frame's own rows (gnc-slots-sql.cpp); they are folded in."""
    rows_by_guid: dict[str, list[tuple]] = {}
    for row in connection.execute(
            "SELECT obj_guid, name, slot_type, int64_val, string_val, timespec_val, guid_val, gdate_val FROM slots"):
        rows_by_guid.setdefault(row[0], []).append(row)

    def flatten(guid: str, seen: set[str]) -> dict[str, Any]:
        found: dict[str, Any] = {}
        for _, name, kind, int64_val, string_val, timespec_val, guid_val, gdate_val in rows_by_guid.get(guid, []):
            if kind == 9:
                if guid_val and guid_val not in seen:
                    found.update(flatten(guid_val, seen | {guid_val}))
            elif kind == 1:
                found[name] = int64_val
            elif kind in (4, 5):
                found[name] = string_val if kind == 4 else guid_val
            elif kind == 6:
                found[name] = parse_time(timespec_val)
            elif kind == 10:
                found[name] = gdate(gdate_val)
        return found

    class Slots(dict):
        def __missing__(self, guid):
            value = flatten(guid, {guid})
            self[guid] = value
            return value

        def get(self, guid, default=None):
            return self[guid] if guid in rows_by_guid else (default if default is not None else {})
    return Slots()


def _load_sqlite(connection: sqlite3.Connection, book: Book) -> None:
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing = {"books", "accounts", "transactions", "splits", "commodities"} - tables
    if missing:
        raise BookError(f"{book.path}: not a GnuCash database (no {', '.join(sorted(missing))} table)")
    slots = _sql_slots(connection) if "slots" in tables else {}
    by_guid: dict[str, tuple[str, str]] = {}
    for guid, space, mnemonic, fullname, fraction in connection.execute(
            "SELECT guid, namespace, mnemonic, fullname, fraction FROM commodities"):
        key = (_space(space), mnemonic)
        by_guid[guid] = key
        if key[0] != "template":
            book.commodities[key] = Commodity(key[0], key[1], fullname or "", int(fraction or 0))
    root, template_root = connection.execute("SELECT root_account_guid, root_template_guid FROM books").fetchone()
    book.root = root
    rows = connection.execute(
        "SELECT guid, name, account_type, commodity_guid, commodity_scu, non_std_scu, parent_guid, code,"
        " description, hidden, placeholder FROM accounts")
    accounts = {}
    for guid, name, kind, commodity, scu, non_std, parent, code, description, hidden, placeholder in rows:
        own = slots.get(guid, {})
        accounts[guid] = Account(
            guid=guid, name=name or "", type=kind, commodity=by_guid.get(commodity), commodity_scu=int(scu or 0),
            non_standard_scu=bool(non_std), parent=parent, code=code or "", description=description or "",
            notes=_kvp_str(own.get("notes")), hidden=bool(hidden), placeholder=bool(placeholder))
    templates = {template_root}
    changed = True
    while changed:  # every account under the template root holds scheduled-transaction templates
        changed = False
        for account in accounts.values():
            if account.parent in templates and account.guid not in templates:
                templates.add(account.guid)
                changed = True
    book.accounts = {guid: a for guid, a in accounts.items() if guid not in templates}
    options = slots.get(_book_guid(connection), {})
    book.split_action_for_num = _kvp_str(options.get("options/Accounts/Use Split Action Field for Number")) == "t"
    splits: dict[str, list[Split]] = {}
    for (guid, tx, account, memo, action, state, rdate, vnum, vden, qnum, qden) in connection.execute(
            "SELECT guid, tx_guid, account_guid, memo, action, reconcile_state, reconcile_date, value_num,"
            " value_denom, quantity_num, quantity_denom FROM splits"):
        splits.setdefault(tx, []).append(Split(
            guid=guid, account=account, memo=memo or "", action=action or "", reconciled=(state or "n")[0],
            reconcile_date=parse_time(rdate), value=Fraction(vnum, vden) if vden else Fraction(0),
            quantity=Fraction(qnum, qden) if qden else Fraction(0),
            stock_split=_kvp_str(slots.get(guid, {}).get("split-type")) == "stock-split"))
    for guid, currency, num, posted, entered, description in connection.execute(
            "SELECT guid, currency_guid, num, post_date, enter_date, description FROM transactions"):
        own_splits = splits.get(guid, [])
        if any(split.account in templates for split in own_splits):
            continue
        own = slots.get(guid, {})
        book.transactions.append(Transaction(
            guid=guid, currency=by_guid.get(currency), num=num or "", posted=parse_time(posted),
            entered=parse_time(entered), description=description or "", notes=_kvp_str(own.get("notes")),
            void_reason=_kvp_str(own.get("void-reason")), closing=_kvp_int(own.get("book_closing")) != 0,
            splits=own_splits, posted_date=_kvp_date(own.get("date-posted"))))
    if "prices" in tables:
        for guid, commodity, currency, date, source, kind, vnum, vden in connection.execute(
                "SELECT guid, commodity_guid, currency_guid, date, source, type, value_num, value_denom FROM prices"):
            if commodity in by_guid and currency in by_guid:
                book.prices.append(Price(guid, by_guid[commodity], by_guid[currency], parse_time(date),
                                         source or "", kind or "", Fraction(vnum, vden) if vden else Fraction(0)))
    if "gnclock" in tables:
        book.open_in_gnucash = connection.execute("SELECT count(*) FROM gnclock").fetchone()[0] > 0


def _book_guid(connection: sqlite3.Connection) -> str:
    row = connection.execute("SELECT guid FROM books").fetchone()
    return row[0] if row else ""


def file_mtime(path: Path) -> float | None:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None
