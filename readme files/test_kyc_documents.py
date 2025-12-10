"""
Comprehensive KYC Documents Testing Script
Tests all PDFs in the kyc folder against all KYC Documents sub-categories
Generates a detailed summary report with accuracy and performance metrics
"""
import requests
import json
import os
import time
from pathlib import Path
from datetime import datetime
from typing import Dict, List, Any
import base64

# Configuration
API_URL = "http://192.168.0.144:8000/api/v1/document-verification/verify"  # Update with your server URL
KYC_FOLDER = r"app\kyc"  # Path to KYC folder containing PDFs
MAIN_CATEGORY = "KYC Documents"

# KYC Documents sub-categories
KYC_SUB_CATEGORIES = [
    "Trade License copy including Partners page",
    "VAT Certificate",
    "Establishment Card",
    "KYC Form",
    "Certificate of Incumbency / Company Extract",
    "Memorandum of Association / Article of Association",
    "Power of Attorney",
    "Shareholders, Managers and Directors Passport, Visa, and Emirates ID copies",
    "UBO / Shareholders Documents",
    "Proof of Address",
    "Declaration Letter",
    "Company Ownership Structure Chart",
    "Labour Card of the insured Person / Principal",
    "Sponsor documents (Spouse / or Parents only - Passport, Visa, and Emirates ID)"
]

def read_pdf_file(file_path: str) -> bytes:
    """Read PDF file as bytes"""
    with open(file_path, 'rb') as f:
        return f.read()

def test_document(pdf_path: str, sub_category: str) -> Dict[str, Any]:
    """
    Test a single PDF against a sub-category
    
    Returns:
        Dictionary with test results including timing and accuracy
    """
    filename = os.path.basename(pdf_path)
    
    try:
        # Read PDF file
        pdf_bytes = read_pdf_file(pdf_path)
        
        # Prepare multipart form data
        files = {
            'file': (filename, pdf_bytes, 'application/pdf')
        }
        data = {
            'main_category': MAIN_CATEGORY,
            'sub_category': sub_category,
            'use_llm': 'true'
        }
        
        # Make API call and measure time
        start_time = time.time()
        response = requests.post(
            API_URL,
            files=files,
            data=data,
            timeout=120  # 2 minutes timeout
        )
        elapsed_time = time.time() - start_time
        
        if response.status_code == 200:
            result = response.json()
            return {
                "success": True,
                "filename": filename,
                "sub_category": sub_category,
                "is_correct": result.get("is_correct", False),
                "confidence": result.get("confidence", 0.0),
                "reasoning": result.get("reasoning", ""),
                "indicators_found": result.get("indicators_found", []),
                "verification_method": result.get("verification_method", ""),
                "pages_scanned": result.get("pages_scanned", 0),
                "time_taken_seconds": round(elapsed_time, 2),
                "error": None
            }
        else:
            return {
                "success": False,
                "filename": filename,
                "sub_category": sub_category,
                "is_correct": False,
                "confidence": 0.0,
                "reasoning": f"API Error: {response.status_code}",
                "indicators_found": [],
                "verification_method": "error",
                "pages_scanned": 0,
                "time_taken_seconds": round(elapsed_time, 2),
                "error": response.text
            }
    except Exception as e:
        return {
            "success": False,
            "filename": filename,
            "sub_category": sub_category,
            "is_correct": False,
            "confidence": 0.0,
            "reasoning": f"Exception: {str(e)}",
            "indicators_found": [],
            "verification_method": "error",
            "pages_scanned": 0,
            "time_taken_seconds": 0.0,
            "error": str(e)
        }

def find_kyc_pdfs(kyc_folder: str) -> List[str]:
    """Find all PDF files in the KYC folder"""
    pdf_files = []
    folder_path = Path(kyc_folder)
    
    if not folder_path.exists():
        print(f"Error: KYC folder not found: {kyc_folder}")
        return pdf_files
    
    for pdf_file in folder_path.glob("*.pdf"):
        pdf_files.append(str(pdf_file))
    
    return sorted(pdf_files)

def generate_summary_report(all_results: List[Dict[str, Any]], output_file: str):
    """Generate a comprehensive summary report"""
    
    # Calculate statistics
    total_tests = len(all_results)
    successful_tests = sum(1 for r in all_results if r.get("success", False))
    accurate_detections = sum(1 for r in all_results if r.get("is_correct", False))
    total_time = sum(r.get("time_taken_seconds", 0) for r in all_results)
    avg_time = total_time / total_tests if total_tests > 0 else 0
    
    # Group results by PDF
    results_by_pdf = {}
    for result in all_results:
        filename = result["filename"]
        if filename not in results_by_pdf:
            results_by_pdf[filename] = []
        results_by_pdf[filename].append(result)
    
    # Find best matches for each PDF
    pdf_best_matches = {}
    for filename, results in results_by_pdf.items():
        best_match = None
        best_confidence = -1
        for result in results:
            if result.get("is_correct", False) and result.get("confidence", 0) > best_confidence:
                best_confidence = result.get("confidence", 0)
                best_match = result
        
        pdf_best_matches[filename] = {
            "best_match": best_match,
            "all_results": results
        }
    
    # Generate report
    report_lines = []
    report_lines.append("=" * 100)
    report_lines.append("KYC DOCUMENTS VERIFICATION TEST SUMMARY REPORT")
    report_lines.append("=" * 100)
    report_lines.append(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    report_lines.append(f"Main Category: {MAIN_CATEGORY}")
    report_lines.append(f"Total PDFs Tested: {len(results_by_pdf)}")
    report_lines.append(f"Total Tests Performed: {total_tests}")
    report_lines.append(f"Successful API Calls: {successful_tests}")
    report_lines.append(f"Accurate Detections: {accurate_detections}")
    report_lines.append(f"Accuracy Rate: {(accurate_detections/total_tests*100):.2f}%" if total_tests > 0 else "N/A")
    report_lines.append(f"Total Time: {total_time:.2f} seconds")
    report_lines.append(f"Average Time per Test: {avg_time:.2f} seconds")
    report_lines.append("")
    
    # Summary by PDF
    report_lines.append("=" * 100)
    report_lines.append("SUMMARY BY PDF")
    report_lines.append("=" * 100)
    report_lines.append("")
    
    for filename in sorted(results_by_pdf.keys()):
        pdf_results = results_by_pdf[filename]
        pdf_time = sum(r.get("time_taken_seconds", 0) for r in pdf_results)
        pdf_accurate = sum(1 for r in pdf_results if r.get("is_correct", False))
        best_match = pdf_best_matches[filename]["best_match"]
        
        report_lines.append(f"PDF: {filename}")
        report_lines.append(f"  Total Tests: {len(pdf_results)}")
        report_lines.append(f"  Accurate Detections: {pdf_accurate}")
        report_lines.append(f"  Total Time: {pdf_time:.2f} seconds")
        report_lines.append(f"  Average Time per Test: {pdf_time/len(pdf_results):.2f} seconds")
        
        if best_match:
            report_lines.append(f"  ✓ Best Match: {best_match['sub_category']}")
            report_lines.append(f"    Confidence: {best_match['confidence']:.2%}")
            report_lines.append(f"    Reasoning: {best_match['reasoning'][:100]}...")
        else:
            report_lines.append(f"  ✗ No accurate matches found")
        
        report_lines.append("")
    
    # Detailed results
    report_lines.append("=" * 100)
    report_lines.append("DETAILED RESULTS")
    report_lines.append("=" * 100)
    report_lines.append("")
    
    for filename in sorted(results_by_pdf.keys()):
        pdf_results = results_by_pdf[filename]
        report_lines.append(f"\n{'='*100}")
        report_lines.append(f"PDF: {filename}")
        report_lines.append(f"{'='*100}")
        
        # Sort by confidence (highest first)
        sorted_results = sorted(pdf_results, key=lambda x: x.get("confidence", 0), reverse=True)
        
        for i, result in enumerate(sorted_results, 1):
            status = "✓ CORRECT" if result.get("is_correct", False) else "✗ INCORRECT"
            report_lines.append(f"\nTest {i}: {result['sub_category']}")
            report_lines.append(f"  Status: {status}")
            report_lines.append(f"  Confidence: {result.get('confidence', 0):.2%}")
            report_lines.append(f"  Time Taken: {result.get('time_taken_seconds', 0):.2f} seconds")
            report_lines.append(f"  Pages Scanned: {result.get('pages_scanned', 0)}")
            report_lines.append(f"  Verification Method: {result.get('verification_method', 'N/A')}")
            report_lines.append(f"  Reasoning: {result.get('reasoning', 'N/A')}")
            
            indicators = result.get("indicators_found", [])
            if indicators:
                report_lines.append(f"  Indicators Found: {', '.join(indicators[:5])}")  # Show first 5
            
            if result.get("error"):
                report_lines.append(f"  Error: {result['error']}")
    
    # Accuracy matrix
    report_lines.append("\n" + "=" * 100)
    report_lines.append("ACCURACY MATRIX")
    report_lines.append("=" * 100)
    report_lines.append("")
    report_lines.append("Rows: PDFs | Columns: Sub-Categories")
    report_lines.append("✓ = Correct Match | ✗ = Incorrect Match | - = Not Tested")
    report_lines.append("")
    
    # Header
    header = f"{'PDF':<40}"
    for sub_cat in KYC_SUB_CATEGORIES:
        header += f"{sub_cat[:20]:<22}"
    report_lines.append(header)
    report_lines.append("-" * len(header))
    
    # Rows
    for filename in sorted(results_by_pdf.keys()):
        row = f"{filename:<40}"
        pdf_results = {r["sub_category"]: r for r in results_by_pdf[filename]}
        
        for sub_cat in KYC_SUB_CATEGORIES:
            if sub_cat in pdf_results:
                result = pdf_results[sub_cat]
                if result.get("is_correct", False):
                    row += f"{'✓':<22}"
                else:
                    row += f"{'✗':<22}"
            else:
                row += f"{'-':<22}"
        
        report_lines.append(row)
    
    # Write report to file
    report_content = "\n".join(report_lines)
    
    with open(output_file, 'w', encoding='utf-8') as f:
        f.write(report_content)
    
    print(f"\n✓ Summary report saved to: {output_file}")
    
    # Also save JSON for programmatic access
    json_output_file = output_file.replace('.md', '.json')
    with open(json_output_file, 'w', encoding='utf-8') as f:
        json.dump({
            "summary": {
                "total_pdfs": len(results_by_pdf),
                "total_tests": total_tests,
                "successful_tests": successful_tests,
                "accurate_detections": accurate_detections,
                "accuracy_rate": (accurate_detections/total_tests*100) if total_tests > 0 else 0,
                "total_time_seconds": total_time,
                "average_time_seconds": avg_time
            },
            "results_by_pdf": pdf_best_matches,
            "all_results": all_results
        }, f, indent=2, ensure_ascii=False)
    
    print(f"✓ JSON results saved to: {json_output_file}")

def main():
    """Main test execution"""
    print("=" * 100)
    print("KYC DOCUMENTS COMPREHENSIVE TESTING")
    print("=" * 100)
    print(f"API URL: {API_URL}")
    print(f"KYC Folder: {KYC_FOLDER}")
    print(f"Main Category: {MAIN_CATEGORY}")
    print(f"Sub-Categories to Test: {len(KYC_SUB_CATEGORIES)}")
    print("-" * 100)
    
    # Find all PDFs
    pdf_files = find_kyc_pdfs(KYC_FOLDER)
    
    if not pdf_files:
        print(f"Error: No PDF files found in {KYC_FOLDER}")
        return
    
    print(f"\nFound {len(pdf_files)} PDF files:")
    for pdf in pdf_files:
        print(f"  - {os.path.basename(pdf)}")
    
    print("\n" + "=" * 100)
    print("Starting Tests...")
    print("=" * 100)
    
    all_results = []
    total_tests = len(pdf_files) * len(KYC_SUB_CATEGORIES)
    current_test = 0
    
    # Test each PDF against each sub-category
    for pdf_path in pdf_files:
        filename = os.path.basename(pdf_path)
        print(f"\nTesting PDF: {filename}")
        print("-" * 100)
        
        for sub_category in KYC_SUB_CATEGORIES:
            current_test += 1
            print(f"[{current_test}/{total_tests}] Testing against: {sub_category[:50]}...", end=" ", flush=True)
            
            result = test_document(pdf_path, sub_category)
            all_results.append(result)
            
            if result.get("success", False):
                status = "✓" if result.get("is_correct", False) else "✗"
                confidence = result.get("confidence", 0)
                time_taken = result.get("time_taken_seconds", 0)
                print(f"{status} Confidence: {confidence:.2%} | Time: {time_taken:.2f}s")
            else:
                print(f"✗ ERROR: {result.get('error', 'Unknown error')[:50]}")
    
    # Generate summary report
    print("\n" + "=" * 100)
    print("Generating Summary Report...")
    print("=" * 100)
    
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_file = f"readme files/KYC_TEST_SUMMARY_{timestamp}.md"
    
    generate_summary_report(all_results, output_file)
    
    # Print quick summary
    accurate = sum(1 for r in all_results if r.get("is_correct", False))
    total_time = sum(r.get("time_taken_seconds", 0) for r in all_results)
    
    print("\n" + "=" * 100)
    print("QUICK SUMMARY")
    print("=" * 100)
    print(f"Total Tests: {len(all_results)}")
    print(f"Accurate Detections: {accurate}")
    print(f"Accuracy Rate: {(accurate/len(all_results)*100):.2f}%")
    print(f"Total Time: {total_time:.2f} seconds")
    print(f"Average Time per Test: {total_time/len(all_results):.2f} seconds")
    print("=" * 100)

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n\nTest interrupted by user")
    except Exception as e:
        print(f"\n\nError: {e}")
        import traceback
        traceback.print_exc()

