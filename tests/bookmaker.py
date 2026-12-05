"""Write a test book in GnuCash's own file formats: XML (plain or gzip) and SQLite.

The XML follows what GnuCash 5 writes (``backend/xml``): the ``gnc-v2`` root with its namespace
declarations, count-data, commodities without a fraction for currencies (GnuCash takes it from
its ISO 4217 table), slots for notes, hidden, placeholder, void-reason, book_closing and
split-type, book options as a frame, a price database and template transactions. The SQLite file
uses the table definitions of a GnuCash 3 book (``backend/sql``), with slot frames as rows of type
9 pointing at their children through ``guid_val``.
"""
from __future__ import annotations

import gzip
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from xml.sax.saxutils import escape

NAMESPACES = ("gnc act book cd cmdty price slot split sx trn ts fs bgt recurrence lot addr owner billterm "
              "bt-days bt-prox cust employee entry invoice job order taxtable tte vendor").split()


@dataclass
class Acct:
    guid: str
    name: str
    type: str
    commodity: tuple[str, str]
    parent: str | None
    scu: int = 100
    non_std: bool = False
    hidden: bool = False
    placeholder: bool = False
    notes: str = ""
    code: str = ""
    description: str = ""


@dataclass
class Sp:
    guid: str
    account: str
    value: Fraction
    quantity: Fraction | None = None
    memo: str = ""
    action: str = ""
    reconciled: str = "n"
    stock_split: bool = False


@dataclass
class Tx:
    guid: str
    currency: tuple[str, str]
    posted: str  # YYYY-MM-DD; posted at 10:59:00 UTC as GnuCash does
    description: str
    splits: list[Sp]
    num: str = ""
    entered: str = "2024-06-30 08:00:00"
    notes: str = ""
    void_reason: str = ""
    closing: bool = False
    date_slot: bool = True  # GnuCash 2.6.12+ saves the posted day as a date slot
    time: str = "10:59:00"  # GnuCash posts at 10:59 UTC ("neutral time")
    slot_date: str = ""  # the date slot when it differs from posted (old files posted at local midnight)


@dataclass
class Pr:
    guid: str
    commodity: tuple[str, str]
    currency: tuple[str, str]
    date: str  # YYYY-MM-DD HH:MM:SS, UTC
    value: Fraction
    source: str = "user:price"
    type: str = "last"


@dataclass
class Spec:
    commodities: list[tuple[str, str, str, int]]  # space, id, name, fraction
    accounts: list[Acct]
    transactions: list[Tx]
    prices: list[Pr] = field(default_factory=list)
    split_action_for_num: bool = False
    templates: bool = True
    root: str = "00000000000000000000000000000r00"
    book: str = "00000000000000000000000000000b00"


def _num(value: Fraction, denom: int = 0) -> str:
    value = Fraction(value)
    denom = denom or value.denominator
    return f"{value.numerator * (denom // value.denominator)}/{denom}" if denom % value.denominator == 0 \
        else f"{value.numerator}/{value.denominator}"


def _denom(scu: int, value: Fraction) -> int:
    return scu if (Fraction(value) * scu).denominator == 1 else Fraction(value).denominator


def _cmdty(tag: str, key: tuple[str, str]) -> str:
    return f"<{tag}>\n  <cmdty:space>{escape(key[0])}</cmdty:space>\n  <cmdty:id>{escape(key[1])}</cmdty:id>\n</{tag}>\n"


def _slot(key: str, kind: str, value: str) -> str:
    return f'<slot>\n  <slot:key>{escape(key)}</slot:key>\n  <slot:value type="{kind}">{value}</slot:value>\n</slot>\n'


def _ts(tag: str, text: str) -> str:
    return f"<{tag}>\n  <ts:date>{text}</ts:date>\n</{tag}>\n"


def _posted(day: str) -> str:
    return f"{day} 10:59:00 +0000"


def _fraction_of(spec: Spec, key: tuple[str, str]) -> int:
    for space, ident, _name, fraction in spec.commodities:
        if (space, ident) == key:
            return fraction
    return 100


def _transaction_xml(spec: Spec, tx: Tx, scu_of) -> str:
    out = [f'<gnc:transaction version="2.0.0">\n<trn:id type="guid">{tx.guid}</trn:id>\n']
    out.append(_cmdty("trn:currency", tx.currency))
    if tx.num:
        out.append(f"<trn:num>{escape(tx.num)}</trn:num>\n")
    out.append(_ts("trn:date-posted", f"{tx.posted} {tx.time} +0000"))
    out.append(_ts("trn:date-entered", tx.entered + " +0000"))
    out.append(f"<trn:description>{escape(tx.description)}</trn:description>\n")
    slots = _slot("date-posted", "gdate", f"<gdate>{tx.slot_date or tx.posted}</gdate>") if tx.date_slot else ""
    if tx.notes:
        slots += _slot("notes", "string", escape(tx.notes))
    if tx.void_reason:
        slots += _slot("void-reason", "string", escape(tx.void_reason))
    if tx.closing:
        slots += _slot("book_closing", "integer", "1")
    out.append((f"<trn:slots>\n{slots}</trn:slots>\n" if slots else "") + "<trn:splits>\n")
    currency_fraction = _fraction_of(spec, tx.currency)
    for sp in tx.splits:
        quantity = sp.value if sp.quantity is None else sp.quantity
        out.append(f'<trn:split>\n<split:id type="guid">{sp.guid}</split:id>\n')
        if sp.memo:
            out.append(f"<split:memo>{escape(sp.memo)}</split:memo>\n")
        if sp.action:
            out.append(f"<split:action>{escape(sp.action)}</split:action>\n")
        out.append(f"<split:reconciled-state>{sp.reconciled}</split:reconciled-state>\n")
        if sp.reconciled == "y":
            out.append(_ts("split:reconcile-date", _posted(tx.posted)))
        out.append(f"<split:value>{_num(sp.value, _denom(currency_fraction, sp.value))}</split:value>\n")
        out.append(f"<split:quantity>{_num(quantity, _denom(scu_of(sp.account), quantity))}</split:quantity>\n")
        out.append(f'<split:account type="guid">{sp.account}</split:account>\n')
        if sp.stock_split:
            out.append(f"<split:slots>\n{_slot('split-type', 'string', 'stock-split')}</split:slots>\n")
        out.append("</trn:split>\n")
    out.append("</trn:splits>\n</gnc:transaction>\n")
    return "".join(out)


def _account_xml(acct: Acct) -> str:
    out = [f'<gnc:account version="2.0.0">\n<act:name>{escape(acct.name)}</act:name>\n'
           f'<act:id type="guid">{acct.guid}</act:id>\n<act:type>{acct.type}</act:type>\n']
    out.append(_cmdty("act:commodity", acct.commodity))
    out.append(f"<act:commodity-scu>{acct.scu}</act:commodity-scu>\n")
    if acct.non_std:
        out.append("<act:non-standard-scu/>\n")
    if acct.code:
        out.append(f"<act:code>{escape(acct.code)}</act:code>\n")
    if acct.description:
        out.append(f"<act:description>{escape(acct.description)}</act:description>\n")
    slots = ""
    if acct.notes:
        slots += _slot("notes", "string", escape(acct.notes))
    if acct.hidden:
        slots += _slot("hidden", "string", "true")
    if acct.placeholder:
        slots += _slot("placeholder", "string", "true")
    if slots:
        out.append(f"<act:slots>\n{slots}</act:slots>\n")
    if acct.parent:
        out.append(f'<act:parent type="guid">{acct.parent}</act:parent>\n')
    out.append("</gnc:account>\n")
    return "".join(out)


TEMPLATE_ROOT = "0000000000000000000000000000t000"
TEMPLATE_ACCOUNT = "0000000000000000000000000000t001"


def _template_tx(spec: Spec) -> Tx:
    target = next(a.guid for a in spec.accounts if a.type in ("BANK", "ASSET"))
    return Tx("0000000000000000000000000000t002", ("CURRENCY", "USD"), "2024-01-01", "Monthly rent (template)",
              [Sp("0000000000000000000000000000t003", TEMPLATE_ACCOUNT, Fraction(0)),
               Sp("0000000000000000000000000000t004", target, Fraction(0))])


def xml_text(spec: Spec) -> str:
    accounts = [Acct(spec.root, "Root Account", "ROOT", ("CURRENCY", "USD"), None)] + spec.accounts
    scu = {a.guid: a.scu for a in accounts}
    scu[TEMPLATE_ACCOUNT] = 100
    out = ['<?xml version="1.0" encoding="utf-8" ?>\n<gnc-v2\n']
    out.append("\n".join(f'     xmlns:{ns}="http://www.gnucash.org/XML/{ns}"' for ns in NAMESPACES) + ">\n")
    out.append('<gnc:count-data cd:type="book">1</gnc:count-data>\n<gnc:book version="2.0.0">\n')
    out.append(f'<book:id type="guid">{spec.book}</book:id>\n')
    options = _slot("Use Split Action Field for Number", "string", "t") if spec.split_action_for_num else ""
    if options:
        out.append("<book:slots>\n" + _slot("options", "frame", "\n" + _slot("Accounts", "frame", "\n" + options))
                   + "</book:slots>\n")
    out.append(f'<gnc:count-data cd:type="commodity">{len(spec.commodities)}</gnc:count-data>\n')
    out.append(f'<gnc:count-data cd:type="account">{len(accounts)}</gnc:count-data>\n')
    out.append(f'<gnc:count-data cd:type="transaction">{len(spec.transactions)}</gnc:count-data>\n')
    for space, ident, name, fraction in spec.commodities:
        out.append(f'<gnc:commodity version="2.0.0">\n  <cmdty:space>{escape(space)}</cmdty:space>\n'
                   f"  <cmdty:id>{escape(ident)}</cmdty:id>\n")
        if space != "CURRENCY":  # GnuCash writes no name or fraction for an ISO currency
            out.append(f"  <cmdty:name>{escape(name)}</cmdty:name>\n  <cmdty:fraction>{fraction}</cmdty:fraction>\n")
        out.append("</gnc:commodity>\n")
    if spec.prices:
        out.append('<gnc:pricedb version="1">\n')
        for p in spec.prices:
            out.append(f'<price>\n<price:id type="guid">{p.guid}</price:id>\n')
            out.append(_cmdty("price:commodity", p.commodity) + _cmdty("price:currency", p.currency))
            out.append(_ts("price:time", p.date + " +0000"))
            out.append(f"<price:source>{p.source}</price:source>\n<price:type>{p.type}</price:type>\n"
                       f"<price:value>{_num(p.value)}</price:value>\n</price>\n")
        out.append("</gnc:pricedb>\n")
    for acct in accounts:
        out.append(_account_xml(acct))
    for tx in spec.transactions:
        out.append(_transaction_xml(spec, tx, lambda g: scu.get(g, 100)))
    if spec.templates:
        out.append("<gnc:template-transactions>\n")
        out.append(_account_xml(Acct(TEMPLATE_ROOT, "Template Root", "ROOT", ("template", "template"), None)))
        out.append(_account_xml(Acct(TEMPLATE_ACCOUNT, TEMPLATE_ACCOUNT, "BANK", ("template", "template"),
                                     TEMPLATE_ROOT)))
        out.append(_transaction_xml(spec, _template_tx(spec), lambda g: 100))
        out.append("</gnc:template-transactions>\n")
        out.append('<gnc:schedxaction version="2.0.0">\n<sx:id type="guid">0000000000000000000000000000s000</sx:id>\n'
                   "<sx:name>Monthly rent</sx:name>\n</gnc:schedxaction>\n")
    out.append("</gnc:book>\n</gnc-v2>\n\n<!-- Local variables: -->\n<!-- mode: xml        -->\n<!-- End: -->\n")
    return "".join(out)


def write_xml(spec: Spec, path: Path, compressed: bool = False) -> Path:
    data = xml_text(spec).encode("utf-8")
    path.write_bytes(gzip.compress(data) if compressed else data)
    return path


SCHEMA = """
CREATE TABLE versions (table_name TEXT(50) PRIMARY KEY NOT NULL, table_version INTEGER NOT NULL);
CREATE TABLE books (guid TEXT(32) PRIMARY KEY NOT NULL, root_account_guid TEXT(32) NOT NULL,
  root_template_guid TEXT(32) NOT NULL);
CREATE TABLE commodities (guid TEXT(32) PRIMARY KEY NOT NULL, namespace TEXT(2048) NOT NULL,
  mnemonic TEXT(2048) NOT NULL, fullname TEXT(2048), cusip TEXT(2048), fraction INTEGER NOT NULL,
  quote_flag INTEGER NOT NULL, quote_source TEXT(2048), quote_tz TEXT(2048));
CREATE TABLE accounts (guid TEXT(32) PRIMARY KEY NOT NULL, name TEXT(2048) NOT NULL,
  account_type TEXT(2048) NOT NULL, commodity_guid TEXT(32), commodity_scu INTEGER NOT NULL,
  non_std_scu INTEGER NOT NULL, parent_guid TEXT(32), code TEXT(2048), description TEXT(2048),
  hidden INTEGER, placeholder INTEGER);
CREATE TABLE transactions (guid TEXT(32) PRIMARY KEY NOT NULL, currency_guid TEXT(32) NOT NULL,
  num TEXT(2048) NOT NULL, post_date TEXT(19), enter_date TEXT(19), description TEXT(2048));
CREATE TABLE splits (guid TEXT(32) PRIMARY KEY NOT NULL, tx_guid TEXT(32) NOT NULL,
  account_guid TEXT(32) NOT NULL, memo TEXT(2048) NOT NULL, action TEXT(2048) NOT NULL,
  reconcile_state TEXT(1) NOT NULL, reconcile_date TEXT(19), value_num BIGINT NOT NULL,
  value_denom BIGINT NOT NULL, quantity_num BIGINT NOT NULL, quantity_denom BIGINT NOT NULL,
  lot_guid TEXT(32));
CREATE TABLE prices (guid TEXT(32) PRIMARY KEY NOT NULL, commodity_guid TEXT(32) NOT NULL,
  currency_guid TEXT(32) NOT NULL, date TEXT(19) NOT NULL, source TEXT(2048), type TEXT(2048),
  value_num BIGINT NOT NULL, value_denom BIGINT NOT NULL);
CREATE TABLE slots (id INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL, obj_guid TEXT(32) NOT NULL,
  name TEXT(4096) NOT NULL, slot_type INTEGER NOT NULL, int64_val BIGINT, string_val TEXT(4096),
  double_val float8, timespec_val TEXT(19), guid_val TEXT(32), numeric_val_num BIGINT,
  numeric_val_denom BIGINT, gdate_val TEXT(8));
CREATE TABLE gnclock (Hostname VARCHAR(255), PID INT);
"""


def write_sqlite(spec: Spec, path: Path, lock: bool = False) -> Path:
    if path.exists():
        path.unlink()
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    db.execute("INSERT INTO versions VALUES ('Gnucash', 5000000)")
    template_root = TEMPLATE_ROOT if spec.templates else "0000000000000000000000000000t0ff"
    db.execute("INSERT INTO books VALUES (?, ?, ?)", (spec.book, spec.root, template_root))
    ids = {}
    for n, (space, ident, name, fraction) in enumerate(spec.commodities):
        ids[(space, ident)] = f"{n:028d}c000"
        db.execute("INSERT INTO commodities VALUES (?,?,?,?,?,?,0,NULL,NULL)",
                   (ids[(space, ident)], space, ident, name, "", fraction))
    ids[("template", "template")] = "0000000000000000000000000000ctpl"
    db.execute("INSERT INTO commodities VALUES (?,?,?,?,?,?,0,NULL,NULL)",
               (ids[("template", "template")], "template", "template", "template", "", 1))
    slot = lambda guid, name, kind, **v: db.execute(
        "INSERT INTO slots (obj_guid, name, slot_type, int64_val, string_val, guid_val, gdate_val)"
        " VALUES (?,?,?,?,?,?,?)", (guid, name, kind, v.get("i"), v.get("s"), v.get("g"), v.get("d")))
    accounts = [Acct(spec.root, "Root Account", "ROOT", ("CURRENCY", "USD"), None)] + spec.accounts
    if spec.templates:
        accounts += [Acct(TEMPLATE_ROOT, "Template Root", "ROOT", ("template", "template"), None),
                     Acct(TEMPLATE_ACCOUNT, TEMPLATE_ACCOUNT, "BANK", ("template", "template"), TEMPLATE_ROOT)]
    scu = {}
    for a in accounts:
        scu[a.guid] = a.scu
        db.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   (a.guid, a.name, a.type, ids[a.commodity], a.scu, int(a.non_std), a.parent, a.code,
                    a.description, int(a.hidden), int(a.placeholder)))
        if a.notes:
            slot(a.guid, "notes", 4, s=a.notes)
    transactions = list(spec.transactions) + ([_template_tx(spec)] if spec.templates else [])
    for tx in transactions:
        db.execute("INSERT INTO transactions VALUES (?,?,?,?,?,?)",
                   (tx.guid, ids[tx.currency], tx.num, f"{tx.posted} {tx.time}", tx.entered, tx.description))
        if tx.date_slot:
            slot(tx.guid, "date-posted", 10, d=(tx.slot_date or tx.posted).replace("-", ""))
        if tx.notes:
            slot(tx.guid, "notes", 4, s=tx.notes)
        if tx.void_reason:
            slot(tx.guid, "void-reason", 4, s=tx.void_reason)
        if tx.closing:
            slot(tx.guid, "book_closing", 1, i=1)
        currency_fraction = _fraction_of(spec, tx.currency)
        for sp in tx.splits:
            quantity = sp.value if sp.quantity is None else sp.quantity
            vd = _denom(currency_fraction, sp.value)
            qd = _denom(scu.get(sp.account, 100), quantity)
            db.execute("INSERT INTO splits VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)",
                       (sp.guid, tx.guid, sp.account, sp.memo, sp.action, sp.reconciled,
                        f"{tx.posted} 10:59:00" if sp.reconciled == "y" else "1970-01-01 00:00:00",
                        int(Fraction(sp.value) * vd), vd, int(Fraction(quantity) * qd), qd))
            if sp.stock_split:
                slot(sp.guid, "split-type", 4, s="stock-split")
    for p in spec.prices:
        db.execute("INSERT INTO prices VALUES (?,?,?,?,?,?,?,?)",
                   (p.guid, ids[p.commodity], ids[p.currency], p.date, p.source, p.type,
                    p.value.numerator, p.value.denominator))
    if spec.split_action_for_num:
        slot(spec.book, "options", 9, g="0000000000000000000000000000f001")
        slot("0000000000000000000000000000f001", "options/Accounts", 9, g="0000000000000000000000000000f002")
        slot("0000000000000000000000000000f002", "options/Accounts/Use Split Action Field for Number", 4, s="t")
    if lock:
        db.execute("INSERT INTO gnclock VALUES ('laptop', 4242)")
    db.commit()
    db.close()
    return path


def utc(day: str) -> int:
    return int(datetime.fromisoformat(day + " 10:59:00").replace(tzinfo=timezone.utc).timestamp())
