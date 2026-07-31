from sqlalchemy import create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from app.config import settings
import urllib.parse

# Create database engine for app tables (SQLite)
engine = create_engine(
    settings.DATABASE_URL,
    connect_args={"check_same_thread": False} if "sqlite" in settings.DATABASE_URL else {}
)

# Create session factory for app tables
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Base class for models
Base = declarative_base()


def get_db():
    """Dependency for getting database session (SQLite for app tables)"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# SQL Server connection for product/plan data
def get_sql_server_connection_string() -> str:
    """Build SQL Server connection string"""
    # Allow full connection string from settings if provided
    if settings.MSSQL_CONNECTION_STRING:
        return settings.MSSQL_CONNECTION_STRING
    # Normalize server host - handle .\SQLEXPRESS format
    server_host = settings.SQL_SERVER_HOST
    # Remove any leading/trailing whitespace
    server_host = server_host.strip()
    
    # Check if this is a remote host (contains domain or IP, or has port specified with comma)
    # Remote hosts like AWS RDS: "hostname,port" or "hostname.domain.com,1433"
    is_remote_host = ',' in server_host or '.' in server_host.split(',')[0] or ':' in server_host.split(',')[0]
    
    if not is_remote_host:
        # Local SQL Server instance handling
        # Convert .\SQLEXPRESS or .\INSTANCE to localhost\INSTANCE
        if server_host.startswith('.\\'):
            # Convert .\SQLEXPRESS to localhost\SQLEXPRESS for better compatibility
            server_host = server_host.replace('.\\', 'localhost\\', 1)
        elif server_host.startswith('.'):
            # Handle .\SQLEXPRESS without backslash (shouldn't happen but handle it)
            server_host = server_host.replace('.', 'localhost', 1)
        
        # Also handle if it's just the instance name (e.g., "SQLEXPRESS")
        # In that case, use localhost\SQLEXPRESS
        if '\\' not in server_host and server_host:
            server_host = f'localhost\\{server_host}'
    
    if settings.SQL_SERVER_USE_WINDOWS_AUTH:
        # Windows Authentication
        params = urllib.parse.quote_plus(
            f"DRIVER={{ODBC Driver 17 for SQL Server}};"
            f"SERVER={server_host};"
            f"DATABASE={settings.SQL_SERVER_DATABASE};"
            f"Trusted_Connection=yes;"
        )
    else:
        # SQL Server Authentication
        params = urllib.parse.quote_plus(
            f"DRIVER={{ODBC Driver 17 for SQL Server}};"
            f"SERVER={server_host};"
            f"DATABASE={settings.SQL_SERVER_DATABASE};"
            f"UID={settings.SQL_SERVER_USERNAME};"
            f"PWD={settings.SQL_SERVER_PASSWORD};"
        )
    return f"mssql+pyodbc:///?odbc_connect={params}"


# Create SQL Server engine with connection pooling and retry logic
# Use pool_recycle to refresh connections periodically
sql_server_engine = create_engine(
    get_sql_server_connection_string(),
    pool_pre_ping=True,  # Verify connections before using
    pool_recycle=3600,   # Recycle connections after 1 hour
    pool_size=5,         # Number of connections to maintain
    max_overflow=10,    # Maximum overflow connections
    echo=settings.DEBUG
)

# Create session factory for SQL Server
SQLServerSessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=sql_server_engine
)


def get_sql_server_db():
    """Dependency for getting SQL Server database session (for product/plan queries)"""
    db = SQLServerSessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

