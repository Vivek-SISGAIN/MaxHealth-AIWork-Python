"""
Script to extract TOB data from "TOB - DUBAI.pdf" and generate a PDF report
"""
import sys
import os
from pathlib import Path
from datetime import datetime
from typing import Dict, Any, List

# Add the app directory to the path
sys.path.insert(0, str(Path(__file__).parent))

from app.utils.document_parser import DocumentParser
from reportlab.lib.pagesizes import letter, A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_JUSTIFY


def extract_tob_data(file_path: str, gender: str = "male") -> Dict[str, Any]:
    """Extract TOB data from PDF file"""
    print(f"Extracting data from: {file_path}")
    print(f"Gender: {gender}")
    
    parser = DocumentParser()
    
    try:
        parsed_data = parser.parse_document(
            file_path=file_path,
            gender=gender,
            use_enhanced_extraction=True
        )
    except Exception as e:
        print(f"Standard extraction failed: {e}")
        print("Attempting fallback extraction using PyMuPDF...")
        
        # Fallback: Extract text directly using PyMuPDF
        try:
            import fitz  # PyMuPDF
            from app.services.enhanced_tob_extraction import EnhancedTOBExtraction
            
            # Extract text from PDF
            pdf_document = fitz.open(file_path)
            total_pages = len(pdf_document)
            
            full_text = []
            for page_num in range(total_pages):
                page = pdf_document[page_num]
                page_text = page.get_text()
                if page_text.strip():
                    full_text.append(page_text)
            
            pdf_document.close()
            combined_text = "\n\n".join(full_text)
            
            if not combined_text.strip():
                raise ValueError("No text could be extracted from PDF")
            
            print(f"Extracted {len(combined_text)} characters from {total_pages} pages")
            
            # Create mock textract_data structure
            textract_data = {
                'raw_text': combined_text,
                'tables': [],  # We'll extract from text
                'forms': []
            }
            
            # Use enhanced extraction
            enhanced_extractor = EnhancedTOBExtraction()
            structured_benefits = enhanced_extractor.extract_structured_benefits(
                textract_data,
                gender=gender
            )
            
            # Convert to flat list
            benefits = enhanced_extractor.convert_to_flat_benefits(structured_benefits)
            
            parsed_data = {
                "status": "parsed",
                "extraction_method": "pymupdf_fallback",
                "benefits": benefits,
                "structured_benefits": structured_benefits,
                "raw_textract_data": textract_data,
                "metadata": {
                    "file_path": file_path,
                    "file_type": ".pdf",
                    "total_benefits_extracted": len(benefits),
                    "gender": gender
                }
            }
            
        except Exception as fallback_error:
            print(f"Fallback extraction also failed: {fallback_error}")
            # Return empty result
            parsed_data = {
                "status": "failed",
                "extraction_method": "failed",
                "benefits": [],
                "structured_benefits": {
                    "inpatient": [],
                    "outpatient": [],
                    "maternity": [],
                    "other": []
                },
                "metadata": {
                    "file_path": file_path,
                    "file_type": ".pdf",
                    "total_benefits_extracted": 0,
                    "gender": gender,
                    "error": str(fallback_error)
                }
            }
    
    return parsed_data


def format_benefit_value(value: Any) -> str:
    """Format benefit value for display"""
    if value is None:
        return "N/A"
    if isinstance(value, dict):
        return str(value)
    return str(value)


def create_pdf_report(parsed_data: Dict[str, Any], output_path: str, source_file: str):
    """Create a PDF report from extracted TOB data"""
    print(f"Generating PDF report: {output_path}")
    
    # Create PDF document
    doc = SimpleDocTemplate(
        output_path,
        pagesize=A4,
        rightMargin=0.75*inch,
        leftMargin=0.75*inch,
        topMargin=0.75*inch,
        bottomMargin=0.75*inch
    )
    
    # Container for the 'Flowable' objects
    story = []
    
    # Define styles
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        'CustomTitle',
        parent=styles['Heading1'],
        fontSize=20,
        textColor=colors.HexColor('#1a237e'),
        spaceAfter=30,
        alignment=TA_CENTER
    )
    
    heading_style = ParagraphStyle(
        'CustomHeading',
        parent=styles['Heading2'],
        fontSize=14,
        textColor=colors.HexColor('#283593'),
        spaceAfter=12,
        spaceBefore=20
    )
    
    subheading_style = ParagraphStyle(
        'CustomSubHeading',
        parent=styles['Heading3'],
        fontSize=12,
        textColor=colors.HexColor('#3949ab'),
        spaceAfter=10,
        spaceBefore=15
    )
    
    # Title
    story.append(Paragraph("TOB Extraction Report", title_style))
    story.append(Spacer(1, 0.2*inch))
    
    # Metadata section
    metadata = parsed_data.get("metadata", {})
    extraction_method = parsed_data.get("extraction_method", "Unknown")
    total_benefits = parsed_data.get("metadata", {}).get("total_benefits_extracted", 0)
    
    metadata_text = f"""
    <b>Source File:</b> {source_file}<br/>
    <b>Extraction Method:</b> {extraction_method}<br/>
    <b>Total Benefits Extracted:</b> {total_benefits}<br/>
    <b>Extraction Date:</b> {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}<br/>
    <b>Gender:</b> {metadata.get('gender', 'Not specified')}
    """
    story.append(Paragraph(metadata_text, styles['Normal']))
    story.append(Spacer(1, 0.3*inch))
    
    # Get structured benefits
    structured_benefits = parsed_data.get("structured_benefits", {})
    
    # Inpatient Benefits
    if structured_benefits.get("inpatient"):
        story.append(Paragraph("Inpatient Benefits", heading_style))
        story.append(create_benefits_table(structured_benefits["inpatient"]))
        story.append(Spacer(1, 0.2*inch))
    
    # Outpatient Benefits
    if structured_benefits.get("outpatient"):
        story.append(Paragraph("Outpatient Benefits", heading_style))
        story.append(create_benefits_table(structured_benefits["outpatient"]))
        story.append(Spacer(1, 0.2*inch))
    
    # Maternity Benefits
    if structured_benefits.get("maternity"):
        story.append(Paragraph("Maternity Benefits", heading_style))
        story.append(create_benefits_table(structured_benefits["maternity"]))
        story.append(Spacer(1, 0.2*inch))
    
    # Other Benefits
    if structured_benefits.get("other"):
        story.append(Paragraph("Other Benefits", heading_style))
        story.append(create_benefits_table(structured_benefits["other"]))
        story.append(Spacer(1, 0.2*inch))
    
    # If no structured benefits, show flat benefits
    if not structured_benefits or all(not v for v in structured_benefits.values()):
        benefits = parsed_data.get("benefits", [])
        if benefits:
            story.append(Paragraph("All Extracted Benefits", heading_style))
            story.append(create_benefits_table(benefits))
            story.append(Spacer(1, 0.2*inch))
    
    # Summary section
    story.append(PageBreak())
    story.append(Paragraph("Extraction Summary", heading_style))
    
    summary_data = [
        ["Category", "Count"],
        ["Inpatient", str(len(structured_benefits.get("inpatient", [])))],
        ["Outpatient", str(len(structured_benefits.get("outpatient", [])))],
        ["Maternity", str(len(structured_benefits.get("maternity", [])))],
        ["Other", str(len(structured_benefits.get("other", [])))],
        ["Total", str(total_benefits)]
    ]
    
    summary_table = Table(summary_data, colWidths=[4*inch, 2*inch])
    summary_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#3949ab')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 12),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
        ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
        ('GRID', (0, 0), (-1, -1), 1, colors.black),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.lightgrey])
    ]))
    story.append(summary_table)
    
    # Build PDF
    doc.build(story)
    print(f"PDF report generated successfully: {output_path}")


def create_benefits_table(benefits: List[Dict[str, Any]]) -> Table:
    """Create a table from benefits list"""
    if not benefits:
        return Paragraph("No benefits found in this category.", getSampleStyleSheet()['Normal'])
    
    # Table headers
    table_data = [["Benefit Name", "Limit", "Co-Pay", "Deductible", "Coverage Area", "Details"]]
    
    # Add benefit rows
    for benefit in benefits:
        row = [
            format_benefit_value(benefit.get("benefit_name", "")),
            format_benefit_value(benefit.get("limit")),
            format_benefit_value(benefit.get("co_pay")),
            format_benefit_value(benefit.get("deductible")),
            format_benefit_value(benefit.get("area_of_coverage")),
            format_benefit_value(benefit.get("details", ""))[:50]  # Truncate long details
        ]
        table_data.append(row)
    
    # Create table
    table = Table(table_data, colWidths=[2*inch, 1.2*inch, 1*inch, 1.2*inch, 1.2*inch, 1.5*inch])
    table.setStyle(TableStyle([
        # Header row
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#3949ab')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 10),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
        
        # Data rows
        ('BACKGROUND', (0, 1), (-1, -1), colors.white),
        ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 1), (-1, -1), 9),
        ('GRID', (0, 0), (-1, -1), 1, colors.grey),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.lightgrey]),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
    ]))
    
    return table


def main():
    """Main function"""
    # File paths
    script_dir = Path(__file__).parent
    tob_file = script_dir / "TOB - DUBAI.pdf"
    output_file = script_dir / "TOB_Dubai_Extraction_Report.pdf"
    
    # Check if TOB file exists
    if not tob_file.exists():
        print(f"Error: TOB file not found: {tob_file}")
        return
    
    print("=" * 60)
    print("TOB Extraction and Report Generation")
    print("=" * 60)
    print()
    
    try:
        # Extract data (you can change gender to 'female' if needed)
        parsed_data = extract_tob_data(str(tob_file), gender="male")
        
        print()
        print("Extraction completed successfully!")
        print(f"Total benefits extracted: {parsed_data.get('metadata', {}).get('total_benefits_extracted', 0)}")
        print()
        
        # Generate PDF report
        create_pdf_report(parsed_data, str(output_file), tob_file.name)
        
        print()
        print("=" * 60)
        print(f"Report generated: {output_file}")
        print("=" * 60)
        
    except Exception as e:
        print(f"Error: {str(e)}")
        import traceback
        traceback.print_exc()


if __name__ == "__main__":
    main()

