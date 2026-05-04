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
import logging
from concurrent.futures import ThreadPoolExecutor
from app.database import get_db, get_sql_server_db
from app.config import settings
from app.services.plan_variation_service import PlanVariationService
from app.services.tob_benefit_extraction_service import TOBBenefitExtractionService
from app.services.variation_llm_comparison_service import VariationLLMComparisonService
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
    AnnualLimitVariationWithPriceResponse,
    AnnualLimitVariationsResponse,
    AnnualLimitVariationItemResponse,
    PlanVariationsByBenefitPointersRequest,
    PlanVariationsByBenefitPointersResponse,
    PlanVariationMatchResponse,
    TOBBenefitPointersRequest,
    MinimalVariationBenefitResponse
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


@router.get("/plans/{plan_id}/variations/annual-limit", response_model=AnnualLimitVariationsResponse)
def get_annual_limit_variations(
    plan_id: int,
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Get annual limit variations for a specific plan
    
    Returns all annual limit variations (CategoryID = 1) for the specified plan
    from HealthInsurancePlanBenefit, AddOns, and VariationBenefitCategory tables.
    """
    from sqlalchemy import text
    
    query = text("""
        SELECT 
            a.ID,
            b.HealthInsurancePlanID,
            a.Name,
            b.Description,
            a.CategoryID,
            c.VariationCategoryName,
            b.AdditionalPremium,
            b.IsPercentage,
            b.IsReduction
        FROM dbo.HealthInsurancePlanBenefit b
        JOIN dbo.AddOns a ON b.AddOnsID = a.ID
        JOIN dbo.VariationBenefitCategory c ON a.CategoryID = c.ID
        WHERE b.HealthInsurancePlanID = :plan_id
          AND a.CategoryID = 1   -- Annual Limit
          AND a.IsArchived = 0
          AND a.IsObsolete = 0
          AND b.IsAvailable = 1
    """)
    
    result = sql_server_db.execute(query, {"plan_id": plan_id})
    
    variations = []
    for row in result:
        variations.append(
            AnnualLimitVariationItemResponse(
                id=row[0],  # a.ID
                health_insurance_plan_id=row[1],  # b.HealthInsurancePlanID
                name=row[2],  # a.Name
                description=row[3],  # b.Description
                category=row[4],  # a.CategoryID
                variation_category_name=row[5],  # c.VariationCategoryName
                additional_premium=row[6] if row[6] is not None else None,  # b.AdditionalPremium
                is_percentage=bool(row[7]) if row[7] is not None else None,  # b.IsPercentage
                is_reduction=bool(row[8]) if row[8] is not None else None  # b.IsReduction
            )
        )
    
    return AnnualLimitVariationsResponse(
        plan_id=plan_id,
        variations=variations
    )


@router.post("/plans/{plan_id}/variations/annual-limit", response_model=AnnualLimitVariationWithPriceResponse)
async def get_annual_limit_variations_with_prices(
    plan_id: int,
    request: Optional[PlanVariationsWithTOBRequest] = None,
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Extract annual limit from TOB and return Annual Limit variations with prices
    
    **Purpose:**
    - Extracts ONLY annual limit from TOB document
    - Returns only Annual Limit variations that are equal to or higher than TOB annual limit
    - If TOB is not provided, returns all available variations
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
    - Filtered Annual Limit variations (>= TOB annual limit) sorted by limit value (ascending)
    - If TOB not provided, returns all available variations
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
                    # Use _extract_numeric_value which properly handles commas and "Million" keywords
                    # This will correctly parse "AED 5,000,000" -> 5000000.0
                    tob_annual_limit = _extract_numeric_value(tob_annual_limit_text)
                    # If extraction failed, try parsing JSON dict format as fallback
                    if tob_annual_limit is None and 'value:' in tob_annual_limit_text.lower():
                        parts = tob_annual_limit_text.split('value:', 1)
                        if len(parts) > 1:
                            value_part = parts[1].strip()
                            if value_part.startswith('{'):
                                try:
                                    parsed = json.loads(value_part)
                                    if isinstance(parsed, dict):
                                        tob_annual_limit = float(parsed.get('AED', parsed.get('USD', 0)))
                                except:
                                    pass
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
    
    # Step 3: Get all Annual Limit variations using the same query as GET endpoint
    from sqlalchemy import text
    
    query = text("""
        SELECT 
            a.ID,
            b.HealthInsurancePlanID,
            a.Name,
            b.Description,
            a.CategoryID,
            c.VariationCategoryName,
            b.AdditionalPremium,
            b.IsPercentage,
            b.IsReduction,
            b.ID AS PlanBenefitID
        FROM dbo.HealthInsurancePlanBenefit b
        JOIN dbo.AddOns a ON b.AddOnsID = a.ID
        JOIN dbo.VariationBenefitCategory c ON a.CategoryID = c.ID
        WHERE b.HealthInsurancePlanID = :plan_id
          AND a.CategoryID = 1   -- Annual Limit
          AND a.IsArchived = 0
          AND a.IsObsolete = 0
          AND b.IsAvailable = 1
    """)
    
    result = sql_server_db.execute(query, {"plan_id": plan_id})
    
    # Build variations list with prices, extracting limit values from description
    variation_benefits: List[VariationBenefitResponse] = []
    for row in result:
        addon_id = row[0]  # a.ID
        plan_id_db = row[1]  # b.HealthInsurancePlanID
        name = row[2]  # a.Name
        description = row[3]  # b.Description
        category_id = row[4]  # a.CategoryID
        variation_category_name = row[5]  # c.VariationCategoryName
        additional_premium = row[6] if row[6] is not None else None  # b.AdditionalPremium
        is_percentage = bool(row[7]) if row[7] is not None else None  # b.IsPercentage
        is_reduction = bool(row[8]) if row[8] is not None else None  # b.IsReduction
        plan_benefit_id = row[9]  # b.ID
        
        # Extract numeric value from description (e.g., "AED 3,000,000" -> 3000000)
        limit_value = _extract_numeric_value(description)
        # Also try extracting from name if description doesn't have a value
        if limit_value is None:
            limit_value = _extract_numeric_value(name)
        
        variation_benefits.append(
            VariationBenefitResponse(
                plan_coverage_id=plan_benefit_id,
                benefit_id=addon_id,
                benefit_name=name,
                benefit_description=description,
                category_name=variation_category_name,
                is_covered=True,
                note=None,
                sequence=0,
                limit_value=limit_value,
                additional_premium=additional_premium
            )
        )
    
    # Sort by limit value (ascending)
    variation_benefits.sort(key=lambda x: x.limit_value if x.limit_value else 0)
    
    # Step 4: Filter variations based on TOB annual limit (if provided)
    # Only return variations that are equal to or higher than TOB annual limit
    # Compare using limit_value extracted from description
    if tob_annual_limit is not None:
        # Filter to only include variations >= TOB annual limit
        variation_benefits = [
            b for b in variation_benefits 
            if b.limit_value is not None and b.limit_value >= tob_annual_limit
        ]
    
    # Build base limit benefit (if plan has a base annual limit)
    base_limit_benefit = None
    if plan_base_annual_limit is not None:
        base_limit_benefit = VariationBenefitResponse(
            plan_coverage_id=0,
            benefit_id=0,
            benefit_name="Annual Limit Base",
            benefit_description=f"Base plan annual limit: {plan_base_annual_limit:,.0f}",
            category_name="Annual Limit",
            is_covered=True,
            note="Base plan annual limit",
            sequence=0,
            limit_value=plan_base_annual_limit,
            additional_premium=0
        )
    
    # Step 5: Determine recommended variation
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
        # Find smallest variation >= TOB requirement (from filtered list)
        if variation_benefits:
            recommended_variation = variation_benefits[0]  # Already sorted ascending, first one is smallest >= TOB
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


@router.post("/plans/variations", response_model=PlanVariationsByBenefitPointersResponse)
async def get_plan_variations_by_benefit_pointers(
    request: PlanVariationsByBenefitPointersRequest,
    female: Optional[bool] = Query(None, description="Whether the policy holder is female; if False, maternity variations are removed from the response"),
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Get plan variations based on benefit pointers from multiple TOBs
    
    Accepts multiple TOBs (current_tobs and other_tobs) with benefit pointers.
    For each TOB, fetches ALL variations for the plan_id and compares benefit values
    with plan variations. Returns all variations with indication of which ones meet
    or exceed the benefit value requirements.
    
    **Request Body:**{
            "plan_id": 866,
            "filename": "other_policy.pdf",
            "category": "B",
            "variation_category_id": 1,
            "variation_category_name": "Annual Limit",
            "tob_value": "USD: 1000000; AED: 3672500; GBP: 750000; EUR: 900000",
            "tob_numeric_value": 3672500.0,
            "matched_variations": [
                {
                    "plan_coverage_id": 193773,
                    "benefit_id": 1,
                    "benefit_name": "Annual Limit",
                    "benefit_description": "AED 4,000,000",
                    "category_name": "Annual Limit",
                    "is_covered": true,
                    "note": null,
                    "sequence": 0,
                    "limit_value": 4000000.0,
                    "additional_premium": 0.0
                },
                {
                    "plan_coverage_id": 199176,
                    "benefit_id": 22576,
                    "benefit_name": "Annual Limit Decrease Option AED 5,000,000",
                    "benefit_description": "AED 5,000,000",
                    "category_name": "Annual Limit",
                    "is_covered": true,
                    "note": null,
                    "sequence": 0,
                    "limit_value": 5000000.0,
                    "additional_premium": 0.5
                },
                {
                    "plan_coverage_id": 202375,
                    "benefit_id": 24078,
                    "benefit_name": "Annual Limit Decrease Option AED 5,000,000",
                    "benefit_description": "AED 5,000,000",
                    "category_name": "Annual Limit",
                    "is_covered": true,
                    "note": null,
                    "sequence": 0,
                    "limit_value": 5000000.0,
                    "additional_premium": 0.01
                },
                {
                    "plan_coverage_id": 198724,
                    "benefit_id": 22407,
                    "benefit_name": "Annual Limit Option AED 6,500,000",
                    "benefit_description": "AED 6,500,000",
                    "category_name": "Annual Limit",
                    "is_covered": true,
                    "note": null,
                    "sequence": 0,
                    "limit_value": 6500000.0,
                    "additional_premium": 2.0
                }
            ],
            "meets_requirement": true,
            "comparison_reason": "Found 4 variation(s) >= TOB requirement (3,672,500)"
        },
    ```json
    {
        "current_tobs": [
            {
                "filename": "current_policy.pdf",
                "plan_id": 790,
                "category": "A",
                "benefit_pointers": {
                    "Annual Limit": "AED 5,000,000 Per Person Per Policy Year",
                    "Dental": "80% covered",
                    ...
                }
            }
        ],
        "other_tobs": [...]
    }
    ```
    
    **Response:**
    - Returns ALL variations for each plan_id and benefit category
    - Includes indication of which variations meet/exceed TOB benefit value requirements
    - Variations are sorted by limit value and additional premium
    """
    from sqlalchemy import text
    import re
    
    def _detect_currency(text: Optional[str]) -> Optional[str]:
        """Detect currency code (AED, USD, EUR, GBP) in text.
        When both USD and AED are present, prioritize USD (e.g., "USD 1,000 (AED 3,673)")."""
        if not text:
            return None
        
        if not isinstance(text, str):
            text = str(text)
        
        text_upper = text.upper()
        
        # Special handling: If both USD and AED are present, prioritize USD
        # This handles cases like "USD 1,000 (AED 3,673)" where USD is the primary currency
        has_usd = 'USD' in text_upper
        has_aed = 'AED' in text_upper
        
        if has_usd and has_aed:
            # Check if USD appears before AED (indicating USD is primary)
            usd_pos = text_upper.find('USD')
            aed_pos = text_upper.find('AED')
            if usd_pos < aed_pos:
                return 'USD'
            # If AED appears first but USD is in parentheses, still prefer USD
            # Pattern: "USD X (AED Y)" or similar
            if re.search(r'USD\s*\d', text_upper) and re.search(r'\(.*AED.*\)', text_upper):
                return 'USD'
        
        # Check for currency codes in order of priority
        currencies = ['USD', 'AED', 'EUR', 'GBP','$']  # USD first when both present
        for currency in currencies:
            if currency in text_upper:
                return currency
        return None
    
    def _convert_currency(amount: float, from_currency: str, to_currency: str) -> float:
        """Convert currency amount from one currency to another.
        Rounds down (floors) the result to ignore cents/paisa for accurate matching."""
        import math
        
        if from_currency == to_currency:
            return amount
        
        # AED to USD conversion rate (approximately 3.6725 AED = 1 USD)
        AED_TO_USD_RATE = 3.6725
        
        converted_amount = None
        
        if from_currency == 'AED' and to_currency == 'USD':
            converted_amount = amount / AED_TO_USD_RATE
        elif from_currency == '$' and to_currency == 'AED':
            converted_amount = amount * AED_TO_USD_RATE  # Treat $ as USD
        elif from_currency == 'USD' and to_currency == 'AED':
            converted_amount = amount * AED_TO_USD_RATE
        elif from_currency == 'EUR' and to_currency == 'USD':
            # EUR to USD (approximately 1.08 EUR = 1 USD)
            converted_amount = amount / 1.08
        elif from_currency == 'USD' and to_currency == 'EUR':
            converted_amount = amount * 1.08
        elif from_currency == 'GBP' and to_currency == 'USD':
            # GBP to USD (approximately 1.27 GBP = 1 USD)
            converted_amount = amount / 1.27
        elif from_currency == 'USD' and to_currency == 'GBP':
            converted_amount = amount * 1.27
        elif from_currency == 'AED' and to_currency == 'EUR':
            # AED -> USD -> EUR
            converted_amount = (amount / AED_TO_USD_RATE) / 1.08
        elif from_currency == 'EUR' and to_currency == 'AED':
            # EUR -> USD -> AED
            converted_amount = (amount * 1.08) * AED_TO_USD_RATE
        elif from_currency == 'AED' and to_currency == 'GBP':
            # AED -> USD -> GBP
            converted_amount = (amount / AED_TO_USD_RATE) / 1.27
        elif from_currency == 'GBP' and to_currency == 'AED':
            # GBP -> USD -> AED
            converted_amount = (amount * 1.27) * AED_TO_USD_RATE
        
        # If conversion not supported, return original amount
        if converted_amount is None:
            return amount
        
        # Round down (floor) to ignore cents/paisa for accurate matching
        # This ensures USD 1,000.14 becomes USD 1,000.0
        return math.floor(converted_amount)
    
    def _extract_numeric_value(text: Optional[str]) -> Optional[float]:
        """Extract numeric value from text like 'AED 2,500,000' or 'AED 1 Million'.
        For text with both percentage and amount (e.g., '20% max. of AED 50'), extracts the amount, not the percentage.
        """
        if not text:
            return None
        
        if isinstance(text, (int, float)):
            return float(text)
        
        if not isinstance(text, str):
            text = str(text)
        
        # First, try to extract currency amount (prioritize amount over percentage)
        # Pattern: "AED 50", "USD 100", "EUR 25", "max. AED 100", "20% Co-Payment max. AED 100", etc.
        # Support both comma and non-comma amounts:
        # "AED 20,000", "AED 20000", "USD: 1000", etc.
        currency_amount_pattern = r'\b(AED|USD|EUR|GBP|\$)[:\s]*\(?\s*((?:\d{1,3}(?:,\d{2,3})+|\d+)(?:\.\d+)?)'
        currency_match = re.search(currency_amount_pattern, text, re.IGNORECASE)
        if currency_match:
            amount_str = currency_match.group(2).replace(',', '').replace(' ', '')
            try:
                amount = float(amount_str)
                # Check for million/thousand multipliers after the amount
                text_after_amount = text[currency_match.end():].upper()
                if "MILLION" in text_after_amount or re.search(r"\d+(?:\.\d+)?M\b", text_after_amount):
                    return amount * 1_000_000
                if "THOUSAND" in text_after_amount or re.search(r"\d+(?:\.\d+)?K\b", text_after_amount):
                    return amount * 1_000
                return amount
            except ValueError:
                pass
        
        # Fallback: extract first number (old behavior)
        normalized = text.upper()
        # Remove currency prefixes
        for prefix in ("AED", "USD", "EUR", "GBP", "$"):
            normalized = normalized.replace(prefix, "")
        normalized = normalized.replace(",", "").replace("/", "").replace("-", "").strip()
        
        # Handle million/thousand multipliers
        match = re.search(r"(\d+(?:\.\d+)?)", normalized)
        if not match:
            return None
        
        try:
            base_value = float(match.group(1))
        except ValueError:
            return None
        
        if "MILLION" in normalized or re.search(r"\d+(?:\.\d+)?M\b", normalized):
            return base_value * 1_000_000
        if "THOUSAND" in normalized or re.search(r"\d+(?:\.\d+)?K\b", normalized):
            return base_value * 1_000
        return base_value
    
    def _extract_all_currencies_from_benefit_pointer(benefit_value: Any) -> Dict[str, float]:
        """
        Extract all currency values from benefit pointer.
        Returns a dictionary with currency codes as keys and amounts as values.
        Example: {"USD": 1000.0, "AED": 3673.0}
        Handles formats like "USD 1,000 (AED 3,673)" or "USD: 1000; AED: 3673"
        """
        currencies = {}
        if not benefit_value:
            return currencies
        
        if not isinstance(benefit_value, str):
            benefit_value = str(benefit_value)
        
        # Pattern 1: Match currency codes with amounts (with or without commas)
        # Handles: "USD 1,000", "AED 3,673", "USD: 1000", "USD 1,000 (AED 3,673)", "USD 14"
        currency_patterns = [
            r'\b(USD|AED|EUR|GBP|\$)[:\s]*\(?\s*((?:\d{1,3}(?:,\d{2,3})+|\d+)(?:\.\d+)?)',
            r'\b(USD|AED|EUR|GBP|\$)[:\s]+(\d+(?:\.\d+)?)',
        ]
        
        for pattern in currency_patterns:
            for match in re.finditer(pattern, benefit_value, re.IGNORECASE):
                currency_code = match.group(1).upper()
                amount_str = match.group(2).replace(',', '').replace(' ', '')
                try:
                    amount = float(amount_str)
                    # Only add if we haven't seen this currency yet (avoid duplicates)
                    if currency_code not in currencies:
                        currencies[currency_code] = amount
                except:
                    continue
        
        return currencies
    
    def _extract_numeric_value_from_benefit_pointer(benefit_value: Any) -> Optional[float]:
        """
        Extract numeric value from benefit pointer, preferring currency amounts over percentages.
        Handles multi-currency strings and complex formats.
        Robust extraction that handles commas, parentheses, and multiple numbers correctly.
        When both USD and AED are present, extracts USD by default (can be overridden based on variation currency).
        """
        if not benefit_value:
            return None
        
        if isinstance(benefit_value, (int, float)):
            return float(benefit_value)
        
        if not isinstance(benefit_value, str):
            benefit_value = str(benefit_value)
        
        # Handle multi-currency format: "USD: 1000000; AED: 3672500; GBP: 750000; EUR: 900000"
        # Prefer AED, then USD, then others
        # Only trigger if format looks like explicit currency assignments (currency code immediately followed by colon and number)
        multi_currency_pattern = r'\b(USD|AED|EUR|GBP|\$)\s*:\s*\d'
        if re.search(multi_currency_pattern, benefit_value, re.IGNORECASE):
            currency_values = {}
            # Split by semicolon first (multi-currency format uses semicolons)
            parts = re.split(r';', benefit_value)
            for part in parts:
                # Look for pattern like "AED: 1000000" or "USD: 3672500"
                currency_match = re.search(r'\b(USD|AED|EUR|GBP|\$)\s*:\s*((?:\d{1,3}(?:,\d{2,3})+|\d+)(?:\.\d+)?)', part, re.IGNORECASE)
                if currency_match:
                    currency = currency_match.group(1).upper()
                    value_str = currency_match.group(2).replace(',', '')
                    try:
                        currency_values[currency] = float(value_str)
                    except:
                        pass
            
            # Prefer USD when both USD and AED are present, otherwise prefer AED, then USD, then first available
            if currency_values:
                # If both USD and AED are present, prioritize USD (handles "USD 1,000 (AED 3,673)" format)
                if 'USD' in currency_values and 'AED' in currency_values:
                    return currency_values['USD']
                elif 'AED' in currency_values:
                    return currency_values['AED']
                elif 'USD' in currency_values:
                    return currency_values['USD']
                else:
                    return list(currency_values.values())[0]
        
        # Look for currency amounts first (AED, USD, EUR, GBP)
        # Pattern must handle: "(AED 2,500)", "AED 10,000", "AED 1,837", etc.
        # CRITICAL: Check patterns WITH commas FIRST, then fallback to patterns without commas
        # This prevents matching "2" from "2,500" when the fallback pattern runs first
        
        # Step 1: Try patterns WITH commas first (these are usually the main amounts)
        # Handle both Western format (3,672,500) and Indian format (3,67,250)
        # Indian format: commas after first 3 digits, then every 2 digits (e.g., 3,67,250 = 367250)
        # Western format: commas every 3 digits (e.g., 3,672,500)
        
        def parse_indian_number(num_str: str) -> float:
            """Parse Indian numbering system (e.g., 3,67,250 -> 367250)"""
            # Remove all commas and convert
            return float(num_str.replace(',', '').replace(' ', ''))
        
        def parse_western_number(num_str: str) -> float:
            """Parse Western numbering system (e.g., 3,672,500 -> 3672500)"""
            # Remove all commas and convert
            return float(num_str.replace(',', '').replace(' ', ''))
        
        currency_with_commas_patterns = [
            (r'USD[:\s]*\(?\s*(\d{1,3}(?:,\d{2,3})+(?:\.\d+)?)', 'USD'),  # USD with commas - check first when both present
            (r'AED[:\s]*\(?\s*(\d{1,3}(?:,\d{2,3})+(?:\.\d+)?)', 'AED'),  # AED with commas - handles both formats
            (r'EUR[:\s]*\(?\s*(\d{1,3}(?:,\d{2,3})+(?:\.\d+)?)', 'EUR'),  # EUR with commas
            (r'GBP[:\s]*\(?\s*(\d{1,3}(?:,\d{2,3})+(?:\.\d+)?)', 'GBP'),  # GBP with commas
        ]
        
        # Collect all matches with commas
        # Important: We need to find the LONGEST match to avoid partial matches like "67,250" from "3,67,250"
        comma_matches = []
        for pattern, currency_code in currency_with_commas_patterns:
            matches = list(re.finditer(pattern, benefit_value, re.IGNORECASE))
            if matches:
                # Find the longest match (most complete number)
                longest_match = max(matches, key=lambda m: len(m.group(1)))
                try:
                    num_str = longest_match.group(1)
                    # Try to parse (works for both Indian and Western formats since we remove all commas)
                    value = parse_indian_number(num_str)  # Same logic for both
                    comma_matches.append({'value': value, 'currency': currency_code, 'full_match': longest_match.group(0)})
                except:
                    continue
        
        # If we found matches with commas, prioritize USD when both USD and AED are present
        # This handles cases like "USD 1,000 (AED 3,673)" where USD is the primary currency
        if comma_matches:
            # Check if both USD and AED are present
            usd_matches = [m for m in comma_matches if m.get('currency') == 'USD']
            aed_matches = [m for m in comma_matches if m.get('currency') == 'AED']
            
            # If both USD and AED are present, prioritize USD
            if usd_matches and aed_matches:
                return max(m['value'] for m in usd_matches)
            
            # Otherwise, prioritize AED (default behavior)
            if aed_matches:
                return max(m['value'] for m in aed_matches)
            return max(m['value'] for m in comma_matches)
        
        # Step 2: Only if NO comma matches found, try patterns WITHOUT commas
        # First try patterns that require word boundaries to avoid matching partial numbers
        # Pattern: "AED 50", "up to AED 50", "max AED 50", etc.
        currency_with_word_boundary_patterns = [
            (r'\bAED[:\s]+(\d{1,}(?:\.\d+)?)\b', True),  # AED with any digits (word boundary prevents partial matches)
            (r'\bUSD[:\s]+(\d{1,}(?:\.\d+)?)\b', False),
            (r'\bEUR[:\s]+(\d{1,}(?:\.\d+)?)\b', False),
            (r'\bGBP[:\s]+(\d{1,}(?:\.\d+)?)\b', False),
        ]
        
        currency_value = None
        for pattern, is_preferred in currency_with_word_boundary_patterns:
            matches = re.finditer(pattern, benefit_value, re.IGNORECASE)
            for match in matches:
                try:
                    value_str = match.group(1).replace(',', '').replace(' ', '')
                    value = float(value_str)
                    # For small amounts (like AED 50), prioritize them if they appear after percentage
                    # This handles "20% up to AED 50" correctly
                    if is_preferred:
                        return value
                    if currency_value is None:
                        currency_value = value
                except:
                    continue
        
        # If we found a currency value (non-AED), return it
        if currency_value is not None:
            return currency_value
        
        # Step 3: Try patterns without word boundaries for edge cases (but be more careful)
        currency_without_commas_patterns = [
            (r'AED[:\s\(\)]+(\d{4,}(?:\.\d+)?)', True),  # AED with 4+ digits (avoids matching "2" from "2,500")
            (r'USD[:\s\(\)]+(\d{4,}(?:\.\d+)?)', False),
            (r'EUR[:\s\(\)]+(\d{4,}(?:\.\d+)?)', False),
            (r'GBP[:\s\(\)]+(\d{4,}(?:\.\d+)?)', False),
        ]
        
        for pattern, is_preferred in currency_without_commas_patterns:
            matches = re.finditer(pattern, benefit_value, re.IGNORECASE)
            for match in matches:
                try:
                    value_str = match.group(1).replace(',', '').replace(' ', '')
                    value = float(value_str)
                    if is_preferred:
                        return value
                    if currency_value is None:
                        currency_value = value
                except:
                    continue
        
        # If we found a currency value (non-AED), return it
        if currency_value is not None:
            return currency_value

        # For benefits that include both a session/visit count and a percentage (e.g.,
        # "Covered 12 sessions PMPY subject to 0% coinsurance"), prefer the count.
        # This is critical for Outpatient Physiotherapy comparisons where % is ancillary.
        session_like_patterns = [
            r'(\d+(?:\.\d+)?)\s*(?:sessions?|visits?|treatments?)\b',
            r'\b(?:up to|maximum|max(?:imum)? of)?\s*(\d+(?:\.\d+)?)\s*(?:sessions?|visits?)\b',
        ]
        session_values: List[float] = []
        for pattern in session_like_patterns:
            for m in re.finditer(pattern, benefit_value, re.IGNORECASE):
                try:
                    session_values.append(float(m.group(1)))
                except Exception:
                    continue
        if session_values:
            # Session values are usually small positive integers; use the largest found.
            return max(session_values)

        # For percentage-based benefits, extract percentage value
        # Check if this is a percentage-only benefit (no currency amounts found)
        if '%' in benefit_value and currency_value is None:
            pct_match = re.search(r'(\d+(?:\.\d+)?)\s*%', benefit_value)
            if pct_match:
                # Return percentage as negative to distinguish from currency amounts
                # We'll handle this specially in comparison logic
                return -float(pct_match.group(1))
        
        # Fallback: extract all numbers and return the largest (usually the main amount)
        # This handles cases where currency code might be missing or in unexpected format
        # Find all numbers with commas first (these are usually currency amounts)
        # Handle both Western format (3,672,500) and Indian format (3,67,250)
        comma_numbers = re.findall(r'(\d{1,3}(?:,\d{2,3})+(?:\.\d+)?)', benefit_value)
        if comma_numbers:
            # Convert comma-separated numbers to floats (works for both formats)
            comma_values = []
            for num_str in comma_numbers:
                try:
                    # Remove all commas - works for both Indian and Western formats
                    comma_values.append(float(num_str.replace(',', '').replace(' ', '')))
                except:
                    pass
            if comma_values:
                # Return largest comma-separated number (usually the main benefit amount)
                return max(comma_values)
        
        # If no comma-separated numbers, find all numbers and return the largest
        # But be smart about filtering - avoid percentages and small counts
        all_numbers = re.findall(r'(\d+(?:\.\d+)?)', benefit_value)
        if all_numbers:
            num_values = [float(n) for n in all_numbers]
            # Filter out very small numbers (likely not the main amount)
            # Keep numbers >= 10 (to avoid picking up percentages like "10%" or small counts)
            significant_numbers = [n for n in num_values if n >= 10]
            if significant_numbers:
                return max(significant_numbers)
            # If no significant numbers, return the largest anyway
            return max(num_values)
        
        return None
    
    # Map benefit pointer keys to variation category names
    benefit_to_variation_mapping = {
        "Annual Limit": "Annual Limit",
        "Network": "Network",  # May not be in VariationBenefitCategory
        "Area of Coverage": "Area of Coverage",  # May not be in VariationBenefitCategory
        "Deductible / Excess on Consultation": "Deductible / Excess on Consultation",
        "Co-Payment on Out Patient": "Co-Payment on Out Patient",
        "Co-Payment on Pharmacy": "Co-Payment on Pharmacy",
        "Pharmaceuticals/Drugs Sublimit": "Pharmaceuticals/Drugs Sublimit",
        "Hospital Accommodation": "Hospital Accommodation",
        "Hospital Charges": "Hospital Charges",
        "Health Check": "Health Check",
        "Health Check - Co-Payment": "Health Check - Co-Payment",
        "Dental": "Dental",
        "Dental - Co-Payment": "Dental - Co-Payment",
        "Dental - Major": "Dental - Major",
        "Alternative Medicine": "Alternative Medicine",
        "Alternative Medicine - Co-Payment": "Alternative Medicine - Co-Payment",
        "Maternity Limit": "Maternity Limit",
        "Maternity Co-Pay OP": "Maternity Co-Pay OP",
        "Maternity Co-Pay IP": "Maternity Co-Pay IP",
        "Psychiatry": "Psychiatry",
        "Psychiatry - Co-Payment": "Psychiatry - Co-Payment",
        "Optical": "Optical",
        "Optical - Lenses": "Optical - Lenses",
        "Optical - Frames & Contact Lenses": "Optical - Frames & Contact Lenses",
        "Optical - Co-Payment": "Optical - Co-Payment",
        "Outpatient Physiotherapy": "Outpatient Physiotherapy",
        "Pre-existing and Chronic Conditions": "Pre-existing and Chronic Conditions"
    }
    
    # Uses LLM_PROVIDER from settings (typically OpenAI) with LLM_AUTO_FALLBACK -> Gemini
    endpoint_logger = logging.getLogger(__name__)
    endpoint_logger.info("Plan variations LLM: primary=%s (fallback via LLM_AUTO_FALLBACK)", getattr(settings, "LLM_PROVIDER", "openai"))
    llm_comparison_service = VariationLLMComparisonService()
    
    # Collect all tasks first for parallel processing
    llm_tasks = []
    task_contexts = []
    
    results = []
    # Sort TOBs: current_tobs first (category A), then other_tobs (category B)
    all_tobs = request.current_tobs + request.other_tobs
    
    # First pass: collect all data and prepare LLM tasks
    for tob in all_tobs:
        plan_id = tob.plan_id
        benefit_pointers = tob.benefit_pointers
        
        # Process each benefit pointer
        for benefit_name, benefit_value in benefit_pointers.items():
            # Map benefit name to variation category name
            variation_category_name = benefit_to_variation_mapping.get(benefit_name)
            if not variation_category_name:
                # Benefit not in mapping, skip
                continue
            
            # Process even if benefit_value is None or empty - we still want to return results for unmapped benefits
            # Only skip if the benefit name itself is not in our mapping
            # If benefit_value is None/empty, we'll still create a response entry
            # Get variation category ID from database
            # Prefer a category ID that actually exists for this plan to avoid name-duplicate mismatches
            category_query = text("""
                SELECT TOP 1 c.ID, c.VariationCategoryName
                FROM dbo.HealthInsurancePlanBenefit b
                JOIN dbo.AddOns a ON b.AddOnsID = a.ID
                JOIN dbo.VariationBenefitCategory c ON a.CategoryID = c.ID
                WHERE b.HealthInsurancePlanID = :plan_id
                  AND c.VariationCategoryName = :var_name
                  AND a.IsArchived = 0
                  AND a.IsObsolete = 0
                  AND b.IsAvailable = 1
                  AND c.IsArchived = 0
                ORDER BY c.ID
            """)
            
            category_result = sql_server_db.execute(category_query, {
                "plan_id": plan_id,
                "var_name": variation_category_name
            })
            category_row = category_result.fetchone()
            
            # Fallback to legacy lookup if no plan-specific category found
            if not category_row:
                category_query_fallback = text("""
                    SELECT ID, VariationCategoryName
                    FROM dbo.VariationBenefitCategory
                    WHERE VariationCategoryName = :var_name
                      AND IsArchived = 0
                """)
                category_result = sql_server_db.execute(category_query_fallback, {"var_name": variation_category_name})
                category_row = category_result.fetchone()
            
            if not category_row:
                # Variation category not found in database, skip
                continue
            
            variation_category_id = category_row[0]
            
            # Extract all currencies from TOB benefit (handles cases like "USD 1,000 (AED 3,673)")
            tob_currencies = _extract_all_currencies_from_benefit_pointer(benefit_value)
            
            # Special handling for "Deductible / Excess on Consultation"
            # Parse patterns like:
            # - "80% paid (20% co-insurance up to AED 50)" -> extract 20% and AED 50
            # - "80% paid" -> extract 20% (100% - 80% = co-pay percentage)
            # - "20% co-insurance up to AED 50" -> extract 20% and AED 50
            tob_percentage_value = None
            tob_numeric_value = None
            
            if benefit_value is None:
                # No value provided - skip processing but still create response entry
                print(f"DEBUG: Skipping benefit '{benefit_name}' - no value provided (None)")
            elif variation_category_name == "Deductible / Excess on Consultation" and benefit_value:
                benefit_value_str = str(benefit_value).lower()
                
                # Pattern 1: "X% paid (Y% co-insurance up to CURRENCY AMOUNT)"
                # Extract the co-insurance percentage and amount from parentheses
                co_insurance_match = re.search(r'\((\d+(?:\.\d+)?)\s*%\s*(?:co-?insurance|co-?pay|co-?payment).*?(?:up\s+to|max|maximum)\s+(?:AED|USD|EUR|GBP)[:\s]*(\d+(?:\.\d+)?)', benefit_value_str, re.IGNORECASE)
                if co_insurance_match:
                    tob_percentage_value = float(co_insurance_match.group(1))
                    tob_numeric_value = float(co_insurance_match.group(2))
                    print(f"DEBUG: [Deductible] Extracted co-insurance: {tob_percentage_value}% up to {tob_numeric_value} from '{benefit_value}'")
                else:
                    # Pattern 2: "X% paid" -> calculate co-pay as (100 - X)%
                    paid_match = re.search(r'(\d+(?:\.\d+)?)\s*%\s*paid', benefit_value_str)
                    if paid_match:
                        paid_percentage = float(paid_match.group(1))
                        tob_percentage_value = 100.0 - paid_percentage  # Co-pay percentage
                        print(f"DEBUG: [Deductible] Extracted co-pay: {tob_percentage_value}% (from {paid_percentage}% paid) from '{benefit_value}'")
                    else:
                        # Pattern 3: "Y% co-insurance up to CURRENCY AMOUNT" (direct format)
                        direct_match = re.search(r'(\d+(?:\.\d+)?)\s*%\s*(?:co-?insurance|co-?pay|co-?payment).*?(?:up\s+to|max|maximum)\s+(?:AED|USD|EUR|GBP)[:\s]*(\d+(?:\.\d+)?)', benefit_value_str, re.IGNORECASE)
                        if direct_match:
                            tob_percentage_value = float(direct_match.group(1))
                            tob_numeric_value = float(direct_match.group(2))
                            print(f"DEBUG: [Deductible] Extracted direct: {tob_percentage_value}% up to {tob_numeric_value} from '{benefit_value}'")
            
            # For other categories or if special handling didn't find a match, use standard extraction
            if tob_percentage_value is None:
                if '%' in str(benefit_value):
                    pct_match = re.search(r'(\d+(?:\.\d+)?)\s*%', str(benefit_value))
                    if pct_match:
                        tob_percentage_value = float(pct_match.group(1))
                        print(f"DEBUG: Extracted percentage from TOB: {tob_percentage_value}% from '{benefit_value}'")
                    else:
                        print(f"DEBUG: Found '%' in TOB but couldn't extract percentage from '{benefit_value}'")
                else:
                    print(f"DEBUG: No percentage found in TOB value: '{benefit_value}'")
            
            # Extract numeric value from benefit pointer with improved logic
            # Prefer currency amounts (AED) over percentages
            # For "20% up to AED 50", this should extract 50 (the amount), not 20 (the percentage)
            if tob_numeric_value is None:
                tob_numeric_value = _extract_numeric_value_from_benefit_pointer(benefit_value)
            
            # If we have both percentage and amount, ensure tob_numeric_value is the amount, not percentage
            # If tob_numeric_value equals tob_percentage_value, it means we extracted the percentage instead of amount
            if tob_percentage_value is not None and tob_numeric_value is not None:
                if abs(tob_numeric_value - tob_percentage_value) < 0.01:
                    # We extracted the percentage instead of amount, try to extract amount again
                    # Look specifically for currency amount after the percentage
                    amount_match = re.search(r'%\s*(?:up\s+to|max|maximum|limit)[:\s]*(?:AED|USD|EUR|GBP)[:\s]*(\d+(?:\.\d+)?)', str(benefit_value), re.IGNORECASE)
                    if not amount_match:
                        # Try simpler pattern: percentage followed by currency amount
                        amount_match = re.search(r'%\s+.*?(?:AED|USD|EUR|GBP)[:\s]+(\d+(?:\.\d+)?)', str(benefit_value), re.IGNORECASE)
                    if amount_match:
                        tob_numeric_value = float(amount_match.group(1))

            # If benefit text is session/visit/treatment based and we extracted a positive
            # count, do NOT treat incidental percentages (e.g., "0% coinsurance") as the
            # primary comparison dimension.
            benefit_value_text = str(benefit_value or "")
            has_session_based_unit = bool(
                re.search(r'\b(?:sessions?|visits?|treatments?)\b', benefit_value_text, re.IGNORECASE)
            )
            if has_session_based_unit and tob_numeric_value is not None and tob_numeric_value > 0:
                if tob_percentage_value is not None:
                    print(
                        f"DEBUG: Session-based benefit detected. Ignoring percentage "
                        f"{tob_percentage_value}% and using count {tob_numeric_value} "
                        f"for comparison."
                    )
                tob_percentage_value = None
            
            # Detect currency in TOB benefit (for backward compatibility)
            tob_currency = _detect_currency(str(benefit_value))
            
            # Check if this is a percentage-based comparison
            is_percentage_comparison = tob_numeric_value is not None and tob_numeric_value < 0
            if is_percentage_comparison:
                tob_percentage = abs(tob_numeric_value)  # Convert to positive percentage
            else:
                tob_percentage = None
            
            # Helper function to check if variation meets TOB requirement
            def variation_meets_requirement(variation_desc: str, variation_note: str = None) -> bool:
                """Check if a variation meets the TOB requirement"""
                var_desc_lower = (variation_desc or "").lower()
                var_note_lower = (variation_note or "").lower()
                tob_lower = str(benefit_value).lower()
                
                # Check for "not covered" matching first (before other checks)
                # If TOB says "not covered", match variations with "not covered" in description
                exclusion_phrases_tob = ["not covered", "excluded", "remove", "nil", "n/a", "na", "no benefit", "no benefits"]
                exclusion_phrases_var = ["not covered", "excluded", "remove", "nil", "n/a", "na", "no benefit", "no benefits", "reduction / remove option"]
                
                tob_indicates_exclusion = any(phrase in tob_lower for phrase in exclusion_phrases_tob)
                var_indicates_exclusion = any(phrase in var_desc_lower or phrase in var_note_lower for phrase in exclusion_phrases_var)
                
                # If both TOB and variation indicate exclusion, it's a match
                if tob_indicates_exclusion and var_indicates_exclusion:
                    return True
                
                # If TOB indicates exclusion but variation doesn't, it's not a match
                if tob_indicates_exclusion and not var_indicates_exclusion:
                    return False
                
                # If variation indicates exclusion but TOB doesn't, it's not a match (unless TOB explicitly says covered)
                if var_indicates_exclusion and not tob_indicates_exclusion:
                    return False
                
                # For percentage comparisons
                if is_percentage_comparison or tob_percentage_value is not None:
                    # Extract percentage from variation description or note
                    var_pct_match = re.search(r'(\d+(?:\.\d+)?)\s*%', variation_desc or variation_note or "")
                    if var_pct_match:
                        var_percentage = float(var_pct_match.group(1))
                        target_percentage = tob_percentage_value if tob_percentage_value is not None else tob_percentage
                        
                        # For "Deductible / Excess on Consultation", require exact percentage match
                        # For other categories, variation percentage should be >= TOB percentage
                        if variation_category_name == "Deductible / Excess on Consultation":
                            # Exact percentage match required for deductibles
                            if abs(var_percentage - target_percentage) < 0.01:
                                # If TOB has an amount, check that variation amount meets or exceeds requirement
                                if tob_numeric_value is not None and tob_numeric_value > 0:
                                    var_amount = _extract_numeric_value(variation_desc or variation_note or "")
                                    if var_amount is not None:
                                        # Detect currencies and convert
                                        var_currency = _detect_currency(variation_desc or variation_note or "")
                                        tob_currency = _detect_currency(str(benefit_value))
                                        tob_amount_converted = tob_numeric_value
                                        if tob_currency and var_currency and tob_currency != var_currency:
                                            tob_amount_converted = _convert_currency(tob_numeric_value, tob_currency, var_currency)
                                        # Variation meets requirement if its maximum amount >= TOB requirement
                                        return var_amount >= tob_amount_converted
                                    else:
                                        # Variation has percentage but no amount - doesn't meet requirement if TOB has amount
                                        return False
                                else:
                                    # TOB has no amount requirement, just percentage match
                                    return True
                            else:
                                # Percentage doesn't match
                                return False
                        else:
                            # For other categories, variation meets requirement if its percentage >= TOB percentage
                            if var_percentage >= target_percentage:
                                # If TOB has an amount, also check amount
                                if tob_numeric_value is not None and tob_numeric_value > 0:
                                    var_amount = _extract_numeric_value(variation_desc or variation_note or "")
                                    if var_amount is not None:
                                        # Detect currencies and convert
                                        var_currency = _detect_currency(variation_desc or variation_note or "")
                                        tob_currency = _detect_currency(str(benefit_value))
                                        tob_amount_converted = tob_numeric_value
                                        if tob_currency and var_currency and tob_currency != var_currency:
                                            tob_amount_converted = _convert_currency(tob_numeric_value, tob_currency, var_currency)
                                        return var_amount >= tob_amount_converted
                                return True
                    # If variation says "covered" or "100% covered" without explicit percentage, it's 100%
                    if "covered" in var_desc_lower or "covered" in var_note_lower:
                        if "not covered" not in var_note_lower:
                            # "Covered" means 100%, which is >= any TOB percentage
                            return True
                    return False
                
                # For currency/amount comparisons
                if tob_numeric_value is not None and tob_numeric_value > 0:
                    variation_amount = _extract_numeric_value(variation_desc)
                    if variation_amount is None:
                        # Try extracting from note field
                        variation_amount = _extract_numeric_value(variation_note)
                    
                    if variation_amount is not None:
                        # Detect variation currency
                        var_currency = _detect_currency(variation_desc or variation_note or "")
                        
                        # Smart currency matching: Use TOB currency that matches variation currency if available
                        tob_amount_for_comparison = tob_numeric_value
                        if var_currency and tob_currencies:
                            # If TOB has the same currency as variation, use it directly
                            if var_currency in tob_currencies:
                                tob_amount_for_comparison = tob_currencies[var_currency]
                            else:
                                # TOB doesn't have variation currency, convert from available TOB currency
                                # Use the primary TOB currency (USD if both present, otherwise AED)
                                primary_tob_currency = tob_currency or (list(tob_currencies.keys())[0] if tob_currencies else None)
                                if primary_tob_currency and primary_tob_currency in tob_currencies:
                                    tob_amount_for_comparison = _convert_currency(
                                        tob_currencies[primary_tob_currency], 
                                        primary_tob_currency, 
                                        var_currency
                                    )
                        elif tob_currency and var_currency and tob_currency != var_currency:
                            # Fallback: convert if currencies don't match
                            tob_amount_for_comparison = _convert_currency(tob_numeric_value, tob_currency, var_currency)
                        
                        # Variation meets requirement if its amount >= TOB amount (converted)
                        return variation_amount >= tob_amount_for_comparison
                    return False
                
                # If we can't extract TOB numeric value, check coverage status
                # If TOB says "covered" or "100% covered", match variations that are covered
                # But if TOB includes a currency amount (e.g., "Covered up to $ 2,750"),
                # treat it as a limit-based comparison instead of full coverage.
                tob_has_currency_amount = _detect_currency(str(benefit_value)) and _extract_numeric_value_from_benefit_pointer(benefit_value) is not None
                if ("covered" in tob_lower or "100%" in tob_lower) and not tob_has_currency_amount:
                    # Match if variation is covered (not explicitly "not covered")
                    if "covered" in var_desc_lower or "covered" in var_note_lower:
                        if "not covered" not in var_note_lower:
                            return True
                    # Also match if note doesn't say "not covered" and description suggests coverage
                    elif "not covered" not in var_note_lower and var_note_lower not in ["not covered", "nil"]:
                        return True
                
                return False
            
            # Get variations for this plan and category - return ALL variations, not just matched ones
            if variation_category_id == 1:  # Annual Limit - use special query
                # Use the same query as GET annual-limit endpoint
                variation_query = text("""
                    SELECT 
                        a.ID,
                        b.HealthInsurancePlanID,
                        a.Name,
                        b.Description,
                        a.CategoryID,
                        c.VariationCategoryName,
                        b.AdditionalPremium,
                        b.IsPercentage,
                        b.IsReduction,
                        b.ID AS PlanBenefitID
                    FROM dbo.HealthInsurancePlanBenefit b
                    JOIN dbo.AddOns a ON b.AddOnsID = a.ID
                    JOIN dbo.VariationBenefitCategory c ON a.CategoryID = c.ID
                    WHERE b.HealthInsurancePlanID = :plan_id
                      AND a.CategoryID = 1
                      AND a.IsArchived = 0
                      AND a.IsObsolete = 0
                      AND b.IsAvailable = 1
                """)
                
                variation_result = sql_server_db.execute(variation_query, {"plan_id": plan_id})
                
                all_variations = []
                for row in variation_result:
                    addon_id = row[0]
                    plan_id_db = row[1]
                    name = row[2]
                    description = row[3]
                    category_id = row[4]
                    var_cat_name = row[5]
                    additional_premium = row[6] if row[6] is not None else None
                    is_percentage = bool(row[7]) if row[7] is not None else None
                    is_reduction = bool(row[8]) if row[8] is not None else None
                    plan_benefit_id = row[9]
                    
                    # Extract numeric value from description for display
                    variation_limit_value = _extract_numeric_value(description)
                    if variation_limit_value is None:
                        variation_limit_value = _extract_numeric_value(name)
                    
                    # Create variation with ai_recommended=False initially
                    all_variations.append(
                        VariationBenefitResponse(
                            plan_coverage_id=plan_benefit_id,
                            benefit_id=addon_id,
                            benefit_name=name,
                            benefit_description=description,
                            category_name=var_cat_name,
                            is_covered=True,
                            note=None,
                            sequence=0,
                            limit_value=variation_limit_value,
                            additional_premium=additional_premium,
                            ai_recommended=False
                        )
                    )
                
                # Sort by limit value ascending, then by additional_premium ascending
                # Default plan values (additional_premium = 0 or null) should come first
                all_variations.sort(key=lambda x: (
                    x.limit_value if x.limit_value else float('inf'),
                    x.additional_premium if x.additional_premium is not None else 0.0
                ))
                
                # Helper function to check if text-based TOB matches default variation semantically
                def text_matches_default(tob_text: str, default_text: str) -> bool:
                    """Check if TOB text semantically matches default variation text"""
                    tob_lower = (tob_text or "").lower()
                    default_lower = (default_text or "").lower()
                    
                    # Key phrases that indicate full coverage up to annual limit
                    full_coverage_phrases = [
                        "covered as part of normal benefits",
                        "same as any general condition",
                        "up to the benefit limit",
                        "up to annual limit",
                        "in full",
                        "paid in full",
                        "covered",
                        "100%"
                    ]
                    
                    # Check if both contain full coverage indicators
                    tob_has_full_coverage = any(phrase in tob_lower for phrase in full_coverage_phrases)
                    default_has_full_coverage = any(phrase in default_lower for phrase in full_coverage_phrases)
                    
                    # If both indicate full coverage, they match
                    if tob_has_full_coverage and default_has_full_coverage:
                        # Exclude if either explicitly says "not covered"
                        if "not covered" not in tob_lower and "not covered" not in default_lower:
                            return True
                    
                    # Also check for exact or near-exact matches
                    if tob_lower.strip() == default_lower.strip():
                        return True
                    
                    # Check if both are "nil", "not covered", or similar exclusions
                    exclusion_phrases = ["nil", "not covered", "excluded", "n/a", "na", "no benefit", "no benefits"]
                    tob_is_excluded = any(phrase in tob_lower for phrase in exclusion_phrases)
                    default_is_excluded = any(phrase in default_lower for phrase in exclusion_phrases)
                    if tob_is_excluded and default_is_excluded:
                        return True
                    
                    return False
                
                # Helper function to check if TOB text matches a variation (for finding better matches)
                def text_matches_variation(tob_text: str, var_text: str) -> bool:
                    """Check if TOB text matches a variation text (more lenient than default matching)
                    Now checks benefit_description (var_text) instead of benefit_name"""
                    tob_lower = (tob_text or "").lower().strip()
                    var_lower = (var_text or "").lower().strip()
                    
                    # Check for exact word match first (handles "nil" matching "Nil", "private" matching "Private")
                    # Split by common delimiters to check if entire words match
                    tob_words_split = re.split(r'[\s,;/\-]+', tob_lower)
                    var_words_split = re.split(r'[\s,;/\-]+', var_lower)
                    # Remove empty strings
                    tob_words_split = [w for w in tob_words_split if w]
                    var_words_split = [w for w in var_words_split if w]
                    
                    # If TOB is a single simple word (like "nil", "private", "covered"), match exact words in variation
                    if len(tob_words_split) == 1:
                        tob_word = tob_words_split[0]
                        # Match if TOB word is the entire variation or one of the words in variation
                        if var_lower == tob_word or tob_word in var_words_split:
                            return True
                    
                    # Check for "not covered" matching first
                    exclusion_phrases_tob = ["not covered", "excluded", "remove", "nil", "n/a", "na"]
                    exclusion_phrases_var = ["not covered", "excluded", "remove", "nil", "n/a", "na"]
                    
                    tob_indicates_exclusion = any(phrase in tob_lower for phrase in exclusion_phrases_tob)
                    var_indicates_exclusion = any(phrase in var_lower for phrase in exclusion_phrases_var)
                    
                    # If both TOB and variation indicate exclusion, it's a match
                    if tob_indicates_exclusion and var_indicates_exclusion:
                        return True
                    
                    # If TOB indicates exclusion but variation doesn't, it's not a match
                    if tob_indicates_exclusion and not var_indicates_exclusion:
                        return False
                    
                    # If variation indicates exclusion but TOB doesn't, it's not a match
                    if var_indicates_exclusion and not tob_indicates_exclusion:
                        return False
                    
                    # Exact match
                    if tob_lower == var_lower:
                        return True
                    
                    # Normalize common variations
                    tob_normalized = tob_lower.replace("u.s.", "usa").replace("u.s.a.", "usa").replace("excluding", "excl").replace(".", "").replace("coverage", "").strip()
                    var_normalized = var_lower.replace("u.s.", "usa").replace("u.s.a.", "usa").replace("excluding", "excl").replace(".", "").replace("coverage", "").strip()
                    
                    if tob_normalized == var_normalized:
                        return True
                    
                    # Check if key words match (for "Area of Coverage" type comparisons)
                    # Extract key location words
                    tob_words = set(re.findall(r'\b(worldwide|excluding|usa|u\.s\.|canada|uae|gcc|sea|isc|regional|ac)\b', tob_normalized, re.IGNORECASE))
                    var_words = set(re.findall(r'\b(worldwide|excluding|usa|u\.s\.|canada|uae|gcc|sea|isc|regional|ac)\b', var_normalized, re.IGNORECASE))
                    
                    # If all key words from TOB are present in variation, it's a match
                    if tob_words and var_words and tob_words.issubset(var_words):
                        return True
                    
                    return False
                
                # Filter to only actual variations (additional_premium > 0) for recommendation logic
                # Default values (additional_premium = 0 or null) will be included but not recommended
                actual_variations_for_recommendation = [
                    v for v in all_variations 
                    if v.additional_premium is not None and v.additional_premium > 0.0
                ]
                
                # First, check if there's a better match in actual variations (for text-based comparisons)
                # Use LLM for accurate text-based comparison
                # Only match default if no better match exists in actual variations
                has_better_match_in_variations = False
                if tob_numeric_value is None and actual_variations_for_recommendation:
                    # Use LLM to check if any actual variation matches better than default
                    try:
                        variations_dict_for_llm = [
                            {
                                "benefit_name": v.benefit_name,
                                "benefit_description": v.benefit_description,
                                "note": v.note,
                                "limit_value": v.limit_value,
                                "additional_premium": v.additional_premium,
                                "plan_coverage_id": v.plan_coverage_id,
                                "benefit_id": v.benefit_id
                            }
                            for v in actual_variations_for_recommendation
                        ]
                        
                        llm_result = llm_comparison_service.compare_benefit_with_variations(
                            benefit_name=benefit_name,
                            benefit_pointer_value=str(benefit_value),
                            variations=variations_dict_for_llm
                        )
                        
                        # If LLM found a best match, there's a better match than default
                        if llm_result.get("best_match"):
                            has_better_match_in_variations = True
                    except Exception as e:
                        endpoint_logger.warning(f"LLM comparison failed for {benefit_name}, falling back to text matching: {e}")
                        # Fallback to text matching
                        for var in actual_variations_for_recommendation:
                            var_desc = var.benefit_description or var.benefit_name or ""
                            if text_matches_variation(str(benefit_value), var_desc):
                                has_better_match_in_variations = True
                                break
                
                # Check if TOB matches default plan value (additional_premium = 0 or null)
                # Only match default if no better match exists in actual variations
                default_plan_variations = [
                    v for v in all_variations 
                    if (v.additional_premium is None or v.additional_premium == 0.0)
                ]
                
                # NEW COMPARISON LOGIC: Follow user requirements exactly
                # 1. Extract numeric values from strings (with currency detection)
                # 2. Convert currencies when comparing (USD <-> AED)
                # 3. Only return default if TOB matches default (after currency conversion)
                # 4. Otherwise, always find next greater variation (even if TOB < default)
                # 5. For string-only comparisons, use LLM
                
                tob_matches_default = False
                default_numeric_value = None
                default_currency = None
                
                # Get default variation value
                if default_plan_variations:
                    default_var = default_plan_variations[0]
                    desc = default_var.benefit_description or default_var.benefit_name or ""
                    default_numeric_value = _extract_numeric_value(desc)
                    default_currency = _detect_currency(desc)
                
                # Compare TOB with default
                if tob_numeric_value is not None and default_numeric_value is not None:
                    # Smart currency matching: Use TOB currency that matches default currency if available
                    tob_amount_converted = tob_numeric_value
                    if default_currency and tob_currencies:
                        # If TOB has the same currency as default, use it directly
                        if default_currency in tob_currencies:
                            tob_amount_converted = tob_currencies[default_currency]
                        else:
                            # TOB doesn't have default currency, convert from available TOB currency
                            primary_tob_currency = tob_currency or (list(tob_currencies.keys())[0] if tob_currencies else None)
                            if primary_tob_currency and primary_tob_currency in tob_currencies:
                                tob_amount_converted = _convert_currency(
                                    tob_currencies[primary_tob_currency], 
                                    primary_tob_currency, 
                                    default_currency
                                )
                    elif tob_currency and default_currency and tob_currency != default_currency:
                        # Fallback: convert if currencies don't match
                        tob_amount_converted = _convert_currency(tob_numeric_value, tob_currency, default_currency)
                    
                    # Check if TOB matches default exactly (within small tolerance)
                    # Don't set tob_matches_default = True if default >= TOB - we still need to check for smaller variations
                    # Only set it if exact match - then we'll check if it's the best match after searching all variations
                    if abs(default_numeric_value - tob_amount_converted) < 0.01:
                        tob_matches_default = True
                    # Don't set tob_matches_default = True for default >= TOB - search all variations first
                elif tob_numeric_value is None:
                    # For text-based comparisons, use LLM
                    if default_plan_variations and not has_better_match_in_variations:
                        try:
                            default_variations_dict = [
                                {
                                    "benefit_name": default_var.benefit_name,
                                    "benefit_description": default_var.benefit_description,
                                    "note": default_var.note,
                                    "limit_value": default_var.limit_value,
                                    "additional_premium": default_var.additional_premium,
                                    "plan_coverage_id": default_var.plan_coverage_id,
                                    "benefit_id": default_var.benefit_id
                                }
                                for default_var in default_plan_variations
                            ]
                            
                            llm_result_default = llm_comparison_service.compare_benefit_with_variations(
                                benefit_name=benefit_name,
                                benefit_pointer_value=str(benefit_value),
                                variations=default_variations_dict
                            )
                            
                            if llm_result_default.get("best_match") and llm_result_default.get("meets_requirement", False):
                                tob_matches_default = True
                        except Exception as e:
                            endpoint_logger.warning(f"LLM comparison failed for default check of {benefit_name}, falling back to text matching: {e}")
                            if default_plan_variations:
                                desc = default_plan_variations[0].benefit_description or default_plan_variations[0].benefit_name or ""
                                if text_matches_default(str(benefit_value), desc):
                                    tob_matches_default = True
                
                # Always search ALL variations (including default) to find the best match
                # Priority: 1) Exact match, 2) Smallest >= TOB, 3) Default (only if no variations >= TOB)
                # Don't return default immediately even if it matches - check for smaller variations first
                if tob_numeric_value is not None:
                    # Extract and convert all variation values from ALL variations
                    variations_with_values = []
                    for v in all_variations:
                        desc = v.benefit_description or v.benefit_name or ""
                        var_numeric = _extract_numeric_value(desc)
                        if var_numeric is not None:
                            var_curr = _detect_currency(desc)
                            # Smart currency matching: Use TOB currency that matches variation currency if available
                            tob_for_comparison = tob_numeric_value
                            if var_curr and tob_currencies:
                                # If TOB has the same currency as variation, use it directly
                                if var_curr in tob_currencies:
                                    tob_for_comparison = tob_currencies[var_curr]
                                else:
                                    # TOB doesn't have variation currency, convert from available TOB currency
                                    primary_tob_currency = tob_currency or (list(tob_currencies.keys())[0] if tob_currencies else None)
                                    if primary_tob_currency and primary_tob_currency in tob_currencies:
                                        tob_for_comparison = _convert_currency(
                                            tob_currencies[primary_tob_currency],
                                            primary_tob_currency,
                                            var_curr
                                        )
                            elif tob_currency and var_curr and tob_currency != var_curr:
                                # Fallback: convert if currencies don't match
                                tob_for_comparison = _convert_currency(tob_numeric_value, tob_currency, var_curr)

                            # Find all variations >= TOB value (including default if it's >= TOB)
                            if var_numeric >= tob_for_comparison:
                                variations_with_values.append((v, var_numeric))

                    # Sort by value and find best match: exact match first, then smallest >= TOB value
                    best_variation = None
                    exact_match_variation = None

                    if variations_with_values:
                        variations_with_values.sort(key=lambda x: x[1])

                        # First, check for exact match (within small tolerance) - Requirement 1
                        for v, var_numeric in variations_with_values:
                            if abs(var_numeric - tob_for_comparison) < 0.01 and exact_match_variation is None:
                                exact_match_variation = v
                                break

                        # If no exact match, get smallest >= TOB value - Requirement 2
                        if exact_match_variation:
                            best_variation = exact_match_variation
                        else:
                            best_variation = variations_with_values[0][0]

                        # Check if best variation is the default - if so, ensure we don't add other recommendations
                        if best_variation and (best_variation.additional_premium is None or best_variation.additional_premium == 0.0):
                            # Best match is the default - it already meets/exceeds requirement
                            tob_matches_default = True
                            numeric_match_found_early = True
                            meets_requirement_early = True
                            comparison_reason_early = f"Default variation ({best_variation.benefit_description or best_variation.benefit_name}) is the smallest value that meets/exceeds TOB ({tob_for_comparison:,.0f})"
                            # Clear any prior ai_recommended flags so only default is returned
                            all_variations = [
                                VariationBenefitResponse(
                                    plan_coverage_id=v.plan_coverage_id,
                                    benefit_id=v.benefit_id,
                                    benefit_name=v.benefit_name,
                                    benefit_description=v.benefit_description,
                                    category_name=v.category_name,
                                    is_covered=v.is_covered,
                                    note=v.note,
                                    sequence=v.sequence,
                                    limit_value=v.limit_value,
                                    additional_premium=v.additional_premium,
                                    ai_recommended=False
                                )
                                for v in all_variations
                            ]

                        # Mark as recommended ONLY if it's an actual variation (additional_premium > 0)
                        # Default values (additional_premium = 0) should NOT be marked as recommended
                        should_recommend = best_variation.additional_premium is not None and best_variation.additional_premium > 0.0

                        for i, var in enumerate(all_variations):
                            if (var.plan_coverage_id == best_variation.plan_coverage_id and
                                var.benefit_id == best_variation.benefit_id):
                                all_variations[i] = VariationBenefitResponse(
                                    plan_coverage_id=var.plan_coverage_id,
                                    benefit_id=var.benefit_id,
                                    benefit_name=var.benefit_name,
                                    benefit_description=var.benefit_description,
                                    category_name=var.category_name,
                                    is_covered=var.is_covered,
                                    note=var.note,
                                    sequence=var.sequence,
                                    limit_value=var.limit_value,
                                    additional_premium=var.additional_premium,
                                    ai_recommended=should_recommend
                                )
                                break

                        # Record early match so later logic skips further comparisons
                        numeric_match_found_early = True
                        if exact_match_variation:
                            comparison_reason_early = f"Found exact matching variation ({best_variation.benefit_description or best_variation.benefit_name}) for TOB requirement ({tob_amount_converted:,.0f})"
                        else:
                            comparison_reason_early = f"Found next higher variation ({best_variation.benefit_description or best_variation.benefit_name}) >= TOB requirement ({tob_amount_converted:,.0f})"
                        meets_requirement_early = True
                    else:
                        # Requirement 3: All variations < TOB - return default if available
                        if default_plan_variations:
                            numeric_match_found_early = True
                            comparison_reason_early = f"All variations are less than TOB requirement ({tob_amount_converted:,.0f}). Returning default variation."
                            meets_requirement_early = True
                            # Default will be included in matched_variations_list later
                else:
                    # Text-based: use LLM to find best match
                        try:
                            variations_dict_for_llm = [
                                {
                                    "benefit_name": v.benefit_name,
                                    "benefit_description": v.benefit_description,
                                    "note": v.note,
                                    "limit_value": v.limit_value,
                                    "additional_premium": v.additional_premium,
                                    "plan_coverage_id": v.plan_coverage_id,
                                    "benefit_id": v.benefit_id
                                }
                                for v in actual_variations_for_recommendation
                            ]
                            
                            llm_result = llm_comparison_service.compare_benefit_with_variations(
                                benefit_name=benefit_name,
                                benefit_pointer_value=str(benefit_value),
                                variations=variations_dict_for_llm
                            )
                            
                            best_match_dict = llm_result.get("best_match")
                            if best_match_dict:
                                best_match_plan_coverage_id = best_match_dict.get("plan_coverage_id")
                                best_match_benefit_id = best_match_dict.get("benefit_id")
                                
                                for i, var in enumerate(all_variations):
                                    if (var.plan_coverage_id == best_match_plan_coverage_id and 
                                        var.benefit_id == best_match_benefit_id):
                                        # Only mark as recommended if it's an actual variation (additional_premium > 0)
                                        should_recommend = var.additional_premium is not None and var.additional_premium > 0.0
                                        all_variations[i] = VariationBenefitResponse(
                                            plan_coverage_id=var.plan_coverage_id,
                                            benefit_id=var.benefit_id,
                                            benefit_name=var.benefit_name,
                                            benefit_description=var.benefit_description,
                                            category_name=var.category_name,
                                            is_covered=var.is_covered,
                                            note=var.note,
                                            sequence=var.sequence,
                                            limit_value=var.limit_value,
                                            additional_premium=var.additional_premium,
                                            ai_recommended=should_recommend
                                        )
                                        break
                        except Exception as e:
                            endpoint_logger.warning(f"LLM comparison failed for {benefit_name}, falling back to text matching: {e}")
                            # Fallback to text matching
                            for v in actual_variations_for_recommendation:
                                var_desc = v.benefit_description or v.benefit_name or ""
                                if text_matches_variation(str(benefit_value), var_desc):
                                    # Only mark as recommended if it's an actual variation (additional_premium > 0)
                                    should_recommend = v.additional_premium is not None and v.additional_premium > 0.0
                                    for i, var in enumerate(all_variations):
                                        if (var.plan_coverage_id == v.plan_coverage_id and 
                                            var.benefit_id == v.benefit_id):
                                            all_variations[i] = VariationBenefitResponse(
                                                plan_coverage_id=var.plan_coverage_id,
                                                benefit_id=var.benefit_id,
                                                benefit_name=var.benefit_name,
                                                benefit_description=var.benefit_description,
                                                category_name=var.category_name,
                                                is_covered=var.is_covered,
                                                note=var.note,
                                                sequence=var.sequence,
                                                limit_value=var.limit_value,
                                                additional_premium=var.additional_premium,
                                                ai_recommended=should_recommend
                                            )
                                            break
                                    break
            
            else:
                # For other variation categories, query HealthInsurancePlanBenefit directly
                # (same pattern as Annual Limit and get_plan_variations)
                # This ensures we get all variations stored in HealthInsurancePlanBenefit table
                # IMPORTANT: Use the same query as PlanVariationService.get_plan_variations to get ALL variations
                variation_query = text("""
                    SELECT 
                        a.ID AS AddOnID,
                        b.HealthInsurancePlanID,
                        a.Name AS BenefitName,
                        b.Description AS BenefitDescription,
                        a.CategoryID,
                        c.VariationCategoryName,
                        b.AdditionalPremium,
                        b.IsPercentage,
                        b.IsReduction,
                        b.ID AS PlanBenefitID
                    FROM dbo.HealthInsurancePlanBenefit b
                    JOIN dbo.AddOns a ON b.AddOnsID = a.ID
                    JOIN dbo.VariationBenefitCategory c ON a.CategoryID = c.ID
                    WHERE b.HealthInsurancePlanID = :plan_id
                      AND a.CategoryID = :variation_category_id
                      AND a.IsArchived = 0
                      AND c.IsVariation = 1
                      AND a.IsObsolete = 0
                      AND b.IsAvailable = 1
                    ORDER BY b.AdditionalPremium, a.Name, b.ID
                """)
                
                variation_result = sql_server_db.execute(variation_query, {
                    "plan_id": plan_id,
                    "variation_category_id": variation_category_id
                })
                
                # Initialize empty list - we'll add result even if no variations found
                all_variations = []
                
                # Debug: Log all variations fetched from database
                if variation_category_id == 10:  # Optical category
                    print(f"DEBUG: [OPTICAL VARIATIONS DB] Fetching variations from HealthInsurancePlanBenefit for plan_id={plan_id}, category_id={variation_category_id}")
                
                variations_from_benefit_count = 0
                for row in variation_result:
                    addon_id = row[0]
                    plan_id_db = row[1]
                    name = row[2]
                    description = row[3]
                    category_id = row[4]
                    var_cat_name = row[5]
                    additional_premium = row[6] if row[6] is not None else None
                    is_percentage = bool(row[7]) if row[7] is not None else None
                    is_reduction = bool(row[8]) if row[8] is not None else None
                    plan_benefit_id = row[9]
                    
                    # Debug: Log Optical variations
                    if variation_category_id == 10:  # Optical category
                        print(f"DEBUG: [OPTICAL VARIATIONS DB] Found variation from HealthInsurancePlanBenefit: ID={addon_id}, Name='{name}', Description='{description}', Premium={additional_premium}")
                        variations_from_benefit_count += 1
                    
                    # Extract numeric value from description for display
                    variation_limit_value = _extract_numeric_value(description)
                    if variation_limit_value is None:
                        variation_limit_value = _extract_numeric_value(name)
                    
                    # Create variation with ai_recommended=False initially
                    all_variations.append(
                        VariationBenefitResponse(
                            plan_coverage_id=plan_benefit_id,
                            benefit_id=addon_id,
                            benefit_name=name,
                            benefit_description=description,
                            category_name=var_cat_name,
                            is_covered=True,
                            note=None,
                            sequence=0,
                            limit_value=variation_limit_value,
                            additional_premium=additional_premium,
                            ai_recommended=False
                        )
                    )
                
                # ALSO check HealthInsurancePlanCoverage for variations (some variations like "Remove" might be stored there)
                # This is especially important for Optical category which might have "Remove Optical Benefit" in Coverage table
                # Always check Coverage table and merge results, not just when all_variations is empty
                variation_details = PlanVariationService.get_variation_details_for_plan(
                    sql_server_db, plan_id, variation_category_id
                )
                
                if variation_details:
                    benefits = variation_details.get("benefits", [])
                    
                    # Track which variations we already have from HealthInsurancePlanBenefit to avoid duplicates
                    # Use benefit_name + benefit_description as key since IDs might differ between tables
                    existing_variation_keys = set()
                    for v in all_variations:
                        # Create a unique key from name and description
                        key = (
                            (v.benefit_name or "").lower().strip(),
                            (v.benefit_description or "").lower().strip()
                        )
                        existing_variation_keys.add(key)
                    
                    for benefit in benefits:
                        benefit_desc = benefit.get("benefit_description") or benefit.get("benefit_name") or ""
                        benefit_note = benefit.get("note") or ""
                        benefit_name = benefit.get("benefit_name") or ""
                        
                        # Check if this variation already exists (avoid duplicates by name+description)
                        variation_key = (
                            (benefit_name or "").lower().strip(),
                            (benefit_desc or "").lower().strip()
                        )
                        if variation_key in existing_variation_keys:
                            print(f"DEBUG: [OPTICAL VARIATIONS DB] Skipping duplicate variation from Coverage: '{benefit_name}' - '{benefit_desc}'")
                            continue
                        
                        # Extract numeric value for display
                        variation_value = _extract_numeric_value(benefit_desc)
                        if variation_value is None:
                            variation_value = _extract_numeric_value(benefit_note)
                        
                        # Use plan_benefit_id if available (from HealthInsurancePlanBenefit), otherwise plan_coverage_id
                        plan_coverage_id = benefit.get("plan_benefit_id") or benefit.get("plan_coverage_id", 0)
                        benefit_id_from_coverage = benefit.get("benefit_id", 0)
                        
                        # Create variation with ai_recommended=False initially
                        print(f"DEBUG: [OPTICAL VARIATIONS DB] Adding variation from Coverage table: '{benefit_name}' - '{benefit_desc}'")
                        all_variations.append(
                            VariationBenefitResponse(
                                plan_coverage_id=plan_coverage_id,
                                benefit_id=benefit_id_from_coverage,
                                benefit_name=benefit_name,
                                benefit_description=benefit.get("benefit_description"),
                                category_name=benefit.get("category_name"),
                                is_covered=benefit.get("is_covered", True),
                                note=benefit.get("note"),
                                sequence=benefit.get("sequence", 0),
                                limit_value=variation_value or benefit.get("limit_value"),
                                additional_premium=benefit.get("additional_premium"),
                                ai_recommended=False
                            )
                        )
                
                # Debug: Log summary of variations fetched
                if variation_category_id == 10:  # Optical category
                    print(f"DEBUG: [OPTICAL VARIATIONS DB] Total variations from HealthInsurancePlanBenefit: {variations_from_benefit_count}")
                    print(f"DEBUG: [OPTICAL VARIATIONS DB] Total variations after merging with Coverage: {len(all_variations)}")
                    for idx, v in enumerate(all_variations):
                        print(f"DEBUG: [OPTICAL VARIATIONS DB] Variation {idx+1}: Name='{v.benefit_name}', Description='{v.benefit_description}'")
                
                # Sort by limit_value ascending, then by additional_premium ascending
                # Default plan values (additional_premium = 0 or null) should come first
                all_variations.sort(key=lambda x: (
                    x.limit_value if x.limit_value is not None else float('inf'),
                    x.additional_premium if x.additional_premium is not None else 0.0
                ))
                
                # Initialize flags to track if match was found early (for use in later comparison logic)
                numeric_match_found_early = False
                comparison_reason_early = ""
                meets_requirement_early = False
                
                # EARLY CHECK: If TOB indicates exclusion (not covered, remove, etc.), handle it immediately
                # This should happen BEFORE any other comparison logic
                # IMPORTANT: When benefit_value is None/null, treat it as "nil" (exclusion)
                if benefit_value is None:
                    tob_lower_early = "nil"  # Treat None/null as nil/not provided
                else:
                    tob_lower_early = str(benefit_value).lower()
                exclusion_phrases_early = ["not covered", "excluded", "remove", "nil", "no benefit", "no benefits"]
                tob_indicates_exclusion_early = any(phrase in tob_lower_early for phrase in exclusion_phrases_early)
                
                if tob_indicates_exclusion_early:
                    endpoint_logger.info(f"[EARLY EXCLUSION CHECK] TOB indicates exclusion: '{benefit_value}', checking {len(all_variations)} variations")
                    print(f"DEBUG: [EARLY EXCLUSION] TOB indicates exclusion: '{benefit_value}' (tob_lower_early='{tob_lower_early}')")
                    
                    # SEMANTIC MATCHING: When TOB indicates ANY exclusion (nil, not covered, excluded, remove),
                    # match ANY variation that indicates ANY exclusion (not just the same phrase)
                    # Examples: 
                    # - TOB="nil" can match variation="Nil" or variation="Not Covered" or variation="Removed"
                    # - TOB="not covered" can match variation="Nil" or variation="Not Covered" or variation="Removed"
                    
                    exclusion_variations_early = []
                    exclusion_variations_with_exact_match = []
                    
                    for v in all_variations:
                        var_desc_lower = (v.benefit_description or "").lower().strip()
                        var_name_lower = (v.benefit_name or "").lower().strip()
                        
                        # Check if variation indicates any exclusion (semantically equivalent)
                        var_indicates_exclusion = any(phrase in var_desc_lower or phrase in var_name_lower for phrase in exclusion_phrases_early)
                        
                        if var_indicates_exclusion:
                            exclusion_variations_early.append(v)
                            
                            # Check if this variation has any exact phrase match with TOB
                            tob_found_exact_match = any(phrase in tob_lower_early for phrase in exclusion_phrases_early)
                            if tob_found_exact_match:
                                # Check if the exact phrase also appears in variation
                                for phrase in exclusion_phrases_early:
                                    if phrase in tob_lower_early and phrase in (var_desc_lower + "|" + var_name_lower):
                                        exclusion_variations_with_exact_match.append(v)
                                        print(f"DEBUG: [EARLY EXCLUSION] Found exact match for phrase '{phrase}': variation='{v.benefit_name}' - '{v.benefit_description}'")
                                        break
                    
                    # Select best match: prioritize exact matches, then any exclusion match
                    exclusion_variation_early = None
                    if exclusion_variations_with_exact_match:
                        # Prefer exact matches at position 0
                        exclusion_variation_early = exclusion_variations_with_exact_match[0]
                        endpoint_logger.info(f"[EARLY EXCLUSION] Selected EXACT match: '{exclusion_variation_early.benefit_name}' - '{exclusion_variation_early.benefit_description}'")
                        print(f"DEBUG: [EARLY EXCLUSION] Selected EXACT match: '{exclusion_variation_early.benefit_name}' - '{exclusion_variation_early.benefit_description}'")
                    elif exclusion_variations_early:
                        # Use first exclusion match (semantic match)
                        exclusion_variation_early = exclusion_variations_early[0]
                        endpoint_logger.info(f"[EARLY EXCLUSION] Selected SEMANTIC match: '{exclusion_variation_early.benefit_name}' - '{exclusion_variation_early.benefit_description}'")
                        print(f"DEBUG: [EARLY EXCLUSION] Selected SEMANTIC match: '{exclusion_variation_early.benefit_name}' - '{exclusion_variation_early.benefit_description}' (Total exclusion variations: {len(exclusion_variations_early)})")
                    
                    # If we found an exclusion match, mark it and skip other comparison logic
                    if exclusion_variation_early:
                        # Only mark as recommended if additional_premium > 0 (not default/base variation)
                        should_recommend_exclusion = (exclusion_variation_early.additional_premium is not None and 
                                                      exclusion_variation_early.additional_premium > 0.0)
                        
                        for i, var in enumerate(all_variations):
                            if (var.plan_coverage_id == exclusion_variation_early.plan_coverage_id and 
                                var.benefit_id == exclusion_variation_early.benefit_id):
                                all_variations[i] = VariationBenefitResponse(
                                    plan_coverage_id=var.plan_coverage_id,
                                    benefit_id=var.benefit_id,
                                    benefit_name=var.benefit_name,
                                    benefit_description=var.benefit_description,
                                    category_name=var.category_name,
                                    is_covered=var.is_covered,
                                    note=var.note,
                                    sequence=var.sequence,
                                    limit_value=var.limit_value,
                                    additional_premium=var.additional_premium,
                                    ai_recommended=should_recommend_exclusion  # Mark as recommended only if premium > 0
                                )
                                break
                        # Set flags to skip other comparison logic
                        numeric_match_found_early = True
                        meets_requirement_early = True
                        comparison_reason_early = f"TOB indicates exclusion ({benefit_value}) - matched variation: {exclusion_variation_early.benefit_name}"
                        endpoint_logger.info(f"[EARLY EXCLUSION] Set early match flags - variation: '{exclusion_variation_early.benefit_name}' - '{exclusion_variation_early.benefit_description}', will skip other comparison logic")
                        
                        # Store the early exclusion variation for later use (use a unique key to avoid scope issues)
                        # Store in a way that's accessible in response building
                        early_exclusion_variation_stored = {
                            'plan_coverage_id': exclusion_variation_early.plan_coverage_id,
                            'benefit_id': exclusion_variation_early.benefit_id,
                            'benefit_name': exclusion_variation_early.benefit_name,
                            'benefit_description': exclusion_variation_early.benefit_description
                        }
                        # Also store the actual variation object reference if possible
                        early_exclusion_variation_object = exclusion_variation_early
                
                # Extract numeric value from TOB first (needed for numeric matching before full coverage check)
                tob_numeric_value_for_matching = _extract_numeric_value_from_benefit_pointer(benefit_value)
                
                # Check if TOB indicates full coverage (100% covered, fully covered, paid in full, etc.)
                # If so, filter out all variations with co-payments and only keep Nil/default variations
                # IMPORTANT: Exclude "not covered" and other exclusion phrases from matching "covered"
                tob_value_lower = str(benefit_value).lower() if benefit_value else ""
                exclusion_phrases_for_full_coverage_check = ["not covered", "excluded", "remove", "not", "no benefit", "no benefits"]
                tob_indicates_exclusion_for_full_coverage = any(phrase in tob_value_lower for phrase in exclusion_phrases_for_full_coverage_check)
                
                full_coverage_indicators = [
                    "100% covered",
                    "fully covered",
                    "paid in full",
                    "covered in full",
                    "100% paid",
                    "fully paid",
                    "100%",
                    "in full"
                ]
                
                # Only check for full coverage if TOB doesn't indicate exclusion
                # Also check for "covered" separately, but only if it's not part of "not covered"
                tob_indicates_full_coverage = False
                if not tob_indicates_exclusion_for_full_coverage:
                    tob_indicates_full_coverage = any(indicator in tob_value_lower for indicator in full_coverage_indicators)
                    # Check for "covered" separately, but make sure it's not "not covered"
                    if "covered" in tob_value_lower and "not covered" not in tob_value_lower:
                        tob_indicates_full_coverage = True
                
                # If TOB includes a currency amount (e.g., "Covered up to $ 2,750"),
                # treat it as a limit-based comparison rather than "full coverage".
                tob_currency_for_full_coverage = _detect_currency(str(benefit_value))
                if tob_indicates_full_coverage and tob_currency_for_full_coverage and tob_numeric_value is not None:
                    tob_indicates_full_coverage = False
                    print(f"DEBUG: TOB has currency amount ({tob_currency_for_full_coverage}); skipping full-coverage filtering.")
                
                # If TOB includes a currency amount (e.g., "Covered up to $ 2,750"),
                # treat it as a limit-based comparison rather than "full coverage".
                tob_currency_for_full_coverage = _detect_currency(str(benefit_value))
                if tob_indicates_full_coverage and tob_currency_for_full_coverage and tob_numeric_value_for_matching is not None:
                    tob_indicates_full_coverage = False
                    print(f"DEBUG: TOB has currency amount ({tob_currency_for_full_coverage}); skipping full-coverage filtering.")

                # If TOB includes any positive numeric requirement (amount, visits, sessions),
                # treat it as a limit-based comparison rather than "full coverage".
                if tob_indicates_full_coverage and tob_numeric_value_for_matching is not None and tob_numeric_value_for_matching > 0:
                    tob_indicates_full_coverage = False
                    print(f"DEBUG: TOB has numeric requirement ({tob_numeric_value_for_matching}); skipping full-coverage filtering.")
                
                # If TOB indicates full coverage AND has a numeric value (e.g., "paid in full up to 30 visits"),
                # prioritize matching the numeric value over full coverage matching
                numeric_match_found = False
                numeric_match_variation = None
                if tob_indicates_full_coverage and tob_numeric_value_for_matching is not None and tob_numeric_value_for_matching > 0:
                    # TOB has both "paid in full" and a numeric value - try to match numeric value first
                    # Look for variations that match the numeric value (e.g., "30 sessions" for "30 visits")
                    print(f"DEBUG: Checking for numeric match. TOB numeric value: {tob_numeric_value_for_matching}, all_variations count: {len(all_variations)}")
                    for var in all_variations:
                        var_desc = var.benefit_description or var.benefit_name or ""
                        var_numeric = _extract_numeric_value(var_desc)
                        print(f"DEBUG: Variation '{var.benefit_name}' - '{var_desc}' -> extracted numeric: {var_numeric}")
                        if var_numeric is not None and abs(var_numeric - tob_numeric_value_for_matching) < 0.01:
                            # Found a variation that matches the numeric value
                            print(f"DEBUG: Found numeric match! Variation: {var.benefit_name} ({var_desc}) matches TOB value {tob_numeric_value_for_matching}")
                            numeric_match_found = True
                            numeric_match_found_early = True
                            numeric_match_variation = var
                            # Mark this variation as recommended
                            for i, v in enumerate(all_variations):
                                if (v.plan_coverage_id == var.plan_coverage_id and 
                                    v.benefit_id == var.benefit_id):
                                    all_variations[i] = VariationBenefitResponse(
                                        plan_coverage_id=v.plan_coverage_id,
                                        benefit_id=v.benefit_id,
                                        benefit_name=v.benefit_name,
                                        benefit_description=v.benefit_description,
                                        category_name=v.category_name,
                                        is_covered=v.is_covered,
                                        note=v.note,
                                        sequence=v.sequence,
                                        limit_value=v.limit_value,
                                        additional_premium=v.additional_premium,
                                        ai_recommended=(v.additional_premium is not None and v.additional_premium > 0.0)
                                    )
                                    break
                            # Reset flag to skip full coverage filtering - let normal recommendation logic handle it
                            tob_indicates_full_coverage = False
                            # Set comparison reason and meets_requirement for early numeric match
                            # These will be used later in the comparison logic
                            comparison_reason_early = f"TOB indicates full coverage with {tob_numeric_value_for_matching:,.0f} limit - matched variation: {var.benefit_name}"
                            meets_requirement_early = True
                            break
                    if not numeric_match_found:
                        print(f"DEBUG: No numeric match found. Checked {len(all_variations)} variations.")
                
                # If TOB indicates full coverage (and no numeric match was found), filter to only full coverage or Nil/default variations
                if tob_indicates_full_coverage:
                    # First, check if there's a variation that explicitly matches "fully covered" or "100% covered"
                    full_coverage_variations = []
                    for v in all_variations:
                        desc_lower = (v.benefit_description or "").lower()
                        name_lower = (v.benefit_name or "").lower()
                        # Check if variation explicitly says fully covered
                        if any(indicator in desc_lower or indicator in name_lower 
                               for indicator in ["100% covered", "fully covered", "paid in full", "covered in full", "100% paid", "fully paid"]):
                            full_coverage_variations.append(v)
                    
                    if full_coverage_variations:
                        # If we found variations that explicitly match full coverage, use those
                        all_variations = full_coverage_variations
                    else:
                        # If no explicit full coverage variation, check for "Nil" variation
                        nil_variations = [
                            v for v in all_variations
                            if (v.benefit_description or "").lower().strip() == "nil" or
                               (v.benefit_name or "").lower().strip() == "nil"
                        ]
                        
                        # If Nil variation exists, only return that
                        if nil_variations:
                            all_variations = nil_variations
                        else:
                            # If no explicit Nil, filter to only default variations (additional_premium = 0 or null)
                            all_variations = [
                                v for v in all_variations
                                if v.additional_premium is None or v.additional_premium == 0.0
                            ]
                            # If we have default variations, take the first one (should be Nil)
                            if all_variations:
                                all_variations = [all_variations[0]]
                
                # Helper function to check if text-based TOB matches default variation semantically
                def text_matches_default(tob_text: str, default_text: str) -> bool:
                    """Check if TOB text semantically matches default variation text"""
                    tob_lower = (tob_text or "").lower()
                    default_lower = (default_text or "").lower()
                    
                    # Key phrases that indicate full coverage up to annual limit
                    full_coverage_phrases = [
                        "covered as part of normal benefits",
                        "same as any general condition",
                        "up to the benefit limit",
                        "up to annual limit",
                        "in full",
                        "paid in full",
                        "covered",
                        "100%"
                    ]
                    
                    # Check if both contain full coverage indicators
                    tob_has_full_coverage = any(phrase in tob_lower for phrase in full_coverage_phrases)
                    default_has_full_coverage = any(phrase in default_lower for phrase in full_coverage_phrases)
                    
                    # If both indicate full coverage, they match
                    if tob_has_full_coverage and default_has_full_coverage:
                        # Exclude if either explicitly says "not covered"
                        if "not covered" not in tob_lower and "not covered" not in default_lower:
                            return True
                    
                    # Also check for exact or near-exact matches
                    if tob_lower.strip() == default_lower.strip():
                        return True
                    
                    # Check if both are "nil", "not covered", or similar exclusions
                    exclusion_phrases = ["nil", "not covered", "excluded", "n/a", "na", "no benefit", "no benefits"]
                    tob_is_excluded = any(phrase in tob_lower for phrase in exclusion_phrases)
                    default_is_excluded = any(phrase in default_lower for phrase in exclusion_phrases)
                    if tob_is_excluded and default_is_excluded:
                        return True
                    
                    return False
                
                # Helper function to check if TOB text matches a variation (for finding better matches)
                def text_matches_variation(tob_text: str, var_text: str) -> bool:
                    """Check if TOB text matches a variation text (more lenient than default matching)
                    Now checks benefit_description (var_text) instead of benefit_name"""
                    tob_lower = (tob_text or "").lower().strip()
                    var_lower = (var_text or "").lower().strip()
                    
                    # Check for exact word match first (handles "nil" matching "Nil", "private" matching "Private")
                    # Split by common delimiters to check if entire words match
                    tob_words_split = re.split(r'[\s,;/\-]+', tob_lower)
                    var_words_split = re.split(r'[\s,;/\-]+', var_lower)
                    # Remove empty strings
                    tob_words_split = [w for w in tob_words_split if w]
                    var_words_split = [w for w in var_words_split if w]
                    
                    # If TOB is a single simple word (like "nil", "private", "covered"), match exact words in variation
                    if len(tob_words_split) == 1:
                        tob_word = tob_words_split[0]
                        # Match if TOB word is the entire variation or one of the words in variation
                        if var_lower == tob_word or tob_word in var_words_split:
                            return True
                    
                    # Check for "not covered" matching first
                    exclusion_phrases_tob = ["not covered", "excluded", "remove", "nil", "n/a", "na"]
                    exclusion_phrases_var = ["not covered", "excluded", "remove", "nil", "n/a", "na"]
                    
                    tob_indicates_exclusion = any(phrase in tob_lower for phrase in exclusion_phrases_tob)
                    var_indicates_exclusion = any(phrase in var_lower for phrase in exclusion_phrases_var)
                    
                    # If both TOB and variation indicate exclusion, it's a match
                    if tob_indicates_exclusion and var_indicates_exclusion:
                        return True
                    
                    # If TOB indicates exclusion but variation doesn't, it's not a match
                    if tob_indicates_exclusion and not var_indicates_exclusion:
                        return False
                    
                    # If variation indicates exclusion but TOB doesn't, it's not a match
                    if var_indicates_exclusion and not tob_indicates_exclusion:
                        return False
                    
                    # Exact match
                    if tob_lower == var_lower:
                        return True
                    
                    # Normalize common variations
                    tob_normalized = tob_lower.replace("u.s.", "usa").replace("u.s.a.", "usa").replace("excluding", "excl").replace(".", "").replace("coverage", "").strip()
                    var_normalized = var_lower.replace("u.s.", "usa").replace("u.s.a.", "usa").replace("excluding", "excl").replace(".", "").replace("coverage", "").strip()
                    
                    if tob_normalized == var_normalized:
                        return True
                    
                    # Check if key words match (for "Area of Coverage" type comparisons)
                    # Extract key location words
                    tob_words = set(re.findall(r'\b(worldwide|excluding|usa|u\.s\.|canada|uae|gcc|sea|isc|regional|ac)\b', tob_normalized, re.IGNORECASE))
                    var_words = set(re.findall(r'\b(worldwide|excluding|usa|u\.s\.|canada|uae|gcc|sea|isc|regional|ac)\b', var_normalized, re.IGNORECASE))
                    
                    # If all key words from TOB are present in variation, it's a match
                    if tob_words and var_words and tob_words.issubset(var_words):
                        return True
                    
                    return False
                
                # Filter to only actual variations (additional_premium > 0) for recommendation logic
                # Default values (additional_premium = 0 or null) will be included but not recommended
                actual_variations_for_recommendation = [
                    v for v in all_variations 
                    if v.additional_premium is not None and v.additional_premium > 0.0
                ]
                
                # First, check if there's a better match in actual variations (for text-based comparisons)
                # Use LLM for accurate text-based comparison
                # Only match default if no better match exists in actual variations
                has_better_match_in_variations = False
                if tob_numeric_value is None and actual_variations_for_recommendation:
                    # Use LLM to check if any actual variation matches better than default
                    try:
                        variations_dict_for_llm = [
                            {
                                "benefit_name": v.benefit_name,
                                "benefit_description": v.benefit_description,
                                "note": v.note,
                                "limit_value": v.limit_value,
                                "additional_premium": v.additional_premium,
                                "plan_coverage_id": v.plan_coverage_id,
                                "benefit_id": v.benefit_id
                            }
                            for v in actual_variations_for_recommendation
                        ]
                        
                        llm_result = llm_comparison_service.compare_benefit_with_variations(
                            benefit_name=benefit_name,
                            benefit_pointer_value=str(benefit_value),
                            variations=variations_dict_for_llm
                        )
                        
                        # If LLM found a best match, there's a better match than default
                        if llm_result.get("best_match"):
                            has_better_match_in_variations = True
                    except Exception as e:
                        endpoint_logger.warning(f"LLM comparison failed for {benefit_name}, falling back to text matching: {e}")
                        # Fallback to text matching
                        for var in actual_variations_for_recommendation:
                            var_desc = var.benefit_description or var.benefit_name or ""
                            if text_matches_variation(str(benefit_value), var_desc):
                                has_better_match_in_variations = True
                                break
                
                # Check if TOB matches default plan value (additional_premium = 0 or null)
                # Only match default if no better match exists in actual variations
                default_plan_variations = [
                    v for v in all_variations 
                    if (v.additional_premium is None or v.additional_premium == 0.0)
                ]
                
                # NEW COMPARISON LOGIC: Follow user requirements exactly (same as Annual Limit section)
                tob_matches_default = False
                default_numeric_value = None
                default_currency = None
                desc = ""
                
                # Get default variation value
                if default_plan_variations:
                    default_var = default_plan_variations[0]
                    desc = default_var.benefit_description or default_var.benefit_name or ""
                    default_numeric_value = _extract_numeric_value(desc)
                    default_currency = _detect_currency(desc)
                
                # Compare TOB with default
                # For benefits with both percentage and amount (e.g., "20% up to AED 50"), compare both
                if tob_percentage_value is not None:
                    # Extract percentage from default variation
                    default_pct_match = re.search(r'(\d+(?:\.\d+)?)\s*%', desc)
                    if default_pct_match:
                        default_percentage = float(default_pct_match.group(1))
                        # Check if percentages match
                        if abs(default_percentage - tob_percentage_value) < 0.01:
                            # Percentages match, also check amounts if both have them
                            if tob_numeric_value is not None and tob_numeric_value > 0 and default_numeric_value is not None:
                                # Smart currency matching: Use TOB currency that matches default currency if available
                                tob_amount_converted = tob_numeric_value
                                if default_currency and tob_currencies:
                                    # If TOB has the same currency as default, use it directly
                                    if default_currency in tob_currencies:
                                        tob_amount_converted = tob_currencies[default_currency]
                                    else:
                                        # TOB doesn't have default currency, convert from available TOB currency
                                        primary_tob_currency = tob_currency or (list(tob_currencies.keys())[0] if tob_currencies else None)
                                        if primary_tob_currency and primary_tob_currency in tob_currencies:
                                            tob_amount_converted = _convert_currency(
                                                tob_currencies[primary_tob_currency], 
                                                primary_tob_currency, 
                                                default_currency
                                            )
                                elif tob_currency and default_currency and tob_currency != default_currency:
                                    # Fallback: convert if currencies don't match
                                    tob_amount_converted = _convert_currency(tob_numeric_value, tob_currency, default_currency)
                                
                                # Check if amounts match (within small tolerance)
                                if abs(default_numeric_value - tob_amount_converted) < 0.01:
                                    tob_matches_default = True
                            else:
                                # Percentages match and no amount to compare, consider it a match
                                tob_matches_default = True
                    else:
                        # TOB has percentage but default doesn't, they don't match
                        tob_matches_default = False
                elif tob_numeric_value is not None and default_numeric_value is not None:
                    # Only numeric comparison (no percentage)
                    # Smart currency matching: Use TOB currency that matches default currency if available
                    tob_amount_converted = tob_numeric_value
                    if default_currency and tob_currencies:
                        # If TOB has the same currency as default, use it directly
                        if default_currency in tob_currencies:
                            tob_amount_converted = tob_currencies[default_currency]
                        else:
                            # TOB doesn't have default currency, convert from available TOB currency
                            primary_tob_currency = tob_currency or (list(tob_currencies.keys())[0] if tob_currencies else None)
                            if primary_tob_currency and primary_tob_currency in tob_currencies:
                                tob_amount_converted = _convert_currency(
                                    tob_currencies[primary_tob_currency], 
                                    primary_tob_currency, 
                                    default_currency
                                )
                    elif tob_currency and default_currency and tob_currency != default_currency:
                        # Fallback: convert if currencies don't match
                        tob_amount_converted = _convert_currency(tob_numeric_value, tob_currency, default_currency)
                    
                    # Check if TOB matches default exactly (within small tolerance)
                    # Don't set tob_matches_default = True if default >= TOB - we still need to check for smaller variations
                    # Only set it if exact match - then we'll check if it's the best match after searching all variations
                    if abs(default_numeric_value - tob_amount_converted) < 0.01:
                        tob_matches_default = True
                    # Don't set tob_matches_default = True for default >= TOB - search all variations first
                elif tob_numeric_value is None:
                    # For text-based comparisons, use LLM
                    if default_plan_variations and not has_better_match_in_variations:
                        try:
                            default_variations_dict = [
                                {
                                    "benefit_name": default_var.benefit_name,
                                    "benefit_description": default_var.benefit_description,
                                    "note": default_var.note,
                                    "limit_value": default_var.limit_value,
                                    "additional_premium": default_var.additional_premium,
                                    "plan_coverage_id": default_var.plan_coverage_id,
                                    "benefit_id": default_var.benefit_id
                                }
                                for default_var in default_plan_variations
                            ]
                            
                            llm_result_default = llm_comparison_service.compare_benefit_with_variations(
                                benefit_name=benefit_name,
                                benefit_pointer_value=str(benefit_value),
                                variations=default_variations_dict
                            )
                            
                            if llm_result_default.get("best_match") and llm_result_default.get("meets_requirement", False):
                                tob_matches_default = True
                        except Exception as e:
                            endpoint_logger.warning(f"LLM comparison failed for default check of {benefit_name}, falling back to text matching: {e}")
                            if default_plan_variations:
                                desc = default_plan_variations[0].benefit_description or default_plan_variations[0].benefit_name or ""
                                if text_matches_default(str(benefit_value), desc):
                                    tob_matches_default = True
                
                # Always search ALL variations (including default) to find the best match
                # Priority: 1) Exact match, 2) Smallest >= TOB, 3) Default (only if no variations >= TOB)
                # Don't return default immediately even if it matches - check for smaller variations first
                if tob_numeric_value is not None:
                    # Extract and convert all variation values from ALL variations
                    variations_with_values = []
                    for v in all_variations:
                        desc = v.benefit_description or v.benefit_name or ""
                        var_numeric = _extract_numeric_value(desc)
                        if var_numeric is not None:
                            var_curr = _detect_currency(desc)
                            # Smart currency matching: Use TOB currency that matches variation currency if available
                            tob_for_comparison = tob_numeric_value
                            if var_curr and tob_currencies:
                                # If TOB has the same currency as variation, use it directly
                                if var_curr in tob_currencies:
                                    tob_for_comparison = tob_currencies[var_curr]
                                else:
                                    # TOB doesn't have variation currency, convert from available TOB currency
                                    primary_tob_currency = tob_currency or (list(tob_currencies.keys())[0] if tob_currencies else None)
                                    if primary_tob_currency and primary_tob_currency in tob_currencies:
                                        tob_for_comparison = _convert_currency(
                                            tob_currencies[primary_tob_currency],
                                            primary_tob_currency,
                                            var_curr
                                        )
                            elif tob_currency and var_curr and tob_currency != var_curr:
                                # Fallback: convert if currencies don't match
                                tob_for_comparison = _convert_currency(tob_numeric_value, tob_currency, var_curr)

                            # Find all variations >= TOB value (including default if it's >= TOB)
                            if var_numeric >= tob_for_comparison:
                                variations_with_values.append((v, var_numeric))

                    # Sort by value and find best match: exact match first, then smallest >= TOB value
                    best_variation = None
                    exact_match_variation = None

                    if variations_with_values:
                        variations_with_values.sort(key=lambda x: x[1])

                        # First, check for exact match (within small tolerance) - Requirement 1
                        for v, var_numeric in variations_with_values:
                            if abs(var_numeric - tob_for_comparison) < 0.01 and exact_match_variation is None:
                                exact_match_variation = v
                                break

                        # If no exact match, get smallest >= TOB value - Requirement 2
                        if exact_match_variation:
                            best_variation = exact_match_variation
                        else:
                            best_variation = variations_with_values[0][0]

                        # Check if best variation is the default - if so, ensure we don't add other recommendations
                        if best_variation and (best_variation.additional_premium is None or best_variation.additional_premium == 0.0):
                            # Best match is the default - it already meets/exceeds requirement
                            tob_matches_default = True
                            numeric_match_found_early = True
                            meets_requirement_early = True
                            comparison_reason_early = f"Default variation ({best_variation.benefit_description or best_variation.benefit_name}) is the smallest value that meets/exceeds TOB ({tob_for_comparison:,.0f})"
                            # Clear any prior ai_recommended flags so only default is returned
                            all_variations = [
                                VariationBenefitResponse(
                                    plan_coverage_id=v.plan_coverage_id,
                                    benefit_id=v.benefit_id,
                                    benefit_name=v.benefit_name,
                                    benefit_description=v.benefit_description,
                                    category_name=v.category_name,
                                    is_covered=v.is_covered,
                                    note=v.note,
                                    sequence=v.sequence,
                                    limit_value=v.limit_value,
                                    additional_premium=v.additional_premium,
                                    ai_recommended=False
                                )
                                for v in all_variations
                            ]

                        # Mark as recommended ONLY if it's an actual variation (additional_premium > 0)
                        # Default values (additional_premium = 0) should NOT be marked as recommended
                        should_recommend = best_variation.additional_premium is not None and best_variation.additional_premium > 0.0

                        for i, var in enumerate(all_variations):
                            if (var.plan_coverage_id == best_variation.plan_coverage_id and
                                var.benefit_id == best_variation.benefit_id):
                                all_variations[i] = VariationBenefitResponse(
                                    plan_coverage_id=var.plan_coverage_id,
                                    benefit_id=var.benefit_id,
                                    benefit_name=var.benefit_name,
                                    benefit_description=var.benefit_description,
                                    category_name=var.category_name,
                                    is_covered=var.is_covered,
                                    note=var.note,
                                    sequence=var.sequence,
                                    limit_value=var.limit_value,
                                    additional_premium=var.additional_premium,
                                    ai_recommended=should_recommend
                                )
                                break
                    else:
                        # Requirement 3: All variations < TOB - return default if available
                        # Default will be included in matched_variations_list later
                        pass
                else:
                    # Text-based: use LLM to find best match
                        try:
                            variations_dict_for_llm = [
                                {
                                    "benefit_name": v.benefit_name,
                                    "benefit_description": v.benefit_description,
                                    "note": v.note,
                                    "limit_value": v.limit_value,
                                    "additional_premium": v.additional_premium,
                                    "plan_coverage_id": v.plan_coverage_id,
                                    "benefit_id": v.benefit_id
                                }
                                for v in actual_variations_for_recommendation
                            ]
                            
                            llm_result = llm_comparison_service.compare_benefit_with_variations(
                                benefit_name=benefit_name,
                                benefit_pointer_value=str(benefit_value),
                                variations=variations_dict_for_llm
                            )
                            
                            best_match_dict = llm_result.get("best_match")
                            if best_match_dict:
                                best_match_plan_coverage_id = best_match_dict.get("plan_coverage_id")
                                best_match_benefit_id = best_match_dict.get("benefit_id")
                                
                                for i, var in enumerate(all_variations):
                                    if (var.plan_coverage_id == best_match_plan_coverage_id and 
                                        var.benefit_id == best_match_benefit_id):
                                        # Only mark as recommended if it's an actual variation (additional_premium > 0)
                                        should_recommend = var.additional_premium is not None and var.additional_premium > 0.0
                                        all_variations[i] = VariationBenefitResponse(
                                            plan_coverage_id=var.plan_coverage_id,
                                            benefit_id=var.benefit_id,
                                            benefit_name=var.benefit_name,
                                            benefit_description=var.benefit_description,
                                            category_name=var.category_name,
                                            is_covered=var.is_covered,
                                            note=var.note,
                                            sequence=var.sequence,
                                            limit_value=var.limit_value,
                                            additional_premium=var.additional_premium,
                                            ai_recommended=should_recommend
                                        )
                                        break
                        except Exception as e:
                            endpoint_logger.warning(f"LLM comparison failed for {benefit_name}, falling back to text matching: {e}")
                            # Fallback to text matching
                            for v in actual_variations_for_recommendation:
                                var_desc = v.benefit_description or v.benefit_name or ""
                                if text_matches_variation(str(benefit_value), var_desc):
                                    # Only mark as recommended if it's an actual variation (additional_premium > 0)
                                    should_recommend = v.additional_premium is not None and v.additional_premium > 0.0
                                    for i, var in enumerate(all_variations):
                                        if (var.plan_coverage_id == v.plan_coverage_id and 
                                            var.benefit_id == v.benefit_id):
                                            all_variations[i] = VariationBenefitResponse(
                                                plan_coverage_id=var.plan_coverage_id,
                                                benefit_id=var.benefit_id,
                                                benefit_name=var.benefit_name,
                                                benefit_description=var.benefit_description,
                                                category_name=var.category_name,
                                                is_covered=var.is_covered,
                                                note=var.note,
                                                sequence=var.sequence,
                                                limit_value=var.limit_value,
                                                additional_premium=var.additional_premium,
                                                ai_recommended=should_recommend
                                            )
                                            break
                                    break
                
            # Compare frontend payload value with benefit_descriptions from database
            # Note: all_variations now includes default plan values (additional_premium = 0 or null)
            # Default values will be included but with ai_recommended=False
            # Only actual variations (additional_premium > 0) can be marked as ai_recommended=True
            recommended_variation = None
            comparison_reason = ""
            meets_requirement = False
            tob_indicates_full_coverage = False  # Initialize before early match check
            
            # Check if numeric match was already found in the earlier check (for other variation categories)
            # If so, use those results and skip the duplicate check here
            already_found_numeric_match = numeric_match_found_early if 'numeric_match_found_early' in locals() else False
            if already_found_numeric_match:
                # Use the comparison reason and meets_requirement from the early match
                comparison_reason = comparison_reason_early if 'comparison_reason_early' in locals() else f"Matched variation with numeric value"
                meets_requirement = meets_requirement_early if 'meets_requirement_early' in locals() else True
                print(f"DEBUG: Using early numeric match results. comparison_reason: {comparison_reason}, meets_requirement: {meets_requirement}")
                # CRITICAL: Store that we have an early exclusion match to prevent overwriting
                has_early_exclusion_in_comparison_reason = comparison_reason and ("exclusion" in comparison_reason.lower() or "not covered" in comparison_reason.lower() or "remove" in comparison_reason.lower())
                # Skip all the recommendation logic below since we already found a match
                # Continue to the response building section
            else:
                # Initialize tob_matches_default for this code path (will be set later if needed)
                tob_matches_default = False
                
                # Extract numeric value from TOB first (needed for both full coverage and numeric matching)
                tob_numeric_value = _extract_numeric_value_from_benefit_pointer(benefit_value)
                
                # Check if TOB indicates full coverage - if so, only return default/Nil variation
                # IMPORTANT: Exclude "not covered" and other exclusion phrases from matching "covered"
                tob_value_lower = str(benefit_value).lower() if benefit_value else ""
                exclusion_phrases_for_full_coverage_check = ["not covered", "excluded", "remove", "not", "no benefit", "no benefits"]
                tob_indicates_exclusion_for_full_coverage = any(phrase in tob_value_lower for phrase in exclusion_phrases_for_full_coverage_check)
                
                full_coverage_indicators = [
                    "100% covered",
                    "fully covered",
                    "paid in full",
                    "covered in full",
                    "100% paid",
                    "fully paid",
                    "100%",
                    "in full"
                ]
                
                # Only check for full coverage if TOB doesn't indicate exclusion
                # Also check for "covered" separately, but only if it's not part of "not covered"
                tob_indicates_full_coverage = False
                if not tob_indicates_exclusion_for_full_coverage:
                    tob_indicates_full_coverage = any(indicator in tob_value_lower for indicator in full_coverage_indicators)
                    # Check for "covered" separately, but make sure it's not "not covered"
                    if "covered" in tob_value_lower and "not covered" not in tob_value_lower:
                        tob_indicates_full_coverage = True

                # If TOB includes any positive numeric requirement (amount, visits, sessions),
                # treat it as a limit-based comparison rather than "full coverage".
                if tob_indicates_full_coverage and tob_numeric_value is not None and tob_numeric_value > 0:
                    tob_indicates_full_coverage = False
                
                # If TOB indicates full coverage, check if it also has a numeric value (e.g., "paid in full up to 30 visits")
                # In such cases, prioritize matching the numeric value over full coverage matching
                if tob_indicates_full_coverage and tob_numeric_value is not None and tob_numeric_value > 0:
                    # TOB has both "paid in full" and a numeric value - try to match numeric value first
                    # Look for variations that match the numeric value (e.g., "30 sessions" for "30 visits")
                    for var in all_variations:
                        var_desc = var.benefit_description or var.benefit_name or ""
                        var_numeric = _extract_numeric_value(var_desc)
                        if var_numeric is not None and abs(var_numeric - tob_numeric_value) < 0.01:
                            # Found a variation that matches the numeric value
                            # Mark this variation as recommended
                            for i, v in enumerate(all_variations):
                                if (v.plan_coverage_id == var.plan_coverage_id and 
                                    v.benefit_id == var.benefit_id):
                                    all_variations[i] = VariationBenefitResponse(
                                        plan_coverage_id=v.plan_coverage_id,
                                        benefit_id=v.benefit_id,
                                        benefit_name=v.benefit_name,
                                        benefit_description=v.benefit_description,
                                        category_name=v.category_name,
                                        is_covered=v.is_covered,
                                        note=v.note,
                                        sequence=v.sequence,
                                        limit_value=v.limit_value,
                                        additional_premium=v.additional_premium,
                                        ai_recommended=(v.additional_premium is not None and v.additional_premium > 0.0)
                                    )
                                    break
                            comparison_reason = f"TOB indicates full coverage with {tob_numeric_value:,.0f} limit - matched variation: {var.benefit_name}"
                            meets_requirement = True
                            # Reset flag to allow normal recommendation logic to continue
                            tob_indicates_full_coverage = False
                            break
                
                # If TOB indicates full coverage (and no numeric match was found), skip all recommendation logic and only return full coverage/Nil variation
                if tob_indicates_full_coverage:
                    # First, try to find the best matching variation based on TOB text
                    # Priority: exact match > semantic match > any full coverage match > Nil
                    full_coverage_variation = None
                    exact_match = None
                    semantic_match = None
                    any_full_coverage_match = None
                    
                    # Normalize TOB text for matching
                    tob_normalized = tob_value_lower.strip()
                    
                    for var in all_variations:
                        desc_lower = (var.benefit_description or "").lower().strip()
                        name_lower = (var.benefit_name or "").lower().strip()
                        var_text = desc_lower or name_lower
                        
                        # Priority 1: Exact match (TOB text exactly matches variation text)
                        if tob_normalized == var_text:
                            exact_match = var
                            break
                        
                        # Priority 2: Semantic match (TOB says "fully covered" and variation says "fully covered" or vice versa)
                        # Check if TOB and variation use semantically equivalent terms
                        if not semantic_match:
                            if ("fully covered" in tob_normalized and "fully covered" in var_text) or \
                               ("100% covered" in tob_normalized and "100% covered" in var_text) or \
                               ("paid in full" in tob_normalized and "paid in full" in var_text) or \
                               ("100%" in tob_normalized and "100%" in var_text and "covered" in tob_normalized and "covered" in var_text):
                                semantic_match = var
                        
                        # Priority 3: Any full coverage indicator match
                        if not any_full_coverage_match:
                            if any(indicator in desc_lower or indicator in name_lower 
                                   for indicator in ["100% covered", "fully covered", "paid in full", "covered in full", "100% paid", "fully paid"]):
                                any_full_coverage_match = var
                    
                    # Use best match found (exact > semantic > any full coverage)
                    full_coverage_variation = exact_match or semantic_match or any_full_coverage_match
                    
                    # If no explicit full coverage variation, look for Nil or default variation
                    if not full_coverage_variation:
                        for var in all_variations:
                            desc_lower = (var.benefit_description or "").lower().strip()
                            name_lower = (var.benefit_name or "").lower().strip()
                            if desc_lower == "nil" or name_lower == "nil" or (var.additional_premium is None or var.additional_premium == 0.0):
                                full_coverage_variation = var
                                break
                    
                    if full_coverage_variation:
                        # Mark only the full coverage/Nil/default variation
                        for i, var in enumerate(all_variations):
                            if (var.plan_coverage_id == full_coverage_variation.plan_coverage_id and 
                                var.benefit_id == full_coverage_variation.benefit_id):
                                all_variations[i] = VariationBenefitResponse(
                                    plan_coverage_id=var.plan_coverage_id,
                                    benefit_id=var.benefit_id,
                                    benefit_name=var.benefit_name,
                                    benefit_description=var.benefit_description,
                                    category_name=var.category_name,
                                    is_covered=var.is_covered,
                                    note=var.note,
                                    sequence=var.sequence,
                                    limit_value=var.limit_value,
                                    additional_premium=var.additional_premium,
                                    ai_recommended=False  # Default/Nil should not be marked as recommended
                                )
                                break
                        
                        # Filter to only show the full coverage/Nil/default variation
                        all_variations = [v for v in all_variations if (v.plan_coverage_id == full_coverage_variation.plan_coverage_id and v.benefit_id == full_coverage_variation.benefit_id)]
                        
                        # Determine reason message based on what was found
                        desc_lower = (full_coverage_variation.benefit_description or "").lower()
                        name_lower = (full_coverage_variation.benefit_name or "").lower()
                        if any(indicator in desc_lower or indicator in name_lower 
                               for indicator in ["100% covered", "fully covered", "paid in full"]):
                            comparison_reason = "TOB indicates full coverage - returning matching full coverage variation"
                        else:
                            comparison_reason = "TOB indicates full coverage (100% covered/fully covered/paid in full) - returning default Nil variation"
                        meets_requirement = True
                    else:
                        comparison_reason = "TOB indicates full coverage but no matching full coverage or Nil/default variation found"
                        meets_requirement = False
                
                # Check if TOB matches default plan value (only if full coverage was not detected)
                if not tob_indicates_full_coverage and tob_matches_default:
                    comparison_reason = "TOB value matches default plan value - returning default variation"
                    meets_requirement = True
            
            # If full coverage was detected, skip all recommendation logic
            if not (tob_indicates_full_coverage and meets_requirement):
                # Extract numeric value from frontend payload (needed for both cases)
                frontend_numeric_value = _extract_numeric_value_from_benefit_pointer(benefit_value)
                frontend_numeric_value_converted = frontend_numeric_value
                
                # Detect if this is a complex variation (has both percentage AND amount)
                # Examples: "20% up to max of AED 50", "10% max. of AED 25"
                tob_has_percentage = bool(re.search(r'\d+(?:\.\d+)?\s*%', str(benefit_value)))
                tob_has_amount = bool(re.search(r'AED|USD|EUR|GBP|\d+.*(?:max|up to|limit)', str(benefit_value), re.IGNORECASE))
                is_complex_variation = tob_has_percentage and tob_has_amount
            
                # Also check if variations have both percentage and amount
                if not is_complex_variation and all_variations:
                    for var in all_variations[:3]:  # Check first few variations
                        desc = (var.benefit_description or var.benefit_name or "").lower()
                        if '%' in desc and ('max' in desc or 'aed' in desc or 'usd' in desc):
                            is_complex_variation = True
                            break
                
                if all_variations:
                    # CRITICAL: Filter variations by percentage FIRST if TOB has a percentage
                    # This ensures LLM only considers variations that match the percentage
                    variations_for_llm = all_variations
                    if tob_percentage_value is not None:
                        percentage_filtered_variations = []
                        for v in all_variations:
                            desc = v.benefit_description or v.benefit_name or ""
                            var_pct_match = re.search(r'(\d+(?:\.\d+)?)\s*%', desc)
                            if var_pct_match:
                                var_percentage = float(var_pct_match.group(1))
                                if var_percentage == tob_percentage_value:
                                    percentage_filtered_variations.append(v)
                            else:
                                # Variation has no percentage - include it only if it's the default (Nil)
                                if (v.additional_premium is None or v.additional_premium == 0.0) and \
                                   (desc.lower().strip() == "nil" or "nil" in desc.lower()):
                                    percentage_filtered_variations.append(v)
                        
                        if percentage_filtered_variations:
                            variations_for_llm = percentage_filtered_variations
                            print(f"DEBUG: Filtered variations by percentage {tob_percentage_value}%: {len(percentage_filtered_variations)} variations match (out of {len(all_variations)} total)")
                        else:
                            print(f"DEBUG: No variations match percentage {tob_percentage_value}%, using all variations for LLM")
                    
                    # Convert variations to dict format for LLM
                    variations_dict = [
                        {
                            "benefit_name": v.benefit_name,
                            "benefit_description": v.benefit_description,
                            "note": v.note,
                            "limit_value": v.limit_value,
                            "additional_premium": v.additional_premium,
                            "plan_coverage_id": v.plan_coverage_id,
                            "benefit_id": v.benefit_id
                        }
                        for v in variations_for_llm
                    ]
                    
                    # Use LLM to compare benefit pointer with variations (already filtered by percentage if applicable)
                    try:
                        llm_result = llm_comparison_service.compare_benefit_with_variations(
                            benefit_name=benefit_name,
                            benefit_pointer_value=str(benefit_value),
                            variations=variations_dict
                        )
                        
                        # Process LLM results
                        # LLM returns: matched_variations, best_match, reasoning, meets_requirement
                        best_match_dict = llm_result.get("best_match")
                        
                        if best_match_dict:
                            # Find the matching variation in all_variations by comparing IDs
                            best_match_plan_coverage_id = best_match_dict.get("plan_coverage_id")
                            best_match_benefit_id = best_match_dict.get("benefit_id")
                            
                            # CRITICAL: Verify the best_match is actually in the filtered variations_for_llm list
                            # This ensures LLM can only recommend variations that match the percentage
                            best_match_in_filtered_list = True
                            if tob_percentage_value is not None:
                                best_match_in_filtered_list = False
                                for v in variations_for_llm:
                                    if (v.plan_coverage_id == best_match_plan_coverage_id and 
                                        v.benefit_id == best_match_benefit_id):
                                        best_match_in_filtered_list = True
                                        break
                                if not best_match_in_filtered_list:
                                    print(f"DEBUG: LLM recommended variation not in percentage-filtered list. Rejecting. TOB requires {tob_percentage_value}%")
                                    best_match_dict = None  # Reject the LLM recommendation
                            
                            if best_match_dict:
                                for i, var in enumerate(all_variations):
                                    if (var.plan_coverage_id == best_match_plan_coverage_id and 
                                        var.benefit_id == best_match_benefit_id):
                                        # CRITICAL: Validate that the LLM-recommended variation matches the percentage
                                        # This prevents LLM from recommending variations with wrong percentages
                                        if tob_percentage_value is not None:
                                            desc = var.benefit_description or var.benefit_name or ""
                                            var_pct_match = re.search(r'(\d+(?:\.\d+)?)\s*%', desc)
                                            if var_pct_match:
                                                var_percentage = float(var_pct_match.group(1))
                                                if var_percentage != tob_percentage_value:
                                                    print(f"DEBUG: LLM recommended {var_percentage}% variation but TOB requires {tob_percentage_value}%. Rejecting LLM recommendation.")
                                                    # Don't mark as recommended - let fallback logic handle it
                                                    should_recommend = False
                                                else:
                                                    # Percentage matches - proceed with recommendation
                                                    should_recommend = var.additional_premium is not None and var.additional_premium > 0.0
                                            else:
                                                # Variation has no percentage - only allow if it's Nil/default
                                                if (var.additional_premium is None or var.additional_premium == 0.0) and \
                                                   (desc.lower().strip() == "nil" or "nil" in desc.lower()):
                                                    should_recommend = False  # Don't recommend default when percentage is required
                                                else:
                                                    should_recommend = False  # Reject variations without percentage when TOB has percentage
                                        else:
                                            # No percentage in TOB - proceed normally
                                            should_recommend = var.additional_premium is not None and var.additional_premium > 0.0
                                        
                                        all_variations[i] = VariationBenefitResponse(
                                            plan_coverage_id=var.plan_coverage_id,
                                            benefit_id=var.benefit_id,
                                            benefit_name=var.benefit_name,
                                            benefit_description=var.benefit_description,
                                            category_name=var.category_name,
                                            is_covered=var.is_covered,
                                            note=var.note,
                                            sequence=var.sequence,
                                            limit_value=var.limit_value,
                                            additional_premium=var.additional_premium,
                                            ai_recommended=should_recommend
                                        )
                                        if should_recommend:
                                            recommended_variation = all_variations[i]
                                        break
                            
                            comparison_reason = llm_result.get("reasoning", "") or f"Found matching variation: {recommended_variation.benefit_name if recommended_variation else 'Unknown'}"
                            meets_requirement = llm_result.get("meets_requirement", True)
                            
                            # For text-based variations, skip the simple comparison path
                            if tob_numeric_value is None:
                                is_complex_variation = True  # Set to True to skip simple comparison
                        else:
                            # LLM didn't return a best_match, but should have per instructions
                            # Fallback: Use percentage-based filtering and amount comparison
                            endpoint_logger.warning(f"LLM did not return best_match for {benefit_name}, using fallback with percentage filtering")
                            
                            # Fallback: Filter by percentage first, then compare amounts
                            if tob_percentage_value is not None:
                                # Filter variations by matching percentage
                                # Skip default values (additional_premium = 0 or null) - only consider actual variations
                                percentage_matching_variations = []
                                for var in all_variations:
                                    # Skip default values
                                    if var.additional_premium is None or var.additional_premium == 0.0:
                                        continue
                                    desc = var.benefit_description or var.benefit_name or ""
                                    var_pct_match = re.search(r'(\d+(?:\.\d+)?)\s*%', desc)
                                    if var_pct_match:
                                        var_percentage = float(var_pct_match.group(1))
                                        if var_percentage == tob_percentage_value:
                                            percentage_matching_variations.append(var)
                                
                                print(f"DEBUG: [LLM FALLBACK] Found {len(percentage_matching_variations)} variations matching {tob_percentage_value}%")
                                
                                # If we have percentage-matched variations and TOB has an amount, compare amounts
                                if percentage_matching_variations and tob_numeric_value is not None and tob_numeric_value > 0:
                                    # Detect variation currency from variations WITH amounts (prioritize those)
                                    var_currency = None
                                    for var in percentage_matching_variations:
                                        desc = var.benefit_description or var.benefit_name or ""
                                        if _extract_numeric_value(desc) is not None:
                                            var_currency = _detect_currency(desc)
                                            if var_currency:
                                                print(f"DEBUG: [LLM FALLBACK] Detected variation currency {var_currency} from variation with amount: {desc}")
                                                break
                                    
                                    # Fallback: detect from first variation if no variation with amount found
                                    if not var_currency:
                                        var_currency = _detect_currency(percentage_matching_variations[0].benefit_description or percentage_matching_variations[0].benefit_name or "")
                                        print(f"DEBUG: [LLM FALLBACK] Detected variation currency {var_currency} from first variation (fallback)")
                                    
                                    # Convert TOB amount to variation currency if needed
                                    # Use smart currency matching: prefer TOB currency that matches variation currency
                                    tob_amount_converted = tob_numeric_value
                                    
                                    print(f"DEBUG: [LLM FALLBACK] TOB currencies dict: {tob_currencies}, TOB currency: {tob_currency}, Variation currency: {var_currency}, TOB numeric value: {tob_numeric_value}")
                                    
                                    if tob_currencies and var_currency:
                                        # If TOB has the same currency as variation, use it directly
                                        if var_currency in tob_currencies:
                                            tob_amount_converted = tob_currencies[var_currency]
                                            print(f"DEBUG: [LLM FALLBACK] Using {var_currency} currency from TOB: {tob_amount_converted}")
                                        else:
                                            # TOB doesn't have variation currency, convert from available TOB currency
                                            primary_tob_currency = tob_currency or (list(tob_currencies.keys())[0] if tob_currencies else None)
                                            if primary_tob_currency and primary_tob_currency in tob_currencies:
                                                tob_amount_converted = _convert_currency(
                                                    tob_currencies[primary_tob_currency], 
                                                    primary_tob_currency, 
                                                    var_currency
                                                )
                                                print(f"DEBUG: [LLM FALLBACK] Converted {tob_currencies[primary_tob_currency]} {primary_tob_currency} to {tob_amount_converted} {var_currency}")
                                            elif primary_tob_currency:
                                                # Fallback: convert using tob_numeric_value if tob_currencies doesn't have the currency
                                                tob_amount_converted = _convert_currency(tob_numeric_value, primary_tob_currency, var_currency)
                                                print(f"DEBUG: [LLM FALLBACK] Converted {tob_numeric_value} {primary_tob_currency} to {tob_amount_converted} {var_currency} (fallback)")
                                    elif tob_currency and var_currency and tob_currency != var_currency:
                                        # Fallback: convert if currencies don't match
                                        tob_amount_converted = _convert_currency(tob_numeric_value, tob_currency, var_currency)
                                        print(f"DEBUG: [LLM FALLBACK] Converted {tob_numeric_value} {tob_currency} to {tob_amount_converted} {var_currency}")
                                    
                                    # Sort percentage-matched variations by amount (ascending) for better matching
                                    percentage_matching_variations_sorted = sorted(
                                        percentage_matching_variations,
                                        key=lambda v: _extract_numeric_value(v.benefit_description or v.benefit_name or "") or float('inf')
                                    )
                                    
                                    print(f"DEBUG: [LLM FALLBACK] Comparing TOB amount {tob_amount_converted} {var_currency} against {len(percentage_matching_variations_sorted)} percentage-matched variations")
                                    
                                    # Separate variations with amounts from those without amounts
                                    variations_with_amounts = []
                                    variations_without_amounts = []
                                    
                                    for var in percentage_matching_variations_sorted:
                                        desc = var.benefit_description or var.benefit_name or ""
                                        var_numeric_value = _extract_numeric_value(desc)
                                        
                                        if var_numeric_value is not None:
                                            variations_with_amounts.append((var, var_numeric_value))
                                            print(f"DEBUG: [LLM FALLBACK] Variation with amount '{desc}' - amount: {var_numeric_value}")
                                        else:
                                            variations_without_amounts.append(var)
                                            print(f"DEBUG: [LLM FALLBACK] Variation without amount limit '{desc}'")
                                    
                                    # First, try to find a match among variations WITH amounts
                                    exact_match = None
                                    next_higher = None
                                    
                                    for var, var_numeric_value in variations_with_amounts:
                                        # Check for exact match (within small tolerance)
                                        if abs(var_numeric_value - tob_amount_converted) < 0.01 and exact_match is None:
                                            exact_match = var
                                            print(f"DEBUG: [LLM FALLBACK] Found exact match: {var.benefit_description or var.benefit_name}")
                                        # Find next higher (smallest variation >= converted TOB value)
                                        if var_numeric_value >= tob_amount_converted and next_higher is None:
                                            next_higher = var
                                            print(f"DEBUG: [LLM FALLBACK] Found next higher match: {var.benefit_description or var.benefit_name} ({var_numeric_value} >= {tob_amount_converted})")
                                    
                                    # Only use variations with amounts if we found a match
                                    recommended_variation = exact_match or next_higher
                                    
                                    # If no variation with amount meets requirement, fall back to variations without amounts
                                    # But only if there are no variations with amounts at all
                                    if not recommended_variation and not variations_with_amounts and variations_without_amounts:
                                        # No variations have amounts, use first variation without amount as fallback
                                        recommended_variation = variations_without_amounts[0]
                                        print(f"DEBUG: [LLM FALLBACK] No variations with amounts found. Using fallback: {recommended_variation.benefit_description or recommended_variation.benefit_name}")
                                    elif not recommended_variation and variations_with_amounts:
                                        # We have variations with amounts but none meet requirement - don't recommend anything
                                        print(f"DEBUG: [LLM FALLBACK] Variations with amounts exist but none meet requirement ({tob_amount_converted} {var_currency}). Not recommending.")
                                        recommended_variation = None
                                    
                                    if recommended_variation:
                                        print(f"DEBUG: [LLM FALLBACK] Recommended variation: {recommended_variation.benefit_name} - {recommended_variation.benefit_description}")
                                    else:
                                        print(f"DEBUG: [LLM FALLBACK] No variation found that meets amount requirement ({tob_amount_converted} {var_currency})")
                                    if recommended_variation:
                                        # Only mark as recommended if it's an actual variation (additional_premium > 0)
                                        # Default values (additional_premium = 0) should not be marked as recommended
                                        if recommended_variation.additional_premium is not None and recommended_variation.additional_premium > 0.0:
                                            # Mark the recommended variation
                                            for i, var in enumerate(all_variations):
                                                if (var.plan_coverage_id == recommended_variation.plan_coverage_id and 
                                                    var.benefit_id == recommended_variation.benefit_id):
                                                    all_variations[i] = VariationBenefitResponse(
                                                        plan_coverage_id=var.plan_coverage_id,
                                                        benefit_id=var.benefit_id,
                                                        benefit_name=var.benefit_name,
                                                        benefit_description=var.benefit_description,
                                                        category_name=var.category_name,
                                                        is_covered=var.is_covered,
                                                        note=var.note,
                                                        sequence=var.sequence,
                                                        limit_value=var.limit_value,
                                                        additional_premium=var.additional_premium,
                                                        ai_recommended=True
                                                    )
                                                    recommended_variation = all_variations[i]
                                                    break
                                        comparison_reason = llm_result.get("reasoning", "") or f"Found matching {tob_percentage_value}% variation with amount comparison"
                                        meets_requirement = True
                                    else:
                                        comparison_reason = llm_result.get("reasoning", "") or f"Found {len(percentage_matching_variations)} {tob_percentage_value}% variation(s), but none match the amount requirement"
                                        meets_requirement = False
                                elif percentage_matching_variations:
                                    # Pure percentage match (no amount to compare)
                                    recommended_variation = percentage_matching_variations[0]
                                    # Only mark as recommended if it's an actual variation (additional_premium > 0)
                                    # Default values (additional_premium = 0) should not be marked as recommended
                                    if recommended_variation.additional_premium is not None and recommended_variation.additional_premium > 0.0:
                                        for i, var in enumerate(all_variations):
                                            if (var.plan_coverage_id == recommended_variation.plan_coverage_id and 
                                                var.benefit_id == recommended_variation.benefit_id):
                                                all_variations[i] = VariationBenefitResponse(
                                                    plan_coverage_id=var.plan_coverage_id,
                                                    benefit_id=var.benefit_id,
                                                    benefit_name=var.benefit_name,
                                                    benefit_description=var.benefit_description,
                                                    category_name=var.category_name,
                                                    is_covered=var.is_covered,
                                                    note=var.note,
                                                    sequence=var.sequence,
                                                    limit_value=var.limit_value,
                                                    additional_premium=var.additional_premium,
                                                    ai_recommended=True
                                                )
                                                recommended_variation = all_variations[i]
                                                break
                                    comparison_reason = llm_result.get("reasoning", "") or f"Found matching {tob_percentage_value}% variation"
                                    meets_requirement = True
                                else:
                                    comparison_reason = llm_result.get("reasoning", "") or f"No variations found matching {tob_percentage_value}%"
                                    meets_requirement = False
                            else:
                                # No percentage detected in TOB
                                # For text-based variations (tob_numeric_value is None), use text matching fallback
                                # BUT: Skip if we already found an early exclusion match
                                if tob_numeric_value is None and not already_found_numeric_match:
                                    # Use text matching fallback for text-based variations
                                    matching_variations_fallback = []
                                    actual_variations = [v for v in all_variations if v.additional_premium is not None and v.additional_premium > 0.0]
                                    for v in actual_variations:
                                        var_desc = v.benefit_description or v.benefit_name or ""
                                        if text_matches_variation(str(benefit_value), var_desc):
                                            matching_variations_fallback.append(v)
                                    
                                    if matching_variations_fallback:
                                        recommended_variation = matching_variations_fallback[0]
                                        # Only mark as recommended if it's an actual variation (additional_premium > 0)
                                        should_recommend = recommended_variation.additional_premium is not None and recommended_variation.additional_premium > 0.0
                                        for i, var in enumerate(all_variations):
                                            if (var.plan_coverage_id == recommended_variation.plan_coverage_id and 
                                                var.benefit_id == recommended_variation.benefit_id):
                                                all_variations[i] = VariationBenefitResponse(
                                                    plan_coverage_id=var.plan_coverage_id,
                                                    benefit_id=var.benefit_id,
                                                    benefit_name=var.benefit_name,
                                                    benefit_description=var.benefit_description,
                                                    category_name=var.category_name,
                                                    is_covered=var.is_covered,
                                                    note=var.note,
                                                    sequence=var.sequence,
                                                    limit_value=var.limit_value,
                                                    additional_premium=var.additional_premium,
                                                    ai_recommended=should_recommend
                                                )
                                                recommended_variation = all_variations[i]
                                                break
                                        # Only overwrite comparison_reason if we don't already have an early exclusion match
                                        # Check comparison_reason directly to see if it contains exclusion keywords
                                        current_reason_has_exclusion = comparison_reason and ("exclusion" in comparison_reason.lower() or "not covered" in comparison_reason.lower() or "remove" in comparison_reason.lower())
                                        if not current_reason_has_exclusion:
                                            comparison_reason = f"Found matching variation using text matching: {recommended_variation.benefit_name if recommended_variation else 'Unknown'}"
                                            print(f"DEBUG: [TEXT MATCHING] Overwriting comparison_reason: {comparison_reason}")
                                        else:
                                            print(f"DEBUG: [TEXT MATCHING] Preserving early exclusion comparison_reason: {comparison_reason}")
                                        meets_requirement = True
                                        is_complex_variation = True  # Skip simple comparison
                                    else:
                                        # Only overwrite comparison_reason if we don't already have an early exclusion match
                                        # Check comparison_reason directly to see if it contains exclusion keywords
                                        current_reason_has_exclusion = comparison_reason and ("exclusion" in comparison_reason.lower() or "not covered" in comparison_reason.lower() or "remove" in comparison_reason.lower())
                                        if not current_reason_has_exclusion:
                                            comparison_reason = llm_result.get("reasoning", "") or f"Found {len(all_variations)} variation(s) available, but none match the requirement"
                                            print(f"DEBUG: [TEXT MATCHING] Overwriting comparison_reason: {comparison_reason}")
                                        else:
                                            print(f"DEBUG: [TEXT MATCHING] Preserving early exclusion comparison_reason: {comparison_reason}")
                                        meets_requirement = False
                                        is_complex_variation = True  # Skip simple comparison
                                else:
                                    # For numeric variations, fall through to simple comparison
                                    is_complex_variation = False  # Fall through to simple comparison
                                    # Don't set recommended_variation here, let simple comparison set it
                    
                    except Exception as e:
                        # Fallback to simple comparison if LLM fails
                        endpoint_logger.warning(f"LLM comparison failed for {benefit_name}: {str(e)}, falling back to simple comparison")
                        is_complex_variation = False  # Fall through to simple comparison
                
                # Use simple comparison for non-complex variations or if LLM failed
                if not is_complex_variation:
                    # If percentage comparison, handle differently
                    if is_percentage_comparison or tob_percentage_value is not None:
                        # For percentage-based benefits, first filter by matching percentage
                        # Then compare amounts if applicable
                        percentage_matching_variations = []
                        target_percentage = tob_percentage_value if tob_percentage_value is not None else tob_percentage
                        
                        print(f"DEBUG: [SIMPLE COMPARISON] Filtering variations by percentage {target_percentage}%")
                        
                        for var in all_variations:
                            # Skip default values (additional_premium = 0 or null) - only consider actual variations
                            if var.additional_premium is None or var.additional_premium == 0.0:
                                continue
                            
                            # Extract percentage from benefit_description
                            desc = var.benefit_description or var.benefit_name or ""
                            var_pct_match = re.search(r'(\d+(?:\.\d+)?)\s*%', desc)
                            
                            if var_pct_match:
                                var_percentage = float(var_pct_match.group(1))
                                # Filter variations that match the percentage EXACTLY
                                if var_percentage == target_percentage:
                                    percentage_matching_variations.append(var)
                                    print(f"DEBUG: [SIMPLE COMPARISON] Added {var_percentage}% variation: {desc}")
                                else:
                                    print(f"DEBUG: [SIMPLE COMPARISON] Skipped {var_percentage}% variation (doesn't match {target_percentage}%): {desc}")
                        
                        print(f"DEBUG: [SIMPLE COMPARISON] Found {len(percentage_matching_variations)} variations matching {target_percentage}%")
                        
                        # CRITICAL: Only proceed if we have percentage-matched variations
                        # If no variations match the percentage, don't recommend anything
                        if not percentage_matching_variations:
                            print(f"DEBUG: No variations match percentage {tob_percentage_value}%. Cannot recommend any variation.")
                            recommended_variation = None
                            comparison_reason = f"No variations found matching {tob_percentage_value}% percentage requirement"
                            meets_requirement = False
                        # If we have percentage-matched variations and TOB has an amount, compare amounts
                        elif percentage_matching_variations and tob_numeric_value is not None and tob_numeric_value > 0:
                            print(f"DEBUG: Found {len(percentage_matching_variations)} variations matching {tob_percentage_value}%. Comparing amounts...")
                            
                            # Detect variation currency from variations WITH amounts (prioritize those)
                            var_currency = None
                            for var in percentage_matching_variations:
                                desc = var.benefit_description or var.benefit_name or ""
                                if _extract_numeric_value(desc) is not None:
                                    var_currency = _detect_currency(desc)
                                    if var_currency:
                                        print(f"DEBUG: Detected variation currency {var_currency} from variation with amount: {desc}")
                                        break
                            
                            # Fallback: detect from first variation if no variation with amount found
                            if not var_currency:
                                var_currency = _detect_currency(percentage_matching_variations[0].benefit_description or percentage_matching_variations[0].benefit_name or "")
                                print(f"DEBUG: Detected variation currency {var_currency} from first variation (fallback)")
                            
                            # Convert TOB amount to variation currency if needed
                            # Use smart currency matching: prefer TOB currency that matches variation currency
                            tob_amount_converted = tob_numeric_value
                            
                            print(f"DEBUG: TOB currencies dict: {tob_currencies}, TOB currency: {tob_currency}, Variation currency: {var_currency}, TOB numeric value: {tob_numeric_value}")
                            
                            if tob_currencies and var_currency:
                                # If TOB has the same currency as variation, use it directly
                                if var_currency in tob_currencies:
                                    tob_amount_converted = tob_currencies[var_currency]
                                    print(f"DEBUG: Using {var_currency} currency from TOB: {tob_amount_converted}")
                                else:
                                    # TOB doesn't have variation currency, convert from available TOB currency
                                    primary_tob_currency = tob_currency or (list(tob_currencies.keys())[0] if tob_currencies else None)
                                    if primary_tob_currency and primary_tob_currency in tob_currencies:
                                        tob_amount_converted = _convert_currency(
                                            tob_currencies[primary_tob_currency], 
                                            primary_tob_currency, 
                                            var_currency
                                        )
                                        print(f"DEBUG: Converted {tob_currencies[primary_tob_currency]} {primary_tob_currency} to {tob_amount_converted} {var_currency}")
                                    elif primary_tob_currency:
                                        # Fallback: convert using tob_numeric_value if tob_currencies doesn't have the currency
                                        tob_amount_converted = _convert_currency(tob_numeric_value, primary_tob_currency, var_currency)
                                        print(f"DEBUG: Converted {tob_numeric_value} {primary_tob_currency} to {tob_amount_converted} {var_currency} (fallback)")
                            elif tob_currency and var_currency and tob_currency != var_currency:
                                # Fallback: convert if currencies don't match
                                tob_amount_converted = _convert_currency(tob_numeric_value, tob_currency, var_currency)
                                print(f"DEBUG: Converted {tob_numeric_value} {tob_currency} to {tob_amount_converted} {var_currency}")
                            
                            # Compare amounts - find the best match
                            recommended_variation = None
                            exact_match = None
                            next_higher = None
                            
                            # Sort percentage-matched variations by amount (ascending) for better matching
                            percentage_matching_variations_sorted = sorted(
                                percentage_matching_variations,
                                key=lambda v: _extract_numeric_value(v.benefit_description or v.benefit_name or "") or float('inf')
                            )
                            
                            print(f"DEBUG: Comparing TOB amount {tob_amount_converted} {var_currency} against {len(percentage_matching_variations_sorted)} percentage-matched variations")
                            
                            # Separate variations with amounts from those without amounts
                            variations_with_amounts = []
                            variations_without_amounts = []
                            
                            for var in percentage_matching_variations_sorted:
                                desc = var.benefit_description or var.benefit_name or ""
                                var_numeric_value = _extract_numeric_value(desc)
                                
                                if var_numeric_value is not None:
                                    variations_with_amounts.append((var, var_numeric_value))
                                    print(f"DEBUG: Variation with amount '{desc}' - amount: {var_numeric_value}")
                                else:
                                    variations_without_amounts.append(var)
                                    print(f"DEBUG: Variation without amount limit '{desc}'")
                            
                            # First, try to find a match among variations WITH amounts
                            for var, var_numeric_value in variations_with_amounts:
                                # Check for exact match (within small tolerance)
                                if abs(var_numeric_value - tob_amount_converted) < 0.01 and exact_match is None:
                                    exact_match = var
                                    print(f"DEBUG: Found exact match: {var.benefit_description or var.benefit_name}")
                                # Find next higher (smallest variation >= converted TOB value)
                                if var_numeric_value >= tob_amount_converted and next_higher is None:
                                    next_higher = var
                                    print(f"DEBUG: Found next higher match: {var.benefit_description or var.benefit_name} ({var_numeric_value} >= {tob_amount_converted})")
                            
                            # Only use variations with amounts if we found a match
                            recommended_variation = exact_match or next_higher
                            
                            # Mark recommended variation (if any) on all_variations
                            if recommended_variation and recommended_variation.additional_premium is not None and recommended_variation.additional_premium > 0.0:
                                for i, var in enumerate(all_variations):
                                    if (var.plan_coverage_id == recommended_variation.plan_coverage_id and
                                        var.benefit_id == recommended_variation.benefit_id):
                                        all_variations[i] = VariationBenefitResponse(
                                            plan_coverage_id=var.plan_coverage_id,
                                            benefit_id=var.benefit_id,
                                            benefit_name=var.benefit_name,
                                            benefit_description=var.benefit_description,
                                            category_name=var.category_name,
                                            is_covered=var.is_covered,
                                            note=var.note,
                                            sequence=var.sequence,
                                            limit_value=var.limit_value,
                                            additional_premium=var.additional_premium,
                                            ai_recommended=True
                                        )
                                        recommended_variation = all_variations[i]
                                        break
                            
                            # If no variation with amount meets requirement, fall back to variations without amounts
                            # But only if there are no variations with amounts at all
                            if not recommended_variation and variations_without_amounts and not variations_with_amounts:
                                # No variations have amounts, use first variation without amount as fallback
                                recommended_variation = variations_without_amounts[0]
                                print(f"DEBUG: No variations with amounts found. Using fallback: {recommended_variation.benefit_description or recommended_variation.benefit_name}")
                            elif not recommended_variation and variations_with_amounts:
                                # We have variations with amounts but none meet requirement - don't recommend anything
                                print(f"DEBUG: Variations with amounts exist but none meet requirement ({tob_amount_converted} {var_currency}). Not recommending.")
                                recommended_variation = None
                            
                            if recommended_variation:
                                print(f"DEBUG: Recommended variation: {recommended_variation.benefit_name} - {recommended_variation.benefit_description}")
                            else:
                                print(f"DEBUG: No variation found that meets amount requirement ({tob_amount_converted} {var_currency})")
                        else:
                            # Pure percentage comparison (no amount) - ONLY use percentage_matching_variations
                            # CRITICAL: Only recommend from percentage_matching_variations, never from all_variations
                            if percentage_matching_variations:
                                recommended_variation = percentage_matching_variations[0]  # Use first matching variation
                                print(f"DEBUG: Pure percentage match - using first {tob_percentage_value}% variation: {recommended_variation.benefit_name}")
                            else:
                                # No variations match the percentage - don't recommend anything
                                recommended_variation = None
                                print(f"DEBUG: No variations match percentage {tob_percentage_value}% for pure percentage comparison")
                                comparison_reason = f"No variations found matching {tob_percentage_value}% percentage requirement"
                                meets_requirement = False
                        
                        if recommended_variation:
                            # CRITICAL: Final validation - ensure recommended variation matches percentage if TOB has percentage
                            if tob_percentage_value is not None:
                                desc = recommended_variation.benefit_description or recommended_variation.benefit_name or ""
                                var_pct_match = re.search(r'(\d+(?:\.\d+)?)\s*%', desc)
                                if var_pct_match:
                                    var_percentage = float(var_pct_match.group(1))
                                    if var_percentage != tob_percentage_value:
                                        print(f"DEBUG: REJECTING recommended variation {var_percentage}% - doesn't match TOB {tob_percentage_value}%")
                                        recommended_variation = None
                                        comparison_reason = f"Recommended variation ({var_percentage}%) doesn't match TOB requirement ({tob_percentage_value}%)"
                                        meets_requirement = False
                            
                            # Only mark as recommended if it's an actual variation (additional_premium > 0)
                            # Default values (additional_premium = 0) should not be marked as recommended
                            if recommended_variation and recommended_variation.additional_premium is not None and recommended_variation.additional_premium > 0.0:
                                # Mark only the recommended variation
                                for i, var in enumerate(all_variations):
                                    if (var.plan_coverage_id == recommended_variation.plan_coverage_id and 
                                        var.benefit_id == recommended_variation.benefit_id):
                                        all_variations[i] = VariationBenefitResponse(
                                            plan_coverage_id=var.plan_coverage_id,
                                            benefit_id=var.benefit_id,
                                            benefit_name=var.benefit_name,
                                            benefit_description=var.benefit_description,
                                            category_name=var.category_name,
                                            is_covered=var.is_covered,
                                            note=var.note,
                                            sequence=var.sequence,
                                            limit_value=var.limit_value,
                                            additional_premium=var.additional_premium,
                                            ai_recommended=True
                                        )
                                        break
                        else:
                            # Pure percentage comparison (no amount) - already handled above
                            pass  # recommended_variation already set above
                    
                    else:
                        # For currency/amount comparisons WITHOUT percentage, compare with benefit_descriptions
                        # This block only handles pure amount comparisons (no percentage in TOB)
                        recommended_variation = None
                        exact_match = None
                        next_higher = None
                        
                        # Only proceed if there's NO percentage in TOB
                        if tob_percentage_value is None and not is_percentage_comparison:
                            if tob_numeric_value is not None and tob_numeric_value > 0:
                                # Detect variation currency from first variation
                                var_currency = None
                                if all_variations:
                                    var_currency = _detect_currency(all_variations[0].benefit_description or all_variations[0].benefit_name or "")
                                
                                # Convert TOB amount to variation currency if needed
                                tob_amount_converted = tob_numeric_value
                                if var_currency and tob_currencies:
                                    if var_currency in tob_currencies:
                                        tob_amount_converted = tob_currencies[var_currency]
                                    else:
                                        primary_tob_currency = tob_currency or (list(tob_currencies.keys())[0] if tob_currencies else None)
                                        if primary_tob_currency and primary_tob_currency in tob_currencies:
                                            tob_amount_converted = _convert_currency(
                                                tob_currencies[primary_tob_currency],
                                                primary_tob_currency,
                                                var_currency
                                            )
                                elif tob_currency and var_currency and tob_currency != var_currency:
                                    tob_amount_converted = _convert_currency(tob_numeric_value, tob_currency, var_currency)
                                
                                # Only consider actual variations (additional_premium > 0) for recommendation
                                # Default values (additional_premium = 0 or null) should not be recommended
                                for var in all_variations:
                                    # Skip default values (additional_premium = 0 or null)
                                    if var.additional_premium is None or var.additional_premium == 0.0:
                                        continue
                                    
                                    # Extract numeric value from benefit_description
                                    desc = var.benefit_description or var.benefit_name or ""
                                    var_numeric_value = _extract_numeric_value(desc)
                                    
                                    if var_numeric_value is not None:
                                            # Check for exact match (within small tolerance for floating point)
                                            if abs(var_numeric_value - tob_amount_converted) < 0.01 and exact_match is None:
                                                exact_match = var
                                            # Find next higher (smallest variation >= converted TOB value)
                                            # Since all_variations is sorted ascending, first match is the smallest >= value
                                            if var_numeric_value >= tob_amount_converted and next_higher is None:
                                                next_higher = var
                            
                            recommended_variation = exact_match or next_higher
                        
                        # Fallback: if no recommendation yet for numeric TOB, compute best match across paid variations
                        if (recommended_variation is None and
                            tob_numeric_value is not None and
                            tob_percentage_value is None and
                            not is_percentage_comparison and
                            all_variations):
                            exact_match = None
                            next_higher = None
                            next_higher_value = None
                            for var in all_variations:
                                if var.additional_premium is None or var.additional_premium == 0.0:
                                    continue
                                desc = var.benefit_description or var.benefit_name or ""
                                var_numeric_value = _extract_numeric_value(desc)
                                if var_numeric_value is None:
                                    continue
                                var_currency = _detect_currency(desc)
                                tob_amount_for_comp = tob_numeric_value
                                if var_currency and tob_currencies:
                                    if var_currency in tob_currencies:
                                        tob_amount_for_comp = tob_currencies[var_currency]
                                    else:
                                        primary_tob_currency = tob_currency or (list(tob_currencies.keys())[0] if tob_currencies else None)
                                        if primary_tob_currency and primary_tob_currency in tob_currencies:
                                            tob_amount_for_comp = _convert_currency(
                                                tob_currencies[primary_tob_currency],
                                                primary_tob_currency,
                                                var_currency
                                            )
                                elif tob_currency and var_currency and tob_currency != var_currency:
                                    tob_amount_for_comp = _convert_currency(tob_numeric_value, tob_currency, var_currency)
                                
                                if abs(var_numeric_value - tob_amount_for_comp) < 0.01:
                                    exact_match = var
                                    break
                                if var_numeric_value >= tob_amount_for_comp:
                                    if next_higher_value is None or var_numeric_value < next_higher_value:
                                        next_higher = var
                                        next_higher_value = var_numeric_value
                            
                            recommended_variation = exact_match or next_higher
                        
                        if recommended_variation:
                            # CRITICAL: Final validation - ensure recommended variation matches percentage if TOB has percentage
                            if tob_percentage_value is not None:
                                desc = recommended_variation.benefit_description or recommended_variation.benefit_name or ""
                                var_pct_match = re.search(r'(\d+(?:\.\d+)?)\s*%', desc)
                                if var_pct_match:
                                    var_percentage = float(var_pct_match.group(1))
                                    if var_percentage != tob_percentage_value:
                                        print(f"DEBUG: [FINAL VALIDATION] REJECTING recommended variation {var_percentage}% - doesn't match TOB {tob_percentage_value}%")
                                        recommended_variation = None
                                        comparison_reason = f"Recommended variation ({var_percentage}%) doesn't match TOB requirement ({tob_percentage_value}%)"
                                        meets_requirement = False
                            
                            # Only mark as recommended if it's an actual variation (additional_premium > 0)
                            # Default values (additional_premium = 0) should not be marked as recommended
                            if recommended_variation and recommended_variation.additional_premium is not None and recommended_variation.additional_premium > 0.0:
                                print(f"DEBUG: [FINAL VALIDATION] Approving recommended variation: {recommended_variation.benefit_name} - {recommended_variation.benefit_description}")
                                # Mark only the recommended variation
                                for i, var in enumerate(all_variations):
                                    if (var.plan_coverage_id == recommended_variation.plan_coverage_id and 
                                        var.benefit_id == recommended_variation.benefit_id):
                                        all_variations[i] = VariationBenefitResponse(
                                            plan_coverage_id=var.plan_coverage_id,
                                            benefit_id=var.benefit_id,
                                            benefit_name=var.benefit_name,
                                            benefit_description=var.benefit_description,
                                            category_name=var.category_name,
                                            is_covered=var.is_covered,
                                            note=var.note,
                                            sequence=var.sequence,
                                            limit_value=var.limit_value,
                                            additional_premium=var.additional_premium,
                                            ai_recommended=True
                                        )
                                        break

                    # Convert frontend numeric value to variation currency for clearer comparison_reason
                    if frontend_numeric_value is not None and all_variations:
                        var_currency_for_reason = _detect_currency(all_variations[0].benefit_description or all_variations[0].benefit_name or "")
                        if var_currency_for_reason:
                            if tob_currencies and var_currency_for_reason in tob_currencies:
                                frontend_numeric_value_converted = tob_currencies[var_currency_for_reason]
                            else:
                                primary_tob_currency = tob_currency or (list(tob_currencies.keys())[0] if tob_currencies else None)
                                if primary_tob_currency and primary_tob_currency in tob_currencies and primary_tob_currency != var_currency_for_reason:
                                    frontend_numeric_value_converted = _convert_currency(
                                        tob_currencies[primary_tob_currency],
                                        primary_tob_currency,
                                        var_currency_for_reason
                                    )
                                elif tob_currency and tob_currency != var_currency_for_reason:
                                    frontend_numeric_value_converted = _convert_currency(
                                        frontend_numeric_value,
                                        tob_currency,
                                        var_currency_for_reason
                                    )
                    
                    # Build comparison reason for simple comparison
                    # Don't overwrite meets_requirement if we already found a match earlier
                    if not already_found_numeric_match:
                        if not recommended_variation:
                            if is_percentage_comparison:
                                comparison_reason = f"Found {len(all_variations)} variation(s) available, but none match the requirement"
                            else:
                                comparison_reason = f"Found {len(all_variations)} variation(s) available, but none match the requirement"
                            meets_requirement = False
                        elif not comparison_reason:  # Only set if LLM didn't set it
                            if is_percentage_comparison:
                                comparison_reason = f"Found matching variation: {recommended_variation.benefit_name}"
                            else:
                                if frontend_numeric_value_converted:
                                    comparison_reason = f"Found matching variation for {frontend_numeric_value_converted:,.0f}"
                                else:
                                    comparison_reason = f"Found matching variation: {recommended_variation.benefit_name}"
                            meets_requirement = True
            else:
                # No variations found for this category
                comparison_reason = "No variations available for this benefit category"
                meets_requirement = False
            
            # Guard: if we actually have variations, don't report "no variations available"
            if comparison_reason == "No variations available for this benefit category" and all_variations:
                comparison_reason = f"Found {len(all_variations)} variation(s) available, but none match the requirement"
                meets_requirement = False
            
            # Format numeric value
            display_numeric_value = None
            if tob_numeric_value is not None:
                    if is_percentage_comparison:
                        display_numeric_value = tob_percentage
                    else:
                        display_numeric_value = tob_numeric_value
                
            # Include only default value and recommended variation in response
            # Logic:
            # - If TOB matches default value: Only return default value with ai_recommended=False
            # - If TOB doesn't match default value: Return default value (if exists) + recommended variation
            
            # If TOB matches default (default meets/exceeds requirement), ensure meets_requirement is True
            if tob_matches_default:
                meets_requirement = True
                if not comparison_reason:
                    comparison_reason = f"Default variation meets or exceeds TOB requirement"
            
            matched_variations_list = []
            
            # Check if TOB indicates exclusion (not covered, remove, etc.) - check this early
            tob_lower = str(benefit_value).lower()
            exclusion_phrases = ["not covered", "excluded", "remove", "nil", "no benefit", "no benefits"]
            tob_indicates_exclusion = any(phrase in tob_lower for phrase in exclusion_phrases)
            
            # Check if early exclusion match was already found
            early_exclusion_match_found = False
            
            # Check if we have an early exclusion match stored
            has_early_exclusion_stored = 'early_exclusion_variation_stored' in locals()
            print(f"DEBUG: [RESPONSE BUILDING] Starting - already_found_numeric_match: {already_found_numeric_match}, comparison_reason: '{comparison_reason}', has_early_exclusion_stored: {has_early_exclusion_stored}")
            endpoint_logger.info(f"[RESPONSE BUILDING] Starting response building - already_found_numeric_match: {already_found_numeric_match}, comparison_reason: '{comparison_reason}', has_early_exclusion_stored: {has_early_exclusion_stored}")
            
            # Check if comparison_reason indicates an exclusion match
            is_exclusion_reason = comparison_reason and ("exclusion" in comparison_reason.lower() or "not covered" in comparison_reason.lower() or "remove" in comparison_reason.lower())
            print(f"DEBUG: [RESPONSE BUILDING] is_exclusion_reason: {is_exclusion_reason}")
            
            # CRITICAL: If comparison_reason indicates exclusion, set early_exclusion_match_found IMMEDIATELY
            # This prevents defaults and later exclusion check from running
            if is_exclusion_reason:
                early_exclusion_match_found = True
                print(f"DEBUG: [RESPONSE BUILDING] Setting early_exclusion_match_found=True immediately based on comparison_reason")
            
            if already_found_numeric_match or has_early_exclusion_stored or is_exclusion_reason:
                print(f"DEBUG: [RESPONSE BUILDING] Entering early exclusion check block")
                print(f"DEBUG: [RESPONSE BUILDING] all_variations count at start of block: {len(all_variations)}")
                # Check if the early match was an exclusion match by checking comparison_reason
                if comparison_reason and ("exclusion" in comparison_reason.lower() or "not covered" in comparison_reason.lower() or "remove" in comparison_reason.lower() or "matched variation: remove" in comparison_reason.lower()):
                    print(f"DEBUG: [RESPONSE BUILDING] Early exclusion match confirmed from comparison_reason")
                    # CRITICAL: Set this flag IMMEDIATELY to prevent defaults and later exclusion check
                    early_exclusion_match_found = True
                    endpoint_logger.info(f"[RESPONSE BUILDING] Early exclusion match detected: {comparison_reason}")
                    
                    # Try to extract variation name from comparison_reason to find it
                    # Format: "TOB indicates exclusion (Not Covered) - matched variation: Remove Optical Benefit"
                    if "matched variation:" in comparison_reason.lower():
                        try:
                            variation_name_from_reason = comparison_reason.split("matched variation:")[-1].strip()
                            print(f"DEBUG: [RESPONSE BUILDING] Extracted variation name from comparison_reason: '{variation_name_from_reason}'")
                            # Try to find variation by name (flexible matching)
                            variation_name_lower = variation_name_from_reason.lower()
                            print(f"DEBUG: [RESPONSE BUILDING] Searching for variation with name containing: '{variation_name_lower}'")
                            print(f"DEBUG: [RESPONSE BUILDING] Total variations to search: {len(all_variations)}")
                            # Debug: List all variations
                            for idx, v in enumerate(all_variations):
                                print(f"DEBUG: [RESPONSE BUILDING] Variation {idx+1}: Name='{v.benefit_name}', Description='{v.benefit_description}'")
                            for v in all_variations:
                                v_name_lower = (v.benefit_name or "").lower()
                                v_desc_lower = (v.benefit_description or "").lower()
                                print(f"DEBUG: [RESPONSE BUILDING] Checking variation: name='{v.benefit_name}', desc='{v.benefit_description}'")
                                # Check if variation name contains the extracted name, or vice versa
                                name_match = (variation_name_lower in v_name_lower or v_name_lower in variation_name_lower or
                                             variation_name_lower in v_desc_lower or v_desc_lower in variation_name_lower)
                                # Also check if it's an exclusion variation
                                var_indicates_exclusion = any(phrase in v_desc_lower or phrase in v_name_lower for phrase in exclusion_phrases)
                                print(f"DEBUG: [RESPONSE BUILDING] name_match={name_match}, var_indicates_exclusion={var_indicates_exclusion}")
                                if name_match and var_indicates_exclusion:
                                    found_exclusion_variation = v
                                    print(f"DEBUG: [RESPONSE BUILDING] Found variation by name from comparison_reason: '{v.benefit_name}' - '{v.benefit_description}'")
                                    break
                                # Also check if name contains "remove" or "not covered" even if name doesn't match exactly
                                elif var_indicates_exclusion and ("remove" in v_name_lower or "not covered" in v_desc_lower):
                                    if not found_exclusion_variation:  # Only set if we haven't found a better match
                                        found_exclusion_variation = v
                                        print(f"DEBUG: [RESPONSE BUILDING] Found exclusion variation by exclusion phrases: '{v.benefit_name}' - '{v.benefit_description}'")
                        except Exception as e:
                            print(f"DEBUG: [RESPONSE BUILDING] Error extracting variation name from comparison_reason: {e}")
                    
                    # Try to find the early exclusion variation by ID first (if stored)
                    found_exclusion_variation = None
                    # First, try to use the stored variation object directly
                    if 'early_exclusion_variation_object' in locals():
                        stored_obj = early_exclusion_variation_object
                        # Try to find it in all_variations by ID
                        for v in all_variations:
                            if v.plan_coverage_id == stored_obj.plan_coverage_id and v.benefit_id == stored_obj.benefit_id:
                                found_exclusion_variation = v
                                print(f"DEBUG: [RESPONSE BUILDING] Found early exclusion variation by stored object ID: '{v.benefit_name}' - '{v.benefit_description}'")
                                endpoint_logger.info(f"[RESPONSE BUILDING] Found early exclusion variation by stored object ID: '{v.benefit_name}' - '{v.benefit_description}'")
                                break
                    # If not found, try using stored dict
                    if not found_exclusion_variation and 'early_exclusion_variation_stored' in locals():
                        stored = early_exclusion_variation_stored
                        for v in all_variations:
                            if v.plan_coverage_id == stored['plan_coverage_id'] and v.benefit_id == stored['benefit_id']:
                                found_exclusion_variation = v
                                print(f"DEBUG: [RESPONSE BUILDING] Found early exclusion variation by stored dict ID: '{v.benefit_name}' - '{v.benefit_description}'")
                                endpoint_logger.info(f"[RESPONSE BUILDING] Found early exclusion variation by stored dict ID: '{v.benefit_name}' - '{v.benefit_description}'")
                                break
                    
                    # If not found by ID, find by ai_recommended=True and exclusion phrases
                    # ALSO: Search ALL variations for exclusion matches (in case ai_recommended wasn't set correctly)
                    if not found_exclusion_variation:
                        print(f"DEBUG: [RESPONSE BUILDING] Searching for exclusion variations. Total variations: {len(all_variations)}")
                        # Find the variation that was marked as recommended from early exclusion check
                        # Prioritize variations with "not covered" or "remove" in description
                        recommended_vars = [v for v in all_variations if v.ai_recommended == True]
                        print(f"DEBUG: [RESPONSE BUILDING] Found {len(recommended_vars)} variations with ai_recommended=True: {[(v.benefit_name, v.benefit_description) for v in recommended_vars]}")
                        
                        # First, try to find by ai_recommended=True
                        for v in all_variations:
                            if v.ai_recommended == True:
                                var_desc_lower = (v.benefit_description or "").lower()
                                var_name_lower = (v.benefit_name or "").lower()
                                var_indicates_exclusion = any(phrase in var_desc_lower or phrase in var_name_lower for phrase in exclusion_phrases)
                                print(f"DEBUG: [RESPONSE BUILDING] Checking ai_recommended variation: name='{v.benefit_name}', desc='{v.benefit_description}', indicates_exclusion={var_indicates_exclusion}")
                                if var_indicates_exclusion:
                                    # Prefer "not covered" over "nil", and "remove" over "nil"
                                    if "not covered" in var_desc_lower or "remove" in var_name_lower:
                                        found_exclusion_variation = v
                                        print(f"DEBUG: [RESPONSE BUILDING] Found EXACT exclusion match (ai_recommended): '{v.benefit_name}' - '{v.benefit_description}'")
                                        endpoint_logger.info(f"[RESPONSE BUILDING] Found EXACT exclusion match: '{v.benefit_name}' - '{v.benefit_description}'")
                                        break
                                    elif not found_exclusion_variation:
                                        found_exclusion_variation = v
                                        print(f"DEBUG: [RESPONSE BUILDING] Found PARTIAL exclusion match (ai_recommended): '{v.benefit_name}' - '{v.benefit_description}'")
                                        endpoint_logger.info(f"[RESPONSE BUILDING] Found PARTIAL exclusion match: '{v.benefit_name}' - '{v.benefit_description}'")
                        
                        # If still not found, search ALL variations for exclusion matches (fallback)
                        if not found_exclusion_variation:
                            print(f"DEBUG: [RESPONSE BUILDING] Not found by ai_recommended, searching ALL variations for exclusion matches")
                            for v in all_variations:
                                var_desc_lower = (v.benefit_description or "").lower()
                                var_name_lower = (v.benefit_name or "").lower()
                                var_indicates_exclusion = any(phrase in var_desc_lower or phrase in var_name_lower for phrase in exclusion_phrases)
                                if var_indicates_exclusion:
                                    # Prefer "not covered" or "remove" over "nil"
                                    if "not covered" in var_desc_lower or "remove" in var_name_lower:
                                        found_exclusion_variation = v
                                        print(f"DEBUG: [RESPONSE BUILDING] Found EXACT exclusion match (all variations): '{v.benefit_name}' - '{v.benefit_description}'")
                                        endpoint_logger.info(f"[RESPONSE BUILDING] Found EXACT exclusion match (all variations): '{v.benefit_name}' - '{v.benefit_description}'")
                                        break
                                    elif not found_exclusion_variation:
                                        found_exclusion_variation = v
                                        print(f"DEBUG: [RESPONSE BUILDING] Found PARTIAL exclusion match (all variations): '{v.benefit_name}' - '{v.benefit_description}'")
                                        endpoint_logger.info(f"[RESPONSE BUILDING] Found PARTIAL exclusion match (all variations): '{v.benefit_name}' - '{v.benefit_description}'")
                    
                    if found_exclusion_variation:
                        matched_variations_list = []  # Clear any defaults
                        matched_variations_list.append(found_exclusion_variation)
                        early_exclusion_match_found = True  # CRITICAL: Set this flag to prevent later exclusion check
                        exclusion_match_found = True
                        meets_requirement = True
                        # comparison_reason already set from early match
                        print(f"DEBUG: [RESPONSE BUILDING] Using early exclusion match: '{found_exclusion_variation.benefit_name}' - '{found_exclusion_variation.benefit_description}', early_exclusion_match_found set to True")
                        endpoint_logger.info(f"[RESPONSE BUILDING] Using early exclusion match: '{found_exclusion_variation.benefit_name}' - '{found_exclusion_variation.benefit_description}'")
                    else:
                        print(f"DEBUG: [RESPONSE BUILDING] Early exclusion match detected but found_exclusion_variation is None")
                        endpoint_logger.warning(f"[RESPONSE BUILDING] Early exclusion match detected but no matching variation found")
                        # List all variations with ai_recommended=True for debugging
                        recommended_vars = [v for v in all_variations if v.ai_recommended == True]
                        print(f"DEBUG: [RESPONSE BUILDING] Variations with ai_recommended=True: {[(v.benefit_name, v.benefit_description) for v in recommended_vars]}")
                        endpoint_logger.info(f"[RESPONSE BUILDING] Variations with ai_recommended=True: {[(v.benefit_name, v.benefit_description) for v in recommended_vars]}")
                        # CRITICAL: Even if variation not found, set early_exclusion_match_found to prevent later exclusion check
                        # The comparison_reason already indicates we found an exclusion match
                        if comparison_reason and ("exclusion" in comparison_reason.lower() or "not covered" in comparison_reason.lower() or "remove" in comparison_reason.lower()):
                            early_exclusion_match_found = True
                            # Clear any defaults that might have been added
                            matched_variations_list = []
                            print(f"DEBUG: [RESPONSE BUILDING] Setting early_exclusion_match_found=True based on comparison_reason, cleared matched_variations_list to prevent later exclusion check")
                            endpoint_logger.info(f"[RESPONSE BUILDING] Setting early_exclusion_match_found=True based on comparison_reason")
                else:
                    endpoint_logger.info(f"[RESPONSE BUILDING] Early match found but not an exclusion match: '{comparison_reason}'")
            
            # Add default value if exists (but skip if we already have an exclusion match)
            # DOUBLE CHECK: Also verify comparison_reason doesn't indicate exclusion
            comparison_reason_indicates_exclusion_check = comparison_reason and ("exclusion" in comparison_reason.lower() or "not covered" in comparison_reason.lower() or "remove" in comparison_reason.lower())
            if not early_exclusion_match_found and not comparison_reason_indicates_exclusion_check:
                endpoint_logger.info(f"[RESPONSE BUILDING] No early exclusion match found, proceeding with normal logic")
                default_variations = [
                    v for v in all_variations 
                    if (v.additional_premium is None or v.additional_premium == 0.0)
                ]
                if default_variations:
                    matched_variations_list.append(default_variations[0])  # Add first default value
            else:
                default_variations = []
                if early_exclusion_match_found or comparison_reason_indicates_exclusion_check:
                    print(f"DEBUG: [RESPONSE BUILDING] Skipping defaults - early_exclusion_match_found: {early_exclusion_match_found}, comparison_reason_indicates_exclusion: {comparison_reason_indicates_exclusion_check}")
            
            # If TOB indicates exclusion AND no early exclusion match was found, find matching exclusion variations
            # Priority: exact phrase match > partial match
            # IMPORTANT: Only run this if early exclusion match was NOT found
            # DOUBLE CHECK: Also verify comparison_reason doesn't already indicate an exclusion match
            comparison_reason_indicates_exclusion = comparison_reason and ("exclusion" in comparison_reason.lower() or "not covered" in comparison_reason.lower() or "remove" in comparison_reason.lower())
            if tob_indicates_exclusion and not early_exclusion_match_found and not comparison_reason_indicates_exclusion:
                print(f"DEBUG: [RESPONSE BUILDING] Running later exclusion check - early_exclusion_match_found: {early_exclusion_match_found}, tob_indicates_exclusion: {tob_indicates_exclusion}")
                endpoint_logger.info(f"[RESPONSE BUILDING] Running later exclusion check - early_exclusion_match_found: {early_exclusion_match_found}, tob_indicates_exclusion: {tob_indicates_exclusion}")
                
                exclusion_match_found = False
                # Determine which exclusion phrase TOB uses (for exact matching)
                tob_exclusion_phrase = None
                for phrase in exclusion_phrases:
                    if phrase in tob_lower:
                        tob_exclusion_phrase = phrase
                        break
                
                # Collect all exact matches first (prioritize description over name)
                exact_exclusion_matches = []
                partial_exclusion_matches = []
                
                # Debug: Log what we're looking for
                endpoint_logger.info(f"[EXCLUSION MATCH] TOB exclusion phrase: '{tob_exclusion_phrase}', TOB value: '{benefit_value}'")
                endpoint_logger.info(f"[EXCLUSION MATCH] Checking {len(all_variations)} variations")
                
                for v in all_variations:
                    var_desc_lower = (v.benefit_description or "").lower().strip()
                    var_name_lower = (v.benefit_name or "").lower().strip()
                    
                    # Debug: Log variation details
                    if "not covered" in var_desc_lower or "not covered" in var_name_lower or "nil" in var_desc_lower:
                        endpoint_logger.info(f"[EXCLUSION MATCH] Variation: name='{v.benefit_name}', desc='{v.benefit_description}'")
                    
                    # Check for exact phrase match in description first (more reliable)
                    if tob_exclusion_phrase:
                        # Exact match: TOB says "not covered" and variation description says "not covered"
                        # Check if the exact phrase appears (case-insensitive)
                        exact_desc_match = tob_exclusion_phrase in var_desc_lower
                        exact_name_match = tob_exclusion_phrase in var_name_lower
                        
                        if exact_desc_match:
                            exact_exclusion_matches.append(v)
                            endpoint_logger.info(f"[EXCLUSION MATCH] Found EXACT match in description: '{v.benefit_name}' - '{v.benefit_description}'")
                        # Also check name if description doesn't match
                        elif exact_name_match:
                            exact_exclusion_matches.append(v)
                            endpoint_logger.info(f"[EXCLUSION MATCH] Found EXACT match in name: '{v.benefit_name}' - '{v.benefit_description}'")
                    
                    # Check for any exclusion phrase match (fallback for partial matches)
                    # Only add to partial if it's not already an exact match
                    is_exact_match = tob_exclusion_phrase and (
                        (tob_exclusion_phrase in var_desc_lower) or
                        (tob_exclusion_phrase in var_name_lower)
                    )
                    
                    if not is_exact_match:
                        var_indicates_exclusion = any(phrase in var_desc_lower or phrase in var_name_lower for phrase in exclusion_phrases)
                        if var_indicates_exclusion:
                            partial_exclusion_matches.append(v)
                            endpoint_logger.info(f"[EXCLUSION MATCH] Found PARTIAL match: '{v.benefit_name}' - '{v.benefit_description}'")
                
                # Use exact match if found, otherwise use partial match
                # Prefer variations with the exclusion phrase in description over name
                exclusion_variation = None
                endpoint_logger.info(f"[EXCLUSION MATCH] Found {len(exact_exclusion_matches)} exact matches, {len(partial_exclusion_matches)} partial matches")
                
                if exact_exclusion_matches:
                    # Prefer variations where description matches (not just name)
                    desc_matches = [v for v in exact_exclusion_matches if tob_exclusion_phrase in (v.benefit_description or "").lower()]
                    exclusion_variation = desc_matches[0] if desc_matches else exact_exclusion_matches[0]
                    endpoint_logger.info(f"[EXCLUSION MATCH] Selected EXACT match: '{exclusion_variation.benefit_name}' - '{exclusion_variation.benefit_description}'")
                elif partial_exclusion_matches:
                    exclusion_variation = partial_exclusion_matches[0]
                    endpoint_logger.info(f"[EXCLUSION MATCH] Selected PARTIAL match: '{exclusion_variation.benefit_name}' - '{exclusion_variation.benefit_description}'")
                else:
                    endpoint_logger.warning(f"[EXCLUSION MATCH] No exclusion matches found for TOB: '{benefit_value}'")
                
                if exclusion_variation:
                    # Skip if it's a duplicate of default value (but keep the default)
                    if default_variations and exclusion_variation.plan_coverage_id == default_variations[0].plan_coverage_id and exclusion_variation.benefit_id == default_variations[0].benefit_id:
                        # Default is already an exclusion match, use it
                        exclusion_match_found = True
                    else:
                        # Remove default if we found a better exclusion match (unless default is the exact match)
                        if default_variations and exact_exclusion_matches and exclusion_variation.plan_coverage_id != default_variations[0].plan_coverage_id:
                            matched_variations_list = []  # Clear default, use exact match instead
                        
                        # Add exclusion match to matched_variations_list
                        # CRITICAL: Only add if we don't already have an early exclusion match
                        # Check comparison_reason to see if it already indicates an exclusion match
                        comparison_reason_already_has_exclusion = comparison_reason and ("exclusion" in comparison_reason.lower() or "not covered" in comparison_reason.lower() or "remove" in comparison_reason.lower())
                        if not comparison_reason_already_has_exclusion:
                            matched_variations_list.append(exclusion_variation)
                            exclusion_match_found = True
                            meets_requirement = True
                            match_type = "exact" if exact_exclusion_matches else "partial"
                            comparison_reason = f"TOB indicates exclusion ({benefit_value}) - matched {match_type} variation: {exclusion_variation.benefit_name}"
                        else:
                            print(f"DEBUG: [EXCLUSION MATCH] Skipping later exclusion match '{exclusion_variation.benefit_name}' because comparison_reason already indicates exclusion: '{comparison_reason}'")
                            endpoint_logger.warning(f"[EXCLUSION MATCH] Skipping later exclusion match because early exclusion match already found")
            else:
                exclusion_match_found = False
                if tob_indicates_exclusion:
                    print(f"DEBUG: [RESPONSE BUILDING] Skipping later exclusion check - early_exclusion_match_found: {early_exclusion_match_found}, comparison_reason_indicates_exclusion: {comparison_reason_indicates_exclusion}, tob_indicates_exclusion: {tob_indicates_exclusion}")
                    endpoint_logger.info(f"[RESPONSE BUILDING] Skipping later exclusion check - early_exclusion_match_found: {early_exclusion_match_found}")
            
            # Only add recommended variation if TOB does NOT match default value AND no exclusion match was found
            if not tob_matches_default and not exclusion_match_found:
                # Fallback: if no ai_recommended set yet but TOB has numeric value, select best paid variation
                if tob_numeric_value is not None and not any(v.ai_recommended for v in all_variations):
                    best_var = None
                    best_var_value = None
                    for v in all_variations:
                        if v.additional_premium is None or v.additional_premium == 0.0:
                            continue
                        desc = v.benefit_description or v.benefit_name or ""
                        var_numeric = _extract_numeric_value(desc)
                        if var_numeric is None:
                            continue
                        var_currency = _detect_currency(desc)
                        tob_amount_for_comp = tob_numeric_value
                        if var_currency and tob_currencies:
                            if var_currency in tob_currencies:
                                tob_amount_for_comp = tob_currencies[var_currency]
                            else:
                                primary_tob_currency = tob_currency or (list(tob_currencies.keys())[0] if tob_currencies else None)
                                if primary_tob_currency and primary_tob_currency in tob_currencies:
                                    tob_amount_for_comp = _convert_currency(
                                        tob_currencies[primary_tob_currency],
                                        primary_tob_currency,
                                        var_currency
                                    )
                        elif tob_currency and var_currency and tob_currency != var_currency:
                            tob_amount_for_comp = _convert_currency(tob_numeric_value, tob_currency, var_currency)
                        
                        if var_numeric >= tob_amount_for_comp:
                            if best_var_value is None or var_numeric < best_var_value:
                                best_var = v
                                best_var_value = var_numeric
                    
                    if best_var:
                        for i, var in enumerate(all_variations):
                            if (var.plan_coverage_id == best_var.plan_coverage_id and
                                var.benefit_id == best_var.benefit_id):
                                all_variations[i] = VariationBenefitResponse(
                                    plan_coverage_id=var.plan_coverage_id,
                                    benefit_id=var.benefit_id,
                                    benefit_name=var.benefit_name,
                                    benefit_description=var.benefit_description,
                                    category_name=var.category_name,
                                    is_covered=var.is_covered,
                                    note=var.note,
                                    sequence=var.sequence,
                                    limit_value=var.limit_value,
                                    additional_premium=var.additional_premium,
                                    ai_recommended=True
                                )
                                break
                # Add recommended variation if exists
                # Include variations with additional_premium > 0 OR "Not Covered"/"Remove" variations (even if additional_premium = 0)
                # Also ensure it's not a duplicate of the default value
                # CRITICAL: Filter by percentage if TOB has percentage requirement
                recommended_variations = []
                
                for v in all_variations:
                    if v.ai_recommended == True:
                        # Check if this is a "Not Covered" or "Remove" variation
                        var_desc_lower = (v.benefit_description or v.benefit_name or "").lower()
                        var_indicates_exclusion = any(phrase in var_desc_lower for phrase in exclusion_phrases)
                        
                        # Include if:
                        # 1. It's an actual variation (additional_premium > 0), OR
                        # 2. It's an exclusion match (TOB says "not covered" and variation says "not covered")
                        is_actual_variation = v.additional_premium is not None and v.additional_premium > 0.0
                        is_exclusion_match = tob_indicates_exclusion and var_indicates_exclusion
                        
                        if not (is_actual_variation or is_exclusion_match):
                            continue  # Skip variations that don't meet criteria
                        
                        # Skip if it's a duplicate of default value
                        if default_variations and v.plan_coverage_id == default_variations[0].plan_coverage_id and v.benefit_id == default_variations[0].benefit_id:
                            continue
                        
                        # CRITICAL: If TOB has percentage, only include variations that match the percentage
                        # BUT: Skip percentage check for exclusion matches (e.g., "Not Covered" doesn't have percentage)
                        if tob_percentage_value is not None and not is_exclusion_match:
                            desc = v.benefit_description or v.benefit_name or ""
                            var_pct_match = re.search(r'(\d+(?:\.\d+)?)\s*%', desc)
                            if var_pct_match:
                                var_percentage = float(var_pct_match.group(1))
                                if var_percentage != tob_percentage_value:
                                    print(f"DEBUG: [FINAL FILTER] Excluding {var_percentage}% variation from response - doesn't match TOB {tob_percentage_value}%: {desc}")
                                    continue  # Skip this variation - doesn't match percentage
                            else:
                                # Variation has no percentage but TOB requires percentage - skip it
                                print(f"DEBUG: [FINAL FILTER] Excluding variation without percentage from response - TOB requires {tob_percentage_value}%: {desc}")
                                continue
                        
                        recommended_variations.append(v)
                
                if recommended_variations:
                    matched_variations_list.append(recommended_variations[0])  # Add recommended variation
                else:
                    # Final fallback: if TOB is numeric and we still have only default, pick best paid variation
                    if tob_numeric_value is not None and not any(v.ai_recommended for v in all_variations):
                        best_var = None
                        best_var_value = None
                        for v in all_variations:
                            if v.additional_premium is None or v.additional_premium == 0.0:
                                continue
                            desc = v.benefit_description or v.benefit_name or ""
                            var_numeric = _extract_numeric_value(desc)
                            if var_numeric is None:
                                continue
                            var_currency = _detect_currency(desc)
                            tob_amount_for_comp = tob_numeric_value
                            if var_currency and tob_currencies:
                                if var_currency in tob_currencies:
                                    tob_amount_for_comp = tob_currencies[var_currency]
                                else:
                                    primary_tob_currency = tob_currency or (list(tob_currencies.keys())[0] if tob_currencies else None)
                                    if primary_tob_currency and primary_tob_currency in tob_currencies:
                                        tob_amount_for_comp = _convert_currency(
                                            tob_currencies[primary_tob_currency],
                                            primary_tob_currency,
                                            var_currency
                                        )
                            elif tob_currency and var_currency and tob_currency != var_currency:
                                tob_amount_for_comp = _convert_currency(tob_numeric_value, tob_currency, var_currency)
                            
                            if var_numeric >= tob_amount_for_comp:
                                if best_var_value is None or var_numeric < best_var_value:
                                    best_var = v
                                    best_var_value = var_numeric
                        if best_var:
                            matched_variations_list.append(best_var)
                            if not comparison_reason or "none match" in (comparison_reason or "").lower():
                                comparison_reason = f"Found next higher variation ({best_var.benefit_description or best_var.benefit_name}) >= TOB requirement ({tob_numeric_value:,.0f})"
                            meets_requirement = True
            
            # NOTE: "Nil" variations ARE valid exclusion matches for TOB "NIL" value
            # Don't clear them - they should be returned as-is when comparison_reason indicates exclusion with Nil match
            
            # Deduplicate matched_variations_list by (plan_coverage_id, benefit_id) to prevent duplicates
            seen_variation_keys = set()
            deduplicated_matched_variations = []
            for v in matched_variations_list:
                variation_key = (v.plan_coverage_id, v.benefit_id)
                if variation_key not in seen_variation_keys:
                    seen_variation_keys.add(variation_key)
                    deduplicated_matched_variations.append(v)
                else:
                    print(f"DEBUG: [RESPONSE BUILDING] Skipping duplicate variation: '{v.benefit_name}' (plan_coverage_id={v.plan_coverage_id}, benefit_id={v.benefit_id})")
            
            # Update matched_variations_list with deduplicated list
            matched_variations_list = deduplicated_matched_variations
            
            # Always add result if we have matched variations OR if TOB indicates exclusion (even if no match found)
            # If TOB matches default, matched_variations_list will only contain the default variation
            # If TOB doesn't match default, matched_variations_list will contain default + recommended variation
            # If TOB indicates exclusion, matched_variations_list will contain the exclusion match
            if matched_variations_list or tob_indicates_exclusion:
                # If exclusion match was attempted but no variation found, set appropriate reason
                if tob_indicates_exclusion and not matched_variations_list:
                    comparison_reason = f"TOB indicates exclusion ({benefit_value}) but no matching exclusion variation found"
                    meets_requirement = False
                
                results.append(
                    PlanVariationMatchResponse(
                        plan_id=plan_id,
                        filename=tob.filename,
                        category=tob.category,
                        variation_category_id=variation_category_id,
                        variation_category_name=variation_category_name,
                        tob_value=str(benefit_value),
                        tob_numeric_value=display_numeric_value,
                        matched_variations=matched_variations_list,
                        meets_requirement=meets_requirement,
                        comparison_reason=comparison_reason
                    )
                )
            continue  # Skip LLM processing
    
    # Execute all LLM calls in parallel using ThreadPoolExecutor
    if llm_tasks:
        # Use more workers for faster parallel execution (up to 20 concurrent LLM calls)
        max_workers = min(20, len(llm_tasks))
        executor = ThreadPoolExecutor(max_workers=max_workers)
        loop = asyncio.get_event_loop()
        
        # Execute all LLM calls in parallel
        llm_results = await asyncio.gather(*[
            loop.run_in_executor(executor, task["task"])
            for task in llm_tasks
        ], return_exceptions=True)
        
        executor.shutdown(wait=False)
        
        # Process LLM results
        for i, (llm_result, task_data) in enumerate(zip(llm_results, llm_tasks)):
            if isinstance(llm_result, Exception):
                # Handle error - use fallback
                context = task_data["context"]
                matched_variations = []
                meets_requirement = False
                comparison_reason = f"Error processing: {str(llm_result)}"
            else:
                context = task_data["context"]
                all_variations = context["all_variations"]
                
                # Update variations with LLM results
                llm_matched_map = {}
                for llm_var in llm_result.get("matched_variations", []):
                    key = (llm_var.get("plan_coverage_id"), llm_var.get("benefit_id"))
                    llm_matched_map[key] = llm_var
                
                best_match = llm_result.get("best_match")
                best_match_key = None
                if best_match:
                    best_match_key = (best_match.get("plan_coverage_id"), best_match.get("benefit_id"))
                
                # Find default value and recommended variation
                default_variation = None
                recommended_variation = None
                
                # First, find default value
                for var in all_variations:
                    if var.additional_premium is None or var.additional_premium == 0.0:
                        default_variation = var
                        break
                
                # Then, find recommended variation from LLM matches
                for var in all_variations:
                    key = (var.plan_coverage_id, var.benefit_id)
                    matched_var = llm_matched_map.get(key)
                    
                    if matched_var:
                        is_best = (best_match_key == key) if best_match_key else matched_var.get("ai_recommended", False)
                        if is_best:
                            # Only mark as recommended if it's an actual variation (additional_premium > 0)
                            should_recommend = var.additional_premium is not None and var.additional_premium > 0.0
                            # This is the recommended one - store it
                            recommended_variation = VariationBenefitResponse(
                                plan_coverage_id=var.plan_coverage_id,
                                benefit_id=var.benefit_id,
                                benefit_name=var.benefit_name,
                                benefit_description=None,  # Remove description to reduce payload
                                category_name=None,  # Remove category_name
                                is_covered=True,  # Always true for variations
                                note=None,  # Remove note
                                sequence=0,  # Not needed
                                limit_value=var.limit_value,
                                additional_premium=var.additional_premium,
                                ai_recommended=should_recommend
                            )
                            break  # Found the best match, no need to continue
                
                # If no recommended variation found from LLM matches, use first matched variation
                if not recommended_variation and llm_matched_map:
                    # Fallback: use first matched variation (but only if it's an actual variation, not default)
                    for var in all_variations:
                        # Skip default values
                        if var.additional_premium is None or var.additional_premium == 0.0:
                            continue
                        
                        key = (var.plan_coverage_id, var.benefit_id)
                        if key in llm_matched_map:
                            recommended_variation = VariationBenefitResponse(
                                plan_coverage_id=var.plan_coverage_id,
                                benefit_id=var.benefit_id,
                                benefit_name=var.benefit_name,
                                benefit_description=None,
                                category_name=None,
                                is_covered=True,
                                note=None,
                                sequence=0,
                                limit_value=var.limit_value,
                                additional_premium=var.additional_premium,
                                ai_recommended=True
                            )
                            break
                
                # Include default value and recommended variation in response
                # Logic:
                # - If TOB matches default value: Only return default value with ai_recommended=False
                # - If TOB doesn't match default value: Return default value (if exists) + recommended variation
                matched_variations = []
                
                # Add default value if exists
                if default_variation:
                    matched_variations.append(default_variation)
                
                # Only add recommended variation if TOB does NOT match default value
                if not tob_matches_default and recommended_variation:
                    matched_variations.append(recommended_variation)
                
                # Deduplicate matched_variations by (plan_coverage_id, benefit_id) to prevent duplicates
                # (in case default and recommended are the same variation)
                seen_variation_keys = set()
                deduplicated_matched_variations = []
                for v in matched_variations:
                    variation_key = (v.plan_coverage_id, v.benefit_id)
                    if variation_key not in seen_variation_keys:
                        seen_variation_keys.add(variation_key)
                        deduplicated_matched_variations.append(v)
                matched_variations = deduplicated_matched_variations
                
                meets_requirement = llm_result.get("meets_requirement", False)
                comparison_reason = llm_result.get("reasoning", "") or "LLM comparison completed"
            
            # Format numeric value
            display_numeric_value = None
            if context["tob_numeric_value"] is not None:
                if context["is_percentage_comparison"]:
                    display_numeric_value = context["tob_percentage"]
                else:
                    display_numeric_value = context["tob_numeric_value"]
            
            # Only add result if there's a recommended variation
            if matched_variations:
                results.append(
                    PlanVariationMatchResponse(
                        plan_id=context["plan_id"],
                        filename=context["tob"].filename,
                        category=context["tob"].category,
                        variation_category_id=context["variation_category_id"],
                        variation_category_name=context["variation_category_name"],
                        tob_value=str(context["benefit_value"]),
                        tob_numeric_value=display_numeric_value,
                        matched_variations=matched_variations,  # Only recommended variation
                        meets_requirement=meets_requirement,
                        comparison_reason=comparison_reason[:100] if comparison_reason else None  # Truncate to 100 chars
                    )
                )
    
    # If female flag is explicitly False, remove all maternity-related variations
    # from the response (Maternity Limit, Maternity Co-Pay OP, Maternity Co-Pay IP).
    # When female is True or not provided, keep all variations as-is.
    if female is False:
        maternity_variation_names = {
            "Maternity Limit",
            "Maternity Co-Pay OP",
            "Maternity Co-Pay IP",
        }
        results = [
            r for r in results
            if r.variation_category_name not in maternity_variation_names
        ]
    
    # Sort results by category (A first, then B), then by plan_id
    def sort_key(result: PlanVariationMatchResponse) -> tuple:
        # Category A (current_tobs) comes before B (other_tobs)
        category_order = {"A": 0, "B": 1, None: 2}
        return (category_order.get(result.category, 2), result.plan_id, result.variation_category_id)
    
    results.sort(key=sort_key)
    
    # Create summary
    summary = {
        "total_tobs": len(all_tobs),
        "total_matches": len(results),
        "plans_analyzed": len(set(tob.plan_id for tob in all_tobs)),
        "variations_found": sum(len(r.matched_variations) for r in results)
    }
    
    return PlanVariationsByBenefitPointersResponse(
        results=results,
        summary=summary
    )

