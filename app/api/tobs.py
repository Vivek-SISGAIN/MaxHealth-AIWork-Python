from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Request, Query
from sqlalchemy.orm import Session
from typing import List, Optional, Dict, Any, Tuple
from pydantic import BaseModel, Field
from app.database import get_db, get_sql_server_db
from app.config import settings
from app.schemas.tob import TOBResponse, TOBType, TOBStatus
from app.services.tob_service import TOBService
from app.services.case_service import CaseService
from app.utils.file_handler import FileHandler
from app.utils.company_detector import CompanyDetector
from app.utils.aws_textract import TextractParser
from app.models.tob import TOBStatus as TOBStatusEnum
from app.services.policy_holder_type_service import PolicyHolderTypeService
from app.services.product_service import ProductService
from app.services.network_mapping_service import NetworkMappingService
from app.services.network_tier_mapping_service import NetworkTierMappingService
from app.models.product import HealthInsurancePlan, HealthInsurancePlanNetwork
from datetime import date, datetime
import tempfile
import os
import json
import base64
import io
import httpx
import re
import asyncio
import time
from PIL import Image

router = APIRouter()

# Initialize services
tob_service = TOBService()
company_detector = CompanyDetector()
textract_parser = TextractParser()


def _convert_text_to_numeric_limit(text: str) -> Optional[float]:
    """
    Convert text representations of numbers to numeric values.
    Examples: "1 Million" -> 1000000, "5 Lakh" -> 500000, "1M" -> 1000000
    """
    if not text:
        return None
    
    text = str(text).strip().upper()
    
    # Dictionary of multipliers
    multipliers = {
        'MILLION': 1_000_000,
        'MILLION AED': 1_000_000,
        'M': 1_000_000,
        'LAKH': 100_000,
        'L': 100_000,
        'BILLION': 1_000_000_000,
        'B': 1_000_000_000,
        'THOUSAND': 1_000,
        'K': 1_000,
        'CRORE': 10_000_000,
    }
    
    # Try to extract number and multiplier
    # Match patterns like: "1 Million", "1Million", "1M", "1,000,000", etc.
    match = re.match(r'([0-9.,]+)\s*([A-Z\s]+)?', text)
    if match:
        number_str = match.group(1).replace(',', '')  # Remove commas
        multiplier_str = match.group(2).strip() if match.group(2) else None
        
        try:
            base_number = float(number_str)
            
            # If there's a multiplier, apply it
            if multiplier_str:
                for key, multiplier_value in multipliers.items():
                    if key in multiplier_str:
                        return base_number * multiplier_value
            
            # If no multiplier found but number is already formatted with commas, return as is
            return base_number if base_number > 0 else None
        except ValueError:
            pass
    
    return None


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
    location: Optional[str] = Field(None, description="Location for plan recommendation: 'Dubai' for DHA plans, 'Abu Dhabi' for DOH plans")


class ScanAndRecommendNetworkJSONRequest(BaseModel):
    """JSON request body for scan-and-recommend-network endpoint"""
    tobFiles: List[TOBFileData]
    total_members: Optional[int] = Field(None, description="Total number of members. If total_members is 1 or 2 (Individual), product is set to 'Maxwell' and claim handler is taken from TOB (defaults to MEDNET if not found)")
    manual: Optional[bool] = Field(None, description="Manual mode: true to use defaults (maxmed, MEDNET) without TOB, false to upload TOB and process normally")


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
    
    # Validate PDF header after decoding — but don't fail early for image-based or encoded PDFs.
    if not file_bytes.startswith(b'%PDF'):
        # Safely convert binary preview to hex for debug (avoid encoding issues)
        preview_hex = file_bytes[:20].hex() if len(file_bytes) >= 20 else file_bytes.hex()
        print(f"DEBUG: Decoded file '{filename}' does not start with '%PDF' (hex: {preview_hex}). Continuing — will attempt image-based/Textract processing.")
    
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
            
            # Validate PDF header (PDF files start with %PDF). If missing, log and continue
            if not file_bytes.startswith(b'%PDF'):
                preview_hex = file_bytes[:20].hex() if len(file_bytes) >= 20 else file_bytes.hex()
                print(f"DEBUG: File fetched from URL '{url}' does not start with '%PDF' (hex: {preview_hex}). Continuing — will attempt image-based/Textract processing.")
            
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


_NO_COMPANY_RE = re.compile(r"(?i)^\s*$|\bnot\b|unknown|\bn/?a\b|\bnone\b|unspecified")


def _is_cigna_tob(company_name: Optional[str], text: Optional[str]) -> bool:
    """Cigna is the insurer: named as the company, or (no company named) mentioned at least twice in the text."""
    company = (company_name or "").strip()
    if "cigna" in company.lower():
        return "flex" not in company.lower()
    if company and not _NO_COMPANY_RE.search(company):
        return False
    return len(re.findall(r"(?i)\bcigna\b", text or "")) >= 2


async def _process_file_for_network_recommendation(file: UploadFile, db: Session, extracted_text: Optional[str] = None) -> NetworkRecommendationResponse:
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

        # Validate PDF header — if missing, log and continue (we'll attempt Textract OCR)
        if not content.startswith(b'%PDF'):
            preview_hex = content[:20].hex() if len(content) >= 20 else content.hex()
            print(f"DEBUG: Uploaded file '{file.filename}' does not start with '%PDF' (hex: {preview_hex}). Continuing — will attempt image-based/Textract processing.")
        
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
        
        # Extract images from PDF (scan first 2 pages for logos; also scan last page for footer logos)
        images = []
        try:
            images = company_detector.extract_images_from_pdf(temp_file_path, max_images=5, max_pages=2)
            if len(images) < 5:
                remaining = 5 - len(images)
                footer_images = company_detector.extract_images_from_pdf(
                    temp_file_path, max_images=remaining, max_pages=1, from_end=True
                )
                if footer_images:
                    images.extend(footer_images)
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
            # If full extracted_text is provided use that (covers image-based or encrypted PDFs)
            # and treat it as primary input for first-two-page header checks.
            if extracted_text:
                llm_input_text = extracted_text
                header_scan_text = extracted_text
            else:
                # Extract text from first two pages for LLM/header analysis.
                import fitz
                pdf_doc = fitz.open(temp_file_path)
                if len(pdf_doc) > 0:
                    pages = [pdf_doc[i].get_text() for i in range(min(2, len(pdf_doc)))]
                    llm_input_text = "\n".join(pages)
                else:
                    llm_input_text = ""
                header_scan_text = llm_input_text
                pdf_doc.close()

            if llm_input_text:
                # Business rule: force Maxmed only if BOTH MaxHealth and Maxmed are
                # present in first-two-page header text.
                header_text_lower = (header_scan_text or "").lower()
                has_maxhealth = ("maxhealth" in header_text_lower or "max health" in header_text_lower)
                has_maxmed = ("maxmed" in header_text_lower or "max med" in header_text_lower)
                has_maxglobal = ("maxglobal" in header_text_lower or "max global" in header_text_lower)
                has_maxflex = ("maxflex" in header_text_lower or "max flex" in header_text_lower)
                has_maxwell = ("maxwell" in header_text_lower or "max well" in header_text_lower)

                if has_maxhealth and has_maxglobal:
                    print("DEBUG: MaxHealth+Maxglobal header rule applied (both found in first two pages). Forcing product to Maxglobal.")
                    return NetworkRecommendationResponse(
                        recommended_network="Maxglobal",
                        confidence="high",
                        reason="Detected both 'MaxHealth' and 'Maxglobal' in first-two-page header/summary text. Product set to Maxglobal.",
                        company_name=None,
                        detected_type="company",
                        detected_from="header_text",
                        extracted_text_preview=(llm_input_text[:200] + '...') if len(llm_input_text) > 200 else llm_input_text
                    )

                if has_maxhealth and has_maxmed:
                    print("DEBUG: MaxHealth+Maxmed header rule applied (both found in first two pages). Forcing product to Maxmed.")
                    return NetworkRecommendationResponse(
                        recommended_network="Maxmed",
                        confidence="high",
                        reason="Detected both 'MaxHealth' and 'Maxmed' in first-two-page header/summary text. Product set to Maxmed.",
                        company_name=None,
                        detected_type="company",
                        detected_from="header_text",
                        extracted_text_preview=(llm_input_text[:200] + '...') if len(llm_input_text) > 200 else llm_input_text
                    )

                if has_maxhealth and has_maxflex:
                    print("DEBUG: MaxHealth+Maxflex header rule applied (both found in first two pages). Forcing product to Maxflex.")
                    return NetworkRecommendationResponse(
                        recommended_network="Maxflex",
                        confidence="high",
                        reason="Detected both 'MaxHealth' and 'Maxflex' in first-two-page header/summary text. Product set to Maxflex.",
                        company_name=None,
                        detected_type="company",
                        detected_from="header_text",
                        extracted_text_preview=(llm_input_text[:200] + '...') if len(llm_input_text) > 200 else llm_input_text
                    )

                if has_maxhealth and has_maxwell:
                    print("DEBUG: MaxHealth+Maxwell header rule applied (both found in first two pages). Forcing product to Maxwell.")
                    return NetworkRecommendationResponse(
                        recommended_network="Maxwell",
                        confidence="high",
                        reason="Detected both 'MaxHealth' and 'Maxwell' in first-two-page header/summary text. Product set to Maxwell.",
                        company_name=None,
                        detected_type="individual",
                        detected_from="header_text",
                        extracted_text_preview=(llm_input_text[:200] + '...') if len(llm_input_text) > 200 else llm_input_text
                    )

                # Use LLM to detect product from text (run in thread pool to avoid blocking)
                llm_product_result = await asyncio.to_thread(_detect_product_with_llm, llm_input_text)
                if llm_product_result:
                    print(f"DEBUG: LLM detected product: {llm_product_result}")
                    if (
                        str(llm_product_result.get('product') or 'Maxmed').lower() == "maxmed"
                        and _is_cigna_tob(llm_product_result.get('company_name'), llm_input_text)
                    ):
                        print("DEBUG: Cigna TOB without SmartCare/Cigna Flex keywords -> product Maxglobal")
                        llm_product_result = {
                            **llm_product_result,
                            'product': 'Maxglobal',
                            'company_name': 'Cigna',
                            'reason': f"Insurer is Cigna, so product is Maxglobal. {llm_product_result.get('reason') or ''}".strip(),
                        }
                    return NetworkRecommendationResponse(
                        recommended_network=llm_product_result.get('product', 'Maxmed'),
                        confidence=llm_product_result.get('confidence', 'medium'),
                        reason=llm_product_result.get('reason', 'Product detected via LLM text analysis'),
                        company_name=llm_product_result.get('company_name'),
                        detected_type=llm_product_result.get('detected_type', 'company'),
                        detected_from="llm_text",
                        extracted_text_preview=(llm_input_text[:200] + '...') if len(llm_input_text) > 200 else llm_input_text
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


@router.get("/insurers", response_model=Dict[str, Any])
async def get_insurers(
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Get list of all active insurers from the database
    
    Returns:
        Dictionary with 'insurers' list containing insurer ID and name
    """
    from sqlalchemy import text
    
    try:
        query = text("""
            SELECT ID, InsurerName
            FROM dbo.Insurers
            WHERE IsArchived = 0
            ORDER BY InsurerName
        """)
        
        result = sql_server_db.execute(query)
        insurers = result.fetchall()
        
        insurers_list = [
            {
                "id": insurer[0],
                "name": insurer[1]
            }
            for insurer in insurers
        ]
        
        return {
            "total": len(insurers_list),
            "insurers": insurers_list
        }
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to retrieve insurers: {str(e)}"
        )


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
        # Attempt to pre-extract text once (useful for image-based PDFs so LLM gets full OCR)
        await upload_file.seek(0)
        extracted_text_for_reuse = None
        try:
            content = await upload_file.read()
            with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf', mode='w+b') as temp_file:
                temp_file.write(content)
                temp_file.flush()
                temp_file_path = temp_file.name

            extracted_text_for_reuse = _extract_text_from_first_two_pages(temp_file_path, max_pages_for_image_pdf=3)
            print(f"DEBUG: Extracted text once for reuse ({len(extracted_text_for_reuse)} chars) - will pass to network detection and policy holder type")
            os.unlink(temp_file_path)
        except Exception as e:
            print(f"DEBUG: Could not pre-extract text for reuse: {e}. Functions will extract independently.")

        result = await _process_file_for_network_recommendation(upload_file, db, extracted_text=extracted_text_for_reuse)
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
    # Attempt to pre-extract text for image-based PDFs so LLM gets full OCR
    await file.seek(0)
    extracted_text_for_reuse = None
    try:
        content = await file.read()
        with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf', mode='w+b') as temp_file:
            temp_file.write(content)
            temp_file.flush()
            temp_file_path = temp_file.name

        extracted_text_for_reuse = _extract_text_from_first_two_pages(temp_file_path, max_pages_for_image_pdf=3)
        print(f"DEBUG: Extracted text once for reuse ({len(extracted_text_for_reuse)} chars) - will pass to network detection and policy holder type")
        os.unlink(temp_file_path)
    except Exception as e:
        print(f"DEBUG: Could not pre-extract text for reuse: {e}. Functions will extract independently.")

    result = await _process_file_for_network_recommendation(file, db, extracted_text=extracted_text_for_reuse)
    return NetworkRecommendationWrapperResponse(data=result)


class NetworkDetectionResponse(BaseModel):
    """Response model for network detection from TOB PDF"""
    detected_network: str
    local_network: Optional[str] = None  # Local network tier (e.g., Gold, Platinum, CN, GN, etc.)
    source: str  # "llm" if found via LLM, "pdf" if found via regex, "default" if defaulted
    product: str
    allowed_networks: List[str]
    reason: str
    insurer: Optional[str] = None  # Insurer name (matched to database or "NOT AVAILABLE")
    insurer_id: Optional[int] = None  # Insurer ID from database (null if not matched)
    tpa: Optional[str] = None  # TPA (Third Party Administrator) name if available in PDF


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
    insurer: Optional[str] = None  # Insurer name from TOB (matched to database or "NOT AVAILABLE")
    insurer_id: Optional[int] = None  # Insurer ID from database (null if not matched)
    policy_holder_type: Optional[str] = None  # Policy holder type (Individual, Micro Group, SME Group, etc.)
    target_group_category: Optional[int] = None  # TargetGroupCategory (0, 1, 4, 5, 6, 7)
    policy_holder_type_id: Optional[int] = None  # Policy holder type ID (same as target_group_category)
    policy_holder_type_confidence: Optional[str] = None  # Confidence level (high, medium, low)
    policy_holder_type_reason: Optional[str] = None  # Explanation for policy holder type suggestion
    tpa: Optional[str] = None  # TPA (Third Party Administrator) name if available in PDF


class CombinedTOBAnalysisWrapperResponse(BaseModel):
    """Wrapper response model for combined TOB analysis with data key"""
    data: CombinedTOBAnalysisResponse

class CombinedTOBAnalysisWithCategoryResponse(CombinedTOBAnalysisResponse):
    """Response model for combined TOB analysis with category"""
    category: str  # Category: A, B, C, etc.
    filename: str  # Original filename
    plan_recommendation: Optional[Dict[str, Any]] = None  # Plan recommendation for this category (if available)

class MultipleTOBAnalysisResponse(BaseModel):
    """Response model for multiple TOB analysis results"""
    data: List[CombinedTOBAnalysisWithCategoryResponse]  # Results for each TOB file

class MultipleTOBAnalysisWrapperResponse(BaseModel):
    """Wrapper response model for multiple TOB analysis with results key"""
    results: MultipleTOBAnalysisResponse  # Results for each TOB file


# Separates first-page OCR text appended after the selectable text. That block is page 1 only,
# so category sections must not absorb it just because they run to the end of the document.
FIRST_PAGE_OCR_MARKER = "[[FIRST PAGE OCR]]"


def _extract_text_from_first_two_pages(file_path: str, max_pages_for_image_pdf: int = 3) -> str:
    """
    Extract text from PDF for LLM analysis (network detection).
    Network information can be on various pages in TOB documents.
    
    **IMPORTANT: For image-based PDFs, extracts ALL pages (not limited to max_pages_for_image_pdf)
    because network information might be on later pages. The parameter is kept for backward compatibility.**
    
    Handles both text-based and image-based PDFs:
    - For text-based PDFs: Uses PyMuPDF directly (extracts all pages for better LLM analysis)
    - For image-based PDFs: Falls back to AWS Textract OCR (extracts ALL pages - not limited)
    - For encrypted/obfuscated PDFs: Detects garbled text and falls back to OCR
    
    This matches the behavior of TOBBenefitExtractionService.extract_text_from_pdf()
    """
    try:
        import fitz  # PyMuPDF
    except ImportError:
        raise HTTPException(
            status_code=500,
            detail="PyMuPDF is required for PDF text extraction. Please install PyMuPDF."
        )
    
    def _is_text_garbled(text: str) -> bool:
        """
        Detect if extracted text appears to be garbled (encrypted PDF with bad encoding).
        Garbled PDFs typically have:
        - Unusual unicode characters mixed with special symbols
        - Patterns like ">DBH<$IJ@H$" or similar
        - Very high ratio of non-ASCII characters
        - Non-readable character sequences
        - Low ratio of common English words
        - Very high ratio of repeated characters
        """
        if not text or len(text) < 50:
            return False
        
        # Count non-ASCII and suspicious characters
        non_ascii_count = sum(1 for c in text if ord(c) > 127)
        suspicious_chars = sum(1 for c in text if c in r'><$@#%^&*()[]{}|\\')
        
        total_chars = len(text)
        non_ascii_ratio = non_ascii_count / total_chars if total_chars > 0 else 0
        suspicious_ratio = suspicious_chars / total_chars if total_chars > 0 else 0
        
        # Check 1: High ratio of non-ASCII and suspicious characters
        # If more than 20% non-ASCII OR more than 15% suspicious characters, likely garbled
        is_likely_garbled = (non_ascii_ratio > 0.20) or (suspicious_ratio > 0.15)
        
        if is_likely_garbled:
            print(f"DEBUG: Text appears garbled (Check 1) - non_ascii_ratio: {non_ascii_ratio:.2%}, suspicious_ratio: {suspicious_ratio:.2%}")
            return True
        
        # Check 2: Look for patterns like ">DBH<$IJ@H$" (repeated symbol groups)
        import re
        garbled_patterns = [
            r'>[A-Z]{2,4}<\$[A-Z]{2,4}\$',  # Pattern like >DBH<$IJ@H$
            r'[\x80-\xFF]{5,}',              # Long sequences of high bytes
            r'(\d{1,3}[>\$<\|]{1,2}){5,}',  # Patterns like 123>456<789
            r'[>\$<\|@#%^&]{5,}',            # Long sequences of special chars
        ]
        
        for pattern in garbled_patterns:
            if re.search(pattern, text):
                print(f"DEBUG: Text appears garbled (Check 2) - Detected garbled pattern '{pattern}' in extracted text")
                is_likely_garbled = True
                break
        
        if is_likely_garbled:
            return True
        
        # Check 3: Very low ratio of common English words (indicator of corrupted text)
        # Common English words that should appear in any readable document
        common_words = ['the', 'a', 'and', 'to', 'of', 'in', 'is', 'that', 'it', 'for', 'with', 'be', 'on', 'as', 'by', 'or', 'an', 'are', 'at', 'was', 'have', 'has', 'not', 'this', 'from']
        
        text_lower = text.lower()
        text_words = re.findall(r'\b[a-z]{3,}\b', text_lower)  # Get words of 3+ characters
        
        if len(text_words) > 50:  # Only check if we have enough words to analyze
            common_word_count = sum(1 for word in text_words if word in common_words)
            common_word_ratio = common_word_count / len(text_words) if len(text_words) > 0 else 0
            
            # If less than 5% of words are common English words, likely corrupted
            if common_word_ratio < 0.05:
                print(f"DEBUG: Text appears garbled (Check 3) - common_word_ratio: {common_word_ratio:.2%} (too low for readable text)")
                print(f"DEBUG: Sample words extracted: {text_words[:20]}")
                return True
        
        # Check 4: Repeated character sequences (encrypted text often has repetitive patterns)
        # Look for sequences where same char repeats 8+ times
        repeated_char_pattern = r'(.)\1{7,}'
        repeated_sequences = re.findall(repeated_char_pattern, text)
        if len(repeated_sequences) > 5:  # More than 5 long repeated sequences
            print(f"DEBUG: Text appears garbled (Check 4) - Found {len(repeated_sequences)} long repeated character sequences")
            return True
        
        return False
    
    # Step 1: Try extracting text directly from PDF (for text-based PDFs)
    try:
        pdf_doc = fitz.open(file_path)
        total_pages = len(pdf_doc)
        
        if total_pages == 0:
            pdf_doc.close()
            return ""
        
        # Extract text from ALL pages for better LLM analysis (network can be on any page)
        text_parts = []
        
        for page_num in range(total_pages):
            page = pdf_doc[page_num]
            page_text = page.get_text()
            if page_text.strip():
                text_parts.append(page_text)
        
        pdf_doc.close()
        combined_text = "\n\n".join(text_parts)
        
        # If we got substantial text, check if it's garbled or legitimate
        if combined_text.strip() and len(combined_text.strip()) > 100:
            # Check if text looks garbled (encrypted PDF with wrong encoding)
            if _is_text_garbled(combined_text):
                print(f"DEBUG: Extracted text looks garbled ({len(combined_text)} chars). PDF may be encrypted with bad encoding. Using AWS Textract OCR instead...")
                # Fall through to OCR
            else:
                # Text looks good, return it
                # Some PDFs contain a selectable text layer for the benefits
                # but render the summary table (including Network) as an
                # image.  If no recognizable network tier is present, OCR the
                # first page and append that table text before returning.
                network_text_hints = re.search(
                    r"(?i)(?:\bnetwork\s*(?:[:|\-]|\r?\n)\s*"
                    r"(?:silver\s+premium|silver\s+classic|gold|green|emerald|"
                    r"platinum|diamond|royal))",
                    combined_text,
                )
                # OCR the first page when available.  This is necessary for
                # hybrid PDFs where the benefits have a text layer but the
                # summary table is an embedded image; the presence of words
                # like "Gold" elsewhere in the benefits text is not enough to
                # prove that the network row was extracted.
                if textract_parser.client:
                    try:
                        import fitz

                        ocr_doc = fitz.open(file_path)
                        if len(ocr_doc) > 0:
                            page_pixmap = ocr_doc[0].get_pixmap(
                                matrix=fitz.Matrix(2, 2), alpha=False
                            )
                            page_image = Image.frombytes(
                                "RGB",
                                [page_pixmap.width, page_pixmap.height],
                                page_pixmap.samples,
                            )
                            image_buffer = io.BytesIO()
                            page_image.save(image_buffer, format="PNG")
                            ocr_response = textract_parser.client.detect_document_text(
                                Document={"Bytes": image_buffer.getvalue()}
                            )
                            ocr_lines = [
                                block.get("Text", "").strip()
                                for block in ocr_response.get("Blocks", [])
                                if block.get("BlockType") == "LINE" and block.get("Text", "").strip()
                            ]
                            if ocr_lines:
                                combined_text += f"\n\n{FIRST_PAGE_OCR_MARKER}\n" + "\n".join(ocr_lines)
                                print(
                                    f"DEBUG: Appended first-page OCR text ({len(ocr_lines)} lines) "
                                    "because selectable text had no network tier."
                                )
                        ocr_doc.close()
                    except Exception as ocr_error:
                        print(f"DEBUG: First-page network OCR skipped: {ocr_error}")
                print(f"DEBUG: Successfully extracted {len(combined_text)} characters from text-based PDF ({total_pages} pages)")
                return combined_text
        
        # If no text or very little text, PDF is likely image-based
        print(f"DEBUG: No text extracted from PDF (extracted {len(combined_text)} chars). PDF appears to be image-based. Using AWS Textract OCR...")
        
    except Exception as e:
        print(f"DEBUG: PyMuPDF text extraction failed: {str(e)}. PDF may be image-based. Trying AWS Textract OCR...")
    
    # Step 2: Use AWS Textract for image-based PDFs (OCR) - same approach as extract-benefits endpoint
    try:
        from app.utils.aws_textract import TextractParser
        
        ocr_textract_parser = TextractParser()
        if not ocr_textract_parser.client:
            raise ValueError("AWS Textract client not initialized. Check AWS credentials in environment variables.")
        
        print(f"DEBUG: Using AWS Textract to extract text from image-based or encrypted PDF...")
        
        # For image-based PDFs, prioritize async S3 for speed (20-30s), then fallback to page-by-page OCR
        from app.services.tob_benefit_extraction_service import TOBBenefitExtractionService
        from app.config import settings
        extraction_service = TOBBenefitExtractionService()
        
        textract_result = None
        
        # Strategy 1: Try async S3 API first (faster, 20-30s) if bucket is configured
        if getattr(settings, 'S3_BUCKET_NAME', None) or getattr(settings, 'AWS_S3_BUCKET', None):
            print(f"DEBUG: S3 configured. Trying async Textract API first for faster multi-page processing...")
            try:
                textract_result = extraction_service._extract_text_using_async_api(file_path, ocr_textract_parser.client)
                print(f"DEBUG: Successfully extracted text using async S3 Textract API")
            except Exception as async_error:
                print(f"DEBUG: Async S3 Textract failed: {str(async_error)}. Falling back to page-by-page OCR...")
                textract_result = None  # Reset and try fallback
        
        # Strategy 2: If async S3 unavailable or failed, use page-by-page OCR (slower, 45-50s)
        if not textract_result:
            try:
                print(f"DEBUG: Using page-by-page OCR with rate-limiting (2 workers + exponential backoff)...")
                textract_result = extraction_service._extract_text_from_pdf_as_images(file_path, ocr_textract_parser.client, max_pages=None)
                print(f"DEBUG: Successfully extracted text from all pages using rate-limited OCR")
            except Exception as image_error:
                print(f"DEBUG: Page-by-page OCR failed: {str(image_error)}. Trying analyze_document as fallback...")
                try:
                    # Fallback to analyze_document (processes whole PDF but supports tables/forms)
                    textract_result = ocr_textract_parser.analyze_document(file_path)
                    print(f"DEBUG: AWS Textract analyze_document successful (fallback)")
                except Exception as analyze_error:
                    error_str = str(analyze_error)
                    print(f"DEBUG: AWS Textract analyze_document also failed: {error_str}")
                    raise
        
        if not textract_result:
            raise ValueError("Failed to extract text from PDF using AWS Textract")
        
        # Extract text from Textract result
        extracted_text = textract_result.get("raw_text", "")
        
        if not extracted_text or not extracted_text.strip():
            raise ValueError("AWS Textract extracted no text from PDF. The PDF may be corrupted or unreadable.")
        
        print(f"DEBUG: Successfully extracted {len(extracted_text)} characters from image-based or encrypted PDF using AWS Textract (async S3 or page-by-page OCR)")
        return extracted_text
        
    except Exception as e:
        # If Textract also fails, raise an error
        raise HTTPException(
            status_code=500,
            detail=f"Failed to extract text from PDF (both PyMuPDF and AWS Textract failed): {str(e)}. The PDF may be corrupted, encrypted, or unreadable."
        )


def _safe_sql_server_rollback(sql_server_db: Optional[Session]) -> None:
    """Rollback a poisoned SQL Server session so later queries can proceed."""
    if sql_server_db is None:
        return
    try:
        sql_server_db.rollback()
    except Exception as rollback_err:
        print(f"DEBUG: SQL Server rollback failed: {rollback_err}")


def _load_insurers_cache(sql_server_db: Session) -> Dict[str, tuple]:
    """
    Load all insurers into memory once for fast caching during request.
    Returns dict mapping uppercase insurer name -> (ID, name) tuple
    
    Optimization: Eliminates repeated database queries for insurance matching.
    """
    from sqlalchemy import text
    
    try:
        query = text("""
            SELECT ID, InsurerName
            FROM dbo.Insurers
            WHERE IsArchived = 0
            ORDER BY ID
        """)
        result = sql_server_db.execute(query)
        insurers = {}
        for row in result.fetchall():
            insurer_id, insurer_name = row[0], row[1]
            # Map by uppercase name for case-insensitive lookup
            insurers[insurer_name.upper()] = (insurer_id, insurer_name)
        
        print(f"DEBUG: Loaded {len(insurers)} insurers into cache")
        return insurers
    except Exception as e:
        _safe_sql_server_rollback(sql_server_db)
        print(f"WARNING: Failed to load insurers cache: {e}. Proceeding without cache.")
        return {}


def _map_insurer_to_tpa(insurer_name: Optional[str], local_network: Optional[str] = None) -> Optional[str]:
    """
    Map insurer name to TPA name for network mapping fallback.
    When TPA is not found in PDF, use insurer name to find matching TPA in network_engine.json.
    For Daman specifically, uses local_network to determine old vs new network.
    
    Args:
        insurer_name: Insurer name from database (e.g., "GIG GULF", "AXA Insurance", "Daman")
        local_network: Local network tier name (e.g., "Royal", "Exclusive 1") - used for Daman old/new detection
        
    Returns:
        TPA name that matches network_engine.json keys, or None if no match found
    """
    if not insurer_name:
        return None
    
    insurer_upper = insurer_name.upper().strip()
    insurer_lower = insurer_name.lower().strip()
    
    # Special handling for Daman: determine old vs new network based on local_network
    if "daman" in insurer_lower:
        if local_network:
            local_network_lower = local_network.lower().strip()
            # Daman (New Network) tiers: Royal, Supreme, Grand, Key, Advanced, Primary
            new_network_tiers = ["royal", "supreme", "grand", "key", "advanced", "primary"]
            # Daman (Old Network) tiers: Exclusive 1, Al Aman 3, Comprehensive 2/5, Standard 2, Essential 5/6/8, Al Aseel 5
            old_network_tiers = ["exclusive", "al aman", "comprehensive", "standard", "essential", "al aseel"]
            
            # Check if local_network matches new network tiers
            if any(tier in local_network_lower for tier in new_network_tiers):
                print(f"DEBUG: Detected Daman (New Network) based on local_network '{local_network}'")
                return "Daman (New Network)"
            
            # Check if local_network matches old network tiers
            if any(tier in local_network_lower for tier in old_network_tiers):
                print(f"DEBUG: Detected Daman (Old Network) based on local_network '{local_network}'")
                return "Daman (Old Network)"
            
            print(f"DEBUG: Daman insurer detected but local_network '{local_network}' doesn't match known tiers. Defaulting to Old Network.")
            return "Daman (Old Network)"  # Default to old network if unclear
        else:
            # No local_network provided, default to old network
            print(f"DEBUG: Daman insurer detected but no local_network provided. Defaulting to Old Network.")
            return "Daman (Old Network)"
    
    # Load TPA names from network_engine.json dynamically
    try:
        import json
        import os
        from pathlib import Path
        
        # Get the path to network_engine.json
        current_file = Path(__file__)
        config_dir = current_file.parent.parent / "config" / "network_engine.json"
        network_engine_path = config_dir
        
        if network_engine_path.exists():
            with open(network_engine_path, 'r', encoding='utf-8') as f:
                network_engine_data = json.load(f)
            
            # Get all TPA names from recommendation_map keys
            available_tpa_names = list(network_engine_data.get("recommendation_map", {}).keys())
            
            # Try to match insurer name to TPA name (case-insensitive)
            # First, try exact match (case-insensitive)
            for tpa_name in available_tpa_names:
                tpa_name_upper = tpa_name.upper()
                tpa_name_lower = tpa_name.lower()
                
                # Skip Daman entries (already handled above)
                if "daman" in tpa_name_lower:
                    continue
                
                # Exact match (case-insensitive)
                if insurer_upper == tpa_name_upper:
                    print(f"DEBUG: Mapped insurer '{insurer_name}' to TPA '{tpa_name}' (exact match)")
                    return tpa_name
                
                # Check if insurer name contains TPA name or vice versa
                # Remove common words for better matching
                insurer_words = set(re.findall(r'\b\w+\b', insurer_upper))
                tpa_words = set(re.findall(r'\b\w+\b', tpa_name_upper))
                common_words = {"INSURANCE", "COMPANY", "GROUP", "GULF", "OLD", "NEW", "NETWORK"}
                insurer_key_words = insurer_words - common_words
                tpa_key_words = tpa_words - common_words
                
                # If key words match, it's a good match
                if insurer_key_words and tpa_key_words:
                    if insurer_key_words == tpa_key_words or insurer_key_words.issubset(tpa_key_words) or tpa_key_words.issubset(insurer_key_words):
                        print(f"DEBUG: Mapped insurer '{insurer_name}' to TPA '{tpa_name}' (keyword match)")
                        return tpa_name
                
                # Partial substring match
                if insurer_key_words:
                    for key_word in insurer_key_words:
                        if len(key_word) > 2 and key_word in tpa_name_upper:
                            print(f"DEBUG: Mapped insurer '{insurer_name}' to TPA '{tpa_name}' (partial match: '{key_word}')")
                            return tpa_name
                
                if tpa_key_words:
                    for key_word in tpa_key_words:
                        if len(key_word) > 2 and key_word in insurer_upper:
                            print(f"DEBUG: Mapped insurer '{insurer_name}' to TPA '{tpa_name}' (partial match: '{key_word}')")
                            return tpa_name
        else:
            print(f"DEBUG: network_engine.json not found at {network_engine_path}")
    except Exception as e:
        print(f"DEBUG: Error loading network_engine.json for TPA mapping: {e}")
    
    print(f"DEBUG: No TPA mapping found for insurer '{insurer_name}'")
    return None


# Insurer names that are also ordinary words or broker branding in TOB text.
_INSURER_MENTION_EXCLUDED = {"OTHER / NOT AVAILABLE", "APRIL", "MAXHEALTH", "ORANGE"}


def _most_mentioned_insurer_in_text(text: Optional[str], insurers_cache: Optional[Dict[str, tuple]]) -> Optional[str]:
    """Known insurer named most often in the TOB text (at least twice, no tie), else None."""
    if not text or not insurers_cache:
        return None
    counts: Dict[str, int] = {}
    for name_upper, (_insurer_id, insurer_name) in insurers_cache.items():
        if name_upper in _INSURER_MENTION_EXCLUDED or len(re.sub(r"[^A-Z0-9]", "", name_upper)) < 4:
            continue
        hits = len(re.findall(rf"(?<![A-Za-z0-9]){re.escape(insurer_name)}(?![A-Za-z0-9])", text, re.IGNORECASE))
        if hits >= 2:
            counts[insurer_name] = hits
    if not counts:
        return None
    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
        return None
    return ranked[0][0]


def _match_insurer_name(sql_server_db: Session, extracted_insurer_name: Optional[str], insurers_cache: Optional[Dict[str, tuple]] = None) -> Dict[str, Any]:
    """
    Match extracted insurer name to database insurers
    Uses cache if provided, otherwise falls back to limited SQL queries (optimized version)
    
    Args:
        sql_server_db: Database session
        extracted_insurer_name: Insurer name to match
        insurers_cache: Dict mapping uppercase insurer names to (ID, name) tuples
    
    Returns:
        Dict with 'insurer' (name), 'insurer_id' (ID)
        If no match found, returns 'OTHER / NOT AVAILABLE' insurer (ID: 5)
    """
    if not extracted_insurer_name:
        return {"insurer": None, "insurer_id": None}
    
    from sqlalchemy import text
    import re
    
    # Limit extracted name length to avoid SQL errors
    if len(extracted_insurer_name) > 200:
        extracted_insurer_name = extracted_insurer_name[:200]
        print(f"DEBUG: Truncated insurer name to 200 chars to avoid SQL errors")
    
    # Product-to-insurer mapping
    insurer_name_mapping = {
        "smartcare": "CIGNA",
        "smart care": "CIGNA",
        "cigna smartcare": "CIGNA",
        "cigna smart care": "CIGNA",
        "smartcare by cigna": "CIGNA",
        "smart care by cigna": "CIGNA",
        "SmartCare plan": "CIGNA",
        "smartcare plan": "CIGNA",
        "Smartcare plan": "CIGNA",
        "GLOBALCARE": "LIVA"
    }
    
    extracted_lower = extracted_insurer_name.strip().lower()
    
    # Check if extracted name matches mapped product names (exact match)
    if extracted_lower in insurer_name_mapping:
        mapped_insurer = insurer_name_mapping[extracted_lower]
        print(f"DEBUG: Mapped '{extracted_insurer_name}' to insurer '{mapped_insurer}'")
        
        # Use cache if available
        if insurers_cache:
            if mapped_insurer in insurers_cache:
                insurer_id, insurer_name = insurers_cache[mapped_insurer]
                return {"insurer": insurer_name, "insurer_id": insurer_id}
        
        # Fallback to database
        query_mapped = text("""
            SELECT ID, InsurerName
            FROM dbo.Insurers
            WHERE IsArchived = 0
              AND UPPER(InsurerName) = :insurer_name
        """)
        result_mapped = sql_server_db.execute(query_mapped, {"insurer_name": mapped_insurer.upper()})
        match_mapped = result_mapped.fetchone()
        if match_mapped:
            return {"insurer": match_mapped[1], "insurer_id": match_mapped[0]}
    
    # Check if SmartCare/Cigna keywords (substring match)
    if "smartcare" in extracted_lower or "smart care" in extracted_lower:
        if "cigna" in extracted_lower or extracted_lower.startswith("smart"):
            print(f"DEBUG: Detected SmartCare/Cigna product in '{extracted_insurer_name}', mapping to CIGNA")
            
            if insurers_cache and "CIGNA" in insurers_cache:
                insurer_id, insurer_name = insurers_cache["CIGNA"]
                return {"insurer": insurer_name, "insurer_id": insurer_id}
            
            query_cigna = text("""
                SELECT ID, InsurerName
                FROM dbo.Insurers
                WHERE IsArchived = 0
                  AND UPPER(InsurerName) = 'CIGNA'
            """)
            result_cigna = sql_server_db.execute(query_cigna)
            match_cigna = result_cigna.fetchone()
            if match_cigna:
                return {"insurer": match_cigna[1], "insurer_id": match_cigna[0]}
    
    # Check if just "Cigna"
    if extracted_lower == "cigna" or extracted_lower == "cigna insurance" or extracted_lower == "cigna international":
        print(f"DEBUG: Detected 'Cigna' in '{extracted_insurer_name}', matching to CIGNA")
        
        if insurers_cache and "CIGNA" in insurers_cache:
            insurer_id, insurer_name = insurers_cache["CIGNA"]
            return {"insurer": insurer_name, "insurer_id": insurer_id}
        
        query_cigna_direct = text("""
            SELECT ID, InsurerName
            FROM dbo.Insurers
            WHERE IsArchived = 0
              AND UPPER(InsurerName) LIKE '%CIGNA%'
        """)
        result_cigna_direct = sql_server_db.execute(query_cigna_direct)
        match_cigna_direct = result_cigna_direct.fetchone()
        if match_cigna_direct:
            return {"insurer": match_cigna_direct[1], "insurer_id": match_cigna_direct[0]}
    
    normalized_extracted = extracted_insurer_name.strip().upper()
    
    # **OPTIMIZED: Use cache if provided, otherwise do limited queries**
    if insurers_cache:
        print(f"DEBUG: Searching insurers cache for '{extracted_insurer_name}'")
        
        # Try exact match in cache
        if normalized_extracted in insurers_cache:
            insurer_id, insurer_name = insurers_cache[normalized_extracted]
            print(f"DEBUG: Exact match found in cache for '{extracted_insurer_name}': {insurer_name}")
            return {"insurer": insurer_name, "insurer_id": insurer_id}
        
        # Try partial matches in cache (extracted contains insurer name or vice versa)
        common_words = {
            "AND", "OR", "THE", "CO", "COMPANY", "INSURANCE", "REINSURANCE",
            "NATIONAL", "INTERNATIONAL", "GROUP", "HOLDING", "LLC", "LTD",
            "LIMITED", "TM", "PJSC", "PSC", "DUBAI", "UAE", "EMIRATES",
            "ABU", "DHABI", "SHARJAH", "AJMAN", "HEALTH", "HEALTHCARE",
        }
        # Shared by several insurers (e.g. WATANIA TAKAFUL vs ABU DHABI NATIONAL TAKAFUL),
        # so they must never decide a match on their own.
        generic_insurer_words = {
            "TAKAFUL", "FAMILY", "LIFE", "GENERAL", "ASSURANCE", "MEDICAL", "ISLAMIC",
        }
        extracted_words = set(re.findall(r'\b\w+\b', normalized_extracted)) - common_words
        
        best_match = None
        best_score = 0
        best_has_distinctive = False
        best_is_tied = False
        
        for insurer_name_upper, (insurer_id, insurer_name) in insurers_cache.items():
            if insurer_id == 5:  # Skip NOT AVAILABLE
                continue
            
            # Exact match
            if insurer_name_upper == normalized_extracted:
                print(f"DEBUG: Exact cache match found for '{extracted_insurer_name}': {insurer_name}")
                return {"insurer": insurer_name, "insurer_id": insurer_id}
            
            # Substring matches
            if normalized_extracted in insurer_name_upper or insurer_name_upper in normalized_extracted:
                print(f"DEBUG: Substring match in cache for '{extracted_insurer_name}': {insurer_name}")
                return {"insurer": insurer_name, "insurer_id": insurer_id}
            
            insurer_words = set(re.findall(r'\b\w+\b', insurer_name_upper)) - common_words
            common_keyw = extracted_words & insurer_words
            # Logo OCR often drops the first letter of a stylised brand ("iventa" for VIVENTA).
            for w in insurer_words - common_keyw:
                if w in generic_insurer_words:
                    continue
                if any(len(t) >= 5 and len(w) == len(t) + 1 and w.endswith(t) for t in extracted_words):
                    common_keyw = common_keyw | {w}
            if not common_keyw:
                continue

            distinctive = {w for w in common_keyw if w not in generic_insurer_words and len(w) >= 5}
            score = 0
            for w in common_keyw:
                if w in distinctive:
                    score += 3
                else:
                    score += 1

            if score > best_score:
                best_score = score
                best_match = (insurer_id, insurer_name)
                best_has_distinctive = bool(distinctive)
                best_is_tied = False
            elif score == best_score:
                best_is_tied = True
        
        if best_match and (best_has_distinctive or not best_is_tied):
            insurer_id, insurer_name = best_match
            print(f"DEBUG: Keyword match in cache for '{extracted_insurer_name}': {insurer_name} (score: {best_score})")
            return {"insurer": insurer_name, "insurer_id": insurer_id}
        if best_match:
            print(
                f"DEBUG: Ambiguous keyword match for '{extracted_insurer_name}' "
                f"(only generic words shared by several insurers) - skipping cache match"
            )
    
    # **FALLBACK: If no cache, use optimized single batch query instead of 4-5 queries**
    print(f"DEBUG: No cache match, using batch SQL query for '{extracted_insurer_name}'")
    
    # Single optimized query with UNION for multiple strategies
    query_optimized = text("""
        SELECT TOP 1 ID, InsurerName, 1 AS match_priority
        FROM dbo.Insurers
        WHERE IsArchived = 0 AND UPPER(InsurerName) = :name
        UNION ALL
        SELECT TOP 1 ID, InsurerName, 2
        FROM dbo.Insurers
        WHERE IsArchived = 0 AND UPPER(InsurerName) LIKE :name_partial
        UNION ALL
        SELECT TOP 1 ID, InsurerName, 3
        FROM dbo.Insurers
        WHERE IsArchived = 0 AND :name LIKE '%' + UPPER(InsurerName) + '%'
        ORDER BY match_priority
    """)
    
    try:
        result_optimized = sql_server_db.execute(
            query_optimized,
            {"name": normalized_extracted, "name_partial": f"%{normalized_extracted}%"}
        )
        match_optimized = result_optimized.fetchone()
    except Exception as sql_err:
        _safe_sql_server_rollback(sql_server_db)
        print(f"DEBUG: Batch insurer match query failed for '{extracted_insurer_name}': {sql_err}")
        match_optimized = None
    
    if match_optimized:
        print(f"DEBUG: Batch query match found for '{extracted_insurer_name}': {match_optimized[1]}")
        return {"insurer": match_optimized[1], "insurer_id": match_optimized[0]}
    
    # Return NOT AVAILABLE as fallback
    print(f"DEBUG: No match found for '{extracted_insurer_name}', returning OTHER / NOT AVAILABLE")
    
    if insurers_cache and "OTHER / NOT AVAILABLE" in insurers_cache:
        insurer_id, insurer_name = insurers_cache["OTHER / NOT AVAILABLE"]
        return {"insurer": insurer_name, "insurer_id": insurer_id}
    
    # Fallback query
    query_not_available = text("""
        SELECT ID, InsurerName
        FROM dbo.Insurers
        WHERE ID = 5 AND IsArchived = 0
    """)
    try:
        result_not_available = sql_server_db.execute(query_not_available)
        not_available_insurer = result_not_available.fetchone()
    except Exception as sql_err:
        _safe_sql_server_rollback(sql_server_db)
        print(f"DEBUG: NOT AVAILABLE insurer lookup failed: {sql_err}")
        not_available_insurer = None
    
    if not_available_insurer:
        return {"insurer": not_available_insurer[1], "insurer_id": not_available_insurer[0]}
    else:
        return {"insurer": "NOT AVAILABLE", "insurer_id": None}


def _extract_network_info_with_llm(text: str, allowed_networks: List[str], all_local_networks: List[str]) -> Optional[Dict[str, str]]:
    """
    Use LLM to extract claim handler, local network, insurer, and TPA from PDF text
    Returns dict with 'claim_handler', 'local_network', 'insurer', and 'tpa' keys, or None if LLM is not available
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

1. **Insurer** (Insurance Company Name):
   - Look for the insurance company name that issued this policy
   - Common patterns: Company name in header, footer, policy document title, "Issued by", "Underwritten by", "Insurer:", "Insurance Company:"
   - Examples: "Allianz", "Bupa", "ADNIC", "Cigna", "Daman", "Orient", "Sukoon", "HanseMerkur", "Takaful Emarat", "Nextcare", etc.
   - Extract the EXACT company name as it appears in the document
   - Return null only if you cannot find any insurance company name

2. **Claim Handler** (also called Claim Administrator, TPA, or Network Administrator):
   - Must be one of: NAS, NEURON, MEDNET, MAXNET
   - Look for phrases like "Claim Administrator", "Claims Administrator", "TPA", "Network Administrator", "Administered by"
   - Also check for network names like "NAS General", "CLASSIC NAS", "NAS Network", "NEURON Network", "MEDNET Network"
   - Return the exact value: NAS, NEURON, MEDNET, or MAXNET (all uppercase)

3. **Local Network** (also called Network Tier, Plan Tier, Network Level, Plan Type, or Network Name):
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

4. **TPA** (Third Party Administrator):
   - Look for TPA name or company name that administers claims
   - Common patterns: "TPA:", "Third Party Administrator:", "Administered by", "TPA Name:", "Claims Administrator:", "TPA Company:"
   - Examples: "DubaiCare", "Aafiya TPA", "Mednet", "NAS", "Neuron", etc.
   - Extract the EXACT TPA name as it appears in the document
   - Return null only if you cannot find any TPA information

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
    "insurer": "Allianz" or "Bupa" or "ADNIC" or "Cigna" etc. or null,
    "claim_handler": "NAS" or "NEURON" or "MEDNET" or "MAXNET" or null,
    "local_network": "Cigna Open 3" or "Gold" or "GN" or "Silver" etc. or null,
    "tpa": "DubaiCare" or "Aafiya TPA" or "Mednet" etc. or null,
    "confidence": "high" or "medium" or "low",
    "reason": "Brief explanation of how you found these values, including the exact text you extracted"
}}

**CRITICAL FOR LOCAL_NETWORK:**
- Extract the EXACT value as it appears (e.g., "Cigna Open 3" not "Open 3" or "3")
- Preserve case, spacing, punctuation exactly
- If you see "Plan 3" with "Cigna Open 3", extract "Cigna Open 3"
- Only return null if you are absolutely certain there is NO network tier information in the document

Be precise and extract exactly what you see in the document."""

        # Call LLM (with optional fallback to Gemini when OpenAI/Anthropic fails)
        from app.services.llm_fallback import provider_chain, run_json_llm_chain

        chain = provider_chain(llm_provider, settings)
        executors = {}
        if llm_provider == "openai":
            executors["openai"] = lambda: _call_openai_llm(prompt)
        elif llm_provider == "anthropic":
            executors["anthropic"] = lambda: _call_anthropic_llm(prompt)
        elif llm_provider == "gemini":
            executors["gemini"] = lambda: _gemini_json_for_tobs(prompt, max_output_tokens=800)
        else:
            return None
        if "gemini" in chain and "gemini" not in executors:
            executors["gemini"] = lambda: _gemini_json_for_tobs(prompt, max_output_tokens=800)
        try:
            result = run_json_llm_chain(chain, executors)
        except Exception:
            return None
        
        # Validate and normalize result
        insurer = result.get('insurer')
        claim_handler = result.get('claim_handler')
        local_network = result.get('local_network')
        tpa = result.get('tpa')
        
        # Normalize TPA (preserve original case but strip whitespace)
        if tpa:
            tpa = tpa.strip()
        
        # Validate claim handler is in allowed list
        if claim_handler:
            claim_handler = claim_handler.upper().strip()
            if claim_handler not in allowed_networks:
                print(f"DEBUG: LLM found '{claim_handler}' but it's not in allowed networks {allowed_networks}. Ignoring.")
                claim_handler = None
        
        # Normalize local network and validate against database
        if local_network:
            local_network = _normalize_local_network_candidate(local_network, all_local_networks)
            if not local_network:
                local_network = _extract_local_network_from_network_applicable(text)
                if local_network:
                    print(f"DEBUG: Replaced invalid LLM local_network with Network Applicable value '{local_network}'")

        if local_network:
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
            print(f"DEBUG: LLM extraction result - claim_handler: {claim_handler}, local_network: {local_network}, insurer: {insurer}, tpa: {tpa}, confidence: {result.get('confidence')}, reason: {result.get('reason')}")
            if not local_network:
                print(f"DEBUG: LLM found claim_handler but local_network is null. Will fall back to regex extraction for local_network.")
            return {
                'claim_handler': claim_handler,
                'local_network': local_network,  # Can be None
                'insurer': insurer,  # Include insurer in return
                'tpa': tpa,  # Can be None
                'confidence': result.get('confidence', 'medium'),
                'reason': result.get('reason', '')
            }
        
        # If only local_network found (no claim_handler), still return it
        if local_network:
            print(f"DEBUG: LLM extraction result - claim_handler: {claim_handler}, local_network: {local_network}, insurer: {insurer}, tpa: {tpa}, confidence: {result.get('confidence')}, reason: {result.get('reason')}")
            return {
                'claim_handler': claim_handler,  # Can be None
                'local_network': local_network,
                'insurer': insurer,  # Include insurer in return
                'tpa': tpa,  # Can be None
                'confidence': result.get('confidence', 'medium'),
                'reason': result.get('reason', '')
            }
        
        # If only TPA found, return it
        if tpa:
            print(f"DEBUG: LLM extraction result - insurer: {insurer}, tpa: {tpa}, confidence: {result.get('confidence')}, reason: {result.get('reason')}")
            return {
                'claim_handler': None,
                'local_network': None,
                'insurer': insurer,  # Include insurer in return
                'tpa': tpa,
                'confidence': result.get('confidence', 'medium'),
                'reason': result.get('reason', '')
            }
        
        # If only insurer found, return it
        if insurer:
            print(f"DEBUG: LLM extraction result - insurer: {insurer}, confidence: {result.get('confidence')}, reason: {result.get('reason')}")
            return {
                'claim_handler': None,
                'local_network': None,
                'insurer': insurer,
                'tpa': None,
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

        from app.services.llm_fallback import provider_chain, run_json_llm_chain

        chain = provider_chain(llm_provider, settings)
        executors = {}
        if llm_provider == "openai":
            executors["openai"] = lambda: _call_openai_llm(prompt)
        elif llm_provider == "anthropic":
            executors["anthropic"] = lambda: _call_anthropic_llm(prompt)
        elif llm_provider == "gemini":
            executors["gemini"] = lambda: _gemini_json_for_tobs(prompt, max_output_tokens=800)
        else:
            return None
        if "gemini" in chain and "gemini" not in executors:
            executors["gemini"] = lambda: _gemini_json_for_tobs(prompt, max_output_tokens=800)
        try:
            result = run_json_llm_chain(chain, executors)
        except Exception:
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


def _gemini_json_for_tobs(prompt: str, max_output_tokens: int = 800) -> Dict[str, Any]:
    """Gemini JSON call for analyze-tob network/product prompts (fallback or primary)."""
    from app.services.llm_fallback import gemini_generate_json

    system = (
        "You are an expert at extracting structured information from health insurance documents. "
        "Always return valid JSON only."
    )
    return gemini_generate_json(
        user_prompt=prompt,
        system_instruction=system,
        temperature=0.1,
        max_output_tokens=max_output_tokens,
        response_mime_json=True,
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
        # Allow TOB to detect NAS/NEURON/MEDNET; resolved handler may still default to MEDNET
        return ["NAS", "NEURON", "MEDNET"]
    else:
        # Any other product defaults to MEDNET
        return ["MEDNET"]


def _is_individual_member_count(total_members: Optional[int]) -> bool:
    """Individual policies use Maxwell: 1 or 2 members."""
    return total_members is not None and 1 <= total_members <= 2


def _resolve_maxwell_claim_handler_from_tob(
    network_result,
    sql_server_db: Session,
    default: str = "MEDNET",
) -> Tuple[str, Optional[int], str]:
    """
    For individual Maxwell (1-2 members): use claim handler detected from TOB when valid,
    otherwise fall back to MEDNET.
    """
    detected = (getattr(network_result, "detected_network", None) or "").strip().upper()
    if detected:
        claim_handler_id = ProductService.get_network_id_by_name(sql_server_db, detected)
        if claim_handler_id:
            source = getattr(network_result, "source", None) or "tob"
            print(f"DEBUG: Maxwell individual - using TOB claim handler '{detected}' (source: {source})")
            network_result.detected_network = detected
            return detected, claim_handler_id, source

    default_upper = default.upper()
    claim_handler_id = ProductService.get_network_id_by_name(sql_server_db, default_upper)
    print(f"DEBUG: Maxwell individual - no valid TOB claim handler, defaulting to '{default_upper}'")
    network_result.detected_network = default_upper
    network_result.source = "default"
    return default_upper, claim_handler_id, "default"


def _lookup_maxwell_product_id(
    sql_server_db: Session,
    claim_handler_id: Optional[int],
    claim_handler_name: str,
) -> Optional[int]:
    """Look up Maxwell product ID, trying network-specific folder names first."""
    if claim_handler_id:
        network_name_upper = claim_handler_name.upper()
        for folder in (
            f"MAXWELL - {network_name_upper}",
            f"MAXWELL-{network_name_upper}",
            "MAXWELL",
        ):
            product_obj = ProductService.get_product_by_folder_name_and_network(
                sql_server_db, folder, claim_handler_id
            )
            if product_obj:
                print(
                    f"DEBUG: Found Maxwell product ID {product_obj.ID} "
                    f"(FolderName: '{folder}', Network: {network_name_upper})"
                )
                return product_obj.ID

    product_obj = ProductService.get_product_by_folder_name(sql_server_db, "MAXWELL")
    return product_obj.ID if product_obj else None


async def _suggest_policy_holder_type_from_tob(
    upload_file: UploadFile,
    num_members: Optional[int],
    product: Optional[str],
    detected_type: Optional[str],
    company_name: Optional[str],
    extracted_text: Optional[str] = None  # Optional pre-extracted text to avoid re-extraction
) -> Dict[str, Any]:
    """
    Suggest policy holder type from TOB file
    
    Args:
        upload_file: UploadFile object
        num_members: Number of members if available
        product: Product name (maxwell, maxflex, maxmed, maxglobal)
        detected_type: "individual" or "company"
        company_name: Company name if available
        
    Returns:
        Dict with policy_holder_type, target_group_category, policy_holder_type_id, confidence, reason
    """
    tob_text = None
    # Use pre-extracted text if provided, otherwise extract it
    if extracted_text is not None:
        tob_text = extracted_text
        print(f"DEBUG: Using pre-extracted text for policy holder type detection ({len(extracted_text)} chars)")
    else:
        try:
            await upload_file.seek(0)
            # Read first few pages for policy holder type detection
            with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf') as tmp_file:
                content = await upload_file.read()
                tmp_file.write(content)
                tmp_file_path = tmp_file.name
            
            tob_text = _extract_text_from_first_two_pages(tmp_file_path, max_pages_for_image_pdf=3)
            os.unlink(tmp_file_path)
            await upload_file.seek(0)
        except Exception as e:
            print(f"DEBUG: Could not extract TOB text for policy holder type: {e}")
            tob_text = ""
    
    # Prefer an explicit member count in the TOB over broad words such as
    # "individual" that may appear in benefit descriptions.  For example,
    # this document contains a Total Members row with 16 members.
    if num_members is None:
        extracted_member_count = PolicyHolderTypeService.extract_member_count_from_tob(
            tob_text or ""
        )
        if extracted_member_count is not None:
            num_members = extracted_member_count
            print(
                f"DEBUG: Extracted member count {num_members} from TOB; "
                "using it for policy-holder classification."
            )

    return PolicyHolderTypeService.suggest_policy_holder_type(
        num_members=num_members,
        product=product,
        detected_type=detected_type,
        tob_text=tob_text,
        company_name=company_name
    )


def _create_upload_file_from_bytes(file_bytes: bytes, filename: str) -> UploadFile:
    """Create an UploadFile from cached bytes (avoids multiple reads)"""
    file_obj = io.BytesIO(file_bytes)
    return UploadFile(file=file_obj, filename=filename)


def _get_external_plan_api_url() -> str:
    """Get external plan API URL from environment/settings (no hardcoded default)."""
    return (getattr(settings, "EXTERNAL_PLAN_API_URL", None) or "").strip()


async def _call_external_plan_api(claim_handler_id: int, product_id: int) -> Dict[str, Any]:
    """Call the external plan API and return JSON response."""
    url = _get_external_plan_api_url()
    if not url:
        raise HTTPException(
            status_code=500,
            detail="EXTERNAL_PLAN_API_URL is not set (configure via environment)",
        )
    headers = {"Content-Type": "application/json"}
    payload = {"NetworkID": claim_handler_id, "ProductID": product_id}
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            return response.json()
    except httpx.HTTPStatusError as e:
        print(f"Warning: External plan API returned {e.response.status_code}: {e.response.text}")
        return {}
    except httpx.HTTPError as e:
        print(f"Warning: Failed to call external plan API: {str(e)}")
        return {}


def _get_external_api_items(external_response: Any) -> List[Dict[str, Any]]:
    """Extract items array from external API response."""
    if isinstance(external_response, dict):
        data = external_response.get("data")
        if isinstance(data, dict):
            items = data.get("items")
            if isinstance(items, list):
                return items
        if isinstance(data, list):
            return data
        if "items" in external_response:
            items = external_response.get("items")
            if isinstance(items, list):
                return items
    elif isinstance(external_response, list):
        return external_response
    return []


def _search_category_in_tob(text: str, category: str) -> bool:
    """
    Search for a specific category (A, B, C, etc.) in TOB text.
    
    Args:
        text: Extracted text from TOB PDF
        category: Category to search for (e.g., "A", "B", "C")
    
    Returns:
        True if category is found in TOB, False otherwise
    """
    if not text or not category:
        return False
    
    # Normalize category
    category_upper = category.upper().strip()
    
    # Normalize text to uppercase for matching
    text_upper = text.upper()
    
    # Search patterns for category mentions in TOB
    # Common patterns: "Category A", "Plan A", "Option A", "Plan Category A", etc.
    search_patterns = [
        # Most common patterns first
        rf'CATEGORY\s+{re.escape(category_upper)}(?:\s|$|\n)',  # "CATEGORY A" followed by space, end, or newline
        rf'\bCATEGORY\s+{re.escape(category_upper)}\b',  # "Category A" with word boundaries
        rf'\bPLAN\s+{re.escape(category_upper)}\b',  # "Plan A"
        rf'\bOPTION\s+{re.escape(category_upper)}\b',  # "Option A"
        rf'\bPLAN\s+CATEGORY\s+{re.escape(category_upper)}\b',  # "Plan Category A"
        rf'\bPLAN\s+TYPE\s+{re.escape(category_upper)}\b',  # "Plan Type A"
        rf'\b{re.escape(category_upper)}\s+PLAN\b',  # "A Plan"
        rf'\b{re.escape(category_upper)}\s+CATEGORY\b',  # "A Category"
        rf'\b{re.escape(category_upper)}\s+OPTION\b',  # "A Option"
        rf'PLANCATEGORYID["\']?\s*[:=]\s*{ord(category_upper) - ord("A") + 1}',  # JSON/API format
        # Additional patterns for variations
        rf'PLAN\s+{re.escape(category_upper)}\s+(?:HEALTHCARE|INSURANCE|BENEFITS)',  # "Plan A Healthcare"
        rf'{re.escape(category_upper)}\s+PLAN\s+(?:HEALTHCARE|INSURANCE|BENEFITS)',  # "A Plan Healthcare"
    ]
    
    for pattern in search_patterns:
        try:
            if re.search(pattern, text_upper):
                print(f"DEBUG: Found category '{category}' in TOB text using pattern: {pattern}")
                return True
        except Exception as e:
            print(f"DEBUG: Error searching pattern '{pattern}': {e}")
            continue
    
    # Additional fallback: Check if category appears near common TOB keywords
    # This handles cases where category might be formatted differently
    category_context_patterns = [
        rf'{re.escape(category_upper)}\s+(?:HEALTHCARE|INSURANCE|BENEFITS|COVERAGE|PLAN|OPTION)',
        rf'(?:HEALTHCARE|INSURANCE|BENEFITS|COVERAGE|PLAN|OPTION)\s+{re.escape(category_upper)}',
        rf'INDEMNITY\s+LIMIT.*?{re.escape(category_upper)}',  # Category near indemnity limit
        rf'{re.escape(category_upper)}.*?INDEMNITY\s+LIMIT',  # Category before indemnity limit
        rf'NETWORK.*?{re.escape(category_upper)}',  # Category near network info
        rf'{re.escape(category_upper)}.*?NETWORK',  # Category before network info
    ]
    
    for pattern in category_context_patterns:
        try:
            if re.search(pattern, text_upper, re.DOTALL):
                print(f"DEBUG: Found category '{category}' in TOB text using context pattern: {pattern}")
                return True
        except Exception as e:
            print(f"DEBUG: Error searching context pattern '{pattern}': {e}")
            continue
    
    print(f"DEBUG: Category '{category}' not found in TOB text using any pattern")
    return False


def _get_available_categories_from_tob_text(text: str) -> List[str]:
    """
    Detect available category headers from TOB text (e.g. Cat A, Cat B, Category 1, Category 2).
    Returns a list of normalized single-letter categories found (e.g. ["A", "B"]).
    """
    if not text or not text.strip():
        return []
    text_upper = text.upper()
    found_letters = set()
    # Cat A, Cat B, Cat C (with optional space)
    for m in re.finditer(r'\bCAT\s*([A-Z])\b', text_upper):
        found_letters.add(m.group(1))
    # Category A, Category B, Category C
    for m in re.finditer(r'\bCATEGORY\s+([A-Z])\b', text_upper):
        found_letters.add(m.group(1))
    # Category 1 -> A, Category 2 -> B, Category 3 -> C
    for m in re.finditer(r'\bCATEGORY\s+([1-9])\b', text_upper):
        num = int(m.group(1))
        if 1 <= num <= 26:
            found_letters.add(chr(ord('A') + num - 1))
    # CAT 1, CAT 2, CAT 3
    for m in re.finditer(r'\bCAT\s+([1-9])\b', text_upper):
        num = int(m.group(1))
        if 1 <= num <= 26:
            found_letters.add(chr(ord('A') + num - 1))
    # Class A, Class B
    for m in re.finditer(r'\bCLASS\s+([A-Z])\b', text_upper):
        found_letters.add(m.group(1))
    # Plan A, Option A (common in TOB headers)
    for m in re.finditer(r'\b(?:PLAN|OPTION)\s+([A-Z])\b', text_upper):
        found_letters.add(m.group(1))
    # Sort for consistent ordering (first available = smallest letter)
    result = sorted(found_letters)
    if result:
        print(f"DEBUG: Detected available categories in TOB: {result}")
    return result


def _resolve_payload_category_to_tob_category(
    payload_category: Optional[str],
    available_categories: List[str],
) -> Optional[str]:
    """
    Map payload category (e.g. "Category B", "Cat B", "B") to a TOB category.
    If payload category is not in available_categories, return first available.
    Returns None only if available_categories is empty.
    """
    if not available_categories:
        return None
    if not payload_category or not str(payload_category).strip():
        return available_categories[0]
    raw = str(payload_category).strip().upper()
    # Normalize to single letter: "Category B" -> "B", "Cat B" -> "B", "B" -> "B", "Category 2" -> "B"
    letter = None
    if len(raw) == 1 and raw.isalpha():
        letter = raw
    else:
        m = re.match(r'^(?:CAT(?:EGORY)?|CLASS|PLAN|OPTION)?\s*([A-Z])\s*$', raw)
        if m:
            letter = m.group(1)
        else:
            m = re.match(r'^(?:CAT(?:EGORY)?|CAT)?\s*([1-9])\s*$', raw)
            if m:
                num = int(m.group(1))
                if 1 <= num <= 26:
                    letter = chr(ord('A') + num - 1)
        if not letter:
            letter = raw[0] if raw else None
    if letter and letter in available_categories:
        print(f"DEBUG: Mapped payload category '{payload_category}' to TOB category '{letter}'")
        return letter
    # Fallback: first available category
    fallback = available_categories[0]
    print(f"DEBUG: Payload category '{payload_category}' not in TOB categories {available_categories}; using first available '{fallback}'")
    return fallback


def _extract_local_network_from_table_layout(text: str, category: str, all_local_networks: List[str]) -> Optional[str]:
    """
    Extract local network from columnar table layout (e.g. Sukoon TOB).

    Sukoon "Medical Providers / Network" rows often look like (PyMuPDF reading order):
      Medical Providers
      Network
      Category A / B / C / D
      ...
      Premium
      Edge
      Signature
      Advance
    so values are several lines below the header, without a trailing "Network" word.
    """
    if not text or not category or not str(category).strip():
        return None
    cat = str(category).strip().upper()
    if len(cat) != 1 or not cat.isalpha():
        return None
    cat_idx = _get_category_position_in_segment(text, cat)

    text_lower = text.lower()
    if "medical provider" not in text_lower:
        return None

    # Known Sukoon/Oman-style provider network labels (longer phrases first)
    tier_names = [
        "signature network",
        "edge network",
        "standard network",
        "comprehensive plus",
        "premium network",
        "advance network",
        "basic network",
        "signature",
        "premium",
        "advance",
        "edge",
        "basic",
        "standard",
    ]
    db_nets = [n for n in (all_local_networks or []) if n and len(n) > 2]
    lines = text.split("\n")

    for i, line in enumerate(lines):
        if "medical provider" not in line.lower():
            continue
        # Table header is a short label ("Medical Providers"), not prose mentioning providers
        header = line.strip()
        if len(header) > 40 or not re.match(r"(?i)^medical\s+providers?\b", header):
            continue

        # Scan a wider window: header row + following value rows
        window_lines = lines[i : min(i + 16, len(lines))]
        window_text = "\n".join(window_lines)
        window_lower = window_text.lower()

        # Sukoon network row: Premium / Edge / Signature / Advance (with or without "Network")
        primary_tiers = ("premium", "edge", "signature", "advance")
        primary_hits = [t for t in primary_tiers if re.search(rf"\b{t}\b", window_lower)]
        if len(primary_hits) < 2:
            # Not the Sukoon Medical Providers network row — try next header
            continue

        matches_with_pos: List[Tuple[int, str]] = []

        for db_net in db_nets:
            idx = window_lower.find(db_net.lower())
            if idx >= 0:
                matches_with_pos.append((idx, db_net))

        # Collect only known network labels in this window (order = category columns)
        for tier in tier_names:
            for m in re.finditer(rf"\b{re.escape(tier)}\b", window_text, re.IGNORECASE):
                phrase = m.group(0).strip()
                if phrase.lower() in ("network", "networks"):
                    continue
                if any(existing[1].lower() == phrase.lower() for existing in matches_with_pos):
                    continue
                if any(
                    phrase.lower() != existing[1].lower()
                    and phrase.lower() in existing[1].lower()
                    for existing in matches_with_pos
                ):
                    continue
                matches_with_pos = [
                    existing
                    for existing in matches_with_pos
                    if not (
                        existing[1].lower() != phrase.lower()
                        and existing[1].lower() in phrase.lower()
                    )
                ]
                matches_with_pos.append((m.start(), phrase))

        matches_with_pos.sort(key=lambda x: x[0])
        ordered: List[str] = []
        seen = set()
        for _, phrase in matches_with_pos:
            key = phrase.lower().strip()
            key_norm = re.sub(r"\s+network$", "", key).strip()
            if key_norm in seen:
                continue
            if key_norm in ("network", "networks", "tariff", "settlement", "standard", "basic"):
                # Ignore non-column noise; Sukoon columns are Premium/Edge/Signature/Advance
                # (standard/basic only kept if no primary tiers were found — already gated above)
                if key_norm in ("standard", "basic") and len(primary_hits) >= 2:
                    continue
                if key_norm in ("network", "networks", "tariff", "settlement"):
                    continue
            seen.add(key_norm)
            ordered.append(phrase)

        # Prefer the ordered primary Sukoon labels when present
        primary_ordered = []
        primary_seen = set()
        for phrase in ordered:
            key_norm = re.sub(r"\s+network$", "", phrase.lower().strip())
            if key_norm in primary_tiers and key_norm not in primary_seen:
                primary_seen.add(key_norm)
                primary_ordered.append(phrase)
        if len(primary_ordered) >= 2:
            ordered = primary_ordered

        if len(ordered) >= 2:
            sel_idx = min(cat_idx, len(ordered) - 1)
            result = ordered[sel_idx]
            print(
                f"DEBUG: Table layout - category '{category}' -> '{result}' "
                f"(from {ordered})"
            )
            return result
        if len(ordered) == 1 and cat_idx == 0:
            result = ordered[0]
            print(f"DEBUG: Table layout - category '{category}' -> '{result}' (single match)")
            return result

    return None


def _get_category_position_in_segment(text: str, category: str) -> int:
    """
    Resolve the category's zero-based position within the current text segment.
    This keeps Cat C / Cat D sections aligned to columns 0 / 1 when a segment only
    contains categories C and D.
    """
    cat = (category or "").strip().upper()
    if len(cat) != 1 or not cat.isalpha():
        return 0

    available_categories = _get_available_categories_from_tob_text(text or "")
    if cat in available_categories:
        idx = available_categories.index(cat)
        print(f"DEBUG: Category '{category}' position in segment {available_categories}: {idx}")
        return idx

    return ord(cat) - ord("A")


def _extract_ordered_local_network_candidates(text: str) -> List[str]:
    """Return tier/network candidates in first-appearance order from a row or text window."""
    if not text:
        return []

    tier_patterns = [
        r"Silver Premium",
        r"Silver Classic",
        r"Gold",
        r"Green",
        r"Emerald",
        r"Platinum",
        r"Diamond",
        r"Royal",
        r"General Network",
        r"Restricted Network",
        r"Super Restricted Network",
        r"\bCN\+?\b",
        r"\bGN\+?\b",
        r"\bRN\b",
        r"\bSRN\b",
        r"\bN[1-4]\b",
    ]

    matches_with_pos: List[Tuple[int, str]] = []
    for pattern in tier_patterns:
        for match in re.finditer(pattern, text, re.IGNORECASE):
            candidate = (match.group(0) or "").strip()
            if candidate:
                matches_with_pos.append((match.start(), candidate))

    matches_with_pos.sort(key=lambda item: item[0])

    ordered_candidates: List[str] = []
    seen = set()
    for _, candidate in matches_with_pos:
        candidate_key = candidate.upper()
        if candidate_key in seen:
            continue
        seen.add(candidate_key)
        ordered_candidates.append(candidate)

    return ordered_candidates


def _extract_ordered_db_local_network_candidates(text: str, all_local_networks: Optional[List[str]]) -> List[str]:
    """Return exact database local-network matches in first-appearance order."""
    if not text or not all_local_networks:
        return []

    matches_with_pos: List[Tuple[int, str]] = []
    for db_local_network in all_local_networks:
        if not db_local_network:
            continue
        pattern = re.escape(db_local_network.strip())
        for match in re.finditer(pattern, text, re.IGNORECASE):
            matches_with_pos.append((match.start(), db_local_network))

    matches_with_pos.sort(key=lambda item: item[0])

    ordered_candidates: List[str] = []
    seen = set()
    for _, candidate in matches_with_pos:
        candidate_key = candidate.upper().strip()
        if candidate_key in seen:
            continue
        seen.add(candidate_key)
        ordered_candidates.append(candidate)

    return ordered_candidates


def _extract_local_network_from_network_tier_row(
    text: str,
    category: str,
    all_local_networks: Optional[List[str]] = None
) -> Optional[str]:
    """
    Extract category-specific local network from rows like:
    "Network Tier / Type   MedNet SILVER PREMIUM   MedNet GREEN"
    """
    if not text or not category or not str(category).strip():
        return None

    category_idx = _get_category_position_in_segment(text, category)
    label_patterns = [
        r"network\s*tier\s*/\s*type",
        r"network\s*tier",
        r"local\s*network",
        r"network\s*plan",
        r"network\s*type",
    ]

    lines = [l.strip() for l in text.splitlines() if l.strip()]
    for i, line in enumerate(lines):
        if not any(re.search(pattern, line, re.IGNORECASE) for pattern in label_patterns):
            continue

        window = " ".join(lines[i:min(i + 3, len(lines))])
        candidates = _extract_ordered_db_local_network_candidates(window, all_local_networks)
        if not candidates:
            candidates = _extract_ordered_local_network_candidates(window)

        if candidates:
            selected_idx = min(category_idx, len(candidates) - 1)
            selected = _normalize_local_network_candidate(candidates[selected_idx], all_local_networks)
            if selected:
                print(f"DEBUG: Network tier row -> '{selected}' for category '{category}'")
                return selected

    return None


def _extract_local_network_from_category_rows(text: str, category: str) -> Optional[str]:
    """
    Extract local network from "Network - Region" style tables where rows contain
    a network name and a category (e.g., "General Network - Dubai Category A").
    This is common in Orange/Star TOBs.
    """
    if not text or not category or not str(category).strip():
        return None
    cat = str(category).strip().upper()
    if len(cat) != 1 or not cat.isalpha():
        return None

    # Normalize whitespace so lines like "General Network - Dubai\nCategory A" are matched
    normalized = re.sub(r"\s+", " ", text)

    patterns = [
        rf"(?P<network>[A-Za-z][A-Za-z/\- ]+?)\s*-\s*(?:[A-Za-z ]+)?\s*Category\s*{re.escape(cat)}\b",
        rf"(?P<network>[A-Za-z][A-Za-z/\- ]+?)\s*Category\s*{re.escape(cat)}\b",
    ]

    for pattern in patterns:
        for m in re.finditer(pattern, normalized, re.IGNORECASE):
            network = (m.group("network") or "").strip(" -")
            if not network:
                continue
            # Only accept values that explicitly look like a network
            if "network" not in network.lower():
                continue
            network_lower = network.lower()
            if network_lower in ("total", "subtotal"):
                continue
            # If the captured text contains "network", trim to the last "network" word
            if "network" in network_lower:
                idx = network_lower.rfind("network")
                network = network[: idx + len("network")].strip()
            print(f"DEBUG: Category row match - category '{category}' -> '{network}' (pattern: {pattern})")
            return network

    return None


def _extract_local_network_from_network_row(
    text: str,
    all_local_networks: Optional[List[str]] = None,
) -> Optional[str]:
    """Extract a value from a simple ``Network`` label/value row.

    A number of TOBs use a two-column summary table such as::

        Network    Silver Premium

    PyMuPDF may return that as either one line or two consecutive lines.  This
    must be checked before the LLM result because the LLM can mistake a plan
    name or a later network mention for the value in this row.
    """
    if not text:
        return None

    # The value is intentionally not restricted to a fixed list.  Insurers
    # can introduce arbitrary network names, and the database may contain
    # names that are not known by this service yet.
    table_labels = {
        "network", "network type", "network tier", "plan", "coverage type",
        "region", "total members", "area of cover", "policy start date",
        "policy end date", "category",
    }
    lines = [line.strip(" |:\t\r\n") for line in text.splitlines()]

    def normalize(value: str) -> Optional[str]:
        value = re.sub(r"\s+", " ", value).strip(" |,:-\t\r\n")
        # OCR can flatten an entire summary table onto one line, e.g.
        # "Network Silver Premium Coverage Type Optional Telehealth ...".
        # Keep only the value before the next known row label.
        value = re.split(
            r"(?i)\s+(?=(?:coverage\s+type|region|total\s+members|"
            r"area\s+of\s+cover|policy\s+(?:start|end)\s+date|category)\b)",
            value,
            maxsplit=1,
        )[0].strip(" |,:-\t\r\n")
        if not value or value.lower() in table_labels or value.lower() in {
            "refers", "applicable", "list", "hospitals", "providers",
            "tariff", "within", "outside", "member",
        }:
            return None
        # Table-of-contents entries ("Network ....... 3", "Network / Member")
        # and list markers ("d.") are not network names.
        if re.fullmatch(r"\d{1,3}", value) or re.search(r"\.{3,}", value) or len(re.findall(r"[A-Za-z]", value)) < 2:
            return None
        # A PDF often contains prose such as "Network ... shall be covered"
        # in benefit descriptions.  That is not a network-row value.
        if re.search(
            r"(?i)\b(?:shall|will|must|covered|coverage|benefit|subject\s+to|"
            r"condition|evidence|limit|reimbursement| payable|treatment)\b",
            value,
        ):
            return None
        # Prefer the exact database spelling when available.
        for db_network in all_local_networks or []:
            if db_network and db_network.strip().lower() == value.lower():
                return db_network
        # Accept any concise, explicit row value (for example "Provider
        # Select", "Network 7", or a future insurer-specific name).
        if len(value) <= 100 and not re.search(
            r"(?i)^(?:coverage|region|total\s+members|area\s+of\s+cover)\b",
            value,
        ):
            return value
        return None

    for index, line in enumerate(lines):
        if not re.fullmatch(r"(?i)network(?:\s+type|\s+tier)?", line):
            continue
        # A lowercase "network" or one after a hyphenated break ("Out-Of-" / "Network")
        # is a wrapped word inside prose, not a row label.
        previous_line = next((prev for prev in reversed(lines[:index]) if prev), "")
        if line == line.lower() or previous_line.endswith("-"):
            continue
        # OCR/text extraction can put the value on the following line.
        for candidate_line in lines[index + 1:index + 3]:
            value = normalize(candidate_line)
            if value:
                print(f"DEBUG: Simple Network row -> '{value}'")
                return value

    # Also handle a one-line row: "Network Silver Premium" or any other
    # insurer-specific value after the Network label.
    pattern = r"(?im)^\s*Network(?:\s+type|\s+tier)?\s*[:|\-]?\s*(.+?)\s*$"
    match = re.search(pattern, text)
    if match:
        value = normalize(match.group(1))
        if value:
            print(f"DEBUG: Simple Network row -> '{value}'")
            return value

    return None


# Explicit NAS tier labels as printed on ISON / Dubai Insurance TOBs
_NAS_TIER_WITH_CODE_RE = re.compile(
    r"(?:CLASSIC\s+)?NAS\s+"
    r"(?:Super\s+Restricted|Restricted|General|Comprehensive)"
    r"\s*\((?P<code>GN\+|CN\+|SRN|RN|GN|CN)\)",
    re.IGNORECASE,
)
_COMMON_NETWORK_CODES = ("GN+", "CN+", "SRN", "RN", "GN", "CN", "RN1", "RN2", "RN3", "N1", "N2", "N3", "N4")


def _map_network_code_to_db_local_network(
    code: str,
    all_local_networks: Optional[List[str]] = None,
) -> str:
    """Map a tier code like GN/SRN to a DB local_network name when possible."""
    code_norm = (code or "").strip().upper()
    if not code_norm:
        return code_norm
    if all_local_networks:
        paren = f"({code_norm})"
        for db_local_network in all_local_networks:
            if not db_local_network:
                continue
            db_upper = db_local_network.upper()
            if paren in db_upper or db_upper.endswith(f" {code_norm}"):
                return db_local_network
    return code_norm


def _extract_local_network_paired_with_category(
    text: str,
    category: str,
    all_local_networks: Optional[List[str]] = None,
) -> Optional[str]:
    """
    Pair category markers with explicit NAS network labels (e.g. CLASSIC NAS General (GN)).

    PyMuPDF often emits ISON TOB text in this order:
      CLASSIC NAS General (GN)
      ...plan title... Cat A
    so slicing from the Cat heading misses Cat A's network and incorrectly keeps Cat B's
    network (which also appears before its Cat B heading). Premium pages pair them as:
      Enhanced - Category Cat A  CLASSIC NAS General (GN)
    """
    if not text or not category or not str(category).strip():
        return None
    cat = str(category).strip().upper()
    if len(cat) != 1 or not cat.isalpha():
        return None

    cat_marker_re = re.compile(
        rf"(?:Enhanced\s*-\s*)?(?:Category\s+)?(?:CAT(?:EGORY)?|CLASS)\s*{re.escape(cat)}\b",
        re.IGNORECASE,
    )
    cat_markers = list(cat_marker_re.finditer(text))
    nas_labels = list(_NAS_TIER_WITH_CODE_RE.finditer(text))
    if not nas_labels:
        return None

    # Prefer same-line / adjacent pairing (premium census pages)
    for cat_m in cat_markers:
        window_start = max(0, cat_m.start() - 20)
        window_end = min(len(text), cat_m.end() + 120)
        window = text[window_start:window_end]
        nas_m = _NAS_TIER_WITH_CODE_RE.search(window)
        if nas_m:
            mapped = _map_network_code_to_db_local_network(nas_m.group("code"), all_local_networks)
            print(
                f"DEBUG: Paired category '{cat}' with adjacent NAS label "
                f"'{nas_m.group(0).strip()}' -> '{mapped}'"
            )
            return mapped

    if not cat_markers:
        return None

    # Next: nearest NAS label before each Cat marker (typical benefit-page reading order)
    best: Optional[Tuple[int, str]] = None  # (distance, mapped)
    for cat_m in cat_markers:
        for nas_m in nas_labels:
            if nas_m.end() > cat_m.start():
                continue
            distance = cat_m.start() - nas_m.end()
            # Keep pairing local to the same page/section (~2.5k chars)
            if distance > 2500:
                continue
            mapped = _map_network_code_to_db_local_network(nas_m.group("code"), all_local_networks)
            if best is None or distance < best[0]:
                best = (distance, mapped)
                print(
                    f"DEBUG: Paired category '{cat}' with preceding NAS label "
                    f"'{nas_m.group(0).strip()}' (distance={distance}) -> '{mapped}'"
                )
    if best:
        return best[1]

    # Last: nearest NAS label after the Cat marker within a short window
    for cat_m in cat_markers:
        for nas_m in nas_labels:
            if nas_m.start() < cat_m.end():
                continue
            distance = nas_m.start() - cat_m.end()
            if distance > 800:
                continue
            mapped = _map_network_code_to_db_local_network(nas_m.group("code"), all_local_networks)
            print(
                f"DEBUG: Paired category '{cat}' with following NAS label "
                f"'{nas_m.group(0).strip()}' (distance={distance}) -> '{mapped}'"
            )
            return mapped

    return None


def _normalize_local_network_candidate(value: Optional[str], all_local_networks: Optional[List[str]] = None) -> Optional[str]:
    """Normalize and validate a local-network candidate extracted from OCR/LLM text."""
    if not value:
        return None

    candidate = re.sub(r"\s+", " ", str(value)).strip(" |:*-\t\r\n")
    if not candidate:
        return None

    advisory_patterns = [
        r"reserve\s+the\s+right",
        r"update\s+providers?\s+list",
        r"refer\s+to\s+your\s+insurer",
        r"current\s+list",
        r"periodically",
        r"providers?\s+list",
        r"network\s+tariff",
        r"basis\s+of\s+claims",
        r"\bcoins\b",
        r"claims\s+settlement",
    ]
    if any(re.search(pattern, candidate, re.IGNORECASE) for pattern in advisory_patterns):
        return None

    if all_local_networks:
        for db_local_network in all_local_networks:
            if db_local_network and db_local_network.strip().upper() == candidate.upper():
                return db_local_network

    tier_patterns = [
        r"Silver Premium",
        r"Silver Classic",
        r"Gold",
        r"Green",
        r"Emerald",
        r"Platinum",
        r"Diamond",
        r"Royal",
        r"General Network",
        r"Restricted Network",
        r"Super Restricted Network",
        r"\bSignature(?:\s+Network)?\b",
        r"\bPremium(?:\s+Network)?\b",
        r"\bAdvance(?:\s+Network)?\b",
        r"\bEdge(?:\s+Network)?\b",
        r"\bStandard(?:\s+Network)?\b",
        r"\bBasic(?:\s+Network)?\b",
        r"\bPearl\b",
        r"\bRuby\b",
        r"\bDiamond\b",
        r"\bExecutive\b",
        r"\bLimited\b",
        r"Silver Premium",
        r"Silver Classic",
        r"\bCN\+?\b",
        r"\bGN\+?\b",
        r"\bRN\b",
        r"\bSRN\b",
        r"\bN[1-4]\b",
    ]
    if any(re.search(pattern, candidate, re.IGNORECASE) for pattern in tier_patterns):
        # Reject long concatenated table rows that merely contain a tier word
        if len(candidate) > 40 and not re.fullmatch(
            r"(?i)(?:sukoon\s+)?(?:signature|premium|advance|edge|standard|basic)(?:\s+network)?",
            candidate.strip(),
        ):
            return None
        return candidate

    if len(candidate) > 40:
        return None

    return candidate


def _extract_local_network_from_network_applicable(text: str) -> Optional[str]:
    """
    Extract local network from "Network Applicable" row used in some TOBs
    (e.g., Tokio Marine). The value is usually on the same line or next line.
    """
    if not text:
        return None
    table_patterns = [
        r"Network\s+Applicable\*?[^\n|]*\|\s*([^\n|]+)",
        r"Network\s+Applicable\*?\s{2,}([^\n]+)",
    ]
    for pattern in table_patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            val = _normalize_local_network_candidate(match.group(1))
            if val:
                print(f"DEBUG: Network Applicable row -> '{val}' (table pattern)")
                return val
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    # Known tier keywords to look for near "Network Applicable"
    tier_patterns = [
        r"Silver Premium",
        r"Silver Classic",
        r"Gold",
        r"Green",
        r"Emerald",
        r"Platinum",
        r"Diamond",
        r"Royal",
        r"General Network",
        r"Restricted Network",
        r"Super Restricted Network",
        r"\bCN\+?\b",
        r"\bGN\+?\b",
        r"\bRN\b",
        r"\bSRN\b",
        r"\bN[1-4]\b",
    ]
    if any(re.search(pattern, candidate, re.IGNORECASE) for pattern in tier_patterns):
        return candidate

    if len(candidate) > 40:
        return None

    return candidate


def _extract_local_network_from_network_applicable(text: str, category: Optional[str] = None) -> Optional[str]:
    """
    Extract local network from "Network Applicable" row used in some TOBs
    (e.g., Tokio Marine). The value is usually on the same line or next line.
    """
    if not text:
        return None
    category_idx = _get_category_position_in_segment(text, category or "A")
    table_patterns = [
        r"Network\s+Applicable\*?[^\n|]*\|\s*([^\n|]+)",
        r"Network\s+Applicable\*?\s{2,}([^\n]+)",
    ]
    for pattern in table_patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            candidates = _extract_ordered_local_network_candidates(match.group(1))
            if candidates:
                selected_idx = min(category_idx, len(candidates) - 1)
                val = _normalize_local_network_candidate(candidates[selected_idx])
            else:
                val = _normalize_local_network_candidate(match.group(1))
            if val:
                print(f"DEBUG: Network Applicable row -> '{val}' (table pattern)")
                return val
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    for i, line in enumerate(lines):
        if "network applicable" in line.lower():
            # Try to extract a tier keyword from the same line or the next few lines
            window = " ".join(lines[i : min(i + 4, len(lines))])
            window_candidates = _extract_ordered_local_network_candidates(window)
            if window_candidates:
                selected_idx = min(category_idx, len(window_candidates) - 1)
                val = window_candidates[selected_idx].strip()
                print(f"DEBUG: Network Applicable row -> '{val}' (keyword match)")
                return val

            # Same line value (e.g., "Network Applicable: Silver Premium")
            parts = re.split(r"network applicable[:\s]*", line, flags=re.IGNORECASE)
            if len(parts) > 1 and parts[1].strip():
                val = _normalize_local_network_candidate(parts[1].strip())
                if not val:
                    continue
                # Some PDFs include an asterisk in the label (e.g., "Network Applicable*")
                # Treat "*" or empty-ish values as non-values and fall back to next line.
                if val not in ("*", "**", "†", "‡"):
                    print(f"DEBUG: Network Applicable row -> '{val}' (same line)")
                    return val
            # Next line value
            if i + 1 < len(lines):
                val = _normalize_local_network_candidate(lines[i + 1].strip())
                if not val:
                    continue
                if val in ("*", "**", "†", "‡"):
                    continue
                print(f"DEBUG: Network Applicable row -> '{val}' (next line)")
                return val
    return None


def _extract_category_section_from_tob_text(text: str, category: str) -> str:
    """
    Extract the portion of TOB text that corresponds to the given category (e.g. the
    "CATEGORY B" page/section). Used so network detection and LLM see only that category's
    network (e.g. NAS - SRN for Category B) instead of another category's (e.g. NAS - GN from Category A).
    Returns full text if no clear category section is found.
    """
    if not text or not category or not str(category).strip():
        return text or ""
    cat = str(category).strip().upper()
    if len(cat) != 1 or not cat.isalpha():
        return text
    full_text = text
    ocr_block = ""
    marker_idx = text.find(FIRST_PAGE_OCR_MARKER)
    if marker_idx != -1:
        text, ocr_block = text[:marker_idx], text[marker_idx:]
    text_upper = text.upper()
    # Patterns that start the requested category section (e.g. CATEGORY B, Cat B, Class B)
    # "\(?" also accepts bracketed headings such as "Category (A)" (Viventa), which can sit
    # above the Network row while a later "Category A" mention comes after it.
    start_patterns = [
        rf"\bCATEGORY(?:\s+|\s*\(\s*){re.escape(cat)}\b",
        rf"\bCAT(?:\s+|\s*\(\s*){re.escape(cat)}\b",
        rf"\bCAT\s*{re.escape(cat)}\b",
        rf"\bCLASS(?:\s+|\s*\(\s*){re.escape(cat)}\b",
    ]
    # Category 2 -> B, Category 1 -> A, etc.
    cat_num = ord(cat) - ord("A") + 1
    if 1 <= cat_num <= 26:
        start_patterns.append(rf"\bCATEGORY\s+{cat_num}\b")
        start_patterns.append(rf"\bCAT\s+{cat_num}\b")
        # Sukoon and similar TOBs often use "Plan 1/2" or "Option 1/2"
        start_patterns.append(rf"\bPLAN\s+{cat_num}\b")
        start_patterns.append(rf"\bOPTION\s+{cat_num}\b")
        start_patterns.append(rf"\bPACKAGE\s+{cat_num}\b")
    start_idx = None
    for pattern in start_patterns:
        m = re.search(pattern, text_upper, re.IGNORECASE)
        if m:
            start_idx = m.start()
            print(f"DEBUG: Found category '{category}' section at index {start_idx} (pattern: {pattern})")
            break
    if start_idx is None:
        return full_text
    # Find where the next *other* category section starts (so we don't include Cat A in Cat B section)
    # In Cigna SmartCare TOBs, "plan 1", "plan 2", "plan 3" are tier names within a category, not section headers.
    # Do not use PLAN 1/2/3 as end boundaries so the category section includes "plan N" for Cigna override.
    text_lower = text.lower()
    is_cigna_smartcare = "smartcare" in text_lower and "cigna" in text_lower
    # MetLife Care+ plan titles include "Option 1/2" (e.g. "Balanced/Option 1 - Classic")
    # — those are plan names, not category section boundaries.
    is_metlife_care_plus = "metlife" in text_lower or "care+" in text_lower or "care +" in text_lower
    other_letters = [c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if c != cat]
    end_patterns = []
    for c in other_letters:
        end_patterns.append(rf"\bCATEGORY(?:\s+|\s*\(\s*){re.escape(c)}\b")
        end_patterns.append(rf"\bCAT(?:\s+|\s*\(\s*){re.escape(c)}\b")
        end_patterns.append(rf"\bCLASS(?:\s+|\s*\(\s*){re.escape(c)}\b")
    for num in range(1, 27):
        if num != cat_num:
            end_patterns.append(rf"\bCATEGORY\s+{num}\b")
            end_patterns.append(rf"\bCAT\s+{num}\b")
            # Skip PLAN/OPTION/PACKAGE end boundaries for Cigna SmartCare and MetLife Care+
            # so in-category plan names ("plan 1", "Option 1 - Classic") don't truncate the section
            # before the Network row.
            if not ((is_cigna_smartcare and num in (1, 2, 3)) or is_metlife_care_plus):
                end_patterns.append(rf"\bPLAN\s+{num}\b")
                end_patterns.append(rf"\bOPTION\s+{num}\b")
                end_patterns.append(rf"\bPACKAGE\s+{num}\b")
    end_idx = len(text)
    for pattern in end_patterns:
        m = re.search(pattern, text_upper[start_idx + 10:], re.IGNORECASE)  # skip past current heading
        if m:
            candidate = start_idx + 10 + m.start()
            if candidate < end_idx:
                end_idx = candidate
    section = text[start_idx:end_idx]
    if ocr_block and _ocr_block_belongs_to_category(ocr_block, start_patterns, end_patterns):
        section += "\n\n" + ocr_block
    # Too-short slices usually mean a false end boundary (e.g. "Option 1") cut off the Network row.
    # Fall back to full text so Network: Pearl / Silver Premium remain visible.
    if len(section) < 200 or (
        len(section) < 800 and not re.search(r"\bnetwork\b", section, re.IGNORECASE)
    ):
        print(
            f"DEBUG: Category '{category}' section too short/incomplete "
            f"({len(section)} chars); falling back to full TOB text for network extraction"
        )
        return full_text
    print(f"DEBUG: Using category '{category}' section for network extraction ({len(section)} chars)")
    return section


def _ocr_block_belongs_to_category(ocr_block: str, start_patterns: List[str], other_patterns: List[str]) -> bool:
    """Page-1 OCR goes with the category it names; with no category heading at all it is shared."""
    upper = ocr_block.upper()
    if any(re.search(p, upper) for p in start_patterns):
        return True
    return not any(re.search(p, upper) for p in other_patterns)


_CIGNA_PLAN_RE = re.compile(r"\b(?:cigna|smart\s*care)\s*[-–]?\s*plan\s*[-–]?\s*([123])\b", re.IGNORECASE)
_ANY_PLAN_RE = re.compile(r"\bplan\s*[-–]?\s*([123])\b", re.IGNORECASE)


def _cigna_plan_mentions(section_text: str) -> List[int]:
    """Cigna SmartCare plan numbers named in a category section, in order of appearance."""
    found = [int(m.group(1)) for m in _CIGNA_PLAN_RE.finditer(section_text or "")]
    return found or [int(m.group(1)) for m in _ANY_PLAN_RE.finditer(section_text or "")]


def _pick_cigna_plan_number(section_text: str) -> Optional[int]:
    """The plan a category section is about: the most mentioned one, earliest on a tie."""
    mentions = _cigna_plan_mentions(section_text)
    if not mentions:
        return None
    counts = {n: mentions.count(n) for n in set(mentions)}
    return max(counts, key=lambda n: (counts[n], -mentions.index(n)))


def _filter_external_api_items(
    items: List[Dict[str, Any]],
    target_group_category: Optional[str],
    location: Optional[str],
    mapped_network_tier_names: List[str],
    claim_handler_id: int,
    product_id: int,
    category: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Filter external API items based on criteria."""
    if not items:
        return []
    
    today = date.today()
    filtered_items = []
    
    # category param is for frontend only; plans are not filtered by A/B/C
    for item in items:
        item_id = item.get("id", "N/A")
        network_name = item.get("networkName", "")
        
        # Log all plans, especially those with "SILVER CLASSIC" in the name
        if "silver classic" in network_name.lower():
            print(f"DEBUG: [SILVER CLASSIC PLAN] Found plan {item_id} with networkName '{network_name}' - checking filters...")
            print(f"DEBUG: [SILVER CLASSIC PLAN] isArchived={item.get('isArchived')}, planAccessCategory={item.get('planAccessCategory')}, effectiveToDate={item.get('effectiveToDate')}")
            print(f"DEBUG: [SILVER CLASSIC PLAN] targetGroupCategory={item.get('targetGroupCategory')}, productID={item.get('productID')}, networkID={item.get('networkID')}")
        
        if item.get("isArchived", True):
            if "silver classic" in network_name.lower() or category:
                print(f"DEBUG: Filtering out plan {item_id} ({network_name}) - isArchived=True")
            continue
        if item.get("planAccessCategory") != "Public":
            if "silver classic" in network_name.lower() or category:
                print(f"DEBUG: Filtering out plan {item_id} ({network_name}) - planAccessCategory != 'Public'")
            continue
        
        effective_to_date_str = item.get("effectiveToDate")
        if effective_to_date_str:
            try:
                effective_to_date = datetime.strptime(effective_to_date_str, "%d-%b-%Y").date()
                if effective_to_date < today:
                    if "silver classic" in network_name.lower() or category:
                        print(f"DEBUG: Filtering out plan {item_id} ({network_name}) - expired (effectiveToDate: {effective_to_date_str})")
                    continue
            except (ValueError, TypeError):
                continue
        
        if target_group_category:
            item_tgc = (item.get("targetGroupCategory") or "").strip()
            req_tgc = (target_group_category or "").strip()
            if item_tgc != req_tgc and item_tgc.lower() != req_tgc.lower():
                if "silver classic" in network_name.lower() or category:
                    print(f"DEBUG: Filtering out plan {item_id} ({network_name}) - targetGroupCategory mismatch: '{item_tgc}' != '{req_tgc}'")
                continue
        
        if item.get("productID") != product_id or item.get("networkID") != claim_handler_id:
            if "silver classic" in network_name.lower() or category:
                print(f"DEBUG: Filtering out plan {item_id} ({network_name}) - productID/networkID mismatch: productID={item.get('productID')} (expected {product_id}), networkID={item.get('networkID')} (expected {claim_handler_id})")
            continue
        
        # Category (A/B/C) is for frontend only - plans are NOT filtered by planCategoryID
        # Filter only by product, claim handler, local network tier, and location (DHA vs DOH)
        item_plan_category = item.get("category", "")
        network_name = item.get("networkName", "")
        
        # Location filter: Abu Dhabi -> DOH plans only; anything else (e.g. Dubai) -> DHA plans only
        # item_plan_category is the plan's regulatory category (DHA or DOH)
        if location:
            location_lower = location.lower().strip()
            if location_lower in ["abu dhabi", "abudhabi", "abu dhabi emirate"]:
                # Abu Dhabi: fetch DOH plans only
                if "DOH" not in item_plan_category or "DHA" in item_plan_category:
                    if "silver classic" in network_name.lower():
                        print(f"DEBUG: Filtering out plan {item_id} ({network_name}) - location filter (Abu Dhabi): plan category='{item_plan_category}' doesn't match DOH requirement")
                    continue
            else:
                # Non-Abu Dhabi (e.g. Dubai): fetch DHA plans only
                if "DHA" not in item_plan_category or "DOH" in item_plan_category:
                    if "silver classic" in network_name.lower():
                        print(f"DEBUG: Filtering out plan {item_id} ({network_name}) - location filter (non-Abu Dhabi): plan category='{item_plan_category}' doesn't match DHA requirement")
                    continue
        else:
            # No location provided - allow both DHA and DOH plans
            if "DHA" not in item_plan_category and "DOH" not in item_plan_category:
                if "silver classic" in network_name.lower():
                    print(f"DEBUG: Filtering out plan {item_id} ({network_name}) - location filter (no location): plan category='{item_plan_category}' doesn't contain DHA or DOH")
                continue
        if mapped_network_tier_names:
            matches_network = False
            network_name_lower = network_name.lower()
            network_name_upper = network_name.upper()
            
            for tier_name in mapped_network_tier_names:
                if not tier_name:
                    continue
                tier_name_lower = tier_name.lower()
                tier_name_upper = tier_name.upper()
                
                # When matching RN, never match plans that explicitly have (GN) in networkName
                if tier_name_upper == "RN" and "(GN)" in network_name_upper:
                    continue
                # When matching GN, never match plans that explicitly have (RN) in networkName
                if tier_name_upper == "GN" and "(RN)" in network_name_upper:
                    continue
                # PRIORITY 1: Check tier in parentheses first (most precise)
                # Example: "NAS Restricted (RN) Network" -> extract "(RN)" and match exactly
                import re
                paren_match = re.search(r'\(([A-Z0-9+]+)\)', network_name_upper)
                if paren_match:
                    tier_in_parens = paren_match.group(1).strip()
                    # Exact match in parentheses (prevents SRN matching RN)
                    if tier_in_parens == tier_name_upper:
                        matches_network = True
                        print(f"DEBUG: Plan {item.get('id', 'N/A')} matched tier '{tier_name}' in networkName '{network_name}' (parentheses exact match: {tier_in_parens})")
                        break
                
                # PRIORITY 2: Enhanced keyword matching (more precise than substring)
                # For NAS network tiers:
                # PRIORITY 2.1: MEDNET tier matching (Gold, Silver Premium, Silver Classic, Green, Emerald)
                # Handle multi-word MEDNET tier names - check this BEFORE NAS/NEURON keyword matching
                mednet_tiers = {
                    "gold": ["gold"],
                    "silver premium": ["silver premium"],
                    "silver classic": ["silver classic"],
                    "green": ["green"],
                    "emerald": ["emerald"]
                }
                
                tier_name_lower_normalized = tier_name_lower.strip()
                print(f"DEBUG: Checking MEDNET tier match - tier_name_lower_normalized: '{tier_name_lower_normalized}', network_name_lower: '{network_name_lower}'")
                if tier_name_lower_normalized in mednet_tiers:
                    keywords = mednet_tiers[tier_name_lower_normalized]
                    print(f"DEBUG: Found MEDNET tier '{tier_name_lower_normalized}' in mednet_tiers, keywords: {keywords}")
                    # Check if any keyword appears in the network name (case-insensitive)
                    keyword_match = any(keyword in network_name_lower for keyword in keywords)
                    print(f"DEBUG: Keyword match result: {keyword_match} (checking if any of {keywords} is in '{network_name_lower}')")
                    if keyword_match:
                        matches_network = True
                        print(f"DEBUG: Plan {item.get('id', 'N/A')} matched tier '{tier_name}' in networkName '{network_name}' (MEDNET tier keyword match: {keywords})")
                        break
                else:
                    print(f"DEBUG: Tier '{tier_name_lower_normalized}' not found in mednet_tiers. Available keys: {list(mednet_tiers.keys())}")
                
                # PRIORITY 2.2: Enhanced keyword matching for NAS/NEURON network tiers
                tier_keywords = {
                    "cn": ["comprehensive", "platinum"],  # CN does NOT include "comprehensive plus" (that's CN+)
                    "cn+": ["comprehensive plus"],  # CN+ (Comprehensive Plus) is a separate tier
                    "gn": ["general", "gold"],  # GN does NOT include "general plus" (that's GN+)
                    "gn+": ["general plus"],  # GN+ (General Plus) is a separate tier
                    "rn": ["restricted", "bronze"],  # Note: "restricted" but NOT "super restricted"
                    "srn": ["super restricted", "chrome"]
                }
                
                tier_key = tier_name_lower.replace("+", "").strip()
                # Check for CN+ and GN+ first (more specific) before CN and GN
                if tier_name_lower == "cn+" or tier_name_lower == "gn+":
                    # CN+ or GN+ - check for "plus" keywords first
                    if tier_name_lower == "cn+":
                        if "comprehensive plus" in network_name_lower:
                            matches_network = True
                            print(f"DEBUG: Plan {item.get('id', 'N/A')} matched tier '{tier_name}' in networkName '{network_name}' (keyword match: comprehensive plus)")
                            break
                    elif tier_name_lower == "gn+":
                        if "general plus" in network_name_lower:
                            matches_network = True
                            print(f"DEBUG: Plan {item.get('id', 'N/A')} matched tier '{tier_name}' in networkName '{network_name}' (keyword match: general plus)")
                            break
                
                if tier_key in tier_keywords:
                    keywords = tier_keywords[tier_key]
                    # For RN, make sure it's NOT "super restricted" (which is SRN)
                    if tier_key == "rn":
                        # Check networkName for "restricted" but NOT "super restricted"
                        if "restricted" in network_name_lower and "super restricted" not in network_name_lower:
                            matches_network = True
                            print(f"DEBUG: Plan {item.get('id', 'N/A')} matched tier '{tier_name}' in networkName '{network_name}' (keyword match: restricted but not super restricted)")
                            break
                        if "bronze" in network_name_lower:
                            matches_network = True
                            print(f"DEBUG: Plan {item.get('id', 'N/A')} matched tier '{tier_name}' in networkName '{network_name}' (keyword match: bronze)")
                            break
                        # RN fallback: some APIs put tier in plan name not networkName (e.g. "MAXMED BRONZE GROUP_Neuron" with networkName "Neuron General (GN) Network")
                        plan_name_lower = (item.get("name") or "").lower()
                        if "bronze" in plan_name_lower:
                            matches_network = True
                            print(f"DEBUG: Plan {item.get('id', 'N/A')} matched tier '{tier_name}' by plan name (bronze) for RN")
                            break
                        if "restricted" in plan_name_lower and "super restricted" not in plan_name_lower:
                            matches_network = True
                            print(f"DEBUG: Plan {item.get('id', 'N/A')} matched tier '{tier_name}' by plan name (restricted) for RN")
                            break
                    elif tier_key == "cn":
                        # For CN, check for "comprehensive" but NOT "comprehensive plus" (which is CN+)
                        if "comprehensive" in network_name_lower and "comprehensive plus" not in network_name_lower:
                            matches_network = True
                            print(f"DEBUG: Plan {item.get('id', 'N/A')} matched tier '{tier_name}' in networkName '{network_name}' (keyword match: comprehensive but not comprehensive plus)")
                            break
                        # Also check for other CN keywords
                        if any(keyword in network_name_lower for keyword in ["platinum"]):
                            matches_network = True
                            print(f"DEBUG: Plan {item.get('id', 'N/A')} matched tier '{tier_name}' in networkName '{network_name}' (keyword match: {keywords})")
                            break
                    elif tier_key == "gn":
                        # For GN, check for "general" but NOT "general plus" (which is GN+)
                        if "general" in network_name_lower and "general plus" not in network_name_lower:
                            matches_network = True
                            print(f"DEBUG: Plan {item.get('id', 'N/A')} matched tier '{tier_name}' in networkName '{network_name}' (keyword match: general but not general plus)")
                            break
                        # Also check for other GN keywords
                        if any(keyword in network_name_lower for keyword in ["gold"]):
                            matches_network = True
                            print(f"DEBUG: Plan {item.get('id', 'N/A')} matched tier '{tier_name}' in networkName '{network_name}' (keyword match: {keywords})")
                            break
                    else:
                        # For other tiers, use normal keyword matching
                        if any(keyword in network_name_lower for keyword in keywords):
                            matches_network = True
                            print(f"DEBUG: Plan {item.get('id', 'N/A')} matched tier '{tier_name}' in networkName '{network_name}' (keyword match: {keywords})")
                            break
                
                # PRIORITY 3: Direct substring match (least precise, but only if no parentheses match)
                # Only use this if we haven't found a match yet and there's no parentheses
                if not matches_network and not paren_match:
                    # Use word boundaries to prevent SRN matching RN
                    # Check if tier name appears as a whole word or in parentheses
                    tier_pattern = r'\b' + re.escape(tier_name_upper) + r'\b'
                    if re.search(tier_pattern, network_name_upper):
                        matches_network = True
                        print(f"DEBUG: Plan {item.get('id', 'N/A')} matched tier '{tier_name}' in networkName '{network_name}' (word boundary match)")
                        break
            
            if not matches_network:
                print(f"DEBUG: Plan {item.get('id', 'N/A')} with networkName '{network_name}' did NOT match any tier in {mapped_network_tier_names}")
                continue
        
        filtered_items.append(item)
    
    return filtered_items


def _network_id_to_name(network_id: int, sql_server_db: Session) -> Optional[str]:
    """Map network/claim handler ID to canonical name."""
    network = sql_server_db.query(HealthInsurancePlanNetwork).filter(
        HealthInsurancePlanNetwork.ID == network_id,
        HealthInsurancePlanNetwork.IsArchived == False
    ).first()
    if network and network.Name:
        return network.Name.upper()
    return None


def _derive_tier_filters(
    local_network_value: Optional[str],
    claim_handler_name: Optional[str],
    tier_mapping_service: NetworkTierMappingService,
    product_name: Optional[str] = None,
    network_mapping_service: Optional[NetworkMappingService] = None,
    insurer_name: Optional[str] = None
) -> Dict[str, List[Any]]:
    """Return tier name and tier number filters from a local network string."""
    filters = {"names": [], "numbers": []}
    if not local_network_value:
        return filters
    
    # Use insurer_name for network mapping if available, otherwise fall back to product_name
    # The network_mapping_service.map_network expects provider/insurer name (e.g., "sukoon"), not product name (e.g., "maxmed")
    provider_name_for_mapping = insurer_name if insurer_name else product_name
    print(f"DEBUG: [_derive_tier_filters] Using provider_name='{provider_name_for_mapping}' (insurer_name='{insurer_name}', product_name='{product_name}') for network mapping")
    
    if provider_name_for_mapping and network_mapping_service and claim_handler_name:
        try:
            mapped_result = network_mapping_service.map_network(
                provider_name=provider_name_for_mapping,
                local_network=local_network_value,
                claim_administrator=claim_handler_name
            )
            if mapped_result:
                print(f"DEBUG: [_derive_tier_filters] Network mapping result: {mapped_result} (network: {mapped_result[0]}, tier: {mapped_result[1]})")
                mapped_network, mapped_tier = mapped_result
                maxhealth_network = tier_mapping_service.get_maxhealth_network(mapped_network)
                if maxhealth_network:
                    tier_number = tier_mapping_service.get_tier_number_for_network(
                        maxhealth_network, mapped_tier
                    )
                    tier_name_check = tier_mapping_service.get_tier_name(maxhealth_network, tier_number) if tier_number else None
                    if not tier_name_check or tier_name_check == "-":
                        mednet_network = tier_mapping_service.get_maxhealth_network("MEDNET")
                        if mednet_network:
                            gold_tier_number = tier_mapping_service.get_tier_number_for_network(mednet_network, "Gold")
                            if gold_tier_number:
                                filters["numbers"] = [gold_tier_number]
                            filters["names"] = ["Gold"]
                            return filters
                    else:
                        if tier_number:
                            filters["numbers"].append(tier_number)
                        filters["names"].append(mapped_tier)
                        return filters
        except Exception as e:
            print(f"Warning: Product-specific mapping failed: {str(e)}")
    
    maxhealth_network = None
    if claim_handler_name:
        maxhealth_network = tier_mapping_service.get_maxhealth_network(claim_handler_name)
    
    tier_match = None
    if maxhealth_network:
        tier_match = tier_mapping_service.match_local_network_to_tier(local_network_value, maxhealth_network)
    
    if tier_match:
        tier_number = tier_match.get("tier_number")
        tier_name = tier_match.get("tier_name")
        if tier_name:
            filters["names"].append(tier_name)
        if tier_number:
            filters["numbers"].append(tier_number)
    else:
        matched_names = tier_mapping_service.find_matching_tier_names(local_network_value, claim_handler_name)
        filters["names"].extend(matched_names)
    
    return filters


def _get_plan_min_prices(sql_server_db: Session, plan_ids: List[int]) -> Dict[int, float]:
    """Build mapping of plan_id -> minimum available premium."""
    if not plan_ids:
        return {}
    from sqlalchemy import func
    from app.models.product import HealthInsurancePlanPrice
    
    price_rows = (
        sql_server_db.query(
            HealthInsurancePlanPrice.HealthInsurancePlanID,
            func.min(HealthInsurancePlanPrice.Amount),
        )
        .filter(
            HealthInsurancePlanPrice.HealthInsurancePlanID.in_(plan_ids),
            HealthInsurancePlanPrice.IsArchived == False,
        )
        .group_by(HealthInsurancePlanPrice.HealthInsurancePlanID)
        .all()
    )
    
    return {
        int(plan_id): float(amount)
        for plan_id, amount in price_rows
        if amount is not None
    }


def _get_plan_annual_limits(sql_server_db: Session, plan_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    """Get annual limits for plans."""
    if not plan_ids:
        return {}
    from app.models.product import HealthInsurancePlanBenefit
    
    benefits = sql_server_db.query(
        HealthInsurancePlanBenefit.HealthInsurancePlanID,
        HealthInsurancePlanBenefit.Limit,
        HealthInsurancePlanBenefit.Description,
    ).filter(
        HealthInsurancePlanBenefit.HealthInsurancePlanID.in_(plan_ids),
        HealthInsurancePlanBenefit.IsArchived == False,
    ).all()
    
    plan_limits = {}
    for plan_id, limit, description in benefits:
        if limit:
            limit_value = None
            
            # Try to convert text to numeric value first (for "1 Million" etc.)
            converted_value = _convert_text_to_numeric_limit(str(limit))
            if converted_value is not None:
                limit_value = converted_value
            else:
                # Try direct numeric conversion
                try:
                    limit_value = float(limit)
                except (ValueError, TypeError):
                    pass
            
            # Store both numeric value and text description
            if limit_value is not None:
                plan_limits[plan_id] = {
                    "value": limit_value,
                    "text": description or str(limit)
                }
    
    return plan_limits


def _maxwell_claim_handler_reason_note(claim_handler_name: str, claim_handler_source: str) -> str:
    if claim_handler_source != "default":
        return "from TOB"
    if claim_handler_name.upper() == "MEDNET":
        return "defaulted to MEDNET (not found in TOB)"
    return f"defaulted to '{claim_handler_name}' (insurer/product rules)"


def _get_maxwell_db_fallback_plan(
    sql_server_db: Session,
    product_id: int,
    category: str,
    target_group_category: str,
) -> Optional[Dict[str, Any]]:
    """Last resort for Maxwell: return any active Individual MEDNET plan from the database."""
    mednet_id = ProductService.get_network_id_by_name(sql_server_db, "MEDNET")
    if not mednet_id:
        return None
    mednet_product_id = _lookup_maxwell_product_id(sql_server_db, mednet_id, "MEDNET") or product_id
    plans = ProductService.get_all_plans(
        sql_server_db, product_id=mednet_product_id, network_id=mednet_id
    )
    if not plans:
        return None

    target_group_id = next(
        (k for k, v in PolicyHolderTypeService.CATEGORY_LABELS.items() if v == target_group_category),
        1,
    )
    public_plans = [p for p in plans if p.PlanAccessCategory == 0]
    matching = [p for p in public_plans if p.TargetGroupCategory == target_group_id]
    plan_obj = matching[0] if matching else (public_plans[0] if public_plans else plans[0])
    if not plan_obj:
        return None

    product_obj = ProductService.get_product_by_id(sql_server_db, mednet_product_id)
    resolved_product_name = product_obj.Name if product_obj else "MAXWELL"
    network_name = plan_obj.NetworkName or (
        plan_obj.network.Name if getattr(plan_obj, "network", None) else "MEDNET"
    )

    starting_price = None
    annual_limit = None
    annual_limit_text = None
    try:
        plan_min_prices = _get_plan_min_prices(sql_server_db, [plan_obj.ID])
        plan_annual_limits = _get_plan_annual_limits(sql_server_db, [plan_obj.ID])
        starting_price = plan_min_prices.get(plan_obj.ID)
        annual_limit_info = plan_annual_limits.get(plan_obj.ID, {})
        annual_limit = annual_limit_info.get("value")
        annual_limit_text = annual_limit_info.get("text")
    except Exception as e:
        print(f"Warning: Could not fetch DB fallback plan details for plan ID {plan_obj.ID}: {e}")

    print(
        f"DEBUG: Maxwell DB fallback plan: id={plan_obj.ID}, name='{plan_obj.Name}', "
        f"network='{network_name}'"
    )
    return {
        "plan_id": plan_obj.ID,
        "plan_name": plan_obj.Name,
        "category": category,
        "similarity_score": 1.0,
        "recommendation_reason": (
            f"Database fallback: using available Maxwell MEDNET plan '{plan_obj.Name}'."
        ),
        "product_id": mednet_product_id,
        "product_name": resolved_product_name,
        "starting_price": starting_price,
        "annual_limit": annual_limit,
        "annual_limit_text": annual_limit_text,
        "is_ai_recommended": True,
        "local_network": network_name,
        "claim_handler_fallback": "MEDNET",
    }


async def _maxwell_mednet_plan_fallback(
    *,
    category: str,
    claim_handler_id: int,
    product_id: int,
    target_group_category: str,
    local_network: Optional[str],
    location: Optional[str],
    product_name: Optional[str],
    sql_server_db: Session,
    tpa: Optional[str],
    insurer_name: Optional[str],
    extracted_text: Optional[str],
    original_claim_handler_name: str,
) -> Optional[Dict[str, Any]]:
    """Retry Maxwell plan lookup with MEDNET when the detected claim handler has no plans."""
    if original_claim_handler_name.upper() == "MEDNET":
        return _get_maxwell_db_fallback_plan(
            sql_server_db, product_id, category, target_group_category
        )

    mednet_id = ProductService.get_network_id_by_name(sql_server_db, "MEDNET")
    if not mednet_id:
        return _get_maxwell_db_fallback_plan(
            sql_server_db, product_id, category, target_group_category
        )

    mednet_product_id = _lookup_maxwell_product_id(sql_server_db, mednet_id, "MEDNET") or product_id
    print(
        f"DEBUG: Maxwell: no plans for '{original_claim_handler_name}'; "
        f"retrying with MEDNET (product_id={mednet_product_id})"
    )
    result = await _get_plan_recommendation_for_category(
        category=category,
        claim_handler_id=mednet_id,
        product_id=mednet_product_id,
        target_group_category=target_group_category,
        local_network=local_network,
        location=location,
        product_name=product_name,
        sql_server_db=sql_server_db,
        tpa=tpa,
        insurer_name=insurer_name,
        extracted_text=extracted_text,
        _skip_maxwell_mednet_fallback=True,
    )
    if result:
        result["recommendation_reason"] = (
            f"No Maxwell plans for claim handler '{original_claim_handler_name}'; "
            f"using MEDNET plan. {result.get('recommendation_reason', '')}"
        )
        result["claim_handler_fallback"] = "MEDNET"
        return result

    return _get_maxwell_db_fallback_plan(
        sql_server_db, mednet_product_id, category, target_group_category
    )


async def _get_plan_recommendation_for_category(
    category: str,
    claim_handler_id: int,
    product_id: int,
    target_group_category: str,
    local_network: Optional[str],
    location: Optional[str],
    product_name: Optional[str],
    sql_server_db: Session,
    tpa: Optional[str] = None,
    insurer_name: Optional[str] = None,
    extracted_text: Optional[str] = None,  # Optional: extracted TOB text (not used for category validation)
    _skip_maxwell_mednet_fallback: bool = False,
) -> Optional[Dict[str, Any]]:
    """Get plan recommendation for a single category.
    
    Note: Category validation is NOT performed here. The category parameter is used directly
    for filtering plans via planCategoryID. The extracted_text parameter is kept for future use
    but is not currently used for category validation.
    """
    try:
        print(f"DEBUG: _get_plan_recommendation_for_category called - category: '{category}', claim_handler_id: {claim_handler_id}, product_id: {product_id}, target_group_category: '{target_group_category}', local_network: '{local_network}', tpa: '{tpa}'")
        
        # Validate and get claim handler name
        claim_handler_name = _network_id_to_name(claim_handler_id, sql_server_db)
        if not claim_handler_name:
            claim_handler_name = "MEDNET"
        print(f"DEBUG: Claim handler name: '{claim_handler_name}'")
        
        # Validate product
        product_obj = ProductService.get_product_by_id(sql_server_db, product_id)
        if not product_obj:
            print(f"DEBUG: Product ID {product_id} not found in database")
            return None
        product_name = product_name or product_obj.Name
        print(f"DEBUG: Product name: '{product_name}'")
        
        # Call external API
        print(f"DEBUG: Calling external API for claim_handler_id: {claim_handler_id}, product_id: {product_id}")
        external_response = await _call_external_plan_api(claim_handler_id, product_id)
        print(f"DEBUG: External API response type: {type(external_response)}, keys: {list(external_response.keys()) if isinstance(external_response, dict) else 'N/A'}")
        if isinstance(external_response, dict):
            print(f"DEBUG: External API response structure: {json.dumps(external_response, default=str)[:500]}...")  # Print first 500 chars
        
        external_items = _get_external_api_items(external_response)
        print(f"DEBUG: External API returned {len(external_items) if external_items else 0} items")
        
        if not external_items:
            print(f"DEBUG: No external API items returned - cannot get plan recommendation")
            print(f"DEBUG: Response structure check - data: {external_response.get('data') if isinstance(external_response, dict) else 'N/A'}, items: {external_response.get('items') if isinstance(external_response, dict) else 'N/A'}")
            if (
                not _skip_maxwell_mednet_fallback
                and product_name
                and product_name.lower() == "maxwell"
            ):
                return await _maxwell_mednet_plan_fallback(
                    category=category,
                    claim_handler_id=claim_handler_id,
                    product_id=product_id,
                    target_group_category=target_group_category,
                    local_network=local_network,
                    location=location,
                    product_name=product_name,
                    sql_server_db=sql_server_db,
                    tpa=tpa,
                    insurer_name=insurer_name,
                    extracted_text=extracted_text,
                    original_claim_handler_name=claim_handler_name,
                )
            return None
        
        # CRITICAL: For MAXGLOBAL product, always force claim_handler to NEURON
        if product_name and product_name.lower() == "maxglobal":
            if claim_handler_name and claim_handler_name.upper() != "NEURON":
                print(f"DEBUG: MAXGLOBAL product detected. Forcing claim_handler from '{claim_handler_name}' to 'NEURON'")
                claim_handler_name = "NEURON"
                # Also update claim_handler_id if needed
                neuron_id = ProductService.get_network_id_by_name(sql_server_db, "NEURON")
                if neuron_id:
                    claim_handler_id = neuron_id
        
        # NEW LOGIC: Use TPA-based mapping if TPA is available
        mapped_tier_names = []
        mapped_tier_numbers = []
        used_default_tier_fallback = False  # Skip re-sort by _tier_sort_key when we already ranked by Comprehensive/General/etc.
        used_last_resort_fallback = False   # True when we used any plan for product/claim handler so recommendation is never null
        
        # Initialize tier_mapping_service early to avoid scope issues
        tier_mapping_service = NetworkTierMappingService()
        
        # CRITICAL: For MAXGLOBAL + NEURON, ONLY use SmartCare mappings (SmartCare 1/2/3)
        # Do NOT use other local networks like Mednet/NAS/Neuron tiers
        is_maxglobal_neuron = (product_name and product_name.lower() == "maxglobal" and 
                               claim_handler_name and claim_handler_name.upper() == "NEURON")
        
        # Store original local_network for MAXGLOBAL + NEURON SmartCare detection
        original_local_network_for_smartcare = local_network
        
        # Check if local_network is SmartCare for MAXGLOBAL + NEURON.
        # Also accept direct NEURON tier codes embedded in local_network (e.g. "Neuron General Plus (GN+) Network")
        # so MAXGLOBAL can recommend the correct tier (CN/GN+/GN/RN) instead of falling back to "any plan".
        is_smartcare_local_network = False
        neuron_tier_codes = ("CN", "GN+", "GN", "RN", "SRN")
        if is_maxglobal_neuron and local_network:
            local_network_upper = local_network.upper().strip()
            is_smartcare_local_network = any(keyword in local_network_upper for keyword in 
                              ["SMARTCARE 1", "SMARTCARE 2", "SMARTCARE 3", 
                               "SMART CARE 1", "SMART CARE 2", "SMART CARE 3",
                                "CIGNA OPEN 1", "CIGNA OPEN 2", "CIGNA OPEN 3"])

            def _extract_neuron_tier(text_upper: str) -> Optional[str]:
                # Prefer tier in parentheses: "(GN+)" etc
                paren_match = re.search(r"\((CN|GN\+|GN|RN|SRN)\)", text_upper)
                if paren_match:
                    return paren_match.group(1).strip()
                # Handle loose forms like "GN +" / "GN+"
                if "GN+" in text_upper or "GN +" in text_upper:
                    return "GN+"
                # Word-boundary-ish matches for other tiers
                for tier in ("SRN", "RN", "GN", "CN"):
                    if re.search(rf"(^|[^A-Z0-9]){re.escape(tier)}([^A-Z0-9]|$)", text_upper):
                        return tier
                return None

            # Pre-mapped tier from request, or tier embedded in local_network string: use it directly.
            if not is_smartcare_local_network:
                tier_candidate = None
                if local_network_upper in neuron_tier_codes:
                    tier_candidate = local_network_upper
                else:
                    tier_candidate = _extract_neuron_tier(local_network_upper)
                # Cigna Global Care TOBs name their network rather than a SmartCare plan.
                if not tier_candidate:
                    if "COMPREHENSIVE" in local_network_upper:
                        tier_candidate = "CN"
                    elif "GENERAL PLUS" in local_network_upper:
                        tier_candidate = "GN+"
                    elif "GENERAL" in local_network_upper:
                        tier_candidate = "GN"

                if tier_candidate:
                    mapped_tier_names = [tier_candidate]
                    maxhealth_network = tier_mapping_service.get_maxhealth_network("NEURON")
                    if maxhealth_network:
                        tier_number = tier_mapping_service.get_tier_number_for_network(maxhealth_network, mapped_tier_names[0])
                        if tier_number:
                            mapped_tier_numbers = [tier_number]
                    print(
                        f"DEBUG: MAXGLOBAL+NEURON using NEURON tier from local_network: "
                        f"'{local_network}' -> tier='{tier_candidate}', mapped_tier_names={mapped_tier_names}"
                    )
                    is_smartcare_local_network = True  # Avoid clearing and skip wrong fallback
            if not is_smartcare_local_network:
                # For MAXGLOBAL + NEURON, reject non-SmartCare local networks for TPA/old logic
                print(f"DEBUG: MAXGLOBAL + NEURON detected but local_network '{local_network}' is not SmartCare 1/2/3. Only SmartCare mappings allowed. Rejecting local_network for TPA/old logic.")
                local_network = None  # Clear local_network to prevent fallback mapping
        
        # NEW LOGIC: If TPA is not provided, infer it from local_network and claim_handler
        # This handles cases where TPA is not found in PDF but we have claim handler + local network
        effective_tpa = tpa
        effective_local_network = local_network
        
        if not effective_tpa and claim_handler_name and local_network:
            # CRITICAL: For MAXGLOBAL + NEURON, check if local_network is SmartCare/Cigna Open
            # If so, infer TPA as "Cigna SmartCare" instead of "Neuron (Other)"
            local_network_upper = local_network.upper().strip()
            is_cigna_smartcare_network = ("CIGNA" in local_network_upper and "OPEN" in local_network_upper) or \
                                         ("SMARTCARE" in local_network_upper) or \
                                         ("SMART CARE" in local_network_upper)
            
            if is_maxglobal_neuron and is_cigna_smartcare_network:
                # For Cigna SmartCare networks, use "Cigna SmartCare" as TPA
                effective_tpa = "Cigna SmartCare"
                print(f"DEBUG: MAXGLOBAL+NEURON detected with Cigna SmartCare network. Using TPA='Cigna SmartCare' for network_engine mapping")
            else:
                # Map claim handler to corresponding "(Other)" TPA for non-SmartCare networks
                claim_handler_upper = claim_handler_name.upper()
                if claim_handler_upper == "NAS":
                    effective_tpa = "NAS  (Other)"  # Note: double space in JSON
                elif claim_handler_upper == "MEDNET":
                    effective_tpa = "Mednet (Other)"
                elif claim_handler_upper == "NEURON":
                    effective_tpa = "Neuron  (Other)"  # Note: double space in JSON
                
                # Extract tier from local network if it contains claim handler name
                # Examples: "NAS RN" -> "RN", "NEURON CN" -> "CN", "MEDNET Gold" -> "Gold"
                if effective_tpa:
                    local_network_upper = local_network.upper().strip()
                    claim_handler_upper_stripped = claim_handler_upper.strip()
                    
                    # Remove claim handler name from local network to get tier
                    if local_network_upper.startswith(claim_handler_upper_stripped):
                        tier_part = local_network_upper.replace(claim_handler_upper_stripped, "").strip()
                        if tier_part:
                            effective_local_network = tier_part
                            print(f"DEBUG: Extracted tier '{tier_part}' from local_network '{local_network}' for claim handler '{claim_handler_name}'")
                
                print(f"DEBUG: TPA is null, using '(Other)' TPA based on claim handler: '{effective_tpa}', effective_local_network: '{effective_local_network}'")
        
        if effective_tpa and effective_local_network and claim_handler_name:
            from app.services.network_engine_service import NetworkEngineService
            network_engine_service = NetworkEngineService()
            mapped_tier = network_engine_service.get_mapped_tier(effective_tpa, effective_local_network, claim_handler_name)
            
            if mapped_tier:
                # Use the mapped tier from network_engine.json
                mapped_tier_names = [mapped_tier]
                print(f"DEBUG: Using TPA-based mapping: TPA='{effective_tpa}', local_network='{effective_local_network}', claim_handler='{claim_handler_name}' -> mapped_tier='{mapped_tier}'")
                
                # Get tier number for the mapped tier
                maxhealth_network = tier_mapping_service.get_maxhealth_network(claim_handler_name)
                if maxhealth_network:
                    tier_number = tier_mapping_service.get_tier_number_for_network(maxhealth_network, mapped_tier)
                    if tier_number:
                        mapped_tier_numbers = [tier_number]
                        print(f"DEBUG: Mapped tier '{mapped_tier}' -> tier_number: {tier_number}")
            else:
                print(f"DEBUG: No TPA-based mapping found for TPA='{effective_tpa}', local_network='{effective_local_network}', claim_handler='{claim_handler_name}', falling back to old logic")
        
        # Fallback to old logic if TPA mapping didn't work
        # BUT: For MAXGLOBAL + NEURON, skip old logic - only use SmartCare mappings
        if not mapped_tier_names:
            # For MAXGLOBAL + NEURON, skip old logic entirely - only SmartCare mappings allowed
            if is_maxglobal_neuron:
                if not is_smartcare_local_network:
                    print(f"DEBUG: MAXGLOBAL + NEURON: Skipping old logic fallback - local_network is not SmartCare. Only SmartCare 1/2/3 mappings are allowed.")
                    # mapped_tier_names will remain empty, will be handled by SmartCare-specific mapping below
                else:
                    print(f"DEBUG: MAXGLOBAL + NEURON: TPA mapping failed but local_network is SmartCare. Will use SmartCare-specific mapping below.")
            else:
                # For non-MAXGLOBAL products, use old logic
                network_mapping_service = NetworkMappingService()
                print(f"DEBUG: Getting plan recommendation - local_network: '{local_network}', claim_handler: '{claim_handler_name}', product: '{product_name}', insurer: '{insurer_name}'")
                
                filters = _derive_tier_filters(
                    local_network,
                    claim_handler_name,
                    tier_mapping_service,
                    product_name=product_name,
                    network_mapping_service=network_mapping_service,
                    insurer_name=insurer_name
                )
                
                mapped_tier_names = filters["names"]
                mapped_tier_numbers = filters["numbers"]
                print(f"DEBUG: Initial tier filters - names: {mapped_tier_names}, numbers: {mapped_tier_numbers}")
        
        # CRITICAL: Special mapping for MAXGLOBAL + NEURON with SmartCare networks
        # SmartCare 1 → Premium Plus (CN)
        # SmartCare 2 → Premium (GN+)
        # SmartCare 3 → Enhanced (RN)
        # ONLY SmartCare mappings are allowed for MAXGLOBAL + NEURON
        # Use original_local_network_for_smartcare if local_network was cleared
        smartcare_local_network = local_network if local_network else original_local_network_for_smartcare
        print(f"DEBUG: MAXGLOBAL+NEURON SmartCare mapping check - is_maxglobal_neuron: {is_maxglobal_neuron}, smartcare_local_network: '{smartcare_local_network}', mapped_tier_names: {mapped_tier_names}")
        if is_maxglobal_neuron and smartcare_local_network and not mapped_tier_names:
            local_network_upper = smartcare_local_network.upper().strip()
            print(f"DEBUG: Entering MAXGLOBAL+NEURON SmartCare mapping block with local_network_upper: '{local_network_upper}'")
            maxhealth_network = tier_mapping_service.get_maxhealth_network("NEURON")
            print(f"DEBUG: MAXGLOBAL+NEURON maxhealth_network: '{maxhealth_network}'")
            
            # Map SmartCare 1 → Premium Plus (CN)
            if "SMARTCARE 1" in local_network_upper or local_network_upper == "SMARTCARE 1" or "SMART CARE 1" in local_network_upper:
                mapped_tier_names = ["CN"]
                if maxhealth_network:
                    tier_number = tier_mapping_service.get_tier_number_for_network(maxhealth_network, "CN")
                    if tier_number:
                        mapped_tier_numbers = [tier_number]
                print(f"DEBUG: MAXGLOBAL+NEURON mapping - SmartCare 1 → CN (Premium Plus), tier_number: {mapped_tier_numbers[0] if mapped_tier_numbers else 'N/A'}")
            
            # Map SmartCare 2 → Premium (GN+)
            elif "SMARTCARE 2" in local_network_upper or local_network_upper == "SMARTCARE 2" or "SMART CARE 2" in local_network_upper:
                mapped_tier_names = ["GN+"]
                if maxhealth_network:
                    tier_number = tier_mapping_service.get_tier_number_for_network(maxhealth_network, "GN+")
                    if tier_number:
                        mapped_tier_numbers = [tier_number]
                print(f"DEBUG: MAXGLOBAL+NEURON mapping - SmartCare 2 → GN+ (Premium), tier_number: {mapped_tier_numbers[0] if mapped_tier_numbers else 'N/A'}")
            
            # Map SmartCare 3 → Enhanced (RN)
            elif "SMARTCARE 3" in local_network_upper or local_network_upper == "SMARTCARE 3" or "SMART CARE 3" in local_network_upper:
                mapped_tier_names = ["RN"]
                if maxhealth_network:
                    tier_number = tier_mapping_service.get_tier_number_for_network(maxhealth_network, "RN")
                    if tier_number:
                        mapped_tier_numbers = [tier_number]
                print(f"DEBUG: MAXGLOBAL+NEURON mapping - SmartCare 3 → RN (Enhanced), tier_number: {mapped_tier_numbers[0] if mapped_tier_numbers else 'N/A'}")
            
            # Also handle Cigna Open networks (for backward compatibility)
            # Match "CIGNA OPEN 1", "CIGNAOPEN 1", "CIGNA OPEN1", etc.
            elif "CIGNA" in local_network_upper and "OPEN" in local_network_upper and ("1" in local_network_upper or "ONE" in local_network_upper):
                mapped_tier_names = ["CN"]
                if maxhealth_network:
                    tier_number = tier_mapping_service.get_tier_number_for_network(maxhealth_network, "CN")
                    if tier_number:
                        mapped_tier_numbers = [tier_number]
                print(f"DEBUG: MAXGLOBAL+NEURON mapping - Cigna Open 1 → CN (Premium Plus), tier_number: {mapped_tier_numbers[0] if mapped_tier_numbers else 'N/A'}")
            
            elif "CIGNA" in local_network_upper and "OPEN" in local_network_upper and ("2" in local_network_upper or "TWO" in local_network_upper):
                mapped_tier_names = ["GN+"]
                if maxhealth_network:
                    tier_number = tier_mapping_service.get_tier_number_for_network(maxhealth_network, "GN+")
                    if tier_number:
                        mapped_tier_numbers = [tier_number]
                print(f"DEBUG: MAXGLOBAL+NEURON mapping - Cigna Open 2 → GN+ (Premium), tier_number: {mapped_tier_numbers[0] if mapped_tier_numbers else 'N/A'}")
            
            elif "CIGNA" in local_network_upper and "OPEN" in local_network_upper and ("3" in local_network_upper or "THREE" in local_network_upper):
                mapped_tier_names = ["RN"]
                if maxhealth_network:
                    tier_number = tier_mapping_service.get_tier_number_for_network(maxhealth_network, "RN")
                    if tier_number:
                        mapped_tier_numbers = [tier_number]
                print(f"DEBUG: MAXGLOBAL+NEURON mapping - Cigna Open 3 → RN (Enhanced), tier_number: {mapped_tier_numbers[0] if mapped_tier_numbers else 'N/A'}")
            else:
                # For MAXGLOBAL + NEURON, if local_network is not SmartCare, reject it
                print(f"DEBUG: MAXGLOBAL + NEURON: local_network '{smartcare_local_network}' (upper: '{local_network_upper}') is not SmartCare 1/2/3 or Cigna Open 1/2/3. No mapping will be applied. Only SmartCare mappings are allowed.")
        
        # Skip old logic for MAXGLOBAL + NEURON if no SmartCare mapping was found
        if not mapped_tier_names and local_network and not is_maxglobal_neuron:
            mapped_tier_names = tier_mapping_service.find_matching_tier_names(
                local_network, claim_handler_name
            )
            print(f"DEBUG: After find_matching_tier_names - names: {mapped_tier_names}")
            
            # If still no match and local_network contains network name + tier (e.g., "NAS RN", "NAS Restricted (RN) Network")
            if not mapped_tier_names and claim_handler_name:
                # Try extracting tier from patterns like "NAS RN", "NAS Restricted (RN) Network", "NEURON CN", etc.
                local_network_upper = local_network.upper()
                claim_handler_upper = claim_handler_name.upper()
                
                # Remove claim handler name from local network to get tier
                tier_part = local_network_upper.replace(claim_handler_upper, "").strip()
                
                # Also try to extract tier from parentheses: "NAS Restricted (RN) Network" -> "RN"
                paren_match = re.search(r'\(([A-Z0-9+]+)\)', local_network_upper)
                if paren_match:
                    tier_part = paren_match.group(1).strip()
                    print(f"DEBUG: Extracted tier from parentheses: '{tier_part}'")
                
                if tier_part:
                    maxhealth_network = tier_mapping_service.get_maxhealth_network(claim_handler_name)
                    if maxhealth_network:
                        # Get all tier names for this network
                        all_tier_names = tier_mapping_service.get_all_tier_names_for_network(maxhealth_network)
                        print(f"DEBUG: All tier names for {maxhealth_network}: {all_tier_names}")
                        
                        # Try direct tier name match (case-insensitive)
                        for known_tier_name in all_tier_names:
                            if known_tier_name and known_tier_name != "-":
                                if tier_part == known_tier_name.upper() or known_tier_name.upper() == tier_part:
                                    mapped_tier_names = [known_tier_name]
                                    print(f"DEBUG: Mapped '{local_network}' -> tier name '{known_tier_name}' for {claim_handler_name} (exact match)")
                                    break
                        
                        # If no exact match, try fuzzy match
                        if not mapped_tier_names:
                            for known_tier_name in all_tier_names:
                                if known_tier_name and known_tier_name != "-":
                                    if tier_part in known_tier_name.upper() or known_tier_name.upper() in tier_part:
                                        mapped_tier_names = [known_tier_name]
                                        print(f"DEBUG: Mapped '{local_network}' -> tier name '{known_tier_name}' for {claim_handler_name} (fuzzy match)")
                                        break
        
        # Plans are filtered only by product, claim handler, local network tier, and location (DHA vs DOH).
        # Category (A/B/C) is for frontend display only - do not filter plans by it.
        print(f"DEBUG: Filtering {len(external_items)} external API items with tier names: {mapped_tier_names}, target_group_category: '{target_group_category}'")
        print(f"DEBUG: Mapped tier names for filtering: {mapped_tier_names}")
        print(f"DEBUG: Mapped tier numbers for filtering: {mapped_tier_numbers}")
        
        filtered_items = _filter_external_api_items(
            items=external_items,
            target_group_category=target_group_category,
            location=location,
            mapped_network_tier_names=mapped_tier_names,
            claim_handler_id=claim_handler_id,
            product_id=product_id,
            category=None
        )
        print(f"DEBUG: After filtering with tier names: {len(filtered_items)} items matched")
        
        if filtered_items:
            filtered_network_names = [item.get("networkName", "N/A") for item in filtered_items[:5]]
            print(f"DEBUG: networkNames of filtered items (first 5): {filtered_network_names}")
        
        if not filtered_items and not mapped_tier_names:
            # Only try without tier filter when we had no tier to begin with (e.g. no mapping found)
            print(f"DEBUG: No items matched and no tier filter was applied, trying without tier filter...")
            filtered_items = _filter_external_api_items(
                items=external_items,
                target_group_category=target_group_category,
                location=location,
                mapped_network_tier_names=[],
                claim_handler_id=claim_handler_id,
                product_id=product_id,
                category=None
            )
            print(f"DEBUG: After filtering without tier names: {len(filtered_items)} items matched")
        elif not filtered_items and mapped_tier_names:
            # Anchor product (e.g. maxflex) may not name plans with (CN)/(GN)/etc. Fall back: filter without tier and pick plan that best matches requested tier (e.g. CN -> "Comprehensive").
            print(f"DEBUG: No plans matched requested tier(s) {mapped_tier_names}; trying default-tier fallback for anchor product.")
            fallback_items = _filter_external_api_items(
                items=external_items,
                target_group_category=target_group_category,
                location=location,
                mapped_network_tier_names=[],
                claim_handler_id=claim_handler_id,
                product_id=product_id,
                category=None
            )
            # If strict target_group_category match returns nothing (e.g. Category B vs API label mismatch), try without target group to get any plan for this product/claim handler
            if not fallback_items and target_group_category:
                fallback_items = _filter_external_api_items(
                    items=external_items,
                    target_group_category=None,
                    location=location,
                    mapped_network_tier_names=[],
                    claim_handler_id=claim_handler_id,
                    product_id=product_id,
                    category=None
                )
                if fallback_items:
                    print(f"DEBUG: Default-tier fallback used no target_group filter; {len(fallback_items)} plan(s) for product/claim handler.")
            if fallback_items and mapped_tier_names:
                # Prefer plans whose networkName matches the requested tier (CN->Comprehensive, GN->General, RN->Restricted)
                def _tier_rank(it):
                    nn = (it.get("networkName") or "").lower()
                    t_upper = (mapped_tier_names[0] or "").upper() if mapped_tier_names else ""
                    if t_upper == "CN":
                        if "comprehensive" in nn and "general" not in nn and "restricted" not in nn:
                            return 0
                        if "comprehensive" in nn:
                            return 1
                    elif t_upper == "GN+":
                        if "general plus" in nn:
                            return 0
                        if "general" in nn:
                            return 1
                    elif t_upper == "GN":
                        if "general" in nn and "plus" not in nn:
                            return 0
                        if "general" in nn:
                            return 1
                    elif t_upper == "RN":
                        if "restricted" in nn and "super" not in nn:
                            return 0
                        if "restricted" in nn:
                            return 1
                        # MaxGlobal sells its RN tier as the "Enhanced" plan, whose networkName
                        # reads "Neuron General (GN) including MedCare" rather than RN/Restricted.
                        if is_maxglobal_neuron and "enhanced" in (it.get("name") or "").lower():
                            return 0
                    elif t_upper == "SRN":
                        if "super" in nn and "restricted" in nn:
                            return 0
                        if "restricted" in nn:
                            return 1
                    return 2
                fallback_items.sort(key=_tier_rank)
                filtered_items = fallback_items
                used_default_tier_fallback = True
                print(f"DEBUG: Default-tier fallback: {len(filtered_items)} plan(s), best match networkName: {(filtered_items[0].get('networkName') if filtered_items else 'N/A')}")
        
        # Last-resort fallback: ensure we never return null when API has plans for this product/claim handler. Use first available plan (by network then name).
        if not filtered_items:
            print(f"DEBUG: No plans found matching criteria - trying last-resort fallback (any plan for product/claim handler).")
            fallback_target_group_category = "SME Group (Minimum of 10 employees or 30 members, up to 300 members)" if target_group_category=="SME Group: 10 members (minimum of 3 employees) up to 300 members" else target_group_category
            print(f"DEBUG: Target group category: {target_group_category}")
            print(f"DEBUG: Fallback target group category: {fallback_target_group_category}")
            fallback_any = _filter_external_api_items(
                items=external_items,
                target_group_category=target_group_category,
                location=location,
                mapped_network_tier_names=[],
                claim_handler_id=claim_handler_id,
                product_id=product_id,
                category=None
            )
            if not fallback_any:
                fallback_any = _filter_external_api_items(
                    items=external_items,
                    target_group_category=fallback_target_group_category,
                    location=location,
                    mapped_network_tier_names=[],
                    claim_handler_id=claim_handler_id,
                    product_id=product_id,
                    category=None
                )
            if fallback_any:
                    print(f"DEBUG: Last-resort fallback: using first plan by network/name - {len(fallback_any)} plan(s), first networkName: {(fallback_any[0].get('networkName') if fallback_any else 'N/A')}")
            if fallback_any:
                fallback_any.sort(key=lambda it: ((it.get("networkName") or "").lower(), (it.get("name") or "").lower()))
                filtered_items = fallback_any
                used_last_resort_fallback = True
                print(f"DEBUG: Last-resort fallback: using first plan by network/name - {len(filtered_items)} plan(s), first networkName: {(filtered_items[0].get('networkName') if filtered_items else 'N/A')}")
        if not filtered_items:
            print(f"DEBUG: No plans found matching criteria - target_group_category: '{target_group_category}', tier_names: {mapped_tier_names}, claim_handler_id: {claim_handler_id}, product_id: {product_id}")
            if (
                not _skip_maxwell_mednet_fallback
                and product_name
                and product_name.lower() == "maxwell"
            ):
                return await _maxwell_mednet_plan_fallback(
                    category=category,
                    claim_handler_id=claim_handler_id,
                    product_id=product_id,
                    target_group_category=target_group_category,
                    local_network=local_network,
                    location=location,
                    product_name=product_name,
                    sql_server_db=sql_server_db,
                    tpa=tpa,
                    insurer_name=insurer_name,
                    extracted_text=extracted_text,
                    original_claim_handler_name=claim_handler_name,
                )
            return None
        
        # Sort: prefer plans with exact (tier) in networkName (e.g. "(RN)" for RN), then by name.
        # Skip when we used default-tier or last-resort fallback (already sorted).
        if not used_default_tier_fallback and not used_last_resort_fallback:
            def _tier_sort_key(item: dict) -> tuple:
                nn = (item.get("networkName") or "").upper()
                # Check if any requested tier appears in parentheses (exact match)
                exact = 0
                for t in (mapped_tier_names or []):
                    if t and f"({t.upper().strip()})" in nn:
                        exact = 1
                        break
                return (1 - exact, (item.get("name") or ""))
            filtered_items.sort(key=_tier_sort_key)
        
        # Get the best matching item
        best_item = filtered_items[0]
        plan_id = best_item.get("id")
        plan_name = best_item.get("name", "Unknown Plan")
        network_name = best_item.get("networkName", "")
        
        # Get plan details from database if available
        starting_price = None
        annual_limit = None
        annual_limit_text = None
        
        if plan_id:
            try:
                plan_obj = sql_server_db.query(HealthInsurancePlan).filter_by(ID=plan_id).first()
                if plan_obj:
                    plan_ids = [plan_id]
                    plan_min_prices = _get_plan_min_prices(sql_server_db, plan_ids)
                    plan_annual_limits = _get_plan_annual_limits(sql_server_db, plan_ids)
                    starting_price = plan_min_prices.get(plan_id)
                    annual_limit_info = plan_annual_limits.get(plan_id, {})
                    annual_limit = annual_limit_info.get("value")
                    annual_limit_text = annual_limit_info.get("text")
            except Exception as e:
                print(f"Warning: Could not fetch plan details for plan ID {plan_id}: {str(e)}")
        
        # Build recommendation reason (category is for frontend only, not used in plan selection)
        recommendation_reason = (
            f"Matched target group category '{target_group_category}'"
            + (f" and local network '{local_network}'" if local_network else "")
            + (f" in {location}" if location else "")
            + "."
        )
        if used_last_resort_fallback:
            recommendation_reason = (
                f"Fallback: no plan matched tier/local network; using first available plan for product and claim handler"
                + (f" (network: {network_name})" if network_name else "")
                + "."
            )
        
        return {
            "plan_id": plan_id or 0,
            "plan_name": plan_name,
            "category": category,
            "similarity_score": 1.0,
            "recommendation_reason": recommendation_reason,
            "product_id": product_id,
            "product_name": product_name,
            "starting_price": starting_price,
            "annual_limit": annual_limit,
            "annual_limit_text": annual_limit_text,
            "is_ai_recommended": True,
            "local_network": network_name
        }
    except Exception as e:
        print(f"Warning: Failed to get plan recommendation for category '{category}': {str(e)}")
        return None


async def _process_file_for_network_detection(
    file: UploadFile,
    product: str,
    allowed_networks: List[str],
    sql_server_db: Session,
    extracted_text: Optional[str] = None,  # Optional pre-extracted text to avoid re-extraction
    category: Optional[str] = None,  # When set, extract network from this category's section only (e.g. "B" -> NAS SRN from CATEGORY B page)
    insurers_cache: Optional[Dict[str, tuple]] = None  # **OPTIMIZATION: Cached insurers dict**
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
        
        # Extract text from first 3 pages for image-based PDFs, 10 pages for text-based PDFs
        # This function now handles both text-based and image-based PDFs (uses Textract OCR for image-based PDFs)
        # Use pre-extracted text if provided, otherwise extract it
        if extracted_text is None:
            extracted_text = _extract_text_from_first_two_pages(temp_file_path, max_pages_for_image_pdf=3)
            print(f"DEBUG: Extracted text for network detection ({len(extracted_text)} chars)")
        else:
            print(f"DEBUG: Using pre-extracted text for network detection ({len(extracted_text)} chars)")

        # Resolve payload category to the first available category in the TOB
        # (e.g., payload "C" but TOB only has "A" -> use "A").
        if category:
            available_categories = _get_available_categories_from_tob_text(extracted_text or "")
            resolved_category = _resolve_payload_category_to_tob_category(category, available_categories)
            if resolved_category and resolved_category != category:
                print(
                    f"DEBUG: Payload category '{category}' not found in TOB; "
                    f"using first available category '{resolved_category}' for network extraction"
                )
                category = resolved_category

        # Header rule context (first 2 pages): used only as a narrow override for
        # MaxHealth templates where product/claim-handler/network are explicitly branded.
        header_rule_profile = None
        has_globalcare = False
        has_globalcare_in_logo = False
        try:
            import fitz
            pdf_doc = fitz.open(temp_file_path)
            first_two_pages_text = ""
            if len(pdf_doc) > 0:
                pages = [pdf_doc[i].get_text() for i in range(min(2, len(pdf_doc)))]
                first_two_pages_text = "\n".join(pages)
            pdf_doc.close()

            header_text_lower = (first_two_pages_text or "").lower()
            has_maxhealth = ("maxhealth" in header_text_lower or "max health" in header_text_lower)
            has_maxmed = ("maxmed" in header_text_lower or "max med" in header_text_lower)
            has_maxglobal = ("maxglobal" in header_text_lower or "max global" in header_text_lower)
            has_maxflex = ("maxflex" in header_text_lower or "max flex" in header_text_lower)
            has_maxwell = ("maxwell" in header_text_lower or "max well" in header_text_lower)
            has_globalcare = ("globalcare" in header_text_lower)

            if has_maxhealth and has_maxmed:
                header_rule_profile = "maxmed"
                print("DEBUG: Header profile detected in network detection: MaxHealth+Maxmed")
            elif has_maxhealth and has_maxglobal:
                header_rule_profile = "maxglobal"
                print("DEBUG: Header profile detected in network detection: MaxHealth+Maxglobal")
            elif has_maxhealth and has_maxflex:
                header_rule_profile = "maxflex"
                print("DEBUG: Header profile detected in network detection: MaxHealth+Maxflex")
            elif has_maxhealth and has_maxwell:
                header_rule_profile = "maxwell"
                print("DEBUG: Header profile detected in network detection: MaxHealth+Maxwell")
        except Exception as header_err:
            print(f"DEBUG: Header profile detection skipped due to error: {header_err}")
        
        # Get all possible local network values from database (use cached version if available)
        from app.services.product_service import ProductService
        if hasattr(_process_file_for_network_detection, '_cached_local_networks'):
            all_local_networks = _process_file_for_network_detection._cached_local_networks
        else:
            all_local_networks = ProductService.get_all_local_networks(sql_server_db, include_archived=False)
            _process_file_for_network_detection._cached_local_networks = all_local_networks
        print(f"DEBUG: Found {len(all_local_networks)} distinct local networks in database: {all_local_networks[:10]}...")  # Show first 10
        
        # Initialize insurer variables
        matched_insurer = None
        matched_insurer_id = None
        insurer_source = None  # Track source: "logo" or "text"
        
        # METHOD 1: Extract insurer from logo/images using AWS Textract (PRIORITY)
        # Logos are often more reliable than text extraction
        insurer_from_logo = None
        if textract_parser.client:
            try:
                # Extract images from PDF (first 2 pages - logos are usually on first page)
                images = company_detector.extract_images_from_pdf(temp_file_path, max_images=5, max_pages=2)
                # Also scan last page for footer logos if we have room
                if len(images) < 5:
                    remaining = 5 - len(images)
                    footer_images = company_detector.extract_images_from_pdf(
                        temp_file_path, max_images=remaining, max_pages=1, from_end=True
                    )
                    if footer_images:
                        images.extend(footer_images)
                if images:
                    print(f"DEBUG: Extracted {len(images)} images from PDF for insurer logo detection")
                    # Use Textract to extract text from logo images
                    for img_idx, img in enumerate(images):
                        try:
                            # Convert PIL Image to bytes (PNG format)
                            img_bytes = io.BytesIO()
                            img.save(img_bytes, format='PNG')
                            img_bytes.seek(0)
                            image_bytes = img_bytes.read()
                            
                            # Use AWS Textract to extract text from image (with backoff for rate limits)
                            from botocore.exceptions import ClientError
                            response = None
                            for attempt in range(2):  # Retry once on rate limit
                                try:
                                    time.sleep(0.3)  # Delay before calling Textract
                                    response = textract_parser.client.detect_document_text(
                                        Document={'Bytes': image_bytes}
                                    )
                                    break
                                except ClientError as e:
                                    error_code = e.response.get('Error', {}).get('Code', '')
                                    if error_code == 'ProvisionedThroughputExceededException' and attempt < 1:
                                        print(f"DEBUG: [RATE LIMIT] Logo OCR hit throughput limit. Backoff 2s...")
                                        time.sleep(2)
                                        continue
                                    else:
                                        raise
                            
                            if response:
                                # Extract text from response
                                logo_text_blocks = []
                                for block in response.get('Blocks', []):
                                    if block.get('BlockType') == 'LINE':
                                        text = block.get('Text', '').strip()
                                        if text:
                                            logo_text_blocks.append(text)
                                
                                logo_text = ' '.join(logo_text_blocks)
                                if logo_text:
                                    print(f"DEBUG: Extracted text from logo image {img_idx + 1}: {logo_text[:100]}")

                                    # Extract just company name keywords from logo text (remove policy numbers, dates, etc.)
                                    # Limit logo text to first 200 chars to avoid SQL errors with very long strings
                                    logo_text_limited = logo_text[:200] if len(logo_text) > 200 else logo_text

                                    # Extract company name keywords - look for common insurer name patterns
                                    logo_text_lower = logo_text_limited.lower()
                                    if "globalcare" in logo_text_lower:
                                        has_globalcare_in_logo = True
                                        print("DEBUG: Globalcare detected in logo text.")

                                    company_name_parts = []

                                    # Explicit logo keyword overrides (highest priority)
                                    # If ISON is present in the logo, prefer ISON even if Dubai Insurance text is also present
                                    if "slice of wellness" in logo_text_lower:
                                        logo_text_for_matching = "Orange"
                                        print("DEBUG: Slice of Wellness detected in logo text; forcing insurer match to Orange.")
                                    elif re.search(r"\borange\b", logo_text_lower):
                                        logo_text_for_matching = "Orange"
                                        print("DEBUG: Orange detected in logo text; forcing insurer match to Orange.")
                                    elif re.search(r"\bison\b", logo_text_lower):
                                        logo_text_for_matching = "ISON"
                                        print("DEBUG: ISON detected in logo text; forcing insurer match to ISON.")
                                    elif re.search(r"\bdubai\s*care\b|\bdubaicare\b", logo_text_lower):
                                        logo_text_for_matching = "Dubai Insurance (DIN)"
                                        print("DEBUG: DubaiCare detected in logo text; forcing insurer match to DIN.")
                                    else:
                                        logo_text_for_matching = None

                                    if not logo_text_for_matching:
                                        # Common insurer name patterns to look for
                                        insurer_patterns = [
                                            'dubai insurance', 'dubaiinsurance', 'orange', 'daman', 'allianz', 'bupa', 'cigna',
                                            'adnic', 'orient', 'sukoon', 'takaful emarat', 'takaful', 'emarat', 'nextcare',
                                            'hansemerkur', 'april', 'national', 'islamic', 'ison secure', 'ison',
                                            'dubaicare', 'dubai care'
                                        ]

                                        # Find insurer name patterns in logo text
                                        for pattern in insurer_patterns:
                                            if pattern in logo_text_lower:
                                                # Extract the phrase containing this pattern (up to 5 words)
                                                pattern_index = logo_text_lower.find(pattern)
                                                if pattern_index >= 0:
                                                    # Get words around the pattern
                                                    words = logo_text_limited.split()
                                                    pattern_words = pattern.split()
                                                    # Find where pattern starts in words
                                                    for i in range(len(words) - len(pattern_words) + 1):
                                                        if ' '.join(words[i:i+len(pattern_words)]).lower() == pattern:
                                                            # Extract 2 words before and 2 after
                                                            start_idx = max(0, i - 2)
                                                            end_idx = min(len(words), i + len(pattern_words) + 2)
                                                            phrase = ' '.join(words[start_idx:end_idx])
                                                            if phrase and len(phrase) < 100:
                                                                company_name_parts.append(phrase)
                                                            break

                                        # Use extracted company name parts or first few words of logo text
                                        if company_name_parts:
                                            logo_text_for_matching = ' '.join(company_name_parts[:2])  # Use first 2 matches
                                        else:
                                            # Fallback: use first 3-5 words (usually contains company name)
                                            words = logo_text_limited.split()
                                            logo_text_for_matching = ' '.join(words[:5]) if len(words) >= 5 else logo_text_limited

                                    # Limit to 100 chars max to avoid SQL errors
                                    logo_text_for_matching = logo_text_for_matching[:100]
                                    print(f"DEBUG: Extracted company name from logo for matching: '{logo_text_for_matching}'")

                                    # Try to match this text against Insurers table
                                    try:
                                        insurer_match_logo = _match_insurer_name(sql_server_db, logo_text_for_matching, insurers_cache)
                                    except Exception as match_error:
                                        print(f"DEBUG: Error matching insurer from logo text: {match_error}. Trying with shorter text...")
                                        _safe_sql_server_rollback(sql_server_db)
                                        # Try with just first 50 chars
                                        logo_text_for_matching = logo_text_limited[:50]
                                        try:
                                            insurer_match_logo = _match_insurer_name(sql_server_db, logo_text_for_matching, insurers_cache)
                                        except Exception as retry_err:
                                            _safe_sql_server_rollback(sql_server_db)
                                            print(f"DEBUG: Retry insurer match also failed: {retry_err}")
                                            insurer_match_logo = {"insurer": None, "insurer_id": None}

                                    if insurer_match_logo.get('insurer') and insurer_match_logo.get('insurer') != "NOT AVAILABLE":
                                        insurer_from_logo = insurer_match_logo.get('insurer')
                                        matched_insurer_id = insurer_match_logo.get('insurer_id')
                                        insurer_source = "logo"
                                        print(f"DEBUG: [LOGO] Matched insurer from logo: '{insurer_from_logo}', ID: {matched_insurer_id}")
                                        if matched_insurer_id not in (None, 5):
                                            break  # Found real insurer from logo, stop processing more images
                                    else:
                                        # Try fuzzy matching for OCR errors (e.g., "ULaic Damar" -> "DAMAN")
                                        # Check if logo text contains common insurer name keywords
                                        logo_text_lower = logo_text.lower()
                                        from sqlalchemy import text as sql_text

                                        # First, identify key keywords in logo text to filter insurers
                                        # This prevents false matches (e.g., "DUBAIINSURANCE" matching "ALLIANZ")
                                        logo_keywords = []
                                        important_keywords = [
                                            'dubai', 'abu', 'dhabi', 'sharjah', 'ajman', 'ras', 'al', 'khaimah', 'fujairah',
                                            'orange', 'daman', 'allianz', 'bupa', 'cigna', 'adnic', 'orient', 'sukoon', 'takaful',
                                            'emarat', 'nextcare', 'hansemerkur', 'april', 'national', 'islamic', 'insurance',
                                            'ison', 'dubaicare', 'care'
                                        ]

                                        for keyword in important_keywords:
                                            if keyword in logo_text_lower:
                                                logo_keywords.append(keyword)
                                                print(f"DEBUG: Found keyword '{keyword}' in logo text")

                                        # Build query to filter insurers based on keywords found in logo
                                        if logo_keywords:
                                            # Only check insurers that contain at least one of the keywords found in logo
                                            keyword_conditions = ' OR '.join([f"UPPER(InsurerName) LIKE '%{kw.upper()}%'" for kw in logo_keywords])
                                            insurers_query = sql_text(f"""
                                                SELECT ID, InsurerName
                                                FROM dbo.Insurers
                                                WHERE IsArchived = 0
                                                  AND ({keyword_conditions})
                                            """)
                                        else:
                                            # No keywords found, check all insurers (fallback)
                                            insurers_query = sql_text("""
                                                SELECT ID, InsurerName
                                                FROM dbo.Insurers
                                                WHERE IsArchived = 0
                                            """)

                                        print(f"DEBUG: Filtering insurers by keywords: {logo_keywords}")

                                        all_insurers = []
                                        if insurers_cache:
                                            # Prefer in-memory cache — avoids concurrent SQL on a shared/poisoned session
                                            for insurer_name_upper, (insurer_id, insurer_name) in insurers_cache.items():
                                                if insurer_id == 5:
                                                    continue
                                                if logo_keywords and not any(kw.upper() in insurer_name_upper for kw in logo_keywords):
                                                    continue
                                                all_insurers.append((insurer_id, insurer_name))
                                        else:
                                            try:
                                                all_insurers_result = sql_server_db.execute(insurers_query)
                                                all_insurers = all_insurers_result.fetchall()
                                            except Exception as fuzzy_sql_err:
                                                _safe_sql_server_rollback(sql_server_db)
                                                print(f"DEBUG: Fuzzy insurer SQL failed: {fuzzy_sql_err}")
                                                all_insurers = []
                                        print(f"DEBUG: Checking {len(all_insurers)} insurers for fuzzy matching")
                                        
                                        for insurer_row in all_insurers:
                                            insurer_name = insurer_row[1]
                                            insurer_name_lower = insurer_name.lower()
                                            insurer_name_normalized = insurer_name_lower.replace(' ', '').replace('-', '').replace('.', '').replace(',', '')
                                            logo_text_normalized = logo_text_lower.replace(' ', '').replace('-', '').replace('.', '').replace(',', '')
                                            
                                            # Method 1: Exact substring match (highest priority)
                                            # Check if insurer name (normalized) appears as substring in logo text
                                            if insurer_name_normalized in logo_text_normalized:
                                                insurer_from_logo = insurer_name
                                                matched_insurer_id = insurer_row[0]
                                                insurer_source = "logo"
                                                print(f"DEBUG: [LOGO] Exact substring match: '{insurer_from_logo}' found in logo text '{logo_text[:50]}...', ID: {matched_insurer_id}")
                                                break
                                            
                                            # Method 2: Word-based matching (higher priority than character matching)
                                            # Check if significant words from insurer name appear in logo text
                                            insurer_words = [w for w in insurer_name_lower.split() if len(w) > 2]  # Only words > 2 chars
                                            
                                            if len(insurer_words) > 0:
                                                # Check if words appear in logo text (checking both individual words and combined text)
                                                word_matches = 0
                                                key_words_found = []
                                                for ins_word in insurer_words:
                                                    # Check if word appears in logo text (as whole word or substring)
                                                    if ins_word in logo_text_lower or ins_word in logo_text_normalized:
                                                        word_matches += 1
                                                        key_words_found.append(ins_word)
                                                
                                                # For single-word insurers, require exact or high substring match
                                                if len(insurer_words) == 1:
                                                    insurer_word = insurer_words[0]
                                                    if len(insurer_word) >= 4:  # At least 4 chars
                                                        # Check if word appears in logo text (exact or substring)
                                                        if insurer_word in logo_text_lower or insurer_word in logo_text_normalized:
                                                            insurer_from_logo = insurer_name
                                                            matched_insurer_id = insurer_row[0]
                                                            insurer_source = "logo"
                                                            print(f"DEBUG: [LOGO] Single-word match: '{insurer_from_logo}' in logo text '{logo_text[:50]}...', ID: {matched_insurer_id}")
                                                            break
                                                        # Try fuzzy matching for OCR errors (e.g., "damar" -> "daman")
                                                        # Check if logo text contains a word that's very similar to insurer word
                                                        logo_words_list = logo_text_lower.split()
                                                        for logo_word in logo_words_list:
                                                            if len(logo_word) >= 4:
                                                                # Check character similarity (at least 80% of characters match in order)
                                                                insurer_chars = list(insurer_word)
                                                                logo_chars = list(logo_word)
                                                                # Find longest consecutive match
                                                                max_consec = 0
                                                                for start in range(len(logo_chars)):
                                                                    consec = 0
                                                                    idx = start
                                                                    for char in insurer_chars:
                                                                        if idx < len(logo_chars) and logo_chars[idx] == char:
                                                                            consec += 1
                                                                            idx += 1
                                                                        else:
                                                                            break
                                                                    max_consec = max(max_consec, consec)
                                                                similarity = max_consec / len(insurer_chars) if len(insurer_chars) > 0 else 0
                                                                # Also check reverse (insurer word in logo word with 1-2 char difference)
                                                                if similarity >= 0.8 or (insurer_word[:4] in logo_word and len(logo_word) <= len(insurer_word) + 2):
                                                                    insurer_from_logo = insurer_name
                                                                    matched_insurer_id = insurer_row[0]
                                                                    insurer_source = "logo"
                                                                    print(f"DEBUG: [LOGO] Single-word fuzzy match ({similarity:.0%}): '{insurer_from_logo}' matched to '{logo_word}' in logo text, ID: {matched_insurer_id}")
                                                                    break
                                                        if insurer_from_logo:
                                                            break
                                                
                                                # For multi-word insurers, prioritize key words like "dubai", "national", "insurance"
                                                elif len(insurer_words) >= 2:
                                                    # Key words that are important (city names, "national", "insurance", etc.)
                                                    important_words = ['dubai', 'abu', 'dhabi', 'sharjah', 'national', 'insurance', 'takaful', 'islamic']
                                                    important_matches = sum(1 for word in insurer_words if word in important_words and word in key_words_found)
                                                    
                                                    # If we have key location/type words, be more lenient
                                                    if important_matches > 0:
                                                        # Require at least 2 words including at least 1 important word
                                                        if word_matches >= 2 and important_matches >= 1:
                                                            insurer_from_logo = insurer_name
                                                            matched_insurer_id = insurer_row[0]
                                                            insurer_source = "logo"
                                                            print(f"DEBUG: [LOGO] Word-based match ({word_matches}/{len(insurer_words)} words, {important_matches} important): '{insurer_from_logo}' in logo text '{logo_text[:50]}...', ID: {matched_insurer_id}")
                                                            break
                                                    # All words must be found for multi-word names without important words
                                                    elif word_matches == len(insurer_words):
                                                        insurer_from_logo = insurer_name
                                                        matched_insurer_id = insurer_row[0]
                                                        insurer_source = "logo"
                                                        print(f"DEBUG: [LOGO] Word-based match (all {word_matches} words found): '{insurer_from_logo}' in logo text '{logo_text[:50]}...', ID: {matched_insurer_id}")
                                                        break
                                                    # Or at least 75% of words for longer names
                                                    elif word_matches >= len(insurer_words) * 0.75:
                                                        insurer_from_logo = insurer_name
                                                        matched_insurer_id = insurer_row[0]
                                                        insurer_source = "logo"
                                                        print(f"DEBUG: [LOGO] Word-based match ({word_matches}/{len(insurer_words)} words): '{insurer_from_logo}' in logo text '{logo_text[:50]}...', ID: {matched_insurer_id}")
                                                        break
                                            
                                            # Method 3: Strict character overlap (only for short names or high confidence)
                                            # Only use for names <= 8 characters to avoid false matches
                                            if len(insurer_name_normalized) <= 8 and len(insurer_name_normalized) > 0:
                                                # Check if insurer name appears as consecutive substring (allowing some OCR errors)
                                                # Try to find the insurer name characters in order within logo text
                                                insurer_chars = list(insurer_name_normalized)
                                                logo_chars = list(logo_text_normalized)
                                                
                                                # Find longest consecutive match
                                                max_consecutive = 0
                                                for start_idx in range(len(logo_chars)):
                                                    consecutive = 0
                                                    logo_idx = start_idx
                                                    for char in insurer_chars:
                                                        if logo_idx < len(logo_chars) and logo_chars[logo_idx] == char:
                                                            consecutive += 1
                                                            logo_idx += 1
                                                        else:
                                                            break
                                                    max_consecutive = max(max_consecutive, consecutive)
                                                
                                                match_ratio = max_consecutive / len(insurer_chars) if len(insurer_chars) > 0 else 0
                                                # Require at least 80% consecutive match for short names
                                                if match_ratio >= 0.8:
                                                    insurer_from_logo = insurer_name
                                                    matched_insurer_id = insurer_row[0]
                                                    insurer_source = "logo"
                                                    print(f"DEBUG: [LOGO] Character match ({match_ratio:.0%} consecutive): '{insurer_from_logo}' in logo text '{logo_text[:50]}...', ID: {matched_insurer_id}")
                                                    break
                                    
                                    if insurer_from_logo:
                                        break  # Found insurer via fuzzy match, stop processing more images
                        except Exception as e:
                            print(f"DEBUG: Could not process logo image {img_idx + 1} for insurer detection: {e}")
                            continue
            except Exception as e:
                print(f"DEBUG: Could not extract images from PDF for insurer detection: {e}")

        # Fallback OCR: scan header/footer regions for branding text (useful when logos are not extracted as images)
        # Skip when a real insurer was already matched from logo — saves ~4 Textract calls per category
        # and avoids worker timeouts when multiple categories of the same TOB run in parallel.
        header_footer_text = ""
        already_have_logo_insurer = bool(
            insurer_from_logo
            and insurer_from_logo != "OTHER / NOT AVAILABLE"
            and matched_insurer_id not in (None, 5)
        )
        if already_have_logo_insurer:
            print(
                f"DEBUG: Skipping header/footer OCR — insurer already matched from logo "
                f"('{insurer_from_logo}', ID: {matched_insurer_id})"
            )
        elif textract_parser.client:
            try:
                import fitz

                def _ocr_image_region(img: Image.Image) -> str:
                    try:
                        img_bytes = io.BytesIO()
                        img.save(img_bytes, format='PNG')
                        img_bytes.seek(0)
                        image_bytes = img_bytes.read()
                        response = textract_parser.client.detect_document_text(Document={'Bytes': image_bytes})
                        text_blocks = []
                        for block in response.get('Blocks', []):
                            if block.get('BlockType') == 'LINE':
                                text = block.get('Text', '').strip()
                                if text:
                                    text_blocks.append(text)
                        return ' '.join(text_blocks)
                    except Exception as ocr_err:
                        print(f"DEBUG: Header/Footer OCR failed: {ocr_err}")
                        return ""

                doc = fitz.open(temp_file_path)
                if len(doc) > 0:
                    page_indices = [0]
                    if len(doc) > 1:
                        page_indices.append(len(doc) - 1)
                    for idx in page_indices:
                        page = doc[idx]
                        pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                        img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                        w, h = img.size
                        header = img.crop((0, 0, w, int(h * 0.2)))
                        footer = img.crop((0, int(h * 0.8), w, h))
                        for region_name, region_img in [("header", header), ("footer", footer)]:
                            region_text = _ocr_image_region(region_img)
                            if region_text:
                                print(f"DEBUG: OCR text from {region_name} region (page {idx}): {region_text[:100]}")
                                header_footer_text += " " + region_text
                doc.close()
            except Exception as hf_err:
                print(f"DEBUG: Header/Footer OCR skipped due to error: {hf_err}")

        # Pre-LLM text hint: if Orange branding appears in text, keep it as a fallback.
        insurer_hint_from_text = None
        try:
            combined_text = (extracted_text or "") + " " + (header_footer_text or "")
            extracted_text_lower = combined_text.lower()
            extracted_text_norm = re.sub(r"[^a-z0-9]", "", extracted_text_lower)
            has_orange_word = bool(re.search(r"\b[o0]range\b", extracted_text_lower))
            has_orange_norm = "orange" in extracted_text_norm or "0range" in extracted_text_norm
            has_slice = "slice of wellness" in extracted_text_lower or "sliceofwellness" in extracted_text_norm

            if has_orange_word or has_orange_norm or has_slice:
                insurer_hint_from_text = "Orange"
                print("DEBUG: Detected 'Orange' branding in PDF text; setting insurer hint to Orange.")
        except Exception as hint_err:
            print(f"DEBUG: Insurer hint detection skipped due to error: {hint_err}")
        
        # METHOD 2: Extract claim_handler, local_network, insurer, and TPA from PDF text using LLM
        # When category is provided (e.g. "B"), use only that category's section so we get that page's network (e.g. NAS SRN for Cat B, not NAS GN from Cat A)
        text_for_llm = extracted_text
        cigna_plan_from_section = None
        if category and str(category).strip():
            category_section = _extract_category_section_from_tob_text(extracted_text, category)
            if category_section and len(category_section) >= 50:
                text_for_llm = category_section
        # Single-plan SmartCare brochures name their plan throughout ("SmartCare by Cigna - Plan 2",
        # "Cigna Plan 2", "SmartCare Plan - 2.DXB") but list every Cigna Open network as ticked, so the
        # plan number is the only reliable tier signal. Multi-category TOBs name several plans and
        # fall through to the per-category section search below.
        if product_normalized and product_normalized.lower() == "maxglobal":
            plan_source_text = f"{extracted_text or ''} {header_footer_text or ''}"
            document_plan_numbers = {
                m.group(1)
                for m in re.finditer(
                    r"\b(?:cigna|smart\s*care(?:\s+by\s+cigna)?)\s*[-–]?\s*plan\s*[-–]?\s*([123])\b",
                    plan_source_text,
                    re.IGNORECASE,
                )
            }
            if len(document_plan_numbers) == 1:
                plan_number = next(iter(document_plan_numbers))
                cigna_plan_from_section = (0, f"SmartCare {plan_number}")
                print(f"DEBUG: Cigna/SmartCare - document names only Plan {plan_number} -> local_network 'SmartCare {plan_number}'")
        # Cigna/SmartCare: the plan the category section is about (e.g. "SmartCare by Cigna - plan 2") determines the tier
        section_plan_numbers: List[int] = []
        if not cigna_plan_from_section and category and str(category).strip() and text_for_llm and product_normalized and product_normalized.lower() == "maxglobal":
            section_lower = text_for_llm.lower()
            if "smartcare" in section_lower or "cigna" in section_lower:
                section_plan_numbers = _cigna_plan_mentions(text_for_llm)
                plan_number = _pick_cigna_plan_number(text_for_llm)
                if plan_number:
                    cigna_plan_from_section = (0, f"Cigna Open {plan_number}")
                    print(
                        f"DEBUG: Cigna/SmartCare - category section names plans {section_plan_numbers} "
                        f"-> will use '{cigna_plan_from_section[1]}' for local_network"
                    )
        # Always run LLM extraction for claim_handler and local_network
        # For insurer: use logo result if found, otherwise use LLM result
        llm_result = None
        extracted_insurer_name = None
        extracted_tpa = None
        # Precompute uppercase text once for simple claim-handler presence checks (use same text we send to LLM for validation)
        extracted_text_upper = text_for_llm.upper()
        # Core claim handler names we care about (NAS, NEURON, MEDNET)
        core_network_names_present = any(name in extracted_text_upper for name in ["NAS", "NEURON", "MEDNET"])
        try:
            # Run LLM extraction in thread pool to avoid blocking event loop
            llm_result = await asyncio.to_thread(_extract_network_info_with_llm, text_for_llm, allowed_networks, all_local_networks)
            if llm_result:
                extracted_insurer_name = llm_result.get('insurer')
                extracted_tpa = llm_result.get('tpa')
                if llm_result.get('claim_handler') or llm_result.get('local_network') or extracted_insurer_name or extracted_tpa:
                    print(f"DEBUG: Using LLM extraction results: {llm_result}")
        except Exception as e:
            print(f"DEBUG: LLM extraction not available or failed: {e}. Using regex-based extraction.")

        # Heuristic override: if ISON is explicitly present in text, prefer ISON over generic insurer mentions
        text_for_llm_lower = text_for_llm.lower()
        has_dubaicare = bool(re.search(r"\bdubai\s*care\b|\bdubaicare\b", text_for_llm_lower))
        # Viventa footers say "underwritten by Dubai Insurance Company", which the LLM reports
        # as the insurer; the logo OCR also tends to drop the leading "V" ("iventa").
        brand_text_lower = f"{extracted_text or ''} {header_footer_text or ''}".lower()
        has_viventa = bool(re.search(r"\bviventa", brand_text_lower))
        if has_viventa:
            print("DEBUG: Detected 'Viventa' in PDF text; overriding extracted insurer to VIVENTA (DIN).")
            extracted_insurer_name = "VIVENTA (DIN)"
        elif has_dubaicare:
            print("DEBUG: Detected 'DubaiCare' in PDF text; overriding extracted insurer to Dubai Insurance (DIN).")
            extracted_insurer_name = "Dubai Insurance (DIN)"
        elif re.search(r"\bison\b", text_for_llm_lower):
            if not extracted_insurer_name or "ison" not in extracted_insurer_name.lower():
                print("DEBUG: Detected 'ISON' in PDF text; overriding extracted insurer to ISON.")
                extracted_insurer_name = "ISON"
        elif not extracted_insurer_name and insurer_hint_from_text:
            extracted_insurer_name = insurer_hint_from_text
            print(f"DEBUG: Using insurer hint from text: '{extracted_insurer_name}'")
        
        # Use insurer from logo if found and it's a REAL insurer (not the generic "OTHER / NOT AVAILABLE").
        # If logo only yields "OTHER / NOT AVAILABLE" (ID: 5) but LLM found a specific insurer (e.g. MEDGULF),
        # prefer the LLM-based insurer instead of the generic fallback.
        if insurer_from_logo and insurer_from_logo != "OTHER / NOT AVAILABLE" and matched_insurer_id not in (None, 5):
            matched_insurer = insurer_from_logo
            insurer_source = "logo"
            print(f"DEBUG: Using insurer from logo: '{matched_insurer}' (ID: {matched_insurer_id})")
        elif extracted_insurer_name:
            # Match insurer name from text to database
            print(f"DEBUG: Extracted insurer name from LLM text: '{extracted_insurer_name}'")
            insurer_match = _match_insurer_name(sql_server_db, extracted_insurer_name, insurers_cache)
            matched_insurer = insurer_match.get('insurer')
            matched_insurer_id = insurer_match.get('insurer_id')
            insurer_source = "text"
            print(f"DEBUG: [TEXT] Matched insurer from text: '{matched_insurer}', ID: {matched_insurer_id}")
        elif insurer_from_logo:
            # No specific insurer found from text; fall back to whatever logo gave (likely "OTHER / NOT AVAILABLE")
            matched_insurer = insurer_from_logo
            insurer_source = "logo"
            print(f"DEBUG: Using fallback insurer from logo: '{matched_insurer}' (ID: {matched_insurer_id})")
        else:
            print(f"DEBUG: No insurer name extracted from logo or LLM text")

        if not matched_insurer or matched_insurer_id in (None, 5):
            mentioned_insurer = _most_mentioned_insurer_in_text(
                f"{extracted_text or ''} {header_footer_text or ''}", insurers_cache
            )
            if mentioned_insurer:
                mention_match = _match_insurer_name(sql_server_db, mentioned_insurer, insurers_cache)
                if mention_match.get("insurer") and mention_match.get("insurer_id") not in (None, 5):
                    matched_insurer = mention_match.get("insurer")
                    matched_insurer_id = mention_match.get("insurer_id")
                    insurer_source = "text"
                    print(
                        f"DEBUG: [TEXT] No insurer from logo/LLM; using insurer named most often in PDF text: "
                        f"'{matched_insurer}' (ID: {matched_insurer_id})"
                    )
        
        # Note: company_name from product detection will be used as fallback in the analyze-tob endpoint
        # after network_result is returned, if insurer is still not found
        
        # SPECIAL CASE: If insurer is QIC (QATAR INSURANCE COMPANY), default claim handler to NAS
        if matched_insurer and "QIC" in matched_insurer.upper():
            print(f"DEBUG: Detected insurer is QIC (Qatar Insurance Company). Setting claim handler to NAS by default.")
            # We will override detected_network to NAS below
        
        # If LLM found claim handler, validate it exists in PDF text before using it
        # DEFAULT RULE: When no claim handler is found or unknown → default to MEDNET
        detected_network = None
        if llm_result and llm_result.get('claim_handler'):
            llm_claim_handler = llm_result.get('claim_handler')
            # Validate that the claim handler actually appears in the PDF text (use same text as LLM, i.e. category section when applicable)
            extracted_text_lower = text_for_llm.lower()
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
        # PRIORITY 0: For columnar table layout (e.g. Sukoon TOB with Category 1 | Category 2 columns),
        # extract network from the correct column - section extraction fails for table layout.
        local_network = None
        original_llm_local_network = None  # Preserve original LLM value
        original_detected_local_network = None  # Preserve any detected value (LLM or regex) for mapping checks
        if category and str(category).strip():
            # A direct Network label/value row is the strongest signal (for
            # example, the summary row ``Network | Silver Premium``).  Run it
            # before the older heuristics, because those may find a later
            # network mention such as Gold in the benefits text.
            network_row = _extract_local_network_from_network_row(
                text_for_llm,
                all_local_networks,
            )
            if network_row:
                local_network = network_row
                original_detected_local_network = network_row
                print(f"DEBUG: Local network from explicit Network row: {local_network}")

            paired_network = _extract_local_network_paired_with_category(
                extracted_text, category, all_local_networks
            )
            if not local_network and paired_network:
                local_network = paired_network
                original_detected_local_network = paired_network
                print(f"DEBUG: Local network from category-paired NAS label: {local_network}")
            table_network = _extract_local_network_from_table_layout(extracted_text, category, all_local_networks)
            if not local_network and table_network:
                local_network = table_network
                original_detected_local_network = table_network
                print(f"DEBUG: Local network from table layout: {local_network}")
            # Use full extracted_text for row-based column selection so category ordering
            # (A/B or C/D) remains visible even when text_for_llm is narrowed to one section.
            if not local_network and extracted_text:
                tier_row_network = _extract_local_network_from_network_tier_row(extracted_text, category, all_local_networks)
                if tier_row_network:
                    local_network = tier_row_network
                    original_detected_local_network = tier_row_network
                    print(f"DEBUG: Local network from network tier row: {local_network}")
            if not local_network and extracted_text:
                net_app = _extract_local_network_from_network_applicable(extracted_text, category=category)
                if net_app:
                    local_network = net_app
                    original_detected_local_network = net_app
                    print(f"DEBUG: Local network from 'Network Applicable': {local_network}")
            if not local_network:
                category_row_network = _extract_local_network_from_category_rows(extracted_text, category)
                if category_row_network:
                    local_network = category_row_network
                    original_detected_local_network = category_row_network
                    print(f"DEBUG: Local network from category rows: {local_network}")
            # Generic summary tables (like "Network | Silver Premium") are
            # authoritative when present.  Check them before accepting the
            # LLM's local_network fallback below.
        # First, try to use LLM result if available (when table extraction didn't find it)
        if not local_network and llm_result and llm_result.get('local_network'):
            original_llm_local_network = llm_result.get('local_network')
            local_network = original_llm_local_network
            original_detected_local_network = original_llm_local_network  # Preserve for mapping
            print(f"DEBUG: Local network from LLM: {local_network}")
        # Cigna/SmartCare: override with plan from category section (e.g. CAT 2 shows "plan 1" -> Cigna Open 1, not Open 3 from list)
        if cigna_plan_from_section:
            llm_open = re.fullmatch(r"\s*cigna\s+open\s+([123])\s*", str((llm_result or {}).get("local_network") or ""), re.IGNORECASE)
            if llm_open and int(llm_open.group(1)) in section_plan_numbers:
                local_network = f"Cigna Open {llm_open.group(1)}"
                print(f"DEBUG: Keeping LLM local network '{local_network}' - its plan is named in this category section")
            else:
                local_network = cigna_plan_from_section[1]
                print(f"DEBUG: Local network overridden from Cigna/SmartCare category section: {local_network}")
            original_detected_local_network = local_network
        
        # If LLM didn't find local_network, fall back to regex-based extraction
        # Use text_for_llm (category-specific section) so we get each category's network, not another category's
        text_for_local_network = text_for_llm
        if not local_network:
            extracted_text_lower = text_for_local_network.lower()
        
        # Track original detected value from regex (before database matching)
        original_regex_detected_value = None
        
        # First, try to extract from common patterns like "(GN)", "(CN)", "GN", "CN" in parentheses
        # This handles cases like "CLASSIC NAS General (GN)" - extract "(GN)" first
        # Prioritize matches near "Network" keyword or common network codes
        parentheses_pattern = r'\(([A-Z0-9+\-]+)\)'
        parentheses_matches = re.findall(parentheses_pattern, text_for_local_network, re.IGNORECASE)
        
        # Common network tier codes (prioritize these)
        common_network_codes = list(_COMMON_NETWORK_CODES)
        
        # PRIORITY 0.5: Explicit NAS tier labels in the (category) text — never span
        # into unrelated "Network refers to..." paragraphs looking for any parentheses.
        if not local_network:
            nas_label_match = _NAS_TIER_WITH_CODE_RE.search(text_for_local_network)
            if nas_label_match:
                match_normalized = nas_label_match.group("code").strip().upper()
                local_network = _map_network_code_to_db_local_network(match_normalized, all_local_networks)
                original_regex_detected_value = match_normalized
                print(
                    f"DEBUG: Matched local_network '{local_network}' from explicit NAS tier label "
                    f"'{nas_label_match.group(0).strip()}'"
                )

        # PRIORITY 1: Check for parentheses near "Network" keyword first (highest priority)
        # Prefer a short window after "Network" / "Network:" so we don't bind an early
        # "Network" word to a later unrelated (SRN)/(DHA)/(FBC) elsewhere in the section.
        if not local_network:
            network_section_pattern = (
                r'Network\s*:?\s{0,40}(?:[^\n]{0,80})?\(([A-Z0-9+\-]+)\)'
            )
            network_section_match = re.search(
                network_section_pattern, text_for_local_network, re.IGNORECASE
            )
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
                # Also handles MetLife Care+ Plan Summary rows: "Network\nPearl"
                network_tier_patterns = [
                    r'Network\s+(?:Within\s+UAE)?:?\s*([A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)?)',  # "Network: Royal" / "Network: Silver Premium"
                    r'Network\s+\([^)]+\)\s*Network\s+Within\s+UAE:?\s*([A-Z][a-zA-Z]+)',  # "Network (...) Network Within UAE: Royal"
                    r'(?m)^Network\s*$[\r\n]+\s*([A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)?)',  # label on one line, value on next
                ]
                
                for pattern_str in network_tier_patterns:
                    matches = re.finditer(pattern_str, text_for_local_network, re.IGNORECASE)
                    for match in matches:
                        tier_name = match.group(1).strip()
                        tier_lower = tier_name.lower()
                        # Skip non-tier labels that sit next to the word Network
                        if tier_lower in ("refers", "applicable", "list", "hospitals", "providers", "tariff", "within", "outside"):
                            continue
                        # Check if it's a known tier name (Royal, Gold, Silver, Pearl, etc.)
                        known_tiers = [
                            'royal', 'gold', 'silver', 'silver premium', 'silver classic',
                            'platinum', 'diamond', 'emerald', 'green', 'ruby', 'pearl',
                            'amber', 'bronze', 'blue', 'jade', 'comprehensive', 'general',
                            'classic', 'premium', 'standard', 'basic', 'exclusive',
                            'executive', 'limited', 'restricted',
                        ]
                        if tier_lower in known_tiers or any(t in tier_lower for t in ('silver', 'premium', 'classic')):
                            # Prefer exact/partial DB match when available
                            for db_local_network in all_local_networks or []:
                                if db_local_network and tier_lower in db_local_network.lower():
                                    local_network = db_local_network
                                    print(f"DEBUG: Matched local_network '{local_network}' from 'Network: {tier_name}' pattern in PDF text")
                                    break
                            # Keep the TOB label itself (e.g. Pearl) for provider mapping even if DB list is empty
                            if not local_network:
                                local_network = tier_name
                                original_regex_detected_value = tier_name
                                print(f"DEBUG: Using TOB Network label '{local_network}' (not in DB list; will map via provider)")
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
                # When multiple networks match, pick the one that appears FIRST in the section
                # (ensures correct network for each category when section has comparison table)
                if not local_network:
                    matches_with_pos: List[Tuple[int, str]] = []
                    for db_local_network in all_local_networks:
                        if not db_local_network:
                            continue
                        db_network_lower = db_local_network.lower().strip()
                        # Check for exact match (case-insensitive) with word boundaries
                        pattern = r'\b' + re.escape(db_network_lower) + r'\b'
                        m = re.search(pattern, extracted_text_lower)
                        if m:
                            matches_with_pos.append((m.start(), db_local_network))
                            continue
                        # Also check for partial matches (e.g., "Short Term" might appear as "short-term")
                        db_words = db_network_lower.split()
                        if len(db_words) > 1:
                            words_found = all(word in extracted_text_lower for word in db_words)
                            if words_found:
                                pattern = r'(?:' + '|'.join([re.escape(word) for word in db_words]) + r')'
                                matches = list(re.finditer(pattern, extracted_text_lower))
                                if len(matches) >= len(db_words):
                                    positions = [x.start() for x in matches]
                                    if max(positions) - min(positions) < 100:
                                        matches_with_pos.append((min(positions), db_local_network))
                    if matches_with_pos:
                        matches_with_pos.sort(key=lambda x: x[0])
                        local_network = matches_with_pos[0][1]
                        print(f"DEBUG: Matched local_network '{local_network}' (earliest in section at pos {matches_with_pos[0][0]}) from database in PDF text")
        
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
        # BUT: if we have a Cigna/SmartCare plan mapping from the category section, prefer that
        if original_llm_local_network:
            if cigna_plan_from_section:
                # Cigna/SmartCare tier was already decided from the category section (LLM kept when the section agrees)
                print(f"DEBUG: Cigna/SmartCare local_network '{local_network}' decided from category section (LLM said '{original_llm_local_network}')")
            elif local_network and local_network.strip() and local_network.strip().upper() != original_llm_local_network.strip().upper():
                print(
                    f"DEBUG: Preserving category-specific local_network '{local_network}' "
                    f"over LLM-detected value '{original_llm_local_network}'"
                )
            else:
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
                        # If value is like "CLASSIC NAS Super Restricted (SRN)", keep the tier code
                        # instead of discarding the whole string because it contains "NAS".
                        code_from_value = None
                        nas_in_value = _NAS_TIER_WITH_CODE_RE.search(local_network)
                        if nas_in_value:
                            code_from_value = nas_in_value.group("code").strip().upper()
                        else:
                            paren_code = re.search(
                                r"\((GN\+|CN\+|SRN|RN|GN|CN)\)",
                                local_network,
                                re.IGNORECASE,
                            )
                            if paren_code:
                                code_from_value = paren_code.group(1).strip().upper()
                        if code_from_value:
                            local_network = _map_network_code_to_db_local_network(
                                code_from_value, all_local_networks
                            )
                            local_network_found = True
                            print(
                                f"DEBUG: Extracted network code '{code_from_value}' from "
                                f"claim-handler-containing value -> '{local_network}'"
                            )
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
        original_detected_network = (
            original_detected_local_network
            if original_detected_local_network
            else (original_llm_local_network if original_llm_local_network else (original_regex_detected_value if original_regex_detected_value else None))
        )
        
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

        # Header-based profile detection only forces product (handled elsewhere).
        # Claim handler should come from "Plan Administered By" and local network from category "Network".
        if header_rule_profile in ("maxmed", "maxglobal", "maxflex", "maxwell"):
            print(
                f"DEBUG: Header profile '{header_rule_profile}' detected; "
                f"no claim_handler/local_network override applied (category='{category}')."
            )

        # If Globalcare is found in header or logo, force insurer to LIVA.
        if has_globalcare or has_globalcare_in_logo:
            liva_match = _match_insurer_name(sql_server_db, "LIVA", insurers_cache)
            if liva_match.get("insurer"):
                matched_insurer = liva_match.get("insurer")
                matched_insurer_id = liva_match.get("insurer_id")
                insurer_source = "header"
                print("DEBUG: Globalcare detected - forcing insurer to LIVA")
        
        # For MaxHealth-branded TOBs, always set insurer to MaxHealth (ID: 47).
        if not (has_globalcare or has_globalcare_in_logo) and header_rule_profile in ("maxmed", "maxglobal", "maxflex", "maxwell"):
            matched_insurer = "MaxHealth"
            matched_insurer_id = 47
            insurer_source = "header"
            print("DEBUG: Header profile detected - forcing insurer to MaxHealth (ID: 47)")
        
        # Helper function to get default network
        # DEFAULT RULE:
        # - For MAXGLOBAL: Always default to NEURON (only maxglobal_neuron plans available in database)
        # - For MAXFLEX: Always default to NEURON (per product design)
        # - For other products: Default to MEDNET if allowed, otherwise use first allowed network
        def get_default_network() -> str:
            # CRITICAL: For MAXGLOBAL, always default to NEURON
            if product_normalized.lower() == "maxglobal":
                if "NEURON" in allowed_networks:
                    return "NEURON"
                return allowed_networks[0] if allowed_networks else "NEURON"
            # CRITICAL: For MAXFLEX, always default to NEURON
            if product_normalized.lower() == "maxflex":
                if "NEURON" in allowed_networks:
                    return "NEURON"
                return allowed_networks[0] if allowed_networks else "NEURON"

            # SPECIAL RULE: For SUKOON, always default claim handler to NEURON (regardless of PDF text).
            # SPECIAL RULE: For other specific insurers, if NO NAS/NEURON/MEDNET is found in PDF text,
            # default claim handler to NEURON instead of MEDNET.
            # Applies when insurer is one of: Oman Insurance, AXA Insurance, GIG, Daman, SAICO, SUKOON.
            # SPECIAL RULE: For QIC (QATAR INSURANCE COMPANY), default claim handler to NAS instead of MEDNET.
            special_insurers_neuron = ["OMAN", "AXA", "GIG", "DAMAN", "SAICO", "SUKOON"]
            special_insurers_nas = ["QIC"]
            insurer_upper = (matched_insurer or "").upper() if 'matched_insurer' in locals() else ""
            is_special_insurer_neuron = any(name in insurer_upper for name in special_insurers_neuron)
            is_special_insurer_nas = any(name in insurer_upper for name in special_insurers_nas)

            # SUKOON: Always default to NEURON (ignore core_network_names_present)
            if "SUKOON" in insurer_upper and "NEURON" in allowed_networks:
                return "NEURON"
            
            if is_special_insurer_nas and not core_network_names_present:
                # Prefer NAS for QIC if it's an allowed network
                if "NAS" in allowed_networks:
                    return "NAS"
                # Fallback to NEURON if NAS not allowed
                if "NEURON" in allowed_networks:
                    return "NEURON"
            elif is_special_insurer_neuron and not core_network_names_present:
                # Prefer NEURON if it's an allowed network
                if "NEURON" in allowed_networks:
                    return "NEURON"

            # For other products, default to MEDNET if allowed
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
                reason=f"No text found in first 2 pages. Defaulting to {default_network} based on product '{product_normalized}'.",
                insurer=matched_insurer,
                insurer_id=matched_insurer_id,
                tpa=extracted_tpa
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
                    reason=(f"Network '{detected_network}' found in PDF via LLM." if source == "llm" else f"Network '{detected_network}' found in PDF") + f" and is allowed for product '{product_normalized}'." + (f" Local network '{local_network}' detected." if local_network else ""),
                    insurer=matched_insurer,
                    insurer_id=matched_insurer_id,
                    tpa=extracted_tpa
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
                    reason=f"Network '{detected_network}' found in PDF but is not allowed for product '{product_normalized}'. Defaulting to {default_network}." + (f" Local network '{local_network}' detected." if local_network else ""),
                    insurer=matched_insurer,
                    insurer_id=matched_insurer_id,
                    tpa=extracted_tpa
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
                reason=(f"No network found in PDF via LLM or regex. Defaulting to {default_network} based on product '{product_normalized}'.") + (f" Local network '{local_network}' detected." if local_network else ""),
                insurer=matched_insurer,
                insurer_id=matched_insurer_id,
                tpa=extracted_tpa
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


async def _process_single_file(
    file_data: TOBFileData,
    file_bytes: bytes,
    total_members_value: Optional[int],
    db: Session,
    sql_server_db: Session,
    default_insurer_cache: Optional[Dict[str, Any]] = None,
    insurers_cache: Optional[Dict[str, tuple]] = None  # **OPTIMIZATION: Cached insurers dict**
) -> CombinedTOBAnalysisWithCategoryResponse:
    """
    Process a single file completely and return analysis result.
    Uses cached file_bytes to avoid multiple reads.
    Optimized with parallel operations within file processing.
    """
    filename = file_data.path
    category = file_data.category
    # Keep payload category for response; resolve for internal processing (network/plan lookup)
    payload_category = (str(category).strip() if category is not None and str(category).strip() else "") or ""

    # Pre-extract text once and reuse it for both network detection and policy holder type detection
    # This ensures consistent results between JSON and form data requests
    extracted_text_for_reuse = None
    try:
        # Create temporary file from bytes to extract text
        with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf', mode='w+b') as temp_file:
            temp_file.write(file_bytes)
            temp_file.flush()
            temp_file_path = temp_file.name

        extracted_text_for_reuse = _extract_text_from_first_two_pages(temp_file_path, max_pages_for_image_pdf=3)
        print(f"DEBUG: Extracted text once for reuse ({len(extracted_text_for_reuse)} chars) - will pass to network detection and policy holder type")
        os.unlink(temp_file_path)
    except Exception as e:
        print(f"DEBUG: Could not pre-extract text for reuse: {e}. Functions will extract independently.")

    # Map payload category to TOB category: if TOB has Cat A/Cat B and payload sends Category B -> use B;
    # if payload sends Cat C and TOB only has A and B -> use first available (A). Use resolved for processing only.
    available_categories = _get_available_categories_from_tob_text(extracted_text_for_reuse or "")
    resolved_category = _resolve_payload_category_to_tob_category(category, available_categories)
    category = (resolved_category if resolved_category is not None else (category or "")).strip() or (category or "")

    # Create UploadFile from cached bytes
    upload_file = _create_upload_file_from_bytes(file_bytes, filename)
    
    if _is_individual_member_count(total_members_value):
        # Individual (1-2 members): Maxwell product; claim handler from TOB, default MEDNET
        product_name = "maxwell"
        allowed_networks = _get_allowed_networks_for_product(product_name)
        
        # PARALLEL: Run network detection and product recommendation concurrently
        upload_file1 = _create_upload_file_from_bytes(file_bytes, filename)
        upload_file2 = _create_upload_file_from_bytes(file_bytes, filename)
        
        network_task = _process_file_for_network_detection(
            upload_file1,
            product_name,
            allowed_networks,
            sql_server_db,
            extracted_text=extracted_text_for_reuse,
            category=category,
            insurers_cache=insurers_cache,
        )
        product_task = _process_file_for_network_recommendation(upload_file2, db, extracted_text=extracted_text_for_reuse)
        
        # Wait for both to complete in parallel
        network_result, product_result = await asyncio.gather(network_task, product_task)
        
        claim_handler_name, claim_handler_id, claim_handler_source = _resolve_maxwell_claim_handler_from_tob(
            network_result, sql_server_db
        )
        network_result.source = claim_handler_source
        
        product_id = _lookup_maxwell_product_id(sql_server_db, claim_handler_id, claim_handler_name)
        
        # Use company_name as fallback for insurer matching if insurer not found
        # Skip if company_name is "Individual" (this is a policy type, not an insurer name)
        final_insurer = network_result.insurer
        final_insurer_id = network_result.insurer_id

        # The product detector is explicitly asked for the insurance company
        # from the TOB.  If that name matches a real insurer, prefer it over a
        # weaker network-text guess (for example NOW HEALTH found in a footer).
        if product_result.company_name and product_result.detected_type == "company":
            explicit_company_match = _match_insurer_name(
                sql_server_db, product_result.company_name, insurers_cache
            )
            if (
                explicit_company_match.get("insurer")
                and explicit_company_match.get("insurer") != "OTHER / NOT AVAILABLE"
            ):
                final_insurer = explicit_company_match.get("insurer")
                final_insurer_id = explicit_company_match.get("insurer_id")
                print(
                    f"DEBUG: Using explicit product company as insurer: "
                    f"'{final_insurer}' (ID: {final_insurer_id})"
                )

        # Header rule: if MaxHealth+Max* was detected from header_text, force insurer to MaxHealth
        if (
            product_result.detected_from == "header_text"
            and product_name.lower() in ("maxmed", "maxglobal", "maxflex", "maxwell")
        ):
            final_insurer = "MaxHealth"
            final_insurer_id = 47
        
        # CRITICAL FIX: If product is maxglobal (Cigna SmartCare), default to CIGNA insurer
        if (not final_insurer or final_insurer == "OTHER / NOT AVAILABLE" or final_insurer_id == 5) and product_name.lower() == "maxglobal" and not (network_result.insurer == "MaxHealth" or network_result.insurer_id == 47):
            print(f"DEBUG: Product is maxglobal (Cigna SmartCare) but insurer not found. Defaulting to CIGNA.")
            from sqlalchemy import text as sql_text
            query_cigna_fallback = sql_text("""
                SELECT ID, InsurerName
                FROM dbo.Insurers
                WHERE IsArchived = 0
                  AND UPPER(InsurerName) LIKE '%CIGNA%'
            """)
            result_cigna_fallback = sql_server_db.execute(query_cigna_fallback)
            match_cigna_fallback = result_cigna_fallback.fetchone()
            if match_cigna_fallback:
                final_insurer = match_cigna_fallback[1]
                final_insurer_id = match_cigna_fallback[0]
                print(f"DEBUG: [FALLBACK] Set insurer to CIGNA for maxglobal product: '{final_insurer}', ID: {final_insurer_id}")
        
        if (not final_insurer or final_insurer == "OTHER / NOT AVAILABLE" or final_insurer_id == 5) and product_result.company_name:
            company_name_lower = (product_result.company_name or "").lower().strip()
            # Skip common non-insurer terms that might be detected as company names
            skip_terms = ["individual", "personal", "family", "group", "company", "corporate"]
            if company_name_lower not in skip_terms:
                company_insurer_match = _match_insurer_name(sql_server_db, product_result.company_name, insurers_cache)
                if company_insurer_match.get('insurer') and company_insurer_match.get('insurer') != "OTHER / NOT AVAILABLE":
                    final_insurer = company_insurer_match.get('insurer')
                    final_insurer_id = company_insurer_match.get('insurer_id')
        
        # Use cached default insurer if available, otherwise query
        if not final_insurer or final_insurer_id is None:
            if default_insurer_cache:
                final_insurer = default_insurer_cache.get('insurer')
                final_insurer_id = default_insurer_cache.get('insurer_id')
            else:
                from sqlalchemy import text as sql_text
                query_not_available = sql_text("""
                    SELECT ID, InsurerName
                    FROM dbo.Insurers
                    WHERE ID = 5 AND IsArchived = 0
                """)
                result_not_available = sql_server_db.execute(query_not_available)
                not_available_insurer = result_not_available.fetchone()
                if not_available_insurer:
                    final_insurer = not_available_insurer[1]
                    final_insurer_id = not_available_insurer[0]
        
        # Suggest policy holder type (can run in parallel with other operations if needed)
        num_members = None
        if total_members_value and isinstance(total_members_value, (int, float)):
            num_members = int(total_members_value)
        elif total_members_value and isinstance(total_members_value, str):
            try:
                num_members = int(total_members_value)
            except ValueError:
                pass
        
        upload_file3 = _create_upload_file_from_bytes(file_bytes, filename)
        policy_holder_suggestion = await _suggest_policy_holder_type_from_tob(
            upload_file=upload_file3,
            num_members=num_members,
            product=product_name,
            detected_type=product_result.detected_type,
            company_name=product_result.company_name,
            extracted_text=extracted_text_for_reuse  # Pass pre-extracted text
        )
        
        return CombinedTOBAnalysisWithCategoryResponse(
            product=product_name,
            product_id=product_id,
            claim_handler=claim_handler_name,
            claim_handler_id=claim_handler_id,
            local_network=network_result.local_network,
            source=network_result.source,
            allowed_networks=network_result.allowed_networks,
            reason=(
                f"Individual policy detected (total_members={total_members_value}). "
                f"Product set to 'Maxwell'. Claim handler '{claim_handler_name}' "
                f"{_maxwell_claim_handler_reason_note(claim_handler_name, claim_handler_source)}. "
                f"{network_result.reason}"
            ),
            company_name=product_result.company_name,
            detected_type=product_result.detected_type,
            detected_from=product_result.detected_from,
            insurer=final_insurer,
            insurer_id=final_insurer_id,
            policy_holder_type=policy_holder_suggestion.get("policy_holder_type"),
            target_group_category=policy_holder_suggestion.get("target_group_category"),
            policy_holder_type_id=policy_holder_suggestion.get("policy_holder_type_id"),
            policy_holder_type_confidence=policy_holder_suggestion.get("confidence"),
            policy_holder_type_reason=policy_holder_suggestion.get("reason"),
            category=payload_category,
            filename=filename,
            plan_recommendation=None,  # Will be filled in batch
            tpa=network_result.tpa
        )
    else:
        # PARALLEL: Run product recommendation first, then network detection in parallel with policy holder type
        product_result = await _process_file_for_network_recommendation(upload_file, db, extracted_text=extracted_text_for_reuse)
        product_name = product_result.recommended_network.lower()
        
        allowed_networks = _get_allowed_networks_for_product(product_name)
        
        # PARALLEL: Run network detection and policy holder type suggestion concurrently
        upload_file1 = _create_upload_file_from_bytes(file_bytes, filename)
        upload_file2 = _create_upload_file_from_bytes(file_bytes, filename)
        
        # Prepare policy holder type parameters
        num_members = None
        if total_members_value and isinstance(total_members_value, (int, float)):
            num_members = int(total_members_value)
        elif total_members_value and isinstance(total_members_value, str):
            try:
                num_members = int(total_members_value)
            except ValueError:
                pass
        
        network_task = _process_file_for_network_detection(
            upload_file1,
            product_name,
            allowed_networks,
            sql_server_db,
            extracted_text=extracted_text_for_reuse,
            category=category,
            insurers_cache=insurers_cache,
        )
        policy_task = _suggest_policy_holder_type_from_tob(
            upload_file=upload_file2,
            num_members=num_members,
            product=product_name,
            detected_type=product_result.detected_type,
            company_name=product_result.company_name,
            extracted_text=extracted_text_for_reuse  # Pass pre-extracted text
        )
        
        # Wait for both to complete in parallel
        network_result, policy_holder_suggestion = await asyncio.gather(network_task, policy_task)
        
        # CRITICAL: If product is MAXGLOBAL, force claim handler to NEURON
        # because only maxglobal_neuron plans are available in the database
        if product_name.lower() == "maxglobal":
            network_result.detected_network = "NEURON"
            network_result.source = "default"
            network_result.reason = f"Product is MAXGLOBAL. Claim handler forced to NEURON (only maxglobal_neuron plans available in database). {network_result.reason}"
            print(f"DEBUG: Product is MAXGLOBAL. Forcing claim handler to NEURON.")
        
        # Batch database lookups
        claim_handler_id = None
        if network_result.detected_network:
            claim_handler_id = ProductService.get_network_id_by_name(sql_server_db, network_result.detected_network)
        
        # CRITICAL: For MAXGLOBAL, ensure claim_handler_id is set to NEURON
        # This must happen BEFORE product lookup to get correct product ID
        if product_name.lower() == "maxglobal":
            if not claim_handler_id or network_result.detected_network.upper() != "NEURON":
                # Force NEURON network ID for MAXGLOBAL
                claim_handler_id = ProductService.get_network_id_by_name(sql_server_db, "NEURON")
                if not claim_handler_id:
                    print(f"ERROR: Could not find NEURON network ID in database for MAXGLOBAL product.")
                else:
                    print(f"DEBUG: Set claim_handler_id to {claim_handler_id} (NEURON) for MAXGLOBAL product")
        
        # Get product ID - for MAXGLOBAL, MAXFLEX, MAXMED, and MAXTAILOR, use network-specific product lookup
        # MAXGLOBAL:
        #   MEDNET (Network ID: 1) → Product ID: 25, FolderName: "MAXGLOBAL"
        #   NEURON (Network ID: 4) → Product ID: 28, FolderName: "MAXGLOBAL - NEURON"
        # MAXFLEX:
        #   NAS (Network ID: 3) → Product ID: 15, FolderName: "MAXFLEX - NAS"
        #   NEURON (Network ID: 4) → Product ID: 17, FolderName: "MAXFLEX - NEURON"
        #   MAXNET (Network ID: 5) → Product ID: 21, FolderName: "MAXFLEX-MAXNET"
        #   MEDNET (Network ID: 1) → Product ID: 9, FolderName: "MAXFLEX"
        # MAXMED:
        #   NAS (Network ID: 3) → Product ID: 14, FolderName: "MAXMED - NAS"
        #   NEURON (Network ID: 4) → Product ID: 16, FolderName: "MAXMED - NEURON"
        #   MAXNET (Network ID: 5) → Product ID: 22, FolderName: "MAXMED-MAXNET"
        #   MEDNET (Network ID: 1) → Product ID: 8, FolderName: "MAXMED"
        # MAXTAILOR:
        #   NAS (Network ID: 3) → Product ID: 29, FolderName: "MaxTailor - NAS"
        #   NEURON (Network ID: 4) → Product ID: 30, FolderName: "MaxTailor - Neuron"
        #   MEDNET (Network ID: 1) → Product ID: 23, FolderName: "MAXTAILOR"
        product_id = None
        if product_name.lower() in ["maxflex", "maxmed", "maxtailor"] and network_result.detected_network and claim_handler_id:
            # For MAXFLEX, MAXMED, and MAXTAILOR, use network-specific product lookup
            network_name_upper = network_result.detected_network.upper()
            
            # Try folder name with network suffix first (e.g., "MAXMED - NAS", "MAXFLEX - NEURON")
            # Handle different folder name formats: " - " separator or "-" separator
            product_folder_name_with_network = f"{product_name.upper()} - {network_name_upper}"
            product_folder_name_with_network_alt = f"{product_name.upper()}-{network_name_upper}"
            
            print(f"DEBUG: Looking for {product_name.upper()} product with Network ID {claim_handler_id} (Network: {network_name_upper})")
            
            # Try with " - " separator first
            product_obj = ProductService.get_product_by_folder_name_and_network(
                sql_server_db, 
                product_folder_name_with_network, 
                claim_handler_id
            )
            
            # If not found, try with "-" separator (for MAXNET)
            if not product_obj:
                product_obj = ProductService.get_product_by_folder_name_and_network(
                    sql_server_db, 
                    product_folder_name_with_network_alt, 
                    claim_handler_id
                )
            
            # If still not found, try alternative folder name format (without network suffix)
            if not product_obj:
                product_obj = ProductService.get_product_by_folder_name_and_network(
                    sql_server_db,
                    product_name.upper(),
                    claim_handler_id
                )
                if product_obj:
                    print(f"DEBUG: Found {product_name.upper()} product using alternative lookup (FolderName: '{product_name.upper()}')")
            
            if product_obj:
                product_id = product_obj.ID
                print(f"DEBUG: {product_name.upper()} product ID {product_id} found for {network_name_upper} network (Network ID: {claim_handler_id})")
            else:
                print(f"ERROR: Could not find {product_name.upper()} product for {network_name_upper} network (Network ID: {claim_handler_id}). This will cause plan recommendations to fail.")
        elif product_name.lower() == "maxglobal":
            # For MAXGLOBAL, ALWAYS use NEURON network (Network ID: 4)
            # CRITICAL: Must use network-specific lookup to get correct product ID (28, not 25)
            if not claim_handler_id:
                print(f"ERROR: claim_handler_id is None for MAXGLOBAL product. Cannot lookup product.")
            else:
                # MAXGLOBAL with NEURON uses folder name "MAXGLOBAL - NEURON" (Product ID: 28)
                product_folder_name_with_network = f"{product_name.upper()} - NEURON"
                print(f"DEBUG: Looking for MAXGLOBAL product with FolderName '{product_folder_name_with_network}' and Network ID {claim_handler_id}")
                
                # Debug: List all MAXGLOBAL products to verify folder names
                try:
                    from sqlalchemy import text as sql_text
                    debug_query = sql_text("""
                        SELECT ID, FolderName, HealthInsurancePlanNetworkID, IsArchived
                        FROM dbo.HealthInsuranceProduct
                        WHERE FolderName LIKE :pattern AND IsArchived = 0
                    """)
                    debug_result = sql_server_db.execute(debug_query, {"pattern": f"%{product_name.upper()}%"})
                    debug_products = debug_result.fetchall()
                    print(f"DEBUG: Found {len(debug_products)} MAXGLOBAL products in database:")
                    for prod in debug_products:
                        print(f"  - Product ID: {prod[0]}, FolderName: '{prod[1]}', Network ID: {prod[2]}, Archived: {prod[3]}")
                except Exception as e:
                    print(f"DEBUG: Could not query MAXGLOBAL products: {e}")
                
                product_obj = ProductService.get_product_by_folder_name_and_network(
                    sql_server_db, 
                    product_folder_name_with_network, 
                    claim_handler_id
                )
                
                if not product_obj:
                    print(f"WARNING: Could not find MAXGLOBAL product with FolderName '{product_folder_name_with_network}' and Network ID {claim_handler_id}")
                    # Try alternative folder name format (without network suffix)
                    product_obj = ProductService.get_product_by_folder_name_and_network(
                        sql_server_db,
                        product_name.upper(),
                        claim_handler_id
                    )
                    if product_obj:
                        print(f"DEBUG: Found MAXGLOBAL product using alternative folder name '{product_name.upper()}'")
                
                # DO NOT use fallback without network filter - it will return wrong product (MEDNET's ID 25)
                product_id = product_obj.ID if product_obj else None
                if product_id:
                    print(f"DEBUG: MAXGLOBAL product ID {product_id} found for NEURON network (Network ID: {claim_handler_id})")
                else:
                    print(f"ERROR: Could not find MAXGLOBAL product for NEURON network (Network ID: {claim_handler_id}). This will cause plan recommendations to fail.")
                    # As a last resort, query directly by network ID only
                    try:
                        from sqlalchemy import text as sql_text
                        direct_query = sql_text("""
                            SELECT TOP 1 ID, FolderName
                            FROM dbo.HealthInsuranceProduct
                            WHERE HealthInsurancePlanNetworkID = :network_id
                              AND FolderName LIKE :pattern
                              AND IsArchived = 0
                            ORDER BY ID
                        """)
                        direct_result = sql_server_db.execute(direct_query, {
                            "network_id": claim_handler_id,
                            "pattern": f"%{product_name.upper()}%"
                        })
                        direct_product = direct_result.fetchone()
                        if direct_product:
                            product_id = direct_product[0]
                            print(f"DEBUG: Found MAXGLOBAL product ID {product_id} using direct query (FolderName: '{direct_product[1]}')")
                    except Exception as e:
                        print(f"ERROR: Direct query also failed: {e}")
        else:
            # For other products, use standard folder name lookup
            product_folder_name = product_name.upper()
            product_obj = ProductService.get_product_by_folder_name(sql_server_db, product_folder_name)
            product_id = product_obj.ID if product_obj else None
        
        # Use company_name as fallback for insurer matching if insurer not found
        # Skip if company_name is "Individual" (this is a policy type, not an insurer name)
        final_insurer = network_result.insurer
        final_insurer_id = network_result.insurer_id

        if product_result.company_name and product_result.detected_type == "company":
            explicit_company_match = _match_insurer_name(
                sql_server_db, product_result.company_name, insurers_cache
            )
            if (
                explicit_company_match.get("insurer")
                and explicit_company_match.get("insurer") != "OTHER / NOT AVAILABLE"
            ):
                final_insurer = explicit_company_match.get("insurer")
                final_insurer_id = explicit_company_match.get("insurer_id")
                print(
                    f"DEBUG: Using explicit product company as insurer: "
                    f"'{final_insurer}' (ID: {final_insurer_id})"
                )

        # Header rule: if MaxHealth+Max* was detected from header_text, force insurer to MaxHealth
        if (
            product_result.detected_from == "header_text"
            and product_name.lower() in ("maxmed", "maxglobal", "maxflex", "maxwell")
        ):
            final_insurer = "MaxHealth"
            final_insurer_id = 47
        
        # CRITICAL FIX: If product is maxglobal (Cigna SmartCare), default to CIGNA insurer
        if (not final_insurer or final_insurer == "OTHER / NOT AVAILABLE" or final_insurer_id == 5) and product_name.lower() == "maxglobal" and not (network_result.insurer == "MaxHealth" or network_result.insurer_id == 47):
            print(f"DEBUG: Product is maxglobal (Cigna SmartCare) but insurer not found. Defaulting to CIGNA.")
            from sqlalchemy import text as sql_text
            query_cigna_fallback = sql_text("""
                SELECT ID, InsurerName
                FROM dbo.Insurers
                WHERE IsArchived = 0
                  AND UPPER(InsurerName) LIKE '%CIGNA%'
            """)
            result_cigna_fallback = sql_server_db.execute(query_cigna_fallback)
            match_cigna_fallback = result_cigna_fallback.fetchone()
            if match_cigna_fallback:
                final_insurer = match_cigna_fallback[1]
                final_insurer_id = match_cigna_fallback[0]
                print(f"DEBUG: [FALLBACK] Set insurer to CIGNA for maxglobal product: '{final_insurer}', ID: {final_insurer_id}")
        
        if (not final_insurer or final_insurer == "OTHER / NOT AVAILABLE" or final_insurer_id == 5) and product_result.company_name:
            company_name_lower = (product_result.company_name or "").lower().strip()
            # Skip common non-insurer terms that might be detected as company names
            skip_terms = ["individual", "personal", "family", "group", "company", "corporate"]
            if company_name_lower not in skip_terms:
                company_insurer_match = _match_insurer_name(sql_server_db, product_result.company_name, insurers_cache)
                if company_insurer_match.get('insurer') and company_insurer_match.get('insurer') != "OTHER / NOT AVAILABLE":
                    final_insurer = company_insurer_match.get('insurer')
                    final_insurer_id = company_insurer_match.get('insurer_id')
        
        # Use cached default insurer if available
        if not final_insurer or final_insurer_id is None:
            if default_insurer_cache:
                final_insurer = default_insurer_cache.get('insurer')
                final_insurer_id = default_insurer_cache.get('insurer_id')
            else:
                from sqlalchemy import text as sql_text
                query_not_available = sql_text("""
                    SELECT ID, InsurerName
                    FROM dbo.Insurers
                    WHERE ID = 5 AND IsArchived = 0
                """)
                result_not_available = sql_server_db.execute(query_not_available)
                not_available_insurer = result_not_available.fetchone()
                if not_available_insurer:
                    final_insurer = not_available_insurer[1]
                    final_insurer_id = not_available_insurer[0]
        
        return CombinedTOBAnalysisWithCategoryResponse(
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
            insurer=final_insurer,
            insurer_id=final_insurer_id,
            policy_holder_type=policy_holder_suggestion.get("policy_holder_type"),
            target_group_category=policy_holder_suggestion.get("target_group_category"),
            policy_holder_type_id=policy_holder_suggestion.get("policy_holder_type_id"),
            policy_holder_type_confidence=policy_holder_suggestion.get("confidence"),
            policy_holder_type_reason=policy_holder_suggestion.get("reason"),
            category=payload_category,
            filename=filename,
            plan_recommendation=None,  # Will be filled in batch
            tpa=network_result.tpa
        )


async def _batch_get_plan_recommendations(
    plan_recommendation_requests: List[Dict[str, Any]],
    sql_server_db: Session
) -> Dict[tuple, Optional[Dict[str, Any]]]:
    """
    Batch fetch plan recommendations in parallel.
    
    Args:
        plan_recommendation_requests: List of dicts with keys:
            category, claim_handler_id, product_id, target_group_category,
            local_network, location, product_name
        sql_server_db: Database session
    
    Returns:
        Dict mapping (category, claim_handler_id, product_id) -> plan_recommendation
    """
    if not plan_recommendation_requests:
        return {}
    
    # Create tasks for parallel execution
    tasks = []
    request_keys = []
    
    for req in plan_recommendation_requests:
        key = (req['category'], req['claim_handler_id'], req['product_id'])
        request_keys.append(key)
        tasks.append(
            _get_plan_recommendation_for_category(
                category=req['category'],
                claim_handler_id=req['claim_handler_id'],
                product_id=req['product_id'],
                target_group_category=req['target_group_category'],
                local_network=req['local_network'],
                location=req['location'],
                product_name=req['product_name'],
                sql_server_db=sql_server_db,
                tpa=req.get('tpa'),  # Pass TPA if available
                insurer_name=req.get('insurer_name')  # Pass insurer name for network mapping
            )
        )
    
    # Execute all plan recommendation calls in parallel
    results = await asyncio.gather(*tasks, return_exceptions=True)
    
    # Map results back to request keys
    result_map = {}
    for key, result in zip(request_keys, results):
        if isinstance(result, Exception):
            print(f"Warning: Plan recommendation failed for {key}: {str(result)}")
            result_map[key] = None
        else:
            result_map[key] = result
    
    return result_map


@router.post("/analyze-tob", response_model=MultipleTOBAnalysisWrapperResponse)
async def analyze_tob(
    request: Request,
    file: Optional[UploadFile] = File(None, description="TOB PDF file - for multipart/form-data requests"),
    total_members: Optional[int] = Query(None, description="Total number of members. If total_members is 1 or 2 (Individual), product is set to 'Maxwell' and claim handler is taken from TOB (defaults to MEDNET if not found)"),
    manual: Optional[bool] = Query(None, description="Manual mode: true to use defaults (maxmed, MEDNET) without TOB, false to upload TOB and process normally"),
    category: Optional[str] = Form(None, description="Category (A, B, C, etc.) - for multipart/form-data requests"),
    location: Optional[str] = Form(None, description="Location (e.g., Dubai, Abu Dhabi) - for multipart/form-data requests"),
    db: Session = Depends(get_db),
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Single API endpoint to analyze TOB and return product, claim handler, and local network
    
    **Supports both JSON and multipart/form-data requests**
    
    **For JSON requests:**
    - Send JSON body with structure: {"tobFiles": [{"path": "file.pdf", "preview": "data:application/pdf;base64,..." or "http://...", "category": "A"}], "total_members": 5, "manual": true}
    - Always processes the FIRST file (index 0) from the tobFiles array
    - The 'preview' field should be a data URL (data:application/pdf;base64,...), HTTP/HTTPS URL, or use 'base64_data' field
    - Blob URLs are not supported - convert to base64 data URL first
    
    **For multipart/form-data requests:**
    - Send file as multipart/form-data with 'file' field
    
    **Manual Parameter:**
    - manual=true: Use default values without TOB processing:
      - Product: "maxmed"
      - Claim handler: "MEDNET"
      - Local network: "Gold"
      - Policy holder type: Determined from number of members
      - Requires 'total_members' parameter
      - TOB files are ignored if provided
    - manual=false (default): Upload TOB and process normally - detects product, claim handler, and local network from TOB
    
    **Process (when manual=false or not specified):**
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
    - product: Product name detected from TOB (Maxflex, Maxmed, Maxglobal, Maxwell) or "maxmed" if manual=true
    - claim_handler: Claim handler name found/selected (NAS, NEURON, MEDNET, MAXNET) or "MEDNET" if manual=true
    - local_network: Local network tier detected from PDF (e.g., Gold, Silver, Platinum, CN, GN, RN, N1, N2, etc.) or "Gold" if manual=true
    - source: "pdf" if found in PDF, "default" if defaulted or manual=true
    - allowed_networks: List of allowed networks for this product
    - reason: Explanation for the detection
    - company_name: Detected company name from logo (if found)
    - detected_type: Type detected (company/individual/unknown)
    - detected_from: "logo" if detected from logo, null if no logo detected
    - policy_holder_type: Policy holder type determined from number of members (when manual=true or when TOB is processed)
    - tpa: TPA (Third Party Administrator) name if available in PDF (e.g., "DubaiCare", "Aafiya TPA", etc.) or null if not found
    """
    # **OPTIMIZATION: Load insurers cache once per request (Phase 2)**
    insurers_cache = _load_insurers_cache(sql_server_db)
    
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
        
        # Get manual parameter from query or body
        manual_value = manual  # From query parameter (FastAPI converts string "true"/"false" to boolean)
        if isinstance(body, dict) and "manual" in body:
            manual_value = body.get("manual")  # Override with body value if present
        
        # Convert string values to boolean for backward compatibility
        if isinstance(manual_value, str):
            manual_value = manual_value.lower().strip() in ("true", "yes", "1")
        elif manual_value is None:
            manual_value = False  # Default to False if not provided
        
        # Individual (1-2 members): override product to Maxwell (claim handler from TOB in normal flow)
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
        
        # If manual=true, ignore TOB files and use defaults, but extract categories from payload
        if manual_value is True:
            if total_members_value is None:
                raise HTTPException(
                    status_code=400,
                    detail="When manual=true, 'total_members' is required."
                )
            
            # Determine product based on total_members
            if _is_individual_member_count(total_members_value):
                # Individual (1-2 members): Maxwell product and MEDNET claim handler (manual, no TOB)
                product_name = "maxwell"
                claim_handler_name = "MEDNET"
            else:
                # 3+ members: Maxmed product and MEDNET claim handler
                product_name = "maxmed"
                claim_handler_name = "MEDNET"
            
            default_local_network = "Gold"  # Default local network when manual=true
            
            # Get product ID
            from app.services.product_service import ProductService
            # Map product name to folder name
            product_folder_name = "MAXWELL" if product_name == "maxwell" else "MAXMED"
            product_obj = ProductService.get_product_by_folder_name(sql_server_db, product_folder_name)
            product_id = product_obj.ID if product_obj else None
            
            # Get claim handler ID
            claim_handler_id = ProductService.get_network_id_by_name(sql_server_db, claim_handler_name)
            
            # Get default insurer
            default_insurer_cache = None
            try:
                from sqlalchemy import text as sql_text
                query_not_available = sql_text("""
                    SELECT ID, InsurerName
                    FROM dbo.Insurers
                    WHERE ID = 5 AND IsArchived = 0
                """)
                result_not_available = sql_server_db.execute(query_not_available)
                not_available_insurer = result_not_available.fetchone()
                if not_available_insurer:
                    default_insurer_cache = {
                        'insurer': not_available_insurer[1],
                        'insurer_id': not_available_insurer[0]
                    }
            except Exception as e:
                print(f"Warning: Could not fetch default insurer: {e}")
            
            final_insurer = default_insurer_cache.get('insurer') if default_insurer_cache else "OTHER / NOT AVAILABLE"
            final_insurer_id = default_insurer_cache.get('insurer_id') if default_insurer_cache else 5
            
            # Determine policy holder type based on number of members
            policy_holder_suggestion = PolicyHolderTypeService.suggest_policy_holder_type(
                num_members=total_members_value,
                product=product_name,
                detected_type=None,
                tob_text=None,
                company_name=None
            )
            
            # Extract categories from tobFiles payload (ignore filename and path)
            categories = []
            try:
                if isinstance(body, dict) and "tobFiles" in body and body.get("tobFiles"):
                    for file_data in body["tobFiles"]:
                        if isinstance(file_data, dict):
                            category = file_data.get("category")
                            if category and category not in categories:
                                categories.append(category)
            except (TypeError, AttributeError):
                pass
            
            # If no categories found, default to "A"
            if not categories:
                categories = ["A"]
            
            # Create responses for each category
            responses = []
            for category in categories:
                # Get plan recommendation for this category
                plan_recommendation = None
                if product_id and claim_handler_id and policy_holder_suggestion.get("target_group_category") is not None:
                    target_group_category_id = policy_holder_suggestion.get("target_group_category")
                    target_group_category_label = PolicyHolderTypeService.CATEGORY_LABELS.get(target_group_category_id)
                    if target_group_category_label:
                        # Get location from file data if available
                        location = None
                        try:
                            if isinstance(body, dict) and "tobFiles" in body:
                                for file_data in body["tobFiles"]:
                                    if isinstance(file_data, dict) and file_data.get("category") == category:
                                        location = file_data.get("location")
                                        break
                        except (TypeError, AttributeError):
                            pass
                        
                        plan_recommendation = await _get_plan_recommendation_for_category(
                            category=category,
                            claim_handler_id=claim_handler_id,
                            product_id=product_id,
                            target_group_category=target_group_category_label,
                            local_network=default_local_network,  # Use Gold as default
                            location=location,
                            product_name=product_name,
                            sql_server_db=sql_server_db
                        )
                
                # Create response for this category
                category_response = CombinedTOBAnalysisWithCategoryResponse(
                    product=product_name,
                    product_id=product_id,
                    claim_handler=claim_handler_name,
                    claim_handler_id=claim_handler_id,
                    local_network=default_local_network,  # Set to Gold
                    source="default",
                    allowed_networks=["MEDNET"],
                    reason=f"Manual mode (manual=true): Using default product 'Maxmed', claim handler 'MEDNET', and local network 'Gold'. Policy holder type determined from {total_members_value} member(s).",
                    company_name=None,
                    detected_type="unknown",
                    detected_from=None,
                    insurer=final_insurer,
                    insurer_id=final_insurer_id,
                    policy_holder_type=policy_holder_suggestion.get("policy_holder_type"),
                    target_group_category=policy_holder_suggestion.get("target_group_category"),
                    policy_holder_type_id=policy_holder_suggestion.get("policy_holder_type_id"),
                    policy_holder_type_confidence=policy_holder_suggestion.get("confidence"),
                    policy_holder_type_reason=policy_holder_suggestion.get("reason"),
                    category=category,
                    filename="no_tob.pdf",  # Ignore filename in manual mode
                    plan_recommendation=plan_recommendation,
                    tpa=None
                )
                responses.append(category_response)
            
            return MultipleTOBAnalysisWrapperResponse(
                results=MultipleTOBAnalysisResponse(
                    data=responses,
                )
            )
        
        # Continue with normal flow if manual=false or not specified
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
        
        # Validate that tobFiles array is not empty (unless manual=true, which is handled above)
        if not json_request.tobFiles:
            raise HTTPException(
                status_code=400,
                detail="'tobFiles' array cannot be empty. At least one file is required (unless manual=true)."
            )
        
        # Step 1: Load and cache all file contents in parallel
        async def _load_file_bytes(file_data: TOBFileData) -> tuple[TOBFileData, bytes]:
            """Load file bytes and return (file_data, file_bytes) tuple"""
            filename = file_data.path
            
            # Validate PDF extension
            if not filename.lower().endswith('.pdf'):
                raise HTTPException(
                    status_code=400,
                    detail=f"Only PDF files are accepted. File '{filename}' is not a PDF."
                )
            
            # Get file data from base64_data, preview (data URL), or preview (HTTP URL)
            upload_file = None
            if file_data.base64_data:
                upload_file = _create_upload_file_from_base64(file_data.base64_data, filename)
            elif file_data.preview:
                if file_data.preview.startswith('data:'):
                    upload_file = _create_upload_file_from_base64(file_data.preview, filename)
                elif file_data.preview.startswith('http://') or file_data.preview.startswith('https://'):
                    upload_file = await _fetch_file_from_url(file_data.preview, filename)
                elif file_data.preview.startswith('blob:'):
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
            
            # Read file content once and cache it
            file_bytes = await upload_file.read()
            return (file_data, file_bytes)
        
        # Load all files in parallel
        file_loading_tasks = [_load_file_bytes(file_data) for file_data in json_request.tobFiles]
        file_data_with_bytes = await asyncio.gather(*file_loading_tasks, return_exceptions=True)
        
        # Handle any errors during file loading
        validated_files = []
        for i, result in enumerate(file_data_with_bytes):
            if isinstance(result, Exception):
                if isinstance(result, HTTPException):
                    raise result
                raise HTTPException(
                    status_code=500,
                    detail=f"Error loading file '{json_request.tobFiles[i].path}': {str(result)}"
                )
            validated_files.append(result)
        
        # Pre-fetch and cache common data for all files
        default_insurer_cache = None
        try:
            from sqlalchemy import text as sql_text
            query_not_available = sql_text("""
                SELECT ID, InsurerName
                FROM dbo.Insurers
                WHERE ID = 5 AND IsArchived = 0
            """)
            result_not_available = sql_server_db.execute(query_not_available)
            not_available_insurer = result_not_available.fetchone()
            if not_available_insurer:
                default_insurer_cache = {
                    'insurer': not_available_insurer[1],
                    'insurer_id': not_available_insurer[0]
                }
        except Exception as e:
            print(f"Warning: Could not pre-fetch default insurer: {e}")
        
        # Pre-fetch and cache local networks list (used by network detection)
        try:
            from app.services.product_service import ProductService
            _process_file_for_network_detection._cached_local_networks = ProductService.get_all_local_networks(sql_server_db, include_archived=False)
        except Exception as e:
            print(f"Warning: Could not pre-fetch local networks: {e}")
            _process_file_for_network_detection._cached_local_networks = []
        
        # Step 2: Process files with bounded concurrency.
        # Each category of the same TOB redoes logo Textract; unbounded gather OOMs / times out workers.
        # IMPORTANT: give each concurrent task its own SQL Server session — sharing one Session
        # across asyncio tasks causes "Can't reconnect until invalid transaction is rolled back".
        from app.database import SQLServerSessionLocal

        _process_semaphore = asyncio.Semaphore(2)

        async def _process_with_limit(file_data, file_bytes):
            async with _process_semaphore:
                task_sql_db = SQLServerSessionLocal()
                try:
                    return await _process_single_file(
                        file_data, file_bytes, total_members_value, db, task_sql_db,
                        default_insurer_cache, insurers_cache,
                    )
                except Exception:
                    _safe_sql_server_rollback(task_sql_db)
                    raise
                finally:
                    task_sql_db.close()

        processing_tasks = [
            _process_with_limit(file_data, file_bytes)
            for file_data, file_bytes in validated_files
        ]
        results = await asyncio.gather(*processing_tasks, return_exceptions=True)
        
        # Handle any errors during processing
        processed_results = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                if isinstance(result, HTTPException):
                    raise result
                print(f"Warning: Error processing file '{validated_files[i][0].path}': {str(result)}")
                # Create error response
                file_data = validated_files[i][0]
                processed_results.append(CombinedTOBAnalysisWithCategoryResponse(
                    product="unknown",
                    product_id=None,
                    claim_handler="MEDNET",
                    claim_handler_id=1,
                    local_network=None,
                    source="error",
                    allowed_networks=["MEDNET"],
                    reason=f"Error processing file: {str(result)}",
                    company_name=None,
                    detected_type="unknown",
                    detected_from=None,
                    insurer=None,
                    insurer_id=None,
                    policy_holder_type=None,
                    target_group_category=None,
                    policy_holder_type_id=None,
                    policy_holder_type_confidence=None,
                    policy_holder_type_reason=None,
                    category=file_data.category,
                    filename=file_data.path,
                    plan_recommendation=None,
                    tpa=None
                ))
            else:
                processed_results.append(result)
        
        # Resolve anchor: Category A defines product and claim handler for entire response
        anchor = next((r for r in processed_results if r.category and r.category.upper() == "A"), None)
        if not anchor and processed_results:
            anchor = processed_results[0]
        
        # Step 3: Collect plan recommendation requests (use anchor product/claim_handler; map local_network for non-anchor via network_engine)
        # Local network can vary by category even in a single TOB (Cat A vs Cat B may have different networks in same document).
        plan_recommendation_requests = []
        if anchor and anchor.product_id and anchor.claim_handler_id:
            from app.services.network_engine_service import NetworkEngineService
            network_engine_service = NetworkEngineService()
            for result in processed_results:
                if result.target_group_category is not None:
                    target_group_category_label = PolicyHolderTypeService.CATEGORY_LABELS.get(result.target_group_category)
                    if target_group_category_label:
                        file_data = next((fd for fd, _ in validated_files if fd.category == result.category), None)
                        # Always use anchor product/claim handler for plan requests so response is consistent (anchor tags).
                        # When another file has e.g. Cigna Open 1, we map to CN and request anchor product + CN; if 0 plans (e.g. maxflex naming), we fall back to default CN-style plan below.
                        req_claim_handler_id = anchor.claim_handler_id
                        req_product_id = anchor.product_id
                        req_product_name = anchor.product
                        # Local network: use each category's own (from TOB); for non-anchor with different TOB data, map via network_engine
                        req_local_network = result.local_network
                        if result.category != anchor.category and result.local_network and result.claim_handler:
                            effective_tpa = result.tpa or _map_insurer_to_tpa(result.insurer, result.local_network)
                            if not effective_tpa and result.claim_handler:
                                ch_upper = (result.claim_handler or "").upper()
                                if ch_upper == "NAS":
                                    effective_tpa = "NAS  (Other)"
                                elif ch_upper == "MEDNET":
                                    effective_tpa = "Mednet (Other)"
                                elif ch_upper == "NEURON":
                                    effective_tpa = "Neuron  (Other)"
                            effective_local_network = result.local_network
                            if effective_tpa and effective_local_network:
                                # Strip claim handler prefix from local_network if present (e.g. "MedNet EMERALD" -> "Emerald")
                                ln_upper = (result.local_network or "").upper().strip()
                                ch_stripped = (result.claim_handler or "").upper().strip()
                                if ch_stripped and ln_upper.startswith(ch_stripped):
                                    effective_local_network = ln_upper.replace(ch_stripped, "", 1).strip() or result.local_network
                                mapped_tier = network_engine_service.get_mapped_tier(effective_tpa, effective_local_network, anchor.claim_handler)
                                if mapped_tier:
                                    # Pass short tier code (RN, GN, CN, etc.) so _get_plan_recommendation_for_category doesn't re-map to wrong tier
                                    if "(" in mapped_tier and ")" in mapped_tier:
                                        paren = re.search(r"\(([A-Z0-9+]+)\)", mapped_tier.upper())
                                        if paren:
                                            mapped_tier = paren.group(1).strip()
                                    req_local_network = mapped_tier
                        plan_recommendation_requests.append({
                            'category': result.category,
                            'claim_handler_id': req_claim_handler_id,
                            'product_id': req_product_id,
                            'target_group_category': target_group_category_label,
                            'local_network': req_local_network,
                            'location': file_data.location if file_data else None,
                            'product_name': req_product_name,
                            'tpa': result.tpa,
                            'insurer_name': result.insurer
                        })
        
        # Overwrite all results with anchor product and claim handler (anchor tags) for consistent display.
        if anchor and anchor.product_id and anchor.claim_handler_id:
            for result in processed_results:
                result.product = anchor.product
                result.product_id = anchor.product_id
                result.claim_handler = anchor.claim_handler
                result.claim_handler_id = anchor.claim_handler_id
                result.allowed_networks = anchor.allowed_networks
                if result.reason and "aligned to Category A" not in (result.reason or ""):
                    result.reason = (result.reason or "") + " Product and claim handler aligned to Category A."
        
        # Step 4: Batch fetch plan recommendations in parallel
        plan_recommendations_map = await _batch_get_plan_recommendations(
            plan_recommendation_requests,
            sql_server_db
        )
        
        # Step 5: Fill in plan recommendations
        for result in processed_results:
            if result.product_id and result.claim_handler_id:
                key = (result.category, result.claim_handler_id, result.product_id)
                if key in plan_recommendations_map:
                    result.plan_recommendation = plan_recommendations_map[key]
                    if result.plan_recommendation:
                        result.plan_recommendation["category"] = result.category
        
        return MultipleTOBAnalysisWrapperResponse(
            results=MultipleTOBAnalysisResponse(
                data=processed_results,
            )
        )
    else:
        # Handle multipart/form-data (backward compatibility - single file only)
        # Get manual parameter from query or form
        manual_value = manual  # FastAPI converts string "true"/"false" to boolean
        
        # Convert string values to boolean for backward compatibility
        if isinstance(manual_value, str):
            manual_value = manual_value.lower().strip() in ("true", "yes", "1")
        elif manual_value is None:
            manual_value = False  # Default to False if not provided
        
        # Handle manual=true case for multipart/form-data
        if manual_value is True:
            if total_members is None:
                raise HTTPException(
                    status_code=400,
                    detail="When manual=true, 'total_members' is required."
                )
            
            # Convert to int
            try:
                total_members_value = int(total_members)
            except (ValueError, TypeError):
                raise HTTPException(
                    status_code=400,
                    detail="'total_members' must be a valid integer."
                )
            
            # Determine product based on total_members
            if _is_individual_member_count(total_members_value):
                # Individual (1-2 members): Maxwell product and MEDNET claim handler (manual, no TOB)
                product_name = "maxwell"
                claim_handler_name = "MEDNET"
            else:
                # 3+ members: Maxmed product and MEDNET claim handler
                product_name = "maxmed"
                claim_handler_name = "MEDNET"
            
            default_local_network = "Gold"  # Default local network when manual=yes
            
            # Get product ID
            from app.services.product_service import ProductService
            # Map product name to folder name
            product_folder_name = "MAXWELL" if product_name == "maxwell" else "MAXMED"
            product_obj = ProductService.get_product_by_folder_name(sql_server_db, product_folder_name)
            product_id = product_obj.ID if product_obj else None
            
            # Get claim handler ID
            claim_handler_id = ProductService.get_network_id_by_name(sql_server_db, claim_handler_name)
            
            # Get default insurer
            from sqlalchemy import text as sql_text
            query_not_available = sql_text("""
                SELECT ID, InsurerName
                FROM dbo.Insurers
                WHERE ID = 5 AND IsArchived = 0
            """)
            result_not_available = sql_server_db.execute(query_not_available)
            not_available_insurer = result_not_available.fetchone()
            final_insurer = not_available_insurer[1] if not_available_insurer else "OTHER / NOT AVAILABLE"
            final_insurer_id = not_available_insurer[0] if not_available_insurer else 5
            
            # Determine policy holder type based on number of members
            policy_holder_suggestion = PolicyHolderTypeService.suggest_policy_holder_type(
                num_members=total_members_value,
                product=product_name,
                detected_type=None,
                tob_text=None,
                company_name=None
            )
            
            # Get plan recommendation
            plan_recommendation = None
            if product_id and claim_handler_id and policy_holder_suggestion.get("target_group_category") is not None:
                target_group_category_id = policy_holder_suggestion.get("target_group_category")
                target_group_category_label = PolicyHolderTypeService.CATEGORY_LABELS.get(target_group_category_id)
                if target_group_category_label:
                    plan_recommendation = await _get_plan_recommendation_for_category(
                        category=category or "",
                        claim_handler_id=claim_handler_id,
                        product_id=product_id,
                        target_group_category=target_group_category_label,
                        local_network=default_local_network,  # Use Gold as default
                        location=location,
                        product_name=product_name,
                        sql_server_db=sql_server_db
                    )
            
            # Create response with defaults
            combined_response = CombinedTOBAnalysisWithCategoryResponse(
                product=product_name,
                product_id=product_id,
                claim_handler=claim_handler_name,
                claim_handler_id=claim_handler_id,
                local_network=default_local_network,  # Set to Gold
                source="default",
                allowed_networks=["MEDNET"],
                reason=f"Manual mode (manual=true): Using default product 'Maxmed', claim handler 'MEDNET', and local network 'Gold'. Policy holder type determined from {total_members_value} member(s).",
                company_name=None,
                detected_type="unknown",
                detected_from=None,
                insurer=final_insurer,
                insurer_id=final_insurer_id,
                policy_holder_type=policy_holder_suggestion.get("policy_holder_type"),
                target_group_category=policy_holder_suggestion.get("target_group_category"),
                policy_holder_type_id=policy_holder_suggestion.get("policy_holder_type_id"),
                policy_holder_type_confidence=policy_holder_suggestion.get("confidence"),
                policy_holder_type_reason=policy_holder_suggestion.get("reason"),
                category=category or "",  # Use form parameter if provided
                filename=file.filename if file else "no_tob.pdf",
                plan_recommendation=plan_recommendation,
                tpa=None
            )
            
            return MultipleTOBAnalysisWrapperResponse(
                results=MultipleTOBAnalysisResponse(
                    data=[combined_response],
                )
            )
        
        # Continue with normal flow for multipart/form-data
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
        
        if _is_individual_member_count(total_members_value):
            # Individual (1-2 members): Maxwell product; claim handler from TOB, default MEDNET
            product_name = "maxwell"
            
            # Extract text once and reuse it for both network detection and policy holder type detection
            await upload_file.seek(0)
            extracted_text_for_reuse = None
            try:
                # Read file content to extract text once
                content = await upload_file.read()
                with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf', mode='w+b') as temp_file:
                    temp_file.write(content)
                    temp_file.flush()
                    temp_file_path = temp_file.name
                
                extracted_text_for_reuse = _extract_text_from_first_two_pages(temp_file_path, max_pages_for_image_pdf=3)
                print(f"DEBUG: Extracted text once for reuse ({len(extracted_text_for_reuse)} chars) - will pass to network detection and policy holder type")
                os.unlink(temp_file_path)
            except Exception as e:
                print(f"DEBUG: Could not pre-extract text for reuse: {e}. Functions will extract independently.")
            # Keep payload category for response; resolve for internal processing (form-data single-member path)
            payload_category = (str(category).strip() if category is not None and str(category).strip() else "") or ""
            available_categories = _get_available_categories_from_tob_text(extracted_text_for_reuse or "")
            resolved_category = _resolve_payload_category_to_tob_category(category, available_categories)
            category = (resolved_category if resolved_category is not None else (category or "")).strip() or (category or "")

            # Still detect local network from TOB (use category so we get network from Cat B page, e.g. NAS SRN)
            allowed_networks = _get_allowed_networks_for_product(product_name)
            await upload_file.seek(0)
            network_result = await _process_file_for_network_detection(upload_file, product_name, allowed_networks, sql_server_db, extracted_text=extracted_text_for_reuse, category=category, insurers_cache=insurers_cache)
            
            claim_handler_name, claim_handler_id, claim_handler_source = _resolve_maxwell_claim_handler_from_tob(
                network_result, sql_server_db
            )
            network_result.source = claim_handler_source
            
            product_id = _lookup_maxwell_product_id(sql_server_db, claim_handler_id, claim_handler_name)
            if product_id:
                print(f"DEBUG: Found product ID {product_id} for product 'maxwell' (claim handler: {claim_handler_name})")
            else:
                print(f"DEBUG: Product 'maxwell' not found in database for claim handler '{claim_handler_name}'")
            
            if claim_handler_id:
                print(f"DEBUG: Found claim handler ID {claim_handler_id} for network '{claim_handler_name}'")
            else:
                print(f"DEBUG: Claim handler '{claim_handler_name}' not found in database")
            
            # Get product result for company_name and other fields (still detect from TOB for reference)
            await upload_file.seek(0)
            product_result = await _process_file_for_network_recommendation(upload_file, db, extracted_text=extracted_text_for_reuse)
            
            # Use company_name as fallback for insurer matching if insurer not found
            # Skip if company_name is "Individual" (this is a policy type, not an insurer name)
            final_insurer = network_result.insurer
            final_insurer_id = network_result.insurer_id

            # Prefer an explicit insurer identified by the product analysis
            # when it matches the insurer master data.  Network-text OCR can
            # otherwise promote a footer/reference insurer to the final value.
            if product_result.company_name and product_result.detected_type == "company":
                explicit_company_match = _match_insurer_name(
                    sql_server_db, product_result.company_name, insurers_cache
                )
                if (
                    explicit_company_match.get("insurer")
                    and explicit_company_match.get("insurer") != "OTHER / NOT AVAILABLE"
                ):
                    final_insurer = explicit_company_match.get("insurer")
                    final_insurer_id = explicit_company_match.get("insurer_id")
                    print(
                        f"DEBUG: Using explicit product company as insurer: "
                        f"'{final_insurer}' (ID: {final_insurer_id})"
                    )
                elif product_result.company_name.strip():
                    # Keep the explicit document name instead of returning a
                    # false positive such as NOW HEALTH or AMAN.  ID 5 marks
                    # that the name is not present in the insurer master.
                    final_insurer = product_result.company_name.strip()
                    final_insurer_id = 5
                    print(
                        f"DEBUG: Keeping explicit unmatched insurer name: "
                        f"'{final_insurer}'"
                    )

            # Header rule: if MaxHealth+Max* was detected from header_text, force insurer to MaxHealth
            if (
                product_result.detected_from == "header_text"
                and product_name.lower() in ("maxmed", "maxglobal", "maxflex", "maxwell")
            ):
                final_insurer = "MaxHealth"
                final_insurer_id = 47
            
            # CRITICAL FIX: If product is maxglobal (Cigna SmartCare), default to CIGNA insurer
            if (not final_insurer or final_insurer == "OTHER / NOT AVAILABLE" or final_insurer_id == 5) and product_name.lower() == "maxglobal" and not (network_result.insurer == "MaxHealth" or network_result.insurer_id == 47):
                print(f"DEBUG: Product is maxglobal (Cigna SmartCare) but insurer not found. Defaulting to CIGNA.")
                from sqlalchemy import text as sql_text
                query_cigna_fallback = sql_text("""
                    SELECT ID, InsurerName
                    FROM dbo.Insurers
                    WHERE IsArchived = 0
                      AND UPPER(InsurerName) LIKE '%CIGNA%'
                """)
                result_cigna_fallback = sql_server_db.execute(query_cigna_fallback)
                match_cigna_fallback = result_cigna_fallback.fetchone()
                if match_cigna_fallback:
                    final_insurer = match_cigna_fallback[1]
                    final_insurer_id = match_cigna_fallback[0]
                    print(f"DEBUG: [FALLBACK] Set insurer to CIGNA for maxglobal product: '{final_insurer}', ID: {final_insurer_id}")
            
            if (not final_insurer or final_insurer == "OTHER / NOT AVAILABLE" or final_insurer_id == 5) and product_result.company_name:
                company_name_lower = (product_result.company_name or "").lower().strip()
                # Skip common non-insurer terms that might be detected as company names
                skip_terms = ["individual", "personal", "family", "group", "company", "corporate"]
                if company_name_lower not in skip_terms:
                    print(f"DEBUG: Insurer not found from logo/text, trying company_name '{product_result.company_name}' as fallback")
                    company_insurer_match = _match_insurer_name(sql_server_db, product_result.company_name, insurers_cache)
                    if company_insurer_match.get('insurer') and company_insurer_match.get('insurer') != "OTHER / NOT AVAILABLE":
                        final_insurer = company_insurer_match.get('insurer')
                        final_insurer_id = company_insurer_match.get('insurer_id')
                        print(f"DEBUG: [FALLBACK] Matched insurer from company_name: '{final_insurer}', ID: {final_insurer_id}")
                else:
                    print(f"DEBUG: Skipping company_name '{product_result.company_name}' for insurer matching (not an insurer name)")
            
            # Ensure we never return null - default to "OTHER / NOT AVAILABLE" if still null
            if not final_insurer or final_insurer_id is None:
                from sqlalchemy import text as sql_text
                query_not_available = sql_text("""
                    SELECT ID, InsurerName
                    FROM dbo.Insurers
                    WHERE ID = 5 AND IsArchived = 0
                """)
                result_not_available = sql_server_db.execute(query_not_available)
                not_available_insurer = result_not_available.fetchone()
                if not_available_insurer:
                    final_insurer = not_available_insurer[1]
                    final_insurer_id = not_available_insurer[0]
                    print(f"DEBUG: [DEFAULT] Setting insurer to '{final_insurer}' (ID: {final_insurer_id}) as no match found")
            
            # Reset file pointer for policy holder type detection
            await upload_file.seek(0)
            
            # Suggest policy holder type - pass extracted text to avoid re-extraction
            policy_holder_suggestion = await _suggest_policy_holder_type_from_tob(
                upload_file=upload_file,
                num_members=total_members_value,
                product=product_name,  # Pass product name
                detected_type=product_result.detected_type,
                company_name=product_result.company_name,
                extracted_text=extracted_text_for_reuse  # Pass pre-extracted text
            )
            
            # Get plan recommendation
            plan_recommendation = None
            if product_id and claim_handler_id and policy_holder_suggestion.get("target_group_category") is not None:
                target_group_category_id = policy_holder_suggestion.get("target_group_category")
                target_group_category_label = PolicyHolderTypeService.CATEGORY_LABELS.get(target_group_category_id)
                if target_group_category_label:
                    # If TPA is null but insurer is available, try to map insurer to TPA
                    effective_tpa = network_result.tpa
                    if not effective_tpa and final_insurer:
                        mapped_tpa = _map_insurer_to_tpa(final_insurer, network_result.local_network)
                        if mapped_tpa:
                            effective_tpa = mapped_tpa
                            print(f"DEBUG: Using insurer '{final_insurer}' as TPA fallback: '{effective_tpa}'")
                            # Update network_result.tpa for response
                            network_result.tpa = effective_tpa
                    
                    plan_recommendation = await _get_plan_recommendation_for_category(
                        category=category or "",
                        claim_handler_id=claim_handler_id,
                        product_id=product_id,
                        target_group_category=target_group_category_label,
                        local_network=network_result.local_network,
                        location=location,  # Use form parameter if provided
                        product_name=product_name,
                        sql_server_db=sql_server_db,
                        tpa=effective_tpa  # Use effective TPA (from network_result or mapped from insurer)
                    )
                    # Keep same category as response (payload) in plan_recommendation
                    if plan_recommendation:
                        plan_recommendation["category"] = payload_category or ""
            
            # Combine results
            combined_response = CombinedTOBAnalysisWithCategoryResponse(
                product=product_name,
                product_id=product_id,
                claim_handler=claim_handler_name,
                claim_handler_id=claim_handler_id,
                local_network=network_result.local_network,  # Keep detected local network from TOB
                source=network_result.source,
                allowed_networks=network_result.allowed_networks,
                reason=(
                    f"Individual policy detected (total_members={total_members_value}). "
                    f"Product set to 'Maxwell'. Claim handler '{claim_handler_name}' "
                    f"{_maxwell_claim_handler_reason_note(claim_handler_name, claim_handler_source)}. "
                    f"{network_result.reason}"
                ),
                company_name=product_result.company_name,
                detected_type=product_result.detected_type,
                detected_from=product_result.detected_from,
                insurer=final_insurer,
                insurer_id=final_insurer_id,
                policy_holder_type=policy_holder_suggestion.get("policy_holder_type"),
                target_group_category=policy_holder_suggestion.get("target_group_category"),
                policy_holder_type_id=policy_holder_suggestion.get("policy_holder_type_id"),
                policy_holder_type_confidence=policy_holder_suggestion.get("confidence"),
                policy_holder_type_reason=policy_holder_suggestion.get("reason"),
                category=payload_category or "",  # Response: category sent by frontend per TOB
                filename=file.filename if file else "unknown.pdf",
                plan_recommendation=plan_recommendation,
                tpa=network_result.tpa  # TPA already updated above if insurer mapping was used
            )
        else:
            # Existing flow for total_members > 1 or not provided
            # Extract text once and reuse it for both product detection, network detection
            # and policy holder type detection (important for image-based PDFs)
            await upload_file.seek(0)
            extracted_text_for_reuse = None
            try:
                # Read file content to extract text once
                content = await upload_file.read()
                with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf', mode='w+b') as temp_file:
                    temp_file.write(content)
                    temp_file.flush()
                    temp_file_path = temp_file.name

                extracted_text_for_reuse = _extract_text_from_first_two_pages(temp_file_path, max_pages_for_image_pdf=3)
                print(f"DEBUG: Extracted text once for reuse ({len(extracted_text_for_reuse)} chars) - will pass to network detection and policy holder type")
                os.unlink(temp_file_path)
            except Exception as e:
                print(f"DEBUG: Could not pre-extract text for reuse: {e}. Functions will extract independently.")

            # Step 1: Detect product from TOB (using logo/company detection)
            product_result = await _process_file_for_network_recommendation(upload_file, db, extracted_text=extracted_text_for_reuse)
            product_name = product_result.recommended_network.lower()  # This is actually the product name

            # Step 2: Based on detected product, detect claim handler and local network
            # Get allowed networks for this product
            allowed_networks = _get_allowed_networks_for_product(product_name)

            # Keep payload category for response; resolve for internal processing (form-data multi-member path)
            payload_category = (str(category).strip() if category is not None and str(category).strip() else "") or ""
            available_categories = _get_available_categories_from_tob_text(extracted_text_for_reuse or "")
            resolved_category = _resolve_payload_category_to_tob_category(category, available_categories)
            category = (resolved_category if resolved_category is not None else (category or "")).strip() or (category or "")

            # Reset file pointer for network detection
            await upload_file.seek(0)
            
            # Process file for network detection (claim handler + local network) - use category section so we get network from requested category page
            network_result = await _process_file_for_network_detection(upload_file, product_name, allowed_networks, sql_server_db, extracted_text=extracted_text_for_reuse, category=category, insurers_cache=insurers_cache)
            
            # CRITICAL: If product is MAXGLOBAL, force claim handler to NEURON
            # because only maxglobal_neuron plans are available in the database
            if product_name.lower() == "maxglobal":
                network_result.detected_network = "NEURON"
                network_result.source = "default"
                network_result.reason = f"Product is MAXGLOBAL. Claim handler forced to NEURON (only maxglobal_neuron plans available in database). {network_result.reason}"
                print(f"DEBUG: Product is MAXGLOBAL. Forcing claim handler to NEURON.")
            
            # SUKOON: Default claim handler to NEURON (always)
            insurer_upper = (network_result.insurer or "").upper()
            if "SUKOON" in insurer_upper and "NEURON" in allowed_networks:
                network_result.detected_network = "NEURON"
                network_result.source = "default"
                network_result.reason = f"Claim handler for Sukoon defaulted to NEURON. {network_result.reason}"
                print(f"DEBUG: Sukoon insurer detected. Defaulting claim handler to NEURON.")
            
            # SPECIAL RULE: For specific insurers, if claim handler is not detected, default to NEURON
            # Applies when insurer is one of: Oman Insurance, AXA Insurance, GIG Insurance, Daman, SAICO, SUKOON, Liva
            if not network_result.detected_network or network_result.detected_network.upper() not in ["NAS", "NEURON", "MEDNET", "MAXNET"]:
                special_insurers_for_neuron_default = ["OMAN", "AXA", "GIG", "DAMAN", "SAICO", "SUKOON", "LIVA"]
                insurer_upper = (network_result.insurer or "").upper()
                is_special_insurer = any(name in insurer_upper for name in special_insurers_for_neuron_default)
                
                if is_special_insurer:
                    # Check if NEURON is an allowed network for this product
                    if "NEURON" in allowed_networks:
                        network_result.detected_network = "NEURON"
                        network_result.source = "default"
                        network_result.reason = f"Claim handler not detected. Defaulting to NEURON for insurer '{network_result.insurer}'. {network_result.reason}"
                        print(f"DEBUG: Claim handler not detected for insurer '{network_result.insurer}'. Defaulting to NEURON.")
                    else:
                        print(f"DEBUG: Insurer '{network_result.insurer}' requires NEURON default, but NEURON is not in allowed networks {allowed_networks}. Using default network selection.")
            
            # Get claim handler ID
            claim_handler_id = None
            if network_result.detected_network:
                claim_handler_id = ProductService.get_network_id_by_name(sql_server_db, network_result.detected_network)
            
            # CRITICAL: For MAXGLOBAL, ensure claim_handler_id is set to NEURON
            if product_name.lower() == "maxglobal":
                if not claim_handler_id or network_result.detected_network.upper() != "NEURON":
                    # Force NEURON network ID for MAXGLOBAL
                    claim_handler_id = ProductService.get_network_id_by_name(sql_server_db, "NEURON")
                    if not claim_handler_id:
                        print(f"ERROR: Could not find NEURON network ID in database for MAXGLOBAL product.")
                    else:
                        print(f"DEBUG: Set claim_handler_id to {claim_handler_id} (NEURON) for MAXGLOBAL product")
            
            # Look up product ID - for MAXGLOBAL, MAXFLEX, MAXMED, and MAXTAILOR, use network-specific product lookup
            # MAXGLOBAL:
            #   MEDNET (Network ID: 1) → Product ID: 25, FolderName: "MAXGLOBAL"
            #   NEURON (Network ID: 4) → Product ID: 28, FolderName: "MAXGLOBAL - NEURON"
            # MAXFLEX:
            #   NAS (Network ID: 3) → Product ID: 15, FolderName: "MAXFLEX - NAS"
            #   NEURON (Network ID: 4) → Product ID: 17, FolderName: "MAXFLEX - NEURON"
            #   MAXNET (Network ID: 5) → Product ID: 21, FolderName: "MAXFLEX-MAXNET"
            #   MEDNET (Network ID: 1) → Product ID: 9, FolderName: "MAXFLEX"
            # MAXMED:
            #   NAS (Network ID: 3) → Product ID: 14, FolderName: "MAXMED - NAS"
            #   NEURON (Network ID: 4) → Product ID: 16, FolderName: "MAXMED - NEURON"
            #   MAXNET (Network ID: 5) → Product ID: 22, FolderName: "MAXMED-MAXNET"
            #   MEDNET (Network ID: 1) → Product ID: 8, FolderName: "MAXMED"
            # MAXTAILOR:
            #   NAS (Network ID: 3) → Product ID: 29, FolderName: "MaxTailor - NAS"
            #   NEURON (Network ID: 4) → Product ID: 30, FolderName: "MaxTailor - Neuron"
            #   MEDNET (Network ID: 1) → Product ID: 23, FolderName: "MAXTAILOR"
            product_id = None
            if product_name.lower() in ["maxflex", "maxmed", "maxtailor"] and network_result.detected_network:
                # For MAXFLEX, MAXMED, and MAXTAILOR, use network-specific product lookup
                if not claim_handler_id:
                    print(f"ERROR: claim_handler_id is None for {product_name.upper()} product with {network_result.detected_network}. Cannot lookup product.")
                else:
                    network_name_upper = network_result.detected_network.upper()
                    
                    # Try folder name with network suffix first (e.g., "MAXMED - NAS", "MAXFLEX - NEURON")
                    # Handle different folder name formats: " - " separator or "-" separator
                    product_folder_name_with_network = f"{product_name.upper()} - {network_name_upper}"
                    product_folder_name_with_network_alt = f"{product_name.upper()}-{network_name_upper}"
                    
                    print(f"DEBUG: Looking for {product_name.upper()} product with Network ID {claim_handler_id} (Network: {network_name_upper})")
                    
                    # Try with " - " separator first
                    product_obj = ProductService.get_product_by_folder_name_and_network(
                        sql_server_db, 
                        product_folder_name_with_network, 
                        claim_handler_id
                    )
                    
                    # If not found, try with "-" separator (for MAXNET)
                    if not product_obj:
                        product_obj = ProductService.get_product_by_folder_name_and_network(
                            sql_server_db, 
                            product_folder_name_with_network_alt, 
                            claim_handler_id
                        )
                    
                    # If still not found, try alternative folder name format (without network suffix)
                    if not product_obj:
                        product_obj = ProductService.get_product_by_folder_name_and_network(
                            sql_server_db,
                            product_name.upper(),
                            claim_handler_id
                        )
                        if product_obj:
                            print(f"DEBUG: Found {product_name.upper()} product using alternative folder name '{product_name.upper()}'")
                    
                    product_id = product_obj.ID if product_obj else None
                    if product_id:
                        print(f"DEBUG: {product_name.upper()} product ID {product_id} found for {network_name_upper} network (Network ID: {claim_handler_id})")
                    else:
                        print(f"ERROR: Could not find {product_name.upper()} product for {network_name_upper} network (Network ID: {claim_handler_id}). This will cause plan recommendations to fail.")
            elif product_name.lower() == "maxglobal":
                # For MAXGLOBAL, ALWAYS use NEURON network (Network ID: 4)
                # CRITICAL: Must use network-specific lookup to get correct product ID (28, not 25)
                if not claim_handler_id:
                    print(f"ERROR: claim_handler_id is None for MAXGLOBAL product. Cannot lookup product.")
                else:
                    # MAXGLOBAL with NEURON uses folder name "MAXGLOBAL - NEURON" (Product ID: 28)
                    product_folder_name_with_network = f"{product_name.upper()} - NEURON"
                    print(f"DEBUG: Looking for MAXGLOBAL product with FolderName '{product_folder_name_with_network}' and Network ID {claim_handler_id}")
                    product_obj = ProductService.get_product_by_folder_name_and_network(
                        sql_server_db, 
                        product_folder_name_with_network, 
                        claim_handler_id
                    )
                    
                    if not product_obj:
                        print(f"WARNING: Could not find MAXGLOBAL product with FolderName '{product_folder_name_with_network}' and Network ID {claim_handler_id}")
                        # Try alternative folder name format (without network suffix)
                        product_obj = ProductService.get_product_by_folder_name_and_network(
                            sql_server_db,
                            product_name.upper(),
                            claim_handler_id
                        )
                        if product_obj:
                            print(f"DEBUG: Found MAXGLOBAL product using alternative folder name '{product_name.upper()}'")
                    
                    # DO NOT use fallback without network filter - it will return wrong product (MEDNET's ID 25)
                    product_id = product_obj.ID if product_obj else None
                    if product_id:
                        print(f"DEBUG: MAXGLOBAL product ID {product_id} found for NEURON network (Network ID: {claim_handler_id})")
                    else:
                        print(f"ERROR: Could not find MAXGLOBAL product for NEURON network (Network ID: {claim_handler_id}). This will cause plan recommendations to fail.")
            else:
                # For other products, use standard folder name lookup
                product_folder_name = product_name.upper()  # Convert to uppercase (maxmed -> MAXMED)
                product_obj = ProductService.get_product_by_folder_name(sql_server_db, product_folder_name)
                if product_obj:
                    product_id = product_obj.ID
                    print(f"DEBUG: Found product ID {product_id} for product '{product_name}' (FolderName: {product_folder_name})")
                else:
                    print(f"DEBUG: Product '{product_name}' (FolderName: {product_folder_name}) not found in database")
            
            # SPECIAL RULE: For specific insurers, if claim handler is not detected, default to NEURON
            # Applies when insurer is one of: Oman Insurance, AXA Insurance, GIG Insurance, Daman, SAICO, SUKOON, Liva
            # Check again after final_insurer is determined (more accurate than network_result.insurer)
            if not network_result.detected_network or network_result.detected_network.upper() not in ["NAS", "NEURON", "MEDNET", "MAXNET"]:
                special_insurers_for_neuron_default = ["OMAN", "AXA", "GIG", "DAMAN", "SAICO", "SUKOON", "LIVA"]
                # Use final_insurer if available (more accurate), otherwise fall back to network_result.insurer
                insurer_to_check = final_insurer if final_insurer else network_result.insurer
                insurer_upper = (insurer_to_check or "").upper()
                is_special_insurer = any(name in insurer_upper for name in special_insurers_for_neuron_default)
                
                if is_special_insurer:
                    # Check if NEURON is an allowed network for this product
                    if "NEURON" in allowed_networks:
                        network_result.detected_network = "NEURON"
                        network_result.source = "default"
                        network_result.reason = f"Claim handler not detected. Defaulting to NEURON for insurer '{insurer_to_check}'. {network_result.reason}"
                        print(f"DEBUG: Claim handler not detected for insurer '{insurer_to_check}'. Defaulting to NEURON.")
                        # Update claim_handler_id to NEURON
                        neuron_id = ProductService.get_network_id_by_name(sql_server_db, "NEURON")
                        if neuron_id:
                            claim_handler_id = neuron_id
                            print(f"DEBUG: Updated claim_handler_id to {claim_handler_id} (NEURON) for insurer '{insurer_to_check}'")
                    else:
                        print(f"DEBUG: Insurer '{insurer_to_check}' requires NEURON default, but NEURON is not in allowed networks {allowed_networks}. Using default network selection.")
            
            # Look up claim handler (network) ID by name
            claim_handler_id = None
            if network_result.detected_network:
                claim_handler_id = ProductService.get_network_id_by_name(sql_server_db, network_result.detected_network)
                if claim_handler_id:
                    print(f"DEBUG: Found claim handler ID {claim_handler_id} for network '{network_result.detected_network}'")
                else:
                    print(f"DEBUG: Claim handler '{network_result.detected_network}' not found in database")
            
            # Use company_name as fallback for insurer matching if insurer not found
            # Skip if company_name is "Individual" (this is a policy type, not an insurer name)
            final_insurer = network_result.insurer
            final_insurer_id = network_result.insurer_id

            if product_result.company_name and product_result.detected_type == "company":
                explicit_company_match = _match_insurer_name(
                    sql_server_db, product_result.company_name, insurers_cache
                )
                if (
                    explicit_company_match.get("insurer")
                    and explicit_company_match.get("insurer") != "OTHER / NOT AVAILABLE"
                ):
                    final_insurer = explicit_company_match.get("insurer")
                    final_insurer_id = explicit_company_match.get("insurer_id")
                    print(
                        f"DEBUG: Using explicit product company as insurer: "
                        f"'{final_insurer}' (ID: {final_insurer_id})"
                    )

            # Header rule: if MaxHealth+Max* was detected from header_text, force insurer to MaxHealth
            if (
                product_result.detected_from == "header_text"
                and product_name.lower() in ("maxmed", "maxglobal", "maxflex", "maxwell")
            ):
                final_insurer = "MaxHealth"
                final_insurer_id = 47
            
            # CRITICAL FIX: If product is maxglobal (Cigna SmartCare), default to CIGNA insurer
            if (not final_insurer or final_insurer == "OTHER / NOT AVAILABLE" or final_insurer_id == 5) and product_name.lower() == "maxglobal" and not (network_result.insurer == "MaxHealth" or network_result.insurer_id == 47):
                print(f"DEBUG: Product is maxglobal (Cigna SmartCare) but insurer not found. Defaulting to CIGNA.")
                from sqlalchemy import text as sql_text
                query_cigna_fallback = sql_text("""
                    SELECT ID, InsurerName
                    FROM dbo.Insurers
                    WHERE IsArchived = 0
                      AND UPPER(InsurerName) LIKE '%CIGNA%'
                """)
                result_cigna_fallback = sql_server_db.execute(query_cigna_fallback)
                match_cigna_fallback = result_cigna_fallback.fetchone()
                if match_cigna_fallback:
                    final_insurer = match_cigna_fallback[1]
                    final_insurer_id = match_cigna_fallback[0]
                    print(f"DEBUG: [FALLBACK] Set insurer to CIGNA for maxglobal product: '{final_insurer}', ID: {final_insurer_id}")
            
            if (not final_insurer or final_insurer == "OTHER / NOT AVAILABLE" or final_insurer_id == 5) and product_result.company_name:
                company_name_lower = (product_result.company_name or "").lower().strip()
                # Skip common non-insurer terms that might be detected as company names
                skip_terms = ["individual", "personal", "family", "group", "company", "corporate"]
                if company_name_lower not in skip_terms:
                    print(f"DEBUG: Insurer not found from logo/text, trying company_name '{product_result.company_name}' as fallback")
                    company_insurer_match = _match_insurer_name(sql_server_db, product_result.company_name, insurers_cache)
                    if company_insurer_match.get('insurer') and company_insurer_match.get('insurer') != "OTHER / NOT AVAILABLE":
                        final_insurer = company_insurer_match.get('insurer')
                        final_insurer_id = company_insurer_match.get('insurer_id')
                        print(f"DEBUG: [FALLBACK] Matched insurer from company_name: '{final_insurer}', ID: {final_insurer_id}")
                else:
                    print(f"DEBUG: Skipping company_name '{product_result.company_name}' for insurer matching (not an insurer name)")
            
            # Ensure we never return null - default to "OTHER / NOT AVAILABLE" if still null
            if not final_insurer or final_insurer_id is None:
                from sqlalchemy import text as sql_text
                query_not_available = sql_text("""
                    SELECT ID, InsurerName
                    FROM dbo.Insurers
                    WHERE ID = 5 AND IsArchived = 0
                """)
                result_not_available = sql_server_db.execute(query_not_available)
                not_available_insurer = result_not_available.fetchone()
                if not_available_insurer:
                    final_insurer = not_available_insurer[1]
                    final_insurer_id = not_available_insurer[0]
                    print(f"DEBUG: [DEFAULT] Setting insurer to '{final_insurer}' (ID: {final_insurer_id}) as no match found")
            
            # Suggest policy holder type
            num_members = None
            if total_members_value and isinstance(total_members_value, (int, float)):
                num_members = int(total_members_value)
            elif total_members_value and isinstance(total_members_value, str):
                try:
                    num_members = int(total_members_value)
                except ValueError:
                    pass
            
            # Reset file pointer for policy holder type detection
            await upload_file.seek(0)
            
            # Pass extracted text to avoid re-extraction
            policy_holder_suggestion = await _suggest_policy_holder_type_from_tob(
                upload_file=upload_file,
                num_members=num_members,
                product=product_name,  # Pass product name
                detected_type=product_result.detected_type,
                company_name=product_result.company_name,
                extracted_text=extracted_text_for_reuse  # Pass pre-extracted text
            )
            
            # Get plan recommendation (no location for multipart/form-data)
            plan_recommendation = None
            print(f"DEBUG: Checking plan recommendation conditions - product_id: {product_id}, claim_handler_id: {claim_handler_id}, target_group_category: {policy_holder_suggestion.get('target_group_category')}")
            if product_id and claim_handler_id and policy_holder_suggestion.get("target_group_category") is not None:
                target_group_category_id = policy_holder_suggestion.get("target_group_category")
                target_group_category_label = PolicyHolderTypeService.CATEGORY_LABELS.get(target_group_category_id)
                print(f"DEBUG: target_group_category_id: {target_group_category_id}, label: {target_group_category_label}")
                if target_group_category_label:
                    # If TPA is null but insurer is available, try to map insurer to TPA
                    effective_tpa = network_result.tpa
                    if not effective_tpa and final_insurer:
                        mapped_tpa = _map_insurer_to_tpa(final_insurer, network_result.local_network)
                        if mapped_tpa:
                            effective_tpa = mapped_tpa
                            print(f"DEBUG: Using insurer '{final_insurer}' as TPA fallback: '{effective_tpa}'")
                            # Update network_result.tpa for response
                            network_result.tpa = effective_tpa
                    
                    print(f"DEBUG: Calling _get_plan_recommendation_for_category with local_network: '{network_result.local_network}', insurer: '{final_insurer}', tpa: '{effective_tpa}'")
                    plan_recommendation = await _get_plan_recommendation_for_category(
                        category=category or "",
                        claim_handler_id=claim_handler_id,
                        product_id=product_id,
                        target_group_category=target_group_category_label,
                        local_network=network_result.local_network,
                        location=location,  # Use form parameter if provided
                        product_name=product_name,
                        sql_server_db=sql_server_db,
                        tpa=effective_tpa,  # Use effective TPA (from network_result or mapped from insurer)
                        insurer_name=final_insurer  # Pass insurer name for network mapping
                    )
                    # Keep same category as response (payload) in plan_recommendation
                    if plan_recommendation:
                        plan_recommendation["category"] = payload_category or ""
                    print(f"DEBUG: plan_recommendation result: {plan_recommendation is not None}")
                else:
                    print(f"DEBUG: No label found for target_group_category_id: {target_group_category_id}")
            else:
                print(f"DEBUG: Plan recommendation conditions not met - product_id: {product_id}, claim_handler_id: {claim_handler_id}, target_group_category: {policy_holder_suggestion.get('target_group_category')}")
            
            # If TPA is null but insurer is available, try to map insurer to TPA
            effective_tpa_for_response = network_result.tpa
            if not effective_tpa_for_response and final_insurer:
                mapped_tpa = _map_insurer_to_tpa(final_insurer, network_result.local_network)
                if mapped_tpa:
                    effective_tpa_for_response = mapped_tpa
                    print(f"DEBUG: Using insurer '{final_insurer}' as TPA fallback for response: '{effective_tpa_for_response}'")
                    # Update network_result.tpa for response
                    network_result.tpa = effective_tpa_for_response
            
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
                insurer=final_insurer,
                insurer_id=final_insurer_id,
                policy_holder_type=policy_holder_suggestion.get("policy_holder_type"),
                target_group_category=policy_holder_suggestion.get("target_group_category"),
                policy_holder_type_id=policy_holder_suggestion.get("policy_holder_type_id"),
                policy_holder_type_confidence=policy_holder_suggestion.get("confidence"),
                policy_holder_type_reason=policy_holder_suggestion.get("reason"),
                category=payload_category or "",  # Response: category sent by frontend per TOB
                filename=file.filename if file else "unknown.pdf",
                plan_recommendation=plan_recommendation,
                tpa=effective_tpa_for_response  # Use effective TPA (from network_result or mapped from insurer)
            )
        
        return MultipleTOBAnalysisWrapperResponse(
            results=MultipleTOBAnalysisResponse(
                data=[combined_response]
            )
        )
    

