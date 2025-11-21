"""
Document Type Verification API
Endpoint for verifying uploaded documents match selected document type
"""
from fastapi import APIRouter, UploadFile, File, HTTPException, Form
from fastapi.responses import JSONResponse
from typing import Optional
import tempfile
import os
from pathlib import Path

from app.services.document_verification_service import DocumentVerificationService

router = APIRouter()

# Initialize service
verification_service = DocumentVerificationService()

# Valid document types
VALID_DOCUMENT_TYPES = [
    "MOL List/Employee List",
    "LSB declaration",
    "COC Certificate",
    "Medical Application form",
    "Signed and Stamped Quote",
    "Trade Licence",
    "Establishment Card",
    "TOBs",
    "VAT"
]


@router.post("/verify")
async def verify_document_type(
    file: UploadFile = File(..., description="PDF file to verify"),
    document_type: str = Form(..., description="Selected document type from dropdown"),
    use_llm: bool = Form(True, description="Use LLM for document verification")
) -> JSONResponse:
    """
    Verify if uploaded PDF document matches the selected document type
    
    Args:
        file: Uploaded PDF file
        document_type: Document type selected from dropdown
        use_llm: Whether to use LLM for document verification
        
    Returns:
        {
            "is_correct": bool,
            "confidence": float (0-1),
            "matched_type": str,
            "reasoning": str,
            "indicators_found": List[str],
            "verification_method": str
        }
    """
    # Validate file type
    if not file.filename or not file.filename.lower().endswith('.pdf'):
        raise HTTPException(
            status_code=400,
            detail="Only PDF files are supported"
        )
    
    # Validate document type
    if document_type not in VALID_DOCUMENT_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid document type. Must be one of: {', '.join(VALID_DOCUMENT_TYPES)}"
        )
    
    # Save uploaded file temporarily
    temp_file_path = None
    try:
        # Read file content
        content = await file.read()
        
        # Validate PDF header
        if not content.startswith(b'%PDF'):
            raise HTTPException(
                status_code=400,
                detail=f"File '{file.filename}' does not appear to be a valid PDF file"
            )
        
        # Create temporary file
        with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf', mode='w+b') as temp_file:
            temp_file.write(content)
            temp_file.flush()
            temp_file_path = temp_file.name
        
        # Verify document type
        result = verification_service.verify_document_type(
            file_path=temp_file_path,
            selected_type=document_type,
            use_llm=use_llm
        )
        
        return JSONResponse(content=result)
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Document verification failed: {str(e)}"
        )
    finally:
        # Clean up temporary file
        if temp_file_path and os.path.exists(temp_file_path):
            try:
                os.remove(temp_file_path)
            except:
                pass


@router.get("/document-types")
async def get_document_types() -> JSONResponse:
    """
    Get list of valid document types
    
    Returns:
        {
            "document_types": List[str]
        }
    """
    return JSONResponse(content={
        "document_types": VALID_DOCUMENT_TYPES
    })

