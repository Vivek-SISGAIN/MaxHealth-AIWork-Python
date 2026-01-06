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
        "Outpatient Physiotherapy",
        "Pre-existing and Chronic Conditions"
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
        Extract text from PDF file - automatically handles both text-based and image-based PDFs
        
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
            
            # If we got substantial text, return it (text-based PDF)
            if combined_text.strip() and len(combined_text.strip()) > 100:
                print(f"DEBUG: Successfully extracted {len(combined_text)} characters from text-based PDF")
                return combined_text
            
            # If no text or very little text, PDF is likely image-based
            print(f"DEBUG: No text extracted from PDF (extracted {len(combined_text)} chars). PDF appears to be image-based. Using AWS Textract OCR...")
            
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
                
                # If analyze_document fails (unsupported format), try async API for multi-page PDFs
                if "UnsupportedDocumentException" in error_str or "unsupported document format" in error_str.lower():
                    print(f"DEBUG: PDF format not supported by analyze_document. Trying async StartDocumentTextDetection API for faster multi-page processing...")
                    try:
                        # Try async API first (much faster for multi-page PDFs - processes all pages in one job)
                        textract_result = self._extract_text_using_async_api(file_path, textract_parser.client)
                        print(f"DEBUG: Successfully used async API for faster extraction")
                    except Exception as async_error:
                        print(f"DEBUG: Async API failed: {str(async_error)}. Falling back to page-by-page image conversion...")
                        # Fallback to image-based extraction (slower but more reliable)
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
                    key = form.get("key", {}).get("text", "")
                    value = form.get("value", {}).get("text", "")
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
        Use AWS Textract async StartDocumentTextDetection API for multi-page PDFs
        This is much faster than converting pages to images - processes all pages in one job
        
        Args:
            file_path: Path to PDF file
            textract_client: AWS Textract client instance
            
        Returns:
            Dictionary with raw_text extracted (similar to analyze_document format)
        """
        import time
        
        try:
            # Read PDF file
            with open(file_path, 'rb') as document:
                file_bytes = document.read()
            
            # Check file size (async API supports up to 500MB)
            file_size_mb = len(file_bytes) / (1024 * 1024)
            if file_size_mb > 500:
                raise ValueError(f"File size ({file_size_mb:.2f}MB) exceeds AWS Textract async limit of 500MB")
            
            print(f"DEBUG: Starting async Textract job for {file_size_mb:.2f}MB PDF...")
            
            # Start async text detection job
            response = textract_client.start_document_text_detection(
                Document={'Bytes': file_bytes}
            )
            
            job_id = response['JobId']
            print(f"DEBUG: Async job started with ID: {job_id}")
            
            # Poll for job completion
            max_wait_time = 300  # 5 minutes max
            poll_interval = 2  # Check every 2 seconds
            start_time = time.time()
            
            while True:
                if time.time() - start_time > max_wait_time:
                    raise ValueError(f"Async job timed out after {max_wait_time} seconds")
                
                status_response = textract_client.get_document_text_detection(JobId=job_id)
                status = status_response['JobStatus']
                
                if status == 'SUCCEEDED':
                    print(f"DEBUG: Async job completed successfully")
                    
                    # Extract text from all pages
                    all_text_blocks = []
                    pages_processed = set()
                    
                    # Get first page results
                    blocks = status_response.get('Blocks', [])
                    for block in blocks:
                        if block.get('BlockType') == 'LINE':
                            text = block.get('Text', '').strip()
                            if text:
                                page_num = block.get('Page', 1)
                                pages_processed.add(page_num)
                                all_text_blocks.append((page_num, text))
                    
                    # Get remaining pages if any
                    next_token = status_response.get('NextToken')
                    while next_token:
                        next_response = textract_client.get_document_text_detection(
                            JobId=job_id,
                            NextToken=next_token
                        )
                        blocks = next_response.get('Blocks', [])
                        for block in blocks:
                            if block.get('BlockType') == 'LINE':
                                text = block.get('Text', '').strip()
                                if text:
                                    page_num = block.get('Page', 1)
                                    pages_processed.add(page_num)
                                    all_text_blocks.append((page_num, text))
                        next_token = next_response.get('NextToken')
                    
                    # Group by page and format
                    pages_dict = {}
                    for page_num, text in all_text_blocks:
                        if page_num not in pages_dict:
                            pages_dict[page_num] = []
                        pages_dict[page_num].append(text)
                    
                    # Format text with page markers
                    formatted_pages = []
                    for page_num in sorted(pages_dict.keys()):
                        page_text = f"--- Page {page_num} ---\n" + "\n".join(pages_dict[page_num])
                        formatted_pages.append(page_text)
                    
                    combined_text = "\n\n".join(formatted_pages)
                    
                    if not combined_text.strip():
                        raise ValueError("No text could be extracted from PDF using async API")
                    
                    print(f"DEBUG: Successfully extracted {len(combined_text)} characters from {len(pages_processed)} page(s) using async API")
                    
                    return {
                        "raw_text": combined_text,
                        "tables": [],  # detect_document_text doesn't extract tables
                        "forms": [],   # detect_document_text doesn't extract forms
                        "queries": [],
                        "blocks": []
                    }
                    
                elif status == 'FAILED':
                    error_message = status_response.get('StatusMessage', 'Unknown error')
                    raise ValueError(f"Async job failed: {error_message}")
                    
                elif status in ['IN_PROGRESS', 'SUBMITTED']:
                    time.sleep(poll_interval)
                    continue
                else:
                    raise ValueError(f"Unexpected job status: {status}")
                    
        except Exception as e:
            raise ValueError(f"Failed to extract text using async API: {str(e)}")
    
    def _extract_text_from_pdf_as_images(self, file_path: str, textract_client, max_pages: Optional[int] = None) -> Dict[str, Any]:
        """
        Convert PDF pages to images and extract text using Textract detect_document_text
        This is a fallback when analyze_document fails due to unsupported PDF format
        
        Args:
            file_path: Path to PDF file
            textract_client: AWS Textract client instance
            max_pages: Optional limit on number of pages to process (for performance). If None, processes all pages.
            
        Returns:
            Dictionary with raw_text extracted from images (similar to analyze_document format)
        """
        try:
            import fitz  # PyMuPDF
            from PIL import Image
            import io
            import warnings
            
            # Suppress PIL decompression bomb warnings
            warnings.filterwarnings('ignore', category=Image.DecompressionBombWarning)
            
            pdf_document = fitz.open(file_path)
            total_pages = len(pdf_document)
            
            # Limit pages to process if max_pages is specified
            pages_to_process = min(max_pages, total_pages) if max_pages else total_pages
            print(f"DEBUG: Converting first {pages_to_process} of {total_pages} PDF page(s) to images for OCR (using 200 DPI and parallel processing for speed)...")
            
            def process_page(page_num):
                """Process a single page - can be run in parallel"""
                try:
                    page = pdf_document[page_num]
                    
                    # Use 200 DPI for faster conversion (still good quality for OCR)
                    mat = fitz.Matrix(200/72, 200/72)
                    pix = page.get_pixmap(matrix=mat)
                    img_data = pix.tobytes("png")
                    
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
                    
                    return page_num, page_text_blocks
                except Exception as e:
                    print(f"DEBUG: Error processing page {page_num + 1}: {str(e)}")
                    return page_num, []
            
            # Process pages in parallel (up to 5 concurrent requests to avoid rate limits)
            all_text_blocks = []
            import concurrent.futures
            
            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
                futures = {executor.submit(process_page, page_num): page_num for page_num in range(pages_to_process)}
                
                for future in concurrent.futures.as_completed(futures):
                    page_num, page_text_blocks = future.result()
                    if page_text_blocks:
                        page_text = f"--- Page {page_num + 1} ---\n" + "\n".join(page_text_blocks)
                        all_text_blocks.append((page_num, page_text))
                        print(f"DEBUG: Extracted {len(page_text_blocks)} text lines from page {page_num + 1} via OCR")
            
            pdf_document.close()
            
            # Sort by page number and combine
            all_text_blocks.sort(key=lambda x: x[0])
            combined_text = "\n\n".join([text for _, text in all_text_blocks])
            
            if not combined_text.strip():
                raise ValueError("No text could be extracted from PDF pages using OCR")
            
            print(f"DEBUG: Successfully extracted {len(combined_text)} characters from {pages_to_process} page(s) using parallel image-based OCR")
            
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
    
    def extract_benefit_pointers(self, file_path: str, insurer: Optional[str] = None) -> Dict[str, Any]:
        """
        Extract specific benefit pointers from TOB PDF using LLM
        
        Args:
            file_path: Path to TOB PDF file
            insurer: Optional insurer name (e.g., "BUPA", "Bupa") - used to conditionally extract certain pointers
            
        Returns:
            Dictionary with extracted benefit pointers
        """
        # Extract text from PDF
        pdf_text = self.extract_text_from_pdf(file_path)
        
        # Smart text extraction: prioritize benefits section
        text_sample = self._extract_benefits_section(pdf_text)
        
        # Detect CIGNA Flex format
        is_cigna_flex = self._detect_cigna_flex_format(pdf_text)
        
        # Use LLM to extract benefit pointers
        llm_result = self._extract_with_llm(text_sample, insurer=insurer)
        
        # Apply CIGNA Flex-specific corrections if detected
        if is_cigna_flex:
            llm_result = self._apply_cigna_flex_corrections(llm_result)
        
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
    
    def _extract_with_llm(self, text: str, insurer: Optional[str] = None) -> Dict[str, Any]:
        """
        Use LLM to extract specific benefit pointers from TOB text
        
        Args:
            text: Extracted text from PDF
            insurer: Optional insurer name (e.g., "BUPA", "Bupa") - used to conditionally extract certain pointers
            
        Returns:
            Dictionary with extracted benefit pointers
        """
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        llm_enabled = getattr(settings, 'LLM_ENABLED', True)
        
        if not llm_enabled:
            raise ValueError("LLM is not enabled. Set LLM_ENABLED=True in config.")
        
        # Build prompt for LLM
        prompt = self._build_extraction_prompt(text, insurer=insurer)
        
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
    
    def _build_extraction_prompt(self, text: str, insurer: Optional[str] = None) -> str:
        """Build prompt for LLM to extract specific benefit pointers"""
        
        # Extract all benefit pointers (no filtering based on insurer)
        pointers_to_extract = self.BENEFIT_POINTERS.copy()
        
        # "Pre-existing and Chronic Conditions" is only for Bupa
        insurer_upper = insurer.upper() if insurer else ""
        if insurer_upper != "BUPA":
            pointers_to_extract = [p for p in pointers_to_extract if p != "Pre-existing and Chronic Conditions"]
        
        pointers_list = "\n".join([f"{i+1}. {pointer}" for i, pointer in enumerate(pointers_to_extract)])
        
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
   - CRITICAL EXTRACTION PRIORITY: If you find "Physician Consultation" or similar consultation-related sections, you MUST look for coverage percentages (e.g., "100% covered") in the SAME ROW, SAME COLUMN, or SAME SECTION. EXTRACT THE COVERAGE PERCENTAGE, NOT the deductible amount or descriptive text. This is the HIGHEST PRIORITY.
   - PRIMARY EXTRACTION METHOD (for special TOB formats - USE THIS FIRST):
     * STEP 1: Search for "Physician Consultation" or similar consultation-related sections (e.g., "Consultation", "Physician Consultation", "Doctor Consultation", "Consultation Services")
     * STEP 2: When you find "Physician Consultation", look in the SAME ROW or SAME SECTION for coverage percentages. The coverage percentage might be:
       - In the same line: "Physician Consultation ... 100% covered"
       - In a separate column (right-aligned): "Physician Consultation" | "100% covered" (common in tables)
       - In the same table row but different column: If "Physician Consultation" is in column 1, check column 2, 3, or the last column for "100% covered"
       - Below the title: "Physician Consultation\n100% covered"
       - With location information: "Within Abu Dhabi - 100% covered, Outside Abu Dhabi - 80% covered"
       - IMPORTANT: In table structures, the coverage percentage is often in the RIGHTMOST column of the same row as "Physician Consultation"
     * STEP 3: Look specifically for these patterns:
       - "100% covered"
       - "Within Abu Dhabi Emirate - 100% covered"
       - "Outside Abu Dhabi Emirate - 80% covered"
       - "Within Abu Dhabi - 100% covered, Outside Abu Dhabi - 80% covered"
       - "Within [Location] - X% covered"
       - "Outside [Location] - Y% covered"
     * STEP 4: If coverage percentage is found, EXTRACT IT DIRECTLY (e.g., "100% covered" or "Within Abu Dhabi - 100% covered, Outside Abu Dhabi - 80% covered")
     * CRITICAL RULES:
       - If you see BOTH deductible text (e.g., "Deductible of AED 50") AND coverage percentage (e.g., "100% covered") in the same section, EXTRACT ONLY THE COVERAGE PERCENTAGE
       - DO NOT extract deductible amounts (e.g., "AED 50 deductible", "Deductible of AED 50")
       - DO NOT extract descriptive text (e.g., "Deductible not applicable for follow up within 7 days")
       - The coverage percentage (e.g., "100% covered") is the REAL VALUE for this pointer, not the deductible
       - Even if deductible text appears first or is more prominent, the coverage percentage takes priority
     * EXAMPLE: If you see:
       "Physician Consultation
        Deductible of AED 50 (Deductible not applicable for follow up within 7 days)
        100% covered"
       Extract: "100% covered" (NOT "Deductible of AED 50 (Deductible not applicable for follow up within 7 days)")
     * If multiple locations are mentioned, extract all of them in the format shown above
   - FALLBACK METHOD (only if NO coverage percentage is found anywhere near "Physician Consultation"):
     * Search for sections with titles like "Out-patient treatment", "Outpatient treatment", "Out Patient Treatment", "Out-Patient Treatment", "Outpatient services", "Out-patient services"
     * Within the Out-patient treatment section, look specifically for "Consultants' fees for consultations" (or similar phrases like "Consultant fees", "Consultation fees", "Consultants fees", "Consultant's fees", "Consultation charges")
     * Extract ONLY the deductible/excess/co-insurance value associated with Consultants' fees for consultations (e.g., "10% Coinsurance up to a maximum ceiling of AED 50", "20% co-insurance up to AED 50", "AED 50 deductible")
     * DO NOT extract the section title or descriptive explanation text
   - Extract: If coverage percentages are found for Physician Consultation, extract those EXACTLY as shown (e.g., "100% covered" or "Within Abu Dhabi - 100% covered, Outside Abu Dhabi - 80% covered"). Otherwise, extract the deductible/excess/co-insurance value from Consultants' fees for consultations (e.g., "10% Coinsurance up to a maximum ceiling of AED 50", "20% co-insurance up to AED 50")

5. CO-PAYMENT ON OUT PATIENT:
   - CRITICAL EXTRACTION PRIORITY: This is an EXCEPTIONAL pointer - you must extract the COVERAGE PERCENTAGE (e.g., "100% covered", "90% covered") from the Diagnostics/Laboratory section, NOT the co-insurance text or co-payment percentage. Extract the coverage percentage that appears in the same section as "Diagnostics" or "Laboratory".
   - PRIMARY EXTRACTION METHOD (USE THIS FIRST):
     * STEP 1: Search for sections mentioning "Diagnostics", "Laboratory", "X-Ray", "MRI", "CT-Scan", "Ultra Sound", "Laboratory tests", "Diagnostic tests", "Specialized investigation", "Scan", "Endoscopies", or similar test/lab-related terms
     * STEP 2: When you find "Diagnostics" or "Laboratory", look in the SAME SECTION or SAME ROW for the COVERAGE PERCENTAGE. The coverage percentage might appear as:
       - "100% covered"
       - "90% covered"
       - "80% covered"
       - In the same line: "Diagnostics (X-Ray, MRI...) ... 100% covered"
       - In a separate column (right-aligned): "Diagnostics (X-Ray, MRI...)" | "100% covered" (common in tables)
       - In the same table row but different column: If "Diagnostics" is in column 1, check column 2, 3, or the last column for "100% covered"
       - IMPORTANT: In table structures, the coverage percentage is often in the RIGHTMOST column of the same row as "Diagnostics" or "Laboratory"
     * STEP 3: EXTRACT THE COVERAGE PERCENTAGE AS IT APPEARS:
       - If the text says "100% covered" → Extract as "100% covered"
       - If the text says "90% covered" → Extract as "90% covered"
       - If the text says "80% covered" → Extract as "80% covered"
       - If the text says "Paid in full" or "Covered" (without percentage) → Extract as "100% covered"
       - If NO coverage percentage is found but "Nil" or "NIL" is explicitly stated → Extract as "Nil"
     * CRITICAL: Extract the COVERAGE PERCENTAGE (e.g., "100% covered", "90% covered"), NOT the co-insurance text (e.g., "10% coinsurance applicable in Cleveland Clinic..."). The coverage percentage is the value for this exceptional pointer.
   - FALLBACK METHOD (only if no coverage percentage is found in Diagnostics/Laboratory section):
     * Search for sections with titles like "Pathology, X-rays, diagnostic tests and therapies", "Pathology, X-rays and diagnostic tests", "Pathology, X-rays, diagnostic tests", or any section that mentions pathology, X-rays, radiology, or diagnostic tests together
     * In the Pathology/X-rays/diagnostic tests section, look for coverage percentages (e.g., "100% covered", "90% covered") or coverage status (e.g., "Paid in full" → "100% covered", "Covered" → "100% covered")
     * DO NOT extract the section title or the descriptive explanation text
     * Extract the coverage percentage as it appears (e.g., "100% covered", "90% covered")
   - Extract: Extract the COVERAGE PERCENTAGE from the Diagnostics/Laboratory section (e.g., "100% covered", "90% covered", "80% covered"). If "Paid in full" or "Covered" is mentioned without percentage, extract as "100% covered". If no coverage percentage is found, extract from the Pathology/X-rays/diagnostic tests section.

6. CO-PAYMENT ON PHARMACY:
   - CRITICAL: This benefit pointer MUST be extracted from the "Out-patient treatment" section (or similar section title like "Outpatient treatment", "Out Patient Treatment", "Out-Patient Treatment"). This is the PRIMARY and PREFERRED source.
   - STEP 1: Search for sections with titles like:
     * "Out-patient treatment"
     * "Outpatient treatment"
     * "Out Patient Treatment"
     * "Out-Patient Treatment"
     * "Outpatient services"
     * "Out-patient services"
     * Any section that mentions outpatient treatment or outpatient services
   - STEP 2: Within the Out-patient treatment section, look specifically for pharmacy/pharmaceutical/medicine-related items (e.g., "Prescribed medicines", "Pharmacy", "Pharmaceuticals", "Prescription drugs", "Medicines", "Drugs")
   - STEP 3: Extract the co-payment value associated with pharmacy/pharmaceutical/medicine items:
     * If the value is "Paid in full" or "Covered" or "Nil" or "NIL" → Extract as "Nil" (meaning no co-payment)
     * If there is a co-payment mentioned (e.g., "20% Co-insurance", "10% Co-pay"), extract the EXACT co-payment percentage or amount
     * DO NOT extract the section title or descriptive explanation text
     * Focus on the specific co-payment value for pharmacy/pharmaceutical/medicine items within the Out-patient treatment section
   - STEP 4: ONLY if NO "Out-patient treatment" section exists or pharmacy/pharmaceutical/medicine co-payment is not found in that section, then fall back to searching for general pharmacy co-payment terms: "Pharmacy Co-pay", "Drug Co-pay", "Medication Co-pay", "Pharmacy Co-insurance", "Prescription Co-pay", "Pharmaceutical Co-pay", "Medicine Co-pay", "Drug Co-insurance", "Pharmacy Cost Share", "Pharmaceuticals Co-Insurance", "Co-Payment on Pharmacy"
   - ALTERNATIVE EXTRACTION METHOD (for special TOB formats - PRIORITIZE THIS WHEN FOUND):
     * IMPORTANT: If you found coverage percentage for "Pharmaceuticals/Drugs Sublimit" (e.g., "100% covered", "90% covered", "80% covered"), then:
       * Calculate the CO-PAYMENT ON PHARMACY as the remaining percentage from 100%
       * Examples:
         - If Pharmaceuticals is "100% covered" → Co-Payment on Pharmacy = "Nil" (no co-payment)
         - If Pharmaceuticals is "90% covered" → Co-Payment on Pharmacy = "10%" (co-payment is 10%)
         - If Pharmaceuticals is "80% covered" → Co-Payment on Pharmacy = "20%" (co-payment is 20%)
       * This is the remaining percentage that the patient pays
       * EXTRACT ONLY THE CO-PAYMENT PERCENTAGE (e.g., "Nil", "10%", "20%") - do not include additional text
   - Extract: ONLY the co-payment value from pharmacy/pharmaceutical/medicine items in the Out-patient treatment section. If "Paid in full" or "Covered" or "Nil" → return "Nil". Otherwise, extract the EXACT co-payment percentage or amount (e.g., "20% Co-Insurance", "10% Co-pay"), OR if that section doesn't exist, extract the general pharmacy co-payment percentage or amount, OR if you found Pharmaceuticals coverage percentage, calculate and extract the remaining percentage as co-payment (e.g., if Pharmaceuticals is "90% covered", extract "10%" or "10% co-payment")

7. PHARMACEUTICALS/DRUGS SUBLIMIT:
   - CRITICAL: This benefit pointer MUST be extracted from the "Out-patient treatment" section (or similar section title like "Outpatient treatment", "Out Patient Treatment", "Out-Patient Treatment"). This is the PRIMARY and PREFERRED source.
   - STEP 1: Search for sections with titles like:
     * "Out-patient treatment"
     * "Outpatient treatment"
     * "Out Patient Treatment"
     * "Out-Patient Treatment"
     * "Outpatient services"
     * "Out-patient services"
     * Any section that mentions outpatient treatment or outpatient services
   - STEP 2: Within the Out-patient treatment section, look specifically for "Prescribed medicines" (or similar phrases like "Prescribed medications", "Prescription medicines", "Prescription medications", "Pharmaceuticals", "Drugs", "Medicines")
   - STEP 3: Extract ONLY the sublimit/limit value associated with Prescribed medicines:
     * Extract ONLY: The limit amount with currency (e.g., "AED 73,450", "AED 50,000 per year", "AED 100,000 membership year")
     * DO NOT extract the section title or descriptive explanation text
     * Focus on the specific limit/sublimit value for Prescribed medicines within the Out-patient treatment section
   - STEP 4: ONLY if NO "Out-patient treatment" section exists or "Prescribed medicines" limit is not found in that section, then fall back to searching for general pharmaceutical sublimit terms: "Drug Sublimit", "Pharmaceutical Sublimit", "Medicine Limit", "Drug Limit", "Pharmacy Limit", "Prescription Limit", "Medication Sublimit", "Pharmaceutical Limit", "Drug Coverage Limit", "Medicine Coverage Limit"
   - ALTERNATIVE EXTRACTION METHOD (for special TOB formats - PRIORITIZE THIS WHEN FOUND):
     * IMPORTANT: If you find sections mentioning "Pharmaceuticals", "Long term medications", "Prescription drugs", "Medicines", "Pharmacy", "Drugs", or similar pharmaceutical-related terms with coverage percentages like:
       - "100% covered"
       - "90% covered"
       - "80% covered"
     * EXTRACT THE COVERAGE PERCENTAGE DIRECTLY (e.g., "100% covered", "90% covered")
     * This is the PREFERRED format for this pointer when found - extract the exact coverage percentage
     * DO NOT extract currency amounts if coverage percentages are found - prioritize the coverage percentage
   - Extract: ONLY the sublimit/limit value from Prescribed medicines in the Out-patient treatment section (e.g., "AED 73,450", "AED 50,000 per year"), OR if that section doesn't exist, extract the general pharmaceutical/drug sublimit amount with currency, OR if you find coverage percentages for Pharmaceuticals, extract those EXACTLY as shown (e.g., "100% covered", "90% covered")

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
    - IMPORTANT: Extract BOTH the limit/coverage amount AND the coverage percentage if mentioned. For example:
      * If TOB shows: "Maximum Annual limit of AED 3,500 Per Person" and "80% covered" → Extract as: "Maximum Annual limit of AED 3,500 Per Person, 80% covered"
      * Include both the limit and the coverage percentage in this field
      * The coverage percentage (e.g., "80% covered") indicates how much is covered by insurance

13. DENTAL - CO-PAYMENT:
    - Look for: "Dental Co-pay", "Dental Co-insurance", "Dental Cost Share", "Dental Co-payment", "Dental Cost Sharing", or percentage coverage statements like "X% covered" (where X% covered means (100-X)% co-payment)
    - Check: Co-payment for dental services
    - CRITICAL: Extract ONLY co-payment for PREVENTIVE and ROUTINE dental treatment. DO NOT include any information about MAJOR dental procedures (major restorative, orthodontic, crowns, bridges, implants, etc.)
    - EXCLUDE: Any mention of "major", "major restorative", "orthodontic", "crowns", "bridges", "implants", "major dental", "complex dental", "dental surgery" - these belong in "Dental - Major" field, NOT here
    - IMPORTANT: If the TOB says "X% covered" (e.g., "80% covered"), this means the user pays (100-X)% as co-payment. Extract the USER'S co-payment percentage, not the coverage percentage. For example:
      * "80% covered" → Extract as "20%" or "20% co-payment" (user pays 20%)
      * "100% covered" → Extract as "Nil" or "0%" (user pays nothing)
      * "70% covered" → Extract as "30%" or "30% co-payment" (user pays 30%)
    - If explicit co-payment is mentioned for preventive/routine treatment (e.g., "20% co-payment", "10% co-insurance"), extract that value directly
    - If the TOB shows multiple co-payments like "100% of preventive treatment, 80% of routine treatment, 50% of major restorative..." → Extract ONLY "100% of preventive treatment, 80% of routine treatment" (exclude the major part)

14. DENTAL - MAJOR:
    - Look for: "Major Dental", "Major Dental Procedures", "Complex Dental", "Dental Surgery", "Major Dental Treatment", "Advanced Dental", "Dental Operations", "Major Dental Work", "Major Restorative", "Orthodontic", "Crowns", "Bridges", "Implants", "Major Restorative Treatment", "Orthodontic Treatment"
    - Check: Major/complex dental procedures, dental surgery coverage, major restorative work, orthodontic treatment
    - IMPORTANT: Extract BOTH the coverage/co-payment information AND the procedure types for major dental work. For example:
      * If TOB shows: "50% of major restorative (such as crowns, bridges or implants)" → Extract as: "50% of major restorative (such as crowns, bridges or implants)"
      * If TOB shows: "50% of major restorative and orthodontic treatment up to the age of 19" → Extract as: "50% of major restorative and orthodontic treatment up to the age of 19"
      * Include the percentage, procedure types, and any age limits or conditions
    - This field should contain ALL information related to major dental procedures, including co-payment percentages specific to major work

15. ALTERNATIVE MEDICINE:
    - Look for: "Alternative Medicine", "Complementary Medicine", "Traditional Medicine", "Ayurveda", "Homeopathy", "Acupuncture", "Chiropractic", "Naturopathy", "Herbal Medicine", "Alternative Therapy", "Complementary Therapy", "Traditional Therapy"
    - Check: All forms of alternative/complementary medicine coverage
    - IMPORTANT: Extract BOTH the limit/sublimit amount AND the coverage percentage if mentioned. Also include any inclusion details. For example:
      * If TOB shows: "(including sessions/consultations up to AED 2,500 Per Person Per Policy Year)" and "100% covered" → Extract as: "Including sessions/consultations up to AED 2,500 Per Person Per Policy Year, 100% covered"
      * Include the limit, any inclusion details (e.g., "including sessions/consultations"), and the coverage percentage in this field
      * The coverage percentage (e.g., "100% covered") indicates how much is covered by insurance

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
    - Look for: "Psychiatry", "Psychiatric Services", "Mental Health", "Mental Health Services", "Psychiatric Treatment", "Psychiatric Care", "Mental Health Care", "Psychiatric Consultation", "Mental Health Treatment", "Psychiatric Therapy", "Behavioral Health", "Psychiatric Treatment (Out-Patient)", "Psychiatric Treatment (In-Patient)", "Psychological Counselling", "Psychiatry and Mental Health"
    - Check: Psychiatry benefits, mental health coverage, psychiatric services limits
    - IMPORTANT: Extract BOTH the limit/maximum amount AND the coverage percentage if mentioned. Also include any inclusion details. For example:
      * If TOB shows: "(Including Mental Health counselling)", "(Maximum Limit Per Person Per Year of AED 10,000)", and "100% covered" or "80% covered" → Extract as: "Including Mental Health counselling, Maximum Limit Per Person Per Year of AED 10,000, 100% covered" (or "80% covered" if that's what's shown)
      * If multiple coverage percentages are shown (e.g., "100% covered" and "80% covered"), extract the primary one or the one that appears first/main
      * Include the limit, any inclusion details (e.g., "Including Mental Health counselling"), and the coverage percentage in this field
      * The coverage percentage (e.g., "100% covered", "80% covered") indicates how much is covered by insurance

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
    - Look for: "Optical", "Vision Care", "Eye Care", "Optical Services", "Vision Services", "Eye Services", "Optical Benefits", "Vision Benefits", "Eye Care Benefits", "Optical Coverage", "Vision Coverage"
    - Check: General optical/vision care benefits
    - IMPORTANT: If Optical benefit is NOT found in the TOB document, return "Not Covered" (NOT null). Only return null if explicitly stated as "not covered" or "excluded" in the document.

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
   - Extract: The EXACT description of coverage for pre-existing and chronic conditions, including any limits, conditions, or restrictions. Examples:
     * If in table: Extract the exact text from the table cell
     * If in paragraph: Extract the complete paragraph or relevant sentences
     * If not excluded: Extract as "Covered" or "Fully Covered" if explicitly stated, or extract the exact wording
     * Common formats: "Any treatment for a pre-existing condition... is covered", "Pre-existing conditions are covered as part of normal benefits", "Covered up to the benefit limit", etc.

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
            "outpatient_physiotherapy": self._convert_to_string(result.get("outpatient_physiotherapy")),
            "pre_existing_and_chronic_conditions": self._convert_to_string(result.get("pre_existing_and_chronic_conditions"))
        }
        
        # Simplify pre-existing and chronic conditions text
        if normalized.get("pre_existing_and_chronic_conditions"):
            normalized["pre_existing_and_chronic_conditions"] = self._simplify_pre_existing_conditions(
                normalized["pre_existing_and_chronic_conditions"]
            )
        
        # POST-PROCESSING: Calculate Co-Payment on Pharmacy from Pharmaceuticals coverage percentage
        # If Pharmaceuticals has coverage percentage (e.g., "90% covered"), calculate co-payment as remaining percentage
        pharmaceuticals = normalized.get("pharmaceuticals_drugs_sublimit")
        if pharmaceuticals and isinstance(pharmaceuticals, str):
            # Check if Pharmaceuticals contains coverage percentage
            coverage_match = re.search(r'(\d+)%\s*covered', pharmaceuticals, re.IGNORECASE)
            if coverage_match:
                coverage_pct = int(coverage_match.group(1))
                co_payment_pct = 100 - coverage_pct
                if co_payment_pct == 0:
                    calculated_co_pay = "Nil"
                else:
                    calculated_co_pay = f"{co_payment_pct}%"
                
                # Always calculate and set Co-Payment on Pharmacy from Pharmaceuticals coverage percentage
                # This is a derived field based on Pharmaceuticals coverage
                current_pharmacy_co_pay = normalized.get("co_payment_on_pharmacy")
                # If not already set or if it's a provider-specific condition (e.g., "10% coinsurance applicable in Cleveland Clinic...")
                # Replace it with the calculated value from Pharmaceuticals
                if not current_pharmacy_co_pay or current_pharmacy_co_pay in [None, "null", "", "None"]:
                    normalized["co_payment_on_pharmacy"] = calculated_co_pay
                    print(f"DEBUG: Calculated Co-Payment on Pharmacy from Pharmaceuticals coverage: {coverage_pct}% covered → {calculated_co_pay} co-payment")
                elif "coinsurance applicable" in current_pharmacy_co_pay.lower() or "for other providers" in current_pharmacy_co_pay.lower():
                    # If it contains provider-specific conditions, replace with calculated value
                    normalized["co_payment_on_pharmacy"] = calculated_co_pay
                    print(f"DEBUG: Replaced provider-specific Co-Payment on Pharmacy with calculated value from Pharmaceuticals: {coverage_pct}% covered → {calculated_co_pay} co-payment")
        
        # POST-PROCESSING: Clean up Deductible/Excess on Consultation
        # If it contains deductible amounts or descriptive text instead of coverage percentages, try to detect and warn
        deductible_excess = normalized.get("deductible_excess_on_consultation")
        if deductible_excess and isinstance(deductible_excess, str):
            # Check if it contains deductible amounts (e.g., "AED 50", "AED 50 deductible")
            deductible_pattern = r'AED\s*\d+|deductible\s*of\s*AED\s*\d+'
            if re.search(deductible_pattern, deductible_excess, re.IGNORECASE):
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
                    # Contains deductible but no coverage percentage - this is wrong, log warning
                    print(f"WARNING: Deductible/Excess on Consultation contains deductible amount but no coverage percentage: {deductible_excess}")
                    print(f"WARNING: The LLM should have extracted a coverage percentage (e.g., '100% covered') from the 'Physician Consultation' section instead of the deductible amount. Please check the PDF to ensure the coverage percentage exists in the same row/section as 'Physician Consultation'.")
        
        # POST-PROCESSING: Co-Payment on Out Patient - This is an EXCEPTIONAL pointer
        # We extract the COVERAGE PERCENTAGE (e.g., "100% covered", "90% covered") from Diagnostics/Laboratory section
        # The LLM should have already extracted the coverage percentage based on the updated prompt
        # Only normalize simple cases like "Paid in full" or "Covered" (without percentage) to "100% covered"
        co_payment_out_patient = normalized.get("co_payment_on_out_patient")
        if co_payment_out_patient and isinstance(co_payment_out_patient, str):
            co_payment_lower = co_payment_out_patient.lower().strip()
            # Normalize simple coverage statements without percentage to "100% covered"
            if co_payment_lower in ["paid in full", "covered"]:
                normalized["co_payment_on_out_patient"] = "100% covered"
                print(f"DEBUG: Normalized Co-Payment on Out Patient: '{co_payment_out_patient}' → '100% covered'")
            # If it contains co-insurance text instead of coverage percentage, try to find coverage percentage
            elif "coinsurance" in co_payment_lower or "co-insurance" in co_payment_lower:
                # This might be the co-insurance text, not the coverage percentage - log warning
                print(f"WARNING: Co-Payment on Out Patient contains co-insurance text instead of coverage percentage: {co_payment_out_patient}")
                print(f"WARNING: The LLM should extract the coverage percentage (e.g., '100% covered') from the Diagnostics/Laboratory section, not the co-insurance text.")
            # Otherwise, keep the value as extracted (should be coverage percentage like "100% covered")
        
        # Normalize Co-Payment on Pharmacy: "Paid in full", "Covered", "Nil", "NIL" should be converted to "Nil"
        if normalized.get("co_payment_on_pharmacy"):
            pharmacy_co_pay = normalized["co_payment_on_pharmacy"]
            if isinstance(pharmacy_co_pay, str):
                pharmacy_co_pay_lower = pharmacy_co_pay.lower().strip()
                # If it says "Paid in full" or "Covered" or "Nil", it means no co-payment
                if pharmacy_co_pay_lower in ["paid in full", "covered", "nil", "nil co-insurance", "nil co-pay", "nil co-payment", "no co-payment", "no co-pay"]:
                    normalized["co_payment_on_pharmacy"] = "Nil"
        
        # Normalize Dental - Co-Payment: Convert "X% covered" to co-payment percentage (user's share) and remove major-related information
        if normalized.get("dental_co_payment"):
            dental_co_pay = normalized["dental_co_payment"]
            if isinstance(dental_co_pay, str):
                dental_co_pay_lower = dental_co_pay.lower().strip()
                
                # Remove major-related information from Dental - Co-Payment
                # Look for patterns like ", 50% of major", ", major restorative", "orthodontic", etc.
                # Split by common separators and filter out major-related parts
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
                
                cleaned_value = dental_co_pay
                for pattern in major_keywords:
                    cleaned_value = re.sub(pattern, '', cleaned_value, flags=re.IGNORECASE)
                
                # Clean up any trailing commas, spaces, or "and" at the end
                cleaned_value = re.sub(r',\s*$', '', cleaned_value)
                cleaned_value = re.sub(r'\s+and\s*$', '', cleaned_value)
                cleaned_value = cleaned_value.strip()
                
                if cleaned_value and cleaned_value != dental_co_pay:
                    # If we removed major information, update the value
                    normalized["dental_co_payment"] = cleaned_value
                    dental_co_pay = cleaned_value
                    dental_co_pay_lower = dental_co_pay.lower().strip()
                
                # Check if it's in "X% covered" format
                covered_match = re.search(r'(\d+)%\s*covered', dental_co_pay_lower)
                if covered_match:
                    coverage_percent = int(covered_match.group(1))
                    co_payment_percent = 100 - coverage_percent
                    if co_payment_percent == 0:
                        normalized["dental_co_payment"] = "Nil"
                    else:
                        normalized["dental_co_payment"] = f"{co_payment_percent}%"
                # If it says "100% covered", "Paid in full", "Covered", "Nil", it means no co-payment
                elif dental_co_pay_lower in ["100% covered", "paid in full", "covered", "nil", "nil co-insurance", "nil co-pay", "nil co-payment", "no co-payment", "no co-pay", "0%"]:
                    normalized["dental_co_payment"] = "Nil"
        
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

