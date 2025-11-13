from sqlalchemy.orm import Session
from typing import Optional, List
from app.models.case import Case, CaseStatus, PreferredNetwork
from app.schemas.case import CaseCreate, CaseUpdate
from datetime import datetime


class CaseService:
    """Service for handling case operations"""
    
    @staticmethod
    def generate_case_id() -> str:
        """Generate unique case ID (e.g., HC2024001)"""
        # Simple implementation - in production, use proper sequence
        import random
        year = datetime.now().year
        number = random.randint(1000, 9999)
        return f"HC{year}{number}"
    
    @staticmethod
    def create_case(db: Session, case_data: CaseCreate) -> Case:
        """Create a new case"""
        case_id = CaseService.generate_case_id()
        
        # Ensure uniqueness
        while db.query(Case).filter(Case.case_id == case_id).first():
            case_id = CaseService.generate_case_id()
        
        case = Case(
            case_id=case_id,
            client_name=case_data.client_name,
            status=CaseStatus.DRAFT,
            created_by=case_data.created_by,
            preferred_network=case_data.preferred_network
        )
        
        db.add(case)
        db.commit()
        db.refresh(case)
        return case
    
    @staticmethod
    def get_case_by_id(db: Session, case_id: int) -> Optional[Case]:
        """Get case by ID"""
        return db.query(Case).filter(Case.id == case_id).first()
    
    @staticmethod
    def get_case_by_case_id(db: Session, case_id: str) -> Optional[Case]:
        """Get case by case_id string"""
        return db.query(Case).filter(Case.case_id == case_id).first()
    
    @staticmethod
    def update_case_status(
        db: Session,
        case_id: int,
        status: CaseStatus
    ) -> Optional[Case]:
        """Update case status"""
        case = db.query(Case).filter(Case.id == case_id).first()
        if not case:
            return None
        
        case.status = status
        db.commit()
        db.refresh(case)
        return case
    
    @staticmethod
    def get_all_cases(db: Session, skip: int = 0, limit: int = 100) -> List[Case]:
        """Get all cases with pagination"""
        return db.query(Case).offset(skip).limit(limit).all()
    
    @staticmethod
    def update_case(
        db: Session,
        case_id: int,
        case_data: CaseUpdate
    ) -> Optional[Case]:
        """Update case information"""
        case = db.query(Case).filter(Case.id == case_id).first()
        if not case:
            return None
        
        if case_data.client_name is not None:
            case.client_name = case_data.client_name
        if case_data.preferred_network is not None:
            case.preferred_network = case_data.preferred_network
        
        db.commit()
        db.refresh(case)
        return case
    
    @staticmethod
    def update_preferred_network(
        db: Session,
        case_id: int,
        preferred_network: PreferredNetwork
    ) -> Optional[Case]:
        """Update preferred network for a case"""
        case = db.query(Case).filter(Case.id == case_id).first()
        if not case:
            return None
        
        case.preferred_network = preferred_network
        db.commit()
        db.refresh(case)
        return case

