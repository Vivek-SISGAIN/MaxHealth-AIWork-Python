from __future__ import annotations

from datetime import datetime
from typing import List, Optional
from pydantic import BaseModel, Field, ConfigDict


class NetworkResponse(BaseModel):
    """Network response model"""
    id: int = Field(validation_alias="ID")
    name: str = Field(validation_alias="Name")
    description: Optional[str] = Field(default=None, validation_alias="Description")
    code: Optional[str] = Field(default=None, validation_alias="Code")
    sequence: int = Field(validation_alias="Sequence")
    network_access_category: int = Field(validation_alias="NetworkAccessCategory")

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class ProductResponse(BaseModel):
    """Product response model"""
    id: int = Field(validation_alias="ID")
    name: str = Field(validation_alias="Name")
    description: Optional[str] = Field(default=None, validation_alias="Description")
    network_id: Optional[int] = Field(default=None, validation_alias="HealthInsurancePlanNetworkID")
    folder_name: Optional[str] = Field(default=None, validation_alias="FolderName")
    product_access_category: int = Field(validation_alias="ProductAccessCategory")
    created_at: datetime = Field(validation_alias="CreateDate")
    updated_at: datetime = Field(validation_alias="LastUpdateDate")

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class ProductSummaryResponse(ProductResponse):
    plan_count: Optional[int] = None


class PlanSummaryResponse(BaseModel):
    """Plan summary response model"""
    id: int = Field(validation_alias="ID", description="Plan ID - Use this ID to fetch plan benefits via GET /api/v1/plans/{plan_id} or query HealthInsurancePlanBenefit table with HealthInsurancePlanID")
    name: str = Field(validation_alias="Name")
    description: Optional[str] = Field(default=None, validation_alias="Description")
    plan_category: int = Field(validation_alias="PlanCategory")
    currency_id: int = Field(validation_alias="CurrencyID")
    area_of_coverage: Optional[str] = Field(default=None, validation_alias="AreaOfCoverage")
    network_id: Optional[int] = Field(default=None, validation_alias="HealthInsurancePlanNetworkID")
    network_name: Optional[str] = Field(default=None, validation_alias="NetworkName")
    network_description: Optional[str] = Field(default=None, validation_alias="NetworkDescription")
    tob_link: Optional[str] = Field(default=None, validation_alias="TOBLink")
    notes: Optional[str] = Field(default=None, validation_alias="Notes")
    network_list_link: Optional[str] = Field(default=None, validation_alias="NetworkListLink")
    plan_access_category: int = Field(validation_alias="PlanAccessCategory")
    formula_id: Optional[int] = Field(default=None, validation_alias="HealthInsuranceFormulaID")
    age_group_master_id: Optional[int] = Field(default=None, validation_alias="AgeGroupMasterID")
    target_group_category: int = Field(validation_alias="TargetGroupCategory")
    product_id: Optional[int] = Field(default=None, validation_alias="HealthInsuranceProductID")
    effective_from: datetime = Field(validation_alias="EffectiveFromDate")
    effective_to: Optional[datetime] = Field(default=None, validation_alias="EffectiveToDate")
    created_at: datetime = Field(validation_alias="CreateDate")
    updated_at: datetime = Field(validation_alias="LastUpdateDate")
    is_ai_recommended: bool = False  # AI recommendation flag for plan
    recommendation_reason: Optional[str] = None  # AI recommendation reason for plan
    recommended_for_categories: Optional[List[str]] = Field(default=None, description="List of categories (A, B, C, etc.) this plan is recommended for")

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class PlanBenefitResponse(BaseModel):
    """Plan benefit response - Each benefit has an ID and is linked to a plan via HealthInsurancePlanID in database"""
    id: int = Field(validation_alias="ID", description="Benefit ID from HealthInsurancePlanBenefit table")
    description: Optional[str] = Field(default=None, validation_alias="Description")
    is_reduction: bool = Field(validation_alias="IsReduction")
    add_ons_id: int = Field(validation_alias="AddOnsID")
    additional_premium: float = Field(validation_alias="AdditionalPremium")
    is_available: bool = Field(validation_alias="IsAvailable")
    is_percentage: bool = Field(validation_alias="IsPercentage")
    is_custom: bool = Field(validation_alias="IsCustom")
    limit: float = Field(validation_alias="Limit")
    co_payment: float = Field(validation_alias="CoPayment")
    created_at: datetime = Field(validation_alias="CreateDate")
    updated_at: datetime = Field(validation_alias="LastUpdateDate")

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class PlanCoverageResponse(BaseModel):
    id: int = Field(validation_alias="ID")
    benefit_id: int = Field(validation_alias="BenefitID")
    is_covered: bool = Field(validation_alias="IsCovered")
    note: Optional[str] = Field(default=None, validation_alias="Note")
    sequence: int = Field(validation_alias="Sequence")
    created_at: datetime = Field(validation_alias="CreateDate")
    updated_at: datetime = Field(validation_alias="LastUpdateDate")

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class PlanPriceResponse(BaseModel):
    id: int = Field(validation_alias="ID")
    age_group_id: int = Field(validation_alias="AgeGroupID")
    gender: int = Field(validation_alias="Gender")
    amount: float = Field(validation_alias="Amount")
    net_amount: float = Field(validation_alias="NetAmount")
    marital_status: int = Field(validation_alias="MaritalStatus")
    other_amount: float = Field(validation_alias="OtherAmount")
    created_at: datetime = Field(validation_alias="CreateDate")
    updated_at: datetime = Field(validation_alias="LastUpdateDate")

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class FormulaResponse(BaseModel):
    id: int = Field(validation_alias="ID")
    name: str = Field(validation_alias="Name")
    description: Optional[str] = Field(default=None, validation_alias="Description")
    is_default: bool = Field(validation_alias="IsDefault")
    created_at: datetime = Field(validation_alias="CreateDate")
    updated_at: datetime = Field(validation_alias="LastUpdateDate")

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class FormulaDetailResponse(BaseModel):
    id: int = Field(validation_alias="ID")
    name: str = Field(validation_alias="Name")
    description: Optional[str] = Field(default=None, validation_alias="Description")
    category: int = Field(validation_alias="Category")
    percentage: float = Field(validation_alias="Percentage")
    created_at: datetime = Field(validation_alias="CreateDate")
    updated_at: datetime = Field(validation_alias="LastUpdateDate")

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class PlanDetailResponse(PlanSummaryResponse):
    product: Optional[ProductResponse] = None
    network: Optional[NetworkResponse] = None
    benefits: List[PlanBenefitResponse] = Field(default_factory=list)
    coverages: List[PlanCoverageResponse] = Field(default_factory=list)
    prices: List[PlanPriceResponse] = Field(default_factory=list)
    formula: Optional[FormulaResponse] = None
    formula_details: List[FormulaDetailResponse] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class TOBBenefitResponse(BaseModel):
    """Extracted TOB benefit response model"""
    id: int
    benefit_name: str
    benefit_category: Optional[str] = None
    limit: Optional[str] = None
    co_pay: Optional[str] = None
    deductible: Optional[str] = None
    area_of_coverage: Optional[str] = None
    details: Optional[str] = None  # Full details text from extraction

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class ExtractedTOBDataResponse(BaseModel):
    """Extracted TOB data organized by section"""
    inpatient: List[TOBBenefitResponse] = Field(default_factory=list)
    outpatient: List[TOBBenefitResponse] = Field(default_factory=list)
    maternity: List[TOBBenefitResponse] = Field(default_factory=list)
    other: List[TOBBenefitResponse] = Field(default_factory=list)
    extraction_method: Optional[str] = None
    total_benefits: int = 0

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class ProductWithRecommendationResponse(ProductResponse):
    """Product response with AI recommendation flag and plans"""
    is_ai_recommended: bool = False
    similarity_score: Optional[float] = None  # Similarity score (0.0 to 1.0)
    recommendation_confidence: Optional[float] = None
    recommendation_reason: Optional[str] = None
    plans: List[PlanSummaryResponse] = Field(default_factory=list)
    recommended_plan_id: Optional[int] = None
    extracted_tob_data: Optional[ExtractedTOBDataResponse] = None  # Extracted TOB benefits for verification
    recommended_for_categories: Optional[List[str]] = Field(default=None, description="List of categories (A, B, C, etc.) this product is recommended for")

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class ProductDetailResponse(ProductResponse):
    plans: List[PlanSummaryResponse] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class PlanRecommendationByCategoryResponse(BaseModel):
    """Plan recommendation response for category-based recommendations"""
    plan_id: int = Field(
        description="**PLAN ID - Use this ID to fetch plan benefits from database.** "
        "Query: SELECT * FROM dbo.HealthInsurancePlanBenefit WHERE HealthInsurancePlanID = {plan_id} AND IsArchived = 0. "
        "Or use API: GET /api/v1/plans/{plan_id}"
    )
    plan_name: str
    category: str = Field(description="Category (A, B, C, etc.) for which this plan is recommended")
    similarity_score: float = Field(description="Similarity score (0.0 to 1.0) indicating how well the plan matches the TOB benefits")
    recommendation_reason: Optional[str] = None
    product_id: Optional[int] = None
    product_name: Optional[str] = None
    is_ai_recommended: bool = Field(default=False, description="True if this is the AI-recommended plan (best match) for this category")

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class PlanRecommendationsResponse(BaseModel):
    """Response wrapper for plan recommendations"""
    recommendations: List[PlanRecommendationByCategoryResponse] = Field(default_factory=list)
    total_recommendations: int = 0

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)
