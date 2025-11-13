from sqlalchemy.orm import Session
from typing import List, Optional, Dict, Any
from app.models.tob import TOB, TOBBenefit, TOBStatus, TOBType
from app.models.case import Case
from app.schemas.tob import TOBResponse
from app.utils.document_parser import DocumentParser
import os
from datetime import datetime


class TOBService:
    """Service for handling TOB operations"""
    
    def __init__(self):
        """Initialize TOB service with document parser"""
        self.document_parser = DocumentParser()
    
    def create_tob(
        self,
        db: Session,
        case_id: int,
        tob_type: TOBType,
        file_name: str,
        file_path: str,
        file_size: int
    ) -> TOB:
        """Create a new TOB record"""
        tob = TOB(
            case_id=case_id,
            tob_type=tob_type,
            file_name=file_name,
            file_path=file_path,
            file_size=file_size,
            status=TOBStatus.PENDING
        )
        db.add(tob)
        db.commit()
        db.refresh(tob)
        return tob
    
    def parse_and_process_tob(
        self,
        db: Session,
        tob_id: int,
        gender: Optional[str] = None
    ) -> Optional[TOB]:
        """
        Parse TOB document and extract benefits
        
        Args:
            db: Database session
            tob_id: TOB ID
            gender: 'male' or 'female' - determines which sections to extract (maternity for female)
        """
        tob = self.get_tob_by_id(db, tob_id)
        if not tob:
            return None
        
        # Update status to processing
        tob.status = TOBStatus.PROCESSING
        db.commit()
        
        try:
            # Parse document using AWS Textract with enhanced extraction
            parsed_data = self.document_parser.parse_document(
                tob.file_path,
                gender=gender,
                use_enhanced_extraction=True
            )
            
            # Extract benefits
            benefits = parsed_data.get("benefits", [])
            
            # Save benefits to database
            if benefits:
                self.save_benefits(db, tob_id, benefits)
            
            # Update TOB status
            tob.status = TOBStatus.PROCESSED
            tob.parsed_data = parsed_data
            tob.processed_at = datetime.utcnow()
            db.commit()
            db.refresh(tob)
            
            return tob
            
        except Exception as e:
            # Mark as failed
            tob.status = TOBStatus.FAILED
            db.commit()
            raise Exception(f"TOB parsing failed: {str(e)}")
    
    @staticmethod
    def get_tob_by_id(db: Session, tob_id: int) -> Optional[TOB]:
        """Get TOB by ID"""
        return db.query(TOB).filter(TOB.id == tob_id).first()
    
    @staticmethod
    def get_tobs_by_case(db: Session, case_id: int) -> List[TOB]:
        """Get all TOBs for a case"""
        return db.query(TOB).filter(TOB.case_id == case_id).all()
    
    @staticmethod
    def update_tob_status(
        db: Session,
        tob_id: int,
        status: TOBStatus,
        parsed_data: Optional[Dict[str, Any]] = None
    ) -> Optional[TOB]:
        """Update TOB status and parsed data"""
        tob = db.query(TOB).filter(TOB.id == tob_id).first()
        if not tob:
            return None
        
        tob.status = status
        if parsed_data:
            tob.parsed_data = parsed_data
        if status == TOBStatus.PROCESSED:
            tob.processed_at = datetime.utcnow()
        
        db.commit()
        db.refresh(tob)
        return tob
    
    @staticmethod
    def save_benefits(
        db: Session,
        tob_id: int,
        benefits: List[Dict[str, Any]]
    ) -> List[TOBBenefit]:
        """Save extracted benefits to database"""
        saved_benefits = []
        for benefit_data in benefits:
            # Prepare additional_details - include details field if present
            additional_details = benefit_data.get("additional_details", {})
            if benefit_data.get("details"):
                if isinstance(additional_details, dict):
                    additional_details["details"] = benefit_data.get("details")
                else:
                    additional_details = {"details": benefit_data.get("details")}
            
            benefit = TOBBenefit(
                tob_id=tob_id,
                benefit_name=benefit_data.get("benefit_name", ""),
                benefit_category=benefit_data.get("benefit_category"),
                limit=benefit_data.get("limit"),
                co_pay=benefit_data.get("co_pay"),
                area_of_coverage=benefit_data.get("area_of_coverage"),
                deductible=benefit_data.get("deductible"),
                additional_details=additional_details
            )
            db.add(benefit)
            saved_benefits.append(benefit)
        
        db.commit()
        return saved_benefits
    
    @staticmethod
    def get_case_tobs_for_recommendation(db: Session, case_id: int) -> Dict[str, List[TOB]]:
        """Get all TOBs for a case grouped by type for recommendation"""
        tobs = db.query(TOB).filter(
            TOB.case_id == case_id,
            TOB.status == TOBStatus.PROCESSED
        ).all()
        
        grouped = {
            "existing": [],
            "competitor": [],
            "claims_report": []
        }
        
        for tob in tobs:
            if tob.tob_type == TOBType.EXISTING:
                grouped["existing"].append(tob)
            elif tob.tob_type == TOBType.COMPETITOR:
                grouped["competitor"].append(tob)
            elif tob.tob_type == TOBType.CLAIMS_REPORT:
                grouped["claims_report"].append(tob)
        
        return grouped
    
    @staticmethod
    def get_tob_benefits(db: Session, tob_id: int) -> List[TOBBenefit]:
        """Get all benefits for a TOB"""
        return db.query(TOBBenefit).filter(TOBBenefit.tob_id == tob_id).all()
    
    @staticmethod
    def get_case_benefits(db: Session, case_id: int, tob_type: Optional[TOBType] = None) -> List[TOBBenefit]:
        """Get all benefits from TOBs for a case"""
        query = db.query(TOBBenefit).join(TOB).filter(TOB.case_id == case_id)
        
        if tob_type:
            query = query.filter(TOB.tob_type == tob_type)
        
        return query.all()

