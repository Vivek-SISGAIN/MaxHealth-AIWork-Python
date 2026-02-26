from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from typing import Optional, Dict, Any
from pydantic import BaseModel, Field
from app.database import get_db, get_sql_server_db
from app.services.policy_holder_type_service import PolicyHolderTypeService
from app.services.product_service import ProductService
from app.api import tobs as tobs_api

router = APIRouter()


class EnquiryAboutPlansRequest(BaseModel):

    location: str = Field(..., description="Location (e.g., Dubai, Abu Dhabi)")
    count: int = Field(..., description="Number of members")
    product: str = Field(..., description="Product name (e.g., maxmed, maxflex, maxglobal, maxwell)")
    claim_handler: str = Field(..., description="Claim handler/network (e.g., MEDNET, NAS, NEURON)")
    local_network: Optional[str] = Field(None, description="Optional local network tier (e.g., Gold, CN, GN)")


class EnquiryAboutPlansResponse(BaseModel):
    message: str
    plan_recommendation: Optional[Dict[str, Any]] = None
    inputs: Dict[str, Any]


@router.post("/enquiry-about-plans", response_model=EnquiryAboutPlansResponse)
async def enquiry_about_plans(
    request: EnquiryAboutPlansRequest,
    enquiryaboutplans: str = Query(..., description="User's enquiry text"),
    sql_server_db: Session = Depends(get_sql_server_db),
    db: Session = Depends(get_db)
):
    """
    Chatbot-style plan enquiry endpoint.
    
    Uses the same plan recommendation logic as /api/v1/tobs/analyze-tob
    but accepts structured inputs directly (no TOB upload).
    """
    # Normalize inputs
    product_name = (request.product or "").strip().lower()
    claim_handler_name = (request.claim_handler or "").strip().upper()
    local_network = request.local_network.strip() if request.local_network else None
    
    if not product_name:
        raise HTTPException(status_code=400, detail="product is required")
    if not claim_handler_name:
        raise HTTPException(status_code=400, detail="claim_handler is required")
    if request.count is None or request.count <= 0:
        raise HTTPException(status_code=400, detail="count must be a positive integer")
    
    # Map product to folder name used in DB
    product_folder_map = {
        "maxwell": "MAXWELL",
        "maxmed": "MAXMED",
        "maxflex": "MAXFLEX",
        "maxglobal": "MAXGLOBAL",
    }
    product_folder_name = product_folder_map.get(product_name, product_name.upper())
    
    # Resolve IDs
    product_obj = ProductService.get_product_by_folder_name(sql_server_db, product_folder_name)
    if not product_obj:
        raise HTTPException(status_code=404, detail=f"Product '{request.product}' not found")
    product_id = product_obj.ID
    
    claim_handler_id = ProductService.get_network_id_by_name(sql_server_db, claim_handler_name)
    if not claim_handler_id:
        raise HTTPException(status_code=404, detail=f"Claim handler '{request.claim_handler}' not found")
    
    # Determine policy holder type / target group category
    policy_holder_suggestion = PolicyHolderTypeService.suggest_policy_holder_type(
        num_members=request.count,
        product=product_name
    )
    target_group_category_id = policy_holder_suggestion.get("target_group_category")
    target_group_category_label = PolicyHolderTypeService.CATEGORY_LABELS.get(target_group_category_id)
    
    # Use default category "A" for chatbot enquiries (no TOB category provided)
    category = "A"
    
    plan_recommendation = None
    if target_group_category_label:
        plan_recommendation = await tobs_api._get_plan_recommendation_for_category(
            category=category,
            claim_handler_id=claim_handler_id,
            product_id=product_id,
            target_group_category=target_group_category_label,
            local_network=local_network,
            location=request.location,
            product_name=product_name,
            sql_server_db=sql_server_db
        )
        if plan_recommendation:
            plan_recommendation["category"] = category
    
    # Build chatbot-style response
    if plan_recommendation:
        plan_name = plan_recommendation.get("plan_name") or plan_recommendation.get("plan") or "a suitable plan"
        reason = plan_recommendation.get("recommendation_reason")
        message_parts = [
            f"Thanks for the details. Based on your inputs, here is a recommended plan: {plan_name}.",
        ]
        if reason:
            message_parts.append(f"Reason: {reason}")
        message_parts.append("Let me know if you want to see alternative options or adjust any inputs.")
        message = " ".join(message_parts)
    else:
        message = (
            "Thanks for the details. I couldn't find a specific plan recommendation with the given inputs. "
            "Try adjusting the local network or claim handler, and I can retry."
        )
    
    return EnquiryAboutPlansResponse(
        message=message,
        plan_recommendation=plan_recommendation,
        inputs={
            "enquiryaboutplans": enquiryaboutplans,
            "location": request.location,
            "count": request.count,
            "product": request.product,
            "claim_handler": request.claim_handler,
            "local_network": request.local_network,
            "category": category,
            "policy_holder_type": policy_holder_suggestion.get("policy_holder_type"),
            "target_group_category": policy_holder_suggestion.get("target_group_category")
        }
    )
