"""
PyMuPDF-based PDF parser for text-based PDFs
Extracts text, tables, and structured data from PDF documents
"""
from typing import Dict, Any, List, Optional
from pathlib import Path
import re


class PDFParser:
    """PDF parser using PyMuPDF (fitz) for text-based PDFs"""
    
    def __init__(self):
        """Initialize PDF parser"""
        try:
            import fitz  # PyMuPDF
            self.fitz = fitz
        except ImportError:
            raise ImportError(
                "PyMuPDF is required for PDF parsing. "
                "Install with: pip install PyMuPDF"
            )
    
    def analyze_document(self, file_path: str) -> Dict[str, Any]:
        """
        Analyze PDF document and extract text, tables, and forms
        
        Args:
            file_path: Path to PDF file
            
        Returns:
            Dict with structure matching Textract output:
            {
                "status": "success",
                "extraction_method": "pymupdf",
                "raw_text": str,
                "tables": List[Dict],
                "forms": List[Dict],
                "queries": List[Dict],
                "blocks": List[Dict],
                "metadata": {...}
            }
        """
        file_ext = Path(file_path).suffix.lower()
        
        if file_ext != '.pdf':
            raise ValueError(f"Unsupported file format: {file_ext}. Only PDF files are supported.")
        
        # Open PDF document
        pdf_document = self.fitz.open(file_path)
        total_pages = len(pdf_document)
        
        # Extract text from all pages
        full_text_parts = []
        all_tables = []
        all_forms = []
        all_blocks = []
        
        for page_num in range(total_pages):
            page = pdf_document[page_num]
            
            # Extract text
            page_text = page.get_text()
            if page_text.strip():
                full_text_parts.append(f"--- Page {page_num + 1} ---\n{page_text}")
            
            # Extract tables using PyMuPDF's table detection
            page_tables = self._extract_tables_from_page(page, page_num)
            all_tables.extend(page_tables)
            
            # Extract forms (key-value pairs) from text
            page_forms = self._extract_forms_from_text(page_text, page_num)
            all_forms.extend(page_forms)
            
            # Extract blocks (text blocks with position info)
            page_blocks = self._extract_blocks_from_page(page, page_num)
            all_blocks.extend(page_blocks)
        
        pdf_document.close()
        
        # Combine all text
        combined_text = "\n\n".join(full_text_parts)
        
        if not combined_text.strip():
            raise ValueError("No text could be extracted from PDF. The PDF might be image-based.")
        
        return {
            "status": "success",
            "extraction_method": "pymupdf",
            "raw_text": combined_text,
            "tables": all_tables,
            "forms": all_forms,
            "queries": [],  # PyMuPDF doesn't have query feature, but keep for compatibility
            "blocks": all_blocks,
            "metadata": {
                "file_path": file_path,
                "file_type": ".pdf",
                "total_pages": total_pages,
                "text_length": len(combined_text)
            }
        }
    
    def _extract_tables_from_page(self, page, page_num: int) -> List[Dict]:
        """
        Extract tables from a PDF page
        
        PyMuPDF can detect tables using find_tables() method
        Returns tables in format compatible with Textract output
        """
        tables = []
        
        try:
            # Try using pymupdf_layout for better layout analysis if available
            use_layout = False
            try:
                import pymupdf_layout
                use_layout = True
            except ImportError:
                pass
            
            # Try to find tables using PyMuPDF's table detection
            page_tables = page.find_tables()
            
            for table_idx, table in enumerate(page_tables):
                # Extract table data
                table_data = table.extract()
                
                # Convert to Textract-compatible format
                rows = []
                for row in table_data:
                    cells = []
                    for col_idx, cell_text in enumerate(row):
                        # Clean up cell text - remove URLs and garbage
                        cell_text_str = str(cell_text) if cell_text else ""
                        # Remove URLs
                        import re
                        cell_text_str = re.sub(r'https?://\S+|www\.\S+', '', cell_text_str)
                        # Remove email-like patterns
                        cell_text_str = re.sub(r'\S+@\S+', '', cell_text_str)
                        # Clean up extra whitespace
                        cell_text_str = ' '.join(cell_text_str.split())
                        
                        cells.append({
                            "text": cell_text_str,
                            "column_index": col_idx
                        })
                    rows.append(cells)
                
                tables.append({
                    "id": f"table_{page_num}_{table_idx}",
                    "rows": rows,
                    "page": page_num + 1
                })
        except Exception as e:
            # If table detection fails, try alternative method
            # Extract tables from text using pattern matching
            page_text = page.get_text()
            text_tables = self._extract_tables_from_text(page_text, page_num)
            tables.extend(text_tables)
        
        return tables
    
    def _extract_tables_from_text(self, text: str, page_num: int) -> List[Dict]:
        """
        Extract table-like structures from text using pattern matching
        This is a fallback when PyMuPDF's find_tables() doesn't work
        """
        tables = []
        lines = text.split('\n')
        
        # Look for table patterns (multiple columns separated by spaces/tabs)
        current_table = []
        min_columns = 2  # Minimum columns to consider as table
        
        for line in lines:
            line = line.strip()
            if not line:
                continue
            
            # Check if line looks like a table row (multiple columns)
            # Split by multiple spaces or tabs
            columns = re.split(r'\s{2,}|\t+', line)
            
            if len(columns) >= min_columns:
                # This looks like a table row
                cells = []
                for col_idx, cell_text in enumerate(columns):
                    cells.append({
                        "text": cell_text.strip(),
                        "column_index": col_idx
                    })
                current_table.append(cells)
            else:
                # End of table, save if we have rows
                if len(current_table) >= 2:  # At least header + 1 data row
                    tables.append({
                        "id": f"text_table_{page_num}_{len(tables)}",
                        "rows": current_table,
                        "page": page_num + 1
                    })
                current_table = []
        
        # Save last table if exists
        if len(current_table) >= 2:
            tables.append({
                "id": f"text_table_{page_num}_{len(tables)}",
                "rows": current_table,
                "page": page_num + 1
            })
        
        return tables
    
    def _extract_forms_from_text(self, text: str, page_num: int) -> List[Dict]:
        """
        Extract key-value pairs (forms) from text
        Looks for patterns like "Key: Value" or "Key - Value"
        """
        forms = []
        lines = text.split('\n')
        
        # Patterns for key-value pairs
        patterns = [
            r'^([^:]+):\s*(.+)$',  # "Key: Value"
            r'^([^-]+)-\s*(.+)$',  # "Key - Value"
            r'^([A-Z][^:]+?):\s*(.+)$',  # "Capitalized Key: Value"
        ]
        
        for line in lines:
            line = line.strip()
            if not line or len(line) < 3:
                continue
            
            for pattern in patterns:
                match = re.match(pattern, line)
                if match:
                    key = match.group(1).strip()
                    value = match.group(2).strip()
                    
                    # Filter out common false positives
                    if len(key) > 2 and len(value) > 0:
                        # Skip if it looks like a table header or page number
                        if not re.match(r'^(Page|Ref\.|No\.|#)', key, re.IGNORECASE):
                            forms.append({
                                "key": key,
                                "value": value,
                                "page": page_num + 1
                            })
                    break
        
        return forms
    
    def _extract_blocks_from_page(self, page, page_num: int) -> List[Dict]:
        """
        Extract text blocks with position information
        Returns blocks in format similar to Textract blocks
        """
        blocks = []
        
        try:
            # Get text blocks with position info
            text_dict = page.get_text("dict")
            
            for block in text_dict.get("blocks", []):
                if "lines" in block:  # Text block
                    block_text = ""
                    for line in block["lines"]:
                        for span in line.get("spans", []):
                            block_text += span.get("text", "") + " "
                    
                    if block_text.strip():
                        blocks.append({
                            "BlockType": "LINE",
                            "Text": block_text.strip(),
                            "Page": page_num + 1,
                            "Geometry": {
                                "BoundingBox": {
                                    "Left": block.get("bbox", [0, 0, 0, 0])[0],
                                    "Top": block.get("bbox", [0, 0, 0, 0])[1],
                                    "Width": block.get("bbox", [0, 0, 0, 0])[2] - block.get("bbox", [0, 0, 0, 0])[0],
                                    "Height": block.get("bbox", [0, 0, 0, 0])[3] - block.get("bbox", [0, 0, 0, 0])[1]
                                }
                            }
                        })
        except Exception as e:
            # If block extraction fails, create simple blocks from text
            page_text = page.get_text()
            if page_text.strip():
                blocks.append({
                    "BlockType": "LINE",
                    "Text": page_text.strip(),
                    "Page": page_num + 1
                })
        
        return blocks

