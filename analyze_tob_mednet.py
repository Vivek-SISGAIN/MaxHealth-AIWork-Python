"""
Script to analyze TOB - DUBAI.pdf, find MEDNET products, get AI recommendations,
and display a clear comparison of benefits and recommendation reasons.
Generates an HTML report for easy viewing.
"""
import sys
import os
from pathlib import Path
from typing import Dict, Any, List, Optional
import json
from datetime import datetime

# Add the app directory to the path
sys.path.insert(0, str(Path(__file__).parent))

from app.utils.document_parser import DocumentParser
from app.services.benefit_llm_matching_service import BenefitLLMMatchingService
from app.services.product_service import ProductService
from app.database import get_sql_server_db
from sqlalchemy.orm import Session


def extract_tob_benefits(file_path: str, gender: str = "male") -> Dict[str, Any]:
    """Extract benefits from TOB PDF file"""
    print(f"\n{'='*80}")
    print(f"Extracting benefits from: {file_path}")
    print(f"Gender: {gender}")
    print(f"{'='*80}\n")
    
    parser = DocumentParser()
    
    try:
        parsed_data = parser.parse_document(
            file_path=file_path,
            gender=gender,
            use_enhanced_extraction=True
        )
    except Exception as e:
        print(f"Standard extraction failed: {e}")
        print("Attempting fallback extraction using PyMuPDF...")
        
        try:
            import fitz  # PyMuPDF
            from app.services.enhanced_tob_extraction import EnhancedTOBExtraction
            
            # Extract text from PDF
            pdf_document = fitz.open(file_path)
            total_pages = len(pdf_document)
            
            full_text = []
            for page_num in range(total_pages):
                page = pdf_document[page_num]
                page_text = page.get_text()
                if page_text.strip():
                    full_text.append(page_text)
            
            pdf_document.close()
            combined_text = "\n\n".join(full_text)
            
            if not combined_text.strip():
                raise ValueError("No text could be extracted from PDF")
            
            print(f"Extracted {len(combined_text)} characters from {total_pages} pages")
            
            # Create mock textract_data structure
            textract_data = {
                'raw_text': combined_text,
                'tables': [],
                'forms': []
            }
            
            # Use enhanced extraction
            enhanced_extractor = EnhancedTOBExtraction()
            structured_benefits = enhanced_extractor.extract_structured_benefits(
                textract_data,
                gender=gender
            )
            
            parsed_data = {
                "status": "parsed",
                "extraction_method": "pymupdf_fallback",
                "structured_benefits": structured_benefits,
                "metadata": {
                    "file_path": file_path,
                    "gender": gender
                }
            }
        except Exception as fallback_error:
            print(f"Fallback extraction also failed: {fallback_error}")
            raise
    
    return parsed_data


def get_mednet_network_id(db: Session) -> Optional[int]:
    """Get MEDNET network ID"""
    network_id = ProductService.get_network_id_by_name(db, "MEDNET")
    return network_id


def format_benefit(benefit: Dict[str, Any]) -> str:
    """Format a benefit for display"""
    parts = []
    if benefit.get("benefit_name"):
        parts.append(f"Name: {benefit['benefit_name']}")
    if benefit.get("limit"):
        parts.append(f"Limit: {benefit['limit']}")
    if benefit.get("co_pay"):
        parts.append(f"Co-Pay: {benefit['co_pay']}")
    if benefit.get("deductible"):
        parts.append(f"Deductible: {benefit['deductible']}")
    if benefit.get("area_of_coverage"):
        parts.append(f"Coverage: {benefit['area_of_coverage']}")
    return " | ".join(parts) if parts else str(benefit)


def display_tob_benefits(parsed_data: Dict[str, Any]):
    """Display extracted TOB benefits"""
    structured_benefits = parsed_data.get("structured_benefits", {})
    
    print("\n" + "="*80)
    print("EXTRACTED TOB BENEFITS")
    print("="*80)
    
    # Inpatient Benefits
    inpatient = structured_benefits.get("inpatient", [])
    if inpatient:
        print(f"\n📋 INPATIENT BENEFITS ({len(inpatient)}):")
        print("-" * 80)
        for i, benefit in enumerate(inpatient, 1):
            print(f"{i}. {format_benefit(benefit)}")
    
    # Outpatient Benefits
    outpatient = structured_benefits.get("outpatient", [])
    if outpatient:
        print(f"\n📋 OUTPATIENT BENEFITS ({len(outpatient)}):")
        print("-" * 80)
        for i, benefit in enumerate(outpatient, 1):
            print(f"{i}. {format_benefit(benefit)}")
    
    # Maternity Benefits
    maternity = structured_benefits.get("maternity", [])
    if maternity:
        print(f"\n📋 MATERNITY BENEFITS ({len(maternity)}):")
        print("-" * 80)
        for i, benefit in enumerate(maternity, 1):
            print(f"{i}. {format_benefit(benefit)}")
    
    # Other Benefits
    other = structured_benefits.get("other", [])
    if other:
        print(f"\n📋 OTHER BENEFITS ({len(other)}):")
        print("-" * 80)
        for i, benefit in enumerate(other, 1):
            print(f"{i}. {format_benefit(benefit)}")
    
    print("\n" + "="*80 + "\n")


def generate_html_report(
    parsed_data: Dict[str, Any],
    recommendations: Dict[str, Any],
    db: Session,
    output_path: str
):
    """Generate HTML report with TOB benefits and AI recommendation comparison"""
    recs = recommendations.get("recommendations", [])
    summary = recommendations.get("summary", {})
    
    if not recs:
        html = """
        <html>
        <head><title>TOB Analysis - No Recommendations</title></head>
        <body>
            <h1>No Recommendations Found</h1>
            <p>No recommendations were generated. Please check the TOB file and try again.</p>
        </body>
        </html>
        """
        with open(output_path, 'w', encoding='utf-8') as f:
            f.write(html)
        return
    
    # Get the best recommended plan
    best_plan_id = summary.get("best_plan_id")
    best_recommendation = next((r for r in recs if r.get("plan_id") == best_plan_id), recs[0])
    
    # Get plan details with benefits
    plan_id = best_recommendation.get("plan_id")
    plan_details = ProductService.get_plan_with_details(db, plan_id)
    
    structured_benefits = parsed_data.get("structured_benefits", {})
    inpatient_benefits = structured_benefits.get("inpatient", [])
    outpatient_benefits = structured_benefits.get("outpatient", [])
    maternity_benefits = structured_benefits.get("maternity", [])
    
    plan_benefits = plan_details.get("benefits", []) if plan_details else []
    matching_benefits = best_recommendation.get("matching_benefits", [])
    missing_benefits = best_recommendation.get("missing_benefits", [])
    additional_benefits = best_recommendation.get("additional_benefits", [])
    key_advantages = best_recommendation.get("key_advantages", [])
    key_concerns = best_recommendation.get("key_concerns", [])
    recommendation_reason = best_recommendation.get("recommendation_reason", "")
    top_reasons = summary.get("top_3_reasons", [])
    
    html = f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>TOB Analysis - MEDNET Recommendation</title>
        <style>
            * {{
                margin: 0;
                padding: 0;
                box-sizing: border-box;
            }}
            body {{
                font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
                line-height: 1.6;
                color: #333;
                background: #f5f5f5;
                padding: 20px;
            }}
            .container {{
                max-width: 1400px;
                margin: 0 auto;
                background: white;
                padding: 30px;
                border-radius: 10px;
                box-shadow: 0 2px 10px rgba(0,0,0,0.1);
            }}
            h1 {{
                color: #1a237e;
                border-bottom: 3px solid #3949ab;
                padding-bottom: 10px;
                margin-bottom: 30px;
            }}
            h2 {{
                color: #283593;
                margin-top: 30px;
                margin-bottom: 15px;
                padding: 10px;
                background: #e3f2fd;
                border-left: 4px solid #3949ab;
            }}
            h3 {{
                color: #3949ab;
                margin-top: 20px;
                margin-bottom: 10px;
            }}
            .recommendation-box {{
                background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                color: white;
                padding: 25px;
                border-radius: 8px;
                margin: 20px 0;
            }}
            .recommendation-box h2 {{
                color: white;
                background: none;
                border: none;
                padding: 0;
                margin: 0 0 15px 0;
            }}
            .score-box {{
                display: flex;
                gap: 20px;
                margin: 15px 0;
                flex-wrap: wrap;
            }}
            .score-item {{
                background: rgba(255,255,255,0.2);
                padding: 10px 20px;
                border-radius: 5px;
                flex: 1;
                min-width: 150px;
            }}
            .score-item strong {{
                display: block;
                font-size: 24px;
                margin-bottom: 5px;
            }}
            table {{
                width: 100%;
                border-collapse: collapse;
                margin: 15px 0;
                background: white;
            }}
            th {{
                background: #3949ab;
                color: white;
                padding: 12px;
                text-align: left;
                font-weight: 600;
            }}
            td {{
                padding: 10px;
                border-bottom: 1px solid #e0e0e0;
            }}
            tr:hover {{
                background: #f5f5f5;
            }}
            .match-exact {{
                background: #e8f5e9;
                border-left: 4px solid #4caf50;
            }}
            .match-better {{
                background: #e3f2fd;
                border-left: 4px solid #2196f3;
            }}
            .match-partial {{
                background: #fff3e0;
                border-left: 4px solid #ff9800;
            }}
            .benefit-comparison {{
                display: grid;
                grid-template-columns: 1fr 1fr;
                gap: 20px;
                margin: 20px 0;
            }}
            .benefit-section {{
                background: #f9f9f9;
                padding: 15px;
                border-radius: 5px;
                border: 1px solid #e0e0e0;
            }}
            .benefit-item {{
                padding: 8px;
                margin: 5px 0;
                background: white;
                border-left: 3px solid #3949ab;
                border-radius: 3px;
            }}
            .advantages {{
                background: #e8f5e9;
                padding: 15px;
                border-radius: 5px;
                margin: 15px 0;
            }}
            .concerns {{
                background: #ffebee;
                padding: 15px;
                border-radius: 5px;
                margin: 15px 0;
            }}
            .reason-box {{
                background: #fff9c4;
                padding: 20px;
                border-radius: 5px;
                margin: 15px 0;
                border-left: 5px solid #fbc02d;
            }}
            ul {{
                margin-left: 20px;
                margin-top: 10px;
            }}
            li {{
                margin: 8px 0;
            }}
            .badge {{
                display: inline-block;
                padding: 4px 8px;
                border-radius: 3px;
                font-size: 12px;
                font-weight: bold;
                margin-left: 10px;
            }}
            .badge-exact {{
                background: #4caf50;
                color: white;
            }}
            .badge-better {{
                background: #2196f3;
                color: white;
            }}
            .badge-partial {{
                background: #ff9800;
                color: white;
            }}
            .metadata {{
                background: #f5f5f5;
                padding: 15px;
                border-radius: 5px;
                margin-bottom: 20px;
            }}
            .metadata p {{
                margin: 5px 0;
            }}
        </style>
    </head>
    <body>
        <div class="container">
            <h1>📋 TOB Analysis & AI Recommendation Report</h1>
            
            <div class="metadata">
                <p><strong>Analysis Date:</strong> {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}</p>
                <p><strong>Source File:</strong> TOB - DUBAI.pdf</p>
                <p><strong>Network:</strong> MEDNET</p>
            </div>
            
            <div class="recommendation-box">
                <h2>🤖 AI RECOMMENDED PLAN</h2>
                <h3>{best_recommendation.get('plan_name', 'N/A')}</h3>
                <p><strong>Product:</strong> {best_recommendation.get('product_name', 'N/A')}</p>
                <p><strong>Network:</strong> {best_recommendation.get('network_name', 'N/A')}</p>
                <p><strong>Plan ID:</strong> {best_recommendation.get('plan_id', 'N/A')}</p>
                
                <div class="score-box">
                    <div class="score-item">
                        <strong>{best_recommendation.get('overall_match_score', 0)}%</strong>
                        <span>Overall Match</span>
                    </div>
                    <div class="score-item">
                        <strong>{best_recommendation.get('inpatient_match_score', 0)}%</strong>
                        <span>Inpatient Match</span>
                    </div>
                    <div class="score-item">
                        <strong>{best_recommendation.get('outpatient_match_score', 0)}%</strong>
                        <span>Outpatient Match</span>
                    </div>
                </div>
            </div>
            
            <h2>💡 Why AI Recommended This Plan</h2>
            <div class="reason-box">
                <p><strong>Recommendation Reason:</strong></p>
                <p>{recommendation_reason or 'No specific reason provided.'}</p>
            </div>
            
    """
    
    if top_reasons:
        html += "<h3>Top Reasons:</h3><ul>"
        for reason in top_reasons:
            html += f"<li>{reason}</li>"
        html += "</ul>"
    
    if key_advantages:
        html += '<div class="advantages"><h3>✨ Key Advantages</h3><ul>'
        for adv in key_advantages:
            html += f"<li>{adv}</li>"
        html += "</ul></div>"
    
    if key_concerns:
        html += '<div class="concerns"><h3>⚠️ Key Concerns</h3><ul>'
        for concern in key_concerns:
            html += f"<li>{concern}</li>"
        html += "</ul></div>"
    
    html += """
            
            <h2>📊 Benefit Comparison</h2>
            
    """
    
    html += f"""
            <h3>🔗 Matching Benefits ({len(matching_benefits)})</h3>
            <p>Benefits from your TOB that match with the recommended plan:</p>
            <table>
                <thead>
                    <tr>
                        <th>Match Type</th>
                        <th>Your TOB Benefit</th>
                        <th>Plan Benefit</th>
                        <th>Improvements</th>
                        <th>Concerns</th>
                    </tr>
                </thead>
                <tbody>
    """
    
    for match in matching_benefits:
        match_type = match.get("match_type", "partial")
        match_class = f"match-{match_type}"
        badge_class = f"badge-{match_type}"
        user_benefit = match.get("user_benefit", "N/A")
        plan_benefit = match.get("plan_benefit", "N/A")
        improvements = match.get("improvements", "")
        concerns = match.get("concerns", "")
        
        html += f"""
                    <tr class="{match_class}">
                        <td><span class="badge {badge_class}">{match_type.upper()}</span></td>
                        <td>{user_benefit}</td>
                        <td>{plan_benefit}</td>
                        <td>{improvements or '-'}</td>
                        <td>{concerns or '-'}</td>
                    </tr>
        """
    
    html += """
                </tbody>
            </table>
            
            <div class="benefit-comparison">
                <div class="benefit-section">
                    <h3>📋 Your TOB Benefits</h3>
    """
    
    if inpatient_benefits:
        html += "<h4>Inpatient Benefits:</h4><ul>"
        for benefit in inpatient_benefits:
            benefit_str = format_benefit(benefit)
            html += f"<li class='benefit-item'>{benefit_str}</li>"
        html += "</ul>"
    
    if outpatient_benefits:
        html += "<h4>Outpatient Benefits:</h4><ul>"
        for benefit in outpatient_benefits:
            benefit_str = format_benefit(benefit)
            html += f"<li class='benefit-item'>{benefit_str}</li>"
        html += "</ul>"
    
    if maternity_benefits:
        html += "<h4>Maternity Benefits:</h4><ul>"
        for benefit in maternity_benefits:
            benefit_str = format_benefit(benefit)
            html += f"<li class='benefit-item'>{benefit_str}</li>"
        html += "</ul>"
    
    html += """
                </div>
                
                <div class="benefit-section">
                    <h3>📋 Recommended Plan Benefits</h3>
    """
    
    html += f"<p>Total Benefits: {len(plan_benefits)}</p>"
    
    if plan_benefits:
        html += "<ul>"
        for benefit in plan_benefits[:50]:  # Show first 50
            desc = benefit.Description or "N/A"
            limit = benefit.Limit or "N/A"
            copay = benefit.CoPayment or "N/A"
            available = "✓" if benefit.IsAvailable else "✗"
            html += f"<li class='benefit-item'><strong>{desc}</strong> | Limit: {limit} | Co-Pay: {copay} | Available: {available}</li>"
        html += "</ul>"
        if len(plan_benefits) > 50:
            html += f"<p><em>... and {len(plan_benefits) - 50} more benefits</em></p>"
    
    html += """
                </div>
            </div>
    """
    
    if missing_benefits:
        html += f"""
            <h3>⚠️ Missing Benefits ({len(missing_benefits)})</h3>
            <p>Benefits in your TOB but not in the recommended plan:</p>
            <ul>
        """
        for missing in missing_benefits:
            html += f"<li>{missing}</li>"
        html += "</ul>"
    
    if additional_benefits:
        html += f"""
            <h3>➕ Additional Benefits ({len(additional_benefits)})</h3>
            <p>Benefits in the recommended plan but not in your TOB:</p>
            <ul>
        """
        for additional in additional_benefits:
            html += f"<li>{additional}</li>"
        html += "</ul>"
    
    html += """
        </div>
    </body>
    </html>
    """
    
    with open(output_path, 'w', encoding='utf-8') as f:
        f.write(html)
    
    print(f"\n✅ HTML report generated: {output_path}")
    print(f"   Open this file in your browser to view the detailed comparison.")


def main():
    """Main function"""
    script_dir = Path(__file__).parent
    tob_file = script_dir / "TOB - DUBAI.pdf"
    
    # Check if TOB file exists
    if not tob_file.exists():
        print(f"❌ Error: TOB file not found: {tob_file}")
        return
    
    print("\n" + "="*80)
    print("TOB ANALYSIS & MEDNET PRODUCT RECOMMENDATION")
    print("="*80)
    
    try:
        # Step 1: Extract TOB benefits
        parsed_data = extract_tob_benefits(str(tob_file), gender="male")
        
        # Step 2: Get structured benefits
        structured_benefits = parsed_data.get("structured_benefits", {})
        inpatient_benefits = structured_benefits.get("inpatient", [])
        outpatient_benefits = structured_benefits.get("outpatient", [])
        
        if not inpatient_benefits and not outpatient_benefits:
            print("❌ No inpatient or outpatient benefits found in TOB!")
            return
        
        # Display extracted benefits
        display_tob_benefits(parsed_data)
        
        # Step 3: Get database connection
        db_gen = get_sql_server_db()
        db: Session = next(db_gen)
        
        try:
            # Step 4: Get MEDNET network ID
            network_id = get_mednet_network_id(db)
            if not network_id:
                print("❌ MEDNET network not found in database!")
                return
            
            print(f"✅ Found MEDNET network (ID: {network_id})")
            
            # Step 5: Convert benefits to format expected by matching service
            user_inpatient = []
            for benefit in inpatient_benefits:
                user_inpatient.append({
                    "benefit_name": benefit.get("benefit_name", ""),
                    "benefit_category": benefit.get("benefit_category", "INPATIENT"),
                    "limit": benefit.get("limit"),
                    "co_pay": benefit.get("co_pay"),
                    "deductible": benefit.get("deductible"),
                    "area_of_coverage": benefit.get("area_of_coverage"),
                    "details": benefit.get("details")
                })
            
            user_outpatient = []
            for benefit in outpatient_benefits:
                user_outpatient.append({
                    "benefit_name": benefit.get("benefit_name", ""),
                    "benefit_category": benefit.get("benefit_category", "OUTPATIENT"),
                    "limit": benefit.get("limit"),
                    "co_pay": benefit.get("co_pay"),
                    "deductible": benefit.get("deductible"),
                    "area_of_coverage": benefit.get("area_of_coverage"),
                    "details": benefit.get("details")
                })
            
            print(f"\n📊 Preparing to match:")
            print(f"   - {len(user_inpatient)} inpatient benefits")
            print(f"   - {len(user_outpatient)} outpatient benefits")
            print(f"   - Network: MEDNET")
            
            # Step 6: Get AI recommendations
            print(f"\n🤖 Running AI matching analysis...")
            matching_service = BenefitLLMMatchingService()
            
            recommendations = matching_service.match_and_recommend(
                sql_server_db=db,
                user_inpatient_benefits=user_inpatient,
                user_outpatient_benefits=user_outpatient,
                network_id=network_id,
                limit_plans=20  # Analyze up to 20 plans
            )
            
            # Step 7: Generate HTML report
            output_html = script_dir / "TOB_MEDNET_Analysis_Report.html"
            generate_html_report(parsed_data, recommendations, db, str(output_html))
            
            print(f"\n{'='*80}")
            print(f"✅ Analysis Complete!")
            print(f"{'='*80}")
            print(f"\n📄 HTML Report: {output_html}")
            print(f"   Open this file in your web browser to view the detailed comparison.")
            print(f"\n")
            
        finally:
            db.close()
        
    except Exception as e:
        print(f"\n❌ Error: {str(e)}")
        import traceback
        traceback.print_exc()


if __name__ == "__main__":
    main()

