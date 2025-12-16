"""
Policy Holder Type Suggestion Service
Determines TargetGroupCategory based on product, number of members, and business rules

Policy Holder Types:
1. SME Group: 10 members (minimum of 3 Employees) upto 300 members
2. MicroGroupMGN
3. Micro Group (3 employees to 9 members)
4. Individual
5. SME Group: 10 members (minimum of 10 Employees or 30 members) upto 300 members
"""
from typing import Optional, Dict, Any
import re


class PolicyHolderTypeService:
    """Service to suggest policy holder type (TargetGroupCategory)"""
    
    # HealthInsurancePlanTargetGroupCategory mapping (aligned with backend enum)
    CATEGORY_LABELS = {
        0: "SME Group: 10 members (minimum of 3 employees) up to 300 members",
        1: "Individual",
        2: "All",
        3: "Medium Group (10 employees to 70 members)",
        4: "Micro Group (3 employees to 9 members)",
        5: "Corporate",
        6: "SME Group (Minimum of 10 employees or 30 members, up to 300 members)",
        7: "Micro Group (3 to 9 employees or below 30 members) - MGN",
    }
    
    @classmethod
    def _build_response(cls, category: int, reason: str, confidence: str = "high") -> Dict[str, Any]:
        """Small helper to keep payloads consistent"""
        return {
            "target_group_category": category,
            "policy_holder_type": cls.CATEGORY_LABELS.get(category, "Unknown"),
            "policy_holder_type_id": category,
            "confidence": confidence,
            "reason": reason,
        }
    
    @classmethod
    def suggest_policy_holder_type(
        cls,
        num_members: Optional[int] = None,
        product: Optional[str] = None,
        detected_type: Optional[str] = None,
        tob_text: Optional[str] = None,
        company_name: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Suggest policy holder type (TargetGroupCategory) based on available information
        
        Args:
            num_members: Number of members/employees covered
            product: Product name (maxwell, maxflex, maxmed, maxglobal)
            detected_type: "individual" or "company" (from TOB detection)
            tob_text: Text content from TOB document
            company_name: Company name if available
            
        Returns:
            Dict with:
                - target_group_category: int (enum value from HealthInsurancePlanTargetGroupCategory)
                - policy_holder_type: str (label aligned to enum)
                - policy_holder_type_id: int (same as target_group_category)
                - confidence: str ("high", "medium", "low")
                - reason: str (explanation)
        """
        # RULE 1: Maxwell product → ALWAYS Individual
        if product and product.lower() == "maxwell":
            return cls._build_response(
                1,
                "Maxwell product always uses Individual policy holder type",
            )
        
        # RULE 2: Use number of members if explicitly provided (highest priority for non-Maxwell)
        if num_members is not None:
            # 1-2 members: treat as individual unless detected as company
            if num_members <= 2:
                if detected_type == "company":
                    return cls._build_response(
                        4,
                        f"{num_members} member(s) company policy - defaulting to Micro Group",
                        confidence="medium",
                    )
                return cls._build_response(
                    1,
                    f"{num_members} member(s) detected as Individual policy",
                )
            
            # Micro Group: 3-9 members
            if 3 <= num_members <= 9:
                # For Maxglobal/Neuron flavor, return the MGN category
                if product and product.lower() == "maxglobal":
                    return cls._build_response(
                        7,
                        f"{num_members} members - Micro Group MGN (3 to 9 employees or below 30 members)",
                    )
                # Check for explicit MicroGroupMGN text hints
                if tob_text and ("mgn" in tob_text.lower() or "microgroupmgn" in tob_text.lower()):
                    return cls._build_response(
                        7,
                        f"{num_members} members with MicroGroupMGN indicators",
                    )
                return cls._build_response(
                    4,
                    f"{num_members} members - Micro Group (3 employees to 9 members)",
                )
            
            # SME / Group: 10-300 members → Category 0 (SME Group)
            # Note: Category 3 (Medium Group) has 0 active plans, so we use Category 0 for all 10-300 members
            if 10 <= num_members <= 300:
                if product and product.lower() == "maxglobal":
                    return cls._build_response(
                        6,
                        f"{num_members} members - SME Group MGN (minimum of 10 employees or 30 members)",
                    )
                return cls._build_response(
                    0,
                    f"{num_members} members - SME Group (minimum of 3 employees) up to 300 members",
                )
            
            # Corporate for >300
            if num_members > 300:
                return cls._build_response(
                    5,
                    f"{num_members} members exceeds SME Group limit (300), defaulting to Corporate",
                    confidence="medium",
                )
        
        # RULE 3: Check TOB text keywords (only if member count not provided)
        if tob_text:
            tob_lower = tob_text.lower()
            
            # Check for Individual keywords
            individual_keywords = [
                "individual", "personal", "family plan", "individual policy",
                "personal policy", "individual & family"
            ]
            if any(keyword in tob_lower for keyword in individual_keywords):
                return cls._build_response(
                    1,
                    "TOB text contains individual/personal policy keywords",
                )
            
            # Check for MicroGroupMGN
            if "mgn" in tob_lower or "microgroupmgn" in tob_lower:
                return cls._build_response(
                    7,
                    "TOB text contains MicroGroupMGN keywords",
                )
            
            # Check for Micro Group keywords
            micro_keywords = ["micro group", "micro-group", "microgroup"]
            if any(keyword in tob_lower for keyword in micro_keywords):
                return cls._build_response(
                    4,
                    "TOB text contains 'micro group' keywords",
                )
            
            # Check for SME Group keywords
            sme_keywords = ["sme", "small and medium enterprise", "small business"]
            if any(keyword in tob_lower for keyword in sme_keywords):
                if ("minimum of 10" in tob_lower and "employees" in tob_lower) or "30 members" in tob_lower:
                    return cls._build_response(
                        6,
                        "TOB text contains SME Group (minimum of 10 Employees or 30 members) keywords",
                    )
                return cls._build_response(
                    0,
                    "TOB text contains SME Group keywords",
                )
        
        # RULE 4: Use detected_type if available
        if detected_type:
            if detected_type == "individual":
                return cls._build_response(
                    1,
                    "Detected as individual policy from TOB",
                    confidence="medium",
                )
            elif detected_type == "company":
                return cls._build_response(
                    0,
                    "Detected as company policy - defaulting to SME Group",
                    confidence="low",
                )
        
        # RULE 5: Default fallback
        return cls._build_response(
            0,
            "No sufficient information - defaulting to SME Group",
            confidence="low",
        )
    
    @classmethod
    def extract_member_count_from_tob(cls, tob_text: str) -> Optional[int]:
        """
        Try to extract number of members from TOB text
        
        Args:
            tob_text: Text content from TOB document
            
        Returns:
            Number of members if found, None otherwise
        """
        if not tob_text:
            return None
        
        tob_lower = tob_text.lower()
        
        # Patterns to look for:
        # - "X members"
        # - "X employees"
        # - "Number of members: X"
        # - "Total members: X"
        # - "Covered members: X"
        
        patterns = [
            r'(\d+)\s+members?',
            r'(\d+)\s+employees?',
            r'number\s+of\s+members?[:\s]+(\d+)',
            r'total\s+members?[:\s]+(\d+)',
            r'covered\s+members?[:\s]+(\d+)',
            r'members?[:\s]+(\d+)',
        ]
        
        for pattern in patterns:
            matches = re.findall(pattern, tob_lower, re.IGNORECASE)
            if matches:
                try:
                    count = int(matches[0])
                    # Sanity check: reasonable member count (1-1000)
                    if 1 <= count <= 1000:
                        return count
                except (ValueError, IndexError):
                    continue
        
        return None
