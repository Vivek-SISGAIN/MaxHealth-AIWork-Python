"""
API endpoints for benefit matching and recommendations using LLM
"""
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field

from app.database import get_db, get_sql_server_db
from app.utils.document_parser import DocumentParser
from app.services.benefit_llm_matching_service import BenefitLLMMatchingService
from app.services.product_service import ProductService

router = APIRouter(tags=["benefit-matching"])


class BenefitMatchingRequest(BaseModel):
    """Request model for benefit matching"""
    inpatient_benefits: List[dict] = Field(..., description="List of inpatient benefits from TOB")
    outpatient_benefits: List[dict] = Field(..., description="List of outpatient benefits from TOB")
    network_id: Optional[int] = Field(None, description="Optional network ID to filter plans")
    limit_plans: int = Field(10, ge=1, le=50, description="Maximum number of plans to analyze")


class MatchingBenefitResponse(BaseModel):
    """Response model for a matched benefit"""
    user_benefit: str
    plan_benefit: str
    match_type: str  # exact, better, partial
    improvements: Optional[str] = None
    concerns: Optional[str] = None


class PlanRecommendationResponse(BaseModel):
    """Response model for a plan recommendation"""
    plan_id: int
    plan_name: str
    product_name: Optional[str] = None
    network_name: Optional[str] = None
    overall_match_score: float
    inpatient_match_score: float
    outpatient_match_score: float
    matching_benefits: List[MatchingBenefitResponse] = []
    missing_benefits: List[str] = []
    additional_benefits: List[str] = []
    recommendation_reason: str
    key_advantages: List[str] = []
    key_concerns: List[str] = []
    premium_per_member: Optional[float] = None
    plan_details: dict = {}


class BenefitMatchingResponse(BaseModel):
    """Response model for benefit matching"""
    recommendations: List[PlanRecommendationResponse]
    summary: dict


@router.post("/benefit-matching/match", response_model=BenefitMatchingResponse)
async def match_benefits(
    request: BenefitMatchingRequest,
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Match user TOB benefits with broker plans using LLM
    
    This endpoint takes user's extracted inpatient and outpatient benefits
    and uses LLM to intelligently match them with available broker plans,
    providing detailed recommendations with reasoning.
    """
    try:
        matching_service = BenefitLLMMatchingService()
        
        result = matching_service.match_and_recommend(
            sql_server_db=sql_server_db,
            user_inpatient_benefits=request.inpatient_benefits,
            user_outpatient_benefits=request.outpatient_benefits,
            network_id=request.network_id,
            limit_plans=request.limit_plans
        )
        
        # Convert to response models
        recommendations = []
        for rec in result.get("recommendations", []):
            matching_benefits = [
                MatchingBenefitResponse(
                    user_benefit=m.get("user_benefit", ""),
                    plan_benefit=m.get("plan_benefit", ""),
                    match_type=m.get("match_type", "partial"),
                    improvements=m.get("improvements"),
                    concerns=m.get("concerns")
                )
                for m in rec.get("matching_benefits", [])
            ]
            
            recommendations.append(PlanRecommendationResponse(
                plan_id=rec.get("plan_id"),
                plan_name=rec.get("plan_name", ""),
                product_name=rec.get("product_name"),
                network_name=rec.get("network_name"),
                overall_match_score=rec.get("overall_match_score", 0.0),
                inpatient_match_score=rec.get("inpatient_match_score", 0.0),
                outpatient_match_score=rec.get("outpatient_match_score", 0.0),
                matching_benefits=matching_benefits,
                missing_benefits=rec.get("missing_benefits", []),
                additional_benefits=rec.get("additional_benefits", []),
                recommendation_reason=rec.get("recommendation_reason", ""),
                key_advantages=rec.get("key_advantages", []),
                key_concerns=rec.get("key_concerns", []),
                premium_per_member=rec.get("premium_per_member"),
                plan_details=rec.get("plan_details", {})
            ))
        
        return BenefitMatchingResponse(
            recommendations=recommendations,
            summary=result.get("summary", {})
        )
    
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error matching benefits: {str(e)}")


@router.post("/benefit-matching/from-tob", response_model=BenefitMatchingResponse)
async def match_benefits_from_tob(
    tob_file: UploadFile = File(..., description="TOB PDF file"),
    gender: str = Query(..., description="Gender: 'male' or 'female'"),
    network: Optional[str] = Query(None, description="Network name: NAS, Neuron, MAXNET, or MEDNET"),
    limit_plans: int = Query(10, ge=1, le=50, description="Maximum number of plans to analyze"),
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Extract benefits from TOB file and match with broker plans using LLM
    
    This endpoint:
    1. Extracts inpatient and outpatient benefits from the uploaded TOB PDF
    2. Uses LLM to match them with available broker plans
    3. Returns recommendations with detailed reasoning
    """
    try:
        # Save uploaded file temporarily
        import tempfile
        import os
        
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp_file:
            content = await tob_file.read()
            tmp_file.write(content)
            tmp_file_path = tmp_file.name
        
        try:
            # Parse TOB document
            parser = DocumentParser()
            parsed_result = parser.parse_document(
                tmp_file_path,
                gender=gender,
                use_enhanced_extraction=True
            )
            
            # Extract structured benefits
            structured_benefits = parsed_result.get("structured_benefits", {})
            user_inpatient = structured_benefits.get("inpatient", [])
            user_outpatient = structured_benefits.get("outpatient", [])
            
            if not user_inpatient and not user_outpatient:
                raise HTTPException(
                    status_code=400,
                    detail="No inpatient or outpatient benefits found in TOB. Please ensure the TOB contains benefit information."
                )
            
            # Convert to dict format for matching service
            inpatient_benefits = [
                {
                    "benefit_name": b.get("benefit_name", ""),
                    "benefit_category": b.get("benefit_category", "INPATIENT"),
                    "limit": b.get("limit"),
                    "co_pay": b.get("co_pay"),
                    "deductible": b.get("deductible"),
                    "area_of_coverage": b.get("area_of_coverage"),
                    "details": b.get("details")
                }
                for b in user_inpatient
            ]
            
            outpatient_benefits = [
                {
                    "benefit_name": b.get("benefit_name", ""),
                    "benefit_category": b.get("benefit_category", "OUTPATIENT"),
                    "limit": b.get("limit"),
                    "co_pay": b.get("co_pay"),
                    "deductible": b.get("deductible"),
                    "area_of_coverage": b.get("area_of_coverage"),
                    "details": b.get("details")
                }
                for b in user_outpatient
            ]
            
            # Get network ID if provided
            network_id = None
            if network:
                product_service = ProductService()
                network_id = product_service.get_network_id_by_name(sql_server_db, network)
                if not network_id:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Network '{network}' not found. Available networks: NAS, Neuron, MAXNET, MEDNET"
                    )
            
            # Match benefits
            matching_service = BenefitLLMMatchingService()
            
            result = matching_service.match_and_recommend(
                sql_server_db=sql_server_db,
                user_inpatient_benefits=inpatient_benefits,
                user_outpatient_benefits=outpatient_benefits,
                network_id=network_id,
                limit_plans=limit_plans
            )
            
            # Convert to response models
            recommendations = []
            for rec in result.get("recommendations", []):
                matching_benefits = [
                    MatchingBenefitResponse(
                        user_benefit=m.get("user_benefit", ""),
                        plan_benefit=m.get("plan_benefit", ""),
                        match_type=m.get("match_type", "partial"),
                        improvements=m.get("improvements"),
                        concerns=m.get("concerns")
                    )
                    for m in rec.get("matching_benefits", [])
                ]
                
                recommendations.append(PlanRecommendationResponse(
                    plan_id=rec.get("plan_id"),
                    plan_name=rec.get("plan_name", ""),
                    product_name=rec.get("product_name"),
                    network_name=rec.get("network_name"),
                    overall_match_score=rec.get("overall_match_score", 0.0),
                    inpatient_match_score=rec.get("inpatient_match_score", 0.0),
                    outpatient_match_score=rec.get("outpatient_match_score", 0.0),
                    matching_benefits=matching_benefits,
                    missing_benefits=rec.get("missing_benefits", []),
                    additional_benefits=rec.get("additional_benefits", []),
                    recommendation_reason=rec.get("recommendation_reason", ""),
                    key_advantages=rec.get("key_advantages", []),
                    key_concerns=rec.get("key_concerns", []),
                    premium_per_member=rec.get("premium_per_member"),
                    plan_details=rec.get("plan_details", {})
                ))
            
            return BenefitMatchingResponse(
                recommendations=recommendations,
                summary=result.get("summary", {})
            )
        
        finally:
            # Clean up temporary file
            if os.path.exists(tmp_file_path):
                os.unlink(tmp_file_path)
    
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error processing TOB and matching benefits: {str(e)}")

