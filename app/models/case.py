from sqlalchemy import Column, Integer, String, DateTime, Enum, Text
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
import enum
from app.database import Base


class CaseStatus(str, enum.Enum):
    DRAFT = "draft"
    PROCESSING = "processing"
    RECOMMENDED = "recommended"
    FINALIZED = "finalized"
    ARCHIVED = "archived"


class PreferredNetwork(str, enum.Enum):
    """Preferred claim handling network"""
    NAS = "NAS"
    NEURON = "Neuron"  # Database stores as "Neuron" (capital N, lowercase rest)
    MAXNET = "MAXNET"
    MEDNET = "MEDNET"  # Available in database (ID: 1, 65 plans)
    # MADNET removed - does not exist in database


class Case(Base):
    """Case model for tracking quotation requests"""
    
    __tablename__ = "cases"
    
    id = Column(Integer, primary_key=True, index=True)
    case_id = Column(String(50), unique=True, index=True, nullable=False)
    client_name = Column(String(255), nullable=False)
    status = Column(Enum(CaseStatus), default=CaseStatus.DRAFT, nullable=False)
    
    # Claim handling network preference
    preferred_network = Column(Enum(PreferredNetwork), nullable=True)  # NAS, NEURON, MAXNET, MADNET
    
    # Metadata
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    created_by = Column(String(100))
    
    # Relationships
    tobs = relationship("TOB", back_populates="case", cascade="all, delete-orphan")
    recommendations = relationship("Recommendation", back_populates="case", cascade="all, delete-orphan")
    
    def __repr__(self):
        return f"<Case(case_id='{self.case_id}', client_name='{self.client_name}', status='{self.status}', network='{self.preferred_network}')>"

