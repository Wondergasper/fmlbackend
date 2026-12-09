"""Frontend destinations for the platform's database roles."""

from urllib.parse import urlencode

from config import settings
from schemas.auth import canonicalize_role


ROLE_PORTALS = {
    "customer": ("/login", "/dashboard/customer"),
    "vendor": ("/farmer/login", "/farmer/dashboard"),
    "admin": ("/admin-login", "/dashboard/admin"),
    "logist": ("/logist-login", "/dashboard/logist"),
    "rider": ("/rider-login", "/dashboard/rider"),
}


def frontend_url(path: str = "") -> str:
    return settings.frontend_url.rstrip("/") + path


def role_navigation(role: str | None) -> dict:
    role = canonicalize_role(role)
    login_path, dashboard_path = ROLE_PORTALS.get(role, ("/login", None))
    return {
        "role": role,
        "login_url": frontend_url(login_path),
        "dashboard_url": frontend_url(dashboard_path) if dashboard_path else None,
    }


def verification_url(email: str, role: str | None) -> str:
    # The code is entered separately and is never included in a URL.
    query = urlencode({"email": email, "role": canonicalize_role(role) or "customer"})
    return frontend_url("/otp-verification?") + query
