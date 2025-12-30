"""
Service for suggesting plan variations based on user's TOB and plan ID
"""
from typing import List, Dict, Any, Optional, Set
from sqlalchemy.orm import Session
from sqlalchemy import text
from app.models.tob import TOBBenefit
from app.models.product import HealthInsurancePlan, HealthInsurancePlanCoverage


class PlanVariationService:
    """Service for matching TOB benefits to plan variations"""
    
    @staticmethod
    def get_plan_variations(
        sql_server_db: Session,
        plan_id: int
    ) -> List[Dict[str, Any]]:
        """
        Get all variation categories available for a plan
        
        Returns:
            List of variation categories with their benefits
        """
        variations = []
        
        # Get all variations using HealthInsurancePlanBenefit (same pattern as Annual Limit query)
        # This ensures we get all variation categories that have actual variation options
        # Fetch individual records to properly include names and descriptions
        query = text("""
            SELECT 
                a.CategoryID AS VariationCategoryID,
                c.VariationCategoryName,
                c.BenefitCategoryName,
                c.VariationGroupCategory,
                c.VariationCategorySequence,
                a.ID AS AddOnID,
                a.Name AS BenefitName,
                b.Description AS BenefitDescription,
                b.AdditionalPremium
            FROM dbo.HealthInsurancePlanBenefit b
            JOIN dbo.AddOns a ON b.AddOnsID = a.ID
            JOIN dbo.VariationBenefitCategory c ON a.CategoryID = c.ID
            WHERE b.HealthInsurancePlanID = :plan_id
              AND a.IsArchived = 0
              AND c.IsVariation = 1
              AND a.IsObsolete = 0
              AND b.IsAvailable = 1
            ORDER BY c.VariationCategorySequence, b.AdditionalPremium, a.Name
        """)
        
        result = sql_server_db.execute(query, {"plan_id": plan_id})
        
        # Track which variation categories we've found
        found_category_ids = set()
        # Group benefits by category
        category_benefits = {}
        
        for row in result:
            variation_category_id = row[0]
            if variation_category_id is None:
                continue
                
            found_category_ids.add(variation_category_id)
            
            # Initialize category if not exists
            if variation_category_id not in category_benefits:
                category_benefits[variation_category_id] = {
                    "variation_category_id": variation_category_id,
                    "variation_category_name": row[1],
                    "benefit_category_name": row[2],
                    "variation_group_category": row[3],
                    "variation_category_sequence": row[4],
                    "benefit_names": [],
                    "benefit_descriptions": []
                }
            
            # row[5] = AddOnID, row[6] = BenefitName, row[7] = BenefitDescription
            benefit_name = row[6] if row[6] else ""
            benefit_description = row[7] if row[7] else ""
            
            # Add to lists (avoid duplicates based on AddOnID)
            addon_id = row[5]
            # Check if this AddOnID already exists in the list
            existing_addon_ids = category_benefits[variation_category_id].get("_addon_ids", [])
            if addon_id not in existing_addon_ids:
                category_benefits[variation_category_id]["benefit_names"].append(benefit_name)
                category_benefits[variation_category_id]["benefit_descriptions"].append(benefit_description)
                if "_addon_ids" not in category_benefits[variation_category_id]:
                    category_benefits[variation_category_id]["_addon_ids"] = []
                category_benefits[variation_category_id]["_addon_ids"].append(addon_id)
        
        # Convert to final format
        for category_id, category_data in category_benefits.items():
            # Sort for consistent output - create list of tuples (name, description) for sorting
            name_desc_pairs = list(zip(category_data["benefit_names"], category_data["benefit_descriptions"]))
            name_desc_pairs.sort(key=lambda x: x[0])  # Sort by name
            
            # Unzip back to separate lists
            sorted_names, sorted_descriptions = zip(*name_desc_pairs) if name_desc_pairs else ([], [])
            
            # Remove temporary tracking field
            category_data.pop("_addon_ids", None)
            
            variations.append({
                "variation_category_id": category_data["variation_category_id"],
                "variation_category_name": category_data["variation_category_name"],
                "benefit_category_name": category_data["benefit_category_name"],
                "variation_group_category": category_data["variation_group_category"],
                "variation_category_sequence": category_data["variation_category_sequence"],
                "benefit_count": len(sorted_names),
                "benefit_names": list(sorted_names),
                "benefit_descriptions": list(sorted_descriptions)
            })
        
        # Also check for Annual Limit variations (in case they're stored differently)
        # This ensures Annual Limit is included even if the query above didn't catch it
        if 1 not in found_category_ids:
            annual_limit_variation = PlanVariationService.get_annual_limit_variation(sql_server_db, plan_id)
            if annual_limit_variation and annual_limit_variation.get("benefits"):
                benefit_names = [b.get("benefit_name", "") for b in annual_limit_variation.get("benefits", [])]
                benefit_descriptions = [b.get("benefit_description", "") for b in annual_limit_variation.get("benefits", [])]
                variations.append({
                    "variation_category_id": 1,
                    "variation_category_name": "Annual Limit",
                    "benefit_category_name": "Annual Limit",
                    "variation_group_category": 0,
                    "variation_category_sequence": 1,
                    "benefit_count": annual_limit_variation.get("benefit_count", 0),
                    "benefit_names": benefit_names,
                    "benefit_descriptions": benefit_descriptions
                })
        
        return variations
    
    @staticmethod
    def extract_variation_categories_from_tob(
        sql_server_db: Session,
        tob_benefits: List[TOBBenefit]
    ) -> Set[int]:
        """
        Extract variation categories from TOB benefits by matching benefit names
        
        Returns:
            Set of variation category IDs found in user's TOB
        """
        if not tob_benefits:
            return set()
        
        # Get all active benefits with their variation categories
        query = text("""
            SELECT 
                b.ID,
                b.Name,
                b.ConnectedToVariationCategory,
                c.BenefitCategoryName
            FROM dbo.Benefit b
            LEFT JOIN dbo.VariationBenefitCategory c ON b.CategoryID = c.ID
            WHERE b.IsArchived = 0 
              AND b.IsObsolete = 0
        """)
        
        result = sql_server_db.execute(query)
        benefit_map = {}
        
        for row in result:
            benefit_name = row[1].lower() if row[1] else ""
            if benefit_name:
                benefit_map[benefit_name] = {
                    "benefit_id": row[0],
                    "variation_category_id": row[2],
                    "category_name": row[3]
                }
        
        # Match TOB benefits to database benefits
        matched_variations = set()
        
        for tob_benefit in tob_benefits:
            tob_name = tob_benefit.benefit_name.lower() if tob_benefit.benefit_name else ""
            if not tob_name:
                continue
            
            # Direct match
            if tob_name in benefit_map:
                var_id = benefit_map[tob_name]["variation_category_id"]
                if var_id:
                    matched_variations.add(var_id)
                continue
            
            # Fuzzy match - check if TOB benefit name contains any benefit name
            for benefit_name, benefit_data in benefit_map.items():
                if benefit_name:
                    # Check if TOB benefit name contains database benefit name or vice versa
                    if benefit_name in tob_name or tob_name in benefit_name:
                        var_id = benefit_data["variation_category_id"]
                        if var_id:
                            matched_variations.add(var_id)
        
        return matched_variations
    
    @staticmethod
    def suggest_variations_for_plan(
        sql_server_db: Session,
        plan_id: int,
        tob_benefits: List[TOBBenefit]
    ) -> Dict[str, Any]:
        """
        Suggest plan variations based on user's TOB and plan ID
        
        Args:
            sql_server_db: SQL Server database session
            plan_id: Plan ID to check variations for
            tob_benefits: List of TOB benefits from user's document
        
        Returns:
            Dictionary with suggested variations and match details
        """
        # Get all variations available for this plan
        plan_variations = PlanVariationService.get_plan_variations(
            sql_server_db, plan_id
        )
        
        # Extract variation categories from user's TOB
        user_variation_categories = PlanVariationService.extract_variation_categories_from_tob(
            sql_server_db, tob_benefits
        )
        
        # Match user's variations with plan's available variations
        matched_variations = []
        unmatched_user_variations = []
        unmatched_plan_variations = []
        
        plan_variation_ids = {v["variation_category_id"] for v in plan_variations}
        
        # Find matches
        for user_var_id in user_variation_categories:
            if user_var_id in plan_variation_ids:
                # Find the variation details
                for plan_var in plan_variations:
                    if plan_var["variation_category_id"] == user_var_id:
                        matched_variations.append({
                            "variation_category_id": user_var_id,
                            "variation_category_name": plan_var["variation_category_name"],
                            "benefit_count": plan_var["benefit_count"],
                            "benefit_names": plan_var["benefit_names"],
                            "match_type": "matched"
                        })
                        break
            else:
                # User has variation but plan doesn't support it
                unmatched_user_variations.append(user_var_id)
        
        # Find plan variations not in user's TOB
        for plan_var in plan_variations:
            if plan_var["variation_category_id"] not in user_variation_categories:
                unmatched_plan_variations.append({
                    "variation_category_id": plan_var["variation_category_id"],
                    "variation_category_name": plan_var["variation_category_name"],
                    "benefit_count": plan_var["benefit_count"],
                    "benefit_names": plan_var["benefit_names"],
                    "match_type": "available_but_not_in_tob"
                })
        
        # Get variation category names for unmatched user variations
        if unmatched_user_variations:
            # Convert to tuple for SQL IN clause
            var_ids_tuple = tuple(unmatched_user_variations)
            query = text("""
                SELECT ID, VariationCategoryName
                FROM dbo.VariationBenefitCategory
                WHERE ID IN :var_ids
            """)
            result = sql_server_db.execute(
                query, 
                {"var_ids": var_ids_tuple}
            )
            unmatched_user_details = [
                {"variation_category_id": row[0], "variation_category_name": row[1]}
                for row in result
            ]
        else:
            unmatched_user_details = []
        
        return {
            "plan_id": plan_id,
            "matched_variations": matched_variations,
            "unmatched_user_variations": unmatched_user_details,
            "unmatched_plan_variations": unmatched_plan_variations,
            "summary": {
                "total_plan_variations": len(plan_variations),
                "total_user_variations": len(user_variation_categories),
                "matched_count": len(matched_variations),
                "match_percentage": (
                    len(matched_variations) / len(user_variation_categories) * 100
                    if user_variation_categories else 0
                )
            }
        }
    
    @staticmethod
    def get_variation_details_for_plan(
        sql_server_db: Session,
        plan_id: int,
        variation_category_id: int
    ) -> Optional[Dict[str, Any]]:
        """
        Get detailed information about a specific variation for a plan
        
        Returns:
            Detailed variation information including all benefits
        """
        # Special handling for Annual Limit (ID=1) - can be stored in HealthInsurancePlanBenefit table
        # Check both sources and combine results if needed
        annual_limit_benefits = []
        annual_limit_variation_name = None
        if variation_category_id == 1:
            annual_limit_variation = PlanVariationService.get_annual_limit_variation(sql_server_db, plan_id)
            if annual_limit_variation and annual_limit_variation.get("benefits"):
                annual_limit_benefits = annual_limit_variation.get("benefits", [])
                annual_limit_variation_name = annual_limit_variation.get("variation_category_name", "Annual Limit")
        
        query = text("""
            SELECT
                pb.HealthInsurancePlanID,
                pb.ID AS PlanCoverageID,
                pb.BenefitID,
                b.Name AS BenefitName,
                b.Description AS BenefitDescription,
                b.CategoryID,
                c.BenefitCategoryName,
                b.ConnectedToVariationCategory,
                b.CanCoverageRemoved,
                b.CoverNotCoverOnly,
                b.RelatedToAddOnsID,
                v.VariationCategoryName AS ConnectedVariationCategoryName,
                pb.IsCovered,
                pb.Note,
                pb.Sequence,
                plan_benefit.AdditionalPremium,
                plan_benefit.ID AS PlanBenefitID
            FROM dbo.HealthInsurancePlanCoverage pb
            JOIN dbo.Benefit b ON pb.BenefitID = b.ID
            JOIN dbo.VariationBenefitCategory c ON b.CategoryID = c.ID
            LEFT JOIN dbo.VariationBenefitCategory v ON b.ConnectedToVariationCategory = v.ID
            LEFT JOIN dbo.HealthInsurancePlanBenefit plan_benefit 
                ON plan_benefit.HealthInsurancePlanID = pb.HealthInsurancePlanID
                AND plan_benefit.AddOnsID = b.RelatedToAddOnsID
                AND plan_benefit.IsArchived = 0
                AND plan_benefit.IsAvailable = 1
            WHERE pb.HealthInsurancePlanID = :plan_id
              AND b.ConnectedToVariationCategory = :variation_category_id
              AND pb.IsArchived = 0
              AND b.IsArchived = 0
              AND b.IsObsolete = 0
            ORDER BY c.BenefitCategorySequence, b.Sequence, b.ID
        """)
        
        result = sql_server_db.execute(query, {
            "plan_id": plan_id,
            "variation_category_id": variation_category_id
        })
        
        benefits = []
        coverage_variation_name = None
        
        for row in result:
            if not coverage_variation_name:
                coverage_variation_name = row[11]  # ConnectedVariationCategoryName
            
            benefits.append({
                "plan_coverage_id": row[1],
                "benefit_id": row[2],
                "benefit_name": row[3],
                "benefit_description": row[4],
                "category_name": row[6],
                "is_covered": row[12],
                "note": row[13],
                "sequence": row[14],
                "additional_premium": row[15] if row[15] is not None else None,  # AdditionalPremium from HealthInsurancePlanBenefit
                "plan_benefit_id": row[16] if row[16] is not None else None  # PlanBenefitID
            })
        
        # For Annual Limit (ID=1), combine benefits from both sources if available
        if variation_category_id == 1:
            if annual_limit_benefits:
                # Combine benefits from both sources if both exist
                all_benefits = annual_limit_benefits + benefits if benefits else annual_limit_benefits
                final_variation_name = annual_limit_variation_name or coverage_variation_name or "Annual Limit"
                
                return {
                    "plan_id": plan_id,
                    "variation_category_id": variation_category_id,
                    "variation_category_name": final_variation_name,
                    "benefits": all_benefits,
                    "benefit_count": len(all_benefits)
                }
            elif benefits:
                # Only benefits from HealthInsurancePlanCoverage
                return {
                    "plan_id": plan_id,
                    "variation_category_id": variation_category_id,
                    "variation_category_name": coverage_variation_name or "Annual Limit",
                    "benefits": benefits,
                    "benefit_count": len(benefits)
                }
            else:
                # No benefits found in either source
                return None
        
        # For other variations, also check HealthInsurancePlanBenefit table
        # Some variations might be stored there (similar to Annual Limit)
        benefit_variations = []
        if variation_category_id != 1:
            benefit_query = text("""
                SELECT
                    pb.ID AS PlanBenefitID,
                    pb.AddOnsID,
                    pb.Description,
                    pb.AdditionalPremium,
                    a.Name AS AddOnName,
                    a.CategoryID
                FROM dbo.HealthInsurancePlanBenefit pb
                JOIN dbo.AddOns a ON pb.AddOnsID = a.ID
                LEFT JOIN dbo.VariationBenefitCategory v ON a.CategoryID = v.ID
                WHERE pb.HealthInsurancePlanID = :plan_id
                  AND a.CategoryID = :variation_category_id
                  AND pb.IsArchived = 0
                  AND a.IsArchived = 0
                  AND a.IsObsolete = 0
                  AND pb.IsAvailable = 1
                ORDER BY pb.AdditionalPremium, pb.ID
            """)
            
            benefit_result = sql_server_db.execute(benefit_query, {
                "plan_id": plan_id,
                "variation_category_id": variation_category_id
            })
            
            for row in benefit_result:
                # Extract numeric value from description
                import re
                desc = row[2] or ""
                limit_value = None
                if desc:
                    normalized = desc.upper().replace(",", "").replace(".", "")
                    match = re.search(r'(\d+)', normalized)
                    if match:
                        try:
                            limit_value = float(match.group(1))
                        except:
                            pass
                
                benefit_variations.append({
                    "plan_coverage_id": 0,  # Not from HealthInsurancePlanCoverage
                    "plan_benefit_id": row[0],
                    "benefit_id": row[1],  # AddOnsID
                    "benefit_name": row[4] or row[2] or "Variation",
                    "benefit_description": row[2],
                    "category_name": coverage_variation_name or f"Variation {variation_category_id}",
                    "is_covered": True,
                    "note": None,
                    "sequence": 0,
                    "additional_premium": row[3] if row[3] is not None else None,
                    "limit_value": limit_value
                })
        
        # Combine benefits from both sources
        all_benefits = benefits + benefit_variations
        
        # Return if we have benefits from either source
        if not all_benefits:
            return None
        
        return {
            "plan_id": plan_id,
            "variation_category_id": variation_category_id,
            "variation_category_name": coverage_variation_name or f"Variation {variation_category_id}",
            "benefits": all_benefits,
            "benefit_count": len(all_benefits)
        }
    
    @staticmethod
    def get_annual_limit_variation(
        sql_server_db: Session,
        plan_id: int
    ) -> Optional[Dict[str, Any]]:
        """
        Get Annual Limit variation for a specific plan
        
        Annual Limit variations are stored as multiple HealthInsurancePlanBenefit entries
        with different AddOnsIDs. The limit values are in the Description field.
        
        Returns:
            Annual Limit variation details if available, None otherwise
        """
        import re
        
        def extract_numeric_value(text_str: Optional[str]) -> Optional[float]:
            """Extract numeric value from text like 'AED 250,000'"""
            if not text_str:
                return None
            normalized = text_str.upper().replace(",", "").replace(".", "")
            # Look for patterns like "AED250000", "250000", etc.
            match = re.search(r'(\d+)', normalized)
            if match:
                try:
                    return float(match.group(1))
                except:
                    return None
            return None
        
        # Get all Annual Limit plan benefits for this plan using accurate query
        # Annual Limit variations are stored as multiple HealthInsurancePlanBenefit entries
        # with different AddOnsIDs. Limit values are in the Description field.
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
              AND a.CategoryID = 1
              AND a.IsArchived = 0
              AND b.AdditionalPremium <> 0
              AND c.IsVariation = 1
              AND a.IsObsolete = 0
              AND b.IsAvailable = 1
            ORDER BY b.AdditionalPremium, b.ID
        """)
        
        result = sql_server_db.execute(query, {"plan_id": plan_id})
        rows = result.fetchall()
        
        if not rows:
            return None
        
        # Process benefits and extract limit values
        variations = []
        base_limit_benefit = None
        
        for row in rows:
            addon_id = row[0]
            plan_id_db = row[1]
            addon_name = row[2]
            description = row[3]
            category_id = row[4]
            variation_category_name = row[5]
            additional_premium = row[6] if row[6] is not None else 0.0
            is_percentage = bool(row[7]) if row[7] is not None else False
            is_reduction = bool(row[8]) if row[8] is not None else False
            plan_benefit_id = row[9]
            
            # Extract limit value from description
            limit_value = extract_numeric_value(description)
            if limit_value is None:
                # Try extracting from addon name
                limit_value = extract_numeric_value(addon_name)
            
            # All results from this query are variations (AdditionalPremium <> 0)
            # So we don't need to check for base limit
            if limit_value is not None or description:
                variations.append({
                    "plan_benefit_id": plan_benefit_id,
                    "addons_id": addon_id,
                    "description": description,
                    "limit_value": limit_value,
                    "additional_premium": additional_premium,
                    "addon_name": addon_name,
                    "is_percentage": is_percentage,
                    "is_reduction": is_reduction,
                    "is_base": False
                })
        
        # If we have variations, return them
        if variations:
            # Convert to benefit format similar to variation detail response
            benefits = []
            for var in variations:
                # Format note with limit value if available
                note_parts = []
                if var["limit_value"] is not None:
                    note_parts.append(f"Limit: {var['limit_value']:,.0f}")
                if var["additional_premium"] is not None:
                    note_parts.append(f"Premium: {var['additional_premium']}")
                note = ", ".join(note_parts) if note_parts else None
                
                benefits.append({
                    "plan_coverage_id": var["plan_benefit_id"],
                    "benefit_id": var["addons_id"],
                    "benefit_name": var["addon_name"] or "Annual Limit Variation",
                    "benefit_description": var["description"],
                    "category_name": "Annual Limit",
                    "is_covered": True,
                    "note": note,
                    "sequence": 1,
                    "limit_value": var["limit_value"],
                    "additional_premium": var["additional_premium"]
                })
            
            return {
                "plan_id": plan_id,
                "variation_category_id": 1,  # Annual Limit
                "variation_category_name": "Annual Limit",
                "benefits": benefits,
                "benefit_count": len(benefits),
                "base_limit_benefit": base_limit_benefit  # May be None if no base limit found
            }
        
        return None
    
    @staticmethod
    def compare_variation_with_tob(
        sql_server_db: Session,
        plan_id: int,
        variation_category_id: int,
        tob_benefit_pointers: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Compare a variation's benefits with TOB benefit pointers
        
        Returns:
            Dictionary with:
            - ai_recommended: bool
            - recommendation_reason: str
            - comparison_details: dict
        """
        import re
        import json
        
        def extract_numeric_value(text_str: Optional[str], prefer_currency: str = "AED") -> Optional[float]:
            """
            Extract numeric value from text, handling dictionaries and complex strings
            
            Args:
                text_str: Text string that may contain numeric values or be a JSON dict string
                prefer_currency: Preferred currency code (default: "AED")
            
            Returns:
                Numeric value (preferably in preferred currency) or None
            """
            if not text_str:
                return None
            
            # Try to parse as JSON dictionary first (for annual_limit with multiple currencies)
            if isinstance(text_str, str) and (text_str.strip().startswith('{') or 'USD' in text_str.upper() or 'AED' in text_str.upper()):
                try:
                    # Try to parse as JSON
                    if text_str.strip().startswith('{'):
                        parsed = json.loads(text_str)
                    else:
                        # Try to extract dictionary from string like "USD: 1000000; AED: 3672500"
                        parsed = {}
                        for part in text_str.split(';'):
                            if ':' in part:
                                key, value = part.split(':', 1)
                                key = key.strip().upper()
                                # Extract numeric value
                                num_match = re.search(r'(\d+)', value.replace(',', ''))
                                if num_match:
                                    parsed[key] = float(num_match.group(1))
                    
                    if isinstance(parsed, dict):
                        # Prefer AED, then USD, then first available
                        if prefer_currency.upper() in parsed:
                            return float(parsed[prefer_currency.upper()])
                        elif 'AED' in parsed:
                            return float(parsed['AED'])
                        elif 'USD' in parsed:
                            return float(parsed['USD'])
                        elif parsed:
                            # Return first numeric value
                            return float(list(parsed.values())[0])
                except:
                    pass
            
            # Extract numeric value from text (handle percentages, amounts, etc.)
            # Remove commas and handle decimal points
            normalized = text_str.upper().replace(",", "")
            
            # For percentages, extract the percentage value
            if '%' in normalized:
                # Look for patterns like "20%", "80% paid"
                pct_match = re.search(r'(\d+(?:\.\d+)?)\s*%', normalized)
                if pct_match:
                    return float(pct_match.group(1))
            
            # Extract largest numeric value (for amounts like "AED 4,000,000" or "USD 20000 (AED 73450)")
            numbers = re.findall(r'(\d+(?:\.\d+)?)', normalized)
            if numbers:
                # Convert to floats and return the largest (usually the main amount)
                num_values = [float(n) for n in numbers]
                return max(num_values)
            
            return None
        
        # Get variation details
        variation_details = PlanVariationService.get_variation_details_for_plan(
            sql_server_db, plan_id, variation_category_id
        )
        
        if not variation_details:
            return {
                "ai_recommended": False,
                "recommendation_reason": "Variation not found",
                "comparison_details": {},
                "tob_value": None,
                "tob_numeric_value": None,
                "variation_values": None
            }
        
        variation_name = variation_details.get("variation_category_name", "")
        benefits = variation_details.get("benefits", [])
        
        # Map variation category names to TOB benefit pointer keys
        variation_to_tob_mapping = {
            "Annual Limit": "annual_limit",
            "Deductible / Excess on Consultation": "deductible_excess_on_consultation",
            "Co-Payment on Out Patient": "co_payment_on_out_patient",
            "Co-Payment on Pharmacy": "co_payment_on_pharmacy",
            "Pharmaceuticals/Drugs Sublimit": "pharmaceuticals_drugs_sublimit",
            "Hospital Accommodation": "hospital_accommodation",
            "Hospital Charges": "hospital_charges",
            "Health Check": "health_check",
            "Health Check - Co-Payment": "health_check_co_payment",
            "Dental": "dental",
            "Dental - Co-Payment": "dental_co_payment",
            "Dental - Major": "dental_major",
            "Alternative Medicine": "alternative_medicine",
            "Alternative Medicine - Co-Payment": "alternative_medicine_co_payment",
            "Maternity Limit": "maternity_limit",
            "Maternity Co-Pay OP": "maternity_co_pay_op",
            "Maternity Co-Pay IP": "maternity_co_pay_ip",
            "Psychiatry": "psychiatry",
            "Psychiatry - Co-Payment": "psychiatry_co_payment",
            "Optical": "optical",
            "Optical - Lenses": "optical_lenses",
            "Optical - Frames & Contact Lenses": "optical_frames_contact_lenses",
            "Optical - Co-Payment": "optical_co_payment",
            "Outpatient Physiotherapy": "outpatient_physiotherapy",
            "Pre-existing and Chronic Conditions": None  # No direct TOB mapping for this
        }
        
        # Get TOB key for this variation
        tob_key = variation_to_tob_mapping.get(variation_name)
        if not tob_key:
            # Some variations don't have TOB mappings (e.g., "Pre-existing and Chronic Conditions")
            # In this case, we can't compare, so return False
            return {
                "ai_recommended": False,
                "recommendation_reason": f"No TOB mapping found for variation: {variation_name}. This variation cannot be compared with TOB benefits.",
                "comparison_details": {
                    "variation_name": variation_name,
                    "reason": "no_tob_mapping"
                },
                "tob_value": None,
                "tob_numeric_value": None,
                "variation_values": None
            }
        
        # Extract variation values first (so we can show them even if TOB value is missing)
        variation_values = []
        for benefit in benefits:
            # Try to extract from limit_value
            if benefit.get("limit_value"):
                variation_values.append(benefit.get("limit_value"))
            # Try to extract from benefit_description
            elif benefit.get("benefit_description"):
                val = extract_numeric_value(benefit.get("benefit_description"))
                if val:
                    variation_values.append(val)
            # Try to extract from note
            elif benefit.get("note"):
                val = extract_numeric_value(benefit.get("note"))
                if val:
                    variation_values.append(val)
        
        # Get TOB value
        tob_value_text = tob_benefit_pointers.get(tob_key)
        if not tob_value_text:
            # Debug: Log what TOB keys are available
            import logging
            logger = logging.getLogger(__name__)
            available_keys = list(tob_benefit_pointers.keys()) if tob_benefit_pointers else []
            logger.debug(f"Variation '{variation_name}' (key: {tob_key}) not found in TOB. Available keys: {available_keys}")
            return {
                "ai_recommended": False,
                "recommendation_reason": f"No TOB value found for {variation_name} (looking for key: {tob_key}). Available keys: {', '.join(available_keys) if available_keys else 'none'}",
                "comparison_details": {
                    "tob_key": tob_key,
                    "available_tob_keys": available_keys,
                    "variation_values": variation_values
                },
                "tob_value": None,
                "tob_numeric_value": None,
                "variation_values": variation_values if variation_values else None
            }
        
        # Handle case where TOB value might be a dictionary or dict-like string
        # The LLM might return dicts directly, or _convert_to_string converts them to strings
        tob_value_for_extraction = tob_value_text
        
        # If it's already a dict, extract directly
        if isinstance(tob_value_text, dict):
            prefer_currency = "AED" if variation_name == "Annual Limit" else "USD"
            if prefer_currency in tob_value_text:
                tob_numeric_value = float(tob_value_text[prefer_currency])
            elif 'AED' in tob_value_text:
                tob_numeric_value = float(tob_value_text['AED'])
            elif 'USD' in tob_value_text:
                tob_numeric_value = float(tob_value_text['USD'])
            elif tob_value_text:
                # Use first numeric value
                first_val = next(iter(tob_value_text.values()))
                tob_numeric_value = float(first_val) if isinstance(first_val, (int, float)) else extract_numeric_value(str(first_val))
            else:
                tob_numeric_value = None
        else:
            # Handle string format - might be "USD: 1000000; AED: 3672500" or "value: {...}"
            if isinstance(tob_value_text, str) and ('value:' in tob_value_text.lower()):
                # Extract part after "value:" if present
                parts = tob_value_text.split('value:', 1)
                if len(parts) > 1:
                    tob_value_for_extraction = parts[1].strip()
            
            # Extract numeric value from TOB (prefer AED for annual limits)
            prefer_currency = "AED" if variation_name == "Annual Limit" else None
            tob_numeric_value = extract_numeric_value(tob_value_for_extraction, prefer_currency)
        
        # Compare: variation meets requirement if any variation value >= TOB value
        # (variation_values already extracted above)
        # For co-payments, lower is better (variation value <= TOB value)
        ai_recommended = False
        recommendation_reason = ""
        comparison_details = {
            "tob_value": tob_numeric_value,
            "tob_value_text": tob_value_text,
            "variation_values": variation_values,
            "variation_name": variation_name
        }
        
        # Check if this is a co-payment type (lower is better)
        is_copayment = "co-payment" in variation_name.lower() or "co_payment" in tob_key.lower()
        
        if tob_numeric_value is None:
            # Can't compare numeric values, check if variation exists
            ai_recommended = len(benefits) > 0
            recommendation_reason = f"Variation '{variation_name}' available" if ai_recommended else f"No benefits found for '{variation_name}'"
        else:
            # Compare numeric values
            if variation_values:
                if is_copayment:
                    # For co-payments, lower is better
                    min_variation_value = min(variation_values)
                    if min_variation_value <= tob_numeric_value:
                        ai_recommended = True
                        recommendation_reason = f"Variation '{variation_name}' meets requirement: {min_variation_value}% <= {tob_numeric_value}%"
                    else:
                        ai_recommended = False
                        recommendation_reason = f"Variation '{variation_name}' does not meet requirement: {min_variation_value}% > {tob_numeric_value}%"
                else:
                    # For limits, higher is better
                    max_variation_value = max(variation_values)
                    if max_variation_value >= tob_numeric_value:
                        ai_recommended = True
                        recommendation_reason = f"Variation '{variation_name}' meets requirement: {max_variation_value:,.0f} >= {tob_numeric_value:,.0f}"
                    else:
                        ai_recommended = False
                        recommendation_reason = f"Variation '{variation_name}' does not meet requirement: {max_variation_value:,.0f} < {tob_numeric_value:,.0f}"
            else:
                # No numeric values found in variation, cannot compare with TOB requirement
                # We have TOB requirement but plan value is unknown - be conservative
                ai_recommended = False
                recommendation_reason = f"Cannot compare: Plan variation value not specified. TOB requires: {tob_numeric_value:,.0f} ({tob_value_text}). Variation exists but amount not found in plan details. Please check plan documentation manually."
        
        return {
            "ai_recommended": ai_recommended,
            "recommendation_reason": recommendation_reason,
            "comparison_details": comparison_details,
            "tob_value": tob_value_text,  # Raw TOB value text
            "tob_numeric_value": tob_numeric_value,  # Extracted numeric value
            "variation_values": variation_values if variation_values else None  # Plan variation numeric values
        }
    
    @staticmethod
    def analyze_annual_limit_without_variation(
        sql_server_db: Session,
        plan_id: int,
        tob_annual_limit_value: float
    ) -> Dict[str, Any]:
        """
        Analyze Annual Limit when plan doesn't have Annual Limit variations
        
        Returns:
            Dictionary with analysis results
        """
        from app.api.products import _get_plan_annual_limits
        
        # Get plan base annual limit
        plan_limits = _get_plan_annual_limits(sql_server_db, [plan_id])
        plan_limit_data = plan_limits.get(plan_id)
        plan_base_limit = plan_limit_data.get("value") if plan_limit_data else None
        
        if plan_base_limit is None:
            return {
                "tob_requirement": tob_annual_limit_value,
                "plan_base_limit": None,
                "has_variations": False,
                "meets_requirement": None,
                "message": "Plan does not specify Annual Limit. Cannot verify if requirement is met.",
                "recommendation": "Contact plan provider to confirm Annual Limit coverage."
            }
        
        meets_requirement = plan_base_limit >= tob_annual_limit_value
        
        if meets_requirement:
            return {
                "tob_requirement": tob_annual_limit_value,
                "plan_base_limit": plan_base_limit,
                "has_variations": False,
                "meets_requirement": True,
                "message": f"Plan base Annual Limit ({plan_base_limit:,.0f}) meets TOB requirement ({tob_annual_limit_value:,.0f}). No variations needed.",
                "recommendation": None
            }
        else:
            return {
                "tob_requirement": tob_annual_limit_value,
                "plan_base_limit": plan_base_limit,
                "has_variations": False,
                "meets_requirement": False,
                "message": f"Plan base Annual Limit ({plan_base_limit:,.0f}) is lower than TOB requirement ({tob_annual_limit_value:,.0f}). No Annual Limit variations available to upgrade.",
                "recommendation": "This plan may not meet your Annual Limit requirement. Consider a different plan with Annual Limit variations."
            }

