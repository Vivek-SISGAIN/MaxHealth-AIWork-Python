"""
Test endpoint for AWS Textract
"""
from fastapi import APIRouter, UploadFile, File, HTTPException
from app.utils.aws_textract import TextractParser
from app.utils.file_handler import FileHandler
from app.config import settings
from typing import Dict, Any
import tempfile
import os
from pathlib import Path

router = APIRouter(tags=["test"])

# AWS Textract supported formats
TEXTRACT_SUPPORTED_FORMATS = ['.pdf', '.png', '.jpg', '.jpeg', '.tiff', '.tif']


@router.post("/test-textract")
async def test_textract(file: UploadFile = File(..., description="TOB document to test (PDF, PNG, JPEG, or TIFF only)")):
    """
    Test AWS Textract extraction
    
    Upload a TOB document and get back the extracted text and structured data.
    This is a simple test endpoint to verify AWS Textract is working correctly.
    
    **Important:** AWS Textract only supports:
    - PDF (.pdf)
    - PNG (.png)
    - JPEG (.jpg, .jpeg)
    - TIFF (.tiff, .tif)
    
    DOCX and XLSX files are NOT supported. Please convert them to PDF first.
    
    **Returns:**
    - `extracted_text`: All extracted text from the document
    - `forms`: Key-value pairs extracted from forms
    - `tables`: Table structures extracted from the document
    - `queries`: Answers to specific queries (if enabled)
    - `status`: Status of the extraction
    """
    # Validate file extension
    file_ext = FileHandler.get_file_extension(file.filename)
    
    if not file_ext:
        raise HTTPException(
            status_code=400,
            detail="File must have a valid extension"
        )
    
    # Check if format is supported by AWS Textract
    if file_ext.lower() not in [ext.replace('.', '') for ext in TEXTRACT_SUPPORTED_FORMATS]:
        raise HTTPException(
            status_code=400,
            detail=f"File format '.{file_ext}' is not supported by AWS Textract. "
                   f"Supported formats: PDF, PNG, JPEG, TIFF. "
                   f"Please convert your DOCX/XLSX file to PDF first."
        )
    
    # Create temporary file
    temp_dir = tempfile.gettempdir()
    temp_file_path = os.path.join(temp_dir, f"textract_test_{os.urandom(8).hex()}.{file_ext}")
    
    try:
        # Save uploaded file to temporary location
        content = await file.read()
        
        # Check file size
        if len(content) == 0:
            raise HTTPException(
                status_code=400,
                detail="File is empty"
            )
        
        if len(content) > settings.MAX_UPLOAD_SIZE:
            raise HTTPException(
                status_code=400,
                detail=f"File size exceeds maximum allowed size of {settings.MAX_UPLOAD_SIZE / 1024 / 1024}MB"
            )
        
        # Validate file content (check magic bytes and PDF structure)
        if file_ext.lower() == 'pdf':
            # Check if it's actually a PDF by checking magic bytes
            if not content.startswith(b'%PDF-'):
                raise HTTPException(
                    status_code=400,
                    detail="File has .pdf extension but is not a valid PDF file. "
                           "The file content does not match PDF format. "
                           "Please ensure you're uploading a valid PDF file."
                )
            
            # Try to validate PDF structure using PyPDF2
            try:
                from PyPDF2 import PdfReader
                import io
                
                pdf_reader = PdfReader(io.BytesIO(content))
                
                # Check if PDF is encrypted/password-protected
                if pdf_reader.is_encrypted:
                    raise HTTPException(
                        status_code=400,
                        detail="PDF file is password-protected or encrypted. "
                               "AWS Textract cannot process encrypted PDFs. "
                               "Please remove the password protection and try again."
                    )
                
                # Check if we can read at least one page
                if len(pdf_reader.pages) == 0:
                    raise HTTPException(
                        status_code=400,
                        detail="PDF file appears to be empty or has no readable pages."
                    )
                
                # Try to access first page to ensure it's readable
                try:
                    first_page = pdf_reader.pages[0]
                    # Try to extract text to validate page is readable
                    _ = first_page.extract_text()
                except Exception as page_error:
                    raise HTTPException(
                        status_code=400,
                        detail=f"PDF file structure appears to be invalid or corrupted. "
                               f"Error: {str(page_error)}. "
                               f"Please ensure the PDF is not corrupted and try again."
                    )
                
                # Check PDF metadata for format hints
                pdf_warnings = []
                try:
                    metadata = pdf_reader.metadata
                    if metadata:
                        # Check for PDF/A format indicators
                        producer = metadata.get('/Producer', '') if metadata else ''
                        creator = metadata.get('/Creator', '') if metadata else ''
                        
                        # PDF/A formats are often problematic for AWS Textract
                        if 'PDF/A' in str(producer) or 'PDF/A' in str(creator):
                            pdf_warnings.append("PDF appears to be in PDF/A format (archival format), which AWS Textract may not support.")
                        
                        # Check PDF version
                        if hasattr(pdf_reader, 'pdf_header'):
                            header = pdf_reader.pdf_header
                            if header:
                                pdf_warnings.append(f"PDF version: {header}")
                except:
                    pass
                
                # Store warnings for later use if AWS rejects it
                if pdf_warnings:
                    print(f"DEBUG: PDF Warnings: {pdf_warnings}")
                
            except HTTPException:
                raise
            except ImportError:
                # PyPDF2 not available, skip detailed validation
                pass
            except Exception as pdf_error:
                # If PDF validation fails, provide helpful error
                error_msg = str(pdf_error)
                if "encrypted" in error_msg.lower() or "password" in error_msg.lower():
                    raise HTTPException(
                        status_code=400,
                        detail="PDF file is password-protected or encrypted. "
                               "AWS Textract cannot process encrypted PDFs. "
                               "Please remove the password protection and try again."
                    )
                else:
                    raise HTTPException(
                        status_code=400,
                        detail=f"PDF file validation failed: {error_msg}. "
                               f"The PDF may be corrupted or in an unsupported format. "
                               f"Please try re-saving the PDF or converting it to a standard PDF format."
                    )
        elif file_ext.lower() in ['png', 'jpg', 'jpeg']:
            # Check image magic bytes
            if file_ext.lower() == 'png' and not content.startswith(b'\x89PNG\r\n\x1a\n'):
                raise HTTPException(
                    status_code=400,
                    detail="File has .png extension but is not a valid PNG file."
                )
            elif file_ext.lower() in ['jpg', 'jpeg'] and not content.startswith(b'\xff\xd8\xff'):
                raise HTTPException(
                    status_code=400,
                    detail="File has .jpg/.jpeg extension but is not a valid JPEG file."
                )
        
        with open(temp_file_path, 'wb') as f:
            f.write(content)
        
        # Initialize Textract parser
        parser = TextractParser()
        
        if not parser.client:
            raise HTTPException(
                status_code=500,
                detail="AWS Textract client not initialized. Please check AWS credentials in configuration."
            )
        
        # Analyze document
        try:
            result = parser.analyze_document(temp_file_path)
            
            # Return formatted response with extracted data
            metadata = result.get("metadata", {})
            extraction_method = result.get("extraction_method", "aws_textract")
            
            response_data = {
                "status": result.get("status", "success"),
                "file_name": file.filename,
                "file_size": len(content),
                "extraction_method": extraction_method,
                "extracted_text": result.get("raw_text", ""),  # All extracted text from the document
                "forms": result.get("forms", []),  # Key-value pairs from forms
                "tables": result.get("tables", []),  # Table structures
                "queries": result.get("queries", []),  # Query answers (if queries enabled)
                "metadata": metadata
            }
            
            # Add note about extraction method
            if extraction_method == "llm_extraction":
                response_data["note"] = (
                    "✅ LLM Extraction: Text was extracted directly from PDF (fast!) "
                    "and analyzed using AI for intelligent extraction. No image conversion needed!"
                )
                if metadata.get("total_pages"):
                    response_data["note"] += f" Processed {metadata.get('total_pages')} pages."
            elif extraction_method == "direct_text_extraction":
                response_data["note"] = (
                    "✅ Direct Text Extraction: Text was extracted directly from PDF. "
                    "LLM analysis was not available, but raw text is provided."
                )
            elif extraction_method == "aws_textract_via_images" or metadata.get("converted_to_images"):
                response_data["note"] = (
                    "⚠️ Image Conversion: Your PDF was converted to images and processed. "
                    "This is slower but ensures compatibility with all PDF formats."
                )
                if metadata.get("total_pages"):
                    response_data["note"] += f" Processed {metadata.get('total_pages')} pages."
            elif extraction_method == "aws_textract_fixed_pdf":
                response_data["note"] = (
                    "✅ PDF Fixed: Your PDF was automatically fixed and processed successfully."
                )
            elif extraction_method == "aws_textract_async":
                response_data["note"] = (
                    "✅ Async Processing: Your PDF was processed using AWS Textract async API."
                )
            
            return response_data
            
        except ValueError as e:
            # Format validation errors
            raise HTTPException(
                status_code=400,
                detail=str(e)
            )
        except Exception as e:
            error_msg = str(e)
            error_type = type(e).__name__
            
            # Try to extract more details from boto3 errors
            aws_error_code = None
            aws_error_message = None
            if hasattr(e, 'response'):
                try:
                    error_response = e.response.get('Error', {})
                    aws_error_code = error_response.get('Code', 'Unknown')
                    aws_error_message = error_response.get('Message', str(e))
                except:
                    pass
            
            # Provide more helpful error messages
            if "UnsupportedDocumentException" in error_msg or "unsupported document format" in error_msg.lower() or (aws_error_code and "UnsupportedDocumentException" in aws_error_code):
                detail_msg = (
                    f"❌ AWS Textract rejected your PDF file.\n\n"
                    f"**Error Details:**\n"
                    f"- AWS Error Code: {aws_error_code or 'UnsupportedDocumentException'}\n"
                    f"- AWS Message: {aws_error_message or 'Request has unsupported document format'}\n"
                    f"- File Size: {len(content)/(1024*1024):.2f} MB\n\n"
                    f"**Why this happens:**\n"
                    f"AWS Textract has strict format requirements. Even though your PDF is valid and readable, "
                    f"it may be in a format AWS doesn't support (e.g., PDF/A-3, PDF with embedded files, "
                    f"or created by certain tools).\n\n"
                    f"**Solutions (try in order):**\n"
                    f"1. **Re-save as standard PDF:**\n"
                    f"   - Open PDF in Adobe Acrobat Reader\n"
                    f"   - Go to File → Save As → Choose 'PDF' format\n"
                    f"   - Or use 'Print to PDF' in any application\n\n"
                    f"2. **Use Microsoft Print to PDF:**\n"
                    f"   - Open your document\n"
                    f"   - Print → Select 'Microsoft Print to PDF' as printer\n"
                    f"   - Save the new PDF\n\n"
                    f"3. **Convert using online tools:**\n"
                    f"   - Use tools like SmallPDF, ILovePDF, or Adobe Online\n"
                    f"   - Convert/optimize the PDF\n\n"
                    f"4. **Check PDF properties:**\n"
                    f"   - Ensure PDF is not password-protected\n"
                    f"   - Remove any digital signatures if possible\n"
                    f"   - Try flattening the PDF (convert all elements to images)\n\n"
                    f"**Note:** The PDF file structure is valid, but AWS Textract requires a specific PDF format. "
                    f"Re-saving usually fixes this issue."
                )
                raise HTTPException(
                    status_code=400,
                    detail=detail_msg
                )
            else:
                detail_msg = f"AWS Textract analysis failed: {error_msg}"
                if aws_error_code:
                    detail_msg += f" (AWS Error Code: {aws_error_code})"
                if aws_error_message:
                    detail_msg += f" (AWS Message: {aws_error_message})"
                raise HTTPException(
                    status_code=500,
                    detail=detail_msg
                )
    
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to process file: {str(e)}"
        )
    
    finally:
        # Clean up temporary file
        if os.path.exists(temp_file_path):
            try:
                os.remove(temp_file_path)
            except Exception:
                pass  # Ignore cleanup errors

