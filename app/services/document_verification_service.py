"""
Document Type Verification Service
LLM-only approach with incremental text extraction
Scans PDF incrementally until LLM can determine document category
"""
import re
import os
from typing import Dict, Any, List, Optional, Tuple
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
        "Member Documents",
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
        """Initialize Textract parser if AWS credentials are available"""
        try:
            # Check if AWS credentials are configured (either direct or via Secrets Manager)
            has_direct_creds = settings.AWS_ACCESS_KEY_ID and settings.AWS_SECRET_ACCESS_KEY
            has_secrets_manager = settings.AWS_SECRETS_MANAGER_ARN is not None
            
            if has_direct_creds or has_secrets_manager:
                self.textract_parser = TextractParser()
                # if self.textract_parser.client:
                #     print("DEBUG: AWS Textract initialized successfully for image-based PDF support")
                # else:
                #     print("DEBUG: AWS Textract parser created but client not initialized. Check AWS credentials.")
                #     self.textract_parser = None
            else:
                print("DEBUG: AWS Textract not initialized - no AWS credentials found in environment")
                self.textract_parser = None
        except Exception as e:
            print(f"DEBUG: Failed to initialize Textract: {e}")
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
                "confidence": float (0-100, percentage),
                "reasoning": str,
                "indicators_found": List[str],
                "verification_method": str,
                "pages_scanned": int,
                "signature_status": bool or None (True if signature found, False if not found, None if detection failed or not PDF),
                "stamp_status": bool or None (True if stamp found, False if not found, None if detection failed or not PDF)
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
        max_pages = 5  # Default maximum pages to scan
        if main_category == "KYC Documents":
            max_pages = 1
        else:
            # Tune per sub-category: some docs need more pages, others only first page
            subcategory_max_pages = {
                "Signed and Stamped Table of Benefits": 5,
                "Signed and Stamped Quote": 3,
                "Medical Application Form": 2,
                "Standard Questionnaire": 2,
                "Census List": 1,
                "Ratesheet": 1,
                "Certificate of Continuity (COC) â€“ for Abu Dhabi policy": 2,
                "Member Documents": 2,
                "Member Documents â€“ if member wise, they need to upload (ei. Golden visa, Change status form / Birth Certificate)": 2,
                "LSB declaration": 2,
                "MOL list / Employee list": 2,
            }
            max_pages = subcategory_max_pages.get(sub_category, max_pages)
        
        pages_scanned = 0
        llm_result = None  # Initialize to avoid UnboundLocalError
        
        file_ext = Path(file_path).suffix.lower()
        is_excel = file_ext in (".xlsx", ".xls", ".csv")
        is_pdf = file_ext == ".pdf"
        is_image = file_ext in (".png", ".jpg", ".jpeg", ".tif", ".tiff")
        
        # Get actual page count to avoid processing more pages than exist
        actual_pages = self._get_document_page_count(file_path, is_excel)
        max_pages = min(max_pages, actual_pages) if actual_pages > 0 else max_pages
        
        # Cache for Textract results (to avoid calling it multiple times)
        textract_cache = None
        # Cache for text-based PDFs (avoid re-opening file per page_count)
        text_pages_cache = None
        if not is_excel:
            text_pages_cache = self._try_extract_text_pages(file_path, max_pages)
        
        # Detect signature/stamp once per document (expensive on multi-page PDFs)
        signature_status = None
        stamp_status = None
        if is_pdf:
            sig_stamp_result = self._detect_signature_or_stamp(file_path)
            signature_status = sig_stamp_result.get("has_signature", None)
            stamp_status = sig_stamp_result.get("has_stamp", None)

        for page_count in range(1, max_pages + 1):
            # Extract text from first N pages/sheets
            if text_pages_cache is not None:
                combined_text = "\n\n".join(text_pages_cache[:page_count])
                max_chars = min(1500 * page_count, 3000)
                extracted_text = combined_text[:max_chars] if len(combined_text) > max_chars else combined_text
            else:
                extracted_text, textract_cache = self._extract_pages_incremental(
                    file_path, page_count, is_excel=is_excel, textract_cache=textract_cache
                )
            
            if not extracted_text:
                break
            
            pages_scanned = page_count
            
            # Get filename for context
            filename = os.path.basename(file_path) if file_path else ""
            
            # Ask LLM to verify with current text
            llm_result = self._llm_verification(extracted_text, main_category, sub_category, filename=filename)
            
            # Validate and fix LLM response for consistency
            llm_result = self._validate_llm_response(llm_result, sub_category, filename=filename)
            
            confidence = llm_result.get("confidence", 0.0)
            is_match = llm_result.get("is_match", False)
            
            # If we have high confidence (>= 0.85), return immediately
            if confidence >= min_confidence:
                return {
                    "is_correct": is_match,
                    "confidence": round(confidence * 100, 2),  # Convert to percentage
                    # "matched_type": selected_type if is_match else llm_result.get("detected_type", selected_type),
                    "reasoning": llm_result.get("reasoning", ""),
                    "indicators_found": llm_result.get("indicators_found", []),
                    "verification_method": "llm_incremental",
                    "pages_scanned": pages_scanned,
                    "signature_status": signature_status,  # True/False/None
                    "stamp_status": stamp_status  # True/False/None
                }
            
            # If confidence is decent (>= 0.7) and it's a match, return
            if confidence >= 0.7 and is_match:
                return {
                    "is_correct": True,
                    "confidence": round(max(confidence, 0.85) * 100, 2),  # Boost to minimum 0.85 for matches, convert to percentage
                    # "matched_type": selected_type,
                    "reasoning": llm_result.get("reasoning", ""),
                    "indicators_found": llm_result.get("indicators_found", []),
                    "verification_method": "llm_incremental",
                    "pages_scanned": pages_scanned,
                    "signature_status": signature_status,  # True/False/None
                    "stamp_status": stamp_status  # True/False/None
                }
        
        # If we've scanned max pages and still low confidence, return last result
        # Handle case where no text was extracted or LLM never ran
        if llm_result is None:
            return {
                "is_correct": False,
                "confidence": 0.0,  # Already 0%, no conversion needed
                "reasoning": "Could not extract text from document or document is empty",
                "indicators_found": [],
                "verification_method": "error",
                "pages_scanned": pages_scanned,
                "signature_status": None,
                "stamp_status": None
            }
        
        # Validate the final result
        llm_result = self._validate_llm_response(llm_result, sub_category)
        
        final_confidence = llm_result.get("confidence", 0.0)
        return {
            "is_correct": llm_result.get("is_match", False),
            "confidence": round(final_confidence * 100, 2),  # Convert to percentage
            # "matched_type": selected_type if llm_result.get("is_match") else llm_result.get("detected_type", selected_type),
            "reasoning": llm_result.get("reasoning", "Scanned multiple pages but confidence remains low"),
            "indicators_found": llm_result.get("indicators_found", []),
            "verification_method": "llm_incremental",
            "pages_scanned": pages_scanned,
            "signature_status": signature_status,  # True/False/None
            "stamp_status": stamp_status  # True/False/None
        }
    
    def _validate_llm_response(self, llm_result: Dict[str, Any], selected_type: str, filename: str = "") -> Dict[str, Any]:
        """
        Validate and fix LLM response for consistency
        Ensures is_match, detected_type, and reasoning are consistent
        """
        is_match = llm_result.get("is_match", False)
        detected_type = llm_result.get("detected_type", "")
        reasoning = llm_result.get("reasoning", "")
        reasoning_lower = reasoning.lower()
        indicators_found = llm_result.get("indicators_found", [])
        confidence = llm_result.get("confidence", 0.0)
        
        # Normalize selected_type for comparison (handle variations)
        selected_type_lower = selected_type.lower().strip()
        selected_type_normalized = selected_type_lower.replace(" ", "").replace("-", "").replace("/", "")
        
        # PRIORITY 1: Check reasoning for STRONG negative indicators (highest priority)
        # These phrases clearly indicate the document does NOT match
        strong_negative_phrases = [
            "does not match", "does not contain", "does not appear to be",
            "doesn't match", "doesn't contain", "not a match", "not match",
            "not the same", "is not", "is not a", "is not the",
            "does not belong to", "does not serve as", "does not qualify as",
            "unrelated", "incorrect", "wrong type", "different type",
            "not this", "not related to", "does not align with",
            "does not fall under", "does not correspond to", "not applicable",
            "rather than", "instead of", "no match"
        ]
        
        # Check for strong negative phrases in reasoning
        has_strong_negative = any(phrase in reasoning_lower for phrase in strong_negative_phrases)
        
        # Also check for patterns like "does not contain any key indicators"
        negative_patterns = [
            "does not contain any",
            "does not contain key",
            "does not have any",
            "does not have key",
            "no indicators",
            "no key indicators",
            "not contain indicators",
            "not have indicators"
        ]
        
        has_negative_pattern = any(pattern in reasoning_lower for pattern in negative_patterns)
        
        # Check if reasoning explicitly states it's a different document type
        # Pattern: "is [different type] ... not [selected type]"
        different_type_patterns = [
            f"is {detected_type.lower()}",
            f"is an {detected_type.lower()}",
            f"is a {detected_type.lower()}",
        ]
        
        mentions_different_type = False
        if detected_type and detected_type.strip():
            detected_type_lower = detected_type.lower().strip()
            for pattern in different_type_patterns:
                if pattern in reasoning_lower and selected_type_lower not in reasoning_lower:
                    # Check if reasoning says it's NOT the selected type
                    if "not " + selected_type_lower in reasoning_lower or \
                       "not the " + selected_type_lower in reasoning_lower or \
                       "rather than" in reasoning_lower or \
                       "instead of" in reasoning_lower:
                        mentions_different_type = True
                        break
        
        # If reasoning has strong negative indicators, override is_match to False
        if has_strong_negative or has_negative_pattern or mentions_different_type:
            is_match = False
            confidence = min(confidence, 0.3)  # Very low confidence for clear negatives
            # Don't proceed with other rules if we have clear negative indicators
            llm_result["is_match"] = is_match
            llm_result["confidence"] = confidence
            return llm_result
        
        # PRIORITY CHECK: If reasoning explicitly states it's a match, trust it IMMEDIATELY
        # This must happen BEFORE filename validation and other checks to prevent overrides
        # Check for explicit positive statements in reasoning (e.g., "is a Census List", "align perfectly")
        explicit_match_phrases = [
            f"is a {selected_type_lower}",
            f"is an {selected_type_lower}",
            f"is the {selected_type_lower}",
            f"matches the {selected_type_lower}",
            f"exactly matches",
            f"exactly matches the",
            f"exactly matches the sub-category",
            f"matches the sub-category",
            f"aligns with the {selected_type_lower}",
            f"align perfectly",
            f"aligns perfectly",
            f"align perfectly with",
            f"aligns perfectly with",
            f"corresponds to the {selected_type_lower}",
            f"is {selected_type_lower}",
            f"document is a {selected_type_lower}",
            f"document is an {selected_type_lower}",
            f"document is the {selected_type_lower}",
            f"document is {selected_type_lower}",
        ]
        
        # Check if reasoning explicitly states it matches
        has_explicit_match = any(phrase in reasoning_lower for phrase in explicit_match_phrases)
        
        # Also check if reasoning contains the type name with positive match words
        type_in_reasoning = selected_type_lower in reasoning_lower
        positive_match_words = [
            "exactly matches", "matches", "is a", "is an", "is the", 
            "aligns", "align perfectly", "aligns perfectly", 
            "corresponds", "perfectly with", "align with"
        ]
        has_positive_match_word = any(word in reasoning_lower for word in positive_match_words)
        
        # CRITICAL: If reasoning explicitly states it's a match, trust it IMMEDIATELY
        # This overrides any previous is_match value and returns early
        if has_explicit_match or (type_in_reasoning and has_positive_match_word):
            # Explicit positive match - trust LLM even if confidence is low
            is_match = True
            # Boost confidence if it was too low (LLM was correct but conservative)
            if confidence < 0.7:
                confidence = max(confidence, 0.75)  # Boost to minimum 0.75 for explicit matches
            llm_result["is_match"] = is_match
            llm_result["confidence"] = confidence
            # CRITICAL: Return immediately to prevent other rules from overriding
            return llm_result
        
        # CRITICAL CONTENT-BASED VALIDATION: Census List vs Ratesheet - NEVER confuse them
        # Census List: name, gender, location, salary, personal details, demographic data
        # Ratesheet: rates, amounts, pricing, fees, commissions - NEVER has personal data
        census_personal_fields = [
            "name", "gender", "location", "salary", "personal", "emirates id", "passport", 
            "visa", "member", "employee", "demographic", "identification", "date of birth", 
            "dob", "marital status", "relation", "nationality", "emirate", "category",
            "first name", "last name", "full name", "job title", "contact", "address"
        ]
        
        ratesheet_pricing_fields = [
            "rate", "rates", "amount", "amounts", "pricing", "premium", "premiums",
            "fee", "fees", "commission", "commissions", "rate table", "pricing tier",
            "fee allocation", "percentage", "%", "price", "prices", "cost", "costs",
            "charge", "charges", "tariff", "tariffs", "tier", "tiers"
        ]
        
        # Check reasoning and indicators for content type
        reasoning_text = reasoning_lower + " " + " ".join([ind.lower() for ind in indicators_found])
        
        has_census_fields = any(field in reasoning_text for field in census_personal_fields)
        has_ratesheet_fields = any(field in reasoning_text for field in ratesheet_pricing_fields)
        
        # CRITICAL RULE: Census List should NEVER have rates/pricing data
        if selected_type_lower == "census list":
            if has_ratesheet_fields and not has_census_fields:
                # Document has rates/pricing but no personal data → it's a Ratesheet, not Census
                is_match = False
                confidence = 0.0
                llm_result["is_match"] = is_match
                llm_result["confidence"] = confidence
                llm_result["reasoning"] = f"Document contains rates/pricing/amount data (Ratesheet indicators), not personal/demographic data (Census List indicators). Census List should contain: name, gender, location, salary, personal details - NOT rates or pricing."
                return llm_result
            
            if has_ratesheet_fields and has_census_fields:
                # Mixed content - if rates are mentioned, it's likely a Ratesheet
                is_match = False
                confidence = 0.0
                llm_result["is_match"] = is_match
                llm_result["confidence"] = confidence
                llm_result["reasoning"] = f"Document contains both rates/pricing data AND personal data. Census List should ONLY contain personal/demographic fields (name, gender, location, salary) and NEVER mention rates or pricing."
                return llm_result
        
        # CRITICAL RULE: Ratesheet should NEVER have personal/demographic data
        if selected_type_lower in ["ratesheet", "rate sheet"]:
            if has_census_fields and not has_ratesheet_fields:
                # Document has personal data but no rates/pricing → it's a Census List, not Ratesheet
                is_match = False
                confidence = 0.0
                llm_result["is_match"] = is_match
                llm_result["confidence"] = confidence
                llm_result["reasoning"] = f"Document contains personal/demographic data (Census List indicators: name, gender, location, salary), not rates/pricing/amount data (Ratesheet indicators). Ratesheet should contain: rates, amounts, pricing, fees - NOT personal details."
                return llm_result
            
            if has_census_fields and has_ratesheet_fields:
                # Mixed content - if personal data is mentioned, it's likely a Census List
                is_match = False
                confidence = 0.0
                llm_result["is_match"] = is_match
                llm_result["confidence"] = confidence
                llm_result["reasoning"] = f"Document contains both personal/demographic data AND rates/pricing data. Ratesheet should ONLY contain rates, amounts, pricing, fees and NEVER mention personal details like name, gender, location, salary."
                return llm_result
        
        # FILENAME-BASED VALIDATION: Use filename as hint, but CONTENT is PRIMARY
        # CRITICAL: Content overrides filename - filename can be misleading (e.g., ratesheet named "census.xlsx")
        if filename:
            filename_lower = filename.lower()
            file_ext = Path(filename).suffix.lower()
            is_excel_file = file_ext in ['.xlsx', '.xls', '.csv']
            
            # Census List validation - CONTENT FIRST
            if selected_type_lower == "census list" and is_excel_file:
                # If filename suggests census BUT content has pricing data → REJECT (misnamed file)
                if "census" in filename_lower and has_ratesheet_fields and not has_census_fields:
                    # Filename says census but content is pricing → wrong file type
                    is_match = False
                    confidence = 0.0
                    llm_result["is_match"] = is_match
                    llm_result["confidence"] = confidence
                    llm_result["reasoning"] = f"Filename suggests Census List, but document content contains rates/pricing/amount data (Ratesheet), not personal/demographic data. Content takes precedence over filename."
                    return llm_result
                
                # If filename suggests census AND content has personal data → ACCEPT
                if "census" in filename_lower and has_census_fields and not has_ratesheet_fields:
                    # Both filename and content match → strong match
                    is_match = True
                    confidence = max(confidence, 0.85)
                    # Update reasoning to reflect both filename and content match
                    if "filename" not in reasoning_lower.lower():
                        reasoning = f"Filename '{filename}' contains 'census' and content contains personal/demographic data. " + reasoning
            
            # Ratesheet validation - CONTENT FIRST
            if selected_type_lower in ["ratesheet", "rate sheet"] and is_excel_file:
                # If filename suggests ratesheet BUT content has personal data → REJECT (misnamed file)
                if ("rate" in filename_lower or "ratesheet" in filename_lower) and has_census_fields and not has_ratesheet_fields:
                    # Filename says ratesheet but content is personal data → wrong file type
                    is_match = False
                    confidence = 0.0
                    llm_result["is_match"] = is_match
                    llm_result["confidence"] = confidence
                    llm_result["reasoning"] = f"Filename suggests Ratesheet, but document content contains personal/demographic data (Census List), not rates/pricing/amount data. Content takes precedence over filename."
                    return llm_result
                
                # If filename suggests ratesheet AND content has pricing data → ACCEPT
                if ("rate" in filename_lower or "ratesheet" in filename_lower) and has_ratesheet_fields and not has_census_fields:
                    # Both filename and content match → strong match
                    is_match = True
                    confidence = max(confidence, 0.85)
                    # Update reasoning to reflect both filename and content match
                    if "filename" not in reasoning_lower.lower():
                        reasoning = f"Filename '{filename}' contains 'rate' and content contains rates/pricing/amount data. " + reasoning
        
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
        
        # For Census List and Ratesheet, check for content-based indicators
        if selected_type_lower == "census list":
            census_indicators = ["list", "employees", "members", "personal details", "demographic", "emirates id", "passport", "visa"]
            if any(ind in " ".join(indicators_lower) for ind in census_indicators):
                has_matching_indicator = True
        elif selected_type_lower in ["ratesheet", "rate sheet"]:
            ratesheet_indicators = ["rate", "pricing", "premium", "fee", "commission"]
            if any(ind in " ".join(indicators_lower) for ind in ratesheet_indicators):
                has_matching_indicator = True
        
        # Check reasoning for positive indicators (document type mentioned)
        positive_keywords = [
            "contains", "is a", "appears to be", "shows", "displays",
            "includes", "presents", "details", "information about",
            "matches", "aligns with", "corresponds to", "is the"
        ]
        reasoning_positive = any(keyword in reasoning_lower for keyword in positive_keywords)
        
        # Check if reasoning mentions the document type (even if not exact match)
        reasoning_mentions_type = False
        if selected_type_lower in reasoning_lower:
            reasoning_mentions_type = True
        # Check for variations (e.g., "rate sheet" vs "ratesheet")
        if selected_type_normalized in reasoning_lower.replace(" ", "").replace("-", ""):
            reasoning_mentions_type = True
        
        # CRITICAL RULE 1: If detected_type is different from selected_type, it's NOT a match
        # This is the most important rule - if LLM detected a different type, reject it
        if detected_type and detected_type.strip():
            detected_type_lower = detected_type.lower().strip()
            detected_type_normalized = detected_type_lower.replace(" ", "").replace("-", "").replace("/", "")
            selected_type_normalized = selected_type_lower.replace(" ", "").replace("-", "").replace("/", "")
            
            # Only match if detected type EXACTLY matches selected type
            if detected_type_lower == selected_type_lower or detected_type_normalized == selected_type_normalized:
                # Exact match - keep current is_match value
                pass
            else:
                # Different type detected - REJECT immediately
                is_match = False
                confidence = min(confidence, 0.3)  # Very low confidence for wrong type
                llm_result["is_match"] = is_match
                llm_result["confidence"] = confidence
                return llm_result
        
        # CRITICAL RULE 2: Specific type mismatches that should NEVER match
        # Census List vs Ratesheet - completely different (CRITICAL DISTINCTION)
        census_keywords = ["census", "employee list", "member list", "personal details", "emirates id", "passport", "visa", "demographic", "member reference"]
        ratesheet_keywords = ["ratesheet", "rate sheet", "pricing", "premium", "fee", "commission", "rate table", "pricing tier", "fee allocation"]
        
        has_census_keywords = any(keyword in reasoning_lower for keyword in census_keywords)
        has_ratesheet_keywords = any(keyword in reasoning_lower for keyword in ratesheet_keywords)
        
        # If testing for Census List but document has ratesheet keywords, reject
        if selected_type_lower in ["census list"] and has_ratesheet_keywords:
            is_match = False
            confidence = 0.0
            llm_result["is_match"] = is_match
            llm_result["confidence"] = confidence
            return llm_result
        
        # If testing for Ratesheet but document has census keywords, reject
        if selected_type_lower in ["ratesheet", "rate sheet"] and has_census_keywords:
            is_match = False
            confidence = 0.0
            llm_result["is_match"] = is_match
            llm_result["confidence"] = confidence
            return llm_result
        
        # MOL list / Employee list should ONLY match its specific category
        mol_indicators = ["mol list", "employee list", "list of employees", "employee report"]
        has_mol_indicators = any(indicator in reasoning_lower for indicator in mol_indicators)
        
        if has_mol_indicators:
            # MOL list should only match "MOL list / Employee list"
            mol_types = ["mol list / employee list", "mol list", "employee list"]
            if selected_type_lower not in mol_types:
                is_match = False
                confidence = min(confidence, 0.2)
                llm_result["is_match"] = is_match
                llm_result["confidence"] = confidence
                return llm_result
        
        # Questionnaire should NOT match multiple categories
        questionnaire_indicators = ["questionnaire", "standard questionnaire", "group standard questionnaire"]
        has_questionnaire_indicators = any(indicator in reasoning_lower for indicator in questionnaire_indicators)
        
        if has_questionnaire_indicators:
            # Questionnaire should only match "Standard Questionnaire" or "Medical Application Form" (if it's a medical questionnaire)
            if selected_type_lower not in ["standard questionnaire", "medical application form"]:
                # If it's clearly a questionnaire but not matching questionnaire types, reject
                if "medical" not in reasoning_lower or "application form" not in reasoning_lower:
                    is_match = False
                    confidence = min(confidence, 0.2)
                    llm_result["is_match"] = is_match
                    llm_result["confidence"] = confidence
                    return llm_result
        
        # Quote vs Table of Benefits - different documents
        if selected_type_lower in ["signed and stamped quote"] and ("table of benefits" in reasoning_lower or "tob" in reasoning_lower):
            is_match = False
            confidence = min(confidence, 0.3)
            llm_result["is_match"] = is_match
            llm_result["confidence"] = confidence
            return llm_result
        
        if selected_type_lower in ["signed and stamped table of benefits"] and ("quote" in reasoning_lower and "table of benefits" not in reasoning_lower):
            is_match = False
            confidence = min(confidence, 0.3)
            llm_result["is_match"] = is_match
            llm_result["confidence"] = confidence
            return llm_result
        
        # Rule 2: Check reasoning for weaker negative indicators (only if not already handled)
        negative_keywords = [
            "not match", "not the same", "different", "incorrect", "wrong type",
            "not this", "unrelated"
        ]
        
        has_negative_indicator = any(keyword in reasoning_lower for keyword in negative_keywords)
        
        if has_negative_indicator:
            is_match = False
            confidence = min(confidence, 0.4)
        
        # STRICT RULE 3: Require explicit positive indicators AND high confidence
        # Don't auto-boost - be conservative
        if is_match and confidence < 0.7:
            # If confidence is below 0.7, require strong positive indicators
            if not (has_matching_indicator and reasoning_positive and reasoning_mentions_type):
                # Not enough positive indicators - reject
                is_match = False
                confidence = min(confidence, 0.4)
        
        # STRICT RULE 4: If confidence is very low (< 0.3) and no positive indicators, reject
        if confidence < 0.3 and not has_matching_indicator and not reasoning_positive:
            is_match = False
        
        # STRICT RULE 5: Require explicit mention of the document type in reasoning for high confidence
        if is_match and confidence >= 0.7:
            # For high confidence matches, reasoning should explicitly mention the type
            if not reasoning_mentions_type and not has_matching_indicator:
                # Missing explicit indicators - reduce confidence
                confidence = min(confidence, 0.6)
                if confidence < 0.5:
                    is_match = False
        
        # STRICT RULE 6: If is_match is True but reasoning is ambiguous, reject
        ambiguous_phrases = ["may be", "could be", "might be", "appears to be", "seems like", "resembles", "likely", "probably"]
        if is_match and any(phrase in reasoning_lower for phrase in ambiguous_phrases):
            # Ambiguous reasoning - reject
            is_match = False
            confidence = min(confidence, 0.4)
        
        # STRICT RULE 7: Final check - if detected_type was set and doesn't match, ensure is_match is False
        if detected_type and detected_type.strip():
            detected_type_lower = detected_type.lower().strip()
            if detected_type_lower != selected_type_lower:
                # Different type detected - final rejection
                is_match = False
                confidence = min(confidence, 0.2)
        
        # Update the result
        llm_result["is_match"] = is_match
        llm_result["confidence"] = confidence
        
        return llm_result
    
    def detect_document_type(
        self,
        file_path: str,
        main_category: str,
        filename: str = ""
    ) -> Dict[str, Any]:
        """
        Detect/Analyze document type and return the best matching sub-category
        
        Args:
            file_path: Path to uploaded file (PDF or Excel)
            main_category: Main category ("Document verification" or "KYC Documents")
            filename: Filename for context
            
        Returns:
            {
                "detected_sub_category": str,
                "confidence": float (0-100, percentage),
                "reasoning": str,
                "indicators_found": List[str],
                "verification_method": str,
                "pages_scanned": int,
                "all_matches": List[Dict] (optional - top matches with confidence),
                "signature_status": bool or None (True if signature found, False if not found, None if detection failed or not PDF),
                "stamp_status": bool or None (True if stamp found, False if not found, None if detection failed or not PDF)
            }
        """
        # Validate main category
        if main_category not in self.MAIN_CATEGORIES:
            return {
                "detected_sub_category": "",
                "confidence": 0.0,
                "reasoning": f"Invalid main category: {main_category}. Must be one of: {', '.join(self.MAIN_CATEGORIES)}",
                "indicators_found": [],
                "verification_method": "error",
                "pages_scanned": 0
            }
        
        # Get valid sub-categories for this main category
        if main_category == "Document verification":
            valid_sub_categories = self.DOCUMENT_VERIFICATION_SUB_CATEGORIES
        elif main_category == "KYC Documents":
            valid_sub_categories = self.KYC_DOCUMENTS_SUB_CATEGORIES
        else:
            valid_sub_categories = []
        
        if not valid_sub_categories:
            return {
                "detected_sub_category": "",
                "confidence": 0.0,
                "reasoning": f"No valid sub-categories found for main category: {main_category}",
                "indicators_found": [],
                "verification_method": "error",
                "pages_scanned": 0
            }
        
        # Check file type based on extension
        filename_lower = filename.lower() if filename else ""
        file_path_lower = file_path.lower()
        is_excel = filename_lower.endswith((".xlsx", ".xls", ".csv")) or file_path_lower.endswith((".xlsx", ".xls", ".csv"))
        is_pdf = filename_lower.endswith(".pdf") or file_path_lower.endswith(".pdf")
        is_image = filename_lower.endswith((".png", ".jpg", ".jpeg", ".tif", ".tiff")) or file_path_lower.endswith((".png", ".jpg", ".jpeg", ".tif", ".tiff"))
        
        # CRITICAL: Remove Ratesheet from valid sub-categories if file is NOT Excel (Ratesheet is Excel/CSV ONLY)
        if not is_excel and "Ratesheet" in valid_sub_categories:
            valid_sub_categories = [cat for cat in valid_sub_categories if cat != "Ratesheet"]
            print(f"DEBUG: File is not Excel - removed 'Ratesheet' from valid sub-categories (Ratesheet is Excel/CSV only)")
        
        # CRITICAL: Remove Census List from valid sub-categories if file is NOT Excel (Census List is Excel/CSV ONLY)
        if not is_excel and "Census List" in valid_sub_categories:
            valid_sub_categories = [cat for cat in valid_sub_categories if cat != "Census List"]
            print(f"DEBUG: File is not Excel - removed 'Census List' from valid sub-categories (Census List is Excel/CSV only)")
        
        # Get actual page count
        actual_pages = self._get_document_page_count(file_path, is_excel)
        max_pages = min(5, actual_pages) if actual_pages > 0 else 5
        
        # Extract text from document
        textract_cache = None
        extracted_text = ""
        pages_scanned = 0
        
        for page_count in range(1, max_pages + 1):
            extracted_text, textract_cache = self._extract_pages_incremental(
                file_path, page_count, is_excel=is_excel, textract_cache=textract_cache
            )
            
            if not extracted_text:
                break
            
            pages_scanned = page_count
            
            # If we have enough text, stop early
            if len(extracted_text.strip()) > 500:
                break
        
        if not extracted_text:
            return {
                "detected_sub_category": "",
                "confidence": 0.0,
                "reasoning": "Could not extract text from document or document is empty",
                "indicators_found": [],
                "verification_method": "error",
                "pages_scanned": pages_scanned
            }
        
        # Use LLM to detect document type
        detection_result = self._llm_detect_document_type(
            text_sample=extracted_text,
            main_category=main_category,
            valid_sub_categories=valid_sub_categories,
            filename=filename
        )
        
        detected_sub_category = detection_result.get("detected_type", "")
        confidence = detection_result.get("confidence", 0.0)
        reasoning = detection_result.get("reasoning", "")
        indicators_found = detection_result.get("indicators_found", [])
        
        # Check for signatures/stamps in PDF (only for PDF files)
        signature_status = None
        stamp_status = None
        if is_pdf:
            sig_stamp_result = self._detect_signature_or_stamp(file_path)
            signature_status = sig_stamp_result.get("has_signature", None)
            stamp_status = sig_stamp_result.get("has_stamp", None)
            
            # Validate "Signed and Stamped" categories against actual signature/stamp detection
            if "Signed and Stamped" in detected_sub_category:
                has_signature_or_stamp = (signature_status is True) or (stamp_status is True)
                no_signature_or_stamp = (signature_status is False) and (stamp_status is False)
                
                if no_signature_or_stamp:
                    # No signature/stamp detected - modify category to indicate unsigned status
                    # Change "Signed and Stamped Table of Benefits" to "Table of Benefits (Unsigned)"
                    # Change "Signed and Stamped Quote" to "Quote (Unsigned)"
                    original_category = detected_sub_category
                    if "Table of Benefits" in detected_sub_category:
                        detected_sub_category = "Table of Benefits (Unsigned)"
                        doc_type = "Table of Benefits"
                    elif "Quote" in detected_sub_category:
                        detected_sub_category = "Quote (Unsigned)"
                        doc_type = "Quote"
                    else:
                        # Generic fallback - remove "Signed and Stamped" prefix
                        doc_type = detected_sub_category.replace("Signed and Stamped ", "").strip()
                        detected_sub_category = doc_type + " (Unsigned)"
                    
                    # Update reasoning to be clear
                    reasoning = f"The document is a {doc_type}, but no signature or stamp was detected in the PDF. The document appears to be unsigned/unstamped."
                    # Reduce confidence significantly when mismatch detected
                    confidence = max(confidence * 0.70, 0.35)  # Reduce by 30% but keep minimum 0.35
                    indicators_found.append("⚠️ No signature or stamp detected - document is unsigned")
                elif has_signature_or_stamp:
                    # Signature/stamp detected - validation passed, keep original category name
                    if signature_status:
                        indicators_found.append("✓ Signature detected in PDF")
                    if stamp_status:
                        indicators_found.append("✓ Stamp detected in PDF")
                # If signature_status/stamp_status is None, detection failed - don't adjust
        
        return {
            "detected_sub_category": detected_sub_category,
            "confidence": round(confidence * 100, 2),  # Convert to percentage
            "reasoning": reasoning,
            "indicators_found": indicators_found,
            "verification_method": "llm_detection",
            "pages_scanned": pages_scanned,
            "signature_status": signature_status,  # True/False/None
            "stamp_status": stamp_status  # True/False/None
        }
    
    def _llm_detect_document_type(
        self,
        text_sample: str,
        main_category: str,
        valid_sub_categories: List[str],
        filename: str = ""
    ) -> Dict[str, Any]:
        """
        Use LLM to detect which sub-category the document matches
        
        Args:
            text_sample: Extracted text from document
            main_category: Main category
            valid_sub_categories: List of valid sub-categories for this main category
            filename: Filename for context
            
        Returns:
            Dictionary with detected_type, confidence, reasoning, indicators_found
        """
        # STRONG FILENAME-BASED PRIORITY: If filename contains "KYC" or "forms", prioritize KYC Form
        filename_lower = filename.lower() if filename else ""
        if main_category == "KYC Documents" and "KYC Form" in valid_sub_categories:
            if ("kyc" in filename_lower and "form" in filename_lower) or ("kyc" in filename_lower and "forms" in filename_lower):
                # Filename strongly suggests KYC Form - check if text also supports it
                text_lower = text_sample.lower()
                # Check if text contains KYC form indicators
                kyc_form_indicators = [
                    "know your customer",
                    "kyc form",
                    "kyc – company details",
                    "registered name of the company",
                    "company type",
                    "business activity"
                ]
                has_kyc_form_indicators = any(indicator in text_lower for indicator in kyc_form_indicators)
                
                if has_kyc_form_indicators:
                    # Filename AND content suggest KYC Form - return immediately with high confidence
                    return {
                        "detected_type": "KYC Form",
                        "confidence": 0.95,
                        "reasoning": f"Filename '{filename}' contains 'KYC' and 'form(s)', and document content contains KYC form indicators (form fields for company details). This is clearly a KYC Form, not a Certificate of Incumbency.",
                        "indicators_found": ["Filename contains 'KYC' and 'form(s)'", "Document contains KYC form structure with company detail fields"]
                    }
        
        # STRONG FILENAME-BASED PRIORITY: If filename contains "quote", prioritize "Signed and Stamped Quote"
        if main_category == "Document verification" and "Signed and Stamped Quote" in valid_sub_categories:
            if "quote" in filename_lower:
                # Filename strongly suggests Quote - check if text also supports it
                text_lower = text_sample.lower()
                # Check if text contains quote indicators
                quote_indicators = [
                    "quote",
                    "quotation",
                    "premium",
                    "coverage",
                    "policy",
                    "insurance",
                    "signed",
                    "stamped"
                ]
                has_quote_indicators = sum(1 for indicator in quote_indicators if indicator in text_lower) >= 3
                
                if has_quote_indicators:
                    # Filename AND content suggest Quote - return immediately with high confidence
                    return {
                        "detected_type": "Signed and Stamped Quote",
                        "confidence": 0.95,
                        "reasoning": f"Filename '{filename}' contains 'quote', and document content contains quote indicators (premium, coverage, insurance pricing). This is clearly a Quote document, not a Ratesheet (which is Excel/CSV format only).",
                        "indicators_found": ["Filename contains 'quote'", "Document contains quote/pricing information"]
                    }
        
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        
        # Build detection prompt
        prompt = self._build_detection_prompt(text_sample, main_category, valid_sub_categories, filename)
        
        try:
            if llm_provider == 'openai':
                result = self._call_openai_llm(prompt)
            elif llm_provider == 'anthropic':
                result = self._call_anthropic_llm(prompt)
            else:
                raise ValueError(f"LLM provider {llm_provider} not supported")
            
            # POST-PROCESSING: Override if filename strongly suggests KYC Form but LLM detected something else
            detected_type = result.get("detected_type", "")
            if main_category == "KYC Documents" and "KYC Form" in valid_sub_categories:
                if ("kyc" in filename_lower and "form" in filename_lower) or ("kyc" in filename_lower and "forms" in filename_lower):
                    if detected_type != "KYC Form":
                        # Filename strongly suggests KYC Form but LLM detected something else
                        # Check if detected type is Certificate of Incumbency (common confusion)
                        if detected_type == "Certificate of Incumbency / Company Extract":
                            # Override: Filename takes priority
                            result["detected_type"] = "KYC Form"
                            result["confidence"] = max(result.get("confidence", 0.0), 0.9)
                            result["reasoning"] = f"Filename '{filename}' contains 'KYC' and 'form(s)' which strongly indicates this is a KYC Form. The document may mention 'Certificate of Incumbency' as a reference or requirement, but the document itself is a KYC Form to fill out. Original reasoning: {result.get('reasoning', '')}"
                            if "Filename contains 'KYC' and 'form(s)'" not in result.get("indicators_found", []):
                                result.setdefault("indicators_found", []).insert(0, "Filename contains 'KYC' and 'form(s)'")
            
            # POST-PROCESSING: Override if PDF is detected as Ratesheet (Ratesheet is Excel/CSV ONLY)
            if main_category == "Document verification":
                # Check if file is PDF (from filename)
                is_pdf_from_filename = filename_lower.endswith('.pdf') if filename else False
                if is_pdf_from_filename and detected_type == "Ratesheet":
                    # PDF cannot be a Ratesheet - override to Quote or other appropriate type
                    if "Signed and Stamped Quote" in valid_sub_categories:
                        result["detected_type"] = "Signed and Stamped Quote"
                        result["confidence"] = max(result.get("confidence", 0.0), 0.85)
                        result["reasoning"] = f"Filename '{filename}' is a PDF file. Ratesheet is Excel/CSV format ONLY. This PDF document contains pricing/quote information, so it is classified as 'Signed and Stamped Quote'. Original reasoning: {result.get('reasoning', '')}"
                        if "PDF file (Ratesheet is Excel/CSV only)" not in result.get("indicators_found", []):
                            result.setdefault("indicators_found", []).insert(0, "PDF file (Ratesheet is Excel/CSV only)")
                elif "quote" in filename_lower and detected_type != "Signed and Stamped Quote":
                    # Filename contains "quote" but LLM detected something else - override
                    if "Signed and Stamped Quote" in valid_sub_categories:
                        result["detected_type"] = "Signed and Stamped Quote"
                        result["confidence"] = max(result.get("confidence", 0.0), 0.9)
                        result["reasoning"] = f"Filename '{filename}' contains 'quote' which strongly indicates this is a 'Signed and Stamped Quote' document. Original reasoning: {result.get('reasoning', '')}"
                        if "Filename contains 'quote'" not in result.get("indicators_found", []):
                            result.setdefault("indicators_found", []).insert(0, "Filename contains 'quote'")
            
            return result
        except Exception as e:
            return {
                "detected_type": "",
                "confidence": 0.0,
                "reasoning": f"LLM detection failed: {str(e)}",
                "indicators_found": []
            }
    
    def _build_detection_prompt(self, sample_text: str, main_category: str, valid_sub_categories: List[str], filename: str = "") -> str:
        """Build prompt for document type detection"""
        # Limit sample text to 2000 chars
        text_sample = sample_text[:2000] if len(sample_text) > 2000 else sample_text
        
        # Build sub-category list
        sub_categories_list = "\n".join([f"- {cat}" for cat in valid_sub_categories])
        
        # Add filename context if available
        filename_context = ""
        if filename:
            file_ext = Path(filename).suffix.lower()
            filename_context = f"\nFILE CONTEXT:\n- Filename: {filename}\n- File Type: {file_ext}\n"
        
        prompt = f"""Analyze the provided document and determine which sub-category it belongs to under the main category "{main_category}".

DOCUMENT TEXT:
{text_sample}
{filename_context}
MAIN CATEGORY: {main_category}

VALID SUB-CATEGORIES:
{sub_categories_list}

TASK:
1. Analyze the document content carefully
2. Pay special attention to the filename - if filename contains "KYC" or "forms", it's likely a KYC Form
3. Determine which sub-category best matches this document
4. Provide confidence score (0.0-1.0) indicating how certain you are
5. List specific indicators found in the document that support your detection

CRITICAL FILENAME PRIORITY RULES:
- **IF FILENAME CONTAINS "KYC" AND "form" OR "forms": The document MUST be classified as "KYC Form"**
- **IF FILENAME CONTAINS "quote": The document MUST be classified as "Signed and Stamped Quote" (if PDF)**
- Filename is a STRONG indicator - if filename is "KYC forms.pdf" or "KYC_form.pdf", it's almost certainly a KYC Form
- Even if the text mentions "Certificate of Incumbency", if filename contains "KYC" and "form(s)", it's a KYC Form that may be asking ABOUT certificates, not a certificate itself

IMPORTANT RULES:
- For "Census List": Document must contain personal/demographic fields (name, gender, location, salary, Emirates ID, passport, visa) - NEVER rates or pricing. Excel/CSV format ONLY (not PDF).
- For "Ratesheet": Document must contain rates, amounts, pricing, fees - NEVER personal details like name, gender, location, salary. **CRITICAL: Ratesheet is Excel/CSV format ONLY - PDF files with pricing should be classified as "Signed and Stamped Quote", NOT Ratesheet.**
- For "Signed and Stamped Quote": Document contains insurance premium quotes, pricing information, coverage details. PDF format. If filename contains "quote", it's almost certainly a Quote, not a Ratesheet. **NOTE: Classify as "Signed and Stamped Quote" based on content type (quote), regardless of whether signatures/stamps are visible in the text sample. The system will validate actual signature/stamp presence separately.**
- For "Signed and Stamped Table of Benefits": Document contains table of benefits, coverage details, policy terms, benefit schedules. PDF format. **NOTE: Classify as "Signed and Stamped Table of Benefits" based on content type (TOB/benefits table), regardless of whether signatures/stamps are visible in the text sample. The system will validate actual signature/stamp presence separately.**
- For "KYC Form": Document MUST be a FORM with:
  * Title explicitly mentioning "KYC" or "Know Your Customer" or "KYC Form" or "KYC – Company Details"
  * Form structure with labeled fields and spaces/lines to fill in
  * Form fields for company details (Registered Name, Trading Names, Company Type checkboxes, Business Activity, Registration Number, etc.)
  * Looks like a questionnaire/form to fill out, NOT an official certificate document
  * May mention other documents (like "Certificate of Incumbency") as requirements or references, but the document ITSELF is a form
- For "Certificate of Incumbency / Company Extract": Document MUST be an OFFICIAL CERTIFICATE:
  * Certificate language like "This is to certify", "Certificate", "Extract"
  * Issued by government authority or official registrar
  * Official seal/stamp/signature
  * NOT a form with fillable fields
  * If document title says "KYC Form" or "Know Your Customer", it's a KYC Form, NOT a Certificate
  * If filename contains "KYC" and "form(s)", it's a KYC Form, NOT a Certificate
- CRITICAL DISTINCTION: If a document MENTIONS "Certificate of Incumbency" in the text but has form fields and filename contains "KYC form(s)", it's a KYC Form that references certificates, NOT a Certificate of Incumbency itself
- Be accurate and specific - choose the sub-category that BEST matches the document content
- If unsure, choose the most likely match but indicate lower confidence

Respond in JSON format:
{{
    "detected_type": "exact sub-category name from the list above",
    "confidence": 0.0-1.0,
    "reasoning": "detailed explanation of why this sub-category was detected",
    "indicators_found": ["specific indicators found in the document"]
}}"""
        
        return prompt
    
    def _get_document_page_count(self, file_path: str, is_excel: bool = False) -> int:
        """
        Get total number of pages/sheets in document
        
        Args:
            file_path: Path to PDF or Excel file
            is_excel: Whether the file is an Excel file
            
        Returns:
            Total number of pages/sheets
        """
        try:
            file_ext = Path(file_path).suffix.lower()
            if file_ext in (".png", ".jpg", ".jpeg", ".tif", ".tiff"):
                return 1
            if is_excel:
                import pandas as pd
                excel_file = pd.ExcelFile(file_path)
                return len(excel_file.sheet_names)
            else:
                import fitz  # PyMuPDF
                pdf_document = fitz.open(file_path)
                page_count = len(pdf_document)
                pdf_document.close()
                return page_count
        except Exception as e:
            print(f"DEBUG: Could not determine page count: {e}")
            return 0

    def _try_extract_text_pages(self, file_path: str, max_pages: int) -> Optional[List[str]]:
        """
        Fast path for text-based PDFs: extract up to max_pages once and cache.
        If PDF appears image-based (low text), return None so Textract can be used.
        """
        try:
            file_ext = Path(file_path).suffix.lower()
            if file_ext in (".png", ".jpg", ".jpeg", ".tif", ".tiff"):
                return None
            import fitz  # PyMuPDF
            pdf_document = fitz.open(file_path)
            total_pages = len(pdf_document)
            pages_to_extract = min(max_pages, total_pages)
            extracted_pages = []
            for page_num in range(pages_to_extract):
                page = pdf_document[page_num]
                page_text = page.get_text()
                extracted_pages.append(page_text or "")
            pdf_document.close()

            combined_text = "\n\n".join(extracted_pages)
            min_text_threshold = 50 * pages_to_extract
            if len(combined_text.strip()) < min_text_threshold:
                return None
            return extracted_pages
        except Exception:
            return None
    
    def _extract_pages_incremental(self, file_path: str, num_pages: int, is_excel: bool = False, textract_cache: Optional[Dict[str, Any]] = None) -> Tuple[str, Optional[Dict[str, Any]]]:
        """
        Extract text from first N pages of PDF or Excel file
        Incremental extraction - only extracts what's needed
        Automatically detects image-based PDFs and uses AWS Textract for OCR
        
        Args:
            file_path: Path to PDF or Excel file
            num_pages: Number of pages/sheets to extract (1, 2, 3, etc.)
            is_excel: Whether the file is an Excel file
            
        Returns:
            Extracted text from first N pages/sheets
        """
        if is_excel:
            return self._extract_excel_text(file_path, num_pages, textract_cache)

        file_ext = Path(file_path).suffix.lower()
        is_image = file_ext in (".png", ".jpg", ".jpeg", ".tif", ".tiff")
        if is_image:
            if not self.textract_parser:
                raise ValueError("Image files require AWS Textract to be configured for OCR")
            if textract_cache is None:
                textract_cache = self.textract_parser.analyze_document(file_path)
            full_text = textract_cache.get("raw_text", "") if textract_cache else ""
            max_chars = min(1500 * num_pages, 3000)
            return (full_text[:max_chars] if len(full_text) > max_chars else full_text), textract_cache
        
        # Try text-based extraction first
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
            
            # Check if this is an image-based PDF (very little or no text extracted)
            # Threshold: less than 50 characters per page suggests image-based PDF
            min_text_threshold = 50 * pages_to_extract
            
            if len(combined_text.strip()) < min_text_threshold and self.textract_parser:
                # Likely an image-based PDF, use Textract for OCR
                # Use cached Textract result if available (to avoid calling it multiple times)
                if textract_cache is None:
                    print(f"DEBUG: Detected image-based PDF (only {len(combined_text)} chars extracted). Using AWS Textract for OCR...")
                    try:
                        # Try direct PDF analysis first
                        textract_cache = self.textract_parser.analyze_document(file_path)
                        print(f"DEBUG: Textract extracted text from image-based PDF (cached for reuse)")
                    except Exception as textract_error:
                        error_str = str(textract_error)
                        # If direct PDF analysis fails, try converting PDF pages to images and using detect_document_text
                        if "UnsupportedDocumentException" in error_str or "unsupported document format" in error_str.lower():
                            print(f"DEBUG: Direct PDF analysis failed ({error_str}). Trying PDF-to-image conversion with OCR...")
                            try:
                                # Convert PDF pages to images and use detect_document_text
                                textract_cache = self._extract_text_from_pdf_as_images(file_path, pages_to_extract)
                                if textract_cache and textract_cache.get("raw_text"):
                                    print(f"DEBUG: Successfully extracted text using PDF-to-image OCR method")
                                else:
                                    print(f"DEBUG: PDF-to-image OCR didn't extract text")
                                    textract_cache = {"raw_text": ""}
                            except Exception as image_error:
                                print(f"DEBUG: PDF-to-image OCR also failed: {image_error}")
                                textract_cache = {"raw_text": ""}
                        else:
                            print(f"DEBUG: Textract failed: {textract_error}. Using PyMuPDF result.")
                            textract_cache = {"raw_text": ""}  # Cache empty result to avoid retrying
                
                full_text = textract_cache.get("raw_text", "") if textract_cache else ""
                
                if full_text and len(full_text.strip()) > len(combined_text.strip()):
                    # Textract found more text, use it
                    # Limit to reasonable size for LLM (slice for incremental processing)
                    max_chars = min(1500 * num_pages, 3000)
                    sliced_text = full_text[:max_chars] if len(full_text) > max_chars else full_text
                    return sliced_text, textract_cache
                else:
                    # Textract didn't help, return what we have
                    print(f"DEBUG: Textract didn't extract more text, using PyMuPDF result")
                    max_chars = min(1500 * num_pages, 3000)
                    if len(combined_text) > max_chars:
                        combined_text = combined_text[:max_chars]
                    return combined_text, textract_cache
            
            # Text-based PDF - use extracted text
            max_chars = min(1500 * num_pages, 3000)
            if len(combined_text) > max_chars:
                combined_text = combined_text[:max_chars]
            
            return combined_text, textract_cache
            
        except ImportError:
            raise ValueError("PyMuPDF is required. Install with: pip install PyMuPDF")
        except Exception as e:
            # If text extraction fails completely, try Textract as fallback
            if self.textract_parser:
                # Use cached Textract result if available
                if textract_cache is None:
                    try:
                        print(f"DEBUG: PyMuPDF extraction failed: {e}. Trying AWS Textract as fallback...")
                        textract_cache = self.textract_parser.analyze_document(file_path)
                        print(f"DEBUG: Textract successfully extracted text (cached for reuse)")
                    except Exception as textract_error:
                        print(f"DEBUG: Textract fallback also failed: {textract_error}")
                        raise ValueError(f"Failed to extract text from PDF. PyMuPDF error: {str(e)}. Textract error: {str(textract_error)}")
                
                full_text = textract_cache.get("raw_text", "") if textract_cache else ""
                if full_text:
                    # Limit to first portion
                    max_chars = min(1500 * num_pages, 3000)
                    return (full_text[:max_chars] if len(full_text) > max_chars else full_text), textract_cache
            
            raise ValueError(f"Failed to extract text from PDF: {str(e)}")
    
    def _extract_text_from_pdf_as_images(self, file_path: str, num_pages: int) -> Optional[Dict[str, Any]]:
        """
        Convert PDF pages to images and extract text using Textract detect_document_text
        This is a fallback when direct PDF analysis fails
        
        Args:
            file_path: Path to PDF file
            num_pages: Number of pages to process
            
        Returns:
            Dictionary with raw_text extracted from images, or None if failed
        """
        if not self.textract_parser or not self.textract_parser.client:
            return None
        
        try:
            import fitz  # PyMuPDF
            from PIL import Image
            import io
            import warnings
            
            # Suppress PIL decompression bomb warnings - we'll handle size limits ourselves
            warnings.filterwarnings('ignore', category=Image.DecompressionBombWarning)
            
            pdf_document = fitz.open(file_path)
            total_pages = min(num_pages, len(pdf_document))
            
            all_text_blocks = []
            
            for page_num in range(total_pages):
                page = pdf_document[page_num]
                
                # Check page dimensions to determine appropriate DPI
                # Large pages need lower DPI to avoid creating oversized images
                page_rect = page.rect
                page_width_inches = page_rect.width / 72
                page_height_inches = page_rect.height / 72
                
                # Calculate max DPI that won't exceed Textract's 10,000 pixel limit
                max_dimension = 10000
                max_dpi_from_width = (max_dimension / page_width_inches) if page_width_inches > 0 else 300
                max_dpi_from_height = (max_dimension / page_height_inches) if page_height_inches > 0 else 300
                max_safe_dpi = min(max_dpi_from_width, max_dpi_from_height, 200)  # Cap at 200 DPI for safety
                
                # Use calculated DPI or 200, whichever is lower
                dpi = max(150, int(max_safe_dpi))  # Minimum 150 DPI for readability
                print(f"DEBUG: Page {page_num + 1} size: {page_width_inches:.1f}\" x {page_height_inches:.1f}\", using DPI: {dpi}")
                
                mat = fitz.Matrix(dpi/72, dpi/72)
                pix = page.get_pixmap(matrix=mat)
                
                # Convert to PIL Image
                img_data = pix.tobytes("png")
                image = Image.open(io.BytesIO(img_data))
                
                # AWS Textract limits: max 10,000 x 10,000 pixels, max 5MB file size
                max_dimension = 10000
                max_file_size_mb = 4.5  # Leave some margin below 5MB limit
                
                # Check if image needs resizing
                width, height = image.size
                needs_resize = False
                
                if width > max_dimension or height > max_dimension:
                    # Calculate scale factor to fit within max dimensions
                    scale = min(max_dimension / width, max_dimension / height)
                    new_width = int(width * scale)
                    new_height = int(height * scale)
                    image = image.resize((new_width, new_height), Image.Resampling.LANCZOS)
                    print(f"DEBUG: Resized page {page_num + 1} image from {width}x{height} to {new_width}x{new_height} pixels")
                    needs_resize = True
                
                # Convert PIL Image to bytes (PNG format)
                img_bytes = io.BytesIO()
                image.save(img_bytes, format='PNG', optimize=True)
                img_bytes.seek(0)
                image_bytes = img_bytes.read()
                
                # Check file size and resize if needed (with JPEG compression if PNG is too large)
                file_size_mb = len(image_bytes) / (1024 * 1024)
                if file_size_mb > max_file_size_mb:
                    # Try JPEG with quality 85 to reduce file size
                    print(f"DEBUG: PNG too large ({file_size_mb:.2f}MB), converting to JPEG...")
                    img_bytes_jpeg = io.BytesIO()
                    # Convert RGBA to RGB if needed (JPEG doesn't support transparency)
                    if image.mode == 'RGBA':
                        rgb_image = Image.new('RGB', image.size, (255, 255, 255))
                        rgb_image.paste(image, mask=image.split()[3])
                        image = rgb_image
                    image.save(img_bytes_jpeg, format='JPEG', quality=85, optimize=True)
                    img_bytes_jpeg.seek(0)
                    image_bytes = img_bytes_jpeg.read()
                    file_size_mb = len(image_bytes) / (1024 * 1024)
                    print(f"DEBUG: JPEG size: {file_size_mb:.2f}MB")
                    
                    # If still too large, resize more aggressively
                    if file_size_mb > max_file_size_mb:
                        # Resize to reduce file size further
                        scale_factor = (max_file_size_mb / file_size_mb) ** 0.5  # Square root for area
                        new_width = int(image.size[0] * scale_factor)
                        new_height = int(image.size[1] * scale_factor)
                        image = image.resize((new_width, new_height), Image.Resampling.LANCZOS)
                        img_bytes_jpeg = io.BytesIO()
                        image.save(img_bytes_jpeg, format='JPEG', quality=85, optimize=True)
                        img_bytes_jpeg.seek(0)
                        image_bytes = img_bytes_jpeg.read()
                        print(f"DEBUG: Further resized to {new_width}x{new_height} pixels, size: {len(image_bytes)/(1024*1024):.2f}MB")
                
                # Use AWS Textract detect_document_text on image
                try:
                    response = self.textract_parser.client.detect_document_text(
                        Document={'Bytes': image_bytes}
                    )
                    
                    # Extract text from response
                    page_text_blocks = []
                    for block in response.get('Blocks', []):
                        if block.get('BlockType') == 'LINE':
                            text = block.get('Text', '').strip()
                            if text:
                                page_text_blocks.append(text)
                    
                    if page_text_blocks:
                        all_text_blocks.extend(page_text_blocks)
                        print(f"DEBUG: Extracted {len(page_text_blocks)} text lines from page {page_num + 1}")
                    
                except Exception as textract_error:
                    error_str = str(textract_error)
                    # Check if it's a size/parameter error
                    if "InvalidParameterException" in error_str or "invalid parameters" in error_str.lower():
                        print(f"DEBUG: Textract failed for page {page_num + 1} due to invalid parameters (likely image too large). Attempting with smaller image...")
                        # Try with even smaller image (max 4000x4000, lower quality JPEG)
                        try:
                            # Get original image again if we modified it
                            if 'image' not in locals() or image.size[0] > 4000 or image.size[1] > 4000:
                                # Re-render at lower DPI
                                page = pdf_document[page_num]
                                dpi = 150  # Lower DPI for retry
                                mat = fitz.Matrix(dpi/72, dpi/72)
                                pix = page.get_pixmap(matrix=mat)
                                img_data = pix.tobytes("png")
                                image = Image.open(io.BytesIO(img_data))
                            
                            # Resize to max 4000x4000
                            max_retry_dim = 4000
                            if image.size[0] > max_retry_dim or image.size[1] > max_retry_dim:
                                scale = min(max_retry_dim / image.size[0], max_retry_dim / image.size[1])
                                new_width = int(image.size[0] * scale)
                                new_height = int(image.size[1] * scale)
                                image = image.resize((new_width, new_height), Image.Resampling.LANCZOS)
                                print(f"DEBUG: Resized to {new_width}x{new_height} for retry")
                            
                            # Convert to JPEG with lower quality (70) for smaller file size
                            img_bytes_jpeg = io.BytesIO()
                            if image.mode == 'RGBA':
                                rgb_image = Image.new('RGB', image.size, (255, 255, 255))
                                rgb_image.paste(image, mask=image.split()[3])
                                image = rgb_image
                            image.save(img_bytes_jpeg, format='JPEG', quality=70, optimize=True)
                            img_bytes_jpeg.seek(0)
                            retry_image_bytes = img_bytes_jpeg.read()
                            retry_size_mb = len(retry_image_bytes) / (1024 * 1024)
                            print(f"DEBUG: Retry image size: {retry_size_mb:.2f}MB")
                            
                            # Retry Textract with smaller image
                            response = self.textract_parser.client.detect_document_text(
                                Document={'Bytes': retry_image_bytes}
                            )
                            
                            # Extract text from response
                            page_text_blocks = []
                            for block in response.get('Blocks', []):
                                if block.get('BlockType') == 'LINE':
                                    text = block.get('Text', '').strip()
                                    if text:
                                        page_text_blocks.append(text)
                            
                            if page_text_blocks:
                                all_text_blocks.extend(page_text_blocks)
                                print(f"DEBUG: Successfully extracted {len(page_text_blocks)} text lines from page {page_num + 1} after resizing")
                                continue
                            else:
                                print(f"DEBUG: Retry succeeded but no text extracted from page {page_num + 1}")
                        except Exception as retry_error:
                            print(f"DEBUG: Retry with smaller image also failed for page {page_num + 1}: {retry_error}")
                    else:
                        print(f"DEBUG: Textract failed for page {page_num + 1}: {textract_error}")
                    continue
            
            pdf_document.close()
            
            if all_text_blocks:
                combined_text = '\n'.join(all_text_blocks)
                print(f"DEBUG: Successfully extracted {len(combined_text)} characters from {total_pages} pages using PDF-to-image OCR")
                return {"raw_text": combined_text, "pages_scanned": total_pages}
            else:
                print(f"DEBUG: No text extracted from PDF pages using PDF-to-image OCR after processing {total_pages} pages")
                return {"raw_text": "", "pages_scanned": total_pages}  # Return empty but with page count
                
        except ImportError:
            print(f"DEBUG: PyMuPDF not available for PDF-to-image conversion")
            return {"raw_text": "", "pages_scanned": 0}
        except Exception as e:
            print(f"DEBUG: PDF-to-image OCR extraction failed: {e}")
            import traceback
            traceback.print_exc()
            return {"raw_text": "", "pages_scanned": 0}
    
    def _extract_excel_text(self, file_path: str, num_sheets: int = 1, textract_cache: Optional[Dict[str, Any]] = None) -> Tuple[str, Optional[Dict[str, Any]]]:
        """
        Extract text from Excel file
        
        Args:
            file_path: Path to Excel file
            num_sheets: Number of sheets to extract (default: 1)
            textract_cache: Cached Textract result (not used for Excel, but kept for consistency)
            
        Returns:
            Tuple of (extracted text, textract_cache)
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
            
            return combined_text, textract_cache
            
        except ImportError:
            raise ValueError("pandas and openpyxl are required for Excel file processing. Install with: pip install pandas openpyxl")
        except Exception as e:
            raise ValueError(f"Failed to extract text from Excel file: {str(e)}")
    
    def _llm_verification(
        self,
        text_sample: str,
        main_category: str,
        sub_category: str,
        filename: str = ""
    ) -> Dict[str, Any]:
        """
        LLM-based verification using text sample
        
        Args:
            text_sample: Extracted text from document
            main_category: Main category ("Document verification" or "KYC Documents")
            sub_category: Sub-category name
            filename: Filename for context hints
            
        Returns:
            Dictionary with verification result
        """
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        
        # Build concise prompt
        prompt = self._build_verification_prompt(text_sample, main_category, sub_category, filename=filename)
        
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
    
    def _build_verification_prompt(self, sample_text: str, main_category: str, sub_category: str, filename: str = "") -> str:
        """Build strict verification prompt with clear definitions"""
        # Limit sample text to 2000 chars (enough for 1-2 pages)
        text_sample = sample_text[:2000] if len(sample_text) > 2000 else sample_text
        
        # Determine file type from filename
        file_ext = Path(filename).suffix.lower() if filename else ""
        is_excel = file_ext in ['.xlsx', '.xls', '.csv']
        is_pdf = file_ext == '.pdf'
        
        # Build sub-category list based on main category
        if main_category == "Document verification":
            sub_categories_list = "\n".join([f"- {cat}" for cat in self.DOCUMENT_VERIFICATION_SUB_CATEGORIES])
        elif main_category == "KYC Documents":
            sub_categories_list = "\n".join([f"- {cat}" for cat in self.KYC_DOCUMENTS_SUB_CATEGORIES])
        else:
            sub_categories_list = ""
        
        # Get specific definition for the sub-category
        sub_category_definition = self._get_sub_category_definition(sub_category, main_category)
        
        # Add filename context if available
        filename_context = ""
        if filename:
            filename_lower = filename.lower()
            # Add filename hints for Excel files
            if is_excel:
                filename_context = f"\nFILE CONTEXT:\n- Filename: {filename}\n- File Type: Excel/CSV ({file_ext})\n"
                # Add filename-based hints
                if "census" in filename_lower and sub_category == "Census List":
                    filename_context += "- IMPORTANT: Filename contains 'census' and file is Excel/CSV - this strongly suggests it's a Census List\n"
                elif ("rate" in filename_lower or "ratesheet" in filename_lower) and sub_category == "Ratesheet":
                    filename_context += "- IMPORTANT: Filename contains 'rate' or 'ratesheet' and file is Excel/CSV - this strongly suggests it's a Ratesheet\n"
            elif is_pdf:
                filename_context = f"\nFILE CONTEXT:\n- Filename: {filename}\n- File Type: PDF\n"
        
        # Build strict prompt with clear definitions
        prompt = f"""You are a strict document verification expert. Your task is to verify if the provided document EXACTLY matches the sub-category "{sub_category}".

CRITICAL RULES:
1. Set "is_match" to TRUE ONLY if the document is EXACTLY the type specified by "{sub_category}"
2. Set "is_match" to FALSE if:
   - The document is a different sub-category
   - The document contains similar keywords but is NOT the exact type
   - The document type is ambiguous or unclear
3. Be VERY STRICT - false positives are unacceptable
4. If reasoning indicates it's NOT a match, is_match MUST be FALSE
5. For Excel/CSV files: When Excel is converted to text, the structure may not be obvious, but the CONTENT matters more than format appearance

SUB-CATEGORY DEFINITION:
{sub_category_definition}
{filename_context}
DOCUMENT TEXT TO VERIFY:
{text_sample}

VALID SUB-CATEGORIES FOR {main_category}:
{sub_categories_list}

VERIFICATION INSTRUCTIONS:
- Analyze the document content carefully
- Check if it matches the EXACT definition of "{sub_category}"
- If the document is clearly a different type, set is_match to FALSE
- If unsure, set is_match to FALSE (be conservative)
- Look for specific, unambiguous indicators that match "{sub_category}"

EXAMPLES OF FALSE MATCHES TO AVOID:
- An employee list should NOT match "Medical Application Form" just because it has employee details
- A Census List should NOT match "Ratesheet" - they are completely different document types
- A Table of Benefits should NOT match "Signed and Stamped Quote" - they are different documents
- A questionnaire should NOT match multiple categories - it should match only its specific type

Respond in JSON format:
{{
    "is_match": true/false,
    "confidence": 0.0-1.0,
    "detected_type": "actual sub-category found (only if different from selected, otherwise empty string)",
    "reasoning": "detailed explanation of why it matches or doesn't match",
    "indicators_found": ["specific indicators that match or don't match"]
}}

Remember: When in doubt, set is_match to FALSE. Accuracy is more important than matching."""
        
        return prompt
    
    def _get_sub_category_definition(self, sub_category: str, main_category: str) -> str:
        """Get specific definition for a sub-category to help LLM verify accurately"""
        definitions = {
            "Document verification": {
                "Signed and Stamped Quote": """A QUOTE document that contains:
- Insurance premium quotes/pricing information
- Must be SIGNED and STAMPED
- Contains pricing, coverage details, and terms
- NOT a Table of Benefits (different document)
- NOT a questionnaire or application form""",
                
                "Signed and Stamped Table of Benefits": """A TABLE OF BENEFITS document that contains:
- Detailed list of medical benefits and coverage limits
- Must be SIGNED and STAMPED
- Contains benefit categories, limits, deductibles, co-payments
- NOT a Quote (different document)
- NOT a questionnaire or application form""",
                
                "Medical Application Form": """A MEDICAL APPLICATION FORM that contains:
- Form fields for medical history, health conditions
- Questions about medical conditions, treatments
- Application for medical insurance coverage
- NOT an employee list or census
- NOT a questionnaire (different type)""",
                
                "Standard Questionnaire": """A STANDARD QUESTIONNAIRE that contains:
- Questions about health, medical history, or insurance needs
- Form-style questions with answer fields
- Questionnaire format (not an application form)
- NOT an employee list
- NOT a quote or table of benefits""",
                
                "Census List": """A CENSUS LIST (Excel/CSV format) that contains:
- List of employees/members with personal details
- Columns: Name, Emirates ID, Passport, Visa, DOB, etc.
- Demographic and identification data
- Excel or CSV format ONLY (not PDF)
- NOT a Ratesheet (completely different - ratesheet has pricing/rates)
- NOT an employee list PDF (different format)""",
                
                "Ratesheet": """A RATESHEET (Excel/CSV format) that contains:
- Insurance rates, premiums, pricing information
- Fee structures, commission rates, pricing tiers, rate tables
- Pricing data, premium calculations, fee allocations
- Excel or CSV format ONLY (not PDF)
- When Excel is converted to text, it shows pricing/rate data
- If filename contains "rate" or "ratesheet" and file is Excel/CSV, it's likely a Ratesheet
- NOT a Census List (completely different - census has employee/member personal data, not pricing)
- NOT a quote PDF (different format)""",
                
                "Certificate of Continuity (COC) – for Abu Dhabi policy": """A CERTIFICATE OF CONTINUITY document that contains:
- Certificate format with continuity information
- Abu Dhabi policy specific information
- Certificate of insurance continuity
- NOT an employee list
- NOT a questionnaire""",
                
                "Member Documents": """MEMBER DOCUMENTS that contain:
- Individual member-specific documents
- Personal identification documents
- Member-related certificates or forms
- Individual member information
- NOT group documents or lists
- NOT questionnaires or application forms
- NOT employee lists or census data""",
                
                "Member Documents – if member wise, they need to upload (ei. Golden visa, Change status form / Birth Certificate)": """MEMBER DOCUMENTS that contain:
- Golden visa documents
- Change status forms
- Birth certificates
- Individual member-specific documents
- NOT group documents or lists
- NOT questionnaires or application forms""",
                
                "LSB declaration": """An LSB (Letter of Substitution) DECLARATION that contains:
- LSB declaration text
- Letter of substitution information
- Declaration format
- NOT an employee list
- NOT a questionnaire""",
                
                "MOL list / Employee list": """An MOL LIST or EMPLOYEE LIST (PDF format) that contains:
- List of employees with details (names, job titles, passport info)
- Employee information in list format
- MOL (Ministry of Labour) related employee data
- PDF format (not Excel)
- NOT a Census List Excel (different format)
- NOT a questionnaire or application form"""
            },
            "KYC Documents": {
                "Trade License copy including Partners page": """A TRADE LICENSE document that contains:
- Trade license number and details
- Business license information
- Partners page with partner details
- NOT Articles of Association (different document)
- NOT VAT Certificate (different document)""",
                
                "VAT Certificate": """A VAT CERTIFICATE that contains:
- VAT registration number
- Tax registration certificate
- Value Added Tax certificate
- NOT a Trade License (different document)
- NOT an Establishment Card (different document)""",
                
                "Establishment Card": """An ESTABLISHMENT CARD that contains:
                - Establishment card title/heading
                - General Directorate of Residency and Foreigners Affairs
                - Establishment card specific format
                - NOT a Trade License (different document)
                - NOT a VAT Certificate (different document)""",
                
                "KYC Form": """A KYC (Know Your Customer) FORM that contains:
                - Form title explicitly mentioning "KYC" or "Know Your Customer" or "KYC Form" or "KYC – Company Details"
                - Form structure with labeled fields/sections and spaces/lines to fill in (FORM format, not certificate format)
                - Company details section with form fields for:
                  * Registered name of company (with blank line/field to fill)
                  * Trading names (if any) (with blank line/field to fill)
                  * Company type checkboxes (Limited Liability, Public Shareholding, Private Shareholding, Partnership, etc.)
                  * Business activity/activities (with blank line/field to fill)
                  * Company registration number (with blank line/field to fill)
                  * Place of registration (with blank line/field to fill)
                  * Place of incorporation (with blank line/field to fill)
                - Form fields with labels followed by blank spaces/lines/boxes to fill in (typical form structure)
                - May be filled out (handwritten or typed) - shows it's a form to complete
                - Looks like a form/questionnaire with fields to fill, NOT an official certificate document
                - If filename contains "KYC" or "forms", it's likely a KYC Form
                - NOT a Certificate of Incumbency (that's an official certificate document issued by authority, not a form to fill)
                - NOT a Trade License (different document)
                - NOT an Establishment Card (different document)
                - NOT a VAT Certificate (different document)""",
                
                "Certificate of Incumbency / Company Extract": """A CERTIFICATE OF INCUMBENCY or COMPANY EXTRACT that contains:
                - Official certificate/document format (not a form)
                - Issued by a government authority or official registrar
                - Certificate language like "This is to certify", "Certificate", "Extract"
                - Company details presented as official information (not form fields)
                - May include company name, registration details, directors, shareholders
                - Official seal, stamp, or signature from issuing authority
                - Certificate/document format, NOT a form with fillable fields
                - NOT a KYC Form (KYC Form is a form to fill out, not an official certificate)
                - NOT a Trade License (different document)
                - NOT a VAT Certificate (different document)"""
            }
        }
        
        category_defs = definitions.get(main_category, {})
        return category_defs.get(sub_category, f'A document of type "{sub_category}"')
    
    def _call_openai_llm(self, prompt: str) -> Dict[str, Any]:
        """Call OpenAI for document verification"""
        try:
            # Get cached client (initialized once)
            client = self._get_openai_client()
            model = getattr(settings, 'OPENAI_MODEL', 'gpt-3.5-turbo')  # Use cheaper model for verification
            
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": "You are a STRICT document verification expert. Be very conservative - only match documents that EXACTLY match the specified type. When in doubt, set is_match to FALSE. Always return valid JSON."},
                    {"role": "user", "content": prompt}
                ],
                temperature=0.0,  # Zero temperature for most accurate verification
                response_format={"type": "json_object"},
                max_tokens=300  # More tokens for detailed reasoning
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
                max_tokens=300,  # More tokens for detailed reasoning
                temperature=0.0,  # Zero temperature for most accurate verification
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
    
    def _detect_signature_or_stamp(self, file_path: str) -> Dict[str, Any]:
        """
        Detect if PDF contains signatures or stamps
        
        Args:
            file_path: Path to PDF file
            
        Returns:
            {
                "has_signature": bool or None (True/False/None if detection failed),
                "has_stamp": bool or None (True/False/None if detection failed),
                "signature_indicators": List[str],
                "stamp_indicators": List[str]
            }
        """
        try:
            import fitz  # PyMuPDF
            pdf_document = fitz.open(file_path)
            
            has_signature = False
            has_stamp = False
            signature_indicators = []
            stamp_indicators = []
            
            # Check all pages (signatures/stamps can be on any page, usually last page)
            total_pages = len(pdf_document)
            # Check all pages, but prioritize last page and first few pages
            pages_to_check_list = list(range(total_pages))
            # Reorder to check last page first (most common location)
            if total_pages > 1:
                pages_to_check_list = [total_pages - 1] + [i for i in range(total_pages - 1)]
            
            for page_num in pages_to_check_list:
                page = pdf_document[page_num]
                
                # 1. Check for signature/stamp annotations/widgets
                annots = page.annots()
                for annot in annots:
                    annot_type = annot.type[1] if annot.type else ""  # Get type name
                    annot_info = annot.info
                    
                    # Check for signature field/widget
                    if annot_type in ["Sig", "Widget"] or "signature" in str(annot_info).lower():
                        has_signature = True
                        signature_indicators.append(f"Signature annotation found on page {page_num + 1}")
                    
                    # Check for stamp annotation
                    if "stamp" in str(annot_info).lower() or annot_type == "Stamp":
                        has_stamp = True
                        stamp_indicators.append(f"Stamp annotation found on page {page_num + 1}")
                
                # 2. Check for images (signatures/stamps are often images)
                # Focus on detecting actual visual signatures and stamps like:
                # - Circular stamps (aspect ratio ~1.0, reasonable size, often in bottom portion)
                # - Handwritten signatures (cursive-like, in bottom portion, reasonable size)
                image_list = page.get_images()
                page_rect = page.rect
                page_height = page_rect.height
                page_width = page_rect.width
                
                for img_index, img in enumerate(image_list):
                    # Get image position
                    img_rects = page.get_image_rects(img[0])  # img[0] is xref
                    
                    for img_rect in img_rects:
                        img_width = img_rect.width
                        img_height = img_rect.height
                        img_area = img_width * img_height
                        page_area = page_width * page_height
                        img_y_position = img_rect.y0
                        img_x_position = img_rect.x0
                        
                        # EXCLUDE obvious non-signature/stamp images:
                        # - Very large images (>25% of page) - likely logos/headers
                        # - Images in top 30% of page - likely headers/logos
                        # - Very wide images (>70% width) - likely banners
                        # - Very tall images (>40% height) - likely sidebars
                        
                        is_too_large = (img_area / page_area) > 0.25
                        is_in_top_portion = img_y_position < (page_height * 0.3)
                        is_very_wide = img_width > (page_width * 0.70)
                        is_very_tall = img_height > (page_height * 0.40)
                        
                        # Skip if clearly a logo/header/banner
                        if is_too_large or (is_in_top_portion and is_very_wide) or is_very_tall:
                            continue
                        
                        # Signature/stamp images are typically:
                        # - Small to medium size (0.2% to 15% of page area)
                        # - In bottom portion of page (bottom 35% - where signatures/stamps are placed)
                        # - Not too wide (signatures are usually <60% width, stamps are circular/square)
                        
                        is_reasonable_size = 0.002 <= (img_area / page_area) <= 0.15  # 0.2% to 15%
                        bottom_threshold = page_height * 0.65  # Bottom 35% of page
                        is_in_bottom_portion = img_y_position > bottom_threshold
                        is_not_too_wide = img_width < page_width * 0.60  # Less than 60% width
                        is_not_too_tall = img_height < page_height * 0.25  # Less than 25% height
                        
                        aspect_ratio = img_width / img_height if img_height > 0 else 1
                        
                        # Only consider images in bottom portion (where signatures/stamps are typically placed)
                        if is_reasonable_size and is_not_too_wide and is_not_too_tall and is_in_bottom_portion:
                            # Check for circular stamp (aspect ratio close to 1.0, square/circular)
                            # Circular stamps typically have aspect ratio between 0.7 and 1.4
                            if 0.7 <= aspect_ratio <= 1.4:
                                has_stamp = True
                                stamp_indicators.append(f"Circular/stamp-like image found on page {page_num + 1} (bottom portion, size: {img_width:.0f}x{img_height:.0f}, aspect ratio: {aspect_ratio:.2f}, area: {img_area/page_area*100:.1f}% of page)")
                            
                            # Check for handwritten signature (wider aspect ratio, cursive-like)
                            # Signatures typically have aspect ratio between 2.0 and 5.0 (wider than tall)
                            elif 2.0 <= aspect_ratio <= 5.0:
                                has_signature = True
                                signature_indicators.append(f"Signature-like image found on page {page_num + 1} (bottom portion, size: {img_width:.0f}x{img_height:.0f}, aspect ratio: {aspect_ratio:.2f}, area: {img_area/page_area*100:.1f}% of page)")
                            
                            # Also check for near-square images in bottom portion (could be stamps)
                            elif 0.8 <= aspect_ratio <= 1.8:
                                has_stamp = True
                                stamp_indicators.append(f"Stamp-like image found on page {page_num + 1} (bottom portion, size: {img_width:.0f}x{img_height:.0f}, aspect ratio: {aspect_ratio:.2f})")
                
                # 3. Check text for signature/stamp keywords (only as supporting evidence)
                # Keywords alone are not enough - require visual evidence (image or annotation)
                page_text = page.get_text().lower()
                
                # Only use keywords if we already have visual evidence (image or annotation)
                has_visual_evidence = signature_indicators or stamp_indicators
                
                if has_visual_evidence:
                    # Signature keywords - look for context that suggests actual signature
                    signature_keywords_with_context = [
                        r"signature\s*(?:of|by|below|above)",
                        r"signed\s*(?:by|below|above|on)",
                        r"authorized\s+signature"
                    ]
                    
                    # Stamp keywords - look for context that suggests actual stamp
                    stamp_keywords_with_context = [
                        r"stamp\s*(?:of|by|below|above)",
                        r"stamped\s*(?:by|below|above|on)",
                        r"official\s+seal",
                        r"company\s+stamp"
                    ]
                    
                    import re
                    for pattern in signature_keywords_with_context:
                        if re.search(pattern, page_text, re.IGNORECASE):
                            if not has_signature:  # Only add if not already detected
                                has_signature = True
                                signature_indicators.append(f"Signature keyword pattern '{pattern}' found on page {page_num + 1} (supporting visual evidence)")
                            break
                    
                    for pattern in stamp_keywords_with_context:
                        if re.search(pattern, page_text, re.IGNORECASE):
                            if not has_stamp:  # Only add if not already detected
                                has_stamp = True
                                stamp_indicators.append(f"Stamp keyword pattern '{pattern}' found on page {page_num + 1} (supporting visual evidence)")
                            break
                
                # 4. Check filename for signature/stamp indicators (only as supporting evidence)
                # Filename alone is not enough - require visual evidence
                filename = os.path.basename(file_path).lower()
                if has_visual_evidence:
                    if "signed" in filename:
                        if "stamp" in filename and not has_stamp:
                            has_stamp = True
                            stamp_indicators.append("Filename contains 'stamped' (supporting visual evidence)")
                        elif not has_signature:
                            has_signature = True
                            signature_indicators.append("Filename contains 'signed' (supporting visual evidence)")
            
            pdf_document.close()
            
            # Return False if we checked but found nothing, True if found, None only on error
            # We've checked all pages, so if no indicators found, it means False (not found)
            # Require visual evidence (image or annotation) - keywords/filename alone are not enough
            has_visual_signature = any("image" in ind.lower() or "annotation" in ind.lower() for ind in signature_indicators)
            has_visual_stamp = any("image" in ind.lower() or "annotation" in ind.lower() for ind in stamp_indicators)
            
            return {
                "has_signature": has_signature if has_visual_signature else False,  # Require visual evidence
                "has_stamp": has_stamp if has_visual_stamp else False,  # Require visual evidence
                "signature_indicators": signature_indicators,
                "stamp_indicators": stamp_indicators
            }
            
        except Exception as e:
            print(f"DEBUG: Error detecting signature/stamp: {e}")
            import traceback
            traceback.print_exc()
            return {
                "has_signature": None,
                "has_stamp": None,
                "signature_indicators": [],
                "stamp_indicators": []
            }
