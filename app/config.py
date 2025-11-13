from pydantic_settings import BaseSettings
from typing import Optional, List, Union
from pydantic import field_validator


class Settings(BaseSettings):
    """Application settings"""
    
    # App
    APP_NAME: str = "BrokerPortal AI"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = True
    
    # Database
    DATABASE_URL: str = "sqlite:///./brokerportal.db"  # For app tables (cases, tobs, recommendations)
    
    # SQL Server Database (for product/plan data)
    SQL_SERVER_HOST: str = r".\SQLEXPRESS"
    SQL_SERVER_DATABASE: str = "BrokerCalculator"
    SQL_SERVER_USERNAME: Optional[str] = None
    SQL_SERVER_PASSWORD: Optional[str] = None
    SQL_SERVER_USE_WINDOWS_AUTH: bool = True
    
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
    LLM_PROVIDER: str = "openai"  # Options: "openai", "anthropic", "none"
    LLM_ENABLED: bool = True  # Enable/disable LLM enhancement
    LLM_MODE: str = "ai_only"  # Options: "ai_only" (pure LLM, no deterministic) or "hybrid" (deterministic + LLM)
    OPENAI_API_KEY: Optional[str] = None
    OPENAI_MODEL: str = "gpt-4-turbo-preview"  # or "gpt-3.5-turbo" for faster/cheaper
    ANTHROPIC_API_KEY: Optional[str] = None
    ANTHROPIC_MODEL: str = "claude-3-opus-20240229"  # or "claude-3-sonnet-20240229" for faster/cheaper
    
    # AWS Textract Settings
    AWS_REGION: str = "ap-southeast-1"
    AWS_ACCESS_KEY_ID: Optional[str] = None
    AWS_SECRET_ACCESS_KEY: Optional[str] = None
    AWS_SECRETS_MANAGER_ARN: Optional[str] = None  # ARN for Secrets Manager (e.g., arn:aws:secretsmanager:ap-southeast-1:656008070236:secret:my/textract-creds-vrBweG)
    AWS_TEXTRACT_USE_QUERIES: bool = True  # Use Textract Queries feature for better extraction
    
    # Logging
    LOG_LEVEL: str = "INFO"
    
    class Config:
        env_file = ".env"
        case_sensitive = True


settings = Settings()

