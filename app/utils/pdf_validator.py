"""
PDF validation utility to check if PDF is text-based and can be processed
"""
from pathlib import Path
from typing import Tuple, Optional
import io


def validate_pdf_for_textract(file_path: str) -> Tuple[bool, Optional[str]]:
    """
    Validate that PDF is text-based and can be processed by PDF parsers
    
    Only accepts text-based PDFs. Rejects image-based (scanned) PDFs.
    This function validates PDFs for text extraction (PyMuPDF, etc.)
    
    Returns:
        (is_valid, error_message)
    """
    try:
        # Check file extension
        file_ext = Path(file_path).suffix.lower()
        if file_ext != '.pdf':
            return False, f"File must be a PDF file. Got: {file_ext}"
        
        # Read file and check basic structure
        with open(file_path, 'rb') as f:
            file_bytes = f.read()
        
        # Check minimum file size
        if len(file_bytes) < 100:
            return False, "PDF file is too small to be valid"
        
        # Check PDF magic bytes
        if not file_bytes.startswith(b'%PDF'):
            return False, "File does not appear to be a valid PDF (missing PDF header)"
        
        # Try to parse PDF structure and check if it's text-based
        text_found = False
        total_pages = 0
        pages_with_text = 0
        
        try:
            import fitz  # PyMuPDF (preferred)
            try:
                pdf_doc = fitz.open(file_path)
                total_pages = len(pdf_doc)
                
                if pdf_doc.is_encrypted:
                    pdf_doc.close()
                    return False, "PDF file is password-protected or encrypted. PDF parsers cannot process encrypted PDFs. Please remove password protection and try again."
                
                if total_pages == 0:
                    pdf_doc.close()
                    return False, "PDF file has no pages"
                
                # Check each page for text content
                for page_num in range(min(5, total_pages)):  # Check first 5 pages
                    page = pdf_doc[page_num]
                    page_text = page.get_text()
                    
                    if page_text and len(page_text.strip()) > 50:  # At least 50 characters of text
                        text_found = True
                        pages_with_text += 1
                
                pdf_doc.close()
                
                # If no text found in first 5 pages, check if it's image-based
                if not text_found:
                    # Re-open to check for images
                    pdf_doc = fitz.open(file_path)
                    has_images = False
                    for page_num in range(min(3, total_pages)):
                        page = pdf_doc[page_num]
                        image_list = page.get_images()
                        if image_list:
                            has_images = True
                            break
                    pdf_doc.close()
                    
                    if has_images:
                        return False, (
                            "PDF file is image-based (scanned document). "
                            "Only text-based PDFs are accepted. "
                            "Please use a PDF with selectable text, not a scanned image. "
                            "You can convert scanned PDFs to text-based PDFs using OCR software or by re-typing the document."
                        )
                    else:
                        return False, (
                            "PDF file has no extractable text content. "
                            "Only text-based PDFs are accepted. "
                            "Please ensure the PDF contains selectable text, not just images."
                        )
                
            except Exception as e:
                return False, f"PDF file validation failed: {str(e)}. The PDF may be corrupted or in an unsupported format."
        
        except ImportError:
            # Fallback to PyPDF2 if PyMuPDF not available
            try:
                import PyPDF2
                pdf_reader = PyPDF2.PdfReader(io.BytesIO(file_bytes))
                total_pages = len(pdf_reader.pages)
                
                # Check if PDF is encrypted
                if pdf_reader.is_encrypted:
                    return False, "PDF file is password-protected or encrypted. PDF parsers cannot process encrypted PDFs. Please remove password protection and try again."
                
                if total_pages == 0:
                    return False, "PDF file has no pages"
                
                # Check first few pages for text
                for page_num in range(min(5, total_pages)):
                    try:
                        page = pdf_reader.pages[page_num]
                        page_text = page.extract_text()
                        if page_text and len(page_text.strip()) > 50:
                            text_found = True
                            pages_with_text += 1
                    except Exception:
                        pass
                
                if not text_found:
                    return False, (
                        "PDF file is image-based (scanned document) or has no extractable text. "
                        "Only text-based PDFs are accepted. "
                        "Please use a PDF with selectable text, not a scanned image. "
                        "You can convert scanned PDFs to text-based PDFs using OCR software or by re-typing the document."
                    )
                
            except ImportError:
                # If neither library is available, do basic validation only
                # But we can't check for text, so we'll be lenient
                pass
            except PyPDF2.errors.PdfReadError as e:
                return False, f"PDF file is corrupted or in an unsupported format: {str(e)}. Please try re-saving the PDF as a standard PDF."
            except Exception as e:
                return False, f"PDF file validation failed: {str(e)}. The PDF may be corrupted or in an unsupported format."
        
        # Check file size (reasonable limit for PDF processing)
        file_size_mb = len(file_bytes) / (1024 * 1024)
        if file_size_mb > 500:
            return False, f"PDF file size ({file_size_mb:.2f}MB) exceeds processing limit of 500MB. Please use a smaller file."
        
        # If we got here and text was found, PDF is valid
        if text_found:
            return True, None
        else:
            return False, (
                "PDF file appears to have no extractable text content. "
                "Only text-based PDFs are accepted. "
                "Please ensure the PDF contains selectable text."
            )
        
    except FileNotFoundError:
        return False, "PDF file not found"
    except PermissionError:
        return False, "Permission denied: Cannot read PDF file"
    except Exception as e:
        return False, f"Error validating PDF: {str(e)}"

