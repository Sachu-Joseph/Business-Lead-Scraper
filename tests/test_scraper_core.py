import csv
from unittest.mock import Mock

from config import MAX_WORKERS, OUTPUT_FILE, REQUEST_TIMEOUT
from main import save_csv, verify_candidate
from scraper.extractor import extract_contacts
from scraper.scorer import calculate_score
from scraper.search import normalize_category
from utils.helpers import is_fake_phone, normalize_url, spreadsheet_safe_value


def test_existing_configuration_and_normalization_contract():
    assert OUTPUT_FILE == "data/business_leads.csv"
    assert REQUEST_TIMEOUT > 0
    assert MAX_WORKERS > 0
    assert normalize_url("example.com/contact") == "https://example.com"
    assert normalize_category("coffee shop") == "cafe"
    assert is_fake_phone("1111111111")
    assert not is_fake_phone("+91 98765 43211")


def test_extractor_reads_public_business_schema_without_network():
    html = """
    <html>
      <head>
        <title>Example Cafe</title>
        <script type="application/ld+json">
          {
            "@context": "https://schema.org",
            "@type": "CafeOrCoffeeShop",
            "name": "Example Cafe",
            "telephone": "+91 98765 43210",
            "email": "hello@acmecafe.com",
            "address": {
              "@type": "PostalAddress",
              "streetAddress": "10 Main Road",
              "addressLocality": "Chennai"
            }
          }
        </script>
      </head>
      <body><h1>Example Cafe</h1><p>Coffee shop in Chennai</p></body>
    </html>
    """

    result = extract_contacts(html, url="https://public.example/")

    assert result["business_name"] == "Example Cafe"
    assert result["phone"] == "9876543210"
    assert result["email"] == "hello@acmecafe.com"
    assert "Chennai" in result["address"]


def test_candidate_verification_preserves_website_contact_flow(monkeypatch):
    class FakeResponse:
        status_code = 200
        url = "https://public.example/"
        text = """
        <html>
          <head><title>Example Cafe</title></head>
          <body>
            <h1>Example Cafe</h1>
            <p>Cafe in Chennai</p>
            <a href="tel:+919876543211">Call</a>
            <a href="mailto:hello@acmecafe.com">Email</a>
          </body>
        </html>
        """

    monkeypatch.setattr("main.safe_get", Mock(return_value=FakeResponse()))
    lead = verify_candidate(
        {
            "business_name": "Example Cafe",
            "website": "https://public.example/",
            "source": "test",
            "_category_verified": True,
            "_location_verified": True,
        },
        "Cafe",
        "Chennai",
    )

    assert lead is not None
    assert lead["business_name"] == "Example Cafe"
    assert lead["phone"] == "9876543211"
    assert lead["email"] == "hello@acmecafe.com"
    assert lead["website"] == "https://public.example"
    assert lead["verification_status"] == "verified"


def test_score_reports_the_factors_that_contributed():
    score, priority, reasons, opportunities, lead_type = calculate_score({
        "website_status": "broken",
        "mobile_friendly": False,
        "booking": False,
        "whatsapp": False,
    })

    assert score > 0
    assert priority in {"HOT", "WARM", "COLD"}
    assert "Website is broken" in reasons
    assert "Website redesign" in opportunities
    assert lead_type == "Website Redesign"


def test_csv_keeps_six_columns_and_escapes_formula_values(tmp_path, monkeypatch):
    output = tmp_path / "leads.csv"
    monkeypatch.setattr("main.OUTPUT_FILE", output)

    assert save_csv([{
        "business_name": '=HYPERLINK("https://bad.example","click")',
        "category": "Cafe",
        "website": "https://example.com",
        "phone": "+123",
        "address": '@SUM(1,2), "Unit 4"\nSecond line',
        "email": None,
    }])

    with output.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        rows = list(reader)

    assert reader.fieldnames == [
        "business_name",
        "category",
        "website",
        "phone",
        "address",
        "email",
    ]
    assert rows[0]["business_name"].startswith("'=")
    assert rows[0]["address"].startswith("'@")
    assert rows[0]["email"] == ""
    assert rows[0]["phone"] == "+123"
    assert spreadsheet_safe_value("\t=1+1") == "'\t=1+1"
    assert spreadsheet_safe_value("+CMD|calc") == "'+CMD|calc"


def test_csv_rows_remain_parseable_when_values_contain_delimiters(tmp_path, monkeypatch):
    output = tmp_path / "quoted.csv"
    monkeypatch.setattr("main.OUTPUT_FILE", output)

    assert save_csv([{
        "business_name": 'Cafe, "Example"',
        "category": "Cafe",
        "website": "https://example.com",
        "phone": "9876543210",
        "address": "10 Main Road\nChennai",
        "email": "hello@example.com",
    }])

    with output.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))
    assert rows[0]["business_name"] == 'Cafe, "Example"'
    assert rows[0]["address"] == "10 Main Road Chennai"
