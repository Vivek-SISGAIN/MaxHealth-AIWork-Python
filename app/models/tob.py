from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, Text, Enum, JSON
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
import enum
from app.database import Base


class TOBType(str, enum.Enum):
    EXISTING = "existing"  # Client's current insurer plan
    COMPETITOR = "competitor"  # Competitor plans
    CLAIMS_REPORT = "claims_report"  # Claims report (optional)


class TOBStatus(str, enum.Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    PROCESSED = "processed"
    FAILED = "failed"


class TOB(Base):
    """Terms of Business (TOB) document model"""
    
    __tablename__ = "tobs"
    
    id = Column(Integer, primary_key=True, index=True)
    case_id = Column(Integer, ForeignKey("cases.id"), nullable=False)
    tob_type = Column(Enum(TOBType), nullable=False)
    file_name = Column(String(255), nullable=False)
    file_path = Column(String(500), nullable=False)
    file_size = Column(Integer)  # in bytes
    status = Column(Enum(TOBStatus), default=TOBStatus.PENDING, nullable=False)
    
    # Parsed data (stored as JSON)
    parsed_data = Column(JSON, nullable=True)
    
    # Metadata
    uploaded_at = Column(DateTime(timezone=True), server_default=func.now())
    processed_at = Column(DateTime(timezone=True), nullable=True)
    
    # Relationships
    case = relationship("Case", back_populates="tobs")
    benefits = relationship("TOBBenefit", back_populates="tob", cascade="all, delete-orphan")
    
    def __repr__(self):
        return f"<TOB(id={self.id}, type='{self.tob_type}', file_name='{self.file_name}', status='{self.status}')>"


class TOBBenefit(Base):
    """Extracted benefits from TOB documents"""
    
    __tablename__ = "tob_benefits"
    
    id = Column(Integer, primary_key=True, index=True)
    tob_id = Column(Integer, ForeignKey("tobs.id"), nullable=False)
    
    # Benefit details
    benefit_name = Column(String(255), nullable=False)
    benefit_category = Column(String(100))  # Category A, B, C, etc.
    limit = Column(String(100))  # e.g., "USD 7.5M", "AED 100"
    co_pay = Column(String(100))  # e.g., "20%", "Nil"
    area_of_coverage = Column(String(255))
    deductible = Column(String(100))
    
    # Additional details stored as JSON
    additional_details = Column(JSON, nullable=True)
    
    # Relationships
    tob = relationship("TOB", back_populates="benefits")
    
    def __repr__(self):
        return f"<TOBBenefit(id={self.id}, benefit_name='{self.benefit_name}', limit='{self.limit}')>"

