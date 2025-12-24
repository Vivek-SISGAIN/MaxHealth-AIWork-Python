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

@router.post("/verify")
async def verify_document_type(
    file: UploadFile = File(..., description="PDF or Excel file to verify"),
    main_category: str = Form(..., description="Main category: 'Document verification' or 'KYC Documents'"),
    sub_category: Optional[str] = Form(None, description="Sub-category name (optional - if not provided, AI will detect the document type)"),
    use_llm: bool = Form(True, description="Use LLM for document verification")
) -> JSONResponse:
    """
    Verify if uploaded document matches the selected main category and sub-category.
    If sub_category is not provided, AI will analyze and detect the document type.
    
    Args:
        file: Uploaded PDF or Excel file
        main_category: Main category ("Document verification" or "KYC Documents")
        sub_category: Sub-category name (optional - if not provided, AI will detect it)
        use_llm: Whether to use LLM for document verification
        
    Returns:
        {
            "is_correct": bool,
            "confidence": float (0-100, percentage),
            "reasoning": str,
            "indicators_found": List[str],
            "verification_method": str,
            "pages_scanned": int,
            "detected_sub_category": str (if sub_category was not provided),
            "signature_status": bool or None (True if signature found, False if not found, None if detection failed or not PDF),
            "stamp_status": bool or None (True if stamp found, False if not found, None if detection failed or not PDF)
        }
    """
    # Determine file type based on extension
    filename_lower = file.filename.lower() if file.filename else ""
    is_excel = filename_lower.endswith(('.xlsx', '.xls'))
    is_pdf = filename_lower.endswith('.pdf')
    
    # Validate file type
    if not is_pdf and not is_excel:
        raise HTTPException(
            status_code=400,
            detail="Only PDF and Excel files are supported"
        )
    
    # If sub_category is provided, validate it
    if sub_category:
        # Check if Excel is allowed for this sub-category
        excel_allowed_sub_categories = ["Census List", "Ratesheet"]
        if is_excel and sub_category not in excel_allowed_sub_categories:
            raise HTTPException(
                status_code=400,
                detail=f"Excel files are only allowed for: {', '.join(excel_allowed_sub_categories)}"
            )
    
    # Check if PDF is required for KYC Documents
    if main_category == "KYC Documents" and is_excel:
        raise HTTPException(
            status_code=400,
            detail="KYC Documents must be PDF files only"
        )
    
    # Save uploaded file temporarily
    temp_file_path = None
    try:
        # Read file content
        content = await file.read()
        
        # Validate file header
        if is_pdf:
            if not content.startswith(b'%PDF'):
                raise HTTPException(
                    status_code=400,
                    detail=f"File '{file.filename}' does not appear to be a valid PDF file"
                )
            suffix = '.pdf'
        elif is_excel:
            # Check for Excel file signatures
            excel_signatures = [
                b'PK\x03\x04',  # ZIP-based format (xlsx)
                b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'  # OLE2 format (xls)
            ]
            if not any(content.startswith(sig) for sig in excel_signatures):
                raise HTTPException(
                    status_code=400,
                    detail=f"File '{file.filename}' does not appear to be a valid Excel file"
                )
            suffix = '.xlsx' if filename_lower.endswith('.xlsx') else '.xls'
        
        # Create temporary file
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix, mode='w+b') as temp_file:
            temp_file.write(content)
            temp_file.flush()
            temp_file_path = temp_file.name
        
        # If sub_category is not provided, detect it first
        if not sub_category:
            detection_result = verification_service.detect_document_type(
                file_path=temp_file_path,
                main_category=main_category,
                filename=file.filename
            )
            # Return detection result with detected_sub_category
            return JSONResponse(content=detection_result)
        
        # Verify document type against provided sub_category
        result = verification_service.verify_document_type(
            file_path=temp_file_path,
            main_category=main_category,
            sub_category=sub_category,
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


@router.get("/categories")
async def get_categories() -> JSONResponse:
    """
    Get list of main categories and their sub-categories
    
    Returns:
        {
            "main_categories": {
                "Document verification": [...sub_categories],
                "KYC Documents": [...sub_categories]
            },
            "excel_allowed_sub_categories": [...]
        }
    """
    return JSONResponse(content={
        "main_categories": {
            "Document verification": verification_service.DOCUMENT_VERIFICATION_SUB_CATEGORIES,
            "KYC Documents": verification_service.KYC_DOCUMENTS_SUB_CATEGORIES
        },
        "excel_allowed_sub_categories": verification_service.EXCEL_SUB_CATEGORIES
    })


@router.get("/document-types")
async def get_document_types() -> JSONResponse:
    """
    Get list of valid document types (legacy endpoint for backward compatibility)
    
    Returns:
        {
            "document_types": List[str]
        }
    """
    # Return all sub-categories from both main categories for backward compatibility
    all_sub_categories = (
        verification_service.DOCUMENT_VERIFICATION_SUB_CATEGORIES +
        verification_service.KYC_DOCUMENTS_SUB_CATEGORIES
    )
    return JSONResponse(content={
        "document_types": all_sub_categories,
        "main_categories": {
            "Document verification": verification_service.DOCUMENT_VERIFICATION_SUB_CATEGORIES,
            "KYC Documents": verification_service.KYC_DOCUMENTS_SUB_CATEGORIES
        }
    })

