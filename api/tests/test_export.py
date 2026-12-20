import io
import shutil
import subprocess

import pytest
from openpyxl import load_workbook

from app.export.xlsx import COMPANY_HEADERS, CONTACT_HEADERS, EXPECTED_SHEETS, verify_workbook


def _export(client) -> bytes:
    client.post("/companies/seed")
    cid = client.post("/contacts", json={
        "company": "Razorpay", "first_name": "Priya", "persona": "recruiter", "hook": "payments team",
    }).json()["id"]
    client.patch(f"/contacts/{cid}", json={"status": "sent"})
    r = client.get("/export/tracker.xlsx")
    assert r.status_code == 200
    return r.content


def test_workbook_has_four_sheets_with_expected_headers(client):
    data = _export(client)
    wb = load_workbook(io.BytesIO(data))
    assert wb.sheetnames == EXPECTED_SHEETS

    companies = wb["🏢 Company Tracker"]
    assert [c.value for c in companies[2]] == COMPANY_HEADERS
    assert companies.max_row == 2 + 50  # all 50 seeded companies

    outreach = wb["✉️ Outreach Tracker"]
    assert [c.value for c in outreach[2]] == CONTACT_HEADERS
    assert outreach["B4"].value == "Priya"                      # row 3 is the sample row
    assert outreach.cell(row=4, column=12).value.startswith("=IF(K4")  # Days Since Sent
    assert outreach["H1"].value == "=IFERROR(F1/D1,0)"          # reply-rate guard
    assert outreach["H1"].number_format == "0.0%"


def test_workbook_passes_broken_formula_scan(client):
    verify_workbook(_export(client))  # raises on #REF!/#NAME? or wrong sheets


def test_sending_requires_explicit_human_approval(client):
    """The ethics rail, re-pointed.

    This used to assert that no send route existed at all. Sending is now a
    real feature, so the invariant worth defending moved: a draft must never
    leave the building without a human approving it, and the daily cap must
    be enforced server-side rather than by whatever client is calling.
    """
    client.post("/companies/seed")
    cid = client.post("/contacts", json={
        "company": "Razorpay", "first_name": "Priya", "persona": "recruiter",
        "hook": "payments team", "email": "priya@razorpay.com",
    }).json()["id"]

    from app.db import OutreachDraft, SessionLocal
    with SessionLocal() as s:
        row = OutreachDraft(contact_id=cid, template_version="A", subject="s",
                            body="b", status="queued", to_email="priya@razorpay.com")
        s.add(row)
        s.commit()
        draft_id = row.id

    # An unapproved draft cannot be sent, even though Gmail is unconfigured —
    # the 409 must come from the gate, before any transport is touched.
    r = client.post(f"/outreach/send/{draft_id}")
    assert r.status_code == 409
    assert "approve" in r.json()["detail"].lower()

    # The cap is reported by the API, not assumed by the UI.
    budget = client.get("/outreach/send-budget").json()
    assert budget["daily_cap"] >= 1
    assert budget["remaining"] <= budget["daily_cap"]
    assert budget["gmail_configured"] is False


@pytest.mark.skipif(shutil.which("soffice") is None, reason="LibreOffice not installed")
def test_libreoffice_recalc(client, tmp_path):
    path = tmp_path / "tracker.xlsx"
    path.write_bytes(_export(client))
    subprocess.run(
        ["soffice", "--headless", "--convert-to", "xlsx", "--outdir", str(tmp_path / "out"), str(path)],
        check=True, timeout=120,
    )
    recalced = load_workbook(tmp_path / "out" / "tracker.xlsx", data_only=True)
    for ws in recalced.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                assert not (isinstance(cell.value, str) and cell.value.startswith("#")), \
                    f"{ws.title}!{cell.coordinate} = {cell.value}"
