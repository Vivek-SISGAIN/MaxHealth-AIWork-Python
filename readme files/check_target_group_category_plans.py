"""
Check which target_group_category values have plans in the database
"""
from app.database import get_sql_server_db
from sqlalchemy import text
from collections import defaultdict

def check_target_group_category_distribution():
    """Check distribution of plans by target_group_category"""
    db = next(get_sql_server_db())
    
    try:
        print("=" * 80)
        print("TARGET GROUP CATEGORY PLAN DISTRIBUTION")
        print("=" * 80)
        print()
        
        # Query to get plan counts by target_group_category
        query = text("""
            SELECT 
                p.TargetGroupCategory,
                COUNT(DISTINCT p.ID) AS PlanCount,
                COUNT(DISTINCT CASE WHEN p.IsArchived = 0 THEN p.ID END) AS ActivePlanCount,
                COUNT(DISTINCT CASE WHEN p.IsArchived = 1 THEN p.ID END) AS ArchivedPlanCount
            FROM dbo.HealthInsurancePlan p
            GROUP BY p.TargetGroupCategory
            ORDER BY p.TargetGroupCategory
        """)
        
        result = db.execute(query)
        rows = result.fetchall()
        
        # Category labels mapping
        category_labels = {
            0: "SME Group: 10 members (minimum of 3 employees) up to 300 members",
            1: "Individual",
            2: "All",
            3: "Medium Group (10 employees to 70 members)",
            4: "Micro Group (3 employees to 9 members)",
            5: "Corporate",
            6: "SME Group (Minimum of 10 employees or 30 members, up to 300 members)",
            7: "Micro Group (3 to 9 employees or below 30 members) - MGN",
        }
        
        print("Category ID | Label | Total Plans | Active Plans | Archived Plans")
        print("-" * 120)
        
        categories_with_plans = []
        categories_without_plans = []
        
        for row in rows:
            category_id = row[0]
            total_plans = row[1]
            active_plans = row[2] if row[2] else 0
            archived_plans = row[3] if row[3] else 0
            
            label = category_labels.get(category_id, f"Unknown Category {category_id}")
            
            print(f"{category_id:11} | {label[:60]:60} | {total_plans:12} | {active_plans:13} | {archived_plans:15}")
            
            if active_plans > 0:
                categories_with_plans.append({
                    "category_id": category_id,
                    "label": label,
                    "active_plans": active_plans,
                    "total_plans": total_plans
                })
            else:
                categories_without_plans.append({
                    "category_id": category_id,
                    "label": label,
                    "active_plans": active_plans,
                    "total_plans": total_plans
                })
        
        print()
        print("=" * 80)
        print("SUMMARY")
        print("=" * 80)
        print()
        
        print(f"Categories WITH active plans ({len(categories_with_plans)}):")
        for cat in categories_with_plans:
            print(f"  - Category {cat['category_id']}: {cat['label']} ({cat['active_plans']} active plans)")
        
        print()
        print(f"Categories WITHOUT active plans ({len(categories_without_plans)}):")
        if categories_without_plans:
            for cat in categories_without_plans:
                print(f"  - Category {cat['category_id']}: {cat['label']} ({cat['active_plans']} active plans)")
        else:
            print("  None - all categories have active plans")
        
        print()
        print("=" * 80)
        print("RECOMMENDATIONS")
        print("=" * 80)
        print()
        
        if categories_without_plans:
            print("[WARNING] Categories to AVOID in policy_holder_type logic:")
            for cat in categories_without_plans:
                print(f"   - Category {cat['category_id']}: {cat['label']}")
            print()
            print("These categories should NOT be returned by PolicyHolderTypeService")
            print("as they have no active plans in the database.")
        else:
            print("✅ All categories have active plans - no changes needed")
        
        # Check for NULL target_group_category
        null_query = text("""
            SELECT 
                COUNT(DISTINCT p.ID) AS PlanCount,
                COUNT(DISTINCT CASE WHEN p.IsArchived = 0 THEN p.ID END) AS ActivePlanCount
            FROM dbo.HealthInsurancePlan p
            WHERE p.TargetGroupCategory IS NULL
        """)
        
        null_result = db.execute(null_query)
        null_row = null_result.fetchone()
        null_total = null_row[0] if null_row else 0
        null_active = null_row[1] if null_row else 0
        
        if null_active > 0:
            print()
            print(f"⚠️  Plans with NULL target_group_category: {null_active} active plans")
        
        return {
            "categories_with_plans": categories_with_plans,
            "categories_without_plans": categories_without_plans,
            "null_category_plans": null_active
        }
        
    except Exception as e:
        print(f"Error: {str(e)}")
        import traceback
        traceback.print_exc()
        return None
    finally:
        db.close()

if __name__ == "__main__":
    result = check_target_group_category_distribution()
    
    if result:
        print()
        print("=" * 80)
        print("✅ Analysis complete")
        print("=" * 80)

