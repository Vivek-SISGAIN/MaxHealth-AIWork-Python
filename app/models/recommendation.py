from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, Float, Text, JSON
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from app.database import Base


class Recommendation(Base):
    """AI-generated product recommendations"""
    
    __tablename__ = "recommendations"
    
    id = Column(Integer, primary_key=True, index=True)
    case_id = Column(Integer, ForeignKey("cases.id"), nullable=False)
    
    # Recommended plan details
    product_name = Column(String(255), nullable=False)  # e.g., "MaxFlex Neuron 2023 Superior Group"
    network = Column(String(255))  # e.g., "Neuron General Plus"
    
    # AI metrics
    confidence_score = Column(Float, nullable=False)  # 0.0 to 1.0
    coverage_match_percentage = Column(Float)  # e.g., 92%
    cost_savings_percentage = Column(Float)  # e.g., 15%
    
    # Premium information
    premium_per_member = Column(Float)
    total_premium = Column(Float)
    
    # Justifications (stored as JSON array)
    justifications = Column(JSON, nullable=True)  # e.g., ["92% coverage match", "15% cost savings"]
    
    # Additional details
    highlights = Column(Text)  # Free text highlights
    network_facilities_count = Column(Integer)  # e.g., 500
    
    # LLM-enhanced insights (stored as JSON)
    llm_insights = Column(JSON, nullable=True)  # Stores: improvements, trade_offs, suitability_analysis, risk_assessment, cost_analysis
    recommendation_type = Column(String(50), default="deterministic")  # "deterministic" or "llm_enhanced"
    
    # Metadata
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    is_selected = Column(Integer, default=0)  # 0 or 1, indicates if this recommendation is selected
    
    # Relationships
    case = relationship("Case", back_populates="recommendations")
    
    def __repr__(self):
        return f"<Recommendation(id={self.id}, product_name='{self.product_name}', confidence={self.confidence_score})>"

