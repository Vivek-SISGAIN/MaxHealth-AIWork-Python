"""
Service for matching TOB requirements with available plans
"""
from typing import List, Dict, Any, Optional
from sqlalchemy.orm import Session
from app.models.tob import TOBBenefit
from app.services.product_service import ProductService
from app.services.benefit_matching_service import BenefitMatchingService
from datetime import datetime


class PlanMatchingService:
    """Service for matching plans based on TOB requirements"""
    
    def __init__(self):
        self.product_service = ProductService()
        self.benefit_matcher = BenefitMatchingService()
    
    def find_matching_plans(
        self,
        db: Session,
        sql_server_db: Session,
        tob_benefits: List[TOBBenefit],
        limit: int = 10,
        network_id: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """
        Find matching plans based on TOB benefits
        
        Args:
            network_id: Optional network ID to filter plans by network
        
        Returns:
            List of plans with match scores, sorted by confidence
        """
        # Get all active plans from SQL Server, optionally filtered by network
        all_plans = self.product_service.get_all_plans(
            sql_server_db,
            network_id=network_id,
            include_archived=False,
            load_relationships=True
        )
        
        plan_scores = []
        
        for plan in all_plans:
            plan_details = self._build_plan_details(plan)
            plan_benefits = plan_details.get("benefits", [])
            
            # Compare TOB benefits with plan benefits
            comparison = self.benefit_matcher.compare_benefits(tob_benefits, plan_benefits)
            
            # Calculate overall match score
            match_score = self._calculate_plan_match_score(comparison, plan_details)
            
            plan_scores.append({
                "plan": plan,
                "plan_details": plan_details,
                "match_score": match_score,
                "benefit_comparison": comparison,
                "product": plan_details.get("product"),
                "network": plan_details.get("network")
            })
        
        # Sort by match score (descending)
        plan_scores.sort(key=lambda x: x["match_score"], reverse=True)
        
        return plan_scores[:limit]
    
    def _calculate_plan_match_score(
        self,
        benefit_comparison: Dict[str, Any],
        plan_details: Dict[str, Any]
    ) -> float:
        """
        Calculate overall plan match score
        
        Factors:
        - Benefit match percentage (60%)
        - Average confidence (20%)
        - Network coverage (10%)
        - Plan availability (10%)
        """
        # Benefit match percentage (0-100%)
        match_percentage = benefit_comparison.get("match_percentage", 0.0) / 100.0
        
        # Average confidence
        avg_confidence = benefit_comparison.get("average_confidence", 0.0)
        
        # Network score (simplified - can be enhanced)
        network_score = 1.0 if plan_details.get("network") else 0.5
        
        # Plan availability (check if plan is active)
        plan = plan_details.get("plan")
        availability_score = 1.0
        if plan:
            today = datetime.now()
            if plan.EffectiveToDate and plan.EffectiveToDate < today:
                availability_score = 0.0
            elif plan.EffectiveFromDate > today:
                availability_score = 0.5
        
        # Weighted score
        total_score = (
            match_percentage * 0.6 +
            avg_confidence * 0.2 +
            network_score * 0.1 +
            availability_score * 0.1
        )
        
        return total_score
    
    def generate_recommendation_details(
        self,
        plan_match: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Generate detailed recommendation information for a matched plan
        
        Returns:
            Dict with recommendation details, justifications, and highlights
        """
        plan = plan_match["plan"]
        plan_details = plan_match["plan_details"]
        benefit_comparison = plan_match["benefit_comparison"]
        match_score = plan_match["match_score"]
        
        # Calculate coverage match percentage
        coverage_match = benefit_comparison.get("match_percentage", 0.0)
        
        # Generate justifications
        justifications = []
        
        def format_limit(value: Optional[float]) -> str:
            if value is None:
                return "not specified"
            if value >= 1_000_000:
                return f"{value / 1_000_000:.1f}M"
            if value >= 1000:
                return f"{value / 1000:.1f}K"
            return f"{value:,.0f}"
        
        def format_percentage(value: Optional[float]) -> str:
            if value is None:
                return "not specified"
            pct = value * 100 if value <= 1 else value
            return f"{pct:.0f}%"
        
        if coverage_match >= 90:
            justifications.append(f"{coverage_match:.0f}% coverage match with current benefits")
        elif coverage_match >= 75:
            justifications.append(f"{coverage_match:.0f}% coverage match - good alignment")
        else:
            justifications.append(f"{coverage_match:.0f}% coverage match - review required")
        
        # Add benefit highlights
        matches = benefit_comparison.get("matches", [])
        if matches:
            top_matches = sorted(matches, key=lambda x: x["confidence_score"], reverse=True)[:3]
            for match in top_matches:
                tob_benefit = match["tob_benefit"]
                plan_benefit = match["plan_benefit"]
                
                benefit_name = (tob_benefit.benefit_name or "").strip() or (plan_benefit.Description or "Benefit")
                reason_parts = [f"{benefit_name} benefit"]
                
                # Compare limits
                tob_limit_value = BenefitMatchingService.extract_numeric_value(tob_benefit.limit) if getattr(tob_benefit, "limit", None) else None
                plan_limit_value = getattr(plan_benefit, "Limit", None)
                if plan_limit_value or tob_benefit.limit:
                    plan_limit_text = format_limit(plan_limit_value) if plan_limit_value is not None else "not specified"
                    tob_limit_text = tob_benefit.limit or (format_limit(tob_limit_value) if tob_limit_value else "not specified")
                    if plan_limit_value and tob_limit_value:
                        if plan_limit_value > tob_limit_value:
                            reason_parts.append(f"limit improves from {tob_limit_text} to {plan_limit_text}")
                        elif plan_limit_value == tob_limit_value:
                            reason_parts.append(f"limit matches current {tob_limit_text}")
                        else:
                            reason_parts.append(f"limit {plan_limit_text} vs current {tob_limit_text}")
                    elif plan_limit_value:
                        reason_parts.append(f"plan provides {plan_limit_text} limit")
                    else:
                        reason_parts.append(f"recognises current limit {tob_limit_text}")
                
                # Compare co-pays
                plan_copay_value = getattr(plan_benefit, "CoPayment", None)
                tob_copay_value = BenefitMatchingService.extract_numeric_value(tob_benefit.co_pay) if getattr(tob_benefit, "co_pay", None) else None
                if plan_copay_value is not None or tob_copay_value is not None:
                    plan_copay_text = format_percentage(plan_copay_value) if plan_copay_value is not None else "not specified"
                    tob_copay_text = tob_benefit.co_pay or (format_percentage(tob_copay_value) if tob_copay_value is not None else "not specified")
                    if plan_copay_value is not None and tob_copay_value is not None:
                        if plan_copay_value < tob_copay_value:
                            reason_parts.append(f"co-pay reduces from {tob_copay_text} to {plan_copay_text}")
                        elif plan_copay_value == tob_copay_value:
                            reason_parts.append(f"co-pay stays at {plan_copay_text}")
                        else:
                            reason_parts.append(f"co-pay {plan_copay_text} vs current {tob_copay_text}")
                    elif plan_copay_value is not None:
                        reason_parts.append(f"co-pay {plan_copay_text}")
                    else:
                        reason_parts.append(f"current co-pay {tob_copay_text}")
                
                reason_parts.append(f"match confidence {match['confidence_score']*100:.0f}%")
                justifications.append("; ".join(reason_parts))
        
        # Network information
        network = plan_details.get("network")
        if network:
            justifications.append(f"Network: {network.Name}")
        
        # Generate highlights
        highlights = f"Recommended plan: {plan.Name}"
        if plan_details.get("product"):
            highlights += f" ({plan_details['product'].Name})"
        highlights += f". Offers {coverage_match:.0f}% benefit coverage match"
        
        # Calculate premium estimate (placeholder - would use actual census data)
        premium_per_member = None
        total_premium = None
        
        prices = plan_details.get("prices", [])
        if prices:
            # Use average price as estimate
            avg_price = sum(p.Amount for p in prices) / len(prices)
            premium_per_member = avg_price
        
        product = plan_details.get("product")
        return {
            "product_name": product.Name if product else plan.Name,
            "network": network.Name if network else None,
            "confidence_score": match_score,
            "coverage_match_percentage": coverage_match,
            "cost_savings_percentage": None,  # Would calculate based on current premium
            "premium_per_member": premium_per_member,
            "total_premium": total_premium,
            "justifications": justifications,
            "highlights": highlights,
            "network_facilities_count": None,  # Would get from network data
            "plan_id": plan.ID,
            "product_id": product.ID if product else None
        }

    def _build_plan_details(self, plan) -> Dict[str, Any]:
        """Build plan details dictionary from preloaded relationships."""
        benefits = [
            benefit for benefit in getattr(plan, "benefits", [])
            if not getattr(benefit, "IsArchived", False)
        ]
        coverages = [
            coverage for coverage in getattr(plan, "coverages", [])
            if not getattr(coverage, "IsArchived", False)
        ]
        prices = [
            price for price in getattr(plan, "prices", [])
            if not getattr(price, "IsArchived", False)
        ]
        formula = getattr(plan, "formula", None)
        formula_details = []
        if formula and not getattr(formula, "IsArchived", False):
            formula_details = [
                detail for detail in getattr(formula, "details", [])
                if not getattr(detail, "IsArchived", False)
            ]

        return {
            "plan": plan,
            "product": getattr(plan, "product", None),
            "network": getattr(plan, "network", None),
            "benefits": benefits,
            "coverages": coverages,
            "prices": prices,
            "formula": formula,
            "formula_details": formula_details
        }

