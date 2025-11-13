from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List
from app.database import get_db
from app.schemas.case import CaseCreate, CaseResponse, CaseUpdate, PreferredNetwork
from app.services.case_service import CaseService

router = APIRouter()


@router.post("/", response_model=CaseResponse, status_code=201)
async def create_case(
    case_data: CaseCreate,
    db: Session = Depends(get_db)
):
    """Create a new case"""
    try:
        case = CaseService.create_case(db, case_data)
        return case
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/", response_model=List[CaseResponse])
async def get_cases(
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db)
):
    """Get all cases"""
    cases = CaseService.get_all_cases(db, skip=skip, limit=limit)
    return cases


@router.get("/{case_id}", response_model=CaseResponse)
async def get_case(
    case_id: int,
    db: Session = Depends(get_db)
):
    """Get case by ID"""
    case = CaseService.get_case_by_id(db, case_id)
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    return case


@router.put("/{case_id}", response_model=CaseResponse)
async def update_case(
    case_id: int,
    case_data: CaseUpdate,
    db: Session = Depends(get_db)
):
    """Update case information"""
    case = CaseService.update_case(db, case_id, case_data)
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    return case


@router.put("/{case_id}/preferred-network", response_model=CaseResponse)
async def set_preferred_network(
    case_id: int,
    preferred_network: PreferredNetwork,
    db: Session = Depends(get_db)
):
    """
    Set preferred claim handling network for a case
    
            Options: NAS, Neuron, MAXNET, MEDNET
    This will filter recommendations to only show products/plans from the selected network.
    """
    case = CaseService.update_preferred_network(db, case_id, preferred_network)
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    return case

