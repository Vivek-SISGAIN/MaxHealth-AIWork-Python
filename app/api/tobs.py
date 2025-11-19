from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Request, Query
from sqlalchemy.orm import Session
from typing import List, Optional
from pydantic import BaseModel
from app.database import get_db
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
    """Process a single file and return network recommendation based on logo detection"""
    # Validate file
    if not file.filename.lower().endswith('.pdf'):
        raise HTTPException(
            status_code=400,
            detail="Only PDF files are supported for network recommendation"
        )
    
    filename_lower = file.filename.lower() if file.filename else ""
    is_maxwell_filename = "maxwell" in filename_lower or "max well" in filename_lower
    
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
        
        # DEFAULT: No logo found and no filename indicator -> default to Maxmed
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
    source: str  # "pdf" if found in PDF, "default" if defaulted
    product: str
    allowed_networks: List[str]
    reason: str


class NetworkDetectionWrapperResponse(BaseModel):
    """Wrapper response model for network detection with data key"""
    data: NetworkDetectionResponse


def _extract_text_from_first_two_pages(file_path: str) -> str:
    """Extract text from first 2 pages of PDF"""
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
        
        # Extract text from first 2 pages only
        text_parts = []
        pages_to_extract = min(2, total_pages)
        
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
    allowed_networks: List[str]
) -> NetworkDetectionResponse:
    """Process a single file and return network detection result"""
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
        
        # Extract text from first 2 pages
        extracted_text = _extract_text_from_first_two_pages(temp_file_path)
        
        # Helper function to get default network (MEDNET if allowed, otherwise first allowed)
        def get_default_network() -> str:
            if "MEDNET" in allowed_networks:
                return "MEDNET"
            return allowed_networks[0] if allowed_networks else "MEDNET"
        
        if not extracted_text.strip():
            # No text found, default to MEDNET (if allowed, otherwise first allowed network)
            default_network = get_default_network()
            return NetworkDetectionResponse(
                detected_network=default_network,
                source="default",
                product=product_normalized,
                allowed_networks=allowed_networks,
                reason=f"No text found in first 2 pages. Defaulting to {default_network} based on product '{product_normalized}'."
            )
        
        # Search for network names in extracted text
        detected_network = _search_networks_in_text(extracted_text)
        
        if detected_network:
            # Check if detected network is in allowed list
            if detected_network in allowed_networks:
                return NetworkDetectionResponse(
                    detected_network=detected_network,
                    source="pdf",
                    product=product_normalized,
                    allowed_networks=allowed_networks,
                    reason=f"Network '{detected_network}' found in PDF and is allowed for product '{product_normalized}'."
                )
            else:
                # Network found but not allowed for this product, default to MEDNET (if allowed, otherwise first allowed)
                default_network = get_default_network()
                return NetworkDetectionResponse(
                    detected_network=default_network,
                    source="default",
                    product=product_normalized,
                    allowed_networks=allowed_networks,
                    reason=f"Network '{detected_network}' found in PDF but is not allowed for product '{product_normalized}'. Defaulting to {default_network}."
                )
        else:
            # No network found in PDF, default to MEDNET (if allowed, otherwise first allowed network)
            default_network = get_default_network()
            return NetworkDetectionResponse(
                detected_network=default_network,
                source="default",
                product=product_normalized,
                allowed_networks=allowed_networks,
                reason=f"No network found in PDF. Defaulting to {default_network} based on product '{product_normalized}'."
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
    db: Session = Depends(get_db)
):
    """
    Detect network from TOB PDF based on product type
    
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
    3. Searches for network names (NAS, NEURON, MEDNET, MAXNET)
    4. Applies product-based filtering:
       - Maxflex → NAS, NEURON, MEDNET
       - Maxmed → NAS, NEURON, MEDNET
       - Maxglobal → NEURON, MEDNET
       - Maxwell → MEDNET only
       - Any other → MEDNET only
    5. Returns detected network (from PDF if found, otherwise default based on product)
    
    **Returns:**
    - detected_network: Network name found/selected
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
        result = await _process_file_for_network_detection(upload_file, product_normalized, allowed_networks)
        return NetworkDetectionWrapperResponse(data=result)
    
    # Handle multipart/form-data (original implementation for backward compatibility)
    if not file:
        raise HTTPException(
            status_code=400,
            detail="No file provided. For multipart/form-data, use 'file' field. For JSON, send JSON body with 'tobFiles' array."
        )
    
    # Process the file
    result = await _process_file_for_network_detection(file, product_normalized, allowed_networks)
    return NetworkDetectionWrapperResponse(data=result)

