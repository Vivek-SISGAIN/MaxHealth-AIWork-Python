"""
Comprehensive Document Verification Testing Script
Tests all files in the doc-verification folder against all Document verification sub-categories
Generates a detailed summary report with accuracy and performance metrics
Supports PDF, Excel (XLSX/XLS), and CSV files
"""
import requests
import json
import os
import time
from pathlib import Path
from datetime import datetime
from typing import Dict, List, Any

# Configuration
API_URL = "http://192.168.0.144:8000/api/v1/document-verification/verify"  # Update with your server URL
DOC_VERIFICATION_FOLDER = r"app\doc-verification"  # Path to doc-verification folder
MAIN_CATEGORY = "Document verification"

# Document verification sub-categories
DOC_VERIFICATION_SUB_CATEGORIES = [
    "Signed and Stamped Quote",
    "Signed and Stamped Table of Benefits",
    "Medical Application Form",
    "Standard Questionnaire",
    "Census List",
    "Ratesheet",
    "Certificate of Continuity (COC) – for Abu Dhabi policy",
    "Member Documents – if member wise, they need to upload (ei. Golden visa, Change status form / Birth Certificate)",
    "LSB declaration",
    "MOL list / Employee list"
]

# Excel/CSV file sub-categories (these accept Excel/CSV files)
EXCEL_SUB_CATEGORIES = ["Census List", "Ratesheet"]

def read_file(file_path: str) -> bytes:
    """Read file as bytes"""
    with open(file_path, 'rb') as f:
        return f.read()

def get_file_mime_type(file_path: str) -> str:
    """Get MIME type based on file extension"""
    ext = Path(file_path).suffix.lower()
    if ext == '.pdf':
        return 'application/pdf'
    elif ext in ['.xlsx', '.xls']:
        return 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    elif ext == '.csv':
        return 'text/csv'
    else:
        return 'application/octet-stream'

def test_document(file_path: str, sub_category: str) -> Dict[str, Any]:
    """
    Test a single file against a sub-category
    
    Returns:
        Dictionary with test results including timing and accuracy
    """
    filename = os.path.basename(file_path)
    
    try:
        # Read file
        file_bytes = read_file(file_path)
        
        # Determine file type
        file_ext = Path(file_path).suffix.lower()
        is_excel = file_ext in ['.xlsx', '.xls', '.csv']
        
        # Check if Excel/CSV is allowed for this sub-category
        if is_excel and sub_category not in EXCEL_SUB_CATEGORIES:
            return {
                "success": False,
                "filename": filename,
                "sub_category": sub_category,
                "is_correct": False,
                "confidence": 0.0,
                "reasoning": f"Excel/CSV files are only allowed for: {', '.join(EXCEL_SUB_CATEGORIES)}",
                "indicators_found": [],
                "verification_method": "error",
                "pages_scanned": 0,
                "time_taken_seconds": 0.0,
                "error": f"Excel/CSV file not allowed for sub-category: {sub_category}"
            }
        
        # Prepare multipart form data
        mime_type = get_file_mime_type(file_path)
        files = {
            'file': (filename, file_bytes, mime_type)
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

def find_doc_verification_files(folder_path: str) -> List[str]:
    """Find all PDF, Excel, and CSV files in the doc-verification folder"""
    files = []
    folder_path_obj = Path(folder_path)
    
    if not folder_path_obj.exists():
        print(f"Error: Document verification folder not found: {folder_path}")
        return files
    
    # Find PDF files
    for pdf_file in folder_path_obj.glob("*.pdf"):
        files.append(str(pdf_file))
    
    # Find Excel files
    for excel_file in folder_path_obj.glob("*.xlsx"):
        files.append(str(excel_file))
    for excel_file in folder_path_obj.glob("*.xls"):
        files.append(str(excel_file))
    
    # Find CSV files
    for csv_file in folder_path_obj.glob("*.csv"):
        files.append(str(csv_file))
    
    return sorted(files)

def generate_summary_report(all_results: List[Dict[str, Any]], output_file: str):
    """Generate a comprehensive summary report"""
    
    # Calculate statistics
    total_tests = len(all_results)
    successful_tests = sum(1 for r in all_results if r.get("success", False))
    accurate_detections = sum(1 for r in all_results if r.get("is_correct", False))
    total_time = sum(r.get("time_taken_seconds", 0) for r in all_results)
    avg_time = total_time / total_tests if total_tests > 0 else 0
    
    # Group results by file
    results_by_file = {}
    for result in all_results:
        filename = result["filename"]
        if filename not in results_by_file:
            results_by_file[filename] = []
        results_by_file[filename].append(result)
    
    # Find best matches for each file
    file_best_matches = {}
    for filename, results in results_by_file.items():
        best_match = None
        best_confidence = -1
        for result in results:
            if result.get("is_correct", False) and result.get("confidence", 0) > best_confidence:
                best_confidence = result.get("confidence", 0)
                best_match = result
        
        file_best_matches[filename] = {
            "best_match": best_match,
            "all_results": results
        }
    
    # Generate report
    report_lines = []
    report_lines.append("=" * 100)
    report_lines.append("DOCUMENT VERIFICATION TEST SUMMARY REPORT")
    report_lines.append("=" * 100)
    report_lines.append(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    report_lines.append(f"Main Category: {MAIN_CATEGORY}")
    report_lines.append(f"Total Files Tested: {len(results_by_file)}")
    report_lines.append(f"Total Tests Performed: {total_tests}")
    report_lines.append(f"Successful API Calls: {successful_tests}")
    report_lines.append(f"Accurate Detections: {accurate_detections}")
    report_lines.append(f"Accuracy Rate: {(accurate_detections/total_tests*100):.2f}%" if total_tests > 0 else "N/A")
    report_lines.append(f"Total Time: {total_time:.2f} seconds")
    report_lines.append(f"Average Time per Test: {avg_time:.2f} seconds")
    report_lines.append("")
    
    # Summary by File
    report_lines.append("=" * 100)
    report_lines.append("SUMMARY BY FILE")
    report_lines.append("=" * 100)
    report_lines.append("")
    
    for filename in sorted(results_by_file.keys()):
        file_results = results_by_file[filename]
        file_time = sum(r.get("time_taken_seconds", 0) for r in file_results)
        file_accurate = sum(1 for r in file_results if r.get("is_correct", False))
        best_match = file_best_matches[filename]["best_match"]
        
        # Determine file type
        file_ext = Path(filename).suffix.lower()
        file_type = "PDF" if file_ext == ".pdf" else ("Excel" if file_ext in [".xlsx", ".xls"] else ("CSV" if file_ext == ".csv" else "Unknown"))
        
        report_lines.append(f"File: {filename} ({file_type})")
        report_lines.append(f"  Total Tests: {len(file_results)}")
        report_lines.append(f"  Accurate Detections: {file_accurate}")
        report_lines.append(f"  Total Time: {file_time:.2f} seconds")
        report_lines.append(f"  Average Time per Test: {file_time/len(file_results):.2f} seconds")
        
        if best_match:
            report_lines.append(f"  ✓ Best Match: {best_match['sub_category']}")
            report_lines.append(f"    Confidence: {best_match['confidence']:.2f}%")
            report_lines.append(f"    Reasoning: {best_match['reasoning'][:100]}...")
        else:
            report_lines.append(f"  ✗ No accurate matches found")
        
        report_lines.append("")
    
    # Detailed results
    report_lines.append("=" * 100)
    report_lines.append("DETAILED RESULTS")
    report_lines.append("=" * 100)
    report_lines.append("")
    
    for filename in sorted(results_by_file.keys()):
        file_results = results_by_file[filename]
        report_lines.append(f"\n{'='*100}")
        report_lines.append(f"File: {filename}")
        report_lines.append(f"{'='*100}")
        
        # Sort by confidence (highest first)
        sorted_results = sorted(file_results, key=lambda x: x.get("confidence", 0), reverse=True)
        
        for i, result in enumerate(sorted_results, 1):
            status = "✓ CORRECT" if result.get("is_correct", False) else "✗ INCORRECT"
            report_lines.append(f"\nTest {i}: {result['sub_category']}")
            report_lines.append(f"  Status: {status}")
            report_lines.append(f"  Confidence: {result.get('confidence', 0):.2f}%")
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
    report_lines.append("Rows: Files | Columns: Sub-Categories")
    report_lines.append("✓ = Correct Match | ✗ = Incorrect Match | - = Not Tested")
    report_lines.append("")
    
    # Header
    header = f"{'File':<40}"
    for sub_cat in DOC_VERIFICATION_SUB_CATEGORIES:
        header += f"{sub_cat[:20]:<22}"
    report_lines.append(header)
    report_lines.append("-" * len(header))
    
    # Rows
    for filename in sorted(results_by_file.keys()):
        row = f"{filename:<40}"
        file_results = {r["sub_category"]: r for r in results_by_file[filename]}
        
        for sub_cat in DOC_VERIFICATION_SUB_CATEGORIES:
            if sub_cat in file_results:
                result = file_results[sub_cat]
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
                "total_files": len(results_by_file),
                "total_tests": total_tests,
                "successful_tests": successful_tests,
                "accurate_detections": accurate_detections,
                "accuracy_rate": (accurate_detections/total_tests*100) if total_tests > 0 else 0,
                "total_time_seconds": total_time,
                "average_time_seconds": avg_time
            },
            "results_by_file": file_best_matches,
            "all_results": all_results
        }, f, indent=2, ensure_ascii=False)
    
    print(f"✓ JSON results saved to: {json_output_file}")

def main():
    """Main test execution"""
    print("=" * 100)
    print("DOCUMENT VERIFICATION COMPREHENSIVE TESTING")
    print("=" * 100)
    print(f"API URL: {API_URL}")
    print(f"Document Verification Folder: {DOC_VERIFICATION_FOLDER}")
    print(f"Main Category: {MAIN_CATEGORY}")
    print(f"Sub-Categories to Test: {len(DOC_VERIFICATION_SUB_CATEGORIES)}")
    print(f"Excel/CSV Sub-Categories: {', '.join(EXCEL_SUB_CATEGORIES)}")
    print("-" * 100)
    
    # Find all files
    files = find_doc_verification_files(DOC_VERIFICATION_FOLDER)
    
    if not files:
        print(f"Error: No files found in {DOC_VERIFICATION_FOLDER}")
        return
    
    print(f"\nFound {len(files)} files:")
    for file_path in files:
        file_ext = Path(file_path).suffix.lower()
        file_type = "PDF" if file_ext == ".pdf" else ("Excel" if file_ext in [".xlsx", ".xls"] else ("CSV" if file_ext == ".csv" else "Unknown"))
        print(f"  - {os.path.basename(file_path)} ({file_type})")
    
    print("\n" + "=" * 100)
    print("Starting Tests...")
    print("=" * 100)
    
    all_results = []
    total_tests = len(files) * len(DOC_VERIFICATION_SUB_CATEGORIES)
    current_test = 0
    
    # Test each file against each sub-category
    for file_path in files:
        filename = os.path.basename(file_path)
        file_ext = Path(file_path).suffix.lower()
        file_type = "PDF" if file_ext == ".pdf" else ("Excel" if file_ext in [".xlsx", ".xls"] else ("CSV" if file_ext == ".csv" else "Unknown"))
        
        print(f"\nTesting File: {filename} ({file_type})")
        print("-" * 100)
        
        for sub_category in DOC_VERIFICATION_SUB_CATEGORIES:
            current_test += 1
            
            # Skip Excel/CSV files for non-Excel sub-categories
            is_excel = file_ext in ['.xlsx', '.xls', '.csv']
            is_pdf = file_ext == '.pdf'
            
            # Skip Excel/CSV files for non-Excel sub-categories
            if is_excel and sub_category not in EXCEL_SUB_CATEGORIES:
                print(f"[{current_test}/{total_tests}] Skipping {sub_category[:50]}... (Excel/CSV not allowed)", flush=True)
                continue
            
            # Skip PDF files for Excel-only sub-categories
            if is_pdf and sub_category in EXCEL_SUB_CATEGORIES:
                print(f"[{current_test}/{total_tests}] Skipping {sub_category[:50]}... (PDF not allowed, Excel/CSV required)", flush=True)
                continue
            
            print(f"[{current_test}/{total_tests}] Testing against: {sub_category[:50]}...", end=" ", flush=True)
            
            result = test_document(file_path, sub_category)
            all_results.append(result)
            
            if result.get("success", False):
                status = "✓" if result.get("is_correct", False) else "✗"
                confidence = result.get("confidence", 0)
                time_taken = result.get("time_taken_seconds", 0)
                print(f"{status} Confidence: {confidence:.2f}% | Time: {time_taken:.2f}s")
            else:
                print(f"✗ ERROR: {result.get('error', 'Unknown error')[:50]}")
    
    # Generate summary report
    print("\n" + "=" * 100)
    print("Generating Summary Report...")
    print("=" * 100)
    
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_file = f"readme files/2DOC_VERIFICATION_TEST_SUMMARY_{timestamp}.md"
    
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

