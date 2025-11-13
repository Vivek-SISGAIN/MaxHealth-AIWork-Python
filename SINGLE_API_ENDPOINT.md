# Single Unified API Endpoint

## 🎯 One API Call - Complete Solution

Perfect for Node.js backend integration! Single endpoint that handles everything.

---

## 📋 API Endpoint

### POST `/api/v1/products/products-with-recommendation`

**Single endpoint that:**
1. ✅ Accepts current TOB (required)
2. ✅ Accepts competitor TOB (optional)
3. ✅ Accepts network name as query parameter
4. ✅ Processes TOBs with AWS Textract
5. ✅ Generates AI recommendation
6. ✅ Returns all products with recommendation flag

---

## 📤 Request Format

### Method: `POST`
### Content-Type: `multipart/form-data`

### Parameters:

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `current_tob` | File | ✅ Yes | Current TOB file (PDF/DOCX/XLSX) |
| `competitor_tob` | File | ❌ No | Competitor TOB file (PDF/DOCX/XLSX) |
| `network` | Query String | ✅ Yes | Network name: `NAS`, `NEURON`, `MAXNET`, or `MADNET` |
| `client_name` | Query String | ❌ No | Client/Company name (default: "Client") |

---

## 📥 Response Format

```json
[
  {
    "id": 10,
    "name": "NAS Premium Plan 2024",
    "description": "...",
    "network_id": 2,
    "is_ai_recommended": true,  // ✅ AI Recommended
    "recommendation_confidence": 0.92,
    "recommendation_reason": "88.5% coverage match with current benefits"
  },
  {
    "id": 11,
    "name": "NAS Standard Plan 2024",
    "is_ai_recommended": false  // ❌ Not Recommended
  },
  {
    "id": 12,
    "name": "NAS Basic Plan 2024",
    "is_ai_recommended": false
  }
  // ... all products from selected network
]
```

---

## 💻 Code Examples

### cURL

```bash
curl -X POST "http://localhost:8000/api/v1/products/products-with-recommendation?network=NAS&client_name=MyCompany" \
  -F "current_tob=@current_tob.pdf" \
  -F "competitor_tob=@competitor_tob.pdf"
```

### JavaScript (Fetch API)

```javascript
const formData = new FormData();
formData.append('current_tob', currentTOBFile); // File object
formData.append('competitor_tob', competitorTOBFile); // File object (optional)

const response = await fetch(
  'http://localhost:8000/api/v1/products/products-with-recommendation?network=NAS&client_name=MyCompany',
  {
    method: 'POST',
    body: formData
  }
);

const products = await response.json();

// Find recommended product
const recommendedProduct = products.find(p => p.is_ai_recommended);
console.log('AI Recommended:', recommendedProduct.name);
```

### Node.js (Axios)

```javascript
const axios = require('axios');
const FormData = require('form-data');
const fs = require('fs');

const form = new FormData();
form.append('current_tob', fs.createReadStream('current_tob.pdf'));
form.append('competitor_tob', fs.createReadStream('competitor_tob.pdf')); // Optional

const response = await axios.post(
  'http://localhost:8000/api/v1/products/products-with-recommendation',
  form,
  {
    params: {
      network: 'NAS',
      client_name: 'MyCompany'
    },
    headers: form.getHeaders()
  }
);

const products = response.data;
const recommended = products.find(p => p.is_ai_recommended);
```

### Python (Requests)

```python
import requests

url = "http://localhost:8000/api/v1/products/products-with-recommendation"

files = {
    'current_tob': open('current_tob.pdf', 'rb'),
    'competitor_tob': open('competitor_tob.pdf', 'rb')  # Optional
}

params = {
    'network': 'NAS',
    'client_name': 'MyCompany'
}

response = requests.post(url, files=files, params=params)
products = response.json()

# Find recommended product
recommended = next((p for p in products if p['is_ai_recommended']), None)
print(f"AI Recommended: {recommended['name']}")
```

---

## 🔄 What Happens Behind the Scenes

```
1. Validates network name (NAS, NEURON, MAXNET, MADNET)
   ↓
2. Creates case automatically
   ↓
3. Uploads and processes current TOB with AWS Textract
   ↓
4. Uploads and processes competitor TOB (if provided)
   ↓
5. Extracts benefits from TOBs
   ↓
6. Generates AI recommendation
   ↓
7. Gets all products from selected network
   ↓
8. Matches recommended product
   ↓
9. Returns all products with is_ai_recommended flag
```

---

## ⚙️ Parameters Details

### `current_tob` (Required)
- **Type**: File upload
- **Formats**: PDF, DOCX, XLSX
- **Description**: Your current insurance plan TOB

### `competitor_tob` (Optional)
- **Type**: File upload
- **Formats**: PDF, DOCX, XLSX
- **Description**: Competitor's TOB for comparison
- **Note**: If not provided, recommendation still works (just without competitor analysis)

### `network` (Required - Query Parameter)
- **Type**: String
- **Values**: `NAS`, `NEURON`, `MAXNET`, `MADNET`
- **Case-insensitive**: `nas`, `NAS`, `Nas` all work
- **Description**: Which network's products to return

### `client_name` (Optional - Query Parameter)
- **Type**: String
- **Default**: `"Client"`
- **Description**: Client/Company name for case tracking

---

## 📊 Response Fields

### ProductWithRecommendationResponse

| Field | Type | Description |
|-------|------|-------------|
| `id` | integer | Product ID |
| `name` | string | Product name |
| `description` | string | Product description |
| `network_id` | integer | Network ID |
| `is_ai_recommended` | boolean | **True if AI recommended this product** |
| `recommendation_confidence` | float \| null | Confidence score (0-1) - only for recommended product |
| `recommendation_reason` | string \| null | Why it's recommended - only for recommended product |

---

## ⚠️ Error Responses

### Invalid Network
```json
{
  "detail": "Invalid network. Must be one of: NAS, NEURON, MAXNET, MADNET"
}
```

### Network Not Found
```json
{
  "detail": "Network 'NAS' not found in database. Please check network name."
}
```

### No Products Found
```json
{
  "detail": "No products found for network 'NAS'"
}
```

### File Type Not Allowed
```json
{
  "detail": "Current TOB file type not allowed. Allowed types: pdf, docx, xlsx"
}
```

### TOB Parsing Failed
```json
{
  "detail": "Failed to parse current TOB: [error message]"
}
```

---

## ⏱️ Processing Time

- **TOB Upload**: Instant
- **TOB Parsing**: 5-30 seconds (AWS Textract)
- **AI Recommendation**: 5-15 seconds (LLM analysis)
- **Total**: ~10-45 seconds

**Note**: The endpoint waits for all processing to complete before returning results.

---

## 🎯 Use Cases

### 1. Simple Integration (Node.js Backend)
```javascript
// Your Node.js endpoint
app.post('/api/get-recommendations', async (req, res) => {
  const { currentTOB, competitorTOB, network } = req.body;
  
  // Forward to Python API
  const formData = new FormData();
  formData.append('current_tob', currentTOB);
  if (competitorTOB) formData.append('competitor_tob', competitorTOB);
  
  const response = await axios.post(
    'http://python-api:8000/api/v1/products/products-with-recommendation',
    formData,
    { params: { network, client_name: req.user.company } }
  );
  
  res.json(response.data);
});
```

### 2. Frontend Direct Call
```javascript
// React/Vue/Angular component
const handleSubmit = async (currentTOB, competitorTOB, network) => {
  const formData = new FormData();
  formData.append('current_tob', currentTOB);
  if (competitorTOB) formData.append('competitor_tob', competitorTOB);
  
  const response = await fetch(
    `/api/v1/products/products-with-recommendation?network=${network}`,
    { method: 'POST', body: formData }
  );
  
  const products = await response.json();
  setProducts(products);
};
```

---

## ✅ Benefits

1. **Single API Call** - No need to manage multiple endpoints
2. **Automatic Processing** - Handles everything internally
3. **Simple Integration** - Easy to call from Node.js
4. **Complete Response** - Returns all products with recommendation flag
5. **Error Handling** - Clear error messages

---

## 📝 Summary

**One API call does it all:**

```http
POST /api/v1/products/products-with-recommendation
?network=NAS
&client_name=MyCompany

Form Data:
- current_tob: [file]
- competitor_tob: [file] (optional)
```

**Returns:**
- ✅ All products from NAS network
- ✅ One product marked `is_ai_recommended: true`
- ✅ Recommendation confidence and reason

**Perfect for Node.js backend integration!** 🚀

