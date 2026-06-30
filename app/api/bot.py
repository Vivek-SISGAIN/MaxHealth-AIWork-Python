from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.orm import Session
from typing import Optional, Dict, Any, List, Tuple
from functools import lru_cache
from pathlib import Path
import json
from pydantic import BaseModel, Field
from app.database import get_db, get_sql_server_db
from app.services.policy_holder_type_service import PolicyHolderTypeService
from app.services.product_service import ProductService
from app.schemas.product import PlanBenefitResponse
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

class EnquiryBudgetRequest(BaseModel):
    location: str = Field(..., description="Location (e.g., Dubai, Abu Dhabi)")
    count: int = Field(..., description="Total number of members")
    male_age_groups: Dict[str, int] = Field(default_factory=dict, description="Male counts by age group label")
    female_age_groups: Dict[str, int] = Field(default_factory=dict, description="Female counts by age group label")
    other_age_groups: Dict[str, int] = Field(default_factory=dict, description="Other counts by age group label")
    total_premium: Optional[float] = Field(None, description="Total annual premium paid (optional)")
    top: int = Field(10, description="Number of recommendations to return")
    existing_policy_insurer: Optional[str] = Field(
        None,
        description="Optional existing policy insurer (used to infer product/network)",
    )


class EnquiryBudgetResponse(BaseModel):
    message: str
    recommendations: List[Dict[str, Any]]
    inputs: Dict[str, Any]


class PlanBenefitDetailResponse(PlanBenefitResponse):
    benefit_name: Optional[str] = Field(default=None, validation_alias="BenefitName")
    benefit_category: Optional[str] = Field(default=None, validation_alias="BenefitCategoryName")
    variation_category: Optional[str] = Field(default=None, validation_alias="VariationCategoryName")


class PlanBenefitsResponse(BaseModel):
    plan_id: int
    benefits: List[PlanBenefitDetailResponse]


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
    
    # Map product to folder name used in DB123456789000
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


def _normalize_label(label: str) -> str:
    return "".join(label.lower().split())


def _map_location_to_plan_category(location: str) -> int:
    loc = (location or "").strip().lower()
    if "abu dhabi" in loc or "abudhabi" in loc or "al ain" in loc:
        return 2  # DOH
    return 1  # DHA


def _load_agegroup_lookup(
    sql_server_db: Session,
) -> Tuple[
    Dict[int, Dict[int, Dict[str, int]]],
    Dict[int, Dict[int, List[Tuple[int, int, int]]]],
    Dict[int, Dict[str, List[int]]],
    Dict[int, Dict[int, Dict[int, int]]],
]:
    """
    Returns:
      - label_lookup: {AgeGroupMasterID: {gender: {normalized_label: AgeGroupID}}}
      - range_lookup: {AgeGroupMasterID: {gender: [(min_age, max_age, AgeGroupID), ...]}}
      - any_gender_lookup: {AgeGroupMasterID: {normalized_label: [AgeGroupID, ...]}}
      - bracket_lookup: {AgeGroupMasterID: {gender: {bracket_id: AgeGroupID}}}
    """
    rows = sql_server_db.execute(
        text("""
            SELECT ID, AgeGroupMasterID, Name, Description, MinAge, MaxAge, Gender, Bracket
            FROM dbo.AgeGroup
            WHERE IsArchived = 0
        """)
    ).fetchall()
    label_lookup: Dict[int, Dict[int, Dict[str, int]]] = {}
    range_lookup: Dict[int, Dict[int, List[Tuple[int, int, int]]]] = {}
    any_gender_lookup: Dict[int, Dict[str, List[int]]] = {}
    bracket_lookup: Dict[int, Dict[int, Dict[int, int]]] = {}
    for r in rows:
        ag_id, agm_id, name, desc, min_age, max_age, gender, bracket = r
        if agm_id not in label_lookup:
            label_lookup[agm_id] = {}
        if agm_id not in range_lookup:
            range_lookup[agm_id] = {}
        if agm_id not in any_gender_lookup:
            any_gender_lookup[agm_id] = {}
        if agm_id not in bracket_lookup:
            bracket_lookup[agm_id] = {}
        if gender is None:
            gender = 0
        if gender not in label_lookup[agm_id]:
            label_lookup[agm_id][gender] = {}
        if gender not in range_lookup[agm_id]:
            range_lookup[agm_id][gender] = []
        if gender not in bracket_lookup[agm_id]:
            bracket_lookup[agm_id][gender] = {}

        def add_label(lbl: str):
            norm = _normalize_label(lbl)
            label_lookup[agm_id][gender][norm] = ag_id
            any_gender_lookup[agm_id].setdefault(norm, []).append(ag_id)

        if name:
            add_label(str(name))
        if desc:
            add_label(str(desc))
        if min_age is not None and max_age is not None:
            range_lookup[agm_id][gender].append((int(min_age), int(max_age), ag_id))
        if bracket is not None:
            try:
                bracket_lookup[agm_id][gender][int(bracket)] = ag_id
            except (TypeError, ValueError):
                pass

    return label_lookup, range_lookup, any_gender_lookup, bracket_lookup


def _parse_age_label(label: str) -> Optional[Tuple[int, int]]:
    """
    Parse labels like '0-18', '0 - 18', '60+', '71-90' into (min_age, max_age).
    """
    if not label:
        return None
    s = label.strip().lower().replace(" ", "")
    if s.endswith("+"):
        try:
            min_age = int(s[:-1])
            return (min_age, 1000)
        except ValueError:
            return None
    if "-" in s:
        parts = s.split("-", 1)
        try:
            return (int(parts[0]), int(parts[1]))
        except ValueError:
            return None
    return None


def _parse_bracket_id(label: str) -> Optional[int]:
    if label is None:
        return None
    s = str(label).strip()
    if s.isdigit():
        return int(s)
    return None


def _load_available_genders(sql_server_db: Session) -> List[int]:
    rows = sql_server_db.execute(
        text("""
            SELECT DISTINCT Gender
            FROM dbo.HealthInsurancePlanPrice
            WHERE IsArchived = 0
        """)
    ).fetchall()
    return [r[0] for r in rows if r[0] is not None]


@lru_cache(maxsize=1)
def _load_network_engine_tpa_keys() -> List[str]:
    config_path = Path(__file__).parent.parent / "config" / "network_engine.json"
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return list((data.get("recommendation_map") or {}).keys())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []


def _normalize_tpa_key(value: str) -> str:
    return "".join(ch for ch in (value or "").lower() if ch.isalnum())


def _match_network_engine_tpa(insurer_name: str) -> Optional[str]:
    if not insurer_name:
        return None
    target = _normalize_tpa_key(insurer_name)
    if not target:
        return None
    for key in _load_network_engine_tpa_keys():
        if _normalize_tpa_key(key) == target:
            return key
    return None


def _map_insurer_to_product_claim_handler(insurer_name: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if not insurer_name:
        return None, None
    lower = insurer_name.strip().lower()
    # Maxglobal keywords (SmartCare / April)
    maxglobal_keywords = [
        "smartcare",
        "smart care",
        "cigna smarcare",
        "cigna smartcare",
        "smartcare by cigna",
        "smart care by cigna",
        "april international",
    ]
    if any(k in lower for k in maxglobal_keywords):
        return "MAXGLOBAL", "NEURON"
    # Maxflex keywords
    maxflex_keywords = ["bupa", "allianz", "cigna flex"]
    if any(k in lower for k in maxflex_keywords):
        return "MAXFLEX", None
    # Network engine mapping (e.g., "Cigna" -> MAXGLOBAL + NEURON)
    matched_tpa = _match_network_engine_tpa(insurer_name)
    if matched_tpa and matched_tpa.strip().lower().startswith("cigna"):
        return "MAXGLOBAL", "NEURON"
    # Default
    return "MAXMED", None


def _load_agegroup_masters_by_plan_category(sql_server_db: Session, plan_category: int) -> List[int]:
    rows = sql_server_db.execute(
        text("""
            SELECT ID
            FROM dbo.AgeGroupMaster
            WHERE IsArchived = 0 AND PlanCategory = :plan_category
        """),
        {"plan_category": plan_category},
    ).fetchall()
    return [r[0] for r in rows]


@router.post("/enquiry-about-plans-budget", response_model=EnquiryBudgetResponse)
async def enquiry_about_plans_budget(
    request: EnquiryBudgetRequest,
    sql_server_db: Session = Depends(get_sql_server_db),
):
    # Validate
    if request.count <= 0:
        raise HTTPException(status_code=400, detail="count must be a positive integer")
    if request.total_premium is not None and request.total_premium <= 0:
        # Treat 0 as "not provided" for users without existing policy
        request.total_premium = None

    # Map to plan category (DHA/DOH)
    plan_category = _map_location_to_plan_category(request.location)

    # Determine target group category from member count
    policy_holder_suggestion = PolicyHolderTypeService.suggest_policy_holder_type(
        num_members=request.count, product=None
    )
    target_group_category_id = policy_holder_suggestion.get("target_group_category")

    # Load agegroup lookup
    agegroup_lookup, agegroup_ranges, any_gender_lookup, bracket_lookup = _load_agegroup_lookup(sql_server_db)

    # Build input buckets
    # Gender mapping per user instruction: 1=Male, 2=Female
    gender_codes = _load_available_genders(sql_server_db)
    other_gender_code = 3 if 3 in gender_codes else (0 if 0 in gender_codes else 1)

    buckets_raw: List[Tuple[str, str, str, int, int, Optional[int]]] = []  # (gender_label, raw_label, norm_label, cnt, gender_code, bracket_id)

    def add_buckets(group: Dict[str, int], gender_code: int, gender_label: str):
        for label, cnt in (group or {}).items():
            if not cnt:
                continue
            raw = str(label)
            norm = _normalize_label(raw)
            bracket_id = _parse_bracket_id(raw)
            # Find agegroup ID per AgeGroupMaster later (depends on plan)
            buckets_raw.append((gender_label, raw, norm, cnt, gender_code, bracket_id))
    add_buckets(request.male_age_groups, 1, "male")
    add_buckets(request.female_age_groups, 2, "female")
    add_buckets(request.other_age_groups, other_gender_code, "other")

    # Calculate total members from buckets (for sanity)
    bucket_total = sum(cnt for _, _, _, cnt, _, _ in buckets_raw)
    if bucket_total != request.count:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Bucket total ({bucket_total}) does not match count ({request.count}). "
                "Please update counts to match total members."
            ),
        )

    # Validate numeric brackets against available AgeGroupMasters for this plan category
    masters_for_category = _load_agegroup_masters_by_plan_category(sql_server_db, plan_category)
    valid_brackets_by_gender: Dict[int, set] = {}
    for agm_id in masters_for_category:
        for gender_code, bracket_map in bracket_lookup.get(agm_id, {}).items():
            valid_brackets_by_gender.setdefault(gender_code, set()).update(bracket_map.keys())
    # allow fallback to gender 0 (unisex)
    valid_brackets_any = valid_brackets_by_gender.get(0, set())
    for gender_label, raw_label, _, _, gender_code, bracket_id in buckets_raw:
        if bracket_id is None:
            continue
        valid_for_gender = valid_brackets_by_gender.get(gender_code, set()) | valid_brackets_any
        if bracket_id not in valid_for_gender:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Invalid bracket id '{raw_label}' for {gender_label} in this location. "
                    "Use age labels like '19-34' or a valid bracket id for the selected plan category."
                ),
            )

    preferred_product, preferred_claim_handler = _map_insurer_to_product_claim_handler(
        request.existing_policy_insurer
    )
    # Always use MAXWELL for individual (count 1-2), regardless of insurer mapping
    if 1 <= request.count <= 2:
        preferred_product = "MAXWELL"

    # Fetch candidate plans
    plan_rows = sql_server_db.execute(
        text("""
            SELECT
                pl.ID AS PlanID,
                pl.Name AS PlanName,
                pl.PlanCategory,
                pl.TargetGroupCategory,
                pl.AgeGroupMasterID,
                pl.PlanAccessCategory,
                p.Name AS Product,
                n.Name AS Network
            FROM dbo.HealthInsurancePlan pl
            JOIN dbo.HealthInsuranceProduct p ON p.ID = pl.HealthInsuranceProductID
            JOIN dbo.HealthInsurancePlanNetwork n ON n.ID = pl.HealthInsurancePlanNetworkID
            WHERE pl.IsArchived = 0
              AND p.IsArchived = 0
              AND n.IsArchived = 0
              AND pl.PlanAccessCategory = 0
              AND (pl.EffectiveToDate IS NULL OR pl.EffectiveToDate >= GETDATE())
        """)
    ).fetchall()

    candidates = []
    for r in plan_rows:
        plan_id, plan_name, pc, tgc, agm_id, plan_access_category, product, network = r
        if pc != plan_category:
            continue
        if preferred_product and (product or "").upper() != preferred_product:
            continue
        if preferred_claim_handler and (network or "").upper() != preferred_claim_handler:
            continue
        # Individual (1-2 members): only MAXWELL plans
        if 1 <= request.count <= 2 and (product or "").upper() != "MAXWELL":
            continue
        if request.count > 2 and target_group_category_id is not None:
            # Maxglobal uses SME target group 6; others use 0
            if (product or "").upper() == "MAXGLOBAL":
                if tgc != 6:
                    continue
            else:
                if tgc != target_group_category_id:
                    continue
        candidates.append((plan_id, plan_name, pc, tgc, agm_id, plan_access_category, product, network))

    if not candidates:
        return EnquiryBudgetResponse(
            message="No plans found after initial filtering (category/product/target group).",
            recommendations=[],
            inputs={
                "location": request.location,
                "count": request.count,
                "total_premium": request.total_premium,
                "plan_category": plan_category,
                "target_group_category": target_group_category_id,
                "preferred_product": preferred_product,
                "preferred_claim_handler": preferred_claim_handler,
                "bucket_total": bucket_total,
            },
        )

    # Build plan price cache
    plan_ids = [c[0] for c in candidates]
    genders_for_query = sorted(set([1, 2, other_gender_code, 0]))
    price_rows = sql_server_db.execute(
        text(f"""
            SELECT
                HealthInsurancePlanID,
                AgeGroupID,
                Gender,
                MIN(Amount) AS Amount
            FROM dbo.HealthInsurancePlanPrice
            WHERE IsArchived = 0
              AND HealthInsurancePlanID IN ({",".join([str(x) for x in plan_ids])})
              AND Gender IN ({",".join([str(x) for x in genders_for_query])})
            GROUP BY HealthInsurancePlanID, AgeGroupID, Gender
        """)
    ).fetchall()

    price_map: Dict[Tuple[int, int, int], float] = {}
    for r in price_rows:
        price_map[(r[0], r[1], r[2])] = float(r[3])

    # Compute totals
    recommendations = []
    skipped_no_agegroup = 0
    skipped_no_price = 0
    skipped_no_master = 0
    for plan_id, plan_name, pc, tgc, agm_id, plan_access_category, product, network in candidates:
        # Resolve age group IDs per plan's AgeGroupMaster
        if agm_id not in agegroup_lookup:
            skipped_no_master += 1
            continue
        gender_map = agegroup_lookup[agm_id]
        ranges_by_gender = agegroup_ranges.get(agm_id, {})
        total = 0.0
        ok = True
        missing_agegroup = False
        for gender_label, raw_label, norm_label, cnt, gender_code, bracket_id in buckets_raw:
            ag_id = None
            # Bracket match (if provided as numeric)
            if bracket_id is not None:
                ag_id = bracket_lookup.get(agm_id, {}).get(gender_code, {}).get(bracket_id)
                if not ag_id:
                    ag_id = bracket_lookup.get(agm_id, {}).get(0, {}).get(bracket_id)
            # Try gender-specific match first
            if not ag_id:
                ag_id = gender_map.get(gender_code, {}).get(norm_label)
            if not ag_id:
                # Fallback to unisex/unknown gender buckets if exist
                ag_id = gender_map.get(0, {}).get(norm_label)
            if not ag_id:
                parsed = _parse_age_label(raw_label)
                if parsed:
                    min_in, max_in = parsed
                    # Try exact range match first
                    ranges = ranges_by_gender.get(gender_code, []) or ranges_by_gender.get(0, [])
                    exact = [r for r in ranges if r[0] == min_in and r[1] == max_in]
                    if exact:
                        ag_id = exact[0][2]
                    else:
                        # Fallback: find range that fully contains the input
                        containing = [r for r in ranges if r[0] <= min_in and r[1] >= max_in]
                        if containing:
                            # Pick the tightest range
                            containing.sort(key=lambda x: (x[1] - x[0]))
                            ag_id = containing[0][2]
                        else:
                            # Fallback: pick range with max overlap
                            best = None
                            best_overlap = -1
                            for r in ranges:
                                r_min, r_max, r_id = r
                                overlap = max(0, min(r_max, max_in) - max(r_min, min_in))
                                if overlap > best_overlap:
                                    best_overlap = overlap
                                    best = r
                            if best and best_overlap > 0:
                                ag_id = best[2]
                            elif ranges:
                                # Final fallback: closest range by distance
                                ranges_sorted = sorted(ranges, key=lambda r: min(abs(r[0] - min_in), abs(r[1] - max_in)))
                                ag_id = ranges_sorted[0][2]
                # If still not found, try any gender mapping for label
                if not ag_id:
                    any_ids = any_gender_lookup.get(agm_id, {}).get(norm_label, [])
                    if any_ids:
                        ag_id = any_ids[0]
                if not ag_id:
                    ok = False
                    missing_agegroup = True
                    break
            # fallback gender order
            gender_try = [gender_code]
            if 0 in genders_for_query:
                gender_try.append(0)
            if 1 not in gender_try:
                gender_try.append(1)
            if 2 not in gender_try:
                gender_try.append(2)
            price = None
            for g in gender_try:
                price = price_map.get((plan_id, ag_id, g))
                if price is not None:
                    break
            if price is None:
                ok = False
                break
            total += price * cnt
        if not ok:
            if missing_agegroup:
                skipped_no_agegroup += 1
            else:
                skipped_no_price += 1
            continue
        diff = None
        if request.total_premium is not None:
            diff = abs(total - request.total_premium)
        recommendations.append({
            "plan_id": plan_id,
            "plan_name": plan_name.strip() if plan_name else plan_name,
            "product": product,
            "network": network,
            "plan_category": pc,
            "target_group_category": tgc,
            "plan_access_category": plan_access_category,
            "estimated_total": round(total, 2),
            "diff": round(diff, 2) if diff is not None else None,
        })

    if request.total_premium is not None:
        recommendations.sort(key=lambda x: x["diff"])
    else:
        recommendations.sort(key=lambda x: x["estimated_total"])
    recommendations = recommendations[: max(1, request.top)]

    if not recommendations:
        message = (
            "No recommendations found after price calculation. "
            f"Skipped plans - missing age group match: {skipped_no_agegroup}, "
            f"missing price rows: {skipped_no_price}, "
            f"missing age group master: {skipped_no_master}."
        )
    else:
        if request.total_premium is not None:
            message = "Recommendations generated based on age/gender distribution and annual premium."
        else:
            message = "Recommendations generated based on age/gender distribution."
    return EnquiryBudgetResponse(
        message=message,
        recommendations=recommendations,
        inputs={
            "location": request.location,
            "count": request.count,
            "total_premium": request.total_premium,
            "plan_category": plan_category,
            "target_group_category": target_group_category_id,
            "preferred_product": preferred_product,
            "preferred_claim_handler": preferred_claim_handler,
            "bucket_total": bucket_total,
            "skipped_no_agegroup": skipped_no_agegroup,
            "skipped_no_price": skipped_no_price,
            "skipped_no_master": skipped_no_master,
        },
    )


@router.get("/plans/benefits", response_model=PlanBenefitsResponse)
async def get_plan_benefits(
    plan_id: int = Query(..., description="Plan ID"),
    sql_server_db: Session = Depends(get_sql_server_db),
):
    rows = sql_server_db.execute(
        text("""
            SELECT
                b.ID,
                b.Description,
                b.IsReduction,
                b.AddOnsID,
                b.AdditionalPremium,
                b.IsAvailable,
                b.IsPercentage,
                b.IsCustom,
                b.[Limit],
                b.CoPayment,
                b.CreateDate,
                b.LastUpdateDate,
                a.Name AS BenefitName,
                v.BenefitCategoryName,
                v.VariationCategoryName
            FROM dbo.HealthInsurancePlanBenefit b
            LEFT JOIN dbo.AddOns a ON a.ID = b.AddOnsID
            LEFT JOIN dbo.VariationBenefitCategory v ON a.CategoryID = v.ID
            WHERE HealthInsurancePlanID = :plan_id
              AND b.IsArchived = 0
              AND COALESCE(b.AdditionalPremium, 0) = 0
            ORDER BY b.ID
        """),
        {"plan_id": plan_id},
    ).fetchall()

    benefits = [PlanBenefitDetailResponse.model_validate(r._mapping) for r in rows]
    return PlanBenefitsResponse(plan_id=plan_id, benefits=benefits)
