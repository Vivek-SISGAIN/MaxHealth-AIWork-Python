# AI Recommendation Logic - How Products/Plans Are Recommended

## Overview
The system analyzes uploaded TOB (Terms of Business) documents and compares them with available broker products/plans to recommend the best match.

---

## Step 1: TOB Document Processing & Benefit Extraction

### What Gets Extracted from TOB:
When a user uploads a TOB document (PDF/DOCX/XLSX), the system extracts:

1. **Benefit Name** (e.g., "Annual Limit", "Dental Coverage", "Maternity Benefits")
2. **Benefit Category** (Category A, B, C, Inpatient, Outpatient, etc.)
3. **Limit** (e.g., "USD 5M", "AED 100,000")
4. **Co-Pay** (e.g., "20%", "Nil", "10%")
5. **Deductible** (e.g., "USD 500", "AED 1,000")
6. **Area of Coverage** (e.g., "Worldwide", "UAE Only", "GCC")

### Extraction Methods:
- **AWS Textract OCR**: Extracts text from PDFs (including scanned documents)
- **LLM Extraction**: Uses OpenAI/Anthropic to intelligently parse and structure benefit data
- **Table Parsing**: Extracts benefits from structured tables in documents
- **Form Parsing**: Extracts key-value pairs (e.g., "Annual Limit: $5M")
- **Text Pattern Matching**: Uses regex to find benefit patterns in raw text

### Example Extracted TOB Benefits:
```json
[
  {
    "benefit_name": "Annual Limit",
    "limit": "USD 5,000,000",
    "co_pay": "20%",
    "deductible": "USD 500",
    "area_of_coverage": "Worldwide"
  },
  {
    "benefit_name": "Dental Coverage",
    "limit": "USD 1,000",
    "co_pay": "10%",
    "area_of_coverage": "UAE"
  }
]
```

---

## Step 2: Plan Matching & Comparison

### What Gets Compared:

For each plan in the broker's database, the system compares:

#### A. **Benefit Name Matching** (40% weight)
- Uses **fuzzy string matching** (RapidFuzz library)
- Normalizes benefit names (removes prefixes like "Annual", "Per Year", etc.)
- Calculates similarity score (0-100%)
- Example: "Annual Limit" matches "Limit" with 85% confidence

#### B. **Limit Comparison** (30% weight)
- Extracts numeric values from both TOB and plan benefits
- Compares limits:
  - **Plan limit ≥ TOB limit** → Score: 1.0 (plan is equal or better)
  - **Plan limit < TOB limit** → Score: ratio (plan_limit / tob_limit)
  - Example: TOB has $5M, Plan has $7M → Score: 1.0 (better)
  - Example: TOB has $5M, Plan has $3M → Score: 0.6 (60% of required)

#### C. **Co-Pay Comparison** (20% weight)
- Lower co-pay is better
- **Plan co-pay ≤ TOB co-pay** → Score: 1.0 (plan is equal or better)
- **Plan co-pay > TOB co-pay** → Score: decreases proportionally
- Example: TOB has 20%, Plan has 15% → Score: 1.0 (better)
- Example: TOB has 20%, Plan has 25% → Score: 0.75 (worse)

#### D. **Availability** (10% weight)
- Checks if plan benefit is available (`IsAvailable` flag)
- Available → Score: 1.0
- Not available → Score: 0.0

### Overall Benefit Match Score:
```
Benefit Score = (Name Match × 0.4) + (Limit Match × 0.3) + (Co-Pay Match × 0.2) + (Availability × 0.1)
```

---

## Step 3: Plan-Level Scoring

### Match Score Calculation:

For each plan, the system calculates an overall match score:

```
Plan Match Score = (
    Benefit Match Percentage × 0.6 +    // 60% weight
    Average Confidence × 0.2 +          // 20% weight
    Network Score × 0.1 +               // 10% weight
    Availability Score × 0.1             // 10% weight
)
```

Where:
- **Benefit Match Percentage**: % of TOB benefits that found matches in plan
  - Example: 10 TOB benefits, 8 matched → 80% match
- **Average Confidence**: Average confidence of all benefit matches
  - Example: Matches with 90%, 85%, 75% confidence → 83.3% average
- **Network Score**: 1.0 if network exists, 0.5 if missing
- **Availability Score**: 1.0 if plan is active, 0.5 if future-dated, 0.0 if expired

---

## Step 4: Recommendation Selection

### Deterministic Matching (Hybrid Mode):
1. **Find Top 5 Plans**: Plans sorted by match score (highest first)
2. **LLM Enhancement**: AI analyzes top plans and provides intelligent reasoning
3. **Select Best Plan**: Based on combined deterministic + LLM analysis

### AI-Only Mode:
1. **Get All Plans**: Fetches all active plans (up to 20 for analysis)
2. **LLM Analysis**: AI analyzes ALL plans with full context:
   - Current TOB benefits
   - Competitor TOB data (if provided)
   - Plan details (benefits, pricing, network)
3. **AI Recommendation**: LLM selects best plan and provides detailed reasoning

---

## Step 5: Recommendation Reasons Generation

### What Creates the Recommendation Reasons:

The system generates 2-3 specific reasons by comparing:

1. **Coverage Match Percentage**
   - "92% coverage match with current benefits"
   - "75% coverage match - good alignment"

2. **Top Benefit Comparisons** (Top 3 matches)
   For each top-matched benefit, it compares:
   - **Limit improvements**: "Annual Limit benefit limit improves from 5M to 7M"
   - **Limit matches**: "Dental Coverage limit matches current 1K"
   - **Co-pay reductions**: "co-pay reduces from 20% to 15%"
   - **Match confidence**: "match confidence 90%"

3. **Network Information**
   - "Network: MedNet SILVER PREMIUM"

### Example Recommendation Reasons:
```
1. 92% coverage match with current benefits
2. Annual Limit benefit limit improves from 5M to 7M; co-pay stays at 20%; match confidence 95%
3. Dental Coverage limit matches current 1K; co-pay reduces from 10% to 5%; match confidence 88%
```

---

## Step 6: Final Recommendation

### What Determines if a Plan/Product is Recommended:

1. **Highest Match Score**: Plan with highest overall match score
2. **LLM Confidence**: AI confidence score (0.0 to 1.0)
3. **Coverage Match**: Must have ≥75% benefit coverage match
4. **Network Filter**: Only plans from selected network (NAS, Neuron, MAXNET, MEDNET)

### Recommendation Flags:
- **Product Level**: `is_ai_recommended = true` for the product containing the recommended plan
- **Plan Level**: `is_ai_recommended = true` for the specific recommended plan
- **Confidence Score**: 0.0 to 1.0 (e.g., 0.92 = 92% confidence)
- **Recommendation Reason**: 2-3 numbered reasons explaining why it's recommended

---

## Key Comparison Points Summary

| TOB Data Extracted | Compared Against Plan | Weight | How It's Compared |
|-------------------|----------------------|--------|-------------------|
| Benefit Name | Plan Benefit Description | 40% | Fuzzy string matching (RapidFuzz) |
| Limit (e.g., $5M) | Plan Benefit Limit | 30% | Numeric comparison (plan ≥ TOB = better) |
| Co-Pay (e.g., 20%) | Plan Benefit CoPayment | 20% | Numeric comparison (plan ≤ TOB = better) |
| Availability | Plan Benefit IsAvailable | 10% | Boolean check |
| Area of Coverage | Plan Coverage Area | - | Used in context (not scored) |
| Deductible | Plan Deductible | - | Used in context (not scored) |

---

## Example Flow:

1. **User uploads TOB** → Extracts: "Annual Limit: $5M, Co-Pay: 20%"
2. **System finds Plan A** with: "Limit: $7M, Co-Pay: 15%"
3. **Comparison**:
   - Name match: 95% (Annual Limit ≈ Limit)
   - Limit: 1.0 (7M > 5M ✓)
   - Co-Pay: 1.0 (15% < 20% ✓)
   - Score: 0.95
4. **Recommendation**: Plan A is recommended because:
   - "1. 95% coverage match with current benefits"
   - "2. Annual Limit benefit limit improves from 5M to 7M; co-pay reduces from 20% to 15%"
   - "3. Network: MedNet SILVER PREMIUM"

---

## Performance Optimizations:

- **Bulk Plan Loading**: Fetches all plans in one query instead of N queries
- **Eager Loading**: Pre-loads relationships (benefits, prices, network) to avoid N+1 queries
- **In-Memory Processing**: Builds plan details in memory instead of querying database repeatedly
- **Network Filtering**: Only analyzes plans from selected network to reduce dataset size

