from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.agents.audit import AuditRequestContext
from app.config import settings
from app.database import Base, engine
from app.api.routes import api_router

# Create database tables
Base.metadata.create_all(bind=engine)

# Initialize FastAPI app
app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="AI-powered broker product recommendation system based on uploaded TOB documents",
    docs_url="/docs",
    redoc_url="/redoc"
)

# CORS middleware
# Note: browsers reject Access-Control-Allow-Origin: * when credentials are involved.
# allow_origin_regex covers Vite local/LAN ports (1214) and known deploy hosts.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:1214",
        "http://127.0.0.1:1214",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://10.13.93.183",
        "https://10.13.93.183",
        "http://192.168.0.117",
        "https://broker-uat.maxhealth.ae",
        "https://ai.maxhealth.ae",
    ],
    allow_origin_regex=r"https?://("
    r"localhost|127\.0\.0\.1|"
    r"192\.168\.\d{1,3}\.\d{1,3}|"
    r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
    r"172\.(1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}"
    r")(:\d+)?$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

# Record who (IP, browser, page) made each intake API request, so audit rows show where a change came from
app.add_middleware(AuditRequestContext)

# Include API routes
app.include_router(api_router, prefix="/api/v1")


@app.get("/")
async def root():
    """Root endpoint"""
    return {
        "message": "BrokerPortal AI API",
        "version": settings.APP_VERSION,
        "docs": "/docs"
    }


@app.get("/health")
async def health_check():
    """Health check endpoint"""
    return {"status": "healthy"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)

