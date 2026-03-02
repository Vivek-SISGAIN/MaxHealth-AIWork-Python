"""
Network Tier Mapping Service
Loads and provides access to network tier mapping from JSON configuration
"""
import json
import os
from typing import Optional, Dict, List, Union
from pathlib import Path


class NetworkTierMappingService:
    """
    Service to load and use network tier mapping from JSON configuration
    """
    
    def __init__(self):
        """Initialize and load mapping from JSON file"""
        self.mapping = self._load_mapping()
    
    def _load_mapping(self) -> Dict:
        """
        Load mapping from JSON file
        
        Returns:
            Dictionary containing the mapping configuration
        """
        # Get the path to the config directory
        current_file = Path(__file__)
        config_path = current_file.parent.parent / "config" / "network_mapping.json"
        
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except FileNotFoundError:
            raise FileNotFoundError(
                f"Network mapping file not found at {config_path}. "
                "Please ensure network_mapping.json exists in app/config/"
            )
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON in network_mapping.json: {str(e)}")
    
    def get_maxhealth_network(self, claim_handler: str) -> Optional[str]:
        """
        Get MaxHealth network name from claim handler
        
        Args:
            claim_handler: Claim handler name (NAS, NEURON, MEDNET)
            
        Returns:
            MaxHealth network name (e.g., "MaxHealth - NAS") or None if not found
        """
        claim_handler_map = self.mapping.get("claim_handler_map", {})
        return claim_handler_map.get(claim_handler.upper())
    
    def get_tier_name(self, network_name: str, tier_number: Union[int, float, str]) -> Optional[str]:
        """
        Get tier name for a network and tier number
        
        Args:
            network_name: MaxHealth network name (e.g., "MaxHealth - NAS")
            tier_number: Tier number (1-5, or 1.5, 2.5 for CN+, GN+)
            
        Returns:
            Tier name (e.g., "CN", "CN+", "Gold", "GN+") or None if not found
        """
        tiers_maxhealth = self.mapping.get("tiers_maxhealth", {})
        network_tiers = tiers_maxhealth.get(network_name)
        
        if not network_tiers:
            return None
        
        # Convert tier_number to string for lookup (handles both int and float)
        tier_name = network_tiers.get(str(tier_number))
        
        # Return None if tier is "-" (not applicable)
        if tier_name == "-":
            return None
        
        return tier_name
    
    def get_tier_from_keyword(self, keyword: str) -> Optional[Union[int, float]]:
        """
        Get tier number (1-5, or 1.5, 2.5 for CN+, GN+) from a keyword
        
        Args:
            keyword: Keyword to match (e.g., "premium", "gn+", "comprehensive plus", "basic")
            
        Returns:
            Tier number (1-5, or 1.5, 2.5) or None if not found
        """
        network_keywords = self.mapping.get("network_keywords_to_tier", {})
        keyword_lower = keyword.lower().strip()
        # Normalize separators so "super-restricted" matches "super restricted"
        keyword_norm = keyword_lower.replace("-", " ").replace("_", " ")
        keyword_norm = " ".join(keyword_norm.split())
        
        # Try exact match first
        if keyword_lower in network_keywords:
            tier_num = network_keywords[keyword_lower]
            # Convert to float if it's a decimal (1.5, 2.5), otherwise return as int
            if isinstance(tier_num, (int, float)):
                return float(tier_num) if tier_num % 1 != 0 else int(tier_num)
            return tier_num
        if keyword_norm in network_keywords:
            tier_num = network_keywords[keyword_norm]
            if isinstance(tier_num, (int, float)):
                return float(tier_num) if tier_num % 1 != 0 else int(tier_num)
            return tier_num
        
        # Try partial match - check longer/more specific keywords first
        sorted_mappings = sorted(network_keywords.items(), key=lambda x: len(x[0]), reverse=True)
        for mapping_key, tier_num in sorted_mappings:
            mapping_key_norm = mapping_key.replace("-", " ").replace("_", " ")
            mapping_key_norm = " ".join(mapping_key_norm.split())
            if keyword_lower in mapping_key or mapping_key in keyword_lower:
                # Convert to float if it's a decimal (1.5, 2.5), otherwise return as int
                if isinstance(tier_num, (int, float)):
                    return float(tier_num) if tier_num % 1 != 0 else int(tier_num)
                return tier_num
            if keyword_norm in mapping_key_norm or mapping_key_norm in keyword_norm:
                # Convert to float if it's a decimal (1.5, 2.5), otherwise return as int
                if isinstance(tier_num, (int, float)):
                    return float(tier_num) if tier_num % 1 != 0 else int(tier_num)
                return tier_num
        
        return None
    
    def match_local_network_to_tier(
        self, 
        local_network: str, 
        network_name: Optional[str] = None
    ) -> Optional[Dict[str, any]]:
        """
        Match a local network string to a tier using keywords
        
        Args:
            local_network: Local network string from TOB (e.g., "Gold", "CN", "Premium Plus", "NAS RN")
            network_name: Optional MaxHealth network name to get specific tier name
            
        Returns:
            Dictionary with:
            - tier_number: Tier number (1-5)
            - tier_name: Tier name if network_name provided (e.g., "CN", "Gold")
            - network_name: Network name if claim_handler provided
            Or None if no match found
        """
        if not local_network:
            return None
        
        local_network_lower = local_network.lower().strip()
        local_network_upper = local_network.upper().strip()
        
        # If network_name is provided and local_network contains network name + tier (e.g., "NAS RN", "NEURON CN")
        # Try to extract tier name directly first
        if network_name:
            # Get all tier names for this network
            all_tier_names = self.get_all_tier_names_for_network(network_name)
            # Remove network name from local_network to get tier part
            network_name_upper = network_name.upper().replace("MAXHEALTH - ", "").replace("MAXHEALTH-", "")
            tier_part = local_network_upper.replace(network_name_upper, "").strip()
            
            # Try to match tier name directly
            for tier_name in all_tier_names:
                if tier_name and tier_name != "-":
                    tier_name_upper = tier_name.upper()
                    # Check if tier name matches (exact or contained)
                    if tier_name_upper == tier_part or tier_name_upper in tier_part or tier_part in tier_name_upper:
                        # Get tier number for this tier name
                        tier_number = self.get_tier_number_for_network(network_name, tier_name)
                        if tier_number:
                            return {
                                "tier_number": tier_number,
                                "tier_name": tier_name,
                                "network_name": network_name
                            }
        
        # Fallback to keyword matching
        tier_number = self.get_tier_from_keyword(local_network_lower)
        
        if tier_number is None:
            return None
        
        result = {
            "tier_number": tier_number
        }
        
        # If network_name provided, get the specific tier name
        if network_name:
            tier_name = self.get_tier_name(network_name, tier_number)
            if tier_name and tier_name != "-":
                result["tier_name"] = tier_name
            result["network_name"] = network_name
        
        return result
    
    def get_all_tier_names_for_network(self, network_name: str) -> List[str]:
        """
        Get all tier names for a given network
        
        Args:
            network_name: MaxHealth network name (e.g., "MaxHealth - NAS")
            
        Returns:
            List of tier names (excluding "-" values)
        """
        tiers_maxhealth = self.mapping.get("tiers_maxhealth", {})
        network_tiers = tiers_maxhealth.get(network_name, {})
        
        tier_names = []
        for tier_num in sorted(network_tiers.keys(), key=int):
            tier_name = network_tiers[tier_num]
            if tier_name != "-":
                tier_names.append(tier_name)
        
        return tier_names
    
    def get_tier_number_for_network(self, network_name: str, tier_name: str) -> Optional[Union[int, float]]:
        """
        Get tier number for a given network and tier name.
        
        Args:
            network_name: MaxHealth network name (e.g., "MaxHealth - NAS")
            tier_name: Tier name (e.g., "CN", "CN+", "Gold", "GN+")
        
        Returns:
            Tier number (1-5, or 1.5, 2.5 for CN+, GN+) or None if no match found
        """
        if not network_name or not tier_name:
            return None
        
        tiers_maxhealth = self.mapping.get("tiers_maxhealth", {})
        network_tiers = tiers_maxhealth.get(network_name)
        
        if not network_tiers:
            return None
        
        tier_name_lower = tier_name.lower().strip()
        
        for tier_num, mapped_name in network_tiers.items():
            if not mapped_name or mapped_name == "-":
                continue
            
            mapped_name_lower = mapped_name.lower().strip()
            if tier_name_lower == mapped_name_lower or tier_name_lower in mapped_name_lower or mapped_name_lower in tier_name_lower:
                try:
                    # Handle both int and float tier numbers (1, 1.5, 2, 2.5, etc.)
                    tier_num_float = float(tier_num)
                    return int(tier_num_float) if tier_num_float % 1 == 0 else tier_num_float
                except ValueError:
                    continue
        
        return None
    
    def find_matching_tier_names(
        self, 
        local_network: str, 
        claim_handler: Optional[str] = None
    ) -> List[str]:
        """
        Find matching tier names for a local network string
        
        Args:
            local_network: Local network string from TOB
            claim_handler: Optional claim handler (NAS, NEURON, MEDNET) to narrow results
            
        Returns:
            List of matching tier names across all networks or specific network
        """
        if not local_network:
            return []
        
        # Get tier number from keyword
        tier_number = self.get_tier_from_keyword(local_network)
        if tier_number is None:
            return []
        
        matching_tiers = []
        
        if claim_handler:
            # Get tier name for specific network
            network_name = self.get_maxhealth_network(claim_handler)
            if network_name:
                tier_name = self.get_tier_name(network_name, tier_number)
                if tier_name:
                    matching_tiers.append(tier_name)
        else:
            # Get tier names for all networks
            tiers_maxhealth = self.mapping.get("tiers_maxhealth", {})
            for network_name, network_tiers in tiers_maxhealth.items():
                tier_name = network_tiers.get(str(tier_number))
                if tier_name and tier_name != "-":
                    matching_tiers.append(tier_name)
        
        return matching_tiers

