from pydantic_settings import BaseSettings
from typing import Optional, List, Union
from pydantic import field_validator, model_validator


class Settings(BaseSettings):
    """Application settings"""
    
    # App
    APP_NAME: str = "BrokerPortal AI"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = True
    
    # Database
    DATABASE_URL: str = "sqlite:///./brokerportal.db"  # For app tables (cases, tobs, recommendations)
    
    # SQL Server Database (for product/plan data)
    # Allow full connection string (legacy/alternate config)
    MSSQL_CONNECTION_STRING: Optional[str] = None
    SQL_SERVER_HOST: Optional[str] = None
    SQL_SERVER_DATABASE: Optional[str] = None
    SQL_SERVER_USERNAME: Optional[str] = None
    SQL_SERVER_PASSWORD: Optional[str] = None
    SQL_SERVER_USE_WINDOWS_AUTH: bool = True
    SQL_SERVER_PORT: str = "1433"
    
    @model_validator(mode='after')
    def validate_sql_server_config(self):
        """Validate SQL Server configuration"""
        if self.MSSQL_CONNECTION_STRING:
            return self
        if not self.SQL_SERVER_HOST:
            raise ValueError("SQL_SERVER_HOST must be set in .env file")
        if not self.SQL_SERVER_DATABASE:
            raise ValueError("SQL_SERVER_DATABASE must be set in .env file")
        if not self.SQL_SERVER_USE_WINDOWS_AUTH:
            if not self.SQL_SERVER_USERNAME or not self.SQL_SERVER_PASSWORD:
                raise ValueError("SQL_SERVER_USERNAME and SQL_SERVER_PASSWORD must be set in .env file when SQL_SERVER_USE_WINDOWS_AUTH=False")
        return self
    
    # File Upload
    UPLOAD_DIR: str = "./uploads"
    MAX_UPLOAD_SIZE: int = 10485760  # 10MB
    ALLOWED_EXTENSIONS: Union[List[str], str] = ["pdf", "docx", "xlsx"]
    
    @field_validator('ALLOWED_EXTENSIONS', mode='before')
    @classmethod
    def parse_allowed_extensions(cls, v):
        """Parse ALLOWED_EXTENSIONS from string or list"""
        if isinstance(v, str):
            # Handle comma-separated string from .env
            return [ext.strip() for ext in v.split(',')]
        return v

    @field_validator(
        "BROKER_DEFAULT_PRODUCT_ID",
        "BROKER_DEFAULT_NETWORK_ID",
        "BROKER_DEFAULT_INSURER_ID",
        "BROKER_DEFAULT_TARGET_GROUP_ID",
        "BROKER_DEFAULT_CLIENT_STATE_ID",
        "BROKER_DEFAULT_PLAN_ID",
        mode="before",
    )
    @classmethod
    def empty_int_to_none(cls, v):
        if v is None or v == "":
            return None
        return v
    
    # AI Settings
    AI_MODEL_PATH: str = "./models"
    RECOMMENDATION_CONFIDENCE_THRESHOLD: float = 0.7
    BENEFIT_MATCHING_THRESHOLD: float = 0.1  # Threshold for LLM benefit matching (0-1 scale, default 10%)
    
    # LLM Settings for Intelligent Recommendations
    LLM_PROVIDER: str = "openai"  # Options: "openai", "anthropic", "gemini", "none"
    LLM_ENABLED: bool = True  # Enable/disable LLM enhancement
    LLM_MODE: str = "ai_only"  # Options: "ai_only" (pure LLM, no deterministic) or "hybrid" (deterministic + LLM)
    OPENAI_API_KEY: Optional[str] = None
    OPENAI_MODEL: str = "gpt-4o"  # gpt-4o (128k tokens), gpt-4-turbo (128k tokens), or gpt-3.5-turbo (16k tokens)
    ANTHROPIC_API_KEY: Optional[str] = None
    ANTHROPIC_MODEL: str = "claude-3-opus-20240229"  # claude-3-opus/sonnet/haiku (200k tokens)
    GEMINI_API_KEY: Optional[str] = None
    GEMINI_MODEL: str = "gemini-2.0-flash-exp"  # gemini-2.0-flash-exp (fast), gemini-1.5-pro (better quality)
    
    # AWS Textract Settings
    AWS_REGION: str = "ap-southeast-1"
    AWS_ACCESS_KEY_ID: Optional[str] = None
    AWS_SECRET_ACCESS_KEY: Optional[str] = None
    AWS_SECRETS_MANAGER_ARN: Optional[str] = None  # ARN for Secrets Manager (e.g., arn:aws:secretsmanager:ap-southeast-1:656008070236:secret:my/textract-creds-vrBweG)
    AWS_TEXTRACT_USE_QUERIES: bool = True  # Use Textract Queries feature for better extraction
    AWS_S3_BUCKET: Optional[str] = None  # Optional S3 bucket name for Textract async jobs
    
    # AWS S3 Settings (separate account for S3 async Textract jobs)
    S3_ACCESS_KEY_ID: Optional[str] = None  # S3 account access key
    S3_SECRET_ACCESS_KEY: Optional[str] = None  # S3 account secret key
    S3_REGION: str = "ap-southeast-1"  # S3 bucket region
    S3_BUCKET_NAME: Optional[str] = None  # S3 bucket name for Textract async jobs

    # Postgres (used by chatbot_test / utility scripts)
    PG_USER: Optional[str] = None
    PG_PASSWORD: Optional[str] = None
    PG_HOST: Optional[str] = None
    PG_PORT: Optional[str] = None
    PG_NAME: Optional[str] = None

    # External Plan API — must be set via env (e.g. UAT or prod get-for-recommendation URL)
    EXTERNAL_PLAN_API_URL: Optional[str] = None
    EXTERNAL_PLAN_API_TOKEN: Optional[str] = None

    # Individual underwriting intake agent (Phase 1)
    # Postgres for agent-owned tables. Falls back to PG_* when empty.
    AGENT_DB_URL: Optional[str] = None
    AGENT_DB_SCHEMA: str = "ai_agent"
    AGENT_STORAGE_DIR: str = "./uploads/intake"
    AGENT_WORKER_POLL_SECONDS: int = 5
    # Microsoft Graph (app-only, restricted to the agent mailbox via an application access policy)
    GRAPH_TENANT_ID: Optional[str] = None
    GRAPH_CLIENT_ID: Optional[str] = None
    GRAPH_CLIENT_SECRET: Optional[str] = None
    AGENT_MAILBOX: Optional[str] = None  # optional shared inbound: Graph reads here when used
    AGENT_OUTBOUND_MAILBOX: Optional[str] = None  # optional shared fallback send mailbox; prefer the broker's own Outlook
    # Per-user Outlook (delegated OAuth) served by this backend at /api/v1/outlook/*
    OUTLOOK_CLIENT_ID: Optional[str] = None
    OUTLOOK_CLIENT_SECRET: Optional[str] = None
    OUTLOOK_TENANT_ID: Optional[str] = None  # "common" when empty
    OUTLOOK_REDIRECT_URI: Optional[str] = None  # default portal callback, e.g. http://localhost:1214/auth/outlook/callback
    OUTLOOK_REDIRECT_URIS: Optional[str] = None  # comma-separated extra allowed callbacks
    OUTLOOK_TOKEN_KEY: Optional[str] = None  # encrypts stored tokens; falls back to the client secret
    OUTLOOK_GRAPH_WEBHOOK_URL: Optional[str] = None  # public HTTPS URL of /api/v1/outlook/graph/webhook
    OUTLOOK_GRAPH_CLIENT_STATE: Optional[str] = None
    GRAPH_WEBHOOK_URL: Optional[str] = None  # public HTTPS URL of /api/v1/intake/graph/webhook
    GRAPH_CLIENT_STATE: Optional[str] = None  # shared secret echoed back by Graph on every notification
    # Demo only: when Graph is not configured, mark approved emails as sent instead of failing. Never enable in production.
    DEMO_SIMULATE_EMAIL: bool = False
    # Broker Portal case API: "stub" keeps cases local; "live" runs wizard APIs → POST /api/case/add
    BROKER_PORTAL_MODE: str = "stub"
    BROKER_PORTAL_API_URL: Optional[str] = None  # e.g. https://broker-uat.maxhealth.ae
    BROKER_PORTAL_AI_URL: Optional[str] = None  # e.g. https://ai-uat.maxhealth.ae
    BROKER_PORTAL_API_TOKEN: Optional[str] = None  # optional static JWT
    BROKER_PORTAL_EMAIL: Optional[str] = None  # login when token empty
    BROKER_PORTAL_PASSWORD: Optional[str] = None
    BROKER_PORTAL_SYSTEM_TYPE: int = 1  # 1 = Sales Portal
    # Optional defaults when analyze-tob / lookups cannot resolve IDs
    BROKER_DEFAULT_PRODUCT_ID: Optional[int] = None
    BROKER_DEFAULT_NETWORK_ID: Optional[int] = None
    BROKER_DEFAULT_INSURER_ID: Optional[int] = None
    BROKER_DEFAULT_TARGET_GROUP_ID: Optional[int] = None
    BROKER_DEFAULT_CLIENT_STATE_ID: Optional[int] = None
    BROKER_DEFAULT_PLAN_ID: Optional[int] = None
    BROKER_DEFAULT_TARGET_PREMIUM: float = 1.0
    BROKER_DEFAULT_MOBILE: str = "0500000000"
    # Secure MAF link for clients
    MAF_LINK_SECRET: Optional[str] = None
    MAF_LINK_BASE_URL: str = "http://localhost:1214/maf"
    MAF_LINK_TTL_HOURS: int = 72
    # Shared key the Broker Portal sends in X-Intake-Key when calling the intake API
    INTAKE_API_KEY: Optional[str] = None

    # Shared Postgres aliases (Ops + AI use the same UAT/prod DB via DB_* in .env)
    DB_HOST: Optional[str] = None
    DB_PORT: Optional[str] = None
    DB_USER: Optional[str] = None
    DB_PASSWORD: Optional[str] = None
    DB_NAME: Optional[str] = None

    @property
    def agent_db_url(self) -> Optional[str]:
        if self.AGENT_DB_URL:
            return self.AGENT_DB_URL
        import urllib.parse as _up

        host = self.PG_HOST or self.DB_HOST
        name = self.PG_NAME or self.DB_NAME
        if not host or not name:
            return None
        user = _up.quote_plus(self.PG_USER or self.DB_USER or "")
        password = _up.quote_plus(self.PG_PASSWORD or self.DB_PASSWORD or "")
        port = self.PG_PORT or self.DB_PORT or "5432"
        auth = f"{user}:{password}@" if user else ""
        return f"postgresql+psycopg2://{auth}{host}:{port}/{name}"
    # Logging
    LOG_LEVEL: str = "INFO"
    
    class Config:
        env_file = ".env"
        case_sensitive = True


settings = Settings()

