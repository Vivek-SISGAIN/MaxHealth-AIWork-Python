-- Query to get all variation categories from VariationBenefitCategory table
SELECT 
    ID AS VariationCategoryID,
    VariationCategoryName,
    BenefitCategoryName,
    VariationGroupCategory,
    VariationCategorySequence,
    IsArchived,
    CASE 
        WHEN IsArchived = 0 THEN 'Active'
        ELSE 'Archived'
    END AS Status
FROM dbo.VariationBenefitCategory
ORDER BY 
    IsArchived ASC,
    VariationCategorySequence ASC,
    ID ASC;

-- Query to see which plans have which variation categories
SELECT DISTINCT
    pb.HealthInsurancePlanID AS PlanID,
    v.ID AS VariationCategoryID,
    v.VariationCategoryName,
    v.BenefitCategoryName,
    COUNT(DISTINCT b.ID) AS BenefitCount
FROM dbo.HealthInsurancePlanCoverage pb
JOIN dbo.Benefit b ON pb.BenefitID = b.ID
JOIN dbo.VariationBenefitCategory c ON b.CategoryID = c.ID
LEFT JOIN dbo.VariationBenefitCategory v ON b.ConnectedToVariationCategory = v.ID
WHERE pb.IsArchived = 0
  AND b.IsArchived = 0
  AND b.IsObsolete = 0
  AND b.ConnectedToVariationCategory IS NOT NULL
  AND v.ID IS NOT NULL
  AND v.IsArchived = 0
GROUP BY pb.HealthInsurancePlanID, v.ID, v.VariationCategoryName, v.BenefitCategoryName
ORDER BY pb.HealthInsurancePlanID, v.VariationCategorySequence;

-- Query specifically for plan 790
SELECT DISTINCT
    v.ID AS VariationCategoryID,
    v.VariationCategoryName,
    v.BenefitCategoryName,
    v.VariationGroupCategory,
    v.VariationCategorySequence,
    COUNT(DISTINCT b.ID) AS BenefitCount,
    STRING_AGG(DISTINCT b.Name, ', ') AS BenefitNames
FROM dbo.HealthInsurancePlanCoverage pb
JOIN dbo.Benefit b ON pb.BenefitID = b.ID
JOIN dbo.VariationBenefitCategory c ON b.CategoryID = c.ID
LEFT JOIN dbo.VariationBenefitCategory v ON b.ConnectedToVariationCategory = v.ID
WHERE pb.HealthInsurancePlanID = 790
  AND pb.IsArchived = 0
  AND b.IsArchived = 0
  AND b.IsObsolete = 0
  AND b.ConnectedToVariationCategory IS NOT NULL
  AND v.ID IS NOT NULL
  AND v.IsArchived = 0
GROUP BY v.ID, v.VariationCategoryName, v.BenefitCategoryName, v.VariationGroupCategory, v.VariationCategorySequence
ORDER BY v.VariationCategorySequence;

