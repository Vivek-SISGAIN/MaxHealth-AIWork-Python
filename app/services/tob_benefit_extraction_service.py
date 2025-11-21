"""
TOB Benefit Extraction Service
Extracts specific benefit pointers from TOB PDFs using LLM
"""
from typing import Dict, Any, List, Optional
import json
import re
import fitz  # PyMuPDF

from app.config import settings


class TOBBenefitExtractionService:
    """Service for extracting specific benefit pointers from TOB documents using LLM"""
    
    # List of benefit pointers to extract
    BENEFIT_POINTERS = [
        "Annual Limit",
        "Network",
        "Area of Coverage",
        "Deductible / Excess on Consultation",
        "Co-Payment on Out Patient",
        "Co-Payment on Pharmacy",
        "Pharmaceuticals/Drugs Sublimit",
        "Hospital Accommodation",
        "Hospital Charges",
        "Health Check",
        "Health Check - Co-Payment",
        "Dental",
        "Dental - Co-Payment",
        "Dental - Major",
        "Alternative Medicine"
    ]
    
    def __init__(self):
        """Initialize service"""
        self.openai_client = None
        self.anthropic_client = None
    
    def _get_openai_client(self):
        """Get or initialize OpenAI client"""
        if self.openai_client is not None:
            return self.openai_client
        
        import openai
        api_key = getattr(settings, 'OPENAI_API_KEY', None)
        if not api_key:
            raise ValueError("OPENAI_API_KEY not set")
        
        try:
            import httpx
            http_client = httpx.Client()
            self.openai_client = openai.OpenAI(api_key=api_key, http_client=http_client)
        except ImportError:
            try:
                self.openai_client = openai.OpenAI(api_key=api_key)
            except TypeError:
                import httpx
                http_client = httpx.Client()
                self.openai_client = openai.OpenAI(api_key=api_key, http_client=http_client)
        
        return self.openai_client
    
    def _get_anthropic_client(self):
        """Get or initialize Anthropic client"""
        if self.anthropic_client is not None:
            return self.anthropic_client
        
        import anthropic
        api_key = getattr(settings, 'ANTHROPIC_API_KEY', None)
        if not api_key:
            raise ValueError("ANTHROPIC_API_KEY not set")
        
        self.anthropic_client = anthropic.Anthropic(api_key=api_key)
        return self.anthropic_client
    
    def extract_text_from_pdf(self, file_path: str) -> str:
        """
        Extract text from PDF file
        
        Args:
            file_path: Path to PDF file
            
        Returns:
            Extracted text from all pages
        """
        try:
            pdf_document = fitz.open(file_path)
            total_pages = len(pdf_document)
            
            # Extract text from all pages
            full_text = []
            for page_num in range(total_pages):
                page = pdf_document[page_num]
                page_text = page.get_text()
                if page_text.strip():
                    full_text.append(f"--- Page {page_num + 1} ---\n{page_text}")
            
            pdf_document.close()
            
            combined_text = "\n\n".join(full_text)
            
            if not combined_text.strip():
                raise ValueError("No text could be extracted from PDF. The PDF might be image-based.")
            
            return combined_text
            
        except Exception as e:
            raise ValueError(f"Failed to extract text from PDF: {str(e)}")
    
    def extract_benefit_pointers(self, file_path: str) -> Dict[str, Any]:
        """
        Extract specific benefit pointers from TOB PDF using LLM
        
        Args:
            file_path: Path to TOB PDF file
            
        Returns:
            Dictionary with extracted benefit pointers
        """
        # Extract text from PDF
        pdf_text = self.extract_text_from_pdf(file_path)
        
        # Limit text length to avoid token limits (keep first 12000 chars)
        text_sample = pdf_text[:12000] if len(pdf_text) > 12000 else pdf_text
        
        # Use LLM to extract benefit pointers
        llm_result = self._extract_with_llm(text_sample)
        
        return llm_result
    
    def _extract_with_llm(self, text: str) -> Dict[str, Any]:
        """
        Use LLM to extract specific benefit pointers from TOB text
        
        Args:
            text: Extracted text from PDF
            
        Returns:
            Dictionary with extracted benefit pointers
        """
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        llm_enabled = getattr(settings, 'LLM_ENABLED', True)
        
        if not llm_enabled:
            raise ValueError("LLM is not enabled. Set LLM_ENABLED=True in config.")
        
        # Build prompt for LLM
        prompt = self._build_extraction_prompt(text)
        
        try:
            if llm_provider == 'openai':
                result = self._call_openai_llm(prompt)
            elif llm_provider == 'anthropic':
                result = self._call_anthropic_llm(prompt)
            else:
                raise ValueError(f"LLM provider {llm_provider} not supported")
            
            return result
        except Exception as e:
            raise ValueError(f"LLM extraction failed: {str(e)}")
    
    def _build_extraction_prompt(self, text: str) -> str:
        """Build prompt for LLM to extract specific benefit pointers"""
        
        pointers_list = "\n".join([f"{i+1}. {pointer}" for i, pointer in enumerate(self.BENEFIT_POINTERS)])
        
        prompt = f"""You are an expert at extracting structured benefit information from health insurance Terms of Business (TOB) documents.

Analyze the TOB document text below and extract the following benefit pointers. For each pointer, extract the actual value or information from the document. If a pointer is not found or not applicable, set it to null.

Extract these benefit pointers:
{pointers_list}

IMPORTANT INSTRUCTIONS:
1. Do NOT use keyword matching - analyze the actual content and context
2. Extract the real values/information from the document text
3. For "Annual Limit" - look for overall annual limit, maximum coverage per year, or total sum insured
4. For "Network" - identify the network name (e.g., MEDNET, NAS, MAXNET, etc.)
5. For "Area of Coverage" - extract geographical coverage (e.g., UAE, Dubai, Abu Dhabi, Worldwide, etc.)
6. For "Deductible / Excess on Consultation" - find deductible or excess amounts specifically for consultations
7. For "Co-Payment on Out Patient" - find co-payment percentage or amount for outpatient services
8. For "Co-Payment on Pharmacy" - find co-payment percentage or amount for pharmacy/drugs
9. For "Pharmaceuticals/Drugs Sublimit" - find sublimit or limit specifically for drugs/pharmaceuticals
10. For "Hospital Accommodation" - find accommodation type and limits (e.g., private room, semi-private, etc.)
11. For "Hospital Charges" - find charges covered for hospital services
12. For "Health Check" - find health check/preventive care benefits and limits
13. For "Health Check - Co-Payment" - find co-payment for health checks
14. For "Dental" - find dental benefits and limits
15. For "Dental - Co-Payment" - find co-payment for dental services
16. For "Dental - Major" - find major dental procedures coverage
17. For "Alternative Medicine" - find alternative/complementary medicine coverage

TOB Document Text:
{text}

Return your analysis in JSON format with the following structure:
{{
    "annual_limit": "value or null",
    "network": "value or null",
    "area_of_coverage": "value or null",
    "deductible_excess_on_consultation": "value or null",
    "co_payment_on_out_patient": "value or null",
    "co_payment_on_pharmacy": "value or null",
    "pharmaceuticals_drugs_sublimit": "value or null",
    "hospital_accommodation": "value or null",
    "hospital_charges": "value or null",
    "health_check": "value or null",
    "health_check_co_payment": "value or null",
    "dental": "value or null",
    "dental_co_payment": "value or null",
    "dental_major": "value or null",
    "alternative_medicine": "value or null"
}}

Extract actual values from the document. If information is not found, use null. Be precise and extract the exact information as stated in the document."""
        
        return prompt
    
    def _call_openai_llm(self, prompt: str) -> Dict[str, Any]:
        """Call OpenAI LLM for extraction"""
        try:
            client = self._get_openai_client()
            model = getattr(settings, 'OPENAI_MODEL', 'gpt-4')
            
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": "You are an expert at extracting structured information from insurance documents. Always return valid JSON."},
                    {"role": "user", "content": prompt}
                ],
                temperature=0.1,
                response_format={"type": "json_object"},
                max_tokens=2000
            )
            
            result = json.loads(response.choices[0].message.content)
            return self._normalize_result(result)
        except Exception as e:
            raise ValueError(f"OpenAI API call failed: {str(e)}")
    
    def _call_anthropic_llm(self, prompt: str) -> Dict[str, Any]:
        """Call Anthropic Claude LLM for extraction"""
        try:
            client = self._get_anthropic_client()
            model = getattr(settings, 'ANTHROPIC_MODEL', 'claude-3-opus-20240229')
            
            response = client.messages.create(
                model=model,
                max_tokens=2000,
                temperature=0.1,
                messages=[
                    {"role": "user", "content": prompt}
                ]
            )
            
            content = response.content[0].text
            # Extract JSON from response
            json_match = re.search(r'\{.*\}', content, re.DOTALL)
            if json_match:
                result = json.loads(json_match.group())
            else:
                result = json.loads(content)
            
            return self._normalize_result(result)
        except Exception as e:
            raise ValueError(f"Anthropic API call failed: {str(e)}")
    
    def _normalize_result(self, result: Dict[str, Any]) -> Dict[str, Any]:
        """
        Normalize LLM result to ensure all pointers are present
        
        Args:
            result: Raw LLM result
            
        Returns:
            Normalized result with all pointers
        """
        normalized = {
            "annual_limit": result.get("annual_limit"),
            "network": result.get("network"),
            "area_of_coverage": result.get("area_of_coverage"),
            "deductible_excess_on_consultation": result.get("deductible_excess_on_consultation"),
            "co_payment_on_out_patient": result.get("co_payment_on_out_patient"),
            "co_payment_on_pharmacy": result.get("co_payment_on_pharmacy"),
            "pharmaceuticals_drugs_sublimit": result.get("pharmaceuticals_drugs_sublimit"),
            "hospital_accommodation": result.get("hospital_accommodation"),
            "hospital_charges": result.get("hospital_charges"),
            "health_check": result.get("health_check"),
            "health_check_co_payment": result.get("health_check_co_payment"),
            "dental": result.get("dental"),
            "dental_co_payment": result.get("dental_co_payment"),
            "dental_major": result.get("dental_major"),
            "alternative_medicine": result.get("alternative_medicine")
        }
        
        # Convert empty strings to None
        for key, value in normalized.items():
            if value == "" or value == "null" or value == "N/A" or value == "n/a":
                normalized[key] = None
        
        return normalized

