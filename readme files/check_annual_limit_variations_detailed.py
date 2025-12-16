"""Check for Annual Limit variations in detail"""
from app.database import sql_server_engine
from sqlalchemy import text

with sql_server_engine.connect() as conn:
    # Check if any plan has multiple Annual Limit benefits (indicating variations)
    print("=" * 80)
    print("Checking for plans with multiple Annual Limit benefits (variations):")
    print("=" * 80)
    
    query = text("""
        SELECT 
            pb.HealthInsurancePlanID AS PlanID,
            p.Name AS PlanName,
            COUNT(*) AS AnnualLimitCount,
            STRING_AGG(CAST(pb.Limit AS VARCHAR), ', ') AS Limits,
            STRING_AGG(pb.Description, ' | ') AS Descriptions
        FROM dbo.HealthInsurancePlanBenefit pb
        JOIN dbo.HealthInsurancePlan p ON pb.HealthInsurancePlanID = p.ID
        WHERE pb.IsArchived = 0
          AND p.IsArchived = 0
          AND (p.EffectiveToDate IS NULL OR p.EffectiveToDate >= GETDATE())
          AND (
            pb.Description LIKE '%Annual%Limit%' 
            OR pb.Description LIKE '%Sum Insured%' 
            OR pb.Description LIKE '%Annual Maximum%'
            OR pb.Description LIKE '%Coverage Limit%'
            OR pb.Description LIKE '%Policy Limit%'
          )
        GROUP BY pb.HealthInsurancePlanID, p.Name
        HAVING COUNT(*) > 1
        ORDER BY COUNT(*) DESC
    """)
    
    result = conn.execute(query)
    plans_with_multiple = result.fetchall()
    
    if plans_with_multiple:
        print(f"\nFound {len(plans_with_multiple)} plans with multiple Annual Limit benefits:\n")
        for plan in plans_with_multiple[:10]:
            print(f"Plan ID: {plan[0]}")
            print(f"  Plan Name: {plan[1]}")
            print(f"  Annual Limit Options: {plan[2]}")
            print(f"  Limits: {plan[3]}")
            print(f"  Descriptions: {plan[4][:200]}...")
            print()
    else:
        print("\nNo plans found with multiple Annual Limit benefits")
    
    # Check all plans with at least one Annual Limit
    print("\n" + "=" * 80)
    print("All plans with Annual Limit (sample):")
    print("=" * 80)
    
    query_all = text("""
        SELECT TOP 20
            pb.HealthInsurancePlanID AS PlanID,
            p.Name AS PlanName,
            pb.Description,
            pb.Limit,
            pb.AddOnsID
        FROM dbo.HealthInsurancePlanBenefit pb
        JOIN dbo.HealthInsurancePlan p ON pb.HealthInsurancePlanID = p.ID
        WHERE pb.IsArchived = 0
          AND p.IsArchived = 0
          AND (p.EffectiveToDate IS NULL OR p.EffectiveToDate >= GETDATE())
          AND (
            pb.Description LIKE '%Annual%Limit%' 
            OR pb.Description LIKE '%Sum Insured%' 
            OR pb.Description LIKE '%Annual Maximum%'
          )
        ORDER BY pb.HealthInsurancePlanID
    """)
    
    result_all = conn.execute(query_all)
    all_plans = result_all.fetchall()
    
    print(f"\nFound {len(all_plans)} Annual Limit benefit records:\n")
    for plan in all_plans:
        print(f"Plan ID: {plan[0]} - {plan[1]}")
        print(f"  Description: {plan[2]}")
        print(f"  Limit: {plan[3]}")
        print(f"  AddOnsID: {plan[4]}")
        print()

