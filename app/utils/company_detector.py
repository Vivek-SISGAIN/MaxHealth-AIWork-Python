"""
Company detection and network recommendation based on TOB analysis
"""
import re
from typing import Dict, Optional, List, Tuple
from PIL import Image
import io


class CompanyDetector:
    """Detect company name and logo from TOB documents"""
    
    # Company name mappings to networks
    COMPANY_NETWORK_MAP = {
        # Maxflex companies
        "maxflex": ["bupa", "allianz", "cigna flex"],
        # Maxglobal companies (include all SmartCare/Cigna variations)
        "maxglobal": ["cigna smarcare", "cigna smartcare", "smartcare by cigna", "smartcare", "smart care by cigna", "smart care", "april international", "cigna"],
        # Maxmed companies (default for others)
        "maxmed": ["hansemerkur", "adnic", "orient", "sukoon", "daman", "takaful emarat", "nextcare", "qic", "qatar insurance company"],
        # Maxwell for individual
        "maxwell": ["individual"]
    }
    
    def __init__(self):
        """Initialize company detector"""
        pass
    
    def extract_company_name_from_text(self, text: str) -> Optional[str]:
        """
        Extract company name from text using pattern matching
        
        Args:
            text: Extracted text from TOB document
            
        Returns:
            Company name if found, None otherwise
        """
        if not text:
            return None
        
        text_lower = text.lower()
        
        # Common patterns for company names in insurance documents
        patterns = [
            r'insurer[:\s]+([A-Z][A-Za-z\s&]+)',
            r'insured by[:\s]+([A-Z][A-Za-z\s&]+)',
            r'company[:\s]+([A-Z][A-Za-z\s&]+)',
            r'provider[:\s]+([A-Z][A-Za-z\s&]+)',
            r'issued by[:\s]+([A-Z][A-Za-z\s&]+)',
            r'underwritten by[:\s]+([A-Z][A-Za-z\s&]+)',
            r'policy holder[:\s]+([A-Z][A-Za-z\s&]+)',
        ]
        
        # Also check for known company names directly in text
        all_companies = []
        for network, companies in self.COMPANY_NETWORK_MAP.items():
            all_companies.extend(companies)
        
        # Search for company names
        found_companies = []
        for company in all_companies:
            # Check if company name appears in text (case-insensitive)
            pattern = r'\b' + re.escape(company) + r'\b'
            if re.search(pattern, text_lower):
                found_companies.append(company)
        
        # Also try pattern matching
        for pattern in patterns:
            matches = re.findall(pattern, text, re.IGNORECASE)
            if matches:
                for match in matches:
                    match_clean = match.strip()
                    if len(match_clean) > 2:  # Valid company name
                        found_companies.append(match_clean.lower())
        
        # Return the first found company (or most specific match)
        if found_companies:
            # Prioritize exact matches from our list
            for company in all_companies:
                if company in found_companies:
                    return company.title()
            return found_companies[0].title()
        
        return None
    
    def check_if_individual(self, text: str) -> bool:
        """
        Check if the TOB is for an individual (not company)
        
        Args:
            text: Extracted text from TOB document
            
        Returns:
            True if individual, False otherwise
        """
        if not text:
            return False
        
        text_lower = text.lower()
        
        # Keywords that indicate individual policy
        individual_keywords = [
            "individual",
            "personal",
            "self",
            "personal policy",
            "individual policy",
            "personal insurance",
            "individual insurance"
        ]
        
        # Check for individual indicators
        for keyword in individual_keywords:
            if keyword in text_lower:
                return True
        
        # Check if it's NOT a company (no company indicators)
        company_keywords = [
            "company",
            "corporation",
            "corp",
            "ltd",
            "limited",
            "llc",
            "inc",
            "group",
            "enterprise"
        ]
        
        has_company_keywords = any(keyword in text_lower for keyword in company_keywords)
        
        # If no company keywords and has personal indicators, likely individual
        if not has_company_keywords:
            return True
        
        return False
    
    def recommend_network(self, company_name: Optional[str] = None, is_individual: bool = False, text: str = "") -> Dict[str, any]:
        """
        Recommend network based on company name and document analysis
        
        Args:
            company_name: Detected company name
            is_individual: Whether this is an individual policy
            text: Full text from TOB for additional analysis
            
        Returns:
            Dict with recommended network and confidence
        """
        # Check if individual first
        if is_individual:
            return {
                "recommended_network": "Maxwell",
                "confidence": "high",
                "reason": "Document indicates individual/personal policy",
                "company_name": None,
                "detected_type": "individual"
            }
        
        # If no company name found, default to Maxmed
        if not company_name:
            return {
                "recommended_network": "Maxmed",
                "confidence": "medium",
                "reason": "No company name detected in document",
                "company_name": None,
                "detected_type": "unknown"
            }
        
        company_lower = company_name.lower()
        
        # Check Maxflex companies
        if company_lower in self.COMPANY_NETWORK_MAP["maxflex"]:
            return {
                "recommended_network": "Maxflex",
                "confidence": "high",
                "reason": f"Company '{company_name}' matches Maxflex network companies",
                "company_name": company_name,
                "detected_type": "company"
            }
        
        # Check Maxglobal companies
        if company_lower in self.COMPANY_NETWORK_MAP["maxglobal"]:
            return {
                "recommended_network": "Maxglobal",
                "confidence": "high",
                "reason": f"Company '{company_name}' matches Maxglobal network companies",
                "company_name": company_name,
                "detected_type": "company"
            }
        
        # Check Maxmed companies (explicit list)
        if company_lower in self.COMPANY_NETWORK_MAP["maxmed"]:
            return {
                "recommended_network": "Maxmed",
                "confidence": "high",
                "reason": f"Company '{company_name}' matches Maxmed network companies",
                "company_name": company_name,
                "detected_type": "company"
            }
        
        # Default to Maxmed for any other company name
        return {
            "recommended_network": "Maxmed",
            "confidence": "medium",
            "reason": f"Company '{company_name}' not in specific network list, defaulting to Maxmed",
            "company_name": company_name,
            "detected_type": "company"
        }
    
    def extract_images_from_pdf(self, file_path: str, max_images: int = 2, max_pages: int = 1, from_end: bool = False) -> List[Image.Image]:
        """
        Extract images from first N pages of a PDF file.
        
        Args:
            file_path: Path to PDF file
            max_images: Maximum number of images to extract (default: 2)
            max_pages: Number of pages to scan (default: 1)
            from_end: If True, scan from the last page backwards
            
        Returns:
            List of PIL Image objects (limited to first max_pages, first max_images images)
        """
        try:
            import fitz  # PyMuPDF
            
            images = []
            pdf_document = fitz.open(file_path)
            
            if len(pdf_document) == 0:
                pdf_document.close()
                return []

            pages_to_scan = min(max_pages, len(pdf_document))
            if from_end:
                print(f"DEBUG: Scanning last {pages_to_scan} page(s) for logos, max_images={max_images}")
                page_indices = list(range(len(pdf_document) - 1, len(pdf_document) - pages_to_scan - 1, -1))
            else:
                print(f"DEBUG: Scanning first {pages_to_scan} page(s) for logos, max_images={max_images}")
                page_indices = list(range(pages_to_scan))

            for page_idx in page_indices:
                if len(images) >= max_images:
                    break

                page = pdf_document[page_idx]
                image_list = page.get_images()
                print(f"DEBUG: Found {len(image_list)} images on page {page_idx}")

                for img_index, img in enumerate(image_list):
                    if len(images) >= max_images:
                        break
                    try:
                        xref = img[0]
                        base_image = pdf_document.extract_image(xref)
                        image_bytes = base_image["image"]
                        image = Image.open(io.BytesIO(image_bytes))
                        
                        # Filter: Only process reasonably sized images (likely logos).
                        width, height = image.size
                        print(f"DEBUG: Extracted image {img_index} from page {page_idx}: {width}x{height} pixels")
                        if width > 50 or height > 30:  # Skip only very tiny icons
                            images.append(image)
                            print(f"DEBUG: Added image {len(images)} to processing list ({width}x{height})")
                        else:
                            print(f"DEBUG: Skipped tiny image ({width}x{height} - too small)")
                    except Exception as e:
                        print(f"Warning: Could not extract image {img_index} from page {page_idx}: {e}")
                        continue
            
            pdf_document.close()
            return images
            
        except ImportError:
            print("Warning: PyMuPDF not available for image extraction")
            return []
        except Exception as e:
            error_msg = str(e)
            if "broken document" in error_msg.lower() or "cannot open" in error_msg.lower():
                print(f"Error: PDF file appears to be corrupted or invalid: {error_msg}")
                print("DEBUG: This could mean:")
                print("  - The PDF file is corrupted")
                print("  - The file is not a valid PDF")
                print("  - The file was not fully downloaded")
            else:
                print(f"Error extracting images from PDF: {error_msg}")
            return []
    
    @staticmethod
    def _is_meaningful_logo_fragment(logo_text: str, company_lower: str) -> bool:
        fragment = re.sub(r"[^a-z0-9]", "", logo_text.lower())
        if len(fragment) >= 4:
            return True
        company_words = re.findall(r"[a-z0-9]+", company_lower)
        return bool(fragment) and fragment in company_words

    def detect_company_from_logo(self, images: List[Image.Image], textract_client=None) -> Optional[str]:
        """
        Detect company name from logo images using AWS Textract OCR
        
        Uses AWS Textract to extract text from logo images, then matches against known company names.
        
        Args:
            images: List of PIL Image objects from PDF
            textract_client: AWS Textract client (required)
            
        Returns:
            Detected company name from logo, or None
        """
        if not images:
            return None
        
        if not textract_client:
            print("Warning: AWS Textract client not available, cannot detect company from logo")
            return None
        
        # Get all known company names for matching
        all_companies = []
        for network, companies in self.COMPANY_NETWORK_MAP.items():
            all_companies.extend(companies)
        
        detected_companies = []
        
        for img_idx, img in enumerate(images):
            logo_text = ""
            print(f"DEBUG: Processing image {img_idx + 1}/{len(images)}, size: {img.size}")
            
            # Use AWS Textract directly for OCR
            try:
                # Convert PIL Image to bytes (PNG format)
                img_bytes = io.BytesIO()
                img.save(img_bytes, format='PNG')
                img_bytes.seek(0)
                image_bytes = img_bytes.read()
                
                # Use AWS Textract to extract text from image
                response = textract_client.detect_document_text(
                    Document={'Bytes': image_bytes}
                )
                
                # Extract text from response
                text_blocks = []
                for block in response.get('Blocks', []):
                    if block.get('BlockType') == 'LINE':
                        text = block.get('Text', '').strip()
                        if text:
                            text_blocks.append(text)
                
                logo_text = ' '.join(text_blocks).lower()
                
                if logo_text:
                    print(f"DEBUG: Extracted text from logo (AWS Textract): {logo_text[:100]}")
                else:
                    print(f"DEBUG: AWS Textract returned no text for image {img_idx + 1}")
                    
            except Exception as e:
                print(f"Warning: Could not use Textract on logo image {img_idx + 1}: {e}")
                import traceback
                traceback.print_exc()
                continue
            
            if not logo_text:
                print(f"DEBUG: No text extracted from image {img_idx + 1}, skipping matching")
                continue
            
            print(f"DEBUG: Matching logo text '{logo_text[:100]}' against {len(all_companies)} known companies...")
            
            # Match against known company names (case-insensitive)
            for company in all_companies:
                company_lower = company.lower()
                
                # Exact match
                if company_lower in logo_text:
                    print(f"DEBUG: [MATCH] Found exact match: '{company}' in logo text")
                    detected_companies.append(company)
                    continue
                
                # Reverse checks below treat the logo text as a fragment of the company name.
                # OCR of tiny icons returns fragments like "a" or "our", which are substrings of
                # many names, so the fragment must be long enough or a whole word of the name.
                fragment_ok = self._is_meaningful_logo_fragment(logo_text, company_lower)
                
                # Reverse check: logo text in company name (for partial matches)
                if fragment_ok and logo_text.strip() in company_lower:
                    print(f"DEBUG: [MATCH] Found reverse match: logo text in '{company}'")
                    detected_companies.append(company)
                    continue
                
                # Partial match for multi-word company names
                company_words = company_lower.split()
                if len(company_words) > 1:
                    # Check if all words appear in logo text
                    words_found = sum(1 for word in company_words if word in logo_text)
                    if words_found >= len(company_words) * 0.7:  # At least 70% of words match
                        print(f"DEBUG: [MATCH] Found partial match ({words_found}/{len(company_words)} words): {company}")
                        detected_companies.append(company)
                        continue
                
                # Fuzzy match for variations (e.g., "Takaful Emarat" vs "TakafulEmarat")
                company_no_spaces = company_lower.replace(' ', '').replace('-', '').replace('.', '')
                logo_no_spaces = logo_text.replace(' ', '').replace('-', '').replace('.', '')
                if company_no_spaces in logo_no_spaces or (fragment_ok and logo_no_spaces in company_no_spaces):
                    print(f"DEBUG: [MATCH] Found fuzzy match: {company}")
                    detected_companies.append(company)
            
            # Early exit if company found
            if detected_companies:
                print(f"DEBUG: Company detected, stopping image processing")
                break
        
        # Return the most frequently detected company
        if detected_companies:
            from collections import Counter
            company_counts = Counter(detected_companies)
            most_common = company_counts.most_common(1)[0][0]
            return most_common.title()
        
        return None

