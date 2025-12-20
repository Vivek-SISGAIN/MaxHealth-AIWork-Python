"""Check which variations from products.py list are active in the database"""
import sys
import os

# Add the project root to the path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    from app.database import get_sql_server_db
    from sqlalchemy import text
    
    # List of variations from products.py (lines 3774-3799)
    variation_list = [
        "Annual Limit",
        "Network",
        "Area of Coverage",
        "Deductible / Excess on Consultation",
        "Co-Payment on Out Patient",
        "Co-Payment on Pharmacy",
        "Pharmaceuticals/Drugs Sublimit",
        "Hospital Accommodation",
        "Hospital Charges",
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
        "Outpatient Physiotherapy"
    ]
    
    db = next(get_sql_server_db())
    
    print("=" * 100)
    print("CHECKING WHICH VARIATIONS FROM LIST ARE ACTIVE IN DATABASE")
    print("=" * 100)
    print(f"\n{'#':<4} {'Variation Name':<45} {'Status':<12} {'DB ID':<8} {'DB Name':<45}")
    print("-" * 100)
    
    active_count = 0
    archived_count = 0
    not_found_count = 0
    
    for idx, var_name in enumerate(variation_list, 1):
        query = text("""
            SELECT ID, VariationCategoryName, BenefitCategoryName, IsArchived
            FROM dbo.VariationBenefitCategory
            WHERE VariationCategoryName = :var_name
        """)
        
        result = db.execute(query, {"var_name": var_name})
        row = result.fetchone()
        
        if row:
            db_id = row[0]
            db_name = row[1] or ""
            benefit_category = row[2] or ""
            is_archived = row[3]
            
            if is_archived:
                status = "ARCHIVED"
                archived_count += 1
            else:
                status = "ACTIVE ✓"
                active_count += 1
        else:
            db_id = None
            db_name = ""
            status = "NOT FOUND"
            not_found_count += 1
        
        print(f"{idx:<4} {var_name:<45} {status:<12} {str(db_id) if db_id else 'N/A':<8} {db_name:<45}")
    
    print("\n" + "=" * 100)
    print("SUMMARY:")
    print(f"  Total in list: {len(variation_list)}")
    print(f"  Active in DB: {active_count} ✓")
    print(f"  Archived in DB: {archived_count}")
    print(f"  Not found in DB: {not_found_count}")
    print("=" * 100)
    
    # Also show all active variations in DB (for reference)
    print("\n" + "=" * 100)
    print("ALL ACTIVE VARIATIONS IN DATABASE (for reference):")
    print("=" * 100)
    
    all_active_query = text("""
        SELECT ID, VariationCategoryName, BenefitCategoryName, VariationCategorySequence
        FROM dbo.VariationBenefitCategory
        WHERE IsArchived = 0
        ORDER BY VariationCategorySequence, ID
    """)
    
    all_active_result = db.execute(all_active_query)
    
    print(f"\n{'ID':<6} {'Sequence':<10} {'Variation Category Name':<50} {'Benefit Category':<30}")
    print("-" * 100)
    
    for row in all_active_result:
        print(f"{row[0]:<6} {str(row[3] or ''):<10} {row[1] or '':<50} {row[2] or '':<30}")
    
except Exception as e:
    print(f"Error: {e}")
    import traceback
    traceback.print_exc()

