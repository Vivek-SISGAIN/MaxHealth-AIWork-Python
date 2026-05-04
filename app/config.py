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
    # When True, failed primary LLM calls retry using LLM_FALLBACK_PROVIDERS (e.g. Gemini free tier)
    LLM_AUTO_FALLBACK: bool = True
    LLM_FALLBACK_PROVIDERS: str = "gemini"  # Comma-separated: gemini, openai, anthropic
    LLM_MODE: str = "ai_only"  # Options: "ai_only" (pure LLM, no deterministic) or "hybrid" (deterministic + LLM)
    OPENAI_API_KEY: Optional[str] = None
    OPENAI_MODEL: str = "gpt-4o"  # gpt-4o (128k tokens), gpt-4-turbo (128k tokens), or gpt-3.5-turbo (16k tokens)
    ANTHROPIC_API_KEY: Optional[str] = None
    ANTHROPIC_MODEL: str = "claude-3-opus-20240229"  # claude-3-opus/sonnet/haiku (200k tokens)
    GEMINI_API_KEY: Optional[str] = None
    # Use a stable model id; experimental names (e.g. *-exp) are often retired (404). Override in .env if needed.
    GEMINI_MODEL: str = "gemini-2.0-flash"  # e.g. gemini-2.0-flash, gemini-1.5-flash, gemini-1.5-pro
    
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
    EXTERNAL_PLAN_API_URL: str = "https://api-prod.maxhealth.ae/api/plan/get-for-recommendation"
    EXTERNAL_PLAN_API_TOKEN: Optional[str] = None
    #lkm
    # Logging
    LOG_LEVEL: str = "INFO"
    
    class Config:
        env_file = ".env"
        case_sensitive = True


settings = Settings()

