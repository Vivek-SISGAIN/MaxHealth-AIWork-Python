"""
Service for querying HealthInsurance products and plans from SQL Server database
"""
from collections import defaultdict
from sqlalchemy.orm import Session, selectinload
from sqlalchemy import or_
from typing import Optional, List, Dict, Any
from datetime import datetime
from app.models.product import (
    HealthInsuranceProduct,
    HealthInsurancePlan,
    HealthInsurancePlanNetwork,
    HealthInsurancePlanBenefit,
    HealthInsurancePlanCoverage,
    HealthInsurancePlanPrice,
    HealthInsuranceFormula,
    HealthInsuranceFormulaDetail
)


class ProductService:
    """Service for handling product and plan queries"""
    
    @staticmethod
    def get_all_products(
        db: Session,
        network_id: Optional[int] = None,
        include_archived: bool = False
    ) -> List[HealthInsuranceProduct]:
        """Get all products, optionally filtered by network"""
        query = db.query(HealthInsuranceProduct)
        if not include_archived:
            query = query.filter(HealthInsuranceProduct.IsArchived == False)
        if network_id:
            query = query.filter(HealthInsuranceProduct.HealthInsurancePlanNetworkID == network_id)
        return query.all()
    
    @staticmethod
    def get_product_by_id(db: Session, product_id: int) -> Optional[HealthInsuranceProduct]:
        """Get product by ID"""
        return db.query(HealthInsuranceProduct).filter(
            HealthInsuranceProduct.ID == product_id,
            HealthInsuranceProduct.IsArchived == False
        ).first()
    
    @staticmethod
    def get_product_by_folder_name(db: Session, folder_name: str) -> Optional[HealthInsuranceProduct]:
        """Get product by FolderName (case-insensitive)"""
        return db.query(HealthInsuranceProduct).filter(
            HealthInsuranceProduct.FolderName.ilike(folder_name),
            HealthInsuranceProduct.IsArchived == False
        ).first()
    
    @staticmethod
    def get_product_by_folder_name_and_network(db: Session, folder_name: str, network_id: int) -> Optional[HealthInsuranceProduct]:
        """Get product by FolderName and Network ID (case-insensitive folder name)"""
        return db.query(HealthInsuranceProduct).filter(
            HealthInsuranceProduct.FolderName.ilike(folder_name),
            HealthInsuranceProduct.HealthInsurancePlanNetworkID == network_id,
            HealthInsuranceProduct.IsArchived == False
        ).first()
    
    @staticmethod
    def get_all_plans(
        db: Session,
        product_id: Optional[int] = None,
        network_id: Optional[int] = None,
        include_archived: bool = False,
        load_relationships: bool = False
    ) -> List[HealthInsurancePlan]:
        """Get all plans, optionally filtered by product or network"""
        query = db.query(HealthInsurancePlan)

        if load_relationships:
            query = query.options(
                selectinload(HealthInsurancePlan.benefits),
                selectinload(HealthInsurancePlan.coverages),
                selectinload(HealthInsurancePlan.prices),
                selectinload(HealthInsurancePlan.product),
                selectinload(HealthInsurancePlan.network),
                selectinload(HealthInsurancePlan.formula).selectinload(HealthInsuranceFormula.details)
            )
        
        if not include_archived:
            query = query.filter(HealthInsurancePlan.IsArchived == False)
        
        if product_id:
            query = query.filter(HealthInsurancePlan.HealthInsuranceProductID == product_id)
        
        if network_id:
            query = query.filter(HealthInsurancePlan.HealthInsurancePlanNetworkID == network_id)
        
        # Filter by effective dates (only active plans)
        today = datetime.now()
        query = query.filter(
            HealthInsurancePlan.EffectiveFromDate <= today,
            or_(
                HealthInsurancePlan.EffectiveToDate.is_(None),
                HealthInsurancePlan.EffectiveToDate >= today
            )
        )
        
        return query.all()
    
    @staticmethod
    def get_plans_by_product_ids(
        db: Session,
        product_ids: List[int],
        network_id: Optional[int] = None,
        include_archived: bool = False,
        load_relationships: bool = True
    ) -> Dict[int, List[HealthInsurancePlan]]:
        """Get plans grouped by product IDs with optional relationship loading."""
        if not product_ids:
            return {}

        query = db.query(HealthInsurancePlan).filter(
            HealthInsurancePlan.HealthInsuranceProductID.in_(product_ids)
        )

        if not include_archived:
            query = query.filter(HealthInsurancePlan.IsArchived == False)

        if network_id:
            query = query.filter(HealthInsurancePlan.HealthInsurancePlanNetworkID == network_id)

        today = datetime.now()
        query = query.filter(
            HealthInsurancePlan.EffectiveFromDate <= today,
            or_(
                HealthInsurancePlan.EffectiveToDate.is_(None),
                HealthInsurancePlan.EffectiveToDate >= today
            )
        )
        
        # Eager load relationships to avoid N+1 queries
        if load_relationships:
            from sqlalchemy.orm import selectinload
            query = query.options(
                selectinload(HealthInsurancePlan.benefits),
                selectinload(HealthInsurancePlan.coverages),
                selectinload(HealthInsurancePlan.prices),
                selectinload(HealthInsurancePlan.product),
                selectinload(HealthInsurancePlan.network),
                selectinload(HealthInsurancePlan.formula).selectinload(HealthInsuranceFormula.details)
            )

        plans = query.all()

        grouped_plans: Dict[int, List[HealthInsurancePlan]] = defaultdict(list)
        for plan in plans:
            grouped_plans[plan.HealthInsuranceProductID].append(plan)

        return grouped_plans
    
    @staticmethod
    def get_plan_by_id(
        db: Session,
        plan_id: int,
        include_archived: bool = False
    ) -> Optional[HealthInsurancePlan]:
        """Get plan by ID"""
        query = db.query(HealthInsurancePlan).filter(
            HealthInsurancePlan.ID == plan_id
        )
        if not include_archived:
            query = query.filter(HealthInsurancePlan.IsArchived == False)
        return query.first()
    
    @staticmethod
    def get_plan_with_details(
        db: Session,
        plan_id: int,
        include_archived: bool = False
    ) -> Optional[Dict[str, Any]]:
        """Get complete plan information with all related data"""
        plan = ProductService.get_plan_by_id(db, plan_id, include_archived=include_archived)
        if not plan or (plan.IsArchived and not include_archived):
            return None
        
        # Get related data
        benefits = db.query(HealthInsurancePlanBenefit).filter(
            HealthInsurancePlanBenefit.HealthInsurancePlanID == plan_id,
            HealthInsurancePlanBenefit.IsArchived == False
        ).all()
        
        coverages = db.query(HealthInsurancePlanCoverage).filter(
            HealthInsurancePlanCoverage.HealthInsurancePlanID == plan_id,
            HealthInsurancePlanCoverage.IsArchived == False
        ).order_by(HealthInsurancePlanCoverage.Sequence).all()
        
        prices = db.query(HealthInsurancePlanPrice).filter(
            HealthInsurancePlanPrice.HealthInsurancePlanID == plan_id,
            HealthInsurancePlanPrice.IsArchived == False
        ).all()
        
        # Get product and network
        product = db.query(HealthInsuranceProduct).filter(
            HealthInsuranceProduct.ID == plan.HealthInsuranceProductID
        ).first() if plan.HealthInsuranceProductID else None
        
        network = db.query(HealthInsurancePlanNetwork).filter(
            HealthInsurancePlanNetwork.ID == plan.HealthInsurancePlanNetworkID
        ).first() if plan.HealthInsurancePlanNetworkID else None
        
        # Get formula if exists
        formula = None
        formula_details = []
        if plan.HealthInsuranceFormulaID:
            formula = db.query(HealthInsuranceFormula).filter(
                HealthInsuranceFormula.ID == plan.HealthInsuranceFormulaID,
                HealthInsuranceFormula.IsArchived == False
            ).first()
            
            if formula:
                formula_details = db.query(HealthInsuranceFormulaDetail).filter(
                    HealthInsuranceFormulaDetail.HealthInsuranceFormulaID == formula.ID,
                    HealthInsuranceFormulaDetail.IsArchived == False
                ).all()
        
        return {
            "plan": plan,
            "product": product,
            "network": network,
            "benefits": benefits,
            "coverages": coverages,
            "prices": prices,
            "formula": formula,
            "formula_details": formula_details
        }
    
    @staticmethod
    def get_plan_benefits(db: Session, plan_id: int) -> List[HealthInsurancePlanBenefit]:
        """Get all benefits for a plan"""
        return db.query(HealthInsurancePlanBenefit).filter(
            HealthInsurancePlanBenefit.HealthInsurancePlanID == plan_id,
            HealthInsurancePlanBenefit.IsArchived == False
        ).all()
    
    @staticmethod
    def get_plan_coverages(db: Session, plan_id: int) -> List[HealthInsurancePlanCoverage]:
        """Get all coverages for a plan"""
        return db.query(HealthInsurancePlanCoverage).filter(
            HealthInsurancePlanCoverage.HealthInsurancePlanID == plan_id,
            HealthInsurancePlanCoverage.IsArchived == False
        ).order_by(HealthInsurancePlanCoverage.Sequence).all()
    
    @staticmethod
    def get_plan_prices(
        db: Session,
        plan_id: int,
        age_group_id: Optional[int] = None,
        gender: Optional[int] = None
    ) -> List[HealthInsurancePlanPrice]:
        """Get prices for a plan, optionally filtered by age group and gender"""
        query = db.query(HealthInsurancePlanPrice).filter(
            HealthInsurancePlanPrice.HealthInsurancePlanID == plan_id,
            HealthInsurancePlanPrice.IsArchived == False
        )
        
        if age_group_id:
            query = query.filter(HealthInsurancePlanPrice.AgeGroupID == age_group_id)
        
        if gender is not None:
            query = query.filter(HealthInsurancePlanPrice.Gender == gender)
        
        return query.all()
    
    @staticmethod
    def get_all_networks(db: Session, include_archived: bool = False) -> List[HealthInsurancePlanNetwork]:
        """Get all networks"""
        query = db.query(HealthInsurancePlanNetwork)
        if not include_archived:
            query = query.filter(HealthInsurancePlanNetwork.IsArchived == False)
        return query.order_by(HealthInsurancePlanNetwork.Sequence).all()
    
    @staticmethod
    def get_network_by_name(db: Session, network_name: str) -> Optional[HealthInsurancePlanNetwork]:
        """Get network by name (case-insensitive)"""
        return db.query(HealthInsurancePlanNetwork).filter(
            HealthInsurancePlanNetwork.Name.ilike(f"%{network_name}%"),
            HealthInsurancePlanNetwork.IsArchived == False
        ).first()
    
    @staticmethod
    def get_network_id_by_name(db: Session, network_name: str) -> Optional[int]:
        """Get network ID by name (case-insensitive)"""
        network = ProductService.get_network_by_name(db, network_name)
        return network.ID if network else None
    
    @staticmethod
    def get_all_local_networks(db: Session, include_archived: bool = False) -> List[str]:
        """
        Get all distinct local network names (NetworkName) from HealthInsurancePlan table
        
        Args:
            db: Database session
            include_archived: Whether to include archived plans
            
        Returns:
            List of distinct local network names (e.g., ["Gold", "Silver", "CN", "GN", "Short Term", etc.])
        """
        query = db.query(HealthInsurancePlan.NetworkName).distinct()
        if not include_archived:
            query = query.filter(HealthInsurancePlan.IsArchived == False)
        
        # Filter out None/null values
        results = query.filter(HealthInsurancePlan.NetworkName.isnot(None)).all()
        
        # Extract network names and filter out empty strings
        local_networks = [result[0].strip() for result in results if result[0] and result[0].strip()]
        
        return sorted(set(local_networks))  # Remove duplicates and sort

    @staticmethod
    def search_plans(
        db: Session,
        search_term: Optional[str] = None,
        product_id: Optional[int] = None,
        network_id: Optional[int] = None,
        limit: int = 50,
        include_archived: bool = False
    ) -> List[HealthInsurancePlan]:
        """Search plans by name or description"""
        query = db.query(HealthInsurancePlan)

        if not include_archived:
            query = query.filter(HealthInsurancePlan.IsArchived == False)

        if search_term:
            search_pattern = f"%{search_term}%"
            query = query.filter(
                or_(
                    HealthInsurancePlan.Name.like(search_pattern),
                    HealthInsurancePlan.Description.like(search_pattern)
                )
            )

        if product_id:
            query = query.filter(HealthInsurancePlan.HealthInsuranceProductID == product_id)

        if network_id:
            query = query.filter(HealthInsurancePlan.HealthInsurancePlanNetworkID == network_id)

        today = datetime.now()
        query = query.filter(
            HealthInsurancePlan.EffectiveFromDate <= today,
            or_(
                HealthInsurancePlan.EffectiveToDate.is_(None),
                HealthInsurancePlan.EffectiveToDate >= today
            )
        )

        return query.limit(limit).all()

    @staticmethod
    def get_plans_by_product(db: Session, product_id: int, include_archived: bool = False) -> List[HealthInsurancePlan]:
        """Get all plans for a specific product"""
        return ProductService.get_all_plans(
            db,
            product_id=product_id,
            include_archived=include_archived
        )

    @staticmethod
    def get_plans_by_network(db: Session, network_id: int, include_archived: bool = False) -> List[HealthInsurancePlan]:
        """Get all plans for a specific network"""
        return ProductService.get_all_plans(
            db,
            network_id=network_id,
            include_archived=include_archived
        )

