"""
Test script to extract benefit pointers from BUPA.pdf
"""
import sys
import os
import asyncio
from pathlib import Path

# Add parent directory to path
sys.path.insert(0, str(Path(__file__).parent))

from app.services.tob_benefit_extraction_service import TOBBenefitExtractionService
from app.database import get_sql_server_db
from app.services.plan_variation_service import PlanVariationService

def test_bupa_tob_extraction():
    """Test TOB extraction from BUPA.pdf"""
    pdf_path = "readme files/pdfs/BUPA.pdf"
    
    if not os.path.exists(pdf_path):
        print(f"[ERROR] PDF file not found: {pdf_path}")
        return None
    
    print("=" * 80)
    print("Testing TOB Extraction from BUPA.pdf")
    print("=" * 80)
    print(f"PDF Path: {pdf_path}")
    print(f"File exists: {os.path.exists(pdf_path)}")
    print(f"File size: {os.path.getsize(pdf_path)} bytes")
    print()
    
    try:
        # Initialize extraction service
        print("Initializing TOB Extraction Service...")
        extraction_service = TOBBenefitExtractionService()
        print("[OK] Service initialized")
        print()
        
        # Extract text from PDF first
        print("Extracting text from PDF...")
        pdf_text = extraction_service.extract_text_from_pdf(pdf_path)
        print(f"[OK] Extracted {len(pdf_text)} characters")
        print(f"First 500 characters:")
        print("-" * 80)
        print(pdf_text[:500])
        print("-" * 80)
        print()
        
        # Extract benefit pointers
        print("Extracting benefit pointers using LLM...")
        print("(This may take a moment...)")
        benefit_pointers = extraction_service.extract_benefit_pointers(pdf_path)
        print("[OK] Extraction complete")
        print()
        
        # Display results
        print("=" * 80)
        print("EXTRACTED BENEFIT POINTERS")
        print("=" * 80)
        
        non_null_count = 0
        null_count = 0
        
        for key, value in benefit_pointers.items():
            if value is not None:
                non_null_count += 1
                print(f"[OK] {key}: {value}")
            else:
                null_count += 1
                print(f"[NULL] {key}: null")
        
        print()
        print("=" * 80)
        print("SUMMARY")
        print("=" * 80)
        print(f"Total benefit pointers: {len(benefit_pointers)}")
        print(f"Extracted (non-null): {non_null_count}")
        print(f"Not found (null): {null_count}")
        print(f"Extraction rate: {(non_null_count/len(benefit_pointers)*100):.1f}%")
        print()
        
        # Check which variations can be compared
        print("=" * 80)
        print("VARIATION COMPARISON CHECK")
        print("=" * 80)
        
        variation_to_tob_mapping = {
            "Annual Limit": "annual_limit",
            "Deductible / Excess on Consultation": "deductible_excess_on_consultation",
            "Co-Payment on Out Patient": "co_payment_on_out_patient",
            "Co-Payment on Pharmacy": "co_payment_on_pharmacy",
            "Pharmaceuticals/Drugs Sublimit": "pharmaceuticals_drugs_sublimit",
            "Health Check": "health_check",
            "Health Check - Co-Payment": "health_check_co_payment",
            "Dental": "dental",
            "Dental - Co-Payment": "dental_co_payment",
            "Dental - Major": "dental_major",
            "Alternative Medicine": "alternative_medicine",
            "Alternative Medicine - Co-Payment": "alternative_medicine_co_payment",
            "Maternity Limit": "maternity_limit",
            "Maternity Co-Pay OP": "maternity_co_pay_op",
            "Maternity Co-Pay IP": "maternity_co_pay_ip",
            "Psychiatry": "psychiatry",
            "Psychiatry - Co-Payment": "psychiatry_co_payment",
            "Optical": "optical",
            "Optical - Lenses": "optical_lenses",
            "Optical - Frames & Contact Lenses": "optical_frames_contact_lenses",
            "Optical - Co-Payment": "optical_co_payment",
            "Outpatient Physiotherapy": "outpatient_physiotherapy"
        }
        
        mappable_count = 0
        unmappable_count = 0
        
        for var_name, tob_key in variation_to_tob_mapping.items():
            if tob_key and tob_key in benefit_pointers:
                value = benefit_pointers[tob_key]
                if value is not None:
                    mappable_count += 1
                    print(f"[OK] {var_name} -> {tob_key}: {value}")
                else:
                    unmappable_count += 1
                    print(f"[NULL] {var_name} -> {tob_key}: null (not found in TOB)")
            elif not tob_key:
                print(f"[N/A] {var_name}: No TOB mapping (e.g., Pre-existing Conditions)")
        
        print()
        print(f"Mappable variations with TOB values: {mappable_count}")
        print(f"Mappable variations without TOB values: {unmappable_count}")
        print()
        
        return benefit_pointers
        
    except Exception as e:
        print(f"[ERROR] Error: {str(e)}")
        import traceback
        traceback.print_exc()
        return None

if __name__ == "__main__":
    result = test_bupa_tob_extraction()
    
    if result:
        print("=" * 80)
        print("[SUCCESS] Test completed successfully")
        print("=" * 80)
    else:
        print("=" * 80)
        print("[FAILED] Test failed")
        print("=" * 80)

