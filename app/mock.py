# """
# ============================================================
# TOB PLAN RECOMMENDATION SERVICE
# ============================================================
# Service     : Plan Recommendation (Phase 1 – TOB path)
# Bot System  : Consolidated Multi-Portal Insurance Chatbot
# Version     : 2.0.0

# DESIGN PRINCIPLES
# -----------------
# 1. Every new portal  → implement PortalConnector and register in DataAbstractionLayer
# 2. Every new service → implement ServicePlugin and register in BotOrchestrator
# 3. TOB ingestion     → cascading detector: text PDF → image/VLM → encrypted fallback
# 4. Both TOB and No-TOB paths produce the SAME ExtractedTOBProfile schema
# 5. Plan mapping is location-aware (Dubai → DHA, elsewhere → DOH),
#    member-count-aware (PolicyHolderType), and mapping-table-aware
# 6. MaxHealth product is determined from TPA/insurer name rules before LLM
# 7. Claim handler has fallback defaults per MaxHealth product
# 8. Live plan recommendations fetched from MaxHealth API using network mapping table
# ============================================================
# """

# from __future__ import annotations

# import base64
# import io
# import json
# import logging
# import re
# import urllib.request
# import urllib.parse
# from abc import ABC, abstractmethod
# from dataclasses import dataclass, field
# from enum import Enum
# from pathlib import Path
# from typing import Any, Optional

# logger = logging.getLogger(__name__)


# # ============================================================
# # SECTION 1 – ENUMERATIONS & CONSTANTS
# # ============================================================

# class Network(str, Enum):
#     NAS     = "Nas"
#     NEURON  = "Neuron"
#     MEDNET  = "Mednet"
#     MAXNET  = "Maxnet"
#     UNKNOWN = "Unknown"

# class RegulatorType(str, Enum):
#     DHA = "DHA"   # Dubai Health Authority – Dubai only
#     DOH = "DOH"   # Department of Health   – all other locations

# class PolicyHolderType(str, Enum):
#     SME_GROUP_SMALL = "SME_GROUP_SMALL"   # 10–300 members, min 3 employees
#     SME_GROUP_LARGE = "SME_GROUP_LARGE"   # 10–300 members, min 10 emp OR 30 members
#     MICRO_GROUP_MGN = "MICRO_GROUP_MGN"
#     MICRO_GROUP     = "MICRO_GROUP"       # 3–9 members
#     INDIVIDUAL      = "INDIVIDUAL"        # 1 member

# class MaxHealthProduct(str, Enum):
#     """
#     MaxHealth's three product lines.
#     Determined from TOB insurer / TPA name — NOT from LLM guessing.
#     """
#     MAXFLEX   = "Maxflex"    # Bupa, Allianz, Cigna Flex
#     MAXGLOBAL = "Maxglobal"  # Cigna SmartCare, April International
#     MAXWELL   = "Maxwell"    # Individual (count = 1)
#     MAXMED    = "Maxmed"     # All others (default)

# class TOBFileType(str, Enum):
#     TEXT_PDF      = "text_pdf"
#     IMAGE_PDF     = "image_pdf"
#     ENCRYPTED_PDF = "encrypted_pdf"
#     UNKNOWN       = "unknown"

# # Dubai location identifiers – extend as needed
# DUBAI_LOCATIONS = {
#     "dubai", "dxb", "dubai emirate", "jumeirah", "deira",
#     "bur dubai", "downtown dubai",
# }

# # ── MaxHealth product classification rules ───────────────────────────────────
# # Key = lowercase substring to match in insurer or TPA name
# MAXFLEX_KEYWORDS   = {"bupa", "allianz", "cigna flex"}
# MAXGLOBAL_KEYWORDS = {"cigna smartcare", "cigna smart care", "april international", "april"}

# # ── Claim handler defaults per MaxHealth product ────────────────────────────
# DEFAULT_CLAIM_HANDLER: dict[MaxHealthProduct, str] = {
#     MaxHealthProduct.MAXFLEX:   "Neuron",
#     MaxHealthProduct.MAXGLOBAL: "Neuron",
#     MaxHealthProduct.MAXWELL:   "Mednet",
#     MaxHealthProduct.MAXMED:    "Mednet",
# }

# # ── Network keyword scan for standard networks ───────────────────────────────
# NETWORK_KEYWORDS: dict[Network, list[str]] = {
#     Network.NAS:    ["nas", "nas network", "national"],
#     Network.NEURON: ["neuron"],
#     Network.MEDNET: ["mednet", "med net"],
#     Network.MAXNET: ["maxnet", "max net"],
# }

# # ── MaxHealth recommendation API ─────────────────────────────────────────────
# MAXHEALTH_PLAN_API = "https://api-prod.maxhealth.ae/api/plan/get-for-recommendation"


# # ============================================================
# # SECTION 2 – RECOMMENDATION MAPPING TABLE
# # (From postgres_exploration.json / provided mapping)
# # Key path: mapping[tpa_or_insurer][network_code] → {Mednet: tier, NAS: tier, Neuron: tier}
# # ============================================================

# RECOMMENDATION_MAP: dict[str, dict[str, dict[str, str]]] = {
#     "DubaiCare": {
#         "N1":           {"Mednet": "Gold",         "NAS": "CN",  "Neuron": "CN"},
#         "Exclusive N2": {"Mednet": "Silver Premium","NAS": "GN",  "Neuron": "GN+"},
#         "N2":           {"Mednet": "Silver Classic","NAS": "CN",  "Neuron": "GN"},
#         "N3":           {"Mednet": "Green",         "NAS": "RN",  "Neuron": "GN"},
#         "N4":           {"Mednet": "Emerald",       "NAS": "SRN", "Neuron": "RN"},
#     },
#     "Nextcare": {
#         "GN+": {"Mednet": "Gold",         "NAS": "CN",  "Neuron": "CN"},
#         "GN":  {"Mednet": "Silver Premium","NAS": "GN",  "Neuron": "GN+"},
#         "RNE": {"Mednet": "Silver Classic","NAS": "CN",  "Neuron": "GN"},
#         "RN":  {"Mednet": "Silver Classic","NAS": "CN",  "Neuron": "GN"},
#         "RN2": {"Mednet": "Green",         "NAS": "RN",  "Neuron": "GN"},
#         "RN3": {"Mednet": "Emerald",       "NAS": "SRN", "Neuron": "RN"},
#     },
#     "Mednet (Other)": {
#         "Gold":           {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Silver Premium": {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
#         "Silver Classic": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Green":          {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#         "Emerald":        {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#     },
#     "NAS  (Other)": {
#         "CN":  {"Mednet": "Gold",    "NAS": "CN",  "Neuron": "CN"},
#         "GN":  {"Mednet": "Silver Premium", "NAS": "GN", "Neuron": "GN+"},
#         "RN":  {"Mednet": "Green",   "NAS": "RN",  "Neuron": "GN"},
#         "SRN": {"Mednet": "Emerald", "NAS": "SRN", "Neuron": "RN"},
#     },
#     "Neuron  (Other)": {
#         "CN":  {"Mednet": "Gold",    "NAS": "CN",  "Neuron": "CN"},
#         "GN+": {"Mednet": "Silver Premium", "NAS": "GN", "Neuron": "GN+"},
#         "RN":  {"Mednet": "Green",   "NAS": "RN",  "Neuron": "RN"},
#         "RN1": {"Mednet": "Emerald", "NAS": "SRN", "Neuron": "RN"},
#     },
#     "QATAR INSURANCE COMPANY (QIC)": {
#         "CN":  {"Mednet": "Gold",    "NAS": "CN",  "Neuron": "CN"},
#         "GN":  {"Mednet": "Silver Premium", "NAS": "GN", "Neuron": "GN+"},
#         "RN":  {"Mednet": "Green",   "NAS": "RN",  "Neuron": "GN"},
#         "SRN": {"Mednet": "Emerald", "NAS": "SRN", "Neuron": "RN"},
#     },
#     "QIC":  {
#         "CN":  {"Mednet": "Gold",    "NAS": "CN",  "Neuron": "CN"},
#         "GN":  {"Mednet": "Silver Premium", "NAS": "GN", "Neuron": "GN+"},
#         "RN":  {"Mednet": "Green",   "NAS": "RN",  "Neuron": "GN"},
#         "SRN": {"Mednet": "Emerald", "NAS": "SRN", "Neuron": "RN"},
#     },
#     "Whealth": {
#         "Diamond": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Ruby":    {"Mednet": "Green",           "NAS": "RN",  "Neuron": "GN"},
#         "Pearl":   {"Mednet": "Emerald",         "NAS": "SRN", "Neuron": "RN"},
#     },
#     "Aafiya TPA": {
#         "Elite":           {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Diamond":         {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Gold":            {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Edge":            {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#         "APN":             {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#         "APN Essential 2": {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#     },
#     "FMC": {
#         "Farid GN1":           {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Farid GN2":           {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Farid GN3":           {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#         "Farid GN4 / Standard":{"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#     },
#     "Sehteq": {
#         "RN2":   {"Mednet": "Green",   "NAS": "RN",  "Neuron": "GN"},
#         "RN3":   {"Mednet": "Emerald", "NAS": "SRN", "Neuron": "RN"},
#         "Basic": {"Mednet": "Emerald", "NAS": "SRN", "Neuron": "RN"},
#     },
#     "MSH": {
#         "Platinum":      {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Comprehensive": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Premium":       {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Enhanced":      {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Regular":       {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#         "Essential":     {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#     },
#     "Oman Insurance": {
#         "Premium":           {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Comprehensive Plus": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Edge":              {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
#         "Standard":          {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Signature":         {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Basic":             {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#         "Advance":           {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#     },
#     "AXA Insurance": {
#         "Star Plus": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "A1": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "A2": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "A3": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "A4": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "A5": {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#         "A6": {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#     },
#     "GIG Gulf": {
#         "Star Plus": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "A1": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "A2": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "A3": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "A4": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "A5": {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#         "A6": {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#     },
#     "GIG": {
#         "A1": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "A2": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "A3": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "A4": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "A5": {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#         "A6": {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#     },
#     "Daman (Old Network)": {
#         "Exclusive 1":    {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Al Aman 3":      {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Comprehensive 2":{"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Standard 2":     {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Comprehensive 5":{"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Essential 5":    {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Essential 6":    {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#         "Essential 8":    {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#         "Al Aseel 5":     {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#     },
#     "Daman (New Network)": {
#         "Royal":    {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Supreme":  {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
#         "Grand":    {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
#         "Key":      {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Advanced": {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#         "Primary":  {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#     },
#     "Al Buhaira": {
#         "Comprehensive +": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Comprehensive":   {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
#         "Standard":        {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Limited":         {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#         "Restricted":      {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#     },
#     "ADNIC": {
#         "Amber":  {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Gold":   {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
#         "Silver": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Bronze": {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#         "Blue":   {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#     },
#     "RAK Insurance": {
#         "Comprehensive": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "General":       {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Standard":      {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Basic":         {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#     },
#     "Al Madallah": {
#         "GN+": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "GN":  {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
#         "RN":  {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "RN2": {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#         "RN3": {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#     },
#     "Al Khazna": {
#         "Premium+": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Premium":  {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "General":  {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Basic Plus":{"Mednet": "Green",         "NAS": "RN",  "Neuron": "GN"},
#         "Basic":    {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#     },
#     "Metlife": {
#         "Executive":  {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Standard":   {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Limited":    {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Restricted": {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#     },
#     "SAICO": {
#         "Gold":    {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "Amber+":  {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
#         "Amber":   {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
#         "Bronze":  {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
#         "Emerald": {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#         "Jade":    {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#     },
#     "NGI Healthnet": {
#         "HN Exclusive":    {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "HN Premier":      {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
#         "HN Advantage":    {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
#         "HN Standard Plus":{"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
#         "HN Standard":     {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
#     },
#     "NLGI Inayah": {
#         "Platinum":      {"Mednet": "Gold",    "NAS": "CN",  "Neuron": "CN"},
#         "Diamond":       {"Mednet": "Gold",    "NAS": "CN",  "Neuron": "CN"},
#         "Gold":          {"Mednet": "Green",   "NAS": "RN",  "Neuron": "GN"},
#         "Silver / Bronze":{"Mednet": "Emerald","NAS": "SRN", "Neuron": "RN"},
#     },
#     "New India Assurance": {
#         "Platinum": {"Mednet": "Gold", "NAS": "CN", "Neuron": "CN"},
#     },
#     "Cigna SmartCare": {
#         "SmartCare 1":    {"Neuron": "CN"},
#         "SmartCare 2":    {"Neuron": "GN+"},
#         "SmartCare 3":    {"Neuron": "RN"},
#         "SmartCare Plan 1": {"Neuron": "CN"},
#         "SmartCare Plan 2": {"Neuron": "GN+"},
#         "SmartCare Plan 3": {"Neuron": "RN"},
#         "Cigna Open 1":   {"Neuron": "CN"},
#         "Cigna Open 2":   {"Neuron": "GN+"},
#         "Cigna Open 3":   {"Neuron": "GN"},
#     },
#     "Cigna": {
#         "SmartCare 1":    {"Neuron": "CN"},
#         "SmartCare 2":    {"Neuron": "GN+"},
#         "SmartCare 3":    {"Neuron": "RN"},
#         "SmartCare Plan 1": {"Neuron": "CN"},
#         "SmartCare Plan 2": {"Neuron": "GN+"},
#         "SmartCare Plan 3": {"Neuron": "RN"},
#         "Cigna Open 1":   {"Neuron": "CN"},
#         "Cigna Open 2":   {"Neuron": "GN+"},
#         "Cigna Open 3":   {"Neuron": "GN"},
#     },
# }


# # ============================================================
# # SECTION 3 – DATA SCHEMAS
# # ============================================================

# @dataclass
# class ExtractedTOBProfile:
#     """
#     Canonical profile produced by BOTH TOB upload and Q&A (no-TOB) paths.
#     The plan mapping engine only ever sees this object.
#     """
#     # ── LLM-extracted fields ─────────────────────────────────
#     product_name:        Optional[str]     = None   # branded name e.g. DubaiCare
#     product_logo_text:   Optional[str]     = None   # text in logo/header
#     network:             Network           = Network.UNKNOWN
#     network_code:        Optional[str]     = None   # raw code e.g. "Exclusive N2", "N3"
#     tpa:                 Optional[str]     = None   # e.g. Dubai Care, Nextcare
#     claim_handler:       Optional[str]     = None   # TPA/claim mgr from TOB or default
#     # ── Frontend-supplied fields ─────────────────────────────
#     member_count:        int               = 0
#     employee_count:      int               = 0
#     location:            Optional[str]     = None
#     # ── Derived fields ───────────────────────────────────────
#     maxhealth_product:   MaxHealthProduct  = MaxHealthProduct.MAXMED
#     mapped_network_tier: Optional[str]     = None   # e.g. "Silver Premium"
#     # ── Debug / confidence ───────────────────────────────────
#     raw_text_snippet:    Optional[str]     = None
#     confidence_scores:   dict[str, float] = field(default_factory=dict)
#     low_confidence_fields: list[str]      = field(default_factory=list)
#     source:              str              = "tob"   # "tob" | "questionnaire"

#     # ── Computed properties ──────────────────────────────────

#     @property
#     def regulator(self) -> RegulatorType:
#         if self.location and self.location.strip().lower() in DUBAI_LOCATIONS:
#             return RegulatorType.DHA
#         return RegulatorType.DOH

#     @property
#     def policy_holder_type(self) -> PolicyHolderType:
#         c, e = self.member_count, self.employee_count
#         if c <= 1:
#             return PolicyHolderType.INDIVIDUAL
#         if 3 <= c <= 9:
#             if self.tpa and "mgn" in self.tpa.lower():
#                 return PolicyHolderType.MICRO_GROUP_MGN
#             return PolicyHolderType.MICRO_GROUP
#         if 10 <= c <= 300:
#             if e >= 10 or c >= 30:
#                 return PolicyHolderType.SME_GROUP_LARGE
#             return PolicyHolderType.SME_GROUP_SMALL
#         logger.warning("member_count %d exceeds SME ceiling (300). Manual review.", c)
#         return PolicyHolderType.SME_GROUP_LARGE

#     def flag_low_confidence(self, threshold: float = 0.6) -> None:
#         self.low_confidence_fields = [
#             f for f, s in self.confidence_scores.items() if s < threshold
#         ]


# @dataclass
# class PlanRecommendation:
#     plan_id:              str
#     plan_name:            str
#     network:              str
#     network_tier:         str
#     maxhealth_product:    MaxHealthProduct
#     regulator:            RegulatorType
#     policy_holder_type:   PolicyHolderType
#     score:                float
#     rationale:            str
#     api_raw:              Optional[dict] = None    # raw API response payload


# @dataclass
# class PlanRecommendationResponse:
#     profile:                 ExtractedTOBProfile
#     recommendations:         list[PlanRecommendation]
#     low_confidence_fields:   list[str]
#     clarification_needed:    bool
#     clarification_questions: list[str]


# # ============================================================
# # SECTION 4 – MAXHEALTH PRODUCT & CLAIM HANDLER RESOLVER
# # ============================================================

# class MaxHealthProductResolver:
#     """
#     Determines MaxHealth product line and default claim handler
#     purely from member count + TPA / insurer names extracted from TOB.

#     Rules (in priority order):
#       1. count == 1                          → Maxwell   (claim handler: Mednet)
#       2. TPA/insurer matches Maxflex list    → Maxflex   (claim handler: Neuron)
#       3. TPA/insurer matches Maxglobal list  → Maxglobal (claim handler: Neuron)
#       4. Everything else                     → Maxmed    (claim handler: Mednet)
#     """

#     @staticmethod
#     def resolve(
#         member_count: int,
#         tpa: Optional[str],
#         insurer: Optional[str],
#     ) -> tuple[MaxHealthProduct, str]:
#         """Returns (MaxHealthProduct, claim_handler_name)."""

#         # Rule 1 – individual
#         if member_count <= 1:
#             product = MaxHealthProduct.MAXWELL
#             return product, DEFAULT_CLAIM_HANDLER[product]

#         combined = " ".join(filter(None, [tpa, insurer])).lower()

#         # Rule 2 – Maxflex
#         if any(kw in combined for kw in MAXFLEX_KEYWORDS):
#             product = MaxHealthProduct.MAXFLEX
#             return product, DEFAULT_CLAIM_HANDLER[product]

#         # Rule 3 – Maxglobal
#         if any(kw in combined for kw in MAXGLOBAL_KEYWORDS):
#             product = MaxHealthProduct.MAXGLOBAL
#             return product, DEFAULT_CLAIM_HANDLER[product]

#         # Rule 4 – default Maxmed
#         return MaxHealthProduct.MAXMED, DEFAULT_CLAIM_HANDLER[MaxHealthProduct.MAXMED]


# # ============================================================
# # SECTION 5 – NETWORK MAPPING ENGINE
# # ============================================================

# class NetworkMappingEngine:
#     """
#     Given the TPA and raw network code from the TOB,
#     looks up the RECOMMENDATION_MAP to find the equivalent
#     network tiers for Mednet / NAS / Neuron.

#     Returns a dict like {"Mednet": "Silver Premium", "NAS": "GN", "Neuron": "GN+"}
#     or empty dict if no mapping found.
#     """

#     @staticmethod
#     def _normalise(s: str) -> str:
#         return s.strip().lower()

#     @classmethod
#     def lookup(
#         cls,
#         tpa: Optional[str],
#         network_code: Optional[str],
#     ) -> dict[str, str]:
#         if not tpa or not network_code:
#             return {}

#         tpa_norm  = cls._normalise(tpa)
#         code_norm = cls._normalise(network_code)

#         for map_key, codes in RECOMMENDATION_MAP.items():
#             if cls._normalise(map_key) == tpa_norm or tpa_norm in cls._normalise(map_key):
#                 for code_key, tiers in codes.items():
#                     if cls._normalise(code_key) == code_norm:
#                         logger.info(
#                             "Mapping found: TPA=%s | code=%s → %s", tpa, network_code, tiers
#                         )
#                         return tiers
#         logger.warning(
#             "No mapping found for TPA=%s / network_code=%s", tpa, network_code
#         )
#         return {}


# # ============================================================
# # SECTION 6 – MAXHEALTH PLAN API CLIENT
# # ============================================================

# class MaxHealthPlanAPIClient:
#     """
#     Calls https://api-prod.maxhealth.ae/api/plan/get-for-recommendation
#     to fetch live plan recommendations.

#     Params sent (adjust to actual API contract once confirmed):
#       - network      : e.g. "Mednet"
#       - networkTier  : e.g. "Silver Premium"
#       - regulator    : "DHA" | "DOH"
#       - policyType   : PolicyHolderType value
#       - product      : MaxHealthProduct value
#     """

#     BASE_URL = MAXHEALTH_PLAN_API

#     @classmethod
#     def fetch(
#         cls,
#         network: str,
#         network_tier: str,
#         regulator: RegulatorType,
#         policy_type: PolicyHolderType,
#         product: MaxHealthProduct,
#         timeout: int = 10,
#     ) -> list[dict]:
#         params = {
#             "network":     network,
#             "networkTier": network_tier,
#             "regulator":   regulator.value,
#             "policyType":  policy_type.value,
#             "product":     product.value,
#         }
#         url = cls.BASE_URL + "?" + urllib.parse.urlencode(params)
#         logger.info("Calling MaxHealth Plan API: %s", url)
#         try:
#             req = urllib.request.Request(url, headers={"Accept": "application/json"})
#             with urllib.request.urlopen(req, timeout=timeout) as resp:
#                 body = resp.read().decode()
#                 data = json.loads(body)
#                 # API may return list or {"data": [...]} – handle both
#                 if isinstance(data, list):
#                     return data
#                 if isinstance(data, dict):
#                     return data.get("data", data.get("plans", [data]))
#                 return []
#         except Exception as exc:
#             logger.error("MaxHealth Plan API call failed: %s", exc)
#             return []

#     @classmethod
#     def fetch_all_networks(
#         cls,
#         mapped_tiers: dict[str, str],   # {"Mednet": "Silver Premium", "NAS": "GN", ...}
#         regulator: RegulatorType,
#         policy_type: PolicyHolderType,
#         product: MaxHealthProduct,
#     ) -> list[dict]:
#         """Fetch plans for all mapped network tiers and merge results."""
#         all_plans: list[dict] = []
#         seen_ids: set = set()
#         for network_name, tier in mapped_tiers.items():
#             plans = cls.fetch(network_name, tier, regulator, policy_type, product)
#             for plan in plans:
#                 pid = plan.get("id") or plan.get("planId") or str(plan)
#                 if pid not in seen_ids:
#                     seen_ids.add(pid)
#                     plan["_matched_network"] = network_name
#                     plan["_matched_tier"]    = tier
#                     all_plans.append(plan)
#         return all_plans


# # ============================================================
# # SECTION 7 – TOB INGESTION ENGINE
# # ============================================================

# class TOBDetector:
#     @staticmethod
#     def detect(file_bytes: bytes, filename: str = "") -> TOBFileType:
#         if not filename.lower().endswith(".pdf"):
#             return TOBFileType.UNKNOWN
#         if not file_bytes.startswith(b"%PDF"):
#             return TOBFileType.UNKNOWN
#         header = file_bytes[:4096]
#         if b"/Encrypt" in header:
#             return TOBFileType.ENCRYPTED_PDF
#         try:
#             import fitz
#             doc = fitz.open(stream=file_bytes, filetype="pdf")
#             text = "".join(p.get_text() for p in doc)
#             doc.close()
#             return TOBFileType.TEXT_PDF if len(text.strip()) > 100 else TOBFileType.IMAGE_PDF
#         except Exception as exc:
#             logger.error("PDF type detection failed: %s", exc)
#             return TOBFileType.IMAGE_PDF


# class TextPDFExtractor:
#     def extract_raw_text(self, file_bytes: bytes) -> str:
#         import fitz
#         doc = fitz.open(stream=file_bytes, filetype="pdf")
#         text = "\n".join(p.get_text() for p in doc)
#         doc.close()
#         return text

#     def extract_profile(self, file_bytes: bytes, llm_client: "LLMClient") -> ExtractedTOBProfile:
#         raw = self.extract_raw_text(file_bytes)
#         profile = llm_client.extract_from_text(raw)
#         profile.raw_text_snippet = raw[:500]
#         return profile


# class ImagePDFExtractor:
#     def _pdf_to_images_b64(self, file_bytes: bytes) -> list[str]:
#         import fitz
#         try:
#             doc = fitz.open(stream=file_bytes, filetype="pdf")
#         except Exception as exc:
#             raise ValueError(f"Cannot open PDF for rendering: {exc}") from exc
#         images: list[str] = []
#         try:
#             for page in doc:
#                 pix = page.get_pixmap(dpi=200)
#                 images.append(base64.b64encode(pix.tobytes("png")).decode())
#         finally:
#             doc.close()
#         if not images:
#             raise ValueError("PDF has no renderable pages.")
#         return images

#     def extract_profile(self, file_bytes: bytes, llm_client: "LLMClient") -> ExtractedTOBProfile:
#         imgs = self._pdf_to_images_b64(file_bytes)
#         return llm_client.extract_from_images(imgs)


# class EncryptedPDFExtractor:
#     def extract_profile(
#         self, file_bytes: bytes, password: Optional[str], llm_client: "LLMClient"
#     ) -> ExtractedTOBProfile:
#         if not password:
#             raise ValueError("TOB is encrypted. Please provide the PDF password.")
#         import fitz
#         doc = fitz.open(stream=file_bytes, filetype="pdf")
#         if not doc.authenticate(password):
#             raise ValueError("Incorrect password for encrypted TOB.")
#         buf = io.BytesIO()
#         doc.save(buf)
#         doc.close()
#         dec = buf.getvalue()
#         ftype = TOBDetector.detect(dec, "decrypted.pdf")
#         if ftype == TOBFileType.TEXT_PDF:
#             return TextPDFExtractor().extract_profile(dec, llm_client)
#         return ImagePDFExtractor().extract_profile(dec, llm_client)


# class TOBIngestionEngine:
#     def __init__(self, llm_client: "LLMClient"):
#         self.llm_client = llm_client

#     def process(
#         self,
#         file_bytes:     bytes,
#         filename:       str,
#         member_count:   int,
#         employee_count: int,
#         location:       str,
#         password:       Optional[str] = None,
#     ) -> ExtractedTOBProfile:
#         ftype = TOBDetector.detect(file_bytes, filename)
#         logger.info("TOB file type detected: %s", ftype)

#         if ftype == TOBFileType.TEXT_PDF:
#             profile = TextPDFExtractor().extract_profile(file_bytes, self.llm_client)
#         elif ftype == TOBFileType.IMAGE_PDF:
#             profile = ImagePDFExtractor().extract_profile(file_bytes, self.llm_client)
#         elif ftype == TOBFileType.ENCRYPTED_PDF:
#             profile = EncryptedPDFExtractor().extract_profile(file_bytes, password, self.llm_client)
#         else:
#             raise ValueError(f"Unsupported file format: {filename}")

#         # Inject frontend-supplied fields
#         profile.member_count   = member_count
#         profile.employee_count = employee_count
#         profile.location       = location
#         profile.source         = "tob"

#         # ── Resolve MaxHealth product + default claim handler ──────────────
#         product, default_handler = MaxHealthProductResolver.resolve(
#             member_count = member_count,
#             tpa          = profile.tpa,
#             insurer      = profile.product_logo_text,
#         )
#         profile.maxhealth_product = product
#         # Only set claim_handler from default if LLM didn't find one in TOB
#         if not profile.claim_handler:
#             profile.claim_handler = default_handler

#         # ── Resolve mapped network tier from mapping table ─────────────────
#         # Use TPA as primary lookup key (most reliable)
#         # network_code comes from LLM extraction (e.g. "Exclusive N2", "N3")
#         mapped = NetworkMappingEngine.lookup(profile.tpa, profile.network_code)
#         if mapped:
#             # Pick the tier for the default claim handler network
#             handler_net = profile.claim_handler   # e.g. "Mednet"
#             profile.mapped_network_tier = mapped.get(handler_net)

#         profile.flag_low_confidence(threshold=0.6)
#         return profile


# # ============================================================
# # SECTION 8 – LLM CLIENT ABSTRACTION
# # ============================================================

# class LLMClient(ABC):

#     EXTRACTION_SYSTEM_PROMPT = """
# You are an expert UAE insurance TOB (Table of Benefits) document analyzer.
# Extract the following fields and return ONLY a valid JSON object. No markdown, no explanation.

# {
#   "product_name": "<branded product name e.g. DubaiCare, SmartCare, Daman Basic — NOT generic titles like Group Medical Insurance>",
#   "product_logo_text": "<exact insurer/brand text in logo or header e.g. DubaiCare, AXA, Daman, Dubai Insurance>",
#   "network": "<MUST be exactly one of: Nas, Neuron, Mednet, Maxnet, or Unknown>",
#   "network_code": "<raw network code exactly as written in the Network row e.g. Exclusive N2, N3, GN, RN, Gold — or null>",
#   "tpa": "<Third Party Administrator name e.g. Dubai Care, NGI, Nextcare, Neuron — or null>",
#   "claim_handler": "<Claims handler name if explicitly stated in document — or null>",
#   "confidence_scores": {
#     "product_name": <0.0-1.0>,
#     "network": <0.0-1.0>,
#     "tpa": <0.0-1.0>
#   }
# }

# CRITICAL RULES:

# PRODUCT NAME:
# - Look for the BRANDED product name in the header/logo (top of page 1).
# - DubaiCare, SmartCare, Daman Basic, Bupa Essential are product names.
# - "Group Medical Insurance" or "Medical Quotation" are document types — NOT product names, ignore them.
# - If logo says "DubaiCare" → product_name = "DubaiCare", product_logo_text = "Dubai Insurance".

# NETWORK:
# - Valid values ONLY: Nas, Neuron, Mednet, Maxnet, Unknown.
# - Find the "Network:" row in the benefits table. Copy the EXACT value into network_code.
# - If network_code is a tier code like "Exclusive N2", "N3", "GN", "RN", "Gold" etc.:
#     → network = "Unknown" (these are proprietary tiers, not standard networks)
# - Only set network = Nas/Neuron/Mednet/Maxnet if EXACTLY that word appears in the Network row.
# - Confidence: 1.0 = exact match, 0.3 = proprietary code found (Unknown), 0.0 = not found.

# TPA:
# - Find the "TPA:" row. Common values: Dubai Care, NGI, Nextcare, Neuron, Mednet.
# - Confidence 1.0 if found in a labeled TPA row.

# CLAIM HANDLER:
# - Look for "Claims Handler:", "Administered by:", "Claim managed by:" — copy the value.
# - If not found, set null (the system will apply a default).
# """

#     @abstractmethod
#     def extract_from_text(self, raw_text: str) -> ExtractedTOBProfile:
#         pass

#     @abstractmethod
#     def extract_from_images(self, images_b64: list[str]) -> ExtractedTOBProfile:
#         pass

#     def _parse_llm_json(self, raw_response: str) -> ExtractedTOBProfile:
#         clean = re.sub(r"```(?:json)?|```", "", raw_response).strip()
#         try:
#             data = json.loads(clean)
#         except json.JSONDecodeError as exc:
#             logger.error("LLM returned invalid JSON: %s | Raw: %s", exc, raw_response[:300])
#             return ExtractedTOBProfile()

#         # Resolve standard network
#         network_raw = (data.get("network") or "").strip()
#         network = Network.UNKNOWN
#         for net in Network:
#             if net.value.lower() == network_raw.lower():
#                 network = net
#                 break

#         return ExtractedTOBProfile(
#             product_name      = data.get("product_name"),
#             product_logo_text = data.get("product_logo_text"),
#             network           = network,
#             network_code      = data.get("network_code"),
#             tpa               = data.get("tpa"),
#             claim_handler     = data.get("claim_handler"),
#             confidence_scores = data.get("confidence_scores", {}),
#         )


# class OpenAILLMClient(LLMClient):
#     def __init__(self, api_key: str, model: str = "gpt-4o"):
#         try:
#             from openai import OpenAI
#             self.client = OpenAI(api_key=api_key)
#             self.model  = model
#         except ImportError:
#             raise RuntimeError("Run: pip install openai")

#     def extract_from_text(self, raw_text: str) -> ExtractedTOBProfile:
#         resp = self.client.chat.completions.create(
#             model    = self.model,
#             messages = [
#                 {"role": "system", "content": self.EXTRACTION_SYSTEM_PROMPT},
#                 {"role": "user",   "content": f"Extract from this TOB:\n\n{raw_text[:8000]}"},
#             ],
#             response_format={"type": "json_object"},
#         )
#         return self._parse_llm_json(resp.choices[0].message.content)

#     def extract_from_images(self, images_b64: list[str]) -> ExtractedTOBProfile:
#         content: list[dict] = [{"type": "text", "text": "Extract insurance TOB fields from these pages."}]
#         for img in images_b64[:5]:
#             content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}"}})
#         resp = self.client.chat.completions.create(
#             model    = self.model,
#             messages = [
#                 {"role": "system", "content": self.EXTRACTION_SYSTEM_PROMPT},
#                 {"role": "user",   "content": content},
#             ],
#             response_format={"type": "json_object"},
#         )
#         return self._parse_llm_json(resp.choices[0].message.content)


# class AnthropicLLMClient(LLMClient):
#     def __init__(self, api_key: str, model: str = "claude-opus-4-5"):
#         try:
#             import anthropic
#             self.client = anthropic.Anthropic(api_key=api_key)
#             self.model  = model
#         except ImportError:
#             raise RuntimeError("Run: pip install anthropic")

#     def extract_from_text(self, raw_text: str) -> ExtractedTOBProfile:
#         resp = self.client.messages.create(
#             model=self.model, max_tokens=1024,
#             system=self.EXTRACTION_SYSTEM_PROMPT,
#             messages=[{"role": "user", "content": f"Extract from this TOB:\n\n{raw_text[:8000]}"}],
#         )
#         return self._parse_llm_json(resp.content[0].text)

#     def extract_from_images(self, images_b64: list[str]) -> ExtractedTOBProfile:
#         content: list[dict] = [{"type": "text", "text": "Extract TOB fields from these images."}]
#         for img in images_b64[:5]:
#             content.append({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": img}})
#         resp = self.client.messages.create(
#             model=self.model, max_tokens=1024,
#             system=self.EXTRACTION_SYSTEM_PROMPT,
#             messages=[{"role": "user", "content": content}],
#         )
#         return self._parse_llm_json(resp.content[0].text)


# # ============================================================
# # SECTION 9 – PLAN RECOMMENDATION SERVICE
# # ============================================================

# class PlanRecommendationService:
#     """
#     Top-level service. Called by BotOrchestrator.
#     Flow:
#       1. Ingest TOB → ExtractedTOBProfile
#       2. Resolve MaxHealth product + claim handler
#       3. Map TOB network code → standard tier via RECOMMENDATION_MAP
#       4. Call MaxHealth Plan API for each mapped tier
#       5. Return ranked recommendations + clarification if needed
#     """

#     CLARIFICATION_TEMPLATES: dict[str, str] = {
#         "network":      "I couldn't clearly identify the network from your TOB. "
#                         "Could you confirm whether it's Nas, Neuron, Mednet, or Maxnet?",
#         "tpa":          "The TPA (Third Party Administrator) wasn't clearly visible. "
#                         "Could you tell me who manages your claims?",
#         "product_name": "The product name wasn't clear. "
#                         "Could you confirm the insurance product name from your TOB?",
#     }

#     def __init__(self, ingestion_engine: TOBIngestionEngine):
#         self.ingestion   = ingestion_engine
#         self.mapping_eng = NetworkMappingEngine()
#         self.api_client  = MaxHealthPlanAPIClient()

#     def process_tob(
#         self,
#         file_bytes:     bytes,
#         filename:       str,
#         member_count:   int,
#         employee_count: int,
#         location:       str,
#         password:       Optional[str] = None,
#     ) -> PlanRecommendationResponse:

#         # ── Step 1: Ingest & extract ───────────────────────────────────────
#         profile = self.ingestion.process(
#             file_bytes=file_bytes, filename=filename,
#             member_count=member_count, employee_count=employee_count,
#             location=location, password=password,
#         )

#         logger.info(
#             "TOB extracted | product=%s | logo=%s | network=%s | code=%s | "
#             "tpa=%s | claim_handler=%s | maxhealth_product=%s | "
#             "members=%d | location=%s | regulator=%s | policy_type=%s",
#             profile.product_name, profile.product_logo_text,
#             profile.network.value, profile.network_code,
#             profile.tpa, profile.claim_handler,
#             profile.maxhealth_product.value,
#             profile.member_count, profile.location,
#             profile.regulator.value, profile.policy_holder_type.value,
#         )

#         # ── Step 2: Build clarification questions ─────────────────────────
#         questions = [
#             self.CLARIFICATION_TEMPLATES[f]
#             for f in profile.low_confidence_fields
#             if f in self.CLARIFICATION_TEMPLATES
#         ]

#         # ── Step 3: Resolve all mapped tiers from mapping table ───────────
#         mapped_tiers = NetworkMappingEngine.lookup(profile.tpa, profile.network_code)

#         # ── Step 4: Fetch from MaxHealth Plan API ─────────────────────────
#         recommendations: list[PlanRecommendation] = []
#         if mapped_tiers:
#             raw_plans = self.api_client.fetch_all_networks(
#                 mapped_tiers = mapped_tiers,
#                 regulator    = profile.regulator,
#                 policy_type  = profile.policy_holder_type,
#                 product      = profile.maxhealth_product,
#             )
#             for raw in raw_plans:
#                 recommendations.append(PlanRecommendation(
#                     plan_id           = str(raw.get("id") or raw.get("planId", "N/A")),
#                     plan_name         = raw.get("name") or raw.get("planName", "Unknown Plan"),
#                     network           = raw.get("_matched_network", ""),
#                     network_tier      = raw.get("_matched_tier", ""),
#                     maxhealth_product = profile.maxhealth_product,
#                     regulator         = profile.regulator,
#                     policy_holder_type= profile.policy_holder_type,
#                     score             = float(raw.get("score", 0.8)),
#                     rationale         = (
#                         f"Matched via {profile.tpa} / {profile.network_code} → "
#                         f"{raw.get('_matched_network')} {raw.get('_matched_tier')}. "
#                         f"Regulator: {profile.regulator.value}. "
#                         f"Policy type: {profile.policy_holder_type.value}."
#                     ),
#                     api_raw           = raw,
#                 ))
#         else:
#             logger.warning(
#                 "No mapping found for TPA=%s / code=%s — no API call made.",
#                 profile.tpa, profile.network_code,
#             )

#         return PlanRecommendationResponse(
#             profile                 = profile,
#             recommendations         = recommendations,
#             low_confidence_fields   = profile.low_confidence_fields,
#             clarification_needed    = len(questions) > 0,
#             clarification_questions = questions,
#         )

#     def apply_clarifications(
#         self,
#         profile:        ExtractedTOBProfile,
#         clarifications: dict[str, str],
#     ) -> PlanRecommendationResponse:
#         """Merge user answers into profile and re-run."""
#         if "network" in clarifications:
#             for net in Network:
#                 if net.value.lower() == clarifications["network"].strip().lower():
#                     profile.network = net
#                     profile.confidence_scores["network"] = 1.0
#         if "tpa" in clarifications:
#             profile.tpa = clarifications["tpa"]
#             profile.confidence_scores["tpa"] = 1.0
#         if "product_name" in clarifications:
#             profile.product_name = clarifications["product_name"]
#             profile.confidence_scores["product_name"] = 1.0
#         profile.flag_low_confidence()

#         mapped_tiers = NetworkMappingEngine.lookup(profile.tpa, profile.network_code)
#         raw_plans = self.api_client.fetch_all_networks(
#             mapped_tiers, profile.regulator,
#             profile.policy_holder_type, profile.maxhealth_product,
#         ) if mapped_tiers else []

#         recommendations = [
#             PlanRecommendation(
#                 plan_id=str(r.get("id","N/A")), plan_name=r.get("name","Unknown Plan"),
#                 network=r.get("_matched_network",""), network_tier=r.get("_matched_tier",""),
#                 maxhealth_product=profile.maxhealth_product, regulator=profile.regulator,
#                 policy_holder_type=profile.policy_holder_type,
#                 score=float(r.get("score",0.8)),
#                 rationale=f"Post-clarification match via {profile.tpa}/{profile.network_code}",
#                 api_raw=r,
#             ) for r in raw_plans
#         ]
#         return PlanRecommendationResponse(
#             profile=profile, recommendations=recommendations,
#             low_confidence_fields=profile.low_confidence_fields,
#             clarification_needed=False, clarification_questions=[],
#         )


# # ============================================================
# # SECTION 10 – SERVICE PLUGIN INTERFACE (for BotOrchestrator)
# # ============================================================

# class ServicePlugin(ABC):
#     @abstractmethod
#     def can_handle(self, intent: str) -> bool: pass
#     @abstractmethod
#     def execute(self, context: dict, params: dict) -> Any: pass
#     @abstractmethod
#     def required_portals(self) -> list[str]: pass


# class PlanRecommendationPlugin(ServicePlugin):
#     INTENTS = {"plan recommendation", "recommend plan", "tob upload", "plan rec"}

#     def __init__(self, service: PlanRecommendationService):
#         self.service = service

#     def can_handle(self, intent: str) -> bool:
#         return any(kw in intent.lower() for kw in self.INTENTS)

#     def execute(self, context: dict, params: dict) -> PlanRecommendationResponse:
#         return self.service.process_tob(
#             file_bytes=params["file_bytes"], filename=params["filename"],
#             member_count=params["member_count"], employee_count=params["employee_count"],
#             location=params["location"], password=params.get("password"),
#         )

#     def required_portals(self) -> list[str]:
#         return ["broker_portal"]


# # ============================================================
# # SECTION 11 – PORTAL CONNECTOR INTERFACE
# # ============================================================

# class PortalConnector(ABC):
#     schema_name: str = ""
#     @abstractmethod
#     def query(self, sql: str, params: tuple = ()) -> list[dict]: pass


# class BrokerPortalConnector(PortalConnector):
#     schema_name = "broker_portal"
#     def __init__(self, connection_string: str):
#         self._conn_str = connection_string
#         self._conn: Any = None
#     def _connect(self):
#         if not self._conn:
#             import pyodbc
#             self._conn = pyodbc.connect(self._conn_str)
#     def query(self, sql: str, params: tuple = ()) -> list[dict]:
#         self._connect()
#         cur = self._conn.cursor()
#         cur.execute(sql, params)
#         cols = [c[0] for c in cur.description]
#         return [dict(zip(cols, row)) for row in cur.fetchall()]


# class PostgreSQLPortalConnector(PortalConnector):
#     def __init__(self, dsn: str, schema_name: str):
#         self.schema_name = schema_name
#         self._dsn = dsn
#         self._conn: Any = None
#     def _connect(self):
#         if not self._conn:
#             import psycopg2, psycopg2.extras
#             self._conn = psycopg2.connect(self._dsn)
#     def query(self, sql: str, params: tuple = ()) -> list[dict]:
#         self._connect()
#         import psycopg2.extras
#         with self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
#             cur.execute(sql, params)
#             return [dict(r) for r in cur.fetchall()]


# class DataAbstractionLayer:
#     def __init__(self):
#         self.connectors: dict[str, PortalConnector] = {}
#     def register(self, connector: PortalConnector) -> None:
#         self.connectors[connector.schema_name] = connector
#     def query(self, portal: str, sql: str, params: tuple = ()) -> list[dict]:
#         if portal not in self.connectors:
#             raise KeyError(f"No connector for portal: '{portal}'")
#         return self.connectors[portal].query(sql, params)


# # ============================================================
# # SECTION 12 – FACTORY
# # ============================================================

# def build_plan_recommendation_service(llm_client: LLMClient) -> PlanRecommendationService:
#     """Wire up and return the service. Plan data comes from MaxHealth API, not static catalogue."""
#     ingestion = TOBIngestionEngine(llm_client=llm_client)
#     return PlanRecommendationService(ingestion_engine=ingestion)


# # ============================================================
# # SECTION 13 – SMOKE TEST
# # ============================================================

# if __name__ == "__main__":
#     import os, sys
#     from dotenv import load_dotenv

#     load_dotenv()
#     logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(name)s | %(message)s")

#     # ── Locate DIN TOB PDF ────────────────────────────────────────────────
#     _script_dir = Path(__file__).parent
#     _candidates = [
#         _script_dir / "DIN - DubaiCare.pdf",
#         _script_dir.parent / "DIN - DubaiCare.pdf",
#     ]
#     _tob_path: Optional[Path] = None
#     for _c in _candidates:
#         if _c.exists():
#             _tob_path = _c
#             break

#     if _tob_path is None:
#         print("ERROR: 'DIN - DubaiCare.pdf' not found. Searched:\n" +
#               "\n".join(f"  {c}" for c in _candidates))
#         sys.exit(1)

#     logger.info("Loading TOB: %s", _tob_path)
#     tob_bytes = _tob_path.read_bytes()

#     # ── LLM client ────────────────────────────────────────────────────────
#     _api_key = os.getenv("OPENAI_API_KEY")
#     if not _api_key:
#         print("ERROR: OPENAI_API_KEY not set in .env")
#         sys.exit(1)
#     llm = OpenAILLMClient(api_key=_api_key)

#     # ── Run ───────────────────────────────────────────────────────────────
#     service = build_plan_recommendation_service(llm)
#     result  = service.process_tob(
#         file_bytes     = tob_bytes,
#         filename       = _tob_path.name,
#         member_count   = 15,
#         employee_count = 12,
#         location       = "Dubai",
#     )

#     # ── Print ─────────────────────────────────────────────────────────────
#     W = 64
#     p = result.profile
#     print("\n" + "=" * W)
#     print("TOB EXTRACTION")
#     print("=" * W)
#     print(f"  File            : {_tob_path.name}")
#     print(f"  Product name    : {p.product_name}")
#     print(f"  Logo / insurer  : {p.product_logo_text}")
#     print(f"  TPA             : {p.tpa}")
#     print(f"  Claim handler   : {p.claim_handler}")
#     print(f"  Network (std)   : {p.network.value}")
#     print(f"  Network code    : {p.network_code}")
#     print(f"  Mapped tier     : {p.mapped_network_tier}")
#     print(f"  MaxHealth prod  : {p.maxhealth_product.value}")
#     print(f"  Location        : {p.location}  →  {p.regulator.value}")
#     print(f"  Members         : {p.member_count}  (employees: {p.employee_count})")
#     print(f"  Policy type     : {p.policy_holder_type.value}")
#     print(f"  Confidence      : { {k: f'{v:.0%}' for k,v in p.confidence_scores.items()} }")

#     # ── Mapping table result ──────────────────────────────────────────────
#     mapped = NetworkMappingEngine.lookup(p.tpa, p.network_code)
#     print(f"\n  Mapping table result for TPA='{p.tpa}' / code='{p.network_code}':")
#     if mapped:
#         for net, tier in mapped.items():
#             print(f"    {net:10s} → {tier}")
#     else:
#         print("    (no mapping found)")

#     # ── Clarifications ────────────────────────────────────────────────────
#     if result.clarification_needed:
#         print("\n  Clarification questions:")
#         for q in result.clarification_questions:
#             print(f"    ? {q}")
#     else:
#         print("\n  No clarification needed.")

#     # ── API recommendations ───────────────────────────────────────────────
#     print(f"\n  MaxHealth API recommendations ({len(result.recommendations)}):")
#     if result.recommendations:
#         for i, rec in enumerate(result.recommendations, 1):
#             print(f"  {i}. {rec.plan_name}")
#             print(f"       Network: {rec.network} {rec.network_tier}  |  {rec.regulator.value}  |  {rec.maxhealth_product.value}")
#             print(f"       {rec.rationale}")
#     else:
#         print("  (none – mapping not found or API unavailable)")
#     print("=" * W + "\n")



5
"""
============================================================
TOB PLAN RECOMMENDATION SERVICE - FIXED VERSION
============================================================
Key fixes:
1. Improved TPA/network code normalization for fuzzy matching
2. Changed API from GET with query params to POST with JSON body
3. Enhanced LLM prompt to extract correct product name
4. Better handling of "DubaiCare" vs "Dubai Care" variations
============================================================
"""

from __future__ import annotations

import base64
import io
import json
import logging
import re
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)


# ============================================================
# SECTION 1 – ENUMERATIONS & CONSTANTS
# ============================================================

class Network(str, Enum):
    NAS     = "Nas"
    NEURON  = "Neuron"
    MEDNET  = "Mednet"
    MAXNET  = "Maxnet"
    UNKNOWN = "Unknown"

class RegulatorType(str, Enum):
    DHA = "DHA"   # Dubai Health Authority – Dubai only
    DOH = "DOH"   # Department of Health   – all other locations

class PolicyHolderType(str, Enum):
    SME_GROUP_SMALL = "SME_GROUP_SMALL"   # 10–300 members, min 3 employees
    SME_GROUP_LARGE = "SME_GROUP_LARGE"   # 10–300 members, min 10 emp OR 30 members
    MICRO_GROUP_MGN = "MICRO_GROUP_MGN"
    MICRO_GROUP     = "MICRO_GROUP"       # 3–9 members
    INDIVIDUAL      = "INDIVIDUAL"        # 1 member

class MaxHealthProduct(str, Enum):
    """
    MaxHealth's three product lines.
    Determined from TOB insurer / TPA name — NOT from LLM guessing.
    """
    MAXFLEX   = "Maxflex"    # Bupa, Allianz, Cigna Flex
    MAXGLOBAL = "Maxglobal"  # Cigna SmartCare, April International
    MAXWELL   = "Maxwell"    # Individual (count = 1)
    MAXMED    = "Maxmed"     # All others (default)

class TOBFileType(str, Enum):
    TEXT_PDF      = "text_pdf"
    IMAGE_PDF     = "image_pdf"
    ENCRYPTED_PDF = "encrypted_pdf"
    UNKNOWN       = "unknown"

# Dubai location identifiers – extend as needed
DUBAI_LOCATIONS = {
    "dubai", "dxb", "dubai emirate", "jumeirah", "deira",
    "bur dubai", "downtown dubai",
}

# ── MaxHealth product classification rules ───────────────────────────────────
# Key = lowercase substring to match in insurer or TPA name
MAXFLEX_KEYWORDS   = {"bupa", "allianz", "cigna flex"}
MAXGLOBAL_KEYWORDS = {"cigna smartcare", "cigna smart care", "april international", "april"}

# ── Claim handler defaults per MaxHealth product ────────────────────────────
DEFAULT_CLAIM_HANDLER: dict[MaxHealthProduct, str] = {
    MaxHealthProduct.MAXFLEX:   "Neuron",
    MaxHealthProduct.MAXGLOBAL: "Neuron",
    MaxHealthProduct.MAXWELL:   "Mednet",
    MaxHealthProduct.MAXMED:    "Mednet",
}

# ── Network keyword scan for standard networks ───────────────────────────────
NETWORK_KEYWORDS: dict[Network, list[str]] = {
    Network.NAS:    ["nas", "nas network", "national"],
    Network.NEURON: ["neuron"],
    Network.MEDNET: ["mednet", "med net"],
    Network.MAXNET: ["maxnet", "max net"],
}

# ── MaxHealth recommendation API ─────────────────────────────────────────────
MAXHEALTH_PLAN_API = "https://api-prod.maxhealth.ae/api/plan/get-for-recommendation"


# ============================================================
# SECTION 2 – RECOMMENDATION MAPPING TABLE (FIXED)
# ============================================================

RECOMMENDATION_MAP: dict[str, dict[str, dict[str, str]]] = {
    "DubaiCare": {
        "N1":           {"Mednet": "Gold",         "NAS": "CN",  "Neuron": "CN"},
        "Exclusive N2": {"Mednet": "Silver Premium","NAS": "GN",  "Neuron": "GN+"},
        "N2":           {"Mednet": "Silver Classic","NAS": "CN",  "Neuron": "GN"},
        "N3":           {"Mednet": "Green",         "NAS": "RN",  "Neuron": "GN"},
        "N4":           {"Mednet": "Emerald",       "NAS": "SRN", "Neuron": "RN"},
    },
    "Nextcare": {
        "GN+": {"Mednet": "Gold",         "NAS": "CN",  "Neuron": "CN"},
        "GN":  {"Mednet": "Silver Premium","NAS": "GN",  "Neuron": "GN+"},
        "RNE": {"Mednet": "Silver Classic","NAS": "CN",  "Neuron": "GN"},
        "RN":  {"Mednet": "Silver Classic","NAS": "CN",  "Neuron": "GN"},
        "RN2": {"Mednet": "Green",         "NAS": "RN",  "Neuron": "GN"},
        "RN3": {"Mednet": "Emerald",       "NAS": "SRN", "Neuron": "RN"},
    },
    "Mednet (Other)": {
        "Gold":           {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Silver Premium": {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
        "Silver Classic": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Green":          {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
        "Emerald":        {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
    },
    "NAS  (Other)": {
        "CN":  {"Mednet": "Gold",    "NAS": "CN",  "Neuron": "CN"},
        "GN":  {"Mednet": "Silver Premium", "NAS": "GN", "Neuron": "GN+"},
        "RN":  {"Mednet": "Green",   "NAS": "RN",  "Neuron": "GN"},
        "SRN": {"Mednet": "Emerald", "NAS": "SRN", "Neuron": "RN"},
    },
    "Neuron  (Other)": {
        "CN":  {"Mednet": "Gold",    "NAS": "CN",  "Neuron": "CN"},
        "GN+": {"Mednet": "Silver Premium", "NAS": "GN", "Neuron": "GN+"},
        "RN":  {"Mednet": "Green",   "NAS": "RN",  "Neuron": "RN"},
        "RN1": {"Mednet": "Emerald", "NAS": "SRN", "Neuron": "RN"},
    },
    "QATAR INSURANCE COMPANY (QIC)": {
        "CN":  {"Mednet": "Gold",    "NAS": "CN",  "Neuron": "CN"},
        "GN":  {"Mednet": "Silver Premium", "NAS": "GN", "Neuron": "GN+"},
        "RN":  {"Mednet": "Green",   "NAS": "RN",  "Neuron": "GN"},
        "SRN": {"Mednet": "Emerald", "NAS": "SRN", "Neuron": "RN"},
    },
    "QIC":  {
        "CN":  {"Mednet": "Gold",    "NAS": "CN",  "Neuron": "CN"},
        "GN":  {"Mednet": "Silver Premium", "NAS": "GN", "Neuron": "GN+"},
        "RN":  {"Mednet": "Green",   "NAS": "RN",  "Neuron": "GN"},
        "SRN": {"Mednet": "Emerald", "NAS": "SRN", "Neuron": "RN"},
    },
    "Whealth": {
        "Diamond": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Ruby":    {"Mednet": "Green",           "NAS": "RN",  "Neuron": "GN"},
        "Pearl":   {"Mednet": "Emerald",         "NAS": "SRN", "Neuron": "RN"},
    },
    "Aafiya TPA": {
        "Elite":           {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Diamond":         {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Gold":            {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Edge":            {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
        "APN":             {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
        "APN Essential 2": {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
    },
    "FMC": {
        "Farid GN1":           {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Farid GN2":           {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Farid GN3":           {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
        "Farid GN4 / Standard":{"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
    },
    "Sehteq": {
        "RN2":   {"Mednet": "Green",   "NAS": "RN",  "Neuron": "GN"},
        "RN3":   {"Mednet": "Emerald", "NAS": "SRN", "Neuron": "RN"},
        "Basic": {"Mednet": "Emerald", "NAS": "SRN", "Neuron": "RN"},
    },
    "MSH": {
        "Platinum":      {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Comprehensive": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Premium":       {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Enhanced":      {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Regular":       {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
        "Essential":     {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
    },
    "Oman Insurance": {
        "Premium":           {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Comprehensive Plus": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Edge":              {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
        "Standard":          {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Signature":         {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Basic":             {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
        "Advance":           {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
    },
    "AXA Insurance": {
        "Star Plus": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "A1": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "A2": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "A3": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "A4": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "A5": {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
        "A6": {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
    },
    "GIG Gulf": {
        "Star Plus": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "A1": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "A2": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "A3": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "A4": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "A5": {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
        "A6": {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
    },
    "GIG": {
        "A1": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "A2": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "A3": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "A4": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "A5": {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
        "A6": {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
    },
    "Daman (Old Network)": {
        "Exclusive 1":    {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Al Aman 3":      {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Comprehensive 2":{"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Standard 2":     {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Comprehensive 5":{"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Essential 5":    {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Essential 6":    {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
        "Essential 8":    {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
        "Al Aseel 5":     {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
    },
    "Daman (New Network)": {
        "Royal":    {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Supreme":  {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
        "Grand":    {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
        "Key":      {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Advanced": {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
        "Primary":  {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
    },
    "Al Buhaira": {
        "Comprehensive +": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Comprehensive":   {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
        "Standard":        {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Limited":         {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
        "Restricted":      {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
    },
    "ADNIC": {
        "Amber":  {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Gold":   {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
        "Silver": {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Bronze": {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
        "Blue":   {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
    },
    "RAK Insurance": {
        "Comprehensive": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "General":       {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Standard":      {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Basic":         {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
    },
    "Al Madallah": {
        "GN+": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "GN":  {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
        "RN":  {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "RN2": {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
        "RN3": {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
    },
    "Al Khazna": {
        "Premium+": {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Premium":  {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "General":  {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Basic Plus":{"Mednet": "Green",         "NAS": "RN",  "Neuron": "GN"},
        "Basic":    {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
    },
    "Metlife": {
        "Executive":  {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Standard":   {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Limited":    {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Restricted": {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
    },
    "SAICO": {
        "Gold":    {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "Amber+":  {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
        "Amber":   {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
        "Bronze":  {"Mednet": "Silver Classic", "NAS": "CN",  "Neuron": "GN"},
        "Emerald": {"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
        "Jade":    {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
    },
    "NGI Healthnet": {
        "HN Exclusive":    {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "HN Premier":      {"Mednet": "Gold",          "NAS": "CN",  "Neuron": "CN"},
        "HN Advantage":    {"Mednet": "Silver Premium", "NAS": "GN",  "Neuron": "GN+"},
        "HN Standard Plus":{"Mednet": "Green",          "NAS": "RN",  "Neuron": "GN"},
        "HN Standard":     {"Mednet": "Emerald",        "NAS": "SRN", "Neuron": "RN"},
    },
    "NLGI Inayah": {
        "Platinum":      {"Mednet": "Gold",    "NAS": "CN",  "Neuron": "CN"},
        "Diamond":       {"Mednet": "Gold",    "NAS": "CN",  "Neuron": "CN"},
        "Gold":          {"Mednet": "Green",   "NAS": "RN",  "Neuron": "GN"},
        "Silver / Bronze":{"Mednet": "Emerald","NAS": "SRN", "Neuron": "RN"},
    },
    "New India Assurance": {
        "Platinum": {"Mednet": "Gold", "NAS": "CN", "Neuron": "CN"},
    },
    "Cigna SmartCare": {
        "SmartCare 1":    {"Neuron": "CN"},
        "SmartCare 2":    {"Neuron": "GN+"},
        "SmartCare 3":    {"Neuron": "RN"},
        "SmartCare Plan 1": {"Neuron": "CN"},
        "SmartCare Plan 2": {"Neuron": "GN+"},
        "SmartCare Plan 3": {"Neuron": "RN"},
        "Cigna Open 1":   {"Neuron": "CN"},
        "Cigna Open 2":   {"Neuron": "GN+"},
        "Cigna Open 3":   {"Neuron": "GN"},
    },
    "Cigna": {
        "SmartCare 1":    {"Neuron": "CN"},
        "SmartCare 2":    {"Neuron": "GN+"},
        "SmartCare 3":    {"Neuron": "RN"},
        "SmartCare Plan 1": {"Neuron": "CN"},
        "SmartCare Plan 2": {"Neuron": "GN+"},
        "SmartCare Plan 3": {"Neuron": "RN"},
        "Cigna Open 1":   {"Neuron": "CN"},
        "Cigna Open 2":   {"Neuron": "GN+"},
        "Cigna Open 3":   {"Neuron": "GN"},
    },
}


# ============================================================
# SECTION 3 – DATA SCHEMAS
# ============================================================

@dataclass
class ExtractedTOBProfile:
    """
    Canonical profile produced by BOTH TOB upload and Q&A (no-TOB) paths.
    The plan mapping engine only ever sees this object.
    """
    # ── LLM-extracted fields ─────────────────────────────────
    product_name:        Optional[str]     = None   # branded name e.g. DubaiCare
    product_logo_text:   Optional[str]     = None   # text in logo/header
    network:             Network           = Network.UNKNOWN
    network_code:        Optional[str]     = None   # raw code e.g. "Exclusive N2", "N3"
    tpa:                 Optional[str]     = None   # e.g. Dubai Care, Nextcare
    claim_handler:       Optional[str]     = None   # TPA/claim mgr from TOB or default
    # ── Frontend-supplied fields ─────────────────────────────
    member_count:        int               = 0
    employee_count:      int               = 0
    location:            Optional[str]     = None
    # ── Derived fields ───────────────────────────────────────
    maxhealth_product:   MaxHealthProduct  = MaxHealthProduct.MAXMED
    mapped_network_tier: Optional[str]     = None   # e.g. "Silver Premium"
    # ── Debug / confidence ───────────────────────────────────
    raw_text_snippet:    Optional[str]     = None
    confidence_scores:   dict[str, float] = field(default_factory=dict)
    low_confidence_fields: list[str]      = field(default_factory=list)
    source:              str              = "tob"   # "tob" | "questionnaire"

    # ── Computed properties ──────────────────────────────────

    @property
    def regulator(self) -> RegulatorType:
        if self.location and self.location.strip().lower() in DUBAI_LOCATIONS:
            return RegulatorType.DHA
        return RegulatorType.DOH

    @property
    def policy_holder_type(self) -> PolicyHolderType:
        c, e = self.member_count, self.employee_count
        if c <= 1:
            return PolicyHolderType.INDIVIDUAL
        if 3 <= c <= 9:
            if self.tpa and "mgn" in self.tpa.lower():
                return PolicyHolderType.MICRO_GROUP_MGN
            return PolicyHolderType.MICRO_GROUP
        if 10 <= c <= 300:
            if e >= 10 or c >= 30:
                return PolicyHolderType.SME_GROUP_LARGE
            return PolicyHolderType.SME_GROUP_SMALL
        logger.warning("member_count %d exceeds SME ceiling (300). Manual review.", c)
        return PolicyHolderType.SME_GROUP_LARGE

    def flag_low_confidence(self, threshold: float = 0.6) -> None:
        self.low_confidence_fields = [
            f for f, s in self.confidence_scores.items() if s < threshold
        ]


@dataclass
class PlanRecommendation:
    plan_id:              str
    plan_name:            str
    network:              str
    network_tier:         str
    maxhealth_product:    MaxHealthProduct
    regulator:            RegulatorType
    policy_holder_type:   PolicyHolderType
    score:                float
    rationale:            str
    api_raw:              Optional[dict] = None    # raw API response payload


@dataclass
class PlanRecommendationResponse:
    profile:                 ExtractedTOBProfile
    recommendations:         list[PlanRecommendation]
    low_confidence_fields:   list[str]
    clarification_needed:    bool
    clarification_questions: list[str]


# ============================================================
# SECTION 4 – MAXHEALTH PRODUCT & CLAIM HANDLER RESOLVER
# ============================================================

class MaxHealthProductResolver:
    """
    Determines MaxHealth product line and default claim handler
    purely from member count + TPA / insurer names extracted from TOB.
    """

    @staticmethod
    def resolve(
        member_count: int,
        tpa: Optional[str],
        insurer: Optional[str],
    ) -> tuple[MaxHealthProduct, str]:
        """Returns (MaxHealthProduct, claim_handler_name)."""

        # Rule 1 – individual
        if member_count <= 1:
            product = MaxHealthProduct.MAXWELL
            return product, DEFAULT_CLAIM_HANDLER[product]

        combined = " ".join(filter(None, [tpa, insurer])).lower()

        # Rule 2 – Maxflex
        if any(kw in combined for kw in MAXFLEX_KEYWORDS):
            product = MaxHealthProduct.MAXFLEX
            return product, DEFAULT_CLAIM_HANDLER[product]

        # Rule 3 – Maxglobal
        if any(kw in combined for kw in MAXGLOBAL_KEYWORDS):
            product = MaxHealthProduct.MAXGLOBAL
            return product, DEFAULT_CLAIM_HANDLER[product]

        # Rule 4 – default Maxmed
        return MaxHealthProduct.MAXMED, DEFAULT_CLAIM_HANDLER[MaxHealthProduct.MAXMED]


# ============================================================
# SECTION 5 – NETWORK MAPPING ENGINE (FIXED)
# ============================================================

class NetworkMappingEngine:
    """
    FIXED VERSION: Improved fuzzy matching for TPA and network codes
    
    Handles variations like:
    - "DubaiCare" vs "Dubai Care"
    - "EXCLUSIVE N2" vs "Exclusive N2"
    """

    @staticmethod
    def _normalise(s: str) -> str:
        """Normalize string: lowercase, remove spaces, remove special chars"""
        return re.sub(r'[^a-z0-9]', '', s.strip().lower())

    @classmethod
    def _fuzzy_match_tpa(cls, extracted_tpa: str, map_key: str) -> bool:
        """
        Check if extracted TPA matches a mapping table key
        
        Examples:
        - "Dubai Care" matches "DubaiCare"
        - "dubai care" matches "DubaiCare"
        - "NGI" matches "NGI Healthnet"
        """
        norm_extracted = cls._normalise(extracted_tpa)
        norm_map_key = cls._normalise(map_key)
        
        # Direct match
        if norm_extracted == norm_map_key:
            return True
        
        # One contains the other (handles "NGI" in "NGI Healthnet")
        if norm_extracted in norm_map_key or norm_map_key in norm_extracted:
            # Make sure it's significant (at least 3 chars to avoid false matches like "Al")
            if len(norm_extracted) >= 3 or len(norm_map_key) >= 3:
                return True
        
        return False
    
    @classmethod
    def _fuzzy_match_code(cls, extracted_code: str, map_code: str) -> bool:
        """
        Check if extracted network code matches a mapping table code
        
        Examples:
        - "EXCLUSIVE N2" matches "Exclusive N2"
        - "exclusive n2" matches "Exclusive N2"
        - "N2" matches "N2"
        """
        norm_extracted = cls._normalise(extracted_code)
        norm_map_code = cls._normalise(map_code)
        
        return norm_extracted == norm_map_code

    @classmethod
    def lookup(
        cls,
        tpa: Optional[str],
        network_code: Optional[str],
    ) -> dict[str, str]:
        if not tpa or not network_code:
            logger.warning("Missing TPA or network_code for lookup")
            return {}

        # Try to find matching TPA in mapping table
        for map_key, codes in RECOMMENDATION_MAP.items():
            if cls._fuzzy_match_tpa(tpa, map_key):
                logger.info(f"TPA match found: '{tpa}' → '{map_key}'")
                
                # Now find matching network code
                for code_key, tiers in codes.items():
                    if cls._fuzzy_match_code(network_code, code_key):
                        logger.info(
                            "✓ Mapping found: TPA='%s' | code='%s' → %s", 
                            tpa, network_code, tiers
                        )
                        return tiers
                
                logger.warning(
                    "TPA matched ('%s' → '%s'), but network code '%s' not found in: %s",
                    tpa, map_key, network_code, list(codes.keys())
                )
                return {}
        
        logger.warning(
            "No TPA match found for '%s' in mapping table. Available TPAs: %s",
            tpa, list(RECOMMENDATION_MAP.keys())
        )
        return {}


# ============================================================
# SECTION 6 – MAXHEALTH PLAN API CLIENT (FIXED)
# ============================================================

class MaxHealthPlanAPIClient:
    """
    FIXED VERSION: Changed from GET to POST with JSON body
    
    Calls https://api-prod.maxhealth.ae/api/plan/get-for-recommendation
    with POST request and JSON payload
    """

    BASE_URL = MAXHEALTH_PLAN_API

    @classmethod
    def fetch(
        cls,
        network: str,
        network_tier: str,
        regulator: RegulatorType,
        policy_type: PolicyHolderType,
        product: MaxHealthProduct,
        timeout: int = 10,
    ) -> list[dict]:
        """
        POST request with JSON body to MaxHealth API
        """
        # Build JSON payload
        payload = {
            "network":     network,
            "networkTier": network_tier,
            "regulator":   regulator.value,
            "policyType":  policy_type.value,
            "product":     product.value,
        }
        
        logger.info("Calling MaxHealth Plan API (POST): %s", cls.BASE_URL)
        logger.info("Payload: %s", json.dumps(payload, indent=2))
        
        try:
            # Convert payload to JSON bytes
            json_data = json.dumps(payload).encode('utf-8')
            
            # Create POST request with JSON body
            req = urllib.request.Request(
                cls.BASE_URL,
                data=json_data,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json"
                },
                method="POST"
            )
            
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode()
                data = json.loads(body)
                
                # Handle API response structure: {isSuccess, data: {items: [...]}}
                if isinstance(data, dict):
                    if data.get("isSuccess") and "data" in data:
                        items = data["data"].get("items", [])
                        logger.info("✓ API returned %d plans", len(items))
                        return items
                    elif "data" in data:
                        return data.get("data", [])
                    elif "items" in data:
                        return data["items"]
                    return [data]
                elif isinstance(data, list):
                    return data
                
                return []
                
        except urllib.error.HTTPError as exc:
            logger.error("MaxHealth Plan API HTTP error %d: %s", exc.code, exc.read().decode())
            return []
        except Exception as exc:
            logger.error("MaxHealth Plan API call failed: %s", exc)
            return []

    @classmethod
    def fetch_all_networks(
        cls,
        mapped_tiers: dict[str, str],   # {"Mednet": "Silver Premium", "NAS": "GN", ...}
        regulator: RegulatorType,
        policy_type: PolicyHolderType,
        product: MaxHealthProduct,
    ) -> list[dict]:
        """Fetch plans for all mapped network tiers and merge results."""
        all_plans: list[dict] = []
        seen_ids: set = set()
        
        for network_name, tier in mapped_tiers.items():
            logger.info("Fetching plans for %s / %s...", network_name, tier)
            plans = cls.fetch(network_name, tier, regulator, policy_type, product)
            
            for plan in plans:
                pid = plan.get("id") or plan.get("planId") or str(plan)
                if pid not in seen_ids:
                    seen_ids.add(pid)
                    plan["_matched_network"] = network_name
                    plan["_matched_tier"]    = tier
                    all_plans.append(plan)
        
        return all_plans


# ============================================================
# SECTION 7 – TOB INGESTION ENGINE
# ============================================================

class TOBDetector:
    @staticmethod
    def detect(file_bytes: bytes, filename: str = "") -> TOBFileType:
        if not filename.lower().endswith(".pdf"):
            return TOBFileType.UNKNOWN
        if not file_bytes.startswith(b"%PDF"):
            return TOBFileType.UNKNOWN
        header = file_bytes[:4096]
        if b"/Encrypt" in header:
            return TOBFileType.ENCRYPTED_PDF
        try:
            import fitz
            doc = fitz.open(stream=file_bytes, filetype="pdf")
            text = "".join(p.get_text() for p in doc)
            doc.close()
            return TOBFileType.TEXT_PDF if len(text.strip()) > 100 else TOBFileType.IMAGE_PDF
        except Exception as exc:
            logger.error("PDF type detection failed: %s", exc)
            return TOBFileType.IMAGE_PDF


class TextPDFExtractor:
    def extract_raw_text(self, file_bytes: bytes) -> str:
        import fitz
        doc = fitz.open(stream=file_bytes, filetype="pdf")
        text = "\n".join(p.get_text() for p in doc)
        doc.close()
        return text

    def extract_profile(self, file_bytes: bytes, llm_client: "LLMClient") -> ExtractedTOBProfile:
        raw = self.extract_raw_text(file_bytes)
        profile = llm_client.extract_from_text(raw)
        profile.raw_text_snippet = raw[:500]
        return profile


class ImagePDFExtractor:
    def _pdf_to_images_b64(self, file_bytes: bytes) -> list[str]:
        import fitz
        try:
            doc = fitz.open(stream=file_bytes, filetype="pdf")
        except Exception as exc:
            raise ValueError(f"Cannot open PDF for rendering: {exc}") from exc
        images: list[str] = []
        try:
            for page in doc:
                pix = page.get_pixmap(dpi=200)
                images.append(base64.b64encode(pix.tobytes("png")).decode())
        finally:
            doc.close()
        if not images:
            raise ValueError("PDF has no renderable pages.")
        return images

    def extract_profile(self, file_bytes: bytes, llm_client: "LLMClient") -> ExtractedTOBProfile:
        imgs = self._pdf_to_images_b64(file_bytes)
        return llm_client.extract_from_images(imgs)


class EncryptedPDFExtractor:
    def extract_profile(
        self, file_bytes: bytes, password: Optional[str], llm_client: "LLMClient"
    ) -> ExtractedTOBProfile:
        if not password:
            raise ValueError("TOB is encrypted. Please provide the PDF password.")
        import fitz
        doc = fitz.open(stream=file_bytes, filetype="pdf")
        if not doc.authenticate(password):
            raise ValueError("Incorrect password for encrypted TOB.")
        buf = io.BytesIO()
        doc.save(buf)
        doc.close()
        dec = buf.getvalue()
        ftype = TOBDetector.detect(dec, "decrypted.pdf")
        if ftype == TOBFileType.TEXT_PDF:
            return TextPDFExtractor().extract_profile(dec, llm_client)
        return ImagePDFExtractor().extract_profile(dec, llm_client)


class TOBIngestionEngine:
    def __init__(self, llm_client: "LLMClient"):
        self.llm_client = llm_client

    def process(
        self,
        file_bytes:     bytes,
        filename:       str,
        member_count:   int,
        employee_count: int,
        location:       str,
        password:       Optional[str] = None,
    ) -> ExtractedTOBProfile:
        ftype = TOBDetector.detect(file_bytes, filename)
        logger.info("TOB file type detected: %s", ftype)

        if ftype == TOBFileType.TEXT_PDF:
            profile = TextPDFExtractor().extract_profile(file_bytes, self.llm_client)
        elif ftype == TOBFileType.IMAGE_PDF:
            profile = ImagePDFExtractor().extract_profile(file_bytes, self.llm_client)
        elif ftype == TOBFileType.ENCRYPTED_PDF:
            profile = EncryptedPDFExtractor().extract_profile(file_bytes, password, self.llm_client)
        else:
            raise ValueError(f"Unsupported file format: {filename}")

        # Inject frontend-supplied fields
        profile.member_count   = member_count
        profile.employee_count = employee_count
        profile.location       = location
        profile.source         = "tob"

        # ── Resolve MaxHealth product + default claim handler ──────────────
        product, default_handler = MaxHealthProductResolver.resolve(
            member_count = member_count,
            tpa          = profile.tpa,
            insurer      = profile.product_logo_text,
        )
        profile.maxhealth_product = product
        # Only set claim_handler from default if LLM didn't find one in TOB
        if not profile.claim_handler:
            profile.claim_handler = default_handler

        # ── Resolve mapped network tier from mapping table ─────────────────
        mapped = NetworkMappingEngine.lookup(profile.tpa, profile.network_code)
        if mapped:
            # Pick the tier for the default claim handler network
            handler_net = profile.claim_handler   # e.g. "Mednet"
            profile.mapped_network_tier = mapped.get(handler_net)

        profile.flag_low_confidence(threshold=0.6)
        return profile


# ============================================================
# SECTION 8 – LLM CLIENT ABSTRACTION (FIXED PROMPT)
# ============================================================

class LLMClient(ABC):

    EXTRACTION_SYSTEM_PROMPT = """
You are an expert UAE insurance TOB (Table of Benefits) document analyzer.
Extract the following fields and return ONLY a valid JSON object. No markdown, no explanation.

{
  "product_name": "<BRANDED product name from logo/header e.g. DubaiCare, NextCare, Daman Royal — NOT 'Group Medical Insurance'>",
  "product_logo_text": "<exact insurer/brand text in logo or header e.g. Dubai Insurance Company, AXA, Daman>",
  "network": "<MUST be exactly one of: Nas, Neuron, Mednet, Maxnet, or Unknown>",
  "network_code": "<raw network code EXACTLY as written e.g. 'Exclusive N2', 'N3', 'GN', 'RN' — preserve case and spaces>",
  "tpa": "<TPA name EXACTLY as written e.g. 'Dubai Care', 'NGI', 'Nextcare' — preserve spaces>",
  "claim_handler": "<Claims handler name if explicitly stated — or null>",
  "confidence_scores": {
    "product_name": <0.0-1.0>,
    "network": <0.0-1.0>,
    "tpa": <0.0-1.0>
  }
}

CRITICAL RULES:

PRODUCT NAME (MOST IMPORTANT):
- Look at the LOGO or HEADER at the top of page 1
- Extract the BRAND NAME from the logo — this is almost always a single word or two-word brand like:
  ✓ DubaiCare, NextCare, Daman Royal, Bupa Essential, AXA Star Plus
- IGNORE document types like "Group Medical Insurance", "Medical Quotation", "Table of Benefits"
- If you see "Dubai Insurance Company" in the logo, the product_name is likely "DubaiCare" or similar
- Confidence: 1.0 if clear branded name, 0.0 if only generic document type found

NETWORK CODE:
- Find the row labeled "Network:" in the benefits table
- Copy the EXACT value (preserve case, preserve spaces, preserve special chars)
- Examples: "Exclusive N2", "N3", "GN+", "RN", "Gold", "Diamond"
- This is NOT the standard network name — it's a proprietary tier code
- Confidence: 1.0 if found in labeled Network row, 0.3 if inferred

TPA:
- Find row labeled "TPA:" or "Third Party Administrator:"
- Copy the EXACT value (preserve spaces)
- Common values: "Dubai Care", "NGI", "Nextcare", "Neuron"
- Confidence: 1.0 if found in labeled row

NETWORK (Standard):
- Only set to Nas/Neuron/Mednet/Maxnet if that EXACT word appears
- Otherwise set to "Unknown"
- Confidence: 1.0 for exact match, 0.3 for Unknown

CLAIM HANDLER:
- Look for "Claims Handler:", "Administered by:", "Claim managed by:"
- If not found, set null
"""

    @abstractmethod
    def extract_from_text(self, raw_text: str) -> ExtractedTOBProfile:
        pass

    @abstractmethod
    def extract_from_images(self, images_b64: list[str]) -> ExtractedTOBProfile:
        pass

    def _parse_llm_json(self, raw_response: str) -> ExtractedTOBProfile:
        clean = re.sub(r"```(?:json)?|```", "", raw_response).strip()
        try:
            data = json.loads(clean)
        except json.JSONDecodeError as exc:
            logger.error("LLM returned invalid JSON: %s | Raw: %s", exc, raw_response[:300])
            return ExtractedTOBProfile()

        # Resolve standard network
        network_raw = (data.get("network") or "").strip()
        network = Network.UNKNOWN
        for net in Network:
            if net.value.lower() == network_raw.lower():
                network = net
                break

        return ExtractedTOBProfile(
            product_name      = data.get("product_name"),
            product_logo_text = data.get("product_logo_text"),
            network           = network,
            network_code      = data.get("network_code"),
            tpa               = data.get("tpa"),
            claim_handler     = data.get("claim_handler"),
            confidence_scores = data.get("confidence_scores", {}),
        )


class OpenAILLMClient(LLMClient):
    def __init__(self, api_key: str, model: str = "gpt-4o"):
        try:
            from openai import OpenAI
            self.client = OpenAI(api_key=api_key)
            self.model  = model
        except ImportError:
            raise RuntimeError("Run: pip install openai")

    def extract_from_text(self, raw_text: str) -> ExtractedTOBProfile:
        resp = self.client.chat.completions.create(
            model    = self.model,
            messages = [
                {"role": "system", "content": self.EXTRACTION_SYSTEM_PROMPT},
                {"role": "user",   "content": f"Extract from this TOB:\n\n{raw_text[:8000]}"},
            ],
            response_format={"type": "json_object"},
        )
        return self._parse_llm_json(resp.choices[0].message.content)

    def extract_from_images(self, images_b64: list[str]) -> ExtractedTOBProfile:
        content: list[dict] = [{"type": "text", "text": "Extract insurance TOB fields from these pages."}]
        for img in images_b64[:5]:
            content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}"}})
        resp = self.client.chat.completions.create(
            model    = self.model,
            messages = [
                {"role": "system", "content": self.EXTRACTION_SYSTEM_PROMPT},
                {"role": "user",   "content": content},
            ],
            response_format={"type": "json_object"},
        )
        return self._parse_llm_json(resp.choices[0].message.content)


# ============================================================
# SECTION 9 – PLAN RECOMMENDATION SERVICE
# ============================================================

class PlanRecommendationService:
    """
    Top-level service. Called by BotOrchestrator.
    """

    CLARIFICATION_TEMPLATES: dict[str, str] = {
        "network":      "I couldn't clearly identify the network from your TOB. "
                        "Could you confirm whether it's Nas, Neuron, Mednet, or Maxnet?",
        "tpa":          "The TPA (Third Party Administrator) wasn't clearly visible. "
                        "Could you tell me who manages your claims?",
        "product_name": "The product name wasn't clear. "
                        "Could you confirm the insurance product name from your TOB?",
    }

    def __init__(self, ingestion_engine: TOBIngestionEngine):
        self.ingestion   = ingestion_engine
        self.mapping_eng = NetworkMappingEngine()
        self.api_client  = MaxHealthPlanAPIClient()

    def process_tob(
        self,
        file_bytes:     bytes,
        filename:       str,
        member_count:   int,
        employee_count: int,
        location:       str,
        password:       Optional[str] = None,
    ) -> PlanRecommendationResponse:

        # ── Step 1: Ingest & extract ───────────────────────────────────────
        profile = self.ingestion.process(
            file_bytes=file_bytes, filename=filename,
            member_count=member_count, employee_count=employee_count,
            location=location, password=password,
        )

        logger.info(
            "TOB extracted | product=%s | logo=%s | network=%s | code=%s | "
            "tpa=%s | claim_handler=%s | maxhealth_product=%s | "
            "members=%d | location=%s | regulator=%s | policy_type=%s",
            profile.product_name, profile.product_logo_text,
            profile.network.value, profile.network_code,
            profile.tpa, profile.claim_handler,
            profile.maxhealth_product.value,
            profile.member_count, profile.location,
            profile.regulator.value, profile.policy_holder_type.value,
        )

        # ── Step 2: Build clarification questions ─────────────────────────
        questions = [
            self.CLARIFICATION_TEMPLATES[f]
            for f in profile.low_confidence_fields
            if f in self.CLARIFICATION_TEMPLATES
        ]

        # ── Step 3: Resolve all mapped tiers from mapping table ───────────
        mapped_tiers = NetworkMappingEngine.lookup(profile.tpa, profile.network_code)

        # ── Step 4: Fetch from MaxHealth Plan API ─────────────────────────
        recommendations: list[PlanRecommendation] = []
        if mapped_tiers:
            raw_plans = self.api_client.fetch_all_networks(
                mapped_tiers = mapped_tiers,
                regulator    = profile.regulator,
                policy_type  = profile.policy_holder_type,
                product      = profile.maxhealth_product,
            )
            for raw in raw_plans:
                recommendations.append(PlanRecommendation(
                    plan_id           = str(raw.get("id") or raw.get("planId", "N/A")),
                    plan_name         = raw.get("name") or raw.get("planName", "Unknown Plan"),
                    network           = raw.get("_matched_network", ""),
                    network_tier      = raw.get("_matched_tier", ""),
                    maxhealth_product = profile.maxhealth_product,
                    regulator         = profile.regulator,
                    policy_holder_type= profile.policy_holder_type,
                    score             = float(raw.get("score", 0.8)),
                    rationale         = (
                        f"Matched via {profile.tpa} / {profile.network_code} → "
                        f"{raw.get('_matched_network')} {raw.get('_matched_tier')}. "
                        f"Regulator: {profile.regulator.value}. "
                        f"Policy type: {profile.policy_holder_type.value}."
                    ),
                    api_raw           = raw,
                ))
        else:
            logger.warning(
                "No mapping found for TPA=%s / code=%s — no API call made.",
                profile.tpa, profile.network_code,
            )

        return PlanRecommendationResponse(
            profile                 = profile,
            recommendations         = recommendations,
            low_confidence_fields   = profile.low_confidence_fields,
            clarification_needed    = len(questions) > 0,
            clarification_questions = questions,
        )


# ============================================================
# SECTION 10 – FACTORY
# ============================================================

def build_plan_recommendation_service(llm_client: LLMClient) -> PlanRecommendationService:
    """Wire up and return the service."""
    ingestion = TOBIngestionEngine(llm_client=llm_client)
    return PlanRecommendationService(ingestion_engine=ingestion)


# ============================================================
# SECTION 11 – SMOKE TEST
# ============================================================

if __name__ == "__main__":
    import os, sys
    from dotenv import load_dotenv

    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(name)s | %(message)s")

    # ── Locate DIN TOB PDF ────────────────────────────────────────────────
    _script_dir = Path(__file__).parent
    _candidates = [
        _script_dir / "DIN - DubaiCare.pdf",
        _script_dir.parent / "DIN - DubaiCare.pdf",
    ]
    _tob_path: Optional[Path] = None
    for _c in _candidates:
        if _c.exists():
            _tob_path = _c
            break

    if _tob_path is None:
        print("ERROR: 'DIN - DubaiCare.pdf' not found. Searched:\n" +
              "\n".join(f"  {c}" for c in _candidates))
        sys.exit(1)

    logger.info("Loading TOB: %s", _tob_path)
    tob_bytes = _tob_path.read_bytes()

    # ── LLM client ────────────────────────────────────────────────────────
    _api_key = os.getenv("OPENAI_API_KEY")
    if not _api_key:
        print("ERROR: OPENAI_API_KEY not set in .env")
        sys.exit(1)
    llm = OpenAILLMClient(api_key=_api_key)

    # ── Run ───────────────────────────────────────────────────────────────
    service = build_plan_recommendation_service(llm)
    result  = service.process_tob(
        file_bytes     = tob_bytes,
        filename       = _tob_path.name,
        member_count   = 15,
        employee_count = 12,
        location       = "Dubai",
    )

    # ── Print ─────────────────────────────────────────────────────────────
    W = 64
    p = result.profile
    print("\n" + "=" * W)
    print("TOB EXTRACTION (FIXED VERSION)")
    print("=" * W)
    print(f"  File            : {_tob_path.name}")
    print(f"  Product name    : {p.product_name}")
    print(f"  Logo / insurer  : {p.product_logo_text}")
    print(f"  TPA             : {p.tpa}")
    print(f"  Claim handler   : {p.claim_handler}")
    print(f"  Network (std)   : {p.network.value}")
    print(f"  Network code    : {p.network_code}")
    print(f"  Mapped tier     : {p.mapped_network_tier}")
    print(f"  MaxHealth prod  : {p.maxhealth_product.value}")
    print(f"  Location        : {p.location}  →  {p.regulator.value}")
    print(f"  Members         : {p.member_count}  (employees: {p.employee_count})")
    print(f"  Policy type     : {p.policy_holder_type.value}")
    print(f"  Confidence      : { {k: f'{v:.0%}' for k,v in p.confidence_scores.items()} }")

    # ── Mapping table result ──────────────────────────────────────────────
    mapped = NetworkMappingEngine.lookup(p.tpa, p.network_code)
    print(f"\n  Mapping table result for TPA='{p.tpa}' / code='{p.network_code}':")
    if mapped:
        for net, tier in mapped.items():
            print(f"    {net:10s} → {tier}")
    else:
        print("    (no mapping found)")

    # ── API recommendations ───────────────────────────────────────────────
    print(f"\n  MaxHealth API recommendations ({len(result.recommendations)}):")
    if result.recommendations:
        for i, rec in enumerate(result.recommendations, 1):
            print(f"  {i}. {rec.plan_name}")
            print(f"       Network: {rec.network} {rec.network_tier}  |  {rec.regulator.value}  |  {rec.maxhealth_product.value}")
            print(f"       Plan ID: {rec.plan_id}")
    else:
        print("  (none – mapping not found or API unavailable)")
    print("=" * W + "\n")