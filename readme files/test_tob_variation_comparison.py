"""
Test script to debug TOB-based variation recommendations
"""
import asyncio
import json
import base64
from app.services.tob_benefit_extraction_service import TOBBenefitExtractionService
from app.services.plan_variation_service import PlanVariationService
from app.database import get_sql_server_db

# Sample base64 PDF (truncated - you'll need to provide the full one)
# This is just for testing the extraction logic

async def test_tob_extraction():
    """Test TOB extraction service"""
    print("Testing TOB extraction...")
    
    # You'll need to provide a test PDF path
    # For now, we'll just test the service initialization
    service = TOBBenefitExtractionService()
    print(f"TOB Extraction Service initialized")
    print(f"Expected benefit pointers: {service.BENEFIT_POINTERS}")
    
    return service

def test_variation_mapping():
    """Test variation name to TOB key mapping"""
    print("\nTesting variation name to TOB key mapping...")
    
    # Sample variation names from plan 866
    variation_names = [
        "Pre-existing and Chronic Conditions",
        "Deductible / Excess on Consultation",
        "Co-Payment on Out Patient",
        "Co-Payment on Pharmacy",
        "Pharmaceuticals/Drugs Sublimit",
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
        "Annual Limit"
    ]
    
    # Expected TOB keys
    expected_tob_keys = [
        "annual_limit",
        "deductible_excess_on_consultation",
        "co_payment_on_out_patient",
        "co_payment_on_pharmacy",
        "pharmaceuticals_drugs_sublimit",
        "health_check",
        "health_check_co_payment",
        "dental",
        "dental_co_payment",
        "dental_major",
        "alternative_medicine",
        "alternative_medicine_co_payment",
        "maternity_limit",
        "maternity_co_pay_op",
        "maternity_co_pay_ip",
        "psychiatry",
        "psychiatry_co_payment",
        "optical",
        "optical_lenses",
        "optical_frames_contact_lenses",
        "optical_co_payment",
        "outpatient_physiotherapy"
    ]
    
    # Mapping from plan_variation_service.py
    variation_to_tob_mapping = {
        "Annual Limit": "annual_limit",
        "Deductible / Excess on Consultation": "deductible_excess_on_consultation",
        "Co-Payment on Out Patient": "co_payment_on_out_patient",
        "Co-Payment on Pharmacy": "co_payment_on_pharmacy",
        "Pharmaceuticals/Drugs Sublimit": "pharmaceuticals_drugs_sublimit",
        "Hospital Accommodation": "hospital_accommodation",
        "Hospital Charges": "hospital_charges",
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
        "Outpatient Physiotherapy": "outpatient_physiotherapy",
        "Pre-existing and Chronic Conditions": None
    }
    
    print("\nVariation Name -> TOB Key Mapping:")
    for var_name in variation_names:
        tob_key = variation_to_tob_mapping.get(var_name)
        status = "✓" if tob_key else "✗ (no mapping)"
        print(f"  {status} {var_name} -> {tob_key}")
    
    unmapped = [v for v in variation_names if v not in variation_to_tob_mapping]
    if unmapped:
        print(f"\n⚠ Unmapped variations: {unmapped}")

if __name__ == "__main__":
    print("=" * 60)
    print("TOB Variation Comparison Debug Script")
    print("=" * 60)
    
    asyncio.run(test_tob_extraction())
    test_variation_mapping()
    
    print("\n" + "=" * 60)
    print("Next steps:")
    print("1. Test with actual TOB PDF to see extracted benefit pointers")
    print("2. Verify that extracted keys match expected TOB keys")
    print("3. Check if comparison logic correctly extracts numeric values")
    print("=" * 60)

