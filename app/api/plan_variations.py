"""
API endpoints for plan variation suggestions
"""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session
from typing import List, Optional, Dict, Any
import json
import tempfile
import os
import hashlib
import asyncio
from concurrent.futures import ThreadPoolExecutor
from app.database import get_db, get_sql_server_db
from app.services.plan_variation_service import PlanVariationService
from app.services.tob_benefit_extraction_service import TOBBenefitExtractionService
from app.models.tob import TOBBenefit
from app.api.products import _extract_numeric_value, _get_plan_annual_limits, _create_upload_file_from_base64, _fetch_file_from_url, TOBFileData
from app.schemas.plan_variation import (
    PlanVariationResponse,
    VariationSuggestionResponse,
    VariationDetailResponse,
    AnnualLimitVariationRequest,
    VariationBenefitResponse,
    PlanVariationsWithTOBRequest,
    PlanVariationsWithRecommendationResponse,
    AnnualLimitAnalysisResponse,
    AnnualLimitVariationWithPriceResponse
)

router = APIRouter(prefix="/plan-variations", tags=["plan-variations"])


@router.get("/plans/{plan_id}/variations", response_model=List[PlanVariationResponse])
def get_plan_variations(
    plan_id: int,
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Get all variation categories available for a specific plan (without TOB comparison)
    """
    variations = PlanVariationService.get_plan_variations(sql_server_db, plan_id)
    
    if not variations:
        raise HTTPException(
            status_code=404,
            detail=f"No variations found for plan {plan_id}"
        )
    
    # Set default values for ai_recommended
    for variation in variations:
        variation["ai_recommended"] = False
        variation["recommendation_reason"] = None
    
    return variations


@router.post("/plans/{plan_id}/variations", response_model=PlanVariationsWithRecommendationResponse)
async def get_plan_variations_with_tob(
    plan_id: int,
    request: Optional[PlanVariationsWithTOBRequest] = None,
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Get all variation categories available for a specific plan with TOB-based recommendations
    
    If TOB is provided, variations are compared with TOB benefits and marked as ai_recommended=True
    if they meet or exceed TOB requirements.
    
    **Request Body (Optional):**
    ```json
    {
      "current_tob": {
        "path": "file.pdf",
        "preview": "data:application/pdf;base64,...",
        "category": "A"
      }
    }
    ```
    
    **Response:**
    - Returns all variations with ai_recommended flags
    - Includes annual_limit_analysis if Annual Limit variation doesn't exist
    """
    # Get all variations
    variations = PlanVariationService.get_plan_variations(sql_server_db, plan_id)
    
    if not variations:
        raise HTTPException(
            status_code=404,
            detail=f"No variations found for plan {plan_id}"
        )
    
    # Initialize default values
    for variation in variations:
        variation["ai_recommended"] = False
        variation["recommendation_reason"] = None
    
    # If no TOB provided, return variations without recommendations
    if not request or not request.current_tob:
        return {
            "variations": variations,
            "annual_limit_analysis": None,
            "summary": {
                "total_variations": len(variations),
                "recommended_variations": 0
            }
        }
    
    # Extract benefit pointers from TOB
    tob_benefit_pointers = request.benefit_pointers
    temp_file_path = None
    
    try:
        # If benefit pointers not provided, extract from TOB file
        if not tob_benefit_pointers:
            tob_file_data = request.current_tob
            filename = tob_file_data.get("path", "file.pdf")
            
            if not filename.lower().endswith('.pdf'):
                raise HTTPException(
                    status_code=400,
                    detail=f"Only PDF files are accepted. File '{filename}' is not a PDF."
                )
            
            # Convert to UploadFile
            upload_file = None
            if tob_file_data.get("base64_data"):
                upload_file = _create_upload_file_from_base64(tob_file_data["base64_data"], filename)
            elif tob_file_data.get("preview"):
                preview = tob_file_data["preview"]
                if preview.startswith('data:'):
                    upload_file = _create_upload_file_from_base64(preview, filename)
                elif preview.startswith('http://') or preview.startswith('https://'):
                    upload_file = await _fetch_file_from_url(preview, filename)
                else:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid preview URL for file '{filename}'. Use data URL or HTTP/HTTPS URL."
                    )
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"File '{filename}' must have either 'base64_data' or 'preview' field"
                )
            
            await upload_file.seek(0)
            content = await upload_file.read()
            
            if not content or len(content) == 0:
                raise HTTPException(
                    status_code=400,
                    detail=f"Empty file content for '{filename}'"
                )
            
            if not content.startswith(b'%PDF'):
                raise HTTPException(
                    status_code=400,
                    detail=f"File '{filename}' does not appear to be a valid PDF file"
                )
            
            # Save to temp file
            file_hash = hashlib.md5(content).hexdigest()[:8]
            safe_filename = filename.replace(' ', '_').replace('/', '_').replace('\\', '_')[:50]
            temp_prefix = f"tob_{file_hash}_{safe_filename}_"
            
            with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf', prefix=temp_prefix, mode='w+b') as temp_file:
                temp_file.write(content)
                temp_file.flush()
                temp_file_path = temp_file.name
            
            # Extract benefit pointers
            extraction_service = TOBBenefitExtractionService()
            loop = asyncio.get_event_loop()
            with ThreadPoolExecutor() as executor:
                tob_benefit_pointers = await loop.run_in_executor(
                    executor,
                    extraction_service.extract_benefit_pointers,
                    temp_file_path
                )
            
            # Debug: Log extracted benefit pointers
            import logging
            logger = logging.getLogger(__name__)
            logger.info(f"Extracted TOB benefit pointers: {tob_benefit_pointers}")
            
            # Validate that we got some benefit pointers
            if not tob_benefit_pointers:
                raise HTTPException(
                    status_code=400,
                    detail="Failed to extract benefit pointers from TOB. The PDF might be empty or unreadable."
                )
            
            # Check if any benefit pointers have values
            non_null_pointers = {k: v for k, v in tob_benefit_pointers.items() if v is not None}
            if not non_null_pointers:
                logger.warning("TOB extraction returned all null values. This might indicate an issue with the PDF content or extraction.")
        
        # Check if Annual Limit variation exists
        annual_limit_variation_exists = any(
            v.get("variation_category_id") == 1 or 
            v.get("variation_category_name") == "Annual Limit"
            for v in variations
        )
        
        annual_limit_analysis = None
        
        # Handle Annual Limit separately if variation doesn't exist
        if not annual_limit_variation_exists:
            tob_annual_limit_text = tob_benefit_pointers.get("annual_limit")
            if tob_annual_limit_text:
                tob_annual_limit_value = _extract_numeric_value(tob_annual_limit_text)
                if tob_annual_limit_value:
                    analysis_dict = PlanVariationService.analyze_annual_limit_without_variation(
                        sql_server_db, plan_id, tob_annual_limit_value
                    )
                    annual_limit_analysis = AnnualLimitAnalysisResponse(**analysis_dict)
        
        # Compare each variation with TOB
        for variation in variations:
            # Skip Annual Limit if it doesn't exist as variation
            if variation.get("variation_category_id") == 1 and not annual_limit_variation_exists:
                continue
            
            try:
                comparison = PlanVariationService.compare_variation_with_tob(
                    sql_server_db,
                    plan_id,
                    variation["variation_category_id"],
                    tob_benefit_pointers
                )
                
                variation["ai_recommended"] = comparison["ai_recommended"]
                variation["recommendation_reason"] = comparison["recommendation_reason"]
                variation["tob_value"] = comparison.get("tob_value")
                variation["tob_numeric_value"] = comparison.get("tob_numeric_value")
                variation["variation_values"] = comparison.get("variation_values")
                variation["comparison_details"] = comparison.get("comparison_details")
            except Exception as e:
                # Log error but don't fail the entire request
                import logging
                logger = logging.getLogger(__name__)
                logger.error(f"Error comparing variation {variation.get('variation_category_id')} ({variation.get('variation_category_name')}): {str(e)}")
                variation["ai_recommended"] = False
                variation["recommendation_reason"] = f"Comparison error: {str(e)}"
        
        # Calculate summary
        recommended_count = sum(1 for v in variations if v.get("ai_recommended", False))
        
        return {
            "variations": variations,
            "annual_limit_analysis": annual_limit_analysis,
            "summary": {
                "total_variations": len(variations),
                "recommended_variations": recommended_count,
                "annual_limit_issue": annual_limit_analysis is not None and (annual_limit_analysis.meets_requirement is False) if annual_limit_analysis else False
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        # Log the error for debugging
        import logging
        logger = logging.getLogger(__name__)
        logger.error(f"TOB extraction or comparison failed: {str(e)}", exc_info=True)
        
        # If TOB extraction fails, return variations without recommendations
        # but include error details in the response
        for variation in variations:
            variation["ai_recommended"] = False
            variation["recommendation_reason"] = f"TOB processing failed: {str(e)}"
        
        return {
            "variations": variations,
            "annual_limit_analysis": None,
            "summary": {
                "total_variations": len(variations),
                "recommended_variations": 0,
                "error": str(e),
                "error_type": type(e).__name__
            }
        }
    finally:
        if temp_file_path and os.path.exists(temp_file_path):
            try:
                os.remove(temp_file_path)
            except:
                pass


@router.post("/plans/{plan_id}/suggest", response_model=VariationSuggestionResponse)
def suggest_variations_for_plan(
    plan_id: int,
    tob_benefit_names: List[str] = Query(..., description="List of benefit names from user's TOB"),
    sql_server_db: Session = Depends(get_sql_server_db),
    db: Session = Depends(get_db)
):
    """
    Suggest plan variations based on user's TOB benefits and plan ID
    
    This endpoint:
    1. Takes a plan ID and list of benefit names from user's TOB
    2. Matches TOB benefits to variation categories
    3. Compares with plan's available variations
    4. Returns matched and unmatched variations
    """
    # Convert benefit names to TOBBenefit objects (create minimal objects)
    # Note: tob_id is required but we'll use a dummy value since we only need benefit_name
    tob_benefits = [
        TOBBenefit(tob_id=0, benefit_name=name) for name in tob_benefit_names
    ]
    
    suggestions = PlanVariationService.suggest_variations_for_plan(
        sql_server_db, plan_id, tob_benefits
    )
    
    return suggestions


@router.post("/plans/{plan_id}/variations/annual-limit", response_model=AnnualLimitVariationWithPriceResponse)
async def get_annual_limit_variations_with_prices(
    plan_id: int,
    request: Optional[PlanVariationsWithTOBRequest] = None,
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Extract annual limit from TOB and return all Annual Limit variations with prices
    
    **Purpose:**
    - Extracts ONLY annual limit from TOB document
    - Returns all available Annual Limit variations with prices (additional_premium)
    - Recommends best variation that meets/exceeds TOB requirement
    
    **Request Body (Optional):**
    ```json
    {
      "current_tob": {
        "path": "file.pdf",
        "preview": "data:application/pdf;base64,..."
      }
    }
    ```
    
    **Response:**
    - All Annual Limit variations sorted by limit value (ascending)
    - Each variation includes limit_value and additional_premium
    - Recommended variation based on TOB requirement
    """
    import logging
    import re
    logger = logging.getLogger(__name__)
    
    tob_annual_limit = None
    tob_annual_limit_text = None
    temp_file_path = None
    
    # Step 1: Extract annual limit from TOB if provided
    if request and request.current_tob:
        try:
            tob_file_data = request.current_tob
            filename = tob_file_data.get("path", "file.pdf")
            
            if not filename.lower().endswith('.pdf'):
                raise HTTPException(status_code=400, detail=f"Only PDF files accepted. File '{filename}' is not a PDF.")
            
            # Convert to UploadFile
            upload_file = None
            if tob_file_data.get("base64_data"):
                upload_file = _create_upload_file_from_base64(tob_file_data["base64_data"], filename)
            elif tob_file_data.get("preview"):
                preview = tob_file_data["preview"]
                if preview.startswith('data:'):
                    upload_file = _create_upload_file_from_base64(preview, filename)
                elif preview.startswith(('http://', 'https://')):
                    upload_file = await _fetch_file_from_url(preview, filename)
                else:
                    raise HTTPException(status_code=400, detail=f"Invalid preview URL. Use data URL or HTTP/HTTPS URL.")
            else:
                raise HTTPException(status_code=400, detail="File must have either 'base64_data' or 'preview' field")
            
            await upload_file.seek(0)
            content = await upload_file.read()
            
            if not content or len(content) == 0:
                raise HTTPException(status_code=400, detail="Empty file content")
            
            if not content.startswith(b'%PDF'):
                raise HTTPException(status_code=400, detail="File does not appear to be a valid PDF")
            
            # Save to temp file
            file_hash = hashlib.md5(content).hexdigest()[:8]
            safe_filename = filename.replace(' ', '_').replace('/', '_').replace('\\', '_')[:50]
            temp_prefix = f"tob_{file_hash}_{safe_filename}_"
            
            with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf', prefix=temp_prefix, mode='w+b') as temp_file:
                temp_file.write(content)
                temp_file.flush()
                temp_file_path = temp_file.name
            
            # Extract annual limit from TOB
            extraction_service = TOBBenefitExtractionService()
            loop = asyncio.get_event_loop()
            with ThreadPoolExecutor() as executor:
                benefit_pointers = await loop.run_in_executor(
                    executor,
                    extraction_service.extract_benefit_pointers,
                    temp_file_path
                )
            
            tob_annual_limit_text = benefit_pointers.get("annual_limit")
            if tob_annual_limit_text:
                # Parse annual limit value
                if isinstance(tob_annual_limit_text, dict):
                    tob_annual_limit = float(tob_annual_limit_text.get('AED', tob_annual_limit_text.get('USD', 0)))
                elif isinstance(tob_annual_limit_text, str):
                    # Try to extract AED value first
                    aed_match = re.search(r'AED[:\s]+(\d+)', tob_annual_limit_text, re.IGNORECASE)
                    if aed_match:
                        tob_annual_limit = float(aed_match.group(1))
                    else:
                        # Try parsing JSON dict format
                        if 'value:' in tob_annual_limit_text.lower():
                            parts = tob_annual_limit_text.split('value:', 1)
                            if len(parts) > 1:
                                value_part = parts[1].strip()
                                if value_part.startswith('{'):
                                    try:
                                        parsed = json.loads(value_part)
                                        if isinstance(parsed, dict):
                                            tob_annual_limit = float(parsed.get('AED', parsed.get('USD', 0)))
                                    except:
                                        tob_annual_limit = _extract_numeric_value(tob_annual_limit_text)
                                else:
                                    tob_annual_limit = _extract_numeric_value(value_part)
                            else:
                                tob_annual_limit = _extract_numeric_value(tob_annual_limit_text)
                        else:
                            tob_annual_limit = _extract_numeric_value(tob_annual_limit_text)
                else:
                    tob_annual_limit = _extract_numeric_value(str(tob_annual_limit_text))
                    
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error extracting annual limit from TOB: {str(e)}", exc_info=True)
            # Continue without TOB - return all variations
    
    # Step 2: Get plan base annual limit
    plan_limits = _get_plan_annual_limits(sql_server_db, [plan_id])
    plan_limit_data = plan_limits.get(plan_id)
    plan_base_annual_limit = plan_limit_data.get("value") if plan_limit_data else None
    
    # Step 3: Get all Annual Limit variations with prices
    annual_limit_variation = PlanVariationService.get_annual_limit_variation(sql_server_db, plan_id) or {}
    
    # Build variations list with prices
    variation_benefits: List[VariationBenefitResponse] = []
    for benefit in annual_limit_variation.get("benefits", []) or []:
        limit_value = benefit.get("limit_value")
        if limit_value is None:
            benefit_desc = benefit.get("benefit_description") or benefit.get("benefit_name") or ""
            limit_value = _extract_numeric_value(benefit_desc)
        
        variation_benefits.append(
            VariationBenefitResponse(
                plan_coverage_id=benefit.get("plan_coverage_id"),
                benefit_id=benefit.get("benefit_id"),
                benefit_name=benefit.get("benefit_name"),
                benefit_description=benefit.get("benefit_description"),
                category_name=benefit.get("category_name"),
                is_covered=benefit.get("is_covered", True),
                note=benefit.get("note"),
                sequence=benefit.get("sequence", 0),
                limit_value=limit_value,
                additional_premium=benefit.get("additional_premium")
            )
        )
    
    # Sort by limit value (ascending)
    variation_benefits.sort(key=lambda x: x.limit_value if x.limit_value else 0)
    
    # Build base limit benefit
    base_limit_benefit_raw = annual_limit_variation.get("base_limit_benefit")
    base_limit_benefit = None
    if base_limit_benefit_raw:
        base_limit_benefit = VariationBenefitResponse(
            plan_coverage_id=base_limit_benefit_raw.get("plan_benefit_id"),
            benefit_id=base_limit_benefit_raw.get("addons_id"),
            benefit_name=base_limit_benefit_raw.get("addon_name") or "Annual Limit Base",
            benefit_description=base_limit_benefit_raw.get("description"),
            category_name="Annual Limit",
            is_covered=True,
            note="Base plan annual limit",
            sequence=0,
            limit_value=plan_base_annual_limit,
            additional_premium=base_limit_benefit_raw.get("additional_premium")
        )
    
    # Step 4: Determine recommended variation
    recommended_variation = None
    meets_requirement = None
    comparison_reason = ""
    
    if tob_annual_limit is None:
        comparison_reason = "TOB annual limit not provided. Returning all available variations."
    elif plan_base_annual_limit is not None and plan_base_annual_limit >= tob_annual_limit:
        meets_requirement = True
        comparison_reason = f"Plan base limit ({plan_base_annual_limit:,.0f}) meets TOB requirement ({tob_annual_limit:,.0f})"
        recommended_variation = base_limit_benefit
    else:
        # Find smallest variation >= TOB requirement
        candidates = [b for b in variation_benefits if b.limit_value is not None and b.limit_value >= tob_annual_limit]
        if candidates:
            recommended_variation = sorted(candidates, key=lambda b: b.limit_value)[0]
            meets_requirement = True
            comparison_reason = f"Recommended: {recommended_variation.limit_value:,.0f} (meets TOB: {tob_annual_limit:,.0f}). Premium: {recommended_variation.additional_premium or 0}"
        else:
            meets_requirement = False
            comparison_reason = f"No variation meets TOB requirement ({tob_annual_limit:,.0f})"
    
    # Cleanup
    if temp_file_path and os.path.exists(temp_file_path):
        try:
            os.remove(temp_file_path)
        except:
            pass
    
    return AnnualLimitVariationWithPriceResponse(
        plan_id=plan_id,
        tob_annual_limit=tob_annual_limit,
        tob_annual_limit_text=tob_annual_limit_text,
        plan_base_annual_limit=plan_base_annual_limit,
        variations=variation_benefits,
        base_limit_benefit=base_limit_benefit,
        recommended_variation=recommended_variation,
        meets_requirement=meets_requirement,
        comparison_reason=comparison_reason
    )


@router.get("/plans/{plan_id}/variations/{variation_category_id}", response_model=VariationDetailResponse)
def get_variation_details(
    plan_id: int,
    variation_category_id: int,
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Get detailed information about a specific variation category for a plan
    
    For Annual Limit variations (variation_category_id=1), also includes:
    - plan_base_annual_limit: Plan's base annual limit
    - base_limit_benefit: Base plan annual limit benefit
    """
    variation_details = PlanVariationService.get_variation_details_for_plan(
        sql_server_db, plan_id, variation_category_id
    )
    
    if not variation_details:
        raise HTTPException(
            status_code=404,
            detail=f"Variation {variation_category_id} not found for plan {plan_id}"
        )
    
    # For Annual Limit variations, enrich with base limit information
    if variation_category_id == 1:
        # Get plan base annual limit
        plan_limits = _get_plan_annual_limits(sql_server_db, [plan_id])
        plan_limit_data = plan_limits.get(plan_id)
        plan_base_annual_limit = plan_limit_data.get("value") if plan_limit_data else None
        
        # Get annual limit variation data (includes base_limit_benefit and enriched benefits)
        annual_limit_variation = PlanVariationService.get_annual_limit_variation(sql_server_db, plan_id) or {}
        
        # Build base limit benefit if available
        base_limit_benefit_raw = annual_limit_variation.get("base_limit_benefit")
        base_limit_benefit = None
        if base_limit_benefit_raw:
            base_limit_benefit = VariationBenefitResponse(
                plan_coverage_id=base_limit_benefit_raw.get("plan_benefit_id"),
                benefit_id=base_limit_benefit_raw.get("addons_id"),
                benefit_name=base_limit_benefit_raw.get("addon_name") or "Annual Limit Base",
                benefit_description=base_limit_benefit_raw.get("description"),
                category_name="Annual Limit",
                is_covered=True,
                note="Base plan annual limit",
                sequence=0,
                limit_value=plan_base_annual_limit,
                additional_premium=base_limit_benefit_raw.get("additional_premium")
            )
        
        # Enrich benefits with limit_value and additional_premium if missing
        enriched_benefits = []
        annual_limit_benefits_map = {}
        
        # Create a map of benefits from annual_limit_variation for quick lookup
        for benefit in annual_limit_variation.get("benefits", []):
            key = benefit.get("plan_coverage_id") or benefit.get("benefit_id")
            if key:
                annual_limit_benefits_map[key] = benefit
        
        # Enrich existing benefits
        for benefit in variation_details.get("benefits", []):
            benefit_id = benefit.get("plan_coverage_id") or benefit.get("benefit_id")
            enriched_benefit = dict(benefit)
            
            # Try to get enriched data from annual_limit_variation
            if benefit_id and benefit_id in annual_limit_benefits_map:
                enriched_data = annual_limit_benefits_map[benefit_id]
                enriched_benefit["limit_value"] = enriched_data.get("limit_value")
                enriched_benefit["additional_premium"] = enriched_data.get("additional_premium")
            else:
                # Extract limit_value from description if not present
                if "limit_value" not in enriched_benefit or enriched_benefit.get("limit_value") is None:
                    benefit_desc = enriched_benefit.get("benefit_description") or enriched_benefit.get("benefit_name") or ""
                    enriched_benefit["limit_value"] = _extract_numeric_value(benefit_desc)
            
            enriched_benefits.append(enriched_benefit)
        
        # Update variation_details with enriched data
        variation_details["plan_base_annual_limit"] = plan_base_annual_limit
        variation_details["base_limit_benefit"] = base_limit_benefit
        variation_details["benefits"] = enriched_benefits
    
    return variation_details


@router.post("/annual-limit")
async def get_annual_limit_variation(
    request: AnnualLimitVariationRequest,
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Get Annual Limit variation for a specific plan based on user's current TOB
    
    This endpoint:
    1. Uses user's current TOB annual limit (direct value or extracted from file)
    2. Gets the plan's base annual limit
    3. Gets the plan's Annual Limit variation (if available)
    4. Suggests the closest variation that meets/exceeds user's TOB annual limit
       - If plan base already meets/exceeds user's limit, all variations are still returned for visibility
    
    **Request Body:**
    ```json
    {
      "plan_id": 866,
      "current_tob_annual_limit": 4000000,
      "current_tob": {
        "path": "file.pdf",
        "preview": "data:application/pdf;base64,...",
        "category": "A"
      }
    }
    ```
    
    **Response:**
    - Returns VariationDetailResponse if Annual Limit variation should be recommended
    - Returns all Annual Limit variations if plan already exceeds user's limit
    - Returns null if variation is not needed or not available
    """
    if request.current_tob_annual_limit is None and not request.current_tob:
        raise HTTPException(
            status_code=400,
            detail="Provide either 'current_tob_annual_limit' or TOB file data."
        )
    
    user_annual_limit = request.current_tob_annual_limit
    temp_file_path = None
    try:
        # Process TOB file only when direct annual limit is not provided
        if user_annual_limit is None:
            tob_file_data = TOBFileData(**request.current_tob)
            filename = tob_file_data.path
            
            if not filename.lower().endswith('.pdf'):
                raise HTTPException(
                    status_code=400,
                    detail=f"Only PDF files are accepted. File '{filename}' is not a PDF."
                )
            
            # Convert to UploadFile
            upload_file = None
            if tob_file_data.base64_data:
                upload_file = _create_upload_file_from_base64(tob_file_data.base64_data, filename)
            elif tob_file_data.preview:
                if tob_file_data.preview.startswith('data:'):
                    upload_file = _create_upload_file_from_base64(tob_file_data.preview, filename)
                elif tob_file_data.preview.startswith('http://') or tob_file_data.preview.startswith('https://'):
                    upload_file = await _fetch_file_from_url(tob_file_data.preview, filename)
                else:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid preview URL for file '{filename}'. Use data URL or HTTP/HTTPS URL."
                    )
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"File '{filename}' must have either 'base64_data' or 'preview' field"
                )
            
            await upload_file.seek(0)
            content = await upload_file.read()
            
            if not content or len(content) == 0:
                raise HTTPException(
                    status_code=400,
                    detail=f"Empty file content for '{filename}'"
                )
            
            if not content.startswith(b'%PDF'):
                raise HTTPException(
                    status_code=400,
                    detail=f"File '{filename}' does not appear to be a valid PDF file"
                )
            
            # Save to temp file
            file_hash = hashlib.md5(content).hexdigest()[:8]
            safe_filename = filename.replace(' ', '_').replace('/', '_').replace('\\', '_')[:50]
            temp_prefix = f"tob_{file_hash}_{safe_filename}_"
            
            with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf', prefix=temp_prefix, mode='w+b') as temp_file:
                temp_file.write(content)
                temp_file.flush()
                temp_file_path = temp_file.name
            
            # Extract benefit pointers
            extraction_service = TOBBenefitExtractionService()
            loop = asyncio.get_event_loop()
            with ThreadPoolExecutor() as executor:
                benefit_pointers = await loop.run_in_executor(
                    executor,
                    extraction_service.extract_benefit_pointers,
                    temp_file_path
                )
            
            # Extract annual limit from benefit pointers
            user_annual_limit_text = benefit_pointers.get("annual_limit")
            if user_annual_limit_text:
                user_annual_limit = _extract_numeric_value(user_annual_limit_text)
        
        # Get plan's base annual limit
        plan_limits = _get_plan_annual_limits(sql_server_db, [request.plan_id])
        plan_limit_data = plan_limits.get(request.plan_id)
        plan_base_annual_limit = None
        if plan_limit_data:
            plan_base_annual_limit = plan_limit_data.get("value")
        
        # Get Annual Limit variation (all options)
        annual_limit_variation = PlanVariationService.get_annual_limit_variation(
            sql_server_db, request.plan_id
        ) or {}
        
        # Normalize benefits list
        variation_benefits_raw = annual_limit_variation.get("benefits", []) or []
        variation_benefits: List[VariationBenefitResponse] = []
        for benefit in variation_benefits_raw:
            limit_value = benefit.get("limit_value")
            if limit_value is None:
                benefit_desc = benefit.get("benefit_description") or benefit.get("benefit_name") or ""
                limit_value = _extract_numeric_value(benefit_desc)
            variation_benefits.append(
                VariationBenefitResponse(
                    plan_coverage_id=benefit.get("plan_coverage_id"),
                    benefit_id=benefit.get("benefit_id"),
                    benefit_name=benefit.get("benefit_name"),
                    benefit_description=benefit.get("benefit_description"),
                    category_name=benefit.get("category_name"),
                    is_covered=benefit.get("is_covered", True),
                    note=benefit.get("note"),
                    sequence=benefit.get("sequence", 0),
                    limit_value=limit_value,
                    additional_premium=benefit.get("additional_premium")
                )
            )
        
        base_limit_benefit_raw = annual_limit_variation.get("base_limit_benefit")
        base_limit_benefit = None
        if base_limit_benefit_raw:
            base_limit_benefit = VariationBenefitResponse(
                plan_coverage_id=base_limit_benefit_raw.get("plan_benefit_id"),
                benefit_id=base_limit_benefit_raw.get("addons_id"),
                benefit_name=base_limit_benefit_raw.get("addon_name") or "Annual Limit Base",
                benefit_description=base_limit_benefit_raw.get("description"),
                category_name="Annual Limit",
                is_covered=True,
                note="Base plan annual limit",
                sequence=0,
                limit_value=plan_base_annual_limit,
                additional_premium=base_limit_benefit_raw.get("additional_premium")
            )
        
        # Decide chosen variation and comparison outcome
        chosen_variation = None
        policy_meets_requirement = False
        comparison_reason = ""
        message = None
        
        if user_annual_limit is None:
            comparison_reason = "Could not determine user's annual limit from provided data; returning all available variations."
            message = comparison_reason
        else:
            # First, see if base plan meets/exceeds user limit
            if plan_base_annual_limit is not None and plan_base_annual_limit >= user_annual_limit:
                policy_meets_requirement = True
                comparison_reason = "Plan base annual limit meets or exceeds user's TOB annual limit. Returning all available variations."
                chosen_variation = base_limit_benefit
            else:
                # Find smallest variation >= user limit
                candidates = [
                    b for b in variation_benefits
                    if b.limit_value is not None and b.limit_value >= user_annual_limit
                ]
                if candidates:
                    chosen_variation = sorted(candidates, key=lambda b: b.limit_value)[0]
                    policy_meets_requirement = True
                    comparison_reason = "Selected nearest variation that meets or exceeds user's TOB annual limit."
                    # When plan base is lower than user's limit, only return the recommended variation
                    variation_benefits = [chosen_variation]
                else:
                    policy_meets_requirement = False
                    comparison_reason = "No variation meets user's TOB annual limit; returning available options."
        
        benefit_count = len(variation_benefits)
        
        return VariationDetailResponse(
            plan_id=request.plan_id,
            variation_category_id=annual_limit_variation.get("variation_category_id", 1),
            variation_category_name=annual_limit_variation.get("variation_category_name", "Annual Limit"),
            benefits=variation_benefits,
            benefit_count=benefit_count,
            base_limit_benefit=base_limit_benefit,
            plan_base_annual_limit=plan_base_annual_limit,
            user_annual_limit=user_annual_limit,
            chosen_variation=chosen_variation,
            policy_meets_requirement=policy_meets_requirement,
            comparison_reason=comparison_reason,
            message=message
        )
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to process TOB and check annual limit variation: {str(e)}"
        ) 
    finally:
        if temp_file_path and os.path.exists(temp_file_path):
            try:
                os.remove(temp_file_path)
            except:
                pass

