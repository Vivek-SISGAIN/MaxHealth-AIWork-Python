"""
SQLAlchemy models for HealthInsurance product and plan tables
These models map to the SQL Server BrokerCalculator database
"""
from sqlalchemy import Column, Integer, String, DateTime, Float, SmallInteger, Text, ForeignKey, Boolean
from sqlalchemy.orm import relationship, declarative_base
from datetime import datetime

# Create a separate base for SQL Server models
# These are read-only models for querying product/plan data
SQLServerBase = declarative_base()


class HealthInsuranceProduct(SQLServerBase):
    """Health Insurance Product model"""
    __tablename__ = "HealthInsuranceProduct"
    __table_args__ = {'schema': 'dbo'}
    
    ID = Column(Integer, primary_key=True)
    CreateDate = Column(DateTime, nullable=False)
    LastUpdateDate = Column(DateTime, nullable=False)
    IsArchived = Column(Boolean, nullable=False)
    Name = Column(String(256), nullable=False)
    Description = Column(String(1024))
    HealthInsurancePlanNetworkID = Column(Integer, ForeignKey("dbo.HealthInsurancePlanNetwork.ID"))
    FolderName = Column(String(256))
    ProductAccessCategory = Column(SmallInteger, nullable=False)
    
    # Relationships
    plans = relationship("HealthInsurancePlan", back_populates="product")
    network = relationship("HealthInsurancePlanNetwork", foreign_keys=[HealthInsurancePlanNetworkID])
    
    def __repr__(self):
        return f"<HealthInsuranceProduct(ID={self.ID}, Name='{self.Name}')>"


class HealthInsurancePlanNetwork(SQLServerBase):
    """Health Insurance Plan Network model"""
    __tablename__ = "HealthInsurancePlanNetwork"
    __table_args__ = {'schema': 'dbo'}
    
    ID = Column(Integer, primary_key=True)
    CreateDate = Column(DateTime, nullable=False)
    LastUpdateDate = Column(DateTime, nullable=False)
    IsArchived = Column(Boolean, nullable=False)
    Name = Column(String(256), nullable=False)
    Description = Column(String(1024))
    Code = Column(String(256))
    Sequence = Column(SmallInteger, nullable=False)
    NetworkAccessCategory = Column(SmallInteger, nullable=False)
    
    # Relationships
    plans = relationship("HealthInsurancePlan", back_populates="network")
    
    def __repr__(self):
        return f"<HealthInsurancePlanNetwork(ID={self.ID}, Name='{self.Name}')>"


class HealthInsuranceFormula(SQLServerBase):
    """Health Insurance Formula model"""
    __tablename__ = "HealthInsuranceFormula"
    __table_args__ = {'schema': 'dbo'}
    
    ID = Column(Integer, primary_key=True)
    CreateDate = Column(DateTime, nullable=False)
    LastUpdateDate = Column(DateTime, nullable=False)
    IsArchived = Column(Boolean, nullable=False)
    Name = Column(String(256), nullable=False)
    Description = Column(String(1024))
    IsDefault = Column(Boolean, nullable=False)
    
    # Relationships
    details = relationship("HealthInsuranceFormulaDetail", back_populates="formula")
    plans = relationship("HealthInsurancePlan", back_populates="formula")
    
    def __repr__(self):
        return f"<HealthInsuranceFormula(ID={self.ID}, Name='{self.Name}')>"


class HealthInsuranceFormulaDetail(SQLServerBase):
    """Health Insurance Formula Detail model"""
    __tablename__ = "HealthInsuranceFormulaDetail"
    __table_args__ = {'schema': 'dbo'}
    
    ID = Column(Integer, primary_key=True)
    CreateDate = Column(DateTime, nullable=False)
    LastUpdateDate = Column(DateTime, nullable=False)
    IsArchived = Column(Boolean, nullable=False)
    Name = Column(String(256), nullable=False)
    Description = Column(String(1024))
    HealthInsuranceFormulaID = Column(Integer, ForeignKey("dbo.HealthInsuranceFormula.ID"), nullable=False)
    Category = Column(SmallInteger, nullable=False)
    Percentage = Column(Float, nullable=False)
    
    # Relationships
    formula = relationship("HealthInsuranceFormula", back_populates="details")
    
    def __repr__(self):
        return f"<HealthInsuranceFormulaDetail(ID={self.ID}, Name='{self.Name}')>"


class HealthInsurancePlan(SQLServerBase):
    """Health Insurance Plan model"""
    __tablename__ = "HealthInsurancePlan"
    __table_args__ = {'schema': 'dbo'}
    
    ID = Column(Integer, primary_key=True)
    PlanCategory = Column(SmallInteger, nullable=False)
    Name = Column(String(256), nullable=False)
    Description = Column(String(1024))
    CurrencyID = Column(Integer, nullable=False)
    IsArchived = Column(Boolean, nullable=False)
    CreateDate = Column(DateTime, nullable=False)
    LastUpdateDate = Column(DateTime, nullable=False)
    AreaOfCoverage = Column(String(512))
    HealthInsurancePlanNetworkID = Column(Integer, ForeignKey("dbo.HealthInsurancePlanNetwork.ID"))
    NetworkDescription = Column(String(2048))
    NetworkName = Column(String(512))
    TOBLink = Column(String(1024))
    # Notes = Column(Text) 
    NetworkListLink = Column(String(1024))
    PlanAccessCategory = Column(SmallInteger, nullable=False)
    HealthInsuranceFormulaID = Column(Integer, ForeignKey("dbo.HealthInsuranceFormula.ID"))
    AgeGroupMasterID = Column(Integer)
    TargetGroupCategory = Column(SmallInteger, nullable=False)
    HealthInsuranceProductID = Column(Integer, ForeignKey("dbo.HealthInsuranceProduct.ID"))
    EffectiveFromDate = Column(DateTime, nullable=False)
    EffectiveToDate = Column(DateTime)
    
    # Relationships
    product = relationship("HealthInsuranceProduct", back_populates="plans")
    network = relationship("HealthInsurancePlanNetwork", back_populates="plans")
    formula = relationship("HealthInsuranceFormula", back_populates="plans")
    benefits = relationship("HealthInsurancePlanBenefit", back_populates="plan")
    coverages = relationship("HealthInsurancePlanCoverage", back_populates="plan")
    prices = relationship("HealthInsurancePlanPrice", back_populates="plan")
    
    def __repr__(self):
        return f"<HealthInsurancePlan(ID={self.ID}, Name='{self.Name}')>"


class HealthInsurancePlanBenefit(SQLServerBase):
    """Health Insurance Plan Benefit model"""
    __tablename__ = "HealthInsurancePlanBenefit"
    __table_args__ = {'schema': 'dbo'}
    
    ID = Column(Integer, primary_key=True)
    HealthInsurancePlanID = Column(Integer, ForeignKey("dbo.HealthInsurancePlan.ID"), nullable=False)
    Description = Column(String(1024))
    IsArchived = Column(Boolean, nullable=False)
    CreateDate = Column(DateTime, nullable=False)
    LastUpdateDate = Column(DateTime, nullable=False)
    IsReduction = Column(Boolean, nullable=False)
    AddOnsID = Column(Integer, nullable=False)
    AdditionalPremium = Column(Float, nullable=False)
    IsAvailable = Column(Boolean, nullable=False)
    IsPercentage = Column(Boolean, nullable=False)
    IsCustom = Column(Boolean, nullable=False)
    Limit = Column(Float, nullable=False)
    CoPayment = Column(Float, nullable=False)
    
    # Relationships
    plan = relationship("HealthInsurancePlan", back_populates="benefits")
    
    def __repr__(self):
        return f"<HealthInsurancePlanBenefit(ID={self.ID}, PlanID={self.HealthInsurancePlanID})>"


class HealthInsurancePlanCoverage(SQLServerBase):
    """Health Insurance Plan Coverage model"""
    __tablename__ = "HealthInsurancePlanCoverage"
    __table_args__ = {'schema': 'dbo'}
    
    ID = Column(Integer, primary_key=True)
    CreateDate = Column(DateTime, nullable=False)
    LastUpdateDate = Column(DateTime, nullable=False)
    IsArchived = Column(Boolean, nullable=False)
    HealthInsurancePlanID = Column(Integer, ForeignKey("dbo.HealthInsurancePlan.ID"), nullable=False)
    BenefitID = Column(Integer, nullable=False)
    IsCovered = Column(Boolean, nullable=False)
    Note = Column(String(1024))
    Sequence = Column(SmallInteger, nullable=False)
    
    # Relationships
    plan = relationship("HealthInsurancePlan", back_populates="coverages")
    
    def __repr__(self):
        return f"<HealthInsurancePlanCoverage(ID={self.ID}, PlanID={self.HealthInsurancePlanID})>"


class HealthInsurancePlanPrice(SQLServerBase):
    """Health Insurance Plan Price model"""
    __tablename__ = "HealthInsurancePlanPrice"
    __table_args__ = {'schema': 'dbo'}
    
    ID = Column(Integer, primary_key=True)
    HealthInsurancePlanID = Column(Integer, ForeignKey("dbo.HealthInsurancePlan.ID"), nullable=False)
    AgeGroupID = Column(Integer, nullable=False)
    Gender = Column(SmallInteger, nullable=False)
    Amount = Column(Float, nullable=False)
    IsArchived = Column(Boolean, nullable=False)
    CreateDate = Column(DateTime, nullable=False)
    LastUpdateDate = Column(DateTime, nullable=False)
    NetAmount = Column(Float, nullable=False)
    MaritalStatus = Column(SmallInteger, nullable=False)
    OtherAmount = Column(Float, nullable=False)
    
    # Relationships
    plan = relationship("HealthInsurancePlan", back_populates="prices")
    
    def __repr__(self):
        return f"<HealthInsurancePlanPrice(ID={self.ID}, PlanID={self.HealthInsurancePlanID}, Amount={self.Amount})>"


class HealthInsurancePlanTOB(SQLServerBase):
    """Health Insurance Plan Terms of Business model"""
    __tablename__ = "HealthInsurancePlanTOB"
    __table_args__ = {'schema': 'dbo'}
    
    ID = Column(Integer, primary_key=True)
    Category = Column(String(1024))
    MembersCovered = Column(String(1024))
    FamilyOfBenefits = Column(String(256))
    HospitalClass = Column(String(256))
    ScopeOfCoverage = Column(Text)
    InternationalAssistanceCoverArea = Column(Text)
    InternationalAssistanceCoverBenefit = Column(Text)
    MedicalUnderwritingClause = Column(Text)
    WaitingPeriodClause = Column(Text)
    BasisOfClaimSettlementDirectBilling = Column(Text)
    BasisOfClaimSettlementReimbursement = Column(Text)
    EmergencyTreatmentCoverArea = Column(Text)
    EmergencyTreatmentCoverBenefit = Column(Text)
    DentalExclusions = Column(Text)
    OpticalExclusions = Column(Text)
    NonHaadExclusions = Column(Text)
    TermsAndConditions = Column(Text)
    CreateDate = Column(DateTime, nullable=False)
    LastUpdateDate = Column(DateTime, nullable=False)
    IsArchived = Column(Boolean, nullable=False)
    Content = Column(Text)
    
    def __repr__(self):
        return f"<HealthInsurancePlanTOB(ID={self.ID})>"

