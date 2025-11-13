from sqlalchemy.orm import Session
from typing import List, Optional, Dict, Any
from app.models.recommendation import Recommendation
from app.models.case import Case
from app.models.tob import TOB, TOBStatus, TOBType
from app.services.tob_service import TOBService
from app.services.plan_matching_service import PlanMatchingService
from app.services.llm_recommendation_service import LLMRecommendationService
from app.database import get_sql_server_db
from app.config import settings


class RecommendationService:
    """Service for AI recommendation logic with LLM enhancement"""
    
    def __init__(self, tob_service: TOBService):
        self.tob_service = tob_service
        self.plan_matcher = PlanMatchingService()
        # Initialize LLM service if enabled
        if settings.LLM_ENABLED:
            try:
                self.llm_service = LLMRecommendationService(self.plan_matcher)
            except Exception as e:
                print(f"Warning: LLM service not available: {e}. Using deterministic matching only.")
                self.llm_service = None
        else:
            self.llm_service = None
    
    def generate_recommendation(
        self,
        db: Session,
        case_id: int,
        include_competitors: bool = True
    ) -> Recommendation:
        """
        Generate AI recommendation based on uploaded TOBs
        
        Process:
        1. Get processed TOBs for the case
        2. Extract benefits from existing TOB
        3. Query SQL Server for all active plans (with latest prices)
        4. Match TOB benefits with plan benefits
        5. Calculate similarity scores
        6. Return top recommendation
        """
        
        # Get all processed TOBs for the case
        tobs_data = self.tob_service.get_case_tobs_for_recommendation(db, case_id)
        
        existing_tobs = tobs_data.get("existing", [])
        competitor_tobs = tobs_data.get("competitor", []) if include_competitors else []
        
        if not existing_tobs:
            raise ValueError("No existing TOB found. Please upload at least one existing TOB.")
        
        # Get benefits from existing TOB (use first one if multiple)
        primary_tob = existing_tobs[0]
        tob_benefits = self.tob_service.get_tob_benefits(db, primary_tob.id)
        
        if not tob_benefits:
            raise ValueError("No benefits extracted from TOB. Please ensure TOB is processed.")
        
        # Get case information for LLM context
        case = db.query(Case).filter(Case.id == case_id).first()
        
        # Prepare competitor data if available
        competitor_data = None
        if competitor_tobs:
            competitor_data = []
            for comp_tob in competitor_tobs:
                comp_benefits = self.tob_service.get_tob_benefits(db, comp_tob.id)
                competitor_data.append({
                    "tob_id": comp_tob.id,
                    "benefits": [
                        {
                            "name": b.benefit_name,
                            "limit": b.limit,
                            "co_pay": b.co_pay
                        }
                        for b in comp_benefits
                    ]
                })
        
        # Get SQL Server database session
        sql_server_db_gen = get_sql_server_db()
        sql_server_db = next(sql_server_db_gen)
        
        try:
            # Get preferred network if set
            preferred_network = case.preferred_network.value if case.preferred_network else None
            network_id = None
            if preferred_network:
                from app.services.product_service import ProductService
                network_id = ProductService.get_network_id_by_name(sql_server_db, preferred_network)
                if not network_id:
                    print(f"Warning: Network '{preferred_network}' not found in database. Proceeding without network filter.")
            
            # Check LLM mode: "ai_only" or "hybrid"
            llm_mode = getattr(settings, 'LLM_MODE', 'ai_only').lower()
            
            # Use AI-only mode (no deterministic matching)
            if llm_mode == "ai_only" and self.llm_service and case:
                try:
                    recommendation_data = self.llm_service.generate_ai_only_recommendation(
                        db=db,
                        sql_server_db=sql_server_db,
                        case=case,
                        tob_benefits=tob_benefits,
                        competitor_data=competitor_data,
                        limit_plans=20,  # Analyze top 20 plans
                        network_id=network_id  # Filter by network if specified
                    )
                except Exception as e:
                    print(f"AI-only recommendation failed: {e}. Falling back to hybrid mode.")
                    # Fallback to hybrid mode
                    llm_mode = "hybrid"
            
            # Use hybrid mode (deterministic + LLM) or fallback
            if llm_mode == "hybrid" or not self.llm_service or not case:
                # Find matching plans using deterministic matching
                matching_plans = self.plan_matcher.find_matching_plans(
                    db=db,
                    sql_server_db=sql_server_db,
                    tob_benefits=tob_benefits,
                    limit=5,  # Get top 5 matches
                    network_id=network_id  # Filter by network if specified
                )
                
                if not matching_plans:
                    raise ValueError("No matching plans found. Please check TOB data.")
                
                if self.llm_service and case:
                    try:
                        recommendation_data = self.llm_service.generate_intelligent_recommendation(
                            db=db,
                            sql_server_db=sql_server_db,
                            case=case,
                            tob_benefits=tob_benefits,
                            matching_plans=matching_plans,
                            competitor_data=competitor_data
                        )
                    except Exception as e:
                        print(f"LLM enhancement failed: {e}. Falling back to deterministic matching.")
                        # Fallback to deterministic
                        top_match = matching_plans[0]
                        recommendation_data = self.plan_matcher.generate_recommendation_details(top_match)
                        recommendation_data["recommendation_type"] = "deterministic"
                else:
                    # Use deterministic matching only
                    top_match = matching_plans[0]
                    recommendation_data = self.plan_matcher.generate_recommendation_details(top_match)
                    recommendation_data["recommendation_type"] = "deterministic"
                
                # Calculate cost savings if we have competitor data
                if competitor_tobs and matching_plans[0].get("plan_details", {}).get("prices"):
                    # This would compare with competitor premiums
                    # For now, set to None
                    recommendation_data["cost_savings_percentage"] = None
            
            # Extract LLM insights if available
            llm_insights = None
            recommendation_type = recommendation_data.get("recommendation_type", "deterministic")
            if recommendation_type in ["llm_enhanced", "ai_only"]:
                llm_insights = {
                    "improvements": recommendation_data.get("improvements", []),
                    "trade_offs": recommendation_data.get("trade_offs", []),
                    "suitability_analysis": recommendation_data.get("suitability_analysis", ""),
                    "risk_assessment": recommendation_data.get("risk_assessment", ""),
                    "cost_analysis": recommendation_data.get("cost_analysis", ""),
                    "comparison_with_competitors": recommendation_data.get("comparison_with_competitors", "")
                }
            
            # Extract plan_id and product_id from recommendation_data if available
            recommended_plan_id = recommendation_data.get("plan_id")
            recommended_product_id = recommendation_data.get("product_id")
            
            # Store plan_id in llm_insights if not already there
            if recommended_plan_id and llm_insights:
                llm_insights["recommended_plan_id"] = recommended_plan_id
            elif recommended_plan_id:
                llm_insights = {"recommended_plan_id": recommended_plan_id}
            
            # Save recommendation to database
            db_recommendation = Recommendation(
                case_id=case_id,
                product_name=recommendation_data["product_name"],
                network=recommendation_data["network"],
                confidence_score=recommendation_data.get("llm_confidence", recommendation_data.get("confidence_score", 0.0)),
                coverage_match_percentage=recommendation_data["coverage_match_percentage"],
                cost_savings_percentage=recommendation_data.get("cost_savings_percentage"),
                premium_per_member=recommendation_data.get("premium_per_member"),
                total_premium=recommendation_data.get("total_premium"),
                justifications=recommendation_data.get("intelligent_justifications") or recommendation_data.get("justifications", []),
                highlights=recommendation_data["highlights"],
                network_facilities_count=recommendation_data.get("network_facilities_count"),
                llm_insights=llm_insights,
                recommendation_type=recommendation_type,
                is_selected=0
            )
            
            db.add(db_recommendation)
            db.commit()
            db.refresh(db_recommendation)
            
            return db_recommendation
            
        finally:
            sql_server_db.close()
    
    
    def get_recommendations_by_case(
        self,
        db: Session,
        case_id: int
    ) -> List[Recommendation]:
        """Get all recommendations for a case"""
        return db.query(Recommendation).filter(
            Recommendation.case_id == case_id
        ).order_by(Recommendation.confidence_score.desc()).all()
    
    def get_recommendation_by_id(
        self,
        db: Session,
        recommendation_id: int
    ) -> Optional[Recommendation]:
        """Get recommendation by ID"""
        return db.query(Recommendation).filter(
            Recommendation.id == recommendation_id
        ).first()
    
    def select_recommendation(
        self,
        db: Session,
        recommendation_id: int
    ) -> Optional[Recommendation]:
        """Mark a recommendation as selected"""
        recommendation = db.query(Recommendation).filter(
            Recommendation.id == recommendation_id
        ).first()
        
        if not recommendation:
            return None
        
        # Unselect all other recommendations for this case
        db.query(Recommendation).filter(
            Recommendation.case_id == recommendation.case_id
        ).update({"is_selected": 0})
        
        # Select this recommendation
        recommendation.is_selected = 1
        db.commit()
        db.refresh(recommendation)
        
        return recommendation
    
    def get_multiple_product_recommendations(
        self,
        db: Session,
        sql_server_db: Session,
        case_id: int,
        network_id: Optional[int],
        gender: str,
        similarity_threshold: float = 0.6
    ) -> List[Dict[str, Any]]:
        """
        Get multiple product recommendations with similarity scores
        
        Args:
            db: PostgreSQL database session
            sql_server_db: SQL Server database session
            case_id: Case ID
            network_id: Network ID to filter products
            gender: 'male' or 'female' - determines which benefits to compare
            similarity_threshold: Minimum similarity score to mark as recommended (default: 0.6)
        
        Returns:
            List of product recommendations with similarity scores
        """
        from app.services.product_service import ProductService
        
        # Get all processed TOBs for the case
        tobs_data = self.tob_service.get_case_tobs_for_recommendation(db, case_id)
        existing_tobs = tobs_data.get("existing", [])
        
        if not existing_tobs:
            raise ValueError("No existing TOB found. Please upload at least one existing TOB.")
        
        # Get benefits from existing TOB
        primary_tob = existing_tobs[0]
        tob_benefits = self.tob_service.get_tob_benefits(db, primary_tob.id)
        
        if not tob_benefits:
            raise ValueError("No benefits extracted from TOB. Please ensure TOB is processed.")
        
        # Filter benefits based on gender
        gender_lower = gender.lower()
        if gender_lower == 'male':
            # For male: focus on inpatient (Category 10) and outpatient (Category 20)
            # Filter benefits that are related to inpatient/outpatient
            filtered_benefits = [
                b for b in tob_benefits
                if any(keyword in (b.benefit_name or "").lower() 
                       for keyword in ['inpatient', 'outpatient', 'annual', 'limit', 'sum assured', 'network', 'coverage'])
            ]
        elif gender_lower == 'female':
            # For female: include inpatient, outpatient, AND maternity
            filtered_benefits = [
                b for b in tob_benefits
                if any(keyword in (b.benefit_name or "").lower() 
                       for keyword in ['inpatient', 'outpatient', 'maternity', 'annual', 'limit', 'sum assured', 'network', 'coverage'])
            ]
        else:
            filtered_benefits = tob_benefits
        
        # Get all products for the network
        products = ProductService.get_all_products(sql_server_db, network_id=network_id)
        
        if not products:
            return []
        
        # Get all plans for all products
        product_ids = [p.ID for p in products]
        plans_by_product = ProductService.get_plans_by_product_ids(
            sql_server_db,
            product_ids=product_ids,
            network_id=network_id,
            include_archived=False
        )
        
        # Calculate similarity scores for each product
        product_recommendations = []
        
        for product in products:
            product_plans = plans_by_product.get(product.ID, [])
            
            if not product_plans:
                # Product with no plans - low similarity
                product_recommendations.append({
                    "product_id": product.ID,
                    "product_name": product.Name,
                    "similarity_score": 0.0,
                    "best_plan_id": None,
                    "best_plan_name": None,
                    "recommendation_reason": None,
                    "is_recommended": False
                })
                continue
            
            # Find best matching plan for this product
            best_match = None
            best_score = 0.0
            best_plan = None
            
            for plan in product_plans:
                plan_details = self.plan_matcher._build_plan_details(plan)
                plan_benefits = plan_details.get("benefits", [])
                
                # Compare filtered TOB benefits with plan benefits
                comparison = self.plan_matcher.benefit_matcher.compare_benefits(
                    filtered_benefits, plan_benefits
                )
                
                match_score = self.plan_matcher._calculate_plan_match_score(comparison, plan_details)
                
                if match_score > best_score:
                    best_score = match_score
                    best_match = comparison
                    best_plan = plan
            
            # Generate recommendation details if we have a good match
            recommendation_reason = None
            if best_match and best_plan:
                recommendation_details = self.plan_matcher.generate_recommendation_details({
                    "plan": best_plan,
                    "plan_details": self.plan_matcher._build_plan_details(best_plan),
                    "benefit_comparison": best_match,
                    "match_score": best_score
                })
                
                if recommendation_details.get("justifications"):
                    if isinstance(recommendation_details["justifications"], list):
                        top_reasons = [str(r) for r in recommendation_details["justifications"][:3] if r]
                        if top_reasons:
                            recommendation_reason = "\n".join([f"{i+1}. {r}" for i, r in enumerate(top_reasons)])
                    else:
                        recommendation_reason = str(recommendation_details["justifications"])
            
            product_recommendations.append({
                "product_id": product.ID,
                "product_name": product.Name,
                "similarity_score": best_score,
                "best_plan_id": best_plan.ID if best_plan else None,
                "best_plan_name": best_plan.Name if best_plan else None,
                "recommendation_reason": recommendation_reason,
                "is_recommended": best_score >= similarity_threshold
            })
        
        # Sort by similarity score (descending)
        product_recommendations.sort(key=lambda x: x["similarity_score"], reverse=True)
        
        return product_recommendations

