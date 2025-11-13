"""
LLM-enhanced recommendation service for intelligent plan matching
Uses LLM to understand context, business needs, and provide nuanced recommendations
"""
from typing import List, Dict, Any, Optional
from sqlalchemy.orm import Session
import json
from app.models.tob import TOBBenefit, TOB
from app.models.case import Case
from app.services.plan_matching_service import PlanMatchingService
from app.config import settings


class LLMRecommendationService:
    """
    Enhanced recommendation service using LLM for intelligent analysis
    
    This service:
    1. Uses deterministic matching to find candidate plans
    2. Uses LLM to analyze context and provide intelligent reasoning
    3. Generates human-readable justifications
    4. Considers business-specific factors
    """
    
    def __init__(self, plan_matcher: PlanMatchingService):
        self.plan_matcher = plan_matcher
        self.llm_client = self._initialize_llm_client()
    
    def _initialize_llm_client(self):
        """Initialize LLM client (OpenAI, Anthropic, or local model)"""
        # Check which LLM provider to use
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
        else:
            # Could add local model support (Ollama, etc.)
            return None
    
    def generate_ai_only_recommendation(
        self,
        db: Session,
        sql_server_db: Session,
        case: Case,
        tob_benefits: List[TOBBenefit],
        competitor_data: Optional[List[Dict[str, Any]]] = None,
        limit_plans: int = 20,
        network_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Generate recommendation using ONLY LLM analysis (no deterministic matching)
        
        Process:
        1. Get ALL active plans from SQL Server (optionally filtered by network)
        2. Prepare comprehensive context for LLM
        3. Use LLM to analyze ALL plans and recommend the best one
        4. Return LLM recommendation with full analysis
        
        Args:
            network_id: Optional network ID to filter plans by network
        """
        
        if not self.llm_client:
            raise ValueError("LLM client not available. Cannot generate AI-only recommendation.")
        
        # Get ALL active plans from SQL Server, optionally filtered by network
        all_plans = self.plan_matcher.product_service.get_all_plans(
            sql_server_db,
            network_id=network_id
        )
        
        if not all_plans:
            raise ValueError("No active plans found in database.")
        
        # Get plan details for all plans (limit to top N for LLM context size)
        plan_details_list = []
        for plan in all_plans[:limit_plans]:
            plan_details = self.plan_matcher.product_service.get_plan_with_details(sql_server_db, plan.ID)
            if plan_details:
                plan_details_list.append({
                    "plan": plan,
                    "plan_details": plan_details
                })
        
        if not plan_details_list:
            raise ValueError("No plan details found.")
        
        # Prepare comprehensive context for LLM
        context = self._prepare_full_llm_context(
            case=case,
            tob_benefits=tob_benefits,
            all_plans=plan_details_list,
            competitor_data=competitor_data
        )
        
        # Use LLM to analyze ALL plans and recommend
        llm_analysis = self._analyze_all_plans_with_llm(context)
        
        # Get the recommended plan based on LLM analysis
        recommended_plan_index = llm_analysis.get("recommended_plan_index", 0)
        if recommended_plan_index >= len(plan_details_list):
            recommended_plan_index = 0
        
        recommended_plan_data = plan_details_list[recommended_plan_index]
        
        # Build recommendation from LLM analysis
        recommendation = self._build_recommendation_from_llm(
            recommended_plan_data=recommended_plan_data,
            llm_analysis=llm_analysis,
            context=context
        )
        
        return recommendation
    
    def generate_intelligent_recommendation(
        self,
        db: Session,
        sql_server_db: Session,
        case: Case,
        tob_benefits: List[TOBBenefit],
        matching_plans: List[Dict[str, Any]],
        competitor_data: Optional[List[Dict[str, Any]]] = None
    ) -> Dict[str, Any]:
        """
        Generate intelligent recommendation using LLM analysis (with pre-filtered plans)
        
        Process:
        1. Get top matching plans (from deterministic matching)
        2. Prepare context for LLM (TOB benefits, plan details, case info)
        3. Use LLM to analyze and rank plans intelligently
        4. Generate contextual justifications
        5. Return enhanced recommendation
        """
        
        if not matching_plans:
            raise ValueError("No matching plans to analyze")
        
        # Prepare context for LLM
        context = self._prepare_llm_context(
            case=case,
            tob_benefits=tob_benefits,
            matching_plans=matching_plans,
            competitor_data=competitor_data
        )
        
        # Use LLM to analyze and provide recommendations
        if self.llm_client:
            llm_analysis = self._analyze_with_llm(context)
        else:
            # Fallback to deterministic analysis if LLM not available
            llm_analysis = self._fallback_analysis(matching_plans[0])
        
        # Enhance recommendation with LLM insights
        top_plan = matching_plans[0]
        enhanced_recommendation = self._enhance_recommendation(
            top_plan=top_plan,
            llm_analysis=llm_analysis,
            context=context
        )
        
        # Ensure plan_id is included
        if "plan_id" not in enhanced_recommendation:
            plan = top_plan.get("plan")
            if plan and hasattr(plan, 'ID'):
                enhanced_recommendation["plan_id"] = plan.ID
        
        return enhanced_recommendation
    
    def _prepare_full_llm_context(
        self,
        case: Case,
        tob_benefits: List[TOBBenefit],
        all_plans: List[Dict[str, Any]],
        competitor_data: Optional[List[Dict[str, Any]]] = None
    ) -> Dict[str, Any]:
        """Prepare comprehensive context for LLM analysis with ALL plans"""
        
        # Format TOB benefits
        tob_benefits_summary = []
        for benefit in tob_benefits:
            tob_benefits_summary.append({
                "name": benefit.benefit_name,
                "category": benefit.benefit_category,
                "limit": benefit.limit,
                "co_pay": benefit.co_pay,
                "deductible": benefit.deductible,
                "coverage_area": benefit.area_of_coverage
            })
        
        # Format ALL plans for LLM analysis
        plan_summaries = []
        for plan_data in all_plans:
            plan = plan_data["plan"]
            plan_details = plan_data["plan_details"]
            
            # Extract plan benefits
            plan_benefits_list = []
            plan_benefits = plan_details.get("benefits", [])
            for pb in plan_benefits[:10]:  # Limit to top 10 benefits per plan
                if hasattr(pb, 'Description'):
                    plan_benefits_list.append({
                        "description": pb.Description,
                        "limit": getattr(pb, 'Limit', None),
                        "co_pay": getattr(pb, 'CoPay', None)
                    })
            
            # Extract pricing
            prices = plan_details.get("prices", [])
            avg_price = None
            if prices and len(prices) > 0:
                price_amounts = [p.Amount for p in prices if hasattr(p, 'Amount')]
                if price_amounts:
                    avg_price = sum(price_amounts) / len(price_amounts)
            
            plan_summaries.append({
                "plan_id": plan.ID,
                "plan_name": plan.Name,
                "product_name": plan_details.get("product").Name if plan_details.get("product") and hasattr(plan_details.get("product"), 'Name') else None,
                "network": plan_details.get("network").Name if plan_details.get("network") and hasattr(plan_details.get("network"), 'Name') else None,
                "key_benefits": plan_benefits_list,
                "pricing": {
                    "premium_per_member": avg_price
                },
                "effective_from": str(plan.EffectiveFromDate) if hasattr(plan, 'EffectiveFromDate') else None,
                "effective_to": str(plan.EffectiveToDate) if hasattr(plan, 'EffectiveToDate') else None
            })
        
        context = {
            "case_info": {
                "case_id": case.case_id,
                "client_name": case.client_name,
                "status": case.status.value if hasattr(case.status, 'value') else str(case.status)
            },
            "current_benefits": tob_benefits_summary,
            "all_available_plans": plan_summaries,
            "competitor_data": competitor_data or []
        }
        
        return context
    
    def _prepare_llm_context(
        self,
        case: Case,
        tob_benefits: List[TOBBenefit],
        matching_plans: List[Dict[str, Any]],
        competitor_data: Optional[List[Dict[str, Any]]] = None
    ) -> Dict[str, Any]:
        """Prepare comprehensive context for LLM analysis"""
        
        # Format TOB benefits
        tob_benefits_summary = []
        for benefit in tob_benefits:
            tob_benefits_summary.append({
                "name": benefit.benefit_name,
                "category": benefit.benefit_category,
                "limit": benefit.limit,
                "co_pay": benefit.co_pay,
                "deductible": benefit.deductible,
                "coverage_area": benefit.area_of_coverage
            })
        
        # Format plan summaries (top 3-5)
        plan_summaries = []
        for plan_match in matching_plans[:5]:
            plan = plan_match["plan"]
            plan_details = plan_match["plan_details"]
            comparison = plan_match.get("benefit_comparison", {})
            
            plan_summaries.append({
                "plan_name": plan.Name,
                "product_name": plan_details.get("product").Name if plan_details.get("product") and hasattr(plan_details.get("product"), 'Name') else None,
                "network": plan_details.get("network").Name if plan_details.get("network") and hasattr(plan_details.get("network"), 'Name') else None,
                "match_score": plan_match.get("match_score", 0.0),
                "coverage_match": comparison.get("match_percentage", 0.0),
                "key_benefits": [
                    {
                        "name": match.get("tob_benefit").benefit_name if match.get("tob_benefit") and hasattr(match.get("tob_benefit"), 'benefit_name') else "N/A",
                        "match_confidence": match.get("confidence_score", 0.0)
                    }
                    for match in comparison.get("matches", [])[:5]
                ],
                "pricing": {
                    "premium_per_member": plan_details.get("prices", [None])[0].Amount if plan_details.get("prices") and len(plan_details.get("prices", [])) > 0 and hasattr(plan_details.get("prices")[0], 'Amount') else None
                }
            })
        
        context = {
            "case_info": {
                "case_id": case.case_id,
                "client_name": case.client_name,
                "status": case.status.value if hasattr(case.status, 'value') else str(case.status)
            },
            "current_benefits": tob_benefits_summary,
            "candidate_plans": plan_summaries,
            "competitor_data": competitor_data or []
        }
        
        return context
    
    def _analyze_all_plans_with_llm(self, context: Dict[str, Any]) -> Dict[str, Any]:
        """Use LLM to analyze ALL plans and provide intelligent recommendation"""
        
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        
        # Prepare prompt for all plans
        prompt = self._build_full_analysis_prompt(context)
        
        try:
            if llm_provider == 'openai':
                return self._call_openai(prompt)
            elif llm_provider == 'anthropic':
                return self._call_anthropic(prompt)
            else:
                raise ValueError("LLM provider not supported")
        except Exception as e:
            print(f"LLM analysis failed: {e}")
            raise
    
    def _analyze_with_llm(self, context: Dict[str, Any]) -> Dict[str, Any]:
        """Use LLM to analyze plans and provide intelligent recommendations"""
        
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        
        # Prepare prompt
        prompt = self._build_analysis_prompt(context)
        
        try:
            if llm_provider == 'openai':
                return self._call_openai(prompt)
            elif llm_provider == 'anthropic':
                return self._call_anthropic(prompt)
            else:
                return self._fallback_analysis(context["candidate_plans"][0] if context["candidate_plans"] else {})
        except Exception as e:
            print(f"LLM analysis failed: {e}. Using fallback.")
            return self._fallback_analysis(context["candidate_plans"][0] if context["candidate_plans"] else {})
    
    def _build_full_analysis_prompt(self, context: Dict[str, Any]) -> str:
        """Build comprehensive prompt for LLM analysis of ALL plans"""
        
        case_info = context["case_info"]
        current_benefits = context["current_benefits"]
        all_plans = context["all_available_plans"]
        competitor_data = context.get("competitor_data", [])
        
        competitor_text = ""
        if competitor_data:
            competitor_text = f"\n\nCOMPETITOR TOBs:\n{json.dumps(competitor_data, indent=2)}"
        
        prompt = f"""You are an expert health insurance broker. A client has uploaded their current TOB and competitor TOBs. 
Your task is to analyze ALL available plans and recommend the BEST plan for this client.

CLIENT INFORMATION:
- Case ID: {case_info.get('case_id', 'N/A')}
- Client Name: {case_info.get('client_name', 'N/A')}

CURRENT BENEFITS (from their existing TOB):
{json.dumps(current_benefits, indent=2)}
{competitor_text}

ALL AVAILABLE PLANS:
{json.dumps(all_plans, indent=2)}

TASK:
Analyze ALL plans above and recommend the BEST one. You must:
1. Compare each plan against the client's current benefits
2. Consider competitor offerings to ensure competitive recommendation
3. Identify which plan provides the best value and coverage
4. Consider pricing, benefits, network coverage, and suitability
5. Provide detailed reasoning for your recommendation

IMPORTANT:
- Return the index (0-based) of the recommended plan from the "all_available_plans" array
- Provide comprehensive analysis explaining WHY this plan is best
- Be specific about improvements, trade-offs, and value proposition

Provide your analysis in JSON format with:
{{
    "recommended_plan_index": 0,
    "confidence_score": 0.95,
    "key_reasons": [
        "Specific reason 1",
        "Specific reason 2",
        "Specific reason 3"
    ],
    "improvements": [
        "Specific improvement 1 over current plan",
        "Specific improvement 2 over current plan"
    ],
    "trade_offs": [
        "Any trade-offs to consider"
    ],
    "suitability_analysis": "Detailed explanation of why this plan is suitable for this client",
    "risk_assessment": "Any risks or concerns with this recommendation",
    "cost_analysis": "Detailed cost analysis and value proposition",
    "comparison_with_competitors": "How this plan compares to competitor offerings"
}}
"""
        return prompt
    
    def _build_analysis_prompt(self, context: Dict[str, Any]) -> str:
        """Build comprehensive prompt for LLM analysis"""
        
        case_info = context["case_info"]
        current_benefits = context["current_benefits"]
        candidate_plans = context["candidate_plans"]
        
        prompt = f"""You are an expert health insurance broker analyzing plans for a client.

CLIENT INFORMATION:
- Case ID: {case_info.get('case_id', 'N/A')}
- Client Name: {case_info.get('client_name', 'N/A')}
- Status: {case_info.get('status', 'N/A')}

CURRENT BENEFITS (from their existing TOB):
{json.dumps(current_benefits, indent=2)}

CANDIDATE PLANS:
{json.dumps(candidate_plans, indent=2)}

TASK:
Analyze these plans and provide an intelligent recommendation. Consider:
1. Which plan best matches their current benefits?
2. What are the key improvements or trade-offs?
3. What makes this plan suitable for their industry/company size?
4. Are there any risks or concerns?
5. What are the cost implications?

Provide your analysis in JSON format with:
{{
    "recommended_plan_index": 0,
    "confidence_score": 0.95,
    "key_reasons": [
        "Reason 1",
        "Reason 2"
    ],
    "improvements": [
        "Improvement 1",
        "Improvement 2"
    ],
    "trade_offs": [
        "Trade-off 1"
    ],
    "suitability_analysis": "Why this plan is suitable for this company",
    "risk_assessment": "Any risks or concerns",
    "cost_analysis": "Cost implications and value proposition"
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
                {"role": "system", "content": "You are an expert health insurance broker. Provide detailed, accurate analysis in JSON format."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.3,  # Lower temperature for more consistent, factual responses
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
            max_tokens=2000,
            temperature=0.3,
            messages=[
                {"role": "user", "content": prompt}
            ]
        )
        
        # Parse JSON from response
        content = response.content[0].text
        result = json.loads(content)
        return result
    
    def _fallback_analysis(self, plan_data: Dict[str, Any]) -> Dict[str, Any]:
        """Fallback analysis if LLM is not available"""
        return {
            "recommended_plan_index": 0,
            "confidence_score": plan_data.get("match_score", 0.7),
            "key_reasons": [
                "High coverage match with current benefits",
                "Competitive pricing",
                "Strong network coverage"
            ],
            "improvements": [],
            "trade_offs": [],
            "suitability_analysis": "Plan matches current benefit structure",
            "risk_assessment": "Standard risk profile",
            "cost_analysis": "Pricing is competitive"
        }
    
    def _build_recommendation_from_llm(
        self,
        recommended_plan_data: Dict[str, Any],
        llm_analysis: Dict[str, Any],
        context: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Build recommendation directly from LLM analysis (no deterministic matching)"""
        
        plan = recommended_plan_data["plan"]
        plan_details = recommended_plan_data["plan_details"]
        
        # Extract plan information
        product = plan_details.get("product")
        network = plan_details.get("network")
        prices = plan_details.get("prices", [])
        
        # Calculate average premium
        premium_per_member = None
        if prices and len(prices) > 0:
            price_amounts = [p.Amount for p in prices if hasattr(p, 'Amount')]
            if price_amounts:
                premium_per_member = sum(price_amounts) / len(price_amounts)
        
        # Build recommendation from LLM analysis
        recommendation = {
            "product_name": product.Name if product and hasattr(product, 'Name') else plan.Name,
            "network": network.Name if network and hasattr(network, 'Name') else None,
            "confidence_score": llm_analysis.get("confidence_score", 0.85),
            "coverage_match_percentage": None,  # LLM doesn't calculate this, it's holistic
            "cost_savings_percentage": None,  # Would need competitor premium data
            "premium_per_member": premium_per_member,
            "total_premium": None,  # Would need census data
            "justifications": llm_analysis.get("key_reasons", []),
            "highlights": llm_analysis.get("suitability_analysis", ""),
            "network_facilities_count": None,  # Would get from network data
            "plan_id": plan.ID,
            "product_id": product.ID if product and hasattr(product, 'ID') else None,
            "improvements": llm_analysis.get("improvements", []),
            "trade_offs": llm_analysis.get("trade_offs", []),
            "suitability_analysis": llm_analysis.get("suitability_analysis", ""),
            "risk_assessment": llm_analysis.get("risk_assessment", ""),
            "cost_analysis": llm_analysis.get("cost_analysis", ""),
            "comparison_with_competitors": llm_analysis.get("comparison_with_competitors", ""),
            "recommendation_type": "ai_only"
        }
        
        return recommendation
    
    def _enhance_recommendation(
        self,
        top_plan: Dict[str, Any],
        llm_analysis: Dict[str, Any],
        context: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Enhance recommendation with LLM insights"""
        
        # Get base recommendation from deterministic matching
        base_recommendation = self.plan_matcher.generate_recommendation_details(top_plan)
        
        # Ensure plan_id is in base_recommendation
        plan = top_plan.get("plan")
        if plan and hasattr(plan, 'ID') and "plan_id" not in base_recommendation:
            base_recommendation["plan_id"] = plan.ID
        
        # Enhance with LLM insights
        enhanced = {
            **base_recommendation,
            "llm_confidence": llm_analysis.get("confidence_score", base_recommendation["confidence_score"]),
            "intelligent_justifications": llm_analysis.get("key_reasons", []),
            "improvements": llm_analysis.get("improvements", []),
            "trade_offs": llm_analysis.get("trade_offs", []),
            "suitability_analysis": llm_analysis.get("suitability_analysis", ""),
            "risk_assessment": llm_analysis.get("risk_assessment", ""),
            "cost_analysis": llm_analysis.get("cost_analysis", ""),
            "recommendation_type": "llm_enhanced"
        }
        
        # Update highlights with LLM insights
        if llm_analysis.get("suitability_analysis"):
            enhanced["highlights"] = f"{base_recommendation.get('highlights', '')}\n\n{llm_analysis['suitability_analysis']}"
        
        # Combine justifications
        enhanced["justifications"] = base_recommendation.get("justifications", []) + llm_analysis.get("key_reasons", [])
        
        return enhanced

