"""
Service for matching TOB benefits with plan benefits
"""
from typing import List, Dict, Any, Optional, Tuple
from rapidfuzz import fuzz, process
from sqlalchemy.orm import Session
from app.models.tob import TOBBenefit
from app.models.benefit import BenefitMaster, BenefitMapping
from app.models.product import HealthInsurancePlanBenefit
from app.services.product_service import ProductService
import re


class BenefitMatchingService:
    """Service for matching and comparing benefits"""
    
    @staticmethod
    def normalize_benefit_name(name: str) -> str:
        """Normalize benefit name for comparison"""
        if not name:
            return ""
        
        # Convert to lowercase
        name = name.lower().strip()
        
        # Remove common prefixes/suffixes
        name = re.sub(r'^(annual|yearly|per\s+year|per\s+annum)\s+', '', name)
        name = re.sub(r'\s+(limit|maximum|max|coverage)$', '', name)
        
        # Remove special characters
        name = re.sub(r'[^\w\s]', ' ', name)
        
        # Normalize whitespace
        name = ' '.join(name.split())
        
        return name
    
    @staticmethod
    def extract_numeric_value(value_str: str) -> Optional[float]:
        """Extract numeric value from string like 'USD 5M', 'AED 1,000', '20%'"""
        if not value_str:
            return None
        
        # Remove currency symbols and common words
        value_str = re.sub(r'[A-Z]{3}\s*', '', value_str.upper())  # Remove USD, AED, etc.
        value_str = value_str.replace(',', '').strip()
        
        # Handle percentages
        if '%' in value_str:
            value_str = value_str.replace('%', '')
            try:
                return float(value_str)
            except:
                return None
        
        # Handle multipliers (M = million, K = thousand)
        multiplier = 1
        if 'M' in value_str:
            multiplier = 1000000
            value_str = value_str.replace('M', '')
        elif 'K' in value_str:
            multiplier = 1000
            value_str = value_str.replace('K', '')
        
        try:
            return float(value_str) * multiplier
        except:
            return None
    
    @staticmethod
    def match_tob_benefit_to_master(
        tob_benefit: TOBBenefit,
        benefit_masters: List[BenefitMaster],
        threshold: float = 0.7
    ) -> Optional[Tuple[BenefitMaster, float]]:
        """
        Match a TOB benefit to benefit master using fuzzy matching
        
        Returns:
            Tuple of (BenefitMaster, confidence_score) or None if no match found
        """
        tob_name = BenefitMatchingService.normalize_benefit_name(tob_benefit.benefit_name)
        
        if not tob_name:
            return None
        
        # Use rapidfuzz for fuzzy matching
        best_match = process.extractOne(
            tob_name,
            [(bm.name, BenefitMatchingService.normalize_benefit_name(bm.name)) for bm in benefit_masters],
            scorer=fuzz.token_sort_ratio,
            score_cutoff=int(threshold * 100)
        )
        
        if best_match:
            matched_name, score, idx = best_match
            confidence = score / 100.0
            
            # Find the actual BenefitMaster object
            matched_master = next(
                (bm for bm in benefit_masters if BenefitMatchingService.normalize_benefit_name(bm.name) == matched_name),
                None
            )
            
            if matched_master:
                return (matched_master, confidence)
        
        return None
    
    @staticmethod
    def match_tob_benefits_to_plan_benefits(
        tob_benefits: List[TOBBenefit],
        plan_benefits: List[HealthInsurancePlanBenefit],
        threshold: float = 0.6
    ) -> List[Dict[str, Any]]:
        """
        Match TOB benefits with plan benefits
        
        Returns:
            List of matches with confidence scores
        """
        matches = []
        
        for tob_benefit in tob_benefits:
            tob_name_normalized = BenefitMatchingService.normalize_benefit_name(tob_benefit.benefit_name)
            
            if not tob_name_normalized:
                continue
            
            # Find best matching plan benefit
            best_match = None
            best_score = 0
            
            for plan_benefit in plan_benefits:
                if not plan_benefit.Description:
                    continue
                
                plan_name_normalized = BenefitMatchingService.normalize_benefit_name(plan_benefit.Description)
                
                # Calculate similarity
                score = fuzz.token_sort_ratio(tob_name_normalized, plan_name_normalized) / 100.0
                
                if score > best_score and score >= threshold:
                    best_score = score
                    best_match = plan_benefit
            
            if best_match:
                matches.append({
                    "tob_benefit": tob_benefit,
                    "plan_benefit": best_match,
                    "confidence_score": best_score,
                    "match_type": "fuzzy"
                })
        
        return matches
    
    @staticmethod
    def calculate_benefit_similarity_score(
        tob_benefit: TOBBenefit,
        plan_benefit: HealthInsurancePlanBenefit
    ) -> float:
        """
        Calculate similarity score between TOB benefit and plan benefit
        
        Considers:
        - Name similarity
        - Limit comparison
        - Co-pay comparison
        - Coverage match
        """
        scores = []
        weights = []
        
        # 1. Name similarity (40% weight)
        tob_name = BenefitMatchingService.normalize_benefit_name(tob_benefit.benefit_name)
        plan_name = BenefitMatchingService.normalize_benefit_name(plan_benefit.Description or "")
        name_score = fuzz.token_sort_ratio(tob_name, plan_name) / 100.0
        scores.append(name_score)
        weights.append(0.4)
        
        # 2. Limit comparison (30% weight)
        limit_score = 0.0
        if tob_benefit.limit and plan_benefit.Limit:
            tob_limit_value = BenefitMatchingService.extract_numeric_value(tob_benefit.limit)
            plan_limit_value = plan_benefit.Limit
            
            if tob_limit_value and plan_limit_value:
                if plan_limit_value >= tob_limit_value:
                    limit_score = 1.0  # Plan limit is equal or better
                else:
                    # Partial score based on ratio
                    limit_score = min(plan_limit_value / tob_limit_value, 1.0)
        elif not tob_benefit.limit and not plan_benefit.Limit:
            limit_score = 1.0  # Both have no limit (unlimited)
        elif plan_benefit.Limit and not tob_benefit.limit:
            limit_score = 0.8  # Plan has limit, TOB doesn't specify
        scores.append(limit_score)
        weights.append(0.3)
        
        # 3. Co-pay comparison (20% weight)
        copay_score = 0.0
        if tob_benefit.co_pay and plan_benefit.CoPayment:
            tob_copay_value = BenefitMatchingService.extract_numeric_value(tob_benefit.co_pay)
            plan_copay_value = plan_benefit.CoPayment
            
            if tob_copay_value and plan_copay_value:
                # Lower co-pay is better
                if plan_copay_value <= tob_copay_value:
                    copay_score = 1.0
                else:
                    copay_score = max(0.0, 1.0 - (plan_copay_value - tob_copay_value) / tob_copay_value)
        elif not tob_benefit.co_pay and plan_benefit.CoPayment == 0:
            copay_score = 1.0  # Both have no co-pay
        elif plan_benefit.CoPayment == 0 and tob_benefit.co_pay:
            copay_score = 1.0  # Plan has no co-pay (better)
        scores.append(copay_score)
        weights.append(0.2)
        
        # 4. Availability (10% weight)
        availability_score = 1.0 if plan_benefit.IsAvailable else 0.0
        scores.append(availability_score)
        weights.append(0.1)
        
        # Calculate weighted average
        total_score = sum(score * weight for score, weight in zip(scores, weights))
        total_weight = sum(weights)
        
        return total_score / total_weight if total_weight > 0 else 0.0
    
    @staticmethod
    def compare_benefits(
        tob_benefits: List[TOBBenefit],
        plan_benefits: List[HealthInsurancePlanBenefit]
    ) -> Dict[str, Any]:
        """
        Compare TOB benefits with plan benefits and calculate overall match score
        
        Returns:
            Dict with comparison results and scores
        """
        matches = BenefitMatchingService.match_tob_benefits_to_plan_benefits(
            tob_benefits, plan_benefits
        )
        
        if not matches:
            return {
                "total_tob_benefits": len(tob_benefits),
                "matched_benefits": 0,
                "match_percentage": 0.0,
                "average_confidence": 0.0,
                "matches": []
            }
        
        # Calculate statistics
        matched_count = len(matches)
        total_count = len(tob_benefits)
        match_percentage = (matched_count / total_count) * 100 if total_count > 0 else 0.0
        average_confidence = sum(m["confidence_score"] for m in matches) / matched_count if matched_count > 0 else 0.0
        
        return {
            "total_tob_benefits": total_count,
            "matched_benefits": matched_count,
            "match_percentage": match_percentage,
            "average_confidence": average_confidence,
            "matches": matches
        }

