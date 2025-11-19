# Database Analysis: Networks and Products

## Summary of Findings

### 1. NETWORKS IN DATABASE

The database contains **4 networks**:

| Network ID | Network Name | Code | Description |
|------------|--------------|------|-------------|
| 3 | **NAS** | NAS | NAS |
| 4 | **Neuron** | Neuron | (No description) |
| 5 | **MAXNET** | MAXNET | MAXNET |
| 1 | **MEDNET** | MEDNET | The Maxmed product is managed by Mednet and the care service provider delivers quality solutions that meet an individual's healthcare needs and offers protection against unforeseen health crisis and expenses |

---

### 2. PRODUCTS BY NETWORK

#### **NAS Network** (ID: 3)
- **MAXMED** (Product ID: 14)
  - FolderName: `MAXMED - NAS`
  - Plans: 9 plans
  - Coverage Area: Worldwide excl. USA

- **MAXFLEX** (Product ID: 15)
  - FolderName: `MAXFLEX - NAS`
  - Plans: 4 plans
  - Coverage Area: Worldwide

- **MAXGLOBAL** (Product ID: 27)
  - FolderName: `MAXGLOBAL - NAS`
  - Plans: 0 plans (no active plans)

- **MAXTAILOR** (Product ID: 29)
  - FolderName: `MaxTailor - NAS`
  - Plans: 0 plans (no active plans)

**Total Products in NAS: 4**
**Total Active Plans in NAS: 13**

---

#### **NEURON Network** (ID: 4)
- **MAXMED** (Product ID: 16)
  - FolderName: `MAXMED - NEURON`
  - Plans: 9 plans
  - Coverage Area: Worldwide excl. USA

- **MAXFLEX** (Product ID: 17)
  - FolderName: `MAXFLEX - NEURON`
  - Plans: 4 plans
  - Coverage Area: Worldwide

- **MAXGLOBAL** (Product ID: 28)
  - FolderName: `MAXGLOBAL - NEURON`
  - Plans: 24 plans
  - Coverage Area: Worldwide excl. USA

- **MAXTAILOR** (Product ID: 30)
  - FolderName: `MaxTailor - Neuron`
  - Plans: 0 plans (no active plans)

**Total Products in NEURON: 4**
**Total Active Plans in NEURON: 37**

---

#### **MAXNET Network** (ID: 5)
- **MAXFLEX** (Product ID: 21)
  - FolderName: `MAXFLEX-MAXNET`
  - Plans: 0 plans (no active plans)

- **MAXMED** (Product ID: 22)
  - FolderName: `MAXMED-MAXNET`
  - Plans: 0 plans (no active plans)

**Total Products in MAXNET: 2**
**Total Active Plans in MAXNET: 0** (no active plans currently)

---

#### **MEDNET Network** (ID: 1)
- **MAXMED** (Product ID: 8)
  - FolderName: `MAXMED`
  - Plans: 23 plans
  - Coverage Area: Worldwide excl. USA

- **MAXFLEX** (Product ID: 9)
  - FolderName: `MAXFLEX`
  - Plans: 13 plans
  - Coverage Area: Worldwide

- **MAXWELL** (Product ID: 18)
  - FolderName: `MAXWELL`
  - Description: Individual IPMI product
  - Plans: 6 plans
  - Coverage Area: Worldwide excluding USA

- **MAXTAILOR** (Product ID: 23)
  - FolderName: `MAXTAILOR`
  - Plans: 10 plans
  - Coverage Area: Worldwide excl. USA

- **DUBAICARE** (Product ID: 24)
  - FolderName: `DUBAICARE`
  - Plans: 0 plans (no active plans)

- **MAXGLOBAL** (Product ID: 25)
  - FolderName: `MAXGLOBAL`
  - Plans: 0 plans (no active plans)

**Total Products in MEDNET: 6**
**Total Active Plans in MEDNET: 52**

---

### 3. PRODUCT SUMMARY

**Products found across all networks:**

1. **MAXMED** - Available in: NAS, NEURON, MAXNET, MEDNET
2. **MAXFLEX** - Available in: NAS, NEURON, MAXNET, MEDNET
3. **MAXGLOBAL** - Available in: NAS, NEURON, MEDNET
4. **MAXTAILOR** - Available in: NAS, NEURON, MEDNET
5. **MAXWELL** - Available in: MEDNET only
6. **DUBAICARE** - Available in: MEDNET only

**Note:** The user mentioned "MAXFLES" but the actual product name in the database is **"MAXFLEX"**.

---

### 4. LOCATION/AREA OF COVERAGE ANALYSIS

#### Coverage Areas Found:
1. **Worldwide** - 25 plans
2. **Worldwide excl. USA** - 104 plans
3. **Worldwide excluding USA** - 6 plans

#### Location-Based Filtering:

**❌ NO - Networks are NOT filtered by location**

**Key Findings:**
- **AreaOfCoverage** is a property of individual **Plans**, not Networks
- Networks are selected independently of location
- Each plan within a network can have different coverage areas
- The same network can have plans with different coverage areas

**Example:**
- **NAS Network** has plans with:
  - "Worldwide" (4 plans)
  - "Worldwide excl. USA" (9 plans)

- **NEURON Network** has plans with:
  - "Worldwide" (4 plans)
  - "Worldwide excl. USA" (33 plans)

- **MEDNET Network** has plans with:
  - "Worldwide" (13 plans)
  - "Worldwide excl. USA" (33 plans)
  - "Worldwide excluding USA" (6 plans)

**Conclusion:** Networks are selected based on the **preferred claim handling network** (as defined in the `PreferredNetwork` enum), not based on location. Location/coverage area is a plan-level attribute that varies within each network.

---

### 5. DATABASE STATISTICS

- **Total Networks:** 4
- **Total Products:** 16
- **Total Plans:** 135

---

### 6. ACTIVE STATUS DETERMINATION

#### **Products - Active Status**

**Table:** `dbo.HealthInsuranceProduct`

**Column:** `IsArchived` (BIT/Boolean)

**Active Condition:** 
- A product is considered **active** when `IsArchived = 0` (or `False`)
- A product is considered **inactive/archived** when `IsArchived = 1` (or `True`)

**Note:** In SQL Server, the `IsArchived` column is stored as BIT type with values `0` (active) or `1` (archived).

**Code Reference:**
```32:33:app/services/product_service.py
if not include_archived:
    query = query.filter(HealthInsuranceProduct.IsArchived == False)
```

---

#### **Plans - Active Status**

**Table:** `dbo.HealthInsurancePlan`

**Columns Used:**
1. `IsArchived` (BIT/Boolean)
2. `EffectiveFromDate` (DateTime)
3. `EffectiveToDate` (DateTime, nullable)

**Active Conditions:**
A plan is considered **active** when **ALL** of the following conditions are met:
1. `IsArchived = 0` (or `False`) - plan is not archived
2. `EffectiveFromDate <= Today` (plan has started)
3. `EffectiveToDate IS NULL` OR `EffectiveToDate >= Today` (plan hasn't expired or has no end date)

**Note:** In SQL Server, the `IsArchived` column is stored as BIT type with values `0` (active) or `1` (archived).

**Code Reference:**
```67:84:app/services/product_service.py
if not include_archived:
    query = query.filter(HealthInsurancePlan.IsArchived == False)

if product_id:
    query = query.filter(HealthInsurancePlan.HealthInsuranceProductID == product_id)

if network_id:
    query = query.filter(HealthInsurancePlan.HealthInsurancePlanNetworkID == network_id)

# Filter by effective dates (only active plans)
today = datetime.now()
query = query.filter(
    HealthInsurancePlan.EffectiveFromDate <= today,
    or_(
        HealthInsurancePlan.EffectiveToDate.is_(None),
        HealthInsurancePlan.EffectiveToDate >= today
    )
)
```

**Summary:**
- **Products:** Only `IsArchived` column determines active status
- **Plans:** `IsArchived` + `EffectiveFromDate` + `EffectiveToDate` columns determine active status

---

### 7. HOW NETWORKS ARE SELECTED

Based on the codebase analysis:

1. Networks are selected as **preferred claim handling networks** in the Case model
2. Networks are chosen independently of location
3. The selection is based on:
   - User preference/selection
   - Company detection from TOB documents (logo-based detection)
   - Manual selection by the user

**Network Selection Logic:**
- Maxflex → Bupa, Allianz, Cigna flex → **NEURON**
- Maxmed → HanseMerkur, ADNIC, Orient, Sukoon, Daman, Takaful Emarat, Nextcare → **MEDNET**
- Maxglobal → Cigna Smarcare, April international → **NEURON**
- Maxwell → Individual policies → **MEDNET**
- Default → **MEDNET** (if no logo found or no company detected)

---

## Summary

1. **Networks:** NAS, NEURON, MAXNET, MEDNET are claim handling networks
2. **Products:** Each network has multiple products (MAXMED, MAXFLEX, MAXGLOBAL, MAXTAILOR, etc.)
3. **Location:** Networks are **NOT** location-based. Location/coverage area is a plan-level property that varies within each network.
4. **Selection Basis:** Networks are selected based on preferred claim handling network preference, company detection from TOB documents, or manual user selection - **NOT based on location**.
5. **Active Status:**
   - **Products:** Determined by `IsArchived` column in `dbo.HealthInsuranceProduct` table (`IsArchived = 0` means active, `1` means archived)
   - **Plans:** Determined by `IsArchived`, `EffectiveFromDate`, and `EffectiveToDate` columns in `dbo.HealthInsurancePlan` table (`IsArchived = 0` and within effective date range)

