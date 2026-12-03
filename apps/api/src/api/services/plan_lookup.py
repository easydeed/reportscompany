"""
Plan Lookup Service - PASS 1

Database-backed plan lookups to replace env-based price maps.
Single source of truth: plans table with stripe_price_id.
"""

from typing import Optional
from ..db import fetchone_dict


def get_plan_by_slug(cur, plan_slug: str) -> Optional[dict]:
    """
    Get plan details from database by plan_slug.
    
    Args:
        cur: Database cursor
        plan_slug: Plan identifier (e.g., 'solo', 'affiliate', 'free')
    
    Returns:
        Plan dict with keys: plan_slug, plan_name, stripe_price_id, etc.
        None if not found or inactive.
    """
    cur.execute("""
        SELECT 
            plan_slug,
            plan_name,
            monthly_report_limit,
            allow_overage,
            overage_price_cents,
            stripe_price_id,
            description,
            is_active
        FROM plans
        WHERE plan_slug = %s AND is_active = true
    """, (plan_slug,))
    
    return fetchone_dict(cur)


def get_plan_slug_for_stripe_price(cur, price_id: str, *, live=None) -> Optional[str]:
    """
    Map Stripe Price ID back to plan_slug.
    
    Used by webhooks to determine which plan a subscription corresponds to.
    
    Args:
        cur: Database cursor
        price_id: Stripe Price ID (e.g., 'price_...')
    
    Returns:
        plan_slug or None if price_id not found in any active plan
    """
    cur.execute("""
        SELECT DISTINCT plan_slug FROM (
          SELECT plan_slug FROM plans WHERE stripe_price_id = %s AND is_active = true
          UNION ALL
          SELECT p.plan_slug FROM billing_price_aliases a JOIN plans p USING (plan_slug)
          WHERE a.price_id=%s AND a.livemode=%s AND p.is_active=true
        ) matches
    """, (price_id, price_id, live))
    
    rows = cur.fetchall()
    return rows[0][0] if len(rows) == 1 else None

