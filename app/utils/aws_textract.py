"""
AWS Textract integration for document parsing
"""
import boto3
from typing import Dict, Any, List, Optional
from pathlib import Path
import json
import re
from app.config import settings


class TextractParser:
    """AWS Textract document parser"""
    
    def __init__(self):
        """Initialize AWS Textract client"""
        self.client = None
        self._initialize_client()
    
    def _initialize_client(self):
        """Initialize AWS Textract client with credentials from Secrets Manager or direct config"""
        try:
            # Priority 1: Use Secrets Manager if ARN is provided
            if settings.AWS_SECRETS_MANAGER_ARN:
                credentials = self._get_credentials_from_secrets_manager()
                if credentials:
                    self.client = boto3.client(
                        'textract',
                        region_name=settings.AWS_REGION,
                        aws_access_key_id=credentials.get('AWS_ACCESS_KEY_ID'),
                        aws_secret_access_key=credentials.get('AWS_SECRET_ACCESS_KEY')
                    )
                    return
            
            # Priority 2: Use direct credentials from config
            if settings.AWS_ACCESS_KEY_ID and settings.AWS_SECRET_ACCESS_KEY:
                self.client = boto3.client(
                    'textract',
                    region_name=settings.AWS_REGION,
                    aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
                    aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY
                )
                return
            
            # Priority 3: Try default credentials (IAM role, environment variables, etc.)
            self.client = boto3.client('textract', region_name=settings.AWS_REGION)
            
        except Exception as e:
            print(f"Warning: Could not initialize Textract client: {e}")
            self.client = None
    
    def _get_credentials_from_secrets_manager(self) -> Optional[Dict[str, str]]:
        """Retrieve AWS credentials from Secrets Manager"""
        try:
            # Try to use direct credentials first if available (faster)
            if settings.AWS_ACCESS_KEY_ID and settings.AWS_SECRET_ACCESS_KEY:
                # Direct credentials are available, skip Secrets Manager
                return None
            
            # Only try Secrets Manager if direct credentials are not available
            secrets_client = boto3.client(
                'secretsmanager',
                region_name=settings.AWS_REGION
            )
            
            response = secrets_client.get_secret_value(
                SecretId=settings.AWS_SECRETS_MANAGER_ARN
            )
            
            # Parse the secret (could be JSON string or plain text)
            secret_string = response.get('SecretString', '')
            
            try:
                # Try parsing as JSON
                secret_data = json.loads(secret_string)
                return {
                    'AWS_ACCESS_KEY_ID': secret_data.get('AWS_ACCESS_KEY_ID') or secret_data.get('access_key_id'),
                    'AWS_SECRET_ACCESS_KEY': secret_data.get('AWS_SECRET_ACCESS_KEY') or secret_data.get('secret_access_key')
                }
            except json.JSONDecodeError:
                # If not JSON, assume it's a plain text format
                # You may need to adjust this based on your secret format
                lines = secret_string.strip().split('\n')
                credentials = {}
                for line in lines:
                    if '=' in line:
                        key, value = line.split('=', 1)
                        credentials[key.strip()] = value.strip()
                return credentials if credentials else None
                
        except Exception as e:
            # Silently fail - will fall back to direct credentials
            # Only print if direct credentials are also not available
            if not (settings.AWS_ACCESS_KEY_ID and settings.AWS_SECRET_ACCESS_KEY):
                print(f"Error retrieving credentials from Secrets Manager: {e}")
            return None
    
    def analyze_document(self, file_path: str) -> Dict[str, Any]:
        """
        Analyze document using AWS Textract
        
        Returns extracted text and structured data
        
        Note: AWS Textract only supports: PDF, PNG, JPEG, TIFF
        Only valid PDFs that work with Textract are accepted.
        """
        if not self.client:
            raise ValueError("AWS Textract client not initialized. Check AWS credentials.")
        
        file_ext = Path(file_path).suffix.lower()
        
        # Validate file format - AWS Textract only supports specific formats
        supported_formats = ['.pdf', '.png', '.jpg', '.jpeg', '.tiff', '.tif']
        if file_ext not in supported_formats:
            raise ValueError(
                f"Unsupported document format: {file_ext}. "
                f"AWS Textract only supports: {', '.join(supported_formats)}. "
                f"Please convert DOCX/XLSX files to PDF first."
            )
        
        # For PDFs, validate basic structure (but allow image-based PDFs since Textract can OCR them)
        if file_ext == '.pdf':
            # Basic validation: check PDF header, encryption, and corruption
            # Note: We allow image-based PDFs because Textract can process them via OCR
            try:
                import fitz  # PyMuPDF
                pdf_doc = fitz.open(file_path)
                
                if pdf_doc.is_encrypted:
                    pdf_doc.close()
                    raise ValueError(
                        "PDF file is password-protected or encrypted. "
                        "AWS Textract cannot process encrypted PDFs. "
                        "Please remove password protection and try again."
                    )
                
                if len(pdf_doc) == 0:
                    pdf_doc.close()
                    raise ValueError("PDF file has no pages")
                
                pdf_doc.close()
            except ImportError:
                # If PyMuPDF not available, do minimal validation
                # Check PDF header and basic structure
                with open(file_path, 'rb') as f:
                    header = f.read(4)
                    if not header.startswith(b'%PDF'):
                        raise ValueError("File does not appear to be a valid PDF (missing PDF header)")
            except Exception as e:
                error_str = str(e)
                if "encrypted" in error_str.lower() or "password" in error_str.lower():
                    raise ValueError(error_str)
                # For other errors, allow it - Textract might still be able to process it
                print(f"DEBUG: PDF validation warning (but allowing): {error_str}")
        
        # Read file
        with open(file_path, 'rb') as document:
            file_bytes = document.read()
        
        # Check file size (AWS Textract has limits)
        file_size_mb = len(file_bytes) / (1024 * 1024)
        if file_size_mb > 500:  # AWS Textract limit is 500MB for synchronous calls
            raise ValueError(
                f"File size ({file_size_mb:.2f}MB) exceeds AWS Textract limit of 500MB. "
                f"Please use a smaller file or split the document."
            )
        
        if len(file_bytes) < 3:  # Minimum file size check
            raise ValueError("File is too small to be a valid document.")
        
        try:
            # Try standard analysis first (without QUERIES) to avoid potential issues
            # QUERIES feature might have stricter format requirements
            try:
                print(f"DEBUG: Attempting AWS Textract analysis (standard mode)...")
                response = self.client.analyze_document(
                    Document={'Bytes': file_bytes},
                    FeatureTypes=['TABLES', 'FORMS']
                )
                print(f"DEBUG: AWS Textract analysis successful (standard mode)")
            except Exception as standard_error:
                error_str = str(standard_error)
                print(f"DEBUG: Standard analysis failed: {error_str}")
                
                # For PDFs try to fix/re-save the document before any heavy fallbacks
                if file_ext == '.pdf':
                    try:
                        fixed_pdf_path = self._fix_pdf_format(file_path)
                        if fixed_pdf_path:
                            print(f"DEBUG: Retrying AWS Textract with fixed PDF: {fixed_pdf_path}")
                            with open(fixed_pdf_path, 'rb') as fixed_doc:
                                fixed_bytes = fixed_doc.read()
                            try:
                                response = self.client.analyze_document(
                                    Document={'Bytes': fixed_bytes},
                                    FeatureTypes=['TABLES', 'FORMS']
                                )
                                print("DEBUG: AWS Textract analysis successful after PDF fix")
                                extracted_data = self._parse_textract_response(response)
                                return {
                                    "status": "success",
                                    "extraction_method": "aws_textract_fixed_pdf",
                                    "raw_text": extracted_data.get("text", ""),
                                    "tables": extracted_data.get("tables", []),
                                    "forms": extracted_data.get("forms", []),
                                    "queries": extracted_data.get("queries", []),
                                    "blocks": extracted_data.get("blocks", []),
                                    "metadata": {
                                        "file_path": file_path,
                                        "file_type": file_ext,
                                        "pdf_fixed": True
                                    }
                                }
                            except Exception as fixed_error:
                                print(f"DEBUG: Textract still failed after PDF fix: {fixed_error}")
                    except Exception as fix_error:
                        print(f"DEBUG: PDF fix step failed: {fix_error}")
                
                # If it's an unsupported format error for PDF, reject it (no fallbacks)
                if file_ext == '.pdf' and ("UnsupportedDocumentException" in error_str or "unsupported document format" in error_str.lower()):
                    error_detail = f"PDF file is not compatible with AWS Textract. "
                    error_detail += f"AWS Error: {error_str}. "
                    error_detail += f"The PDF may be in an unsupported format, corrupted, or have structural issues. "
                    error_detail += f"Please ensure the PDF is a valid, unencrypted PDF file. "
                    error_detail += f"Try re-saving the PDF as a standard PDF using Adobe Acrobat or Microsoft Print to PDF."
                    raise ValueError(error_detail)
                
                # If it's an unsupported format error for other formats, don't try QUERIES
                if "UnsupportedDocumentException" in error_str or "unsupported document format" in error_str.lower():
                    raise standard_error
                
                # If standard fails for other reasons and QUERIES is enabled, try with QUERIES
                if settings.AWS_TEXTRACT_USE_QUERIES:
                    try:
                        print(f"DEBUG: Attempting AWS Textract analysis with QUERIES feature...")
                        response = self.client.analyze_document(
                            Document={'Bytes': file_bytes},
                            FeatureTypes=['TABLES', 'FORMS', 'QUERIES'],
                            QueriesConfig={
                                'Queries': [
                                    {
                                        'Text': 'What is the annual limit?',
                                        'Alias': 'ANNUAL_LIMIT'
                                    },
                                    {
                                        'Text': 'What is the co-pay percentage?',
                                        'Alias': 'COPAY'
                                    },
                                    {
                                        'Text': 'What is the deductible amount?',
                                        'Alias': 'DEDUCTIBLE'
                                    },
                                    {
                                        'Text': 'What is the area of coverage?',
                                        'Alias': 'COVERAGE_AREA'
                                    },
                                    {
                                        'Text': 'What are the dental benefits?',
                                        'Alias': 'DENTAL'
                                    },
                                    {
                                        'Text': 'What are the maternity benefits?',
                                        'Alias': 'MATERNITY'
                                    },
                                    {
                                        'Text': 'What are the network details?',
                                        'Alias': 'NETWORK'
                                    }
                                ]
                            }
                        )
                        print(f"DEBUG: AWS Textract analysis successful (with QUERIES)")
                    except Exception as query_error:
                        # If QUERIES also fails, raise the original standard error
                        print(f"DEBUG: QUERIES analysis also failed: {str(query_error)}")
                        raise standard_error
                else:
                    raise standard_error
            
            # Extract text and structure
            extracted_data = self._parse_textract_response(response)
            
            return {
                "status": "success",
                "extraction_method": "aws_textract",
                "raw_text": extracted_data.get("text", ""),
                "tables": extracted_data.get("tables", []),
                "forms": extracted_data.get("forms", []),
                "queries": extracted_data.get("queries", []),
                "blocks": extracted_data.get("blocks", []),
                "metadata": {
                    "file_path": file_path,
                    "file_type": file_ext
                }
            }
            
        except Exception as e:
            error_str = str(e)
            error_type = type(e).__name__
            
            # Log the full error for debugging
            print(f"DEBUG: AWS Textract Error Type: {error_type}")
            print(f"DEBUG: AWS Textract Error Message: {error_str}")
            print(f"DEBUG: File extension: {file_ext}")
            print(f"DEBUG: File size: {len(file_bytes)} bytes ({len(file_bytes)/(1024*1024):.2f} MB)")
            
            # Try to extract AWS error details from boto3 error response
            aws_error_code = None
            aws_error_message = None
            if hasattr(e, 'response'):
                try:
                    error_response = e.response.get('Error', {})
                    aws_error_code = error_response.get('Code', 'Unknown')
                    aws_error_message = error_response.get('Message', str(e))
                except:
                    pass
            
            if aws_error_code:
                print(f"DEBUG: AWS Error Code: {aws_error_code}")
            if aws_error_message:
                print(f"DEBUG: AWS Error Message: {aws_error_message}")
            
            # Check for specific AWS errors and provide helpful messages
            if "UnsupportedDocumentException" in error_str or "unsupported document format" in error_str.lower() or (aws_error_code and "UnsupportedDocumentException" in aws_error_code):
                # Build detailed error message
                error_detail = f"Unsupported document format. AWS Textract only supports: PDF, PNG, JPEG, TIFF. "
                error_detail += f"Your file extension is: {file_ext}. "
                error_detail += f"File size: {len(file_bytes)/(1024*1024):.2f} MB. "
                if aws_error_code:
                    error_detail += f"AWS Error Code: {aws_error_code}. "
                if aws_error_message:
                    error_detail += f"AWS Message: {aws_error_message}. "
                error_detail += (
                    f"Please ensure the file is a valid {file_ext.upper()} file. "
                    f"Common issues: password-protected PDFs, corrupted files, PDFs with embedded files, "
                    f"or PDFs in unsupported variants (like PDF/A-3). "
                    f"Try re-saving the PDF as a standard PDF 1.4 or later using Adobe Acrobat or Microsoft Print to PDF."
                )
                
                raise ValueError(error_detail)
            elif "InvalidParameterException" in error_str:
                raise ValueError(
                    f"Invalid file parameter: {error_str}. "
                    f"Please check that the file is not corrupted and is in a supported format."
                )
            elif "InvalidS3ObjectException" in error_str:
                raise ValueError(
                    f"Invalid file object: {error_str}. "
                    f"The file may be corrupted or in an unsupported format."
                )
            elif "ThrottlingException" in error_str or "ServiceQuotaExceededException" in error_str:
                raise ValueError(
                    f"AWS Textract service limit exceeded: {error_str}. "
                    f"Please try again in a few moments."
                )
            else:
                raise Exception(f"Textract analysis failed: {error_str} (Type: {error_type})")
    
    def _extract_with_llm(self, file_path: str) -> Dict[str, Any]:
        """
        Extract text directly from PDF and use LLM for intelligent extraction
        This is much faster than image conversion and more intelligent than OCR
        """
        print(f"DEBUG: Extracting text from PDF using PyMuPDF...")
        
        # Extract text directly from PDF
        try:
            import fitz  # PyMuPDF
        except ImportError:
            raise ValueError(
                "PyMuPDF is required for direct text extraction. "
                "Install with: pip install PyMuPDF"
            )
        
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
        
        print(f"DEBUG: Extracted {len(combined_text)} characters from {total_pages} pages")
        print(f"DEBUG: Using LLM for intelligent extraction and analysis...")
        
        # Use LLM to extract structured information
        try:
            llm_result = self._extract_benefits_with_llm(combined_text)
            
            return {
                "status": "success",
                "extraction_method": "llm_extraction",  # Fast and intelligent
                "raw_text": combined_text,
                "forms": llm_result.get("forms", []),
                "tables": llm_result.get("tables", []),
                "queries": llm_result.get("queries", {}),
                "benefits": llm_result.get("benefits", []),
                "metadata": {
                    "file_path": file_path,
                    "file_type": ".pdf",
                    "total_pages": total_pages,
                    "extraction_method": "llm",
                    "text_length": len(combined_text)
                }
            }
        except Exception as llm_error:
            # If LLM fails, return raw text at least
            print(f"DEBUG: LLM extraction failed: {str(llm_error)}. Returning raw text.")
            return {
                "status": "success",
                "extraction_method": "direct_text_extraction",
                "raw_text": combined_text,
                "forms": [],
                "tables": [],
                "queries": {},
                "benefits": [],
                "metadata": {
                    "file_path": file_path,
                    "file_type": ".pdf",
                    "total_pages": total_pages,
                    "extraction_method": "direct_text",
                    "text_length": len(combined_text)
                }
            }
    
    def _extract_benefits_with_llm(self, text: str) -> Dict[str, Any]:
        """
        Use LLM to extract structured information from PDF text
        """
        llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        llm_enabled = getattr(settings, 'LLM_ENABLED', True)
        
        if not llm_enabled:
            raise ValueError("LLM is not enabled. Set LLM_ENABLED=True in config.")
        
        # Build prompt for LLM
        prompt = f"""You are an expert at extracting structured information from health insurance Terms of Business (TOB) documents.

Extract the following information from the TOB document text below:

1. **Benefits** - List all benefits with their details:
   - Benefit name
   - Annual limit (if specified)
   - Co-pay percentage or amount
   - Deductible amount
   - Area of coverage
   - Any additional details

2. **Forms/Key-Value Pairs** - Extract important key-value pairs like:
   - Annual Limit: $X
   - Co-Pay: Y%
   - Deductible: $Z
   - Network: [name]
   - etc.

3. **Tables** - If there are benefit tables, extract them in structured format

4. **Queries** - Answer these specific questions:
   - What is the annual limit?
   - What is the co-pay percentage?
   - What is the deductible amount?
   - What is the area of coverage?
   - What are the dental benefits?
   - What are the maternity benefits?
   - What are the network details?

TOB Document Text:
{text[:8000]}  # Limit to avoid token limits

Return your analysis in JSON format:
{{
    "benefits": [
        {{
            "benefit_name": "Annual Limit",
            "limit": "USD 5,000,000",
            "co_pay": null,
            "deductible": null,
            "area_of_coverage": "Worldwide",
            "additional_details": "..."
        }}
    ],
    "forms": [
        {{"key": "Annual Limit", "value": "USD 5,000,000"}},
        {{"key": "Co-Pay", "value": "20%"}}
    ],
    "tables": [],
    "queries": {{
        "What is the annual limit?": "USD 5,000,000",
        "What is the co-pay percentage?": "20%"
    }}
}}
"""
        
        try:
            if llm_provider == 'openai':
                return self._call_openai_llm(prompt)
            elif llm_provider == 'anthropic':
                return self._call_anthropic_llm(prompt)
            else:
                raise ValueError(f"LLM provider {llm_provider} not supported")
        except Exception as e:
            raise ValueError(f"LLM extraction failed: {str(e)}")
    
    def _call_openai_llm(self, prompt: str) -> Dict[str, Any]:
        """Call OpenAI for text extraction"""
        try:
            import openai
            api_key = getattr(settings, 'OPENAI_API_KEY', None)
            if not api_key:
                raise ValueError("OPENAI_API_KEY not set")
            
            client = openai.OpenAI(api_key=api_key)
            model = getattr(settings, 'OPENAI_MODEL', 'gpt-4-turbo-preview')
            
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": "You are an expert at extracting structured information from health insurance documents. Always return valid JSON."},
                    {"role": "user", "content": prompt}
                ],
                temperature=0.1,  # Low temperature for accurate extraction
                response_format={"type": "json_object"}
            )
            
            result = json.loads(response.choices[0].message.content)
            return result
        except Exception as e:
            raise ValueError(f"OpenAI API call failed: {str(e)}")
    
    def _call_anthropic_llm(self, prompt: str) -> Dict[str, Any]:
        """Call Anthropic Claude for text extraction"""
        try:
            import anthropic
            api_key = getattr(settings, 'ANTHROPIC_API_KEY', None)
            if not api_key:
                raise ValueError("ANTHROPIC_API_KEY not set")
            
            client = anthropic.Anthropic(api_key=api_key)
            model = getattr(settings, 'ANTHROPIC_MODEL', 'claude-3-opus-20240229')
            
            response = client.messages.create(
                model=model,
                max_tokens=4000,
                temperature=0.1,
                messages=[
                    {"role": "user", "content": prompt}
                ]
            )
            
            content = response.content[0].text
            result = json.loads(content)
            return result
        except Exception as e:
            raise ValueError(f"Anthropic API call failed: {str(e)}")
    
    def _fix_pdf_format(self, file_path: str) -> Optional[str]:
        """
        Try to fix PDF format by re-saving it in a standard format using PyMuPDF
        Returns path to fixed PDF if successful, None otherwise
        """
        try:
            import fitz  # PyMuPDF
            import tempfile
            import os
            
            print(f"DEBUG: Attempting to fix PDF format using PyMuPDF...")
            
            # Open PDF
            pdf_document = fitz.open(file_path)
            
            # Create a new PDF in standard format
            temp_dir = tempfile.gettempdir()
            fixed_pdf_path = os.path.join(temp_dir, f"fixed_pdf_{os.urandom(8).hex()}.pdf")
            
            # Create new PDF document
            new_pdf = fitz.open()
            
            # Copy all pages to new PDF
            for page_num in range(len(pdf_document)):
                page = pdf_document[page_num]
                new_pdf.insert_pdf(pdf_document, from_page=page_num, to_page=page_num)
            
            # Save in standard PDF 1.4 format (compatible with AWS Textract)
            new_pdf.save(fixed_pdf_path, garbage=4, deflate=True, clean=True)
            new_pdf.close()
            pdf_document.close()
            
            print(f"DEBUG: PDF fixed and saved to: {fixed_pdf_path}")
            return fixed_pdf_path
            
        except ImportError:
            print(f"DEBUG: PyMuPDF not available for PDF fixing")
            return None
        except Exception as e:
            print(f"DEBUG: PDF fix failed: {str(e)}")
            return None
    
    def _analyze_pdf_async(self, file_path: str) -> Dict[str, Any]:
        """
        Use AWS Textract async API (StartDocumentAnalysis) which might handle PDFs better
        This is faster than image conversion but requires polling
        """
        import time
        
        print(f"DEBUG: Using AWS Textract async API (StartDocumentAnalysis)...")
        
        # Read file
        with open(file_path, 'rb') as document:
            file_bytes = document.read()
        
        # Start async analysis
        try:
            response = self.client.start_document_analysis(
                Document={'Bytes': file_bytes},
                FeatureTypes=['TABLES', 'FORMS']
            )
            
            job_id = response['JobId']
            print(f"DEBUG: Started async job: {job_id}")
            
            # Poll for completion (max 5 minutes)
            max_wait_time = 300  # 5 minutes
            start_time = time.time()
            poll_interval = 2  # Check every 2 seconds
            
            while True:
                if time.time() - start_time > max_wait_time:
                    raise ValueError("Async job timed out after 5 minutes")
                
                status_response = self.client.get_document_analysis(JobId=job_id)
                status = status_response['JobStatus']
                
                if status == 'SUCCEEDED':
                    print(f"DEBUG: Async job completed successfully")
                    # Parse the response
                    extracted_data = self._parse_textract_response(status_response)
                    return {
                        "status": "success",
                        "extraction_method": "aws_textract_async",
                        "raw_text": extracted_data.get("text", ""),
                        "tables": extracted_data.get("tables", []),
                        "forms": extracted_data.get("forms", []),
                        "queries": extracted_data.get("queries", []),
                        "blocks": extracted_data.get("blocks", []),
                        "metadata": {
                            "file_path": file_path,
                            "file_type": ".pdf",
                            "async_job_id": job_id
                        }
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
            error_str = str(e)
            if "UnsupportedDocumentException" in error_str:
                raise ValueError("Async API also rejected the PDF format")
            raise ValueError(f"Async analysis failed: {error_str}")
    
    def _analyze_pdf_as_images(self, file_path: str, fast_mode: bool = False) -> Dict[str, Any]:
        """
        Convert PDF pages to images and analyze each image with AWS Textract
        This is a fallback method when direct PDF analysis fails
        
        Uses PyMuPDF (fitz) first (no external dependencies), falls back to pdf2image if needed
        """
        import tempfile
        import os
        import io
        
        print(f"DEBUG: Converting PDF pages to images...")
        
        images = []
        conversion_method = None
        
        # Try PyMuPDF first (no external dependencies, works on Windows)
        try:
            import fitz  # PyMuPDF
            print(f"DEBUG: Using PyMuPDF for PDF to image conversion...")
            
            pdf_document = fitz.open(file_path)
            total_pages = len(pdf_document)
            
            # Use lower DPI in fast mode for speed (150 DPI vs 300 DPI)
            dpi = 150 if fast_mode else 300
            print(f"DEBUG: Converting at {dpi} DPI ({'fast mode' if fast_mode else 'quality mode'})...")
            
            for page_num in range(total_pages):
                page = pdf_document[page_num]
                # Render page to image
                mat = fitz.Matrix(dpi/72, dpi/72)
                pix = page.get_pixmap(matrix=mat)
                
                # Convert to PIL Image
                from PIL import Image
                img_data = pix.tobytes("png")
                image = Image.open(io.BytesIO(img_data))
                images.append(image)
            
            pdf_document.close()
            conversion_method = "PyMuPDF"
            print(f"DEBUG: Successfully converted {len(images)} pages using PyMuPDF")
            
        except ImportError:
            # PyMuPDF not available, try pdf2image
            print(f"DEBUG: PyMuPDF not available, trying pdf2image...")
            try:
                from pdf2image import convert_from_path
                images = convert_from_path(file_path, dpi=300, fmt='png')
                conversion_method = "pdf2image"
                print(f"DEBUG: Successfully converted {len(images)} pages using pdf2image")
            except ImportError:
                raise ValueError(
                    "PDF to image conversion requires either PyMuPDF or pdf2image. "
                    "Install with: pip install PyMuPDF (recommended, no external deps) "
                    "or pip install pdf2image (requires poppler-utils)"
                )
            except Exception as e:
                error_msg = str(e)
                if "poppler" in error_msg.lower() or "Unable to get page count" in error_msg:
                    raise ValueError(
                        "pdf2image requires poppler-utils. "
                        "Install PyMuPDF instead (no external deps): pip install PyMuPDF, "
                        "or install poppler: Windows - https://github.com/oschwartz10612/poppler-windows/releases, "
                        "Linux - sudo apt-get install poppler-utils, Mac - brew install poppler"
                    )
                raise ValueError(f"Failed to convert PDF to images: {error_msg}")
        except Exception as e:
            raise ValueError(f"Failed to convert PDF to images with PyMuPDF: {str(e)}")
        
        if not images:
            raise ValueError("PDF conversion produced no images")
        
        print(f"DEBUG: Converted {len(images)} pages to images using {conversion_method}. Processing with AWS Textract...")
        
        # Process each page image with Textract
        all_text = []
        all_forms = []
        all_tables = []
        all_queries = []
        all_blocks = []
        
        temp_dir = tempfile.gettempdir()
        
        try:
            for page_num, image in enumerate(images, 1):
                print(f"DEBUG: Processing page {page_num}/{len(images)}...")
                
                # Save image to temporary file
                temp_image_path = os.path.join(temp_dir, f"textract_page_{page_num}_{os.urandom(4).hex()}.png")
                image.save(temp_image_path, 'PNG')
                
                try:
                    # Read image bytes
                    with open(temp_image_path, 'rb') as img_file:
                        image_bytes = img_file.read()
                    
                    # Analyze image with Textract
                    response = self.client.analyze_document(
                        Document={'Bytes': image_bytes},
                        FeatureTypes=['TABLES', 'FORMS']
                    )
                    
                    # Parse response
                    parsed_data = self._parse_textract_response(response)
                    
                    # Combine results
                    page_text = parsed_data.get("text", "")
                    if page_text:
                        all_text.append(f"--- Page {page_num} ---\n{page_text}")
                    
                    # Combine forms, tables, queries, blocks
                    page_forms = parsed_data.get("forms", [])
                    if page_forms:
                        for form in page_forms:
                            form['page'] = page_num
                        all_forms.extend(page_forms)
                    
                    page_tables = parsed_data.get("tables", [])
                    if page_tables:
                        for table in page_tables:
                            table['page'] = page_num
                        all_tables.extend(page_tables)
                    
                    page_queries = parsed_data.get("queries", [])
                    if page_queries:
                        all_queries.extend(page_queries)
                    
                    page_blocks = parsed_data.get("blocks", [])
                    if page_blocks:
                        all_blocks.extend(page_blocks)
                    
                finally:
                    # Clean up temporary image file
                    if os.path.exists(temp_image_path):
                        try:
                            os.remove(temp_image_path)
                        except:
                            pass
        
        except Exception as e:
            raise ValueError(f"Failed to process PDF pages as images: {str(e)}")
        
        # Combine all results
        combined_text = "\n\n".join(all_text)
        
        print(f"DEBUG: Successfully processed {len(images)} pages via image conversion using {conversion_method}")
        
        return {
            "status": "success",
            "extraction_method": "aws_textract_via_images",  # Indicate this was done via image conversion
            "raw_text": combined_text,
            "tables": all_tables,
            "forms": all_forms,
            "queries": all_queries,
            "blocks": all_blocks,
            "metadata": {
                "file_path": file_path,
                "file_type": ".pdf",
                "converted_to_images": True,
                "conversion_method": conversion_method,
                "total_pages": len(images)
            }
        }
    
    def _parse_textract_response(self, response: Dict) -> Dict[str, Any]:
        """Parse Textract response into structured format"""
        blocks = response.get('Blocks', [])
        
        # Extract text
        text_blocks = [block for block in blocks if block.get('BlockType') == 'LINE']
        full_text = '\n'.join([block.get('Text', '') for block in text_blocks])
        
        # Extract tables
        tables = self._extract_tables(blocks)
        
        # Extract forms (key-value pairs)
        forms = self._extract_forms(blocks)
        
        # Extract query answers
        queries = self._extract_queries(blocks)
        
        return {
            "text": full_text,
            "tables": tables,
            "forms": forms,
            "queries": queries,
            "blocks": blocks
        }
    
    def _extract_tables(self, blocks: List[Dict]) -> List[Dict]:
        """Extract table structures from Textract blocks"""
        tables = []
        table_blocks = [b for b in blocks if b.get('BlockType') == 'TABLE']
        
        # Create a mapping of block IDs to blocks for quick lookup
        block_map = {block.get('Id'): block for block in blocks}
        
        for table_block in table_blocks:
            table_data = {
                "id": table_block.get('Id'),
                "rows": []
            }
            
            # Extract cells that belong to this table
            # TABLE blocks have CHILD relationships that contain CELL IDs
            cells = []
            table_relationships = table_block.get('Relationships', [])
            for rel in table_relationships:
                if rel.get('Type') == 'CHILD':
                    cell_ids = rel.get('Ids', [])
                    for cell_id in cell_ids:
                        cell_block = block_map.get(cell_id)
                        if cell_block and cell_block.get('BlockType') == 'CELL':
                            cells.append(cell_block)
            
            # Group cells by row and sort by column index
            rows_dict = {}
            for cell in cells:
                row_index = cell.get('RowIndex', 0)
                col_index = cell.get('ColumnIndex', 0)
                if row_index not in rows_dict:
                    rows_dict[row_index] = []
                rows_dict[row_index].append({
                    "text": cell.get('Text', ''),
                    "column_index": col_index
                })
            
            # Sort rows and cells within each row by column index
            sorted_rows = []
            for row_idx in sorted(rows_dict.keys()):
                row_cells = rows_dict[row_idx]
                # Sort cells by column index to ensure proper alignment
                row_cells.sort(key=lambda x: x.get('column_index', 0))
                sorted_rows.append(row_cells)
            
            table_data["rows"] = sorted_rows
            tables.append(table_data)
        
        return tables
    
    def _extract_forms(self, blocks: List[Dict]) -> List[Dict]:
        """Extract key-value pairs from forms"""
        forms = []
        key_blocks = [b for b in blocks if b.get('BlockType') == 'KEY_VALUE_SET' and 
                     b.get('EntityTypes', []) == ['KEY']]
        
        for key_block in key_blocks:
            key_text = key_block.get('Text', '')
            # Find associated value
            value_text = self._find_value_for_key(key_block, blocks)
            forms.append({
                "key": key_text,
                "value": value_text
            })
        
        return forms
    
    def _extract_queries(self, blocks: List[Dict]) -> List[Dict]:
        """Extract query answers from Textract Queries feature"""
        queries = []
        query_blocks = [b for b in blocks if b.get('BlockType') == 'QUERY']
        
        for query_block in query_blocks:
            query_text = query_block.get('Query', {}).get('Text', '')
            query_alias = query_block.get('Query', {}).get('Alias', '')
            answer_text = query_block.get('Query', {}).get('Answer', '')
            
            queries.append({
                "query": query_text,
                "alias": query_alias,
                "answer": answer_text
            })
        
        return queries
    
    def _find_value_for_key(self, key_block: Dict, blocks: List[Dict]) -> str:
        """Find value block associated with a key block"""
        relationships = key_block.get('Relationships', [])
        for rel in relationships:
            if rel.get('Type') == 'VALUE':
                value_ids = rel.get('Ids', [])
                for value_id in value_ids:
                    value_block = next((b for b in blocks if b.get('Id') == value_id), None)
                    if value_block:
                        return value_block.get('Text', '')
        return ''


def extract_benefits_from_textract(textract_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Extract benefit information from Textract response
    
    This function parses the Textract output to identify benefits,
    limits, co-pays, deductibles, etc.
    """
    benefits = []
    
    # Extract from queries (if available)
    queries = textract_data.get('queries', [])
    query_dict = {q['alias']: q['answer'] for q in queries if q.get('answer')}
    
    # Extract from tables
    tables = textract_data.get('tables', [])
    table_benefits = _extract_benefits_from_tables(tables)
    benefits.extend(table_benefits)
    
    # Extract from forms (key-value pairs)
    forms = textract_data.get('forms', [])
    form_benefits = _extract_benefits_from_forms(forms)
    benefits.extend(form_benefits)
    
    # Extract from full text using regex patterns
    full_text = textract_data.get('raw_text', '')
    text_benefits = _extract_benefits_from_text(full_text, query_dict)
    benefits.extend(text_benefits)
    
    # Deduplicate and merge
    benefits = _deduplicate_benefits(benefits)
    
    return benefits


def _extract_benefits_from_tables(tables: List[Dict]) -> List[Dict[str, Any]]:
    """Extract benefits from table structures"""
    benefits = []
    
    for table in tables:
        rows = table.get('rows', [])
        if not rows:
            continue
        
        # Assume first row is header
        headers = [cell.get('text', '').strip() for cell in rows[0] if cell.get('text')]
        
        # Look for benefit-related columns
        benefit_name_idx = None
        limit_idx = None
        copay_idx = None
        deductible_idx = None
        
        for i, header in enumerate(headers):
            header_lower = header.lower()
            if 'benefit' in header_lower or 'coverage' in header_lower:
                benefit_name_idx = i
            if 'limit' in header_lower or 'maximum' in header_lower:
                limit_idx = i
            if 'copay' in header_lower or 'co-pay' in header_lower:
                copay_idx = i
            if 'deductible' in header_lower:
                deductible_idx = i
        
        # Extract data rows
        for row in rows[1:]:
            if benefit_name_idx is not None and benefit_name_idx < len(row):
                benefit = {
                    "benefit_name": row[benefit_name_idx].get('text', '').strip(),
                    "limit": row[limit_idx].get('text', '').strip() if limit_idx and limit_idx < len(row) else None,
                    "co_pay": row[copay_idx].get('text', '').strip() if copay_idx and copay_idx < len(row) else None,
                    "deductible": row[deductible_idx].get('text', '').strip() if deductible_idx and deductible_idx < len(row) else None,
                }
                if benefit["benefit_name"]:
                    benefits.append(benefit)
    
    return benefits


def _extract_benefits_from_forms(forms: List[Dict]) -> List[Dict[str, Any]]:
    """Extract benefits from form key-value pairs"""
    benefits = []
    
    benefit_keywords = ['limit', 'copay', 'co-pay', 'deductible', 'coverage', 'benefit']
    
    for form in forms:
        key = form.get('key', '').lower()
        value = form.get('value', '')
        
        if any(keyword in key for keyword in benefit_keywords):
            # Try to identify benefit name
            benefit_name = key.replace('annual', '').replace('limit', '').strip()
            if not benefit_name:
                benefit_name = key
            
            benefit = {
                "benefit_name": benefit_name.title(),
                "limit": value if 'limit' in key else None,
                "co_pay": value if 'copay' in key or 'co-pay' in key else None,
                "deductible": value if 'deductible' in key else None,
            }
            benefits.append(benefit)
    
    return benefits


def _extract_benefits_from_text(text: str, query_dict: Dict[str, str]) -> List[Dict[str, Any]]:
    """Extract benefits from full text using regex patterns"""
    benefits = []
    
    # Use query answers if available
    if query_dict.get('ANNUAL_LIMIT'):
        benefits.append({
            "benefit_name": "Annual Limit",
            "limit": query_dict['ANNUAL_LIMIT'],
            "co_pay": None,
            "deductible": None
        })
    
    if query_dict.get('COPAY'):
        benefits.append({
            "benefit_name": "Co-Pay",
            "limit": None,
            "co_pay": query_dict['COPAY'],
            "deductible": None
        })
    
    if query_dict.get('DEDUCTIBLE'):
        benefits.append({
            "benefit_name": "Deductible",
            "limit": None,
            "co_pay": None,
            "deductible": query_dict['DEDUCTIBLE']
        })
    
    if query_dict.get('COVERAGE_AREA'):
        benefits.append({
            "benefit_name": "Area of Coverage",
            "limit": None,
            "co_pay": None,
            "area_of_coverage": query_dict['COVERAGE_AREA']
        })
    
    if query_dict.get('DENTAL'):
        benefits.append({
            "benefit_name": "Dental",
            "limit": query_dict['DENTAL'],
            "co_pay": None,
            "deductible": None
        })
    
    if query_dict.get('MATERNITY'):
        benefits.append({
            "benefit_name": "Maternity",
            "limit": query_dict['MATERNITY'],
            "co_pay": None,
            "deductible": None
        })
    
    # Regex patterns for common benefit formats
    patterns = {
        r'annual\s+limit[:\s]+([A-Z]{3}\s*[\d,\.]+[MK]?)': 'Annual Limit',
        r'co-?pay[:\s]+(\d+%)': 'Co-Pay',
        r'deductible[:\s]+([A-Z]{3}\s*[\d,\.]+)': 'Deductible',
        r'dental[:\s]+([A-Z]{3}\s*[\d,\.]+)': 'Dental',
        r'maternity[:\s]+([A-Z]{3}\s*[\d,\.]+)': 'Maternity',
    }
    
    for pattern, benefit_name in patterns.items():
        matches = re.finditer(pattern, text, re.IGNORECASE)
        for match in matches:
            value = match.group(1).strip()
            benefits.append({
                "benefit_name": benefit_name,
                "limit": value if 'limit' in benefit_name.lower() or 'dental' in benefit_name.lower() or 'maternity' in benefit_name.lower() else None,
                "co_pay": value if 'co-pay' in benefit_name.lower() else None,
                "deductible": value if 'deductible' in benefit_name.lower() else None,
            })
    
    return benefits


def _deduplicate_benefits(benefits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Remove duplicate benefits and merge information"""
    seen = {}
    
    for benefit in benefits:
        name = benefit.get('benefit_name', '').lower().strip()
        if not name:
            continue
        
        if name not in seen:
            seen[name] = benefit.copy()
        else:
            # Merge information
            existing = seen[name]
            for key in ['limit', 'co_pay', 'deductible', 'area_of_coverage']:
                if not existing.get(key) and benefit.get(key):
                    existing[key] = benefit[key]
    
    return list(seen.values())

