from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Request, Query
from sqlalchemy.orm import Session
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field
from app.database import get_db, get_sql_server_db
from app.config import settings
from app.schemas.tob import TOBResponse, TOBType, TOBStatus
from app.services.tob_service import TOBService
from app.services.case_service import CaseService
from app.utils.file_handler import FileHandler
from app.utils.company_detector import CompanyDetector
from app.utils.aws_textract import TextractParser
from app.utils.pdf_validator import validate_pdf_for_textract
from app.models.tob import TOBStatus as TOBStatusEnum
import tempfile
import os
import json
import base64
import io
import httpx
import re

router = APIRouter()

# Initialize services
tob_service = TOBService()
company_detector = CompanyDetector()
textract_parser = TextractParser()


class NetworkRecommendationResponse(BaseModel):
    """Response model for network recommendation"""
    recommended_network: str
    confidence: str
    reason: str
    company_name: Optional[str] = None
    detected_type: str
    detected_from: Optional[str] = None  # "logo", "text", or None
    extracted_text_preview: Optional[str] = None


class NetworkRecommendationWrapperResponse(BaseModel):
    """Wrapper response model for network recommendation with data key"""
    data: NetworkRecommendationResponse

# class

class TOBFileData(BaseModel):
    """TOB file data structure for JSON requests"""
    path: str  # filename
    preview: Optional[str] = None  # blob URL or base64 data URL (data:application/pdf;base64,...) or HTTP/HTTPS URL
    category: str  # Category: A, B, C, etc.
    base64_data: Optional[str] = None  # Base64 encoded file content (alternative to preview)


class ScanAndRecommendNetworkJSONRequest(BaseModel):
    """JSON request body for scan-and-recommend-network endpoint"""
    tobFiles: List[TOBFileData]
    total_members: Optional[int] = Field(None, description="Total number of members. If total_members == 1, product will be set to 'Maxwell' and claim_handler to 'MEDNET'")


def _create_upload_file_from_base64(base64_data: str, filename: str) -> UploadFile:
    """Create an UploadFile-like object from base64 data"""
    # Handle data URL format: data:application/pdf;base64,<base64_data>
    if base64_data.startswith('data:'):
        # Extract base64 part after comma
        base64_data = base64_data.split(',', 1)[1]
    
    # Validate base64 data is not empty
    if not base64_data or not base64_data.strip():
        raise HTTPException(
            status_code=400,
            detail=f"Empty base64 data for file '{filename}'"
        )
    
    # Decode base64
    try:
        file_bytes = base64.b64decode(base64_data, validate=True)
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid base64 data for file '{filename}': {str(e)}"
        )
    
    # Validate PDF header after decoding
    if not file_bytes.startswith(b'%PDF'):
        # Safely convert binary preview to hex for error message (avoid encoding issues)
        preview_hex = file_bytes[:20].hex() if len(file_bytes) >= 20 else file_bytes.hex()
        raise HTTPException(
            status_code=400,
            detail=f"Decoded file '{filename}' does not appear to be a valid PDF file. "
                   f"Expected PDF header '%PDF', got hex: {preview_hex}"
        )
    
    print(f"DEBUG: Successfully decoded base64 PDF: {filename} ({len(file_bytes)} bytes)")
    
    # Create a file-like object
    file_obj = io.BytesIO(file_bytes)
    
    # Create UploadFile
    upload_file = UploadFile(
        file=file_obj,
        filename=filename
    )
    
    return upload_file


async def _fetch_file_from_url(url: str, filename: str) -> UploadFile:
    """Fetch a file from HTTP/HTTPS URL and create an UploadFile"""
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(url)
            response.raise_for_status()
            
            # Get file content
            file_bytes = response.content
            
            # Validate that we got content
            if not file_bytes:
                raise HTTPException(
                    status_code=400,
                    detail=f"Empty file received from URL '{url}' for file '{filename}'"
                )
            
            # Validate PDF header (PDF files start with %PDF)
            if not file_bytes.startswith(b'%PDF'):
                # Safely convert binary preview to hex for error message (avoid encoding issues)
                preview_hex = file_bytes[:20].hex() if len(file_bytes) >= 20 else file_bytes.hex()
                raise HTTPException(
                    status_code=400,
                    detail=f"File fetched from URL '{url}' does not appear to be a valid PDF file. "
                           f"Expected PDF header '%PDF', got hex: {preview_hex}"
                )
            
            print(f"DEBUG: Successfully fetched PDF from URL: {url} ({len(file_bytes)} bytes)")
            
            # Create a file-like object
            file_obj = io.BytesIO(file_bytes)
            
            # Create UploadFile
            upload_file = UploadFile(
                file=file_obj,
                filename=filename
            )
            
            return upload_file
    except httpx.HTTPError as e:
        raise HTTPException(
            status_code=400,
            detail=f"Failed to fetch file from URL '{url}' for file '{filename}': {str(e)}"
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Error fetching file from URL '{url}' for file '{filename}': {str(e)}"
        )


async def _process_file_for_network_recommendation(file: UploadFile, db: Session) -> NetworkRecommendationResponse:
    """
    Process a single file and return network recommendation based on logo detection
    
    DEFAULT RULES:
    - When no logo is found or no product mapping is found → default to MAXMED
    """
    # Validate file
    if not file.filename.lower().endswith('.pdf'):
        raise HTTPException(
            status_code=400,
            detail="Only PDF files are supported for network recommendation"
        )
    
    filename_lower = file.filename.lower() if file.filename else ""
    is_maxwell_filename = "maxwell" in filename_lower or "max well" in filename_lower
    # Check filename for product indicators
    is_cigna_flex_filename = "cigna flex" in filename_lower or "cignaflex" in filename_lower
    is_maxflex_filename = "maxflex" in filename_lower or is_cigna_flex_filename
    is_bupa_filename = "bupa" in filename_lower
    is_allianz_filename = "allianz" in filename_lower
    
    temp_file_path = None
    try:
        # Read file content
        content = await file.read()
        
        # Validate PDF header
        if not content.startswith(b'%PDF'):
            preview_hex = content[:20].hex() if len(content) >= 20 else content.hex()
            raise HTTPException(
                status_code=400,
                detail=f"File '{file.filename}' does not appear to be a valid PDF file. "
                       f"Expected PDF header '%PDF', got hex: {preview_hex}"
            )
        
        # Create temporary file (required for PDF processing)
        with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf', mode='w+b') as temp_file:
            temp_file.write(content)
            temp_file.flush()
            temp_file_path = temp_file.name
        
        # Check if Textract is available
        textract_available = textract_parser.client is not None
        if not textract_available:
            # No Textract available - check filename for Maxwell, otherwise default to Maxmed
            if is_maxwell_filename:
                return NetworkRecommendationResponse(
                    recommended_network="Maxwell",
                    confidence="medium",
                    reason=f"Filename '{file.filename}' contains 'Maxwell' and AWS Textract not available. Recommended Maxwell network.",
                    company_name=None,
                    detected_type="individual",
                    detected_from=None,
                    extracted_text_preview=None
                )
            return NetworkRecommendationResponse(
                recommended_network="Maxmed",
                confidence="low",
                reason="AWS Textract not available. Defaulting to Maxmed network.",
                company_name=None,
                detected_type="unknown",
                detected_from=None,
                extracted_text_preview=None
            )
        
        # Extract images from PDF (first page only - logos are always on first page)
        images = []
        try:
            images = company_detector.extract_images_from_pdf(temp_file_path, max_images=2)
        except Exception as e:
            print(f"Warning: Could not extract images from PDF: {e}")
        
        # Detect company from logo using AWS Textract (PRIMARY METHOD)
        company_name_from_logo = None
        logo_detected = False
        
        if images:
            try:
                # Use AWS Textract for OCR to detect company name from logo
                company_name_from_logo = company_detector.detect_company_from_logo(
                    images, 
                    textract_client=textract_parser.client
                )
                if company_name_from_logo:
                    logo_detected = True
                    print(f"[SUCCESS] Detected company from logo: {company_name_from_logo}")
            except Exception as e:
                print(f"Warning: Could not detect company from logo: {e}")
        
        # Recommend network based on logo detection (PRIORITY)
        if logo_detected and company_name_from_logo:
            # Logo detected with company name -> recommend based on mapping
            recommendation = company_detector.recommend_network(
                company_name=company_name_from_logo,
                is_individual=False,
                text=""
            )
            recommendation["detected_from"] = "logo"
            recommendation["extracted_text_preview"] = None
            return NetworkRecommendationResponse(**recommendation)
        
        # FALLBACK: If no logo detected, check filename for Maxwell (individual policy indicator)
        if is_maxwell_filename:
            return NetworkRecommendationResponse(
                recommended_network="Maxwell",
                confidence="medium",
                reason=f"Filename '{file.filename}' contains 'Maxwell' indicating individual policy. No company logo detected. Recommended Maxwell network.",
                company_name=None,
                detected_type="individual",
                detected_from=None,
                extracted_text_preview=None
            )
        
        # Check filename for product indicators BEFORE LLM (filename is more reliable)
        if is_maxflex_filename or is_bupa_filename or is_allianz_filename:
            detected_product = "Maxflex"
            if is_bupa_filename:
                company_name = "Bupa"
            elif is_allianz_filename:
                company_name = "Allianz"
            elif is_cigna_flex_filename:
                company_name = "Cigna Flex"
            else:
                company_name = None
            print(f"DEBUG: Product '{detected_product}' detected from filename '{file.filename}'")
            return NetworkRecommendationResponse(
                recommended_network=detected_product,
                confidence="high",
                reason=f"Product '{detected_product}' detected from filename '{file.filename}'",
                company_name=company_name,
                detected_type="company",
                detected_from="filename"
            )
        
        # FALLBACK: Use LLM to detect product from PDF text if logo detection failed
        try:
            # Extract text from first page for LLM analysis
            import fitz
            pdf_doc = fitz.open(temp_file_path)
            if len(pdf_doc) > 0:
                first_page_text = pdf_doc[0].get_text()
                pdf_doc.close()
                
                # Use LLM to detect product from text
                llm_product_result = _detect_product_with_llm(first_page_text)
                if llm_product_result:
                    print(f"DEBUG: LLM detected product: {llm_product_result}")
                    return NetworkRecommendationResponse(
                        recommended_network=llm_product_result.get('product', 'Maxmed'),
                        confidence=llm_product_result.get('confidence', 'medium'),
                        reason=llm_product_result.get('reason', 'Product detected via LLM text analysis'),
                        company_name=llm_product_result.get('company_name'),
                        detected_type=llm_product_result.get('detected_type', 'company'),
                        detected_from="llm_text"
                    )
        except Exception as e:
            print(f"DEBUG: LLM product detection failed: {e}. Falling back to default.")
        
        # DEFAULT RULE: When no logo is found or no product mapping is found → default to MAXMED
        # DEFAULT: No logo found, no filename indicator, and LLM failed -> default to Maxmed
        return NetworkRecommendationResponse(
            recommended_network="Maxmed",
            confidence="medium",
            reason="No logo detected in PDF or no company name found in logo. Defaulting to Maxmed network.",
            company_name=None,
            detected_type="unknown",
            detected_from=None,
            extracted_text_preview=None
        )
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to process TOB file: {str(e)}"
        )
    finally:
        # Clean up temporary file
        if temp_file_path and os.path.exists(temp_file_path):
            try:
                os.unlink(temp_file_path)
            except Exception as e:
                print(f"Warning: Could not delete temporary file: {e}")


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


@router.post("/scan-and-recommend-network", response_model=NetworkRecommendationWrapperResponse)
async def scan_tob_and_recommend_network(
    request: Request,
    file: Optional[UploadFile] = File(None, description="TOB document file (PDF) - for multipart/form-data requests"),
    category: Optional[str] = Form(None, description="Category (A, B, etc.) - optional, for multipart/form-data requests"),
    db: Session = Depends(get_db)
):
    """
    Upload a TOB file, scan for company logo ONLY, then recommend network
    
    **Supports both JSON and multipart/form-data requests**
    
    **For JSON requests:**
    - Send JSON body with structure: {"tobFiles": [{"path": "file.pdf", "preview": "data:application/pdf;base64,...", "category": "A"}]}
    - Always processes the FIRST file (index 0) from the tobFiles array
    - The 'preview' field should be a data URL (data:application/pdf;base64,...) or use 'base64_data' field
    - Blob URLs are not supported - convert to base64 data URL first
    
    **For multipart/form-data requests:**
    - Send file as multipart/form-data with 'file' field
    
    **Focus: Logo Detection Only**
    This endpoint focuses ONLY on logo detection. Text-based company detection is ignored.
    
    This endpoint:
    1. Extracts images/logos from PDF
    2. Uses OCR to detect company name from logo images ONLY
    3. Recommends network based on detected company name from logo:
       - Maxflex: Bupa, Allianz, Cigna flex
       - Maxmed: HanseMerkur, ADNIC, Orient, Sukoon, Daman, Takaful Emarat, Nextcare, or any other name
       - Maxglobal: Cigna Smarcare, April international
       - Maxwell: Individual policies
       - Maxmed: If no logo found OR no company detected from logo (default)
    
    **Important:** 
    - If logo is found and company name detected → recommend based on mapping
    - If no logo found OR no company detected from logo → default to Maxmed
    - Text extraction is only used for individual policy detection (if logo detected)
    - **Always processes the first file (index 0) from tobFiles array, regardless of how many files are provided**
    
    **Returns:**
    - recommended_network: Recommended network name
    - confidence: Confidence level (high/medium/low)
    - reason: Explanation for the recommendation
    - company_name: Detected company name from logo (if found)
    - detected_type: Type detected (company/individual/unknown)
    - detected_from: "logo" if detected from logo, null if no logo detected
    """
    # Detect content type and handle JSON vs multipart/form-data
    content_type = request.headers.get("content-type", "").lower()
    
    if "application/json" in content_type:
        # Handle JSON request
        try:
            body = await request.json()
        except json.JSONDecodeError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid JSON format: {str(e)}. Please check your JSON syntax."
            )
        except Exception as e:
            raise HTTPException(
                status_code=400,
                detail=f"Error reading request body: {str(e)}"
            )
        
        # Validate request structure
        if not isinstance(body, dict):
            raise HTTPException(
                status_code=400,
                detail=f"Request body must be a JSON object. Got: {type(body).__name__}"
            )
        
        if "tobFiles" not in body:
            raise HTTPException(
                status_code=400,
                detail="Missing 'tobFiles' field in request body. Expected: {'tobFiles': [{'path': 'file.pdf', 'preview': '...', 'category': 'A'}]}"
            )
        
        try:
            json_request = ScanAndRecommendNetworkJSONRequest(**body)
        except Exception as e:
            error_msg = str(e)
            raise HTTPException(
                status_code=400,
                detail=f"Invalid request structure: {error_msg}. Expected format: {{'tobFiles': [{{'path': 'file.pdf', 'preview': 'data:...' or 'http://...', 'category': 'A'}}]}}"
            )
        
        # Validate that tobFiles array is not empty
        if not json_request.tobFiles:
            raise HTTPException(
                status_code=400,
                detail="'tobFiles' array cannot be empty. At least one file is required."
            )
        
        # Always use the FIRST file (index 0) regardless of how many files are provided
        first_file_data = json_request.tobFiles[0]
        filename = first_file_data.path
        
        # Validate PDF extension
        if not filename.lower().endswith('.pdf'):
            raise HTTPException(
                status_code=400,
                detail=f"Only PDF files are accepted. File '{filename}' is not a PDF."
            )
        
        # Get file data from base64_data, preview (data URL), or preview (HTTP URL)
        upload_file = None
        
        if first_file_data.base64_data:
            # Direct base64 data
            print(f"DEBUG: Using base64_data field for file '{filename}'")
            upload_file = _create_upload_file_from_base64(first_file_data.base64_data, filename)
        elif first_file_data.preview:
            if first_file_data.preview.startswith('data:'):
                # Base64 data URL
                preview_length = len(first_file_data.preview)
                print(f"DEBUG: Using preview field (data URL) for file '{filename}' (length: {preview_length} chars)")
                upload_file = _create_upload_file_from_base64(first_file_data.preview, filename)
            elif first_file_data.preview.startswith('http://') or first_file_data.preview.startswith('https://'):
                # HTTP/HTTPS URL - fetch the file
                upload_file = await _fetch_file_from_url(first_file_data.preview, filename)
            elif first_file_data.preview.startswith('blob:'):
                # Blob URL - attempt to fetch (will likely fail, but handle gracefully)
                try:
                    # Try to fetch blob URL (this will likely fail as blob URLs are browser-only)
                    upload_file = await _fetch_file_from_url(first_file_data.preview, filename)
                except HTTPException as e:
                    # If fetch fails, provide helpful error message
                    raise HTTPException(
                        status_code=400,
                        detail=f"Blob URLs (blob:...) cannot be accessed from backend server. "
                               f"For file '{filename}', please convert the blob URL to a base64 data URL on the frontend before sending. "
                               f"\n\nFrontend conversion code:\n"
                               f"```javascript\n"
                               f"const response = await fetch('{first_file_data.preview}');\n"
                               f"const blob = await response.blob();\n"
                               f"const reader = new FileReader();\n"
                               f"reader.readAsDataURL(blob);\n"
                               f"reader.onload = () => {{\n"
                               f"    const base64DataUrl = reader.result; // Use this in 'preview' field\n"
                               f"}};\n"
                               f"```\n"
                               f"\nOr use the 'base64_data' field directly with base64 string (without 'data:' prefix)."
                    )
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid preview URL for file '{filename}'. Must be HTTP/HTTPS URL, data URL, or base64_data field."
                )
        else:
            raise HTTPException(
                status_code=400,
                detail=f"File '{filename}' must have either 'base64_data' or 'preview' (HTTP URL or data URL) field"
            )
        
        # Process the first file
        result = await _process_file_for_network_recommendation(upload_file, db)
        return NetworkRecommendationWrapperResponse(data=result)
    
    # Handle multipart/form-data (original implementation for backward compatibility)
    if not file:
        raise HTTPException(
            status_code=400,
            detail="No file provided. For multipart/form-data, use 'file' field. For JSON, send JSON body with 'tobFiles' array."
        )
    
    # Log category if provided (for debugging, but not used in processing)
    if category:
        print(f"DEBUG: Received category '{category}' in multipart/form-data (not used in processing)")
    
    # Process the file (category is ignored - always processes the file regardless of category)
    result = await _process_file_for_network_recommendation(file, db)
    return NetworkRecommendationWrapperResponse(data=result)


class NetworkDetectionResponse(BaseModel):
    """Response model for network detection from TOB PDF"""
    detected_network: str
    local_network: Optional[str] = None  # Local network tier (e.g., Gold, Platinum, CN, GN, etc.)
    source: str  # "llm" if found via LLM, "pdf" if found via regex, "default" if defaulted
    product: str
    allowed_networks: List[str]
    reason: str


class NetworkDetectionWrapperResponse(BaseModel):
    """Wrapper response model for network detection with data key"""
    data: NetworkDetectionResponse


class CombinedTOBAnalysisResponse(BaseModel):
    """Response model for combined TOB analysis (product + claim handler + local network)"""
    product: str  # Product name (Maxflex, Maxmed, Maxglobal, Maxwell)
    product_id: Optional[int] = None  # Product ID from database
    claim_handler: str  # Claim handler (NAS, NEURON, MEDNET, MAXNET) - this is detected_network
    claim_handler_id: Optional[int] = None  # Claim handler (network) ID from database
    local_network: Optional[str] = None  # Local network tier (Gold, Silver, Platinum, CN, GN, RN, etc.)
    source: str  # "pdf" if found in PDF, "default" if defaulted
    allowed_networks: List[str]  # List of allowed networks for this product
    reason: str  # Explanation for the detection
    company_name: Optional[str] = None  # Detected company name from logo (if found)
    detected_type: str  # Type detected (company/individual/unknown)
    detected_from: Optional[str] = None  # "logo" if detected from logo, null if no logo detected


class CombinedTOBAnalysisWrapperResponse(BaseModel):
    """Wrapper response model for combined TOB analysis with data key"""
    data: CombinedTOBAnalysisResponse

class CombinedTOBAnalysisWithCategoryResponse(CombinedTOBAnalysisResponse):
    """Response model for combined TOB analysis with category"""
    category: str  # Category: A, B, C, etc.
    filename: str  # Original filename

class MultipleTOBAnalysisResponse(BaseModel):
    """Response model for multiple TOB analysis results"""
    results: List[CombinedTOBAnalysisWithCategoryResponse]  # Results for each TOB file
    results_by_category: Dict[str, CombinedTOBAnalysisWithCategoryResponse]  # Results organized by category (A, B, C, etc.)

class MultipleTOBAnalysisWrapperResponse(BaseModel):
    """Wrapper response model for multiple TOB analysis with data key"""
    data: MultipleTOBAnalysisResponse


def _extract_text_from_first_two_pages(file_path: str) -> str:
    """
    Extract text from first few pages of PDF (increased to 10 pages for LLM analysis)
    Network information can be on various pages in TOB documents
    """
    try:
        import fitz  # PyMuPDF
    except ImportError:
        raise HTTPException(
            status_code=500,
            detail="PyMuPDF is required for PDF text extraction. Please install PyMuPDF."
        )
    
    try:
        pdf_doc = fitz.open(file_path)
        total_pages = len(pdf_doc)
        
        if total_pages == 0:
            pdf_doc.close()
            return ""
        
        # Extract text from first 10 pages (increased for better LLM analysis)
        text_parts = []
        pages_to_extract = min(10, total_pages)
        
        for page_num in range(pages_to_extract):
            page = pdf_doc[page_num]
            page_text = page.get_text()
            if page_text.strip():
                text_parts.append(page_text)
        
        pdf_doc.close()
        return "\n\n".join(text_parts)
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to extract text from PDF: {str(e)}"
        )


def _extract_network_info_with_llm(text: str, allowed_networks: List[str], all_local_networks: List[str]) -> Optional[Dict[str, str]]:
    """
    Use LLM to extract claim handler and local network from PDF text
    Returns dict with 'claim_handler' and 'local_network' keys, or None if LLM is not available
    """
    try:
        from app.config import settings
        
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        llm_enabled = getattr(settings, 'LLM_ENABLED', True)
        
        if not llm_enabled or llm_provider == 'none':
            return None
        
        # Build prompt for LLM
        prompt = f"""You are an expert at analyzing health insurance TOB (Table of Benefits) documents.

Extract the following information from the TOB text below:

1. **Claim Handler** (also called Claim Administrator, TPA, or Network Administrator):
   - Must be one of: NAS, NEURON, MEDNET, MAXNET
   - Look for phrases like "Claim Administrator", "Claims Administrator", "TPA", "Network Administrator", "Administered by"
   - Also check for network names like "NAS General", "CLASSIC NAS", "NAS Network", "NEURON Network", "MEDNET Network"
   - Return the exact value: NAS, NEURON, MEDNET, or MAXNET (all uppercase)

2. **Local Network** (also called Network Tier, Plan Tier, Network Level, Plan Type, or Network Name):
   - **CRITICAL**: This is the MOST IMPORTANT field. You MUST extract the network tier name from the document.
   - **Look for these patterns systematically**:
     * "Network: [tier name]" - e.g., "Network: Royal", "Network: Gold", "Network: Silver"
     * "Network Within UAE: [tier name]" - e.g., "Network Within UAE: Royal"
     * "Network (Allowing direct billing...): Network Within UAE: [tier name]"
     * "Tier: [tier name]", "Plan Type: [tier name]", "Level: [tier name]", "Network Tier: [tier name]"
     * Values in parentheses like "(GN)", "(CN)", "(RN)", "(SRN)" - these are network codes
     * Plan names that include tier names - e.g., "Enhanced Gold Plan" contains "Gold"
   
   - **Common tier values to look for**: Gold, Silver, Platinum, Diamond, Emerald, Green, Ruby, Pearl, Amber, Bronze, Blue, Jade, Royal, Comprehensive, General, Classic, Premium, Standard, Basic, Exclusive
   - **Network codes**: GN, CN, RN, SRN, GN+, RN1, RN2, RN3, N1, N2, N3, N4
   
   - **CRITICAL - Cigna/SmartCare Plans**: Look for "Cigna Open 1", "Cigna Open 2", or "Cigna Open 3" - these are network tiers
   - **Look for "INSIDE THE UAE Network" section** - it lists the network tiers like "Cigna Open 1 - * Cigna Open 2 - * Cigna Open 3 -"
   
   - **Extraction Rules**:
     * Extract the PRIMARY/MAIN network tier for the plan (if multiple tiers mentioned, use the one for "Within UAE" or the main plan tier)
     * Extract EXACTLY as written - preserve case, spacing, punctuation
     * If you see "Network Within UAE: Royal", extract "Royal"
     * If you see "Network: Gold", extract "Gold"
     * If you see "(CN)" near network information, extract "CN"
     * Check ALL sections: plan summaries, benefit tables, network sections, plan comparison sections, headers, footers
   
   - **IMPORTANT**: Do NOT return null unless you are absolutely certain there is NO network tier information anywhere in the document.
   - Return the exact value as it appears in the document (case-sensitive, preserve spacing and punctuation)

**Allowed Claim Handlers for this product:** {', '.join(allowed_networks)}

**Available Local Networks in database (for reference):** {', '.join(all_local_networks[:20])}...

**TOB Text (first 10 pages):**
{text[:12000]}

**CRITICAL EXTRACTION INSTRUCTIONS - EXTRACT EXACT VALUES:**

1. **Read through ALL text systematically** - including tables, headers, footers, benefit sections, network sections, plan details

2. **For Cigna/SmartCare plans (SPECIFIC PATTERNS TO LOOK FOR):**
   - Search for section: "INSIDE THE UAE Network" - it will list network tiers like "Cigna Open 1 - * Cigna Open 2 - * Cigna Open 3 -"
   - Look for: "Cigna Open 1", "Cigna Open 2", "Cigna Open 3" - extract the EXACT one mentioned for the plan
   - If you see "Plan 3" or "Plan SmartCare by Cigna Plan 3", find which "Cigna Open" tier it corresponds to
   - Check "Network Co-insurance" section - it shows which tier applies (e.g., "Cigna Open 3 - Nil" means Plan 3 uses "Cigna Open 3")
   - **Extract EXACTLY**: If you see "Cigna Open 3", return "Cigna Open 3" (NOT "Open 3", NOT "3", NOT "Cigna Open3", NOT "cigna open 3" - preserve exact case and spacing)

3. **For other providers (MOST COMMON CASE):**
   - **Systematically search for network tier information**:
     * Look for "Network:" or "Network Within UAE:" followed by a tier name (Royal, Gold, Silver, etc.)
     * Look for tier names in plan names (e.g., "Enhanced Gold Plan" → extract "Gold")
     * Look for tier names in benefit sections or coverage descriptions
     * Look for network codes in parentheses: "(GN)", "(CN)", "(RN)", "(N1)", etc.
     * Check table headers, plan comparison sections, network sections
   - **Common patterns to find**:
     * "Network: [tier]" - extract [tier]
     * "Network Within UAE: [tier]" - extract [tier]
     * "Plan Type: [tier]" - extract [tier]
     * "[tier] Network" - extract [tier]
     * "Network Tier: [tier]" - extract [tier]
   - Extract the EXACT value as written - preserve case and spacing

4. **Extraction Rules:**
   - Extract the PRIMARY/MAIN network tier for the plan (if multiple tiers mentioned)
   - Preserve exact case, spacing, punctuation (e.g., "Cigna Open 3" not "cigna open 3")
   - If you see "Plan 3" with "Cigna Open 3" mentioned, extract "Cigna Open 3"
   - Be precise - extract exactly what you see, don't normalize or abbreviate

5. **Do NOT return null** unless you are absolutely certain there is NO network tier information anywhere in the document.

**Remember: Accuracy is critical - extract the EXACT network tier name as it appears in the document. Preserve case, spacing, and punctuation exactly.**

Return a JSON object with this exact structure:
{{
    "claim_handler": "NAS" or "NEURON" or "MEDNET" or "MAXNET" or null,
    "local_network": "Cigna Open 3" or "Gold" or "GN" or "Silver" etc. or null,
    "confidence": "high" or "medium" or "low",
    "reason": "Brief explanation of how you found these values, including the exact text you extracted"
}}

**CRITICAL FOR LOCAL_NETWORK:**
- Extract the EXACT value as it appears (e.g., "Cigna Open 3" not "Open 3" or "3")
- Preserve case, spacing, punctuation exactly
- If you see "Plan 3" with "Cigna Open 3", extract "Cigna Open 3"
- Only return null if you are absolutely certain there is NO network tier information in the document

Be precise and extract exactly what you see in the document."""

        # Call LLM
        if llm_provider == 'openai':
            result = _call_openai_llm(prompt)
        elif llm_provider == 'anthropic':
            result = _call_anthropic_llm(prompt)
        else:
            return None
        
        # Validate and normalize result
        claim_handler = result.get('claim_handler')
        local_network = result.get('local_network')
        
        # Validate claim handler is in allowed list
        if claim_handler:
            claim_handler = claim_handler.upper().strip()
            if claim_handler not in allowed_networks:
                print(f"DEBUG: LLM found '{claim_handler}' but it's not in allowed networks {allowed_networks}. Ignoring.")
                claim_handler = None
        
        # Normalize local network and validate against database
        if local_network:
            local_network = local_network.strip()
            local_network_normalized = local_network.upper()
            matched = False
            
            # Try to match against database values (case-insensitive)
            for db_local_network in all_local_networks:
                if db_local_network and db_local_network.upper().strip() == local_network_normalized:
                    local_network = db_local_network  # Use exact database value
                    matched = True
                    print(f"DEBUG: LLM found local_network '{local_network}' - matched in database")
                    break
            
            # Also try partial/fuzzy matching (e.g., "Super Restricted" might match "NAS Super Restricted (SRN) Network")
            if not matched:
                local_network_lower = local_network.lower()
                for db_local_network in all_local_networks:
                    if db_local_network:
                        db_value_lower = db_local_network.lower()
                        # Check if LLM value is contained in database value or vice versa
                        if local_network_lower in db_value_lower or db_value_lower in local_network_lower:
                            # Check if it's a meaningful match (not just a word match)
                            # For example, "Super Restricted" should match "NAS Super Restricted (SRN) Network"
                            if len(local_network_lower.split()) > 1 or len(db_value_lower.split()) > 1:
                                local_network = db_local_network
                                print(f"DEBUG: LLM found local_network '{local_network}' - matched via partial match in database")
                                matched = True
                                break
            
            if not matched:
                # LLM-extracted value not in database - preserve it for mapping check later
                print(f"DEBUG: LLM found local_network '{local_network}' but it's not in database. Will check mapping before defaulting to 'Gold'.")
                # Keep the value so we can check mapping later (don't set to None yet)
        
        # Always return result if claim_handler is found, even if local_network is null
        # This allows us to use LLM for claim_handler while falling back to regex for local_network
        if claim_handler:
            print(f"DEBUG: LLM extraction result - claim_handler: {claim_handler}, local_network: {local_network}, confidence: {result.get('confidence')}, reason: {result.get('reason')}")
            if not local_network:
                print(f"DEBUG: LLM found claim_handler but local_network is null. Will fall back to regex extraction for local_network.")
            return {
                'claim_handler': claim_handler,
                'local_network': local_network,  # Can be None
                'confidence': result.get('confidence', 'medium'),
                'reason': result.get('reason', '')
            }
        
        # If only local_network found (no claim_handler), still return it
        if local_network:
            print(f"DEBUG: LLM extraction result - claim_handler: {claim_handler}, local_network: {local_network}, confidence: {result.get('confidence')}, reason: {result.get('reason')}")
            return {
                'claim_handler': claim_handler,  # Can be None
                'local_network': local_network,
                'confidence': result.get('confidence', 'medium'),
                'reason': result.get('reason', '')
            }
        
        print(f"DEBUG: LLM extraction returned no results. Raw result: {result}")
        return None
        
    except Exception as e:
        print(f"DEBUG: LLM extraction failed: {e}. Falling back to regex-based extraction.")
        return None


def _detect_product_with_llm(text: str) -> Optional[Dict[str, str]]:
    """
    Use LLM to detect product (Maxflex, Maxmed, Maxglobal, Maxwell) from PDF text
    Returns dict with 'product', 'company_name', 'confidence', 'reason', 'detected_type', or None if LLM is not available
    """
    try:
        from app.config import settings
        
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        llm_enabled = getattr(settings, 'LLM_ENABLED', True)
        
        if not llm_enabled or llm_provider == 'none':
            return None
        
        # Build prompt for LLM
        prompt = f"""You are an expert at analyzing health insurance TOB (Table of Benefits) documents.

Analyze the PDF text below and determine which MaxHealth product this TOB belongs to:

**Product Categories:**
1. **Maxflex**: ONLY if text explicitly mentions "Bupa", "Allianz", or "Cigna Flex" (not SmartCare)
2. **Maxglobal**: ONLY if text explicitly contains "SmartCare", "Smart Care", "Cigna Smarcare", "Cigna SmartCare", "SmartCare by Cigna", or "April International"
3. **Maxmed**: For HanseMerkur, ADNIC, Orient, Sukoon, Daman, Takaful Emarat, Nextcare, or ANY OTHER insurance company (DEFAULT if no specific match)
4. **Maxwell**: ONLY if text explicitly indicates individual/personal policies (not company group policies)

**CRITICAL RULES:**
- **Maxglobal**: You MUST see one of these exact keywords: "SmartCare", "Smart Care", "Cigna Smarcare", "Cigna SmartCare", "SmartCare by Cigna", or "April International". If you don't see these keywords, it CANNOT be Maxglobal.
- **Maxflex**: You MUST see "Bupa", "Allianz", or "Cigna Flex" explicitly. "Cigna" alone is NOT enough for Maxflex.
- **Default**: If text doesn't match any specific product keywords, return **Maxmed** (this is the default for all insurance companies).
- Do NOT infer or guess. Only use explicit keywords found in the text.

**PDF Text (first page):**
{text[:4000]}

Return a JSON object with this exact structure:
{{
    "product": "Maxflex" or "Maxmed" or "Maxglobal" or "Maxwell",
    "company_name": "Name of the insurance company found (e.g., 'Cigna', 'Bupa', 'ADNIC')",
    "confidence": "high" or "medium" or "low",
    "reason": "Brief explanation of how you determined the product, including the exact keywords found",
    "detected_type": "company" or "individual"
}}

Be precise and ONLY use explicit keywords. If you don't see "SmartCare" or "Smart Care" keywords, return Maxmed."""

        # Call LLM
        if llm_provider == 'openai':
            result = _call_openai_llm(prompt)
        elif llm_provider == 'anthropic':
            result = _call_anthropic_llm(prompt)
        else:
            return None
        
        # Validate and normalize result
        product = result.get('product')
        if product:
            product = product.strip()
            # Normalize product name
            product_lower = product.lower()
            if 'maxflex' in product_lower:
                product = 'Maxflex'
            elif 'maxglobal' in product_lower:
                # CRITICAL: Only map to Maxglobal if text actually contains SmartCare/Cigna Smarcare keywords
                text_lower = text.lower()
                maxglobal_keywords = ['smartcare', 'smart care', 'cigna smarcare', 'cigna smartcare', 'april international']
                has_maxglobal_keyword = any(keyword in text_lower for keyword in maxglobal_keywords)
                
                if not has_maxglobal_keyword:
                    # Text doesn't contain Maxglobal keywords, default to Maxmed
                    print(f"DEBUG: LLM suggested Maxglobal but text doesn't contain SmartCare/Cigna Smarcare keywords. Text: '{text[:200]}...' Defaulting to Maxmed.")
                    product = 'Maxmed'
                    # Update reason to reflect the override
                    original_reason = result.get('reason', '')
                    result['reason'] = f"LLM suggested Maxglobal but no SmartCare/Cigna Smarcare keywords found in text. {original_reason} Defaulting to Maxmed."
                    result['confidence'] = 'low'
                else:
                    print(f"DEBUG: LLM suggested Maxglobal and text contains SmartCare keywords. Confirming Maxglobal.")
            elif 'maxwell' in product_lower:
                product = 'Maxwell'
            elif 'maxmed' in product_lower:
                product = 'Maxmed'
            else:
                # Default to Maxmed if unrecognized
                product = 'Maxmed'
                print(f"DEBUG: LLM returned unrecognized product '{result.get('product')}', defaulting to Maxmed")
        
        if product:
            print(f"DEBUG: LLM product detection result - product: {product}, company_name: {result.get('company_name')}, confidence: {result.get('confidence')}, reason: {result.get('reason')}")
            return {
                'product': product,
                'company_name': result.get('company_name'),
                'confidence': result.get('confidence', 'medium'),
                'reason': result.get('reason', ''),
                'detected_type': result.get('detected_type', 'company')
            }
        
        return None
        
    except Exception as e:
        print(f"DEBUG: LLM product detection failed: {e}. Falling back to default.")
        return None


def _call_openai_llm(prompt: str) -> Dict[str, Any]:
    """Call OpenAI LLM for network extraction"""
    try:
        import openai
        from app.config import settings
        
        api_key = getattr(settings, 'OPENAI_API_KEY', None)
        if not api_key:
            raise ValueError("OPENAI_API_KEY not set")
        
        # Initialize with httpx client to avoid proxy issues (same pattern as other services)
        try:
            import httpx
            http_client = httpx.Client()
            client = openai.OpenAI(api_key=api_key, http_client=http_client)
        except ImportError:
            # Fallback to normal initialization if httpx not available
            try:
                client = openai.OpenAI(api_key=api_key)
            except TypeError:
                # If proxy error occurs, try with explicit http_client creation
                import httpx
                http_client = httpx.Client()
                client = openai.OpenAI(api_key=api_key, http_client=http_client)
        
        model = getattr(settings, 'OPENAI_MODEL', 'gpt-3.5-turbo')
        
        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": "You are an expert at extracting structured information from health insurance documents. Always return valid JSON."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.1,  # Low temperature for accurate extraction
            response_format={"type": "json_object"},
            max_tokens=800  # Increased to allow more detailed reasoning
        )
        
        result = json.loads(response.choices[0].message.content)
        return result
    except Exception as e:
        raise ValueError(f"OpenAI API call failed: {str(e)}")


def _call_anthropic_llm(prompt: str) -> Dict[str, Any]:
    """Call Anthropic Claude LLM for network extraction"""
    try:
        import anthropic
        from app.config import settings
        
        api_key = getattr(settings, 'ANTHROPIC_API_KEY', None)
        if not api_key:
            raise ValueError("ANTHROPIC_API_KEY not set")
        
        client = anthropic.Anthropic(api_key=api_key)
        model = getattr(settings, 'ANTHROPIC_MODEL', 'claude-3-opus-20240229')
        
        response = client.messages.create(
            model=model,
            max_tokens=800,  # Increased to allow more detailed reasoning
            temperature=0.1,
            messages=[
                {"role": "user", "content": prompt}
            ]
        )
        
        content = response.content[0].text
        # Extract JSON from response
        json_match = re.search(r'\{.*\}', content, re.DOTALL)
        if json_match:
            result = json.loads(json_match.group())
        else:
            result = json.loads(content)
        
        return result
    except Exception as e:
        raise ValueError(f"Anthropic API call failed: {str(e)}")


def _search_networks_in_text(text: str) -> Optional[str]:
    """Search for network names in text (case-insensitive)"""
    # Normalize text to uppercase for matching
    text_upper = text.upper()
    
    # Network names to search for (in order of priority)
    networks = ["NAS", "NEURON", "MEDNET", "MAXNET"]
    
    # Search for each network name
    for network in networks:
        # Use word boundary to avoid partial matches
        pattern = r'\b' + re.escape(network.upper()) + r'\b'
        if re.search(pattern, text_upper):
            return network
    
    return None


def _get_allowed_networks_for_product(product: str) -> List[str]:
    """Get allowed networks for a given product"""
    product_lower = product.lower().strip()
    
    if product_lower == "maxflex":
        return ["NAS", "NEURON", "MEDNET"]
    elif product_lower == "maxmed":
        return ["NAS", "NEURON", "MEDNET"]
    elif product_lower == "maxglobal":
        return ["NEURON", "MEDNET"]
    elif product_lower == "maxwell":
        return ["MEDNET"]
    else:
        # Any other product defaults to MEDNET
        return ["MEDNET"]


async def _process_file_for_network_detection(
    file: UploadFile,
    product: str,
    allowed_networks: List[str],
    sql_server_db: Session
) -> NetworkDetectionResponse:
    """
    Process a single file and return network detection result
    
    DEFAULT RULES:
    - When no claim handler is found or unknown → default to MEDNET
    - When no local network found in PDF or unknown → default to Gold
    """
    # Validate file is PDF
    if not file.filename or not file.filename.lower().endswith('.pdf'):
        raise HTTPException(
            status_code=400,
            detail="Only PDF files are supported"
        )
    
    # Normalize product name
    product_normalized = product.strip()
    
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
        
        # Validate PDF is text-based (not image-based)
        is_valid, error_message = validate_pdf_for_textract(temp_file_path)
        if not is_valid:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid PDF file: {error_message}"
            )
        
        # Extract text from first 10 pages (function name is misleading - it extracts 10 pages for LLM analysis)
        extracted_text = _extract_text_from_first_two_pages(temp_file_path)
        
        # Get all possible local network values from database
        from app.services.product_service import ProductService
        all_local_networks = ProductService.get_all_local_networks(sql_server_db, include_archived=False)
        print(f"DEBUG: Found {len(all_local_networks)} distinct local networks in database: {all_local_networks[:10]}...")  # Show first 10
        
        # Try LLM extraction first (more accurate)
        llm_result = None
        try:
            llm_result = _extract_network_info_with_llm(extracted_text, allowed_networks, all_local_networks)
            if llm_result and (llm_result.get('claim_handler') or llm_result.get('local_network')):
                print(f"DEBUG: Using LLM extraction results: {llm_result}")
        except Exception as e:
            print(f"DEBUG: LLM extraction not available or failed: {e}. Using regex-based extraction.")
        
        # If LLM found claim handler, validate it exists in PDF text before using it
        # DEFAULT RULE: When no claim handler is found or unknown → default to MEDNET
        detected_network = None
        if llm_result and llm_result.get('claim_handler'):
            llm_claim_handler = llm_result.get('claim_handler')
            # Validate that the claim handler actually appears in the PDF text
            # Check for case-insensitive match of claim handler name in extracted text
            extracted_text_lower = extracted_text.lower()
            claim_handler_lower = llm_claim_handler.lower()
            
            # Check if claim handler name appears in text
            # Also check for common variations (e.g., "NAS" might appear as "N.A.S." or "N A S")
            claim_handler_variations = [
                claim_handler_lower,
                claim_handler_lower.replace(" ", ""),
                claim_handler_lower.replace(" ", "."),
                claim_handler_lower.replace(" ", "-"),
            ]
            
            found_in_text = any(variation in extracted_text_lower for variation in claim_handler_variations)
            
            if found_in_text:
                detected_network = llm_claim_handler
                print(f"DEBUG: Claim handler '{llm_claim_handler}' from LLM validated in PDF text.")
            else:
                # LLM suggested claim handler but it's not actually in the PDF - default to MEDNET
                print(f"DEBUG: LLM suggested claim handler '{llm_claim_handler}' but it's not found in PDF text. Defaulting to MEDNET.")
                detected_network = None  # Will trigger default to MEDNET
        
        # Extract local_network from PDF text
        # First, try to use LLM result if available
        local_network = None
        original_llm_local_network = None  # Preserve original LLM value
        original_detected_local_network = None  # Preserve any detected value (LLM or regex) for mapping checks
        if llm_result and llm_result.get('local_network'):
            original_llm_local_network = llm_result.get('local_network')
            local_network = original_llm_local_network
            original_detected_local_network = original_llm_local_network  # Preserve for mapping
            print(f"DEBUG: Local network from LLM: {local_network}")
        
        # If LLM didn't find local_network, fall back to regex-based extraction
        if not local_network:
            extracted_text_lower = extracted_text.lower()
        
        # Track original detected value from regex (before database matching)
        original_regex_detected_value = None
        
        # First, try to extract from common patterns like "(GN)", "(CN)", "GN", "CN" in parentheses
        # This handles cases like "CLASSIC NAS General (GN)" - extract "(GN)" first
        # Prioritize matches near "Network" keyword or common network codes
        parentheses_pattern = r'\(([A-Z0-9+\-]+)\)'
        parentheses_matches = re.findall(parentheses_pattern, extracted_text, re.IGNORECASE)
        
        # Common network tier codes (prioritize these)
        common_network_codes = ['GN', 'CN', 'RN', 'SRN', 'GN+', 'RN1', 'RN2', 'RN3', 'N1', 'N2', 'N3', 'N4']
        
        # PRIORITY 1: Check for parentheses near "Network" keyword first (highest priority)
        # This handles "Network\n\nCLASSIC NAS General (GN)" - extract "(GN)"
        # Allow newlines and whitespace between "Network" and parentheses (within reasonable distance)
        network_section_pattern = r'Network\s+(?:[^\n]|\n)*?\(([A-Z0-9+\-]+)\)'
        network_section_match = re.search(network_section_pattern, extracted_text, re.IGNORECASE)
        if network_section_match:
            match_normalized = network_section_match.group(1).strip().upper()
            # Check if it's a common network code OR if it's in database
            if match_normalized in common_network_codes:
                # Check database for exact match
                for db_local_network in all_local_networks:
                    if db_local_network and db_local_network.upper().strip() == match_normalized:
                        local_network = db_local_network
                        print(f"DEBUG: Matched local_network '{local_network}' from parentheses near 'Network' keyword (common code)")
                        break
                # If not in database but is a common code, use it anyway (normalized)
                if not local_network:
                    local_network = match_normalized
                    original_regex_detected_value = match_normalized  # Preserve for mapping
                    print(f"DEBUG: Matched local_network '{local_network}' from parentheses near 'Network' keyword (common code, not in DB)")
            else:
                # Not a common code, check database
                for db_local_network in all_local_networks:
                    if db_local_network and db_local_network.upper().strip() == match_normalized:
                        local_network = db_local_network
                        print(f"DEBUG: Matched local_network '{local_network}' from parentheses near 'Network' keyword")
                        break
        
        # PRIORITY 2: If not found near Network, check for common network codes in any parentheses
        if not local_network and parentheses_matches:
            for match in parentheses_matches:
                match_normalized = match.strip().upper()
                if match_normalized in common_network_codes:
                    # Check if it's in database
                    for db_local_network in all_local_networks:
                        if db_local_network and db_local_network.upper().strip() == match_normalized:
                            local_network = db_local_network
                            print(f"DEBUG: Matched local_network '{local_network}' from parentheses pattern '(GN)' etc. (common code)")
                            break
                    # If not in database but is a common code, use it anyway
                    if not local_network:
                        local_network = match_normalized
                        original_regex_detected_value = match_normalized  # Preserve for mapping
                        print(f"DEBUG: Matched local_network '{local_network}' from parentheses pattern (common code, not in DB)")
                        break
        
        # PRIORITY 3: Fallback - check all parentheses matches against database
        if not local_network and parentheses_matches:
            for match in parentheses_matches:
                match_normalized = match.strip().upper()
                for db_local_network in all_local_networks:
                    if db_local_network and db_local_network.upper().strip() == match_normalized:
                        local_network = db_local_network
                        print(f"DEBUG: Matched local_network '{local_network}' from parentheses pattern")
                        break
                if local_network:
                    break
        
        # If not found in parentheses, try matching against database values
        # BUT: Exclude matches that contain claim handler names (like "NAS General") if we found parentheses
        # This prevents false positives when parentheses pattern should have matched
        if not local_network:
            # Try to find local network in PDF text by matching against database values
            # Use case-insensitive matching and check for partial matches
            # Skip database matching if we found parentheses patterns but none matched (to avoid false positives)
            skip_db_matching = False
            if parentheses_matches:
                # Check if any parentheses match was a common network code
                found_common_code = any(match.strip().upper() in common_network_codes for match in parentheses_matches)
                if found_common_code:
                    # We found a common code in parentheses but didn't match it - skip DB matching to avoid false positives
                    skip_db_matching = True
                    print(f"DEBUG: Found common network codes in parentheses {parentheses_matches} but none matched. Skipping database matching to avoid false positives like 'NAS General'.")
            
            if not skip_db_matching:
                # First, check for common network tier names in "Network:" patterns (Royal, Comprehensive, etc.)
                # Pattern: "Network:" or "Network Within UAE:" followed by tier name
                network_tier_patterns = [
                    r'Network\s+(?:Within\s+UAE)?:?\s*([A-Z][a-zA-Z]+)',  # "Network: Royal" or "Network Within UAE: Royal"
                    r'Network\s+\([^)]+\)\s*Network\s+Within\s+UAE:?\s*([A-Z][a-zA-Z]+)',  # "Network (...) Network Within UAE: Royal"
                ]
                
                for pattern_str in network_tier_patterns:
                    matches = re.finditer(pattern_str, extracted_text, re.IGNORECASE)
                    for match in matches:
                        tier_name = match.group(1).strip()
                        tier_lower = tier_name.lower()
                        # Check if it's a known tier name (Royal, Gold, Silver, etc.)
                        known_tiers = ['royal', 'gold', 'silver', 'platinum', 'diamond', 'emerald', 'green', 'ruby', 'pearl', 'amber', 'bronze', 'blue', 'jade', 'comprehensive', 'general', 'classic', 'premium', 'standard', 'basic', 'exclusive']
                        if tier_lower in known_tiers:
                            # Look for this tier in database
                            for db_local_network in all_local_networks:
                                if db_local_network and tier_lower in db_local_network.lower():
                                    local_network = db_local_network
                                    print(f"DEBUG: Matched local_network '{local_network}' from 'Network: {tier_name}' pattern in PDF text")
                                    break
                            if local_network:
                                break
                    if local_network:
                        break
                
                # Also check for "comprehensive" specifically (common network tier name)
                if not local_network:
                    comprehensive_patterns = [r'\bcomprehensive\b', r'\bcomprehensive\s+network\b', r'\bcomprehensive\s*\(cn\)']
                    for pattern_str in comprehensive_patterns:
                        if re.search(pattern_str, extracted_text_lower):
                            # Look for "Comprehensive" or "Comprehensive (CN)" in database
                            for db_local_network in all_local_networks:
                                if db_local_network and 'comprehensive' in db_local_network.lower():
                                    local_network = db_local_network
                                    print(f"DEBUG: Matched local_network '{local_network}' from 'comprehensive' pattern in PDF text")
                                    break
                            if local_network:
                                break
                
                # If not found via comprehensive pattern, try standard database matching
                if not local_network:
                    for db_local_network in all_local_networks:
                        if not db_local_network:
                            continue
                        
                        db_network_lower = db_local_network.lower().strip()
                    
                        # Check for exact match (case-insensitive) with word boundaries
                        pattern = r'\b' + re.escape(db_network_lower) + r'\b'
                        if re.search(pattern, extracted_text_lower):
                            local_network = db_local_network  # Use original case from database
                            print(f"DEBUG: Matched local_network '{local_network}' from database in PDF text")
                            break
                        
                        # Also check for partial matches (e.g., "Short Term" might appear as "short-term" or "short term")
                        # Split multi-word networks and check if all words appear
                        db_words = db_network_lower.split()
                        if len(db_words) > 1:
                            # Check if all words appear in text (in any order, but close together)
                            words_found = all(word in extracted_text_lower for word in db_words)
                            if words_found:
                                # Verify words appear relatively close to each other (within 100 characters)
                                # Create pattern that matches all words within reasonable distance
                                pattern = r'(?:' + '|'.join([re.escape(word) for word in db_words]) + r')'
                                matches = list(re.finditer(pattern, extracted_text_lower))
                                if len(matches) >= len(db_words):
                                    # Check if matches are close together
                                    positions = [m.start() for m in matches]
                                    if max(positions) - min(positions) < 100:  # Words within 100 chars
                                        local_network = db_local_network
                                        print(f"DEBUG: Matched local_network '{local_network}' (partial match) from database in PDF text")
                                        break
        
        # Preserve original detected value for mapping checks (use regex value if LLM didn't find one)
        if not original_detected_local_network and original_regex_detected_value:
            original_detected_local_network = original_regex_detected_value
        elif not original_detected_local_network and local_network:
            # If we found a local_network but haven't preserved it yet, preserve it now
            original_detected_local_network = local_network
        
        if not local_network:
            print(f"DEBUG: No local_network found in PDF text matching database values")
        
        # Map external network names to internal database values using NetworkMappingService
        # First, try to detect provider name from PDF text (for mapping external networks)
        from app.services.network_mapping_service import NetworkMappingService
        network_mapper = NetworkMappingService()
        
        # Extract provider name from PDF (e.g., "NGI", "ADNIC", "DubaiCare")
        provider_name = None
        provider_keywords = ['ngi', 'national general insurance', 'healthnet', 'adnic', 'dubaicare', 'nextcare', 'fmc', 'sehteq', 'msh', 'oman insurance', 'axa', 'whealth', 'aafiya', 'metlife', 'saico', 'new india', 'nlgi', 'cigna']
        extracted_text_lower_for_provider = extracted_text.lower()
        for keyword in provider_keywords:
            if keyword in extracted_text_lower_for_provider:
                # Map keyword to provider name
                if keyword in ['ngi', 'national general insurance', 'healthnet']:
                    provider_name = 'ngi'
                elif keyword == 'adnic':
                    provider_name = 'adnic'
                elif keyword == 'dubaicare':
                    provider_name = 'dubaicare'
                elif keyword == 'nextcare':
                    provider_name = 'nextcare'
                elif keyword == 'fmc':
                    provider_name = 'fmc'
                elif keyword == 'sehteq':
                    provider_name = 'sehteq'
                elif keyword == 'msh':
                    provider_name = 'msh'
                elif keyword in ['oman insurance', 'oman']:
                    provider_name = 'oman insurance'
                elif keyword == 'axa':
                    provider_name = 'axa'
                elif keyword == 'whealth':
                    provider_name = 'whealth'
                elif keyword == 'aafiya':
                    provider_name = 'aafiya'
                elif keyword == 'metlife':
                    provider_name = 'metlife'
                elif keyword == 'saico':
                    provider_name = 'saico'
                elif keyword in ['new india', 'new india assurance']:
                    provider_name = 'new india'
                elif keyword == 'nlgi':
                    provider_name = 'nlgi'
                elif keyword in ['cigna', 'cigna smarcare']:
                    provider_name = 'cigna'
                break
        
        # Skip mapping - user will do mapping later
        # Just preserve the original detected value
        mapped_local_network = None
        
        # If LLM provided original local_network, use it directly (no database validation)
        # Return what LLM found from PDF - don't check database
        if original_llm_local_network:
            # Use the original LLM value directly - return what was found in PDF
            local_network = original_llm_local_network
            print(f"DEBUG: Using LLM-detected local_network from PDF: '{local_network}' (no database validation)")
        else:
            # Validate local_network against database - but keep original value if not found (user will do mapping later)
            # Also exclude local networks that contain claim handler names (NAS, NEURON, MEDNET, etc.)
            # BUT: Only exclude if it's NOT a valid database value (database values like "MedNet GREEN" are valid)
            claim_handlers_lower = ['nas', 'neuron', 'mednet', 'maxnet']
            
            if local_network:
                # First, check if detected local_network exists in database (exact match)
                local_network_normalized = local_network.strip()
                local_network_found = False
                
                for db_local_network in all_local_networks:
                    if db_local_network and db_local_network.strip() == local_network_normalized:
                        local_network_found = True
                        local_network = db_local_network  # Use exact database value (preserves case)
                        print(f"DEBUG: Found exact match in database: '{local_network}'")
                        break
                
                # If found in database, keep it (even if it contains claim handler name - it's valid)
                # Only check for claim handler names if NOT found in database
                if not local_network_found:
                    # If not found as exact match, check if it's a common code (GN, CN, RN, SRN, etc.)
                    # and try to find a database value that contains it in parentheses or matches it
                    if local_network_normalized.upper() in common_network_codes:
                        print(f"DEBUG: Detected common code '{local_network_normalized}' not found as exact match. Searching for database value containing it...")
                        # Try to find database value that contains this code (e.g., "GN" -> "NAS General (GN) Network")
                        search_pattern = local_network_normalized.upper()
                        for db_local_network in all_local_networks:
                            if db_local_network:
                                db_value_upper = db_local_network.upper()
                                # Check if database value contains the code in parentheses or as standalone
                                if f"({search_pattern})" in db_value_upper or db_value_upper.endswith(f" {search_pattern}"):
                                    local_network = db_local_network
                                    local_network_found = True
                                    print(f"DEBUG: Found database value '{local_network}' containing '{search_pattern}'")
                                    break
                        
                        # If still not found but it's a common code, use it anyway (it's valid)
                        if not local_network_found:
                            print(f"DEBUG: Common code '{local_network_normalized}' not found in database, but keeping it as valid common code.")
                            # Keep the detected value (e.g., "GN") as it's a valid common code
                            local_network = local_network_normalized
                            local_network_found = True
                    else:
                        # Check if it contains claim handler name (only if not a common code and not in database)
                        local_network_lower = local_network.lower().strip()
                        contains_claim_handler = any(handler in local_network_lower for handler in claim_handlers_lower)
                        
                        if contains_claim_handler:
                            print(f"DEBUG: Detected local_network '{local_network}' contains claim handler name and is not in database. Excluding and defaulting to 'Gold'.")
                            local_network = None  # Reset to trigger default to Gold
                        else:
                            # Not found in database - return original detected value from PDF, or default to Gold
                            print(f"DEBUG: Detected local_network '{local_network}' not found in database. Returning original detected value.")
                            # Keep the original detected value (not mapped)
                            # If it's None or empty, will default to Gold later
        
        # DEFAULT RULE: Return what was found in PDF, if nothing found then default to Gold
        # Preserve original detected value (from LLM or regex)
        original_detected_network = original_llm_local_network if original_llm_local_network else (original_regex_detected_value if original_regex_detected_value else None)
        
        # If we have a local_network set from database matching (regex fallback), use it
        # Otherwise, use the original detected value from PDF (don't check database)
        if not local_network and original_detected_network:
            # Return the original detected value from PDF directly (no database check)
            local_network = original_detected_network.strip()
            print(f"DEBUG: Returning original detected network from PDF: '{local_network}' (no database validation)")
        elif not local_network:
            # No local network detected at all - default to Gold
            print(f"DEBUG: No local_network detected at all. Defaulting to 'Gold'.")
            # Check if "Gold" exists in database
            gold_found = False
            for db_local_network in all_local_networks:
                if db_local_network and db_local_network.strip().lower() == "gold":
                    local_network = db_local_network  # Use exact database value
                    gold_found = True
                    print(f"DEBUG: Using 'Gold' from database: '{local_network}'")
                    break
            if not gold_found:
                # If "Gold" is not in database, use "Gold" anyway as fallback
                local_network = "Gold"
                print(f"DEBUG: 'Gold' not found in database, using 'Gold' as fallback.")
        
        # Helper function to get default network
        # DEFAULT RULE: When no claim handler is found or unknown → default to MEDNET
        def get_default_network() -> str:
            # Always default to MEDNET if allowed, otherwise use first allowed network
            if "MEDNET" in allowed_networks:
                return "MEDNET"
            return allowed_networks[0] if allowed_networks else "MEDNET"
        
        if not extracted_text.strip():
            # No text found, default to MEDNET (if allowed, otherwise first allowed network)
            default_network = get_default_network()
            return NetworkDetectionResponse(
                detected_network=default_network,
                local_network=local_network,
                source="default",
                product=product_normalized,
                allowed_networks=allowed_networks,
                reason=f"No text found in first 2 pages. Defaulting to {default_network} based on product '{product_normalized}'."
            )
        
        # Search for network names in extracted text
        # Use LLM result if available and validated, otherwise fall back to regex
        if not detected_network:
            detected_network = _search_networks_in_text(extracted_text)
            if detected_network:
                print(f"DEBUG: Claim handler '{detected_network}' found via regex search in PDF text.")
        
        if detected_network:
            # Check if detected network is in allowed list
            if detected_network in allowed_networks:
                # Determine source: "llm" if LLM found it and validated, "pdf" if regex found it
                # Note: If LLM suggested it but it wasn't validated, we use regex/default, so source is "pdf" or "default"
                source = "llm" if (llm_result and llm_result.get('claim_handler') == detected_network and detected_network in extracted_text.upper()) else "pdf"
                return NetworkDetectionResponse(
                    detected_network=detected_network,
                    local_network=local_network,
                    source=source,
                    product=product_normalized,
                    allowed_networks=allowed_networks,
                    reason=(f"Network '{detected_network}' found in PDF via LLM." if source == "llm" else f"Network '{detected_network}' found in PDF") + f" and is allowed for product '{product_normalized}'." + (f" Local network '{local_network}' detected." if local_network else "")
                )
            else:
                # Network found but not allowed for this product, default to MEDNET (if allowed, otherwise first allowed)
                default_network = get_default_network()
                return NetworkDetectionResponse(
                    detected_network=default_network,
                    local_network=local_network,
                    source="default",
                    product=product_normalized,
                    allowed_networks=allowed_networks,
                    reason=f"Network '{detected_network}' found in PDF but is not allowed for product '{product_normalized}'. Defaulting to {default_network}." + (f" Local network '{local_network}' detected." if local_network else "")
                )
        else:
            # No network found in PDF, default to MEDNET (if allowed, otherwise first allowed network)
            default_network = get_default_network()
            return NetworkDetectionResponse(
                detected_network=default_network,
                local_network=local_network,
                source="default",
                product=product_normalized,
                allowed_networks=allowed_networks,
                reason=(f"No network found in PDF via LLM or regex. Defaulting to {default_network} based on product '{product_normalized}'.") + (f" Local network '{local_network}' detected." if local_network else "")
            )
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to process TOB file: {str(e)}"
        )
    finally:
        # Clean up temporary file
        if temp_file_path and os.path.exists(temp_file_path):
            try:
                os.unlink(temp_file_path)
            except Exception as e:
                print(f"Warning: Could not delete temporary file: {e}")


@router.post("/detect-network-from-tob", response_model=NetworkDetectionWrapperResponse)
async def detect_network_from_tob(
    request: Request,
    product: str = Query(..., description="Product name: Maxflex, Maxmed, Maxglobal, Maxwell, or any other"),
    file: Optional[UploadFile] = File(None, description="TOB PDF file - for multipart/form-data requests"),
    db: Session = Depends(get_db),
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Detect network and local network from TOB PDF based on product type
    
    **Supports both JSON and multipart/form-data requests**
    
    **For JSON requests:**
    - Send JSON body with structure: {"tobFiles": [{"path": "file.pdf", "preview": "data:application/pdf;base64,..." or "http://...", "category": "A"}]}
    - Always processes the FIRST file (index 0) from the tobFiles array
    - The 'preview' field should be a data URL (data:application/pdf;base64,...), HTTP/HTTPS URL, or use 'base64_data' field
    - Blob URLs are not supported - convert to base64 data URL first
    
    **For multipart/form-data requests:**
    - Send file as multipart/form-data with 'file' field
    
    **Process:**
    1. Validates PDF is text-based (rejects image-based PDFs)
    2. Extracts text from first 2 pages
    3. Searches for network names (NAS, NEURON, MEDNET, MAXNET) - these are claim handlers
    4. Extracts local network tier (Gold, Silver, Platinum, CN, GN, RN, N1, N2, etc.) from PDF
    5. Applies product-based filtering:
       - Maxflex → NAS, NEURON, MEDNET
       - Maxmed → NAS, NEURON, MEDNET
       - Maxglobal → NEURON, MEDNET
       - Maxwell → MEDNET only
       - Any other → MEDNET only
    6. Returns detected network (claim handler) and local network (tier) from PDF
    
    **Returns:**
    - detected_network: Claim handler name found/selected (NAS, NEURON, MEDNET, MAXNET)
    - local_network: Local network tier detected from PDF (e.g., Gold, Silver, Platinum, CN, GN, RN, N1, N2, etc.) or null if not found
    - source: "pdf" if found in PDF, "default" if defaulted
    - product: Product name provided
    - allowed_networks: List of allowed networks for this product
    - reason: Explanation for the detection
    """
    # Normalize product name
    product_normalized = product.strip()
    
    # Get allowed networks for this product
    allowed_networks = _get_allowed_networks_for_product(product_normalized)
    
    # Detect content type and handle JSON vs multipart/form-data
    content_type = request.headers.get("content-type", "").lower()
    
    if "application/json" in content_type:
        # Handle JSON request
        try:
            body = await request.json()
        except json.JSONDecodeError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid JSON format: {str(e)}. Please check your JSON syntax."
            )
        except Exception as e:
            raise HTTPException(
                status_code=400,
                detail=f"Error reading request body: {str(e)}"
            )
        
        # Validate request structure
        if not isinstance(body, dict):
            raise HTTPException(
                status_code=400,
                detail=f"Request body must be a JSON object. Got: {type(body).__name__}"
            )
        
        if "tobFiles" not in body:
            raise HTTPException(
                status_code=400,
                detail="Missing 'tobFiles' field in request body. Expected: {'tobFiles': [{'path': 'file.pdf', 'preview': '...', 'category': 'A'}]}"
            )
        
        try:
            json_request = ScanAndRecommendNetworkJSONRequest(**body)
        except Exception as e:
            error_msg = str(e)
            raise HTTPException(
                status_code=400,
                detail=f"Invalid request structure: {error_msg}. Expected format: {{'tobFiles': [{{'path': 'file.pdf', 'preview': 'data:...' or 'http://...', 'category': 'A'}}]}}"
            )
        
        # Validate that tobFiles array is not empty
        if not json_request.tobFiles:
            raise HTTPException(
                status_code=400,
                detail="'tobFiles' array cannot be empty. At least one file is required."
            )
        
        # Always use the FIRST file (index 0) regardless of how many files are provided
        first_file_data = json_request.tobFiles[0]
        filename = first_file_data.path
        
        # Validate PDF extension
        if not filename.lower().endswith('.pdf'):
            raise HTTPException(
                status_code=400,
                detail=f"Only PDF files are accepted. File '{filename}' is not a PDF."
            )
        
        # Get file data from base64_data, preview (data URL), or preview (HTTP URL)
        upload_file = None
        
        if first_file_data.base64_data:
            # Direct base64 data
            print(f"DEBUG: Using base64_data field for file '{filename}'")
            upload_file = _create_upload_file_from_base64(first_file_data.base64_data, filename)
        elif first_file_data.preview:
            if first_file_data.preview.startswith('data:'):
                # Base64 data URL
                preview_length = len(first_file_data.preview)
                print(f"DEBUG: Using preview field (data URL) for file '{filename}' (length: {preview_length} chars)")
                upload_file = _create_upload_file_from_base64(first_file_data.preview, filename)
            elif first_file_data.preview.startswith('http://') or first_file_data.preview.startswith('https://'):
                # HTTP/HTTPS URL - fetch the file
                upload_file = await _fetch_file_from_url(first_file_data.preview, filename)
            elif first_file_data.preview.startswith('blob:'):
                # Blob URL - attempt to fetch (will likely fail, but handle gracefully)
                try:
                    # Try to fetch blob URL (this will likely fail as blob URLs are browser-only)
                    upload_file = await _fetch_file_from_url(first_file_data.preview, filename)
                except HTTPException as e:
                    # If fetch fails, provide helpful error message
                    raise HTTPException(
                        status_code=400,
                        detail=f"Blob URLs (blob:...) cannot be accessed from backend server. "
                               f"For file '{filename}', please convert the blob URL to a base64 data URL on the frontend before sending. "
                               f"\n\nFrontend conversion code:\n"
                               f"```javascript\n"
                               f"const response = await fetch('{first_file_data.preview}');\n"
                               f"const blob = await response.blob();\n"
                               f"const reader = new FileReader();\n"
                               f"reader.readAsDataURL(blob);\n"
                               f"reader.onload = () => {{\n"
                               f"    const base64DataUrl = reader.result; // Use this in 'preview' field\n"
                               f"}};\n"
                               f"```\n"
                               f"\nOr use the 'base64_data' field directly with base64 string (without 'data:' prefix)."
                    )
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid preview URL for file '{filename}'. Must be HTTP/HTTPS URL, data URL, or base64_data field."
                )
        else:
            raise HTTPException(
                status_code=400,
                detail=f"File '{filename}' must have either 'base64_data' or 'preview' (HTTP URL or data URL) field"
            )
        
        # Process the first file
        result = await _process_file_for_network_detection(upload_file, product_normalized, allowed_networks, sql_server_db)
        return NetworkDetectionWrapperResponse(data=result)
    
    # Handle multipart/form-data (original implementation for backward compatibility)
    if not file:
        raise HTTPException(
            status_code=400,
            detail="No file provided. For multipart/form-data, use 'file' field. For JSON, send JSON body with 'tobFiles' array."
        )
    
    # Process the file
    result = await _process_file_for_network_detection(file, product_normalized, allowed_networks, sql_server_db)
    return NetworkDetectionWrapperResponse(data=result)


@router.post("/analyze-tob", response_model=MultipleTOBAnalysisWrapperResponse)
async def analyze_tob(
    request: Request,
    file: Optional[UploadFile] = File(None, description="TOB PDF file - for multipart/form-data requests"),
    total_members: Optional[int] = Query(None, description="Total number of members. If total_members == 1, product will be set to 'Maxwell' and claim_handler to 'MEDNET'"),
    db: Session = Depends(get_db),
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Single API endpoint to analyze TOB and return product, claim handler, and local network
    
    **Supports both JSON and multipart/form-data requests**
    
    **For JSON requests:**
    - Send JSON body with structure: {"tobFiles": [{"path": "file.pdf", "preview": "data:application/pdf;base64,..." or "http://...", "category": "A"}]}
    - Always processes the FIRST file (index 0) from the tobFiles array
    - The 'preview' field should be a data URL (data:application/pdf;base64,...), HTTP/HTTPS URL, or use 'base64_data' field
    - Blob URLs are not supported - convert to base64 data URL first
    
    **For multipart/form-data requests:**
    - Send file as multipart/form-data with 'file' field
    
    **Process:**
    1. Detects product from TOB by analyzing company logo/name:
       - Maxflex: Bupa, Allianz, Cigna flex
       - Maxmed: HanseMerkur, ADNIC, Orient, Sukoon, Daman, Takaful Emarat, Nextcare, or any other name (default)
       - Maxglobal: Cigna Smarcare, April international
       - Maxwell: Individual policies
    2. Based on detected product, extracts claim handler and local network from TOB:
       - Searches for network names (NAS, NEURON, MEDNET, MAXNET) - these are claim handlers
       - Extracts local network tier (Gold, Silver, Platinum, CN, GN, RN, N1, N2, etc.) from PDF
    3. Applies product-based filtering for claim handlers:
       - Maxflex → NAS, NEURON, MEDNET
       - Maxmed → NAS, NEURON, MEDNET
       - Maxglobal → NEURON, MEDNET
       - Maxwell → MEDNET only
       - Any other → MEDNET only
    
    **Returns:**
    - product: Product name detected from TOB (Maxflex, Maxmed, Maxglobal, Maxwell)
    - claim_handler: Claim handler name found/selected (NAS, NEURON, MEDNET, MAXNET)
    - local_network: Local network tier detected from PDF (e.g., Gold, Silver, Platinum, CN, GN, RN, N1, N2, etc.) or null if not found
    - source: "pdf" if found in PDF, "default" if defaulted
    - allowed_networks: List of allowed networks for this product
    - reason: Explanation for the detection
    - company_name: Detected company name from logo (if found)
    - detected_type: Type detected (company/individual/unknown)
    - detected_from: "logo" if detected from logo, null if no logo detected
    """
    # Detect content type and handle JSON vs multipart/form-data
    content_type = request.headers.get("content-type", "").lower()
    
    upload_file = None
    
    if "application/json" in content_type:
        # Handle JSON request
        try:
            body = await request.json()
        except json.JSONDecodeError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid JSON format: {str(e)}. Please check your JSON syntax."
            )
        except Exception as e:
            raise HTTPException(
                status_code=400,
                detail=f"Error reading request body: {str(e)}"
            )
        
        # Validate request structure
        if not isinstance(body, dict):
            raise HTTPException(
                status_code=400,
                detail=f"Request body must be a JSON object. Got: {type(body).__name__}"
            )
        
        if "tobFiles" not in body:
            raise HTTPException(
                status_code=400,
                detail="Missing 'tobFiles' field in request body. Expected: {'tobFiles': [{'path': 'file.pdf', 'preview': '...', 'category': 'A'}]}"
            )
        
        try:
            json_request = ScanAndRecommendNetworkJSONRequest(**body)
        except Exception as e:
            error_msg = str(e)
            raise HTTPException(
                status_code=400,
                detail=f"Invalid request structure: {error_msg}. Expected format: {{'tobFiles': [{{'path': 'file.pdf', 'preview': 'data:...' or 'http://...', 'category': 'A'}}]}}"
            )
        
        # Validate that tobFiles array is not empty
        if not json_request.tobFiles:
            raise HTTPException(
                status_code=400,
                detail="'tobFiles' array cannot be empty. At least one file is required."
            )
        
        # Process ALL files in the array
        results = []
        from app.services.product_service import ProductService
        
        for file_data in json_request.tobFiles:
            filename = file_data.path
            category = file_data.category
            
            # Validate PDF extension
            if not filename.lower().endswith('.pdf'):
                raise HTTPException(
                    status_code=400,
                    detail=f"Only PDF files are accepted. File '{filename}' is not a PDF."
                )
            
            # Get file data from base64_data, preview (data URL), or preview (HTTP URL)
            upload_file = None
            if file_data.base64_data:
                # Direct base64 data
                print(f"DEBUG: Using base64_data field for file '{filename}' (category: {category})")
                upload_file = _create_upload_file_from_base64(file_data.base64_data, filename)
            elif file_data.preview:
                if file_data.preview.startswith('data:'):
                    # Base64 data URL
                    preview_length = len(file_data.preview)
                    print(f"DEBUG: Using preview field (data URL) for file '{filename}' (category: {category}, length: {preview_length} chars)")
                    upload_file = _create_upload_file_from_base64(file_data.preview, filename)
                elif file_data.preview.startswith('http://') or file_data.preview.startswith('https://'):
                    # HTTP/HTTPS URL - fetch the file
                    upload_file = await _fetch_file_from_url(file_data.preview, filename)
                elif file_data.preview.startswith('blob:'):
                    # Blob URL - attempt to fetch (will likely fail, but handle gracefully)
                    try:
                        upload_file = await _fetch_file_from_url(file_data.preview, filename)
                    except HTTPException as e:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Blob URLs (blob:...) cannot be accessed from backend server. "
                                   f"For file '{filename}', please convert the blob URL to a base64 data URL on the frontend before sending."
                        )
                else:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid preview URL for file '{filename}'. Must be HTTP/HTTPS URL, data URL, or base64_data field."
                    )
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"File '{filename}' must have either 'base64_data' or 'preview' (HTTP URL or data URL) field"
                )
            
            # Check if total_members == 1, then override product to Maxwell and claim_handler to MEDNET
            # Check both query parameter and request body for total_members
            total_members_value = total_members  # From query parameter
            if isinstance(body, dict) and "total_members" in body:
                total_members_value = body.get("total_members")  # Override with body value if present
            
            # Convert to int if it's a string (from query parameter)
            if total_members_value is not None:
                try:
                    total_members_value = int(total_members_value)
                except (ValueError, TypeError):
                    total_members_value = None
            
            if total_members_value == 1:
                # For single member, always use Maxwell product and MEDNET claim handler
                product_name = "maxwell"
                claim_handler_name = "MEDNET"
                
                # Still detect local network from TOB
                allowed_networks = _get_allowed_networks_for_product(product_name)
                await upload_file.seek(0)
                network_result = await _process_file_for_network_detection(upload_file, product_name, allowed_networks, sql_server_db)
                
                # Override claim handler to MEDNET but keep local_network from detection
                network_result.detected_network = claim_handler_name
                network_result.source = "default"  # Mark as default since we're overriding
                
                # Look up product ID for Maxwell
                product_id = None
                product_folder_name = "MAXWELL"
                product_obj = ProductService.get_product_by_folder_name(sql_server_db, product_folder_name)
                if product_obj:
                    product_id = product_obj.ID
                    print(f"DEBUG: Found product ID {product_id} for product 'maxwell' (FolderName: MAXWELL)")
                else:
                    print(f"DEBUG: Product 'maxwell' (FolderName: MAXWELL) not found in database")
                
                # Look up claim handler ID for MEDNET
                claim_handler_id = ProductService.get_network_id_by_name(sql_server_db, claim_handler_name)
                if claim_handler_id:
                    print(f"DEBUG: Found claim handler ID {claim_handler_id} for network 'MEDNET'")
                else:
                    print(f"DEBUG: Claim handler 'MEDNET' not found in database")
                
                # Get product result for company_name and other fields (still detect from TOB for reference)
                await upload_file.seek(0)
                product_result = await _process_file_for_network_recommendation(upload_file, db)
                
                # Combine results for this file
                combined_response = CombinedTOBAnalysisWithCategoryResponse(
                    product=product_name,
                    product_id=product_id,
                    claim_handler=claim_handler_name,
                    claim_handler_id=claim_handler_id,
                    local_network=network_result.local_network,  # Keep detected local network from TOB
                    source=network_result.source,
                    allowed_networks=network_result.allowed_networks,
                    reason=f"Single member detected (total_members={total_members_value}). Product set to 'Maxwell' and claim handler to 'MEDNET'. {network_result.reason}",
                    company_name=product_result.company_name,
                    detected_type=product_result.detected_type,
                    detected_from=product_result.detected_from,
                    category=category,
                    filename=filename
                )
                results.append(combined_response)
            else:
                # Existing flow for total_members > 1 or not provided
                # Step 1: Detect product from TOB (using logo/company detection)
                product_result = await _process_file_for_network_recommendation(upload_file, db)
                product_name = product_result.recommended_network.lower()  # This is actually the product name
                
                # Step 2: Based on detected product, detect claim handler and local network
                # Get allowed networks for this product
                allowed_networks = _get_allowed_networks_for_product(product_name)
                
                # Reset file pointer for second processing (network detection needs to read the file again)
                await upload_file.seek(0)
                
                # Process file for network detection (claim handler + local network)
                network_result = await _process_file_for_network_detection(upload_file, product_name, allowed_networks, sql_server_db)
                
                # Look up product ID by FolderName (product names like "maxmed" map to FolderName "MAXMED")
                product_id = None
                product_folder_name = product_name.upper()  # Convert to uppercase (maxmed -> MAXMED)
                product_obj = ProductService.get_product_by_folder_name(sql_server_db, product_folder_name)
                if product_obj:
                    product_id = product_obj.ID
                    print(f"DEBUG: Found product ID {product_id} for product '{product_name}' (FolderName: {product_folder_name})")
                else:
                    print(f"DEBUG: Product '{product_name}' (FolderName: {product_folder_name}) not found in database")
                
                # Look up claim handler (network) ID by name
                claim_handler_id = None
                if network_result.detected_network:
                    claim_handler_id = ProductService.get_network_id_by_name(sql_server_db, network_result.detected_network)
                    if claim_handler_id:
                        print(f"DEBUG: Found claim handler ID {claim_handler_id} for network '{network_result.detected_network}'")
                    else:
                        print(f"DEBUG: Claim handler '{network_result.detected_network}' not found in database")
                
                # Combine results for this file
                combined_response = CombinedTOBAnalysisWithCategoryResponse(
                    product=product_name,
                    product_id=product_id,
                    claim_handler=network_result.detected_network,
                    claim_handler_id=claim_handler_id,
                    local_network=network_result.local_network,
                    source=network_result.source,
                    allowed_networks=network_result.allowed_networks,
                    reason=f"Product '{product_name}' detected from TOB. {network_result.reason}",
                    company_name=product_result.company_name,
                    detected_type=product_result.detected_type,
                    detected_from=product_result.detected_from,
                    category=category,
                    filename=filename
                )
                results.append(combined_response)
        
        # Organize results by category for easier access
        results_by_category = {}
        for result in results:
            results_by_category[result.category] = result
        
        return MultipleTOBAnalysisWrapperResponse(
            data=MultipleTOBAnalysisResponse(
                results=results,
                results_by_category=results_by_category
            )
        )
    else:
        # Handle multipart/form-data (backward compatibility - single file only)
        if not file:
            raise HTTPException(
                status_code=400,
                detail="No file provided. For multipart/form-data, use 'file' field. For JSON, send JSON body with 'tobFiles' array."
            )
        upload_file = file
        
        # total_members is available from Query parameter (or Form parameter)
        # Convert to int if it's a string
        total_members_value = total_members
        if total_members_value is not None:
            try:
                total_members_value = int(total_members_value)
            except (ValueError, TypeError):
                total_members_value = None
        
        # Process single file for multipart/form-data
        from app.services.product_service import ProductService
        
        if total_members_value == 1:
            # For single member, always use Maxwell product and MEDNET claim handler
            product_name = "maxwell"
            claim_handler_name = "MEDNET"
            
            # Still detect local network from TOB
            allowed_networks = _get_allowed_networks_for_product(product_name)
            await upload_file.seek(0)
            network_result = await _process_file_for_network_detection(upload_file, product_name, allowed_networks, sql_server_db)
            
            # Override claim handler to MEDNET but keep local_network from detection
            network_result.detected_network = claim_handler_name
            network_result.source = "default"  # Mark as default since we're overriding
            
            # Look up product ID for Maxwell
            product_id = None
            product_folder_name = "MAXWELL"
            product_obj = ProductService.get_product_by_folder_name(sql_server_db, product_folder_name)
            if product_obj:
                product_id = product_obj.ID
                print(f"DEBUG: Found product ID {product_id} for product 'maxwell' (FolderName: MAXWELL)")
            else:
                print(f"DEBUG: Product 'maxwell' (FolderName: MAXWELL) not found in database")
            
            # Look up claim handler ID for MEDNET
            claim_handler_id = ProductService.get_network_id_by_name(sql_server_db, claim_handler_name)
            if claim_handler_id:
                print(f"DEBUG: Found claim handler ID {claim_handler_id} for network 'MEDNET'")
            else:
                print(f"DEBUG: Claim handler 'MEDNET' not found in database")
            
            # Get product result for company_name and other fields (still detect from TOB for reference)
            await upload_file.seek(0)
            product_result = await _process_file_for_network_recommendation(upload_file, db)
            
            # Combine results
            combined_response = CombinedTOBAnalysisWithCategoryResponse(
                product=product_name,
                product_id=product_id,
                claim_handler=claim_handler_name,
                claim_handler_id=claim_handler_id,
                local_network=network_result.local_network,  # Keep detected local network from TOB
                source=network_result.source,
                allowed_networks=network_result.allowed_networks,
                reason=f"Single member detected (total_members=1). Product set to 'Maxwell' and claim handler to 'MEDNET'. {network_result.reason}",
                company_name=product_result.company_name,
                detected_type=product_result.detected_type,
                detected_from=product_result.detected_from,
                category="",  # No category for multipart/form-data
                filename=file.filename if file else "unknown.pdf"
            )
        else:
            # Existing flow for total_members > 1 or not provided
            # Step 1: Detect product from TOB (using logo/company detection)
            product_result = await _process_file_for_network_recommendation(upload_file, db)
            product_name = product_result.recommended_network.lower()  # This is actually the product name
            
            # Step 2: Based on detected product, detect claim handler and local network
            # Get allowed networks for this product
            allowed_networks = _get_allowed_networks_for_product(product_name)
            
            # Reset file pointer for second processing (network detection needs to read the file again)
            await upload_file.seek(0)
            
            # Process file for network detection (claim handler + local network)
            network_result = await _process_file_for_network_detection(upload_file, product_name, allowed_networks, sql_server_db)
            
            # Look up product ID by FolderName (product names like "maxmed" map to FolderName "MAXMED")
            product_id = None
            product_folder_name = product_name.upper()  # Convert to uppercase (maxmed -> MAXMED)
            product_obj = ProductService.get_product_by_folder_name(sql_server_db, product_folder_name)
            if product_obj:
                product_id = product_obj.ID
                print(f"DEBUG: Found product ID {product_id} for product '{product_name}' (FolderName: {product_folder_name})")
            else:
                print(f"DEBUG: Product '{product_name}' (FolderName: {product_folder_name}) not found in database")
            
            # Look up claim handler (network) ID by name
            claim_handler_id = None
            if network_result.detected_network:
                claim_handler_id = ProductService.get_network_id_by_name(sql_server_db, network_result.detected_network)
                if claim_handler_id:
                    print(f"DEBUG: Found claim handler ID {claim_handler_id} for network '{network_result.detected_network}'")
                else:
                    print(f"DEBUG: Claim handler '{network_result.detected_network}' not found in database")
            
            # Combine results (for backward compatibility, return as single result in array)
            combined_response = CombinedTOBAnalysisWithCategoryResponse(
                product=product_name,
                product_id=product_id,
                claim_handler=network_result.detected_network,
                claim_handler_id=claim_handler_id,
                local_network=network_result.local_network,
                source=network_result.source,
                allowed_networks=network_result.allowed_networks,
                reason=f"Product '{product_name}' detected from TOB. {network_result.reason}",
                company_name=product_result.company_name,
                detected_type=product_result.detected_type,
                detected_from=product_result.detected_from,
                category="",  # No category for multipart/form-data
                filename=file.filename if file else "unknown.pdf"
            )
        
        # For single file (multipart), create empty results_by_category
        results_by_category = {}
        
        return MultipleTOBAnalysisWrapperResponse(
            data=MultipleTOBAnalysisResponse(
                results=[combined_response],
                results_by_category=results_by_category
            )
        )

