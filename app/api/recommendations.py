from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List
from app.database import get_db
from app.schemas.recommendation import (
    RecommendationRequest,
    RecommendationResponse,
    RecommendationSummary
)
from app.models.case import CaseStatus
from app.services.recommendation_service import RecommendationService
from app.services.tob_service import TOBService
from app.services.case_service import CaseService

router = APIRouter()

# Initialize services
tob_service = TOBService()
recommendation_service = RecommendationService(tob_service)


@router.post("/generate", response_model=RecommendationResponse, status_code=201)
async def generate_recommendation(
    request: RecommendationRequest,
    db: Session = Depends(get_db)
):
    """
    Generate AI recommendation based on uploaded TOBs
    
    This endpoint:
    1. Analyzes uploaded TOBs (existing and competitor)
    2. Compares benefits with MaxHealth products
    3. Generates recommendation with confidence score
    4. Returns recommended product with justifications
    """
    # Validate case exists
    case = CaseService.get_case_by_id(db, request.case_id)
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    
    try:
        recommendation = recommendation_service.generate_recommendation(
            db=db,
            case_id=request.case_id,
            include_competitors=request.include_competitors
        )
        
        # Update case status to recommended
        CaseService.update_case_status(db, request.case_id, CaseStatus.RECOMMENDED)
        
        return recommendation
        
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Recommendation generation failed: {str(e)}")


@router.get("/case/{case_id}", response_model=List[RecommendationResponse])
async def get_case_recommendations(
    case_id: int,
    db: Session = Depends(get_db)
):
    """Get all recommendations for a case"""
    case = CaseService.get_case_by_id(db, case_id)
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    
    recommendations = recommendation_service.get_recommendations_by_case(db, case_id)
    return recommendations


@router.get("/{recommendation_id}", response_model=RecommendationResponse)
async def get_recommendation(
    recommendation_id: int,
    db: Session = Depends(get_db)
):
    """Get recommendation by ID"""
    recommendation = recommendation_service.get_recommendation_by_id(db, recommendation_id)
    if not recommendation:
        raise HTTPException(status_code=404, detail="Recommendation not found")
    return recommendation


@router.post("/{recommendation_id}/select", response_model=RecommendationResponse)
async def select_recommendation(
    recommendation_id: int,
    db: Session = Depends(get_db)
):
    """Mark a recommendation as selected"""
    recommendation = recommendation_service.select_recommendation(db, recommendation_id)
    if not recommendation:
        raise HTTPException(status_code=404, detail="Recommendation not found")
    return recommendation

