"""
Models for benefit master and mappings
"""
from sqlalchemy import Column, Integer, String, Float, Text, ForeignKey, JSON, Boolean, DateTime
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from app.database import Base


class BenefitMaster(Base):
    """Standard benefit catalog - master list of all possible benefits"""
    
    __tablename__ = "benefit_master"
    
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False, unique=True, index=True)
    category = Column(String(50))  # A, B, C, Inpatient, Outpatient, etc.
    description = Column(Text)
    
    # Standard units
    default_unit = Column(String(50))  # USD, AED, Percentage, etc.
    default_period = Column(String(50))  # Annual, Per Visit, Per Year, etc.
    
    # Metadata
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    
    # Relationships
    mappings = relationship("BenefitMapping", back_populates="benefit_master")
    
    def __repr__(self):
        return f"<BenefitMaster(id={self.id}, name='{self.name}', category='{self.category}')>"


class BenefitMapping(Base):
    """Maps parsed TOB benefits to standard benefit master"""
    
    __tablename__ = "benefit_mapping"
    
    id = Column(Integer, primary_key=True, index=True)
    tob_benefit_id = Column(Integer, ForeignKey("tob_benefits.id"), nullable=False)
    benefit_master_id = Column(Integer, ForeignKey("benefit_master.id"), nullable=False)
    
    # Confidence score from matching algorithm
    confidence_score = Column(Float, nullable=False)  # 0.0 to 1.0
    
    # Mapping method
    mapping_method = Column(String(50))  # exact_match, fuzzy_match, manual, ai
    
    # Metadata
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    
    # Relationships
    tob_benefit = relationship("TOBBenefit", backref="mappings")
    benefit_master = relationship("BenefitMaster", back_populates="mappings")
    
    def __repr__(self):
        return f"<BenefitMapping(id={self.id}, tob_benefit_id={self.tob_benefit_id}, confidence={self.confidence_score})>"

