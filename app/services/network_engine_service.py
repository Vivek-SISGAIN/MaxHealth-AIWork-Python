"""
Network Engine Service
Loads and provides access to TPA-based network tier mapping from network_engine.json
"""
import json
from typing import Optional, Dict
from pathlib import Path


class NetworkEngineService:
    """
    Service to load and use TPA-based network tier mapping from network_engine.json
    Maps: TPA + local_network + claim_handler -> database tier
    """
    
    def __init__(self):
        """Initialize and load mapping from JSON file"""
        self.mapping = self._load_mapping()
    
    def _load_mapping(self) -> Dict:
        """
        Load mapping from network_engine.json file
        
        Returns:
            Dictionary containing the mapping configuration
        """
        # Get the path to the config directory
        current_file = Path(__file__)
        config_path = current_file.parent.parent / "config" / "network_engine.json"
        
        # Also try root directory as fallback
        if not config_path.exists():
            root_path = current_file.parent.parent.parent / "network_engine.json"
            if root_path.exists():
                config_path = root_path
        
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except FileNotFoundError:
            print(f"Warning: Network engine file not found at {config_path}. Using empty mapping.")
            return {"recommendation_map": {}}
        except json.JSONDecodeError as e:
            print(f"Warning: Invalid JSON in network_engine.json: {str(e)}. Using empty mapping.")
            return {"recommendation_map": {}}
    
    def normalize_tpa_name(self, tpa: str) -> str:
        """
        Normalize TPA name to match JSON keys
        Examples:
        - "Dubai Care" -> "DubaiCare"
        - "DubaiCare" -> "DubaiCare"
        - "Nextcare" -> "Nextcare"
        
        Args:
            tpa: TPA name from PDF
            
        Returns:
            Normalized TPA name
        """
        if not tpa:
            return ""
        
        tpa_stripped = tpa.strip()
        tpa_lower = tpa_stripped.lower()
        
        # First, check if it's already in the correct format (exact match for "(Other)" TPAs)
        # This preserves the exact format including double spaces
        exact_matches = {
            "NAS  (Other)": "NAS  (Other)",  # Note: double space
            "Mednet (Other)": "Mednet (Other)",
            "Neuron  (Other)": "Neuron  (Other)",  # Note: double space
        }
        if tpa_stripped in exact_matches:
            return exact_matches[tpa_stripped]
        
        # Common TPA name mappings (case-insensitive)
        tpa_mappings = {
            "dubaicare": "DubaiCare",
            "dubai care": "DubaiCare",
            "nextcare": "Nextcare",
            "next care": "Nextcare",
            "mednet": "Mednet (Other)",
            "mednet (other)": "Mednet (Other)",
            "nas": "NAS  (Other)",  # Note: double space to match JSON
            "nas (other)": "NAS  (Other)",
            "nas  (other)": "NAS  (Other)",  # Handle double space variant
            "neuron": "Neuron  (Other)",  # Note: double space to match JSON
            "neuron (other)": "Neuron  (Other)",
            "neuron  (other)": "Neuron  (Other)",  # Handle double space variant
            "whealth": "Whealth",
            "cigna smarcare": "Cigna Smarcare",
            "cigna smartcare": "Cigna SmartCare",
            "cigna smart care": "Cigna SmartCare",
            "cigna": "Cigna Smarcare", # Default Cigna to Cigna Smarcare
            "gig gulf": "GIG Gulf",  # GIG Gulf TPA mapping
            "gig": "GIG",  # GIG TPA mapping
            "axa insurance": "AXA Insurance",  # AXA Insurance TPA mapping
            "axa": "AXA Insurance",
            "oman insurance": "Oman Insurance",  # Oman Insurance TPA mapping
            "oman": "Oman Insurance",
            "daman (old network)": "Daman (Old Network)",  # Daman TPA mappings
            "daman (new network)": "Daman (New Network)",
            "daman": "Daman (Old Network)",  # Default to old network
            "saico": "SAICO",  # SAICO TPA mapping
        }
        
        if tpa_lower in tpa_mappings:
            return tpa_mappings[tpa_lower]
        
        # Fallback: remove spaces and capitalize first letter of each word
        normalized = "".join(c for c in tpa if c.isalnum() or c.isspace())
        normalized = normalized.replace(" ", "")
        if normalized:
            words = normalized.split()
            if words:
                return "".join(word.capitalize() for word in words)
            return normalized.capitalize()
        
        return ""
    
    def normalize_local_network(self, local_network: str) -> str:
        """
        Normalize local network name to match JSON keys
        Examples:
        - "EXCLUSIVE N2" -> "Exclusive N2"
        - "exclusive n2" -> "Exclusive N2"
        - "N2" -> "N2"
        - "RN" -> "RN" (preserve all-caps tier names)
        - "CN" -> "CN"
        - "GN" -> "GN"
        
        Args:
            local_network: Local network name from PDF
            
        Returns:
            Normalized local network name
        """
        if not local_network:
            return ""
        
        local_network = local_network.strip()
        
        # Common tier abbreviations that should stay uppercase
        tier_abbreviations = ["CN", "GN", "GN+", "RN", "SRN", "RN1", "RN2", "RN3", "N1", "N2", "N3", "N4"]
        
        # Check if the entire string is a tier abbreviation
        if local_network.upper() in [t.upper() for t in tier_abbreviations]:
            # Find the exact match (preserve case variations like "GN+")
            for tier in tier_abbreviations:
                if local_network.upper() == tier.upper():
                    return tier
        
        # For other cases, capitalize first letter of each word
        words = local_network.split()
        normalized = " ".join(word.capitalize() for word in words)
        return normalized
    
    def normalize_claim_handler(self, claim_handler: str) -> str:
        """
        Normalize claim handler name to match JSON keys
        Examples:
        - "MEDNET" -> "Mednet"
        - "mednet" -> "Mednet"
        - "NAS" -> "NAS"
        
        Args:
            claim_handler: Claim handler name
            
        Returns:
            Normalized claim handler name
        """
        if not claim_handler:
            return ""
        
        claim_handler_upper = claim_handler.upper().strip()
        
        # Map to JSON format
        claim_handler_mappings = {
            "MEDNET": "Mednet",
            "NAS": "NAS",
            "NEURON": "Neuron",
            "MAXNET": "Mednet",  # MAXNET maps to Mednet
        }
        
        return claim_handler_mappings.get(claim_handler_upper, claim_handler.capitalize())
    
    def get_mapped_tier(
        self,
        tpa: Optional[str],
        local_network: Optional[str],
        claim_handler: Optional[str]
    ) -> Optional[str]:
        """
        Get mapped database tier based on TPA + local_network + claim_handler
        
        Args:
            tpa: TPA name from PDF (e.g., "Dubai Care")
            local_network: Local network from PDF (e.g., "EXCLUSIVE N2")
            claim_handler: Claim handler from PDF (e.g., "MEDNET")
            
        Returns:
            Mapped database tier (e.g., "Silver Premium") or None if not found
        """
        if not tpa or not local_network or not claim_handler:
            return None
        
        recommendation_map = self.mapping.get("recommendation_map", {})
        if not recommendation_map:
            return None
        
        # Normalize inputs
        normalized_tpa = self.normalize_tpa_name(tpa)
        normalized_local_network = self.normalize_local_network(local_network)
        normalized_claim_handler = self.normalize_claim_handler(claim_handler)
        
        print(f"DEBUG: NetworkEngine mapping - TPA: '{tpa}' -> '{normalized_tpa}', "
              f"local_network: '{local_network}' -> '{normalized_local_network}', "
              f"claim_handler: '{claim_handler}' -> '{normalized_claim_handler}'")
        
        # Try exact match first
        tpa_map = recommendation_map.get(normalized_tpa)
        if tpa_map:
            local_network_map = tpa_map.get(normalized_local_network)
            if local_network_map:
                mapped_tier = local_network_map.get(normalized_claim_handler)
                if mapped_tier:
                    print(f"DEBUG: NetworkEngine found mapping: '{tpa}' + '{local_network}' + '{claim_handler}' -> '{mapped_tier}'")
                    return mapped_tier
        
        # Try case-insensitive matching
        for tpa_key, tpa_value in recommendation_map.items():
            if tpa_key.lower() == normalized_tpa.lower():
                for local_net_key, local_net_value in tpa_value.items():
                    if local_net_key.lower().strip() == normalized_local_network.lower().strip():
                        for claim_key, tier_value in local_net_value.items():
                            if claim_key.lower() == normalized_claim_handler.lower():
                                print(f"DEBUG: NetworkEngine found case-insensitive mapping: '{tpa}' + '{local_network}' + '{claim_handler}' -> '{tier_value}'")
                                return tier_value
        
        # Try fuzzy matching for local_network (handle variations like "Exclusive N2" vs "EXCLUSIVE N2")
        for tpa_key, tpa_value in recommendation_map.items():
            if tpa_key.lower() == normalized_tpa.lower():
                for local_net_key, local_net_value in tpa_value.items():
                    # Remove extra spaces and compare
                    local_net_key_clean = " ".join(local_net_key.split())
                    normalized_local_network_clean = " ".join(normalized_local_network.split())
                    if local_net_key_clean.lower() == normalized_local_network_clean.lower():
                        for claim_key, tier_value in local_net_value.items():
                            if claim_key.lower() == normalized_claim_handler.lower():
                                print(f"DEBUG: NetworkEngine found fuzzy mapping: '{tpa}' + '{local_network}' + '{claim_handler}' -> '{tier_value}'")
                                return tier_value
        
        print(f"DEBUG: NetworkEngine no mapping found for TPA: '{tpa}', local_network: '{local_network}', claim_handler: '{claim_handler}'")
        return None

