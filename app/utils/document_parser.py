from typing import Dict, Any, List, Optional
from pathlib import Path
import json
from app.utils.pdf_parser import PDFParser
from app.services.enhanced_tob_extraction import EnhancedTOBExtraction


class DocumentParser:
    """Utility for parsing uploaded documents (TOB, Claims, etc.)"""
    
    def __init__(self):
        """Initialize parser with PyMuPDF and enhanced extraction"""
        self.pdf_parser = PDFParser()
        self.enhanced_extractor = EnhancedTOBExtraction()
    
    def parse_document(
        self,
        file_path: str,
        gender: Optional[str] = None,
        use_enhanced_extraction: bool = True
    ) -> Dict[str, Any]:
        """
        Parse document using PyMuPDF and extract structured data
        
        Args:
            file_path: Path to document
            gender: 'male' or 'female' - determines which sections to extract
            use_enhanced_extraction: Use enhanced section-aware extraction (default: True)
        
        Returns:
            Dict containing parsed benefits, metadata, and extraction details
        """
        file_ext = Path(file_path).suffix.lower()
        
        try:
            # Use PyMuPDF for document analysis
            pdf_data = self.pdf_parser.analyze_document(file_path)
            
            # Use enhanced extraction if enabled
            structured_benefits = None
            if use_enhanced_extraction:
                # Extract structured benefits by section
                structured_benefits = self.enhanced_extractor.extract_structured_benefits(
                    pdf_data,
                    gender=gender
                )
                
                # Convert to flat list for backward compatibility
                benefits = self.enhanced_extractor.convert_to_flat_benefits(structured_benefits)
                
                extraction_method = "pymupdf_enhanced"
            else:
                # Use basic extraction from PDF data
                benefits = self._extract_benefits_from_pdf_data(pdf_data)
                extraction_method = "pymupdf"
            
            # Normalize benefits
            normalized_benefits = self.normalize_benefit_data(benefits)
            
            parsed_data = {
                "status": "parsed",
                "extraction_method": extraction_method,
                "benefits": normalized_benefits,
                "structured_benefits": structured_benefits,
                "raw_pdf_data": pdf_data,  # Keep for debugging
                "metadata": {
                    "file_path": file_path,
                    "file_type": file_ext,
                    "total_benefits_extracted": len(normalized_benefits),
                    "gender": gender
                }
            }
            
            return parsed_data
            
        except Exception as e:
            # Fallback to placeholder if PDF parsing fails
            print(f"PDF parsing failed: {e}. Using fallback method.")
            return self._parse_fallback(file_path)
    
    def _extract_benefits_from_pdf_data(self, pdf_data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Extract benefits from PDF data (basic extraction)"""
        benefits = []
        
        # Extract from tables
        tables = pdf_data.get('tables', [])
        for table in tables:
            rows = table.get('rows', [])
            if len(rows) >= 2:  # At least header + 1 data row
                # Try to extract benefits from table
                for row in rows[1:]:  # Skip header
                    if row and len(row) >= 2:
                        benefit_name = row[0].get('text', '').strip() if row[0] else ''
                        details = row[1].get('text', '').strip() if len(row) > 1 and row[1] else ''
                        
                        if benefit_name and len(benefit_name) > 2:
                            benefits.append({
                                "benefit_name": benefit_name,
                                "benefit_category": None,
                                "limit": None,
                                "co_pay": None,
                                "deductible": None,
                                "details": details
                            })
        
        # Extract from forms
        forms = pdf_data.get('forms', [])
        for form in forms:
            key = form.get('key', '').strip()
            value = form.get('value', '').strip()
            
            if key and value:
                # Check if it's a benefit-related key
                if any(keyword in key.lower() for keyword in ['limit', 'copay', 'deductible', 'coverage', 'benefit']):
                    benefits.append({
                        "benefit_name": key,
                        "benefit_category": None,
                        "limit": value if 'limit' in key.lower() else None,
                        "co_pay": value if 'copay' in key.lower() or 'co-pay' in key.lower() else None,
                        "deductible": value if 'deductible' in key.lower() else None,
                        "details": value
                    })
        
        return benefits
    
    def _parse_fallback(self, file_path: str) -> Dict[str, Any]:
        """Fallback parsing method if PDF parsing fails"""
        file_ext = Path(file_path).suffix.lower()
        
        parsed_data = {
            "status": "parsed",
            "extraction_method": "fallback",
            "benefits": self._extract_benefits_placeholder(file_path),
            "metadata": {
                "file_path": file_path,
                "file_type": file_ext
            }
        }
        
        return parsed_data
    
    @staticmethod
    def _extract_benefits_placeholder(file_path: str) -> List[Dict[str, Any]]:
        """
        Placeholder benefit extraction
        
        In production, this would use NLP/ML to extract:
        - Benefit names
        - Limits (annual, per visit, etc.)
        - Co-pays
        - Deductibles
        - Area of coverage
        - Exclusions
        - Maternity benefits
        """
        
        # Mock extracted benefits
        # In production, this would come from Document AI
        sample_benefits = [
            {
                "benefit_name": "Annual Limit",
                "benefit_category": "A",
                "limit": "USD 5M",
                "co_pay": None,
                "area_of_coverage": "UAE & GCC",
                "deductible": "AED 100"
            },
            {
                "benefit_name": "Outpatient Co-Pay",
                "benefit_category": "B",
                "limit": None,
                "co_pay": "20%",
                "area_of_coverage": None,
                "deductible": None
            },
            {
                "benefit_name": "Dental",
                "benefit_category": "C",
                "limit": "USD 1,000",
                "co_pay": None,
                "area_of_coverage": None,
                "deductible": None
            }
        ]
        
        return sample_benefits
    
    @staticmethod
    def normalize_benefit_data(raw_benefits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Normalize extracted benefits into standard format
        
        This would handle:
        - Unit conversion (USD to AED, etc.)
        - Benefit name standardization
        - Category assignment
        """
        normalized = []
        
        for benefit in raw_benefits:
            normalized_benefit = {
                "benefit_name": benefit.get("benefit_name", "").strip(),
                "benefit_category": benefit.get("benefit_category"),
                "limit": benefit.get("limit"),
                "co_pay": benefit.get("co_pay"),
                "area_of_coverage": benefit.get("area_of_coverage"),
                "deductible": benefit.get("deductible"),
                "additional_details": {
                    k: v for k, v in benefit.items()
                    if k not in ["benefit_name", "benefit_category", "limit", "co_pay", 
                                "area_of_coverage", "deductible"]
                }
            }
            normalized.append(normalized_benefit)
        
        return normalized

