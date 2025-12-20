"""
LLM-based variation comparison service
Uses LLM to intelligently compare benefit pointers with plan variations
"""
from typing import List, Dict, Any, Optional
import json
from app.config import settings


class VariationLLMComparisonService:
    """
    Service that uses LLM to intelligently compare benefit pointers with plan variations
    """
    
    def __init__(self):
        self.llm_client = self._initialize_llm_client()
    
    def _initialize_llm_client(self):
        """Initialize LLM client (OpenAI or Anthropic)"""
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        
        if llm_provider == 'openai':
            try:
                import openai
                import httpx
                api_key = getattr(settings, 'OPENAI_API_KEY', None)
                if not api_key:
                    print("Warning: OPENAI_API_KEY not set. LLM comparison will not be available.")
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
                    print("Warning: ANTHROPIC_API_KEY not set. LLM comparison will not be available.")
                    return None
                return anthropic.Anthropic(api_key=api_key)
            except ImportError:
                print("Warning: Anthropic not installed. Install with: pip install anthropic")
                return None
            except Exception as e:
                print(f"Warning: Failed to initialize Anthropic client: {e}")
                return None
        return None
    
    def compare_benefit_with_variations(
        self,
        benefit_name: str,
        benefit_pointer_value: str,
        variations: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """
        Use LLM to compare a benefit pointer with plan variations
        
        Args:
            benefit_name: Name of the benefit (e.g., "Annual Limit", "Network")
            benefit_pointer_value: Value from TOB benefit pointer (e.g., "AED 5,000,000", "Royal (Within UAE)")
            variations: List of variation dictionaries with benefit information
            
        Returns:
            Dict with:
                - matches: List of variations that match (with ai_recommended flag)
                - best_match: The best matching variation
                - reasoning: LLM reasoning for the comparison
        """
        if not self.llm_client:
            # Fallback to simple matching if LLM not available
            return self._fallback_comparison(benefit_pointer_value, variations)
        
        try:
            prompt = self._build_comparison_prompt(benefit_name, benefit_pointer_value, variations)
            result = self._call_llm(prompt)
            return self._parse_llm_result(result, variations)
        except Exception as e:
            print(f"Warning: LLM comparison failed: {e}. Falling back to simple matching.")
            return self._fallback_comparison(benefit_pointer_value, variations)
    
    def _build_comparison_prompt(
        self,
        benefit_name: str,
        benefit_pointer_value: str,
        variations: List[Dict[str, Any]]
    ) -> str:
        """Build prompt for LLM comparison"""
        
        # Format variations for prompt
        variations_text = ""
        for i, var in enumerate(variations):
            variations_text += f"""
Variation {i + 1}:
- Benefit Name: {var.get('benefit_name', 'N/A')}
- Description: {var.get('benefit_description', 'N/A')}
- Note: {var.get('note', 'N/A')}
- Limit Value: {var.get('limit_value', 'N/A')}
- Additional Premium: {var.get('additional_premium', 'N/A')}
- Plan Coverage ID: {var.get('plan_coverage_id', 'N/A')}
- Benefit ID: {var.get('benefit_id', 'N/A')}
"""
        
        prompt = f"""You are an expert health insurance analyst. Your task is to compare a TOB benefit pointer with plan variations and determine which variations meet or exceed the requirement.

**Benefit Category:** {benefit_name}
**TOB Benefit Pointer Value (FULL TEXT - USE THIS COMPLETE CONTEXT):** {benefit_pointer_value}

**Available Plan Variations:**
{variations_text}

**Instructions:**
1. **CRITICAL:** Analyze the COMPLETE TOB benefit pointer text above. Do NOT rely on just numeric values - consider ALL context including:
   - Geographic coverage (e.g., "Within UAE", "Outside UAE", "Worldwide")
   - Coverage percentages and conditions (e.g., "100% covered", "Within Abu Dhabi - 100% covered, Outside Abu Dhabi - 90% covered")
   - Limits and sublimits (e.g., "AED 10,000", "USD 500,000")
   - Network information (e.g., "Royal (Within UAE), WW (Outside UAE)")
   - Any conditions or restrictions mentioned in the full text
2. Analyze each variation's description, note, and limit value
3. Determine which variations meet or exceed the TOB requirement based on the FULL context
4. For each matching variation, provide reasoning that references the specific parts of the TOB text
5. Select the BEST matching variation (prefer smallest that meets requirement, or best value)

**Comparison Rules:**
- For amounts/limits: Variation must be >= TOB requirement (consider currency and geographic scope)
- For percentages: Variation must be >= TOB percentage (consider geographic conditions if specified)
- For coverage status: "Covered" or "100% covered" meets any requirement
- For networks: Match network names intelligently (e.g., "Royal" matches "Royal Network", "Royal (Within UAE)")
- For geographic coverage: Consider location-specific conditions (e.g., "Within UAE: 100% Covered, Outside UAE: AED 10,000" means different coverage for different locations)
- For text descriptions: Use semantic understanding to match similar concepts
- Consider context and domain knowledge about health insurance
- **IMPORTANT:** When the TOB mentions multiple conditions (e.g., "Within UAE: X, Outside UAE: Y"), ensure variations meet ALL applicable conditions

**Response Format (JSON):**
{{
    "matches": [
        {{
            "variation_index": 0,
            "meets_requirement": true,
            "reasoning": "This variation meets the requirement because...",
            "is_best_match": false
        }}
    ],
    "best_match_index": 0,
    "overall_reasoning": "Summary of comparison and why the best match was selected"
}}

**Important:**
- Only mark variations as matches if they truly meet or exceed the TOB requirement
- The best match should be the smallest variation that meets the requirement (to minimize cost)
- If no variations meet the requirement, return empty matches array
- Be precise and conservative in your matching
"""
        
        return prompt
    
    def _call_llm(self, prompt: str) -> Dict[str, Any]:
        """Call LLM provider"""
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        
        if llm_provider == 'openai':
            return self._call_openai(prompt)
        elif llm_provider == 'anthropic':
            return self._call_anthropic(prompt)
        else:
            raise ValueError(f"LLM provider {llm_provider} not supported")
    
    def _call_openai(self, prompt: str) -> Dict[str, Any]:
        """Call OpenAI API"""
        if not self.llm_client:
            raise ValueError("OpenAI client not initialized")
        
        model = getattr(settings, 'OPENAI_MODEL', 'gpt-3.5-turbo')
        
        response = self.llm_client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "system",
                    "content": "You are an expert health insurance analyst. Analyze variations carefully and provide accurate matching analysis in JSON format."
                },
                {
                    "role": "user",
                    "content": prompt
                }
            ],
            temperature=0.2,
            max_tokens=2000,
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
            temperature=0.2,
            messages=[
                {"role": "user", "content": prompt}
            ]
        )
        
        content = response.content[0].text
        # Extract JSON from response
        import re
        json_match = re.search(r'\{.*\}', content, re.DOTALL)
        if json_match:
            result = json.loads(json_match.group())
        else:
            result = json.loads(content)
        
        return result
    
    def _parse_llm_result(
        self,
        llm_result: Dict[str, Any],
        variations: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Parse LLM result and mark variations accordingly"""
        matches = llm_result.get("matches", [])
        best_match_index = llm_result.get("best_match_index", None)
        
        # Mark variations with ai_recommended flag
        # IMPORTANT: Only ONE variation should be marked as ai_recommended=True (the best match)
        matched_variations = []
        best_variation = None
        
        # Build matched_variations list and track which original index each came from
        for match_info in matches:
            var_index = match_info.get("variation_index")
            if var_index is not None and 0 <= var_index < len(variations):
                variation = variations[var_index].copy()
                variation["ai_recommended"] = False  # Default to False
                variation["llm_reasoning"] = match_info.get("reasoning", "")
                variation["_original_index"] = var_index  # Track original index for best match lookup
                matched_variations.append(variation)
        
        # Mark only the best match as ai_recommended=True
        if best_match_index is not None and 0 <= best_match_index < len(variations):
            # Find the variation in matched_variations that corresponds to best_match_index
            for var in matched_variations:
                if var.get("_original_index") == best_match_index:
                    var["ai_recommended"] = True
                    best_variation = var
                    break
        else:
            # Fallback: use is_best_match flag, but ensure only one is marked
            best_marked_count = 0
            for match_info in matches:
                var_index = match_info.get("variation_index")
                is_best = match_info.get("is_best_match", False)
                if is_best and var_index is not None:
                    # Find the corresponding variation in matched_variations
                    for var in matched_variations:
                        if var.get("_original_index") == var_index:
                            if best_marked_count == 0:
                                var["ai_recommended"] = True
                                best_variation = var
                                best_marked_count += 1
                            else:
                                # Already marked one, ensure this one is False
                                var["ai_recommended"] = False
                            break
        
        # Clean up temporary tracking field
        for var in matched_variations:
            var.pop("_original_index", None)
        
        return {
            "matched_variations": matched_variations,
            "best_match": best_variation,
            "reasoning": llm_result.get("overall_reasoning", ""),
            "meets_requirement": len(matched_variations) > 0
        }
    
    def _fallback_comparison(
        self,
        benefit_pointer_value: str,
        variations: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Fallback to simple comparison if LLM not available"""
        # Simple fallback - return all variations with ai_recommended=False
        return {
            "matched_variations": [v.copy() for v in variations],
            "best_match": None,
            "reasoning": "LLM comparison not available, using fallback",
            "meets_requirement": False
        }

