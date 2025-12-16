"""Test Annual Limit variation API with Plan 862 and the provided PDF"""
import base64
import json
import requests

# Read PDF file
pdf_path = r"readme files/pdfs/SC_3_AUH_Petromar-Cat A.pdf"
with open(pdf_path, 'rb') as f:
    pdf_content = f.read()

# Encode to base64
pdf_base64 = base64.b64encode(pdf_content).decode('utf-8')

# Prepare request payload
payload = {
    "plan_id": 862,
    "current_tob": {
        "path": "SC_3_AUH_Petromar-Cat A.pdf",
        "preview": f"data:application/pdf;base64,{pdf_base64}",
        "category": "A"
    }
}

# Make API request
url = "http://192.168.0.146:8000/api/v1/plan-variations/annual-limit"
headers = {"Content-Type": "application/json"}

print("=" * 80)
print("Testing Annual Limit Variation API")
print("=" * 80)
print(f"Plan ID: 862")
print(f"PDF File: {pdf_path}")
print(f"PDF Size: {len(pdf_content):,} bytes")
print(f"Base64 Length: {len(pdf_base64):,} chars")
print(f"\nMaking request to: {url}")
print("-" * 80)

try:
    response = requests.post(url, json=payload, headers=headers, timeout=120)
    
    print(f"\nResponse Status: {response.status_code}")
    print(f"Response Headers: {dict(response.headers)}")
    
    if response.status_code == 200:
        result = response.json()
        if result:
            print("\n[SUCCESS] Annual Limit Variation Found!")
            print(json.dumps(result, indent=2))
        else:
            print("\n[INFO] No variation recommendation (null response)")
            print(f"Response text: {response.text}")
    elif response.status_code == 404:
        print("\n[INFO] No variation found or recommendation not applicable")
        print(f"Response: {response.text}")
    else:
        print(f"\n[ERROR] Status: {response.status_code}")
        print(f"Response: {response.text}")
        
except requests.exceptions.RequestException as e:
    print(f"\n✗ Request failed: {e}")

