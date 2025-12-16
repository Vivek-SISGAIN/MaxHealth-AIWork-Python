"""Script to analyze which plans have variations and what parameters determine variations"""
from app.database import get_sql_server_db
from sqlalchemy import text
from typing import Dict, List, Any
import json

def analyze_plan_variations():
    """Analyze which plans have variations and what determines them"""
    db = next(get_sql_server_db())
    
    try:
        print("=" * 80)
        print("PLAN VARIATIONS ANALYSIS")
        print("=" * 80)
        
        # Get all plans with their variation status
        query = text("""
            SELECT 
                p.ID AS PlanID,
                p.Name AS PlanName,
                p.IsArchived AS PlanIsArchived,
                COUNT(DISTINCT pb.ID) AS TotalCoverages,
                COUNT(DISTINCT CASE WHEN pb.IsArchived = 0 THEN pb.ID END) AS ActiveCoverages,
                COUNT(DISTINCT CASE WHEN b.ConnectedToVariationCategory IS NOT NULL 
                                    AND v.ID IS NOT NULL 
                                    AND v.IsArchived = 0 
                                    AND b.IsArchived = 0 
                                    AND b.IsObsolete = 0 
                                    THEN b.ConnectedToVariationCategory END) AS VariationCount
            FROM dbo.HealthInsurancePlan p
            LEFT JOIN dbo.HealthInsurancePlanCoverage pb ON p.ID = pb.HealthInsurancePlanID
            LEFT JOIN dbo.Benefit b ON pb.BenefitID = b.ID
            LEFT JOIN dbo.VariationBenefitCategory v ON b.ConnectedToVariationCategory = v.ID
            WHERE p.IsArchived = 0
            GROUP BY p.ID, p.Name, p.IsArchived
            ORDER BY VariationCount DESC, p.Name
        """)
        
        # Get variation category IDs separately
        var_ids_query = text("""
            SELECT DISTINCT
                pb.HealthInsurancePlanID AS PlanID,
                b.ConnectedToVariationCategory AS VariationCategoryID
            FROM dbo.HealthInsurancePlanCoverage pb
            JOIN dbo.Benefit b ON pb.BenefitID = b.ID
            JOIN dbo.VariationBenefitCategory v ON b.ConnectedToVariationCategory = v.ID
            WHERE pb.IsArchived = 0
              AND b.IsArchived = 0
              AND b.IsObsolete = 0
              AND b.ConnectedToVariationCategory IS NOT NULL
              AND v.ID IS NOT NULL
              AND v.IsArchived = 0
        """)
        
        result = db.execute(query)
        rows = result.fetchall()
        
        # Get variation category IDs mapping
        var_ids_result = db.execute(var_ids_query)
        var_ids_rows = var_ids_result.fetchall()
        plan_var_ids_map = {}
        for var_row in var_ids_rows:
            plan_id = var_row[0]
            var_id = var_row[1]
            if plan_id not in plan_var_ids_map:
                plan_var_ids_map[plan_id] = []
            if var_id and str(var_id) not in plan_var_ids_map[plan_id]:
                plan_var_ids_map[plan_id].append(str(var_id))
        
        plans_data = []
        for row in rows:
            plan_id = row[0]
            plan_name = row[1]
            plan_is_archived = row[2]
            total_coverages = row[3] or 0
            active_coverages = row[4] or 0
            variation_count = row[5] or 0
            variation_ids = plan_var_ids_map.get(plan_id, [])
            
            plans_data.append({
                "plan_id": plan_id,
                "plan_name": plan_name,
                "plan_is_archived": plan_is_archived,
                "total_coverages": total_coverages,
                "active_coverages": active_coverages,
                "variation_count": variation_count,
                "has_variations": variation_count > 0,
                "variation_category_ids": variation_ids
            })
        
        # Statistics
        total_plans = len(plans_data)
        plans_with_variations = sum(1 for p in plans_data if p["has_variations"])
        plans_without_variations = total_plans - plans_with_variations
        
        print(f"\nSUMMARY STATISTICS")
        print(f"{'=' * 80}")
        print(f"Total Active Plans: {total_plans}")
        print(f"Plans WITH Variations: {plans_with_variations} ({plans_with_variations/total_plans*100:.1f}%)")
        print(f"Plans WITHOUT Variations: {plans_without_variations} ({plans_without_variations/total_plans*100:.1f}%)")
        
        # Analyze what determines variations
        print(f"\nPARAMETERS THAT DETERMINE VARIATIONS")
        print(f"{'=' * 80}")
        
        # Check plans with variations - what do they have?
        plans_with_vars = [p for p in plans_data if p["has_variations"]]
        plans_without_vars = [p for p in plans_data if not p["has_variations"]]
        
        # Average coverages comparison
        avg_coverages_with_vars = sum(p["active_coverages"] for p in plans_with_vars) / len(plans_with_vars) if plans_with_vars else 0
        avg_coverages_without_vars = sum(p["active_coverages"] for p in plans_without_vars) / len(plans_without_vars) if plans_without_vars else 0
        
        print(f"\n1. ACTIVE COVERAGES:")
        print(f"   Plans WITH variations - Avg coverages: {avg_coverages_with_vars:.1f}")
        print(f"   Plans WITHOUT variations - Avg coverages: {avg_coverages_without_vars:.1f}")
        
        # Check if plans without variations have any coverages
        plans_no_vars_no_coverages = [p for p in plans_without_vars if p["active_coverages"] == 0]
        plans_no_vars_with_coverages = [p for p in plans_without_vars if p["active_coverages"] > 0]
        
        print(f"\n2. PLANS WITHOUT VARIATIONS BREAKDOWN:")
        print(f"   Plans with NO coverages: {len(plans_no_vars_no_coverages)}")
        print(f"   Plans WITH coverages but NO variations: {len(plans_no_vars_with_coverages)}")
        
        # Analyze why plans with coverages don't have variations
        if plans_no_vars_with_coverages:
            print(f"\n3. WHY PLANS WITH COVERAGES DON'T HAVE VARIATIONS:")
            sample_plan_id = plans_no_vars_with_coverages[0]["plan_id"]
            
            check_query = text("""
                SELECT 
                    COUNT(DISTINCT pb.ID) AS TotalCoverages,
                    COUNT(DISTINCT CASE WHEN b.ConnectedToVariationCategory IS NOT NULL THEN pb.ID END) AS CoveragesWithVariationRef,
                    COUNT(DISTINCT CASE WHEN b.ConnectedToVariationCategory IS NOT NULL 
                                        AND v.ID IS NULL THEN pb.ID END) AS CoveragesWithInvalidVariationRef,
                    COUNT(DISTINCT CASE WHEN b.ConnectedToVariationCategory IS NOT NULL 
                                        AND v.ID IS NOT NULL 
                                        AND v.IsArchived = 1 THEN pb.ID END) AS CoveragesWithArchivedVariation,
                    COUNT(DISTINCT CASE WHEN b.ConnectedToVariationCategory IS NOT NULL 
                                        AND v.ID IS NOT NULL 
                                        AND v.IsArchived = 0 
                                        AND b.IsArchived = 1 THEN pb.ID END) AS CoveragesWithArchivedBenefit,
                    COUNT(DISTINCT CASE WHEN b.ConnectedToVariationCategory IS NOT NULL 
                                        AND v.ID IS NOT NULL 
                                        AND v.IsArchived = 0 
                                        AND b.IsArchived = 0 
                                        AND b.IsObsolete = 1 THEN pb.ID END) AS CoveragesWithObsoleteBenefit
                FROM dbo.HealthInsurancePlanCoverage pb
                JOIN dbo.Benefit b ON pb.BenefitID = b.ID
                LEFT JOIN dbo.VariationBenefitCategory v ON b.ConnectedToVariationCategory = v.ID
                WHERE pb.HealthInsurancePlanID = :plan_id
                  AND pb.IsArchived = 0
            """)
            
            check_result = db.execute(check_query, {"plan_id": sample_plan_id})
            check_rows = check_result.fetchall()
            check_row = check_rows[0] if check_rows else None
            
            if check_row:
                print(f"   Sample Plan {sample_plan_id} Analysis:")
                print(f"     - Total Active Coverages: {check_row[0]}")
                print(f"     - Coverages with Variation Reference: {check_row[1]}")
                print(f"     - Coverages with Invalid Variation Ref (category doesn't exist): {check_row[2]}")
                print(f"     - Coverages with Archived Variation Category: {check_row[3]}")
                print(f"     - Coverages with Archived Benefit: {check_row[4]}")
                print(f"     - Coverages with Obsolete Benefit: {check_row[5]}")
        
        # Most common variation categories
        print(f"\n4. MOST COMMON VARIATION CATEGORIES:")
        variation_counts = {}
        for plan in plans_with_vars:
            for var_id in plan["variation_category_ids"]:
                if var_id:
                    variation_counts[var_id] = variation_counts.get(var_id, 0) + 1
        
        # Get variation category names - fetch all first
        var_names_map = {}
        if variation_counts:
            var_ids_list = [int(vid) for vid in variation_counts.keys() if vid.isdigit()]
            
            if var_ids_list:
                # Query all variation categories and filter in Python
                var_names_query = text("""
                    SELECT ID, VariationCategoryName 
                    FROM dbo.VariationBenefitCategory 
                    WHERE IsArchived = 0
                """)
                var_names_result = db.execute(var_names_query)
                var_names_rows = var_names_result.fetchall()
                
                # Filter to only the ones we need
                for row in var_names_rows:
                    if row[0] in var_ids_list:
                        var_names_map[str(row[0])] = row[1]
                
                sorted_variations = sorted(variation_counts.items(), key=lambda x: x[1], reverse=True)
                for var_id, count in sorted_variations[:10]:
                    var_name = var_names_map.get(var_id, f"Unknown (ID: {var_id})")
                    print(f"   - {var_name} (ID: {var_id}): {count} plans")
        
        # Plans with most variations
        print(f"\n5. TOP 10 PLANS WITH MOST VARIATIONS:")
        top_plans = sorted(plans_with_vars, key=lambda x: x["variation_count"], reverse=True)[:10]
        for i, plan in enumerate(top_plans, 1):
            print(f"   {i}. Plan {plan['plan_id']}: {plan['plan_name'][:60]}")
            print(f"      Variations: {plan['variation_count']}, Active Coverages: {plan['active_coverages']}")
        
        # Plans without variations
        print(f"\n6. SAMPLE PLANS WITHOUT VARIATIONS:")
        sample_no_vars = plans_without_vars[:10]
        for i, plan in enumerate(sample_no_vars, 1):
            print(f"   {i}. Plan {plan['plan_id']}: {plan['plan_name'][:60]}")
            print(f"      Active Coverages: {plan['active_coverages']}")
        
        # Determine variation parameters
        print(f"\nPARAMETERS THAT DETERMINE IF A PLAN HAS VARIATIONS:")
        print(f"{'=' * 80}")
        print("""
A plan HAS variations when ALL of the following conditions are met:

1. Plan is NOT archived (IsArchived = 0)
2. Plan has HealthInsurancePlanCoverage entries (active coverages)
3. Benefits in those coverages have ConnectedToVariationCategory set (NOT NULL)
4. The VariationBenefitCategory exists (v.ID IS NOT NULL)
5. The VariationBenefitCategory is NOT archived (v.IsArchived = 0)
6. The Benefit is NOT archived (b.IsArchived = 0)
7. The Benefit is NOT obsolete (b.IsObsolete = 0)

OR:

8. Plan has Annual Limit variations in HealthInsurancePlanBenefit table
   (stored differently - checked separately via get_annual_limit_variation())

A plan DOES NOT have variations when:
- Plan has no coverages at all
- Plan has coverages but benefits don't have ConnectedToVariationCategory set
- Plan has coverages with variation references but the variation category doesn't exist
- Plan has coverages with variation references but the variation category is archived
- Plan has coverages but all benefits are archived or obsolete
        """)
        
        # Export detailed data
        print(f"\nEXPORTING DETAILED DATA...")
        export_data = {
            "summary": {
                "total_plans": total_plans,
                "plans_with_variations": plans_with_variations,
                "plans_without_variations": plans_without_variations,
                "percentage_with_variations": round(plans_with_variations/total_plans*100, 2) if total_plans > 0 else 0
            },
            "plans_with_variations": [
                {
                    "plan_id": p["plan_id"],
                    "plan_name": p["plan_name"],
                    "variation_count": p["variation_count"],
                    "active_coverages": p["active_coverages"],
                    "variation_category_ids": p["variation_category_ids"]
                }
                for p in plans_with_vars
            ],
            "plans_without_variations": [
                {
                    "plan_id": p["plan_id"],
                    "plan_name": p["plan_name"],
                    "active_coverages": p["active_coverages"]
                }
                for p in plans_without_vars
            ]
        }
        
        with open("plan_variations_analysis.json", "w", encoding="utf-8") as f:
            json.dump(export_data, f, indent=2, ensure_ascii=False)
        
        print(f"   Exported to: plan_variations_analysis.json")
        
    finally:
        db.close()

if __name__ == "__main__":
    analyze_plan_variations()

