import requests
import json

# API endpoint
url = "http://192.168.0.145:8000/api/v1/plans/recommend-by-target-group"

# Payload
payload = {
    "claim_handler_id": 3,
    "product_id": 14,
    "target_group_category": "SME Group: 10 members (minimum of 3 employees) up to 300 members",
    "category_local_networks": {
        "A": {
            "local_network": "NAS General",
            "location": "Dubai"
        }
    }
}

print(f"Calling API: {url}")
print(f"Payload:")
print(json.dumps(payload, indent=2))
print("-" * 80)

try:
    # Make the API call
    response = requests.post(url, json=payload, timeout=120)
    
    print(f"Status Code: {response.status_code}")
    print("-" * 80)
    
    if response.status_code == 200:
        # Pretty print the JSON response
        result = response.json()
        print("Response:")
        print(json.dumps(result, indent=2))
    else:
        print(f"Error Response:")
        print(response.text)
            
        print(response.text)
            
except requests.exceptions.RequestException as e:
    print(f"Error calling API: {e}")

