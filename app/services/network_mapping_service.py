"""
Network Mapping Service
Maps external provider networks and local network tiers to MaxHealth networks and tiers
Based on Network Comparison PDF data
"""
from typing import Optional, Dict, Tuple, List
import re
import json
from pathlib import Path


class NetworkMappingService:
    """
    Service to map external provider networks to MaxHealth networks
    Based on the Network Comparison table
    """
    
    # Product mapping: {provider_name: target_product}
    # Maps external providers to MaxHealth products (Maxflex, Maxmed, Maxglobal, Maxwell)
    PRODUCT_MAPPING = {
        # MAXFLEX products
        "bupa": "Maxflex",
        "allianz": "Maxflex",
        "cigna flex": "Maxflex",
        
        # MAXMED products (HanseMerkur, ADNIC, Orient, Sukoon, Daman, and ALL other insurance)
        "hanse merkur": "Maxmed",
        "hansemerkur": "Maxmed",
        "adnic": "Maxmed",
        "orient": "Maxmed",
        "sukoon": "Maxmed",
        "daman": "Maxmed",
        "saico": "Maxmed",
        "dubaicare": "Maxmed",
        "nextcare": "Maxmed",
        "whealth": "Maxmed",
        "aafiya": "Maxmed",
        "aafiya tpa": "Maxmed",
        "fmc": "Maxmed",
        "sehteq": "Maxmed",
        "msh": "Maxmed",
        "oman insurance": "Maxmed",
        "axa": "Maxmed",
        "axa insurance": "Maxmed",
        "al buhaira": "Maxmed",
        "lifeline": "Maxmed",
        "rak insurance": "Maxmed",
        "rak insrance": "Maxmed",
        "al madallah": "Maxmed",
        "al khazna": "Maxmed",
        "metlife": "Maxmed",
        "new india": "Maxmed",
        "new india assurance": "Maxmed",
        "ngi": "Maxmed",
        "ngi healthnet": "Maxmed",
        "nlgi": "Maxmed",
        "nlgi inayah": "Maxmed",
        # All other insurance providers default to Maxmed
        
        # MAXGLOBAL products
        "cigna smarcare": "Maxglobal",
        "cigna smartcare": "Maxglobal",
        "april international": "Maxglobal",
        
        # MAXWELL products
        "individual": "Maxwell",
    }
    
    # Network mapping: {provider: {local_network: (maxhealth_network, maxhealth_tier)}}
    NETWORK_MAPPING = {
        # MaxHealth - Mednet networks (our own)
        "maxhealth-mednet": {
            "gold": ("MEDNET", "Gold"),
            "silver premium": ("MEDNET", "Silver Premium"),
            "silver classic": ("MEDNET", "Silver Classic"),
            "green": ("MEDNET", "Green"),
            "emerald": ("MEDNET", "Emerald"),
        },
        # MaxHealth - NAS networks (our own)
        "maxhealth-nas": {
            "cn": ("NAS", "CN"),
            "cn+": ("NAS", "CN+"),  # CN+ (Comprehensive Plus) is a separate tier
            "gn": ("NAS", "GN"),
            "gn+": ("NAS", "GN+"),  # GN+ (General Plus) is a separate tier
            "rn": ("NAS", "RN"),
            "srn": ("NAS", "SRN"),
            "super restricted": ("NAS", "SRN"),
            "super restricted network": ("NAS", "SRN"),
            # Explicit mappings for common NAS network names
            "nas general": ("NAS", "GN"),
            "nas general (gn)": ("NAS", "GN"),
            "nas general (gn) network": ("NAS", "GN"),
            "general": ("NAS", "GN"),  # General maps to GN for NAS
            "general plus": ("NAS", "GN+"),  # General Plus maps to GN+ (separate tier)
            "nas general plus": ("NAS", "GN+"),  # NAS General Plus maps to GN+
            "nas general plus (gn+)": ("NAS", "GN+"),
            "nas general plus (gn+) network": ("NAS", "GN+"),
            "nas comprehensive": ("NAS", "CN"),
            "nas comprehensive (cn)": ("NAS", "CN"),
            "nas comprehensive (cn) network": ("NAS", "CN"),
            "nas comprehensive plus": ("NAS", "CN+"),  # Comprehensive Plus maps to CN+ (separate tier)
            "comprehensive plus": ("NAS", "CN+"),  # Comprehensive Plus maps to CN+ (separate tier)
            "nas comprehensive plus (cn+)": ("NAS", "CN+"),
            "nas comprehensive plus (cn+) network": ("NAS", "CN+"),
            "nas restricted": ("NAS", "RN"),
            "nas restricted (rn)": ("NAS", "RN"),
            "nas restricted (rn) network": ("NAS", "RN"),
            "nas super restricted": ("NAS", "SRN"),
            "nas super restricted (srn)": ("NAS", "SRN"),
            "nas super restricted (srn) network": ("NAS", "SRN"),
        },
        # MaxHealth - Neuron networks (our own)
        "maxhealth-neuron": {
            "cn": ("NEURON", "CN"),
            "gn+": ("NEURON", "GN+"),
            "gn": ("NEURON", "GN"),
            "rn": ("NEURON", "RN"),
            "premium plus": ("NEURON", "CN"),  # Premium Plus maps to CN
            "premium": ("NEURON", "GN+"),  # Premium maps to GN+
            "enhanced": ("NEURON", "RN"),  # Enhanced maps to RN
        },
        
        # DubaiCare mappings
        "dubaicare": {
            "n1": ("NAS", "CN"),  # Tier 1 -> CN
            "exclusive n2": ("NAS", "GN"),  # Exclusive N2 -> GN
            "n2": ("NAS", "GN"),  # Tier 2 -> GN
            "n3": ("NAS", "RN"),  # Tier 3 -> RN
            "n4": ("NAS", "SRN"),  # Tier 4 -> SRN
        },
        
        # Nextcare mappings
        "nextcare": {
            "gn+": ("NAS", "CN"),  # GN+ -> CN
            "gn": ("NAS", "GN"),  # GN -> GN
            "rne": ("NAS", "RN"),  # RNE -> RN
            "rn": ("NAS", "RN"),  # RN -> RN
            "rn2": ("NAS", "RN"),  # RN2 -> RN
            "rn3": ("NAS", "SRN"),  # RN3 -> SRN
        },
        
        # Mednet (Other) - same as MaxHealth-Mednet
        "mednet": {
            "gold": ("MEDNET", "Gold"),
            "silver premium": ("MEDNET", "Silver Premium"),
            "silver classic": ("MEDNET", "Silver Classic"),
            "green": ("MEDNET", "Green"),
            "emerald": ("MEDNET", "Emerald"),
        },
        
        # NAS (Other) - same as MaxHealth-NAS
        "nas": {
            "cn": ("NAS", "CN"),
            "gn": ("NAS", "GN"),
            "rn": ("NAS", "RN"),
            "srn": ("NAS", "SRN"),
            "super restricted": ("NAS", "SRN"),
            "super restricted network": ("NAS", "SRN"),
        },
        
        # Neuron (Other) - same as MaxHealth-Neuron
        "neuron": {
            "cn": ("NEURON", "CN"),
            "gn+": ("NEURON", "GN+"),
            "gn": ("NEURON", "GN"),
            "rn": ("NEURON", "RN"),
            "rn1": ("NEURON", "RN"),
        },
        
        # Whealth mappings (Tier-1: Diamond, Tier-2: Ruby, Tier-3: Pearl)
        "whealth": {
            "diamond": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "ruby": ("MEDNET", "Silver Premium"),  # Tier-2 -> Silver Premium
            "pearl": ("MEDNET", "Silver Classic"),  # Tier-3 -> Silver Classic
        },
        
        # Aafiya TPA mappings (Tier-1: Elite/Diamond, Tier-2: Gold, Tier-4: Edge/APN/APN Essential 2)
        "aafiya": {
            "elite": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "diamond": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "gold": ("MEDNET", "Silver Premium"),  # Tier-2 -> Silver Premium
            "edge": ("MEDNET", "Green"),  # Tier-4 -> Green
            "apn": ("MEDNET", "Green"),  # Tier-4 -> Green
            "apn essential 2": ("MEDNET", "Green"),  # Tier-4 -> Green
        },
        
        # FMC mappings (Tier-1: Farid GN1, Tier-2: Farid GN2, Tier-3: Farid GN3, Tier-4: Farid GN4/Standard)
        "fmc": {
            "farid gn1": ("NAS", "CN"),  # Tier-1 -> CN
            "farid gn2": ("NAS", "GN"),  # Tier-2 -> GN
            "farid gn3": ("NAS", "RN"),  # Tier-3 -> RN
            "farid gn4": ("NAS", "RN"),  # Tier-4 -> RN
            "standard": ("NAS", "RN"),  # Tier-4 -> RN
        },
        
        # Sehteq mappings (Tier-3: RN2/RN3/Basic, Tier-4: RN3/Basic)
        "sehteq": {
            "rn2": ("NAS", "RN"),  # Tier-3 -> RN
            "rn3": ("NAS", "SRN"),  # Tier-3/Tier-4 -> SRN
            "basic": ("NAS", "SRN"),  # Tier-3/Tier-4 -> SRN
        },
        
        # MSH mappings (Tier-1: Platinum/Comprehensive, Tier-2: Premium/Enhanced, Tier-3: Regular, Tier-4: Essential)
        "msh": {
            "platinum": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "comprehensive": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "premium": ("MEDNET", "Silver Premium"),  # Tier-2 -> Silver Premium
            "enhanced": ("MEDNET", "Silver Premium"),  # Tier-2 -> Silver Premium
            "regular": ("MEDNET", "Silver Classic"),  # Tier-3 -> Silver Classic
            "essential": ("MEDNET", "Green"),  # Tier-4 -> Green
        },
        
        # Oman Insurance mappings (Tier-1: Premium/Comprehensive Plus, Tier-2: Edge, Tier-3: Standard/Signature, Tier-4: Basic, Tier-5: Advance)
        "oman insurance": {
            "premium": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "comprehensive plus": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "edge": ("MEDNET", "Silver Premium"),  # Tier-2 -> Silver Premium
            "standard": ("MEDNET", "Silver Classic"),  # Tier-3 -> Silver Classic
            "signature": ("MEDNET", "Silver Classic"),  # Tier-3 -> Silver Classic
            "basic": ("MEDNET", "Green"),  # Tier-4 -> Green
            "advance": ("MEDNET", "Emerald"),  # Tier-5 -> Emerald
        },
        
        # Sukoon mappings (same as Oman Insurance - Tier-1: Premium/Comprehensive Plus, Tier-2: Edge, Tier-3: Standard/Signature, Tier-4: Basic, Tier-5: Advance)
        "sukoon": {
            "premium": ("NEURON", "CN"),  # Tier-1 -> Gold
            "comprehensive plus": ("NEURON", "CN"),  # Tier-1 -> Gold
            "edge": ("NEURON", "GN+"),  # Tier-2 -> Silver Premium
            "standard": ("NEURON", "CN"),  # Tier-3 -> Silver Classic
            "signature": ("NEURON", "CN"), 
            "standard network": ("NEURON", "CN"), # Tier-3 -> Silver Classic
            "signature network": ("NEURON", "GN"),  # Tier-3 -> Silver Classic (Signature Network)
            "basic": ("NEURON", "GN"),  # Tier-4 -> Green
            "advance": ("NEURON", "RN"),  # Tier-5 -> Emerald
        },
        
        # AXA Insurance mappings (Tier-1: Star Plus/AXA 1/Star/AXA 2, Tier-2: Star/AXA 3/AXA 4, Tier-3: Diamond/AXA 5, Tier-4: Pearl/AXA 6)
        "axa": {
            "star plus": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "axa 1": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "star": ("MEDNET", "Silver Premium"),  # Tier-1/Tier-2 -> Silver Premium (Star appears in both)
            "axa 2": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "axa 3": ("MEDNET", "Silver Classic"),  # Tier-3 -> Silver Classic (per JSON mapping)
            "axa 4": ("MEDNET", "Silver Classic"),  # Tier-2 -> Silver Premium
            "diamond": ("MEDNET","Green"),  # Tier-3 -> Silver Classic
            "axa 5": ("MEDNET", "Green"),  # Tier-3 -> Silver Classic
            "pearl": ("MEDNET", "Emerald"),  # Tier-4 -> Green
            "axa 6": ("MEDNET", "Emerald"),  # Tier-4 -> Green
        },
        
        # GIG Gulf mappings (uses AXA network tiers - same as AXA Insurance)
        "gig": {
             "star plus": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "axa 1": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "star": ("MEDNET", "Silver Premium"),  # Tier-1/Tier-2 -> Silver Premium (Star appears in both)
            "axa 2": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "axa 3": ("MEDNET", "Silver Classic"),  # Tier-3 -> Silver Classic (per JSON mapping)
            "axa 4": ("MEDNET", "Silver Classic"),  # Tier-2 -> Silver Premium
            "diamond": ("MEDNET","Green"),  # Tier-3 -> Silver Classic
            "axa 5": ("MEDNET", "Green"),  # Tier-3 -> Silver Classic
            "pearl": ("MEDNET", "Emerald"),  # Tier-4 -> Green
            "axa 6": ("MEDNET", "Emerald"),  # Tier-4 -> Green
        },
        "gig gulf": {
             "star plus": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "axa 1": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "star": ("MEDNET", "Silver Premium"),  # Tier-1/Tier-2 -> Silver Premium (Star appears in both)
            "axa 2": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "axa 3": ("MEDNET", "Silver Classic"),  # Tier-3 -> Silver Classic (per JSON mapping)
            "axa 4": ("MEDNET", "Silver Classic"),  # Tier-2 -> Silver Premium
            "diamond": ("MEDNET","Green"),  # Tier-3 -> Silver Classic
            "axa 5": ("MEDNET", "Green"),  # Tier-3 -> Silver Classic
            "pearl": ("MEDNET", "Emerald"),  # Tier-4 -> Green
            "axa 6": ("MEDNET", "Emerald"),  # Tier-4 -> Green
        },
        
        # Daman (Old Network) mappings
        "daman": {
            "exclusive 1": ("MEDNET", "Gold"),
            "al aman 3": ("MEDNET", "Gold"),
            "comprehensive 2": ("MEDNET", "Gold"),
            "comprehensive 3": ("MEDNET", "Gold"),
            "standard 2": ("MEDNET", "Gold"),
            "comprehensive 5": ("MEDNET", "Silver Premium"),
            "essential 5": ("MEDNET", "Silver Premium"),
            "essential 6": ("MEDNET", "Green"),
            "essential 8": ("MEDNET", "Green"),
            "al aseel 5": ("MEDNET", "Emerald"),
        },
        
        # Daman (New Network) mappings
        "daman new": {
            "royal": ("MEDNET", "Gold"),
            "supreme": ("MEDNET", "Gold"),
            "grand": ("MEDNET", "Gold"),
            "key": ("MEDNET", "Silver Premium"),
            "advanced": ("MEDNET", "Silver Classic"),
            "primary": ("MEDNET", "Green"),
        },
        
        # Al Buhaira mappings
        "al buhaira": {
            "comprehensive+": ("MEDNET", "Gold"),
            "comprehensive": ("MEDNET", "Silver Premium"),
            "standard": ("MEDNET", "Silver Classic"),
            "limited": ("MEDNET", "Green"),
            "restricted": ("MEDNET", "Emerald"),
        },
        
        # Lifeline mappings (no specific tiers in image, but handle provider)
        "lifeline": {
            # No specific mappings - will default to claim handler tier 1
        },
        
        # ADNIC mappings
        "adnic": {
            "amber": ("MEDNET", "Gold"),
            "gold": ("MEDNET", "Silver Premium"),
            "silver": ("MEDNET", "Silver Classic"),
            "bronze": ("MEDNET", "Green"),
            "blue": ("MEDNET", "Emerald"),
        },
        
        # RAK Insurance mappings (Tier-1: Comprehensive/General, Tier-2: Standard, Tier-3: Basic)
        "rak insurance": {
            "comprehensive": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "general": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "standard": ("MEDNET", "Silver Premium"),  # Tier-2 -> Silver Premium
            "basic": ("MEDNET", "Silver Classic"),  # Tier-3 -> Silver Classic
        },
        "rak insrance": {  # Handle typo in sheet
            "comprehensive": ("MEDNET", "Gold"),
            "general": ("MEDNET", "Gold"),
            "standard": ("MEDNET", "Silver Premium"),
            "basic": ("MEDNET", "Silver Classic"),
        },
        
        # Al Madallah mappings
        "al madallah": {
            "gn+": ("NAS", "CN"),
            "gn": ("NAS", "GN"),
            "rn": ("NAS", "RN"),
            "rn2": ("NAS", "RN"),
            "rn3": ("NAS", "SRN"),
        },
        
        # Al Khazna mappings
        "al khazna": {
            "premium+": ("MEDNET", "Gold"),
            "premium": ("MEDNET", "Gold"),
            "general": ("MEDNET", "Silver Premium"),
            "basic plus": ("MEDNET", "Silver Classic"),
            "basic": ("MEDNET", "Green"),
        },
        
        # Metlife / Care+ by MetLife mappings
        # TOB Plan Summary "Network" values (e.g. Pearl, Ruby) map onto MedNet tiers.
        "metlife": {
            "executive": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "standard": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "limited": ("MEDNET", "Silver Premium"),  # Tier-2 -> Silver Premium
            "restricted": ("MEDNET", "Silver Classic"),  # Tier-3 -> Silver Classic
            "pearl": ("MEDNET", "Emerald"),  # Care+ Network: Pearl
            "ruby": ("MEDNET", "Silver Premium"),  # Care+ Network: Ruby
            "diamond": ("MEDNET", "Gold"),  # Care+ Network: Diamond
            "silver premium": ("MEDNET", "Silver Premium"),
            "silver classic": ("MEDNET", "Silver Classic"),
            "gold": ("MEDNET", "Gold"),
        },
        
        # SAICO mappings (Tier-1: Gold, Tier-2: Amber+/Amber, Tier-3: Bronze, Tier-4: Emerald, Tier-5: Jade)
        "saico": {
            "gold": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "amber+": ("MEDNET", "Silver Premium"),  # Tier-2 -> Silver Premium
            "amber": ("MEDNET", "Silver Premium"),  # Tier-2 -> Silver Premium
            "bronze": ("MEDNET", "Silver Classic"),  # Tier-3 -> Silver Classic
            "emerald": ("MEDNET", "Green"),  # Tier-4 -> Green
            "jade": ("MEDNET", "Emerald"),  # Tier-5 -> Emerald
        },
        
        # New India Assurance mappings
        "new india": {
            "platinum": ("MEDNET", "Gold"),
        },
        
        # NGI Healthnet mappings (Tier-1: HN Exclusive/HN Premier, Tier-2: HN Advantage, Tier-4: HN Standard Plus, Tier-5: HN Standard)
        "ngi": {
            "hn exclusive": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "hn premier": ("MEDNET", "Gold"),  # Tier-1 -> Gold
            "hn advantage": ("MEDNET", "Silver Premium"),  # Tier-2 -> Silver Premium
            "hn standard plus": ("MEDNET", "Green"),  # Tier-4 -> Green
            "hn standard": ("MEDNET", "Emerald"),  # Tier-5 -> Emerald
        },
        "ngi healthnet": {
            "hn exclusive": ("MEDNET", "Gold"),
            "hn premier": ("MEDNET", "Gold"),
            "hn advantage": ("MEDNET", "Silver Premium"),
            "hn standard plus": ("MEDNET", "Green"),
            "hn standard": ("MEDNET", "Emerald"),
        },
        
        # NLGI Inayah mappings
        "nlgi": {
            "platinum": ("MEDNET", "Gold"),
            "diamond": ("MEDNET", "Gold"),
            "gold": ("MEDNET", "Silver Premium"),
            "silver": ("MEDNET", "Silver Classic"),
            "bronze": ("MEDNET", "Green"),
        },
        
        # Cigna Smarcare mappings (Maxglobal)
        "cigna": {
            "smartcare 1": ("NEURON", "CN"),  # SmartCare 1 -> CN
            "smartcare 2": ("NEURON", "GN+"),  # SmartCare 2 -> GN+
            "smartcare 3": ("NEURON", "RN"),  # SmartCare 3 -> RN
        },
        "cigna smarcare": {
            "smartcare 1": ("NEURON", "CN"),
            "smartcare 2": ("NEURON", "GN+"),
            "smartcare 3": ("NEURON", "RN"),
        },
        
        # April International mappings (Maxglobal) - need to add if tiers are known
        "april international": {
            # Add mappings when tier information is available
        },
    }
    
    def __init__(self):
        """Initialize network mapping service"""
        self.tier_mapping = self._load_tier_mapping()
    
    def _load_tier_mapping(self) -> Dict:
        """Load tier mapping from JSON file"""
        current_file = Path(__file__)
        config_path = current_file.parent.parent / "config" / "network_mapping.json"
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except FileNotFoundError:
            return {}
        except json.JSONDecodeError:
            return {}
    
    def _get_tier_from_keyword(self, keyword: str) -> Optional[int]:
        """Get tier number from keyword using network_keywords_to_tier mapping"""
        network_keywords = self.tier_mapping.get("network_keywords_to_tier", {})
        keyword_lower = keyword.lower().strip()
        
        # Try exact match first
        if keyword_lower in network_keywords:
            return network_keywords[keyword_lower]
        
        # Try partial match - check longer/more specific keywords first to avoid false matches
        # Sort by length descending so "super restricted" is checked before "restricted"
        sorted_mappings = sorted(network_keywords.items(), key=lambda x: len(x[0]), reverse=True)
        for mapping_key, tier_num in sorted_mappings:
            if keyword_lower in mapping_key or mapping_key in keyword_lower:
                return tier_num
        
        return None
    
    def _get_tier_name_for_network(self, network_name: str, tier_number: int) -> Optional[str]:
        """Get tier name for a network and tier number"""
        tiers_maxhealth = self.tier_mapping.get("tiers_maxhealth", {})
        network_tiers = tiers_maxhealth.get(network_name)
        
        if not network_tiers:
            return None
        
        tier_name = network_tiers.get(str(tier_number))
        
        # If tier is "-" (empty/not applicable), map to Tier 1 (first tier)
        if tier_name == "-":
            # Map to Tier 1 for NAS, NEURON, or MEDNET
            tier_1_name = network_tiers.get("1")
            if tier_1_name and tier_1_name != "-":
                return tier_1_name
            return None
        
        return tier_name
    
    def get_product_for_provider(self, provider_name: str) -> Optional[str]:
        """
        Get MaxHealth product (Maxflex, Maxmed, Maxglobal, Maxwell) for a provider
        
        Args:
            provider_name: Provider name (e.g., "SAICO", "Bupa", "Cigna Smarcare")
            
        Returns:
            Product name (Maxflex, Maxmed, Maxglobal, Maxwell) or None if not found
            Defaults to "Maxmed" for all other insurance providers
        """
        if not provider_name:
            return None
        
        provider_normalized = self.normalize_provider_name(provider_name)
        
        # Try exact match first
        if provider_normalized in self.PRODUCT_MAPPING:
            return self.PRODUCT_MAPPING[provider_normalized]
        
        # Try partial match (provider name contains or is contained in mapping key)
        # Check for specific matches first (longer keys first to avoid false matches)
        sorted_keys = sorted(self.PRODUCT_MAPPING.keys(), key=len, reverse=True)
        for mapping_key in sorted_keys:
            if provider_normalized in mapping_key or mapping_key in provider_normalized:
                return self.PRODUCT_MAPPING[mapping_key]
        
        # Default: All other insurance providers map to Maxmed
        # (unless it's clearly Individual which maps to Maxwell)
        if provider_normalized == "individual":
            return "Maxwell"
        
        return "Maxmed"  # Default for all other insurance providers
    
    def normalize_provider_name(self, provider_name: str) -> str:
        """
        Normalize provider name for matching
        
        Args:
            provider_name: Provider name from TOB
            
        Returns:
            Normalized provider name
        """
        if not provider_name:
            return ""
        
        # Convert to lowercase and remove extra spaces
        normalized = provider_name.lower().strip()
        
        # Remove common suffixes/prefixes
        normalized = re.sub(r'\s*\(.*?\)', '', normalized)  # Remove parentheses content
        normalized = re.sub(r'\s+', ' ', normalized)  # Normalize spaces
        
        return normalized
    
    def normalize_local_network(self, local_network: str, provider_name: Optional[str] = None) -> str:
        """
        Normalize local network name for matching
        
        Args:
            local_network: Local network tier name (e.g., "N1", "Gold", "CN")
            provider_name: Optional provider name to apply provider-specific normalizations
            
        Returns:
            Normalized local network name
        """
        if not local_network:
            return ""
        
        # GIG-specific normalization: "A.3" -> "AXA 3", "A.4" -> "AXA 4", etc.
        # In GIG TOBs, "A" stands for "AXA" in local network names
        provider_normalized = self.normalize_provider_name(provider_name) if provider_name else ""
        is_gig = provider_normalized in ["gig", "gig gulf", "gig gulf insurance"]
        
        if is_gig:
            # Match patterns like "A.3", "A.4", "A.1", "A.2", "A.5", "A.6"
            # Also handle variations like "A3", "A 3", "A-3"
            normalized_temp = local_network.strip()
            # Pattern: A followed by optional separator (., space, dash) and a number
            pattern = r'^A[.\s\-]?(\d+)$'
            match = re.match(pattern, normalized_temp, re.IGNORECASE)
            if match:
                number = match.group(1)
                local_network = f"AXA {number}"
                print(f"DEBUG: [Network Mapping] GIG local network '{normalized_temp}' normalized to '{local_network}'")
        
        # Convert to lowercase and normalize separators/spacing
        normalized = local_network.lower().strip()
        # Normalize hyphens/underscores to spaces so "super-restricted" matches "super restricted"
        normalized = normalized.replace("-", " ").replace("_", " ")
        
        # Remove common prefixes/suffixes
        normalized = re.sub(r'^\s*(tier|level|network|plan)\s*', '', normalized, flags=re.IGNORECASE)
        normalized = re.sub(r'\s+', ' ', normalized)
        
        return normalized
    
    def map_network(
        self, 
        provider_name: str, 
        local_network: Optional[str] = None,
        claim_administrator: Optional[str] = None
    ) -> Optional[Tuple[str, str]]:
        """
        Map external provider network to MaxHealth network
        
        Args:
            provider_name: Provider name from TOB (e.g., "DubaiCare", "Nextcare")
            local_network: Local network tier name (e.g., "N1", "Gold", "CN")
            claim_administrator: Claim administrator name (e.g., "NAS", "NEURON", "MEDNET")
            
        Returns:
            Tuple of (maxhealth_network, maxhealth_tier) or None if not found
            Example: ("NAS", "CN") or ("MEDNET", "Gold")
        """
        # If claim administrator is provided and is one of our networks, prioritize it
        if claim_administrator:
            claim_admin_normalized = self.normalize_provider_name(claim_administrator)
            if claim_admin_normalized in ["nas", "neuron", "mednet"]:
                # Use claim administrator as the target network
                target_network = claim_admin_normalized.upper()
                
                # If no local_network provided, return highest tier of claim administrator's network
                if not local_network:
                    if target_network == "NAS":
                        return ("NAS", "CN")  # Highest tier
                    elif target_network == "NEURON":
                        return ("NEURON", "CN")  # Highest tier
                    elif target_network == "MEDNET":
                        return ("MEDNET", "Gold")  # Highest tier
                
                # Try to map local_network to tier within that network
                if local_network:
                    local_net_normalized = self.normalize_local_network(local_network, provider_name)
                    
                    # Special handling: If claim administrator is MEDNET and local network contains MEDNET tier names directly
                    if target_network == "MEDNET":
                        mednet_tier_names = ["gold", "silver premium", "silver classic", "green", "emerald"]
                        for tier_name in mednet_tier_names:
                            if tier_name in local_net_normalized:
                                # Capitalize first letter of each word for tier name
                                tier_name_capitalized = " ".join(word.capitalize() for word in tier_name.split())
                                return (target_network, tier_name_capitalized)
                    
                    # Special handling: "comprehensive" maps to CN for NAS and NEURON
                    if target_network in ["NEURON", "NAS"] and "comprehensive" in local_net_normalized:
                        return (target_network, "CN")
                    
                    # Special handling: If claim administrator is NEURON or NAS, try keyword mapping first
                    # This ensures we use the tier number directly for the claim handler's network
                    if target_network in ["NEURON", "NAS"]:
                        tier_number = self._get_tier_from_keyword(local_net_normalized)
                        if tier_number:
                            claim_handler_map = self.tier_mapping.get("claim_handler_map", {})
                            maxhealth_network = claim_handler_map.get(target_network)
                            if maxhealth_network:
                                tier_name = self._get_tier_name_for_network(maxhealth_network, tier_number)
                                if tier_name:
                                    return (target_network, tier_name)
                    
                    # Check if provider has mapping for this local network
                    provider_normalized = self.normalize_provider_name(provider_name)
                    mapped_tier = None
                    mapped_network = None
                    
                    if provider_normalized in self.NETWORK_MAPPING:
                        provider_mapping = self.NETWORK_MAPPING[provider_normalized]
                        
                        # Find matching local network
                        for mapped_local, (mapped_net, tier) in provider_mapping.items():
                            if mapped_local == local_net_normalized:
                                # If mapped network matches claim administrator, use it
                                if mapped_net == target_network:
                                    return (mapped_net, tier)
                                # Store the tier for cross-network mapping
                                mapped_tier = tier
                                mapped_network = mapped_net
                                break
                        
                        # If no exact match, try fuzzy matching
                        if not mapped_tier:
                            for mapped_local, (mapped_net, tier) in provider_mapping.items():
                                if local_net_normalized in mapped_local or mapped_local in local_net_normalized:
                                    if mapped_net == target_network:
                                        return (mapped_net, tier)
                                    mapped_tier = tier
                                    mapped_network = mapped_net
                                    break
                    
                    # FALLBACK: If provider mapping not found or no match, search ALL provider mappings by local network name
                    # This handles cases like GIG GULF with "AXA 3" - search for "axa 3" in all provider mappings
                    if not mapped_tier and local_network:
                        print(f"DEBUG: [Network Mapping] Provider '{provider_name}' mapping not found or no match for '{local_network}'. Searching all provider mappings by local network name...")
                        for provider_key, provider_mapping in self.NETWORK_MAPPING.items():
                            # Try exact match
                            if local_net_normalized in provider_mapping:
                                mapped_net, tier = provider_mapping[local_net_normalized]
                                print(f"DEBUG: [Network Mapping] Found '{local_network}' in '{provider_key}' provider mapping: {mapped_net} -> {tier}")
                                mapped_tier = tier
                                mapped_network = mapped_net
                                break
                            # Try fuzzy match
                            for mapped_local, (mapped_net, tier) in provider_mapping.items():
                                if local_net_normalized in mapped_local or mapped_local in local_net_normalized:
                                    print(f"DEBUG: [Network Mapping] Found '{local_network}' (fuzzy match '{mapped_local}') in '{provider_key}' provider mapping: {mapped_net} -> {tier}")
                                    mapped_tier = tier
                                    mapped_network = mapped_net
                                    break
                            if mapped_tier:
                                break
                        
                        # If we found a tier but network doesn't match claim administrator,
                        # map to equivalent tier in claim administrator's network
                        if mapped_tier and mapped_network and mapped_network != target_network:
                            # Cross-network tier mapping: same tier name in different networks
                            # CN in NAS = CN in Neuron = Gold in Mednet (Tier 1)
                            # GN in NAS = GN+ in Neuron = Silver Premium in Mednet (Tier 2)
                            # RN in NAS = RN in Neuron = Silver Classic/Green in Mednet (Tier 3)
                            
                            tier_mapping = {
                                "CN": {"NAS": "CN", "NEURON": "CN", "MEDNET": "Gold"},
                                "GN": {"NAS": "GN", "NEURON": "GN+", "MEDNET": "Silver Premium"},
                                "GN+": {"NAS": "GN", "NEURON": "GN+", "MEDNET": "Silver Premium"},
                                "RN": {"NAS": "RN", "NEURON": "RN", "MEDNET": "Silver Classic"},
                                "SRN": {"NAS": "SRN", "NEURON": "RN", "MEDNET": "Green"},
                                "Gold": {"NAS": "CN", "NEURON": "CN", "MEDNET": "Gold"},
                                "Silver Premium": {"NAS": "GN", "NEURON": "GN+", "MEDNET": "Silver Premium"},
                                "Silver Classic": {"NAS": "RN", "NEURON": "RN", "MEDNET": "Silver Classic"},
                                "Green": {"NAS": "RN", "NEURON": "RN", "MEDNET": "Green"},
                                "Emerald": {"NAS": "SRN", "NEURON": "RN", "MEDNET": "Emerald"},
                            }
                            
                            # Map tier to equivalent tier in target network
                            if mapped_tier in tier_mapping:
                                equivalent_tier = tier_mapping[mapped_tier].get(target_network)
                                if equivalent_tier:
                                    print(f"DEBUG: [Network Mapping] Mapped '{local_network}' from '{mapped_network}' {mapped_tier} to {target_network} {equivalent_tier}")
                                    return (target_network, equivalent_tier)
                            
                            # Fallback: use the tier name directly if it exists in target network
                            # Check if tier exists in target network's mapping
                            target_network_lower = target_network.lower()
                            if target_network_lower in ["maxhealth-nas", "nas"]:
                                nas_tiers = ["CN", "GN", "RN", "SRN"]
                                if mapped_tier in nas_tiers:
                                    return (target_network, mapped_tier)
                            elif target_network_lower in ["maxhealth-neuron", "neuron"]:
                                neuron_tiers = ["CN", "GN+", "GN", "RN"]
                                if mapped_tier == "CN":
                                    return (target_network, "CN")
                                elif mapped_tier in ["GN", "GN+"]:
                                    return (target_network, "GN+")
                                elif mapped_tier in ["RN", "SRN"]:
                                    return (target_network, "RN")
                            elif target_network_lower in ["maxhealth-mednet", "mednet"]:
                                mednet_tiers = ["Gold", "Silver Premium", "Silver Classic", "Green", "Emerald"]
                                if mapped_tier == "CN":
                                    return (target_network, "Gold")
                                elif mapped_tier in ["GN", "GN+"]:
                                    return (target_network, "Silver Premium")
                                elif mapped_tier == "RN":
                                    return (target_network, "Silver Classic")
                                elif mapped_tier == "SRN":
                                    return (target_network, "Green")
                    
                    # If local_network was provided but no match found, default to claim administrator's tier 1
                    if local_network:
                        if target_network == "NAS":
                            return ("NAS", "CN")
                        elif target_network == "NEURON":
                            return ("NEURON", "CN")
                        elif target_network == "MEDNET":
                            return ("MEDNET", "Gold")
        
        # Standard mapping based on provider and local network
        provider_normalized = self.normalize_provider_name(provider_name)
        
        # Helper function to get default tier 1 for claim administrator
        def get_default_tier_for_claim_admin(claim_admin: Optional[str]) -> Tuple[str, str]:
            """Get default tier 1 for claim administrator"""
            if claim_admin:
                claim_admin_normalized = self.normalize_provider_name(claim_admin)
                if claim_admin_normalized == "nas":
                    return ("NAS", "CN")
                elif claim_admin_normalized == "neuron":
                    return ("NEURON", "CN")
                elif claim_admin_normalized == "mednet":
                    return ("MEDNET", "Gold")
            # Default to MEDNET Gold if no claim administrator
            return ("MEDNET", "Gold")
        
        if provider_normalized not in self.NETWORK_MAPPING:
            # Provider not found in mapping - search all provider mappings for local network
            if not local_network:
                return get_default_tier_for_claim_admin(claim_administrator)
            
            if local_network and claim_administrator:
                local_net_normalized = self.normalize_local_network(local_network, provider_name)
                claim_admin_normalized = self.normalize_provider_name(claim_administrator)
                target_network = claim_admin_normalized.upper() if claim_admin_normalized in ["nas", "neuron", "mednet"] else None
                
                # First, try direct tier name matching
                if claim_admin_normalized == "mednet":
                    mednet_tier_names = ["gold", "silver premium", "silver classic", "green", "emerald"]
                    for tier_name in mednet_tier_names:
                        if tier_name in local_net_normalized:
                            tier_name_capitalized = " ".join(word.capitalize() for word in tier_name.split())
                            return ("MEDNET", tier_name_capitalized)
                elif claim_admin_normalized == "nas":
                    # Check more specific tiers first to avoid false matches
                    # CN+ and SRN should be checked before CN and RN respectively
                    # GN+ should be checked before GN
                    nas_tier_names = ["cn+", "srn", "gn+", "cn", "gn", "rn"]
                    for tier_name in nas_tier_names:
                        if tier_name in local_net_normalized:
                            # Return tier names as-is (CN+ and GN+ are separate tiers)
                            return ("NAS", tier_name.upper())
                elif claim_admin_normalized == "neuron":
                    neuron_tier_names = ["cn", "gn+", "gn", "rn"]
                    for tier_name in neuron_tier_names:
                        if tier_name in local_net_normalized:
                            return ("NEURON", tier_name.upper())
                
                # Search all provider mappings for this local network (since provider not found)
                mapped_tier = None
                for provider_key, provider_mapping in self.NETWORK_MAPPING.items():
                    # Try exact match
                    if local_net_normalized in provider_mapping:
                        mapped_network, tier = provider_mapping[local_net_normalized]
                        if mapped_network == target_network:
                            return (target_network, tier)
                        mapped_tier = tier
                        break
                    # Try fuzzy match
                    for mapped_local, (mapped_network, tier) in provider_mapping.items():
                        if local_net_normalized in mapped_local or mapped_local in local_net_normalized:
                            if mapped_network == target_network:
                                return (target_network, tier)
                            mapped_tier = tier
                            break
                    if mapped_tier:
                        break
                
                # If found a tier from any provider, do cross-network mapping
                if mapped_tier and target_network:
                    tier_mapping = {
                        "CN": {"NAS": "CN", "NEURON": "CN", "MEDNET": "Gold"},
                        "GN": {"NAS": "GN", "NEURON": "GN+", "MEDNET": "Silver Premium"},
                        "GN+": {"NAS": "GN", "NEURON": "GN+", "MEDNET": "Silver Premium"},
                        "RN": {"NAS": "RN", "NEURON": "RN", "MEDNET": "Silver Classic"},
                        "SRN": {"NAS": "SRN", "NEURON": "RN", "MEDNET": "Green"},
                        "Gold": {"NAS": "CN", "NEURON": "CN", "MEDNET": "Gold"},
                        "Silver Premium": {"NAS": "GN", "NEURON": "GN+", "MEDNET": "Silver Premium"},
                        "Silver Classic": {"NAS": "RN", "NEURON": "RN", "MEDNET": "Silver Classic"},
                        "Green": {"NAS": "RN", "NEURON": "RN", "MEDNET": "Green"},
                        "Emerald": {"NAS": "SRN", "NEURON": "RN", "MEDNET": "Emerald"},
                    }
                    if mapped_tier in tier_mapping:
                        equivalent_tier = tier_mapping[mapped_tier].get(target_network)
                        if equivalent_tier:
                            return (target_network, equivalent_tier)
                
                # If no match found, try keyword mapping
                tier_number = self._get_tier_from_keyword(local_net_normalized)
                if tier_number:
                    claim_handler_map = self.tier_mapping.get("claim_handler_map", {})
                    maxhealth_network = claim_handler_map.get(claim_administrator.upper())
                    if maxhealth_network:
                        tier_name = self._get_tier_name_for_network(maxhealth_network, tier_number)
                        if tier_name:
                            if claim_admin_normalized == "mednet":
                                return ("MEDNET", tier_name)
                            elif claim_admin_normalized == "nas":
                                return ("NAS", tier_name)
                            elif claim_admin_normalized == "neuron":
                                return ("NEURON", tier_name)
            
            return None
        
        provider_mapping = self.NETWORK_MAPPING[provider_normalized]
        
        if not local_network:
            # If no local network specified, default to claim administrator's tier 1
            return get_default_tier_for_claim_admin(claim_administrator)
        
        local_net_normalized = self.normalize_local_network(local_network, provider_name)
        
        # Try exact match first
        if local_net_normalized in provider_mapping:
            return provider_mapping[local_net_normalized]
        
        # Try fuzzy matching
        for mapped_local, mapped_result in provider_mapping.items():
            if local_net_normalized in mapped_local or mapped_local in local_net_normalized:
                return mapped_result
        
        # FALLBACK: For Sukoon, if no match found, try using Oman Insurance mappings
        if provider_normalized == "sukoon":
            oman_mapping = self.NETWORK_MAPPING.get("oman insurance", {})
            if local_net_normalized in oman_mapping:
                return oman_mapping[local_net_normalized]
            # Try fuzzy match in Oman Insurance mappings
            for mapped_local, mapped_result in oman_mapping.items():
                if local_net_normalized in mapped_local or mapped_local in local_net_normalized:
                    print(f"DEBUG: [Network Mapping] Sukoon local network '{local_network}' not found in Sukoon mapping, using Oman Insurance mapping: '{mapped_local}' -> {mapped_result}")
                    return mapped_result
        
        # FALLBACK: If provider mapping found but local network not matched, search ALL provider mappings by local network name
        # This handles cases like GIG GULF with "AXA 3" - even if GIG mapping exists, if "AXA 3" is not in it, search all mappings
        if local_network and claim_administrator:
            local_net_normalized = self.normalize_local_network(local_network, provider_name)
            claim_admin_normalized = self.normalize_provider_name(claim_administrator)
            target_network = claim_admin_normalized.upper() if claim_admin_normalized in ["nas", "neuron", "mednet"] else None
            
            if target_network:
                print(f"DEBUG: [Network Mapping] Local network '{local_network}' not found in '{provider_name}' mapping. Searching all provider mappings by local network name...")
                mapped_tier = None
                mapped_network = None
                
                for provider_key, provider_mapping in self.NETWORK_MAPPING.items():
                    # Skip the current provider since we already checked it
                    if provider_key == provider_normalized:
                        continue
                    
                    # Try exact match
                    if local_net_normalized in provider_mapping:
                        mapped_net, tier = provider_mapping[local_net_normalized]
                        print(f"DEBUG: [Network Mapping] Found '{local_network}' in '{provider_key}' provider mapping: {mapped_net} -> {tier}")
                        mapped_tier = tier
                        mapped_network = mapped_net
                        break
                    # Try fuzzy match
                    for mapped_local, (mapped_net, tier) in provider_mapping.items():
                        if local_net_normalized in mapped_local or mapped_local in local_net_normalized:
                            print(f"DEBUG: [Network Mapping] Found '{local_network}' (fuzzy match '{mapped_local}') in '{provider_key}' provider mapping: {mapped_net} -> {tier}")
                            mapped_tier = tier
                            mapped_network = mapped_net
                            break
                    if mapped_tier:
                        break
                
                # If found a tier, map to equivalent tier in claim administrator's network
                if mapped_tier and mapped_network:
                    if mapped_network == target_network:
                        # Already matches target network
                        print(f"DEBUG: [Network Mapping] Mapped '{local_network}' to {target_network} {mapped_tier}")
                        return (target_network, mapped_tier)
                    else:
                        # Cross-network tier mapping
                        tier_mapping = {
                            "CN": {"NAS": "CN", "NEURON": "CN", "MEDNET": "Gold"},
                            "GN": {"NAS": "GN", "NEURON": "GN+", "MEDNET": "Silver Premium"},
                            "GN+": {"NAS": "GN", "NEURON": "GN+", "MEDNET": "Silver Premium"},
                            "RN": {"NAS": "RN", "NEURON": "RN", "MEDNET": "Silver Classic"},
                            "SRN": {"NAS": "SRN", "NEURON": "RN", "MEDNET": "Green"},
                            "Gold": {"NAS": "CN", "NEURON": "CN", "MEDNET": "Gold"},
                            "Silver Premium": {"NAS": "GN", "NEURON": "GN+", "MEDNET": "Silver Premium"},
                            "Silver Classic": {"NAS": "RN", "NEURON": "RN", "MEDNET": "Silver Classic"},
                            "Green": {"NAS": "RN", "NEURON": "RN", "MEDNET": "Green"},
                            "Emerald": {"NAS": "SRN", "NEURON": "RN", "MEDNET": "Emerald"},
                        }
                        if mapped_tier in tier_mapping:
                            equivalent_tier = tier_mapping[mapped_tier].get(target_network)
                            if equivalent_tier:
                                print(f"DEBUG: [Network Mapping] Mapped '{local_network}' from '{mapped_network}' {mapped_tier} to {target_network} {equivalent_tier}")
                                return (target_network, equivalent_tier)
        
        # If no match found and local network was provided but doesn't match,
        # default to claim administrator's tier 1
        return get_default_tier_for_claim_admin(claim_administrator)
    
    def get_priority_boost(
        self,
        plan_network_id: int,
        plan_local_network: Optional[str],
        target_network: Optional[str],
        target_tier: Optional[str],
        provider_name: Optional[str] = None
    ) -> float:
        """
        Calculate priority boost score for a plan based on network matching
        
        Args:
            plan_network_id: Plan's network ID (1=MEDNET, 2=NAS, 3=NEURON, etc.)
            plan_local_network: Plan's local network name (e.g., "Gold", "CN")
            target_network: Target MaxHealth network name (e.g., "NAS", "MEDNET")
            target_tier: Target MaxHealth tier name (e.g., "CN", "Gold")
            
        Returns:
            Boost score (0.0 to 1.0) - higher means better match
        """
        if not target_network or not target_tier:
            return 0.0
        
        # Map network ID to network name
        network_id_to_name = {
            1: "MEDNET",
            2: "NAS",
            3: "NEURON",
            4: "MAXNET"
        }
        
        plan_network_name = network_id_to_name.get(plan_network_id)
        if not plan_network_name:
            return 0.0
        
        boost = 0.0
        
        # Network match: +0.3 boost
        if plan_network_name.upper() == target_network.upper():
            boost += 0.3
        
        # Tier match: +0.7 boost (more important)
        if plan_local_network:
            plan_tier_normalized = self.normalize_local_network(plan_local_network, provider_name)
            target_tier_normalized = self.normalize_local_network(target_tier, provider_name)
            
            if plan_tier_normalized == target_tier_normalized:
                boost += 0.7
            elif target_tier_normalized in plan_tier_normalized or plan_tier_normalized in target_tier_normalized:
                # Partial match
                boost += 0.4
        
        return min(boost, 1.0)  # Cap at 1.0
    
    def extract_network_info_from_text(self, text: str) -> Dict[str, Optional[str]]:
        """
        Extract network information from TOB text
        
        Args:
            text: Extracted text from TOB document
            
        Returns:
            Dict with keys: provider_name, local_network, claim_administrator
        """
        text_lower = text.lower()
        
        result = {
            "provider_name": None,
            "local_network": None,
            "claim_administrator": None
        }
        
        # Extract provider name patterns
        provider_patterns = [
            r'(?:provider|insurer|insurance company|underwritten by|issued by)[:\s]+([A-Z][A-Za-z\s&]+)',
            r'(dubaicare|nextcare|mednet|nas|neuron|whealth|aafiya|fmc|sehteq|msh|oman insurance|axa|daman|adnic|rak insurance|al madallah|al khazna|metlife|saico|new india|ngi|nlgi|cigna)',
        ]
        
        for pattern in provider_patterns:
            matches = re.findall(pattern, text, re.IGNORECASE)
            if matches:
                result["provider_name"] = matches[0].strip()
                break
        
        # Extract local network/tier patterns
        tier_patterns = [
            r'(?:network|tier|level|plan)[:\s]+([A-Z0-9+\-]+)',
            r'\b(N[1-4]|CN|GN\+?|RN[1-3]?|SRN|Gold|Silver|Platinum|Diamond|Emerald|Green|Ruby|Pearl|Amber|Bronze|Blue|Jade)\b',
        ]
        
        for pattern in tier_patterns:
            matches = re.findall(pattern, text, re.IGNORECASE)
            if matches:
                result["local_network"] = matches[0].strip()
                break
        
        # Extract claim administrator patterns
        claim_admin_patterns = [
            r'(?:claim administrator|claims administrator|tpa|third party administrator|administered by)[:\s]+([A-Z][A-Za-z\s]+)',
            r'\b(NAS|NEURON|MEDNET|MAXNET)\b',
        ]
        
        for pattern in claim_admin_patterns:
            matches = re.findall(pattern, text, re.IGNORECASE)
            if matches:
                result["claim_administrator"] = matches[0].strip()
                break
        
        return result

