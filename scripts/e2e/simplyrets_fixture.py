"""LR-026 §4: the SimplyRETS double's listings. Fixed numbers, dates relative to today.

The double answers GET /properties for any area: every listing carries the city
(`q`/`cities`) or ZIP (`postalCodes`) that was asked for, so a report names the
area the customer chose. Prices, sizes and counts never change, so a journey can
spot-check known totals:

  Closed   10 sales, close prices $800,000 .. $1,250,000 in $50,000 steps
           (median $1,025,000), closed 2..20 days ago
  Active   14 listings, list prices $900,000 .. $1,420,000 in $40,000 steps
  Pending   3 listings

Listings have no photos, so nothing asks a photo host for anything.
"""
from datetime import datetime, timedelta, timezone

CLOSED, ACTIVE, PENDING = 10, 14, 3
CLOSED_MEDIAN = 1_025_000


def _iso(d):
    return d.strftime("%Y-%m-%dT08:00:00Z")


def _listing(n, status, city, zip_code, list_price, list_date, close=None):
    sqft = 1500 + 100 * (n % 10)
    row = {
        "mlsId": 900000 + n, "listingId": f"E2E{n:05d}",
        "listPrice": list_price, "originalListPrice": list_price,
        "listDate": _iso(list_date), "modified": _iso(list_date),
        "remarks": "LR-026 fixture listing.", "photos": [],
        "property": {"area": sqft, "bathsFull": 2, "bathsHalf": 1, "bedrooms": 3 + n % 3,
                     "subType": "SingleFamilyResidence", "subTypeText": "Single Family Residence",
                     "type": "RES", "lotSizeArea": 6000, "lotSizeAreaUnits": "Square Feet",
                     "yearBuilt": 1990 + n % 20, "garageSpaces": 2, "stories": 2},
        "mls": {"status": status, "daysOnMarket": 20 + n % 10, "area": city,
                "originalEntryTimestamp": _iso(list_date), "originatingSystemName": "E2E"},
        "address": {"full": f"{100 + n} Fixture Street", "streetName": "Fixture",
                    "streetNumberText": str(100 + n), "streetNumber": 100 + n, "city": city,
                    "state": "CA", "postalCode": zip_code, "country": "United States", "unit": None},
        "geo": {"lat": None, "lng": None, "county": "Orange", "marketArea": city},
        "school": {}, "association": {"fee": 0}, "tax": {}, "office": {"name": "E2E Fixture Realty"},
        "sales": None, "coAgent": None, "specialListingConditions": "Standard",
        "internetAddressDisplay": True, "internetEntireListingDisplay": True, "ownership": "None",
    }
    if close:
        close_date, close_price = close
        row["sales"] = {"closeDate": _iso(close_date), "closePrice": close_price,
                        "contractDate": _iso(close_date - timedelta(days=21))}
    return row


def listings(statuses, city, zip_code, today=None):
    today = today or datetime.now(timezone.utc)
    rows = []
    if "Closed" in statuses:
        for i in range(CLOSED):
            closed = today - timedelta(days=2 + 2 * i)
            rows.append(_listing(i, "Closed", city, zip_code, 790_000 + 50_000 * i,
                                 closed - timedelta(days=45), (closed, 800_000 + 50_000 * i)))
    if "Active" in statuses:
        for i in range(ACTIVE):
            rows.append(_listing(100 + i, "Active", city, zip_code, 900_000 + 40_000 * i,
                                 today - timedelta(days=5 + i)))
    if "Pending" in statuses or "ActiveUnderContract" in statuses:
        for i in range(PENDING):
            rows.append(_listing(200 + i, "Pending", city, zip_code, 950_000 + 25_000 * i,
                                 today - timedelta(days=30 + i)))
    return rows
