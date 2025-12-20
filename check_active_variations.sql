-- Check which variations from the list exist and are active in VariationBenefitCategory table

-- List of variations to check (from products.py lines 3774-3799)
DECLARE @VariationList TABLE (
    VariationName NVARCHAR(255),
    ListOrder INT
);

INSERT INTO @VariationList VALUES
('Annual Limit', 1),
('Network', 2),
('Area of Coverage', 3),
('Deductible / Excess on Consultation', 4),
('Co-Payment on Out Patient', 5),
('Co-Payment on Pharmacy', 6),
('Pharmaceuticals/Drugs Sublimit', 7),
('Hospital Accommodation', 8),
('Hospital Charges', 9),
('Health Check', 10),
('Health Check - Co-Payment', 11),
('Dental', 12),
('Dental - Co-Payment', 13),
('Dental - Major', 14),
('Alternative Medicine', 15),
('Alternative Medicine - Co-Payment', 16),
('Maternity Limit', 17),
('Maternity Co-Pay OP', 18),
('Maternity Co-Pay IP', 19),
('Psychiatry', 20),
('Psychiatry - Co-Payment', 21),
('Optical', 22),
('Optical - Lenses', 23),
('Optical - Frames & Contact Lenses', 24),
('Optical - Co-Payment', 25),
('Outpatient Physiotherapy', 26);

-- Check which ones exist and are active
SELECT 
    vl.ListOrder,
    vl.VariationName AS ListVariationName,
    v.ID AS VariationCategoryID,
    v.VariationCategoryName AS DBVariationCategoryName,
    v.BenefitCategoryName,
    v.VariationGroupCategory,
    v.VariationCategorySequence,
    CASE 
        WHEN v.ID IS NULL THEN 'NOT FOUND'
        WHEN v.IsArchived = 1 THEN 'ARCHIVED'
        ELSE 'ACTIVE'
    END AS Status
FROM @VariationList vl
LEFT JOIN dbo.VariationBenefitCategory v 
    ON v.VariationCategoryName = vl.VariationName
ORDER BY vl.ListOrder;

-- Summary
SELECT 
    COUNT(*) AS TotalInList,
    SUM(CASE WHEN v.ID IS NOT NULL AND v.IsArchived = 0 THEN 1 ELSE 0 END) AS ActiveInDB,
    SUM(CASE WHEN v.ID IS NOT NULL AND v.IsArchived = 1 THEN 1 ELSE 0 END) AS ArchivedInDB,
    SUM(CASE WHEN v.ID IS NULL THEN 1 ELSE 0 END) AS NotInDB
FROM @VariationList vl
LEFT JOIN dbo.VariationBenefitCategory v 
    ON v.VariationCategoryName = vl.VariationName;

-- Also show all active variations in DB (for reference)
SELECT 
    ID AS VariationCategoryID,
    VariationCategoryName,
    BenefitCategoryName,
    VariationGroupCategory,
    VariationCategorySequence
FROM dbo.VariationBenefitCategory
WHERE IsArchived = 0
ORDER BY VariationCategorySequence, ID;

