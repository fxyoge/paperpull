"""Bank statement gateway fixtures, with invented account ids and document ids."""
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paperpull_core import storage as core_storage
import schwab_docs as docs
import schwab_site as site


PAGE = SimpleNamespace(url="https://client.schwab.com/retail/accounts/statements/#/")
CHECKING = "1111222233"
SAVINGS = "4444555566"
BROKERAGE = "77778888"


def bank_account(account_id, nickname):
    return {
        "id": account_id, "nickName": nickname, "accountName": "",
        "affiliateAccountType": 10, "bankingAccountType": 5,
        "accountType": 0, "accountStatus": 0, "isIncludeInList": True,
    }


def accounts_answer(brokerage=True, savings=True):
    selector = {
        "bankingAccountList": {
            "checkingAccounts": [bank_account(CHECKING, "Checking")],
            "savingAccounts": [bank_account(SAVINGS, "")] if savings else [],
            "oclAccounts": [], "palAccounts": [], "salAccounts": [],
        },
    }
    if brokerage:
        selector["brokerageAccountList"] = {
            "brokerageAccounts": [{"id": BROKERAGE, "nickName": "Trading",
                                    "accountType": "B"}],
            "viewOnlyAccounts": [],
        }
    return {"status": 200, "body": {"accountSelectorData": selector}}


def statement(account_id, banking=True):
    return {
        "documentId": "DOC-" + account_id,
        "documentName": "Bank Statement" if banking else "Brokerage Statement",
        "type": "Statements",
        "onDemandDocumentType": "BankStatements" if banking else "Statements",
        "date": "09/30/2026",
        # Schwab formats the display with a hyphen, while the selector and
        # schwab-client-ids header use the unformatted digits.
        "accountDisplayName": account_id[:4] + "-" + account_id[4:],
        "downloadOptions": ["PDF"],
        "insertFormNumbers": [],
    }


class Gateway:
    def __init__(self, monkeypatch, accounts=None):
        self.accounts = accounts if accounts is not None else accounts_answer()
        self.calls = []
        monkeypatch.setattr(site, "_gateway_call", self.call)

    def call(self, _page, url, headers, post_body=None):
        self.calls.append((url, headers, post_body))
        if url == site.API["accounts"]:
            return self.accounts
        account_id = headers["schwab-client-ids"]
        banking = url.startswith(site.API["bank_documents"] + "?")
        assert banking == (account_id in (CHECKING, SAVINGS))
        return {"status": 200, "body": {"documents": [statement(account_id, banking)]}}


def test_bank_only_sign_in_and_numeric_account_type(monkeypatch):
    Gateway(monkeypatch, accounts_answer(brokerage=False))
    accounts = site.list_accounts(PAGE)
    assert [(a["account_id"], a["banking"], a["label"], a["account_type"]) for a in accounts] == [
        (CHECKING, True, "Checking (...2233)", 0),
        (SAVINGS, True, "Savings (...5566)", 0),
    ]


def test_mixed_accounts_use_separate_document_routes(monkeypatch):
    gateway = Gateway(monkeypatch)
    documents = site.collect_documents(PAGE)
    assert [(d["account_id"], d["banking"], d["category"]) for d in documents] == [
        (BROKERAGE, False, "Statement"),
        (CHECKING, True, "Statement"),
        (SAVINGS, True, "Statement"),
    ]
    assert documents[1]["on_demand_type"] == "BankStatements"
    assert documents[1]["account"] == "Checking (...2233)"
    assert len(gateway.calls) == 4
    for (url, headers, body), account_id in zip(gateway.calls[2:], (CHECKING, SAVINGS)):
        assert url.startswith(site.API["bank_documents"] + "?")
        assert "documentTypes=STATEMENTS&timeFrame=Last10Years" in url
        assert "documentTypes=TAXFORMS" not in url
        assert "isNonAllianceAccountAvailable" not in url
        assert headers == {"schwab-client-ids": account_id}
        assert body is None


def test_a_malformed_bank_list_stops_even_with_brokerage_accounts(monkeypatch):
    answer = accounts_answer()
    answer["body"]["accountSelectorData"]["bankingAccountList"]["checkingAccounts"] = {
        "id": CHECKING,
    }
    Gateway(monkeypatch, answer)
    with pytest.raises(site.ListStopped):
        site.list_accounts(PAGE)


def test_an_account_id_in_both_banking_and_brokerage_is_not_guessed(monkeypatch):
    answer = accounts_answer()
    answer["body"]["accountSelectorData"]["bankingAccountList"]["checkingAccounts"][0]["id"] = BROKERAGE
    Gateway(monkeypatch, answer)
    with pytest.raises(site.ListStopped):
        site.list_accounts(PAGE)


@pytest.mark.parametrize("body", [
    {},
    {"documents": [{"accountDisplayName": BROKERAGE}]},
    {"documents": [{"accountDisplayName": 1234}]},
    {"documents": ["not a document"]},
])
def test_bank_list_refuses_an_unreadable_or_wrong_account_answer(monkeypatch, body):
    monkeypatch.setattr(site, "_gateway_call", lambda *_: {"status": 200, "body": body})
    with pytest.raises(site.ListStopped):
        site.list_documents(PAGE, [{"account_id": CHECKING, "charitable": False, "banking": True}])


def test_empty_bank_statement_list_is_valid(monkeypatch):
    monkeypatch.setattr(site, "_gateway_call", lambda *_: {"status": 200, "body": {"documents": []}})
    assert site.list_documents(PAGE, [{"account_id": CHECKING, "charitable": False, "banking": True}]) == []


@pytest.mark.parametrize("banking", [True, False])
def test_download_body_matches_the_viewer(monkeypatch, banking):
    account_id = CHECKING if banking else BROKERAGE
    row = statement(account_id, banking)
    sent = []
    monkeypatch.setattr(site, "_get_token", lambda *_: "test-token")
    monkeypatch.setattr(site.intake, "evaluate", lambda _p, _js, args: sent.append(args) or {"status": 200})
    assert site.fetch_pdf(PAGE, row) == (200, b"")
    expected = {"documentId": row["documentId"], "documentName": row["documentName"],
                "documentType": row["onDemandDocumentType"]}
    if not banking:
        expected["downloadFileType"] = "PDF"
    assert sent[0]["body"] == expected
    assert sent[0]["url"] == site.API["download"]


def test_bank_download_re_resolves_via_banking_and_keeps_history(tmp_path, monkeypatch):
    for name in ("_SPEC", "_FILENAME_PATTERN", "_PATTERN_OWNER", "_FILENAME_OWNER"):
        monkeypatch.setattr(core_storage, name, getattr(core_storage, name))
    config = json.loads((Path(docs.__file__).parent / "config.example.json").read_text())
    out = tmp_path / "out"
    config.update({
        "owner": "Test Owner", "output_dir": str(out),
        "profile_dir": str(tmp_path / "profile"), "cdp_url": "http://127.0.0.1:9",
        "delay_min_seconds": 0, "delay_max_seconds": 0, "default_start_date": "",
    })
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(config))
    monkeypatch.setattr(docs.App, "page", lambda app: PAGE)
    monkeypatch.setattr(docs.App, "_on_its_site", lambda app: PAGE)
    monkeypatch.setattr(docs.App, "check_session", lambda *_: None)
    monkeypatch.setattr(site, "ensure_statements", lambda *_: True)
    gateway = Gateway(monkeypatch, accounts_answer(savings=False))
    taken = []

    def fetch(_page, row):
        from pypdf import PdfWriter
        writer = PdfWriter()
        writer.add_blank_page(width=612, height=792)
        buf = io.BytesIO()
        writer.write(buf)
        taken.append(row["documentId"])
        return 200, buf.getvalue().ljust(4000, b" ")

    monkeypatch.setattr(site, "fetch_pdf", fetch)
    # First save the brokerage document as a previous version would.
    docs.main(["--config", str(cfg), "--all", "--yes", "--account", BROKERAGE[-4:]])
    history = out / "progress.json"
    previous = json.loads(history.read_text())
    for row in previous.values():
        row.pop("banking", None)
    history.write_text(json.dumps(previous))
    # Then discover both accounts and save only the new bank document.
    taken.clear()
    gateway.calls.clear()
    docs.main(["--config", str(cfg), "--all", "--yes"])
    assert taken == ["DOC-" + CHECKING]
    bank_calls = [url for url, _, _ in gateway.calls if url.startswith(site.API["bank_documents"] + "?")]
    assert len(bank_calls) == 2
    assert "fromDate=09/30/2026&toDate=09/30/2026" in bank_calls[-1]
    saved = json.loads(history.read_text())
    assert len(saved) == 2
    assert next(row for row in saved.values() if row["account_id"] == CHECKING)["banking"] is True
    assert all(row["downloaded_ok"] for row in saved.values())
    taken.clear()
    docs.main(["--config", str(cfg), "--all", "--yes"])
    assert taken == []
    assert len(list(out.rglob("*.pdf"))) == 2
