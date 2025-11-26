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
        "Alternative Medicine",
        "Alternative Medicine - Co-Payment",
        "Maternity Limit",
        "Maternity Co-Pay OP",
        "Maternity Co-Pay IP",
        "Psychiatry",
        "Psychiatry - Co-Payment",
        "Optical",
        "Optical - Lenses",
        "Optical - Frames & Contact Lenses",
        "Optical - Co-Payment",
        "Outpatient Physiotherapy"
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
        
        # Limit text length to avoid token limits (keep first 25000 chars for comprehensive search)
        # Increased from 12000 to capture more content for exhaustive benefit extraction
        text_sample = pdf_text[:25000] if len(pdf_text) > 25000 else pdf_text
        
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

CRITICAL EXTRACTION PRINCIPLES:
1. EXHAUSTIVE SEARCH: Search the ENTIRE document thoroughly. Do not miss any benefits that exist.
2. SYNONYM AWARENESS: Look for synonyms, variations, alternative names, and related terms. Benefits may be phrased differently.
3. CONTEXT UNDERSTANDING: Understand context - a benefit might be mentioned in different sections (summary, detailed benefits, exclusions, etc.)
4. MULTIPLE MENTIONS: If a benefit appears multiple times, extract the most comprehensive information.
5. IMPLICIT INFORMATION: Extract information even if it's not explicitly labeled with the exact term.
6. NO MISSING BENEFITS: If a benefit category exists in the document, you MUST extract it. Only use null if the benefit is explicitly stated as "not covered", "excluded", or truly absent.

Extract these benefit pointers:
{pointers_list}

DETAILED EXTRACTION GUIDELINES WITH SYNONYMS AND VARIATIONS:

1. ANNUAL LIMIT:
   - Look for: "Annual Limit", "Annual Maximum", "Sum Insured", "Coverage Limit", "Policy Limit", "Yearly Limit", "Per Annum Limit", "Annual Coverage", "Maximum Benefit", "Total Sum Insured", "Aggregate Limit", "Per Policy Year", "PPPY", "Per Person Per Year"
   - Check: Overall limits, maximum coverage amounts, total benefits per year

2. NETWORK:
   - Look for: "Network", "Provider Network", "Panel", "Network Hospitals", "Network Providers", "Preferred Providers", "Panel Hospitals", "Network Name", "Insurance Network"
   - Check: Network names like MEDNET, NAS, MAXNET, NEXTCARE, CIGNA, DAMAN, ROYAL, WW (Worldwide), etc.
   - Extract: All network names mentioned, including different networks for different areas

2a. LOCAL NETWORK / TIER:
   - Look for: "Network Tier", "Tier", "Level", "Plan Tier", "Network Level", "Network Plan", "Local Network", "Network Code"
   - Check: Tier names like N1, N2, N3, N4, CN, GN, GN+, RN, RN1, RN2, RN3, SRN, Gold, Silver, Platinum, Diamond, Emerald, Green, Ruby, Pearl, Amber, Bronze, Blue, Jade, etc.
   - Extract: The specific tier/level name within the network (e.g., "N1" for DubaiCare, "CN" for NAS, "Gold" for Mednet)

3. AREA OF COVERAGE:
   - Look for: "Area of Coverage", "Geographical Coverage", "Coverage Area", "Service Area", "Territory", "Region", "Coverage Territory", "Geographic Scope", "Coverage Location"
   - Check: UAE, Dubai, Abu Dhabi, GCC, Worldwide, Regional, International, etc.
   - Extract: All geographical areas covered

4. DEDUCTIBLE / EXCESS ON CONSULTATION:
   - Look for: "Deductible", "Excess", "Co-insurance", "Co-pay", "Out-of-pocket", "Deductible on Consultation", "Excess on Consultation", "Consultation Deductible", "Consultation Excess", "OPD Deductible", "Outpatient Deductible"
   - Check: Consultation-specific deductibles, excess amounts, out-of-pocket limits

5. CO-PAYMENT ON OUT PATIENT:
   - Look for: "Co-payment", "Co-pay", "Co-insurance", "Outpatient Co-pay", "OP Co-pay", "OPD Co-pay", "Outpatient Co-insurance", "Outpatient Cost Sharing", "OP Cost Share", "Outpatient Percentage", "OP Percentage"
   - Check: Outpatient services, consultations, OPD services, clinic visits
   - Extract: Percentage or fixed amount for outpatient services

6. CO-PAYMENT ON PHARMACY:
   - Look for: "Pharmacy Co-pay", "Drug Co-pay", "Medication Co-pay", "Pharmacy Co-insurance", "Prescription Co-pay", "Pharmaceutical Co-pay", "Medicine Co-pay", "Drug Co-insurance", "Pharmacy Cost Share"
   - Check: Pharmacy benefits, drug coverage, medication costs, prescription drugs
   - Extract: Co-payment for pharmacy/drug purchases

7. PHARMACEUTICALS/DRUGS SUBLIMIT:
   - Look for: "Drug Sublimit", "Pharmaceutical Sublimit", "Medicine Limit", "Drug Limit", "Pharmacy Limit", "Prescription Limit", "Medication Sublimit", "Pharmaceutical Limit", "Drug Coverage Limit", "Medicine Coverage Limit"
   - Check: Specific limits for drugs, medications, pharmaceuticals, prescriptions

8. HOSPITAL ACCOMMODATION:
   - Look for: "Hospital Accommodation", "Room Type", "Accommodation", "Room Category", "Hospital Room", "Inpatient Room", "Room Charges", "Accommodation Charges", "Room and Board", "Private Room", "Semi-Private Room", "Standard Room", "Suite"
   - Check: Room types covered, accommodation limits, room charges

9. HOSPITAL CHARGES:
   - Look for: "Hospital Charges", "Inpatient Charges", "Hospital Services", "Inpatient Services", "Hospital Fees", "Inpatient Fees", "Hospital Costs", "Surgery Charges", "Operating Theatre", "Surgeon Fees", "Anesthetist Fees", "Consultant Fees", "Hospital Expenses"
   - Check: All charges covered during hospitalization, surgery, procedures

10. HEALTH CHECK:
    - Look for: "Health Check", "Health Screening", "Preventive Care", "Preventive Services", "Wellness Check", "Annual Checkup", "Routine Checkup", "Preventive Health", "Health Screening", "Preventive Examination", "Wellness Services", "Preventive Tests", "Screening Tests"
    - Check: Preventive care benefits, health screenings, annual checkups, vaccinations

11. HEALTH CHECK - CO-PAYMENT:
    - Look for: "Health Check Co-pay", "Preventive Co-pay", "Screening Co-pay", "Wellness Co-pay", "Checkup Co-pay", "Preventive Care Co-pay", "Health Screening Co-pay"
    - Check: Co-payment specifically for health checks/preventive services

12. DENTAL:
    - Look for: "Dental", "Dental Care", "Dental Services", "Dental Treatment", "Dental Benefits", "Oral Care", "Dental Coverage", "Dentistry", "Dental Procedures", "Dental Services Limit"
    - Check: General dental benefits, dental coverage limits, dental services included

13. DENTAL - CO-PAYMENT:
    - Look for: "Dental Co-pay", "Dental Co-insurance", "Dental Cost Share", "Dental Co-payment", "Dental Cost Sharing"
    - Check: Co-payment for dental services

14. DENTAL - MAJOR:
    - Look for: "Major Dental", "Major Dental Procedures", "Complex Dental", "Dental Surgery", "Major Dental Treatment", "Advanced Dental", "Dental Operations", "Major Dental Work"
    - Check: Major/complex dental procedures, dental surgery coverage

15. ALTERNATIVE MEDICINE:
    - Look for: "Alternative Medicine", "Complementary Medicine", "Traditional Medicine", "Ayurveda", "Homeopathy", "Acupuncture", "Chiropractic", "Naturopathy", "Herbal Medicine", "Alternative Therapy", "Complementary Therapy", "Traditional Therapy"
    - Check: All forms of alternative/complementary medicine coverage

16. ALTERNATIVE MEDICINE - CO-PAYMENT:
    - Look for: "Alternative Medicine Co-pay", "Complementary Medicine Co-pay", "Alternative Therapy Co-pay", "Traditional Medicine Co-pay"
    - Check: Co-payment for alternative medicine services

17. MATERNITY LIMIT:
    - Look for: "Maternity Limit", "Maternity Coverage", "Maternity Benefit", "Maternity Maximum", "Pregnancy Coverage", "Maternity Services Limit", "Maternity Care Limit", "Maternity Benefit Limit", "Prenatal Coverage", "Maternity Services"
    - Check: Maternity benefit limits, pregnancy coverage amounts, maternity care limits

18. MATERNITY CO-PAY OP:
    - Look for: "Maternity OP Co-pay", "Outpatient Maternity Co-pay", "Maternity Outpatient Co-pay", "Prenatal Co-pay", "Antenatal Co-pay", "Maternity OP Co-insurance", "Outpatient Maternity Cost Share"
    - Check: Co-payment for outpatient maternity services, prenatal visits

19. MATERNITY CO-PAY IP:
    - Look for: "Maternity IP Co-pay", "Inpatient Maternity Co-pay", "Maternity Inpatient Co-pay", "Delivery Co-pay", "Maternity IP Co-insurance", "Inpatient Maternity Cost Share", "Delivery Cost Share"
    - Check: Co-payment for inpatient maternity services, delivery charges

20. PSYCHIATRY:
    - Look for: "Psychiatry", "Psychiatric Services", "Mental Health", "Mental Health Services", "Psychiatric Treatment", "Psychiatric Care", "Mental Health Care", "Psychiatric Consultation", "Mental Health Treatment", "Psychiatric Therapy", "Behavioral Health"
    - Check: Psychiatry benefits, mental health coverage, psychiatric services limits

21. PSYCHIATRY - CO-PAYMENT:
    - Look for: "Psychiatry Co-pay", "Mental Health Co-pay", "Psychiatric Co-pay", "Psychiatry Co-insurance", "Mental Health Co-insurance", "Psychiatric Cost Share"
    - Check: Co-payment for psychiatry/mental health services

22. OPTICAL:
    - Look for: "Optical", "Vision Care", "Eye Care", "Optical Services", "Vision Services", "Eye Services", "Optical Benefits", "Vision Benefits", "Eye Care Benefits", "Optical Coverage", "Vision Coverage"
    - Check: General optical/vision care benefits

23. OPTICAL - LENSES:
    - Look for: "Lenses", "Eyeglass Lenses", "Prescription Lenses", "Optical Lenses", "Vision Lenses", "Corrective Lenses", "Lens Coverage", "Lens Benefits"
    - Check: Coverage for lenses specifically

24. OPTICAL - FRAMES & CONTACT LENSES:
    - Look for: "Frames", "Eyeglass Frames", "Contact Lenses", "Frames and Contact Lenses", "Eyewear", "Glasses Frames", "Contact Lens", "Frame Coverage", "Contact Lens Coverage"
    - Check: Coverage for frames and contact lenses

25. OPTICAL - CO-PAYMENT:
    - Look for: "Optical Co-pay", "Vision Co-pay", "Eye Care Co-pay", "Optical Co-insurance", "Vision Co-insurance", "Optical Cost Share"
    - Check: Co-payment for optical services

26. OUTPATIENT PHYSIOTHERAPY:
    - Look for: "Physiotherapy", "Physical Therapy", "Physiotherapy OP", "Outpatient Physiotherapy", "OP Physiotherapy", "Physical Therapy OP", "Outpatient Physical Therapy", "Physio OP", "Rehabilitation OP", "Physiotherapy Sessions", "Physical Therapy Sessions"
    - Check: Outpatient physiotherapy benefits, number of sessions, coverage limits

SEARCH STRATEGY:
- Read through ALL sections: Benefits Summary, Detailed Benefits, Coverage Details, Exclusions, Limitations, etc.
- Look for tables, lists, bullet points, and paragraphs
- Check headers, subheaders, and footnotes
- Look for both explicit mentions and implicit references
- Consider abbreviations and acronyms
- Check for benefits mentioned in different contexts (e.g., "covered", "included", "subject to", "up to", "limited to")

TOB Document Text:
{text}

Return your analysis in JSON format with the following structure:
{{
    "annual_limit": "value or null",
    "network": "value or null",
    "local_network": "value or null",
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
    "alternative_medicine": "value or null",
    "alternative_medicine_co_payment": "value or null",
    "maternity_limit": "value or null",
    "maternity_co_pay_op": "value or null",
    "maternity_co_pay_ip": "value or null",
    "psychiatry": "value or null",
    "psychiatry_co_payment": "value or null",
    "optical": "value or null",
    "optical_lenses": "value or null",
    "optical_frames_contact_lenses": "value or null",
    "optical_co_payment": "value or null",
    "outpatient_physiotherapy": "value or null"
}}

CRITICAL REMINDER:
- Extract EVERY benefit that exists in the document, even if phrased differently
- Use synonyms and variations to find benefits
- Only use null if the benefit is explicitly stated as "not covered", "excluded", "N/A", or truly absent from the document
- Be thorough and comprehensive - do not miss any benefits that are present in the PDF"""
        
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
    
    def _convert_to_string(self, value: Any) -> Optional[str]:
        """
        Convert value to string format, handling dictionaries and lists
        
        Args:
            value: Value to convert
            
        Returns:
            String representation or None
        """
        if value is None:
            return None
        
        if isinstance(value, dict):
            # Convert dictionary to readable string format
            parts = []
            for k, v in value.items():
                parts.append(f"{k}: {v}")
            return "; ".join(parts)
        
        if isinstance(value, list):
            # Convert list to comma-separated string
            return ", ".join(str(item) for item in value)
        
        if isinstance(value, (int, float)):
            return str(value)
        
        if isinstance(value, str):
            return value
        
        # Fallback: convert to string
        return str(value)
    
    def _normalize_result(self, result: Dict[str, Any]) -> Dict[str, Any]:
        """
        Normalize LLM result to ensure all pointers are present
        
        Args:
            result: Raw LLM result
            
        Returns:
            Normalized result with all pointers
        """
        normalized = {
            "annual_limit": self._convert_to_string(result.get("annual_limit")),
            "network": self._convert_to_string(result.get("network")),
            "local_network": self._convert_to_string(result.get("local_network")),
            "area_of_coverage": self._convert_to_string(result.get("area_of_coverage")),
            "deductible_excess_on_consultation": self._convert_to_string(result.get("deductible_excess_on_consultation")),
            "co_payment_on_out_patient": self._convert_to_string(result.get("co_payment_on_out_patient")),
            "co_payment_on_pharmacy": self._convert_to_string(result.get("co_payment_on_pharmacy")),
            "pharmaceuticals_drugs_sublimit": self._convert_to_string(result.get("pharmaceuticals_drugs_sublimit")),
            "hospital_accommodation": self._convert_to_string(result.get("hospital_accommodation")),
            "hospital_charges": self._convert_to_string(result.get("hospital_charges")),
            "health_check": self._convert_to_string(result.get("health_check")),
            "health_check_co_payment": self._convert_to_string(result.get("health_check_co_payment")),
            "dental": self._convert_to_string(result.get("dental")),
            "dental_co_payment": self._convert_to_string(result.get("dental_co_payment")),
            "dental_major": self._convert_to_string(result.get("dental_major")),
            "alternative_medicine": self._convert_to_string(result.get("alternative_medicine")),
            "alternative_medicine_co_payment": self._convert_to_string(result.get("alternative_medicine_co_payment")),
            "maternity_limit": self._convert_to_string(result.get("maternity_limit")),
            "maternity_co_pay_op": self._convert_to_string(result.get("maternity_co_pay_op")),
            "maternity_co_pay_ip": self._convert_to_string(result.get("maternity_co_pay_ip")),
            "psychiatry": self._convert_to_string(result.get("psychiatry")),
            "psychiatry_co_payment": self._convert_to_string(result.get("psychiatry_co_payment")),
            "optical": self._convert_to_string(result.get("optical")),
            "optical_lenses": self._convert_to_string(result.get("optical_lenses")),
            "optical_frames_contact_lenses": self._convert_to_string(result.get("optical_frames_contact_lenses")),
            "optical_co_payment": self._convert_to_string(result.get("optical_co_payment")),
            "outpatient_physiotherapy": self._convert_to_string(result.get("outpatient_physiotherapy"))
        }
        
        # Convert empty strings to None
        for key, value in normalized.items():
            if value == "" or value == "null" or value == "N/A" or value == "n/a":
                normalized[key] = None
        
        return normalized

