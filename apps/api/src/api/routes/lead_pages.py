"""
Lead Pages Public API

Consumer-facing endpoints for the lead capture flow.
NO AUTHENTICATION REQUIRED for these endpoints.
"""

from fastapi import APIRouter, HTTPException, Request, Response, BackgroundTasks
from pydantic import BaseModel, Field, field_validator
from typing import Optional, List
import json
import re
import logging

from ..db import db_conn, set_rls
from .leads import CONSENT_REQUIRED, CONSENT_TEXT_MAX
from ..services.agent_code import get_agent_by_code, increment_landing_page_visits
from ..services.public_lookup_budget import LookupRefusal, check_request, public_search
from ..services.sitex import lookup_property

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/cma", tags=["lead-pages"])


# =============================================
# SCHEMAS
# =============================================

class AgentLandingPageInfo(BaseModel):
    """Agent info displayed on landing page."""
    name: str
    job_title: Optional[str] = None
    photo_url: Optional[str] = None
    company_name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    license_number: Optional[str] = None
    headline: str
    subheadline: str
    theme_color: str
    accent_color: str
    logo_url: Optional[str] = None
    website_url: Optional[str] = None
    # When true the page is rendered for sales/training; the consumer
    # form must short-circuit instead of creating a real lead. Set only
    # by the special agent_code "demo".
    is_demo: bool = False
    # Jerry, 2026-12-11: the page offers a text only while the agent's account
    # has SMS credits; otherwise the visitor is offered email only.
    sms_available: bool = False


class PropertySearchRequest(BaseModel):
    """Consumer searching for their property."""
    address: str
    city: Optional[str] = None
    state: Optional[str] = None


#: Fields the PUBLIC search never returns (D-309, owner decision 2026-10-29).
#: `/v1/cma/{code}/search` needs no login: anyone can type any address into an
#: agent's lead page. Returning the assessor's owner name, the assessed value,
#: the tax bill and the last sale for it made the page a free public-records
#: lookup, and put the owner's name in every visitor's browser even though the
#: page never shows it — D-116's data, leaving through the lookup instead of
#: the report. The agent's signed-in search (`/v1/property/search`) keeps them.
#: Listed so the exclusion is a decision a test can hold, not an absence.
PUBLIC_SEARCH_EXCLUDED = (
    "owner_name",
    "assessed_value", "land_value", "improvement_value", "tax_amount", "tax_year",
    "last_sale_price", "last_sale_date", "last_sale_price_per_sqft",
)


class PropertySearchResult(BaseModel):
    """What the public lead-page search returns: enough to recognise the
    house and pre-fill its facts, nothing about who owns it or what it cost.
    See PUBLIC_SEARCH_EXCLUDED."""
    apn: str
    fips: str
    address: str
    city: str
    state: str
    zip: str
    bedrooms: Optional[int] = None
    bathrooms: Optional[float] = None
    sqft: Optional[int] = None
    year_built: Optional[int] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    property_type: Optional[str] = None
    lot_size: Optional[int] = None
    county: Optional[str] = None
    legal_description: Optional[str] = None


class ReportRequestPayload(BaseModel):
    """Consumer requesting their report. Accepts phone OR email."""
    phone: Optional[str] = None
    email: Optional[str] = None
    delivery_method: str = "sms"  # "sms" or "email"
    property_apn: str
    property_fips: str
    property_address: str
    property_city: str
    property_state: str
    property_zip: str
    consent_given: bool = False
    # The wording beside the checkbox, as shown (cma-funnel `consentText`).
    # Stored on the lead so the record says what was agreed to (D-342).
    consent_text: Optional[str] = Field(None, max_length=CONSENT_TEXT_MAX)
    name: Optional[str] = None
    owner_name: Optional[str] = None
    bedrooms: Optional[int] = None
    bathrooms: Optional[float] = None
    sqft: Optional[int] = None
    year_built: Optional[int] = None
    lot_size: Optional[int] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    property_type: Optional[str] = None
    # D-118. Carried from the SiteX lookup the lead page already performed, so
    # the consumer report shows the same last-sale figure the agent's does.
    # Without these three the consumer path reads keys nobody writes — which
    # is the defect being fixed, recreated one hop along.
    last_sale_price: Optional[int] = None
    last_sale_date: Optional[str] = None
    last_sale_price_per_sqft: Optional[float] = None
    # D-139, the same set the projection now returns. A field the search
    # returns and this rejects is dropped one hop later and looks identical
    # from the report.
    county: Optional[str] = None
    legal_description: Optional[str] = None
    assessed_value: Optional[int] = None
    land_value: Optional[int] = None
    improvement_value: Optional[int] = None
    tax_amount: Optional[float] = None
    tax_year: Optional[int] = None

    @field_validator('phone')
    @classmethod
    def validate_phone(cls, v):
        if v is None:
            return v
        digits = re.sub(r'\D', '', v)
        if len(digits) != 10:
            raise ValueError('Phone must be 10 digits')
        return digits


# =============================================
# HELPER FUNCTIONS
# =============================================

def detect_device_type(user_agent: str) -> str:
    """Simple device detection."""
    ua = user_agent.lower()
    if 'mobile' in ua or 'android' in ua or 'iphone' in ua:
        return 'mobile'
    elif 'tablet' in ua or 'ipad' in ua:
        return 'tablet'
    return 'desktop'


# =============================================
# ENDPOINTS
# =============================================

@router.get("/{agent_code}", response_model=AgentLandingPageInfo)
async def get_landing_page_info(
    agent_code: str,
    request: Request,
):
    """
    Get agent info for rendering the landing page.
    Called when consumer visits: /cma/{agent_code}

    Special case: agent_code == "demo" returns a synthetic record so
    title reps can preview the homeowner experience while pitching the
    feature. The page renders with is_demo=True and the consumer form
    skips real submission.
    """
    if agent_code == "demo":
        return AgentLandingPageInfo(
            name="Sample Agent",
            job_title="Real Estate Professional",
            photo_url=None,
            company_name="Demo Real Estate",
            phone="(555) 123-4567",
            email="demo@trendyreports.io",
            license_number=None,
            headline="Get Your Home's Value in 60 Seconds",
            subheadline="Free, no obligation home value report",
            theme_color="#4F46E5",
            accent_color="#1a1a1a",
            logo_url=None,
            website_url=None,
            is_demo=True,
            sms_available=True,
        )

    with db_conn() as (conn, cur):
        agent = get_agent_by_code(cur, agent_code)
        
        if not agent:
            raise HTTPException(status_code=404, detail="Agent not found")
        
        if not agent.get("landing_page_enabled", True):
            raise HTTPException(status_code=410, detail="This page is currently unavailable")
        
        # Track visit
        increment_landing_page_visits(conn, cur, agent_code)
        
        primary = agent.get("primary_color") or agent.get("landing_page_theme_color") or "#8B5CF6"
        accent = agent.get("accent_color") or primary
        cur.execute("SELECT COALESCE(sms_credits, 0) FROM accounts WHERE id = %s", (agent.get("account_id"),))
        credit_row = cur.fetchone()

        return AgentLandingPageInfo(
            name=agent.get("full_name", ""),
            job_title=agent.get("job_title"),
            photo_url=agent.get("photo_url"),
            company_name=agent.get("company_name"),
            phone=agent.get("phone"),
            email=agent.get("email"),
            license_number=agent.get("license_number"),
            headline=agent.get("landing_page_headline", "See what homes like yours sold for"),
            subheadline=agent.get("landing_page_subheadline", "Get a free, professional property report in seconds."),
            theme_color=primary,
            accent_color=accent,
            logo_url=agent.get("logo_url"),
            website_url=agent.get("website_url"),
            sms_available=bool(credit_row and credit_row[0] > 0),
        )


@router.post("/{agent_code}/search", response_model=List[PropertySearchResult])
async def search_property(
    agent_code: str,
    payload: PropertySearchRequest,
    request: Request,
    response: Response,
):
    """
    Search for properties by address.
    Consumer enters their address, we find matching properties.
    """
    try:
        response.headers.update(await check_request(request))
    except LookupRefusal as refusal:
        return refusal.response()

    with db_conn() as (conn, cur):
        # Validate agent exists
        agent = get_agent_by_code(cur, agent_code)
        if not agent:
            raise HTTPException(status_code=404, detail="Invalid agent code")
        
        if not agent.get("landing_page_enabled", True):
            raise HTTPException(status_code=410, detail="This page is currently unavailable")
    
    # Build city_state_zip for SiteX
    city_state_zip = ""
    if payload.city or payload.state:
        city_state_zip = f"{payload.city or ''}, {payload.state or 'CA'}"
    
    # Search via SiteX
    try:
        with public_search(agent["id"]):
            property_data = await lookup_property(
                address=payload.address,
                city_state_zip=city_state_zip
            )
        
        if not property_data:
            return []
        
        # Return single result wrapped in list
        return [PropertySearchResult(
            apn=property_data.apn or "",
            fips=property_data.fips or "",
            address=property_data.street or property_data.full_address,
            city=property_data.city or "",
            state=property_data.state or "CA",
            zip=property_data.zip_code or "",
            bedrooms=property_data.bedrooms,
            bathrooms=property_data.bathrooms,
            sqft=property_data.sqft,
            year_built=property_data.year_built,
            latitude=property_data.latitude,
            longitude=property_data.longitude,
            property_type=property_data.property_type or None,
            lot_size=property_data.lot_size,
            county=property_data.county or None,
            legal_description=property_data.legal_description or None,
        )]
        
    except LookupRefusal as refusal:
        return refusal.response()
    except Exception as e:
        logger.error(f"Property search error: {e}")
        raise HTTPException(status_code=500, detail="Property search failed")


@router.post("/{agent_code}/request")
async def request_report(
    agent_code: str,
    payload: ReportRequestPayload,
    request: Request,
    background_tasks: BackgroundTasks,
):
    """
    Consumer requests their home value report.
    Accepts phone (SMS) or email delivery. Also writes to unified leads table.
    """
    # No consent, no lead: the page requires the box, and so does this.
    if not payload.consent_given:
        raise HTTPException(status_code=422, detail=CONSENT_REQUIRED)
    if payload.delivery_method == "sms" and not payload.phone:
        raise HTTPException(status_code=422, detail="Phone number required for SMS delivery")
    if payload.delivery_method == "email" and not payload.email:
        raise HTTPException(status_code=422, detail="Email required for email delivery")

    with db_conn() as (conn, cur):
        agent = get_agent_by_code(cur, agent_code)
        
        if not agent:
            raise HTTPException(status_code=404, detail="Invalid agent code")
        
        if not agent.get("landing_page_enabled", True):
            raise HTTPException(status_code=410, detail="This page is currently unavailable")
        
        agent_id = agent.get("id")
        account_id = agent.get("account_id")
        
        cur.execute(
            "SELECT sms_credits FROM accounts WHERE id = %s",
            (account_id,)
        )
        result = cur.fetchone()
        sms_credits = (result[0] if result else 0) or 0

        # Jerry, 2026-12-11: never a free text. The page hides the text option
        # at 0 credits; a request that arrives as a text anyway (an old page,
        # or credits spent since it loaded) goes by email when it carries an
        # address, and is otherwise refused so the page can ask for one. The
        # worker checks again, under a lock, before it sends (consumer_delivery).
        if payload.delivery_method == "sms" and sms_credits <= 0:
            if payload.email:
                payload.delivery_method = "email"
            else:
                raise HTTPException(status_code=409, detail={
                    "code": "sms_unavailable",
                    "message": "Texting isn't available right now. Enter your email and we'll send your report there.",
                })
        
        ip = request.client.host if request.client else None
        if ip:
            cur.execute(
                """
                SELECT COUNT(*) FROM consumer_reports 
                WHERE ip_address = %s AND created_at > NOW() - INTERVAL '1 hour'
                """,
                (ip,)
            )
            recent_count = cur.fetchone()[0]
            if recent_count >= 5:
                raise HTTPException(status_code=429, detail="Too many requests. Please try again later.")
        
        user_agent = request.headers.get("user-agent", "")
        device_type = detect_device_type(user_agent)
        
        property_data = {
            "address": payload.property_address,
            "city": payload.property_city,
            "state": payload.property_state,
            "zip": payload.property_zip,
            "apn": payload.property_apn,
            "fips": payload.property_fips,
            "owner_name": payload.owner_name,
            "bedrooms": payload.bedrooms,
            "bathrooms": payload.bathrooms,
            "sqft": payload.sqft,
            "year_built": payload.year_built,
            "lot_size": payload.lot_size,
            "latitude": payload.latitude,
            "longitude": payload.longitude,
            "property_type": payload.property_type,
            "last_sale_price": payload.last_sale_price,
            "last_sale_date": payload.last_sale_date,
            "last_sale_price_per_sqft": payload.last_sale_price_per_sqft,
            "county": payload.county,
            "legal_description": payload.legal_description,
            "assessed_value": payload.assessed_value,
            "land_value": payload.land_value,
            "improvement_value": payload.improvement_value,
            "tax_amount": payload.tax_amount,
            "tax_year": payload.tax_year,
            # WHO ASKED, as distinct from who owns it. The worker greets the
            # requester with this; before it existed the greeting used
            # `owner_name`, so a neighbour requesting a report was addressed by
            # the record owner's first name (D-155). Dropped by the filter
            # below when the form did not supply one, which is the intended
            # behaviour: no name, no greeting, and never a substitute.
            "requester_name": payload.name,
        }
        property_data = {k: v for k, v in property_data.items() if v is not None}
        
        # Create consumer_report record (tracks the generated PDF/data)
        cur.execute(
            """
            INSERT INTO consumer_reports (
                agent_id, agent_code, consumer_phone, consumer_email,
                delivery_method,
                property_address, property_city, property_state, property_zip,
                property_data,
                consent_given, consent_timestamp,
                ip_address, user_agent, device_type, status
            ) VALUES (
                %s, %s, %s, %s,
                %s,
                %s, %s, %s, %s,
                %s::jsonb,
                %s, NOW(),
                %s, %s, %s, 'pending'
            )
            RETURNING id
            """,
            (
                agent_id,
                agent_code.upper(),
                payload.phone or "",
                payload.email,
                payload.delivery_method,
                payload.property_address,
                payload.property_city,
                payload.property_state,
                payload.property_zip,
                json.dumps(property_data),
                payload.consent_given,
                ip,
                user_agent[:500] if user_agent else None,
                device_type,
            )
        )
        report_id = cur.fetchone()[0]

        # Also write to unified leads table
        full_address = f"{payload.property_address}, {payload.property_city}, {payload.property_state} {payload.property_zip}"
        cur.execute(
            """
            INSERT INTO leads (
                account_id, name, email, phone, message,
                source, consent_given, consent_text, status,
                ip_address, user_agent, consumer_report_id
            ) VALUES (
                %s::uuid, %s, %s, %s, %s,
                'cma_page', %s, %s, 'new',
                %s, %s, %s
            )
            """,
            (
                account_id,
                # `payload.name`, with NO fallback to `payload.owner_name`.
                # A form that collects a name uses it or nothing: falling back
                # to the assessor roll records the person who OWNS the house as
                # the person who ASKED about it, which is a different human
                # whenever the requester is a neighbour, a buyer or an agent.
                # Same defect as the report's owner block (D-116), in the CRM.
                payload.name,
                payload.email,
                payload.phone,
                f"CMA report requested for {full_address}",
                payload.consent_given,
                (payload.consent_text or "").strip() or None,
                ip,
                user_agent[:500] if user_agent else None,
                str(report_id),
            )
        )

        conn.commit()
        
        try:
            from celery import current_app
            current_app.send_task(
                "process_consumer_report",
                args=[str(report_id)]
            )
            logger.info(f"Queued consumer report processing: {report_id}")
        except Exception as e:
            logger.warning(f"Failed to queue task, will process inline: {e}")
        
        delivery_msg = (
            "You'll receive a text in a few seconds."
            if payload.delivery_method == "sms"
            else "Check your email for your report."
        )
        return {
            "success": True,
            "message": f"Your report is being generated! {delivery_msg}",
            "report_id": str(report_id),
        }


@router.get("/{agent_code}/settings")
async def get_landing_page_settings(agent_code: str):
    """Get landing page settings for the agent."""
    with db_conn() as (conn, cur):
        agent = get_agent_by_code(cur, agent_code)
        
        if not agent:
            raise HTTPException(status_code=404, detail="Agent not found")
        
        return {
            "agent_code": agent.get("agent_code"),
            "headline": agent.get("landing_page_headline"),
            "subheadline": agent.get("landing_page_subheadline"),
            "theme_color": agent.get("landing_page_theme_color"),
            "enabled": agent.get("landing_page_enabled"),
            "visits": agent.get("landing_page_visits", 0),
        }

