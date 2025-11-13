from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File
from sqlalchemy.orm import Session

from app.database import get_db, get_sql_server_db
from app.config import settings
from app.services.product_service import ProductService
from app.schemas.product import (
    ProductResponse,
    ProductDetailResponse,
    ProductWithRecommendationResponse,
    PlanSummaryResponse,
    PlanDetailResponse,
    PlanBenefitResponse,
    PlanCoverageResponse,
    PlanPriceResponse,
    NetworkResponse,
    FormulaResponse,
    FormulaDetailResponse,
)

router = APIRouter(tags=["products"])

@router.get("/products", response_model=List[ProductResponse])
def list_products(
    network_id: Optional[int] = Query(None, description="Filter by network ID"),
    include_archived: bool = Query(False, description="Include archived products"),
    db: Session = Depends(get_sql_server_db)
) -> List[ProductResponse]:
    """Get all products, optionally filtered by network"""
    products = ProductService.get_all_products(db, network_id=network_id, include_archived=include_archived)
    return [ProductResponse.model_validate(product) for product in products]


@router.get("/products/{product_id}", response_model=ProductDetailResponse)
def get_product(
    product_id: int,
    include_archived_plans: bool = Query(False, description="Include archived plans"),
    db: Session = Depends(get_sql_server_db)
) -> ProductDetailResponse:
    """Get product details with associated plans"""
    product = ProductService.get_product_by_id(db, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    product_response = ProductDetailResponse.model_validate(product)

    plans = ProductService.get_plans_by_product(
        db,
        product_id=product_id,
        include_archived=include_archived_plans
    )

    product_response.plans = [PlanSummaryResponse.model_validate(plan) for plan in plans]
    return product_response


@router.get("/products/{product_id}/plans", response_model=List[PlanSummaryResponse])
def get_product_plans(
    product_id: int,
    include_archived: bool = Query(False, description="Include archived plans"),
    db: Session = Depends(get_sql_server_db)
) -> List[PlanSummaryResponse]:
    """Get all plans for a specific product"""
    product = ProductService.get_product_by_id(db, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    plans = ProductService.get_plans_by_product(
        db,
        product_id=product_id,
        include_archived=include_archived
    )

    return [PlanSummaryResponse.model_validate(plan) for plan in plans]


@router.get("/plans", response_model=List[PlanSummaryResponse], tags=["plans"])
def list_plans(
    product_id: Optional[int] = Query(None, description="Filter by product ID"),
    network_id: Optional[int] = Query(None, description="Filter by network ID"),
    search: Optional[str] = Query(None, description="Search term for plan name or description"),
    include_archived: bool = Query(False, description="Include archived plans"),
    limit: int = Query(50, ge=1, le=200, description="Maximum number of plans to return"),
    db: Session = Depends(get_sql_server_db)
) -> List[PlanSummaryResponse]:
    """Search and list plans"""
    if search:
        plans = ProductService.search_plans(
            db,
            search_term=search,
            product_id=product_id,
            network_id=network_id,
            limit=limit,
            include_archived=include_archived
        )
    else:
        plans = ProductService.get_all_plans(
            db,
            product_id=product_id,
            network_id=network_id,
            include_archived=include_archived
        )

    return [PlanSummaryResponse.model_validate(plan) for plan in plans]


@router.get("/plans/{plan_id}", response_model=PlanDetailResponse, tags=["plans"])
def get_plan(plan_id: int, db: Session = Depends(get_sql_server_db)) -> PlanDetailResponse:
    """Get detailed information for a plan"""
    plan_details = ProductService.get_plan_with_details(db, plan_id)
    if not plan_details:
        raise HTTPException(status_code=404, detail="Plan not found")

    plan_response = PlanDetailResponse.model_validate(plan_details["plan"])

    if plan_details.get("product"):
        plan_response.product = ProductResponse.model_validate(plan_details["product"])

    if plan_details.get("network"):
        plan_response.network = NetworkResponse.model_validate(plan_details["network"])

    plan_response.benefits = [
        PlanBenefitResponse.model_validate(benefit)
        for benefit in plan_details["benefits"]
    ]

    plan_response.coverages = [
        PlanCoverageResponse.model_validate(coverage)
        for coverage in plan_details["coverages"]
    ]

    plan_response.prices = [
        PlanPriceResponse.model_validate(price)
        for price in plan_details["prices"]
    ]

    if plan_details.get("formula"):
        plan_response.formula = FormulaResponse.model_validate(plan_details["formula"])

    plan_response.formula_details = [
        FormulaDetailResponse.model_validate(detail)
        for detail in plan_details["formula_details"]
    ]

    return plan_response


@router.get("/networks", response_model=List[NetworkResponse], tags=["networks"])
def list_networks(
    include_archived: bool = Query(False, description="Include archived networks"),
    db: Session = Depends(get_sql_server_db)
) -> List[NetworkResponse]:
    """Get all networks"""
    networks = ProductService.get_all_networks(db, include_archived=include_archived)
    return [NetworkResponse.model_validate(network) for network in networks]


@router.post("/products-with-recommendation", response_model=List[ProductWithRecommendationResponse])
async def get_products_with_recommendation(
    current_tob: UploadFile = File(..., description="Current TOB document (required)"),
    competitor_tob: Optional[UploadFile] = File(None, description="Competitor TOB document (optional)"),
    network: str = Query(..., description="Network name: NAS, Neuron, MAXNET, or MEDNET"),
    client_name: str = Query("Client", description="Client/Company name"),
    gender: str = Query(..., description="Gender: 'male' or 'female' - determines which benefits to extract"),
    db: Session = Depends(get_db),
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Single API endpoint for complete recommendation flow
    
    This endpoint:
    1. Validates PDF is compatible with AWS Textract (rejects invalid PDFs)
    2. Creates a case (or uses existing)
    3. Uploads and processes current TOB (gender-aware extraction)
    4. Uploads and processes competitor TOB (if provided)
    5. Sets preferred network
    6. Generates AI recommendations for multiple products with similarity scores
    7. Returns ALL products from selected network with ALL plans and recommendation flags
    
    **Parameters:**
    - `current_tob`: Your current TOB file (PDF only, must be valid for Textract) - REQUIRED
    - `competitor_tob`: Competitor TOB file (PDF only) - OPTIONAL
    - `network`: Network name (NAS, Neuron, MAXNET, MEDNET) - REQUIRED
    - `client_name`: Client/Company name - OPTIONAL (default: "Client")
    - `gender`: Gender ('male' or 'female') - REQUIRED
      - Male: Extracts inpatient, outpatient, annual limit, sum assured, network, etc.
      - Female: Extracts same as male PLUS maternity details
    
    **Returns:**
    - List of ALL products from selected network with similarity scores
    - Each product contains ALL plans for that product
    - Each product has `is_ai_recommended` flag (true for good matches, false for very different)
    - Products include similarity score, confidence, and recommendation reasons
    """
    from app.services.product_service import ProductService
    from app.services.recommendation_service import RecommendationService
    from app.services.tob_service import TOBService
    from app.services.case_service import CaseService
    from app.schemas.case import PreferredNetwork
    from app.schemas.tob import TOBType
    from app.utils.file_handler import FileHandler
    import time
    
    # Validate network (case-insensitive matching)
    network_upper = network.upper()
    network_mapping = {
        "NAS": PreferredNetwork.NAS,
        "NEURON": PreferredNetwork.NEURON,  # Maps to "Neuron" value
        "MAXNET": PreferredNetwork.MAXNET,
        "MEDNET": PreferredNetwork.MEDNET
    }
    
    if network_upper not in network_mapping:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid network. Must be one of: NAS, Neuron, MAXNET, MEDNET"
        )
    
    preferred_network = network_mapping[network_upper]
    
    # Validate gender
    gender_lower = gender.lower()
    if gender_lower not in ['male', 'female']:
        raise HTTPException(
            status_code=400,
            detail="Invalid gender. Must be 'male' or 'female'"
        )
    
    # Validate files - only PDFs are accepted
    if not current_tob.filename.lower().endswith('.pdf'):
        raise HTTPException(
            status_code=400,
            detail="Only PDF files are accepted. Please upload a valid PDF file."
        )
    
    if competitor_tob and not competitor_tob.filename.lower().endswith('.pdf'):
        raise HTTPException(
            status_code=400,
            detail="Only PDF files are accepted. Please upload a valid PDF file."
        )
    
    try:
        # Step 1: Create case
        from app.schemas.case import CaseCreate
        case_data = CaseCreate(
            client_name=client_name,
            preferred_network=preferred_network
        )
        case = CaseService.create_case(db, case_data)
        case_id = case.id
        
        # Step 2: Upload and process current TOB
        tob_service = TOBService()
        
        # Save current TOB file
        current_file_path, current_filename = await FileHandler.save_uploaded_file(
            current_tob, case_id, "existing"
        )
        current_file_size = FileHandler.get_file_size(current_file_path)
        
        # Validate PDF is text-based (reject image-based PDFs)
        from app.utils.pdf_validator import validate_pdf_for_textract
        is_valid, error_message = validate_pdf_for_textract(current_file_path)
        if not is_valid:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid PDF file: {error_message}"
            )
        
        # Create current TOB record
        current_tob_record = tob_service.create_tob(
            db=db,
            case_id=case_id,
            tob_type=TOBType.EXISTING,
            file_name=current_filename,
            file_path=current_file_path,
            file_size=current_file_size
        )
        
        # Parse and process current TOB with gender-aware extraction
        try:
            current_tob_record = tob_service.parse_and_process_tob(
                db,
                current_tob_record.id,
                gender=gender_lower
            )
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to parse current TOB: {str(e)}"
            )
        
        # Step 3: Upload and process competitor TOB (if provided)
        if competitor_tob:
            # Save competitor TOB file
            competitor_file_path, competitor_filename = await FileHandler.save_uploaded_file(
                competitor_tob, case_id, "competitor"
            )
            competitor_file_size = FileHandler.get_file_size(competitor_file_path)
            
            # Validate competitor PDF is text-based (reject image-based PDFs)
            is_valid, error_message = validate_pdf_for_textract(competitor_file_path)
            if not is_valid:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid competitor PDF file: {error_message}"
                )
            
            # Create competitor TOB record
            competitor_tob_record = tob_service.create_tob(
                db=db,
                case_id=case_id,
                tob_type=TOBType.COMPETITOR,
                file_name=competitor_filename,
                file_path=competitor_file_path,
                file_size=competitor_file_size
            )
            
            # Parse and process competitor TOB with gender-aware extraction
            try:
                competitor_tob_record = tob_service.parse_and_process_tob(
                    db,
                    competitor_tob_record.id,
                    gender=gender_lower
                )
            except Exception as e:
                # Log error but continue - competitor TOB is optional
                print(f"Warning: Failed to parse competitor TOB: {e}")
        
        # Step 4: Get network ID
        network_id = ProductService.get_network_id_by_name(sql_server_db, network.upper())
        if not network_id:
            raise HTTPException(
                status_code=400,
                detail=f"Network '{network}' not found in database. Please check network name."
            )
        
        # Step 5: Get all products for the network
        products = ProductService.get_all_products(sql_server_db, network_id=network_id)
        
        if not products:
            raise HTTPException(
                status_code=404,
                detail=f"No products found for network '{network}'"
            )
        
        # Step 6: Extract benefits from current TOB for LLM matching
        user_inpatient_benefits = []
        user_outpatient_benefits = []
        
        try:
            # Get extracted benefits from current TOB
            current_tob_record = tob_service.get_tob_by_id(db, current_tob_record.id)
            if current_tob_record:
                parsed_data = current_tob_record.parsed_data or {}
                structured_benefits = parsed_data.get("structured_benefits", {})
                
                # Convert to format expected by BenefitLLMMatchingService
                for benefit in structured_benefits.get("inpatient", []):
                    user_inpatient_benefits.append({
                        "benefit_name": benefit.get("benefit_name", ""),
                        "benefit_category": benefit.get("benefit_category", "INPATIENT"),
                        "limit": benefit.get("limit"),
                        "co_pay": benefit.get("co_pay"),
                        "deductible": benefit.get("deductible"),
                        "area_of_coverage": benefit.get("area_of_coverage"),
                        "details": benefit.get("details")
                    })
                
                for benefit in structured_benefits.get("outpatient", []):
                    user_outpatient_benefits.append({
                        "benefit_name": benefit.get("benefit_name", ""),
                        "benefit_category": benefit.get("benefit_category", "OUTPATIENT"),
                        "limit": benefit.get("limit"),
                        "co_pay": benefit.get("co_pay"),
                        "deductible": benefit.get("deductible"),
                        "area_of_coverage": benefit.get("area_of_coverage"),
                        "details": benefit.get("details")
                    })
        except Exception as e:
            print(f"Warning: Could not extract benefits for matching: {e}")
        
        # Step 7: Generate LLM-based recommendations
        product_recommendations_map = {}
        plan_recommendations_map = {}
        
        # Get threshold from settings (default 0.1 = 10%)
        matching_threshold = getattr(settings, 'BENEFIT_MATCHING_THRESHOLD', 0.1)
        
        try:
            from app.services.benefit_llm_matching_service import BenefitLLMMatchingService
            
            if user_inpatient_benefits or user_outpatient_benefits:
                matching_service = BenefitLLMMatchingService()
                
                # Get LLM-based recommendations
                llm_recommendations = matching_service.match_and_recommend(
                    sql_server_db=sql_server_db,
                    user_inpatient_benefits=user_inpatient_benefits,
                    user_outpatient_benefits=user_outpatient_benefits,
                    network_id=network_id,
                    limit_plans=50  # Analyze more plans to get better recommendations
                )
                
                # Collect all match scores to determine dynamic threshold
                all_scores = []
                
                # Process recommendations and map to products/plans
                for rec in llm_recommendations.get("recommendations", []):
                    plan_id = rec.get("plan_id")
                    match_score = rec.get("overall_match_score", 0.0) / 100.0  # Convert to 0-1 scale
                    all_scores.append(match_score)
                    
                    # Get plan details to find product
                    plan_details = ProductService.get_plan_with_details(sql_server_db, plan_id)
                    if plan_details:
                        plan = plan_details.get("plan")
                        product = plan_details.get("product")
                        
                        if product:
                            product_id = product.ID
                            
                            # Store plan recommendation
                            plan_recommendations_map[plan_id] = {
                                "plan_id": plan_id,
                                "plan_name": rec.get("plan_name", ""),
                                "match_score": match_score,
                                "inpatient_score": rec.get("inpatient_match_score", 0.0) / 100.0,
                                "outpatient_score": rec.get("outpatient_match_score", 0.0) / 100.0,
                                "recommendation_reason": rec.get("recommendation_reason", ""),
                                "key_advantages": rec.get("key_advantages", []),
                                "key_concerns": rec.get("key_concerns", []),
                                "matching_benefits": rec.get("matching_benefits", []),
                                "missing_benefits": rec.get("missing_benefits", []),
                                "additional_benefits": rec.get("additional_benefits", []),
                                "premium_per_member": rec.get("premium_per_member")
                            }
                            
                            # Update product recommendation if this plan has better score
                            if product_id not in product_recommendations_map:
                                product_recommendations_map[product_id] = {
                                    "product_id": product_id,
                                    "similarity_score": match_score,
                                    "best_plan_id": plan_id,
                                    "recommendation_reason": rec.get("recommendation_reason", ""),
                                    "recommendation_confidence": match_score
                                }
                            else:
                                # Update if this plan has better score
                                current_score = product_recommendations_map[product_id]["similarity_score"]
                                if match_score > current_score:
                                    product_recommendations_map[product_id].update({
                                        "similarity_score": match_score,
                                        "best_plan_id": plan_id,
                                        "recommendation_reason": rec.get("recommendation_reason", ""),
                                        "recommendation_confidence": match_score
                                    })
                
                # Use configured threshold (default 0.1 = 10%)
                # Any plan with similarity score >= 0.1 will be marked as recommended
                dynamic_threshold = matching_threshold
                
                # Apply dynamic threshold to determine recommendations
                for product_id, rec_data in product_recommendations_map.items():
                    rec_data["is_recommended"] = rec_data["similarity_score"] >= dynamic_threshold
                
                # Also apply to plan recommendations
                for plan_id, plan_rec in plan_recommendations_map.items():
                    plan_rec["is_recommended"] = plan_rec["match_score"] >= dynamic_threshold
                
                # If no LLM recommendations, try fallback to old system
                if not product_recommendations_map:
                    raise ValueError("No LLM recommendations generated")
        
        except Exception as e:
            # Fallback to old recommendation system if LLM fails
            print(f"Warning: LLM matching failed, using fallback: {e}")
            try:
                recommendation_service = RecommendationService(tob_service)
                
                # Get multiple product recommendations with gender-aware filtering
                product_recommendations = recommendation_service.get_multiple_product_recommendations(
                    db=db,
                    sql_server_db=sql_server_db,
                    case_id=case_id,
                    network_id=network_id,
                    gender=gender_lower,
                    similarity_threshold=0.6
                )
                
                # Create a map for quick lookup
                for rec in product_recommendations:
                    product_recommendations_map[rec["product_id"]] = rec
            except Exception as e2:
                print(f"Warning: Fallback recommendation also failed: {e2}")
        
        # Step 8: Build response with recommendation flags and plans
        # Preload all plans for products to avoid N+1 queries
        product_ids = [product.ID for product in products]
        plans_by_product = ProductService.get_plans_by_product_ids(
            sql_server_db,
            product_ids=product_ids,
            network_id=network_id,
            include_archived=False
        )

        result = []
        for product in products:
            product_response = ProductWithRecommendationResponse.model_validate(product)
            
            # Get recommendation data for this product
            rec_data = product_recommendations_map.get(product.ID, {})
            similarity_score = rec_data.get("similarity_score", 0.0)
            best_plan_id = rec_data.get("best_plan_id")
            recommendation_reason = rec_data.get("recommendation_reason")
            # Check if recommended: use is_recommended flag OR check if similarity_score >= threshold
            is_recommended = rec_data.get("is_recommended", False) or (similarity_score >= matching_threshold)
            
            # Get ALL plans for this product from the preloaded map
            product_plans = plans_by_product.get(product.ID, [])
            
            # Convert all plans to response format (no limits - get everything)
            plan_responses = []
            for plan in product_plans:
                plan_response = PlanSummaryResponse.model_validate(plan)
                
                # Check if this plan has LLM recommendation data
                plan_rec = plan_recommendations_map.get(plan.ID)
                if plan_rec:
                    # Use the is_recommended flag from plan_rec OR check if match_score >= threshold
                    plan_match_score = plan_rec.get("match_score", 0.0)
                    plan_response.is_ai_recommended = plan_rec.get("is_recommended", False) or (plan_match_score >= matching_threshold)
                    plan_response.recommendation_reason = plan_rec.get("recommendation_reason", "")
                    # Add additional recommendation details if available
                    if hasattr(plan_response, 'recommendation_confidence'):
                        plan_response.recommendation_confidence = plan_match_score
                elif best_plan_id and plan.ID == best_plan_id:
                    # Fallback to product-level recommendation
                    plan_response.is_ai_recommended = is_recommended
                    if recommendation_reason:
                        plan_response.recommendation_reason = recommendation_reason
                else:
                    plan_response.is_ai_recommended = False
                plan_responses.append(plan_response)
            
            product_response.plans = plan_responses
            
            # Set AI recommendation flag and similarity score for product
            product_response.is_ai_recommended = is_recommended
            product_response.similarity_score = similarity_score
            product_response.recommendation_confidence = similarity_score
            product_response.recommendation_reason = recommendation_reason
            if best_plan_id:
                product_response.recommended_plan_id = best_plan_id
            
            result.append(product_response)
        
        # Sort by similarity score (descending) - best matches first
        result.sort(key=lambda x: x.similarity_score or 0.0, reverse=True)
        
        # Get extracted TOB data for verification
        extracted_tob_data = None
        try:
            # Get the current TOB record
            current_tob_record = tob_service.get_tob_by_id(db, current_tob_record.id)
            if current_tob_record:
                parsed_data = current_tob_record.parsed_data or {}
                structured_benefits = parsed_data.get("structured_benefits")
                
                # Also get benefits from database
                db_benefits = tob_service.get_tob_benefits(db, current_tob_record.id)
                
                # Convert structured benefits to response format
                from app.schemas.product import ExtractedTOBDataResponse, TOBBenefitResponse
                
                def convert_benefits_to_response(benefits_list):
                    """Convert benefit dicts to TOBBenefitResponse"""
                    result_list = []
                    for idx, benefit in enumerate(benefits_list):
                        # Get additional_details if it's a dict
                        additional_details = benefit.get("additional_details", {})
                        if isinstance(additional_details, dict):
                            details_text = additional_details.get("details") or additional_details.get("text")
                        else:
                            details_text = str(additional_details) if additional_details else None
                        
                        # Use ID if available, otherwise use index (for structured benefits not yet saved to DB)
                        benefit_id = benefit.get("id")
                        if benefit_id is None:
                            benefit_id = idx + 1  # Temporary ID for display
                        
                        result_list.append(TOBBenefitResponse(
                            id=benefit_id,
                            benefit_name=benefit.get("benefit_name", ""),
                            benefit_category=benefit.get("benefit_category"),
                            limit=benefit.get("limit"),
                            co_pay=benefit.get("co_pay"),
                            deductible=benefit.get("deductible"),
                            area_of_coverage=benefit.get("area_of_coverage"),
                            details=benefit.get("details") or details_text
                        ))
                    return result_list
                
                # If structured_benefits exists, use it; otherwise organize DB benefits by category
                if structured_benefits:
                    extracted_tob_data = ExtractedTOBDataResponse(
                        inpatient=convert_benefits_to_response(structured_benefits.get("inpatient", [])),
                        outpatient=convert_benefits_to_response(structured_benefits.get("outpatient", [])),
                        maternity=convert_benefits_to_response(structured_benefits.get("maternity", [])),
                        other=convert_benefits_to_response(structured_benefits.get("other", [])),
                        extraction_method=parsed_data.get("extraction_method"),
                        total_benefits=len(parsed_data.get("benefits", []))
                    )
                elif db_benefits:
                    # Organize DB benefits by category
                    from collections import defaultdict
                    benefits_by_category = defaultdict(list)
                    
                    for db_benefit in db_benefits:
                        category = (db_benefit.benefit_category or "OTHER").upper()
                        if "INPATIENT" in category or category == "INPATIENT":
                            benefits_by_category["inpatient"].append({
                                "id": db_benefit.id,
                                "benefit_name": db_benefit.benefit_name,
                                "benefit_category": db_benefit.benefit_category,
                                "limit": db_benefit.limit,
                                "co_pay": db_benefit.co_pay,
                                "deductible": db_benefit.deductible,
                                "area_of_coverage": db_benefit.area_of_coverage,
                                "details": str(db_benefit.additional_details) if db_benefit.additional_details else None
                            })
                        elif "OUTPATIENT" in category or category == "OUTPATIENT":
                            benefits_by_category["outpatient"].append({
                                "id": db_benefit.id,
                                "benefit_name": db_benefit.benefit_name,
                                "benefit_category": db_benefit.benefit_category,
                                "limit": db_benefit.limit,
                                "co_pay": db_benefit.co_pay,
                                "deductible": db_benefit.deductible,
                                "area_of_coverage": db_benefit.area_of_coverage,
                                "details": str(db_benefit.additional_details) if db_benefit.additional_details else None
                            })
                        elif "MATERNITY" in category or category == "MATERNITY":
                            benefits_by_category["maternity"].append({
                                "id": db_benefit.id,
                                "benefit_name": db_benefit.benefit_name,
                                "benefit_category": db_benefit.benefit_category,
                                "limit": db_benefit.limit,
                                "co_pay": db_benefit.co_pay,
                                "deductible": db_benefit.deductible,
                                "area_of_coverage": db_benefit.area_of_coverage,
                                "details": str(db_benefit.additional_details) if db_benefit.additional_details else None
                            })
                        else:
                            benefits_by_category["other"].append({
                                "id": db_benefit.id,
                                "benefit_name": db_benefit.benefit_name,
                                "benefit_category": db_benefit.benefit_category,
                                "limit": db_benefit.limit,
                                "co_pay": db_benefit.co_pay,
                                "deductible": db_benefit.deductible,
                                "area_of_coverage": db_benefit.area_of_coverage,
                                "details": str(db_benefit.additional_details) if db_benefit.additional_details else None
                            })
                    
                    extracted_tob_data = ExtractedTOBDataResponse(
                        inpatient=convert_benefits_to_response(benefits_by_category.get("inpatient", [])),
                        outpatient=convert_benefits_to_response(benefits_by_category.get("outpatient", [])),
                        maternity=convert_benefits_to_response(benefits_by_category.get("maternity", [])),
                        other=convert_benefits_to_response(benefits_by_category.get("other", [])),
                        extraction_method=parsed_data.get("extraction_method", "database"),
                        total_benefits=len(db_benefits)
                    )
        except Exception as e:
            print(f"Warning: Could not get extracted TOB data: {e}")
            import traceback
            traceback.print_exc()
        
        # Add extracted TOB data to all products in response
        for product_response in result:
            product_response.extracted_tob_data = extracted_tob_data
        
        return result
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to process request: {str(e)}"
        )


@router.get("/cases/{case_id}/products-with-recommendation", response_model=List[ProductWithRecommendationResponse])
def get_products_with_recommendation_by_case(
    case_id: int,
    db: Session = Depends(get_db),
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Get all products for the case's preferred network with AI recommendation flag
    
    Returns ALL products from the selected network (NO LIMITS), with ALL plans for each product (NO LIMITS),
    and a flag indicating which product is AI recommended based on the uploaded TOBs.
    
    **Returns:**
    - List of ALL products from the case's preferred network
    - Each product contains ALL plans for that product
    - Each product has `is_ai_recommended` flag
    - Recommended product includes confidence score and reason
    """
    from app.services.product_service import ProductService
    from app.services.recommendation_service import RecommendationService
    from app.services.tob_service import TOBService
    from app.services.case_service import CaseService
    
    # Get case
    case = CaseService.get_case_by_id(db, case_id)
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    
    # Get preferred network
    preferred_network = case.preferred_network.value if case.preferred_network else None
    network_id = None
    if preferred_network:
        network_id = ProductService.get_network_id_by_name(sql_server_db, preferred_network)
        if not network_id:
            raise HTTPException(
                status_code=400,
                detail=f"Network '{preferred_network}' not found. Please select a valid network."
            )
    else:
        raise HTTPException(
            status_code=400,
            detail="No preferred network selected. Please set preferred network first."
        )
    
    # Get all products for the network
    products = ProductService.get_all_products(sql_server_db, network_id=network_id)
    
    if not products:
        return []
    
    # Get AI recommendation for the case
    recommended_product_id = None
    recommended_plan_id = None
    recommendation_confidence = None
    recommendation_reason = None
    recommendation_service = None
    
    try:
        tob_service = TOBService()
        recommendation_service = RecommendationService(tob_service)
        
        # Check if recommendation exists
        existing_recommendations = recommendation_service.get_recommendations_by_case(db, case_id)
        
        if existing_recommendations:
            # Use latest recommendation
            latest_recommendation = existing_recommendations[0]
            recommended_product_name = latest_recommendation.product_name
            recommendation_confidence = latest_recommendation.confidence_score
            
            # Extract recommended_plan_id from llm_insights
            if latest_recommendation.llm_insights and isinstance(latest_recommendation.llm_insights, dict):
                recommended_plan_id = latest_recommendation.llm_insights.get("recommended_plan_id")
            
            # Find product by name
            for product in products:
                if product.Name == recommended_product_name:
                    recommended_product_id = product.ID
                    # Get recommendation reason from justifications (formatted as ordered list)
                    if latest_recommendation.justifications:
                        if isinstance(latest_recommendation.justifications, list):
                            top_reasons = [str(reason) for reason in latest_recommendation.justifications if reason]
                            if top_reasons:
                                # Format as numbered list (OL - Ordered List)
                                numbered_reasons = [f"{i+1}. {reason}" for i, reason in enumerate(top_reasons[:3])]
                                recommendation_reason = "\n".join(numbered_reasons)
                        else:
                            recommendation_reason = str(latest_recommendation.justifications)
                    break
        else:
            # Generate new recommendation
            try:
                recommendation = recommendation_service.generate_recommendation(
                    db=db,
                    case_id=case_id,
                    include_competitors=True
                )
                recommended_product_name = recommendation.product_name
                recommendation_confidence = recommendation.confidence_score
                
                # Extract recommended_plan_id from llm_insights
                if recommendation.llm_insights and isinstance(recommendation.llm_insights, dict):
                    recommended_plan_id = recommendation.llm_insights.get("recommended_plan_id")
                
                # Find product by name
                for product in products:
                    if product.Name == recommended_product_name:
                        recommended_product_id = product.ID
                        if recommendation.justifications:
                            if isinstance(recommendation.justifications, list):
                                top_reasons = [str(reason) for reason in recommendation.justifications if reason]
                                if top_reasons:
                                    # Format as numbered list (OL - Ordered List)
                                    numbered_reasons = [f"{i+1}. {reason}" for i, reason in enumerate(top_reasons[:3])]
                                    recommendation_reason = "\n".join(numbered_reasons)
                            else:
                                recommendation_reason = str(recommendation.justifications)
                        break
            except Exception as e:
                # If recommendation generation fails, continue without recommendation
                print(f"Warning: Could not generate recommendation: {e}")
    
    except Exception as e:
        # If recommendation fails, continue without recommendation
        print(f"Warning: Could not get recommendation: {e}")
    
    # Preload all plans for products to avoid N+1 queries
    product_ids = [product.ID for product in products]
    plans_by_product = ProductService.get_plans_by_product_ids(
        sql_server_db,
        product_ids=product_ids,
        network_id=network_id,
        include_archived=False
    )

    # Build response with recommendation flags and ALL plans (no limits)
    result = []
    for product in products:
        product_response = ProductWithRecommendationResponse.model_validate(product)
        
        # Get ALL plans for this product from the preloaded map
        product_plans = plans_by_product.get(product.ID, [])
        
        # Convert all plans to response format (no limits - get everything)
        plan_responses = []
        for plan in product_plans:
            plan_response = PlanSummaryResponse.model_validate(plan)
            # Set AI recommendation flag for plan if it matches recommended_plan_id
            if recommended_plan_id and plan.ID == recommended_plan_id:
                plan_response.is_ai_recommended = True
                if recommendation_reason:
                    plan_response.recommendation_reason = recommendation_reason
            plan_responses.append(plan_response)
        
        product_response.plans = plan_responses
        
        # Set AI recommendation flag for product
        product_response.is_ai_recommended = (product.ID == recommended_product_id)
        if product_response.is_ai_recommended:
            product_response.recommendation_confidence = recommendation_confidence
            product_response.recommendation_reason = recommendation_reason
            # If we have a recommended plan_id, set it
            if recommended_plan_id:
                product_response.recommended_plan_id = recommended_plan_id
        
        result.append(product_response)
    
    return result
