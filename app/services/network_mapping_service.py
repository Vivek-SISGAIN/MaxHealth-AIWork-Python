"""
Network Mapping Service
Maps external provider networks and local network tiers to MaxHealth networks and tiers
Based on Network Comparison PDF data
"""
from typing import Optional, Dict, Tuple, List
import re


class NetworkMappingService:
    """
    Service to map external provider networks to MaxHealth networks
    Based on the Network Comparison table
    """
    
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
            "gn": ("NAS", "GN"),
            "rn": ("NAS", "RN"),
            "srn": ("NAS", "SRN"),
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
        },
        
        # Neuron (Other) - same as MaxHealth-Neuron
        "neuron": {
            "cn": ("NEURON", "CN"),
            "gn+": ("NEURON", "GN+"),
            "gn": ("NEURON", "GN"),
            "rn": ("NEURON", "RN"),
            "rn1": ("NEURON", "RN"),
        },
        
        # Whealth mappings
        "whealth": {
            "diamond": ("MEDNET", "Gold"),  # Diamond -> Gold
            "ruby": ("MEDNET", "Silver Premium"),  # Ruby -> Silver Premium
            "pearl": ("MEDNET", "Green"),  # Pearl -> Green
        },
        
        # Aafiya TPA mappings
        "aafiya": {
            "elite": ("MEDNET", "Gold"),  # Elite/Diamond -> Gold
            "diamond": ("MEDNET", "Gold"),
            "gold": ("MEDNET", "Silver Premium"),  # Gold -> Silver Premium
            "edge": ("MEDNET", "Green"),  # Edge/APN -> Green
            "apn": ("MEDNET", "Green"),
            "apn essential 2": ("MEDNET", "Green"),
        },
        
        # FMC mappings
        "fmc": {
            "farid gn1": ("NAS", "CN"),  # GN1 -> CN
            "farid gn2": ("NAS", "GN"),  # GN2 -> GN
            "farid gn3": ("NAS", "RN"),  # GN3 -> RN
            "farid gn4": ("NAS", "RN"),  # GN4 -> RN
            "standard": ("NAS", "RN"),
        },
        
        # Sehteq mappings
        "sehteq": {
            "rn2": ("NAS", "RN"),
            "rn3": ("NAS", "SRN"),
            "basic": ("NAS", "SRN"),
        },
        
        # MSH mappings
        "msh": {
            "platinum": ("MEDNET", "Gold"),  # Platinum/Comprehensive -> Gold
            "comprehensive": ("MEDNET", "Gold"),
            "premium": ("MEDNET", "Silver Premium"),  # Premium/Enhanced -> Silver Premium
            "enhanced": ("MEDNET", "Silver Premium"),
            "regular": ("MEDNET", "Silver Classic"),
            "essential": ("MEDNET", "Green"),
        },
        
        # Oman Insurance mappings
        "oman insurance": {
            "premium": ("MEDNET", "Gold"),  # Premium/Comprehensive Plus -> Gold
            "comprehensive plus": ("MEDNET", "Gold"),
            "edge": ("MEDNET", "Silver Premium"),
            "standard": ("MEDNET", "Silver Classic"),  # Standard/Signature -> Silver Classic
            "signature": ("MEDNET", "Silver Classic"),
            "basic": ("MEDNET", "Green"),
            "advance": ("MEDNET", "Emerald"),
        },
        
        # AXA Insurance mappings
        "axa": {
            "star plus": ("MEDNET", "Gold"),  # Star Plus/AXA 1/Star/AXA 2 -> Gold
            "axa 1": ("MEDNET", "Gold"),
            "star": ("MEDNET", "Silver Premium"),  # Star/AXA 3/AXA 4 -> Silver Premium
            "axa 2": ("MEDNET", "Gold"),
            "axa 3": ("MEDNET", "Silver Premium"),
            "axa 4": ("MEDNET", "Silver Premium"),
            "diamond": ("MEDNET", "Silver Classic"),  # Diamond/AXA 5 -> Silver Classic
            "axa 5": ("MEDNET", "Silver Classic"),
            "pearl": ("MEDNET", "Green"),  # Pearl/AXA 6 -> Green
            "axa 6": ("MEDNET", "Green"),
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
            "al buhaira": ("MEDNET", "Green"),
            "comprehensive+": ("MEDNET", "Silver Premium"),
            "comprehensive": ("MEDNET", "Silver Classic"),
            "standard": ("MEDNET", "Green"),
            "limited": ("MEDNET", "Emerald"),
            "restricted": ("MEDNET", "Emerald"),
        },
        
        # ADNIC mappings
        "adnic": {
            "amber": ("MEDNET", "Gold"),
            "gold": ("MEDNET", "Silver Premium"),
            "silver": ("MEDNET", "Silver Classic"),
            "bronze": ("MEDNET", "Green"),
            "blue": ("MEDNET", "Emerald"),
        },
        
        # RAK Insurance mappings
        "rak insurance": {
            "comprehensive": ("MEDNET", "Gold"),
            "general": ("MEDNET", "Gold"),
            "standard": ("MEDNET", "Silver Classic"),
            "basic": ("MEDNET", "Green"),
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
        
        # Metlife mappings
        "metlife": {
            "executive": ("MEDNET", "Gold"),
            "standard": ("MEDNET", "Silver Premium"),
            "limited": ("MEDNET", "Green"),
            "restricted": ("MEDNET", "Emerald"),
        },
        
        # SAICO mappings
        "saico": {
            "gold": ("MEDNET", "Gold"),
            "amber+": ("MEDNET", "Silver Premium"),
            "amber": ("MEDNET", "Silver Premium"),
            "bronze": ("MEDNET", "Silver Classic"),
            "emerald": ("MEDNET", "Green"),
            "jade": ("MEDNET", "Emerald"),
        },
        
        # New India Assurance mappings
        "new india": {
            "platinum": ("MEDNET", "Gold"),
        },
        
        # NGI Healthnet mappings
        "ngi": {
            "hn exclusive": ("MEDNET", "Gold"),
            "hn premier": ("MEDNET", "Gold"),
            "hn advantage": ("MEDNET", "Silver Premium"),
            "hn standard plus": ("MEDNET", "Silver Classic"),
            "hn standard": ("MEDNET", "Green"),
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
    }
    
    def __init__(self):
        """Initialize network mapping service"""
        pass
    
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
    
    def normalize_local_network(self, local_network: str) -> str:
        """
        Normalize local network name for matching
        
        Args:
            local_network: Local network tier name (e.g., "N1", "Gold", "CN")
            
        Returns:
            Normalized local network name
        """
        if not local_network:
            return ""
        
        # Convert to lowercase and remove extra spaces
        normalized = local_network.lower().strip()
        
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
                    local_net_normalized = self.normalize_local_network(local_network)
                    
                    # Check if provider has mapping for this local network
                    provider_normalized = self.normalize_provider_name(provider_name)
                    if provider_normalized in self.NETWORK_MAPPING:
                        provider_mapping = self.NETWORK_MAPPING[provider_normalized]
                        
                        # Find matching local network
                        mapped_tier = None
                        for mapped_local, (mapped_network, tier) in provider_mapping.items():
                            if mapped_local == local_net_normalized:
                                # If mapped network matches claim administrator, use it
                                if mapped_network == target_network:
                                    return (mapped_network, tier)
                                # Store the tier for cross-network mapping
                                mapped_tier = tier
                                break
                        
                        # If no exact match, try fuzzy matching
                        if not mapped_tier:
                            for mapped_local, (mapped_network, tier) in provider_mapping.items():
                                if local_net_normalized in mapped_local or mapped_local in local_net_normalized:
                                    if mapped_network == target_network:
                                        return (mapped_network, tier)
                                    mapped_tier = tier
                                    break
                        
                        # If we found a tier but network doesn't match claim administrator,
                        # map to equivalent tier in claim administrator's network
                        if mapped_tier and mapped_tier != target_network:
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
        
        # Standard mapping based on provider and local network
        provider_normalized = self.normalize_provider_name(provider_name)
        
        if provider_normalized not in self.NETWORK_MAPPING:
            # Provider not found in mapping - default to MEDNET Gold (highest tier)
            if not local_network:
                return ("MEDNET", "Gold")
            return None
        
        provider_mapping = self.NETWORK_MAPPING[provider_normalized]
        
        if not local_network:
            # If no local network specified, default to MEDNET Gold (highest tier)
            # This follows the same pattern as product/network recommendation defaults
            return ("MEDNET", "Gold")
        
        local_net_normalized = self.normalize_local_network(local_network)
        
        # Try exact match first
        if local_net_normalized in provider_mapping:
            return provider_mapping[local_net_normalized]
        
        # Try fuzzy matching
        for mapped_local, mapped_result in provider_mapping.items():
            if local_net_normalized in mapped_local or mapped_local in local_net_normalized:
                return mapped_result
        
        # If no match found, return first tier as fallback
        if provider_mapping:
            first_mapping = next(iter(provider_mapping.values()))
            return first_mapping
        
        return None
    
    def get_priority_boost(
        self,
        plan_network_id: int,
        plan_local_network: Optional[str],
        target_network: Optional[str],
        target_tier: Optional[str]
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
            plan_tier_normalized = self.normalize_local_network(plan_local_network)
            target_tier_normalized = self.normalize_local_network(target_tier)
            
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

