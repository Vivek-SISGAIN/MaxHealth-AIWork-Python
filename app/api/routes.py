from fastapi import APIRouter
from app.api import cases, tobs, recommendations, products, test_textract, benefit_matching

api_router = APIRouter()

api_router.include_router(cases.router, prefix="/cases", tags=["cases"])
api_router.include_router(tobs.router, prefix="/tobs", tags=["tobs"])
api_router.include_router(recommendations.router, prefix="/recommendations", tags=["recommendations"])
api_router.include_router(products.router)
api_router.include_router(benefit_matching.router, prefix="/benefit-matching", tags=["benefit-matching"])
api_router.include_router(test_textract.router, prefix="/test", tags=["test"])

