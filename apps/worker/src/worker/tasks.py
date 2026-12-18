from .app import celery
import os, re, time, json, psycopg, redis, hmac, hashlib, httpx, logging
from datetime import datetime, date, timedelta
import uuid

logger = logging.getLogger(__name__)
from psycopg import sql
from .vendors.simplyrets import fetch_properties
from .compute.extract import PropertyDataExtractor, baths_total
from .compute.validate import filter_valid
from .compute.calc import snapshot_metrics
from .cache import get as cache_get, set as cache_set
from .query_builders import (
    normalized_zips,
    build_params, build_market_snapshot, build_market_snapshot_closed,
    build_market_snapshot_pending, build_closed_history,
)
from .market_builder import HISTORY_REPORT_TYPES

#: The row ceiling for the twelve-month history fetch, and the value the
#: truncation flag is measured against. `SIMPLYRETS_MAX_RESULTS` (1000 by
#: default) is what `fetch_properties` would use anyway; naming it here means
#: the flag is compared with the number actually passed, rather than with a
#: default that could change underneath it.
TREND_HISTORY_FETCH_LIMIT = 1000
from .redis_utils import create_redis_connection
from . import theme_registry as _theme_registry
from .pdf_engine import render_pdf
from .email.send import send_schedule_email
from .report_builders import build_result_json
from . import scheduled_runs
from . import vendor_endpoints  # LR-026: the Resend origin (loopback double only under ENVIRONMENT=e2e)
from .scheduled_runs import OWNED, owned
from .utils.photo_proxy import proxy_report_photos_inplace
from .property_tasks.property_report import embed_images_as_base64
from .filter_resolver import compute_market_stats, resolve_filters, build_filters_label, elastic_widen_filters
from .sms import send_report_sms, report_sms_body, agent_notification_body
from . import consumer_delivery
from celery.exceptions import Retry
import boto3
from botocore.client import Config
from typing import Optional
from dataclasses import dataclass

# =============================================================================
# PROPERTY TYPE MAPPING — copied from property.py (API endpoint)
# Maps SiteX UseCode → SimplyRETS (type, subtype) for comp filtering
# =============================================================================

_PROPERTY_TYPE_MAP = {
    "sfr": ("residential", "SingleFamilyResidence"),
    "rsfr": ("residential", "SingleFamilyResidence"),
    "single family": ("residential", "SingleFamilyResidence"),
    "singlefamily": ("residential", "SingleFamilyResidence"),
    "single family residential": ("residential", "SingleFamilyResidence"),
    "residential": ("residential", "SingleFamilyResidence"),
    "pud": ("residential", "SingleFamilyResidence"),
    "condo": ("residential", "Condominium"),
    "condominium": ("residential", "Condominium"),
    "townhouse": ("residential", "Townhouse"),
    "th": ("residential", "Townhouse"),
    "townhome": ("residential", "Townhouse"),
    "duplex": ("multifamily", "Duplex"),
    "triplex": ("multifamily", "Triplex"),
    "quadplex": ("multifamily", "Quadruplex"),
    "quadruplex": ("multifamily", "Quadruplex"),
    "multi-family": ("multifamily", None),
    "multifamily": ("multifamily", None),
    "mobile": ("residential", "ManufacturedHome"),
    "mobilehome": ("residential", "ManufacturedHome"),
    "manufactured": ("residential", "ManufacturedHome"),
    "land": ("land", None),
    "vacant land": ("land", None),
    "commercial": ("commercial", None),
}

_POST_FILTER_ALLOWED_SUBTYPES = {
    "singlefamilyresidence": {"SingleFamilyResidence", "Detached"},
    "condominium": {"Condominium", "StockCooperative", "Attached"},
    "townhouse": {"Townhouse", "Attached"},
    "duplex": {"Duplex"},
    "triplex": {"Triplex"},
    "quadruplex": {"Quadruplex"},
    "manufacturedhome": {"ManufacturedHome", "ManufacturedOnLand", "MobileHome"},
}


def _resolve_simplyrets_type(sitex_use_code: Optional[str]) -> tuple:
    """Resolve SiteX UseCode → SimplyRETS (type, subtype). Defaults to SFR."""
    if not sitex_use_code:
        return ("residential", "SingleFamilyResidence")
    key = sitex_use_code.strip().lower()
    if key in _PROPERTY_TYPE_MAP:
        return _PROPERTY_TYPE_MAP[key]
    for pattern, mapping in _PROPERTY_TYPE_MAP.items():
        if pattern in key or key in pattern:
            return mapping
    logger.warning("Unknown SiteX UseCode '%s', defaulting to SFR", sitex_use_code)
    return ("residential", "SingleFamilyResidence")


# ─────────────────────────────────────────────────────────────────────────────
# LR-018 / D-377: AN ASKING PRICE IS NOT A SALE.
#
# The CMA comp builder wrote `closePrice or listPrice` as the price and a
# missing MLS status as "Closed", so a closed listing with no recorded close
# price entered the homeowner's range, median and $/sqft at what the seller
# ASKED. Same rule as the API (`services/simplyrets.comp_sale_fields`); keep the
# two in step.
# ─────────────────────────────────────────────────────────────────────────────
_SALE_STATUSES = ("closed", "sold")


def _positive_or_none(value):
    """The value when it is a positive number, else None (keeps its type)."""
    try:
        return value if float(value) > 0 else None
    except (TypeError, ValueError):
        return None


def _comp_sale_fields(listing: dict, searched_status: Optional[str] = "Closed") -> dict:
    """Status and prices for one raw SimplyRETS listing, without inventing either.

    status: the MLS status; when missing, "Closed" ONLY if a close price is
    recorded, else "" (unknown). price: a sale's recorded close price and
    nothing else; any other status's list price.
    """
    sales = listing.get("sales") or {}
    mls = listing.get("mls") or {}
    close_price = _positive_or_none(sales.get("closePrice"))
    list_price = _positive_or_none(listing.get("listPrice"))
    status = str(mls.get("status") or "").strip()
    if not status and close_price is not None:
        status = "Closed"
    if not status and searched_status and "," not in searched_status:
        # The CMA search asks for closed sales only; with no close price this
        # is still not usable (`_is_usable_comp`), but it is not "unknown".
        status = searched_status
    is_sale = status.lower() in _SALE_STATUSES
    return {
        "status": status,
        "price": close_price if is_sale else list_price,
        "close_price": close_price,
        "list_price": list_price,
    }


def _is_usable_comp(listing: dict) -> bool:
    """Not a comp: an unknown status, or a sale with no recorded sale price."""
    fields = _comp_sale_fields(listing)
    if not fields["status"]:
        return False
    if fields["status"].lower() in _SALE_STATUSES:
        return fields["close_price"] is not None
    return True


def _post_filter_by_property_type(listings: list, simplyrets_subtype: Optional[str]) -> list:
    """Post-filter SimplyRETS listings to match subject property type."""
    if not simplyrets_subtype:
        return listings
    allowed = _POST_FILTER_ALLOWED_SUBTYPES.get(simplyrets_subtype.lower())
    if not allowed:
        return listings
    filtered = []
    removed = 0
    for listing in listings:
        prop = listing.get("property", {})
        listing_subtype = prop.get("subType") or prop.get("subTypeText") or ""
        if not listing_subtype or listing_subtype in allowed:
            filtered.append(listing)
        else:
            removed += 1
    if removed > 0:
        logger.warning("Post-filter removed %d listings (wanted subtype: %s)", removed, simplyrets_subtype)
    return filtered


def requester_name(property_data) -> str:
    """Who asked for this report. Never who owns the house. (D-155, D-156)

    The consumer lead page collects a name and stores it on the report row as
    `requester_name`. Both delivery paths used `owner_name` instead — the
    assessor roll — so the email greeted a stranger with the record owner's
    first name and the agent's SMS named the record owner as the lead.

    THERE IS NO FALLBACK, AND THAT IS THE POINT. The only other name in scope
    is a third party's from public record; substituting it is the defect, not
    a graceful degradation. An unnamed requester gets no greeting, and the
    agent gets no name.

    A function rather than two `.get()` calls because the two sites disagreed
    with the form for months while looking perfectly ordinary, and because a
    guard can then assert that nothing in this file reads `owner_name` off a
    report row again.
    """
    return ((property_data or {}).get("requester_name") or "").strip()


def requester_first_name(property_data) -> str:
    """The greeting form. `""` when there is no name to greet."""
    full = requester_name(property_data)
    return full.split()[0] if full else ""


def safe_json_dumps(obj):
    """
    JSON serialization with datetime handling.
    Recursively converts datetime/date objects to ISO format strings.
    This ensures we never have JSON serialization errors.
    """
    def default_handler(o):
        if isinstance(o, (datetime, date)):
            return o.isoformat()
        raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")
    
    return json.dumps(obj, default=default_handler)


def resolve_recipients_to_emails(cur, account_id: str, recipients_raw: list) -> list:
    """
    Resolve typed recipients to a list of email addresses.

    Handles recipient types:
    - contact: {"type":"contact","id":"<contact_id>"} -> lookup from contacts table
    - sponsored_agent: {"type":"sponsored_agent","id":"<account_id>"} -> lookup from users/accounts
    - group: {"type":"group","id":"<group_id>"} -> expand members to contact/sponsored_agent and resolve
    - manual_email: {"type":"manual_email","email":"<email>"} -> use directly
    - Plain strings: Legacy format, treated as manual_email

    Returns a deduplicated list of valid email addresses.
    """
    emails: list[str] = []

    def add_contact_email(contact_id: str):
        cur.execute(
            """
            SELECT email
            FROM contacts
            WHERE id = %s::uuid AND account_id = %s::uuid
            """,
            (contact_id, account_id),
        )
        row = cur.fetchone()
        if row and row[0]:
            emails.append(row[0])
        else:
            print(f"⚠️  Contact {contact_id} not found or has no email")

    def add_sponsored_agent_email(agent_account_id: str):
        # Verify sponsorship
        cur.execute(
            """
            SELECT a.id::text
            FROM accounts a
            WHERE a.id = %s::uuid
              AND a.sponsor_account_id = %s::uuid
            """,
            (agent_account_id, account_id),
        )

        if cur.fetchone():
            # Get agent's primary email from users
            cur.execute(
                """
                SELECT u.email
                FROM users u
                WHERE u.account_id = %s::uuid
                ORDER BY u.created_at
                LIMIT 1
                """,
                (agent_account_id,),
            )
            row = cur.fetchone()
            if row and row[0]:
                emails.append(row[0])
            else:
                print(f"⚠️  Sponsored agent {agent_account_id} has no user email")
        else:
            print(f"⚠️  Sponsored agent {agent_account_id} not sponsored by {account_id}")

    for recipient_str in recipients_raw:
        try:
            # Try to parse as JSON
            if recipient_str.startswith("{"):
                recipient = json.loads(recipient_str)
                recipient_type = recipient.get("type")

                if recipient_type == "contact":
                    contact_id = recipient.get("id")
                    if contact_id:
                        add_contact_email(contact_id)

                elif recipient_type == "sponsored_agent":
                    agent_account_id = recipient.get("id")
                    if agent_account_id:
                        add_sponsored_agent_email(agent_account_id)

                elif recipient_type == "group":
                    group_id = recipient.get("id")
                    if group_id:
                        # Verify group belongs to this account and load members
                        cur.execute(
                            """
                            SELECT 1 FROM contact_groups
                            WHERE id = %s::uuid AND account_id = %s::uuid
                            """,
                            (group_id, account_id),
                        )
                        if not cur.fetchone():
                            print(f"⚠️  Group {group_id} not found for account {account_id}")
                            continue

                        cur.execute(
                            """
                            SELECT member_type, member_id::text
                            FROM contact_group_members
                            WHERE group_id = %s::uuid AND account_id = %s::uuid
                            """,
                            (group_id, account_id),
                        )
                        for member_type, member_id in cur.fetchall():
                            if member_type == "contact":
                                add_contact_email(member_id)
                            elif member_type == "sponsored_agent":
                                add_sponsored_agent_email(member_id)

                elif recipient_type == "manual_email":
                    # Use email directly
                    email = recipient.get("email")
                    if email:
                        emails.append(email)
                else:
                    print(f"⚠️  Unknown recipient type: {recipient_type}")
            else:
                # Legacy plain email string
                emails.append(recipient_str)

        except (json.JSONDecodeError, KeyError, TypeError) as e:
            print(f"⚠️  Error parsing recipient '{recipient_str}': {e}")
            # Treat as plain email if JSON parsing fails
            if "@" in recipient_str:
                emails.append(recipient_str)

    # Deduplicate and filter empties
    return list(set([e for e in emails if e and "@" in e]))

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
QUEUE_KEY = os.getenv("MR_REPORT_ENQUEUE_KEY", "mr:enqueue:reports")

# D-037. Two more lists, derived from the queue name so they follow it if it is
# ever renamed by env var.
#
#   PROCESSING — where an item lives between being taken off the queue and
#                being successfully handed to Celery. This is the whole fix:
#                `blpop` is destructive, so every failure between the pop and
#                the `.delay()` used to destroy the job. `blmove` makes the
#                same step ATOMIC and non-destructive, so a crash anywhere in
#                the window leaves the item recoverable rather than gone.
#
#   DEAD       — where an item goes when retrying it cannot help: a payload
#                that will not parse, or one that has exhausted its attempts.
#                A dead-letter list is not a nicety here. Re-queueing a
#                malformed payload forever is a poison-message loop, and
#                dropping it is the defect. It has to go somewhere a person
#                can look.
PROCESSING_KEY = f"{QUEUE_KEY}:processing"
DEAD_LETTER_KEY = f"{QUEUE_KEY}:dead"

# How many times a dispatch may fail before the job is given up on. Dispatch
# failures are usually a broker blip, which is exactly what a retry fixes;
# anything still failing on the third attempt is not transient.
MAX_DISPATCH_ATTEMPTS = int(os.getenv("BRIDGE_MAX_DISPATCH_ATTEMPTS", "3"))

# The key the attempt counter is carried under, inside the payload. Prefixed so
# it cannot collide with a field the producer owns.
ATTEMPTS_FIELD = "_bridge_attempts"
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/market_reports")
DEV_BASE = os.getenv("PRINT_BASE", "http://localhost:3000")
PDF_DIR = "/tmp/mr_reports"
os.makedirs(PDF_DIR, exist_ok=True)

# Cloudflare R2 Configuration
R2_ACCOUNT_ID = os.getenv("R2_ACCOUNT_ID", "")
R2_ACCESS_KEY_ID = os.getenv("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY = os.getenv("R2_SECRET_ACCESS_KEY", "")
R2_BUCKET_NAME = os.getenv("R2_BUCKET_NAME", "market-reports")
R2_ENDPOINT = f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com" if R2_ACCOUNT_ID else ""

def upload_to_r2(local_path: str, s3_key: str) -> str:
    """
    Upload file to Cloudflare R2 and return presigned URL.
    
    Args:
        local_path: Local file path to upload
        s3_key: S3 key (e.g., "reports/account-id/run-id.pdf")
    
    Returns:
        Presigned URL valid for 7 days
    """
    if not all([R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY]):
        # Fallback for local dev: return local file URL
        print("⚠️  R2 credentials not set, skipping upload")
        from worker.utils import dev_files  # LR-026: a link that opens
        return dev_files.store(local_path, s3_key)
    
    # Create R2 client (S3-compatible)
    s3_client = boto3.client(
        's3',
        endpoint_url=R2_ENDPOINT,
        aws_access_key_id=R2_ACCESS_KEY_ID,
        aws_secret_access_key=R2_SECRET_ACCESS_KEY,
        region_name='auto',  # R2 uses 'auto' region
        config=Config(signature_version='s3v4')
    )
    
    # Upload file
    print(f"☁️  Uploading to R2: {s3_key}")
    with open(local_path, 'rb') as f:
        s3_client.upload_fileobj(
            f,
            R2_BUCKET_NAME,
            s3_key,
            ExtraArgs={'ContentType': 'application/pdf'}
        )
    
    # Generate presigned URL (7 days)
    presigned_url = s3_client.generate_presigned_url(
        'get_object',
        Params={
            'Bucket': R2_BUCKET_NAME,
            'Key': s3_key
        },
        ExpiresIn=604800  # 7 days in seconds
    )
    
    print(f"✅ Uploaded to R2: {presigned_url[:100]}...")
    return presigned_url

@celery.task(name="ping")
def ping():
    return {"pong": True}


@celery.task(name="keep_alive_ping")
def keep_alive_ping():
    """
    Ping the API health endpoint to prevent Render cold starts.
    Runs every 5 minutes via Celery Beat.
    """
    import httpx
    
    # Use PRINT_BASE (which points to the frontend) or fall back to API_BASE
    # The frontend /api/health route is simpler than hitting the backend directly
    api_base = os.getenv("API_BASE_URL") or os.getenv("NEXT_PUBLIC_API_BASE") or "https://reportscompany.onrender.com"
    
    try:
        response = httpx.get(f"{api_base}/health", timeout=10.0)
        logger.info(f"Keep-alive ping: {response.status_code}")
        return {"ok": True, "status": response.status_code}
    except httpx.TimeoutException:
        logger.warning("Keep-alive ping timed out")
        return {"ok": False, "error": "timeout"}
    except Exception as e:
        logger.warning(f"Keep-alive ping failed: {e}")
        return {"ok": False, "error": str(e)}

def _sign(secret: str, body: bytes, ts: str) -> str:
    mac = hmac.new(secret.encode(), msg=(ts + ".").encode() + body, digestmod=hashlib.sha256)
    return "sha256=" + mac.hexdigest()

def _deliver_webhooks(account_id: str, event: str, payload: dict):
    with psycopg.connect(DATABASE_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute(f"SET LOCAL app.current_account_id TO '{account_id}'")
            cur.execute("SELECT id::text, url, secret FROM webhooks WHERE is_active=TRUE")
            hooks = cur.fetchall()
        conn.commit()

    if not hooks:
        return

    body = safe_json_dumps({"event": event, "timestamp": int(time.time()), "data": payload}).encode()
    for hook_id, url, secret in hooks:
        ts = str(int(time.time()))
        sig = _sign(secret, body, ts)
        started = time.perf_counter()
        status_code = None
        error = None
        try:
            with httpx.Client(timeout=5.0) as client:
                resp = client.post(
                    url,
                    content=body,
                    headers={
                        "Content-Type": "application/json",
                        "X-Market-Reports-Event": event,
                        "X-Market-Reports-Timestamp": ts,
                        "X-Market-Reports-Signature": sig,
                    },
                )
                status_code = resp.status_code
        except Exception as e:
            error = str(e)

        elapsed = int((time.perf_counter()-started)*1000)
        with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                # Convert dict to JSON string for JSONB column
                payload_json = body.decode()  # Already JSON from safe_json_dumps
                cur.execute("""
                  INSERT INTO webhook_deliveries (account_id, webhook_id, event, payload, response_status, response_ms, error)
                  VALUES (%s,%s,%s,%s::jsonb,%s,%s,%s)
                """, (account_id, hook_id, event, payload_json, status_code, elapsed, error))

def _fetch_affiliate_branding(cur, account_id: str) -> dict | None:
    """Fetch a single affiliate_branding row as a dict, or None."""
    cur.execute("""
        SELECT brand_display_name, logo_url, email_logo_url,
               primary_color, accent_color, rep_photo_url,
               contact_line1, contact_line2, website_url,
               footer_logo_url, email_footer_logo_url,
               COALESCE(branding_override, false) AS branding_override,
               -- D-060. NULL means this account has not set its own, and the
               -- render path falls back to the platform address attributed to
               -- TrendyReports rather than to this brand. Selected last so the
               -- positional indices above are untouched.
               postal_address
        FROM affiliate_branding
        WHERE account_id = %s::uuid
    """, (account_id,))
    row = cur.fetchone()
    if not row:
        return None
    return {
        "display_name": row[0], "logo_url": row[1],
        "email_logo_url": row[2], "primary_color": row[3],
        "accent_color": row[4], "rep_photo_url": row[5],
        "contact_line1": row[6], "contact_line2": row[7],
        "website_url": row[8],
        "footer_logo_url": row[9], "email_footer_logo_url": row[10],
        "branding_override": row[11],
        "postal_address": row[12],   # D-060
    }


def _resolve_email_brand(cur, account_id: str):
    """
    Resolve white-label brand and account_type for email sending.

    REGULAR accounts (sponsored or not) always use their own branding
    from the accounts table. No sponsor/affiliate fallback.

    INDUSTRY_AFFILIATE / TITLE_COMPANY use the affiliate_branding table
    (with company→rep inheritance when branding_override is false).
    """
    brand = None
    acc_type = "REGULAR"
    try:
        cur.execute("""
            SELECT account_type, parent_account_id::text
            FROM accounts
            WHERE id = %s::uuid
        """, (account_id,))
        acc_row = cur.fetchone()

        if acc_row:
            acc_type, parent_id = acc_row

            if acc_type == 'REGULAR':
                brand = _build_regular_brand(cur, account_id)

            elif acc_type in ('INDUSTRY_AFFILIATE', 'TITLE_COMPANY'):
                own_brand = _fetch_affiliate_branding(cur, account_id)

                if acc_type == 'INDUSTRY_AFFILIATE' and parent_id and own_brand and not own_brand.get("branding_override"):
                    company_brand = _fetch_affiliate_branding(cur, parent_id)
                    if company_brand:
                        brand = {
                            **company_brand,
                            "rep_photo_url": own_brand.get("rep_photo_url") or company_brand.get("rep_photo_url"),
                            "contact_line1": own_brand.get("contact_line1") or company_brand.get("contact_line1"),
                            "contact_line2": own_brand.get("contact_line2") or company_brand.get("contact_line2"),
                        }
                        brand.pop("branding_override", None)
                    else:
                        brand = {k: v for k, v in own_brand.items() if k != "branding_override"}
                elif own_brand:
                    brand = {k: v for k, v in own_brand.items() if k != "branding_override"}

    except Exception as e:
        print(f"⚠️  Error loading brand for email: {e}")
    return brand, acc_type


def _build_regular_brand(cur, account_id: str) -> dict | None:
    """Build brand dict from accounts + users tables for a REGULAR account."""
    cur.execute("""
        SELECT
            COALESCE(u.photo_url, u.avatar_url),
            u.first_name, u.last_name,
            u.job_title, u.phone, u.email, u.website,
            a.name, a.logo_url, a.email_logo_url,
            a.primary_color, a.secondary_color,
            a.footer_logo_url, a.email_footer_logo_url
        FROM accounts a
        LEFT JOIN users u ON u.account_id = a.id
        WHERE a.id = %s::uuid
        LIMIT 1
    """, (account_id,))
    row = cur.fetchone()
    if not row:
        return None

    # D-079. The account's own postal address, when it has set one. A REGULAR
    # account's branding is built from `accounts`, but the address lives on
    # `affiliate_branding` (created by the first save); no row, or a NULL,
    # means the footer carries the platform address.
    cur.execute("SELECT postal_address FROM affiliate_branding WHERE account_id = %s::uuid",
                (account_id,))
    postal_row = cur.fetchone()

    first_name = row[1] or ""
    last_name = row[2] or ""
    job_title = row[3] or ""
    phone = row[4] or ""
    email = row[5] or ""
    website = row[6] or ""

    name = f"{first_name} {last_name}".strip()
    if name and job_title:
        contact_line1 = f"{name} • {job_title}"
    else:
        contact_line1 = name or job_title or ""

    phone_fmt = phone
    if phone_fmt and len(phone_fmt) == 10:
        phone_fmt = f"({phone_fmt[:3]}) {phone_fmt[3:6]}-{phone_fmt[6:]}"
    if phone_fmt and email:
        contact_line2 = f"{phone_fmt} • {email}"
    else:
        contact_line2 = phone_fmt or email or ""

    return {
        "display_name": row[7],
        "logo_url": row[8],
        "email_logo_url": row[9],
        "primary_color": row[10] or "#4F46E5",
        "accent_color": row[11] or "#1a1a1a",
        "rep_photo_url": row[0],
        "contact_line1": contact_line1,
        "contact_line2": contact_line2,
        "website_url": website,
        "footer_logo_url": row[12],
        "email_footer_logo_url": row[13],
        "postal_address": postal_row[0] if postal_row else None,
    }


def _build_email_payload(report_type, city, zips, lookback, result, pdf_url):
    """Build the email payload dict from report result data."""
    email_metrics = result.get("metrics", {}).copy()
    counts = result.get("counts", {})
    email_metrics["total_active"] = counts.get("Active", 0)
    email_metrics["total_closed"] = counts.get("Closed", 0)
    email_metrics["total_pending"] = counts.get("Pending", 0)
    email_metrics["new_listings_7d"] = counts.get("NewListings", email_metrics.get("new_listings_count", 0))
    if "close_to_list_ratio" in email_metrics and "sale_to_list_ratio" not in email_metrics:
        email_metrics["sale_to_list_ratio"] = email_metrics["close_to_list_ratio"]
    if "median_dom" in email_metrics and "avg_dom" not in email_metrics:
        email_metrics["avg_dom"] = email_metrics["median_dom"]

    by_property_type = result.get("by_property_type", {})
    if by_property_type:
        email_metrics["sfr_count"] = by_property_type.get("SingleFamilyResidence", {}).get("count", 0) or by_property_type.get("Single Family Residence", {}).get("count", 0)
        email_metrics["condo_count"] = by_property_type.get("Condominium", {}).get("count", 0) or by_property_type.get("Condo", {}).get("count", 0)
        email_metrics["townhome_count"] = by_property_type.get("Townhouse", {}).get("count", 0) or by_property_type.get("Townhome", {}).get("count", 0)

    price_tiers = result.get("price_tiers", {})
    if price_tiers:
        entry_tier = price_tiers.get("Entry", {})
        moveup_tier = price_tiers.get("Move-Up", {})
        luxury_tier = price_tiers.get("Luxury", {})
        email_metrics["entry_tier_count"] = entry_tier.get("count", 0) + entry_tier.get("active_count", 0)
        email_metrics["moveup_tier_count"] = moveup_tier.get("count", 0) + moveup_tier.get("active_count", 0)
        email_metrics["luxury_tier_count"] = luxury_tier.get("count", 0) + luxury_tier.get("active_count", 0)

    if report_type in ("new_listings_gallery", "featured_listings"):
        email_metrics["total_listings"] = result.get("total_listings", len(result.get("listings", [])))

    # ── EMAIL-DEPTH-PASS1: every report type that has listings should
    # render them in the email. Source from whichever key the builder
    # populated (`listings` or `listings_sample`) and apply a per-type
    # cap so we don't blow past Gmail's 102 KB clip threshold.
    available_listings = (
        result.get("listings")
        or result.get("listings_sample")
        or []
    )

    EMAIL_LISTING_CAPS = {
        "market_snapshot":      8,
        "new_listings_gallery": 15,
        "new_listings":         15,
        "closed":               12,
        "inventory":            12,
        "featured_listings":    8,
        "open_houses":          12,
        "price_bands":          6,
    }
    # CAPS-SPLIT-SNAPSHOT-CATALOG — `audience_email_cap` is an optional hint
    # from the builder (currently used by new_listings_gallery for audience-
    # based caps). If present, it overrides the per-type default. Falls back
    # to EMAIL_LISTING_CAPS for everything else.
    email_cap_default = EMAIL_LISTING_CAPS.get(report_type, 10)
    audience_override = (
        result.get("audience_email_cap") if isinstance(result, dict) else None
    )
    cap = audience_override or email_cap_default
    capped_listings = available_listings[:cap]

    payload = {
        "report_type": report_type,
        "city": city,
        "zip_codes": zips,
        "lookback_days": lookback,
        "metrics": email_metrics,
        "pdf_url": pdf_url,
        "preset_display_name": result.get("preset_display_name") if isinstance(result, dict) else None,
        "filter_description": result.get("filters_label") if isinstance(result, dict) else None,
        # total_listings preserved for legacy AI-prompt context.
        "total_listings": result.get("total_listings", len(available_listings)) if isinstance(result, dict) else 0,
        "total_shown": result.get("total_shown", len(capped_listings)) if isinstance(result, dict) else 0,
        "audience_key": result.get("audience_key", "all") if isinstance(result, dict) else "all",
        # New EMAIL-DEPTH-PASS1 fields:
        "listings": capped_listings,
        "total_available": len(available_listings),
        "showing": min(cap, len(available_listings)),
    }

    return payload


# ── email_log lifecycle (D-065) ─────────────────────────────────────────────
#
# THE ORDERING DECISION, AND WHY IT IS THIS ONE.
#
# The delivery record used to be a single INSERT after the send, on the caller's
# cursor, inside the caller's transaction — which commits only at the very end
# of the block. So a record of a send that really happened could be undone by a
# later failure, or by the process dying before the commit. The email is already
# gone: SendGrid accepted it over the network and no database rollback retracts
# that. Only the evidence disappeared.
#
# Neither ordering is free, and the choice is between which way you want to be
# wrong:
#
#   log AFTER the send, commit immediately
#       loses the record if the process dies in the gap between the provider
#       returning and the commit. FAILS TOWARDS SILENCE — the same failure this
#       is meant to fix, just with a smaller window.
#
#   log BEFORE the send, commit immediately, update after   <-- CHOSEN
#       can leave a row saying 'sending' for an attempt that never reached the
#       provider. FAILS TOWARDS AN HONEST "we tried and do not know", which is
#       legible to whoever reads the table and, unlike silence, is something a
#       person can act on.
#
# The asymmetry is the whole argument: a false absence hides a delivery that
# happened; a false 'sending' records an attempt that also happened. Only one of
# those misleads.
#
# Both writes use their own short-lived autocommit connection, so neither can be
# rolled back by anything the caller does afterwards. `status` is plain TEXT with
# no CHECK constraint (0027), so 'sending' needs no migration — but 0027's
# COMMENT still lists only sent/suppressed/failed/unknown and is now incomplete.
#
# Row cardinality is deliberately unchanged: one row per attempt, created then
# updated. admin.py:113 and :197 COUNT(*) this table, and an extra row per send
# would silently inflate every email metric in the admin dashboard.


def _open_log_connection():
    """Own connection, autocommit, RLS session var set."""
    conn = psycopg.connect(DATABASE_URL, autocommit=True)
    return conn


def _log_email_attempt(account_id, run_id, schedule_id, recipients, subject):
    """
    Record that a send is about to be attempted. Committed before the provider
    is called. Returns the row id, or None if even this failed — in which case
    the send still proceeds, because losing the log is not a reason to withhold
    a report.
    """
    try:
        with _open_log_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('app.current_account_id', %s, false)",
                    (str(account_id),),
                )
                cur.execute("""
                    INSERT INTO email_log (
                        account_id, schedule_id, report_id, provider,
                        to_emails, subject, status
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, 'sending')
                    RETURNING id::text
                """, (account_id, schedule_id, run_id, 'sendgrid', recipients, subject))
                return cur.fetchone()[0]
    except Exception as e:
        logger.warning(f"Could not record email attempt (proceeding with send): {e}")
        return None


def _finalise_email_log(log_id, account_id, status, status_code, error):
    """
    Close out the attempt row. Committed on its own connection so it cannot be
    rolled back by the caller's transaction. A row left at 'sending' means the
    process died between the provider call and here — which is exactly what it
    should say.
    """
    if not log_id:
        return
    try:
        with _open_log_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('app.current_account_id', %s, false)",
                    (str(account_id),),
                )
                cur.execute("""
                    UPDATE email_log
                    SET status = %s, response_code = %s, error = %s
                    WHERE id = %s::uuid
                """, (status, status_code, (error or None), log_id))
    except Exception as e:
        logger.warning(f"Could not finalise email log {log_id} (non-critical): {e}")


# Window within which an unfinished 'sending' row is treated as a live attempt
# by another worker rather than as debris from a dead one. Comfortably past
# task_time_limit (300s), so a send that is genuinely in flight is never
# mistaken for a stuck row — and short enough that a row stranded by a crash
# stops blocking legitimate retries within the hour.
DUPLICATE_SEND_WINDOW_MINUTES = int(os.getenv("DUPLICATE_SEND_WINDOW_MINUTES", "10"))


def _already_delivered(account_id, run_id):
    """
    Has this report already been sent, or is a send in flight right now?

    THE QUESTION THIS ANSWERS: if generate_report runs twice for the same
    report_run_id, what must not happen twice? Rendering is wasteful but
    harmless — it overwrites its own R2 object and reuses the same
    report_generations row, and check_usage_limit excludes scheduled runs, so
    nothing double-counts. Sending is the one step that cannot be taken back:
    the recipient has the email. So the guard is scoped to delivery, not to the
    task.

    Returns a reason string when the send should be refused, else None.

    WHAT IT BLOCKS ON, AND WHAT IT DELIBERATELY DOES NOT:

      'sent'       blocks unconditionally and forever. The email exists in
                   someone's inbox; no elapsed time makes it safe to send again.

      'sending'    blocks only inside DUPLICATE_SEND_WINDOW_MINUTES. A recent
                   one means another worker is mid-send and this is a genuine
                   concurrent duplicate. An OLD one is debris from a process
                   that died between the provider call and the finalise (D-065
                   documents that window) — and blocking on it forever would
                   mean one crash permanently barred an account's reports.
                   That is the §0.6 trap: a guard that refuses input is a guard
                   that can refuse LEGITIMATE input.

      'failed'     never blocks. A failed send is exactly what a retry is for.

      'suppressed' never blocks. Nothing was delivered, and re-running simply
                   suppresses again — harmless, and blocking would hide a
                   later re-subscription.
    """
    try:
        with _open_log_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('app.current_account_id', %s, false)",
                    (str(account_id),),
                )
                cur.execute("""
                    SELECT status, created_at
                    FROM email_log
                    WHERE report_id = %s::uuid
                      AND (
                            status = 'sent'
                         OR (status = 'sending'
                             AND created_at > NOW() - (%s || ' minutes')::interval)
                      )
                    ORDER BY created_at DESC
                    LIMIT 1
                """, (run_id, DUPLICATE_SEND_WINDOW_MINUTES))
                row = cur.fetchone()
    except Exception as e:
        # Failing open is deliberate. If the check itself cannot run we do not
        # know whether the report was sent, and withholding a scheduled report
        # on a database hiccup is a worse outcome than a rare duplicate — the
        # product's whole promise is that reports go out.
        logger.warning(f"Duplicate-send check failed, proceeding with send: {e}")
        return None

    if not row:
        return None
    status, when = row
    if status == 'sent':
        return f"already sent at {when.isoformat()}"
    return f"another send is in flight (started {when.isoformat()})"


def _record_refused_send(account_id, run_id, schedule_id, recipients, subject, reason):
    """
    A refusal is an event. Record it.

    Without this the guard would be the SEVENTH instance of the shape this
    project keeps finding: correct behaviour, silently. A retry that is refused
    leaves no trace, and the next person asking "why did this run not send?"
    finds a completed report, no email_log row for the retry, and nothing to
    explain the gap.

    A log line is not enough — that lesson is D-064's: retention is short and
    logs are not queryable alongside the rows they explain.

    CARDINALITY NOTE, now acted on: this adds a row to email_log, and the two
    admin counters COUNT(*)ed that table for "emails in the last 24 hours". A
    refusal is not an email. Those queries now filter on a delivery-status
    allowlist — which matters from here, because enabling acks_late makes
    redelivery (and therefore refusal) a routine event rather than a manual
    re-run. See apps/api/src/api/routes/admin.py.
    """
    try:
        with _open_log_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('app.current_account_id', %s, false)",
                    (str(account_id),),
                )
                cur.execute("""
                    INSERT INTO email_log (
                        account_id, schedule_id, report_id, provider,
                        to_emails, subject, status, error
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, 'duplicate_suppressed', %s)
                """, (account_id, schedule_id, run_id, 'sendgrid',
                      recipients, subject, f"send refused: {reason}"))
    except Exception as e:
        logger.warning(f"Could not record the refused send (non-critical): {e}")


#: `_send_and_log_report_email`'s status for a report that matched nothing and
#: was therefore not sent (D-110). Not 200 or 202: nothing was delivered.
NOT_SENT_MATCHED_NOTHING = 204

#: In the `email_log` subject of the agent's notice; the per-run dedup finds it.
EMPTY_NOTICE_TAG = "matched nothing"


def _matched_nothing(result) -> bool:
    """True when the search behind this report returned no listings (D-110).

    `matched` is stamped by `build_result_json`. A result without it (one
    cached before it existed) is not treated as empty, so guessing wrong here
    gives the old behaviour, not a lost report."""
    return isinstance(result, dict) and result.get("matched") == 0


def _empty_notice(*, report_name: str, area: str, scheduled: bool,
                  url: str) -> tuple[str, str, str]:
    """(subject, content_html, preheader) for the agent's notice of a report
    that matched nothing and so was not sent (D-110)."""
    from .email.transactional import _cta_button, _e, _h1, _p
    name = _e(report_name)
    after = (" The schedule is still on, and its next run goes out as planned."
             if scheduled else "")
    content = (
        _h1(f"Your {name} matched no listings.")
        + _p(f"The search for {_e(area)} returned no listings this time, so the "
             f"report wasn&rsquo;t sent to your recipients.")
        + _p("If you expected listings, the filters may be narrower than you meant." + after)
        + _cta_button(url, "View the schedule" if scheduled else "View your reports")
    )
    return (f"Your {report_name} matched no listings", content,
            f"Your {name} matched no listings.")


def _hold_empty_report(account_id, run_id, schedule_id, recipients, report_type, city):
    """Record the report that was not sent, and tell the account owner (D-110).

    Two `email_log` rows, both keyed on the run: the recipients' row as
    `suppressed` (so "why did this run not send?" is answered beside the run,
    and the admin counters, which count only delivery statuses, skip it), and
    the owner's notice. A redelivered task finds the notice and does neither
    again.
    """
    report_name = report_type.replace("_", " ").title() + " report"
    try:
        with _open_log_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('app.current_account_id', %s, false)",
                            (str(account_id),))
                cur.execute("SELECT 1 FROM email_log WHERE report_id = %s::uuid AND subject LIKE %s LIMIT 1",
                            (run_id, f"[{EMPTY_NOTICE_TAG}]%"))
                if cur.fetchone():
                    return
                cur.execute("""
                    INSERT INTO email_log (account_id, schedule_id, report_id, provider,
                                           to_emails, subject, status, error)
                    VALUES (%s, %s, %s, 'resend', %s, %s, 'suppressed', %s)
                """, (account_id, schedule_id, run_id, recipients,
                      f"Your {report_name}", "not sent: the search matched no listings (D-110)"))

                if schedule_id:
                    cur.execute("SELECT name FROM schedules WHERE id = %s::uuid", (schedule_id,))
                    row = cur.fetchone()
                    if row and row[0]:
                        report_name = row[0]
                cur.execute("""
                    SELECT u.email FROM users u
                    JOIN account_users au ON au.user_id = u.id
                    WHERE au.account_id = %s::uuid AND au.role = 'OWNER'
                    LIMIT 1
                """, (account_id,))
                owner = cur.fetchone()
                owner_email = owner[0] if owner else None

                app_base = os.environ.get("APP_BASE", "https://reportscompany-web.vercel.app")
                subject, content_html, preheader = _empty_notice(
                    report_name=report_name, area=city or "your area",
                    scheduled=bool(schedule_id),
                    url=f"{app_base}/app/schedules" if schedule_id else f"{app_base}/app/reports",
                )
                resend_key = os.environ.get("RESEND_API_KEY", "")
                status, code, error = "failed", None, None
                if not owner_email:
                    error = "no account owner email; the agent was not told"
                elif not resend_key:
                    status, error = "suppressed", "RESEND_API_KEY not configured; the agent was not told"
                else:
                    from .email.transactional import _email_base, _plain
                    reason = ("Sent to you when a report finds no listings, instead of "
                              "sending your recipients an empty report.")
                    resp = httpx.post(
                        vendor_endpoints.resend_emails_url(),
                        headers={"Authorization": f"Bearer {resend_key}",
                                 "Content-Type": "application/json"},
                        json={
                            "from": os.environ.get("EMAIL_FROM_ADDRESS", "TrendyReports <noreply@trendyreports.io>"),
                            "to": [owner_email],
                            "subject": subject,
                            "html": _email_base(content_html, preheader=preheader, reason=reason),
                            "text": _plain(content_html) + "\n" + reason + "\n",
                        },
                        timeout=15.0,
                    )
                    code = resp.status_code
                    status = "sent" if code in (200, 201) else "failed"
                    error = None if status == "sent" else resp.text[:400]
                cur.execute("""
                    INSERT INTO email_log (account_id, schedule_id, report_id, provider,
                                           to_emails, subject, response_code, status, error)
                    VALUES (%s, %s, %s, 'resend', %s, %s, %s, %s, %s)
                """, (account_id, schedule_id, run_id, [owner_email] if owner_email else [],
                      f"[{EMPTY_NOTICE_TAG}] {subject}", code, status, error))
    except Exception as e:
        logger.warning(f"Could not record or notify the empty report (non-critical): {e}")


@dataclass(frozen=True)
class TrackedSend:
    """LR-023: a recovery-tracked scheduled send, owned by `token`."""
    run_id: str
    token: str


@dataclass(frozen=True)
class TrackedResult:
    """
    What a tracked send asks the caller to write to schedule_runs.

    status None means WRITE NOTHING: the claim settled the run itself (an
    ineligible run) or this owner was superseded (error "refused"); or the claim
    could not be confirmed (error "error"), or suppression could not be checked
    ("suppression_unavailable"). In those last two the lease goes stale and the
    sweep decides: needs_review if a claim persisted, otherwise a republish.
    """
    status: Optional[str]
    error: Optional[str]


def _send_and_log_report_email(
    conn, cur, account_id, run_id, recipients,
    report_type, city, zips, lookback, result, pdf_url,
    schedule_id=None, tracked: Optional[TrackedSend] = None,
):
    """
    Shared email delivery: resolve brand, build payload, send, and log.
    Used by both the scheduled and ad-hoc email paths.
    Returns (status_code, response_text); with `tracked` (LR-023), a TrackedResult.
    """
    # D-110 (Jerry, 2026-10-30): a report that matched nothing is not sent.
    # The agent is told instead. Checked before the duplicate guard: nothing
    # was ever delivered for an empty run, and the notice dedups itself.
    if _matched_nothing(result):
        _hold_empty_report(account_id, run_id, schedule_id, recipients, report_type, city)
        if tracked:
            return TrackedResult("skipped_empty", "not sent: the search matched no listings")
        return (NOT_SENT_MATCHED_NOTHING, "not sent: the search matched no listings")

    cur.execute("SELECT name FROM accounts WHERE id = %s", (account_id,))
    account_row = cur.fetchone()
    account_name = account_row[0] if account_row else None

    brand, acc_type = _resolve_email_brand(cur, account_id)
    email_payload = _build_email_payload(report_type, city, zips, lookback, result, pdf_url)
    subject = f"Your {report_type.replace('_', ' ').title()} Report"

    # Delivery idempotency. Scoped to the send, not to the task: a second
    # render is wasteful, a second send is not retractable.
    refusal = _already_delivered(account_id, run_id)
    if refusal:
        logger.error(
            "REPORT RUN %s: refusing duplicate send for schedule %s — %s",
            run_id, schedule_id, refusal,
        )
        _record_refused_send(account_id, run_id, schedule_id, recipients, subject, refusal)
        # 200 rather than an error: from the caller's point of view the report
        # has been delivered, and returning a failure would make the run record
        # itself as failed_email for a report that is sitting in the recipient's
        # inbox.
        if tracked:
            return TrackedResult(scheduled_runs.COMPLETED, f"duplicate send refused: {refusal}")
        return (200, f"duplicate send refused: {refusal}")

    if tracked:
        return _send_tracked(conn, account_id, run_id, schedule_id, recipients, subject,
                             email_payload, account_name, brand, acc_type, tracked)

    # Committed BEFORE the provider is called — see the block above this
    # function for why this ordering and not the other one.
    log_id = _log_email_attempt(account_id, run_id, schedule_id, recipients, subject)

    try:
        status_code, response_text = send_schedule_email(
            account_id=account_id,
            recipients=recipients,
            payload=email_payload,
            account_name=account_name,
            db_conn=conn,
            brand=brand,
            account_type=acc_type,
        )
    except Exception as send_error:
        # Close the row out before the exception leaves this function, so the
        # record survives whatever the caller's transaction does next.
        _finalise_email_log(log_id, account_id, 'failed', 500, str(send_error)[:2000])
        raise

    if status_code == 202:
        email_status = 'sent'
    elif status_code == 200 and 'suppressed' in response_text.lower():
        email_status = 'suppressed'
    else:
        email_status = 'failed'

    _finalise_email_log(
        log_id, account_id, email_status, status_code,
        None if status_code in (200, 202) else response_text,
    )

    print(f"✅ Email sent to {len(recipients)} recipient(s), status: {status_code}")
    return status_code, response_text


def _send_tracked(conn, account_id, run_id, schedule_id, recipients, subject,
                  email_payload, account_name, brand, acc_type, tracked: TrackedSend) -> TrackedResult:
    """
    LR-023 §5: the claim, then one HTTP attempt per recipient, never resent.

    The claim is taken inside send_schedule_email, after suppression and the
    render and immediately before the first POST. The email_log attempt row is
    written only once the claim is held; neither it nor `_already_delivered`
    is the barrier, the claim is.
    """
    state = {"claim": None, "log_id": None}

    def claim(final_recipients):
        state["claim"] = scheduled_runs.claim_send(
            DATABASE_URL, tracked.run_id, tracked.token, final_recipients)
        if state["claim"] != scheduled_runs.CLAIMED:
            return False
        state["log_id"] = _log_email_attempt(account_id, run_id, schedule_id, final_recipients, subject)
        return True

    def on_attempt(email, attempt):
        scheduled_runs.append_outcome(DATABASE_URL, tracked.run_id, tracked.token, email, attempt)

    try:
        sent = send_schedule_email(
            account_id=account_id,
            recipients=recipients,
            payload=email_payload,
            account_name=account_name,
            db_conn=conn,
            brand=brand,
            account_type=acc_type,
            single_attempt=True,
            claim=claim,
            on_attempt=on_attempt,
        )
    except Exception as send_error:
        if state["claim"] == scheduled_runs.CLAIMED:
            # Claimed, so an email may have left. Never failed, never resent.
            _finalise_email_log(state["log_id"], account_id, "needs_review", None, str(send_error)[:2000])
            return TrackedResult(scheduled_runs.NEEDS_REVIEW,
                                 f"{scheduled_runs.MSG_CLAIMED_NO_OUTCOME} ({send_error})"[:2000])
        raise

    if sent.refused is None:
        status, error, email_status = scheduled_runs.aggregate(sent.attempts)
        _finalise_email_log(state["log_id"], account_id, email_status,
                            202 if email_status == "sent" else None, error)
        return TrackedResult(status, error)
    if sent.refused == "not_claimed":
        return TrackedResult(None, state["claim"])
    if sent.refused == "suppression_unavailable":
        return TrackedResult(None, "suppression_unavailable")
    if sent.refused == "all_suppressed":
        log_id = _log_email_attempt(account_id, run_id, schedule_id, recipients, subject)
        _finalise_email_log(log_id, account_id, "suppressed", 200, None)
        return TrackedResult(scheduled_runs.COMPLETED, "every recipient has unsubscribed; nothing sent")
    # no_recipients, no_pdf, no_unsubscribe_link: definite, before any POST.
    return TrackedResult(scheduled_runs.FAILED, f"failed_email: nothing sent ({sent.refused})")


def _deliver_tracked(account_id, run_id, schedule_id, token, report_type, lookback,
                     result, pdf_url) -> Optional[str]:
    """
    LR-023: the scheduled email for a recovery-tracked run, and its terminal
    write under the owner's token. Returns the status written, or None.
    """
    try:
        with psycopg.connect(DATABASE_URL, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('app.current_account_id', %s, true)", (str(account_id),))
                cur.execute("SELECT recipients, city, zip_codes FROM schedules WHERE id = %s",
                            (schedule_id,))
                row = cur.fetchone()
                if not row:
                    return None   # deleted: its schedule_runs row went with it
                recipients_raw, sched_city, sched_zips = row
                recipients = resolve_recipients_to_emails(cur, account_id, recipients_raw)
                outcome = _send_and_log_report_email(
                    conn, cur, account_id, run_id, recipients,
                    report_type, sched_city, sched_zips, lookback,
                    result, pdf_url, schedule_id=schedule_id,
                    tracked=TrackedSend(run_id, token),
                )
                conn.commit()
    except Exception as email_error:
        logger.error("REPORT RUN %s: tracked scheduled email raised: %s", run_id, email_error,
                     exc_info=True)
        with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                written = scheduled_runs.finish_after_error(
                    cur, run_id, token, scheduled_runs.FAILED,
                    f"failed_email: {email_error}")
        return written

    if outcome.status is None:
        logger.warning("REPORT RUN %s: tracked send wrote nothing (%s)", run_id, outcome.error)
        return None
    if not scheduled_runs.finish(DATABASE_URL, run_id, token, outcome.status, outcome.error):
        logger.warning("REPORT RUN %s: superseded before recording %s", run_id, outcome.status)
        return None
    return outcome.status


def _keep_lease(run_id, token):
    """Between render stages: a live run is never taken for a dead one."""
    if token:
        scheduled_runs.refresh_lease(DATABASE_URL, run_id, token)


def _owned_write(cur, run_id, token):
    """A report_generations write that matched nothing means this owner was superseded."""
    if token and cur.rowcount == 0:
        raise scheduled_runs.Superseded(run_id)


# ==================== Failure Notification ====================

#: A schedule pauses itself after this many failed runs in a row
#: (`_record_generation_failure`). The failure notice says how many are left,
#: from the same number.
AUTO_PAUSE_AFTER = 3

#: In every `email_log` subject for a failure notice, sent or suppressed; the
#: 24-hour dedup finds earlier notices by it.
FAILURE_NOTICE_TAG = "report failed"


def _failure_notice(*, schedule_name: str, area: str, brief_error: str, active: bool,
                    consecutive_failures: int, schedule_url: str) -> tuple[str, str, str]:
    """(subject, content_html, preheader) for a failed scheduled send.

    No retry exists: a failed run is not sent again, and the email says so.
    It is sent after `_record_generation_failure`, so `active` and
    `consecutive_failures` are the schedule's state after this failure —
    including the run that paused it.
    """
    from .email.transactional import _callout, _cta_button, _e, _h1, _note, _p
    name = _e(schedule_name)
    lead = (f"The report for {_e(area)} failed to generate, so nothing was sent for this run, "
            f"and it won&rsquo;t be re-sent.")
    if active:
        left = max(AUTO_PAUSE_AFTER - consecutive_failures, 1)
        state = (f"The schedule is still on, and its next run goes out as planned. If it fails "
                 f"{left} more time{'' if left == 1 else 's'} in a row, it pauses itself.")
    else:
        state = (f"It has failed {consecutive_failures} time{'' if consecutive_failures == 1 else 's'} "
                 f"in a row, so it has paused itself. Turn it back on from Schedules once the "
                 f"problem is fixed.")
    content = (
        _h1(f"Your {name} didn&rsquo;t go out.")
        + _p(lead)
        + _callout('<div style="font-size:11px;font-weight:700;text-transform:uppercase;'
                   'letter-spacing:.05em;margin-bottom:4px;">What happened</div>'
                   f'<div style="font-family:monospace;font-size:13px;word-break:break-all;">{_e(brief_error)}</div>',
                   "red")
        + _p(state)
        + _cta_button(schedule_url, "View the schedule")
        + _note("If this keeps happening, reply to this email and we&rsquo;ll look.")
    )
    return f"Your {schedule_name} didn't go out", content, f"Your {name} didn&rsquo;t go out."


def _send_failure_notification(
    account_id: str,
    schedule_id: str | None,
    report_type: str,
    city: str | None,
    error_msg: str,
):
    """
    Send a branded email to the account owner when a scheduled report fails.
    Deduplicates: skips if the same schedule already got a notification in the last 24h.

    D-033. Returning early when the key is missing is the right SHAPE — unlike
    D-031 it never claimed to have sent anything. What was wrong is that the
    skip left nothing behind but a `logger.warning`, and this is the only
    mechanism that tells an account owner a scheduled report failed. A schedule
    can then break every week and the customer's first signal is a recipient
    asking where the report went.

    Worse in combination: the same missing key that disables this alert is what
    D-031 needed the alert for. Fix the reporting and the cause together or the
    fix is unverifiable — you cannot tell from production whether it worked,
    because the thing that would tell you is the thing that is off.

    So the suppression is now RECORDED, in the same table the notification
    would have been logged in. D-064's lesson: a log line is not a record.
    "Was the owner told?" has to be answerable from `email_log` beside the rows
    it explains, not from worker logs that have rotated.
    """
    if not schedule_id:
        return

    resend_key = os.environ.get("RESEND_API_KEY", "")
    if not resend_key:
        logger.error(
            "FAILURE NOTIFICATION SUPPRESSED for schedule %s: RESEND_API_KEY is "
            "not configured on the worker. The account owner has NOT been told "
            "their scheduled report failed. Original error: %s",
            schedule_id, error_msg,
        )
        # Recorded on its own connection so it survives whatever the caller
        # does next — same reasoning as D-065, which is why `email_log` is
        # trustworthy enough to be worth writing to at all.
        try:
            with _open_log_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT set_config('app.current_account_id', %s, false)",
                        (str(account_id),),
                    )
                    cur.execute("""
                        INSERT INTO email_log (
                            account_id, schedule_id, provider, to_emails,
                            subject, response_code, status, error
                        ) VALUES (
                            %s::uuid, %s::uuid, 'resend', %s,
                            %s, NULL, 'suppressed', %s
                        )
                    """, (
                        account_id, schedule_id, [],
                        f"[not sent] {report_type} report failed",
                        "RESEND_API_KEY not configured — failure notification "
                        f"suppressed. Underlying failure: {str(error_msg)[:400]}",
                    ))
        except Exception as record_error:
            logger.error(
                "Could not even record the suppressed failure notification for "
                "schedule %s: %s", schedule_id, record_error, exc_info=True,
            )
        return

    try:
        with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                # 24-hour dedup: check if we already notified for this schedule recently
                cur.execute("""
                    SELECT 1 FROM email_log
                    WHERE schedule_id = %s::uuid
                      AND subject LIKE %s
                      AND created_at >= NOW() - INTERVAL '24 hours'
                    LIMIT 1
                """, (schedule_id, f"%{FAILURE_NOTICE_TAG}%"))
                if cur.fetchone():
                    logger.info(f"Skipping failure notification for schedule {schedule_id} — already sent within 24h")
                    return

                # Look up account owner email + name
                cur.execute("""
                    SELECT u.email, u.first_name
                    FROM users u
                    JOIN account_users au ON au.user_id = u.id
                    WHERE au.account_id = %s::uuid AND au.role = 'OWNER'
                    LIMIT 1
                """, (account_id,))
                owner = cur.fetchone()
                if not owner or not owner[0]:
                    logger.warning(f"No owner email found for account {account_id}")
                    return

                owner_email = owner[0]
                first_name = owner[1] or "there"

                # Name and state AFTER this failure was recorded: whether this
                # run paused it, and how many failures in a row it has.
                cur.execute("""
                    SELECT name, active, consecutive_failures FROM schedules WHERE id = %s::uuid
                """, (schedule_id,))
                sched_row = cur.fetchone()
                schedule_name = sched_row[0] if sched_row else report_type.replace("_", " ").title()
                sched_active = bool(sched_row[1]) if sched_row else True
                sched_failures = int(sched_row[2] or 0) if sched_row else 0

                area = city or "your area"
                brief_error = (error_msg or "Unknown error")[:200]
                app_base = os.environ.get("APP_BASE", "https://reportscompany-web.vercel.app")
                schedule_url = f"{app_base}/app/schedules"

                from .email.transactional import _email_base, _plain
                subject, content_html, preheader = _failure_notice(
                    schedule_name=schedule_name, area=area, brief_error=brief_error,
                    active=sched_active, consecutive_failures=sched_failures,
                    schedule_url=schedule_url,
                )
                reason = ("Sent to the account owner when a scheduled send fails, "
                          "at most once a day for each schedule.")
                html_body = _email_base(content_html, preheader=preheader, reason=reason)
                text_body = _plain(content_html) + "\n" + reason + "\n"

                # Send via Resend
                resp = httpx.post(
                    vendor_endpoints.resend_emails_url(),
                    headers={
                        "Authorization": f"Bearer {resend_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "from": os.environ.get("EMAIL_FROM_ADDRESS", "TrendyReports <noreply@trendyreports.io>"),
                        "to": [owner_email],
                        "subject": subject,
                        "html": html_body,
                        "text": text_body,
                    },
                    timeout=15.0,
                )

                # Log the notification
                cur.execute("""
                    INSERT INTO email_log (account_id, schedule_id, provider, to_emails, subject, response_code, status)
                    VALUES (%s::uuid, %s::uuid, 'resend', %s, %s, %s, %s)
                """, (account_id, schedule_id, [owner_email],
                      # The tag is what the 24-hour dedup above matches; the
                      # subject a person reads no longer contains it.
                      f"[{FAILURE_NOTICE_TAG}] {subject}", resp.status_code,
                      'sent' if resp.status_code in (200, 201) else 'failed'))

                if resp.status_code in (200, 201):
                    logger.info(f"Failure notification sent to {owner_email} for schedule {schedule_id}")
                else:
                    logger.warning(f"Failure notification send returned {resp.status_code}: {resp.text[:200]}")

    except Exception as notify_err:
        logger.warning(f"Failed to send failure notification (non-critical): {notify_err}")


# THIS TASK DOES NOT RETRY, AND NOW SAYS SO (D-071).
#
# It used to be decorated `autoretry_for=(Exception,)`, `retry_backoff=True`,
# `retry_backoff_max=600`, `retry_kwargs={"max_retries": 3}` — and it had never
# retried, not once. The body is a single `try` whose handler RETURNS a dict
# instead of raising, so nothing ever escaped for `autoretry_for` to catch.
# Four lines of resilience config describing behaviour the code prevented.
#
# Compare `generate_property_report`, which carries the same decorator and ends
# its handler with a bare `raise` and the comment "Re-raise to trigger Celery
# retry". Same intent, one letter of difference in outcome. That task does
# retry. This one is the one that sends email.
#
# THE ONE ROUTE THAT DID REACH IT WAS THE WORST POSSIBLE ONE. The failure
# handler below was itself unguarded: it opens a database connection and runs
# four UPDATEs. If that raised — and a database it cannot reach is exactly the
# sort of thing that put it in the handler to begin with — the exception
# escaped, autoretry fired, and the whole task re-ran from the top: re-render,
# re-upload, RE-SEND. A retry path that opens only when the error handler
# itself fails is a guard that arms exactly when everything else has already
# gone wrong. That is the inverse of the shape this project keeps finding: not
# "silent when it works", but "active only when nothing else is".
#
# The handler is now guarded, so that route is closed regardless. The decorator
# is removed rather than made to work, because making retries real here is NOT
# the one-line change it looks like:
#
#   - The handler increments `schedules.consecutive_failures` and AUTO-PAUSES
#     the schedule at 3. It runs on every attempt, so four attempts would be
#     four increments — one transient failure would pause the schedule.
#   - It writes terminal status to `report_generations` and `schedule_runs` on
#     every attempt too, so a run that failed twice and then succeeded would
#     have been recorded as failed — a false negative in the tables D-061 and
#     D-062 exist to make trustworthy.
#
# Real retries want the handler to distinguish "attempt failed" from "task
# failed", writing terminal state only on the last attempt. Worth doing — a
# transient SimplyRETS or PDFShift blip currently costs that day's report
# outright — but it is a behaviour change with its own review, not a decorator.
#
# `bind=True` is kept deliberately: `self` is unused today, but it is what a
# retry implementation needs, and removing it would change the signature for no
# benefit.
@celery.task(
    name="generate_report",
    bind=True,
)
def generate_report(self, run_id: str, account_id: str, report_type: str, params: dict):
    started = time.perf_counter()
    pdf_url = html_url = None
    schedule_id = (params or {}).get("schedule_id")  # Check if this is a scheduled report
    
    # PHASE 1: STRUCTURED LOGGING FOR DEBUGGING
    print(f"🔍 REPORT RUN {run_id}: start (account={account_id}, type={report_type})")

    # LR-023 §4: for a recovery-tracked scheduled run, the lease is the FIRST
    # thing, before any report_generations write. A duplicate or delayed message
    # that does not win it writes nothing (or settles an ineligible run) and
    # stops. Outside the try: a failure here must not reach the failure handler,
    # which would write to a run another worker may own. The run stays open and
    # the sweep recovers it.
    lease_token = None
    if schedule_id:
        try:
            if scheduled_runs.is_tracked(DATABASE_URL, run_id):
                lease_token, lease_outcome = scheduled_runs.take_lease(DATABASE_URL, run_id)
                if lease_token is None:
                    print(f"⏭️  REPORT RUN {run_id}: not run ({lease_outcome})")
                    return {"ok": False, "reason": lease_outcome, "run_id": run_id}
        except Exception as lease_error:
            logger.error("REPORT RUN %s: could not take the lease (%s); nothing written, "
                         "the sweep will recover it", run_id, lease_error, exc_info=True)
            return {"ok": False, "reason": "lease_unavailable", "run_id": run_id}

    try:
        # 1) Persist 'processing' + input
        print(f"🔍 REPORT RUN {run_id}: step=persist_status")
        with psycopg.connect(DATABASE_URL, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute(f"SET LOCAL app.current_account_id TO '{account_id}'")
                cur.execute("""
                    UPDATE report_generations
                    SET status='processing', input_params=%s, source_vendor='simplyrets'
                    WHERE id=%s
                """ + OWNED, (safe_json_dumps(params or {}), run_id, *owned(run_id, lease_token)))
                _owned_write(cur, run_id, lease_token)

                # Mark the schedule run as actually started.
                #
                # schedule_runs.started_at existed since 0006 and was NEVER
                # WRITTEN by anything — declared, read by the API, and used as
                # a predicate at the old :1289 writer where it silently matched
                # every row. Without this, "enqueued but never picked up" is
                # indistinguishable from "picked up and stranded later", which
                # is exactly the ambiguity that made 58 stranded rows hard to
                # diagnose. The staleness sweep in schedules_tick.py depends on
                # this being honest. See D-062.
                cur.execute("""
                    UPDATE schedule_runs
                    SET status = 'processing', started_at = NOW()
                    WHERE report_run_id = %s::uuid AND started_at IS NULL
                """, (run_id,))
            conn.commit()
        print(f"✅ REPORT RUN {run_id}: persist_status complete")
        
        # D-332 (Jerry, November 9): scheduled sends use schedule capacity and
        # never the manual report allowance, and an exhausted manual allowance
        # never stops an existing schedule. The check that stopped them here
        # (and marked the run skipped_limit) is removed; the counters already
        # exclude scheduled runs (limit_checker.py, usage.py).

        # 2) Compute results (cache by report_type + params hash)
        print(f"🔍 REPORT RUN {run_id}: step=data_fetch")
        # Fix: Properly extract city from params - don't default to Houston
        _params = params or {}
        city = _params.get("city")
        zips = normalized_zips(_params.get("zips"))
        if zips:
            # For ZIP-based reports, use ZIP code(s) as the "city" label
            city = ", ".join(zips[:3]) + ("..." if len(zips) > 3 else "")
        if not city:
            city = "Unknown"  # Don't default to Houston - this indicates a problem
        print(f"🔍 REPORT RUN {run_id}: city={city}, zips={zips}")
        lookback = int(_params.get("lookback_days") or 30)
        # ===== MARKET-ADAPTIVE FILTER RESOLUTION =====
        # If filters include a price_strategy, resolve percentages to actual dollars
        # based on the market's median prices. This makes presets work across all markets.
        filters = _params.get("filters") or {}
        print(f"🔍 REPORT RUN {run_id}: filters={filters}")  # DEBUG: Show what filters we received
        resolved_filters = None
        market_stats = None
        filters_label = None
        
        if filters.get("price_strategy"):
            print(f"🔍 REPORT RUN {run_id}: Market-adaptive pricing detected, computing median first")
            
            # Step 1: Fetch baseline listings for median calculation
            # Use location + type=RES + subtype only (don't apply bed/bath filters yet)
            baseline_params = {
                "city": city,
                "zips": zips,
                "lookback_days": 90,  # Use 90 days for stable median
                "filters": {"subtype": filters.get("subtype")} if filters.get("subtype") else {}
            }
            baseline_query = build_params("inventory", baseline_params)
            print(f"🔍 REPORT RUN {run_id}: baseline_query for median={baseline_query}")
            baseline_raw = fetch_properties(baseline_query, limit=500)
            print(f"🔍 REPORT RUN {run_id}: fetched {len(baseline_raw)} baseline listings for median")
            
            # Step 2: Compute market stats
            baseline_extracted = PropertyDataExtractor(baseline_raw).run()
            market_stats = compute_market_stats(baseline_extracted)
            print(f"🔍 REPORT RUN {run_id}: market_stats={market_stats}")
            
            # Step 3: Resolve filters (convert % to actual $)
            resolved_filters = resolve_filters(filters, market_stats)
            print(f"🔍 REPORT RUN {run_id}: resolved_filters={resolved_filters}")
            
            # Step 4: Build human-readable label for PDF/email
            filters_label = build_filters_label(filters, resolved_filters, market_stats)
            print(f"🔍 REPORT RUN {run_id}: filters_label={filters_label}")
            
            # Update params with resolved filters for query builders
            _params = {**_params, "filters": resolved_filters}
        
        # Bound before the cache lookup. They were assigned only on the fetch
        # path below, yet the PDF step reads them on every run, so a run that
        # hit the 15-minute cache raised NameError and failed. LR-023 makes
        # that common: a run republished after its worker died finds the result
        # the dead run cached. A cache hit renders without the trend history,
        # which is not cached.
        closed_history: list = []
        closed_history_truncated = False
        cache_payload = {"type": report_type, "params": params}
        result = cache_get("report", cache_payload)
        if not result:
            print(f"🔍 REPORT RUN {run_id}: cache_miss, fetching from SimplyRETS")
            
            # Normalize report type for comparison
            rt_normalized = (report_type or "market_snapshot").lower().replace("_", "-").replace(" ", "-")
            
            # For Market Snapshot: Query Active, Closed, and Pending SEPARATELY for accurate metrics
            # Per ReportsGuide.md: Each status type needs its own query for accurate counts
            if rt_normalized in ("market-snapshot", "snapshot"):
                print(f"🔍 REPORT RUN {run_id}: Using separate Active/Closed/Pending queries")
                
                # Query 1: Active listings (current inventory)
                active_query = build_market_snapshot(_params)
                print(f"🔍 REPORT RUN {run_id}: active_query={active_query}")
                active_raw = fetch_properties(active_query, limit=1000)
                print(f"🔍 REPORT RUN {run_id}: fetched {len(active_raw)} Active properties")
                
                # Query 2: Closed listings (recent sales for metrics)
                closed_query = build_market_snapshot_closed(_params)
                print(f"🔍 REPORT RUN {run_id}: closed_query={closed_query}")
                closed_raw = fetch_properties(closed_query, limit=1000)
                print(f"🔍 REPORT RUN {run_id}: fetched {len(closed_raw)} Closed properties")
                
                # Query 3: Pending listings (contracts pending)
                pending_query = build_market_snapshot_pending(_params)
                print(f"🔍 REPORT RUN {run_id}: pending_query={pending_query}")
                pending_raw = fetch_properties(pending_query, limit=500)
                print(f"🔍 REPORT RUN {run_id}: fetched {len(pending_raw)} Pending properties")
                
                # Combine for extraction (mark each with status for metrics)
                raw = active_raw + closed_raw + pending_raw
                print(f"🔍 REPORT RUN {run_id}: combined {len(raw)} total properties")
            elif rt_normalized == "inventory":
                # INVENTORY: total Active + recent Closed, IN PARALLEL.
                #
                # Two queries because months of supply needs two different
                # windows and one request cannot carry both: the numerator is
                # ALL current inventory (no date filter) and the denominator is
                # closings in the last 90 days. They are fetched concurrently
                # rather than back-to-back, so the added wall-clock is
                # max(0, closed - active) rather than the sum — the same
                # ThreadPoolExecutor shape market_trends.py already uses for
                # the property report's gauge.
                #
                # The listings TABLE is served from the Active result, filtered
                # by list_date client-side in build_inventory_result, which is
                # what it already did. So this replaces one query with two, not
                # two with three.
                from concurrent.futures import ThreadPoolExecutor
                from .query_builders import build_inventory_active, build_inventory_closed
                from .vendors.simplyrets import count_properties_if_exact

                active_query = build_inventory_active(_params)
                closed_query = build_inventory_closed(_params)
                print(f"🔍 REPORT RUN {run_id}: inventory active_query={active_query}")
                print(f"🔍 REPORT RUN {run_id}: inventory closed_query={closed_query}")

                INVENTORY_FETCH_LIMIT = 1000

                # THE COUNT IS ONLY A COUNT OF THIS CITY IF THE QUERY WAS (D-087).
                #
                # `_location` sends `q=<city>`, a free-text search. Measured on
                # the demo feed: `q=Houston` matches 13 where `cities=Houston`
                # matches 12 — the extra is a Tomball listing whose text
                # mentions Houston. Every builder passes its ROWS through
                # `_filter_by_city`, so the table, the medians and
                # `counts["Active"]` are clean. `count=true` answers with a
                # header, and a header cannot be filtered.
                #
                # So on a city query the count and the rows describe different
                # populations, and the count is the months-of-supply NUMERATOR.
                # Publishing it would put a slightly-too-big inventory over this
                # city's sales rate — the same class of error as D-056, arriving
                # by a different route.
                #
                # When the location is fuzzy we do not ask for the count at all
                # (one fewer request, not one more), and `active_total` stays
                # None. That is not a new code path: it is the one that already
                # handles "the feed did not return the header", and it falls
                # back to the CITY-FILTERED row count with `active_was_truncated`
                # set if the fetch hit its ceiling — a floor that announces
                # itself, which `months_of_supply` refuses to publish from.
                #
                # THE COST IS REAL AND IT IS THE RIGHT TRADE. D-081 removed the
                # 1000-row ceiling for this figure; this puts it back for
                # city-based reports, where a market with more than 1000 active
                # listings now declines to state months of supply instead of
                # stating a contaminated one. ZIP-based reports keep the exact
                # count, because `postalCodes` is exact. The ceiling comes off
                # again the moment the probe confirms production honours
                # `cities` — `location_is_exact` already lists it, so that is a
                # one-line change in `_location` and nothing here.
                with ThreadPoolExecutor(max_workers=3) as pool:
                    # THE NUMERATOR IS A COUNT, NOT A LIST (D-081). Months of
                    # supply divides total inventory by a sales rate; it never
                    # needed the listings. One `count=true` request answers it
                    # exactly at any size, so the 1000-row ceiling that made
                    # large markets read as "not enough recent sales" (D-078)
                    # stops existing rather than moving.
                    fut_count = pool.submit(count_properties_if_exact, active_query)
                    # The listings are still fetched, for the TABLE — which
                    # shows recently-listed actives and filters client-side,
                    # because `mindate` does nothing (D-075, confirmed in
                    # production). Truncation here costs table rows, not a
                    # wrong metric, and the PDF caps the table at 200 anyway.
                    fut_active = pool.submit(fetch_properties, active_query, INVENTORY_FETCH_LIMIT)
                    fut_closed = pool.submit(fetch_properties, closed_query, INVENTORY_FETCH_LIMIT)
                    active_total = fut_count.result(timeout=90)
                    active_raw = fut_active.result(timeout=90)
                    closed_raw = fut_closed.result(timeout=90)

                # A fetch that hit its limit returns a FLOOR, not a count, and
                # months of supply divides by one and multiplies by the other.
                # Rather than publishing a number built on a truncated input,
                # the flags travel with the data and moi refuses. See D-056 —
                # the failure this whole line of work exists to stop is a
                # number that looks like a measurement and is not.
                # THE DENOMINATOR STILL COMES FROM THE LISTINGS, deliberately.
                # It could be a count too — `status=Closed&minclosedate=…` with
                # `count=true` — but that would make the sales rate depend
                # entirely on `minclosedate` being honoured, and the production
                # probe has confirmed only that the parameter FILTERS, not that
                # it filters correctly at a real date (D-074). The listings are
                # fetched and re-filtered on `close_date` client-side, which is
                # right under either answer. Switch this to a count when D-074's
                # 90-day corroboration lands, and not before.
                #
                # The numerator no longer needs a truncation flag at all: a
                # count cannot be truncated. `active_was_truncated` is kept for
                # the case where the feed does not return the header, in which
                # case `count_properties` returns None and the row count is a
                # floor again.
                _params = {
                    **_params,
                    "active_total": active_total,
                    "active_was_truncated": (
                        active_total is None
                        and len(active_raw) >= INVENTORY_FETCH_LIMIT
                    ),
                    "closed_was_truncated": len(closed_raw) >= INVENTORY_FETCH_LIMIT,
                }
                print(
                    f"🔍 REPORT RUN {run_id}: inventory active_total={active_total} "
                    f"(authoritative count), fetched {len(active_raw)} Active listings "
                    f"for the table, {len(closed_raw)} Closed "
                    f"(truncated: active={_params['active_was_truncated']}, "
                    f"closed={_params['closed_was_truncated']})"
                )
                raw = active_raw + closed_raw

            else:
                # Standard single query for other report types
                q = build_params(report_type, _params)
                print(f"🔍 REPORT RUN {run_id}: simplyrets_query={q}")
                raw = fetch_properties(q, limit=800)
                print(f"🔍 REPORT RUN {run_id}: fetched {len(raw)} properties from SimplyRETS")
            
            extracted = PropertyDataExtractor(raw).run()
            clean = filter_valid(extracted)
            print(f"🔍 REPORT RUN {run_id}: cleaned to {len(clean)} valid properties")

            # ===== TWELVE MONTHS OF CLOSINGS, for the trend chart (D-113) =====
            # This fetch did not exist. `MarketReportBuilder._build_monthly_trend`
            # has always read `closed_history`, nothing has ever written it, and
            # the guard returned None on every render — so §7.3's chart has
            # never appeared in a customer's report, and D-102's decision that
            # market_snapshot's page 1 carries the trend described a state
            # production could not reach.
            #
            # Only for the report types that USE it — the trend charts draw
            # it, price_bands sizes its boundaries from it (D-111). The other
            # five pay nothing: this is a second query, and a report that
            # will not use the answer should not buy it.
            if report_type in HISTORY_REPORT_TYPES:
                try:
                    hq = build_closed_history(_params)
                    print(f"🔍 REPORT RUN {run_id}: closed_history_query={hq}")
                    history_raw = fetch_properties(hq, limit=TREND_HISTORY_FETCH_LIMIT)
                    # A fetch that hit its ceiling is a FLOOR, not a year, and a
                    # median over an order-dependent subset of one is a wrong
                    # number that looks right. The flag travels with the data
                    # and compute/monthly_trend.py refuses — D-078's rule, the
                    # same contract `closed_was_truncated` already carries for
                    # months of supply.
                    closed_history_truncated = len(history_raw) >= TREND_HISTORY_FETCH_LIMIT
                    closed_history = PropertyDataExtractor(history_raw).run()
                    print(
                        f"🔍 REPORT RUN {run_id}: closed_history {len(closed_history)} rows "
                        f"(truncated={closed_history_truncated})"
                    )
                except Exception as hist_err:
                    # Non-fatal, and it degrades to exactly what shipped before
                    # this existed: no chart. A market report without a trend is
                    # a complete report; a report that failed to send because
                    # its chart could not be drawn is not.
                    print(
                        f"⚠️  REPORT RUN {run_id}: closed_history fetch failed "
                        f"(non-fatal, no trend chart): {hist_err}"
                    )
                    closed_history, closed_history_truncated = [], False
            
            # ===== ELASTIC WIDENING (auto-expand filters if too few results) =====
            # This ensures users almost never see empty reports
            widening_note = None
            if filters.get("price_strategy") and market_stats and len(clean) < 6:
                # Determine minimum results based on report type
                min_results = 4 if "featured" in (report_type or "").lower() else 6
                
                if len(clean) < min_results:
                    print(f"⚠️  REPORT RUN {run_id}: Only {len(clean)} results, attempting elastic widening")
                    
                    # Try widening up to 3 times
                    current_filters_intent = filters.copy()
                    for attempt in range(3):
                        widened = elastic_widen_filters(
                            current_filters_intent, 
                            market_stats, 
                            len(clean), 
                            min_results
                        )
                        if not widened:
                            print(f"⚠️  REPORT RUN {run_id}: Cannot widen further after {attempt} attempts")
                            break
                        
                        # Resolve widened filters
                        widened_resolved = resolve_filters(widened, market_stats)
                        widened_params = {**_params, "filters": widened_resolved}
                        
                        # Re-query with widened filters
                        q2 = build_params(report_type, widened_params)
                        print(f"🔍 REPORT RUN {run_id}: widened_query (attempt {attempt+1})={q2}")
                        raw2 = fetch_properties(q2, limit=800)
                        extracted2 = PropertyDataExtractor(raw2).run()
                        clean2 = filter_valid(extracted2)
                        print(f"🔍 REPORT RUN {run_id}: widened results: {len(clean2)} properties")
                        
                        if len(clean2) >= min_results:
                            # Success! Use widened results
                            clean = clean2
                            resolved_filters = widened_resolved
                            filters_label = build_filters_label(widened, widened_resolved, market_stats)
                            widening_note = widened.get("_widened_reason", "Expanded price range to match local market conditions")
                            print(f"✅ REPORT RUN {run_id}: elastic widening successful: {widening_note}")
                            break
                        
                        current_filters_intent = widened
            
            # Build context for report builders (include market-adaptive data)
            context = {
                "city": None if zips else _params.get("city"),
                "area_label": city,
                "zips": zips,
                "lookback_days": lookback,
                "generated_at": int(time.time()),
                "filters": resolved_filters or filters,  # Pass resolved filters
                # Set by the inventory branch above. A truncated fetch is a
                # floor, not a count, and months of supply must not be built
                # on one — the builder passes these straight to compute.moi.
                # D-111: price_bands sizes its boundaries from these. The
                # builders take `context`, not builder_data, so it has to
                # travel here as well as onto builder_data for the trend.
                "closed_history": closed_history,
                "closed_history_truncated": closed_history_truncated,
                "active_was_truncated": _params.get("active_was_truncated", False),
                "closed_was_truncated": _params.get("closed_was_truncated", False),
                # The authoritative active count (D-081), or None when the feed
                # did not return one — in which case the builder falls back to
                # counting the rows it was given.
                "active_total": _params.get("active_total"),
            }
            
            # Add market-adaptive metadata for PDF/email rendering
            if market_stats:
                context["market_stats"] = market_stats
            if filters_label:
                context["filters_label"] = filters_label
            
            print(f"🔍 REPORT RUN {run_id}: step=build_context")
            # Use report builder dispatcher to create result_json
            result = build_result_json(report_type, clean, context)
            
            # Add widening note if filters were expanded
            if widening_note:
                result["widening_note"] = widening_note
            
            # Add resolved filter info to result for PDF header display
            if filters_label:
                result["filters_label"] = filters_label
            if resolved_filters and resolved_filters.get("_resolved_from"):
                result["price_resolved_from"] = resolved_filters["_resolved_from"]
            
            cache_set("report", cache_payload, result, ttl_s=900)  # 15 minutes
            print(f"✅ REPORT RUN {run_id}: data_fetch complete (from SimplyRETS)")
        else:
            print(f"✅ REPORT RUN {run_id}: data_fetch complete (from cache)")

        # 3) Photo proxy (gallery/featured): rewrite MLS photo URLs to R2 presigned URLs.
        #
        # IMPORTANT:
        # - Do this *after* cache_get/cache_set so we don't cache run-specific signed URLs.
        # - Do this *before* saving result_json so the /print/[runId] page uses proxied photos.
        rt_norm = (report_type or "").lower()
        PHOTO_PROXY_REPORT_TYPES = {
            "new_listings_gallery", "featured_listings", "open_houses",
            "market_snapshot", "closed", "inventory", "price_bands", "new_listings",
        }
        if rt_norm in PHOTO_PROXY_REPORT_TYPES and isinstance(result, dict):
            try:
                print(f"🖼️  Photo proxy to R2: report_type={rt_norm}, run_id={run_id}")
                # Mutate in place; safe because we only do this on the per-run `result`
                # and we intentionally avoid caching the mutated/signed URLs.
                proxy_report_photos_inplace(result, account_id=account_id, run_id=run_id)
            except Exception as e:
                # Never fail the report run just because photos couldn't be proxied.
                print(f"⚠️  Photo proxy failed; continuing with original URLs: {type(e).__name__}: {e}")

        # 4) Save result_json
        print(f"🔍 REPORT RUN {run_id}: step=save_result_json")
        _keep_lease(run_id, lease_token)
        with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(f"SET LOCAL app.current_account_id TO '{account_id}'")
                cur.execute("UPDATE report_generations SET result_json=%s WHERE id=%s" + OWNED,
                            (safe_json_dumps(result), run_id, *owned(run_id, lease_token)))
                _owned_write(cur, run_id, lease_token)
        print(f"✅ REPORT RUN {run_id}: save_result_json complete")

        # 5) Generate PDF — server-side (themed) or legacy (frontend navigation)
        #
        # Always render via the new MarketReportBuilder. The legacy
        # /print/{runId} frontend path produced unbranded PDFs missing the
        # Outfit font, themed header, and AI narrative — so we never fall
        # back to it.
        #
        # NO THEME ON THIS PATH (D-164). `report_generations.theme_id` used to
        # be read here, defaulted, logged and handed to the builder, and
        # `MarketReportBuilder` reads no theme: market reports are coloured by
        # the accent colour and the brand. So the run's accent colour is what
        # is read and logged — the one choice that changes the page — and the
        # column is left to the writers that still fill it, read by nothing.
        theme_accent = None
        with psycopg.connect(DATABASE_URL, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute(f"SET LOCAL app.current_account_id TO '{account_id}'")
                cur.execute(
                    "SELECT accent_color FROM report_generations WHERE id=%s",
                    (run_id,),
                )
                accent_row = cur.fetchone()
                if accent_row:
                    theme_accent = accent_row[0]
            conn.commit()

        _keep_lease(run_id, lease_token)
        print(
            f"🔍 REPORT RUN {run_id}: step=generate_pdf "
            f"(server-side, accent={theme_accent or 'brand'})"
        )
        from .market_builder import MarketReportBuilder

        # Load agent info + hierarchy-resolved branding
        branding_ctx = {}
        with psycopg.connect(DATABASE_URL, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute(f"SET LOCAL app.current_account_id TO '{account_id}'")
                cur.execute("""
                    SELECT u.first_name, u.last_name, u.job_title, u.phone,
                           u.email, COALESCE(u.photo_url, u.avatar_url),
                           u.company_name, a.name
                    FROM accounts a
                    LEFT JOIN users u ON u.account_id = a.id
                    WHERE a.id = %s::uuid LIMIT 1
                """, (account_id,))
                brow = cur.fetchone()
                brand, _ = _resolve_email_brand(cur, account_id)
                if brow:
                    agent_name = f"{brow[0] or ''} {brow[1] or ''}".strip()
                    branding_ctx = {
                        "agent_name": agent_name,
                        "agent_title": brow[2] or "",
                        "agent_phone": brow[3] or "",
                        "agent_email": brow[4] or "",
                        "agent_photo_url": brow[5] or (brand or {}).get("rep_photo_url"),
                        "company_name": (brand or {}).get("display_name") or brow[6] or brow[7] or "",
                        "logo_url": (brand or {}).get("logo_url"),
                        # PDFShift footer uses a dark-on-light logo; falls back to
                        # the header logo when no dedicated footer_logo_url is set.
                        "footer_logo_url": (brand or {}).get("footer_logo_url") or (brand or {}).get("logo_url"),
                        "primary_color": (brand or {}).get("primary_color"),
                        "accent_color": (brand or {}).get("accent_color"),
                    }
            conn.commit()

        # Merge result_json + branding for the builder
        builder_data = {}
        if isinstance(result, dict):
            builder_data.update(result)
        builder_data["report_type"] = report_type
        # D-113. Set here rather than in a report builder because it is the
        # same twelve months whatever the report is about, and because the
        # builders take `listings` — not a second result set.
        builder_data["closed_history"] = closed_history
        builder_data["closed_history_truncated"] = closed_history_truncated
        builder_data["accent_color"] = theme_accent or branding_ctx.get("accent_color")
        builder_data["branding"] = branding_ctx

        # NO AI NARRATIVE. The market PDF printed one only on the legacy page,
        # which every kind has left (D-255) and which was deleted on
        # 2026-10-28; Design's page renders none. An unknown `report_type` is
        # rendered as `market_snapshot` by the builder, so no path needs it.
        builder = MarketReportBuilder(builder_data)
        html_content = builder.render_html()
        # HERO-EVERY-PAGE — Big gradient hero header repeats on EVERY page via
        # PDFShift's `header` param. Agent footer repeats on every page via
        # PDFShift's `footer` param. Both use start_at=1 (PDFShift requires
        # header.start_at and footer.start_at to match when either > 1).
        header_html = builder.render_page_header_html()
        footer_html = builder.render_page_footer_html()
        print(
            f"🔍 REPORT RUN {run_id}: server-side HTML rendered "
            f"(body={len(html_content)} chars, header={len(header_html)}, "
            f"footer={len(footer_html)})"
        )

        # Embed external image URLs as base64 in body + header + footer docs.
        # PDFShift renders header/footer in a separate context — external images
        # need to be inlined to render reliably (avoid R2 presigned URL escaping
        # issues, MLS allowlists, etc.).
        logger.info("Embedding images as base64 for market report PDF (body + header + footer)...")
        html_content = embed_images_as_base64(html_content)
        header_html = embed_images_as_base64(header_html)
        footer_html = embed_images_as_base64(footer_html)

        # D-101 — `html_url` is None here, and that is the fix rather than a
        # gap. render_pdf returns the URL the PDF was rendered FROM, and this
        # call renders from `html_content`, so there is no such URL. It used to
        # return `{DEV_BASE}/print/{run_id}` regardless; that got written to
        # report_generations.html_url and surfaced in the app as "view in
        # browser", which opened the LEGACY build — a visibly different
        # document from the PDF the customer was sent.
        #
        # The link now disappears (all three call sites in apps/web guard on
        # truthiness) rather than showing the wrong report. Bringing it back
        # means serving THIS html_content, not that route. See D-101.
        pdf_path, html_url = render_pdf(
            run_id=run_id,
            account_id=account_id,
            html_content=html_content,
            header_html=header_html,
            footer_html=footer_html,
            header_start_at=1,
            footer_start_at=1,
            print_base=DEV_BASE,
        )
        print(f"✅ REPORT RUN {run_id}: generate_pdf complete (path={pdf_path})")
        
        # 6) Upload PDF to Cloudflare R2
        _keep_lease(run_id, lease_token)
        print(f"🔍 REPORT RUN {run_id}: step=upload_pdf")
        # Create descriptive filename: City_ReportType_RunId.pdf
        # Sanitize city name (remove spaces, special chars)
        safe_city = (city or "Market").replace(" ", "_").replace(",", "").replace(".", "")[:30]
        
        # Use preset_display_name if available (e.g., "First-Time Buyer" instead of "NewListingsGallery")
        preset_name = result.get("preset_display_name") if isinstance(result, dict) else None
        if preset_name:
            # Convert "First-Time Buyer" to "FirstTimeBuyer"
            safe_report_type = preset_name.replace("-", "").replace(" ", "").replace("'", "")
        else:
            # Map report_type to title case
            report_type_map = {
                "market_snapshot": "MarketSnapshot",
                "new_listings": "NewListings",
                "closed": "ClosedSales",
                "inventory": "Inventory",
                "price_bands": "PriceBands",
                "open_houses": "OpenHouses",
                "new_listings_gallery": "NewListingsGallery",
                "featured_listings": "FeaturedListings",
            }
            safe_report_type = report_type_map.get(report_type, report_type.replace("_", "").title())
        pdf_filename = f"{safe_city}_{safe_report_type}_{run_id[:8]}.pdf"
        s3_key = f"reports/{account_id}/{pdf_filename}"
        pdf_url = upload_to_r2(pdf_path, s3_key)
        print(f"✅ REPORT RUN {run_id}: upload_pdf complete (url={pdf_url[:100] if pdf_url else None}...)")
        
        # JSON URL (future: could upload result_json to R2 too)
        json_url = f"{DEV_BASE}/api/reports/{run_id}/data"

        print(f"🔍 REPORT RUN {run_id}: step=mark_completed")
        _keep_lease(run_id, lease_token)
        with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(f"SET LOCAL app.current_account_id TO '{account_id}'")
                cur.execute("""
                    UPDATE report_generations
                    SET status='completed', html_url=%s, json_url=%s, pdf_url=%s, processing_time_ms=%s
                    WHERE id = %s
                """ + OWNED, (html_url, json_url, pdf_url, int((time.perf_counter()-started)*1000), run_id,
                              *owned(run_id, lease_token)))
                _owned_write(cur, run_id, lease_token)
        print(f"✅ REPORT RUN {run_id}: mark_completed SUCCESS")

        # 6) Send email if this was triggered by a schedule
        #
        # D-063. This used to read `if schedule_id and pdf_url:` — a single
        # condition guarding the entire email block, so a falsy pdf_url skipped
        # the send in its entirety: no email, no exception, nothing logged, and
        # (before D-061) no status update either. A scheduled report would be
        # marked `completed`, the recipient would get nothing, and the only
        # trace anywhere would be a NULL pdf_url on a row nobody queries.
        #
        # NOT CURRENTLY REACHABLE, and this is written down rather than
        # implied: `upload_to_r2` (utils/r2.py:29) returns a public URL, a
        # presigned URL, or a dev stub, and raises on failure — it has no path
        # that returns None or "". `pdf_url` is bound only at :1355 from that
        # call, so if control reaches here it is truthy. A raise instead lands
        # in the outer handler, which records `failed` correctly.
        #
        # It is guarded anyway because the distance to reachable is one
        # plausible refactor of upload_to_r2 — "return None instead of raising
        # so one bad upload doesn't kill the run" is a change someone makes on
        # purpose, and it would turn this into silent non-delivery the same
        # day, with nothing in any table to show for it.
        tracked_status = None
        if lease_token and not pdf_url:
            logger.error("REPORT RUN %s: report completed but no PDF URL; nothing sent", run_id)
            scheduled_runs.finish(DATABASE_URL, run_id, lease_token, scheduled_runs.FAILED,
                                  "report completed without a PDF URL; nothing was sent")
        elif lease_token:
            tracked_status = _deliver_tracked(account_id, run_id, schedule_id, lease_token,
                                              report_type, lookback, result, pdf_url)
        elif schedule_id and not pdf_url:
            logger.error(
                "REPORT RUN %s: report completed but no PDF URL — schedule %s "
                "will not be emailed. Recording as failed rather than skipping "
                "silently.",
                run_id, schedule_id,
            )
            try:
                with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT set_config('app.current_account_id', %s, false)",
                            (str(account_id),),
                        )
                        cur.execute("""
                            UPDATE schedule_runs
                            SET status = 'failed',
                                error = 'report completed without a PDF URL; nothing was sent',
                                finished_at = NOW()
                            WHERE report_run_id = %s::uuid
                        """, (run_id,))
            except Exception as e:
                logger.warning(f"Could not record the missing-PDF failure: {e}")

        elif schedule_id and pdf_url:
            try:
                print(f"📧 Sending schedule email for schedule_id={schedule_id}")

                with psycopg.connect(DATABASE_URL, autocommit=False) as conn:
                    with conn.cursor() as cur:
                        cur.execute(f"SET LOCAL app.current_account_id TO '{account_id}'")

                        cur.execute("""
                            SELECT recipients, city, zip_codes
                            FROM schedules
                            WHERE id = %s
                        """, (schedule_id,))
                        schedule_row = cur.fetchone()

                        if not schedule_row:
                            print(f"⚠️  Schedule {schedule_id} not found, skipping email")
                        else:
                            recipients_raw, sched_city, sched_zips = schedule_row
                            recipients = resolve_recipients_to_emails(cur, account_id, recipients_raw)

                            status_code, _ = _send_and_log_report_email(
                                conn, cur, account_id, run_id, recipients,
                                report_type, sched_city, sched_zips, lookback,
                                result, pdf_url, schedule_id=schedule_id,
                            )

                            try:
                                if status_code == NOT_SENT_MATCHED_NOTHING:
                                    run_status = 'skipped_empty'  # D-110
                                else:
                                    run_status = 'completed' if status_code in (200, 202) else 'failed_email'
                                # Keyed on report_run_id, like the skipped_limit
                                # writer above and the failed writer below.
                                #
                                # It used to select "the newest queued row for
                                # this schedule", which is not the same row as
                                # the run that is finishing. Once any row was
                                # stranded, a later successful run updated its
                                # own newer row and left the old one at 'queued'
                                # forever — 35 of the 57 stranded rows in
                                # production are that, over work that had
                                # completed. See D-061.
                                cur.execute("""
                                    UPDATE schedule_runs
                                    SET status = %s,
                                        finished_at = NOW()
                                    WHERE report_run_id = %s::uuid
                                """, (run_status, run_id))
                            except Exception as update_error:
                                logger.warning(f"Failed to update schedule_run status (non-critical): {update_error}")

                            conn.commit()

            except Exception as email_error:
                print(f"⚠️  Email send failed: {email_error}")
                with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
                    with conn.cursor() as cur:
                        # Only when no attempt row exists — i.e. the failure
                        # happened BEFORE _send_and_log_report_email got as far
                        # as recording one (the schedule lookup, the recipient
                        # resolution). If it did record one, that row has
                        # already been closed out as 'failed' on its own
                        # connection, and inserting here would double-count:
                        # admin.py:113 and :197 COUNT(*) this table.
                        cur.execute("""
                            INSERT INTO email_log (account_id, schedule_id, report_id, provider, to_emails, subject, response_code, status, error)
                            SELECT %s, %s, %s, %s, %s, %s, %s, 'failed', %s
                            WHERE NOT EXISTS (
                                SELECT 1 FROM email_log WHERE report_id = %s::uuid
                            )
                        """, (
                            account_id, schedule_id, run_id, 'sendgrid',
                            [], 'Failed to send', 500, str(email_error),
                            run_id,
                        ))
                        # The run must reach a terminal state here. This handler
                        # catches before the outer one at the end of the task
                        # sees anything, so without this write the run sits at
                        # 'queued' forever with the traceback only in email_log.
                        # That is why a crash on the email path was invisible in
                        # the failed-runs table. See D-061.
                        cur.execute("""
                            UPDATE schedule_runs
                            SET status = 'failed_email',
                                error = %s,
                                finished_at = NOW()
                            WHERE report_run_id = %s::uuid
                        """, (str(email_error)[:2000], run_id))

        # 6b) Ad-hoc email delivery (wizard "Generate & Send")
        if not schedule_id and (params or {}).get("send_email") and (params or {}).get("recipients") and pdf_url:
            try:
                print(f"📧 REPORT RUN {run_id}: ad-hoc email delivery")

                with psycopg.connect(DATABASE_URL, autocommit=False) as conn:
                    with conn.cursor() as cur:
                        cur.execute(f"SET LOCAL app.current_account_id TO '{account_id}'")

                        # Normalize recipients: dicts become JSON strings for resolve_recipients_to_emails
                        raw = params["recipients"]
                        normalized = [json.dumps(r) if isinstance(r, dict) else str(r) for r in raw]
                        recipients = resolve_recipients_to_emails(cur, account_id, normalized)

                        # Always CC the agent (account owner)
                        cur.execute("""
                            SELECT u.email FROM users u
                            WHERE u.account_id = %s::uuid
                            ORDER BY u.created_at LIMIT 1
                        """, (account_id,))
                        agent_row = cur.fetchone()
                        if agent_row and agent_row[0] and agent_row[0] not in recipients:
                            recipients.append(agent_row[0])

                        if not recipients:
                            print(f"⚠️  REPORT RUN {run_id}: no valid recipients, skipping ad-hoc email")
                        else:
                            _send_and_log_report_email(
                                conn, cur, account_id, run_id, recipients,
                                report_type, city, zips, lookback,
                                result, pdf_url,
                            )
                            conn.commit()

            except Exception as email_error:
                print(f"⚠️  Ad-hoc email send failed (non-fatal): {email_error}")
                logger.warning(f"Ad-hoc email failed for run {run_id}: {email_error}")

        # 7) PASS S3: Reset consecutive failures on success
        if schedule_id and (lease_token is None or tracked_status == scheduled_runs.COMPLETED):
            try:
                with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
                    with conn.cursor() as cur:
                        cur.execute(f"SET LOCAL app.current_account_id TO '{account_id}'")
                        cur.execute("""
                            UPDATE schedules
                            SET consecutive_failures = 0,
                                last_error = NULL,
                                last_error_at = NULL
                            WHERE id = %s::uuid
                        """, (schedule_id,))
                        print(f"✅ Reset failure count for schedule {schedule_id}")
            except Exception as reset_error:
                print(f"⚠️  Failed to reset failure count (non-critical): {reset_error}")
        
        # 8) Webhook
        payload = {"report_id": run_id, "status": "completed", "html_url": html_url, "pdf_url": pdf_url, "json_url": json_url}
        _deliver_webhooks(account_id, "report.completed", payload)
        return {"ok": True, "run_id": run_id}

    except Exception as e:
        # Another worker owns this run now (LR-023 §4): this one writes nothing
        # more, sends nothing and notifies nobody. Guarded like everything else
        # in this handler (D-071).
        try:
            superseded = isinstance(e, scheduled_runs.Superseded)
            if superseded:
                logger.warning("REPORT RUN %s: superseded by another owner; stopping", run_id)
        except Exception as check_error:
            logger.error("REPORT RUN %s: could not check for a superseded owner: %s",
                         run_id, check_error)
            superseded = False
        if superseded:
            return {"ok": False, "reason": "superseded", "run_id": run_id}

        # PASS S3: Track failures and auto-pause after threshold
        error_msg = str(e)[:2000]  # Truncate to 2KB

        # GUARDED, because an exception raised in here escapes the task (D-071).
        # Everything below is bookkeeping about a failure that has already
        # happened; none of it can undo that failure, and none of it is worth
        # losing the `return` at the end of this handler for. Before this guard
        # the connection attempt was the one route that reached the retry
        # decorator, and it reached it by re-running the send.
        #
        # A failure to record the failure is itself worth seeing, so it is
        # logged with the original error beside it — a bare `except: pass` here
        # would mean a run that failed twice over, visibly neither time.
        try:
            recorded = _record_generation_failure(run_id, account_id, schedule_id, error_msg,
                                                  token=lease_token)
            if recorded in ("superseded", scheduled_runs.NEEDS_REVIEW):
                # LR-023: superseded, the run is not ours to fail or report; a
                # claimed send may have gone out, so no "didn't go out" email.
                return {"ok": False, "reason": recorded, "run_id": run_id}
        except Exception as bookkeeping_error:
            logger.error(
                "REPORT RUN %s: failed to RECORD the failure — the run may be "
                "left mid-flight for the stale sweep to catch. Original error: "
                "%s. Bookkeeping error: %s",
                run_id, error_msg, bookkeeping_error, exc_info=True,
            )

        # Guarded here as well, in its own block so a bookkeeping failure does
        # not also cost the owner their notification.
        #
        # This function does guard itself internally — but its first three
        # statements sit OUTSIDE that guard, and a test written to exempt it
        # caught that rather than taking the exemption on trust. Depending on
        # another function's internal shape for this handler's safety is the
        # implicit coupling this project keeps getting caught by. Three lines
        # here removes the dependency instead of documenting it.
        try:
            _send_failure_notification(
                account_id=account_id,
                schedule_id=schedule_id,
                report_type=report_type,
                city=(params or {}).get("city"),
                error_msg=error_msg,
            )
        except Exception as notify_error:
            logger.error(
                "REPORT RUN %s: failure notification raised. Original error: "
                "%s. Notification error: %s",
                run_id, error_msg, notify_error, exc_info=True,
            )

        return {"ok": False, "error": error_msg}


def _record_generation_failure(run_id, account_id, schedule_id, error_msg, token=None):
    """
    Write the terminal failure state for a run, and count it against the
    schedule's auto-pause threshold.

    Lifted out of `generate_report`'s handler unchanged, so that the handler
    can guard it. See D-071: inline, this code's own failure escaped the task
    and triggered a retry that re-sent the report.

    NOTE for whoever makes retries real: this runs on every attempt. Called
    from a retrying task it would increment `consecutive_failures` once per
    attempt — auto-pausing a schedule after a single transient failure — and
    would mark `schedule_runs` failed for a run that later succeeded. It needs
    to become last-attempt-only before `autoretry_for` goes back on.

    With `token` (LR-023, a recovery-tracked run) the schedule_runs write is
    conditioned on the lease and made first. Returns "superseded" (nothing
    written) or "needs_review" (a claimed send: nothing else written, no count
    toward auto-pause, no failure email); True otherwise.
    """
    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Parameterised rather than interpolated into SQL text — the
            # same construct hardened in the ticker in #64, found by
            # grepping for it rather than for its symptom (§0.6 rule 4).
            # Note this connection is autocommit, so `is_local => true`
            # would scope the setting to a transaction that does not exist;
            # false is correct here, and the connection closes with the
            # `with` block.
            cur.execute(
                "SELECT set_config('app.current_account_id', %s, false)",
                (str(account_id),),
            )

            if token:
                # LR-023: the owner's terminal write first, under its token.
                # Superseded: nothing more. A claimed send: needs_review, and
                # the report itself stays as it is, uncounted and unannounced,
                # because the email may well have gone out.
                written = scheduled_runs.finish_after_error(cur, run_id, token, "failed", error_msg)
                if written is None:
                    return "superseded"
                if written == scheduled_runs.NEEDS_REVIEW:
                    return scheduled_runs.NEEDS_REVIEW

            # Update report_generations
            cur.execute("UPDATE report_generations SET status='failed', error=%s WHERE id=%s",
                        (error_msg, run_id))

            # Update schedule_runs if this was a scheduled report
            if schedule_id and not token:
                try:
                    cur.execute("""
                        UPDATE schedule_runs
                        SET status = 'failed',
                            error = %s,
                            finished_at = NOW()
                        WHERE report_run_id = %s::uuid
                    """, (error_msg, run_id))
                except Exception:
                    pass  # Non-critical
            
            # PASS S3: Increment consecutive failures and check threshold
            if schedule_id:
                cur.execute("""
                    UPDATE schedules
                    SET consecutive_failures = consecutive_failures + 1,
                        last_error = %s,
                        last_error_at = NOW()
                    WHERE id = %s::uuid
                    RETURNING consecutive_failures
                """, (error_msg, schedule_id))
                
                result = cur.fetchone()
                if result:
                    consecutive_failures = result[0]
                    print(f"⚠️  Schedule {schedule_id} failure count: {consecutive_failures}")
                    
                    # Auto-pause after AUTO_PAUSE_AFTER consecutive failures
                    if consecutive_failures >= AUTO_PAUSE_AFTER:
                        cur.execute("""
                            UPDATE schedules
                            SET active = false
                            WHERE id = %s::uuid
                        """, (schedule_id,))
                        print(f"🛑 Auto-paused schedule {schedule_id} after {consecutive_failures} consecutive failures")
    return True


def _consumer_already_delivered(cur, report_id: str):
    """
    Has this consumer report already gone out? Returns a reason, or None.

    D-069. `task_acks_late` is worker-wide, so a worker that dies mid-task
    hands this one back too — and it sets `status='processing'` at the top with
    no already-sent check, so a redelivery repeats the whole thing: a second
    text to the consumer, a second SMS credit spent, and a second "you have a
    new lead" to the agent.

    Same shape as `_already_delivered` for scheduled reports (#61), and the
    same reasoning about what it must NOT block on: `failed` never blocks,
    because a retry is exactly what that state is for.

    Reads the timestamps rather than only the status, because they are the
    columns that record an irreversible act. A row whose status was later
    changed but which carries `consumer_sms_sent_at` has still had a text sent.
    """
    cur.execute("""
        SELECT status, consumer_sms_sent_at, consumer_email_sent_at
        FROM consumer_reports
        WHERE id = %s::uuid
    """, (report_id,))
    row = cur.fetchone()
    if not row:
        return None
    status, sms_at, email_at = row
    if sms_at:
        return f"an SMS was already sent at {sms_at.isoformat()}"
    if email_at:
        return f"an email was already sent at {email_at.isoformat()}"
    if status == 'sent':
        return "the report is already marked sent"
    return None


# LR-019: what a consumer failure may say, and whether trying again can help.
#
# THE COLUMN IS `error_message`. Every failure write in this flow used `error`,
# a column `consumer_reports` has never had (0038_mobile_reports.sql:36), so each
# one raised inside its own error handling. The specific reason was lost, the
# outer handler's write raised too and was swallowed, and the row was left at
# `processing` for good: the viewer and the agent waited on a report that had
# already failed.
CONSUMER_FAILURE_MAX = 500
_CONTACT_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Seven or more characters of digits, spaces and phone punctuation: a phone
# number in any of the shapes Twilio and our own messages quote it. Short
# numbers (an HTTP status, a five-digit Twilio code) are left alone.
_CONTACT_PHONE = re.compile(r"\+?\d[\d\s().-]{5,}\d")
_SECRET_TOKEN = re.compile(r"(?i)\b(bearer\s+|sk_[a-z]+_|re_)[A-Za-z0-9_-]{6,}")



def consumer_failure_text(reason) -> str:
    """The stored reason: no contact details, no secrets, bounded length.

    The row is read by operators and shown in the product; the lead's phone
    number and email address are already in their own columns and do not
    belong in a free-text error, and neither does a provider key.
    """
    text = str(reason or "").strip() or "Delivery failed"
    text = _SECRET_TOKEN.sub(lambda m: m.group(1) + "[redacted]", text)
    text = _CONTACT_EMAIL.sub("[email]", text)
    text = _CONTACT_PHONE.sub("[phone]", text)
    return text[:CONSUMER_FAILURE_MAX]


# What became of one send we attempted, as far as we can know:
#   SEND_SENT     the provider accepted it.
#   SEND_RETRY    the provider refused it without creating a message, for a
#                 reason that can pass (429), or the connection never opened.
#                 Sending again cannot duplicate anything.
#   SEND_REFUSED  refused for a reason another attempt cannot fix, or never
#                 attempted (no configuration, an invalid number).
#   SEND_UNKNOWN  the request may have reached the provider and the answer was
#                 lost: a timeout, a dropped connection, a 5xx, anything we
#                 cannot account for. The message may be in the person's hands.
#
# Owner decision (DECISIONS_AND_LANES.md, "Unknown send outcome"): an unknown
# outcome is held for operator review and alerted, and is NEVER sent again
# automatically. Twilio's message create and Resend's send give us no
# idempotency key this flow relies on, so a resend can reach the person twice.
SEND_SENT, SEND_RETRY, SEND_REFUSED, SEND_UNKNOWN = "sent", "retry", "refused", "unknown"

# send_sms refusals made before any call to Twilio.
_SMS_NOT_ATTEMPTED = ("Twilio not configured", "Invalid phone number")


def sms_outcome(result: dict) -> str:
    """Classify a `send_sms` result. Absence of evidence is not a refusal."""
    if result.get("success"):
        return SEND_SENT
    if result.get("outcome_unknown"):
        return SEND_UNKNOWN
    status = result.get("http_status")
    if result.get("error_code") is not None or status is not None:
        # Twilio answered with an error, so it did not create the message.
        if status == 429 or result.get("error_code") == 20429:
            return SEND_RETRY
        if isinstance(status, int) and status >= 500:
            return SEND_UNKNOWN
        return SEND_REFUSED
    if str(result.get("error") or "").startswith(_SMS_NOT_ATTEMPTED):
        return SEND_REFUSED
    return SEND_UNKNOWN


def email_outcome(status_code, error) -> str:
    """Classify a Resend call: its HTTP status, or the exception it raised."""
    if error is not None:
        # Only a connection that never opened is proof nothing was sent.
        if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)):
            return SEND_RETRY
        return SEND_UNKNOWN
    if status_code in (200, 201):
        return SEND_SENT
    if status_code == 429:
        return SEND_RETRY
    if isinstance(status_code, int) and 400 <= status_code < 500:
        return SEND_REFUSED
    return SEND_UNKNOWN


CONSUMER_NEEDS_REVIEW = "needs_review"
# Written BEFORE the provider is called and replaced by the outcome after it.
# A row still `sending` when a run starts, or when the outer handler runs, had
# a send started whose outcome nobody recorded: that is an unknown outcome.
CONSUMER_SENDING = "sending"


def _held_text(channel: str, reason: str) -> str:
    """The stored reason for a hold: what happened, and that nothing was resent."""
    return consumer_failure_text(
        f"{reason}; the {channel} may have been delivered, so it was not sent "
        "again. Needs operator review."
    )


def _post_consumer_email(request: dict):
    """One Resend call. Returns (response, exception); exactly one is None."""
    try:
        return httpx.post(request["url"], headers=request["headers"],
                          json=request["json"], timeout=15.0), None
    except Exception as e:
        logger.warning("Resend email to consumer failed: %s", type(e).__name__)
        return None, e


def _resend_email_id(resp):
    try:
        return (resp.json() or {}).get("id")
    except Exception:
        return None


def _resend_said(resp, error) -> str:
    if error is None:
        return f"status {getattr(resp, 'status_code', None)}"
    return f"no response: {type(error).__name__}: {error}"


def _record_consumer_delivery_failure(cur, report_id: str, reason: str):
    """
    Record that delivery did NOT happen, and why.

    D-031/D-032. Four separate branches used to write `status='sent'` for an
    email that was never attempted, an email the provider rejected, and a
    report with no usable delivery method at all. `sent` is not a hopeful
    default; it is a claim, and `consumer_sms_sent_at` / `consumer_email_sent_at`
    are the evidence for it.

    Uses the EXISTING `failed` status rather than inventing a value. That is
    #56's answer applied: `email_log` gained `sending` because it needed to
    express a state that did not exist — an attempt in flight. Here the state
    does exist and is already used on the adjacent path (`Delivery failed`),
    so a new value would only be a status no UI has ever seen, which is the
    note #56 and #61 both had to write about themselves.

    The reason is stored, not just logged. D-064's lesson: a log line is not a
    record — retention is short and logs cannot be queried beside the rows they
    explain. "Why did this lead never get their report?" has to be answerable
    from the table.
    """
    text = consumer_failure_text(reason)
    # LR-020: only while this run holds no claim, and never over a claim, a
    # hold or a delivery (Rule 1). Used where nothing could be sent.
    cur.execute("""
        UPDATE consumer_reports
        SET status = 'failed', error_message = %s
        WHERE id = %s::uuid
          AND status = 'processing'
          AND delivery_attempt_id IS NULL
          AND consumer_sms_sent_at IS NULL AND consumer_email_sent_at IS NULL
    """, (text, report_id))
    logger.error("CONSUMER REPORT %s: not delivered — %s", report_id, text)



def consumer_comps_range(comparables):
    """Lowest and highest CLOSED comparable sale — the PDF's range rule
    (`PropertyReportBuilder._v2_closed_prices`). Empty when there are none."""
    prices = []
    for c in comparables or []:
        if str(c.get("status") or "").strip().lower() not in ("closed", "sold"):
            continue
        # LR-018: `close_price` is authoritative when the comp carries it; the
        # API's `comp_summary._price` applies the same rule.
        keys = ("close_price",) if "close_price" in c else ("sale_price", "price", "close_price")
        for key in keys:
            try:
                price = float(c.get(key) or 0)
            except (TypeError, ValueError):
                price = 0
            if price > 0:
                prices.append(price)
                break
    if not prices:
        return {}
    prices.sort()
    return {"low": int(prices[0]), "high": int(prices[-1]), "count": len(prices)}


def _consumer_branding_defaults() -> dict:
    return {
        "primary_color": None, "secondary_color": None, "brand_logo": None, "email_logo": None,
        "theme_id": _theme_registry.DEFAULT_THEME_ID, "account_name": "", "job_title": None,
        "license_number": None, "agent_photo": None, "company_name": "", "agent_email": "",
    }


def _consumer_branding(cur, account_id, agent_id) -> dict:
    """The account's branding and THE REPORT'S OWN AGENT's details (D-306)."""
    cur.execute("""
        SELECT
            a.primary_color, a.secondary_color,
            a.logo_url, a.email_logo_url,
            a.default_theme_id, a.name,
            u.job_title, u.license_number,
            COALESCE(u.photo_url, u.avatar_url),
            u.company_name, u.email
        FROM accounts a
        JOIN users u ON u.account_id = a.id
        WHERE a.id = %s::uuid AND u.id = %s::uuid
    """, (str(account_id), str(agent_id)))
    row = cur.fetchone()
    if not row:
        brand = _consumer_branding_defaults()
        brand.update(primary_color="#1B365D", secondary_color="#B8860B",
                     job_title="", license_number="", agent_photo="")
        return brand
    (primary_color, secondary_color, brand_logo, email_logo, theme_id, account_name,
     job_title, license_number, agent_photo, company_name, agent_email) = row
    return {
        "primary_color": primary_color, "secondary_color": secondary_color,
        "brand_logo": brand_logo, "email_logo": email_logo, "theme_id": theme_id,
        "account_name": account_name, "job_title": job_title, "license_number": license_number,
        "agent_photo": agent_photo, "company_name": company_name, "agent_email": agent_email,
    }


def _render_consumer_pdf(*, report_id, account_id, generation_id, property_data, comparables,
                         prop_address, prop_city, prop_state, prop_zip, agent_name, agent_phone,
                         brand) -> tuple:
    """Render the homeowner's PDF and upload it to its own object. Returns (url, key).

    Shared by the delivery task and the recovery task (LR-022), so a recovered
    PDF is built by the same code from the same stored data. Raises on failure.
    """
    # D-140: the report data is built by one function, never a literal here.
    from .consumer_report_data import build_consumer_report_data
    from .property_builder import PropertyReportBuilder

    report_data_for_pdf = build_consumer_report_data(
        property_data=property_data,
        prop_address=prop_address,
        prop_city=prop_city,
        prop_state=prop_state,
        prop_zip=prop_zip,
        comparables=comparables,
        theme_id=brand["theme_id"],
        primary_color=brand["primary_color"],
        secondary_color=brand["secondary_color"],
        brand_logo=brand["brand_logo"],
        account_name=brand["account_name"],
        agent_name=agent_name,
        agent_phone=agent_phone,
        agent_email=brand["agent_email"],
        job_title=brand["job_title"],
        license_number=brand["license_number"],
        agent_photo=brand["agent_photo"],
        company_name=brand["company_name"],
    )
    html_content = PropertyReportBuilder(report_data_for_pdf).render_html()
    logger.info("CMA PDF HTML rendered: %d chars", len(html_content))
    html_content = embed_images_as_base64(html_content)

    # LR-020 §3.2: both renderers write PDF_DIR/<run_id>.pdf, so the run id
    # carries the generation (Codex review of c57e505b); with html_content
    # given, run_id only names that local file.
    pdf_path, _ = render_pdf(
        run_id=consumer_delivery.pdf_render_id(report_id, generation_id),
        account_id=str(account_id),
        html_content=html_content,
        print_base=DEV_BASE,
    )
    # One object per generation: no upload can replace a delivered PDF.
    s3_key = consumer_delivery.pdf_object_key(account_id, report_id, generation_id)
    try:
        pdf_url = upload_to_r2(pdf_path, s3_key)
    finally:
        # The local file is this generation's alone and is done with once
        # uploaded (or not): remove it, so names do not pile up in PDF_DIR.
        try:
            os.remove(pdf_path)
        except OSError:
            pass
    logger.info("CMA PDF uploaded: %s", pdf_url[:100] if pdf_url else "None")
    return pdf_url, s3_key


@celery.task(name="generate_consumer_report_pdf")
def generate_consumer_report_pdf(report_id: str):
    """Render the PDF a delivered report is missing (LR-022).

    Queued by the API's download button when a sent report has no PDF (its
    render failed during delivery). It claims the job, renders from the
    report's STORED data with the account's current theme (Jerry,
    2026-11-11: render a missing PDF only, into a new object, never replace
    one), and records ready or failed. It never touches the delivery, the
    report's data or any send.
    """
    from .consumer_report_data import build_consumer_report_data  # noqa: F401  (import check)
    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        cur = conn.cursor()
        claimed = consumer_delivery.claim_pdf_generation(cur, report_id)
        if claimed is None:
            return {"ok": False, "report_id": str(report_id), "note": "not claimed: a PDF exists, "
                    "another run is generating it, or the report is not delivered"}
        (rid, account_id, agent_id, property_data, comparables, addr, city, state, zip_code,
         agent_first, agent_last, agent_phone, claim_id) = claimed
        try:
            brand = _consumer_branding(cur, account_id, agent_id)
            pdf_url, pdf_key = _render_consumer_pdf(
                report_id=rid, account_id=account_id, generation_id=claim_id,
                property_data=property_data or {}, comparables=comparables or [],
                prop_address=addr, prop_city=city, prop_state=state, prop_zip=zip_code,
                agent_name=f"{agent_first or ''} {agent_last or ''}".strip(),
                agent_phone=agent_phone, brand=brand,
            )
            if not pdf_url:
                raise RuntimeError("the upload returned no URL")
        except Exception as exc:
            text = consumer_failure_text(f"the PDF could not be generated ({type(exc).__name__}): {exc}")
            consumer_delivery.fail_pdf_generation(cur, rid, claim_id, text)
            logger.error("CONSUMER PDF %s: generation failed: %s", rid, text)
            return {"ok": False, "report_id": str(rid), "error": text}
        recorded = consumer_delivery.finish_pdf_generation(cur, rid, claim_id, pdf_url=pdf_url, pdf_key=pdf_key)
        return {"ok": recorded, "report_id": str(rid), "pdf_key": pdf_key}


def _notify_agent(report_id) -> dict:
    """Tell the agent about a delivered lead, once (LR-021, design §3.6).

    By text while the account has SMS credits (the text itself is free), and by
    email when it has none (Jerry, 2026-12-11; `_notify_agent_by_email`).

    Its own claim, journal row and outcome, on its own connection: it runs
    inline after the consumer's `sent` write, on any later run of a delivered
    report (a redelivery after the worker died between the stages, or a
    re-enqueue), and from `notify_consumer_report_agent` for a retry. It never
    resends the homeowner's report, never changes the consumer's status and
    never spends a credit.

    Returns {"agent": <what happened>, "retryable": bool}.
    """
    from .sms import send as sms_send
    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        cur = conn.cursor()
        row = consumer_delivery.agent_stage(cur, report_id)
        if row is None:
            return {"agent": "no such report", "retryable": False}
        status, stale, eligible = row
        if status == consumer_delivery.SENDING:
            if not stale:
                return {"agent": "another run is notifying the agent", "retryable": False}
            consumer_delivery.hold_stale_agent_claim(
                cur, report_id,
                consumer_failure_text("a previous attempt started the agent text and stopped before "
                                      "its outcome was recorded; the text may have been delivered, so "
                                      "it was not sent again. Needs operator review."))
            return {"agent": "needs_review", "retryable": False}
        if not eligible:
            # sent, skipped, held, not yet delivered to the consumer, or a lead
            # too old for automatic recovery.
            return {"agent": status or "not eligible", "retryable": False}
        if not consumer_delivery.agent_account_has_sms_credit(cur, report_id):
            # Jerry, 2026-12-11: no SMS credits, so the notice goes by email.
            return _notify_agent_by_email(conn, cur, report_id)
        if sms_send.get_twilio_client() is None or not sms_send.TWILIO_PHONE_NUMBER:
            consumer_delivery.settle_agent_without_claim(
                cur, report_id, status="failed",
                text="Twilio not configured, so no agent text was attempted")
            return {"agent": "failed", "retryable": False}

        def build_body(claimed):
            _phone, _acct, property_data, addr, city, state, zip_code, lead_phone, lead_email = claimed
            # D-156: the requester's name or the generic text. Never the
            # assessor roll's owner name.
            return agent_notification_body(
                property_address=f"{addr}, {city}, {state} {zip_code}",
                lead_name=requester_name(property_data) or None,
                consumer_phone=lead_phone,
                consumer_email=lead_email,
            )

        claimed = consumer_delivery.claim_agent_notification(
            conn, report_id, from_phone=sms_send.TWILIO_PHONE_NUMBER, build_body=build_body)
        if claimed is None:
            if consumer_delivery.settle_agent_without_claim(
                    cur, report_id, status="skipped", require_no_phone=True,
                    text="the agent has no phone number on file, so no text was sent"):
                return {"agent": "skipped", "retryable": False}
            return {"agent": "not claimed", "retryable": False}
        attempt_id, to_phone, body, _account_id = claimed

        result = sms_send.send_sms(to_phone, body)
        state = sms_outcome(result)
        if state == SEND_SENT:
            consumer_delivery.record_agent_sent(conn, report_id, attempt_id, sid=result.get("message_sid"))
            logger.info("Agent notification sent for report %s", report_id)
            return {"agent": "sent", "retryable": False}
        if state == SEND_UNKNOWN:
            consumer_delivery.hold_agent_attempt(
                conn, report_id, attempt_id,
                text=consumer_failure_text(
                    f"no answer from the SMS provider ({result.get('error') or 'no reason given'}); "
                    "the agent text may have been delivered, so it was not sent again. "
                    "Needs operator review."))
            return {"agent": "needs_review", "retryable": False}
        consumer_delivery.release_agent_refused(
            conn, report_id, attempt_id,
            text=consumer_failure_text(
                f"the SMS provider did not accept the agent text: {result.get('error') or 'no reason given'}"))
        return {"agent": "failed", "retryable": state == SEND_RETRY}


AGENT_EMAIL_SUBJECT = "New lead from your Home Value Page"


def _notify_agent_by_email(conn, cur, report_id) -> dict:
    """The agent's lead notice by email, for an account with no SMS credits.

    The same rules as the text: its own claim and journal row before the call,
    evidence only on the provider's acceptance, an unknown outcome held and
    never resent, a refusal released for the notice's own retry.
    """
    resend_key = os.environ.get("RESEND_API_KEY", "")
    if not resend_key:
        consumer_delivery.settle_agent_without_claim(
            cur, report_id, status="failed",
            text="the account has no SMS credits, and RESEND_API_KEY is not configured, "
                 "so no agent email was attempted")
        return {"agent": "failed", "retryable": False}
    claimed = consumer_delivery.claim_agent_email(conn, report_id, subject=AGENT_EMAIL_SUBJECT)
    if claimed is None:
        return {"agent": "not claimed", "retryable": False}
    attempt_id, to_email, account_id, key, row = claimed
    _addr, _acct, property_data, addr, city, state, zip_code, lead_phone, lead_email = row
    body = agent_notification_body(
        property_address=f"{addr}, {city}, {state} {zip_code}",
        lead_name=requester_name(property_data) or None,
        consumer_phone=lead_phone,
        consumer_email=lead_email,
    )
    from .email.transactional import _email_base, _plain
    import html as _html_mod
    content = "<p>" + _html_mod.escape(body).replace("\n", "<br>") + "</p>"
    reason = "Sent by email because your account has no SMS credits for lead texts."
    request = {
        "url": vendor_endpoints.resend_emails_url(),
        "headers": {"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json",
                    "Idempotency-Key": key},
        "json": {
            "from": os.environ.get("EMAIL_FROM_ADDRESS", "TrendyReports <noreply@trendyreports.io>"),
            "to": [to_email],
            "subject": AGENT_EMAIL_SUBJECT,
            "html": _email_base(content, preheader="A new lead asked for a home value report.",
                                reason=reason),
            "text": _plain(content) + "\n" + reason + "\n",
        },
    }
    resp, error = _post_consumer_email(request)
    state_ = email_outcome(getattr(resp, "status_code", None), error)
    said = _resend_said(resp, error)
    if state_ == SEND_SENT:
        consumer_delivery.record_agent_email_sent(
            conn, report_id, attempt_id, account_id=account_id,
            response_code=getattr(resp, "status_code", None), provider_message_id=_resend_email_id(resp))
        logger.info("Agent notification emailed for report %s", report_id)
        return {"agent": "sent", "retryable": False}
    if state_ == SEND_UNKNOWN:
        consumer_delivery.hold_agent_attempt(
            conn, report_id, attempt_id, channel="email", account_id=account_id,
            text=consumer_failure_text(
                f"the email provider's answer about the agent email is unknown ({said}); it may "
                "have been delivered, so it was not sent again. Needs operator review."))
        return {"agent": "needs_review", "retryable": False}
    consumer_delivery.release_agent_refused(
        conn, report_id, attempt_id, channel="email", account_id=account_id,
        text=consumer_failure_text(f"the email provider did not accept the agent email ({said})"))
    return {"agent": "failed", "retryable": state_ == SEND_RETRY}


def _schedule_agent_retry(report_id, attempt: int = 0):
    """Queue the agent text's own retry; the consumer task is never re-run for it."""
    try:
        notify_consumer_report_agent.apply_async(args=[str(report_id)], countdown=60 * (attempt + 1))
    except Exception:
        logger.exception("could not queue the agent notification retry for report %s", report_id)


@celery.task(name="notify_consumer_report_agent", bind=True, max_retries=3)
def notify_consumer_report_agent(self, report_id: str):
    """Retry the agent's new-lead text after a refusal that created nothing (LR-021).

    Its own retry budget, independent of the consumer task's.
    """
    result = _notify_agent(report_id)
    if result.get("retryable") and self.request.retries < self.max_retries:
        raise self.retry(countdown=60 * (self.request.retries + 1))
    return result


@celery.task(name="process_consumer_report", bind=True, max_retries=3)
def process_consumer_report(self, report_id: str):
    """
    Process a consumer report request from the lead pages feature.
    
    This task:
    1. Looks up the consumer_report record (with existing property_data)
    2. Fetches comparable sales from SimplyRETS
    3. Calculates value estimate based on comparables
    4. Calculates market statistics
    5. Sends SMS to the consumer with report link
    6. Optionally notifies the agent
    7. Updates the record with all data
    """
    from .vendors.simplyrets import fetch_properties
    from datetime import datetime, timedelta
    
    logger.info(f"Processing consumer report: {report_id}")

    # LR-020: what this run owns, for the outer handler. A run that claimed a
    # delivery may only hold its own attempt; a run that claimed nothing may
    # only fail a report nobody else has claimed or published over.
    my_attempt = None
    generation_id = None

    try:
        with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                # Get report details INCLUDING property_data JSON
                cur.execute("""
                    SELECT 
                        cr.id, cr.agent_id, cr.consumer_phone, 
                        cr.property_address, cr.property_city, cr.property_state, cr.property_zip,
                        cr.property_data,
                        u.first_name, u.last_name, u.phone as agent_phone,
                        a.id as account_id,
                        cr.consumer_email,
                        COALESCE(cr.delivery_method, 'sms') as delivery_method,
                        cr.status,
                        cr.consumer_sms_sent_at, cr.consumer_email_sent_at
                    FROM consumer_reports cr
                    JOIN users u ON u.id = cr.agent_id
                    JOIN accounts a ON a.id = u.account_id
                    WHERE cr.id = %s::uuid
                """, (report_id,))
                
                row = cur.fetchone()
                if not row:
                    logger.error(f"Consumer report not found: {report_id}")
                    return {"ok": False, "error": "Report not found"}
                
                (
                    report_id, agent_id, consumer_phone,
                    prop_address, prop_city, prop_state, prop_zip,
                    existing_property_data,
                    agent_first, agent_last, agent_phone,
                    account_id,
                    consumer_email, delivery_method,
                    current_status,
                    sms_sent_at, email_sent_at,
                ) = row

                # LR-020 §3.1 (R1): a delivered report is finished. No status
                # write, no new comps or PDF behind a link the person already
                # holds, no send to the homeowner. LR-021: the agent text is
                # its own stage and resumes here if it never went out (the
                # worker died between the stages, or it was refused).
                if sms_sent_at or email_sent_at or current_status == "sent":
                    logger.info("CONSUMER REPORT %s: already delivered; nothing regenerated or sent",
                                report_id)
                    agent = _notify_agent(report_id)
                    if agent.get("retryable"):
                        _schedule_agent_retry(report_id)
                    return {"ok": True, "report_id": report_id,
                            "note": "already delivered; nothing regenerated or sent",
                            "agent": agent["agent"]}

                # LR-019: a report whose last send has an unknown outcome is held
                # for an operator. A redelivery (`acks_late`) or a re-enqueue
                # must stop here: the status line below would erase the hold,
                # and the send below could text the person a second time.
                if current_status == CONSUMER_SENDING:
                    channel = "text" if delivery_method == "sms" else "email"
                    # LR-020 (R2): a claim inside the window belongs to a run
                    # that is still sending. Holding it raised a false alert,
                    # and that run's outcome then overwrote the hold.
                    if not consumer_delivery.claim_is_stale(cur, report_id):
                        return {"ok": False, "report_id": report_id,
                                "note": "another run is sending this report; nothing done"}
                    # A stale claim: a run started the send and nobody recorded
                    # its outcome (the worker died, or a write after the call
                    # failed and so did the handler's). Held, never resent: a
                    # later run has no copy of an email to replay, and a text
                    # is never sent twice.
                    consumer_delivery.hold_stale_claim(
                        cur, report_id,
                        _held_text(channel, "a previous attempt started the send and stopped "
                                            "before its outcome was recorded"),
                    )
                    return {"ok": False, "report_id": report_id,
                            "needs_review": True,
                            "note": "interrupted send held for review; not sent again"}
                if current_status == CONSUMER_NEEDS_REVIEW:
                    logger.critical(
                        "CONSUMER_DELIVERY_NEEDS_REVIEW report=%s: task ran again "
                        "on a held report; nothing was sent", report_id,
                    )
                    return {"ok": False, "report_id": report_id,
                            "note": "held for operator review; not sent again"}
                
                agent_name = f"{agent_first} {agent_last}".strip()
                full_address = f"{prop_address}, {prop_city}, {prop_state} {prop_zip}"
                
                # Build report URL
                base_url = os.environ.get("FRONTEND_URL", "https://www.trendyreports.io")
                report_url = f"{base_url}/r/{report_id}"
                
                # LR-020: `processing` only from pending, processing or failed,
                # with nothing claimed or delivered. It used to be written over
                # `sent` too (R1).
                if not consumer_delivery.start_processing(cur, report_id):
                    return {"ok": False, "report_id": report_id,
                            "note": f"status {current_status!r}: not processed"}
                # email_log has row-level security on the account.
                cur.execute("SELECT set_config('app.current_account_id', %s, false)",
                            (str(account_id),))
                # §3.2: this run's comps, values and PDF are one generation.
                # Only the run that publishes the current generation can claim
                # its delivery.
                generation_id = uuid.uuid4()
                
                # Use existing property_data or build basic one
                if existing_property_data and isinstance(existing_property_data, dict):
                    property_data = existing_property_data
                else:
                    property_data = {
                        "address": prop_address,
                        "city": prop_city,
                        "state": prop_state,
                        "zip": prop_zip,
                    }
                
                # Ensure basic fields are set
                property_data.setdefault("address", prop_address)
                property_data.setdefault("city", prop_city)
                property_data.setdefault("state", prop_state)
                property_data.setdefault("zip", prop_zip)
                
                # =============================================
                # FETCH COMPARABLES FROM SIMPLYRETS
                # Uses the SAME approach as the working
                # POST /v1/property/comparables endpoint
                # =============================================
                comparables = []
                market_stats = {}

                try:
                    from math import radians, cos, sin, asin, sqrt as math_sqrt

                    subject_beds = property_data.get("bedrooms")
                    subject_sqft = property_data.get("sqft")
                    subject_lat = property_data.get("latitude")
                    subject_lng = property_data.get("longitude")
                    subject_prop_type = property_data.get("property_type")

                    sr_type, sr_subtype = _resolve_simplyrets_type(subject_prop_type)

                    logger.warning(
                        "[CMA] Subject: city=%s zip=%s type=%s→sr(%s,%s) lat=%s lng=%s beds=%s sqft=%s",
                        prop_city, prop_zip, subject_prop_type,
                        sr_type, sr_subtype,
                        subject_lat, subject_lng, subject_beds, subject_sqft,
                    )

                    def _cma_params(include_beds=True, include_sqft=True, include_subtype=True):
                        """Mirror the API endpoint's _build_params exactly."""
                        p = {
                            "type": sr_type,
                            "status": "Closed",
                            "limit": 50,
                        }
                        if prop_zip:
                            p["postalCodes"] = prop_zip
                        if prop_city:
                            p["cities"] = prop_city
                        if include_subtype and sr_subtype:
                            p["subtype"] = sr_subtype
                        if include_beds and subject_beds:
                            p["minbeds"] = max(1, subject_beds - 1)
                            p["maxbeds"] = subject_beds + 1
                        if include_sqft and subject_sqft:
                            p["minarea"] = int(subject_sqft * 0.75)
                            p["maxarea"] = int(subject_sqft * 1.25)
                        return p

                    def _haversine(lat1, lon1, lat2, lon2):
                        lat1, lon1, lat2, lon2 = map(radians, [lat1, lon1, lat2, lon2])
                        dlat, dlon = lat2 - lat1, lon2 - lon1
                        a = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlon / 2) ** 2
                        return round(3956 * 2 * asin(math_sqrt(a)), 2)

                    # Fallback ladder (same concept as property wizard)
                    # L0: strict (type + subtype + beds + sqft)
                    # L1: drop subtype (type + beds + sqft)
                    # L2: drop sqft (type + beds only)
                    # L3: drop all filters (type only)
                    ladder = [
                        ("L0:strict",     _cma_params(True, True, True)),
                        ("L1:no-subtype", _cma_params(True, True, False)),
                        ("L2:no-sqft",    _cma_params(True, False, False)),
                        ("L3:no-filters", _cma_params(False, False, False)),
                    ]

                    raw_comps = []
                    for label, sr_params in ladder:
                        logger.warning("[CMA] %s: params=%s", label, sr_params)
                        raw_comps = fetch_properties(sr_params, limit=25)
                        raw_comps = _post_filter_by_property_type(raw_comps, sr_subtype)
                        # LR-018: counted only once unusable comps are gone, so
                        # a level short of real sales widens the search.
                        raw_comps = [l for l in raw_comps if _is_usable_comp(l)]
                        logger.warning("[CMA] %s: %d results after type and sale-price filter", label, len(raw_comps))
                        if len(raw_comps) >= 3:
                            break

                    # Normalize into EXACT same dict format as the
                    # working API endpoint (property.py lines 725-749)
                    # D-159: was a hand-written `[:15]`, the same number as
                    # the API's `limit` default and the same number as nothing
                    # else in the pipeline. Imported at the point of use
                    # because this module imports the builder lazily
                    # throughout — the constant travels with the thing it
                    # sizes.
                    from .property_builder import COMP_SET_MAX
                    for listing in raw_comps[:COMP_SET_MAX]:
                        prop_info = listing.get("property") or {}
                        addr_obj = listing.get("address") or {}
                        geo = listing.get("geo") or {}
                        mls_obj = listing.get("mls") or {}
                        sales = listing.get("sales") or {}
                        photos = listing.get("photos") or []

                        sale = _comp_sale_fields(listing)
                        dist = None
                        if subject_lat and subject_lng and geo.get("lat") and geo.get("lng"):
                            dist = _haversine(subject_lat, subject_lng, geo["lat"], geo["lng"])

                        comparables.append({
                            "mls_id": str(listing.get("mlsId") or ""),
                            "address": addr_obj.get("full") or "",
                            "city": addr_obj.get("city") or "",
                            "state": addr_obj.get("state") or "",
                            "zip_code": addr_obj.get("postalCode") or "",
                            # `sales.closePrice`, not the top level (D-145),
                            # and nothing in its place (LR-018): the old
                            # `or listPrice` put an asking price in the range
                            # whenever the close price was missing.
                            "price": sale["price"] or 0,
                            "list_price": sale["list_price"],
                            "close_price": sale["close_price"],
                            # D-168: a missing count is stored missing, not 0
                            # (a missing bedroom count is not a studio).
                            # D-106: full + half/2, Jerry's convention.
                            "bedrooms": prop_info.get("bedrooms"),
                            "bathrooms": baths_total(prop_info),
                            "sqft": prop_info.get("area"),
                            "year_built": prop_info.get("yearBuilt"),
                            "lot_size": prop_info.get("lotSize"),
                            "photo_url": photos[0] if photos else None,
                            "photos": photos,
                            # LR-018: never assumed; "Closed" only with a price.
                            "status": sale["status"],
                            "dom": mls_obj.get("daysOnMarket"),
                            "days_on_market": mls_obj.get("daysOnMarket"),
                            "list_date": listing.get("listDate"),
                            "close_date": sales.get("closeDate"),
                            "lat": geo.get("lat"),
                            "lng": geo.get("lng"),
                            "distance_miles": dist,
                        })

                    logger.warning("[CMA] Parsed %d comparables", len(comparables))
                    if comparables:
                        c0 = comparables[0]
                        logger.warning(
                            "[CMA] First comp: addr=%s price=%s close_date=%s dist=%s status=%s",
                            c0.get("address", "?")[:40], c0.get("price"),
                            c0.get("close_date"), c0.get("distance_miles"),
                            c0.get("status"),
                        )

                    # Market stats from normalized comps
                    # LR-018: sale figures from recorded sales only. An active
                    # or pending comp's price is an asking price.
                    sold = [c for c in comparables
                            if str(c.get("status") or "").lower() in _SALE_STATUSES and c.get("close_price")]
                    comp_prices = [c["close_price"] for c in sold]
                    comp_ppsf = [c["close_price"] / c["sqft"] for c in sold if c.get("sqft")]
                    comp_dom = [c["days_on_market"] for c in comparables if c.get("days_on_market") is not None]

                    if comp_prices:
                        sorted_prices = sorted(comp_prices)
                        market_stats = {
                            "median_price": sorted_prices[len(sorted_prices) // 2],
                            "avg_price_per_sqft": int(sum(comp_ppsf) / len(comp_ppsf)) if comp_ppsf else None,
                            "avg_days_on_market": int(sum(comp_dom) / len(comp_dom)) if comp_dom else None,
                            "total_sold_last_6mo": len(sold),
                        }
                        logger.info("Market stats: %s", market_stats)

                except Exception as e:
                    logger.warning("Failed to fetch comparables: %s", e, exc_info=True)
                    market_stats = {}
                
                # =============================================
                # THE COMPS' RANGE, NOT AN ESTIMATE
                # =============================================
                # This used to store sqft x the comps' AVERAGE $/sqft, +/-8%,
                # with a "most likely" price — a figure the PDF never prints and
                # the owner decided against (2026-11-04). The /r page now reads
                # the range from the comps itself; this stores the same thing so
                # the row does not hold a number nobody should show.
                value_estimate = consumer_comps_range(comparables)
                
                # =============================================
                # GENERATE BRANDED PDF REPORT
                # =============================================
                pdf_url = None
                pdf_key = None
                # Defaults for the email, which is built after this block and
                # whether or not it succeeds.
                brand = _consumer_branding_defaults()
                try:
                    brand = _consumer_branding(cur, account_id, agent_id)
                    # LR-022: the same render the recovery task uses
                    # (`generate_consumer_report_pdf`), one object per
                    # generation (LR-020 §3.2).
                    pdf_url, pdf_key = _render_consumer_pdf(
                        report_id=report_id, account_id=account_id, generation_id=generation_id,
                        property_data=property_data, comparables=comparables,
                        prop_address=prop_address, prop_city=prop_city, prop_state=prop_state,
                        prop_zip=prop_zip, agent_name=agent_name, agent_phone=agent_phone, brand=brand,
                    )
                except Exception as pdf_exc:
                    logger.warning("CMA PDF generation failed (non-fatal): %s", pdf_exc)
                    pdf_url = pdf_key = None
                primary_color = brand["primary_color"]
                brand_logo, email_logo = brand["brand_logo"], brand["email_logo"]
                job_title, agent_photo = brand["job_title"], brand["agent_photo"]
                company_name, account_name = brand["company_name"], brand["account_name"]
                agent_email_addr = brand["agent_email"]

                # =============================================
                # UPDATE DATABASE WITH ALL DATA
                # =============================================
                # LR-020 §3.2: publish this generation only while nothing is
                # claimed or delivered. A run that loses here stops: another
                # run's generation is current or already on its way.
                published = consumer_delivery.publish_generation(
                    cur, report_id, generation_id,
                    property_data_json=json.dumps(property_data),
                    comparables_json=json.dumps(comparables),
                    value_estimate_json=json.dumps(value_estimate),
                    market_stats_json=json.dumps(market_stats),
                    pdf_url=pdf_url,
                    pdf_key=pdf_key,
                )
                if not published:
                    logger.warning("CONSUMER REPORT %s: generation %s not published; "
                                   "another run's is current or claimed", report_id, generation_id)
                    return {"ok": False, "report_id": report_id,
                            "note": "another run's generation is current or claimed; nothing sent"}

                # =============================================
                # DELIVER REPORT (SMS or Email)
                # =============================================
                #
                # D-069: refuse a redelivery before any provider is called.
                # Everything below this line is irreversible — a text to a
                # member of the public, a credit spent, an agent told they have
                # a lead. `acks_late` means a worker that dies mid-task hands
                # this one back, and the task sets `status='processing'` at the
                # top with nothing to stop it running the whole thing again.
                #
                # Returns ok=True. From the caller's point of view the report
                # HAS been delivered, and reporting failure for something
                # sitting in someone's inbox is the false negative the rest of
                # this branch exists to remove.
                already = _consumer_already_delivered(cur, report_id)
                if already:
                    logger.error(
                        "CONSUMER REPORT %s: refusing redelivery — %s",
                        report_id, already,
                    )
                    return {"ok": True, "report_id": report_id,
                            "note": f"redelivery refused: {already}"}

                delivered = False
                # LR-019: whether the failure recorded below is worth another
                # attempt. Only a refusal that created nothing and can pass
                # (429, a connection that never opened) is retried.
                failure_retryable = False
                # LR-019: the send may have gone out; held, never resent.
                held_for_review = False

                # Which channel this run uses. A text that cannot be paid for
                # becomes an email below (Jerry, 2026-12-11: never a free text).
                if delivery_method == "sms" and consumer_phone:
                    channel = "sms"
                elif delivery_method == "email" and consumer_email:
                    channel = "email"
                else:
                    channel = None

                if channel == "sms":
                    from .sms import send as sms_send
                    attempt_id = None
                    if sms_send.get_twilio_client() is None or not sms_send.TWILIO_PHONE_NUMBER:
                        # Nothing can be sent, so nothing is claimed or journalled.
                        _record_consumer_delivery_failure(
                            cur, report_id,
                            "the SMS provider did not accept the message: Twilio not configured",
                        )
                    else:
                        # LR-020 §3.5: the claim journals the exact body before
                        # the call; send_report_sms sends the same string.
                        attempt_id = consumer_delivery.claim_sms(
                            conn, report_id, generation_id,
                            account_id=account_id, to_phone=consumer_phone,
                            from_phone=sms_send.TWILIO_PHONE_NUMBER,
                            body=report_sms_body(report_url=report_url, agent_name=agent_name,
                                                 property_address=full_address),
                        )
                        if attempt_id is None:
                            return {"ok": False, "report_id": report_id,
                                    "note": "another run holds this send, or its generation "
                                            "is current; not sent"}
                        if attempt_id is consumer_delivery.NO_SMS_CREDIT:
                            # The account's credits are spent (or all taken by
                            # texts still in flight). Nothing was claimed or sent.
                            if consumer_email:
                                logger.warning("CONSUMER REPORT %s: no SMS credit; sending by email "
                                               "instead", report_id)
                                cur.execute("UPDATE consumer_reports SET delivery_method = 'email' "
                                            "WHERE id = %s::uuid", (report_id,))
                                conn.commit()
                                channel = "email"
                            else:
                                _record_consumer_delivery_failure(
                                    cur, report_id,
                                    "not sent: the agent has no SMS credits for a text, and the "
                                    "request has no email address to send it to instead",
                                )
                            attempt_id = None
                    if attempt_id is not None:
                        my_attempt = attempt_id
                        sms_result = send_report_sms(
                            to_phone=consumer_phone,
                            report_url=report_url,
                            agent_name=agent_name,
                            property_address=full_address
                        )
                        sms_state = sms_outcome(sms_result)

                        if sms_state == SEND_SENT:
                            # §3.3: evidence, the one credit and the journal in
                            # one transaction; the debit only if the evidence
                            # went from NULL to set.
                            consumer_delivery.record_sms_sent(
                                conn, report_id, attempt_id,
                                account_id=account_id, sid=sms_result.get("message_sid"))
                            delivered = True
                        elif sms_state == SEND_UNKNOWN:
                            # Twilio may have accepted it. Held, alerted, never
                            # resent, no credit spent (owner decision).
                            held_for_review = True
                            consumer_delivery.hold_attempt(
                                conn, report_id, attempt_id, channel="sms",
                                text=_held_text("text", "no answer from the SMS provider "
                                                f"({sms_result.get('error') or 'no reason given'})"),
                            )
                        else:
                            # Refused, so nothing was sent: the claim is released
                            # and a retry is a new attempt.
                            failure_retryable = sms_state == SEND_RETRY
                            consumer_delivery.release_refused(
                                conn, report_id, attempt_id, channel="sms",
                                text=consumer_failure_text(
                                    "the SMS provider did not accept the message: "
                                    f"{sms_result.get('error') or 'no reason given'}"),
                            )

                # Its own `if`, not an `elif`: a text with no credit left falls
                # through to here as an email.
                if channel == "email":
                    logger.info(f"Email delivery via Resend (report URL: {report_url})")
                    resend_key = os.environ.get("RESEND_API_KEY", "")
                    if not resend_key:
                        # D-031. This wrote status='sent' AND a
                        # consumer_email_sent_at timestamp for an email it had
                        # just decided not to attempt — and then fell through
                        # to SMS the agent that they had a new lead. The agent
                        # chased someone who had received nothing, and no row
                        # anywhere contradicted the claim.
                        _record_consumer_delivery_failure(
                            cur, report_id,
                            "RESEND_API_KEY is not configured on the worker, so no "
                            "email was attempted",
                        )
                    else:
                        # D-155: `requester_name`, NOT `owner_name`. This
                        # greeted whoever asked for the report with the RECORD
                        # OWNER's first name — so a neighbour requesting a
                        # report on 123 Oak St received "Hi Gerardo,". That is
                        # D-116's defect in the envelope rather than the
                        # document: the owner block came off the report and
                        # the email kept carrying the name. No fallback.
                        # An unnamed requester gets "Your report is ready."
                        lead_name = requester_first_name(property_data)
                        # Design's 5th package; markup and every departure
                        # from it in templates/email/home_value.jinja2. No
                        # estimate in the email (owner decision 2026-10-28).
                        from .email.home_value import home_value_email_html
                        _branding = _fetch_affiliate_branding(cur, str(account_id)) or {}
                        email_html = home_value_email_html(
                            report_url=report_url,
                            address=prop_address,
                            city=prop_city,
                            requester_first_name=lead_name,
                            agent_name=agent_name,
                            agent_title=job_title,
                            company_name=company_name or account_name or None,
                            agent_phone=agent_phone,
                            agent_email=agent_email_addr or None,
                            agent_photo_url=agent_photo,
                            primary_color=primary_color,
                            logo_url=email_logo or brand_logo,
                            postal_address=_branding.get("postal_address"),
                        )
                        subject = "Your Home Value Report is Ready"

                        claimed = consumer_delivery.claim_email(
                            conn, report_id, generation_id,
                            account_id=account_id, to_email=consumer_email, subject=subject)
                        if claimed is None:
                            return {"ok": False, "report_id": report_id,
                                    "note": "another run holds this send, or its generation "
                                            "is current; not sent"}
                        attempt_id, idempotency_key = claimed
                        my_attempt = attempt_id

                        # LR-020 §3.4: ONE request object, built once. The one
                        # approved replay sends this same object, so the key and
                        # the payload cannot differ; nothing is re-rendered and
                        # nothing is stored.
                        email_request = {
                            "url": vendor_endpoints.resend_emails_url(),
                            "headers": {
                                "Authorization": f"Bearer {resend_key}",
                                "Content-Type": "application/json",
                                "Idempotency-Key": idempotency_key,
                            },
                            "json": {
                                "from": os.environ.get("EMAIL_FROM_ADDRESS",
                                                       "TrendyReports <noreply@trendyreports.io>"),
                                "to": [consumer_email],
                                "subject": subject,
                                "html": email_html,
                            },
                        }
                        first_call_started = time.monotonic()
                        resp, email_error = _post_consumer_email(email_request)
                        email_state = email_outcome(getattr(resp, "status_code", None), email_error)
                        said = _resend_said(resp, email_error)

                        if email_state == SEND_UNKNOWN:
                            # Jerry, 2026-11-10: one replay of the same attempt,
                            # same key, inside the key's 24 hours. Only this run,
                            # only while it still owns the attempt (the re-check
                            # also refreshes the claim), at most two calls.
                            elapsed = timedelta(seconds=time.monotonic() - first_call_started)
                            if (consumer_delivery.replay_deadline_ok(elapsed)
                                    and consumer_delivery.refresh_ownership(cur, report_id, attempt_id)):
                                resp, email_error = _post_consumer_email(email_request)
                                replay_state = email_outcome(
                                    getattr(resp, "status_code", None), email_error)
                                said = f"{said}; one replay with the same key: {_resend_said(resp, email_error)}"
                                # Only a 200 settles the first call. Anything
                                # else, a 409 or a 429 included, leaves it unknown.
                                email_state = SEND_SENT if replay_state == SEND_SENT else SEND_UNKNOWN

                        status_code = getattr(resp, "status_code", None)
                        if email_state == SEND_SENT:
                            consumer_delivery.record_email_sent(
                                conn, report_id, attempt_id, account_id=account_id,
                                response_code=status_code,
                                provider_message_id=_resend_email_id(resp))
                            delivered = True
                            logger.info("CMA report email sent (report %s)", report_id)
                        elif email_state == SEND_UNKNOWN:
                            # Codex review of #274: a read timeout or a 5xx can
                            # follow Resend accepting the email.
                            held_for_review = True
                            consumer_delivery.hold_attempt(
                                conn, report_id, attempt_id, channel="email",
                                account_id=account_id,
                                text=_held_text("email", f"the email provider's answer is unknown ({said})"),
                            )
                        else:
                            failure_retryable = email_state == SEND_RETRY
                            consumer_delivery.release_refused(
                                conn, report_id, attempt_id, channel="email",
                                account_id=account_id, response_code=status_code,
                                text=consumer_failure_text(
                                    f"the email provider did not accept the message ({said})"),
                            )

                elif channel is None:
                    # D-032. Same claim, third trigger: no phone for SMS, no
                    # address for email, or a delivery_method this dispatch
                    # does not recognise. Nothing was sent and nothing could
                    # have been. The reason names the method, because "failed"
                    # without it sends whoever investigates back to the logs.
                    _record_consumer_delivery_failure(
                        cur, report_id,
                        f"no usable delivery method: delivery_method={delivery_method!r}, "
                        f"phone={'present' if consumer_phone else 'missing'}, "
                        f"email={'present' if consumer_email else 'missing'}",
                    )

                if delivered:
                    # LR-021: the agent's new-lead text is its own stage, with
                    # its own claim, outcome and retry (free; no credit).
                    agent = _notify_agent(report_id)
                    if agent.get("retryable"):
                        _schedule_agent_retry(report_id)
                    logger.info(f"Consumer report processed successfully: {report_id}")
                    return {"ok": True, "report_id": report_id, "agent": agent["agent"]}
                elif held_for_review:
                    # Not retried, and the agent is not told a lead was
                    # delivered: whether it was is the open question. An
                    # operator's `resolve --sent` records the delivery; the
                    # agent text follows on the next run of the report.
                    return {"ok": False, "report_id": report_id,
                            "needs_review": True}
                else:
                    # The branches above have already written status='failed'
                    # with the SPECIFIC reason. This used to overwrite all of
                    # them with the string 'Delivery failed', which is the one
                    # fact everybody already had — so the reason survives now
                    # and only a branch that somehow reached here without
                    # recording anything gets the generic text.
                    cur.execute(
                        "SELECT error_message FROM consumer_reports WHERE id = %s::uuid",
                        (report_id,),
                    )
                    row = cur.fetchone()
                    reason = (row[0] if row else None) or "Delivery failed"
                    # A retry re-records its own reason, so strip the previous
                    # attempt's note rather than stacking them.
                    reason = re.sub(r" \((attempt \d+ of \d+; retrying|gave up after \d+ attempts)\)$", "", reason)
                    attempt = self.request.retries + 1
                    attempts = self.max_retries + 1
                    logger.error(f"Failed to deliver report {report_id} (attempt {attempt} of {attempts})")

                    # LR-019: only a failure another attempt could fix is retried,
                    # and the row says which attempt failed and whether we are
                    # still trying. A missing key or address used to be retried
                    # three times and then left looking like any other failure.
                    if failure_retryable and self.request.retries < self.max_retries:
                        note = consumer_failure_text(f"{reason} (attempt {attempt} of {attempts}; retrying)")
                        cur.execute("""
                            UPDATE consumer_reports
                            SET status = 'failed', error_message = %s
                            WHERE id = %s::uuid
                              AND status = 'failed' AND delivery_attempt_id IS NULL
                              AND consumer_sms_sent_at IS NULL AND consumer_email_sent_at IS NULL
                        """, (note, report_id))
                        raise self.retry(countdown=60 * (self.request.retries + 1))

                    final = reason if not failure_retryable else f"{reason} (gave up after {attempt} attempts)"
                    final = consumer_failure_text(final)
                    cur.execute("""
                        UPDATE consumer_reports
                        SET status = 'failed', error_message = %s
                        WHERE id = %s::uuid
                          AND status = 'failed' AND delivery_attempt_id IS NULL
                          AND consumer_sms_sent_at IS NULL AND consumer_email_sent_at IS NULL
                    """, (final, report_id))

                    # `sms_result` is bound only inside the SMS branch. On the
                    # email and no-method paths this raised NameError, which
                    # the outer handler caught and rewrote as a generic failure
                    # — hiding the real reason behind a second, unrelated bug.
                    # Read the reason back from the row instead, which is now
                    # where it lives.
                    return {"ok": False, "error": final}
                    
    except Retry:
        # LR-019: a scheduled retry is not a failure. `self.retry()` raises
        # Celery's Retry, which the handler below used to catch and record as
        # the error, replacing the real reason with "Retry in 60s".
        raise
    except Exception as e:
        logger.exception(f"Error processing consumer report {report_id}: {e}")

        # LR-019: the real column, and a reason with no contact details. This
        # wrote `error`, raised, and the bare `except` hid it, so an
        # unexpected exception left the row at `processing` for good.
        try:
            with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
                with conn.cursor() as cur:
                    # Not over a report already sent or held for review: an
                    # exception after the send (the agent text, a later write)
                    # does not undo the send, and `failed` would invite one.
                    # A report still `sending` had a send started and no
                    # outcome recorded (Codex re-review of #274: the SMS log
                    # or the hold write failed after the call), so it is held,
                    # not failed.
                    what = f"unexpected error while processing the report ({type(e).__name__}): {e}"
                    held_text = consumer_failure_text(
                        f"{what}; it happened after the send started, so the report "
                        "may have been delivered and was not sent again. Needs operator review."
                    )
                    # LR-020: a run that claimed a delivery holds its OWN
                    # attempt and nothing else; a run that claimed nothing
                    # fails the report only if nobody else has claimed it or
                    # published over it.
                    if my_attempt is not None:
                        if consumer_delivery.hold_on_exception(cur, report_id, my_attempt, held_text):
                            logger.critical(
                                "CONSUMER_DELIVERY_NEEDS_REVIEW report=%s attempt=%s: %s",
                                report_id, my_attempt, held_text,
                            )
                    else:
                        consumer_delivery.fail_on_exception(
                            cur, report_id, generation_id, consumer_failure_text(what))
        except Exception:
            logger.exception("CONSUMER REPORT %s: could not record the failure", report_id)

        raise


def _mark_run_failed(run_id: str, reason: str) -> bool:
    """
    Write the loss to `report_generations` so it stops being invisible.

    THE ROW IS THE ONLY PLACE ANYONE LOOKS. A destroyed job left its row at
    `pending` forever, and `/admin/health` counts that as `idle_with_pending`
    (admin.py:2984) — a number that goes up and never comes down, indicating
    nothing in particular. Nothing sweeps `report_generations`: the stale sweep
    in `schedules_tick.py` covers `schedule_runs`, which a manual report does
    not have. So if this function does not write it, nothing does.

    Returns whether the write landed. Never raises: this is called on the path
    where something has already gone wrong, and a bookkeeping failure must not
    become the reason the loop dies.
    """
    try:
        with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE report_generations
                    SET status = 'failed', error = %s
                    WHERE id = %s::uuid
                      AND status IN ('pending', 'queued')
                    """,
                    (reason[:500], run_id),
                )
                return cur.rowcount > 0
    except Exception as e:
        print(f"❌ Could not record the bridge failure for run {run_id}: {e}")
        return False


def _dead_letter(r, payload, reason: str, run_id=None) -> None:
    """
    Move an item out of PROCESSING and into DEAD, and say why.

    `LREM ... 1` removes one occurrence, which is correct even if two identical
    payloads are in flight: each pass removes the one it put there.

    Order matters. The push happens BEFORE the removal, so a crash between them
    duplicates the item rather than losing it. Duplicating into a list nobody
    drains automatically is harmless; losing it is the defect being fixed.
    """
    try:
        r.rpush(DEAD_LETTER_KEY, payload)
        r.lrem(PROCESSING_KEY, 1, payload)
    except Exception as e:
        print(f"❌ Could not dead-letter a job: {e} — it stays in {PROCESSING_KEY}")
        return
    print(
        f"☠️  Dead-lettered a job ({reason}). run_id={run_id or 'unknown'}. "
        f"It is in {DEAD_LETTER_KEY}, not lost."
    )


def _recover_processing(r) -> int:
    """
    Return anything stranded in PROCESSING to the head of the queue.

    Called at startup and after every reconnect, because those are exactly the
    moments something might have been stranded: a SIGKILL, an OOM, a deploy, or
    a connection that dropped mid-window. Without this the reliable-queue
    pattern moves the leak rather than closing it — items would accumulate in
    PROCESSING and never be seen again.

    `LMOVE src dst RIGHT LEFT` takes from the END of PROCESSING and puts it at
    the HEAD of the queue, which restores the original order for a batch of
    stranded items rather than reversing it.

    Bounded by what is in the list when it starts, so it cannot spin if
    something is re-adding concurrently.
    """
    recovered = 0
    try:
        stranded = r.llen(PROCESSING_KEY)
        if not stranded:
            return 0
        print(f"♻️  {stranded} job(s) stranded in {PROCESSING_KEY} — returning them to the queue")
        for _ in range(stranded):
            if r.lmove(PROCESSING_KEY, QUEUE_KEY, "RIGHT", "LEFT") is None:
                break
            recovered += 1
        print(f"♻️  Recovered {recovered} job(s)")
    except Exception as e:
        print(f"⚠️  Could not recover stranded jobs: {e}")
    return recovered


def _log_broker_identity(r) -> None:
    """
    Say once, at startup, WHICH broker this is and WHAT version it runs.

    `BLMOVE` needs Redis 6.2. Everything here is built on it, and a server that
    does not have it would fail on the first poll with an unhelpful
    `ResponseError`. Printing the version means the deployment log answers
    "does the fix apply here" without anyone reproducing it — the same reason
    the SQL diagnostics print `version()` rather than asserting one in a
    comment.

    THE HOST IS PRINTED FOR A SPECIFIC REASON. `BLMOVE` was confirmed against
    production Upstash by running it from a laptop, against whichever
    `REDIS_URL` a local `.env` happened to yield — and that file turned out to
    contain more than one, so which value won depended on the dotenv parser.
    The bridge in production reads Render's environment, not that file, so the
    confirmation was only ever as good as the match between the two. A host
    printed by the bridge itself, in Render's own log, removes the question:
    whatever it says IS the broker the bridge uses.

    Credentials are stripped by splitting on `@` and keeping the tail, which is
    the idiom already used for `DATABASE_URL` at schedules_tick.py:774.
    """
    try:
        print(f"🔎 Broker host: {REDIS_URL.split('@')[-1]}")
    except Exception:
        pass
    try:
        info = r.info("server")
        version = info.get("redis_version", "unknown")
        print(f"🔎 Redis server {version} (BLMOVE needs 6.2+; the bridge is built on it)")
    except Exception as e:
        print(f"⚠️  Could not read the Redis server version: {e}")


def _handle_payload(r, payload) -> str:
    """
    Everything that happens to one item between coming off the queue and being
    safe to forget. Returns what became of it: "dispatched", "unreadable",
    "requeued" or "given_up".

    EXTRACTED SO IT CAN BE RUN ONCE. The behaviour this function implements is
    the whole of D-037, and inside a `while True:` the only ways to test it are
    to assert on its source — which this suite has been caught doing wrong four
    times — or to race a thread. A function that takes a connection and a
    payload can simply be called, against a real Redis, and the lists inspected
    afterwards.

    ON ENTRY the item is already in PROCESSING, put there atomically by
    `blmove`. Every path out of here either removes it (handled, or
    dead-lettered) or leaves it there deliberately for `_recover_processing`.
    Leaving it is safe; that is the point of the list.
    """
    run_id = None
    try:
        data = json.loads(payload)
        run_id = data["run_id"]
        account_id = data["account_id"]
        report_type = data["report_type"]
    except (ValueError, TypeError, KeyError) as e:
        # Not retryable. Re-queueing this would be a poison-message loop: the
        # payload will fail to parse just as reliably next time. If it named a
        # run we can reach, the row is marked so the failure is visible
        # somewhere other than this log line.
        if run_id:
            _mark_run_failed(run_id, f"bridge could not read the job: {e}")
        _dead_letter(r, payload, f"unreadable payload: {e}", run_id)
        return "unreadable"

    attempts = int(data.get(ATTEMPTS_FIELD) or 0)

    try:
        print(f"📥 Received job: run_id={run_id}, type={report_type}")
        generate_report.delay(run_id, account_id, report_type, data.get("params") or {})
    except Exception as e:
        # Retryable, up to a point. A broker publish failure is usually a blip,
        # and a blip is exactly what a retry is for — but it is not always, and
        # an unbounded retry is the same hot loop in slower motion.
        attempts += 1
        if attempts < MAX_DISPATCH_ATTEMPTS:
            data[ATTEMPTS_FIELD] = attempts
            requeued = json.dumps(data)
            # Push the new payload BEFORE removing the old one, so a crash
            # between them duplicates rather than loses. To the TAIL, so a job
            # that keeps failing does not monopolise the head of the queue ahead
            # of jobs that would succeed.
            r.rpush(QUEUE_KEY, requeued)
            r.lrem(PROCESSING_KEY, 1, payload)
            print(
                f"🔁 Dispatch failed for run {run_id} ({e}); re-queued, "
                f"attempt {attempts}/{MAX_DISPATCH_ATTEMPTS}"
            )
            return "requeued"

        recorded = _mark_run_failed(
            run_id,
            f"the bridge could not hand this job to the worker after "
            f"{attempts} attempts: {e}",
        )
        _dead_letter(
            r, payload,
            f"dispatch failed {attempts}x, row marked failed={recorded}",
            run_id,
        )
        return "given_up"

    # Dispatched. Only now is it safe to forget.
    r.lrem(PROCESSING_KEY, 1, payload)
    return "dispatched"


def run_redis_consumer_forever():
    """
    Redis consumer bridge - polls Redis queue and dispatches to Celery worker.
    Uses proper SSL configuration for secure Redis connections (Upstash).
    
    Includes retry logic with exponential backoff for:
    - Rate limiting (Upstash free tier: 10k commands/day)
    - Connection errors
    - Temporary failures
    """
    import time
    from redis.exceptions import ConnectionError, ResponseError
    
    r = None
    backoff = 1  # Initial backoff in seconds
    max_backoff = 60  # Maximum backoff
    consecutive_errors = 0
    
    # Refuse to start when the database is behind the code (board D-310).
    from .schema_guard import enforce
    enforce(DATABASE_URL, "bridge")

    print(f"🔄 Redis consumer started, polling queue: {QUEUE_KEY}")
    
    while True:
        try:
            # Create/reconnect if needed
            if r is None:
                r = create_redis_connection(REDIS_URL)
                print(f"✅ Redis connected")
                _log_broker_identity(r)
                # Anything left in PROCESSING belongs to a previous life of this
                # loop — a crash, a deploy, a dropped connection. Put it back
                # before polling for new work.
                _recover_processing(r)
                backoff = 1  # Reset backoff on successful connection
                consecutive_errors = 0

            # D-037. THIS LINE IS THE FIX.
            #
            # It was `r.blpop(QUEUE_KEY, timeout=5)`, which REMOVES the item.
            # Everything after it — the `json.loads`, the three subscripts, the
            # `.delay()` — ran with the job existing nowhere but in a local
            # variable, and the catch-all at the bottom of this loop logged one
            # line and continued. A malformed payload, a missing key, a broker
            # publish failure: the job was destroyed, the `report_generations`
            # row stayed `pending` forever, and the only trace was stdout.
            #
            # `blmove` does the same wait atomically INTO another list, so the
            # item survives anything that happens next, including SIGKILL.
            # LEFT/RIGHT preserves FIFO against the producer's `rpush`
            # (api/worker_client.py:15).
            payload = r.blmove(QUEUE_KEY, PROCESSING_KEY, 5, "LEFT", "RIGHT")

            if not payload:
                continue

            outcome = _handle_payload(r, payload)
            if outcome != "dispatched":
                # Parsed-and-failed paths have already recorded themselves.
                consecutive_errors += 1
                time.sleep(min(5, backoff))
                continue

            # Reset backoff on successful operation
            backoff = 1
            consecutive_errors = 0
            
        except ResponseError as e:
            error_msg = str(e).lower()
            consecutive_errors += 1
            
            if "rate-limited" in error_msg or "rate limit" in error_msg:
                print(f"⚠️  Redis rate-limited! Backing off for {backoff}s (error #{consecutive_errors})")
                print(f"   Consider upgrading your Upstash plan or contact support@upstash.com")
                time.sleep(backoff)
                backoff = min(backoff * 2, max_backoff)
                r = None  # Force reconnection
            else:
                print(f"❌ Redis response error: {e}")
                time.sleep(backoff)
                backoff = min(backoff * 2, max_backoff)
                r = None
                
        except ConnectionError as e:
            consecutive_errors += 1
            print(f"❌ Redis connection error (#{consecutive_errors}): {e}")
            print(f"   Reconnecting in {backoff}s...")
            time.sleep(backoff)
            backoff = min(backoff * 2, max_backoff)
            r = None  # Force reconnection
            
        except Exception as e:
            # STILL A CATCH-ALL, AND NO LONGER A SHREDDER. Before D-037 this
            # was the line that lost the job: whatever went wrong, the item had
            # already been removed by `blpop` and nothing put it back. Now
            # anything reaching here either never left the queue or is sitting
            # in PROCESSING, and `_recover_processing` returns it on the next
            # reconnect. The loop keeps its "log and carry on" behaviour without
            # that behaviour costing anybody a report.
            consecutive_errors += 1
            print(f"❌ Unexpected error in consumer (#{consecutive_errors}): {e}")
            time.sleep(min(5, backoff))
            # Don't reset connection for non-Redis errors

# NOTE: To start the consumer alongside the worker, we will run a second process
# in dev (e.g., `poetry run python -c "from worker.tasks import run_redis_consumer_forever as c;c()"`)
# In Render, we can use a process manager or a small separate service to run the consumer.

