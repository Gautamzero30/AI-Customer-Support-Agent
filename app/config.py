from dotenv import load_dotenv
from pydantic import SecretStr
from pydantic_settings import BaseSettings

# Load local settings before constructing provider clients.
load_dotenv()


class Settings(BaseSettings):
    google_client_id: str
    google_client_secret: str
    google_refresh_token: str
    database_url: str
    gemini_api_key: SecretStr
    gemini_classifier_model: str = "gemini-3.5-flash-lite"
    gemini_agent_model: str = "gemini-3.5-flash-lite"
    poll_interval_seconds: int = 60
    dashboard_username: str = "admin"
    dashboard_password: str = ""


settings = Settings()