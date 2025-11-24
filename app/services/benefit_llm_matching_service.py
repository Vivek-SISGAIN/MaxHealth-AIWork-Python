"""
LLM-based benefit matching service
Uses LLM to intelligently match user TOB benefits with broker plan benefits
and generate recommendations with detailed reasoning
"""
from typing import List, Dict, Any, Optional, Tuple
from sqlalchemy.orm import Session
import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import re
from app.models.tob import TOBBenefit
from app.models.product import HealthInsurancePlan, HealthInsurancePlanBenefit
from app.services.product_service import ProductService
from app.config import settings


class BenefitLLMMatchingService:
    """
    Service that uses LLM to match user TOB benefits with broker plan benefits
    and generate intelligent recommendations
    """
    
    def __init__(self):
        self.product_service = ProductService()
        self.llm_client = self._initialize_llm_client()
        self._annual_limit_keywords = [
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
    
    def _initialize_llm_client(self):
        """Initialize LLM client (OpenAI or Anthropic)"""
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        
        if llm_provider == 'openai':
            try:
                import openai
                import httpx
                api_key = getattr(settings, 'OPENAI_API_KEY', None)
                if not api_key:
                    print("Warning: OPENAI_API_KEY not set. LLM service will not be available.")
                    return None
                
                http_client = httpx.Client()
                client = openai.OpenAI(api_key=api_key, http_client=http_client)
                return client
            except ImportError:
                print("Warning: OpenAI not installed. Install with: pip install openai")
                return None
            except Exception as e:
                print(f"Warning: Failed to initialize OpenAI client: {e}")
                return None
        elif llm_provider == 'anthropic':
            try:
                import anthropic
                api_key = getattr(settings, 'ANTHROPIC_API_KEY', None)
                if not api_key:
                    print("Warning: ANTHROPIC_API_KEY not set. LLM service will not be available.")
                    return None
                return anthropic.Anthropic(api_key=api_key)
            except ImportError:
                print("Warning: Anthropic not installed. Install with: pip install anthropic")
                return None
            except Exception as e:
                print(f"Warning: Failed to initialize Anthropic client: {e}")
                return None
        return None

    def _extract_numeric_value(self, text: Optional[str]) -> Optional[float]:
        """Extract numeric amount from text such as 'USD 5,000,000' or '5M'."""
        if not text:
            return None

        value = text.upper().replace(",", "").strip()

        multiplier = 1
        if "MILLION" in value or value.endswith("M"):
            multiplier = 1_000_000
            value = value.replace("MILLION", "").rstrip("M").strip()
        elif "THOUSAND" in value or value.endswith("K"):
            multiplier = 1_000
            value = value.replace("THOUSAND", "").rstrip("K").strip()

        for currency in ["AED", "USD", "EUR"]:
            value = value.replace(currency, "").strip()

        match = re.search(r"(\d+(?:\.\d+)?)", value)
        if not match:
            return None

        try:
            return float(match.group(1)) * multiplier
        except ValueError:
            return None

    def _get_user_annual_limit(
        self,
        inpatient: List[Dict[str, Any]],
        outpatient: List[Dict[str, Any]]
    ) -> Optional[float]:
        """Determine required annual limit from user's TOB benefits."""
        max_limit = None
        for benefit in inpatient + outpatient:
            name = (benefit.get("benefit_name") or "").lower()
            details = (benefit.get("details") or "").lower()
            limit_text = benefit.get("limit") or ""
            text_candidates = [limit_text, benefit.get("details"), benefit.get("benefit_name")]

            is_annual = any(keyword in name or keyword in details for keyword in self._annual_limit_keywords)
            if not is_annual:
                continue

            for text_candidate in text_candidates:
                numeric_value = self._extract_numeric_value(text_candidate)
                if numeric_value:
                    if max_limit is None or numeric_value > max_limit:
                        max_limit = numeric_value
        return max_limit

    def _get_plan_annual_limit(self, plan) -> Tuple[Optional[float], Optional[str]]:
        """Infer annual limit for a plan by inspecting its benefits."""
        max_limit = None
        readable_text = None

        plan_benefits = getattr(plan, 'benefits', []) or []
        for benefit in plan_benefits:
            description = getattr(benefit, 'Description', '') or ''
            limit_value = getattr(benefit, 'Limit', None)

            desc_lower = description.lower()
            if not any(keyword in desc_lower for keyword in self._annual_limit_keywords):
                continue

            numeric_value = None
            if limit_value and float(limit_value) > 0:
                numeric_value = float(limit_value)
            else:
                numeric_value = self._extract_numeric_value(description)

            if numeric_value is not None:
                if max_limit is None or numeric_value > max_limit:
                    max_limit = numeric_value
                    readable_text = description.strip() or f"{numeric_value:,.0f}"

        return max_limit, readable_text
    
    def match_and_recommend(
        self,
        sql_server_db: Session,
        user_inpatient_benefits: List[Dict[str, Any]],
        user_outpatient_benefits: List[Dict[str, Any]],
        network_id: Optional[int] = None,
        limit_plans: int = 10
    ) -> Dict[str, Any]:
        """
        Match user benefits with broker plans and generate recommendations
        
        Args:
            sql_server_db: SQL Server database session
            user_inpatient_benefits: List of user's inpatient benefits from TOB
            user_outpatient_benefits: List of user's outpatient benefits from TOB
            network_id: Optional network ID to filter plans
            limit_plans: Maximum number of plans to analyze
        
        Returns:
            Dictionary with recommendations and matching details
        """
        if not self.llm_client:
            raise ValueError("LLM client not available. Please configure LLM settings.")
        
        user_annual_limit = self._get_user_annual_limit(user_inpatient_benefits, user_outpatient_benefits)

        # OPTIMIZATION: Get plans without relationships first (much faster query)
        all_plans = self.product_service.get_all_plans(
            sql_server_db,
            network_id=network_id,
            include_archived=False,
            load_relationships=False  # Don't load relationships yet
        )
        
        if not all_plans:
            raise ValueError("No active plans found in database.")
        
        # ACCURACY OPTIMIZATION: Pre-filter plans by annual limit BEFORE limiting count
        # This ensures we analyze the most relevant plans, not just the first N
        if user_annual_limit:
            # Get annual limits for all plans (lightweight query)
            from app.api.products import _get_plan_annual_limits
            plan_ids = [p.ID for p in all_plans]
            plan_annual_limits = _get_plan_annual_limits(sql_server_db, plan_ids)
            
            # Filter plans that meet annual limit requirement
            eligible_plans = []
            for plan in all_plans:
                plan_limit_info = plan_annual_limits.get(plan.ID)
                plan_limit_value = plan_limit_info.get("value") if plan_limit_info else None
                
                # Include plan if it has no limit (unlimited) or limit >= user's limit
                if plan_limit_value is None or plan_limit_value >= user_annual_limit:
                    eligible_plans.append(plan)
            
            # If we have eligible plans, use them; otherwise use all plans (let LLM filter)
            if eligible_plans:
                all_plans = eligible_plans
                print(f"DEBUG: Pre-filtered {len(eligible_plans)} plans meeting annual limit requirement (>= {user_annual_limit:,.0f})")
        
        # ACCURACY OPTIMIZATION: Increase limit if we have many eligible plans
        # This ensures we don't miss good matches when there are many options
        adaptive_limit = limit_plans
        if len(all_plans) > limit_plans * 2:
            # If we have many plans, analyze slightly more to ensure accuracy
            adaptive_limit = min(limit_plans + 5, len(all_plans))
            print(f"DEBUG: Increased plan limit to {adaptive_limit} (from {limit_plans}) for better accuracy")
        
        # Limit plans BEFORE loading relationships (saves significant time)
        plans_to_analyze = all_plans[:adaptive_limit]
        
        # Load benefits only for the limited plan set (bulk query)
        from app.models.product import HealthInsurancePlanBenefit
        plan_ids_to_load = [p.ID for p in plans_to_analyze]
        if plan_ids_to_load:
            # Bulk load benefits for these plans
            all_benefits = sql_server_db.query(HealthInsurancePlanBenefit).filter(
                HealthInsurancePlanBenefit.HealthInsurancePlanID.in_(plan_ids_to_load),
                HealthInsurancePlanBenefit.IsArchived == False
            ).all()
            
            # Attach benefits to plans
            benefits_by_plan = {}
            for benefit in all_benefits:
                plan_id = benefit.HealthInsurancePlanID
                if plan_id not in benefits_by_plan:
                    benefits_by_plan[plan_id] = []
                benefits_by_plan[plan_id].append(benefit)
            
            # OPTIMIZATION: Bulk load products and networks
            product_ids = list(set([p.HealthInsuranceProductID for p in plans_to_analyze if p.HealthInsuranceProductID]))
            network_ids = list(set([p.HealthInsurancePlanNetworkID for p in plans_to_analyze if p.HealthInsurancePlanNetworkID]))
            
            products_dict = {}
            if product_ids:
                products = self.product_service.get_all_products(sql_server_db, include_archived=False)
                products_dict = {p.ID: p for p in products if p.ID in product_ids}
            
            networks_dict = {}
            if network_ids:
                from app.models.product import HealthInsurancePlanNetwork
                networks = sql_server_db.query(HealthInsurancePlanNetwork).filter(
                    HealthInsurancePlanNetwork.ID.in_(network_ids)
                ).all()
                networks_dict = {n.ID: n for n in networks}
            
            # Attach benefits, products, and networks to plan objects
            for plan in plans_to_analyze:
                plan.benefits = benefits_by_plan.get(plan.ID, [])
                plan.product = products_dict.get(plan.HealthInsuranceProductID) if plan.HealthInsuranceProductID else None
                plan.network = networks_dict.get(plan.HealthInsurancePlanNetworkID) if plan.HealthInsurancePlanNetworkID else None
        
        # OPTIMIZATION: Use preloaded relationships instead of calling get_plan_with_details
        # This avoids N+1 query problem (saves hundreds of database queries)
        plan_benefits_data = []
        for plan in plans_to_analyze:
            # Use preloaded relationships (already loaded with load_relationships=True)
            plan_benefits = [
                b for b in getattr(plan, 'benefits', [])
                if not getattr(b, 'IsArchived', False)
            ]
            
            if plan_benefits:  # Only process if plan has benefits
                inpatient_benefits, outpatient_benefits = self._categorize_plan_benefits(plan_benefits)
                
                plan_product = getattr(plan, 'product', None)
                plan_network = getattr(plan, 'network', None)

                plan_annual_limit, plan_annual_limit_text = self._get_plan_annual_limit(plan)
                # Note: Annual limit filtering already done earlier, but double-check for safety
                if user_annual_limit and plan_annual_limit is not None and plan_annual_limit < user_annual_limit:
                    continue
                
                plan_benefits_data.append({
                    "plan_id": plan.ID,
                    "plan_name": plan.Name,
                    "product_name": plan_product.Name if plan_product else None,
                    "network_name": plan_network.Name if plan_network else None,
                    "inpatient_benefits": inpatient_benefits,
                    "outpatient_benefits": outpatient_benefits,
                    "plan_annual_limit_value": plan_annual_limit,
                    "plan_annual_limit_text": plan_annual_limit_text,
                    "plan_details": {
                        "plan_id": plan.ID,
                        "plan_name": plan.Name,
                        "product_name": plan_product.Name if plan_product else None,
                        "network_name": plan_network.Name if plan_network else None
                    }
                })

        if not plan_benefits_data:
            raise ValueError("No eligible plans found after applying annual limit filter.")
        
        # OPTIMIZATION: Use smaller batches (1 plan) for faster LLM responses
        # Single plan batches are faster and avoid context length issues
        chunk_size = max(1, getattr(settings, 'LLM_PLAN_BATCH_SIZE', 1))
        max_workers = max(1, getattr(settings, 'LLM_BATCH_MAX_WORKERS', 5))  # More parallel workers for single-plan batches
        
        # ACCURACY OPTIMIZATION: Adaptive benefit limits - include more benefits for plans with many
        # This ensures we don't miss important benefits while maintaining performance
        for plan_data in plan_benefits_data:
            ip_benefits = plan_data["inpatient_benefits"]
            op_benefits = plan_data["outpatient_benefits"]
            
            # Adaptive limits: if plan has many benefits, include more (up to 12)
            # This maintains accuracy while controlling token usage
            ip_limit = min(12, max(10, len(ip_benefits) // 2)) if len(ip_benefits) > 10 else len(ip_benefits)
            op_limit = min(12, max(10, len(op_benefits) // 2)) if len(op_benefits) > 10 else len(op_benefits)
            
            plan_data["inpatient_benefits"] = ip_benefits[:ip_limit]
            plan_data["outpatient_benefits"] = op_benefits[:op_limit]
            
            # Truncate descriptions but preserve more detail (150 chars instead of 100)
            # This maintains accuracy while reducing tokens
            for benefit in plan_data["inpatient_benefits"] + plan_data["outpatient_benefits"]:
                desc = benefit.get("description", "")
                if desc and len(desc) > 150:  # Increased from 100 to 150 for better accuracy
                    benefit["description"] = desc[:150] + "..."
        
        plan_chunks = [
            plan_benefits_data[i:i + chunk_size]
            for i in range(0, len(plan_benefits_data), chunk_size)
        ]

        recommendations_list = []
        chunk_results = []

        def process_chunk(chunk):
            try:
                return self._llm_match_benefits(
                    user_inpatient_benefits=user_inpatient_benefits,
                    user_outpatient_benefits=user_outpatient_benefits,
                    plan_benefits_data=chunk
                )
            except Exception as e:
                error_msg = str(e)
                # If context length exceeded, try with smaller chunk
                if "context length" in error_msg.lower() or "maximum context length" in error_msg.lower():
                    print(f"DEBUG: Context length exceeded for chunk of {len(chunk)} plans, retrying with single plans")
                    # Process each plan individually
                    results = []
                    for single_plan in chunk:
                        try:
                            result = self._llm_match_benefits(
                                user_inpatient_benefits=user_inpatient_benefits,
                                user_outpatient_benefits=user_outpatient_benefits,
                                plan_benefits_data=[single_plan]
                            )
                            results.append(result)
                        except Exception as e2:
                            print(f"DEBUG: Failed to process plan {single_plan.get('plan_id')}: {e2}")
                            # Use fallback for this plan
                            fallback = self._fallback_matching(
                                user_inpatient_benefits, user_outpatient_benefits, [single_plan]
                            )
                            results.append(fallback)
                    # Merge results
                    if results:
                        merged = {"recommendations": [], "summary": {}}
                        for r in results:
                            merged["recommendations"].extend(r.get("recommendations", []))
                        return merged
                raise

        with ThreadPoolExecutor(max_workers=min(len(plan_chunks), max_workers)) as executor:
            future_to_chunk = {
                executor.submit(process_chunk, chunk): chunk
                for chunk in plan_chunks
            }
            for future in as_completed(future_to_chunk):
                try:
                    chunk_results.append(future.result())
                except Exception as exc:
                    print(f"Warning: LLM chunk analysis failed: {exc}")

        for chunk_result in chunk_results:
            recommendations_list.extend(chunk_result.get("recommendations", []))

        if not recommendations_list:
            return self._fallback_matching(user_inpatient_benefits, user_outpatient_benefits, plan_benefits_data)

        def sort_key(rec):
            annual_limit = rec.get("plan_annual_limit_value") or 0
            inpatient_score = rec.get("inpatient_match_score", 0)
            outpatient_score = rec.get("outpatient_match_score", 0)
            overall = rec.get("overall_match_score", 0)
            return (annual_limit, overall, inpatient_score + outpatient_score)

        recommendations_list.sort(key=sort_key, reverse=True)

        summary = {
            "best_plan_id": recommendations_list[0]["plan_id"],
            "best_plan_name": recommendations_list[0]["plan_name"],
            "overall_recommendation": recommendations_list[0].get("recommendation_reason", ""),
            "top_3_reasons": recommendations_list[0].get("key_advantages", [])[:3],
            "total_plans_analyzed": len(plan_benefits_data),
            "total_recommendations": len(recommendations_list)
        }

        return {
            "recommendations": recommendations_list,
            "summary": summary
        }
    
    def _categorize_plan_benefits(
        self,
        plan_benefits: List[HealthInsurancePlanBenefit]
    ) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """
        Categorize plan benefits into inpatient and outpatient
        Uses LLM to intelligently categorize if description is ambiguous
        """
        inpatient = []
        outpatient = []
        
        for benefit in plan_benefits:
            if not benefit.Description:
                continue
            
            benefit_dict = {
                "description": benefit.Description,
                "limit": benefit.Limit if benefit.Limit else None,
                "co_payment": benefit.CoPayment if benefit.CoPayment else None,
                "is_available": benefit.IsAvailable
            }
            
            # Simple keyword-based categorization
            desc_lower = benefit.Description.lower()
            
            # Inpatient keywords
            inpatient_keywords = [
                'inpatient', 'in-patient', 'hospitalization', 'room', 'accommodation',
                'surgery', 'surgeon', 'anesthesia', 'operating', 'icu', 'intensive care',
                'maternity', 'delivery', 'birth', 'newborn'
            ]
            
            # Outpatient keywords
            outpatient_keywords = [
                'outpatient', 'out-patient', 'consultation', 'physician', 'doctor visit',
                'diagnostic', 'lab', 'x-ray', 'pharmacy', 'pharmaceutical', 'medication',
                'physiotherapy', 'therapy', 'preventive', 'screening'
            ]
            
            is_inpatient = any(kw in desc_lower for kw in inpatient_keywords)
            is_outpatient = any(kw in desc_lower for kw in outpatient_keywords)
            
            if is_inpatient and not is_outpatient:
                inpatient.append(benefit_dict)
            elif is_outpatient and not is_inpatient:
                outpatient.append(benefit_dict)
            elif not is_inpatient and not is_outpatient:
                # Ambiguous - add to both for LLM to decide
                inpatient.append(benefit_dict)
                outpatient.append(benefit_dict)
            else:
                # Both keywords present - add to both
                inpatient.append(benefit_dict)
                outpatient.append(benefit_dict)
        
        return inpatient, outpatient
    
    def _serialize_plan_details(self, plan_details: Dict[str, Any]) -> Dict[str, Any]:
        """Convert plan_details ORM objects to serializable dictionaries"""
        serialized = {}
        
        # Serialize plan object
        plan = plan_details.get("plan")
        if plan:
            serialized["plan"] = {
                "id": plan.ID if hasattr(plan, 'ID') else None,
                "name": plan.Name if hasattr(plan, 'Name') else None,
                "description": plan.Description if hasattr(plan, 'Description') else None,
                "area_of_coverage": plan.AreaOfCoverage if hasattr(plan, 'AreaOfCoverage') else None,
                "effective_from": str(plan.EffectiveFromDate) if hasattr(plan, 'EffectiveFromDate') and plan.EffectiveFromDate else None,
                "effective_to": str(plan.EffectiveToDate) if hasattr(plan, 'EffectiveToDate') and plan.EffectiveToDate else None,
            }
        
        # Serialize product object
        product = plan_details.get("product")
        if product:
            serialized["product"] = {
                "id": product.ID if hasattr(product, 'ID') else None,
                "name": product.Name if hasattr(product, 'Name') else None,
                "description": product.Description if hasattr(product, 'Description') else None,
            }
        
        # Serialize network object
        network = plan_details.get("network")
        if network:
            serialized["network"] = {
                "id": network.ID if hasattr(network, 'ID') else None,
                "name": network.Name if hasattr(network, 'Name') else None,
            }
        
        # Serialize benefits list
        benefits = plan_details.get("benefits", [])
        serialized["benefits"] = []
        for benefit in benefits:
            serialized["benefits"].append({
                "id": benefit.ID if hasattr(benefit, 'ID') else None,
                "description": benefit.Description if hasattr(benefit, 'Description') else None,
                "limit": benefit.Limit if hasattr(benefit, 'Limit') else None,
                "co_payment": benefit.CoPayment if hasattr(benefit, 'CoPayment') else None,
                "is_available": benefit.IsAvailable if hasattr(benefit, 'IsAvailable') else None,
            })
        
        # Serialize coverages list
        coverages = plan_details.get("coverages", [])
        serialized["coverages"] = []
        for coverage in coverages:
            serialized["coverages"].append({
                "id": coverage.ID if hasattr(coverage, 'ID') else None,
                "area": coverage.Area if hasattr(coverage, 'Area') else None,
                "sequence": coverage.Sequence if hasattr(coverage, 'Sequence') else None,
            })
        
        # Serialize prices list
        prices = plan_details.get("prices", [])
        serialized["prices"] = []
        for price in prices:
            serialized["prices"].append({
                "id": price.ID if hasattr(price, 'ID') else None,
                "amount": float(price.Amount) if hasattr(price, 'Amount') and price.Amount else None,
                "age_group_id": price.AgeGroupID if hasattr(price, 'AgeGroupID') else None,
                "gender": price.Gender if hasattr(price, 'Gender') else None,
            })
        
        return serialized
    
    def _llm_match_benefits(
        self,
        user_inpatient_benefits: List[Dict[str, Any]],
        user_outpatient_benefits: List[Dict[str, Any]],
        plan_benefits_data: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """
        Use LLM to match user benefits with plan benefits and generate recommendations
        """
        # Prepare context for LLM
        context = {
            "user_inpatient_benefits": user_inpatient_benefits,
            "user_outpatient_benefits": user_outpatient_benefits,
            "available_plans": plan_benefits_data
        }
        
        # Build prompt
        prompt = self._build_matching_prompt(context)
        
        # Call LLM
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        
        try:
            if llm_provider == 'openai':
                analysis = self._call_openai(prompt)
            elif llm_provider == 'anthropic':
                analysis = self._call_anthropic(prompt)
            else:
                raise ValueError(f"Unsupported LLM provider: {llm_provider}")
        except Exception as e:
            print(f"LLM matching failed: {e}")
            # Fallback to simple matching
            return self._fallback_matching(user_inpatient_benefits, user_outpatient_benefits, plan_benefits_data)
        
        # Process LLM response and build recommendations
        recommendations = self._process_llm_analysis(analysis, plan_benefits_data)
        
        return recommendations
    
    def _build_matching_prompt(self, context: Dict[str, Any]) -> str:
        """Build comprehensive prompt for LLM benefit matching"""
        
        user_ip = context["user_inpatient_benefits"]
        user_op = context["user_outpatient_benefits"]
        plans = context["available_plans"]
        
        # ACCURACY OPTIMIZATION: Adaptive user benefit limits
        # Include more benefits if user has many (up to 18) to maintain accuracy
        ip_limit = min(18, max(15, len(user_ip))) if len(user_ip) > 15 else len(user_ip)
        op_limit = min(18, max(15, len(user_op))) if len(user_op) > 15 else len(user_op)
        
        user_ip_limited = user_ip[:ip_limit]
        user_op_limited = user_op[:op_limit]
        
        # Truncate descriptions but preserve more detail (120 chars) for accuracy
        for benefit in user_ip_limited + user_op_limited:
            for key in ["benefit_name", "limit", "details"]:
                val = benefit.get(key, "")
                if val and len(str(val)) > 120:  # Increased from 100 to 120 for better accuracy
                    benefit[key] = str(val)[:120] + "..."
        
        # OPTIMIZATION: Shorter prompt for faster processing
        prompt = f"""Match health insurance plans to client benefits. Score 0-100, rank best to worst.

CLIENT:
IP: {json.dumps(user_ip_limited)}
OP: {json.dumps(user_op_limited)}

PLANS ({len(plans)}):
{json.dumps(plans)}

PRIORITY: 1) Annual limit >= client's 2) IP match 3) OP match

JSON:
{{
    "plan_rankings": [
        {{
            "plan_id": 1,
            "plan_name": "Name",
            "overall_match_score": 85,
            "inpatient_match_score": 90,
            "outpatient_match_score": 80,
            "recommendation_reason": "Brief (max 80 chars)",
            "key_advantages": ["Adv1", "Adv2"],
            "key_concerns": []
        }}
    ],
    "summary": {{
        "best_plan_id": 1,
        "best_plan_name": "Name",
        "top_3_reasons": ["R1", "R2", "R3"]
    }}
}}
"""
        return prompt
    
    def _call_openai(self, prompt: str) -> Dict[str, Any]:
        """Call OpenAI API"""
        if not self.llm_client:
            raise ValueError("OpenAI client not initialized")
        
        # OPTIMIZATION: Use configured model (default is gpt-3.5-turbo which is fast)
        model = getattr(settings, 'OPENAI_MODEL', 'gpt-3.5-turbo')
        
        response = self.llm_client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "system",
                    "content": "You are an expert health insurance broker. Analyze benefits carefully and provide detailed, accurate matching analysis in JSON format."
                },
                {
                    "role": "user",
                    "content": prompt
                }
            ],
            temperature=0.2,  # Low temperature for consistent, factual analysis
            max_tokens=2000,  # OPTIMIZATION: Limit tokens for faster responses
            response_format={"type": "json_object"}
        )
        
        result = json.loads(response.choices[0].message.content)
        return result
    
    def _call_anthropic(self, prompt: str) -> Dict[str, Any]:
        """Call Anthropic Claude API"""
        if not self.llm_client:
            raise ValueError("Anthropic client not initialized")
        
        model = getattr(settings, 'ANTHROPIC_MODEL', 'claude-3-opus-20240229')
        
        response = self.llm_client.messages.create(
            model=model,
            max_tokens=4000,
            temperature=0.2,
            messages=[
                {
                    "role": "user",
                    "content": prompt
                }
            ]
        )
        
        # Parse JSON from response
        content = response.content[0].text
        # Extract JSON from response (handle markdown code blocks)
        if "```json" in content:
            content = content.split("```json")[1].split("```")[0].strip()
        elif "```" in content:
            content = content.split("```")[1].split("```")[0].strip()
        
        result = json.loads(content)
        return result
    
    def _process_llm_analysis(
        self,
        analysis: Dict[str, Any],
        plan_benefits_data: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Process LLM analysis and build structured recommendations"""
        
        rankings = analysis.get("plan_rankings", [])
        summary = analysis.get("summary", {})
        
        # Build recommendations list
        recommendations = []
        
        for ranking in rankings:
            plan_id = ranking.get("plan_id")
            
            # Find plan details
            plan_data = next((p for p in plan_benefits_data if p["plan_id"] == plan_id), None)
            if not plan_data:
                continue
            
            plan_details = plan_data["plan_details"]
            plan = plan_details.get("plan", {})
            product = plan_details.get("product", {})
            network = plan_details.get("network", {})
            prices = plan_details.get("prices", [])
            
            # Calculate average premium
            premium_per_member = None
            if prices and len(prices) > 0:
                # Handle both ORM objects and serialized dictionaries
                price_amounts = []
                for p in prices:
                    if isinstance(p, dict):
                        amount = p.get("amount")
                    else:
                        amount = p.Amount if hasattr(p, 'Amount') else None
                    if amount is not None:
                        price_amounts.append(float(amount))
                if price_amounts:
                    premium_per_member = sum(price_amounts) / len(price_amounts)
            
            recommendation = {
                "plan_id": plan_id,
                "plan_name": plan_data["plan_name"],
                "product_name": plan_data["product_name"],
                "network_name": plan_data["network_name"],
                "overall_match_score": ranking.get("overall_match_score", 0),
                "inpatient_match_score": ranking.get("inpatient_match_score", 0),
                "outpatient_match_score": ranking.get("outpatient_match_score", 0),
                "matching_benefits": ranking.get("matching_benefits", []),
                "missing_benefits": ranking.get("missing_benefits", []),
                "additional_benefits": ranking.get("additional_benefits", []),
                "recommendation_reason": ranking.get("recommendation_reason", ""),
                "key_advantages": ranking.get("key_advantages", []),
                "key_concerns": ranking.get("key_concerns", []),
                "premium_per_member": premium_per_member,
                "plan_details": {
                    "description": plan.get("description") if isinstance(plan, dict) else (plan.Description if plan and hasattr(plan, 'Description') else None),
                    "area_of_coverage": plan.get("area_of_coverage") if isinstance(plan, dict) else (plan.AreaOfCoverage if plan and hasattr(plan, 'AreaOfCoverage') else None),
                    "effective_from": plan.get("effective_from") if isinstance(plan, dict) else (str(plan.EffectiveFromDate) if plan and hasattr(plan, 'EffectiveFromDate') else None),
                    "effective_to": plan.get("effective_to") if isinstance(plan, dict) else (str(plan.EffectiveToDate) if plan and hasattr(plan, 'EffectiveToDate') else None)
                },
                "plan_annual_limit_value": plan_data.get("plan_annual_limit_value"),
                "plan_annual_limit_text": plan_data.get("plan_annual_limit_text")
            }
            
            recommendations.append(recommendation)
        
        # Build final response
        result = {
            "recommendations": recommendations,
            "summary": {
                "best_plan_id": summary.get("best_plan_id"),
                "best_plan_name": summary.get("best_plan_name"),
                "overall_recommendation": summary.get("overall_recommendation", ""),
                "top_3_reasons": summary.get("top_3_reasons", []),
                "total_plans_analyzed": len(plan_benefits_data),
                "total_recommendations": len(recommendations)
            }
        }
        
        return result
    
    def _fallback_matching(
        self,
        user_inpatient_benefits: List[Dict[str, Any]],
        user_outpatient_benefits: List[Dict[str, Any]],
        plan_benefits_data: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Fallback matching if LLM is not available"""
        
        recommendations = []
        
        for plan_data in plan_benefits_data:
            # Simple keyword matching
            plan_ip = plan_data["inpatient_benefits"]
            plan_op = plan_data["outpatient_benefits"]
            
            # Count matches
            ip_matches = 0
            op_matches = 0
            
            for user_benefit in user_inpatient_benefits:
                user_name = user_benefit.get("benefit_name", "").lower()
                for plan_benefit in plan_ip:
                    plan_desc = plan_benefit.get("description", "").lower()
                    if any(word in plan_desc for word in user_name.split() if len(word) > 3):
                        ip_matches += 1
                        break
            
            for user_benefit in user_outpatient_benefits:
                user_name = user_benefit.get("benefit_name", "").lower()
                for plan_benefit in plan_op:
                    plan_desc = plan_benefit.get("description", "").lower()
                    if any(word in plan_desc for word in user_name.split() if len(word) > 3):
                        op_matches += 1
                        break
            
            ip_score = (ip_matches / len(user_inpatient_benefits) * 100) if user_inpatient_benefits else 0
            op_score = (op_matches / len(user_outpatient_benefits) * 100) if user_outpatient_benefits else 0
            overall_score = (ip_score + op_score) / 2
            
            recommendations.append({
                "plan_id": plan_data["plan_id"],
                "plan_name": plan_data["plan_name"],
                "overall_match_score": overall_score,
                "inpatient_match_score": ip_score,
                "outpatient_match_score": op_score,
                "recommendation_reason": f"Basic keyword matching: {ip_matches} inpatient matches, {op_matches} outpatient matches"
            })
        
        # Sort by score
        recommendations.sort(key=lambda x: x["overall_match_score"], reverse=True)
        
        return {
            "recommendations": recommendations,
            "summary": {
                "best_plan_id": recommendations[0]["plan_id"] if recommendations else None,
                "best_plan_name": recommendations[0]["plan_name"] if recommendations else None,
                "overall_recommendation": "Fallback matching used (LLM not available)",
                "total_plans_analyzed": len(plan_benefits_data),
                "total_recommendations": len(recommendations)
            }
        }

