from pydantic import BaseModel, Field
from typing import Optional, List
from datetime import datetime
from enum import Enum


class CaseStatus(str, Enum):
    DRAFT = "draft"
    PROCESSING = "processing"
    RECOMMENDED = "recommended"
    FINALIZED = "finalized"
    ARCHIVED = "archived"


class PreferredNetwork(str, Enum):
    """Preferred claim handling network"""
    NAS = "NAS"
    NEURON = "Neuron"  # Database stores as "Neuron" (capital N, lowercase rest)
    MAXNET = "MAXNET"
    MEDNET = "MEDNET"  # Available in database (ID: 1, 65 plans)
    # MADNET removed - does not exist in database


class CaseCreate(BaseModel):
    """Schema for creating a new case"""
    client_name: str = Field(..., description="Client company name")
    created_by: Optional[str] = Field(None, description="User who created the case")
    preferred_network: Optional[PreferredNetwork] = Field(None, description="Preferred claim handling network (NAS, Neuron, MAXNET, MEDNET)")


class CaseUpdate(BaseModel):
    """Schema for updating a case"""
    client_name: Optional[str] = Field(None, description="Client company name")
    preferred_network: Optional[PreferredNetwork] = Field(None, description="Preferred claim handling network (NAS, Neuron, MAXNET, MEDNET)")


class CaseResponse(BaseModel):
    """Schema for case response"""
    id: int
    case_id: str
    client_name: str
    status: CaseStatus
    preferred_network: Optional[PreferredNetwork] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    created_by: Optional[str] = None
    
    class Config:
        from_attributes = True

