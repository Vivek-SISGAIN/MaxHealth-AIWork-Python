"""
Enhanced TOB extraction service that extracts detailed benefits from 
inpatient, outpatient, and maternity sections in TOB tables
"""
from typing import Dict, Any, List, Optional
import re
import json
from app.config import settings


class EnhancedTOBExtraction:
    """Enhanced extraction for TOB documents with section-aware table parsing"""
    
    def __init__(self):
        """Initialize with LLM settings"""
        self.llm_provider = getattr(settings, 'LLM_PROVIDER', 'openai').lower()
        self.llm_enabled = getattr(settings, 'LLM_ENABLED', True)
    
    def extract_structured_benefits(
        self,
        textract_data: Dict[str, Any],
        gender: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Extract structured benefits from Textract data, organized by section
        
        Args:
            textract_data: Raw Textract response with tables, forms, text
            gender: 'male' or 'female' - determines which sections to extract
            
        Returns:
            Dict with sections: inpatient, outpatient, maternity, and other benefits
        """
        tables = textract_data.get('tables', [])
        forms = textract_data.get('forms', [])
        raw_text = textract_data.get('raw_text', '')
        
        # Step 1: Process all tables - they may contain multiple sections
        # We'll let the table extraction logic detect sections within tables
        structured_benefits = {
            "inpatient": [],
            "outpatient": [],
            "maternity": [],
            "other": []
        }
        
        # Process all tables - section detection happens within each table
        for table_idx, table in enumerate(tables):
            # Start with "OTHER" as default (policy details come first)
            # Section will be updated as we encounter section headers
            table_benefits = self._extract_benefits_from_table(
                table,
                section_type='other'  # Default to OTHER, will be updated by section headers in table
            )
            
            # Group benefits by their detected category
            for benefit in table_benefits:
                category = benefit.get('benefit_category', 'OTHER').upper()
                if category == 'INPATIENT':
                    structured_benefits['inpatient'].append(benefit)
                elif category == 'OUTPATIENT':
                    structured_benefits['outpatient'].append(benefit)
                elif category == 'MATERNITY':
                    structured_benefits['maternity'].append(benefit)
                else:
                    structured_benefits['other'].append(benefit)
        
        # Extract other benefits from forms and general text
        other_benefits = self._extract_other_benefits(forms, raw_text)
        structured_benefits['other'].extend(other_benefits)
        
        # Deduplicate and merge multi-line benefits
        for section in structured_benefits:
            seen = {}
            unique_benefits = []
            
            for benefit in structured_benefits[section]:
                benefit_name = benefit.get('benefit_name', '').strip()
                benefit_name_key = benefit_name.lower().strip()
                details = benefit.get('details', '')
                
                # Check if this is a continuation of a previous benefit
                # Look for patterns like: "Accommodation of an accompanying person in" followed by "the same room..."
                is_continuation = False
                if unique_benefits:
                    prev_benefit = unique_benefits[-1]
                    prev_name = prev_benefit.get('benefit_name', '')
                    prev_details = prev_benefit.get('details', '')
                    
                    # If previous benefit name doesn't end with punctuation and current doesn't start with capital,
                    # or if they're clearly parts of the same sentence
                    # Also check if previous has details but current doesn't (might be continuation)
                    if (prev_name and benefit_name and
                        (not prev_name[-1] in '.!?' and 
                         (benefit_name[0].islower() or 
                          prev_name.endswith(' in') or prev_name.endswith(' by') or
                          prev_name.endswith(' and') or prev_name.endswith(' or') or
                          prev_name.endswith(' of') or prev_name.endswith(' to')))):
                        # Merge them
                        merged_name = f"{prev_name} {benefit_name}"
                        prev_benefit['benefit_name'] = merged_name
                        # If current has details, use them (prefer current details)
                        if details:
                            prev_benefit['details'] = details
                        elif not prev_details:
                            # If neither has details, keep looking
                            pass
                        is_continuation = True
                
                if not is_continuation:
                    # Check for exact duplicates or near-duplicates
                    # Also check if current name is a substring of existing or vice versa
                    is_duplicate = False
                    existing_benefit = None
                    
                    if benefit_name_key:
                        # Check exact match
                        if benefit_name_key in seen:
                            is_duplicate = True
                            existing_benefit = seen[benefit_name_key]
                        else:
                            # Check if it's a substring of an existing benefit (partial match)
                            for existing_key, existing in seen.items():
                                if (benefit_name_key in existing_key or existing_key in benefit_name_key) and len(benefit_name_key) > 10:
                                    # Prefer the longer, more complete name
                                    if len(benefit_name) > len(existing.get('benefit_name', '')):
                                        # Current is more complete, replace existing
                                        seen.pop(existing_key)
                                        seen[benefit_name_key] = benefit
                                        unique_benefits.remove(existing)
                                        unique_benefits.append(benefit)
                                        is_duplicate = True
                                        existing_benefit = benefit
                                    else:
                                        # Existing is more complete, skip current
                                        is_duplicate = True
                                        existing_benefit = existing
                                    break
                    
                    if not is_duplicate and benefit_name_key:
                        seen[benefit_name_key] = benefit
                        unique_benefits.append(benefit)
                    elif existing_benefit:
                        # Merge details if it's a duplicate
                        if details and not existing_benefit.get('details'):
                            existing_benefit['details'] = details
                        if benefit.get('limit') and not existing_benefit.get('limit'):
                            existing_benefit['limit'] = benefit.get('limit')
            
            structured_benefits[section] = unique_benefits
        
        # Step 3: Use LLM to summarize and structure benefits
        if self.llm_enabled:
            structured_benefits = self._summarize_with_llm(structured_benefits, raw_text)
        
        return structured_benefits
    
    def _identify_sections(
        self,
        tables: List[Dict],
        raw_text: str
    ) -> Dict[str, Any]:
        """
        Identify inpatient, outpatient, and maternity sections in tables/text
        
        Returns:
            Dict with section markers: {'inpatient': {...}, 'outpatient': {...}, 'maternity': {...}}
        """
        sections = {}
        text_lower = raw_text.lower()
        
        # Look for section headers in text
        inpatient_patterns = [
            r'in-?patient\s+benefits?',
            r'category\s+a\s+benefits?',
            r'hospital\s+accommodation',
            r'inpatient\s+services?'
        ]
        
        outpatient_patterns = [
            r'out-?patient\s+benefits?',
            r'category\s+b\s+benefits?',
            r'general\s+outpatient',
            r'outpatient\s+services?'
        ]
        
        maternity_patterns = [
            r'maternity\s+benefits?',
            r'maternity\s+services?',
            r'pregnancy\s+and\s+delivery',
            r'obstetric\s+benefits?'
        ]
        
        # Find section positions in text
        for pattern in inpatient_patterns:
            match = re.search(pattern, text_lower, re.IGNORECASE)
            if match:
                sections['inpatient'] = {
                    'start_pos': match.start(),
                    'end_pos': None,  # Will be determined by next section
                    'header_text': match.group(0)
                }
                break
        
        for pattern in outpatient_patterns:
            match = re.search(pattern, text_lower, re.IGNORECASE)
            if match:
                sections['outpatient'] = {
                    'start_pos': match.start(),
                    'end_pos': None,
                    'header_text': match.group(0)
                }
                break
        
        for pattern in maternity_patterns:
            match = re.search(pattern, text_lower, re.IGNORECASE)
            if match:
                sections['maternity'] = {
                    'start_pos': match.start(),
                    'end_pos': None,
                    'header_text': match.group(0)
                }
                break
        
        # Identify tables that belong to each section
        for i, table in enumerate(tables):
            table_text = self._get_table_text(table).lower()
            
            # Check if table belongs to inpatient section
            if any(re.search(pattern, table_text, re.IGNORECASE) for pattern in inpatient_patterns):
                if 'inpatient' not in sections:
                    sections['inpatient'] = {}
                if 'tables' not in sections['inpatient']:
                    sections['inpatient']['tables'] = []
                sections['inpatient']['tables'].append(i)
            
            # Check if table belongs to outpatient section
            if any(re.search(pattern, table_text, re.IGNORECASE) for pattern in outpatient_patterns):
                if 'outpatient' not in sections:
                    sections['outpatient'] = {}
                if 'tables' not in sections['outpatient']:
                    sections['outpatient']['tables'] = []
                sections['outpatient']['tables'].append(i)
            
            # Check if table belongs to maternity section
            if any(re.search(pattern, table_text, re.IGNORECASE) for pattern in maternity_patterns):
                if 'maternity' not in sections:
                    sections['maternity'] = {}
                if 'tables' not in sections['maternity']:
                    sections['maternity']['tables'] = []
                sections['maternity']['tables'].append(i)
        
        return sections
    
    def _extract_section_benefits(
        self,
        section_info: Dict[str, Any],
        all_tables: List[Dict],
        raw_text: str,
        section_type: str
    ) -> List[Dict[str, Any]]:
        """
        Extract all benefits from a specific section (inpatient/outpatient/maternity)
        """
        benefits = []
        
        # Extract from tables in this section
        if section_info.get('tables'):
            for table_idx in section_info['tables']:
                if table_idx < len(all_tables):
                    table_benefits = self._extract_benefits_from_table(
                        all_tables[table_idx],
                        section_type
                    )
                    benefits.extend(table_benefits)
        
        # Extract from text in this section
        if section_info.get('start_pos') is not None:
            section_text = self._extract_section_text(
                raw_text,
                section_info['start_pos'],
                section_info.get('end_pos')
            )
            text_benefits = self._extract_benefits_from_text(section_text, section_type)
            benefits.extend(text_benefits)
        
        return benefits
    
    def _extract_benefits_from_table(
        self,
        table: Dict,
        section_type: str
    ) -> List[Dict[str, Any]]:
        """Extract benefits from a table structure - handles 2-column tables (benefit name, details)"""
        benefits = []
        rows = table.get('rows', [])
        
        if not rows:
            return benefits
        
        # Dynamically detect table structure
        # Most TOB tables are 2-column: Benefit Name | Details
        # But some may have more columns or different structures (e.g., column 0 empty, benefits in column 1)
        benefit_name_idx = 0
        details_idx = None
        
        # Analyze first few rows to detect structure
        if len(rows) > 0:
            # Check if first column is often empty (benefits might start in column 1)
            first_col_empty_count = 0
            second_col_has_data = 0
            first_col_has_data = 0
            
            for row in rows[:10]:
                if row and len(row) > 0:
                    first_cell = row[0].get('text', '').strip() if row[0] else ''
                    if not first_cell or len(first_cell) < 2:
                        first_col_empty_count += 1
                    else:
                        first_col_has_data += 1
                    if len(row) > 1:
                        second_cell = row[1].get('text', '').strip() if row[1] else ''
                        if second_cell and len(second_cell) > 2:
                            second_col_has_data += 1
            
            # If first column has data in most rows, use standard structure
            # Only use column 1 if first column is consistently empty
            if first_col_has_data > first_col_empty_count and first_col_has_data > 0:
                # Standard 2-column structure - benefits in column 0
                benefit_name_idx = 0
                details_idx = 1 if len(rows[0]) > 1 else None
            elif first_col_empty_count > len(rows[:10]) * 0.5 and second_col_has_data > 0:
                # Benefits likely start in column 1
                benefit_name_idx = 1
                details_idx = 2 if len(rows[0]) > 2 else None
            else:
                # Default to standard structure
                benefit_name_idx = 0
                details_idx = 1 if len(rows[0]) > 1 else None
            
            # Check if there's a header row that might indicate column structure
            for i, row in enumerate(rows[:5]):
                if row and len(row) >= 2:
                    # Check if this looks like a header row
                    row_text = ' '.join([cell.get('text', '') for cell in row if cell.get('text')]).lower()
                    if 'benefit' in row_text or 'value' in row_text or 'details' in row_text:
                        # This is likely a header, find which column has "value" or "details"
                        for col_idx, cell in enumerate(row):
                            cell_text = cell.get('text', '').lower() if cell else ''
                            if 'value' in cell_text or 'details' in cell_text or 'limit' in cell_text:
                                details_idx = col_idx
                                # Benefit name is usually the other column
                                benefit_name_idx = 0 if col_idx > 0 else 1
                                break
                        break
        
        # Track current section as we iterate through rows
        # Tables can contain multiple sections (inpatient, outpatient, etc.)
        # Start with OTHER (policy details) until we hit a section header
        current_section = 'OTHER'
        
        # Check if first few rows look like they're continuing from a benefit section
        # (e.g., if table starts with actual benefits, not policy details)
        if len(rows) > 0:
            first_row = rows[0]
            if len(first_row) >= 2:
                first_benefit = first_row[0].get('text', '').strip() if first_row[0] else ''
                first_details = first_row[1].get('text', '').strip() if len(first_row) > 1 and first_row[1] else ''
                first_lower = first_benefit.lower()
                
                # If first row looks like an inpatient benefit (not a policy detail)
                if (first_details and 
                    first_details.lower() not in ['nextcare', 'gn', 'rn2', 'dha'] and
                    not any(kw in first_lower for kw in ['policy', 'tpa', 'sum insured', 'network', 'territorial', 'coverage criteria', 'pre-existing', 'regulatory'])):
                    # Check if it matches common inpatient benefit patterns
                    if any(kw in first_lower for kw in ['room', 'doctor', 'surgeon', 'accommodation', 'ambulance', 'parent']):
                        current_section = 'INPATIENT'
        
        # Extract data rows
        for row in rows:
            if not row or len(row) < 1:
                continue
            
            # Get benefit name from detected column
            benefit_name = None
            if benefit_name_idx < len(row):
                benefit_name_cell = row[benefit_name_idx]
                benefit_name = benefit_name_cell.get('text', '').strip() if benefit_name_cell else None
                if benefit_name:
                    # Clean up newlines and extra spaces
                    benefit_name = ' '.join(benefit_name.split())
            
            # If benefit name column is empty, try next column (for tables where first col is empty)
            if (not benefit_name or len(benefit_name) < 2) and len(row) > 1:
                # Try column 1 if column 0 is empty
                if benefit_name_idx == 0:
                    alt_cell = row[1] if len(row) > 1 else None
                    alt_text = alt_cell.get('text', '').strip() if alt_cell else None
                    if alt_text and len(alt_text) > 2:
                        benefit_name = ' '.join(alt_text.split())
                        benefit_name_idx = 1
                        details_idx = 2 if len(row) > 2 else None
            
            # Skip if no benefit name or too short
            if not benefit_name or len(benefit_name) < 2:
                continue
            
            # Check if this row is a section header
            benefit_name_lower = benefit_name.lower()
            
            # Detect section headers and update current section
            # Check for various header patterns
            if ('in-patient' in benefit_name_lower or 'inpatient' in benefit_name_lower or
                (benefit_name_lower == 'inpatient benefits')):
                current_section = 'INPATIENT'
                continue  # Skip section headers
            elif ('out-patient' in benefit_name_lower or 'outpatient' in benefit_name_lower or
                  'out-patient coverage' in benefit_name_lower or 'outpatient coverage' in benefit_name_lower):
                current_section = 'OUTPATIENT'
                continue  # Skip section headers
            elif 'maternity' in benefit_name_lower:
                current_section = 'MATERNITY'
                continue  # Skip section headers
            elif 'other benefits' in benefit_name_lower or 'additional benefits' in benefit_name_lower:
                current_section = 'OTHER'
                continue  # Skip section headers
            
            # Clean benefit name - remove URLs, email addresses, and garbage text
            import re
            # Remove URLs
            benefit_name = re.sub(r'https?://\S+|www\.\S+', '', benefit_name)
            # Remove email-like patterns
            benefit_name = re.sub(r'\S+@\S+', '', benefit_name)
            # Remove quotation numbers and similar metadata
            benefit_name = re.sub(r'medical\s+quotation\s+no\.?\s*:?\s*\w+', '', benefit_name, flags=re.IGNORECASE)
            benefit_name = re.sub(r'quotation\s+no\.?\s*:?\s*\w+', '', benefit_name, flags=re.IGNORECASE)
            # Remove garbage text (random character strings, file paths, etc.)
            benefit_name = re.sub(r'[a-z]{20,}', '', benefit_name, flags=re.IGNORECASE)  # Remove long random strings
            benefit_name = re.sub(r'\.aspx\?pid=\w+', '', benefit_name, flags=re.IGNORECASE)  # Remove URL parameters
            benefit_name = re.sub(r'[^\w\s\-\(\)\/\.,:;]+', '', benefit_name)  # Keep only alphanumeric and common punctuation
            # Clean up extra whitespace
            benefit_name = ' '.join(benefit_name.split())
            benefit_name_lower = benefit_name.lower()
            
            # Skip if benefit name is now empty or too short after cleaning
            if not benefit_name or len(benefit_name) < 2:
                continue
            
            # Skip if it looks like garbage (random characters, no vowels, etc.)
            if len(benefit_name) > 5:
                # Check if it has reasonable word structure (at least some vowels)
                vowel_count = sum(1 for c in benefit_name_lower if c in 'aeiou')
                if vowel_count < len(benefit_name) * 0.1:  # Less than 10% vowels = likely garbage
                    continue
                # Check if it's mostly random characters
                if re.search(r'[a-z]{10,}[0-9]{5,}|[0-9]{5,}[a-z]{10,}', benefit_name_lower):
                    continue
            
            # Skip page numbers, reference numbers, and other metadata
            skip_patterns = [
                r'^page\s+\d+\s+of\s+\d+',
                r'^ref\.?\s*no\.?',
                r'^\d{1,2}\s+(feb|jan|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)',
                r'^category\s+[a-z]$',  # Skip "Category A", "Category B"
                r'^benefits?$',  # Skip standalone "Benefits" or "Benefit"
                r'^values?$',  # Skip standalone "Values" or "Value"
                r'^policy\s+details?$',  # Skip "Policy Details"
                r'^tpa$',  # Skip "TPA"
                r'^medical\s+quotation',  # Skip "Medical Quotation No."
                r'^quotation\s+no\.?',  # Skip quotation numbers
                r'^all\s+benefits\s+mentioned',  # Skip disclaimer text
            ]
            # Note: We DON'T skip "Room type" - it's an actual benefit name
            should_skip = False
            for pattern in skip_patterns:
                if re.match(pattern, benefit_name_lower, re.IGNORECASE):
                    should_skip = True
                    break
            if should_skip:
                continue
            
            # Skip if benefit name is too generic or looks like a header
            if benefit_name_lower in ['sum insured', 'network', 'area of coverage', 'gn', 'rn2', 'class', 'annual limit', 'geographical limit']:
                continue
            
            # Skip if benefit name contains URLs or looks like metadata
            if re.search(r'http|www\.|\.com|\.ae|\.net|\.aspx', benefit_name_lower):
                continue
            
            # Skip if it's clearly garbage (random character sequences)
            # Check for patterns like "XLoNchMlvv7nn4ajOUOrpdm" (mixed case random chars)
            # But don't flag legitimate long words like "pharmaceuticals"
            # Check for very long sequences without spaces (likely garbage)
            if len(benefit_name) > 20 and ' ' not in benefit_name:
                # Very long single word without spaces - check if it's random
                # Legitimate words usually have vowels distributed throughout
                vowel_positions = [i for i, c in enumerate(benefit_name_lower) if c in 'aeiou']
                if len(vowel_positions) < len(benefit_name) * 0.2:
                    # Less than 20% vowels = likely garbage
                    continue
            # Check for long number sequences
            if re.search(r'[0-9]{10,}', benefit_name_lower):
                # Long sequences of numbers = likely garbage
                continue
            
            # Check for mixed case random strings (like "XLoNchMlvv7nn4ajOUOrpdm")
            if len(benefit_name) > 8:
                # Count case changes (indicates random mixed case)
                case_changes = sum(1 for i in range(1, len(benefit_name)) 
                                 if benefit_name[i].isupper() != benefit_name[i-1].isupper())
                if case_changes > len(benefit_name) * 0.3:  # More than 30% case changes = likely garbage
                    continue
                
                # Check if it's mostly consonants (random string pattern)
                consonants = sum(1 for c in benefit_name_lower if c.isalpha() and c not in 'aeiou')
                total_letters = sum(1 for c in benefit_name_lower if c.isalpha())
                if total_letters > 0 and consonants / total_letters > 0.75:  # More than 75% consonants = likely garbage
                    continue
                
                # Check for patterns like "XLoNchMlvv7nn4ajOUOrpdm" - alternating case with numbers
                if re.search(r'[A-Z][a-z]{2,}[A-Z][a-z]{2,}[A-Z]', benefit_name):
                    # Pattern of alternating case = likely garbage
                    continue
            
            # Get details - try multiple columns if 2-column assumption fails
            details_text = None
            
            # First try the standard 2-column approach
            if details_idx is not None and details_idx < len(row):
                details_cell = row[details_idx]
                details_text = details_cell.get('text', '').strip() if details_cell else None
            
            # If no details in expected column, try other columns (for multi-column tables)
            if not details_text and len(row) > (details_idx or 1):
                # Try columns after benefit name
                start_col = (details_idx or benefit_name_idx + 1) if details_idx else (benefit_name_idx + 1)
                for col_idx in range(start_col, min(len(row), 5)):  # Check up to 5 columns
                    if col_idx == benefit_name_idx:
                        continue  # Skip benefit name column
                    cell = row[col_idx]
                    cell_text = cell.get('text', '').strip() if cell else None
                    if cell_text and len(cell_text) > 2:
                        # Check if this looks like a value/details (not a header)
                        cell_lower = cell_text.lower()
                        # Skip if it looks like a header or metadata
                        if (not any(kw in cell_lower for kw in ['benefit', 'value', 'details', 'limit', 'coverage', 'additional']) and
                            not re.search(r'http|www\.|\.com|quotation', cell_lower)):
                            details_text = cell_text
                            details_idx = col_idx  # Update for future rows
                            break
            
            if details_text:
                # Clean up details - remove URLs and garbage
                details_text = re.sub(r'https?://\S+|www\.\S+', '', details_text)
                details_text = re.sub(r'\S+@\S+', '', details_text)
                # Clean up newlines and extra spaces
                details_text = ' '.join(details_text.split())
            
            # Skip if both columns are empty or if it's clearly not a benefit
            # But be more lenient - some benefits might not have details
            # However, if details is same as benefit name, it's likely not a real benefit
            if details_text and details_text.lower().strip() == benefit_name.lower().strip():
                # Details same as name - likely a header or duplicate, skip
                continue
            
            if not details_text and len(benefit_name) < 10:
                # Very short names without details are likely headers/metadata
                continue
            
            # Filter out policy details and administrative information (not actual benefits)
            policy_detail_keywords = [
                'territorial scope', 'coverage criteria', 'pre-existing', 'chronic conditions',
                'regulatory compliance', 'claims settlement', 'basis of settlement',
                'new born cover', 'general', 'additional benefits', 'emergency treatments',
                'geographical limit', 'annual limit', 'class', 'network'
            ]
            if any(keyword in benefit_name_lower for keyword in policy_detail_keywords):
                # These should go to "other" category, not inpatient/outpatient
                current_section = 'OTHER'
            
            # Detect if this is actually a benefit or just a question/header
            # Questions usually end with "?" and have "Yes/No" answers
            is_question = benefit_name.strip().endswith('?')
            if is_question:
                if details_text and details_text.lower().strip() in ['yes', 'no', 'covered', 'not covered']:
                    # This is a coverage question, not a benefit - skip it
                    continue
                else:
                    # Question without clear answer - mark as other
                    current_section = 'OTHER'
            
            # Also filter out benefits with "No" as details (coverage exclusions, not benefits)
            if details_text and details_text.lower().strip() == 'no':
                # This is a coverage exclusion, not a benefit - skip it
                continue
            
            # Skip if it's clearly not a benefit (too long, looks like description)
            # But be lenient - some benefit names are legitimately long
            if len(benefit_name) > 500:
                # Very long text is likely a description or policy text, not a benefit name
                continue
            
            # Check if it's a very long text that looks like policy text (not a benefit)
            if len(benefit_name) > 250:
                # If it's very long and doesn't contain benefit-related keywords, skip
                if not any(kw in benefit_name_lower for kw in ['accommodation', 'room', 'doctor', 'surgeon', 'treatment', 'service', 'coverage', 'benefit', 'limit', 'copay', 'deductible']):
                    continue
            
            # Use the detected section for this benefit
            benefit_category = current_section
            
            # Parse details text to extract structured information
            limit = None
            co_pay = None
            deductible = None
            area_of_coverage = None
            
            if details_text:
                details_lower = details_text.lower()
                
                # Extract limit/amount - be more precise to avoid false matches
                limit_patterns = [
                    r'\b([a-z]{3}\s*[\d,\.]+(?:\s*/\s*(?:day|month|year|visit|annum))?)\b',  # AED 250 / day (word boundary)
                    r'\b([\d,\.]+\s*(?:aed|usd|eur|gbp)\s*(?:/\s*(?:day|month|year|visit|annum))?)\b',  # 250 AED / day
                    r'covered\s+upto\s+annual\s+limit',
                    r'covered\s+up\s+to\s+annual\s+limit',
                    r'upto\s+([a-z]{3}\s*[\d,\.]+)',  # upto AED 5,000
                    r'up\s+to\s+([a-z]{3}\s*[\d,\.]+)',  # up to AED 5,000
                    r'limit\s+of\s+([a-z]{3}\s*[\d,\.]+)',  # limit of AED 60,000
                    r'maximum\s+([a-z]{3}\s*[\d,\.]+)',  # maximum AED 10,000
                    r'(\d+\s+sessions?\s+per\s+(?:member|annum|year))',  # 15 sessions per member
                    r'up\s+to\s+([a-z]{3}\s*[\d,\.]+)\s*per\s+(?:year|annum|member)',  # up to AED 10,000 per year
                    r'coverage\s+up\s+to\s+limit\s+of\s+([a-z]{3}\s*[\d,\.]+)',  # coverage up to limit of AED 10,000
                ]
                for pattern in limit_patterns:
                    match = re.search(pattern, details_text, re.IGNORECASE)
                    if match:
                        if match.lastindex:
                            limit = match.group(1).strip()
                            # Validate it's a reasonable limit (not a fragment)
                            # Check if it looks like a valid limit (starts with currency or number, not a word fragment)
                            if (len(limit) > 2 and 
                                not limit.endswith('ith') and 
                                not limit.endswith('the') and
                                not limit.endswith('ion') and
                                (limit[0].isdigit() or limit[:3].upper() in ['AED', 'USD', 'EUR', 'GBP'])):
                                break
                            else:
                                limit = None  # Invalid fragment, try next pattern
                        else:
                            limit = "Annual Limit"
                            break
                
                # Also check if details_text itself is a simple limit (e.g., "AED 10,000")
                if not limit:
                    simple_limit_match = re.match(r'^([a-z]{3}\s*[\d,\.]+(?:\s*/\s*(?:day|month|year|visit))?)$', details_text, re.IGNORECASE)
                    if simple_limit_match:
                        limit = simple_limit_match.group(1)
                
                # Extract co-pay
                copay_patterns = [
                    r'(\d+%)\s*(?:co-?pay|coinsurance)',
                    r'(\d+%)\s*upto\s+max',
                    r'(\d+%)\s*coinsurance',
                    r'0%\s*co-?pay',
                ]
                for pattern in copay_patterns:
                    match = re.search(pattern, details_text, re.IGNORECASE)
                    if match:
                        co_pay = match.group(1) if match.lastindex else "0%"
                        break
                
                # Extract deductible from details or benefit name
                if 'deductible' in details_lower or 'deductible' in benefit_name_lower:
                    deductible_match = re.search(r'(\d+%|\d+\s*(?:aed|usd|eur|gbp))', details_text, re.IGNORECASE)
                    if deductible_match:
                        deductible = deductible_match.group(1)
                    # Also check for "20% upto max of AED 50" pattern
                    max_match = re.search(r'(\d+%)\s*upto\s+max\s+of\s+([a-z]{3}\s*[\d,\.]+)', details_text, re.IGNORECASE)
                    if max_match:
                        co_pay = max_match.group(1)
                        deductible = max_match.group(2)
                
                # Extract coverage area
                if 'network' in details_lower or ('coverage' in details_lower and 'area' in details_lower):
                    area_of_coverage = details_text[:200]  # Limit length
            
            # Create benefit entry
            benefit = {
                "benefit_name": benefit_name,
                "benefit_category": benefit_category,
                "limit": limit,
                "co_pay": co_pay,
                "deductible": deductible,
                "area_of_coverage": area_of_coverage,
                "details": details_text  # Store full details
            }
            
            benefits.append(benefit)
        
        return benefits
    
    def _extract_section_text(
        self,
        raw_text: str,
        start_pos: int,
        end_pos: Optional[int]
    ) -> str:
        """Extract text for a specific section"""
        if end_pos:
            return raw_text[start_pos:end_pos]
        else:
            # Extract until next section or end of document
            return raw_text[start_pos:start_pos + 5000]  # Limit to 5000 chars
    
    def _extract_benefits_from_text(
        self,
        text: str,
        section_type: str
    ) -> List[Dict[str, Any]]:
        """Extract benefits from text using patterns"""
        benefits = []
        
        # Look for benefit patterns in text
        # This is a simplified extraction - LLM will do better summarization
        lines = text.split('\n')
        current_benefit = None
        
        for line in lines:
            line = line.strip()
            if not line:
                continue
            
            # Look for benefit names (lines that don't start with numbers or special chars)
            if len(line) > 5 and not line[0].isdigit() and not line.startswith('-'):
                # Potential benefit name
                if current_benefit:
                    benefits.append(current_benefit)
                
                current_benefit = {
                    "benefit_name": line,
                    "benefit_category": section_type.upper(),
                    "limit": None,
                    "co_pay": None,
                    "deductible": None
                }
        
        if current_benefit:
            benefits.append(current_benefit)
        
        return benefits
    
    def _extract_other_benefits(
        self,
        forms: List[Dict],
        raw_text: str
    ) -> List[Dict[str, Any]]:
        """Extract other benefits from forms and general text"""
        benefits = []
        
        # Extract from forms
        for form in forms:
            key = form.get('key', '').lower()
            value = form.get('value', '')
            
            if any(keyword in key for keyword in ['annual limit', 'sum insured', 'network', 'coverage area']):
                benefit = {
                    "benefit_name": form.get('key', '').title(),
                    "benefit_category": "GENERAL",
                    "limit": value if 'limit' in key or 'insured' in key else None,
                    "area_of_coverage": value if 'coverage' in key or 'area' in key else None,
                    "co_pay": None,
                    "deductible": None
                }
                benefits.append(benefit)
        
        return benefits
    
    def _summarize_with_llm(
        self,
        structured_benefits: Dict[str, List[Dict[str, Any]]],
        raw_text: str
    ) -> Dict[str, List[Dict[str, Any]]]:
        """
        Use LLM to summarize and structure the extracted benefits
        """
        if not self.llm_enabled:
            return structured_benefits
        
        try:
            # Build prompt for LLM
            prompt = self._build_summarization_prompt(structured_benefits, raw_text)
            
            # Call LLM
            llm_response = self._call_llm(prompt)
            
            # Parse and merge LLM response
            if llm_response and isinstance(llm_response, dict):
                # Merge LLM summaries with extracted benefits
                for section in ['inpatient', 'outpatient', 'maternity', 'other']:
                    if section in llm_response:
                        # Enhance existing benefits with LLM insights
                        structured_benefits[section] = self._merge_llm_insights(
                            structured_benefits.get(section, []),
                            llm_response[section]
                        )
            
        except Exception as e:
            print(f"Warning: LLM summarization failed: {e}. Using extracted benefits as-is.")
        
        return structured_benefits
    
    def _build_summarization_prompt(
        self,
        structured_benefits: Dict[str, List[Dict[str, Any]]],
        raw_text: str
    ) -> str:
        """Build prompt for LLM summarization"""
        prompt = f"""You are an expert at analyzing health insurance Terms of Business (TOB) documents.

I have extracted benefits from a TOB document organized by section. The TOB contains tables with 2 columns:
- Column 1: Benefit Name (e.g., "Room type", "Prescribed Drugs & Medicines")
- Column 2: Details (e.g., "Private", "Covered upto annual limit", "20% upto max of AED 50")

**Extracted Benefits:**

**Inpatient Benefits:**
{json.dumps(structured_benefits.get('inpatient', []), indent=2)}

**Outpatient Benefits:**
{json.dumps(structured_benefits.get('outpatient', []), indent=2)}

**Maternity Benefits:**
{json.dumps(structured_benefits.get('maternity', []), indent=2)}

**Other Benefits:**
{json.dumps(structured_benefits.get('other', []), indent=2)}

**Original TOB Text (for context):**
{raw_text[:4000]}

**IMPORTANT INSTRUCTIONS:**
1. Each benefit should have a CLEAN benefit_name (remove extra text, page numbers, etc.)
2. Extract structured data from the "details" field:
   - If details contains "AED 250 / day" or similar, set limit to that value
   - If details contains "20% upto max of AED 50", set co_pay to "20%" and deductible to "AED 50"
   - If details contains "0% co-pay", set co_pay to "0%"
   - If details contains "Covered upto annual limit", set limit to "Annual Limit"
   - If details contains "15 sessions per member per annum", extract that as limit
3. Remove duplicates and merge similar benefits
4. Standardize benefit names (e.g., "Room type" → "Room Type", "Prescribed Drugs & Medicines" → "Prescribed Drugs & Medicines")
5. Remove benefits that are clearly not benefits (page numbers, reference numbers, section headers)
6. Ensure each benefit has proper structure with benefit_name, limit, co_pay, deductible fields

Return a JSON object with the same structure, but with properly structured and validated benefits:
{{
    "inpatient": [
        {{
            "benefit_name": "Room Type",
            "benefit_category": "INPATIENT",
            "limit": null,
            "co_pay": null,
            "deductible": null,
            "area_of_coverage": null,
            "details": "Private"
        }},
        {{
            "benefit_name": "Doctor, Surgeon, Anesthesist Fees",
            "benefit_category": "INPATIENT",
            "limit": null,
            "co_pay": null,
            "deductible": null,
            "area_of_coverage": null,
            "details": "Covered"
        }}
    ],
    "outpatient": [
        {{
            "benefit_name": "Deductible per Consultation",
            "benefit_category": "OUTPATIENT",
            "limit": null,
            "co_pay": "20%",
            "deductible": "AED 50",
            "area_of_coverage": null,
            "details": "20% upto max of AED 50"
        }},
        {{
            "benefit_name": "Prescribed Drugs & Medicines",
            "benefit_category": "OUTPATIENT",
            "limit": "Annual Limit",
            "co_pay": null,
            "deductible": null,
            "area_of_coverage": null,
            "details": "Covered upto annual limit"
        }}
    ],
    "maternity": [...],
    "other": [...]
}}
"""
        return prompt
    
    def _call_llm(self, prompt: str) -> Dict[str, Any]:
        """Call LLM provider"""
        if self.llm_provider == 'openai':
            return self._call_openai(prompt)
        elif self.llm_provider == 'anthropic':
            return self._call_anthropic(prompt)
        else:
            raise ValueError(f"LLM provider {self.llm_provider} not supported")
    
    def _call_openai(self, prompt: str) -> Dict[str, Any]:
        """Call OpenAI API"""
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
                    {"role": "system", "content": "You are an expert at analyzing health insurance documents. Always return valid JSON."},
                    {"role": "user", "content": prompt}
                ],
                temperature=0.1,
                response_format={"type": "json_object"}
            )
            
            result = json.loads(response.choices[0].message.content)
            return result
        except Exception as e:
            raise ValueError(f"OpenAI API call failed: {str(e)}")
    
    def _call_anthropic(self, prompt: str) -> Dict[str, Any]:
        """Call Anthropic API"""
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
    
    def _merge_llm_insights(
        self,
        extracted_benefits: List[Dict[str, Any]],
        llm_benefits: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Merge LLM insights with extracted benefits"""
        # Use LLM benefits if available, otherwise use extracted
        if llm_benefits and len(llm_benefits) > 0:
            return llm_benefits
        return extracted_benefits
    
    def _get_table_text(self, table: Dict) -> str:
        """Extract all text from a table"""
        text_parts = []
        for row in table.get('rows', []):
            row_text = ' '.join([cell.get('text', '') for cell in row if cell.get('text')])
            text_parts.append(row_text)
        return ' '.join(text_parts)
    
    def convert_to_flat_benefits(
        self,
        structured_benefits: Dict[str, List[Dict[str, Any]]]
    ) -> List[Dict[str, Any]]:
        """
        Convert structured benefits (by section) to flat list for database storage
        """
        flat_benefits = []
        
        for section, benefits in structured_benefits.items():
            for benefit in benefits:
                # Ensure benefit_category is set
                if not benefit.get('benefit_category'):
                    benefit['benefit_category'] = section.upper()
                
                # Preserve all fields including details
                flat_benefit = {
                    "benefit_name": benefit.get("benefit_name", ""),
                    "benefit_category": benefit.get("benefit_category"),
                    "limit": benefit.get("limit"),
                    "co_pay": benefit.get("co_pay"),
                    "deductible": benefit.get("deductible"),
                    "area_of_coverage": benefit.get("area_of_coverage"),
                    "details": benefit.get("details"),  # Preserve details field
                    "additional_details": benefit.get("additional_details", {})
                }
                flat_benefits.append(flat_benefit)
        
        return flat_benefits

