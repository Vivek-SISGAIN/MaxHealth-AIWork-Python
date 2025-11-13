from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from sqlalchemy.orm import Session
from typing import List
from app.database import get_db
from app.config import settings
from app.schemas.tob import TOBResponse, TOBType, TOBStatus
from app.services.tob_service import TOBService
from app.services.case_service import CaseService
from app.utils.file_handler import FileHandler
from app.models.tob import TOBStatus as TOBStatusEnum

router = APIRouter()

# Initialize services
tob_service = TOBService()


@router.post("/upload", response_model=TOBResponse, status_code=201)
async def upload_tob(
    case_id: int = Form(...),
    tob_type: TOBType = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    """
    Upload a TOB document (Existing, Competitor, or Claims Report)
    
    - **case_id**: ID of the case to associate the TOB with
    - **tob_type**: Type of TOB (existing, competitor, claims_report)
    - **file**: TOB document file (PDF, DOCX, or XLSX)
    """
    # Validate case exists
    case = CaseService.get_case_by_id(db, case_id)
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    
    # Validate file
    if not FileHandler.is_allowed_file(file.filename):
        raise HTTPException(
            status_code=400,
            detail=f"File type not allowed. Allowed types: {', '.join(settings.ALLOWED_EXTENSIONS)}"
        )
    
    try:
        # Save file
        file_path, original_filename = await FileHandler.save_uploaded_file(
            file, case_id, tob_type.value
        )
        file_size = FileHandler.get_file_size(file_path)
        
        # Create TOB record
        tob = tob_service.create_tob(
            db=db,
            case_id=case_id,
            tob_type=tob_type,
            file_name=original_filename,
            file_path=file_path,
            file_size=file_size
        )
        
        # Parse and process TOB document using AWS Textract
        try:
            tob = tob_service.parse_and_process_tob(db, tob.id)
        except Exception as parse_error:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to parse document: {str(parse_error)}"
            )
        
        # Refresh and return
        db.refresh(tob)
        return tob
        
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Upload failed: {str(e)}")


@router.get("/case/{case_id}", response_model=List[TOBResponse])
async def get_case_tobs(
    case_id: int,
    db: Session = Depends(get_db)
):
    """Get all TOBs for a case"""
    case = CaseService.get_case_by_id(db, case_id)
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    
    tobs = tob_service.get_tobs_by_case(db, case_id)
    return tobs


@router.get("/{tob_id}", response_model=TOBResponse)
async def get_tob(
    tob_id: int,
    db: Session = Depends(get_db)
):
    """Get TOB by ID"""
    tob = tob_service.get_tob_by_id(db, tob_id)
    if not tob:
        raise HTTPException(status_code=404, detail="TOB not found")
    return tob

