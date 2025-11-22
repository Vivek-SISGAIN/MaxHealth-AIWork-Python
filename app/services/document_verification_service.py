"""
Document Type Verification Service
LLM-only approach with incremental text extraction
Scans PDF incrementally until LLM can determine document category
"""
import re
from typing import Dict, Any, List, Optional
from pathlib import Path
import json

from app.config import settings
from app.utils.aws_textract import TextractParser


class DocumentVerificationService:
    """Service for verifying uploaded documents match selected document type"""
    
    # Document verification sub-categories
    DOCUMENT_VERIFICATION_SUB_CATEGORIES = [
        "Signed and Stamped Quote",
        "Signed and Stamped Table of Benefits",
        "Medical Application Form",
        "Standard Questionnaire",
        "Census List",
        "Ratesheet",
        "Certificate of Continuity (COC) – for Abu Dhabi policy",
        "Member Documents – if member wise, they need to upload (ei. Golden visa, Change status form / Birth Certificate)",
        "LSB declaration",
        "MOL list / Employee list"
    ]
    
    # KYC Documents sub-categories
    KYC_DOCUMENTS_SUB_CATEGORIES = [
        "Trade License copy including Partners page",
        "VAT Certificate",
        "Establishment Card",
        "KYC Form",
        "Certificate of Incumbency / Company Extract",
        "Memorandum of Association / Article of Association",
        "Power of Attorney",
        "Shareholders, Managers and Directors Passport, Visa, and Emirates ID copies",
        "UBO / Shareholders Documents",
        "Proof of Address",
        "Declaration Letter",
        "Company Ownership Structure Chart",
        "Labour Card of the insured Person / Principal",
        "Sponsor documents (Spouse / or Parents only - Passport, Visa, and Emirates ID)"
    ]
    
    # Main categories
    MAIN_CATEGORIES = [
        "Document verification",
        "KYC Documents"
    ]
    
    # Excel file sub-categories (these accept Excel files)
    EXCEL_SUB_CATEGORIES = [
        "Census List",
        "Ratesheet"
    ]
    
    def __init__(self):
        """Initialize document verification service"""
        self.textract_parser = None
        self.openai_client = None
        self.anthropic_client = None
        self._initialize_textract()
        
    def _initialize_textract(self):
        """Initialize Textract parser if available"""
        try:
            if settings.AWS_ACCESS_KEY_ID and settings.AWS_SECRET_ACCESS_KEY:
                self.textract_parser = TextractParser()
        except Exception as e:
            print(f"Textract not available: {e}")
            self.textract_parser = None
    
    def _get_openai_client(self):
        """Get or initialize OpenAI client (cached)"""
        if self.openai_client is not None:
            return self.openai_client
        
        import openai
        api_key = getattr(settings, 'OPENAI_API_KEY', None)
        if not api_key:
            raise ValueError("OPENAI_API_KEY not set")
        
        # Initialize with httpx client directly to avoid proxy issues
        try:
            import httpx
            http_client = httpx.Client()
            self.openai_client = openai.OpenAI(api_key=api_key, http_client=http_client)
        except ImportError:
            # Fallback to normal initialization if httpx not available
            try:
                self.openai_client = openai.OpenAI(api_key=api_key)
            except TypeError:
                # If proxy error occurs, try with explicit http_client creation
                import httpx
                http_client = httpx.Client()
                self.openai_client = openai.OpenAI(api_key=api_key, http_client=http_client)
        
        return self.openai_client
    
    def _get_anthropic_client(self):
        """Get or initialize Anthropic client (cached)"""
        if self.anthropic_client is not None:
            return self.anthropic_client
        
        import anthropic
        api_key = getattr(settings, 'ANTHROPIC_API_KEY', None)
        if not api_key:
            raise ValueError("ANTHROPIC_API_KEY not set")
        
        self.anthropic_client = anthropic.Anthropic(api_key=api_key)
        return self.anthropic_client
    
    def verify_document_type(
        self,
        file_path: str,
        main_category: str,
        sub_category: str,
        use_llm: bool = True
    ) -> Dict[str, Any]:
        """
        Verify if uploaded document matches selected main category and sub-category
        Uses incremental text extraction - scans pages until LLM can determine category
        
        Args:
            file_path: Path to uploaded file (PDF or Excel)
            main_category: Main category ("Document verification" or "KYC Documents")
            sub_category: Sub-category name
            use_llm: Whether to use LLM (should always be True for this approach)
            
        Returns:
            {
                "is_correct": bool,
                "confidence": float (0-1),
                "reasoning": str,
                "indicators_found": List[str],
                "verification_method": str,
                "pages_scanned": int
            }
        """
        # Validate main category
        if main_category not in self.MAIN_CATEGORIES:
            return {
                "is_correct": False,
                "confidence": 0.0,
                "reasoning": f"Invalid main category: {main_category}. Must be one of: {', '.join(self.MAIN_CATEGORIES)}",
                "indicators_found": [],
                "verification_method": "error",
                "pages_scanned": 0
            }
        
        # Validate sub-category based on main category
        if main_category == "Document verification":
            valid_sub_categories = self.DOCUMENT_VERIFICATION_SUB_CATEGORIES
        elif main_category == "KYC Documents":
            valid_sub_categories = self.KYC_DOCUMENTS_SUB_CATEGORIES
        else:
            valid_sub_categories = []
        
        if sub_category not in valid_sub_categories:
            return {
                "is_correct": False,
                "confidence": 0.0,
                "reasoning": f"Invalid sub-category '{sub_category}' for main category '{main_category}'. Valid sub-categories: {', '.join(valid_sub_categories)}",
                "indicators_found": [],
                "verification_method": "error",
                "pages_scanned": 0
            }
        
        if not use_llm or not settings.LLM_ENABLED:
            return {
                "is_correct": False,
                "confidence": 0.0,
                # "matched_type": selected_type,
                "reasoning": "LLM verification is required but not enabled",
                "indicators_found": [],
                "verification_method": "error",
                "pages_scanned": 0
            }
        
        # Incremental text extraction and LLM verification
        # Start with first page, add more pages if confidence is low
        min_confidence = 0.85  # Target confidence threshold
        max_pages = 5  # Maximum pages to scan (usually first page is enough)
        
        pages_scanned = 0
        
        # Check if file is Excel based on sub-category
        is_excel = sub_category in self.EXCEL_SUB_CATEGORIES
        
        for page_count in range(1, max_pages + 1):
            # Extract text from first N pages/sheets
            extracted_text = self._extract_pages_incremental(file_path, page_count, is_excel=is_excel)
            
            if not extracted_text:
                break
            
            pages_scanned = page_count
            
            # Ask LLM to verify with current text
            llm_result = self._llm_verification(extracted_text, main_category, sub_category)
            
            # Validate and fix LLM response for consistency
            llm_result = self._validate_llm_response(llm_result, sub_category)
            
            confidence = llm_result.get("confidence", 0.0)
            is_match = llm_result.get("is_match", False)
            
            # If we have high confidence (>= 0.85), return immediately
            if confidence >= min_confidence:
                return {
                    "is_correct": is_match,
                    "confidence": confidence,
                    # "matched_type": selected_type if is_match else llm_result.get("detected_type", selected_type),
                    "reasoning": llm_result.get("reasoning", ""),
                    "indicators_found": llm_result.get("indicators_found", []),
                    "verification_method": "llm_incremental",
                    "pages_scanned": pages_scanned
                }
            
            # If confidence is decent (>= 0.7) and it's a match, return
            if confidence >= 0.7 and is_match:
                return {
                    "is_correct": True,
                    "confidence": max(confidence, 0.85),  # Boost to minimum 0.85 for matches
                    # "matched_type": selected_type,
                    "reasoning": llm_result.get("reasoning", ""),
                    "indicators_found": llm_result.get("indicators_found", []),
                    "verification_method": "llm_incremental",
                    "pages_scanned": pages_scanned
                }
        
        # If we've scanned max pages and still low confidence, return last result
        # Validate the final result
        llm_result = self._validate_llm_response(llm_result, sub_category)
        
        return {
            "is_correct": llm_result.get("is_match", False),
            "confidence": llm_result.get("confidence", 0.0),
            # "matched_type": selected_type if llm_result.get("is_match") else llm_result.get("detected_type", selected_type),
            "reasoning": llm_result.get("reasoning", "Scanned multiple pages but confidence remains low"),
            "indicators_found": llm_result.get("indicators_found", []),
            "verification_method": "llm_incremental",
            "pages_scanned": pages_scanned
        }
    
    def _validate_llm_response(self, llm_result: Dict[str, Any], selected_type: str) -> Dict[str, Any]:
        """
        Validate and fix LLM response for consistency
        Ensures is_match, detected_type, and reasoning are consistent
        """
        is_match = llm_result.get("is_match", False)
        detected_type = llm_result.get("detected_type", "")
        reasoning = llm_result.get("reasoning", "").lower()
        indicators_found = llm_result.get("indicators_found", [])
        confidence = llm_result.get("confidence", 0.0)
        
        # Normalize selected_type for comparison (handle variations)
        selected_type_lower = selected_type.lower().strip()
        selected_type_normalized = selected_type_lower.replace(" ", "").replace("-", "").replace("/", "")
        
        # Check if indicators contain keywords matching the selected type
        indicators_lower = [ind.lower() for ind in indicators_found]
        has_matching_indicator = False
        if selected_type_lower in " ".join(indicators_lower):
            has_matching_indicator = True
        # Also check for partial matches (e.g., "rate sheet" matches "ratesheet")
        for indicator in indicators_lower:
            indicator_normalized = indicator.replace(" ", "").replace("-", "").replace("/", "")
            if selected_type_normalized in indicator_normalized or indicator_normalized in selected_type_normalized:
                has_matching_indicator = True
                break
        
        # Check reasoning for positive indicators (document type mentioned)
        positive_keywords = [
            "contains", "is a", "appears to be", "shows", "displays",
            "includes", "presents", "details", "information about"
        ]
        reasoning_positive = any(keyword in reasoning for keyword in positive_keywords)
        
        # Check if reasoning mentions the document type (even if not exact match)
        reasoning_mentions_type = False
        if selected_type_lower in reasoning:
            reasoning_mentions_type = True
        # Check for variations (e.g., "rate sheet" vs "ratesheet")
        if selected_type_normalized in reasoning.replace(" ", "").replace("-", ""):
            reasoning_mentions_type = True
        
        # Rule 1: If detected_type is different from selected_type, check if it's a close match
        if detected_type and detected_type.strip():
            detected_type_lower = detected_type.lower().strip()
            detected_type_normalized = detected_type_lower.replace(" ", "").replace("-", "").replace("/", "")
            
            # If detected type matches selected type (exact or normalized), it's a match
            if detected_type_lower == selected_type_lower or detected_type_normalized == selected_type_normalized:
                is_match = True
                confidence = max(confidence, 0.7)  # Boost confidence for exact match
            elif detected_type_normalized in selected_type_normalized or selected_type_normalized in detected_type_normalized:
                # Partial match - likely correct
                is_match = True
                confidence = max(confidence, 0.6)
            else:
                # Different type - reduce confidence but don't immediately reject
                confidence = min(confidence, 0.5)
        
        # Rule 2: Check reasoning for negative indicators
        negative_keywords = [
            "does not match", "not match", "doesn't match", "not a match",
            "not the same", "different", "incorrect", "wrong type",
            "not this", "is not", "does not appear to be", "unrelated"
        ]
        
        has_negative_indicator = any(keyword in reasoning for keyword in negative_keywords)
        
        if has_negative_indicator:
            is_match = False
            confidence = min(confidence, 0.4)
        
        # Rule 3: If reasoning is positive and mentions the type, boost confidence
        if reasoning_positive and reasoning_mentions_type and not has_negative_indicator:
            is_match = True
            confidence = max(confidence, 0.7)  # Boost confidence
        
        # Rule 4: If indicators match and reasoning is positive, trust it
        if has_matching_indicator and reasoning_positive and not has_negative_indicator:
            is_match = True
            confidence = max(confidence, 0.75)  # High confidence when indicators match
        
        # Rule 5: If confidence is very low (< 0.2), it's likely not a match
        if confidence < 0.2:
            is_match = False
        
        # Rule 6: If is_match is True but confidence is still low, check if we have positive indicators
        if is_match and confidence < 0.5:
            # If we have matching indicators or positive reasoning, boost confidence
            if has_matching_indicator or (reasoning_positive and reasoning_mentions_type):
                confidence = max(confidence, 0.6)
            else:
                # No positive indicators - might be false positive
                confidence = min(confidence, 0.4)
        
        # Update the result
        llm_result["is_match"] = is_match
        llm_result["confidence"] = confidence
        
        return llm_result
    
    def _extract_pages_incremental(self, file_path: str, num_pages: int, is_excel: bool = False) -> str:
        """
        Extract text from first N pages of PDF or Excel file
        Incremental extraction - only extracts what's needed
        
        Args:
            file_path: Path to PDF or Excel file
            num_pages: Number of pages/sheets to extract (1, 2, 3, etc.)
            is_excel: Whether the file is an Excel file
            
        Returns:
            Extracted text from first N pages/sheets
        """
        if is_excel:
            return self._extract_excel_text(file_path, num_pages)
        
        try:
            import fitz  # PyMuPDF
            pdf_document = fitz.open(file_path)
            total_pages = len(pdf_document)
            
            # Extract text from first N pages
            pages_to_extract = min(num_pages, total_pages)
            extracted_pages = []
            
            for page_num in range(pages_to_extract):
                page = pdf_document[page_num]
                page_text = page.get_text()
                if page_text.strip():
                    extracted_pages.append(page_text)
            
            pdf_document.close()
            
            # Combine pages
            combined_text = "\n\n".join(extracted_pages)
            
            # Limit to reasonable size for LLM (1500 chars per page, max 3000 for 2 pages)
            max_chars = min(1500 * num_pages, 3000)
            if len(combined_text) > max_chars:
                combined_text = combined_text[:max_chars]
            
            return combined_text
            
        except ImportError:
            raise ValueError("PyMuPDF is required. Install with: pip install PyMuPDF")
        except Exception as e:
            # Fallback to Textract if available (for image-based PDFs)
            if self.textract_parser:
                try:
                    # Textract extracts all pages, so we'll use it as fallback
                    textract_data = self.textract_parser.analyze_document(file_path)
                    full_text = textract_data.get("raw_text", "")
                    # Limit to first portion
                    max_chars = min(1500 * num_pages, 3000)
                    return full_text[:max_chars] if len(full_text) > max_chars else full_text
                except Exception:
                    pass
            
            raise ValueError(f"Failed to extract text from PDF: {str(e)}")
    
    def _extract_excel_text(self, file_path: str, num_sheets: int = 1) -> str:
        """
        Extract text from Excel file
        
        Args:
            file_path: Path to Excel file
            num_sheets: Number of sheets to extract (default: 1)
            
        Returns:
            Extracted text from Excel sheets
        """
        try:
            import pandas as pd
            
            excel_file = pd.ExcelFile(file_path)
            total_sheets = len(excel_file.sheet_names)
            sheets_to_extract = min(num_sheets, total_sheets)
            
            extracted_data = []
            for i in range(sheets_to_extract):
                sheet_name = excel_file.sheet_names[i]
                df = pd.read_excel(excel_file, sheet_name=sheet_name)
                
                # Convert DataFrame to text representation
                sheet_text = f"--- Sheet: {sheet_name} ---\n"
                sheet_text += df.to_string(index=False)
                extracted_data.append(sheet_text)
            
            combined_text = "\n\n".join(extracted_data)
            
            # Limit to reasonable size for LLM
            max_chars = min(3000 * num_sheets, 6000)
            if len(combined_text) > max_chars:
                combined_text = combined_text[:max_chars]
            
            return combined_text
            
        except ImportError:
            raise ValueError("pandas and openpyxl are required for Excel file processing. Install with: pip install pandas openpyxl")
        except Exception as e:
            raise ValueError(f"Failed to extract text from Excel file: {str(e)}")
    
    def _llm_verification(
        self,
        text_sample: str,
        main_category: str,
        sub_category: str
    ) -> Dict[str, Any]:
        """
        LLM-based verification using text sample
        
        Args:
            text_sample: Extracted text from document
            main_category: Main category ("Document verification" or "KYC Documents")
            sub_category: Sub-category name
            
        Returns:
            Dictionary with verification result
        """
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        
        # Build concise prompt
        prompt = self._build_verification_prompt(text_sample, main_category, sub_category)
        
        try:
            if llm_provider == 'openai':
                result = self._call_openai_llm(prompt)
            elif llm_provider == 'anthropic':
                result = self._call_anthropic_llm(prompt)
            else:
                raise ValueError(f"LLM provider {llm_provider} not supported")
            
            return result
        except Exception as e:
            # If LLM fails, return low confidence result
            return {
                "is_match": False,
                "confidence": 0.0,
                "reasoning": f"LLM verification failed: {str(e)}",
                "indicators_found": []
            }
    
    def _build_verification_prompt(self, sample_text: str, main_category: str, sub_category: str) -> str:
        """Build concise verification prompt - optimized for speed"""
        # Limit sample text to 2000 chars (enough for 1-2 pages)
        text_sample = sample_text[:2000] if len(sample_text) > 2000 else sample_text
        
        # Build sub-category list based on main category
        if main_category == "Document verification":
            sub_categories_list = "\n".join([f"- {cat}" for cat in self.DOCUMENT_VERIFICATION_SUB_CATEGORIES])
        elif main_category == "KYC Documents":
            sub_categories_list = "\n".join([f"- {cat}" for cat in self.KYC_DOCUMENTS_SUB_CATEGORIES])
        else:
            sub_categories_list = ""
        
        # Clear, focused prompt that emphasizes accuracy
        prompt = f"""Verify if this document matches the sub-category "{sub_category}" under the main category "{main_category}".

Document text:
{text_sample}

Main Category: {main_category}

Valid Sub-Categories for {main_category}:
{sub_categories_list}

IMPORTANT: 
- Set "is_match" to TRUE only if the document clearly matches the sub-category "{sub_category}"
- Set "is_match" to FALSE if the document is a different sub-category or type
- If document is a different type, set "detected_type" to the actual sub-category found
- Be accurate: if reasoning says it doesn't match, is_match must be FALSE
- Analyze the document content carefully - look for specific indicators that match "{sub_category}"

Respond in JSON:
{{
    "is_match": true/false,
    "confidence": 0.0-1.0,
    "detected_type": "actual sub-category found (only if different from selected)",
    "reasoning": "brief explanation",
    "indicators_found": ["key indicators found"]
}}"""
        
        return prompt
    
    def _call_openai_llm(self, prompt: str) -> Dict[str, Any]:
        """Call OpenAI for document verification"""
        try:
            # Get cached client (initialized once)
            client = self._get_openai_client()
            model = getattr(settings, 'OPENAI_MODEL', 'gpt-3.5-turbo')  # Use cheaper model for verification
            
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": "You are a document verification expert. Always return valid JSON."},
                    {"role": "user", "content": prompt}
                ],
                temperature=0.1,  # Low temperature for accurate verification
                response_format={"type": "json_object"},
                max_tokens=200  # Reduced for faster response
            )
            
            result = json.loads(response.choices[0].message.content)
            return result
        except Exception as e:
            raise ValueError(f"OpenAI API call failed: {str(e)}")
    
    def _call_anthropic_llm(self, prompt: str) -> Dict[str, Any]:
        """Call Anthropic Claude for document verification"""
        try:
            # Get cached client (initialized once)
            client = self._get_anthropic_client()
            model = getattr(settings, 'ANTHROPIC_MODEL', 'claude-3-sonnet-20240229')  # Use cheaper model
            
            response = client.messages.create(
                model=model,
                max_tokens=200,  # Limit response tokens
                temperature=0.1,
                messages=[
                    {"role": "user", "content": prompt}
                ]
            )
            
            content = response.content[0].text
            # Extract JSON from response (Claude may wrap it)
            json_match = re.search(r'\{.*\}', content, re.DOTALL)
            if json_match:
                result = json.loads(json_match.group())
            else:
                result = json.loads(content)
            
            return result
        except Exception as e:
            raise ValueError(f"Anthropic API call failed: {str(e)}")
