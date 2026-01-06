import requests
import json
import os
import base64

# API endpoint
url = "http://192.168.0.146:8000/api/v1/tobs/extract-benefits"

# PDF file path
pdf_file_path = "CIGNA Flex.pdf"

def read_pdf_as_base64(file_path):
    """Read PDF file and convert to base64 data URL"""
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"File not found: {file_path}")
    
    with open(file_path, 'rb') as pdf_file:
        pdf_bytes = pdf_file.read()
        base64_data = base64.b64encode(pdf_bytes).decode('utf-8')
        return f"data:application/pdf;base64,{base64_data}"

print("=" * 80)
print("Extracting Benefits from CIGNA Flex.pdf")
print("=" * 80)
print(f"API URL: {url}")
print(f"PDF File: {pdf_file_path}")
print("-" * 80)

try:
    # Read and encode PDF
    print("Reading PDF file...")
    pdf_base64 = read_pdf_as_base64(pdf_file_path)
    print(f"✓ PDF size: {len(pdf_base64)} chars (base64)")
    print("-" * 80)
    
    # Prepare request payload
    payload = {
        "currentTobs": [
            {
                "path": "CIGNA Flex.pdf",
                "preview": pdf_base64,
                "category": "A"  # Default category, adjust if needed
            }
        ],
        "otherTobs": []
    }
    
    print("Sending request to API...")
    print("-" * 80)
    
    # Make the API call
    response = requests.post(
        url,
        json=payload,
        headers={"Content-Type": "application/json"},
        timeout=300  # 5 minutes timeout for LLM processing
    )
    
    print(f"Status Code: {response.status_code}")
    print("-" * 80)
    
    if response.status_code == 200:
        result = response.json()
        
        print("\n" + "=" * 80)
        print("EXTRACTED BENEFITS")
        print("=" * 80)
        print(json.dumps(result, indent=2))
        
        # Save to file
        output_file = "cigna_flex_benefits.json"
        with open(output_file, 'w', encoding='utf-8') as f:
            json.dump(result, f, indent=2, ensure_ascii=False)
        print(f"\n✓ Results saved to: {output_file}")
        
        # Display benefit pointers if available
        if result.get("current_tobs") and len(result["current_tobs"]) > 0:
            benefits = result["current_tobs"][0].get("benefit_pointers", {})
            if benefits:
                print("\n" + "=" * 80)
                print("BENEFIT POINTERS SUMMARY")
                print("=" * 80)
                for benefit_name, benefit_value in sorted(benefits.items()):
                    print(f"\n{benefit_name}:")
                    print(f"  {benefit_value}")
            
    else:
        print(f"Error Response:")
        print(response.text)
        try:
            error_json = response.json()
            print(json.dumps(error_json, indent=2))
        except:
            pass
            
except FileNotFoundError as e:
    print(f"Error: {e}")
except requests.exceptions.RequestException as e:
    print(f"Error calling API: {e}")
    print("\nMake sure the API server is running on http://localhost:8000")
except Exception as e:
    print(f"Unexpected error: {e}")
    import traceback
    traceback.print_exc()

