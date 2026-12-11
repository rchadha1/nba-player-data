from pydantic_settings import BaseSettings
from typing import List


class Settings(BaseSettings):
    database_url: str = ""                 # Supabase postgres connection string (Transaction mode)
    direct_database_url: str = ""          # Supabase direct connection (port 5432) for keepalive pings
    supabase_url: str = ""                 # https://xxxx.supabase.co
    supabase_jwt_secret: str = ""          # legacy HS256 secret (unused if public key is set)
    supabase_jwt_public_key: str = ""      # ES256 public key as JSON string (Settings > API > JWT Settings)
    balldontlie_api_key: str = ""
    cors_origins: List[str] = ["http://localhost:5173", "http://localhost:8081", "https://nbapd.vercel.app", "https://nba-player-data.vercel.app"]
    anthropic_api_key: str = ""
    auto_settle_emails: str = ""           # accounts whose Kalshi bets settle automatically, comma-separated; * = everyone; empty = off
    polymarket_enabled: bool = False       # record Polymarket prices in the background (set in Railway only)

    class Config:
        env_file = ".env"


settings = Settings()
