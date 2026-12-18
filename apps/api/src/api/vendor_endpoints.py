"""LR-026: vendor base-URL overrides, for the isolated e2e stack only.

An override points one vendor (SendGrid, Twilio, Stripe, Resend) at a local double. It
is honoured only when ENVIRONMENT is exactly "e2e" (an allowlist, not "not
production") and only for a loopback origin, http://127.0.0.1:<port> or
http://localhost:<port>. Anything else stops the process at startup with a
message that names the variable. An unset or empty variable is not an override:
the vendor's real origin is used, exactly as before.

This file is kept byte-identical in apps/api and apps/worker; a test holds them
together.
"""
import os
from urllib.parse import urlsplit

E2E = "e2e"
DEFAULTS = {
    "SENDGRID_API_URL": "https://api.sendgrid.com",
    "TWILIO_API_BASE": "https://api.twilio.com",
    "STRIPE_API_BASE": "https://api.stripe.com",
    # The worker's Resend sends: the homeowner's CMA report email, the agent's
    # empty-report and failure notices (LR-026 J5).
    "RESEND_API_URL": "https://api.resend.com",
}
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")


class VendorOverrideRefused(RuntimeError):
    """A vendor override was set where it must not be honoured."""


def _loopback_origin(name, value):
    def refuse(why):
        # The value is never echoed: it is operator input and could carry anything.
        return VendorOverrideRefused(f"{name} refused: {why}")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise refuse("not a valid URL") from None
    if parts.scheme != "http":
        raise refuse("must be http://127.0.0.1:<port> or http://localhost:<port>")
    if parts.username is not None or parts.password is not None:
        raise refuse("must not carry credentials")
    if parts.hostname not in LOOPBACK_HOSTS:
        raise refuse("host must be 127.0.0.1 or localhost")
    if port is None or not 0 < port < 65536:
        raise refuse("needs an explicit port")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise refuse("must be an origin only, with no path, query or fragment")
    # Exactly the canonical spelling: no case games, padding or stray characters.
    if value not in (f"http://{parts.hostname}:{port}", f"http://{parts.hostname}:{port}/"):
        raise refuse("must be written exactly as http://127.0.0.1:<port> or http://localhost:<port>")
    # localhost is pinned to the literal so no client needs a DNS answer for it.
    return f"http://127.0.0.1:{port}"


def resolve(env=None):
    """{name: loopback origin or None}. Raises VendorOverrideRefused, naming the variable."""
    env = os.environ if env is None else env
    environment = env.get("ENVIRONMENT")
    out = {}
    for name in DEFAULTS:
        value = env.get(name)
        if value is None or value == "":
            out[name] = None
            continue
        if environment != E2E:
            raise VendorOverrideRefused(
                f"{name} refused: vendor overrides are honoured only when ENVIRONMENT is exactly "
                f"'{E2E}' (it is {environment!r})")
        out[name] = _loopback_origin(name, value)
    return out


_resolved = None


def validate_at_startup(env=None):
    """Call once at process start, before any service runs. Raises on any refused override."""
    global _resolved
    _resolved = resolve(env)
    return dict(_resolved)


def override(name):
    """The validated loopback origin for `name`, or None. Validates lazily if startup did not."""
    if name not in DEFAULTS:
        raise KeyError(name)
    if _resolved is None:
        validate_at_startup()
    return _resolved[name]


def origin(name):
    """The origin to call: the validated override, else the vendor's real origin."""
    return override(name) or DEFAULTS[name]


def sendgrid_send_url():
    return origin("SENDGRID_API_URL") + "/v3/mail/send"


def resend_emails_url():
    return origin("RESEND_API_URL") + "/emails"


def twilio_http_client_class():
    """Twilio's own HTTP client, or under an override one that sends every request to it."""
    from twilio.http.http_client import TwilioHttpClient
    base = override("TWILIO_API_BASE")
    if base is None:
        return TwilioHttpClient

    class LoopbackTwilioHttpClient(TwilioHttpClient):
        def request(self, method, url, *args, **kwargs):
            parts = urlsplit(url)
            url = base + parts.path + (f"?{parts.query}" if parts.query else "")
            return super().request(method, url, *args, **kwargs)

    return LoopbackTwilioHttpClient
