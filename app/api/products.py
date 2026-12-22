from typing import List, Optional, Union, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File, Form, Request, Body
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field, field_serializer
from sqlalchemy import func, text
import json
import base64
import io
import re
import httpx
import asyncio
import hashlib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, date

from app.database import get_db, get_sql_server_db
from app.config import settings
from app.services.product_service import ProductService
from app.services.network_mapping_service import NetworkMappingService
from app.services.network_tier_mapping_service import NetworkTierMappingService
from app.models.product import (
    HealthInsurancePlan,
    HealthInsurancePlanNetwork,
    HealthInsurancePlanBenefit,
    HealthInsurancePlanPrice,
)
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
    PlanRecommendationByCategoryResponse,
    PlanRecommendationsResponse,
    TargetPremiumRequest,
    TargetPremiumResponse,
    MemberPremiumResponse,
    CategoryPremiumSummary,
)

router = APIRouter(tags=["products"])

# Schema for JSON request
class TOBFileData(BaseModel):
    """TOB file data structure for JSON requests"""
    path: str  # filename
    preview: Optional[str] = None  # blob URL or base64 data URL (data:application/pdf;base64,...)
    category: str  # Category: A, B, C, etc.
    gender: Optional[str] = "male"  # Gender: 'male' or 'female' - determines which benefits to extract for this TOB
    base64_data: Optional[str] = None  # Base64 encoded file content (alternative to preview)
    local_network: Optional[str] = None  # Optional local network tier override per TOB/category
    location: Optional[str] = None  # Location: 'Abu Dhabi' for DOH, other locations for DHA (for GIG PDFs)


class ProductsWithRecommendationJSONRequest(BaseModel):
    """JSON request body for products-with-recommendation endpoint"""
    tobFiles: List[TOBFileData]


class CategoryNetworkInfo(BaseModel):
    """Category-specific network and location information"""
    local_network: str = Field(..., description="Local network tier for this category (e.g., 'MedNet GREEN', 'Gold', 'Silver Premium')")
    location: Optional[str] = Field(None, description="Location for this category: 'Dubai' for DHA plans, 'Abu Dhabi' for DOH plans. If not provided, uses the global location.")
    claim_handler_id: Optional[int] = Field(None, description="Claim handler/network ID for this category. If not provided, uses the global claim_handler_id.")
    product_id: Optional[int] = Field(None, description="Product ID for this category. If not provided, uses the global product_id.")
    target_group_category: Optional[str] = Field(None, description="Target group category for this category. If not provided, uses the global target_group_category.")


class ExternalPlanRequest(BaseModel):
    """Request model for external plan-based recommendations"""
    claim_handler_id: Optional[int] = Field(default=1, description="Default claim handler/network ID to pass to external API (NetworkID). Defaults to 1 (MEDNET) if not provided. Can be overridden per category in category_local_networks.")
    product_id: Optional[int] = Field(default=None, description="Default product ID to pass to external API (ProductID). Can be overridden per category in category_local_networks. Required if not provided in category_local_networks.")
    target_group_category: Optional[str] = Field(default=None, description="Default target group category (e.g., 'SME Group: 10 members (minimum of 3 employees) up to 300 members'). Can be overridden per category in category_local_networks. Required if not provided in category_local_networks.")
    categories: Optional[Union[str, List[str]]] = Field(default=None, description="Category or list of categories (e.g., 'A' or ['A', 'B', 'C']). If not provided, will be derived from category_local_networks keys.")
    local_network: Optional[str] = Field(default=None, description="Default local network tier (e.g., 'Amber', 'Gold', 'Silver Premium'). Required if category_local_networks is not provided.")
    category_local_networks: Optional[Union[Dict[str, str], Dict[str, CategoryNetworkInfo], Dict[str, Dict[str, Any]]]] = Field(
        default=None, 
        description="Optional mapping of category to local network and category-specific parameters. Can be:\n"
                   "- Simple format: {'A': 'Silver Premium', 'B': 'Gold'}\n"
                   "- Detailed format: {'A': {'local_network': 'MedNet GREEN', 'location': 'Dubai', 'claim_handler_id': 3, 'product_id': 14, 'target_group_category': '...'}, 'B': {...}}\n"
                   "If provided, categories will be derived from keys. Each category can have its own claim_handler_id, product_id, and target_group_category."
    )
    location: Optional[str] = Field(None, description="Default location: 'Dubai' for DHA plans, 'Abu Dhabi' for DOH plans. Used as fallback if category-specific location is not provided.")


_ANNUAL_LIMIT_KEYWORDS = [
    "annual limit",
    "sum insured",
    "annual maximum",
    "coverage limit",
    "policy limit",
    "yearly limit",
    "per annum limit",
    "annual coverage",
    "maximum benefit",
    "total sum insured",
    "aggregate limit",
    "per policy year",
    "per person per year",
    "pppy",
]


def _extract_numeric_value(text: Optional[str]) -> Optional[float]:
    """Extract numeric value from mixed text like 'AED 1 Million'."""
    if not text:
        return None

    normalized = text.upper()
    for prefix in ("AED", "USD", "EUR"):
        normalized = normalized.replace(prefix, "")
    normalized = normalized.replace(",", "").strip()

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


def _detect_limit_in_plan_benefits(
    benefits: List[tuple[Optional[str], Optional[int], Optional[float]]],
    annual_limit_addons: set[int]
) -> tuple[Optional[float], Optional[str], Optional[int]]:
    """Find annual-limit value directly in plan benefits or note AddOns candidate."""
    candidate_addons_id: Optional[int] = None

    for description, addons_id, limit_value in benefits:
        desc_lower = (description or "").lower()
        is_keyword_match = any(keyword in desc_lower for keyword in _ANNUAL_LIMIT_KEYWORDS)
        is_annual_addon = addons_id in annual_limit_addons if addons_id is not None else False

        if not (is_keyword_match or is_annual_addon):
            continue

        if limit_value is not None and float(limit_value) > 0:
            limit_float = float(limit_value)
            readable_text = description or f"{limit_float:,.0f}"
            return limit_float, readable_text, None

        numeric_value = _extract_numeric_value(description)
        if numeric_value is not None:
            readable_text = description or f"{numeric_value:,.0f}"
            return numeric_value, readable_text, None

        if addons_id and candidate_addons_id is None:
            candidate_addons_id = addons_id

    return None, None, candidate_addons_id


def _resolve_limit_from_addons_rows(
    rows: List[tuple[int, Optional[float], Optional[str]]]
) -> Dict[int, tuple[float, Optional[str]]]:
    """Aggregate best numeric limit value per AddOnsID."""
    limits: Dict[int, tuple[float, Optional[str]]] = {}
    for addons_id, limit_value, description in rows:
        numeric_value: Optional[float] = None
        if limit_value is not None and float(limit_value) > 0:
            numeric_value = float(limit_value)
        else:
            numeric_value = _extract_numeric_value(description)

        if numeric_value is None:
            continue

        readable_text = description or f"{numeric_value:,.0f}"
        current = limits.get(addons_id)
        if current is None or numeric_value > current:
            limits[addons_id] = (numeric_value, readable_text)
    return limits


def _identify_annual_limit_addons(sql_server_db: Session, addons_ids: set[int]) -> set[int]:
    """Detect AddOns IDs that represent annual-limit benefits via category metadata."""
    if not addons_ids:
        return set()

    ids_clause = ",".join(str(addon_id) for addon_id in addons_ids if addon_id is not None)
    if not ids_clause:
        return set()

    query = text(f"""
        SELECT a.ID, a.Name, a.Description, v.VariationCategoryName, v.BenefitCategoryName
        FROM dbo.AddOns a
        LEFT JOIN dbo.VariationBenefitCategory v ON a.CategoryID = v.ID
        WHERE a.ID IN ({ids_clause})
    """)

    rows = sql_server_db.execute(query).fetchall()
    annual_addons: set[int] = set()

    for row in rows:
        addon_id = int(row[0])
        field_values = [
            row[1],  # Name
            row[2],  # Description
            row[3],  # VariationCategoryName
            row[4],  # BenefitCategoryName
        ]
        concatenated = " ".join(value for value in field_values if value)
        text_lower = concatenated.lower()
        if any(keyword in text_lower for keyword in _ANNUAL_LIMIT_KEYWORDS):
            annual_addons.add(addon_id)

    return annual_addons


def _get_plan_annual_limits(sql_server_db: Session, plan_ids: List[int]) -> Dict[int, Dict[str, Optional[Union[float, str]]]]:
    """Build mapping of plan_id -> annual limit (if detected)."""
    if not plan_ids:
        return {}

    benefits = sql_server_db.query(
        HealthInsurancePlanBenefit.HealthInsurancePlanID,
        HealthInsurancePlanBenefit.Description,
        HealthInsurancePlanBenefit.AddOnsID,
        HealthInsurancePlanBenefit.Limit,
    ).filter(
        HealthInsurancePlanBenefit.HealthInsurancePlanID.in_(plan_ids),
        HealthInsurancePlanBenefit.IsArchived == False,
    ).all()

    benefits_by_plan: dict[int, List[tuple[Optional[str], Optional[int], Optional[float]]]] = defaultdict(list)
    all_addons_ids: set[int] = set()
    for plan_id, description, addons_id, limit_value in benefits:
        benefits_by_plan[int(plan_id)].append((description, addons_id, limit_value))
        if addons_id:
            all_addons_ids.add(int(addons_id))

    annual_limit_addons = _identify_annual_limit_addons(sql_server_db, all_addons_ids)

    plan_limits: Dict[int, Dict[str, Optional[Union[float, str]]]] = {}
    pending_addons: Dict[int, int] = {}

    for plan_id, plan_benefits in benefits_by_plan.items():
        limit_value, limit_text, candidate_addons = _detect_limit_in_plan_benefits(plan_benefits, annual_limit_addons)
        if limit_value is not None:
            plan_limits[plan_id] = {"value": limit_value, "text": limit_text}
        elif candidate_addons is not None:
            pending_addons[plan_id] = candidate_addons

    if not pending_addons:
        return plan_limits

    candidate_addons_ids = list(set(pending_addons.values()))
    addons_rows = sql_server_db.query(
        HealthInsurancePlanBenefit.AddOnsID,
        HealthInsurancePlanBenefit.Limit,
        HealthInsurancePlanBenefit.Description,
    ).filter(
        HealthInsurancePlanBenefit.AddOnsID.in_(candidate_addons_ids),
        HealthInsurancePlanBenefit.IsArchived == False,
    ).all()

    addons_limits = _resolve_limit_from_addons_rows(addons_rows)

    for plan_id, addons_id in pending_addons.items():
        limit_data = addons_limits.get(addons_id)
        if limit_data is not None:
            limit_value, limit_text = limit_data
            plan_limits[plan_id] = {"value": limit_value, "text": limit_text}

    return plan_limits


def _get_plan_min_prices(sql_server_db: Session, plan_ids: List[int]) -> Dict[int, float]:
    """Build mapping of plan_id -> minimum available premium."""
    if not plan_ids:
        return {}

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


# EXTERNAL_PLAN_API_DEFAULT_URL = "http://192.168.0.118:5000/api/plan/get-for-recommendation"
# EXTERNAL_PLAN_API_DEFAULT_TOKEN = (
#     "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxIiwidW5pcXVlX25hbWUiOiJNSUNIRUxMRUBNQVhIRUFMVEguQUUiLCJlbWFpbCI6Ik1JQ0hFTExFQE1BWEhFQUxUSC5BRSIsImdpdmVuX25hbWUiOiJNYXhIZWFsdGggQWRtaW4iLCJpYXQiOjE3NjQxNDY1MzgsIlVzZXJJRCI6IjEiLCJyb2xlSUQiOiIxIiwiRW1haWwiOiJNSUNIRUxMRUBNQVhIRUFMVEguQUUiLCJOYW1lIjoiTWF4SGVhbHRoIEFkbWluIiwiQ29tcGFueUlEIjoiMiIsIkNvbXBhbnlDYXRlZ29yeUlEIjoiMiIsIklkZW50aXR5VXNlcklEIjoiMDAzYWJkMWQtNzIzMS00NzhhLWE5NjItM2YzNTYyZjk1ZTQ0IiwiU3lzdGVtVHlwZSI6IjEiLCJUaW1lRGlmZkluTWlucyI6IjMzMCIsIm5iZiI6MTc2NDE0NjUzOCwiZXhwIjoxNzY0MjMyOTM4LCJpc3MiOiJNSF9EZXZfSXNzdWVyIiwiYXVkIjoiaHR0cDovL2xvY2FsaG9zdDo1MDAwIn0.NNqEi7m260qxBUHXfdDiK9P2NaH2CV1gDjYKmPljm4sKERaibIHao4viBMQBiifEQzoFOv4EghitByqSgvKGfzDWWsnL7y18xM-SPxiUhHYBVe6zDVEVJ-SoqI_JAeHkxxLKZj80vMvnQPFFShr_eyhhgR_q_szcMbvQTZL9r8IMRCdPu4RHoR8eKfDej9NW50EC1FDTsltB4vzDK94svZw3qFVS52G185mHVzOD0OE0P6YNHd9kv8IeLklgKC60itAlPNFifqcZqWpEBKZ5IZKWfTuh9Q7CImtEO2orgdPSf0BfGX29pP69bfTw-mlsW2w9oBt9HlLY210u6ulj3Q"
# )


def _get_external_plan_api_url() -> str:
    url = (getattr(settings, "EXTERNAL_PLAN_API_URL", None) or "").strip()
    if not url:
        raise HTTPException(
            status_code=500,
            detail="EXTERNAL_PLAN_API_URL is not set (configure via environment)",
        )
    return url


# def _get_external_plan_api_token() -> str:
#     return getattr(settings, "EXTERNAL_PLAN_API_TOKEN", EXTERNAL_PLAN_API_DEFAULT_TOKEN) or EXTERNAL_PLAN_API_DEFAULT_TOKEN


async def _call_external_plan_api(
    claim_handler_id: int,
    product_id: int
) -> Dict[str, Any]:
    """Call the external plan API and return JSON response."""
    url = _get_external_plan_api_url()
    headers = {
        "Content-Type": "application/json"
    }
    payload = {
        "NetworkID": claim_handler_id,
        "ProductID": product_id
    }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            return response.json()
    except httpx.HTTPStatusError as e:
        raise HTTPException(
            status_code=e.response.status_code,
            detail=f"External plan API returned {e.response.status_code}: {e.response.text}"
        )
    except httpx.HTTPError as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to call external plan API: {str(e)}"
        )


def _extract_target_group_category(external_response: Any) -> Optional[str]:
    """Extract targetGroupCategory from external API response (data.items[].targetGroupCategory)."""
    if isinstance(external_response, dict):
        # Check if response has data.items structure
        data = external_response.get("data")
        if isinstance(data, dict):
            items = data.get("items")
            if isinstance(items, list) and items:
                # Get targetGroupCategory from first item
                first_item = items[0]
                if isinstance(first_item, dict) and "targetGroupCategory" in first_item:
                    return first_item.get("targetGroupCategory")
        
        # Fallback: check direct targetGroupCategory
        if "targetGroupCategory" in external_response:
            return external_response.get("targetGroupCategory")
        
        # Fallback: check data.targetGroupCategory
        if isinstance(data, dict) and "targetGroupCategory" in data:
            return data.get("targetGroupCategory")
        
        # Fallback: check if data is a list
        if isinstance(data, list) and data:
            first = data[0]
            if isinstance(first, dict) and "targetGroupCategory" in first:
                return first.get("targetGroupCategory")
    elif isinstance(external_response, list) and external_response:
        first = external_response[0]
        if isinstance(first, dict) and "targetGroupCategory" in first:
            return first.get("targetGroupCategory")
    return None


def _get_external_api_items(external_response: Any) -> List[Dict[str, Any]]:
    """Extract items array from external API response."""
    if isinstance(external_response, dict):
        # Check for error responses first (only if isSuccess is False or error exists)
        is_success = external_response.get("isSuccess", True)  # Default to True if not present
        error_msg = external_response.get("error") or (external_response.get("message") if not is_success else None)
        if error_msg and not is_success:
            print(f"DEBUG: External API returned error: {error_msg}")
            return []
        
        # Check for data.items structure (most common)
        data = external_response.get("data")
        if isinstance(data, dict):
            items = data.get("items")
            if isinstance(items, list):
                return items
        
        # Check if data is directly a list
        if isinstance(data, list):
            return data
        
        # Check if response itself has items at root level
        if "items" in external_response:
            items = external_response.get("items")
            if isinstance(items, list):
                return items
        
        # Check if response has result.items
        result = external_response.get("result")
        if isinstance(result, dict):
            items = result.get("items")
            if isinstance(items, list):
                return items
        
        # Check for response.items
        if "response" in external_response:
            response = external_response.get("response")
            if isinstance(response, dict):
                items = response.get("items")
                if isinstance(items, list):
                    return items
        
        # Check if response has plans array directly
        if "plans" in external_response:
            plans = external_response.get("plans")
            if isinstance(plans, list):
                return plans
        
        # If response is empty or has no items, log structure for debugging
        print(f"DEBUG: External API response structure: {list(external_response.keys())}")
        if "data" in external_response:
            print(f"DEBUG: Data type: {type(external_response.get('data'))}")
            if isinstance(external_response.get("data"), dict):
                print(f"DEBUG: Data keys: {list(external_response.get('data', {}).keys())}")
    elif isinstance(external_response, list):
        # Response is directly a list
        return external_response
    
    return []


def _filter_external_api_items(
    items: List[Dict[str, Any]],
    target_group_category: Optional[str],
    location: Optional[str],
    mapped_network_tier_names: List[str],
    mapped_network_tier_numbers: List[int],
    claim_handler_id: int,
    product_id: int
) -> List[Dict[str, Any]]:
    """
    Filter external API items based on criteria:
    - isArchived == False (only active plans)
    - effectiveToDate >= today (not expired)
    - planAccessCategory == "Public"
    - targetGroupCategory matches
    - category matches location:
      * If location is "Abu Dhabi" → only DOH plans (exclude DHA)
      * For all other locations → only DHA plans (exclude DOH)
    - networkName matches mapped tier names
    """
    if not items:
        return []
    
    today = date.today()
    filtered_items = []
    
    for item in items:
        # Filter: isArchived should be False (only active plans)
        if item.get("isArchived", True):  # Default to True if not present, so we skip archived plans
            continue
        
        # Filter: planAccessCategory should be "Public"
        if item.get("planAccessCategory") != "Public":
            continue
        
        # Filter: effectiveToDate should not be expired
        effective_to_date_str = item.get("effectiveToDate")
        if effective_to_date_str:
            try:
                # Parse date format: "31-Dec-2022"
                effective_to_date = datetime.strptime(effective_to_date_str, "%d-%b-%Y").date()
                if effective_to_date < today:
                    continue  # Skip expired plans
            except (ValueError, TypeError):
                # If date parsing fails, skip this item
                continue
        
        # Filter: targetGroupCategory should match
        if target_group_category and item.get("targetGroupCategory") != target_group_category:
            continue
        
        # Filter: productID and networkID should match
        if item.get("productID") != product_id:
            continue
        if item.get("networkID") != claim_handler_id:
            continue
        
        # Filter: category based on location
        # - If location is "Abu Dhabi" → only DOH plans (exclude DHA)
        # - For all other locations → only DHA plans (exclude DOH)
        category = item.get("category", "")
        if location:
            location_lower = location.lower().strip()
            if location_lower in ["abu dhabi", "abudhabi", "abu dhabi emirate"]:
                # Abu Dhabi: only DOH plans, exclude DHA
                if "DOH" not in category:
                    continue
                if "DHA" in category:
                    continue  # Explicitly exclude DHA plans
            else:
                # All other locations (including Dubai): only DHA plans, exclude DOH
                if "DHA" not in category:
                    continue
                if "DOH" in category:
                    continue  # Explicitly exclude DOH plans
        else:
            # No location provided: default to DHA plans only, exclude DOH
            if "DHA" not in category:
                    continue
            if "DOH" in category:
                continue  # Explicitly exclude DOH plans
        
        # Filter: networkName should match mapped tier names OR tier numbers
        network_name = item.get("networkName", "")
        if mapped_network_tier_names or mapped_network_tier_numbers:
            matches_network = False
            
            # Check by tier names
            if mapped_network_tier_names:
                network_name_lower = network_name.lower()
                for tier_name in mapped_network_tier_names:
                    if not tier_name:
                        continue
                    tier_name_lower = tier_name.lower()
                    # Check if tier name appears in network name (e.g., "Silver Premium" in "MedNet SILVER PREMIUM")
                    if tier_name_lower in network_name_lower or network_name_lower in tier_name_lower:
                        matches_network = True
                        break
            
            # If no match by name and we have tier numbers, check by tier number
            # Note: External API items don't have tier numbers directly, so we skip tier number filtering
            # The tier name filtering should handle most cases
            
            if not matches_network and mapped_network_tier_names:
                # Only skip if we have tier names but none matched
                continue
        
        filtered_items.append(item)
    
    return filtered_items


def _network_id_to_name(network_id: int, db: Session = None) -> Optional[str]:
    """Map network/claim handler ID to canonical name by querying the database.
    
    Database mapping (from DATABASE_ANALYSIS_SUMMARY.md):
    - ID 1: MEDNET
    - ID 3: NAS
    - ID 4: NEURON
    - ID 5: MAXNET
    """
    if db is None:
        # Fallback to hardcoded mapping if no database session provided
        # Based on actual database IDs from DATABASE_ANALYSIS_SUMMARY.md
        mapping = {
            1: "MEDNET",
            3: "NAS",
            4: "NEURON",
            5: "MAXNET"
        }
        return mapping.get(network_id)
    
    # Query database for network by ID
    network = db.query(HealthInsurancePlanNetwork).filter(
        HealthInsurancePlanNetwork.ID == network_id,
        HealthInsurancePlanNetwork.IsArchived == False
    ).first()
    
    if network:
        # Return the network name, normalizing to uppercase for consistency
        return network.Name.upper() if network.Name else None
    
    return None


def _derive_tier_filters(
    local_network_value: Optional[str],
    claim_handler_name: Optional[str],
    tier_mapping_service,
    product_name: Optional[str] = None,
    network_mapping_service: Optional[Any] = None
) -> Dict[str, List[Any]]:
    """
    Return tier name and tier number filters from a local network string.
    Uses product-specific mapping if product_name and network_mapping_service are provided.
    """
    filters = {"names": [], "numbers": []}
    if not local_network_value:
        return filters
    
    # Try product-specific mapping first if product name is available
    if product_name and network_mapping_service and claim_handler_name:
        try:
            mapped_result = network_mapping_service.map_network(
                provider_name=product_name,
                local_network=local_network_value,
                claim_administrator=claim_handler_name
            )
            if mapped_result:
                mapped_network, mapped_tier = mapped_result
                print(f"DEBUG: Product mapping - Product: '{product_name}', Local Network: '{local_network_value}', Claim Handler: '{claim_handler_name}' -> Mapped: ({mapped_network}, {mapped_tier})")
                # Get tier number for this tier name
                maxhealth_network = tier_mapping_service.get_maxhealth_network(mapped_network)
                if maxhealth_network:
                    # Find tier number for this tier name
                    tier_number = tier_mapping_service.get_tier_number_for_network(
                        maxhealth_network,
                        mapped_tier
                    )
                    # Check if tier name is valid (not None/not applicable)
                    tier_name_check = tier_mapping_service.get_tier_name(maxhealth_network, tier_number) if tier_number else None
                    if not tier_name_check or tier_name_check == "-":
                        # Tier not applicable, default to Gold (MEDNET tier 1)
                        print(f"DEBUG: Tier '{mapped_tier}' (tier {tier_number}) is not applicable for {mapped_network}, defaulting to Gold (MEDNET tier 1)")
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
                        print(f"DEBUG: Product mapping result - Tier: {mapped_tier}, Tier Number: {tier_number}, Network: {mapped_network}")
                        return filters
        except Exception as e:
            print(f"Warning: Product-specific mapping failed for '{product_name}' / '{local_network_value}' / '{claim_handler_name}': {str(e)}")
    
    # Fallback to generic keyword-based mapping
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
        # If tier name is None (not applicable), default to Gold (MEDNET tier 1)
        if not tier_name and tier_number:
            print(f"DEBUG: Tier {tier_number} is not applicable for {claim_handler_name}, defaulting to Gold (MEDNET tier 1)")
            mednet_network = tier_mapping_service.get_maxhealth_network("MEDNET")
            if mednet_network:
                gold_tier_number = tier_mapping_service.get_tier_number_for_network(mednet_network, "Gold")
                if gold_tier_number:
                    filters["numbers"] = [gold_tier_number]
                filters["names"] = ["Gold"]
                # Update claim handler to MEDNET for default
                return filters
    else:
        matched_names = tier_mapping_service.find_matching_tier_names(local_network_value, claim_handler_name)
        filters["names"].extend(matched_names)
        tier_number = tier_mapping_service.get_tier_from_keyword(local_network_value)
        if tier_number:
            filters["numbers"].append(tier_number)
    
            # Check if tier name exists for this network
            if maxhealth_network:
                tier_name = tier_mapping_service.get_tier_name(maxhealth_network, tier_number)
                if not tier_name:
                    # Tier not applicable, default to Gold
                    print(f"DEBUG: Tier {tier_number} is not applicable for {claim_handler_name}, defaulting to Gold (MEDNET tier 1)")
                    mednet_network = tier_mapping_service.get_maxhealth_network("MEDNET")
                    if mednet_network:
                        gold_tier_number = tier_mapping_service.get_tier_number_for_network(mednet_network, "Gold")
                        if gold_tier_number:
                            filters["numbers"] = [gold_tier_number]
                        filters["names"] = ["Gold"]
    
    # If no filters found and we have a tier number but no tier name, default to Gold
    if filters["numbers"] and not filters["names"]:
        print(f"DEBUG: No tier name found, defaulting to Gold (MEDNET tier 1)")
        mednet_network = tier_mapping_service.get_maxhealth_network("MEDNET")
        if mednet_network:
            gold_tier_number = tier_mapping_service.get_tier_number_for_network(mednet_network, "Gold")
            if gold_tier_number:
                filters["numbers"] = [gold_tier_number]
            filters["names"] = ["Gold"]
    
    return filters


def _get_plan_tier_number_for_local_network(
    plan_obj,
    plan_local_network_value: Optional[str],
    tier_mapping_service,
    network_name_mapping: Dict[int, str]
) -> Optional[int]:
    """Helper to derive tier number for a plan's local network."""
    if not plan_local_network_value:
        return None
    
    plan_tier_number = tier_mapping_service.get_tier_from_keyword(plan_local_network_value)
    
    if plan_tier_number is None:
        plan_network_id = getattr(plan_obj, 'HealthInsurancePlanNetworkID', None)
        plan_claim_handler = network_name_mapping.get(plan_network_id)
        plan_maxhealth_network = None
        if plan_claim_handler:
            plan_maxhealth_network = tier_mapping_service.get_maxhealth_network(plan_claim_handler)
        if plan_maxhealth_network:
            plan_tier_number = tier_mapping_service.get_tier_number_for_network(
                plan_maxhealth_network,
                plan_local_network_value
            )
    
    return plan_tier_number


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


def _create_upload_file_from_base64(base64_data: str, filename: str) -> UploadFile:
    """Create an UploadFile-like object from base64 data"""
    # Handle data URL format: data:application/pdf;base64,<base64_data>
    if base64_data.startswith('data:'):
        # Extract base64 part after comma
        base64_data = base64_data.split(',', 1)[1]
    
    # Decode base64
    try:
        file_bytes = base64.b64decode(base64_data)
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid base64 data for file '{filename}': {str(e)}"
        )
    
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
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Error fetching file from URL '{url}' for file '{filename}': {str(e)}"
        )


async def _process_json_request(
    request_data: ProductsWithRecommendationJSONRequest,
    network: str,
    gender: str,
    client_name: str,
    category: Optional[str],
    db: Session,
    sql_server_db: Session
) -> List[ProductWithRecommendationResponse]:
    """Process JSON request and return products with recommendations"""
    from app.services.product_service import ProductService
    from app.services.recommendation_service import RecommendationService
    from app.services.tob_service import TOBService
    from app.services.case_service import CaseService
    from app.schemas.case import PreferredNetwork
    from app.schemas.tob import TOBType
    from app.utils.file_handler import FileHandler
    from app.utils.pdf_validator import validate_pdf_for_textract
    import time
    
    # Validate network
    network_upper = network.upper()
    network_mapping = {
        "NAS": PreferredNetwork.NAS,
        "NEURON": PreferredNetwork.NEURON,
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
    
    # Convert JSON file data to UploadFile objects
    tob_files = []
    filename_to_category = {}
    
    for file_data in request_data.tobFiles:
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
            # Direct base64 data
            upload_file = _create_upload_file_from_base64(file_data.base64_data, filename)
        elif file_data.preview:
            if file_data.preview.startswith('data:'):
                # Base64 data URL
                upload_file = _create_upload_file_from_base64(file_data.preview, filename)
            elif file_data.preview.startswith('http://') or file_data.preview.startswith('https://'):
                # HTTP/HTTPS URL - fetch the file
                upload_file = await _fetch_file_from_url(file_data.preview, filename)
            elif file_data.preview.startswith('blob:'):
                # Blob URL - can't access from backend
                raise HTTPException(
                    status_code=400,
                    detail=f"Blob URLs (blob:...) cannot be accessed from backend. "
                           f"For file '{filename}', please use an HTTP URL (http://...) or convert to base64 data URL. "
                           f"Example: 'data:application/pdf;base64,<base64_string>' or provide 'base64_data' field directly."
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
        
        tob_files.append(upload_file)
        filename_to_category[filename] = file_data.category
    
    # Create category mapping JSON string (for compatibility with existing code)
    category_mapping = [
        {
            "filename": file_data.path,
            "category": file_data.category,
            "gender": file_data.gender,
            "local_network": file_data.local_network
        }
        for file_data in request_data.tobFiles
    ]
    tob_categories = json.dumps(category_mapping)
    
    # Now use the same processing logic as the multipart endpoint
    # Step 1: Create case
    from app.schemas.case import CaseCreate
    case_data = CaseCreate(
        client_name=client_name,
        preferred_network=preferred_network
    )
    case = CaseService.create_case(db, case_data)
    case_id = case.id
    
    # Step 2: Upload and process all TOB files with categories
    tob_service = TOBService()
    
    # Store TOB records by category
    tob_records_by_category = {}
    
    for tob_file in tob_files:
        category = filename_to_category[tob_file.filename]
        
        # Save TOB file
        file_path, filename = await FileHandler.save_uploaded_file(
            tob_file, case_id, f"existing_{category.lower()}"
        )
        file_size = FileHandler.get_file_size(file_path)
        
        # Validate PDF is text-based
        is_valid, error_message = validate_pdf_for_textract(file_path)
        if not is_valid:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid PDF file '{tob_file.filename}': {error_message}"
            )
        
        # Create TOB record
        tob_record = tob_service.create_tob(
            db=db,
            case_id=case_id,
            tob_type=TOBType.EXISTING,
            file_name=filename,
            file_path=file_path,
            file_size=file_size
        )
        
        # Parse and process TOB with gender-aware extraction
        try:
            tob_record = tob_service.parse_and_process_tob(
                db, tob_record.id, gender=gender_lower
            )
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to parse TOB file '{tob_file.filename}': {str(e)}"
            )
        
        # Group by category
        if category not in tob_records_by_category:
            tob_records_by_category[category] = []
        tob_records_by_category[category].append(tob_record)
    
    # Step 3: Generate recommendations for each category
    recommendation_service = RecommendationService()
    combined_product_recs = {}  # {product_id: {similarity_score, best_plan_id, categories, reason}}
    
    for category, tob_records in tob_records_by_category.items():
        try:
            recommendations = recommendation_service.generate_recommendations(
                db=db,
                sql_server_db=sql_server_db,
                case_id=case_id,
                category=category,
                tob_records=tob_records
            )
            
            # Combine recommendations across categories
            for rec in recommendations:
                product_id = rec.get("product_id")
                if product_id:
                    if product_id not in combined_product_recs:
                        combined_product_recs[product_id] = {
                            "similarity_score": rec.get("similarity_score", 0.0),
                            "best_plan_id": rec.get("plan_id"),
                            "recommendation_reason": rec.get("reason", ""),
                            "categories": [],
                            "is_recommended": False
                        }
                    
                    # Add category to list
                    if category not in combined_product_recs[product_id]["categories"]:
                        combined_product_recs[product_id]["categories"].append(category)
                    
                    # Update if this recommendation has higher similarity
                    if rec.get("similarity_score", 0.0) > combined_product_recs[product_id]["similarity_score"]:
                        combined_product_recs[product_id]["similarity_score"] = rec.get("similarity_score", 0.0)
                        combined_product_recs[product_id]["best_plan_id"] = rec.get("plan_id")
                        combined_product_recs[product_id]["recommendation_reason"] = rec.get("reason", "")
                    
                    combined_product_recs[product_id]["is_recommended"] = True
        except Exception as e:
            print(f"Warning: Could not generate recommendation for category {category}: {e}")
    
    # Step 4: Get all products for the network
    network_id = ProductService.get_network_id_by_name(sql_server_db, network_upper)
    if not network_id:
        raise HTTPException(
            status_code=400,
            detail=f"Network '{network_upper}' not found. Please check network name."
        )
    
    products = ProductService.get_all_products(sql_server_db, network_id=network_id)
    
    if not products:
        return []
    
    # Preload all plans for products
    product_ids = [product.ID for product in products]
    plans_by_product = ProductService.get_plans_by_product_ids(
        sql_server_db,
        product_ids=product_ids,
        network_id=network_id,
        include_archived=False
    )
    
    # Build response
    result = []
    for product in products:
        product_response = ProductWithRecommendationResponse.model_validate(product)
        
        rec_data = combined_product_recs.get(product.ID, {})
        similarity_score = rec_data.get("similarity_score", 0.0)
        best_plan_id = rec_data.get("best_plan_id")
        recommendation_reason = rec_data.get("recommendation_reason")
        recommended_categories = rec_data.get("categories", [])
        is_recommended = len(recommended_categories) > 0 or rec_data.get("is_recommended", False)
        
        product_plans = plans_by_product.get(product.ID, [])
        
        plan_responses = []
        for plan in product_plans:
            plan_response = PlanSummaryResponse.model_validate(plan)
            if best_plan_id and plan.ID == best_plan_id:
                plan_response.is_ai_recommended = True
                plan_response.recommendation_reason = recommendation_reason
                plan_response.recommended_for_categories = recommended_categories
            
            # Filter by category if category parameter is provided
            if category:
                # Only include plans recommended for this category
                plan_cats = plan_response.recommended_for_categories or []
                if category.upper() not in [cat.upper() for cat in plan_cats]:
                    # Skip this plan if it's not recommended for the requested category
                    continue
            
            plan_responses.append(plan_response)
        
        product_response.plans = plan_responses
        
        # Skip products with no plans if category filter is applied
        if category and len(plan_responses) == 0:
            continue
        
        product_response.is_ai_recommended = is_recommended
        product_response.similarity_score = similarity_score
        product_response.recommendation_confidence = similarity_score
        product_response.recommendation_reason = recommendation_reason
        product_response.recommended_for_categories = recommended_categories
        product_response.recommended_plan_id = best_plan_id
        
        result.append(product_response)
    
    return result


@router.post("/products-with-recommendation", response_model=List[ProductWithRecommendationResponse])
async def get_products_with_recommendation(
    request: Request,
    network: str = Query(..., description="Network name: NAS, Neuron, MAXNET, or MEDNET"),
    client_name: str = Query("Client", description="Client/Company name"),
    gender: str = Query(..., description="Gender: 'male' or 'female' - determines which benefits to extract"),
    category: Optional[str] = Query(None, description="Optional: Filter plans by category (A, B, C, etc.). If provided, only returns plans recommended for this category. If not provided, returns all plans."),
    db: Session = Depends(get_db),
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Single API endpoint for complete recommendation flow with category-wise TOB processing
    
    Supports both multipart/form-data (file uploads) and JSON (with base64 encoded files) requests.
    
    **For JSON requests:**
    - Send JSON body with structure: {"tobFiles": [{"path": "file.pdf", "preview": "data:application/pdf;base64,...", "category": "A"}]}
    - The 'preview' field should be a data URL (data:application/pdf;base64,...) or use 'base64_data' field
    - Blob URLs are not supported - convert to base64 data URL first
    
    **For multipart/form-data requests:**
    - Option 1: Send files as multipart/form-data with 'tob_files' and 'tob_categories' fields
    - Option 2: Send a single PDF file with 'current_tob' field (optionally include 'category' field, defaults to "A")
    - Can combine both: use 'current_tob' along with 'tob_files' and 'tob_categories'
    
    This endpoint:
    1. Validates PDFs are compatible with AWS Textract (rejects invalid PDFs)
    2. Creates a case (or uses existing)
    3. Uploads and processes multiple TOB files with categories (gender-aware extraction)
    4. Sets preferred network
    5. Generates AI recommendations for each category separately
    6. Returns ALL products from selected network with ALL plans and recommendation flags
    7. Tags recommendations with categories they are recommended for
    
    **Query Parameters:**
    - `category` (optional): Filter plans by category (e.g., "A", "B", "C"). If provided, only returns plans recommended for that category. If not provided, returns all plans with category tags.
    
    **Response Structure:**
    - Each product contains a list of plans
    - Each plan has an `id` field (plan ID)
    - Each plan has `recommended_for_categories` field showing which categories recommend it
    - If `category` parameter is provided, only plans recommended for that category are returned
    - To fetch plan benefits, use the plan `id`:
      - API: GET /api/v1/plans/{plan_id} (returns full plan details including benefits)
      - Database: Query `HealthInsurancePlanBenefit` table where `HealthInsurancePlanID = {plan_id}`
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
            json_request = ProductsWithRecommendationJSONRequest(**body)
        except Exception as e:
            # Provide more detailed error message
            error_msg = str(e)
            if "tobFiles" in error_msg:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid request structure: {error_msg}. Expected format: {{'tobFiles': [{{'path': 'file.pdf', 'preview': 'http://...' or 'data:...', 'category': 'A', 'gender': 'male', 'local_network': 'GN'}}]}} (gender/local_network optional)"
                )
            raise HTTPException(
                status_code=400,
                detail=f"Invalid request structure: {error_msg}"
            )
        
        try:
            return await _process_json_request(
                json_request, network, gender, client_name, category, db, sql_server_db
            )
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"Error processing request: {str(e)}"
            )
    
    # Handle multipart/form-data (original implementation)
    # For multipart, we need to use the original FastAPI dependency injection
    # This is a fallback - ideally use the endpoint with File() and Form() dependencies
    # But we'll parse manually here for compatibility
    try:
        form_data = await request.form()
        
        # Get files and categories from form
        tob_files_list = []
        tob_categories_str = None
        
        # Extract files (can be multiple with same key name)
        if "tob_files" in form_data:
            files = form_data.getlist("tob_files")
            for file_item in files:
                if hasattr(file_item, 'filename'):  # It's an UploadFile
                    tob_files_list.append(file_item)
        
        # Also check for multiple files with indexed keys
        for key in form_data.keys():
            if key.startswith("tob_files[") or (key == "tob_files" and hasattr(form_data[key], 'filename')):
                file_item = form_data[key]
                if hasattr(file_item, 'filename'):
                    tob_files_list.append(file_item)
        
        # Handle current_tob field (single PDF file)
        current_tob_file = form_data.get("current_tob")
        if current_tob_file and hasattr(current_tob_file, 'filename'):
            tob_files_list.append(current_tob_file)
        
        tob_categories_str = form_data.get("tob_categories")
        
        if not tob_files_list:
            raise HTTPException(
                status_code=400,
                detail="No files provided. For multipart/form-data, use 'tob_files' or 'current_tob' field. For JSON, send JSON body with 'tobFiles' array containing base64 data URLs."
            )
        
        # If only current_tob is provided without tob_categories, create a default category mapping
        if not tob_categories_str and current_tob_file and hasattr(current_tob_file, 'filename') and len(tob_files_list) == 1:
            # Default category for current_tob is "A" if not specified
            default_category = form_data.get("category", "A")
            category_mapping = [{"filename": current_tob_file.filename, "category": default_category}]
            tob_categories_str = json.dumps(category_mapping)
        elif not tob_categories_str:
            raise HTTPException(
                status_code=400,
                detail="'tob_categories' field is required for multipart/form-data requests with multiple files, or provide 'category' field when using 'current_tob'"
            )
        
        tob_files = tob_files_list
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Error parsing multipart/form-data: {str(e)}. Make sure to send files as multipart/form-data with 'tob_files' and 'tob_categories' fields, or send JSON with base64 data URLs."
        )
    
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
    
    # Parse category mapping
    try:
        category_mapping = json.loads(tob_categories_str)
        if not isinstance(category_mapping, list):
            raise ValueError("tob_categories must be a JSON array")
    except json.JSONDecodeError as e:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid JSON in tob_categories: {str(e)}"
        )
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Error parsing tob_categories: {str(e)}"
        )
    
    # Create filename to category mapping
    filename_to_category = {}
    for item in category_mapping:
        if not isinstance(item, dict) or "filename" not in item or "category" not in item:
            raise HTTPException(
                status_code=400,
                detail="Each item in tob_categories must have 'filename' and 'category' fields"
            )
        filename_to_category[item["filename"]] = item["category"]
    
    # Validate files - only PDFs are accepted
    for tob_file in tob_files:
        if not tob_file.filename.lower().endswith('.pdf'):
            raise HTTPException(
                status_code=400,
                detail=f"Only PDF files are accepted. File '{tob_file.filename}' is not a PDF."
            )
        
        # Check if file has a category mapping
        if tob_file.filename not in filename_to_category:
            raise HTTPException(
                status_code=400,
                detail=f"File '{tob_file.filename}' does not have a category mapping in tob_categories"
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
        
        # Step 2: Upload and process all TOB files with categories
        tob_service = TOBService()
        from app.utils.pdf_validator import validate_pdf_for_textract
        
        # Store TOB records by category
        tob_records_by_category = {}  # {category: [tob_records]}
        
        for tob_file in tob_files:
            category = filename_to_category[tob_file.filename]
            
            # Save TOB file
            file_path, filename = await FileHandler.save_uploaded_file(
                tob_file, case_id, f"existing_{category.lower()}"
            )
            file_size = FileHandler.get_file_size(file_path)
            
            # Validate PDF is text-based (reject image-based PDFs)
            is_valid, error_message = validate_pdf_for_textract(file_path)
            if not is_valid:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid PDF file '{tob_file.filename}': {error_message}"
                )
            
            # Create TOB record
            tob_record = tob_service.create_tob(
                db=db,
                case_id=case_id,
                tob_type=TOBType.EXISTING,
                file_name=filename,
                file_path=file_path,
                file_size=file_size
            )
            
            # Parse and process TOB with gender-aware extraction
            try:
                tob_record = tob_service.parse_and_process_tob(
                    db,
                    tob_record.id,
                    gender=gender_lower
                )
                
                # Store TOB record by category
                if category not in tob_records_by_category:
                    tob_records_by_category[category] = []
                tob_records_by_category[category].append(tob_record)
                
            except Exception as e:
                raise HTTPException(
                    status_code=500,
                    detail=f"Failed to parse TOB file '{tob_file.filename}' for category '{category}': {str(e)}"
                )
        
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
        
        # Step 6: Extract benefits from each category's TOB files for LLM matching
        # Store benefits by category: {category: {inpatient: [], outpatient: []}}
        benefits_by_category = {}
        
        for category, tob_records in tob_records_by_category.items():
            category_inpatient = []
            category_outpatient = []
            
            # Combine benefits from all TOB files in this category
            for tob_record in tob_records:
                try:
                    tob_record = tob_service.get_tob_by_id(db, tob_record.id)
                    if tob_record:
                        parsed_data = tob_record.parsed_data or {}
                        structured_benefits = parsed_data.get("structured_benefits", {})
                        
                        # Convert to format expected by BenefitLLMMatchingService
                        for benefit in structured_benefits.get("inpatient", []):
                            category_inpatient.append({
                                "benefit_name": benefit.get("benefit_name", ""),
                                "benefit_category": benefit.get("benefit_category", "INPATIENT"),
                                "limit": benefit.get("limit"),
                                "co_pay": benefit.get("co_pay"),
                                "deductible": benefit.get("deductible"),
                                "area_of_coverage": benefit.get("area_of_coverage"),
                                "details": benefit.get("details")
                            })
                        
                        for benefit in structured_benefits.get("outpatient", []):
                            category_outpatient.append({
                                "benefit_name": benefit.get("benefit_name", ""),
                                "benefit_category": benefit.get("benefit_category", "OUTPATIENT"),
                                "limit": benefit.get("limit"),
                                "co_pay": benefit.get("co_pay"),
                                "deductible": benefit.get("deductible"),
                                "area_of_coverage": benefit.get("area_of_coverage"),
                                "details": benefit.get("details")
                            })
                except Exception as e:
                    print(f"Warning: Could not extract benefits for category '{category}': {e}")
            
            benefits_by_category[category] = {
                "inpatient": category_inpatient,
                "outpatient": category_outpatient
            }
        
        # Step 7: Generate LLM-based recommendations for each category
        # Store recommendations by category: {category: {product_recommendations_map: {}, plan_recommendations_map: {}}}
        recommendations_by_category = {}
        
        # Get threshold from settings (default 0.1 = 10%)
        matching_threshold = getattr(settings, 'BENEFIT_MATCHING_THRESHOLD', 0.1)
        
        try:
            from app.services.benefit_llm_matching_service import BenefitLLMMatchingService
            matching_service = BenefitLLMMatchingService()
            
            for category, benefits in benefits_by_category.items():
                category_inpatient = benefits["inpatient"]
                category_outpatient = benefits["outpatient"]
                
                if not category_inpatient and not category_outpatient:
                    print(f"Warning: No benefits found for category '{category}', skipping matching")
                    continue
                
                # Get LLM-based recommendations for this category
                llm_recommendations = matching_service.match_and_recommend(
                    sql_server_db=sql_server_db,
                    user_inpatient_benefits=category_inpatient,
                    user_outpatient_benefits=category_outpatient,
                    network_id=network_id,
                    limit_plans=50  # Analyze more plans to get better recommendations
                )
                
                # Process recommendations and map to products/plans for this category
                category_product_map = {}
                category_plan_map = {}
                
                for rec in llm_recommendations.get("recommendations", []):
                    plan_id = rec.get("plan_id")
                    match_score = rec.get("overall_match_score", 0.0) / 100.0  # Convert to 0-1 scale
                    
                    # Get plan details to find product
                    plan_details = ProductService.get_plan_with_details(sql_server_db, plan_id)
                    if plan_details:
                        plan = plan_details.get("plan")
                        product = plan_details.get("product")
                        
                        if product:
                            product_id = product.ID
                            
                            # Store plan recommendation for this category
                            category_plan_map[plan_id] = {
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
                            if product_id not in category_product_map:
                                category_product_map[product_id] = {
                                    "product_id": product_id,
                                    "similarity_score": match_score,
                                    "best_plan_id": plan_id,
                                    "recommendation_reason": rec.get("recommendation_reason", ""),
                                    "recommendation_confidence": match_score
                                }
                            else:
                                # Update if this plan has better score
                                current_score = category_product_map[product_id]["similarity_score"]
                                if match_score > current_score:
                                    category_product_map[product_id].update({
                                        "similarity_score": match_score,
                                        "best_plan_id": plan_id,
                                        "recommendation_reason": rec.get("recommendation_reason", ""),
                                        "recommendation_confidence": match_score
                                    })
                
                # Apply threshold to determine recommendations for this category
                for product_id, rec_data in category_product_map.items():
                    rec_data["is_recommended"] = rec_data["similarity_score"] >= matching_threshold
                
                for plan_id, plan_rec in category_plan_map.items():
                    plan_rec["is_recommended"] = plan_rec["match_score"] >= matching_threshold
                
                # Store recommendations for this category
                recommendations_by_category[category] = {
                    "product_recommendations": category_product_map,
                    "plan_recommendations": category_plan_map
                }
        
        except Exception as e:
            # Log error but continue - recommendations_by_category will be empty
            print(f"Warning: LLM matching failed for some categories: {e}")
            import traceback
            traceback.print_exc()
        
        # Step 8: Build response with recommendation flags and plans, combining all categories
        # Preload all plans for products to avoid N+1 queries
        product_ids = [product.ID for product in products]
        plans_by_product = ProductService.get_plans_by_product_ids(
            sql_server_db,
            product_ids=product_ids,
            network_id=network_id,
            include_archived=False
        )

        # Combine recommendations from all categories
        # Track which categories recommend each product/plan
        combined_product_recs = {}  # {product_id: {best_score, best_plan_id, categories: [], ...}}
        combined_plan_recs = {}  # {plan_id: {best_score, categories: [], ...}}
        
        for category, recs in recommendations_by_category.items():
            product_recs = recs.get("product_recommendations", {})
            plan_recs = recs.get("plan_recommendations", {})
            
            # Process product recommendations
            for product_id, rec_data in product_recs.items():
                if product_id not in combined_product_recs:
                    combined_product_recs[product_id] = {
                        "similarity_score": rec_data.get("similarity_score", 0.0),
                        "best_plan_id": rec_data.get("best_plan_id"),
                        "recommendation_reason": rec_data.get("recommendation_reason", ""),
                        "recommendation_confidence": rec_data.get("recommendation_confidence", 0.0),
                        "is_recommended": rec_data.get("is_recommended", False),
                        "categories": []
                    }
                
                # Add category if recommended
                if rec_data.get("is_recommended", False):
                    combined_product_recs[product_id]["categories"].append(category)
                
                # Update if this category has better score
                if rec_data.get("similarity_score", 0.0) > combined_product_recs[product_id]["similarity_score"]:
                    combined_product_recs[product_id].update({
                        "similarity_score": rec_data.get("similarity_score", 0.0),
                        "best_plan_id": rec_data.get("best_plan_id"),
                        "recommendation_reason": rec_data.get("recommendation_reason", ""),
                        "recommendation_confidence": rec_data.get("recommendation_confidence", 0.0)
                    })
            
            # Process plan recommendations
            for plan_id, plan_rec in plan_recs.items():
                if plan_id not in combined_plan_recs:
                    combined_plan_recs[plan_id] = {
                        "match_score": plan_rec.get("match_score", 0.0),
                        "recommendation_reason": plan_rec.get("recommendation_reason", ""),
                        "is_recommended": plan_rec.get("is_recommended", False),
                        "categories": []
                    }
                
                # Add category if recommended
                if plan_rec.get("is_recommended", False):
                    combined_plan_recs[plan_id]["categories"].append(category)
                
                # Update if this category has better score
                if plan_rec.get("match_score", 0.0) > combined_plan_recs[plan_id]["match_score"]:
                    combined_plan_recs[plan_id].update({
                        "match_score": plan_rec.get("match_score", 0.0),
                        "recommendation_reason": plan_rec.get("recommendation_reason", "")
                    })

        result = []
        for product in products:
            product_response = ProductWithRecommendationResponse.model_validate(product)
            
            # Get combined recommendation data for this product
            rec_data = combined_product_recs.get(product.ID, {})
            similarity_score = rec_data.get("similarity_score", 0.0)
            best_plan_id = rec_data.get("best_plan_id")
            recommendation_reason = rec_data.get("recommendation_reason")
            recommended_categories = rec_data.get("categories", [])
            is_recommended = len(recommended_categories) > 0 or rec_data.get("is_recommended", False)
            
            # Get ALL plans for this product from the preloaded map
            product_plans = plans_by_product.get(product.ID, [])
            
            # Convert all plans to response format
            plan_responses = []
            for plan in product_plans:
                plan_response = PlanSummaryResponse.model_validate(plan)
                
                # Check if this plan has recommendation data
                plan_rec = combined_plan_recs.get(plan.ID)
                if plan_rec:
                    plan_match_score = plan_rec.get("match_score", 0.0)
                    plan_categories = plan_rec.get("categories", [])
                    plan_response.is_ai_recommended = len(plan_categories) > 0 or plan_rec.get("is_recommended", False)
                    plan_response.recommendation_reason = plan_rec.get("recommendation_reason", "")
                    plan_response.recommended_for_categories = plan_categories if plan_categories else None
                elif best_plan_id and plan.ID == best_plan_id:
                    # Fallback to product-level recommendation
                    plan_response.is_ai_recommended = is_recommended
                    if recommendation_reason:
                        plan_response.recommendation_reason = recommendation_reason
                    plan_response.recommended_for_categories = recommended_categories if recommended_categories else None
                else:
                    plan_response.is_ai_recommended = False
                    plan_response.recommended_for_categories = None
                
                # Filter by category if category parameter is provided
                if category:
                    # Only include plans recommended for this category
                    plan_cats = plan_response.recommended_for_categories or []
                    if category.upper() not in [cat.upper() for cat in plan_cats]:
                        # Skip this plan if it's not recommended for the requested category
                        continue
                
                plan_responses.append(plan_response)
            
            product_response.plans = plan_responses
            
            # Skip products with no plans if category filter is applied
            if category and len(plan_responses) == 0:
                continue
            
            # Set AI recommendation flag and similarity score for product
            product_response.is_ai_recommended = is_recommended
            product_response.similarity_score = similarity_score
            product_response.recommendation_confidence = rec_data.get("recommendation_confidence", similarity_score)
            product_response.recommendation_reason = recommendation_reason
            product_response.recommended_for_categories = recommended_categories if recommended_categories else None
            if best_plan_id:
                product_response.recommended_plan_id = best_plan_id
            
            result.append(product_response)
        
        # Sort by similarity score (descending) - best matches first
        result.sort(key=lambda x: x.similarity_score or 0.0, reverse=True)
        
        # Get extracted TOB data for verification (combine from all categories)
        extracted_tob_data = None
        try:
            # Combine TOB data from all categories
            from app.schemas.product import ExtractedTOBDataResponse, TOBBenefitResponse
            from collections import defaultdict
            
            all_inpatient = []
            all_outpatient = []
            all_maternity = []
            all_other = []
            
            # Collect benefits from all TOB records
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
            
            for category, tob_records in tob_records_by_category.items():
                for tob_record in tob_records:
                    tob_record = tob_service.get_tob_by_id(db, tob_record.id)
                    if tob_record:
                        parsed_data = tob_record.parsed_data or {}
                        structured_benefits = parsed_data.get("structured_benefits", {})
                        
                        # Add benefits to combined lists
                        all_inpatient.extend(structured_benefits.get("inpatient", []))
                        all_outpatient.extend(structured_benefits.get("outpatient", []))
                        all_maternity.extend(structured_benefits.get("maternity", []))
                        all_other.extend(structured_benefits.get("other", []))
            
            # Create combined TOB data response
            if all_inpatient or all_outpatient or all_maternity or all_other:
                extracted_tob_data = ExtractedTOBDataResponse(
                    inpatient=convert_benefits_to_response(all_inpatient),
                    outpatient=convert_benefits_to_response(all_outpatient),
                    maternity=convert_benefits_to_response(all_maternity),
                    other=convert_benefits_to_response(all_other),
                    extraction_method="combined_categories",
                    total_benefits=len(all_inpatient) + len(all_outpatient) + len(all_maternity) + len(all_other)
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


@router.post("/plans/recommend-by-category", response_model=PlanRecommendationsResponse)
async def recommend_plans_by_category(
    request: Request,
    network: int = Query(..., description="Network ID (e.g., 1 for MEDNET, 2 for NAS, etc.)"),
    product: Optional[int] = Query(None, description="Optional: Product ID to filter plans. If provided, only returns plans from this product. If not provided, returns plans from all products in the network."),
    location: Optional[str] = Query(None, description="Optional: Location/Emirate (e.g., 'Dubai', 'Abu Dhabi'). Used to filter out incompatible plans (DOH plans for Dubai users, DHA plans for Abu Dhabi users)."),
    local_network: Optional[str] = Query(None, description="Optional: Local network tier from previous API (/api/v1/tobs/analyze-tob). If provided, filters plans to only show plans matching this local network tier. If not provided, will extract from TOB files."),
    db: Session = Depends(get_db),
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Upload TOB files with categories and get AI-recommended plans based on TOB benefits analysis.
    
    AI analyzes uploaded TOBs (inpatient/outpatient benefits, annual limits) and recommends the best matching
    plans across all products in the specified network.
    
    **Supports both multipart/form-data (file uploads) and JSON (with base64 encoded files) requests.**
    
    **For JSON requests:**
    - Send JSON body with structure: {"tobFiles": [{"path": "file.pdf", "preview": "data:application/pdf;base64,...", "category": "A", "gender": "male", "local_network": "GN"}]}
    - Each TOB file can have its own gender (e.g., Category A with females, Category B with males) and local network tier (e.g., "GN", "Silver Premium")
    - The 'preview' field should be a data URL (data:application/pdf;base64,...) or use 'base64_data' field
    - The 'gender' field is optional (defaults to "male" if not provided)
    - The 'local_network' field is optional but recommended when you already know the detected local network per category
    - Blob URLs are not supported - convert to base64 data URL first
    
    **For multipart/form-data requests:**
    - Option 1: Send files as multipart/form-data with 'tob_files' and a JSON 'tob_categories' field (each entry supports `filename`, `category`, optional `gender`, and optional `local_network`)
    - Option 2: Send a single PDF file with 'current_tob' field (optionally include 'category', 'gender', and 'local_network' fields, defaults to "A", "male", and null)
    - Can combine both: use 'current_tob' along with 'tob_files' and 'tob_categories'
    
    **Query Parameters:**
    - `network`: Network ID (integer) - Required
    - `product`: Optional Product ID (integer). If provided, filters plans to only this product. If not provided, returns plans from all products in the network.
    - `location`: Optional Location/Emirate (string). If provided, filters out incompatible plans:
      - If location is "Dubai" or "dubai": Excludes DOH plans (Department of Health - Abu Dhabi plans)
      - If location is "Abu Dhabi" or "abu dhabi": Excludes DHA plans (Dubai Health Authority plans)
    - `local_network`: Optional Local network tier (string). If provided, filters plans to only show plans matching this local network tier (e.g., "Gold", "CN", "GN", "Silver Premium"). This should be the `local_network` value from the `/api/v1/tobs/analyze-tob` API response. If not provided, will extract from TOB files.
    
    **Response:**
    - Returns list of plan recommendations with:
      - **plan_id**: Plan ID - **USE THIS ID TO FETCH PLAN BENEFITS FROM DATABASE**
        - Database Query: `SELECT * FROM dbo.HealthInsurancePlanBenefit WHERE HealthInsurancePlanID = {plan_id} AND IsArchived = 0`
        - API Endpoint: `GET /api/v1/plans/{plan_id}` (returns full plan details including benefits)
      - plan_name: Plan name
      - category: Category (A, B, C, etc.) for which this plan is recommended
      - similarity_score: Match score (0.0 to 1.0) based on benefit matching
      - recommendation_reason: Explanation for recommendation
      - product_id: Product ID that contains this plan
      - product_name: Product name
      - starting_price: Lowest available premium captured in SQL Server pricing table
      - annual_limit: Inferred annual coverage limit (numeric value)
      - annual_limit_text: Human-readable annual limit string (e.g., "USD 10,000,000")
    """
    # Detect content type and handle JSON vs multipart/form-data
    content_type = request.headers.get("content-type", "").lower()
    
    # Validate network ID exists
    network_id = network
    network_obj = sql_server_db.query(HealthInsurancePlanNetwork).filter(
        HealthInsurancePlanNetwork.ID == network_id,
        HealthInsurancePlanNetwork.IsArchived == False
    ).first()
    
    if not network_obj:
        raise HTTPException(
            status_code=404,
            detail=f"Network with ID '{network_id}' not found or is archived."
        )
    
    # Validate and get product ID if product parameter is provided
    product_id = None
    product_name = None
    if product:
        # Validate product ID exists and belongs to the network
        product_obj = ProductService.get_product_by_id(sql_server_db, product)
        
        if not product_obj:
            raise HTTPException(
                status_code=404,
                detail=f"Product with ID '{product}' not found or is archived."
            )
        
        # Verify product belongs to the specified network
        if product_obj.HealthInsurancePlanNetworkID != network_id:
            raise HTTPException(
                status_code=400,
                detail=f"Product ID '{product}' does not belong to network ID '{network_id}'."
            )
        
        product_id = product_obj.ID
        product_name = product_obj.Name
        print(f"DEBUG: Filtering plans for product '{product_name}' (ID: {product_id}) in network ID '{network_id}'")
    
    # Parse TOB files (similar to existing endpoint)
    tob_files = []
    filename_to_category = {}
    filename_to_gender = {}  # Store gender per file/category - each TOB can have its own gender
    category_local_networks: Dict[str, Optional[str]] = {}
    category_tier_filters: Dict[str, Dict[str, List[Any]]] = {}
    
    if "application/json" in content_type:
        # Handle JSON request
        try:
            body = await request.json()
        except json.JSONDecodeError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid JSON format: {str(e)}"
            )
        
        if "tobFiles" not in body:
            raise HTTPException(
                status_code=400,
                detail="Missing 'tobFiles' field in request body"
            )
        
        try:
            json_request = ProductsWithRecommendationJSONRequest(**body)
        except Exception as e:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid request structure: {str(e)}"
            )
        
        # Convert JSON file data to UploadFile objects
        for file_data in json_request.tobFiles:
            filename = file_data.path
            
            if not filename.lower().endswith('.pdf'):
                raise HTTPException(
                    status_code=400,
                    detail=f"Only PDF files are accepted. File '{filename}' is not a PDF."
                )
            
            upload_file = None
            if file_data.base64_data:
                upload_file = _create_upload_file_from_base64(file_data.base64_data, filename)
            elif file_data.preview:
                if file_data.preview.startswith('data:'):
                    upload_file = _create_upload_file_from_base64(file_data.preview, filename)
                elif file_data.preview.startswith('http://') or file_data.preview.startswith('https://'):
                    upload_file = await _fetch_file_from_url(file_data.preview, filename)
                elif file_data.preview.startswith('blob:'):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Blob URLs are not supported. Please convert to base64 data URL."
                    )
                else:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid preview URL for file '{filename}'"
                    )
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"File '{filename}' must have either 'base64_data' or 'preview' field"
                )
    else:
        # Handle multipart/form-data
        try:
            form_data = await request.form()
            
            tob_files_list = []
            current_tob_file = form_data.get("current_tob")
            if current_tob_file and hasattr(current_tob_file, 'filename'):
                tob_files_list.append(current_tob_file)
            
            if "tob_files" in form_data:
                files = form_data.getlist("tob_files")
                for file_item in files:
                    if hasattr(file_item, 'filename'):
                        tob_files_list.append(file_item)
            
            for key in form_data.keys():
                if key.startswith("tob_files[") or (key == "tob_files" and hasattr(form_data[key], 'filename')):
                    file_item = form_data[key]
                    if hasattr(file_item, 'filename'):
                        tob_files_list.append(file_item)
            
            tob_categories_str = form_data.get("tob_categories")
            
            if not tob_files_list:
                raise HTTPException(
                    status_code=400,
                    detail="No files provided"
                )
            
            if not tob_categories_str and current_tob_file and hasattr(current_tob_file, 'filename') and len(tob_files_list) == 1:
                default_category = form_data.get("category", "A")
                default_gender = form_data.get("gender", "male")
                default_local_network = form_data.get("local_network")
                category_mapping = [{
                    "filename": current_tob_file.filename,
                    "category": default_category,
                    "gender": default_gender,
                    "local_network": default_local_network
                }]
                tob_categories_str = json.dumps(category_mapping)
            elif not tob_categories_str:
                raise HTTPException(
                    status_code=400,
                    detail="'tob_categories' field is required for multipart/form-data requests"
                )
            
            tob_files = tob_files_list
            
            # Parse category mapping
            try:
                category_mapping = json.loads(tob_categories_str)
                if not isinstance(category_mapping, list):
                    raise ValueError("tob_categories must be a JSON array")
            except json.JSONDecodeError as e:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid JSON in tob_categories: {str(e)}"
                )
            
            for item in category_mapping:
                if not isinstance(item, dict) or "filename" not in item or "category" not in item:
                    raise HTTPException(
                        status_code=400,
                        detail="Each item in tob_categories must have 'filename' and 'category' fields"
                    )
                filename_to_category[item["filename"]] = item["category"]
                
                # Get gender for this file (optional, defaults to "male")
                file_gender = (item.get("gender", "male") or "male").lower()
                if file_gender not in ['male', 'female']:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid gender '{item.get('gender')}' for file '{item['filename']}'. Must be 'male' or 'female'"
                    )
                filename_to_gender[item["filename"]] = file_gender
            
            local_network_value = item.get("local_network")
            if local_network_value:
                category_local_networks[item["category"]] = local_network_value
        
        except Exception as e:
            raise HTTPException(
                status_code=400,
                detail=f"Error parsing multipart/form-data: {str(e)}"
            )
    
    if not tob_files:
        raise HTTPException(
            status_code=400,
            detail="No TOB files provided"
        )
    
    # Validate files
    for tob_file in tob_files:
        if not tob_file.filename.lower().endswith('.pdf'):
            raise HTTPException(
                status_code=400,
                detail=f"Only PDF files are accepted. File '{tob_file.filename}' is not a PDF."
            )
        
        if tob_file.filename not in filename_to_category:
            raise HTTPException(
                status_code=400,
                detail=f"File '{tob_file.filename}' does not have a category mapping"
            )
    
    # Process TOB files and extract benefits by category
    from app.services.tob_service import TOBService
    from app.services.case_service import CaseService
    from app.schemas.case import CaseCreate, PreferredNetwork
    from app.schemas.tob import TOBType
    from app.utils.file_handler import FileHandler
    from app.utils.pdf_validator import validate_pdf_for_textract
    
    # Create a temporary case
    # Map network ID to PreferredNetwork enum (from DATABASE_ANALYSIS_SUMMARY.md: 1=MEDNET, 3=NAS, 4=NEURON, 5=MAXNET)
    network_name_mapping = {
        1: "MEDNET",
        3: "NAS",
        4: "NEURON",
        5: "MAXNET"
    }
    network_name = network_name_mapping.get(network_id, "MEDNET")
    case_data = CaseCreate(
        client_name="Temp",
        preferred_network=PreferredNetwork[network_name] if network_name in PreferredNetwork.__members__ else PreferredNetwork.MEDNET
    )
    case = CaseService.create_case(db, case_data)
    case_id = case.id
    
    # Process TOB files
    tob_service = TOBService()
    tob_records_by_category = {}
    
    for tob_file in tob_files:
        category = filename_to_category[tob_file.filename]
        
        # Save TOB file
        file_path, filename = await FileHandler.save_uploaded_file(
            tob_file, case_id, f"existing_{category.lower()}"
        )
        file_size = FileHandler.get_file_size(file_path)
        
        # Validate PDF
        is_valid, error_message = validate_pdf_for_textract(file_path)
        if not is_valid:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid PDF file '{tob_file.filename}': {error_message}"
            )
        
        # Create TOB record
        tob_record = tob_service.create_tob(
            db=db,
            case_id=case_id,
            tob_type=TOBType.EXISTING,
            file_name=filename,
            file_path=file_path,
            file_size=file_size
        )
        
        # Parse and process TOB with gender-specific to this file/category
        try:
            file_gender = filename_to_gender.get(tob_file.filename, "male")  # Get gender for this specific file
            tob_record = tob_service.parse_and_process_tob(
                db, tob_record.id, gender=file_gender
            )
            
            if category not in tob_records_by_category:
                tob_records_by_category[category] = []
            tob_records_by_category[category].append(tob_record)
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to parse TOB file '{tob_file.filename}': {str(e)}"
            )
    
    # Extract benefits by category and network information
    benefits_by_category = {}
    network_info_by_category = {}  # Store network mapping info per category
    
    network_mapper = NetworkMappingService()
    tier_mapping_service = NetworkTierMappingService()
    
    for category, tob_records in tob_records_by_category.items():
        category_inpatient = []
        category_outpatient = []
        category_network_info = {
            "provider_name": None,
            "local_network": None,
            "claim_administrator": None,
            "mapped_network": None,
            "mapped_tier": None
        }
        
        override_local_network = category_local_networks.get(category)
        if override_local_network:
            category_network_info["local_network"] = override_local_network
            if not category_network_info["provider_name"]:
                category_network_info["provider_name"] = network_name
            if not category_network_info["claim_administrator"]:
                category_network_info["claim_administrator"] = network_name
        
        for tob_record in tob_records:
            try:
                tob_record = tob_service.get_tob_by_id(db, tob_record.id)
                if tob_record:
                    parsed_data = tob_record.parsed_data or {}
                    structured_benefits = parsed_data.get("structured_benefits", {})
                    
                    # Extract network information from parsed data
                    # Check parsed_data structure - it may have general_info or direct fields
                    general_info = parsed_data.get("general_info", {})
                    if general_info:
                        # Extract from general_info (from TOB extraction service)
                        provider_name = general_info.get("network")
                        local_network = general_info.get("local_network")
                        
                        if provider_name or local_network:
                            category_network_info["provider_name"] = provider_name
                            category_network_info["local_network"] = local_network
                    
                    # Also try to extract from raw text if not found
                    if not category_network_info["provider_name"] and not category_network_info["local_network"]:
                        raw_text = parsed_data.get("raw_text", "")
                        if raw_text:
                            extracted_network_info = network_mapper.extract_network_info_from_text(raw_text)
                            if extracted_network_info.get("provider_name"):
                                category_network_info["provider_name"] = extracted_network_info["provider_name"]
                            if extracted_network_info.get("local_network"):
                                category_network_info["local_network"] = extracted_network_info["local_network"]
                            if extracted_network_info.get("claim_administrator"):
                                category_network_info["claim_administrator"] = extracted_network_info["claim_administrator"]
                    
                    # Map network to MaxHealth network/tier
                    if category_network_info["provider_name"] or category_network_info["local_network"]:
                        mapped_result = network_mapper.map_network(
                            provider_name=category_network_info["provider_name"],
                            local_network=category_network_info["local_network"],
                            claim_administrator=category_network_info["claim_administrator"]
                        )
                        if mapped_result:
                            category_network_info["mapped_network"], category_network_info["mapped_tier"] = mapped_result
                            print(f"DEBUG: Category '{category}' - Mapped network: {category_network_info['provider_name']} ({category_network_info['local_network']}) -> MaxHealth {category_network_info['mapped_network']} {category_network_info['mapped_tier']}")
                    
                    for benefit in structured_benefits.get("inpatient", []):
                        category_inpatient.append({
                            "benefit_name": benefit.get("benefit_name", ""),
                            "benefit_category": benefit.get("benefit_category", "INPATIENT"),
                            "limit": benefit.get("limit"),
                            "co_pay": benefit.get("co_pay"),
                            "deductible": benefit.get("deductible"),
                            "area_of_coverage": benefit.get("area_of_coverage"),
                            "details": benefit.get("details")
                        })
                    
                    for benefit in structured_benefits.get("outpatient", []):
                        category_outpatient.append({
                            "benefit_name": benefit.get("benefit_name", ""),
                            "benefit_category": benefit.get("benefit_category", "OUTPATIENT"),
                            "limit": benefit.get("limit"),
                            "co_pay": benefit.get("co_pay"),
                            "deductible": benefit.get("deductible"),
                            "area_of_coverage": benefit.get("area_of_coverage"),
                            "details": benefit.get("details")
                        })
            except Exception as e:
                print(f"Warning: Could not extract benefits for category '{category}': {e}")
        
        benefits_by_category[category] = {
            "inpatient": category_inpatient,
            "outpatient": category_outpatient
        }
        network_info_by_category[category] = category_network_info
        
        # Build tier filters for this category based on detected or provided local network
        category_tier_names: List[str] = []
        category_tier_numbers: List[int] = []
        
        def add_category_tier_name(name: Optional[str]):
            if name and name not in category_tier_names:
                category_tier_names.append(name)
        
        def add_category_tier_number(number: Optional[int]):
            if number and number not in category_tier_numbers:
                category_tier_numbers.append(number)
        
        candidate_network = category_network_info.get("mapped_network") or category_network_info.get("claim_administrator") or network_name
        maxhealth_network_label = None
        if candidate_network:
            maxhealth_network_label = tier_mapping_service.get_maxhealth_network(candidate_network) or tier_mapping_service.get_maxhealth_network(network_name)
        else:
            maxhealth_network_label = tier_mapping_service.get_maxhealth_network(network_name)
        
        mapped_tier = category_network_info.get("mapped_tier")
        if mapped_tier:
            add_category_tier_name(mapped_tier)
            if maxhealth_network_label:
                tier_num = tier_mapping_service.get_tier_number_for_network(maxhealth_network_label, mapped_tier)
                add_category_tier_number(tier_num)
        
        detected_local_network = category_network_info.get("local_network")
        if detected_local_network:
            tier_match = None
            if maxhealth_network_label:
                tier_match = tier_mapping_service.match_local_network_to_tier(detected_local_network, maxhealth_network_label)
            if tier_match:
                add_category_tier_number(tier_match.get("tier_number"))
                add_category_tier_name(tier_match.get("tier_name"))
            else:
                matched_names = tier_mapping_service.find_matching_tier_names(detected_local_network, candidate_network or network_name)
                for name in matched_names:
                    add_category_tier_name(name)
                tier_number = tier_mapping_service.get_tier_from_keyword(detected_local_network)
                add_category_tier_number(tier_number)
        
        category_tier_filters[category] = {
            "names": category_tier_names,
            "numbers": category_tier_numbers
        }
    
    # Determine global (query parameter) local network tier filters
    global_tier_names: List[str] = []
    global_tier_numbers: List[int] = []
    
    def _add_global_tier_name(network_label: Optional[str], tier_number: Optional[int]):
        """Helper to append tier names derived from tier numbers for global filtering."""
        if not tier_number:
            return
        if network_label:
            tier_name = tier_mapping_service.get_tier_name(network_label, tier_number)
            if tier_name and tier_name not in global_tier_names:
                global_tier_names.append(tier_name)
    
    if local_network:
        # Use provided local_network directly
        claim_handler_name = network_name  # network_name is already set (MEDNET, NAS, NEURON, etc.)
        maxhealth_network = tier_mapping_service.get_maxhealth_network(claim_handler_name)
        
        tier_match = None
        if maxhealth_network:
            tier_match = tier_mapping_service.match_local_network_to_tier(local_network, maxhealth_network)
        
        if tier_match:
            tier_number = tier_match.get("tier_number")
            if tier_number and tier_number not in global_tier_numbers:
                global_tier_numbers.append(tier_number)
            tier_name = tier_match.get("tier_name")
            if tier_name and tier_name not in global_tier_names:
                global_tier_names.append(tier_name)
            else:
                _add_global_tier_name(maxhealth_network, tier_number)
            print(f"DEBUG: Using provided local_network parameter '{local_network}' -> matched tier number '{tier_match.get('tier_number')}' and tier name '{tier_match.get('tier_name')}' for network '{maxhealth_network}'")
        else:
            # Try to find matching tier names across all networks
            global_tier_names = tier_mapping_service.find_matching_tier_names(local_network, claim_handler_name)
            tier_number = tier_mapping_service.get_tier_from_keyword(local_network)
            if tier_number and tier_number not in global_tier_numbers:
                global_tier_numbers.append(tier_number)
            if global_tier_names:
                print(f"DEBUG: Using provided local_network parameter '{local_network}' -> found matching tiers: {global_tier_names}")
            else:
                # Fallback: use local_network as-is for direct matching
                global_tier_names = [local_network]
                print(f"DEBUG: Using provided local_network parameter '{local_network}' directly (no keyword match found)")
    
    # Step 1: Pre-filter plans by product_id if specified (OPTIMIZATION: Filter at DB level)
    # This reduces the number of plans analyzed by LLM, making it much faster
    all_plans = ProductService.get_all_plans(
        sql_server_db,
        product_id=product_id,  # Filter by product at DB level if specified
        network_id=network_id,
        include_archived=False,
        load_relationships=False  # OPTIMIZATION: Don't load relationships yet (saves time)
    )
    
    # Step 1.5: Filter plans based on location (exclude incompatible emirate-specific plans)
    if location:
        location_lower = location.lower().strip()
        original_count = len(all_plans)
        
        if location_lower in ['dubai', 'dubai emirate']:
            # Dubai users: Exclude DOH plans (Department of Health - Abu Dhabi plans)
            all_plans = [p for p in all_plans if 'doh' not in p.Name.lower()]
            print(f"DEBUG: Location filter (Dubai) - Excluded DOH plans. Remaining: {len(all_plans)}/{original_count} plans")
        elif location_lower in ['abu dhabi', 'abu dhabi emirate', 'abudhabi']:
            # Abu Dhabi users: Exclude DHA plans (Dubai Health Authority plans)
            all_plans = [p for p in all_plans if 'dha' not in p.Name.lower()]
            print(f"DEBUG: Location filter (Abu Dhabi) - Excluded DHA plans. Remaining: {len(all_plans)}/{original_count} plans")
        else:
            print(f"DEBUG: Location '{location}' provided but no specific filtering applied (not Dubai or Abu Dhabi)")
    
    # Step 1.6: Filter plans based on local network tier (if provided or extracted from TOB)
    if global_tier_names or global_tier_numbers:
        original_count = len(all_plans)
        filtered_plans = []
        
        for plan in all_plans:
            plan_local_network = plan.NetworkName if hasattr(plan, 'NetworkName') and plan.NetworkName else None
            if plan_local_network:
                plan_tier_normalized = plan_local_network.strip()
                
                matches_by_name = False
                for target_tier in global_tier_names:
                    target_tier_normalized = target_tier.strip()
                    
                    if target_tier_normalized:
                        target_lower = target_tier_normalized.lower()
                        plan_lower = plan_tier_normalized.lower()
                        
                        # Exact match (case-insensitive)
                        if plan_lower == target_lower:
                            matches_by_name = True
                            break
                        # Partial match (e.g., "Silver Premium" contains "Premium")
                        elif target_lower in plan_lower or plan_lower in target_lower:
                            matches_by_name = True
                            break
                
                matches_by_number = False
                if global_tier_numbers:
                    plan_tier_number = _get_plan_tier_number_for_local_network(
                        plan,
                        plan_local_network,
                        tier_mapping_service,
                        network_name_mapping
                    )
                    if plan_tier_number and plan_tier_number in global_tier_numbers:
                        matches_by_number = True
                
                if matches_by_name or matches_by_number:
                    filtered_plans.append(plan)
        
        if filtered_plans:
            all_plans = filtered_plans
            print(f"DEBUG: Local network filter - Filtered to plans matching tiers (names: {global_tier_names}, numbers: {global_tier_numbers}). Remaining: {len(all_plans)}/{original_count} plans")
        else:
            print(f"DEBUG: Local network filter - No plans found matching tiers (names: {global_tier_names}, numbers: {global_tier_numbers}). Showing all {original_count} plans (filter not applied).")
    
    if not all_plans:
        return PlanRecommendationsResponse(
            recommendations=[],
            total_recommendations=0
        )
    
    plan_ids = [plan.ID for plan in all_plans]
    plan_min_prices = _get_plan_min_prices(sql_server_db, plan_ids)
    plan_annual_limits = _get_plan_annual_limits(sql_server_db, plan_ids)
    
    print(f"DEBUG: Found {len(all_plans)} plans for network ID '{network_id}'" + (f" and product '{product_name}'" if product_id else "") + (f" with location filter '{location}'" if location else "") + (f" with local network filter '{global_tier_names}'" if global_tier_names else ""))
    
    # Step 2: Pre-cache plan details and product info (OPTIMIZATION: Bulk load instead of per-plan queries)
    # This avoids repeated database queries in the loop
    plan_cache = {}  # {plan_id: {"plan": plan_obj, "product": product_obj, "plan_name": name}}
    
    # Get unique product IDs and bulk load products
    product_ids = list(set([plan.HealthInsuranceProductID for plan in all_plans if hasattr(plan, 'HealthInsuranceProductID')]))
    products_dict = {}
    if product_ids:
        products = ProductService.get_all_products(sql_server_db, include_archived=False)
        products_dict = {p.ID: p for p in products if p.ID in product_ids}
    
    for plan in all_plans:
        plan_product = None
        if hasattr(plan, 'HealthInsuranceProductID'):
            plan_product = products_dict.get(plan.HealthInsuranceProductID)
        
        limit_info = plan_annual_limits.get(plan.ID)
        annual_limit_value = limit_info.get("value") if limit_info else None
        annual_limit_text = limit_info.get("text") if limit_info else None
        
        plan_cache[plan.ID] = {
            "plan": plan,
            "product": plan_product,
            "plan_name": plan.Name,
            "starting_price": plan_min_prices.get(plan.ID),
            "annual_limit": annual_limit_value,
            "annual_limit_text": annual_limit_text,
            "local_network": plan.NetworkName if hasattr(plan, 'NetworkName') else None,
        }
    
    # Step 3: Generate recommendations using LLM matching service
    # This will match TOB benefits (extracted with gender-awareness) against plan benefits
    from app.services.benefit_llm_matching_service import BenefitLLMMatchingService
    matching_service = BenefitLLMMatchingService()
    matching_threshold = getattr(settings, 'BENEFIT_MATCHING_THRESHOLD', 0.1)
    
    # OPTIMIZATION: Further reduce limit_plans for faster processing
    # Most relevant plans will be in top 8-10 anyway
    limit_plans_for_llm = 10 if product_id else 12  # Reduced for faster processing
    
    # Store similarity scores per plan per category
    plan_scores_by_category = {}  # {category: {plan_id: {score, reason}}}
    
    for category, benefits in benefits_by_category.items():
        category_inpatient = benefits["inpatient"]
        category_outpatient = benefits["outpatient"]
        
        if not category_inpatient and not category_outpatient:
            print(f"Warning: No benefits found for category '{category}', skipping matching")
            continue
        
        print(f"DEBUG: Processing category '{category}' with {len(category_inpatient)} inpatient and {len(category_outpatient)} outpatient benefits")
        
        # Get LLM-based recommendations for this category
        # This analyzes plans from the network and matches them against TOB benefits
        try:
            llm_recommendations = matching_service.match_and_recommend(
                sql_server_db=sql_server_db,
                user_inpatient_benefits=category_inpatient,
                user_outpatient_benefits=category_outpatient,
                network_id=network_id,
                limit_plans=limit_plans_for_llm  # OPTIMIZATION: Reduced from 100
            )
            
            print(f"DEBUG: LLM matching returned {len(llm_recommendations.get('recommendations', []))} recommendations for category '{category}'")
            
            # Filter recommendations based on location (exclude incompatible emirate-specific plans)
            filtered_recommendations = llm_recommendations.get("recommendations", [])
            if location:
                location_lower = location.lower().strip()
                original_rec_count = len(filtered_recommendations)
                
                if location_lower in ['dubai', 'dubai emirate']:
                    # Dubai users: Exclude DOH plans
                    filtered_recommendations = [
                        rec for rec in filtered_recommendations 
                        if 'doh' not in rec.get("plan_name", "").lower()
                    ]
                    print(f"DEBUG: Location filter (Dubai) applied to recommendations - Remaining: {len(filtered_recommendations)}/{original_rec_count} recommendations")
                elif location_lower in ['abu dhabi', 'abu dhabi emirate', 'abudhabi']:
                    # Abu Dhabi users: Exclude DHA plans
                    filtered_recommendations = [
                        rec for rec in filtered_recommendations 
                        if 'dha' not in rec.get("plan_name", "").lower()
                    ]
                    print(f"DEBUG: Location filter (Abu Dhabi) applied to recommendations - Remaining: {len(filtered_recommendations)}/{original_rec_count} recommendations")
            
            # Store scores for all plans returned by LLM matching (after location filtering)
            plan_scores_by_category[category] = {}
            for rec in filtered_recommendations:
                plan_id = rec.get("plan_id")
                match_score = rec.get("overall_match_score", 0.0) / 100.0  # Convert to 0-1 scale
                
                # Store score for plans analyzed by LLM (even if below threshold)
                plan_scores_by_category[category][plan_id] = {
                    "score": match_score,
                    "reason": rec.get("recommendation_reason", "")
                }
            
            print(f"DEBUG: Stored scores for {len(plan_scores_by_category[category])} plans in category '{category}'")
        except Exception as e:
            print(f"Warning: LLM matching failed for category '{category}': {e}")
            import traceback
            traceback.print_exc()
            plan_scores_by_category[category] = {}
    
    # Step 4: Build response with ALL plans, marking only the best match as AI recommended
    all_recommendations = []
    
    # Process each category
    for category in benefits_by_category.keys():
        category_scores = plan_scores_by_category.get(category, {})
        category_filter = category_tier_filters.get(category, {})
        category_filter_names = category_filter.get("names", []) or []
        category_filter_numbers = category_filter.get("numbers", []) or []
        
        # First, collect all plans with their scores for this category
        plans_with_scores = []
        for plan in all_plans:
            cached_plan = plan_cache.get(plan.ID)
            if cached_plan:
                plan_obj = cached_plan["plan"]
                plan_product = cached_plan["product"]
                plan_name = cached_plan["plan_name"]
                
                if plan_obj and plan_product:
                    # Double-check product filter
                    if product_id is not None and plan_product.ID != product_id:
                        continue
                    
                    # Double-check location filter (safety check)
                    if location:
                        location_lower = location.lower().strip()
                        plan_name_lower = plan_name.lower()
                        if location_lower in ['dubai', 'dubai emirate'] and 'doh' in plan_name_lower:
                            continue  # Skip DOH plans for Dubai users
                        elif location_lower in ['abu dhabi', 'abu dhabi emirate', 'abudhabi'] and 'dha' in plan_name_lower:
                            continue  # Skip DHA plans for Abu Dhabi users
                    
                    # Apply category-specific local network filter if provided
                    if category_filter_names or category_filter_numbers:
                        plan_local_network_value = cached_plan.get("local_network")
                        if not plan_local_network_value:
                            continue
                        
                        plan_lower = plan_local_network_value.lower()
                        matches_category_name = False
                        for target_tier in category_filter_names:
                            if not target_tier:
                                continue
                            target_lower = target_tier.lower()
                            if plan_lower == target_lower or target_lower in plan_lower or plan_lower in target_lower:
                                matches_category_name = True
                                break
                        
                        matches_category_number = False
                        if category_filter_numbers:
                            plan_tier_number = _get_plan_tier_number_for_local_network(
                                plan_obj,
                                plan_local_network_value,
                                tier_mapping_service,
                                network_name_mapping
                            )
                            if plan_tier_number and plan_tier_number in category_filter_numbers:
                                matches_category_number = True
                        
                        if not (matches_category_name or matches_category_number):
                            continue
                    
                    # Get score for this plan in this category (0.0 if not found)
                    score_data = category_scores.get(plan.ID, {"score": 0.0, "reason": None})
                    similarity_score = score_data["score"]
                    recommendation_reason = score_data["reason"]
                    
                    # Apply network matching priority boost
                    network_boost = 0.0
                    category_network_info = network_info_by_category.get(category, {})
                    if category_network_info.get("mapped_network") and category_network_info.get("mapped_tier"):
                        network_boost = network_mapper.get_priority_boost(
                            plan_network_id=plan_obj.HealthInsurancePlanNetworkID if hasattr(plan_obj, 'HealthInsurancePlanNetworkID') else network_id,
                            plan_local_network=cached_plan.get("local_network"),
                            target_network=category_network_info["mapped_network"],
                            target_tier=category_network_info["mapped_tier"]
                        )
                        
                        if network_boost > 0:
                            print(f"DEBUG: Plan {plan.ID} ({cached_plan.get('local_network')}) - Network boost: {network_boost:.2f} for target {category_network_info['mapped_network']} {category_network_info['mapped_tier']}")
                    
                    # Combine similarity score with network boost (network boost adds to score)
                    final_score = similarity_score + network_boost
                    
                    plans_with_scores.append({
                        "plan_id": plan.ID,
                        "plan_name": plan_name,
                        "similarity_score": final_score,  # Use final score with network boost
                        "base_similarity_score": similarity_score,  # Keep original score for reference
                        "network_boost": network_boost,
                        "recommendation_reason": recommendation_reason,
                        "product_id": plan_product.ID,
                        "product_name": plan_product.Name,
                        "starting_price": cached_plan.get("starting_price"),
                        "annual_limit": cached_plan.get("annual_limit"),
                        "annual_limit_text": cached_plan.get("annual_limit_text"),
                        "local_network": cached_plan.get("local_network"),
                    })
        
        # Find the best plan: prioritize similarity score (with network boost), then annual limit (higher is better), then lower price
        if plans_with_scores:
            highest_score = max(p["similarity_score"] for p in plans_with_scores)
            
            # Find all plans with the highest score
            top_scoring_plans = [
                p for p in plans_with_scores 
                if p["similarity_score"] == highest_score
            ]
            
            # Among top-scoring plans, prioritize:
            # 1. Plans with network boost (network matching priority)
            # 2. Higher annual limit (better coverage)
            # 3. Lower starting price (better value)
            best_plan = max(
                top_scoring_plans,
                key=lambda p: (
                    p.get("network_boost") or 0,  # Network boost is highest priority
                    p.get("annual_limit") or 0,  # Higher annual limit is better
                    -(p.get("starting_price") or float('inf'))  # Lower price is better (negative for descending)
                )
            )
            best_plan_id = best_plan["plan_id"]
            
            print(f"DEBUG: Category '{category}' - Best plan ID: {best_plan_id}, Best score: {highest_score} (base: {best_plan.get('base_similarity_score', 0):.2f}, network boost: {best_plan.get('network_boost', 0):.2f}), Annual limit: {best_plan.get('annual_limit')}, Price: {best_plan.get('starting_price')}")
            
            # Build recommendations, marking only the best plan as AI recommended
            for plan_data in plans_with_scores:
                is_ai_recommended = (plan_data["plan_id"] == best_plan_id and highest_score > 0.0)
                
                # Store final score for sorting, but display base score
                # The final_score (with network boost) is stored in similarity_score field for sorting
                # We'll use base_similarity_score for display in response
                all_recommendations.append({
                    "plan_id": plan_data["plan_id"],
                    "plan_name": plan_data["plan_name"],
                    "category": category,
                    "similarity_score": plan_data.get("base_similarity_score", plan_data["similarity_score"]),  # Base score for display
                    "final_score": plan_data["similarity_score"],  # Final score with network boost for sorting
                    "recommendation_reason": plan_data["recommendation_reason"],
                    "product_id": plan_data["product_id"],
                    "product_name": plan_data["product_name"],
                    "starting_price": plan_data.get("starting_price"),
                    "annual_limit": plan_data.get("annual_limit"),
                    "annual_limit_text": plan_data.get("annual_limit_text"),
                    "is_ai_recommended": is_ai_recommended,
                    "local_network": plan_data.get("local_network")
                })
    
    # Sort by similarity score (descending) within each category
    # Group by category first, then sort within each group
    recommendations_by_category = {}
    for rec in all_recommendations:
        category = rec["category"]
        if category not in recommendations_by_category:
            recommendations_by_category[category] = []
        recommendations_by_category[category].append(rec)
    
    # Sort each category's recommendations by: final_score (with network boost) (desc), annual_limit (desc), price (asc)
    sorted_recommendations = []
    for category in sorted(recommendations_by_category.keys()):
        category_recs = recommendations_by_category[category]
        # Sort by final_score (with network boost), annual_limit (desc), price (asc)
        category_recs.sort(
            key=lambda x: (
                x["final_score"],  # Use final score with network boost for sorting
                x.get("annual_limit") or 0,  # Higher annual limit is better
                -(x.get("starting_price") or float('inf'))  # Lower price is better (negative for descending)
            ),
            reverse=True
        )
        # Convert to response objects
        for rec_dict in category_recs:
            sorted_recommendations.append(PlanRecommendationByCategoryResponse(
                plan_id=rec_dict["plan_id"],
                plan_name=rec_dict["plan_name"],
                category=rec_dict["category"],
                similarity_score=rec_dict["similarity_score"],  # Base score for display
                recommendation_reason=rec_dict["recommendation_reason"],
                product_id=rec_dict["product_id"],
                product_name=rec_dict["product_name"],
                starting_price=rec_dict.get("starting_price"),
                annual_limit=rec_dict.get("annual_limit"),
                annual_limit_text=rec_dict.get("annual_limit_text"),
                is_ai_recommended=rec_dict["is_ai_recommended"],
                local_network=rec_dict.get("local_network")
            ))
    
    return PlanRecommendationsResponse(
        recommendations=sorted_recommendations,
        total_recommendations=len(sorted_recommendations)
    )


@router.post("/plans/recommend-by-target-group", response_model=PlanRecommendationsResponse)
async def recommend_plans_by_target_group(
    request: ExternalPlanRequest,
    db: Session = Depends(get_db),
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Recommend plans by calling external target-group API and filtering plans by local network tiers.
    
    Supports per-category parameters:
    - claim_handler_id (can be different per category)
    - product_id (can be different per category)
    - target_group_category (can be different per category)
    - local_network (required per category)
    - location (can be different per category)
    
    Request body can include:
    - Top-level defaults: claim_handler_id, product_id, target_group_category, location
    - category_local_networks: Dict mapping category to CategoryNetworkInfo with category-specific overrides
    """
    # Determine categories: from explicit categories or from category_local_networks keys
    if request.categories:
        # Normalize categories to a list
        if isinstance(request.categories, str):
            categories_list = [request.categories]
        else:
            categories_list = request.categories
    elif request.category_local_networks:
        # Derive categories from category_local_networks keys
        categories_list = list(request.category_local_networks.keys())
    else:
        raise HTTPException(
            status_code=400,
            detail="Either 'categories' or 'category_local_networks' must be provided."
        )
    
    if not categories_list:
        raise HTTPException(
            status_code=400,
            detail="At least one category must be provided."
        )
    
    # Build category-specific parameter mappings
    category_params: Dict[str, Dict[str, Any]] = {}
    
    for category in categories_list:
        category_param = {
            "local_network": None,
            "location": request.location,
            "claim_handler_id": request.claim_handler_id or 1,
            "product_id": request.product_id,
            "target_group_category": request.target_group_category
        }
        
        # Extract category-specific parameters from category_local_networks
        if request.category_local_networks and category in request.category_local_networks:
            category_value = request.category_local_networks[category]
            
            # Check if it's the new format (CategoryNetworkInfo object) or old format (string/dict)
            if isinstance(category_value, CategoryNetworkInfo):
                # New format: CategoryNetworkInfo object
                category_param["local_network"] = category_value.local_network
                category_param["location"] = category_value.location or request.location
                category_param["claim_handler_id"] = category_value.claim_handler_id or category_param["claim_handler_id"]
                category_param["product_id"] = category_value.product_id or category_param["product_id"]
                category_param["target_group_category"] = category_value.target_group_category or category_param["target_group_category"]
            elif isinstance(category_value, dict):
                # New format: dict with {"local_network": "...", "location": "...", "claim_handler_id": ..., etc.}
                category_param["local_network"] = category_value.get("local_network", "")
                category_param["location"] = category_value.get("location", request.location)
                category_param["claim_handler_id"] = category_value.get("claim_handler_id") or category_param["claim_handler_id"]
                category_param["product_id"] = category_value.get("product_id") or category_param["product_id"]
                category_param["target_group_category"] = category_value.get("target_group_category") or category_param["target_group_category"]
            else:
                # Old format: just a string (local_network only)
                category_param["local_network"] = str(category_value)
        elif request.local_network:
            # Use default local_network
            category_param["local_network"] = request.local_network
        else:
            raise HTTPException(
                status_code=400,
                detail=f"No local network specified for category '{category}'. Provide either 'local_network' (default) or 'category_local_networks' with this category."
            )
        
        # Validate required fields
        if not category_param["local_network"]:
            raise HTTPException(
                status_code=400,
                detail=f"Local network is required for category '{category}'."
            )
        if not category_param["product_id"]:
            raise HTTPException(
                status_code=400,
                detail=f"Product ID is required for category '{category}'. Provide either top-level 'product_id' or category-specific 'product_id' in category_local_networks."
            )
        if not category_param["target_group_category"]:
            raise HTTPException(
                status_code=400,
                detail=f"Target group category is required for category '{category}'. Provide either top-level 'target_group_category' or category-specific 'target_group_category' in category_local_networks."
            )
        
        category_params[category] = category_param
    
    tier_mapping_service = NetworkTierMappingService()
    network_mapping_service = NetworkMappingService()
    recommendations: List[PlanRecommendationByCategoryResponse] = []
    
    # Process each category separately
    for category, params in category_params.items():
        category_claim_handler_id = params["claim_handler_id"]
        category_product_id = params["product_id"]
        category_target_group_category = params["target_group_category"]
        category_local_network = params["local_network"]
        category_location = params["location"]
        
        # Validate and get claim handler name
        claim_handler_name = _network_id_to_name(category_claim_handler_id, sql_server_db)
        if not claim_handler_name:
            # If invalid, try to get network ID 1 from database
            network_1 = sql_server_db.query(HealthInsurancePlanNetwork).filter(
                HealthInsurancePlanNetwork.ID == 1,
                HealthInsurancePlanNetwork.IsArchived == False
            ).first()
            if network_1:
                category_claim_handler_id = 1
                claim_handler_name = network_1.Name.upper() if network_1.Name else "MEDNET"
            else:
                category_claim_handler_id = 1
                claim_handler_name = "MEDNET"
                print(f"DEBUG: Invalid claim_handler_id for category '{category}', defaulting to claim handler ID 1 ({claim_handler_name})")
        
        # Validate product
        product_obj = ProductService.get_product_by_id(sql_server_db, category_product_id)
        if not product_obj:
            raise HTTPException(
                status_code=404,
                detail=f"Product with ID '{category_product_id}' not found for category '{category}'."
            )
        product_name = product_obj.Name
        
        # Call external API for this category
        print(f"DEBUG: Category '{category}' - Calling external API with claim_handler_id={category_claim_handler_id}, product_id={category_product_id}")
        external_response = await _call_external_plan_api(
            claim_handler_id=category_claim_handler_id,
            product_id=category_product_id
        )
        
        # Extract items from external API response
        external_items = _get_external_api_items(external_response)
        print(f"DEBUG: Category '{category}' - Extracted {len(external_items) if external_items else 0} items from external API")
        
        # Check if response structure is correct but items is empty
        if isinstance(external_response, dict) and "data" in external_response:
            data = external_response.get("data")
            if isinstance(data, dict) and "items" in data:
                raw_items = data.get("items", [])
                items_count = len(external_items) if external_items else 0
                raw_items_count = len(raw_items) if isinstance(raw_items, list) else 0
                
                # If extraction failed but raw items exist, use raw items
                if items_count == 0 and raw_items_count > 0:
                    print(f"DEBUG: Category '{category}' - Extraction failed, using raw items array directly")
                    external_items = raw_items
                    items_count = raw_items_count
                
                if items_count == 0:
                    print(f"Warning: Category '{category}' - No plans found in external API for product ID '{category_product_id}' and claim handler ID '{category_claim_handler_id}'.")
                    continue
        
        if not external_items:
            print(f"Warning: Category '{category}' - External API returned no items. Skipping category.")
            continue
        
        # Derive tier filters from local network using product-specific mapping
        filters = _derive_tier_filters(
            category_local_network, 
            claim_handler_name, 
            tier_mapping_service,
            product_name=product_name,
            network_mapping_service=network_mapping_service
        )
        print(f"DEBUG: Category '{category}' - Local network '{category_local_network}' - Location '{category_location}' -> Tier filters: {filters}")
        
        # Get mapped tier names and numbers for filtering
        mapped_tier_names = filters["names"]
        mapped_tier_numbers = filters["numbers"]
        
        if not mapped_tier_names and category_local_network:
            # Fallback: try to find matching tier names
            mapped_tier_names = tier_mapping_service.find_matching_tier_names(
                category_local_network, 
                claim_handler_name
            )
        
        # Filter external API items based on all criteria (using category-specific parameters)
        filtered_items = _filter_external_api_items(
            items=external_items,
            target_group_category=category_target_group_category,
            location=category_location,
            mapped_network_tier_names=mapped_tier_names,
            mapped_network_tier_numbers=mapped_tier_numbers,
            claim_handler_id=category_claim_handler_id,
            product_id=category_product_id
        )
        
        if not filtered_items:
            # If no items match, try without network tier filter as fallback
            filtered_items = _filter_external_api_items(
                items=external_items,
                target_group_category=category_target_group_category,
                location=category_location,
                mapped_network_tier_names=[],
                mapped_network_tier_numbers=[],
                claim_handler_id=category_claim_handler_id,
                product_id=category_product_id
            )
        
        if not filtered_items:
            print(f"Warning: No plans found for category '{category}' with local network '{category_local_network}'.")
            continue
        
        # Sort filtered items: prefer higher planCategoryID, then by name
        filtered_items.sort(
            key=lambda x: (
                x.get("planCategoryID", 0) or 0,
                x.get("name", "")
            ),
            reverse=True
        )
        
        # Get the best matching item
        best_item = filtered_items[0]
        
        # Try to get plan details from our database if plan ID exists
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
        
        recommendation_reason = (
            f"Matched target group category '{category_target_group_category}'"
            + (f" and local network '{category_local_network}'" if category_local_network else "")
            + (f" in {category_location}" if category_location else "")
            + "."
        )
        
        recommendations.append(PlanRecommendationByCategoryResponse(
            plan_id=plan_id or 0,
            plan_name=plan_name,
            category=category,
            similarity_score=1.0,
            recommendation_reason=recommendation_reason,
            product_id=category_product_id,
            product_name=product_name,
            starting_price=starting_price,
            annual_limit=annual_limit,
            annual_limit_text=annual_limit_text,
            is_ai_recommended=True,
            local_network=network_name
        ))
    
    if not recommendations:
        raise HTTPException(
            status_code=404,
            detail=f"No plans found for any category."
        )
    
    return PlanRecommendationsResponse(
        recommendations=recommendations,
        total_recommendations=len(recommendations)
    )


@router.post("/target-premium", response_model=TargetPremiumResponse, tags=["premium"])
async def calculate_target_premium(
    request: TargetPremiumRequest,
    sql_server_db: Session = Depends(get_sql_server_db)
):
    """
    Calculate target premium for a group of members based on their demographics.
    
    Supports per-category product_id and plan_id:
    - If category_plans is provided, members must have a category field
    - Each category can have its own product_id and plan_id
    - premium_frequency is the same for all categories
    
    **Process:**
    1. For each member, calculates age from DOB
    2. Maps age to AgeGroupID based on plan's age group mapping
    3. Queries HealthInsurancePlanPrice table for premium based on:
       - Plan ID (category-specific or default)
       - AgeGroupID
       - Gender (1=Male, 2=Female)
       - Marital Status (0, 1, 2)
    4. Sums all member premiums to get total premium
    5. Applies frequency multiplier if needed (annual/monthly/quarterly)
    
    **Returns:**
    - Total premium for all members
    - Per-member premium breakdown (with category info)
    - Per-category premium summaries (if category_plans provided)
    - Average premium per member
    """
    from datetime import datetime
    from app.models.product import (
        HealthInsurancePlan,
        HealthInsurancePlanPrice,
        HealthInsuranceProduct
    )
    from sqlalchemy import and_, or_
    from collections import defaultdict
    from app.schemas.product import CategoryPremiumSummary, MemberPremiumRequest
    
    # Validate request
    if request.category_plans:
        # If category_plans is provided, all members must have a category
        for idx, member in enumerate(request.members):
            if not member.category:
                raise HTTPException(
                    status_code=400,
                    detail=f"Member at index {idx} must have a 'category' field when 'category_plans' is provided."
                )
        # Validate all categories in members exist in category_plans
        member_categories = {m.category for m in request.members if m.category}
        plan_categories = set(request.category_plans.keys())
        missing_categories = member_categories - plan_categories
        if missing_categories:
            raise HTTPException(
                status_code=400,
                detail=f"Categories {missing_categories} found in members but not defined in category_plans."
            )
    elif not request.product_id:
        raise HTTPException(
            status_code=400,
            detail="Either 'product_id' (for all members) or 'category_plans' (for per-category plans) must be provided."
        )
    
    # Helper function to calculate age from DOB
    def calculate_age(dob: str) -> int:
        """Calculate age from date of birth"""
        birth_date = datetime.strptime(dob, "%Y-%m-%d")
        today = datetime.now()
        age = today.year - birth_date.year
        if today.month < birth_date.month or (today.month == birth_date.month and today.day < birth_date.day):
            age -= 1
        return age
    
    # Helper function to map age to AgeGroupID based on plan's age group mapping
    def get_age_group_id(age: int, plan_age_group_ids: dict, gender: int) -> tuple[int, str]:
        """
        Map age to AgeGroupID based on plan's available age groups
        
        Args:
            age: Member's age
            plan_age_group_ids: Dictionary mapping age ranges to AgeGroupID for this plan
            gender: Gender (1=Male, 2=Female) - affects which age group IDs to use
        
        Returns:
            Tuple of (AgeGroupID, age_group_name)
        """
        # Filter age groups by gender (males use lower IDs, females use higher IDs in this plan)
        # For plan 498: Males use 205-214, Females use 215-224
        gender_offset = 0 if gender == 1 else 10  # Female offset for this plan
        
        # Find matching age range
        for age_range, base_age_group_id in plan_age_group_ids.items():
            age_low, age_high = age_range
            if age_low <= age <= age_high:
                age_group_id = base_age_group_id + gender_offset
                return (age_group_id, f"{age_low}-{age_high}")
        
        # Fallback: use closest match
        if age <= 17:
            return (205 + gender_offset, "0-17")
        elif age <= 25:
            return (206 + gender_offset, "18-25")
        elif age <= 30:
            return (207 + gender_offset, "26-30")
        elif age <= 35:
            return (208 + gender_offset, "31-35")
        elif age <= 40:
            return (209 + gender_offset, "36-40")
        elif age <= 45:
            return (210 + gender_offset, "41-45")
        elif age <= 50:
            return (211 + gender_offset, "46-50")
        elif age <= 60:
            return (212 + gender_offset, "51-60")
        elif age <= 65:
            return (213 + gender_offset, "61-65")
        else:
            return (214 + gender_offset, "66-90")
    
    # Helper function to process members for a specific category
    def process_category_members(
        category: Optional[str],
        category_members: List[tuple[int, MemberPremiumRequest]],
        product_id: int,
        plan_id: Optional[int],
        age_group_mapping: dict
    ) -> tuple[List[MemberPremiumResponse], float, float]:
        """Process members for a specific category and return premiums"""
        # Get product
        product = sql_server_db.query(HealthInsuranceProduct).filter(
            HealthInsuranceProduct.ID == product_id,
            HealthInsuranceProduct.IsArchived == False
        ).first()
        
        if not product:
            raise HTTPException(
                status_code=404,
                detail=f"Product with ID {product_id} not found" + (f" for category {category}" if category else "")
            )
        
        # Get plan
        if plan_id:
            # First check if plan exists at all
            plan_exists = sql_server_db.query(HealthInsurancePlan).filter(
                HealthInsurancePlan.ID == plan_id
            ).first()
            
            if not plan_exists:
                raise HTTPException(
                    status_code=404,
                    detail=f"Plan with ID {plan_id} does not exist" + (f" in category {category}" if category else "")
                )
            
            # Check if plan belongs to the product
            plan = sql_server_db.query(HealthInsurancePlan).filter(
                HealthInsurancePlan.ID == plan_id,
                HealthInsurancePlan.HealthInsuranceProductID == product_id,
                HealthInsurancePlan.IsArchived == False
            ).first()
            
            if not plan:
                # Get plan's actual product ID for better error message
                actual_product_id = plan_exists.HealthInsuranceProductID if plan_exists else None
                is_archived = plan_exists.IsArchived if plan_exists else None
                
                error_msg = f"Plan with ID {plan_id} not found for product {product_id}"
                if actual_product_id and actual_product_id != product_id:
                    error_msg += f". Plan {plan_id} belongs to product {actual_product_id}, not {product_id}"
                if is_archived:
                    error_msg += f". Plan {plan_id} is archived"
                
                if category:
                    error_msg += f" in category {category}"
                
                raise HTTPException(
                    status_code=404,
                    detail=error_msg
                )
        else:
            # Use first available plan for the product
            plan = sql_server_db.query(HealthInsurancePlan).filter(
                HealthInsurancePlan.HealthInsuranceProductID == product_id,
                HealthInsurancePlan.IsArchived == False
            ).first()
            
            if not plan:
                raise HTTPException(
                    status_code=404,
                    detail=f"No plans found for product {product_id}" + (f" in category {category}" if category else "")
                )
            
            plan_id_final = plan.ID
        
        # Calculate demographics for category members
        member_demographics = []
        for original_index, member in category_members:
            age = calculate_age(member.dob)
            age_group_id, age_group_name = get_age_group_id(age, age_group_mapping, member.gender)
            
            member_demographics.append({
                'index': original_index,
                'category': category,
                'dob': member.dob,
                'age': age,
                'age_group_id': age_group_id,
                'age_group_name': age_group_name,
                'gender': member.gender,
                'gender_name': 'Male' if member.gender == 1 else 'Female',
                'marital_status': member.marital_status,
                'product_id': product_id,
                'plan_id': plan_id_final
            })
        
        # Build query conditions for category members
        conditions = []
        for demo in member_demographics:
            conditions.append(
                and_(
                    HealthInsurancePlanPrice.AgeGroupID == demo['age_group_id'],
                    HealthInsurancePlanPrice.Gender == demo['gender'],
                    HealthInsurancePlanPrice.MaritalStatus == demo['marital_status']
                )
            )
        
        # Get all premiums in one query (optimized)
        prices = sql_server_db.query(HealthInsurancePlanPrice).filter(
            HealthInsurancePlanPrice.HealthInsurancePlanID == plan_id_final,
            HealthInsurancePlanPrice.IsArchived == False,
            or_(*conditions) if conditions else False
        ).all()
        
        # Create a lookup dictionary for faster access
        price_lookup = {}
        for price in prices:
            key = (price.AgeGroupID, price.Gender, price.MaritalStatus)
            price_lookup[key] = price
        
        # Match premiums to members and calculate totals
        category_total_premium = 0.0
        category_total_net_premium = 0.0
        category_member_premiums = []
        
        for demo in member_demographics:
            key = (demo['age_group_id'], demo['gender'], demo['marital_status'])
            price = price_lookup.get(key)
            
            if price:
                premium = float(price.Amount)
                net_premium = float(price.NetAmount) if price.NetAmount else None
                
                category_total_premium += premium
                if net_premium:
                    category_total_net_premium += net_premium
                
                category_member_premiums.append(MemberPremiumResponse(
                    member_index=demo['index'],
                    category=demo['category'],
                    dob=demo['dob'],
                    age=demo['age'],
                    age_group_id=demo['age_group_id'],
                    age_group_name=demo['age_group_name'],
                    gender=demo['gender'],
                    gender_name=demo['gender_name'],
                    marital_status=demo['marital_status'],
                    premium=premium,
                    net_premium=net_premium,
                    product_id=demo['product_id'],
                    plan_id=demo['plan_id']
                ))
            else:
                # Premium not found for this demographic combination
                category_member_premiums.append(MemberPremiumResponse(
                    member_index=demo['index'],
                    category=demo['category'],
                    dob=demo['dob'],
                    age=demo['age'],
                    age_group_id=demo['age_group_id'],
                    age_group_name=demo['age_group_name'],
                    gender=demo['gender'],
                    gender_name=demo['gender_name'],
                    marital_status=demo['marital_status'],
                    premium=0.0,
                    net_premium=None,
                    product_id=demo['product_id'],
                    plan_id=demo['plan_id']
                ))
        
        return category_member_premiums, category_total_premium, category_total_net_premium, product, plan
    
    # Build age group mapping (same for all plans)
    age_group_mapping = {
        (0, 17): 205,
        (18, 25): 206,
        (26, 30): 207,
        (31, 35): 208,
        (36, 40): 209,
        (41, 45): 210,
        (46, 50): 211,
        (51, 60): 212,
        (61, 65): 213,
        (66, 90): 214
    }
    
    # Group members by category
    if request.category_plans:
        # Group by category
        members_by_category = defaultdict(list)
        for idx, member in enumerate(request.members):
            members_by_category[member.category].append((idx, member))
        
        # Process each category separately
        all_member_premiums = []
        category_summaries = []
        total_premium = 0.0
        total_net_premium = 0.0
        
        for category, category_plan_info in request.category_plans.items():
            category_members = members_by_category.get(category, [])
            if not category_members:
                continue  # Skip if no members for this category
            
            category_member_premiums, cat_total, cat_net_total, product, plan = process_category_members(
                category=category,
                category_members=category_members,
                product_id=category_plan_info.product_id,
                plan_id=category_plan_info.plan_id,
                age_group_mapping=age_group_mapping
            )
            
            all_member_premiums.extend(category_member_premiums)
            total_premium += cat_total
            total_net_premium += cat_net_total if cat_net_total else 0.0
            
            # Create category summary
            num_cat_members = len(category_members)
            cat_avg_premium = cat_total / num_cat_members if num_cat_members > 0 else 0.0
            cat_avg_net_premium = cat_net_total / num_cat_members if cat_net_total and num_cat_members > 0 else None
            
            category_summaries.append(CategoryPremiumSummary(
                category=category,
                product_id=category_plan_info.product_id,
                product_name=product.Name,
                plan_id=plan.ID,
                plan_name=plan.Name,
                total_members=num_cat_members,
                total_premium=cat_total,
                total_net_premium=cat_net_total if cat_net_total > 0 else None,
                average_premium_per_member=cat_avg_premium,
                average_net_premium_per_member=cat_avg_net_premium
            ))
        
        # Sort member premiums by original index
        all_member_premiums.sort(key=lambda x: x.member_index)
        
        # Use first category's product/plan as default (for backward compatibility)
        default_product_id = None
        default_product_name = None
        default_plan_id = None
        default_plan_name = None
        if category_summaries:
            default_product_id = category_summaries[0].product_id
            default_product_name = category_summaries[0].product_name
            default_plan_id = category_summaries[0].plan_id
            default_plan_name = category_summaries[0].plan_name
    else:
        # Single product/plan for all members
        all_member_premiums, total_premium, total_net_premium, product, plan = process_category_members(
            category=None,
            category_members=[(idx, member) for idx, member in enumerate(request.members)],
            product_id=request.product_id,
            plan_id=request.plan_id,
            age_group_mapping=age_group_mapping
        )
        
        default_product_id = request.product_id
        default_product_name = product.Name
        default_plan_id = plan.ID
        default_plan_name = plan.Name
        category_summaries = None
    
    # Apply frequency multiplier
    frequency_multiplier = 1.0
    if request.premium_frequency == "monthly":
        frequency_multiplier = 1.0 / 12.0
    elif request.premium_frequency == "quarterly":
        frequency_multiplier = 1.0 / 4.0
    
    # Apply frequency multiplier to individual member premiums
    for member_premium in all_member_premiums:
        member_premium.premium = round(member_premium.premium * frequency_multiplier, 2)
        if member_premium.net_premium is not None:
            member_premium.net_premium = round(member_premium.net_premium * frequency_multiplier, 2)
    
    total_premium_adjusted = total_premium * frequency_multiplier
    total_net_premium_adjusted = total_net_premium * frequency_multiplier if total_net_premium > 0 else None
    
    # Apply frequency multiplier to category summaries
    if category_summaries:
        for cat_summary in category_summaries:
            cat_summary.total_premium = round(cat_summary.total_premium * frequency_multiplier, 2)
            if cat_summary.total_net_premium:
                cat_summary.total_net_premium = round(cat_summary.total_net_premium * frequency_multiplier, 2)
            cat_summary.average_premium_per_member = round(cat_summary.average_premium_per_member * frequency_multiplier, 2)
            if cat_summary.average_net_premium_per_member:
                cat_summary.average_net_premium_per_member = round(cat_summary.average_net_premium_per_member * frequency_multiplier, 2)
    
    # Calculate averages
    num_members = len(request.members)
    avg_premium = total_premium_adjusted / num_members if num_members > 0 else 0.0
    avg_net_premium = total_net_premium_adjusted / num_members if total_net_premium_adjusted and num_members > 0 else None
    
    return TargetPremiumResponse(
        product_id=default_product_id,
        product_name=default_product_name,
        plan_id=default_plan_id,
        plan_name=default_plan_name,
        total_members=num_members,
        premium_frequency=request.premium_frequency,
        total_premium=round(total_premium_adjusted, 2),
        total_net_premium=round(total_net_premium_adjusted, 2) if total_net_premium_adjusted else None,
        average_premium_per_member=round(avg_premium, 2),
        average_net_premium_per_member=round(avg_net_premium, 2) if avg_net_premium else None,
        member_premiums=all_member_premiums,
        category_summaries=category_summaries
    )


# Helper function to convert annual limit text to numeric value
def _convert_annual_limit_to_numeric(annual_limit_text: Optional[str]) -> Optional[str]:
    """
    Convert text representations of annual limits to numeric values with comma formatting.
    Preserves any currency prefix if present.
    Examples: "AED 1 Million" -> "AED 1,000,000", "USD 5 Lakh" -> "USD 500,000", "EUR 1M" -> "EUR 1,000,000"
    
    Returns the numeric value as a formatted string with commas, or the original text if conversion fails.
    """
    if not annual_limit_text:
        return annual_limit_text
    
    text = str(annual_limit_text).strip()
    
    # Extract currency prefix (everything before the first digit)
    currency_prefix = ""
    text_to_parse = text
    
    # Find where the first digit appears
    import re as re_module
    match_digits = re_module.search(r'\d', text)
    if match_digits:
        digit_index = match_digits.start()
        currency_prefix = text[:digit_index].strip()
        text_to_parse = text[digit_index:]
    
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
    match = re.match(r'([0-9.,]+)\s*([A-Z\s]+)?', text_to_parse.upper())
    if match:
        number_str = match.group(1).replace(',', '')  # Remove commas
        multiplier_str = match.group(2).strip() if match.group(2) else None
        
        try:
            base_number = float(number_str)
            
            # If there's a multiplier, apply it
            # Use word boundaries for short keys (L, M, K, B) to avoid false matches:
            # e.g. "Per Person Per Policy Year" must NOT match "L" (in Policy) or "M" (in -)
            if multiplier_str:
                for key, multiplier_value in multipliers.items():
                    if len(key) == 1:
                        if re.search(r'\b' + re.escape(key) + r'\b', multiplier_str, re.IGNORECASE):
                            result = int(base_number * multiplier_value)
                            return f"{currency_prefix} {result:,}".strip()
                    elif key in multiplier_str.upper():
                        result = int(base_number * multiplier_value)
                        return f"{currency_prefix} {result:,}".strip()
            
            # If no multiplier found but number is already formatted with commas, return as is
            if base_number > 0:
                return f"{currency_prefix} {int(base_number):,}".strip()  # Format with commas and preserve currency
        except ValueError:
            pass
    
    # If conversion fails, return original text
    return annual_limit_text


# Schema for TOB benefit extraction endpoint
class BenefitPointersResponse(BaseModel):
    """Response model for extracted benefit pointers with exact key names"""
    model_config = {
        "populate_by_name": True,
        "json_schema_extra": {
            "example": {
                "Annual Limit": "AED 500,000",
                "Network": "MEDNET",
                "Area of Coverage": "Worldwide"
            }
        }
    }
    
    # Internal field names (snake_case) with serialization aliases for display names
    annual_limit: Optional[str] = Field(None, serialization_alias="Annual Limit")
    network: Optional[str] = Field(None, serialization_alias="Network")
    area_of_coverage: Optional[str] = Field(None, serialization_alias="Area of Coverage")
    deductible_excess_on_consultation: Optional[str] = Field(None, serialization_alias="Deductible / Excess on Consultation")
    co_payment_on_out_patient: Optional[str] = Field(None, serialization_alias="Co-Payment on Out Patient")
    co_payment_on_pharmacy: Optional[str] = Field(None, serialization_alias="Co-Payment on Pharmacy")
    pharmaceuticals_drugs_sublimit: Optional[str] = Field(None, serialization_alias="Pharmaceuticals/Drugs Sublimit")
    hospital_accommodation: Optional[str] = Field(None, serialization_alias="Hospital Accommodation")
    hospital_charges: Optional[str] = Field(None, serialization_alias="Hospital Charges")
    health_check: Optional[str] = Field(None, serialization_alias="Health Check")
    health_check_co_payment: Optional[str] = Field(None, serialization_alias="Health Check - Co-Payment")
    dental: Optional[str] = Field(None, serialization_alias="Dental")
    dental_co_payment: Optional[str] = Field(None, serialization_alias="Dental - Co-Payment")
    dental_major: Optional[str] = Field(None, serialization_alias="Dental - Major")
    alternative_medicine: Optional[str] = Field(None, serialization_alias="Alternative Medicine")
    alternative_medicine_co_payment: Optional[str] = Field(None, serialization_alias="Alternative Medicine - Co-Payment")
    maternity_limit: Optional[str] = Field(None, serialization_alias="Maternity Limit")
    maternity_co_pay_op: Optional[str] = Field(None, serialization_alias="Maternity Co-Pay OP")
    maternity_co_pay_ip: Optional[str] = Field(None, serialization_alias="Maternity Co-Pay IP")
    psychiatry: Optional[str] = Field(None, serialization_alias="Psychiatry")
    psychiatry_co_payment: Optional[str] = Field(None, serialization_alias="Psychiatry - Co-Payment")
    optical: Optional[str] = Field(None, serialization_alias="Optical")
    optical_lenses: Optional[str] = Field(None, serialization_alias="Optical - Lenses")
    optical_frames_contact_lenses: Optional[str] = Field(None, serialization_alias="Optical - Frames & Contact Lenses")
    optical_co_payment: Optional[str] = Field(None, serialization_alias="Optical - Co-Payment")
    outpatient_physiotherapy: Optional[str] = Field(None, serialization_alias="Outpatient Physiotherapy")
    pre_existing_and_chronic_conditions: Optional[str] = Field(None, serialization_alias="Pre-existing and Chronic Conditions")
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BenefitPointersResponse":
        """Create BenefitPointersResponse from dictionary with snake_case keys"""
        return cls(**data)


class TOBBenefitExtractionItem(BaseModel):
    """Single TOB file with extracted benefit pointers"""
    filename: str
    category: str
    benefit_pointers: BenefitPointersResponse


class TOBBenefitExtractionResponse(BaseModel):
    """Response model for TOB benefit extraction endpoint"""
    current_tobs: List[TOBBenefitExtractionItem]
    other_tobs: List[TOBBenefitExtractionItem]


class TOBFileWithCategory(BaseModel):
    """TOB file data with category"""
    path: Optional[str] = None  # filename
    preview: Optional[str] = None  # base64 data URL
    base64_data: Optional[str] = None  # direct base64 data
    category: str  # Category: A, B, C, etc.
    gender: Optional[str] = "male"  # Gender: 'male' or 'female'
    location: Optional[str] = None  # Location: 'Abu Dhabi' for DOH, other locations for DHA (for GIG PDFs)


class ExtractTOBBenefitsRequest(BaseModel):
    """Request model for TOB benefit extraction - supports both old and new formats"""
    # New format: tobFiles with arrays
    tobFiles: Optional[Dict[str, List[TOBFileWithCategory]]] = None
    # Old format: direct arrays (for backward compatibility)
    currentTobs: Optional[List[TOBFileData]] = None
    otherTobs: Optional[List[TOBFileData]] = None


@router.post("/tobs/extract-benefits", response_model=TOBBenefitExtractionResponse)
async def extract_tob_benefits(
    request: Request,
    insurer: Optional[str] = Query(None, description="Insurer name (e.g., 'BUPA', 'Bupa') - required for extracting 'Pre-existing and Chronic Conditions' pointer"),
    db: Session = Depends(get_db)
):
    """
    Extract specific benefit pointers from current TOBs and other TOBs using LLM.
    
    This endpoint accepts multiple TOB files (current and other) with categories,
    extracts text from each PDF, and uses LLM to extract 27 specific benefit pointers:
    
    1. Annual Limit
    2. Network
    3. Area of Coverage
    4. Deductible / Excess on Consultation
    5. Co-Payment on Out Patient
    6. Co-Payment on Pharmacy
    7. Pharmaceuticals/Drugs Sublimit
    8. Hospital Accommodation
    9. Hospital Charges
    10. Health Check
    11. Health Check - Co-Payment
    12. Dental
    13. Dental - Co-Payment
    14. Dental - Major
    15. Alternative Medicine
    16. Alternative Medicine - Co-Payment
    17. Maternity Limit
    18. Maternity Co-Pay OP
    19. Maternity Co-Pay IP
    20. Psychiatry
    21. Psychiatry - Co-Payment
    22. Optical
    23. Optical - Lenses
    24. Optical - Frames & Contact Lenses
    25. Optical - Co-Payment
    26. Outpatient Physiotherapy
    
    **Supports JSON requests only:**
    
    **New Format (Recommended):**
    ```json
    {
      "tobFiles": {
        "current_tob": [
          {
            "path": "file.pdf",
            "preview": "data:application/pdf;base64,...",
            "category": "A",
            "gender": "male"
          }
        ],
        "other_tob": [
          {
            "path": "file2.pdf",
            "preview": "data:application/pdf;base64,...",
            "category": "B"
          }
        ]
      }
    }
    ```
    
    **Old Format (Backward Compatible):**
    ```json
    {
      "currentTobs": [{"path": "file.pdf", "preview": "data:application/pdf;base64,...", "category": "A"}],
      "otherTobs": [{"path": "file2.pdf", "preview": "data:application/pdf;base64,...", "category": "B"}]
    }
    ```
    
    - The 'preview' field should be a data URL (data:application/pdf;base64,...) or use 'base64_data' field
    - Blob URLs are not supported - convert to base64 data URL first
    
    **Response:**
    - Returns extracted benefit pointers for each TOB file organized by currentTobs and otherTobs
    """
    from app.services.tob_benefit_extraction_service import TOBBenefitExtractionService
    import tempfile
    import os
    
    # Detect content type
    content_type = request.headers.get("content-type", "").lower()
    
    if "application/json" not in content_type:
        raise HTTPException(
            status_code=400,
            detail="Only JSON requests are supported. Set Content-Type: application/json"
        )
    
    # Parse JSON request
    try:
        body = await request.json()
    except json.JSONDecodeError as e:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid JSON format: {str(e)}"
        )
    
    if not isinstance(body, dict):
        raise HTTPException(
            status_code=400,
            detail="Request body must be a JSON object"
        )
    
    # Check if new format (tobFiles) or old format (currentTobs/otherTobs)
    has_new_format = "tobFiles" in body and body.get("tobFiles") is not None
    has_old_format = ("currentTobs" in body and body.get("currentTobs")) or ("otherTobs" in body and body.get("otherTobs"))
    
    if not has_new_format and not has_old_format:
        raise HTTPException(
            status_code=400,
            detail="Request body must contain either 'tobFiles' (new format) or 'currentTobs'/'otherTobs' (old format)"
        )
    
    try:
        json_request = ExtractTOBBenefitsRequest(**body)
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid request structure: {str(e)}"
        )
    
    # Initialize extraction service
    extraction_service = TOBBenefitExtractionService()
    
    # Convert new format to internal format
    current_tobs_list = []
    other_tobs_list = []
    
    if json_request.tobFiles:
        # New format: tobFiles with arrays
        current_tob_list = json_request.tobFiles.get("current_tob", [])
        other_tob_list = json_request.tobFiles.get("other_tob", [])
        
        # Process current_tob entries
        for tob_data in current_tob_list:
            # Convert TOBFileWithCategory to TOBFileData format
            file_data = TOBFileData(
                path=tob_data.path or "file.pdf",
                preview=tob_data.preview,
                category=tob_data.category,
                gender=tob_data.gender,
                base64_data=tob_data.base64_data,
                location=getattr(tob_data, 'location', None)  # Pass location if provided
            )
            current_tobs_list.append(file_data)
        
        # Process other_tob entries
        for tob_data in other_tob_list:
            file_data = TOBFileData(
                path=tob_data.path or "file.pdf",
                preview=tob_data.preview,
                category=tob_data.category,
                gender=tob_data.gender,
                base64_data=tob_data.base64_data,
                location=getattr(tob_data, 'location', None)  # Pass location if provided
            )
            other_tobs_list.append(file_data)
    else:
        # Old format: direct arrays
        current_tobs_list = json_request.currentTobs or []
        other_tobs_list = json_request.otherTobs or []
    
    # Helper function to process a single TOB file
    async def process_single_tob(file_data: TOBFileData, is_current: bool, insurer: Optional[str] = None, location: Optional[str] = None) -> TOBBenefitExtractionItem:
        """Process a single TOB file and extract benefit pointers"""
        filename = file_data.path
        
        if not filename.lower().endswith('.pdf'):
            raise HTTPException(
                status_code=400,
                detail=f"Only PDF files are accepted. File '{filename}' is not a PDF."
            )
        
        # Convert to UploadFile and save temporarily
        upload_file = None
        if file_data.base64_data:
            upload_file = _create_upload_file_from_base64(file_data.base64_data, filename)
        elif file_data.preview:
            if file_data.preview.startswith('data:'):
                upload_file = _create_upload_file_from_base64(file_data.preview, filename)
            elif file_data.preview.startswith('http://') or file_data.preview.startswith('https://'):
                upload_file = await _fetch_file_from_url(file_data.preview, filename)
            elif file_data.preview.startswith('blob:'):
                raise HTTPException(
                    status_code=400,
                    detail=f"Blob URLs are not supported. Please convert to base64 data URL."
                )
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid preview URL for file '{filename}'"
                )
        else:
            raise HTTPException(
                status_code=400,
                detail=f"File '{filename}' must have either 'base64_data' or 'preview' field"
            )
        
        # Save file temporarily
        temp_file_path = None
        try:
            # Ensure file pointer is at the start before reading
            await upload_file.seek(0)
            content = await upload_file.read()
            
            # Validate that we got content
            if not content or len(content) == 0:
                raise HTTPException(
                    status_code=400,
                    detail=f"Empty file content for '{filename}'"
                )
            
            # Validate PDF header
            if not content.startswith(b'%PDF'):
                raise HTTPException(
                    status_code=400,
                    detail=f"File '{filename}' does not appear to be a valid PDF file"
                )
            
            # Create unique temp file with filename in the path for better isolation
            # Use filename (sanitized) to help with debugging and ensure uniqueness
            file_hash = hashlib.md5(content).hexdigest()[:8]
            safe_filename = filename.replace(' ', '_').replace('/', '_').replace('\\', '_')[:50]
            temp_prefix = f"tob_{file_hash}_{safe_filename}_"
            
            with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf', prefix=temp_prefix, mode='w+b') as temp_file:
                temp_file.write(content)
                temp_file.flush()
                temp_file_path = temp_file.name
            
            # Extract benefit pointers using thread pool to avoid blocking
            # Insurer is passed from query parameter to conditionally extract certain pointers (e.g., Pre-existing and Chronic Conditions for Bupa)
            if insurer:
                print(f"DEBUG: Using insurer '{insurer}' from query parameter for benefit extraction")
            
            # Extract benefit pointers using thread pool to avoid blocking
            # Create a new instance of the extraction service for each file to ensure complete isolation
            from app.services.tob_benefit_extraction_service import TOBBenefitExtractionService
            file_extraction_service = TOBBenefitExtractionService()
            
            # Pass category for CIGNA SC category mapping (CAT 1 -> A, CAT 2 -> B, CAT 3 -> C)
            category = file_data.category if hasattr(file_data, 'category') else None
            if category:
                print(f"DEBUG: Using category '{category}' for benefit extraction (CIGNA SC mapping: CAT 1->A, CAT 2->B, CAT 3->C)")
            
            # Get location from file_data or parameter (for GIG PDFs - DHA vs DOH extraction)
            file_location = file_data.location if hasattr(file_data, 'location') and file_data.location else location
            if file_location:
                print(f"DEBUG: Using location '{file_location}' for benefit extraction (GIG PDFs: DOH for Abu Dhabi, DHA for others)")
            
            loop = asyncio.get_event_loop()
            with ThreadPoolExecutor() as executor:
                # Use lambda to properly bind the instance method with arguments
                # Capture category and location in closure
                benefit_pointers = await loop.run_in_executor(
                    executor,
                    lambda cat=category, loc=file_location: file_extraction_service.extract_benefit_pointers(
                        temp_file_path, 
                        insurer=insurer, 
                        category=cat,
                        location=loc
                    )
                )
            
            # Normalize any extracted pointers that equal "0%" (or numeric 0) to "nil"
            try:
                import re as _re
                # Apply 0% -> nil only for co-pay/deductible style fields.
                # Coverage fields (e.g., Outpatient Physiotherapy) may legitimately include
                # "0% coinsurance" alongside limits/sessions and should not be collapsed to nil.
                zero_to_nil_fields = {
                    "deductible_excess_on_consultation",
                    "co_payment_on_out_patient",
                    "co_payment_on_pharmacy",
                    "health_check_co_payment",
                    "dental_co_payment",
                    "alternative_medicine_co_payment",
                    "maternity_co_pay_op",
                    "maternity_co_pay_ip",
                    "psychiatry_co_payment",
                    "optical_co_payment",
                }
                for _k, _v in list(benefit_pointers.items()):
                    if _v is None:
                        continue
                    # Handle numeric zeros
                    if _k in zero_to_nil_fields and isinstance(_v, (int, float)) and _v == 0:
                        benefit_pointers[_k] = "nil"
                        continue
                    _s = str(_v).strip().lower()
                    # If the value contains a zero-percent indicator anywhere and does NOT contain any non-zero percentage,
                    # treat it as 'nil'. This handles cases like '0% co-insurance for Class one'.
                    zero_pct_found = bool(_re.search(r'(?<!\d)(?:0+(?:\.0+)?\s*(?:%|percent))', _s))
                    non_zero_pct_found = bool(_re.search(r'(?<!\d)(?:[1-9]\d*(?:\.\d+)?\s*(?:%|percent))', _s))
                    if _k in zero_to_nil_fields and zero_pct_found and not non_zero_pct_found:
                        benefit_pointers[_k] = "nil"
                        continue
                    # Also handle exact-zero textual forms
                    if _k in zero_to_nil_fields and (_s == '0' or _s == '0.0'):
                        benefit_pointers[_k] = "nil"
            except Exception:
                # Be forgiving - if normalization fails, proceed without blocking extraction
                pass

            # Convert annual limit from text to numeric value (e.g., "AED 1 Million" -> "1000000")
            if "annual_limit" in benefit_pointers and benefit_pointers["annual_limit"]:
                benefit_pointers["annual_limit"] = _convert_annual_limit_to_numeric(benefit_pointers["annual_limit"])
            
            return TOBBenefitExtractionItem(
                filename=filename,
                category=file_data.category,
                benefit_pointers=BenefitPointersResponse.from_dict(benefit_pointers)
            )
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to extract benefits from {'current' if is_current else 'other'} TOB '{filename}': {str(e)}"
            )
        finally:
            if temp_file_path and os.path.exists(temp_file_path):
                try:
                    os.remove(temp_file_path)
                except:
                    pass
    
    # Process all TOBs in parallel
    all_tasks = []
    
    # Add current TOBs tasks
    for file_data in current_tobs_list:
        # Get location from file_data if available
        file_location = file_data.location if hasattr(file_data, 'location') and file_data.location else None
        all_tasks.append(process_single_tob(file_data, is_current=True, insurer=insurer, location=file_location))
    
    # Add other TOBs tasks
    for file_data in other_tobs_list:
        # Get location from file_data if available
        file_location = file_data.location if hasattr(file_data, 'location') and file_data.location else None
        all_tasks.append(process_single_tob(file_data, is_current=False, insurer=insurer, location=file_location))
    
    # Execute all tasks in parallel
    results = await asyncio.gather(*all_tasks, return_exceptions=True)
    
    # Separate results by type and handle errors
    current_tobs_results = []
    other_tobs_results = []
    
    result_index = 0
    for file_data in current_tobs_list:
        result = results[result_index]
        result_index += 1
        if isinstance(result, Exception):
            if isinstance(result, HTTPException):
                raise result
            raise HTTPException(
                status_code=500,
                detail=f"Failed to process current TOB '{file_data.path}': {str(result)}"
            )
        current_tobs_results.append(result)
    
    for file_data in other_tobs_list:
        result = results[result_index]
        result_index += 1
        if isinstance(result, Exception):
            if isinstance(result, HTTPException):
                raise result
            raise HTTPException(
                status_code=500,
                detail=f"Failed to process other TOB '{file_data.path}': {str(result)}"
            )
        other_tobs_results.append(result)
    
    return TOBBenefitExtractionResponse(
        current_tobs=current_tobs_results,
        other_tobs=other_tobs_results
    )
