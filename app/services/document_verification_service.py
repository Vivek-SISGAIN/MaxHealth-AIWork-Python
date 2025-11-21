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
    
    # Valid document types
    VALID_DOCUMENT_TYPES = [
        "MOL List/Employee List",
        "LSB declaration",
        "COC Certificate",
        "Medical Application form",
        "Signed and Stamped Quote",
        "Trade Licence",
        "Establishment Card",
        "TOBs",
        "VAT"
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
        selected_type: str,
        use_llm: bool = True
    ) -> Dict[str, Any]:
        """
        Verify if uploaded document matches selected document type
        Uses incremental text extraction - scans pages until LLM can determine category
        
        Args:
            file_path: Path to uploaded PDF file
            selected_type: Document type selected by user
            use_llm: Whether to use LLM (should always be True for this approach)
            
        Returns:
            {
                "is_correct": bool,
                "confidence": float (0-1),
                # "matched_type": str,
                "reasoning": str,
                "indicators_found": List[str],
                "verification_method": str,
                "pages_scanned": int
            }
        """
        if selected_type not in self.VALID_DOCUMENT_TYPES:
            return {
                "is_correct": False,
                "confidence": 0.0,
                # "matched_type": selected_type,
                "reasoning": f"Unknown document type: {selected_type}",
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
        
        for page_count in range(1, max_pages + 1):
            # Extract text from first N pages
            extracted_text = self._extract_pages_incremental(file_path, page_count)
            
            if not extracted_text:
                break
            
            pages_scanned = page_count
            
            # Ask LLM to verify with current text
            llm_result = self._llm_verification(extracted_text, selected_type)
            
            # Validate and fix LLM response for consistency
            llm_result = self._validate_llm_response(llm_result, selected_type)
            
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
        llm_result = self._validate_llm_response(llm_result, selected_type)
        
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
        confidence = llm_result.get("confidence", 0.0)
        
        # Rule 1: If detected_type is different from selected_type, it's NOT a match
        if detected_type and detected_type.strip() and detected_type != selected_type:
            is_match = False
            # Reduce confidence if types don't match
            confidence = min(confidence, 0.5)
        
        # Rule 2: Check reasoning for negative indicators
        negative_keywords = [
            "does not match", "not match", "doesn't match", "not a match",
            "not the same", "different", "incorrect", "wrong type",
            "not this", "is not", "does not appear to be"
        ]
        
        if any(keyword in reasoning for keyword in negative_keywords):
            is_match = False
            # Reduce confidence if reasoning says it doesn't match
            confidence = min(confidence, 0.4)
        
        # Rule 3: If confidence is very low (< 0.3), it's likely not a match
        if confidence < 0.3:
            is_match = False
        
        # Rule 4: If is_match is True but confidence is low, reduce confidence
        if is_match and confidence < 0.6:
            # If match but low confidence, it's suspicious - set to false
            is_match = False
        
        # Update the result
        llm_result["is_match"] = is_match
        llm_result["confidence"] = confidence
        
        return llm_result
    
    def _extract_pages_incremental(self, file_path: str, num_pages: int) -> str:
        """
        Extract text from first N pages of PDF
        Incremental extraction - only extracts what's needed
        
        Args:
            file_path: Path to PDF file
            num_pages: Number of pages to extract (1, 2, 3, etc.)
            
        Returns:
            Extracted text from first N pages
        """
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
    
    def _llm_verification(
        self,
        text_sample: str,
        selected_type: str
    ) -> Dict[str, Any]:
        """
        LLM-based verification using text sample
        """
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        
        # Build concise prompt
        prompt = self._build_verification_prompt(text_sample, selected_type)
        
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
    
    def _build_verification_prompt(self, sample_text: str, selected_type: str) -> str:
        """Build concise verification prompt - optimized for speed"""
        # Limit sample text to 2000 chars (enough for 1-2 pages)
        text_sample = sample_text[:2000] if len(sample_text) > 2000 else sample_text
        
        # Clear, focused prompt that emphasizes accuracy
        prompt = f"""Verify if this document matches "{selected_type}".

Document text:
{text_sample}

Document types:
- MOL List/Employee List: Employee roster/list with names and IDs
- LSB declaration: Life & Savings Bureau declaration
- COC Certificate: Certificate of Coverage
- Medical Application form: Medical insurance application/enrollment form
- Signed and Stamped Quote: Insurance quotation with pricing
- Trade Licence: Commercial/trade license
- Establishment Card: Labour establishment card
- TOBs: Terms of Business with benefit schedules
- VAT: VAT certificate or tax registration

IMPORTANT: 
- Set "is_match" to TRUE only if the document clearly matches "{selected_type}"
- Set "is_match" to FALSE if the document is a different type
- If document is a different type, set "detected_type" to the actual type
- Be accurate: if reasoning says it doesn't match, is_match must be FALSE

Respond in JSON:
{{
    "is_match": true/false,
    "confidence": 0.0-1.0,
    "detected_type": "actual document type (only if different from selected)",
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
