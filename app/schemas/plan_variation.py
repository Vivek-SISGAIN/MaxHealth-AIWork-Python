"""
Pydantic schemas for plan variation responses
"""
from pydantic import BaseModel
from typing import List, Optional, Dict, Any


class PlanVariationResponse(BaseModel):
    """Response model for plan variation category"""
    variation_category_id: int
    variation_category_name: Optional[str]
    benefit_category_name: Optional[str]
    variation_group_category: Optional[int]
    benefit_count: int
    benefit_names: List[str]
    benefit_descriptions: Optional[List[str]] = None  # Descriptions for each benefit name
    ai_recommended: Optional[bool] = False  # True if variation meets/exceeds TOB requirements
    recommendation_reason: Optional[str] = None  # Reason for recommendation
    tob_value: Optional[str] = None  # Extracted TOB value (raw text from TOB extraction)
    tob_numeric_value: Optional[float] = None  # Extracted numeric value from TOB (for comparison)
    variation_values: Optional[List[float]] = None  # Numeric values from plan variation benefits
    comparison_details: Optional[Dict[str, Any]] = None  # Additional comparison details
    
    class Config:
        from_attributes = True


class VariationBenefitResponse(BaseModel):
    """Response model for a benefit within a variation"""
    plan_coverage_id: int
    benefit_id: int
    benefit_name: Optional[str]
    benefit_description: Optional[str]
    category_name: Optional[str]
    is_covered: bool
    note: Optional[str]
    sequence: int
    limit_value: Optional[float] = None  # Extracted limit value for Annual Limit variations
    additional_premium: Optional[float] = None  # Additional premium for this variation
    ai_recommended: Optional[bool] = False  # True if this variation meets/exceeds TOB requirement


class MinimalVariationBenefitResponse(BaseModel):
    """Minimal response model for frontend - only essential fields"""
    plan_coverage_id: int
    benefit_id: int
    benefit_name: Optional[str]
    limit_value: Optional[float] = None
    additional_premium: Optional[float] = None
    ai_recommended: Optional[bool] = False


class MinimalPlanVariationMatchResponse(BaseModel):
    """Minimal response model for matched variation - optimized for speed"""
    plan_id: int
    variation_category_id: int
    variation_category_name: str
    tob_value: Optional[str] = None
    matched_variations: List[MinimalVariationBenefitResponse] = []
    ai_recommended_id: Optional[int] = None  # plan_coverage_id of recommended variation
    meets_requirement: Optional[bool] = None


class VariationDetailResponse(BaseModel):
    """Detailed variation information"""
    plan_id: int
    variation_category_id: int
    variation_category_name: Optional[str]
    benefits: List[VariationBenefitResponse] = []
    benefit_count: int = 0
    # Annual-limit specific fields (optional)
    base_limit_benefit: Optional[VariationBenefitResponse] = None
    plan_base_annual_limit: Optional[float] = None
    user_annual_limit: Optional[float] = None
    chosen_variation: Optional[VariationBenefitResponse] = None
    policy_meets_requirement: Optional[bool] = None
    comparison_reason: Optional[str] = None
    message: Optional[str] = None


class MatchedVariationResponse(BaseModel):
    """Matched variation response"""
    variation_category_id: int
    variation_category_name: Optional[str]
    benefit_count: int
    benefit_names: List[str]
    match_type: str


class UnmatchedUserVariationResponse(BaseModel):
    """Unmatched user variation response"""
    variation_category_id: int
    variation_category_name: Optional[str]


class UnmatchedPlanVariationResponse(BaseModel):
    """Unmatched plan variation response"""
    variation_category_id: int
    variation_category_name: Optional[str]
    benefit_count: int
    benefit_names: List[str]
    match_type: str


class VariationSummaryResponse(BaseModel):
    """Summary of variation matching"""
    total_plan_variations: int
    total_user_variations: int
    matched_count: int
    match_percentage: float


class VariationSuggestionResponse(BaseModel):
    """Response model for variation suggestions"""
    plan_id: int
    matched_variations: List[MatchedVariationResponse]
    unmatched_user_variations: List[UnmatchedUserVariationResponse]
    unmatched_plan_variations: List[UnmatchedPlanVariationResponse]
    summary: VariationSummaryResponse


class AnnualLimitVariationRequest(BaseModel):
    """Request model for Annual Limit variation endpoint"""
    plan_id: int
    current_tob: Optional[Dict[str, Any]] = None  # TOB file data: {"path": "file.pdf", "preview": "data:application/pdf;base64,...", "category": "A"}
    current_tob_annual_limit: Optional[float] = None  # Direct annual limit value (e.g., 4000000). If provided, TOB file is not required.


class PlanVariationsWithTOBRequest(BaseModel):
    """Request model for getting plan variations with TOB comparison"""
    current_tob: Optional[Dict[str, Any]] = None  # TOB file data: {"path": "file.pdf", "preview": "data:application/pdf;base64,...", "category": "A"}
    benefit_pointers: Optional[Dict[str, Any]] = None  # Pre-extracted benefit pointers (optional, if not provided will extract from TOB)


class AnnualLimitAnalysisResponse(BaseModel):
    """Analysis of Annual Limit for plans without variations"""
    tob_requirement: Optional[float] = None
    plan_base_limit: Optional[float] = None
    has_variations: bool = False
    meets_requirement: Optional[bool] = None
    message: Optional[str] = None
    recommendation: Optional[str] = None


class PlanVariationsWithRecommendationResponse(BaseModel):
    """Response model for plan variations with TOB-based recommendations"""
    variations: List[PlanVariationResponse]
    annual_limit_analysis: Optional[AnnualLimitAnalysisResponse] = None
    summary: Optional[Dict[str, Any]] = None


class AnnualLimitVariationWithPriceResponse(BaseModel):
    """Response model for annual limit variation with price"""
    plan_id: int
    tob_annual_limit: Optional[float] = None  # Extracted from TOB
    tob_annual_limit_text: Optional[str] = None  # Raw TOB text
    plan_base_annual_limit: Optional[float] = None  # Plan's base annual limit
    variations: List[VariationBenefitResponse] = []  # Available annual limit variations with prices
    base_limit_benefit: Optional[VariationBenefitResponse] = None  # Base plan limit benefit
    recommended_variation: Optional[VariationBenefitResponse] = None  # Recommended variation based on TOB
    meets_requirement: Optional[bool] = None  # Whether plan meets TOB requirement
    comparison_reason: Optional[str] = None  # Explanation of comparison


class AnnualLimitVariationItemResponse(BaseModel):
    """Response model for a single annual limit variation item"""
    id: int  # AddOns ID (a.ID)
    health_insurance_plan_id: int  # b.HealthInsurancePlanID
    name: Optional[str]  # a.Name
    description: Optional[str]  # b.Description
    category: Optional[int]  # a.CategoryID
    variation_category_name: Optional[str]  # c.VariationCategoryName
    additional_premium: Optional[float]  # b.AdditionalPremium
    is_percentage: Optional[bool]  # b.IsPercentage
    is_reduction: Optional[bool]  # b.IsReduction


class AnnualLimitVariationsResponse(BaseModel):
    """Response model for annual limit variations list"""
    plan_id: int
    variations: List[AnnualLimitVariationItemResponse]


class TOBBenefitPointersRequest(BaseModel):
    """Request model for a single TOB with benefit pointers"""
    filename: str
    plan_id: int
    category: Optional[str] = None
    benefit_pointers: Dict[str, Any]  # Dictionary of variation category names to benefit values


class PlanVariationsByBenefitPointersRequest(BaseModel):
    """Request model for getting plan variations based on benefit pointers"""
    current_tobs: List[TOBBenefitPointersRequest] = []
    other_tobs: List[TOBBenefitPointersRequest] = []


class PlanVariationMatchResponse(BaseModel):
    """Response model for a matched variation"""
    plan_id: int
    filename: Optional[str] = None
    category: Optional[str] = None
    variation_category_id: int
    variation_category_name: str
    tob_value: Optional[str] = None  # Original TOB value
    tob_numeric_value: Optional[float] = None  # Extracted numeric value
    matched_variations: List[VariationBenefitResponse] = []  # Variations >= TOB value
    meets_requirement: Optional[bool] = None
    comparison_reason: Optional[str] = None


class PlanVariationsByBenefitPointersResponse(BaseModel):
    """Response model for plan variations by benefit pointers"""
    results: List[PlanVariationMatchResponse] = []
    summary: Optional[Dict[str, Any]] = None


class MinimalPlanVariationsByBenefitPointersResponse(BaseModel):
    """Minimal response model - optimized for speed"""
    results: List[MinimalPlanVariationMatchResponse] = []