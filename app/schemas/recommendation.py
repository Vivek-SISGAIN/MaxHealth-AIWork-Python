from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from datetime import datetime


class RecommendationRequest(BaseModel):
    """Schema for AI recommendation request"""
    case_id: int = Field(..., description="Case ID to generate recommendation for")
    include_competitors: bool = Field(True, description="Include competitor TOBs in analysis")


class RecommendationResponse(BaseModel):
    """Schema for AI recommendation response"""
    id: int
    case_id: int
    product_name: str
    network: Optional[str] = None
    confidence_score: float = Field(..., ge=0.0, le=1.0, description="AI confidence score (0-1)")
    coverage_match_percentage: Optional[float] = Field(None, ge=0.0, le=100.0)
    cost_savings_percentage: Optional[float] = None
    premium_per_member: Optional[float] = None
    total_premium: Optional[float] = None
    justifications: Optional[List[str]] = None
    highlights: Optional[str] = None
    network_facilities_count: Optional[int] = None
    created_at: datetime
    is_selected: int = 0
    
    class Config:
        from_attributes = True


class RecommendationSummary(BaseModel):
    """Summary of recommendation with key metrics"""
    product_name: str
    network: Optional[str] = None
    confidence_score: float
    coverage_match_percentage: Optional[float] = None
    cost_savings_percentage: Optional[float] = None
    top_justifications: List[str] = []
    premium_estimate: Optional[float] = None

