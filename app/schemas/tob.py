from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from datetime import datetime
from enum import Enum


class TOBType(str, Enum):
    EXISTING = "existing"
    COMPETITOR = "competitor"
    CLAIMS_REPORT = "claims_report"


class TOBStatus(str, Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    PROCESSED = "processed"
    FAILED = "failed"


class TOBUpload(BaseModel):
    """Schema for TOB upload request"""
    case_id: int = Field(..., description="Case ID to associate the TOB with")
    tob_type: TOBType = Field(..., description="Type of TOB document")


class TOBBenefitResponse(BaseModel):
    """Schema for TOB benefit response"""
    id: int
    benefit_name: str
    benefit_category: Optional[str] = None
    limit: Optional[str] = None
    co_pay: Optional[str] = None
    area_of_coverage: Optional[str] = None
    deductible: Optional[str] = None
    additional_details: Optional[Dict[str, Any]] = None
    
    class Config:
        from_attributes = True


class TOBResponse(BaseModel):
    """Schema for TOB response"""
    id: int
    case_id: int
    tob_type: TOBType
    file_name: str
    file_path: str
    file_size: Optional[int] = None
    status: TOBStatus
    parsed_data: Optional[Dict[str, Any]] = None
    uploaded_at: datetime
    processed_at: Optional[datetime] = None
    benefits: List[TOBBenefitResponse] = []
    
    class Config:
        from_attributes = True

