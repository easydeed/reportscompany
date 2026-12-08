"""Billing configuration. Canonical env prices gate purchases, not entitlements."""
import os

STRIPE_SECRET_KEY = os.getenv('STRIPE_SECRET_KEY')
STRIPE_WEBHOOK_SECRET = os.getenv('STRIPE_WEBHOOK_SECRET')
PRICE_ENV = {'starter': 'STRIPE_PRICE_GROWTH_MONTH',
             'pro': 'STRIPE_PRICE_GROWTH_PLUS_MONTH'}
SPONSORED_SELF_CHECKOUT = False


def checkout_available(account_type, sponsor_account_id) -> bool:
    return account_type == 'REGULAR' and (not sponsor_account_id or SPONSORED_SELF_CHECKOUT)


def validate_stripe_config(*, purchase=True) -> tuple[bool, list[str]]:
    names = ['STRIPE_SECRET_KEY', 'STRIPE_WEBHOOK_SECRET', 'STRIPE_PORTAL_CONFIGURATION_ID']
    if purchase:
        names.extend(PRICE_ENV.values())
    missing = [name for name in names if not os.getenv(name)]
    for name in PRICE_ENV.values() if purchase else []:
        if os.getenv(name) and not os.environ[name].startswith('price_'):
            missing.append(name)
    ident = os.getenv('STRIPE_PORTAL_CONFIGURATION_ID', '')
    if ident and not ident.startswith('bpc_'):
        missing.append('STRIPE_PORTAL_CONFIGURATION_ID')
    return not missing, missing
