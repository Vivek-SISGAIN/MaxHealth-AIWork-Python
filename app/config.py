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

    # External Plan API (Target group service)
    # EXTERNAL_PLAN_API_URL: str = "https://broker-uat.maxhealth.ae/api/plan/get-for-recommendation"
    # EXTERNAL_PLAN_API_URL: str = "https://broker-uat.maxhealth.ae/api/plan/get-for-recommendation"
    EXTERNAL_PLAN_API_URL: str = "https://api.maxhealth.ae/api/plan/get-for-recommendation"
    EXTERNAL_PLAN_API_TOKEN: Optional[str] = None
    #lkm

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
    AGENT_MAILBOX: Optional[str] = None
    GRAPH_WEBHOOK_URL: Optional[str] = None  # public HTTPS URL of /api/v1/intake/graph/webhook
    GRAPH_CLIENT_STATE: Optional[str] = None  # shared secret echoed back by Graph on every notification
    # Demo only: when Graph is not configured, mark approved emails as sent instead of failing. Never enable in production.
    DEMO_SIMULATE_EMAIL: bool = False
    # Broker Portal case API: "stub" keeps cases local until the portal API exists, "live" calls it
    BROKER_PORTAL_MODE: str = "stub"
    BROKER_PORTAL_API_URL: Optional[str] = None
    BROKER_PORTAL_API_TOKEN: Optional[str] = None
    # Secure MAF link for clients
    MAF_LINK_SECRET: Optional[str] = None
    MAF_LINK_BASE_URL: str = "https://broker-uat.maxhealth.ae/maf"
    MAF_LINK_TTL_HOURS: int = 72
    # Shared key the Broker Portal sends in X-Intake-Key when calling the intake API
    INTAKE_API_KEY: Optional[str] = None

    @property
    def agent_db_url(self) -> Optional[str]:
        if self.AGENT_DB_URL:
            return self.AGENT_DB_URL
        if self.PG_HOST and self.PG_NAME:
            import urllib.parse as _up
            user = _up.quote_plus(self.PG_USER or "")
            password = _up.quote_plus(self.PG_PASSWORD or "")
            auth = f"{user}:{password}@" if user else ""
            return f"postgresql+psycopg2://{auth}{self.PG_HOST}:{self.PG_PORT or '5432'}/{self.PG_NAME}"
        return None
    # Logging
    LOG_LEVEL: str = "INFO"
    
    class Config:
        env_file = ".env"
        case_sensitive = True


settings = Settings()

