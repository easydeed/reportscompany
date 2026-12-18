"""LR-026 §4: the SiteX double's property. One fixed home, at whatever street and
city/ZIP the search named, so a journey can type any address in the fixture area.

No owner name: journeys never need one, and the record-owner field is the one
the product must not substitute for the requester (D-116, D-155).
"""
FIPS = "06059"          # Orange County, CA
APN = "E2E-000-001"


def profile(street, last_line):
    parts = [p.strip() for p in (last_line or "").replace(",", " ").split()]
    zip_code = next((p for p in parts if p.isdigit() and len(p) == 5), "92602")
    city = " ".join(p for p in parts if not p.isdigit() and p.upper() != "CA") or "Irvine"
    street = (street or "5 Fixture Lane").strip()
    return {"Feed": {"PropertyProfile": {
        "SiteAddress": street, "SiteCity": city, "SiteState": "CA", "SiteZip": zip_code,
        "SiteAddressCityState": f"{street}, {city}, CA {zip_code}",
        "CountyName": "Orange", "APN": APN, "FIPS": FIPS,
        "PropertyCharacteristics": {"Bedrooms": "3", "Baths": "2.5", "BuildingArea": "1850",
                                    "LotSize": "6000", "YearBuilt": "1998",
                                    "UseCode": "Single Family Residential"},
        "SaleLoanInfo": {"SalesPrice": "910000", "TransferDate": "20210615", "PricePerSQFT": "491.89"},
        "AssessmentTaxInfo": {"AssessedValue": "820000", "TaxAmount": "9100.00", "TaxYear": "2026"},
        "LegalDescriptionInfo": {"LegalBriefDescription": "LR-026 FIXTURE TRACT LOT 1"},
    }}}
