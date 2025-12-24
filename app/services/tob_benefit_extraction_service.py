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
        
        # Smart text extraction: prioritize benefits section
        text_sample = self._extract_benefits_section(pdf_text)
        
        # Use LLM to extract benefit pointers
        llm_result = self._extract_with_llm(text_sample)
        
        return llm_result
    
    def _extract_benefits_section(self, full_text: str) -> str:
        """
        Intelligently extract the benefits section from PDF text
        Prioritizes finding benefits tables and schedules
        
        Args:
            full_text: Full extracted text from PDF
            
        Returns:
            Text sample focusing on benefits section
        """
        # Keywords that indicate benefits section
        benefits_keywords = [
            "schedule of benefits",
            "benefits table",
            "section vi",
            "benefit",
            "coverage",
            "annual limit",
            "network",
            "co-pay",
            "co-payment",
            "deductible",
            "maternity",
            "inpatient",
            "outpatient"
        ]
        
        # Try to find benefits section
        text_lower = full_text.lower()
        benefits_start = -1
        
        # Look for section headers
        for keyword in benefits_keywords:
            pos = text_lower.find(keyword)
            if pos != -1:
                # Found a benefits-related section
                # Extract from 2000 chars before to ensure we get context
                start_pos = max(0, pos - 2000)
                # Extract up to 80000 chars to capture full benefits table (increased for models with large context windows)
                end_pos = min(len(full_text), pos + 80000)
                benefits_text = full_text[start_pos:end_pos]
                
                # If we found a substantial benefits section, use it
                if len(benefits_text) > 5000:
                    # Combine with beginning of document (for plan name, network info)
                    beginning = full_text[:15000]
                    return beginning + "\n\n--- BENEFITS SECTION ---\n\n" + benefits_text
        
        # If no specific section found, use intelligent sampling
        # Take beginning (plan info) + middle section (likely benefits) + end (exclusions might have benefit info)
        text_length = len(full_text)
        
        # For models with large context windows (128k+ tokens), we can use more text
        # Approx 1 token = 4 chars, so 100k chars ≈ 25k tokens (well within 128k limit)
        if text_length <= 100000:
            return full_text
        
        # Take first 20000 chars (plan info, network)
        beginning = full_text[:20000]
        
        # Take middle section (likely where benefits table is) - increased size
        middle_start = text_length // 3
        middle_end = min(text_length, middle_start + 80000)
        middle = full_text[middle_start:middle_end]
        
        return beginning + "\n\n--- MIDDLE SECTION ---\n\n" + middle
    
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
2. EXTRACT EXACT VALUES: When extracting benefits, include the EXACT values, amounts, percentages, limits, and conditions mentioned. Do NOT just say "Covered" - extract the specific details like "AED 2,500,000", "10% Co-pay", "15 sessions per year", "Up to AED 10,000", etc.
3. TABLE STRUCTURE AWARENESS: Benefits are often in tables with rows and columns. Read across rows to understand the full benefit details including limits, co-pays, and conditions.
4. SYNONYM AWARENESS: Look for synonyms, variations, alternative names, and related terms. Benefits may be phrased differently.
5. CONTEXT UNDERSTANDING: Understand context - a benefit might be mentioned in different sections (summary, detailed benefits, exclusions, etc.)
6. MULTIPLE MENTIONS: If a benefit appears multiple times, extract the most comprehensive information with all details.
7. IMPLICIT INFORMATION: Extract information even if it's not explicitly labeled with the exact term.
8. NO MISSING BENEFITS: If a benefit category exists in the document, you MUST extract it. Only use null if the benefit is explicitly stated as "not covered", "excluded", or truly absent.
9. COMBINE RELATED INFO: When a benefit has multiple aspects (e.g., "10% Coinsurance up to a maximum ceiling of AED 50"), extract the complete information.

Extract these benefit pointers:
{pointers_list}

DETAILED EXTRACTION GUIDELINES WITH SYNONYMS AND VARIATIONS:

1. ANNUAL LIMIT:
   - Look for: "Annual Limit", "Annual Maximum", "Sum Insured", "Coverage Limit", "Policy Limit", "Yearly Limit", "Per Annum Limit", "Annual Coverage", "Maximum Benefit", "Total Sum Insured", "Aggregate Limit", "Annual Aggregate Limit", "Per Policy Year", "PPPY", "Per Person Per Year"
   - Check: Overall limits, maximum coverage amounts, total benefits per year
   - Extract: The EXACT amount with currency (e.g., "AED 2,500,000", "AED 500,000/-")

2. NETWORK:
   - Look for: "Network", "Provider Network", "Panel", "Network Hospitals", "Network Providers", "Preferred Providers", "Panel Hospitals", "Network Name", "Insurance Network", "Medical Providers Network"
   - Check: Network names like MEDNET, NAS, MAXNET, NEXTCARE, CIGNA, DAMAN, ROYAL, WW (Worldwide), etc.
   - Extract: The EXACT network name(s) mentioned (e.g., "NAS General Network", "MEDNET", "NAS")

2a. LOCAL NETWORK / TIER:
   - Look for: "Network Tier", "Tier", "Level", "Plan Tier", "Network Level", "Network Plan", "Local Network", "Network Code"
   - Check: Tier names like N1, N2, N3, N4, CN, GN, GN+, RN, RN1, RN2, RN3, SRN, Gold, Silver, Platinum, Diamond, Emerald, Green, Ruby, Pearl, Amber, Bronze, Blue, Jade, etc.
   - Extract: The specific tier/level name within the network (e.g., "N1" for DubaiCare, "CN" for NAS, "Gold" for Mednet)

3. AREA OF COVERAGE:
   - Look for: "Area of Coverage", "Geographical Coverage", "Coverage Area", "Service Area", "Territory", "Region", "Coverage Territory", "Geographic Scope", "Coverage Location", "Geographical Limit"
   - Check: UAE, Dubai, Abu Dhabi, GCC, Worldwide, Regional, International, etc.
   - Extract: The EXACT geographical coverage mentioned (e.g., "Worldwide Excluding USA & Canada", "UAE", "Worldwide")
   - Note: If different coverage for different services (e.g., "Elective: Worldwide Excluding USA & Canada, Emergency: Worldwide"), extract both

4. DEDUCTIBLE / EXCESS ON CONSULTATION:
   - Look for: "Deductible", "Excess", "Co-insurance", "Co-pay", "Out-of-pocket", "Deductible on Consultation", "Excess on Consultation", "Consultation Deductible", "Consultation Excess", "OPD Deductible", "Outpatient Deductible", "Consultation Deductible (For any services other than maternity & Dental)"
   - Check: Consultation-specific deductibles, excess amounts, out-of-pocket limits
   - Extract: The EXACT deductible/co-insurance amount or percentage with any maximums (e.g., "10% Coinsurance up to a maximum ceiling of AED 50")

5. CO-PAYMENT ON OUT PATIENT:
   - Look for: "Co-payment", "Co-pay", "Co-insurance", "Outpatient Co-pay", "OP Co-pay", "OPD Co-pay", "Outpatient Co-insurance", "Outpatient Cost Sharing", "OP Cost Share", "Outpatient Percentage", "OP Percentage", "Co-Payment on Out Patient", "Out-patient Co-Insurance / Deductibles"
   - Check: Outpatient services, consultations, OPD services, clinic visits
   - Extract: The EXACT co-payment percentage or amount with any conditions (e.g., "10% Coinsurance", "20% Co-Insurance (On top of applied deductible inside Network)")

6. CO-PAYMENT ON PHARMACY:
   - Look for: "Pharmacy Co-pay", "Drug Co-pay", "Medication Co-pay", "Pharmacy Co-insurance", "Prescription Co-pay", "Pharmaceutical Co-pay", "Medicine Co-pay", "Drug Co-insurance", "Pharmacy Cost Share", "Pharmaceuticals Co-Insurance", "Co-Payment on Pharmacy"
   - Check: Pharmacy benefits, drug coverage, medication costs, prescription drugs
   - Extract: The EXACT co-payment percentage or amount (e.g., "Nil Co-insurance", "20% Co-Insurance")

7. PHARMACEUTICALS/DRUGS SUBLIMIT:
   - Look for: "Drug Sublimit", "Pharmaceutical Sublimit", "Medicine Limit", "Drug Limit", "Pharmacy Limit", "Prescription Limit", "Medication Sublimit", "Pharmaceutical Limit", "Drug Coverage Limit", "Medicine Coverage Limit"
   - Check: Specific limits for drugs, medications, pharmaceuticals, prescriptions

8. HOSPITAL ACCOMMODATION:
   - Look for: "Hospital Accommodation", "Room Type", "Accommodation", "Room Category", "Hospital Room", "Inpatient Room", "Room Charges", "Accommodation Charges", "Room and Board", "Private Room", "Semi-Private Room", "Standard Room", "Suite", "Accommodation (Upgrading up on patient request or in case of nonavailability of covered Room Type is at the expenses of insured member)", "In-patient cash benefit if Free of Charge treatment is taken free of charge at a Govt. Facility in UAE"
   - Check: Room types covered, accommodation limits, room charges
   - Extract: The EXACT room type and any limits (e.g., "Covered in Private Room", "Covered Up to AED 250 per night / Maximum of 7 days")

9. HOSPITAL CHARGES:
   - Look for: "Hospital Charges", "Inpatient Charges", "Hospital Services", "Inpatient Services", "Hospital Fees", "Inpatient Fees", "Hospital Costs", "Surgery Charges", "Operating Theatre", "Surgeon Fees", "Anesthetist Fees", "Consultant Fees", "Hospital Expenses"
   - Check: All charges covered during hospitalization, surgery, procedures

10. HEALTH CHECK:
    - Look for: "Health Check", "Health Screening", "Preventive Care", "Preventive Services", "Wellness Check", "Annual Checkup", "Routine Checkup", "Preventive Health", "Health Screening", "Preventive Examination", "Wellness Services", "Preventive Tests", "Screening Tests", "Annual Health Check Up"
    - Check: Preventive care benefits, health screenings, annual checkups, vaccinations
    - Extract: The EXACT limit and coverage details (e.g., "Covered up to AED 1,000", "Covered up to AED 1,000 with 10% Co-pay")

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
    - Look for: "Maternity Limit", "Maternity Coverage", "Maternity Benefit", "Maternity Maximum", "Pregnancy Coverage", "Maternity Services Limit", "Maternity Care Limit", "Maternity Benefit Limit", "Prenatal Coverage", "Maternity Services", "Minimum Maternity Benefit"
    - Check: Maternity benefit limits, pregnancy coverage amounts, maternity care limits
    - Extract: The EXACT maternity limits mentioned (e.g., "Normal: Covered up to AED 10,000, C-Section, Complications & Medically Necessary Terminations: AED 10,000", "Covered up to Annual Aggregate Limits")

18. MATERNITY CO-PAY OP:
    - Look for: "Maternity OP Co-pay", "Outpatient Maternity Co-pay", "Maternity Outpatient Co-pay", "Prenatal Co-pay", "Antenatal Co-pay", "Maternity OP Co-insurance", "Outpatient Maternity Cost Share", "Maternity Co-Pay OP", "Consultation Deductible for Maternity"
    - Check: Co-payment for outpatient maternity services, prenatal visits
    - Extract: The EXACT co-payment percentage or amount (e.g., "10% Coinsurance up to a maximum ceiling of AED 50")

19. MATERNITY CO-PAY IP:
    - Look for: "Maternity IP Co-pay", "Inpatient Maternity Co-pay", "Maternity Inpatient Co-pay", "Delivery Co-pay", "Maternity IP Co-insurance", "Inpatient Maternity Cost Share", "Delivery Cost Share", "Maternity Co-Pay IP", "Coinsurance"
    - Check: Co-payment for inpatient maternity services, delivery charges
    - Extract: The EXACT co-payment percentage or amount (e.g., "10%", "20% Co-Insurance over and above standard deductibles")

20. PSYCHIATRY:
    - Look for: "Psychiatry", "Psychiatric Services", "Mental Health", "Mental Health Services", "Psychiatric Treatment", "Psychiatric Care", "Mental Health Care", "Psychiatric Consultation", "Mental Health Treatment", "Psychiatric Therapy", "Behavioral Health", "Psychiatric Treatment (Out-Patient)", "Psychiatric Treatment (In-Patient)", "Psychological Counselling"
    - Check: Psychiatry benefits, mental health coverage, psychiatric services limits
    - Extract: The EXACT limits and coverage details (e.g., "Covered (upto max AED 5,000/-)", "20 days PMPY (following admission)")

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
    - Look for: "Physiotherapy", "Physical Therapy", "Physiotherapy OP", "Outpatient Physiotherapy", "OP Physiotherapy", "Physical Therapy OP", "Outpatient Physical Therapy", "Physio OP", "Rehabilitation OP", "Physiotherapy Sessions", "Physical Therapy Sessions", "Outpatient Physiotherapy", "Physio, Chemo, and Radio Therapy"
    - Check: Outpatient physiotherapy benefits, number of sessions, coverage limits
    - Extract: The EXACT limit and coverage details (e.g., "Covered up to a maximum of 15 sessions per year", "Covered")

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
- Extract EXACT VALUES: Include specific amounts, percentages, limits, session counts, and conditions - do NOT just say "Covered"
- Read tables carefully: Benefits in tables often have multiple columns - read across to get complete information
- Use synonyms and variations to find benefits
- Only use null if the benefit is explicitly stated as "not covered", "excluded", "N/A", or truly absent from the document
- Be thorough and comprehensive - do not miss any benefits that are present in the PDF
- When you see "Covered", look for additional details like limits, co-pays, conditions, or restrictions nearby

EXAMPLES OF GOOD EXTRACTIONS:
- Annual Limit: "AED 2,500,000/-" (NOT just "Covered")
- Network: "NAS General Network" (NOT just "Network")
- Co-Payment on Out Patient: "10% Coinsurance up to a maximum ceiling of AED 50" (NOT just "10%")
- Maternity Limit: "Normal: Covered up to AED 10,000, C-Section, Complications & Medically Necessary Terminations: AED 10,000" (NOT just "AED 10,000")
- Outpatient Physiotherapy: "Covered up to a maximum of 15 sessions per year" (NOT just "Covered")
- Health Check: "Covered up to AED 1,000 with 10% Co-pay" (NOT just "Covered")"""
        
        return prompt
    
    def _call_openai_llm(self, prompt: str) -> Dict[str, Any]:
        """Call OpenAI LLM for extraction"""
        try:
            client = self._get_openai_client()
            # Use model with large context window (gpt-4o or gpt-4-turbo have 128k tokens)
            model = getattr(settings, 'OPENAI_MODEL', 'gpt-4o')
            
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": "You are an expert at extracting structured information from insurance documents. Always return valid JSON with exact values and details."},
                    {"role": "user", "content": prompt}
                ],
                temperature=0.1,
                response_format={"type": "json_object"},
                max_tokens=3000
            )
            
            result = json.loads(response.choices[0].message.content)
            return self._normalize_result(result)
        except Exception as e:
            raise ValueError(f"OpenAI API call failed: {str(e)}")
    
    def _call_anthropic_llm(self, prompt: str) -> Dict[str, Any]:
        """Call Anthropic Claude LLM for extraction"""
        try:
            client = self._get_anthropic_client()
            # Claude models have 200k token context window
            model = getattr(settings, 'ANTHROPIC_MODEL', 'claude-3-opus-20240229')
            
            response = client.messages.create(
                model=model,
                max_tokens=3000,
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

