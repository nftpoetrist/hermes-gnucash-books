"""End-to-end tests on books written in GnuCash's own formats (see bookmaker.py).

The household book's expected figures are worked out by hand from GnuCash's rules: balances as
``xaccAccountRecomputeBalance`` keeps them, totals converted at the latest price as the Accounts
page's Total column does (``gnc_pricedb_convert_balance_latest_price``), registers in
``xaccSplitOrder``. The "manual" book is the multi-currency example of the GnuCash Tutorial and
Concepts Guide (chapter "Multiple Currencies"), whose figures come from the screenshots there.

Set ``GNUCASH_BOOKS_REAL`` to GnuCash files or folders (separated by the OS path separator) to
also check real books: every tool runs, and the account balances add up to the splits.
"""
import gzip
import hashlib
import importlib
import json
import os
import socket
import sys
import time
from fractions import Fraction
from pathlib import Path

import pytest

from bookmaker import Acct, Pr, Sp, Spec, Tx, write_sqlite, write_xml

ROOT = Path(__file__).resolve().parents[1]
F = Fraction
USD, EUR, JPY, GBP, HKD = (("CURRENCY", c) for c in ("USD", "EUR", "JPY", "GBP", "HKD"))
ACME, XYZ = ("NASDAQ", "ACME"), ("FUND", "XYZ")


def g(label: str) -> str:
    return label.encode().hex().ljust(32, "0")[:32]


def household(split_action_for_num=False) -> Spec:
    a = [
        Acct(g("assets"), "Assets", "ASSET", USD, None, placeholder=True),
        Acct(g("checking"), "Checking", "BANK", USD, g("assets"), code="1010", description="Main account",
             notes="Joint with Sam"),
        Acct(g("euro"), "Euro Savings", "BANK", EUR, g("assets")),
        Acct(g("yen"), "Yen Wallet", "CASH", JPY, g("assets"), scu=1),
        Acct(g("broker"), "Brokerage", "ASSET", USD, g("assets"), placeholder=True),
        Acct(g("acme"), "ACME", "STOCK", ACME, g("broker"), scu=10000),
        Acct(g("xyz"), "XYZ Fund", "MUTUAL", XYZ, g("broker"), scu=1000),
        Acct(g("pounds"), "Pounds", "CASH", GBP, g("assets")),
        Acct(g("liab"), "Liabilities", "LIABILITY", USD, None, placeholder=True),
        Acct(g("visa"), "Visa", "CREDIT", USD, g("liab")),
        Acct(g("income"), "Income", "INCOME", USD, None, placeholder=True),
        Acct(g("salary"), "Salary", "INCOME", USD, g("income")),
        Acct(g("expenses"), "Expenses", "EXPENSE", USD, None, placeholder=True),
        Acct(g("groceries"), "Groceries", "EXPENSE", USD, g("expenses")),
        Acct(g("old"), "Old", "EXPENSE", USD, g("expenses"), hidden=True),
        Acct(g("equity"), "Equity", "EQUITY", USD, None, placeholder=True),
        Acct(g("opening"), "Opening Balances", "EQUITY", USD, g("equity")),
        Acct(g("retained"), "Retained Earnings", "EQUITY", USD, g("equity")),
    ]
    spec = Spec(
        commodities=[("CURRENCY", "USD", "US Dollar", 100), ("CURRENCY", "EUR", "Euro", 100),
                     ("CURRENCY", "JPY", "Yen", 1), ("CURRENCY", "GBP", "Pound", 100),
                     ("NASDAQ", "ACME", "Acme Corp", 10000), ("FUND", "XYZ", "XYZ Fund", 1000)],
        accounts=a, transactions=[], split_action_for_num=split_action_for_num)
    for acct in a:  # a root-level account hangs from the root
        if acct.parent is None:
            acct.parent = spec.root
    s = lambda tag, account, value, **kw: Sp(g(tag), g(account), F(value), **kw)
    spec.transactions = [
        Tx(g("t1"), USD, "2024-01-01", "Opening balances", [
            s("t1a", "checking", "1000", reconciled="c"),
            s("t1b", "euro", "550", quantity=F(500), reconciled="c"),
            s("t1c", "yen", "70", quantity=F(10000)),
            s("t1d", "opening", "-1620")]),
        Tx(g("t2"), GBP, "2024-01-01", "Opening balance", [
            s("t2a", "pounds", "100"), s("t2b", "opening", "-100", quantity=F(-125))]),
        Tx(g("t3"), USD, "2024-01-15", "Salary January", [
            s("t3a", "checking", "2000", reconciled="y"), s("t3b", "salary", "-2000", reconciled="y")]),
        Tx(g("t4"), USD, "2024-01-20", "Supermarket", num="101", splits=[
            s("t4a", "groceries", "45.50", action="1"), s("t4b", "visa", "-45.50", reconciled="c")]),
        Tx(g("t5"), USD, "2024-01-20", "Café Lumière", num="9", notes="Breakfast with Ana", splits=[
            s("t5a", "groceries", "12.25", action="2", memo="croissants"), s("t5b", "checking", "-12.25")]),
        Tx(g("t6"), USD, "2024-02-01", "Buy ACME", [
            s("t6a", "acme", "500", quantity=F(10)), s("t6b", "checking", "-500")]),
        Tx(g("t7"), USD, "2024-03-01", "ACME 2-for-1 split", [
            s("t7a", "acme", "0", quantity=F(10), stock_split=True)]),
        Tx(g("t8"), EUR, "2024-03-02", "XYZ split before any shares", [
            s("t8a", "xyz", "0", quantity=F(5), stock_split=True)]),
        Tx(g("t9"), EUR, "2024-03-05", "Buy XYZ Fund", [
            s("t9a", "xyz", "200", quantity=F(20)), s("t9b", "euro", "-200")]),
        Tx(g("t10"), USD, "2024-04-01", "Refund", notes="Voided transaction", void_reason="Entered twice", splits=[
            s("t10a", "checking", "0", reconciled="v"), s("t10b", "groceries", "0", reconciled="v")]),
        Tx(g("t11"), USD, "2024-05-01", "Coffee, unbalanced", [s("t11a", "groceries", "3")]),
        Tx(g("t12"), USD, "2024-06-01", "Old fees", [s("t12a", "old", "5"), s("t12b", "checking", "-5", reconciled="f")]),
        Tx(g("t13"), USD, "2024-12-31", "Closing entries", closing=True, entered="2024-06-30 08:00:00", splits=[
            s("t13a", "salary", "2100"), s("t13b", "retained", "-2100")]),
        Tx(g("t14"), USD, "2024-12-31", "Year-end bonus", entered="2024-12-31 09:00:00", splits=[
            s("t14a", "checking", "100"), s("t14b", "salary", "-100")]),
        Tx(g("t15"), USD, "2099-01-01", "Rent in advance", [
            s("t15a", "checking", "-1"), s("t15b", "groceries", "1")]),
    ]
    spec.prices = [
        Pr(g("p1"), ACME, USD, "2024-02-01 10:59:00", F(50)),
        Pr(g("p2"), ACME, USD, "2024-06-01 10:59:00", F(30)),
        Pr(g("p3"), EUR, USD, "2024-01-01 10:59:00", F("1.10")),
        Pr(g("p4"), EUR, USD, "2024-06-01 10:59:00", F("1.08")),
        Pr(g("p5"), EUR, USD, "2099-01-01 10:59:00", F("1.25")),
        Pr(g("p6"), USD, JPY, "2024-06-01 10:59:00", F(150)),
        Pr(g("p7"), XYZ, EUR, "2024-06-01 10:59:00", F(12)),
    ]
    return spec


def manual() -> Spec:
    """currency_main3 of the GnuCash Tutorial and Concepts Guide."""
    a = [
        Acct(g("m-assets"), "Assets", "ASSET", USD, None, placeholder=True),
        Acct(g("m-current"), "Current Assets", "ASSET", USD, g("m-assets"), placeholder=True),
        Acct(g("m-eu"), "European Bank", "ASSET", EUR, g("m-current")),
        Acct(g("m-hk"), "HK Bank", "BANK", HKD, g("m-current")),
        Acct(g("m-us"), "US Bank", "ASSET", USD, g("m-current")),
        Acct(g("m-equity"), "Equity", "EQUITY", USD, None, placeholder=True),
        Acct(g("m-open"), "Opening Balances", "EQUITY", USD, g("m-equity"), placeholder=True),
        Acct(g("m-open-eur"), "EUR", "EQUITY", EUR, g("m-open")),
        Acct(g("m-open-hkd"), "HKD", "EQUITY", HKD, g("m-open")),
        Acct(g("m-open-usd"), "USD", "EQUITY", USD, g("m-open")),
    ]
    spec = Spec(commodities=[("CURRENCY", c, c, 100) for c in ("USD", "EUR", "HKD")], accounts=a, transactions=[],
                templates=False)
    for acct in a:
        if acct.parent is None:
            acct.parent = spec.root
    for n, (currency, bank, amount) in enumerate(((HKD, "m-hk", 1000), (EUR, "m-eu", 10000), (USD, "m-us", 10000))):
        spec.transactions.append(Tx(g(f"m-t{n}"), currency, "2021-01-02", "Opening Balance", [
            Sp(g(f"m-t{n}a"), g(bank), F(amount)), Sp(g(f"m-t{n}b"), g(f"m-open-{currency[1].lower()}"), F(-amount))]))
    spec.prices = [Pr(g("m-p1"), EUR, USD, "2021-08-01 14:43:15", F("1.1867"), "Finance::Quote"),
                   Pr(g("m-p2"), EUR, USD, "2021-01-01 23:00:00", F(1), "user:price-editor", "unknown"),
                   Pr(g("m-p3"), HKD, USD, "2021-08-01 14:43:15", F("0.12861"), "Finance::Quote")]
    return spec


FORMATS = ("xml", "xml-gzip", "sqlite")


def write(spec: Spec, folder: Path, kind: str, name: str = "household") -> Path:
    path = folder / f"{name}.gnucash"
    if kind == "sqlite":
        return write_sqlite(spec, path)
    return write_xml(spec, path, compressed=kind == "xml-gzip")


def _set_zone(zone):
    if zone is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = zone
    time.tzset()


@pytest.fixture(autouse=True)
def utc_machine():
    """Price dates and save times are shown in the machine's zone; pin it so expectations hold."""
    if not hasattr(time, "tzset"):
        yield
        return
    previous = os.environ.get("TZ")
    _set_zone("UTC")
    yield
    _set_zone(previous)


@pytest.fixture(scope="module")
def plugin():
    sys.path.insert(0, str(ROOT.parent))
    try:
        return importlib.import_module(ROOT.name)
    finally:
        sys.path.remove(str(ROOT.parent))


@pytest.fixture(scope="module")
def library(plugin):
    return sys.modules[f"{ROOT.name}.library"]


@pytest.fixture(scope="module")
def books_module(plugin):
    return sys.modules[f"{ROOT.name}.books"]


class _Ctx:
    """The slice of Hermes's PluginContext this plugin uses."""

    def __init__(self, settings):
        self.settings, self.tools = settings, {}

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_tool(self, **kw):
        self.tools[kw["name"]] = kw


def make_tools(plugin, settings):
    ctx = _Ctx(settings)
    plugin.register(ctx)
    return ctx.tools


def call(tools, tool, **args):
    return json.loads(tools[tool]["handler"](args))


@pytest.fixture(params=FORMATS)
def book_path(request, tmp_path):
    return write(household(), tmp_path, request.param)


@pytest.fixture
def tools(plugin, book_path):
    return make_tools(plugin, {"books": [str(book_path)]})


def rows(payload):
    return {row["account"]: row for row in payload["accounts"]}


# --- Registration -------------------------------------------------------------------------------

def test_registers_exactly_the_declared_tools(plugin):
    manifest = (ROOT / "plugin.yaml").read_text()
    declared = [line.strip()[2:] for line in manifest.split("provides_tools:")[1].split("config_schema:")[0].splitlines()
                if line.strip().startswith("- ")]
    registered = make_tools(plugin, {})
    assert sorted(registered) == sorted(declared) == ["gnucash_accounts", "gnucash_list", "gnucash_transactions"]
    for tool in registered.values():
        assert tool["toolset"] == "gnucash_books"
        assert tool["schema"]["name"] == tool["name"]


def test_offered_only_when_books_are_configured(plugin, tmp_path):
    assert not make_tools(plugin, {})["gnucash_list"]["check_fn"]()
    assert not make_tools(plugin, {"books": []})["gnucash_list"]["check_fn"]()
    assert make_tools(plugin, {"books": [str(tmp_path)]})["gnucash_list"]["check_fn"]()
    error = call(make_tools(plugin, {}), "gnucash_list")
    assert "no GnuCash books are configured" in error["error"]
    bad = call(make_tools(plugin, {"books": [str(tmp_path)], "reversed_balances": "upside-down"}), "gnucash_list")
    assert "reversed_balances" in bad["error"]


# --- gnucash_list -------------------------------------------------------------------------------

def test_list_describes_the_book(tools, book_path):
    payload = call(tools, "gnucash_list")
    assert "problems" not in payload
    [book] = payload["books"]
    assert book["book"] == "household"
    assert book["format"] in ("XML", "XML (compressed)", "SQLite")
    assert book["accounts"] == 18
    assert book["transactions"] == 15  # the scheduled-transaction template is not one of them
    assert (book["first_date"], book["last_date"]) == ("2024-01-01", "2099-01-01")
    assert book["currencies"] == ["EUR", "GBP", "JPY", "USD"]
    assert book["securities"] == ["FUND:XYZ", "NASDAQ:ACME"]
    assert book["prices"] == 7
    assert "open_in_gnucash" not in book


@pytest.mark.parametrize("kind,label", [("xml", "XML"), ("xml-gzip", "XML (compressed)"), ("sqlite", "SQLite")])
def test_formats_are_recognised_by_content(plugin, tmp_path, kind, label):
    path = write(household(), tmp_path, kind)
    renamed = path.rename(tmp_path / "household.xac")
    [book] = call(make_tools(plugin, {"books": [str(renamed)]}), "gnucash_list")["books"]
    assert book["format"] == label


def test_all_three_formats_give_the_same_answers(plugin, tmp_path):
    answers = []
    for kind in FORMATS:
        folder = tmp_path / kind
        folder.mkdir()
        tools = make_tools(plugin, {"books": [str(write(household(), folder, kind))]})
        answers.append((
            call(tools, "gnucash_accounts", include_hidden=True),
            call(tools, "gnucash_transactions", limit=100),
            call(tools, "gnucash_transactions", account="Assets:Checking", limit=100),
        ))
    assert answers[0] == answers[1] == answers[2]


# --- gnucash_accounts: balances ------------------------------------------------------------------

def test_balances_cleared_and_reconciled(tools):
    accounts = rows(call(tools, "gnucash_accounts"))
    checking = accounts["Assets:Checking"]
    assert (checking["balance"], checking["cleared"], checking["reconciled"]) == ("2581.75", "2995.00", "1995.00")
    assert (checking["code"], checking["description"], checking["notes"]) == ("1010", "Main account", "Joint with Sam")
    assert (accounts["Assets:Euro Savings"]["balance"], accounts["Assets:Euro Savings"]["cleared"]) == ("300.00", "500.00")
    assert accounts["Assets:Yen Wallet"]["balance"] == "10000"  # JPY has no minor unit (ISO 4217)
    assert accounts["Assets:Pounds"]["balance"] == "100.00"
    visa = accounts["Liabilities:Visa"]
    assert visa["balance"] == "45.50" and "cleared" not in visa  # cleared equals the balance
    assert accounts["Expenses:Groceries"]["balance"] == "61.75"
    assert accounts["Equity:Opening Balances"]["balance"] == "1745.00"
    assert accounts["Equity:Retained Earnings"]["balance"] == "2100.00"
    salary = accounts["Income:Salary"]
    assert (salary["balance"], salary["cleared"], salary["reconciled"]) == ("0.00", "2000.00", "2000.00")


def test_stock_splits_follow_gnucash(tools):
    accounts = rows(call(tools, "gnucash_accounts"))
    # 10 shares, then a 2-for-1 split adds 10.
    assert accounts["Assets:Brokerage:ACME"]["balance"] == "20.0000"
    # A split recorded while the account held nothing is ignored, as xaccAccountRecomputeBalance does.
    assert accounts["Assets:Brokerage:XYZ Fund"]["balance"] == "20.000"


def test_totals_convert_at_the_latest_prices(tools):
    payload = call(tools, "gnucash_accounts")
    accounts = rows(payload)
    # ACME 20 x 30 (the newest price, not 50); XYZ priced only in EUR: 20 x 12 x 1.08 through
    # EUR/USD (an indirect price uses no price dated after today).
    assert accounts["Assets:Brokerage"]["total"] == "859.20"
    assert accounts["Assets:Brokerage"]["total_by_commodity"] == {
        "FUND:XYZ": "20.000", "NASDAQ:ACME": "20.0000", "USD": "0.00"}
    assets = accounts["Assets"]
    # 2581.75 + EUR 300 x 1.25 (a direct pair takes its newest price, even one dated in the future)
    # + JPY 10000 / 150 (a USD price in JPY used inversely) + 859.20 + GBP 100 without a price (0).
    assert assets["total"] == "3882.62"
    assert assets["no_price_for"] == ["GBP"]
    assert assets["total_by_commodity"]["GBP"] == "100.00"
    assert assets["placeholder"] is True
    assert accounts["Expenses"]["total"] == "66.75"  # the hidden account counts in its parent
    assert accounts["Equity"]["total"] == "3845.00"
    assert accounts["Liabilities"]["total"] == "45.50"
    prices = {(p["commodity"], p["currency"]): p for p in payload["latest_prices"]}
    assert prices[("NASDAQ:ACME", "USD")]["price"] == "30"
    assert prices[("EUR", "USD")] == {"commodity": "EUR", "currency": "USD", "price": "1.25", "date": "2099-01-01",
                                     "source": "user:price"}


def test_as_of_leaves_out_later_transactions(tools):
    accounts = rows(call(tools, "gnucash_accounts", as_of="2024-06-30"))
    assert accounts["Assets:Checking"]["balance"] == "2482.75"
    assert accounts["Income:Salary"]["balance"] == "2000.00"
    assert accounts["Expenses:Groceries"]["balance"] == "60.75"
    assert accounts["Equity:Retained Earnings"]["balance"] == "0.00"
    early = rows(call(tools, "gnucash_accounts", as_of="2024-02-15"))
    assert early["Assets:Brokerage:ACME"]["balance"] == "10.0000"
    assert early["Assets:Brokerage:XYZ Fund"]["balance"] == "0.000"
    assert call(tools, "gnucash_accounts", as_of="2024-13-01")["error"] == "as_of must be a date like 2024-12-31"


@pytest.mark.parametrize("setting,salary,visa,groceries", [
    ("credit", "2000.00", "45.50", "60.75"),
    ("income_expense", "2000.00", "-45.50", "-60.75"),
    ("none", "-2000.00", "-45.50", "60.75"),
])
def test_sign_reversal_setting(plugin, book_path, setting, salary, visa, groceries):
    tools = make_tools(plugin, {"books": [str(book_path)], "reversed_balances": setting})
    payload = call(tools, "gnucash_accounts", as_of="2024-06-30")
    accounts = rows(payload)
    assert (accounts["Income:Salary"]["balance"], accounts["Liabilities:Visa"]["balance"],
            accounts["Expenses:Groceries"]["balance"]) == (salary, visa, groceries)
    assert payload["signs"]


def test_hidden_accounts_name_filter_and_pages(tools):
    assert "Expenses:Old" not in rows(call(tools, "gnucash_accounts"))
    hidden = rows(call(tools, "gnucash_accounts", include_hidden=True))["Expenses:Old"]
    assert (hidden["balance"], hidden["hidden"]) == ("5.00", True)
    names = [r["account"] for r in call(tools, "gnucash_accounts", name="SAVINGS")["accounts"]]
    assert names == ["Assets:Euro Savings"]
    everything = call(tools, "gnucash_accounts")
    assert [r["account"] for r in everything["accounts"]][:4] == [
        "Assets", "Assets:Brokerage", "Assets:Brokerage:ACME", "Assets:Brokerage:XYZ Fund"]
    assert everything["total_accounts"] == 17
    first = call(tools, "gnucash_accounts", limit=5)
    assert first["next_offset"] == 5 and len(first["accounts"]) == 5
    rest = call(tools, "gnucash_accounts", offset=5, limit=500)
    assert [r["account"] for r in first["accounts"] + rest["accounts"]] == [r["account"] for r in everything["accounts"]]
    assert "next_offset" not in rest


def test_tutorial_multi_currency_example(plugin, tmp_path):
    """The GnuCash guide's Accounts page after its price update: Total (USD) 21,995.61."""
    for kind in FORMATS:
        folder = tmp_path / kind
        folder.mkdir()
        tools = make_tools(plugin, {"books": [str(write(manual(), folder, kind, "currency_main3"))]})
        accounts = rows(call(tools, "gnucash_accounts"))
        for name in ("Assets", "Assets:Current Assets", "Equity", "Equity:Opening Balances"):
            assert accounts[name]["total"] == "21995.61", (kind, name)
        assert accounts["Assets:Current Assets:European Bank"]["total"] == "10000.00"
        assert accounts["Assets:Current Assets:HK Bank"]["balance"] == "1000.00"
        assert accounts["Equity:Opening Balances:HKD"]["balance"] == "1000.00"


def test_rounding_of_converted_and_finer_amounts(plugin, tmp_path):
    """convert_amount_at_date rounds to even; xaccAccountBalanceHelper adds rounding half up."""
    spec = Spec(commodities=[("CURRENCY", "USD", "US Dollar", 100), ("CURRENCY", "EUR", "Euro", 100)],
                accounts=[], transactions=[], templates=False)
    spec.accounts = [
        Acct(g("r-eu-parent"), "Converted", "ASSET", USD, spec.root, placeholder=True),
        Acct(g("r-eu"), "Euro", "BANK", EUR, g("r-eu-parent")),
        Acct(g("r-fine-parent"), "Finer", "ASSET", USD, spec.root, placeholder=True),
        Acct(g("r-fine"), "Mills", "BANK", USD, g("r-fine-parent"), scu=1000, non_std=True),
        Acct(g("r-eq"), "Equity", "EQUITY", USD, spec.root),
        Acct(g("r-a"), "apples", "EXPENSE", USD, spec.root),
        Acct(g("r-e"), "Épargne", "BANK", USD, spec.root),
    ]
    spec.transactions = [
        Tx(g("r-t1"), EUR, "2024-01-01", "Ten cents", [Sp(g("r-t1a"), g("r-eu"), F("0.10")),
                                                       Sp(g("r-t1b"), g("r-eq"), F("-0.10"), quantity=F("-0.11"))]),
        Tx(g("r-t2"), USD, "2024-01-01", "An eighth", [Sp(g("r-t2a"), g("r-fine"), F("0.125")),
                                                       Sp(g("r-t2b"), g("r-eq"), F("-0.125"))]),
    ]
    spec.prices = [Pr(g("r-p1"), EUR, USD, "2024-01-01 10:59:00", F("1.25"))]
    for kind in FORMATS:
        folder = tmp_path / kind
        folder.mkdir()
        payload = call(make_tools(plugin, {"books": [str(write(spec, folder, kind, "rounding"))]}), "gnucash_accounts")
        # Listed by name, as GnuCash's Accounts page sorts them by default: not in file order, and
        # with case and accents ignored as a locale's collation does.
        assert [r["account"] for r in payload["accounts"]] == ["apples", "Converted", "Converted:Euro", "Épargne",
                                                               "Equity", "Finer", "Finer:Mills"]
        accounts = rows(payload)
        assert accounts["Converted"]["total"] == "0.12", kind  # 0.10 x 1.25 = 0.125, to even
        assert accounts["Finer:Mills"]["balance"] == "0.125", kind  # the account's own unit is 1/1000
        assert accounts["Finer"]["total"] == "0.13", kind  # added at the cent, half up


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
@pytest.mark.parametrize("kind", FORMATS)
def test_transaction_dates_do_not_move_with_the_time_zone(plugin, tmp_path, kind):
    """xaccTransGetDatePostedGDate: the date-posted slot, else the posted time's UTC date. In
    UTC-11, 10:59 UTC is the evening before."""
    spec = household()
    spec.transactions.append(Tx(g("t16"), USD, "2025-03-10", "Old file, no date slot", date_slot=False,
                                splits=[Sp(g("t16a"), g("checking"), F(1)), Sp(g("t16b"), g("salary"), F(-1))]))
    spec.transactions.append(Tx(g("t17"), USD, "2025-03-11", "Late, no date slot", date_slot=False, time="23:30:00",
                                splits=[Sp(g("t17a"), g("checking"), F(2)), Sp(g("t17b"), g("salary"), F(-2))]))
    # Written by GnuCash before 2.6.12 in UTC+3 (local midnight), then saved again with the date slot.
    spec.transactions.append(Tx(g("t18"), USD, "2025-05-04", "Midnight in Istanbul", time="21:00:00",
                                slot_date="2025-05-05",
                                splits=[Sp(g("t18a"), g("checking"), F(3)), Sp(g("t18b"), g("salary"), F(-3))]))
    tools = make_tools(plugin, {"books": [str(write(spec, tmp_path, kind))]})
    [istanbul] = call(tools, "gnucash_transactions", query="istanbul")["transactions"]
    assert istanbul["date"] == "2025-05-05"
    assert call(tools, "gnucash_transactions", **{"from": "2025-05-05", "to": "2025-05-05"})["total"] == 1
    _set_zone("Pacific/Pago_Pago")
    january = call(tools, "gnucash_transactions", **{"from": "2024-01-01", "to": "2024-01-01"})
    assert {t["date"] for t in january["transactions"]} == {"2024-01-01"} and january["total"] == 2
    late = call(tools, "gnucash_transactions", query="no date slot", newest_first=False)
    assert [t["date"] for t in late["transactions"]] == ["2025-03-10", "2025-03-11"]
    assert rows(call(tools, "gnucash_accounts", as_of="2024-01-15"))["Income:Salary"]["balance"] == "2000.00"
    assert call(tools, "gnucash_list")["books"][0]["first_date"] == "2024-01-01"
    _set_zone("Pacific/Kiritimati")  # UTC+14: 23:30 UTC is the next day there
    late = call(tools, "gnucash_transactions", query="no date slot", newest_first=False)
    assert [t["date"] for t in late["transactions"]] == ["2025-03-10", "2025-03-11"]


# --- gnucash_transactions -----------------------------------------------------------------------

def test_register_order_and_running_balance(tools):
    payload = call(tools, "gnucash_transactions", account="Expenses:Groceries", newest_first=False)
    entries = [(t["description"], t["amount"], t["balance"]) for t in payload["transactions"]]
    # Same day: number 9 before number 101 (numbers compare as numbers).
    assert entries == [("Café Lumière", "12.25", "12.25"), ("Supermarket", "45.50", "57.75"),
                       ("Refund", "0.00", "57.75"), ("Coffee, unbalanced", "3.00", "60.75"),
                       ("Rent in advance", "1.00", "61.75")]
    newest = call(tools, "gnucash_transactions", account="Groceries")
    assert [t["description"] for t in newest["transactions"]] == [e[0] for e in reversed(entries)]


def test_closing_transactions_come_last_on_their_day(tools):
    payload = call(tools, "gnucash_transactions", account="Income:Salary", newest_first=False)
    entries = [(t["description"], t["balance"]) for t in payload["transactions"]]
    # The closing entry was entered earlier, but a book-closing transaction sorts after the others.
    assert entries == [("Salary January", "2000.00"), ("Year-end bonus", "2100.00"), ("Closing entries", "0.00")]


def test_split_action_field_for_number(plugin, tmp_path):
    for kind in FORMATS:
        folder = tmp_path / kind
        folder.mkdir()
        tools = make_tools(plugin, {"books": [str(write(household(split_action_for_num=True), folder, kind))]})
        payload = call(tools, "gnucash_transactions", account="Expenses:Groceries", newest_first=False, limit=2)
        # The book option makes the split's action the number: "1" (Supermarket) before "2".
        assert [t["description"] for t in payload["transactions"]] == ["Supermarket", "Café Lumière"], kind


def test_transaction_details(tools):
    payload = call(tools, "gnucash_transactions", query="opening balances")
    [opening] = payload["transactions"]
    assert opening["date"] == "2024-01-01" and opening["currency"] == "USD"
    splits = {s["account"]: s for s in opening["splits"]}
    assert splits["Assets:Euro Savings"] == {"account": "Assets:Euro Savings", "amount": "500.00", "value": "550.00",
                                            "commodity": "EUR", "reconciled": "cleared"}
    assert splits["Assets:Yen Wallet"]["amount"] == "10000"
    assert "unbalanced_by" not in opening
    [void] = call(tools, "gnucash_transactions", query="refund")["transactions"]
    assert void["voided"] == "Entered twice"
    assert {s["reconciled"] for s in void["splits"]} == {"voided"}
    [coffee] = call(tools, "gnucash_transactions", query="coffee")["transactions"]
    assert coffee["unbalanced_by"] == "3.00"


@pytest.mark.parametrize("query", ["cafe lumiere", "LUMIÈRE café", "croissants", "breakfast ana", "9"])
def test_query_matches_description_notes_memo_and_number(tools, query):
    found = call(tools, "gnucash_transactions", query=query)["transactions"]
    assert "Café Lumière" in [t["description"] for t in found]
    if query != "9":
        assert len(found) == 1
        [cafe] = found
        assert (cafe["num"], cafe["notes"]) == ("9", "Breakfast with Ana")
        assert cafe["splits"][0]["memo"] == "croissants"


def test_dates_subaccounts_and_pages(tools):
    january = call(tools, "gnucash_transactions", **{"from": "2024-01-15", "to": "2024-01-31"})
    assert [t["description"] for t in january["transactions"]] == ["Supermarket", "Café Lumière", "Salary January"]
    broker = call(tools, "gnucash_transactions", account="Brokerage", subaccounts=True, newest_first=False)
    assert [t["description"] for t in broker["transactions"]] == [
        "Buy ACME", "ACME 2-for-1 split", "XYZ split before any shares", "Buy XYZ Fund"]
    assert "amount" not in broker["transactions"][0]  # several accounts: no single running balance
    assert call(tools, "gnucash_transactions", account="Brokerage")["total"] == 0
    acme = call(tools, "gnucash_transactions", account="ACME", newest_first=False)
    assert [(t["amount"], t["balance"]) for t in acme["transactions"]] == [("10.0000", "10.0000"), ("10.0000", "20.0000")]
    xyz = call(tools, "gnucash_transactions", account="XYZ Fund", newest_first=False)
    assert [t["balance"] for t in xyz["transactions"]] == ["0.000", "20.000"]
    page = call(tools, "gnucash_transactions", limit=4)
    assert page["total"] == 15 and page["next_offset"] == 4
    assert page["transactions"][0]["description"] == "Rent in advance"
    assert call(tools, "gnucash_transactions", query="template")["total"] == 0


def test_account_names_and_input_errors(tools):
    assert call(tools, "gnucash_transactions", account="assets:checking")["account"] == "Assets:Checking"
    assert "no account 'Nowhere'" in call(tools, "gnucash_transactions", account="Nowhere")["error"]
    assert call(tools, "gnucash_transactions", subaccounts=True)["error"] == "subaccounts goes with account"
    assert "limit must be an integer" in call(tools, "gnucash_transactions", limit=0)["error"]
    assert "limit must be an integer" in call(tools, "gnucash_accounts", limit=True)["error"]
    assert "query must be a non-empty string" in call(tools, "gnucash_transactions", query="  ")["error"]
    assert "from must be a date" in call(tools, "gnucash_transactions", **{"from": "yesterday"})["error"]
    assert "newest_first must be true or false" in call(tools, "gnucash_transactions", newest_first="no")["error"]
    assert "book" in call(tools, "gnucash_accounts", book="other")["error"]


def test_ambiguous_account_name(plugin, tmp_path):
    spec = household()
    spec.accounts.append(Acct(g("cash2"), "Checking", "BANK", USD, g("liab")))
    tools = make_tools(plugin, {"books": [str(write(spec, tmp_path, "xml"))]})
    error = call(tools, "gnucash_transactions", account="checking")["error"]
    assert "ambiguous" in error and "Assets:Checking" in error and "Liabilities:Checking" in error


# --- Discovery and refusals -------------------------------------------------------------------

def test_folders_skip_backups_and_several_books_need_a_name(plugin, tmp_path):
    write(household(), tmp_path, "xml")
    write(manual(), tmp_path, "sqlite", "currency_main3")
    (tmp_path / "household.20240630120000.gnucash").write_bytes((tmp_path / "household.gnucash").read_bytes())
    (tmp_path / "household.gnucash.20240630120000.log").write_text("log")
    (tmp_path / "notes.txt").write_text("not a book")
    tools = make_tools(plugin, {"books": [str(tmp_path), str(tmp_path / "missing.gnucash")]})
    listed = call(tools, "gnucash_list")
    assert [b["book"] for b in listed["books"]] == ["currency_main3", "household"]
    assert listed["problems"] == [f"{tmp_path / 'missing.gnucash'}: not found"]
    assert "several books are configured" in call(tools, "gnucash_accounts")["error"]
    assert rows(call(tools, "gnucash_accounts", book="currency_main3"))["Assets"]["total"] == "21995.61"


def test_open_in_gnucash(plugin, tmp_path):
    xml = write(household(), tmp_path, "xml")
    (tmp_path / "household.gnucash.LCK").write_text("")
    sql = write_sqlite(manual(), tmp_path / "currency_main3.gnucash", lock=True)
    tools = make_tools(plugin, {"books": [str(xml), str(sql)]})
    assert [b.get("open_in_gnucash") for b in call(tools, "gnucash_list")["books"]] == [True, True]


@pytest.mark.parametrize("content,message", [
    (b'<?xml version="1.0"?><!DOCTYPE gnc-v2 [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;">]><gnc-v2>&b;</gnc-v2>',
     "declares a document type"),
    (b'<?xml version="1.0"?>\n<gnc><ledger-data/></gnc>', "GnuCash 1.x"),
    (b'<?xml version="1.0"?>\n<html><body/></html>', "not a GnuCash book"),
    (b'<?xml version="1.0"?>\n<gnc-v2><gnc:book', "not valid XML"),
    (b'<?xml version="1.0"?>\n<gnc-v2></gnc-v2>', "no GnuCash accounts"),
    (b"\x00\x01binary", "not a GnuCash book"),
    (gzip.compress(b'<?xml version="1.0"?>\n<gnc-v2>')[:-8], "household.gnucash"),
])
def test_unreadable_books_are_reported(plugin, tmp_path, content, message):
    path = tmp_path / "household.gnucash"
    path.write_bytes(content)
    payload = call(make_tools(plugin, {"books": [str(path)]}), "gnucash_list")
    assert payload["books"] == []
    [problem] = payload["problems"]
    assert message in problem


def test_sqlite_without_gnucash_tables(plugin, tmp_path):
    import sqlite3
    path = tmp_path / "other.gnucash"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE notes (x)")
    db.commit()
    db.close()
    [problem] = call(make_tools(plugin, {"books": [str(path)]}), "gnucash_list")["problems"]
    assert "not a GnuCash database" in problem


@pytest.mark.parametrize("suffix", ["-journal", "-wal"])
def test_a_book_being_written_is_not_read(plugin, tmp_path, suffix):
    path = write(household(), tmp_path, "sqlite")
    (tmp_path / f"household.gnucash{suffix}").write_bytes(b"pending")
    [problem] = call(make_tools(plugin, {"books": [str(path)]}), "gnucash_list")["problems"]
    assert "GnuCash is writing this book right now" in problem


def test_wal_book_is_read_without_writing(plugin, tmp_path):
    import sqlite3
    path = write(household(), tmp_path, "sqlite")
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.close()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["household.gnucash"]
    before = path.read_bytes()
    tools = make_tools(plugin, {"books": [str(path)]})
    assert rows(call(tools, "gnucash_accounts"))["Assets"]["total"] == "3882.62"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["household.gnucash"]  # no -wal or -shm made
    assert path.read_bytes() == before


@pytest.mark.parametrize("kind", FORMATS)
def test_oversized_books_are_not_read(plugin, books_module, tmp_path, monkeypatch, kind):
    path = write(household(), tmp_path, kind)
    monkeypatch.setattr(books_module, "MAX_BOOK_BYTES", 4096)
    monkeypatch.setattr(books_module, "READ_CHUNK", 1024)
    [problem] = call(make_tools(plugin, {"books": [str(path)]}), "gnucash_list")["problems"]
    assert "MB" in problem and "not read" in problem


# --- No network, no writes ----------------------------------------------------------------------

def _snapshot(folder: Path):
    return {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns) for p in folder.iterdir()}


def _run_everything(tools):
    results = [call(tools, "gnucash_list")]
    for book in [b["book"] for b in results[0]["books"]]:
        results.append(call(tools, "gnucash_accounts", book=book, include_hidden=True))
        results.append(call(tools, "gnucash_accounts", book=book, as_of="2024-06-30"))
        results.append(call(tools, "gnucash_transactions", book=book, limit=100))
        results.append(call(tools, "gnucash_transactions", book=book, account="Assets", subaccounts=True))
    return results


def test_nothing_goes_over_the_network_and_nothing_is_written(plugin, tmp_path, monkeypatch):
    for kind in FORMATS:
        write(household(), tmp_path, kind, f"household-{kind}")
    (tmp_path / "household-xml.gnucash.LCK").write_text("")

    def refuse(*args, **kwargs):
        raise AssertionError("network used")
    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    before = _snapshot(tmp_path)
    results = _run_everything(make_tools(plugin, {"books": [str(tmp_path)]}))
    assert len(results) == 13 and not any("error" in r for r in results)
    assert _snapshot(tmp_path) == before


# --- Rules ported from GnuCash, directly ---------------------------------------------------------

def test_dates_are_parsed_as_gnucash_does(books_module):
    utc = lambda text: books_module.parse_time(text)
    assert utc("2024-01-01 10:59:00 +0000") == 1704106740
    assert utc("2024-01-01 10:59:00") == 1704106740
    assert utc("20240101105900") == 1704106740
    assert utc("2024-01-01 16:29:00 +0530") == 1704106740
    assert utc("2024-01-01 05:59:00 -0500") == 1704106740
    assert utc("2024-01-01 10:59:00 +0030") == 1704106740  # offsets under an hour are read as UTC
    assert utc("2024-01-01 10:59:00.250 +0000") == 1704106740
    assert utc("not a date") is None and utc("2024-02-30 10:59:00") is None


def test_numbers_and_rounding(books_module, library):
    assert books_module.numeric("-4550/100") == F("-45.5")
    assert books_module.numeric("7") == 7 and books_module.numeric("3/0") == 0
    with pytest.raises(books_module.BookError):
        books_module.numeric("1.5")
    # convert_amount_at_date rounds to even; the Total column adds rounding half away from zero.
    assert library.round_to(F("0.125"), 100, half_up=False) == F("0.12")
    assert library.round_to(F("0.125"), 100, half_up=True) == F("0.13")
    assert library.round_to(F("-0.125"), 100, half_up=True) == F("-0.13")
    assert library.amount(F("2.5"), 100) == "2.50" and library.amount(F(1, 3), 100) == "0.33"
    assert library.amount(F(1, 8), 100) == "0.125"  # finer than a cent, but exact: kept
    assert library.amount(F(-2, 3), 100) == "-0.67"
    assert library.price_text(F("1.1867")) == "1.1867" and library.price_text(F(1, 3)) == "0.3333333333"
    assert library.amount(F("-0.05"), 100) == "-0.05" and library.amount(F(7), 1) == "7"


def test_numbers_order_as_gnucash_compares_them(library):
    order = lambda a, b: library._order_num(a, b)
    assert order("9", "101") < 0 and order("101", "9") > 0
    assert order("10a", "10b") < 0  # equal numbers: the rest decides
    assert order("abc", "9") > 0 and order("", "1") < 0  # strings compare as strings


# --- Real books ---------------------------------------------------------------------------------

def _real_paths():
    value = os.environ.get("GNUCASH_BOOKS_REAL", "")
    return [p for p in value.split(os.pathsep) if p]


@pytest.mark.skipif(not _real_paths(), reason="set GNUCASH_BOOKS_REAL to GnuCash books or folders")
def test_real_books(plugin, library):
    tools = make_tools(plugin, {"books": _real_paths()})
    listed = call(tools, "gnucash_list")
    assert listed["books"], listed
    for summary in listed["books"]:
        book_id = summary["book"]
        accounts = call(tools, "gnucash_accounts", book=book_id, include_hidden=True, limit=500)
        assert "error" not in accounts, accounts
        lib = library.Library([Path(summary["path"])], "none")
        book = lib.open(book_id)
        splits = library.account_splits(book)
        # Each account's balance is the sum of its splits, stock splits aside.
        for guid, entries in splits.items():
            if any(s.stock_split for _, s in entries):
                continue
            assert library.running_balances(entries)[0] == sum((s.quantity for _, s in entries), F(0))
        transactions = call(tools, "gnucash_transactions", book=book_id, limit=100)
        assert "error" not in transactions
        assert transactions["total"] == summary["transactions"]
