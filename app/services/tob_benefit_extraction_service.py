"""
TOB Benefit Extraction Service
Extracts specific benefit pointers from TOB PDFs using LLM
"""
from typing import Dict, Any, List, Optional, Tuple
import json
import re
import fitz  # PyMuPDF
import time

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
        "Outpatient Physiotherapy",
        "Pre-existing and Chronic Conditions"
    ]
    
    def __init__(self):
        """Initialize service"""
        self.openai_client = None
        self.anthropic_client = None
    @staticmethod
    def _extract_form_field_text(field: Any) -> str:
        """Normalize Textract form field values returned as strings or nested objects."""
        if isinstance(field, dict):
            return str(field.get("text", "") or "").strip()
        if field is None:
            return ""
        return str(field).strip()
    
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
    
    def _is_text_garbled(self, text: str) -> bool:
        """
        Detect if extracted text appears to be garbled (encrypted PDF with bad encoding).
        Garbled PDFs typically have:
        - Unusual unicode characters mixed with special symbols
        - Patterns like ">DBH<$IJ@H$" or similar
        - Very high ratio of non-ASCII characters
        - Non-readable character sequences
        - Low ratio of common English words
        - Very high ratio of repeated characters
        """
        if not text or len(text) < 50:
            return False
        
        # Count non-ASCII and suspicious characters
        non_ascii_count = sum(1 for c in text if ord(c) > 127)
        suspicious_chars = sum(1 for c in text if c in r'><$@#%^&*()[]{}|\\')
        
        total_chars = len(text)
        non_ascii_ratio = non_ascii_count / total_chars if total_chars > 0 else 0
        suspicious_ratio = suspicious_chars / total_chars if total_chars > 0 else 0
        
        # Check 1: High ratio of non-ASCII and suspicious characters
        # If more than 20% non-ASCII OR more than 15% suspicious characters, likely garbled
        is_likely_garbled = (non_ascii_ratio > 0.20) or (suspicious_ratio > 0.15)
        
        if is_likely_garbled:
            print(f"DEBUG: Text appears garbled (Check 1) - non_ascii_ratio: {non_ascii_ratio:.2%}, suspicious_ratio: {suspicious_ratio:.2%}")
            return True
        
        # Check 2: Look for patterns like ">DBH<$IJ@H$" (repeated symbol groups)
        garbled_patterns = [
            r'>[A-Z]{2,4}<\$[A-Z]{2,4}\$',  # Pattern like >DBH<$IJ@H$
            r'[\x80-\xFF]{5,}',              # Long sequences of high bytes
            r'(\d{1,3}[>\$<\|]{1,2}){5,}',  # Patterns like 123>456<789
            r'[>\$<\|@#%^&]{5,}',            # Long sequences of special chars
        ]
        
        for pattern in garbled_patterns:
            if re.search(pattern, text):
                print(f"DEBUG: Text appears garbled (Check 2) - Detected garbled pattern '{pattern}' in extracted text")
                is_likely_garbled = True
                break
        
        if is_likely_garbled:
            return True
        
        # Check 3: Very low ratio of common English words (indicator of corrupted text)
        # Common English words that should appear in any readable document
        common_words = ['the', 'a', 'and', 'to', 'of', 'in', 'is', 'that', 'it', 'for', 'with', 'be', 'on', 'as', 'by', 'or', 'an', 'are', 'at', 'was', 'have', 'has', 'not', 'this', 'from']
        
        text_lower = text.lower()
        text_words = re.findall(r'\b[a-z]{3,}\b', text_lower)  # Get words of 3+ characters
        
        if len(text_words) > 50:  # Only check if we have enough words to analyze
            common_word_count = sum(1 for word in text_words if word in common_words)
            common_word_ratio = common_word_count / len(text_words) if len(text_words) > 0 else 0
            
            # If less than 5% of words are common English words, likely corrupted
            if common_word_ratio < 0.05:
                print(f"DEBUG: Text appears garbled (Check 3) - common_word_ratio: {common_word_ratio:.2%} (too low for readable text)")
                print(f"DEBUG: Sample words extracted: {text_words[:20]}")
                return True
        
        # Check 4: Repeated character sequences (encrypted text often has repetitive patterns)
        # Look for sequences where same char repeats 8+ times
        repeated_char_pattern = r'(.)\1{7,}'
        repeated_sequences = re.findall(repeated_char_pattern, text)
        if len(repeated_sequences) > 5:  # More than 5 long repeated sequences
            print(f"DEBUG: Text appears garbled (Check 4) - Found {len(repeated_sequences)} long repeated character sequences")
            return True
        
        return False

    def extract_text_from_pdf(self, file_path: str) -> str:
        """
        Extract text from PDF file - automatically handles both text-based and image-based PDFs
        Includes detection for encrypted/obfuscated PDFs that extract garbled text.
        
        Args:
            file_path: Path to PDF file
            
        Returns:
            Extracted text from all pages
        """
        # Step 1: Try extracting text directly from PDF (for text-based PDFs)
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
            
            # Check if we got substantial and meaningful text (text-based PDF)
            text_length = len(combined_text.strip())
            
            # Improved detection: Check for meaningful content, not just character count
            # Look for common TOB keywords to determine if text is meaningful
            meaningful_keywords = [
                "annual limit", "indemnity limit", "network", "coverage", "deductible",
                "co-payment", "pharmacy", "pharmaceuticals", "hospital", "maternity",
                "dental", "optical", "physiotherapy", "benefit", "table of benefits",
                "consultation", "outpatient", "inpatient", "covered", "aed"
            ]
            
            text_lower = combined_text.lower()
            keyword_matches = sum(1 for keyword in meaningful_keywords if keyword in text_lower)
            
            # Additional check: Count words to see if text is mostly meaningful
            words = combined_text.split()
            word_count = len(words)
            
            # Consider it text-based if:
            # 1. We have substantial text (> 500 chars) AND meaningful keywords found (at least 3), OR
            # 2. We have very substantial text (> 5000 chars) AND at least 5 keywords AND reasonable word count (> 100 words)
            # This prevents treating image PDFs with just metadata/headers as text-based
            is_text_based = (text_length > 500 and keyword_matches >= 3) or (text_length > 5000 and keyword_matches >= 5 and word_count > 100)
            
            # If we have text but it doesn't meet quality criteria, check if it's garbled
            if text_length > 100 and not is_text_based:
                # Check if text is garbled (encrypted PDF with bad encoding)
                if self._is_text_garbled(combined_text):
                    print(f"DEBUG: Extracted text looks garbled ({text_length} chars). PDF may be encrypted with bad encoding. Using AWS Textract OCR instead...")
                    # Fall through to OCR
                else:
                    print(f"DEBUG: Extracted {text_length} chars ({word_count} words) but only {keyword_matches} meaningful keywords. Text quality insufficient - treating as image-based PDF.")
            
            if is_text_based and not self._is_text_garbled(combined_text):
                print(f"DEBUG: Successfully extracted {text_length} characters from text-based PDF (found {keyword_matches} meaningful keywords)")
                return combined_text
            
            # If no meaningful text, PDF is likely image-based - use OCR
            print(f"DEBUG: Extracted {text_length} characters but only {keyword_matches} meaningful keywords found. PDF appears to be image-based. Using AWS Textract OCR...")
            
        except Exception as e:
            print(f"DEBUG: PyMuPDF text extraction failed: {str(e)}. PDF may be image-based. Trying AWS Textract OCR...")
        
        # Step 2: Use AWS Textract for image-based PDFs (OCR)
        try:
            from app.utils.aws_textract import TextractParser
            import io
            from PIL import Image
            
            textract_parser = TextractParser()
            if not textract_parser.client:
                raise ValueError("AWS Textract client not initialized. Check AWS credentials in environment variables.")
            
            print(f"DEBUG: Using AWS Textract to extract text from image-based PDF...")
            
            # Try analyze_document first (supports tables and forms)
            textract_result = None
            try:
                textract_result = textract_parser.analyze_document(file_path)
                print(f"DEBUG: AWS Textract analyze_document successful")
            except Exception as analyze_error:
                error_str = str(analyze_error)
                print(f"DEBUG: AWS Textract analyze_document failed: {error_str}")
                
                # If analyze_document fails (unsupported format), try async API first (faster if S3 available)
                if "UnsupportedDocumentException" in error_str or "unsupported document format" in error_str.lower():
                    from app.config import settings
                    
                    # Try async API first if S3 is configured (much faster for multi-page PDFs)
                    if getattr(settings, 'S3_BUCKET_NAME', None):
                        print(f"DEBUG: PDF format not supported by analyze_document. Trying async Textract via S3 for faster multi-page processing...")
                        try:
                            textract_result = self._extract_text_using_async_api(file_path, textract_parser.client)
                            print(f"DEBUG: Successfully used async S3 API")
                        except Exception as async_error:
                            print(f"DEBUG: Async S3 API failed: {str(async_error)}. Falling back to page-by-page image conversion...")
                            # Fallback to image-based extraction (slower but always works)
                            textract_result = self._extract_text_from_pdf_as_images(file_path, textract_parser.client)
                    else:
                        # No S3 configured, go straight to page-by-page OCR
                        print(f"DEBUG: PDF format not supported by analyze_document and S3 not configured. Using page-by-page image conversion...")
                        textract_result = self._extract_text_from_pdf_as_images(file_path, textract_parser.client)
                else:
                    # Re-raise other errors
                    raise
            
            if not textract_result:
                raise ValueError("Failed to extract text from PDF using AWS Textract")
            
            # Extract text from Textract result
            extracted_text = textract_result.get("raw_text", "")
            
            if not extracted_text or not extracted_text.strip():
                raise ValueError("AWS Textract extracted no text from PDF. The PDF may be corrupted or unreadable.")
            
            # Format text similar to PyMuPDF output (with page markers if available)
            formatted_text = extracted_text
            
            # If tables were extracted, append them as structured text (helps with benefit extraction)
            tables = textract_result.get("tables", [])
            if tables:
                print(f"DEBUG: Found {len(tables)} table(s) in PDF. Adding table data to extracted text...")
                table_text = "\n\n--- TABLES EXTRACTED FROM PDF ---\n\n"
                for i, table in enumerate(tables):
                    table_text += f"--- Table {i + 1} ---\n"
                    rows = table.get("rows", [])
                    for row in rows:
                        row_text = " | ".join([cell.get("text", "").strip() for cell in row if cell.get("text")])
                        if row_text.strip():
                            table_text += row_text + "\n"
                    table_text += "\n"
                formatted_text = formatted_text + "\n\n" + table_text
            
            # If forms were extracted, append them (key-value pairs)
            forms = textract_result.get("forms", [])
            if forms:
                print(f"DEBUG: Found {len(forms)} form field(s) in PDF. Adding form data to extracted text...")
                form_text = "\n\n--- FORM FIELDS EXTRACTED FROM PDF ---\n\n"
                for form in forms:
                    key = self._extract_form_field_text(form.get("key"))
                    value = self._extract_form_field_text(form.get("value"))
                    if key and value:
                        form_text += f"{key}: {value}\n"
                formatted_text = formatted_text + "\n\n" + form_text
    
            
            print(f"DEBUG: Successfully extracted {len(formatted_text)} characters from image-based PDF using AWS Textract OCR")
            return formatted_text
            
        except ImportError:
            raise ValueError(
                "AWS Textract is required for image-based PDFs but could not be imported. "
                "Please ensure boto3 is installed: pip install boto3"
            )
        except Exception as e:
            error_msg = str(e)
            if "AWS Textract client not initialized" in error_msg:
                raise ValueError(
                    "AWS Textract credentials not found. "
                    "Please set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY in environment variables, "
                    "or configure AWS credentials via AWS Secrets Manager."
                )
            raise ValueError(f"Failed to extract text from image-based PDF using AWS Textract: {error_msg}")
    
    def _extract_text_using_async_api(self, file_path: str, textract_client) -> Dict[str, Any]:
        """
        Use AWS Textract async StartDocumentTextDetection API with S3 for multi-page PDFs
        This is much faster than converting pages to images - processes all pages in one job
        
        Args:
            file_path: Path to PDF file
            textract_client: AWS Textract client instance (not used; S3Handler uses separate creds)
            
        Returns:
            Dictionary with raw_text extracted (similar to analyze_document format)
        """
        from app.config import settings
        from app.utils.aws_s3_textract import S3TextractAsyncHandler
        
        # Async Textract requires S3 bucket. If not configured, raise error.
        if not getattr(settings, 'S3_BUCKET_NAME', None):
            raise ValueError("Async Textract API requires S3 bucket configured in settings.S3_BUCKET_NAME. Skipping async path.")
        
        try:
            # Initialize S3 + Async Textract handler (uses S3-specific credentials)
            handler = S3TextractAsyncHandler()
            
            # Complete workflow: upload to S3, start async job, poll, cleanup
            result = handler.extract_text_using_async_api(file_path)
            
            return result
            
        except Exception as e:
            raise ValueError(f"Failed to extract text using async S3 Textract: {str(e)}")
    
    def _extract_text_from_pdf_as_images(self, file_path: str, textract_client, max_pages: Optional[int] = None) -> Dict[str, Any]:
        """
        Convert PDF pages to images and extract text using Textract detect_document_text
        This is a fallback when analyze_document fails due to unsupported PDF format
        
        RATE LIMIT OPTIMIZATION:
        - Uses 2 concurrent workers (not 5) to reduce API concurrency
        - Implements exponential backoff for ProvisionedThroughputExceededException errors
        - Adds 200ms delays between Textract requests to avoid rate spikes
        - Processes ALL pages (no page limit) to maintain accuracy
        
        Args:
            file_path: Path to PDF file
            textract_client: AWS Textract client instance
            max_pages: Optional limit on number of pages to process. If None, processes all pages.
            
        Returns:
            Dictionary with raw_text extracted from images (similar to analyze_document format)
        """
        try:
            import fitz  # PyMuPDF
            from PIL import Image
            import io
            import warnings
            from botocore.exceptions import ClientError
            
            # Suppress PIL decompression bomb warnings
            warnings.filterwarnings('ignore', category=Image.DecompressionBombWarning)
            
            # First, get total pages (for planning)
            temp_doc = fitz.open(file_path)
            total_pages = len(temp_doc)
            temp_doc.close()
            
            # Process all pages (no limit) - limited pages reduce accuracy
            # Use reduced concurrency (2 workers) + backoff handling to manage rate limits safely
            pages_to_process = min(max_pages, total_pages) if max_pages else total_pages
            print(f"DEBUG: Converting all {pages_to_process} of {total_pages} PDF page(s) to images for OCR (rate-limited with 2 workers + backoff)")
            
            def process_page_with_backoff(page_num, max_retries=3):
                """Process a single page with exponential backoff for rate limits"""
                retry_count = 0
                backoff_seconds = 1  # Start with 1 second
                
                while retry_count < max_retries:
                    try:
                        # THREAD-SAFE: Open PDF in each worker thread (PyMuPDF fitz.Document is NOT thread-safe)
                        # This prevents race conditions when multiple threads access same document object
                        pdf_document = fitz.open(file_path)
                        page = pdf_document[page_num]
                        
                        # Use 200 DPI for faster conversion (still good quality for OCR)
                        mat = fitz.Matrix(200/72, 200/72)
                        pix = page.get_pixmap(matrix=mat)
                        img_data = pix.tobytes("png")
                        
                        # NOTE: Minimal delay since page-by-page OCR is now fallback (async S3 Textract is primary path)
                        time.sleep(0.05)  # 50ms delay between requests (minimal)
                        
                        # Use Textract detect_document_text on the image
                        response = textract_client.detect_document_text(
                            Document={'Bytes': img_data}
                        )
                        
                        # Extract text blocks
                        blocks = response.get('Blocks', [])
                        page_text_blocks = []
                        
                        for block in blocks:
                            if block.get('BlockType') == 'LINE':
                                text = block.get('Text', '').strip()
                                if text:
                                    page_text_blocks.append(text)
                        
                        # Close PDF document in worker thread (important for cleanup)
                        pdf_document.close()
                        return page_num, page_text_blocks
                        
                    except ClientError as e:
                        error_code = e.response.get('Error', {}).get('Code', '')
                        
                        # Handle rate limit error with exponential backoff
                        if error_code == 'ProvisionedThroughputExceededException' and retry_count < max_retries - 1:
                            wait_time = backoff_seconds * (2 ** retry_count)  # Exponential backoff: 1s, 2s, 4s
                            print(f"DEBUG: [RATE LIMIT] Page {page_num + 1} hit throughput limit. Backoff {wait_time}s (retry {retry_count + 1}/{max_retries})")
                            time.sleep(wait_time)
                            retry_count += 1
                            continue
                        else:
                            # Non-retryable error or max retries exceeded
                            print(f"DEBUG: Error processing page {page_num + 1}: {str(e)}")
                            # Close document on error too
                            try:
                                pdf_document.close()
                            except:
                                pass
                            return page_num, []
                    except Exception as e:
                        print(f"DEBUG: Error processing page {page_num + 1}: {str(e)}")
                        # Close document on error too
                        try:
                            pdf_document.close()
                        except:
                            pass
                        return page_num, []
                
                # Max retries exceeded
                print(f"DEBUG: Max retries exceeded for page {page_num + 1}")
                return page_num, []
            
            # RATE LIMIT FIX: Use only 2 concurrent workers (reduced from 5)
            # This significantly reduces the chance of hitting AWS Textract rate limits
            all_text_blocks = []
            import concurrent.futures
            
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                futures = {executor.submit(process_page_with_backoff, page_num): page_num for page_num in range(pages_to_process)}
                
                for future in concurrent.futures.as_completed(futures):
                    page_num, page_text_blocks = future.result()
                    if page_text_blocks:
                        page_text = f"--- Page {page_num + 1} ---\n" + "\n".join(page_text_blocks)
                        all_text_blocks.append((page_num, page_text))
                        print(f"DEBUG: Extracted {len(page_text_blocks)} text lines from page {page_num + 1} via OCR")
            
            # PDF documents already closed in worker threads - no need to close again
            
            # Sort by page number and combine
            all_text_blocks.sort(key=lambda x: x[0])
            combined_text = "\n\n".join([text for _, text in all_text_blocks])
            
            if not combined_text.strip():
                raise ValueError("No text could be extracted from PDF pages using OCR")
            
            print(f"DEBUG: Successfully extracted {len(combined_text)} characters from {pages_to_process} page(s) using optimized parallel OCR (2 workers)")
            
            # Return in same format as analyze_document
            return {
                "raw_text": combined_text,
                "tables": [],  # detect_document_text doesn't extract tables
                "forms": [],   # detect_document_text doesn't extract forms
                "queries": [],
                "blocks": []
            }
            
        except Exception as e:
            raise ValueError(f"Failed to extract text from PDF pages as images: {str(e)}")
    
    def extract_benefit_pointers(self, file_path: str, insurer: Optional[str] = None, category: Optional[str] = None, location: Optional[str] = None) -> Dict[str, Any]:
        """
        Extract specific benefit pointers from TOB PDF using LLM
        
        Args:
            file_path: Path to TOB PDF file
            insurer: Optional insurer name (e.g., "BUPA", "Bupa") - used to conditionally extract certain pointers
            category: Optional category (A, B, C, etc.) - used for CIGNA SC to map CAT 1/2/3 to categories
            location: Optional location (e.g., "Abu Dhabi", "Dubai") - used for GIG PDFs to extract DHA vs DOH compliant benefits
            
        Returns:
            Dictionary with extracted benefit pointers
        """
        # Extract text from PDF
        pdf_text = self.extract_text_from_pdf(file_path)
        
        # Detect if this is a GIG PDF and filter text based on location (DHA vs DOH)
        is_gig_pdf = self._detect_gig_pdf(pdf_text, file_path)
        filtered_pdf_text = pdf_text
        if is_gig_pdf and location:
            filtered_pdf_text = self._filter_gig_text_by_location(pdf_text, location)
            print(f"DEBUG: [GIG PDF] Detected GIG PDF. Filtered text based on location '{location}' (DOH for Abu Dhabi, DHA for others)")
        
        # Detect ADNIC format first to avoid misclassifying ADNIC as CIGNA SC
        # Use original pdf_text for detection (before filtering)
        is_adnic = self._detect_adnic_format(pdf_text, file_path)
        
        # Detect CIGNA SmartCare (SC) format only if not ADNIC
        is_cigna_sc = False
        if not is_adnic:
            is_cigna_sc = self._detect_cigna_sc_format(pdf_text, file_path)

        # Resolve requested category to the first available category if missing in document.
        # Example: requested C but document has only Category 1/2 -> fallback to A.
        effective_category = category
        text_for_extraction = filtered_pdf_text if is_gig_pdf and location else pdf_text
        if category:
            effective_category, used_fallback = self._resolve_requested_category(
                text_for_extraction,
                category,
                is_cigna_sc=is_cigna_sc,
                is_adnic=is_adnic
            )
            if used_fallback:
                print(
                    f"DEBUG: Requested category '{category}' not found in TOB. "
                    f"Using first available category '{effective_category}'."
                )

        # For CIGNA SC, extract category-specific section first, then detect plan from that section
        cigna_sc_plan = None
        mapped_network = None
        if is_cigna_sc:
            # Extract category-specific section (CAT 1 -> A, CAT 2 -> B, CAT 3 -> C) first
            if effective_category:
                # Map category to CAT label for plan detection
                cat_mapping = {"A": "CAT 1", "B": "CAT 2", "C": "CAT 3"}
                cat_label = cat_mapping.get(effective_category.upper().strip(), "")
                
                text_sample = self._extract_cigna_sc_category_section(text_for_extraction, effective_category)
                if not text_sample:
                    # Fallback to general benefits section if category section not found
                    text_sample = self._extract_benefits_section(text_for_extraction)
                    is_cigna_sc = False  # Reset flag if section not found
                else:
                    # Detect plan from the category-specific section
                    # First, try to detect from the CAT section part only (not the beginning)
                    # Extract just the CAT section part from text_sample
                    cat_section_marker = f"{cat_label} SECTION (START)"
                    if cat_section_marker in text_sample:
                        # Split at the CAT section marker and use only the CAT section part
                        cat_section_only = text_sample.split(cat_section_marker, 1)
                        if len(cat_section_only) > 1:
                            cat_section_text = cat_section_only[1]
                            # Detect plan from CAT section only (this is the most accurate)
                            cigna_sc_plan = self._detect_cigna_sc_plan(cat_section_text)
                            if cigna_sc_plan:
                                print(f"DEBUG: [CIGNA SC] Detected plan from {cat_label} section only: '{cigna_sc_plan}'")
                    
                    # If not found in CAT section, try full text_sample
                    if not cigna_sc_plan:
                        cigna_sc_plan = self._detect_cigna_sc_plan(text_sample)
                    
                    # If still not found, try full PDF as fallback
                    if not cigna_sc_plan:
                        cigna_sc_plan = self._detect_cigna_sc_plan(text_for_extraction)
                    
                    if cigna_sc_plan:
                        # Map plan to network
                        mapped_network = self._map_cigna_sc_plan_to_network(cigna_sc_plan)
                        print(f"DEBUG: [CIGNA SC] Detected plan from category {effective_category} ({cat_label}) section: '{cigna_sc_plan}' → Mapped network: '{mapped_network}'")
            else:
                # No category provided, detect plan from full PDF
                cigna_sc_plan = self._detect_cigna_sc_plan(text_for_extraction)
                if cigna_sc_plan:
                    mapped_network = self._map_cigna_sc_plan_to_network(cigna_sc_plan)
                    print(f"DEBUG: [CIGNA SC] Detected plan: '{cigna_sc_plan}' → Mapped network: '{mapped_network}'")
                text_sample = self._extract_benefits_section(text_for_extraction)
        elif is_adnic and effective_category:
            # For ADNIC, extract class/category-specific section if category is provided
            text_sample = self._extract_adnic_class_section(text_for_extraction, effective_category)
            if not text_sample:
                # Fallback to general benefits section if class section not found
                print(f"DEBUG: [ADNIC] Class {effective_category} section not found in PDF. Using general extraction.")
                text_sample = self._extract_benefits_section(text_for_extraction)
            else:
                print(f"DEBUG: [ADNIC] Extracted Class {effective_category} section from PDF.")
        else:
            # Smart text extraction: prioritize benefits section
            text_sample = self._extract_benefits_section(text_for_extraction)
        
        # Detect general CIGNA format (for network co-insurance extraction)
        # IMPORTANT: Skip CIGNA detection if insurer is explicitly BUPA/Bupa to avoid false positives
        # Use filtered text for GIG PDFs, otherwise use original
        text_for_detection = filtered_pdf_text if is_gig_pdf and location else pdf_text
        is_cigna = False
        if insurer and insurer.lower() in ['bupa', 'bupa health', 'bupa insurance']:
            print(f"DEBUG: Skipping CIGNA detection - insurer explicitly set to '{insurer}'")
        else:
            is_cigna = self._detect_cigna_format(text_for_detection, file_path)
            if is_cigna:
                print(f"DEBUG: [CIGNA] Detected CIGNA format (insurer param: {insurer})")
        
        cigna_network_plan = None
        cigna_network_co_insurance = None
        
        if is_cigna and not is_cigna_sc:
            # For general CIGNA TOBs (not SC), detect network plan and extract co-insurance
            cigna_network_plan = self._detect_cigna_network_plan(text_for_detection)
            if cigna_network_plan:
                cigna_network_co_insurance = self._extract_cigna_network_co_insurance(text_for_detection, cigna_network_plan)
                if cigna_network_co_insurance:
                    print(f"DEBUG: [CIGNA] Detected network plan: '{cigna_network_plan}' → Network co-insurance: '{cigna_network_co_insurance}'")
                else:
                    print(f"DEBUG: [CIGNA] Network plan detected but co-insurance value not found")
            else:
                print(f"DEBUG: [CIGNA] CIGNA format detected but network plan not found")
        
        # Detect CIGNA Flex format
        is_cigna_flex = self._detect_cigna_flex_format(text_for_detection)
        
        # Detect BUPA from PDF text if insurer parameter not provided
        detected_insurer = insurer
        if not detected_insurer:
            pdf_text_lower = text_for_detection.lower()
            if "bupa" in pdf_text_lower and pdf_text_lower.count("bupa") > pdf_text_lower.count("cigna"):
                detected_insurer = "BUPA"
                print(f"DEBUG: [BUPA Detection] Detected BUPA from PDF text (insurer parameter not provided)")
        
        # Use LLM to extract benefit pointers - pass category info and mapped network for CIGNA SC and ADNIC
        # Detect if this is a GIG PDF
        is_gig_pdf = self._detect_gig_pdf(pdf_text, file_path)
        
        llm_result = self._extract_with_llm(
            text_sample, 
            insurer=detected_insurer, 
            is_cigna_sc=is_cigna_sc,
            is_adnic=is_adnic,
            category=effective_category,
            location=location,
            is_gig=is_gig_pdf,
            cigna_sc_plan=cigna_sc_plan,
            mapped_network=mapped_network
        )

        # Safety fallback for category-based extraction:
        # if requested/effective category produces mostly null values, retry with
        # alternative categories. Prefer OCR-detected categories; if detection is weak,
        # try A/B/C alternatives to avoid null-heavy responses.
        if effective_category and not is_cigna_sc and not is_adnic:
            current_non_null = self._count_meaningful_benefits(llm_result)
            if current_non_null <= 3:
                available_indexes = self._extract_available_category_indexes(
                    text_for_extraction,
                    is_cigna_sc=is_cigna_sc,
                    is_adnic=is_adnic
                )
                current_index = self._category_to_index(effective_category)
                alternative_indexes = [idx for idx in available_indexes if idx != current_index]

                fallback_candidates: List[str] = []
                for idx in alternative_indexes:
                    alt = self._index_to_category(idx)
                    if alt:
                        fallback_candidates.append(alt)

                # If OCR category markers are weak/missing, still try A/B/C alternatives.
                if not fallback_candidates:
                    for alt in ["A", "B", "C"]:
                        if alt != str(effective_category).strip().upper():
                            fallback_candidates.append(alt)
                    print(
                        f"DEBUG: Sparse extraction for category '{effective_category}' "
                        f"({current_non_null} non-null benefits) and no reliable OCR "
                        f"category markers found. Trying heuristic fallbacks: {fallback_candidates}."
                    )

                for alt_category in fallback_candidates:
                    print(
                        f"DEBUG: Retrying sparse category extraction with fallback "
                        f"category '{alt_category}'."
                    )
                    alt_result = self._extract_with_llm(
                        text_sample,
                        insurer=detected_insurer,
                        is_cigna_sc=is_cigna_sc,
                        is_adnic=is_adnic,
                        category=alt_category,
                        location=location,
                        is_gig=is_gig_pdf,
                        cigna_sc_plan=cigna_sc_plan,
                        mapped_network=mapped_network
                    )
                    alt_non_null = self._count_meaningful_benefits(alt_result)
                    if alt_non_null > current_non_null:
                        print(
                            f"DEBUG: Using fallback category '{alt_category}' result "
                            f"({alt_non_null} non-null benefits) over category "
                            f"'{effective_category}' ({current_non_null})."
                        )
                        llm_result = alt_result
                        current_non_null = alt_non_null

                    # Good enough result - stop retry loop.
                    if current_non_null >= 8:
                        break

        # Apply CIGNA Flex-specific corrections if detected
        if is_cigna_flex:
            llm_result = self._apply_cigna_flex_corrections(llm_result)
        
        # Apply CIGNA SC-specific post-processing (network filtering, co-insurance extraction)
        if is_cigna_sc and mapped_network:
            llm_result = self._apply_cigna_sc_corrections(llm_result, mapped_network, pdf_text)
        
        # Apply general CIGNA network co-insurance to three pointers (for all CIGNA TOBs, not just SC)
        # Only apply if explicitly detected as CIGNA AND co-insurance value was found
        if is_cigna and cigna_network_co_insurance:
            print(f"DEBUG: [CIGNA] Applying network co-insurance override: '{cigna_network_co_insurance}'")
            llm_result = self._apply_cigna_network_co_insurance(llm_result, cigna_network_co_insurance)
        elif is_cigna and not cigna_network_co_insurance:
            print(f"DEBUG: [CIGNA] CIGNA detected but no network co-insurance found - skipping override")
        else:
            print(f"DEBUG: Not applying CIGNA network co-insurance override (is_cigna={is_cigna}, has_co_insurance={bool(cigna_network_co_insurance)})")
        
        # Co-Payment on Out Patient: correct "0%" when PDF has X-ray/MRI/CT-scan row with "Covered up to the AML"
        # (LLM often picks "Coinsurance on Other OP services... 0%" instead of the diagnostic imaging row)
        llm_result = self._correct_co_payment_out_patient_from_pdf(llm_result, pdf_text)
        llm_result = self._correct_outpatient_physiotherapy_from_pdf(llm_result, pdf_text)

        # Final safety pass: if output is still sparse for a category-specific request,
        # retry A/B/C alternatives and keep the densest result.
        if effective_category and not is_cigna_sc and not is_adnic:
            final_non_null = self._count_meaningful_benefits(llm_result)
            if final_non_null <= 3:
                candidates = [c for c in ["A", "B", "C"] if c != str(effective_category).strip().upper()]
                print(
                    f"DEBUG: Final sparse result for category '{effective_category}' "
                    f"({final_non_null} non-null). Running final fallback sweep: {candidates}."
                )
                best_result = llm_result
                best_count = final_non_null
                for alt_category in candidates:
                    alt_result = self._extract_with_llm(
                        text_sample,
                        insurer=detected_insurer,
                        is_cigna_sc=is_cigna_sc,
                        is_adnic=is_adnic,
                        category=alt_category,
                        location=location,
                        is_gig=is_gig_pdf,
                        cigna_sc_plan=cigna_sc_plan,
                        mapped_network=mapped_network
                    )
                    if is_cigna_flex:
                        alt_result = self._apply_cigna_flex_corrections(alt_result)
                    if is_cigna and cigna_network_co_insurance:
                        alt_result = self._apply_cigna_network_co_insurance(alt_result, cigna_network_co_insurance)
                    alt_result = self._correct_co_payment_out_patient_from_pdf(alt_result, pdf_text)
                    alt_result = self._correct_outpatient_physiotherapy_from_pdf(alt_result, pdf_text)

                    alt_count = self._count_meaningful_benefits(alt_result)
                    print(
                        f"DEBUG: Final fallback category '{alt_category}' produced "
                        f"{alt_count} non-null benefits."
                    )
                    if alt_count > best_count:
                        best_result = alt_result
                        best_count = alt_count
                if best_count > final_non_null:
                    print(
                        f"DEBUG: Final fallback selected improved category result "
                        f"({best_count} non-null vs {final_non_null})."
                    )
                    llm_result = best_result
        
        return llm_result

    def _resolve_requested_category(
        self,
        pdf_text: str,
        requested_category: str,
        is_cigna_sc: bool = False,
        is_adnic: bool = False
    ) -> Tuple[str, bool]:
        """
        Resolve requested category against available categories in document.
        If requested category is missing, fallback to first available category.
        """
        if not requested_category or not pdf_text:
            return requested_category, False

        requested_index = self._category_to_index(requested_category)
        if requested_index is None:
            return requested_category, False

        available_indexes = self._extract_available_category_indexes(
            pdf_text,
            is_cigna_sc=is_cigna_sc,
            is_adnic=is_adnic
        )
        if not available_indexes or requested_index in available_indexes:
            return requested_category, False

        fallback_index = available_indexes[0]
        fallback_category = self._index_to_category(fallback_index)
        if not fallback_category:
            return requested_category, False

        return fallback_category, True

    def _extract_available_category_indexes(
        self,
        pdf_text: str,
        is_cigna_sc: bool = False,
        is_adnic: bool = False
    ) -> List[int]:
        """Extract available category indexes from TOB text."""
        indexes = set()
        if not pdf_text:
            return []

        if is_cigna_sc:
            for match in re.finditer(r"\bCAT\s*([1-9]\d*)\b", pdf_text, re.IGNORECASE):
                indexes.add(int(match.group(1)))
        elif is_adnic:
            for match in re.finditer(r"\bClass\s+([A-Z])\b", pdf_text, re.IGNORECASE):
                class_index = self._category_to_index(match.group(1))
                if class_index is not None:
                    indexes.add(class_index)
            for match in re.finditer(r"\bClass\s+([1-9]\d*)\b", pdf_text, re.IGNORECASE):
                indexes.add(int(match.group(1)))
        else:
            for match in re.finditer(r"\bCategory\s+([1-9]\d*)\b", pdf_text, re.IGNORECASE):
                indexes.add(int(match.group(1)))

        return sorted(indexes)

    def _category_to_index(self, category: str) -> Optional[int]:
        """Convert category label (A/B/C or 1/2/3) to numeric index."""
        if not category:
            return None

        value = str(category).strip().upper()
        if not value:
            return None

        if value.isdigit():
            return int(value)

        if len(value) == 1 and "A" <= value <= "Z":
            return ord(value) - ord("A") + 1

        return None

    def _index_to_category(self, index: int) -> Optional[str]:
        """Convert numeric category index to letter (1->A, 2->B, ...)."""
        if not isinstance(index, int) or index < 1 or index > 26:
            return None
        return chr(ord("A") + index - 1)

    def _count_meaningful_benefits(self, result: Dict[str, Any]) -> int:
        """Count extracted benefit fields that are not empty/null-like values."""
        if not isinstance(result, dict):
            return 0

        null_like = {"", "null", "none", "n/a", "na", "-", "--"}
        count = 0
        for value in result.values():
            if value is None:
                continue
            value_str = str(value).strip().lower()
            if value_str in null_like:
                continue
            count += 1
        return count
    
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
    
    def _truncate_text_for_llm(self, text: str, max_chars: int = 400000) -> str:
        """
        Intelligently truncate text to fit within LLM context limits
        
        Args:
            text: Full text to truncate
            max_chars: Maximum characters to keep (default ~100k tokens assuming 1 token = 4 chars)
            
        Returns:
            Truncated text prioritizing important sections
        """
        if len(text) <= max_chars:
            return text
        
        # Estimate tokens: roughly 1 token = 4 characters for English text
        # Reserve space for prompt instructions (~30k tokens = ~120k chars)
        # Target max ~100k tokens for text = ~400k chars to stay well under 128k total
        
        # Strategy: Keep beginning (plan info) + benefits section + end (exclusions might have benefit info)
        text_length = len(text)
        
        # Take first 20k chars (plan info, network, key details)
        beginning = text[:20000]
        
        # Find benefits section markers
        text_lower = text.lower()
        benefits_keywords = [
            "schedule of benefits",
            "benefits table",
            "section vi",
            "benefit",
            "coverage",
            "annual limit"
        ]
        
        benefits_start = -1
        benefits_end = -1
        
        for keyword in benefits_keywords:
            pos = text_lower.find(keyword)
            if pos != -1:
                benefits_start = max(0, pos - 2000)  # Include some context before
                # Extract benefits section (up to 300k chars to capture full table)
                benefits_end = min(text_length, pos + 300000)
                break
        
        if benefits_start != -1:
            # Extract benefits section
            benefits_section = text[benefits_start:benefits_end]
            
            # Calculate remaining space
            remaining_chars = max_chars - len(beginning) - len(benefits_section)
            
            # If we have space, add end section (exclusions might have benefit info)
            if remaining_chars > 10000:
                end_section = text[-min(remaining_chars, 50000):]
                return beginning + "\n\n--- BENEFITS SECTION ---\n\n" + benefits_section + "\n\n--- END SECTION ---\n\n" + end_section
            else:
                return beginning + "\n\n--- BENEFITS SECTION ---\n\n" + benefits_section[:max_chars - len(beginning) - 50]
        else:
            # No benefits section found, use intelligent sampling
            # Take beginning + middle section
            middle_start = text_length // 3
            middle_end = min(text_length, middle_start + (max_chars - len(beginning) - 50))
            middle = text[middle_start:middle_end]
            return beginning + "\n\n--- MIDDLE SECTION ---\n\n" + middle
    
    def _extract_with_llm(self, text: str, insurer: Optional[str] = None, is_cigna_sc: bool = False, is_adnic: bool = False, category: Optional[str] = None, cigna_sc_plan: Optional[str] = None, mapped_network: Optional[str] = None, location: Optional[str] = None, is_gig: bool = False) -> Dict[str, Any]:
        """
        Use LLM to extract specific benefit pointers from TOB text
        
        Args:
            text: Extracted text from PDF
            insurer: Optional insurer name (e.g., "BUPA", "Bupa") - used to conditionally extract certain pointers
            is_cigna_sc: Whether this is a CIGNA SC document
            is_adnic: Whether this is an ADNIC document
            category: Optional category (A, B, C) for category-specific extraction
            location: Optional location (e.g., "Abu Dhabi", "Dubai") - used for GIG PDFs
            is_gig: Whether this is a GIG PDF document
            
        Returns:
            Dictionary with extracted benefit pointers
        """
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        llm_enabled = getattr(settings, 'LLM_ENABLED', True)
        
        if not llm_enabled:
            raise ValueError("LLM is not enabled. Set LLM_ENABLED=True in config.")
        
        # Truncate text if needed to fit within LLM context limits
        # Reserve ~30k tokens for prompt instructions, use max ~100k tokens for text
        # Roughly 1 token = 4 chars, so max ~400k chars for text
        text = self._truncate_text_for_llm(text, max_chars=400000)
        
        # Build prompt for LLM
        prompt = self._build_extraction_prompt(text, insurer=insurer, is_cigna_sc=is_cigna_sc, is_adnic=is_adnic, category=category, cigna_sc_plan=cigna_sc_plan, mapped_network=mapped_network, location=location, is_gig=is_gig)
        
        try:
            from app.services.llm_fallback import provider_chain, run_json_llm_chain

            chain = provider_chain(llm_provider, settings)
            executors = {}
            if llm_provider == "openai":
                executors["openai"] = lambda: self._call_openai_llm(prompt)
            elif llm_provider == "anthropic":
                executors["anthropic"] = lambda: self._call_anthropic_llm(prompt)
            elif llm_provider == "gemini":
                executors["gemini"] = lambda: self._call_gemini_llm(prompt)
            else:
                raise ValueError(f"LLM provider {llm_provider} not supported")
            if "gemini" in chain and "gemini" not in executors:
                executors["gemini"] = lambda: self._call_gemini_llm(prompt)
            result = run_json_llm_chain(chain, executors)
            return self._normalize_result(result, insurer=insurer, pdf_text=text, is_gig=is_gig)
        except Exception as e:
            raise ValueError(f"LLM extraction failed: {str(e)}")
    
    def _correct_co_payment_out_patient_from_pdf(self, result: Dict[str, Any], pdf_text: Optional[str]) -> Dict[str, Any]:
        """
        When Co-Payment on Out Patient is "0%" but the PDF has the X-ray/MRI/CT-scan row
        with "Covered up to the AML", correct to "Covered up to the AML" (LLM often picks
        the wrong row "Coinsurance on Other OP services (Laboratory, Radiology etc): 0%").
        """
        if not pdf_text or not isinstance(result.get("co_payment_on_out_patient"), str):
            return result
        current = result["co_payment_on_out_patient"].strip()
        if current != "0%":
            return result
        pdf_lower = pdf_text.lower()
        has_aml_phrase = "covered up to the aml" in pdf_lower or "covered up to aml" in pdf_lower
        has_diagnostic_row = (
            ("x-ray" in pdf_lower and "mri" in pdf_lower)
            or "ct-scan" in pdf_lower
            or "ct scan" in pdf_lower
            or "x-ray, mri, ct" in pdf_lower
        )
        if has_aml_phrase and has_diagnostic_row:
            result["co_payment_on_out_patient"] = "Covered up to the AML"
            print(f"DEBUG: [Co-Payment OP] Corrected '0%' → 'Covered up to the AML' (PDF has diagnostic row with AML)")
        return result
    
    def _extract_outpatient_physiotherapy_from_pdf_text(self, pdf_text: str) -> Optional[str]:
        """
        Extract outpatient physiotherapy value from raw PDF text.
        Prioritize snippets that include session counts or explicit limits.
        """
        if not pdf_text:
            return None

        text = pdf_text.replace("\r", "\n")
        session_pattern = r"\b\d{1,3}\s*(?:sessions?|session|ses?ion|sess[a-z0-9]{0,6})\b"

        # First, try to find a session-count phrase close to "Outpatient Physiotherapy"
        # because some PDFs place the value in a separate column without repeating the label.
        for m in re.finditer(r"out[- ]?patient\s+physiotherapy", text, re.IGNORECASE):
            window = text[m.start(): m.start() + 1200]
            session_phrase = re.search(
                r"(?:covered|cover|limit|up to|maximum|max)[^.\n]{0,220}"
                + session_pattern +
                r"[^.\n]{0,220}",
                window,
                re.IGNORECASE,
            )
            if session_phrase:
                return re.sub(r"\s+", " ", session_phrase.group(0)).strip()

        lines = [ln.strip() for ln in text.split("\n") if ln.strip()]

        candidates: List[str] = []
        for i, line in enumerate(lines):
            lower = line.lower()
            if "physiotherapy" in lower or "physical therapy" in lower or "physio" in lower:
                snippet_parts = [line]
                # Append next two lines to capture right-column values in tables
                for j in range(1, 3):
                    if i + j < len(lines):
                        snippet_parts.append(lines[i + j])
                snippet = " ".join(snippet_parts)
                snippet = re.sub(r"\s+", " ", snippet).strip()
                candidates.append(snippet)

        if not candidates:
            # Fallback: use window around keyword in full text
            for match in re.finditer(r"physiotherapy|physical therapy|physio", text, re.IGNORECASE):
                start = max(0, match.start() - 120)
                end = min(len(text), match.end() + 260)
                snippet = re.sub(r"\s+", " ", text[start:end]).strip()
                candidates.append(snippet)

        def score(snippet: str) -> int:
            s = snippet.lower()
            score_val = 0
            if re.search(session_pattern, s, re.IGNORECASE):
                score_val += 5
            if "session" in s:
                score_val += 2
            if re.search(r"\b\d{1,3}\s*(?:visits?|visit)\b", s, re.IGNORECASE):
                score_val += 3
            if "covered" in s:
                score_val += 2
            if "coinsurance" in s or "co-insurance" in s or "%" in snippet:
                score_val += 1
            return score_val

        best = None
        best_score = -1
        for c in candidates:
            c_score = score(c)
            if c_score > best_score or (c_score == best_score and best and len(c) > len(best)):
                best = c
                best_score = c_score

        if not best or best_score <= 0:
            return None

        cleaned = best
        # Remove the benefit label, keep the value
        m = re.search(r"(physiotherapy|physical therapy|physio)", cleaned, re.IGNORECASE)
        if m:
            cleaned = cleaned[m.end():]
        cleaned = re.sub(r"^\s*[\-:\)\(]+", "", cleaned).strip()
        cleaned = re.sub(r"^\([^)]*\)\s*", "", cleaned).strip()
        # If cleaned doesn't include any session hint, try to pull a more specific phrase
        if not re.search(session_pattern, cleaned, re.IGNORECASE):
            window_match = re.search(
                r"(?:covered|cover|limit|up to|maximum|max)[^.\n]{0,160}",
                best,
                re.IGNORECASE,
            )
            if window_match and re.search(session_pattern, window_match.group(0), re.IGNORECASE):
                cleaned = window_match.group(0).strip()

        return cleaned if cleaned else best

    def _correct_outpatient_physiotherapy_from_pdf(self, result: Dict[str, Any], pdf_text: Optional[str]) -> Dict[str, Any]:
        """
        If LLM output for Outpatient Physiotherapy is generic and PDF contains a session count,
        override with the more specific value.
        """
        if not pdf_text:
            return result

        extracted = self._extract_outpatient_physiotherapy_from_pdf_text(pdf_text)
        if not extracted:
            if isinstance(pdf_text, str) and re.search(r"physiotherapy|physical therapy|physio", pdf_text, re.IGNORECASE):
                print("DEBUG: [Physio] Found physiotherapy keyword in PDF text but could not extract a specific value.")
            return result

        current = result.get("outpatient_physiotherapy")
        if not current or current in [None, "null", "", "None"]:
            result["outpatient_physiotherapy"] = extracted
            print(f"DEBUG: [Physio] Filled missing value from PDF: '{extracted}'")
            return result

        if isinstance(current, str):
            current_lower = current.lower()
            session_pattern = r"\b\d{1,3}\s*(?:sessions?|session|ses?ion|sess[a-z0-9]{0,6})\b"
            has_current_sessions = bool(re.search(session_pattern, current_lower, re.IGNORECASE))
            has_extracted_sessions = bool(re.search(session_pattern, extracted, re.IGNORECASE))
            if not has_current_sessions and has_extracted_sessions:
                result["outpatient_physiotherapy"] = extracted
                print(f"DEBUG: [Physio] Overrode generic value with session-specific: '{current}' -> '{extracted}'")
            elif has_extracted_sessions and len(extracted) > len(current):
                result["outpatient_physiotherapy"] = extracted
                print(f"DEBUG: [Physio] Replaced shorter value with more detailed value: '{current}' -> '{extracted}'")

        return result

    def _detect_gig_pdf(self, pdf_text: str, file_path: str) -> bool:
        """
        Detect if this is a GIG PDF by checking for DHA/DOH compliant sections
        
        Args:
            pdf_text: Extracted text from PDF
            file_path: Path to PDF file
            
        Returns:
            True if this appears to be a GIG PDF (has both DHA and DOH sections)
        """
        pdf_text_lower = pdf_text.lower()
        
        # Check for GIG indicators: both DHA and DOH compliant sections
        has_dha_compliant = "dha compliant" in pdf_text_lower or "dha compliant plans" in pdf_text_lower
        has_doh_compliant = "doh compliant" in pdf_text_lower or "doh compliant plans" in pdf_text_lower or "department of health" in pdf_text_lower
        
        # Also check filename for GIG folder
        is_gig_folder = "gig" in file_path.lower()
        
        # GIG PDFs typically have both DHA and DOH sections
        is_gig = (has_dha_compliant and has_doh_compliant) or is_gig_folder
        
        if is_gig:
            print(f"DEBUG: [GIG Detection] Detected GIG PDF (has DHA: {has_dha_compliant}, has DOH: {has_doh_compliant}, folder: {is_gig_folder})")
        
        return is_gig
    
    def _filter_gig_text_by_location(self, pdf_text: str, location: Optional[str]) -> str:
        """
        Filter GIG PDF text to only include DHA or DOH compliant sections based on location
        
        Args:
            pdf_text: Full extracted text from PDF
            location: Location string (e.g., "Abu Dhabi", "Dubai")
            
        Returns:
            Filtered text containing only the relevant section (DOH for Abu Dhabi, DHA for others)
        """
        if not location:
            # If no location provided, return original text
            return pdf_text
        
        location_lower = location.lower().strip()
        is_abu_dhabi = location_lower in ["abu dhabi", "abudhabi", "abu dhabi emirate", "al ain"]
        
        pdf_text_lower = pdf_text.lower()
        
        # Find section boundaries more accurately
        # Look for clear section headers like "DOH compliant plans" or "DHA compliant plans"
        doh_section_start = -1
        doh_section_end = -1
        dha_section_start = -1
        dha_section_end = -1
        
        # Find DOH section boundaries
        doh_patterns = [
            r"doh\s+compliant\s+plans",
            r"department\s+of\s+health\s+compliant",
            r"doh\s+compliant\s+plans\s+sold\s+to\s+abu\s+dhabi",
        ]
        for pattern in doh_patterns:
            import re
            match = re.search(pattern, pdf_text_lower, re.IGNORECASE)
            if match:
                doh_section_start = match.start()
                print(f"DEBUG: [GIG Filter] Found DOH section start at position {doh_section_start}")
                break
        
        # Find DHA section boundaries
        dha_patterns = [
            r"dha\s+compliant\s+plans",
            r"dubai\s+health\s+authority\s+compliant",
            r"dha\s+compliant\s+plans\s+sold\s+to\s+dubai",
        ]
        for pattern in dha_patterns:
            import re
            match = re.search(pattern, pdf_text_lower, re.IGNORECASE)
            if match:
                dha_section_start = match.start()
                print(f"DEBUG: [GIG Filter] Found DHA section start at position {dha_section_start}")
                break
        
        # Determine section boundaries
        # For GIG PDFs, we want to include the entire relevant section with all benefit data
        # The sections might overlap or have shared content, so we'll be less aggressive with filtering
        if is_abu_dhabi:
            # Extract DOH section
            if doh_section_start >= 0:
                # Include everything from DOH section start to end of document
                # Even if DHA section comes after, we include it all and let LLM filter via prompt
                section_end = len(pdf_text)
                
                # Include context before the section marker (include from start if needed)
                # For GIG PDFs, the benefit tables might be in shared sections before the marker
                context_before = max(0, doh_section_start - 10000)  # 10000 chars before for shared headers/tables
                
                # If DOH section is very early in the document, include from start
                if doh_section_start < len(pdf_text) * 0.1:  # If DOH marker is in first 10% of doc
                    context_before = 0  # Include from start
                
                filtered_text = pdf_text[context_before:section_end]
                
                print(f"DEBUG: [GIG Filter] Extracted DOH section: positions {context_before} to {section_end} ({len(filtered_text)} chars, {len(filtered_text)/len(pdf_text)*100:.1f}% of original)")
                return filtered_text
            else:
                print(f"DEBUG: [GIG Filter] DOH section not found, using original text")
                return pdf_text
        else:
            # Extract DHA section
            if dha_section_start >= 0:
                # Include everything from DHA section start to end of document
                # Even if DOH section comes after, we include it all and let LLM filter via prompt
                section_end = len(pdf_text)
                
                # Include context before the section marker (include from start if needed)
                # For GIG PDFs, the benefit tables might be in shared sections before the marker
                context_before = max(0, dha_section_start - 10000)  # 10000 chars before for shared headers/tables
                
                # If DHA section is very early in the document, include from start
                if dha_section_start < len(pdf_text) * 0.1:  # If DHA marker is in first 10% of doc
                    context_before = 0  # Include from start
                
                filtered_text = pdf_text[context_before:section_end]
                
                print(f"DEBUG: [GIG Filter] Extracted DHA section: positions {context_before} to {section_end} ({len(filtered_text)} chars, {len(filtered_text)/len(pdf_text)*100:.1f}% of original)")
                return filtered_text
            else:
                print(f"DEBUG: [GIG Filter] DHA section not found, using original text")
                return pdf_text
    
    def _build_extraction_prompt(self, text: str, insurer: Optional[str] = None, is_cigna_sc: bool = False, is_adnic: bool = False, category: Optional[str] = None, cigna_sc_plan: Optional[str] = None, mapped_network: Optional[str] = None, location: Optional[str] = None, is_gig: bool = False) -> str:
        """Build prompt for LLM to extract specific benefit pointers"""
        
        # Extract all benefit pointers (no filtering based on insurer)
        pointers_to_extract = self.BENEFIT_POINTERS.copy()
        
        # "Pre-existing and Chronic Conditions" is only for Bupa
        insurer_upper = insurer.upper() if insurer else ""
        if insurer_upper != "BUPA":
            pointers_to_extract = [p for p in pointers_to_extract if p != "Pre-existing and Chronic Conditions"]
        
        pointers_list = "\n".join([f"{i+1}. {pointer}" for i, pointer in enumerate(pointers_to_extract)])
        
        # Add CIGNA SC category-specific instructions
        cigna_sc_note = ""
        if is_cigna_sc and category:
            cat_mapping = {"A": "CAT 1", "B": "CAT 2", "C": "CAT 3"}
            cat_label = cat_mapping.get(category.upper().strip(), "")
            if cat_label:
                network_note = ""
                if mapped_network:
                    network_note = f"""
- NETWORK EXTRACTION: Extract ONLY the network "{mapped_network}". DO NOT extract all three networks (Cigna Healthcare open 1, open 2, open 3) - extract ONLY "{mapped_network}"
- If you see multiple networks listed, extract ONLY "{mapped_network}" and ignore the others
"""
                
                cigna_sc_note = f"""

CRITICAL - CIGNA SMARTCARE (SC) CATEGORY-SPECIFIC EXTRACTION:
This document contains multiple benefit categories (CAT 1, CAT 2, CAT 3). You MUST extract benefits ONLY from the {cat_label} section.
- Look for the section marked "{cat_label} SECTION (START)" in the document text
- Extract ALL benefit pointers (Annual Limit, Network, etc.) ONLY from the {cat_label} section
- DO NOT extract benefits from other CAT sections (CAT 1, CAT 2, or CAT 3) - only extract from {cat_label}
- The Annual Limit and all other benefits must be specific to {cat_label} only
- If you see multiple Annual Limits or benefit values, use ONLY the one from the {cat_label} section
{network_note}
"""
        
        # Add ADNIC class/category-specific instructions
        adnic_note = ""
        if is_adnic and category:
            category_upper = category.upper().strip()
            class_label = f"Class {category_upper}"
            
            adnic_note = f"""

CRITICAL - ADNIC CLASS-SPECIFIC EXTRACTION:
This document contains multiple benefit classes (Class A, Class B, Class C, etc.). You MUST extract benefits ONLY from the {class_label} section.
- Look for the section marked "{class_label} SECTION (START)" in the document text
- Extract ALL benefit pointers (Annual Limit, Network, etc.) ONLY from the {class_label} section
- DO NOT extract benefits from other Class sections (Class A, Class B, Class C, etc.) - only extract from {class_label}
- The Annual Limit and all other benefits must be specific to {class_label} only
- If you see multiple Annual Limits or benefit values, use ONLY the one from the {class_label} section
- If the {class_label} section is not clearly marked but you can identify class-specific benefits in tables or text, extract ONLY those benefits that correspond to {class_label}
"""
        
        # Add category-specific instructions for TOBs with Category 1/Category 2 columns (non-CIGNA, non-ADNIC)
        category_note = ""
        if category and not is_cigna_sc and not is_adnic:
            category_upper = category.upper().strip()
            # Map category to Category number: A -> Category 1, B -> Category 2, C -> Category 3
            category_mapping = {"A": "Category 1", "B": "Category 2", "C": "Category 3"}
            category_label = category_mapping.get(category_upper, f"Category {category_upper}")
            
            category_note = f"""

CRITICAL - CATEGORY-SPECIFIC EXTRACTION:
This document contains multiple benefit categories in table format (Category 1, Category 2, etc.). You MUST extract benefits ONLY from the {category_label} column.
- Look for tables with columns labeled "Category 1", "Category 2", "Category 3", etc.
- Extract ALL benefit values from the {category_label} column ONLY
- DO NOT extract values from other Category columns - only extract from {category_label}
- CRITICAL TABLE EXTRACTION: When you see a table with benefit names in the left column and "Category 1" and "Category 2" (or more) columns:
  * Find the benefit name in the left column
  * Look across the row to find the value in the {category_label} column
  * Extract ONLY that value from {category_label} column
  * Example: If table shows "Indemnity Limit" in left column, "250,000" under "Category 1", and "250,000" under "Category 2", and you need Category B:
    → Extract "250,000" from the "Category 2" column (NOT from Category 1)
- If a benefit appears in multiple tables, extract from the {category_label} column in each table
- The Annual Limit, Area of Coverage, and all other benefits must be specific to {category_label} only
- If you see the same benefit with different values in different Category columns, use ONLY the value from {category_label}
"""
        
        # Add GIG PDF location-specific instructions (DHA vs DOH)
        gig_note = ""
        if is_gig and location:
            location_lower = location.lower().strip()
            is_abu_dhabi = location_lower in ["abu dhabi", "abudhabi", "abu dhabi emirate", "al ain"]
            
            if is_abu_dhabi:
                gig_note = f"""
                
CRITICAL - GIG PDF DOH COMPLIANT EXTRACTION:
This is a GIG PDF document that contains BOTH DHA compliant and DOH compliant sections. 
You MUST extract benefits ONLY from the DOH (Department of Health) compliant section because the location is "{location}".
- Look for sections marked with "DOH compliant", "Department of Health", "DOH compliant plans", "Abu Dhabi", or "Al Ain"
- Extract ALL benefit pointers (Annual Limit, Network, Area of Coverage, etc.) ONLY from the DOH compliant section
- DO NOT extract benefits from DHA (Dubai Health Authority) compliant sections
- If you see "DHA compliant plans sold to Dubai" or similar, IGNORE those sections
- If you see "DOH compliant plans sold to Abu Dhabi and Al Ain" or similar, extract from THOSE sections
- The text has been pre-filtered to include only DOH sections, but ensure you're extracting from DOH-compliant content
"""
            else:
                gig_note = f"""
                
CRITICAL - GIG PDF DHA COMPLIANT EXTRACTION:
This is a GIG PDF document that contains BOTH DHA compliant and DOH compliant sections.
You MUST extract benefits ONLY from the DHA (Dubai Health Authority) compliant section because the location is "{location}" (not Abu Dhabi).
- Look for sections marked with "DHA compliant", "Dubai Health Authority", "DHA compliant plans", "Dubai", or "Northern Emirate"
- Extract ALL benefit pointers (Annual Limit, Network, Area of Coverage, etc.) ONLY from the DHA compliant section
- DO NOT extract benefits from DOH (Department of Health) compliant sections
- If you see "DOH compliant plans sold to Abu Dhabi and Al Ain" or similar, IGNORE those sections
- If you see "DHA compliant plans sold to Dubai and Northern Emirate" or similar, extract from THOSE sections
- The text has been pre-filtered to include only DHA sections, but ensure you're extracting from DHA-compliant content
"""
        
        # Add BUPA-specific instructions
        bupa_note = ""
        if insurer_upper == "BUPA":
            bupa_note = f"""

CRITICAL - BUPA-SPECIFIC EXTRACTION RULES:
This is a BUPA TOB document. For BUPA TOBs, there are SPECIAL EXTRACTION RULES:

1. DEDUCTIBLE / EXCESS ON CONSULTATION:
   - CRITICAL: For BUPA TOBs, this pointer MUST show CO-INSURANCE DETAILS, NOT coverage percentage
   - When you find "Consultants' fees for consultations" with text like "80% paid (20% co-insurance up to AED 50)", extract ONLY the co-insurance part: "20% co-insurance up to AED 50"
   - DO NOT extract "80% covered" or "80% paid" - extract ONLY the co-insurance details from the parentheses
   - If you see "Paid in full" or "Covered" without co-insurance, extract "Nil" or "Paid in full"
   - Example: "80% paid (20% co-insurance up to AED 50)" → Extract: "20% co-insurance up to AED 50"
   - Example: "Paid in full" → Extract: "Nil" or "Paid in full"

2. This rule applies ONLY to "Deductible / Excess on Consultation" pointer. Other pointers follow their normal extraction rules.
"""
        
        prompt = f"""You are an expert at extracting structured benefit information from health insurance Terms of Business (TOB) documents.
{cigna_sc_note}{adnic_note}{category_note}{gig_note}{bupa_note}
CRITICAL EXTRACTION PRINCIPLES:
1. EXHAUSTIVE SEARCH: Search the ENTIRE document thoroughly. Do not miss any benefits that exist.
2. EXTRACT EXACT VALUES: When extracting benefits, include the EXACT values, amounts, percentages, limits, and conditions mentioned. Do NOT just say "Covered" - extract the specific details like "AED 2,500,000", "10% Co-pay", "15 sessions per year", "Up to AED 10,000", etc.
3. TABLE STRUCTURE AWARENESS: Benefits are often in tables with rows and columns. Read across rows to understand the full benefit details including limits, co-pays, and conditions.
   - CRITICAL: Values in tables may be HIGHLIGHTED, in BOLD, or in colored backgrounds - STILL EXTRACT THEM
   - CRITICAL: If you see a benefit name in one column and an amount/value in the adjacent column, extract that amount/value
   - CRITICAL: Table values are just as valid as paragraph text - extract amounts from tables even if they're highlighted or formatted differently
   - CRITICAL FOR CATEGORY-SPECIFIC TOBs: If the table has "Category 1", "Category 2", "Category 3" columns, extract values ONLY from the specified category column (Category A → Category 1 column, Category B → Category 2 column, Category C → Category 3 column)
   - Example: If table shows "Prescribed lenses" in left column and "AED 1,000 per Year of Insurance" in right column → Extract "AED 1,000 per Year of Insurance"
   - Example: If table shows "Indemnity Limit" in left column, "250,000" under "Category 1", and "250,000" under "Category 2", and category is B → Extract "250,000" from "Category 2" column
4. SYNONYM AWARENESS: Look for synonyms, variations, alternative names, and related terms. Benefits may be phrased differently.
5. CONTEXT UNDERSTANDING: Understand context - a benefit might be mentioned in different sections (summary, detailed benefits, exclusions, etc.)
6. MULTIPLE MENTIONS: If a benefit appears multiple times, extract the most comprehensive information with all details.
7. IMPLICIT INFORMATION: Extract information even if it's not explicitly labeled with the exact term.
8. NO MISSING BENEFITS: If a benefit category exists in the document, you MUST extract it. Only use null if the benefit is explicitly stated as "not covered", "excluded", or truly absent.
9. COMBINE RELATED INFO: When a benefit has multiple aspects (e.g., "10% Coinsurance up to a maximum ceiling of AED 50"), extract the complete information.
10. HIGHLIGHTED VALUES: If amounts are highlighted, bolded, or in colored backgrounds in tables, STILL EXTRACT THEM. Highlighting is just formatting - the value is still valid.

Extract these benefit pointers:
{pointers_list}

DETAILED EXTRACTION GUIDELINES WITH SYNONYMS AND VARIATIONS:

1. ANNUAL LIMIT:
   - Look for: "Annual Limit", "Annual Maximum", "Sum Insured", "Coverage Limit", "Policy Limit", "Yearly Limit", "Per Annum Limit", "Annual Coverage", "Maximum Benefit", "Total Sum Insured", "Aggregate Limit", "Annual Aggregate Limit", "Per Policy Year", "PPPY", "Per Person Per Year", "Indemnity Limit"
   - CRITICAL: "Indemnity Limit" is a common term for Annual Limit in many TOBs - extract this value if found
   - CRITICAL FOR CATEGORY-SPECIFIC TOBs: If you see a table with "Indemnity Limit" in the left column and values under "Category 1", "Category 2", etc., extract the value from the CORRECT category column (Category A → Category 1, Category B → Category 2, Category C → Category 3)
   - Check: Overall limits, maximum coverage amounts, total benefits per year
   - Extract: The EXACT amount with currency (e.g., "AED 2,500,000", "AED 500,000/-", "AED 250,000"). If you see "Indemnity Limit 250,000", extract as "AED 250,000". If you see "Indemnity Limit" in a table with Category columns, extract from the specified category column.

2. NETWORK:
   - Look for: "Network Applicable", "Local Network", "Network Tier", "Network Plan", "Provider Network", "Panel", "Network Hospitals", "Network Providers", "Preferred Providers", "Panel Hospitals", "Network Name", "Insurance Network", "Medical Providers Network"
   - CRITICAL: If the document has BOTH a TPA/claim-handler row (e.g., "Third Party Administrator", "TPA", "Claims Administrator") and a network-tier row (e.g., "Network Applicable", "Local Network", "Network Tier"), extract the NETWORK TIER / PLAN value for this field, NOT the TPA value.
   - CRITICAL: "Third Party Administrator: MEDNET UAE" means the administrator is MEDNET. If another row says "Network Applicable: Silver Premium", then Network must be "Silver Premium", NOT "MEDNET UAE".
   - Check: Network names like MEDNET, NAS, MAXNET, NEXTCARE, CIGNA, DAMAN, ROYAL, WW (Worldwide), Silver Premium, Gold, CN, GN, RN, etc.
   - CRITICAL FOR CIGNA SC: If this is a CIGNA SmartCare document and a specific network is mapped (e.g., "Cigna Healthcare open 1"), extract ONLY that network. DO NOT extract all three networks (Cigna Healthcare open 1, open 2, open 3) - extract ONLY the mapped network.
   - Extract: The EXACT network/tier name(s) mentioned (e.g., "Silver Premium", "NAS General Network", "MEDNET Gold", "Cigna Healthcare open 1")

2a. LOCAL NETWORK / TIER:
   - Look for: "Network Tier", "Tier", "Level", "Plan Tier", "Network Level", "Network Plan", "Local Network", "Network Code"
   - CRITICAL: If you found a tier/plan like "Silver Premium", "Gold", "CN", or "GN" from "Network Applicable" or similar labels, return that same tier here as well.
   - Check: Tier names like N1, N2, N3, N4, CN, GN, GN+, RN, RN1, RN2, RN3, SRN, Gold, Silver, Platinum, Diamond, Emerald, Green, Ruby, Pearl, Amber, Bronze, Blue, Jade, etc.
   - Extract: The specific tier/level name within the network (e.g., "N1" for DubaiCare, "CN" for NAS, "Gold" for Mednet)

3. AREA OF COVERAGE:
   - Look for: "Area of Coverage", "Geographical Coverage", "Coverage Area", "Service Area", "Territory", "Region", "Coverage Territory", "Geographic Scope", "Coverage Location", "Geographical Limit", "Basic Territory", "Extended Territory"
   - CRITICAL: Look for "Basic Territory for Elective & Emergency treatment" or "Basic Territory" - this is the PRIMARY coverage area
   - CRITICAL FOR CATEGORY-SPECIFIC TOBs: If you see a table with "Basic Territory for Elective & Emergency treatment" in the left column and values under "Category 1", "Category 2", etc., extract the value from the CORRECT category column (Category A → Category 1, Category B → Category 2, Category C → Category 3)
   - Check: UAE, Dubai, Abu Dhabi, GCC, Worldwide, Regional, International, etc.
   - Extract: The EXACT geographical coverage mentioned (e.g., "UAE + India", "UAE, Arab Countries & Southeast Asia (Excluding Singapore & Hong Kong)", "Worldwide Excluding USA & Canada", "UAE", "Worldwide")
   - IMPORTANT: Extract the ACTUAL territory mentioned in "Basic Territory" or similar sections. DO NOT infer "Worldwide" if the document says "UAE + India" or similar specific territories. If the table has Category columns, extract from the specified category column.
   - Note: If different coverage for different services (e.g., "Elective: Worldwide Excluding USA & Canada, Emergency: Worldwide"), extract both

4. DEDUCTIBLE / EXCESS ON CONSULTATION:
   - CRITICAL FOR CIGNA TOBs: If this is a CIGNA document, FIRST look for a "Network Co-insurance" section. In this section, find which network plan is selected (Cigna Open 1, Cigna Open 2, or Cigna Open 3) and extract the co-insurance value for that specific network (e.g., "Cigna Open 1 - NIL" → extract "NIL", or "Cigna Open 1: 10% co-insurance" → extract "10% co-insurance"). This network co-insurance value should be used for Deductible/Excess on Consultation, Co-Payment on Out Patient, and Co-Payment on Pharmacy. ONLY if no Network Co-insurance section exists, then proceed with the extraction methods below.
   - CRITICAL EXTRACTION PRIORITY: This pointer shows DEDUCTIBLE/EXCESS/CO-INSURANCE details (e.g., "AED 50", "20% up to AED 50", "20% co-insurance up to AED 50"), NOT coverage percentage. If you find "Consultation" or "Physician Consultation" sections, look for deductible/excess/co-insurance amounts in the "Co-Insurance/Deductible" section or consultation section.
   - PRIMARY EXTRACTION METHOD (for special TOB formats - USE THIS FIRST):
     * STEP 1: Search for "Co-Insurance/Deductible" section or "Consultation Deductible/Coinsurance" or similar consultation-related sections (e.g., "Consultation", "Physician Consultation", "Doctor Consultation", "Consultation Services")
     * STEP 2: When you find consultation-related information, look for deductible/excess/co-insurance details:
       - Look for patterns like: "Consultation Deductible/Coinsurance 20% up to AED 50", "Deductible AED 50", "AED 50 deductible", "Deductible of AED 50", "Excess AED 50", "AED 50 excess", "20% up to AED 50", "20% co-insurance up to AED 50"
       - Check in "Co-Insurance/Deductible" section under "Outpatient" subsection
       - Check in the same line, below the title, or in adjacent columns
       - CRITICAL: Extract the DEDUCTIBLE/EXCESS/CO-INSURANCE details (e.g., "AED 50", "20% up to AED 50", "20% co-insurance up to AED 50")
     * STEP 3: ONLY if NO deductible/excess amount is found, then look for coverage percentages as fallback:
       - In the same line: "Physician Consultation ... 100% covered"
       - In a separate column (right-aligned): "Physician Consultation" | "100% covered" (common in tables)
       - In the same table row but different column: If "Physician Consultation" is in column 1, check column 2, 3, or the last column for "100% covered"
       - Below the title: "Physician Consultation\n100% covered"
       - With location information: "Within Abu Dhabi - 100% covered, Outside Abu Dhabi - 80% covered"
       - IMPORTANT: In table structures, the coverage percentage is often in the RIGHTMOST column of the same row as "Physician Consultation"
     * STEP 4: Look specifically for these patterns (in priority order):
       - FIRST PRIORITY: Deductible/excess amounts: "Deductible AED 50", "AED 50 deductible", "Deductible of AED 50", "Excess AED 50"
       - SECOND PRIORITY (fallback): Coverage percentages: "100% covered", "Within Abu Dhabi Emirate - 100% covered", "Outside Abu Dhabi Emirate - 80% covered", "Within Abu Dhabi - 100% covered, Outside Abu Dhabi - 80% covered"
     * STEP 5: Extract in priority order:
       - If deductible/excess/co-insurance details are found (e.g., "20% up to AED 50", "AED 50", "20% co-insurance up to AED 50"), EXTRACT THE COMPLETE DETAILS (e.g., "20% up to AED 50", "AED 50")
       - If NO deductible/excess/co-insurance details are found, extract coverage percentage as fallback (e.g., "100% covered" or "Within Abu Dhabi - 100% covered, Outside Abu Dhabi - 80% covered")
     * CRITICAL RULES:
       - PRIORITY: Deductible/excess/co-insurance details take precedence over coverage percentage
       - If you see "Consultation Deductible/Coinsurance 20% up to AED 50", extract "20% up to AED 50" (NOT "NIL" or coverage percentage)
       - If you see BOTH deductible/co-insurance text (e.g., "20% up to AED 50") AND coverage percentage (e.g., "100% covered") in the same section, EXTRACT THE DEDUCTIBLE/CO-INSURANCE DETAILS (e.g., "20% up to AED 50")
       - Extract complete deductible/co-insurance details (e.g., "20% up to AED 50", "AED 50", "20% co-insurance up to AED 50")
       - DO NOT extract descriptive text (e.g., "Deductible not applicable for follow up within 7 days")
       - DO NOT return "NIL" if deductible/co-insurance details are found - extract the actual details
     * EXAMPLE: If you see:
       "Physician Consultation
        Deductible of AED 50 (Deductible not applicable for follow up within 7 days)
        100% covered"
       Extract: "100% covered" (NOT "Deductible of AED 50 (Deductible not applicable for follow up within 7 days)")
     * If multiple locations are mentioned, extract all of them in the format shown above
   - FALLBACK METHOD (only if NO deductible/co-insurance details are found in the primary method):
     * Search for sections with titles like "Co-Insurance/Deductible", "Co-insurance/Deductible", "Deductible/Coinsurance", "Out-patient treatment", "Outpatient treatment", "Out Patient Treatment", "Out-Patient Treatment", "Outpatient services", "Out-patient services"
     * Within the "Co-Insurance/Deductible" section, look for "Consultation Deductible/Coinsurance" or "Consultation" row and extract the value (e.g., "20% up to AED 50")
     * Within the Out-patient treatment section, look specifically for "Consultants' fees for consultations" (or similar phrases like "Consultant fees", "Consultation fees", "Consultants fees", "Consultant's fees", "Consultation charges")
     * Extract ONLY the deductible/excess/co-insurance value associated with Consultants' fees for consultations (e.g., "10% Coinsurance up to a maximum ceiling of AED 50", "20% co-insurance up to AED 50", "20% up to AED 50", "AED 50 deductible", "80% paid (20% co-insurance up to AED 50)")
     * DO NOT extract the section title or descriptive explanation text
     * BUPA-SPECIFIC NOTE: In BUPA TOBs, you may see in table format:
       - "Consultants' fees for consultations" in one column and "Paid in full" in the adjacent column → Extract as "Paid in full" or "Nil" (no co-insurance)
       - "Consultants' fees for consultations" in one column and "80% paid (20% co-insurance up to AED 50)" in the adjacent column → Extract the CO-INSURANCE DETAILS: "20% co-insurance up to AED 50" (extract ONLY the co-insurance part, NOT the coverage percentage)
       - If BOTH "Paid in full" AND "80% paid" appear in the same row (e.g., "Paid in full" and "80% paid (20% co-insurance up to AED 50)"), check which one applies to "Consultants' fees for consultations" specifically
       - CRITICAL FOR BUPA: This pointer shows CO-INSURANCE DETAILS (e.g., "20% co-insurance up to AED 50"), NOT coverage percentage. Extract the co-insurance details from the parentheses or from the co-insurance text.
       - CRITICAL TABLE EXTRACTION: Look for "Consultants' fees for consultations" in the left column and check the adjacent column (usually labeled "Premier", "Coverage", or similar) for the value. Extract the CO-INSURANCE DETAILS from that column (e.g., if it says "80% paid (20% co-insurance up to AED 50)", extract "20% co-insurance up to AED 50")
   - Extract: For BUPA TOBs, extract CO-INSURANCE DETAILS (e.g., "20% co-insurance up to AED 50", "10% co-insurance", "Nil" or "Paid in full" if no co-insurance). For non-BUPA TOBs, extract DEDUCTIBLE/CO-INSURANCE DETAILS (e.g., "20% up to AED 50", "AED 50", "20% co-insurance up to AED 50") from "Co-Insurance/Deductible" section or consultation sections. If you see "Consultation Deductible/Coinsurance 20% up to AED 50", extract "20% up to AED 50". If NO deductible/co-insurance details are found, then extract coverage percentages as fallback (e.g., "100% covered" or "Within Abu Dhabi - 100% covered, Outside Abu Dhabi - 80% covered"). DO NOT return "NIL" if deductible/co-insurance details exist in the document.

5. CO-PAYMENT ON OUT PATIENT:
   - CRITICAL FOR CIGNA TOBs: If this is a CIGNA document, FIRST look for a "Network Co-insurance" section. In this section, find which network plan is selected (Cigna Open 1, Cigna Open 2, or Cigna Open 3) and extract the co-insurance value for that specific network (e.g., "Cigna Open 1 - NIL" → extract "NIL", or "Cigna Open 1: 10% co-insurance" → extract "10% co-insurance"). This network co-insurance value should be used for Deductible/Excess on Consultation, Co-Payment on Out Patient, and Co-Payment on Pharmacy. ONLY if no Network Co-insurance section exists, then proceed with the extraction methods below.
   - CRITICAL EXTRACTION PRIORITY: This is an EXCEPTIONAL pointer - you must extract the COVERAGE/CO-PAYMENT from the DIAGNOSTIC IMAGING AND TESTS section - i.e. the row or section that explicitly mentions X-ray, MRI, CT-scan, Ultrasound, Endoscopy, or diagnostic services. DO NOT use the general out-patient co-insurance text (e.g., "80% paid (20% co-insurance)") - that applies only to consultations, NOT to diagnostics. You MUST find the specific row/section for "X-ray, MRI, CT-scan", "Diagnostic Investigations", "Pathology, X-rays and diagnostic tests", or similar and extract from THAT.
   - TABLE FORMAT (e.g. "Out-patient Health Services"): In benefits tables, you MUST use the row that explicitly names the imaging modalities: "X-ray, MRI, CT-scan, Ultra Sound and Endoscopy diagnostic services" (or "X-ray, MRI, CT-scan...", "X-ray, MRI, CT-scan, Ultra Sound and Endoscopy"). Do NOT use the row "Coinsurance on Other OP services (Laboratory, Radiology etc)" - that row has a different meaning and often shows "0%" for a different scope. Use ONLY the row whose label contains "X-ray" AND "MRI" AND "CT-scan" (or "CT scan"). When that row says "Covered up to the AML", extract exactly "Covered up to the AML" (do not convert to "0%"). When it says "Covered" or "0% coinsurance", extract as "Covered" or "0%" accordingly. Do NOT use the consultation deductible row (e.g. "20% up to AED 50") for this pointer.
   - ABSOLUTE RULE: This pointer is for DIAGNOSTICS/LABORATORY TESTS ONLY. It is NOT for consultations. Even if you see "80% paid (20% co-insurance)" in a general "Out-patient" section or near "Consultants' fees", DO NOT use that value. You MUST find the specific "Pathology, X-rays and diagnostic tests", "X-ray, MRI, CT-scan...", or "Diagnostic Investigations & Procedures" section and extract its coverage.
   - IMPORTANT: In "Out-patient Health Services" tables, the row "Coinsurance on Other OP services (Laboratory, Radiology etc)" is NOT the correct row. You MUST find the separate row that says "X-ray, MRI, CT-scan, Ultra Sound and Endoscopy diagnostic services" and use that row's value (e.g. "Covered up to the AML" → extract "Covered up to the AML"; "Covered" → "Covered" or "100% covered").
   - PRIMARY EXTRACTION METHOD (USE THIS FIRST - HIGHEST PRIORITY):
     * STEP 1: Search for the row whose label contains "X-ray" AND "MRI" AND "CT-scan" (or "CT scan") together - e.g. "X-ray, MRI, CT-scan, Ultra Sound and Endoscopy diagnostic services". Do NOT use the row "Coinsurance on Other OP services (Laboratory, Radiology etc)" even if it mentions Laboratory/Radiology. IGNORE "Consultation" or "Consultants' fees" sections. The correct row explicitly lists the imaging types: X-ray, MRI, CT-scan, Ultra Sound, Endoscopy.
     * STEP 2: When you find the row/section for "X-ray, MRI, CT-scan", "Pathology, X-rays and diagnostic tests", "Diagnostic Investigations & Procedures", "Diagnostics", "Laboratory, Radiology, Pathology and Diagnostic services", or "Laboratory", look in the SAME TABLE ROW or SAME COLUMN for the COVERAGE PERCENTAGE or coinsurance. The coverage might appear as:
       - "Paid in full" → Extract as "100% covered" (this is the CORRECT value for BUPA and similar formats)
       - "100% covered"
       - "90% covered"
       - "80% covered"
       - "Covered up to the AML" or "Covered up to AML" → Extract exactly "Covered up to the AML" (preserve PDF wording; do NOT convert to "0%")
       - "0% coinsurance" or "0% Coinsurance" in that same X-ray/MRI/CT-scan row only → Extract as "0%"
       - In the same line: "Pathology, X-rays and diagnostic tests Paid in full" → Extract as "100% covered"
       - In a separate column (right-aligned): "X-ray, MRI, CT-scan..." or "Pathology, X-rays and diagnostic tests" | "Paid in full" or "Covered up to the AML" (common in tables) → Extract from that column
       - In the same table row but different column: If "X-ray", "MRI", "Diagnostics", or "Pathology" is in column 1, check column 2, 3, or the last column for "Paid in full", "100% covered", "Covered", or "0% coinsurance"
       - IMPORTANT: In table structures, the coverage status is often in the RIGHTMOST column (or adjacent column) of the same row as the X-ray/MRI/CT-scan/Diagnostics row
       - CRITICAL TABLE EXTRACTION: Look for the row that contains "X-ray", "MRI", "CT-scan", "Ultra Sound", "Endoscopy", "Diagnostic services", "Pathology, X-rays and diagnostic tests", or "Laboratory, Radiology" in the left column and check the adjacent column (e.g. "Coverage", "Premier") for the value. Use THAT row only. DO NOT use the consultation or "Applicable deductible" row.
     * STEP 3: EXTRACT THE COVERAGE/CO-PAYMENT AS IT APPEARS:
       - If the text says "Paid in full" → Extract as "100% covered" (CRITICAL: This is the correct value, NOT the general out-patient co-insurance)
       - If the text says "100% covered" → Extract as "100% covered"
       - If the text says "Covered up to the AML" or "Covered up to AML" → Extract exactly "Covered up to the AML"
       - If the text says "0% coinsurance" or "0% Coinsurance" for that diagnostic row → Extract as "0%"
       - If the text says "90% covered" → Extract as "90% covered"
       - If the text says "80% covered" → Extract as "80% covered"
       - If the text says "Covered" (without percentage) → Extract as "100% covered" or "0%"
       - If NO coverage percentage is found but "Nil" or "NIL" is explicitly stated → Extract as "Nil"
     * CRITICAL RULE: DO NOT extract the general out-patient co-insurance text (e.g., "80% paid (20% co-insurance up to AED 50)") even if it appears in a general "Out-patient" section. That co-insurance applies to consultations only, NOT to diagnostics/laboratory tests. The Diagnostics/Laboratory/Pathology section has its OWN coverage status (usually "Paid in full" = "100% covered").
     * ABSOLUTE PROHIBITION: If you see text containing "consultants' fees", "consultation", "consultant", or "for consultations only", DO NOT use that value for Co-Payment on Out Patient. That text is ONLY for the Deductible/Excess on Consultation pointer. You MUST find a SEPARATE section about "Pathology", "Diagnostics", "Laboratory", "X-rays", or "diagnostic tests" and extract the coverage from THAT section.
     * BUPA-SPECIFIC EXAMPLE: In BUPA TOBs, you will see:
       - "Consultants' fees for consultations ... 80% paid (20% co-insurance up to AED 50) for out-patient consultants' fees for consultations only" ← This is WRONG for Out Patient pointer. This is ONLY for Deductible/Excess on Consultation pointer.
       - "Pathology, X-rays and diagnostic tests Paid in full" ← Extract "100% covered" from THIS section for Out Patient pointer. This is the CORRECT value.
       - DO NOT confuse these two sections. They are SEPARATE and have DIFFERENT coverage values. If you extract consultation co-insurance for Out Patient, you have made an ERROR.
   - FALLBACK METHOD (only if no coverage percentage is found in Diagnostics/Laboratory/Pathology section):
     * Search for sections with titles like "Pathology, X-rays, diagnostic tests and therapies", "Pathology, X-rays and diagnostic tests", "Pathology, X-rays, diagnostic tests", "Diagnostic Investigations & Procedures", "Diagnostic Investigations and Procedures", or any section that mentions pathology, X-rays, radiology, diagnostic investigations, or diagnostic tests together
     * In the Pathology/X-rays/diagnostic tests/diagnostic investigations section, look for coverage percentages (e.g., "100% covered", "90% covered") or coverage status (e.g., "Paid in full" → "100% covered", "Covered" → "100% covered")
     * CRITICAL: If you see "Diagnostic Investigations & Procedures" or "Diagnostic Investigations and Procedures" marked as "Covered" in a table, extract as "100% covered"
     * DO NOT extract the section title or the descriptive explanation text
     * Extract the coverage percentage as it appears (e.g., "100% covered", "90% covered")
   - Extract: Extract from the row that explicitly says "X-ray, MRI, CT-scan" (and optionally Ultra Sound, Endoscopy) - NOT from "Coinsurance on Other OP services (Laboratory, Radiology etc)". When that X-ray/MRI/CT-scan row says "Covered up to the AML", return exactly "Covered up to the AML". When it says "Paid in full" or "Covered", return "100% covered" or "Covered". CRITICAL: Do NOT use the row "Coinsurance on Other OP services (Laboratory, Radiology etc)" for this pointer - that row is different. Use only the row that names X-ray, MRI, CT-scan (and Ultra Sound, Endoscopy) explicitly. DO NOT extract from "Consultants' fees" or "Consultation" or "Applicable deductible for consultation" - those are for Deductible/Excess on Consultation.

6. CO-PAYMENT ON PHARMACY:
   - CRITICAL FOR CIGNA TOBs: If this is a CIGNA document, FIRST look for a "Network Co-insurance" section. In this section, find which network plan is selected (Cigna Open 1, Cigna Open 2, or Cigna Open 3) and extract the co-insurance value for that specific network (e.g., "Cigna Open 1 - NIL" → extract "NIL", or "Cigna Open 1: 10% co-insurance" → extract "10% co-insurance"). This network co-insurance value should be used for Deductible/Excess on Consultation, Co-Payment on Out Patient, and Co-Payment on Pharmacy. ONLY if no Network Co-insurance section exists, then proceed with the extraction methods below.
   - CRITICAL: This benefit pointer MUST be extracted from sections related to outpatient/pharmacy benefits. Search in multiple possible section locations.
   - STEP 1: Search for sections with titles like (PRIORITY ORDER):
     * "Outpatient Benefits" (HIGHEST PRIORITY - many TOBs use this exact title)
     * "Out-patient treatment"
     * "Outpatient treatment"
     * "Out Patient Treatment"
     * "Out-Patient Treatment"
     * "Outpatient services"
     * "Out-patient services"
     * "Pharmacy" (standalone section - also search for this)
     * Any section that mentions outpatient treatment, outpatient benefits, or outpatient services
   - STEP 2: Within these sections, look specifically for pharmacy/pharmaceutical/medicine-related items in this order:
     * FIRST: Look for "Prescribed Pharmaceuticals" (exact phrase - many TOBs use this)
     * SECOND: Look for "Prescribed medicines" (or similar phrases like "Prescribed medications", "Prescription medicines", "Prescription medications")
     * THIRD: Look under "Pharmacy" subsection/header within the main section
     * FOURTH: Look for general terms like "Pharmacy", "Pharmaceuticals", "Prescription drugs", "Medicines", "Drugs"
   - STEP 3: Extract the co-payment value associated with pharmacy/pharmaceutical/medicine items:
     * CRITICAL RULE: Look in the SAME TABLE ROW or SAME COLUMN as "Prescribed medicines" for the coverage/payment value. In table structures, the value is typically in the column immediately to the right of "Prescribed medicines".
     * PRIORITY 1: Look for the coverage/payment value DIRECTLY in the "Prescribed medicines" row/column:
     *   - If you see "Paid in full" in the same row/column as "Prescribed medicines" → Extract as "Nil" (meaning no co-payment, insurance pays 100%)
     *   - If you see "100% covered" in the same row/column as "Prescribed medicines" → Extract as "Nil" (meaning no co-payment, insurance pays 100%)
     *   - If you see "Covered" or "Nil" or "NIL" explicitly stated for Prescribed medicines → Extract as "Nil" (meaning no co-payment)
     *   - If you see explicit co-payment like "20% Co-insurance", "10% Co-pay", "80% paid (20% co-insurance up to AED 50)" in the Prescribed medicines row/column → Extract that value
     *   - CRITICAL: "100% covered" means NO co-payment, so extract as "Nil", NOT as "100% covered"
     * PRIORITY 2: If NO explicit value is found in the Prescribed medicines row/column:
     *   - If you see "The out-patient co-insurance applies for this benefit" but NO specific co-insurance value is mentioned in the Prescribed medicines row/column → Extract as "Nil" (no explicit co-payment value found)
     *   - If there's NO mention of co-insurance or co-payment for Prescribed medicines at all → Extract as "Nil"
     *   - DO NOT infer co-payment from general out-patient rules unless a SPECIFIC co-insurance value is explicitly stated in the Prescribed medicines row/column
     * CRITICAL TABLE EXTRACTION: In table formats, look for "Prescribed medicines" in the left column and check the adjacent column (usually labeled "Premier", "Coverage", or similar) for the value. If that column shows "Paid in full", extract "Nil".
     * CRITICAL: The phrase "The out-patient co-insurance applies for this benefit" in the explanation column is NOT enough - you need an ACTUAL co-insurance value in the coverage/payment column. If the coverage column shows "Paid in full", return "Nil".
     * DO NOT extract the section title or descriptive explanation text
     * Focus on the specific co-payment value for pharmacy/pharmaceutical/medicine items within the Out-patient treatment section
     * BUPA-SPECIFIC: In BUPA TOBs, if the table shows "Prescribed medicines" in one column and "Paid in full" in the adjacent column, extract as "Nil" (no co-payment). Do NOT use the general out-patient co-insurance rule.
   - STEP 4: ONLY if NO "Out-patient treatment" section exists or pharmacy/pharmaceutical/medicine co-payment is not found in that section, then fall back to searching for general pharmacy co-payment terms: "Pharmacy Co-pay", "Drug Co-pay", "Medication Co-pay", "Pharmacy Co-insurance", "Prescription Co-pay", "Pharmaceutical Co-pay", "Medicine Co-pay", "Drug Co-insurance", "Pharmacy Cost Share", "Pharmaceuticals Co-Insurance", "Co-Payment on Pharmacy"
   - ALTERNATIVE EXTRACTION METHOD (for special TOB formats - PRIORITIZE THIS WHEN FOUND):
     * IMPORTANT: If you found coverage status for "Pharmaceuticals/Drugs Sublimit" (e.g., "Covered", "100% covered", "90% covered", "80% covered"), then:
       * Calculate the CO-PAYMENT ON PHARMACY as the remaining percentage from 100%
       * Examples:
         - If Pharmaceuticals is "Covered" or "100% covered" → Co-Payment on Pharmacy = "Nil" (no co-payment)
         - If Pharmaceuticals is "90% covered" → Co-Payment on Pharmacy = "10%" (co-payment is 10%)
         - If Pharmaceuticals is "80% covered" → Co-Payment on Pharmacy = "20%" (co-payment is 20%)
       * This is the remaining percentage that the patient pays
       * EXTRACT ONLY THE CO-PAYMENT PERCENTAGE (e.g., "Nil", "10%", "20%") - do not include additional text
   - Extract: ONLY the co-payment value from pharmacy/pharmaceutical/medicine items in the Out-patient treatment section. CRITICAL: If "Paid in full", "100% covered", "Covered", or "Nil" → return "Nil" (no co-payment). "100% covered" means insurance pays 100%, so co-payment is "Nil", NOT "100% covered". Otherwise, extract the EXACT and COMPLETE co-payment text including any caps or limits (e.g., "80% paid (20% co-insurance up to AED 50)", "20% Co-Insurance up to AED 50", "10% Co-pay"), OR if that section doesn't exist, extract the general pharmacy co-payment percentage or amount, OR if you found Pharmaceuticals coverage percentage, calculate and extract the remaining percentage as co-payment (e.g., if Pharmaceuticals is "90% covered", extract "10%" or "10% co-payment"). IMPORTANT: Extract the COMPLETE co-insurance text when available, not just the percentage.

7. PHARMACEUTICALS/DRUGS SUBLIMIT:
   - CRITICAL: This benefit pointer MUST be extracted from sections related to outpatient/pharmacy benefits. Search in multiple possible section locations.
   - STEP 1: Search for sections with titles like (PRIORITY ORDER):
     * "Outpatient Benefits" (HIGHEST PRIORITY - many TOBs use this exact title)
     * "Out-patient treatment"
     * "Outpatient treatment"
     * "Out Patient Treatment"
     * "Out-Patient Treatment"
     * "Outpatient services"
     * "Out-patient services"
     * "Pharmacy" (standalone section - also search for this)
     * Any section that mentions outpatient treatment, outpatient benefits, or outpatient services
   - STEP 2: Within these sections, look specifically for pharmaceutical-related terms in this order:
     * FIRST: Look for "Prescribed Pharmaceuticals" (exact phrase - many TOBs use this)
     * SECOND: Look for "Prescribed medicines" (or similar phrases like "Prescribed medications", "Prescription medicines", "Prescription medications")
     * THIRD: Look under "Pharmacy" subsection/header within the main section
     * FOURTH: Look for general terms like "Pharmaceuticals", "Drugs", "Medicines"
   - STEP 3: Extract the coverage status or limit value:
     * CRITICAL: Look in the SAME TABLE ROW or SAME COLUMN as "Prescribed Pharmaceuticals" or "Prescribed medicines" for the coverage status/value
     * If you see "Covered" in the same row/column → Extract as "Covered" (this means 100% covered, so extract "Covered" or "100% covered")
     * If you see "100% covered" → Extract as "100% covered"
     * If you see "90% covered" → Extract as "90% covered"
     * If you see "80% covered" → Extract as "80% covered"
     * If you see a limit amount with currency (e.g., "AED 73,450", "AED 50,000 per year") → Extract that amount
     * DO NOT extract the section title or descriptive explanation text
     * Focus on the specific coverage status or limit value for Prescribed Pharmaceuticals/Prescribed medicines
   - STEP 4: ONLY if NO outpatient/pharmacy section exists or pharmaceutical information is not found, then fall back to searching for general pharmaceutical sublimit terms: "Drug Sublimit", "Pharmaceutical Sublimit", "Medicine Limit", "Drug Limit", "Pharmacy Limit", "Prescription Limit", "Medication Sublimit", "Pharmaceutical Limit", "Drug Coverage Limit", "Medicine Coverage Limit"
   - ALTERNATIVE EXTRACTION METHOD (for special TOB formats - PRIORITIZE THIS WHEN FOUND):
     * IMPORTANT: If you find sections mentioning "Pharmaceuticals", "Long term medications", "Prescription drugs", "Medicines", "Pharmacy", "Drugs", or similar pharmaceutical-related terms with coverage percentages like:
       - "100% covered"
       - "90% covered"
       - "80% covered"
       - "Covered" (without percentage - treat as "100% covered" or extract as "Covered")
     * EXTRACT THE COVERAGE STATUS DIRECTLY (e.g., "Covered", "100% covered", "90% covered")
     * This is the PREFERRED format for this pointer when found - extract the exact coverage status
     * DO NOT extract currency amounts if coverage status/percentages are found - prioritize the coverage status
   - Extract: The coverage status from Prescribed Pharmaceuticals/Prescribed medicines (e.g., "Covered", "100% covered", "90% covered"), OR the sublimit/limit value with currency (e.g., "AED 73,450", "AED 50,000 per year"), OR if that section doesn't exist, extract the general pharmaceutical/drug sublimit amount with currency, OR if you find coverage percentages for Pharmaceuticals, extract those EXACTLY as shown (e.g., "100% covered", "90% covered"). CRITICAL: If you see "Covered" status, extract it as "Covered" or "100% covered" - do not return null.

8. HOSPITAL ACCOMMODATION:
   - Look for: "Hospital Accommodation", "Room Type", "Accommodation", "Room Category", "Hospital Room", "Inpatient Room", "Room Charges", "Accommodation Charges", "Room and Board", "Private Room", "Semi-Private Room", "Standard Room", "Suite", "Accommodation (Upgrading up on patient request or in case of nonavailability of covered Room Type is at the expenses of insured member)", "In-patient cash benefit if Free of Charge treatment is taken free of charge at a Govt. Facility in UAE"
   - Check: Room types covered, accommodation limits, room charges
   - Extract: The EXACT room type and any limits (e.g., "Covered in Private Room", "Covered Up to AED 250 per night / Maximum of 7 days")

9. HOSPITAL CHARGES:
   - Look for: "Hospital Charges", "Inpatient Charges", "Hospital Services", "Inpatient Services", "Hospital Fees", "Inpatient Fees", "Hospital Costs", "Surgery Charges", "Operating Theatre", "Surgeon Fees", "Anesthetist Fees", "Consultant Fees", "Hospital Expenses"
   - Check: All charges covered during hospitalization, surgery, procedures

10. HEALTH CHECK:
   - Look for: "Health Check", "Health Screening", "Preventive Care", "Preventive Services", "Wellness Check", "Annual Checkup", "Routine Checkup", "Preventive Health", "Health Screening", "Preventive Examination", "Wellness Services", "Preventive Tests", "Screening Tests", "Annual Health Check Up", "Routine adult physical examinations", "Wellness Health Check-Up"
   - Check: Preventive care benefits, health screenings, annual checkups, vaccinations
   - CRITICAL TABLE EXTRACTION: If you see Health Check in a table with an amount in the adjacent column, extract that amount. Even if highlighted, bolded, or in a colored background, STILL EXTRACT IT.
   - CRITICAL FOR CATEGORY-SPECIFIC TOBs: If the table has "Category 1", "Category 2" columns, extract the value from the CORRECT category column (Category A → Category 1, Category B → Category 2)
   - CRITICAL: Extract ONLY the limit and coverage details. DO NOT include co-payment, co-insurance, or coverage percentage in this field - those belong in "Health Check - Co-Payment". For example:
     * If TOB shows in table: "Health Check" (left column) and "AED 2,000 per year" (right column) → Extract as: "AED 2,000 per year of insurance"
     * If TOB shows: "Covered up to AED 1,000 with 10% Co-pay" → Extract as: "Covered up to AED 1,000" (DO NOT include "with 10% Co-pay")
     * Extract ONLY: The limit amount with currency and any coverage details (e.g., "Covered up to AED 1,000", "AED 1,000 per year", "AED 2,000 per year of insurance")
     * DO NOT include any co-payment, co-insurance, or coverage percentage information
     * IMPORTANT: Extract amounts from tables even if they appear highlighted, bolded, or in colored backgrounds

11. HEALTH CHECK - CO-PAYMENT:
   - Look for: "Health Check Co-pay", "Preventive Co-pay", "Screening Co-pay", "Wellness Co-pay", "Checkup Co-pay", "Preventive Care Co-pay", "Health Screening Co-pay", "Wellness Benefit" with co-insurance information
   - CRITICAL FOR CATEGORY-SPECIFIC TOBs: If the table has "Category 1", "Category 2" columns, extract the co-payment value from the CORRECT category column (Category A → Category 1, Category B → Category 2)
   - Check: Co-payment specifically for health checks/preventive services

12. DENTAL:
    - Look for: "Dental", "Dental Care", "Dental Services", "Dental Treatment", "Dental Benefits", "Oral Care", "Dental Coverage", "Dentistry", "Dental Procedures", "Dental Services Limit"
    - Check: General dental benefits, dental coverage limits, dental services included
    - CRITICAL: Extract ONLY the limit/coverage amount. DO NOT include co-insurance, co-payment, or coverage percentage in this field - those belong in "Dental - Co-Payment". For example:
      * If TOB shows: "Annual Maximum AED 3,000 per year of insurance, 0% co-insurance for Class one and Class two treatments" → Extract as: "Annual Maximum AED 3,000 per year of insurance" (DO NOT include "0% co-insurance for Class one and Class two treatments")
      * If TOB shows: "Maximum Annual limit of AED 3,500 Per Person" and "80% covered" → Extract as: "Maximum Annual limit of AED 3,500 Per Person" (DO NOT include "80% covered" - that belongs in co-payment field)
      * Extract ONLY: The limit amount with currency and frequency (e.g., "Annual Maximum AED 3,000 per year of insurance", "Maximum Annual limit of AED 3,500 Per Person")
      * DO NOT include any co-insurance, co-payment, or coverage percentage information

13. DENTAL - CO-PAYMENT:
    - Look for: "Dental Co-pay", "Dental Co-insurance", "Dental Cost Share", "Dental Co-payment", "Dental Cost Sharing", "Class one", "Class 1", "Class I", "co-insurance of X% applies", "coinsurance of X% applies", or percentage coverage statements like "X% covered" (where X% covered means (100-X)% co-payment)
    - Check: Co-payment for dental services
    - CRITICAL: Extract co-insurance/co-payment EVEN IF the Dental benefit is "No benefit" or "Not Covered". If the TOB mentions co-insurance in the dental section (e.g., "Routine dental care (co-insurance of 20% applies) - No benefit"), extract the co-insurance percentage (e.g., "20% co-insurance")
    - CRITICAL: Extract ONLY co-payment for CLASS ONE (Class 1) dental treatment. DO NOT include Class two (Class 2) or Class three (Class 3) information.
    - CRITICAL: If the TOB mentions multiple classes like "0% co-insurance for Class one and Class two treatments" → Extract ONLY "0% co-insurance for Class one" (exclude Class two)
    - EXCLUDE: Any mention of "Class two", "Class 2", "Class II", "Class three", "Class 3", "Class III", "major", "major restorative", "orthodontic", "crowns", "bridges", "implants", "major dental", "complex dental", "dental surgery" - Class 2 and Class 3 belong in "Dental - Major" field, NOT here
    - IMPORTANT: If the TOB says "X% covered" (e.g., "80% covered"), this means the user pays (100-X)% as co-payment. Extract the USER'S co-payment percentage, not the coverage percentage. For example:
      * "80% covered" → Extract as "20%" or "20% co-payment" (user pays 20%)
      * "100% covered" → Extract as "Nil" or "0%" (user pays nothing)
      * "70% covered" → Extract as "30%" or "30% co-payment" (user pays 30%)
    - CRITICAL: If the TOB says "We pay: 100% of preventive treatment" or "100% of routine treatment" or similar phrases like "100% of [treatment type]", this means the insurance pays 100%, so there is NO co-payment. Extract as "Nil" (NOT the descriptive text like "100% of preventive treatment").
    - CRITICAL: DO NOT extract descriptive coverage text like "100% of preventive treatment (check ups, X-rays, scale and polish)" - this is NOT a co-payment value. If you see "100% of" or "We pay 100% of", extract "Nil" because there's no co-payment.
    - If explicit co-payment is mentioned for Class one treatment (e.g., "20% co-payment", "10% co-insurance", "0% co-insurance for Class one", "co-insurance of 20% applies"), extract that value directly
    - If the TOB shows multiple classes like "0% co-insurance for Class one and Class two treatments" → Extract ONLY the Class one part: "0% co-insurance for Class one"
    - BUPA-SPECIFIC: If you see "We pay: 100% of preventive treatment... 100% of routine treatment", extract as "Nil" (no co-payment, insurance pays 100%)

14. DENTAL - MAJOR:
    - Look for: "Major Dental", "Major Dental Procedures", "Complex Dental", "Dental Surgery", "Major Dental Treatment", "Advanced Dental", "Dental Operations", "Major Dental Work", "Major Restorative", "Orthodontic", "Crowns", "Bridges", "Implants", "Major Restorative Treatment", "Orthodontic Treatment", "Class two", "Class 2", "Class II", "Class three", "Class 3", "Class III", "Basic restorative treatment", "Periodontal treatment", "Treatment of dental injury"
    - Check: Major/complex dental procedures, dental surgery coverage, major restorative work, orthodontic treatment, Class 2 and Class 3 treatments
    - CRITICAL: Extract ONLY information for CLASS TWO (Class 2) and CLASS THREE (Class 3) dental treatments. DO NOT include Class one (Class 1) information.
    - CRITICAL: You MUST extract BOTH Class 2 AND Class 3 information, even if they appear in separate sections or have different values. DO NOT extract only one class - extract BOTH.
    - CRITICAL: If Class 2 and Class 3 are mentioned separately in the TOB, you MUST combine them into one response. For example:
      * If TOB shows:
        "Class two: Basic restorative treatment, periodontal treatment and treatment of dental injury - 20% co-insurance
         Class three: Major restorative treatment - Not Covered"
        → Extract as: "Class two: Basic restorative treatment, periodontal treatment and treatment of dental injury - 20% co-insurance. Class three: Major restorative treatment - Not Covered"
      * If TOB shows: "Class 2: 20% co-insurance, Class 3: Not Covered" → Extract as: "Class 2: 20% co-insurance, Class 3: Not Covered"
      * If TOB shows: "20% co-insurance for Class two and Class three" → Extract as: "20% co-insurance for Class two and Class three"
    - CRITICAL: If the TOB mentions multiple classes like "0% co-insurance for Class one and Class two treatments" → Extract ONLY "Class two" part (exclude Class one), but still include Class 3 if mentioned separately
    - IMPORTANT: Extract BOTH the coverage/co-payment information AND the procedure types for Class 2 and Class 3 dental work. Include ALL details:
      * Procedure types (e.g., "Basic restorative treatment", "Periodontal treatment", "Major restorative treatment")
      * Co-insurance percentages (e.g., "20% co-insurance")
      * Coverage status (e.g., "Not Covered", "Covered")
      * Any conditions or limits
    - This field should contain ALL information related to Class 2 and Class 3 dental procedures, including co-payment percentages specific to these classes. If Class 2 and Class 3 have different values, include BOTH.

15. ALTERNATIVE MEDICINE:
    - Look for: "Alternative Medicine", "Complementary Medicine", "Traditional Medicine", "Ayurveda", "Homeopathy", "Acupuncture", "Chiropractic", "Naturopathy", "Herbal Medicine", "Alternative Therapy", "Complementary Therapy", "Traditional Therapy"
    - Check: All forms of alternative/complementary medicine coverage
    - CRITICAL: Extract ONLY the limit/sublimit amount and inclusion details. DO NOT include co-insurance, co-payment, or coverage percentage in this field - those belong in "Alternative Medicine - Co-Payment". For example:
      * If TOB shows: "(including sessions/consultations up to AED 2,500 Per Person Per Policy Year)" and "20% Co-Insurance" → Extract as: "Including sessions/consultations up to AED 2,500 Per Person Per Policy Year" (DO NOT include "20% Co-Insurance")
      * If TOB shows: "AED 3,000 per year of insurance, 20% Co-Insurance" → Extract as: "AED 3,000 per year of insurance" (DO NOT include "20% Co-Insurance")
      * Extract ONLY: The limit amount with currency (e.g., "AED 3,000 per year of insurance", "AED 2,500 Per Person Per Policy Year")
      * Include any inclusion details (e.g., "including sessions/consultations") but exclude co-insurance/co-payment information

16. ALTERNATIVE MEDICINE - CO-PAYMENT:
    - Look for: "Alternative Medicine Co-pay", "Complementary Medicine Co-pay", "Alternative Therapy Co-pay", "Traditional Medicine Co-pay", or percentage coverage statements like "X% covered" (where X% covered means (100-X)% co-payment)
    - Check: Co-payment for alternative medicine services
    - IMPORTANT: If the TOB says "X% covered" (e.g., "100% covered"), this means the user pays (100-X)% as co-payment. Extract the USER'S co-payment percentage, not the coverage percentage. For example:
      * "100% covered" → Extract as "Nil" or "0%" (user pays nothing)
      * "80% covered" → Extract as "20%" or "20% co-payment" (user pays 20%)
      * "70% covered" → Extract as "30%" or "30% co-payment" (user pays 30%)
    - If explicit co-payment is mentioned (e.g., "20% co-payment", "10% co-insurance"), extract that value directly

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
    - Look for: "Psychiatry", "Psychiatric Services", "Mental Health", "Mental Health Services", "Psychiatric Treatment", "Psychiatric Care", "Mental Health Care", "Psychiatric Consultation", "Mental Health Treatment", "Psychiatric Therapy", "Behavioral Health", "Psychiatric Treatment (Out-Patient)", "Outpatient Psychiatric Treatment", "Out-Patient Psychiatry", "Psychological Counselling", "Psychiatry and Mental Health"
    - CRITICAL: Extract ONLY OUTPATIENT psychiatry benefits. DO NOT include inpatient psychiatry information. If both inpatient and outpatient are mentioned, extract ONLY the outpatient part.
    - Check: Outpatient psychiatry benefits, outpatient mental health coverage, outpatient psychiatric services limits
    - CRITICAL: Extract ONLY the limit/maximum amount and inclusion details for OUTPATIENT ONLY. DO NOT include co-payment, co-insurance, or coverage percentage in this field - those belong in "Psychiatry - Co-Payment". For example:
      * If TOB shows: "Max 30 days per year of insurance for in-patient, AED 1,000 per year of insurance for out-patient" → Extract as: "AED 1,000 per year of insurance for out-patient" (ONLY the outpatient part, exclude inpatient)
      * If TOB shows: "(Including Mental Health counselling)", "(Maximum Limit Per Person Per Year of AED 10,000)", and "100% covered" → Extract as: "Including Mental Health counselling, Maximum Limit Per Person Per Year of AED 10,000" (DO NOT include "100% covered" - that belongs in co-payment field)
      * Extract ONLY: The limit amount with currency and any inclusion details (e.g., "AED 1,000 per year of insurance for out-patient", "Maximum Limit Per Person Per Year of AED 10,000")
      * DO NOT include any co-payment, co-insurance, or coverage percentage information
      * EXCLUDE: Any mention of "in-patient", "inpatient", "IP", "hospitalization", "inpatient psychiatry" - these should NOT be extracted

21. PSYCHIATRY - CO-PAYMENT:
    - Look for: "Psychiatry Co-pay", "Mental Health Co-pay", "Psychiatric Co-pay", "Psychiatry Co-insurance", "Mental Health Co-insurance", "Psychiatric Cost Share", or percentage coverage statements like "X% covered" (where X% covered means (100-X)% co-payment)
    - Check: Co-payment for psychiatry/mental health services
    - IMPORTANT: If the TOB says "X% covered" (e.g., "100% covered", "80% covered"), this means the user pays (100-X)% as co-payment. Extract the USER'S co-payment percentage, not the coverage percentage. For example:
      * "100% covered" → Extract as "Nil" or "0%" (user pays nothing)
      * "80% covered" → Extract as "20%" or "20% co-payment" (user pays 20%)
      * "70% covered" → Extract as "30%" or "30% co-payment" (user pays 30%)
    - If multiple coverage percentages are shown, use the primary one or the one that appears first/main to calculate co-payment
    - If explicit co-payment is mentioned (e.g., "20% co-payment", "10% co-insurance"), extract that value directly

22. OPTICAL:
    - Look for: "Optical", "Vision Care", "Eye Care", "Optical Services", "Vision Services", "Eye Services", "Optical Benefits", "Vision Benefits", "Eye Care Benefits", "Optical Coverage", "Vision Coverage", "Vision", "Vision Section", "Vision Benefits Section", "Eye examination", "Eye Examination", "One eye examination"
    - CRITICAL: If "Optical" keyword is not found, also search for "Vision" section/keywords as they are related to optical benefits. "Vision" is often used interchangeably with "Optical" in TOB documents.
    - Check: Eye examination benefits specifically in both "Optical" and "Vision" sections
    - CRITICAL EXTRACTION: Extract the EXACT benefit for EYE EXAMINATION only. This field is specifically for eye examination, NOT for lenses or frames. For example:
      * If TOB shows: "One eye examination per year of insurance - Paid in full" → Extract as: "Paid in full" or "One eye examination per year of insurance - Paid in full"
      * If TOB shows: "Eye examination - Covered" → Extract as: "Covered"
      * If TOB shows: "Eye examination - AED 500 per year" → Extract as: "AED 500 per year of insurance"
      * DO NOT extract lens or frame limits here - those belong in Optical - Lenses and Optical - Frames & Contact Lenses
      * IMPORTANT: If the TOB shows separate values for eye examination vs lenses/frames, extract ONLY the eye examination value here
    - IMPORTANT: If Optical/Vision benefit is NOT found in the TOB document, return "Not Covered" (NOT null). Only return null if explicitly stated as "not covered" or "excluded" in the document.

23. OPTICAL - LENSES:
    - Look for: "Lenses", "Eyeglass Lenses", "Prescription Lenses", "Optical Lenses", "Vision Lenses", "Corrective Lenses", "Lens Coverage", "Lens Benefits", "Prescribed lenses", "Prescribed lenses to correct vision", "Expenses for Prescribed lenses", "Expenses for: Prescribed lenses"
    - CRITICAL: Also search in "Vision" section if "Optical" section is not found, as "Vision" is related to optical benefits
    - Check: Coverage for lenses specifically in both "Optical" and "Vision" sections
    - CRITICAL EXTRACTION: Extract the EXACT limit/amount for LENSES only. This field is specifically for lenses, NOT for eye examination. 
    - CRITICAL TABLE EXTRACTION: If you see a table with "Prescribed lenses to correct vision" or "Expenses for: Prescribed lenses" in one column and an amount (e.g., "AED 1,000") in the adjacent column, extract that amount. Even if the amount is highlighted, bolded, or in a colored background, STILL EXTRACT IT.
    - Examples:
      * If TOB shows in table: "Prescribed lenses to correct vision" (left column) and "AED 1,000 per Year of Insurance" (right column) → Extract as: "AED 1,000 per Year of Insurance"
      * If TOB shows: "Prescribed lenses to correct vision - AED 1,000 per year of insurance" → Extract as: "AED 1,000 per year of insurance"
      * If TOB shows: "Lenses - Covered up to AED 500" → Extract as: "AED 500 per year of insurance"
      * If TOB shows separate lens limit: "Prescribed lenses covered up to AED 300" → Extract as: "AED 300 per year of insurance"
      * If the TOB shows a single limit for both lenses and frames (e.g., "AED 1,000 per year" for both), extract that value
      * If no separate limit is mentioned for lenses but there's a general optical limit, use that general limit
      * DO NOT extract just "Covered" - extract the actual limit amount
      * IMPORTANT: If lenses have a different value than eye examination, extract the lenses value here
      * IMPORTANT: Extract amounts from tables even if they appear highlighted or formatted differently

24. OPTICAL - FRAMES & CONTACT LENSES:
    - Look for: "Frames", "Eyeglass Frames", "Contact Lenses", "Frames and Contact Lenses", "Eyewear", "Glasses Frames", "Contact Lens", "Frame Coverage", "Contact Lens Coverage", "Eyeglass frames", "Eyeglass frames (once per year of insurance)", "Expenses for Eyeglass frames", "Expenses for: Eyeglass frames"
    - CRITICAL: Also search in "Vision" section if "Optical" section is not found, as "Vision" is related to optical benefits
    - Check: Coverage for frames and contact lenses in both "Optical" and "Vision" sections
    - CRITICAL EXTRACTION: Extract the EXACT limit/amount for FRAMES & CONTACT LENSES only. This field is specifically for frames and contact lenses, NOT for eye examination.
    - CRITICAL TABLE EXTRACTION: If you see a table with "Eyeglass frames" or "Expenses for: Eyeglass frames" in one column and an amount (e.g., "AED 1,000") in the adjacent column, extract that amount. Even if the amount is highlighted, bolded, or in a colored background, STILL EXTRACT IT.
    - Examples:
      * If TOB shows in table: "Eyeglass frames (once per Year of Insurance)" (left column) and "AED 1,000 per Year of Insurance" (right column) → Extract as: "AED 1,000 per Year of Insurance"
      * If TOB shows: "Eyeglass frames (once per year of insurance) - AED 1,000 per year of insurance" → Extract as: "AED 1,000 per year of insurance"
      * If TOB shows: "Frames covered up to AED 300 per year" → Extract as: "AED 300 per year of insurance"
      * If the TOB shows a single limit for both lenses and frames (e.g., "AED 1,000 per year" for both), extract that value
      * If no separate limit is mentioned for frames but there's a general optical limit, use that general limit
      * DO NOT extract just "Covered" - extract the actual limit amount
      * IMPORTANT: If frames have a different value than eye examination, extract the frames value here
      * IMPORTANT: Extract amounts from tables even if they appear highlighted or formatted differently

25. OPTICAL - CO-PAYMENT:
    - Look for: "Optical Co-pay", "Vision Co-pay", "Eye Care Co-pay", "Optical Co-insurance", "Vision Co-insurance", "Optical Cost Share", "Co-insurance", "Coinsurance", "co-insurance of X% applies", "coinsurance of X% applies"
    - Check: Co-payment/co-insurance for optical services, lenses, and frames
    - CRITICAL: Extract co-insurance/co-payment EVEN IF the Optical benefit is "No benefit" or "Not Covered". If the TOB mentions co-insurance in the optical section (e.g., "Optical (co-insurance of 20% applies) - No benefit"), extract the co-insurance percentage (e.g., "20% co-insurance")
    - CRITICAL EXTRACTION: Extract the co-insurance percentage for lenses and frames. If you see "20% Co-insurance" or "20% Coinsurance" mentioned for lenses/frames, extract that value.
    - CRITICAL: If the TOB shows "Co-insurance: NIL" for eye examination but "20% Co-insurance" for lenses/frames, extract "20% Co-insurance" (NOT "NIL")
    - CRITICAL TABLE EXTRACTION: If you see a table with lenses/frames in one column and "20% Co-insurance" or similar in the adjacent column, extract that co-insurance value. Even if highlighted or formatted differently, STILL EXTRACT IT.
    - Examples:
      * If TOB shows in table: "AED 1,000 per Year of Insurance, 20% Co-insurance" for lenses/frames → Extract as: "20% Co-insurance"
      * If TOB shows: "Co-insurance: NIL" for eye examination but "20% Co-insurance" for lenses → Extract as: "20% Co-insurance"
      * If TOB shows: "Co-insurance: NIL" for all optical services → Extract as: "NIL"
      * IMPORTANT: Extract the co-insurance value for lenses/frames, not for eye examination
      * IMPORTANT: Extract co-insurance from tables even if highlighted or formatted differently

26. OUTPATIENT PHYSIOTHERAPY:
   - Look for: "Physiotherapy", "Physical Therapy", "Physiotherapy OP", "Outpatient Physiotherapy", "OP Physiotherapy", "Physical Therapy OP", "Outpatient Physical Therapy", "Physio OP", "Rehabilitation OP", "Physiotherapy Sessions", "Physical Therapy Sessions", "Outpatient Physiotherapy", "Physio, Chemo, and Radio Therapy"
   - CRITICAL: Also look for "Physiotherapy" listed under "Outpatient procedures" or "Outpatient Benefits" sections. It may appear as a sub-item like "Physiotherapy *1* prescribed by respective specialist doctor and administered by a qualified physiotherapist."
   - Check: Outpatient physiotherapy benefits, number of sessions, coverage limits
   - Extract: The EXACT limit and coverage details (e.g., "Covered up to a maximum of 15 sessions per year", "Covered"). If you see "Covered" (without additional details), extract as "Covered". DO NOT return null or "NIL" if "Covered" is found.

27. PRE-EXISTING AND CHRONIC CONDITIONS:
   - Look for: "Pre-existing conditions", "Pre-existing", "Chronic conditions", "Chronic", "Pre-existing and Chronic Conditions", "Pre-existing condition", "Chronic condition", "Pre-existing medical condition", "Chronic medical condition", "Pre-existing illness", "Chronic illness", "Pre-existing disease", "Chronic disease"
   - CRITICAL: This information can appear in MULTIPLE formats and locations. You MUST search thoroughly in ALL of the following:
     * TABLES: Check all benefit tables, coverage tables, and summary tables - this may appear as a row or column in a table
     * PARAGRAPHS: Search paragraphs below the main benefits table, in additional benefits sections, or in coverage descriptions
     * EXCLUSIONS SECTION: Check "What is not covered", "Exclusions", "Limitations" sections - if pre-existing conditions are NOT excluded, that means they ARE covered
     * ADDITIONAL BENEFITS: Look in "Additional benefits", "Additional coverage", "Special conditions" sections
     * COVERAGE DETAILS: Check detailed coverage sections, policy terms, and benefit descriptions
     * FOOTNOTES: Review footnotes and annotations that may reference pre-existing conditions
   - IMPORTANT SEARCH STRATEGY:
     * First, search in TABLES - many TOBs include this in the main benefits table
     * Then search in PARAGRAPH format - some TOBs have this in paragraph sections (like BUPA)
     * Also check EXCLUSIONS - if pre-existing conditions are NOT listed as excluded, extract that they ARE covered
     * Look for both positive statements (e.g., "covered", "included") and negative statements (e.g., "not excluded", "no exclusions for")
   - Extract: The EXACT description of coverage for pre-existing and chronic conditions, including any limits, conditions, or restrictions. DO NOT simplify or summarize - extract the EXACT text as it appears in the PDF. Examples:
     * If in table: Extract the exact text from the table cell (e.g., "Covered up to AED 50,000", "Covered after 12 months", "Covered with 20% co-insurance")
     * If in paragraph: Extract the complete paragraph or relevant sentences with ALL details (e.g., "Pre-existing conditions are covered after a waiting period of 12 months", "Covered up to the annual limit")
     * If explicitly stated as "Covered": Extract as "Covered" (only if the PDF explicitly says "Covered" without any conditions)
     * If there are specific limits, conditions, or restrictions: Extract ALL of them (e.g., "Covered up to AED 50,000 per year", "Covered after 12 months waiting period", "Covered with 20% co-insurance")
     * DO NOT simplify to just "Covered" if there are specific values, limits, or conditions mentioned
     * Common formats: "Any treatment for a pre-existing condition... is covered", "Pre-existing conditions are covered as part of normal benefits", "Covered up to the benefit limit", "Covered after 12 months", "Covered up to AED 50,000", etc.

SPECIAL EXTRACTION RULES FOR CIGNA FLEX PDF FORMAT:

CRITICAL: These rules take PRIORITY over general extraction guidelines when extracting from CIGNA Flex PDF format. Check for CIGNA Flex format patterns FIRST before applying general rules:

1. DEDUCTIBLE / EXCESS ON CONSULTATION (CIGNA Flex specific):
   - Look in the "Out-patient" section for "Out-patient consultations Covered, Co-pay: NIL"
   - When you find this pattern, extract ONLY "Covered" (not "Co-pay: NIL" or the full text)
   - The value should be: "Covered"

2. CO-PAYMENT ON OUT PATIENT (CIGNA Flex specific):
   - PRIORITY CHECK: First, check if this is CIGNA Flex format by looking for "X-rays, laboratory tests and pathology Covered, Co-pay: NIL" in the "Out-patient" section
   - If this pattern is found, extract ONLY "Covered" (not "100% covered", not "Co-pay: NIL", not the full text)
   - CRITICAL: For CIGNA Flex format, when you find "X-rays, laboratory tests and pathology Covered, Co-pay: NIL", this OVERRIDES the general rule to extract "100% covered"
   - The value should be: "Covered"
   - Only if this CIGNA Flex pattern is NOT found, then apply the general extraction guidelines

3. CO-PAYMENT ON PHARMACY (CIGNA Flex specific):
   - When the benefit pointer name already contains "Co-Payment" (e.g., "Co-Payment on Pharmacy"), and you find "Co-pay: NIL" in the text:
   - Extract ONLY "NIL" (remove the "Co-pay:" prefix)
   - The value should be: "NIL" (NOT "Co-pay: NIL")

4. PHARMACEUTICALS/DRUGS SUBLIMIT (CIGNA Flex specific):
   - Look in the "Out-patient" section for "Prescribed medicines, drugs and dressings Covered, Co-pay: NIL"
   - When you find this pattern, extract ONLY "Covered" (not "Co-pay: NIL" or the full text)
   - The value should be: "Covered"

5. HEALTH CHECK (CIGNA Flex specific):
   - Look in the "Wellbeing benefits" section (or similar section title)
   - Search for "Routine adult physical examinations" or similar text
   - Extract the amount and period: "US$ 450 per year of insurance" (or similar format with currency and period)
   - DO NOT include "Co-pay: NIL" in this field - that belongs in "Health Check - Co-Payment"
   - The value should be: "US$ 450 per year of insurance" (or the exact amount and period found)

6. HEALTH CHECK - CO-PAYMENT (CIGNA Flex specific):
   - In the same "Wellbeing benefits" section where you found "Routine adult physical examinations US$ 450 per year of insurance Co-pay: NIL"
   - Extract ONLY "NIL" from "Co-pay: NIL"
   - The value should be: "NIL"

7. PSYCHIATRY (CIGNA Flex specific):
   - Look in the "Out-patient healthcare benefits" section for "Psychiatric care"
   - CRITICAL: Search for the PRIMARY psychiatric care benefit amount, which should be "US $ 5,000 per year of insurance"
   - If you find multiple psychiatry-related amounts (e.g., "$ 1,000 Max 30 days" and "US $ 5,000 per year"), prioritize the larger annual amount "US $ 5,000 per year of insurance"
   - Extract the amount and period: "US $ 5,000 per year of insurance" (or similar format with currency and period)
   - DO NOT include "Co-pay: NIL" in this field - that belongs in "Psychiatry - Co-Payment"
   - DO NOT extract session-based limits (e.g., "$ 1,000 Max 30 days") - extract the annual limit instead
   - The value should be: "US $ 5,000 per year of insurance" (or the exact annual amount and period found)

8. PSYCHIATRY - CO-PAYMENT (CIGNA Flex specific):
   - In the same "Out-patient healthcare benefits" section where you found "Psychiatric care US $ 5,000 per year of insurance Co-pay: NIL"
   - Extract ONLY "NIL" from "Co-pay: NIL"
   - The value should be: "NIL"

9. PRE-EXISTING AND CHRONIC CONDITIONS (CIGNA Flex specific):
   - If you cannot find explicit information about pre-existing and chronic conditions coverage in the document:
   - Return null (do not extract "Covered" unless explicitly stated)
   - Only extract if there is clear mention in the document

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
    "optical": "value or \"Not Covered\" (use \"Not Covered\" if not found in TOB, not null)",
    "optical_lenses": "value or null",
    "optical_frames_contact_lenses": "value or null",
    "optical_co_payment": "value or null",
    "outpatient_physiotherapy": "value or null",
    "pre_existing_and_chronic_conditions": "value or null"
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
- Health Check: "Covered up to AED 1,000 with 10% Co-pay" (NOT just "Covered")
- Optical: "AED 500 per year of insurance" (NOT just "Covered")
- Optical - Lenses: "AED 500 per year of insurance" (SAME value as Optical when only one limit is mentioned)
- Optical - Frames & Contact Lenses: "AED 500 per year of insurance" (SAME value as Optical when only one limit is mentioned)
- Note: When TOB shows a single limit like "AED 500 per year of insurance" for optical benefits, use that SAME value for all three Optical fields"""
        
        return prompt
    
    def _estimate_tokens(self, text: str) -> int:
        """
        Estimate token count for text
        Rough approximation: 1 token ≈ 4 characters for English text
        """
        return len(text) // 4
    
    def _call_openai_llm(self, prompt: str) -> Dict[str, Any]:
        """Call OpenAI LLM for extraction"""
        try:
            client = self._get_openai_client()
            # Use model with large context window (gpt-4o or gpt-4-turbo have 128k tokens)
            model = getattr(settings, 'OPENAI_MODEL', 'gpt-4o')
            
            # Estimate tokens and truncate if needed (reserve 5k tokens for response and overhead)
            estimated_tokens = self._estimate_tokens(prompt)
            max_context_tokens = 128000
            max_prompt_tokens = max_context_tokens - 5000  # Reserve space for response
            
            if estimated_tokens > max_prompt_tokens:
                # Truncate prompt if still too long (shouldn't happen with our truncation, but safety check)
                chars_to_keep = max_prompt_tokens * 4
                prompt = prompt[:chars_to_keep] + "\n\n[Text truncated due to length - focusing on key sections]"
                print(f"WARNING: Prompt was still too long ({estimated_tokens} tokens), truncated to ~{max_prompt_tokens} tokens")
            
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
            return result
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
            
            return result
        except Exception as e:
            raise ValueError(f"Anthropic API call failed: {str(e)}")
    
    def _call_gemini_llm(self, prompt: str) -> Dict[str, Any]:
        """Call Google Gemini for extraction (fallback or primary)."""
        from app.services.llm_fallback import gemini_generate_json

        estimated_tokens = self._estimate_tokens(prompt)
        max_context_tokens = 1000000
        max_prompt_tokens = max_context_tokens - 8000
        if estimated_tokens > max_prompt_tokens:
            chars_to_keep = max_prompt_tokens * 4
            prompt = prompt[:chars_to_keep] + "\n\n[Text truncated due to length - focusing on key sections]"
            print(f"WARNING: Prompt was still too long ({estimated_tokens} tokens), truncated for Gemini")

        try:
            return gemini_generate_json(
                user_prompt=prompt,
                system_instruction=(
                    "You are an expert at extracting structured information from insurance documents. "
                    "Always return valid JSON with exact values and details."
                ),
                temperature=0.1,
                max_output_tokens=3000,
                response_mime_json=True,
            )
        except Exception as e:
            raise ValueError(f"Gemini API call failed: {str(e)}")
    
    def _prioritize_currency_value(self, text: str) -> str:
        """
        Extract and prioritize currency values from text
        Priority: AED > USD > Any other currency
        Preserves ALL other text - only removes non-priority currency values and their amounts
        
        Args:
            text: Text containing currency values (e.g., "20% Co-insurance up to USD 50 (AED 50) for consultations")
            
        Returns:
            Text with non-priority currencies removed, preserving all other information
        """
        if not text or not isinstance(text, str):
            return text
        
        # Currency codes in priority order
        currency_priority = ['AED', 'USD']
        
        # Pattern to match currency codes and amounts
        # Matches: "AED 3,672,500", "USD 1,000,000", "GBP 750,000", etc.
        currency_pattern = r'\b([A-Z]{3})\s*([\d,]+(?:\.\d+)?)'
        
        # Find all currency matches with their positions
        matches = []
        for match in re.finditer(currency_pattern, text):
            currency_code = match.group(1)
            amount = match.group(2)
            matches.append((currency_code, amount, match.start(), match.end()))
        
        if not matches:
            # No currency found, return original text
            return text
        
        # Find the highest priority currency
        selected_currency = None
        selected_index = len(currency_priority)  # Default to lowest priority
        
        for currency_code, amount, start_pos, end_pos in matches:
            # Check if this currency is in our priority list
            if currency_code in currency_priority:
                priority_index = currency_priority.index(currency_code)
                if priority_index < selected_index:
                    selected_index = priority_index
                    selected_currency = currency_code
            elif selected_index == len(currency_priority):
                # No priority currency found yet, use this one
                selected_currency = currency_code
        
        if not selected_currency:
            # No valid currency found, return original text
            return text
        
        # Build result by removing non-priority currencies while preserving everything else
        result_parts = []
        last_end = 0
        
        for i, (currency_code, amount, start_pos, end_pos) in enumerate(matches):
            # Add text before this currency match
            if start_pos > last_end:
                before_text = text[last_end:start_pos]
                result_parts.append(before_text)
            
            # Only keep the selected priority currency
            if currency_code == selected_currency:
                result_parts.append(text[start_pos:end_pos])
            # Skip non-priority currencies (don't add them to result)
            
            last_end = end_pos
        
        # Add remaining text after last currency
        if last_end < len(text):
            result_parts.append(text[last_end:])
        
        # Combine parts
        result = ''.join(result_parts)
        
        # Clean up artifacts from removed currencies:
        # Remove empty parentheses: "()" or "( )" or "(, )"
        result = re.sub(r'\(\s*[,;:\s]*\)', '', result)
        
        # Remove commas/spaces that are now standalone after currency removal
        # Pattern: ", " or ", " followed by nothing or punctuation
        result = re.sub(r',\s*,', ',', result)  # ", ," -> ","
        result = re.sub(r'\(\s*,', '(', result)  # "(, " -> "("
        result = re.sub(r',\s*\)', ')', result)  # ", )" -> ")"
        
        # Remove commas that are now at start/end of text segments
        # But be careful - don't remove commas that are part of normal text
        # Only remove if they're clearly artifacts (e.g., ", " at start, or " ," before punctuation)
        result = re.sub(r'^,\s+', '', result)  # Remove leading comma
        result = re.sub(r',\s*$', '', result)  # Remove trailing comma
        result = re.sub(r'\s+,\s*', ' ', result)  # Remove space-comma-space (artifact)
        result = re.sub(r',\s+([,;:])', r'\1', result)  # Remove comma before punctuation
        
        # Clean up multiple spaces
        result = re.sub(r'\s+', ' ', result)
        
        # Clean up punctuation spacing
        result = re.sub(r'\s*:\s*', ': ', result)  # " : " -> ": "
        result = re.sub(r'\s*;\s*', '; ', result)  # " ; " -> "; "
        
        # Final cleanup: remove any remaining standalone commas or spaces
        result = re.sub(r'^\s*,\s*|\s*,\s*$', '', result)  # Remove leading/trailing comma+space
        
        return result.strip()
    
    def _simplify_pre_existing_conditions(self, text: Optional[str]) -> Optional[str]:
        """
        Simplify pre-existing and chronic conditions text to a short summary.
        
        Args:
            text: Full text describing pre-existing conditions coverage
            
        Returns:
            Simplified text: "Covered", "Fully Covered", "Not Covered", or original text if unclear
        """
        if not text or not isinstance(text, str):
            return text
        
        text_lower = text.lower().strip()
        
        # Check for explicit exclusions
        exclusion_keywords = [
            "not covered",
            "excluded",
            "not included",
            "not eligible",
            "exclusion",
            "does not cover",
            "will not cover",
            "no coverage",
            "not eligible for coverage"
        ]
        
        for keyword in exclusion_keywords:
            if keyword in text_lower:
                return "Not Covered"
        
        # Check for coverage indicators
        coverage_keywords = [
            "covered",
            "included",
            "eligible",
            "part of normal benefits",
            "same as any general condition",
            "same as any general sickness",
            "covered as part of",
            "will be covered",
            "is covered",
            "are covered",
            "subject to",
            "up to the benefit limit",
            "within the benefit limit"
        ]
        
        # Check if text indicates coverage
        has_coverage_indicator = any(keyword in text_lower for keyword in coverage_keywords)
        
        if has_coverage_indicator:
            # Check for "fully covered" or similar phrases indicating full coverage
            full_coverage_keywords = [
                "fully covered",
                "covered in full",
                "paid in full",
                "no restrictions",
                "no limitations",
                "same as any general",
                "part of normal benefits",
                "covered as part of normal benefits"
            ]
            
            if any(keyword in text_lower for keyword in full_coverage_keywords):
                return "Fully Covered"
            else:
                return "Covered"
        
        # If unclear, return original text (or default to "Covered" if text exists)
        # Default to "Covered" if text exists but doesn't match exclusion patterns
        if text.strip():
            return "Covered"
        
        return text
    
    def _convert_to_string(self, value: Any) -> Optional[str]:
        """
        Convert value to string format, handling dictionaries and lists
        Preserves all currencies as they appear in the PDF (no prioritization)
        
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
            result = "; ".join(parts)
            # Return as-is, preserving all currencies
            return result
        
        if isinstance(value, list):
            # Convert list to comma-separated string
            result = ", ".join(str(item) for item in value)
            # Return as-is, preserving all currencies
            return result
        
        if isinstance(value, (int, float)):
            return str(value)
        
        if isinstance(value, str):
            # Return as-is, preserving all currencies
            return value
        
        # Fallback: convert to string
        result = str(value)
        return result
    @staticmethod
    def _looks_like_claim_handler(value: Optional[str]) -> bool:
        """Detect claim-handler / TPA values that should not populate the Network benefit."""
        if not value or not isinstance(value, str):
            return False

        normalized = value.upper().strip()
        claim_handler_tokens = ["MEDNET", "NAS", "NEURON", "MAXNET", "NEXTCARE"]
        tier_tokens = [
            "GOLD", "SILVER", "GREEN", "EMERALD", "PLATINUM", "BRONZE",
            "AMBER", "PEARL", "DIAMOND", "RUBY", "CN", "GN", "RN", "SRN",
            "N1", "N2", "N3", "N4"
        ]

        has_claim_handler = any(token in normalized for token in claim_handler_tokens)
        has_tier = any(re.search(rf"\b{re.escape(token)}\b", normalized) for token in tier_tokens)
        return has_claim_handler and not has_tier

    @staticmethod
    def _clean_extracted_network_value(value: Optional[str]) -> Optional[str]:
        """Clean OCR/table artifacts from extracted network-related values."""
        if not value or not isinstance(value, str):
            return None

        cleaned = re.sub(r"\s+", " ", value).strip(" |:*-\t\r\n")
        if not cleaned:
            return None

        if "|" in cleaned:
            cleaned = cleaned.split("|", 1)[0].strip()

        return cleaned or None

    def _extract_labeled_value(self, text: str, label_patterns: List[str]) -> Optional[str]:
        """Extract the value adjacent to a label from OCR/table text."""
        if not text:
            return None

        normalized_text = text.replace("\r", "\n")

        for pattern in label_patterns:
            table_match = re.search(
                rf"{pattern}[^\n|]*\|\s*([^\n|]+)",
                normalized_text,
                re.IGNORECASE,
            )
            if table_match:
                value = self._clean_extracted_network_value(table_match.group(1))
                if value:
                    return value

            inline_match = re.search(
                rf"{pattern}\s*[:\-]?\s*([^\n]+)",
                normalized_text,
                re.IGNORECASE,
            )
            if inline_match:
                value = self._clean_extracted_network_value(inline_match.group(1))
                if value:
                    return value

        lines = [re.sub(r"\s+", " ", line).strip() for line in normalized_text.split("\n") if line.strip()]
        for idx, line in enumerate(lines[:-1]):
            for pattern in label_patterns:
                if re.fullmatch(rf"{pattern}\s*[:\-*]?", line, re.IGNORECASE):
                    value = self._clean_extracted_network_value(lines[idx + 1])
                    if value:
                        return value

        return None

    def _extract_network_values_from_text(self, text: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
        """Infer TPA and local network tier directly from PDF text/table output."""
        if not text:
            return None, None

        tpa_patterns = [
            r"third\s+party\s+administrator",
            r"claims?\s+administrator",
            r"\btpa\b",
        ]
        local_network_patterns = [
            r"network\s+applicable\*?",
            r"local\s+network",
            r"network\s+tier",
            r"network\s+plan",
            r"provider\s+network",
        ]

        tpa_value = self._extract_labeled_value(text, tpa_patterns)
        local_network_value = self._extract_labeled_value(text, local_network_patterns)
        return tpa_value, local_network_value
    
    def _normalize_result(self, result: Dict[str, Any], insurer: Optional[str] = None, pdf_text: Optional[str] = None, is_gig: bool = False) -> Dict[str, Any]:
        """
        Normalize LLM result to ensure all pointers are present
        
        Args:
            result: Raw result from LLM
            insurer: Optional insurer name (e.g., "BUPA") - used for BUPA-specific processing
            pdf_text: Optional PDF text for BUPA detection if insurer not provided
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
            "outpatient_physiotherapy": self._convert_to_string(result.get("outpatient_physiotherapy")),
            "pre_existing_and_chronic_conditions": self._convert_to_string(result.get("pre_existing_and_chronic_conditions"))
        }
        inferred_tpa, inferred_local_network = self._extract_network_values_from_text(pdf_text)
        if inferred_local_network and not normalized["local_network"]:
            normalized["local_network"] = inferred_local_network
            print(f"DEBUG: Inferred local network from PDF text: '{inferred_local_network}'")

        if normalized["local_network"] and (
            not normalized["network"] or self._looks_like_claim_handler(normalized["network"])
        ):
            if normalized["network"] and inferred_tpa:
                print(
                    f"DEBUG: Replacing Network '{normalized['network']}' "
                    f"(TPA '{inferred_tpa}') with local network '{normalized['local_network']}'"
                )
            normalized["network"] = normalized["local_network"]
        
        # Keep pre-existing and chronic conditions text as-is (exact value from PDF)
        # Do NOT simplify - return the exact value from the PDF
        # The LLM should extract the exact text/value, not simplified versions
        
        # POST-PROCESSING: Calculate Co-Payment on Pharmacy from Pharmaceuticals coverage percentage
        # If Pharmaceuticals has coverage percentage (e.g., "90% covered") or a 100%-coverage status,
        # calculate co-payment as the remaining percentage. Phrases like "Covered in full",
        # "Full Refund at Network Hospitals (Fully covered)", or "Fully covered" all mean 100% covered → Nil co-pay.
        pharmaceuticals = normalized.get("pharmaceuticals_drugs_sublimit")
        if pharmaceuticals and isinstance(pharmaceuticals, str):
            pharmaceuticals_lower = pharmaceuticals.lower().strip()
            calculated_co_pay = None
            coverage_pct = None
            
            # Treat generic 100%-coverage phrases as 100% covered
            if (
                pharmaceuticals_lower == "covered"
                or pharmaceuticals_lower == "covered in full"
                or "full refund" in pharmaceuticals_lower
                or "fully covered" in pharmaceuticals_lower
            ):
                calculated_co_pay = "Nil"
                coverage_pct = 100
                print(f"DEBUG: Pharmaceuticals status is '{pharmaceuticals}' (100% covered) → Co-Payment on Pharmacy = 'Nil'")
            # Check if Pharmaceuticals contains coverage percentage
            else:
                coverage_match = re.search(r'(\d+)%\s*covered', pharmaceuticals, re.IGNORECASE)
                if coverage_match:
                    coverage_pct = int(coverage_match.group(1))
                    co_payment_pct = 100 - coverage_pct
                    if co_payment_pct == 0:
                        calculated_co_pay = "Nil"
                    else:
                        calculated_co_pay = f"{co_payment_pct}%"
                    print(f"DEBUG: Calculated Co-Payment on Pharmacy from Pharmaceuticals coverage: {coverage_pct}% covered → {calculated_co_pay} co-payment")
            
            if calculated_co_pay:
                # Always calculate and set Co-Payment on Pharmacy from Pharmaceuticals coverage percentage
                # This is a derived field based on Pharmaceuticals coverage
                current_pharmacy_co_pay = normalized.get("co_payment_on_pharmacy")
                # If not already set or if it's a provider-specific condition (e.g., "10% coinsurance applicable in Cleveland Clinic...")
                # Replace it with the calculated value from Pharmaceuticals
                if not current_pharmacy_co_pay or current_pharmacy_co_pay in [None, "null", "", "None"]:
                    normalized["co_payment_on_pharmacy"] = calculated_co_pay
                    if coverage_pct:
                        print(f"DEBUG: Set Co-Payment on Pharmacy from Pharmaceuticals coverage: {coverage_pct}% covered → {calculated_co_pay} co-payment")
                elif "coinsurance applicable" in current_pharmacy_co_pay.lower() or "for other providers" in current_pharmacy_co_pay.lower():
                    # If it contains provider-specific conditions, replace with calculated value
                    normalized["co_payment_on_pharmacy"] = calculated_co_pay
                    if coverage_pct:
                        print(f"DEBUG: Replaced provider-specific Co-Payment on Pharmacy with calculated value from Pharmaceuticals: {coverage_pct}% covered → {calculated_co_pay} co-payment")

        # POST-PROCESSING: Derive Pharmaceuticals coverage from explicit pharmacy co-pay (reverse inference)
        # Some TOBs state Medications with an explicit co-pay (e.g., "20% Copay") without separately stating a % covered.
        # If we have an explicit pharmacy co-pay percentage and pharmaceuticals is a generic "Covered in full" style string,
        # correct pharmaceuticals to the remaining coverage percentage (e.g., 20% copay → 80% covered).
        current_pharmacy_co_pay = normalized.get("co_payment_on_pharmacy")
        pharmaceuticals = normalized.get("pharmaceuticals_drugs_sublimit")
        if (
            isinstance(current_pharmacy_co_pay, str)
            and isinstance(pharmaceuticals, str)
            and current_pharmacy_co_pay.strip()
            and pharmaceuticals.strip()
        ):
            copay_match = re.search(r'(\d{1,3})\s*%\s*(?:co-?\s*pay|copay|co-?\s*payment|coinsurance|co-?\s*insurance)?', current_pharmacy_co_pay, re.IGNORECASE)
            if copay_match:
                copay_pct = int(copay_match.group(1))
                if 0 <= copay_pct <= 100:
                    pharm_lower = pharmaceuticals.lower().strip()
                    is_generic_full_coverage = (
                        pharm_lower in ["covered", "covered in full", "100% covered"]
                        or "full refund" in pharm_lower
                        or "fully covered" in pharm_lower
                    )
                    if is_generic_full_coverage and copay_pct > 0:
                        derived_cov = 100 - copay_pct
                        normalized["pharmaceuticals_drugs_sublimit"] = f"{derived_cov}% covered"
                        print(
                            f"DEBUG: Derived Pharmaceuticals coverage from pharmacy co-pay: {copay_pct}% copay → {derived_cov}% covered (was '{pharmaceuticals}')"
                        )
        
        # POST-PROCESSING: Clean up Deductible/Excess on Consultation
        # BUPA TOBs: Extract CO-INSURANCE DETAILS (e.g., "20% co-insurance up to AED 50")
        # Non-BUPA TOBs: Extract COVERAGE PERCENTAGE (e.g., "80% covered")
        deductible_excess = normalized.get("deductible_excess_on_consultation")
        if deductible_excess and isinstance(deductible_excess, str):
            # Normalize insurer name for BUPA detection (handle variations like "Bupa", "BUPA", "Bupa Health", etc.)
            insurer_upper = insurer.upper().strip() if insurer else ""
            is_bupa = insurer_upper == "BUPA" or insurer_upper.startswith("BUPA") or "BUPA" in insurer_upper
            
            # Debug logging
            print(f"DEBUG: [Deductible/Excess Post-Processing] Insurer parameter: '{insurer}' (normalized: '{insurer_upper}'), is_bupa: {is_bupa}")
            print(f"DEBUG: [Deductible/Excess Post-Processing] Input value: '{deductible_excess}'")
            
            deductible_lower = deductible_excess.lower()
            
            if is_bupa:
                # BUPA: Extract co-insurance details from "X% paid (Y% co-insurance...)" pattern
                # Pattern: "80% paid (20% co-insurance up to AED 50)" -> Extract "20% co-insurance up to AED 50"
                co_insurance_pattern = re.search(r'(\d+)%\s*paid\s*\(([^)]*co-?insurance[^)]*)\)', deductible_excess, re.IGNORECASE)
                if co_insurance_pattern:
                    co_insurance_text = co_insurance_pattern.group(2).strip()
                    normalized["deductible_excess_on_consultation"] = co_insurance_text
                    print(f"DEBUG: [BUPA] Extracted co-insurance details from 'X% paid' pattern: '{deductible_excess}' → '{co_insurance_text}'")
                elif "paid in full" in deductible_lower or deductible_lower == "covered" or deductible_lower == "100% covered":
                    # If "Paid in full" or "Covered" or "100% covered", no co-insurance - extract as "Nil"
                    normalized["deductible_excess_on_consultation"] = "Nil"
                    print(f"DEBUG: [BUPA] No co-insurance found (Paid in full/Covered): '{deductible_excess}' → 'Nil'")
                elif "co-insurance" in deductible_lower or "coinsurance" in deductible_lower:
                    # Already contains co-insurance details, keep as-is
                    print(f"DEBUG: [BUPA] Co-insurance details already present: '{deductible_excess}'")
                else:
                    # Fallback: If LLM extracted "X% covered" instead of co-insurance, try to convert it
                    # Check if it's a coverage percentage pattern like "80% covered"
                    coverage_pct_match = re.search(r'(\d+)%\s*covered', deductible_excess, re.IGNORECASE)
                    if coverage_pct_match:
                        coverage_pct = int(coverage_pct_match.group(1))
                        if coverage_pct < 100:
                            # Convert coverage percentage to co-insurance percentage
                            co_insurance_pct = 100 - coverage_pct
                            normalized["deductible_excess_on_consultation"] = f"{co_insurance_pct}% co-insurance"
                            print(f"DEBUG: [BUPA] Converted coverage percentage to co-insurance: '{deductible_excess}' ({coverage_pct}% covered) → '{normalized['deductible_excess_on_consultation']}' ({co_insurance_pct}% co-insurance)")
                        else:
                            normalized["deductible_excess_on_consultation"] = "Nil"
                            print(f"DEBUG: [BUPA] 100% covered, no co-insurance: '{deductible_excess}' → 'Nil'")
                    else:
                        print(f"DEBUG: [BUPA] No co-insurance pattern found in: '{deductible_excess}'")
            else:
                # Non-BUPA: Extract deductible/copay amount if present, otherwise extract coverage percentage
                # Pattern 1: Check if it contains deductible amounts (e.g., "AED 50", "AED 50 deductible") - PRIORITY
                deductible_match = re.search(r'(?:deductible|excess)\s*(?:of\s*)?(AED\s*\d+)|(AED\s*\d+)\s*(?:deductible|excess)', deductible_excess, re.IGNORECASE)
                if deductible_match:
                    # Extract the AED amount
                    deductible_amount = deductible_match.group(1) or deductible_match.group(2)
                    if deductible_amount:
                        normalized["deductible_excess_on_consultation"] = deductible_amount.strip()
                        print(f"DEBUG: Extracted deductible amount: '{deductible_excess}' → '{normalized['deductible_excess_on_consultation']}'")
                # Pattern 1b: Check for copay patterns (e.g., "20% copay subject to a maximum of AED 50")
                elif re.search(r'\d+%\s*copay|copay.*?AED\s*\d+|maximum.*?AED\s*\d+|subject\s+to.*?AED\s*\d+', deductible_excess, re.IGNORECASE):
                    # Extract the complete copay/deductible text (e.g., "20% copay subject to a maximum of AED 50 per claim")
                    # This is valid deductible/excess information, so keep it as-is
                    normalized["deductible_excess_on_consultation"] = deductible_excess.strip()
                    print(f"DEBUG: Extracted copay/deductible pattern: '{deductible_excess}' → '{normalized['deductible_excess_on_consultation']}'")
                # Pattern 2: "X% paid (Y% co-insurance...)" -> Extract "X% covered"
                elif re.search(r'(\d+)%\s*paid\s*\([^)]*co-?insurance', deductible_excess, re.IGNORECASE):
                    paid_pattern = re.search(r'(\d+)%\s*paid\s*\([^)]*co-?insurance', deductible_excess, re.IGNORECASE)
                    if paid_pattern:
                        coverage_pct = paid_pattern.group(1)
                        normalized["deductible_excess_on_consultation"] = f"{coverage_pct}% covered"
                        print(f"DEBUG: Extracted coverage percentage from 'X% paid' pattern: '{deductible_excess}' → '{normalized['deductible_excess_on_consultation']}'")
                # Pattern 3: Check if it contains deductible amounts (e.g., "AED 50", "AED 50 deductible", "maximum of AED 50")
                elif re.search(r'AED\s*\d+|deductible\s*of\s*AED\s*\d+|maximum\s+(?:of\s+)?AED\s*\d+|subject\s+to\s+(?:a\s+)?maximum\s+(?:of\s+)?AED\s*\d+', deductible_excess, re.IGNORECASE):
                    # Check if it also contains coverage percentage
                    coverage_match = re.search(r'(\d+)%\s*covered|within\s+.*?(\d+)%\s*covered|outside\s+.*?(\d+)%\s*covered', deductible_excess, re.IGNORECASE)
                    if coverage_match:
                        # Extract only the coverage percentage part
                        # Try to extract coverage percentages with locations
                        location_coverage = re.findall(r'(within|outside)\s+([^-]+?)\s*-\s*(\d+)%\s*covered', deductible_excess, re.IGNORECASE)
                        if location_coverage:
                            # Reconstruct coverage percentage string with locations
                            coverage_parts = []
                            for loc_type, location, pct in location_coverage:
                                coverage_parts.append(f"{loc_type.capitalize()} {location.strip()} - {pct}% covered")
                            normalized["deductible_excess_on_consultation"] = ", ".join(coverage_parts)
                            print(f"DEBUG: Extracted coverage percentage from Deductible/Excess on Consultation: {normalized['deductible_excess_on_consultation']}")
                        else:
                            # Extract simple coverage percentage
                            simple_coverage = re.search(r'(\d+)%\s*covered', deductible_excess, re.IGNORECASE)
                            if simple_coverage:
                                normalized["deductible_excess_on_consultation"] = f"{simple_coverage.group(1)}% covered"
                                print(f"DEBUG: Extracted coverage percentage from Deductible/Excess on Consultation: {normalized['deductible_excess_on_consultation']}")
                    else:
                        # Contains deductible/copay but no coverage percentage - extract the deductible/copay amount as-is
                        # This is valid deductible/excess information, so keep it
                        normalized["deductible_excess_on_consultation"] = deductible_excess.strip()
                        print(f"DEBUG: Extracted deductible/copay amount (no coverage percentage found): '{deductible_excess}' → '{normalized['deductible_excess_on_consultation']}'")
                # Pattern 4: If it contains co-insurance text but no "X% paid" pattern, try to extract coverage percentage
                elif "co-insurance" in deductible_lower or "coinsurance" in deductible_lower:
                    # Try to find "X% paid" or "X% covered" in the text
                    paid_match = re.search(r'(\d+)%\s*paid', deductible_excess, re.IGNORECASE)
                    if paid_match:
                        coverage_pct = paid_match.group(1)
                        normalized["deductible_excess_on_consultation"] = f"{coverage_pct}% covered"
                        print(f"DEBUG: Extracted coverage percentage from co-insurance text: '{deductible_excess}' → '{normalized['deductible_excess_on_consultation']}'")
                    else:
                        # If co-insurance text contains deductible amounts, extract those
                        co_insurance_with_amount = re.search(r'(\d+%\s*(?:co-?insurance|coinsurance).*?(?:up\s+to|maximum|subject\s+to).*?AED\s*\d+|\d+%\s*(?:co-?insurance|coinsurance).*?AED\s*\d+)', deductible_excess, re.IGNORECASE)
                        if co_insurance_with_amount:
                            normalized["deductible_excess_on_consultation"] = co_insurance_with_amount.group(0).strip()
                            print(f"DEBUG: Extracted co-insurance with amount: '{deductible_excess}' → '{normalized['deductible_excess_on_consultation']}'")
                        else:
                            # Keep the co-insurance text as-is if it's the only information available
                            normalized["deductible_excess_on_consultation"] = deductible_excess.strip()
                            print(f"DEBUG: Keeping co-insurance text as-is: '{deductible_excess}' → '{normalized['deductible_excess_on_consultation']}'")
        
        # POST-PROCESSING: Co-Payment on Out Patient - This is an EXCEPTIONAL pointer
        # We extract from the X-ray/MRI/CT-scan/diagnostic row (e.g. "Covered up to the AML")
        # Preserve "Covered up to the AML" and similar exact PDF wording - do not overwrite
        co_payment_out_patient = normalized.get("co_payment_on_out_patient")
        if co_payment_out_patient and isinstance(co_payment_out_patient, str):
            co_payment_lower = co_payment_out_patient.lower().strip()
            # Preserve exact PDF wording for diagnostic coverage (e.g. QIC "Covered up to the AML")
            if "covered up to the aml" in co_payment_lower or "covered up to aml" in co_payment_lower:
                # Keep as-is (e.g. "Covered up to the AML")
                pass
            # Normalize only simple single-word coverage statements to "100% covered"
            elif co_payment_lower in ["paid in full", "covered"]:
                normalized["co_payment_on_out_patient"] = "100% covered"
                print(f"DEBUG: Normalized Co-Payment on Out Patient: '{co_payment_out_patient}' → '100% covered'")
            # If it contains co-insurance text or consultation-related text, this might be wrong
            # BUT: For GIG PDFs, preserve the extracted value as it might be correct
            # Only override for non-GIG PDFs where we know this is likely wrong (e.g., BUPA)
            elif ("coinsurance" in co_payment_lower or "co-insurance" in co_payment_lower) and not is_gig:
                # This might be the co-insurance text from consultations, not the diagnostics coverage
                # Only correct for non-GIG PDFs (e.g., BUPA) where this is known to be wrong
                if "consultation" in co_payment_lower or "consultants" in co_payment_lower or "for consultations only" in co_payment_lower:
                    print(f"WARNING: Co-Payment on Out Patient contains consultation-specific co-insurance text: {co_payment_out_patient}")
                    print(f"WARNING: This appears to be from consultations section, not diagnostics. Correcting to '100% covered'.")
                    normalized["co_payment_on_out_patient"] = "100% covered"
                    print(f"DEBUG: Corrected Co-Payment on Out Patient: '{co_payment_out_patient}' → '100% covered'")
                else:
                    # Contains co-insurance but not consultation-specific - might be valid for diagnostics
                    # For GIG PDFs, preserve it; for others, log warning but don't override
                    print(f"INFO: Co-Payment on Out Patient contains co-insurance text: {co_payment_out_patient}")
                    print(f"INFO: Preserving extracted value (may be valid co-insurance for diagnostics)")
            elif ("consultation" in co_payment_lower or "consultants" in co_payment_lower or "for consultations only" in co_payment_lower) and not is_gig:
                # Consultation-specific text in non-GIG PDFs - likely wrong
                print(f"WARNING: Co-Payment on Out Patient contains consultation-specific text: {co_payment_out_patient}")
                print(f"WARNING: Correcting to '100% covered' based on diagnostics section.")
                normalized["co_payment_on_out_patient"] = "100% covered"
                print(f"DEBUG: Corrected Co-Payment on Out Patient: '{co_payment_out_patient}' → '100% covered'")
            # Otherwise, keep the value as extracted (should be coverage percentage like "100% covered")
        
        # Normalize Co-Payment on Pharmacy: "Paid in full", "Covered", "Covered in full",
        # "Full Refund at Network Hospitals (Fully covered)", "Fully covered", "100% covered",
        # "Nil", "NIL" should all be converted to "Nil"
        # Also check if the value was incorrectly inferred from general rules
        if normalized.get("co_payment_on_pharmacy"):
            pharmacy_co_pay = normalized["co_payment_on_pharmacy"]
            if isinstance(pharmacy_co_pay, str):
                pharmacy_co_pay_lower = pharmacy_co_pay.lower().strip()
                # If it says "Paid in full", "Covered", "Covered in full", "Full Refund", "Fully covered",
                # "100% covered", or "Nil", it means no co-payment
                if (
                    pharmacy_co_pay_lower in [
                        "paid in full",
                        "covered",
                        "covered in full",
                        "100% covered",
                        "nil",
                        "nil co-insurance",
                        "nil co-pay",
                        "nil co-payment",
                        "no co-payment",
                        "no co-pay",
                    ]
                    or "full refund" in pharmacy_co_pay_lower
                    or "fully covered" in pharmacy_co_pay_lower
                ):
                    normalized["co_payment_on_pharmacy"] = "Nil"
                    print(f"DEBUG: Normalized Co-Payment on Pharmacy: '{pharmacy_co_pay}' → 'Nil' (no co-payment when 100% covered)")
                # Check if the value contains "for consultations only" - this suggests it was incorrectly extracted from a consultation-specific rule
                elif "for consultations only" in pharmacy_co_pay_lower or "consultants' fees" in pharmacy_co_pay_lower:
                    print(f"WARNING: Co-Payment on Pharmacy contains consultation-specific text: '{pharmacy_co_pay}'")
                    print(f"WARNING: This suggests the value was incorrectly extracted from a consultation rule. Setting to 'Nil'.")
                    normalized["co_payment_on_pharmacy"] = "Nil"
                # Check if it contains co-insurance but Prescribed medicines shows "Paid in full" in table - this is wrong
                elif "co-insurance" in pharmacy_co_pay_lower or "coinsurance" in pharmacy_co_pay_lower:
                    # If the table shows "Prescribed medicines: Paid in full", then co-payment should be Nil
                    # This is a common BUPA case where the table shows "Paid in full" but LLM extracts from general rule
                    # Since the LLM extracted co-insurance but the table likely shows "Paid in full", we should correct it
                    # Check if it contains "for consultations only" or similar - this suggests it was incorrectly extracted
                    if "for consultations only" in pharmacy_co_pay_lower or "consultants' fees" in pharmacy_co_pay_lower or "consultation" in pharmacy_co_pay_lower:
                        print(f"WARNING: Co-Payment on Pharmacy contains consultation-specific co-insurance text: '{pharmacy_co_pay}'")
                        print(f"WARNING: This was incorrectly extracted from consultation rules. Setting to 'Nil'.")
                        normalized["co_payment_on_pharmacy"] = "Nil"
                    else:
                        # Common pattern: "80% paid (20% co-insurance up to AED 50)" extracted when table shows "Paid in full"
                        # This happens when LLM extracts from general out-patient rule instead of Prescribed medicines row
                        # If the value matches the exact pattern "80% paid (20% co-insurance up to AED 50)" without consultation text,
                        # it's likely incorrectly extracted - the table probably shows "Paid in full" for Prescribed medicines
                        if re.match(r'80%\s*paid\s*\(20%\s*co-?insurance\s*up\s*to\s*aed\s*50\)', pharmacy_co_pay_lower):
                            print(f"WARNING: Co-Payment on Pharmacy contains co-insurance text matching general out-patient rule: '{pharmacy_co_pay}'")
                            print(f"WARNING: This pattern suggests it was incorrectly extracted from general rule instead of Prescribed medicines row.")
                            print(f"DEBUG: Correcting Co-Payment on Pharmacy from '{pharmacy_co_pay}' to 'Nil' (table likely shows 'Paid in full')")
                            normalized["co_payment_on_pharmacy"] = "Nil"
                        else:
                            print(f"WARNING: Co-Payment on Pharmacy contains co-insurance text: '{pharmacy_co_pay}'")
                            print(f"WARNING: If the table shows 'Prescribed medicines: Paid in full', co-payment should be 'Nil'.")
        
        # Normalize Dental - Co-Payment: Convert "X% covered" to co-payment percentage (user's share) and remove Class 2/3 and major-related information
        if normalized.get("dental_co_payment"):
            dental_co_pay = normalized["dental_co_payment"]
            if isinstance(dental_co_pay, str):
                dental_co_pay_lower = dental_co_pay.lower().strip()
                
                # Remove Class 2 and Class 3 information from Dental - Co-Payment (keep only Class 1)
                # Patterns like "for Class one and Class two", "Class 1 and Class 2", etc.
                class_patterns = [
                    r'\s+and\s+class\s+two\s+treatments?',
                    r'\s+and\s+class\s+2\s+treatments?',
                    r'\s+and\s+class\s+ii\s+treatments?',
                    r',\s*class\s+two\s+treatments?',
                    r',\s*class\s+2\s+treatments?',
                    r',\s*class\s+ii\s+treatments?',
                    r'\s+and\s+class\s+three\s+treatments?',
                    r'\s+and\s+class\s+3\s+treatments?',
                    r'\s+and\s+class\s+iii\s+treatments?',
                    r',\s*class\s+three\s+treatments?',
                    r',\s*class\s+3\s+treatments?',
                    r',\s*class\s+iii\s+treatments?',
                    r'\s+for\s+class\s+one\s+and\s+class\s+two',
                    r'\s+for\s+class\s+1\s+and\s+class\s+2',
                ]
                
                cleaned_value = dental_co_pay
                for pattern in class_patterns:
                    cleaned_value = re.sub(pattern, '', cleaned_value, flags=re.IGNORECASE)
                
                # If the value contains "Class one and Class two", extract only the Class one part
                # Pattern: "X% co-insurance for Class one and Class two" -> "X% co-insurance for Class one"
                if re.search(r'class\s+one\s+and\s+class\s+two', cleaned_value, re.IGNORECASE):
                    # Extract the part before "and Class two"
                    match = re.search(r'(.+?)(?:\s+and\s+class\s+two)', cleaned_value, re.IGNORECASE)
                    if match:
                        cleaned_value = match.group(1).strip()
                        # Ensure it ends with "Class one" or "Class 1"
                        if not re.search(r'class\s+(one|1|i)\b', cleaned_value, re.IGNORECASE):
                            # Add "Class one" if it was removed
                            cleaned_value = cleaned_value + " for Class one"
                
                # Remove major-related information from Dental - Co-Payment
                # Look for patterns like ", 50% of major", ", major restorative", "orthodontic", etc.
                major_keywords = [
                    r',\s*\d+%\s*of\s*major',
                    r',\s*major\s+restorative',
                    r',\s*major\s+dental',
                    r',\s*orthodontic',
                    r',\s*\d+%\s*of\s*major\s+restorative',
                    r',\s*\d+%\s*of\s*major\s+restorative\s+and\s+orthodontic',
                    r',\s*major\s+restorative\s+\(.*?\)',
                    r',\s*\d+%\s*of\s*major\s+restorative\s+\(.*?\)',
                    r',\s*\d+%\s*of\s*major\s+restorative\s+and\s+orthodontic\s+treatment.*',
                ]
                
                for pattern in major_keywords:
                    cleaned_value = re.sub(pattern, '', cleaned_value, flags=re.IGNORECASE)
                
                # Clean up any trailing commas, spaces, or "and" at the end
                cleaned_value = re.sub(r',\s*$', '', cleaned_value)
                cleaned_value = re.sub(r'\s+and\s*$', '', cleaned_value)
                cleaned_value = cleaned_value.strip()
                
                if cleaned_value and cleaned_value != dental_co_pay:
                    # If we removed Class 2/3 or major information, update the value
                    normalized["dental_co_payment"] = cleaned_value
                    dental_co_pay = cleaned_value
                    dental_co_pay_lower = dental_co_pay.lower().strip()
                    print(f"DEBUG: Cleaned Dental - Co-Payment: removed Class 2/3 or major info. Original: '{dental_co_pay}', Cleaned: '{cleaned_value}'")
                
                # Check if it contains "100% of" pattern (e.g., "100% of preventive treatment") - this means NO co-payment
                if re.search(r'100%\s+of\s+(preventive|routine|treatment)', dental_co_pay_lower):
                    normalized["dental_co_payment"] = "Nil"
                    print(f"DEBUG: Detected '100% of' pattern in Dental - Co-Payment: '{dental_co_pay}' → 'Nil' (insurance pays 100%, no co-payment)")
                # Check if it's in "X% covered" format
                elif re.search(r'(\d+)%\s*covered', dental_co_pay_lower):
                    covered_match = re.search(r'(\d+)%\s*covered', dental_co_pay_lower)
                    coverage_percent = int(covered_match.group(1))
                    co_payment_percent = 100 - coverage_percent
                    if co_payment_percent == 0:
                        normalized["dental_co_payment"] = "Nil"
                    else:
                        normalized["dental_co_payment"] = f"{co_payment_percent}%"
                # If it says "100% covered", "Paid in full", "Covered", "Nil", it means no co-payment
                elif dental_co_pay_lower in ["100% covered", "paid in full", "covered", "nil", "nil co-insurance", "nil co-pay", "nil co-payment", "no co-payment", "no co-pay", "0%"]:
                    normalized["dental_co_payment"] = "Nil"
                # Check if it contains descriptive text like "100% of preventive treatment (check ups...)" - this is NOT a co-payment value
                elif re.search(r'100%\s+of\s+[^(]+(?:\(|$)', dental_co_pay_lower) or "preventive treatment" in dental_co_pay_lower or "routine treatment" in dental_co_pay_lower:
                    # This looks like descriptive coverage text, not a co-payment value - set to Nil
                    normalized["dental_co_payment"] = "Nil"
                    print(f"DEBUG: Detected descriptive coverage text in Dental - Co-Payment: '{dental_co_pay}' → 'Nil' (this is coverage description, not co-payment)")
        
        # Normalize Dental - Major: Ensure it only contains Class 2 and Class 3 information
        if normalized.get("dental_major"):
            dental_major = normalized["dental_major"]
            if isinstance(dental_major, str):
                dental_major_lower = dental_major.lower().strip()
                
                # If the value contains Class 1 information, remove it
                # Pattern: "X% co-insurance for Class one and Class two" -> Extract only Class two part
                if re.search(r'class\s+(one|1|i)\s+and\s+class\s+(two|2|ii)', dental_major_lower):
                    # Extract the part after "and Class two" or "and Class 2"
                    match = re.search(r'class\s+(one|1|i)\s+and\s+(.+)', dental_major_lower, re.IGNORECASE)
                    if match:
                        # Keep only the Class 2/3 part
                        class_2_3_part = match.group(2).strip()
                        normalized["dental_major"] = class_2_3_part
                        print(f"DEBUG: Cleaned Dental - Major: removed Class 1 info. Original: '{dental_major}', Cleaned: '{class_2_3_part}'")
                    else:
                        # Try to extract just Class 2/3 part
                        match = re.search(r'(?:and\s+)?(class\s+(two|2|ii|three|3|iii).+)', dental_major_lower, re.IGNORECASE)
                        if match:
                            normalized["dental_major"] = match.group(1).strip()
                            print(f"DEBUG: Cleaned Dental - Major: extracted Class 2/3 part. Original: '{dental_major}', Cleaned: '{match.group(1).strip()}'")
                
                # Ensure Class 1 is not included
                if re.search(r'\bclass\s+(one|1|i)\b', dental_major_lower) and not re.search(r'class\s+(two|2|ii|three|3|iii)', dental_major_lower):
                    # If only Class 1 is mentioned, this shouldn't be in Dental - Major
                    print(f"DEBUG: Warning: Dental - Major contains only Class 1, which should be in Dental - Co-Payment. Value: '{dental_major}'")
                
                # Validation: Check if both Class 2 and Class 3 are mentioned
                has_class_2 = re.search(r'\bclass\s+(two|2|ii)\b', dental_major_lower)
                has_class_3 = re.search(r'\bclass\s+(three|3|iii)\b', dental_major_lower)
                
                if not has_class_2 and not has_class_3:
                    print(f"DEBUG: Warning: Dental - Major does not contain Class 2 or Class 3 information. Value: '{dental_major}'")
                elif has_class_3 and not has_class_2:
                    print(f"DEBUG: Warning: Dental - Major contains Class 3 but missing Class 2 information. Value: '{dental_major}'")
                elif has_class_2 and not has_class_3:
                    print(f"DEBUG: Warning: Dental - Major contains Class 2 but missing Class 3 information. Value: '{dental_major}'")
        
        # POST-PROCESSING: Remove co-payment/co-insurance from main pointer fields if they have corresponding co-payment fields
        # This applies to: Dental, Health Check, Psychiatry, Alternative Medicine
        
        # Helper function to remove co-payment/co-insurance patterns
        def remove_co_payment_info(text: str) -> Tuple[str, Optional[str]]:
            """Remove co-payment/co-insurance from text and return cleaned text and extracted co-payment"""
            if not text or not isinstance(text, str):
                return text, None
            
            # Patterns to match co-payment/co-insurance: "0% co-insurance", "20% Co-Insurance", "10% Co-Payment", etc.
            # Also match coverage percentages: "80% covered", "100% covered"
            co_payment_patterns = [
                r',\s*\d+%\s*(?:Co-?Insurance|Co-?Payment|Co-?Pay|CoPay|co-?insurance|co-?payment|co-?pay|copay|covered)',
                r'\s+\d+%\s*(?:Co-?Insurance|Co-?Payment|Co-?Pay|CoPay|co-?insurance|co-?payment|co-?pay|copay|covered)',
                r',\s*\d+%\s*(?:co-?insurance|co-?payment|co-?pay|copay)\s+for\s+[^,]+',
                r'\s+\d+%\s*(?:co-?insurance|co-?payment|co-?pay|copay)\s+for\s+[^,]+',
            ]
            
            cleaned = text
            extracted_co_payment = None
            
            for pattern in co_payment_patterns:
                matches = list(re.finditer(pattern, cleaned, re.IGNORECASE))
                for match in matches:
                    matched_text = match.group(0)
                    # Extract percentage if it's a co-insurance/co-payment pattern
                    pct_match = re.search(r'(\d+)%\s*(?:Co-?Insurance|Co-?Payment|co-?insurance|co-?payment)', matched_text, re.IGNORECASE)
                    if pct_match and not extracted_co_payment:
                        extracted_co_payment = pct_match.group(0)
                    cleaned = cleaned.replace(matched_text, '', 1)
            
            # Clean up trailing commas and spaces
            cleaned = re.sub(r',\s*,', ',', cleaned)  # Remove double commas
            cleaned = re.sub(r',\s*$', '', cleaned)  # Remove trailing comma
            cleaned = cleaned.strip()
            
            return cleaned, extracted_co_payment
        
        # Clean up Dental field
        if normalized.get("dental"):
            dental = normalized["dental"]
            if isinstance(dental, str):
                dental_cleaned, extracted_co_pay = remove_co_payment_info(dental)
                if dental_cleaned != dental:
                    print(f"DEBUG: Removed co-payment/co-insurance from Dental field: '{dental}' → '{dental_cleaned}'")
                    normalized["dental"] = dental_cleaned
                    # If co-payment was extracted and co-payment field is empty, set it
                    if extracted_co_pay and (not normalized.get("dental_co_payment") or normalized.get("dental_co_payment") in [None, "null", "", "None"]):
                        normalized["dental_co_payment"] = extracted_co_pay
                        print(f"DEBUG: Extracted co-payment from Dental field to co-payment: '{extracted_co_pay}'")
        
        # POST-PROCESSING: Extract co-insurance from Dental benefit text if co-payment is missing
        # Even if benefit is "No benefit", co-insurance might be mentioned (e.g., "Routine dental care (co-insurance of 20% applies) - No benefit")
        if (not normalized.get("dental_co_payment") or normalized.get("dental_co_payment") in [None, "null", "", "None"]) and normalized.get("dental"):
            dental_benefit = normalized.get("dental")
            if isinstance(dental_benefit, str):
                # Look for co-insurance patterns in the benefit text
                co_insurance_patterns = [
                    r'co-insurance\s+of\s+(\d+)%\s+applies',
                    r'coinsurance\s+of\s+(\d+)%\s+applies',
                    r'(\d+)%\s+co-insurance\s+applies',
                    r'(\d+)%\s+coinsurance\s+applies',
                    r'\(co-insurance\s+of\s+(\d+)%\)',
                    r'\(coinsurance\s+of\s+(\d+)%\)',
                    r'\((\d+)%\s+co-insurance\)',
                    r'\((\d+)%\s+coinsurance\)',
                ]
                for pattern in co_insurance_patterns:
                    match = re.search(pattern, dental_benefit, re.IGNORECASE)
                    if match:
                        co_insurance_pct = match.group(1)
                        normalized["dental_co_payment"] = f"{co_insurance_pct}% co-insurance"
                        print(f"DEBUG: Extracted co-insurance from Dental benefit text: '{dental_benefit}' → '{normalized['dental_co_payment']}'")
                        break
        
        # POST-PROCESSING: Extract co-insurance from Optical benefit text if co-payment is missing
        # Even if benefit is "No benefit", co-insurance might be mentioned (e.g., "Optical (co-insurance of 20% applies) - No benefit")
        if (not normalized.get("optical_co_payment") or normalized.get("optical_co_payment") in [None, "null", "", "None"]):
            # Check all optical fields for co-insurance mentions
            optical_fields = ["optical", "optical_lenses", "optical_frames_contact_lenses"]
            for field in optical_fields:
                optical_benefit = normalized.get(field)
                if isinstance(optical_benefit, str):
                    # Look for co-insurance patterns in the benefit text
                    co_insurance_patterns = [
                        r'co-insurance\s+of\s+(\d+)%\s+applies',
                        r'coinsurance\s+of\s+(\d+)%\s+applies',
                        r'(\d+)%\s+co-insurance\s+applies',
                        r'(\d+)%\s+coinsurance\s+applies',
                        r'\(co-insurance\s+of\s+(\d+)%\)',
                        r'\(coinsurance\s+of\s+(\d+)%\)',
                        r'\((\d+)%\s+co-insurance\)',
                        r'\((\d+)%\s+coinsurance\)',
                    ]
                    for pattern in co_insurance_patterns:
                        match = re.search(pattern, optical_benefit, re.IGNORECASE)
                        if match:
                            co_insurance_pct = match.group(1)
                            normalized["optical_co_payment"] = f"{co_insurance_pct}% co-insurance"
                            print(f"DEBUG: Extracted co-insurance from {field} benefit text: '{optical_benefit}' → '{normalized['optical_co_payment']}'")
                            break
                    if normalized.get("optical_co_payment"):
                        break

        # Clean up Optical fields: remove any co-payment/co-insurance text from non-co-pay pointers
        # Co-payment should only appear in Optical - Co-Payment
        optical_fields = ["optical", "optical_lenses", "optical_frames_contact_lenses"]
        for field in optical_fields:
            optical_value = normalized.get(field)
            if isinstance(optical_value, str):
                optical_cleaned, extracted_co_pay = remove_co_payment_info(optical_value)
                if optical_cleaned != optical_value:
                    print(f"DEBUG: Removed co-payment/co-insurance from {field} field: '{optical_value}' -> '{optical_cleaned}'")
                    normalized[field] = optical_cleaned
                    if extracted_co_pay and (not normalized.get("optical_co_payment") or normalized.get("optical_co_payment") in [None, "null", "", "None"]):
                        normalized["optical_co_payment"] = extracted_co_pay
                        print(f"DEBUG: Extracted co-payment from {field} field to Optical - Co-Payment: '{extracted_co_pay}'")
        
        # Clean up Health Check field
        if normalized.get("health_check"):
            health_check = normalized["health_check"]
            if isinstance(health_check, str):
                health_check_cleaned, extracted_co_pay = remove_co_payment_info(health_check)
                if health_check_cleaned != health_check:
                    print(f"DEBUG: Removed co-payment/co-insurance from Health Check field: '{health_check}' → '{health_check_cleaned}'")
                    normalized["health_check"] = health_check_cleaned
                    # If co-payment was extracted and co-payment field is empty, set it
                    if extracted_co_pay and (not normalized.get("health_check_co_payment") or normalized.get("health_check_co_payment") in [None, "null", "", "None"]):
                        normalized["health_check_co_payment"] = extracted_co_pay
                        print(f"DEBUG: Extracted co-payment from Health Check field to co-payment: '{extracted_co_pay}'")
        
        # Clean up Psychiatry field
        if normalized.get("psychiatry"):
            psychiatry = normalized["psychiatry"]
            if isinstance(psychiatry, str):
                psychiatry_cleaned, extracted_co_pay = remove_co_payment_info(psychiatry)
                if psychiatry_cleaned != psychiatry:
                    print(f"DEBUG: Removed co-payment/co-insurance from Psychiatry field: '{psychiatry}' → '{psychiatry_cleaned}'")
                    normalized["psychiatry"] = psychiatry_cleaned
                    # If co-payment was extracted and co-payment field is empty, set it
                    if extracted_co_pay and (not normalized.get("psychiatry_co_payment") or normalized.get("psychiatry_co_payment") in [None, "null", "", "None"]):
                        normalized["psychiatry_co_payment"] = extracted_co_pay
                        print(f"DEBUG: Extracted co-payment from Psychiatry field to co-payment: '{extracted_co_pay}'")
        
        # Clean up Alternative Medicine field
        if normalized.get("alternative_medicine"):
            alt_med = normalized["alternative_medicine"]
            if isinstance(alt_med, str):
                alt_med_cleaned, extracted_co_pay = remove_co_payment_info(alt_med)
                if alt_med_cleaned != alt_med:
                    print(f"DEBUG: Removed co-insurance/co-payment from Alternative Medicine field: '{alt_med}' → '{alt_med_cleaned}'")
                    normalized["alternative_medicine"] = alt_med_cleaned
                    # If co-payment was extracted and co-payment field is empty, set it
                    if extracted_co_pay and (not normalized.get("alternative_medicine_co_payment") or normalized.get("alternative_medicine_co_payment") in [None, "null", "", "None"]):
                        normalized["alternative_medicine_co_payment"] = extracted_co_pay
                        print(f"DEBUG: Extracted co-payment from Alternative Medicine field to co-payment: '{extracted_co_pay}'")
        
        # Generic cleanup: remove co-payment/co-insurance text from any NON co-pay pointer fields.
        # Co-pay text should only appear in keys that explicitly contain co-pay/co-payment.
        # IMPORTANT: Do NOT touch Deductible / Excess on Consultation.
        copay_key_fragments = ["co_payment", "co_pay", "copay", "co-pay", "co payment"]
        skip_cleanup_keys = {
            "deductible_excess_on_consultation",
        }
        for key, value in list(normalized.items()):
            if key in skip_cleanup_keys:
                continue
            key_lower = key.lower()
            if any(frag in key_lower for frag in copay_key_fragments):
                continue  # This key is a co-pay pointer; keep as-is.
            if isinstance(value, str):
                cleaned, _extracted_co_pay = remove_co_payment_info(value)
                if cleaned != value:
                    print(f"DEBUG: Removed co-payment/co-insurance from {key} field: '{value}' -> '{cleaned}'")
                    normalized[key] = cleaned

        # Normalize Alternative Medicine - Co-Payment: Convert "X% covered" to co-payment percentage (user's share)
        if normalized.get("alternative_medicine_co_payment"):
            alt_med_co_pay = normalized["alternative_medicine_co_payment"]
            if isinstance(alt_med_co_pay, str):
                alt_med_co_pay_lower = alt_med_co_pay.lower().strip()
                
                # Check if it's in "X% covered" format
                covered_match = re.search(r'(\d+)%\s*covered', alt_med_co_pay_lower)
                if covered_match:
                    coverage_percent = int(covered_match.group(1))
                    co_payment_percent = 100 - coverage_percent
                    if co_payment_percent == 0:
                        normalized["alternative_medicine_co_payment"] = "Nil"
                    else:
                        normalized["alternative_medicine_co_payment"] = f"{co_payment_percent}%"
                # If it says "100% covered", "Paid in full", "Covered", "Nil", it means no co-payment
                elif alt_med_co_pay_lower in ["100% covered", "paid in full", "covered", "nil", "nil co-insurance", "nil co-pay", "nil co-payment", "no co-payment", "no co-pay", "0%"]:
                    normalized["alternative_medicine_co_payment"] = "Nil"
        
        # POST-PROCESSING: Clean up Psychiatry field - remove inpatient information if extracted there
        if normalized.get("psychiatry"):
            psychiatry = normalized["psychiatry"]
            if isinstance(psychiatry, str):
                psychiatry_lower = psychiatry.lower()
                # Check if it contains both inpatient and outpatient information
                has_inpatient = any(keyword in psychiatry_lower for keyword in ["in-patient", "inpatient", "ip", "hospitalization", "max 30 days"])
                has_outpatient = any(keyword in psychiatry_lower for keyword in ["out-patient", "outpatient", "op"])
                
                if has_inpatient and has_outpatient:
                    # Extract only outpatient part
                    # Pattern: Look for "out-patient" or "outpatient" and extract everything after it
                    outpatient_match = re.search(r'(?:out-?patient|op)[\s:]+(.+?)(?:$|(?:,\s*|;\s*)(?:in-?patient|inpatient|ip|max\s+\d+\s+days))', psychiatry, re.IGNORECASE)
                    if outpatient_match:
                        psychiatry_cleaned = outpatient_match.group(1).strip()
                        # Clean up any remaining inpatient references
                        psychiatry_cleaned = re.sub(r',?\s*(?:in-?patient|inpatient|ip).*$', '', psychiatry_cleaned, flags=re.IGNORECASE)
                        psychiatry_cleaned = re.sub(r',?\s*max\s+\d+\s+days.*$', '', psychiatry_cleaned, flags=re.IGNORECASE)
                        psychiatry_cleaned = psychiatry_cleaned.strip()
                        # Clean up trailing commas
                        psychiatry_cleaned = re.sub(r',\s*$', '', psychiatry_cleaned)
                        if psychiatry_cleaned != psychiatry:
                            print(f"DEBUG: Removed inpatient information from Psychiatry field: '{psychiatry}' → '{psychiatry_cleaned}'")
                            normalized["psychiatry"] = psychiatry_cleaned
                    else:
                        # Try to extract outpatient amount if pattern is different
                        # Pattern: "AED 1,000 per year of insurance for out-patient"
                        outpatient_amount_match = re.search(r'([^,]+(?:out-?patient|outpatient|op)[^,]*?)', psychiatry, re.IGNORECASE)
                        if outpatient_amount_match:
                            psychiatry_cleaned = outpatient_amount_match.group(1).strip()
                            if psychiatry_cleaned != psychiatry:
                                print(f"DEBUG: Extracted outpatient-only information from Psychiatry field: '{psychiatry}' → '{psychiatry_cleaned}'")
                                normalized["psychiatry"] = psychiatry_cleaned
                elif has_inpatient and not has_outpatient:
                    # Only inpatient found, but we need outpatient - set to None or empty
                    print(f"WARNING: Only inpatient psychiatry found, but outpatient is required. Setting to None.")
                    normalized["psychiatry"] = None
        
        # Normalize Psychiatry - Co-Payment: Convert "X% covered" to co-payment percentage (user's share)
        if normalized.get("psychiatry_co_payment"):
            psychiatry_co_pay = normalized["psychiatry_co_payment"]
            if isinstance(psychiatry_co_pay, str):
                psychiatry_co_pay_lower = psychiatry_co_pay.lower().strip()
                
                # Check if it's in "X% covered" format
                covered_match = re.search(r'(\d+)%\s*covered', psychiatry_co_pay_lower)
                if covered_match:
                    coverage_percent = int(covered_match.group(1))
                    co_payment_percent = 100 - coverage_percent
                    if co_payment_percent == 0:
                        normalized["psychiatry_co_payment"] = "Nil"
                    else:
                        normalized["psychiatry_co_payment"] = f"{co_payment_percent}%"
                # If it says "100% covered", "Paid in full", "Covered", "Nil", it means no co-payment
                elif psychiatry_co_pay_lower in ["100% covered", "paid in full", "covered", "nil", "nil co-insurance", "nil co-pay", "nil co-payment", "no co-payment", "no co-pay", "0%"]:
                    normalized["psychiatry_co_payment"] = "Nil"
        
        # Note: Dental field should contain both the limit and coverage percentage (e.g., "Maximum Annual limit of AED 3,500 Per Person, 80% covered")
        # The Dental - Co-Payment field will contain the user's co-payment percentage (e.g., "20%")
        # No cleanup needed - we want to keep the coverage percentage in the Dental field
        
        # Convert empty strings to None (except for "optical" which should be "Not Covered" when not found)
        for key, value in normalized.items():
            if value == "" or value == "null" or value == "N/A" or value == "n/a":
                if key == "optical":
                    # For Optical, return "Not Covered" when not found instead of None
                    normalized[key] = "Not Covered"
                else:
                    normalized[key] = None
        
        # Special handling for Optical: if it's None (from LLM returning null), set to "Not Covered"
        # But preserve existing values if LLM found something (even if it's "Not Covered" or "not covered")
        if normalized.get("optical") is None:
            normalized["optical"] = "Not Covered"
        
        # POST-PROCESSING: Smart synchronization of Optical fields
        # Optical field is for eye examination, Lenses and Frames have their own values
        # Only synchronize if fields are truly empty or "Covered", not if they have specific values
        optical_value = normalized.get("optical")
        optical_lenses = normalized.get("optical_lenses")
        optical_frames = normalized.get("optical_frames_contact_lenses")
        
        # Check if Lenses and Frames have the same value (they should share it)
        if optical_lenses and optical_frames and optical_lenses == optical_frames:
            # Lenses and Frames already have the same value - keep it, don't override with Optical
            print(f"DEBUG: Optical - Lenses and Optical - Frames have the same value: '{optical_lenses}' - keeping it")
        # Only synchronize from Optical if Lenses/Frames are empty AND Optical has an amount (not "Paid in full" or "Covered")
        elif optical_value and optical_value not in [None, "Not Covered", "not covered", ""]:
            # Check if Optical value is for eye examination (e.g., "Paid in full", "Covered") vs amount limit
            is_eye_exam_value = any(keyword in optical_value.lower() for keyword in ["paid in full", "covered", "eye examination", "eye exam"])
            
            # Only synchronize if Optical has an amount AND it's not specifically for eye examination
            # If Optical is "Paid in full" or mentions eye examination, don't sync to Lenses/Frames
            if not is_eye_exam_value:
                # Check if Optical value contains an amount (e.g., "AED 500")
                has_amount = bool(re.search(r'AED\s*[\d,]+|USD\s*[\d,]+|[\d,]+\s*(?:AED|USD)', optical_value, re.IGNORECASE))
                
                if has_amount:
                    # Extract the amount value from Optical field
                    amount_match = re.search(r'((?:AED|USD)\s*[\d,]+(?:\.[\d]+)?(?:\s*per\s*(?:year|annum|policy\s*year|year\s*of\s*insurance))?)', optical_value, re.IGNORECASE)
                    if amount_match:
                        optical_amount = amount_match.group(1)
                    else:
                        # Try simpler pattern: just "AED 500"
                        simple_match = re.search(r'((?:AED|USD)\s*[\d,]+(?:\.[\d]+)?)', optical_value, re.IGNORECASE)
                        if simple_match:
                            optical_amount = simple_match.group(1)
                            # Add "per year of insurance" if not present
                            if "per year" not in optical_value.lower() and "per annum" not in optical_value.lower():
                                optical_amount = f"{optical_amount} per year of insurance"
                        else:
                            optical_amount = optical_value
                    
                    # Only apply to Lenses if it's truly empty or "Covered" (not if it has a specific value)
                    if not optical_lenses or optical_lenses.lower().strip() in ["covered", "null", "none", ""]:
                        normalized["optical_lenses"] = optical_amount
                        print(f"DEBUG: Applied same Optical value to Optical - Lenses: '{optical_amount}'")
                    else:
                        print(f"DEBUG: Optical - Lenses has specific value '{optical_lenses}' - not overriding with Optical value")
                    
                    # Only apply to Frames if it's truly empty or "Covered" (not if it has a specific value)
                    if not optical_frames or optical_frames.lower().strip() in ["covered", "null", "none", ""]:
                        normalized["optical_frames_contact_lenses"] = optical_amount
                        print(f"DEBUG: Applied same Optical value to Optical - Frames & Contact Lenses: '{optical_amount}'")
                    else:
                        print(f"DEBUG: Optical - Frames has specific value '{optical_frames}' - not overriding with Optical value")
                else:
                    # If Optical doesn't have an amount but has a value, still try to apply it
                    # Only if other fields are truly "Covered" or empty (not if they have specific values)
                    if not optical_lenses or optical_lenses.lower().strip() in ["covered", "null", "none", ""]:
                        normalized["optical_lenses"] = optical_value
                        print(f"DEBUG: Applied same Optical value to Optical - Lenses: '{optical_value}'")
                    else:
                        print(f"DEBUG: Optical - Lenses has specific value '{optical_lenses}' - not overriding")
                    
                    if not optical_frames or optical_frames.lower().strip() in ["covered", "null", "none", ""]:
                        normalized["optical_frames_contact_lenses"] = optical_value
                        print(f"DEBUG: Applied same Optical value to Optical - Frames & Contact Lenses: '{optical_value}'")
                    else:
                        print(f"DEBUG: Optical - Frames has specific value '{optical_frames}' - not overriding")
            else:
                # Optical is for eye examination (e.g., "Paid in full") - don't sync to Lenses/Frames
                print(f"DEBUG: Optical value '{optical_value}' is for eye examination - not synchronizing to Lenses/Frames")
        
        # If Lenses and Frames have the same value but Optical is different, keep Lenses/Frames value
        if optical_lenses and optical_frames and optical_lenses == optical_frames:
            if optical_value and optical_value != optical_lenses:
                print(f"DEBUG: Optical has different value '{optical_value}' but Lenses and Frames share '{optical_lenses}' - keeping Lenses/Frames value")
        
        return normalized
    
    def _detect_cigna_flex_format(self, pdf_text: str) -> bool:
        """
        Detect if PDF is in CIGNA Flex format by checking for specific patterns
        
        Args:
            pdf_text: Extracted text from PDF
            
        Returns:
            True if CIGNA Flex format is detected, False otherwise
        """
        if not pdf_text:
            return False
        
        pdf_text_lower = pdf_text.lower()
        
        # Check for CIGNA Flex specific patterns
        cigna_flex_indicators = [
            "cigna flex",
            "x-rays, laboratory tests and pathology covered, co-pay: nil",
            "out-patient consultations covered, co-pay: nil",
            "prescribed medicines, drugs and dressings covered, co-pay: nil",
            "routine adult physical examinations",
            "wellbeing benefits",
            "psychiatric care",
            "out-patient healthcare benefits"
        ]
        
        # Count how many indicators are found
        found_indicators = sum(1 for indicator in cigna_flex_indicators if indicator in pdf_text_lower)
        
        # If at least 3 indicators are found, consider it CIGNA Flex format
        return found_indicators >= 3
    
    def _apply_cigna_flex_corrections(self, normalized_result: Dict[str, Any]) -> Dict[str, Any]:
        """
        Apply CIGNA Flex-specific corrections to normalized results
        
        Args:
            normalized_result: Already normalized result dictionary
            
        Returns:
            Corrected result dictionary
        """
        # 1. Co-Payment on Out Patient: Change "100% covered" to "Covered"
        if normalized_result.get("co_payment_on_out_patient"):
            co_pay_out = normalized_result["co_payment_on_out_patient"]
            if isinstance(co_pay_out, str):
                co_pay_lower = co_pay_out.lower().strip()
                # Check if it matches "100% covered" pattern
                if re.match(r'100\s*%\s*covered', co_pay_lower) or co_pay_lower == "100% covered":
                    normalized_result["co_payment_on_out_patient"] = "Covered"
                    print(f"DEBUG: [CIGNA Flex] Corrected Co-Payment on Out Patient: '{co_pay_out}' → 'Covered'")
        
        # 2. Co-Payment on Pharmacy: Ensure "NIL" (capitalized) instead of "Nil"
        if normalized_result.get("co_payment_on_pharmacy"):
            co_pay_pharmacy = normalized_result["co_payment_on_pharmacy"]
            if isinstance(co_pay_pharmacy, str):
                co_pay_pharmacy_lower = co_pay_pharmacy.lower().strip()
                if co_pay_pharmacy_lower in ["nil", "nil co-pay", "nil co-payment", "co-pay: nil"]:
                    # Remove "Co-pay:" prefix if present
                    if co_pay_pharmacy_lower.startswith("co-pay:"):
                        normalized_result["co_payment_on_pharmacy"] = "NIL"
                    elif co_pay_pharmacy_lower == "nil":
                        normalized_result["co_payment_on_pharmacy"] = "NIL"
                    print(f"DEBUG: [CIGNA Flex] Corrected Co-Payment on Pharmacy: '{co_pay_pharmacy}' → 'NIL'")
        
        # 3. Psychiatry - Co-Payment: Ensure "NIL" (capitalized) instead of "Nil"
        if normalized_result.get("psychiatry_co_payment"):
            psychiatry_co_pay = normalized_result["psychiatry_co_payment"]
            if isinstance(psychiatry_co_pay, str):
                psychiatry_co_pay_lower = psychiatry_co_pay.lower().strip()
                if psychiatry_co_pay_lower in ["nil", "nil co-pay", "nil co-payment", "co-pay: nil"]:
                    # Remove "Co-pay:" prefix if present
                    if psychiatry_co_pay_lower.startswith("co-pay:"):
                        normalized_result["psychiatry_co_payment"] = "NIL"
                    elif psychiatry_co_pay_lower == "nil":
                        normalized_result["psychiatry_co_payment"] = "NIL"
                    print(f"DEBUG: [CIGNA Flex] Corrected Psychiatry - Co-Payment: '{psychiatry_co_pay}' → 'NIL'")
        
        return normalized_result
    
    def _detect_cigna_sc_format(self, pdf_text: str, file_path: Optional[str] = None) -> bool:
        """
        Detect if PDF is CIGNA SmartCare (SC) format by checking for specific patterns
        
        Args:
            pdf_text: Extracted text from PDF
            file_path: Optional file path for filename-based detection
            
        Returns:
            True if CIGNA SC format is detected, False otherwise
        """
        if not pdf_text:
            return False
        
        pdf_text_lower = pdf_text.lower()
        
        # Check for negative indicators (documents that are NOT CIGNA SC)
        negative_indicators = [
            "sukoon",
            "oman insurance",
            "daman",
            "bupa",
            "adnic",
            "allianz",
            "orient insurance"
        ]
        
        # If any negative indicator is found, it's definitely not CIGNA SC
        for indicator in negative_indicators:
            if indicator in pdf_text_lower:
                print(f"DEBUG: [CIGNA SC Detection] Negative indicator '{indicator}' found - NOT CIGNA SC")
                return False
        
        # Check filename for CIGNA SC indicators
        if file_path:
            filename_lower = file_path.lower()
            if "cigna sc" in filename_lower or "cigna smartcare" in filename_lower or "smartcare" in filename_lower:
                return True
        
        # Check for CIGNA SC specific patterns in PDF text
        # CRITICAL: Must have "cigna smartcare" or "smartcare" explicitly mentioned
        primary_indicators = [
            "cigna smartcare",
            "smartcare"
        ]
        
        # Secondary indicators (CAT patterns) - but these alone are not enough
        secondary_indicators = [
            "cat 1",
            "cat 2",
            "cat 3"
        ]
        
        # Check for primary indicators (MUST have at least one)
        has_primary = any(indicator in pdf_text_lower for indicator in primary_indicators)
        
        if not has_primary:
            # If no primary indicator, check if it has multiple CAT patterns AND "cigna" mentioned
            has_cigna = "cigna" in pdf_text_lower
            cat_count = sum(1 for indicator in secondary_indicators if indicator in pdf_text_lower)
            # Only consider it CIGNA SC if "cigna" is mentioned AND at least 2 CAT patterns found
            if has_cigna and cat_count >= 2:
                print(f"DEBUG: [CIGNA SC Detection] Found 'cigna' and {cat_count} CAT patterns - detected as CIGNA SC")
                return True
            else:
                print(f"DEBUG: [CIGNA SC Detection] No primary indicators found, has_cigna={has_cigna}, cat_count={cat_count} - NOT CIGNA SC")
                return False
        
        # If primary indicator found, it's CIGNA SC
        print(f"DEBUG: [CIGNA SC Detection] Primary indicator found - detected as CIGNA SC")
        return True
    
    def _extract_cigna_sc_category_section(self, pdf_text: str, category: str) -> Optional[str]:
        """
        Extract the specific CAT section from CIGNA SC PDF based on category mapping
        CAT 1 -> category A
        CAT 2 -> category B
        CAT 3 -> category C
        
        Args:
            pdf_text: Full extracted text from PDF
            category: Category (A, B, C, etc.)
            
        Returns:
            Text sample containing the specific CAT section, or None if not found
        """
        if not pdf_text or not category:
            return None
        
        # Map category to CAT number
        category_upper = category.upper().strip()
        cat_mapping = {
            "A": "CAT 1",
            "B": "CAT 2",
            "C": "CAT 3"
        }
        
        cat_label = cat_mapping.get(category_upper)
        if not cat_label:
            # Category not in mapping, return None to use general extraction
            return None
        
        # Search for CAT section in PDF text
        # Look for patterns like "CAT 1", "Category 1", "CAT1", etc.
        # Also look for section headers like "CAT 1 Benefits", "Category 1 Benefits", etc.
        # CRITICAL: Only search for "CAT 1/2/3" patterns, NOT "Category 1/2/3" as those are too generic
        cat_number = cat_label.split()[-1]  # Extract "1", "2", or "3"
        patterns = [
            rf"\b{re.escape(cat_label)}\b",  # Exact match "CAT 1", "CAT 2", "CAT 3"
            rf"\bCAT\s*{cat_number}\b",  # "CAT 1", "CAT1", "CAT 1" with flexible spacing
            rf"\bCAT\s+{cat_number}\s+Benefits?\b",  # "CAT 1 Benefits" or "CAT 1 Benefit"
        ]
        # NOTE: Removed "Category 1/2/3" patterns as they're too generic and match non-CIGNA documents
        
        pdf_text_lower = pdf_text.lower()
        cat_label_lower = cat_label.lower()
        
        # CRITICAL: Only proceed if this is actually a CIGNA SC document
        # Check for CIGNA SmartCare indicators before extracting CAT sections
        if "cigna smartcare" not in pdf_text_lower and "smartcare" not in pdf_text_lower:
            # Not a CIGNA SC document - don't extract CAT sections
            print(f"DEBUG: [CIGNA SC] No CIGNA SmartCare indicators found - skipping CAT section extraction")
            return None
        
        # Find the position of CAT section - prioritize section headers
        cat_positions = []
        for pattern in patterns:
            matches = list(re.finditer(pattern, pdf_text, re.IGNORECASE))
            for m in matches:
                # Check if this looks like a section header (has "Benefits" or is at start of line/section)
                match_text = pdf_text[max(0, m.start()-50):min(len(pdf_text), m.end()+50)]
                is_header = (
                    "benefit" in match_text.lower() or
                    m.start() == 0 or
                    pdf_text[max(0, m.start()-1)] in ['\n', '\r', ' '] or
                    pdf_text[max(0, m.start()-10):m.start()].strip() == ""
                )
                cat_positions.append((m.start(), m.end(), is_header))
        
        if not cat_positions:
            print(f"DEBUG: [CIGNA SC] Could not find {cat_label} section in PDF. Using general extraction.")
            return None
        
        # Sort by position, but prioritize headers
        cat_positions.sort(key=lambda x: (not x[2], x[0]))  # Headers first, then by position
        
        # Use the first match (preferably a header)
        cat_start, cat_end, is_header = cat_positions[0]
        
        print(f"DEBUG: [CIGNA SC] Found {cat_label} at position {cat_start} (is_header: {is_header})")
        
        # Extract section: from CAT label to next CAT label or end of document
        # Look for next CAT label (excluding the current one)
        next_cat_patterns = [
            r"\bCAT\s+[123]\b",
            r"\bCategory\s+[123]\b",
            r"\bCAT[123]\b"
        ]
        
        # Find all CAT positions to determine boundaries
        all_cat_positions = []
        for pattern in next_cat_patterns:
            matches = list(re.finditer(pattern, pdf_text, re.IGNORECASE))
            for m in matches:
                all_cat_positions.append((m.start(), m.end(), m.group(0)))
        
        # Sort by position
        all_cat_positions.sort(key=lambda x: x[0])
        
        # Find the current CAT position in the list
        current_cat_idx = None
        for idx, (pos_start, pos_end, cat_text) in enumerate(all_cat_positions):
            if pos_start == cat_start:
                current_cat_idx = idx
                break
        
        # Determine section boundaries
        section_start = max(0, cat_start - 2000)  # 2000 chars before for context
        
        if current_cat_idx is not None and current_cat_idx + 1 < len(all_cat_positions):
            # There's a next CAT section
            next_cat_start = all_cat_positions[current_cat_idx + 1][0]
            section_end = next_cat_start
        else:
            # No next CAT section, go to end of document
            section_end = len(pdf_text)
        
        # Extract the CAT-specific section
        cat_section = pdf_text[section_start:section_end]
        
        # Check if beginning of document contains other CAT sections
        # If it does, don't include it to avoid confusion
        beginning_text = pdf_text[:min(10000, cat_start)]
        has_other_cats = False
        for other_cat in ["CAT 1", "CAT 2", "CAT 3", "Category 1", "Category 2", "Category 3"]:
            if other_cat.lower() in beginning_text.lower() and cat_label.lower() not in other_cat.lower():
                # Found a different CAT in the beginning
                has_other_cats = True
                break
        
        # Only include beginning if it doesn't have other CAT sections
        # And only include a small portion for general plan info (network, area of coverage, etc.)
        if not has_other_cats:
            # Include first 5000 chars for general plan info (network, area of coverage)
            beginning = pdf_text[:min(5000, cat_start)]
            combined_text = beginning + "\n\n--- " + cat_label + " SECTION (START) ---\n\n" + cat_section
        else:
            # Don't include beginning if it has other CAT sections - just use the CAT section
            # But still include a small snippet for general info
            general_info = pdf_text[:min(2000, cat_start)]
            combined_text = general_info + "\n\n--- " + cat_label + " SECTION (START) ---\n\n" + cat_section
        
        print(f"DEBUG: [CIGNA SC] Extracted {cat_label} section (category {category}) from PDF. Section start: {section_start}, Section end: {section_end}, Section length: {len(cat_section)} chars")
        
        return combined_text
    
    def _detect_adnic_format(self, pdf_text: str, file_path: Optional[str] = None) -> bool:
        """
        Detect if PDF is ADNIC format by checking for specific patterns
        
        Args:
            pdf_text: Extracted text from PDF
            file_path: Optional file path for filename-based detection
            
        Returns:
            True if ADNIC format is detected, False otherwise
        """
        if not pdf_text:
            return False
        
        pdf_text_lower = pdf_text.lower()
        
        # Check filename for ADNIC indicators
        if file_path:
            filename_lower = file_path.lower()
            if "adnic" in filename_lower:
                return True
        
        # Check for ADNIC specific patterns in PDF text
        adnic_indicators = [
            "adnic",
            "abu dhabi national insurance company",
            "abu dhabi national insurance company pjsc",
            "abu dhabi national insurance company p.j.s.c",
            "www.adnic.ae",
            "adnic.ae",
            "class a",
            "class b",
            "class c",
            "class 1",
            "class 2",
            "class 3"
        ]
        
        # Count how many indicators are found
        found_indicators = sum(1 for indicator in adnic_indicators if indicator in pdf_text_lower)
        
        # If at least 2 indicators are found (including class patterns), consider it ADNIC format
        return found_indicators >= 2
    
    def _extract_adnic_class_section(self, pdf_text: str, category: str) -> Optional[str]:
        """
        Extract the specific Class section from ADNIC PDF based on category mapping
        Category A -> Class A, Category B -> Class B, Category C -> Class C
        
        Args:
            pdf_text: Full extracted text from PDF
            category: Category (A, B, C, etc.)
            
        Returns:
            Text sample containing the specific Class section, or None if not found
        """
        if not pdf_text or not category:
            return None
        
        # Map category to Class label
        category_upper = category.upper().strip()
        class_label = f"Class {category_upper}"
        
        # Search for Class section in PDF text
        # Look for patterns like "Class A", "Class B", "Class C", "Class 1", "Class 2", etc.
        patterns = [
            rf"\b{re.escape(class_label)}\b",  # Exact match "Class A", "Class B", "Class C"
            rf"\bClass\s+{re.escape(category_upper)}\b",  # "Class A", "Class B", "Class C" with flexible spacing
            rf"\bClass\s+{category_upper}\s+Benefits?\b",  # "Class A Benefits" or "Class A Benefit"
            rf"\bClass\s+{category_upper}\s+Coverage\b",  # "Class A Coverage"
        ]
        
        # Also check for numeric class mapping (A->1, B->2, C->3)
        class_number_mapping = {"A": "1", "B": "2", "C": "3"}
        class_number = class_number_mapping.get(category_upper)
        if class_number:
            patterns.extend([
                rf"\bClass\s+{class_number}\b",  # "Class 1", "Class 2", "Class 3"
                rf"\bClass\s+{class_number}\s+Benefits?\b",  # "Class 1 Benefits"
            ])
        
        # Find the position of Class section - prioritize section headers
        class_positions = []
        for pattern in patterns:
            matches = list(re.finditer(pattern, pdf_text, re.IGNORECASE))
            for m in matches:
                # Check if this looks like a section header (has "Benefits" or is at start of line/section)
                match_text = pdf_text[max(0, m.start()-50):min(len(pdf_text), m.end()+50)]
                is_header = (
                    "benefit" in match_text.lower() or
                    "coverage" in match_text.lower() or
                    m.start() == 0 or
                    pdf_text[max(0, m.start()-1)] in ['\n', '\r', ' '] or
                    pdf_text[max(0, m.start()-10):m.start()].strip() == ""
                )
                class_positions.append((m.start(), m.end(), is_header))
        
        if not class_positions:
            print(f"DEBUG: [ADNIC] Could not find {class_label} section in PDF.")
            return None
        
        # Sort by position, but prioritize headers
        class_positions.sort(key=lambda x: (not x[2], x[0]))  # Headers first, then by position
        
        # Use the first match (preferably a header)
        class_start, class_end, is_header = class_positions[0]
        
        print(f"DEBUG: [ADNIC] Found {class_label} at position {class_start} (is_header: {is_header})")
        
        # Extract section: from Class label to next Class label or end of document
        # Look for next Class label (excluding the current one)
        next_class_patterns = [
            r"\bClass\s+[ABC123]\b",
            r"\bClass\s+[ABC123]\s+Benefits?\b",
        ]
        
        # Find all Class positions to determine boundaries
        all_class_positions = []
        for pattern in next_class_patterns:
            matches = list(re.finditer(pattern, pdf_text, re.IGNORECASE))
            for m in matches:
                all_class_positions.append((m.start(), m.end(), m.group(0)))
        
        # Sort by position
        all_class_positions.sort(key=lambda x: x[0])
        
        # Find the current Class position in the list
        current_class_idx = None
        for idx, (pos_start, pos_end, class_text) in enumerate(all_class_positions):
            if pos_start == class_start:
                current_class_idx = idx
                break
        
        # Determine section boundaries
        section_start = max(0, class_start - 2000)  # 2000 chars before for context
        
        if current_class_idx is not None and current_class_idx + 1 < len(all_class_positions):
            # There's a next Class section
            next_class_start = all_class_positions[current_class_idx + 1][0]
            section_end = next_class_start
        else:
            # No next Class section, go to end of document
            section_end = len(pdf_text)
        
        # Extract the Class-specific section
        class_section = pdf_text[section_start:section_end]
        
        # Check if beginning of document contains other Class sections
        # If it does, don't include it to avoid confusion
        beginning_text = pdf_text[:min(10000, class_start)]
        has_other_classes = False
        for other_class in ["Class A", "Class B", "Class C", "Class 1", "Class 2", "Class 3"]:
            if other_class.lower() in beginning_text.lower() and class_label.lower() not in other_class.lower():
                # Found a different Class in the beginning
                has_other_classes = True
                break
        
        # Only include beginning if it doesn't have other Class sections
        # And only include a small portion for general plan info (network, area of coverage, etc.)
        if not has_other_classes:
            # Include first 5000 chars for general plan info (network, area of coverage)
            beginning = pdf_text[:min(5000, class_start)]
            combined_text = beginning + "\n\n--- " + class_label + " SECTION (START) ---\n\n" + class_section
        else:
            # Don't include beginning if it has other Class sections - just use the Class section
            # But still include a small snippet for general info
            general_info = pdf_text[:min(2000, class_start)]
            combined_text = general_info + "\n\n--- " + class_label + " SECTION (START) ---\n\n" + class_section
        
        print(f"DEBUG: [ADNIC] Extracted {class_label} section (category {category}) from PDF. Section start: {section_start}, Section end: {section_end}, Section length: {len(class_section)} chars")
        
        return combined_text
    
    def _detect_cigna_sc_plan(self, pdf_text: str) -> Optional[str]:
        """
        Detect CIGNA SC plan from PDF text
        Plans: SmartCare by Cigna - plan 1, plan 2, or plan 3
        
        Args:
            pdf_text: Extracted text from PDF
            
        Returns:
            Plan name if detected, None otherwise
        """
        if not pdf_text:
            return None
        
        pdf_text_lower = pdf_text.lower()
        
        # Look for plan patterns
        plan_patterns = [
            r"smartcare\s+by\s+cigna\s*(?:–|-)\s*plan\s*1",
            r"smartcare\s+by\s+cigna\s*(?:–|-)\s*plan\s*2",
            r"smartcare\s+by\s+cigna\s*(?:–|-)\s*plan\s*3",
            r"smartcare\s+plan\s*1",
            r"smartcare\s+plan\s*2",
            r"smartcare\s+plan\s*3",
        ]
        
        for pattern in plan_patterns:
            match = re.search(pattern, pdf_text_lower)
            if match:
                matched_text = match.group(0)
                # Extract plan number
                plan_num_match = re.search(r"plan\s*(\d+)", matched_text)
                if plan_num_match:
                    plan_num = plan_num_match.group(1)
                    plan_name = f"SmartCare by Cigna - plan {plan_num}"
                    print(f"DEBUG: [CIGNA SC] Detected plan: '{plan_name}'")
                    return plan_name
        
        # Try alternative patterns (case-insensitive search in original text)
        for plan_num in ["1", "2", "3"]:
            patterns = [
                rf"SmartCare\s+by\s+Cigna\s*(?:–|-)\s*plan\s*{plan_num}",
                rf"SmartCare\s+Plan\s*{plan_num}",
            ]
            for pattern in patterns:
                match = re.search(pattern, pdf_text, re.IGNORECASE)
                if match:
                    plan_name = f"SmartCare by Cigna - plan {plan_num}"
                    print(f"DEBUG: [CIGNA SC] Detected plan: '{plan_name}'")
                    return plan_name
        
        print(f"DEBUG: [CIGNA SC] Could not detect plan number. Searching for plan indicators...")
        return None
    
    def _map_cigna_sc_plan_to_network(self, plan: str) -> Optional[str]:
        """
        Map CIGNA SC plan to network
        
        Args:
            plan: Plan name (e.g., "SmartCare by Cigna - plan 1")
            
        Returns:
            Mapped network name or None
        """
        plan_mapping = {
            "SmartCare by Cigna - plan 1": "Cigna Healthcare open 1",
            "SmartCare by Cigna - plan 2": "Cigna Healthcare open 2",
            "SmartCare by Cigna - plan 3": "Cigna Healthcare open 3",
        }
        
        return plan_mapping.get(plan)
    
    def _apply_cigna_sc_corrections(self, normalized_result: Dict[str, Any], mapped_network: str, pdf_text: str) -> Dict[str, Any]:
        """
        Apply CIGNA SC-specific corrections:
        1. Filter network to only mapped network
        2. Extract network co-insurance for specific benefit pointers
        
        Args:
            normalized_result: Already normalized result dictionary
            mapped_network: Mapped network name (e.g., "Cigna Healthcare open 1")
            pdf_text: Full PDF text for co-insurance extraction
            
        Returns:
            Corrected result dictionary
        """
        # 1. Filter network to only mapped network
        if normalized_result.get("network"):
            network_value = normalized_result["network"]
            if isinstance(network_value, str):
                # Check if network contains multiple networks
                # If mapped network is found, use only that
                network_lower = network_value.lower()
                mapped_network_lower = mapped_network.lower()
                
                if mapped_network_lower in network_lower:
                    # Extract only the mapped network
                    # Look for the mapped network in the text
                    network_patterns = [
                        rf"\b{re.escape(mapped_network)}\b",
                        rf"\bCigna\s+Healthcare\s+open\s+{mapped_network.split()[-1]}\b",
                    ]
                    
                    for pattern in network_patterns:
                        match = re.search(pattern, network_value, re.IGNORECASE)
                        if match:
                            normalized_result["network"] = mapped_network
                            print(f"DEBUG: [CIGNA SC] Filtered network to mapped network: '{mapped_network}'")
                            break
                else:
                    # Mapped network not found, set it explicitly
                    normalized_result["network"] = mapped_network
                    print(f"DEBUG: [CIGNA SC] Set network to mapped network: '{mapped_network}'")
        
        # 2. Extract network co-insurance for specific benefit pointers
        # Look for co-insurance values specific to the mapped network
        network_co_insurance = self._extract_network_co_insurance(pdf_text, mapped_network)
        
        if network_co_insurance is not None:
            # Apply to these benefit pointers:
            benefit_pointers_to_update = [
                "deductible_excess_on_consultation",
                "co_payment_on_out_patient",
                "co_payment_on_pharmacy"
            ]
            
            for pointer in benefit_pointers_to_update:
                # Always override with network co-insurance value (even if it's "NIL")
                # This ensures we use the network-specific value, not generic values from the document
                normalized_result[pointer] = network_co_insurance
                print(f"DEBUG: [CIGNA SC] Applied network co-insurance '{network_co_insurance}' to {pointer} (overriding any existing value)")
        
        return normalized_result
    
    def _extract_network_co_insurance(self, pdf_text: str, mapped_network: str) -> Optional[str]:
        """
        Extract co-insurance value for the mapped network
        
        Args:
            pdf_text: Full PDF text
            mapped_network: Mapped network name (e.g., "Cigna Healthcare open 1")
            
        Returns:
            Co-insurance value if found (e.g., "NIL", "10% co-insurance"), None otherwise
        """
        if not pdf_text or not mapped_network:
            return None
        
        # Extract network number (1, 2, or 3)
        network_num_match = re.search(r"open\s+(\d+)", mapped_network, re.IGNORECASE)
        if not network_num_match:
            return None
        
        network_num = network_num_match.group(1)
        
        # Look for "Network co-insurance" section first
        # Pattern: "Network co-insurance" followed by network entries
        network_co_insurance_section = None
        section_patterns = [
            r"Network\s+co-?insurance[:\s]*\n(.*?)(?=\n\s*(?:Network|$))",
            r"Network\s+co-?insurance[:\s]*(.*?)(?=\n\s*(?:Network|$))",
        ]
        
        for pattern in section_patterns:
            match = re.search(pattern, pdf_text, re.IGNORECASE | re.DOTALL)
            if match:
                network_co_insurance_section = match.group(1)
                break
        
        # If found network co-insurance section, search within it
        search_text = network_co_insurance_section if network_co_insurance_section else pdf_text
        
        # Priority 1: Look for NIL patterns first (highest priority)
        # Patterns: "Cigna Healthcare open 1 –NIL", "open 1 -NIL", "open 1: NIL", etc.
        nil_patterns = [
            # Pattern 1: "Cigna Healthcare open 1 –NIL" or "Cigna Healthcare open 1 -NIL" (with en-dash or hyphen)
            rf"Cigna\s+Healthcare\s+open\s+{network_num}\s*(?:–|-)\s*(NIL|Nil|nil)",
            # Pattern 2: "open 1 –NIL" or "open 1 -NIL" or "open 1: NIL"
            rf"open\s+{network_num}\s*(?:–|-|:)\s*(NIL|Nil|nil)",
            # Pattern 3: "open 1" followed by NIL on same line or next line
            rf"open\s+{network_num}.*?(?:(?:–|-|:)|\n)\s*(NIL|Nil|nil)",
            # Pattern 4: Look for network number and NIL in same context (more flexible - handles any separator)
            rf"(?:Cigna\s+Healthcare\s+)?open\s+{network_num}.*?(?:–|-|:|\s)+\s*(NIL|Nil|nil)",
            # Pattern 5: Very flexible - just find "open X" and "NIL" nearby
            rf"open\s+{network_num}[^0-9]*?NIL",
        ]
        
        for pattern in nil_patterns:
            matches = list(re.finditer(pattern, search_text, re.IGNORECASE | re.DOTALL))
            for match in matches:
                # Check if match contains NIL
                if len(match.groups()) > 0:
                    match_text = match.group(1).strip().upper() if match.group(1) else ""
                else:
                    match_text = match.group(0).upper()
                
                if match_text and "NIL" in match_text:
                    print(f"DEBUG: [CIGNA SC] Extracted network co-insurance for {mapped_network}: 'NIL' (matched pattern: {pattern[:50]}...)")
                    return "NIL"
        
        # Priority 2: Look for percentage co-insurance patterns
        co_insurance_patterns = [
            # Pattern 1: "Cigna Healthcare open 1: 10% co-insurance" or "open 1: 10% co-insurance"
            rf"(?:Cigna\s+Healthcare\s+)?open\s+{network_num}[:\s-]+([^,\n]+?co-?insurance[^,\n]*)",
            # Pattern 2: "open 1: 10%" or "open 1 - 10%"
            rf"open\s+{network_num}[:\s-]+(\d+%\s*co-?insurance)",
            # Pattern 3: Just percentage after network
            rf"open\s+{network_num}[:\s-]+(\d+%)",
        ]
        
        for pattern in co_insurance_patterns:
            matches = list(re.finditer(pattern, search_text, re.IGNORECASE | re.DOTALL))
            for match in matches:
                extracted_text = match.group(1).strip() if len(match.groups()) > 0 else match.group(0)
                
                # Extract percentage if found
                pct_match = re.search(r"(\d+%\s*co-?insurance)", extracted_text, re.IGNORECASE)
                if pct_match:
                    extracted_value = pct_match.group(1)
                    print(f"DEBUG: [CIGNA SC] Extracted network co-insurance for {mapped_network}: '{extracted_value}'")
                    return extracted_value
                
                # Check if it's just a percentage
                simple_pct_match = re.search(r"(\d+%)", extracted_text)
                if simple_pct_match:
                    # Check if co-insurance is mentioned nearby
                    context_start = max(0, match.start() - 50)
                    context_end = min(len(search_text), match.end() + 50)
                    context = search_text[context_start:context_end].lower()
                    if "co-insurance" in context or "coinsurance" in context:
                        extracted_value = simple_pct_match.group(1) + " co-insurance"
                        print(f"DEBUG: [CIGNA SC] Extracted network co-insurance for {mapped_network}: '{extracted_value}'")
                        return extracted_value
                
                # Or return the full text if it contains co-insurance
                if "co-insurance" in extracted_text.lower() or "coinsurance" in extracted_text.lower():
                    print(f"DEBUG: [CIGNA SC] Extracted network co-insurance for {mapped_network}: '{extracted_text}'")
                    return extracted_text
        
        print(f"DEBUG: [CIGNA SC] Could not find network co-insurance for {mapped_network}")
        return None
    
    def _detect_cigna_format(self, pdf_text: str, file_path: Optional[str] = None) -> bool:
        """
        Detect if PDF is a CIGNA TOB (general detection, not just SC)
        
        Args:
            pdf_text: Extracted text from PDF
            file_path: Optional file path for filename-based detection
            
        Returns:
            True if CIGNA format is detected, False otherwise
        """
        if not pdf_text:
            return False
        
        pdf_text_lower = pdf_text.lower()
        
        # Check filename for CIGNA indicators (strongest signal)
        if file_path:
            filename_lower = file_path.lower()
            if "cigna" in filename_lower and "bupa" not in filename_lower:
                print(f"DEBUG: [CIGNA Detection] Filename contains 'cigna': {file_path}")
                return True
        
        # Check for CIGNA patterns in PDF text
        # Make patterns more specific to avoid false positives
        # Require multiple indicators or strong CIGNA-specific patterns
        cigna_indicators = [
            r"cigna\s+healthcare",  # "Cigna Healthcare" - strong indicator
            r"cigna\s+open\s+[123]",  # "Cigna Open 1/2/3" - very specific
            r"cigna\s+network\s+co-?insurance",  # "Cigna Network Co-insurance" - specific
        ]
        
        matches_found = 0
        for pattern in cigna_indicators:
            if re.search(pattern, pdf_text_lower):
                matches_found += 1
                print(f"DEBUG: [CIGNA Detection] Found pattern: {pattern}")
        
        # Also check for weaker indicators but require at least 2 matches
        weak_indicators = [
            r"cigna\s+insurance",
            r"cigna\s+network",
        ]
        
        weak_matches = 0
        for pattern in weak_indicators:
            if re.search(pattern, pdf_text_lower):
                weak_matches += 1
        
        # Require strong indicators OR multiple weak indicators to avoid false positives
        if matches_found > 0:
            print(f"DEBUG: [CIGNA Detection] Detected as CIGNA (strong indicators: {matches_found})")
            return True
        elif weak_matches >= 2:
            print(f"DEBUG: [CIGNA Detection] Detected as CIGNA (weak indicators: {weak_matches})")
            return True
        
        # Check if document explicitly mentions it's NOT CIGNA (e.g., "BUPA" prominently)
        if "bupa" in pdf_text_lower and pdf_text_lower.count("bupa") > pdf_text_lower.count("cigna"):
            print(f"DEBUG: [CIGNA Detection] Document appears to be BUPA (more BUPA mentions than CIGNA) - skipping CIGNA detection")
            return False
        
        return False
    
    def _detect_cigna_network_plan(self, pdf_text: str) -> Optional[str]:
        """
        Detect which Cigna Open network plan is selected (Open 1, Open 2, or Open 3)
        
        Args:
            pdf_text: Extracted text from PDF
            
        Returns:
            Network plan name if detected (e.g., "Cigna Open 1"), None otherwise
        """
        if not pdf_text:
            return None
        
        pdf_text_lower = pdf_text.lower()
        
        # Look for network plan patterns
        # Check for "Cigna Open 1", "Cigna Open 2", "Cigna Open 3" or variations
        for plan_num in ["1", "2", "3"]:
            patterns = [
                rf"cigna\s+(?:healthcare\s+)?open\s+{plan_num}",
                rf"cigna\s+open\s+{plan_num}",
            ]
            for pattern in patterns:
                matches = list(re.finditer(pattern, pdf_text_lower))
                if matches:
                    # Return the first match found
                    network_plan = f"Cigna Open {plan_num}"
                    print(f"DEBUG: [CIGNA] Detected network plan: '{network_plan}'")
                    return network_plan
        
        return None
    
    def _extract_cigna_network_co_insurance(self, pdf_text: str, network_plan: str) -> Optional[str]:
        """
        Extract network co-insurance value for the detected Cigna Open network plan
        
        Args:
            pdf_text: Full PDF text
            network_plan: Detected network plan (e.g., "Cigna Open 1")
            
        Returns:
            Co-insurance value if found (e.g., "NIL", "10% co-insurance"), None otherwise
        """
        if not pdf_text or not network_plan:
            return None
        
        # Extract network number (1, 2, or 3)
        network_num_match = re.search(r"open\s+(\d+)", network_plan, re.IGNORECASE)
        if not network_num_match:
            return None
        
        network_num = network_num_match.group(1)
        
        # Look for "Network co-insurance" section first
        network_co_insurance_section_patterns = [
            r"Network\s+co-?insurance[:\s]*\n(.*?)(?=\n\s*(?:Network|$|\Z))",
            r"Network\s+co-?insurance[:\s]*(.*?)(?=\n\s*(?:Network|$|\Z))",
        ]
        
        search_text = pdf_text
        for section_pattern in network_co_insurance_section_patterns:
            section_match = re.search(section_pattern, pdf_text, re.IGNORECASE | re.DOTALL)
            if section_match:
                search_text = section_match.group(1)
                print(f"DEBUG: [CIGNA] Found Network co-insurance section, searching within it for network {network_num}")
                break
        
        # Priority 1: Look for NIL patterns first (highest priority)
        nil_patterns = [
            # Pattern 1: "Cigna Open 1 –NIL" or "Cigna Open 1 -NIL" (with en-dash or hyphen)
            rf"Cigna\s+(?:Healthcare\s+)?Open\s+{network_num}\s*(?:–|-)\s*(NIL|Nil|nil)",
            # Pattern 2: "Open 1 –NIL" or "Open 1 -NIL" or "Open 1: NIL"
            rf"Open\s+{network_num}\s*(?:–|-|:)\s*(NIL|Nil|nil)",
            # Pattern 3: "Open 1" followed by NIL on same line or next line
            rf"Open\s+{network_num}.*?(?:(?:–|-|:)|\n)\s*(NIL|Nil|nil)",
            # Pattern 4: Very flexible - just find "open X" and "NIL" nearby
            rf"open\s+{network_num}[^0-9]*?NIL",
        ]
        
        for pattern in nil_patterns:
            matches = list(re.finditer(pattern, search_text, re.IGNORECASE | re.DOTALL))
            for match in matches:
                # Check if match contains NIL
                if len(match.groups()) > 0:
                    match_text = match.group(1).strip().upper() if match.group(1) else ""
                else:
                    match_text = match.group(0).upper()
                
                if match_text and "NIL" in match_text:
                    print(f"DEBUG: [CIGNA] Extracted network co-insurance for {network_plan}: 'NIL'")
                    return "NIL"
        
        # Priority 2: Look for percentage co-insurance patterns (only if NIL not found)
        co_insurance_patterns = [
            # Pattern 1: "Cigna Open 1: 10% co-insurance" or "Open 1: 10% co-insurance"
            rf"(?:Cigna\s+(?:Healthcare\s+)?)?Open\s+{network_num}[:\s-]+([^,\n]+?co-?insurance[^,\n]*)",
            # Pattern 2: "Open 1: 10%" or "Open 1 - 10%"
            rf"Open\s+{network_num}[:\s-]+(\d+%\s*co-?insurance)",
            # Pattern 3: Just percentage after network
            rf"Open\s+{network_num}[:\s-]+(\d+%)",
        ]
        
        for pattern in co_insurance_patterns:
            matches = list(re.finditer(pattern, search_text, re.IGNORECASE | re.DOTALL))
            for match in matches:
                extracted_text = match.group(1).strip() if len(match.groups()) > 0 else match.group(0)
                
                # Extract percentage if found
                pct_match = re.search(r"(\d+%\s*co-?insurance)", extracted_text, re.IGNORECASE)
                if pct_match:
                    extracted_value = pct_match.group(1)
                    print(f"DEBUG: [CIGNA] Extracted network co-insurance for {network_plan}: '{extracted_value}'")
                    return extracted_value
                
                # Check if it's just a percentage
                simple_pct_match = re.search(r"(\d+%)", extracted_text)
                if simple_pct_match:
                    # Check if co-insurance is mentioned nearby
                    context_start = max(0, match.start() - 50)
                    context_end = min(len(search_text), match.end() + 50)
                    context = search_text[context_start:context_end].lower()
                    if "co-insurance" in context or "coinsurance" in context:
                        extracted_value = simple_pct_match.group(1) + " co-insurance"
                        print(f"DEBUG: [CIGNA] Extracted network co-insurance for {network_plan}: '{extracted_value}'")
                        return extracted_value
        
        print(f"DEBUG: [CIGNA] Could not find network co-insurance for {network_plan}")
        return None
    
    def _apply_cigna_network_co_insurance(self, normalized_result: Dict[str, Any], network_co_insurance: str) -> Dict[str, Any]:
        """
        Apply CIGNA network co-insurance value to three specific benefit pointers
        
        Args:
            normalized_result: Already normalized result dictionary
            network_co_insurance: Network co-insurance value (e.g., "NIL", "10% co-insurance")
            
        Returns:
            Corrected result dictionary
        """
        # Apply to these benefit pointers:
        benefit_pointers_to_update = [
            "deductible_excess_on_consultation",
            "co_payment_on_out_patient",
            "co_payment_on_pharmacy"
        ]
        
        for pointer in benefit_pointers_to_update:
            # Always override with network co-insurance value
            normalized_result[pointer] = network_co_insurance
            print(f"DEBUG: [CIGNA] Applied network co-insurance '{network_co_insurance}' to {pointer} (overriding any existing value)")
        
        return normalized_result
