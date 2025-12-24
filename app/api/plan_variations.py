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
    
    def _extract_numeric_value(text: Optional[str]) -> Optional[float]:
        """Extract numeric value from text like 'AED 2,500,000' or 'AED 1 Million'."""
        if not text:
            return None
        
        if isinstance(text, (int, float)):
            return float(text)
        
        if not isinstance(text, str):
            text = str(text)
        
        normalized = text.upper()
        # Remove currency prefixes
        for prefix in ("AED", "USD", "EUR", "GBP"):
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
    
    def _extract_numeric_value_from_benefit_pointer(benefit_value: Any) -> Optional[float]:
        """
        Extract numeric value from benefit pointer, preferring currency amounts over percentages.
        Handles multi-currency strings and complex formats.
        """
        if not benefit_value:
            return None
        
        if isinstance(benefit_value, (int, float)):
            return float(benefit_value)
        
        if not isinstance(benefit_value, str):
            benefit_value = str(benefit_value)
        
        # Handle multi-currency format: "USD: 1000000; AED: 3672500; GBP: 750000; EUR: 900000"
        # Prefer AED, then USD, then others
        if ';' in benefit_value or (':' in benefit_value and any(currency in benefit_value.upper() for currency in ['USD', 'AED', 'EUR', 'GBP'])):
            currency_values = {}
            # Split by semicolon or comma
            parts = re.split(r'[;,]', benefit_value)
            for part in parts:
                if ':' in part:
                    key_value = part.split(':', 1)
                    if len(key_value) == 2:
                        currency = key_value[0].strip().upper()
                        value_str = key_value[1].strip()
                        # Extract numeric value
                        num_match = re.search(r'(\d+(?:[,\s]\d+)*)', value_str.replace(',', '').replace(' ', ''))
                        if num_match:
                            try:
                                currency_values[currency] = float(num_match.group(1).replace(',', '').replace(' ', ''))
                            except:
                                pass
            
            # Prefer AED, then USD, then first available
            if currency_values:
                if 'AED' in currency_values:
                    return currency_values['AED']
                elif 'USD' in currency_values:
                    return currency_values['USD']
                else:
                    return list(currency_values.values())[0]
        
        # Look for currency amounts first (AED, USD, EUR, GBP)
        # Pattern: "AED 30,000" or "AED 5,000,000" or "Outside UAE: AED 30,000"
        currency_patterns = [
            (r'AED[:\s]+(\d+(?:[,\s]\d+)*)', True),  # AED first (preferred)
            (r'USD[:\s]+(\d+(?:[,\s]\d+)*)', False),
            (r'EUR[:\s]+(\d+(?:[,\s]\d+)*)', False),
            (r'GBP[:\s]+(\d+(?:[,\s]\d+)*)', False)
        ]
        
        currency_value = None
        for pattern, is_preferred in currency_patterns:
            matches = re.finditer(pattern, benefit_value, re.IGNORECASE)
            for match in matches:
                try:
                    value_str = match.group(1).replace(',', '').replace(' ', '')
                    value = float(value_str)
                    # If AED, return immediately
                    if is_preferred:
                        return value
                    # Store first non-AED currency match as fallback
                    if currency_value is None:
                        currency_value = value
                except:
                    continue
        
        # If we found a currency value (non-AED), return it
        if currency_value is not None:
            return currency_value
        
        # For percentage-based benefits, extract percentage value
        # Check if this is a percentage-only benefit (no currency amounts found)
        if '%' in benefit_value and currency_value is None:
            pct_match = re.search(r'(\d+(?:\.\d+)?)\s*%', benefit_value)
            if pct_match:
                # Return percentage as negative to distinguish from currency amounts
                # We'll handle this specially in comparison logic
                return -float(pct_match.group(1))
        
        # Fallback: use standard extraction (but prefer larger values)
        normalized = benefit_value.upper().replace(",", "")
        numbers = re.findall(r'(\d+(?:\.\d+)?)', normalized)
        if numbers:
            num_values = [float(n) for n in numbers]
            # Return the largest number (usually the main amount, not a percentage)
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
        "Outpatient Physiotherapy": "Outpatient Physiotherapy"
    }
    
    # Initialize LLM comparison service with Gemini for this specific endpoint
    # This endpoint uses Gemini to reduce OpenAI API calls and costs
    endpoint_logger = logging.getLogger(__name__)
    endpoint_logger.info("Using GEMINI for /plans/variations endpoint comparison")
    llm_comparison_service = VariationLLMComparisonService(provider_override='gemini')
    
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
            # Skip if benefit value is None or empty
            if benefit_value is None or (isinstance(benefit_value, str) and not benefit_value.strip()):
                continue
            
            # Get variation category name
            variation_category_name = benefit_to_variation_mapping.get(benefit_name)
            if not variation_category_name:
                continue
            
            # Get variation category ID from database
            category_query = text("""
                SELECT ID, VariationCategoryName
                FROM dbo.VariationBenefitCategory
                WHERE VariationCategoryName = :var_name
                  AND IsArchived = 0
            """)
            
            category_result = sql_server_db.execute(category_query, {"var_name": variation_category_name})
            category_row = category_result.fetchone()
            
            if not category_row:
                # Variation category not found in database, skip
                continue
            
            variation_category_id = category_row[0]
            
            # Extract numeric value from benefit pointer with improved logic
            # Prefer currency amounts (AED) over percentages
            tob_numeric_value = _extract_numeric_value_from_benefit_pointer(benefit_value)
            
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
                
                # For percentage comparisons
                if is_percentage_comparison:
                    # Extract percentage from variation description or note
                    var_pct_match = re.search(r'(\d+(?:\.\d+)?)\s*%', variation_desc or variation_note or "")
                    if var_pct_match:
                        var_percentage = float(var_pct_match.group(1))
                        # Variation meets requirement if its percentage >= TOB percentage
                        return var_percentage >= tob_percentage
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
                        # Variation meets requirement if its amount >= TOB amount
                        return variation_amount >= tob_numeric_value
                    return False
                
                # If we can't extract TOB numeric value, check coverage status
                # If TOB says "covered" or "100% covered", match variations that are covered
                if "covered" in tob_lower or "100%" in tob_lower:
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
                all_variations.sort(key=lambda x: (
                    x.limit_value if x.limit_value else float('inf'),
                    x.additional_premium if x.additional_premium is not None else float('inf')
                ))
                
                # Filter out default plan benefits first (those with additional_premium = 0.0 or null)
                # Only include actual variations (with additional premium)
                actual_variations = [
                    v for v in all_variations 
                    if v.additional_premium is not None and v.additional_premium != 0.0
                ]
                
                # Filter to only variations that meet the requirement (for meets_requirement flag)
                matching_variations = [
                    v for v in actual_variations 
                    if variation_meets_requirement(v.benefit_description or v.benefit_name or "")
                ]
                
                # Mark only the best matching variation as ai_recommended=True
                if matching_variations:
                    best_variation = matching_variations[0]  # Already sorted, first one is best
                    # Find and update the best variation in actual_variations
                    for i, var in enumerate(actual_variations):
                        if (var.plan_coverage_id == best_variation.plan_coverage_id and 
                            var.benefit_id == best_variation.benefit_id):
                            # Create updated variation with ai_recommended=True
                            actual_variations[i] = VariationBenefitResponse(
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
                
                # Use only actual variations (excluding default benefits)
                all_variations = actual_variations
            
            else:
                # For other variation categories, query HealthInsurancePlanBenefit directly
                # (same pattern as Annual Limit and get_plan_variations)
                # This ensures we get all variations stored in HealthInsurancePlanBenefit table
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
                      AND b.AdditionalPremium <> 0
                      AND c.IsVariation = 1
                      AND a.IsObsolete = 0
                      AND b.IsAvailable = 1
                    ORDER BY b.AdditionalPremium, b.ID
                """)
                
                variation_result = sql_server_db.execute(variation_query, {
                    "plan_id": plan_id,
                    "variation_category_id": variation_category_id
                })
                
                # Initialize empty list - we'll add result even if no variations found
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
                
                # If no variations found from HealthInsurancePlanBenefit, also check get_variation_details_for_plan
                # (which checks HealthInsurancePlanCoverage)
                if not all_variations:
                    variation_details = PlanVariationService.get_variation_details_for_plan(
                        sql_server_db, plan_id, variation_category_id
                    )
                    
                    if variation_details:
                        benefits = variation_details.get("benefits", [])
                        
                        for benefit in benefits:
                            benefit_desc = benefit.get("benefit_description") or benefit.get("benefit_name") or ""
                            benefit_note = benefit.get("note") or ""
                            
                            # Extract numeric value for display
                            variation_value = _extract_numeric_value(benefit_desc)
                            if variation_value is None:
                                variation_value = _extract_numeric_value(benefit_note)
                            
                            # Create variation with ai_recommended=False initially
                            # Use plan_benefit_id if available (from HealthInsurancePlanBenefit), otherwise plan_coverage_id
                            plan_coverage_id = benefit.get("plan_benefit_id") or benefit.get("plan_coverage_id", 0)
                            all_variations.append(
                                VariationBenefitResponse(
                                    plan_coverage_id=plan_coverage_id,
                                    benefit_id=benefit.get("benefit_id", 0),
                                    benefit_name=benefit.get("benefit_name"),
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
                
                # Sort by limit_value ascending, then by additional_premium ascending
                all_variations.sort(key=lambda x: (
                    x.limit_value if x.limit_value is not None else float('inf'),
                    x.additional_premium if x.additional_premium is not None else float('inf')
                ))
                
                # Filter out default plan benefits - only include actual variations
                # Actual variations must have additional_premium > 0 (not 0.0 or None)
                # Note: Variations from HealthInsurancePlanBenefit query already filtered by AdditionalPremium <> 0
                # But variations from get_variation_details_for_plan might include base benefits
                actual_variations = [
                    v for v in all_variations 
                    if v.additional_premium is not None and v.additional_premium > 0.0
                ]
                
                # Filter to only variations that meet the requirement (for meets_requirement flag)
                matching_variations = [
                    v for v in actual_variations 
                    if variation_meets_requirement(v.benefit_description or v.benefit_name or "", v.note)
                ]
                
                # Mark only the best matching variation as ai_recommended=True
                if matching_variations:
                    best_variation = matching_variations[0]  # Already sorted, first one is best
                    # Find and update the best variation in actual_variations
                    for i, var in enumerate(actual_variations):
                        if (var.plan_coverage_id == best_variation.plan_coverage_id and 
                            var.benefit_id == best_variation.benefit_id):
                            # Create updated variation with ai_recommended=True
                            actual_variations[i] = VariationBenefitResponse(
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
                
                # Use only actual variations (excluding default benefits)
                all_variations = actual_variations
            
            # Compare frontend payload value with benefit_descriptions from database
            # Note: all_variations is now filtered to only include actual variations (additional_premium > 0)
            # Use actual_variations (filtered to only include variations with additional_premium > 0)
            recommended_variation = None
            comparison_reason = ""
            meets_requirement = False
            
            # Extract numeric value from frontend payload (needed for both cases)
            frontend_numeric_value = _extract_numeric_value_from_benefit_pointer(benefit_value)
            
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
                # Use LLM for complex variations (has both percentage AND amount)
                # Examples: "20% up to max of AED 50", "10% max. of AED 25"
                if is_complex_variation:
                    # Convert variations to dict format for LLM service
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
                        for v in all_variations
                    ]
                    
                    # Use LLM to compare benefit pointer with variations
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
                            
                            for i, var in enumerate(all_variations):
                                if (var.plan_coverage_id == best_match_plan_coverage_id and 
                                    var.benefit_id == best_match_benefit_id):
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
                            
                            comparison_reason = llm_result.get("reasoning", "") or f"Found matching variation: {recommended_variation.benefit_name if recommended_variation else 'Unknown'}"
                            meets_requirement = llm_result.get("meets_requirement", True)
                        else:
                            # LLM didn't return a best_match, but should have per instructions
                            # Fallback: Find next higher variation using simple comparison
                            endpoint_logger.warning(f"LLM did not return best_match for {benefit_name}, using fallback to find next higher variation")
                            
                            # LLM should have returned a best_match per instructions, but didn't
                            # Fallback: Use first variation (LLM should handle this, but just in case)
                            if all_variations:
                                recommended_variation = all_variations[0]
                                all_variations[0] = VariationBenefitResponse(
                                    plan_coverage_id=recommended_variation.plan_coverage_id,
                                    benefit_id=recommended_variation.benefit_id,
                                    benefit_name=recommended_variation.benefit_name,
                                    benefit_description=recommended_variation.benefit_description,
                                    category_name=recommended_variation.category_name,
                                    is_covered=recommended_variation.is_covered,
                                    note=recommended_variation.note,
                                    sequence=recommended_variation.sequence,
                                    limit_value=recommended_variation.limit_value,
                                    additional_premium=recommended_variation.additional_premium,
                                    ai_recommended=True
                                )
                                recommended_variation = all_variations[0]
                                comparison_reason = llm_result.get("reasoning", "") or f"Selected variation: {recommended_variation.benefit_name}"
                                meets_requirement = False
                            else:
                                comparison_reason = llm_result.get("reasoning", "") or f"Found {len(all_variations)} variation(s) available, but none match the requirement"
                                meets_requirement = False
                    
                    except Exception as e:
                        # Fallback to simple comparison if LLM fails
                        endpoint_logger.warning(f"LLM comparison failed for {benefit_name}: {str(e)}, falling back to simple comparison")
                        is_complex_variation = False  # Fall through to simple comparison
                
                # Use simple comparison for non-complex variations or if LLM failed
                if not is_complex_variation:
                    # If percentage comparison, handle differently
                    if is_percentage_comparison:
                        # For percentage-based benefits, compare percentages
                        recommended_variation = None
                        exact_match = None
                        next_higher = None
                        
                        for var in all_variations:  # Use all_variations here since it's already filtered to actual_variations above
                            # Extract percentage from benefit_description
                            desc = var.benefit_description or var.benefit_name or ""
                            var_pct_match = re.search(r'(\d+(?:\.\d+)?)\s*%', desc)
                            if var_pct_match:
                                var_percentage = float(var_pct_match.group(1))
                                # Check for exact match
                                if var_percentage == tob_percentage and exact_match is None:
                                    exact_match = var
                                # Find next higher
                                if var_percentage >= tob_percentage and next_higher is None:
                                    next_higher = var
                        
                        recommended_variation = exact_match or next_higher
                        
                        if recommended_variation:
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
                        # For currency/amount comparisons, compare with benefit_descriptions
                        recommended_variation = None
                        exact_match = None
                        next_higher = None
                        
                        if frontend_numeric_value is not None and frontend_numeric_value > 0:
                            for var in all_variations:  # Use all_variations here since it's already filtered to actual_variations above
                                # Extract numeric value from benefit_description
                                desc = var.benefit_description or var.benefit_name or ""
                                var_numeric_value = _extract_numeric_value(desc)
                                
                                if var_numeric_value is not None:
                                    # Check for exact match (within small tolerance for floating point)
                                    if abs(var_numeric_value - frontend_numeric_value) < 0.01 and exact_match is None:
                                        exact_match = var
                                    # Find next higher
                                    if var_numeric_value >= frontend_numeric_value and next_higher is None:
                                        next_higher = var
                        
                        recommended_variation = exact_match or next_higher
                        
                        if recommended_variation:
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
                    
                    # Build comparison reason for simple comparison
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
                            if frontend_numeric_value:
                                comparison_reason = f"Found matching variation for {frontend_numeric_value:,.0f}"
                            else:
                                comparison_reason = f"Found matching variation: {recommended_variation.benefit_name}"
                        meets_requirement = True
            else:
                # No variations found for this category
                comparison_reason = "No variations available for this benefit category"
                meets_requirement = False
            
            # Format numeric value
            display_numeric_value = None
            if tob_numeric_value is not None:
                if is_percentage_comparison:
                    display_numeric_value = tob_percentage
                else:
                    display_numeric_value = tob_numeric_value
            
            # Always add result, even if no recommended variation found
            matched_variations_list = [recommended_variation] if recommended_variation else []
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
                
                # Only keep the recommended variation (ai_recommended=True)
                recommended_variation = None
                matched_variations = []
                
                for var in all_variations:
                    key = (var.plan_coverage_id, var.benefit_id)
                    matched_var = llm_matched_map.get(key)
                    
                    if matched_var:
                        is_best = (best_match_key == key) if best_match_key else matched_var.get("ai_recommended", False)
                        if is_best:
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
                                ai_recommended=True
                            )
                            break  # Found the best match, no need to continue
                
                # If no recommended variation found from LLM matches, use first matched variation
                if not recommended_variation and llm_matched_map:
                    # Fallback: use first matched variation
                    for var in all_variations:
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
                
                # Only include recommended variation in response
                if recommended_variation:
                    matched_variations = [recommended_variation]
                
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

