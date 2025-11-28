import requests
import json

# API endpoint
url = "http://192.168.0.145:8000/api/v1/tobs/analyze-tob"

# PDF file path
pdf_file_path = "CIGNA Flex.pdf"

try:
    # Open and send the PDF file
    with open(pdf_file_path, 'rb') as pdf_file:
        files = {
            'file': (pdf_file_path, pdf_file, 'application/pdf')
        }
        
        # Make the API request
        response = requests.post(url, files=files)
        
        # Print response
        print(f"Status Code: {response.status_code}")
        print(f"\nResponse JSON:")
        print(json.dumps(response.json(), indent=2))
        
except FileNotFoundError:
    print(f"Error: File '{pdf_file_path}' not found.")
except Exception as e:
    print(f"Error: {e}")

