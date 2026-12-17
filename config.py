"""Centralized configuration via pydantic-settings (env vars / .env).

All variables can be set with or without the `FM_` prefix.
Existing unprefixed names (SUPABASE_URL, etc.) work for backward compatibility.
"""

from typing import Literal
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Supabase
    supabase_url: str = ""
    supabase_key: str = ""
    supabase_service_role_key: str = ""

    # Redis
    redis_url: str = "redis://red-d52sksogjchc738njoug:6379"
    rate_limit_window_seconds: int = 60
    rate_limit_max_requests: int = 100

    # Celery
    celery_broker_url: str = "redis://localhost:6379/0"
    celery_result_backend: str = "redis://localhost:6379/0"

    # Paystack
    paystack_secret_key: str = ""
    paystack_public_key: str = ""

    # Email (Resend primary, SendGrid + SMTP fallback)
    resend_api_key: str = ""
    sendgrid_api_key: str = ""
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""

    # Google
    google_maps_api_key: str = ""
    google_client_id: str = ""

    # Geolocation & Open-Source Routing
    osrm_url: str = "https://router.project-osrm.org"
    nominatim_url: str = "https://nominatim.openstreetmap.org"
    geo_provider: str = "osrm"  # "osrm" | "google" | "haversine"
    geo_min_distance_update_meters: float = 100.0
    geo_min_time_update_seconds: int = 30

    # Cowrywise: server-only credentials; disabled until configured.
    cowrywise_client_id: str = ""
    cowrywise_client_secret: str = ""
    cowrywise_mode: Literal["sandbox", "production"] = "sandbox"

    # App
    environment: str = "development"
    app_name: str = "Farmers Market API"
    frontend_url: str = "https://farmersmarketltd.com"
    cors_origins: str = "https://farmermarket-brown.vercel.app,https://farmermarket-git-cold-gasper-wonders-projects.vercel.app,http://localhost:5173"

    @property
    def allowed_cors_origins(self) -> list[str]:
        # The production storefront remains allowed when a deployment still has
        # an older CORS_ORIGINS value. Environment entries add other clients.
        storefront = ("https://farmersmarketltd.com", "https://www.farmersmarketltd.com", "https://farmermarket-navy.vercel.app")
        configured = (origin.strip().rstrip("/") for origin in self.cors_origins.split(","))
        return list(dict.fromkeys([*storefront, *(origin for origin in configured if origin)]))

    model_config = {"env_file": ".env", "extra": "ignore"}


settings = Settings()
