import requests
import json
import os

# API endpoint
url = "http://192.168.0.145:8000/api/v1/tobs/analyze-tob"

# PDF file path
pdf_path = r"readme files\pdfs\QN202509250052_DXBNE.pdf"

# Check if file exists
if not os.path.exists(pdf_path):
    print(f"Error: File not found at {pdf_path}")
    exit(1)

print(f"Calling API: {url}")
print(f"PDF file: {pdf_path}")
print("-" * 80)

# Prepare the file for upload
with open(pdf_path, 'rb') as pdf_file:
    files = {
        'file': ('QN202509250052_DXBNE.pdf', pdf_file, 'application/pdf')
    }
    
    try:
        # Make the API call
        response = requests.post(url, files=files, timeout=120)
        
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
            
    except requests.exceptions.RequestException as e:
        print(f"Error calling API: {e}")

