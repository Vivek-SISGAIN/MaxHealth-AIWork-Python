from fastapi import APIRouter
from app.api import case_chat, cases, tobs, recommendations, products, test_textract, benefit_matching, document_verification, plan_variations, bot

api_router = APIRouter()

api_router.include_router(cases.router, prefix="/cases", tags=["cases"])
api_router.include_router(tobs.router, prefix="/tobs", tags=["tobs"])
api_router.include_router(recommendations.router, prefix="/recommendations", tags=["recommendations"])
api_router.include_router(products.router)
api_router.include_router(benefit_matching.router, prefix="/benefit-matching", tags=["benefit-matching"])
api_router.include_router(test_textract.router, prefix="/test", tags=["test"])
api_router.include_router(document_verification.router, prefix="/document-verification", tags=["document-verification"])
api_router.include_router(plan_variations.router)
api_router.include_router(bot.router, prefix="/bot", tags=["bot"])
api_router.include_router(case_chat.router, prefix="/chat", tags=["case-chat"])

