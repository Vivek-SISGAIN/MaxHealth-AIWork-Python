"""
LLM-based benefit matching service
Uses LLM to intelligently match user TOB benefits with broker plan benefits
and generate recommendations with detailed reasoning
"""
from typing import List, Dict, Any, Optional
from sqlalchemy.orm import Session
import json
from collections import defaultdict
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
    
    def _initialize_llm_client(self):
        """Initialize LLM client (OpenAI or Anthropic)"""
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        
        if llm_provider == 'openai':
            try:
                import openai
                api_key = getattr(settings, 'OPENAI_API_KEY', None)
                if not api_key:
                    print("Warning: OPENAI_API_KEY not set. LLM service will not be available.")
                    return None
                
                # Initialize OpenAI client with explicit error handling
                try:
                    # Try to create client without any proxy configuration
                    client = openai.OpenAI(api_key=api_key)
                    return client
                except TypeError as e:
                    if 'proxies' in str(e):
                        # Handle proxy-related initialization error
                        # This can happen due to httpx/OpenAI version compatibility
                        print(f"Warning: OpenAI client initialization issue (proxy compatibility): {e}")
                        print("Attempting to initialize with explicit http_client configuration...")
                        try:
                            import httpx
                            # Create httpx client without proxies
                            http_client = httpx.Client()
                            client = openai.OpenAI(api_key=api_key, http_client=http_client)
                            return client
                        except Exception as e2:
                            print(f"Warning: Failed to initialize OpenAI client with custom http_client: {e2}")
                            return None
                    else:
                        raise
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
        
        # Get all active plans from database with relationships preloaded (OPTIMIZATION)
        all_plans = self.product_service.get_all_plans(
            sql_server_db,
            network_id=network_id,
            include_archived=False,
            load_relationships=True  # Preload benefits, coverages, prices, product, network
        )
        
        if not all_plans:
            raise ValueError("No active plans found in database.")
        
        # Limit plans for analysis
        plans_to_analyze = all_plans[:limit_plans]
        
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
                
                plan_benefits_data.append({
                    "plan_id": plan.ID,
                    "plan_name": plan.Name,
                    "product_name": plan_product.Name if plan_product else None,
                    "network_name": plan_network.Name if plan_network else None,
                    "inpatient_benefits": inpatient_benefits,
                    "outpatient_benefits": outpatient_benefits,
                    "plan_details": {
                        "plan_id": plan.ID,
                        "plan_name": plan.Name,
                        "product_name": plan_product.Name if plan_product else None,
                        "network_name": plan_network.Name if plan_network else None
                    }
                })
        
        # Use LLM to match benefits and generate recommendations
        recommendations = self._llm_match_benefits(
            user_inpatient_benefits=user_inpatient_benefits,
            user_outpatient_benefits=user_outpatient_benefits,
            plan_benefits_data=plan_benefits_data
        )
         
        return recommendations
    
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
        
        prompt = f"""You are an expert health insurance broker. A client has provided their current benefits from their TOB (Table of Benefits). 
Your task is to analyze available broker plans and recommend the best matching plans with detailed reasoning.

CLIENT'S CURRENT BENEFITS:

INPATIENT BENEFITS:
{json.dumps(user_ip, indent=2)}

OUTPATIENT BENEFITS:
{json.dumps(user_op, indent=2)}

AVAILABLE BROKER PLANS:
{json.dumps(plans, indent=2)}

TASK:
1. For each broker plan, compare the plan's benefits with the client's current benefits
2. Identify which benefits match, which are better, and which are missing
3. Calculate a match score (0-100) for each plan based on:
   - Coverage match (how many client benefits are covered)
   - Value improvement (better limits, lower co-pays)
   - Missing benefits (what the client would lose)
4. Rank the plans from best to worst match
5. Provide detailed reasoning for each recommendation

IMPORTANT:
- Focus on actual benefit matching, not just keyword matching
- Consider benefit limits, co-pays, and coverage details
- Be specific about what makes each plan a good or bad match
- Consider both inpatient and outpatient benefits equally

Provide your analysis in JSON format with this structure:
{{
    "plan_rankings": [
        {{
            "plan_id": 1,
            "plan_name": "Plan Name",
            "overall_match_score": 85,
            "inpatient_match_score": 90,
            "outpatient_match_score": 80,
            "matching_benefits": [
                {{
                    "user_benefit": "Benefit name from user TOB",
                    "plan_benefit": "Matching benefit from plan",
                    "match_type": "exact|better|partial",
                    "improvements": "What's better in the plan",
                    "concerns": "Any concerns or missing features"
                }}
            ],
            "missing_benefits": [
                "List of user benefits not covered in this plan"
            ],
            "additional_benefits": [
                "List of plan benefits not in user's current TOB"
            ],
            "recommendation_reason": "Detailed explanation of why this plan is recommended",
            "key_advantages": [
                "Advantage 1",
                "Advantage 2"
            ],
            "key_concerns": [
                "Concern 1 if any"
            ]
        }}
    ],
    "summary": {{
        "best_plan_id": 1,
        "best_plan_name": "Plan Name",
        "overall_recommendation": "Overall recommendation summary",
        "top_3_reasons": [
            "Reason 1",
            "Reason 2",
            "Reason 3"
        ]
    }}
}}
"""
        return prompt
    
    def _call_openai(self, prompt: str) -> Dict[str, Any]:
        """Call OpenAI API"""
        if not self.llm_client:
            raise ValueError("OpenAI client not initialized")
        
        model = getattr(settings, 'OPENAI_MODEL', 'gpt-4-turbo-preview')
        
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
                }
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

