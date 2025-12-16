"""Check AddOns to see if they represent Annual Limit variations"""
from app.database import sql_server_engine
from sqlalchemy import text

with sql_server_engine.connect() as conn:
    # Check Plan 848 which has two different Annual Limit AddOns
    print("=" * 80)
    print("Checking Plan 848 (has 2 different Annual Limit AddOns):")
    print("=" * 80)
    
    query = text("""
        SELECT 
            pb.ID AS PlanBenefitID,
            pb.AddOnsID,
            pb.Description,
            pb.Limit,
            pb.AdditionalPremium,
            a.Name AS AddOnName
        FROM dbo.HealthInsurancePlanBenefit pb
        LEFT JOIN dbo.AddOns a ON pb.AddOnsID = a.ID
        WHERE pb.HealthInsurancePlanID = 848
          AND pb.IsArchived = 0
          AND (
            pb.Description LIKE '%Annual%Limit%' 
            OR pb.Description LIKE '%Annual%Benefit%Limit%'
            OR pb.Description LIKE '%Sum Insured%'
          )
        ORDER BY pb.AddOnsID
    """)
    
    result = conn.execute(query)
    benefits = result.fetchall()
    
    print(f"\nFound {len(benefits)} Annual Limit benefits:\n")
    for b in benefits:
        print(f"PlanBenefitID: {b[0]}")
        print(f"  AddOnsID: {b[1]}")
        print(f"  AddOn Name: {b[5]}")
        print(f"  Description: {b[2]}")
        print(f"  Limit: {b[3]}")
        print(f"  AdditionalPremium: {b[4]}")
        print()
    
    # Check what AddOns 17404 and 26493 are
    print("\n" + "=" * 80)
    print("Checking AddOns details:")
    print("=" * 80)
    
    query_addons = text("""
        SELECT 
            ID,
            Name,
            CreateDate,
            LastUpdateDate,
            IsArchived
        FROM dbo.AddOns
        WHERE ID IN (17404, 26493, 20, 2825)
          AND IsArchived = 0
        ORDER BY ID
    """)
    
    result_addons = conn.execute(query_addons)
    addons = result_addons.fetchall()
    
    print(f"\nAddOns details:\n")
    for a in addons:
        print(f"AddOn ID: {a[0]}")
        print(f"  Name: {a[1]}")
        print(f"  Created: {a[2]}")
        print()
    
    # Check if there are plans with multiple Annual Limit benefits that have different Limit values
    print("\n" + "=" * 80)
    print("Plans with multiple Annual Limit benefits (checking for different limits):")
    print("=" * 80)
    
    query_multi = text("""
        SELECT 
            pb.HealthInsurancePlanID AS PlanID,
            p.Name AS PlanName,
            COUNT(DISTINCT pb.AddOnsID) AS AddOnCount,
            COUNT(DISTINCT pb.Limit) AS LimitCount,
            MIN(pb.Limit) AS MinLimit,
            MAX(pb.Limit) AS MaxLimit,
            STRING_AGG(DISTINCT CAST(pb.AddOnsID AS VARCHAR), ', ') AS AddOnIDs
        FROM dbo.HealthInsurancePlanBenefit pb
        JOIN dbo.HealthInsurancePlan p ON pb.HealthInsurancePlanID = p.ID
        WHERE pb.IsArchived = 0
          AND p.IsArchived = 0
          AND (p.EffectiveToDate IS NULL OR p.EffectiveToDate >= GETDATE())
          AND (
            pb.Description LIKE '%Annual%Limit%' 
            OR pb.Description LIKE '%Annual%Benefit%Limit%'
            OR pb.Description LIKE '%Sum Insured%'
          )
        GROUP BY pb.HealthInsurancePlanID, p.Name
        HAVING COUNT(DISTINCT pb.AddOnsID) > 1
        ORDER BY COUNT(DISTINCT pb.AddOnsID) DESC
    """)
    
    result_multi = conn.execute(query_multi)
    multi_plans = result_multi.fetchall()
    
    print(f"\nFound {len(multi_plans)} plans with multiple Annual Limit AddOns:\n")
    for p in multi_plans[:15]:
        print(f"Plan ID {p[0]}: {p[1]}")
        print(f"  AddOn Count: {p[2]}, Limit Count: {p[3]}")
        print(f"  Min Limit: {p[4]}, Max Limit: {p[5]}")
        print(f"  AddOn IDs: {p[6]}")
        print()
    
    # Check if the actual annual limit values are in the plan benefits or AddOns
    print("\n" + "=" * 80)
    print("Checking if Annual Limit values are in plan benefit descriptions:")
    print("=" * 80)
    
    query_values = text("""
        SELECT TOP 20
            pb.HealthInsurancePlanID AS PlanID,
            pb.Description,
            pb.Limit,
            pb.AddOnsID
        FROM dbo.HealthInsurancePlanBenefit pb
        WHERE pb.IsArchived = 0
          AND (
            pb.Description LIKE '%Annual%Limit%' 
            OR pb.Description LIKE '%Annual%Benefit%Limit%'
            OR pb.Description LIKE '%Sum Insured%'
          )
          AND (
            pb.Description LIKE '%AED%' 
            OR pb.Description LIKE '%USD%'
            OR pb.Description LIKE '%Million%'
            OR pb.Description LIKE '%000%'
          )
        ORDER BY pb.HealthInsurancePlanID
    """)
    
    result_values = conn.execute(query_values)
    value_benefits = result_values.fetchall()
    
    print(f"\nFound {len(value_benefits)} Annual Limit benefits with values in description:\n")
    for vb in value_benefits:
        print(f"Plan {vb[0]}: {vb[1][:100]}...")
        print(f"  Limit field: {vb[2]}, AddOnsID: {vb[3]}")
        print()

